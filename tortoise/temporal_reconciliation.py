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

import logging
from typing import Any

_logger = logging.getLogger(__name__)


def _writable(pid: object) -> bool:
    from .projection import _writable_id

    return isinstance(pid, str) and bool(pid) and _writable_id(pid)


def _node_props(proj: Any, pid: str) -> dict[str, Any] | None:
    rows = proj.g.query(
        "MATCH (n:Point {id:$id}) RETURN properties(n), ID(n) ORDER BY ID(n)",
        params={"id": pid},
    ).result_set
    if not rows:
        return None
    return dict(rows[0][0] or {})


def _orderable_epoch(value: object) -> float | None:
    """The instant ``value`` names on the repo's ONE ordering measure, or None.

    Uses ``search_engine._created_sort_key`` (the same measure the read path's
    window ordering and ``validity._names_an_instant`` use) so an unorderable
    or absent value names no instant and is never guessed at (#2349 / #6140).
    """
    if value is None:
        return None
    from .search_engine import _created_sort_key

    try:
        key = _created_sort_key(value)
    except Exception:
        return None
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
    try:
        rows = proj.g.query(
            "MATCH (p:Point {id:$id})-[:extractedFrom]->(s:Source) "
            "RETURN coalesce(s.url, ''), s.sourceDate "
            "ORDER BY coalesce(s.url, '')",
            params={"id": pid},
        ).result_set
    except Exception:
        rows = []
    best: tuple[float, str, object] | None = None
    for url, raw in rows or ():
        epoch = _orderable_epoch(raw)
        if epoch is None:
            continue
        cand = (epoch, str(url or ""), raw)
        if best is None or cand[0] > best[0] or (
            cand[0] == best[0] and cand[1] < best[1]
        ):
            best = cand
    if best is None:
        return None
    return {
        "epoch": best[0],
        "value": best[2],
        "precision": None,
        "field": "sourceDate",
    }


def _chain_order_key(
    proj: Any, pid: str, props: dict[str, Any] | None = None
) -> tuple[int, float, str]:
    """Total, arrival-independent order for a claim.

    A dated claim sorts by its evidence instant, tie-broken by the stable point
    id. An undated claim names no instant, so it keeps the ontology's open
    (beginning-of-time) start reading and sorts before dated claims; the id
    keeps the order deterministic rather than depending on insertion order.
    """
    ev = evidence_instant(proj, pid, props)
    if ev is not None:
        return (1, float(ev["epoch"]), str(pid))
    return (0, 0.0, str(pid))


def _lineage_ids(proj: Any, start_ids: list[str]) -> list[str]:
    """All Point ids connected to ``start_ids`` through CORRECTS (either way)."""
    seen: set[str] = set()
    frontier = {sid for sid in start_ids if isinstance(sid, str) and sid}
    out: set[str] = set(frontier)
    for _ in range(256):
        if not frontier:
            break
        rows = proj.g.query(
            "MATCH (n:Point)-[:CORRECTS]-(m:Point) WHERE n.id IN $ids "
            "RETURN DISTINCT m.id ORDER BY m.id",
            params={"ids": sorted(frontier)},
        ).result_set
        nxt: set[str] = set()
        for row in rows or ():
            mid = row[0] if row else None
            if isinstance(mid, str) and mid and mid not in out:
                nxt.add(mid)
        if not nxt:
            break
        out |= nxt
        seen |= frontier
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


def _emit_point_superseded(
    sdk: Any,
    older: str,
    newer: str,
    *,
    bound: object,
    precision: object,
    expired_at: str,
    now: str,
) -> None:
    sdk._emit_event(
        "PointSuperseded",
        id=older,
        new_id=newer,
        valid_from=bound,
        valid_to=bound,
        valid_to_precision=precision,
        expired_at=expired_at,
        recorded_ts=now,
    )


