"""#17643 (#16956): durable due-state scheduler and observation sweep.

Covers the restart reproduction (startup check, not sleep-first), concurrent
workers vs the expiring claim, coalesced windows, fair retry after failure,
identity changes on graph promotion, observation's read-only guarantee (no
writes, no model calls, no messages) and the hosted loop wiring.
"""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta

from tests.fake_control_plane import FakeControlPlane
from tortoise import consolidation_scheduler as cs
from tortoise import supabase_control as sc

ORG = "org-17643"
T0 = datetime(2026, 12, 29, tzinfo=UTC)
GRAPH_A = cs.EligibleGraph(ORG, "g_17643_a", "org_17643_a")
GRAPH_B = cs.EligibleGraph(ORG, "g_17643_b", "org_17643_b")


def _cp() -> FakeControlPlane:
    cp = FakeControlPlane()
    cp.seed("graphs", [
        {"id": "g_17643_a", "org_id": ORG, "name": "default", "kind": "default",
         "namespace": "org_17643_a", "status": "active", "deleted_at": None},
        {"id": "g_17643_b", "org_id": ORG, "name": "second", "kind": "custom",
         "namespace": "org_17643_b", "status": "active", "deleted_at": None},
    ])
    return cp


def _row(cp, graph_id="g_17643_a"):
    return next(r for r in cp.tables["memory_consolidation_schedule"]
                if r["graph_id"] == graph_id)


def test_restart_reproduction_startup_check_runs_due_work():
    """20 lifetimes of 4320 s gave 0 attempts with sleep-first; durable due
    state gives the startup pass and then only the genuinely due window."""
    cp = _cp()
    roster = [GRAPH_A]
    observed = []

    def observe(graph, now, control):
        observed.append(now)
        return cs.Observation("completed_observed")

    # Simulate 20 sequential lifetimes of 4,320 s in one day (0..82,080 s).
    for lifetime in range(20):
        cs.run_due_sweep(
            cp=cp, roster=roster, observe=observe,
            now=T0 + timedelta(seconds=4320 * lifetime),
            window_seconds=86400, worker_id=f"lifetime-{lifetime}", mode="observation")
    assert len(observed) == 1, "startup lifetime must observe once; later lifetimes not due"
    assert _row(cp)["last_outcome"] == "completed_observed"

    # The next daily window is due and claimed once.
    late = cs.run_due_sweep(
        cp=cp, roster=roster, observe=observe, now=T0 + timedelta(seconds=86400),
        window_seconds=86400, worker_id="lifetime-next", mode="observation")
    assert len(observed) == 2
    assert late["outcomes"] == {"completed_observed": 1}
    assert late["graphs"][0]["coalesced_windows"] == 0


def test_missed_windows_coalesce_into_one_claim():
    cp = _cp()
    roster = [GRAPH_A]
    seen = []
    cs.run_due_sweep(cp=cp, roster=roster, now=T0, window_seconds=86400,
                     observe=lambda g, n, c: cs.Observation("completed_empty"),
                     mode="observation")
    # Four days pass with no worker; one claim covers all three elapsed windows.
    summary = cs.run_due_sweep(
        cp=cp, roster=roster, now=T0 + timedelta(days=4), window_seconds=86400,
        observe=lambda g, n, c: (seen.append(1), cs.Observation("completed_empty"))[1],
        mode="observation")
    assert len(seen) == 1
    assert summary["graphs"][0]["coalesced_windows"] == 3
    assert summary["graphs"][0]["next_due_at"] == (
        T0 + timedelta(days=4 + 1)).isoformat()


def test_concurrent_workers_claim_once_and_other_sees_lease_held():
    cp = _cp()
    roster = [GRAPH_A]
    started = threading.Barrier(2)
    observed = []
    lock = threading.Lock()

    def observe(graph, now, control):
        with lock:
            observed.append(graph.graph_id)
        time.sleep(0.15)
        return cs.Observation("completed_observed")

    results = {}

    def worker(name):
        started.wait()
        results[name] = cs.run_due_sweep(
            cp=cp, roster=roster, observe=observe, now=T0,
            window_seconds=86400, worker_id=name, mode="observation")

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert observed == [GRAPH_A.graph_id]  # exactly one claim observed
    claim_reasons = [
        r["graphs"][0].get("reason")
        for r in results.values() if r["graphs"][0]["claimed"] is False
    ]
    assert len(claim_reasons) == 1
    assert claim_reasons[0] in ("lease_held", "not_due")


