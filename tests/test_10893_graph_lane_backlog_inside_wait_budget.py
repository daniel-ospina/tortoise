"""#10893: the ``graph`` lane's backlog is sized to the CALLER's budget.

Search on the production graph exceeded its own wait budget (10 s) under a
40-way ``limit=100`` burst: two arms measured p95 10.18 s (2 `504` + 6 `429`)
and p95 10.71 s (8 `504`), and the whole breach was ``pre_handler``
(8.6-10.2 s of a 10.3 s call) while retrieval stayed <= 0.92 s. The contended
resource was measured, not inferred: during the burst a request with an INVALID
bearer token — the auth stack, refused at 401 before it can reach the graph lane
— answered in 0.148 s p50 (0.152 s at rest), ``/health`` answered in 0.092 s
flat, and only graph-backed reads stalled (a ``/v1/points?limit=1`` probe took
6.27 s). So the queue is this lane.

⛔ WHAT THIS FILE PINS, AND WHY THE BACKLOG AND NOT THE BOUND. The lane's wait
bound (``graph_offload_timeout_s``, ~30 s) must stay ABOVE the projection
cold-start allowance so a cold first open is never false-degraded
(``test_graph_bound_sits_above_the_projection_cold_start_allowance``). But that
bound is ~3x the TRANSPORT budget the CALLER actually waits under, so on this
lane a queued submission can never produce the lane's own legible refusal: the
transport 504 fires first, saying "the work may still complete" about work that
never started. The backlog is therefore the only guard that can fire first, and
its depth — not its existence — is the bug: 128 deep, at the measured drain
rate, admitted a queue four times the caller's budget.

Sizing it is not "raising the budget" and not a retrieval change: nothing about
the 10 s user budget, the lane's cold-open allowance, the worker width or the
fusion path moves. What changes is that the queue stops growing past the point
where a queued request could still answer in time.

⛔ SCOPE OF THE PINS BELOW — read before trusting them. Test 1 is the ONLY
regression pin: it is the one that goes red if the constant is reverted. Tests
2-4 are guards for different failure modes (over-blocking, wiring, fail-fast
behaviour), and they take the constant as their own input, so they stay green
on a plain revert. Do not read four green tests as four independent proofs.
"""
import threading
import time
import uuid

import pytest

from tortoise import hosted_api as ha
from tortoise import mcp_auth, monitoring

#: MEASURED (#10893, 2026-12-03, deployed build ``e298af6a1c``, 68,183-point
#: graph), and DERATED on purpose. The bursts IMPLIED ~5.2-5.7 submissions/s at
#: this lane's ceiling (a 30-way ``limit=100`` arm answered 30/30 in p50 5.27 s;
#: the 40-way arms imply ~5.2-5.4/s). Cross-window drift on a shared box is real
#: — an at-rest ``limit=3`` read measured 0.60-0.78 s in one window and
#: 1.28-1.57 s in another — so the budget is sized against a 40 %-derated 3/s
#: floor rather than the best implied rate. ⛔ This 3.0 is therefore NOT a
#: measurement of its own; it is a stated derating, and it must move with a
#: re-measurement of the bursts, not with a fresh guess.
_GRAPH_DRAIN_FLOOR_PER_S = 3.0

#: At the 3/s floor the lane is the bottleneck, so an admitted submission's own
#: SERVICE time is the saturation service time — ``workers / drain`` — and NOT
#: the 0.8 s a hot read costs at rest. Charging the rest figure here understates
#: every wait by 1.8 s, which is enough to certify a depth (24) that in fact
#: lands at 10.67 s. Two regimes, two numbers; this one is the saturated one.
_GRAPH_SATURATION_SERVICE_S = (
    monitoring.CONTROL_PLANE_GRAPH_WORKERS / _GRAPH_DRAIN_FLOOR_PER_S
)

#: How far inside the caller's budget the worst admitted submission must land.
#: A budget spent to its last millisecond is the #10893 failure mode (p95 10.18 s
#: against a 10.0 s budget), so the pin requires real headroom rather than
#: merely "not over".
_MIN_HEADROOM_S = 1.0


