"""#10893: the ``graph`` lane's backlog is sized to the CALLER's budget.

Search on the production graph exceeded its own wait budget (10 s) under a
40-way ``limit=100`` burst: two arms measured p95 10.18 s (2 `504` + 6 `429`)
and p95 10.71 s (8 `504`), and the whole breach was the GRAPH lane's
``pre_handler`` span (queue plus event-loop parking — not the handler-side
overhead this pin charges separately)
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

⛔ SCOPE OF THE PINS BELOW — read before trusting them. Tests 1 and 5 are the
REGRESSION pins, one per half of the change: test 1 reds if the backlog is
reverted, test 5 reds if the ``Retry-After`` header is. Test 2 is the
over-blocking guard AND a second revert detector, because it pins the in-flight
ceiling (``WORKERS + BACKLOG == 24``) that the blast-radius reading was taken
at — so a reverted depth reds there too, for a different reason than test 1's.
Tests 3-4 take the constant as their own input and do stay green on a plain
revert. Do not read five green tests as five independent proofs.
"""
import math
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
#: 1.28-1.57 s in another — so the budget is sized against a 3/s
#: floor — roughly halved — rather than the best implied rate. ⛔ This 3.0 is therefore NOT a
#: measurement of its own; it is a stated derating, and it must move with a
#: re-measurement of the bursts, not with a fresh guess.
_GRAPH_DRAIN_FLOOR_PER_S = 3.0

#: The part of the caller's 10 s budget this pin does NOT model, charged back
#: explicitly so the pin cannot certify a depth that only fits if the overhead is
#: free: ``pre_submit_overhead`` plus the post-submission retrieval <= 0.92 s
#: (measured). ⛔ ``pre_submit_overhead`` is the PRE-SUBMISSION PATH cost as
#: measured at the auth stack — a FLOOR on that path, because a 401 refusal never
#: enters a handler — and it is NOT the 8.6-10.2 s
#: ``pre_handler`` span the header quotes for the 128-deep burst: that one is a
#: GRAPH-POOL wait (queue plus event-loop parking), and for a read route it is a
#: SEQUENTIAL FIRST HOP, not a double count of this term — the read leg submits
#: after it. Charging the graph leg here would double-count THIS pin's own
#: subject (one graph submission); charging it nowhere is why the read lane's
#: total is stated as a residual in ``CONTROL_PLANE_GRAPH_BACKLOG`` instead.
#: ⛔ The term is the AT-REST reading (0.152 s), not the smaller during-burst one
#: (0.148 s): this is a charge for the pre-submission path, so it takes
#: the pessimistic of the two readings available — labelled here because the two
#: figures sit one
#: screen apart and "0.148 s at rest" was wrong in both directions (it is the
#: burst reading). ⛔ It is a FLOOR, not the whole path: the control is a 401
#: refusal, which never enters a handler, so any handler-side work a real request
#: does is NOT in this number.
#: ⛔ Without this term the pin's
#: own request-total rule could hold at the LANE level while the REQUEST total
#: exceeded the budget — a narrow band of drain floors, but exactly the false PASS
#: this file exists to prevent.
_PER_REQUEST_OVERHEAD_S = 0.152 + 0.92

#: ⛔ THERE IS NO SEPARATE "1 s SPARE" CONSTANT, and an earlier cut's
#: ``_MIN_HEADROOM_S = max(1.0, _PER_REQUEST_OVERHEAD_S)`` was a NO-OP: with
#: ``floor`` = 1.072 the assertion ``budget - worst >= floor`` was algebraically
#: identical to ``worst + _PER_REQUEST_OVERHEAD_S <= budget`` above, so neither
#: could fire without the other and the stated ">= 1 s spare" convention graded
#: nothing. ⛔ AND `> 0.0` WOULD BE THE SAME NO-OP: no integer depth lands on
#: exact equality, so that spelling differs from the ceiling only in a case that
#: cannot occur, and it can never be the first assertion to fire. ⛔ The floor
#: below is therefore set ABOVE zero on purpose, at about HALF the residual the
#: shipped depth actually leaves (10 - 8.0 - 1.072 = 0.93 s): it fires
#: INDEPENDENTLY of the ceiling — e.g. at a 2.8/s drain derating, ``worst(16)``
#: is 8.571 s, the ceiling still passes (9.643 <= 10) while this fires
#: (0.357 < 0.5). That is what makes the guard two-sided rather than a second
#: spelling of the first assertion.


