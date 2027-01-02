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
from tortoise import memory_consolidation as mc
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
        now=T0, window_seconds=WINDOW,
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


def test_observation_only_old_mode_switch_cannot_activate_publication(monkeypatch):
    """#17645 review: the hosted scheduler is observation-only. The old
    TORTOISE_MEMORY_CONSOLIDATION_MODE=applied env switch and mode='applied'
    cannot run the writing worker; DB scheduling outcome stays separate from
    last_applied, which observation always records false."""
    import asyncio

    from tortoise import hosted_api as hosted
    from tortoise import memory_consolidation as mc

    assert cs.consolidation_mode({cs.MODE_ENV: "applied"}) == "observation"
    cp = FakeControlPlane()
    graph = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    monkeypatch.setenv(cs.MODE_ENV, "applied")
    monkeypatch.setattr(
        mc, "run_consolidation_cycle",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("old env switch must not run writing worker")))
    monkeypatch.setattr(
        hosted, "_make_sdk",
        lambda **k: (_ for _ in ()).throw(
            AssertionError("observation must not open a writing SDK")))

    summary = cs.run_due_sweep(
        cp=cp, roster=[graph],
        observe=lambda g, n, c: cs.Observation(
            "completed_observed", applied=True),
        now=T0, window_seconds=WINDOW, worker_id="w1",
        mode="applied", env={cs.MODE_ENV: "applied"})
    assert summary["mode"] == "observation"
    assert summary["applied"] is False
    assert summary["graphs"][0]["applied"] is False
    row = _row(cp, "g_a")
    assert row["last_outcome"] == "completed_observed"
    assert row["last_applied"] is False

    # Hosted loop delegates to the durable scheduler on its DEDICATED named
    # worker (separate from shared boot maintenance) and stays observation-only
    # even with the old env switch set.
    cp2 = FakeControlPlane()
    _seed_tenant(cp2, "org-x", "g_x", "ns_x")
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp2)
    monkeypatch.setattr(cs, "_list_graph_names_write_free", lambda: {"ns_x"})
    monkeypatch.setattr(cs, "observe_graph_readonly",
                        lambda g, n, c: cs.Observation("completed_empty"))
    monkeypatch.setattr(
        hosted, "_iter_registered_orgs",
        lambda require_complete=False: [{"org_id": "org-x", "graph_name": "ns_x"}])

    async def fake_loop(interval, *, run_pass, **_kw):
        await run_pass()

    async def fake_daemon(fn, *, name, timeout=None):
        return fn()

    worker_names = []
    monkeypatch.setattr(cs, "sweep_loop", fake_loop)

    async def spy_daemon(fn, *, name, timeout=None):
        worker_names.append(name)
        return fn()

    monkeypatch.setattr(hosted, "run_on_daemon_worker", spy_daemon)
    asyncio.run(hosted._memory_consolidation_sweep_loop(86400))
    assert worker_names == ["tortoise-memory-consolidation-sweep"]
    row2 = _row(cp2, "g_x")
    assert row2["last_outcome"] == "completed_empty"
    assert row2["last_applied"] is False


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

    # Mid-sweep crossing: pre-sweep clock is threshold-1s (not overdue); the
    # clock advances to threshold+1s during enumeration. The caller supplies
    # an explicit deterministic test clock (so p_now is injected in tests),
    # while _ref_now models the wall-clock advance across the callback.
    pre = threshold - timedelta(seconds=1)
    step = threshold + timedelta(seconds=1)
    clock = {"now": pre}

    def fake_ref_now(n):
        del n
        return clock["now"]

    monkeypatch.setattr(cs, "_ref_now", fake_ref_now)

    def roster_with_slow_enumeration(control):
        clock["now"] = step
        return [a], {}

    caplog.clear()
    summary = cs.run_due_sweep(
        cp=cp, roster=roster_with_slow_enumeration,
        observe=lambda g, n, c: cs.Observation("completed_observed"),
        now=pre, window_seconds=WINDOW, worker_id="w1",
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
    monkeypatch.setattr(cs, "_ref_now", lambda n: n)
    cp2 = FakeControlPlane()
    b = _seed_tenant(cp2, "org-b", "g_b", "ns_b")
    cs.run_due_sweep(
        cp=cp2, roster=[b], observe=lambda g, n, c: cs.Observation("completed_empty"),
        now=T0, window_seconds=WINDOW, worker_id="w0b",
        mode=cs.OBSERVATION_MODE, env={})
    pre2 = threshold - timedelta(seconds=1)
    exact = threshold
    clock2 = {"now": pre2}
    monkeypatch.setattr(cs, "_ref_now", lambda n: clock2["now"])

    def roster_exact(control):
        clock2["now"] = exact
        return [b], {}

    caplog.clear()

    def killed_observer(graph, now, control):
        raise KeyboardInterrupt("deploy kill after claim-time overdue check")

    with pytest.raises(KeyboardInterrupt):
        cs.run_due_sweep(
            cp=cp2, roster=roster_exact, observe=killed_observer,
            now=pre2, window_seconds=WINDOW, worker_id="w1b",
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
    assert observed_row["observation_due_at"] == fresh.isoformat()
    assert observed_row["claim_token"] is not None
    assert observed_row["attempts"] == 1
    assert observed_row["last_outcome"] is None
    row = _row(cp, "g_a")
    assert row["last_outcome"] == "completed_empty"
    assert row["overdue_owner"] is None and row["overdue_count"] == 0
    assert row["due_at"] == (fresh + timedelta(seconds=WINDOW)).isoformat()
    assert row["observation_due_at"] == (
        fresh + timedelta(seconds=WINDOW)).isoformat()

def test_mid_overdue_lease_expiring_exactly_at_threshold_preserves_action():
    """Review midlease: pre-sweep snapshot sees lease_live=true when the lease
    expires exactly at due+window; at claim time the RAW lease expiry equals
    the fresh clock (not live) and the missed window is durably flagged before
    the takeover/completion can overwrite the evidence."""
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    first = sc.memory_consolidation_window_claim(
        cp, org_id="org-a", graph_id="g_a", graph_namespace="ns_a",
        worker_id="first", claim_token="first", ttl_seconds=300,
        window_seconds=WINDOW, now=T0)
    assert first["claimed"] is True
    threshold = T0 + timedelta(seconds=WINDOW)
    nxt = sc.memory_consolidation_window_claim(
        cp, org_id="org-a", graph_id="g_a", graph_namespace="ns_a",
        worker_id="next", claim_token="next", ttl_seconds=300,
        window_seconds=WINDOW, now=threshold - timedelta(seconds=300))
    assert nxt["claimed"] is True
    assert nxt["lease_expires_at"] == threshold.isoformat()
    # Pre-sweep sees a live lease at threshold-1s; at threshold the lease and
    # the overdue boundary coincide.
    pre = threshold - timedelta(seconds=1)
    clock = {"now": pre}
    monkeypatch = pytest.MonkeyPatch()

    def fake_ref_now(n):
        del n
        return clock["now"]

    monkeypatch.setattr(cs, "_ref_now", fake_ref_now)
    try:
        def roster_at_threshold(control):
            clock["now"] = threshold
            return [a], {}

        summary = cs.run_due_sweep(
            cp=cp, roster=roster_at_threshold,
            observe=lambda g, n, c: cs.Observation("completed_observed"),
            now=pre, window_seconds=WINDOW, worker_id="w1",
            mode=cs.OBSERVATION_MODE, env={})
        assert summary["overdue_action_pre"]["actioned"] is False
        assert summary["overdue_action_mid"] is not None
        assert summary["overdue_action_mid"]["actioned"] is True
        row = _row(cp, "g_a")
        assert row["last_outcome"] == "completed_observed"
        assert row["overdue_count"] == 1
        assert row["overdue_owner"] == cs.DEFAULT_OWNER
        assert row["overdue_flagged_at"] == threshold.isoformat()
    finally:
        monkeypatch.undo()


def test_soft_deletion_after_enumeration_and_before_open_refuses_safely(
        caplog, monkeypatch):
    """Review org/deletion: soft-deleting an org/graph after roster enumeration
    must not claim/observe/open the graph. Fake PATCH transition triggers clear
    schedule/eligibility; observation revalidates active org + nondeleted
    default immediately before opening; restoring later starts fresh."""
    caplog.set_level(logging.INFO, logger="tortoise.consolidation_scheduler")
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    monkeypatch.setattr(cs, "_list_graph_names_write_free", lambda: {"ns_a"})
    opened = []
    monkeypatch.setattr(
        cs, "_open_write_free_projection",
        lambda name: (opened.append(name), (_ for _ in ()).throw(
            AssertionError("soft-deleted graph/org must not be opened")))[1])

    def roster_then_delete_org(control):
        rows, meta = cs.load_eligible_roster(
            control, org_iter=lambda: [{"org_id": "org-a"}],
            listed_graphs=lambda: {"ns_a"})
        control.query(
            "organizations", method="PATCH",
            filters=[("id", "eq", "org-a")],
            json_body={"deleted_at": T0.isoformat()})
        return rows, meta

    summary = cs.run_due_sweep(
        cp=cp, roster=roster_then_delete_org,
        observe=lambda *a: (_ for _ in ()).throw(
            AssertionError("soft-deleted org must not be observed")),
        now=T0, window_seconds=WINDOW, worker_id="w1",
        mode=cs.OBSERVATION_MODE, env={})
    assert summary["graphs"][0]["claimed"] is False
    assert summary["graphs"][0]["reason"] == "graph_unlisted"
    assert summary["coverage"]["roster_size"] == 0  # deleted org excluded
    assert opened == []
    assert cp.tables.get("memory_consolidation_schedule", []) == []
    assert cp.tables.get("memory_consolidation_eligibility", []) == []
    assert cs.observe_graph_readonly(a, T0, cp) == cs.Observation(
        "unavailable", "org_not_active")

    # Restoring the org makes the graph eligible again with a fresh period.
    cp.query(
        "organizations", method="PATCH",
        filters=[("id", "eq", "org-a")],
        json_body={"deleted_at": None})
    restored = cs.run_due_sweep(
        cp=cp, roster=[a], observe=lambda *a: cs.Observation("completed_observed"),
        now=T0 + timedelta(seconds=10), window_seconds=WINDOW,
        worker_id="w2", mode=cs.OBSERVATION_MODE, env={})
    assert restored["graphs"][0]["claimed"] is True
    assert restored["graphs"][0]["attempt"] == 1
    assert _row(cp, "g_a")["last_outcome"] == "completed_observed"

    # Graph-level soft delete after enumeration: PATCH status transition resets
    # fake state (parity with SQL trigger); observation guard refuses before
    # opening; restore gives a fresh claim attempt 1.
    cp.query(
        "graphs", method="PATCH", filters=[("id", "eq", "g_a")],
        json_body={"status": "deleted", "deleted_at": T0.isoformat()})
    assert cp.tables.get("memory_consolidation_schedule", []) == []
    assert cs.observe_graph_readonly(a, T0, cp) == cs.Observation(
        "unavailable", "graph_not_active")
    cp.query(
        "graphs", method="PATCH", filters=[("id", "eq", "g_a")],
        json_body={"status": "active", "deleted_at": None})
    assert cp.tables.get("memory_consolidation_schedule", []) == []
    again = cs.run_due_sweep(
        cp=cp, roster=[a], observe=lambda *a: cs.Observation("completed_observed"),
        now=T0 + timedelta(seconds=20), window_seconds=WINDOW,
        worker_id="w3", mode=cs.OBSERVATION_MODE, env={})
    assert again["graphs"][0]["claimed"] is True
    assert again["graphs"][0]["attempt"] == 1
    assert _row(cp, "g_a")["last_outcome"] == "completed_observed"

    # Namespace change alone via PATCH resets eligibility/schedule too.
    cp.query(
        "graphs", method="PATCH", filters=[("id", "eq", "g_a")],
        json_body={"namespace": "ns_a_renamed"})
    assert cp.tables.get("memory_consolidation_schedule", []) == []
    assert cp.tables.get("memory_consolidation_eligibility", []) == []
    # Graph deleted_at alone (status still active) is refused by identity guard
    # AND by the fake claim/anchor RPC parity checks.
    cp.query(
        "graphs", method="PATCH", filters=[("id", "eq", "g_a")],
        json_body={"namespace": "ns_a", "deleted_at": T0.isoformat()})
    assert cs.observe_graph_readonly(a, T0, cp) == cs.Observation(
        "unavailable", "graph_not_active")
    deleted_claim = sc.memory_consolidation_window_claim(
        cp, org_id="org-a", graph_id="g_a", graph_namespace="ns_a",
        worker_id="w-del", claim_token="tok-del", ttl_seconds=300,
        window_seconds=WINDOW, now=T0)
    assert deleted_claim["claimed"] is False
    assert deleted_claim["reason"] == "graph_unlisted"
    deleted_anchor = sc.memory_consolidation_eligibility_anchor(
        cp, org_id="org-a", graph_id="g_a", graph_namespace="ns_a", now=T0)
    assert deleted_anchor["anchored"] is False
    assert deleted_anchor["reason"] == "not_eligible"
    # Batched independent roster excludes graph.deleted_at alone too.
    roster_now, complete, reason = cs.load_independent_roster(cp)
    assert roster_now == [] and complete is True and reason is None
    assert opened == []


def test_bounded_observation_deadline_moves_to_b_and_ignores_late_result(
        monkeypatch):
    """Review stall/bounded: a stuck observation A times out, B runs while A is
    still stuck, and A's late result can never overwrite A's recorded
    unavailable outcome (no late completion)."""
    import threading

    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    b = _seed_tenant(cp, "org-b", "g_b", "ns_b")
    entered = threading.Event()
    release = threading.Event()
    b_seen = threading.Event()
    a_done = threading.Event()

    def observe(graph, now, control):
        if graph.graph_id == "g_a":
            entered.set()
            release.wait(timeout=5)
            a_done.set()
            return cs.Observation("completed_observed")
        b_seen.set()
        return cs.Observation("completed_observed")

    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            cs.run_due_sweep, cp=cp, roster=[a, b], observe=observe,
            now=T0, window_seconds=WINDOW, worker_id="w1",
            mode=cs.OBSERVATION_MODE, observation_timeout_s=0.15, env={})
        try:
            assert entered.wait(timeout=2)
            # B observed even though A is still blocked/release unset.
            assert b_seen.wait(timeout=2)
            summary = fut.result(timeout=3)
            by_graph = {e["graph_id"]: e for e in summary["graphs"]}
            assert by_graph["g_a"]["outcome"] == "unavailable"
            assert by_graph["g_a"]["error_class"] == "observation_timeout"
            assert by_graph["g_b"]["outcome"] == "completed_observed"
            row_a = _row(cp, "g_a")
            assert row_a["last_outcome"] == "unavailable"
            assert row_a["last_error_class"] == "observation_timeout"
            assert row_a["last_completed_at"] is None
        finally:
            release.set()
    assert a_done.wait(timeout=2)
    # The late observer return did NOT complete/overwrite A's schedule row.
    row_a = _row(cp, "g_a")
    assert row_a["last_outcome"] == "unavailable"
    assert row_a["last_completed_at"] is None


def test_observation_pool_is_bounded_and_fails_fast_when_saturated(monkeypatch):
    """Bounded resource usage: at most max_workers observations exist. With
    one stuck observation and a 1-slot pool, the next graph fails fast
    observation_pool_exhausted without spawning another thread; after release
    the slot recovers."""
    import threading

    pool = cs._BoundedObservationPool(1)
    monkeypatch.setattr(cs, "_OBSERVATION_POOL", pool)
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    b = _seed_tenant(cp, "org-b", "g_b", "ns_b")
    release = threading.Event()
    done = threading.Event()
    calls = []

    def observe(graph, now, control):
        calls.append(graph.graph_id)
        if graph.graph_id == "g_a":
            release.wait(timeout=5)
            done.set()
        return cs.Observation("completed_observed")

    try:
        summary = cs.run_due_sweep(
            cp=cp, roster=[a, b], observe=observe,
            now=T0, window_seconds=WINDOW, worker_id="w1",
            mode=cs.OBSERVATION_MODE, observation_timeout_s=0.08, env={})
        # A was started; B could not get a slot and was NOT invoked.
        assert calls == ["g_a"]
        by_graph = {e["graph_id"]: e for e in summary["graphs"]}
        assert by_graph["g_a"]["outcome"] == "unavailable"
        assert by_graph["g_a"]["error_class"] == "observation_timeout"
        assert by_graph["g_b"]["error_class"] == "observation_pool_exhausted"
    finally:
        release.set()
    assert done.wait(timeout=2)
    # Give the worker thread a moment to release the slot, then prove recovery.
    for _ in range(100):
        if pool._slots.acquire(blocking=False):
            pool._slots.release()
            break
        import time
        time.sleep(0.01)
    else:
        raise AssertionError("observation pool slot did not recover")
    # Reset A's due state so next sweep can claim it; pool accepts observation.
    row = _row(cp, "g_a")
    row["due_at"] = T0.isoformat()
    row["last_outcome"] = None
    recovered = cs.run_due_sweep(
        cp=cp, roster=[a], observe=lambda g, n, c: cs.Observation("completed_empty"),
        now=T0 + timedelta(seconds=1), window_seconds=WINDOW,
        worker_id="w2", mode=cs.OBSERVATION_MODE, observation_timeout_s=0.5, env={})
    assert recovered["graphs"][0]["outcome"] == "completed_empty"


def test_observation_under_deadline_sets_actual_read_timeout(monkeypatch):
    """Bounded read-only observation must pass an explicit finite timeout to
    real projection reads (not rely on an unbounded/env-disabled default)."""
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    timeouts = []

    class _TimedGraph:
        def ro_query(self, cypher, params=None, timeout=None):
            timeouts.append(timeout)
            from types import SimpleNamespace
            return SimpleNamespace(result_set=[])

    class _Proj:
        def __init__(self):
            self.g = _TimedGraph()

        def close(self):
            return None

    monkeypatch.setattr(cs, "_list_graph_names_write_free", lambda: {"ns_a"})
    monkeypatch.setattr(sc, "_default_graph_row_with_status", lambda _cp, _org, **_kw: (
        {"id": "g_a", "namespace": "ns_a", "deleted_at": None}, False))
    monkeypatch.setattr(cs, "_open_write_free_projection", lambda ns: _Proj())
    obs = cs._run_observation_bounded(
        cs.observe_graph_readonly, a, T0, cp, 0.75)
    assert obs == cs.Observation("completed_empty")
    assert timeouts and all(isinstance(t, int) and 0 < t <= 750 for t in timeouts)


def test_hosted_sweep_isolated_from_boot_worker_and_bounded_under_stall(
        monkeypatch):
    """Review stall: hosted durable sweep runs on a dedicated named daemon
    worker (separate from tortoise-boot-sweep); with graph A's observation
    blocked, graph B still completes AND shared boot maintenance runs while A
    is still stuck."""
    import asyncio
    import threading

    from tortoise import hosted_api as hosted
    from tortoise.monitoring import run_on_daemon_worker as real_daemon

    cp = FakeControlPlane()
    _seed_tenant(cp, "org-a", "g_a", "ns_a")
    _seed_tenant(cp, "org-b", "g_b", "ns_b")
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)
    monkeypatch.setattr(cs, "_list_graph_names_write_free", lambda: {"ns_a", "ns_b"})
    monkeypatch.setattr(cs, "OBSERVATION_TIMEOUT_S", 0.15)
    entered = threading.Event()
    release = threading.Event()
    second = threading.Event()
    a_done = threading.Event()

    def observe(graph, now, control):
        if graph.graph_id == "g_a":
            entered.set()
            release.wait(timeout=5)
            a_done.set()
            return cs.Observation("completed_observed")
        second.set()
        return cs.Observation("completed_observed")

    monkeypatch.setattr(cs, "observe_graph_readonly", observe)
    monkeypatch.setattr(
        hosted, "_iter_registered_orgs",
        lambda require_complete=False: [
            {"org_id": "org-a", "graph_name": "ns_a"},
            {"org_id": "org-b", "graph_name": "ns_b"}])

    async def once(interval, *, run_pass, poll_seconds):
        await run_pass()

    monkeypatch.setattr(cs, "sweep_loop", once)
    worker_names = []

    async def spy_daemon(fn, *, name, timeout=None):
        worker_names.append(name)
        return await real_daemon(fn, name=name, timeout=timeout)

    monkeypatch.setattr(hosted, "run_on_daemon_worker", spy_daemon)
    maintenance = threading.Event()

    async def main():
        sweep = asyncio.create_task(hosted._memory_consolidation_sweep_loop(86400))
        assert await asyncio.to_thread(entered.wait, 2)
        # Independent boot maintenance on the shared boot worker runs while
        # the durable sweep worker is stuck inside A's observation.
        await asyncio.wait_for(
            hosted.run_on_daemon_worker(
                maintenance.set, name="tortoise-boot-sweep"), timeout=1.5)
        assert maintenance.is_set()
        assert await asyncio.to_thread(second.wait, 2)
        assert second.is_set()
        assert not release.is_set()
        await asyncio.wait_for(sweep, timeout=3)

    try:
        asyncio.run(main())
    finally:
        release.set()
    assert a_done.wait(timeout=2)
    assert "tortoise-memory-consolidation-sweep" in worker_names
    # The durable sweep itself was not submitted to shared boot worker.
    assert worker_names[0] == "tortoise-memory-consolidation-sweep"
    assert _row(cp, "g_a")["last_outcome"] == "unavailable"
    assert _row(cp, "g_a")["last_error_class"] == "observation_timeout"
    assert _row(cp, "g_b")["last_outcome"] == "completed_observed"


