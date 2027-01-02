"""#17643 (#16956): durable due-state scheduler and observation sweep.

Covers the restart reproduction (startup check, not sleep-first), concurrent
workers vs the expiring claim, coalesced windows, fair retry after failure,
identity changes on graph promotion, observation's read-only guarantee (no
writes, no model calls, no messages) and the hosted loop wiring.
"""
from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta

from tests.fake_control_plane import FakeControlPlane
from tortoise import consolidation_scheduler as cs
from tortoise import supabase_control as sc

ORG = "org-17643"
ORG_B = "org-17643-b"
T0 = datetime(2026, 12, 29, tzinfo=UTC)
GRAPH_A = cs.EligibleGraph(ORG, "g_17643_a", "org_17643_a")
GRAPH_B = cs.EligibleGraph(ORG_B, "g_17643_b", "org_17643_b")


def _cp() -> FakeControlPlane:
    cp = FakeControlPlane()
    cp.seed("organizations", [
        {"id": ORG, "name": ORG, "graph_name": "org_17643_a", "deleted_at": None},
        {"id": ORG_B, "name": ORG_B, "graph_name": "org_17643_b", "deleted_at": None},
    ])
    cp.seed("graphs", [
        {"id": "g_17643_a", "org_id": ORG, "name": "default", "kind": "default",
         "namespace": "org_17643_a", "status": "active", "deleted_at": None},
        {"id": "g_17643_b", "org_id": ORG_B, "name": "second", "kind": "default",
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


def test_synchronized_cursor_reads_one_wins_other_cursor_moved_empty(monkeypatch):
    """Review: concurrent sweeps that read the SAME cursor are deterministically
    decided by the cursor CAS — one claims/observes, the loser gets
    cursor_moved with EMPTY graphs (it never reaches a claim). Lease
    contention is a separate, separately pinned path below."""
    cp = _cp()
    roster = [GRAPH_A]
    observed = []
    barrier = threading.Barrier(2, timeout=5)
    orig_read = sc.memory_consolidation_sweep_cursor_read

    def synchronized_read(control):
        read = orig_read(control)
        barrier.wait()
        return read

    monkeypatch.setattr(sc, "memory_consolidation_sweep_cursor_read",
                        synchronized_read)

    def observe(graph, now, control):
        observed.append(graph.graph_id)
        return cs.Observation("completed_observed")

    results = {}

    def worker(name):
        results[name] = cs.run_due_sweep(
            cp=cp, roster=roster, observe=observe, now=T0,
            window_seconds=86400, worker_id=name, mode="observation")

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert all(not t.is_alive() for t in threads)
    assert observed == [GRAPH_A.graph_id]  # exactly one claim/observation
    winners = [r for r in results.values() if r["claimed_count"] == 1]
    losers = [r for r in results.values() if r["claimed_count"] == 0]
    assert len(winners) == 1 and len(losers) == 1
    assert winners[0]["graphs"][0]["claimed"] is True
    # The cursor CAS loser stops before claim: empty graphs + cursor_moved.
    loser = losers[0]
    assert loser["graphs"] == []
    assert loser["cursor"]["conflict"]["reason"] == "cursor_moved"
    assert _row(cp)["last_outcome"] == "completed_observed"


def test_actual_lease_contention_is_separately_refused():
    """Lease contention (one worker holds the live lease) is refused as
    lease_held by the claim path, independent of the cursor race."""
    cp = _cp()
    held = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="other",
        claim_token="other-tok", ttl_seconds=300, window_seconds=86400, now=T0)
    assert held["claimed"] is True
    observed = []
    summary = cs.run_due_sweep(
        cp=cp, roster=[GRAPH_A],
        observe=lambda g, n, c: (observed.append(g), cs.Observation("completed_observed"))[1],
        now=T0, window_seconds=86400, worker_id="w1", mode="observation")
    assert observed == []
    assert summary["claimed_count"] == 0
    assert summary["graphs"][0]["claimed"] is False
    assert summary["graphs"][0]["reason"] == "lease_held"
    row = _row(cp)
    assert row["claim_token"] == "other-tok"
    assert row["attempts"] == 1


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
                        "kind": "default", "namespace": "org_17643_c",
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


def test_observation_never_runs_worker_and_records_unapplied_outcome(monkeypatch):
    cp = _cp()
    from tortoise import memory_consolidation as mc
    monkeypatch.setattr(
        mc, "run_consolidation_cycle",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("observation must never run the writing worker")))
    summary = cs.run_due_sweep(
        cp=cp, roster=[GRAPH_A], observe=lambda g, n, c: cs.Observation("completed_empty"),
        now=T0, window_seconds=86400, worker_id="w1",
        mode=cs.consolidation_mode({}), env={})
    assert summary["mode"] == "observation"
    assert summary["applied"] is False
    row = _row(cp)
    assert row["last_outcome"] == "completed_empty"
    assert row["last_applied"] is False
    # The OLD env switch can never select a non-observation mode.
    assert cs.consolidation_mode({cs.MODE_ENV: "APPLIED-ish"}) == "observation"
    assert cs.consolidation_mode({cs.MODE_ENV: "applied"}) == "observation"


def test_identity_change_and_production_observer_read_only(monkeypatch):
    from tortoise import memory_consolidation as mc

    cp = _cp()

    # Identity change: the org's default graph moved after the roster was read.
    monkeypatch.setattr(cs, "_list_graph_names_write_free",
                        lambda: {GRAPH_A.graph_namespace})
    monkeypatch.setattr(sc, "_default_graph_row_with_status",
                        lambda _cp, _org, **_kw: ({"id": "g_promoted", "namespace": "org_page"}, False))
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

    class _WriteFreeProj:
        def __init__(self, graph):
            self.g = graph
            self.closed = False

        def close(self):
            self.closed = True

    observed_opens = []

    def _run_observer(rows, *, listed):
        graph = _Graph(rows)
        proj = _WriteFreeProj(graph)
        monkeypatch.setattr(cs, "_list_graph_names_write_free", lambda: listed)

        def _open_proj(graph_namespace):
            observed_opens.append(graph_namespace)
            return proj

        monkeypatch.setattr(cs, "_open_write_free_projection", _open_proj)
        monkeypatch.setattr(sc, "_default_graph_row_with_status",
                            lambda _cp, _org, **_kw: ({"id": GRAPH_A.graph_id,
                                                "namespace": GRAPH_A.graph_namespace}, False))
        monkeypatch.setattr(mc, "run_consolidation_cycle",
                            lambda *a, **k: (_ for _ in ()).throw(
                                AssertionError("observation must not run the worker")))
        obs = cs.observe_graph_readonly(GRAPH_A, T0, cp)
        assert proj.closed is True
        assert graph.cypher and all("MATCH" in c for c in graph.cypher)
        # Opens the EXACT listed namespace on the write-free projection.
        assert observed_opens[-1] == GRAPH_A.graph_namespace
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

    # Graph not listed -> unavailable, and the projection is never opened.
    monkeypatch.setattr(cs, "_open_write_free_projection",
                        lambda *_a, **_k: (_ for _ in ()).throw(
                            AssertionError("unlisted graph must not be opened")))
    monkeypatch.setattr(cs, "_list_graph_names_write_free", lambda: set())
    assert cs.observe_graph_readonly(GRAPH_A, T0, cp) == cs.Observation(
        "unavailable", "graph_not_listed")

    # Read-plane unavailable is ``unavailable`` (bounded retry), never
    # misclassified as identity_changed (which would wait a full window).
    monkeypatch.setattr(cs, "_list_graph_names_write_free",
                        lambda: {GRAPH_A.graph_namespace})
    monkeypatch.setattr(sc, "_default_graph_row_with_status",
                        lambda _cp, _org, **_kw: (None, True))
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

    async def fake_sweep_loop(window_seconds, *, run_pass, poll_seconds=None,
                              **_kw):
        calls.append((window_seconds, run_pass, poll_seconds))

    monkeypatch.setattr(cs, "sweep_loop", fake_sweep_loop)
    asyncio.run(hosted._memory_consolidation_sweep_loop(12345))
    assert len(calls) == 1
    assert calls[0][0] == 12345
    assert callable(calls[0][1])
    assert calls[0][2] == cs.poll_interval_s(12345), (
        "hosted scheduler must pass its real poll interval so the daemon "
        "lease TTL is not the 24h window")


def test_same_token_renewal_is_renew_only_never_acquisition():
    cp = _cp()
    claim = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w1",
        claim_token="tok-r", ttl_seconds=300, window_seconds=86400, now=T0)
    assert claim["claimed"] is True and claim["attempt"] == 1
    # Acquisition never renews: a live lease (even same token) is lease_held.
    normal = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w1",
        claim_token="tok-r", ttl_seconds=300, window_seconds=86400,
        now=T0 + timedelta(seconds=200))
    assert normal["claimed"] is False and normal["reason"] == "lease_held"
    # Renewal-only extends the SAME live token + owner + identity.
    renewed = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w1",
        claim_token="tok-r", ttl_seconds=300, window_seconds=86400,
        now=T0 + timedelta(seconds=200), renew_only=True)
    assert renewed["claimed"] is True
    assert renewed["renewed"] is True
    assert renewed["lease_expires_at"] == (
        T0 + timedelta(seconds=500)).isoformat()
    assert renewed["attempt"] == 1
    # Wrong owner/token renewal is stale_claim; another worker still held.
    wrong_owner = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w2",
        claim_token="tok-r", ttl_seconds=300, window_seconds=86400,
        now=T0 + timedelta(seconds=210), renew_only=True)
    assert wrong_owner["claimed"] is False
    assert wrong_owner["reason"] == "stale_claim"
    # After expiry renewal is refused (no reacquisition), takeover is attempt 2.
    expired_renewal = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w1",
        claim_token="tok-r", ttl_seconds=300, window_seconds=86400,
        now=T0 + timedelta(seconds=501), renew_only=True)
    assert expired_renewal["claimed"] is False
    assert expired_renewal["reason"] == "lease_expired"
    takeover = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w2",
        claim_token="tok-other", ttl_seconds=300, window_seconds=86400,
        now=T0 + timedelta(seconds=501))
    assert takeover["claimed"] is True and takeover["attempt"] == 2
    # Completion by expired token / completed claim is refused.
    expired_complete = sc.memory_consolidation_window_complete(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, claim_token="tok-other",
        outcome="completed_empty", now=T0 + timedelta(seconds=802))
    assert expired_complete["completed"] is False
    assert expired_complete["reason"] == "lease_expired"
    live_complete = sc.memory_consolidation_window_complete(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, claim_token="tok-other",
        outcome="completed_empty", now=T0 + timedelta(seconds=700))
    assert live_complete["completed"] is True
    after_complete_renewal = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w2",
        claim_token="tok-other", ttl_seconds=300, window_seconds=86400,
        now=T0 + timedelta(seconds=710), renew_only=True)
    assert after_complete_renewal["claimed"] is False
    assert after_complete_renewal["reason"] == "stale_claim"
    after_complete = sc.memory_consolidation_window_complete(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, claim_token="tok-other",
        outcome="completed_observed", now=T0 + timedelta(seconds=720))
    assert after_complete["completed"] is False
    assert after_complete["reason"] == "stale_claim"