def _worst_caller_wait_s(backlog: int) -> float:
    """Worst-case caller wait a backlog of ``backlog`` admits, in seconds.

    The last admitted submission waits ``backlog / drain`` for its queue turn,
    then is SERVED for ``workers / drain``. Deliberately arithmetic over measured
    constants rather than a second production number: there is no runtime knob
    for a drain rate, and inventing one would be a bound nobody measures.
    """
    return backlog / _GRAPH_DRAIN_FLOOR_PER_S + _GRAPH_SATURATION_SERVICE_S


def test_graph_backlog_keeps_a_queued_submission_inside_the_callers_budget():
    """⛔ THE regression pin: the graph lane's backlog must not admit a queue
    that outlives the CALLER's budget, and must leave real headroom inside it.

    ⛔ This lane, specifically. The READ lane's 128 is NOT the same bug: its own
    bound (``CONTROL_PLANE_READ_TIMEOUT_S`` = 8 s) sits below the transport
    budget and fires first, so its queue is already bounded by a legible
    refusal. The graph lane's bound cannot do that (it must stay above the cold
    open), which is why its backlog carries the whole job.

    ⛔ ONE SUBMISSION, not one request — and that is the honest limit of this
    pin. A read request's declared occupancy is exactly one graph submission
    (#10602); a WRITE request makes 2-3 (``_data_sdk_offloaded`` ->
    ``_check_org_limit_off_loop`` -> the kind gate), so its queue cost is
    ``N x backlog/drain`` and is NOT bounded by this constant. See
    ``CONTROL_PLANE_GRAPH_BACKLOG``'s residual paragraph.
    """
    budget = mcp_auth._TRANSPORT_WAIT_BOUND_S
    worst = _worst_caller_wait_s(monitoring.CONTROL_PLANE_GRAPH_BACKLOG)
    assert worst <= budget, (
        f"the graph lane's backlog ({monitoring.CONTROL_PLANE_GRAPH_BACKLOG}) "
        f"admits a {worst:.2f}s caller wait against a {budget:.1f}s budget: a "
        f"submission deeper than that can only be delivered as a transport 504 "
        f"that mis-describes its own work (#10893)")

    # Two-sided on purpose. The first assertion is the ceiling; this one is the
    # reason the value is NOT the arithmetic maximum (22): a bound spent to the
    # last millisecond breaches on the first variance, which is what #10893
    # measured. Without it, "raise it to the max" reads as free.
    assert budget - worst >= _MIN_HEADROOM_S, (
        f"the graph lane's backlog leaves only {budget - worst:.2f}s of headroom "
        f"inside the caller's {budget:.1f}s budget; a depth is admissible only "
        f"with >= {_MIN_HEADROOM_S:.1f}s spare, because the drain floor is a "
        f"derating and not a guarantee")

    # The falsifier: the pre-#10893 value, which this test exists to keep out.
    assert _worst_caller_wait_s(128) > budget, (
        "128 deep no longer breaches the caller's budget — the drain-floor "
        "constant above is stale and must be re-measured before this pin is "
        "trusted")


def test_graph_backlog_admits_a_burst_of_one_submission_per_worker():
    """Over-block guard: sizing the queue must not refuse ordinary parallelism.

    A burst of one submission per worker is the shape a healthy fan-in takes, and
    refusing it would convert working concurrency into 503s. ⛔ Does NOT detect a
    revert of the fix — test 1 does (see the module docstring).
    """
    assert monitoring.CONTROL_PLANE_GRAPH_BACKLOG >= monitoring.CONTROL_PLANE_GRAPH_WORKERS, (
        f"backlog {monitoring.CONTROL_PLANE_GRAPH_BACKLOG} is below the lane's "
        f"{monitoring.CONTROL_PLANE_GRAPH_WORKERS} workers: a one-per-worker "
        f"burst would be refused at admission")


