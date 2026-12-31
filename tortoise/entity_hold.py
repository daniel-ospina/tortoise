"""Durable HOLD_VETOED entity disambiguation queue + ``never_merge`` guard (#17488).

The extractor (§4.4 I1) holds every entity mention whose identity is unresolved
instead of asserting it ``new`` — but before this module a held mention was only
reported on the run result and dropped when the run ended.  This module gives
that hold a durable home in the graph (the same ``:ConsolidationClarify`` queue
the human Clarify surface reads) and the two explicit resolutions a reviewer
can choose:

* **Merge** — the mention IS the existing candidate entity: the rendering is
  recorded as an alias on that entity so a later capture binds it directly.
* **Keep Separate** — the mention is a DISTINCT entity: a node is created for
  it and a symmetric ``never_merge`` pair guard is written between the two so
  the automatic resolver and the dedup scan never re-propose the pair.

Unmerge (``POST /v1/sense-making/entities/{id}/unmerge``) uses the same
symmetric guard writer before ``reverse_entity_merge`` commits the reversal.
"""
from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from .entity_resolver import normalize_entity_name

HOLD_ITEM_KIND = "entity_hold"
_NEVER_MERGE_PROP = "never_merge_with"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _norm_mention(value: object) -> str:
    return normalize_entity_name(value or "")