def test_delayed_heartbeat_cannot_reacquire_after_expiry_and_failed_retry():
    """Exact review reproduction: A claim t0 ttl300, B replaces at 300 and
    fails at 301 retry120 (due 421), A heartbeat at 500 must NOT reacquire
    tokA, and stale completion at 501 must be refused."""
    cp = _cp()
    a = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="worker-A",
        claim_token="tokA", ttl_seconds=300, window_seconds=86400, now=T0)
    assert a["claimed"] is True
    b_claim = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="worker-B",
        claim_token="tokB", ttl_seconds=300, window_seconds=86400,
        now=T0 + timedelta(seconds=300))
    assert b_claim["claimed"] is True
    b_fail = sc.memory_consolidation_window_complete(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, claim_token="tokB",
        outcome="failed", retry_seconds=120,
        now=T0 + timedelta(seconds=301))
    assert b_fail["completed"] is True
    delayed_heartbeat = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="worker-A",
        claim_token="tokA", ttl_seconds=300, window_seconds=86400,
        now=T0 + timedelta(seconds=500), renew_only=True)
    assert delayed_heartbeat["claimed"] is False
    row = _row(cp, "g_17643_a")
    assert row["claim_token"] is None
    assert row["attempts"] == 2
    stale_complete = sc.memory_consolidation_window_complete(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, claim_token="tokA",
        outcome="completed_observed", now=T0 + timedelta(seconds=501))
    assert stale_complete["completed"] is False
    assert stale_complete["reason"] == "stale_claim"
    assert _row(cp, "g_17643_a")["last_outcome"] == "failed"


