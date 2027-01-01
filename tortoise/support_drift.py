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

from . import event_store
from .decision_readings import stored_close_readings
from .ep_visibility import current_visibility_frame
from .lifecycle_vocabulary import names_a_decision
from .projection import DirectCacheWriteRefused
from .shared_state.events import SUPPORT_MOVED

_log = logging.getLogger(__name__)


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


def _latest(proj, decisions: dict[str, str]) -> dict[str, dict]:
    # One paged walk per refresh, shared by all candidates. A fixed latest-N
    # window would silently reset quiet decisions to their original readings.
    latest = {}
    after = 0
    while True:
        page = event_store.read_after(proj, after, types=[SUPPORT_MOVED],
                                      limit=event_store.MAX_PAGE)
        if not page:
            return latest
        for event in page:
            payload = event["payload"]
            if payload["id"] in decisions:
                latest[payload["id"]] = event
        after = page[-1]["seq"]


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


def record_movements(sdk, dreamer, result: dict) -> None:
    """Run after convergence. A failed comparison cannot undo a committed pass."""
    if (getattr(dreamer, "_last_flush_skipped", False)
            or not getattr(dreamer, "_last_belief_write_count", 0)
            or getattr(dreamer, "_last_boundary_refusal_count", 0)):
        return
    affected = set(result.get("affected_claims", ()))
    if result.get("total_affected"):
        affected = set(dreamer._last_affected_claims)
    if not affected or current_visibility_frame() is not None:
        return
    try:
        proj = sdk._get_proj()
        decisions = _decisions(proj.g, affected)
        if not decisions:
            return
        event_store.ensure_event_schema(proj)
        latest = _latest(proj, decisions)
        epoch = dreamer._last_run_ep_version
    except DirectCacheWriteRefused:
        raise
    except Exception:
        _log.exception("Cannot load decision comparisons after refresh")
        return
    for decision, ended in decisions.items():
        try:
            payload = _movement(sdk, decision, ended, latest.get(decision), affected, epoch)
            if payload is None or sdk._ep_epoch() != epoch:
                continue
            # A retry from the same parent has one identity even with solver
            # jitter. A later A→B→A→B transition has a different parent.
            key = [SUPPORT_MOVED, decision, payload["reading_ids"], payload["previous_event_id"]]
            event_id = hashlib.sha256(json.dumps(key).encode()).hexdigest()
            event_store.append_event(
                proj, event_store.next_seq(proj), SUPPORT_MOVED, payload, event_id,
                mirror_tenant=getattr(sdk, "_record_tenant", None) or None,
            )
        except DirectCacheWriteRefused:
            raise
        except Exception:
            _log.exception("Cannot record support movement for decision %s", decision)