def _worst_caller_wait_s(backlog: int) -> float:
    """Worst-case caller wait a backlog of ``backlog`` admits, in seconds.

    ⛔ WAVE arithmetic, not a linear rate. The queue drains in waves of
    ``workers``: the last admitted submission starts after
    ``ceil(backlog / workers)`` waves and is then served for one more, each wave
    costing ``workers / drain``. A linear ``backlog / drain + service`` is only
    exact when ``backlog`` is a multiple of ``workers`` and UNDERSTATES every
    other depth — measured against the real pool class: ``workers=8``, 0.2 s
    service, ``backlog=17`` finished in 0.801 s (4 waves) where the linear form
    predicts 0.625 s. Getting this wrong certifies depths that breach the budget,
    which is the one thing this file exists to prevent.

    This is the LANE's share of the caller's wait only — ``pre_submit_overhead``
    (the handler-side cost) and the post-submission retrieval are charged
    separately (see ``CONTROL_PLANE_GRAPH_BACKLOG``).
    """
    wave_s = monitoring.CONTROL_PLANE_GRAPH_WORKERS / _GRAPH_DRAIN_FLOOR_PER_S
    return (math.ceil(backlog / monitoring.CONTROL_PLANE_GRAPH_WORKERS) + 1) * wave_s


def test_graph_backlog_keeps_a_queued_submission_inside_the_callers_budget():
    """⛔ THE regression pin: the graph lane's backlog must not admit a queue
    that outlives the CALLER's budget, and must leave real headroom inside it.

    ⛔ This lane, specifically — but NOT because the read lane is clean. The read
    lane's 128 is a different constant with a different guard in front of it
    (``CONTROL_PLANE_READ_TIMEOUT_S`` = 8 s, below the transport budget), so a
    queued read there is refused legibly. ⛔ BUT that bound starts at ITS
    submission, and the read leg is not the request's first submission:
    ``_data_sdk_offloaded(org, attach_projection=True)`` submits to the GRAPH pool
    first (``_graph_offload``, op ``data_sdk.attach``), so a read route's
    pre-submission cost is a graph-pool wait — the 8.6-10.2 s ``pre_handler`` span
    in the header is that wait at 128 deep, and it is NOT the handler-side
    ``pre_submit_overhead`` this pin charges. Two sequential pools, two bounds,
    both paid: post-fix worst ≈ graph(8.0) + 0.15 + read(8.0) ≈ 16.2 s, still
    outside the 10 s budget. So the read lane is NOT exempt — it is a different
    lane with its own first hop, and bounding its first hop's depth (this
    constant) does not bound its total. Its own backlog is a separate fix.

    ⛔ ONE SUBMISSION, not one request — and that is the honest limit of this
    pin. A read request's declared occupancy is exactly one graph submission
    (#10602); a WRITE request makes 2-3 (``_data_sdk_offloaded`` ->
    ``_check_org_limit_off_loop`` -> the kind gate), so its queue cost is
    ``N x (ceil(backlog/workers) + 1) x workers/drain`` (~24 s at N=3 — the same
    wave arithmetic this file pins for one submission; the linear form would
    understate it) and is NOT bounded by this constant. See
    ``CONTROL_PLANE_GRAPH_BACKLOG``'s residual paragraph.
    """
    budget = mcp_auth._TRANSPORT_WAIT_BOUND_S
    worst = _worst_caller_wait_s(monitoring.CONTROL_PLANE_GRAPH_BACKLOG)

    # The REQUEST total, i.e. the lane's share plus the overhead this pin does
    # not model. Asserted separately rather than left implied by the headroom
    # convention, so a future change to either term cannot quietly widen it.
    # ⛔ ORDER IS LOAD-BEARING: the plain budget breach is graded FIRST, because
    # two assertions in the other order make the weaker one unreachable — a
    # ``worst`` above the budget also exceeds it plus a positive overhead, so
    # with the stronger check first-and-earlier the weaker one can never be the
    # failing row (the same inert-check class as the ``> 0.0`` floor below).
    # First-then-tighter keeps BOTH live: a depth that breaches the budget reds
    # below with the plain figure, and a depth that fits the budget but not the
    # budget minus overhead reds the term beneath it.
    assert worst <= budget, (
        f"the graph lane's backlog ({monitoring.CONTROL_PLANE_GRAPH_BACKLOG}) "
        f"admits a {worst:.2f}s caller wait against a {budget:.1f}s budget: a "
        f"submission deeper than that can only be delivered as a transport 504 "
        f"that mis-describes its own work (#10893)")
    assert worst + _PER_REQUEST_OVERHEAD_S <= budget, (
        f"the worst admitted submission ({worst:.2f}s) plus the unmodelled "
        f"overhead ({_PER_REQUEST_OVERHEAD_S:.3f}s: pre_submit_overhead + retrieval) "
        f"exceeds the caller's {budget:.1f}s budget even though the LANE-level "
        f"figure fits: the pin would be certifying a depth that breaches (#10893)")

    # Two-sided on purpose. The first assertion is the ceiling; this one demands
    # that a budget is not spent to its last millisecond — the #10893 failure mode
    # (p95 10.18 s against a 10.0 s budget). ⛔ The floor is 0.5 s, about HALF the
    # residual the shipped depth leaves (0.93 s), so that it can fire on its own:
    # `> 0.0` would differ from the ceiling only at an exact equality no integer
    # depth reaches, and an earlier cut's `max(1.0, overhead)` was algebraically
    # the ceiling itself (both inert checks).
    assert budget - worst - _PER_REQUEST_OVERHEAD_S >= 0.5, (
        f"the graph lane's backlog leaves {budget - worst - _PER_REQUEST_OVERHEAD_S:.2f}s "
        f"of REQUEST-level headroom inside the caller's {budget:.1f}s budget, below "
        f"the 0.5 s floor: the ceiling can still pass while the request total is "
        f"spent to its last millisecond, which is the #10893 failure mode (#10893)")

    # The falsifier: the pre-#10893 value, which this test exists to keep out.
    # ⛔ On failure read BOTH directions before "fixing" the floor: this
    # assertion is arithmetic about TODAY'S throughput. If it reds because the
    # drain rate was legitimately re-measured upward, the honest response is to
    # re-derive the DEPTH (possibly concluding 128 is fine now, which retires
    # this file) — not to edit the floor back down to keep a green.
    assert _worst_caller_wait_s(128) > budget, (
        "128 deep no longer breaches the caller's budget at the recorded drain "
        "rate — either the floor above is stale, or throughput improved and the "
        "depth must be re-derived (which may retire this pin) before it is "
        "trusted")