def test_production_sweep_omits_client_clock_and_uses_local_per_graph_clock(monkeypatch):
    """Production (now=None) must NOT send p_now/step_now/complete_now to SQL:
    the local Python clock still advances per graph for observation timestamps
    and deadlines, while claim/complete/cursor RPCs receive no client clock."""
    import itertools
    cp = _cp()
    tick = itertools.count()
    monkeypatch.setattr(
        cs, "_ref_now",
        lambda n: T0 + timedelta(seconds=next(tick)) if n is None else n)
    claim_calls, complete_calls, cursor_calls = [], [], []
    orig_claim = sc.memory_consolidation_window_claim
    orig_complete = sc.memory_consolidation_window_complete
    orig_cursor = sc.memory_consolidation_sweep_cursor_advance

    def spy_claim(control, **kw):
        claim_calls.append(kw)
        return orig_claim(control, **kw)

    def spy_complete(control, **kw):
        complete_calls.append(kw)
        return orig_complete(control, **kw)

    def spy_cursor(control, **kw):
        cursor_calls.append(kw)
        return orig_cursor(control, **kw)

    monkeypatch.setattr(sc, "memory_consolidation_window_claim", spy_claim)
    monkeypatch.setattr(sc, "memory_consolidation_window_complete", spy_complete)
    monkeypatch.setattr(sc, "memory_consolidation_sweep_cursor_advance", spy_cursor)
    seen = []
    summary = cs.run_due_sweep(
        cp=cp, roster=[GRAPH_A, GRAPH_B], observe=lambda g, n, c: (
            seen.append((g.graph_id, n)), cs.Observation("completed_empty"))[1],
        now=None, window_seconds=86400, worker_id="w1", mode="observation", env={})
    assert summary["outcomes"] == {"completed_empty": 2}
    # Each graph's observer sees its own advancing local wall clock.
    assert len(seen) == 2 and seen[0][1] < seen[1][1]
    # Production sends NO client clock to any RPC (SQL samples clock_timestamp
    # after its locks); deterministic tests are the only p_now callers.
    assert claim_calls and all(c.get("now") is None for c in claim_calls)
    assert complete_calls and all(c.get("now") is None for c in complete_calls)
    assert cursor_calls and all(c.get("now") is None for c in cursor_calls)


