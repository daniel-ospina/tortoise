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

    monkeypatch.setattr(cs, "_list_graph_names_write_free",
                        lambda: {graph.graph_namespace})
    monkeypatch.setattr(sc, "_default_graph_row_with_status",
                        lambda _cp, _org: ({"id": graph.graph_id,
                                            "namespace": graph.graph_namespace}, False))
    monkeypatch.setattr(hosted, "_make_sdk", lambda **_k: _Sdk())

    def classify(result):
        monkeypatch.setattr(mc, "run_consolidation_cycle",
                            lambda sdk, now=None, **kw: result)
        return cs.run_worker_applied(graph, T0, cp)

    # Only proposals_written, clarify_queued and duplicates_folded are summed:
    # the worker's top-level proposals/clarify already count successful NANDs
    # exactly once, so nands_* must NOT be added again (no double counting).
    assert cs.WORK_MUTATION_COUNTERS == (
        "proposals_written", "clarify_queued", "duplicates_folded")
    for counter in cs.WORK_MUTATION_COUNTERS:
        obs = classify({counter: 2})
        assert obs.outcome == "completed_observed"
        assert obs.applied is True and obs.work == 2
    assert cs.worker_work_count({"duplicates_folded": 3}) == 3
    assert cs.worker_work_count({"contradictions_found": 5}) == 0  # detection only
    assert cs.worker_work_count(
        {"nands_written": 5, "nands_clarified": 5}) == 0  # overlapping counters ignored
    overlapping = classify({
        "proposals_written": 3, "clarify_queued": 2,
        "nands_written": 2, "nands_clarified": 1,
        "duplicates_folded": 1,
    })
    assert overlapping == cs.Observation(
        "completed_observed", applied=True, work=6)  # 3 + 2 + 1 only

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
    # Dry-run preview counters represent PLANS, not applied writes -> zero work.
    dry = classify({"dry_run": True, "proposals_written": 3,
                    "clarify_queued": 2, "duplicates_folded": 1})
    assert dry.applied is False and dry.work == 0
    assert dry.outcome == "completed_empty"
    # Failed/refused write attempts (including reconciliation nand_write_failures)
    # surface as failed so the graph retries; partial success stays accurate.
    failed_clean = classify({"proposals_written": 0, "proposal_write_failures": 1})
    assert failed_clean == cs.Observation(
        "failed", "proposal_write_failed", applied=False, work=0)
    partial = classify({"proposals_written": 2, "clarify_queued": 1,
                        "proposal_write_failures": 1})
    assert partial == cs.Observation(
        "failed", "proposal_write_failed", applied=True, work=3)
    # A capped pass with a write failure is still failed (retry), preserving
    # the partial work count/applied flag.
    capped_failed = classify({"proposals_written": 1, "budget_capped": True,
                              "proposal_write_failures": 2})
    assert capped_failed == cs.Observation(
        "failed", "proposal_write_failed", applied=True, work=1)
    # Non-dry-run with zero failures and real work stays completed_observed.
    assert cs.worker_work_count({"proposal_write_failures": 5}) == 0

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

