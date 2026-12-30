"""Caller-scoped, read-only projection for the Data Model reconciliation inbox."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from functools import partial
from typing import Any

from .canonical_drift import list_drift_queue
from .entity_hold import _candidates_of
from .entity_resolver import _decode_merge_receipt
from .entity_visibility import receipt_scope_ids, receipt_visible
from .ep_visibility import current_ep_visibility_scope, ep_visibility_scope, is_raw_source_allowed
from .memory_consolidation import (
    RECONCILIATION_CLARIFY_KIND,
    _is_id_admitted,
    compute_voi,
    list_clarify_queue,
)
from .probabilistic_supersession import read_visible_supersession_state
from .sense_making import build_workspace_url, resolve_item_capabilities
from .source_credibility import build_evidence_clusters, suspected_derivative_overlaps

# Preserve the ordered endpoints of each proposal, independent of entity_ids
# (merge candidates are stored survivor-first, but approved candidate-first).
_CLARIFY_TYPES = {
    "merge_entities": ("held", "Possible duplicate", "candidate_id", "survivor_id"),
    RECONCILIATION_CLARIFY_KIND: (
        "contradiction",
        "Two sources disagree",
        "claim_a_id",
        "claim_b_id",
    ),
    "link_claim": ("link", "Link this finding?", "claim_id", "target_id"),
    "spine_bridge": ("link", "Connect these records?", "from_id", "to_id"),
}


def _card(kind, key, title, pair, impact, confidence, **fields):
    return dict(
        kind=kind,
        id=key,
        title=title,
        pair_ids=list(pair),
        impact=impact,
        confidence=confidence,
        voi_score=compute_voi(impact, confidence),
        **fields,
    )


def _hold_anchor(item):
    """Do not attribute the quote to an arbitrary turn from the same session."""
    from .sdk import _capture_turn_id

    payload = item["payload"]
    span = payload.get("source_span") or {}
    index = span.get("turn_index") if isinstance(span, dict) else None
    if payload.get("session_id") and isinstance(index, int):
        anchor = _capture_turn_id(payload["session_id"], index)
        if anchor in item["source_ids"]:
            return anchor
    return None


def _clarify_cards(sdk, visibility, graph_id):
    queue = list_clarify_queue(
        sdk, visibility=visibility, graph_id=graph_id, hosted=True, limit=None
    )
    for item in queue["items"]:
        payload = item["payload"]
        origin = item["kind"]
        fields = {"item_id": item["id"], "clarify_kind": origin}
        if origin == "entity_hold":
            kind, title = "held", "Possible duplicate"
            candidates = _candidates_of(payload)
            # A held mention has no entity ID until the reviewer decides.
            # Its durable hold ID identifies the mention for calibration.
            pair = [item["id"], *[c["id"] for c in candidates]]
            fields.update(
                candidates=candidates,
                mention=payload.get("mention"),
                _anchor=_hold_anchor(item),
                _quote=payload.get("source_quote"),
            )
        elif origin in _CLARIFY_TYPES:
            kind, title, first, second = _CLARIFY_TYPES[origin]
            pair = [payload.get(first), payload.get(second)]
            if kind == "link":
                fields.update(
                    from_id=pair[0],
                    to_id=pair[1],
                    relation=payload.get("predicate") or payload.get("relation"),
                )
        else:
            pair = item["entity_ids"]
            kind, title = "clarify", item["summary"]
        if not pair or not all(isinstance(p, str) and p for p in pair):
            continue
        card = _card(kind, item["id"], title, pair, item["impact"], item["confidence"], **fields)
        card["voi_score"] = item["voi_score"]
        yield card


_RECORD_LABELS = ("Object", "Subject", "Point", "Event", "Source")


def _by_label(graph, query, **params):
    for label in _RECORD_LABELS:
        yield from graph.ro_query(query.replace("(n)", f"(n:{label})", 1), params=params).result_set


def _history_cards(proj, visibility):
    # Read the merged node's current receipt only. The survivor's history
    # duplicates it and can still contain old reversals.
    rows = _by_label(
        proj.g,
        "MATCH (n) WHERE n.merge_receipt IS NOT NULL OR n.supersessionCandidateId IS NOT NULL "
        "RETURN coalesce(n.id,n.eventId,n.url), n.merge_receipt, "
        "CASE WHEN n.supersessionCandidateId IS NOT NULL THEN properties(n) ELSE null END",
    )
    for eid, raw, props in rows:
        if not _is_id_admitted(eid, visibility=visibility):
            continue
        if props:
            state = read_visible_supersession_state(proj, props, visibility=visibility)
            if state and state["needs_verification"]:
                tid = state["transition_id"]
                yield _card(
                    "contested",
                    f"contested:{tid}",
                    "Which version should stand?",
                    [eid, state["new_id"]],
                    1.0,
                    state["confidence"],
                    entity_id=eid,
                    transition_id=tid,
                    new_id=state["new_id"],
                )
        rec = _decode_merge_receipt(raw)
        if not rec or rec.get("reversed") or rec.get("merged_id") != eid:
            continue
        survivor = rec.get("survivor_id")
        if not survivor:
            continue
        if visibility is not None or current_ep_visibility_scope() is not None:
            refs = [eid, survivor, *receipt_scope_ids(rec)]
            if not receipt_visible(
                rec, {p for p in refs if _is_id_admitted(p, visibility=visibility)}
            ):
                continue
        # Completed decisions stay available for recovery without crowding
        # pending high-impact decisions out of the initial five.
        yield _card(
            "unmerge",
            f"unmerge:{rec['merge_id']}",
            "Review a previous merge",
            [eid, survivor],
            0.1,
            float(rec.get("similarity") or 0),
            merge_id=rec["merge_id"],
            entity_id=eid,
            survivor_id=survivor,
            merged_at=rec.get("merged_at"),
        )


def _stored_similarity(graph, points):
    """Score the SDK's admitted pool without a model download or remote encoding.

    Use only compatible stored vectors; an absent measurement is not a match.
    """
    import numpy as np

    from .embeddings import DEFAULT_THRESHOLD, cosine_similarity_matrix

    rows = graph.ro_query(
        "MATCH (p:Point) WHERE p.id IN $ids AND p.embedding IS NOT NULL "
        "RETURN p.id, p.embedding ORDER BY p.id",
        params={"ids": [p["id"] for p in points]},
    ).result_set
    groups = defaultdict(list)
    for pid, vector in rows:
        if isinstance(vector, list) and vector and all(isinstance(n, (float, int)) for n in vector):
            groups[len(vector)].append((pid, vector))
    scores = {}
    for group in groups.values():
        ids, vectors = zip(*group, strict=True)
        similarities = cosine_similarity_matrix(np.asarray(vectors, dtype=np.float64))
        for i, j in zip(*np.where(np.triu(similarities, 1) >= DEFAULT_THRESHOLD), strict=True):
            scores[ids[i], ids[j]] = min(float(similarities[i, j]), 1.0)
    return scores


def _suggestions(sdk, visibility):
    # Narrow the SDK pool before similarity scoring, even for policies
    # supplied separately from the request's EP scope.
    allowed = None
    if visibility is not None:
        ids = getattr(visibility, "allowed_ids", None)
        if ids is None:
            ids = (
                row[0]
                for row in sdk._get_proj()
                .g.ro_query(
                    "MATCH (n:Point) RETURN n.id AS eid UNION ALL MATCH (n:Source) RETURN coalesce(n.id,n.url) AS eid"
                )
                .result_set
            )
        allowed = {p for p in ids if _is_id_admitted(p, visibility=visibility)}
    with ep_visibility_scope(allowed):
        suggestions = sdk._review_connections(
            mode="add", add_limit=200, similarity_fn=partial(_stored_similarity, sdk._get_proj().g)
        )
    for row in suggestions["add"]:
        a, b = row["from"], row["to"]
        if a == b or row.get("suggested_relation") != "IMPL":
            continue
        key = hashlib.sha256(json.dumps([a, b]).encode()).hexdigest()[:24]
        yield _card(
            "link",
            f"link:{key}",
            "Does one finding support the other?",
            [a, b],
            0.7,
            row["similarity"],
            relation="IMPL",
            from_id=a,
            to_id=b,
        )


def _drift_cards(sdk, visibility, can_write, promotion_policy, write_authority_policy, graph_id):
    queue = list_drift_queue(
        sdk,
        visibility=visibility,
        base_can_write=can_write,
        promotion_policy=promotion_policy,
        write_authority_policy=write_authority_policy,
        graph_id=graph_id,
        hosted=True,
        unbounded=True,
    )
    for item in queue["items"]:
        eid = item["entity_id"]
        signal = item["contradicting_signals"][0]
        yield _card(
            "drift",
            f"drift:{eid}",
            item["headline"],
            [eid, signal["id"]],
            item["importance"],
            item["reality_confidence"],
            entity_id=eid,
            system_name=item["system_name"],
            last_synced_at=item["last_synced_at"],
            reality_confidence=item["reality_confidence"],
            capabilities=item["capabilities"],
            signal_count=len(item["contradicting_signals"]),
            severity=item["severity"],
            official_state=item["official_state"],
            entity_name=item["entity_name"],
            _signal=signal,
        )


def _proofs(sdk, ids, visibility):
    """Load citations for the displayed page only. Choose a visible source
    deterministically, preserving exact recorded quotes separately from claims.
    """
    if not ids:
        return {}, {}
    graph = sdk._get_proj().g
    rows = list(
        _by_label(
            graph,
            "MATCH (n) WHERE coalesce(n.id,n.eventId,n.url) IN $ids "
            "OPTIONAL MATCH (n)-[:references|extractedFrom]-(src:Source) "
            "WITH n, CASE WHEN n:Source THEN n ELSE src END AS s "
            "RETURN coalesce(n.id,n.eventId,n.url), coalesce(n.content,n.name,n.title), "
            "n.quote, coalesce(s.id,s.url), coalesce(s.title,s.name,s.sourceKind), "
            "s.url, s.sourceDate, s.credibilityTier, s.contentHash, "
            "{origin_event_id:s.originEventId, origin_source_url:s.originSourceUrl, "
            "message_id:s.messageId, canonical_url:s.canonicalUrl, speaker:coalesce(s.speaker,n.speaker)} "
            "ORDER BY s.sourceDate DESC, s.id, s.url",
            ids=list(ids),
        )
    )
    # The quote belongs to the node, not necessarily its newest citation.
    # Multiple distinct sources (including hidden ones) make attribution ambiguous.
    citations = defaultdict(set)
    for row in rows:
        if row[3]:
            citations[row[0]].add(row[3])
    proofs = {}
    for eid, value, quote, sid, label, url, date, tier, digest, origin in rows:
        proof = proofs.setdefault(eid, {"value": value})
        if proof.get("sid") or not _is_id_admitted(sid, visibility=visibility):
            continue
        proof.update(
            label=label,
            sid=sid,
            digest=digest,
            url=url,
            source_date=date,
            tier=tier,
            quote=quote if is_raw_source_allowed() and len(citations[eid]) == 1 else None,
            **origin,
        )
    # #17492 walks uncited bridge nodes. Under a restricted view only use
    # structural indicators on the visible citations themselves.
    if visibility is None and current_ep_visibility_scope() is None and is_raw_source_allowed():
        urls = sorted({p["url"] for p in proofs.values() if isinstance(p.get("url"), str)})
        if urls:
            hashes, _, components = sdk._source_dependence_context(urls)
            for proof in proofs.values():
                url = proof.get("url")
                if isinstance(url, str):
                    proof.update(
                        span_hashes=hashes.get(url, ()), derivation_component=components.get(url)
                    )
    affected = defaultdict(set)
    rows = _by_label(
        graph,
        # "supports" is the semantics of IMPL, not a stored relationship type.
        "MATCH (n)-[:IMPL|NAND|dependsOn|aboutObject|aboutSubject]-(m) "
        "WHERE coalesce(n.id,n.eventId,n.url) IN $ids "
        "RETURN DISTINCT coalesce(n.id,n.eventId,n.url), coalesce(m.id,m.eventId,m.url)",
        ids=list(ids),
    )
    for eid, other in rows:
        if _is_id_admitted(other, visibility=visibility):
            affected[eid].add(other)
    return proofs, affected


def _dependence(first, second):
    if not first.get("sid") or not second.get("sid"):
        return None
    if first["sid"] == second["sid"] or (first["digest"] and first["digest"] == second["digest"]):
        return "Shared source or identical copy"
    evidence = [first, second]
    clusters = build_evidence_clusters(evidence)
    if len(clusters) == 1:
        return "Shared origin"
    disclosures = suspected_derivative_overlaps(evidence, clusters=clusters)
    return disclosures[0]["badge"] if disclosures else None


def _side(proof, fallback):
    return {
        "label": proof.get("label") or fallback,
        "value": proof.get("value") or "",
        "sourceDate": proof.get("source_date"),
        "tier": proof.get("tier"),
        "quote": proof.get("quote") if is_raw_source_allowed() else None,
        "url": proof.get("url"),
        "independence": None,
    }


def _decorate(
    cards, sdk, visibility, capabilities, promotion_policy, write_authority_policy, graph_id
):
    ids = set()
    for card in cards:
        ids.update(card["pair_ids"])
        if card.get("_anchor"):
            ids.add(card["_anchor"])
    proofs, affected = _proofs(sdk, ids, visibility)
    for card in cards:
        pair = card["pair_ids"]
        held = card.get("clarify_kind") == "entity_hold"
        targets = pair[1:] if held else pair
        if "capabilities" not in card:
            caps = [
                resolve_item_capabilities(
                    p,
                    can_write=bool(capabilities.get("can_write")),
                    promotion_policy=promotion_policy,
                    write_authority_policy=write_authority_policy,
                )
                for p in targets or pair
            ]
            card["capabilities"] = {key: all(c[key] for c in caps) for key in caps[0]}
        anchor = targets[0] if targets else None
        card["workspace_url"] = build_workspace_url(
            "entity" if anchor else "data-model", anchor, graph_id=graph_id, hosted=True
        )
        first = proofs.get(card.pop("_anchor", pair[0]), {})
        second = proofs.get(pair[1], {}) if len(pair) > 1 else {}
        left, right = _side(first, "Source A"), _side(second, "Source B")
        if held:
            quote = card.pop("_quote")
            left.update(value=card.pop("mention"), quote=quote if is_raw_source_allowed() else None)
            for candidate in card["candidates"]:
                source = _side(proofs.get(candidate["id"], {}), "Existing record")
                source["value"] = source["value"] or candidate["name"]
                source["independence"] = _dependence(first, proofs.get(candidate["id"], {}))
                candidate["source"] = source
                candidate["workspace_url"] = build_workspace_url(
                    "entity", candidate["id"], graph_id=graph_id, hosted=True
                )
            if len(targets) == 1:
                right = card["candidates"][0]["source"]
                left["independence"] = right["independence"]
            else:
                right = _side({}, "Select a record" if targets else "New record")
        if card["kind"] == "drift":
            official = card["official_state"]
            signal = card.pop("_signal")
            left = _side({}, card["system_name"])
            left.update(
                value=json.dumps(official, ensure_ascii=False)
                if isinstance(official, (dict, list))
                else str(official),
                sourceDate=card["last_synced_at"],
            )
            right.update(
                value=signal["text"] if is_raw_source_allowed() else "New evidence disagrees",
                tier=right["tier"] or signal.get("credibility_tier"),
                sourceDate=right["sourceDate"] or signal.get("observed_at"),
            )
        elif not held:
            left["independence"] = right["independence"] = _dependence(first, second)
        peers = {peer for p in targets for peer in affected.get(p, ())}
        card.update(left=left, right=right, affected_count=len(peers.difference(pair)))


def list_inbox(
    sdk: Any,
    *,
    visibility,
    capabilities,
    promotion_policy,
    write_authority_policy,
    graph_id,
    actor_id,
    limit=5,
    kind=None,
    item_id=None,
):
    """Filter before counting, then rank across queues with one global cap."""
    from .reconciliation_feedback import suppressed

    proj = sdk._get_proj()
    hidden = suppressed(sdk, actor_id)
    # A verdict must re-read the target under the current caller's scope.
    # Avoid scoring links or reading unrelated queues for that single-item lookup.
    wanted = kind if item_id is not None else None
    cards = []
    if wanted in (None, "held", "link", "contradiction", "clarify"):
        cards.extend(_clarify_cards(sdk, visibility, graph_id))
    if wanted in (None, "unmerge", "contested"):
        cards.extend(_history_cards(proj, visibility))
    if wanted in (None, "drift"):
        cards.extend(
            _drift_cards(
                sdk,
                visibility,
                bool(capabilities.get("can_write")),
                promotion_policy,
                write_authority_policy,
                graph_id,
            )
        )
    if wanted is None or (wanted == "link" and item_id.startswith("link:")):
        pending = {
            frozenset(c["pair_ids"]) for c in cards if c["kind"] in ("link", "contradiction")
        }
        cards.extend(
            c for c in _suggestions(sdk, visibility) if frozenset(c["pair_ids"]) not in pending
        )
    visible = []
    deferred = []
    seen = set()
    for card in cards:
        if item_id is not None and card["id"] != item_id:
            continue
        key = (card["kind"], card["id"])
        if key in seen:
            continue
        pair = card["pair_ids"]
        refs = pair[1:] if card.get("clarify_kind") == "entity_hold" else pair
        if all(_is_id_admitted(p, visibility=visibility) for p in refs):
            seen.add(key)
            if key in hidden and hidden[key][2] == pair:
                fid, verdict, _ = hidden[key]
                deferred.append(
                    {
                        "id": card["id"],
                        "kind": card["kind"],
                        "title": card["title"],
                        "verdict": verdict,
                        "undoId": fid,
                    }
                )
            else:
                visible.append(card)
    counts = Counter(c["kind"] for c in visible)
    selected = [c for c in visible if not kind or c["kind"] == kind]
    selected.sort(key=lambda c: (-c["voi_score"], -c["impact"], c["id"]))
    items = selected[:limit]
    _decorate(
        items, sdk, visibility, capabilities, promotion_policy, write_authority_policy, graph_id
    )
    return {
        "items": items,
        "total_open": len(selected),
        "deferred": deferred,
        "counts": dict(counts),
        "count": len(items),
    }
