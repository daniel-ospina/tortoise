"""#10893: the ``graph`` lane's backlog is sized to the CALLER's budget.

Search on the production graph exceeded its own wait budget (10 s) under a
40-way ``limit=100`` burst: p95 10.18 s, 2-8 transport 504s, and the whole
breach was ``pre_handler`` (8.6-10.2 s of a 10.3 s call) while retrieval stayed
<= 0.92 s. The contended resource was measured, not inferred: during the burst a
request with an INVALID bearer token — the auth stack, refused at 401 before it
can reach the graph lane — answered in 0.148 s p50 (0.152 s at rest), ``/health``
answered in 0.092 s flat, and only graph-backed reads stalled (a
``/v1/points?limit=1`` probe took 6.27 s). So the queue is this lane.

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
"""
import threading
import time

import pytest

from tortoise import mcp_auth, monitoring

#: MEASURED (#10893, 2026-12-03, deployed build ``e298af6a1c``, 68,183-point
#: graph): at its production ceiling this lane drains 3-5 submissions/s — a
#: 30-way ``limit=100`` burst answered 30/30 in p50 5.27 s (max 8.53 s) and a
#: 40-way burst p50 7.71 s / p95 10.71 s with 8 transport 504s. A budget is
#: sized against the FLOOR, not the mean, so 3.0 is the number used below.
_GRAPH_DRAIN_FLOOR_PER_S = 3.0

#: What the callable itself may spend inside the caller's budget once its queue
#: turn comes: a hot graph read answers in <= 0.8 s at rest (measured n=20:
#: p50 0.65 s, max 0.85 s), so 2 s is margin rather than a limit. The COLD-open
#: allowance is deliberately not charged here — a queued submission has not
#: started, and ``graph_offload_timeout_s`` still covers the open when it runs.
_GRAPH_CALLABLE_MARGIN_S = 2.0


def _worst_queue_wait_s(backlog: int) -> float:
    """Worst-case caller wait a backlog of ``backlog`` admits, in seconds.

    Queue wait for the LAST admitted submission is ``depth / drain rate``; add
    the callable's own margin. Deliberately arithmetic over measured constants
    rather than a second production number: there is no runtime knob for a
    drain rate, and inventing one would be a bound nobody measures.
    """
    return backlog / _GRAPH_DRAIN_FLOOR_PER_S + _GRAPH_CALLABLE_MARGIN_S


def test_graph_backlog_keeps_a_queued_submission_inside_the_callers_budget():
    """The discriminating assertion: the graph lane's backlog must not admit a
    queue that outlives the CALLER's budget.

    ⛔ This lane, specifically. The READ lane's 128 is NOT the same bug: its own
    bound (``CONTROL_PLANE_READ_TIMEOUT_S`` = 8 s) sits below the transport
    budget and fires first, so its queue is already bounded by a legible
    refusal. The graph lane's bound cannot do that (it must stay above the cold
    open), which is why its backlog carries the whole job.
    """
    budget = mcp_auth._TRANSPORT_WAIT_BOUND_S
    worst = _worst_queue_wait_s(monitoring.CONTROL_PLANE_GRAPH_BACKLOG)
    assert worst <= budget, (
        f"the graph lane's backlog ({monitoring.CONTROL_PLANE_GRAPH_BACKLOG}) "
        f"admits a {worst:.1f}s queue wait against a {budget:.1f}s caller "
        f"budget: a submission deeper than that can only be delivered as a "
        f"transport 504 that mis-describes its own work (#10893)")

    # The falsifier: the pre-#10893 value, which this test exists to keep out.
    assert _worst_queue_wait_s(128) > budget, (
        "128 deep no longer breaches the caller's budget — the drain-rate "
        "constant above is stale and must be re-measured before this pin is "
        "trusted")


def test_graph_backlog_admits_a_burst_of_one_submission_per_worker():
    """Sizing the queue must not refuse ordinary parallelism.

    A burst of one submission per worker is the shape a healthy fan-in takes
    (the read routes submit one per request), and refusing it would convert
    working concurrency into 503s — the over-block this constant must not
    become.
    """
    assert monitoring.CONTROL_PLANE_GRAPH_BACKLOG >= monitoring.CONTROL_PLANE_GRAPH_WORKERS, (
        f"backlog {monitoring.CONTROL_PLANE_GRAPH_BACKLOG} is below the lane's "
        f"{monitoring.CONTROL_PLANE_GRAPH_WORKERS} workers: a one-per-worker "
        f"burst would be refused at admission")


def test_the_graph_pool_is_built_with_the_bounded_backlog():
    """WIRING guard: the constant must be what the pool is actually built with.

    A test on the constant alone stays green if ``control_plane_worker`` builds
    the graph pool from a literal (or the wrong constant) — the #3498
    mutation-verified gap applied to this lane.
    """
    graph = monitoring.control_plane_worker("graph")
    assert graph.workers == monitoring.CONTROL_PLANE_GRAPH_WORKERS
    assert graph._max_backlog == monitoring.CONTROL_PLANE_GRAPH_BACKLOG, (
        f"the graph pool was built with backlog {graph._max_backlog}, not the "
        f"sized {monitoring.CONTROL_PLANE_GRAPH_BACKLOG} (#10893)")


def test_a_full_graph_backlog_refuses_immediately_instead_of_queueing():
    """Behavioural: a saturated lane fails FAST, and that is what bounds a
    caller's wait.

    Filled with exactly the real widths, the next submission must come back
    refused at once — not queue behind the whole backlog. The elapsed-time
    assertion is the point of the test: a bound that refuses after the caller
    has already spent its budget is not a bound (the #10893 shape), so this
    asserts the refusal is immediate rather than merely eventual.
    """
    workers = monitoring.CONTROL_PLANE_GRAPH_WORKERS
    backlog = monitoring.CONTROL_PLANE_GRAPH_BACKLOG
    name = f"test-10893-backlog-{id(object())}"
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
        monitoring.reset_daemon_worker(name)

    assert refused_after < 0.3, (
        f"the overflow submission took {refused_after:.2f}s to be refused — a "
        f"saturated lane must fail fast, not queue the caller out of its budget")