def test_write_free_projection_uses_both_flags(monkeypatch):
    """Observation's opener must pass the WRITE-FREEDOM PAIR (#11112/#11113)."""
    from tortoise import projection as proj_mod

    calls = []

    class _FakeProj:
        def __init__(self, **kwargs):
            calls.append(("init", kwargs))

        @classmethod
        def from_uri(cls, uri, **kwargs):
            calls.append(("from_uri", uri, kwargs))
            return object.__new__(cls)

    monkeypatch.setattr(proj_mod, "FalkorProjection", _FakeProj)
    from tortoise import hosted_api as hosted2

    monkeypatch.setattr(hosted2, "_resolve_embedded_db_path", lambda: "/tmp/x.db")
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    cs._open_write_free_projection("org_legacy_team")
    assert calls[-1][0] == "init"
    assert calls[-1][1]["graph_name"] == "org_legacy_team"
    assert calls[-1][1]["skip_health_check"] is True
    assert calls[-1][1]["ensure_indexes"] is False

    monkeypatch.setenv("TORTOISE_DB_URI", "bolt://user:pw@host:6379")
    cs._open_write_free_projection("org_{gid}")
    kind, uri, kwargs = calls[-1]
    assert kind == "from_uri" and uri.startswith("bolt://")
    assert kwargs["graph_name"] == "org_{gid}"
    assert kwargs["skip_health_check"] is True
    assert kwargs["ensure_indexes"] is False