def _as_id_list(raw: object) -> list[str]:
    """Normalise a stored id-list property (list, tuple, or JSON string)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except Exception:
            return [text]
        raw = parsed if isinstance(parsed, list) else ([parsed] if parsed else [])
    if isinstance(raw, (list, tuple, set)):
        out: list[str] = []
        for item in raw:
            if item is None:
                continue
            s = str(item).strip()
            if s and s not in out:
                out.append(s)
        return out
    s = str(raw).strip()
    return [s] if s else []


def locate_mention(
    mention: str,
    source_turns: Sequence[str] | None = None,
    narrative: str = "",
) -> tuple[str | None, dict[str, Any] | None]:
    """Find the source quote and character span for a held mention."""
    needle = str(mention or "").strip()
    if not needle:
        return None, None
    variants: list[str] = [needle.casefold()]
    folded = _norm_mention(needle)
    if folded and folded.casefold() not in variants:
        variants.append(folded.casefold())

    def _find(text: str) -> tuple[int, int]:
        low = text.casefold()
        for v in variants:
            pos = low.find(v)
            if pos >= 0:
                return pos, len(v)
        return -1, 0

    for idx, text in enumerate(source_turns or ()):
        if not isinstance(text, str) or not text:
            continue
        pos, match_len = _find(text)
        if pos < 0:
            continue
        end = pos + match_len
        quote = text[max(0, pos - 60):min(len(text), end + 60)].strip()
        return quote, {
            "start": pos,
            "end": end,
            "turn_index": idx,
            "text_length": len(text),
            "source": "session",
        }
    if isinstance(narrative, str) and narrative:
        pos, match_len = _find(narrative)
        if pos >= 0:
            end = pos + match_len
            quote = narrative[max(0, pos - 60):min(len(narrative), end + 60)].strip()
            return quote, {
                "start": pos,
                "end": end,
                "turn_index": None,
                "text_length": len(narrative),
                "source": "narrative",
            }
    return None, None


def _candidates_of(rec: Mapping[str, Any]) -> list[dict[str, str]]:
    raw = rec.get("candidates")
    out: list[dict[str, str]] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, Mapping) and item.get("id"):
                out.append({
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "kind": str(item.get("kind") or ""),
                })
    elif isinstance(raw, Mapping):
        raw = [raw]
        for item in raw:
            if isinstance(item, Mapping) and item.get("id"):
                out.append({
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "kind": str(item.get("kind") or ""),
                })
    if not out and rec.get("candidate_id"):
        out.append({
            "id": str(rec.get("candidate_id") or ""),
            "name": str(rec.get("candidate_name") or ""),
            "kind": str(rec.get("candidate_kind") or ""),
        })
    return [c for c in out if c["id"]]


def _hold_key(mention: str, kind: str, candidates: list[dict[str, str]]) -> str:
    ids = ",".join(sorted(c["id"] for c in candidates))
    return f"{_norm_mention(mention)}|{kind or ''}|{ids}"


def hold_identity(rec: Mapping[str, Any]) -> tuple[str, list[str]]:
    """The durable queue id and candidate set for one resolver verdict."""
    from .memory_consolidation import _stable_clarify_id

    candidates = _candidates_of(rec)
    key = _hold_key(str(rec.get("name") or "").strip(),
                    str(rec.get("kind") or "").strip(), candidates)
    return _stable_clarify_id(HOLD_ITEM_KIND, key), [c["id"] for c in candidates]


def persist_entity_holds(
    sdk: Any,
    held: Iterable[Mapping[str, Any]],
    *,
    session_id: str | None = None,
    story_arc: str = "",
    source_turns: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Persist held entity mentions as durable Clarify queue items.

    Idempotent per ``(mention, kind, candidate ids)``: re-ingesting the same
    mention re-uses its item id and never reopens a resolved/dismissed/snoozed
    item (``_upsert_clarify_item`` owns that policy).
    """
    from .memory_consolidation import (
        _upsert_clarify_item,
        compute_voi,
    )

    proj = sdk._get_proj()
    now_iso = _now_iso()
    # Anchor the hold to its capture session's turn points so a visibility
    # policy can admit or withhold it (ref-less holds fail closed).
    source_anchors: list[str] = []
    if session_id:
        try:
            rows = proj.g.ro_query(
                "MATCH (p:Point) WHERE p.id STARTS WITH $prefix "
                "RETURN p.id LIMIT 25",
                params={"prefix": f"{session_id}_t"},
            ).result_set
            source_anchors = [str(r[0]) for r in rows if r and r[0]]
        except Exception:
            source_anchors = []
    persisted: list[dict[str, Any]] = []
    for rec in held or ():
        if not isinstance(rec, Mapping):
            continue
        mention = str(rec.get("name") or "").strip()
        if not mention:
            continue
        mention_kind = str(rec.get("kind") or "").strip()
        candidates = _candidates_of(rec)
        quote, span = locate_mention(mention, source_turns, story_arc)
        if rec.get("quote") is not None and quote is None:
            quote = rec.get("quote")
            span = rec.get("span")
        reason = str(rec.get("reason") or "vetoed")
        target = candidates[0] if candidates else None
        if target and target.get("name"):
            summary = f'Is "{mention}" the same entity as "{target["name"]}"?'
        elif candidates:
            summary = f'Is "{mention}" the same entity as an existing entity?'
        else:
            summary = f'Should "{mention}" be added as a new entity?'
        payload: dict[str, Any] = {
            "mention": mention,
            "mention_kind": mention_kind,
            "hold_reason": reason,
            "vetoes": list(rec.get("vetoes") or []),
            "candidates": candidates,
            "candidate_id": target["id"] if target else None,
            "candidate_name": target["name"] if target else None,
            "source_quote": quote,
            "source_span": span,
            "session_id": session_id,
        }
        item_id, entity_ids = hold_identity(rec)
        confidence = 0.5
        impact = 0.8
        try:
            item_dict, active = _upsert_clarify_item(
                proj,
                item_id=item_id,
                kind=HOLD_ITEM_KIND,
                summary=summary,
                confidence=confidence,
                impact=impact,
                voi_score=compute_voi(impact, confidence),
                entity_ids=entity_ids,
                source_ids=source_anchors,
                payload=payload,
                pattern_key=f"{HOLD_ITEM_KIND}:{reason}",
                now_iso=now_iso,
            )
            persisted.append({
                "id": item_id,
                "mention": mention,
                "active": active,
                "item": item_dict,
            })
        except Exception as exc:
            persisted.append({
                "id": item_id,
                "mention": mention,
                "active": False,
                "error": f"{type(exc).__name__}: {exc}",
            })
    return {
        "count": sum(1 for r in persisted if "error" not in r and r.get("active")),
        "item_kind": HOLD_ITEM_KIND,
        "items": persisted,
    }


