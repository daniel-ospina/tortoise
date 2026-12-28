"""#17645 review blockers: overdue clock/eligibility, restart evidence,
stale-walk CAS safety, and applied-work separation.

Covers:
1. #17644 overdue requires ONE FULL WINDOW PAST DUE; no alert at T0 for a
   fresh graph deferred by budget; eligibility anchored durably from the
   independent roster for never-scheduled graphs (and for a newly promoted
   old default — graphs.created_at is NOT the clock).
2. Overdue evaluated before blocking work / before catch-up overwrites
   evidence: 24 restarts inside graph B's observation (zero outcomes) record
   overdue with owner + next retry; a 4-day gap followed by success still has
   the overdue action.
3. A stale cursor walk stops on cursor_moved and never rolls the winner's
   cursor back (interleaved sweeps).
4. Worker work counters (duplicates_folded included) are separated from the
   scheduling outcome: capped alone is not applied; observed in observation.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest

from tests.fake_control_plane import FakeControlPlane
from tortoise import consolidation_scheduler as cs
from tortoise import supabase_control as sc

T0 = datetime(2026, 12, 29, tzinfo=UTC)
WINDOW = 86400


def _seed_tenant(
    cp, org: str, graph: str, namespace: str, *,
    kind: str = "default", created_at: str | None = None,
):
    cp.seed("organizations", [{
        "id": org, "name": org, "graph_name": namespace, "deleted_at": None,
    }])
    g = {
        "id": graph, "org_id": org, "name": "default", "kind": kind,
        "namespace": namespace, "status": "active", "deleted_at": None,
    }
    if created_at is not None:
        g["created_at"] = created_at
    cp.seed("graphs", [g])
    return cs.EligibleGraph(org, graph, namespace)


def _row(cp, graph_id):
    return next(r for r in cp.tables["memory_consolidation_schedule"]
                if r["graph_id"] == graph_id)


def _anchor(cp, graph_id):
    return next(r for r in cp.tables["memory_consolidation_eligibility"]
                if r["graph_id"] == graph_id)


def _bomb_worker(*_a, **_k):
    raise AssertionError("observation must never run the writing worker")


def test_overdue_needs_full_window_past_due_and_anchors_never_scheduled(
        caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="tortoise.consolidation_scheduler")
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    b = _seed_tenant(cp, "org-b", "g_b", "ns_b")
    c = _seed_tenant(cp, "org-c", "g_c", "ns_c")
    # An OLD graph newly promoted to default: created long ago, eligible only
    # now. graphs.created_at must NOT be the eligibility clock.
    p = _seed_tenant(
        cp, "org-p", "g_p", "ns_p", kind="default",
        created_at="2025-01-01T00:00:00+00:00")
    roster = [a, b, c, p]

    # Budget defers b, c (and p): inspect/claim only a at T0.
    summary = cs.run_due_sweep(
        cp=cp, roster=roster, observe=lambda g, n, ctl: cs.Observation("completed_observed"),
        run_worker=_bomb_worker, now=T0, window_seconds=WINDOW,
        worker_id="w1", mode=cs.OBSERVATION_MODE, max_claims=1,
        max_inspections=1, env={})
    assert summary["claimed_count"] == 1 and summary["inspected"] == 1
    cov = summary["coverage"]
    by_graph = {e["graph_id"]: e for e in cov["entries"]}
    # Fresh, never-scheduled graphs are UNKNOWN coverage but NOT overdue at T0.
    for gid in ("g_b", "g_c", "g_p"):
        assert by_graph[gid]["bucket"] == "unknown"
        assert by_graph[gid]["scheduled"] is False
        assert by_graph[gid]["eligible_since"] == T0.isoformat()
        assert by_graph[gid]["overdue_after"] == (
            T0 + timedelta(seconds=WINDOW)).isoformat()
        assert by_graph[gid]["overdue"] is False
        assert by_graph[gid]["owner"] is None
    # The promoted old default's clock is first sighting, not created_at.
    assert by_graph["g_p"]["eligible_since"] == T0.isoformat()
    assert _anchor(cp, "g_p")["first_seen_at"] == T0.isoformat()
    assert _anchor(cp, "g_b")["first_seen_at"] == T0.isoformat()
    assert _anchor(cp, "g_c")["first_seen_at"] == T0.isoformat()
    assert cov["overdue"] == []
    assert summary["overdue_action"]["actioned"] is False
    assert [r for r in caplog.records if "OVERDUE" in r.getMessage()] == []

    # One full window later with NO worker: never-scheduled b, c and p are one
    # full window past due; a (completed at T0) is NOT yet overdue (due_at =
    # T0+window, +window = T0+2*window).
    later = cs.observation_window_report(
        cp, now=T0 + timedelta(seconds=WINDOW + 1), window_seconds=WINDOW,
        roster=(roster, True, None))
    overdue_ids = sorted(e["graph_id"] for e in later["overdue"])
    assert overdue_ids == ["g_b", "g_c", "g_p"]
    assert all(e["owner"] == cs.DEFAULT_OWNER for e in later["overdue"])
    assert all(e["next_retry_at"] for e in later["overdue"])
    assert all(e["graph_id"] != "g_a" for e in later["overdue"])
    # Durably anchored at T0, so the promoted graph's overdue instant is
    # T0+window — never derived from its old created_at.
    assert _anchor(cp, "g_p")["first_seen_at"] == T0.isoformat()


def test_repeated_restarts_inside_B_24_attempts_zero_outcomes_overdue(caplog):
    caplog.set_level(logging.INFO, logger="tortoise.consolidation_scheduler")
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    b = _seed_tenant(cp, "org-b", "g_b", "ns_b")
    roster = [a, b]

    def killing_observer(graph, now, control):
        if graph.graph_id == "g_b":
            raise KeyboardInterrupt("simulated deploy kill inside B")
        return cs.Observation("completed_observed")

    # 24 lifetimes 4320 s apart; every one dies inside B's observation.
    for i in range(24):
        with pytest.raises(KeyboardInterrupt):
            cs.run_due_sweep(
                cp=cp, roster=roster, observe=killing_observer,
                now=T0 + timedelta(seconds=4320 * i), window_seconds=WINDOW,
                worker_id=f"life-{i}", mode=cs.OBSERVATION_MODE,
                max_claims=2, env={})

    b_row = _row(cp, "g_b")
    assert b_row["attempts"] == 24          # 24 claim attempts
    assert b_row["last_outcome"] is None    # zero outcomes ever recorded
    assert b_row["last_completed_at"] is None
    # Once a full window elapsed past B's due_at (T0), the pre-sweep overdue
    # action durably flagged B with the accountable owner + next retry.
    assert b_row["overdue_owner"] == cs.DEFAULT_OWNER
    assert b_row["overdue_flagged_at"] is not None
    assert b_row["overdue_count"] == 1
    overdue_logs = [r for r in caplog.records if "OVERDUE" in r.getMessage()]
    assert overdue_logs, "expected an operator OVERDUE record for B"
    msg = "\n".join(r.getMessage() for r in overdue_logs)
    assert "g_b" in msg and cs.DEFAULT_OWNER in msg and "next_retry_at" in msg


def test_four_day_gap_followed_by_success_still_records_overdue(caplog):
    caplog.set_level(logging.INFO, logger="tortoise.consolidation_scheduler")
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    # Establish a completed pass at T0 (row + eligibility anchor).
    cs.run_due_sweep(
        cp=cp, roster=[a], observe=lambda g, n, c: cs.Observation("completed_empty"),
        now=T0, window_seconds=WINDOW, worker_id="w0",
        mode=cs.OBSERVATION_MODE, env={})
    assert _row(cp, "g_a")["last_outcome"] == "completed_empty"

    caplog.clear()
    # Four-day gap, then the catch-up pass succeeds.
    summary = cs.run_due_sweep(
        cp=cp, roster=[a],
        observe=lambda g, n, c: cs.Observation("completed_observed"),
        now=T0 + timedelta(days=4), window_seconds=WINDOW, worker_id="w1",
        mode=cs.OBSERVATION_MODE, env={})
    # The overdue action ran BEFORE the success overwrote the evidence.
    action = summary["overdue_action"]
    assert action["actioned"] is True
    assert action["overdue_total"] >= 1
    entry = next(e for e in action["entries"] if e["graph_id"] == "g_a")
    assert entry["owner"] == cs.DEFAULT_OWNER
    assert entry["next_retry_at"]
    # Post-sweep coverage still reflects the successful catch-up...
    assert summary["coverage"]["counts"]["completed_observed"] == 1
    assert summary["coverage"]["overdue"] == []
    # ...while durable overdue evidence persists on the row.
    row = _row(cp, "g_a")
    assert row["last_outcome"] == "completed_observed"
    assert row["overdue_owner"] == cs.DEFAULT_OWNER
    assert row["overdue_count"] == 1
    assert row["overdue_flagged_at"] is not None
    logs = [r for r in caplog.records if "OVERDUE" in r.getMessage()]
    assert logs and "g_a" in "\n".join(r.getMessage() for r in logs)
    assert cs.DEFAULT_OWNER in "\n".join(r.getMessage() for r in logs)


def test_stale_walk_stops_on_cursor_moved_and_never_rolls_cursor_back():
    cp = FakeControlPlane()
    roster = [_seed_tenant(cp, f"org-{x}", f"g_{x}", f"ns_{x}") for x in "abcde"]

    def quick(graph, now, control):
        return cs.Observation("completed_observed")

    nested = {}

    def slow_observer(graph, now, control):
        if graph.graph_id == "g_a":
            # While the slow pass is paused inside A's observation, a fast
            # pass advances the durable cursor B -> C -> D -> E.
            nested["fast"] = cs.run_due_sweep(
                cp=cp, roster=roster, observe=quick, now=T0,
                window_seconds=WINDOW, worker_id="fast",
                mode=cs.OBSERVATION_MODE, max_claims=4, max_inspections=8,
                env={})
            nested["cursor_after_fast"] = cp.tables[
                "memory_consolidation_sweep_cursor"][0]["after_graph_id"]
        return cs.Observation("completed_observed")

    slow = cs.run_due_sweep(
        cp=cp, roster=roster, observe=slow_observer, now=T0,
        window_seconds=WINDOW, worker_id="slow",
        mode=cs.OBSERVATION_MODE, max_claims=5, max_inspections=10, env={})

    assert nested["fast"]["claimed_count"] == 4
    assert nested["cursor_after_fast"] == "g_e"
    # The slow walk's B checkpoint hit cursor_moved (its walk was computed from
    # cursor A) and STOPPED: it did not adopt E and then roll it back to C.
    assert slow["cursor"]["conflict"]["reason"] == "cursor_moved"
    assert slow["cursor"]["conflict"]["after_graph_id"] == "g_e"
    final_cursor = cp.tables["memory_consolidation_sweep_cursor"][0]
    assert final_cursor["after_org_id"] == "org-e"
    assert final_cursor["after_graph_id"] == "g_e"
    # The stale walk stopped at B (only A was processed by the slow pass).
    assert [g["graph_id"] for g in slow["graphs"]] == ["g_a"]
    # Fast pass work stands.
    for gid in ("g_b", "g_c", "g_d", "g_e"):
        assert _row(cp, gid)["last_outcome"] == "completed_observed"


def test_worker_work_counters_separate_from_scheduling_outcome(monkeypatch):
    from tortoise import hosted_api as hosted
    from tortoise import memory_consolidation as mc

    cp = FakeControlPlane()
    graph = _seed_tenant(cp, "org-a", "g_a", "ns_a")

    class _Sdk:
        def close(self):
            return None

    monkeypatch.setattr(hosted, "_registry_existing_graphs",
                        lambda: {graph.graph_namespace})
    monkeypatch.setattr(sc, "_default_graph_row_with_status",
                        lambda _cp, _org: ({"id": graph.graph_id,
                                            "namespace": graph.graph_namespace}, False))
    monkeypatch.setattr(hosted, "_make_sdk", lambda **_k: _Sdk())

    def classify(result):
        monkeypatch.setattr(mc, "run_consolidation_cycle",
                            lambda sdk, now=None, **kw: result)
        return cs.run_worker_applied(graph, T0, cp)

    # Every mutation counter counts as real work, including duplicates_folded.
    assert cs.WORK_MUTATION_COUNTERS == (
        "proposals_written", "clarify_queued", "nands_written",
        "nands_clarified", "duplicates_folded")
    for counter in cs.WORK_MUTATION_COUNTERS:
        obs = classify({counter: 2})
        assert obs.outcome == "completed_observed"
        assert obs.applied is True and obs.work == 2
    assert cs.worker_work_count({"duplicates_folded": 3}) == 3
    assert cs.worker_work_count({"contradictions_found": 5}) == 0  # detection only

    # Duplicate-only pass is real work.
    dup = classify({"duplicates_folded": 1})
    assert dup == cs.Observation("completed_observed", applied=True, work=1)

    # Capped ALONE is not applied; capped WITH actual changes is.
    capped_alone = classify({"budget_capped": True})
    assert capped_alone == cs.Observation("capped", applied=False, work=0)
    capped_work = classify({"budget_capped": True, "duplicates_folded": 1,
                            "proposals_written": 2})
    assert capped_work == cs.Observation("capped", applied=True, work=3)
    empty = classify({})
    assert empty == cs.Observation("completed_empty", applied=False, work=0)

    # ── Integration through run_due_sweep applied mode ──────────────────
    cp2 = FakeControlPlane()
    g2 = _seed_tenant(cp2, "org-a", "g_a", "ns_a")

    def sweep_applied(worker_obs):
        return cs.run_due_sweep(
            cp=cp2, roster=[g2], observe=_bomb_worker,
            run_worker=lambda g, n, c: worker_obs, now=T0,
            window_seconds=WINDOW, worker_id="w1",
            mode=cs.APPLIED_MODE, env={})

    # Capped with no actual changes: outcome capped, applied False.
    s_capped = sweep_applied(cs.Observation("capped", applied=False, work=0))
    assert s_capped["applied"] is False
    assert _row(cp2, "g_a")["last_outcome"] == "capped"
    assert _row(cp2, "g_a")["last_applied"] is False
    assert s_capped["graphs"][0]["applied"] is False

    # Reset due for next pass and test capped WITH actual changes.
    row = _row(cp2, "g_a")
    row["due_at"] = T0.isoformat()
    s_capped_work = sweep_applied(
        cs.Observation("capped", applied=True, work=4))
    assert s_capped_work["applied"] is True
    assert _row(cp2, "g_a")["last_applied"] is True
    assert s_capped_work["graphs"][0]["work"] == 4

    # Observation mode never records applied effects even if an observer
    # mislabels its result.
    cp3 = FakeControlPlane()
    g3 = _seed_tenant(cp3, "org-a", "g_a", "ns_a")
    s_obs = cs.run_due_sweep(
        cp=cp3, roster=[g3],
        observe=lambda g, n, c: cs.Observation(
            "completed_observed", applied=True, work=5),
        run_worker=_bomb_worker, now=T0, window_seconds=WINDOW,
        worker_id="w1", mode=cs.OBSERVATION_MODE, env={})
    assert s_obs["applied"] is False
    assert s_obs["graphs"][0]["applied"] is False
    assert _row(cp3, "g_a")["last_applied"] is False
