"""Compare concluded decisions after a committed belief refresh (#14404).

The selection door already records one decisionReading per option. Only
subsequent movement belongs in the passive event stream. No decision,
selection, confidence or replay-journal write is made here.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math

from . import event_record, event_store
from .decision_readings import stored_close_readings
from .ep_visibility import current_visibility_frame
from .lifecycle_vocabulary import names_a_decision
from .projection import DirectCacheWriteRefused
from .shared_state.events import SUPPORT_MOVED

_log = logging.getLogger(__name__)


def can_read_global_support() -> bool:
    """Action gates alone need not restrict the evidence a caller can see."""
    frame = current_visibility_frame()
    return frame is None or (
        frame.visible_ids is None and frame.all_spaces and frame.allow_raw_sources
        and frame.action_allowed("can_read")
    )


def _decisions(graph, affected: set[str]) -> dict[str, str]:
    # A draft option may participate only in a scenario. Its live evidence
    # can be in the committed window even when the option itself isn't.
    result = {}
    for pattern in (
        "(c)-[:consideredIn]->(d:Event)",
        "(c)<-[:IMPL|NAND]-(:Point {is_operator:true})-[:IMPL|NAND]->"
        "()-[:consideredIn]->(d:Event)",
        "(c)-[:IMPL|NAND]-()-[:consideredIn]->(d:Event)",
    ):
        rows = graph.ro_query(
            f"MATCH {pattern} WHERE coalesce(c.id,c.name) IN $ids "
            "AND d.status='live' AND d.endedAt IS NOT NULL "
            "RETURN DISTINCT coalesce(d.id,d.eventId), d.eventKind, d.endedAt",
            params={"ids": sorted(affected)},
        ).result_set
        for decision, kind, ended in rows:
            if decision and ended and names_a_decision(kind):
                result[decision] = ended
    return result


def _latest(proj, decisions: dict[str, str]) -> tuple[dict[str, dict], str]:
    latest = {}
    graph_writes = event_record.writes_to_graph()
    # A record-reading deployment can retain older baselines than its graph.
    # Include both homes there, but use the graph head for the append condition
    # because the mirror can lag a committed graph append.
    homes = (False, True) if graph_writes and event_record.reads_from_record() else (graph_writes,)
    for graph_only in homes:
        after = 0
        head = ""
        while page := event_store.read_after(
            proj, after, types=[SUPPORT_MOVED], limit=event_store.MAX_PAGE,
            _graph_only=graph_only, _support_lock=not graph_writes and after == 0,
        ):
            for event in page:
                decision = event["payload"]["id"]
                if decision in decisions and event["seq"] > latest.get(decision, {}).get("seq", 0):
                    latest[decision] = event
            after, head = page[-1]["seq"], page[-1]["event_id"]
    return latest, head


def _leader(scores: dict[str, float], tol: float) -> str | None:
    top = max(scores.values())
    leaders = [key for key, score in scores.items() if top - score <= tol]
    return leaders[0] if len(leaders) == 1 else None


def _movement(sdk, decision, ended, last, affected, epoch):
    rows = stored_close_readings(sdk, decision)
    if not rows or any(
        r.get("startedAt") != ended or r.get("unit") != "confidence"
        or r.get("readingBasis") != "scenario"
        or not r.get("readingBasisConverged") or not r.get("readingBasisEpVersionStable")
        for r in rows
    ):
        return None
    before = {r["optionId"]: r["value"] for r in rows}
    if len(before) != len(rows) or len({r["readingBasisEpVersion"] for r in rows}) != 1:
        return None
    reading_ids = sorted(r["eventId"] for r in rows)
    previous = None
    if last and last["payload"]["reading_ids"] == reading_ids:
        before = last["payload"]["now"]
        previous = last["event_id"]

    ranking = sdk._rank_options(decision)
    basis = ranking["basis"]
    now = {row["option_id"]: row["confidence"] for row in ranking["options"]}
    if (not ranking["selected"] or ranking["menu"]["selected_not_in_menu"]
            or ranking["infeasible"] or ranking["unresolved"]
            or now.keys() != before.keys() or len(now) != ranking["menu"]["size"]
            or basis["kind"] != "scenario" or not basis["converged"]
            or not basis["ep_version_stable"] or basis["ep_version"] != epoch):
        return None
    if any(v is None or not math.isfinite(v) or not 0 <= v <= 1
           for v in (*before.values(), *now.values())):
        return None

    # Solver precision, independent of any future notification policy.
    tol = max(basis["tol"], *(r["readingBasisTol"] for r in rows))
    delta = {key: score - before[key] for key, score in now.items()}
    if all(abs(change) <= tol for change in delta.values()):
        return None
    old, new = _leader(before, tol), _leader(now, tol)
    inputs = set(ranking["scope"]) | set(ranking["boundary"]["ids"])
    return {
        "id": decision, "selected": ranking["selected"], "closed_at": ended,
        "reading_ids": reading_ids, "previous_event_id": previous,
        "before": before, "now": now, "delta": delta,
        "leader_before": old, "leader_now": new,
        "leader_flipped": old is not None and new is not None and old != new,
        "evidence_ids": sorted((affected & inputs) - now.keys()),
        "ep_version": epoch, "scope_key": basis["scope_key"],
    }


def invalidate_comparisons(proj) -> None:
    """A posterior write can invalidate rankings even if it cannot publish."""
    try:
        event_store._begin_support_comparison(proj, invalidate_only=True)
    except DirectCacheWriteRefused:
        raise
    except Exception:
        _log.exception("Cannot invalidate in-flight decision comparisons")


def record_movements(sdk, dreamer, result: dict, *, publish: bool = True) -> None:
    """Invalidate after write-back. Only compare authorized, complete passes."""
    if not getattr(dreamer, "_last_belief_write_count", 0):
        return
    affected = set(result.get("affected_claims", ()))
    if result.get("total_affected"):
        affected = set(dreamer._last_affected_claims)
    try:
        proj = sdk._get_proj()
        if (not publish or not affected or not can_read_global_support()
                or getattr(dreamer, "_last_flush_skipped", False)
                or getattr(dreamer, "_last_boundary_refusal_count", 0)):
            invalidate_comparisons(proj)
            return
        generation = event_store._begin_support_comparison(proj)
        decisions = _decisions(proj.g, affected)
        if not decisions:
            return
        event_store.ensure_event_schema(proj)
        latest, head = _latest(proj, decisions)
        epoch = dreamer._last_run_ep_version
    except DirectCacheWriteRefused:
        raise
    except Exception:
        _log.exception("Cannot load decision comparisons after refresh")
        return
    for decision, ended in decisions.items():
        try:
            while sdk._ep_epoch() == epoch:
                payload = _movement(sdk, decision, ended, latest.get(decision), affected, epoch)
                if sdk._ep_epoch() != epoch:
                    break
                if payload is not None:
                    # After retention removes the last movement, different
                    # scores can again share the same close readings and parent.
                    key = [SUPPORT_MOVED, decision, payload["reading_ids"],
                           payload["previous_event_id"], payload["now"]]
                    event_id = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
                    try:
                        appended = event_store.append_event(
                            proj, event_store.next_seq(proj), SUPPORT_MOVED, payload, event_id,
                            mirror_tenant=getattr(sdk, "_record_tenant", None) or None,
                            _support_head=head, _support_snapshot=(epoch, generation),
                        )
                    except event_store.SupportParentChanged:
                        if sdk._ep_epoch() != epoch:
                            break
                        generation = event_store._support_generation(proj)
                        latest, head = _latest(proj, decisions)
                        continue
                    if appended:
                        head = event_id
                    break
                refreshed, current_head = _latest(proj, decisions)
                if current_head == head:
                    break
                latest, head = refreshed, current_head
        except DirectCacheWriteRefused:
            raise
        except Exception:
            _log.exception("Cannot record support movement for decision %s", decision)