def test_expired_observation_stops_remaining_graph_queries_and_releases_slot(
        monkeypatch):
    """RC8B: after the observation deadline, the abandoned worker must stop
    issuing graph queries and release its bounded-pool slot promptly rather
    than walking the remaining Object nodes."""
    import time
    from types import SimpleNamespace

    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    pool = cs._BoundedObservationPool(1)
    monkeypatch.setattr(cs, "_OBSERVATION_POOL", pool)

    calls = []
    altitude_calls = []

    class _Graph:
        def ro_query(self, cypher, params=None, timeout=None):
            calls.append((time.monotonic(), cypher, timeout))
            if "MATCH (o:Object)" in cypher:
                time.sleep(0.9)
                return SimpleNamespace(result_set=[
                    [f"o{i}", {"altitude": "spine"}
                     if i % 2 else {"objectKind": "custom:Widget"}]
                    for i in range(200)
                ])
            if "MATCH (m:Meta" in cypher:
                time.sleep(0.005)
            return SimpleNamespace(result_set=[])

    class _Proj:
        def __init__(self):
            self.g = _Graph()
            self.closed = False

        def close(self):
            self.closed = True

    proj = _Proj()
    real_resolve = mc._resolve_altitude

    def resolve(props, *, reg=None, proj=None):
        altitude_calls.append(1)
        return real_resolve(props, reg=reg, proj=proj)

    monkeypatch.setattr(cs, "_list_graph_names_write_free", lambda: {"ns_a"})
    monkeypatch.setattr(sc, "_default_graph_row_with_status", lambda _cp, _org, **_kw: (
        {"id": "g_a", "namespace": "ns_a", "deleted_at": None}, False))
    monkeypatch.setattr(cs, "_open_write_free_projection", lambda ns: proj)
    monkeypatch.setattr(mc, "_resolve_altitude", resolve)

    obs = cs._run_observation_bounded(
        cs.observe_graph_readonly, a, T0, cp, 0.8)
    assert obs == cs.Observation("unavailable", "observation_timeout")
    acquired = False
    deadline = time.monotonic() + 0.8
    while time.monotonic() < deadline:
        if pool._slots.acquire(blocking=False):
            acquired = True
            pool._slots.release()
            break
        time.sleep(0.01)
    assert acquired, "pool slot was not released promptly after timeout"
    assert len(calls) == 2, [c[1] for c in calls]
    assert len(altitude_calls) == 0
    assert proj.closed is True