def _entity_row(
    sdk: Any, entity_id: str, *, target_label: str | None = None,
) -> dict[str, Any] | None:
    g = sdk._get_proj().g
    for label in ("Object", "Subject"):
        if target_label is not None and label != target_label:
            continue
        rows = g.query(
            f"MATCH (n:{label} {{id: $id}}) RETURN properties(n), labels(n)",
            params={"id": str(entity_id)},
        ).result_set
        if rows:
            props = dict(rows[0][0] or {})
            props["_label"] = label
            return props
    return None


def _live_entity_target(
    sdk: Any, entity_id: str, *, visibility: Any = None,
) -> tuple[str, dict[str, Any]]:
    """Resolve an entity id to its LIVE fixpoint, refusing terminal carriers.

    A hold's candidate can be merged away after the hold is queued — a
    ``resolved_from`` pointer must be followed to the survivor so resolution
    never writes aliases/guards onto a retired node. A genuinely ended carrier
    (terminal status/outdated/closed) is refused before any mutation.
    """
    from .live import is_terminal_status
    from .memory_consolidation import _is_id_admitted

    current = str(entity_id)
    seen: set[str] = set()
    while True:
        if current in seen:
            raise ValueError(f"resolved_from cycle at {current!r}")
        seen.add(current)
        row = _entity_row(sdk, current)
        if row is None:
            raise ValueError("Entity target not found")
        if not _is_id_admitted(current, visibility=visibility):
            from .sense_making import SenseMakingNotFoundError

            raise SenseMakingNotFoundError("Entity not found")
        nxt = row.get("resolved_from")
        if isinstance(nxt, str) and nxt and nxt != current:
            current = nxt
            continue
        if is_terminal_status(
            row.get("status"),
            bool(row.get("outdated")),
            is_closed=row.get("isClosed"),
            stage_slot=row.get("pipelineSlot"),
        ):
            raise ValueError(
                f"Entity {current!r} is terminal — refusing to resolve a hold "
                "onto an ended carrier")
        return current, row


def write_never_merge_guard(
    sdk: Any,
    first_id: str,
    second_id: str,
    *,
    reason: str = "",
    actor_id: str | None = None,
) -> dict[str, Any]:
    """Write a SYMMETRIC never-merge pair guard between two entities.

    Stored on both entities as ``never_merge_with`` plus the existing
    ``dedup_reviewed='reject'`` / ``dedup_rejected_targets`` verdict so both
    the dedup queue (``entity_resolver._pair_reviewed``) and the blocker
    (``entity_blocking``) refuse to re-pair them.
    """
    a_id = str(first_id or "").strip()
    b_id = str(second_id or "").strip()
    if not a_id or not b_id or a_id == b_id:
        raise ValueError("never_merge guard needs two distinct entity ids")
    a_row = _entity_row(sdk, a_id)
    b_row = _entity_row(sdk, b_id)
    if a_row is None:
        raise ValueError(f"No entity {a_id!r}")
    if b_row is None:
        raise ValueError(f"No entity {b_id!r}")
    return _write_guard_rows(sdk, a_row, b_row, reason=reason, actor_id=actor_id)