def _terminalize_claim(
    sdk: Any,
    proj: Any,
    older: str,
    newer: str,
    *,
    bound: object,
    precision: object,
    existing_props: dict[str, Any],
    already_terminal: bool,
    now: str,
) -> None:
    """Write the older claim's superseded state (journal-first, replayable)."""
    expired_at = (
        str(existing_props.get("expiredAt") or now)
        if already_terminal else now
    )
    _emit_point_superseded(
        sdk,
        older,
        newer,
        bound=bound,
        precision=precision,
        expired_at=expired_at,
        now=now,
    )
    if already_terminal:
        # Only the interval end / successor edge moved (interval split). The
        # terminal status, expiry and belief are already recorded.
        proj.g.query(
            "MATCH (n:Point {id:$id}) SET n.status = 'superseded', "
            "n.outdated = true, n.validTo = $vt, n.validToPrecision = $vtp, "
            "n.expiredAt = $ea, n.updatedAt = $now RETURN n.id",
            params={
                "id": older,
                "vt": bound,
                "vtp": precision,
                "ea": expired_at,
                "now": now,
            },
        )
        return
    from .live import decay_clause

    proj.g.query(
        "MATCH (n:Point {id:$id}) SET n.status = 'superseded', "
        "n.outdated = true, n.updatedAt = $now, n.validTo = $vt, "
        "n.validToPrecision = $vtp, n.expiredAt = $ea, "
        f"{decay_clause('n')} RETURN n.id",
        params={
            "id": older,
            "vt": bound,
            "vtp": precision,
            "ea": expired_at,
            "now": now,
        },
    )


