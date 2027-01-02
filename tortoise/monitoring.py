"""GAP-09b #6996: Health checks + Prometheus metrics + cost tracking.

#7395: Auth-gated — requires Bearer token when TORTOISE_API_KEY is set.
Binds 127.0.0.1 by default (not 0.0.0.0).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import datetime
import json
import logging
import math
import os
import queue
import socket
import socketserver
import sys
import threading
import time
import traceback
from collections import OrderedDict, deque
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from typing import Any

from prometheus_client import REGISTRY, Counter, Gauge, Histogram, generate_latest

# #9494: the loaded-module snapshot. Imported HERE (not lazily) because the
# observation must be taken when the process is still young — this module is
# imported by every serving entrypoint (mcp_server, hosted_api, serve_health),
# so the baseline covers the graph they serve. It imports nothing from tortoise,
# so it cannot participate in an import cycle.
from . import code_freshness as _code_freshness
from .env_truthy import is_truthy  # #4097: the declared truthy contract

logger = logging.getLogger(__name__)

# Auth functions imported lazily (in _Handler.do_GET) to avoid
# triggering TORTOISE_SECRET_PEPPER requirement at module import time (#67).

_start = time.monotonic()
_last_ingest: float | None = None

#: Instant (``time.time()``) of the last record write this process COMMITTED, or
#: ``None`` if it has never committed one. Read through
#: :func:`record_last_write_at`; see ``RECORD_WRITE_APPLIED_COUNT`` for why the
#: positive channel needs a second field and not just a count.
_last_record_write_at: float | None = None
_sdk = None  # set by register()

# Per-ATTEMPT bound on the deep DB probe (#1384): a stopped FalkorDB (incident
# #1381 — NXDOMAIN with /health staying ok) must flip /health to degraded
# within a sub-second-to-1.5s window, never hang the handler. This bounds ONE
# attempt. The #1565 retry does NOT take a SECOND bound of this size — it
# rides the REMAINDER of the caller's one deadline (see ``probe_db``), so the
# platform liveness shape's real total is ~``PROBE_TIMEOUT``. The #3143
# explicit-allowance shape's total depends on WHO acquires the SDK: an
# ``acquire=`` caller (selfhost's refresher) pays
# ``PROBE_SDK_ACQUISITION_BUDGET + setup_timeout + PROBE_TIMEOUT`` (23.5s at
# the shipped defaults), while an ``sdk=`` caller (the MCP ``tortoise_health``
# tool) pays ``setup_timeout + PROBE_TIMEOUT`` — 21.5s UNCLAMPED, which is the
# knob's CEILING and not the spend: #10749 clamps this caller's ``setup_timeout``
# to ``mcp_server._health_setup_allowance(remaining)`` (3.5s at a full 10.0s
# transport bound), so the phase is 3.5 + 1.5 = **5.0s** over MCP. NEITHER is bounded
# by ``PROBE_HARD_TIMEOUT``. ``PROBE_DB_TOTAL_TIMEOUT`` (2 x this + the retry
# delay) survives ONLY as the loose outer-alignment figure for the platform
# plane — an over-estimate of this shape, not its exact total. Quoting the
# per-attempt figure as the total is the trap that produced an inverted
# coordinator ordering in the #2850/#2988 merge.
PROBE_TIMEOUT = 1.5

# #3143: the probe has TWO phases and only the second is a reachability signal.
#
#   (1) projection cold-start — ``sdk._get_proj()``: connect + the FalkorDB
#       version probe + ``_ensure_indexes()``. That is ~28 sequential round
#       trips, and when an index is missing it BUILDS the index over the whole
#       graph — cost that scales with graph size and server load. It is paid in
#       full on every call that starts from a fresh SDK, which is exactly what
#       mcp_server.tortoise_health does (request-scoped team SDK per call).
#   (2) the ``RETURN 1`` reachability query — sub-millisecond.
#
# Bounding (1)+(2) with PROBE_TIMEOUT made a large, fully-reachable graph time
# out during SETUP and report ``graph_size=0`` with, pre-#3683,
# ``status=degraded`` — the onboarding gate lie (#2202's symptom class).
# #3683 corrected the status: an exhausted SETUP budget never reached the
# reachability query, so the probe is UNOBSERVED and ``metrics()`` reports
# ``unknown``, never ``degraded``. This is
# the default cold-start allowance. It is opt-in, because it deepens the total
# to ``setup_timeout + PROBE_TIMEOUT``: only a caller that can afford it may
# pass it.
#
# WHO MAY SPEND IT — the deciding line is whether the probe IS the request's
# answer, not request-path vs background (#2988/#3243):
#   * the on-demand MCP health tool passes it: the probe IS the answer (its only
#     job is "is the served graph reachable?"), so the deep budget is correct;
#   * NEVER a request-path liveness GATE (a `/health` handler that probes
#     inline) — there the fast <1.5 s degrade contract must hold;
#   * a BACKGROUND liveness REFRESHER passes it. The selfhost ``/health``
#     coordinator does (#2988): its request path reads an in-memory snapshot and
#     cannot be slowed by the allowance, so the deep budget buys a correct
#     verdict for a cold large graph at zero gate latency (#3243);
#   * a REQUEST-PATH liveness probe must NOT. The standalone ``serve_health``
#     ``/health`` handler keeps ``setup_timeout=None``, because there the
#     allowance *is* a slower gate — exactly the trade #3243's notes forbid.
#     The same reasoning keeps the hosted ``/health/ready`` coordinator on the
#     tight bound, since its request path waits on the verdict.
#
# The selfhost liveness coordinator is currently the ONLY background spender
# of this allowance. The hosted ``/health`` coordinator (``hosted_api.
# _HEALTH_PROBE``) also reads in-memory, but deliberately keeps
# ``setup_timeout=None``/``DB_PROBE_HARD_TIMEOUT``: its probe reuses ONE cached
# connection (``hosted_api._probe_sdk``), so the cold start is paid at most once
# and its tight bound is already coherent — extending the allowance there is a
# separate decision owned by the hosted health lineage (#3070/#3062), not a
# consequence of this rule. Do not "fix" it by analogy.
# Both phases stay bounded (the worker is
# abandoned on overrun); the caller is never blocked past its budget.
PROBE_SETUP_TIMEOUT = 20.0

#: Accepted range for the operator override. Out-of-range values are rejected
#: in favour of the default (with a warning), never clamped and never honoured:
#:
#: * below ``PROBE_TIMEOUT`` the allowance is TIGHTER than the platform
#:   liveness gate's own cold-start budget: a cold-start the platform gate
#:   would have covered now fails, reproducing #3143's false-degrade. The tool
#:   is not uniformly stricter — an explicit allowance also buys the query a
#:   fresh ``PROBE_TIMEOUT``, so the query phase can be MORE permissive than
#:   ``/health``'s shared budget — but that compensation is not a reason to
#:   accept the value: the cold-start bound is the one this knob exists to set,
#:   so a value below the gate's own budget is a misconfiguration, not a tuning.
#: * above the max, a typo (``3000``) would pin an on-demand tool call for tens
#:   of minutes.
#:
#: Both bounds are inclusive. ``1.5`` is accepted because it IS the gate's own
#: setup budget — but it is the FLOOR, not a safe value for a large graph: the
#: #3143 shape (a cold-start over 1.5s) still times out there. And the explicit
#: form always hands the query its own fresh ``PROBE_TIMEOUT``, so the total is
#: ``setup_timeout + PROBE_TIMEOUT`` — never ``/health``'s single shared budget.
PROBE_SETUP_TIMEOUT_MIN = PROBE_TIMEOUT
PROBE_SETUP_TIMEOUT_MAX = 300.0


def probe_setup_timeout() -> float:
    """Resolve the #3143 cold-start allowance — an UPPER BOUND, not what the caller may spend.

    ⛔ ABOVE ``bound − reserve`` THIS IS A CEILING, NOT THE SPEND (#10749). The tool runs inside
    ``mcp_auth._TRANSPORT_WAIT_BOUND_S`` (10.0 s) and spends
    ``max(0.0, min(this, remaining − 6.5))`` where ``remaining`` is what is left of that deadline
    when the handler starts (``mcp_server._health_setup_allowance``) — so at most **3.5 s** on a
    fresh dispatch (the shipped knob is 20.0 s), and 0.0 once ~3.5 s of the dispatch is gone.
    Raising the knob past that ceiling cannot widen the MCP tool's window, and it is NOT the remedy
    for a rising ``health_setup_clamped`` on a clamped dispatch: there the transport bound is the
    constraint, so a larger knob buys nothing (fresh review, round 4 P3 — the earlier phrasing "NO
    seam-served call ever receives the value returned here" was FALSE for a legal low knob).
    ⛔ That is ONE of that counter's CAUSES, never all of them (fresh review of the final head, P2;
    and a re-review found a fourth): it cannot separate "the clamp cost the observation" from "the
    store was too cold for even the unclamped 20.0 s" from "the dispatch had already spent more than
    ``bound − reserve`` so the probe was granted ZERO seconds". None of those is fixed by a larger
    KNOB — see ``record_health_setup_clamp``, which enumerates all four with their remedies.

    ⛔ And BELOW the ceiling the knob IS the spend, so raising it does help — ON A DISPATCH WHOSE
    DEADLINE STILL LEAVES ``knob + reserve``. Configured under ``bound − reserve`` (the documented
    minimum is 1.5 s) such a call receives the knob verbatim and no clamp marker fires; the SAME
    configuration on a dispatch that has already burned 3.8 s of its bound (the shape #10749
    measured on the deployed process) still clamps to 0.0 and marks it. The deadline decides what
    is left under the ceiling — which is why the whole
    ``[PROBE_SETUP_TIMEOUT_MIN, PROBE_SETUP_TIMEOUT_MAX]`` range stays accepted, and why the knob
    still governs the OFF-request-path selfhost refresher at its full range (#2988/#3243; see
    ``PROBE_SETUP_TIMEOUT`` for the request-path-vs-background rule). A large/cold graph that needs
    more than the ceiling gets ``status="unknown"`` with ``setup_timeout_clamped: true`` rather
    than a truthful deep report; restoring that is #12481, whose candidate shapes include serving the
    deep probe from a background refresher — which may need no MCP-surface change at all.

    Read at CALL time, not import time, for two reasons:

    * ``mcp_server._load_dotenv()`` runs AFTER ``tortoise.monitoring`` is
      imported (monitoring is imported at ``tortoise.sdk`` module scope), so an
      import-time read would silently ignore ``TORTOISE_PROBE_SETUP_TIMEOUT``
      set in the repo-root ``.env`` — the very surface ``.env.example``
      documents the knob on.
    * A malformed value must never brick ``import tortoise.sdk`` (and with it
      the CLI, MCP server and daemon). Blank/unset SILENTLY uses the default
      (the shipped ``.env.example`` line is blank-valued, so warning on it
      would warn on every default deployment); non-numeric, non-finite and
      out-of-range values fall back to the default WITH a warning — the repo's
      existing tolerant env convention (``rerank._env_float``).
      The accepted range is ``[PROBE_SETUP_TIMEOUT_MIN, PROBE_SETUP_TIMEOUT_MAX]``
      — see the constants above for why sub-PROBE_TIMEOUT values are rejected
      rather than honoured.
    """
    raw = (os.environ.get("TORTOISE_PROBE_SETUP_TIMEOUT") or "").strip()
    if not raw:
        return PROBE_SETUP_TIMEOUT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("TORTOISE_PROBE_SETUP_TIMEOUT=%r is not a number — "
                       "using %ss", raw, PROBE_SETUP_TIMEOUT)
        return PROBE_SETUP_TIMEOUT
    if not math.isfinite(value) or not (
            PROBE_SETUP_TIMEOUT_MIN <= value <= PROBE_SETUP_TIMEOUT_MAX):
        logger.warning("TORTOISE_PROBE_SETUP_TIMEOUT=%r is outside "
                       "[%s, %s] — using %ss", raw, PROBE_SETUP_TIMEOUT_MIN,
                       PROBE_SETUP_TIMEOUT_MAX, PROBE_SETUP_TIMEOUT)
        return PROBE_SETUP_TIMEOUT
    return value

# ── #2850 (P0 liveness/readiness decouple) ────────────────────────────────
#
# Incident: 2026-09-10, api.premiselabs.co unreachable ~35 min. Fly logged
# "[PR01] no known healthy instances", CHECKS 0/1, while the process was idle
# (/proc/loadavg 0.05) and 127.0.0.1:8000/health answered ok. The public
# route died because Fly's http_check (targeting /health) could no longer be
# served in time.
#
# The two structural hazards this module now removes:
#   1. `_probe_once` built a NEW ThreadPoolExecutor per probe and abandoned
#      its worker with `shutdown(wait=False)` on timeout. A black-holed
#      FalkorDB (connect never returns) leaked one OS thread PER probe — the
#      repro in tests/test_monitoring.py shows +10 threads for 10 hung calls.
#   2. The /health handler rode the SHARED asyncio default executor
#      (`asyncio.to_thread`). Every stalled DB call on the request path holds
#      a worker for the redis socket timeout (5s connect + 10s read); once
#      enough were occupied, /health queued behind them and blew the 15s.
#
# `PROBE_STALE_AFTER` is when an in-flight probe is presumed wedged and its
# last good result must stop being reported as live. `PROBE_HARD_TIMEOUT` —
# the ``HealthProbe`` constructor DEFAULT — is defined below next to
# ``PROBE_DB_TOTAL_TIMEOUT``, because the default is DERIVED from that loose
# outer-alignment over-estimate of the DB probes' platform-shape total rather
# than chosen independently (the pre-#2988 2.0s literal sat below the 3.1s
# total — see PROBE_HARD_TIMEOUT).
# Deriving it lifts the default above the part of the inner path that IS
# statically bound. Since #3446 that part is the WHOLE DB probe path: the SDK
# acquisition is an enforced phase too (``probe_db(acquire=…)``), so for a
# caller that hands its acquisition in, the outer>inner ordering IS provable as
# an inequality between enforced deadlines — see the guarantee summary at
# ``PROBE_MAX_SUPERSEDES`` for exactly what that does and does not cover.
# ``PROBE_STALE_AFTER`` itself is about freshness, not bounds.
PROBE_STALE_AFTER = 30.0
# A wedged probe worker may be superseded at most this many times per WEDGE
# EPISODE — enough to notice a genuine recovery. NOT a process-lifetime cap:
# ``HealthProbe._run`` resets the counter to 0 on any live completion (a
# completion proves the wedge cleared), so a backend that wedges, recovers and
# wedges again can strand up to this many threads per episode, without limit
# over the process lifetime.
#
# WHAT THIS DESIGN ACTUALLY GUARANTEES — stated ONCE here; everything else
# cross-references it rather than restating it:
#   (a) the outer COORDINATOR bound caps how long the event loop / a readiness
#       verdict WAITS. This is the load-bearing property, and it holds.
#   (b) each coordinator is SINGLE-FLIGHT for its CALLERS: concurrent
#       run()/snapshot() calls JOIN the one in-flight probe instead of
#       starting their own. The SOLE way a second probe starts is an explicit
#       SUPERSEDE of a wedged one, capped by (d) — so "at most one probe runs
#       at a time" is FALSE while a wedge is being superseded (verified: 2-3
#       probes run concurrently during successive supersedes).
#   (c) a worker that outlives the outer bound is STRANDED only until its
#       underlying call returns on its own. Its own socket timeouts / retry
#       exhaustion bound that IN PRACTICE, not by design.
#   (d) ``PROBE_MAX_SUPERSEDES`` caps supersede STARTS per wedge episode (the
#       counter resets on any live completion). It does NOT bound how many
#       threads are stranded SIMULTANEOUSLY: a completion resets the counter
#       but does not un-strand workers already abandoned, so they accumulate
#       across episodes until each one's underlying call returns per (c). Nor
#       is it a process-lifetime cap.
#
# The DB-PLANE INNER PATH is now a SUM OF ENFORCED DEADLINES (#3446), so the
# layered timeout above it is an inequality between quantities the code
# actually imposes rather than an approximation of a worst case:
#
#   * SDK acquisition — ``probe_db(acquire=…)`` bounds the phase at
#     ``PROBE_SDK_ACQUISITION_BUDGET`` on the shared probe worker;
#   * projection cold start — ``setup_timeout`` (``_probe_once``);
#   * ``RETURN 1`` reachability query, plus the one #1565 retry riding the
#     remainder — the caller's single ``timeout``.
#
# ``PROBE_HARD_TIMEOUT`` (and therefore ``hosted_api.DB_PROBE_HARD_TIMEOUT``)
# is DERIVED strictly above the sum of those enforced terms for the PLATFORM
# liveness shape (``setup_timeout is None``), whose enforced total is
# ``PROBE_SDK_ACQUISITION_BUDGET + PROBE_TIMEOUT``; ``PROBE_DB_TOTAL_TIMEOUT``
# is only a loose OVER-ESTIMATE of that shape's total (see its definition). For
# a caller in that shape that hands its acquisition in, the ordering is now
# PROVABLE — and it is pinned by tests that recompute both sides, so the
# CONSTANTS cannot re-stale into prose.
#
# ⛔ ``PROBE_HARD_TIMEOUT`` does NOT cover the #3143 EXPLICIT-ALLOWANCE shape
# (``setup_timeout`` given). That shape's enforced total is
# ``setup_timeout + PROBE_TIMEOUT`` for an ``sdk=`` caller such as the MCP
# ``tortoise_health`` tool — 21.5s as the unclamped ceiling, but **5.0s** on a
# seam-served dispatch (3.5s clamped allowance + 1.5s, #10749) — and
# ``PROBE_SDK_ACQUISITION_BUDGET +`` that (23.5s) for an ``acquire=`` caller
# such as ``selfhost._probe_db`` — several times this constant either way. A
# coordinator over the ``acquire=`` form must derive its OWN bound that way
# (``selfhost._liveness_probe_hard_timeout`` does); sizing one by the platform
# default would sit ~18s BELOW its probe's total, which is exactly the
# inverted-ordering defect of the #2850/#2988 merge. Do not read the
# derivation below as covering "each caller's shape".
#
# ...and it does not cover the phase SET: the sum is over the acquisition, the
# projection setup and the reachability query. That set is declared in
# ``_PROBE_ENFORCED_PHASES``, and a test COUNTS the bounded waits ``probe_db``
# submits to ``_probe_worker`` on its non-retrying SUCCESSFUL path — so a FOURTH
# phase that bounds its wait there is caught instead of silently turning this
# derivation into an under-estimate. A phase bounded somewhere ELSE, or
# reachable only on a branch that test does not exercise, is still invisible:
# add it to this derivation by hand.
#
# WHAT IS STILL NOT PROVABLE — stated here so nobody re-derives a "proof" from
# the paragraph above:
#   * A phase that overruns its ENFORCED deadline is ABANDONED, not cancelled
#     (CPython #87185; ``asyncio.wait_for`` cancels the awaitable, not the
#     thread). The WAIT is bounded; the WORKER is not. That is guarantee (c) —
#     stranding — and it is the standing residual, not a bug in the sum.
#   * ``probe_db`` only enforces an acquisition deadline when its caller passes
#     ``acquire=``. A caller that acquires the SDK itself (``metrics()`` / the
#     MCP health tool) still owns that phase's cost.
#   * The CONTROL plane's request is NOT bounded by construction: httpx's
#     ``read`` timeout applies PER READ OPERATION, so a slowly-dribbling server
#     can outlive the sum of the phases (a reviewer measured a response
#     surviving 5.3x the configured ``read`` phase). ``CONTROL_PLANE_HARD_TIMEOUT``
#     remains a safety net over an unenforceable request bound.
#   * On the EMBEDDED lane the enforced deadline is a bound on the PHASE, not a
#     small static ceiling on its interior: ``TortoiseSDK.__init__`` runs the
#     unbounded cross-process ``_probe_embedded_busy`` liveness probe
#     (``tortoise/sdk.py``) and ``_make_sdk``'s anchor connects EAGERLY and runs
#     real queries. #3350 capped the redis retry MULTIPLIER at
#     ``1 + projection._EMBEDDED_RETRY_COUNT`` (ONE retry, NOT this client's
#     own multi-retry default — the figure that used to sit here, "10 retries /
#     ~26.8s", described the upstream library's default rather than this repo's
#     pinned one and is retired with it), so the stale figure is gone; what
#     remains is that the per-operation multiplier is now known.
#     ``(1 + _EMBEDDED_RETRY_COUNT) * socket_timeout + backoff``, and the NUMBER
#     of sequential operations in the prefix is graph-size dependent. Bounding
#     the phase from outside is what stops that interior from becoming a
#     WHOLE-probe unbounded phase.
PROBE_MAX_SUPERSEDES = 4
PROBE_POLL_INTERVAL = 0.02

#: Name of the single bounded daemon thread a ``HealthProbe`` starts for its
#: probe (``_start_locked``). Defined once so callers/tests that must tell the
#: background refresher's own worker apart from a request-path invocation can
#: compare a symbol instead of re-typing the literal — if the literal drifts,
#: such a check silently misclassifies the refresher.
HEALTH_PROBE_THREAD_NAME = "tortoise-health-probe"

# #1565: ONE bounded retry on a TRANSIENT connect failure only (an embedded
# redislite server momentarily starting / momentarily unreachable under
# parallel-suite load). The 100ms delay covers a server mid-startup; a REAL
# outage (NXDOMAIN, stopped FalkorDB) fails the retry identically and still
# reports degraded ~0.1s later — the retry never masks a persistent failure.
PROBE_RETRY_DELAY = 0.1

#: Prefix of ``_probe_once``'s synthesized SETUP-phase timeout. ``probe_db``
#: matches it to tell a retry that never reached the reachability query (its
#: remaining slice of the deadline could not redo the cold-start) from one
#: that reached (and failed at) the query: only the latter's error may replace
#: the FIRST attempt's real error (#3143 review).
#:
#: ⚠️ The spelling is a PHASE marker, not the verdict (#3683). A setup timeout
#: still returns ``ok=False`` from ``probe_db``, but ``probe_db`` ALSO returns
#: ``observed`` (``_probe_once``'s 4th value) and ``metrics()`` routes on THAT:
#: a budget-exhausted setup timeout is an unobserved probe and reports the
#: documented ``status="unknown"`` (+ ``graph_size=0``, the setup error kept),
#: NOT ``degraded`` — "degraded" is reserved for an OBSERVED failure. So the
#: separate spelling no longer implies a verdict the caller cannot tell apart
#: from a real unreachability; the machine-readable discriminator is
#: ``db["observed"]``. (A callable that RAISED keeps ``observed=True`` even
#: though its error may be spelled with this same synthesized prefix.)
_PROBE_SETUP_TIMEOUT_MSG = "probe setup timeout after "

#: Prefix of ``probe_db``'s synthesized SDK-ACQUISITION-phase timeout (#3446).
#: A THIRD spelling, for the third phase: the acquisition is neither the
#: projection cold start nor the reachability query, so collapsing it into
#: either would misattribute the fault. The fault's STATUS is the #3683 shape,
#: not this text: an acquisition that produced no handle never reached the
#: reachability query, so ``probe_db`` returns ``observed=False`` — except when
#: the acquisition callable itself RAISED, which ``_acquire_on_probe_worker``
#: reports as observed (the same rule ``_probe_once`` applies). The bit is
#: reported for return-shape consistency; today's consumers of the
#: ``acquire=`` shape (the two coordinators' ``_probe_db``) read only ``ok``.
_PROBE_ACQUISITION_TIMEOUT_MSG = "probe sdk acquisition timeout after "

#: Prefix for the ``probe_db`` case where the acquisition was SUBMITTED but
#: never picked up by the shared worker within its budget (#3446 review; the
#: queued-not-slow discrimination PR #3217 mandated for the query phase). It
#: deliberately does NOT say "acquisition timeout": nothing about the
#: acquisition itself was slow, and naming it would misattribute a busy slot to
#: the SDK lookup. Same return shape as the acquisition timeout — ``ok=False``
#: with ``observed=False`` (#3683) — so this is attribution only: a
#: never-started acquisition is "could not tell", not an observed DB failure.
_PROBE_ACQUISITION_QUEUED_MSG = (
    "probe sdk acquisition did not start within ")

#: A LOOSE outer-alignment bound for :func:`probe_db`'s PLATFORM liveness
#: shape (no explicit ``setup_timeout``): the figure a DB-plane coordinator is
#: sized ABOVE. It is deliberately an OVER-ESTIMATE, not the function's exact
#: total — since #3143 the #1565 retry rides the REMAINDER of the caller's
#: single deadline (``total_budget - elapsed - PROBE_RETRY_DELAY``) instead of
#: taking a second ``PROBE_TIMEOUT``, so the platform shape's real total is
#: ~``PROBE_TIMEOUT`` and this 2 x ``PROBE_TIMEOUT`` + delay figure sits
#: comfortably above it. It does NOT bound the #3143 explicit-allowance (MCP)
#: shape, whose total is ``setup_timeout + PROBE_TIMEOUT`` — that caller has no
#: coordinator above it, the tool IS the outermost caller. Reading only
#: ``PROBE_TIMEOUT`` as the platform total is the trap that produced an
#: inverted ordering in the #2850/#2988 merge: a 2.0s coordinator bound looked
#: safely above a "1.5s" inner bound while sitting below the then-real 3.1s
#: total. It does NOT cover the wrapper's SDK-acquisition prefix either (see
#: ``PROBE_SDK_ACQUISITION_BUDGET`` and the guarantee summary at
#: ``PROBE_MAX_SUPERSEDES``). Derive it rather than restating it.
PROBE_DB_TOTAL_TIMEOUT = 2 * PROBE_TIMEOUT + PROBE_RETRY_DELAY

#: #2850/#2988: the CONNECT leg of acquiring an SDK before :func:`probe_db`
#: can run — the redis client's DEFAULT ``socket_connect_timeout``, i.e.
#: ``projection._DB_CONNECT_TIMEOUT_DEFAULT`` (2.0s, the ``connect`` leg of
#: ``projection._socket_timeouts()``). A test pins this literal to that
#: default so the two cannot drift silently.
#:
#: #3446: since ``probe_db`` grew its ``acquire=`` seam this is not just a
#: nominal charge — it is the ENFORCED deadline of the SDK-acquisition PHASE
#: (the wait on the shared probe worker, exactly as ``_probe_once`` bounds its
#: own two phases). That is what makes the layered-timeout derivation sound:
#: the outer coordinator bound was always DERIVED by summing this figure into
#: the inner total, but the phase it named ran on the coordinator's own thread
#: with nothing bounding it, so the sum mixed an enforced term with an
#: unbounded one and the ordering could not be proven.
#:
#: ⚠️ It bounds the PHASE (the wait), NOT the acquisition's INTERIOR, and must
#: not be read as a ceiling on the latter:
#:   * URI mode (``TORTOISE_DB_URI`` set — the hosted steady state):
#:     ``_make_sdk(namespace=None)`` returns an SDK whose projection is LAZY,
#:     so the prefix is ~free and the connect happens INSIDE ``probe_db``'s
#:     own per-attempt worker bound. The 2.0s budget is then pure headroom.
#:   * EMBEDDED mode: the anchor path connects EAGERLY and runs real queries
#:     (auto-health-recover, version probe, index creation) bounded by the
#:     redis READ timeout — 10s by default and clampable to 60s via
#:     ``TORTOISE_FALKORDB_SOCKET_TIMEOUT_S`` — and ``TortoiseSDK.__init__``
#:     runs the unbounded cross-process ``_probe_embedded_busy`` liveness
#:     probe first. #3350 capped the retry MULTIPLIER at
#:     ``1 + projection._EMBEDDED_RETRY_COUNT`` (ONE retry, not this client's
#:     own multi-retry default — see ``projection._embedded_retry()`` for the
#:     one that is actually installed; do NOT restate an upstream default
#:     number here, the pin is version-dependent), so the per-OPERATION ceiling is
#:     ``(1 + _EMBEDDED_RETRY_COUNT) * socket_timeout + backoff`` — but the
#:     number of sequential operations is graph-size dependent, so the prefix
#:     has no small static ceiling of its own. An embedded acquisition that
#:     cannot finish inside this deadline is REPORTED as a failed probe phase
#:     (and its worker abandoned, never cancelled) instead of outlasting the
#:     coordinator. See the guarantee summary at ``PROBE_MAX_SUPERSEDES``.
#:
#: The env override ``TORTOISE_FALKORDB_CONNECT_TIMEOUT_S`` can also raise the
#: connect leg itself (clamped at ``projection._DB_TIMEOUT_MAX_S`` = 60s), so
#: even the leg this constant models is only bounded at the DEFAULT setting.
#:
#: ⚠️ WHAT 2.0 s ACTUALLY BUNDLES NOW (#3446 review): the value was sized for
#: the CONNECT leg, and it is now the ENFORCED deadline of the WHOLE phase,
#: whose embedded interior is one to two orders of magnitude larger (above). On
#: the embedded lane this deadline therefore binds on essentially every COLD
#: acquisition rather than occasionally. That is accepted deliberately — the
#: platform outer bound already charged this figure for this phase before the
#: phase was enforced, and a bound that never binds is not a bound — but it is
#: a PHASE deadline, NOT a model of the phase's cost, so do not read the two as
#: interchangeable. Two consequences worth stating rather than discovering:
#:   * unlike the sibling projection budget (``probe_setup_timeout()``, env-
#:     settable via ``TORTOISE_PROBE_SETUP_TIMEOUT``) this figure has NO
#:     operator override;
#:   * raising ``TORTOISE_FALKORDB_CONNECT_TIMEOUT_S`` above 2.0 s makes a
#:     slow-but-LEGITIMATE connect GUARANTEED to be reported as a failed phase.
#:     The two knobs are not mutually consistent today; that is a known
#:     residual, not an intended interaction.
PROBE_SDK_ACQUISITION_BUDGET = 2.0

#: The phases ``probe_db`` puts an ENFORCED deadline on, in ENTRY order
#: (#3446). This exists so the derivation above is checked against CODE rather
#: than against prose: the outer bound is a sum over a phase SET, and a set
#: that lives only in a comment cannot make a fourth phase fail anything.
#: ``probe_db`` records the phases it SET OUT to enforce in
#: ``_PROBE_LAST_PHASES`` (an early return can over-report the query), AND
#: ``tests/test_monitoring.py`` counts the bounded waits it submits to
#: ``_probe_worker`` on ONE non-retrying successful call, asserting that count
#: equals ``len()`` of this tuple. The COUNT is the load-bearing half: a fourth
#: phase that bounds its wait on the shared probe worker ON THAT PATH raises the
#: submission count and REDS that test, whether or not anyone remembered to
#: append its name here. SCOPE, stated so this is not read as a blanket
#: guarantee: a fourth phase bounded on the shared worker but reachable ONLY on
#: another branch (the retry, or a ``setup_timeout``-gated path) does not move
#: that count, so it must still be added to the derivation by hand.
_PROBE_ENFORCED_PHASES = ("sdk_acquisition", "projection_setup",
                          "reachability_query")

#: Phases the most recent ``probe_db`` call SET OUT to enforce IN THIS PROCESS
#: (the query phase is recorded even on a pre-query early return, so this is an
#: upper bound; the submission COUNT in tests is the load-bearing check) — read
#: only by tests. NOTE this is SELF-REPORTED: on its own it cannot catch a
#: phase whose author forgot to record it here — the submission COUNT in
#: ``tests/test_monitoring.py`` is what does that. Written once per call, never
#: read by production code, so it cannot affect a verdict; a tuple so a reader
#: cannot mutate it in place.
_PROBE_LAST_PHASES: tuple[str, ...] = ()

#: Safety margin so a DB coordinator's outer bound sits STRICTLY above the
#: loose outer-alignment figure (``PROBE_DB_TOTAL_TIMEOUT``), NOT the probes'
#: exact inner total. A bound EXACTLY equal to that figure is still
#: a race — the worker's own timeout and the coordinator's deadline fire at
#: the same instant — and after the inner bound fires the worker still needs a
#: moment to store and notify its result. 0.5s is ~25x ``PROBE_POLL_INTERVAL``
#: and ample for scheduler jitter on a loaded box. Since #3446 ONE of the two
#: terms it sits above is an ENFORCED deadline (the acquisition phase); the
#: other (``PROBE_DB_TOTAL_TIMEOUT``) is STILL deliberately a loose
#: OVER-ESTIMATE that nothing enforces — which is exactly why this margin sits
#: above the loose figure rather than above the probe's exact total. The
#: inequality is therefore real but not tight: the residual is stranding (a
#: phase that overruns is abandoned, not cancelled), see the guarantee summary
#: at ``PROBE_MAX_SUPERSEDES``.
PROBE_DB_BOUND_MARGIN_S = 0.5

#: The ``HealthProbe`` constructor DEFAULT — a safety net for any future
#: ``HealthProbe(fn)`` that omits ``timeout``. It is DERIVED from
#: ``PROBE_DB_TOTAL_TIMEOUT`` — the loose outer-alignment figure for the
#: PLATFORM liveness shape, deliberately an OVER-ESTIMATE of that shape's real
#: ~``PROBE_TIMEOUT`` total (see its definition), NOT the probes' exact inner
#: total — PLUS the acquisition budget PLUS a strict-above margin, and NOT the
#: bare ``PROBE_TIMEOUT`` (1.5s). The pre-#2988 literal was 2.0s: it LOOKED
#: safely above a "1.5s" inner bound while actually sitting below the
#: THEN-REAL ~3.1s total (the #1565 retry still took a second ``PROBE_TIMEOUT``
#: before #3143 made it ride the remainder), so any
#: ``HealthProbe(lambda: _probe_db())`` built without an explicit timeout was
#: stranded a worker thread on every timeout (CPython #87185 —
#: ``asyncio.wait_for`` cancels the awaitable, not the thread).
#:
#: What this does and does not buy: it lifts the default above the SUM OF
#: ENFORCED inner deadlines (#3446) — the acquisition phase's and
#: ``probe_db``'s own — so the inner bound normally fires first AND the
#: ordering is now provable for a caller that hands ``probe_db`` its
#: acquisition via ``acquire=``. It still does not bound the acquisition's
#: interior, and the env override can raise the connect leg (see
#: ``PROBE_SDK_ACQUISITION_BUDGET`` and the guarantee summary at
#: ``PROBE_MAX_SUPERSEDES``).
#:
#: Note this constant is now used as a real bound by NO production
#: coordinator: every hosted coordinator (``_HEALTH_PROBE`` / ``_READY_PROBE``
#: / ``_CONTROL_PLANE_PROBE``) passes ``timeout=`` explicitly. It is DERIVED
#: rather than restated so a ``PROBE_TIMEOUT`` change propagates, and
#: ``hosted_api.DB_PROBE_HARD_TIMEOUT`` aliases it (single source of truth for
#: the DB plane).
PROBE_HARD_TIMEOUT = (PROBE_DB_TOTAL_TIMEOUT + PROBE_SDK_ACQUISITION_BUDGET
                      + PROBE_DB_BOUND_MARGIN_S)

#: How often a background health refresher re-probes, keeping an in-memory
#: ``db`` field fresh WITHOUT the request path doing any I/O (#2850 hosted,
#: #2988 selfhost). ONE spelling for both surfaces: the refresh period is a
#: property of the shared health contract, not of one app, so the two cannot
#: drift apart or disagree about what ``TORTOISE_HEALTH_PROBE_INTERVAL``
#: means. (It moved here from ``hosted_api`` when the selfhost liveness
#: coordinator landed — #3286's one-mechanism-per-requirement discipline,
#: applied to the refresher period as well as to its executor.)
#: Must stay below ``PROBE_STALE_AFTER`` (30s) or a healthy DB would read as
#: degraded between refreshes.
HEALTH_PROBE_REFRESH_S = 10.0
#: Lower bound on a configured probe period (round-3 review P2). ``1e-9`` is
#: finite but turns the refresher into a ~50 Hz loop, each iteration spawning a
#: probe daemon thread and issuing a DB round trip — the same busy-loop the
#: ``nan`` rejection exists to prevent. The upper clamp was one-sided.
HEALTH_PROBE_MIN_INTERVAL_S = 0.5


def health_probe_interval() -> float:
    """Probe refresh period (``TORTOISE_HEALTH_PROBE_INTERVAL``, seconds).

    Shared by the hosted and selfhost liveness coordinators (see
    ``HEALTH_PROBE_REFRESH_S``).

    Clamped to half the probe staleness window (review P2): a period longer
    than ``PROBE_STALE_AFTER`` makes a HEALTHY DB read as ``degraded`` between
    refreshes, which then fails the deploy gate and gets misdiagnosed as a DB
    outage. Half the window leaves a full refresh of margin.

    NON-FINITE values are rejected and fall back to the default (round-2
    review P2): ``float()`` accepts ``nan``/``inf`` and neither is caught by
    the ``v <= 0`` guard (``nan <= 0`` is False) nor by the ``v > cap`` clamp
    (``nan > cap`` is False). ``nan`` flows into ``asyncio.sleep(nan)``, which
    returns almost immediately — a busy loop hammering the DB probe and the
    event loop. ``inf`` means the probe never refreshes, so a healthy DB reads
    stale forever. Both DISABLE (fall back to ``HEALTH_PROBE_REFRESH_S``).

    A finite but SUB-FLOOR period is rejected the same way (round-3 review
    P2): ``1e-9`` busy-loops the probe exactly as ``nan`` did.
    """
    try:
        v = float(os.environ.get("TORTOISE_HEALTH_PROBE_INTERVAL") or HEALTH_PROBE_REFRESH_S)
    except (TypeError, ValueError):
        return HEALTH_PROBE_REFRESH_S
    if not math.isfinite(v):
        logger.error(
            "TORTOISE_HEALTH_PROBE_INTERVAL=%s is not finite — falling back "
            "to the default %.0fs; a nan period busy-loops the probe and an "
            "infinite one leaves a healthy DB reading stale forever",
            v, HEALTH_PROBE_REFRESH_S)
        return HEALTH_PROBE_REFRESH_S
    if v <= 0:
        return HEALTH_PROBE_REFRESH_S
    # Round-3 review P2: a finite but tiny period busy-loops the probe just
    # like ``nan`` did — ``1e-9`` yields ~50 generations/s, each spawning a
    # daemon thread and issuing a DB round trip. The clamp below is
    # one-sided, so a floor is required too.
    if v < HEALTH_PROBE_MIN_INTERVAL_S:
        logger.warning(
            "TORTOISE_HEALTH_PROBE_INTERVAL=%s is below the %.2fs floor — "
            "falling back to the default %.0fs; a sub-floor period "
            "busy-loops the probe and duplicates the DB round trip",
            v, HEALTH_PROBE_MIN_INTERVAL_S, HEALTH_PROBE_REFRESH_S)
        return HEALTH_PROBE_REFRESH_S
    cap = PROBE_STALE_AFTER / 2.0
    if v > cap:
        logger.warning(
            "TORTOISE_HEALTH_PROBE_INTERVAL=%s exceeds half the probe "
            "staleness window (%.0fs) — clamping to %.0fs; a longer period "
            "would report a healthy DB as degraded and fail the deploy gate",
            v, PROBE_STALE_AFTER, cap)
        return cap
    return v


#: Default period for the event-retention sweep (seconds). Shared by the
#: hosted retention loop and the SDK lazy purge so both fall back identically.
EVENT_RETENTION_INTERVAL_DEFAULT_S = 3600


def event_retention_interval() -> int:
    """Validate ``TORTOISE_EVENT_RETENTION_INTERVAL`` to a positive int.

    Round-4 review P2 (PRE-EXISTING, fixed here): a bare ``int()`` in both
    call sites accepted ``0``/``-1``. In the hosted retention loop
    ``asyncio.sleep(0)``/``sleep(-1)`` return immediately, hammering
    ``_sweep_events``/``_purge_deleted_orgs`` with no delay; in the SDK lazy
    purge the gate ``now - _EVENT_PURGE_LAST < interval`` is always false, so
    every ``poll_events`` issued a DELETE. A non-numeric value also raised out
    of the SDK poll. Anything that is not a positive whole number of seconds
    falls back to ``EVENT_RETENTION_INTERVAL_DEFAULT_S`` with a warning.
    """
    raw = os.environ.get("TORTOISE_EVENT_RETENTION_INTERVAL")
    if raw is None or not str(raw).strip():
        return EVENT_RETENTION_INTERVAL_DEFAULT_S
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning(
            "TORTOISE_EVENT_RETENTION_INTERVAL=%r is not a whole number of "
            "seconds — using %ds", raw, EVENT_RETENTION_INTERVAL_DEFAULT_S)
        return EVENT_RETENTION_INTERVAL_DEFAULT_S
    if value < 1:
        logger.warning(
            "TORTOISE_EVENT_RETENTION_INTERVAL=%r is not a positive number "
            "of seconds — using %ds; a zero/negative interval makes "
            "asyncio.sleep() return immediately and the SDK purge gate always "
            "false (a DELETE on every poll_events)",
            raw, EVENT_RETENTION_INTERVAL_DEFAULT_S)
        return EVENT_RETENTION_INTERVAL_DEFAULT_S
    return value


# Prometheus metrics
REQUEST_COUNT = Counter("tortoise_requests_total", "Total HTTP requests", ["endpoint"])
REQUEST_LATENCY = Histogram("tortoise_request_latency_seconds", "Request latency")
ERROR_COUNT = Counter("tortoise_errors_total", "Total errors")
# #4493: the per-team cost hook. It was a ``Counter`` with NO production call
# site — registered on /metrics and permanently 0, which reads as a measured
# zero. It is now a **Gauge** carrying the org's ALLOCATED fixed/shared SaaS
# cost for the current month: a recurring cost is recomputed (and can go down)
# at every period rollover, and Prometheus' rule is "if the value can go down,
# it is a gauge". The writer is ``record_cost``, whose only production caller
# is ``tortoise.cost_allocation.refresh_and_publish``; the value is an
# ALLOCATION (showback), never a measurement — see docs/ops/cost-allocation.md.
# The label is the org id (``team`` is the pre-#3543 name; kept for the
# metric-family continuity the issue names).
TEAM_COST = Gauge(
    "tortoise_team_cost_cents",
    "Allocated fixed/shared SaaS cost per org, current month (showback allocation, NOT a measurement; #4493)",
    ["team"],
)
# #3820: the analytics write path's terminal outcome, one label child per
# member of `hosted_api._ANALYTICS_OUTCOMES`. The single writer is
# `record_analytics_outcome` — the write path never touches the counter
# directly, so the label vocabulary stays in one place (#501/#3677 house shape
# for a hot path: `Counter` labelled by outcome, as `REQUEST_COUNT`/
# `ERROR_COUNT` are labelled by endpoint).
ANALYTICS_OUTCOME_COUNT = Counter(
    "tortoise_analytics_events_total",
    "Analytics writes by terminal outcome (#3820)",
    ["outcome"],
)
# #4240 review F1: a configured JSONL rebuild journal whose append failed. The
# append swallow is deliberate (the graph mutation stands, and raising would
# fail a write that persisted), so this counter is what makes the failure
# observable instead of a log line nothing watches: a journal that cannot
# record makes the derived graph LIVE-ONLY, and the next `rebuild_all`
# reconstructs only what the journal holds. The single writer is
# `record_journal_write_failure` (called from `TortoiseSDK._emit_event`), so
# the counter is never touched directly (the #501/#3677 house shape).
JOURNAL_WRITE_FAILURE_COUNT = Counter(
    "tortoise_journal_write_failures_total",
    "JSONL rebuild-journal append failures on a configured journal (#4240)",
)
# #7924 review P2: an audit event that reached NO durable sink — the fallback
# location could not be resolved, or the JSONL append failed. That write is
# deliberately fail-soft (audit failure must never break the serving flow —
# hosted_api._audit_auth_failure), so this counter is what makes the loss
# observable, exactly as JOURNAL_WRITE_FAILURE_COUNT above does for the rebuild
# journal. Single writer: ``record_audit_fallback_drop`` (the #501/#3677 house
# shape — callers never touch the counter directly).
AUDIT_FALLBACK_DROP_COUNT = Counter(
    "tortoise_audit_fallback_drops_total",
    "Audit events that reached no durable sink (#7924 review)",
    ["reason"],
)
# #9188 (epic #7879): an ARMED record write that did not happen — the Postgres
# record is the truth under §2.0, but the live write is deliberately fail-soft
# on the CAPTURE (the journal append already committed; a capture that raised
# here would hand the caller a failure for a write that persisted, and would
# kill the derived cache too). So a lost record row must be OBSERVABLE rather
# than a log line nothing watches — the same "signal with no channel" class as
# the journal counter above. ``reason`` is the COMPLETE vocabulary — every one
# of these is emitted by ``tortoise/record_writer.py::write_live_record`` except
# the two the SDK adds, and each names its own fix, so a value found here is
# self-describing in one read:
#
#   ``malformed_dsn``         the DSN is configured but unusable (record_writer's
#                             seam, and `TortoiseSDK._record_write_without_journal`
#                             on the journal-less lane);
#   ``no_tenant``             armed with no tenant in scope — refused rather than
#                             filed under a guessed tenant (#9192);
#   ``write_failed``          the record was UNREACHABLE, or the connection or
#                             a statement failed — a replay heals an outage and
#                             re-fails a CHECK on the record's OWN data till fixed;
#   ``plan_refused``          the PROJECTOR could not BUILD a plan for this
#                             record, so NO statement ran — an undeclared/refused
#                             record type, a carrier that carries no snapshot, an
#                             unusable key or endpoint, or a caller watermark it
#                             refuses. ⛔ Unlike ``write_failed`` this is not a
#                             store fact, so a REPLAY re-refuses until the CAUSE
#                             is fixed: the producer or the record shape. ⛔ And
#                             NOT every ``RecordProjectionError``: a statement
#                             that EXECUTED and failed stays ``write_failed``, as
#                             does a refusal raised after the plan was built (the
#                             tenant-GUC read-back, a role bypassing RLS, the
#                             cutover guard) — EXCEPT a record schema that is not
#                             on disk, which raises INSIDE the plan build and so
#                             lands here too: that one is a REDEPLOY, not a
#                             producer change. Split out
#                             because the two used to share ``write_failed`` and
#                             182 plan-build refusals therefore read exactly like
#                             a transport outage while every database probe was
#                             healthy (#11783);
#   ``journal_collision``     the position row cannot be indexed by this write —
#                             a different record type, a different capture time,
#                             an identity the surviving row contradicts, or (for
#                             a write with no `ts` to compare) a payload whose
#                             derivation moved (#9318). ⛔ Unlike ``write_failed``
#                             a REPLAY CANNOT heal it — the replay re-raises —
#                             so the remedy is journal identity in the key
#                             (#12894), not a replay. A same-capture payload
#                             re-derivation whose identities do NOT contradict is
#                             DRIFT and never reaches this counter (#12904), and
#                             neither does a DIFFERENT
#                             record captured at the same instant whose payloads
#                             do NOT contradict — `agrees` (a shared node
#                             coordinate), `one_sided` (one side names no
#                             identity) or `none` (no COMMON comparable
#                             identity) — which that same split reads as drift.
#                             ⛔ A same-instant pair whose payloads name
#                             CONTRADICTING identities DOES reach this counter
#                             (#9318): a coordinate match is not identity, so
#                             that pair is refused rather than absorbed — it is
#                             a second record at the position, OR this record
#                             re-keyed since, and the message still names both;
#   ``circuit_open``          a connect to the record FAILED moments ago, so the
#                             live door refused this write locally instead of
#                             paying the connect timeout once per record
#                             (`record_writer.LIVE_WRITE_BREAKER_SECONDS`);
#   ``no_journal``            armed on a deployment with NO journal, so the write
#                             has no source and no replay could heal it (SDK);
#   ``seam_unimportable``     the record module itself could not be imported
#                             (a failing import hook), so the seam never ran (SDK).
#
# NOT here, and the reason is the counter's own read (#9231 review P2):
# ``no_durable_journal`` — an armed write into a lane that has NO JOURNAL BY
# DESIGN (the M2 capture lane's ``_InMemoryEventLog``, the demo/MCP scratch
# logs) — is a DECLINE, not a loss: nothing was journaled before the record
# existed either, so no row was lost and no replay is owed. Counting it here
# made ``record_write_failures`` permanently non-zero on the HEALTHY production
# path (every ``capture_session`` emits through that lane), which teaches an
# operator to ignore the one channel this counter exists to be.
# ``RECORD_NON_JOURNAL_SKIP_COUNT`` below carries it instead, so zero here keeps
# meaning "nothing was lost".
#
# Single writer: ``record_record_write_failure`` (the #501/#3677 house shape).
#
# ⛔ THE SECOND LABEL: ``durability`` — LAGGING vs LOST (#14860). Until #14002
# every refusal was, structurally, LAG: the caller had already appended the
# journal line, so a replay healed the record even when the write was refused.
# #14002 correctly took the JSONL off the hosted write path on a cut-over graph,
# which removed the recovery path with the second allocator: the caller does NOT
# append there, so a refused write reached NEITHER store and NO line exists for
# any replay to find. Same counter, same reason token, opposite consequence —
# and one word (``write_failed``) for both, which is why the hosted app could
# carry ``{write_failed: 23}`` while nothing said whether those 23 records were
# merely behind or gone for good.
#
# So every counted refusal now states its DURABILITY CLASS at the counting site:
#
#   ``lost``      — NO journal line exists for this record (the cut-over arm set
#                   ``journal_skipped``: the caller did not append), so nothing
#                   can heal it. This is data loss with a log line, and the
#                   number to alert on — at a RATE, not at zero (#14860 ask 3).
#   ``lagging``   — the journal holds the record; a replay heals it (in the form
#                   the reason's own remedy names — an enumerated replay is
#                   refused on a cut-over graph). Recoverable, so it must never
#                   page at the same severity as ``lost``.
#   ``unstated``  — the counting site cannot answer the question, and saying
#                   either would be a guess. ⛔ NO production site needs it any
#                   more: the SDK's three reasons all state their class now
#                   (``no_journal``/``malformed_dsn`` → LOST on the journal-less
#                   lane, ``seam_unimportable`` → whatever the write knows).
#                   The class stays in the CLOSED set because a future counting
#                   site that cannot answer must land somewhere honest rather
#                   than guess — and ⛔ it is NOT a synonym for ``lagging``: that
#                   reading hides exactly the loss this label exists to expose.
#
# ⚠️ The REASON label is unchanged, and ``record_write_failure_counts()`` still
# answers reason → TOTAL across durability (the history an operator already
# reads). The class is published beside it, never instead of it.
RECORD_WRITE_DURABILITY_LOST = "lost"
RECORD_WRITE_DURABILITY_LAGGING = "lagging"
RECORD_WRITE_DURABILITY_UNSTATED = "unstated"

#: The closed label set, in severity order (``lost`` first — it is the one an
#: operator pages on). Closed on purpose: ``/health`` zero-pads from it, so a
#: new class is a code change here rather than a label that appears at runtime.
RECORD_WRITE_DURABILITIES: tuple[str, ...] = (
    RECORD_WRITE_DURABILITY_LOST,
    RECORD_WRITE_DURABILITY_LAGGING,
    RECORD_WRITE_DURABILITY_UNSTATED,
)

RECORD_WRITE_FAILURE_COUNT = Counter(
    "tortoise_record_write_failures_total",
    "Armed record writes that did not happen (#9188), by reason and durability "
    "class (#14860)",
    ["reason", "durability"],
)

#: Bounded-retry channel beside the failure counter (#14860 ask 2).
#:
#: ``reason`` is the retryable SQLSTATE's name (``serialization_failure`` /
#: ``deadlock_detected`` / ``query_cancelled`` — :data:`record_allocator.
#: RETRYABLE_STATES`), and ``outcome`` is one of:
#:
#:   ``retrying``   — an attempt was abandoned and the write is being re-issued;
#:   ``recovered``  — the retry SUCCEEDED, so nothing was lost (and nothing is on
#:                    the failure counter: a recovered write is not a lost one);
#:   ``exhausted``  — the bound was reached and the write is refused, counted as
#:                    ``lost``/``lagging`` like any other refusal.
#:
#: Why it is a counter and not a log line: the bound is what makes the retry
#: defensible, so an operator must be able to see how often a deployment spends
#: it (a graph whose writers sit at ``exhausted`` is contended, and that is a
#: capacity fact, not a record defect).
RECORD_WRITE_RETRY_COUNT = Counter(
    "tortoise_record_write_retries_total",
    "Bounded retries of an aborted live record write (#14860)",
    ["reason", "outcome"],
)

#: The CACHE leg's own channel (#12943). Every counter above counts the RECORD
#: — a row that never reached Postgres, a journal append that failed, a row
#: declined because the lane has no journal. NONE of them could see the failure
#: #12943 measured: the record took every write and the CACHE took none,
#: because this process's cache was a local store rather than the record's
#: store. The record's counters read perfectly healthy while that happened, so
#: the cache needs a counter of its own rather than a new reason on the
#: record's — the two answer different questions ("did the truth land?" vs
#: "did the DERIVED copy get the same write?"), and folding them together would
#: make a healthy record on an unshared cache read as a failing record.
#:
#: ⚠️ **THE UNIT IS A CONSTRUCTION, NOT A WRITE**, and the help text says so
#: because the difference is load-bearing. The condition is a property of the
#: PROCESS's two stores, and the check runs where that property is decided
#: (``TortoiseSDK.__init__``), so one increment = one SDK built in the split
#: shape. It is therefore NOT comparable with ``record_writes_applied`` beside
#: it: ``hosted_api._make_sdk`` builds an anchor AND a per-request SDK on its
#: embedded path, and ``_data_sdk`` serves reads as well as writes. What the
#: number answers is "is this process split, and how hard is it being asked" —
#: any non-zero value is the misconfiguration, and the RATE is constructions.
#: (Counting at the write seam instead was rejected: it would need a check per
#: write, on the hot path, to learn a fact that is already fixed at
#: construction.)
#:
#: ``reason`` vocabulary: ``cache_not_shared`` (the only value today — see
#: :mod:`tortoise.cache_leg`). Kept as a label rather than a bare counter so a
#: future cache-leg fault names itself instead of arriving as an increment
#: nobody can attribute.
CACHE_LEG_FAILURE_COUNT = Counter(
    "tortoise_cache_leg_failures_total",
    "SDK constructions whose cache is not the record's store (#12943)",
    ["reason"],
)

#: DERIVED-entity embedding WRITES that produced no vector because the write
#: bound declined to wait for a cold embedder (#13417).
#:
#: ⛔ **THE UNIT IS A DECLINED WRITE, NOT A ROW** — and that distinction is
#: load-bearing, in the house form `CACHE_LEG_FAILURE_COUNT` above records for
#: its own unit. The counter is emitted from `encode_for_row`'s bounded branch,
#: the ONE seam where a write decides its row carries no vector, because a
#: counter each fold had to remember would be missed by the next writer. The
#: price of that seam is that the seam cannot see the row: it knows the encoder
#: declined and it does NOT know whether the row already held a vector. Two
#: consequences, both measured (2026-11-17) rather than assumed:
#:
#: * **A cold RE-WRITE of the SAME text counts and loses nothing** — where the
#:   fold cannot change its text on match (see the ⛔ bullet below for the two
#:   that can). Every DERIVED fold's write
#:   clause preserves a stored vector against a null incoming one
#:   (`vector_write.set_embedding_clause`, ``preserve_on_null=True``; only the
#:   `Event` CREATE arm passes False). So `_upsert_subject`/`_upsert_object`
#:   re-registering an already-embedded entity inside a cold window increments
#:   this counter while the dense leg loses NOTHING — measured: warm create →
#:   vector present; cold re-write of the same id → counter +1, vector still
#:   present. ``graph_fold`` is therefore an **UPPER BOUND** on new holes, never
#:   an exact row count. The end state is the repair's own reading
#:   (`graph-scripts/backfill_embeddings.py --dry-run` / `_residual_missing`),
#:   which is what actually reconciles the graph.
#:   ⛔ **"Loses nothing" holds only where the fold cannot change the text on
#:   match** — `_upsert_subject`/`_upsert_object`, whose `ON MATCH` never rewrites
#:   `name`. `_upsert_event` (`ON MATCH SET e += $props`, carrying
#:   `subject`/`object`) and `_upsert_document`
#:   (`s._searchText=coalesce($st, …)`) DO rewrite their text — so before
#:   `#13451` a cold re-write of CHANGED text left a **STALE** vector describing
#:   text the node no longer held, and the null-only repair could not collect it
#:   (`_residual_missing` / `--dry-run` read CLEAN over it: a false PASS,
#:   measured 2026-11-18). ⛔ **FIXED in `#13451`**: both folds now issue
#:   `vector_write.clear_stale_embedding` before their write, so a declined
#:   encode over MOVED text lands the row at `embedding IS NULL` — the one state
#:   the shipped NULL-only repair DOES collect — instead of leaving a vector for
#:   the old text. So read the repair's reading as exact for `embedding IS NULL`
#:   and, for these two labels, as no longer blind to staleness created by this
#:   window. What the count still cannot see is the same-text case in the
#:   paragraph above: `graph_fold` remains an UPPER BOUND on new holes, because a
#:   re-write that stored the SAME text lost nothing.
#: * **ONE live create can decline once per LEG.** There are TWO bounded call
#:   sites, not one: the four graph folds (`projection/entities.py`) and the
#:   RECORD's own derivation (`record_writer.derived_embedding_columns`, #13220),
#:   which runs before the cache fold — measured: one `ObjectRegistered` create
#:   gave `graph_fold` +1 AND `record_derivation` +1. They are two CALLS in
#:   sequence, not one call that counts twice: a projection fold invoked on its
#:   own gives `graph_fold` alone and a `derived_embedding_columns` call on its
#:   own gives `record_derivation` alone (both measured, and pinned by
#:   `test_13417_vectorless_rows.py`). The distinction matters to anyone
#:   reconciling the number against a single write path.
#:
#: Which is why the label is the LEG plus the cause, and why the two are never
#: summed into one number an operator is asked to interpret:
#:
#: * ``graph_fold`` — the graph row carries no vector. Repair:
#:   `graph-scripts/backfill_embeddings.py` (it recomputes from the row text).
#: * ``record_derivation`` — the RECORD row's embedding column is NULL. Repair:
#:   a **live re-write** (re-derivation) through `RecordWriter.write`, which is
#:   `derived_embedding_columns`' caller on the LIVE path (its second caller is the
#:   repair CLI itself, `tools/record_vector_backfill.py`, `#15738`). ⛔ **A journal replay is NOT a
#:   repair today**, and saying so is the point: `record_projection.replay()`
#:   re-derives only when its caller passes `derived=`, and the shipped
#:   `tools/record_runner.py` fold passes none — so a replay leaves the column
#:   NULL on the rows it creates (`tortoise/record_projection.py` records the
#:   same limitation at its `DERIVED_COLUMNS` note, and the record migration's
#:   header states it). Since `#15738` this leg HAS an operator CLI —
#:   `tools/record_vector_backfill.py`, which walks the NULL rows and re-derives
#:   each through `derived_embedding_columns`. The graph backfill is still not
#:   one (it reads graph nodes and would report 0 residual over this population).
#:
#: ``decline`` vocabulary — ``"<leg>:<cause>"``, where ``cause`` is the value
#: ``EmbeddingModel.await_write_ready_reason`` returned. The four causes need
#: OPPOSITE operator responses (install the extra / repair a broken load / retry
#: later / wait longer), and ``budget_expired`` is the only one where a wait
#: actually happened — the genuine #13229 cost. Eight values, bounded, because
#: `_collect_by_label` assumes ONE sample per label value.
#:
#: ⛔ **Two same-class causes are deliberately NOT counted here**, and the
#: boundary is complete as stated: ``#5008``'s embed GATE (a designed, permanent
#: absence — identifier-only text, which no wait and no backfill can change) and
#: a refusal AFTER the bound (a wrong-width store — `_degrade_to_width` drops the
#: vector — or an encoder that raised). Both are permanent and
#: operator-actionable in a different way; parking either beside a real cold
#: window would make a non-zero value unattributable, which is the ``#9231``
#: review P2 lesson recorded at ``RECORD_NON_JOURNAL_SKIP_COUNT`` above.
#:
#: ⛔ **Never a term in ``status``.** Additive only: ``degraded`` stays reserved
#: for an observed probe failure, and a cumulative counter must not pin a
#: deployment degraded for the life of the process (see
#: ``RECORD_REFUSAL_WINDOW_SECONDS`` below).
#:
#: Single writer: ``tortoise.embeddings._note_vectorless_write``.
DERIVED_EMBED_DECLINE_COUNT = Counter(
    "tortoise_derived_embed_declines_total",
    "DERIVED-entity embedding writes that produced no vector because the write "
    "bound skipped a cold embedder (#13417). Unit = a declined WRITE: "
    "graph_fold is an UPPER BOUND on rows the dense leg lost (an ON MATCH "
    "re-write that stores the SAME text preserves a stored vector and loses "
    "nothing; #13451 made the ATTEMPTED-encode changed-text case land at "
    "NULL instead of leaving a stale vector the null-only repair reported clean, "
    "while an arm that skips the encode still does, #15945), record_derivation is "
    "repaired by tools/record_vector_backfill.py, and one live create can "
    "decline once per leg.",
    ["decline"],
)

#: THE PROJECTION WORKER'S OWN FIVE FAMILIES (#14185), and why the record's
#: existing counters cannot answer any of them.
#:
#: Once the record's fold runs on its own loop (`tortoise/projection_worker.py`)
#: a write can be ACKNOWLEDGED while the record is still behind it, so the
#: questions an operator now needs are about a QUEUE, and every one of them is
#: invisible to `RECORD_WRITE_FAILURE_COUNT`: that counter answers "did a record
#: row never reach Postgres?", and a queued-but-not-yet-folded record is not a
#: failure — it is the healthy shape of a lagging projection, healed by the fold
#: it is waiting for. Folding lag into the failure counter would make a working
#: deployment read as a failing one on every burst, which is the
#: `CACHE_LEG_FAILURE_COUNT` misattribution lesson ("the record's counters read
#: perfectly healthy") pointed the other way.
#:
#: FIVE families, five different questions — none of them a sum of the others.
#: The first FOUR are the LAG set (two absolute, one temporal, one that says which
#: way an ACK went); the FIFTH, ``PROJECTION_WORKER_FAILURE_COUNT``, is the
#: FAILURE channel and is described separately below, because it answers "did a
#: deferred fold lose its row?" rather than "how far behind is the record?".
#: ⛔ An earlier header said FOUR, and this file said FIVE further down — the
#: count is a claim like any other, so it is enumerated here rather than asserted.
#:
#: * ``PROJECTION_QUEUE_DEPTH`` — items the loop still OWES: queued PLUS the one
#:   being folded (a wedged fold must not report depth 0 and read as caught-up).
#:   A GAUGE, because it can go down.
#: * ``PROJECTION_PENDING_POSITIONS`` — the JOURNAL POSITIONS the record has not
#:   taken yet, i.e. the lag in POSITIONS. It is the process-side reading of the
#:   same quantity `record_projection.JournalCoverage.unprojected` measures
#:   against the record (`record_reconcile`'s `unprojected_journal` verdict), so
#:   the two can be compared when an operator asks whether the queue and the
#:   record agree.
#: * ``PROJECTION_OLDEST_PENDING_SECONDS`` — the lag in TIME: how old the item at
#:   the head is. Positions alone cannot distinguish a burst of 500 fast folds
#:   from 500 records stuck behind one wedged statement; this is the number that
#:   can. ⛔ It is a CALLBACK gauge (``set_function``, registered immediately below
#:   this family's definition as ``PROJECTION_OLDEST_PENDING_SECONDS.set_function(
#:   _live_oldest_pending_seconds)`` — ⛔ cited by SYMBOL, not by line: the number
#:   here was `1077` and the next merge moved it to `1078`), not
#:   an event-published one: it is recomputed on collect, because the value drifts
#:   with the clock and the loop that would push it is the thread a wedge blocks
#:   (#14222 review cycle 5, ISSUE 1).
#: * ``PROJECTION_INLINE_FALLBACK_COUNT`` — writes that folded the record on
#:   their OWN thread: the queue was FULL, the worker was STOPPING, the record
#:   could not be COPIED for the queue, or ``submit`` FAULTED before it could
#:   queue (see the reason vocabulary below).
#:   ⛔ NOTHING IS DROPPED on any of the four — a dropped item would be a
#:   silently short record — so the visible cost is a slower ACK, and this counter
#:   is what makes it attributable rather than an unexplained latency.
#:   ``reason`` is a closed vocabulary of FOUR, one per way a write FAILS TO REACH
#:   the queue: ``queue_full`` (the bound in
#:   ``projection_worker.ENV_QUEUE_MAX`` was reached), ``worker_stopping`` (the
#:   loop was being shut down, or a wedged consumer kept it from restarting —
#:   `stop()` does not clear its thread after a timed-out join), ``uncopyable``
#:   (the record's deep snapshot could not be made, so it was folded inline
#:   rather than aliased) and ``queue_fault`` (``submit`` raised before it could
#:   queue — thread/fd exhaustion in ``thread.start()``; the caller answers it
#:   inline, so the row is still written and only the latency is lost).
#:   ⛔ **NOT EVERY INLINE FOLD IS COUNTED HERE, and the difference is the point**
#:   (round-14 review, P3): the STRUCTURAL arms fold inline on every write at any
#:   depth and move no counter at all — those are FIVE of the SEVEN conditions
#:   `live_write._submitted_to_worker` tests. ⛔ FIVE CONDITIONS, carried by TWO
#:   gate STATEMENTS: `journal_skipped or record_sink is not None or not durable`
#:   covers THREE of them and `tenant is None` the fourth, both BEFORE any queue
#:   or counter is touched. The fifth structural condition is the UNIMPORTABLE
#:   loop (`except` around the import — a loop that cannot be imported cannot
#:   fold). The remaining TWO of the seven are the SWITCHES (the loop flag and the
#:   record's own DSN), which are CONFIGURATION, not structural — ⛔ NOT "three
#:   structural returns": an earlier cut of this block folded the switches into the
#:   structural family ("the other three structural returns are the UNIMPORTABLE
#:   loop and the two SWITCHES", which is 2 + 3 arithmetic mixing CONDITIONS with
#:   GATE STATEMENTS), and that contradicts `live_write.py`'s own header: "FIVE OF
#:   THE SEVEN CONDITIONS ARE STRUCTURAL — FOUR CORRECTNESS plus an unimportable
#:   loop — AND THE OTHER TWO ARE THE SWITCHES". ⛔ FIVE
#:   OF SEVEN, not "these two": this block used to stop at the two gates, which
#:   left a reader believing a zeroed counter meant nothing had folded inline
#:   (⛔ cited by TEXT, not by `file:line`: three citations here were five
#:   lines off in round 14 — the numbers rot the moment a docstring above them
#:   grows, the gate's text does not) (measured: armed loop, durable journal, no
#:   carried tenant → `folded inline: True`, counter unchanged `{}`). Those are not queue
#:   declines, so an operator reconciling "inline folds" against this counter will
#:   find the structural arms missing from it — which is the correct shape (they
#:   are the pre-#14185 path, not a degradation) and a wrong sentence if this
#:   vocabulary is described as "every way an ACK folds on its own thread".
#:
#: ``PROJECTION_WORKER_FAILURE_COUNT`` is separate from both: it counts deferred
#: folds that did NOT WRITE A ROW. Unlike a lagging queue that is a real gap the
#: journal heals (`tools/record_runner.py apply`), and unlike the inline path's
#: failures it is counted by the LOOP rather than by `write_live_record`'s own
#: door — the seam swallows its own armed failures and reports them through
#: ``record_write_failures``, so a projection failing out of the loop is the one
#: shape only the worker can see. ⛔ THE CLASSIFICATION READS THE OUTCOME, NOT
#: ``None`` ALONE (#14222 review cycle 3): an ARMED REFUSAL also wrote nothing —
#: ``circuit_open`` is the realistic one, where a record outage refuses every fold
#: without a socket — and counting those as `projected` made this channel read
#: ``armed: true, failures: {}`` ("caught up") through a total outage.
#:
#: ``reason`` vocabulary is CLOSED at three, one per observed answer:
#:
#:   ``projection_raised``     the fold raised. The journal holds the line.
#:   ``record_no_outcome``     the callable answered NOTHING (no `RecordWrite`).
#:                             Named for what was OBSERVED rather than for a cause
#:                             it did not check: `write_live_record` answers
#:                             ``None`` when unarmed, but a door's own `project`
#:                             callable can answer ``None`` for its own reasons
#:                             (the SDK's unimportable-record-half arm, #10000).
#:                             ⛔ The SAME fact — nothing was observed — is what
#:                             an outcome that cannot be READ produces (a raising
#:                             property on the returned object), which is counted
#:                             here rather than under a fourth name, so this
#:                             vocabulary stays CLOSED at three answers.
#:   ``projection_refused``    an ARMED refusal (`applied=False` with a
#:                             ``refusal`` token that is not the seam's healthy
#:                             ``no_durable_journal`` decline, #9231). Counted
#:                             here as well as on `record_write_failures` on
#:                             purpose: the two answer different questions ("was a
#:                             row lost?" vs "did the LOOP's fold land?"), and an
#:                             operator reading THIS loop's channel needs the
#:                             second one to be true.
#:
#: ⛔ Each of these is counted HERE rather than only at the seam because the seam's
#: unarmed arm is deliberately SILENT (no counter, no log — §2.0's byte-identical
#: deployment), so without this the row would vanish with nothing observably
#: wrong. A lane that scopes `TORTOISE_RECORD_DSN` for one run and restores it in
#: a `finally` is the live shape.
#:
#: Single writers: ``record_projection_queue_state``,
#: ``record_projection_worker_failure`` and ``record_projection_inline_fallback``,
#: all called from ``tortoise.projection_worker`` (the #501/#3677 house shape).
PROJECTION_QUEUE_DEPTH = Gauge(
    "tortoise_record_projection_queue_depth",
    "Record projections the projection worker still OWES — queued plus the one "
    "being folded (#14185). Includes the in-flight item on purpose: a wedged "
    "fold that reported depth 0 would read as a caught-up record.",
)
PROJECTION_PENDING_POSITIONS = Gauge(
    "tortoise_record_projection_pending_positions",
    "Journal positions queued for the record but not yet folded — the lag in "
    "POSITIONS (#14185); the process-side reading of "
    "`JournalCoverage.unprojected`",
)
PROJECTION_OLDEST_PENDING_SECONDS = Gauge(
    "tortoise_record_projection_oldest_pending_seconds",
    "Age of the OLDEST queued record projection — the lag in TIME (#14185)",
)
PROJECTION_WORKER_FAILURE_COUNT = Counter(
    "tortoise_record_projection_worker_failures_total",
    "Deferred record projections that did NOT WRITE A ROW on the projection "
    "worker's loop (#14185) — raised, answered nothing, or were refused; the "
    "journal holds the line, so a replay re-creates the ROW with no DERIVED "
    "`embedding` (`object`/`subject` only; a vector the line CARRIED survives on "
    "`point`/`source`/`event`)",
    ["reason"],
)
PROJECTION_INLINE_FALLBACK_COUNT = Counter(
    "tortoise_record_projection_inline_fallbacks_total",
    "Writes that folded the record on their OWN thread — the queue was full, the "
    "worker was stopping, the record could not be copied for the queue, or the "
    "submit faulted before it could queue (#14185) — a slower ack, never a "
    "dropped record",
    ["reason"],
)

#: ⛔ THE TIME GAUGE IS COMPUTED AT COLLECT, NOT PUSHED (#14222 review cycle 5,
#: ISSUE 1). ``Gauge.set_function`` makes every other method of this family a
#: no-op and recomputes the value whenever the metric is collected, which is the
#: only shape that stays truthful through a wedge: the loop that would push an
#: update is the very thread that is blocked, and the case the family exists for
#: — one record wedged behind a 30 s statement with nothing new arriving — is
#: precisely the case in which no enqueue or completed fold ever happens. The
#: callback imports lazily because `projection_worker` imports THIS module; the
#: import is per collect and cheap (a `sys.modules` hit), and any failure answers
#: 0.0 rather than breaking a scrape.
def _live_oldest_pending_seconds() -> float:
    """The age of the queue head, read when the metric is COLLECTED (#14185)."""
    try:
        from . import projection_worker
    except Exception:      # noqa: BLE001, RUF100 — a scrape never fails on this
        return 0.0
    try:
        return projection_worker.oldest_pending_seconds()
    except Exception:      # noqa: BLE001, RUF100
        return 0.0


PROJECTION_OLDEST_PENDING_SECONDS.set_function(_live_oldest_pending_seconds)

#: The families whose locks must be replaced in a forked child — see
#: :func:`ensure_projection_metrics_fork_safe`.
_PROJECTION_METRIC_FAMILIES = (
    PROJECTION_QUEUE_DEPTH,
    PROJECTION_PENDING_POSITIONS,
    PROJECTION_OLDEST_PENDING_SECONDS,
    PROJECTION_WORKER_FAILURE_COUNT,
    PROJECTION_INLINE_FALLBACK_COUNT,
)

#: The pid these families' locks were last made valid for. A mismatch means this
#: process is a forked child and inherited them.
_PROJECTION_METRICS_PID = os.getpid()


def _lock_holders(family) -> list:
    """Every object under *family* that carries one of prometheus_client's locks.

    TWO kinds, and both are inherited across ``fork()``:

    * the FAMILY's own ``_lock`` — taken by ``Counter.labels()`` and by
      ``_multi_samples()`` while a labelled family is collected;
    * each ``MutexValue``'s ``_lock`` — taken by ``set``/``inc``/``get``, so it is
      what a publish AND a collect touch.
    """
    holders = [family, *getattr(family, "_metrics", {}).values()]
    values = [getattr(h, "_value", None) for h in holders]
    return holders + [v for v in values if v is not None]


def ensure_projection_metrics_fork_safe() -> bool:
    """Replace prometheus_client's inherited locks after a ``fork()`` (#14222).

    ⛔ ``prometheus_client`` IS NOT FORK-SAFE, and this is the whole finding: every
    ``MutexValue`` and every LABELLED metric family owns a plain ``threading.Lock``.
    ⛔ THE DISCRIMINATOR IS ``labelnames``, NOT THE METRIC TYPE (measured on
    ``prometheus-client`` 0.26.0): ``MetricWrapperBase.__init__`` takes
    ``self._lock`` only under ``if self._is_parent():``, and ``_is_parent()`` is
    ``self._labelnames and not self._labelvalues``. So a LABELLED
    ``Gauge``/``Counter``/``Histogram``/``Summary`` family carries one
    (``Gauge(…, ['l'])``, ``Counter(…, ['l'])``, ``Histogram(…, ['l'])`` all
    measured PRESENT) and an UNLABELLED one of those carries NONE (measured ABSENT
    for all three) — and the three unlabelled ``Gauge``s this module repairs,
    ``PROJECTION_QUEUE_DEPTH`` / ``PROJECTION_PENDING_POSITIONS`` /
    ``PROJECTION_OLDEST_PENDING_SECONDS``, do not own one at all. ⛔ ``Info`` and
    ``Enum`` are the exception: each sets ``self._lock = Lock()`` unconditionally in
    its own ``_metric_init``, so an UNLABELLED ``Info``/``Enum`` does carry one —
    this module defines neither, and the repair below reads
    ``getattr(holder, "_lock", None)`` and so replaces whatever it finds. A child
    that forked while a PEER THREAD held one inherits a lock with no owner, so the
    child's next ``set``/``inc``/``get``/``labels``/``collect`` blocks FOREVER — and
    ``contextlib.suppress`` cannot help, because a blocked lock is not an exception.
    Measured on ``prometheus-client`` 0.26.0 with a peer holding
    ``PROJECTION_QUEUE_DEPTH._value._lock`` at ``fork()``: the child blocked in
    ``values.py``'s ``MutexValue.set`` from the ACK path and in ``get`` from
    ``projection_worker_gauges()`` (a health read).

    So the projection worker's own fork reset replaces the two locks it OWNS, and
    this replaces the THIRD PARTY's — the same reasoning, one layer down, which is
    what the earlier revision of this fix got wrong: dropping the publish from the
    read path only moved the wedge onto the write and collect paths.

    ⛔ PRIVATE ATTRIBUTES, deliberately and with the guard stated: ``_lock``,
    ``_value`` and ``_metrics`` are what ``metrics.py``/``values.py`` use in 0.26.0.
    Every attribute is read with ``getattr`` so a future release that renames one
    degrades to "no replacement here" instead of raising inside an ACK or a
    scrape. ``tests/test_14185_projection_worker.py`` pins the replacement by
    HOLDING a lock across the reset, so a rename reds a test rather than silently
    restoring the wedge.

    Only the LOCKS are replaced: the inherited VALUES are left alone, because the
    fork reset republishes them from the child's own state (and a read-only child's
    stale values are a declared residual of the worker's, not this function's).

    ⛔ THE DEFAULT REGISTRY'S OWN LOCK IS REPLACED TOO (round-12 review, P3), and it
    is in this list rather than the call sites' for a structural reason:
    ``registry.collect()`` opens with ``with self._lock:`` **before** it iterates a
    single collector, so a child that forked while a peer held the REGISTRY lock
    blocked on the scrape's FIRST statement — before any family's lock was touched,
    which makes the family repair irrelevant to that wedge. ``collect()`` holds it
    only to copy a dict (``register``/``unregister`` hold it to mutate), so
    replacing it loses nothing, and the replacement is the same defensive shape as
    the families above.

    RETURNS whether this call replaced anything (``False`` = already valid here).
    """
    global _PROJECTION_METRICS_PID
    pid = os.getpid()
    if pid == _PROJECTION_METRICS_PID:
        return False
    seen: set = set()
    replaced = 0
    for family in _PROJECTION_METRIC_FAMILIES:
        for holder in _lock_holders(family):
            if id(holder) in seen:
                continue
            seen.add(id(holder))
            lock = getattr(holder, "_lock", None)
            if lock is None:
                continue
            try:
                fresh = type(lock)()
            except Exception:      # noqa: BLE001, RUF100
                fresh = threading.Lock()
            holder._lock = fresh
            replaced += 1
    registry_lock = getattr(REGISTRY, "_lock", None)
    if registry_lock is not None:
        # ⛔ THE FALLBACK IS NOT DECORATION (round-12 review, and this lane's own
        # leg caught it): `type(lock)()` raises `TypeError: cannot create
        # '_thread.lock' instances` for the raw lock `threading.Lock()` returns, so
        # the families loop's `threading.Lock()` fallback is what actually builds
        # every fresh lock. A registry block WITHOUT that fallback replaces the
        # lock on NO fork at all — the TypeError either escapes the hook (CPython
        # prints it as `Exception ignored in: ...` on stderr and SKIPS the rest of
        # this function, `_PROJECTION_METRICS_PID` assignment included, rather than
        # raising to the caller) or is caught by a bare `except: pass` and silently
        # drops the replacement. A leg red-lined that second shape before this
        # fallback existed; both outcomes are the same defect.
        try:
            fresh_registry_lock = type(registry_lock)()
        except Exception:      # noqa: BLE001, RUF100
            fresh_registry_lock = threading.Lock()
        REGISTRY._lock = fresh_registry_lock
        replaced += 1
    _PROJECTION_METRICS_PID = pid
    return replaced > 0


if hasattr(os, "register_at_fork"):        # pragma: no branch - platform
    # ⛔ THE HOOK, NOT A CALL SITE, and the difference is a live wedge (#14222
    # review round 11, P2-1). The repair above is reached from every
    # projection-metric helper that publishes or reads these families — which
    # covers the publish arm, the health read
    # (`metrics()` -> `projection_worker_gauges`) and that function's own
    # `collect()`. It does NOT cover the TEXT exposition: `/metrics` calls
    # `generate_latest(REGISTRY)`, whose walk takes the same inherited locks
    # (`_child_samples` -> `MutexValue.get` -> `with self._lock`, and
    # `_multi_samples`' own `with self._lock`) but never passes through a helper
    # here — so the first scrape from a child forked while a peer held one of
    # these locks blocked FOREVER, on the one surface Prometheus actually reads.
    #
    # Registering the repair at `fork()` replaces the locks BEFORE any of our code
    # runs in the child, so NO path can reach an inherited one — the scrape
    # included — and a future collect entry point cannot rediscover the hole. It is
    # the shape the field converges on (client_python#431's own first fix, and
    # Gunicorn's `post_fork` re-init of process-sensitive telemetry), and the same
    # one `projection_worker` already uses for its module lock.
    #
    # ⛔ The call sites stay: they are the belt to this suspender, and the function
    # is idempotent by pid (it returns `False` once the process is valid), so a
    # second call costs one `getpid()`. Removing them is a valid future cleanup
    # ONLY together with a leg that proves the hook fires on every fork path —
    # today `test_the_fork_reset_replaces_PROMETHEUS_own_locks_so_no_path_can_hang`
    # simulates the fork by moving the pid, which the hook cannot see.
    #
    # ⛔ Residual, stated rather than hidden — and stated at its TRUE width, because
    # an earlier revision of this paragraph narrowed it into a falsehood (round-13
    # review, P2): what is repaired is the REGISTRY lock and the five projection
    # families. That is NOT "every lock this module's exposure path takes":
    # `_Handler._handle_endpoint` touches `REQUEST_COUNT.labels(...).inc()` and
    # `REQUEST_LATENCY.time()` BEFORE it calls `generate_latest`, and neither family
    # is in `_PROJECTION_METRIC_FAMILIES` — so a child forked while a peer held one
    # of THOSE blocks at the handler's first statement, before the scrape body runs.
    # Nor is any other family's `MutexValue` safe: a child forked while a peer
    # mutated some unrelated metric can still block when `generate_latest` walks to
    # that family (the registry walk itself no longer blocks, because its lock IS
    # replaced). Rebuilding every metric in the registry, or repairing every family
    # the handler touches, would fork-bomb the values an operator is watching, so
    # the scope stays the families this module documents plus the registry they are
    # read through — and this paragraph names what that leaves open instead of
    # claiming coverage it does not have.
    os.register_at_fork(after_in_child=ensure_projection_metrics_fork_safe)


#: How long a recorded refusal counts as "happening NOW" (#10185, direction 1).
#:
#: The counter above is CUMULATIVE since process start and is never reset — that
#: is deliberate (a total that resets cannot be alerted on), but it means the
#: counter can never answer "is the record refusing writes at this moment?".
#: #10185 measured the two ways a cumulative answer is wrong: one transient
#: refusal during a failover pins a deployment `degraded` for the life of the
#: process (an operator who learns the flag is always red ignores the next real
#: one), and a restart silently clears it while the rows are still missing. The
#: issue's own constraint is verbatim: *"Do not simply fold
#: any(record_write_failures) ⇒ ok = False"*.
#:
#: So the refusal state is TIME-BOUNDED and the counters stay untouched: a stamp
#: beside the counter, read as a verdict only inside this window. Nothing is
#: reset and nothing is hidden — a quiet window clears the signal with no
#: restart, and the cumulative totals keep the history.
RECORD_REFUSAL_WINDOW_SECONDS = 300.0

#: ``(monotonic_ts, reason, durability, cause)`` of the most recent counted
#: refusal, or ``None``. Process memory on purpose — the same lifetime as the
#: counter it annotates; persisting it would need a store the health path may
#: not touch (#2850: no I/O on ``/health``). A single tuple assignment is atomic
#: under the GIL, so the read below can never see a torn value.
#:
#: ⛔ THE FOURTH FIELD IS THE CAUSE (#12822), and it is read DEFENSIVELY: a stamp
#: written by anything that predates it (a test stand-in, a stale tuple) is
#: three long, and a caller indexing ``[3]`` would turn a monitoring read into an
#: ``IndexError`` on the endpoint Fly probes. See :func:`record_refusing`.
_RECORD_LAST_REFUSAL: tuple[float, str, str, str | None] | None = None

#: How many DISTINCT causes the bounded map below keeps (#12822). The reason set
#: is a closed vocabulary; a cause is the innermost frame CARRYING a code, with
#: that frame's class + SQLSTATE (class and code come from the SAME frame, which
#: may be an OUTER wrap), or the innermost frame's own class when NO frame
#: carries one — open-ended in principle, so BOUNDED here rather than trusted,
#: the same rule every other in-process map in this module keeps.
RECORD_FAILURE_CAUSE_CAP = 8

#: The bucket every cause past :data:`RECORD_FAILURE_CAUSE_CAP` lands in. ⛔ A
#: refusal is never DROPPED to stay in bounds: the counts must still sum to the
#: number of refusals that STATED a cause, or this channel would silently
#: under-report the thing it exists to expose. (The map holds at most
#: ``RECORD_FAILURE_CAUSE_CAP`` real tokens PLUS ``other``. An arm that holds no
#: exception in scope contributes no bucket at all. That family is the door's
#: refusals that hold NO exception — the pre-write ones (a position refusal, a
#: refused tenant, ``circuit_open``) AND the POST-write ``position_divergence``
#: guard, which has already run its statements when it refuses, so ``{}`` beside
#: ``write_failed`` never means "the write did not start". ⛔ "Pre-write" is not
#: the boundary in EITHER direction: the door's ``malformed_dsn`` arm is pre-write
#: and DOES hold one, yet its silence is deliberate below (not a member), and the
#: divergence guard holds none while sitting on the far side of the write. The
#: family is defined by the
#: RULE ("holds no exception"), not by those names: do not read the list as the
#: complete set. ``circuit_open`` is silent for a second, stronger reason too —
#: the breaker only opens on a ``RecordConnectError`` whose own refusal is counted
#: WITH its class, so a bucket here would report one failure as the many writes
#: it silenced. And
#: ``journal_collision`` states none deliberately: its REASON token already
#: names its class. The SDK's own writer forwards the class of the exception it
#: caught (``TortoiseSDK._record_write_failure``), and the door's
#: ``malformed_dsn`` arm is deliberately silent alongside ``journal_collision``
#: (#16159): it raises a bare ``RecordWriteError`` with no SQLSTATE or chain, so
#: its REASON token already names the whole fact and a bucket would only restate
#: it. (``plan_refused`` is NOT one of them: it states
#: the PROJECTOR's class — see :func:`record_write_failure_cause_counts`.) Read the
#: map BESIDE ``RECORD_WRITE_FAILURE_COUNT``, which is the total.)
RECORD_FAILURE_CAUSE_OTHER = "other"

#: ``{cause: count}`` over the life of the process — the channel that makes
#: ``write_failed`` ASKABLE (#12822).
#:
#: WHY A SECOND CHANNEL AND NOT A THIRD METRIC LABEL. ``write_failed`` covers
#: three different faults with three different remedies (a connect, a statement,
#: a commit) and its only trace was the WARNING line, which lives in the
#: platform's log. Six turns of #12822 were spent blocked on one ``flyctl logs``
#: grep because the counter could not be asked; #15094's own suggested scope is
#: this field. A prometheus label would multiply the series by a value set the
#: driver owns (unbounded cardinality), while this map is one dict in process
#: memory with a declared cap — no I/O on ``/health`` (#2850), no new metric
#: contract, and the counts still sum to the refusals that stated a cause.
RECORD_FAILURE_CAUSES: dict[str, int] = {}

#: Serialises the CAP TEST and the increment below (#12822 review). Every other
#: capped map in this module admits under a lock — ``_COMPUTE_LOCK`` (the
#: compute-label loop bound), ``_EGRESS_LOCK`` (`_admit_egress_label`) and
#: ``_WAIT_BOUND_RECENT_LOCK`` — for exactly this reason: ``token not in map``
#: followed by ``len(map) >= CAP`` is a check-then-insert, and
#: ``map[token] = map.get(token, 0) + 1`` is a read-modify-write. Neither is
#: atomic (#2051's class), and the record's write path is driven by a worker
#: POOL (``hosted_api._CAPTURE_EXECUTOR``, up to 8 threads) where refusals arrive
#: in bursts (#11783: 182 in one window). MEASURED without this lock — 4 threads
#: x 25 000 increments summed 72 000-86 000 of 100 000: the map under-reported
#: most when the write path was busiest, which is precisely backwards for the
#: channel that exists to explain a burst. It sits on an already-failed path, so
#: the lock costs nothing that matters.
_RECORD_FAILURE_CAUSE_LOCK = threading.Lock()

#: Longest cause token kept, in characters. A class name plus a SQLSTATE is well
#: under this; the bound exists because nothing reaching this map may be sized by
#: the caller (the same rule as `_IDENTITY_VALUE_LIMIT` on the log line).
RECORD_FAILURE_CAUSE_LIMIT = 60
# #9231 review P2: an armed record write into a lane whose log is NOT a journal.
# SEPARATE from ``RECORD_WRITE_FAILURE_COUNT`` on purpose: this is a DECLINE, not
# a loss. The record is ``replay(journal)``, and these lanes have no journal at
# all — the M2 session-capture extraction lane appends to ``_InMemoryEventLog``
# ("No file I/O, no temp files", by design) and the demo/MCP lanes append to
# scratch files nothing keeps. Nothing is lost, so nothing needs healing; the
# seam refuses to file a row it could never reproduce, and THAT is the whole
# contract. Keeping it in the failure counter made the healthy path read as
# broken: every ``capture_session`` emits extracted records through that lane, so
# ``metrics()["record_write_failures"]`` could never be zero on a working armed
# deployment (#9231 review P2).
#
# ``reason`` vocabulary: ``no_durable_journal`` (the only value today — kept as a
# label, not a bare counter, so a future non-journal lane names itself instead of
# overloading one number).
#
# Single writer: ``record_non_journal_skip`` (the #501/#3677 house shape).
RECORD_NON_JOURNAL_SKIP_COUNT = Counter(
    "tortoise_record_non_journal_skips_total",
    "Armed record writes DECLINED because the lane has no journal by design "
    "(#9231 review P2)",
    ["reason"],
)
# ── #10602: the transport wait bound's OWN breach channel ───────────────────
#: Requests REFUSED because the transport wait bound expired — the `-32009`
#: "the server's wait budget for this request was exceeded" refusal, which is
#: the entire symptom `#10602` is filed about.
#:
#: WHY A COUNTER AND NOT JUST THE ANALYTICS EVENT. `-32009` breaches were
#: emitted to exactly one place: `hosted_api._emit_wait_bound_breach`, a
#: BEST-EFFORT write to the external analytics sink, scheduled on the telemetry
#: pool and swallowed on any failure (``logger.debug``). Two consequences, both
#: measured on `#10602` itself:
#:
#: * The health surface could not report the class. On 2026-11-02T15:44Z
#:   `tortoise_health` answered ``status: "ok"`` while 6/6 single-agent
#:   `tortoise_search` calls were being refused with `-32009`. Finding the P0
#:   therefore required an agent to hand-measure six sequential calls — the
#:   exact work this counter makes unnecessary.
#: * With no analytics sink reachable, a breach left NO in-process trace at all.
#:   A channel that is a no-op when its writer is absent is not an observation.
#:
#: ``status`` itself is deliberately NOT derived from this counter. The rule
#: that ``degraded`` means an OBSERVED probe FAILURE — and that a cumulative
#: counter must never pin a deployment degraded for the life of the process —
#: is recorded at `metrics`'s own `status` mapping and at `hosted_api.health`'s
#: docstring (which cites #10185/#10620 for it). This is an ADDITIVE field
#: beside that verdict, never a rewrite of it.
#:
#: ``surface`` is the SURFACE the refused request was SERVED ON — ``mcp`` for
#: anything under the mounted MCP app, ``rest`` otherwise — NOT the arm that
#: detected it. The distinction is load-bearing: `WaitBoundMiddleware` owns the
#: `/mcp` refusal for a request that stalls BEFORE its SSE response begins, and
#: that pre-SSE stall is served with the JSON-RPC `-32009` body — the exact
#: shape #10602 recorded. Labelling it by ARM would report the P0's own refusal
#: class as `rest`, sending an operator to the REST routes while the failing
#: operation is an MCP tool call. So `WaitBoundMiddleware` classifies with
#: ``_is_jsonrpc_surface`` on the path it serves (label and response body decided
#: by the same predicate), while the MCP dispatch seam passes
#: ``WAIT_BOUND_SURFACE_MCP`` UNCONDITIONALLY — it only ever runs inside the
#: mounted MCP app, so it has no route to classify, and it deliberately cannot
#: import ``hosted_api`` on that path (see its own docstring).
#:
#: Two values, both literals — a FIXED label set by construction. The
#: client-supplied route path and tool name stay where they already were (the
#: analytics prop and the warning log line); putting either on a metric label
#: would let a caller grow this process's label set without bound.
#:
#: The single writer is ``record_wait_bound_breach``, called from each detector's
#: OWN breach decision point BEFORE any telemetry is scheduled — never from
#: inside a scheduled closure, which the pool may drop under exactly the
#: overload that causes breaches (the inert-enforcer shape `#10602` must not
#: recreate).
#: The two surfaces the wait bound is enforced on, spelled ONCE as importable
#: constants. Every writer imports these rather than re-typing the literal, and
#: `record_wait_bound_breach` REFUSES anything else — the docstring's "cannot
#: drift apart" claim is only true if it is enforced, and a writer that spelled
#: its own third literal would otherwise be counted while `/health` kept
#: zero-padding the two it knows, reporting a correct `total` beside a
#: per-surface map that silently omits it (the absent-vs-zero reading this whole
#: channel exists to remove, reproduced one layer down). Both call sites wrap
#: the write in `try/except`, so the refusal below cannot become a new failure
#: mode of the request it measures — the same rule the count write follows.
WAIT_BOUND_SURFACE_MCP = "mcp"
WAIT_BOUND_SURFACE_REST = "rest"
_WAIT_BOUND_SURFACES = (WAIT_BOUND_SURFACE_MCP, WAIT_BOUND_SURFACE_REST)
WAIT_BOUND_BREACH_COUNT = Counter(
    "tortoise_wait_bound_breaches_total",
    "Requests refused because the transport wait bound expired (#10602)",
    ["surface"],
)
# ⛔ INITIALISE BOTH CHILDREN AT IMPORT, so `/metrics` carries the same
# absent-vs-zero guarantee the JSON body gets from `wait_bound_breach_counts`'
# padding — the rule the whole channel is built on (#3253). A labelled counter
# creates a child lazily, on first `.labels()`, so without these two lines
# `generate_latest()` exports NO `{surface="mcp"}` / `{surface="rest"}` series
# until a breach happens, and an operator scraping the exposition cannot tell
# "no breach was measured" from "this build cannot see breaches" — the second
# reading is exactly the false reassurance #10602 exists to remove. Measured on
# the pre-init head in a fresh interpreter: the family's HELP/TYPE lines are
# present and there are ZERO `surface` samples.
#
# The bounded set is what makes this legal: `surface` has two literal values, so
# this declares the entire (finite) child set once instead of guessing at
# unbounded label values. That is the Prometheus client's own guidance —
# "labeled metrics … should provide a way to initialize a child with its default
# value—typically by calling `.labels()`" (client_python/instrumenting/labels/,
# writing_clientlibs/) and the Zen of Prometheus' "export zero-valued series you
# know exist".
for _surface in _WAIT_BOUND_SURFACES:      # bounded by construction
    WAIT_BOUND_BREACH_COUNT.labels(surface=_surface)


# ── the SAME bound breached WITH NO REFUSAL: the STARVED channel (residual of #10602) ──
# A bound breach has two possible outcomes and only ONE of them was observable:
#
#   * the deadline fires while the dispatch is still running -> a legible 504 /
#     `-32009` refusal, counted in `WAIT_BOUND_BREACH_COUNT` above;
#   * NO refusal is substituted and the caller is SERVED the handler's own
#     result (or its exception) after the bound — typically because the loop was
#     blocked, also when the deadline fired and lost the race to a handler that
#     had already finished. Nothing was refused, so nothing in the channel above
#     recorded it.
#
# ⚠️ The counter is about the OUTCOME (served, not refused), not about whether a
# timer callback ran: the `except TimeoutError: if task.done()` arm counts a
# deadline that DID fire. Do not restate it as "the deadline could not fire" —
# that is false for a measured shape.
#
# ⚠️ COVERAGE IS NOT SYMMETRIC ACROSS THE TWO SURFACES, and the payload cannot
# say so per-child, so it is stated here: the `rest` child counts every served-late
# shape EXCEPT a cancelled-after-head one (exclusion 4, below) and, on a #4055
# cold start, a head emitted after the first budget but BEFORE the re-arm
# (exclusion 3 — the drain's lateness is not charged to the request; such a
# caller is reported by neither channel). The `mcp` child
# counts a `mcp`-labelled request the same way — a PRE-SSE stall whose head
# MISSED the budget IS counted as `mcp` (pinned by
# `test_a_head_that_misses_the_bound_is_counted`) — but a streamable-HTTP tool
# call sends its SSE head BEFORE the tool is dispatched, so by the head-in-time
# abstention below (the promise is about when the caller learns something) the
# USUAL starved tool call looks "served in time". The seam that does know the tool
# took 20 s passes no `on_starved` yet. So `mcp: 0` must NOT be read as "no
# starved MCP breach": read `loop_blocks` for a blocked loop and follow the seam
# wiring as the tracked residual. Stating the asymmetry is the minimum; the wiring is a change
# to a seam with its own pinned call shape, not a tweak to this counter.
#
# ⛔ FOUR exclusions make it "served late" rather than "took a while". Three are in
# `WaitBoundMiddleware._count_starved`: (1) a refusal was already SUBSTITUTED —
# the MCP seam refuses by returning its `-32009` result rather than raising, so
# the seam's own claim flag is what keeps a refusal from being reported as a
# served answer; (2) the response HEAD reached the caller inside the bound — the
# promise is about when the caller learns something, so a long-lived SSE stream
# (`GET /mcp`) that closes much later is not a breach. A head that goes out AFTER
# the budget that governed the answer (the re-armed one, when #4055 extended it)
# IS counted: that caller really did wait, and nothing could be refused any more.
# (3) ON A #4055 COLD START, a head emitted after the FIRST budget but BEFORE the
# re-arm is not counted either: the origin published for the started arm is the
# RE-ARMED instant, so that head's delta is negative and the drain's lateness is
# charged to the drain, not to the request. (Measured without the re-armed origin:
# 0.5 s bound, 0.9 s drain, head at ≈0.95 s ⇒ `starved +1`, indistinguishable
# from a genuinely late head.) A caller in that window is reported by neither
# channel.
# The last is on the arm itself: (4) THE REQUEST WAS CANCELLED after a head was
# emitted — the caller took no answer, so that arm raises before counting and the
# class is reported by NEITHER channel. A deliberate gap, not an oversight: a
# deploy cancels every in-flight stream, and booking that as breaches would be
# indistinguishable from a loop-block episode on this very channel.
#
# ⛔ WHY THAT IS A DEFECT AND NOT PEDANTRY (measured 2026-11-17, live sha
# `55ec2c71b165`): a client was answered a **401 at 20.27 s** against a 10 s
# bound. `wait_bound_breaches.total` did not move because that counter is written
# ONLY on the refusal path — no refusal was substituted, so nothing incremented it
# (it is not filtered by status: `record_wait_bound_breach` takes no status at
# all). SEPARATELY, the refusal SHARE (`refusals`, `wait_bound_breach_window()`)
# was blind too: a 401 is in `_WAIT_BOUND_NON_DATA_STATUSES`, which filters the
# ATTEMPT counter that forms the share's denominator. And the return path of
# `mcp_auth.await_under_wait_bound` counted nothing at all, which is what this
# channel adds.
# The same shape reproduces deterministically on a private lane: a 0.05 s bound,
# a handler that blocks the loop 0.4 s and then answers 401 -> `total 0`,
# `attempts 0`, `share null`, and `wait_bound_breaches` unchanged. So the ONE
# field an operator reads to answer "is the bound being honoured?" reports a
# clean zero over a request that breached it 2x (the private-lane repro breaches
# it 8x). That is a false PASS of the
# instrument on the product's own promise.
#
# ⛔ A SEPARATE COUNTER, and it is NOT the breach counter with a new label: the
# breach counter's meaning is "refused", which the runbook and `/health` state,
# and `_WAIT_BOUND_NON_DATA_STATUSES`-class reasoning depends on that being the
# only meaning. A starved answer is the opposite outcome of the same breach —
# the caller was SERVED — so folding them together would make `total` untruthful
# in exactly the incident where the distinction is the diagnosis.
#
# ⛔ AND IT NEVER FEEDS THE #12477 WINDOW / VERDICT, deliberately. The window is
# a REFUSAL share, and its verdict 503s a deployment (and feeds the Fly check).
# A served-but-late answer is not a refusal, and widening the ladder to include
# it is a change to #12477's decision, not to this instrument — the operator
# reading is "the bound is being breached without anyone being refused", which
# is the loop-block/`#3718` class, already verdict-bearing on its own terms
# (`loop_blocks`). If that decision is ever revisited it belongs in #12477's
# home, with the false-red it measured (a healthy deployment failing its own
# deploy gate) in front of whoever revisits it.
WAIT_BOUND_STARVED_COUNT = Counter(
    "tortoise_wait_bound_starved_total",
    "Requests served the handler's own result (or its exception) AFTER the "
    "transport wait bound, with no response head inside that bound and no "
    "refusal substituted — residual of #10602",
    ["surface"],
)
# Same absent-vs-zero rule as the family above: both children exist at import,
# so a `0` on `/metrics` means "no starved breach was measured", never "this
# build cannot see them".
for _surface in _WAIT_BOUND_SURFACES:      # bounded by construction
    WAIT_BOUND_STARVED_COUNT.labels(surface=_surface)


# ── #13173: what happened to the ABANDONED dispatch after a wait-bound refusal ──
# A refusal at the wait bound leaves the dispatch running (#3834's ABANDON
# doctrine). Until now nothing recorded whether that work later landed, failed,
# or was cancelled, so "how often does a refused write land?" was unmeasurable
# from the product's own data. These are the three terminal outcomes the
# abandonment callback can observe. The label set is closed, so both children
# can be initialised at import (same absent-vs-zero rule as the sibling
# wait-bound counters above).
WAIT_BOUND_OUTCOMES = ("landed", "failed", "cancelled")
WAIT_BOUND_OUTCOME_COUNT = Counter(
    "tortoise_wait_bound_abandoned_outcomes_total",
    "Terminal outcomes of dispatches abandoned past the transport wait bound "
    "(#13173)",
    ["surface", "outcome"],
)
for _surface in _WAIT_BOUND_SURFACES:      # bounded by construction
    for _outcome in WAIT_BOUND_OUTCOMES:
        WAIT_BOUND_OUTCOME_COUNT.labels(surface=_surface, outcome=_outcome)

#: Per-tool/route observation beside the labelled counter. Tool and route names
#: are caller-influenced, so this is a CAPPED in-process map rather than a
#: third Prometheus label: admission stops at the cap and overflow folds into
#: ``<other>`` without dropping the count (the #12822 capped-map rule).
_WAIT_BOUND_OUTCOME_TOOL_CAP = 64
_WAIT_BOUND_OUTCOME_TOOL_OTHER = "<other>"
_WAIT_BOUND_OUTCOME_BY_TOOL: dict[str, dict[str, int]] = {}
_WAIT_BOUND_OUTCOME_LOCK = threading.Lock()


# ── #12477: the SAME channel, read as a WINDOW instead of a lifetime total ──
# The counter above is cumulative since process start, and `status` deliberately
# does not derive from it: a total that never resets would pin a deployment
# `degraded` for the life of the process (#10185's forever-red / #10620). That
# rule is right about TOTALS and does not apply to a WINDOW: a breach in the
# last two minutes is a request the product REFUSED a moment ago, which is a
# failure observable NOW — the exact reading `status` is reserved for.
#
# WHY IT IS NEEDED (measured 2026-11-13, tortoise#12477): with
# `wait_bound_breaches.total` at 8 and a live 504 "wait budget exceeded" on
# `POST /v1/agent/signup`, `/health` answered `status: "ok"`, `db.ok: true` and
# the platform reported `2/2 checks passing` while every data request timed out.
# The cumulative total alone cannot distinguish that state from a breach cleared
# an hour ago, so no reader could fold it into a verdict — which is why the
# deployment read green over an unusable data plane. The window is that
# distinction.
#
#: Default window (seconds) in which a refusal counts as a live failure. Env
#: ``TORTOISE_WAIT_BOUND_HEALTH_WINDOW_S``.
WAIT_BOUND_HEALTH_WINDOW_S = 120.0
#: Width of one bucket inside that window (seconds). Buckets exist so the window
#: can be pruned without keeping one timestamp per request (a busy plane sees
#: thousands) and so the payload can show WHETHER refusals were sustained —
#: they are a diagnostic, never the verdict.
WAIT_BOUND_HEALTH_BUCKET_S = 10.0
#: ⛔ THE VERDICT IS A SHARE, AND THIS IS THE THIRD DESIGN OF THIS TERM — the
#: two that came before it were both wrong in ways only a measurement showed:
#:
#:   1. An absolute COUNT over the window (10 in 120 s). A count is a rate with
#:      the *traffic volume* baked in, so it is blind exactly where it matters:
#:      #12477's two traces measured the same failure at 3.5/min and 17/min.
#:   2. A DENSITY (6 of 12 buckets holding a refusal). Measured WRONG the other
#:      way: a bucket is filled if ANY call in it breaches, so at the repo's own
#:      DESIGNED breach rate (~2.1% of calls, #10185) a healthy box crosses the
#:      density threshold as traffic rises — 20% of polls at 120 calls/min, 92%
#:      at 300, 100% at 600 (crossover ~3.3 req/s). A gate that reds a healthy
#:      deployment fails every deploy, which is the failure #12477's own
#:      rationale names as "just as useless" as the original blindness.
#:
#: What is actually invariant is the RATIO. A designed long call breaches the
#: bound for ~2.1% of traffic at ANY volume; a plane that is falling over
#: refuses most of what it is offered — measured 2026-11-13 20:06-20:12Z, where
#: every authenticated data request 504'd while `/health` itself refused half the
#: time. So the term is ``breaches / attempts`` over the window, and it needs an
#: OFFERED-TRAFFIC denominator, which is why `record_wait_bound_attempt` exists
#: beside `record_wait_bound_breach`: without it a low-traffic outage and a
#: high-traffic healthy minute are indistinguishable.
#:
#: Env ``TORTOISE_WAIT_BOUND_HEALTH_MIN_SHARE`` (0 disables the term).
WAIT_BOUND_HEALTH_MIN_SHARE = 0.5
#: Refusals are only a verdict once there is a sample worth dividing by: below
#: this many attempts in the window the share is reported and NOT decided
#: (``refusing: None``), because 1 refusal out of 1 attempt says nothing about a
#: plane. Env ``TORTOISE_WAIT_BOUND_HEALTH_MIN_ATTEMPTS``.
WAIT_BOUND_HEALTH_MIN_ATTEMPTS = 5
#: Per-surface monotonic timestamps of recent breaches — for `last_breach_age_s`
#: only. Bounded (``maxlen``) so a breach storm cannot grow the process's
#: memory; old entries are also pruned by AGE on read, so the bound is memory,
#: never staleness.
_WAIT_BOUND_RECENT: dict[str, deque[float]] = {
    _s: deque(maxlen=1024) for _s in _WAIT_BOUND_SURFACES}
#: How many REFUSED control-plane requests (a `/health` or `/liveness` poll the
#: transport bound could not run inside its deadline) inside the window mean the
#: process is failing. Env ``TORTOISE_WAIT_BOUND_HEALTH_MIN_CONTROL_REFUSALS``;
#: ``0`` disables the arm.
#:
#: ⛔ TWO, NOT ONE, and not many: a single refused health poll is a real signal
#: (the handler does NO I/O, so a healthy box cannot fail to run it in 10 s), but
#: a deploy's own cold-start seconds can produce one, and a gate that reds on a
#: single cold-start poll fails deploys. Two inside two minutes is a process that
#: cannot run its own no-I/O handler, which is exactly the 2026-11-13 wedge
#: (`/health` itself 504'd half the time).
#:
#: This is a SEPARATE arm from the data share on purpose (#12477 review round 5):
#: control traffic must stay out of the share's DENOMINATOR (12 served polls
#: beside 10 refused data requests would read 0.455 → green over a refusing
#: plane), but a control REFUSAL must still be a verdict — otherwise a quiet box
#: reads green on the incident's own shape (measured: 2 refused signups + 8
#: refused `/health` polls → `share 1.0, refusing None` → 200).
WAIT_BOUND_HEALTH_MIN_CONTROL_REFUSALS = 2
#: Control-plane refusal timestamps inside the window.
_WAIT_BOUND_CONTROL_RECENT: deque[float] = deque(maxlen=256)
#: Per-surface ``{bucket_index: [attempts, breaches]}``. The bucket dict is
#: bounded by AGE (at most ``window/bucket + 2`` keys), so counting every
#: request costs one integer increment and cannot grow the process's memory —
#: which a per-request timestamp deque could not promise on a busy plane.
_WAIT_BOUND_BUCKETS: dict[str, dict[int, list[int]]] = {
    _s: {} for _s in _WAIT_BOUND_SURFACES}
_WAIT_BOUND_RECENT_LOCK = threading.Lock()


def wait_bound_health_window_s() -> float:
    """Resolve the recent-breach window (seconds); ``<= 0`` disables the term.

    A malformed value falls back to the default with a warning rather than
    raising: this is read on the liveness path, whose contract is that it always
    answers.
    """
    raw = os.environ.get("TORTOISE_WAIT_BOUND_HEALTH_WINDOW_S")
    if raw is None or raw.strip() == "":
        return WAIT_BOUND_HEALTH_WINDOW_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "TORTOISE_WAIT_BOUND_HEALTH_WINDOW_S=%r is not a number — using "
            "the default %.0fs", raw, WAIT_BOUND_HEALTH_WINDOW_S)
        return WAIT_BOUND_HEALTH_WINDOW_S
    if not math.isfinite(value):
        logger.warning(
            "TORTOISE_WAIT_BOUND_HEALTH_WINDOW_S=%r is not finite — using the "
            "default %.0fs", raw, WAIT_BOUND_HEALTH_WINDOW_S)
        return WAIT_BOUND_HEALTH_WINDOW_S
    return max(0.0, value)


def _resolve_positive_int_env(name: str, default: int) -> int:
    """Parse an int-valued env knob, never raising, never trusting ``inf``.

    ``int(float("inf"))`` raises :class:`OverflowError`, which is NOT a
    ``ValueError`` — a reader promise of "never raises" that only catches
    ``(TypeError, ValueError)`` is false for the single most intuitive way to
    say "no limit" (``inf``), and an escaping ``OverflowError`` from the liveness
    resolver answers 503 on a HEALTHY box for as long as the env is set.
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError("not finite")
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        logger.warning("%s=%r is not a finite number — using the default %d",
                       name, raw, default)
        return default


def _resolve_unit_share_env(name: str, default: float) -> float:
    """Parse a 0..1 share knob; ``0`` disables, garbage falls back to default."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
        if not math.isfinite(value) or value < 0 or value > 1:
            # A SHARE IS A FRACTION. ``5`` (or ``inf``) is not a stricter
            # setting, it is an unreachable one — a term that can never fire
            # while looking armed.
            raise ValueError("not a share")
    except (TypeError, ValueError):
        logger.warning("%s=%r is not a usable share — using the default %.2f",
                       name, raw, default)
        return default
    return value


def wait_bound_health_min_share() -> float:
    """Resolve the refusal SHARE that means the door is failing; ``0`` disables.

    Env ``TORTOISE_WAIT_BOUND_HEALTH_MIN_SHARE``.
    """
    return _resolve_unit_share_env("TORTOISE_WAIT_BOUND_HEALTH_MIN_SHARE",
                                   WAIT_BOUND_HEALTH_MIN_SHARE)


def wait_bound_health_min_attempts() -> int:
    """Resolve the smallest attempt sample a share may be decided on.

    Env ``TORTOISE_WAIT_BOUND_HEALTH_MIN_ATTEMPTS``; ``0`` decides on any sample.
    """
    return _resolve_positive_int_env("TORTOISE_WAIT_BOUND_HEALTH_MIN_ATTEMPTS",
                                     WAIT_BOUND_HEALTH_MIN_ATTEMPTS)


def record_wait_bound_attempt(surface: str) -> None:
    """Count ONE request offered to the transport wait bound (#12477).

    Called at the transport seam for every request the bound applies to, so the
    refusal verdict has a denominator that is about TRAFFIC rather than about
    time. Never raises beyond surface validation, never does I/O, and costs one
    integer increment: the refusal path must not pay for its own observation.
    """
    if surface not in _WAIT_BOUND_SURFACES:
        raise ValueError(f"#12477: unknown wait-bound surface {surface!r}")
    index = int(time.monotonic() // max(1.0, WAIT_BOUND_HEALTH_BUCKET_S))
    with _WAIT_BOUND_RECENT_LOCK:
        _prune_wait_bound_buckets(surface, index)
        bucket = _WAIT_BOUND_BUCKETS[surface].setdefault(index, [0, 0])
        bucket[0] += 1


def wait_bound_health_min_control_refusals() -> int:
    """Resolve the refused-control-poll threshold; ``0`` disables the arm.

    Env ``TORTOISE_WAIT_BOUND_HEALTH_MIN_CONTROL_REFUSALS``.
    """
    return _resolve_positive_int_env(
        "TORTOISE_WAIT_BOUND_HEALTH_MIN_CONTROL_REFUSALS",
        WAIT_BOUND_HEALTH_MIN_CONTROL_REFUSALS)


def record_wait_bound_control_breach(at: float | None = None) -> None:
    """Remember ONE refused control-plane request (``/health``, ``/liveness``).

    A SEPARATE channel from :func:`record_wait_bound_breach_recent` because it
    answers a different question: not "what share of data traffic was refused",
    but "could the process run its own no-I/O handler at all". It never enters
    the data share's numerator or denominator (see
    :data:`WAIT_BOUND_HEALTH_MIN_CONTROL_REFUSALS`).
    """
    stamp = time.monotonic() if at is None else float(at)
    with _WAIT_BOUND_RECENT_LOCK:
        _WAIT_BOUND_CONTROL_RECENT.append(stamp)


#: #12477: registered by the APP (`hosted_api._start_liveness`) so this module
#: never imports it. Returns True while a one-time cold-start load is in flight.
#: ⛔ `Callable[[], bool]`, never the BUILTIN `callable`: `callable` is a function,
#: not a type, so annotating with it is not a narrower or looser claim — it is not
#: a claim at all, and `mypy tortoise/` refuses the file (`valid-type`, #12644).
_COLD_START_SOURCE: Callable[[], bool] | None = None


def set_cold_start_source(source) -> None:
    """Register (or clear, with ``None``) the cold-start predicate (#12477).

    A zero-I/O reader of "is a one-time setup load in flight", consulted on the
    breach path by BOTH arms. Registered rather than imported: this module is
    imported by the 9090 listener, which must never import the app.
    """
    global _COLD_START_SOURCE
    _COLD_START_SOURCE = source


def _cold_start_in_flight() -> bool:
    """True while a one-time load is warming the process; never raises."""
    source = _COLD_START_SOURCE
    if source is None:
        return False
    try:
        return bool(source())
    except Exception:
        return False


def record_wait_bound_breach_recent(surface: str, at: float | None = None) -> None:
    """Remember ONE breach timestamp for :func:`wait_bound_breach_window`.

    ``at`` is a test seam (monotonic). Never raises beyond the surface
    validation the caller already performs, and never touches I/O: the refusal
    path must not pay for its own observation.
    """
    if surface not in _WAIT_BOUND_SURFACES:
        raise ValueError(f"#12477: unknown wait-bound surface {surface!r}")
    stamp = time.monotonic() if at is None else float(at)
    index = int(stamp // max(1.0, WAIT_BOUND_HEALTH_BUCKET_S))
    with _WAIT_BOUND_RECENT_LOCK:
        _WAIT_BOUND_RECENT[surface].append(stamp)
        _prune_wait_bound_buckets(surface, index)
        bucket = _WAIT_BOUND_BUCKETS[surface].setdefault(index, [0, 0])
        bucket[1] += 1


def _prune_wait_bound_buckets(surface: str, newest_index: int) -> None:
    """Drop buckets older than the window — ON WRITE, not only on read.

    ⛔ The read-side prune alone is not a bound. #12477 review round 5: a process
    whose 9090 listener never bound (`start_health_listener` returns ``None`` and
    nothing polls `/health`) never calls :func:`wait_bound_breach_window`, so the
    dict grew one key per 10 s bucket for the life of the process (~17 k/day)
    while the comment claimed it "cannot grow the process's memory". Pruning here
    costs a scan of at most ``window/bucket + 2`` keys on the write path.
    """
    try:
        keep = int(wait_bound_health_window_s()
                   // max(1.0, WAIT_BOUND_HEALTH_BUCKET_S)) + 2
    except Exception:
        keep = 14
    buckets = _WAIT_BOUND_BUCKETS[surface]
    if len(buckets) > keep:
        for old_index in [i for i in buckets if i < newest_index - keep]:
            del buckets[old_index]


def wait_bound_breach_window(window_s: float | None = None) -> dict:
    """Refusals against OFFERED TRAFFIC inside the recent window (#12477).

    ``{"window_s": W, "total": n, "by_surface": {...}, "attempts": n,
    "share": x|None, "last_breach_age_s": x|None, "buckets": k,
    "buckets_total": B, "min_share": s, "min_attempts": a, "enabled": bool,
    "refusing": bool|None, "error": None}`` — every key on EVERY return,
    including the error arms, so a consumer can read ``refusing`` without a
    ``KeyError`` on a degraded read.

    ⛔ ``refusing`` IS A SHARE (``total / attempts``), never a count or a
    density: those two are functions of traffic volume, and this repo's own
    measured breach rate (~2.1% of calls) makes any traffic-dependent threshold
    either blind on a quiet box or red on a busy healthy one. See
    :data:`WAIT_BOUND_HEALTH_MIN_SHARE`. ``None`` means NOT DECIDED (too few
    attempts to divide by, or the term disabled) — the listener treats a share it
    cannot decide as no evidence of health, while ``/health`` reports it.

    ⛔ NEVER RAISES, for the same contract reason as
    :func:`wait_bound_breach_counts`: its readers are ``/health`` (which promises
    never to 5xx) and the ``/healthz`` listener (which must answer even while the
    app is wedged). A failed read reports ``total: None`` with an ``error``,
    never a padded zero (the ``#3253`` rule).

    ``window_s`` resolves from :func:`wait_bound_health_window_s` when omitted.
    A window of ``0`` disables the term and reports ``total: 0`` with
    ``enabled: false`` — distinguishable from a measured zero.

    ⚠️ The window is BUCKET-granular (±one bucket, 10 s): counts live in a
    ``{bucket: [attempts, breaches]}`` dict so a per-request denominator costs
    one integer increment and cannot grow the process's memory. A refusal up to
    one bucket older than the window edge can therefore be included — the error
    is bounded and one-directional, and it is the price of a denominator that
    works at any traffic volume.
    """
    try:
        window = wait_bound_health_window_s() if window_s is None else float(window_s)
    except Exception as exc:
        return _wait_bound_error(f"wait_bound window unreadable: "
                                 f"{type(exc).__name__}", window=None)
    if not math.isfinite(window) or window <= 0:
        return {"window_s": window, "total": 0,
                "by_surface": dict.fromkeys(_WAIT_BOUND_SURFACES, 0),
                "attempts": 0, "share": None, "last_breach_age_s": None,
                "control_refusals": 0, "min_control_refusals": 0,
                "control_refusing": False,
                "buckets": 0, "buckets_total": 0, "enabled": False,
                "min_share": 0.0, "min_attempts": 0, "refusing": None,
                "error": None}
    try:
        now = time.monotonic()
        bucket_s = max(1.0, float(WAIT_BOUND_HEALTH_BUCKET_S))
        oldest_index = int((now - window) // bucket_s)
        newest_index = int(now // bucket_s)
        by_surface = dict.fromkeys(_WAIT_BOUND_SURFACES, 0)
        attempts = 0
        buckets: set[int] = set()
        newest: float | None = None
        min_control = wait_bound_health_min_control_refusals()
        with _WAIT_BOUND_RECENT_LOCK:
            while (_WAIT_BOUND_CONTROL_RECENT
                   and _WAIT_BOUND_CONTROL_RECENT[0] < now - window):
                _WAIT_BOUND_CONTROL_RECENT.popleft()
            control_refusals = len(_WAIT_BOUND_CONTROL_RECENT)
            for surface in _WAIT_BOUND_SURFACES:
                # PRUNE BY AGE (bucket index), never by position: the dict is
                # keyed by absolute bucket, so a stale key is a fact, not an
                # ordering assumption.
                for index in [i for i in _WAIT_BOUND_BUCKETS[surface]
                              if i < oldest_index]:
                    del _WAIT_BOUND_BUCKETS[surface][index]
                for index, (offered, breach) in (
                        _WAIT_BOUND_BUCKETS[surface].items()):
                    attempts += offered
                    by_surface[surface] += breach
                    if breach:
                        buckets.add(index)
                stamps = _WAIT_BOUND_RECENT[surface]
                kept = deque((t for t in stamps if t >= now - window),
                             maxlen=stamps.maxlen)
                _WAIT_BOUND_RECENT[surface] = kept
                if kept:
                    # a MAX over the kept stamps — the deque's last element is
                    # only the last APPENDED, and the filter above exists
                    # because that need not be the newest.
                    surface_newest = max(kept)
                    newest = (surface_newest if newest is None
                              else max(newest, surface_newest))
    except Exception as exc:
        logger.warning("#12477: wait-bound window unreadable: %r", exc)
        return _wait_bound_error(f"wait_bound window unreadable: "
                                 f"{type(exc).__name__}", window=window)
    total = sum(by_surface.values())
    min_share = wait_bound_health_min_share()
    min_attempts = wait_bound_health_min_attempts()
    # ⛔ A SHARE CANNOT EXCEED 1. The numerator can outrun the denominator only
    # through an OFF-HTTP breach (an MCP call whose dispatch seam owns its count
    # with no middleware attempt beside it), and publishing `5.0` on `/health`
    # makes every dashboard that renders `share*100` print 500% (#12477 review
    # round 10: 5 seam breaches + 1 served attempt measured `share=5.0`). The
    # verdict is unaffected (it needs >= 0.5), so this is a published-value
    # contract, and the clamp is the truthful statement of "all of the demand in
    # this window was refused".
    share = (min(1.0, total / attempts)) if attempts else None
    # ``None`` while below the sample floor: a share of 1/1 is not a measurement.
    if share is None or attempts < min_attempts:
        refusing = None
    elif min_share <= 0:
        refusing = None          # the term is disabled, and says so
    else:
        refusing = bool(share >= min_share)
    control_refusing = bool(min_control > 0 and control_refusals >= min_control)
    return {"window_s": window, "total": total,
            "by_surface": by_surface,
            "attempts": attempts, "share": share,
            # a REFUSED control poll is its own evidence (round 5): out of the
            # share's denominator, IN as this separate verdict.
            "control_refusals": control_refusals,
            "min_control_refusals": min_control,
            "control_refusing": control_refusing,
            "last_breach_age_s": (None if newest is None
                                  else round(max(0.0, now - newest), 2)),
            # buckets reachable across (now-window, now] is a SPAN, not a
            # quotient: 120s of 10s buckets touches 13 distinct indices.
            "buckets": len(buckets),
            "buckets_total": newest_index - oldest_index + 1,
            "enabled": True, "min_share": min_share,
            "min_attempts": min_attempts, "refusing": refusing, "error": None}


def _wait_bound_error(message: str, *, window: float | None) -> dict:
    """One error shape, every key present, `refusing: None` (not False)."""
    return {"window_s": window, "total": None, "by_surface": None,
            "attempts": None, "share": None, "last_breach_age_s": None,
            "control_refusals": None, "min_control_refusals": None,
            "control_refusing": None,
            "buckets": None, "buckets_total": None,
            "enabled": window is not None, "min_share": None,
            "min_attempts": None, "refusing": None, "error": message}


def reset_wait_bound_breach_window() -> None:
    """Clear the recent-breach window AND its attempt denominator.

    Both halves go together: a window that kept its attempts would report the
    refusals of a cleared counter against the traffic of the old one, i.e. a
    share that never happened.
    """
    with _WAIT_BOUND_RECENT_LOCK:
        for surface, stamps in _WAIT_BOUND_RECENT.items():
            _WAIT_BOUND_RECENT[surface] = deque(maxlen=stamps.maxlen)
            _WAIT_BOUND_BUCKETS[surface] = {}
        _WAIT_BOUND_CONTROL_RECENT.clear()


# #10749: an MCP health probe that answered `status="unknown"` because its cold-start allowance
# was CLAMPED under the transport bound it is served under — an honest non-answer, in place of the
# transport's `-32009 "wait budget exceeded"` (which reads as "the queue is busy").
#
# ⛔ WHY IT NEEDS A COUNTER AT ALL. The clamp CONVERTS a counted symptom into an uncounted one: a
# slow store no longer breaches the transport bound (so `WAIT_BOUND_BREACH_COUNT` above stops
# rising, by design), `errors` is reached from the `graph_size` arm of `metrics()`, from the
# standalone `serve_health` handler's 500 path and from `mcp_server._safe`'s except for ANY tool
# exception (none of the three is this shape — fresh review of the final head, P3: the earlier cut
# said `serve_health` was the graph-size arm's ONLY other caller, which under-counted the writers and
# would have left an operator unable to account for a rise caused by ordinary tool errors), and the
# `mcp_tool_call`
# telemetry row now classifies as `ok` — NOT because the payload lacks a top-level `error` string
# (key presence is explicitly not the discriminator: a successful write may carry a user prop
# literally named `error`, which is why #3926 made `_SafeError` a dict subclass), but because the
# clamped report is a plain dict that matches no recorded `_safe` failure. The per-call `setup_timeout_clamped` marker is enough for a CALLER and useless to an operator, so
# without this counter "how often is health degraded to unknown?" has no answer anywhere — the same
# shape of blindness #10602 removed for refusals.
#
# ⛔ AND IT COUNTS THE DEGRADATION, NOT THE CLAMP. The clamp is applied on essentially EVERY
# seam-served call: while the seam enforces the bound `remaining <= 10.0 s`, and an unclamped
# 20.0 s allowance needs `remaining > 26.5 s`, so a healthy store answering in 50 ms is clamped
# too. Counting the APPLICATION would therefore make this key a health-CALL counter — it would
# read 100 % on a perfectly healthy process and a genuine degradation would still move nothing,
# which is the blindness this counter exists to remove.
#
# ⛔ AND UNOBSERVED ALONE IS NOT ENOUGH EITHER. The increment needs a CONJUNCTION, both halves
# load-bearing: the probe came back UNOBSERVED (`db["observed"] is False`, #3683's bit for "never
# reached the reachability query") **and** its `error` carries the SETUP-TIMEOUT spelling
# (`_PROBE_SETUP_TIMEOUT_MSG`). The spelling half exists because `observed=False` is also how a
# saturated single-slot worker reports a REFUSED submission (`_WorkerBacklogFull`): there the store
# may be perfectly fast and the identical call would be `unknown` under the unclamped 20.0 s
# allowance too, so the clamp cost nothing and counting it would send an operator to the wrong
# remedy (narrow the allowance instead of adding probe capacity). ⛔ It does NOT read `0` on every
# process whose stores answer (fresh review of the final head, P2): a dispatch that had already
# spent more than `bound - reserve` grants the probe a hard 0.0 s, so a store answering in
# milliseconds still comes back unobserved and raises this key — there the remedy is the dispatch's
# pre-handler latency, not the store and not the knob. A submission QUEUED behind an occupied single
# probe slot and never run for its whole allowance spells the same way too (re-review P2), and THERE
# the remedy IS probe capacity. So: this counter does not name a cause it cannot separate — read
# `record_health_setup_clamp` for the four and their remedies. It is also NOT simply
# "the aggregate of `setup_timeout_clamped` AND `status="unknown"`", because a backlog refusal
# satisfies both of those and is deliberately excluded. Unlabelled on purpose: the value is a single
# fact, and a plain `Counter` is exported at 0 the moment it is registered, so the absent-vs-zero
# rule the channel above is built on needs no child initialisation here.
HEALTH_SETUP_CLAMPED_COUNT = Counter(
    "tortoise_health_setup_clamped_total",
    "MCP health probes left UNOBSERVED on the SETUP-TIMEOUT spelling by a CLAMPED cold-start "
    "allowance (#10749) — NOT every clamped call, and NOT a backlog refusal the clamp did not "
    "cause. It does NOT assert the store was slow: a probe granted a hard 0.0 s, or one queued "
    "behind an occupied probe slot, counts here too",
)
# #10515: a LEGITIMATE revision was refused by `update_point`'s ABSENT arm.
#
# The arm itself is #10119's and is correct: an id absent from the live graph at
# THIS read gets no journal row, no epoch delta and no `_dirty_roots` entry, so a
# TYPO cannot strand the instance out of its dream cycle. What it cannot do is
# tell the typo from the OTHER state that produces the same read — an id the
# JOURNAL knows but the LIVE graph does not hold (a rebuild in flight) — and both
# used to leave exactly nothing behind: no log line, no counter. The caller got
# the documented `{}` and cannot tell which happened; pre-#10470 the revision was
# at least DURABLE (a `PointRevised` a replay would pick up), post-#10470 it lands
# nowhere.
#
# `reason` vocabulary, and it names WHY the read could not distinguish the two:
#
# * ``journal_known`` — the journal carries the id, the live graph does not. The
#   revision is real and was dropped; a replay that has not caught up is the
#   window (#7405's rebuild).
# * ``graph_unavailable`` — the graph's key could not be CONFIRMED
#   (`_graph_presence` answered False/None: a rebuild replaced it, or the probe
#   could not run). The write cannot be judged absent-vs-present, so it is
#   reported rather than assumed absent.
#
# * ``journal_unreadable`` — a journal IS configured and its read FAILED
#   (permissions, I/O, a path removed mid-flight). "Unjudged" is not "a typo":
#   nothing can tell what was lost, so it is reported rather than folded into
#   silence. A journal-less lane is NOT this — with no replay source nothing can
#   be judged lost, and that path stays silent. Nor is a journal FILE that is
#   merely not there yet (the ordinary early-life lane): a path is only called
#   removed mid-flight when the journal's own sidecar proves it CARRIED records,
#   so this label counts a gone replay source rather than every typo on a lane
#   whose journal has not been written yet (#10543 review round 7, finding 2).
#
# The typo path is NOT counted and NOT logged: absent from the graph AND from the
# journal is the one shape #10119 handled, and turning it into an alarm is
# indicator 2 of #10515.
#
# Single writer: `TortoiseSDK._report_absent_revision` (the #501/#3677 house
# shape).
SILENT_REVISION_LOSS_COUNT = Counter(
    "tortoise_silent_revision_loss_total",
    "update_point calls refused by the ABSENT arm for an id the journal knows, "
    "or while the graph key could not be confirmed (#10515)",
    ["reason"],
)
# #9307 review F1: an armed write whose journal append SUCCEEDED but could not
# PROVE the record's position — `EventLog.append` returned ``None``. Its own
# counter, because it is neither of the two above:
#
# * not a LOSS, so not ``RECORD_WRITE_FAILURE_COUNT``: the record IS in the
#   journal, and a later `replay` writes the missing `journal_event` row. That
#   counter's zero must keep meaning "no record row was lost" on a healthy
#   deployment (the same reason #9231 split the non-journal decline out of it);
# * not a NON-JOURNAL lane, so not ``RECORD_NON_JOURNAL_SKIP_COUNT``: the lane
#   HAS a journal, and the four ontology layers ARE written — only the layer-1
#   position row is missing.
#
# The population is the ``None`` bullets of `EventLog.append`: a tail that could
# not be sized, a cross-process lock that could not be taken, a journal that
# could not be counted, a peer writing unserialised inside the window, an inode
# swapped under the path. Two of those are documented as REPEATABLE windows on a
# large journal (#9252), so this is not a one-record curiosity — and before this
# counter existed, "layer 1 was written for this record" and "layer 1 was
# skipped because the append could not prove its position" were
# indistinguishable at every observable surface. That is #9078's own class of
# invisible gap re-entering through a door the deferral never named.
#
# Single writer: ``record_position_unproven`` (the #501/#3677 house shape).
RECORD_POSITION_UNPROVEN_COUNT = Counter(
    "tortoise_record_position_unproven_total",
    "Armed record writes whose journal append could not prove its position, so "
    "layer 1 got no row until a replay (#9307 review F1)",
)
# #9548: the record's POSITIVE channel — writes that actually reached Postgres.
#
# WHY a fourth record counter (#9548 review, measured on the deployment): the
# three above are ALL failure/decline channels, so every read of the record's
# health was `{}` whether it was writing fine or had never been reached. That is
# not a cosmetic gap: `{}` was the evidence offered for indicator (b) of #9548
# (`record_write_failures` = 0) while indicator (a) — "a captured session writes
# `journal_event` + `point` rows" — had no reader at all, so the P0 was closed on
# an empty object and reopened when `{}` turned out to mean "no write was
# attempted". A zero-failure counter is an ABSENCE, and absence is not evidence
# of success (#9307's own lesson, one channel over; the same reason a monitoring
# read that could not answer is published as ``None``, never as ``0``).
#
# The count is the number of live writes whose transaction this process
# COMMITTED. It is deliberately NOT `RecordWriteOutcome.APPLIED`: that value says
# "the plan materialized and every statement ran on the caller's connection" —
# the seam has not committed at that point, so an APPLIED-but-uncommitted write
# counted here would report the record working from a transaction that was later
# rolled back. Single writer: ``record_write_applied`` (the #501/#3677 house
# shape), called by ``record_writer.write_live_record`` immediately after its own
# ``commit()`` returns.
#
# It is a COUNTER, not a gauge, so the surface answers "has this process ever
# written, and how many" — which is what a capture-then-read check needs — and
# it resets with the process, like every other counter here. The companion
# instant (:func:`record_last_write_at`) is what makes an OLD write
# distinguishable from a live one, since a counter alone cannot say WHEN.
RECORD_WRITE_APPLIED_COUNT = Counter(
    "tortoise_record_writes_applied_total",
    "Armed record writes whose transaction this process COMMITTED to the record "
    "(#9548) — the positive channel beside the three failure/decline counters",
)
# #4095: an allowlist-dropped telemetry key — the same loss class as the audit
# drop above, and the exact defect #3821 fixed half-way. #3821's choke point
# (``hosted_api._report_unregistered``) counts, warns once per site and never
# forwards, but its ``_TELEMETRY_DROP_COUNTS`` structure had NO production
# reader: it is process-local, lost on every deploy, and was read only by
# ``tests/test_telemetry_registration.py``. So the "always counts" guarantee
# was observable in tests and nowhere else — #3677's loss class ("a signal with
# no channel") re-created one layer up, exactly the D5a lesson from #3997.
#
# Single writer: ``record_telemetry_drop`` (the #501/#3677 house shape — the
# emit path never touches the metric object directly), so the label shape lives
# in one place. It rides ``metrics()`` for the SAME reason #7924's audit drop
# does: the HOSTED app exposes no ``/metrics`` route, so the health dict is the
# surface the fleet actually serves (``mcp_server.tortoise_health`` →
# ``monitoring.metrics``), and ``/metrics`` carries the text form wherever a
# scrape exists (``tortoise health-server``).
TELEMETRY_DROP_COUNT = Counter(
    "tortoise_telemetry_drops_total",
    "Telemetry keys dropped by an allowlist filter, by site (#4095)",
    ["site"],
)
# BOUNDED CARDINALITY, owned HERE and not delegated to the caller: the label is
# rendered by ``hosted_api`` from a code-literal ``(where, subject)`` pair at
# every call site TODAY, but one of them feeds request-body FIELD NAMES into the
# fingerprint, and a future site could derive the whole label from traffic. Past
# the cap every further site folds into ONE shared child, so an authenticated
# caller cannot grow the Prometheus child set (a scrape-cost bug) by sending
# unique unknown field names — the ``EGRESS_*`` doctrine.
TELEMETRY_DROP_MAX_SITES = 64
#: Where excess site labels fold. A real label can never RENDER as this value:
#: ``hosted_api._telemetry_drop_site_label`` always joins two parts with ``|``,
#: so every admitted label contains one and this sentinel is unreachable by
#: construction (unlike the compute twin's ``__other__``, whose collision with a
#: legitimate label the #5420 comment has to reason about).
TELEMETRY_DROP_OTHER = "<other>"
#: Sites admitted so far. Membership IS the cap registry, so a warm site costs
#: one set lookup with no lock (the common case: drops are rare, and the same
#: few sites repeat); the lock is taken only while ADMITTING a new site.
_TELEMETRY_DROP_SITES: set[str] = set()
_TELEMETRY_DROP_SITE_LOCK = threading.Lock()
# #3498 item 1: event-loop LAG = how late each heartbeat tick actually fired
# relative to its requested interval. The heartbeat (below) already proves the
# loop is SCHEDULING; this histogram records HOW FAR off schedule it is, so a
# residual on-loop stall is measurable rather than only visible as a stale
# timestamp. Buckets span sub-millisecond jitter to a multi-second freeze.
LOOP_LAG = Histogram(
    "tortoise_event_loop_lag_seconds",
    "Event-loop scheduling lag per heartbeat tick (#3498)",
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)


# ── #4491: EGRESS (response bytes) per org — the network cost dimension ───
#
# #4491: inbound bytes were the ONLY byte accounting in the hosted API, and
# only as a DoS cap (the `content-length` guard on the manifest route) — a
# safety bound, not a cost metric. NOTHING counted outbound bytes, so the
# network cost of serving a read-heavy org (retrieval/ask result sets, graph
# read, export) had no signal at all while reads are free by decision
# (`product/pricing.json` -> `billing.reads_free: true`).
#
# SHAPE — constrained by the #5045 consolidation comment on #4491, which asks
# for egress to become a DECLARED dimension of one metering substrate "rather
# than a sixth separate counter": ONE writer (``record_egress``) owns the unit
# (bytes), the attribution key (org) and the route class, so a dimension
# registry can enumerate it later without a call-site sweep, and no caller
# touches a metric object directly (the #501/#3677 house shape). No endpoint,
# no quota, no cap, no price — this measures; it does not price.
#
# BOUNDED CARDINALITY: both labels are capped and everything past the cap folds
# into ONE shared child — the ``_TELEMETRY_DROP_COUNTS`` doctrine in
# ``hosted_api``. Without the cap, unknown traffic (or a fleet of orgs) grows
# the Prometheus child set without bound, which is a scrape-cost bug, not a
# measurement.
#
# ROUTE LABELS SIT ON TWO AXES: the ROUTE axis is CODE LITERAL (a FastAPI route
# template ``/v1/points/{pid}`` or a declared mount prefix — see
# ``hosted_api._EGRESS_DECLARED_PREFIXES``), which traffic can never add a child
# to; the DERIVED axis is REQUEST-derived and therefore UNTRUSTED (a path that
# matched no route). ``EGRESS_MAX_PATHS`` / ``EGRESS_MAX_DERIVED_PATHS`` bound
# them separately, and each has one shared overflow child.
#
# WHY NOT ONE REGISTRY (measured): the live app already carried 121 templates, so
# a single 128-slot registry left ~7 slots for unknown traffic — an
# unauthenticated client could fill them with distinct paths and fold REAL routes
# (and the size histogram) into ``__other__`` for the whole process.
#
# TWO MEASURED HOLES IN THAT SPLIT ALONE, both closed here:
#   * one label STRING could be emitted from either axis, so a request-derived
#     label could be written into a template's series — and the histogram
#     carries no org label, which made that contamination cross-tenant. The
#     ``origin`` label below makes the same string two distinct children.
#   * ``/mcp`` and the docs endpoints sat on the derived axis, where 8 cheap
#     404s on unrelated paths starved them for the process lifetime. Both are
#     code literals of the app (a ``Mount`` prefix, a plain ``Route`` path), so
#     they are declared and admitted on the ROUTE axis: unrelated junk cannot
#     displace them, and no per-sub-route precision is claimed for a sub-app
#     whose inner routes this layer does not enumerate.
# What remains on the derived axis is ONLY untrusted traffic, where losing
# precision is the accepted price of boundedness (the ``_TELEMETRY_DROP_COUNTS``
# doctrine in ``hosted_api``): no legitimate surface is starved to advantage an
# attacker.
#
# DECLARED LIMIT (scale, not attack): admission is first-come and permanent, so
# past ``EGRESS_MAX_ORGS`` the LATER orgs fold into ``EGRESS_OVERFLOW`` for the
# process lifetime — with one shared ``""`` child consuming a slot, a fleet of
# more than ~511 orgs would see its per-org figure degrade to one bucket. An
# admitted label is never evicted, because eviction either drops accumulated
# cost (removing the child) or grows the child set without bound (keeping it).
# Choosing between those is the metering substrate's decision (#5045), not this
# counter's.
EGRESS_MAX_ORGS = 512
#: The route axis — code literals, ~121 templates today (measured on the live
#: app) plus the declared mount prefixes, so 512 is headroom for new routes
#: rather than a tight fit.
EGRESS_MAX_PATHS = 512
#: The request-derived axis (paths matching no route). Small on purpose: NOTHING
#: legitimate lives here — every code-known surface is on the route axis — so
#: this is the granularity worth paying for traffic that names its own label.
EGRESS_MAX_DERIVED_PATHS = 8
EGRESS_OVERFLOW = "__other__"
#: Where excess REQUEST-DERIVED path labels fold. DELIBERATELY not a path: the
#: fallback always emits a leading ``/``, so a value a client can request can
#: never collide with this child — otherwise a client could pre-occupy the
#: overflow bucket (``GET /__unrouted__``) and make routine folding
#: indistinguishable from a real path.
EGRESS_UNROUTED = "__unrouted__"
# PAIR SPACE: the caps multiply — the worst case is EGRESS_MAX_ORGS x 2 origins x
# (EGRESS_MAX_PATHS + EGRESS_MAX_DERIVED_PATHS + 2) children. The ORG axis is
# deliberately generous because org attribution IS the measurement #4491 asks
# for, and it is not traffic-reachable: every unauthenticated request shares the
# ``""`` child, and a new org label costs a real org id. The path axis is the
# bounded one, per the two-axis split above.

#: Response body bytes by (org, route class, origin). The Counter answers "how
#: many bytes did this org's traffic cost us"; the Histogram below answers "how
#: big ARE the responses", which is the shape a fair-use boundary needs.
#: ``origin`` is ``route`` (code literal) or ``derived`` (request-derived) — the
#: provenance axis that keeps the two apart in the emitted series.
EGRESS_BYTES = Counter(
    "tortoise_egress_bytes_total",
    "Response body bytes written to clients, by org and route class (#4491)",
    ["org", "path", "origin"],
)
#: #4491 indicator 1's "or, at minimum, a distribution of response sizes per
#: org/path" arm. Labelled by route class ONLY: org x bucket would multiply the
#: cardinality for a question ("is this route returning 10 MB?") that the org
#: does not change. It carries ``origin`` for the reason above — a derived label
#: must never add observations to a template's distribution.
EGRESS_RESPONSE_BYTES = Histogram(
    "tortoise_egress_response_bytes",
    "Response body size distribution by route class (#4491)",
    ["path", "origin"],
    buckets=(256, 1024, 4096, 16384, 65536, 262144, 1048576, 8388608),
)

#: Labels admitted so far, per dimension. Membership IS the cap registry, so a
#: warm label costs one set lookup with NO lock (the hot path: one response per
#: admitted org/path pair); the lock is taken only while ADMITTING a new label.
_EGRESS_ORGS: set[str] = set()
_EGRESS_PATHS: set[str] = set()
_EGRESS_DERIVED_PATHS: set[str] = set()
_EGRESS_LOCK = threading.Lock()


#: Characters replaced in a request-derived label: C0, DEL and the C1 range
#: (U+0085 NEL and U+009B CSI are line-break / escape introducers to
#: Unicode-aware readers), plus U+2028/U+2029 — the SAME CLASS
#: ``mcp_auth._sanitize_for_log`` covers. That one escapes for a LOG sink; this
#: one replaces with ``?``, because a label is a series KEY and the value's
#: readability matters less than it not splitting a line.
_EGRESS_LABEL_TRANSLATE = str.maketrans({
    **{c: "?" for c in (*range(0x20), 0x7F, *range(0x80, 0xA0))},
    0x2028: "?",
    0x2029: "?",
})


def _utf8_safe(label: str) -> str:
    """Make a request-derived label safe to EMIT.

    Control characters are replaced: the path is percent-decoded and
    unauthenticated, and a reader that splits on line breaks — or one
    validating control bytes — would drop or garble the series (measured: a NEL
    in a label adds physical lines to a ``splitlines()`` reader, and the
    ``*_bucket`` lines carry the same label).

    For the SERIES this translation is the ONLY protection:
    ``prometheus_client`` (0.26.0, measured) escapes exactly ONE control code
    point — LF — and only in the exposition text, never in the stored key. CR,
    TAB, NUL, CSI, U+2028 and U+2029 are all passed through RAW, so replacing
    them here is what keeps both the stored key and the exposition clean.

    A label that cannot be UTF-8 encoded is repaired. ``generate_latest()``
    encodes label values, so ONE lone surrogate would make the whole
    ``/metrics`` endpoint raise for the process lifetime, blinding every alert
    rather than this one dimension. Not reachable from the HTTP path today
    (uvicorn replaces invalid bytes; org ids are charset-validated — measured),
    and this single writer is the only place that can enforce it.
    """
    label = label.translate(_EGRESS_LABEL_TRANSLATE)
    try:
        label.encode("utf-8")
    except UnicodeEncodeError:
        return label.encode("utf-8", "replace").decode("utf-8")
    return label


def _admit_egress_label(label: str, seen: set[str], cap: int,
                        overflow: str = EGRESS_OVERFLOW) -> str:
    """Admit ``label`` as a metric child, folding past ``cap`` into overflow.

    Additive by construction: an already-admitted label never locks (and never
    changes); a new label past the cap becomes ``overflow`` so the metric stays
    bounded rather than raising or dropping the whole record.
    """
    if label in seen:
        return label
    with _EGRESS_LOCK:
        if label in seen:
            return label
        if len(seen) >= cap:
            seen.add(overflow)
            return overflow
        seen.add(label)
        return label


def record_egress(org: str | None, path: str, nbytes: int, *,
                  derived: bool = False) -> None:
    """Record response body bytes written for ``org`` on route class ``path``.

    THE single writer for the egress dimension (#4491): the caller
    (``hosted_api.EgressBytesMiddleware``) supplies what it measured — org,
    route class, byte count — and never touches a metric object, so the unit
    and the attribution key stay in one place.

    ``derived`` names WHICH route-label axis ``path`` belongs to: ``False``
    (default) for a code-literal label (a matched route template, or a declared
    mount prefix), ``True`` for a label the caller derived from the request path
    because no route matched. They are separate budgets so request-derived
    labels can never consume the route budget, and the axis is emitted as the
    ``origin`` label so the same string can never mix two provenances' series —
    see the two-axis note above.

    ``org`` may be ``None``/empty: a request that never resolved an org (an
    unauthenticated 401, a health probe, an MCP call whose org lives in the
    MCP ContextVar this ASGI layer cannot see) is attributed to the empty
    label — an honest "unattributed" child rather than an invented org id.

    ``nbytes`` is clamped at 0: a negative count is impossible data, and a
    negative increment would corrupt a monotonic counter.

    Labels are repaired to be UTF-8 encodable here, at the single writer,
    because ``generate_latest()`` encodes label values: ONE unencodable value (a
    lone surrogate) would make the whole ``/metrics`` endpoint raise for the
    process lifetime, blinding every alert rather than this one dimension. Not
    reachable from the HTTP path today (uvicorn replaces invalid bytes and org
    ids are charset-validated — measured), but this is the only place that can
    enforce it.
    """
    amount = max(0, int(nbytes))
    origin = "derived" if derived else "route"
    org_label = _utf8_safe(org or "")
    org_label = _admit_egress_label(org_label, _EGRESS_ORGS, EGRESS_MAX_ORGS)
    path = _utf8_safe(path or "")
    if derived:
        path_label = _admit_egress_label(
            path, _EGRESS_DERIVED_PATHS, EGRESS_MAX_DERIVED_PATHS,
            overflow=EGRESS_UNROUTED)
    else:
        path_label = _admit_egress_label(path, _EGRESS_PATHS, EGRESS_MAX_PATHS)
    EGRESS_BYTES.labels(org=org_label, path=path_label, origin=origin).inc(amount)
    EGRESS_RESPONSE_BYTES.labels(path=path_label, origin=origin).observe(amount)


def egress_bytes_by_org() -> dict[str, int]:
    """In-process snapshot of ``EGRESS_BYTES`` keyed by org (#4491 indicator 3).

    The readable form of the metric, for a person or a test — no dashboard, no
    UI, no new endpoint. The counter is registered with ``prometheus_client``, but
    nothing scrapes it in production today: the hosted app serves no ``/metrics``
    route (measured: 404) and ``serve_health`` is not a ``fly.toml`` process — the
    same limit ``analytics_outcome_counts()`` states. This direct read is therefore
    the only queryable form the dimension has, mirroring that function. Derived
    from ``collect()`` rather than a second tally, so the snapshot cannot drift
    from the metric.

    The ``""`` key is the unattributed share and ``EGRESS_OVERFLOW`` the folded
    tail of the org/path caps; both are INCLUDED, so the snapshot always
    reconciles to the whole measurement. (``EGRESS_UNROUTED`` needs no mention
    here: it is a PATH label, so it appears under whichever org incurred the
    unrouted traffic, never as a key of this org-keyed dict.)
    """
    return _sum_by_label(EGRESS_BYTES, "org", cast=int)


def _reset_egress() -> None:
    """Test seam: forget every admitted label and this process's series.

    Clears the cap registries as well as the children — leaving them behind
    would make a following test see labels "already admitted" that no longer
    exist in the metric, which is exactly the drift the cap must not have.
    """
    with _EGRESS_LOCK:
        _EGRESS_ORGS.clear()
        _EGRESS_PATHS.clear()
        _EGRESS_DERIVED_PATHS.clear()
    EGRESS_BYTES.clear()
    EGRESS_RESPONSE_BYTES.clear()


# ── #12060: the per-kind write guard tally ─────────────────────────────────────
#
# The guard path is stdlib-only and dependency-free ON PURPOSE (it runs on every
# entity write), so the tally lives in `kind_guards` and this is a PASS-THROUGH,
# not a second counter. One tally means the snapshot cannot drift from the
# metric — the same rule `egress_bytes_by_org` states one section up. Reading it
# here (rather than growing `metrics()`'s dict) keeps the write path free of a
# `prometheus_client` import; nothing scrapes the guard path today, and a
# counter that exists only to be scraped by nothing is ceremony.


def kind_guard_counts() -> list[dict]:
    """The per-kind guard tally — ``(rule, from → to, accepted|overridden|skipped)``.

    #12060 indicator 5, and the reason it exists: *a guard that is wrong becomes
    countable, not arguable*. A rule whose top pair is ``overridden`` often is a
    defect with a number attached.

    Three outcomes, and the first is named ``accepted`` on purpose — it means
    "the guard was accepted and applied" (a redirect happened), which is not the
    same as the no-op ``accept`` decision and is deliberately NOT counted: every
    ordinary write takes that path, and tallying it would bury the signal.

    Derived from `tortoise.kind_guards.kind_guard_counts` — never a second
    source. In-process only: nothing scrapes it, so this direct read is the only
    queryable form, exactly as `egress_bytes_by_org` states.
    """
    from tortoise.kind_guards import kind_guard_counts as _snapshot

    return _snapshot()


# ── #4490: HOSTED-API COMPUTE (machine time) per org — the request-time dimension ──
#
# #4490: Fly machine time is a flat shared cost with NO per-org driver. Nothing
# recorded the server-side wall time or CPU time an org's traffic caused, and the
# only request metrics (``REQUEST_COUNT``/``REQUEST_LATENCY`` above) have their
# sole call site inside the monitoring server's own handler, so they measure the
# health/monitoring HTTP server, not product traffic. This adds the missing
# dimension: per-org wall seconds, CPU seconds and request count on the product
# surface.
#
# SHAPE — constrained by the #5045 consolidation comment, which asks for each cost
# dimension to be a DECLARED dimension of one metering substrate rather than "a
# sixth separate counter": ONE writer (``record_compute``) owns the unit (seconds,
# count), the attribution key (org) and the route class, so a dimension registry
# can enumerate it later without a call-site sweep, and no caller touches a metric
# object directly (the #501/#3677 house shape). No endpoint, no quota, no cap, no
# price — this measures; it does not price.
#
# BOUNDED CARDINALITY: both labels are capped and everything past the cap folds
# into ONE shared child (``__other__``). Without the cap, unknown traffic — or a
# fleet of orgs — grows the Prometheus child set without bound, which is a
# scrape-cost bug, not a measurement.
#
# THE PATH AXIS IS ENTIRELY CODE-LITERAL. The caller (``hosted_api``) passes a
# FastAPI route TEMPLATE (``/v1/points/{pid}``) or the single constant
# ``COMPUTE_UNROUTED``; NO substring of the request path is ever admitted as a
# label. That is a STRICTER bound than the sibling egress dimension's two-axis
# split (#5315): there is no request-derived axis here at all, so traffic can
# never add a path child. The ``COMPUTE_MAX_PATHS`` cap is a safety net for route
# growth, not an attacker-reachable budget.
#
# WHY ``_admit_bounded_label`` IS COMPUTE-BOUND, NOT GENERIC: it takes its registry
# set and cap from the caller, but is hard-bound to ``_COMPUTE_LOCK``. The egress
# twin ``_admit_egress_label`` (#5315) admits under ``_EGRESS_LOCK`` and has no
# folded-label short-circuit, so the two are NOT drop-in equivalents.
COMPUTE_MAX_ORGS = 512
#: Code-literal route labels. The live app carries ~130 templates, so 512 is
#: headroom for new routes rather than a tight fit. NOT traffic-reachable.
COMPUTE_MAX_PATHS = 512
COMPUTE_OVERFLOW = "__other__"
#: The one label for a request that matched no route. Deliberately NOT a path (a
#: path always starts with ``/``), so a client cannot request a value that
#: collides with this child and make routine folding indistinguishable from a
#: real route class.
COMPUTE_UNROUTED = "__unrouted__"
# PAIR SPACE: the two caps multiply — the emitted children are
# ``labels(org=…, path=…)``, so the worst case is ``COMPUTE_MAX_ORGS`` x
# (declared paths + ``COMPUTE_MAX_PATHS`` + 2 sentinels) children per counter. The
# ORG axis is generously sized because org attribution IS the measurement #4490
# asks for, and it is NOT traffic-reachable: every unauthenticated request shares
# the ``""`` child, and a new org label costs a real, auth-resolved org id. The
# PATH axis is code-literal, so its real cardinality is the app's route table
# (measured: 135 routes / 121 distinct paths), not the 512 safety cap. Stated so
# the bound is the PAIR, not either axis alone.

#: Request count per org and route class — the denominator for wall/CPU seconds.
COMPUTE_REQUESTS = Counter(
    "tortoise_compute_requests",
    "Hosted-API requests by org and route class (#4490)",
    ["org", "path"],
)
#: Server-side wall seconds occupied by an org's requests, by route class. A
#: Counter of seconds (not a Histogram) so the ORG axis and the bucket axis never
#: multiply: the per-org figure is ``wall_seconds_total / requests_total``, and
#: the org-free histogram below carries the distribution.
COMPUTE_WALL_SECONDS = Counter(
    "tortoise_compute_wall_seconds",
    "Server-side wall seconds per request, by org and route class (#4490)",
    ["org", "path"],
)
#: Server-side CPU seconds, by org and route class. Read via ``time.thread_time``
#: at the middleware (see ``hosted_api.ComputeAttributionMiddleware``): exact when
#: a request runs alone, an UPPER bound under async concurrency (co-scheduled
#: requests share the loop thread's CPU for the same window), and a LOWER bound
#: where work is offloaded to a thread pool (invisible to this layer). A cost
#: signal, not a billing harness.
COMPUTE_CPU_SECONDS = Counter(
    "tortoise_compute_cpu_seconds",
    "Server-side CPU seconds per request, by org and route class (#4490)",
    ["org", "path"],
)
#: The request-duration DISTRIBUTION by route class ONLY — no org label, so the
#: org axis and the bucket axis never multiply (mirrors the sibling egress
#: dimension's org-free histogram). Explicit buckets past the default 10 s tail:
#: the hosted surface carries multi-second handlers and the transport wait bound
#: is on that order, so the interesting tail must not collapse into ``+Inf``.
COMPUTE_REQUEST_SECONDS = Histogram(
    "tortoise_compute_request_seconds",
    "Server-side wall seconds distribution by route class (#4490)",
    ["path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 15.0, 30.0),
)

#: Labels admitted so far, per axis. Membership IS the cap registry, so a warm
#: label costs one set lookup with NO lock (the hot path); the lock is taken only
#: while ADMITTING a new label.
_COMPUTE_ORGS: set[str] = set()
_COMPUTE_PATHS: set[str] = set()
_COMPUTE_LOCK = threading.Lock()

# NO ``_compute_safe_label`` / ``_COMPUTE_LABEL_TRANSLATE`` HERE: the compute
# dimension reuses the shared ``_utf8_safe`` label sanitizer above (#5420). A
# private copy was added while the sibling egress lane (#5315) was believed
# unmerged; that lane merged (merge ``a830abe2``) and the two bodies were
# identical apart from the table reference (measured: the two translate tables
# compare EQUAL, 67 keys each), so the copy was pure duplication of a
# security-relevant filter — the class that drifts on a one-sided edit.


def _admit_bounded_label(label: str, seen: set[str], cap: int,
                        overflow: str = COMPUTE_OVERFLOW) -> str:
    """Admit ``label`` as a metric child, folding past ``cap`` into overflow.

    The bounded-admission form for the COMPUTE dimension (#4490), hard-bound to
    ``_COMPUTE_LOCK`` — NOT the shared helper its name suggests: the egress twin
    (``_admit_egress_label``) admits under ``_EGRESS_LOCK`` and has no
    folded-label short-circuit. Additive by construction: an already-admitted
    label never locks (and never changes); a new label past the cap becomes
    ``overflow`` so the metric stays bounded rather
    than raising or dropping the whole record. Admission is first-come and an
    admitted label is never evicted — eviction either drops accumulated cost or
    grows the child set without bound, and choosing between those is the metering
    substrate's decision (#5045), not this counter's.
    """
    if label in seen:
        return label
    # A label that was ALREADY FOLDED must never take the lock again: the folded
    # branch inserts only ``overflow``, never the label, so without this
    # short-circuit every request carrying a non-admitted label would acquire the
    # module-global lock on every request for the process lifetime — the exact
    # thing the "an already-admitted label never locks" contract promises away.
    # The test is the LOCKED branch's OWN condition (``len(seen) >= cap``), never
    # ``overflow in seen``: a legitimate label that happens to EQUAL the sentinel
    # (an org literally named ``__other__``, which no validated creation path
    # produces but no CHECK forbids) would otherwise be read as "the cap was
    # reached" and silently fold every later org — a worse outcome than the
    # pre-short-circuit code, which merged only that org's own series.
    if len(seen) >= cap:
        return overflow
    with _COMPUTE_LOCK:
        if label in seen:
            return label
        if len(seen) >= cap:
            seen.add(overflow)
            return overflow
        seen.add(label)
        return label


def record_compute(org: str | None, path: str,
                   wall_s: float, cpu_s: float = 0.0) -> None:
    """Record one hosted request's server-side compute for ``org`` on ``path``.

    THE single writer for the compute dimension (#4490): the caller
    (``hosted_api.ComputeAttributionMiddleware``) supplies what it measured — the
    org, the route class (a code literal), the wall seconds and the CPU seconds —
    and never touches a metric object, so the unit and the attribution key stay in
    one place.

    ``org`` may be ``None``/empty: a request that never resolved an org (an
    unauthenticated 401, a health probe, a session-JWT or MCP call whose org this
    ASGI layer cannot see) is attributed to the empty label — an honest
    "unattributed" child rather than an invented org id.

    ``wall_s``/``cpu_s`` are clamped at 0: a negative duration is impossible data,
    and a negative increment would corrupt a monotonic counter.
    """
    org_label = _admit_bounded_label(
        _utf8_safe(org or ""), _COMPUTE_ORGS, COMPUTE_MAX_ORGS)
    path_label = _admit_bounded_label(
        _utf8_safe(path or COMPUTE_UNROUTED), _COMPUTE_PATHS,
        COMPUTE_MAX_PATHS)
    wall = max(0.0, float(wall_s))
    cpu = max(0.0, float(cpu_s))
    COMPUTE_REQUESTS.labels(org=org_label, path=path_label).inc()
    COMPUTE_WALL_SECONDS.labels(org=org_label, path=path_label).inc(wall)
    COMPUTE_CPU_SECONDS.labels(org=org_label, path=path_label).inc(cpu)
    COMPUTE_REQUEST_SECONDS.labels(path=path_label).observe(wall)


def _sum_compute_by_org(metric) -> dict[str, float]:
    """Sum one org-labelled compute counter's samples, keyed by org.

    Derived from ``collect()`` rather than a second tally, so a snapshot cannot
    drift from the metric. Shares ONE extraction with the egress reader
    (``_sum_by_label``) — #5045's point is that a dimension differs in its unit
    and its attribution key, never in how a labelled counter is read.
    """
    return _sum_by_label(metric, "org", cast=float)


def compute_by_org() -> dict[str, dict[str, float]]:
    """In-process snapshot of the compute dimension keyed by org (#4490 indicator 3).

    The readable form of the metric, for a person or a test — no dashboard, no UI.
    The counters are registered with ``prometheus_client``, but nothing scrapes
    them in production today: the hosted app serves no ``/metrics`` route
    (measured: 404), and ``serve_health`` is not a ``fly.toml`` process — the same
    limit ``analytics_outcome_counts()`` states (#3820's audit). This direct read
    is therefore the only queryable form the dimension has; a scrape surface is
    deferred with that audit, not implied here. The ``""`` key is the unattributed
    share and ``__other__`` the folded tail of the org cap; both are INCLUDED, so
    the snapshot always reconciles to the whole measurement.
    """
    requests = _sum_compute_by_org(COMPUTE_REQUESTS)
    wall = _sum_compute_by_org(COMPUTE_WALL_SECONDS)
    cpu = _sum_compute_by_org(COMPUTE_CPU_SECONDS)
    return {
        org: {
            "requests": requests.get(org, 0.0),
            "wall_seconds": wall.get(org, 0.0),
            "cpu_seconds": cpu.get(org, 0.0),
        }
        for org in sorted(set(requests) | set(wall) | set(cpu))
    }


def _reset_compute() -> None:
    """Test seam: forget every admitted label and this process's series.

    Clears the cap registries as well as the children — leaving the registries
    behind would make a following test see labels "already admitted" that no
    longer exist in the metric, which is exactly the drift the cap must not have.

    Scope of the guarantee: the clears are atomic with respect to ADMISSION (they
    hold ``_COMPUTE_LOCK``), NOT with respect to recording —
    ``record_compute``'s ``.labels(...).inc()`` runs after admission, outside the
    lock, so a thread interleaving between admission and ``.inc()`` can recreate a
    child. This is a test seam, not a production path; the promise is limited to
    what the lock covers.
    """
    with _COMPUTE_LOCK:
        _COMPUTE_ORGS.clear()
        _COMPUTE_PATHS.clear()
        COMPUTE_REQUESTS.clear()
        COMPUTE_WALL_SECONDS.clear()
        COMPUTE_CPU_SECONDS.clear()
        COMPUTE_REQUEST_SECONDS.clear()


def register(sdk) -> None:
    """Wire SDK so /health can check FalkorDB connectivity + graph size."""
    global _sdk
    _sdk = sdk


def record_ingest() -> None:
    global _last_ingest
    _last_ingest = time.time()


def record_error() -> None:
    ERROR_COUNT.inc()


def record_write_durability(lost: bool | None) -> str:
    """Map the CALLER'S FACT (`is there a journal line?`) onto the label (#14860).

    ONE home for the translation, so a caller states what it knows and never
    spells a label: ``True`` ⇒ :data:`RECORD_WRITE_DURABILITY_LOST` (no line
    exists — nothing can heal it), ``False`` ⇒
    :data:`RECORD_WRITE_DURABILITY_LAGGING` (a line exists; a replay owns it),
    ``None`` ⇒ :data:`RECORD_WRITE_DURABILITY_UNSTATED` (the site cannot say,
    and guessing ``lagging`` is the reading that hides loss).
    """
    if lost is True:
        return RECORD_WRITE_DURABILITY_LOST
    if lost is False:
        return RECORD_WRITE_DURABILITY_LAGGING
    return RECORD_WRITE_DURABILITY_UNSTATED


def _record_cause_bounded(text: str, limit: int) -> str:
    """`text`, newline-escaped and truncated — the string form of the bound.

    Mirrors ``record_writer._bounded_text`` byte-for-byte so a cause token is
    identical whichever module built it; kept local because ``monitoring``
    must not import ``record_writer`` (a failing import there is itself a
    refusal arm — ``seam_unimportable``).
    """
    flat = text.replace("\n", "\\n")
    return flat if len(flat) <= limit else f"{flat[:limit]}…({len(text)} chars)"


def record_write_failure_cause(exc: BaseException | None,
                               depth: int = 6) -> str | None:
    """``ClassName[/SQLSTATE]`` for a failure COUNTER to keep (#12822).

    The ONE builder of a refusal-cause token, shared by
    :func:`tortoise.record_writer._failure_cause` and
    ``TortoiseSDK._record_write_failure``. ⛔ It lives here, NOT in
    ``record_writer``, because the SDK's ``seam_unimportable`` arm runs when
    importing ``record_writer`` FAILED — a builder that depended on that module
    could not run on the one refusal that needs it most.

    ⛔ READ FROM THE DRIVER, NOT FROM THE MESSAGE. The SQLSTATE is taken from an
    attribute the driver sets (``pgcode``, or ``sqlstate``), never parsed out of
    the text: a record whose PAYLOAD happens to contain a code must not be
    classified by it. ⛔ And the INNERMOST frame carrying a SQLSTATE is the one
    that names the fault: the door wraps a driver error in
    ``RecordStatementError`` → ``RecordWriteError``, so the outer name describes
    the wrap ('the record write failed') and the driver's class describes the
    cause.

    Bounded and never raising: this runs on a path that has ALREADY failed, so a
    second failure here would replace the refusal with a traceback.
    """
    if exc is None:
        return None
    try:
        limit = RECORD_FAILURE_CAUSE_LIMIT
        chain: list[BaseException] = []
        seen: set[int] = set()
        current: BaseException | None = exc
        while (current is not None and id(current) not in seen
               and len(chain) <= depth):
            seen.add(id(current))
            chain.append(current)
            current = current.__cause__ or current.__context__
        for frame in reversed(chain):
            code = (getattr(frame, "pgcode", None)
                    or getattr(frame, "sqlstate", None))
            if isinstance(code, str) and code:
                return _record_cause_bounded(
                    f"{type(frame).__name__}/{code}", limit)
        return _record_cause_bounded(type(chain[-1]).__name__, limit)
    except Exception:  # noqa: BLE001, RUF100 — a failing message must not mask the failure
        return None


def record_write_failure_cause_counts() -> dict[str, int]:
    """``{cause: count}`` — WHY the record's refused writes failed (#12822).

    ``write_failed`` is one token over a connect fault, a statement fault and a
    failed commit, whose remedies are three different things (retry the
    statement, fix the statement's CAUSE, or reconnect). Until this channel the
    class existed only in the WARNING line, so the only way to read it was the
    platform's log — which is the datum six turns of #12822 were blocked on.

    Cause tokens follow :func:`tortoise.record_writer._failure_cause` exactly:
    the innermost frame CARRYING a code (which may be an OUTER wrap), named
    class + SQLSTATE (``AdminShutdown/57P01``, ``QueryCanceled/57014``), or —
    when NO frame in the chain carries one — the innermost frame's own class. On
    ``plan_refused`` it is the projector's (that arm holds no connection); on
    ``write_failed`` it is USUALLY the driver's, but not always — a refusal
    raised AFTER the plan was built (the tenant-GUC read-back raises a bare
    ``RecordProjectionError``, no ``from``) lands on this same token with a
    PROJECTOR class, so a bare bucket names a fault and never proves which layer
    raised it. Bounded to
    :data:`RECORD_FAILURE_CAUSE_CAP` real tokens PLUS
    :data:`RECORD_FAILURE_CAUSE_OTHER`; everything past the cap is
    folded into :data:`RECORD_FAILURE_CAUSE_OTHER`, so the counts always sum to
    the number of refusals that STATED a cause rather than silently dropping the
    rare class. ⚠️ An arm that holds no exception in scope states none, and the
    family is the door's refusals that hold NO exception: the pre-write ones (a
    position refusal, a refused tenant, ``circuit_open``, whose class the refusal
    that TRIPPED the breaker already counted) AND the POST-write
    ``position_divergence`` guard, which refuses AFTER its statements ran, so a
    ``{}`` beside ``write_failed`` never means "the write did not start". ⛔
    "Pre-write" is not the boundary in EITHER direction: the door's
    ``malformed_dsn`` arm is pre-write and DOES hold one, yet its silence is
    deliberate (below), so it is not a member of this family. Read the family as
    a RULE, not a list: the set is "the arms holding no exception", and a fifth
    name is not a defect. And ``journal_collision`` states none deliberately —
    its REASON token already names its class; so does the door's
    ``malformed_dsn`` arm (#16159), whose bare ``RecordWriteError`` carries no
    SQLSTATE or chain to add over its REASON token. The SDK's own writer
    forwards the class of its caught exception, so none of those contributes a
    bucket, and read this BESIDE
    :func:`record_write_failure_counts`, which is the total. ⚠️ The
    ``plan_refused`` arm DOES state a class, but it is an OPEN set and never a
    driver one: the plan build runs before any statement and holds no
    connection, so no frame it raises can carry a code — the token is then the
    innermost frame's own name: the projector's classes, a
    ``TypeError``/``ValueError`` from payload serialization, an
    ``OSError``/``UnicodeDecodeError`` from the migrations-file read. ⛔ Do not
    write that down as a closed list: it is open for the same reason this map is
    capped rather than published as a metric label, and three review rounds each
    found a "complete" list missing one. ⚠️ And "never a driver one" is a fact
    about TODAY's plan build rather than a structural guard — this count walks the
    whole chain to the innermost CODED frame, so a plan-build refusal that ever
    wrapped a driver error would publish that pair. A bare class on this map means
    "the frame named itself and nothing in its chain carried a code" — a different
    fact from a ``class/SQLSTATE`` pair, and a different thing again from "no
    refusal happened".

    Read it as a RATIO over the lifetime counters (``record_write_failures`` /
    this / ``record_writes_applied``), never as a verdict: a class that stopped
    failing keeps its count here, exactly like the reason counter beside it.
    """
    with _RECORD_FAILURE_CAUSE_LOCK:
        return dict(RECORD_FAILURE_CAUSES)


def _note_failure_cause(cause: str | None) -> None:
    """Count one cause into the BOUNDED map, never raising (#12822).

    ``None`` is not counted: an arm that holds no exception (a position refusal,
    a refused tenant) states no cause, and inventing one would be a guess this
    channel would then publish as a measurement.
    """
    if not cause:
        return
    token = str(cause)[:RECORD_FAILURE_CAUSE_LIMIT]
    # ⛔ ONE lock over BOTH the cap test and the increment (#12822 review P2):
    # re-taking the cap inside the lock is what `_admit_bounded_label` does for
    # the same reason — a check taken outside the lock is a check against a map
    # another thread is already changing. Without it a burst loses increments
    # (the sum then under-reports the refusals, the one thing this channel
    # exists to avoid) and two racing inserts can walk past the cap.
    with _RECORD_FAILURE_CAUSE_LOCK:
        if token not in RECORD_FAILURE_CAUSES and (
                len(RECORD_FAILURE_CAUSES) >= RECORD_FAILURE_CAUSE_CAP):
            token = RECORD_FAILURE_CAUSE_OTHER
        RECORD_FAILURE_CAUSES[token] = RECORD_FAILURE_CAUSES.get(token, 0) + 1


def record_record_write_failure(reason: str, *,
                                lost: bool | None = None,
                                cause: str | None = None) -> None:
    """Count one ARMED record write that did not happen (#9188), and SAY whether
    it can be healed (#14860).

    ``lost`` is the fact the CALLING SITE can answer and nothing else can:
    ``True`` when NO journal line exists for the record (a cut-over graph — the
    caller did not append), ``False`` when one does, and ``None`` when the site
    cannot tell. The classes it maps onto are
    :data:`RECORD_WRITE_DURABILITIES`; ⛔ the default is **not** ``lagging``,
    because that reading is the one that hides loss.

    ``reason`` is the vocabulary documented at ``RECORD_WRITE_FAILURE_COUNT``,
    restated here because THIS function is the definition site an operator
    reads. EIGHT distinct values: SIX emitted by ``tortoise/record_writer.py::
    write_live_record`` (``malformed_dsn``, ``no_tenant``, ``write_failed``,
    ``plan_refused``, ``circuit_open``, ``journal_collision``) plus THREE
    SDK-only values — ``malformed_dsn`` is shared, which is why the counts
    overlap (6 + 3 − 1 = 8). The split is named because each value names a
    different
    fix:

    * ``malformed_dsn`` — the DSN is configured but unusable (the seam; and
      ``TortoiseSDK._record_write_without_journal`` on the journal-less lane,
      where the seam is never called and this is the only signal);
    * ``no_tenant`` — armed with no tenant in scope, so the write is refused
      rather than filed under a guessed tenant (#9192). Remediation depends on
      the deployment: a MULTI-TENANT process (the default) wraps the write path
      in ``record_writer.use_record_tenant(...)`` — the MCP tenant lane does it
      per request, and the hosted REST lane binds the same resolution onto the
      SDK it opens (#9188). Since #10046 EVERY request credential names its
      tenant when the org's active ``kind='default'`` row can be read — an
      org-wide **API KEY** (``tt_``/``tk_``) since #10025, and a SESSION/JWT
      credential and an OAuth ``oat_`` token since #10046, all through
      ``supabase_control.default_graph_id_for_credential`` — so a refusal on
      those lanes is NOT a credential-class fact: it means that row could not be
      named (missing, tombstoned, another org's, unreadable) or the tenant read
      was lost. Heal the row, then re-check. The seed/background runners that
      never see a request credential carry theirs from
      ``hosted_api._bind_default_graph_record_tenant`` since #10047. A deployment
      that serves exactly ONE graph may instead set
      ``TORTOISE_RECORD_ORG_ID``/``_GRAPH_ID`` **and**
      ``TORTOISE_RECORD_SINGLE_TENANT=1``. The pair alone is IGNORED (a
      process-global tenant on a multi-tenant process files every tenant's rows
      under one organisation). The warning distinguishes the two situations an
      operator can be in: an env pair CONFIGURED but undeclared names the
      missing declaration, and a half-configured pair names the half; with
      neither set it names the graph-bound credential instead;
    * ``write_failed`` — the record was UNREACHABLE, or its statement failed
      (a CHECK over the record's own data included): a replay heals an outage;
    * ``plan_refused`` — the PROJECTOR could not BUILD a plan for this record,
      so NO statement ran even though the connection was up: an undeclared or
      declared-refused record type, a carrier with no snapshot, an unusable key
      or endpoint, a caller watermark it refuses — and the token a value shape
      lands on when the shape cannot be projected at all (#11783). ⛔ NOT the
      same remedy as ``write_failed``: a replay re-refuses until the CAUSE is
      fixed (the producer or the record shape). ⛔ AND NOT A STORE FACT: a
      STATEMENT that executed and failed (a CHECK constraint, a driver error, a
      dropped connection) stays on ``write_failed``, and so does every refusal
      raised AFTER the plan was built (the tenant-GUC read-back, a role that
      bypasses RLS, the cutover guard's failed ``SELECT``) — which is why the
      classification is the phase, not the exception class. ⚠️ One cause IS a
      deployment fact and lands here anyway: a record schema that is not on disk
      raises inside the plan build, so a ``plan_refused`` reading must consider a
      redeploy, not only the producer. Split out of ``write_failed`` because 182
      plan-build refusals read exactly like a transport outage while every
      database probe was healthy;
    * ``journal_collision`` — the record WAS reached and refused to file this
      record under a journal position it cannot index (#9318): a different
      record TYPE, a different CAPTURE TIME, an identity the surviving row
      CONTRADICTS, or — when this write carries no ``ts`` for the capture time
      to be compared — a payload whose DERIVATION moved. Neither unreachable nor
      misconfigured: the journal holds the
      record, and what the record cannot do is file it under that position — so
      the fix is not on this deployment at all. The population is any journal
      instance whose numbering resumes below the tenant's position high-water
      mark — a second durable journal under one tenant (two corpus roots, two
      SDKs with different ``event_log_path``), a journal RESTORE, a rotation, a
      truncation — plus any POSITION TWO RECORDS REACHED at different capture
      times, or at the SAME capture time with payloads whose identities
      CONTRADICT (#9318: an equal instant is a coordinate, not identity).
      ⛔ A payload re-derivation ALONE is NOT in this population (#12904
      P0-1): `recorded_at` is stamped at capture and survives a re-derivation,
      so the same record re-derived at the same capture whose identities do NOT
      contradict — `agrees`, `one_sided` or `none` — is DRIFT and replays
      SILENTLY. "Alone" is load-bearing: a re-derivation whose identities DID
      move IS counted (every state OUTSIDE `_SILENT_IDENTITY_STATES` — `disagrees`,
      plus anything a later edit leaves unenumerated, #9318), and so is
      a `ts`-less one, where there is no capture time to compare. ``replay``
      heals an OUTAGE and re-refuses a PLAN BUILD (the two bullets above); it
      cannot heal THIS
      one, because the append-only row that owns the position carries that
      other content, and the key carries no journal identity — that is ``#12894``'s
      schema decision. A genuine REPLAY (same position, same content — and, when
      this write carries a ``ts``, the same ``recorded_at``; a ``ts``-less replay
      compares no instant at all) never reaches this counter: the conflict query
      selects no row and it stays silent;
    * ``circuit_open`` — a connect to the record failed within
      ``record_writer.LIVE_WRITE_BREAKER_SECONDS``, so the live door refused this
      write locally: no socket, no timeout. The record is DEGRADED, not
      misconfigured — and this is what keeps a blackholed record from costing
      one connect timeout per journal record inside a single capture;
    * ``no_journal`` — armed on a deployment with no JSONL journal (SDK): the
      write has no source, and no replay can heal it;
    * ``seam_unimportable`` — ``tortoise.record_writer`` could not be imported
      (SDK), so the seam never ran.

    ``no_durable_journal`` is deliberately NOT in this vocabulary (#9231 review
    P2): a lane whose log is not a journal by design loses nothing, so it is
    counted by ``record_non_journal_skip`` — keeping zero here meaning "no
    record row was lost" on a healthy armed deployment.

    Called from ``TortoiseSDK._emit_event``'s record hook and from
    ``record_writer.write_live_record``, whose swallow is deliberate for the
    same reason the journal append's is: the capture already committed.

    A ``lost`` refusal also dispatches the durable ``RECORD_WRITES_LOST``
    incident through ``operator_alert`` (#15094 item 3); the event — not a fold
    over the cumulative counter — is what makes the alarm survive a restart.
    """
    durability = record_write_durability(lost)
    RECORD_WRITE_FAILURE_COUNT.labels(reason=reason, durability=durability).inc()
    # #12822: WHY it failed, bounded and in process memory. Counted BEFORE the
    # stamp below so a reader can never see the newest stamp without the count
    # that produced it (the same ordering rule the health block keeps).
    _note_failure_cause(cause)
    # #10185: the CUMULATIVE counter above can never answer "refusing now", so
    # every counted refusal also stamps WHEN and WHY — and, since #14860,
    # WHETHER it can be healed, and since #12822 the failing CLASS beside the
    # reason token. `monotonic` (not wall clock) because only the
    # AGE is published: a wall-clock read would report a negative age across an
    # NTP step and read as "not refusing" — the one direction this signal must
    # never fail in.
    global _RECORD_LAST_REFUSAL
    _RECORD_LAST_REFUSAL = (time.monotonic(), reason, durability,
                            cause[:RECORD_FAILURE_CAUSE_LIMIT] if cause else None)
    # #15094 item 3: the durable, non-resetting alarm for the class nothing can
    # heal. Fire on the EVENT (the per-process counter resets on restart and
    # can never fold to zero), throttled and deduped by the shared alert path.
    # Suppressed so an alert-plane failure can never mask the refusal count.
    if durability == RECORD_WRITE_DURABILITY_LOST:
        with contextlib.suppress(Exception):
            from . import operator_alert

            operator_alert.alert_record_writes_lost(reason, cause)


def record_last_refusal() -> tuple[float, str, str, str | None] | None:
    """``(monotonic_ts, reason, durability, cause)`` of the newest counted
    refusal (#10185, #14860, #12822).

    The RAW stamp, not a verdict — callers that want ``refusing-now`` semantics
    use :func:`record_refusing`, which applies the window.
    """
    return _RECORD_LAST_REFUSAL


def clear_record_last_refusal() -> None:
    """Forget the refusal stamp. TEST ISOLATION ONLY — no production caller.

    Production must never call this: the stamp is what makes a refusal
    OBSERVABLE, so clearing it in-process would recreate the silent-drop shape
    this signal exists to remove. It exists so a test leg can start from "no
    refusal yet" without reaching into the module's private state.
    """
    global _RECORD_LAST_REFUSAL
    _RECORD_LAST_REFUSAL = None


def record_refusing() -> dict[str, object] | None:
    """The record's CURRENT refusal state, or ``None`` if it is not refusing.

    ``{"reason": <the newest counted reason>, "age_s": <seconds since it was
    counted>, "durability": <its #14860 class>, "cause": <the #12822 class +
    SQLSTATE, or ``None``>}`` inside :data:`RECORD_REFUSAL_WINDOW_SECONDS`, else
    ``None``.

    This is the signal #10185 asks for: it CLEARS on a quiet window with no
    restart and without resetting or hiding any cumulative counter (indicator
    2). It is read from memory only, so ``/health`` keeps collecting no I/O
    (#2850 P0).
    """
    stamp = _RECORD_LAST_REFUSAL
    if stamp is None:
        return None
    age = time.monotonic() - stamp[0]
    if age > RECORD_REFUSAL_WINDOW_SECONDS:
        return None
    # ⛔ POSITIONAL, WITH A LENGTH TEST (#12822): `_RECORD_LAST_REFUSAL` is a
    # module global a test stand-in may write, and a three-long stamp is the
    # pre-#12822 shape. Indexing [3] unguarded would raise on the liveness
    # endpoint — the contract every read in this module keeps is "must answer,
    # always".
    return {"reason": stamp[1], "age_s": round(age, 1),
            "durability": stamp[2],
            "cause": stamp[3] if len(stamp) > 3 else None}


def record_non_journal_skip(reason: str = "no_durable_journal") -> None:
    """Count one armed write DECLINED because the lane has no journal (#9231).

    Not a failure and not on ``record_write_failures``: the record is
    ``replay(journal)``, these lanes have no journal by design (the M2 capture
    lane's ``_InMemoryEventLog``, the demo and MCP scratch logs), and nothing was
    lost that a replay could restore. The seam refuses the row anyway — a row
    whose record no journal carries can be neither reproduced nor corrected —
    and this counter is the channel for that decision, so a permanently non-zero
    ``record_write_failures`` on a HEALTHY capture path (every
    ``capture_session`` emits through the M2 lane) is what it removes.

    Single writer: ``record_writer.write_live_record``'s ``durable=False``
    branch. ``reason`` is that branch's vocabulary (``no_durable_journal``).
    """
    RECORD_NON_JOURNAL_SKIP_COUNT.labels(reason=reason).inc()


def record_non_journal_skip_counts() -> dict[str, int]:
    """In-process snapshot of ``RECORD_NON_JOURNAL_SKIP_COUNT``, by reason."""
    return _collect_by_label(RECORD_NON_JOURNAL_SKIP_COUNT, "reason")


def record_wait_bound_breach(surface: str, *, windowed: bool = True) -> None:
    """Count one request the transport wait bound REFUSED (#10602).

    ``surface`` is one of :data:`WAIT_BOUND_SURFACE_MCP` /
    :data:`WAIT_BOUND_SURFACE_REST`. Called from each arm's breach
    decision point BEFORE its analytics emit is scheduled: the emit is
    best-effort and may be dropped by the telemetry pool's bounded backlog, and
    a breach counter that goes quiet precisely during a breach storm would be
    the opposite of what it is for.

    ``windowed=False`` counts the refusal in this CUMULATIVE counter and keeps it
    out of the recent window. That is not a detail: the window is the only thing
    a verdict is derived from, and the share it computes is ``windowed refusals /
    attempts``, so a refusal on traffic whose refusal is not evidence (the
    instrument's own polls, a documented long upload route) must not enter the
    window while still being observed. #12477 review round 4 — measured in both
    directions: 12 served `/health` polls beside 10 refused data requests read
    ``share 0.455 -> 200`` (fail-open, over a refusing plane), and five
    legitimate imports beside five other requests read ``share 1.0 -> 503`` (a
    healthy deployment failing its own deploy gate).

    An unrecognised surface raises ``ValueError`` rather than minting a new
    label. The label set is what makes the import-time child initialisation
    legal, so an unknown value is a PROGRAMMING error, not data: counting it
    would grow the label set without bound and leave `/health` zero-padding a
    map that no longer covers the counter. Raising is safe by construction
    here — both call sites (``hosted_api.WaitBoundMiddleware`` and
    ``mcp_server``) invoke this inside ``try/except``, and
    ``test_a_failing_counter_write_does_not_replace_the_refusal`` pins that a
    raise from this family cannot replace the legible ``-32009`` refusal.

    Cheap and synchronous on purpose (a single labelled counter increment, no
    I/O), so the refusal path does not pay for its own observation.
    """
    _require_wait_bound_surface(surface, "#10602: wait-bound breach count")
    WAIT_BOUND_BREACH_COUNT.labels(surface=surface).inc()
    # #12477: the same breach, stamped so a LIVENESS check can tell "refused a
    # moment ago" from "refused an hour ago". One write, one decision — the
    # window is fed HERE rather than at the call sites, so a detector can never
    # count a breach without stamping it — unless it explicitly asks for an
    # observation-only count (`windowed=False`: the cumulative counter records
    # it, the verdict does not see it). Wrapped because the surrounding call
    # sites catch around the counter, and a stamp failure must not replace the
    # refusal the caller is already composing.
    if not windowed:
        return
    # ⛔ AND THE COLD-START CARVE-OUT BELONGS HERE, not at one call site. A
    # machine that is merely WARMING (a one-time embedder load holds the model
    # lock, ~57 s measured) refuses everything that waits on it, and five such
    # refusals in a window is `share 1.0` — a warming box failing its own deploy.
    # #12477 review round 6 added the carve-out to the REST arm only, and round 9
    # measured the consequence on the MCP arm (`mcp_server`'s dispatch seam):
    # `attempts 5, total 5, share 1.0, refusing True` -> 503 on a healthy box
    # while the REST arm recorded `total 0` for the same instant. Both arms stamp
    # through here, so the predicate is consulted once, here.
    if _cold_start_in_flight():
        return
    try:
        record_wait_bound_breach_recent(surface)
    except Exception:
        logger.warning(
            "#12477: wait-bound breach stamp failed for %s", surface,
            exc_info=True)


def _require_wait_bound_surface(surface: str, channel: str) -> None:
    """Refuse a surface outside the bounded label set — ONE guard, both writers.

    Same contract `record_wait_bound_breach` states at length: an unknown value
    is a PROGRAMMING error, not data — the two-literal label set is what makes
    the import-time child initialisation legal and what lets `/health` zero-pad a
    map that is guaranteed to cover everything the counter can hold. Both
    writers call THIS, so the refusal cannot diverge between the refusal channel
    and the answered one.
    """
    if surface not in _WAIT_BOUND_SURFACES:
        raise ValueError(
            f"{channel}: unknown wait-bound surface {surface!r}; the label set "
            f"is bounded to {_WAIT_BOUND_SURFACES} so the health report's "
            f"zero-padding cannot omit a counted surface")


def record_wait_bound_starved(surface: str) -> None:
    """Count one request the wait bound was breached on and then SERVED.

    The sibling of :func:`record_wait_bound_breach`, for the OTHER outcome of
    the same breach: no refusal was substituted and the caller was handed the
    handler's own result (or its exception) after the bound, with no response
    head inside that bound (a head that MISSED it is counted — see the second
    exclusion below). ⛔ Do NOT describe this as "the deadline could not fire":
    a deadline that fires and loses the race to an already-finished handler is one
    shape of it (``except TimeoutError: if task.done()`` in
    ``mcp_auth.await_under_wait_bound`` counts it too, pinned by
    ``test_the_timeout_race_arm_is_counted``). The counter reports the OUTCOME
    (served, not refused), not whether a timer callback ran.

    ⛔ FOUR EXCLUSIONS make it "served late" rather than "took a while":

    * a refusal was already substituted for this request (the MCP seam refuses
      by RETURNING its ``-32009`` result, so an outer boundary sees an ordinary
      late return for a refused caller);
    * the response HEAD reached the caller inside the bound — the promise is
      about when the caller learns something, so a long-lived SSE stream that
      closes much later is not a breach;
    * on a #4055 cold start, the response HEAD went out after the FIRST budget
      but BEFORE the re-arm: the origin is the re-armed instant, so its delta is
      negative and the drain's lateness is not charged to the request — reported
      by NEITHER channel;
    * the request was CANCELLED after a head was emitted (client disconnect,
      server shutdown). The caller took no answer, so the middleware raises
      before counting and this class is reported by NEITHER channel — a
      deliberate gap, because a deploy cancels every in-flight stream and booking
      that as breaches would be indistinguishable from a loop-block episode on
      this channel.

    Neither SERVED-LATE shape this counter reports is visible in the refusal
    channel: the answer may be a 401, which ``_WAIT_BOUND_NON_DATA_STATUSES``
    keeps out of the share's denominator, and a return from
    ``await_under_wait_bound`` is not a refusal at all. (Exclusion 1 is the
    opposite case BY DESIGN — the refusal channel already counted it, which is
    why this one abstains; exclusions 3 and 4 are reported by neither.)
    Consequence measured on the live deployment (sha `55ec2c71b165`): a caller
    was answered a 401 at 20.27 s against a 10 s bound while
    `wait_bound_breaches.total` stayed 0 — the field an operator reads to answer
    "is the bound honoured?" reporting a clean zero over a 2x breach.

    ⛔ CUMULATIVE ONLY — this write NEVER stamps the #12477 window. The window is
    a REFUSAL share whose verdict 503s a deployment; a served-but-late answer is
    not a refusal, and adding it there would widen a recorded decision (#12477)
    that measured its false-red in both directions. The reading this channel
    supplies is the loop-block/`#3718` class, which already has its own verdict
    surface (`loop_blocks`).

    ⛔ NOT a refusal either, and the fix must never become one: refusing a
    computed 401 after 20 s would hand the client a `Retry-After` for an auth
    failure it must not retry. The caller is served; the observation was what was
    missing.

    Cheap and synchronous (one labelled increment, no I/O), and callers wrap it —
    measurement must never become a new failure mode of the request it measures.
    """
    _require_wait_bound_surface(surface, "wait-bound starved count")
    WAIT_BOUND_STARVED_COUNT.labels(surface=surface).inc()


def wait_bound_starved_counts() -> dict:
    """In-process snapshot of ``WAIT_BOUND_STARVED_COUNT``.

    Same contract as :func:`wait_bound_breach_counts`, deliberately — the two
    read side by side in one `/health` body and a shape difference between them
    is how a dashboard binds to a field that only exists on one:
    ``{"total": N, "by_surface": {"mcp": n, "rest": n}, "error": None}`` on a
    successful read (every surface present at ``0``), and
    ``{"total": None, "by_surface": None, "error": "…"}`` when the family is
    unreadable — never a zeroed failure, because an unread counter and a
    measured zero are different facts (#9548 review P2, #3253).
    """
    by_surface = dict.fromkeys(_WAIT_BOUND_SURFACES, 0)
    try:
        by_surface.update(_collect_by_label(WAIT_BOUND_STARVED_COUNT, "surface"))
    except Exception as exc:
        logger.warning(
            "wait-bound starved counts unreadable: %r", exc)
        return {"total": None, "by_surface": None,
                "error": f"wait_bound_starved unreadable: "
                         f"{type(exc).__name__}"}
    return {"total": sum(by_surface.values()), "by_surface": by_surface,
            "error": None}


def record_wait_bound_outcome(surface: str, outcome: str, *,
                              tool: str = "") -> None:
    """Count ONE abandoned wait-bound dispatch's terminal outcome (#13173).

    Called from the abandonment callback on both surfaces (MCP seam and REST
    middleware) AFTER the task has settled. ``outcome`` is one of
    :data:`WAIT_BOUND_OUTCOMES`; an unknown value or surface raises
    ``ValueError`` (a programming error, bounded label set). Callers wrap this
    in try/except because measurement must never become a new failure mode of
    the work it measures.

    ``tool`` is the MCP tool name or REST route path, sanitized by the caller.
    It feeds the capped per-tool map, never a Prometheus label.
    """
    _require_wait_bound_surface(surface, "wait-bound outcome count")
    if outcome not in WAIT_BOUND_OUTCOMES:
        raise ValueError(
            f"#13173: unknown wait-bound outcome {outcome!r}; expected one "
            f"of {WAIT_BOUND_OUTCOMES}")
    WAIT_BOUND_OUTCOME_COUNT.labels(surface=surface, outcome=outcome).inc()
    label = (tool or "<unknown>").strip()[:120] or "<unknown>"
    with _WAIT_BOUND_OUTCOME_LOCK:
        if (label not in _WAIT_BOUND_OUTCOME_BY_TOOL
                and len(_WAIT_BOUND_OUTCOME_BY_TOOL)
                >= _WAIT_BOUND_OUTCOME_TOOL_CAP):
            label = _WAIT_BOUND_OUTCOME_TOOL_OTHER
        row = _WAIT_BOUND_OUTCOME_BY_TOOL.setdefault(
            label, dict.fromkeys(WAIT_BOUND_OUTCOMES, 0))
        row[outcome] += 1


def wait_bound_outcome_counts() -> dict:
    """In-process snapshot of the abandoned-dispatch outcome channel (#13173).

    Success shape:

    ``{"total": N, "by_surface": {"mcp": n, "rest": n},
       "by_outcome": {"landed": n, "failed": n, "cancelled": n},
       "by_surface_outcome": {surface: {outcome: n}},
       "by_tool": {tool_or_route: {outcome: n}}, "error": None}``

    Never raises (same ``/health`` contract as ``wait_bound_breach_counts``): on
    a failed read every mapping is ``None`` and ``error`` names the failure —
    never a zeroed failure (an unread counter and a measured zero are different
    facts).
    """
    try:
        by_surface = dict.fromkeys(_WAIT_BOUND_SURFACES, 0)
        by_outcome = dict.fromkeys(WAIT_BOUND_OUTCOMES, 0)
        matrix = {s: dict.fromkeys(WAIT_BOUND_OUTCOMES, 0)
                  for s in _WAIT_BOUND_SURFACES}
        for family in WAIT_BOUND_OUTCOME_COUNT.collect():
            for sample in family.samples:
                if not sample.name.endswith("_total"):
                    continue
                s = sample.labels.get("surface")
                o = sample.labels.get("outcome")
                if s in by_surface and o in by_outcome:
                    value = int(sample.value)
                    by_surface[s] += value
                    by_outcome[o] += value
                    matrix[s][o] += value
        with _WAIT_BOUND_OUTCOME_LOCK:
            by_tool = {k: dict(v) for k, v in
                       _WAIT_BOUND_OUTCOME_BY_TOOL.items()}
    except Exception as exc:
        logger.warning("wait-bound outcome counts unreadable: %r", exc)
        return {"total": None, "by_surface": None, "by_outcome": None,
                "by_surface_outcome": None, "by_tool": None,
                "error": f"wait_bound_outcomes unreadable: "
                         f"{type(exc).__name__}"}
    return {"total": sum(by_surface.values()), "by_surface": by_surface,
            "by_outcome": by_outcome, "by_surface_outcome": matrix,
            "by_tool": by_tool, "error": None}


# ── #16700: per-stage write latency instrumentation ─────────────────────────
#
# A single interactive write traverses quota gate → SDK/record/cache write →
# post-write metering/abuse/onboarding. When one stage stretches past the 10 s
# transport bound, the old surface only reported the aggregate wait-bound
# breach, which named the door and never the stage. These bounded per-stage
# samples make the slow stage directly attributable on `/health.write_stages`
# (additive, never folded into `status`).
_WRITE_STAGE_SAMPLE_CAP = 128
_WRITE_STAGES: dict[str, dict] = {}
_WRITE_STAGE_LOCK = threading.Lock()


def record_write_stage(stage: str, duration_s: float, *,
                       op: str | None = None, outcome: str = "ok") -> None:
    """Record ONE write-stage duration (seconds). Best-effort, never raises."""
    try:
        key = str(stage or "unknown")[:64]
        ms = max(0.0, float(duration_s) * 1000.0)
        with _WRITE_STAGE_LOCK:
            row = _WRITE_STAGES.get(key)
            if row is None:
                row = {
                    "samples": deque(maxlen=_WRITE_STAGE_SAMPLE_CAP),
                    "n": 0, "errors": 0, "max_ms": 0.0,
                    "last_ms": None, "last_op": None, "last_at": None,
                }
                _WRITE_STAGES[key] = row
            row["samples"].append(ms)
            row["n"] += 1
            if ms > row["max_ms"]:
                row["max_ms"] = ms
            row["last_ms"] = ms
            row["last_op"] = str(op)[:120] if op else None
            row["last_at"] = datetime.datetime.now(datetime.UTC).isoformat()
            if outcome in ("error", "refused", "timeout"):
                row["errors"] += 1
    except Exception:
        pass


def _write_stage_percentile(samples: list[float], q: float) -> float | None:
    if not samples:
        return None
    idx = min(len(samples) - 1, max(0, math.ceil(q * len(samples)) - 1))
    return round(samples[idx], 2)


def write_stage_latency_snapshot() -> dict:
    """In-process per-stage write latency summary for `/health.write_stages`.

    Each stage carries sample count, error count, bounded-window p50/p95/max
    milliseconds and the last observation's op/time. Never raises; an
    unreadable map is reported as ``{"error": ...}`` rather than a zeroed
    success shape.
    """
    try:
        out: dict[str, dict] = {}
        with _WRITE_STAGE_LOCK:
            snapshot = {
                k: {**v, "samples": list(v["samples"])}
                for k, v in _WRITE_STAGES.items()
            }
        for stage, row in sorted(snapshot.items()):
            ordered = sorted(row["samples"])
            out[stage] = {
                "n": row["n"],
                "errors": row["errors"],
                "p50_ms": _write_stage_percentile(ordered, 0.50),
                "p95_ms": _write_stage_percentile(ordered, 0.95),
                "max_ms": round(row["max_ms"], 2),
                "last_ms": (round(row["last_ms"], 2)
                            if row["last_ms"] is not None else None),
                "last_op": row["last_op"],
                "last_at": row["last_at"],
            }
        return out
    except Exception as exc:
        return {"error": f"write_stages unreadable: {type(exc).__name__}"}


# ── #17817: capture ACK-path stage attribution ─────────────────────────────
#
# Task 8-9 of the #17817 plan may only change Record/checkpoint/embedding
# concurrency where a CONTROLLED measurement shows causal benefit. Production
# `/health.write_stages` gave the RECORD side (`record_write` p95 ~2.1 s) but
# the caller-visible ack was still >10 s — the missing time sits in the capture
# door's own gates, the executor QUEUE wait before a record leg runs, and the
# embedding pass. These bounded samples make that time directly attributable
# on `/health.capture_stages` (additive, never folded into `status`).
_CAPTURE_STAGE_SAMPLE_CAP = 128
_CAPTURE_STAGES: dict[str, dict] = {}
_CAPTURE_STAGE_LOCK = threading.Lock()


def record_capture_stage(stage: str, duration_s: float, *,
                         op: str | None = None, outcome: str = "ok") -> None:
    """Record ONE capture ACK-path stage duration (seconds). Never raises."""
    try:
        key = str(stage or "unknown")[:64]
        ms = max(0.0, float(duration_s) * 1000.0)
        with _CAPTURE_STAGE_LOCK:
            row = _CAPTURE_STAGES.get(key)
            if row is None:
                row = {
                    "samples": deque(maxlen=_CAPTURE_STAGE_SAMPLE_CAP),
                    "n": 0, "errors": 0, "max_ms": 0.0,
                    "last_ms": None, "last_op": None, "last_at": None,
                }
                _CAPTURE_STAGES[key] = row
            row["samples"].append(ms)
            row["n"] += 1
            if ms > row["max_ms"]:
                row["max_ms"] = ms
            row["last_ms"] = ms
            row["last_op"] = str(op)[:120] if op else None
            row["last_at"] = datetime.datetime.now(datetime.UTC).isoformat()
            if outcome in ("error", "refused", "timeout"):
                row["errors"] += 1
    except Exception:
        pass


def capture_stage_latency_snapshot() -> dict:
    """Bounded-window per-stage summary of the capture ACK path for `/health`.

    ⛔ Rolling window for p50/p95 AND max (`_CAPTURE_STAGE_SAMPLE_CAP`), `n`
    cumulative — the #17733 review correction: a cumulative max is not a
    lifetime window and must not be read as one.
    """
    try:
        out: dict[str, dict] = {}
        with _CAPTURE_STAGE_LOCK:
            snapshot = {
                k: {**v, "samples": list(v["samples"])}
                for k, v in _CAPTURE_STAGES.items()
            }
        for stage, row in sorted(snapshot.items()):
            ordered = sorted(row["samples"])
            out[stage] = {
                "n": row["n"],
                "errors": row["errors"],
                "p50_ms": _write_stage_percentile(ordered, 0.50),
                "p95_ms": _write_stage_percentile(ordered, 0.95),
                "max_ms": round(max(row["samples"]), 2) if row["samples"] else None,
                "last_ms": (round(row["last_ms"], 2)
                            if row["last_ms"] is not None else None),
                "last_op": row["last_op"],
                "last_at": row["last_at"],
            }
        return out
    except Exception as exc:
        return {"error": f"capture_stages unreadable: {type(exc).__name__}"}


def submit_control_plane_best_effort(fn, *, pool: str, op: str,
                                     on_refused=None) -> bool:
    """Submit blocking best-effort control-plane work to its bounded lane (#16700).

    Returns True when the callable was ACCEPTED (it may still be queued or
    running), False when the lane's bounded backlog REFUSED it or submission
    itself raised. Never raises. Context is copied at submission time (the
    daemon worker is process-lifetime) so request-scoped ContextVars are
    visible to the callable and nothing it sets can leak into the next job.
    A callable that raises is consumed quietly; ``on_refused`` is only for a
    submission REFUSAL (so a caller can fire its own drop signal).
    """
    refused = {"value": False}

    def _settle(future) -> None:
        try:
            if future.cancelled():
                return
            exc = future.exception()
        except Exception:
            return
        if exc is None:
            return
        if isinstance(exc, _WorkerBacklogFull):
            refused["value"] = True
            if on_refused is not None:
                with contextlib.suppress(Exception):
                    on_refused(exc)
        else:
            with contextlib.suppress(Exception):
                logger.debug(
                    "background control-plane job %s failed: %r", op, exc)

    try:
        future = control_plane_worker(pool).submit(confine_context(fn))
    except Exception as exc:
        try:
            if on_refused is not None:
                on_refused(exc)
        except Exception:
            pass
        return False
    if future.done():
        _settle(future)
        return not refused["value"]
    future.add_done_callback(_settle)
    return True


def record_health_setup_clamp() -> None:
    """Count one MCP health probe left UNOBSERVED by a CLAMPED cold-start allowance (#10749).

    Called from ``mcp_server.tortoise_health``'s report builder when the clamp is applied **and**
    the probe came back unobserved **with the setup-timeout spelling** (``db["observed"] is False``
    and ``db["error"]`` starts with ``_PROBE_SETUP_TIMEOUT_MSG``).

    ⛔ This is the aggregate of a THREE-term conjunction — ``setup_timeout_clamped: true`` **and**
    the probe being unobserved **and** its error carrying the setup-timeout spelling. It is
    deliberately NOT "the aggregate of the per-call pair (clamped AND unobserved)", a phrasing an
    earlier cycle used and this gate superseded: that pair admits the ``_WorkerBacklogFull`` refusal,
    which the paragraph below explains is excluded. ``setup_timeout_clamped`` alone fires
    on essentially every seam-served call (a healthy 50 ms answer included), so the marker by itself
    is not this fact. Counting the APPLICATION would count health CALLS, not degradations; that
    mistake is the reason this gate exists (see ``HEALTH_SETUP_CLAMPED_COUNT`` above).

    ⛔ WHAT THE SPELLING CANNOT SEPARATE (fresh review of cycle 5 round 3, P3; extended by a
    re-review, P2). It covers the arms a smaller allowance genuinely worsens (a cold-start that
    overran it, and a submission queued and never run for its whole budget) and excludes the backlog
    refusal, which carries the worker's own message. FOUR causes spell identically and the
    instrumentation cannot tell them apart, so read it as "a CLAMPED probe came back unobserved" and
    nothing narrower:

      1. the clamped allowance was too small for a cold start that DID run — remedy: a warmer store,
         or #12481's truthful deep report;
      2. the store was too cold for even the UNCLAMPED 20.0 s knob — remedy: the store, not #12481;
      3. the probe was granted a hard **0.0 s** because the dispatch had already spent more than
         ``bound − reserve`` — remedy: the dispatch's pre-handler latency, or #12481;
      4. the single probe slot was occupied by another dispatch, so this one spent its allowance
         WAITING and never contacted the store — remedy: probe capacity (the #2850 single slot), not
         the store, not the knob and not #12481.

    ⛔ CAUSE (3) IN DETAIL (fresh review of the final head, P2): the allowance is
    ``max(0.0, min(knob, remaining - 6.5))``, so a dispatch that had already spent more than
    ``bound - reserve`` (the ~3.8 s of pre-handler cost #10749 measured) grants the probe a hard
    **0.0 s** — ``setup.result(timeout=0.0)`` raises before the reachability query — and a store
    answering in milliseconds comes back unobserved on this spelling and moves this counter.
    Measured at this head through the real handler with a ~1 ms store: ``remaining`` 6.4 s ⇒
    ``observed=False``, ``error='probe setup timeout after 0.0s'``, counter +1. That is why the
    counter is not a store-health signal.

    ⛔ A VARIANT OF CAUSE (3) CAN MOVE IT WITH NOBODY LEFT TO SERVE (non-blocking, recorded rather
    than gated): the seam KEEPS an abandoned dispatch running (``_hold_mcp_dispatch_after_request``),
    and that task still carries this deadline in its context. If it later reaches health
    (``tortoise_graph_overview(section="health")`` calls ``tortoise_health()`` directly), it reads a
    SPENT deadline, gets the 0.0 allowance, and ticks this counter for a report nothing will read.
    Rare, but it means a rise is not always attributable to a served call.

    The clamp moves a degradation from a REFUSAL (which ``WAIT_BOUND_BREACH_COUNT`` above counted)
    to an honest ``status="unknown"`` (which nothing else counts), so this is the only aggregate
    that keeps "health is degraded to unknown" answerable.
    """
    HEALTH_SETUP_CLAMPED_COUNT.inc()


def health_setup_clamped_count() -> int | None:
    """Current value of ``HEALTH_SETUP_CLAMPED_COUNT`` (#10749); ``None`` when the read fails.

    ⛔ NEVER RAISES, and that is a CONTRACT rather than a convenience, identical to
    ``wait_bound_breach_counts`` below: this is read by ``hosted_api.health()``, whose docstring
    promises "it never 5xxes" and whose every other read is wrapped for exactly that reason
    (#10648 review P2, #2850). A monitoring read that can throw turns the change that makes a
    degradation visible into a 500 on the endpoint Fly probes.

    ⛔ AND A FAILED READ IS NOT A ZERO (``#9548`` review P2, the rule three keys away on that same
    body): this returns ``None``, never a fabricated ``0``. ``0`` is a MEASURED zero — an
    unlabelled counter is exported from registration — and it is the reading that means "no clamp
    cost an observation", which is the whole point of the channel. ``None`` cannot be misread as
    that.

    ⚠️ DELIBERATE ASYMMETRY with ``wait_bound_breach_counts`` below: that one carries a ``reason``
    (``{"total": None, …, "error": "…unreadable: …"}``) because its value is a DICT on the body, so
    a reason field costs nothing. This one is a SCALAR body key — the runbook's
    ``jq .health_setup_clamped``, and any alert rule keyed on it, read a number-or-``null`` — so
    turning it into an object to carry a reason would change the published shape of a key an
    operator already scripts against. The failure is reported as ``null`` and that is all the shape
    admits. ⛔ The sibling ``wait_bound_breaches.error`` is NOT a usable substitute reason (fresh
    review, round 2): that field is ``None`` whenever ITS OWN read succeeded — the overwhelmingly
    common case — so a failure here would land with no reason anywhere on the box. It is therefore
    LOGGED, the same treatment ``wait_bound_breach_counts`` gives its own failure (cycle-6 review,
    P3; corrected in #12482's round-2 pass).
    """
    try:
        return _counter_val(HEALTH_SETUP_CLAMPED_COUNT)
    except Exception as exc:  # noqa: BLE001, RUF100
        logger.warning("#10749: health_setup_clamped unreadable: %r", exc)
        return None


def wait_bound_breach_counts() -> dict:
    """In-process snapshot of ``WAIT_BOUND_BREACH_COUNT`` (#10602).

    On a successful read:
    ``{"total": N, "by_surface": {"mcp": n, "rest": n}, "error": None}``.

    ⛔ NEVER RAISES, and that is a CONTRACT rather than a convenience: this is
    read by ``hosted_api.health()``, whose docstring promises "it never 5xxes"
    and whose every other read is wrapped for exactly that reason (#10648
    review P2, #2850). A monitoring read that can throw turns the change that
    makes an outage visible into a 500 on the endpoint Fly probes.

    On a SUCCESSFUL read every known surface is present even at 0 — a missing
    key and a measured zero must not read the same (``#3253``'s rule for
    ``graph_size_error``). When the read FAILS both fields are ``None``, so the
    zero-padding is a success-path guarantee only (see below).

    ⛔ A FAILED READ IS NOT A ZERO — and it is not a zero in ANY field, so the
    failure shape is ``None``, not padded counts: when the counter family
    cannot be collected this returns
    ``{"total": None, "by_surface": None, "error": "…unreadable: …"}``.

    The stricter shape is the rule this very payload already records three keys
    away: ``hosted_api.health``'s ``record`` counters are ``None`` when they
    could not be READ, "never ``{}``: an unread counter and a zero are different
    facts, and the obvious consumer (``counts.get(\"write_failed\", 0)``) would
    read the second from the first" (``#9548`` review P2). Padding the failure
    to ``0`` leaves exactly that consumer reading a healthy zero out of a failed
    read, and only a reader who happens to check the sibling ``error`` field is
    safe — a scrape or alert rule keyed on ``total`` is not. ``None`` cannot be
    misread as "no breach was measured", which is the whole point of the
    channel (#10602).
    """
    by_surface = dict.fromkeys(_WAIT_BOUND_SURFACES, 0)
    try:
        by_surface.update(_collect_by_label(WAIT_BOUND_BREACH_COUNT, "surface"))
    except Exception as exc:
        logger.warning(
            "#10602: wait-bound breach counts unreadable: %r", exc)
        return {"total": None, "by_surface": None,
                "error": f"wait_bound_breaches unreadable: "
                         f"{type(exc).__name__}"}
    # ⛔ SHAPE-STABLE, and that is a pinned contract, not a preference
    # (`test_10602_wait_bound_breach_visible` asserts this exact key set, and
    # `monitoring.metrics()` republishes it on `/metrics`). #12477's windowed
    # read is `wait_bound_breach_window()` — a SEPARATE resolver its consumers
    # call directly — precisely so this channel's shape and meaning cannot drift
    # under a reader that only wants the cumulative count.
    return {"total": sum(by_surface.values()), "by_surface": by_surface,
            "error": None}


def record_silent_revision_loss(reason: str) -> None:
    """Count one LEGITIMATE revision refused by ``update_point``'s ABSENT arm.

    Called from ``TortoiseSDK._report_absent_revision`` when the target is
    absent from the live graph but the read could not conclude "no such point".
    ``reason`` is one of ``journal_known`` (the journal still holds the id),
    ``graph_unavailable`` (the graph key could not be confirmed) or
    ``journal_unreadable`` (a journal IS configured and its read failed). See
    ``SILENT_REVISION_LOSS_COUNT`` for why this is its own counter (#10515).
    """
    SILENT_REVISION_LOSS_COUNT.labels(reason=reason).inc()


def silent_revision_loss_counts() -> dict[str, int]:
    """In-process snapshot of ``SILENT_REVISION_LOSS_COUNT``, by reason."""
    return _collect_by_label(SILENT_REVISION_LOSS_COUNT, "reason")


def record_position_unproven() -> None:
    """Count one armed write whose journal position was NOT PROVEN (#9307 F1).

    The append succeeded, so the record is in the journal and a later `replay`
    writes its `journal_event` row; what is missing until then is layer 1's
    position row for THIS record. Neither a loss nor a non-journal lane, hence
    a channel of its own — see ``RECORD_POSITION_UNPROVEN_COUNT``.

    Single writer: ``record_writer.write_live_record``'s ``seq is None`` branch,
    which is a DURABLE journal whose append could not prove its position — NOT
    the in-memory capture lane, which is declined earlier on ``durable=False``
    and counted ``no_durable_journal``.
    """
    RECORD_POSITION_UNPROVEN_COUNT.inc()


def record_position_unproven_count() -> int:
    """In-process snapshot of ``RECORD_POSITION_UNPROVEN_COUNT``."""
    return _counter_val(RECORD_POSITION_UNPROVEN_COUNT)


def record_write_applied() -> None:
    """Count one record write this process COMMITTED, and stamp its instant.

    The POSITIVE channel (#9548): before it, every record counter was a
    failure/decline channel, so an armed-and-writing deployment and one that had
    never been reached both read ``{}`` — which is how indicator (b) of #9548
    was "evidenced" on an empty object while indicator (a) (does a capture
    actually write rows?) had no reader anywhere on the deployment.

    Single writer: ``record_writer.write_live_record``, immediately after ITS OWN
    ``commit()`` returns — not at ``RecordWriteOutcome.APPLIED``, which is
    "the statements ran on the caller's connection" and precedes the commit.
    Counted on the same swallow-proof path as the failures (it must never be
    able to break a write that already persisted).
    """
    global _last_record_write_at
    RECORD_WRITE_APPLIED_COUNT.inc()
    _last_record_write_at = time.time()


def record_write_applied_count() -> int:
    """In-process snapshot of ``RECORD_WRITE_APPLIED_COUNT`` (committed writes)."""
    return _counter_val(RECORD_WRITE_APPLIED_COUNT)


def record_last_write_at() -> str | None:
    """When this process last COMMITTED a record write — ISO-8601 UTC, or ``None``.

    ``None`` means "this process has not written since it started", which is a
    fact and not a zero: paired with ``record_write_applied_count`` it separates
    a deployment that writes from one that has only ever been armed.
    """
    stamp = _last_record_write_at
    if stamp is None:
        return None
    return datetime.datetime.fromtimestamp(stamp, datetime.UTC).isoformat()


def record_write_failure_counts() -> dict[str, int]:
    """In-process snapshot of ``RECORD_WRITE_FAILURE_COUNT``, by reason (#9188).

    ⛔ SUMMED ACROSS ``durability`` (#14860), not read one-sample-per-label: the
    family now carries two labels, and :func:`_collect_by_label` keeps the LAST
    sample per label value — it would report whichever class happened to be
    exported first and silently drop the rest (#5045's class, one label on).
    This keeps the meaning every existing reader expects: reason → TOTAL, the
    history. The split is :func:`record_write_failure_durability_counts`.
    """
    return _sum_by_label(RECORD_WRITE_FAILURE_COUNT, "reason", cast=int)


def record_write_failure_durability_counts() -> dict[str, dict[str, int]]:
    """durability class → {reason: count}, the #14860 split.

    Closed and zero-padded over :data:`RECORD_WRITE_DURABILITIES`, so a class
    with no refusals reads ``{}`` (a real zero) rather than being absent — the
    same rule ``/health`` applies to every counter it publishes (#9548).

    ⛔ Read it as the ANSWER to "can this be healed?": ``lost`` is rows the
    record will never hold (no journal line exists — nothing replays), and
    ``lagging`` is rows a replay owns. One token could not say that, which is
    the whole of #14860's first ask.
    """
    split: dict[str, dict[str, int]] = {name: {} for name in
                                        RECORD_WRITE_DURABILITIES}
    for family in RECORD_WRITE_FAILURE_COUNT.collect():
        for sample in family.samples:
            if (not sample.name.endswith("_total")
                    or sample.name.endswith("_created_total")):
                continue
            reason = sample.labels.get("reason")
            durability = sample.labels.get("durability")
            if reason is None or durability not in split:
                continue
            bucket = split[durability]
            bucket[reason] = bucket.get(reason, 0) + int(sample.value)
    return split


def clear_record_write_failure_counters() -> None:
    """Drop every sample of the record's refusal + retry counters.
    **TEST ISOLATION ONLY** — no production caller.

    One home for a removal that is a CROSS PRODUCT once a family carries two
    labels: ``Counter.remove`` takes the FULL label set, so the two call sites
    that enumerated ``record_write_failure_counts()`` and removed by reason
    alone raised ``ValueError: Incorrect label count`` the moment #14860 added
    ``durability`` — in ``tests/conftest.py``'s teardown, i.e. as an ERROR on a
    leg that had passed. Suppressing that would have hidden the next label
    change too; this names it once.

    Both families, because a leg that resets one and not the other reads a
    cumulative number and calls it a measurement (the shape this helper exists
    to remove). Production must never call it: the counters are the history
    (#10185's indicator 2), and a reset in-process would recreate the
    silent-drop shape they exist to remove.
    """
    RECORD_WRITE_FAILURE_COUNT.clear()
    RECORD_WRITE_RETRY_COUNT.clear()
    # #12822: the cause map is a third cumulative channel on the same subject, so
    # a leg that resets two of three reads a number from a previous leg and calls
    # it a measurement — the shape this helper exists to remove.
    with _RECORD_FAILURE_CAUSE_LOCK:
        RECORD_FAILURE_CAUSES.clear()


def record_write_retry(reason: str, outcome: str) -> None:
    """Count one bounded retry of an aborted live record write (#14860).

    The retry itself lives in ``record_writer.write_live_record`` — this module
    counts, it never retries (the same division every counter here keeps).
    Swallowed by the caller for the same reason every record counter is: the
    write being retried has already been decided, and a metrics failure may
    never become the answer to it (#5148).
    """
    RECORD_WRITE_RETRY_COUNT.labels(reason=reason, outcome=outcome).inc()


#: The retry channel's CLOSED ``outcome`` set, zero-padded by its reader
#: (#14860, round-1 review P2-1). A reader that returned only OBSERVED outcomes
#: read ``{}`` on a healthy deployment, so the documented
#: ``record_write_retries["exhausted"]`` — and any JMESPath
#: ``record_write_retries.exhausted`` — raised ``KeyError`` on exactly the
#: deployments with nothing to report. That is the #9548 missing-key class the
#: durability map beside it already zero-pads against, one key over.
RECORD_WRITE_RETRY_OUTCOMES: tuple[str, ...] = (
    "retrying", "recovered", "exhausted",
)


def record_write_retry_outcome_counts() -> dict[str, int]:
    """outcome → retries, summed across ``reason`` (#14860).

    ``{"retrying": n, "recovered": n, "exhausted": n}`` — always all three, so
    a READER of the documented shape never has to guard a key that is absent
    only because nothing went wrong. ``recovered`` is the number of records the
    bound SAVED from being counted ``lost``.
    """
    observed = _sum_by_label(RECORD_WRITE_RETRY_COUNT, "outcome", cast=int)
    return {name: observed.get(name, 0) for name in RECORD_WRITE_RETRY_OUTCOMES}


def record_cache_leg_failure(reason: str) -> None:
    """Count one SDK construction whose CACHE is not the record's store (#12943).

    The UNIT is a construction, not a write — see ``CACHE_LEG_FAILURE_COUNT``'s
    help for why that is the only place the condition can be answered, and why
    the number is therefore not comparable with ``record_writes_applied``.

    Single writer: ``tortoise.cache_leg.note_local_cache`` (the ``#501``/``#3677``
    house shape — callers never touch the counter directly). The vocabulary is
    documented at ``CACHE_LEG_FAILURE_COUNT``; today's only value is
    ``cache_not_shared``: the record is armed against a shared store while this
    process's cache is the embedded one, so the two are different stores rather
    than two copies of the same data.

    ⛔ It is NOT ``RECORD_WRITE_FAILURE_COUNT`` with a new reason: that family's
    zero means "no record row was lost", which stays true on exactly the
    deployment this counter exists to make visible. Reporting a healthy record
    on an unshared cache as a RECORD failure would be the misattribution the
    #4034 class is about, pointed the other way.
    """
    CACHE_LEG_FAILURE_COUNT.labels(reason=reason).inc()


def cache_leg_failure_counts() -> dict[str, int]:
    """In-process snapshot of ``CACHE_LEG_FAILURE_COUNT``, by reason (#12943)."""
    return _collect_by_label(CACHE_LEG_FAILURE_COUNT, "reason")


def record_projection_queue_state(*, depth: int, pending_positions: int) -> None:
    """Publish the projection worker's two EVENT gauges (#14185).

    Called from ``tortoise.projection_worker`` on every queue transition — an
    enqueue and a completed fold — so the exported numbers are the loop's own
    state rather than a sampler's guess. Both can go DOWN, which is what makes
    them gauges: a depth and a count of positions.

    ⛔ THE THIRD FAMILY IS NOT PUBLISHED HERE ANY MORE (#14222 review cycle 5,
    ISSUE 1). ``PROJECTION_OLDEST_PENDING_SECONDS`` is a function of the CLOCK, so
    a pushed value is only as fresh as its last publish — and the loop publishes
    at exactly the two moments a wedge rules out (it is inside ``project``, with
    nothing else waking it). It is registered with ``Gauge.set_function``
    immediately below its own family definition and recomputed on COLLECT instead: the gauge then
    represents current state, which is what a Prometheus gauge is for and what
    makes an ``oldest_pending_seconds > N`` alert able to fire on a quiescent
    wedge. Depths and positions stay event-published because they do not drift
    with time.
    """
    ensure_projection_metrics_fork_safe()
    PROJECTION_QUEUE_DEPTH.set(depth)
    PROJECTION_PENDING_POSITIONS.set(pending_positions)

def record_projection_worker_failure(reason: str) -> None:
    """Count one DEFERRED record projection that did not write a row (#14185).

    Single writer: ``tortoise.projection_worker.ProjectionWorker._run``. ⛔ It is
    NOT a value in ``RECORD_WRITE_FAILURE_COUNT``: the seam counts its own armed
    failures there, so a worker-side raise reaching that family twice would
    double-count one record, and a raise that the seam swallowed
    (``write_live_record`` never raises for its own refusals) would never appear
    at all — this counter is the only surface that sees the LOOP's own failures,
    which is a different fact.

    ``reason`` vocabulary is CLOSED at ``projection_raised`` (the fold raised),
    ``record_no_outcome`` (the callable answered nothing) and
    ``projection_refused`` (an armed refusal — nothing was written). ⛔ The last
    two exist because `write_live_record`'s unarmed arm is deliberately silent and
    because an armed refusal still writes no row, so this is the only surface that
    can see a deferred fold that did not land (#14222 review cycles 2 and 3).
    """
    ensure_projection_metrics_fork_safe()
    PROJECTION_WORKER_FAILURE_COUNT.labels(reason=reason).inc()


def projection_worker_failure_counts() -> dict[str, int]:
    """In-process snapshot of ``PROJECTION_WORKER_FAILURE_COUNT`` (#14185)."""
    ensure_projection_metrics_fork_safe()
    return _collect_by_label(PROJECTION_WORKER_FAILURE_COUNT, "reason")


def record_projection_inline_fallback(reason: str) -> None:
    """Count one write that folded the record on its OWN thread (#14185).

    Writers: ``tortoise.projection_worker.ProjectionWorker.submit`` for
    ``queue_full`` / ``worker_stopping``, and the module-level
    ``tortoise.projection_worker.submit`` for ``uncopyable`` / ``queue_fault`` —
    the two declines that never reach the instance.
    ``reason`` vocabulary: ``queue_full`` (the bound in
    ``projection_worker.ENV_QUEUE_MAX`` was reached), ``worker_stopping`` (the
    loop was shutting down, or a wedged consumer kept it from being restarted),
    ``uncopyable`` (the deep snapshot failed, so the item folds inline rather
    than aliasing the caller's dict) or ``queue_fault`` (``submit`` raised before
    it could queue — the caller's ``except Exception: return False`` still folds
    inline, so nothing is lost).

    ⛔ This is a LATENCY event, not a loss: nothing was dropped and nothing needs
    a replay — the caller simply paid the fold it would have paid before #14185.
    That is why it gets its own counter instead of riding the write-failure
    family, whose non-zero means a row is missing.
    """
    ensure_projection_metrics_fork_safe()
    PROJECTION_INLINE_FALLBACK_COUNT.labels(reason=reason).inc()


def projection_inline_fallback_counts() -> dict[str, int]:
    """In-process snapshot of ``PROJECTION_INLINE_FALLBACK_COUNT`` (#14185)."""
    ensure_projection_metrics_fork_safe()
    return _collect_by_label(PROJECTION_INLINE_FALLBACK_COUNT, "reason")


def projection_worker_gauges() -> dict[str, float]:
    """The three projection-worker gauges, read WITHOUT a label (#14185).

    They are unlabelled families, so ``_collect_by_label`` (which assumes one
    sample per label value) cannot read them; this is the unlabelled analogue and
    it filters on the exported sample suffix the same way ``_collect_by_label``
    does. ⛔ **The filter is INERT today, and that is stated rather than implied**
    (review round 11, P3): all three families are ``Gauge``s and
    ``Gauge._child_samples`` yields exactly ONE sample — the ``…_created`` /
    ``…_total`` suffixes come from ``Counter._child_samples``, so the promoted
    exposition carries three lines and no ``_created``. An earlier revision said a
    ``Gauge`` *does* export ``…_created``, which is false, so the guard read as
    load-bearing work. It stays because the alternative is a reader that silently
    reports a timestamp as a depth the day one of these families becomes a
    ``Counter``.
    """
    ensure_projection_metrics_fork_safe()
    out: dict[str, float] = {}
    for key, metric in (
        ("queue_depth", PROJECTION_QUEUE_DEPTH),
        ("pending_positions", PROJECTION_PENDING_POSITIONS),
        ("oldest_pending_seconds", PROJECTION_OLDEST_PENDING_SECONDS),
    ):
        for family in metric.collect():
            for sample in family.samples:
                if sample.name.endswith("_created") or sample.name.endswith("_total"):
                    continue
                out[key] = float(sample.value)
    return out


def _projection_worker_metrics() -> dict[str, object]:
    """The ``metrics()`` key for the projection worker (#14185).

    The ARMED flag is read through ``projection_worker.armed()`` rather than
    through a second spelling of the variable name here: one flag, one reader —
    so ``metrics()`` and the worker cannot disagree about whether the loop is
    supposed to be running. ``armed: false`` means the gauges below are a
    leftover from an earlier arming (or never moved), NOT a live reading, and
    that is stated in the value rather than left to an operator to infer.
    """
    try:
        from . import projection_worker
    except Exception:
        return {"armed": None, "error": "projection_worker_unimportable"}
    return {
        "armed": bool(projection_worker.armed()),
        **projection_worker_gauges(),
        "failures": projection_worker_failure_counts(),
        "inline_fallbacks": projection_inline_fallback_counts(),
    }


def record_derived_embed_decline(scope: str, reason: str) -> None:
    """Count one DERIVED-entity embedding WRITE that produced no vector (#13417).

    The write HAPPENED — the row exists and every reader sees it; only its
    vector is absent. That is why this is NOT a reason on any record/journal
    failure counter: nothing was lost, and a record counter reading non-zero
    here would misattribute a healthy record to a missing vector (the #4034
    misattribution class, pointed the other way).

    ``scope`` is the LEG the write belongs to and selects the REPAIR:
    ``graph_fold`` → ``graph-scripts/backfill_embeddings.py``;
    ``record_derivation`` → `tools/record_vector_backfill.py` (a live
    re-derivation), NOT a journal replay and NOT the graph backfill — see the
    Counter's own note for why a replay does not re-derive.
    ``reason`` is the cause
    ``EmbeddingModel.await_write_ready_reason`` returned. They are emitted as
    ONE label value (``"<scope>:<reason>"``) rather than two labels because
    :func:`_collect_by_label` assumes one sample per label value.

    Single writer: ``tortoise.embeddings._note_vectorless_write``, called from
    ``encode_for_row``'s bounded decline — the one seam where a write decides
    its row carries no vector, so a new writer cannot leave the count behind.
    What that seam cannot see (whether the row already held a vector, and that
    one live create declines once per leg) is stated at
    ``DERIVED_EMBED_DECLINE_COUNT``.
    """
    DERIVED_EMBED_DECLINE_COUNT.labels(decline=f"{scope}:{reason}").inc()


def derived_embed_decline_counts() -> dict[str, int]:
    """In-process snapshot of ``DERIVED_EMBED_DECLINE_COUNT``, by ``decline`` (#13417)."""
    return _collect_by_label(DERIVED_EMBED_DECLINE_COUNT, "decline")


def record_journal_write_failure() -> None:
    """Count one failed append to a CONFIGURED rebuild journal (#4240).

    Called by ``TortoiseSDK._emit_event`` when ``log.append`` raises. The append
    is fail-soft on purpose (the graph mutation already succeeded), so this is
    the observable degradation signal: the record is absent from the journal and
    a later rebuild cannot restore it.
    """
    JOURNAL_WRITE_FAILURE_COUNT.inc()


def journal_write_failure_count() -> int:
    """In-process snapshot of ``JOURNAL_WRITE_FAILURE_COUNT`` (#4240).

    ``/metrics`` carries the Prometheus text form; this is the readable form,
    used by ``metrics()`` and by tests (mirrors ``analytics_outcome_counts``).
    """
    return _counter_val(JOURNAL_WRITE_FAILURE_COUNT)


def record_audit_fallback_drop(reason: str) -> None:
    """Count one audit event that reached NO durable sink (#7924 review).

    ``reason`` is ``"unresolvable_path"`` (the fallback location could not be
    resolved — a malformed ``$HOME`` or a non-absolute base) or
    ``"write_failed"`` (the JSONL append raised). Called from
    ``audit_events._write_fallback``, whose swallow is deliberate.
    """
    AUDIT_FALLBACK_DROP_COUNT.labels(reason=reason).inc()


def audit_fallback_drop_counts() -> dict[str, int]:
    """In-process snapshot of ``AUDIT_FALLBACK_DROP_COUNT``, by reason (#7924)."""
    return _collect_by_label(AUDIT_FALLBACK_DROP_COUNT, "reason")


def _admit_telemetry_drop_site(label: str) -> str:
    """Admit ``label`` as a telemetry-drop metric child, folding past the cap.

    The bounded-admission form for the #4095 drop dimension. It is hard-bound to
    ``_TELEMETRY_DROP_SITE_LOCK`` and is therefore a THIRD lock-bound twin beside
    ``_admit_egress_label`` (#5315) and ``_admit_bounded_label``
    (#4490/#5420), NOT a generic helper: each admits under its OWN module lock,
    so one shared body would make one dimension's admission block on another's
    and let a change to one lock change the other's behaviour — the reason the
    compute twin records itself as "COMPUTE-BOUND, NOT GENERIC". It carries the
    compute twin's unlocked folded-label short-circuit (the egress twin lacks
    it): a label already folded must never take the lock again, or every later
    drop at that site pays a module-global lock for the process lifetime.

    The FILTER is deliberately NOT copied — ``record_telemetry_drop`` reuses the
    shared ``_utf8_safe`` sanitizer, per #5420's lesson (a duplicated
    security-relevant filter drifts on a one-sided edit).
    """
    if label in _TELEMETRY_DROP_SITES:
        return label
    # The sentinel is unreachable as a real label (every rendered label carries
    # the ``|`` the join inserts), so this branch cannot misfile a legitimate
    # site the way the compute twin's ``__other__`` collision could.
    if len(_TELEMETRY_DROP_SITES) >= TELEMETRY_DROP_MAX_SITES:
        return TELEMETRY_DROP_OTHER
    with _TELEMETRY_DROP_SITE_LOCK:
        if label in _TELEMETRY_DROP_SITES:
            return label
        if len(_TELEMETRY_DROP_SITES) >= TELEMETRY_DROP_MAX_SITES:
            _TELEMETRY_DROP_SITES.add(TELEMETRY_DROP_OTHER)
            return TELEMETRY_DROP_OTHER
        _TELEMETRY_DROP_SITES.add(label)
        return label


def record_telemetry_drop(site: str) -> None:
    """Count one allowlist-dropped telemetry key by site (#4095).

    ``site`` is the ``hosted_api._telemetry_drop_site_label`` rendering of a
    drop site, which is what the internal ``/status`` block keys on too, so the
    two published surfaces cannot disagree about which site a drop belongs to.

    The label space is bounded HERE rather than trusted from the caller (see
    ``_admit_telemetry_drop_site``): once ``TELEMETRY_DROP_MAX_SITES`` distinct
    sites are admitted, every further one folds into ``TELEMETRY_DROP_OTHER``
    for the process lifetime. Admission is first-come and permanent — eviction
    would either drop already-counted drops (removing the child) or grow the
    child set without bound (keeping it).

    A non-``str`` label is coerced rather than refused, but this is NOT a
    never-raises contract: a raising label reaches the caller, which contains it
    (``hosted_api._telemetry_count_drop``) because it must not widen
    ``_report_unregistered``'s raise contract.
    """
    label = _admit_telemetry_drop_site(
        _utf8_safe(site if isinstance(site, str) else str(site)))
    TELEMETRY_DROP_COUNT.labels(site=label).inc()


def telemetry_drop_counts() -> dict[str, int]:
    """In-process snapshot of ``TELEMETRY_DROP_COUNT``, keyed by site (#4095).

    ``/metrics`` carries the Prometheus text form of the same counter; this is
    the readable form, published on ``metrics()`` (the surface the hosted app
    and the MCP ``tortoise_health`` tool serve) so the drops are observable in
    production instead of only in tests.
    """
    return _collect_by_label(TELEMETRY_DROP_COUNT, "site")


def record_cost(team: str, cents: int) -> None:
    """Set a team's ALLOCATED fixed/shared SaaS cost for the current month.

    #4493: idempotent (``.set``, not ``.inc``) — the allocation is recomputed
    every refresh, so an increment would double-count and could never express a
    period rollover. ``cents`` is integer (avoids float drift); a negative value
    is clamped to 0 rather than publishing a nonsensical credit.

    The single production caller is
    ``tortoise.cost_allocation.refresh_and_publish`` — this is an ALLOCATION
    (a policy applied to a stated total), not a measured cost.
    """
    TEAM_COST.labels(team=team).set(max(0, int(cents)))


def record_analytics_outcome(outcome: str) -> None:
    """Count one analytics write by its terminal outcome (#3820).

    ``outcome`` is a member of ``hosted_api._ANALYTICS_OUTCOMES``; the caller
    owns that vocabulary and increments this AFTER the sink leg resolved, so a
    write cannot be counted as delivered before it was.
    """
    ANALYTICS_OUTCOME_COUNT.labels(outcome=outcome).inc()


def _sum_by_label(metric, label: str, *, cast=float) -> dict:
    """SUM one labelled counter's samples per *label* value (#5045).

    The org-attributed dimensions (``egress``, ``compute``) are counters with a
    SECOND label — a route class, an origin axis — so their per-org figure is a
    sum ACROSS those other labels. That is a different operation from
    :func:`_collect_by_label`'s one-sample-per-label read of a single-label
    family (which keeps the last sample and would silently drop every path but
    one), so the two stay separate rather than being merged into a helper whose
    name promises one behaviour and whose caller needs the other.

    ONE implementation for both dimensions: #5045's point is that a dimension
    differs in its unit and its attribution key, never in how a labelled counter
    is read. ``cast`` is the only per-dimension difference (bytes are integer;
    seconds are float).

    The ``_created`` series is skipped so a creation TIMESTAMP can never be
    summed as a measurement, and a family that lost the ``label`` label is
    skipped rather than recorded under a literal ``None`` key.
    """
    totals: dict = {}
    for family in metric.collect():
        for sample in family.samples:
            # Read ONLY the measurement counter. The created series of the client
            # the lock resolves is ``<name>_created``, so the second operand is
            # not reachable there — it is kept so that a client naming it
            # ``_created_total`` could not have its creation TIMESTAMP summed as
            # a measurement.
            if (not sample.name.endswith("_total")
                    or sample.name.endswith("_created_total")):
                continue
            value = sample.labels.get(label)
            if value is None:
                continue
            totals[value] = totals.get(value, cast(0)) + cast(sample.value)
    return totals


def _collect_by_label(metric, label: str, *, sample_suffix: str = "_total") -> dict[str, int]:
    """In-process snapshot of one labelled metric family, keyed by *label*.

    ONE extraction declaration for every reader: the two families differ ONLY
    in the sample-name suffix (a ``Counter`` exports ``…_total``; a ``Gauge``
    exports the bare family name), and that difference is exactly why the
    counter-shaped helpers read a Gauge as 0 — the bug class #4493 fixes.

    ``sample_suffix=None`` matches the bare family name (Gauge).

    ⚠️ This KEEPS the last sample per label value and therefore assumes ONE
    sample per label — true for these single-label families, false for the
    multi-label org counters, which use :func:`_sum_by_label`.
    """
    counts: dict[str, int] = {}
    for family in metric.collect():
        for sample in family.samples:
            if sample_suffix is not None:
                if not sample.name.endswith(sample_suffix):
                    continue
            elif sample.name.endswith("_total") or sample.name.endswith("_created"):
                continue
            value = sample.labels.get(label)
            if value is not None:
                counts[value] = int(sample.value)
    return counts


def analytics_outcome_counts() -> dict[str, int]:
    """In-process snapshot of ``ANALYTICS_OUTCOME_COUNT``, keyed by outcome.

    ``/metrics`` carries the Prometheus text form of the same counter; this is
    the readable form, for tests and for any operator-facing surface that has
    no scrape (today nothing scrapes it in production — see #3820's audit:
    ``serve_health`` is not a ``fly.toml`` process).
    """
    return _collect_by_label(ANALYTICS_OUTCOME_COUNT, "outcome")


def team_cost_cents() -> dict[str, int]:
    """In-process snapshot of ``TEAM_COST`` (allocated cents), keyed by org.

    #4493: the readable form of the per-org allocation. It reads the GAUGE's
    bare sample names (``sample_suffix=None``) — the counter-shaped helpers
    (``_collect_by_label``'s default, ``_counter_value`` in the tests) filter
    ``_total`` and would silently read every Gauge as 0, which is precisely
    the dead-hook defect this metric was just rescued from.
    """
    return _collect_by_label(TEAM_COST, "team", sample_suffix=None)


def clear_team_cost() -> None:
    """Drop every ``TEAM_COST`` child (the TEST SEAM and the documented pruner).

    Production does NOT clear the family before a re-publish: ``/metrics`` is
    served by another thread, so a clear-then-set would let a scrape observe an
    empty or partial family on every refresh. The production writer records the
    new children first and then calls :func:`prune_team_cost` to remove only the
    ones that are gone. This function remains for tests (and as the blunt
    "drop everything" escape hatch). Never called on an unreadable refresh —
    clearing there would make "unreadable" indistinguishable from "zero cost"
    (#4493)."""
    TEAM_COST.clear()


def prune_team_cost(keep: set[str]) -> None:
    """Remove every ``TEAM_COST`` child whose label is not in *keep*.

    #4493: the production pruner. The allocation writer records the new/updated
    children FIRST and prunes LAST, so a scrape on the ``/metrics`` thread can
    never observe a gap (the clear-then-set race). An org deleted from the
    fleet still cannot keep a stale value forever: its label is simply not in
    *keep* on the next successful refresh.

    Reads the family's current labels through the GAUGE's bare sample names
    (:func:`team_cost_cents`), not the counter-shaped ``_total`` filter that
    would read every child as absent.
    """
    for label in list(team_cost_cents()):
        if label not in keep:
            TEAM_COST.remove(label)


def _is_transient_connect_error(exc: BaseException) -> bool:
    """True for a TRANSIENT connection-level probe failure — the one class a
    single retry may legitimately clear (a DB server mid-startup / momentarily
    unreachable under parallel load).

    OSError covers ConnectionRefusedError and socket errors (refused, DNS/
    gaierror — a startup DNS race is exactly the transient class the retry
    targets); the redis client raises its OWN ConnectionError class
    (redis-py 8.x) that is NOT an OSError subclass, so match the name too.
    Builtin TimeoutError IS an OSError subclass but is NEVER retried (a hung
    DB stays hung) — excluded FIRST. Everything else — redis TimeoutError,
    auth/response errors, arbitrary RuntimeErrors — is NOT retried: a
    genuinely broken DB must keep flipping /health to degraded without the
    retry masking it (#1565).
    """
    if isinstance(exc, TimeoutError):
        return False
    if isinstance(exc, OSError):
        return True
    return type(exc).__name__ == "ConnectionError"


class _WorkerBacklogFull(concurrent.futures.TimeoutError):
    """A worker's bounded backlog refused a submission.

    Subclass of ``concurrent.futures.TimeoutError`` so the historical
    ``run_on_daemon_worker`` contract (a saturated backlog surfaces as
    ``concurrent.futures.TimeoutError``) is unchanged, while
    ``run_control_plane_call`` can tell a REFUSED submission apart from a
    builtin ``TimeoutError`` raised by the callable itself (#3498 review).
    """


class _WorkerQueue:
    """One lock orders admission, cancellation, dispatch and completion."""

    def __init__(self, capacity: int, workers: int) -> None:
        self.capacity = capacity
        self.workers = workers
        self.changed = threading.Condition()
        self.pending: OrderedDict[concurrent.futures.Future, Callable] = OrderedDict()
        self.running: dict[concurrent.futures.Future, float] = {}
        self.cancelled_total = 0

    def full(self) -> bool:
        with self.changed:
            return 0 < self.capacity <= len(self.pending)

    def put_nowait(self, item) -> None:
        fn, future = item
        with self.changed:
            if self.full():
                raise queue.Full
            self.pending[future] = fn
            future.add_done_callback(self._discard_cancelled)
            self.changed.notify_all()

    def _discard_cancelled(self, future) -> None:
        if not future.cancelled():
            return
        with self.changed:
            if future in self.pending:
                del self.pending[future]
                # We own the executor's notification to wait()/as_completed()
                # when a cancelled entry never reaches a consumer.
                future.set_running_or_notify_cancel()
                self.cancelled_total += 1
                self.changed.notify_all()

    def get(self, reserve_after: float | None = None):
        with self.changed:
            while True:
                if not self.pending:
                    self.changed.wait()
                    continue
                if reserve_after is not None:
                    if len(self.running) < self.workers:
                        self.changed.wait()
                        continue
                    remaining = min(self.running.values()) + reserve_after - time.monotonic()
                    if remaining > 0:
                        self.changed.wait(remaining)
                        continue
                future, fn = self.pending.popitem(last=False)
                if future.set_running_or_notify_cancel():
                    self.running[future] = time.monotonic()
                    self.changed.notify_all()
                    return fn, future
                # cancel() won but its callback has not acquired the lock yet.
                self.cancelled_total += 1
                self.changed.notify_all()
                del fn, future

    def snapshot(self) -> dict | None:
        if not self.changed.acquire(blocking=False):
            return None
        try:
            cancelled = sum(f.cancelled() for f in self.pending)
            now = time.monotonic()
            return {
                "workers": self.workers,
                "busy": len(self.running),
                "queue_depth": len(self.pending) - cancelled,
                "cancelled_queued": cancelled,
                "cancelled_queued_total": self.cancelled_total,
                "oldest_in_flight_s": now - min(self.running.values(), default=now),
            }
        finally:
            self.changed.release()


class _SingleSlotWorker:
    """ONE (or more) process-lifetime daemon threads running submitted callables.

    #2850: ``_probe_once`` used to build a NEW ``ThreadPoolExecutor`` on every
    probe and abandon its worker on timeout (``shutdown(wait=False)``). A
    black-holed FalkorDB makes that worker block for the lifetime of the
    socket call, so every probe leaked a thread (repro: 10 hung ``probe_db``
    calls → +10 live ``ThreadPoolExecutor-N_0`` threads) plus the DB
    connection that abandoned call was holding.

    Threads are allocated once, never replaced on timeout. The interactive
    write pool has one additional reserve consumer. It draws from the same
    FIFO only when all normal slots are busy and a call is past its deadline.
    No running call is killed, copied or resubmitted.

    Daemon, NOT ``ThreadPoolExecutor`` (whose workers are non-daemon): a
    wedged probe must never block interpreter/uvicorn shutdown — Fly SIGTERMs
    the machine and ``concurrent.futures.thread._python_exit`` would join the
    stuck worker forever.

    #3498: ``workers`` > 1 turns this into a BOUNDED MULTI-WORKER pool — N
    daemon threads draining the SAME bounded queue. The single-slot default is
    unchanged, so probe behaviour is bit-identical. The multi-worker shape
    exists for the control-plane/auth offload seam: a 2–6-round-trip-per-
    request auth path on ONE slot would serialise auth to roughly one
    concurrent request, which is why this defect is not fixed by routing auth
    onto the existing single-slot probe worker.
    """

    #: Bounded backlog: a wedged probe must not let submissions grow the
    #: queue without limit. Overflow fails fast (a refused submission is
    #: UNOBSERVED since #3683, so ``metrics()`` reports ``unknown``; a caller
    #: reading ``probe_db``'s ``ok`` merely sees not-ok) instead of buffering
    #: forever.
    MAX_BACKLOG = 32

    def __init__(self, name: str, workers: int = 1,
                 max_backlog: int | None = None, *, reserve_after: float | None = None) -> None:
        if workers < 1:
            raise ValueError(f"workers must be >= 1 (got {workers!r})")
        self._name = name
        self._max_backlog = self.MAX_BACKLOG if max_backlog is None else max_backlog
        self._queue = _WorkerQueue(self._max_backlog, workers)
        # ``workers == 1`` keeps the historical thread name EXACTLY (ops
        # recipes and tests match on it); a pool suffixes each thread with its
        # index so a trace can tell the pool members apart.
        self._threads = [
            threading.Thread(
                target=self._loop,
                name=name if workers == 1 else f"{name}-{i}",
                daemon=True,
            )
            for i in range(workers)
        ]
        if reserve_after is not None:
            self._threads.append(threading.Thread(
                target=self._loop, args=(reserve_after,), name=f"{name}-reserve", daemon=True))
        for thread in self._threads:
            thread.start()

    @property
    def alive(self) -> bool:
        # ``any`` (not ``all``): one pool member dying must not be reported as
        # a dead pool while its siblings are still draining work. A fully dead
        # pool still reads not-alive and is recreated by ``daemon_worker``.
        return any(t.is_alive() for t in self._threads)

    @property
    def workers(self) -> int:
        return self._queue.workers

    def _loop(self, reserve_after: float | None = None) -> None:
        while True:
            fn, future = self._queue.get(reserve_after)
            try:
                future.set_result(fn())
            except BaseException as exc:
                future.set_exception(exc)
            finally:
                self._settle(future)
                # An idle worker must release the last callable and its result.
                del fn, future

    def _settle(self, future: concurrent.futures.Future) -> None:
        with self._queue.changed:
            self._queue.running.pop(future, None)
            self._queue.changed.notify_all()

    def drain(self, timeout: float | None = None) -> bool:
        """Wait until every callable submitted BEFORE this call has COMPLETED.

        A COMPLETION barrier, not a queue barrier: queued AND running work
        counts, so it returns only once nothing submitted earlier can still act.

        ⛔ ``submit`` a no-op per worker and await those futures is NOT
        equivalent, and was measured to fail: with N workers, a no-op is dequeued
        by whichever worker is free, so a fast worker consumes several no-ops
        while another worker still holds a real item — every no-op completes
        while that item is still in flight. Only an in-flight register can
        answer "is anything still able to run?".

        Why this exists (#10618 cycle-4 review): these pools are
        PROCESS-LIFETIME daemon threads, so work can outlive the caller that
        submitted it (a bound miss abandons the await, not the submission). A
        test that ends with work still in flight leaks it into whatever global
        the callable resolves when it eventually runs — an order-dependent
        outcome, i.e. a harness defect (#5049 rule 4). Draining is how a harness
        quiesces the pool BEFORE tearing its seams down.

        Returns ``False`` only on a ``timeout`` expiry (never raises); ``None``
        waits indefinitely. NON-destructive: the threads keep running, since the
        pools are process-lifetime on purpose (#10618/#3060) — unlike
        ``Executor.shutdown(wait=True)``, which would terminate them.
        """
        with self._queue.changed:
            return self._queue.changed.wait_for(
                lambda: not self._queue.pending and not self._queue.running, timeout)

    def submit(self, fn):
        """Queue ``fn``; return a Future the CALLER bounds with a timeout.

        A saturated backlog means the worker is wedged and callers are piling
        up — fail fast (a refused submission is unobserved since #3683, so the
        probe reports ``unknown``, not ``degraded``) rather than queueing
        without bound.
        """
        future: concurrent.futures.Future = concurrent.futures.Future()
        try:
            self._queue.put_nowait((fn, future))
        except queue.Full:
            future.set_exception(
                _WorkerBacklogFull(
                    f"{self._name} backlog full ({self._max_backlog}) — worker wedged"))
        return future


_PROBE_WORKER: _SingleSlotWorker | None = None
_PROBE_WORKER_LOCK = threading.Lock()


def _probe_worker() -> _SingleSlotWorker:
    """Lazy singleton — no thread is created until the first probe runs."""
    global _PROBE_WORKER
    worker = _PROBE_WORKER
    if worker is None or not worker.alive:
        with _PROBE_WORKER_LOCK:
            worker = _PROBE_WORKER
            if worker is None or not worker.alive:
                worker = _SingleSlotWorker("tortoise-probe-worker")
                _PROBE_WORKER = worker
    return worker


def _reset_probe_worker() -> None:
    """Drop the shared worker so the next probe lazily starts a fresh one.

    Escape hatch for tests and for ops recovery when a probe thread is
    presumed wedged past any realistic socket timeout. The old (possibly
    wedged) thread is a daemon — it is abandoned, never joined.
    """
    global _PROBE_WORKER
    with _PROBE_WORKER_LOCK:
        _PROBE_WORKER = None


#: Named process-wide daemon workers for blocking work that must NOT occupy
#: the event loop's shared default executor.
_DAEMON_WORKERS: dict[str, _SingleSlotWorker] = {}
_DAEMON_WORKERS_LOCK = threading.Lock()


def daemon_worker(name: str, *, workers: int = 1,
                  max_backlog: int | None = None, reserve_after: float | None = None) -> _SingleSlotWorker:
    """Process-wide named DAEMON worker pool (lazily started).

    ``workers=1`` (the default) is the historical single-slot worker; a larger
    ``workers`` builds the bounded multi-worker pool #3498 needs for the
    control-plane seam.

    #2850: ``asyncio.to_thread`` submits to the loop's DEFAULT executor, whose
    workers are NON-daemon — and ``asyncio.run`` calls
    ``loop.shutdown_default_executor()``, which **joins every worker**. So a
    ``to_thread`` call blocked on a black-holed socket does not merely stall
    its own await: it makes uvicorn's whole process shutdown wait for that
    thread (until the socket timeout, or forever with no timeout).

    A ``_SingleSlotWorker`` is a daemon, so a wedged call can be abandoned at
    interpreter exit and a cancelled task never delays shutdown.
    """
    with _DAEMON_WORKERS_LOCK:
        worker = _DAEMON_WORKERS.get(name)
        if worker is None or not worker.alive:
            worker = _SingleSlotWorker(name, workers=workers,
                                       max_backlog=max_backlog, reserve_after=reserve_after)
            _DAEMON_WORKERS[name] = worker
        return worker


def reset_daemon_worker(name: str) -> None:
    """Drop a named daemon worker so the next call lazily starts a fresh one.

    The general form of ``_reset_graph_size_worker`` / ``_reset_probe_worker``:
    the escape hatch for tests and for ops recovery when a call is presumed
    wedged past any realistic budget. The old thread is a DAEMON — abandoned,
    never joined — so one permanently stalled callable cannot pin the single
    slot for the life of the process and force a process restart. Introduced
    for #11892's quota-state worker, which had no hatch of its own (fresh review
    of #12426, P2: a black-holed count would have silenced `health.quota` until
    the next deploy).

    ⛔ ``PROBE_STARTER_NAME``'s pool is ALSO cached by the probe coordinator
    (``_PROBE_STARTER_CACHE``, so the probe-start hot path takes no lock).
    Dropping only the registry entry left this hatch a silent NO-OP: the cached
    pool is still alive, so the next start reuses it and the operator sees no
    effect AND no signal — from the hatch they were told to pull. Both handles
    are dropped together.

    ⛔ The cache is assigned WITHOUT taking ``_PROBE_STARTER_LOCK``, and must
    stay that way: this is reachable from ``reset_probe_starter()``, which
    already HOLDS that lock, and it is the INNER lock of the order
    ``_probe_starter`` takes (cache lock -> this registry lock). Re-entering the
    outer lock here is a straight deadlock on a non-reentrant Lock (measured:
    the whole suite hung inside ``reset_probe_starter``).
    """
    global _PROBE_STARTER_CACHE
    with _DAEMON_WORKERS_LOCK:
        _DAEMON_WORKERS.pop(name, None)
        if name == PROBE_STARTER_NAME:
            _PROBE_STARTER_CACHE = None


def _consume_future_exception(future) -> None:
    """Retrieve a finished future's exception so an abandoned failure is not
    reported only as an unattributed asyncio warning. NEVER raises.

    Registered by ``_await_future`` on the wrap_future awaitable of the
    non-cancellable lane. Calling ``exception()`` is what marks the exception
    RETRIEVED (clears ``Future._log_traceback``); without it, a failure that
    lands AFTER the await bound was abandoned surfaces ONLY as asyncio's
    "Future exception was never retrieved" when the future is collected.
    """
    with contextlib.suppress(Exception):
        if not future.cancelled():
            future.exception()


async def _await_future(future, *, timeout: float | None,
                        cancel_on_timeout: bool = True):
    """Await a concurrent Future, optionally bounded.

    Shared by ``run_on_daemon_worker`` and ``run_control_plane_call`` so the
    wrap/cancel/bound semantics have ONE implementation (#3498 review — the
    two offload await paths must not drift).

    ``cancel_on_timeout=False`` (#4456) is for work whose DELIVERY matters.
    ``asyncio.wait_for`` cancels the awaitable it is handed, and
    ``asyncio.wrap_future`` propagates that cancellation to the underlying
    ``concurrent.futures.Future``. For a submission still QUEUED (never
    dequeued) that ``cancel()`` SUCCEEDS; when a worker later dequeues it,
    ``set_running_or_notify_cancel()`` returns False and
    ``_SingleSlotWorker._loop`` SKIPS the callable — the work is silently
    DROPPED, not merely abandoned. ``asyncio.shield`` keeps the
    ``wrap_future`` awaitable alive, so the bound abandons only the AWAIT and
    a QUEUED submission still runs. Callers for which fail-closed
    abandonment is correct keep the default ``True``.

    On the non-cancellable lane the abandoned awaitable has NO retriever, and
    ``shield`` does NOT supply one: in CPython 3.12 ``_outer_done_callback``
    runs on outer-cancel and, because the inner is not yet done (exactly the
    bound-miss case), REMOVES ``_inner_done_callback`` — whose only job was
    ``inner.exception()``. The wrapped future's outcome is therefore consumed
    HERE (#4456), and ``run_control_plane_call`` attributes a later failure at
    the op level.
    """
    awaitable = asyncio.wrap_future(future)
    if timeout is None:
        return await awaitable
    if not cancel_on_timeout:
        awaitable.add_done_callback(_consume_future_exception)
        awaitable = asyncio.shield(awaitable)
    return await asyncio.wait_for(awaitable, timeout)


async def run_on_daemon_worker(fn, *, name: str, timeout: float | None = None):
    """Await blocking ``fn`` on a named daemon worker — never the shared pool.

    Cancellation is prompt: cancelling the task wakes it at the ``await``
    immediately; the (daemon) worker thread is abandoned, so shutdown is never
    blocked behind a wedged call. A saturated worker backlog raises
    ``concurrent.futures.TimeoutError`` to the caller (fail fast).

    ``timeout`` (#3498) is an OPTIONAL explicit WAIT BOUND on the submission.
    ``None`` (the default) preserves the historical unbounded await for the
    probe lane. When given, a worker that has not completed within the bound
    raises ``TimeoutError`` to the caller and the (daemon) thread is
    ABANDONED — ``wait_for`` cancels the awaitable, not the thread (CPython
    #87185), which is why the outer bound must remain above the probe's own
    inner bound (see the probe-bound ordering tests).
    """
    from tortoise.hosted_coordination import submit

    future = submit(daemon_worker(name), fn)
    return await _await_future(future, timeout=timeout)


# ── #3498: bounded multi-worker CONTROL-PLANE offload seam ────────────────
#
# The auth/session path (``tortoise/supabase_control.py`` — 0 ``async def``
# across ~100 functions, ``httpx.Client`` transport) is SYNCHRONOUS by
# construction, so every async handler that needs it bridges to a blocking
# API. ``asyncio.to_thread`` submits to the loop's SHARED default executor
# (``min(32, cpu+4)`` = 6 workers on the 2-vCPU production machine) which
# ``/health``'s DB probe also uses — the #3060 lesson. (#10618 moved the
# per-request abuse hooks OFF that pool; the lesson is unchanged, because the
# shared pool is still 6 workers with an unbounded wait.)
# The existing ``run_on_daemon_worker`` is dedicated but SINGLE-SLOT, so a
# 2–6-round-trip-per-request auth path on it would collapse auth concurrency
# to roughly one request and convert a stall into fail-fast 503s.
#
# This seam is the third option: a DEDICATED, MULTI-WORKER, BOUNDED pool with
# an explicit wait bound and a fail-closed error. It is separate from the
# probe workers (its own name) so the /health probe budget and the auth path
# can never starve each other.
#
# #3498 review P1: it is ALSO split into named pools. Best-effort work
# (``update_last_used``, the analytics emit, the GitHub repo count) must not
# occupy the auth slots — a telemetry burst or a hung display-only GitHub call
# parking every auth worker is the same total-auth-outage blast radius this
# issue is about. ``best_effort=True`` protects the CALLER; the separate pool
# protects the AUTH CALLERS sharing capacity. #3669 adds a THIRD pool for the
# attacker-reachable OAuth client-resolution lane (see
# ``CONTROL_PLANE_OAUTH_WORKER_NAME``).
CONTROL_PLANE_WORKER_NAME = "tortoise-control-plane"

#: The best-effort pool's name — never shares slots with ``auth``.
CONTROL_PLANE_TELEMETRY_WORKER_NAME = "tortoise-telemetry"

#: Pool size. The calls are network-bound (PostgREST), so a small multiple of
#: the loop's parallelism is what removes the serialisation a single slot
#: would impose. Deliberately modest: on the 2-vCPU production machine a large
#: pool buys no throughput, only parked threads.
CONTROL_PLANE_WORKERS = 8

#: Best-effort pool size — smaller: it is off the critical path.
CONTROL_PLANE_TELEMETRY_WORKERS = 4

#: Bounded backlog. A saturated queue means the pool is wedged; submissions
#: fail fast (mapped to a 503) instead of buffering without bound.
CONTROL_PLANE_BACKLOG = 128

#: Best-effort backlog — larger, because best-effort submissions that are
#: refused are simply dropped (never a user-visible failure).
CONTROL_PLANE_TELEMETRY_BACKLOG = 256

#: #5324: a DEDICATED pool for the STRIPE BILLING NOTIFY lane
#: (``notify_billing_event`` — a blocking Resend email POST plus a blocking
#: Telegram POST, both off the event loop via ``_cp_offload``).
#:
#: This is the ONE payload the code itself calls UNRECOVERABLE: the
#: ``WebhookEvent`` idempotency marker is committed BEFORE the notify, so a
#: REFUSED submission (bounded backlog full — the callable never runs) is a
#: PERMANENT loss, because Stripe's retry then sees ``is_first=False``. #4456
#: routed it through the shared ``telemetry`` pool, where ``update_last_used``,
#: ``analytics_event``, ``github_repos_count`` and
#: ``data_source_demand_read`` compete for the same slots — so a generic
#: telemetry stall could REFUSE the one payload that cannot be re-sent. A pool
#: of its OWN removes that cross-tenant driver: the billing notify can now only
#: be refused by the billing-notify lane itself, i.e. by its own provider being
#: wedged. It is the #3498 review P1 isolation argument applied to a DELIVERY
#: guarantee rather than to latency (``telemetry`` #3498, ``oauth`` #3669,
#: ``graph`` #3773, ``org`` #7678).
#:
#: WIDTH = 2. The call is TWO blocking HTTP legs with a 15 s timeout each
#: (``notify._send_resend``; ``telegram_push.send_message``), so one notify can
#: occupy a worker for ~30 s while the webhook's own await is abandoned at the
#: seam's 10 s bound (``cancel_on_timeout=False`` keeps it running). Width 2
#: means one wedged notify leaves a worker draining — width 1 could not, and an
#: unrecoverable payload must not have a single point of self-refusal. It is
#: NOT a regression on ordering: the 4-worker telemetry pool it came from gave
#: no cross-event ordering either, and each notification is self-describing and
#: independently delivered, so order is cosmetic here. Two is still HALF the
#: telemetry pool it replaced, because this lane is O(billing-events), not
#: O(requests).
#:
#: BACKLOG = 64, sized for a Stripe RETRY cluster rather than for telemetry
#: noise: a control-plane or provider outage makes Stripe re-deliver, and its
#: exponential backoff spreads retries over days but clusters the events of one
#: outage. 64 absorbs that cluster while the lane's own provider is degraded,
#: and is 4x below the 256 the notify inherited from generic telemetry. It
#: stays BOUNDED, so a genuinely wedged lane still fails fast (and escalates
#: through ``alert_billing_notify_refused``) instead of buffering without limit.
#: Deliberately NOT ``_SingleSlotWorker.MAX_BACKLOG`` (32) either: 32 is the
#: generic probe default, and a value that coincides with it would make the
#: selector's ``max_backlog=`` pass-through unmeasurable
#: (``tests/test_billing_notify_pool_5324.py``).
CONTROL_PLANE_BILLING_WORKER_NAME = "tortoise-billing-notify"
CONTROL_PLANE_BILLING_WORKERS = 2
CONTROL_PLANE_BILLING_BACKLOG = 64

#: #10618: a DEDICATED pool for the per-request ``#308`` telemetry hooks
#: (``hosted_api._abuse_post_auth`` and its two siblings, plus
#: ``first_api_call``, AND — since #10720 — the `/mcp` R4 geo hook in
#: ``mcp_auth.OrgResolutionMiddleware.dispatch``), which are awaited on EVERY
#: authenticated request on either serving surface.
#:
#: They are not on ``telemetry`` because that pool also carries the
#: **unrecoverable** ``billing_notify`` (its ``WebhookEvent`` marker is already
#: committed, so a refused submission is a notification lost for good — see
#: ``hosted_api._log_billing_notify_refused``), which since #5324 has its OWN
#: ``billing`` pool. ``check_new_country`` does a PostgREST round trip on a cold
#: geo cache (``abuse.py``; the lookup used to span a PROCESS-GLOBAL lock, fixed
#: in #10720), so a cold geo stall must never be offered the capacity a
#: permanently-lost billing notify needs; on their OWN pool the hooks can only
#: ever starve themselves (#3060's rule).
CONTROL_PLANE_ABUSE_WORKER_NAME = "tortoise-abuse"

#: Hook pool size. Each call is microseconds of accounting plus, on a cold geo
#: cache, one country lookup; four is the same order as the telemetry pool and
#: keeps parked threads off a 2-vCPU machine.
CONTROL_PLANE_ABUSE_WORKERS = 4

#: Hook backlog — the same size as ``telemetry``'s. A refusal here is a real
#: drop, so it is REPORTED (see ``log_abuse_hook_refused`` below) rather
#: than swallowed.
CONTROL_PLANE_ABUSE_BACKLOG = 256

#: #16700: a DEDICATED bounded lane for post-write metering increments, so an
#: interactive MCP write response never waits for a control-plane RPC that is
#: bookkeeping rather than durability. Separate from ``abuse`` because abuse
#: hooks are per-request telemetry while this ledger is billing-relevant, and
#: separate from ``auth``/``graph`` so neither can starve the other.
CONTROL_PLANE_METERING_WORKER_NAME = "tortoise-metering"
CONTROL_PLANE_METERING_WORKERS = 2
CONTROL_PLANE_METERING_BACKLOG = 128

#: #17224: dedicated lane for best-effort memory-injection feedback writes.
#: Kept out of ``telemetry`` because per-request feedback writes must never
#: consume the lane that carries billing-notify-adjacent telemetry (#5324 gave
#: the unrecoverable ``billing_notify`` its own pool).
CONTROL_PLANE_FEEDBACK_WORKER_NAME = "tortoise-feedback"
CONTROL_PLANE_FEEDBACK_WORKERS = 2
CONTROL_PLANE_FEEDBACK_BACKLOG = 128

#: #3669: a THIRD pool, for the OAuth client-resolution lane. A CIMD fetch is
#: attacker-reachable (an unauthenticated ``client_id`` URL), so sharing the
#: ``auth`` pool would let a fetch flood occupy every auth slot — the same
#: isolation argument that split ``telemetry`` out (#3498 review P1), applied
#: to a new attacker class. Sized ABOVE ``cimd.MAX_IN_FLIGHT_FETCHES`` so the
#: CIMD in-flight cap is the binding constraint on FETCHES (defence in depth),
#: with the remaining workers carrying the token grants and registry reads.
#: NOTE the token grants share this pool and are awaited with no offload wait
#: bound, so N concurrent grants can occupy N workers; a resolution submitted
#: while the pool is saturated waits on the shared backlog and fails closed at
#: its own bound. That read-lane pressure is accepted (bounded by the backlog
#: and the grant's httpx phase timeouts), not hidden.
CONTROL_PLANE_OAUTH_WORKER_NAME = "tortoise-oauth"
CONTROL_PLANE_OAUTH_WORKERS = 8
CONTROL_PLANE_OAUTH_BACKLOG = 64

#: #3773: a FOURTH pool, for the GRAPH lane offload — FalkorDB work, both
#: DATA-PLANE and REGISTRY reads (#3718; ``_get_registry()`` uses the existing
#: connection). The write handlers' per-request graph helpers (``_data_sdk``'s
#: connect / embedded anchor probe, ``_check_org_limit``'s count query) ran
#: inline on the loop
#: immediately before an already off-loaded write, so a blocked loop still
#: stalled every concurrent request for their duration. They reuse this seam's
#: bounded multi-worker pool, wait bound and fail-closed error, on a pool of
#: their OWN: a burst of graph writes must never park a single auth slot (the
#: #3498 review P1 isolation argument, applied to the data plane).
#:
#: Occupancy disclosure (the #3669-cycle-2 "not hidden" rule): a WRITE consumes
#: TWO here on most doors (the quota count, then the SDK open) and THREE where a
#: named kind adds the ``#5475``/``#9572`` kind gate — see
#: ``CONTROL_PLANE_GRAPH_BACKLOG``'s residual paragraph, which owns that number;
#: the REST ``/v1/events`` and ``/v1/dream`` handlers' SDK open also
#: submits here, and so does the org switcher's chunked graph LISTING (#3718:
#: one submission per ``_GRAPH_LIST_OFFLOAD_CHUNK`` orgs, on the cached
#: ``_registry_anchor()`` handle). That listing's Supabase mode is a PostgREST
#: read and submits on the ``auth`` pool instead, in smaller chunks sized for
#: THAT pool's 10 s bound rather than this one's
#: (``_GRAPH_LIST_CONTROL_PLANE_CHUNK``). The write-triggered ``_dream_worker``
#: does NOT (it builds inside the ``_DREAM_EXECUTOR`` item). The graph-bound
#: ``_data_sdk`` path
#: reaches a blocking CONTROL-plane PostgREST read (``_assert_graph_owned`` ->
#: ``get_control_plane().query("graphs")``), so a control-plane stall parks a
#: graph slot here and a bound miss on that read reports ``graph_unavailable``.
#: Routing the ownership probe through the control-plane pool is a follow-up;
#: the shared-capacity shape is accepted.
#:
#: #3718 (READ half — the lane's second consumer class, added with the six read
#: conversions, then widened by the second construction batch): the REST READ
#: handlers submit ONE entry per request here, for their per-request SDK
#: CONSTRUCTION only — ``GET /v1/points`` (``list_points``),
#: ``GET /v1/points/{id}`` (``get_point``), ``GET /v1/dream/health``
#: (``dream_health``), ``GET /v1/team`` (``org_info``), ``GET /v1/sessions``
#: (``list_sessions``), ``GET /v1/sessions/{id}`` (``get_session_detail``),
#: ``GET /v1/search`` (``search``), ``GET /v1/topics/{t}/summary``
#: (``topic_summary``), ``GET /v1/context`` (``session_context``) and
#: ``GET /v1/issue-insight`` (``issue_insight``), plus the two context
#: subscription reads (``GET /v1/context/subscriptions`` →
#: ``list_context_subscriptions`` and ``GET /v1/context/subscriptions/{id}/deliveries``
#: → ``list_context_deliveries``), which use the same seam.
#:
#: ⛔ This block is NOT the inventory of read-route graph constructions and does
#: not claim to be — deliberately, because a list restated here goes stale on
#: every burn-down slice (measured: three review rounds on this one diff caught
#: a stale count, an incomplete exception list, and a false ownership claim).
#: The inventory of read-route graph CONSTRUCTION is the declared sets in
#: ``tests/test_read_routes_loop_responsiveness.py``:
#: ``_OFFLOADED_ASYNC_BODIES`` (construction off the loop),
#: ``_OFFLOADED_ASYNC_BODIES_WITH_ON_LOOP_SDK_CONSTRUCTION`` and
#: ``_KNOWN_INLINE_ROUTE_RESIDUAL`` (construction still inline). Those sets
#: classify a body's construction state; they are NOT a list of THIS pool's
#: consumers, so do not derive the pool's read pressure from them — the sets are
#: wrong in BOTH directions (some bodies that submit here are in none of them;
#: some members never submit here at all). Enumerate the seam, not this list.
#: Do not infer "no read route construction is on the loop" from this block
#: either. Their graph READS do NOT come here: they ride the house
#: ``asyncio.to_thread`` default executor
#: (``dream_health``'s pass on ``_DREAM_EXECUTOR``), so a read request's
#: occupancy of this pool is exactly one submission, not one per read. Before
#: #3718 no dashboard OVERVIEW read touched this pool: what was already here is
#: named in the paragraphs above — the ``/v1/events`` and ``/v1/dream`` SDK
#: opens, the org switcher's chunked graph LISTING, and the graph-bound
#: ``_data_sdk`` control-plane ownership read. The consequences are stated
#: rather than hidden: (1) a WRITE burst that fills the backlog can now refuse a
#: dashboard read — the depth lives in ``CONTROL_PLANE_GRAPH_BACKLOG`` and is
#: deliberately NOT restated as a literal here, because it went stale the moment
#: #10893 sized it, and (2) the THREE of the ORIGINAL six whose routes
#: carry a ``#1591`` fail-soft arm — ``GET /v1/team``, ``GET /v1/sessions``,
#: ``GET /v1/sessions/{id}`` — now fail CLOSED with the 503
#: ``graph_unavailable`` body instead of that empty shape; ``GET /v1/points``,
#: ``GET /v1/points/{id}`` and ``GET /v1/dream/health`` were already
#: fail-closed on their read, so nothing changes for them. A capacity refusal
#: is not a store condition (#3892: never a clean empty for a store we could
#: not reach). That scoping of ``#1591`` is a departure from the "every
#: failure here is fail-soft" reading, so it carries an ``OVERRIDES:`` line at
#: each construction site and is relayed to #3718 (the burn-down tracker the
#: next slice reads), not left implicit in a 40k-line module. The second batch
#: carries the same departure: ``GET /v1/search`` would otherwise answer
#: ``{"results": [], "count": 0}`` on a busy pool — the #3892 shape — so its
#: capacity refusal is the 503 too, while a broken store still keeps
#: its documented ``status: degraded`` arm **when the read-status/residency flag
#: is on** (with both flags off, ``tortoise_fts_query`` re-raises and the route's
#: own 500 arm answers, exactly as before) — a domain error from ``_data_sdk``
#: propagates unchanged either way. That last clause is ENFORCED, not asserted:
#: the construction seam raises ``hosted_api._ProjectionOpenError`` for the
#: projection OPEN only, so the routes' impairment arm cannot absorb a fault from
#: ``_data_sdk`` itself (#10602 review P3).
#: Both costs are accepted for a construction that
#: otherwise blocks the loop on every dashboard load; if read pressure ever
#: saturates this lane, size it or give reads their own pool rather than
#: re-inlining. Pinned by
#: ``test_read_routes_submit_one_graph_pool_submission`` and
#: ``test_graph_pool_capacity_is_fail_closed_not_a_silent_empty`` in
#: ``tests/test_read_routes_loop_responsiveness.py``.
CONTROL_PLANE_GRAPH_WORKER_NAME = "tortoise-graph"
CONTROL_PLANE_GRAPH_WORKERS = 8

#: #10893: the graph lane's bounded backlog is sized to the CALLER'S budget,
#: not to a "generous" round number.
#:
#: What a backlog bounds is QUEUE WAIT, and this lane is the one place where
#: the queue's clock is NOT the lane's own wait bound. ``graph_offload_timeout_s``
#: is ~30 s (``probe_setup_timeout()`` + a margin) because it must cover a COLD
#: projection open (#3773/#4055); a caller, however, waits under
#: ``mcp_auth._TRANSPORT_WAIT_BOUND_S`` (10 s). A submission that has not STARTED
#: when that budget expires can deliver nothing — the seam already names the
#: state ("a submission queued and never run for its whole budget", see
#: ``record_health_setup_clamp``) — and the transport answers it with a 504 whose
#: body says "the work may still complete", which for work that never ran is a
#: false statement. So on THIS lane the backlog is the only guard that can fire
#: before the caller's own budget does.
#:
#: ⛔ The READ lane is NOT the same problem, but it is not exempt from the class
#: either, and the reason is a SECOND sequential pool — not the pre-handler cost.
#: Its bound (``CONTROL_PLANE_READ_TIMEOUT_S`` = 8 s) sits below the transport
#: budget, but it starts at SUBMISSION (``run_control_plane_call`` takes the clock
#: there, right after ``submit``), and the read leg is not the request's first
#: submission: ``_data_sdk_offloaded(org, attach_projection=True)`` submits to
#: THIS (graph) pool first — ``_graph_offload``, op ``data_sdk.attach`` — and its
#: docstring says so in as many words ("the graph lane's SDK open + cold
#: projection attach is a real WAIT this request owns"). So a read route's
#: pre-submission cost is a GRAPH-POOL wait, and the depth below is the depth that
#: wait queues behind. ⛔ TWO SEQUENTIAL WAITS is not a double count: the graph leg
#: and the read leg are different pools with different bounds, and a read request
#: pays both. Post-fix worst is therefore ``graph(8.0) + pre_submit_overhead(0.15)
#: + read(8.0)`` ≈ 16.2 s — still outside the caller's 10 s budget, and NOT what
#: this constant fixes.  ⛔ The 8.6-10.2 s figure quoted below is that graph-leg
#: span measured on the 128-deep burst (queue plus event-loop parking);
#: ``pre_submit_overhead`` is a different, smaller quantity (the pre-submission
#: path cost as measured at the auth stack — a FLOOR, because a 401 refusal never
#: enters a handler) and the two must not be spelled with one
#: word. Bounding the READ lane's own backlog is the same class of fix and is
#: deliberately NOT done here (it is a different lane, a different bound, and its
#: own measurement) — this constant does not fix the read leg's total, only its
#: first hop. And #4055's cold-setup re-arm re-awaits the read submission under a
#: FRESH 8 s bound, so the worst case there is
#: ``graph + pre_submit_overhead + drain + 16 s``. What makes the graph lane the
#: one to fix FIRST is its BOUND, not its first hop: 30 s cannot fit inside the
#: caller's 10 s budget behind ANY first hop, whereas the read lane's 8 s does fit
#: the budget ON ITS OWN — its total misses because its first hop is a graph-pool
#: submission, i.e. exactly the thing this constant bounds. ⛔ An earlier cut of
#: this sentence compared ``8 < 10 - pre_submit_overhead`` as if the handler-side
#: cost were a read route's whole pre-submission cost, which contradicts the
#: sixteen-second total computed above; the two cannot both stand, and the total
#: is the measured one. And the two call
#: sites that DO pass a 10 s override (``CONTROL_PLANE_OFFLOAD_TIMEOUT_S``) still
#: cannot win, because both bounds start at submission — AFTER the pre-submission
#: path has already spent part of the budget. So the discriminating quantity is the BOUND
#: VALUE against the budget that remains, not the clock alone (both lanes share
#: that clock) and not the 30 s figure in isolation.
#:
#: Measured (#10893, 2026-12-03, deployed build e298af6a1c, 68,183-point graph).
#: The lane's THROUGHPUT at its ceiling is what has to be divided out, and the
#: number below is a deliberate derating of what the bursts implied rather than
#: a fitted value: 30 simultaneous ``limit=100`` searches answered 30/30 in p50
#: 5.27 s (implied ~5.7/s), and the 40-way arms implied ~5.2-5.4/s. Cross-window
#: drift is real on a shared box — an at-rest ``limit=3`` read measured 0.60-0.78 s
#: in one window and 1.28-1.57 s in another — so the backlog is sized against a
#: 3/s floor, i.e. roughly HALVED against the ~5.2-5.7/s the bursts implied.
#:
#: At that floor the previous 128 admitted a queue of ~43 s plus service, i.e.
#: four times the caller's budget: the documented intent ("fail fast ... instead
#: of buffering without bound", see ``CONTROL_PLANE_BACKLOG``) could not fire
#: before the caller had already lost. Both 40-way ``limit=100`` arms breached
#: (p95 10.18 s with 2 `504` + 6 `429`, and p95 10.71 s with 8 `504`) and the
#: tail of each was pure queue — the request's GRAPH-side ``pre_handler`` span
#: (queue plus event-loop parking, NOT the pre-submission overhead the read-lane
#: paragraph above names) was 8.6-10.2 s of a 10.3 s call against retrieval
#: <= 0.92 s.
#:
#: 16 = 2 x workers, and the arithmetic is the point — but it has to be the RIGHT
#: arithmetic. At the 3/s floor a submission's own SERVICE time is the saturation
#: one, ``workers / 3`` = 2.67 s, not the 0.8 s a hot read costs at rest (two
#: regimes; the rest figure understates the wait). The queue then drains in WAVES
#: of ``workers``, not smoothly: the last admitted submission starts after
#: ``ceil(backlog / workers)`` waves and is then served one more, so
#: ``worst = (ceil(B/W) + 1) x W/drain``. ⛔ Measured against the real pool class,
#: not fitted: with ``workers=8`` and a 0.2 s service time, ``B=17`` finished in
#: 0.801 s (4 waves) while a linear ``B/drain + service`` predicts 0.625 s. The
#: linear model is only exact when ``B`` is a multiple of ``W`` — which is why the
#: earlier reading of this block said 22 was the ceiling and 19 admissible, and
#: both were wrong: they were understatements of the same error.
#: At the 3/s floor ``(ceil(B/8) + 1) x 2.67 <= 10`` holds only for ``B <= 16``,
#: so **16 is the largest depth that fits at all**, and it lands at 8.0 s: 2 s of
#: lane-level headroom, 17 would land at 10.67 s (over budget). The lower bound is
#: one submission per worker (8, pinned by the sibling test, and measured: a
#: backlog of 8 refuses none of an 8-way burst), so the derivation admits 8..16
#: and 16 is taken as the LARGEST — the budget forces it, not a preference.
#: ⛔ That 8.0 s is the LANE's share, not the caller's whole wait: the same
#: request also pays its ``pre_submit_overhead`` (the 401 auth-stack control:
#: 0.148 s measured p50 DURING the burst, 0.152 s at rest — a FLOOR on this path,
#: since a 401 refusal never enters a handler; the larger figure is the one the pin
#: charges, see ``_PER_REQUEST_OVERHEAD_S``) and its
#: post-submission retrieval (<= 0.92 s
#: measured), so ~9.1 s of the 10 s budget is
#: spent and the true request-level headroom is ~0.9 s. Stated because the 2 s is
#: the number the depth is being justified with.
#:
#: ⛔ THE RESIDUAL, stated because it is NOT covered: this bounds ONE submission,
#: which is a read request's declared occupancy (#10602 pins exactly one graph
#: submission per read). The WRITE doors submit 2-3 times per request —
#: ``POST /v1/objects`` does ``_data_sdk_offloaded`` then
#: ``_check_org_limit_off_loop`` then ``_graph_offload(op="...kind_gate")`` — so a
#: write's queue cost is ``N x (ceil(backlog/workers) + 1) x workers/drain``
#: (~24 s at N=3; the linear ``N x (backlog + workers)/drain`` happens to give the
#: same number at THIS depth only because 16 is a multiple of the worker count, and
#: understates it at any other depth — the same error this block corrects above),
#: and the transport 504 can still fire mid-request for those doors. That is not
#: fixed here (it would need a per-request budget across submissions, a different
#: design) and must not be read as fixed by this constant.
#:
#: ⛔ THE COST OF BOUNDING DEPTH AT ALL, disclosed because a depth is a CONCURRENCY
#: cap: ``workers + backlog`` submissions may be in flight, and the 25th is
#: refused regardless of how cheap it is. In the unit a user feels, a dashboard
#: Overview load is ~3 graph submissions (``/v1/team``, ``/v1/sessions``,
#: ``/v1/points``), so **the 9th concurrent Overview load begins losing reads to a
#: 503** — on work that costs 0.60-0.78 s at rest (the first of the two at-rest
#: windows this block quotes). The
#: alternative it replaces is stated
#: PER REGIME, because one sentence cannot describe both: in the saturated arm the
#: tail was already failing (2 `504` + 6 `429` of 40 in arm 1, 8 `504` in arm 2),
#: while a burst that previously drained INSIDE the budget now loses its tail.
#: ⛔ The quantity that decides a refusal is IN-FLIGHT CONCURRENCY (at most
#: ``workers + backlog`` = 24), which is what makes this a concurrency cap rather
#: than the cheap-burst edge an earlier cut described; which bursts REACH 24 in
#: flight depends on arrival DENSITY as well as service time, so "unconditional
#: on service time" would be false — and so would "REACH 24 in flight", which the
#: 50 ms arm satisfies while refusing nothing; the criterion is WOULD EXCEED 24. Both sides are measured against the real pool
#: class (``workers=8``, 40 submissions): pre-change (``B=128``) all 40 were
#: admitted in every arm below, worst admitted wait 0.5 / 3.5 / 7.5 s at 0.1 /
#: 0.7 / 1.5 s service — every one inside the 10 s budget. Post-change: strictly
#: simultaneous arrivals admit 16 and refuse 24 (no worker has taken a slot yet);
#: **1-10 ms** apart at 0.7-1.5 s service admit 24 and refuse 16. The bound is
#: NOT the saturation window (the arrival rate meets the ~11.4/s drain only at
#: ~87.5 ms): it is where a 40-arrival burst's concurrency would exceed 24, i.e.
#: a gap of about ``service/40`` — 17.5 ms at 0.7 s, 37.5 ms at 1.5 s, measured.
#: ⛔ BELOW that bound the burst ends before the first completion and the excess
#: is refused — 24 admitted / 16 refused at 1-10 ms, and 16/24 when the arrivals
#: are strictly simultaneous (no worker has taken a slot yet). PAST it a completion lands INSIDE the
#: burst and frees slots, so FEWER are refused: 20 ms -> 28-29 admitted / 11-12
#: refused, 40 ms -> 36/4, 50 ms -> 40/0 — and at 50 ms the queue is still FULL
#: (16 deep, 24 in flight) while nothing is refused, because no arrival is left
#: to be refused. ⛔ An earlier cut of this sentence said the burst "simply ENDS
#: before the first completion" past the bound; that is the mechanism of the
#: regime BELOW it and it was 180 degrees wrong (measured: at 20 ms/service 0.7 s
#: the refusals stop at 688 ms and arrivals at 709-789 ms are ADMITTED, i.e. the
#: burst outlives the ~700 ms first completion). The declared counts move by one
#: with arrival jitter; the direction does not.
#: At 0.2-0.3 s with 10 ms spacing admit 32 and refuse 8; and
#: at 0.1 s with 10 ms spacing the queue drains between arrivals and all 40 are
#: admitted. So the population this regresses is "any burst whose concurrency
#: WOULD exceed 24 submissions in flight" — which
#: includes the 1.5 s arm (the upper end of the at-rest windows this lane quotes,
#: 1.28-1.57 s) but not a burst cheap AND sparse enough to drain between
#: arrivals. That is why the post-deploy re-measure has to cover BOTH arms —
#: the cheap burst and the high-service one — and why the PR body's re-measure
#: list names both; a list naming only the cheap arm would leave the 1.5 s
#: reading above unverified in production. Sizing the WAIT rather than the DEPTH
#: is the better design and is NOT what this constant does.
#:
#: The cost is stated rather than hidden: past this depth the lane answers the
#: graph 503 (``graph_unavailable``, retryable, and it now carries a
#: ``Retry-After`` so the excess does not re-enter at once). At the arrival
#: spacings the 40-way arm was reproduced with, 16 to 24 of the 40 are admitted
#: and the rest are refused fast — 16/24 when strictly simultaneous, 24/16 at
#: 1-10 ms apart. ⛔ the real arm's spacing was NOT measured, so its split is
#: bounded by 16/24 … 40/0 rather than fixed at 24/16; the density paragraph
#: above is where the variation lives. What
#: the refused WOULD
#: have done is an INFERENCE from the two windows, not a measurement of the
#: counterfactual: in arm 2 eight of the forty ended in a transport 504, so about
#: that many of the refused would have failed anyway; in arm 1 only two did, so
#: there the refused tail would mostly have been slow successes (8-10 s). Neither
#: reading is a prediction — the arm-to-arm spread is the reason both are stated.
#: Refusing at admission is the same choice the READ lane makes, but see above:
#: its 8 s bound starts at submission too, so it is the same class of weakness
#: with a smaller constant, not an exemption. Pinned by
#: ``tests/test_10893_graph_lane_backlog_inside_wait_budget.py``.
CONTROL_PLANE_GRAPH_BACKLOG = 16

#: #10602: a SIXTH pool — the READ path's own blocking round trip.
#:
#: The measured defect (comment 6582118507 on #10602): the app answered a search
#: in 3.7–14.6 s while a DIRECT ``GRAPH.QUERY`` on the same graph, same second,
#: answered in 41–80 ms — and a single-id point read moved with it. The store was
#: never the queue; the request was WAITING FOR A WORKER SLOT on the loop's
#: SHARED default executor (``min(32, cpu+4)`` — 6 on prod's 2 vCPU), where the
#: module's ~180 other ``asyncio.to_thread`` sites run under an UNBOUNDED wait.
#: #3060 gave long/stallable WORK dedicated pools and #3498/#3773 gave the graph
#: HELPERS one, but the read path's own round trip kept riding the shared pool,
#: so it paid every other tenant's stall and every other tenant paid its.
#:
#: Why a pool of its OWN and not the ``graph`` lane: the graph lane's occupancy
#: is a PINNED contract — exactly ONE submission per read request, its SDK
#: construction (``test_read_routes_submit_one_graph_pool_submission``) — and a
#: read slot is a different resource class from a construction slot: a
#: construction is a cold ~28-round-trip open, a read is the hot query. Sharing
#: one pool would make a burst of cold opens and a burst of searches bid for the
#: same 8 workers, which is the isolation argument #3498 review P1 used to split
#: ``telemetry`` out, applied one layer down.
#:
#: Width 8 mirrors ``CONTROL_PLANE_GRAPH_WORKERS`` — the same I/O-bound class on
#: the same production box — so the read lane can never become a NARROWER
#: bottleneck than the lane that already carries every read request's SDK
#: construction. The widened default executor is deliberately NOT the fix: a
#: bigger shared pool is the same defect with a longer fuse (it still has no
#: bound and still shares its queue with ~180 sites).
CONTROL_PLANE_READ_WORKER_NAME = "tortoise-read"
CONTROL_PLANE_READ_WORKERS = 8
CONTROL_PLANE_READ_BACKLOG = 128

#: #16804: dedicated daemon pool for interactive REST writes (``create_point``,
#: ``create_object``, ``create_subject``). Mirrors ``CONTROL_PLANE_READ_*``
#: (#10602): keeps interactive writes isolated from both the loop's shared
#: default ``asyncio.to_thread`` executor (6–8 threads on 2 vCPU) and the
#: background ``_CAPTURE_EXECUTOR`` so saturated capture/commit work cannot
#: starve interactive writes into 504s. Daemon threads preserve #2850 shutdown.
CONTROL_PLANE_WRITE_WORKER_NAME = "tortoise-write"
CONTROL_PLANE_WRITE_WORKERS = 8
CONTROL_PLANE_WRITE_BACKLOG = 128
CONTROL_PLANE_WRITE_TIMEOUT_S = 8.0


def write_pool_snapshot() -> dict | None:
    """Observe the pool without starting threads or waiting on locks in /health."""
    if not _DAEMON_WORKERS_LOCK.acquire(blocking=False):
        return None
    try:
        worker = _DAEMON_WORKERS.get(CONTROL_PLANE_WRITE_WORKER_NAME)
    finally:
        _DAEMON_WORKERS_LOCK.release()
    queue_state = (worker._queue if worker is not None else
                   _WorkerQueue(CONTROL_PLANE_WRITE_BACKLOG, CONTROL_PLANE_WRITE_WORKERS))
    snapshot = queue_state.snapshot()
    if snapshot is None:
        return None
    return {"name": CONTROL_PLANE_WRITE_WORKER_NAME, **snapshot}


def write_offload_timeout_s() -> float:
    """#16804: the interactive write lane's wait bound, resolved at call time."""
    return CONTROL_PLANE_WRITE_TIMEOUT_S

#: #10602: the read lane's WAIT BOUND — the whole point of owning the lane.
#:
#: A submitted read spends its bound QUEUED OR RUNNING (``_await_future`` starts
#: the clock at submission), so a stranded slot fails the ONE request legibly
#: (503 ``graph_unavailable``, retryable) instead of queueing forever and
#: breaching the TRANSPORT budget later with "the work may still complete" —
#: which for a submission that never ran is a false statement, and which is what
#: the ticket measured as a 504 ``-32009`` after 10–15 s.
#:
#: 8.0 s, not the graph lane's derived bound. What this bound MEASURES is the
#: hot QUERY against an already-attached projection: the routes that use this
#: lane attach their projection on the CONSTRUCTION submission
#: (``_data_sdk_offloaded(..., attach_projection=True)``, whose ``graph``-lane
#: bound is ``probe_setup_timeout()`` + a margin), so the cold open — and the
#: index BUILD a restored/DR graph can trigger — never lands inside this clock
#: (cycle-2 review: an 8 s bound over a callable that contains a 20 s cold-start
#: allowance would refuse a HEALTHY store's first read). The measured store
#: answer is 41–80 ms, so 8 s is a saturation gate with ~100x headroom, not a
#: per-query timeout.
#:
#: ⚠️ NAMED RESIDUALS — the measurement above covers TWO of the four converted
#: round trips (``list_points``, ``get_point``). The other two are NOT hot
#: queries, and this bound is knowingly applied to them anyway (#10602 review
#: P2; the reviewer's ask was a per-call bound OR a residual named here):
#:
#: * ``/v1/search`` (``sdk.tortoise_fts_query``) — its COLD phase IS covered now
#:   (``hosted_api._read_offload`` re-arms once for a request-owned one-time
#:   embedder load, #4055), but its CPU legs (query encode + the three search
#:   legs) are still measured against this clock, and the 500 ms cap they intend
#:   is not enforceable because ``search_engine``'s ``shutdown(wait=True)``
#:   joins running legs — filed as #10613, not fixed here.
#: * ``/v1/topics/{t}/summary`` (``sdk.topic_summarize``) — EP classification +
#:   neighborhood traversal whose cost is CALLER-controlled (``max_seeds`` up to
#:   200, ``max_hops`` up to 3). No measurement of its legitimate p99 exists in
#:   the tracker, which is why it has no bound of its own yet rather than a
#:   guessed one: inventing a number here would refuse work that is inside its
#:   own budget — the exact defect the paragraphs above were written to stop.
#:   If it bites, give it its own ``topic_summary_read_timeout_s()`` the way the
#:   record leg got ``record_read_timeout_s()``.
#:
#: A bound miss on either is a 503 ``graph_unavailable`` for work that may be
#: merely slow (retryable, and the abandoned callable keeps its slot — CPython
#: cannot cancel a started thread), so a handful of max-parameter summaries can
#: hold all 8 slots. That is the accepted saturation policy, not a surprise;
#: what would be wrong is claiming this number measured them.
#:
#: It sits BELOW ``mcp_auth._TRANSPORT_WAIT_BOUND_S``
#: (10 s) deliberately, so the lane's legible refusal is what the caller sees
#: when the pool is the reason — not a transport timeout that mis-describes
#: queued work as in-flight. The ordering is pinned by
#: ``test_read_bound_sits_below_the_transport_wait_bound`` (the same shape as
#: ``test_fetch_deadline_sits_below_the_offload_bound``).
CONTROL_PLANE_READ_TIMEOUT_S = 8.0


def read_offload_timeout_s() -> float:
    """#10602: the read lane's wait bound, resolved at CALL time.

    A function, not a frozen default argument, for the same reason
    ``graph_offload_timeout_s`` / ``probe_setup_timeout`` are: a module-global
    read at import time cannot be monkeypatched, and the bound a lane refuses
    on must be the bound a test can shrink to prove the refusal path.
    """
    return CONTROL_PLANE_READ_TIMEOUT_S


#: #10602 review P2: the RECORD leg's bound — a DIFFERENT resource class from
#: the hot query above, so it gets its own bound rather than sharing one.
#:
#: What it must cover: ``get_point``'s armed phase submits
#: ``record_serve.serve_point``, whose callee is a Postgres round trip bounded by
#: ``record_serve.RECORD_STATEMENT_TIMEOUT_MS`` (15 s) — the ceiling the record
#: itself declares legitimate. Reusing the hot-query bound (8 s, justified by a
#: 41–80 ms measured graph answer) refused a record read that was still INSIDE
#: its own declared budget; that is the same "a bound that does not cover its
#: callee" error the cycle-2 review raised for the projection cold open.
#:
#: Why 9.0 and not ``15 s + margin``: the record's 15 s ceiling sits ABOVE
#: ``mcp_auth._TRANSPORT_WAIT_BOUND_S`` (10 s), so no read-lane bound can cover
#: it without breaching the transport budget and re-introducing the misleading
#: 504 ("the work may still complete", for a submission that never ran) this
#: lane exists to replace. So this bound takes everything the transport budget
#: physically allows — the full 10 s minus a margin, so the lane's LEGIBLE
#: refusal is still what a saturated caller sees — and the residual (a record
#: read between 9 s and its 15 s ceiling is refused) is named rather than
#: papered over. Closing it properly means moving
#: ``RECORD_STATEMENT_TIMEOUT_MS`` below the transport budget, which is a
#: ``record_serve`` decision, not this lane's.
CONTROL_PLANE_RECORD_READ_TIMEOUT_S = 9.0


def record_read_timeout_s() -> float:
    """#10602 review P2: the record leg's bound, resolved at CALL time.

    Same monkeypatch argument as :func:`read_offload_timeout_s` — the bound a
    lane refuses on must be the bound a test can shrink to prove it.
    """
    return CONTROL_PLANE_RECORD_READ_TIMEOUT_S

#: Margin added to the projection cold-start allowance for the DATA-PLANE graph
#: lane (#3773). The bound is resolved at CALL time (``graph_offload_timeout_s``)
#: from ``probe_setup_timeout()``, NOT from the frozen import-time default: an
#: operator who raises ``TORTOISE_PROBE_SETUP_TIMEOUT`` for a large/cold graph
#: must not make the graph lane fall BELOW the allowance it is meant to cover
#: (which would 503-retry a merely-cold first write — the #3143 false-degrade
#: class). The ordering is pinned by a test against the RESOLVED value.
CONTROL_PLANE_GRAPH_OFFLOAD_MARGIN_S = 10.0

#: #7678: a FIFTH pool, for the ORG-CREATE lane (``POST /v1/organizations``).
#: Creating an organization is one request that issues SEVERAL SEQUENTIAL
#: control-plane reads (the 429/409/402 gates), one inline membership read and
#: the provision write. On the shared ``auth`` pool every one of those waits
#: behind the same authentication resolutions the pool exists to serve, so the
#: request's wall clock is the SUM of the per-call queue waits — which is how a
#: ~9.5 s pass crosses the 10 s transport bound under load (#4816). A pool of
#: its OWN keeps the create-org gates off auth capacity, the same isolation
#: argument that split out ``telemetry`` (#3498 review P1), ``oauth`` (#3669)
#: and ``graph`` (#3773).
#:
#: Sized at 4, not 8: the lane is per-user rate-limited (3 creations/hour), so
#: the binding constraint is a single request's SEQUENTIAL submissions, not a
#: wide fan-in of concurrent creates. Four workers absorb a burst of concurrent
#: creates without the parked threads a larger pool would carry on the 2-vCPU
#: production machine. The bounded backlog is generous because a refused
#: submission fails the user's create closed — the lane should degrade at its
#: own 10 s bound, never at admission.
CONTROL_PLANE_ORG_WORKER_NAME = "tortoise-org"
CONTROL_PLANE_ORG_WORKERS = 4
CONTROL_PLANE_ORG_BACKLOG = 128


def graph_offload_timeout_s() -> float:
    """#3773: the graph lane's wait bound (data-plane and registry), at CALL time.

    ``_data_sdk``'s embedded anchor probe and ``_check_org_limit``'s count query
    can each open a COLD projection (connect + version probe +
    ``_ensure_indexes()`` — ~28 sequential round trips), which the probe lane
    already budgets via ``probe_setup_timeout()``. The graph lane's bound is
    that resolved allowance PLUS a margin, so a cold first write is never
    abandoned and 503'd. Still bounded and fail-fast for a genuinely wedged
    graph.
    """
    return probe_setup_timeout() + CONTROL_PLANE_GRAPH_OFFLOAD_MARGIN_S

#: Wait bound for ONE offloaded control-plane resolution. Sits ABOVE a normal
#: round-trip's several phases but below the edge/proxy budget, so a
#: black-holed PostgREST call fails the ONE request closed instead of holding
#: a slot (and the loop's await) indefinitely. Resolved at CALL time so it
#: stays monkeypatchable.
#: COMPOSITE NOTE (#3498 review): a single request can chain several offloads
#: (``_session_user_org`` alone issues three), and the bound is PER CALL, so
#: the worst case is N x bound. It is bounded and fail-fast — the FIRST leg
#: that misses the bound ends the request with the structured 503 — but if the
#: proxy budget is ever tightened, lower this rather than deriving a shared
#: per-request deadline.
CONTROL_PLANE_OFFLOAD_TIMEOUT_S = 10.0

#: #5840: the CLOSED terminal-state vocabulary of an offload. The single writer
#: (``record_control_plane_offload``) is the only producer, so the metric's
#: child set is bounded by this tuple — the #501/#3677 house shape (one writer
#: owns the label vocabulary; no caller touches a metric object directly).
CONTROL_PLANE_OFFLOAD_OUTCOMES = (
    "completed",           # the callable returned
    "bound_miss_refused",  # the bound fired and the callable will never run
    "bound_miss_running",  # the bound abandoned the AWAIT; the callable still runs
    "domain_error",        # fn failed, or the seam itself failed (catch-all)
                           # — not a saturation event. The two are NOT
                           # separately labelled: `future.exception() is exc`
                           # does attribute the common path, but it is not
                           # RELIABLY separable — on the bare-`raise` path a
                           # concurrently-completing fn TimeoutError is not
                           # distinguishable from the bound's — and a
                           # mostly-right `internal_error` child that mislabels
                           # is worse than one documented catch-all. Residual.
    "cancelled",           # the AWAITING task was cancelled
)

#: Bounded per-call ``(op, duration_s, outcome, pool)`` record for the offload
#: seam. #5840: the outcome and the pool are part of the record because a
#: SUCCESS-ONLY record made a bound miss — a genuine telemetry DROP — and a
#: saturated pool indistinguishable from "nothing happened": the #3677 loss
#: class reachable through the observability channel.
_CP_OFFLOAD_RECORDS: deque[tuple[str, float, str, str]] = deque(maxlen=512)

# ── #5840: offload saturation becomes MEASURABLE ──────────────────────────
#
# #4462 could not be decided because its precondition — "the pool's real
# saturation rate, and the 10s bound's contribution to request latency under
# load" — had no data source: ``control_plane_offload_records()`` was read
# nowhere outside tests, and it recorded only SUCCESSES, so the events in
# question (backlog refusals, missed wait bounds) left no trace at all.
#
# THE TWO QUESTIONS NEED DIFFERENT SHAPES. The COUNTER answers "is the pool
# saturated" (rate by pool+outcome). The HISTOGRAM answers "how much latency
# does the bound contribute" (duration by pool+outcome), with the bound itself
# as a bucket edge so a bound miss is a visible pile-up at the last edge.
#
# DEFINED HERE rather than with the counters above because the bucket set needs
# ``CONTROL_PLANE_OFFLOAD_TIMEOUT_S``, defined just above.
CONTROL_PLANE_OFFLOAD_COUNT = Counter(
    "tortoise_control_plane_offload_total",
    "Control-plane offloads by pool and terminal outcome (#5840)",
    ["pool", "outcome"],
)
CONTROL_PLANE_OFFLOAD_LATENCY = Histogram(
    "tortoise_control_plane_offload_seconds",
    "Control-plane offload duration by pool and outcome (#5840)",
    ["pool", "outcome"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0,
             CONTROL_PLANE_OFFLOAD_TIMEOUT_S, 30.0),
)
# ── #5328: WHICH op a refusal was charged to, not just how many -----------
#
# #5840 made saturation COUNTABLE (``CONTROL_PLANE_OFFLOAD_COUNT`` by
# pool+outcome) and every terminal state RECORDED. That answers "is the pool
# refusing work". It does not answer "which caller lost its work" — and for
# this seam those are different remediation, not different wording: the
# ``best_effort=True`` sites all share the ``telemetry`` pool with
# irreconcilable consequences per op (``billing_notify`` is an UNRECOVERABLE
# drop; ``data_source_demand_read`` degrades to a user-visible 503;
# ``oauth_clients_count`` (#2853) degrades to the fail-soft
# ``status="unavailable"`` body, so the ONE number ruling C made mandatory goes
# blind while the control plane is healthy — that route logs the refusal on its
# own unavailable path; ``update_last_used`` / ``analytics_event`` /
# ``github_repos_count`` are display-and-telemetry only). A rising refusal rate
# at pool granularity
# cannot tell an operator whether payments are being lost or a display
# counter is stale, so every site stays blind in exactly the way #5328
# describes — the op is known only to the bounded ``_CP_OFFLOAD_RECORDS``
# ring, which nothing reads in production and which evicts.
#
# A SEPARATE COUNTER, not an ``op`` label on ``CONTROL_PLANE_OFFLOAD_COUNT``.
# Adding a label to a published metric changes the series identity of every
# existing child (dashboards and recording rules are written against
# pool+outcome), and it would multiply with outcome anyway — the op dimension
# is only ever needed on the refusal. Keeping it here leaves the #5840
# contract untouched and bounds this child set to ops that ACTUALLY refuse.
#
# WHAT IT COUNTS: only ``bound_miss_refused`` — the terminal state where the
# callable did not and will not run, i.e. a genuine DROP. ``bound_miss_running``
# is deliberately NOT counted: the bound abandoned only the await, the worker
# still completes the callable, and delivery was preserved (the #5840
# distinction, which exists precisely so the two are not collapsed).
CONTROL_PLANE_OFFLOAD_REFUSED_COUNT = Counter(
    "tortoise_control_plane_offload_refusals_total",
    "Control-plane offload submissions the pool REFUSED, by op and pool "
    "(#5328) — the callable never ran, so the work is LOST",
    ["op", "pool"],
)
#: Bounded op vocabulary, owned HERE and not trusted from the caller. ``op``
#: is a code literal at every call site on this tree, so traffic cannot add a
#: child TODAY — the cap is headroom for that, not a tight fit, because
#: ``record_control_plane_offload`` accepts any ``str`` and the writer is the
#: only place that can enforce the bound (the ``TELEMETRY_DROP_MAX_SITES``
#: doctrine). Past the cap every further op folds into ONE shared child.
CONTROL_PLANE_OFFLOAD_REFUSED_MAX_OPS = 128
#: Where excess op labels fold. A real op cannot render as this: every ``op``
#: on this tree is a code literal of identifiers and dots
#: (``update_last_used``, ``check_org_limit.points``) and none contains ``<``
#: or ``>``, so the bucket cannot collide with a legitimate op — the
#: unreachable-sentinel property ``TELEMETRY_DROP_OTHER`` holds by
#: construction.
CONTROL_PLANE_OFFLOAD_REFUSED_OTHER = "<other>"
#: Ops admitted so far; membership IS the cap registry, so a warm op costs one
#: set lookup with no lock (the common case: refusals are rare and the same few
#: ops repeat). The lock is taken only while ADMITTING a new op.
_CONTROL_PLANE_REFUSED_OPS: set[str] = set()
_CONTROL_PLANE_REFUSED_OP_LOCK = threading.Lock()
#: Bounded per-call ``(duration_s, thread_name)`` record for the CONTROL-PLANE
#: CLIENT itself (#3498 item 2 — the falsifier). Recorded at the httpx choke
#: point in ``supabase_control.SupabaseControlPlane``, so a call that ran on
#: ``MainThread`` shows up as ``MainThread`` — i.e. it never left the loop.
_CP_CLIENT_RECORDS: deque[tuple[float, str]] = deque(maxlen=512)
_CP_RECORDS_LOCK = threading.Lock()


class ControlPlaneOffloadError(RuntimeError):
    """A control-plane offload did not complete inside its bound.

    Fail-closed: raised when the bounded pool's wait expires (the daemon
    worker is abandoned) or its backlog is full. The hosted seam maps this to
    the repo-standard 503 ``control_plane_unavailable`` — never a hang and
    never a silent pass-through.

    ``refused`` (#4456) is the public discriminator between the two outcomes:
    ``True`` when the pool REFUSED the submission (its backlog was full) or
    the submission was CANCELLED before any worker ran it — the callable did
    NOT and WILL NOT run; ``False`` for a plain bound miss, where a RUNNING
    worker still completes the callable (the seam abandons only the await)
    and a non-cancellable lane keeps a QUEUED submission alive.

    ``bound_expired`` (#16804) is True when the WAIT BOUND expired — including a
    queued submission cancelled by the bound — and False for an immediate
    backlog-full refusal. A consumer counting wait-bound breaches keys on this
    so a saturation refusal is not misattributed as a missed bound.

    ``in_flight`` (#10602 review P2) carries that abandoned submission — the
    ``concurrent.futures.Future`` — when the callable is STILL RUNNING. It is
    ``None`` whenever ``refused`` is ``True`` (there is no work to wait on).
    It exists so a caller that owns a COLD PHASE inside its callable can RE-AWAIT
    the work it already paid for (``reawait_control_plane_call``) instead of
    re-submitting it: a re-submission while the first attempt still runs
    executes the callable TWICE concurrently, counts it twice in any ledger the
    copied context carries (the tally is a mutable object shared by reference)
    and holds a second slot of the lane exactly when that lane is at its bound.
    """

    def __init__(self, message: str, *, refused: bool = False,
                 in_flight=None, bound_expired: bool = False) -> None:
        super().__init__(message)
        self.refused = refused
        self.bound_expired = bound_expired
        #: The abandoned submission, when it is still RUNNING (never for a
        #: refused/cancelled one). ``concurrent.futures.Future`` or ``None``.
        self.in_flight = in_flight


class ContextConfinementError(RuntimeError):
    """The submitting context could not be reproduced in the worker.

    Raised by :func:`confine_context` when the caller's ``Context`` cannot be
    re-materialised for an invocation. Deliberately a NAMED error and not a
    fallback: the only "recovery" available at that point would be to run the
    callable under the WORKER'S AMBIENT context, which on a process-lifetime
    pool thread still carries whatever the previous request set (the exact
    cross-request leak ``copy_context`` exists to prevent — `_graph_offload`'s
    "Context isolation" note). A wrong-tenant graph read is a far worse answer
    than a refusal, so this fails CLOSED.

    It is NOT a :class:`ControlPlaneOffloadError`: that one is the pool telling
    the caller the wait bound or the backlog refused the submission. This one
    says the offload could not carry the request's context, so the callable
    NEVER RAN either — the hosted seam maps it onto the same retryable 503
    (see ``hosted_api._cp_offload``), because both are "no work was done".

    Reachability: this is a DEFENSIVE arm, not an observed mode. ``Context.copy()``
    does not realistically fail; the seam test drives this by monkeypatching
    ``_fresh_context``. It exists so that no FUTURE implementation of
    ``_fresh_context`` can degrade into the one answer that is worse than a
    refusal: running the callable under the worker's ambient context. Do not
    read a log line from here as an incident class.

    The seam maps :class:`_ContextNotReproduced` — the PRIVATE subclass
    ``confine_context`` raises BEFORE running its callable — and it maps it by
    OWNERSHIP (``error.origin is`` the submitted wrapper), not by type. Both
    halves matter: a ``ContextConfinementError`` raised from inside the callable
    is a DOMAIN error and must propagate unchanged, or a caller would be told
    "no work was done" about work that had already started. The type alone is
    not enough to establish that — a NESTED ``confine_context`` that fails while
    an OUTER confined callable is already executing raises the same subclass,
    after the outer callable has done work.
    """


class _ContextNotReproduced(ContextConfinementError):
    """``confine_context`` could not build the invocation's context — it did not run.

    Private on purpose (see the base class). Only the pre-run arm inside
    ``confine_context`` raises it, and it stamps ``origin`` with the wrapper that
    raised it, so the hosted seam can tell "MY submission never ran" (safe to
    retry) from a same-typed failure nested inside a callable that DID run. The
    claim it carries is per INVOCATION of the wrapper that raised it, never
    "nothing in this submission happened".
    """


def _fresh_context(snapshot: contextvars.Context) -> contextvars.Context:
    """Reproduce ``snapshot``'s values in a NEW, never-entered ``Context``.

    A ``Context`` object is SINGLE-ENTRY, not re-entrant: ``Context.run`` raises
    ``RuntimeError: cannot enter context: <...> is already entered`` while any
    other ``run`` on the SAME object is still on a stack — this thread's or
    another's (PEP 567; https://docs.python.org/3/library/contextvars.html:
    *"A Context cannot be entered while already entered, including from another
    thread"*). A stored ``Context`` is therefore unusable for anything that may
    execute MORE THAN ONCE, and a bounded offload can produce exactly that
    overlap: ``_await_future``'s bound cancels the AWAIT and never the thread
    (CPython #87185), so a first callable can still be inside its ``ctx.run``
    when a retry arrives — measured on #10612's branch as
    ``RuntimeError: cannot enter context ... already entered``.

    ``Context.copy()`` (3.7+) returns a DISTINCT, never-entered context sharing
    the same values (the HAMT is shared, so this is O(1) — cheaper than walking
    ``items()``), which is exactly the per-invocation handle this needs. The
    copy is shallow in the same way ``copy_context`` is: the VALUES are shared,
    only the mapping is new.
    """
    return snapshot.copy()


def confine_context(fn: Callable[..., object]) -> Callable[..., object]:
    """Wrap ``fn`` so every invocation runs in a fresh copy of the WRAP-TIME context.

    The context is captured when THIS function is called, not when the wrapper
    is invoked — each invocation then works on its own copy of that captured
    set. A wrapper may therefore be re-used freely for re-entry safety, but it
    is bound to the tenant/actor it was captured under: a wrapper captured while
    serving request A and invoked later from request B answers under A's
    org/graph/actor. ``hosted_api`` wraps per submission for exactly that
    reason; re-wrap whenever the submitting context may have changed.

    This is the re-entry-proof replacement for the hand-rolled offload idiom
    ``functools.partial(contextvars.copy_context().run, fn)``, which is correct
    exactly ONCE per submission and silently a trap the moment anything may run
    the wrapped callable twice: the ``Context`` captured at wrap time is already
    entered by the first run, so the second raises ``RuntimeError: cannot enter
    context: ... is already entered`` — inside a worker, i.e. NOT a
    ``ControlPlaneOffloadError``, so it escapes the offload seam's fail-closed
    mapping and lands on a route's blanket ``except Exception`` as an unlabelled
    **500** the client cannot act on. That is a LATENT trap on this seam
    (``hosted_api`` wraps once per submission today, so it cannot fire), and a
    MEASURED one on #10612's branch, whose #4055 cold-setup re-arm re-submits a
    single wrapped callable — the blast radius there was ``/v1/search`` and
    ``/v1/topics/{t}/summary``.

    Two properties are preserved from the idiom it replaces, so this is a
    drop-in:

    * **isolation** — the snapshot is taken in the WRAPPING call (the
      submitting thread), so a var the callable sets is confined to that
      invocation and cannot survive into the NEXT request a process-lifetime
      pool thread serves;
    * **freshness** — each invocation gets its own ``Context``, so retries,
      re-submissions and overlapping workers cannot collide.

    The snapshot is taken HERE (at wrap time), not inside the wrapper: a copy
    taken in the worker would capture the worker's ambient context instead of
    the request's — the leak this exists to prevent.

    Cost: one ``Context.copy()`` (O(1), shared HAMT) per invocation, against a
    call whose budget is measured in tens of milliseconds.

    Three other in-repo sites still carry the plain idiom —
    ``tortoise/selfhost.py`` (``_submit_probe``),
    ``tortoise/indexer/github_indexer.py`` (``_submit_index_off_loop``) and
    ``tortoise/extractor_v2.py`` (``_call_once``) — and are deliberately NOT
    migrated here: each builds its ``Context`` per call and runs it once, so
    none can re-enter, and none is on the hosted request path this change is
    about. A caller that may run its wrapped callable MORE than once (a retry,
    a re-submission, an overlap) belongs here instead — because a re-submitted
    wrapper carries the WRAP-TIME values, one captured in request A and
    re-submitted from request B answers under A's tenant. Re-wrap per
    submission; do not cache the wrapper across requests.
    """
    snapshot = contextvars.copy_context()
    name = getattr(fn, "__name__", None) or repr(fn)
    # #7500: `projection._resolve_caller_stem` falls back to the executing
    # thread's `_tortoise_test_stem` ATTRIBUTE (the spawn-time inherited one),
    # not a ContextVar — `confine_context` copies contextvars only. A pooled
    # worker reused across tests therefore carries a STALE stamp, and an SDK
    # constructed in it resolves the wrong store graph (tortoise#7500).
    # Capture the CURRENT main-thread test stem at wrap time and stamp it on
    # the executing thread for this invocation only, restoring the previous
    # stamp on exit so the currency check's stale-stamp protection still
    # holds between invocations. The capture is None outside a test session,
    # which makes this branch a no-op in production.
    main_test_stem = getattr(
        threading.main_thread(), "_tortoise_test_stem", None)

    def _confined(*args, **kwargs):
        try:
            ctx = _fresh_context(snapshot)
        except Exception as exc:
            err = _ContextNotReproduced(
                f"could not reproduce the submitting context for {name!r}: "
                f"{type(exc).__name__}: {exc}")
            # OWNERSHIP, not type: the seam may only treat this as "my
            # submission never ran" when the wrapper that raised it IS the one
            # it submitted. A nested wrapper's identical failure happens with
            # an outer callable already part-way through its work.
            err.origin = _confined
            raise err from exc
        if main_test_stem is None:
            return ctx.run(fn, *args, **kwargs)
        current = threading.current_thread()
        had_prev = hasattr(current, "_tortoise_test_stem")
        prev_stem = getattr(current, "_tortoise_test_stem", None)
        try:
            current._tortoise_test_stem = main_test_stem
        except AttributeError:
            return ctx.run(fn, *args, **kwargs)
        try:
            return ctx.run(fn, *args, **kwargs)
        finally:
            if had_prev:
                current._tortoise_test_stem = prev_stem
            else:
                with contextlib.suppress(AttributeError):
                    del current._tortoise_test_stem

    return _confined


def control_plane_worker(pool: str = "auth") -> _SingleSlotWorker:
    """Lazy process-wide multi-worker pool for the control-plane seam.

    ``pool="auth"`` (default) is the AUTH-CRITICAL pool; ``pool="telemetry"``
    is a SEPARATE pool for best-effort work, so telemetry can never park the
    auth slots (#3498 review P1); ``pool="abuse"`` (#10618) is the per-request
    ``#308`` hook lane — kept OUT of ``telemetry`` because that pool carries the
    unrecoverable ``billing_notify``, and kept out of the shared default
    executor (unbounded wait) entirely; ``pool="oauth"`` (#3669) is a separate
    for the attacker-reachable OAuth client-resolution lane, so a CIMD fetch
    flood cannot park the auth slots either; ``pool="graph"`` (#3773) is the
    graph-lane pool — FalkorDB work, data-plane AND registry reads (#3718) —
    kept off auth capacity for the same isolation reason; ``pool="read"``
    (#10602) is the READ path's own lane, so a search/window read can never
    queue behind the shared default executor's other tenants (and they can
    never queue behind it); ``pool="org"`` (#7678) keeps the
    org-create lane's SEQUENTIAL gate reads off auth capacity so a create-org
    request is not the sum of its queue waits behind authentication work;
    ``pool="billing"`` (#5324) is the Stripe billing notify's own pool, so the
    one UNRECOVERABLE payload (its idempotency marker is already committed) can
    never be refused by generic telemetry work. The graph pool's callables SET
    ContextVars (the #2600 actor bind), so it must be reached ONLY through the
    hosted ``_graph_offload`` wrapper, which runs them under a copy of the
    caller's context — a bare ``run_control_plane_call(..., pool="graph")``
    would write into the process-lifetime pool thread's own context and leak
    that value into the NEXT request the worker serves.

    An UNKNOWN selector raises rather than falling back to auth: the pool
    choice is the only thing keeping best-effort or attacker-reachable work
    off the auth-critical capacity, so a typo must fail closed, not silently
    revert the split.
    """
    if pool == "org":
        return daemon_worker(CONTROL_PLANE_ORG_WORKER_NAME,
                             workers=CONTROL_PLANE_ORG_WORKERS,
                             max_backlog=CONTROL_PLANE_ORG_BACKLOG)
    if pool == "graph":
        return daemon_worker(CONTROL_PLANE_GRAPH_WORKER_NAME,
                             workers=CONTROL_PLANE_GRAPH_WORKERS,
                             max_backlog=CONTROL_PLANE_GRAPH_BACKLOG)
    if pool == "export-read":
        return daemon_worker("tortoise-export-read", workers=2, max_backlog=2)
    if pool == "artifact-read":
        return daemon_worker("tortoise-artifact-read", workers=2, max_backlog=2)
    if pool == "read":
        return daemon_worker(CONTROL_PLANE_READ_WORKER_NAME,
                             workers=CONTROL_PLANE_READ_WORKERS,
                             max_backlog=CONTROL_PLANE_READ_BACKLOG)
    if pool == "write":
        return daemon_worker(CONTROL_PLANE_WRITE_WORKER_NAME,
                             workers=CONTROL_PLANE_WRITE_WORKERS,
                             max_backlog=CONTROL_PLANE_WRITE_BACKLOG,
                             reserve_after=CONTROL_PLANE_WRITE_TIMEOUT_S)
    # The synchronous MCP wrapper awaits the turn checks. Sharing a pool
    # would let a burst of wrappers occupy every thread needed to finish.
    if pool == "mcp-capture":
        return daemon_worker("tortoise-mcp-capture", workers=4, max_backlog=16)
    if pool == "capture-check":
        return daemon_worker("tortoise-capture-check", workers=4, max_backlog=16)
    if pool == "write-cleanup":
        return daemon_worker("tortoise-cleanup", workers=2)
    if pool == "oauth":
        return daemon_worker(CONTROL_PLANE_OAUTH_WORKER_NAME,
                             workers=CONTROL_PLANE_OAUTH_WORKERS,
                             max_backlog=CONTROL_PLANE_OAUTH_BACKLOG)
    if pool == "billing":
        return daemon_worker(CONTROL_PLANE_BILLING_WORKER_NAME,
                             workers=CONTROL_PLANE_BILLING_WORKERS,
                             max_backlog=CONTROL_PLANE_BILLING_BACKLOG)
    if pool == "telemetry":
        return daemon_worker(CONTROL_PLANE_TELEMETRY_WORKER_NAME,
                             workers=CONTROL_PLANE_TELEMETRY_WORKERS,
                             max_backlog=CONTROL_PLANE_TELEMETRY_BACKLOG)
    if pool == "abuse":
        return daemon_worker(CONTROL_PLANE_ABUSE_WORKER_NAME,
                             workers=CONTROL_PLANE_ABUSE_WORKERS,
                             max_backlog=CONTROL_PLANE_ABUSE_BACKLOG)
    if pool == "metering":
        return daemon_worker(CONTROL_PLANE_METERING_WORKER_NAME,
                             workers=CONTROL_PLANE_METERING_WORKERS,
                             max_backlog=CONTROL_PLANE_METERING_BACKLOG)
    if pool == "feedback":
        return daemon_worker(CONTROL_PLANE_FEEDBACK_WORKER_NAME,
                             workers=CONTROL_PLANE_FEEDBACK_WORKERS,
                             max_backlog=CONTROL_PLANE_FEEDBACK_BACKLOG)
    if pool == "auth":
        return daemon_worker(CONTROL_PLANE_WORKER_NAME,
                             workers=CONTROL_PLANE_WORKERS,
                             max_backlog=CONTROL_PLANE_BACKLOG)
    raise ValueError(f"unknown control-plane pool {pool!r}")


def _admit_control_plane_refusal_op(op: str) -> str:
    """Admit ``op`` as a refusal-counter child, folding past the cap (#5328).

    The bounded-admission form for the refusal dimension. It is hard-bound to
    ``_CONTROL_PLANE_REFUSED_OP_LOCK`` and is therefore a FOURTH lock-bound
    twin beside ``_admit_telemetry_drop_site`` (#4095), ``_admit_egress_label``
    (#5315) and ``_admit_bounded_label`` (#4490/#5420), NOT a generic helper:
    each admits under its OWN module lock, so one shared body would make one
    dimension's admission block on another's. It carries the folded-label
    short-circuit: an op already folded must never take the lock again, or
    every later refusal at that op pays a module-global lock for the process
    lifetime.

    Admission is first-come and PERMANENT. Eviction would either drop
    already-counted refusals (removing the child) or grow the child set
    without bound (keeping it) — the same choice the telemetry-drop twin
    records, and not this counter's to make.

    The FILTER is deliberately NOT copied — the writer reuses the shared
    ``_utf8_safe`` sanitizer, per #5420's lesson (a duplicated
    security-relevant filter drifts on a one-sided edit).
    """
    if op in _CONTROL_PLANE_REFUSED_OPS:
        return op
    if len(_CONTROL_PLANE_REFUSED_OPS) >= CONTROL_PLANE_OFFLOAD_REFUSED_MAX_OPS:
        return CONTROL_PLANE_OFFLOAD_REFUSED_OTHER
    with _CONTROL_PLANE_REFUSED_OP_LOCK:
        if op in _CONTROL_PLANE_REFUSED_OPS:
            return op
        if (len(_CONTROL_PLANE_REFUSED_OPS)
                >= CONTROL_PLANE_OFFLOAD_REFUSED_MAX_OPS):
            _CONTROL_PLANE_REFUSED_OPS.add(CONTROL_PLANE_OFFLOAD_REFUSED_OTHER)
            return CONTROL_PLANE_OFFLOAD_REFUSED_OTHER
        _CONTROL_PLANE_REFUSED_OPS.add(op)
        return op


def record_control_plane_offload(
    op: str, duration_s: float, *, outcome: str, pool: str
) -> None:
    """Record ONE offload's TERMINAL state — the single writer (#5840).

    Called on EVERY terminal path, not only success. ``bound_miss_refused``
    and ``bound_miss_running`` ARE the saturation events, and recording only
    ``completed`` is precisely what made them unobservable.

    ``outcome`` is clamped to ``CONTROL_PLANE_OFFLOAD_OUTCOMES`` so a future
    caller cannot grow the metric's child set without bound (the doctrine at
    the metric definitions above).

    #5328: a REFUSAL additionally moves ``CONTROL_PLANE_OFFLOAD_REFUSED_COUNT``
    by ``(op, pool)``, so the op that lost its work is attributable and not
    only the pool that lost it. The RECORD above keeps the true ``op`` even
    when the metric's label folds at the cap — the ring is the forensic
    artifact, the counter is the measurement.
    """
    if outcome not in CONTROL_PLANE_OFFLOAD_OUTCOMES:
        # NOT silent. A caller-side typo (`"complete"` for `"completed"`) would
        # otherwise land in an unremarkable `unknown` child, and a BROKEN
        # measurement would read as a clean one — precisely the failure this
        # metric exists to expose. A warning (not a raise) is required because
        # this runs inside a `finally`: raising here would replace the caller's
        # real exception with a bookkeeping error.
        logger.warning(
            "control-plane offload: unknown outcome %r clamped to 'unknown' "
            "(op=%r pool=%r) — the metric will UNDER-COUNT this terminal state",
            outcome, op, pool,
        )
        outcome = "unknown"
    with _CP_RECORDS_LOCK:
        _CP_OFFLOAD_RECORDS.append((op, duration_s, outcome, pool))
    CONTROL_PLANE_OFFLOAD_COUNT.labels(pool=pool, outcome=outcome).inc()
    CONTROL_PLANE_OFFLOAD_LATENCY.labels(pool=pool, outcome=outcome).observe(
        duration_s
    )
    if outcome == "bound_miss_refused":
        # #5328: the seam-wide refusal, charged to the OP that lost its work.
        # Only the drop counts (see the metric's definition); the record above
        # keeps the true ``op`` even when this label folds at the cap.
        op_label = _admit_control_plane_refusal_op(
            _utf8_safe(op if isinstance(op, str) else str(op)))
        CONTROL_PLANE_OFFLOAD_REFUSED_COUNT.labels(
            op=op_label, pool=pool).inc()


def control_plane_offload_records() -> list[tuple[str, float, str, str]]:
    """Snapshot of the bounded offload records (oldest first).

    Each entry is ``(op, duration_s, outcome, pool)``;
    ``CONTROL_PLANE_OFFLOAD_OUTCOMES`` names every terminal state, so a
    caller can tell a completed call from a saturated one.
    """
    with _CP_RECORDS_LOCK:
        return list(_CP_OFFLOAD_RECORDS)


def control_plane_offload_refusal_counts() -> dict[str, dict[str, int]]:
    """In-process snapshot of ``CONTROL_PLANE_OFFLOAD_REFUSED_COUNT`` (#5328).

    Nested ``{op: {pool: count}}`` — the two labels answer two different
    questions (WHICH caller lost work, on WHICH pool) and a composite string
    key would make them indistinguishable in a client-supplied op.

    ``/metrics`` carries the Prometheus text form of the same counter; this is
    the readable form, published on ``metrics()`` (the surface the hosted app
    and the MCP ``tortoise_health`` tool serve) so a refusal is observable in
    production instead of only in tests — the hosted app exposes no
    ``/metrics`` route, so a collector alone is the #3677 "signal with no
    channel" this closes (#4095's ``telemetry_drops`` is the precedent).

    An op whose label folded at ``CONTROL_PLANE_OFFLOAD_REFUSED_MAX_OPS``
    appears under ``CONTROL_PLANE_OFFLOAD_REFUSED_OTHER``; the op-level TOTAL is
    exact regardless, because the fold aggregates rather than drops.
    """
    counts: dict[str, dict[str, int]] = {}
    for family in CONTROL_PLANE_OFFLOAD_REFUSED_COUNT.collect():
        for sample in family.samples:
            if not sample.name.endswith("_total"):
                continue
            op = sample.labels.get("op")
            pool = sample.labels.get("pool")
            if op is None or pool is None:
                continue
            counts.setdefault(op, {})[pool] = int(sample.value)
    return counts


def record_control_plane_client_call(duration_s: float, thread_name: str) -> None:
    """Record ONE control-plane HTTP call as ``(duration, thread name)``.

    Called at the ``SupabaseControlPlane`` transport choke point (#3498 item
    2). ``thread_name`` is what makes the record a FALSIFIER: a call recorded
    as ``MainThread`` ran on the event loop, i.e. was never offloaded.
    """
    with _CP_RECORDS_LOCK:
        _CP_CLIENT_RECORDS.append((duration_s, thread_name))


def control_plane_client_records() -> list[tuple[float, str]]:
    """Snapshot of the bounded control-plane client records (oldest first)."""
    with _CP_RECORDS_LOCK:
        return list(_CP_CLIENT_RECORDS)


def reset_control_plane_records() -> None:
    """Clear both record buffers (test/ops seam)."""
    with _CP_RECORDS_LOCK:
        _CP_OFFLOAD_RECORDS.clear()
        _CP_CLIENT_RECORDS.clear()


def _log_abandoned_outcome(op: str):
    """Done-callback factory: attribute an ABANDONED callable's later failure.

    A bound miss on the ``cancel_on_timeout=False`` lane abandons ONLY the
    await — the worker still runs the callable — so a failure that lands after
    the bound has nowhere to be reported. ``_await_future`` consumes it (so it
    is not just an unattributed asyncio warning); this names the op (#4456).
    Never raises: it runs on the completing thread's done-callback path.
    """
    def _cb(future) -> None:
        with contextlib.suppress(Exception):
            if future.cancelled():
                return
            exc = future.exception()
            if exc is not None:
                # #17072: class name only — an exception message can carry a
                # query fragment or tenant datum.
                logger.error(
                    "control-plane call %r abandoned at the wait bound then "
                    "FAILED: %s", op, type(exc).__name__)
    return _cb


# ── #10618/#10720: the per-request abuse hook's ONE bounded lane ───────────
# EVERY authenticated request on BOTH serving surfaces — REST
# (``hosted_api._abuse_post_auth``, ``first_api_call``, ``record_points``,
# ``evaluate_keys``) and `/mcp` (``mcp_auth.OrgResolutionMiddleware.dispatch``'s
# R4 geo check) — awaits one of these hooks BEFORE its handler runs. They all
# ride this seam or they ride the loop's SHARED default executor
# (``asyncio.to_thread``, ``min(32, cpu+4)`` = **6** on prod's 2 vCPU) with an
# UNBOUNDED wait and ~180 other ``to_thread`` tenants, so a few stalled tenants
# park every worker and the request that cannot get one never reaches its
# handler at all — the #10602 shape ("a 40–80 ms store behind a 3.7–14.6 s
# answer").
#
# WHY IT LIVES HERE, IN ``monitoring``, AND NOT IN EITHER CALLER (#10720):
# ``mcp_auth`` may not import ``hosted_api`` (cycle, and its *presence* in
# ``sys.modules`` is the self-host deployment discriminator) and ``hosted_api``
# imports ``mcp_auth``, so neither can own the seam the other calls. This module
# imports neither, so it is the only home that gives the two surfaces ONE
# implementation instead of two copies that drift — the same reason
# ``mcp_auth.await_under_wait_bound`` is shared by both bound seams.
#
# The pool is ``abuse``, NOT ``telemetry``: ``telemetry`` also carries the
# UNRECOVERABLE ``billing_notify`` (its ``WebhookEvent`` marker is already
# committed, so a refused submission is a notification lost for good), and
# ``check_new_country`` does a PostgREST round trip on a cold geo cache, so a
# cold geo stall could otherwise consume the capacity a billing notify needs.
# On its own pool a hook can only ever starve itself.
#
# Delivery is PRESERVED, not traded: ``cancel_on_timeout=False`` (#4456) makes
# the bound abandon only the AWAIT, so a submission still QUEUED when the bound
# expires STILL RUNS and the record lands later instead of vanishing. The only
# real drop left is a genuinely REFUSED submission (the pool's backlog is
# full), escalated to a rate-limited ERROR line so a suppression is
# ATTRIBUTABLE rather than silent.

#: Bound on the per-request abuse hook's AWAIT (#10618). Short on purpose:
#: this is bookkeeping a request must not pay seconds for, and the bound is
#: delivery-preserving, so a short one costs LATENCY of the record, never the
#: record itself.
ABUSE_HOOK_OFFLOAD_TIMEOUT_S = 1.0

#: Rate limit for the ``ABUSE_OFFLOAD_REFUSED`` ERROR floor. ONE saturation
#: refuses a hook per request for EVERY tenant, and the repo has already ruled
#: against per-drop alert amplification (``operator_alert._log_shed``), so the
#: line is shed-logged: one per window is enough to see it.
ABUSE_REFUSED_LOG_INTERVAL_S = 60.0
#: The floor is shed PER ``op`` — per SURFACE, not per process (#10720). A
#: single process-global clock let whichever surface refused FIRST open the
#: window and swallow the other surface's refusal for the next 60 s, which is
#: exactly the attribution the ``op`` label exists to provide: with one clock, a
#: saturated pool refuses ``/mcp`` and REST in the same instant and only ONE of
#: them is ever named. Keyed by ``op``, each surface gets its own line per
#: window, and the rule that matters (one line per window, never one per
#: request — #4456/#10618) is unchanged.
#:
#: An absent (or non-positive-age) entry = never logged. ``time.monotonic()``'s
#: reference point is undefined, so a fresh-boot clock must not suppress.
#: Bounded by the closed set of ``op`` labels the hooks emit (a handful);
#: entries older than the window are pruned on write.
_LAST_ABUSE_REFUSED_LOG: dict[str, float] = {}
_ABUSE_REFUSED_LOG_LOCK = threading.Lock()


def log_abuse_hook_refused(op: str) -> None:
    """The rate-limited ERROR floor for a REFUSED abuse hook, shed per ``op``.

    Without it a refused submission is indistinguishable from routine
    best-effort telemetry noise — a WARNING at most, and
    ``record_control_plane_offload`` counts it on the ``bound_miss_refused``
    outcome, neither of which says an abuse record was LOST for a request the
    caller got a 200 for. Never raises (a reporting path must not become the
    failure it reports).

    ⛔ The window is PER ``op`` (#10720): REST and ``/mcp`` share the ``abuse``
    pool, so a shared clock would let the first surface to refuse silence the
    other's line — and a saturated pool refuses both at once. See
    ``_LAST_ABUSE_REFUSED_LOG``.
    """
    with contextlib.suppress(Exception):
        now = time.monotonic()
        with _ABUSE_REFUSED_LOG_LOCK:
            last = _LAST_ABUSE_REFUSED_LOG.get(op)
            if last is not None and now - last < ABUSE_REFUSED_LOG_INTERVAL_S:
                return
            _LAST_ABUSE_REFUSED_LOG[op] = now
            # Bounded memory: drop the entries whose window has already elapsed
            # (they would log again anyway, so keeping them buys nothing).
            for stale in [k for k, ts in _LAST_ABUSE_REFUSED_LOG.items()
                          if now - ts >= ABUSE_REFUSED_LOG_INTERVAL_S]:
                _LAST_ABUSE_REFUSED_LOG.pop(stale, None)
        logger.error(
            "ABUSE_OFFLOAD_REFUSED: %s was REFUSED by the control-plane "
            "offload seam — the abuse/activation record for this request was "
            "DROPPED (the abuse pool's backlog is full), so velocity "
            "accounting is missing a request it served. One line per %.0fs "
            "window per op.",
            op, ABUSE_REFUSED_LOG_INTERVAL_S)


async def run_abuse_hook_off_loop(fn, *, op: str) -> None:
    """Run ONE per-request abuse hook on the BOUNDED ``abuse`` lane.

    Never the loop's shared default executor (#10618, #10720). Three
    properties are deliberate:

    * ``cancel_on_timeout=False`` (#4456) makes the short bound
      DELIVERY-preserving: the bound abandons only the AWAIT, so a submission
      still QUEUED when it expires STILL RUNS. A saturated pool delays the
      record; it does not drop it.
    * A REFUSAL (backlog full — the callable never ran) is the ONE real drop,
      and it is reported through :func:`log_abuse_hook_refused` (rate-limited)
      instead of being swallowed.
    * A BOUND MISS is NOT logged per call. ``_cp_offload(best_effort=True)``
      emits an unthrottled WARNING on every miss, and this hook runs on EVERY
      authenticated request — under saturation that would be one WARNING per
      request, exactly the per-drop amplification the refusal line sheds, and
      it would bury the one line worth reading. ``run_control_plane_call``
      still records the miss on the ``bound_miss_running`` outcome and
      attributes the abandoned work's eventual result (#4456), so nothing is
      invisible — it is simply metered instead of shouted.

    ⛔ CONTEXT: a pool thread is process-lifetime, so each invocation runs
    under a FRESH COPY of the submitting context (``confine_context``, wrapped
    per submission because the wrapper binds the context it was created with —
    #10612/#10642). That reproduces the ``asyncio.to_thread`` copy these hooks
    relied on (a request's ContextVars — the **#2600/C5 org/graph** ones the
    caller sets on the loop, e.g. ``_current_org_id``/``_current_graph_id`` —
    are still visible inside the hook) and guarantees a ContextVar set there
    cannot leak into the NEXT request the worker serves.

    ⛔ WHAT IS **NOT** IN THAT COPY: the #9192 RECORD tenant scope. For the
    `/mcp` caller (``mcp_auth.OrgResolutionMiddleware.dispatch``) that scope's
    ``tenant_scope``/``recording_scope`` are entered BELOW the hook (around
    ``call_next``; no line count here — it has already rotted once), so no
    record-layer scope is active inside a hook submitted from there. Stated
    here, at the seam both surfaces share, because it is load-bearing: a RECORD
    write added inside one of these hooks would be written UNATTRIBUTED.
    (Review round 4 surfaced that this docstring still carried the old, wrong
    example after both callers had been corrected.)

    A raise from the callable ITSELF still propagates to the caller's own guard
    — same as the direct ``to_thread``/``await`` it replaces.
    ``CancelledError`` is a ``BaseException`` and is untouched.
    """
    try:
        await run_control_plane_call(
            confine_context(fn), op=op, pool="abuse",
            timeout=ABUSE_HOOK_OFFLOAD_TIMEOUT_S, cancel_on_timeout=False)
    except ControlPlaneOffloadError as exc:
        if exc.refused:
            log_abuse_hook_refused(op)
        # A bound miss is not a drop: the queued submission still runs and the
        # seam meters its outcome (``bound_miss_running`` + the abandoned-result
        # callback). Deliberately no per-call line (#10618 review P2).


async def run_control_plane_call(fn, *, op: str,
                                 timeout: float | None = None,
                                 pool: str = "auth",
                                 cancel_on_timeout: bool = True,
                                 queue_timeout: float | None = None):
    """Offload ONE blocking control-plane helper to a bounded pool.

    The unit of offload is the RESOLUTION, not an individual HTTP call:
    ``resolve_api_key`` is up to 8 dependent round-trips and
    ``_orgs_row_fail_soft`` up to 6, and both are sequential and dependent
    (the ladder's next rung depends on the previous rung's error). Offloading
    per round-trip would pay N thread hops and interleave unrelated requests
    into the ladder; offloading the helper pays ONE hop and keeps the ladder's
    ordering intact inside one thread.

    ⛔ #8694 ADDS to that ladder rather than beside it: a DELEGATED key's
    resolution also walks its ``created_by_key_id`` ancestry
    (``supabase_control.key_lineage_live``), which is ONE point read per hop
    (one hop today, bounded by ``auth.KEY_LINEAGE_MAX_DEPTH``). It runs INSIDE
    the offloaded helper for the reason above — a per-hop ``to_thread`` would
    pay a hop per ancestor and let unrelated requests interleave into a walk
    whose whole point is that every level is asked in one ordered resolution.

    ``pool`` selects the worker: ``"auth"`` (default) for auth-critical
    resolutions, ``"telemetry"`` for best-effort work that must never consume
    auth capacity, ``"oauth"`` (#3669) for the attacker-reachable OAuth
    client-resolution lane, ``"graph"`` (#3773) for FalkorDB work — data-plane
    AND registry reads (#3718); ``_get_registry()`` uses the existing
    connection, so a registry read belongs here, not on ``"auth"`` — a separate
    pool for the same isolation reason — ``"org"``
    (#7678) for the org-create lane's sequential gate reads and provision write,
    ``"billing"`` (#5324) for the Stripe billing notify, whose delivery is
    UNRECOVERABLE (its idempotency marker is committed before it runs) and so
    must never share capacity with generic best-effort telemetry — or
    ``"abuse"`` (#10618) for the per-request ``#308`` abuse hooks, its own
    lane because sharing any best-effort lane would let an attacker-suppressible
    hook starve a cannot-be-re-fired notify.

    Fail-closed: a missed bound or a saturated backlog raises
    :class:`ControlPlaneOffloadError`. A builtin ``TimeoutError`` raised by
    ``fn`` ITSELF is a DOMAIN error and propagates unchanged — the three cases
    are disambiguated by inspecting the future, not conflated (#3498 review).

    ``cancel_on_timeout`` (#4456) selects the bound-miss semantics. ``True``
    (default) is fail-closed: the bound cancels the submission, so a QUEUED
    callable is dropped. ``False`` is DELIVERY-preserving: the bound abandons
    only the await (``asyncio.shield``) and a QUEUED callable still runs —
    used by the Stripe billing notify, whose event is already claimed and can
    never be re-fired. The raised error's public ``refused`` attribute still
    tells the two apart.

    A ``queue_timeout`` cancels only work that is still pending in the queue.
    Started work keeps the original submission deadline.
    """
    bound = CONTROL_PLANE_OFFLOAD_TIMEOUT_S if timeout is None else timeout
    from tortoise.hosted_coordination import submit

    future = submit(control_plane_worker(pool), fn)
    started = time.monotonic()
    queue_expired = False

    def _expire_queued_call():
        nonlocal queue_expired
        queue_expired = future.cancel()

    queue_timer = (None if queue_timeout is None else
                   asyncio.get_running_loop().call_later(queue_timeout, _expire_queued_call))
    # #5840: exactly ONE record per terminal state, on EVERY path. ``outcome``
    # is assigned before each exit and read by the ``finally``, so a future
    # early return or raise cannot silently reopen the success-only hole this
    # closes. The initial value is the catch-all for an unexpected failure.
    outcome = "domain_error"
    try:
        try:
            result = await _await_future(
                future, timeout=bound, cancel_on_timeout=cancel_on_timeout)
        except (TimeoutError, asyncio.CancelledError) as exc:
            # A cancelled request still propagates cancellation, even
            # when its queue deadline also fired.
            if (isinstance(exc, asyncio.CancelledError)
                    and (not queue_expired or asyncio.current_task().cancelling())):
                raise
            # Distinguish the three sources of TimeoutError that meet here:
            #   1. `fn` raised it              -> a domain error, propagate
            #   2. the pool refused the submit -> `_WorkerBacklogFull`, fail closed
            #   3. `wait_for`'s bound expired  -> fail closed
            future_exc = (future.exception()
                          if future.done() and not future.cancelled() else None)
            if future_exc is not None and not isinstance(future_exc, _WorkerBacklogFull):
                # ⛔ ``raise future_exc``, NOT a bare ``raise`` (#11961). A bare
                # ``raise`` here re-raises the TimeoutError THIS ARM CAUGHT — the
                # bound's expiry — so a domain failure that merely LANDED as the
                # bound fired is reported as "our wait expired". The class is
                # identical, so nothing upstream can tell them apart, and
                # ``_cp_offload`` (which maps only ``ControlPlaneOffloadError``)
                # lets it escape as a bare unlabelled 500, skipping the route's
                # own arms (measured: ``/v1/search``'s ``_ProjectionOpenError``
                # became an unhandled ``TimeoutError``). The future is the only
                # witness that the work RAN, so it must supply what propagates.
                #
                # ⛔ ...and neither a plain ``raise`` nor ``from None``
                # (#11962 review, measured through this seam): a plain ``raise``
                # inside an ``except`` arm RE-INSTALLS the bound as
                # ``__context__`` with ``__suppress_context__`` False, so every
                # traceback still reads ``TimeoutError`` → "During handling of
                # the above exception…" → the domain error — the artifact this
                # PR exists to delete, for a failure that had nothing to do with
                # the wait. ``from None`` instead wipes ``__cause__`` and so
                # discards the domain error's OWN provenance (a ``ValueError``
                # raised ``from KeyError``) — evidence we do not own.
                # ``from future_exc.__cause__`` dominates both: identical to
                # ``from None`` when there is no cause, and the honest "direct
                # cause" chain when there is.
                raise future_exc from future_exc.__cause__
            if isinstance(future_exc, _WorkerBacklogFull):
                reason = "pool backlog full"
            elif queue_expired:
                reason = f"exceeded its {queue_timeout}s queue bound"
            else:
                reason = f"exceeded its {bound}s bound"
            if not future.done():
                # The callable is still QUEUED or RUNNING: the bound abandoned the
                # AWAIT, not the work. Attribute whatever it eventually does at the
                # op level instead of leaving it to a bare asyncio warning (#4456).
                future.add_done_callback(_log_abandoned_outcome(op))
            # ``refused`` is the DELIVERY discriminator (#4456): True when the
            # callable did not and will not run (backlog-full refusal, or a queued
            # submission cancelled by the bound); False when a bound miss left it
            # running (or, on a non-cancellable lane, still queued).
            refused = (isinstance(future_exc, _WorkerBacklogFull)
                       or future.cancelled())
            outcome = "bound_miss_refused" if refused else "bound_miss_running"
            raise ControlPlaneOffloadError(
                f"control-plane call {op!r} {reason}",
                refused=refused,
                bound_expired=not isinstance(future_exc, _WorkerBacklogFull),
                # Only a still-RUNNING submission is re-awaitable; a refused or
                # cancelled one has no work behind it (#10602 review P2).
                in_flight=(None if refused or future.done() else future),
            ) from exc
        outcome = "completed"
        return result
    except asyncio.CancelledError:
        # The AWAITING task was cancelled — neither success nor a pool failure.
        outcome = "cancelled"
        # #17072: a running submission outlives the cancelled await; retrieve
        # and attribute its eventual exception so it is not leaked.
        if not future.done():
            future.add_done_callback(_log_abandoned_outcome(op))
        raise
    finally:
        if queue_timer is not None:
            queue_timer.cancel()
        record_control_plane_offload(
            op, time.monotonic() - started, outcome=outcome, pool=pool
        )


async def reawait_control_plane_call(future, *, op: str, timeout: float,
                                     pool: str = "auth"):
    """Re-await an ALREADY-SUBMITTED callable under a fresh bound (#10602).

    The counterpart of :func:`run_control_plane_call` for the one case a bound
    miss is not the end of the work: the callable is still RUNNING and the
    caller has drained whatever COLD PHASE it was waiting on (the #4055 embedder
    load). Re-awaiting ``exc.in_flight`` keeps that work instead of throwing it
    away and doing it again:

    * a RE-SUBMISSION would run the callable a second time **concurrently** —
      double the CPU on a lane that is at its bound (the abandoned attempt keeps
      its slot until it finishes, CPython cannot cancel a started thread), and
    * it would also count the work twice in any ledger the copied context
      carries, because a tally is a mutable OBJECT shared by reference.

    ``mcp_auth.await_under_wait_bound`` is the same shape one seam over: it
    shields the TASK and re-awaits THAT task after draining, never a new one.

    Raises :class:`ControlPlaneOffloadError` on a second bound miss (``refused``
    is ``False`` — the work is still running, so it is abandoned, not dropped)
    and lets a ``CancelledError`` from the awaiting task propagate, exactly as
    ``run_control_plane_call`` does. A ``domain`` exception from the callable
    propagates unchanged — INCLUDING a builtin ``TimeoutError`` it raised
    ITSELF (#10602 review P2, see the discrimination below). Every terminal
    state is recorded once, by the same single writer (#5840), so a re-armed
    read stays visible as two attempts at the op rather than one invisible one.
    """
    started = time.monotonic()
    outcome = "domain_error"
    try:
        try:
            result = await _await_future(future, timeout=timeout)
        except TimeoutError as exc:
            # Distinguish the two sources of TimeoutError that meet here, as the
            # sibling above does (#10602 review P2):
            #   1. `fn` raised it       -> a DOMAIN error, propagate
            #   2. our bound expired    -> fail closed (``bound_miss_running``)
            # The CLASS cannot tell them apart. ``_await_future`` awaits
            # ``asyncio.wrap_future(future)``, so the callable's own exception
            # is re-raised unchanged, while the bound's expiry is the only
            # ``TimeoutError`` this coroutine MINTS — and it mints it from a
            # CancelledError inside ``wait_for``'s timeout scope (CPython
            # ``asyncio/timeouts.py::Timeout.__aexit__``: the conversion happens
            # only in the EXPIRING state with a ``CancelledError`` in hand). So
            # the FUTURE is the only witness: a done, non-cancelled future
            # carrying an exception means the work RAN and failed on its own.
            #
            # Filing that as a bound miss would answer 503
            # ``graph_unavailable`` for a callable that ran HERE, and increment
            # ``bound_miss_running`` — the saturation child — for a pool that was
            # never saturated (a ``socket.timeout`` escaping the graph driver is
            # the plausible route: it IS builtin ``TimeoutError`` since 3.10).
            future_exc = (future.exception()
                          if future.done() and not future.cancelled() else None)
            if future_exc is not None and not isinstance(
                    future_exc, _WorkerBacklogFull):
                # ⛔ ``raise future_exc from future_exc.__cause__`` — the same
                # defect and the same remedy as the sibling seam's (#11961,
                # #11962 review). The arm above proves the FUTURE is the witness
                # that the work RAN and failed on its own; a bare ``raise``
                # propagates the bound's TimeoutError instead, which is a claim
                # about OUR wait, not about the work — and a plain ``raise`` of
                # the future's error still re-installs that bound as its
                # ``__context__``. ``from None`` over-corrects: it wipes a
                # ``__cause__`` the domain exception owns. Re-raising from the
                # exception's OWN cause keeps the chain and drops the bound.
                raise future_exc from future_exc.__cause__
            if not future.done():
                future.add_done_callback(_log_abandoned_outcome(op))
            outcome = "bound_miss_running"
            raise ControlPlaneOffloadError(
                f"control-plane call {op!r} exceeded its {timeout}s "
                f"re-armed bound",
                refused=False,
                bound_expired=True,
                in_flight=(None if future.done() else future),
            ) from exc
        except asyncio.CancelledError:
            outcome = "cancelled"
            if not future.done():
                future.add_done_callback(_log_abandoned_outcome(op))
            raise
        outcome = "completed"
        return result
    finally:
        record_control_plane_offload(
            op, time.monotonic() - started, outcome=outcome, pool=pool
        )


def _probe_once(sdk, timeout=None,
                setup_timeout=None) -> tuple[bool, str | None, bool, bool]:
    """Execute ONE bounded probe on the shared probe worker.

    Returns ``(ok, error, transient, observed)`` — ``transient`` is True only
    when the failure was a connection-level error that a single retry could
    clear, never a timeout (a hung DB stays hung). ``observed`` (#3683) is
    whether the probe produced a VERDICT about the DB: True whenever a callable
    RAISED (the projection cold-start or the query failed and said why) or the
    reachability query actually ran; False only when the probe exhausted a
    budget (or was refused/abandoned) WITHOUT getting an answer. That is the
    case ``metrics()`` reports as the documented ``unknown`` instead of
    claiming an observed failure. It is a PHASE fact, never a restatement of
    the error text: a callable that raised keeps ``observed=True`` even though
    the query never ran — including when the raised ``TimeoutError`` carried no
    message and the error is spelled with the synthesized setup wording.

    #3143: the two phases are bounded separately. ``setup_timeout`` bounds the
    projection cold-start (``sdk._get_proj()`` — connect + ``_ensure_indexes()``,
    see PROBE_SETUP_TIMEOUT); ``timeout`` bounds the ``RETURN 1`` query itself,
    which is the only phase that is a reachability signal. Both resolve
    ``PROBE_TIMEOUT`` at CALL time (not as frozen default args) so the
    module-global stays monkeypatchable.

    When ``setup_timeout`` is NOT given (the platform-liveness shape) the two
    phases SHARE the single ``timeout`` budget, so the caller's total wait is
    still ≤ ``timeout`` exactly as before #3143 (the `/health` fast-degrade
    contract, #1384). Only callers that pass an explicit ``setup_timeout`` opt
    into a separate cold-start allowance, and their total can then reach
    ``setup_timeout + timeout``.

    #3143 P1 (concurrency): ``future.result(timeout=…)`` starts its clock at
    SUBMISSION, so with the single #3062 slot a query that queues behind
    another probe's cold-start would spend its reachability budget queued and
    time out — a reachable graph reported degraded. The explicit-allowance
    shape therefore charges the WAIT FOR THE SLOT to the cold-start allowance's
    LEFTOVER and applies ``timeout`` only once the worker has picked the query
    up (the ``query_started`` event), keeping the call's total at
    ``setup_timeout + timeout``. The platform-liveness shape keeps its single
    hard total (#1384) — there the queue wait is deliberately INSIDE the
    budget, because that gate exists to fast-degrade.

    #2850: BOTH phases run on the process-lifetime daemon ``_probe_worker()``
    — never a per-call executor — so a probe that overruns cannot leak a
    thread; it holds the single slot only until its own blocked socket call
    returns. The ``sdk._get_proj`` / ``proj.g.query`` lookups live INSIDE the
    submitted callables, so a malformed SDK raises inside the future and is
    classified here: this function keeps its never-raise contract. A TIMEOUT
    is never retried by ``probe_db``.
    """
    if timeout is None:
        timeout = PROBE_TIMEOUT
    combined = setup_timeout is None
    if combined:
        setup_timeout = timeout
    start = time.monotonic()

    def _setup():
        # The lookup is INSIDE the worker: a missing/broken `_get_proj` must
        # surface as a classified probe failure, never as a raised
        # AttributeError on the caller thread (probe_db never raises).
        return sdk._get_proj()

    setup = _probe_worker().submit(_setup)
    try:
        proj = setup.result(timeout=setup_timeout)
    except concurrent.futures.TimeoutError as e:
        # ``setup.done()`` is True for TWO different causes and so cannot be
        # read as "the worker refused the submission" (#3143 review P2):
        #   (a) the worker refused/aborted the submission (saturated #2850
        #       backlog) — the Future already carries its own message; or
        #   (b) the CALLABLE raised a TimeoutError — on py3.12
        #       ``concurrent.futures.TimeoutError`` IS ``builtins.TimeoutError``,
        #       so a bare ``TimeoutError()``/``socket.timeout`` from inside
        #       ``_get_proj`` is re-raised here and ``str(e)`` is often EMPTY.
        #       Fall back to the synthesized setup message rather than
        #       returning ``error=""``.
        msg = str(e)[:200] or f"{_PROBE_SETUP_TIMEOUT_MSG}{setup_timeout}s"
        if isinstance(e, _WorkerBacklogFull):
            # (a) the worker REFUSED the submission (saturated #2850 backlog):
            # ``_setup`` never ran, so the DB was never contacted — not an
            # observation (mirrors the query-phase refusal branch below).
            return False, msg, False, False
        if setup.done():
            # (b) the CALLABLE raised. A bare ``TimeoutError()`` gets the
            # synthesized setup spelling, but the cold-start still FAILED and
            # said so — an observation whatever the message says.
            return False, msg, _is_transient_connect_error(e), True
        # Not done: the cold-start genuinely overran its allowance (the worker
        # is abandoned, never cancelled — #2850). Budget exhausted with NO
        # answer ⟹ not an observation.
        return False, f"{_PROBE_SETUP_TIMEOUT_MSG}{setup_timeout}s", False, False
    except Exception as e:  # noqa: BLE001, RUF100
        return False, str(e)[:200], _is_transient_connect_error(e), True

    if combined:
        # Platform-liveness shape (#1384): the query may spend only what the
        # cold-start left of the SINGLE budget, so the caller's total wait
        # stays ≤ timeout. A busy worker's queue wait is inside that total BY
        # DESIGN — this is a fast-degrade gate, not a reachability report, so
        # congestion must not extend its budget.
        query_budget = timeout - (time.monotonic() - start)
        if query_budget <= 0:
            # The cold-start consumed the shared budget, so the reachability
            # query never ran. Report the SETUP spelling (the phase at fault):
            # ONE spelling per phase, and ``probe_db``'s retry uses this prefix
            # to keep the first attempt's real error when its own remainder was
            # eaten by the cold-start (#3143 review P2).
            return False, f"{_PROBE_SETUP_TIMEOUT_MSG}{setup_timeout}s", False, False
        slot_wait_budget = None
    else:
        # Explicit-allowance shape (#3143, the MCP health tool): ``timeout``
        # bounds the reachability query's OWN execution. The wait for the
        # single #3062 worker to PICK THE QUERY UP is not a reachability
        # signal — it is charged to the LEFTOVER of the cold-start allowance
        # instead. Without this, a query queued behind another probe's slow
        # (or already-abandoned) cold-start spent the 1.5s reachability budget
        # queued, timed out, and reported a REACHABLE graph ``degraded``/0 —
        # the #3143 symptom surviving under concurrency (review P1).
        query_budget = timeout
        slot_wait_budget = max(0.0, setup_timeout - (time.monotonic() - start))

    query_started = threading.Event()

    def _run_query():
        # The signal fires as the WORKER picks the submission up, so the
        # caller can bound EXECUTION rather than the queue wait (a
        # ``Future.result`` clock starts at SUBMISSION — the whole P1 bug).
        query_started.set()
        # Same for `proj.g.query` — the lookup is the worker's.
        return proj.g.query("RETURN 1")

    query = _probe_worker().submit(_run_query)
    # The ``query.done()`` guard skips the wait when ``submit()`` refused the
    # submission outright (saturated #2850 backlog) — fail fast.
    # TRUTHINESS is deliberate: ``slot_wait_budget`` is ``None`` in the
    # COMBINED shape (no slot wait) and a float in the EXPLICIT one, where it
    # clamps to exactly ``0.0``. A zero leftover is NOT a fault: the caller has
    # not yielded the GIL, so ``wait(0.0)`` can never let a submission made
    # microseconds earlier look started, and firing on ``is not None`` there
    # would fail a REACHABLE graph on a FREE slot (the reverted #3143
    # false-FAIL — a zero-leftover query runs as soon as the caller blocks in
    # ``Future.result``, which DOES release the GIL).
    if (slot_wait_budget and not query.done()
            and not query_started.wait(slot_wait_budget)):
        # The worker never BEGAN the query inside the leftover allowance, so the
        # query never ran. It is reported with the SETUP spelling — one spelling
        # per phase — and ``observed=False`` (#3683), which is what sends the
        # report to the documented ``unknown`` ("could not tell") instead of
        # falsely claiming an OBSERVED failure ("degraded" means a real
        # component failing). Same setup spelling as a cold-start overrun. The
        # abandoned submission holds no extra thread (#2850).
        return False, f"{_PROBE_SETUP_TIMEOUT_MSG}{setup_timeout}s", False, False
    try:
        query.result(timeout=query_budget)
        return True, None, False, True
    except concurrent.futures.TimeoutError as e:
        if query.done() and not query_started.is_set():
            # The worker refused/aborted the submission (saturated backlog) —
            # its own message, never a synthesized phase timeout. The query
            # was never picked up ⟹ not an observation.
            return False, str(e)[:200], _is_transient_connect_error(e), False
        if not query_started.is_set():
            # The submission was QUEUED and never RAN (the worker was busy for
            # the whole reachability budget), so the phase at fault is the
            # wait for the slot, not a query that overran — report the SETUP
            # spelling, the same "one spelling per phase" rule the guard above
            # follows. Only a query that actually STARTED may claim
            # ``probe timeout after …``. Reuses the EXISTING ``query_started``
            # event; no new machinery. Never started ⟹ not an observation.
            return False, f"{_PROBE_SETUP_TIMEOUT_MSG}{setup_timeout}s", False, False
        # NOT retried — a slow/hung DB would just hang again. The query RAN and
        # overran, so the DB was contacted: an observation.
        return False, f"probe timeout after {timeout}s", False, True
    except Exception as e:  # noqa: BLE001, RUF100
        return False, str(e)[:200], _is_transient_connect_error(e), True


def _acquire_on_probe_worker(acquire, budget):
    """Run ``acquire`` on the shared probe worker under its OWN deadline (#3446).

    The SDK-acquisition phase used to run on the coordinator's own thread with
    nothing bounding it, so the layered-timeout derivation mixed one enforced
    term (``probe_db``'s single caller deadline) with one unenforced one — and
    an outer bound can only be PROVEN above a sum of ENFORCED terms. Submitting
    the phase here gives it exactly the treatment ``_probe_once`` gives its own
    two phases: a bounded ``Future.result`` wait on the process-lifetime daemon
    worker, so an acquisition that never returns cannot add a thread per probe
    (#2850).

    Returns ``(value, None, True)`` on success and ``(None, message, observed)``
    on failure. ``observed`` follows #3683's rule: True when the acquisition
    callable RAISED (it produced an answer about the SDK), False when no answer
    was produced (the wait for the slot expired, the submission was refused as
    a saturated-backlog failure, or the worker overran its budget).

    ⚠️ WAIT, NOT WORK. The wait is bounded; the CALLABLE is not. A worker that
    outlives this deadline is ABANDONED, never cancelled (CPython #87185), so
    it keeps running until its own socket operation returns and holds the
    single shared ``_probe_worker`` slot while it does. Only the WAIT is
    bounded — see guarantee (c) at ``PROBE_MAX_SUPERSEDES``.

    ⚠️ QUEUED IS NOT SLOW. This clock starts at SUBMISSION, so an acquisition
    that QUEUED behind another probe's cold start must not be reported as one
    that ran and overran. The ``started`` event below gives the same
    discrimination ``_probe_once`` applies to its query phase (the review P1 on
    that phase, PR #3217); without it the error text would name a callable
    that never executed.

    ⚠️ WHAT IS *NOT* INHERITED FROM ``_probe_once``: a callable that RAISES
    propagates to the caller, which converts ``Exception`` to the failure dict —
    a ``BaseException`` (``KeyboardInterrupt`` / ``SystemExit``) is NOT
    converted and leaves ``probe_db``. And unlike ``_probe_once``'s phases the
    acquisition is NOT classified by ``_is_transient_connect_error`` and is NOT
    retried by the #1565 path: it is a one-shot phase.
    """
    started = threading.Event()

    def _run_acquisition():
        # Fires as the WORKER picks the submission up, so the caller can tell a
        # queue wait from an overrun (the query phase's ``query_started``).
        started.set()
        return acquire()

    future = _probe_worker().submit(_run_acquisition)
    try:
        return future.result(timeout=budget), None, True
    except concurrent.futures.TimeoutError:
        # ⛔ No ``as exc``: the caught exception is NOT evidence here — the
        # budget's expiry and the callable's own TimeoutError are the same class,
        # and only the FUTURE can say which one happened (#11962 review).
        if future.done() and not future.cancelled():
            # ``done()`` is True for two different causes and so cannot be read
            # as "the deadline expired": (a) the worker refused the submission
            # (saturated backlog, ``_WorkerBacklogFull``); (b) the callable
            # itself raised a TimeoutError, which on py3.12 IS this exception
            # class. Its own message, never a synthesized phase timeout — the
            # same discrimination ``_probe_once`` applies to its setup phase.
            # The two differ on ``observed`` (#3683): (b) produced an ANSWER,
            # (a) did not. ``_probe_once`` resolves the same REFUSAL with the
            # same ``isinstance`` test — but its own arms still read the CAUGHT
            # exception, so inside THIS window (bound expired, error landed) they
            # report the bound: filed as #12010, not fixed here, because that
            # function is untouched by this PR. The future is the witness at
            # every seam this PR CHANGES; it is not yet the witness at every seam
            # in the module.
            #
            # ⛔ Read the FUTURE's outcome, never the caught exception (#11962
            # review). The budget can expire FIRST and the worker can land
            # inside the window before this read; the caught exception is then
            # the BOUND's — an empty-message TimeoutError — so the message
            # becomes the synthesized phase timeout the paragraph above forbids,
            # and a REFUSED submission reads as ``observed=True``: an answer it
            # never produced, from a pool that never ran the callable.
            acquire_exc = future.exception()
            if acquire_exc is None:
                # It SUCCEEDED inside that window, so an answer exists: hand it
                # back rather than report an overrun that did not happen.
                return future.result(), None, True
            return (None,
                    (str(acquire_exc)[:200]
                     or f"{_PROBE_ACQUISITION_TIMEOUT_MSG}{budget}s"),
                    not isinstance(acquire_exc, _WorkerBacklogFull))
        if not started.is_set():
            # The submission was QUEUED and never RAN: the shared worker was
            # busy for the whole budget. The phase at fault is the WAIT for the
            # slot, NOT an acquisition that overran, so it must not claim the
            # acquisition spelling — the same rule (and the same reason) as the
            # query phase's queued branch. Never started ⟹ no answer.
            return None, f"{_PROBE_ACQUISITION_QUEUED_MSG}{budget}s", False
        # A genuine overrun of the enforced phase deadline. The worker is
        # ABANDONED, never cancelled (#2850 / CPython #87185) — the wait is
        # bounded, the worker is not; that is guarantee (c). An exhausted
        # budget with no answer is unobserved.
        return None, f"{_PROBE_ACQUISITION_TIMEOUT_MSG}{budget}s", False


def probe_db(sdk=None, setup_timeout=None, *, acquire=None) -> dict:
    """Deep-check graph-DB connectivity through an SDK's projection.

    Runs a trivial ``RETURN 1`` on the SAME connection graph-touching
    endpoints use (the SDK's projection — registry/shared or default graph
    depending on caller), hard-bounded by a 1.5s worker-thread timeout PER
    ATTEMPT: the redis client's own socket_connect_timeout is 2s
    (``projection._DB_CONNECT_TIMEOUT_DEFAULT``; 5s pre-#2850), still slower
    than a health poll, so a dead URI would otherwise hang the handler. The
    TOTAL bound of THIS FUNCTION is ONE caller deadline for the ``sdk=``
    shapes, PLUS the acquisition's own deadline for the ``acquire=`` shape —
    not the per-attempt figure, and not ``PROBE_DB_TOTAL_TIMEOUT``:

    * ``acquire=`` given (#3446): ``PROBE_SDK_ACQUISITION_BUDGET`` for the
      acquisition phase, then the caller deadline below. Those two are the
      function's total, which is why an outer bound can be derived above it.
    * no ``setup_timeout`` (the platform liveness shape, #1384): a single
      ``PROBE_TIMEOUT`` covering BOTH probe phases. The #1565 retry adds no
      second bound — it rides what is LEFT of that deadline
      (``total_budget - elapsed - PROBE_RETRY_DELAY``), so this shape's real
      total is ~``PROBE_TIMEOUT``. ``PROBE_DB_TOTAL_TIMEOUT`` (2 x
      ``PROBE_TIMEOUT`` + the retry delay) survives only as the loose
      outer-alignment figure a coordinator is sized above.
    * explicit ``setup_timeout`` (the MCP ``tortoise_health`` tool, which
      passes ``sdk=``): one deadline of ``setup_timeout + PROBE_TIMEOUT``
      (21.5s at the shipped defaults UNCLAMPED) — the cold-start allowance plus
      one reachability budget; the retry rides the remainder of THAT. ⛔ 21.5s is
      the ceiling, not this caller's spend: #10749 clamps ``setup_timeout`` to
      ``mcp_server._health_setup_allowance(remaining)``, i.e. 3.5 + 1.5 = **5.0s**
      at a full 10.0s transport bound.
      ⛔ ``PROBE_HARD_TIMEOUT`` does NOT sit above this shape, nor above the
      ``acquire=`` + ``setup_timeout`` form ``selfhost._probe_db`` uses
      (``PROBE_SDK_ACQUISITION_BUDGET + setup_timeout + PROBE_TIMEOUT`` =
      23.5s). A coordinator over either must derive its own bound.

    The retry clock starts AFTER the acquisition (#3446 review): the
    acquisition has its OWN deadline, so charging its elapsed time to the
    probe's ``total_budget`` would let a slow-but-in-budget acquisition eat the
    retry window and report a reachable graph degraded.

    ``latency_ms`` EXCLUDES the acquisition phase. That is a deliberate
    continuity contract, not an oversight: before #3446 BOTH coordinators
    acquired the SDK themselves and then called ``probe_db(sdk)``, so the
    reported latency never contained the acquisition. Now that ``acquire=``
    runs it inside this function, the phase's own elapsed time is SUBTRACTED so
    an ``acquire=`` caller and an equivalent ``sdk=`` caller report the same
    probe latency. Without the subtraction a successful COLD acquisition — up
    to ``PROBE_SDK_ACQUISITION_BUDGET`` on the embedded lane, where the
    deadline binds on essentially every cold acquisition — would silently
    inflate ``latency_ms`` by ~2 s for every reader of ``metrics()`` / the
    ``/health`` payload, changing the field's meaning one step away from the
    caller that can still see the acquisition. The acquisition-failure returns
    below already report the pre-#3446 ``0.0`` for the same reason; this keeps
    the SUCCESS path continuous too. Pinned by
    ``test_latency_ms_excludes_the_acquisition_phase``.

    #3446 — ``acquire``: the SDK handle may be handed in either way. ``sdk``
    is the historical shape, where the CALLER acquired it and therefore owns
    that cost (the MCP leg in ``metrics()`` does this). ``acquire`` is a
    zero-arg callable that ``probe_db`` runs ITSELF, as a bounded THIRD phase
    under ``PROBE_SDK_ACQUISITION_BUDGET`` on the shared probe worker. Use it
    whenever a coordinator's outer bound is derived from this function's total:
    it is what makes that outer bound exceed a sum of deadlines the code
    actually ENFORCES, instead of a sum that silently includes an unbounded
    phase.

    ⛔ EXACTLY ONE of ``sdk`` / ``acquire`` is REQUIRED. Passing BOTH, passing
    NEITHER, passing an ``acquire`` that is not callable, or passing one that
    returns no handle, all raise ``ValueError`` — those are malformed CALLS,
    never probe failures. (Note the deliberate behaviour change: a bare
    ``probe_db(None)`` used to run the probe against a null handle and return a
    degraded dict; it now raises. No production caller passes a possibly-None
    handle.)

    ⚠️ WHAT ENFORCING THIS PHASE COSTS (declared, not hidden): the phase runs
    on the SAME single-slot ``_probe_worker()`` that ``_probe_once`` submits
    its own phases to. Before #3446 a hung acquisition held only the
    coordinator's own daemon thread, so it could not starve a concurrent
    probe; now its overrun holds the shared slot and concurrent probes queue
    behind it. That is the same contention class tracked at #3683 ("false
    degrades a reachable graph when the shared probe slot is occupied ≥ the
    setup allowance") and #4608 (probe-SDK reset racing an in-flight probe),
    and it is the accepted price of having a deadline at all — the alternative
    is the unbounded phase this closes. Two consequences to state plainly: an
    acquisition that was SUBMITTED but never picked up is reported with its own
    "did not start within" spelling, so a busy slot is not misattributed to the
    SDK lookup (the PR #3217 rule for the query phase); and it is a SECOND
    occupant of a one-slot worker, so capacity has not been widened, only
    bounded.

    ⚠️ THE DERIVATION IS A SUM OVER A KNOWN PHASE SET: the acquisition, the
    projection setup, and the reachability query — the set declared in
    ``_PROBE_ENFORCED_PHASES`` and recorded per call in
    ``_PROBE_LAST_PHASES``. A FOURTH bounded phase that bounds its wait on the
    shared probe worker ON THE NON-RETRYING PATH a test exercises raises the
    submission count that test asserts, so it cannot be added silently. A
    phase bounded anywhere ELSE — or bounded on the shared worker but
    reachable only on another branch (the retry, or a ``setup_timeout``-gated
    path) — would still raise the real inner total without moving
    ``PROBE_HARD_TIMEOUT``, and no constant-vs-constant test can see that:
    extend the outer bound's derivation deliberately when adding one.

    That says nothing about the acquisition's INTERIOR (an unbounded
    cross-process probe plus real queries on the embedded lane — see
    ``PROBE_SDK_ACQUISITION_BUDGET``), so an outer bound sized against this
    function is an inequality between enforced WAITS; the residual is
    stranding, not an unenforced phase.

    #3143: callers may pass a ``setup_timeout`` — the projection-cold-start
    allowance that bears the ``sdk._get_proj()`` cost (connect + a
    size-dependent ``_ensure_indexes()``) ON TOP of the ``PROBE_TIMEOUT``
    reachability budget. The platform liveness gate passes nothing and keeps
    the single shared budget; the callers that opt in are the MCP
    ``tortoise_health`` tool and the selfhost liveness coordinator's refresher
    (``selfhost._probe_db``, #2988 — off the request path, which is what makes
    spending the allowance there free).

    #1565: a single TRANSIENT connection-level failure (embedded redislite
    # server mid-startup / momentarily unreachable under parallel load —
    # refused, DNS/gaierror, redis ConnectionError) is retried ONCE with a
    # short delay before declaring degraded. A persistent outage (stopped
    # FalkorDB, NXDOMAIN) fails the retry identically and still reports
    # degraded within the same sub-second window; a hung black-hole DB is a
    # worker TIMEOUT and is NEVER retried.

    Returns ``{"ok": bool, "observed": bool, "latency_ms": float,
    "error": str|None}`` — NEVER raises on a probe failure (``ValueError`` is
    reserved for a malformed CALL, never for the DB), so /health can report
    ``status: degraded`` instead of crashing the process. ``observed``
    (#3683) is False when the probe never got a verdict — it exhausted its
    budget (or was refused/abandoned) without reaching the reachability query —
    so a caller can tell "never got to ask" from "asked and it failed"
    WITHOUT parsing the error prose. It is reported by ``_probe_once`` as a
    phase fact, never re-derived from the error string; the SDK-ACQUISITION
    phase (#3446) reports it too — an acquisition whose callable RAISED is
    observed (the same rule ``_probe_once`` applies, including a raised
    ``TimeoutError``, which the helper discriminates from a saturated-backlog
    refusal), while an answer-LESS one (budget exhaustion, queue wait, refused
    submission) is not.

    #3143: ``setup_timeout`` is the projection-cold-start allowance (see
    ``_probe_once``). When it is not given, the cold-start and the query SHARE
    the single ``PROBE_TIMEOUT`` budget, so the platform liveness gate keeps
    its tight fast-degrade bound (#1384). The callers that opt in — the MCP
    ``tortoise_health`` tool, and the selfhost liveness coordinator's refresher
    (``selfhost._probe_db``, #2988) — pay a separate allowance for a large
    graph's cold-start instead of being reported unreachable for it. In that
    explicit shape the reachability budget is NOT spent waiting for the single #3062
    worker slot — a query queued behind another probe's cold-start is charged
    to the leftover of the allowance instead, so congestion cannot fake the
    degraded/0 report this change exists to remove (review P1).

    ONE spelling per phase in ``error``: a cold-start that overran its
    allowance, OR consumed the whole shared budget so the reachability query
    never ran, reports ``probe setup timeout after Ns``; only a query that
    actually RAN and overran reports ``probe timeout after Ns``; an acquisition
    that RAN and overran reports ``probe sdk acquisition timeout after Ns``
    (#3446); and an acquisition that was submitted but never STARTED reports
    ``probe sdk acquisition did not start within Ns`` — the same
    never-ran/overran discrimination (#3217). The setup spelling is also the
    prefix ``probe_db`` uses to keep the first attempt's real error when the
    retry's own remainder was eaten by the cold-start.
    """
    global _PROBE_LAST_PHASES
    start = time.monotonic()
    phases_entered: list[str] = []
    # The acquisition phase's OWN elapsed time, subtracted from ``latency_ms``
    # at the return below so the field keeps meaning "probe latency" for the
    # ``acquire=`` shape exactly as it did for the pre-#3446 ``sdk=`` shape.
    acquisition_elapsed = 0.0
    if acquire is not None:
        if sdk is not None:
            raise ValueError(
                "probe_db takes either an already-acquired sdk or an acquire "
                "callable, never both — the phase's owner must be unambiguous")
        if not callable(acquire):
            # A malformed CALL, not a probe failure: without this, a bare value
            # is reported as a DB error ("'int' object is not callable").
            raise ValueError(
                "probe_db's acquire must be a zero-arg callable, got "
                f"{type(acquire).__name__}")
        phases_entered.append("sdk_acquisition")
        acquisition_start = time.monotonic()
        try:
            # May raise: an acquisition callable that itself fails is classified
            # here so this function keeps its never-raise contract for the DB.
            sdk, acquire_error, acquire_observed = _acquire_on_probe_worker(
                acquire, PROBE_SDK_ACQUISITION_BUDGET)
        except Exception as exc:  # noqa: BLE001, RUF100
            _PROBE_LAST_PHASES = tuple(phases_entered)
            # ``latency_ms`` stays 0.0 here — the value BOTH coordinators
            # returned for an acquisition failure before #3446 moved the phase
            # in here. The probe never reached the DB, so there is no probe
            # latency to report; the acquisition's own elapsed time is not it.
            # ``observed=True`` (#3683): a callable that RAISED produced an
            # answer about the SDK — the same rule ``_probe_once`` applies to a
            # raising phase callable ("True whenever a callable RAISED"). Only
            # an answer-LESS outcome (budget exhaustion, queue wait, refused
            # submission) is unobserved.
            return {"ok": False, "observed": True, "latency_ms": 0.0,
                    "error": str(exc)[:200]}
        if acquire_error is not None:
            _PROBE_LAST_PHASES = tuple(phases_entered)
            # ``observed`` is the helper's own #3683 bit: a callable that RAISED
            # is an answer (True), a budget overrun / queue wait / refused
            # submission is not (False). Never `str`-classified — the helper
            # carries the fact.
            return {"ok": False, "observed": acquire_observed, "latency_ms": 0.0,
                    "error": acquire_error}
        acquisition_elapsed = time.monotonic() - acquisition_start
        if sdk is None:
            # A callable that RETURNED a falsy handle is a malformed CALL too:
            # classifying it as a DB error reports a downstream AttributeError
            # ("'NoneType' object has no attribute '_get_proj'") as an
            # unreachable graph.
            raise ValueError(
                "probe_db's acquire callable returned no SDK handle — that is "
                "a malformed CALL, not a probe failure")
    elif sdk is None:
        raise ValueError(
            "probe_db needs an already-acquired sdk or an acquire callable")
    # Resolve at CALL time so the module-global stays monkeypatchable.
    attempt_timeout = PROBE_TIMEOUT
    total_budget = (attempt_timeout if setup_timeout is None
                    else setup_timeout + attempt_timeout)
    # The #1565 retry clock starts AFTER the acquisition (#3446 review). The
    # acquisition has its OWN deadline, so charging its elapsed time to the
    # probe's ``total_budget`` let a slow-but-in-budget acquisition eat the
    # retry window: for the platform shape ``total_budget`` is ``PROBE_TIMEOUT``
    # (1.5s) while the acquisition's budget is 2.0s, so an acquisition slower
    # than ~1.4s SUPPRESSED the transient retry outright and reported a
    # reachable graph degraded.
    probe_start = time.monotonic()
    ok, error, transient, observed = _probe_once(
        sdk, setup_timeout=setup_timeout)
    phases_entered += ["projection_setup", "reachability_query"]
    _PROBE_LAST_PHASES = tuple(phases_entered)
    if not ok and transient:
        remaining = (total_budget
                     - (time.monotonic() - probe_start)
                     - PROBE_RETRY_DELAY)
        if remaining > 0:
            time.sleep(PROBE_RETRY_DELAY)
            # Combined shape on purpose: the retry gets what the deadline has
            # LEFT, split across both phases — not a second allowance.
            retry_ok, retry_error, _, retry_observed = _probe_once(
                sdk, timeout=remaining, setup_timeout=None)
            if retry_ok:
                ok, error, observed = True, None, True
            elif not (retry_error or "").startswith(_PROBE_SETUP_TIMEOUT_MSG):
                # The retry reached (and failed at) the query — a genuine
                # verdict; take it (and its observation bit).
                ok, error, observed = retry_ok, retry_error, retry_observed
            # else: the remainder was too small to REDO the cold-start, so the
            # retry never observed the DB. Keep the FIRST attempt's real error
            # AND its ``observed`` instead of letting the clock artifact
            # ("probe setup timeout after 0.01s") mask it — the
            # `remaining > 0` guard alone does not cover the
            # 0 < remaining < cold-start window (#3143 review).
    return {
        "ok": ok,
        "observed": observed,
        # ``latency_ms`` measures the PROBE, not the whole call: the
        # acquisition phase's elapsed time is subtracted so the ``acquire=``
        # shape reports what the pre-#3446 ``sdk=`` shape reported (see the
        # docstring). For the ``sdk=`` shape ``acquisition_elapsed`` is 0.0.
        "latency_ms": round(
            (time.monotonic() - start - acquisition_elapsed) * 1000, 1),
        "error": error,
    }


#: Named daemon worker that performs ``Thread.start()`` for probe workers.
#:
#: ⛔ ITS OWN POOL, not ``_PROBE_WORKER`` (which runs the probe QUERY) and not
#: the asyncio default executor: the starter exists for one reason, and reusing
#: a pool whose queue carries a stalled socket read would make the start wait
#: behind exactly the stall it must not be confused with.
PROBE_STARTER_NAME = "tortoise-probe-starter"

#: How many deferrable starts may queue behind a slow one. Starts are rare (one
#: per probe, and a probe is started at most per health/readiness poll plus the
#: capped supersedes), so a small bound is generous; a refusal means the starter
#: is wedged, which the coordinator reports instead of blocking to hide.
PROBE_STARTER_MAX_BACKLOG = 8

_PROBE_STARTER_LOCK = threading.Lock()
_PROBE_STARTER_CACHE: _SingleSlotWorker | None = None


def _probe_starter() -> _SingleSlotWorker:
    """The process-wide starter that starts probe worker threads (#10893).

    Lazily built like every other named daemon pool, but WARMED from
    :meth:`HealthProbe.__init__` — every production coordinator is constructed
    at import time, so building the starter there costs nothing on a request
    path. See :func:`_start_probe_worker_off_caller` for why the start is
    deferred at all.

    ⛔ THE CACHED FAST PATH IS PART OF THE FIX, not an optimisation.
    ``daemon_worker`` holds ``_DAEMON_WORKERS_LOCK`` ACROSS its
    ``_SingleSlotWorker`` construction — i.e. across up to 8 blocking
    ``Thread.start()`` calls for the pools built with ``workers=8``. Those pools
    are built from the loop (``run_control_plane_call``), so a ``begin()`` that
    re-entered ``daemon_worker`` on every call would WAIT ON THAT LOCK and
    re-acquire the very loop block this change removes (measured: 0.54 s of
    ``begin()`` while a concurrent 8-worker build held it). So the hot path
    touches no lock at all — one global read and an ``alive`` check — and the
    registry is consulted only to (re)build.

    ⚠️ RESIDUAL, stated rather than implied: a build path still pays its thread
    starts on the caller. That happens at construction (import time for every
    production coordinator), and again only if the pool must be rebuilt — after
    :func:`reset_probe_starter`, or if the starter thread itself has died. It is
    not reachable from a healthy request path.
    """
    global _PROBE_STARTER_CACHE
    starter = _PROBE_STARTER_CACHE
    if starter is not None and starter.alive:
        return starter
    with _PROBE_STARTER_LOCK:
        starter = _PROBE_STARTER_CACHE
        if starter is None or not starter.alive:
            starter = daemon_worker(PROBE_STARTER_NAME,
                                    max_backlog=PROBE_STARTER_MAX_BACKLOG)
            # ⛔ CACHE IT ONLY IF THE REGISTRY STILL HOLDS IT (#14032 review
            # P3-b). ``daemon_worker`` releases ``_DAEMON_WORKERS_LOCK``
            # before returning, and ``reset_daemon_worker`` — the documented ops
            # hatch, which must NOT take ``_PROBE_STARTER_LOCK`` or it deadlocks
            # on this one — pops the registry entry AND clears this cache under
            # THAT lock. A reset landing between the build and the assignment
            # used to be silently overwritten: the cache kept a pool the
            # registry no longer had, so the next ``daemon_worker`` call built a
            # SECOND starter while every registry-reading surface saw neither
            # the cached pool nor the reset's effect. Re-reading the registry
            # under its own lock makes the check-and-assign ATOMIC with the pop:
            # the reset either lands before (we skip the cache, and the next
            # caller rebuilds) or after (it clears what we cached).
            with _DAEMON_WORKERS_LOCK:
                if _DAEMON_WORKERS.get(PROBE_STARTER_NAME) is starter:
                    _PROBE_STARTER_CACHE = starter
    return starter


def reset_probe_starter() -> None:
    """Drop the starter so the next probe start rebuilds it (tests / ops).

    The old pool's threads are daemons and are abandoned, never joined — the
    same escape-hatch contract as :func:`reset_daemon_worker`. The REPLACEMENT is
    built HERE rather than on the next ``begin()``: this hatch exists to be
    pulled during an incident, and leaving the rebuild to the loop would
    reinstate the #10893 block at the worst moment. Callers that want a
    quiesced pool drain it first (``_probe_starter().drain(timeout=…)``).
    """
    global _PROBE_STARTER_CACHE
    with _PROBE_STARTER_LOCK:
        reset_daemon_worker(PROBE_STARTER_NAME)
        _PROBE_STARTER_CACHE = None
    try:
        _probe_starter()
    except Exception:  # pragma: no cover - pool construction is local
        logger.warning("#10893: probe starter could not be rebuilt",
                       exc_info=True)


def _start_probe_worker_off_caller(worker: threading.Thread):
    """Start ``worker`` WITHOUT making the CALLER wait for the new thread.

    ⛔ WHY THIS EXISTS (#10893, measured). CPython's ``Thread.start()`` ends
    with ``self._started.wait()``: it returns only once the NEW thread's
    bootstrap has RUN, so its cost is bounded below by the new thread being
    scheduled. On a CPU-saturated box that is hundreds of milliseconds (2x cpus
    spinning, n=30: **0.49 s p50, 1.09 s p95**), and it grows with exactly the
    load that makes a request late. On the production box the EVENT LOOP thread
    was captured parked inside it for **7.4 s** (line numbers are PRE-FIX
    coordinates, captured 2026-11-20 on the deployed build — the symbol is
    authoritative, the number is a convenience)::

        hosted_api.py:8767 in health_ready
          monitoring.py:5477 in run          (HealthProbe.run)
            monitoring.py:5450 in begin
              monitoring.py:5354 in _start_locked
                threading.py:111 in sentry_start
                  threading.py:999 in start
                    threading.py:655 in wait        <- Event.wait

    That capture is #10893's ``pre_handler``: while the loop is parked there,
    every other request — including a ``/v1/search`` whose own retrieval legs
    are comfortably inside budget — accrues stage time it did not spend. The
    fix is not a wider budget: **starting a thread is not a request's work.**

    Returns the ``Future`` of the handed-off start (the caller keeps it so a
    LATER failure can be observed — a start that is accepted and then raises in
    the starter is not a refusal and must not wedge the coordinator), or
    ``None`` when the hand-off itself could not be MADE — ``_probe_starter()``
    raised while building the pool, or ``submit`` raised (e.g. ``RuntimeError:
    can't start new thread`` under ``RLIMIT_NPROC``). ``None`` is NOT a backlog
    refusal: a refusal returns an already-failed future carrying
    `_WorkerBacklogFull`, which the coordinator reconciles with its own message
    so the operator is sent to the right recovery (starter vs. box).

    ⛔ A refusal NEVER falls back to an inline ``start()``: that would restore
    the very loop block this removes, in the one situation where the block is
    already unbounded. The caller reports "no probe running" instead, and the
    read fails closed / reports stale, which is the honest answer.

    ⛔ NO LOCK OF THE PROBE'S IS TAKEN HERE, and none may be: a done-callback
    that acquired ``HealthProbe._cv`` would invert the order the caller holds
    (``_cv`` -> ``future._condition``, while the completing thread holds
    ``future._condition`` -> would wait for ``_cv``) and deadlock a request.
    That is why the failure is LOGGED here and RECONCILED by the coordinator on
    its own thread (:meth:`HealthProbe._reconcile_start_locked`).
    """
    try:
        starter = _probe_starter()
        future = starter.submit(worker.start)
    except Exception:
        logger.warning("#10893: probe start could not be handed off — probe "
                       "not started", exc_info=True)
        return None

    def _report(f) -> None:
        # ⛔ THE CANCELLED CASE MUST BE TESTED BEFORE THE EXCEPTION IS READ.
        # `Future.exception()` RAISES `concurrent.futures.CancelledError` for a
        # cancelled future (CPython `_base.py`:
        # `if self._state in [CANCELLED, CANCELLED_AND_NOTIFIED]: raise
        # CancelledError()`), so `f.cancelled() or f.exception() is not None`
        # short-circuits INTO a raise when cancelled: `_invoke_callbacks`
        # swallows it and logs a spurious "exception calling callback", and
        # this INFO line is never written. Same guard as
        # `_log_abandoned_outcome` (`if future.cancelled(): return` before
        # reading the exception) — it runs on a done-callback path and must not
        # raise either.
        if f.cancelled():
            logger.info("#10893: a probe worker start was cancelled")
            return
        exc = f.exception()
        if exc is not None:
            # INFO, not WARNING: `snapshot()` calls `begin()` on EVERY
            # unauthenticated `/health` read, so a warning here is a log
            # amplifier exactly while the box is in trouble. The operator-visible
            # signal is the coordinator's `start_error`, which is published by
            # `info()` and by the read that could not be served.
            logger.info("#10893: a probe worker could not be started: %r", exc)

    future.add_done_callback(_report)
    return future


class HealthProbe:
    """Single-flight, hard-bounded DB health probe (#2850).

    Wraps a synchronous ``probe_fn`` (never-raise, returns ``probe_db``'s
    ``{ok, observed, latency_ms, error}`` shape; this class's own stale /
    fail-closed results may omit ``observed``) and guarantees the four things the
    P0 liveness/readiness decouple requires:

    1. **Hard-bounded reads.** ``run()`` returns within ``timeout`` (default
       ``PROBE_HARD_TIMEOUT``, itself derived from ``PROBE_DB_TOTAL_TIMEOUT`` +
       the SDK-acquisition budget; production coordinators pass explicit
       per-plane bounds) even if
       the probe never returns. It never waits on the DB directly and never
       touches the shared asyncio default executor — nothing a stalled DB
       does can queue behind or exhaust it.
    2. **No accumulation from callers.** Concurrent ``run()``/``snapshot()``
       callers JOIN an in-flight probe, so a 15s-interval checker cannot grow
       the work in flight. A second probe starts ONLY by explicitly superseding
       a wedged one, capped per episode (item 3) — so "at most ONE probe runs
       at a time" does not hold while a wedge is being superseded. See the
       guarantee summary at ``PROBE_MAX_SUPERSEDES``.
    3. **No per-check thread leak.** Exactly one daemon thread per in-flight
       probe; a wedged probe is superseded at most ``max_supersedes`` times
       per WEDGE EPISODE, never once per check. NOT a process-lifetime cap:
       the counter resets on any live completion (``self._supersedes = 0`` in
       ``_run``, because a completion proves the wedge cleared), so a backend
       that wedges, recovers and wedges again can strand up to
       ``max_supersedes`` threads per episode. What keeps the steady state
       bounded in practice is the caller's LAYERED TIMEOUT — keep ``timeout``
       ABOVE the probe function's own total for THAT caller's shape (for the
       platform shape ~``PROBE_TIMEOUT``; ``PROBE_DB_TOTAL_TIMEOUT`` is only a
       loose outer-alignment figure, and the per-attempt figure is NEVER the
       right one) so the inner timeout normally fires first and the
       worker returns by itself, making abandonment the exception instead of
       the norm. Since #3446 that total is a sum of ENFORCED deadlines for a
       probe function that hands ``probe_db`` its SDK acquisition, so the
       ordering is provable for those callers — but PROVABLE is not
       ACHIEVED: a phase that overruns its own deadline is still abandoned,
       not cancelled. Abandoning a probe does not stop its thread
       (CPython #87185), so stranding remains the residual — see the guarantee
       summary at ``PROBE_MAX_SUPERSEDES``.
    4. **Honest staleness.** While a probe is wedged, the last *good* result
       stops being reported as live once it is older than ``stale_after``
       (or once a superseded probe has been in flight that long) — /health
       flips to ``degraded`` instead of serving a fossil "ok".
    5. **Optional fail-closed reads (`fresh_only`).** /health is allowed to
       serve "stale but honest" last-known-good; READINESS is not. With
       ``fresh_only=True`` a completed result is only served while it is
       younger than the READ BUDGET (``timeout``), and a read that exhausts
       its budget fails closed instead of returning the previous verdict.
       Without this flag a readiness check that JOINED a probe which then
       outlived the budget returned the pre-outage ``{ok: True}`` for the
       whole ``stale_after`` window (30s) — a 200 "connected" while the
       control plane or DB was already dead (review P1).

    Escape hatches: ``reset()`` (tests / ops recovery) drops the in-flight
    state so a fresh probe may start; ``info()`` exposes the age/supersede
    counters for observability and tests.
    """

    def __init__(self, probe_fn, *, timeout: float = PROBE_HARD_TIMEOUT,
                 stale_after: float = PROBE_STALE_AFTER,
                 max_supersedes: int = PROBE_MAX_SUPERSEDES,
                 poll_interval: float = PROBE_POLL_INTERVAL,
                 fresh_only: bool = False,
                 refresh_budget: float | Callable[[], float] = PROBE_STALE_AFTER) -> None:
        self._probe_fn = probe_fn
        self._timeout = timeout
        self._stale_after = stale_after
        self._max_supersedes = max_supersedes
        self._poll_interval = poll_interval
        #: Age at which ``snapshot()``'s self-heal may start a probe when the
        #: background refresher appears dead (round-3 review P2). Kept
        #: separate from ``stale_after`` so the read path is gated on the
        #: REFRESHER's period: without this, every ``/health`` read started a
        #: probe once the previous finished, turning an unauthenticated
        #: SKIP_AUTH route into a request→DB-query amplifier duplicating the
        #: background loop. A CALLABLE is resolved per read (round-4 review
        #: P2): ``_HEALTH_PROBE``'s operator-configurable refresher period is
        #: 0.5-15s, so freezing the import-time default here let ``/health``
        #: start a duplicate probe once the operator's period exceeded it.
        self._refresh_budget = refresh_budget
        #: ``True`` -> /health semantics (stale-but-honest last-known-good is
        #: acceptable); ``False`` -> readiness semantics (never serve a verdict
        #: older than the read budget; see the class docstring item 5).
        self._fresh_only = fresh_only
        self._cv = threading.Condition()
        self._running = False
        #: True between handing a worker's ``start()`` to the starter and that
        #: worker actually running (#10893). ``Thread.is_alive()`` is False for
        #: an unstarted thread, so without this bit a second read arriving in
        #: that window would start a SECOND probe — the accumulation item 2 of
        #: this class's contract exists to prevent.
        self._starting = False
        #: ``(seq, future)`` of the handed-off start, kept until it resolves so a
        #: start the starter ACCEPTED and then FAILED (``can't start new
        #: thread`` under RLIMIT_NPROC — the resource-exhaustion regime this
        #: whole change is about) is reconciled instead of wedging the probe.
        self._start_attempt: tuple[int, concurrent.futures.Future] | None = None
        #: Why the last start failed, published instead of the misleading
        #: "probe in flight" a wedged generation would otherwise report.
        self._start_error: str | None = None
        self._seq = 0
        self._worker: threading.Thread | None = None
        self._result: dict | None = None
        self._started_at = 0.0
        self._completed_at = 0.0
        self._supersedes = 0
        # #10893: build the starter NOW (construction is synchronous and, in
        # production, happens at import). Its own thread start is the one
        # blocking ``start()`` this design keeps — paying it here keeps it off
        # every request path and off the loop.
        try:
            _probe_starter()
        except Exception:  # pragma: no cover - pool construction is local
            logger.warning("#10893: probe starter could not be warmed",
                           exc_info=True)

    # ── internals (all callers hold self._cv) ────────────────────────────

    def _refresh_budget_now(self) -> float:
        """Resolve the self-heal gate to a float (round-4 review P2).

        ``refresh_budget`` may be a float (tests, fixed coordinators) or a
        zero-arg callable that returns one (the selfhost ``_HEALTH_PROBE``
        wires it to ``monitoring.health_probe_interval`` — the shared resolver
        since #2988, re-exported by ``hosted_api`` as ``_health_probe_interval``
        — so the gate always equals the refresher's ACTUAL, operator-resolved
        period rather than the import-time default).
        A callable that raises falls back to ``PROBE_STALE_AFTER`` — the gate
        must never break an unauthenticated ``/health`` read.
        """
        budget = self._refresh_budget
        if callable(budget):
            try:
                budget = float(budget())
            except Exception:  # noqa: BLE001, RUF100 — a read path must not raise
                logger.warning(
                    "health probe refresh_budget callable failed — using the "
                    "default %.0fs gate", PROBE_STALE_AFTER, exc_info=True)
                return PROBE_STALE_AFTER
        return budget

    def _reconcile_start_locked(self) -> None:
        """Settle a handed-off start that will never produce a worker (#10893).

        Called with ``self._cv`` held, from ``begin()`` and ``_view_locked()`` —
        never from the start's own done-callback, which runs holding the
        future's condition and would deadlock against this lock (see
        :func:`_start_probe_worker_off_caller`).

        Three outcomes for the recorded attempt:

        * still in flight — leave the generation alone (it is legitimately
          ``starting``);
        * completed OK — drop the record; ``_run`` owns the state from there;
        * FAILED or cancelled — clear ``_running``/``_starting``/``_worker`` so
          the next ``begin()`` starts a fresh generation, and record why. Without
          this a single transient thread-exhaustion left ``in_flight: true``
          forever: ``/health`` degraded with "probe in flight", `/health/ready`
          failing closed for the life of the process, and no way back but a
          restart.
        """
        attempt = self._start_attempt
        if attempt is None:
            return
        seq, future = attempt
        if seq != self._seq:
            # A superseded generation's attempt no longer speaks for this probe.
            self._start_attempt = None
            return
        if not future.done():
            return
        self._start_attempt = None
        # ✅ The start landed and `_run` takes over — read the exception ONLY
        # for a future that is not cancelled, because `Future.exception()`
        # RAISES `concurrent.futures.CancelledError` for a cancelled one
        # (CPython `_base.py`: `if self._state in [CANCELLED,
        # CANCELLED_AND_NOTIFIED]: raise CancelledError()`).
        if not future.cancelled() and future.exception() is None:
            return
        # ⛔ AND CLEAR THE STATE BEFORE CLASSIFYING, never after reading an
        # exception that can raise. The pre-fix order read `future.exception()`
        # first, so for a cancelled attempt `_running`/`_starting`/`_worker`
        # kept describing a probe that will never run — for a whole
        # `_stale_after` window, since `_start_attempt` was already dropped and
        # only `begin()`'s stale-supersede arm could get out of it — and the
        # `CancelledError` escaped EVERY caller of this method, including
        # `_view_locked()`: i.e. out of the unauthenticated `GET /health` read
        # path (`snapshot()`) and `peek()`. The documented "cancelled" cause
        # could never be produced either.
        self._starting = False
        self._running = False
        self._worker = None
        if future.cancelled():
            self._start_error = "probe could not be started: cancelled"
        else:
            exc = future.exception()
            if isinstance(exc, _WorkerBacklogFull):
                # A refusal and a start failure are different operator actions:
                # the backlog is full when the STARTER is wedged (recover it),
                # while "can't start new thread" is the box out of threads
                # (recover the box). Say which.
                self._start_error = (
                    "probe could not be started: the starter refused the "
                    "request (its bounded backlog is full — the starter is "
                    "wedged)")
            else:
                self._start_error = (
                    f"probe could not be started: {type(exc).__name__}: {exc}")
        self._cv.notify_all()

    def _start_locked(self) -> None:
        self._seq += 1
        seq = self._seq
        self._running = True
        self._started_at = time.monotonic()
        # ⛔ `_start_error` is deliberately NOT cleared here (review round 2,
        # P2). Clearing it before the hand-off was known to SUCCEED made
        # `/health` report a start failure as an ordinary in-flight probe: the
        # read sequence is `snapshot()` -> `begin()` (which reconciles the
        # previous attempt and records its cause, then calls this) -> the view,
        # so the cause was recorded and wiped inside ONE read. Measured 5/5
        # reads returning `db.error='probe in flight (0.0s)'`,
        # `start_error=None` — the exact signature this change exists to remove,
        # on the one surface an operator reads (`hosted_api.py:8648`).
        # `_run` clears it when a start actually LANDS.
        worker = threading.Thread(
            target=self._run, args=(seq,),
            name=HEALTH_PROBE_THREAD_NAME, daemon=True,
        )
        self._worker = worker
        # #10893: the START is handed to the starter, never paid here — see
        # `_start_probe_worker_off_caller`. `_starting` covers the window before
        # the new thread is scheduled, so single-flight stays exact.
        self._starting = True
        future = _start_probe_worker_off_caller(worker)
        if future is None:
            self._starting = False
            self._running = False
            self._worker = None
            # ⛔ NOT a backlog refusal. `_start_probe_worker_off_caller` returns
            # ``None`` ONLY from its ``except Exception`` around
            # ``_probe_starter()``/``submit`` — the hand-off itself could not be
            # made (pool construction or a submit raise, e.g. ``RuntimeError:
            # can't start new thread`` under RLIMIT_NPROC). A backlog refusal
            # returns an ALREADY-FAILED future carrying `_WorkerBacklogFull`,
            # reconciled with its own message in `_reconcile_start_locked`. A
            # refusal and a hand-off failure are different operator actions
            # (recover the starter vs. recover the box), so say which.
            self._start_error = (
                "probe could not be started: the start could not be handed "
                "off (the starter pool could not be built or its submit "
                "raised — see the log)")
            return
        self._start_attempt = (seq, future)

    def _run(self, seq: int) -> None:
        with self._cv:
            # #10893: the deferred start has landed; `is_alive()` is authoritative
            # from here on — but ONLY for the CURRENT generation. A SUPERSEDED
            # worker can begin after its successor was handed off (that is what
            # superseding a wedged probe DOES): its result would be discarded
            # below anyway, so running the probe would issue REAL DB work at the
            # moment of recovery — up to 1 + max_supersedes of them, on the box
            # that was already saturated — and clearing `_starting` would drop the
            # bit the SUCCESSOR owns, letting `begin()` start a THIRD probe. So a
            # stale generation touches nothing and returns.
            if seq != self._seq:
                return
            self._starting = False
            self._start_error = None
        try:
            result = self._probe_fn()
        except BaseException as exc:
            result = {"ok": False, "latency_ms": 0.0,
                      "error": f"{type(exc).__name__}: {exc}"[:200]}
        if not isinstance(result, dict):
            result = {"ok": False, "latency_ms": 0.0,
                      "error": "probe returned a non-dict result"}
        with self._cv:
            # Ignore a result from a generation superseded by reset()/supersede
            # — the newest worker is the authority.
            if seq == self._seq:
                self._running = False
                self._result = result
                self._completed_at = time.monotonic()
                self._supersedes = 0  # a live completion proves the wedge cleared
            self._cv.notify_all()

    def _fail_closed_locked(self, why: str) -> dict:
        """Explicit NOT-ok verdict for a read that has no fresh basis.

        Readiness (``fresh_only=True``) must never answer 200 from a verdict
        it cannot vouch for; this is the shape it returns instead.
        """
        latency = float(self._result.get("latency_ms") or 0.0) \
            if self._result else 0.0
        return {"ok": False, "latency_ms": latency, "error": why}

    def _view_locked(self, now: float) -> dict:
        """Best honest result available right now (never blocks).

        The freshness window depends on the coordinator's mode:

        * ``fresh_only=False`` (/health): serve a completed result while it is
          younger than ``stale_after`` (the documented "stale but honest"
          window), else report it stale.
        * ``fresh_only=True`` (readiness): serve a completed result only while
          it is younger than the READ BUDGET (``timeout``) — a readiness gate
          may not claim a freshness it does not have — else fail closed.
        """
        # #10893: settle a start that failed before reporting — otherwise a probe
        # that will never run is described as "in flight" for its whole budget.
        self._reconcile_start_locked()
        if self._result is not None:
            age = now - self._completed_at
            max_age = self._timeout if self._fresh_only else self._stale_after
            if age <= max_age:
                return dict(self._result)
            if self._fresh_only:
                return self._fail_closed_locked(
                    f"probe result too old for readiness "
                    f"({age:.1f}s > {max_age:g}s budget)")
            return {
                "ok": False,
                "latency_ms": float(self._result.get("latency_ms") or 0.0),
                "error": f"probe result stale ({age:.0f}s old)",
            }
        return {
            "ok": False,
            "latency_ms": 0.0,
            # #10893: when a start FAILED, say so — "probe in flight" for a probe
            # that will never run is the kind of misleading degraded text #2952
            # forbids (it sends the operator to look for a stuck worker that does
            # not exist).
            "error": (self._start_error if self._start_error else
                      ("probe in flight (%.1fs)" % (now - self._started_at)
                       if self._running else "probe has not produced a result")),
        }

    # ── public API ───────────────────────────────────────────────────────

    def begin(self, *, if_stale: bool = False) -> None:
        """Start a probe if none is live. Never blocks, never accumulates.

        ⛔ "NEVER BLOCKS" IS A MEASURED CLAIM SINCE #10893, not a restatement of
        intent. Starting a worker thread is deferred to the probe STARTER
        (:func:`_start_probe_worker_off_caller`), because CPython's
        ``Thread.start()`` returns only once the new thread has been SCHEDULED —
        0.49 s p50 under CPU saturation and 7.4 s as captured on the production
        loop thread. The only blocking ``start()`` left in this class is the
        starter's OWN creation, which happens at construction (import time),
        never on a request path.

        A probe still running past ``stale_after`` is superseded (up to
        ``max_supersedes`` times) so a genuine recovery can be observed; its
        abandoned daemon thread is bounded by that cap.

        ``if_stale=True`` gates the *self-heal* on the last result being
        older than ``refresh_budget`` (round-3 review P2). Only
        ``snapshot()`` — the unauthenticated ``/health`` read path — uses it:
        otherwise each read started a fresh probe as soon as the previous
        finished, so ``/health`` amplified into one DB ``RETURN 1`` per
        request and duplicated the background refresher. A dead refresher is
        still recovered, just no sooner than the refresh budget (one probe,
        not one per read). ``run()``/``read()``/``wait()`` keep the
        unconditional self-heal — they ARE the refresher/readiness callers
        and must start work when asked.
        """
        with self._cv:
            self._reconcile_start_locked()
            if self._running and self._worker is not None and (
                    self._starting or self._worker.is_alive()):
                if (time.monotonic() - self._started_at >= self._stale_after
                        and self._supersedes < self._max_supersedes):
                    self._supersedes += 1
                    self._start_locked()
                return
            # Idle, or the worker died without recording a result — self-heal,
            # but (opt-in) only when the recorded result is genuinely stale.
            if (if_stale and self._result is not None
                    and time.monotonic() - self._completed_at < self._refresh_budget_now()):
                return
            self._start_locked()

    def peek(self) -> dict:
        """The last known view WITHOUT starting work (#12477).

        ``snapshot()`` deliberately self-heals — it calls ``begin(if_stale=True)``
        so a dead refresher cannot pin the report to a frozen verdict. That is
        right for ``GET /health``, whose caller is a human or a dashboard, and
        WRONG for the ``/healthz`` listener, whose caller is the platform polling
        every 15 s: a probe started BY the check would make the check's own
        evidence fresh, so a wedged loop would read ``healthy`` because the
        listener kept asking. This method therefore reads the state and starts
        nothing — the same reason #10892 refused to answer liveness from state
        written by the loop.

        Pure memory: no lock held across a submit, no thread, no await.
        """
        with self._cv:
            return self._view_locked(time.monotonic())

    async def run(self) -> dict:
        """Coalesced, hard-bounded read: start/join the probe, return ≤ timeout.

        Concurrent callers share the one in-flight probe (single-flight). The
        result is the completed probe when it lands in time, otherwise the
        last honest view (degraded once stale) — /health always answers.
        """
        self.begin()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        while True:
            with self._cv:
                # #10893: a start that failed resolves HERE rather than after the
                # full budget — the caller asked for an answer, not for a wait
                # whose worker can never appear.
                self._reconcile_start_locked()
                if not self._running:
                    return self._view_locked(time.monotonic())
            remaining = deadline - loop.time()
            if remaining <= 0:
                with self._cv:
                    if self._fresh_only:
                        # The probe we joined is still in flight and this read
                        # exhausted its budget: fail closed. Returning the
                        # coordinator's older cached verdict here is the
                        # fail-open the review caught (a 200 for the whole
                        # stale_after window after the plane died).
                        return self._fail_closed_locked(
                            f"probe did not complete within {self._timeout:g}s "
                            "— readiness fails closed")
                    return self._view_locked(time.monotonic())
            await asyncio.sleep(min(self._poll_interval, remaining))

    def read(self) -> dict:
        """Synchronous non-waiting view (for callers already off the loop)."""
        self.begin()
        with self._cv:
            return self._view_locked(time.monotonic())

    def snapshot(self) -> dict:
        """Pure in-memory view — the /health read path (#2850 item 2).

        Returns the last known probe result (or an honest "no result yet" /
        "stale" verdict) WITHOUT waiting for anything: no I/O, no await, and no
        wait for a thread. It returns in microseconds and therefore CANNOT
        queue behind a stalled DB, a saturated executor, or another caller —
        which is the whole point of decoupling liveness from work.

        ⛔ The one thing this call can START is a probe, and since #10893 that
        is a HAND-OFF, not a thread start (review round 2, P2 note 3: this
        docstring used to promise "no thread hand-off, no lock held across a
        submit" two sentences before describing exactly that hand-off).
        ``begin()`` submits the worker's ``Thread.start`` to the process-wide
        probe starter — so what this call pays is a bounded, non-blocking
        ``submit()`` — and yes, ``_cv`` is held across it, which is why the
        ``submit`` must never block: it queues onto a bounded backlog and
        returns an already-failed future when that backlog is full.
        ``peek()`` (the ``/healthz`` path) starts nothing at all.

        ``begin(if_stale=True)`` is still called, and that is deliberate: it
        is non-blocking (worst case it hands the ONE bounded single-flight probe
        daemon's start to the probe starter — see :meth:`begin` and #10893), so
        it cannot delay this call, but it means a refresher task that died
        cannot pin the report to a frozen verdict forever. The self-heal is gated on the refresh budget (round-3 review
        P2) so a healthy refresher is never duplicated by the read path —
        ``/health`` stays zero-I/O and is no longer a request→DB-query
        amplifier. Freshness normally comes from the background probe loop
        (see ``hosted_api._health_probe_loop``); this is the recovery path.
        """
        self.begin(if_stale=True)
        with self._cv:
            return self._view_locked(time.monotonic())

    def wait(self, timeout: float | None = None) -> dict:
        """Synchronous bounded wait (for non-async probes/tests)."""
        self.begin()
        deadline = time.monotonic() + (self._timeout if timeout is None else timeout)
        while True:
            with self._cv:
                # #10893: same reconciliation as `run()` — a start that failed on
                # the starter must answer now, not after the budget.
                self._reconcile_start_locked()
                if not self._running:
                    return self._view_locked(time.monotonic())
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if self._fresh_only:
                        return self._fail_closed_locked(
                            f"probe did not complete within {self._timeout:g}s "
                            "— readiness fails closed")
                    return self._view_locked(time.monotonic())
                self._cv.wait(min(self._poll_interval, remaining))

    def info(self) -> dict:
        """Observability: in-flight/stale state (additive /health metadata)."""
        with self._cv:
            now = time.monotonic()
            return {
                "in_flight": self._running,
                "in_flight_s": (round(now - self._started_at, 2)
                                if self._running else None),
                # #10893: a handed-off start whose thread has not run yet. It is
                # reported rather than inferred, because `is_alive()` is False
                # for it and an operator would otherwise read "not running" for
                # a probe that IS in flight.
                "starting": self._starting,
                # #10893: why a start failed, or None. Published so a degraded
                # read names its cause instead of implying a stuck worker.
                "start_error": self._start_error,
                "result_age_s": (round(now - self._completed_at, 2)
                                 if self._completed_at else None),
                "supersedes": self._supersedes,
            }

    def reset(self) -> None:
        """Drop in-flight/result state; a later probe starts fresh.

        The previous worker (if wedged) is abandoned as a daemon thread —
        never joined. Used by tests and by app startup so each process/app
        instance begins from a clean probe state.
        """
        with self._cv:
            self._seq += 1  # invalidate any in-flight worker's write
            self._running = False
            self._starting = False
            self._start_attempt = None
            self._start_error = None
            self._worker = None
            self._result = None
            self._started_at = 0.0
            self._completed_at = 0.0
            self._supersedes = 0
            self._cv.notify_all()


# ── #2850 item 3: event-loop heartbeat ────────────────────────────────────
#
# The liveness question is "can the event loop still run?" — so the answer
# has to be produced BY the loop. A thread that checks "is the process up?"
# answers a question nobody asks: the process is up, that is why the thread
# is running at all. Only work the loop itself performs proves the loop is
# scheduling.
#
# ``time.monotonic`` — NOT wall clock. systemd's ``WatchdogSec`` and Erlang's
# ``heart`` both have documented false-trigger failures on a clock step (NTP
# slew/step, laptop suspend/resume, VM snapshot restore): a backward wall-clock
# step makes the last tick look arbitrarily old and kills a healthy app; a
# forward step makes a hung app look fresh. Monotonic never goes backwards and
# is immune to both.
LOOP_HEARTBEAT_INTERVAL = 0.25   # tick period of the loop-side heartbeat task

#: Age (seconds) past which /healthz reports 503 "the loop is not currently
#: scheduling".
#:
#: WHY 90s, and what the signal does NOT mean (review P2). The loop still runs
#: SYNCHRONOUS work — no model call (every extraction lane is off the loop by
#: the #3060 invariant: see the HARD ceiling's derivation below), but the
#: handlers issue synchronous FalkorDB queries whose own socket timeouts are
#: 2s connect / 10s read (``projection._socket_timeouts``), and a busy loop
#: looks identical to a hung one from the outside:
#:   * an ordinary request runs several such queries, back to back;
#:   * a wedged request that BLOCKS the loop produces the same absent tick.
#: A low threshold therefore flaps 503 on ordinary slow requests. The value is
#: set ABOVE the largest identified single bounded on-loop operation (a 10s
#: socket read; 60s at the operator maximum) so it distinguishes "wedged" from
#: "busy" for the single-operation case. It is still not a load signal: a
#: request path can legitimately exceed it, which is exactly why the
#: destructive self-kill below is opt-in and, on its
#: SOFT path, gated on an idle workload (the HARD ceiling
#: ``TORTOISE_LOOP_STALL_HARD_EXIT_S`` is the exception and deliberately
#: bypasses that gate — a request in flight does not stop the loop ticking, so
#: a MISSING TICK is the evidence of a wedge), and why the durable remedy is
#: keeping synchronous calls OFF the loop rather than tuning this number.
LOOP_STALE_AFTER = 90.0

#: monotonic timestamp of the last loop tick; 0.0 == the loop has NEVER ticked
#: (which is reported as stale, never as healthy).
_LOOP_HEARTBEAT_AT: float = 0.0
_LOOP_HEARTBEAT_TICKS = 0
_LOOP_HEARTBEAT_LOCK = threading.Lock()


def heartbeat_record(at: float | None = None) -> None:
    """Record a loop tick. Called from the loop; ``at`` is a test seam."""
    global _LOOP_HEARTBEAT_AT, _LOOP_HEARTBEAT_TICKS
    with _LOOP_HEARTBEAT_LOCK:
        _LOOP_HEARTBEAT_AT = time.monotonic() if at is None else at
        _LOOP_HEARTBEAT_TICKS += 1


def heartbeat_read() -> tuple[float, int]:
    """``(last_tick_monotonic, tick_count)`` — pure memory read."""
    with _LOOP_HEARTBEAT_LOCK:
        return _LOOP_HEARTBEAT_AT, _LOOP_HEARTBEAT_TICKS


def loop_heartbeat_age() -> float | None:
    """Seconds since the last loop tick, or ``None`` if it never ticked."""
    at, ticks = heartbeat_read()
    if ticks == 0:
        return None
    return max(0.0, time.monotonic() - at)


def loop_is_stale(threshold: float | None = None) -> bool:
    """True when the loop has not ticked within ``threshold`` seconds.

    A loop that has NEVER ticked is stale (fail-closed): "no evidence of
    liveness" must never be reported as live.
    """
    age = loop_heartbeat_age()
    if age is None:
        return True
    return age > (LOOP_STALE_AFTER if threshold is None else threshold)


def loop_heartbeat_info() -> dict:
    """Observability payload shared by /health and the /healthz listener.

    #3498 item 1: carries the loop-lag baseline (max / p99 / sample count over
    the bounded window) beside the staleness signal, so the effect of the
    control-plane offload seam is measurable instead of inferred.
    """
    age = loop_heartbeat_age()
    lag = loop_lag_stats()
    return {
        "loop_age_ms": None if age is None else round(age * 1000, 1),
        "loop_ticks": heartbeat_read()[1],
        "loop_stale": True if age is None else age > LOOP_STALE_AFTER,
        "loop_lag_max_ms": lag["max_ms"],
        "loop_lag_p99_ms": lag["p99_ms"],
        "loop_lag_samples": lag["samples"],
    }


# ── #3498 item 1: continuous loop-lag baseline ────────────────────────────
# The heartbeat answers "did the loop tick?". This records the COMPLEMENTARY
# quantity — the lag of each tick — so the effect of the control-plane offload
# seam is measurable (max + p99) instead of inferred from a stale timestamp.
# A blocked loop shows up as a tick that fired far later than its interval.
_LOOP_LAG_SAMPLES: deque[float] = deque(maxlen=4096)
_LOOP_LAG_LOCK = threading.Lock()


def record_loop_lag(lag_s: float) -> None:
    """Record ONE tick's scheduling lag (seconds, clamped at 0)."""
    value = max(0.0, float(lag_s))
    with _LOOP_LAG_LOCK:
        _LOOP_LAG_SAMPLES.append(value)
        LOOP_LAG.observe(value)


def loop_lag_stats() -> dict:
    """``{samples, max_ms, p99_ms, mean_ms}`` over the bounded window.

    ``None`` percentiles when no tick has been sampled yet — never 0.0, which
    would read as "perfectly on time" for a loop that never ran.
    """
    with _LOOP_LAG_LOCK:
        samples = sorted(_LOOP_LAG_SAMPLES)
    if not samples:
        return {"samples": 0, "max_ms": None, "p99_ms": None, "mean_ms": None}
    count = len(samples)
    # nearest-rank p99: the smallest value at or above the 99th percentile.
    idx = min(count - 1, max(0, math.ceil(0.99 * count) - 1))
    return {
        "samples": count,
        "max_ms": round(samples[-1] * 1000, 3),
        "p99_ms": round(samples[idx] * 1000, 3),
        "mean_ms": round(sum(samples) / count * 1000, 3),
    }


def reset_loop_lag() -> None:
    """Clear the loop-lag window (test/ops seam)."""
    with _LOOP_LAG_LOCK:
        _LOOP_LAG_SAMPLES.clear()


async def loop_heartbeat_task(interval: float = LOOP_HEARTBEAT_INTERVAL) -> None:
    """Forever-loop that proves the event loop is scheduling.

    Started as a task on the app's loop at startup. If the loop blocks — a
    synchronous DB call on the loop, a CPU-bound encode, a deadlock — this
    task stops being scheduled and the timestamp goes stale, which is exactly
    the signal ``/healthz`` (port 9090) and the stall watchdog read.

    #3498: each tick also records its own LAG (actual elapsed minus the
    requested interval) into the bounded ``LOOP_LAG`` histogram/window, so the
    loop-lag baseline is sampled continuously and available as max/p99.
    """
    while True:
        heartbeat_record()
        started = time.monotonic()
        await asyncio.sleep(interval)
        record_loop_lag(time.monotonic() - started - interval)


def _reset_heartbeat() -> None:
    """Test seam: pretend the loop has never ticked."""
    global _LOOP_HEARTBEAT_AT, _LOOP_HEARTBEAT_TICKS
    with _LOOP_HEARTBEAT_LOCK:
        _LOOP_HEARTBEAT_AT = 0.0
        _LOOP_HEARTBEAT_TICKS = 0


# ── #12477: the loop-block EVIDENCE channel ──────────────────────────────
# The heartbeat answers "is the loop ticking?". It does not answer "WHAT is
# blocking it", and on the hosted deployment nothing else could: the process
# that would hold the answer is the process that `os._exit`s at the stall
# ceiling (#10585), and Fly's log is not readable from the box that needs it.
# Measured 2026-11-13 (tortoise#12477): a 600s wedge was replaced by the hard
# ceiling and left NO artifact — no stack, no counter, no file — so the cause
# was unobtainable and the next occurrence would have shipped the same way.
#
# This records the LOOP THREAD's Python stack the moment the heartbeat goes
# stale past a sampling threshold, twice over:
#   * in memory (bounded), so `/health` and `/healthz` can report the episode
#     count and the last stack while the process is still up; and
#   * on the persistent volume (bounded JSONL), so it SURVIVES the restart the
#     ceiling triggers — the artifact the next lane reads.
#
# Reading another thread's frames is what `faulthandler` does; it is safe from
# a monitor thread (`sys._current_frames()` returns a snapshot dict and frame
# code objects are immutable). Nothing here blocks, allocates unboundedly, or
# runs on the loop: the sampler is its OWN daemon thread, deliberately separate
# from `start_stall_watchdog` (which is armed only when an operator arms a
# ceiling, and whose job is to kill, not to diagnose).

#: Heartbeat age (seconds) at which a stack is captured. ``0`` disables.
#:
#: ⚠️ A CAPTURE IS A CANDIDATE, NOT A VERDICT — read it with the age beside it.
#: The default is deliberately BELOW the largest legitimate on-loop operation the
#: repository records (a graph read is 10 s at the socket, 60 s at the operator
#: maximum), because the artifact's job is to catch the thing that is *becoming*
#: stale: waiting for 10 s of acknowledged-legitimate work before capturing would
#: miss every wedge whose first frames are the interesting ones. The cost of that
#: choice is stated where it can be acted on: a slow-but-legitimate on-loop call
#: produces one capture per episode in the record, so an operator reading
#: `/data/loop-blocks.jsonl` must check `loop_age_s` — a `loop_age_s` near 2-10 s
#: is a slow call, a `loop_age_s` in the tens of seconds or more is a block.
#: Episodes are 10x-escalated (5s -> 50s -> 500s), so a long wedge yields a
#: handful of captures, not one per poll.
LOOP_BLOCK_SAMPLE_AFTER_S = 5.0
#: Poll period of the sampler. Half a second bounds the sampling error well
#: below the threshold while costing nothing (one monotonic read).
LOOP_BLOCK_POLL_INTERVAL_S = 0.5
#: Frames kept per capture (innermost first after reversal): enough to name the
#: handler and the blocking call, short enough to read in one log line.
LOOP_BLOCK_FRAME_LIMIT = 12
#: Slots reserved for Tortoise/app caller frames when the innermost window is
#: all third-party/stdlib (httpx -> httpcore -> ssl). #13722: a deep sync-client
#: stack hid the handler that initiated the block; the payload stays bounded at
#: LOOP_BLOCK_FRAME_LIMIT entries.
LOOP_BLOCK_CALLER_FRAME_SLOTS = 4
#: Persistence bounds. Both are enforced, because an unbounded diagnostic is a
#: new way to fill the volume the journal lives on.
LOOP_BLOCK_RECORD_MAX_LINES = 200
LOOP_BLOCK_RECORD_MAX_BYTES = 512 * 1024

_LOOP_BLOCK_LOCK = threading.Lock()
_LOOP_BLOCK_EPISODES = 0
_LOOP_BLOCK_MAX_AGE_S = 0.0
_LOOP_BLOCK_LAST: dict | None = None
_LOOP_BLOCK_PERSIST_ERROR: str | None = None


def loop_block_sample_threshold_s() -> float:
    """Resolve the capture threshold; ``<= 0`` disables capture.

    Env ``TORTOISE_LOOP_BLOCK_SAMPLE_AFTER_S``. A malformed value falls back to
    the default with a warning rather than raising — this is read by a daemon
    thread whose absence would otherwise be silent.
    """
    raw = os.environ.get("TORTOISE_LOOP_BLOCK_SAMPLE_AFTER_S")
    if raw is None or raw.strip() == "":
        return LOOP_BLOCK_SAMPLE_AFTER_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "TORTOISE_LOOP_BLOCK_SAMPLE_AFTER_S=%r is not a number — using the "
            "default %.1fs", raw, LOOP_BLOCK_SAMPLE_AFTER_S)
        return LOOP_BLOCK_SAMPLE_AFTER_S
    if not math.isfinite(value):
        logger.warning(
            "TORTOISE_LOOP_BLOCK_SAMPLE_AFTER_S=%r is not finite — DISABLED", raw)
        return 0.0
    return max(0.0, value)


def loop_block_record_path() -> str | None:
    """Where the persisted record lives, or ``None`` when nothing is writable.

    ``TORTOISE_LOOP_BLOCK_RECORD`` wins. Otherwise the record sits BESIDE the
    hosted event journal's base dir (``TORTOISE_EVENT_LOG_BASE_DIR=/data/events``
    → ``/data/loop-blocks.jsonl``): the same persistent volume, one level up, so
    it is not swept with the journal. Absent both, there is no persistence and
    that absence is REPORTED (``persisted`` in :func:`loop_block_report`), never
    silently assumed away — an unread artifact and a clean run must not read the
    same.
    """
    explicit = os.environ.get("TORTOISE_LOOP_BLOCK_RECORD")
    if explicit and explicit.strip():
        return explicit.strip()
    base = os.environ.get("TORTOISE_EVENT_LOG_BASE_DIR")
    if not base or not base.strip():
        return None
    base = base.strip().rstrip("/")
    parent = os.path.dirname(base) or "/data"
    return os.path.join(parent, "loop-blocks.jsonl")


def _is_tortoise_caller_frame(filename: str | None) -> bool:
    """True when a frame path is an application (Tortoise/test) frame."""
    if not filename:
        return False
    return "tortoise" in os.path.normpath(filename).split(os.sep)


def _format_frames(frames, limit: int = LOOP_BLOCK_FRAME_LIMIT) -> list[str]:
    """Render a frame chain as ``file:line in function``, innermost LAST.

    Keeps the bounded payload (`limit` frames, same entry schema) while
    reserving a few slots for Tortoise/app caller frames when the innermost
    `limit` frames are all stdlib/httpx/ssl: otherwise a deep client stack
    drops the handler that initiated the block (#13722). When the stack fits,
    or has no app frame, the previous innermost-`limit` shape is unchanged.
    """
    rendered: list[str] = []
    try:
        stack = traceback.extract_stack(frames)
    except Exception:
        return rendered
    if limit <= 0:
        return rendered
    if len(stack) <= limit:
        selected = list(stack)
    else:
        caller_budget = min(LOOP_BLOCK_CALLER_FRAME_SLOTS, limit - 1)
        inner_count = limit - caller_budget
        tail_start = len(stack) - inner_count
        caller_indices = [
            i for i, entry in enumerate(stack[:tail_start])
            if _is_tortoise_caller_frame(entry.filename)
        ][-caller_budget:] if caller_budget else []
        chosen = set(caller_indices) | set(range(tail_start, len(stack)))
        # Fill any unused caller slots with more innermost frames so a longer
        # stack still yields `limit` entries.
        cursor = tail_start - 1
        while len(chosen) < limit and cursor >= 0:
            chosen.add(cursor)
            cursor -= 1
        selected = [stack[i] for i in sorted(chosen)]
    for entry in selected:
        rendered.append(f"{os.path.basename(entry.filename)}:{entry.lineno} "
                        f"in {entry.name}")
    return rendered


def _trim_loop_block_record(path: str) -> None:
    """Keep the record inside BOTH bounds (lines and bytes). Never raises.

    Both are enforced because they bound different things: ``max_lines`` bounds
    the read cost, ``max_bytes`` bounds the volume — a line carrying a full
    frame chain is ~500 bytes, so a line-only bound silently exceeds a byte
    budget. At least ONE line is always kept: a record that keeps nothing after
    surviving a wedge is the failure mode it exists to prevent.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
        keep: list[str] = []
        used = 0
        for line in reversed(lines):
            size = len(line.encode("utf-8"))
            if keep and (len(keep) >= LOOP_BLOCK_RECORD_MAX_LINES
                         or used + size > LOOP_BLOCK_RECORD_MAX_BYTES):
                break
            keep.append(line)
            used += size
        keep.reverse()
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(keep)
    except OSError:
        pass


def _persist_loop_block(event: dict, path: str) -> None:
    """Append one capture to the bounded JSONL record. Never raises."""
    global _LOOP_BLOCK_PERSIST_ERROR
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, separators=(",", ":")) + "\n")
        # Bound the file: an unbounded diagnostic is a way to fill the volume.
        try:
            if os.path.getsize(path) > LOOP_BLOCK_RECORD_MAX_BYTES:
                _trim_loop_block_record(path)
        except OSError:
            pass
        if _LOOP_BLOCK_PERSIST_ERROR is not None:
            _LOOP_BLOCK_PERSIST_ERROR = None
    except Exception as exc:
        _LOOP_BLOCK_PERSIST_ERROR = f"{type(exc).__name__}: {exc}"[:200]
        logger.warning("#12477: loop-block record write failed (%s): %s",
                       path, _LOOP_BLOCK_PERSIST_ERROR)


def record_loop_block(*, age_s: float, frames=None, thread_ident=None) -> dict:
    """Record ONE loop-blocking episode and return the event that was written.

    ``frames`` defaults to the CURRENT thread's frame chain, which is the wrong
    thread for the production sampler — it always passes the loop thread's
    frame. It is the default so a caller standing on the blocked thread (a test,
    a self-diagnosis hook) can capture itself.

    Side effects are bounded and fail-soft: one WARNING log line, one in-memory
    episode counter, at most one bounded append to the persistent record.
    """
    global _LOOP_BLOCK_EPISODES, _LOOP_BLOCK_MAX_AGE_S, _LOOP_BLOCK_LAST
    ident = threading.get_ident() if thread_ident is None else thread_ident
    frame = sys._current_frames().get(ident) if frames is None else frames
    rendered = _format_frames(frame) if frame is not None else []
    event = {
        "at": datetime.datetime.now(datetime.UTC).isoformat(),
        "loop_age_s": round(float(age_s), 3),
        "loop_ticks": heartbeat_read()[1],
        "workload_in_flight": workload_in_flight(),
        # The IDENT is the fact (the sampler passes the loop thread's); the NAME
        # is resolved from it so the artifact never records the SAMPLER's name as
        # the loop thread — the one line an operator reads to confirm the capture
        # is of the loop.
        "loop_thread_ident": ident,
        "loop_thread": next(
            (t.name for t in threading.enumerate() if t.ident == ident), None),
        "frames": rendered,
    }
    with _LOOP_BLOCK_LOCK:
        _LOOP_BLOCK_EPISODES += 1
        _LOOP_BLOCK_MAX_AGE_S = max(_LOOP_BLOCK_MAX_AGE_S, float(age_s))
        _LOOP_BLOCK_LAST = event
    logger.warning(
        "#12477: the event loop has not ticked for %.1fs — the loop thread is "
        "blocked in: %s", float(age_s),
        " <- ".join(reversed(rendered)) or "(no Python frame captured)")
    path = loop_block_record_path()
    if path:
        _persist_loop_block(event, path)
    return event


def loop_block_report(limit: int = LOOP_BLOCK_FRAME_LIMIT) -> dict:
    """In-memory summary of loop-block episodes (#12477). Never raises.

    ``{"episodes": n, "max_age_s": x, "last": {...}|None, "persist_path": p,
    "persist_error": e|None, "enabled": bool}``. ``last`` is the most recent
    capture (or the one loaded from the persisted record at boot, so a wedge
    that killed the previous process is still readable in this one).
    """
    path = loop_block_record_path()
    with _LOOP_BLOCK_LOCK:
        last = dict(_LOOP_BLOCK_LAST) if _LOOP_BLOCK_LAST else None
        report = {
            "episodes": _LOOP_BLOCK_EPISODES,
            "max_age_s": round(_LOOP_BLOCK_MAX_AGE_S, 3),
            "last": (None if last is None else {
                **last,
                "frames": last.get("frames", [])[-limit:],
            }),
            "persist_path": path,
            "persist_error": _LOOP_BLOCK_PERSIST_ERROR,
            "enabled": loop_block_sample_threshold_s() > 0,
        }
    return report


def load_persisted_loop_block() -> dict | None:
    """Load the LAST persisted capture, if any (read at boot). Never raises.

    Call once at startup so `loop_block_report()` carries the episode that
    killed the PREVIOUS process: the whole point of persisting it is that the
    wedge's evidence outlives the `os._exit` that ends it.
    """
    global _LOOP_BLOCK_LAST
    path = loop_block_record_path()
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()[-1:]
        if not lines:
            return None
        event = json.loads(lines[0])
        if not isinstance(event, dict):
            return None
    except FileNotFoundError:
        return None
    except Exception as exc:
        logger.warning("#12477: persisted loop-block record unreadable: %r", exc)
        return None
    if _LOOP_BLOCK_LAST is None:
        with _LOOP_BLOCK_LOCK:
            _LOOP_BLOCK_LAST = event
    return event


def _reset_loop_blocks() -> None:
    """Test seam: clear the in-memory loop-block summary."""
    global _LOOP_BLOCK_EPISODES, _LOOP_BLOCK_MAX_AGE_S, _LOOP_BLOCK_LAST
    global _LOOP_BLOCK_PERSIST_ERROR
    with _LOOP_BLOCK_LOCK:
        _LOOP_BLOCK_EPISODES = 0
        _LOOP_BLOCK_MAX_AGE_S = 0.0
        _LOOP_BLOCK_LAST = None
        _LOOP_BLOCK_PERSIST_ERROR = None


# ── capacity: was this box given the CPU it needed? (#13722) ───────────────
#
# WHY THIS EXISTS. #13722 measured `db.latency_ms` going 3 -> 241 -> 319 ms on
# `api.premiselabs.co`, and its indicator 1 asks which of three candidates it
# was: connection-pool saturation, instance saturation, or latency the
# 2026-11-17 migration introduced. It could not be adjudicated from outside
# because the serving process published NO CPU evidence at all — `db`,
# `loop_stale_ms`, `record`, `capture` and the rest, and nothing about whether
# the box itself had the CPU to answer. The re-measurement of 2026-12-04 made
# that the live question: the inflation was present on a route that touches no
# store at all (`/health` itself, 1.13 s against a 116-121 ms healthy floor),
# which is a host/capacity signature the surface could not name. The issue's own
# objective allows exactly this resolution — "a store round trip is back in
# single-digit milliseconds **or the reason it cannot be is named and emitted**"
# — and *named and emitted* is what this block is.
#
# WHAT EACH FIELD IS FOR (they measure different mechanisms, so none of them is
# a substitute for another):
#
#   * `throttle.window_share` — the fraction of CFS periods in the sample window
#     in which this cgroup had exhausted its CPU quota and was FORCED off the
#     CPU. This is the kernel taking the CPU away, not an inference from
#     latency.
#   * `steal.window_pct` — the `steal` jiffies from `/proc/stat`: CPU time the
#     hypervisor gave to somebody else. Separate from throttling because the
#     mechanism is separate (quota vs. co-tenant on the host).
#   * `pressure.cpu_*` — PSI, the kernel's own "% of wall time some/all tasks
#     were stalled waiting for CPU". The only figure here that measures DEMAND
#     rather than supply, which is why it moves first when work is queued.
#   * `load.per_cpu` — 1/5/15-minute load divided by the EFFECTIVE cpus (see
#     `effective_cpus`, which is quota- and affinity-aware; `os.cpu_count()`
#     reports the host's CPUs and would read "quiet" on a quota-limited box).
#   * `reasons` — the named conditions that were TRUE in this sample.
#
# ⛔ WINDOWED, not cumulative. Every raw counter here is cumulative since
# container start, so one throttle twenty minutes ago would otherwise read as
# "starved now" for the life of the process — the forever-red failure #10185
# took out of `status` and #12477 answered with a WINDOW. `window_share` /
# `window_pct` are deltas between two samples; the cumulative totals ride along
# for context. On the first sample they are `null`, never `0` — "no reading yet"
# and "measured, and clean" are different facts, which is the same rule
# `refusals` and `wait_bound_breaches` are pinned by.
#
# ⛔ `reasons` IS EVIDENCE NAMING, NEVER A VERDICT. It does not feed `status` (a
# box under CPU pressure is still up; folding it in would make Fly restart a
# healthy process forever — the rule `_capture_health` and `record` state), and
# it does not decide that the store is slow. It names the conditions so an
# operator correlating `db.latency_ms` with this block can tell a starved box
# from a slow store, which is indicator 1 and the one thing #13722 could not
# answer from outside the process.

#: Reporting thresholds for `capacity.reasons`. They are NAMING thresholds —
#: each names the mechanism it detects — not verdicts, and none of them feeds
#: `status`. A share is used rather than a raw count so a single throttled
#: period in a quiet minute cannot name the box starved.
CAPACITY_THROTTLE_SHARE_MIN = 0.05    # >= 5% of CFS periods quota-exhausted
CAPACITY_STEAL_PCT_MIN = 5.0          # >= 5% of jiffies given to a co-tenant
CAPACITY_PRESSURE_SOME_MIN = 20.0     # PSI `some avg10` >= 20% of wall time
CAPACITY_LOAD_PER_CPU_MIN = 1.0       # runnable+uninterruptible >= cpus

#: The closed set `capacity.reasons` draws from, in the order they are reported.
CAPACITY_REASONS = ("cgroup-throttled", "cpu-steal", "cpu-pressure",
                    "load-above-cpus")

_CAPACITY_LOCK = threading.Lock()
#: The previous sample's RAW counters (the delta baseline), and the published
#: block with the monotonic stamp it was taken at. Both process-global: the
#: refresher writes them and `/health` only ever reads, which is #2850's rule
#: (a liveness surface must answer from memory).
_CAPACITY_PREV: dict | None = None
_CAPACITY_BLOCK: dict | None = None
_CAPACITY_BLOCK_AT: float = 0.0

#: Single-flight background-refresh state, all guarded by ``_CAPACITY_LOCK``
#: (#16474). The on-loop refresher hands the host I/O to ONE daemon thread and
#: returns the cached snapshot at once, so a slow/unreachable cgroupfs read
#: never blocks the asyncio loop (measured: up to 5.99 s on the MainThread).
#: The generation counter invalidates a worker still running its sweep when
#: ``reset_capacity`` (or a test) wants a clean slate.
_CAPACITY_GEN: int = 0
_CAPACITY_REFRESH_IN_FLIGHT: bool = False
_CAPACITY_REFRESH_THREAD: threading.Thread | None = None


def _capacity_text(path: str) -> str | None:
    """Read a small in-memory filesystem file; ``None`` when it is not there.

    Deliberately untyped about WHY it failed (absent, permission, a v1 host):
    every caller's next move is the same — publish ``null`` for that figure
    rather than a zero that reads as a clean measurement.
    """
    try:
        with open(path, encoding="ascii", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _capacity_self_cgroup(proc_cgroup_text: str) -> str:
    """The cgroup v2 UNIFIED path of this process, from `/proc/self/cgroup`.

    That file carries one line per hierarchy, ``<id>:<controllers>:<path>``, and
    only the ``0::`` line is the unified one. Deriving a v1 path from it (or
    reading the mount root instead) is how a scoped box reads as unlimited —
    the mechanism `tests/test_ep_local_395.py::_ac5_cgroup_paths` adjudicated
    for a different requirement.
    """
    for line in proc_cgroup_text.splitlines():
        hierarchy, _, rest = line.partition(":")
        controllers, _, path = rest.partition(":")
        if hierarchy.strip() == "0" and not controllers.strip():
            return path.strip()
    return ""


def _capacity_quota(cgroup_root: str, unified: str) -> tuple[int, int] | None:
    """The ``(quota, period)`` in force for this cgroup, or ``None``.

    Walks this cgroup and every ancestor: a container's quota is usually set on
    a slice ABOVE the cgroup the process lands in, so reading only its own
    directory misses it. cgroup v2 only — ``cpu.max``; a v1 host publishes
    ``null`` here rather than guessing from a differently-shaped file (the
    hosted deployment is v2, and the other figures in the block are
    unaffected).

    ⛔ AN UNLIMITED LEAF IS SKIPPED, NOT A TERMINAL ANSWER (#15886 review, P2). Every
    NON-ROOT cgroup on the path carries a `cpu.max` — the kernel's
    `Documentation/admin-guide/cgroup-v2.rst` says *"A read-write two value file which
    exists on non-root cgroups. The default is `max 100000`"* — so the first iteration
    (the process's own cgroup) ALWAYS finds a file and reads `max` on any host that
    declared the quota on an ancestor. Returning `None` there stopped the walk at the
    leaf and left the ancestor half dead on every systemd host: the shape this
    function first shipped, and the one `tests/test_ep_local_395.py::_ac5_quota_walk`
    already `continue`s past.

    When more than one level declares a quota the BINDING one is the SMALLEST — a
    child can tighten its parent's limit, never exceed it — so the walk keeps the
    tightest ratio rather than the first or the deepest.
    """
    rel = "/".join(p for p in unified.split("/") if p)
    parts = [p for p in rel.split("/") if p]
    best: tuple[int, int] | None = None
    for depth in range(len(parts), -1, -1):
        base = cgroup_root + ("/" + "/".join(parts[:depth]) if depth else "")
        text = _capacity_text(base + "/cpu.max")
        if not text:
            continue
        fields = text.split()
        if len(fields) < 2 or fields[0] == "max":
            continue
        try:
            quota_n, period_n = int(fields[0]), int(fields[1])
        except ValueError:
            continue
        if quota_n <= 0 or period_n <= 0:
            continue
        # quota/period, compared by cross-multiplication so no float rounds a tie.
        if best is None or quota_n * best[1] < best[0] * period_n:
            best = (quota_n, period_n)
    return best


def _capacity_cpu_stat(text: str | None) -> dict:
    """``cpu.stat``'s cumulative counters (cgroup v2 names).

    Missing keys are ``None``, never ``0``: a counter this engine does not
    publish and a counter that has not moved are different readings.
    """
    out = {"nr_periods": None, "nr_throttled": None, "throttled_usec": None}
    for line in (text or "").splitlines():
        name, _, value = line.partition(" ")
        if name in out and value.strip():
            try:
                out[name] = int(value.strip())
            except ValueError:
                continue
    return out


def _capacity_steal(proc_stat_text: str | None) -> tuple[int, int] | None:
    """``(steal_jiffies, total_jiffies)`` from `/proc/stat`'s ``cpu`` line.

    Fields are ``user nice system idle iowait irq softirq steal guest
    guest_nice``; ``total`` is the first eight (``guest``/``guest_nice`` are
    already counted inside ``user``/``nice``, so including them double-counts).
    """
    for line in (proc_stat_text or "").splitlines():
        if not line.startswith("cpu "):
            continue
        try:
            values = [int(v) for v in line.split()[1:]]
        except ValueError:
            return None
        if len(values) < 8:
            return None
        return values[7], sum(values[:8])
    return None


def _capacity_psi(text: str | None) -> dict:
    """PSI ``some``/``full`` averages (%) from a ``*.pressure`` file."""
    out: dict[str, float | None] = {}
    for line in (text or "").splitlines():
        kind, _, rest = line.partition(" ")
        if kind not in ("some", "full"):
            continue
        for field in rest.split():
            key, _, value = field.partition("=")
            if key in ("avg10", "avg60"):
                try:
                    out[f"{kind}_{key}"] = float(value)
                except ValueError:
                    continue
    return out


def _capacity_effective_cpus(cpu_count: int, quota: tuple[int, int] | None) -> int:
    """CPUs this process may actually use — affinity and quota aware.

    `os.cpu_count()` reports the HOST's CPUs and `getloadavg()` is host-wide, so
    a load ratio built on it reads "quiet" on a quota-limited box while the
    process is genuinely starved. Every correction only reduces the count, and
    a fractional quota is FLOORED (1.5 CPUs -> 1), so the derived ratio
    overstates contention rather than understating it.
    """
    cpus = max(1, cpu_count)
    with contextlib.suppress(AttributeError, OSError):
        cpus = max(1, min(cpus, len(os.sched_getaffinity(0))))
    if quota:
        quota_n, period_n = quota
        if quota_n > 0 and period_n > 0:
            cpus = max(1, min(cpus, quota_n // period_n))
    return cpus


def _capacity_empty_block(error: str | None = None) -> dict:
    """The block's FULL shape with every reading unknown.

    One constructor for both arms, so the degraded path cannot carry a key the
    success path lacks — the rule this module's `wait_bound_breaches` arm states
    (a consumer must not bind to a field that exists only on the bad path).
    """
    return {
        "sampled_age_s": None,
        "window_s": None,
        "cpu_count": None,
        "effective_cpus": None,
        "quota_cpus": None,
        "load": {"one": None, "five": None, "fifteen": None,
                 "per_cpu": None},
        "throttle": {"periods": None, "throttled_periods": None,
                     "throttled_usec": None, "window_periods": None,
                     "window_throttled": None, "window_share": None},
        "steal": {"cumulative_pct": None, "window_pct": None},
        "pressure": {"cpu_some_avg10": None, "cpu_some_avg60": None,
                     "cpu_full_avg10": None, "io_some_avg10": None,
                     "io_full_avg10": None, "memory_full_avg10": None},
        "reasons": [],
        "error": error,
    }


def _capacity_raw(*, proc_cgroup: str, cgroup_root: str, proc_stat: str,
                  pressure_root: str) -> dict:
    """One sample's raw counters. Separated so the delta arithmetic is pure."""
    unified = _capacity_self_cgroup(_capacity_text(proc_cgroup) or "")
    cg = cgroup_root.rstrip("/") + unified
    quota = _capacity_quota(cgroup_root.rstrip("/"), unified)
    stat = _capacity_cpu_stat(_capacity_text(cg + "/cpu.stat"))

    def psi(name: str) -> dict:
        return _capacity_psi(_capacity_text(f"{cg}/{name}.pressure")
                             or _capacity_text(f"{pressure_root}/{name}.pressure"))

    cpu_psi = psi("cpu")
    io_psi = psi("io")
    memory_psi = psi("memory")
    steal = _capacity_steal(_capacity_text(proc_stat))
    try:
        load = os.getloadavg()
    except (AttributeError, OSError):
        load = None
    cpu_count = os.cpu_count() or 1
    return {
        "monotonic": time.monotonic(),
        "cpu_count": cpu_count,
        "quota": quota,
        "effective_cpus": _capacity_effective_cpus(cpu_count, quota),
        "stat": stat,
        "steal": steal,
        "load": load,
        "psi": {**{f"cpu_{k}": v for k, v in cpu_psi.items()},
                **{f"io_{k}": v for k, v in io_psi.items()},
                **{f"memory_{k}": v for k, v in memory_psi.items()}},
    }


def _capacity_block(raw: dict, previous: dict | None) -> dict:
    """Turn one raw sample (plus the previous one) into the published block."""
    block = _capacity_empty_block()
    block["cpu_count"] = raw["cpu_count"]
    block["effective_cpus"] = raw["effective_cpus"]
    block["quota_cpus"] = (round(raw["quota"][0] / raw["quota"][1], 3)
                           if raw["quota"] else None)

    if raw["load"]:
        one, five, fifteen = raw["load"]
        block["load"] = {
            "one": round(one, 3), "five": round(five, 3),
            "fifteen": round(fifteen, 3),
            "per_cpu": round(one / raw["effective_cpus"], 3),
        }

    # ⛔ PER-KEY ASSIGNMENT, not `dict.update(`: `tools/sdk_privatise.py --check` counts
    # untyped `.update(` receivers as residue and its ratchet reds on any INCREASE, so a
    # `.update(` on a subscript here is a CI failure, not a style preference.
    stat = raw["stat"]
    throttle = block["throttle"]
    throttle["periods"] = stat["nr_periods"]
    throttle["throttled_periods"] = stat["nr_throttled"]
    throttle["throttled_usec"] = stat["throttled_usec"]

    def _cumulative_pct(counts: tuple[int, int] | None) -> float | None:
        if not counts or counts[1] <= 0:
            return None
        return round(100.0 * counts[0] / counts[1], 3)

    block["steal"]["cumulative_pct"] = _cumulative_pct(raw["steal"])

    pressure = block["pressure"]
    for key in pressure:
        pressure[key] = raw["psi"].get(key)

    # Windowed readings need TWO samples; the first is `null`, never 0.
    if previous is not None:
        elapsed = raw["monotonic"] - previous["monotonic"]
        if elapsed > 0:
            block["window_s"] = round(elapsed, 3)
        cur_periods, prev_periods = stat["nr_periods"], previous["stat"]["nr_periods"]
        cur_throttled = stat["nr_throttled"]
        prev_throttled = previous["stat"]["nr_throttled"]
        if None not in (cur_periods, prev_periods):
            block["throttle"]["window_periods"] = cur_periods - prev_periods
        if None not in (cur_throttled, prev_throttled):
            block["throttle"]["window_throttled"] = cur_throttled - prev_throttled
        if (block["throttle"]["window_periods"] or 0) > 0 \
                and block["throttle"]["window_throttled"] is not None:
            block["throttle"]["window_share"] = round(
                block["throttle"]["window_throttled"]
                / block["throttle"]["window_periods"], 4)
        if raw["steal"] and previous["steal"]:
            d_steal = raw["steal"][0] - previous["steal"][0]
            d_total = raw["steal"][1] - previous["steal"][1]
            if d_total > 0 and d_steal >= 0:
                block["steal"]["window_pct"] = round(100.0 * d_steal / d_total, 3)

    # ⛔ THE PUBLISHED SET IS BUILT THROUGH `CAPACITY_REASONS` (#15886 review, P3): the tuple
    # was declared as "the closed set `reasons` draws from, in the order they are reported"
    # and read by NOTHING, so the declaration and the emission could drift apart with no red.
    # Now the tuple IS the emission order and the only source of the vocabulary.
    share = block["throttle"]["window_share"]
    steal_pct = block["steal"]["window_pct"]
    some10 = block["pressure"]["cpu_some_avg10"]
    per_cpu = block["load"]["per_cpu"]
    true_conditions = {
        "cgroup-throttled": share is not None and share >= CAPACITY_THROTTLE_SHARE_MIN,
        "cpu-steal": steal_pct is not None and steal_pct >= CAPACITY_STEAL_PCT_MIN,
        "cpu-pressure": some10 is not None and some10 >= CAPACITY_PRESSURE_SOME_MIN,
        "load-above-cpus": per_cpu is not None and per_cpu >= CAPACITY_LOAD_PER_CPU_MIN,
    }
    block["reasons"] = [name for name in CAPACITY_REASONS if true_conditions[name]]
    return block


def _on_running_event_loop() -> bool:
    """True when this thread is currently running an asyncio loop.

    Mirrors ``tortoise/code_freshness.py::_on_running_event_loop`` (#16419) —
    the shared "am I on the loop that must not block?" predicate.

    ``refresh_capacity()`` rides ``_health_probe_loop()``, which is one event
    loop; sampling the host there blocks every other coroutine (measured: up to
    5.99 s on the MainThread, #16474). A ``get_running_loop()`` that does not
    raise is exactly that condition. Called from a worker thread (or any thread
    without a loop) it raises ``RuntimeError`` — the "off loop" case, where a
    synchronous sample is safe.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _refresh_capacity_sync(*, proc_cgroup: str, cgroup_root: str,
                           proc_stat: str, pressure_root: str,
                           expected_gen: int | None = None) -> dict:
    """One synchronous sample + publish. Never raises.

    The whole of the original ``refresh_capacity`` body, unchanged except for
    the ``expected_gen`` guard: a worker whose generation was superseded (a
    ``reset_capacity`` mid-flight) discards its stale sample instead of
    overwriting the newer state. ``expected_gen is None`` means "always write"
    (the off-loop synchronous path).
    """
    global _CAPACITY_PREV, _CAPACITY_BLOCK, _CAPACITY_BLOCK_AT
    monotonic_now = time.monotonic()
    try:
        raw = _capacity_raw(proc_cgroup=proc_cgroup, cgroup_root=cgroup_root,
                            proc_stat=proc_stat, pressure_root=pressure_root)
        with _CAPACITY_LOCK:
            if expected_gen is None or expected_gen == _CAPACITY_GEN:
                block = _capacity_block(raw, _CAPACITY_PREV)
                _CAPACITY_PREV = raw
                _CAPACITY_BLOCK = block
                _CAPACITY_BLOCK_AT = monotonic_now
        return capacity_snapshot()
    except Exception as exc:  # a monitoring read must never 5xx
        block = _capacity_empty_block(
            error=f"capacity sample failed: {type(exc).__name__}: {exc}"[:200])
        with _CAPACITY_LOCK:
            if expected_gen is None or expected_gen == _CAPACITY_GEN:
                _CAPACITY_BLOCK = block
                _CAPACITY_BLOCK_AT = monotonic_now
        return _capacity_copy(block)


def _bg_capacity_refresh(gen: int, proc_cgroup: str, cgroup_root: str,
                         proc_stat: str, pressure_root: str) -> None:
    """One worker sample: measure, publish, and release single-flight.

    Runs off the event loop, so its host I/O costs the loop nothing. If a test
    (or ``reset_capacity``) has bumped the generation, the stale worker's
    sample is discarded rather than overwriting the newer state.
    """
    global _CAPACITY_REFRESH_IN_FLIGHT, _CAPACITY_REFRESH_THREAD
    try:
        _refresh_capacity_sync(proc_cgroup=proc_cgroup, cgroup_root=cgroup_root,
                               proc_stat=proc_stat, pressure_root=pressure_root,
                               expected_gen=gen)
    finally:
        with _CAPACITY_LOCK:
            # Owner-scoped: a worker superseded by ``reset_capacity`` must NOT
            # clear the gate a NEWER worker already holds — that would admit a
            # second concurrent worker and break single-flight (#16474).
            if _CAPACITY_REFRESH_THREAD is threading.current_thread():
                _CAPACITY_REFRESH_THREAD = None
                _CAPACITY_REFRESH_IN_FLIGHT = False


def _trigger_capacity_refresh(proc_cgroup: str, cgroup_root: str,
                              proc_stat: str, pressure_root: str) -> None:
    """Kick the single-flight background sample, unless one is already running.

    Same shape as ``tortoise/code_freshness.py::_trigger_background_refresh``
    (#16419): one worker, a gate armed before ``start()``, and a start-failure
    rollback so a thread that never runs cannot strand the gate.

    The in-flight gate always applies: one worker is enough no matter how many
    callers ask. A worker that fails to START must not strand the gate —
    ``_bg_capacity_refresh``'s ``finally`` would never run, so
    ``_CAPACITY_REFRESH_IN_FLIGHT`` would stay True and every later on-loop
    ``refresh_capacity()`` would serve the cached block forever with no worker
    to refresh it.
    """
    global _CAPACITY_REFRESH_IN_FLIGHT, _CAPACITY_REFRESH_THREAD
    with _CAPACITY_LOCK:
        if _CAPACITY_REFRESH_IN_FLIGHT:
            return
        gen = _CAPACITY_GEN
        # Construct BEFORE arming the gate: a constructor failure (e.g.
        # ``MemoryError`` under the host pressure this module exists to
        # observe) must not leave ``_CAPACITY_REFRESH_IN_FLIGHT`` True with no
        # worker ever assigned to release it.
        thread = threading.Thread(
            target=_bg_capacity_refresh,
            args=(gen, proc_cgroup, cgroup_root, proc_stat, pressure_root),
            name="tortoise-capacity-refresh", daemon=True)
        _CAPACITY_REFRESH_IN_FLIGHT = True
        _CAPACITY_REFRESH_THREAD = thread
    try:
        thread.start()
    except Exception:
        with _CAPACITY_LOCK:
            if _CAPACITY_REFRESH_THREAD is thread:
                _CAPACITY_REFRESH_THREAD = None
                _CAPACITY_REFRESH_IN_FLIGHT = False
        logger.warning(
            "capacity refresh thread failed to start; the single-flight gate "
            "was released so the next caller retries", exc_info=True)


def refresh_capacity(*, proc_cgroup: str = "/proc/self/cgroup",
                     cgroup_root: str = "/sys/fs/cgroup",
                     proc_stat: str = "/proc/stat",
                     pressure_root: str = "/proc/pressure") -> dict:
    """Sample the host CPU evidence and publish it for `/health`. Never raises.

    Called from the liveness REFRESHER (never from the request path), which is
    #2850's contract: `/health` reads `capacity_snapshot()` from memory and
    does no I/O of its own. The paths are injectable so the arithmetic is
    pinned by a fixture instead of by whatever host the test happens to run on.

    #16474: on the asyncio event loop the sample is handed to ONE daemon thread
    (single-flight) and the cached snapshot is returned at once — the loop is
    never blocked. Off the loop the sample is synchronous, as before.
    """
    if _on_running_event_loop():
        _trigger_capacity_refresh(proc_cgroup=proc_cgroup, cgroup_root=cgroup_root,
                                  proc_stat=proc_stat, pressure_root=pressure_root)
        return capacity_snapshot()
    return _refresh_capacity_sync(proc_cgroup=proc_cgroup, cgroup_root=cgroup_root,
                                  proc_stat=proc_stat, pressure_root=pressure_root)


def capacity_snapshot() -> dict:
    """The last `capacity` block, age-stamped. Never raises, never does I/O."""
    with _CAPACITY_LOCK:
        block = _CAPACITY_BLOCK
        at = _CAPACITY_BLOCK_AT
    if block is None:
        return _capacity_empty_block(error="not sampled yet")
    out = _capacity_copy(block)
    out["sampled_age_s"] = round(max(0.0, time.monotonic() - at), 3)
    return out


def capacity_unavailable(error: str) -> dict:
    """The same full shape, every reading unknown — for a caller's own except."""
    return _capacity_empty_block(error=error)


def _capacity_copy(block: dict) -> dict:
    """A one-level copy: the block nests exactly one dict deep.

    The published block is shared module state, so handing a caller the live
    dict is how a consumer's in-place edit silently rewrites the next reader's
    reading.
    """
    return {key: (dict(value) if isinstance(value, dict)
                  else list(value) if isinstance(value, list)
                  else value)
            for key, value in block.items()}


def reset_capacity() -> None:
    """Test seam: drop the cache, the delta baseline AND any in-flight worker.

    Bumping ``_CAPACITY_GEN`` invalidates a worker still running its sweep, so
    its stale sample is discarded rather than overwriting the fresh state.
    """
    global _CAPACITY_PREV, _CAPACITY_BLOCK, _CAPACITY_BLOCK_AT
    global _CAPACITY_GEN, _CAPACITY_REFRESH_IN_FLIGHT, _CAPACITY_REFRESH_THREAD
    with _CAPACITY_LOCK:
        _CAPACITY_GEN += 1  # invalidate any worker still running its sweep
        thread = _CAPACITY_REFRESH_THREAD
        _CAPACITY_PREV = None
        _CAPACITY_BLOCK = None
        _CAPACITY_BLOCK_AT = 0.0
        _CAPACITY_REFRESH_IN_FLIGHT = False
        _CAPACITY_REFRESH_THREAD = None
    if thread is not None and thread.is_alive() \
            and thread is not threading.current_thread():
        # Bounded: a worker that outlives the timeout is a test-only edge (tiny
        # probe files make it ~impossible), and the next reset self-heals.
        thread.join(timeout=2.0)


def start_loop_block_sampler(*, loop_thread_ident: int | None = None,
                             threshold_s: float | None = None,
                             poll_interval: float | None = None,
                             stop_event: threading.Event | None = None) -> threading.Thread | None:
    """Daemon thread that captures the loop thread's stack while it is blocked.

    ``loop_thread_ident`` defaults to the CALLING thread's ident, which is what
    a startup coroutine wants (it runs ON the loop). Never runs on the loop and
    never touches the loop's state beyond the heartbeat's monotonic stamp.

    One capture per EPISODE, not per poll: an episode opens when the age first
    reaches the threshold and closes once the age is back under half of it, so a
    five-minute wedge produces one stack (plus one per further 10x escalation),
    not six hundred identical lines.

    ⛔ THE EPISODE OPENS AT THE THRESHOLD, NOT AT HALF OF IT. The hysteresis
    band exists to stop an episode FLAPPING at the boundary (close below
    ``threshold/2``, reopen at ``threshold``) — using it as the open point instead
    halves the documented threshold: with ``threshold_s=5`` a capture fired at
    2.5 s, i.e. on every pass of a loop whose legitimate work is 3 s, producing
    one capture AND one WARNING per pass forever (measured: 10 captures in 2 s
    against a simulated 3 s-per-pass loop). Hysteresis is closed at half and
    opened at the full threshold; the guard below is what enforces it on a
    first crossing.
    """
    if threshold_s is None:
        threshold_s = loop_block_sample_threshold_s()
    if not math.isfinite(threshold_s) or threshold_s <= 0:
        logger.info("#12477: loop-block sampling DISABLED (threshold=%s)",
                    threshold_s)
        return None
    ident = threading.get_ident() if loop_thread_ident is None else loop_thread_ident
    interval = poll_interval or LOOP_BLOCK_POLL_INTERVAL_S
    stop = stop_event or threading.Event()

    def _sample() -> None:
        in_episode = False
        #: age at which the NEXT capture is forced while the same episode runs
        #: (10x steps): a wedge that grows from 2s to 600s is not one event.
        next_capture_at = threshold_s
        while not stop.wait(interval):
            age = loop_heartbeat_age()
            if age is None:
                continue
            if age < threshold_s / 2.0:
                in_episode = False
                next_capture_at = threshold_s
                continue
            if not in_episode and age < threshold_s:
                # The hysteresis band, on the way UP: under the threshold is not
                # yet a block, even though it is above the close point.
                continue
            if in_episode and age < next_capture_at:
                continue
            in_episode = True
            next_capture_at = max(age * 10.0, threshold_s)
            try:
                record_loop_block(age_s=age, thread_ident=ident)
            except Exception:
                logger.warning("#12477: loop-block capture failed", exc_info=True)

    thread = threading.Thread(target=_sample, name="tortoise-loop-block-sampler",
                              daemon=True)
    thread.start()
    return thread


# ── #12477: the data plane's verdict, for the liveness listener ──────────
# The 9090 listener must not import `hosted_api` (circular, and it deliberately
# touches nothing but in-memory state), so the app REGISTERS a zero-I/O reader
# at startup instead. Unregistered is reported as such and is NOT a failure: a
# self-hosted lane with no such reader is not a broken deployment, and a check
# that is red for a wiring choice teaches operators to ignore it.
_DATAPLANE_VERDICT: Callable[[], dict] | None = None
#: #12477: the app's SERVED-REQUEST counter, also registered at startup. This is
#: #10892's instrument, not a loop gauge, and it is what keeps this check on the
#: right side of that issue's recorded OVERRIDES: "a gauge the loop itself writes
#: is not evidence the loop ran". A request the loop SERVED is that evidence, so
#: the wedge term below combines the missing tick with the missing SERVE rather
#: than trusting the tick alone.
_SERVED_PROGRESS: Callable[[], dict] | None = None


def set_served_progress_source(reader: Callable[[], dict] | None) -> None:
    """Register the app's served-request counter for the liveness verdict.

    ``reader()`` must be zero-I/O and must read ONLY a counter the app stamps
    when it actually SERVES a request — never a gauge a background task writes.
    It must return
    ``{"last_served_age_s": float|None, "served": int|None}``, and it must not
    block: the listener calls it while the app may be wedged.

    ⛔ THE OPTIONAL THIRD KEY IS THE ONE THE WEDGE TERM NEEDS (#12477 review
    round 11): ``"last_plane_serve_age_s": float|None`` — the age of the last
    DATA-PLANE request this process ANSWERED. ``last_served_age_s`` is written
    only by the ``/liveness`` handler, so its age measures who polls
    ``/liveness``; the only production poller is a ``*/5`` cron with ~15 min
    measured delivery, which is longer than ``LOOP_STALE_AFTER`` — so on the
    hosted box that datum is stale by default and one unauthenticated GET could
    hold the veto open. A reader that cannot supply it may omit the key; the
    term then falls back to ``last_served_age_s``, which is the documented
    behaviour for a lane whose app registers no plane seam.
    """
    global _SERVED_PROGRESS
    _SERVED_PROGRESS = reader


def served_progress() -> dict:
    """Read the registered served-request counter. Never raises, never blocks.

    ``{"registered": bool, "last_served_age_s": x|None, "served": n|None,
    "error": e|None}``. A raising reader reports ``registered: True`` with an
    ``error`` and ``last_served_age_s: None``: the caller treats "no measured
    progress" as UNEVIDENCED, never as health (the #4034 family).

    ⛔ THE AGE IS COERCED OR DISCARDED HERE, never forwarded verbatim. The reader
    is registered by the app, and the listener's caller compares the age against
    a bound — so a reader returning ``"12"``, ``nan`` or an object would raise
    inside ``do_GET`` and the liveness signal would answer NOTHING AT ALL (the
    #2850 dark-check class) or compare nonsense. A value that is not a usable
    number is reported as unmeasured, with the reason, exactly like a raising
    reader: un-evidenced is never health.
    """
    reader = _SERVED_PROGRESS
    if reader is None:
        return {"registered": False, "last_served_age_s": None,
                "last_plane_serve_age_s": None,
                "served": None, "error": None}
    try:
        result = reader()
    except Exception as exc:
        return {"registered": True, "last_served_age_s": None,
                "last_plane_serve_age_s": None,
                "served": None,
                "error": f"served reader raised: {type(exc).__name__}: {exc}"[:200]}
    if not isinstance(result, dict):
        return {"registered": True, "last_served_age_s": None,
                "last_plane_serve_age_s": None,
                "served": None,
                "error": "served reader returned a non-dict"}
    age, age_error = _coerce_age_s(result.get("last_served_age_s"))
    plane_age, plane_error = _coerce_age_s(result.get("last_plane_serve_age_s"))
    served = result.get("served")
    return {"registered": True, "last_served_age_s": age,
            "last_plane_serve_age_s": plane_age,
            "served": served if isinstance(served, int) and not isinstance(
                served, bool) else None,
            "error": age_error or plane_error or result.get("error")}


def _coerce_age_s(value) -> tuple[float | None, str | None]:
    """``(age, error)`` — a non-negative finite float, or unmeasured."""
    if value is None:
        return None, None
    try:
        age = float(value)
    except (TypeError, ValueError):
        return None, f"served age is not a number: {type(value).__name__}"
    if not math.isfinite(age) or age < 0:
        return None, f"served age is not a usable duration: {age!r}"
    return age, None


def _served_inside_window(age_s: float | None) -> bool:
    """Did a request get SERVED inside the wedge window? (#12477 round 11)

    ``None`` — no such serve has ever been measured — is NOT evidence of a
    serve: unmeasured is never health (#4034's family, the same rule
    ``_coerce_age_s`` enforces for the numeric half). The bound is
    ``LOOP_STALE_AFTER`` itself, because the term's question is "has anything
    been served since the tick that should have been there", and any other
    number would be a second, undocumented definition of the window.
    """
    return age_s is not None and float(age_s) <= LOOP_STALE_AFTER


def set_dataplane_verdict_source(reader: Callable[[], dict] | None) -> None:
    """Register the in-memory data-plane verdict reader (#12477).

    ``reader()`` must be synchronous, non-blocking and non-raising-by-contract;
    it is called on the liveness listener's own thread while the app may be
    wedged, so anything that touches a socket, a lock held by the app, or the
    event loop would turn the liveness signal into a second victim of the
    outage it exists to report. It must return
    ``{"state": "healthy"|"failed"|"unknown", ...}``.
    """
    global _DATAPLANE_VERDICT
    _DATAPLANE_VERDICT = reader


def dataplane_verdict() -> dict:
    """Read the registered data-plane verdict, fail-closed on a broken reader.

    ``{"state": "healthy"|"failed"|"unknown", "registered": bool,
    "detail": ..., "error": e|None}``. A raising reader is ``failed``: a verdict
    that cannot be read is not evidence of health (the #4034 family — an
    instrument that reports OK when it cannot see). Unregistered is ``unknown``
    and never a failure.
    """
    reader = _DATAPLANE_VERDICT
    if reader is None:
        return {"state": "unknown", "registered": False, "detail": None,
                "error": None}
    try:
        result = reader()
    except Exception as exc:
        return {"state": "failed", "registered": True, "detail": None,
                "error": f"verdict reader raised: {type(exc).__name__}: {exc}"[:200]}
    if not isinstance(result, dict):
        return {"state": "failed", "registered": True, "detail": None,
                "error": "verdict reader returned a non-dict"}
    state = result.get("state")
    if state not in ("healthy", "failed", "unknown"):
        return {"state": "failed", "registered": True, "detail": result,
                "error": f"unrecognised verdict state {state!r}"}
    return {"state": state, "registered": True,
            "detail": result.get("detail"), "error": result.get("error")}


# ── #2850 item 4: the DEDICATED liveness listener (own port) ─────────────
#
# Fixed interface contract: port 9090, bound 0.0.0.0, ``GET /healthz`` ->
# 200 (loop ticking AND no failed-dependency term) / 503 otherwise. A
# non-routing top-level Fly check points here, so the answer must NOT depend on
# the app's event loop: this is a plain ``ThreadingHTTPServer`` on its own daemon
# thread, in its own OS thread(s), touching nothing but in-memory state. It
# never uses ``asyncio.to_thread`` or the app's default executor, so it cannot
# be queued behind ~89 stalled DB calls the way /health was.
#
# ⚠ SIGNAL CONTRACT (#12477, superseding the round-3 "stale AND idle" rule):
# this is a NON-ROUTING top-level check. Fly's proxy ignores top-level checks
# when choosing where to route, so a red here cannot de-register the machine —
# it fails a deploy's health wait and appears in `flyctl checks list`. That is
# exactly what an honest health check may do, and it is why the previous
# conjunct (which reported 200 for a stale loop whenever ANY request was in
# flight) is gone: it reported GREEN through the two wedges it was built for
# (2026-11-02: 97 min wedged, 2/2 passing; 2026-11-13: tortoise#12477, 2/2
# passing over 30-45s timeouts on every data request). A wedged app holds an MCP
# SSE stream in flight, so `workload_idle` is false BY CONSTRUCTION during the
# wedge — the gate could only ever have been open. #10585 settled the reasoning
# one module over: a request in flight does not stop the loop ticking; only a
# BLOCKED loop does. A missing TICK is the evidence, and `workload_idle` remains
# in the payload as a diagnostic, not a veto.
#
# The dependency terms (a failed data-plane verdict, and a request the transport
# wait bound refused inside the recent window) are what close the OTHER half of
# tortoise#12477: the app was not merely wedged, it was REFUSING work, and
# nothing on the health surface said so.
#
# Deliberately NOT reusing ``serve_health``/``_Handler`` above: that handler
# is Bearer-auth-gated in prod mode (#7395) and a platform check cannot send
# a token; it also exposes /metrics, which does not belong on a liveness
# port. Extending it would require an auth bypass flag on the shared handler
# — a fail-open foot-gun next to #7395.
HEALTHZ_PORT = 9090
HEALTHZ_BIND = "0.0.0.0"
#: Socket timeout for one healthz request. ``BaseHTTPRequestHandler.timeout``
#: defaults to ``None`` (a client that completes the handshake and then sends
#: nothing holds a thread + fd FOREVER — slowloris against the one listener
#: that must survive overload). A liveness check is a few hundred bytes; 5s is
#: generous and still bounded.
HEALTHZ_HANDLER_TIMEOUT_S = 5.0
#: How long (TOTAL wall clock) a rejected socket is drained for before it is
#: closed, and the byte ceiling on that drain. Closing a socket that still has
#: the unread request in its receive queue makes the kernel send RST instead of
#: FIN, which can discard a reply that was already written — the round-2 review
#: observation (the first overload probe saw 503, every subsequent one saw
#: ``ConnectionResetError``). A bounded drain buys a clean close without
#: letting a trickle turn the drain itself into the slowloris it prevents.
HEALTHZ_REJECT_DRAIN_TIMEOUT_S = 0.2
HEALTHZ_REJECT_DRAIN_MAX_BYTES = 8192
#: Max concurrent healthz handler threads. The whole point of this listener is
#: that it keeps answering when the app is overloaded, so it must bound its own
#: work: a saturated listener answers 503 (the platform sees an unhealthy
#: machine) instead of spawning unbounded threads and dying.
HEALTHZ_MAX_THREADS = 8
#: Small accept backlog — keep the kernel queue short so overload is shed at
#: accept time instead of being buffered into an unbounded connection set.
HEALTHZ_REQUEST_QUEUE_SIZE = 5


def _drain_unread(sock, timeout: float, max_bytes: int) -> None:
    """Consume a bounded amount of an unread request so ``close`` sends FIN.

    Closing a socket that still has data in its receive queue makes the kernel
    send RST instead of FIN, which can discard a reply that was already written
    — the round-2 review failure (a 503 that the client saw as
    ``ConnectionResetError``). Draining first buys a clean close.

    Bounded on BOTH axes — total wall clock (``timeout``) and bytes
    (``max_bytes``) — so a client trickling one byte at a time cannot turn the
    drain into the slowloris it exists to avoid. Best-effort: every failure is
    swallowed and the caller still closes. ``socket.timeout`` is an ``OSError``
    subclass, so one except covers it.
    """
    deadline = time.monotonic() + timeout
    remaining = max_bytes
    while remaining > 0:
        left = deadline - time.monotonic()
        if left <= 0:
            return
        try:
            sock.settimeout(left)
            chunk = sock.recv(min(remaining, 1024))
        except OSError:
            return
        if not chunk:
            return
        remaining -= len(chunk)


def _drain_unread_now(sock, max_bytes: int) -> None:
    """Non-blocking drain of bytes ALREADY buffered — for the ACCEPT path.

    ``_drain_unread`` above WAITS (up to its timeout), which is fine on a
    handler thread but not on the accept loop (round-3 review P1: ~0.2s per
    rejected connection serialized accepts, capping the listener at ~5 conn/s
    and letting a flood starve the one endpoint that must never go dark).
    This variant flips the socket non-blocking, consumes only what is already
    in the receive queue, and returns immediately when the queue empties or
    ``max_bytes`` is reached — no wall-clock wait, ever. The kernel still sends
    FIN on the subsequent close because the queued request has been consumed,
    which is the RST this drain exists to prevent.

    Blocking mode is RESTORED before returning, so the caller
    (``_reject_overloaded``) leaves the socket in the mode it found it.
    ``BlockingIOError``/``InterruptedError`` mean "nothing more is queued right
    now" and stop the loop; any other ``OSError`` is swallowed (best-effort).
    """
    try:
        sock.setblocking(False)
    except OSError:
        return
    try:
        remaining = max_bytes
        while remaining > 0:
            try:
                chunk = sock.recv(min(remaining, 1024))
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
            if not chunk:
                break
            remaining -= len(chunk)
    finally:
        with contextlib.suppress(OSError):
            sock.setblocking(True)


class _HealthzHandler(BaseHTTPRequestHandler):
    """Liveness + dependency verdict: in-memory reads only, HTTP 200 or 503.

    #12477: two terms decide the verdict, both read from process memory:

    1. **The loop's own progress.** 503 when the heartbeat is stale — a missing
       TICK, not "a request is in flight" (#10585's reasoning, applied here).
       A busy loop still ticks; only a BLOCKED one stops.
    2. **The data plane.** 503 when the registered verdict reader reports
       ``failed``, or when the transport wait bound REFUSED a request inside the
       recent window (:func:`wait_bound_breach_window`). This is what makes the
       check honest about the state tortoise#12477 measured: `/health` answered
       ``ok`` and the platform reported ``2/2 checks passing`` while every data
       request was refused or timed out.

    It is a TOP-LEVEL Fly check (fly.toml ``[checks.loop_liveness]``), so a red
    result fails a deploy's health wait and appears in ``flyctl checks list``;
    it cannot de-register the machine — the proxy ignores top-level checks for
    routing, and the routing check is the TCP one.

    Hardened because this port is unauthenticated and must never become the
    way the machine is exhausted (review P1/P2):
      * ``timeout`` bounds a single recv of a slow/partial request, AND a total
        deadline (see ``setup``) bounds the WHOLE request — the per-recv
        timeout alone cannot stop a client trickling one byte at a time
        (review round 2);
      * ``protocol_version = HTTP/1.1`` + ``Connection: close`` on every reply
        (no keep-alive thread pinning);
      * request bodies are rejected unread — a liveness GET has none;
      * the version banner is a fixed product string, not
        ``BaseHTTP/0.6 Python/<exact version>``, so an unauthenticated endpoint
        discloses nothing about the interpreter.
    """

    # #2850 review P2: do not advertise the Python interpreter version.
    server_version = "tortoise-healthz"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    #: PER-RECV socket timeout (slow/partial request).
    timeout = HEALTHZ_HANDLER_TIMEOUT_S
    #: TOTAL deadline for one connection (round-2 review). ``timeout`` above is
    #: applied to each ``recv``, so a client trickling one byte at a time never
    #: trips it and pins a handler thread forever. This is the whole-request
    #: bound enforced by ``setup``.
    total_timeout = HEALTHZ_HANDLER_TIMEOUT_S

    def setup(self):
        super().setup()
        # Review round 2: ``timeout`` above is a PER-RECV timeout, so a client
        # that sends one byte every few seconds never trips it and holds a
        # handler thread FOREVER. With ``HEALTHZ_MAX_THREADS=8`` a trickle can
        # pin every slot permanently and make the liveness signal go dark — the
        # worst possible outcome for the one endpoint that must never go dark.
        # Enforce a TOTAL deadline instead: a one-shot timer shuts the socket
        # down, which unblocks the reader and lets the handler (and its slot)
        # exit. ``finish`` always cancels it. The timer inherits this handler
        # thread's daemon flag, so it can never keep the process alive.
        timer = threading.Timer(self.total_timeout, self._expire_connection)
        timer.daemon = True
        self._deadline_timer = timer
        timer.start()

    def _expire_connection(self) -> None:
        """Total-deadline enforcement: unblock the handler so it can exit."""
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    def finish(self) -> None:
        timer = getattr(self, "_deadline_timer", None)
        if timer is not None:
            timer.cancel()
        with contextlib.suppress(OSError):
            super().finish()

    def handle_one_request(self) -> None:
        # A client cut off by the TOTAL deadline (``setup``) can have its 4xx
        # reply land on a socket that is already shut down. That is a normal
        # outcome of shedding an abusive connection, not a server error, and
        # ``socketserver`` would otherwise print a traceback for it — same
        # policy as ``_send``. Suppress only socket-teardown errors, never a
        # bare OSError.
        with contextlib.suppress(BrokenPipeError, ConnectionResetError,
                                 ConnectionAbortedError):
            super().handle_one_request()

    def _send(self, status: int, payload: dict) -> None:
        # ⛔ ``default=str`` (#12477 review round 15): the payload carries values
        # this module does not own — most recently the data-plane reader's whole
        # ``detail`` dict — and an unserialisable one made `json.dumps` raise
        # INSIDE `_send`, so the listener answered NOTHING (`RemoteDisconnected`)
        # instead of a legible 503. That is the one outcome this class exists to
        # prevent, one layer below the guard that was moved inward for it. A
        # coerced value is a worse diagnostic than the object, and a far better
        # answer than no response at all.
        body = json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        # A check that gave up and disconnected mid-reply is normal; it must
        # not print a traceback from the server's handler thread.
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            self.wfile.write(body)

    def _has_body(self) -> bool:
        """True when the request carries (or ambiguously frames) a body."""
        if self.headers.get("Transfer-Encoding"):
            return True
        try:
            return int(self.headers.get("Content-Length") or 0) > 0
        except (TypeError, ValueError):
            return True

    def do_GET(self):
        if self._has_body():
            # Never read the body: reading an attacker-sized body is the
            # resource the listener must not spend. Close instead.
            self._send(413, {"status": "body-not-allowed"})
            # Deliver the 413 cleanly: a bounded drain (never the whole body)
            # is what stops the close from becoming an RST that eats the
            # reply. See HEALTHZ_REJECT_DRAIN_*.
            _drain_unread(self.connection, HEALTHZ_REJECT_DRAIN_TIMEOUT_S,
                          HEALTHZ_REJECT_DRAIN_MAX_BYTES)
            return
        if self.path.split("?", 1)[0] != "/healthz":
            self._send(404, {"status": "not-found"})
            return
        # ⛔ THE HEARTBEAT READ IS INSIDE THE GUARD TOO (round 10). It used to sit
        # above it, and a raise there produced NO HTTP RESPONSE AT ALL — the
        # docstring's "always answers" contract broken in its worst direction:
        # measured `loop_heartbeat_info` raising -> `RemoteDisconnected: Remote end
        # closed connection without response`, while the same raise one line lower
        # gave the legible `503 verdict-unreadable`. `info` is PRE-SEEDED with the
        # UNMEASURED shape (round 12), because the raise that drops it is most
        # likely `loop_heartbeat_info` itself — leaving `**info` empty on exactly
        # the response where an operator needs those diagnostics, which is the
        # opposite of the rule the degraded arm states.
        info: dict = {
            "loop_age_ms": None,
            "loop_ticks": None,
            "loop_stale": None,
            "loop_lag_max_ms": None,
            "loop_lag_p99_ms": None,
            "loop_lag_samples": None,
        }
        # ── #12477: the verdict is STALE **OR** A FAILED DEPENDENCY. ────────
        #
        # The `stale AND idle` conjunct this replaces could not see the wedge it
        # exists for. #10585 already recorded why, one file over: "a request in
        # flight does NOT stop the loop ticking — it awaits, releasing the loop;
        # only a BLOCKED loop stops it. So 'in flight' is not evidence of
        # progress. A TICK is." A wedged app keeps an MCP SSE stream counted in
        # flight, so `workload_idle` is FALSE by construction DURING the wedge —
        # measured 2026-11-02 (97 min wedged, `2/2 checks passing`) and again
        # 2026-11-13 (tortoise#12477, `2/2 checks passing` over 30–45s timeouts
        # on every data request). The conjunct therefore made the one state the
        # check exists to report the one state it could not report.
        #
        # The de-registration fear that motivated the conjunct does not apply to
        # THIS listener: the Fly check pointing here is a TOP-LEVEL check, and
        # the proxy ignores top-level checks for routing (fly.toml says so at
        # both sites). A red here fails the deploy health WAIT and shows in
        # `flyctl checks list`; it cannot take the machine out of service. The
        # routing check is the TCP one, which never rides this predicate.
        #
        # `workload_idle` stays in the payload as the DIAGNOSTIC it always was;
        # it just no longer vetoes the verdict.
        # ⛔ EVERY read below is inside ONE guard, and a failure answers 503
        # rather than escaping: this listener's whole contract is that it always
        # answers (#2850), and an exception raised between ``info`` and ``_send``
        # produces no HTTP response at all — a liveness signal that goes DARK.
        # Fail-CLOSED on a broken read, because a verdict nobody can compute is
        # not evidence of health (#4034).
        try:
            info = loop_heartbeat_info()
            stale = bool(info["loop_stale"])
            idle = workload_is_idle()
            plane = dataplane_verdict()
            recent = wait_bound_breach_window()
            served = served_progress()
            episodes = loop_block_report()["episodes"]
            recent_refusing = recent.get("refusing")
            recent_error = recent.get("error")
            control_refusing = recent.get("control_refusing")
        except Exception as exc:
            # SAME SHAPE as the success arm (round 5): an operator or dashboard
            # reading `recent_breaches.share` — the field added so exactly this
            # degraded case is diagnosable — must not get a `KeyError` on the one
            # response where it matters. Every diagnostic is present and reported
            # as unmeasured, never omitted (the #3253 rule).
            reason = f"{type(exc).__name__}: {exc}"[:200]
            self._send(503, {
                "status": "unhealthy",
                "reasons": ["verdict-unreadable"],
                "workload_idle": None,
                "loop_block_episodes": None,
                "dataplane": {"state": "unknown", "registered": None,
                              "detail": None,
                              "error": "verdict-unreadable"},
                "served": {"registered": None, "last_served_age_s": None,
                           "last_plane_serve_age_s": None,
                           "served": None, "error": "verdict-unreadable"},
                "recent_breaches": _wait_bound_error(
                    f"verdict-unreadable: {type(exc).__name__}", window=None),
                "error": reason,
                **info})
            return
        # A recent breach is a request the product REFUSED moments ago; the
        # verdict's own contract is "the door is refusing", so it fails here.
        # ⛔ ``None`` IS folded in, and the direction is deliberate: ``None``
        # means the WINDOW COULD NOT BE READ. Reading it as "no refusals" would
        # be reading an unmeasurable channel as evidence of health on the one
        # term that exists to detect this failure class, so on the liveness
        # verdict an unreadable window is a RED (the #3253/#4034 rule; measured
        # shape: a listener answering 200 with `recent_breaches: {total: null}`).
        # ``/health`` reports the same ``None`` and does NOT turn its ``status``
        # red — a deploy gate may say "not now", a health page may not.
        # ⛔ ``None`` IS TWO DIFFERENT FACTS and they must not be collapsed:
        #   * an UNREADABLE window (``error`` set) — the #3253 rule applies, so
        #     the liveness verdict is fail-closed: a channel the instrument cannot
        #     read is not evidence of health;
        #   * a window with NOTHING TO DECIDE (no traffic to divide by, a sample
        #     under the floor, or the term disabled) — an idle plane refuses
        #     nobody, and pricing that as a failure would red every quiet box and
        #     fail every deploy.
        refusing = (bool(recent_error) if recent_refusing is None
                    else bool(recent_refusing))
        plane_failed = plane.get("state") == "failed"
        # A refused NO-I/O poll is its own failure (#12477 round 5) — and an
        # UNREADABLE window is fail-closed here too (round 4's decision).
        control_red = bool(control_refusing) or (
            control_refusing is None and bool(recent_error))
        # ── THE WEDGE TERM (and the #10892 decision it must respect) ────────
        # #10892 recorded, as an OVERRIDES decision, that a liveness answer must
        # not be built on a gauge the loop itself writes ("a gauge the loop
        # itself writes is not evidence the loop ran"), and that the `stale AND
        # idle` predicate on THIS listener "cannot fail on the outage it exists
        # for". Both halves are honoured here:
        #   * the tick alone is NOT enough — it must be joined by the absence of
        #     a SERVE (#10892's own instrument, `served_progress()`) whenever the
        #     app registers one; and
        #   * the idle VETO is gone (the conjunct #10892 names as broken).
        # `workload_idle` is read for a different purpose now: as the DEMAND
        # term. "Something is waiting to be served, nothing has been served for
        # longer than any on-loop operation takes, and the loop has not ticked"
        # is a wedge; any one of those alone is not.
        #
        # When no served-progress reader is registered (a self-hosted lane, a
        # test), the tick + demand pair is all the evidence available and the
        # pre-existing #2850 contract applies unchanged — so this is never a
        # WEAKER check than the one it replaced.
        served_age = served.get("last_served_age_s")
        # ⛔ THE PLANE-SERVE AGE IS THE ONE THAT ANSWERS THE DOCUMENTED QUESTION
        # (#12477 review round 11). `last_served_age_s` is the `/liveness`
        # handler's own clock, i.e. WHO POLLS `/liveness` — one `*/5` cron with
        # ~15 min measured delivery, so it is stale by default on the hosted box
        # and a single unauthenticated GET could keep it fresh. The plane age is
        # "this process ANSWERED a data-plane request", stamped at the same seam
        # that decides the refusal share, so it moves only when the product
        # actually served something.
        plane_age = served.get("last_plane_serve_age_s")
        demand = not idle
        # ⛔ EITHER datum defeats "nothing was served" — and that is deliberate,
        # not a fallback chain (#12477 review round 12). Both are ages of a
        # request the app ANSWERED, so both prove the loop RAN: the plane stamp
        # moves on real traffic, the `/liveness` stamp only when something polls
        # it (one `*/5` cron in production, so it is usually stale — which is why
        # it cannot be the PRIMARY datum). Reading them as "whichever is fresher"
        # is honest in both directions: a fresh plane serve keeps a busy box
        # green, and a fresh `/liveness` answer is likewise evidence the loop is
        # not blocked — during a real wedge NEITHER can be stamped, because the
        # handler cannot run. A reader that supplies only `last_served_age_s`
        # (a lane with no plane seam) is therefore already covered by this line.
        no_serve = not (_served_inside_window(plane_age)
                        or _served_inside_window(served_age))
        if served.get("registered") is not True:
            # No served-progress reader (self-host, tests): the tick is the only
            # progress evidence available, so the pre-existing #2850 contract
            # applies unchanged. This branch is why the change can only ever
            # make the check STRICTER, never weaker, on a lane that has one.
            wedged = bool(stale)
        else:
            # ⛔ A DEAD TICKER IS NOT A WEDGE (#2850's own recorded ruling, two
            # functions up: "a dead ticker must not be mistaken for a wedge" —
            # which is exactly why `heartbeat_task_is_dead()` disarms the hard
            # exit). Without this guard the 9090 arm was the ONE consumer that
            # ignored it, so a ticker that died while the loop kept serving
            # pinned `/healthz` at 503 forever — failing every deploy with no
            # in-process recovery, since the restart path declines to act on a
            # dead ticker by design. The payload still REPORTS the staleness, and
            # the other two terms (plane + refusals) do not depend on the tick.
            wedged = bool(stale and demand and no_serve
                          and not heartbeat_task_is_dead())
        failing = bool(wedged or plane_failed or refusing or control_red)
        reasons = []
        if wedged:
            # distinct labels, because the evidence is distinct: with a served
            # reader we saw a missing SERVE, without one we only saw a missing
            # tick (#2850's original contract).
            reasons.append("loop-not-serving" if served.get("registered") is True
                           else "loop-stale")
        if plane_failed:
            reasons.append("data-plane-failed")
        if control_red:
            reasons.append("control-refused")
        if refusing:
            reasons.append("requests-refused")
        self._send(503 if failing else 200,
                   {"status": ("ok" if not failing
                              else "stale" if (wedged and not (plane_failed
                                                               or refusing
                                                               or control_red))
                              else "unhealthy"),
                    "reasons": reasons,
                    "workload_idle": idle,
                    "loop_block_episodes": episodes,
                    "dataplane": plane,
                    "served": served,
                    "recent_breaches": recent,
                    **info})

    def _method_not_allowed(self):
        self._send(405, {"status": "method-not-allowed", "allow": "GET"})

    do_POST = _method_not_allowed
    do_PUT = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_OPTIONS = _method_not_allowed

    def log_message(self, *args):
        pass  # silence per-request logs (Fly polls this every few seconds)


class _HealthzServer(ThreadingHTTPServer):
    """``ThreadingHTTPServer`` that does not do a DNS lookup while binding.

    #2850: ``HTTPServer.server_bind`` calls ``socket.getfqdn(host)`` to fill
    ``server_name``. For ``0.0.0.0`` that is a reverse-DNS round trip with no
    PTR record to find: **measured at 5.0 s** on a macOS dev box, and it runs
    on the EVENT LOOP because ``start_health_listener`` is called from the
    lifespan. That is exactly the blocking-startup hazard this issue removes —
    do not reintroduce it in the bind path of its own fix. ``server_name`` only
    ever feeds the ``Server:`` response header, which a liveness probe never
    reads, so take the bind address verbatim instead.
    """

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = HEALTHZ_REQUEST_QUEUE_SIZE

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # Bound the handler fleet (review P1): ThreadingHTTPServer spawns one
        # OS thread per connection with no ceiling, and this listener is the
        # unauthenticated one that must survive overload. Shedding load with a
        # 503 is honest and keeps the accept loop alive; unbounded threads is
        # how the last-resort liveness port becomes the outage.
        self._slots = threading.BoundedSemaphore(HEALTHZ_MAX_THREADS)

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            self._reject_overloaded(request)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            # The thread never started / never reached
            # process_request_thread's finally — return the slot here or the
            # listener bleeds capacity.
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    @staticmethod
    def _reject_overloaded(request) -> None:
        """Answer 503 directly on the accepted socket (no thread spawned).

        Runs ON THE ACCEPT LOOP, so it must never WAIT on the client in
        either direction (round-3 review P1):
          * the whole reject runs with the socket NON-BLOCKING — a client
            advertising a closed receive window can no longer pin the accept
            loop for the old 5s send timeout;
          * the unread request is drained with ``_drain_unread_now``, which
            consumes only bytes ALREADY in the receive queue and returns at
            zero wall-clock cost. A drain that *waits* (the old
            ``_drain_unread``, 0.2s) cost ~0.2s of accept time per rejected
            connection, capping the listener at ~5 conn/s: a
            ``request_queue_size`` of 5 stays full, further SYNs drop, and an
            unauthenticated flood starves the one endpoint that must never go
            dark — strictly worse than the RST it replaced.
        """
        body = b'{"status":"overloaded"}'
        response = (
            b"HTTP/1.1 503 Service Unavailable\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n"
            b"Retry-After: 1\r\n\r\n" + body
        )
        try:
            request.setblocking(False)
        except OSError:
            return
        # Non-blocking: a full send buffer (zero-window client) raises
        # BlockingIOError instead of blocking — best-effort delivery is the
        # right trade for keeping the accept path free.
        with contextlib.suppress(OSError):
            request.sendall(response)
        # Drain what is already queued (non-blocking) so the caller's close
        # sends FIN rather than RST, which would discard the 503 we just
        # wrote (review round 2). This restores blocking mode before
        # returning.
        _drain_unread_now(request, HEALTHZ_REJECT_DRAIN_MAX_BYTES)


_HEALTHZ_LOCK = threading.Lock()
_HEALTHZ_SERVERS: dict[tuple[str, int], ThreadingHTTPServer] = {}


def _healthz_port_from_env() -> int:
    """``TORTOISE_HEALTHZ_PORT`` or the 9090 contract, NEVER raising.

    Review P2: the previous inline ``int(os.environ.get(...) or HEALTHZ_PORT)``
    ran BEFORE the try in ``start_health_listener`` and the try only caught
    ``OSError`` — so ``TORTOISE_HEALTHZ_PORT=http`` raised ``ValueError`` and
    ``-1``/``70000`` raised ``OverflowError``, neither of which is an OSError,
    and both escaped the UNGUARDED ``_start_liveness`` call and aborted
    ``lifespan.startup()``. A one-character typo crash-looped the machine at
    boot. Parse defensively here and fall back to the contract with a loud log.
    """
    raw = os.environ.get("TORTOISE_HEALTHZ_PORT")
    if raw is None or not str(raw).strip():
        return HEALTHZ_PORT
    try:
        port = int(str(raw).strip())
    except (TypeError, ValueError):
        logger.error("TORTOISE_HEALTHZ_PORT=%r is not an integer — using the "
                     "default %d", raw, HEALTHZ_PORT)
        return HEALTHZ_PORT
    if not (0 <= port <= 65535):
        logger.error("TORTOISE_HEALTHZ_PORT=%r is outside 0-65535 — using "
                     "the default %d", raw, HEALTHZ_PORT)
        return HEALTHZ_PORT
    return port


def _healthz_required() -> bool:
    """Truthy spellings of ``TORTOISE_HEALTHZ_REQUIRED`` (review P2).

    The previous exact ``== "1"`` match made ``true``/``yes``/``on`` silently
    do nothing — a deploy-time contract believed to be enforced and not.
    #4097: resolved through the declared truthy contract.
    """
    return is_truthy(os.environ.get("TORTOISE_HEALTHZ_REQUIRED"))


def resolve_healthz_target(port: int | None = None, bind: str | None = None,
                           ) -> tuple[str, int]:
    """Resolve the listener's ``(bind, port)`` from args > env > contract.

    Defaults are the FIXED deployment contract: ``0.0.0.0`` on port ``9090``
    (a non-routing top-level Fly check points at it). Split out from
    ``start_health_listener`` so the contract is assertable without binding.

    Never raises for a bad port — an env typo must degrade to the default with
    an ERROR log, not abort boot (see ``_healthz_port_from_env``).
    """
    if port is None:
        port = _healthz_port_from_env()
    elif not isinstance(port, int) or not (0 <= port <= 65535):
        logger.error("invalid healthz port %r — using the default %d",
                     port, HEALTHZ_PORT)
        port = HEALTHZ_PORT
    if bind is None:
        bind = os.environ.get("TORTOISE_HEALTHZ_BIND") or HEALTHZ_BIND
    return bind, port


def start_health_listener(port: int | None = None, bind: str | None = None,
                          ) -> ThreadingHTTPServer | None:
    """Bind + serve ``/healthz`` on its own port/thread (idempotent).

    Defaults come from ``TORTOISE_HEALTHZ_PORT`` (9090) and
    ``TORTOISE_HEALTHZ_BIND`` (0.0.0.0) so the port is a deployment
    contract, overridable for tests and self-host.

    Idempotent per (bind, port): the listener is process-lifetime, and the
    app lifespan can run more than once in one process (TestClient reuse,
    in-process reload), which must not rebind or leak servers.

    Returns the server, or ``None`` when the bind failed. A bind failure is
    logged at ERROR and does not abort startup: the process still serves, and
    the platform check on the missing port fails LOUDLY at the platform
    layer rather than silently. Set ``TORTOISE_HEALTHZ_REQUIRED=1`` to make it
    fatal instead (deploy-time contract enforcement).
    """
    bind, port = resolve_healthz_target(port, bind)
    key = (bind, port)
    with _HEALTHZ_LOCK:
        existing = _HEALTHZ_SERVERS.get(key)
        if existing is not None:
            return existing
        try:
            server = _HealthzServer((bind, port), _HealthzHandler)
        except (OSError, OverflowError, ValueError) as exc:
            msg = (f"#2850: could not bind the dedicated liveness listener on "
                   f"{bind}:{port} — {exc}")
            if _healthz_required():
                raise RuntimeError(msg) from exc
            logger.error("%s (the platform liveness check on that port will fail)", msg)
            return None
        threading.Thread(target=lambda: server.serve_forever(poll_interval=0.1),
                         name="tortoise-healthz", daemon=True).start()
        # Key on the REQUESTED port (so a repeat call is a no-op) AND on the
        # resolved one: with port=0 (tests) the OS picks the port, and a
        # caller that learned the real port must not trigger a second bind.
        _HEALTHZ_SERVERS[key] = server
        _HEALTHZ_SERVERS[(bind, server.server_address[1])] = server
        logger.info("#2850: dedicated liveness listener on http://%s:%d/healthz",
                    bind, port)
        return server


def stop_health_listener(server: ThreadingHTTPServer | None = None) -> None:
    """Test/lifecycle seam: stop one listener (or every listener) and drop it."""
    with _HEALTHZ_LOCK:
        items = list(_HEALTHZ_SERVERS.items())
        if server is None:
            _HEALTHZ_SERVERS.clear()
        else:
            for k, srv in items:
                if srv is server:
                    del _HEALTHZ_SERVERS[k]
    targets = list({id(s): s for _, s in items}.values()) if server is None else [server]
    for srv in targets:
        with contextlib.suppress(Exception):  # best-effort teardown
            srv.shutdown()
            srv.server_close()


# ── #2850 item 5: loop-stall watchdog (opt-in, default OFF) ───────────────
#
# DEFAULT: DISABLED. The in-process self-kill is OPT-IN via
# ``TORTOISE_LOOP_STALL_EXIT_S``; the default behaviour is to PUBLISH the
# stall signal (the /healthz 503) and NOT exit.
#
# WHY the default flipped (review P0). The pre-review default (30s, exit on
# the first stale poll) would have caused the very outage it was meant to
# prevent, because at the time this app ran UNBOUNDED synchronous work on the
# event loop: ``_capture_session_impl`` (hosted_api) called the LLM extractor
# inline — not awaited, not offloaded — with HTTP timeouts of 60s (models.py
# urlopen(timeout=60); model_adapters httpx timeout=(10, 60)) and several
# stages back to back, and the same handler ran a per-turn loop of synchronous
# ``proj.g.query()`` calls. ONE authenticated request (free-tier signup is
# open) could therefore stall the loop for 60-180s+, and a heartbeat-age
# self-kill would ``os._exit`` the process mid-request, killing every other
# tenant's in-flight work — repeatedly, in a restart loop. That converts
# transient provider slowness into a total outage.
#
# CORRECTION (#10585 review P2) — that work is no longer ON the loop, so do not
# size a knob against it. Everything named above now runs on the capture pool
# by the #3060 invariant: the window write + its scrub
# (``hosted_api._write_session_and_turns``, #3551), the turn embeddings
# (#4194), the tenant vocabulary compile (#3086), and BOTH extraction lanes
# (``_run_capture_bounded`` -> ``_submit_off_loop``: M2 at the
# ``sdk._extract_session_llm`` call, v2 at ``sdk._extract_session_v2``). The
# window is capped at ``quota.MAX_SESSION_TURNS = 500`` (refused above it at
# the top of ``_capture_session_impl``), not by ``SessionRequest.conversation``'s
# ``max_length`` — and the per-turn queries the old text named are off the loop
# too. What remains on the loop is graph I/O, bounded by its own socket
# timeouts (see the HARD ceiling's derivation below).
# The default stays OFF for the reason that SURVIVES: the idle gate is TRUE by
# construction for the wedge it was built for (CONTRACT OF THE IDLE GATE,
# below), and the hard ceiling below is the answer to that — as an opt-in
# operator escape hatch, not as the shipped default.
#
# The correct split, therefore:
#   * the /healthz signal (above) is the DETECTOR — it publishes staleness;
#   * destructive action belongs OUT OF PROCESS (PR #3064's external watchdog,
#     which is not stuck behind the same loop and can be given a real budget);
#   * the in-process self-kill exists only as an operator escape hatch, and on
#     the SOFT path (``TORTOISE_LOOP_STALL_EXIT_S``) it demands (a) N
#     CONSECUTIVE stale windows (hysteresis), (b) an IDLE WORKLOAD — never "the
#     loop is busy serving a request" — and (c) TWO recorded heartbeat ticks,
#     at least one of them REAL (``LOOP_STALL_EXIT_MIN_TICKS``), so a slow boot
#     is never mistaken for a wedge. See ``start_stall_watchdog``.
#     (c) is stated that way on purpose (#10585 review P3): the first of the
#     two is the SYNTHETIC tick ``hosted_api._start_liveness`` records on the
#     loop, so ``ticks >= 2`` means ONE real tick — which is what the
#     constant's own comment and ``start_stall_watchdog``'s docstring say.
#     The HARD ceiling (``TORTOISE_LOOP_STALL_HARD_EXIT_S``, defined below) is a
#     DIFFERENT mechanism and does NOT inherit those conditions (review P2: this
#     block, the contract an operator reads before arming a process-killing
#     knob, still described the pre-ceiling behaviour): it IGNORES the in-flight
#     gauge by design — that bypass IS the fix, because the gauge is true by
#     construction during the outage it guards — needs no hysteresis, and
#     reduces (c) to ONE recorded tick. It keeps only the dead-TICKER disarm (a
#     dead heartbeat task is not a wedge), and past its age it depends on the
#     deployment's restart policy to complete the recovery. Like its sibling it
#     ships DISABLED; the HOSTED deployment arms it in ``fly.toml``.
#
# CONTRACT OF THE IDLE GATE (round-2 review P2) — read before enabling. The
# gate is fed by an ASGI in-flight gauge that is incremented for the WHOLE
# lifetime of a request, and an ASGI call does not return until the response
# has finished. This app serves a LONG-LIVED SSE stream on the canonical MCP
# endpoint (``GET /mcp`` with ``Accept: text/event-stream`` via
# mcp/server/streamable_http.py + sse_starlette), so ANY connected MCP client
# pins the gauge >= 1 for as long as it stays connected — the idle predicate
# may then NEVER become true and self-kill never fires. Two consequences to
# state plainly rather than discover later:
#   * the gate ERRORS TOWARD NOT KILLING, so this is a contract/honesty
#     problem, not a safety one; but
#   * the wedge this escape hatch targets (thousands of synchronous on-loop
#     queries from one request) is ITSELF an in-flight request, so the gate
#     VETOES it by construction.
# The SOFT in-process self-kill therefore cannot be relied on as wedge detection
# at all — it is a backstop for the IDLE shape only. The mechanism that actually
# handles a wedge out of process is the OUT-OF-BAND watchdog (PR #3064), which is
# not stuck behind the same loop and does not share this gauge. Enabling
# ``TORTOISE_LOOP_STALL_EXIT_S`` buys a GC-pause/hard-hang backstop for the
# no-MCP-client case ONLY. In-process wedge detection IS now relied on, though:
# the HARD ceiling below (``TORTOISE_LOOP_STALL_HARD_EXIT_S``) does not share
# this gate or this failure mode — a request in flight does not stop the loop
# ticking, so a MISSING TICK is the evidence of a wedge — and that ceiling is
# what ``fly.toml`` arms in the hosted deployment.
# A safe refinement (NOT implemented here — premature optimisation of a path
# that is off by default) would be to exclude streaming responses from the
# gauge: the SSE response's ``http.response.start`` fires once at stream open,
# so a gauge release could be driven by a wrapper that ties the in-flight
# window to the request BODY/route work rather than to connection close. That
# needs its own design + tests; do not bolt it on.
#
# The DURABLE fix is offloading those synchronous calls off the loop; until
# that lands, any age-only kill is unsafe.
#
#   * ``TORTOISE_LOOP_STALL_EXIT_S=0`` (or unset) disables the self-kill, which
#     is the shipped default. A NEGATIVE value also disables it, but logs at
#     WARNING because it is indistinguishable from a typo. A NON-FINITE value
#     (``nan``/``inf``) also disables it, but logs at ERROR — ``float()``
#     accepts both and a ``nan`` threshold would otherwise arm a killer that
#     restart-loops a healthy process (round-2 review P2).
#   * when enabled, the threshold is clamped UP to
#     ``max(LOOP_STALL_EXIT_FLOOR_S, 2 * LOOP_STALE_AFTER)`` so the process can
#     never die before /healthz has had a chance to report.
#   * ``os._exit`` rather than a graceful shutdown: a wedged interpreter must
#     not be given the chance to run atexit/finalizers that may themselves
#     block. Non-zero status is what makes the platform restart the machine.
LOOP_STALL_EXIT_S = 0.0            # 0 == self-kill DISABLED (the default)
LOOP_STALL_EXIT_FLOOR_S = 120.0    # lower bound on an ENABLED threshold
LOOP_STALL_EXIT_WINDOWS = 3        # consecutive stale polls required to exit
LOOP_STALL_EXIT_MIN_TICKS = 2      # at least one REAL heartbeat tick before judging
#: (the HARD ceiling is exempt: past it, a startup wedge must still be replaced)

#: HARD CEILING — the in-flight gauge CANNOT veto this one. 0 == disabled.
#:
#: WHY THIS EXISTS (measured 2026-11-02, tortoise-y4mjjq). The idle gate above
#: is correct for "don't kill a merely BUSY loop", but `workload_in_flight`
#: stays > 0 for the whole ASGI lifetime of an SSE stream on ``GET /mcp``, and
#: the fleet's MCP clients hold those open continuously. So the gate is TRUE
#: BY CONSTRUCTION for the very wedge it guards: measured on the live machine,
#: ``loop_age_ms: 275117`` / ``loop_lag_max_ms: 696164`` (11.6 min) with
#: ``workload_idle: false`` — the loop-stall self-kill could never fire, and
#: Fly does not replace a hung process (its docs: a failing check "does NOT
#: automatically restart or stop a Machine"; restart policies apply only when
#: the main process EXITS). Result: a silent, permanent outage — 97 minutes
#: with the machine reporting ``2/2 checks passing``.
#:
#: The gate conflates two different questions. A request in flight does NOT
#: stop the loop ticking (it awaits, releasing the loop); only a BLOCKED loop
#: stops it. So 'in flight' is not evidence of progress — a TICK is. Past this
#: ceiling the loop has produced no tick for longer than any legitimate
#: synchronous on-loop request can run, so the in-flight request is not
#: progressing either: it is the wedge. Killing there is bounded and
#: recoverable (the platform replaces the process); NOT killing is unbounded
#: and silent.
#:
#: DERIVED, not asserted (review P2). The ceiling must sit above the longest
#: BOUNDED operation that can run ON the loop. #10585 review P2: the first
#: version of this derivation named the synchronous LLM call as that
#: operation. It is NOT one — no model call runs on the loop on the hosted
#: capture path: both extraction lanes are submitted through
#: ``_run_capture_bounded`` (``_submit_off_loop`` -> ``_CAPTURE_EXECUTOR``) by
#: the #3060 invariant, as are the turn write, its embeddings and the tenant
#: vocabulary compile. So the LLM bounds do NOT size this ceiling for the
#: deployment that arms it; they are stated for a SELF-HOSTER that drives the
#: SDK synchronously on its own loop (the SDK itself has no loop), which is
#: the only shape they apply to:
#:   * 60s — ``OpenAICompatModel(timeout: int = 60)`` (``tortoise/models.py``),
#:     issued by ``urlopen(req, timeout=self.timeout)``, plus
#:     ``httpx timeout=(10, 60)`` (``tortoise/model_adapters.py``).
#:   * 300s — ``OllamaModel(timeout: int = 300)`` (``tortoise/models.py``),
#:     issued by the same ``urlopen``. Not reachable from the hosted loop (its
#:     callers are ``ingest.py`` and ``session_indexer.py``, which passes
#:     ``timeout=30``), but a self-hoster that runs ingest synchronously on the
#:     loop owns this lane, and this constant is not hosted-only.
#: What actually blocks THIS app's loop is graph I/O issued from async
#: handlers, and each operation carries its own socket timeout:
#: ``projection._socket_timeouts`` defaults to 2s connect / 10s read and
#: clamps the read at ``projection._DB_TIMEOUT_MAX_S`` = 60s, and the embedded
#: lane adds ONE retry (``projection._EMBEDDED_RETRY_COUNT``), so the worst
#: single on-loop operation is ~2 x 60s = 120s at the operator maximum and
#: ~2 x 10s = 20s at the defaults (both before the retry backoff).
#: 600s is therefore conservative BY CONSTRUCTION:
#:   * 5x the worst bounded on-loop operation at the operator-maximum socket
#:     timeout (120s), and 30x it at the defaults (20s);
#:   * 3.3x the enabled-threshold floor (``_loop_stall_floor_s`` = max(120s,
#:     2 * LOOP_STALE_AFTER) = 180s) and 6.7x LOOP_STALE_AFTER itself, which is
#:     where /healthz already declares the loop stale;
#:   * 68x the observed p99 loop lag (8.8s) on the live machine.
#: It is NOT above an unbounded model call: ``_scaled_deadline(600, max_tokens)``
#: is ~819s at a 16K budget (``tortoise/extractor_v2.py``). That path is OFF
#: the loop by the #3060 invariant (``_capture_session_impl``), so it cannot
#: provide the tick-blocking bound either — but it is the reason this is a
#: ceiling on the LOOP, not a general "operation is slow" timeout.
#: The measured wedge exceeded 600s (696s max lag) within minutes, so it binds.
#:
#: DISABLED BY DEFAULT (``0``), preserving the shipped "no destructive action in
#: process unless an operator asks for one" contract. The HOSTED deployment
#: arms it at 600s in ``fly.toml`` ``[env]`` — a deployment-configuration
#: decision, so the product default is unchanged and a self-hoster opts in.
LOOP_STALL_HARD_EXIT_S = 0.0       # 0 == hard ceiling DISABLED (the default)

#: The heartbeat TASK, recorded by ``note_heartbeat_task``; ``None`` == no
#: ticker instrumented (embedded callers, tests, a bare watchdog). A ticker
#: that can no longer tick freezes the heartbeat while the loop is perfectly
#: healthy, which would make the hard ceiling below ``os._exit`` a HEALTHY
#: process every ``LOOP_STALL_HARD_EXIT_S`` until the platform's
#: ``max_retries`` are spent and the machine is left STOPPED (the restart
#: policy is Fly's ``on-fail`` / 10 retries, and the hosted deployment now
#: DECLARES it in ``fly.toml``'s ``[[restart]]`` block — versioned, and pinned
#: by a test, instead of the earlier reading of one machine's
#: ``fly machine status --display-config``) — a silent
#: hang replaced by a silent stop. So the ceiling must be able to tell "the
#: loop is wedged" from "the ticker is gone", and refuse to act in the
#: second case.
_HEARTBEAT_TASK = None
_HEARTBEAT_TASK_LOCK = threading.Lock()


def note_heartbeat_task(task) -> None:
    """Record ``task`` as the heartbeat ticker; log its death, once, loudly.

    Call this with the object returned by ``loop.create_task(
    loop_heartbeat_task())``. The done-callback is an OPERATOR SIGNAL only
    (CRITICAL, exactly once); the ceiling's verdict is derived from the task
    itself by :func:`heartbeat_task_is_dead`, never from state this callback
    latches — a latch is sticky and would outlive a re-armed ticker (#2850
    R3 review P2).
    """
    global _HEARTBEAT_TASK
    with _HEARTBEAT_TASK_LOCK:
        _HEARTBEAT_TASK = task

    def _done(t) -> None:
        if t.cancelled():
            return  # an orderly shutdown cancels it; not a fault
        exc = None
        with contextlib.suppress(BaseException):
            exc = t.exception()
        if exc is None:
            return  # returned cleanly; the derived verdict still disarms
        logger.critical(
            "#2850: the event-loop heartbeat TASK died (%r) while the loop may "
            "still be healthy — the hard stall ceiling is DISARMED so a dead "
            "ticker cannot be mistaken for a wedge",
            exc)

    with contextlib.suppress(BaseException):
        task.add_done_callback(_done)


def _reset_heartbeat_task() -> None:
    """Test seam: forget the recorded ticker (no cross-test latch to leak)."""
    global _HEARTBEAT_TASK
    with _HEARTBEAT_TASK_LOCK:
        _HEARTBEAT_TASK = None


def heartbeat_task_is_dead() -> bool:
    """True when the ticker can no longer produce a tick — DISARM the ceiling.

    DERIVED FROM THE TASK, never a module latch (#2850 R3 review P2): a latched
    flag was STICKY, so one ticker death disarmed the ceiling for the rest of
    the process even after ``_start_liveness`` re-armed a fresh ticker
    (``hosted_api.py::_start_liveness`` cancels the previous ticker and
    installs a fresh one), and it leaked across
    tests. Here the verdict follows the ticker that is ACTUALLY recorded, and
    a re-armed ticker re-arms the ceiling.

    The question is "can this ticker still tick?", so every end state answers
    True, not only the exception this guard is named after:

    * done with an exception — the fault it names;
    * ``cancelled()`` — orderly shutdown; no further ticks are coming;
    * done cleanly — the coroutine returned; no further ticks are coming;
    * UNREADABLE (``done()``/``cancelled()`` raised) — undetermined.

    The last two are FAIL-CLOSED as *disarm*, which is the safe direction here
    (review P2): this guard gates a process exit, so an unreadable ticker
    must never be read as "clean stop, ceiling still armed" and a returned
    ticker must never be read as a wedge. Worst case the ceiling declines to
    act — the state the product ships in anyway (``LOOP_STALL_HARD_EXIT_S=0``).

    ``None`` (nothing instrumented) is False: the ceiling then fires on
    heartbeat age alone, unchanged for callers that never armed a task.

    THREADING (checked against the primary source rather than assumed): this is
    read from the WATCHDOG THREAD, i.e. from outside a Task or a callback, and
    the Python docs warn that "almost all asyncio objects are not thread
    safe". The methods used here are the exception that matters: ``done()`` /
    ``cancelled()`` are plain ``_state`` reads, statically, and neither
    schedules, awaits nor raises a task exception — the APIs the docs direct
    through ``loop.call_soon_threadsafe`` are the SCHEDULING ones
    (``call_soon``, ``Future.cancel``). The pre-existing hard branch already
    read them this way; #10585 moved the call to once per poll, so the
    invariant is written down instead of implied, and the ``except`` above
    keeps any unexpected read failure fail-closed. (``Task.exception()`` is
    NOT called here — it re-raises and would need the loop.)
    """
    with _HEARTBEAT_TASK_LOCK:
        task = _HEARTBEAT_TASK
    if task is None:
        return False
    try:
        if task.cancelled():
            return True
        # ``not done`` == running == it can still tick. ``done`` == it cannot,
        # whether it raised or returned; ``exception()`` cannot change that,
        # and calling it on a cancelled task would itself raise.
        return bool(task.done())
    except BaseException:  # an unreadable ticker is UNKNOWN
        return True   # fail-closed: disarm rather than authorise an exit


# ── #2850 P0 review: workload-in-flight gauge for the idle gate ───────────
#
# The self-kill must never fire while the loop is merely BUSY. The watchdog
# cannot see that from heartbeat age alone, so the request path increments
# this counter for as long as a request is in flight; a wedged request keeps
# it above zero, which is exactly the case the kill must not act on. Plain
# int behind a lock (the watcher reads it from its own thread).
_WORKLOAD_LOCK = threading.Lock()
_WORKLOAD_IN_FLIGHT = 0


def workload_enter() -> None:
    """Mark one request as in flight (called by the app's middleware)."""
    global _WORKLOAD_IN_FLIGHT
    with _WORKLOAD_LOCK:
        _WORKLOAD_IN_FLIGHT += 1


def workload_exit() -> None:
    """Mark one in-flight request as finished (always in a ``finally``)."""
    global _WORKLOAD_IN_FLIGHT
    with _WORKLOAD_LOCK:
        _WORKLOAD_IN_FLIGHT = max(0, _WORKLOAD_IN_FLIGHT - 1)


def workload_in_flight() -> int:
    """Requests currently in flight — the watchdog's idle predicate."""
    with _WORKLOAD_LOCK:
        return _WORKLOAD_IN_FLIGHT


def _reset_workload() -> None:
    """Test seam: pretend no request is in flight."""
    global _WORKLOAD_IN_FLIGHT
    with _WORKLOAD_LOCK:
        _WORKLOAD_IN_FLIGHT = 0


def workload_is_idle() -> bool:
    """Default idle predicate for the watchdog: no request in flight.

    NOTE (round-2 review P2): this is NOT equivalent to "the loop is not
    wedged". The gauge counts a request for its whole ASGI lifetime, so a
    connected MCP client streaming SSE on ``GET /mcp`` holds this ``False``
    indefinitely, and the synchronous on-loop wedge the self-kill targets is
    itself an in-flight request. See the CONTRACT OF THE IDLE GATE note above
    ``LOOP_STALL_EXIT_S``. It errs toward NOT killing, which is the safe
    direction; wedge detection belongs to the out-of-band watchdog (#3064).
    """
    return workload_in_flight() == 0


def _loop_stall_floor_s() -> float:
    """Minimum safe threshold for the DESTRUCTIVE in-process self-kill.

    The threshold must sit above the total floor: it has to exceed
    ``2 * LOOP_STALE_AFTER`` so /healthz reports the stall before the process
    dies, and it has to clear the absolute floor that keeps a GC pause from
    becoming a crash loop. Shared by the env parser and the programmatic API
    (round-4 review P2) so the two cannot drift.
    """
    return max(LOOP_STALL_EXIT_FLOOR_S, LOOP_STALE_AFTER * 2.0)


def _loop_stall_hard_exit_s() -> float:
    """Resolve the hard ceiling (env ``TORTOISE_LOOP_STALL_HARD_EXIT_S``).

    Fail-CLOSED to ``0`` (disabled) on anything unusable — blank, non-numeric,
    NON-FINITE (``nan``/``inf``) or negative. Unlike the soft threshold this
    does NOT get clamped to a floor: a value ABOVE the floor is the whole point
    (it must sit above legitimate work), and a small value is the operator's
    own bounded trade rather than an accident of parsing. ``nan``/``inf`` are
    rejected for the same reason as the soft path: ``nan`` would make every
    comparison False while looking armed, ``inf`` wedges the path in reverse.
    """
    raw = os.environ.get("TORTOISE_LOOP_STALL_HARD_EXIT_S")
    if raw is None or not raw.strip():
        return LOOP_STALL_HARD_EXIT_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "TORTOISE_LOOP_STALL_HARD_EXIT_S=%r is not a number — the hard "
            "loop-stall ceiling stays DISABLED", raw)
        return 0.0
    if not math.isfinite(value):
        logger.error(
            "TORTOISE_LOOP_STALL_HARD_EXIT_S=%r is not finite — DISABLED", raw)
        return 0.0
    if value <= 0:
        return 0.0
    return value


def _loop_stall_threshold() -> float:
    """Resolve the self-kill threshold, validating it (review P2).

    Returns ``0`` (disabled) for unset/blank/0, for a non-numeric value, for a
    NON-FINITE value (``nan``/``inf``), and for a negative value. An ENABLED
    threshold is clamped up to the safe floor because ``STALL_EXIT_S <=
    STALE_AFTER`` would kill the process before /healthz could ever report the
    stall, and a sub-second value would turn a GC pause into a permanent crash
    loop.

    ``nan``/``inf`` are rejected rather than forwarded (round-2 review P2):
    ``float()`` accepts both, and neither is caught by the 0/negative guards
    (``nan == 0`` and ``nan < 0`` are both False). A ``nan`` threshold arms the
    killer while making ``age <= threshold_s`` False forever, so a healthy
    ticking loop reads as permanently stale and the process exits via
    ``os._exit(1)`` every ~6s from boot — the exact restart loop the round-1 P0
    removed, back through the validation door. ``inf`` wedges the same path in
    reverse (never fires, but silently claims a guard that cannot act). Both
    DISABLE.
    """
    raw = os.environ.get("TORTOISE_LOOP_STALL_EXIT_S")
    if raw is None or not str(raw).strip():
        return LOOP_STALL_EXIT_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("TORTOISE_LOOP_STALL_EXIT_S=%r is not a number — the "
                       "in-process self-kill stays disabled", raw)
        return 0.0
    if not math.isfinite(value):
        logger.error("TORTOISE_LOOP_STALL_EXIT_S=%r is not finite — the "
                     "in-process self-kill is DISABLED. A nan/inf threshold "
                     "arms a watchdog whose staleness comparison can never "
                     "succeed, restart-looping a healthy process", raw)
        return 0.0
    if value == 0:
        return 0.0
    if value < 0:
        logger.warning("TORTOISE_LOOP_STALL_EXIT_S=%r is negative — the "
                       "in-process self-kill is DISABLED (0 is the documented "
                       "disable value)", raw)
        return 0.0
    floor = _loop_stall_floor_s()
    if value < floor:
        logger.error(
            "TORTOISE_LOOP_STALL_EXIT_S=%r is below the safe floor (%.0fs: "
            "it must exceed 2x LOOP_STALE_AFTER=%.0fs so /healthz reports the "
            "stall before the process dies, and must sit above the app's "
            "legitimate synchronous on-loop work) — clamping",
            raw, floor, LOOP_STALE_AFTER)
        return floor
    return value


def start_stall_watchdog(threshold_s: float | None = None, *, exit_fn=None,
                         stop_event: threading.Event | None = None,
                         poll_interval: float | None = None,
                         consecutive_windows: int = LOOP_STALL_EXIT_WINDOWS,
                         min_ticks: int = LOOP_STALL_EXIT_MIN_TICKS,
                         workload_idle_fn=None,
                         ) -> threading.Thread | None:
    """Daemon thread that MAY exit the process if the loop stops ticking.

    DISABLED BY DEFAULT: with ``threshold_s`` resolved to ``0`` (unset env, the
    shipped default) this returns ``None`` and no thread is started — the
    /healthz 503 is the only signal, and destructive action stays out of
    process. Read the constant block above for why that is the safe default.

    EXCEPTION — the hard ceiling (``TORTOISE_LOOP_STALL_HARD_EXIT_S``) bypasses
    conditions 2 and 3 deliberately: past that age the in-flight request is not
    evidence of progress but the measure of the wedge (see
    ``LOOP_STALL_HARD_EXIT_S``), and the ``min_ticks`` boot rationale is about
    the first seconds, not 600 of them — a loop that wedges before the real
    ticker lands its second tick must still be replaced. Everything below
    describes the SOFT path.

    When explicitly enabled, an exit requires ALL of:

    1. the heartbeat older than ``threshold_s`` for
       ``consecutive_windows`` CONSECUTIVE polls (hysteresis — a single stale
       sample, or an unlucky pause straddling two polls, must not suffice);
    2. ``min_ticks`` heartbeat ticks recorded (default 2: the synthetic
       startup tick plus at least ONE tick from the real
       ``loop_heartbeat_task``). Without this the watchdog judges a loop that
       has never demonstrated liveness and can kill the process during a slow
       boot — before the machine has bound a socket (review P2);
    3. ``workload_idle_fn()`` truthy. The default reads
       :func:`workload_in_flight`, so the watchdog refuses to kill while a
       request is in flight — the exact shape of "the loop is blocked doing
       legitimate work". A raising predicate is treated as NOT idle
       (fail-closed, i.e. no kill).

    BOTH paths — the hard ceiling and the soft path — refuse to act when
    :func:`heartbeat_task_is_dead` says the heartbeat TASK itself can no longer
    tick: a stale heartbeat then measures the TICKER, not the loop, and exiting
    would restart-loop a healthy process. #10585 review P2: the soft path used
    to reach ``exit_fn`` without consulting the ticker at all, reachable
    whenever an operator armed ``soft < hard``.

    ``exit_fn`` defaults to ``os._exit``; tests inject it so a test can never
    kill the test process. ``stop_event`` lets the lifespan stop the watchdog
    on shutdown — without it, a clean shutdown (which cancels the heartbeat
    task, making the heartbeat legitimately stale) would look like a wedge.
    """
    if threshold_s is None:
        threshold_s = _loop_stall_threshold()
    # Round-3 review P2: also reject a NON-FINITE programmatic threshold, not
    # just at the env boundary. ``nan <= 0`` is False, so the old guard armed
    # a killer whose ``age <= nan`` comparison is False forever — the same
    # restart-loop the env parser rejects. This matches the docstring's
    # promise ("a non-finite value DISABLES").
    # The HARD ceiling is honoured even when the soft (idle-gated) path is
    # disabled: it is the only mechanism that can end a wedge the in-flight
    # gauge vetoes forever. When only the hard ceiling is armed we still need a
    # non-zero threshold to get past the early return above and to size
    # poll_interval; the ceiling value is used for that. It also leaves the
    # idle-gated SOFT path armed at the same value, which the hard branch
    # dominates for ages past the ceiling — harmless, and stated so nobody
    # reads the assignment as what makes the ceiling reachable (it does not:
    # the hard branch compares `age >= hard_exit_s` directly).
    hard_exit_s = _loop_stall_hard_exit_s()
    # #10585 review P2: the floor does NOT apply to this ceiling (see
    # ``_loop_stall_hard_exit_s``: a value ABOVE the floor is the whole point,
    # and a small one is the operator's own bounded trade). So a ceiling armed
    # BELOW the floor must be reported as exactly what it is. The clamp below
    # raises the SOFT threshold, and saying only "clamping" told an operator
    # the process-killing path had been floored to 180s while the hard branch
    # would still ``os._exit`` at the armed value.
    hard_below_floor = 0 < hard_exit_s < _loop_stall_floor_s()
    if hard_below_floor:
        logger.warning(
            "start_stall_watchdog: the HARD loop-stall ceiling %.3fs is below "
            "the safe floor (%.0fs) and is NOT clamped — the hard branch "
            "compares the heartbeat age against the ARMED value, so the "
            "process exits after %.3fs without a loop tick. The floor applies "
            "to the SOFT path only, where a sub-second threshold turns a GC "
            "pause into a crash loop",
            hard_exit_s, _loop_stall_floor_s(), hard_exit_s)
    if not math.isfinite(threshold_s) or threshold_s <= 0:
        if hard_exit_s <= 0:
            logger.warning(
                "#2850: in-process loop-stall self-kill DISABLED (threshold=%s). "
                "The /healthz listener still reports staleness; destructive "
                "action belongs to the out-of-band watchdog.", threshold_s)
            return None
        logger.info(
            "#2850: idle-gated self-kill disabled (threshold=%s); the HARD "
            "loop-stall ceiling %.0fs is armed and cannot be vetoed by an "
            "in-flight request", threshold_s, hard_exit_s)
        threshold_s = hard_exit_s
    if exit_fn is None:
        # Round-4 review P2: the env path floors an enabled threshold, but a
        # PROGRAMMATIC finite-but-absurd value (``1e-9``) passed the
        # isfinite/<=0 guard and armed the DESTRUCTIVE default. With
        # ``poll_interval = max(0.1, min(2.0, threshold/4))`` that is ~0.3s of
        # a stale heartbeat before ``os._exit`` — the "GC pause becomes a
        # crash loop" the floor exists to prevent. Floor only the destructive
        # path: an injected ``exit_fn`` is the test seam and keeps its exact
        # threshold.
        floor = _loop_stall_floor_s()
        if threshold_s < floor:
            logger.warning(
                "start_stall_watchdog: programmatic threshold %.3fs is below "
                "the safe floor (%.0fs) for the SOFT exit path — clamping "
                "that path; a sub-second threshold turns a GC pause into a "
                "crash loop%s", threshold_s, floor,
                "" if not hard_below_floor else
                ("; the HARD ceiling is NOT clamped and still exits at "
                 f"{hard_exit_s:.3f}s"))
            threshold_s = floor
        exit_fn = os._exit
    if stop_event is None:
        stop_event = threading.Event()
    if workload_idle_fn is None:
        workload_idle_fn = workload_is_idle
    if poll_interval is None:
        poll_interval = max(0.1, min(2.0, threshold_s / 4.0))
    consecutive_needed = max(1, int(consecutive_windows))

    def _watch() -> None:
        stale_windows = 0
        dead_ticker_reported = False
        while not stop_event.wait(poll_interval):
            # ONE consistent read of the heartbeat (review P2): a tick landing
            # between two reads could pair a stale ``age`` with a fresh
            # ``ticks`` or vice versa, and the pair is what the guards below
            # reason about.
            at, ticks = heartbeat_read()
            age = None if ticks == 0 else max(0.0, time.monotonic() - at)
            # (0) ONE read of the ticker verdict per poll, shared by both
            # destructive paths (review P2): whether the heartbeat TASK can
            # still tick is a property of the process, not of the branch.
            ticker_dead = heartbeat_task_is_dead()
            # (3a) HARD CEILING — evaluated BEFORE the soft threshold so it is
            # a real CEILING and not `max(threshold_s, hard_exit_s)`: an
            # operator who arms both (e.g. soft 900 beside a 600 ceiling) must
            # still exit at 600. No tick for longer than any legitimate
            # synchronous on-loop request can run. The in-flight gauge is
            # deliberately NOT consulted: it is TRUE by construction during
            # this failure (an open SSE stream, then the wedge itself), so
            # consulting it here is what made the outage permanent and silent.
            #
            # It also runs BEFORE the ``ticks < min_ticks`` liveness gate
            # (review P2): that gate exists so a slow BOOT is not mistaken for
            # a wedge, and its rationale is about the first seconds — a loop
            # that wedges during startup, before the real ticker lands its
            # second tick (``hosted_api.py::_start_liveness`` calls the
            # synthetic ``heartbeat_record()``, i.e. tick 1), never advances
            # ``ticks`` and would otherwise hang forever with the ceiling
            # armed.
            # ``age is None`` (never ticked) is still excluded: with no
            # timestamp at all there is nothing to measure.
            if hard_exit_s > 0 and age is not None and age >= hard_exit_s:
                if ticker_dead:
                    # The ticker itself is gone: the heartbeat is stale but the
                    # LOOP may be fine. Exiting here would restart-loop a
                    # healthy process. Report ONCE (review P2: one CRITICAL per
                    # poll is ~43k lines/day at the hosted interval) and keep
                    # polling — a re-armed ticker re-arms the ceiling.
                    if not dead_ticker_reported:
                        dead_ticker_reported = True
                        logger.critical(
                            "#2850 loop-stall HARD ceiling reached (age=%s) but "
                            "the heartbeat TASK is dead or unreadable, so this "
                            "is not provably a wedge — NOT exiting (a dead "
                            "ticker must not restart a healthy process; this "
                            "is logged once per process)", f"{age:.1f}s")
                    stale_windows = 0
                    continue
                logger.critical(
                    "#2850 loop-stall HARD ceiling: the event loop has not "
                    "ticked for %s (>= %.0fs, %d request(s) in flight) — no "
                    "legitimate handler blocks the loop this long, so this "
                    "is a wedge. Exiting so the platform replaces the "
                    "process instead of hanging indefinitely.",
                    f"{age:.1f}s", hard_exit_s, workload_in_flight())
                with contextlib.suppress(BaseException):
                    exit_fn(1)
                return
            # (2) judge only a loop that has demonstrated liveness.
            if ticks < min_ticks:
                stale_windows = 0
                continue
            if age is not None and age <= threshold_s:
                stale_windows = 0
                continue
            # (3b) never kill a loop that is busy doing work.
            try:
                idle = bool(workload_idle_fn())
            except Exception:  # a broken predicate must not authorise a kill
                idle = False
            if not idle:
                stale_windows = 0
                continue
            # (3c) A dead TICKER is not a wedge, on THIS path too (review P2).
            # The ticker verdict used to be consulted only inside the hard
            # branch. Reachable ordering: soft and hard both armed with
            # ``soft < hard`` (e.g. 300s beside the shipped 600s ceiling). A
            # dead ticker freezes the heartbeat FOREVER while the loop is
            # healthy; at ``age >= soft`` the hard branch is not true yet, so
            # control reached here, the ticker was never consulted, and after
            # ``consecutive_windows`` this branch called ``exit_fn(1)`` on a
            # healthy process — repeatedly, until the platform's
            # ``max_retries`` were spent. Exactly the restart-loop the
            # hard-branch guard exists to prevent, which is why the verdict is
            # now taken above and honoured by both.
            if ticker_dead:
                if not dead_ticker_reported:
                    dead_ticker_reported = True
                    logger.critical(
                        "#2850 loop-stall watchdog reached the SOFT threshold "
                        "(age=%s) but the heartbeat TASK is dead or "
                        "unreadable, so this is not provably a wedge — NOT "
                        "exiting (a dead ticker must not restart a healthy "
                        "process; this is logged once per process)",
                        "never" if age is None else f"{age:.1f}s")
                stale_windows = 0
                continue
            # (1) hysteresis.
            stale_windows += 1
            if stale_windows < consecutive_needed:
                logger.warning(
                    "#2850 loop-stall watchdog: stale window %d/%d "
                    "(age %s, threshold %.1fs, workload idle)",
                    stale_windows, consecutive_needed,
                    "never" if age is None else f"{age:.1f}s", threshold_s)
                continue
            logger.critical(
                "#2850 loop-stall watchdog: event loop has not ticked for %s "
                "across %d consecutive windows (threshold %.1fs) with no "
                "request in flight — exiting so the platform restarts a clean "
                "process", "never" if age is None else f"{age:.1f}s",
                consecutive_needed, threshold_s)
            with contextlib.suppress(BaseException):
                exit_fn(1)  # we are exiting anyway
            return

    thread = threading.Thread(target=_watch, name="tortoise-loop-watchdog", daemon=True)
    thread.start()
    return thread


def _counter_val(counter) -> int:
    """Extract current value of a Counter via public collect() API."""
    for m in counter.collect():
        for s in m.samples:
            if s.name.endswith("_total") and not s.name.endswith("_created_total"):
                return int(s.value)
    return 0


#: #3253: the budget for the ``graph_size`` taxonomy round-trip that
#: ``metrics()`` runs after a successful probe. Five label ``COUNT`` queries on
#: the WARM projection ``probe_db`` just built are normally sub-millisecond;
#: this is a wide margin for a large/loaded graph, and a stall now yields a
#: per-call ``graph_size_error`` instead of pinning the health call for as long
#: as the server stalls. Derived from (not restated beside) ``PROBE_TIMEOUT`` so
#: the health surfaces keep ONE latency knob.
#:
#: ⚠️ It is a SEPARATE phase, not a widening of the reachability gate: it
#: bounds the COUNT, so the caller's total grows by this much (see the shape
#: totals in ``metrics()``) but the probe's own fast-degrade budget is
#: untouched. It is captured at IMPORT time, so monkeypatching
#: ``PROBE_TIMEOUT`` (as the probe-budget tests do) does NOT move it.
GRAPH_SIZE_TIMEOUT = PROBE_TIMEOUT

#: Name of the DEDICATED process-lifetime daemon worker the ``graph_size``
#: count runs on. Deliberately NOT ``_probe_worker()``: a stalled label count
#: on the SINGLE probe slot would hold it and block the NEXT health probe's
#: ``RETURN 1``, turning a graph_size problem into a false ``degraded`` — the
#: #3143 symptom class. A separate pool isolates the two failure domains.
#: Its backlog is BOUNDED but fills slowly: a wedge makes each queued call pay
#: the full ``GRAPH_SIZE_TIMEOUT`` — still bounded, so a health call is never
#: pinned by the stall — until the backlog reaches
#: ``_SingleSlotWorker.MAX_BACKLOG`` (32), after which submissions fail fast
#: with ``_WorkerBacklogFull``. The recovery seam is
#: ``_reset_graph_size_worker()``, not the backlog.
GRAPH_SIZE_WORKER_NAME = "tortoise-graph-size-worker"

#: Prefix of the per-call ``graph_size_error`` marker's structural cases; a
#: count that RAISES supplies its own message after the colon. Defined once so
#: callers/tests can match a symbol instead of re-typing the literal.
_GRAPH_SIZE_UNAVAILABLE = "graph_size not measured"


def _bounded_graph_size(target, timeout: float) -> int:
    """``sum(target.graph_overview(section="taxonomy").values())`` bounded by ``timeout`` (#3253).

    Runs the count on the DEDICATED ``GRAPH_SIZE_WORKER_NAME`` daemon worker
    and refuses to wait past ``timeout`` (see ``GRAPH_SIZE_TIMEOUT``). RAISES
    on failure — the taxonomy error, or a ``TimeoutError`` naming the budget
    when the count overruns it — so ``metrics()`` can record a per-call
    ``graph_size_error`` instead of leaving ``graph_size: 0`` to be misread as
    an empty graph. The worker thread is abandoned, never cancelled (CPython
    #87185), and is a daemon, so a stalled count cannot block interpreter
    exit. A worker wedged on a permanently stalled count is dropped with
    ``_reset_graph_size_worker()`` (mirrors ``_reset_probe_worker()``), so
    ``graph_size`` is measurable again without a process restart.
    """
    # #11609: `taxonomy()` retired into the orientation container, so the count
    # is read through the section it became. A lambda (not a bound method) because
    # the section is an argument to the container, and `submit` takes a callable.
    future = daemon_worker(GRAPH_SIZE_WORKER_NAME).submit(
        lambda: target.graph_overview(section="taxonomy"))
    try:
        counts = future.result(timeout=timeout)
    except concurrent.futures.TimeoutError as exc:
        # ``concurrent.futures.TimeoutError`` IS ``builtins.TimeoutError`` on
        # py3.12, so a ``TimeoutError`` raised INSIDE the container call (e.g. a
        # redis socket read timeout) is caught here too. ``future.done()``
        # separates the two: a callable that already finished raised its OWN
        # error and must keep it, not be relabelled as a budget overrun.
        #
        # ⛔ ...but ``done()`` alone is NOT enough (#11962 review): the WAIT can
        # expire FIRST and the worker can land its own error in the window
        # before this read. A bare ``raise`` there propagates the CAUGHT
        # exception — the budget's own empty-message ``TimeoutError`` — so a
        # store failure is reported as a slow count. That is the same defect the
        # two control-plane seams fixed in #11961, at a third site; the FUTURE is
        # the only witness that the count RAN, so it supplies what propagates.
        if future.done() and not future.cancelled():
            graph_size_exc = future.exception()
            if graph_size_exc is not None:
                # ...and ``from <its own cause>``, not a plain ``raise`` and not
                # ``from None``: a plain raise re-installs the budget's expiry as
                # ``__context__`` (the "during handling the above" artifact),
                # while ``from None`` discards a cause this error owns (#11962
                # review — the same remedy as the two control-plane seams).
                raise graph_size_exc from graph_size_exc.__cause__
            # ⛔ ...and the OTHER outcome in that window: the count SUCCEEDED.
            # ``graph_size_exc`` is then None, and falling through would publish
            # ``graph_size_error="…exceeded its Ns budget"`` with
            # ``graph_size: 0`` for a count that COMPLETED — an overrun that did
            # not happen, reported against an answer that exists (#11962
            # review). The sibling site ``_acquire_on_probe_worker`` (fixed
            # earlier in this PR) answers this window the same way (→
            # ``return future.result()``); hand the value back.
            return sum(future.result().values())
        raise TimeoutError(
            f"graph_size count exceeded its {timeout}s budget") from exc
    return sum(counts.values())


def _reset_graph_size_worker() -> None:
    """Drop the graph-size worker so the next count lazily starts a fresh one.

    Mirrors ``_reset_probe_worker()``: the escape hatch for tests and for ops
    recovery when a count is presumed wedged past any realistic budget. The
    old (possibly wedged) thread is a daemon — it is abandoned, never joined,
    so a permanently stalled ``graph_overview(section="taxonomy")`` cannot pin the one slot
    for the life of the process and force a restart (#3253 review P2).
    """
    reset_daemon_worker(GRAPH_SIZE_WORKER_NAME)


def _cache_write_targets() -> dict[str, int] | None:
    """This process's live-write targets, without a module-level import cycle.

    ``cache_leg`` imports ``monitoring`` (it counts through
    ``record_cache_leg_failure``), so the registry's accessor is reached HERE
    rather than at module scope. A failure to reach it is reported as ``None``
    and never raised: ``metrics()`` is a health surface and must answer
    (#2850 — no I/O, and no exception, on the health path).

    ⛔ ``None``, never ``{}`` (#12943 review, P1): the registry is `{target:
    writes}`, so an EMPTY map is the SUCCESS reading — "this process has taken
    no live cache write" — and publishing one from the failure arm would report
    the unobservable case as the healthy one, byte-identical to the deployment
    shape this key was added to expose (``{}`` while writes went elsewhere).
    ``/health`` already seeds ``None`` for exactly this reason
    (``hosted_api._record_health``); both surfaces read the same registry, so
    "could not be READ" is spelled the same way on both. ``monitoring.py``'s
    own rule for a counter it cannot read is ``None``, not ``{}``.
    """
    try:
        from .cache_leg import cache_write_targets

        return cache_write_targets()
    except Exception:  # noqa: BLE001, RUF100 — a health surface always answers
        return None


# ── #17428: FalkorDB `telemetry{<graph>}` Redis Streams policy ─────────────
# FalkorDB publishes one telemetry stream per graph (`telemetry{<graph>}`) for
# every instrumented query unless query-statistics collection is disabled
# (`GRAPH.CONFIG SET CMD_INFO no`, FalkorDB docs: Run FalkorDB on Redis or
# Valkey). The engine exposes no per-stream MAXLEN setting, so this process
# bounds them application-side with `XTRIM ... MAXLEN ~` (Redis docs: XTRIM)
# and gives orphan streams (graph key absent) an expiry instead of deleting
# them outright.
TELEMETRY_STREAM_PATTERN = "telemetry{*}"
TELEMETRY_STREAM_MAXLEN_ENV = "TORTOISE_TELEMETRY_STREAM_MAXLEN"
TELEMETRY_STREAM_ORPHAN_TTL_ENV = "TORTOISE_TELEMETRY_STREAM_ORPHAN_TTL_S"
TELEMETRY_STREAM_SWEEP_INTERVAL_ENV = "TORTOISE_TELEMETRY_STREAM_SWEEP_INTERVAL_S"
DEFAULT_TELEMETRY_STREAM_MAXLEN = 1000
MIN_TELEMETRY_STREAM_MAXLEN = 10
MAX_TELEMETRY_STREAM_MAXLEN = 1_000_000
DEFAULT_TELEMETRY_STREAM_ORPHAN_TTL_S = 86_400
MIN_TELEMETRY_STREAM_ORPHAN_TTL_S = 60
MAX_TELEMETRY_STREAM_ORPHAN_TTL_S = 30 * 86_400
DEFAULT_TELEMETRY_STREAM_SWEEP_INTERVAL_S = 300.0
TELEMETRY_STREAM_SCAN_COUNT = 200
TELEMETRY_STREAM_MAX_SCAN_STEPS = 1000


def telemetry_stream_maxlen() -> int:
    """Per-stream entry cap for `XTRIM ... MAXLEN ~` (#17428)."""
    value = _resolve_positive_int_env(
        TELEMETRY_STREAM_MAXLEN_ENV, DEFAULT_TELEMETRY_STREAM_MAXLEN)
    return max(MIN_TELEMETRY_STREAM_MAXLEN,
               min(value, MAX_TELEMETRY_STREAM_MAXLEN))


def telemetry_stream_orphan_ttl_s() -> int:
    """Expiry applied to a telemetry stream whose graph key is gone (#17428).

    Floored at one sweep interval: an orphan TTL shorter than the cadence could
    expire a stream whose graph is re-created between passes, before the next
    sweep can PERSIST it (Redis XADD keeps an existing key TTL).
    """
    value = _resolve_positive_int_env(
        TELEMETRY_STREAM_ORPHAN_TTL_ENV,
        DEFAULT_TELEMETRY_STREAM_ORPHAN_TTL_S)
    bounded = max(MIN_TELEMETRY_STREAM_ORPHAN_TTL_S,
                  min(value, MAX_TELEMETRY_STREAM_ORPHAN_TTL_S))
    return max(bounded, math.ceil(telemetry_stream_sweep_interval_s()))


def telemetry_stream_sweep_interval_s() -> float:
    """Period between telemetry stream trim/expiry passes (#17428)."""
    raw = os.environ.get(TELEMETRY_STREAM_SWEEP_INTERVAL_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_TELEMETRY_STREAM_SWEEP_INTERVAL_S
    try:
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError("not finite")
    except (TypeError, ValueError, OverflowError):
        logger.warning("%s=%r is not a finite number — using the default %.0fs",
                       TELEMETRY_STREAM_SWEEP_INTERVAL_ENV, raw,
                       DEFAULT_TELEMETRY_STREAM_SWEEP_INTERVAL_S)
        return DEFAULT_TELEMETRY_STREAM_SWEEP_INTERVAL_S
    return max(1.0, value)


def _telemetry_text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


_TELEMETRY_CMD_NOPERM_LOCK = threading.Lock()
_TELEMETRY_CMD_NOPERM: set[str] = set()


def reset_telemetry_stream_acl_state_for_tests() -> None:
    with _TELEMETRY_CMD_NOPERM_LOCK:
        _TELEMETRY_CMD_NOPERM.clear()


def _is_redis_noperm_error(exc: BaseException) -> bool:
    cls = getattr(getattr(sys.modules.get("redis"), "exceptions", None),
                  "NoPermissionError", None)
    if cls is not None and isinstance(exc, cls):
        return True
    msg = str(exc).lower()
    return (type(exc).__name__ == "NoPermissionError"
            or "noperm" in msg or "no permissions to run" in msg)


def _telemetry_cmd_is_denied(cmd: str) -> bool:
    with _TELEMETRY_CMD_NOPERM_LOCK:
        return cmd.lower() in _TELEMETRY_CMD_NOPERM


def _latch_telemetry_cmd_noperm(cmd: str, exc: BaseException) -> None:
    cmd = cmd.lower()
    with _TELEMETRY_CMD_NOPERM_LOCK:
        first = cmd not in _TELEMETRY_CMD_NOPERM
        _TELEMETRY_CMD_NOPERM.add(cmd)
    if first:
        message = " ".join(str(exc).split())
        logger.warning(
            "telemetry stream policy: %s denied by Redis/FalkorDB ACL (%s). "
            "Skipping %s for this process. Grant +%s and the required key "
            "permissions on the FalkorDB/Redis user ACL, then restart to resume.",
            cmd, message, cmd, cmd)


class _TelemetryCommandDenied(Exception):
    """A telemetry command was denied by Redis ACL or already latched."""


def _execute_telemetry_command(client: Any, cmd: str, *args: Any) -> Any:
    from tortoise.hosted_coordination import check_lease

    check_lease()
    if _telemetry_cmd_is_denied(cmd):
        raise _TelemetryCommandDenied
    try:
        return client.execute_command(cmd, *args)
    except Exception as exc:
        if not _is_redis_noperm_error(exc):
            raise
        _latch_telemetry_cmd_noperm(cmd, exc)
        raise _TelemetryCommandDenied from exc


def _telemetry_ttl(client: Any, key: str) -> int:
    """Redis TTL with 0 preserved (under 1s remaining is an existing expiry)."""
    raw = _execute_telemetry_command(client, "TTL", key)
    if raw is None:
        return -1
    try:
        return int(raw)
    except (TypeError, ValueError):
        return -1


def _telemetry_stream_graph(key: str) -> str | None:
    """Extract `<graph>` from `telemetry{<graph>}`; None for any other key."""
    prefix, suffix = "telemetry{", "}"
    if not (key.startswith(prefix) and key.endswith(suffix)):
        return None
    graph = key[len(prefix):-len(suffix)]
    return graph or None


def _scan_telemetry_stream_keys(client: Any, *,
                                count: int = TELEMETRY_STREAM_SCAN_COUNT
                                ) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    cursor: Any = "0"
    for _ in range(TELEMETRY_STREAM_MAX_SCAN_STEPS):
        reply = _execute_telemetry_command(
            client, "SCAN", cursor, "MATCH", TELEMETRY_STREAM_PATTERN, "COUNT", count)
        if not isinstance(reply, (list, tuple)) or len(reply) != 2:
            raise RuntimeError(
                "SCAN returned an unexpected reply shape for telemetry streams")
        next_cursor, batch = reply
        for raw_key in batch or ():
            key = _telemetry_text(raw_key)
            if key not in seen:
                seen.add(key)
                keys.append(key)
        cursor = _telemetry_text(next_cursor)
        if cursor == "0":
            break
    return keys


def trim_telemetry_streams(
    client: Any,
    *,
    maxlen: int | None = None,
    orphan_ttl_s: int | None = None,
    scan_count: int = TELEMETRY_STREAM_SCAN_COUNT,
) -> dict[str, int]:
    """Bound FalkorDB `telemetry{<graph>}` streams and expire orphans (#17428).

    `client` is a redis-like connection (`execute_command`). Each stream is
    trimmed with `XTRIM <key> MAXLEN ~ <maxlen>` (approximate trim keeps the
    newest entries, preserving the recent observability window), non-stream
    keys are left untouched, and a stream whose graph key no longer exists is
    trimmed and given a TTL once (an existing TTL is left alone so it is not
    extended forever). Never raises for a single-key failure; returns counts.
    """
    from tortoise.hosted_coordination import CoordinationUnavailable

    cap = (max(MIN_TELEMETRY_STREAM_MAXLEN,
               min(int(maxlen), MAX_TELEMETRY_STREAM_MAXLEN))
           if maxlen is not None else telemetry_stream_maxlen())
    ttl_s = (max(MIN_TELEMETRY_STREAM_ORPHAN_TTL_S,
                 min(int(orphan_ttl_s), MAX_TELEMETRY_STREAM_ORPHAN_TTL_S))
             if orphan_ttl_s is not None else telemetry_stream_orphan_ttl_s())
    ttl_s = max(ttl_s, math.ceil(telemetry_stream_sweep_interval_s()))
    summary = {"streams": 0, "trimmed": 0, "entries_removed": 0,
               "orphans_expired": 0, "retained": 0, "errors": 0,
               "noperm_skipped": 0}
    try:
        keys = _scan_telemetry_stream_keys(client, count=scan_count)
    except _TelemetryCommandDenied:
        summary["noperm_skipped"] += 1
        return summary

    for key in keys:
        graph = _telemetry_stream_graph(key)
        if graph is None:
            continue
        summary["streams"] += 1
        try:
            key_type = _telemetry_text(
                _execute_telemetry_command(client, "TYPE", key) or "")
            if key_type not in ("stream", "none"):
                summary["retained"] += 1
                continue
            if key_type == "none":
                continue
            try:
                removed = int(_execute_telemetry_command(
                    client, "XTRIM", key, "MAXLEN", "~", cap) or 0)
            except _TelemetryCommandDenied:
                summary["noperm_skipped"] += 1
            else:
                summary["trimmed"] += 1
                summary["entries_removed"] += max(0, removed)

            graph_exists = int(
                _execute_telemetry_command(client, "EXISTS", graph) or 0)
            ttl = _telemetry_ttl(client, key)
            if graph_exists:
                if ttl >= 0:
                    _execute_telemetry_command(client, "PERSIST", key)
            elif ttl == -1 and int(
                    _execute_telemetry_command(client, "EXPIRE", key, ttl_s) or 0):
                summary["orphans_expired"] += 1
        except _TelemetryCommandDenied:
            summary["noperm_skipped"] += 1
        except CoordinationUnavailable:
            raise
        except Exception:
            summary["errors"] += 1
            logger.warning("telemetry stream policy failed for %s", key,
                           exc_info=True)
    return summary


def metrics(sdk=None, setup_timeout=None, graph_size_timeout=None) -> dict:
    """Return {status, db, falkordb, graph_size, graph_size_error, last_ingest,
    errors, journal_write_failures, audit_fallback_drops, telemetry_drops,
    offload_refusals, uptime} — plus the counter keys below (``wait_bound_breaches``
    #10602, ``health_setup_clamped`` #10749, ``record_position_unproven`` #9307,
    ``record_writes_applied``/``record_last_write_at`` #9548 and the rest).
    #13417 adds ``derived_embed_declines`` — the DERIVED-entity embedding WRITES a
    bounded write declined, keyed ``"<leg>:<cause>"``. It is an UPPER BOUND on
    rows missing a vector (a cold re-write of an already-embedded row counts and
    loses nothing where the fold cannot rewrite its text on match), and its two
    legs have different repairs; see the counter's own docstring for both. The
    repair's ``_residual_missing`` is exact for ``embedding IS NULL`` rows — and
    since #13451 the two folds that rewrite their text on match CLEAR a preserved
    vector when the text moved, so a COLD-window changed-text re-write now lands
    in the state that reading collects. Read it as "no NULL vectors here"; for a
    cold window on `Event`/`Document` that is also "no vector for text this row no
    longer holds". ⛔ NOT a property of those two labels in general (#15945): the
    clear is gated on an encode having been ATTEMPTED, so every arm that skips the
    encode keeps a stale vector — the index path's `suppress_embedding` document
    re-write (the fold is meant to leave the row vectorless and let the sweep
    produce it, `graph-scripts/backfill_embeddings.py`), an `:Event` re-emit whose
    composed text becomes EMPTY (`event_content.strip()` gates the encode off), and
    a guarded/meeting rewrite of a node that already carries one (`_event_guarded_merge`
    writes no embedding clause at all). None is repaired by the NULL-only arm, so do
    not read this number as a whole-label guarantee.

    ``db`` is the deep-check result ({ok, observed, latency_ms, error}) added
    by #1384 (#3683 added ``observed``); ``falkordb`` keeps the legacy message
    form for backward compat.

    #2202 (health-truthful): the probe target is ``sdk`` when the caller
    passes one, otherwise the module-global handle registered by
    ``register()``. Serving surfaces pass the SDK whose graph they actually
    serve (mcp_server.tortoise_health passes the request-scoped team SDK), so
    the report reflects the REAL graph. The pre-#2202 code probed ONLY the
    module-global, which the stdio entrypoint registers but the HTTP
    daemon/hosted surfaces never do — tortoise_health reported
    degraded/no_sdk_registered while the same daemon's /health (fresh SDK
    probe of the same DB) said ok.

    A missing probe target (no ``sdk=`` and nothing registered — reachable
    only from the standalone serve_health server or bare direct calls) is an
    HONEST intermediate state: ``status="unknown"`` with ``db.ok=None`` —
    never "degraded". "degraded" means an observed probe FAILURE (a real
    component failing); an absent registration is an unverified handle, not
    a broken DB, so reporting degraded there is the lie #2202 removes.

    #3683 (health-truthful): the SAME rule covers a probe that never reached
    the reachability query — its shared probe slot was held for the whole
    cold-start allowance, so interleaving A (slot taken before setup began)
    and interleaving B (setup finished, slot taken before reachability was
    asked) never contacted the DB. ``probe_db`` reports that as
    ``observed=False`` and it maps to ``unknown`` here (``db.ok=None``, with
    the setup-timeout ``error`` preserved), so "never got to ask" is
    distinguishable in the RESULT from an observed failure instead of only in
    prose a caller must parse. Every OTHER failure that produced a verdict — a
    raised connect error, a query that RAN and overran — carries
    ``observed=True`` and keeps ``degraded`` reserved for real component
    failures. A submission REFUSED by a saturated worker backlog was never
    asked either, so it is unobserved too (``observed=False``).

    ``graph_size`` is counted ONLY on a successful probe (review fix, #2202):
    a dead/hung DB must degrade fast (the bounded RETURN-1 probe — ONE
    ``PROBE_TIMEOUT`` deadline in the default shape, or ``setup_timeout +
    PROBE_TIMEOUT`` when an explicit allowance is passed) and never drag an
    extra unbounded taxonomy round-trip onto the health call, and its failure
    must not inflate the very ``errors`` field this response reports. A
    degraded report carries graph_size 0 with the probe error.

    #3253: the count itself is now BOUNDED by ``GRAPH_SIZE_TIMEOUT`` on a
    DEDICATED daemon worker (never the shared probe slot), so the MCP tool's
    total latency is ``setup_timeout + PROBE_TIMEOUT + GRAPH_SIZE_TIMEOUT``
    for the explicit-allowance shape and ``PROBE_TIMEOUT + GRAPH_SIZE_TIMEOUT``
    for the platform shape — a BOUNDED tail, never "as long as the server
    stalls". Whether ``graph_size`` was MEASURED is reported per call through
    ``graph_size_error``: ``None`` means it was (so a 0 is a genuinely empty
    graph), a string means it was not (a raised count OR a budget overrun),
    which makes the two distinguishable WITHOUT diffing the cumulative
    ``errors`` counter. A count that overruns its OWN FULL budget still increments
    ``errors`` and is never raised; a count handed a budget the transport deadline
    REDUCED below ``GRAPH_SIZE_TIMEOUT`` does not, and ⛔ NO AGGREGATE COUNTS IT
    (fresh review, round 4; tracked as #12600): ``health_setup_clamped`` requires an UNOBSERVED probe
    (``db["observed"] is False`` plus the setup-timeout spelling), while this
    count is only reached when the probe was OBSERVED with ``ok is True`` — the
    two conditions are mutually exclusive. For that shape the per-call
    ``graph_size_error`` string is the only signal (#10749 — see the gate in the
    count's ``except``). ``graph_size`` stays 0 for backward compatibility.

    #3143: ``setup_timeout`` (named to match ``probe_db``'s keyword — the
    previous ``probe_setup_timeout`` SHADOWED the module function of the same
    name inside this body, review P2) is the projection-cold-start allowance
    threaded to ``probe_db``. It is the MCP health tool's seam: the platform
    liveness gate passes nothing (tight 1.5s, fail-fast), while
    ``tortoise_health`` passes its call-time-resolved allowance
    (``probe_setup_timeout()``) so a reachable graph whose cold-start exceeds
    1.5s is reported ``ok`` with its real ``graph_size`` instead of
    ``degraded``/0.

    #10749: ``graph_size_timeout`` is the SAME seam one phase later — the count's own budget,
    defaulting to ``GRAPH_SIZE_TIMEOUT``. ``tortoise_health`` passes what this count is PLANNED to
    have: the transport deadline minus the probe's CEILING (``allowance + PROBE_TIMEOUT``) minus the
    delivery margin — NOT ``remaining`` itself. ⛔ The two are different (fresh review of the final
    head, P2): the count is planned at handler START, so on a fresh 10.0 s bound the value is
    ``10 − 5.0 − 0.5 = 4.5``, which SATURATES at this constant — it is reduced only when the probe's
    reserve ate the deadline, never by what the probe actually spent. That is still the right bound:
    a full 1.5 s here on a call with 0.4 s of deadline left is a ``-32009`` the tool chose to cause,
    and the count sits between a probe and a quota block that are both bounded by that same
    deadline. A zero/negative value is honest: the count raises immediately,
    ``graph_size_error`` names it, and the report still answers with ``graph_size: 0``.
    """
    target = sdk if sdk is not None else _sdk
    if target is None:
        db = {"ok": None, "observed": False, "latency_ms": 0.0,
              "error": "no_sdk_registered"}
    else:
        db = probe_db(target, setup_timeout=setup_timeout)
    # #3683: ``observed`` is the status discriminator. ``probe_db`` reports
    # ``ok=False`` for TWO different things — a DB that was ASKED and failed,
    # and a probe that never reached the reachability query — and only the
    # first is an observed failure. Normalising the unobserved case to
    # ``ok=None`` keeps the documented ``unknown ⟺ db.ok is None`` shape and
    # leaves the three-way mapping below untouched. This affects only THIS
    # report (the MCP tool and the standalone serve_health /health, which
    # always answers HTTP 200); the platform liveness gates read
    # ``probe_db``'s own ``ok`` and are deliberately unchanged.
    if db["ok"] is False and not db.get("observed", True):
        db = {**db, "ok": None}
    if db["ok"] is True:
        status = "ok"
    elif db["ok"] is False:
        status = "degraded"
    else:
        status = "unknown"
    # #3253: ``graph_size_error is None`` ⟺ ``graph_size`` was MEASURED, so a
    # caller can tell a failed count from a genuinely empty graph on the SAME
    # call — no second call to diff the cumulative ``errors`` counter.
    graph_size = 0
    graph_size_error: str | None = None
    if target is None:
        graph_size_error = f"{_GRAPH_SIZE_UNAVAILABLE}: no probe target"
    elif db["ok"] is None and db.get("observed") is False:
        # #10749: a probe that was never GIVEN time (the MCP tool's allowance is clamped to the
        # transport deadline, so this is the ROUTINE shape on a slow store) is not a probe that
        # FAILED. Saying "db probe failed" on the same payload as ``setup_timeout_clamped`` told a
        # consumer the store was broken — the exact misread the clamp marker exists to prevent.
        # ⛔ The clamped clause is CONDITIONAL on a clamp having actually HAPPENED (#12482 cycle 5,
        # rounds 2 and 3). Two earlier cuts got this wrong in opposite directions: the first hard-coded
        # "allowance clamped" for every unobserved probe (so ``serve_health``'s own ``/health``, which
        # passes no ``setup_timeout`` at all, told an operator to read a marker its payload does not
        # carry), and the second keyed on the ARGUMENT BEING PRESENT, which is true for every caller
        # that passes any allowance — including an unclamped one. Measured with a legal
        # ``TORTOISE_PROBE_SETUP_TIMEOUT=1.5`` (the documented minimum) and a cold start slower than
        # the knob: the handler applied NO clamp (no marker, counter still), yet the message said
        # "allowance clamped". Compare the allowance to the knob the way the handler does, so the
        # four arms are distinguishable and each names its own remedy:
        #   * no allowance on this surface  — ``serve_health``'s ``/health`` (nothing to clamp)
        #   * worker refused the submission — ``_WorkerBacklogFull``: a CAPACITY problem, which no
        #                                     allowance would have changed
        #   * allowance clamped             — the seam took budget away (#12481 restores it)
        #   * allowance not clamped         — the store itself did not answer in its full budget
        #
        # ⛔ The refused-submission arm is keyed on the SAME SPELLING GATE as
        # ``record_health_setup_clamp`` (``_PROBE_SETUP_TIMEOUT_MSG``), and it is tested BEFORE
        # the clamp comparison (#12482 fresh review, P2). Order is the whole point: a clamp is
        # applied on essentially EVERY seam-served call (``remaining <= 10.0`` makes
        # ``setup_timeout < probe_setup_timeout()`` true), so a saturated single-slot worker on a
        # clamped call used to read "allowance clamped" and send the operator to #12481 for a
        # capacity problem. That also made this parenthetical contradict the counter on the very
        # same payload — ``record_health_setup_clamp`` deliberately does NOT count the refusal.
        # Today ``_WorkerBacklogFull`` is the only unobserved arm whose error is not the setup
        # spelling; the prefix test keeps that true if another refusal arm is ever added.
        if setup_timeout is None:
            cause = "no allowance on this surface"
        elif not str(db.get("error") or "").startswith(_PROBE_SETUP_TIMEOUT_MSG):
            cause = "probe worker refused the submission"
        elif setup_timeout < probe_setup_timeout():
            cause = "allowance clamped"
        else:
            cause = "allowance not clamped"
        graph_size_error = f"{_GRAPH_SIZE_UNAVAILABLE}: probe not observed ({cause})"
    elif db["ok"] is not True:
        graph_size_error = f"{_GRAPH_SIZE_UNAVAILABLE}: db probe failed"
    else:
        try:
            graph_size = _bounded_graph_size(
                target,
                GRAPH_SIZE_TIMEOUT if graph_size_timeout is None else graph_size_timeout,
            )
        except Exception as exc:  # noqa: BLE001, RUF100
            graph_size_error = (
                f"{_GRAPH_SIZE_UNAVAILABLE}: {str(exc)[:160] or type(exc).__name__}"
            )
            # #12482 (fresh review, rounds 1-2): only an overrun of the count's OWN full budget is
            # a generic error. ⛔ The test is "was the budget actually REDUCED", NOT "was a kwarg
            # passed" — the handler supplies `graph_size_timeout` on EVERY seam-served call, and at
            # a full 10.0 s bound that value IS `GRAPH_SIZE_TIMEOUT` (measured: allowance 3.5,
            # probe ceiling 5.0, budget `10 - 5.0 - 0.5` saturates at 1.5 == the constant), so a
            # `is not None` test silently stopped counting real count overruns on the very tool
            # this change exists for — the uncounted-symptom class it forbids elsewhere.
            # A budget clamped BELOW the constant was starved by the transport deadline on a store
            # that may be perfectly healthy, so the generic `ERROR_COUNT` would raise an alertable
            # "total errors" for it. ⛔ That degradation is NOT counted by
            # `HEALTH_SETUP_CLAMPED_COUNT` either (fresh review, round 4 — an earlier cut of this
            # comment claimed it was): that counter requires an UNOBSERVED probe, and this count is
            # only reached when the probe was OBSERVED with `ok is True`, so the two are mutually
            # exclusive — the per-call `graph_size_error` is the only signal for this shape.
            if graph_size_timeout is None or graph_size_timeout >= GRAPH_SIZE_TIMEOUT:
                record_error()
    return {
        "status": status,
        "db": db,
        "falkordb": "connected" if db["ok"] is True else db["error"] or "unreachable",
        "graph_size": graph_size,
        "graph_size_error": graph_size_error,
        "last_ingest": _last_ingest,
        "errors": _counter_val(ERROR_COUNT),
        # #4240 review F1: a configured rebuild journal that cannot record is a
        # real degradation (the derived graph becomes live-only), so it rides
        # the health/metrics surface rather than a log line nothing watches.
        "journal_write_failures": _counter_val(JOURNAL_WRITE_FAILURE_COUNT),
        # #9188: the same channel for the record's write path — a layer row that
        # never reached Postgres is exactly the class #4240 above made
        # observable for the journal.
        "record_write_failures": record_write_failure_counts(),
        # #14860: the SAME counter, split by whether anything can heal it. Beside
        # the total above, never instead of it: ``record_write_failures`` is the
        # history every existing reader keys on, and these two say which half of
        # it is GONE (no journal line — nothing replays) and which half is merely
        # BEHIND (a line exists; a replay owns it). One token could not.
        "record_write_failures_durability":
            record_write_failure_durability_counts(),
        # #12822: WHY the refused writes failed — the innermost frame CARRYING a
        # code, with that frame's class + SQLSTATE (``AdminShutdown/57P01``; class
        # and code from the SAME frame), or ``None``-less ``{}`` when no
        # counted refusal STATED a cause. ⛔ Not "when no arm that holds an
        # exception has fired": ``journal_collision`` and the door's
        # ``malformed_dsn`` arm hold one and stay deliberately silent (#16159),
        # so ``{}`` beside a populated reason counter is a fired arm that named
        # no class, never a quiet one. Beside the reason and the class,
        # never instead of them: ``write_failed`` is one token over a connect, a
        # statement and a commit fault, whose remedies are three different things
        # and whose class used to exist only in the platform's log.
        "record_write_failure_causes": record_write_failure_cause_counts(),
        # #14860: the bounded-retry channel. ``recovered`` is the count of writes
        # the bound SAVED from the loss counter above.
        "record_write_retries": record_write_retry_outcome_counts(),
        # #9231 review P2: an armed write DECLINED because the lane has no journal
        # by design (the M2 capture lane, the demo/MCP scratch logs). A sibling
        # key rather than a value in the counter above, so that counter's zero
        # keeps meaning "no record row was lost" on a healthy armed deployment —
        # every `capture_session` emits through the M2 lane.
        "record_non_journal_skips": record_non_journal_skip_counts(),
        # #12943: the CACHE leg's own channel. Every record counter above can
        # read healthy while the cache holds none of the same writes — that is
        # the measured shape (record 2 objects/3 points, cache 0/0) — so the
        # derived store gets its own key rather than a reason on the record's.
        "cache_leg_failures": cache_leg_failure_counts(),
        # #14185: the PROJECTION WORKER's channel. Once the record's fold runs on
        # its own loop, "is the record behind the journal?" is a queue question,
        # and none of the counters above can answer it — a queued-but-not-yet-
        # folded record was never lost, so `record_write_failures` correctly stays
        # zero through a long lag. The lag is reported in POSITIONS (comparable
        # with `record_reconcile`'s `unprojected_journal`) and in SECONDS (the
        # only figure that distinguishes a fast burst from a wedged fold), plus
        # the loop's own failures and the writes that folded the record on their OWN
        # thread, BY REASON (``queue_full`` / ``worker_stopping`` / ``uncopyable`` /
        # ``queue_fault`` — the four the counter's HELP declares). ⛔ NOT "because the
        # queue was at its bound": only ``queue_full`` is that, and a reader of the old
        # wording would size `TORTOISE_PROJECTION_QUEUE_MAX` up to fix an `uncopyable`
        # record shape and a `queue_fault`'s thread exhaustion, which are not bound
        # problems at all (round-15 review, P3). ⚠️ The ``armed`` key reports whether
        # an operator armed the loop at all: ``{"armed": false}`` means these
        # gauges are a leftover from a previous arming, not a live reading.
        "record_projection_worker": _projection_worker_metrics(),
        # #13417: the DERIVED-entity vector's own channel. #13229 made a cold
        # write return without a vector instead of blocking on a 13.5 s model
        # load (p95 20,414 ms → 268 ms) — a trade that LEAVES ROWS the dense leg
        # cannot find. §17.2 requires that divergence be checkable, and #13156
        # rules out inferring it from the read side (a budget-cancelled leg reads
        # like a slow store). Keyed by the decline's CAUSE, because the four
        # causes need opposite responses. Like every key above: additive, never
        # a term in `status`.
        "derived_embed_declines": derived_embed_decline_counts(),
        # ...and WHERE the live writes actually landed (#12943 reopening). The
        # key above counts ONE configuration shape (record armed + embedded
        # cache); this one is cause-agnostic — `{store|graph: writes}` for this
        # process, so a cache URI naming another SERVER, a credential class
        # opening another GRAPH, or a lane binding a tenant it did not resolve
        # all show up as a target an operator can compare against the cache they
        # are looking at. Without it, the deployment's own reading was `{}` (a
        # shared cache) while its in-process writes went elsewhere.
        # Imported locally: `cache_leg` imports this module, so a module-level
        # import here would be a cycle.
        "cache_write_targets": _cache_write_targets(),
        # #10515: `update_point`'s ABSENT arm refused a write that may have been
        # a LEGITIMATE revision (the journal knows the id, or the graph key could
        # not be confirmed). Zero on a healthy lane means "no revision was lost in
        # silence" — the typo path does not touch it, by design.
        "silent_revision_losses": silent_revision_loss_counts(),
        # #10602: the transport wait bound's OWN breach channel. `-32009`
        # "wait budget exceeded" refusals were emitted only to a best-effort
        # external analytics writer, so the health surface could report
        # `status: "ok"` while every search was being refused — measured
        # 2026-11-02T15:44Z. This is the in-process, always-present count.
        # It does NOT feed `status`: `degraded` stays reserved for an observed
        # probe failure (see `metrics`'s own note), so this is additive only.
        "wait_bound_breaches": wait_bound_breach_counts(),
        # The OTHER outcome of the same breach: NO refusal was substituted and
        # the caller was SERVED the handler's own result after the bound — the
        # timer may have fired and lost the race to a finished handler, or never
        # have fired at all. Invisible to the refusal channel above by
        # construction, and measured as a 401 at 20.27 s against a 10 s bound
        # with `wait_bound_breaches` flat. Additive only, and NOT part of the
        # #12477 window/verdict (see `record_wait_bound_starved`).
        "wait_bound_starved": wait_bound_starved_counts(),
        # #13173: what the ABANDONED dispatch did after a wait-bound refusal —
        # landed / failed / cancelled, by surface, outcome and tool/route. This
        # answers "how often does a refused write land?" from the product's own
        # data. Additive only; never folded into `status` or the #12477 window.
        "wait_bound_outcomes": wait_bound_outcome_counts(),
        # #10749: the counts above go FLAT when the clamp does its job (a clamped probe no longer
        # breaches the bound), so the refusal channel cannot report "health is degraded to
        # unknown". This is that channel's positive pair: how many health probes came back
        # UNOBSERVED on a clamped allowance WITH the setup-timeout spelling — ⛔ NOT simply "the
        # aggregate of `setup_timeout_clamped` AND `status="unknown"`", because a saturated worker
        # backlog also yields both of those while the clamp cost nothing, and the gate excludes it
        # deliberately (see `record_health_setup_clamp`). NOT a count of calls the clamp was
        # applied to either (which is essentially every one). `0` is a real zero (an unlabelled counter is
        # exported from registration), so "no clamp cost an observation" and "this build cannot
        # see clamps" stay distinguishable; `None` means the read itself failed. That asymmetry is
        # deliberate and is the body's own rule a few keys down: a `None`-on-unread counter is
        # never folded to `0`, because "an unread counter and a zero are different facts".
        "health_setup_clamped": health_setup_clamped_count(),
        # #9307 review F1: a DURABLE journal whose append could not prove the
        # record's position writes no layer-1 row (a replay heals it). Its own
        # key, so neither the failure counter nor the non-journal skip counter
        # has to over-claim: this one is the one that says "layer 1 is behind
        # the journal by N records".
        "record_position_unproven": record_position_unproven_count(),
        # #9548: the POSITIVE pair beside the three failure/decline keys above.
        # Without it `record_write_failures: {}` is equally consistent with "the
        # record is writing" and "no write was ever attempted" — the ambiguity
        # this P0 was closed on and reopened from. ⚠️ `metrics()` builds this dict
        # inline and has no snapshot read, so the ``None``-on-unread rule is NOT
        # implemented here: ``record_writes_applied`` is always an int, and
        # ``record_last_write_at`` is ``None`` only until this process's first
        # committed write. The all-or-``None`` snapshot lives in
        # ``hosted_api._record_health`` and is the surface to read when an unread
        # counter must not be mistaken for a zero.
        "record_writes_applied": record_write_applied_count(),
        "record_last_write_at": record_last_write_at(),
        # #7924 review P2: an audit event that reached no durable sink is
        # the same class of failure as a journal write, so it rides THIS
        # payload alongside ``journal_write_failures`` rather than a log line
        # nothing watches. Scope stated honestly: it is visible wherever
        # ``metrics()`` is served (``monitoring.serve_health``). The HOSTED
        # app exposes its own health dict and has no `/metrics` route, so a
        # drop there is counted here but not surfaced by that endpoint.
        "audit_fallback_drops": audit_fallback_drop_counts(),
        # #4095: an allowlist-dropped telemetry key is the same "signal with no
        # channel" class as the audit drop above, and #3821's counter had no
        # production reader at all. It rides THIS payload for the same reason:
        # the hosted app exposes no `/metrics` route, so `metrics()` (served by
        # the MCP `tortoise_health` tool and `monitoring.serve_health`) is where
        # the "always counts" guarantee becomes observable. Keyed by drop SITE
        # only — never by the dropped key names, which can be caller-supplied
        # (see `hosted_api._telemetry_drop_block`).
        "telemetry_drops": telemetry_drop_counts(),
        # #5328: a REFUSED control-plane offload is the same "signal with no
        # channel" class as the telemetry drop above — and for this seam the
        # loss is the WORK, not a label. #5840's counter answers the pool-rate
        # question with no op dimension, and the only op-keyed artifact is the
        # bounded ``_CP_OFFLOAD_RECORDS`` ring, which nothing reads in
        # production. Published HERE (not only on ``/metrics``) because the
        # hosted app exposes no ``/metrics`` route, so this is the surface the
        # fleet actually serves. Only genuine DROPS are counted; a bound miss
        # that left the work RUNNING is not one.
        "offload_refusals": control_plane_offload_refusal_counts(),
        # #9494: is the process serving the graph it IMPORTED, or the repo? A
        # long-lived server keeps the module graph it read at start, and the
        # only symptom of that was a symbol ImportError on an arbitrary later
        # call (`cannot import name '_ledger_record'`, measured: four servers,
        # the oldest 2d4h older than the symbol). `server_code.stale` is the
        # measurement the health surface was missing; it does NOT alter
        # `status`, which stays a liveness verdict about the graph being
        # served — a stale process is still serving, and degrading here would
        # turn an observability gap into a load-balancer outage.
        "server_code": _code_freshness.check(),
        "uptime": round(time.monotonic() - _start, 2),
    }


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        # Auth gate (#7395): require valid Bearer token in prod mode
        from tortoise.auth import require_auth, is_dev_mode  # lazy — #67  # noqa: I001
        if not is_dev_mode():
            headers = {k.lower(): v for k, v in self.headers.items()}
            if not require_auth(headers):
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "unauthorized"}).encode())
                return

        if self.path == "/health":
            self._handle_endpoint("health", lambda: json.dumps(metrics()).encode(),
                                  "application/json")
        elif self.path == "/metrics":
            self._handle_endpoint("metrics", generate_latest,
                                  "text/plain; version=0.0.4")
        else:
            self.send_response(404)
            self.end_headers()

    def _handle_endpoint(self, endpoint: str, body_fn, content_type: str):
        REQUEST_COUNT.labels(endpoint=endpoint).inc()
        with REQUEST_LATENCY.time():
            try:
                body = body_fn()
            except Exception:
                record_error()
                self.send_response(500)
                self.end_headers()
                return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # silence logs


def serve_health(port: int = 9090, bind: str = "127.0.0.1") -> None:
    """Standalone /health + /metrics HTTP server. Auth-gated in prod mode (#7395)."""
    HTTPServer((bind, port), _Handler).serve_forever()