def test_the_graph_pool_is_built_with_the_bounded_backlog(monkeypatch):
    """WIRING guard: the constant must be what the pool is actually built with.

    A test on the constant alone stays green if ``control_plane_worker`` builds
    the graph pool from a literal — the #3498 mutation-verified gap applied to
    this lane. Records the ``daemon_worker`` kwargs instead of building the
    process-wide pool: building it here would make every later width/backlog
    assertion in this process read a CACHED pool (the hazard
    ``tests/test_selfhost_health_probe_executor.py`` documents), and would leave
    8 daemon threads behind. ⛔ Does NOT detect a revert of the fix.
    """
    seen: dict = {}

    def _recorder(name, *, workers=1, max_backlog=None):
        seen.update(name=name, workers=workers, max_backlog=max_backlog)
        return object()

    monkeypatch.setattr(monitoring, "daemon_worker", _recorder)
    monitoring.control_plane_worker("graph")

    assert seen["name"] == monitoring.CONTROL_PLANE_GRAPH_WORKER_NAME
    assert seen["workers"] == monitoring.CONTROL_PLANE_GRAPH_WORKERS, (
        f"the graph pool is built with {seen['workers']} workers, not "
        f"{monitoring.CONTROL_PLANE_GRAPH_WORKERS}")
    assert seen["max_backlog"] == monitoring.CONTROL_PLANE_GRAPH_BACKLOG, (
        f"the graph pool is built with backlog {seen['max_backlog']}, not the "
        f"sized {monitoring.CONTROL_PLANE_GRAPH_BACKLOG} (#10893)")


def test_a_full_graph_backlog_refuses_immediately_instead_of_queueing():
    """Behavioural: a saturated lane fails FAST.

    The discriminator is ``_WorkerBacklogFull`` — a QUEUED submission would
    instead raise a plain ``TimeoutError`` when the 2 s ``result()`` budget
    expires, which ``pytest.raises`` rejects. (The elapsed assertion below is a
    loose sanity bound, not the discriminator: ``submit`` settles a refused
    future synchronously, so refusal latency is microseconds.) ⛔ Does NOT detect
    a revert of the fix.
    """
    workers = monitoring.CONTROL_PLANE_GRAPH_WORKERS
    backlog = monitoring.CONTROL_PLANE_GRAPH_BACKLOG
    name = f"test-10893-backlog-{uuid.uuid4().hex[:8]}"
    release = threading.Event()
    in_callable = threading.Semaphore(0)

    def gated():
        in_callable.release()
        release.wait(20.0)

    pool = monitoring.daemon_worker(name, workers=workers, max_backlog=backlog)
    try:
        pool_submissions = [pool.submit(gated) for _ in range(workers)]
        for _ in range(workers):
            assert in_callable.acquire(timeout=5.0), "a worker never started"
        for _ in range(backlog):
            pool_submissions.append(pool.submit(gated))

        t0 = time.monotonic()
        overflow = pool.submit(gated)
        with pytest.raises(monitoring._WorkerBacklogFull):
            overflow.result(timeout=2.0)
        refused_after = time.monotonic() - t0
    finally:
        release.set()
        # Drain before teardown: ``reset_daemon_worker`` ABANDONS threads (it is
        # the wedge-recovery hatch, not a joiner), so without this each run of
        # the test walks away from 8 daemon threads and a still-draining queue.
        monitoring.daemon_worker(name).drain(timeout=20.0)
        monitoring.reset_daemon_worker(name)

    assert refused_after < 0.3, (
        f"the overflow submission took {refused_after:.2f}s to be refused — a "
        f"saturated lane must fail fast, not queue the caller out of its budget")


def test_the_capacity_refusal_advertises_a_retry_delay():
    """The 503 this sizing makes the lane's PRIMARY saturation refusal must tell
    the caller WHEN to come back.

    ⛔ This is the compensating half of the change, not a nicety. The transport
    504 this refusal substitutes for carries ``Retry-After`` (rendered beside the
    bound, "as one unit", in ``mcp_auth``); the graph 503 did not. That was
    latent while the body fired rarely — the pool needed 128 queued submissions —
    and it stops being latent the moment the backlog is sized to the caller's
    budget, because then this body IS what a saturated lane returns. A retryable
    5xx with no advertised delay, handed to clients documented to retry any 5xx,
    is the excess re-entering a lane that is by construction already at its
    ceiling. ⛔ Does NOT detect a revert of the backlog fix.
    """
    refusal = ha._graph_unavailable()
    assert refusal.status_code == 503
    assert refusal.detail["error_code"] == "graph_unavailable"
    assert refusal.headers["Retry-After"] == str(
        mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S), (
        f"the graph capacity refusal advertises {refusal.headers.get('Retry-After')!r}, "
        f"not the transport bound's {mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S} — the "
        f"refusal it substitutes for carries that delay, and a saturated lane's "
        f"excess must not re-enter immediately (#10893)")