def test_per_query_timeout_tracks_remaining_observation_budget(monkeypatch):
    """RC8B: each graph query gets the remaining wall budget, not a fresh
    full observation timeout."""
    import time
    from types import SimpleNamespace

    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    calls = []

    class _Graph:
        def ro_query(self, cypher, params=None, timeout=None):
            calls.append((time.monotonic(), timeout))
            time.sleep(0.03)
            return SimpleNamespace(result_set=[])

    class _Proj:
        def __init__(self):
            self.g = _Graph()

        def close(self):
            return None

    monkeypatch.setattr(cs, "_list_graph_names_write_free", lambda: {"ns_a"})
    monkeypatch.setattr(sc, "_default_graph_row_with_status", lambda _cp, _org, **_kw: (
        {"id": "g_a", "namespace": "ns_a", "deleted_at": None}, False))
    monkeypatch.setattr(cs, "_open_write_free_projection", lambda ns: _Proj())
    start = time.monotonic()
    deadline = start + 0.5
    obs = cs._run_observation_bounded(
        cs.observe_graph_readonly, a, T0, cp, 0.5)
    assert obs == cs.Observation("completed_empty")
    assert len(calls) >= 2
    timeouts = [t for _, t in calls]
    assert all(isinstance(t, int) and 0 < t <= 500 for t in timeouts)
    assert timeouts[-1] < timeouts[0] - 20
    for called_at, timeout in calls:
        remaining_ms = int((deadline - called_at) * 1000)
        assert timeout <= max(1, remaining_ms + 15)