def _write_guard_rows(
    sdk: Any, a_row: dict[str, Any], b_row: dict[str, Any], *,
    reason: str, actor_id: str | None = None,
) -> dict[str, Any]:
    """Use the rows already selected by the hold or the merge receipt."""
    a_id, b_id = str(a_row["id"]), str(b_row["id"])
    now_iso = _now_iso()
    stored_guards: dict[str, list[str]] = {}
    for this_id, other_id, row in ((a_id, b_id, a_row), (b_id, a_id, b_row)):
        guarded = _as_id_list(row.get(_NEVER_MERGE_PROP))
        if other_id not in guarded:
            guarded.append(other_id)
        stored_guards[this_id] = guarded
        # Preserve a pre-existing target-less ("ambiguous set") reject: adding
        # a single-element target list would narrow its blanket suppression to
        # one pair and re-expose every third entity. The explicit never_merge
        # list still guards this pair in both directions.
        blanket_reject = (
            str(row.get("dedup_reviewed") or "") == "reject"
            and not _as_id_list(row.get("dedup_rejected_targets"))
            and row.get("dedup_target_id") is None
        )
        props: dict[str, Any] = {
            _NEVER_MERGE_PROP: guarded,
            "dedup_reviewed": "reject",
            "reviewed": True,
        }
        if not blanket_reject:
            rejected = _as_id_list(row.get("dedup_rejected_targets"))
            # Preserve a legacy single scalar reject target when migrating it
            # into the set-valued list (otherwise that earlier rejected pair
            # would be re-exposed).
            prior_scalar = row.get("dedup_target_id")
            if prior_scalar is not None and str(prior_scalar) not in rejected:
                rejected.append(str(prior_scalar))
            if other_id not in rejected:
                rejected.append(other_id)
            props["dedup_rejected_targets"] = rejected
            props["dedup_target_id"] = other_id
        sdk._update_merge_entity(this_id, row["_label"], **props)
    return {
        "guarded": True,
        "pair": [a_id, b_id],
        "never_merge_with": stored_guards,
        "reason": reason or "keep_separate",
        "actor_id": actor_id,
        "recorded_at": now_iso,
    }


def _is_stale_resolving(item: Mapping[str, Any]) -> bool:
    from .memory_consolidation import RESOLVING_LEASE_SECONDS

    if str(item.get("status") or "") != "resolving":
        return False
    updated = str(item.get("updated_at") or "")
    if not updated:
        return True
    try:
        ref = datetime.fromisoformat(updated.replace("Z", "+00:00"))
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=UTC)
    except Exception:
        return True
    return (datetime.now(UTC) - ref).total_seconds() >= RESOLVING_LEASE_SECONDS


def _claim_hold(proj: Any, item_id: str) -> None:
    """Atomically claim an open (or stale-resolving) hold before resolving it."""
    from .memory_consolidation import RESOLVING_LEASE_SECONDS

    now = datetime.now(UTC)
    now_iso = now.isoformat()
    stale_before = (now - timedelta(seconds=RESOLVING_LEASE_SECONDS)).isoformat()
    rows = proj.g.query(
        "MATCH (c:ConsolidationClarify {id: $cid}) "
        "WHERE coalesce(c.status, 'open') = 'open' "
        "   OR (c.status = 'resolving' AND (c.updatedAt IS NULL "
        "       OR c.updatedAt = '' OR c.updatedAt < $stale_before)) "
        "SET c.status = 'resolving', c.updatedAt = $now_iso "
        "RETURN count(c)",
        params={
            "cid": item_id, "now_iso": now_iso,
            "stale_before": stale_before,
        },
    ).result_set
    if not rows or int(rows[0][0] or 0) == 0:
        raise ValueError(f"Entity hold {item_id!r} is already being resolved")


def _mark_hold_resolved(
    proj: Any,
    item_id: str,
    *,
    action: str,
    resolved_entity_id: str | None,
    actor_id: str | None,
    now_iso: str,
    guard: dict[str, Any] | None = None,
) -> None:
    rows = proj.g.query(
        "MATCH (c:ConsolidationClarify {id: $cid}) "
        "WHERE coalesce(c.status, 'open') IN ['open', 'resolving'] "
        "SET c.status = 'accepted', "
        "    c.resolvedAction = $action, "
        "    c.resolvedAt = $now_iso, "
        "    c.resolvedEntityId = $resolved_entity_id, "
        "    c.acceptedBy = $actor_id, "
        "    c.updatedAt = $now_iso, "
        "    c.resolutionGuardJson = $guard_json "
        "RETURN count(c)",
        params={
            "cid": item_id,
            "action": action,
            "now_iso": now_iso,
            "resolved_entity_id": resolved_entity_id,
            "actor_id": actor_id or "",
            "guard_json": json.dumps(guard or {}),
        },
    ).result_set
    if not rows or int(rows[0][0] or 0) == 0:
        raise ValueError(f"Entity hold {item_id!r} is no longer resolvable")