def test_write_free_graph_listing_cold_boot_and_uri_flags(tmp_path, monkeypatch):
    """Review blocker: listing must go through a write-free GRAPH.LIST, close
    safely, and never mint registry_tortoise on a cold boot with no tenants."""
    from tortoise import hosted_api as hosted
    from tortoise import projection as proj_mod

    cold_path = tmp_path / "cold.db"
    monkeypatch.setattr(hosted, "_resolve_embedded_db_path", lambda: str(cold_path))
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    assert cs._list_graph_names_write_free() == set()
    # Real cold boot: no graph — and specifically no registry_tortoise — was
    # materialized by the listing or by an observation probe that finds none.
    probe = cs._open_write_free_projection("probe")
    try:
        assert probe.db.list_graphs() == []
    finally:
        probe.close()
    obs = cs.observe_graph_readonly(
        cs.EligibleGraph("org-cold", "g-cold", "ns-cold"), T0, None)
    assert obs == cs.Observation("unavailable", "graph_not_listed")
    probe = cs._open_write_free_projection("probe")
    try:
        assert "registry_tortoise" not in probe.db.list_graphs()
        assert "tortoise" not in probe.db.list_graphs()
    finally:
        probe.close()

    # URI flag path uses from_uri with the write-free pair and closes safely.
    calls = {"from_uri": [], "closed": 0}

    class _FakeDb:
        @staticmethod
        def list_graphs():
            return ["ns-a", "ns-b"]

    class _FakeProj:
        db = _FakeDb()

        @classmethod
        def from_uri(cls, uri, **kwargs):
            calls["from_uri"].append((uri, kwargs))
            return cls()

        def close(self):
            calls["closed"] += 1

    monkeypatch.setattr(proj_mod, "FalkorProjection", _FakeProj)
    monkeypatch.setenv("TORTOISE_DB_URI", "bolt://user:pw@host:6379")
    assert cs._list_graph_names_write_free() == {"ns-a", "ns-b"}
    uri, kwargs = calls["from_uri"][0]
    assert uri.startswith("bolt://")
    assert kwargs["skip_health_check"] is True
    assert kwargs["ensure_indexes"] is False
    assert calls["closed"] == 1

    # Probe failure is visible (None), never a silent empty set; close still
    # runs when construction succeeded but listing raised.
    class _FailListDb:
        @staticmethod
        def list_graphs():
            raise RuntimeError("GRAPH.LIST down")

    calls["closed"] = 0

    class _FailListProj(_FakeProj):
        db = _FailListDb()

    monkeypatch.setattr(proj_mod, "FalkorProjection", _FailListProj)
    assert cs._list_graph_names_write_free() is None
    assert calls["closed"] == 1
    assert cs.observe_graph_readonly(
        cs.EligibleGraph("org-a", "g_a", "ns-a"), T0, None) == (
            cs.Observation("unavailable", "graph_probe_failed"))


def test_overdue_crossed_during_enumeration_and_at_exact_threshold(monkeypatch, caplog):
    """Blocker: sweep starts 1s before overdue, clock advances 2s during
    enumeration -> fresh-clock claim-time check preserves the overdue action
    before catch-up success overwrites the window evidence; exact threshold
    equality is overdue too; interruption after the check keeps durable flag."""
    caplog.set_level(logging.INFO, logger="tortoise.consolidation_scheduler")
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    # Establish a completed pass at T0: due_at = T0+W; overdue threshold =
    # due_at + W = T0+2W.
    cs.run_due_sweep(
        cp=cp, roster=[a], observe=lambda g, n, c: cs.Observation("completed_empty"),
        now=T0, window_seconds=WINDOW, worker_id="w0",
        mode=cs.OBSERVATION_MODE, env={})
    threshold = T0 + timedelta(seconds=2 * WINDOW)
    assert _row(cp, "g_a")["due_at"] == (T0 + timedelta(seconds=WINDOW)).isoformat()

    # Exact threshold boundary: overdue (>=, not >) before any sweep work.
    report = cs.observation_window_report(
        cp, now=threshold, window_seconds=WINDOW, roster=([a], True, None))
    entry = report["entries"][0]
    assert entry["overdue"] is True and entry["overdue_after"] == threshold.isoformat()
    assert report["overdue"][0]["graph_id"] == "g_a"

    # Mid-sweep crossing: pre-sweep clock is threshold-1s (not overdue);
    # roster/enumeration takes 2s so the claim-time clock is threshold+1s.
    pre = threshold - timedelta(seconds=1)
    step = threshold + timedelta(seconds=1)
    end = step + timedelta(seconds=1)
    times = iter([pre, step, step, end])

    def fake_ref_now(n):
        if n is not None:
            return n if n.tzinfo else n.replace(tzinfo=UTC)
        return next(times)

    monkeypatch.setattr(cs, "_ref_now", fake_ref_now)
    caplog.clear()
    summary = cs.run_due_sweep(
        cp=cp, roster=[a],
        observe=lambda g, n, c: cs.Observation("completed_observed"),
        now=None, window_seconds=WINDOW, worker_id="w1",
        mode=cs.OBSERVATION_MODE, env={})
    assert summary["overdue_action_pre"]["actioned"] is False
    assert summary["overdue_action_mid"] is not None
    assert summary["overdue_action_mid"]["actioned"] is True
    assert summary["overdue_action"]["actioned"] is True
    row = _row(cp, "g_a")
    assert row["last_outcome"] == "completed_observed"  # catch-up success
    assert row["overdue_owner"] == cs.DEFAULT_OWNER      # preserved evidence
    assert row["overdue_count"] == 1
    assert row["overdue_flagged_at"] == step.isoformat()
    logs = [r for r in caplog.records if "OVERDUE" in r.getMessage()]
    assert logs and "g_a" in "\n".join(r.getMessage() for r in logs)

    # Interruption at the exact threshold: the claim-time overdue check runs
    # BEFORE the blocking observer, so a kill preserves the durable flag.
    cp2 = FakeControlPlane()
    b = _seed_tenant(cp2, "org-b", "g_b", "ns_b")
    cs.run_due_sweep(
        cp=cp2, roster=[b], observe=lambda g, n, c: cs.Observation("completed_empty"),
        now=T0, window_seconds=WINDOW, worker_id="w0b",
        mode=cs.OBSERVATION_MODE, env={})
    pre2 = threshold - timedelta(seconds=1)
    exact = threshold
    times2 = iter([pre2, exact])

    def fake_ref_now2(n):
        if n is not None:
            return n if n.tzinfo else n.replace(tzinfo=UTC)
        return next(times2)

    monkeypatch.setattr(cs, "_ref_now", fake_ref_now2)
    caplog.clear()

    def killed_observer(graph, now, control):
        raise KeyboardInterrupt("deploy kill after claim-time overdue check")

    with pytest.raises(KeyboardInterrupt):
        cs.run_due_sweep(
            cp=cp2, roster=[b], observe=killed_observer,
            now=None, window_seconds=WINDOW, worker_id="w1b",
            mode=cs.OBSERVATION_MODE, env={})
    brow = _row(cp2, "g_b")
    assert brow["overdue_owner"] == cs.DEFAULT_OWNER
    assert brow["overdue_count"] == 1
    assert brow["overdue_flagged_at"] == exact.isoformat()
    assert any("OVERDUE" in r.getMessage() for r in caplog.records)


