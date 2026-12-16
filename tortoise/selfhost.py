"""Tortoise self-host daemon (#338 D1).

Thin single-tenant FastAPI app: MCP Streamable HTTP at /mcp + /health.
NO Supabase, NO hosted platform machinery (registry auth, tenant
provisioning, dream queue). The self-host image ships this app — grep gate:
no hosted_api / supabase / OrgResolutionMiddleware imports reachable from
this module (auth_mode is "static"|"none", so create_http_app never imports
OrgResolutionMiddleware).

Environment:
  TORTOISE_DB_URI        durable FalkorDB (connection string) — recommended
  TORTOISE_DB_PATH       embedded FalkorDBLite eval path (falls back to
                         /data/tortoise.db, then tempdir)
  TORTOISE_API_KEY       set → auth_mode="static"; unset → "none"
                         (⚠️ footgun: a non-localhost TORTOISE_HOST bind with
                         no key exposes an unauthenticated engine)
  TORTOISE_HOST          127.0.0.1
  TORTOISE_PORT          8000
  TORTOISE_RATE_LIMIT    100 req/min per IP (MCP SSE bursts ~5-10 req/call)
  TORTOISE_ALLOWED_ORIGINS  comma-separated (default http://localhost:8000)
  R2_* + TORTOISE_BACKUP_KEY    the off-box backup TARGET (declare one; ALL
                         FIVE vars are required — without the key no RESTORABLE
                         archive can be sealed), or
  TORTOISE_OFFBOX_BACKUP_DECLINED=1  decline one EXPLICITLY (#8543). Unset on
                         both sides is ABSENT and is reported loudly at boot —
                         never silently treated as "declined". A COMPLETE target
                         also arms the off-box backup driver (#8544,
                         ``tortoise/selfhost_backup.py``);
  TORTOISE_OFFBOX_BACKUP_INTERVAL_SECONDS  driver cadence (default 3600, floor 60).
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import sys
import threading
from concurrent import futures
from contextlib import asynccontextmanager, contextmanager, suppress

from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse

# #8543: the declared truthiness contract (#4097) — the off-box backup decision
# is a tri-state (declared / declined / absent), so read flags through this
# rather than a bespoke `== "1"`.
from tortoise.env_truthy import is_truthy
from tortoise.mcp_server import create_http_app

# #2988/#3243: the shared liveness primitive and the shared refresh-period
# resolver — the same ones the hosted /health uses, so the two surfaces cannot
# drift on what "fresh" or "how often" means.
from tortoise.monitoring import HealthProbe, health_probe_interval

_logger = logging.getLogger(__name__)

HOST = os.environ.get("TORTOISE_HOST", "127.0.0.1")
PORT = int(os.environ.get("TORTOISE_PORT", "8000"))
RATE_LIMIT = int(os.environ.get("TORTOISE_RATE_LIMIT", "100"))
API_KEY = os.environ.get("TORTOISE_API_KEY")
ALLOWED_ORIGINS = os.environ.get(
    "TORTOISE_ALLOWED_ORIGINS", "http://localhost:8000"
).split(",")
# Role-scoped server (#523): TORTOISE_TOOL_GROUP=memory exposes only that
# group's tools to the agent (keeps the tool-selection surface under ~20).
TOOL_GROUP = os.environ.get("TORTOISE_TOOL_GROUP")

# #2988: wall bound for /health/ready's probe. A black-holed DB must be
# REPORTED (503) rather than waited out — it is a safety net, not the mechanism.
# NOTE this path does NOT share the hosted layered-timeout ALIGNMENT: the probe
# below wraps ``sdk._get_proj()``, whose DB leg is bounded by
# ``_ready_probe_inner_bound_s()`` (#3320) — a DERIVED allowance that fires
# inside the client's 10s socket read, so the pool worker returns by itself
# rather than waiting for the client's socket timeout. It is measured from the
# leg's own start, NOT from the request, so it can only be said to precede this
# outer bound once the pre-leg work is discounted — see the constants below,
# where that qualification is made precisely.
# ``hosted_api._READY_PROBE_TIMEOUT_S``
# was superseded by the hosted ``_READY_PROBE`` / ``CONTROL_PLANE_HARD_TIMEOUT``
# bounds; this constant is the self-host path's own independent backstop.
#
# The effective readiness budget is therefore _READY_PROBE_TIMEOUT_S minus
# _READY_PROBE_INNER_MARGIN_S (6.0 - 0.5 = 5.5s at the defaults). A cold start
# that would have landed in the 5.5-6.0s window now reports not-ready. That is a
# deliberate, bounded trade — NOT an accident of the arithmetic — and it is
# taken because the alternative is a parked pool worker answering 503 to the
# NEXT, healthy request.
_READY_PROBE_TIMEOUT_S = 6.0

#: #3320: how long the readiness probe's DB leg may run BEFORE the outer bound
#: above gives up on it.
#:
#: WHY IT IS NEEDED. ``asyncio.wait_for`` cancels the AWAIT, not the worker
#: (CPython #87185 — the repo's own ``monitoring`` module documents the same
#: rule). A probe parked in a socket read therefore keeps holding its pool
#: worker until the CLIENT gives up, and the client's read timeout (10s by
#: default) is ABOVE the outer bound (6.0s) — so the outer bound always loses
#: that race. Timed-out requests therefore parked readiness workers, and a
#: later request was served by a free worker or, once they were exhausted,
#: queued and reported a FALSE 503 for a healthy DB. (The original measurement
#: — "two timed-out requests parked the whole pool" — was taken against the
#: width-2 pool that #3287 first shipped (widened to 8 by 528301d6e); before
#: #3287 the probe rode ``asyncio.to_thread`` and there was no dedicated pool at
#: all. At today's width of 8 it takes eight, which is a
#: difference of degree, not of kind, and is why the pool's width is not the
#: fix.)
#:
#: THE ALLOWANCE IS DERIVED, then CLAMPED. It comes from the same source the MCP
#: health tool's cold-start budget uses (``monitoring.probe_setup_timeout``,
#: operator-settable through ``TORTOISE_PROBE_SETUP_TIMEOUT``) rather than being
#: a second hand-written number — but the clamp SEVERS that derivation above the
#: ceiling, so the two CAN and DO diverge: the knob defaults to 20 and ranges
#: far higher, while this allowance is pinned at 5.5 whenever the knob is at or
#: above 5.5. Stated precisely, the relationship is: RAISING the knob does not
#: raise this allowance (the ceiling holds it), while LOWERING it between the
#: floor and the ceiling tightens the leg. At or BELOW the floor it has no
#: effect at all: the floor is applied as a ``max``, and the knob's own accepted
#: minimum is 1.5s (``monitoring.PROBE_SETUP_TIMEOUT_MIN``), i.e. already under
#: this 2.5s floor — so ``TORTOISE_PROBE_SETUP_TIMEOUT=1.5`` yields 2.5s.
#:
#: The result is CAPPED at ``outer - margin`` (applied LAST, so the cap wins:
#: a value above the outer bound is not a bound at all) and otherwise FLOORED at
#: 2.5s. At the shipped defaults: 6.0 (outer) > 5.5 (inner) > 2.5 (floor).
#: The ordering holds whenever ``outer - margin`` is at or above the floor; if
#: the outer bound is set BELOW 3.0 — which only the tests do, pinning 0.3, 0.2
#: and 1.2 — the floor cannot be honoured and the bound tightens to just under
#: the outer bound, which is the direction that keeps the invariant.
#:
#: The floor is a heuristic, not a guarantee: it sits above BOTH lanes' connect
#: default (2.0s, ``projection._DB_CONNECT_TIMEOUT_DEFAULT`` — since #3421 the
#: embedded UDS lane takes that same default; before it, that lane carried NO
#: bound of ours, so the "redis-py 5s default" this note used to name was not
#: even the shape of it: it was ``sock.settimeout(None)``), so an ordinary
#: connect is not aborted before it starts. An operator who RAISES
#: ``TORTOISE_FALKORDB_CONNECT_TIMEOUT_S`` above this floor can still have a
#: slow connect aborted here — this bound does not read that knob, the same
#: "not mutually consistent" residual ``monitoring.PROBE_SDK_ACQUISITION_BUDGET``
#: records for its own budget.
#: The ordering is asserted by
#: ``test_ready_probe_inner_bound_is_strictly_below_the_outer_bound``.
#:
#: NOT clamped upward, deliberately: a cold start that needs longer than the
#: INNER allowance is reported not-ready, which is this deploy gate's contract.
#: Note that this narrows the effective budget from 6.0s to 5.5s — see the note
#: on ``_READY_PROBE_TIMEOUT_S``, where that trade is recorded as a decision.
#: #3143/#3243's cold-start allowance governs the on-demand MCP tool, whose
#: budget is not shared with this endpoint.
_READY_PROBE_INNER_MARGIN_S = 0.5
_READY_PROBE_INNER_FLOOR_S = 2.5


def _ready_probe_inner_bound_s() -> float:
    """The readiness probe's DB-leg allowance (#3320). See the constants above.

    Resolved at CALL time for the same reason ``monitoring.probe_setup_timeout``
    is: the environment may be loaded after this module is imported.
    """
    from tortoise import monitoring

    return min(max(0.05, _READY_PROBE_TIMEOUT_S - _READY_PROBE_INNER_MARGIN_S),
               max(_READY_PROBE_INNER_FLOOR_S,
                   monitoring.probe_setup_timeout()))

# ── #3035 / #3287 / #3286: the READINESS probe gets its OWN DAEMON pool ─────
#
# #2988 (PR #3009) moved both probes OFF the event loop. It did not give them a
# pool of their own: ``asyncio.to_thread`` submits to the loop's DEFAULT
# ThreadPoolExecutor, whose queue is UNBOUNDED — a submission never fails, it
# just waits. So the probe does not have to hang to be slow, it only has to
# QUEUE behind unrelated ``to_thread`` work in this process. And ``wait_for``
# bounds the ANSWER, not the TRUTH: a starved readiness probe reports not_ready
# while the DB is fine, which is a lie that fails the publish.
#
# Measured on main (both probes stubbed to ~0ms, DB healthy; one unrelated task
# occupying the default executor's only worker): GET /health never answered
# within 8s, and GET /health/ready returned a FALSE 503 after 6021ms with the
# probe never having run. ``publish-selfhost.yml`` curls /health/ready on every
# publish (a non-200 fails the publish) and polls /health for up to 60s.
#
# ⚠️ The historical ``selfhost-liveness-probe`` pool (#3287) is GONE, and its
# removal is the point of the liveness coordinator below: #2988's first
# acceptance bullet requires /health to answer from IN-MEMORY state, so the
# liveness request no longer hands a probe to ANY pool. Only readiness still
# does, and it still needs a private one — its probe really does park.
#
# The pool itself is ``monitoring.daemon_worker`` — the shared, reviewed
# primitive (#3498's bounded multi-worker form) — not a second bespoke executor.
# #3286 recorded that unification and was blocked on #3062, which landed
# 2026-09-13; this is its selfhost half. Two properties come from the primitive
# rather than from this module, and BOTH matter here:
#
#   * DAEMON workers. A ``ThreadPoolExecutor``'s workers are NON-daemon, and
#     ``concurrent.futures.thread._python_exit`` JOINS them at interpreter exit,
#     so a probe parked in a socket read delays process exit by up to its socket
#     timeout. This module cares: #2203 bounds the graceful drain because
#     ``docker stop`` SIGKILLs 10s after SIGTERM, and a wedged non-daemon worker
#     would eat that budget. A daemon worker is abandoned at exit instead.
#     (``asyncio.to_thread`` rode the default executor, whose workers are
#     non-daemon too — the same hang class, one layer down.)
#   * A BOUNDED backlog (``_SingleSlotWorker.MAX_BACKLOG`` = 32). A saturated
#     pool REFUSES the submission (``_WorkerBacklogFull``) instead of buffering
#     without bound — this change's own complaint about the default executor
#     ("a submission never fails, it just waits") applied to its replacement.
#
# /health/ready -> ``_READY_PROBE_WORKER``. Its probe is ``sdk._get_proj()``
# called DIRECTLY — the engine's real path, deliberately not ``probe_db`` — with
# its DB leg bounded by ``_run_bounded`` (#3320, below): the leg gets a DERIVED
# allowance that fires before the client's socket timeout, so a black-holed DB
# releases the worker instead of parking it for the client's socket timeout.
# (It precedes the OUTER bound too, measured from the leg's own start — but see
# the note on ``_READY_PROBE_TIMEOUT_S``: SDK construction happens BEFORE the
# leg, is charged to the outer budget, and is not covered by the inner one.)
# Two things remain true and are NOT fixed by that: the client's own socket
# thread inside the abandoned leg lives until ITS timeout, and the UNDERLYING
# connect/read defaults are the FalkorDB client's — 2.0s connect on BOTH lanes
# since #3421 (``projection._DB_CONNECT_TIMEOUT_DEFAULT``; before it, the
# embedded UDS lane had no connect bound of ours at all — the client ran
# ``sock.settimeout(None)``, unbounded, whatever this note said). Exercised by
# test_liveness_answers_while_readiness_workers_are_parked.
#
# Because its workers can still park for the length of that allowance, this pool
# must NOT be NARROWER than the executor it replaced. The point of the change is
# isolation from UNRELATED work, not smallness: a 2-worker pool narrows the
# cushion from the default executor's ``min(32, cpu+4)`` (6 on the 2-vCPU hosted
# box), and a 3rd concurrent readiness request would then queue, spend its whole
# ``_READY_PROBE_TIMEOUT_S`` waiting, and report a FALSE 503 for a healthy DB —
# the same symptom this change exists to remove, reached through readiness
# fan-in instead of through unrelated load. Width is pinned by
# test_ready_probe_lane_is_named_and_sized and exercised by
# test_readiness_fan_in_does_not_produce_a_false_503.
#
# CLOSED in #3320 (was: pre-existing #2988 residual, NOT introduced here). The
# client read timeout (10s) exceeds ``_READY_PROBE_TIMEOUT_S`` (6.0s), so for a
# genuinely black-holed DB the OUTER bound used to win the race and leave the
# readiness worker parked until its socket timed out — which is what made the
# fan-in above possible, since a parked worker cannot serve the next request.
# ``_run_bounded`` now gives the DB leg its own allowance strictly below the
# outer bound, so the POOL WORKER returns by itself. The client's own socket
# thread is abandoned (the repo's established pattern for an overrun phase — it
# cannot be cancelled, only abandoned), and the leg runs on its OWN bounded
# daemon pool, so abandoned legs are bounded in NUMBER rather than in lifetime.
# What is promised is exactly that: the scarce, REUSED readiness worker is
# released, and the number of parked legs cannot grow WITHOUT BOUND with load
# (the pool bounds it at width + MAX_BACKLOG and REFUSES past that, fail-closed). A parked leg
# still exists until its socket gives up — the bound is on the pool, not on the
# client's socket.
#
# Why not ``asyncio.to_thread``: it ALWAYS uses the shared default executor —
# there is no way to pass a pool, which is the whole defect. Why not a bare
# ``loop.run_in_executor(pool, ...)``: it does not propagate contextvars
# (cpython#78195), and ``to_thread`` did — the SDK/projection layer reads them,
# so ``_submit_probe`` copies the context in the CALLING thread and runs ``fn``
# under it in the worker.
_READY_PROBE_WORKER = "selfhost-ready-probe"
#: Readiness width: 8 >= the 6 workers the shared default executor provided on
#: the smallest hosted box (``min(32, cpu+4)``, 2 vCPU). Isolation is the fix;
#: narrowing the pool is not.
_READY_PROBE_WORKERS = 8

#: The DB leg's OWN pool (#3320), sized to the readiness width. NOTE a readiness
#: worker holds at most one leg at a time only INSTANTANEOUSLY — legs outlive
#: their allowance — so the pool CAN queue and, past ``MAX_BACKLOG``, refuse.
#: See ``_run_bounded`` for the arithmetic. What is bounded EXACTLY here is the
#: number of THREADS; outstanding legs (running + queued) are width + backlog.
_DB_LEG_WORKER = "selfhost-ready-probe-db-leg"
_DB_LEG_WORKERS = _READY_PROBE_WORKERS


def _probe_worker(name: str, workers: int):
    """The named process-wide DAEMON pool for one probe lane.

    Resolved lazily on first use: ``daemon_worker`` starts its threads when it
    is CALLED, so a module-level call would spawn them at import. The registry
    is process-wide and keyed by name, so repeated calls return the SAME pool
    (and ``workers`` only applies at the first creation).
    """
    from tortoise.monitoring import daemon_worker  # lazy — liveness stays cheap

    return daemon_worker(name, workers=workers)


def _submit_probe(pool, fn):
    """Submit a health probe to a DEDICATED daemon pool, propagating contextvars.

    ``pool`` is always a ``_probe_worker`` lane — the readiness lane, or the
    DB-leg pool that ``_run_bounded`` owns (#3320) — never the loop's default
    executor (#3035). The liveness lane does not use this seam at all any more:
    ``/health`` reads the coordinator's in-memory snapshot (see ``_HEALTH_PROBE``
    below).
    """
    ctx = contextvars.copy_context()
    return pool.submit(lambda: ctx.run(fn))


def _run_bounded(fn, allowance_s: float) -> None:
    """Run ``fn`` on a BOUNDED daemon pool, so the CALLER always returns (#3320).

    The readiness pool's worker is the scarce, REUSED resource: while it is
    inside a socket read it cannot serve the next request, so a black-holed DB
    parks the pool and a later healthy request gets a FALSE 503. This gives the
    DB leg an allowance that fires before the CLIENT's socket timeout, so the
    worker returns by itself and the pool is released.

    Its relation to the OUTER bound is not an unconditional ordering: the
    allowance is measured from THIS function's entry, while ``health_ready``
    builds ``TortoiseSDK(...)`` before it (selfhost.py:898) — that
    construction is charged to the 6.0s outer budget but NOT to this allowance.
    So with a slow constructor the outer bound can fire first and the answer can
    go out while this leg is still running. What the bound guarantees is the
    thing that matters and is measured in the tests: the CALLER returns inside
    its allowance, well within the client's 10s socket read, so the REUSED worker
    is always released. (The leg itself is abandoned, not ended — see below.)

    The leg runs on ``monitoring``'s process-wide ``daemon_worker`` pool, NOT on
    a raw thread. That is deliberate and it is the whole reason this is sound:
    ``monitoring.py``'s ``_SingleSlotWorker`` docstring records the defect a
    thread-per-probe repeats (#2850 — "every probe leaked a thread"), and states
    the fix — "what bounds the thread count is the SHAPE … the count is exactly
    ``workers`` no matter how many times a probe hangs". A fresh
    ``threading.Thread`` per probe would make live threads scale with
    ``arrival_rate × socket_timeout`` on an endpoint that is deliberately
    un-throttled and un-authenticated; the pool makes the count exactly
    ``_DB_LEG_WORKERS`` and REFUSES beyond its bounded backlog (fail-closed).

    The overrunning leg is ABANDONED, not cancelled — blocking socket I/O cannot
    be cancelled, and ``monitoring`` states the same rule for its own phases ("a
    phase that overruns its ENFORCED deadline is ABANDONED, not cancelled … the
    WAIT is bounded; the WORKER is not"). So the promise here is precise: the
    REUSED pool worker is always released; an abandoned leg thread is bounded in
    number and dies when its own socket timeout fires.

    BOUNDED, BUT NOT A GUARANTEE OF NEVER QUEUEING. ``_run_bounded`` returns as
    soon as the allowance fires while the leg keeps running, so "one leg per
    readiness worker" holds only INSTANTANEOUSLY: with leg lifetime L and
    allowance A, concurrent legs are about ``_READY_PROBE_WORKERS x L / A``,
    which exceeds the pool's width for any L > A — and the host read timeout is
    10s against a 5.5s allowance, so that is the ORDINARY failure case, not an
    exotic one. The pool therefore queues, and past
    ``_SingleSlotWorker.MAX_BACKLOG`` it REFUSES with ``_WorkerBacklogFull``,
    which surfaces as a 503: fail-closed and correct, but indistinguishable at
    the endpoint from a genuine DB failure. What the pool DOES guarantee is the
    thing that matters here — the number of THREADS is exactly
    ``_DB_LEG_WORKERS`` no matter how many legs hang, so abandoned legs cannot
    accumulate without bound the way a thread-per-probe would.

    Contextvars are copied by ``_submit_probe`` for the same reason it copies
    them for the readiness lane: the SDK/projection layer reads them, and a pool
    thread does not inherit them (cpython#78195).
    """
    pool = _probe_worker(_DB_LEG_WORKER, _DB_LEG_WORKERS)
    fut = _submit_probe(pool, fn)
    # ``wait`` + ``result`` rather than ``result(timeout=…)`` alone: it separates
    # OUR timeout from a ``TimeoutError`` raised BY the leg, which would
    # otherwise be indistinguishable and reported as this bound firing.
    done, _ = futures.wait([fut], timeout=allowance_s)
    if not done:
        raise TimeoutError(
            f"readiness database leg exceeded its {allowance_s:.1f}s allowance")
    fut.result()  # re-raises the leg's own failure in the CALLER (no false green)


# ── #2988: /health is IN-MEMORY, kept fresh by a background refresher ────────
#
# #2988's first acceptance bullet: "/health returns from IN-MEMORY state in
# <500 ms with the loop's default executor fully saturated."
#
# The pre-#2988 handler AWAITED a probe, so its ANSWER was on the request path.
# #3287 gave the probe its own pool, which removed the STARVATION but left the
# answer waiting on a worker. "In-memory" is strictly stronger: the read must
# not depend on a worker AT ALL. That requires somebody else to own freshness —
# ``monitoring.HealthProbe``, the same single-flight, hard-bounded,
# daemon-threaded coordinator the hosted /health uses (#3062), refreshed by
# ``_health_probe_loop``. This is #2988's own proposed fix, and #3286 recorded
# the residual it closes.
#
# Why the read stays HONEST without a per-request probe (#1384): HealthProbe
# serves the last completed verdict while it is younger than the coordinator's
# staleness window and reports it stale — hence degraded — after that. That
# window is ``PROBE_STALE_AFTER`` (30 s) by default and is widened by
# ``_liveness_probe_stale_after`` to follow a raised cold-start allowance, so
# the window is never SMALLER than the platform default. A stopped FalkorDB (NXDOMAIN/#1381) fails the probe at connect time, so
# the next refresh records ok=false within one period; a wedged probe cannot pin
# an "ok" report past the staleness window. What changed is WHERE the wait
# lives (the refresher, not the check), not whether a dead DB is reported.
#
# ── #3243: the cold-start allowance lives on the REFRESHER, not the read ────
#
# #3243: ``PROBE_TIMEOUT`` (1.5 s) covers BOTH probe phases, and the FIRST
# phase — the projection cold-start: connect + version probe + an O(graph)
# ``_ensure_indexes()``, ~28 sequential round trips — scales with graph size.
# A reachable large graph therefore timed out during SETUP and reported
# ``db.ok=false`` / ``status=degraded`` on a liveness surface: a lie, and (as
# the issue notes) not fixable by threading ``probe_setup_timeout()`` into the
# request path, which would trade the false degrade for a slow liveness gate.
#
# Decoupling the read is what makes the CORRECT shape available: the refresher
# passes the #3143/#3217 cold-start allowance
# (``setup_timeout=probe_setup_timeout()``, default 20 s, accepted range
# [1.5, 300], resolved at CALL time so ``.env``/env changes are honoured),
# while ``/health`` itself does no I/O and therefore cannot be slowed by it.
# Two properties are deliberately preserved:
#
#   * the QUERY phase still gets its own fresh ``PROBE_TIMEOUT`` — the
#     allowance buys setup only, so a graph that cold-starts inside the
#     allowance but cannot answer ``RETURN 1`` is still reported degraded;
#   * a genuinely UNREACHABLE graph is not waited out — the allowance is a
#     CEILING, not a delay: a refused/NXDOMAIN connect fails immediately and a
#     black-holed socket fails on the client's own connect/read timeout. The
#     1.5 s cap this replaces only ever bound the reachable-but-cold case this
#     change exists to fix.


# ── #2988/#3243: ONE reused probe connection (hosted `_probe_sdk` pattern) ────
#
# Building a fresh ``TortoiseSDK`` on EVERY refresh re-pays the O(graph)
# projection cold start (connect + version probe + ``_ensure_indexes()``) every
# cycle. Two harms, both review findings on this change:
#
#   * the refresh CYCLE becomes ``probe_duration + health_probe_interval()``. A
#     cold start near the allowance (e.g. 20 s + 10 s = 30 s) reaches
#     ``PROBE_STALE_AFTER`` (30 s), so ``snapshot()`` discards the last good
#     verdict as STALE and a REACHABLE graph reads ``degraded`` between
#     refreshes — the #3243 lie in steady state, not per request;
#   * the cold start holds ``monitoring._PROBE_WORKER`` (a process-wide SINGLE
#     slot) for its whole duration every interval, so an in-process MCP
#     ``tortoise_health`` call queues behind background work (#3683).
#
# The probe therefore owns ONE connection, rebuilt only when the DB target
# itself changes. After the first (cold) probe the projection is cached, so
# every later cycle is a warm ``RETURN 1`` — the same shape the hosted
# coordinator uses (``hosted_api._probe_sdk``).
_PROBE_SDK_CACHE: dict = {"key": None, "sdk": None}
_PROBE_SDK_LOCK = threading.Lock()

# ── #4608: a displaced probe handle is RETIRED, never closed under a live probe
#
# ``_probe_db`` fetches the cached handle, releases ``_PROBE_SDK_LOCK`` and then
# queries it with NO lock held, so a ``_probe_sdk_reset()`` or a target change
# landing in that window used to CLOSE the handle underneath the live query.
# The query then failed and its ``{ok: False}`` was recorded as the CURRENT
# generation — a spurious ``degraded`` for a reachable graph. The coordinator's
# ``seq == self._seq`` check discards a SUPERSEDED worker's write; it cannot
# stop the close from landing under a current-generation worker that already
# holds the handle.
#
# The same fix as ``hosted_api`` (#4608 owns both surfaces): the close is
# DEFERRED while any probe is in flight. ``_PROBE_SDK_EPISODES`` is taken under
# ``_PROBE_SDK_LOCK`` BEFORE the handle is fetched — the same lock the
# retirement decision takes — so no reset or rebuild can observe "no probe in
# flight" while a probe sits between its fetch and its release.
_PROBE_SDK_EPISODES = 0
_PROBE_SDK_DEFERRED: list = []


def _retire_probe_sdk_locked(sdk):
    """Displace ``sdk`` from the cache and decide who closes it (#4608).

    Returns ``sdk`` when the CALLER must close it (no probe is in flight), or
    ``None`` when the close is deferred to the last in-flight probe. A
    displaced handle is never handed out again, so exactly one path closes each
    one. Caller holds ``_PROBE_SDK_LOCK``.
    """
    if sdk is None:
        return None
    if _PROBE_SDK_EPISODES == 0:
        return sdk
    _PROBE_SDK_DEFERRED.append(sdk)
    return None


def _close_probe_sdks(sdks) -> None:
    """Close displaced probe handles, out of the lock, never raising."""
    for sdk in sdks:
        try:  # noqa: SIM105 — a stale temp DB may already be gone
            sdk.close()
        except Exception:
            pass


@contextmanager
def _probe_episode():
    """Account for ONE probe execution against the cached handle (#4608).

    Held across the whole of ``_probe_db`` — handle acquisition AND query — so
    a reset/rebuild landing at any point in between defers the close instead of
    pulling the connection out from under this probe. Opened under
    ``_PROBE_SDK_LOCK`` before the handle is fetched; the last episode to
    finish performs any deferred close.
    """
    global _PROBE_SDK_EPISODES
    with _PROBE_SDK_LOCK:
        _PROBE_SDK_EPISODES += 1
    try:
        yield
    finally:
        with _PROBE_SDK_LOCK:
            _PROBE_SDK_EPISODES -= 1
            deferred = (list(_PROBE_SDK_DEFERRED)
                        if _PROBE_SDK_EPISODES == 0 else [])
            if deferred:
                _PROBE_SDK_DEFERRED.clear()
        _close_probe_sdks(deferred)


def _probe_sdk_key() -> tuple:
    """Identity of the DB target the cached probe SDK is bound to.

    A changed ``TORTOISE_DB_URI`` / ``TORTOISE_DB_PATH`` must rebuild rather
    than probe a stale DB (test fixtures swap temp paths; the entrypoint
    rewrites the URI). Production is a stable key, so the connection is built
    once.
    """
    return (os.environ.get("TORTOISE_DB_URI") or "",
            os.environ.get("TORTOISE_DB_PATH") or "")


def _probe_sdk_reset() -> None:
    """Close + drop the cached probe SDK (app startup / tests / ops).

    #4608: the close is DEFERRED while a probe is in flight — the handle is
    dropped from the cache immediately, but a live query keeps the connection
    it is using until it releases it.
    """
    with _PROBE_SDK_LOCK:
        sdk = _PROBE_SDK_CACHE.get("sdk")
        _PROBE_SDK_CACHE["sdk"] = None
        _PROBE_SDK_CACHE["key"] = None
        close_now = _retire_probe_sdk_locked(sdk)
    if close_now is not None:
        _close_probe_sdks([close_now])


def _probe_sdk():
    """Return the cached probe SDK, rebuilding only when the target changes.

    The same connection the MCP tools resolve (``namespace="selfhost"``), so
    liveness reports the engine's real DB rather than a divergent default path
    (#2202/#2988). Construction and cache mutation are serialized on
    ``_PROBE_SDK_LOCK``.
    """
    from tortoise.sdk import TortoiseSDK  # lazy — liveness stays cheap

    # #8497: probe through the SAME journaled construction the doors use — a
    # read-only probe on an UNARMED projection of the shared org_selfhost graph
    # is the "same server, two guard states" divergence the REST anchor was
    # armed to remove.
    from tortoise.selfhost_api import selfhost_journal_path

    key = _probe_sdk_key()
    with _PROBE_SDK_LOCK:
        cached = _PROBE_SDK_CACHE.get("sdk")
        if cached is not None and _PROBE_SDK_CACHE.get("key") == key:
            return cached
        old = cached
        sdk = TortoiseSDK(namespace="selfhost",
                          event_log_path=selfhost_journal_path())
        _PROBE_SDK_CACHE["sdk"] = sdk
        _PROBE_SDK_CACHE["key"] = key
        # #4608: a target change displaces ``old``; close it only when no probe
        # is still querying it.
        close_now = _retire_probe_sdk_locked(old)
    if close_now is not None:
        _close_probe_sdks([close_now])
    return sdk


def _acquire_probe_sdk():
    """``_probe_sdk`` with its cache-invalidating failure path (#3446).

    Handed to ``probe_db(acquire=…)`` so the SDK lookup runs as a BOUNDED phase
    on the shared probe worker instead of inline on this coordinator's own
    thread. Mirrors ``hosted_api._acquire_probe_sdk``; the reset must survive
    the move, and the caches are per-module, so the two wrappers stay local
    rather than sharing one another's cache state.
    """
    try:
        return _probe_sdk()
    except Exception:
        _probe_sdk_reset()
        raise


def _probe_db() -> dict:
    """Deep-check the selfhost graph, WITH the #3243 cold-start allowance.

    Uses the REUSED ``_probe_sdk()`` connection (above) and runs the shared,
    never-raising ``monitoring.probe_db``.

    #3446: the SDK lookup is handed to ``probe_db`` as ``acquire=`` so it is a
    bounded phase (``PROBE_SDK_ACQUISITION_BUDGET``) rather than an unbounded
    prefix running on this coordinator's thread — which is what makes
    ``_liveness_probe_hard_timeout()`` a bound over ENFORCED deadlines.

    ``db["latency_ms"]`` is UNCHANGED by the move: ``probe_db`` subtracts the
    acquisition phase's own elapsed time, so this coordinator reports the SAME
    probe latency it did before #3446 (when it acquired the handle itself and
    the probe clock started afterwards) instead of silently inflating it by up
    to ``PROBE_SDK_ACQUISITION_BUDGET`` (2.0s) on a cold acquisition.

    The allowance is resolved HERE, at call time, for the same reason
    ``probe_setup_timeout`` is a function: ``mcp_server._load_dotenv()`` runs
    after the monitoring module is imported, so an import-time read would
    silently ignore ``TORTOISE_PROBE_SETUP_TIMEOUT`` set in the repo-root
    ``.env``.
    """
    from tortoise.monitoring import probe_db, probe_setup_timeout  # lazy

    # #4608: the episode spans the handle fetch AND the query, so a reset or a
    # target change cannot close this handle mid-query. #3446: the acquisition
    # is handed to `probe_db(acquire=…)` so its deadline is bounded on the
    # shared probe worker.
    with _probe_episode():
        return probe_db(acquire=_acquire_probe_sdk,
                        setup_timeout=probe_setup_timeout())


def _liveness_probe_hard_timeout() -> float:
    """The liveness coordinator's outer bound for the ALLOWANCE probe shape.

    ``_probe_db`` runs ``probe_db`` in its explicit-allowance shape, whose
    statically-known total is ``probe_setup_timeout() + PROBE_TIMEOUT`` (the
    #3143 shape). Keeping the coordinator's ``timeout`` ABOVE that total is the
    same layered-timeout alignment the hosted coordinators follow
    (``hosted_api.DB_PROBE_HARD_TIMEOUT``): a ``HealthProbe`` bound BELOW its
    probe's total would return before the verdict it is waiting for and strand
    its daemon worker on every cold start. ``PROBE_SDK_ACQUISITION_BUDGET`` is
    charged too, matching the hosted bound: since #3446 the SDK lookup is a
    BOUNDED phase of ``probe_db`` itself (``acquire=_acquire_probe_sdk``), so
    every term of this sum is an ENFORCED deadline (the acquisition phase, the
    #3143 allowance, and the reachability budget) — nothing here is an
    unbounded phase. The residual is stranding, not a missing deadline.

    Resolved once at import, like the hosted bound. In production this is safe
    to freeze: ``tortoise.selfhost`` imports ``tortoise.mcp_server`` (which
    runs ``_load_dotenv()``) before this module-level coordinator is built, so
    an operator's ``TORTOISE_PROBE_SETUP_TIMEOUT`` — env var or repo-root
    ``.env`` — is already resolved. A post-import change (tests/tooling) would
    NOT move this bound; it sizes a refresh SCHEDULE, not the read path
    (``snapshot()`` never waits), and the probe's own call-time allowance still
    governs the verdict.
    """
    from tortoise.monitoring import (  # lazy — liveness stays cheap
        PROBE_DB_BOUND_MARGIN_S,
        PROBE_SDK_ACQUISITION_BUDGET,
        PROBE_TIMEOUT,
        probe_setup_timeout,
    )

    return (probe_setup_timeout() + PROBE_TIMEOUT
            + PROBE_SDK_ACQUISITION_BUDGET + PROBE_DB_BOUND_MARGIN_S)


def _liveness_probe_stale_after() -> float:
    """The coordinator's freshness window, sized to cover its worst-case cycle.

    The refresh cycle is ``max(health_probe_interval(), probe_duration)`` (fixed
    cadence, see ``_health_probe_loop``), and ``snapshot()`` discards a result
    once it is older than ``stale_after`` — so a window smaller than the cycle
    makes a REACHABLE graph read ``degraded`` between refreshes (the #3243 lie
    in steady state). The operator-settable allowance can deepen
    ``probe_duration`` past the shared ``PROBE_STALE_AFTER`` (30 s), so the
    window follows the bound instead of being fixed at the platform default.

    With the reused probe connection (``_probe_sdk``) the steady-state probe is
    a warm ``RETURN 1``, so this is a ceiling that only the FIRST (cold) probe
    can approach — not a routine widening of the hung-DB window.

    That sizing is STEADY-STATE. The age of the previous verdict when the next
    one lands is ``interval - d_prev + d_new``, not ``max(interval, d_new)`` —
    so a genuine warm→cold transition (e.g. the first probe after
    ``_probe_sdk`` rebuilds its client) can exceed this window by up to
    ``interval - d_prev`` (≈1.4 s at the default 10 s interval with a 20 s
    cold start, ≈6.5 s at the 15 s clamp) and report a REACHABLE graph as
    ``degraded`` for that sliver. Widening the window to cover it
    (``interval + hard_timeout``, ≈34-39 s) would in exchange lengthen how long
    a wedged DB reads last-known-good — a trade-off on the #1384 honesty bound,
    so it is filed rather than taken here: **#4765**. ``/health`` still answers
    200 and ``/health/ready`` (the 503 gate) is unaffected throughout.
    """
    from tortoise.monitoring import PROBE_STALE_AFTER  # lazy

    return max(PROBE_STALE_AFTER, _liveness_probe_hard_timeout())


_HEALTH_PROBE = HealthProbe(
    _probe_db,
    timeout=_liveness_probe_hard_timeout(),
    stale_after=_liveness_probe_stale_after(),
    refresh_budget=health_probe_interval,
)


async def _health_probe_loop() -> None:
    """Keep ``_HEALTH_PROBE`` warm, entirely off the request path (#2988).

    Single-flight and hard-bounded (``HealthProbe.run`` returns within
    ``_HEALTH_PROBE``'s timeout even against a black-holed DB), and it must
    never die: a raise here would leave the verdict unrefreshed until the read
    path's own self-heal supersedes it (``snapshot()`` starts a fresh bounded
    probe once the last one ages past the refresh budget), never "forever" —
    but staleness until then is still a lie this loop exists to prevent.

    The refresh is a FIXED CADENCE, not ``probe_duration + interval``: the
    sleep subtracts the run's own elapsed time, so the cycle is
    ``max(health_probe_interval(), probe_duration)`` rather than their sum. A
    slow (cold) probe therefore cannot compound the cycle; the remaining worst
    case (a cold probe longer than ``PROBE_STALE_AFTER``, allowed by the
    operator knob up to 300 s) is covered by the coordinator's freshness
    window — see ``_liveness_probe_stale_after``.
    """
    loop = asyncio.get_running_loop()
    while True:
        started = loop.time()
        try:
            await _HEALTH_PROBE.run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001, RUF100 — a refresher must not die
            _logger.warning("selfhost health probe refresh failed: %s", exc)
        await asyncio.sleep(max(0.0, health_probe_interval() - (loop.time() - started)))


def _auth_mode() -> str:
    """API key set → static; unset → none (localhost-bound eval)."""
    return "static" if API_KEY else "none"


# ⚠️ Fail-closed startup guard (code-review P1, #338): auth_mode="none" on a
# non-loopback bind exposes an unauthenticated, fully writable graph API to
# the network. Refuse to start rather than silently degrade.
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
if _auth_mode() == "none" and HOST not in _LOOPBACK_HOSTS:
    raise SystemExit(
        "tortoise selfhost: REFUSING TO START — auth_mode=none (no TORTOISE_API_KEY) "
        f"with TORTOISE_HOST={HOST!r} (non-loopback) would expose an unauthenticated "
        "graph engine. Set TORTOISE_API_KEY (→ auth_mode=static) or bind a loopback "
        "host (127.0.0.1/localhost/::1)."
    )


# ⚠️ Embedded-mode single-writer warning (#942; historical: 2026-08-05 incident
# #101 — AOF-off, no automated backups, empty-state RDB re-save failed → 5,748
# points lost). Since #915 embedded is AOF-durable for ONE process; the residual
# boundary is CONCURRENT WRITERS — embedded FalkorDBLite is single-writer,
# eval-only. Back up or use TORTOISE_DB_URI / docker compose for anything else.
if not os.environ.get("TORTOISE_DB_URI"):
    from tortoise._embedded import EMBEDDED_EVAL_BANNER

    print(f"tortoise selfhost: {EMBEDDED_EVAL_BANNER}", file=sys.stderr)
    _logger.warning(EMBEDDED_EVAL_BANNER)


# ── #8543: the off-box backup target is a SETUP-PATH DECISION, never silent ──
#
# Owner decision 2026-10-13 (durability PARITY with hosted): an off-box copy is
# part of the durability promise, so a self-host deployment must either DECLARE
# a target or EXPLICITLY DECLINE one. Silence is the defect — the 2026-08-05
# incident (#101) was already an instance believed durable with no off-box copy,
# and AOF protects a process/container crash, never a lost volume or host.
#
# WHY A TRISTATE, AND WHY IT IS NOT BASED ON ``backup_config.load_config``:
# ``BACKUP_SWEEP_ENABLED`` is fail-closed (default off) precisely so a deploy
# without the secrets still boots — which makes an UNPLANNED absence read exactly
# like a deliberate "no backups wanted". #8543 exists to split those two, so
# ABSENT stays distinguishable from DECLINED. This resolver never raises and
# never imports the backup subsystem: it is a boot-time READ of the decision.
#
# THE EXECUTION HALF (#8544): the marker alone was not enough. #8543's lane
# recorded the gap — ``backup_sweep.run_backup_sweep`` had exactly one
# production caller (the hosted app's ``POST /v1/internal/backups/sweep``), so
# a self-host deploy declared a target and produced no archive. #8544 adds the
# driver (``tortoise/selfhost_backup.py``), armed by the same resolved state
# below, so ``configured`` now means "this deployment runs a driver against a
# complete target". It still means "target DECLARED", never "copy exists": the
# signal cannot observe the driver's runs, and it says so.
OFF_BOX_CONFIGURED = "configured"
OFF_BOX_DECLINED = "declined"
OFF_BOX_ABSENT = "absent"

# The off-box TARGET vocabulary is the repo's existing backup env contract
# (``tortoise/backup_config.py``): the bucket is the target, the account/keys
# are its access, and ``TORTOISE_BACKUP_KEY`` is the key the archive is sealed
# with. It is an ALL-OR-NOTHING set — see ``off_box_backup_missing``.
#
# WHY ALL OF IT (and not "any one of the four R2 vars", the pre-#8544 rule):
# ``hosted_backup.R2Storage.__init__`` refuses a partial R2 config and
# ``encrypt_backup`` fail-closes without ``TORTOISE_BACKUP_KEY``, so a
# deployment holding SOME of the target cannot produce a restorable archive.
# Reporting it as "declared" recreates the exact defect #8544 names — a
# decided-looking state that yields no copy — one layer down, and it is the
# FALSE-POSITIVE polarity the A/B test calls category A (a wrong PASS on the
# surface that tells an operator whether they are backed up).
#
# ``BACKUP_SWEEP_ENABLED`` is deliberately NOT in this set: it is the HOSTED
# app's driver switch (``hosted_api`` reads it; the hosted cron calls the
# sweep), and nothing in the self-host lane ever consumed it — a self-host
# deployment flipping it was reported "declared" while nothing could run. The
# self-host driver is armed by this target set alone (``tortoise/selfhost_backup.py``).
_OFF_BOX_TARGET_ENVS = (
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
    "TORTOISE_BACKUP_KEY",
)
_OFF_BOX_DECLINE_ENV = "TORTOISE_OFFBOX_BACKUP_DECLINED"


def off_box_backup_missing(env: dict | None = None) -> list[str]:
    """Target vars the deployment has not set — empty means COMPLETE.

    Split out from the state resolver so the boot signal can name the exact
    omission (a "no target" message an operator cannot act on is how a partial
    config stays partial). Order follows ``_OFF_BOX_TARGET_ENVS`` so the list
    reads the same way every boot.
    """
    e = os.environ if env is None else env
    return [n for n in _OFF_BOX_TARGET_ENVS if not (e.get(n) or "").strip()]


def off_box_backup_state(env: dict | None = None) -> str:
    """Resolve the self-host off-box backup decision.

    Returns ``OFF_BOX_CONFIGURED`` when the deployment (or its env) declares a
    COMPLETE off-box target, ``OFF_BOX_DECLINED`` when it explicitly declines
    one, and ``OFF_BOX_ABSENT`` when neither is true — the state #8543 exists to
    make loud. A declared target wins over a decline flag so a half-switched
    deployment reports the target it is actually configured with (the flag is a
    boolean, so both-set is a config error, not a normal state).

    "Complete" is ALL of ``_OFF_BOX_TARGET_ENVS`` — a partial target is ABSENT
    because no restorable archive can be produced from it (see the comment
    above); the boot signal names the missing vars.

    ``env`` defaults to the process environment (whole mapping, no merge), so a
    caller — a test, or a preflight — can resolve a hypothetical decision
    without mutating the process.
    """
    e = os.environ if env is None else env

    if not off_box_backup_missing(e):
        return OFF_BOX_CONFIGURED
    if is_truthy(e.get(_OFF_BOX_DECLINE_ENV)):
        return OFF_BOX_DECLINED
    return OFF_BOX_ABSENT


def off_box_backup_signal(state: str | None = None,
                          missing: list[str] | None = None) -> str:
    """The one-line setup/startup signal for a resolved off-box state.

    The message never asserts a store MECHANISM (AOF/RDB): the resolver reads
    only the backup env vars, so it cannot observe the store, and the mechanism
    is INVERTED across the two self-host paths — embedded has AOF OFF by
    default (``TORTOISE_EMBEDDED_AOF``; RDB is the mechanism) while compose has
    AOF `everysec` on. A mode-specific claim here is the #101 incident shape
    (a deployment believed durable on a mechanism it did not have), so every
    branch instead SCOPES the local-copy claim to the store paths where it
    holds and never claims an off-box copy is present. The configured branch
    says what the #8544 driver does and that a declared target is not yet a
    copy, for the same reason (#8552 review).

    ``missing`` names the target vars absent from a PARTIAL config (from
    ``off_box_backup_missing``); the boot caller supplies it so a half-declared
    target is actionable rather than merely reported as "absent". ``None``
    keeps the message generic (the pure-function callers, and the tests).
    """
    state = off_box_backup_state() if state is None else state
    if state == OFF_BOX_CONFIGURED:
        return (
            "off-box backup target DECLARED and COMPLETE — the self-host backup "
            "driver runs on this daemon and writes a verified archive of this "
            "deployment's graph to that target, reporting every failed run "
            "loudly rather than skipping it. A declared target is still not a "
            "copy: it is a copy once a run reports one."
        )
    if state == OFF_BOX_DECLINED:
        return (
            "off-box backup EXPLICITLY DECLINED — this deployment produces no "
            "off-box copy, so durability rests on the store it points at: on the "
            "compose and embedded paths that is a SINGLE LOCAL COPY (a "
            "process-crash window at best; losing that volume or host is TOTAL "
            "LOSS)."
        )
    return (
        "NO off-box backup target declared and none declined — this deployment "
        "produces no off-box copy. On the compose and embedded paths the store "
        "is a SINGLE LOCAL COPY, so a lost volume or host is TOTAL LOSS; a "
        "remote store's durability is its vendor's, not one this deployment "
        "arranges. Declare the FULL target (all five of "
        f"{', '.join(_OFF_BOX_TARGET_ENVS)} — a partial target cannot produce "
        f"a restorable archive), or set {_OFF_BOX_DECLINE_ENV}=1 to decline "
        "explicitly."
        + (f" MISSING: {', '.join(missing)}." if missing else "")
    )


def emit_off_box_backup_signal(env: dict | None = None) -> str:
    """Emit the boot-time off-box backup signal; return the resolved state.

    Printed to stderr (the deploy ladder ``docker compose up`` shows) so the
    decision is visible in setup output, and logged so it reaches the container
    log aggregator. Returns the state so a caller can branch on it.
    """
    state = off_box_backup_state(env)
    message = off_box_backup_signal(state, missing=off_box_backup_missing(env))
    print(f"tortoise selfhost: {message}", file=sys.stderr)
    _logger.warning("selfhost off-box backup: %s", message)
    return state


# #8543: fire it at boot — the module is the daemon entry point for the image
# CMD (`uvicorn tortoise.selfhost:app`), which never passes through the CLI.
emit_off_box_backup_signal()

# #12926: state the two embedding switches the process actually resolved.
# Same seam and same reason as the line above: this module IS the boot of the
# self-host daemon, and the two switches read OPPOSITE ways when unset
# (`value_gate` ON, `embed_gate` OFF — see `tortoise/gate_visibility.py`), so an
# unstated EMBED switch silently keeps a vector on every row. Stated, never
# enforced here: the pre-merge refusal is `tools/embed_switch_gate.py`.
from tortoise.gate_visibility import report_effective_switches  # noqa: E402

report_effective_switches()

# #15905 Slice 1: detect the self-hoster's BYO-LLM provider and state it in one
# structured line (selected provider + model, or an actionable hint). NOT fired
# at module import: detection is bounded NETWORK I/O (one 1.5 s probe),
# so an importer / `importlib.reload` must not pay it or emit the boot line —
# it runs once at daemon startup in `_lifespan` (off the event loop). The
# signal never fails boot and never logs a secret value.
# ``selfhost_llm`` is a separate module so the probes stay out of this file's
# grep-gated import surface (no hosted/supabase machinery).

# #8497: arm the self-host deployment's per-graph JSONL REBUILD journal.
#
# Both self-host write doors derive it from TORTOISE_EVENT_LOG_BASE_DIR
# (mcp_auth._get_org_sdk for the MCP door, selfhost_api._sdk for REST) — but
# only the HOSTED lane's entrypoint.sh ever set that variable, so a shipped
# self-hosted instance was journal-less by construction: no record, nothing for
# `tortoise rebuild --dir` to replay, and §17.1's single-writer guard inert.
# Arming here (module import = daemon start, the shape the hosted entrypoint
# has) sets the deployment default from a PERSISTENT /data volume; it logs
# loudly and stays journal-less rather than pretending to record when the
# default cannot be written. The journal is the REBUILD source, never the
# durability mechanism (docs/durability-posture.md).
from tortoise.config import ensure_selfhost_event_log  # noqa: E402

_selfhost_journal = ensure_selfhost_event_log()
if _selfhost_journal:
    _logger.info(
        "selfhost journal armed: %s — derived = replay(journal) holds for the "
        "org_selfhost graph; durability is unchanged (the store's backup authorises)",
        _selfhost_journal,
    )

# #2203: this module is the daemon entry point for BOTH the docker image CMD
# (`uvicorn tortoise.selfhost:app`) and `python -m tortoise.selfhost` — neither
# funnels through tortoise.__main__.main(), so the daemon must install the
# terminating-signal guard itself. uvicorn replaces SIGTERM with its own
# graceful handler while serving, then restores THIS guard as the original
# disposition and re-raises the signal at the end of the drain — the guard's
# handler closes every live embedded redis-server child before the final
# death. SIGHUP is NOT handled by uvicorn, so a terminal/session death
# (SIGHUP) fires the guard immediately mid-service: the embedded server is
# closed under any live requests and the process dies — the desired
# semantics for a session-death orphan (prompt child teardown, not a
# graceful HTTP drain). See install_embedded_signal_cleanup. Idempotent;
# no-op when the platform lacks the signal or a host handler is installed.
from tortoise.embedded_lifecycle import (  # noqa: E402
    install_embedded_signal_cleanup,
)

install_embedded_signal_cleanup()

_ALLOWED_HOSTS = [o.split("//")[1].split("/")[0] for o in ALLOWED_ORIGINS if "//" in o]

mcp_http_app = create_http_app(
    allowed_origins=ALLOWED_ORIGINS,
    allowed_hosts=_ALLOWED_HOSTS,
    rate_limit=RATE_LIMIT,
    auth_mode=_auth_mode(),
    api_key=API_KEY,
    tool_group=TOOL_GROUP,
)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    # Starlette Mount does NOT run the mounted sub-app's lifespan — compose
    # explicitly (hosted_api._lifespan pattern) so the
    # StreamableHTTPSessionManager initializes (T1.2 pin).
    #
    # #2988: arm the liveness refresher here, so /health answers from in-memory
    # state immediately. The verdict is ``degraded`` ("probe in flight") until
    # the first refresh lands — up to the cold-start allowance on a large cold
    # graph (#3243), the very window a request-path probe would have spent
    # blocking. It is NOT "green from the first millisecond".
    # Each app instance starts from a CLEAN probe state — a probe worker wedged
    # during a previous instance (TestClient reuse, in-process reload) must not
    # survive into this one — and the cached probe connection is dropped for
    # the same reason (a stale handle from a previous target/DB). The task is
    # CREATED (not awaited) before the MCP lifespan, so it cannot delay the
    # bind (#2953's discipline; creating a task starts nothing).
    # Drop the cached connection before resetting the coordinator:
    # ``_probe_sdk_reset`` clears the cache before closing, so a probe starting
    # in between rebuilds rather than receiving a handle about to be closed.
    # ``hosted_api._lifespan`` resets its coordinators first. #4608 closed the
    # close/query residual on both surfaces: a handle a probe is still
    # querying is retired and closed by that probe's own release, never under
    # it.
    _probe_sdk_reset()
    _HEALTH_PROBE.reset()
    refresher = asyncio.get_running_loop().create_task(_health_probe_loop())
    # #15905 Slice 1: the BYO-LLM boot signal, run once per daemon START rather
    # than at module import (bounded network probes — an importer or reload must
    # not pay them). A BACKGROUND task on a worker thread: the probes (up to
    # ONE bounded 1.5 s probe) must not delay the bind, and fail-open — the
    # daemon serves even when no provider is found.
    from tortoise.selfhost_llm import emit_byo_llm_signal

    byo_llm_task = asyncio.get_running_loop().create_task(
        asyncio.to_thread(emit_byo_llm_signal)
    )
    # #8544: arm the off-box backup DRIVER when the setup decision is
    # CONFIGURED — the same resolved state the boot signal reports, so the two
    # cannot disagree about whether this deployment claims an off-box copy.
    # Imported LAZILY on purpose: the backup engine (``hosted_backup`` — the
    # dump/encrypt/R2 stack) must not be pulled into a daemon that declined an
    # off-box target, and the import stays out of this module's top-level
    # surface (the grep gate keeps hosted platform machinery out of it).
    offbox_driver = None
    if off_box_backup_state() == OFF_BOX_CONFIGURED:
        from tortoise.selfhost_backup import start_offbox_backup_driver

        offbox_driver = start_offbox_backup_driver()
    try:
        async with mcp_http_app.lifespan(mcp_http_app):
            yield
    finally:
        # Cancel + await: a bare cancel() leaves the task pending and the loop
        # prints "Task was destroyed but it is pending!" at teardown.
        # Cancellation is delivered at the task's next await, so this is prompt
        # even while a probe is in flight on its own daemon thread.
        refresher.cancel()
        with suppress(asyncio.CancelledError):
            await refresher
        # Same discipline for the BYO-LLM signal task: cancel + await so a
        # pending task is never destroyed at loop close (a running probe thread
        # is bounded and daemon-side, so the cancel settles promptly).
        byo_llm_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await byo_llm_task
        # Order matters only in that this runs at all: the backup thread is a
        # daemon, so a missed stop leaves it holding a graph handle past
        # interpreter teardown (the #2203 orphan class).
        if offbox_driver is not None:
            from tortoise.selfhost_backup import stop_offbox_backup_driver

            stop_offbox_backup_driver()


app = FastAPI(title="Tortoise Self-Host", version="0.1.0", lifespan=_lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/mcp", mcp_http_app)

# Self-host REST surface (#525) — registry-aligned /v1 endpoints.
from tortoise.selfhost_api import router as _rest_router  # noqa: E402

app.include_router(_rest_router)

# Rate limit the REST surface (code-review P2, #525): /mcp has its own limiter
# inside the sub-app; /v1/* needs the same protection (brute-force throttle on
# static keys). Reuse the MCP token-bucket middleware on the parent app.
from tortoise.mcp_auth import MCPRateLimitMiddleware  # noqa: E402

# Scope to /v1 only (code-review P2, #525): /mcp metadata GET, /health, and
# /docs must never be throttled (healthcheck false-negatives / host-protection
# interference). /v1 GETs are included (static-key brute-force surface).
app.add_middleware(
    MCPRateLimitMiddleware,
    max_per_minute=RATE_LIMIT,
    limit_get=True,
    paths_prefix=("/v1",),
)



@app.get("/health")
async def health():
    """Liveness — process up, DB verdict read from IN-MEMORY state.

    Never gates on the DB (cold-start discipline): a stopped FalkorDB flips
    status to "degraded" with db.ok=false instead of killing the process or
    500ing — visible immediately, no graph-touching request needed (#1381).

    #2988: this handler performs NO I/O, submits nothing to any pool, and never
    waits on a worker. It reads ONE in-memory value from
    ``_HEALTH_PROBE.snapshot()`` — the same single-flight coordinator the hosted
    /health uses — and returns. Nothing on the request path submits work to the
    loop's DEFAULT ThreadPoolExecutor (or to any pool), so a saturated executor,
    a black-holed DB, or a cold-starting large graph cannot delay this response
    by a microsecond. (``snapshot()`` may start up to one bounded single-flight
    probe daemon thread per read — its self-heal path, and it never waits on
    that thread: an idle coordinator's heal is gated on the refresh budget,
    while a WEDGED probe may be superseded, capped at ``PROBE_MAX_SUPERSEDES``.)
    Freshness comes from
    the background ``_health_probe_loop`` refresher.

    #3243: that decoupling is what lets the REFRESHER, which is off the request
    path, pass the projection cold-start allowance (``_probe_db``), so a
    reachable large graph is no longer reported degraded for a slow cold start
    while the gate stays fast.

    The response shape is unchanged for deploy/dashboard consumers:
    ``{"status", "service", "db"}``. It never 5xxes: a dead DB is "degraded".
    """
    try:
        # Pure in-memory view (no await, no submit, no lock held across I/O).
        db = _HEALTH_PROBE.snapshot()
    except Exception as exc:  # noqa: BLE001, RUF100 — liveness must answer, always
        db = {"ok": False, "latency_ms": 0.0, "error": str(exc)[:200]}
    return JSONResponse(
        {"status": "ok" if db.get("ok") else "degraded",
         "service": "tortoise-selfhost",
         "db": db}
    )


@app.get("/health/ready")
async def health_ready():
    """Readiness — DB reachable via the SAME path the engine uses.

    503 (not 500) when DB is down. Probes TortoiseSDK(namespace="selfhost")
    — exactly what the MCP tools resolve — so readiness reflects the engine's
    real DB (not a divergent default path). Exception details are logged
    server-side only (no internal info disclosure).
    """
    # #2988 — THE PROBE MUST NOT RUN ON THE EVENT LOOP. Building the SDK and
    # touching the DB is synchronous I/O: run inline, one stalled socket froze
    # every route in this process for as long as the socket waited, and
    # publish-selfhost.yml curls this endpoint on every publish. /health sidesteps
    # this class of hazard by removing its request-path probe outright (#2988);
    # this handler still probes and so must stay off-loop. Off-loop AND bounded,
    # so a black-holed DB is reported (503) rather than waited out.
    #
    # #3287 — off-loop is not enough: ``to_thread`` still used the loop's
    # SHARED default executor, so unrelated work could queue the probe past
    # ``_READY_PROBE_TIMEOUT_S`` and turn a healthy DB into a FALSE 503 —
    # blocking the publish that curls this endpoint. The probe now runs on its
    # own pool (_READY_PROBE_WORKER); the bound stays, so a genuinely
    # black-holed DB is still REPORTED rather than waited out. It is now the
    # ONLY pool this module owns — /health reads the coordinator's in-memory
    # snapshot (#2988) and hands off to nothing at all.
    def _probe() -> None:
        from tortoise.sdk import TortoiseSDK  # lazy — liveness stays cheap
        from tortoise.selfhost_api import selfhost_journal_path  # #8497 — same journal

        sdk = TortoiseSDK(namespace="selfhost",
                          event_log_path=selfhost_journal_path())
        _run_bounded(sdk._get_proj, _ready_probe_inner_bound_s())

    try:
        # Dedicated pool (#3287): queueing behind unrelated work turned this
        # endpoint into a FALSE 503 — a failing deploy gate for a healthy DB.
        await asyncio.wait_for(
            asyncio.wrap_future(_submit_probe(
                _probe_worker(_READY_PROBE_WORKER, _READY_PROBE_WORKERS), _probe)),
            timeout=_READY_PROBE_TIMEOUT_S,
        )
        return JSONResponse({"status": "ready"})
    except Exception as exc:  # noqa: BLE001, RUF100
        _logger.warning("health/ready failed: %s", exc)
        return JSONResponse({"status": "not_ready"}, status_code=503)


if __name__ == "__main__":
    # `python -m tortoise.selfhost` (T1.4 smoke invocation)
    import uvicorn

    # #2203: bound the graceful drain so `docker stop`'s 10s-then-SIGKILL
    # cannot preempt the termination teardown that closes the embedded
    # redis-server child: a long-lived MCP SSE stream would otherwise hold
    # the drain open until SIGKILL orphans the server (uvicorn re-raises
    # the signal into the #2203 guard at the end of the drain; atexit is
    # the interpreter-exit backstop).
    uvicorn.run(app, host=HOST, port=PORT, timeout_graceful_shutdown=5)