def reconcile_point_supersession(
    proj: Any, sdk: Any, old_id: str, new_id: str,
) -> dict[str, Any] | None:
    """Insert a late-arriving historical Point claim in evidence-time order.

    Returns ``None`` when the ordinary supersession path should handle the
    pair (undated claims, a forward/newer successor, or a missing node). When
    the arriving claim is strictly older than the predecessor it references,
    the whole CORRECTS lineage is re-ordered by evidence time, the arriving
    claim is terminalized into its historical interval (``validTo`` bounded by
    its next newer neighbour) and today's live winner is left live.

    Returns ``{"handled": True, "applied": bool, ...}``.
    """
    if not (_writable(old_id) and _writable(new_id)) or old_id == new_id:
        return None
    props_old = _node_props(proj, old_id)
    props_new = _node_props(proj, new_id)
    if props_old is None or props_new is None:
        return None
    ev_old = evidence_instant(proj, old_id, props_old)
    ev_new = evidence_instant(proj, new_id, props_new)
    if ev_old is None or ev_new is None:
        # Undated claims carry no evidence time to order by — the ordinary
        # path keeps the caller's explicit direction (#2349 precision-honest).
        return None
    if float(ev_new["epoch"]) == float(ev_old["epoch"]):
        # Equal evidence instants are legal (zero-length window, #4021); keep
        # the record's explicit direction rather than tie-breaking across it.
        return None

    existing_lineage = _lineage_ids(proj, [old_id])
    if new_id in existing_lineage:
        # Already reconciled (idempotent re-delivery) — nothing new to write.
        return {"handled": True, "applied": False, "reason": "already-in-lineage"}
    # A terminal old with an unrelated successor is an existing overlap/replay
    # shape: let the ordinary fail-open path report/skip it.
    if _is_terminal(props_old) or _is_terminal(props_new):
        return None

    # Build the lineage's props once and enforce precision/semantics gates
    # before any write: every member must carry an orderable evidence instant
    # (undated claims keep the caller's explicit direction), and an already
    # terminal member must be a plain SUPERSEDEd one (never re-status an
    # invalidated/retracted/deprecated/deprecated-by-flag member as superseded).
    lineage = sorted(set(existing_lineage) | {new_id})
    props_by_id: dict[str, dict[str, Any]] = {}
    for pid in lineage:
        p = (props_old if pid == old_id else props_new if pid == new_id
             else _node_props(proj, pid))
        if p is not None:
            props_by_id[pid] = p
    lineage = [pid for pid in lineage if pid in props_by_id]
    if new_id not in lineage or old_id not in lineage:
        return None
    for pid in lineage:
        p = props_by_id[pid]
        if evidence_instant(proj, pid, p) is None:
            return None
        if _is_terminal(p) and str(p.get("status") or "").strip().lower() != "superseded":
            return None

    _new_epoch = float(ev_new["epoch"])
    _old_epoch = float(ev_old["epoch"])
    order = sorted(
        lineage, key=lambda pid: _chain_order_key(proj, pid, props_by_id[pid])
    )
    # Fast forward-append path: the arriving claim is already the newest in
    # this lineage and `old_id` is its live predecessor. Use the canonical
    # supersede write (including the #16672 probabilistic gate and edge
    # transfer); pass the evidence boundary when it came from `when` or
    # `:Source.sourceDate` (a stored `validFrom` is read directly by the door).
    # A numeric epoch cannot ride the kwarg (the door str()-es it), so it takes
    # the canonical custom path below and keeps its numeric bound directly.
    use_fast = _new_epoch > _old_epoch and order[-1] == new_id and order[-2] == old_id
    vf_kwarg = None
    if use_fast and ev_new["field"] != "validFrom":
        raw_bound = ev_new["value"]
        if isinstance(raw_bound, str) and raw_bound.strip():
            vf_kwarg = raw_bound
        else:
            use_fast = False
    if use_fast and not _is_terminal(props_old):
        sdk._supersede_point(old_id, new_id, valid_from=vf_kwarg)
        return {
            "handled": True,
            "applied": True,
            "inserted_historical": None,
            "live": new_id,
            "chain": order,
        }

    existing_edges = _intra_corrects_edges(proj, lineage)

    # Pre-write guards for every live lineage member that will be terminalized
    # (historical insert terminalizes the arriving claim; the numeric-bound
    # forward path terminalizes the old live claim). Mirrors the canonical
    # door: operator/lifecycle guard, #2351 claim-class override guard, and
    # the #16672 probabilistic gate (a Band 1/2 challenge must not terminalize
    # a grounded target).
    from . import claim_class as _claim_class
    from .probabilistic_supersession import evaluate_and_record_supersession

    pending_live = [
        pid for pid in order[:-1] if not _is_terminal(props_by_id[pid])
    ]
    for pid in pending_live:
        idx = order.index(pid)
        newer = order[idx + 1]
        sdk._assert_lifecycle_guard(pid, method="supersession", role="source")
        _classes = _claim_class.classes_for_ids(proj.g, [newer, pid])
        if _claim_class.blocks_override(
            _classes.get(newer), _classes.get(pid)
        ):
            raise ValueError(_claim_class.supersede_refusal(
                old_id=pid, new_id=newer))
        _settle, _prob = evaluate_and_record_supersession(
            sdk, pid, newer, label="Point")
        if not _settle:
            return {
                "handled": True,
                "applied": True,
                "contested": True,
                "inserted_historical": new_id if new_id != order[-1] else None,
                "live": order[-1],
                "chain": order,
            }

    from datetime import datetime, timezone

    from .projection import _live_write_scope

    now = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    changed: list[str] = []
    with _live_write_scope("temporal_reconciliation"):
        for idx, older in enumerate(order):
            if idx == len(order) - 1:
                continue
            newer = order[idx + 1]
            ev_newer = evidence_instant(proj, newer, props_by_id[newer])
            # Eligibility checked every member above, so a bound always exists.
            if ev_newer is None:
                return None
            bound = ev_newer["value"]
            precision = (
                ev_newer["precision"] if ev_newer["field"] == "validFrom"
                else None
            )
            older_props = props_by_id[older]
            already_terminal = _is_terminal(older_props)
            edge_ok = (newer, older) in existing_edges and not any(
                src != newer and tgt == older for src, tgt in existing_edges
            )
            value_ok = (
                str(older_props.get("validTo")) == str(bound)
                and older_props.get("validToPrecision") == precision
            )
            if already_terminal and edge_ok and value_ok:
                continue
            _terminalize_claim(
                sdk,
                proj,
                older,
                newer,
                bound=bound,
                precision=precision,
                existing_props=older_props,
                already_terminal=already_terminal,
                now=now,
            )
            changed.append(older)

        # Canonicalize the intra-lineage CORRECTS chain: exactly one edge from
        # each newer claim to its immediate chronological predecessor.
        if len(lineage) >= 2:
            proj.g.query(
                "MATCH (a:Point)-[r:CORRECTS]->(b:Point) "
                "WHERE a.id IN $ids AND b.id IN $ids DELETE r",
                params={"ids": sorted(lineage)},
            )
            for idx in range(len(order) - 1):
                older, newer = order[idx], order[idx + 1]
                proj.g.query(
                    "MATCH (a:Point {id:$newer}), (b:Point {id:$older}) "
                    "MERGE (a)-[:CORRECTS]->(b)",
                    params={"newer": newer, "older": older},
                )

    if changed:
        try:
            ep = sdk._get_ep()
            ep.invalidate_messages(changed)
            ep.invalidate_factor_messages(changed)
        except Exception:
            _logger.debug("temporal reconciliation EP invalidation failed", exc_info=True)
        try:
            sdk._mark_dirty(changed)
        except Exception:
            _logger.debug("temporal reconciliation mark_dirty failed", exc_info=True)

    return {
        "handled": True,
        "applied": True,
        "inserted_historical": new_id,
        "live": order[-1],
        "chain": order,
    }


def _is_terminal(props: dict[str, Any]) -> bool:
    from .live import is_terminal_status

    return is_terminal_status(
        props.get("status"),
        bool(props.get("outdated")),
        is_closed=props.get("isClosed"),
        stage_slot=props.get("pipelineSlot"),
    )