def test_partial_schedule_read_never_false_overdue_from_eligibility(monkeypatch):
    """Blocker: partial schedule read omitting a completed row must not call it
    overdue based on the (old) eligibility anchor; unknown coverage still alerts."""
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    cs.run_due_sweep(
        cp=cp, roster=[a], observe=lambda g, n, c: cs.Observation("completed_empty"),
        now=T0, window_seconds=WINDOW, worker_id="w0",
        mode=cs.OBSERVATION_MODE, env={})
    # Anchor first_seen_at = T0; at T0+2W+1s an eligibility-only computation
    # would falsely call g_a overdue if the schedule row were really absent.
    later = T0 + timedelta(seconds=2 * WINDOW + 1)
    real_query_all = cp.query_all

    def partial_schedule(table, **kw):
        if table == "memory_consolidation_schedule":
            return [], False  # completed row omitted by a partial read
        return real_query_all(table, **kw)

    monkeypatch.setattr(cp, "query_all", partial_schedule)
    report = cs.observation_window_report(
        cp, now=later, window_seconds=WINDOW, roster=([a], True, None))
    entry = report["entries"][0]
    assert entry["bucket"] == "unknown"
    assert entry["reason"] == "schedule_incomplete"
    assert entry["scheduled"] is False
    assert entry["overdue"] is False
    assert report["overdue"] == []
    assert report["coverage_known"] is False
    assert report["reconciled"] is False
    assert report["schedule_rows_complete"] is False
    assert report["schedule_reason"] == "schedule_incomplete"
    assert [u["graph_id"] for u in report["unknown_coverage"]] == ["g_a"]

    class _Rec:
        def __init__(self):
            self.records = []

        def error(self, msg, *args):
            self.records.append(msg % args if args else msg)

    rec = _Rec()
    action = cs.run_overdue_action(report, cp=cp, now=later, log=rec)
    assert action["actioned"] is True
    assert action["coverage_alert"] is True
    assert action["coverage_reason"] == "schedule_incomplete"
    assert action["durable"] == []
    assert any("coverage=unknown" in m and "schedule_incomplete" in m
               for m in rec.records)
    # No durable overdue flag was written from the partial evidence.
    assert _row(cp, "g_a")["overdue_owner"] is None


