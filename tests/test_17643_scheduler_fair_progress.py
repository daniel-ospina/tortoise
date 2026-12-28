"""#17643/#17645: bounded fair progress of the memory-consolidation sweep.

Regression for the head-of-line starvation bug: ``run_due_sweep`` sliced
``eligible[:max_claims]`` before testing due state, so on a stable ID-ordered
roster larger than the cap, every later graph stayed unscheduled forever
(never_scheduled in the independent coverage roster). The fix rotates a
DURABLE per-sweep cursor (``memory_consolidation_sweep_cursor``) to start
strictly after the last INSPECTED roster key, separates roster-inspected from
actual-claims budgets, and keeps lease fencing / observation semantics.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.fake_control_plane import FakeControlPlane
from tortoise import consolidation_scheduler as cs
from tortoise import supabase_control as sc

T0 = datetime(2026, 12, 29, tzinfo=UTC)
WINDOW = 86400


def _seed_tenant(cp, org: str, graph: str, namespace: str):
    cp.seed("organizations", [{
        "id": org, "name": org, "graph_name": namespace, "deleted_at": None,
    }])
    cp.seed("graphs", [{
        "id": graph, "org_id": org, "name": "default", "kind": "default",
        "namespace": namespace, "status": "active", "deleted_at": None,
    }])
    return cs.EligibleGraph(org, graph, namespace)


def _sched_row(cp, org: str, graph: str, namespace: str, **over):
    row = {
        "org_id": org, "graph_id": graph, "graph_namespace": namespace,
        "due_at": (T0 + timedelta(seconds=WINDOW)).isoformat(),
        "window_seconds": WINDOW, "claim_token": None, "claimed_by": None,
        "lease_expires_at": None, "attempts": 0, "coalesced_windows": 0,
        "last_outcome": "completed_empty", "last_outcome_at": T0.isoformat(),
        "last_error_class": None, "last_attempt_at": T0.isoformat(),
        "last_completed_at": T0.isoformat(), "last_applied": False,
        "overdue_flagged_at": None, "overdue_owner": None, "overdue_count": 0,
        "updated_at": T0.isoformat(),
    }
    row.update(over)
    cp.seed("memory_consolidation_schedule", [row])
    return row


def _observed(graph, now, control):
    return cs.Observation("completed_observed")


def test_starvation_repro_later_graph_scheduled_within_bounded_polls():
    """The parent's isolated reproduction: 3 eligible defaults, max_claims=2,
    six 5-minute polls from T0. Old code: only A/B observed; C never_scheduled."""
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    b = _seed_tenant(cp, "org-b", "g_b", "ns_b")
    c = _seed_tenant(cp, "org-c", "g_c", "ns_c")

    summaries = [
        cs.run_due_sweep(
            cp=cp, roster=[a, b, c], observe=_observed,
            run_worker=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no worker")),
            now=T0 + timedelta(minutes=5 * i), window_seconds=WINDOW,
            worker_id=f"poll-{i}", mode=cs.OBSERVATION_MODE, max_claims=2, env={})
        for i in range(6)
    ]

    # Bounded per poll, and actual claims are reported separately from roster
    # entries inspected.
    assert summaries[0]["inspection_budget"] == 4  # 2 x max_claims
    assert summaries[0]["claimed_count"] == 2
    assert summaries[0]["inspected"] == 2
    assert summaries[0]["eligible"] == 3
    assert summaries[0]["deferred"] == 1
    assert all(s["inspected"] <= s["inspection_budget"] for s in summaries)
    # Poll 2 inspects the rotated arc [c, a, b] (3 <= 4) and claims c.
    assert summaries[1]["claimed_count"] == 1
    assert summaries[1]["inspected"] == 3

    rows = {r["graph_id"]: r for r in cp.tables["memory_consolidation_schedule"]}
    assert set(rows) == {"g_a", "g_b", "g_c"}
    assert rows["g_c"]["last_outcome"] == "completed_observed"
    assert rows["g_c"]["last_completed_at"] is not None
    # C was reached on the second poll, not starved to never_scheduled.
    assert rows["g_c"]["last_completed_at"] == (
        T0 + timedelta(minutes=5)).isoformat()

    # Coverage at the end of the run sees all three as observed (no unknown).
    final_cov = summaries[-1]["coverage"]
    assert final_cov["counts"]["unknown"] == 0
    assert final_cov["overdue"] == []

    # The rotation position is durable control-plane state, not process state.
    cursor = cp.tables.get("memory_consolidation_sweep_cursor", [])
    assert len(cursor) == 1
    assert cursor[0]["id"] == "global"
    assert cursor[0]["after_graph_id"] in {"g_a", "g_b", "g_c"}


def test_later_eligible_default_behind_not_due_leased_and_failed_rows():
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    b = _seed_tenant(cp, "org-b", "g_b", "ns_b")
    c = _seed_tenant(cp, "org-c", "g_c", "ns_c")
    d = _seed_tenant(cp, "org-d", "g_d", "ns_d")

    # a: not due (future due); b: due but live-leased by another worker;
    # c: failed earlier with a future retry (not due); d: later default, no row.
    _sched_row(cp, "org-a", "g_a", "ns_a")
    _sched_row(
        cp, "org-b", "g_b", "ns_b", due_at=(T0 - timedelta(seconds=10)).isoformat(),
        claim_token="other-token", claimed_by="other-worker",
        lease_expires_at=(T0 + timedelta(seconds=300)).isoformat(),
        last_outcome="completed_observed")
    _sched_row(
        cp, "org-c", "g_c", "ns_c", due_at=(T0 + timedelta(seconds=3600)).isoformat(),
        last_outcome="failed", last_error_class="graph_timeout",
        last_completed_at=None)

    # One pass with a wide inspection budget skips the leading not-due/leased/
    # failed rows without consuming the claim budget, and claims d.
    summary = cs.run_due_sweep(
        cp=cp, roster=[a, b, c, d], observe=_observed, now=T0,
        window_seconds=WINDOW, worker_id="w1", mode=cs.OBSERVATION_MODE,
        max_claims=1, max_inspections=10, env={})
    assert summary["claimed_count"] == 1
    assert summary["inspected"] == 4
    by_graph = {g["graph_id"]: g for g in summary["graphs"]}
    assert by_graph["g_a"]["claimed"] is False and by_graph["g_a"]["reason"] == "not_due"
    assert by_graph["g_b"]["claimed"] is False and by_graph["g_b"]["reason"] == "lease_held"
    assert by_graph["g_c"]["claimed"] is False and by_graph["g_c"]["reason"] == "not_due"
    assert by_graph["g_d"]["claimed"] is True
    assert by_graph["g_d"]["outcome"] == "completed_observed"
    d_row = next(r for r in cp.tables["memory_consolidation_schedule"]
                 if r["graph_id"] == "g_d")
    assert d_row["last_outcome"] == "completed_observed"

    # Same pre-state with DEFAULT budgets (inspection=2 x claims=1): two
    # bounded polls reach d; the first poll claims nothing but still advances.
    cp2 = FakeControlPlane()
    seeds = [_seed_tenant(cp2, f"org-{x}", f"g_{x}", f"ns_{x}") for x in "abcd"]
    _sched_row(cp2, "org-a", "g_a", "ns_a")
    _sched_row(
        cp2, "org-b", "g_b", "ns_b", due_at=(T0 - timedelta(seconds=10)).isoformat(),
        claim_token="other-token", claimed_by="other-worker",
        lease_expires_at=(T0 + timedelta(seconds=300)).isoformat(),
        last_outcome="completed_observed")
    _sched_row(
        cp2, "org-c", "g_c", "ns_c",
        due_at=(T0 + timedelta(seconds=3600)).isoformat(),
        last_outcome="failed", last_error_class="graph_timeout",
        last_completed_at=None)
    first = cs.run_due_sweep(
        cp=cp2, roster=seeds, observe=_observed, now=T0, window_seconds=WINDOW,
        worker_id="w1", mode=cs.OBSERVATION_MODE, max_claims=1, env={})
    assert first["inspected"] == 2 and first["claimed_count"] == 0
    assert [g["graph_id"] for g in first["graphs"]] == ["g_a", "g_b"]
    second = cs.run_due_sweep(
        cp=cp2, roster=seeds, observe=_observed, now=T0, window_seconds=WINDOW,
        worker_id="w2", mode=cs.OBSERVATION_MODE, max_claims=1, env={})
    assert second["inspected"] == 2 and second["claimed_count"] == 1
    assert [g["graph_id"] for g in second["graphs"]] == ["g_c", "g_d"]
    assert second["graphs"][1]["outcome"] == "completed_observed"


def test_roster_larger_than_limit_bounded_rotation_and_durable_cursor():
    cp = FakeControlPlane()
    seeds = [_seed_tenant(cp, f"org-{x}", f"g_{x}", f"ns_{x}") for x in "abcdefg"]

    # All not due: zero claims, so this isolates bounded INSPECTION rotation.
    for x in "abcdefg":
        _sched_row(cp, f"org-{x}", f"g_{x}", f"ns_{x}")

    inspected_by_pass = []
    for i in range(4):
        summary = cs.run_due_sweep(
            cp=cp, roster=seeds, observe=_observed, now=T0,
            window_seconds=WINDOW, worker_id=f"w{i}", mode=cs.OBSERVATION_MODE,
            max_claims=1, env={})  # inspection budget defaults to 2
        assert summary["claimed_count"] == 0
        assert summary["inspected"] <= 2
        assert len(summary["graphs"]) == summary["inspected"]
        inspected_by_pass.append([g["graph_id"] for g in summary["graphs"]])

    # Bounded per pass, yet every roster entry is inspected across passes.
    flat = [gid for batch in inspected_by_pass for gid in batch]
    assert set(flat) == {f"g_{x}" for x in "abcdefg"}
    assert len(flat) <= 8 and flat[0] == "g_a"

    # Durable across a "restart" (no process state exists): seeding the cursor
    # directly to g_e makes the next pass start strictly after it -> g_f, g_g.
    cursor_row = cp.tables["memory_consolidation_sweep_cursor"][0]
    cursor_row["after_org_id"] = "org-e"
    cursor_row["after_graph_id"] = "g_e"
    after_restart = cs.run_due_sweep(
        cp=cp, roster=seeds, observe=_observed, now=T0,
        window_seconds=WINDOW, worker_id="restarted", mode=cs.OBSERVATION_MODE,
        max_claims=1, env={})
    assert [g["graph_id"] for g in after_restart["graphs"]] == ["g_f", "g_g"]
    assert after_restart["cursor"]["read"] == {
        "after_org_id": "org-e", "after_graph_id": "g_e"}

    # Actual claims are also bounded and fair when every graph is due: one
    # claim per poll reaches all 7 within 7 polls.
    cp2 = FakeControlPlane()
    fresh = [_seed_tenant(cp2, f"org-{x}", f"g_{x}", f"ns_{x}") for x in "abcdefg"]
    claimed_log = []
    for i in range(7):
        summary = cs.run_due_sweep(
            cp=cp2, roster=fresh, observe=_observed,
            now=T0 + timedelta(minutes=5 * i), window_seconds=WINDOW,
            worker_id=f"p{i}", mode=cs.OBSERVATION_MODE, max_claims=1, env={})
        assert summary["claimed_count"] <= 1
        assert summary["inspected"] <= 2
        claimed_log.extend(
            g["graph_id"] for g in summary["graphs"] if g.get("claimed"))
    assert sorted(claimed_log) == [f"g_{x}" for x in "abcdefg"]
    assert len(claimed_log) == 7  # each exactly once, no starvation


def test_sweep_cursor_compare_and_set_contract():
    cp = FakeControlPlane()
    assert sc.memory_consolidation_sweep_cursor_read(cp) == (None, None)

    # Absent row with a non-null expected cursor is cursor_moved (absent) and
    # must not seed a row.
    absent = sc.memory_consolidation_sweep_cursor_advance(
        cp, after_org_id="org-a", after_graph_id="g_a",
        expected_org_id="org-gone", expected_graph_id="g_gone", now=T0)
    assert absent["advanced"] is False and absent["reason"] == "cursor_moved"
    assert absent["after_org_id"] is None and absent["after_graph_id"] is None
    assert cp.tables.get("memory_consolidation_sweep_cursor", []) == []

    first = sc.memory_consolidation_sweep_cursor_advance(
        cp, after_org_id="org-a", after_graph_id="g_a", now=T0)
    assert first["advanced"] is True
    assert sc.memory_consolidation_sweep_cursor_read(cp) == ("org-a", "g_a")

    # A slower worker holding the pre-advance cursor cannot roll it backwards.
    stale = sc.memory_consolidation_sweep_cursor_advance(
        cp, after_org_id="org-z", after_graph_id="g_z",
        expected_org_id=None, expected_graph_id=None, now=T0)
    assert stale["advanced"] is False and stale["reason"] == "cursor_moved"
    assert sc.memory_consolidation_sweep_cursor_read(cp) == ("org-a", "g_a")

    moved = sc.memory_consolidation_sweep_cursor_advance(
        cp, after_org_id="org-b", after_graph_id="g_b",
        expected_org_id="org-a", expected_graph_id="g_a", now=T0)
    assert moved["advanced"] is True
    assert sc.memory_consolidation_sweep_cursor_read(cp) == ("org-b", "g_b")

    with pytest.raises(ValueError, match="expected cursor"):
        sc.memory_consolidation_sweep_cursor_advance(
            cp, after_org_id="org-c", after_graph_id="g_c",
            expected_org_id="org-b", expected_graph_id=None)


def test_cursor_read_failure_is_visible_and_does_not_break_progress(monkeypatch):
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    b = _seed_tenant(cp, "org-b", "g_b", "ns_b")
    monkeypatch.setattr(
        sc, "memory_consolidation_sweep_cursor_read",
        lambda _cp: (_ for _ in ()).throw(RuntimeError("cursor table down")))
    summary = cs.run_due_sweep(
        cp=cp, roster=[a, b], observe=_observed, now=T0,
        window_seconds=WINDOW, worker_id="w1", mode=cs.OBSERVATION_MODE,
        max_claims=2, env={})
    assert summary["cursor"]["read_error"] == "RuntimeError"
    assert summary["claimed_count"] == 2
    assert summary["cursor"]["advance"]["advanced"] is True


def test_interruption_inside_graph_observation_does_not_block_later_graphs():
    """Blocker regression: the cursor is checkpointed BEFORE a graph's blocking
    observation. A restart after the interrupted worker's lease expired would
    otherwise re-enter the same blocking graph forever and never schedule C."""
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    b = _seed_tenant(cp, "org-b", "g_b", "ns_b")
    c = _seed_tenant(cp, "org-c", "g_c", "ns_c")

    def killing_observer(graph, now, control):
        if graph.graph_id == "g_b":
            raise KeyboardInterrupt("simulated deploy kill inside B")
        return cs.Observation("completed_observed")

    with pytest.raises(KeyboardInterrupt):
        cs.run_due_sweep(
            cp=cp, roster=[a, b, c], observe=killing_observer, now=T0,
            window_seconds=WINDOW, worker_id="w1", mode=cs.OBSERVATION_MODE,
            max_claims=2, env={})
    # Cursor was durably checkpointed at B BEFORE the blocking observation.
    cursor = cp.tables["memory_consolidation_sweep_cursor"][0]
    assert cursor["after_graph_id"] == "g_b"
    assert cursor["after_org_id"] == "org-b"
    rows = {r["graph_id"]: r for r in cp.tables["memory_consolidation_schedule"]}
    assert rows["g_a"]["last_outcome"] == "completed_observed"
    assert rows["g_b"]["claim_token"] is not None  # claimed, died before completion
    assert "g_c" not in rows  # never reached before the kill

    # Restart AFTER B's lease expired (T0+301): without the per-graph
    # checkpoint the pass would start at A again, reach B (due again), block and
    # die there — C would never be scheduled. With the checkpoint the restart
    # starts after B, claims C first, and completes it before reaching B.
    with pytest.raises(KeyboardInterrupt):
        cs.run_due_sweep(
            cp=cp, roster=[a, b, c], observe=killing_observer,
            now=T0 + timedelta(seconds=301), window_seconds=WINDOW,
            worker_id="w2", mode=cs.OBSERVATION_MODE, max_claims=2, env={})
    rows = {r["graph_id"]: r for r in cp.tables["memory_consolidation_schedule"]}
    assert rows["g_c"]["last_outcome"] == "completed_observed"
    assert rows["g_c"]["last_completed_at"] is not None
    # Cursor moved past C before hitting B again (no stale-CAS spin).
    cursor = cp.tables["memory_consolidation_sweep_cursor"][0]
    assert cursor["after_graph_id"] == "g_b"
    assert any(
        r.get("graph_id") == "g_b" and "claim_token" in r
        for r in cp.tables["memory_consolidation_schedule"])
    # A third restart starts after B, inspects the whole roster without any
    # blocking observer call (C/A not due, B's fresh claim is live-leased).
    calls = []

    def no_kill_observer(graph, now, control):
        calls.append(graph.graph_id)
        return cs.Observation("completed_observed")

    summary = cs.run_due_sweep(
        cp=cp, roster=[a, b, c], observe=no_kill_observer,
        now=T0 + timedelta(seconds=360), window_seconds=WINDOW,
        worker_id="w3", mode=cs.OBSERVATION_MODE, max_claims=2, env={})
    assert summary["claimed_count"] == 0
    assert calls == []  # all inspected rows refused before observation
    assert summary["inspected"] == 3


def test_idle_poll_batches_roster_and_skips_future_claims(monkeypatch):
    cp = FakeControlPlane()
    graphs = [_seed_tenant(cp, f"org-{i:03}", f"g_{i}", f"ns_{i}") for i in range(100)]
    for g in graphs:
        _sched_row(cp, g.org_id, g.graph_id, g.graph_namespace)
    orgs = [{"org_id": g.org_id} for g in graphs]
    listed = {g.graph_namespace for g in graphs}
    lookups = []
    query = cp.query

    def record_lookup(table, **kwargs):
        if table == "graphs" and any(k == "org_id" for k, _, _ in kwargs.get("filters") or []):
            lookups.append(kwargs["filters"])
        return query(table, **kwargs)

    monkeypatch.setattr(cp, "query", record_lookup)

    def poll():
        cp.rpc_calls.clear()
        return cs.run_due_sweep(
            cp=cp, now=T0, env={}, observe=_observed,
            roster=lambda db: cs.load_eligible_roster(
                db, org_iter=lambda: orgs, listed_graphs=lambda: listed))

    idle = poll()
    assert idle["inspected"] == len(graphs)
    assert idle["claims"] == {"not_due": len(graphs)}
    assert not lookups
    calls = [call[0] for call in cp.rpc_calls]
    assert "claim_memory_consolidation_window" not in calls
    assert calls.count("advance_memory_consolidation_sweep_cursor") <= 1

    # A single due entry behind an idle prefix must still pass through the
    # authoritative claim. A missing coverage snapshot cannot suppress work.
    cp.tables["memory_consolidation_schedule"][-1]["due_at"] = T0.isoformat()
    mixed = poll()
    assert mixed["claimed_count"] == 1
    assert [g["graph_id"] for g in mixed["graphs"] if g["claimed"]] == [graphs[-1].graph_id]
    assert sum(call[0] == "claim_memory_consolidation_window" for call in cp.rpc_calls) == 1
    assert mixed["coverage"]["counts"]["completed_observed"] == 1

    query_all = cp.query_all

    def partial(table, **kwargs):
        rows, complete = query_all(table, **kwargs)
        return rows, False if table == "memory_consolidation_schedule" else complete

    monkeypatch.setattr(cp, "query_all", partial)
    incomplete = poll()
    assert not incomplete["coverage"]["coverage_known"]
    assert sum(call[0] == "claim_memory_consolidation_window" for call in cp.rpc_calls) == len(graphs)

def test_cursor_read_failure_with_existing_cursor_recovers_from_durable(monkeypatch):
    """Blocker: a cursor READ error with an initialized durable cursor must not
    stop before any claim. The first checkpoint returns cursor_moved with the
    durable position; the pass recomputes its walk from there (bounded, no
    stale advancement)."""
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    b = _seed_tenant(cp, "org-b", "g_b", "ns_b")
    c = _seed_tenant(cp, "org-c", "g_c", "ns_c")
    # Existing durable cursor after A (as if a previous pass ended there).
    adv = sc.memory_consolidation_sweep_cursor_advance(
        cp, after_org_id="org-a", after_graph_id="g_a",
        expected_org_id=None, expected_graph_id=None, now=T0)
    assert adv["advanced"] is True
    calls = []

    def fail_read(_cp):
        calls.append("read")
        raise RuntimeError("cursor table read timeout")

    monkeypatch.setattr(sc, "memory_consolidation_sweep_cursor_read", fail_read)
    summary = cs.run_due_sweep(
        cp=cp, roster=[a, b, c], observe=_observed, now=T0,
        window_seconds=WINDOW, worker_id="w1", mode=cs.OBSERVATION_MODE,
        max_claims=2, env={})
    assert summary["cursor"]["read_error"] == "RuntimeError"
    assert summary["cursor"]["conflict"]["reason"] == "cursor_moved"
    assert summary["cursor"]["conflict"]["after_graph_id"] == "g_a"
    assert summary["cursor"]["recovered_from"] == {
        "after_org_id": "org-a", "after_graph_id": "g_a"}
    # The pass resumed strictly after the durable cursor: B and C claimed,
    # A was not re-worked first.
    assert summary["claimed_count"] == 2
    rows = {r["graph_id"]: r for r in cp.tables["memory_consolidation_schedule"]}
    assert set(rows) == {"g_b", "g_c"}
    assert rows["g_b"]["last_outcome"] == "completed_observed"
    assert rows["g_c"]["last_outcome"] == "completed_observed"
    cursor = cp.tables["memory_consolidation_sweep_cursor"][0]
    assert cursor["after_org_id"] == "org-c"
    assert cursor["after_graph_id"] == "g_c"