def test_replaced_worker_completion_is_refused_after_lease_expiry():
    cp = _cp()
    first = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="replaced",
        claim_token="tok-old", ttl_seconds=60, window_seconds=86400, now=T0)
    assert first["claimed"] is True
    # Lease expires; a live sweep claims and completes the window.
    second = cs.run_due_sweep(
        cp=cp, roster=[GRAPH_A], now=T0 + timedelta(seconds=61),
        window_seconds=86400, worker_id="current", mode="observation",
        observe=lambda g, n, c: cs.Observation("completed_empty"))
    assert second["graphs"][0]["claimed"] is True
    # The replaced worker's completion is fenced.
    stale = sc.memory_consolidation_window_complete(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, claim_token="tok-old",
        outcome="completed_observed", now=T0 + timedelta(seconds=62))
    assert stale == {**stale, "completed": False, "reason": "stale_claim"}
    assert _row(cp)["last_outcome"] == "completed_empty"


def test_failure_is_fair_retried_and_does_not_block_other_graphs():
    cp = _cp()
    graph_c = cs.EligibleGraph(ORG, "g_17643_c", "org_17643_c")
    cp.seed("graphs", [{"id": "g_17643_c", "org_id": ORG, "name": "third",
                        "kind": "custom", "namespace": "org_17643_c",
                        "status": "active", "deleted_at": None}])
    roster = [GRAPH_A, GRAPH_B, graph_c]

    def observe(graph, now, control):
        if graph.graph_id == GRAPH_A.graph_id:
            raise RuntimeError("graph read exploded")
        if graph.graph_id == GRAPH_B.graph_id:
            return cs.Observation("unavailable", "graph_unlisted")
        return cs.Observation("completed_observed")

    first = cs.run_due_sweep(
        cp=cp, roster=roster, observe=observe, now=T0, window_seconds=86400,
        worker_id="w1", mode="observation")
    assert first["outcomes"] == {
        "failed": 1, "unavailable": 1, "completed_observed": 1}
    by_graph = {g["graph_id"]: g for g in first["graphs"]}
    assert by_graph[GRAPH_A.graph_id]["outcome"] == "failed"
    assert by_graph[GRAPH_A.graph_id]["error_class"] == "RuntimeError"
    assert by_graph[GRAPH_A.graph_id]["retry_seconds"] == 60
    assert by_graph[GRAPH_A.graph_id]["next_due_at"] == (
        T0 + timedelta(seconds=60)).isoformat()
    assert by_graph[GRAPH_B.graph_id]["retry_seconds"] == 60
    assert by_graph[graph_c.graph_id]["next_due_at"] == (
        T0 + timedelta(days=1)).isoformat()
    assert _row(cp, GRAPH_A.graph_id)["attempts"] == 1
    assert _row(cp, GRAPH_A.graph_id)["last_completed_at"] is None
    assert _row(cp, graph_c.graph_id)["attempts"] == 0

    # Retry 60 s later: only the failed graph is due, attempt 2 -> 120 s backoff.
    retry = cs.run_due_sweep(
        cp=cp, roster=roster, observe=observe, now=T0 + timedelta(seconds=60),
        window_seconds=86400, worker_id="w2", mode="observation")
    assert retry["outcomes"] == {"failed": 1, "unavailable": 1}
    entry = next(g for g in retry["graphs"] if g["graph_id"] == GRAPH_A.graph_id)
    assert entry["attempt"] == 2
    assert entry["retry_seconds"] == 120


def test_observation_never_runs_worker_and_records_unapplied_outcome():
    cp = _cp()
    worker_called = []

    def bomb_worker(graph, now, control):
        worker_called.append(graph)
        raise AssertionError("observation must never run the writing worker")

    summary = cs.run_due_sweep(
        cp=cp, roster=[GRAPH_A], observe=lambda g, n, c: cs.Observation("completed_empty"),
        run_worker=bomb_worker, now=T0, window_seconds=86400, worker_id="w1",
        mode=cs.consolidation_mode({}), env={})
    assert summary["mode"] == "observation"
    assert summary["applied"] is False
    assert worker_called == []
    row = _row(cp)
    assert row["last_outcome"] == "completed_empty"
    assert row["last_applied"] is False
    # Unknown mode values fail safe into observation.
    assert cs.consolidation_mode({cs.MODE_ENV: "APPLIED-ish"}) == "observation"
    assert cs.consolidation_mode({cs.MODE_ENV: "applied"}) == "applied"


