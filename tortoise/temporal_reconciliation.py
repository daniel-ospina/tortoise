"""#17493 — evidence-time ordering and late-arriving historical insertion for Point claims.

Cross-source connectors backfill historical records after newer facts are
already live. Ordering a supersession by arrival (``ingestedAt`` / payload
order) makes the live winner depend on connector timing and lets an older
backfill try to replace today's truth (or refuse with an inverted window).

This module implements the bitemporal late-data pattern over the existing
ontology — ``validFrom`` / ``validTo`` valid time, ``CORRECTS`` as the
newer→older supersession edge, and ``:Source.sourceDate`` as the evidence-age
fallback clock. A late historical claim is inserted into its chronological
interval by splitting the existing chain: it becomes superseded by its next
newer neighbour (``validTo`` bounded by that neighbour's evidence start) and
corrects the next older neighbour. The live winner never moves to an older
claim.

No new relation types are minted; only ``CORRECTS`` and the canonical
bitemporal fields are used.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any

from .ep_visibility import is_id_visible, resolve_visible_ids


def _writable(pid: object) -> bool:
    from .projection import _writable_id

    return isinstance(pid, str) and bool(pid) and _writable_id(pid)


def _node_props(proj: Any, pid: str) -> dict[str, Any] | None:
    rows = proj.g.query(
        "MATCH (n:Point {id:$id}) RETURN properties(n), ID(n) ORDER BY ID(n)",
        params={"id": pid},
    ).result_set
    if len(rows) > 1:
        raise ValueError("ambiguous Point identity in correction history")
    return dict(rows[0][0] or {}) if rows else None


def _orderable_epoch(value: object) -> float | None:
    """The instant ``value`` names on the repo's ONE ordering measure, or None.

    Uses ``search_engine._created_sort_key`` (the same measure the read path's
    window ordering and ``validity._names_an_instant`` use) so an unorderable
    or absent value names no instant and is never guessed at (#2349 / #6140).
    """
    if value is None:
        return None
    from .search_engine import _created_sort_key

    key = _created_sort_key(value)
    if key[0] != 0:
        return None
    return float(key[1])


def evidence_instant(
    proj: Any, pid: str, props: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """The claim's event/evidence time: ``validFrom`` → ``when`` → ``:Source.sourceDate``.

    Returns ``{"epoch", "value", "precision", "field"}`` or ``None`` when the
    claim carries no orderable evidence time. The writer wall clock
    (``ingestedAt`` / ``createdAt``) is deliberately never consulted: arrival
    time is transaction time, not the instant the fact held in the world.
    """
    visible = resolve_visible_ids()
    if visible is not None and not is_id_visible(pid, visible):
        raise ValueError("claim outside caller visibility")
    if props is None:
        props = _node_props(proj, pid)
    if not props:
        return None
    for key, precision_key in (("validFrom", "validFromPrecision"), ("when", None)):
        raw = props.get(key)
        epoch = _orderable_epoch(raw)
        if epoch is not None:
            precision = props.get(precision_key) if precision_key else None
            return {
                "epoch": epoch,
                "value": raw,
                "precision": precision,
                "field": key,
            }
    candidates = []
    for source in _verified_sources(proj, pid, props):
        raw = source.get("sourceDate")
        epoch = _orderable_epoch(raw)
        if epoch is not None:
            candidates.append((epoch, str(source.get("url") or source.get("id")), raw))
    if not candidates:
        return None
    epoch, _, raw = max(candidates)
    return {"epoch": epoch, "value": raw, "precision": None, "field": "sourceDate"}


def _verified_sources(proj, pid, props):
    """Read only this claim's own versions for both ordering and authority."""
    from .projection.entities import _point_all_source_refs, _valid_transit_pairs
    from .source_identity import normalize_source_url

    visible = resolve_visible_ids()
    # A dedup-folded survivor keeps the full accumulated set on
    # extractedFromAll beside its scalar extractedFrom (#7704).
    refs = _point_all_source_refs(props)
    transit = props.get("sourceVersionTransit")
    versions = _valid_transit_pairs(transit)
    if transit and not versions:
        raise ValueError("invalid recorded evidence versions")
    # Retained references alone identify this claim's evidence, even after its
    # own edge moved. Raw graph edges are NOT a fallback: a supersession
    # transfers the predecessor's extractedFrom edges onto the successor, so an
    # empty carrier must read as empty evidence rather than the predecessor's.
    if not refs:
        if versions:
            raise ValueError("recorded evidence references are unavailable")
        return []
    canonical_refs = sorted({normalize_source_url(ref) for ref in refs if isinstance(ref, str)})
    keys = sorted(set(refs) | set(canonical_refs))
    rows = proj.g.query(
        "MATCH (s:Source) WHERE s.url IN $keys OR s.id IN $keys "
        "OR s.canonicalUrl IN $canon "
        "OPTIONAL MATCH (:Point {id:$id})-[r:extractedFrom]->(s) "
        "RETURN s.url, s.id, s.sourceDate, s.contentHash, r.sourceVersion, "
        "s.credibilityTier, s.sourceKind",
        params={"keys": keys, "canon": canonical_refs, "id": pid},
    ).result_set
    sources = []
    matched: set[str] = set()
    for url, sid, raw, digest, edge_hash, tier, kind in rows:
        if visible is not None and not (
            is_id_visible(url, visible) or is_id_visible(sid, visible)
        ):
            raise ValueError("evidence outside caller visibility")
        names = {normalize_source_url(k) for k in (url, sid) if k}
        hashes = {h for ref, h in versions or () if normalize_source_url(ref) in names}
        if edge_hash:
            hashes.add(edge_hash)
        if hashes and hashes != {digest}:
            raise ValueError("source version changed since extraction")
        if versions and not hashes:
            continue
        if names & matched:
            raise ValueError("ambiguous evidence identity")
        matched.update(names)
        sources.append({"id": sid or url, "url": url, "sourceDate": raw,
                        "credibilityTier": tier, "sourceKind": kind})
    if any(normalize_source_url(ref) not in matched for ref, _ in versions or ()):
        raise ValueError("recorded evidence version is unavailable")
    return sources


def _lineage_ids(proj: Any, start_ids: list[str]) -> list[str]:
    """All Point ids connected to ``start_ids`` through CORRECTS (either way)."""
    visible = resolve_visible_ids()
    frontier = {sid for sid in start_ids if isinstance(sid, str) and sid}
    out: set[str] = set(frontier)
    while frontier:
        if visible is not None and any(not is_id_visible(k, visible) for k in frontier):
            raise ValueError("correction history outside caller visibility")
        rows = proj.g.query(
            "MATCH (n:Point)-[:CORRECTS]-(m:Point) WHERE n.id IN $ids "
            "RETURN DISTINCT m.id ORDER BY m.id",
            params={"ids": sorted(frontier)},
        ).result_set
        nxt: set[str] = set()
        for row in rows or ():
            mid = row[0] if row else None
            if not _writable(mid):
                raise ValueError("unaddressable correction history")
            if mid not in out:
                nxt.add(mid)
        if not nxt:
            break
        out |= nxt
        frontier = nxt
    return sorted(out)


def _intra_corrects_edges(proj: Any, ids: list[str]) -> set[tuple[str, str]]:
    if len(ids) < 2:
        return set()
    rows = proj.g.query(
        "MATCH (a:Point)-[:CORRECTS]->(b:Point) "
        "WHERE a.id IN $ids AND b.id IN $ids RETURN a.id, b.id",
        params={"ids": sorted(ids)},
    ).result_set
    return {(r[0], r[1]) for r in rows or () if r and r[0] and r[1]}


def _point_structural_descriptors(proj: Any, ids: list[str]) -> list[tuple]:
    """Capture a point's structural edge descriptors before a supersede
    transfers them, mirroring the canonical door's 2b descriptor shape."""
    from .projection.edges import (
        DERIVABLE_STRUCTURAL_RELS,
        DIRECT_EDGE_ATTR_KEYS,
        ID_ADDRESSED_STRUCTURAL_RELS,
        id_addressed_target,
        stub_key,
    )
    from .sdk import SUPERSEDE_STRUCTURAL_RELS

    out: list[tuple] = []
    rows = proj.g.query(
        "MATCH (old:Point)-[r]->(target) "
        "WHERE old.id IN $ids AND type(r) IN $rels "
        "RETURN old.id, type(r), labels(target), properties(target), properties(r)",
        params={"ids": ids, "rels": list(SUPERSEDE_STRUCTURAL_RELS)},
    ).result_set
    for owner, rel, labels, target, attrs in rows:
        if rel in DERIVABLE_STRUCTURAL_RELS:
            keyed = stub_key(rel, target)
        elif rel in ID_ADDRESSED_STRUCTURAL_RELS:
            keyed = id_addressed_target(labels, target, rel=rel)
        else:
            continue
        if keyed is not None:
            out.append((owner, rel, *keyed, {
                k: v for k, v in (attrs or {}).items() if k in DIRECT_EDGE_ATTR_KEYS
            }))
    return out


def _component_ids(
    start: str, ids: set[str], edges: set[tuple[str, str]],
) -> set[str]:
    out = {start}
    frontier = {start}
    while frontier:
        nxt: set[str] = set()
        for newer, older in edges:
            if newer in frontier and older in ids and older not in out:
                nxt.add(older)
            if older in frontier and newer in ids and newer not in out:
                nxt.add(newer)
        out |= nxt
        frontier = nxt
    return out


def _existing_chain_order(
    ids: list[str], edges: set[tuple[str, str]],
) -> list[str]:
    """Chronological old→new order of an existing lineage, preserving the
    recorded CORRECTS direction (notably for equal-instant claims)."""
    id_set = set(ids)
    older_to_newer: dict[str, list[str]] = {pid: [] for pid in ids}
    indeg: dict[str, int] = {pid: 0 for pid in ids}
    for newer, older in sorted(edges):
        if newer in id_set and older in id_set:
            older_to_newer[older].append(newer)
            indeg[newer] += 1
    ready = sorted((p for p in ids if indeg[p] == 0), key=str)
    out: list[str] = []
    while ready:
        cur = ready.pop(0)
        out.append(cur)
        for nxt in older_to_newer[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=str)
    if len(out) != len(ids):
        raise ValueError("cyclic correction history")
    return out


def _is_terminal(props: dict[str, Any]) -> bool:
    from .live import is_terminal_status

    return is_terminal_status(
        props.get("status"),
        bool(props.get("outdated")),
        is_closed=props.get("isClosed"),
        stage_slot=props.get("pipelineSlot"),
    )


@dataclass
class _Plan:
    """One validated chronological history, shared by the journal and cache."""

    order: list[str]
    hops: list[dict[str, Any]]
    patches: dict[str, dict[str, Any]]
    pending: list[str]
    folded: bool = False
    revive_top: bool = False

    def _descriptors(self, proj, direct):
        from .projection.edges import DIRECT_EDGE_ATTR_KEYS

        if self.pending:
            old, top = self.pending[0], self.order[-1]
            for direction, rows in direct.items():
                for rel, edge, target, *_ in rows:
                    if target in (old, top):
                        continue
                    src, tgt = (target, top) if direction == "in" else (top, target)
                    yield {
                        "id": f"{old}->{top}:{rel}", "src": src, "tgt": tgt,
                        "edge_type": rel, **{
                            k: v for k, v in edge.properties.items()
                            if k in DIRECT_EDGE_ATTR_KEYS
                        },
                    }

        # Only the pending predecessor's edges are actually transferred live
        # (by `_supersede_point`); emit its descriptors on the hop that
        # supersedes that owner, so replay never invents moves for other
        # lineage members.
        if not self.pending:
            return
        owner = self.pending[0]
        targets = _point_structural_descriptors(proj, [owner])
        for older, newer in pairwise(self.order):
            if older != owner:
                continue
            top = self.order[-1]
            for _owner, rel, label, key, attrs in targets:
                yield {
                    "id": f"{older}->{newer}:{rel}:{key}:t17493",
                    "src": older, "tgt": key, "target_label": label,
                    "edge_type": rel, "dest": top, **attrs,
                    **({"delete_only": True} if label == "Point" and key == top else {}),
                }

    def commit(self, sdk, proj, direct) -> bool:
        """Gate the whole cache fold on the per-call durable outcomes."""
        from .allowance_gate import (
            cache_fold_denial_scope,
            has_cache_fold_denial,
            note_cache_fold_skipped,
            restore_published_cache_fold_denial,
        )
        from .live_write import _rollback_uncommitted_journal_event

        writes: list[Any] = []
        bound_denial = None
        # Hold the write's denial verdict active for every emission inside this
        # commit (the event-store suppression reads has_cache_fold_denial
        # without consuming), so an unscoped published denial is neither lost
        # to an early consume nor skipped.
        try:
            with cache_fold_denial_scope() as bound_denial:
                denied = bound_denial is not None
                descriptors = list(self._descriptors(proj, direct)) if self.hops else []

                def check(result):
                    nonlocal denied
                    if writes and writes[-1] is not None:
                        denied |= writes[-1].cache_fold is not None
                    if result is False:
                        raise RuntimeError(
                            "temporal reconciliation journal rejected write")
                    if result is None and denied:
                        denial = bound_denial or (
                            writes[-1].cache_fold
                            if writes and writes[-1] is not None else None)
                        if denial is not None:
                            from .sdk import _raise_cache_fold_quota_exceeded
                            _raise_cache_fold_quota_exceeded(denial)
                        raise RuntimeError(
                            "temporal reconciliation journal rejected write")

                deferred_graph_events: list[Any] = []
                try:
                    for hop in self.hops:
                        check(sdk._emit_event(
                            "PointSuperseded", **hop, write_sink=writes,
                            _defer_graph_events=deferred_graph_events))
                    for desc in descriptors:
                        check(sdk._emit_event(
                            "DirectEdgeRepoint", **desc, write_sink=writes))
                    for pid, patch in self.patches.items():
                        check(sdk._journal_entity_mutation(
                            "Point", pid, "revise", state=patch, _write_sink=writes))
                    for _emit_graph_event in deferred_graph_events:
                        _emit_graph_event()
                except Exception as exc:
                    # The denial must survive an aborted record so the rest of
                    # this door's records still cannot fold the cache.
                    if denied:
                        note_cache_fold_skipped()
                    # Only our own uncommitted journal lines can be withdrawn.
                    # Never erase an event projected to the record or queued
                    # for projection.
                    log = sdk._get_event_log()
                    for write in reversed(writes):
                        if (write is None or not write.appended or write.applied
                                or write.deferred):
                            continue
                        if not _rollback_uncommitted_journal_event(
                                log, write.event["event_id"]):
                            raise RuntimeError(
                                "could not roll back incomplete correction journal"
                            ) from exc
                    raise
                if denied:
                    # Record the disclosure now: leaving the scope clears the
                    # last-consumed marker but preserves the fold-skip marker.
                    note_cache_fold_skipped()
                return not denied
        finally:
            # The denial must survive every record in a multi-record door,
            # both after an abort and after a cleanly denied commit.
            if bound_denial is not None and not has_cache_fold_denial():
                restore_published_cache_fold_denial(bound_denial)

    def transfer_operators(self, proj):
        proj._repoint_operator_hops(
            {hop["id"]: (i, hop) for i, hop in enumerate(self.hops)}, {}
        )

    def apply(self, proj):
        # Add every missing link BEFORE pruning obsolete ones. A failure at
        # any point leaves both original components reachable on redelivery.
        for hop in self.hops:
            proj.g.query(
                "MATCH (a:Point {id:$newer}), (b:Point {id:$older}) "
                "MERGE (a)-[:CORRECTS]->(b)",
                params={"newer": hop["new_id"], "older": hop["id"]},
            )
        for pid, patch in self.patches.items():
            proj.g.query("MATCH (n:Point {id:$id}) SET n += $state",
                         params={"id": pid, "state": patch})
        for hop in self.hops:
            if hop["id"] in self.pending:
                proj._decay_point_belief(hop["id"])
            proj._fold_point_superseded(
                {**hop, "ts": hop["recorded_ts"]}, edge=False)
        if self.hops:
            proj.g.query(
                "MATCH (a:Point)-[r:CORRECTS]->(b:Point) "
                "WHERE a.id IN $ids AND b.id IN $ids AND NOT ([a.id,b.id] IN $pairs) "
                "DELETE r",
                params={"ids": self.order, "pairs": [[b, a] for a, b in pairwise(self.order)]},
            )
        self.folded = True


def _transition(proj, older, newer, props, now):
    """Evaluate an adjacent pair without mutating either endpoint."""
    from .probabilistic_supersession import (
        _dedup_sources,
        _parse_stored_sources,
        _serialize_sources,
        evaluate_supersession_band,
        fetch_node_grounding,
        make_transition_id,
    )

    old = props[older]
    same = old.get("supersessionCandidateId") == newer
    grounding, locked = fetch_node_grounding(
        proj, older, vis_set=resolve_visible_ids())
    prior = _parse_stored_sources(old.get("supersessionSources")) if same else []
    # A middle claim may have lost its edge, while the winner may have
    # inherited many unrelated links. Neither changes the challenge's weight:
    # only this claim's OWN validated refs/versions are its evidence.
    evidence = _verified_sources(proj, newer, props[newer])
    sources = _dedup_sources([*prior, *evidence])
    result = evaluate_supersession_band(
        target_grounding=grounding, target_locked_in=locked,
        challenge_sources=sources,
        challenge_verifications=int(old.get("supersessionVerifications") or 0) if same else 0,
    )
    shared = {
        "supersessionBand": result["band"],
        "supersessionChallengeId": make_transition_id(older, newer),
        "supersessionUpdatedAt": now,
    }
    outgoing = {
        **shared, "supersessionCandidateId": newer,
        "supersessionLLR": result["llr"], "supersessionConfidence": result["confidence"],
        "supersessionRatio": result["ratio"], "supersessionSources": _serialize_sources(sources),
        "supersessionVerifications": result["verifications"],
        "supersessionPriorStatus": (
            old.get("supersessionPriorStatus") or old.get("status") or "live"),
        "supersessionLockedIn": bool(locked),
        "supersessionLockedInBy": None,
    }
    incoming = {"supersessionTargetId": older}
    if not props[newer].get("supersessionCandidateId"):
        incoming.update(shared)
    incoming["supersessionLockedIn"] = bool(
        props[newer].get("supersessionLockedIn"))
    incoming["supersessionLockedInBy"] = None
    return outgoing, incoming


def reconcile_point_supersession(
    proj: Any, sdk: Any, old_id: str, new_id: str,
) -> dict[str, Any] | None:
    """Merge both histories, retaining explicit direction for undated pairs."""
    from . import claim_class
    from .probabilistic_supersession import BAND_SETTLED
    from .projection import _live_write_scope

    if not (_writable(old_id) and _writable(new_id)) or old_id == new_id:
        return None
    ids = _lineage_ids(proj, [old_id, new_id])
    props = {}
    for pid in ids:
        node = _node_props(proj, pid)
        if node is None:
            if pid in (old_id, new_id):
                return None
            raise ValueError("missing correction history member")
        if _is_terminal(node) and node.get("status") != "superseded":
            if pid in (old_id, new_id):
                return None
            raise ValueError("unrelated terminal claim in correction history")
        props[pid] = node
    times = {pid: evidence_instant(proj, pid, props[pid]) for pid in ids}
    edges = _intra_corrects_edges(proj, ids)
    if times[new_id] is None and not edges:
        # A fresh undated pair keeps the canonical undated path (createdAt
        # bound); an undated member already in a recorded chain still merges.
        return None
    if (times[old_id] is None and times[new_id] is None
            and (old_id, new_id) in edges
            and props[old_id].get("status") == "draft"):
        # Re-asserting the reverse of an already recorded undated supersede
        # against a draft is an idempotent draft re-ingest, not a revival.
        return {"handled": True, "applied": False}
    def instant(pid):
        ev = times[pid]
        return ev["epoch"] if ev else float("-inf")

    node_ids = set(ids)
    old_comp = _component_ids(old_id, node_ids, edges)
    new_comp = _component_ids(new_id, node_ids, edges)
    dag_edges = set(edges)
    old_t, new_t = times[old_id], times[new_id]
    # The explicit old->new direction is a constraint only when evidence does
    # not override it: both ends dated with an earlier successor, or a dated
    # member of the predecessor's component newer than the arriving successor
    # (an undated boundary cannot force an older claim above that member).
    old_comp_dates = [times[pid]["epoch"] for pid in old_comp
                      if times[pid] is not None]
    evidence_overrides = bool(
        (old_t and new_t and new_t["epoch"] < old_t["epoch"])
        or (new_t is not None
            and any(epoch > new_t["epoch"] for epoch in old_comp_dates)))
    if not evidence_overrides:
        desired = (new_id, old_id)
        opposite = (old_id, new_id)
        if desired not in dag_edges:
            # A fabricated opposite CORRECTS edge must not block the explicit
            # direction; the plan will prune it to the computed chain.
            dag_edges.discard(opposite)

            def _constraint_adj() -> dict[str, list[str]]:
                adj_now: dict[str, list[str]] = {pid: [] for pid in ids}
                for newer, older in dag_edges:
                    if newer not in node_ids or older not in node_ids:
                        continue
                    nt, ot = times[newer], times[older]
                    if (nt is not None and ot is not None
                            and nt["epoch"] < ot["epoch"]):
                        continue
                    adj_now[older].append(newer)
                return adj_now

            # If existing constraints already place new_id before old_id, the
            # explicit old->new edge would close a cycle: drop the recorded
            # constraint entering old_id (the arbitrary placement that put it
            # after new_id) so the explicit direction and priority re-order it.
            for _ in range(len(dag_edges) + 1):
                adj_now = _constraint_adj()
                stack, parent = [new_id], {new_id: None}
                while stack and old_id not in parent:
                    cur = stack.pop()
                    for nxt in adj_now.get(cur, ()):
                        if nxt not in parent:
                            parent[nxt] = cur
                            stack.append(nxt)
                if old_id not in parent:
                    break
                prev = parent[old_id]
                if (old_id, prev) in dag_edges:
                    dag_edges.discard((old_id, prev))
                else:
                    break
            dag_edges.add(desired)
    base_index = {pid: idx for idx, pid in enumerate(
        _existing_chain_order(ids, dag_edges))}
    adj: dict[str, list[str]] = {pid: [] for pid in ids}
    indeg: dict[str, int] = {pid: 0 for pid in ids}
    for newer, older in dag_edges:
        if newer not in node_ids or older not in node_ids:
            continue
        newer_t, older_t = times[newer], times[older]
        if (newer_t is not None and older_t is not None
                and newer_t["epoch"] < older_t["epoch"]):
            # A recorded direction contradicted by evidence time yields to the
            # chronological order (late historical inserts re-sort the pair).
            continue
        adj[older].append(newer)
        indeg[newer] += 1
    if old_id in new_comp:
        comp_rank = {pid: 0 for pid in ids}
    else:
        comp_rank = {pid: (0 if pid in old_comp else 1) for pid in ids}
    all_undated_boundary = old_t is None and new_t is None

    from .search_engine import _created_sort_key
    dated_epochs = [ev["epoch"] for ev in times.values() if ev is not None]
    prio_epoch: dict[str, float] = {}
    for pid in ids:
        ev = times[pid]
        if ev is not None:
            prio_epoch[pid] = ev["epoch"]
            continue
        created_key = _created_sort_key(props[pid].get("createdAt"))
        created_epoch = (
            float(created_key[1]) if created_key[0] == 0 else None)
        if (created_epoch is not None
                and any(de > created_epoch for de in dated_epochs)):
            # An undated claim whose creation lies inside the dated range
            # keeps its place there; otherwise the convention is oldest.
            prio_epoch[pid] = created_epoch
        else:
            prio_epoch[pid] = float("-inf")

    def priority(pid: str):
        boundary_rank = (-1 if all_undated_boundary and pid == new_id else 0)
        return (prio_epoch[pid], boundary_rank, comp_rank.get(pid, 0), base_index[pid])

    import heapq
    heap = [(priority(pid), pid) for pid in ids if indeg[pid] == 0]
    heapq.heapify(heap)
    order: list[str] = []
    while heap:
        _, pid = heapq.heappop(heap)
        order.append(pid)
        for nxt in adj[pid]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                heapq.heappush(heap, (priority(nxt), nxt))
    if len(order) != len(ids):
        raise ValueError("cyclic correction history")
    top = order[-1]
    revive_top = False
    if _is_terminal(props[top]):
        if props[top].get("status") != "superseded" or top != new_id:
            raise ValueError("no live winner in correction history")
        revive_top = True
    pending = [pid for pid in order[:-1] if not _is_terminal(props[pid])]
    if len(pending) > 1:
        raise ValueError("ambiguous live correction history")
    classes = claim_class.classes_for_ids(proj.g, order)
    patches: dict[str, dict[str, Any]] = {}
    now = datetime.now(UTC).isoformat()
    hops = []
    changed = len(edges) != len(order) - 1 or bool(pending) or revive_top
    if revive_top:
        from .live import VACUITY_BELIEF
        top_decayed_belief = all(
            props[top].get(k) == v for k, v in VACUITY_BELIEF.items())
        _saved_belief_keys = (
            "supersessionPriorConfidence",
            "supersessionPriorAlpha",
            "supersessionPriorBeta",
        )
        _has_saved_belief = any(
            k in props[top] for k in _saved_belief_keys)
        _saved_belief = {
            "confidence": props[top].get("supersessionPriorConfidence"),
            "posterior_alpha": props[top].get("supersessionPriorAlpha"),
            "posterior_beta": props[top].get("supersessionPriorBeta"),
        }
        # Treat the revived top as having no outgoing decision when computing
        # its incoming transition fields, so its surviving state matches an
        # order where it had never been superseded.
        for _stale_key in (
                "supersessionCandidateId", "supersessionChallengeId",
                "supersessionBand", "supersessionLLR",
                "supersessionConfidence", "supersessionRatio",
                "supersessionSources", "supersessionVerifications",
                "supersessionPriorStatus", "supersessionLockedIn",
                "supersessionLockedInBy", "supersessionUpdatedAt",
                *_saved_belief_keys):
            props[top].pop(_stale_key, None)
        # A revived live top must not keep the stale outgoing supersession
        # decision fields from when it was superseded.
        patches[top] = {
            "status": "live",
            "outdated": None,
            "updatedAt": now,
            "validTo": None,
            "validToPrecision": None,
            "expiredAt": None,
            "supersessionCandidateId": None,
            "supersessionChallengeId": None,
            "supersessionBand": None,
            "supersessionLLR": None,
            "supersessionConfidence": None,
            "supersessionRatio": None,
            "supersessionSources": None,
            "supersessionVerifications": None,
            "supersessionPriorStatus": None,
            "supersessionLockedIn": None,
            "supersessionLockedInBy": None,
            "supersessionUpdatedAt": None,
            "supersessionPriorConfidence": None,
            "supersessionPriorAlpha": None,
            "supersessionPriorBeta": None,
        }
        if _has_saved_belief:
            patches[top].update(_saved_belief)
        elif top_decayed_belief:
            for _belief_key in VACUITY_BELIEF:
                patches[top][_belief_key] = None
    for pid, ev in times.items():
        if ev and ev["field"] != "validFrom" and props[pid].get("validFromPrecision") != "unknown":
            patches.setdefault(pid, {}).update({"validFrom": ev["value"]})
    def _undated_bound(old, newer):
        from .sdk import _WRITER_CLOCK, _supersede_window_start_source
        from .search_engine import _created_sort_key
        # Derive from the immediate undated successor's createdAt first so the
        # same records converge on the same window in every arrival order; a
        # settled existing bound is only the fallback when that createdAt is
        # not orderable (the #5360 writer-clock case).
        resolved = _supersede_window_start_source(
            None, props[newer].get("createdAt"))
        if resolved is not _WRITER_CLOCK:
            return None, resolved
        existing = old.get("validTo")
        if (existing is not None
                and _created_sort_key(existing)[0] == 0):
            return old.get("validToPrecision"), existing
        return None, now

    pairs = list(pairwise(order))
    computed: list = [None] * len(pairs)
    for idx in range(len(pairs) - 1, -1, -1):
        older, newer = pairs[idx]
        old = props[older]
        clock = times[newer]
        next_hop = computed[idx + 1] if idx + 1 < len(pairs) else None
        next_bound = next_hop[3] if next_hop is not None else None
        if old.get("validToPrecision") == "unknown":
            # #2350/#9202: an explicitly undatable end stays undated; never
            # replace it with a fabricated clock bound.
            precision, bound = "unknown", None
        elif clock:
            precision, bound = clock["precision"], clock["value"]
        else:
            # Match the canonical undated-successor bound so both arrival
            # orders converge on the same historical window (#5360).
            precision, bound = _undated_bound(old, newer)
            # Monotone chain: an undated successor's bound may not run past
            # the next hop's bound (a later dated claim's start); re-derive it
            # from that bound instead of keeping a stale createdAt/writer bound.
            bound_epoch = _orderable_epoch(bound) if bound is not None else None
            next_epoch = (_orderable_epoch(next_bound)
                          if next_bound is not None else None)
            if (bound_epoch is not None and next_epoch is not None
                    and bound_epoch > next_epoch):
                bound = next_bound
                precision = next_hop[2]
        if precision == "unknown":
            bound = None
        replaced = (newer, older) not in edges or old.get("supersessionCandidateId") != newer
        rewritten = replaced or older in pending or old.get("validTo") != bound
        computed[idx] = (older, newer, precision, bound, replaced, rewritten)

    # Window invariants, fail-closed: a rewritten hop's bound may not precede
    # the predecessor's own start (inverted) nor run past the next hop's bound
    # (a non-monotone chain would overlap its later dated successor).
    for idx, hop in enumerate(computed):
        older, bound, rewritten = hop[0], hop[3], hop[5]
        if not rewritten or bound is None:
            continue
        bound_epoch = _orderable_epoch(bound)
        if bound_epoch is None:
            continue
        old = props[older]
        older_start = old.get("validFrom")
        if _orderable_epoch(older_start) is None and times[older] is not None:
            older_start = times[older]["value"]
        older_epoch = _orderable_epoch(older_start)
        if older_epoch is not None and bound_epoch < older_epoch:
            raise ValueError(
                "reconciliation would persist an inverted window — "
                f"bound {bound!r} precedes predecessor start {older_start!r}")
        if idx + 1 < len(computed):
            next_bound = computed[idx + 1][3]
            next_epoch = (_orderable_epoch(next_bound)
                          if next_bound is not None else None)
            if next_epoch is not None and bound_epoch > next_epoch:
                raise ValueError(
                    "reconciliation would persist a non-monotone window — "
                    f"bound {bound!r} exceeds the next hop's {next_bound!r}")

    for older, newer, precision, bound, replaced, _rewritten in computed:
        old = props[older]
        changed |= replaced or old.get("validTo") != bound or old.get("validToPrecision") != precision
        if replaced or older in pending:
            if older in pending:
                sdk._assert_lifecycle_guard(older, method="supersession", role="source")
                target_guard = sdk._assert_lifecycle_guard(
                    top, method="supersession", role="target",
                    refuse_terminal=not revive_top)
                if revive_top and (target_guard or {}).get("status") != "superseded":
                    raise ValueError(
                        "temporal reconciliation revival target must be superseded")
            if claim_class.blocks_override(classes.get(newer), classes.get(older)):
                raise ValueError(claim_class.supersede_refusal(old_id=older, new_id=newer))
            if old.get("supersessionLockedIn") and older not in pending:
                raise ValueError("cannot rewrite a locked transition")
            if older in pending:
                patches.setdefault(older, {}).update({
                    "supersessionPriorConfidence": old.get("confidence"),
                    "supersessionPriorAlpha": old.get("posterior_alpha"),
                    "supersessionPriorBeta": old.get("posterior_beta"),
                })
            outgoing, incoming = _transition(proj, older, newer, props, now)
            if outgoing["supersessionBand"] != BAND_SETTLED:
                if older not in pending:
                    raise ValueError("replacement of historical transition is contested")
                incoming.update(
                    temporal_candidate=True, temporal_target_id=older,
                    reviewDecision=props[newer].get("reviewDecision") or "queued",
                    reviewConfidence=outgoing["supersessionConfidence"],
                    reviewDecisionAt=props[newer].get("reviewDecisionAt") or now,
                    supersessionSources=outgoing["supersessionSources"],
                )
                outgoing["reviewVerdictCandidate"] = newer
                challenge = _Plan(order, [], {older: outgoing, newer: incoming}, [])
                with _live_write_scope("temporal_reconciliation"):
                    if challenge.commit(sdk, proj, {}):
                        challenge.apply(proj)
                    else:
                        sdk._mark_cache_skipped_write()
                return {"handled": True, "applied": True, "contested": True}
            patches.setdefault(older, {}).update(outgoing)
            patches.setdefault(newer, {}).update(incoming)
        hops.append(dict(id=older, new_id=newer, valid_from=bound, valid_to=bound,
                         valid_to_precision=precision, expired_at=old.get("expiredAt") or now,
                         recorded_ts=now))
    # Converge each claim's chain pointers on the computed order so arrival
    # order cannot leave a stale candidate/target pointer behind.
    for idx, pid in enumerate(order):
        expected_next = order[idx + 1] if idx + 1 < len(order) else None
        expected_prev = order[idx - 1] if idx else None
        if props[pid].get("supersessionCandidateId") != expected_next:
            patches.setdefault(pid, {})["supersessionCandidateId"] = expected_next
            changed = True
        if props[pid].get("supersessionTargetId") != expected_prev:
            patches.setdefault(pid, {})["supersessionTargetId"] = expected_prev
            changed = True
    if not changed and not patches:
        return {"handled": True, "applied": False}
    plan = _Plan(order, hops, patches, pending, revive_top=revive_top)
    with _live_write_scope("temporal_reconciliation"):
        if pending:
            sdk._supersede_point(
                pending[0], top, _bypass_probabilistic_gate=True, _reconciliation=plan,
            )
        elif plan.commit(sdk, proj, {}):
            plan.transfer_operators(proj)
            plan.apply(proj)
        else:
            sdk._mark_cache_skipped_write()
        if plan.folded:
            sdk._get_ep().invalidate_messages(order)
            sdk._get_ep().invalidate_factor_messages(order)
            sdk._mark_dirty(order)
    return {"handled": True, "applied": True, "live": top, "chain": order}