def test_fake_overdue_flag_mirrors_not_yet_overdue_boundary():
    """Blocker: FakeControlPlane must mirror the SQL not_yet_overdue check on
    both sides of due + window."""
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    due = T0
    cs.run_due_sweep(
        cp=cp, roster=[a], observe=lambda g, n, c: cs.Observation("completed_empty"),
        now=T0, window_seconds=WINDOW, worker_id="w0",
        mode=cs.OBSERVATION_MODE, env={})
    row = _row(cp, "g_a")
    assert row["due_at"] == (due + timedelta(seconds=WINDOW)).isoformat()
    # Reset outcome evidence so only the due+window check can decide.
    row["last_outcome"] = None
    row["last_outcome_at"] = None
    overdue_at = due + timedelta(seconds=2 * WINDOW)
    before = sc.memory_consolidation_overdue_flag(
        cp, org_id="org-a", graph_id="g_a", graph_namespace="ns_a",
        owner=cs.DEFAULT_OWNER, window_seconds=WINDOW,
        now=overdue_at - timedelta(seconds=1))
    assert before["flagged"] is False
    assert before["reason"] == "not_yet_overdue"
    assert before["overdue_after"] == overdue_at.isoformat()
    assert row["overdue_owner"] is None and row["overdue_count"] == 0
    at_boundary = sc.memory_consolidation_overdue_flag(
        cp, org_id="org-a", graph_id="g_a", graph_namespace="ns_a",
        owner=cs.DEFAULT_OWNER, window_seconds=WINDOW, now=overdue_at)
    assert at_boundary["flagged"] is True
    assert at_boundary["owner"] == cs.DEFAULT_OWNER
    assert row["overdue_owner"] == cs.DEFAULT_OWNER
    assert row["overdue_count"] == 1