def _load_hold_item(sdk: Any, item_id: str, *, visibility: Any = None) -> dict[str, Any]:
    from .memory_consolidation import _load_visible_clarify_item

    proj = sdk._get_proj()
    item = _load_visible_clarify_item(proj, item_id, visibility=visibility)
    if str(item.get("kind") or "") != HOLD_ITEM_KIND:
        raise ValueError(
            f"Clarify item {item_id!r} is kind {item.get('kind')!r}, not "
            f"{HOLD_ITEM_KIND!r}")
    if (str(item.get("status") or "open") != "open"
            and not _is_stale_resolving(item)):
        raise ValueError(
            f"Entity hold {item_id!r} is already {item.get('status')!r}")
    from .memory_consolidation import _is_id_admitted
    from .sense_making import SenseMakingNotFoundError

    for cand in _candidates_of(item.get("payload") or {}):
        if not _is_id_admitted(cand["id"], visibility=visibility):
            raise SenseMakingNotFoundError(
                f"Clarify item not found: {item_id!r}")
    return item


def _create_held_entity(sdk: Any, mention: str, mention_kind: str) -> str:
    """Mint a distinct identity even when the spelling matches a live holder."""
    from .ids import ulid
    from .subject_binding import is_subject_kind

    subject = is_subject_kind(mention_kind)
    props = {}
    if mention_kind:
        props["subjectKind" if subject else "objectKind"] = mention_kind
    created = sdk.create_entity(
        "subject" if subject else "object", mention,
        is_episodic=False, _server_id=ulid(), **props)
    entity_id = str(((created or {}).get("node") or {}).get("id") or "")
    if not entity_id:
        raise ValueError(f"could not create distinct entity for {mention!r}")
    return entity_id