def test_graph_backlog_admits_a_burst_of_one_submission_per_worker():
    """Over-block guard: sizing the queue must not refuse ordinary parallelism.

    A burst of one submission per worker is the shape a healthy fan-in takes, and
    refusing it would convert working concurrency into 503s. ⛔ It DOES also red
    on a plain revert, for a different reason than test 1: the ceiling pinned
    below (``WORKERS + BACKLOG``) is the one the blast-radius reading was taken
    at, so a reverted depth reds here too (see the module docstring's scope note).
    """
    assert monitoring.CONTROL_PLANE_GRAPH_BACKLOG >= monitoring.CONTROL_PLANE_GRAPH_WORKERS, (
        f"backlog {monitoring.CONTROL_PLANE_GRAPH_BACKLOG} is below the lane's "
        f"{monitoring.CONTROL_PLANE_GRAPH_WORKERS} workers: a one-per-worker "
        f"burst would be refused at admission")

    # ⛔ AND THE BLAST RADIUS IS PINNED HERE, because it is a COST and a cost that
    # lives only in prose drifts silently. Measured against the REAL pool class
    # (``workers=8``, 40 submissions): the lane admits at most ``workers +
    # backlog`` = 24 IN FLIGHT (16 when the arrivals are strictly simultaneous,
    # because no worker has taken a slot yet), and the excess is refused whatever
    # it would have cost. Which bursts would EXCEED 24 in flight depends on
    # arrival density AND service time (not "reach 24": the 50 ms arm reaches 24
    # in flight with a full queue and refuses nothing, because no arrival is left
    # to refuse) — 1-10 ms apart at 0.7-1.5 s service refuse 16 of 40, where the
    # bound is a gap of about service/40 (17.5 ms at 0.7 s), at 0.2-0.3 s with
    # 10 ms spacing refuse 8, and at 0.1 s with 10 ms spacing the queue drains
    # between arrivals so all 40 are admitted — while
    # the pre-#10893 depth admitted all 40 in EVERY arm with a worst wait of
    # 0.5 / 3.5 / 7.5 s, all inside the 10 s budget. So this is a CONCURRENCY
    # cap, not the cheap-burst edge the constant's docstring used to describe it
    # as, and it is density-relative rather than unconditional on service time.
    # This number is what the post-deploy re-measure has to re-derive, and a
    # depth change that widens it has to move the prose beside the constant too.
    assert (monitoring.CONTROL_PLANE_GRAPH_WORKERS
            + monitoring.CONTROL_PLANE_GRAPH_BACKLOG) == 24, (
        f"the lane's in-flight ceiling is now "
        f"{monitoring.CONTROL_PLANE_GRAPH_WORKERS + monitoring.CONTROL_PLANE_GRAPH_BACKLOG}, "
        f"not the 24 the measured blast-radius reading (0.1/0.7/1.5 s service, "
        f"40-way) was taken at: re-derive that reading AND "
        f"``CONTROL_PLANE_GRAPH_BACKLOG``'s cost paragraph before trusting the "
        f"new depth (#10893)")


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
        # Direct assignment, not ``dict.update``: the privatisation sweep counts
        # ``.update(...)`` call sites as UNTYPED-RECEIVER residue — the ratchet's
        # population, not the typed-reference counter (which must be 0 and is
        # untouched by this shape) — and a new one would move that count
        # (103 -> 104) for no reason. The baseline is a gate: bumping it to
        # accommodate a test helper is not a fix.
        seen["name"] = name
        seen["workers"] = workers
        seen["max_backlog"] = max_backlog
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
        # Drain before teardown so no work outlives the test. ⛔ The pool's
        # ``workers`` threads are NOT reclaimed by this, and the test is not
        # thread-clean: ``reset_daemon_worker`` ABANDONS the pool (it is the
        # wedge-recovery hatch, not a joiner) and a ``_SingleSlotWorker`` thread
        # only exits on the interpreter's daemon-thread sweep. That matters
        # nowhere in this suite — every thread-count assertion in ``tests/`` is
        # delta-based — but it does matter to the ``wiring`` test above, which
        # for exactly this reason must not BUILD a pool.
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