def test_identity_change_and_production_observer_read_only(monkeypatch):
    from tortoise import hosted_api as hosted
    from tortoise import memory_consolidation as mc

    cp = _cp()

    # Identity change: the org's default graph moved after the roster was read.
    monkeypatch.setattr(hosted, "_registry_existing_graphs",
                        lambda: {GRAPH_A.graph_namespace})
    monkeypatch.setattr(sc, "_default_graph_row_with_status",
                        lambda _cp, _org: ({"id": "g_promoted", "namespace": "org_page"}, False))
    changed = cs.observe_graph_readonly(GRAPH_A, T0, cp)
    assert changed == cs.Observation("identity_changed", "default_graph_changed")

    # Read-only probe: a fake graph exposing ONLY ro_query (any write attempt
    # raises AttributeError) and a bomb on the writing worker.
    class _Graph:
        def __init__(self, rows):
            self.rows = rows
            self.cypher = []

        def ro_query(self, cypher, params=None):
            self.cypher.append(cypher)
            return _Result(self.rows(cypher))

    class _Result:
        def __init__(self, rows):
            self.result_set = rows

    class _Proj:
        def __init__(self, graph):
            self.g = graph

    class _Sdk:
        def __init__(self, graph):
            self._proj = _Proj(graph)
            self.closed = False

        def _get_proj(self):
            return self._proj

        def close(self):
            self.closed = True

    observed_opens = []

    def _run_observer(rows, *, listed):
        graph = _Graph(rows)
        sdk = _Sdk(graph)
        monkeypatch.setattr(hosted, "_registry_existing_graphs", lambda: listed)

        def _make_sdk(*args, **kwargs):
            observed_opens.append((args, kwargs))
            return sdk

        monkeypatch.setattr(hosted, "_make_sdk", _make_sdk)
        monkeypatch.setattr(sc, "_default_graph_row_with_status",
                            lambda _cp, _org: ({"id": GRAPH_A.graph_id,
                                                "namespace": GRAPH_A.graph_namespace}, False))
        monkeypatch.setattr(mc, "run_consolidation_cycle",
                            lambda *a, **k: (_ for _ in ()).throw(
                                AssertionError("observation must not run the worker")))
        obs = cs.observe_graph_readonly(GRAPH_A, T0, cp)
        assert sdk.closed is True
        assert graph.cypher and all("MATCH" in c for c in graph.cypher)
        # Opens the EXACT listed namespace (never the default-resolution
        # heuristic that can redirect a legacy team_{org} default).
        assert observed_opens[-1] == ((), {"graph_name": GRAPH_A.graph_namespace})
        return obs

    # Empty graph + zero spend -> completed_empty.
    obs = _run_observer(lambda c: [], listed={GRAPH_A.graph_namespace})
    assert obs == cs.Observation("completed_empty")

    # Budget at cap -> capped (read from the graph, no writes).
    def capped_rows(cypher):
        if "ConsolidationBudgetState" in cypher:
            return [[T0.strftime("%Y-%m"), 9.0]]
        return []

    assert _run_observer(capped_rows, listed={GRAPH_A.graph_namespace}) == (
        cs.Observation("capped"))

    # Non-empty graph (a spine Object + a claim) -> completed_observed.
    def observed_rows(cypher):
        if "MATCH (o:Object)" in cypher:
            return [["o1", {"name": "Goal", "altitude": "spine",
                            "objectKind": "goal"}]]
        if "count(DISTINCT p)" in cypher:
            return [[1, 1]]
        return []

    assert _run_observer(observed_rows, listed={GRAPH_A.graph_namespace}) == (
        cs.Observation("completed_observed"))

    # Graph not listed -> unavailable, and the SDK is never opened.
    monkeypatch.setattr(hosted, "_make_sdk",
                        lambda *_a, **_k: (_ for _ in ()).throw(
                            AssertionError("unlisted graph must not be opened")))
    monkeypatch.setattr(hosted, "_registry_existing_graphs", lambda: set())
    assert cs.observe_graph_readonly(GRAPH_A, T0, cp) == cs.Observation(
        "unavailable", "graph_not_listed")

    # Read-plane unavailable is ``unavailable`` (bounded retry), never
    # misclassified as identity_changed (which would wait a full window).
    monkeypatch.setattr(hosted, "_registry_existing_graphs",
                        lambda: {GRAPH_A.graph_namespace})
    monkeypatch.setattr(sc, "_default_graph_row_with_status",
                        lambda _cp, _org: (None, True))
    assert cs.observe_graph_readonly(GRAPH_A, T0, cp) == cs.Observation(
        "unavailable", "identity_read_failed")