def resolve_entity_hold_merge(
    sdk: Any,
    item_id: str,
    *,
    target_id: str | None = None,
    visibility: Any = None,
    actor_id: str | None = None,
    authorize: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Resolve a held mention as the SAME entity as one of its candidates."""
    from .alias_policy import entity_alias_key, union_entity_aliases

    proj = sdk._get_proj()
    item = _load_hold_item(sdk, item_id, visibility=visibility)
    payload = item.get("payload") or {}
    mention = str(payload.get("mention") or item.get("summary") or "").strip()
    if not mention:
        raise ValueError("entity hold carries no mention spelling")
    mention_kind = str(payload.get("mention_kind") or "").strip()
    candidates = _candidates_of(payload)
    candidate_ids = [c["id"] for c in candidates]
    if not candidate_ids:
        raise ValueError(
            "entity hold has no candidate entity to merge into; use Keep Separate")
    if len(candidate_ids) > 1 and not target_id:
        raise ValueError(
            "entity hold has multiple candidate entities — choose target_id")
    requested = str(target_id or candidate_ids[0]).strip()
    if requested not in candidate_ids:
        raise ValueError(
            f"target_id {requested!r} is not a candidate of this entity hold")
    # Follow a retired candidate to its live survivor (and refuse a terminal
    # carrier) BEFORE authorizing or mutating anything.
    chosen, row = _live_entity_target(
        sdk, requested, visibility=visibility)
    if authorize is not None:
        authorize(chosen)
    existing_aliases = row.get("aliases")
    if isinstance(existing_aliases, str):
        existing_aliases = [existing_aliases]
    elif not isinstance(existing_aliases, (list, tuple)):
        existing_aliases = []
    pre_keys = {entity_alias_key(a) for a in existing_aliases if a}
    mention_key = entity_alias_key(mention)
    already_aliased = mention_key in pre_keys
    alias_list = union_entity_aliases(
        list(existing_aliases),
        [mention],
        canonical_name=str(row.get("name") or ""),
        filter_generic=False,
    )
    added = [a for a in alias_list if entity_alias_key(a) not in pre_keys]
    # A same-spelling mention can never be recorded as an alias (the canonical
    # spelling is not an alias of itself), so a kind conflict would re-hold on
    # every later ingest. Record the reviewer's kind acceptance explicitly.
    accepted_kind = None
    accepted_to_write: list[str] | None = None
    effective_kind = mention_kind or str(
        row.get("objectKind") or row.get("subjectKind") or "").strip()
    record_preference = (
        _norm_mention(mention) == _norm_mention(row.get("name"))
        or len(candidate_ids) > 1
    )
    if effective_kind and record_preference:
        from .entity_verdict import accepted_kind_key

        accepted_keys = _as_id_list(row.get("acceptedMentionKinds"))
        key = accepted_kind_key(mention, effective_kind)
        if key not in accepted_keys:
            accepted_keys.append(key)
            accepted_to_write = accepted_keys
        accepted_kind = key
    # Never resolve a hold the resolver cannot see: if the mention is not an
    # alias (new or existing) and no kind acceptance was recorded (the alias was
    # dropped by the cap/length rule), marking it accepted would silently drop
    # every later ingest of the mention. Leave the hold open instead.
    if not added and not already_aliased and accepted_kind is None:
        raise ValueError(
            "cannot record this mention on the candidate entity — it is not a "
            "storable alias (alias cap or length bounds) and no kind acceptance "
            "applies; the hold stays open")
    if accepted_to_write is not None and accepted_kind is not None:
        from .memory_consolidation import _is_id_admitted

        for label in ("Object", "Subject"):
            rows = proj.g.ro_query(
                f"MATCH (n:{label}) WHERE n.id <> $chosen "
                "AND n.acceptedMentionKinds IS NOT NULL "
                "RETURN n.id, n.acceptedMentionKinds, n.resolved_from",
                params={"chosen": chosen},
            ).result_set
            for other_id, raw_acc, other_resolved in rows:
                if other_resolved:
                    continue
                other_s = str(other_id or "")
                if not _is_id_admitted(other_s, visibility=visibility):
                    continue
                if accepted_kind in _as_id_list(raw_acc):
                    raise ValueError(
                        f"mention preference {accepted_kind!r} is already "
                        f"accepted by entity {other_s!r} — refusing to record "
                        "a conflicting preference; the hold stays open")
    from .entity_resolver import _write_merge_provenance, apply_entity_merge

    # The held mention has no graph identity yet. Give it the same distinct
    # identity Keep Separate would create, then use the normal reversible
    # merge path. The hold id links back to all source occurrences without
    # copying restricted quotes into public entity history.
    prior = {key: row.get(key) for key in (
        "aliases", "acceptedMentionKinds", "merge_history", "canonical_name",
    )}
    _claim_hold(proj, item_id)
    entity_id = ""
    try:
        entity_id = _create_held_entity(sdk, mention, mention_kind)
        merged = apply_entity_merge(
            sdk, entity_id, chosen, method="clarify", similarity=1.0,
            hold_item_id=item_id, accepted_kind=accepted_kind)
        now_iso = _now_iso()
        _mark_hold_resolved(
            proj,
            item_id,
            action="merge",
            resolved_entity_id=chosen,
            actor_id=actor_id,
            now_iso=now_iso,
        )
    except Exception:
        if entity_id:
            with contextlib.suppress(Exception):
                _write_merge_provenance(sdk, chosen, row["_label"], **prior)
            with contextlib.suppress(Exception):
                sdk.delete_knowledge(entity_id)
        with contextlib.suppress(Exception):
            proj.g.query(
                "MATCH (c:ConsolidationClarify {id: $cid}) "
                "WHERE c.status = 'resolving' SET c.status = 'open'",
                params={"cid": item_id},
            )
        raise
    return {
        "item_id": item_id,
        "action": "merge",
        "status": "accepted",
        "target_id": chosen,
        "merged_id": entity_id,
        "merge_id": merged["merge_id"],
        "mention": mention,
        "added_aliases": merged["merge_receipt"]["added_aliases"],
        "accepted_kind": accepted_kind,
        "aliases": merged["aliases"],
        "resolved_at": now_iso,
    }


def resolve_entity_hold_keep_separate(
    sdk: Any,
    item_id: str,
    *,
    visibility: Any = None,
    actor_id: str | None = None,
    authorize: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Resolve a held mention as a DISTINCT entity and guard the pair."""
    proj = sdk._get_proj()
    item = _load_hold_item(sdk, item_id, visibility=visibility)
    payload = item.get("payload") or {}
    mention = str(payload.get("mention") or "").strip()
    if not mention:
        raise ValueError("entity hold carries no mention spelling")
    mention_kind = str(payload.get("mention_kind") or "").strip()
    candidates = _candidates_of(payload)
    candidate_ids = [c["id"] for c in candidates]
    # Validate every candidate row exists BEFORE creating the distinct entity
    # or writing any guard, so a stale/missing candidate cannot leave an orphan
    # entity or a partial guard behind on a failed request. Keep a snapshot of
    # the guard-owned props so a mid-loop failure can restore every candidate.
    _guard_fields = (
        _NEVER_MERGE_PROP, "dedup_rejected_targets", "dedup_target_id",
        "dedup_reviewed", "reviewed",
    )
    guard_snapshots: dict[str, tuple[str, dict[str, Any]]] = {}
    live_candidate_ids: list[str] = []
    for cid in candidate_ids:
        live_id, row = _live_entity_target(
            sdk, cid, visibility=visibility)
        if live_id not in live_candidate_ids:
            live_candidate_ids.append(live_id)
        if live_id in guard_snapshots:
            continue
        if authorize is not None:
            authorize(live_id)
        snap: dict[str, Any] = {}
        for field in _guard_fields:
            val = row.get(field)
            snap[field] = list(val) if isinstance(val, (list, tuple)) else val
        guard_snapshots[live_id] = (row["_label"], snap)
    _claim_hold(proj, item_id)
    entity_id = ""
    guards: list[dict[str, Any]] = []
    try:
        entity_id = _create_held_entity(sdk, mention, mention_kind)
        if entity_id in live_candidate_ids:
            raise ValueError(
                f"created entity {entity_id!r} is one of the hold's candidates — "
                "refusing a self-guard")
        for cid in live_candidate_ids:
            guards.append(write_never_merge_guard(
                sdk, entity_id, cid, reason="keep_separate", actor_id=actor_id))
        now_iso = _now_iso()
        _mark_hold_resolved(
            proj,
            item_id,
            action="keep_separate",
            resolved_entity_id=entity_id,
            actor_id=actor_id,
            now_iso=now_iso,
            guard={"never_merge_with": live_candidate_ids},
        )
    except Exception:
        # Roll back every mutation this call made: candidate guard writes, the
        # created entity (through the journaled delete path), and the claim.
        for cid, (label, snap) in guard_snapshots.items():
            with contextlib.suppress(Exception):
                sdk._update_merge_entity(cid, label, **snap)
        if entity_id:
            with contextlib.suppress(Exception):
                sdk.delete_knowledge(entity_id)
        with contextlib.suppress(Exception):
            proj.g.query(
                "MATCH (c:ConsolidationClarify {id: $cid}) "
                "WHERE c.status = 'resolving' SET c.status = 'open'",
                params={"cid": item_id},
            )
        raise
    return {
        "item_id": item_id,
        "action": "keep_separate",
        "status": "accepted",
        "entity_id": entity_id,
        "mention": mention,
        "mention_kind": mention_kind,
        "guarded_pairs": [g["pair"] for g in guards],
        "never_merge_with": live_candidate_ids,
        "resolved_at": now_iso,
    }

