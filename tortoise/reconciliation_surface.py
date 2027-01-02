"""Deferred reconciliation engines for the MCP v2 ``reconcile`` toolset (#17545).

This module composes the existing canonical-drift, dedup, entity-resolution,
supersession and inbox engines rather than duplicating them. It is the shared
implementation behind the public ``TortoiseSDK`` methods and the MCP deferred
handlers introduced by AD-6i / AD-5:

  read:  list_merge_candidates, list_link_suggestions, list_drift,
         review_reconciliation
  write: add_drift_evidence, corroborate_supersession, triage_drift
  admin: merge_entities, unmerge_entity, writeback_drift

Every read path preserves the ``#438`` read-only contract (review queues never
write), every signal path enforces caller visibility before evaluation
(``#16596`` / §8), and every destructive/external mutation carries the ``#9660``
two-step preview → short-lived ``confirmation`` token protocol.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from . import deletion
from .canonical_drift import (
    _is_visible_to_caller,
    _require_binding,
    _resolve_visibility_scope,
    dismiss_drift,
    list_drift_queue,
    perform_drift_writeback,
    restore_drift,
    set_drift_snooze,
)
from .canonical_drift import (
    add_drift_evidence as _add_drift_evidence,
)
from .ep_visibility import resolve_visible_ids
from .sense_making import build_workspace_url

_ROW_ID_KEYS = (
    "id", "candidate_id", "existing_id", "target_id", "survivor_id", "merged_id",
    "from", "to", "from_id", "to_id", "src", "dst", "src_source",
    "dst_source", "via", "operator_id", "operatorId", "peer_id",
    "dependent_id", "entity_id", "source_id",
)


_DETAIL_ID_KEYS = (
    *_ROW_ID_KEYS,
    "stale_endpoint", "contested_endpoint", "successor",
)


def _row_ids(value: Any) -> list[str]:
    """Collect graph identifiers named by a row (top-level and ``detail``).

    External-handle metadata such as ``matched_external_ids`` entries carries
    provider handles (``{"provider": ..., "id": ...}``), not graph node ids, and
    must never cause a visible entity row to be dropped.
    """
    if not isinstance(value, Mapping):
        return []
    out: list[str] = []
    for key in _ROW_ID_KEYS:
        val = value.get(key)
        if isinstance(val, str) and val and val != "direct":
            out.append(val)
    for collection_key in ("lenses", "tied_with"):
        values = value.get(collection_key)
        if isinstance(values, (list, tuple)):
            for item in values:
                if isinstance(item, str) and item and item != "direct":
                    out.append(item)
    detail = value.get("detail")
    if isinstance(detail, Mapping):
        for key in _DETAIL_ID_KEYS:
            val = detail.get(key)
            if isinstance(val, str) and val and val != "direct":
                out.append(val)
    return out


def _visible_rows(
    rows: list[dict[str, Any]],
    *,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Drop rows that name any id hidden from the active caller scope."""
    visibility, vis = _resolve_visibility_scope(visibility, visible_ids)
    if visibility is None and vis is None:
        return rows
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if any(
            not _is_visible_to_caller(eid, visibility=visibility, vis_set=vis)
            for eid in _row_ids(row)
        ):
            continue
        out.append(dict(row))
    return out