def test_roster_reports_incomplete_enumeration_and_read_failure(monkeypatch):
    cp = _cp()
    from tortoise import hosted_api as hosted

    listed = {GRAPH_A.graph_namespace}
    calls = []

    def fake_iter(require_complete=False):
        calls.append(require_complete)
        if require_complete:
            return None  # truncated/unavailable strict walk
        return [{"org_id": ORG, "name": ORG, "graph_name": GRAPH_A.graph_namespace}]

    monkeypatch.setattr(hosted, "_iter_registered_orgs", fake_iter)
    roster, meta = cs.load_eligible_roster(
        cp, listed_graphs=lambda: listed)
    assert calls == [True, False]
    assert meta["reason"] == "org_enumeration_incomplete"
    assert roster == [GRAPH_A]

    # A control-plane read failure is reported as such, not as "no default".
    def roster():
        return cs.load_eligible_roster(
            cp, org_iter=lambda: [{"org_id": ORG}], listed_graphs=lambda: listed)

    query_all = cp.query_all
    monkeypatch.setattr(cp, "query_all", lambda *a, **kw: (query_all(*a, **kw)[0], False))
    partial, meta = roster()
    assert partial == [GRAPH_A]
    assert meta["reason"] == "default_graph_enumeration_incomplete"

    def unavailable(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(cp, "query_all", unavailable)
    missing, meta = roster()
    assert missing == []
    assert meta["reason"] == "default_graph_read_failed"
    assert meta["error_class"] == "RuntimeError"


def test_lease_heartbeat_renews_bounded_and_stops_on_refusal(monkeypatch):
    cp = _cp()
    claims = []

    def fake_claim(_cp, **kwargs):
        claims.append(kwargs)
        return {"claimed": True, "renewed": True}

    monkeypatch.setattr(sc, "memory_consolidation_window_claim", fake_claim)
    _stop, beat = cs._lease_heartbeat(
        cp, GRAPH_A, "tok-hb", worker_id="w1", window_seconds=86400,
        ttl_seconds=300, renew_interval_s=0.01, max_renewals=2)
    beat()
    assert len(claims) == 2
    assert all(c["claim_token"] == "tok-hb" for c in claims)
    assert all(c["renew_only"] is True for c in claims)
    assert all("now" not in c for c in claims)  # SQL samples after its lock

    # A refused renewal stops the heartbeat immediately (no further calls).
    calls2 = []

    def refusing_claim(_cp, **kwargs):
        calls2.append(kwargs)
        return {"claimed": False, "reason": "lease_held"}

    monkeypatch.setattr(sc, "memory_consolidation_window_claim", refusing_claim)
    _, beat2 = cs._lease_heartbeat(
        cp, GRAPH_A, "tok-hb2", worker_id="w1", window_seconds=86400,
        ttl_seconds=300, renew_interval_s=0.01, max_renewals=5)
    beat2()
    assert len(calls2) == 1

    # A set stop event exits before renewing.
    stop3, beat3 = cs._lease_heartbeat(
        cp, GRAPH_A, "tok-hb3", worker_id="w1", window_seconds=86400,
        ttl_seconds=300, renew_interval_s=0.01, max_renewals=5)
    stop3.set()
    before = len(calls2)
    beat3()
    assert len(calls2) == before

def test_heartbeat_through_fake_rpc_valid_renewal_then_replacement_no_revival(
        monkeypatch):
    """Exercise the real heartbeat against the FakeControlPlane RPC: a live
    lease renews with renew_only=True (attempt unchanged); after another worker
    replaces the expired claim, the old token's heartbeat renewal is refused
    and never revives the old claim."""
    cp = _cp()
    first = sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w-old",
        claim_token="tok-old", ttl_seconds=300, window_seconds=86400,
        now=None)
    assert first["claimed"] is True
    calls = []
    orig = sc.memory_consolidation_window_claim

    def spy(control, **kw):
        result = orig(control, **kw)
        calls.append((kw, result))
        return result

    monkeypatch.setattr(sc, "memory_consolidation_window_claim", spy)
    _stop, beat = cs._lease_heartbeat(
        cp, GRAPH_A, "tok-old", worker_id="w-old", window_seconds=86400,
        ttl_seconds=300, renew_interval_s=0.01, max_renewals=1)
    beat()
    assert len(calls) == 1
    kw, renewed = calls[0]
    assert kw["renew_only"] is True
    assert renewed["claimed"] is True and renewed["renewed"] is True
    row = _row(cp)
    assert row["claim_token"] == "tok-old" and row["attempts"] == 1
    # Another worker replaces only after expiry: expire the row deterministically
    # in the store, then take over with a new token (acquisition path).
    row["lease_expires_at"] = "2000-01-01T00:00:00+00:00"
    replacement = orig(
        cp, org_id=ORG, graph_id=GRAPH_A.graph_id,
        graph_namespace=GRAPH_A.graph_namespace, worker_id="w-new",
        claim_token="tok-new", ttl_seconds=300, window_seconds=86400,
        now=None)
    assert replacement["claimed"] is True and replacement["attempt"] == 2
    assert _row(cp)["claim_token"] == "tok-new"
    # The old token's next heartbeat renewal is stale_claim; no revival.
    _, beat_old = cs._lease_heartbeat(
        cp, GRAPH_A, "tok-old", worker_id="w-old", window_seconds=86400,
        ttl_seconds=300, renew_interval_s=0.01, max_renewals=1)
    before = len(calls)
    beat_old()
    assert len(calls) == before + 1
    kw2, refused = calls[-1]
    assert kw2["renew_only"] is True
    assert refused["claimed"] is False and refused["renewed"] is False
    assert refused["reason"] == "stale_claim"
    row = _row(cp)
    assert row["claim_token"] == "tok-new" and row["attempts"] == 2