def test_re_promotion_period_reset_and_eligibility_refusals_on_fake():
    """Blocker: A -> B -> A promotion between polls discards old eligibility and
    schedule state; re-promoted A gets a fresh deadline with no old lease or
    completed status, while invalid anchors are refused without inserting."""
    cp = FakeControlPlane()
    org = "promo-17645"
    ns_a = f"org_{org}_ga"
    ns_b = f"org_{org}_gb"
    cp.seed("organizations", [{
        "id": org, "name": org, "graph_name": ns_a, "deleted_at": None,
    }])
    cp.seed("graphs", [
        {"id": "g_a", "org_id": org, "name": "a", "kind": "default",
         "namespace": ns_a, "status": "active", "deleted_at": None},
        {"id": "g_b", "org_id": org, "name": "b", "kind": "custom",
         "namespace": ns_b, "status": "active", "deleted_at": None},
        {"id": "g_gone", "org_id": org, "name": "gone", "kind": "custom",
         "namespace": f"org_{org}_gone", "status": "deleted", "deleted_at": None},
    ])
    a = cs.EligibleGraph(org, "g_a", ns_a)
    b = cs.EligibleGraph(org, "g_b", ns_b)

    # Old eligibility period on A: anchor + completed schedule row at T0.
    cs.run_due_sweep(
        cp=cp, roster=[a], observe=lambda g, n, c: cs.Observation("completed_empty"),
        now=T0, window_seconds=WINDOW, worker_id="w0",
        mode=cs.OBSERVATION_MODE, env={})
    assert _anchor(cp, "g_a")["first_seen_at"] == T0.isoformat()
    assert _row(cp, "g_a")["last_outcome"] == "completed_empty"

    # Invalid anchor refusals: wrong org, wrong namespace, deleted, custom.
    wrong_org = sc.memory_consolidation_eligibility_anchor(
        cp, org_id="org-other", graph_id="g_a", graph_namespace=ns_a, now=T0)
    assert wrong_org["anchored"] is False and wrong_org["reason"] == "not_eligible"
    wrong_ns = sc.memory_consolidation_eligibility_anchor(
        cp, org_id=org, graph_id="g_a", graph_namespace="org_wrong", now=T0)
    assert wrong_ns["anchored"] is False and wrong_ns["reason"] == "identity_mismatch"
    deleted = sc.memory_consolidation_eligibility_anchor(
        cp, org_id=org, graph_id="g_gone", graph_namespace=f"org_{org}_gone",
        now=T0)
    assert deleted["anchored"] is False and deleted["reason"] == "not_eligible"
    custom = sc.memory_consolidation_eligibility_anchor(
        cp, org_id=org, graph_id="g_b", graph_namespace=ns_b, now=T0)
    assert custom["anchored"] is False and custom["reason"] == "not_eligible"
    assert all(r["graph_id"] == "g_a"
               for r in cp.tables["memory_consolidation_eligibility"])

    # Promotion 1 (A -> B): fake transaction fires the transition reset.
    moved = cp.rpc_value("promote_default_graph", {
        "p_org_id": org, "p_graph_id": "g_b"})
    assert moved["ok"] is True
    assert cp.tables.get("memory_consolidation_schedule", []) == []
    assert cp.tables.get("memory_consolidation_eligibility", []) == []
    # While demoted, A cannot anchor or claim; B completes its own period.
    demoted_anchor = sc.memory_consolidation_eligibility_anchor(
        cp, org_id=org, graph_id="g_a", graph_namespace=ns_a,
        now=T0 + timedelta(seconds=1))
    assert demoted_anchor["anchored"] is False
    assert demoted_anchor["reason"] == "not_eligible"
    demoted_claim = sc.memory_consolidation_window_claim(
        cp, org_id=org, graph_id="g_a", graph_namespace=ns_a,
        worker_id="wz", claim_token="tokz", ttl_seconds=300,
        window_seconds=WINDOW, now=T0 + timedelta(seconds=1))
    assert demoted_claim["claimed"] is False
    assert demoted_claim["reason"] == "graph_unlisted"
    t_b = T0 + timedelta(seconds=1)
    cs.run_due_sweep(
        cp=cp, roster=[b], observe=lambda g, n, c: cs.Observation("completed_observed"),
        now=t_b, window_seconds=WINDOW, worker_id="wb",
        mode=cs.OBSERVATION_MODE, env={})
    assert _anchor(cp, "g_b")["first_seen_at"] == t_b.isoformat()
    assert _row(cp, "g_b")["last_outcome"] == "completed_observed"

    # Promotion 2 (B -> A) between polls: A -> B -> A leaves NO old rows.
    moved_back = cp.rpc_value("promote_default_graph", {
        "p_org_id": org, "p_graph_id": "g_a"})
    assert moved_back["ok"] is True
    assert cp.tables.get("memory_consolidation_schedule", []) == []
    assert cp.tables.get("memory_consolidation_eligibility", []) == []

    # Five days later A is a brand-new eligibility period: fresh deadline,
    # clean schedule row, and NOT instantly overdue from old completed state.
    fresh = T0 + timedelta(days=5)
    observed_row = {}

    def capture_obs(graph, now, control):
        observed_row.update(_row(cp, "g_a"))
        return cs.Observation("completed_empty")

    summary = cs.run_due_sweep(
        cp=cp, roster=[a], observe=capture_obs, now=fresh,
        window_seconds=WINDOW, worker_id="w-new", mode=cs.OBSERVATION_MODE, env={})
    assert summary["overdue_action"]["actioned"] is False
    assert summary["coverage"]["overdue"] == []
    assert _anchor(cp, "g_a")["first_seen_at"] == fresh.isoformat()
    assert observed_row["due_at"] == fresh.isoformat()
    assert observed_row["claim_token"] is not None
    assert observed_row["attempts"] == 1
    assert observed_row["last_outcome"] is None
    row = _row(cp, "g_a")
    assert row["last_outcome"] == "completed_empty"
    assert row["overdue_owner"] is None and row["overdue_count"] == 0
    assert row["due_at"] == (fresh + timedelta(seconds=WINDOW)).isoformat()