def test_timed_out_observation_ignores_late_result_and_closes_projection(
        monkeypatch):
    """RC8B: a late worker returns nothing to scheduling state, stops its
    remaining queries, and still closes the projection safely."""
    import threading
    import time
    from types import SimpleNamespace

    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    entered = threading.Event()
    release = threading.Event()
    calls = []

    class _Graph:
        def ro_query(self, cypher, params=None, timeout=None):
            calls.append(cypher)
            if len(calls) == 1:
                entered.set()
                release.wait(timeout=2)
            return SimpleNamespace(result_set=[])

    class _Proj:
        def __init__(self):
            self.g = _Graph()
            self.closed = False

        def close(self):
            self.closed = True

    proj = _Proj()
    monkeypatch.setattr(cs, "_list_graph_names_write_free", lambda: {"ns_a"})
    monkeypatch.setattr(sc, "_default_graph_row_with_status", lambda _cp, _org, **_kw: (
        {"id": "g_a", "namespace": "ns_a", "deleted_at": None}, False))
    monkeypatch.setattr(cs, "_open_write_free_projection", lambda ns: proj)

    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            cs.run_due_sweep, cp=cp, roster=[a],
            observe=cs.observe_graph_readonly, now=T0,
            window_seconds=WINDOW, worker_id="w1",
            mode=cs.OBSERVATION_MODE, observation_timeout_s=0.2, env={})
        assert entered.wait(timeout=2)
        summary = fut.result(timeout=3)
    assert summary["graphs"][0]["error_class"] == "observation_timeout"
    assert _row(cp, "g_a")["last_outcome"] == "unavailable"
    assert _row(cp, "g_a")["last_error_class"] == "observation_timeout"
    assert _row(cp, "g_a")["last_completed_at"] is None

    release.set()
    deadline = time.monotonic() + 1.0
    while not proj.closed and time.monotonic() < deadline:
        time.sleep(0.01)
    assert proj.closed is True
    assert len(calls) == 1
    assert _row(cp, "g_a")["last_outcome"] == "unavailable"
    assert _row(cp, "g_a")["last_completed_at"] is None