def _digest(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _verify_confirmation(token: str | None, digest: str, *, action: str) -> None:
    if not token:
        raise ValueError(
            f"{action}: confirmation is required — call once with dry_run=True "
            "to preview and obtain a short-lived token"
        )
    try:
        deletion.verify(token, target=digest)
    except deletion.ConfirmationExpired as exc:
        raise ValueError(
            f"{action}: confirmation has expired — preview again for a fresh token"
        ) from exc
    except deletion.ConfirmationInvalid as exc:
        raise ValueError(
            f"{action}: confirmation does not match the current state — preview "
            "again; nothing was written"
        ) from exc


def _hosted_url(kind: str, entity_id: str | None, *, graph_id: str | None,
                drawer: str | None, hosted: bool) -> str | None:
    try:
        return build_workspace_url(
            kind, entity_id, graph_id=graph_id, drawer=drawer, hosted=hosted
        )
    except Exception:
        return None


# ── Read toolset ─────────────────────────────────────────────────────────────

def list_merge_candidates(
    sdk: Any,
    *,
    candidate_type: str = "entity",
    limit: int = 50,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Entity and content dedup queues from ``review_link_candidates(kind='dedup')``."""
    kind = (candidate_type or "entity").strip().lower()
    if kind not in ("entity", "content", "both"):
        raise ValueError("candidate_type must be 'entity', 'content' or 'both'")
    cap = max(1, min(int(limit), 200))
    if kind == "both":
        rows: list[dict[str, Any]] = []
        for arm in ("entity", "content"):
            part = sdk._review_link_candidates(
                kind="dedup", candidate_type=arm, limit=cap
            )
            rows.extend(_visible_rows(
                list(part or []), visibility=visibility, visible_ids=visible_ids
            ))
        rows = rows[:cap]
    else:
        part = sdk._review_link_candidates(
            kind="dedup", candidate_type=kind, limit=cap
        )
        rows = _visible_rows(
            list(part or []), visibility=visibility, visible_ids=visible_ids
        )[:cap]
    return {
        "items": rows,
        "count": len(rows),
        "candidate_type": kind,
        "read_only": True,
    }


def list_link_suggestions(
    sdk: Any,
    *,
    kind: str = "all",
    mode: str = "both",
    scope: str | None = None,
    limit: int = 20,
    threshold: float | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Missing/stale link suggestions (connections) and cross-source pairs (cross_lens).

    Strictly read-only (#438): both underlying arms only surface candidates and
    never assert an edge.
    """
    arm = (kind or "all").strip().lower()
    if arm not in ("all", "connections", "cross_lens"):
        raise ValueError("kind must be 'all', 'connections' or 'cross_lens'")
    if threshold is not None:
        threshold = float(threshold)
        if not (0.0 <= threshold <= 1.0):
            raise ValueError("threshold must be 0.0-1.0")
    cap = max(1, min(int(limit), 200))
    out: dict[str, Any] = {"kind": arm, "read_only": True}
    total = 0
    if arm in ("all", "connections"):
        conn = sdk._review_link_candidates(
            kind="connections", mode=mode, scope=scope, limit=cap,
            threshold=threshold,
        )
        conn = dict(conn or {})
        for section in ("add", "prune"):
            if isinstance(conn.get(section), list):
                conn[section] = _visible_rows(
                    conn[section], visibility=visibility,
                    visible_ids=visible_ids,
                )
                total += len(conn[section])
        out["connections"] = conn
    if arm in ("all", "cross_lens"):
        cross = sdk._review_link_candidates(
            kind="cross_lens", limit=cap, threshold=threshold
        )
        cross = dict(cross or {})
        if isinstance(cross.get("candidates"), list):
            cross["candidates"] = _visible_rows(
                cross["candidates"], visibility=visibility,
                visible_ids=visible_ids,
            )
            total += len(cross["candidates"])
            cross["count"] = len(cross["candidates"])
            scoped = _resolve_visibility_scope(visibility, visible_ids)
            if scoped[0] is not None or scoped[1] is not None:
                # Pre-filter truncation says nothing safe about the visible
                # candidate set; omit it under a restrictive scope.
                cross.pop("truncated", None)
        out["cross_lens"] = cross
    out["count"] = total
    return out


def list_drift(
    sdk: Any,
    *,
    limit: int = 50,
    graph_id: str | None = None,
    hosted: bool = False,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Caller-visible canonical drift queue with symmetric evidence counts."""
    res = list_drift_queue(
        sdk,
        visibility=visibility,
        visible_ids=visible_ids,
        limit=max(1, min(int(limit), 200)),
        graph_id=graph_id,
        hosted=hosted,
    )
    return {**res, "read_only": True}


def review_reconciliation(
    sdk: Any,
    *,
    limit: int = 10,
    graph_id: str | None = None,
    hosted: bool = False,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Unified merge-candidate + active-drift summary for human/agent review."""
    cap = max(1, min(int(limit), 100))
    merge_entity: dict[str, Any] = {"items": [], "count": 0}
    merge_content: dict[str, Any] = {"items": [], "count": 0}
    # A scan failure must propagate: an empty queue is a measurement, never a
    # stub (#12047), and the MCP/hosted wrapper scrubs the propagated error.
    merge_entity.update(
        list_merge_candidates(
            sdk, candidate_type="entity", limit=cap,
            visibility=visibility, visible_ids=visible_ids,
        )
    )
    merge_content.update(
        list_merge_candidates(
            sdk, candidate_type="content", limit=cap,
            visibility=visibility, visible_ids=visible_ids,
        )
    )
    drift = list_drift(
        sdk, limit=cap, graph_id=graph_id, hosted=hosted,
        visibility=visibility, visible_ids=visible_ids,
    )
    n_entity = int(merge_entity.get("count") or 0)
    n_content = int(merge_content.get("count") or 0)
    n_drift = int(drift.get("total") or drift.get("count") or 0)
    lines = [
        "Reconciliation review",
        f"Merge candidates: {n_entity} entity, {n_content} content",
        f"Active drift: {n_drift} item(s)",
    ]
    for row in (merge_entity.get("items") or [])[:cap]:
        title = row.get("name") or row.get("id") or "candidate"
        target = row.get("existing_name") or row.get("existing_id") or ""
        lines.append(
            f"- merge: {title} → {target} ({row.get('similarity')})"
            if target else f"- merge: {title}"
        )
    for row in (drift.get("items") or [])[:cap]:
        lines.append(
            f"- drift: {row.get('entity_name') or row.get('entity_id')} — "
            f"{row.get('headline')} (reality {row.get('reality_confidence')})"
        )
    text = "\n".join(lines)
    return {
        "summary": text,
        "text": text,
        "merge_candidates": {"entity": merge_entity, "content": merge_content},
        "drift": drift,
        "counts": {
            "merge_entity": n_entity,
            "merge_content": n_content,
            "drift": n_drift,
        },
        "workspace_url": _hosted_url(
            "data-model", None, graph_id=graph_id, drawer="clarify",
            hosted=hosted,
        ),
        "read_only": True,
    }


# ── Write toolset ────────────────────────────────────────────────────────────

def add_drift_evidence(
    sdk: Any,
    entity_id: str,
    *,
    stance: str,
    text: str,
    source_url: str | None = None,
    source_kind: str = "document",
    tier: str | None = None,
    observed_at: str | None = None,
) -> dict[str, Any]:
    """Attach confirming or contradicting probabilistic drift evidence."""
    return _add_drift_evidence(
        sdk,
        entity_id,
        stance=stance,
        text=text,
        source_url=source_url,
        source_kind=source_kind,
        tier=tier,
        observed_at=observed_at,
    )


def _enrich_supersession_sources(
    sdk: Any,
    sources: Sequence[Any],
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> list[Any]:
    """Resolve source ids/urls to their :Source props so credibility tiers count."""
    from .probabilistic_supersession import _source_is_visible

    proj = sdk._get_proj()
    out: list[Any] = []
    for raw in sources or ():
        if isinstance(raw, Mapping):
            entry = dict(raw)
            if _source_is_visible(
                entry, visibility=visibility, vis_set=vis_set
            ):
                # Keep canonical identities intact for persisted/evaluation
                # dedup; response redaction happens in the evaluation layer.
                out.append(entry)
            continue
        key = str(raw or "").strip()
        if not key:
            continue
        try:
            rows = proj.g.ro_query(
                "MATCH (s:Source) WHERE s.id = $key OR s.url = $key "
                "RETURN properties(s) LIMIT 1",
                params={"key": key},
            ).result_set
            props = dict(rows[0][0]) if rows and rows[0] else None
        except Exception:
            props = None
        if props:
            props.setdefault("id", key)
            # Either the caller-supplied identity or any Source identity may
            # be the visible one; redact the hidden counterpart rather than
            # discarding visible evidence.
            if _source_is_visible(props, visibility=visibility, vis_set=vis_set):
                out.append(props)
        elif _is_visible_to_caller(key, visibility=visibility, vis_set=vis_set):
            out.append(key)
    return out


def corroborate_supersession(
    sdk: Any,
    old_id: str,
    new_id: str,
    *,
    sources: Sequence[Any] = (),
    verifications: int = 0,
    challenge_is_decision: bool = False,
    visibility: Any = None,
) -> dict[str, Any]:
    """Attach confirming/contesting evidence to a probabilistic supersession."""
    if not isinstance(old_id, str) or not old_id.strip():
        raise ValueError("old_id is required")
    if not isinstance(new_id, str) or not new_id.strip():
        raise ValueError("new_id is required")
    if int(verifications) < 0:
        raise ValueError("verifications must be >= 0")
    from .probabilistic_supersession import _resolve_node
    from .probabilistic_supersession import (
        corroborate_supersession as _corroborate,
    )

    visibility, vis_set = _resolve_visibility_scope(visibility)
    proj = sdk._get_proj()
    for raw_id in (old_id, new_id):
        resolved = _resolve_node(proj, raw_id)
        if resolved is None:
            raise ValueError(f"Supersession target not found: {raw_id!r}")
        canonical = str(resolved[3])
        if not _is_visible_to_caller(
            canonical, visibility=visibility, vis_set=vis_set
        ):
            raise ValueError(f"Supersession target not found: {raw_id!r}")
    enriched = _enrich_supersession_sources(
        sdk, sources, visibility=visibility, vis_set=vis_set
    )
    return _corroborate(
        sdk,
        old_id,
        new_id,
        sources=enriched,
        verifications=int(verifications),
        challenge_is_decision=bool(challenge_is_decision),
        visibility=visibility,
    )


def triage_drift(
    sdk: Any,
    entity_id: str,
    *,
    action: str,
    reason: str | None = None,
    actor_id: str | None = None,
    visibility: Any = None,
) -> dict[str, Any]:
    """Reversible drift triage: snooze, dismiss, or restore."""
    verb = (action or "").strip().lower()
    if verb not in ("snooze", "dismiss", "restore"):
        raise ValueError("action must be 'snooze', 'dismiss' or 'restore'")
    if verb == "snooze":
        return set_drift_snooze(
            sdk, entity_id, snoozed=True, actor_id=actor_id, reason=reason,
            visibility=visibility,
        )
    if verb == "dismiss":
        return dismiss_drift(
            sdk, entity_id, actor_id=actor_id, reason=reason,
            visibility=visibility,
        )
    return restore_drift(
        sdk, entity_id, actor_id=actor_id, reason=reason, visibility=visibility
    )


# ── Admin toolset ────────────────────────────────────────────────────────────

def merge_entities(
    sdk: Any,
    candidate_id: str,
    *,
    action: str = "merge",
    target_id: str | None = None,
) -> dict[str, Any]:
    """Approve or reject a merge candidate, preserving MergeReceipt provenance."""
    verb = (action or "merge").strip().lower()
    if verb not in ("merge", "reject"):
        raise ValueError("action must be 'merge' or 'reject'")
    if target_id is not None and verb != "merge":
        raise ValueError("target_id is only valid with action='merge'")
    if target_id is not None and str(target_id) == str(candidate_id):
        raise ValueError("cannot merge an entity into itself")
    vis_set = resolve_visible_ids()
    if not _is_visible_to_caller(str(candidate_id), vis_set=vis_set):
        raise ValueError(f"No point {candidate_id!r}")
    if target_id is not None and not _is_visible_to_caller(
        str(target_id), vis_set=vis_set
    ):
        raise ValueError(f"No entity {target_id!r}")
    res = sdk._approve_merge(
        candidate_id, action=verb, target_id=target_id
    )
    out = dict(res or {})
    out["reconciliation_action"] = verb
    out.setdefault("candidate_id", candidate_id)
    return out


def _unmerge_preview(
    sdk: Any,
    merged_id: str | None,
    merge_id: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve and validate a merge receipt without mutating anything."""
    if not merged_id and not merge_id:
        raise ValueError("unmerge_entity requires merged_id or merge_id")
    from .entity_resolver import get_merge_receipt, merge_receipt_is_anchored

    graph = sdk._get_proj().g
    vis = resolve_visible_ids()
    if vis is not None:
        if merged_id is not None and not _is_visible_to_caller(
            str(merged_id), vis_set=vis
        ):
            raise ValueError(
                f"No recorded merge provenance receipt found for entity {merged_id!r}"
            )
        scoped = get_merge_receipt(
            graph, merged_id=merged_id, merge_id=merge_id, visible_ids=vis
        )
        if scoped is None:
            raise ValueError(
                f"No recorded merge provenance receipt found for entity {merged_id!r}"
                if merged_id else
                f"No recorded merge provenance receipt found for merge_id={merge_id!r}"
            )
        raw = get_merge_receipt(
            graph, merged_id=merged_id, merge_id=merge_id, _unfiltered=True
        )
    else:
        scoped = get_merge_receipt(
            graph, merged_id=merged_id, merge_id=merge_id
        )
        raw = scoped
    if raw is None or scoped is None:
        raise ValueError(
            f"No recorded merge provenance receipt found for entity {merged_id!r}"
            if merged_id else
            f"No recorded merge provenance receipt found for merge_id={merge_id!r}"
        )
    rec_merge_id = str(raw.get("merge_id") or "")
    rec_merged_id = str(raw.get("merged_id") or "")
    rec_survivor_id = str(raw.get("survivor_id") or "")
    if merged_id is not None and str(merged_id) != rec_merged_id:
        raise ValueError(
            f"Merge receipt {rec_merge_id!r} belongs to merged entity "
            f"{rec_merged_id!r}, not {merged_id!r} — refusing to reverse"
        )
    if not merge_receipt_is_anchored(graph, raw):
        raise ValueError(
            f"Merge receipt {rec_merge_id!r} is not recorded on merged entity "
            f"{rec_merged_id!r} or the survivor's merge_history — refusing "
            "to reverse unanchored receipt"
        )
    if raw.get("reversed") is True:
        raise ValueError(
            f"Merge {rec_merge_id!r} ({rec_merged_id!r} -> {rec_survivor_id!r}) "
            "was already reversed — refusing duplicate reversal"
        )
    # Display fields come from the caller-scoped receipt (hidden aliases,
    # external ids, dependents and edge peers are already filtered); the raw
    # receipt is used only to bind the confirmation token.
    receipt_view = scoped
    preview = {
        "merge_id": rec_merge_id,
        "merged_id": rec_merged_id,
        "survivor_id": rec_survivor_id,
        "would_restore": {
            "aliases_removed": list(receipt_view.get("added_aliases") or []),
            "external_ids_removed": list(receipt_view.get("added_external_ids") or []),
            "edges_restored": len(receipt_view.get("repointed_edges") or []),
            "dependents_restored": list(receipt_view.get("repointed_dependents") or []),
            "restored_status": str(receipt_view.get("prior_merged_status") or "live"),
        },
        "never_merge_guard_pair": [rec_merged_id, rec_survivor_id],
        "merge_receipt": scoped,
    }
    return preview, raw


def unmerge_entity(
    sdk: Any,
    merged_id: str | None = None,
    *,
    merge_id: str | None = None,
    dry_run: bool = False,
    confirmation: str | None = None,
    graph_id: str | None = None,
    hosted: bool = False,
) -> dict[str, Any]:
    """Two-step preview-confirm reversible unmerge (#16644, #17488, AD-5).

    The preview returns the blast radius and a short-lived token bound to the
    current receipt state; the confirmation reverses the merge, writes the
    symmetric ``never_merge`` guard and emits ``EntityMergeReversed`` so rebuild
    replay restores the same graph.
    """
    preview, raw = _unmerge_preview(sdk, merged_id, merge_id)
    digest = _digest(raw)
    if confirmation is None or dry_run:
        token = deletion.issue(digest, kind="unmerge_entity")
        summary = (
            f"About to reverse merge {preview['merge_id']} "
            f"({preview['merged_id']} → {preview['survivor_id']}): "
            f"{len(preview['would_restore']['aliases_removed'])} alias(es), "
            f"{preview['would_restore']['edges_restored']} edge(s), "
            f"{len(preview['would_restore']['dependents_restored'])} dependent(s) "
            "would be restored. Nothing has changed yet."
        )
        return {
            **preview,
            "action": "unmerge",
            "dry_run": True,
            "preview": True,
            "reversed": False,
            "confirmation": token,
            "expires_in": deletion.DEFAULT_TTL_SECONDS,
            "summary": summary,
            "warning": (
                "Reverses a recorded entity merge — the surviving record and the "
                "restored record are both written, and a never-merge guard is "
                "installed. Call again with the confirmation token to proceed."
            ),
        }
    _verify_confirmation(confirmation, digest, action="unmerge_entity")
    res = sdk._reverse_entity_merge(
        merged_id=preview["merged_id"], merge_id=preview["merge_id"]
    )
    from .entity_resolver import get_merge_receipt

    receipt = get_merge_receipt(
        sdk._get_proj().g,
        merged_id=preview["merged_id"],
        merge_id=preview["merge_id"],
        visible_ids=resolve_visible_ids(),
    )
    return {
        **res,
        "action": "unmerge",
        "dry_run": False,
        "preview": False,
        "confirmation_used": True,
        "merge_receipt": receipt,
        "workspace_url": _hosted_url(
            "entity", preview["merged_id"], graph_id=graph_id, drawer=None,
            hosted=hosted,
        ),
    }


def _writeback_snapshot(sdk: Any, entity_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope()
    canonical, labels, props, binding = _require_binding(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    from .canonical_drift import read_visible_drift_state

    state = read_visible_drift_state(
        proj,
        {**props, "id": canonical},
        labels=labels,
        visibility=visibility,
    ) or {}
    # ``perform_drift_writeback`` pushes only contradiction signals to the
    # external system; preview and digest bind exactly that payload, including
    # the target identity and the content fields the adapter receives.
    contradicting = sorted(
        (state.get("contradicting_signals") or []),
        key=lambda s: str(s.get("id") or ""),
    )
    signal_payload = [
        {
            "id": str(s.get("id") or ""),
            "text": s.get("text"),
            "credibility_tier": s.get("credibility_tier"),
            "observed_at": s.get("observed_at"),
        }
        for s in contradicting
    ]
    signal_ids = [s["id"] for s in signal_payload]
    digest_payload = {
        "entity_id": canonical,
        "system_key": binding.get("system_key"),
        "system_name": binding.get("system_name"),
        "external_id": binding.get("external_id"),
        "last_synced_at": binding.get("last_synced_at"),
        "official_state": binding.get("official_state"),
        "signals": signal_payload,
        "status": state.get("status"),
    }
    return digest_payload, {
        "entity_id": canonical,
        "system_name": binding.get("system_name"),
        "system_key": binding.get("system_key"),
        "external_id": binding.get("external_id"),
        "last_synced_at": binding.get("last_synced_at"),
        "official_state": binding.get("official_state"),
        "reality_confidence": state.get("reality_confidence", 1.0),
        "status": state.get("status"),
        "evidence_counts": state.get("evidence_counts", {}),
        "signal_count": len(signal_ids),
    }


def writeback_drift(
    sdk: Any,
    entity_id: str,
    *,
    reason: str | None = None,
    dry_run: bool = False,
    confirmation: str | None = None,
    actor_id: str | None = None,
    graph_id: str | None = None,
    hosted: bool = False,
) -> dict[str, Any]:
    """Two-step preview-confirm external writeback (``perform_drift_writeback``)."""
    digest_payload, preview = _writeback_snapshot(sdk, entity_id)
    digest = _digest(digest_payload)
    if confirmation is None or dry_run:
        token = deletion.issue(digest, kind="writeback_drift")
        summary = (
            f"About to push {preview['signal_count']} signal(s) for "
            f"{preview['external_id']} to {preview['system_name']}. "
            "Nothing has changed yet."
        )
        return {
            **preview,
            "action": "writeback",
            "dry_run": True,
            "preview": True,
            "confirmation": token,
            "expires_in": deletion.DEFAULT_TTL_SECONDS,
            "summary": summary,
            "warning": (
                "Pushes to the external canonical system; a confirmed re-sync "
                "advances lastSyncedAt. Call again with the confirmation token "
                "to proceed."
            ),
            "reversible": False,
        }
    _verify_confirmation(confirmation, digest, action="writeback_drift")
    res = perform_drift_writeback(
        sdk,
        preview["entity_id"],
        actor_id=actor_id,
        reason=reason,
    )
    return {
        **res,
        "dry_run": False,
        "preview": False,
        "confirmation_used": True,
        "workspace_url": _hosted_url(
            "entity", preview["entity_id"], graph_id=graph_id, drawer="drift",
            hosted=hosted,
        ),
    }


__all__ = [
    "add_drift_evidence",
    "corroborate_supersession",
    "list_drift",
    "list_link_suggestions",
    "list_merge_candidates",
    "merge_entities",
    "review_reconciliation",
    "triage_drift",
    "unmerge_entity",
    "writeback_drift",
]