def test_sweep_loop_checks_immediately_then_polls():
    events = []

    async def run_pass():
        events.append("pass")

    async def fake_sleep(seconds):
        events.append(("sleep", seconds))

    asyncio.run(cs.sweep_loop(
        86400, run_pass=run_pass, poll_seconds=30, sleep=fake_sleep,
        max_iterations=2))
    assert events == ["pass", ("sleep", 30), "pass", ("sleep", 30)]


def test_poll_interval_clamped_to_window_and_env(monkeypatch):
    assert cs.poll_interval_s(86400, env={}) == 300.0
    assert cs.poll_interval_s(86400, env={cs.POLL_ENV: "45"}) == 45.0
    assert cs.poll_interval_s(120, env={}) == 120.0
    assert cs.poll_interval_s(86400, env={cs.POLL_ENV: "nonsense"}) == 300.0


def test_hosted_loop_delegates_to_durable_scheduler_when_supabase_enabled(monkeypatch):
    from tortoise import hosted_api as hosted

    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    calls = []

    async def fake_sweep_loop(window_seconds, *, run_pass, **_kw):
        calls.append((window_seconds, run_pass))

    monkeypatch.setattr(cs, "sweep_loop", fake_sweep_loop)
    asyncio.run(hosted._memory_consolidation_sweep_loop(12345))
    assert len(calls) == 1
    assert calls[0][0] == 12345
    assert callable(calls[0][1])


def test_claim_same_token_renews_lease_without_consuming_attempt():
    cp = _cp()
    claim = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w1",
        claim_token="tok-r", ttl_seconds=300, window_seconds=86400, now=T0)
    assert claim["claimed"] is True and claim["attempt"] == 1
    renewed = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w1",
        claim_token="tok-r", ttl_seconds=300, window_seconds=86400,
        now=T0 + timedelta(seconds=200))
    assert renewed["claimed"] is True
    assert renewed["renewed"] is True
    assert renewed["lease_expires_at"] == (
        T0 + timedelta(seconds=500)).isoformat()
    assert renewed["attempt"] == 1
    # Still fenced against other workers, and takeover after expiry is attempt 2.
    held = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w2",
        claim_token="tok-other", ttl_seconds=300, window_seconds=86400,
        now=T0 + timedelta(seconds=450))
    assert held["reason"] == "lease_held"
    takeover = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w2",
        claim_token="tok-other", ttl_seconds=300, window_seconds=86400,
        now=T0 + timedelta(seconds=501))
    assert takeover["claimed"] is True and takeover["attempt"] == 2


def test_sweep_reads_wall_clock_per_graph_when_no_fixed_now(monkeypatch):
    cp = _cp()
    ticks = iter([
        T0,                                  # sweep start
        T0 + timedelta(seconds=5),           # graph A claim/observe/complete
        T0 + timedelta(seconds=10),          # graph B claim/observe/complete
        T0 + timedelta(seconds=11),          # end-of-pass coverage report
        T0 + timedelta(seconds=12),
        T0 + timedelta(seconds=13),
        T0 + timedelta(seconds=14),
    ])

    def fake_ref_now(n):
        if n is None:
            try:
                return next(ticks)
            except StopIteration:
                return T0 + timedelta(days=1)
        return n if n.tzinfo else n.replace(tzinfo=UTC)

    monkeypatch.setattr(cs, "_ref_now", fake_ref_now)
    seen = []
    summary = cs.run_due_sweep(
        cp=cp, roster=[GRAPH_A, GRAPH_B], observe=lambda g, n, c: (
            seen.append((g.graph_id, n)), cs.Observation("completed_empty"))[1],
        now=None, window_seconds=86400, worker_id="w1", mode="observation", env={})
    assert [t for _, t in seen] == [
        T0 + timedelta(seconds=5), T0 + timedelta(seconds=10)]
    assert summary["outcomes"] == {"completed_empty": 2}