def test_bounded_observation_success_path_unchanged(monkeypatch):
    """RC8B: a normal bounded observation still reaches the same outcome and
    closes the projection."""
    from types import SimpleNamespace

    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    timeouts = []

    class _Graph:
        def ro_query(self, cypher, params=None, timeout=None):
            timeouts.append(timeout)
            if "MATCH (o:Object)" in cypher:
                rows = [["o1", {"name": "Goal", "altitude": "spine"}]]
            elif "count(DISTINCT p)" in cypher:
                rows = [[1, 1]]
            else:
                rows = []
            return SimpleNamespace(result_set=rows)

    class _Proj:
        def __init__(self):
            self.g = _Graph()
            self.closed = False

        def close(self):
            self.closed = True

    proj = _Proj()
    monkeypatch.setattr(cs, "_list_graph_names_write_free", lambda: {"ns_a"})
    monkeypatch.setattr(sc, "_default_graph_row_with_status", lambda _cp, _org, **_kw: (
        {"id": "g_a", "namespace": "ns_a", "deleted_at": None}, False))
    monkeypatch.setattr(cs, "_open_write_free_projection", lambda ns: proj)

    obs = cs._run_observation_bounded(
        cs.observe_graph_readonly, a, T0, cp, 0.5)
    assert obs == cs.Observation("completed_observed")
    assert timeouts and all(isinstance(t, int) and 0 < t <= 500 for t in timeouts)
    assert proj.closed is True
