"""#14186 — ONE embedder seam: in-process | worker | external, plus bounded
micro-batching of query embeds.

WHY THIS EXISTS. The query's embedding runs *inside* the request, on the same
shared cores that serve everything else, and it costs 2-4 s there (measured;
``embed_encode`` is 2,078-4,003 ms inside a live search). Every comparable puts
that step behind a worker, a purpose-built index, or an API
(``docs/architecture/SCALING-ROADMAP.md`` §1 on branch
``plan-private-beta-scale``). The two gaps are **the same change**: to move the
encode out of the request you need a seam, and the seam is where batching
belongs — a batch is worthless without a queue, and a queue without a bound
trades tail latency for throughput.

THREE PROPERTIES THIS MODULE GUARANTEES, and the constraint each one serves.

1. **ONE interface, THREE backings, chosen by config** — ``TORTOISE_EMBED_BACKING``
   ∈ :data:`BACKINGS`. Every caller asks the seam; the backing decides *where*
   the work runs. Switching backings is an environment change and nothing else
   — no call site moves, no code changes, no redeploy of a different branch.
   ⛔ The seam deliberately does **not** pick a vendor: the external backing
   speaks a documented, vendor-neutral JSON contract (see
   :class:`ExternalBacking`), so an operator can point it at any provider and
   reverse the choice by unsetting one variable.

2. **Micro-batching with a HARD maximum wait.** Concurrent query embeds are
   coalesced into one encode, and the collection window is bounded from the
   moment the batch's first ticket is DEQUEUED — it is never extended by a
   later arrival. That is the whole point: *"batching improves efficiency but can worsen tail latency"*,
   and the bound is what stops a busy collector from turning a 40 ms wait into
   an unbounded one. A batch also fires early when it reaches
   :data:`DEFAULT_MAX_BATCH`. Both bounds are observable
   (:func:`seam_status`) and neither is a suggestion.

   ⛔ DEQUEUE, NOT SUBMISSION. Anchoring at the ticket's submission timestamp
   looks equivalent and is not: a ticket that waited in the queue while the
   PREVIOUS batch was encoding carries a submission time up to one encode in
   the past, so its deadline is already expired and the batch fires with ONE
   ticket — every time, under exactly the sustained load batching exists for.
   That made the window do nothing on the two backings whose window is non-zero
   (`worker`/`external`), while the 0 ms default coalesced correctly and hid it
   (#14186 review F1).

3. **p50/p95 per backing, exported.** An operator who moved the backing has no
   way to tell whether it helped without a distribution, and a mean over a
   bimodal latency profile answers the wrong question. See :func:`seam_status`,
   published on ``GET /health`` under ``embed_seam``.

WHAT IT DELIBERATELY DOES NOT DO.

* ⛔ **It does not change the intra-op thread pin** (#10296, #14186's
  contradiction test (c)). The coalescer runs encodes on ONE long-lived
  collector thread, and every backing calls ``ensure_embed_threads()`` on the
  thread that runs the forward pass — which is exactly the per-thread re-assert
  #10296 landed, not a new pin. The pin's number is untouched; moving the
  forward pass to a dedicated thread is a scheduling change whose effect must be
  MEASURED before any number moves.
* ⛔ **It does not derive or drop a record-truth vector** (#5004). The seam is a
  *router*: it returns the backing's vectors or None, and every existing
  decline/count path above it (``encode_for_row``'s bounded gate, the
  ``#13224`` write budget, ``embed_metering``) keeps owning those decisions.
  A backing that fails raises or returns None and the callers degrade exactly as
  they do today.
* ⛔ **It does not fall back silently.** A worker that will not start, or an
  external endpoint that times out, is a DECLINE with a named reason
  (:func:`last_decline`) — never a quiet second encode in-process. A silent
  fallback is how "we moved the embedder off the request path" becomes untrue
  while every dashboard says ok (the ``#7795`` class).
* ⛔ **No MCP/SDK surface change.** Nothing here adds a tool or a public SDK
  method; ``seam_status`` is a module function read by ``/health``.

DEFAULT POSTURE AND ROLLBACK. Both are stated per backing in
:data:`DEFAULT_MAX_WAIT_MS_FOR_BACKING` and in :func:`resolve_backing`:

* ``inprocess`` (the default) — the collection window is **0 ms**. A warm
  encode is 25-43 ms (#13224's measurement), so a 20 ms wait would be a
  *comparable* addition to the very latency it is meant to hide; delaying every
  query to batch it is a bad trade at that scale. With a 0 ms window the
  collector still coalesces **opportunistically**: whatever is already queued
  when the collector finishes the previous batch rides the next one, so a
  loaded process batches without an uncontended query ever waiting. This is
  continuous batching with no admission cost.
* ``worker`` / ``external`` — the window is :data:`DEFAULT_MAX_WAIT_MS` (20 ms),
  because there the marginal request cost is dominated by a round trip and
  20 ms is noise beside it.
* **Rollback is one variable.** ``TORTOISE_EMBED_BACKING=inprocess`` (or
  unsetting it — the default) returns the process to the pre-#14186 path on the
  next encode: same encode call, same thread pin, same decline semantics. The
  seam is on the path either way; nothing has to be reverted in code, and no
  state is left behind that a restart would need.

⛔ **KNOWN RESIDUAL — ONE ENCODE RUNS AT A TIME.** The collector is a single
thread and calls the backing from it, so concurrent queries are SERIALISED behind
the queue instead of running on N read-lane workers in parallel. For the shipped
configuration that is the intended change and not a compromise: the encoder is
pinned to ONE intra-op thread (#10296), so N concurrent encodes on a shared box
do not buy N× throughput — they buy N× contention, and the 2-4 s ``embed_encode``
this issue measures *is* that contention, on the same cores the event loop needs.
Serialising them behind a batch is the scheduling change; the 0.36 s/item figure
was measured on a single batched encode and is only reachable in this shape. It
IS a real ceiling, though, and it is stated rather than assumed away: a
multi-collector variant (N parallel encodes, batching per collector) is a
FOLLOW-UP TO BE GATED ON A MEASUREMENT, because on a wide, otherwise-idle box it
could win on wall time — and "could" is not a reason to ship it.
"""
from __future__ import annotations

import collections
import contextlib
import contextvars
import functools
import http.client
import inspect
import io
import json
import logging
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from typing import Any, Protocol

from .env_truthy import env_flag
from .query_refusal import QueryOmitted, RefusalChoice
from .query_refusal import current_read_signal as _current_read_signal
from .read_stages import current_encode_operation as _current_encode_operation

_logger = logging.getLogger(__name__)


class WriteEmbedBudgetExceeded(TimeoutError):
    """Raised when a bounded DERIVED write encode exceeds its wait budget (#16675).

    Distinct from an unbounded write timeout (``DEFAULT_TIMEOUT_S``): only raised
    when a caller opts into :func:`write_encode_budget` (or passes ``max_wait_s``
    to :func:`encode_texts`), so record-truth Point writes (``bounded=False``,
    #5004) and journal replays are never affected.
    """


class QueryEmbedBudgetExceeded(TimeoutError):
    """Raised when a bounded INTERACTIVE QUERY embed exceeds its wait budget (#16684).

    The dense leg declines cleanly and the search path records
    ``query_embed_budget_exceeded`` on its leg trace so the keyword-only result
    is explicitly disclosed (#13108) rather than silently returned.
    """


#: #16684 — the 3-lane priority vocabulary of the collector.
#: ``interactive_query`` is the query queue; the two WRITE lanes share the write
#: queue and are ordered ``interactive_write`` > ``background_capture`` with
#: bounded anti-starvation fairness.
PRIORITY_LANE_QUERY = "interactive_query"
PRIORITY_LANE_INTERACTIVE_WRITE = "interactive_write"
PRIORITY_LANE_BACKGROUND = "background_capture"
PRIORITY_LANES: tuple[str, ...] = (
    PRIORITY_LANE_QUERY,
    PRIORITY_LANE_INTERACTIVE_WRITE,
    PRIORITY_LANE_BACKGROUND,
)
WRITE_PRIORITY_LANES: tuple[str, ...] = (
    PRIORITY_LANE_INTERACTIVE_WRITE,
    PRIORITY_LANE_BACKGROUND,
)

#: #16684 — the write-lane context. Default ``interactive_write``: every
#: synchronous write (SDK/REST/MCP) is user-initiated unless a background
#: producer (``/v1/sessions`` capture) explicitly declares itself lower.
_WRITE_PRIORITY_LANE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "tortoise_embed_write_priority_lane",
    default=PRIORITY_LANE_INTERACTIVE_WRITE,
)


def current_write_priority_lane() -> str:
    """The priority lane for write embeds on this thread/context."""
    lane = _WRITE_PRIORITY_LANE.get()
    return lane if lane in WRITE_PRIORITY_LANES else PRIORITY_LANE_INTERACTIVE_WRITE


@contextlib.contextmanager
def write_priority_lane(lane: str):
    """Bind a write-embed priority lane for the duration of the block (#16684)."""
    if lane not in WRITE_PRIORITY_LANES:
        raise ValueError(
            f"unknown write priority lane {lane!r}; expected one of "
            f"{', '.join(WRITE_PRIORITY_LANES)}")
    token = _WRITE_PRIORITY_LANE.set(lane)
    try:
        yield lane
    finally:
        _WRITE_PRIORITY_LANE.reset(token)


@contextlib.contextmanager
def background_capture_lane():
    """Mark embeds in this block as background session capture (#16684)."""
    with write_priority_lane(PRIORITY_LANE_BACKGROUND):
        yield PRIORITY_LANE_BACKGROUND


@contextlib.contextmanager
def interactive_write_lane():
    """Mark embeds in this block as an interactive write (#16684)."""
    with write_priority_lane(PRIORITY_LANE_INTERACTIVE_WRITE):
        yield PRIORITY_LANE_INTERACTIVE_WRITE


def mark_interactive_write(fn):
    """Decorator: run ``fn`` in ``interactive_write`` unless already in background (#16684)."""
    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        if current_write_priority_lane() == PRIORITY_LANE_BACKGROUND:
            return fn(*args, **kwargs)
        with write_priority_lane(PRIORITY_LANE_INTERACTIVE_WRITE):
            return fn(*args, **kwargs)
    return _wrapped


def background_capture_embeds(fn):
    """Decorator: mark a (sync or async) capture entry point as background (#16684)."""
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def _async_wrapped(*args, **kwargs):
            with background_capture_lane():
                return await fn(*args, **kwargs)
        return _async_wrapped

    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        with background_capture_lane():
            return fn(*args, **kwargs)
    return _wrapped


#: #16684 — the interactive query-embed wait budget (seconds). Sized below the
#: 10 s transport wait bound so a saturated embed seam returns fast FTS +
#: structural results inside the request budget instead of 504ing, and further
#: capped by remaining read budget in :func:`resolve_query_embed_budget_s`.
QUERY_EMBED_BUDGET_S = 2.5
#: Time reserved inside the transport wait bound for the FTS + structural legs
#: and response assembly that must still run after the query embed declines.
#: 1.0 s keeps external encodes (~225 ms p50) feasible even when the read is
#: already late; the 2.0 s value clamped healthy ~8.5 s reads to the 0.05 s floor.
QUERY_EMBED_READ_RESERVE_S = 1.0
#: Time reserved for the LATE dense entity-key expansion pass, which runs after
#: the primary legs have already answered: the composed-query vector leg still
#: runs (VECTOR_LEG_BUDGET_MS = 500 ms) plus response assembly, so the tail
#: reserve keeps elapsed + budget + post-encode work inside the transport bound.
QUERY_EMBED_TAIL_RESERVE_S = 0.75
#: Floor for the remaining-read-budget cap (never zero: a zero wait would turn
#: a bound into an immediate decline with no attempt at the fast path).
QUERY_EMBED_BUDGET_FLOOR_S = 0.05

#: Per-call query-embed wait budget (#16684), read inside :func:`encode_query`.
#: ContextVar (like :data:`_WRITE_ENCODE_MAX_WAIT_S`) so test doubles and other
#: replacements of ``encode_query`` keep their single-argument call shape.
_QUERY_ENCODE_MAX_WAIT_S: contextvars.ContextVar[float | None] = (
    contextvars.ContextVar("tortoise_query_embed_max_wait_s", default=None)
)


@contextlib.contextmanager
def query_encode_budget(max_wait_s: float | None):
    """Bound ``encode_query`` total wait (queue + encode) within this block (#16684)."""
    token = _QUERY_ENCODE_MAX_WAIT_S.set(max_wait_s)
    try:
        yield
    finally:
        _QUERY_ENCODE_MAX_WAIT_S.reset(token)


#: Per-call write-lane wait budget set by ``embeddings.encode_for_row(..., bounded=True)``
#: so a contended write lane or host CPU steal cannot stall interactive creates past
#: ``_TRANSPORT_WAIT_BOUND_S`` (#16675). Read inside :func:`encode_texts` so test
#: doubles patching ``compute_embedding`` or ``encode_texts`` with single-arg lambdas
#: keep working unchanged.
_WRITE_ENCODE_MAX_WAIT_S: contextvars.ContextVar[float | None] = (
    contextvars.ContextVar("tortoise_write_embed_max_wait_s", default=None)
)


@contextlib.contextmanager
def write_encode_budget(max_wait_s: float | None):
    """Bound ``encode_texts`` total wait (queue + encode) within this block (#16675)."""
    token = _WRITE_ENCODE_MAX_WAIT_S.set(max_wait_s)
    try:
        yield
    finally:
        _WRITE_ENCODE_MAX_WAIT_S.reset(token)


def _observe_timing(method, *args) -> None:
    """Record one optional request-timing boundary; NEVER break the request."""
    if method is None:
        return
    try:
        method(*args)
    except Exception:  # pragma: no cover — defensive instrument boundary
        _logger.debug("embed seam: timing observation failed", exc_info=True)

# ── the closed vocabulary ─────────────────────────────────────────────────────

#: The in-process embedder — :class:`tortoise.embeddings.EmbeddingModel`. The
#: DEFAULT, and the behaviour every process had before #14186.
BACKING_INPROCESS = "inprocess"
#: A local worker PROCESS (:mod:`tortoise.embed_worker`) spoken to over a UNIX
#: socket. Same encoder, out of the serving process's address space and off its
#: GIL — the step that makes the API tier disposable (Track S1).
BACKING_WORKER = "worker"
#: A remote HTTP endpoint with a documented, vendor-neutral JSON contract.
BACKING_EXTERNAL = "external"

#: The closed set. An unknown value is REFUSED at resolve time with a warning,
#: never coerced — a typo'd backing that silently ran in-process would read as
#: "the migration is done" while nothing moved (the fail-open class
#: ``MEMORY.md`` records).
BACKINGS: tuple[str, ...] = (BACKING_INPROCESS, BACKING_WORKER, BACKING_EXTERNAL)

# ── configuration (all read per call, never frozen at import) ────────────────
#
# Per call, deliberately: a test, an operator's `fly ssh` shell, or a lane's
# bulk job can retarget the seam without a process restart, and a lever that
# only reaches the code at import time is not the lever this module documents
# (the #10296 lesson, one layer up).

ENV_BACKING = "TORTOISE_EMBED_BACKING"
ENV_MAX_WAIT_MS = "TORTOISE_EMBED_MAX_WAIT_MS"
ENV_MAX_BATCH = "TORTOISE_EMBED_MAX_BATCH"
ENV_TIMEOUT_S = "TORTOISE_EMBED_QUERY_TIMEOUT_S"
#: Where the worker listens. Default: a per-process path under the temp dir.
ENV_WORKER_SOCKET = "TORTOISE_EMBED_WORKER_SOCKET"
#: The interpreter the worker is spawned with. Default: the parent's own
#: ``sys.executable``, so the worker imports the SAME tortoise and the same
#: extras — a worker on a different interpreter is a different encoder, and
#: that divergence would present as "the vectors changed after we moved the
#: embedder" with no reason in it.
ENV_WORKER_PYTHON = "TORTOISE_EMBED_WORKER_PYTHON"
#: How long the CLIENT waits for a worker to become READY at start-up. It is a
#: separate budget from `ENV_TIMEOUT_S` on purpose — see
#: :data:`DEFAULT_WORKER_STARTUP_S` — because the two measure different things
#: and one number cannot honestly serve both.
ENV_WORKER_STARTUP_S = "TORTOISE_EMBED_WORKER_STARTUP_S"
ENV_EXTERNAL_URL = "TORTOISE_EMBED_EXTERNAL_URL"
ENV_EXTERNAL_TOKEN = "TORTOISE_EMBED_EXTERNAL_TOKEN"
ENV_EXTERNAL_MODEL = "TORTOISE_EMBED_EXTERNAL_MODEL"
#: #17024 — vendor-neutral request shape and pooling mode for the external
#: backing ("default", "openai", "cloudflare"; pooling defaults to "cls").
ENV_EXTERNAL_FORMAT = "TORTOISE_EMBED_EXTERNAL_FORMAT"
ENV_EXTERNAL_POOLING = "TORTOISE_EMBED_EXTERNAL_POOLING"
#: #17955 — external-backing resilience levers: bounded connect timeout,
#: fail-fast circuit breaker, and the query-budget fast-decline floor.
ENV_EXTERNAL_CONNECT_TIMEOUT_S = "TORTOISE_EMBED_EXTERNAL_CONNECT_TIMEOUT_S"
ENV_EXTERNAL_CIRCUIT_FAILURES = "TORTOISE_EMBED_EXTERNAL_CIRCUIT_FAILURES"
ENV_EXTERNAL_CIRCUIT_COOLDOWN_S = "TORTOISE_EMBED_EXTERNAL_CIRCUIT_COOLDOWN_S"
ENV_EXTERNAL_FAST_DECLINE_S = "TORTOISE_EMBED_EXTERNAL_FAST_DECLINE_S"
#: #17955 — bounded query-embed LRU/TTL cache and adaptive zero-timer
#: coalescing levers.
ENV_QUERY_CACHE_MAX_ENTRIES = "TORTOISE_EMBED_QUERY_CACHE_MAX_ENTRIES"
ENV_QUERY_CACHE_TTL_S = "TORTOISE_EMBED_QUERY_CACHE_TTL_S"
ENV_QUERY_CACHE_MAX_BYTES = "TORTOISE_EMBED_QUERY_CACHE_MAX_BYTES"
ENV_COALESCE_IDLE_BATCHES = "TORTOISE_EMBED_COALESCE_IDLE_BATCHES"
#: #16528 — the write lane's independent backpressure/backing levers. Every
#: lever is read per call, and every one is listed in SEAM_ENV_LEVERS so tests
#: clear it (the census row in tests/test_14186_embedder_seam_batching.py pins
#: this).
ENV_WRITE_BACKING = "TORTOISE_EMBED_WRITE_BACKING"
ENV_WRITE_EXTERNAL_URL = "TORTOISE_EMBED_WRITE_EXTERNAL_URL"
ENV_WRITE_EXTERNAL_TOKEN = "TORTOISE_EMBED_WRITE_EXTERNAL_TOKEN"
ENV_WRITE_EXTERNAL_MODEL = "TORTOISE_EMBED_WRITE_EXTERNAL_MODEL"
ENV_WRITE_EXTERNAL_FORMAT = "TORTOISE_EMBED_WRITE_EXTERNAL_FORMAT"
ENV_WRITE_EXTERNAL_POOLING = "TORTOISE_EMBED_WRITE_EXTERNAL_POOLING"
ENV_WRITE_CHUNK_SIZE = "TORTOISE_EMBED_WRITE_CHUNK_SIZE"
ENV_WRITE_HOST_BACKPRESSURE = "TORTOISE_EMBED_WRITE_HOST_BACKPRESSURE"
ENV_WRITE_YIELD_MS = "TORTOISE_EMBED_WRITE_YIELD_MS"
#: #16529 (D1 Option A Slice 2) — opt-in bounded async write-embedding queue.
#: Default OFF so every existing write path keeps its synchronous default.
ENV_WRITE_ASYNC = "TORTOISE_EMBED_WRITE_ASYNC"
ENV_WRITE_QUEUE_MAX = "TORTOISE_EMBED_WRITE_QUEUE_MAX"
#: #16684 — write-lane anti-starvation fairness levers.
ENV_WRITE_PRIORITY_BURST = "TORTOISE_EMBED_WRITE_PRIORITY_BURST"
ENV_WRITE_BACKGROUND_AGE_S = "TORTOISE_EMBED_WRITE_BACKGROUND_AGE_S"

#: EVERY lever this module reads, in one place. ``tests/conftest.py`` clears this
#: tuple between tests, so a lever that is added without being listed here leaks
#: into the next test — and a leaked ``TORTOISE_EMBED_BACKING=worker`` makes every
#: later ``compute_embeddings`` skip its local-model check and try to spawn a
#: process, which presents as a scatter of unrelated failures rather than one
#: (review F8: ``ENV_WORKER_STARTUP_S`` was missing from a hand-written list).
#: A row pins this tuple against the module's own ``ENV_*`` constants, so the list
#: cannot drift silently.
SEAM_ENV_LEVERS: tuple[str, ...] = (
    ENV_BACKING,
    ENV_MAX_WAIT_MS,
    ENV_MAX_BATCH,
    ENV_TIMEOUT_S,
    ENV_WORKER_SOCKET,
    ENV_WORKER_PYTHON,
    ENV_WORKER_STARTUP_S,
    ENV_EXTERNAL_URL,
    ENV_EXTERNAL_TOKEN,
    ENV_EXTERNAL_MODEL,
    ENV_EXTERNAL_FORMAT,
    ENV_EXTERNAL_POOLING,
    ENV_EXTERNAL_CONNECT_TIMEOUT_S,
    ENV_EXTERNAL_CIRCUIT_FAILURES,
    ENV_EXTERNAL_CIRCUIT_COOLDOWN_S,
    ENV_EXTERNAL_FAST_DECLINE_S,
    ENV_QUERY_CACHE_MAX_ENTRIES,
    ENV_QUERY_CACHE_TTL_S,
    ENV_QUERY_CACHE_MAX_BYTES,
    ENV_COALESCE_IDLE_BATCHES,
    ENV_WRITE_BACKING,
    ENV_WRITE_EXTERNAL_URL,
    ENV_WRITE_EXTERNAL_TOKEN,
    ENV_WRITE_EXTERNAL_MODEL,
    ENV_WRITE_EXTERNAL_FORMAT,
    ENV_WRITE_EXTERNAL_POOLING,
    ENV_WRITE_CHUNK_SIZE,
    ENV_WRITE_HOST_BACKPRESSURE,
    ENV_WRITE_YIELD_MS,
    ENV_WRITE_ASYNC,
    ENV_WRITE_QUEUE_MAX,
    ENV_WRITE_PRIORITY_BURST,
    ENV_WRITE_BACKGROUND_AGE_S,
    # Read by the WORKER process, not by this module
    # (``tortoise.embed_worker.ENV_WORKER_REQUIRE_PEER``), and listed here because
    # this tuple is the env-lever CENSUS the test fixture clears — a lever the
    # worker honours is still a lever that can leak between tests.
    "TORTOISE_EMBED_WORKER_REQUIRE_PEER",
)

#: The interactive-traffic collection window (ms) for the backings where a round
#: trip dominates. SCALING-ROADMAP §1 quotes "small micro-batches for interactive
#: traffic … a hard maximum batch wait"; the issue's own example bound is
#: "<= 50 ms". 20 ms is inside it and is a small fraction of the 2-4 s encode it
#: batches — the point of the number is that the tail it adds is BOUNDED and
#: visible, not that it is zero.
DEFAULT_MAX_WAIT_MS = 20.0

#: #17955 — bounded query-embed LRU/TTL cache defaults. The cache key includes
#: the backing identity (backing name + external URL/model/format/pooling or
#: the local model identity) and the whitespace-normalised query, so it cannot
#: leak a vector across models/pooling/format changes or tenants. 512 entries
#: and 10 MB are deliberately small beside the 432 MB model; the byte cap is
#: enforced on estimated stored size so a long query cannot balloon RSS.
DEFAULT_QUERY_CACHE_MAX_ENTRIES = 512
DEFAULT_QUERY_CACHE_TTL_S = 300.0
DEFAULT_QUERY_CACHE_MAX_BYTES = 10_000_000

#: #17955 — after this many consecutive singleton query batches (no peer
#: coalesced), the collector switches to zero-timer firing until a multi-ticket
#: batch is observed again. This removes the avoidable 20 ms collection wait
#: when interactive concurrency is ~1 without disabling batching under load.
DEFAULT_COALESCE_IDLE_BATCHES = 3

#: #17955 — external-backing resilience defaults. A connect attempt is bounded
#: separately from the read budget; consecutive transport/5xx failures open a
#: cooldown circuit; and a query budget below the fast-decline floor is declined
#: without issuing a doomed HTTP call (external measured ~139 ms p50, ~298 ms
#: p95). Every value is vendor-neutral and overridable per call.
DEFAULT_EXTERNAL_CONNECT_TIMEOUT_S = 2.0
DEFAULT_EXTERNAL_CIRCUIT_FAILURES = 3
DEFAULT_EXTERNAL_CIRCUIT_COOLDOWN_S = 5.0
DEFAULT_EXTERNAL_FAST_DECLINE_S = 0.15

#: The per-backing window. See the module docstring's "DEFAULT POSTURE".
DEFAULT_MAX_WAIT_MS_FOR_BACKING: dict[str, float] = {
    # ⛔ 0 is not "batching disabled" — it is "do not DELAY for a batch". The
    # collector still drains whatever arrived while the previous encode ran, so
    # a loaded process coalesces and an idle one never waits. A 20 ms window
    # here would be a comparable addition to the 25-43 ms warm encode it hides.
    BACKING_INPROCESS: 0.0,
    BACKING_WORKER: DEFAULT_MAX_WAIT_MS,
    BACKING_EXTERNAL: DEFAULT_MAX_WAIT_MS,
}

#: The largest batch a single encode call will carry. Matches the encoder's own
#: historical ``batch_size`` default (32) and the 32-in-11.6 s measurement the
#: issue quotes (0.36 s/item). A larger batch raises per-item tail latency
#: without improving the per-item cost, so this is a ceiling, not a target.
DEFAULT_MAX_BATCH = 32

#: Cloudflare Workers AI rejects a request carrying more than 100 items.
_CLOUDFLARE_MAX_BATCH = 100

#: #16528 — write chunks sent through the low-priority lane. Small enough that
#: an arriving query waits at most ONE chunk's encode before preempting, large
#: enough to amortize the encoder's per-call overhead. Clamped to 1..max_batch.
DEFAULT_WRITE_CHUNK_SIZE = 8

#: #16684 — anti-starvation fairness for the write priority lanes. At most this
#: many consecutive interactive batches may run while a background_capture chunk
#: waits; after that (or once the oldest background ticket ages past
#: :data:`DEFAULT_WRITE_BACKGROUND_AGE_S`) one background chunk is promoted.
DEFAULT_WRITE_PRIORITY_BURST = 4
DEFAULT_WRITE_BACKGROUND_AGE_S = 5.0

#: #16528 — how long a write chunk yields to the host when the capacity snapshot
#: reports CPU starvation (``cpu-steal`` / ``cgroup-throttled`` /
#: ``load-above-cpus``). Bounded so a sustained overload cannot starve writes;
#: the wait is on ``_wakeup`` so an arriving query wakes it immediately.
DEFAULT_WRITE_YIELD_MS = 250.0

#: The exact host-starvation reasons #16516 gates background capture intake on.
#: Reused verbatim so the two backpressure paths cannot drift apart.
WRITE_HOST_OVERLOAD_REASONS: frozenset[str] = frozenset({
    "cpu-steal", "cgroup-throttled", "load-above-cpus"})

#: How long a query embed may take ONCE THE BATCH HAS FIRED. Bounds the worker
#: and external backings, which can otherwise hang on a dead socket or a stalled
#: provider; the in-process backing keeps today's unbounded behaviour because a
#: forward pass it cannot interrupt anyway would only turn into "we abandoned a
#: vector that was about to arrive" (#5004's class).
#: ⛔ This is a REQUEST budget. It does NOT bound start-up: a worker pays the
#: cold import and the model load before it is ready (#13674), which no 30 s
#: request budget can cover, so start-up has its own lever
#: (:data:`ENV_WORKER_STARTUP_S`). Conflating the two is what made the FIRST
#: query after every worker boot decline — see
#: :meth:`WorkerBacking._ensure_started`.
DEFAULT_TIMEOUT_S = 30.0

#: How long the client waits for a worker to become READY. The worker publishes
#: readiness by CREATING its socket only after its encoder is loaded
#: (``embed_worker._preload_encoder``), so the client's wait is the boot cost.
#: That cost is the cold import the worker exists to move out of the serving
#: process — 156.5 s, measured in #13674 — plus ``EmbeddingModel``'s own load
#: bound (``embeddings._LOAD_TIMEOUT_S``, 300 s), because a socket that exists
#: means the encoder finished loading, not merely that the module imported. 600 s
#: covers both terms with headroom; a budget below their sum would convert a slow
#: but HEALTHY boot into the exact decline this lever exists to remove.
DEFAULT_WORKER_STARTUP_S = 600.0

#: How many observations each latency reservoir keeps. Enough for a useful p95
#: (a p95 over fewer than ~100 samples is an interpolation, not a measurement)
#: and small enough that the memory is a rounding error against a 432 MB model.
LATENCY_WINDOW = 512

# ── ceilings for the levers that bound a WAIT ───────────────────────────────
#
# ⛔ FLOORED IS NOT ENOUGH — a lever that is only floored accepts ``inf``, and
# ``inf`` is the exact value that turns a bound into a park (review F1 at
# ``76e58a21bb``). ``_env_float`` refuses anything non-finite outright; these
# ceilings exist for the finite-but-absurd value (``1e9``), which is the same
# park with a longer fuse. Each ceiling is stated against something measured, not
# picked as a round number.

#: The collection window (ms). Two orders of magnitude above the 20 ms default and
#: well above the issue's "<= 50 ms" posture: past a minute the window is no
#: longer batching interactive traffic, it is shelving it. ``submit``'s valve is
#: ``window + budget + slack``, so an unbounded window is an unbounded TICKET wait.
MAX_WAIT_MS_CEILING = 60_000.0

#: One fired request's round trip (s). An hour: beyond any provider answer, and
#: short of the ``inf`` that would let ``sock.settimeout`` / an ``urlopen`` bound
#: outlive the process it is supposed to protect.
TIMEOUT_S_CEILING = 3_600.0

#: A worker's boot budget (s). A cold import plus a model load was measured at
#: 156.5 s + <= 300 s (#13674), so the 600 s default already carries headroom; a
#: day is two orders past that, and anything longer only means a read parked for
#: the life of the process when the boot never completes.
WORKER_STARTUP_S_CEILING = 86_400.0


# ── small total helpers ──────────────────────────────────────────────────────


#: Refusals already reported, keyed ``(lever, raw value)``.
#:
#: ⛔ ONE REFUSAL IS ONE LINE, NOT ONE PER READ (review P3 at ``5e2ae31a``).
#: :func:`seam_status` resolves EVERY backing's window on every call — three
#: ``BACKINGS`` plus the configured one again, then ``max_batch`` and
#: ``timeout_s`` — and ``/health`` is the endpoint a load balancer polls, so a
#: single malformed ``TORTOISE_EMBED_MAX_WAIT_MS`` emitted four WARNING lines per
#: poll, forever. The latch is on the WARNING only: the parse stays total and no
#: resolved value is cached, so a corrected lever takes effect on the next read
#: and a still-bad one keeps returning its default.
_REFUSAL_WARNED: set[tuple[str, str]] = set()


def _warn_refusal(name: str, raw: str, message: str, *args: Any) -> None:
    """Log a lever refusal once per ``(lever, raw value)`` for this process.

    :func:`reset_seam` clears the latch, which is what keeps it from leaking
    across tests. A benign race (two threads both missing the key) can duplicate
    one line; that is the direction to fail in — a lost warning would hide the
    refusal the operator needs.
    """
    key = (name, raw)
    if key in _REFUSAL_WARNED:
        return
    _REFUSAL_WARNED.add(key)
    _logger.warning(message, *args)


def _env_float(name: str, default: float, *, minimum: float = 0.0,
               maximum: float | None = None) -> float:
    """Read a float lever, refusing an unusable value with a warning.

    TOTAL: an unparseable value falls back to ``default`` and says so. Silently
    coercing ``"20ms"`` to 0 would disable the very bound this module exists to
    enforce, and the operator would have no way to see that.

    ⛔ NOT-FINITE IS UNUSABLE, AND IT IS THE DANGEROUS SHAPE (review F1 at
    ``76e58a21bb``). ``float("inf")`` satisfies any ``>= minimum`` test and is not
    NaN, so the guard this replaces (``not (value >= minimum) or value != value``)
    ACCEPTED ``TORTOISE_EMBED_MAX_WAIT_MS=inf``: the collector's
    ``deadline = ... + window_s`` became infinite, so a lone query's batch could
    only ever fire on ``max_batch``, and ``submit``'s valve parked the caller
    effectively forever — the unbounded wait the issue's contradiction test (a)
    makes unshippable, reachable by one typo. Hence ``math.isfinite`` (which also
    covers NaN, since ``isfinite(nan)`` is False) AND a ``maximum``: a finite but
    absurd value is the same park with a longer fuse.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        value = -1.0
    if not math.isfinite(value) or not (value >= minimum) or \
            (maximum is not None and value > maximum):
        _warn_refusal(
            name, raw,
            "%s=%r is not a finite number >= %s%s — using the default %s",
            name, raw, minimum,
            "" if maximum is None else f" (and <= {maximum})", default)
        return default
    return value


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    """Integer twin of :func:`_env_float` — same total, same refusal."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        value = 0
    if value < minimum:
        _warn_refusal(
            name, raw,
            "%s=%r is not an integer >= %s — using the default %s",
            name, raw, minimum, default)
        return default
    return value


def resolve_backing() -> str:
    """The active backing name, from ``TORTOISE_EMBED_BACKING``.

    Unset ⇒ :data:`BACKING_INPROCESS` (the pre-#14186 path). An unknown value is
    REFUSED and the default applies, with a WARNING naming it: a typo must not
    be able to present as "the seam is deployed" while the encode is still in the
    request.
    """
    raw = os.environ.get(ENV_BACKING)
    if raw is None or not raw.strip():
        return BACKING_INPROCESS
    value = raw.strip().lower()
    if value not in BACKINGS:
        _logger.warning(
            "%s=%r is not one of %s — refusing it and running %s (#14186)",
            ENV_BACKING, raw, "/".join(BACKINGS), BACKING_INPROCESS)
        return BACKING_INPROCESS
    return value


def resolve_write_backing() -> str:
    """The write lane's backing — ``TORTOISE_EMBED_WRITE_BACKING`` or the query one.

    Unset/blank inherits :func:`resolve_backing`. An unknown value is REFUSED
    with a warning and inherits the query backing, never silently coerced to a
    different encoder (#7795's no-silent-fallback contract). ``external`` is the
    one asymmetric case: writes run over HTTP without queueing behind the local
    query ONNX pass, and the write-specific URL/token/model levers fall back to
    the query external ones per field.
    """
    raw = os.environ.get(ENV_WRITE_BACKING)
    if raw is None or not raw.strip():
        return resolve_backing()
    value = raw.strip().lower()
    if value not in BACKINGS:
        _logger.warning(
            "%s=%r is not one of %s — refusing it and inheriting %s (#16528)",
            ENV_WRITE_BACKING, raw, "/".join(BACKINGS), resolve_backing())
        return resolve_backing()
    return value


def encodes_in_process() -> bool:
    """Does the seam run its forward pass in THIS process? (#14186 review F5)

    ``True`` for ``inprocess`` (the default) and ``False`` for ``worker`` /
    ``external``. It resolves the LEVER only — it constructs no backing and
    retires no collector — so a boot path can ask it without side effects.
    ⛔ THE ONE QUESTION THE EAGER LOADS ASK. ``hosted_api``'s lifespan pre-warm and
    ``sdk``'s engine-init kick both exist to make the IN-PROCESS forward pass warm.
    With the encoder elsewhere they buy nothing and cost exactly what the migration
    exists to remove: 432 MB resident in the serving process (3.66 GB with two
    overlapping loads, #13674), on top of the worker's own copy.

    ⛔ DELIBERATELY NOT APPLIED INSIDE ``EmbeddingModel.start_warm_up``. The write
    and read readiness paths read that call's return value as "is a load in
    flight"; answering ``None`` there would convert a healthy LOCAL load into a
    decline on a deployment that still uses the in-process encoder for some path
    (the documented ``fallback_snapshot`` residual). Gate the eager KICKS, not the
    primitive.

    ⛔ AND IT IS APPLIED ONE LAYER EARLIER TOO (review P1): both readiness bounds
    consult it before anything else, because they exist to bound a LOCAL load and
    with the encoder elsewhere their only effect was to start that load and then
    decline the write/read that triggered it — a vectorless row or a keyword-only
    read on a deployment whose encoder was healthy. ⛔ THE TWO ANSWERS DIFFER
    (review P2, cycle 5): the READ bound answers ``None`` (ready) — every read is
    a round trip, which :func:`backing_booting` can start and wait for — while the
    WRITE bound answers ``backing_cold`` while the backing BOOTS, because a
    bounded write may not pay a boot (#4055/#13224). Both are decided above the
    ``TORTOISE_EMBEDDER_WARMUP`` opt-out, which is a statement about a local
    background lane, not about where the encoder lives.

    ⛔ WHAT IT DOES NOT COVER (review P2): the residual paths that still encode
    in-process and call ``EmbeddingModel.get()`` synchronously —
    ``entity_resolver`` / ``cross_lens`` arrive through ``_encode``, not through
    the seam — so with a worker backing those pay the cold load on the request
    thread instead of at boot. Documented in ``docs/infra-runbook.md`` §4.1.1e;
    routing them through the seam is a behaviour change, not a gate.
    """
    return resolve_backing() == BACKING_INPROCESS


def write_encodes_in_process() -> bool:
    """Does the WRITE lane run its forward pass in THIS process? (#16528)

    Mirrors :func:`encodes_in_process` on the write-lane backing lever so an
    independent ``external`` write backing does not get gated on a missing local
    model, and an independent ``inprocess`` write backing is still bounded.
    """
    return resolve_write_backing() == BACKING_INPROCESS


def resolve_max_wait_ms(backing: str | None = None) -> float:
    """The collection window in ms — the operator's lever, else the backing default."""
    name = backing if backing is not None else resolve_backing()
    default = DEFAULT_MAX_WAIT_MS_FOR_BACKING.get(name, DEFAULT_MAX_WAIT_MS)
    return _env_float(ENV_MAX_WAIT_MS, default, minimum=0.0,
                      maximum=MAX_WAIT_MS_CEILING)


def resolve_max_batch() -> int:
    """The ceiling on one encode's batch length."""
    return _env_int(ENV_MAX_BATCH, DEFAULT_MAX_BATCH, minimum=1)


def resolve_write_chunk_size() -> int:
    """The maximum texts per write chunk — ``TORTOISE_EMBED_WRITE_CHUNK_SIZE``.

    Default 8, clamped to ``1..resolve_max_batch()``. A value below 1 becomes 1
    and a value above max_batch becomes max_batch (an explicit clamp, not a
    fallback to the default: the lever is a BOUND, so the safe direction is
    always the tighter one). A non-integer is refused with the usual warning.
    """
    max_batch = resolve_max_batch()
    raw = os.environ.get(ENV_WRITE_CHUNK_SIZE)
    if raw is None or not raw.strip():
        return max(1, min(DEFAULT_WRITE_CHUNK_SIZE, max_batch))
    try:
        value = int(raw.strip())
    except ValueError:
        _warn_refusal(
            ENV_WRITE_CHUNK_SIZE, raw,
            "%s=%r is not an integer — using the default %s",
            ENV_WRITE_CHUNK_SIZE, raw, DEFAULT_WRITE_CHUNK_SIZE)
        value = DEFAULT_WRITE_CHUNK_SIZE
    return max(1, min(value, max_batch))


def resolve_write_host_backpressure() -> bool:
    """Whether the write lane yields under host CPU starvation (#16528)."""
    return env_flag(ENV_WRITE_HOST_BACKPRESSURE, True)


def resolve_write_yield_ms() -> float:
    """The bounded host-overload yield for a write chunk (#16528)."""
    return _env_float(
        ENV_WRITE_YIELD_MS, DEFAULT_WRITE_YIELD_MS, minimum=0.0,
        maximum=MAX_WAIT_MS_CEILING)


def resolve_write_async_enabled() -> bool:
    """Whether the async write-embedding queue is armed (#16529).

    OFF by default (``TORTOISE_EMBED_WRITE_ASYNC`` unset/falsy): every write path
    keeps its synchronous default byte-for-byte.
    """
    return env_flag(ENV_WRITE_ASYNC, False)


def resolve_write_priority_burst() -> int:
    """Consecutive interactive batches allowed before a background chunk runs (#16684)."""
    return _env_int(
        ENV_WRITE_PRIORITY_BURST, DEFAULT_WRITE_PRIORITY_BURST, minimum=1)


def resolve_write_background_age_s() -> float:
    """Age at which the oldest background ticket is promoted (#16684)."""
    return _env_float(
        ENV_WRITE_BACKGROUND_AGE_S, DEFAULT_WRITE_BACKGROUND_AGE_S, minimum=0.0,
        maximum=MAX_WAIT_MS_CEILING / 1000.0)


def resolve_query_embed_budget_s(*, reserve_s: float | None = None) -> float:
    """Budget for an interactive query embed, capped by remaining read budget (#16684).

    Reads the bound :class:`~tortoise.read_stages.ReadStages` timeline when one
    exists and subtracts elapsed time plus ``reserve_s`` (default
    :data:`QUERY_EMBED_READ_RESERVE_S`) from the transport wait bound (10 s), so a
    search that already spent most of its budget does not spend 2.5 s more on a
    saturated embed seam. The late dense entity-key expansion passes
    :data:`QUERY_EMBED_TAIL_RESERVE_S` (post-encode vector leg + response
    assembly), so healthy external encodes are not clamped to the 0.05 s floor
    after ~8 s while still leaving time for the remaining leg inside the bound.
    Unbound callers (CLI/tests/direct SDK) receive the plain
    :data:`QUERY_EMBED_BUDGET_S`.

    #17955: this stays a BUDGET (floored at 0.05 s for the local backings);
    :func:`encode_query` / :func:`encode_read_texts` fast-decline an external
    call whose remaining budget is below ``TORTOISE_EMBED_EXTERNAL_FAST_DECLINE_S``
    (default 0.15 s) without opening a doomed HTTP request, after the query
    cache has been checked.
    """
    budget = float(QUERY_EMBED_BUDGET_S)
    reserve = (QUERY_EMBED_READ_RESERVE_S if reserve_s is None
               else max(0.0, float(reserve_s)))
    try:
        from . import mcp_auth, read_stages

        stages = read_stages.current_stages()
        if stages is not None:
            transport_bound = float(
                getattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 10.0))
            remaining = transport_bound - stages.elapsed_s() - reserve
            budget = min(budget, remaining)
    except Exception:  # pragma: no cover — a budget read must never break a read
        pass
    return max(float(QUERY_EMBED_BUDGET_FLOOR_S), budget)


def resolve_query_cache_max_entries() -> int:
    """Maximum entries kept in the bounded query-embed LRU/TTL cache (#17955)."""
    return _env_int(
        ENV_QUERY_CACHE_MAX_ENTRIES, DEFAULT_QUERY_CACHE_MAX_ENTRIES,
        minimum=1)


def resolve_query_cache_ttl_s() -> float:
    """TTL for a cached query embedding, in seconds (#17955)."""
    return _env_float(
        ENV_QUERY_CACHE_TTL_S, DEFAULT_QUERY_CACHE_TTL_S, minimum=0.0,
        maximum=86_400.0)


def resolve_query_cache_max_bytes() -> int:
    """Memory cap for the query-embed cache, in estimated bytes (#17955)."""
    return _env_int(
        ENV_QUERY_CACHE_MAX_BYTES, DEFAULT_QUERY_CACHE_MAX_BYTES, minimum=1)


def resolve_coalesce_idle_batches() -> int:
    """Singleton batches before adaptive zero-timer firing (#17955).

    ``0`` disables the adaptive bypass and restores the fixed window. The
    default of 3 means three consecutive single-ticket batches (no peer
    coalesced) switch the collector to immediate firing; a multi-ticket batch
    resets the streak and re-arms the configured window.
    """
    return _env_int(
        ENV_COALESCE_IDLE_BATCHES, DEFAULT_COALESCE_IDLE_BATCHES, minimum=0)


def resolve_external_connect_timeout_s() -> float:
    """Bounded connect timeout for the external embedder (#17955)."""
    return _env_float(
        ENV_EXTERNAL_CONNECT_TIMEOUT_S, DEFAULT_EXTERNAL_CONNECT_TIMEOUT_S,
        minimum=0.05, maximum=60.0)


def resolve_external_circuit_failures() -> int:
    """Consecutive external failures before the circuit opens; 0 disables."""
    return _env_int(
        ENV_EXTERNAL_CIRCUIT_FAILURES, DEFAULT_EXTERNAL_CIRCUIT_FAILURES,
        minimum=0)


def resolve_external_circuit_cooldown_s() -> float:
    """Seconds an open external circuit refuses calls before probing again."""
    return _env_float(
        ENV_EXTERNAL_CIRCUIT_COOLDOWN_S, DEFAULT_EXTERNAL_CIRCUIT_COOLDOWN_S,
        minimum=0.0, maximum=3_600.0)


def resolve_external_fast_decline_s() -> float:
    """Query budget below which an external call is declined without a request."""
    return _env_float(
        ENV_EXTERNAL_FAST_DECLINE_S, DEFAULT_EXTERNAL_FAST_DECLINE_S,
        minimum=0.0, maximum=5.0)


def resolve_write_queue_max() -> int:
    """The async write-embedding queue bound (#16529), default 1024."""
    from .embed_write_queue import DEFAULT_QUEUE_MAX

    return _env_int(ENV_WRITE_QUEUE_MAX, DEFAULT_QUEUE_MAX, minimum=1)


def _write_host_overloaded() -> bool:
    """True when #16516's capacity snapshot names host CPU starvation.

    Fail-open on any monitoring error: an unreadable snapshot names no reason,
    exactly like ``hosted_api._capture_intake_host_overloaded``.
    """
    try:
        from . import monitoring

        reasons = monitoring.capacity_snapshot().get("reasons") or []
        return any(reason in WRITE_HOST_OVERLOAD_REASONS for reason in reasons)
    except Exception:  # noqa: BLE001, RUF100 — fail-open, never block writes
        return False


def resolve_timeout_s() -> float:
    """The bound on one fired request's round trip (worker / external)."""
    return _env_float(ENV_TIMEOUT_S, DEFAULT_TIMEOUT_S, minimum=0.1,
                      maximum=TIMEOUT_S_CEILING)


def resolve_worker_startup_s() -> float:
    """The bound on a worker BECOMING READY — not on a request answering it.

    Kept distinct from :func:`resolve_timeout_s` because the quantities differ by
    an order of magnitude: a warm request is milliseconds, a boot is the cold
    import plus the model load (#13674). A single lever cannot bound both without
    either parking a read for the boot cost or declining a healthy worker on a
    request-sized budget.
    """
    return _env_float(
        ENV_WORKER_STARTUP_S, DEFAULT_WORKER_STARTUP_S, minimum=1.0,
        maximum=WORKER_STARTUP_S_CEILING)


#: Slack added to a ticket's delivery bound, on top of the phase budget it guards:
#: it covers the fire itself and ordinary scheduling jitter, not a second wait.
_TICKET_WAIT_SLACK_S = 1.0


def resolve_ticket_wait_s(timeout_s: float,
                          backing: EmbeddingBacking | None = None, *,
                          write_lane: bool = False) -> float:
    """How long ONE ticket may wait for its batch to FIRE — sized per PHASE.

    ⛔ SAME LESSON AS :data:`ENV_WORKER_STARTUP_S`, ONE LAYER OUT. ``submit``
    waits for a batch to fire, and while a ``worker`` backing is still BOOTING
    the encode that will fire it is inside :meth:`WorkerBacking._ensure_started`
    — legally paying the cold import plus the model load (#13674). Bounding that
    wait by the REQUEST budget abandoned the ticket after ~31 s of a boot that
    may take 600 s, so the first query after every worker boot declined on a
    healthy worker: the very failure the startup lever was split off to remove,
    left in the layer the caller actually blocks in.

    So the bound is ``window + (start-up budget while a boot is in flight, else
    the request budget) + slack``. It stays BOUNDED in both phases — the issue's
    contradiction test (a) is untouched — and the tight backstop is kept for the
    steady state, where a wedged collector must not be able to park a read lane
    worker for a boot's worth of seconds (#13528).

    This is a helper rather than arithmetic inside ``submit`` so that no caller
    can re-introduce a single ceiling by passing the wrong budget: the backing in
    use is ASKED what phase it is in (:meth:`WorkerBacking.startup_pending`), and
    a backing that does not implement it is answered with the request budget.

    ⛔ THE BACKING IS PEEKED, NEVER RESOLVED. :func:`active_backing` CONSTRUCTS a
    backing on first use and retires the collector it replaces — calling it from
    ``submit`` retired the very collector holding the ticket, which then declined
    a perfectly healthy query. Sizing a bound is a READ, so it reads.
    """
    if write_lane:
        window_s = max(resolve_max_wait_ms(resolve_write_backing()), 0.0) / 1000.0
        try:
            booting = (backing_booting(backing) if backing is not None
                       else write_backing_booting())
        except Exception:
            # A phase-probe error is not a boot; it must not fail the bound
            # calculation before a ticket is even queued (#16528 review P3).
            _logger.warning(
                "embed seam: write backing boot probe failed while sizing a "
                "ticket valve — using the request budget (#16528)",
                exc_info=True)
            booting = False
    else:
        window_s = max(resolve_max_wait_ms(), 0.0) / 1000.0
        try:
            booting = backing_booting(backing)
        except Exception:
            _logger.warning(
                "embed seam: query backing boot probe failed while sizing a "
                "ticket valve — using the request budget (#16528)",
                exc_info=True)
            booting = False
    budget_s = resolve_worker_startup_s() if booting else timeout_s
    return window_s + budget_s + _TICKET_WAIT_SLACK_S


def backing_booting(backing: EmbeddingBacking | None = None) -> bool:
    """Whether the NEXT encode would pay a BACKING BOOT — a READ, never a resolve.

    ``True`` only when a ``worker`` boot is in flight (or about to be paid, which
    is the same wait for this question): a warm worker is ``False``, and
    ``external`` is ``False`` because a round trip has no boot. The configured
    lever is also read, so a lever that has just moved to ``worker`` while the
    live backing is still the old one answers ``True`` — the next encode pays the
    whole boot.

    ⛔ WHY IT IS PUBLIC. Two callers must ask the same question with the same
    answer: :func:`resolve_ticket_wait_s` (sizing a ticket's bound) and
    ``EmbeddingModel.await_write_ready_reason`` (deciding whether a bounded write
    declines or proceeds, #14186). A second copy of this logic is how one of them
    ends up believing a warm worker is cold — which stored no derived vector for
    the life of the process instead of for a boot (review P2).

    ⛔ THE BACKING IS PEEKED, NEVER RESOLVED. :func:`active_backing` CONSTRUCTS a
    backing on first use and retires the collector it replaces, so a health or
    readiness read must not use it.
    """
    candidate = backing if backing is not None else _peek_backing()
    pending = getattr(candidate, "startup_pending", None)
    if backing is not None:
        # ⛔ AN EXPLICIT SUBJECT IS ANSWERED AS ITSELF. The ticket valve asks about
        # the backing that will FIRE its batch, and that is this object whether or
        # not it is the configured one — the phase, not the lever, is the question.
        return bool(pending is not None and pending())
    if candidate is None:
        # Nothing constructed yet: the configured name is the only evidence about
        # which phase the FIRST encode will pay.
        return resolve_backing() == BACKING_WORKER
    if _injected is not None:
        # ⛔ AN INJECTED BACKING IS WHAT THE NEXT ENCODE USES (review P3, cycle 5).
        # `active_backing` returns `_injected` before it consults the lever, so the
        # configured name says nothing about this process's next encode — asking it
        # instead sized a real boot by the request budget and declined a healthy
        # worker at 1.4 s (tests/test_14186…::test_a_ticket_waits_out_a_worker_boot).
        return bool(pending is not None and pending())
    configured = resolve_backing()
    if pending is not None and pending() and configured == getattr(
            candidate, "name", None):
        # ⛔ AND ONLY IF IT IS THE BACKING THE NEXT ENCODE WILL USE. When the lever
        # has moved OFF `worker`, the next encode retires this candidate and
        # constructs the configured one — an `external` round trip pays no boot —
        # so declining on the retired backing's boot would leave a derived row
        # vectorless for a boot nobody pays. Fail-closed either way, but the honest
        # answer costs nothing here.
        return True
    # ⛔ A LEVER THAT NOW SAYS `worker` WHILE THE LIVE BACKING IS NOT ONE. The
    # candidate answers for the backing it IS, but the next encode will resolve
    # the CONFIGURED one — and for a worker that first encode pays the whole
    # boot. ``docs/infra-runbook.md`` documents retargeting without a restart,
    # so this is a supported path: reading only the candidate sized the bound
    # for a steady-state request and declined a healthy boot (review: the phase
    # sizing asked the OLD backing).
    return (configured == BACKING_WORKER
            and getattr(candidate, "name", None) != BACKING_WORKER)


def write_backing_booting() -> bool:
    """Whether the NEXT WRITE encode would pay a backing BOOT (#16528).

    The write-axis twin of :func:`backing_booting`, used by the write ticket
    valve and :meth:`EmbeddingModel.await_write_ready_reason`. An independent
    worker write backing must get the START-UP budget, not the 30 s request
    budget, or its first write declines on a healthy cold boot.
    """
    name = resolve_write_backing()
    if _injected is not None or name == resolve_backing():
        # Same backing as the query lane (or an injected test backing): reuse
        # the one existing readiness answer so both lanes agree and existing
        # monkeypatches of `backing_booting` cover the write gate too.
        return backing_booting()
    if name == BACKING_EXTERNAL or name != BACKING_WORKER:
        # External is a round trip (no boot); a distinct inprocess backing is
        # already local. Only an independent worker can pay a boot.
        return False
    with _lock:
        write_candidate = _write_backing
        write_candidate_name = _write_backing_name
    if write_candidate is not None and write_candidate_name == name:
        pending = getattr(write_candidate, "startup_pending", None)
        return bool(pending is not None and pending())
    return True


_write_boot_kick_lock = threading.Lock()
_write_boot_kick_running = False


def kick_write_backing_boot() -> None:
    """Start an INDEPENDENT worker write backing's boot in the background (#16528).

    A bounded write declines rather than paying a worker boot (#4055/#13224),
    so without a kick an independent ``worker`` write backing would never be
    constructed and would answer ``backing_cold`` for ever. One daemon thread;
    idempotent because ``WorkerBacking._ensure_started`` serialises under its
    own lock.

    ⛔ ONLY an independent worker: a shared/inherited worker backing is booted
    by the query lane (a bounded write must pay nothing, and must not Popen a
    worker the query seam owns). The kick is also registered as a direct write
    so a retire/reset defers its ``close()`` instead of blocking on the worker
    lock the boot holds.
    """
    global _write_boot_kick_running
    name = resolve_write_backing()
    if (_injected is not None or name != BACKING_WORKER
            or name == resolve_backing()):
        return
    with _write_boot_kick_lock:
        if _write_boot_kick_running:
            return
        _write_boot_kick_running = True

    def _boot() -> None:
        global _write_boot_kick_running
        _begin_direct_write()
        backing = None
        bound = False
        try:
            backing = active_write_backing()
            _direct_write_resolved(backing)
            bound = True
            ensure = getattr(backing, "_ensure_started", None)
            if callable(ensure):
                ensure(resolve_worker_startup_s())
        except BaseException as exc:  # a kick must never escape the thread
            _logger.warning(
                "embed seam: write backing boot kick failed (%s: %s) — bounded "
                "writes stay declined until a later attempt (#16528)",
                type(exc).__name__, exc)
        finally:
            _end_direct_write(backing if bound else None)
            with _write_boot_kick_lock:
                _write_boot_kick_running = False

    threading.Thread(
        target=_boot, name="embed-seam-write-boot", daemon=True).start()


# ── vector normalisation ─────────────────────────────────────────────────────


def _pid_alive(pid: int) -> bool:
    """Whether ``pid`` still exists. An UNREADABLE probe counts as alive.

    Fail-safe direction, and the same one :func:`tortoise.embed_worker._parent_alive`
    takes: a probe that raises must not make us delete a directory a live process
    is still using. Only a provable ``ProcessLookupError`` answers "gone".
    """
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def vector_to_list(vector: Any) -> list[float]:
    """One vector as plain Python floats.

    ONE definition, because it is reached from two directions and the failure
    mode is silent: ``compute_embeddings`` used to spell ``vec.tolist()`` and
    would raise ``AttributeError`` on a plain list — inside a ``try`` whose
    handler returns ``[None] * n`` (a whole batch of successfully computed
    vectors discarded, the ``#4280`` shape). Accepting both shapes is strictly
    safer than requiring the one the encoder currently happens to return.
    """
    tolist = getattr(vector, "tolist", None)
    if tolist is not None:
        return list(tolist())
    return [float(x) for x in vector]


# ── the backing protocol ─────────────────────────────────────────────────────


class EmbeddingBacking(Protocol):
    """What a backing must provide. Three methods, no hidden lifecycle.

    ``encode`` returns one vector per input text IN INPUT ORDER, raises on
    failure (or returns ``None`` where the encoder is unavailable — the
    documented ``EmbeddingModel.get()`` contract), and never returns a SHORT
    list: the callers index the result per input, and a short batch would raise
    ``IndexError`` inside a write loop (the ``encode_batch_for_store`` guard).

    A backing is constructed with no arguments and resolved lazily, so selecting
    one costs nothing at import and a bad configuration is a DECLINE at first
    use rather than an import-time crash.
    """

    name: str

    def encode(self, texts: Sequence[str], *,
               timeout_s: float | None = None) -> list[list[float]] | None: ...

    def close(self) -> None: ...

    def describe(self) -> dict: ...


class InProcessBacking:
    """The default: :class:`tortoise.embeddings.EmbeddingModel`, in this process.

    ⛔ THE ENCODE CALL IS DELIBERATELY UNCHANGED. It is ``model.encode(list)``
    with no kwargs, exactly what ``compute_embeddings`` and the read path call
    today, because this backing's entire job is to be the pre-#14186 behaviour
    behind a new interface. A nice-looking extra kwarg here would raise
    ``TypeError`` inside every in-repo double that declares a narrower
    signature, and that ``TypeError`` is swallowed by the write paths' blanket
    handlers into "no vector stored" — the same fail-open in a new place (see
    ``compute_embeddings``'s own note about its narrow ``(texts, max_tokens)``
    shape).
    """

    name = BACKING_INPROCESS

    def _resolved(self) -> Any:
        # Imported lazily: `embeddings` imports this module, so a module-level
        # import here is the cycle. The local import costs a dict lookup after
        # the first call.
        #
        # ⛔ THE MODEL IS RE-RESOLVED ON EVERY CALL, never cached on this object.
        # `EmbeddingModel.get()` can legitimately return a DIFFERENT instance
        # later (``_reset()``, a transient load failure clearing ``_instance``,
        # a test that swaps the loader), and a cached handle would then keep
        # encoding with a model the process has already discarded — the "which
        # embedder produced this vector" question #1349 opened. `get()` is a
        # few attribute reads on the warm path, so the cache would buy nothing
        # and risk exactly that.
        from .embeddings import EmbeddingModel

        return EmbeddingModel.get()

    def encode(self, texts: Sequence[str], *,
               timeout_s: float | None = None) -> list[list[float]] | None:
        model = self._resolved()
        if model is None:
            return None
        from .embeddings import ensure_embed_threads

        # ⛔ #10296: the pin is re-asserted on the thread that RUNS the forward
        # pass. Under this seam that thread is the coalescer's collector, not
        # the request's — which is precisely why the re-assert has to be here,
        # at the encode, and not at the call site. The pin's NUMBER is not
        # touched.
        ensure_embed_threads()
        vecs = model.encode(list(texts))
        if vecs is None:
            return None
        rows = [vector_to_list(row) for row in vecs]
        if len(rows) != len(texts):
            raise ValueError(
                f"backing {self.name!r} returned {len(rows)} row(s) for "
                f"{len(texts)} text(s)")
        return rows

    def close(self) -> None:
        return None

    def describe(self) -> dict:
        return {"backing": self.name, "encoder": "EmbeddingModel (in-process)"}


def _socket_peer_uid(conn: socket.socket) -> int | None:
    """The uid on the other end of ``conn``, or ``None`` if the kernel cannot say.

    Deliberately a second small implementation of
    :func:`tortoise.embed_worker._peer_uid` rather than an import: the two run in
    DIFFERENT processes on opposite sides of the same check (the worker cannot
    import ``tortoise.embed_seam`` at module level without paying the cold import
    it exists to avoid), so sharing one definition would mean one of them
    importing the other's whole module graph.

    ``SO_PEERCRED`` is the kernel's own answer and cannot be spoofed by the
    connecting process. ``None`` means "this kernel did not tell us", never uid 0.
    """
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None:
        return None
    try:
        raw = conn.getsockopt(
            socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
    except OSError:
        return None
    _pid, uid, _gid = struct.unpack("3i", raw)
    return int(uid)


class _LineJSONClient:
    """A newline-delimited JSON request/response client over a stream socket.
    The wire is deliberately trivial — one JSON object per line, no framing
    library, no pickle — because (a) a length-prefixed binary protocol on a
    local socket buys nothing at these sizes and (b) ``json`` is the one
    serialiser both this module and any future non-Python worker already speak.
    A socket is opened per request under a mute x, since the seam's collector
    thread is the only client and a persistent connection would only add a
    half-open failure mode to reason about.

    ⛔ THE CLIENT VERIFIES ITS PEER. The worker's ``_peer_allowed`` runs in the
    process that BOUND the socket, so it defends the legitimate worker against a
    foreign client — it cannot defend against the attack that matters here: a
    process that binds the path FIRST and becomes the server. The check that then
    runs on ``accept`` is the attacker's own code (review: the peer-credential
    belt was on the wrong side of the connection). Verified on this side, after
    ``connect``, ``SO_PEERCRED`` names whoever is actually answering — ON A KERNEL
    THAT REPORTS IT (review P3, cycle 6): where it does not (macOS's
    ``LOCAL_PEERCRED`` is not implemented here), the check is a no-op by
    construction and ``open_stream`` says so once in the log. The remaining
    defence there is the ``0700`` directory, which is why it is not decoration —
    ⛔ AND NOTHING IS LEFT when the operator pointed ``TORTOISE_EMBED_WORKER_SOCKET``
    at a path this uid does not own privately: the two controls are independent,
    and :meth:`WorkerBacking._warn_if_shared_parent` says so at the path (review
    P3, cycle 8 — this docstring used to promise the directory unconditionally, as
    the sibling of the warning it contradicts).
    """

    def __init__(self, address: str) -> None:
        self._address = address

    #: How long a ``connect`` that found NO LISTENER may keep retrying.
    #:
    #: ⛔ THE SECOND HALF OF THE READINESS RACE (review F2 at ``76e58a21bb``). The
    #: worker now renames its socket into place only after ``listen(16)``, so the
    #: path it publishes is always connectable — but a path can also exist WITHOUT
    #: a listener behind it: a predecessor that was SIGKILLed leaves its socket
    #: file, and a predecessor that is mid-``unlink``/``bind`` leaves a window. Both
    #: answer ``ECONNREFUSED``, and pre-fix either one was a recorded decline on a
    #: healthy worker. Bounded well inside the request budget (250 ms against the
    #: 30 s default), because a genuinely dead path must still decline promptly —
    #: the cost of this belt is bounded, the cost of the false decline is not.
    _CONNECT_REFUSED_GRACE_S = 0.25

    #: Latched so the platform note is one line per process, like the worker's.
    _peer_note_emitted = False

    def open_stream(self, timeout_s: float) -> socket.socket:
        deadline = time.monotonic() + timeout_s
        refused_until = time.monotonic() + min(
            timeout_s, self._CONNECT_REFUSED_GRACE_S)
        while True:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.settimeout(max(deadline - time.monotonic(), 0.001))
                sock.connect(self._address)
            except (ConnectionRefusedError, FileNotFoundError):
                # The path exists with nothing LISTENING behind it
                # (``ECONNREFUSED``: a SIGKILLed predecessor's leftover file, or a
                # bound-but-not-listening socket), or it is momentarily absent
                # while a predecessor unlinks/rebinds (``ENOENT``). Neither is a
                # verdict on the worker yet. Retry within the grace, then let it
                # out — a worker that never comes up must decline, not park.
                sock.close()
                if time.monotonic() >= refused_until:
                    raise
                time.sleep(0.005)
                continue
            except BaseException:
                sock.close()
                raise
            peer = _socket_peer_uid(sock)
            if peer is None:
                # ⛔ A KERNEL THAT CANNOT REPORT THE CREDENTIAL IS NOT A PASS
                # (review P3, cycle 6). This check is the CLIENT half of the
                # hijack defence, and `_socket_peer_uid` answers ``None`` on a
                # platform without ``SO_PEERCRED`` (macOS's ``LOCAL_PEERCRED`` is
                # not implemented here) — where the check is silently a no-op.
                # ``TORTOISE_EMBED_WORKER_REQUIRE_PEER`` is read by the WORKER, so
                # it does not help this side. Silence is what made the runbook
                # claim ("cannot be hijacked") true on Linux and false elsewhere,
                # so say which defence is actually left: the private directory.
                if not _LineJSONClient._peer_note_emitted:
                    _LineJSONClient._peer_note_emitted = True
                    _logger.warning(
                        "embed seam: this kernel reports no SO_PEERCRED — the "
                        "answering peer's uid is UNCHECKED on %s; what protects "
                        "it now is the socket's OWN directory, and only while this "
                        "uid owns it privately — an explicit %s under a shared "
                        "parent is unprotected (see the shared-path warning) "
                        "(#14186)",
                        self._address, ENV_WORKER_SOCKET)
            elif peer != os.getuid():
                sock.close()
                raise RuntimeError(
                    f"embed seam: the worker socket {self._address} is answered by "
                    f"uid {peer}, not this process's uid {os.getuid()} — refusing to "
                    f"accept vectors from a foreign process (#14186)")
            return sock

    def request(self, payload: dict, *, timeout_s: float) -> dict:
        with self.open_stream(timeout_s) as sock:
            sock.sendall(
                (json.dumps(payload) + "\n").encode("utf-8"))
            buffer = b""
            while b"\n" not in buffer:
                chunk = sock.recv(65536)
                if not chunk:
                    raise ConnectionError(
                        "worker closed the connection before answering")
                buffer += chunk
                if len(buffer) > 64 * 1024 * 1024:
                    raise ConnectionError(
                        "worker answer exceeded 64 MiB without a newline")
        line, _, _rest = buffer.partition(b"\n")
        return json.loads(line.decode("utf-8"))


class WorkerBacking:
    """A local worker PROCESS (:mod:`tortoise.embed_worker`) over a UNIX socket.

    WHY A PROCESS AND NOT A THREAD. The forward pass releases the GIL only
    inside torch, and the cold import alone is 156.5 s (#13674); a worker
    process keeps both off the serving process's address space, which is the
    prerequisite for "servers are disposable caches" (SCALING-ROADMAP §2.5,
    Track S1).

    ⛔ IT NEVER FALLS BACK TO IN-PROCESS. A worker that will not start, or that
    dies mid-request, is a DECLINE recorded by :func:`last_decline` and surfaced
    by :func:`seam_status` — the caller degrades exactly as it does for a broken
    in-process embedder (no vector, the leg declared). Quietly encoding locally
    would hide the migration's failure and put the 2-4 s back inside the
    request, which is the entire thing #14186 exists to remove.

    The child is spawned WITH the parent's interpreter by default and dies with
    the parent: it reads stdin and exits when that pipe closes, so an OOM-killed
    parent or a SIGKILLed lane cannot leave an orphaned 432 MB worker behind.
    """

    name = BACKING_WORKER

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._address: str | None = None
        #: The private directory this backing minted for its socket, if any.
        #: Created lazily by :meth:`socket_path` and removed by :meth:`close`.
        self._socket_dir: str | None = None
        self._path_lock = threading.Lock()
        self._lock = threading.Lock()
        #: Set by :meth:`close`. A closed backing never spawns again: the
        #: collector that would ask it has been retired, and a late
        #: ``describe()``/``encode`` must not resurrect a 432 MB child that
        #: nothing will close.
        self._closed = False
        #: How many ms of the LAST encode were spent BOOTING (spawn + wait for
        #: the socket). Written and read on the collector thread, and published
        #: so ``encode_ms`` can exclude it — a cold boot is 156.5 s of import
        #: plus the model load (#13674), and charging that to ``encode_ms`` made
        #: the number the backing-switch decision rests on incomparable across
        #: backings (review F4).
        self._last_startup_ms = 0.0

    def socket_path(self) -> str:
        """Where this backing listens — inside a PRIVATE directory (review F2).

        ⛔ NOT in ``$TMPDIR`` DIRECTLY. The old default was
        ``$TMPDIR/tortoise-embed-worker-<pid>.sock``, a world-writable directory,
        and :meth:`_ensure_started` treats the path's first EXISTENCE as READY
        while the worker creates it only after its preload. So for the whole boot
        the expected path was absent and the client was polling for anyone to
        create it — any local user who bound it first became the embedder, and
        the vectors it answered were written as record-truth (#5004's class of
        damage, undetectable downstream).

        A ``0700`` directory owned by this uid closes that: another user cannot
        traverse it, so it cannot create the socket inside it either. The
        peer-credential checks (:func:`tortoise.embed_worker._peer_allowed` and
        :class:`_LineJSONClient`'s ``connect``-side check) are the belt for the one
        case the directory cannot cover — an operator who points
        ``TORTOISE_EMBED_WORKER_SOCKET`` at a shared path. ⛔ AND THAT BELT NEEDS A
        KERNEL THAT REPORTS THE CREDENTIAL (review P2, cycle 7): without
        ``SO_PEERCRED`` (macOS's ``LOCAL_PEERCRED`` is not implemented here) both
        checks are no-ops by construction, so on such a host a SHARED path leaves
        the ``0700`` directory's protection genuinely absent — which is why
        ``_warn_if_shared_parent`` names that case instead of promising the check.
        """
        path = os.environ.get(ENV_WORKER_SOCKET)
        if path and path.strip():
            path = path.strip()
            self._warn_if_shared_parent(path)
            return path
        return os.path.join(self._private_dir(), "embed.sock")

    @staticmethod
    def _warn_if_shared_parent(path: str) -> None:
        """Name the one thing the private directory cannot cover.

        The ``0700`` directory is the PRIMARY control, and an operator who points
        the lever elsewhere gives it up. Nothing is refused here — the path is a
        documented lever — but the belt that replaces it only exists on a kernel
        that reports the peer credential (``SO_PEERCRED``; macOS's
        ``LOCAL_PEERCRED`` is not implemented here). So the warning names the
        PLATFORM, not just the check: telling an operator on such a host to rely on
        a check that cannot run is how "cannot be hijacked" becomes false at
        exactly the moment the private directory stops applying (review P2,
        cycle 7).
        """
        parent = os.path.dirname(os.path.abspath(path)) or "/"
        try:
            info = os.stat(parent)
        except OSError:  # pragma: no cover — parent not created yet
            return
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            peer_check_available = getattr(socket, "SO_PEERCRED", None) is not None
            _logger.warning(
                "%s=%r is inside %s, which this uid does not own privately "
                "(uid %s, mode %s) — the socket's directory is NOT protecting "
                "it; %s (#14186)",
                ENV_WORKER_SOCKET, path, parent, info.st_uid,
                oct(info.st_mode & 0o777),
                "reliance is on the peer-credential check, which this kernel "
                "reports (SO_PEERCRED)"
                if peer_check_available else
                "this kernel reports NO SO_PEERCRED, so NEITHER the worker's nor "
                "the client's peer check can run — leave this path unshared. "
                "TORTOISE_EMBED_WORKER_REQUIRE_PEER=1 makes the WORKER refuse its "
                "CLIENTS (on such a kernel every one, so the worker backing stops "
                "serving); no lever stops a foreign process binding this path "
                "FIRST, which is the direction this warning is about")

    def described_socket_path(self) -> str | None:
        """The socket path WITHOUT minting anything — for diagnostics.

        ⛔ ``describe()`` calls this, not :meth:`socket_path`. Readiness is a path
        existence check, so a ``/health`` read that MINTED a private directory just
        to print it left an empty ``tortoise-embed-worker-*`` dir behind for the
        life of any process whose boot never completed (review: private-dir
        lifecycle). A diagnostic must not have a side effect.
        """
        path = os.environ.get(ENV_WORKER_SOCKET)
        if path and path.strip():
            return path.strip()
        with self._path_lock:
            directory = self._socket_dir
        return None if directory is None else os.path.join(directory, "embed.sock")

    def last_startup_ms(self) -> float:
        """Milliseconds of the last encode that were spent reaching READY.

        Zero on the warm path. Read by :meth:`_Collector._fire` so ``encode_ms``
        measures the ENCODE, which is what the runbook tells an operator is
        directly comparable across backings.
        """
        return self._last_startup_ms

    def _private_dir(self) -> str:
        """The ``0700`` directory this backing owns, minted once.

        Memoised so the path is STABLE across the many ``socket_path()`` calls a
        start-up makes (the poll loop, ``describe()``, the spawn argument);
        ``mkdtemp`` creates the directory ``0700`` (no ``mode`` argument exists on
        it — the mode is not negotiable) and guarantees a name no other process can
        predict, which is what makes the directory private in both senses.
        """
        with self._path_lock:
            if self._socket_dir is None:
                self._prune_dead_socket_dirs()
                self._socket_dir = tempfile.mkdtemp(
                    prefix=f"tortoise-embed-worker-{os.getpid()}-")
            return self._socket_dir

    @staticmethod
    def _prune_dead_socket_dirs() -> None:
        """Remove private socket dirs left by workers that will never return.

        A SIGKILLed process cannot unlink its own directory, and nothing else did,
        so ``$TMPDIR`` accumulated one ``tortoise-embed-worker-<pid>-*`` per
        forced death (review: private-dir lifecycle). Only directories named for a
        pid that is PROVABLY gone are removed, and every step is best-effort — a
        directory we cannot read is left alone rather than guessed about.
        """
        root = tempfile.gettempdir()
        prefix = "tortoise-embed-worker-"
        try:
            names = os.listdir(root)
        except OSError:  # pragma: no cover — unreadable temp dir
            return
        for name in names:
            if not name.startswith(prefix):
                continue
            rest = name[len(prefix):]
            pid_text, separator, _unique = rest.partition("-")
            if not separator or not pid_text.isdigit():
                continue
            pid = int(pid_text)
            if pid == os.getpid() or _pid_alive(pid):
                continue
            # ⛔ ``rmtree``, NOT ``rmdir`` (review P2). A worker that was SIGKILLed
            # leaves its socket INSIDE this directory — and since the readiness
            # fix, possibly a staging sibling too — so ``rmdir`` refused every
            # directory this function exists to reap and the ``$TMPDIR``
            # accumulation it claims to bound kept happening. The ``rmdir`` row
            # that pinned it built an EMPTY directory, a shape the code never
            # produces: a guard that could not be reddened.
            shutil.rmtree(os.path.join(root, name), ignore_errors=True)

    def startup_pending(self) -> bool:
        """Whether the next encode will pay a boot (review F1, cycle 4).

        Read WITHOUT the state lock on purpose: the boot holds that lock for its
        whole duration, and a ticket's bound must not block on it.

        ⛔ ``_proc is None`` IS NOT THE QUESTION (review P1). ``_ensure_started``
        RESPAWNS a ``_proc`` that is dead (``poll()`` returns) or alive with its
        socket gone — so both of those are boots the NEXT encode pays, and
        answering ``False`` for them sized the bound for steady state: the bounded
        write answered READY, walked into the seam, and charged the worker's 600 s
        start-up to the request (the #4055/#13224 defect this gate exists to
        remove), while the read valve declined a worker that was merely
        restarting. Readiness is the conjunction it actually is: a live child AND
        a bound socket.
        """
        if self._closed:
            return False
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return True
        return not os.path.exists(self._address or "")

    def _ensure_started(self, timeout_s: float) -> str:
        """Spawn the worker if needed and wait until it is READY.

        READY means the socket EXISTS, and ``embed_worker.serve`` creates it only
        after ``_preload_encoder`` has paid the cold import and the model load.
        That ordering is the contract this wait depends on: an existence check
        that preceded readiness is how the first query after every boot used to
        block for the REQUEST budget and then decline on a healthy worker
        (``docs/infra-runbook.md`` §4.1.1e told an operator to "repair" it).

        ``timeout_s`` is therefore the START-UP budget
        (:func:`resolve_worker_startup_s`), never the per-request one — the two
        are passed by different callers and mean different things.
        See :meth:`described_socket_path` for the side-effect-free variant.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError(
                    "embed seam: this worker backing has been CLOSED — a closed "
                    "backing is never respawned (#14186)")
            if self._proc is not None and self._proc.poll() is None:
                assert self._address is not None
                # ⛔ RE-VALIDATE THE CACHED ADDRESS. ``poll() is None`` says the
                # CHILD is alive, never that the path it bound still exists — a
                # retired instance of this backing (or anything that removes the
                # path) can leave a live child whose socket is gone. Returning the
                # cached address then fails every later request with
                # ``FileNotFoundError`` while ``describe()`` still publishes
                # ``worker_alive: true``: a silent, permanent loss of the dense
                # leg on a surface that reports OK.
                if os.path.exists(self._address):
                    self._last_startup_ms = 0.0
                    return self._address
                _logger.warning(
                    "embed seam: worker pid %s is alive but its socket %s is "
                    "gone — respawning (#14186)", self._proc.pid, self._address)
                with _swallow_base_exception():
                    self._proc.kill()
                with _swallow_base_exception():
                    self._proc.wait(timeout=5)
                self._proc = self._address = None
            boot_started = time.monotonic()
            address = self.socket_path()
            with _swallow_oserror():
                os.unlink(address)
            python = (os.environ.get(ENV_WORKER_PYTHON) or sys.executable)
            # ⛔ `-m tortoise.embed_worker` with the parent's interpreter, so the
            # worker imports the SAME tortoise and the same extras. stdin is a
            # pipe the child watches: our death closes it, the child exits.
            proc = subprocess.Popen(
                [python, "-m", "tortoise.embed_worker", "--socket", address],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            deadline = time.monotonic() + max(timeout_s, 1.0)
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    # ⛔ The child's stderr goes to DEVNULL (it must never write
                    # into the serving process's own stream), so "see its
                    # stderr" would be an unactionable instruction for the
                    # failure mode that matters most: a worker that will not
                    # start. Name the command instead, so an operator can run
                    # the exact thing that failed.
                    # ⛔ REAP before raising: an exited child that is never waited
                    # for stays a zombie until this process exits, and a start-up
                    # that fails repeatedly would accumulate one per attempt.
                    with _swallow_base_exception():
                        proc.wait(timeout=5)
                    raise RuntimeError(
                        f"embed worker exited during start-up (code "
                        f"{proc.returncode}) — reproduce with: "
                        f"{python} -m tortoise.embed_worker --socket "
                        f"{address}")
                if os.path.exists(address):
                    self._proc, self._address = proc, address
                    self._last_startup_ms = (
                        time.monotonic() - boot_started) * 1000.0
                    _logger.info(
                        "embed seam: worker started (pid %s, socket %s) — "
                        "query embeds now run outside this process (#14186)",
                        proc.pid, address)
                    return address
                time.sleep(0.02)
            # ⛔ Kill AND reap: ``kill()` alone leaves the SIGKILLed child a
            # zombie, so a bounded start-up that repeats leaks one process per
            # attempt.
            proc.kill()
            with _swallow_base_exception():
                proc.wait(timeout=5)
            raise TimeoutError(
                f"embed worker did not create {address} within {timeout_s}s")

    def encode(self, texts: Sequence[str], *,
               timeout_s: float | None = None) -> list[list[float]]:
        budget = resolve_timeout_s() if timeout_s is None else timeout_s
        # ⛔ The START-UP budget, not the request budget: this call is what pays
        # the worker's boot (cold import + model load, #13674), and bounding it by
        # the 30 s request timeout declined the first query after every boot while
        # the worker was still legitimately loading.
        address = self._ensure_started(resolve_worker_startup_s())
        answer = _LineJSONClient(address).request(
            {"texts": list(texts)}, timeout_s=budget)
        error = answer.get("error")
        if error:
            raise RuntimeError(f"embed worker: {error}")
        rows = [[float(x) for x in row] for row in answer.get("vectors") or ()]
        if len(rows) != len(texts):
            raise ValueError(
                f"embed worker returned {len(rows)} row(s) for "
                f"{len(texts)} text(s)")
        return rows

    def close(self) -> None:
        # ⛔ TAKE THE PRIVATE DIRECTORY **FIRST**, under its own lock. Doing it at
        # the end (as this used to) left two windows: a ``describe()`` in between
        # re-minted a NEW directory, and the ``rmdir`` here could then remove that
        # one — the socket path the just-closed worker had bound. Clearing the
        # attribute up front makes ``close()`` idempotent and makes a re-mint
        # impossible; ``_closed`` stops a spawn after it.
        with self._path_lock:
            directory, self._socket_dir = self._socket_dir, None
        with self._lock:
            self._closed = True
            proc, address = self._proc, self._address
            self._proc = self._address = None
            if proc is not None:
                # ⛔ CLOSE STDIN FIRST: the child's stdin watcher is the mechanism
                # that makes it die with this process, so a graceful close should
                # exercise the same path an OOM-kill does, instead of leaving the
                # pipe open until the child is terminated out from under it.
                if proc.stdin is not None:
                    with _swallow_base_exception():
                        proc.stdin.close()
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        # ⛔ KILL THEN REAP — a SIGKILL that is not waited for
                        # leaves a zombie for the life of the process.
                        proc.kill()
                        with _swallow_base_exception():
                            proc.wait(timeout=5)
            if address:
                with _swallow_oserror():
                    os.unlink(address)
        # The private directory is ours: remove it with the socket, so a backing
        # that is retired leaves nothing behind in the temp dir (review F2).
        # ⛔ ``rmtree`` for the same reason as the prune above: ``rmdir`` refuses
        # the directory a killed worker actually leaves (its socket inside it).
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)

    def describe(self) -> dict:
        alive = self._proc is not None and self._proc.poll() is None
        return {
            "backing": self.name,
            "worker_pid": None if self._proc is None else self._proc.pid,
            "worker_alive": alive,
            # ⛔ SIDE-EFFECT FREE: a diagnostics read must not MINT the private
            # directory the readiness check is about.
            "socket": self.described_socket_path(),
            "closed": self._closed,
        }


_ORIG_URLOPEN = urllib.request.urlopen


class ExternalBacking:
    """A remote HTTP endpoint, spoken to with a VENDOR-NEUTRAL contract.

    ⛔ NO VENDOR IS BAKED IN (the issue's contradiction test (d)). The seam
    posts a documented shape and accepts any of the three answer shapes every
    embedding provider already publishes, so pointing it at a different provider
    is a URL change. That is what makes the choice reversible, and reversibility
    is the reason this backing is allowed to exist at all before a spend gate
    approves one.

    REQUEST::

        POST <TORTOISE_EMBED_EXTERNAL_URL>
        Authorization: Bearer <TORTOISE_EMBED_EXTERNAL_TOKEN>   (omitted when unset)
        {"model": "<TORTOISE_EMBED_EXTERNAL_MODEL, or the pinned local id>",
         "texts": ["…", "…"]}

    ANSWER — any one of, in this order of preference::

        {"vectors":   [[float, …], …]}
        {"embeddings":[[float, …], …]}
        {"data":      [{"embedding": [float, …]}, …]}     # the OpenAI shape

    The three are accepted rather than one because refusing two of them would
    force an adapter service in front of a provider that already answers
    correctly — a vendor choice made by omission.

    ⛔ The WIDTH is not checked here. ``encode_for_store``'s ``_degrade_to_width``
    is the ONE place a store's width constraint is applied (#4280), and a
    second check here would either duplicate it or disagree with it.
    """

    name = BACKING_EXTERNAL

    def __init__(self, *, url_env: str = ENV_EXTERNAL_URL,
                 token_env: str = ENV_EXTERNAL_TOKEN,
                 model_env: str = ENV_EXTERNAL_MODEL,
                 format_env: str = ENV_EXTERNAL_FORMAT,
                 pooling_env: str = ENV_EXTERNAL_POOLING,
                 fallback_url_env: str | None = None,
                 fallback_token_env: str | None = None,
                 fallback_model_env: str | None = None,
                 fallback_format_env: str | None = None,
                 fallback_pooling_env: str | None = None) -> None:
        # #16528: parameterised so the write-lane external backing reuses this
        # exact HTTP contract/vendor-neutral parser instead of forking one.
        self._url_env = url_env
        self._token_env = token_env
        self._model_env = model_env
        self._format_env = format_env
        self._pooling_env = pooling_env
        self._fallback_url_env = fallback_url_env
        self._fallback_token_env = fallback_token_env
        self._fallback_model_env = fallback_model_env
        self._fallback_format_env = fallback_format_env
        self._fallback_pooling_env = fallback_pooling_env
        self._http_client_lock = threading.Lock()
        self._http_client: Any = None
        # #17955 — fail-fast circuit state (per backing instance, thread-safe).
        self._circuit_lock = threading.Lock()
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0
        self._circuit_half_open = False
        self._circuit_opened = 0

    def _circuit_before_request(self) -> None:
        """Refuse fast while the circuit is open; allow one half-open probe."""
        if resolve_external_circuit_failures() <= 0:
            return
        now = time.monotonic()
        with self._circuit_lock:
            if self._circuit_open_until > now:
                retry_in = self._circuit_open_until - now
                raise RuntimeError(
                    "external embedding circuit open after "
                    f"{self._consecutive_failures} consecutive failure(s) — "
                    f"retry in {retry_in:.2f}s (no network call issued)")
            if self._circuit_open_until:
                if self._circuit_half_open:
                    raise RuntimeError(
                        "external embedding circuit half-open probe already "
                        "in flight (no network call issued)")
                self._circuit_half_open = True

    def _circuit_record_success(self) -> None:
        with self._circuit_lock:
            self._consecutive_failures = 0
            self._circuit_open_until = 0.0
            self._circuit_half_open = False

    def _circuit_record_failure(self) -> None:
        threshold = resolve_external_circuit_failures()
        if threshold <= 0:
            return
        now = time.monotonic()
        with self._circuit_lock:
            self._consecutive_failures += 1
            if (self._circuit_half_open
                    or self._consecutive_failures >= threshold):
                self._circuit_open_until = (
                    now + resolve_external_circuit_cooldown_s())
                self._circuit_opened += 1
                self._circuit_half_open = False

    def _circuit_status(self) -> dict:
        now = time.monotonic()
        with self._circuit_lock:
            remaining = max(0.0, self._circuit_open_until - now)
            return {
                "open": remaining > 0.0,
                "consecutive_failures": self._consecutive_failures,
                "retry_in_s": round(remaining, 3),
                "opened": self._circuit_opened,
            }

    def _get_http_client(self) -> Any:
        """Lazily create a persistent keep-alive httpx.Client for external HTTP
        calls (avoids per-request DNS+TCP+TLS handshakes to Cloudflare/OpenAI).
        Returns None if httpx is unavailable.
        """
        client = self._http_client
        if client is not None:
            return client
        with self._http_client_lock:
            if self._http_client is not None:
                return self._http_client
            try:
                import httpx

                self._http_client = httpx.Client(
                    limits=httpx.Limits(
                        max_connections=8,
                        max_keepalive_connections=4,
                        keepalive_expiry=60.0,
                    ),
                    follow_redirects=False,
                )
            except Exception:
                return None
            return self._http_client

    def _post_json(
        self,
        url: str,
        body: bytes,
        headers: dict[str, str],
        timeout: float,
    ) -> object:
        # Honour monkeypatched urllib.request.urlopen in tests; in production
        # reuse a persistent keep-alive httpx.Client connection pool.
        if urllib.request.urlopen is not _ORIG_URLOPEN:
            request = urllib.request.Request(
                url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        client = self._get_http_client()
        if client is None:
            request = urllib.request.Request(
                url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        import httpx

        read_timeout = max(0.05, float(timeout))
        connect_timeout = max(0.05, min(
            read_timeout, resolve_external_connect_timeout_s()))
        request_timeout = httpx.Timeout(
            read_timeout, connect=connect_timeout, read=read_timeout,
            write=read_timeout, pool=connect_timeout)
        try:
            resp = client.post(url, content=body, headers=headers,
                               timeout=request_timeout)
        except httpx.TimeoutException as exc:
            raise TimeoutError(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise urllib.error.URLError(exc) from exc
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(
                url, resp.status_code, resp.reason_phrase or "HTTP Error",
                hdrs=None, fp=io.BytesIO(resp.content[:4096]),
            )
        return resp.json()

    @staticmethod
    def _value(env_name: str, fallback_env: str | None) -> str:
        value = (os.environ.get(env_name) or "").strip()
        if not value and fallback_env:
            value = (os.environ.get(fallback_env) or "").strip()
        return value

    def url(self) -> str:
        return self._value(self._url_env, self._fallback_url_env)

    def _format(self) -> str:
        raw = self._value(self._format_env, self._fallback_format_env)
        value = raw.strip().lower() if raw else ""
        if not value:
            return "default"
        if value not in ("default", "openai", "cloudflare"):
            raise ValueError(
                f"{self._format_env}={raw!r} is not one of "
                f"default/openai/cloudflare")
        return value

    def _pooling(self) -> str:
        raw = self._value(self._pooling_env, self._fallback_pooling_env)
        return (raw.strip().lower() if raw else "") or "cls"

    def _request_body(self, model: str, texts: Sequence[str]) -> dict:
        fmt = self._format()
        if fmt == "default":
            return {"model": model, "texts": list(texts)}
        if fmt == "openai":
            return {"model": model, "input": list(texts)}
        # Cloudflare Workers AI validates every string in the batch: an empty
        # text or a >512-token text would 400 the whole request. Bound the work
        # with a char slice + maxsplit so a huge unspaced string is never split
        # in full.
        cleaned: list[str] = []
        for raw in texts:
            s = str(raw)[:4096]
            words = s.split(None, 350)[:350]
            truncated = " ".join(words)[:1800]
            cleaned.append(truncated if truncated.strip() else " ")
        body: dict[str, Any] = {"text": cleaned}
        pooling = self._pooling()
        if pooling not in ("none", "default"):
            body["pooling"] = pooling
        return body

    def encode(self, texts: Sequence[str], *,
               timeout_s: float | None = None) -> list[list[float]]:
        url = self.url()
        if not url:
            raise RuntimeError(
                f"{self._url_env} is unset — the external embedding backing "
                f"has nowhere to send work (#14186)")
        fmt = self._format()
        budget = resolve_timeout_s() if timeout_s is None else timeout_s
        max_b = max(1, int(resolve_max_batch()))
        chunk_size = (
            min(max_b, _CLOUDFLARE_MAX_BATCH)
            if fmt == "cloudflare" else max_b)
        model = self._value(self._model_env, self._fallback_model_env)
        if not model:
            from .embeddings import EMBEDDING_MODEL

            model = EMBEDDING_MODEL
        headers = {"content-type": "application/json"}
        token = self._value(self._token_env, self._fallback_token_env)
        if token:
            headers["authorization"] = f"Bearer {token}"
        items = list(texts)
        if not items:
            return []
        self._circuit_before_request()
        try:
            rows = self._encode_chunks(
                items, url=url, headers=headers, model=model,
                chunk_size=chunk_size, budget=float(budget))
        except BaseException as exc:
            if not isinstance(exc, Exception):
                # Cancellation/system exit is not an endpoint verdict; release
                # a half-open probe so a later call may probe again.
                with self._circuit_lock:
                    self._circuit_half_open = False
                raise
            if (not isinstance(exc, ValueError)
                    and getattr(exc, "_tortoise_circuit_eligible", True)):
                self._circuit_record_failure()
            else:
                # A malformed answer or a non-429 4xx means the endpoint
                # ANSWERED — it is reachable, so close any half-open probe
                # instead of wedging the circuit as "probe in flight".
                self._circuit_record_success()
            raise
        self._circuit_record_success()
        return rows

    def _encode_chunks(
        self,
        items: list[str],
        *,
        url: str,
        headers: dict[str, str],
        model: str,
        chunk_size: int,
        budget: float,
    ) -> list[list[float]]:
        deadline = time.monotonic() + max(0.05, float(budget))
        all_rows: list[list[float]] = []
        for offset in range(0, len(items), chunk_size):
            chunk = items[offset:offset + chunk_size]
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise TimeoutError(
                    "external embedding batch deadline exceeded")
            body = json.dumps(
                self._request_body(model, chunk)).encode("utf-8")
            retry_used = False
            timeout = max(0.05, remaining)
            while True:
                try:
                    payload = self._post_json(url, body, headers, timeout)
                    break
                except urllib.error.HTTPError as exc:
                    code = exc.code
                    try:
                        detail = exc.read().decode("utf-8", "replace")[:400]
                    except Exception:
                        detail = ""
                    finally:
                        with contextlib.suppress(Exception):
                            exc.close()
                    error = RuntimeError(
                        f"external embedding endpoint answered HTTP {code}: "
                        f"{detail}")
                    # A 4xx (other than 408/429) is a caller/config refusal,
                    # not an endpoint outage — do not trip the circuit breaker
                    # for it. Every 5xx (500 included) IS an endpoint outage.
                    if code in (429, 502, 503, 504):
                        if not retry_used:
                            remaining = deadline - time.monotonic()
                            if remaining > 0.25:
                                retry_used = True
                                time.sleep(min(0.15, remaining / 4.0))
                                remaining = deadline - time.monotonic()
                                if remaining <= 0.0:
                                    raise error from exc
                                timeout = remaining
                                continue
                    elif 400 <= code < 500 and code not in (408, 429):
                        error._tortoise_circuit_eligible = False  # type: ignore[attr-defined]
                    raise error from exc
                except TimeoutError:
                    if not retry_used:
                        remaining = deadline - time.monotonic()
                        if remaining > 0.25:
                            retry_used = True
                            time.sleep(min(0.15, remaining / 4.0))
                            remaining = deadline - time.monotonic()
                            if remaining <= 0.0:
                                raise
                            timeout = remaining
                            continue
                    raise
                except (urllib.error.URLError, http.client.HTTPException,
                        ConnectionError) as exc:
                    reason = getattr(exc, "reason", exc)
                    if isinstance(reason, TimeoutError):
                        if not retry_used:
                            remaining = deadline - time.monotonic()
                            if remaining > 0.25:
                                retry_used = True
                                time.sleep(min(0.15, remaining / 4.0))
                                remaining = deadline - time.monotonic()
                                if remaining <= 0.0:
                                    raise reason from exc
                                timeout = remaining
                                continue
                        raise reason from exc
                    error = RuntimeError(
                        f"external embedding endpoint unreachable: {reason}")
                    if not retry_used:
                        remaining = deadline - time.monotonic()
                        if remaining > 0.25:
                            retry_used = True
                            time.sleep(min(0.15, remaining / 4.0))
                            remaining = deadline - time.monotonic()
                            if remaining <= 0.0:
                                raise error from exc
                            timeout = remaining
                            continue
                    raise error from exc
            rows = _external_rows(payload)
            if len(rows) != len(chunk):
                raise ValueError(
                    f"external embedding endpoint returned {len(rows)} row(s) "
                    f"for {len(chunk)} text(s)")
            if all_rows:
                expected_width = len(all_rows[0])
                for row in rows:
                    if len(row) != expected_width:
                        raise ValueError(
                            "external embedding endpoint returned a jagged "
                            f"batch: expected width {expected_width}, got "
                            f"{len(row)}")
            all_rows.extend(rows)
        if len(all_rows) != len(items):
            raise ValueError(
                f"external embedding endpoint returned {len(all_rows)} row(s) "
                f"for {len(items)} text(s)")
        return all_rows

    def close(self) -> None:
        with self._http_client_lock:
            client = self._http_client
            self._http_client = None
        if client is not None:
            with contextlib.suppress(Exception):
                client.close()

    def describe(self) -> dict:
        try:
            fmt = self._format()
        except ValueError:
            fmt = self._value(self._format_env, self._fallback_format_env)
        return {
            "backing": self.name,
            "url": self.url() or None,
            "model": self._value(
                self._model_env, self._fallback_model_env) or None,
            "format": fmt,
            "circuit": self._circuit_status(),
        }

def _external_vector(row: Any, index: int, shape: str) -> list[float]:
    """One answer row as floats — refusing a WIDTH of zero.

    ⛔ ROW COUNT IS NOT WIDTH (review P3 at ``5e2ae31a``). ``{"vectors": [[]]}``
    satisfies ``len(rows) == len(texts)`` and flows back as a zero-length
    ``query_vec``; the store path is contained only *downstream*, by
    :func:`_degrade_to_width` (``#4280``, which drops a wrong-width row and logs
    it). So without this guard the parser was the one place in the module that
    ACCEPTED a malformed provider answer instead of naming it — against this
    module's own rule, "never fall back silently".

    Validating at the protocol edge is what comparable servers do: vLLM rejects
    an embedding array that is not two-dimensional, and OpenAI's embeddings guide
    tells clients to reject empty and inconsistent-width vectors. This seam IS
    that edge for a remote backing, so it makes the same refusal.
    """
    if not isinstance(row, list):
        raise ValueError(
            f"external embedding answer's {shape}[{index}] is a "
            f"{type(row).__name__}, not a list of numbers")
    vector: list[float] = []
    for x in row:
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            raise ValueError(
                f"external embedding answer's {shape}[{index}] contains a "
                f"{type(x).__name__}, not a number")
        try:
            value = float(x)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                f"external embedding answer's {shape}[{index}] is not a list "
                f"of numbers: {exc}") from exc
        if not math.isfinite(value):
            raise ValueError(
                f"external embedding answer's {shape}[{index}] contains a "
                f"non-finite number")
        vector.append(value)
    if not vector:
        raise ValueError(
            f"external embedding answer's {shape}[{index}] is an EMPTY vector "
            f"(width 0) — a zero-width row satisfies the row count and would "
            f"flow back as an empty embedding")
    return vector


def _external_rows(payload: Any) -> list[list[float]]:
    """Pick the vector table out of an external answer (:class:`ExternalBacking`).

    Three accepted shapes, one normalisation. An answer that carries none of
    them raises with the keys it DID carry — a validator that says "bad shape"
    and nothing else is how a provider migration turns into a silent
    ``encode_failed`` degrade on every read.

    ⛔ EVERY row goes through :func:`_external_vector`, so the empty-vector
    refusal cannot be true of one shape and false of another (review P3: two of
    the three accepted ``[]``).
    """
    if not isinstance(payload, dict):
        raise ValueError(
            f"external embedding answer is a {type(payload).__name__}, not an "
            f"object")
    if payload.get("success") is False:
        raise ValueError(
            f"external embedding endpoint reported failure: "
            f"{payload.get('errors')!r}")
    rows: list[list[float]] | None = None
    for key in ("vectors", "embeddings"):
        table = payload.get(key)
        if isinstance(table, list):
            rows = [_external_vector(row, index, key)
                    for index, row in enumerate(table)]
            break
    if rows is None:
        data = payload.get("data")
        if isinstance(data, list):
            rows = []
            for index, item in enumerate(data):
                try:
                    embedding = item["embedding"]
                except (KeyError, TypeError) as exc:
                    raise ValueError(
                        f"external embedding answer's `data` is not the OpenAI "
                        f"shape (every item needs an `embedding` list): "
                        f"{exc}") from exc
                rows.append(_external_vector(embedding, index, "data"))
    if rows is None:
        result = payload.get("result")
        if isinstance(result, dict) and isinstance(result.get("data"), list):
            rows = [_external_vector(row, index, "result.data")
                    for index, row in enumerate(result["data"])]
    if rows is not None:
        if rows:
            expected_width = len(rows[0])
            for index, row in enumerate(rows):
                if len(row) != expected_width:
                    raise ValueError(
                        "external embedding answer has jagged widths: "
                        f"row 0 has width {expected_width}, row {index} has "
                        f"width {len(row)}")
        return rows
    raise ValueError(
        "external embedding answer carries none of vectors/embeddings/data "
        f"(keys: {sorted(payload)})")


class _swallow_oserror:
    """Ignore ``OSError`` around a best-effort unlink (a missing path is fine)."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        return exc_type is not None and issubclass(exc_type, OSError)


# ── the coalescer ────────────────────────────────────────────────────────────


class _Ticket:
    """One queued query embed: its text, its result, and the event that fires it."""

    __slots__ = ("abandoned", "choice", "done", "error", "future", "omitted",
                 "submitted_at", "text", "timing", "vectors")

    def __init__(self, text: str, *, timing=None, refusal=None) -> None:
        self.text = text
        self.submitted_at = time.monotonic()
        #: Set when a budgeted caller stopped waiting before the batch fired; the
        #: collector skips it rather than encoding a text nobody is waiting for.
        self.abandoned = False
        #: A bounded reference to the request-local encoding operation (or
        #: ``None`` when the caller is not inside a marked encoding stage). The
        #: ticket carries no request/tenant identifier or text metadata for it.
        self.timing = timing
        #: Per-ticket ordered refusal choice (#16154). Data-free; unmarked
        #: tickets carry a signal-less choice that always behaves as before.
        self.choice = RefusalChoice(refusal)
        self.done = threading.Event()
        self.vectors: list[list[float]] | None = None
        self.error: BaseException | None = None
        self.omitted = False
        #: How long this ticket waited before its batch fired (ms). Measured,
        #: not inferred: it is the number that shows whether the bound is being
        #: respected, and the p95 of it is what the operator watches.
        self.future = 0.0


class _WriteTicket:
    """One chunk of a low-priority write batch queued through the collector.

    Kept separate from :class:`_Ticket` on purpose: write chunks never carry a
    query's request-timing/refusal signal, never coalesce into a query batch,
    and return a whole row list rather than one row.
    """

    __slots__ = ("done", "error", "fired", "lane", "rows", "submitted_at",
                 "texts", "timeout_s")

    def __init__(self, texts: Sequence[str],
                 timeout_s: float | None = None,
                 *, lane: str = PRIORITY_LANE_INTERACTIVE_WRITE) -> None:
        self.texts = list(texts)
        self.timeout_s = timeout_s
        self.lane = (lane if lane in WRITE_PRIORITY_LANES
                     else PRIORITY_LANE_INTERACTIVE_WRITE)
        self.submitted_at = time.monotonic()
        self.done = threading.Event()
        #: Set when this write chunk FIRES (starts encoding), before ``done`` is
        #: set after the encode returns; lets the submitter bound the pre-fire
        #: phase and the encode budget separately.
        self.fired = threading.Event()
        self.rows: list[list[float]] | None = None
        self.error: BaseException | None = None


class _Latency:
    """A bounded reservoir with ``p50``/``p95`` — one per measured quantity.

    ⛔ A MEAN IS NOT A READING HERE. Encode latency is bimodal (a warm encode is
    25-43 ms, a cold one seconds), so the mean lands in the valley between two
    populations and describes neither. The two percentiles are what the issue
    asks for and what an operator can act on.
    """

    __slots__ = ("_lock", "_samples", "_total")

    def __init__(self, window: int = LATENCY_WINDOW) -> None:
        self._lock = threading.Lock()
        self._samples: collections.deque[float] = collections.deque(maxlen=window)
        #: Every observation ever, so "how many encodes has this process done"
        #: is answerable even after the reservoir has rolled over.
        self._total = 0

    def note(self, value: float) -> None:
        with self._lock:
            self._samples.append(value)
            self._total += 1

    def reset(self) -> None:
        with self._lock:
            self._samples.clear()
            self._total = 0

    def snapshot(self) -> dict:
        with self._lock:
            samples = sorted(self._samples)
            total = self._total
        view: dict[str, Any] = {"n": total, "window": len(samples)}
        if samples:
            view["p50"] = round(_percentile(samples, 0.50), 2)
            view["p95"] = round(_percentile(samples, 0.95), 2)
            view["max"] = round(samples[-1], 2)
        else:
            # None, never 0: "no observation" and "cost nothing" are different
            # claims, and a dashboard that cannot tell them apart reads an
            # unwarmed process as an infinitely fast one.
            view["p50"] = view["p95"] = view["max"] = None
        return view


def _percentile(sorted_samples: list[float], quantile: float) -> float:
    """Nearest-rank percentile over an already-sorted, non-empty list.

    Nearest-rank rather than linear interpolation on purpose: every published
    value is then a latency the process ACTUALLY OBSERVED, which is what makes
    "p95 = 1.9 s" auditable against a log line. An interpolated percentile can
    name a number nothing ever measured.

    The formula is the textbook one — the ``ceil(q * n)``-th smallest, 1-indexed
    — rather than ``round(q * (n - 1))``, which is the interpolating variant's
    index and gives p50 = the upper of the two middles on an even sample. One
    definition, so a reading quoted from ``/health`` matches one computed from
    the same numbers by hand.
    """
    index = math.ceil(quantile * len(sorted_samples)) - 1
    return sorted_samples[min(max(index, 0), len(sorted_samples) - 1)]


class _WriteStats:
    """Additive write-lane telemetry (#16528) — query ``latency`` is untouched.

    Counters live on a module-owned object rather than on ``_Collector`` so a
    direct-external write (which deliberately bypasses the collector) is counted
    in the same place as a queued local write, and a backing swap does not erase
    the write lane's last distribution.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.submissions = 0
        self.chunks = 0
        self.declines = 0
        self.overload_yields = 0
        self.queue_ms = _Latency()
        self.encode_ms = _Latency()
        self.yield_wait_ms = _Latency()
        self.chunk_sizes = _Latency()

    def note_submission(self) -> None:
        with self._lock:
            self.submissions += 1

    def note_chunk(self, *, size: int, queue_ms: float,
                   encode_ms: float) -> None:
        with self._lock:
            self.chunks += 1
        self.chunk_sizes.note(float(size))
        self.queue_ms.note(max(0.0, queue_ms))
        self.encode_ms.note(max(0.0, encode_ms))

    def note_decline(self) -> None:
        with self._lock:
            self.declines += 1

    def note_overload_yield(self, waited_ms: float) -> None:
        with self._lock:
            self.overload_yields += 1
        self.yield_wait_ms.note(max(0.0, waited_ms))

    def snapshot(self) -> dict:
        with self._lock:
            submissions = self.submissions
            chunks = self.chunks
            declines = self.declines
            overload_yields = self.overload_yields
        return {
            "submissions": submissions,
            "chunks": chunks,
            "declines": declines,
            "overload_yields": overload_yields,
            "queue_ms": self.queue_ms.snapshot(),
            "encode_ms": self.encode_ms.snapshot(),
            "yield_wait_ms": self.yield_wait_ms.snapshot(),
            "chunk_sizes": self.chunk_sizes.snapshot(),
        }


#: #16528 — the process-wide write-lane telemetry, reset by :func:`reset_seam`.
_write_stats = _WriteStats()


class _QueryEmbedCache:
    """Bounded in-memory LRU/TTL cache for query embeddings (#17955).

    The cache key is ``(backing identity, normalised query text)``, so a
    model/pooling/format/URL change misses rather than serving a stale vector.
    Entries are capped by count AND estimated bytes; the returned vector is a
    fresh list so a caller mutating its result cannot corrupt the cache. A TTL
    of 0 disables caching (every lookup is a miss and no put stores anything).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: collections.OrderedDict[
            tuple[Any, ...], tuple[float, tuple[float, ...], int]
        ] = collections.OrderedDict()
        self._bytes = 0
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._expired = 0

    def get(self, key: tuple[Any, ...], *, ttl_s: float) -> list[float] | None:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return None
            expires_at, vector, size = entry
            if ttl_s <= 0.0 or now >= expires_at:
                self._entries.pop(key, None)
                self._bytes -= size
                if ttl_s > 0.0:
                    self._expired += 1
                self._misses += 1
                return None
            # Refresh LRU recency while preserving insertion-ordered dict use.
            self._entries.pop(key, None)
            self._entries[key] = entry
            self._hits += 1
            return list(vector)

    def put(self, key: tuple[Any, ...], vector: Sequence[float], *,
            ttl_s: float, max_entries: int, max_bytes: int) -> None:
        if ttl_s <= 0.0 or max_entries <= 0 or max_bytes <= 0:
            return
        values = tuple(float(x) for x in vector)
        if not values:
            return
        size = 40 * len(values) + 2 * sum(
            len(str(part)) for part in key) + 160
        if size > max_bytes:
            return
        expires_at = time.monotonic() + ttl_s
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._bytes -= old[2]
            self._entries[key] = (expires_at, values, size)
            self._bytes += size
            while self._entries and (
                    len(self._entries) > max_entries
                    or self._bytes > max_bytes):
                _oldest_key, (_exp, _vec, old_size) = next(
                    iter(self._entries.items()))
                self._entries.pop(_oldest_key, None)
                self._bytes -= old_size
                self._evictions += 1

    def clear(self, *, reset_stats: bool = True) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0
            if reset_stats:
                self._hits = 0
                self._misses = 0
                self._evictions = 0
                self._expired = 0

    def snapshot(self) -> dict:
        with self._lock:
            entries = len(self._entries)
            in_bytes = self._bytes
            hits = self._hits
            misses = self._misses
            evictions = self._evictions
            expired = self._expired
        return {
            "entries": entries,
            "bytes": in_bytes,
            "max_entries": resolve_query_cache_max_entries(),
            "max_bytes": resolve_query_cache_max_bytes(),
            "ttl_s": resolve_query_cache_ttl_s(),
            "cache_hits": hits,
            "cache_misses": misses,
            "evictions": evictions,
            "expired": expired,
        }


#: #17955 — the process-wide query-embed cache, cleared by :func:`reset_seam`.
_query_cache = _QueryEmbedCache()

#: #16529 — the process-wide async write-embedding queue (built lazily, only
#: when ``submit_write_async`` is called with the lever armed).
_write_async_queue: Any = None
_write_async_lock = threading.Lock()


def _reinit_write_async_lock_after_fork() -> None:
    """Recreate the module-level singleton lock in a forked child."""
    global _write_async_lock
    _write_async_lock = threading.Lock()


if hasattr(os, "register_at_fork"):        # pragma: no branch - platform
    os.register_at_fork(after_in_child=_reinit_write_async_lock_after_fork)


def _async_queue() -> Any:
    """The process-wide :class:`WriteEmbedQueue`, built on first use."""
    global _write_async_queue
    from .embed_write_queue import WriteEmbedQueue

    with _write_async_lock:
        if _write_async_queue is None:
            _write_async_queue = WriteEmbedQueue(
                max_queue=resolve_write_queue_max())
        return _write_async_queue


def submit_write_async(
        texts: Sequence[str], *,
        on_vectors: Any,
        on_decline: Any = None,
        label: str = "write") -> bool:
    """Queue a batch for background write-embedding (#16529).

    Returns ``False`` when the lever is OFF (the caller keeps its synchronous
    default) or when the bounded queue declined the item at SUBMIT time — in the
    decline case a counter is incremented and ``on_decline`` is invoked. No
    repair hint is logged for a submit-time decline: the caller answers it with
    its synchronous encode, so the row is embedded (runbook §4.1.1e). ``True``
    means accepted; the worker drains it through :func:`encode_texts`, and an
    ACCEPTED item that later fails or is dropped by a stopped/timed-out
    shutdown does emit the latched repair hint naming
    ``tools/record_vector_backfill.py`` / ``graph-scripts/backfill_embeddings.py``.
    """
    if not resolve_write_async_enabled():
        return False
    queue = _async_queue()
    return queue.submit(texts, on_vectors=on_vectors, on_decline=on_decline,
                        label=label)


def shutdown_write_async(*, drain: bool = True,
                        timeout: float | None = None) -> None:
    """Stop and clear the async write-embedding queue (#16529).

    Called from the hosted lifespan teardown and from :func:`reset_seam`. A
    drain lets accepted items finish before the consumer exits; a bounded
    timeout keeps a wedged backing from holding shutdown open.
    """
    global _write_async_queue
    from .embed_write_queue import DEFAULT_DRAIN_S, reset_repair_hint

    with _write_async_lock:
        queue = _write_async_queue
    if queue is not None:
        queue.stop(
            drain=drain,
            timeout=DEFAULT_DRAIN_S if timeout is None else timeout)
        # ⛔ Clear the singleton UNCONDITIONALLY: `stop()` sets `_closed=True`
        # even when the bounded drain timed out (a wedged backing), so keeping a
        # not-yet-gone queue here would wedge every future submit on a closed
        # queue for the life of the process. The old consumer keeps draining
        # its in-flight item on its own thread; the next submit builds a fresh
        # queue (a new bound — see docs/infra-runbook.md).
        with _write_async_lock:
            if _write_async_queue is queue:
                _write_async_queue = None
    reset_repair_hint()


def _async_queue_status() -> dict:
    """The additive ``write_lane.async_queue`` block (#16529)."""
    enabled = resolve_write_async_enabled()
    max_size = resolve_write_queue_max()
    queue = _write_async_queue
    if queue is None:
        return {
            "enabled": enabled,
            "max_size": max_size,
            "queued": 0,
            "in_flight": 0,
            "enqueued": 0,
            "completed": 0,
            "dropped_full": 0,
            "failed": 0,
            "oldest_pending_s": None,
            "last_error": None,
        }
    snapshot = queue.stats()
    return {"enabled": enabled, **snapshot}


#: How long ``_Collector.stop`` waits for an in-flight encode before returning.
#: A run-time bound on the JOIN, never a licence to close the backing early —
#: see :func:`_retire`.
_STOP_JOIN_S = 5.0

#: How long :func:`_close_when_idle` waits for a retired collector's in-flight
#: encode before it closes the backing anyway and says so. Deliberately far above
#: any legitimate encode so the warn-and-force branch is pathological only.
_RETIRE_JOIN_S = _STOP_JOIN_S + DEFAULT_TIMEOUT_S + 30.0

#: The decline a ticket gets when the collector is STOPPED before its batch was
#: encoded. Named so a caller can tell teardown from an encoder failure.
_STOPPED_BEFORE_ENCODE = (
    "embed seam: the collector was stopped before this query's batch was encoded")

#: The decline a ticket gets when the collector's own bookkeeping (not the
#: backing call, which carries its own exception) failed for its batch.
_BATCH_FAULTED = (
    "embed seam: batch failed before this query's answer was produced")

#: The decline a ticket gets when it is submitted to a collector that has been
#: STOPPED. A stopped collector is TERMINAL: see :meth:`_Collector.stop`.
_COLLECTOR_CLOSED = (
    "embed seam: this collector has been stopped and cannot be reused")


def _priority_snapshot_zero() -> dict:
    """The additive #16684 priority block when no collector exists yet."""
    return {
        "order": list(PRIORITY_LANES),
        "queued": {lane: 0 for lane in PRIORITY_LANES},
        "served": {lane: 0 for lane in PRIORITY_LANES},
        "consecutive_interactive_batches": 0,
        "interactive_burst_limit": resolve_write_priority_burst(),
        "background_age_promote_s": resolve_write_background_age_s(),
        "background_fairness_promotions": 0,
        "query_budget_declines": 0,
    }


class _Collector:
    """The bounded collection window: one queue, one thread, one hard deadline.

    THE BOUND, PRECISELY. The window opens when the FIRST ticket of a batch is
    dequeued and closes ``max_wait_ms`` later — OR earlier, when the batch
    reaches ``max_batch``. A ticket that arrives at 19.9 ms of a 20 ms window is
    served by the batch that fires at 20 ms; a ticket that arrives at 20.1 ms
    joins the NEXT batch, which opens a FRESH window of its own. The deadline is
    therefore never extended by an arrival, which is the property the batching
    literature demands and the one an "wait until the queue is empty or N ms
    since the LAST arrival" design loses.

    WHY A THREAD AND NOT ``asyncio``. The seam is called from synchronous code
    on the read lane (``CONTROL_PLANE_READ_WORKERS`` daemon workers) and from
    the write folds, which run on their own threads. A dedicated blocking
    collector serves all of them with one implementation, and the encode must
    run on a thread whose intra-op pin we can re-assert (#10296) — an
    ``asyncio`` task would run the forward pass on whichever loop thread
    happened to be scheduled, so the pin would become a guess.

    ⛔ ONE FORWARD PASS AT A TIME. The collector is a single thread and the
    backing is called from it, so encodes are serialised. That is deliberate: N
    concurrent encodes on shared cores are what produced the 2-4 s measurement,
    and serialising them behind a batching queue is the scheduling change the
    issue asks for. It also gives the pin one place to be asserted.
    """

    def __init__(self, backing_factory, write_backing_factory=None,
                 write_stats: _WriteStats | None = None) -> None:
        self._backing_factory = backing_factory
        #: #16528 — local write batches use the same single collector thread so
        #: the intra-op pin (#10296) and one-forward-pass-at-a-time ceiling stay
        #: intact; ``_write_backing_factory`` lets an independent local write
        #: backing resolve without touching the query backing.
        self._write_backing_factory = (
            write_backing_factory if write_backing_factory is not None
            else backing_factory)
        self._write_stats = (
            write_stats if write_stats is not None else _WriteStats())
        self._lock = threading.Lock()
        self._query_queue: collections.deque[_Ticket] = collections.deque()
        #: Back-compat alias for existing callers/tests that inspect the pending
        #: query queue as ``collector._queue``.
        self._queue = self._query_queue
        #: Low-priority write chunks. The scheduler NEVER starts a write chunk
        #: while any query waits, so an arriving query preempts between chunks.
        self._write_queue: collections.deque[_WriteTicket] = collections.deque()
        self._wakeup = threading.Condition(self._lock)
        #: True while a write chunk's backing call is executing on the collector
        #: thread; lets a write-lever swap close the OLD backing once idle
        #: without joining a live collector forever.
        self._write_in_flight = False
        self._write_boot_in_flight = False
        #: Counter incremented each time a booting write chunk is popped; a
        #: waiting query observes a new value and sizes its valve for that boot.
        self._write_boot_seq = 0
        #: True while a query batch's backing call is paying a worker boot on the
        #: collector thread; lets a queued write chunk's ticket valve size for
        #: that phase instead of reporting a false TimeoutError (#16528).
        self._query_boot_in_flight = False
        #: True while a query batch is collected/fired on the collector thread;
        #: lets a queued write chunk's ticket valve account for the batch ahead,
        #: booting or warm (#16528 review P2).
        self._query_in_flight = False
        #: Counter incremented each time a query batch is popped; a waiting write
        #: chunk observes a new value and extends its valve for that batch.
        self._query_batch_seq = 0
        #: Counter incremented each time a booting query batch is popped; a
        #: waiting write chunk observes a new value and extends its valve.
        self._query_boot_seq = 0
        self._thread: threading.Thread | None = None
        self._stop = False
        #: Set by :meth:`stop` and NEVER cleared. A stopped collector must not be
        #: reusable: :meth:`_ensure_thread_unlocked` used to reset ``_stop`` and
        #: start a fresh thread on the SAME object, so a late submit on a captured
        #: collector (after ``reset_seam`` cleared the module globals) ran a batch
        #: through a freshly constructed backing that nothing would ever close
        #: (review: ``stop()``'s "nothing fires afterwards" was false).
        self._closed = False
        #: Per-backing counters. Reset by :func:`reset_seam`.
        self.submissions = 0
        self.batches = 0
        self.coalesced = 0
        self.declines = 0
        self.query_budget_declines = 0
        self.wait_ms = _Latency()
        self.collect_ms = _Latency()
        self.encode_ms = _Latency()
        self.batch_size = _Latency()
        #: #16684 priority scheduling state (guarded by ``self._wakeup``).
        self._consecutive_interactive_batches = 0
        self._background_fairness_promotions = 0
        self._served_by_lane: dict[str, int] = {
            lane: 0 for lane in PRIORITY_LANES}
        #: When the batch currently being collected was DEQUEUED — the instant
        #: its window opened. Set by :meth:`_collect`, read by :meth:`_fire`.
        #: Collector-thread-only, so it needs no lock.
        self._window_opened_at: float | None = None
        #: #17955 — consecutive singleton query batches, driving the adaptive
        #: zero-timer bypass; and how many batches fired with no window delay.
        self._adaptive_idle_singletons = 0
        self._adaptive_zero_timer_batches = 0

    # ── submission (any thread) ─────────────────────────────────────────

    def submit(self, text: str, *, timeout_s: float,
               timing=None, refusal=None,
               max_wait_s: float | None = None) -> list[list[float]] | None:
        """Queue one query embed and block until its batch has answered.

        ``max_wait_s`` (#16684) bounds the TOTAL wait (queue + encode). When it
        expires the ticket is abandoned/removed and :class:`QueryEmbedBudgetExceeded`
        is raised so the read path can disclose the dense-leg decline instead of
        blowing the transport wait bound.
        """
        ticket = _Ticket(text, timing=timing, refusal=refusal)
        budget_deadline = (
            ticket.submitted_at + max(0.0, float(max_wait_s))
            if max_wait_s is not None else None
        )
        try:
            # Ordered admission: a final refusal already published wins even
            # before submission (no queue entry, no submission observation).
            if not ticket.choice.admit():
                self._deliver_omission(ticket)
                raise QueryOmitted()
            started = False
            with self._wakeup:
                if not self._closed:
                    # #16154: queue time starts at submission (same instant as
                    # the existing `wait_ms` origin) — only when accepted.
                    _observe_timing(timing.on_submitted if timing else None,
                                    ticket.submitted_at)
                    self._query_queue.append(ticket)
                    self.submissions += 1
                    started = self._ensure_thread_unlocked()
                    self._wakeup.notify()
            if not started:
                # ⛔ NOT a re-arm, and this covers BOTH teardown windows the two
                # reviews found. (a) A teardown is IN PROGRESS: the collector has been
                # told to stop and is finishing an encode, so a ticket queued now would
                # wait out its whole bound (a boot's worth, on ``worker``) for a thread
                # that will exit without looking at it. (b) The thread has ALREADY
                # exited: the pre-fix path cleared ``_stop`` and started a fresh thread
                # on this collector, which ran a batch through a backing constructed
                # after teardown — one nothing would ever close (the 432 MB leak
                # ``reset_seam`` promises not to leave). ``stop()`` is TERMINAL; both
                # windows decline by name instead.
                if ticket.choice.local_exit():
                    self._deliver_omission(ticket)
                    raise QueryOmitted()
                raise RuntimeError(_COLLECTOR_CLOSED)
            # ⛔ The wait is bounded by the collection window PLUS the budget of the
            # PHASE it is guarding — the start-up budget while a worker boot is in
            # flight, the request budget otherwise (see :func:`resolve_ticket_wait_s`).
            # A ticket whose batch has not fired by then is a DECLINE, not an
            # indefinite park: a wedged collector must not be able to hang a read
            # lane worker, which is the #13528 shape this seam sits under.
            fired_by = resolve_ticket_wait_s(timeout_s)
            with self._lock:
                write_booting = self._write_boot_in_flight
                write_busy = write_booting or self._write_in_flight
            if write_busy:
                # A query may be queued behind a write chunk on the shared
                # collector thread — booting or already encoding. Size the valve
                # for the chunk ahead (its boot if any + its own call budget) AND
                # this query's own wait (window + its own call budget): the wait
                # below is on `done`, set only after its encode returns (#16528
                # review P2).
                ahead = resolve_timeout_s()
                if write_booting:
                    ahead += resolve_worker_startup_s()
                own = (max(resolve_max_wait_ms(), 0.0) / 1000.0
                       + resolve_timeout_s()
                       + _TICKET_WAIT_SLACK_S)
                same_backing = resolve_write_backing() == resolve_backing()
                if self._query_boot_phase() and not (
                        write_booting and same_backing):
                    own += resolve_worker_startup_s()
                fired_by = max(fired_by, ahead + own)
            wait_for = fired_by
            budget_bound_won = False
            if budget_deadline is not None:
                remaining_budget = max(
                    0.0, budget_deadline - time.monotonic())
                if remaining_budget <= fired_by:
                    wait_for = remaining_budget
                    budget_bound_won = True
                else:
                    wait_for = fired_by
            if not ticket.done.wait(wait_for):
                # #16154: decide the ordered choice BEFORE removing/declining.
                # A prior final refusal wins over local waiter expiry, even
                # when the best-effort queue removal loses its race.
                if ticket.choice.local_exit():
                    with self._lock, _swallow_value_error():
                        self._query_queue.remove(ticket)
                    self._deliver_omission(ticket)
                    raise QueryOmitted()
                # Drop it so the collector does not encode a text nobody is waiting
                # for (the caller has already declined).
                ticket.abandoned = True
                with self._lock, _swallow_value_error():
                    self._query_queue.remove(ticket)
                if budget_bound_won:
                    with self._lock:
                        self.query_budget_declines += 1
                    timed_out = QueryEmbedBudgetExceeded(
                        f"embed seam: interactive query embed exceeded its "
                        f"{float(max_wait_s):.2f}s budget — dense leg declined")
                    _note_decline(timed_out)
                    raise timed_out
                # ⛔ RECORD it. This raise happens OUTSIDE ``_fire``, so without this
                # the decline left no trace at all: ``last_decline`` stayed null and
                # the runbook told an operator to read that absence as "it was only
                # the boot" — the one reading that is inverted whenever the valve
                # fires. A ticket that waited out its whole bound is a WEDGE.
                timed_out = TimeoutError(
                    f"embed seam: no batch fired for this query within "
                    f"{fired_by:.2f}s — the collector is wedged or the backing never "
                    f"answered")
                _note_decline(timed_out)
                raise timed_out
            if ticket.omitted:
                raise QueryOmitted()
            if ticket.error is not None:
                raise ticket.error
            return ticket.vectors
        finally:
            # #16154: finish observing THIS submitting call on every exit —
            # success, backing error, local wait expiry, shutdown or refusal.
            # Any open queue/call segment stops here and later collector
            # callbacks for this ticket are ignored (operation identity + the
            # operation's finished flag).
            if timing is not None:
                _observe_timing(timing.on_submission_finished,
                                time.monotonic())

    #: How often a waiting write chunk re-reads the query lane's boot phase.
    #: Bounded polling keeps a LATE-arriving preempting boot visible — the query
    #: batch is popped after this write was queued, so an up-front sample alone
    #: misses it — while a fired chunk wakes on its own event immediately.
    _PHASE_POLL_S = 0.05

    @staticmethod
    def _write_yield_budget_s() -> float:
        """Worst-case host-overload yield a queued write chunk may pay."""
        try:
            if not resolve_write_host_backpressure():
                return 0.0
            return max(0.0, resolve_write_yield_ms() / 1000.0)
        except Exception:
            return 0.0

    @staticmethod
    def _write_boot_phase() -> bool:
        """``write_backing_booting()`` that cannot kill the collector.

        A probe error is not a boot — the backing call itself will raise or
        answer — and it must never leave the collector thread dead or the
        shared ``_write_boot_in_flight`` flag stuck True (#16528 review).
        """
        try:
            return write_backing_booting()
        except Exception:
            _logger.warning(
                "embed seam: write backing boot probe failed — treating as "
                "not booting (#16528)", exc_info=True)
            return False

    @staticmethod
    def _query_boot_phase() -> bool:
        """``backing_booting()`` that cannot kill the collector."""
        try:
            return backing_booting()
        except Exception:
            _logger.warning(
                "embed seam: query backing boot probe failed — treating as "
                "not booting (#16528)", exc_info=True)
            return False

    def _query_ahead_bound(self) -> tuple[float, int | None]:
        """Pre-fire bound a queued write chunk owes the query batch ahead.

        The query batch on the shared collector may be booting and/or encoding;
        the write chunk must not time out a healthy batch ahead of it (#16528
        review P2). Returns the bound and the batch sequence it covers.
        """
        with self._lock:
            query_busy = self._query_in_flight or self._query_boot_in_flight
            query_boot = self._query_boot_in_flight
            seq = self._query_batch_seq
        if not query_busy:
            return 0.0, None
        ahead = max(resolve_max_wait_ms(), 0.0) / 1000.0
        if query_boot:
            ahead += resolve_worker_startup_s()
        ahead += resolve_timeout_s() + _TICKET_WAIT_SLACK_S
        return ahead, seq

    def _write_fire_bound(self, timeout_s: float) -> tuple[float, int | None]:
        """Bound for one write chunk to FIRE, plus the query-batch seq it covers.

        ``resolve_ticket_wait_s(..., write_lane=True)`` sizes the write's OWN
        phase. A query batch ahead of it on the shared collector may be booting
        and/or encoding, so that case takes the larger of the write valve and the
        query-ahead bound. The host-overload yield is added because that is a
        legitimate pre-fire wait the chunk is configured to pay (#16528 review P1).
        """
        bound = resolve_ticket_wait_s(timeout_s, write_lane=True)
        ahead, seq = self._query_ahead_bound()
        if seq is not None:
            bound = max(bound, ahead)
        return bound + self._write_yield_budget_s(), seq

    def submit_write(self, texts: Sequence[str], *,
                     timeout_s: float,
                     max_wait_s: float | None = None,
                     lane: str | None = None) -> list[list[float]] | None:
        """Queue one low-priority write chunk and block until it is answered.

        Unlike :meth:`submit`, a write chunk carries no query timing/refusal
        signal and is never coalesced into a query batch. Its PRE-FIRE wait is
        bounded by the ticket valve (sized for the configured yield and any
        booting phase ahead of it) so a wedged collector cannot park a writer.
        Once FIRED, the backing call owns its own budget: worker/external enforce
        ``timeout_s`` inside ``encode``, and the in-process forward pass is
        uninterruptible and deliberately NOT abandoned by a client timer (#5004).

        When ``max_wait_s`` is set (live ``bounded=True`` DERIVED entity writes,
        #16675), BOTH pre-fire queue wait and post-fire wait are capped to
        ``max_wait_s``: an unfired ticket is removed from ``_write_queue`` cleanly
        and :class:`WriteEmbedBudgetExceeded` is raised so the interactive create
        returns its ID within the transport wait bound instead of 504ing.
        """
        resolved_lane = lane if lane is not None else current_write_priority_lane()
        ticket = _WriteTicket(
            texts, timeout_s=timeout_s,
            lane=(resolved_lane if resolved_lane in WRITE_PRIORITY_LANES
                  else PRIORITY_LANE_INTERACTIVE_WRITE))
        with self._wakeup:
            if self._closed:
                raise RuntimeError(_COLLECTOR_CLOSED)
            self._write_queue.append(ticket)
            started = self._ensure_thread_unlocked()
            self._wakeup.notify()
        if not started:
            raise RuntimeError(_COLLECTOR_CLOSED)
        if max_wait_s is not None:
            wait_budget = max(0.0, float(max_wait_s))
            deadline = time.monotonic() + wait_budget
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                if ticket.fired.wait(min(remaining, self._PHASE_POLL_S)):
                    break
            if not ticket.fired.is_set():
                removed = False
                with self._lock:
                    try:
                        self._write_queue.remove(ticket)
                        removed = True
                    except ValueError:
                        pass
                if removed:
                    timed_out = WriteEmbedBudgetExceeded(
                        "embed seam: bounded write chunk did not fire within "
                        f"{wait_budget:.2f}s (write lane contended)")
                    self._write_stats.note_decline()
                    _note_decline(timed_out)
                    raise timed_out
            remaining = deadline - time.monotonic()
            if not ticket.done.is_set() and (
                    remaining <= 0.0 or not ticket.done.wait(remaining)):
                timed_out = WriteEmbedBudgetExceeded(
                    "embed seam: bounded write chunk did not finish within "
                    f"{wait_budget:.2f}s (write lane slow)")
                self._write_stats.note_decline()
                _note_decline(timed_out)
                raise timed_out
            if ticket.error is not None:
                raise ticket.error
            return ticket.rows
        fired_by, seen_seq = self._write_fire_bound(timeout_s)
        deadline = time.monotonic() + fired_by
        # A write chunk may be extended for at most ONE query batch that was not
        # already counted at submit. The priority scheduler may legitimately
        # starve a write behind sustained query traffic, but the valve is a
        # WEDGE backstop and must still fire — renewing on every batch would
        # park a write caller indefinitely (#16528 review P2).
        extended_once = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            if ticket.fired.wait(min(remaining, self._PHASE_POLL_S)):
                break
            ahead, seq = self._query_ahead_bound()
            if seq is not None and seq != seen_seq and not extended_once:
                # A query batch that arrived AFTER this write was queued popped
                # ahead of it (booting or warm): extend once so a healthy batch
                # ahead is not timed out.
                extended_once = True
                seen_seq = seq
                extended = ahead + self._write_yield_budget_s()
                fired_by = max(fired_by, extended)
                deadline = max(deadline, time.monotonic() + extended)
        if not ticket.fired.is_set():
            with self._lock, _swallow_value_error():
                self._write_queue.remove(ticket)
            timed_out = TimeoutError(
                "embed seam: no batch fired for this write chunk within "
                f"{fired_by:.2f}s — the collector is wedged or the backing "
                "never answered")
            self._write_stats.note_decline()
            _note_decline(timed_out)
            raise timed_out
        # Fired: the chunk is inside its backing call. Do NOT put a second
        # client timer around it. Worker/external backings already enforce
        # ``timeout_s`` on their own round trip (the worker's boot is bounded by
        # the start-up lever inside ``encode``), while the in-process forward
        # pass cannot be interrupted and abandoning it at ~30 s would silently
        # drop a vector it was about to deliver — the #5004 class
        # ``DEFAULT_TIMEOUT_S`` forbids (#16528 review P1). The collector always
        # sets ``done`` (``_run``'s finally declines a chunk that faulted before
        # the encode could run).
        ticket.done.wait()
        if ticket.error is not None:
            raise ticket.error
        return ticket.rows

    # ── the collector thread ────────────────────────────────────────────

    def _ensure_thread_unlocked(self) -> bool:
        """Start the collector thread if it is not alive. False ⇒ closed."""
        if self._closed:
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop = False
        self._thread = threading.Thread(
            target=self._run, name="embed-seam-collector", daemon=True)
        self._thread.start()
        return True

    def _run(self) -> None:
        while True:
            work = self._collect()
            if work is None:
                return
            lane, payload = work
            if lane == "query":
                batch = payload
                if self._stop:
                    # ⛔ ``stop()`` landed between the DEQUEUE and the fire. Encoding
                    # this batch would (a) make a stopped collector do work the
                    # deployment has already torn down, and (b) re-resolve a backing
                    # through :func:`active_backing` — constructing a fresh worker
                    # (432 MB) that nothing will close, which is the opposite of what
                    # ``reset_seam`` promises. Decline instead (review F5).
                    with self._wakeup:
                        self._query_boot_in_flight = False
                        self._query_in_flight = False
                    for ticket in batch:
                        self._decline(ticket, _STOPPED_BEFORE_ENCODE)
                    return
                # ⛔ THE COLLECTOR MUST NOT DIE. If it did, every later submission
                # would sit until its own bound expired and then raise, which
                # presents as "the embedder got slow" rather than "the scheduler
                # stopped". `_fire` already hands any backing failure to every
                # waiter; this is the belt for a fault in the bookkeeping between
                # that and the ticket loop, so one bad batch cannot take the seam
                # down for the rest of the process.
                try:
                    self._fire(batch)
                except Exception:
                    _logger.warning(
                        "embed seam: a batch faulted outside the backing call — the "
                        "collector continues (#14186)", exc_info=True)
                    for ticket in batch:
                        self._decline(ticket, _BATCH_FAULTED)
                finally:
                    with self._wakeup:
                        self._query_boot_in_flight = False
                        self._query_in_flight = False
            else:
                # #16528 — low-priority write chunk.
                ticket = payload
                if self._stop:
                    with self._wakeup:
                        self._write_in_flight = False
                        self._write_boot_in_flight = False
                        self._wakeup.notify_all()
                    self._decline_write(ticket, _STOPPED_BEFORE_ENCODE)
                    return
                try:
                    self._fire_write(ticket)
                except Exception:
                    _logger.warning(
                        "embed seam: a write chunk faulted outside the backing "
                        "call — the collector continues (#16528)",
                        exc_info=True)
                finally:
                    # Clear the phase flags here too: a fault raised before
                    # ``_fire_write``'s own try/finally must not leave
                    # ``_write_boot_in_flight`` pinned True forever (#16528 P3).
                    with self._wakeup:
                        self._write_in_flight = False
                        self._write_boot_in_flight = False
                        self._wakeup.notify_all()
                    if not ticket.done.is_set():
                        self._decline_write(ticket, _BATCH_FAULTED)

    @staticmethod
    def _deliver_omission(ticket: _Ticket) -> None:
        """Complete one waiter with the private omission outcome (idempotent)."""
        ticket.vectors = None
        ticket.error = None
        ticket.omitted = True
        ticket.done.set()

    @staticmethod
    def _decline(ticket: _Ticket, message: str) -> None:
        """Hand ``ticket`` a named error instead of an answer. Idempotent."""
        if ticket.done.is_set():
            return
        # #16154: order a prior final refusal against this genuine local exit.
        # If refusal won, deliver omission once; a later refusal never relabels
        # an earlier local exit.
        if ticket.choice.local_exit():
            _Collector._deliver_omission(ticket)
            return
        if ticket.done.is_set():
            return
        ticket.error = RuntimeError(message)
        ticket.done.set()

    @staticmethod
    def _decline_write(ticket: _WriteTicket, message: str) -> None:
        """Hand one write chunk a named error instead of rows. Idempotent."""
        if ticket.done.is_set():
            return
        ticket.error = RuntimeError(message)
        ticket.fired.set()
        ticket.done.set()

    def _record_batch_metrics(self, tickets: list[_Ticket]) -> None:
        """Record batch count/size/coalescing for ACTUAL model participants."""
        self.batches += 1
        self.batch_size.note(float(len(tickets)))
        self.coalesced += len(tickets) - 1

    def _note_encode_ms(self, backing: EmbeddingBacking | None,
                        started: float) -> None:
        """Publish one encode_ms sample for a batch that reached preparation.

        Preserved verbatim from #14186/#16154: startup reported by the backing
        is subtracted, and ``started`` precedes factory resolution as before.
        """
        bootstrap_ms = 0.0
        startup_probe = getattr(backing, "last_startup_ms", None)
        if callable(startup_probe):
            with _swallow_base_exception():
                bootstrap_ms = float(startup_probe())
        self.encode_ms.note(
            max(0.0, (time.monotonic() - started) * 1000.0 - bootstrap_ms))

    def _oldest_background_unlocked(self) -> _WriteTicket | None:
        """Oldest queued ``background_capture`` write ticket, or ``None``.

        Called with ``self._wakeup`` held.
        """
        for ticket in self._write_queue:
            if ticket.lane == PRIORITY_LANE_BACKGROUND:
                return ticket
        return None

    def _pop_write_ticket_unlocked(self) -> _WriteTicket | None:
        """Pop the next write ticket: interactive_write ahead of background_capture.

        FIFO within each lane. Called with ``self._wakeup`` held.
        """
        if not self._write_queue:
            return None
        for ticket in self._write_queue:
            if ticket.lane != PRIORITY_LANE_BACKGROUND:
                self._write_queue.remove(ticket)
                return ticket
        return self._write_queue.popleft()

    def priority_snapshot(self) -> dict:
        """Additive #16684 priority-lane telemetry for ``seam_status()``."""
        with self._wakeup:
            queued = {
                PRIORITY_LANE_QUERY: len(self._query_queue),
                PRIORITY_LANE_INTERACTIVE_WRITE: sum(
                    1 for t in self._write_queue
                    if t.lane != PRIORITY_LANE_BACKGROUND),
                PRIORITY_LANE_BACKGROUND: sum(
                    1 for t in self._write_queue
                    if t.lane == PRIORITY_LANE_BACKGROUND),
            }
            served = dict(self._served_by_lane)
            consecutive = self._consecutive_interactive_batches
            fairness_promotions = self._background_fairness_promotions
            budget_declines = self.query_budget_declines
        return {
            "order": list(PRIORITY_LANES),
            "queued": queued,
            "served": served,
            "consecutive_interactive_batches": consecutive,
            "interactive_burst_limit": resolve_write_priority_burst(),
            "background_age_promote_s": resolve_write_background_age_s(),
            "background_fairness_promotions": fairness_promotions,
            "query_budget_declines": budget_declines,
        }

    def note_query_budget_decline(self) -> None:
        """Count one query-embed decline caused by the wait budget (#16684)."""
        with self._lock:
            self.query_budget_declines += 1

    def _collect(self) -> tuple[str, Any] | None:
        """Take the next query batch or write chunk. ``None`` ⇒ stop.

        #16684 — three priority lanes: ``interactive_query`` >
        ``interactive_write`` > ``background_capture``. Queries are drained
        ahead of both write lanes (#16528); within the write queue an interactive
        write chunk is served ahead of queued background-capture chunks, with
        bounded anti-starvation fairness: after
        :data:`DEFAULT_WRITE_PRIORITY_BURST` consecutive interactive batches (or
        once the oldest background ticket ages past
        :data:`DEFAULT_WRITE_BACKGROUND_AGE_S`) one background chunk is promoted.
        Under host overload a write chunk still yields on the condition variable
        (where an arriving query wakes it immediately).
        """
        while True:
            with self._wakeup:
                while (not self._query_queue and not self._write_queue
                       and not self._stop):
                    self._wakeup.wait()
                if self._stop:
                    # ⛔ ``stop()`` is a STOP, not a drained queue: nothing is
                    # dequeued (and therefore nothing can fire) once it is set. The
                    # tickets still in the queue were already declined by ``stop()``.
                    return None
                now = time.monotonic()
                oldest_background = self._oldest_background_unlocked()
                promote_background = False
                if oldest_background is not None:
                    interactive_waiting = bool(self._query_queue) or any(
                        t.lane != PRIORITY_LANE_BACKGROUND
                        for t in self._write_queue)
                    burst_limit = resolve_write_priority_burst()
                    age_limit = resolve_write_background_age_s()
                    background_age = now - oldest_background.submitted_at
                    promote_background = interactive_waiting and (
                        self._consecutive_interactive_batches >= burst_limit
                        or (
                            self._consecutive_interactive_batches > 0
                            and age_limit >= 0.0
                            and background_age >= age_limit
                        )
                    )
                else:
                    self._consecutive_interactive_batches = 0
                if promote_background and oldest_background is not None:
                    self._background_fairness_promotions += 1
                    ticket = oldest_background
                    self._write_queue.remove(ticket)
                    self._consecutive_interactive_batches = 0
                    self._served_by_lane[PRIORITY_LANE_BACKGROUND] += 1
                    self._write_in_flight = True
                    if self._write_boot_phase():
                        self._write_boot_in_flight = True
                        self._write_boot_seq += 1
                    return ("write", ticket)
                adaptive_zero = False
                if self._query_queue:
                    batch = [self._query_queue.popleft()]
                    # ⛔ RECORD THE BOOT PHASE AT THE POP, under this lock: a write
                    # chunk submitted while this batch is collecting/firing queues
                    # behind a worker boot (up to the startup budget) and must size
                    # its valve for that phase — see `submit_write`.
                    if self._query_boot_phase():
                        self._query_boot_in_flight = True
                        self._query_boot_seq += 1
                    self._query_in_flight = True
                    self._query_batch_seq += 1
                    self._served_by_lane[PRIORITY_LANE_QUERY] += 1
                    if oldest_background is not None:
                        self._consecutive_interactive_batches += 1
                    # ⛔ THE WINDOW OPENS HERE, not at the first ticket's submission: a
                    # ticket that arrived while the previous batch was being encoded sat
                    # in the QUEUE, and that wait is not the window's doing. Anchoring
                    # here is what makes ``collect_ms`` a quantity ``max_wait_ms``
                    # actually bounds — anchoring at submission made the two incomparable
                    # and had an operator reading a broken bound on a healthy process
                    # (review F5).
                    self._window_opened_at = time.monotonic()
                    _idle_limit = resolve_coalesce_idle_batches()
                    if (_idle_limit > 0
                            and self._adaptive_idle_singletons >= _idle_limit):
                        adaptive_zero = True
                else:
                    # Write-lane-only host-overload yield. NEVER applied to
                    # encode_query: queries are the high-priority lane and their
                    # bound/window semantics are untouched (#14186).
                    if resolve_write_host_backpressure():
                        yield_s = resolve_write_yield_ms() / 1000.0
                        if yield_s > 0.0 and _write_host_overloaded():
                            started_wait = time.perf_counter()
                            deadline = started_wait + yield_s
                            while not self._query_queue and not self._stop:
                                remaining = deadline - time.perf_counter()
                                if remaining <= 0.0:
                                    break
                                self._wakeup.wait(remaining)
                            self._write_stats.note_overload_yield(
                                (time.perf_counter() - started_wait) * 1000.0)
                            if self._stop:
                                return None
                            if self._query_queue:
                                continue
                            if not self._write_queue:
                                continue
                    ticket = self._pop_write_ticket_unlocked()
                    if ticket is None:
                        continue
                    if ticket.lane == PRIORITY_LANE_BACKGROUND:
                        self._consecutive_interactive_batches = 0
                        self._served_by_lane[PRIORITY_LANE_BACKGROUND] += 1
                    else:
                        self._served_by_lane[PRIORITY_LANE_INTERACTIVE_WRITE] += 1
                        if oldest_background is not None:
                            self._consecutive_interactive_batches += 1
                    # ⛔ MARK THE CHUNK IN FLIGHT AT THE POP, under this lock: a
                    # query submitted in the gap between the pop and
                    # ``_fire_write`` would otherwise see both flags False and
                    # skip the ahead bound, timing out a healthy chunk + query
                    # (#16528 review P3). ``_fire_write``'s finally clears it.
                    self._write_in_flight = True
                    # ⛔ RECORD THE BOOT PHASE AT THE POP TOO, under this lock, not
                    # only in ``_fire_write``: a query submitted in the gap reads
                    # ``False`` and sized its valve for the request budget while
                    # the chunk it queues behind pays a worker boot.
                    if self._write_boot_phase():
                        self._write_boot_in_flight = True
                        self._write_boot_seq += 1
                    return ("write", ticket)
            window_s = resolve_max_wait_ms() / 1000.0
            base_window_s = window_s
            if adaptive_zero and window_s > 0.0:
                # #17955 — adaptive zero-timer: once repeated singleton batches
                # show interactive concurrency ~1, stop paying the fixed window
                # and fire immediately. A multi-ticket batch below resets the
                # streak and re-arms the configured window for load.
                window_s = 0.0
            limit = resolve_max_batch()
            if window_s > 0.0:
                # ⛔ ANCHOR AT THE DEQUEUE (recorded just above), NOT at the ticket's
                # submission. `batch[0].submitted_at` is up to one whole encode in
                # the past whenever this collector was busy, so anchoring there made
                # `remaining` already <= 0 on the first iteration and fired a
                # ONE-ticket batch — every batch, under exactly the sustained load
                # batching exists for. `max()` makes the intent explicit: the window
                # can never open earlier than the moment we took the batch.
                opened_at = self._window_opened_at
                if opened_at is None:  # pragma: no cover — defensive, always set above
                    opened_at = time.monotonic()
                deadline = max(batch[0].submitted_at, opened_at) + window_s
                while len(batch) < limit:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        break
                    with self._lock:
                        if not self._query_queue:
                            # Nothing to take yet, but the window is still open:
                            # sleep on the condition, never on a poll, so an
                            # arrival wakes us immediately and a spurious wakeup
                            # costs one loop iteration.
                            self._wakeup.wait(min(remaining, 0.005))
                            continue
                        while self._query_queue and len(batch) < limit:
                            batch.append(self._query_queue.popleft())
            else:
                # Window of 0: take whatever ALREADY arrived while the previous
                # encode ran, then fire. Opportunistic coalescing with no added
                # latency — see DEFAULT_MAX_WAIT_MS_FOR_BACKING.
                with self._lock:
                    while self._query_queue and len(batch) < limit:
                        batch.append(self._query_queue.popleft())
            if len(batch) > 1:
                self._adaptive_idle_singletons = 0
            else:
                _idle_limit = resolve_coalesce_idle_batches()
                self._adaptive_idle_singletons = (
                    min(_idle_limit, self._adaptive_idle_singletons + 1)
                    if _idle_limit > 0 else 0)
            if adaptive_zero and base_window_s > 0.0:
                self._adaptive_zero_timer_batches += 1
            return ("query", batch)

    def _fire(self, batch: list[_Ticket]) -> None:
        """Encode ``batch`` in ONE call and hand each ticket its row."""
        fired_at = time.monotonic()
        # ⛔ TWO DIFFERENT QUANTITIES, published separately because conflating
        # them is a claim that cannot be true on the DEFAULT backing:
        #  * ``collect_ms`` — how long the window stayed OPEN (dequeue -> fire).
        #    THIS is what ``max_wait_ms`` bounds, so this is the bound's proof.
        #  * ``wait_ms`` — submission -> fire, i.e. END-TO-END latency. It also
        #    carries however long the ticket queued behind an in-flight encode,
        #    so on ``inprocess`` (a 0 ms window) every non-zero observation
        #    "exceeds" the published bound while the bound is fine.
        if self._window_opened_at is not None:
            self.collect_ms.note((fired_at - self._window_opened_at) * 1000.0)
            self._window_opened_at = None
        # #16154: one ordered choice per ticket BEFORE resolving the backing.
        # A refused pending member is omitted; a live neighbor with another
        # signal (or none) is untouched, and an earlier local exit is not
        # relabelled by a later refusal.
        live: list[_Ticket] = []
        for ticket in batch:
            if ticket.abandoned:
                # #16684: a budgeted caller stopped waiting before this batch
                # fired; do not spend an encode on a text nobody waits for.
                continue
            if ticket.choice.cancel_if_refused():
                self._deliver_omission(ticket)
            else:
                live.append(ticket)
        # Preserve real submission/wait observations for the batch.
        for ticket in batch:
            ticket.future = (fired_at - ticket.submitted_at) * 1000.0
            self.wait_ms.note(ticket.future)
        for ticket in live:
            if ticket.timing is not None:
                _observe_timing(ticket.timing.on_batch_fired, fired_at)
        if not live:
            return
        started = time.monotonic()
        backing: EmbeddingBacking | None = None
        rows = None
        error: BaseException | None = None
        try:
            # #16154: factory resolution, inputs and timeout are resolved
            # OUTSIDE the measured backing-call interval; they belong to the
            # request's unclassified `other` time, never to execution.
            backing = self._backing_factory()
            call_budget = resolve_timeout_s()
        except BaseException as exc:
            error = exc
            # Ordered per-ticket outcome for a genuine setup/budget failure:
            # a prior final refusal wins while the ticket is still pending.
            affected: list[_Ticket] = []
            for ticket in live:
                if ticket.choice.local_exit():
                    self._deliver_omission(ticket)
                else:
                    affected.append(ticket)
            if affected:
                self._record_batch_metrics(affected)
                self.declines += 1
                _note_decline(exc)
                self._note_encode_ms(backing, started)
                for ticket in affected:
                    ticket.error = error
                    ticket.done.set()
            return
        # #16154: recheck after ALL blocking preparation, at final per-ticket
        # commitment. Once committed, the call keeps running and the row
        # mapping stays fixed.
        participants: list[_Ticket] = []
        for ticket in live:
            if ticket.abandoned:
                # #16154 / #16684: recheck abandonment at commit time so a
                # timed-out query waiter never enters a blocking model call.
                continue
            if ticket.choice.commit():
                participants.append(ticket)
            else:
                self._deliver_omission(ticket)
        if not participants:
            # All participants were omitted after preparation: return without an
            # empty model call or empty batch metrics.
            return
        self._record_batch_metrics(participants)
        call_texts = [t.text for t in participants]
        try:
            call_started_at = time.monotonic()
            for ticket in participants:
                if ticket.timing is not None:
                    _observe_timing(ticket.timing.on_call_started,
                                    call_started_at)
            try:
                rows = backing.encode(call_texts, timeout_s=call_budget)
            finally:
                call_finished_at = time.monotonic()
                for ticket in participants:
                    if ticket.timing is not None:
                        _observe_timing(ticket.timing.on_call_finished,
                                        call_finished_at)
            if rows is not None and len(rows) != len(participants):
                raise ValueError(
                    f"backing returned {len(rows)} row(s) for "
                    f"{len(participants)} text(s)")
        except BaseException as exc:
            rows = None
            error = exc
            self.declines += 1
            _note_decline(exc)
            # ⛔ ``encode_ms`` MEASURES THE ENCODE, NOT THE BOOT (review F4). The
            # clock above starts before the backing is resolved, and for a worker that
            # call begins with ``_ensure_started(600 s)`` — so a cold first sample was
            # the 156.5 s import plus the model load, charged to a number
            # ``docs/infra-runbook.md`` tells operators is "directly comparable across
            # backings" and which the switching decision rests on. The backing says
            # how much of this call was spent reaching READY; subtract it. Nearest-rank
            # makes the tail worse (``_percentile`` is ``ceil(q*n)``, so for ``n < 20``
            # the published p95 IS the largest sample), and the first reading after a
            # switch is exactly the one taken on ``n = 1``.
            self._note_encode_ms(backing, started)
            for ticket in participants:
                ticket.error = error
                ticket.done.set()
            return
        # Same encode_ms contract for the success path (the boot-time subtraction
        # runs before rows are handed to waiters, as it always has).
        self._note_encode_ms(backing, started)
        for index, ticket in enumerate(participants):
            if error is None and rows is not None:
                ticket.vectors = [rows[index]]
            else:
                ticket.error = error
            ticket.done.set()

    def _fire_write(self, ticket: _WriteTicket) -> None:
        """Encode ONE write chunk on the collector thread and hand it rows."""
        fired_at = time.monotonic()
        ticket.fired.set()
        queue_ms = (fired_at - ticket.submitted_at) * 1000.0
        started = time.monotonic()
        backing: EmbeddingBacking | None = None
        rows: list[list[float]] | None = None
        try:
            try:
                if self._write_boot_phase():
                    with self._wakeup:
                        self._write_boot_in_flight = True
                with self._wakeup:
                    self._write_in_flight = True
                backing = self._write_backing_factory()
                budget = (resolve_timeout_s() if ticket.timeout_s is None
                          else ticket.timeout_s)
                rows = backing.encode(ticket.texts, timeout_s=budget)
                if rows is not None and len(rows) != len(ticket.texts):
                    raise ValueError(
                        f"backing returned {len(rows)} row(s) for "
                        f"{len(ticket.texts)} text(s)")
            except BaseException as exc:
                self._note_write_chunk(
                    backing, started, ticket, queue_ms)
                self._write_stats.note_decline()
                _note_decline(exc)
                ticket.error = exc
                ticket.done.set()
                return
            self._note_write_chunk(backing, started, ticket, queue_ms)
            ticket.rows = rows
            ticket.done.set()
        finally:
            with self._wakeup:
                self._write_in_flight = False
                self._write_boot_in_flight = False
                self._wakeup.notify_all()

    def _note_write_chunk(self, backing: EmbeddingBacking | None,
                          started: float, ticket: _WriteTicket,
                          queue_ms: float) -> None:
        """Record one write chunk's queue/encode timing in the write lane."""
        bootstrap_ms = 0.0
        startup_probe = getattr(backing, "last_startup_ms", None)
        if callable(startup_probe):
            with _swallow_base_exception():
                bootstrap_ms = float(startup_probe())
        encode_ms = max(
            0.0, (time.monotonic() - started) * 1000.0 - bootstrap_ms)
        self._write_stats.note_chunk(
            size=len(ticket.texts), queue_ms=queue_ms, encode_ms=encode_ms)

    def stop(self, timeout_s: float | None = None) -> None:
        """Stop the collector: decline what is queued, fire nothing new.

        ⛔ WHAT THIS USED TO DO, AND WHY IT WAS NOT A STOP (review F5). It set the
        flag and joined for a bounded time, then returned. But ``_collect`` only
        exited on the flag when the queue was EMPTY, and a ticket had already
        been popped into ``batch`` — so after ``stop()`` returned, ``_run`` still
        called ``_fire(batch)``. That fired an encode after teardown, recorded a
        decline teardown itself caused, and — after ``reset_seam`` cleared the
        module globals — constructed a FRESH backing through
        :func:`active_backing` that nothing would ever close (a 432 MB worker for
        a ``worker`` backing). Two collectors could then encode concurrently,
        breaking the one-forward-pass-at-a-time ceiling this module states.

        Now: queued tickets are declined with a named reason (their callers do
        not wait out their whole bound), a batch dequeued but not yet fired is
        declined by :meth:`_run`, and nothing fires afterwards. ``timeout_s``
        bounds only the JOIN — a caller that still sees a live collector knows an
        encode was in flight and must not close its backing yet (see
        :func:`_retire`).
        """
        bound_s = _STOP_JOIN_S if timeout_s is None else timeout_s
        with self._wakeup:
            self._stop = True
            # ⛔ TERMINAL. See :attr:`_closed`: a stopped collector that could
            # restart was the hole in "nothing fires afterwards".
            self._closed = True
            queued = list(self._query_queue)
            self._query_queue.clear()
            queued_writes = list(self._write_queue)
            self._write_queue.clear()
            self._wakeup.notify_all()
        for ticket in queued:
            self._decline(ticket, _STOPPED_BEFORE_ENCODE)
        for ticket in queued_writes:
            self._decline_write(ticket, _STOPPED_BEFORE_ENCODE)
        thread = self._thread
        if thread is not None and thread.is_alive() and \
                thread is not threading.current_thread():
            thread.join(timeout=bound_s)

    def wait_write_idle(self, timeout_s: float | None = None) -> bool:
        """Wait until no write chunk is inside its backing call (#16528)."""
        started = time.perf_counter()
        with self._wakeup:
            while self._write_in_flight:
                if timeout_s is not None:
                    remaining = timeout_s - (time.perf_counter() - started)
                    if remaining <= 0.0:
                        return False
                    self._wakeup.wait(remaining)
                else:
                    self._wakeup.wait()
            return True

    def alive(self) -> bool:
        """Whether the collector thread is still running (an encode is in flight)."""
        thread = self._thread
        return thread is not None and thread.is_alive()

    def join(self, timeout_s: float | None = None) -> None:
        """Wait for the collector thread to finish — unbounded unless told otherwise."""
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)

    def close(self) -> None:
        self.stop()

    def snapshot(self) -> dict:
        return {
            "submissions": self.submissions,
            "batches": self.batches,
            "coalesced": self.coalesced,
            "declines": self.declines,
            # ⛔ The MEDIAN batch, not a mean: batch size is the count of
            # whoever happened to be queued, so a mean is dominated by the
            # rare large batch and answers no question an operator asks.
            "median_batch": (
                self.batch_size.snapshot().get("p50") if self.batches else None),
            "wait_ms": self.wait_ms.snapshot(),
            #: The window-attributable wait (dequeue -> fire). ``max_wait_ms``
            #: bounds THIS; ``wait_ms`` above is end-to-end and is not bounded by
            #: it (see :meth:`_fire`).
            "collect_ms": self.collect_ms.snapshot(),
            "encode_ms": self.encode_ms.snapshot(),
            "batch_size": self.batch_size.snapshot(),
            # #17955 — query-embed cache and adaptive zero-timer telemetry.
            "query_cache": _query_cache.snapshot(),
            "adaptive_zero_timer_batches": self._adaptive_zero_timer_batches,
            # #16684 — additive priority-lane telemetry; the rest of the
            # /health latency block is unchanged.
            "priority": self.priority_snapshot(),
        }


class _swallow_value_error:
    """Ignore ``ValueError`` around a best-effort ``deque.remove``."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        return exc_type is not None and issubclass(exc_type, ValueError)


# ── the seam's process-wide state ────────────────────────────────────────────

_lock = threading.Lock()
#: The instantiated backing, keyed by name, so a config change retires the old
#: one (its worker is closed) rather than leaving two alive.
_backing: EmbeddingBacking | None = None
_backing_name: str | None = None
#: #16528 — an independent write-lane backing (only distinct when the write
#: lever points at external or at a different local backing than the query one).
_write_backing: EmbeddingBacking | None = None
_write_backing_name: str | None = None
_collector: _Collector | None = None
#: A test-installed backing. Never set by production code; :func:`reset_seam`
#: clears it. Declared here (rather than in the tests) because the seam must be
#: injectable WITHOUT env manipulation — a test that had to set an env var to
#: exercise a backing would be testing the resolver, not the seam.
_injected: EmbeddingBacking | None = None
#: The most recent decline, so an operator can read WHY without a log search.
_last_decline: str | None = None
_last_decline_at: float | None = None

# ── direct write in-flight tracking (#16528 review P2) ────────────────
#: An independent ``external`` / ``worker`` write runs on the CALLER's thread,
#: not the collector's, so ``collector.wait_write_idle()`` cannot see it. A
#: backing swap or reset that closed the retired backing immediately would
#: terminate a worker (or drop an HTTP response) out from under that forward
#: pass. These calls register here and close paths wait boundedly for them.
_direct_writes_lock = threading.Condition()
#: Direct writes whose backing is not resolved yet — they may target ANY
#: backing, so a close must wait for the (brief) resolution to land.
_direct_write_resolving = 0
#: id(backing) -> number of direct writes inside that backing. Keyed per
#: backing so closing an unrelated backing is never deferred by a slow boot or
#: encode on another one (#16528 review P3).
_direct_write_targets: dict[int, int] = {}


def _begin_direct_write() -> None:
    global _direct_write_resolving
    with _direct_writes_lock:
        _direct_write_resolving += 1


def _direct_write_resolved(backing: EmbeddingBacking) -> None:
    """Bind this direct write to the backing it resolved."""
    global _direct_write_resolving
    key = id(backing)
    with _direct_writes_lock:
        _direct_write_resolving -= 1
        _direct_write_targets[key] = _direct_write_targets.get(key, 0) + 1
        _direct_writes_lock.notify_all()


def _end_direct_write(backing: EmbeddingBacking | None) -> None:
    global _direct_write_resolving
    with _direct_writes_lock:
        if backing is None:
            _direct_write_resolving -= 1
        else:
            key = id(backing)
            count = _direct_write_targets.get(key, 0) - 1
            if count > 0:
                _direct_write_targets[key] = count
            else:
                _direct_write_targets.pop(key, None)
        _direct_writes_lock.notify_all()


def _direct_writes_busy(
        backings: Sequence[EmbeddingBacking] | None = None) -> bool:
    with _direct_writes_lock:
        if _direct_write_resolving > 0:
            return True
        if not _direct_write_targets:
            return False
        if backings is None:
            return True
        return any(_direct_write_targets.get(id(item), 0) > 0
                   for item in backings)


def _wait_direct_writes_idle(backings: Sequence[EmbeddingBacking],
                             timeout_s: float) -> bool:
    keys = [id(item) for item in backings]
    deadline = time.monotonic() + max(0.0, timeout_s)
    with _direct_writes_lock:
        while _direct_write_resolving > 0 or any(
                _direct_write_targets.get(key, 0) > 0 for key in keys):
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return False
            _direct_writes_lock.wait(remaining)
        return True


def _direct_write_wait_s() -> float:
    """How long a retiring backing waits for an in-flight direct write.

    An independent ``worker`` direct write pays a full start-up boot plus its
    request budget inside ``encode``; ``_RETIRE_JOIN_S`` alone (65 s) is shorter
    than that legitimate call, so sizing the wait by it would kill a cold worker
    mid-boot (#16528 review P3).
    """
    try:
        return max(_RETIRE_JOIN_S,
                   resolve_worker_startup_s() + resolve_timeout_s())
    except Exception:  # a lever read must not fail a teardown
        return _RETIRE_JOIN_S


def _close_backings_when_direct_idle(
        backings: Sequence[EmbeddingBacking]) -> None:
    """Close retired ``backings`` once no direct write is inside one of them."""
    wait_s = _direct_write_wait_s()
    if not _wait_direct_writes_idle(backings, wait_s):
        _logger.warning(
            "embed seam: closing retired %r backing after %.1fs — a direct "
            "write is STILL inside its backing call, so that write fails and "
            "this teardown's close is recorded as a decline (#16528)",
            [getattr(item, "name", item) for item in backings], wait_s)
    for item in backings:
        with _swallow_base_exception():
            item.close()

#: The last published distribution of a backing that RAN and was then replaced.
#: ⛔ Kept so ``backings[*].latency`` can answer the question its own docstring
#: claims it answers ("would the other one be better"): without it, every
#: non-selected entry is ``null`` by construction even when that backing served
#: traffic a minute ago and its reservoir was thrown away with its collector
#: (review F7). Cleared by :func:`reset_seam`.
_backing_snapshots: dict[str, dict] = {}


def _record_snapshot(name: str | None, collector: _Collector | None) -> None:
    """Remember the distribution of a backing that is about to be replaced."""
    if not name or collector is None:
        return
    with _swallow_base_exception():
        _backing_snapshots[name] = collector.snapshot()


def _note_decline(exc: BaseException) -> None:
    """Record the reason the last backing call failed. TOTAL."""
    global _last_decline, _last_decline_at
    _last_decline = f"{type(exc).__name__}: {exc}"[:400]
    _last_decline_at = time.monotonic()


def last_decline() -> str | None:
    """The last backing failure, or ``None``. Read by :func:`seam_status`."""
    return _last_decline


def _construct(name: str) -> EmbeddingBacking:
    if name == BACKING_WORKER:
        return WorkerBacking()
    if name == BACKING_EXTERNAL:
        return ExternalBacking()
    return InProcessBacking()


def _construct_write(name: str) -> EmbeddingBacking:
    """Construct the write lane's backing, with write-specific external levers."""
    if name == BACKING_EXTERNAL:
        return ExternalBacking(
            url_env=ENV_WRITE_EXTERNAL_URL,
            token_env=ENV_WRITE_EXTERNAL_TOKEN,
            model_env=ENV_WRITE_EXTERNAL_MODEL,
            format_env=ENV_WRITE_EXTERNAL_FORMAT,
            pooling_env=ENV_WRITE_EXTERNAL_POOLING,
            fallback_url_env=ENV_EXTERNAL_URL,
            fallback_token_env=ENV_EXTERNAL_TOKEN,
            fallback_model_env=ENV_EXTERNAL_MODEL,
            fallback_format_env=ENV_EXTERNAL_FORMAT,
            fallback_pooling_env=ENV_EXTERNAL_POOLING,
        )
    return _construct(name)


def _retire(retired: _Retired) -> None:
    """Stop a replaced collector and close a replaced backing — OUTSIDE the lock.

    ⛔ WHY THIS IS A FUNCTION AND NOT TWO INLINE CALLS (#14186 review). Stopping
    the collector JOINS its thread, and that thread calls :func:`active_backing`
    — which takes the module ``_lock`` — on every batch. So a caller that held
    ``_lock`` across the join would wait for a thread that is waiting for the
    lock it is holding: a BOUNDED stalemate of every ``encode_query`` for the
    join's whole duration (``_Collector.stop`` joins with an explicit
    :data:`_STOP_JOIN_S`), not an unbounded hang. The fix is the same, and the
    record says what it was: commit ``0eb23c2f``'s subject called it a "deadlock";
    it was not one (review F6). Both callers therefore mutate state under the
    lock, collect what was retired, and do the waiting after it is released.

    ⛔ AND THE CLOSE WAITS FOR THE ENCODE (review F5). ``stop()``'s join is
    bounded, so a collector can still be INSIDE an encode on the backing we are
    retiring. Closing it there makes that encode fail and records a decline the
    TEARDOWN caused — a phantom fault in the one number an operator reads. When
    the collector is still alive the backing is therefore handed to a short-lived
    daemon thread that closes it once the encode finishes: nothing is leaked, and
    nothing is closed out from under a forward pass.

    Every step is best-effort: a configuration change must not fail because the
    thing it is replacing is already broken.
    """
    if retired.collector is not None:
        retired.collector.stop()
    backings = [
        backing for backing in (retired.backing, retired.write_backing)
        if backing is not None
    ]
    if not backings:
        return
    if retired.collector is not None and retired.collector.alive():
        _close_when_idle(retired.collector, backings)
        return
    if _direct_writes_busy(backings):
        # A direct (external / independent worker) write runs on its caller's
        # thread; close only after it finishes rather than under its forward
        # pass (#16528 review P2).
        threading.Thread(
            target=_close_backings_when_direct_idle, args=(backings,),
            name="embed-seam-retire", daemon=True).start()
        return
    for backing in backings:
        with _swallow_base_exception():
            backing.close()


def _close_when_idle(collector: _Collector,
                     backing: EmbeddingBacking | Sequence[EmbeddingBacking]
                     ) -> None:
    """Close ``backing`` (or backings) once ``collector``'s encode has finished.

    Daemon on purpose: the remaining work is at most one encode, and a retire
    thread must never be able to keep the process alive.

    ⛔ THE WAIT IS BOUNDED, AND OVERRUNNING IT IS LOUD (review: ``_close_when_idle``
    joined unbounded). ``join()`` with no timeout meant a forward pass that never
    returns left this thread parked for the life of the process and the retired
    worker's 432 MB held forever — and SILENTLY, because the only thing that would
    have reported it is the code that never ran. The bound is generous (a full
    request budget plus the stop join and slack), so a legitimate encode never
    reaches it; past it the ticket has already been declared a wedge by its own
    valve, and the honest choice is to free the resource and NAME the overrun
    rather than hold it forever in silence.
    """
    backings = list(backing) if isinstance(backing, (list, tuple)) else [backing]

    def _wait_then_close() -> None:
        collector.join(timeout_s=_RETIRE_JOIN_S)
        if collector.alive():
            _logger.warning(
                "embed seam: closing a retired %r backing after %.1fs — its "
                "collector is STILL inside an encode (a forward pass that never "
                "returned), so that encode fails and this teardown's close is "
                "recorded as a decline (#14186)",
                [getattr(item, "name", item) for item in backings],
                _RETIRE_JOIN_S)
        _close_backings_when_direct_idle(backings)

    threading.Thread(
        target=_wait_then_close, name="embed-seam-retire", daemon=True).start()


class _Retired:
    """What a backing change put out of work (see :func:`_retire`)."""

    __slots__ = ("backing", "collector", "write_backing")

    def __init__(self, backing=None, collector=None, write_backing=None) -> None:
        self.backing = backing
        self.collector = collector
        self.write_backing = write_backing


def _peek_backing() -> EmbeddingBacking | None:
    """The backing currently in use — READ-ONLY, constructing nothing.

    ⛔ Why this exists next to :func:`active_backing`. That function is a MUTATION
    on first use: it constructs the backing and retires the collector it replaces.
    A caller that only wants to ASK the backing a question ("is a boot in
    flight?", :func:`resolve_ticket_wait_s`) must not do that — calling it from
    ``_Collector.submit`` retired the collector that was holding the ticket, and
    the ticket then declined with "the collector was stopped", on a healthy query.
    """
    with _lock:
        if _injected is not None:
            return _injected
        return _backing


def active_backing() -> EmbeddingBacking:
    """The backing this process is using, constructing it on first use."""
    global _backing, _backing_name, _collector
    retired = _Retired()
    with _lock:
        name = resolve_backing()
        if _injected is not None:
            return _injected
        if _backing is not None and _backing_name == name:
            return _backing
        # The lever moved (or this is the first resolution): retire the old
        # backing — a worker process is CLOSED, not leaked — and the collector
        # built for it, whose counters described the previous backing.
        retired = _Retired(_backing, _collector)
        _record_snapshot(_backing_name, _collector)
        _backing = _construct(name)
        # ⛔ THE COLLECTOR IS CLEARED BEFORE THE NAME MOVES (review P3).
        # ``seam_status`` reads these under no lock by design (a health read must
        # not block on a boot), so a reader landing between the two stores would
        # see the NEW name beside the OLD collector and publish the retired
        # backing's reservoir as the new one's FRESH measurement — the F3
        # mis-attribution, in the reset window. Clearing first makes that window
        # answer "no collector" (null/stale), which is honest.
        _collector = None
        _backing_name = name
        fresh = _backing
    _query_cache.clear()
    _retire(retired)
    _logger.info(
        "embed seam: backing resolved to %r (wait %sms, batch %s) "
        "(#14186)", name, resolve_max_wait_ms(name), resolve_max_batch())
    return fresh


def _close_replaced_write_backing(backing: EmbeddingBacking | None,
                                  collector: _Collector | None) -> None:
    """Close a replaced distinct write backing once no write chunk uses it.

    A live collector is NOT stopped here (it also serves queries), so
    ``_close_when_idle`` — which joins the collector to termination — would wait
    its full 65 s timeout and log a false overrun on an idle collector. Wait on
    the collector's own write-in-flight flag instead.
    """
    if backing is None:
        return
    if collector is None or not collector.alive():
        if _direct_writes_busy([backing]):
            threading.Thread(
                target=_close_backings_when_direct_idle, args=([backing],),
                name="embed-seam-write-retire", daemon=True).start()
            return
        with _swallow_base_exception():
            backing.close()
        return

    def _wait_then_close() -> None:
        if not collector.wait_write_idle(timeout_s=_RETIRE_JOIN_S):
            _logger.warning(
                "embed seam: closing a replaced write backing %r after %.1fs — "
                "a write chunk is still inside its backing call (#16528)",
                getattr(backing, "name", backing), _RETIRE_JOIN_S)
        _close_backings_when_direct_idle([backing])

    threading.Thread(
        target=_wait_then_close, name="embed-seam-write-retire",
        daemon=True).start()


def active_write_backing() -> EmbeddingBacking:
    """The backing the write lane uses, constructing it on first use (#16528).

    - An injected test backing is the seam's universal backing.
    - A write lever equal to the query backing reuses that instance (one
      worker/model per process, and the one-forward-pass ceiling holds).
    - ``external`` (or a different local backing) gets its own instance,
      constructed with the write-specific external env levers (which fall back
      to the query external levers per field). Changing the write lever retires
      the previous distinct write backing so a worker child is not leaked.
    """
    global _write_backing, _write_backing_name
    with _lock:
        if _injected is not None:
            return _injected
    name = resolve_write_backing()
    query_name = resolve_backing()
    if name != BACKING_EXTERNAL and name == query_name:
        retired_write = None
        collector = None
        with _lock:
            if _write_backing is not None:
                retired_write, _write_backing = _write_backing, None
                _write_backing_name = None
            collector = _collector
        _close_replaced_write_backing(retired_write, collector)
        return active_backing()
    retired_write = None
    collector = None
    with _lock:
        if _write_backing is not None and _write_backing_name == name:
            return _write_backing
        retired_write, _write_backing = _write_backing, _construct_write(name)
        _write_backing_name = name
        fresh = _write_backing
        collector = _collector
    _close_replaced_write_backing(retired_write, collector)
    return fresh


def install_backing(backing: EmbeddingBacking | None) -> None:
    """Install a backing for tests (``None`` restores the configured one).

    ⛔ Tests use this instead of env vars so they exercise the SEAM — the
    coalescer, the bound, the percentile bookkeeping — rather than re-testing
    :func:`resolve_backing`, which has its own rows.
    """
    global _injected, _collector
    retired = _Retired()
    with _lock:
        _injected = backing
        retired = _Retired(None, _collector)
        _collector = None
    _query_cache.clear()
    _retire(retired)


class _swallow_base_exception:
    """Ignore any failure raised while CLOSING a retired backing.

    Closing is best-effort by design: a worker that has already died raises
    from ``terminate``/``wait``, and a configuration change must not fail
    because the thing it is replacing is already broken.
    """

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        return exc_type is not None


def _collector_for() -> _Collector:
    """The one collector for this process (rebuilt when the backing changes).

    ⛔ No backing argument: the backing is resolved by the collector itself, per
    batch, through :func:`active_backing`. Passing one in would have been a
    parameter the body never read — and a stale one the moment the lever moves.
    """
    global _collector
    with _lock:
        if _collector is None:
            _collector = _Collector(
                lambda: active_backing(),
                write_backing_factory=lambda: active_write_backing(),
                write_stats=_write_stats,
            )
        return _collector


# ── the public entry points ──────────────────────────────────────────────────


def _query_backing_identity(backing: Any = None) -> tuple[Any, ...]:
    """Identity of the active query encoder, used as the cache's first key part.

    A change of backing, URL, model, format, pooling, or local model identity
    must MISS the cache: the vector is a pure function of the encoded text and
    that identity only, so a stale hit would serve a vector from another
    encoder. The injected-test identity includes the object id so swapping a
    test double cannot reuse a prior double's vectors.
    """
    name = resolve_backing()
    if _injected is not None:
        try:
            desc = _injected.describe()
        except Exception:
            desc = getattr(_injected, "name", type(_injected).__name__)
        return ("injected", name, type(_injected).__name__, repr(desc),
                str(id(_injected)))
    if isinstance(backing, ExternalBacking) or name == BACKING_EXTERNAL:
        url = model = fmt = pooling = ""
        if isinstance(backing, ExternalBacking):
            with contextlib.suppress(Exception):
                url = backing.url()
            with contextlib.suppress(Exception):
                model = backing._value(
                    backing._model_env, backing._fallback_model_env)
            with contextlib.suppress(Exception):
                fmt = backing._format()
            if not fmt:
                fmt = (os.environ.get(ENV_EXTERNAL_FORMAT) or "").strip()
            with contextlib.suppress(Exception):
                pooling = backing._pooling()
        if not url:
            url = (os.environ.get(ENV_EXTERNAL_URL) or "").strip()
        if not model:
            model = (os.environ.get(ENV_EXTERNAL_MODEL) or "").strip()
        if not fmt:
            fmt = (os.environ.get(ENV_EXTERNAL_FORMAT) or "").strip()
        if not pooling:
            pooling = (os.environ.get(ENV_EXTERNAL_POOLING) or "").strip()
        return (name, "external", url, model, fmt, pooling)
    if name == BACKING_WORKER:
        socket_path = ""
        if backing is not None and hasattr(backing, "describe"):
            with contextlib.suppress(Exception):
                socket_path = str(backing.describe().get("socket") or "")
        if not socket_path:
            socket_path = (os.environ.get(ENV_WORKER_SOCKET) or "").strip()
        local_identity: Any = ()
        with contextlib.suppress(Exception):
            from .embeddings import embedding_identity

            local_identity = embedding_identity()
        return (name, "worker", socket_path, repr(local_identity))
    local_identity = ()
    with contextlib.suppress(Exception):
        from .embeddings import embedding_identity

        local_identity = embedding_identity()
    return (name, "inprocess", repr(local_identity))


def _query_cache_key(text: str, backing: Any = None) -> tuple[Any, ...] | None:
    """Cache key: ``(backing identity, whitespace-normalised query)`` (#17955).

    Only whitespace is normalised (collapsed + stripped) — case is NOT folded,
    because a model's embedding of ``A`` differs from ``a``. An empty query is
    never cached.
    """
    normalized = " ".join(str(text).split())
    if not normalized:
        return None
    return (_query_backing_identity(backing), normalized)


def encode_query(text: str, *,
                 max_wait_s: float | None = None) -> list[float] | None:
    """Encode ONE query text through the seam, coalesced behind a bounded window.

    ``max_wait_s`` (#16684) caps the TOTAL wait (queue + encode). The bounded
    interactive search path passes :func:`resolve_query_embed_budget_s`; when
    it expires a :class:`QueryEmbedBudgetExceeded` is raised so the read can
    return FTS + structural results with the dense-leg decline disclosed.
    Omitting it keeps the historical unbounded valve for direct seam callers.

    This is the entry point for the *query* embed — the 2-4 s step that runs
    inside the request today. Concurrent callers are collected into a single
    encode by :class:`_Collector`, whose window is bounded from the first
    arrival (see that class and :data:`DEFAULT_MAX_WAIT_MS_FOR_BACKING`).

    Returns the vector, or ``None`` when the backing reports the encoder is
    unavailable — the same ``None`` every caller already handles. A backing
    FAILURE raises, so the caller's existing ``except Exception`` records its
    own ``encode_failed``/decline term rather than this module inventing a
    second vocabulary for the same event.

    ⛔ WHY THE COALESCER IS IN FRONT OF THE IN-PROCESS BACKING TOO. With a 0 ms
    window the in-process path adds no wait and yields whatever coalescing the
    load already provides: while the collector encodes batch N, arrivals
    accumulate and become batch N+1. That is continuous batching with no
    admission cost, and it is why the default posture does not regress the
    uncontended query.

    ⛔ WHY THE BACKING IS RESOLVED **BEFORE** THE COLLECTOR. ``_collector_for()``
    takes the process's collector, and that collector's first ``_fire`` calls
    ``_backing_factory()`` → :func:`active_backing` — whose FIRST resolution
    retires the collector it is running on. Taking the collector first therefore
    landed the first batch's ``collect_ms``/``wait_ms``/``declines`` on an object
    ``_collector`` no longer pointed at (``/health`` published
    ``submissions: 0`` immediately after a cold start had served its first
    batch), and any ticket queued in that instant was declined with "the
    collector was stopped" on a healthy process (review F3: moved, not fixed).
    Resolving first makes that retirement a no-op, because ``_fire`` then finds a
    backing that already matches the lever.
    """
    # #16154: bind only an EXISTING, currently encoding request, on this
    # submitter's thread. Unmarked callers get None and behave identically.
    try:
        timing = _current_encode_operation()
    except Exception:  # pragma: no cover — defensive instrument boundary
        timing = None
    # #16154: only an eligible hosted read carries a private final-refusal
    # signal. A refusal already published wins before any backing/prep work,
    # and is rechecked after blocking backing resolution before submission.
    signal = _current_read_signal()
    if signal is not None and signal.refused():
        _observe_timing(timing.on_submission_finished if timing else None,
                        time.monotonic())
        raise QueryOmitted()
    backing = active_backing()
    if signal is not None and signal.refused():
        _observe_timing(timing.on_submission_finished if timing else None,
                        time.monotonic())
        raise QueryOmitted()
    collector = _collector_for()
    effective_max_wait = (
        max_wait_s if max_wait_s is not None else _QUERY_ENCODE_MAX_WAIT_S.get())
    # #17955 — bounded LRU/TTL query-embed cache. Checked BEFORE the external
    # fast-decline gate so a cached vector still answers a late read with no
    # network round trip.
    cache_key = _query_cache_key(text, backing)
    if cache_key is not None:
        cached = _query_cache.get(
            cache_key, ttl_s=resolve_query_cache_ttl_s())
        if cached is not None:
            _observe_timing(timing.on_submission_finished if timing else None,
                            time.monotonic())
            return cached
    # #17955 — an external embedder measured ~139 ms p50 cannot answer inside a
    # remaining budget below its floor: decline explicitly WITHOUT opening a
    # doomed HTTP request. The cache lookup above is still attempted first.
    if (effective_max_wait is not None
            and isinstance(backing, ExternalBacking)):
        fast_decline_s = resolve_external_fast_decline_s()
        if (fast_decline_s > 0.0
                and float(effective_max_wait) < fast_decline_s):
            exc = QueryEmbedBudgetExceeded(
                f"embed seam: interactive query embed exceeded its "
                f"{float(effective_max_wait):.2f}s budget — dense leg declined "
                f"(fast-decline: below external floor {fast_decline_s:.2f}s, "
                f"no network call issued)")
            collector.note_query_budget_decline()
            _note_decline(exc)
            _observe_timing(timing.on_submission_finished if timing else None,
                            time.monotonic())
            raise exc
    rows = collector.submit(text, timeout_s=resolve_timeout_s(),
                            timing=timing, refusal=signal,
                            max_wait_s=effective_max_wait)
    if rows is None:
        return None
    vector = rows[0]
    if cache_key is not None and vector:
        _query_cache.put(
            cache_key, vector, ttl_s=resolve_query_cache_ttl_s(),
            max_entries=resolve_query_cache_max_entries(),
            max_bytes=resolve_query_cache_max_bytes())
    return vector


def _encode_texts_direct_write(
        incoming: list[str], timeout_s: float | None, *,
        max_wait_s: float | None = None,
) -> list[list[float]] | None:
    """#16528 — independent write backing served off the shared query collector.

    Covers an ``external`` write backing (HTTP, off the local ONNX queue) and an
    independent ``worker`` write backing (a separate process): neither shares
    the local query collector's forward pass, so running them there only let a
    cold boot block live queries (#16528 review P2). Still honours
    ``TORTOISE_EMBED_WRITE_CHUNK_SIZE`` (bounded sequential chunks) and records
    one decline + one chunk sample per failed chunk, the same accounting the
    collector's write lane uses (#16528 review P3).
    """
    budget = resolve_timeout_s() if timeout_s is None else timeout_s
    chunk_size = resolve_write_chunk_size()
    out: list[list[float]] = []
    # ⛔ REGISTER BEFORE RESOLVING: a concurrent lever swap or reset must see
    # this write in flight even in the window between `active_write_backing()`
    # returning the (about-to-be-retired) backing and the first `encode`, or a
    # retire could close a worker/socket out from under it (#16528 review P2).
    _begin_direct_write()
    backing = None
    bound = False
    try:
        try:
            backing = active_write_backing()
            _direct_write_resolved(backing)
            bound = True
        except BaseException as exc:
            _write_stats.note_chunk(
                size=min(chunk_size, len(incoming)), queue_ms=0.0, encode_ms=0.0)
            _write_stats.note_decline()
            _note_decline(exc)
            raise
        deadline = (
            time.monotonic() + max(0.0, float(max_wait_s))
            if max_wait_s is not None else None
        )
        for offset in range(0, len(incoming), chunk_size):
            chunk = incoming[offset:offset + chunk_size]
            started = time.perf_counter()
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    timed_out = WriteEmbedBudgetExceeded(
                        "embed seam: bounded direct write exceeded "
                        f"{float(max_wait_s):.2f}s budget")
                    _write_stats.note_chunk(
                        size=len(chunk), queue_ms=0.0, encode_ms=0.0)
                    _write_stats.note_decline()
                    _note_decline(timed_out)
                    raise timed_out
                chunk_timeout = min(budget, remaining)
            else:
                chunk_timeout = budget
            try:
                rows = backing.encode(chunk, timeout_s=chunk_timeout)
                if rows is not None and len(rows) != len(chunk):
                    raise ValueError(
                        f"backing returned {len(rows)} row(s) for "
                        f"{len(chunk)} text(s)")
            except BaseException as exc:
                _write_stats.note_chunk(
                    size=len(chunk), queue_ms=0.0,
                    encode_ms=(time.perf_counter() - started) * 1000.0)
                _write_stats.note_decline()
                if deadline is not None and isinstance(exc, TimeoutError):
                    wrapped = WriteEmbedBudgetExceeded(
                        "embed seam: bounded direct write timed out within "
                        f"{float(max_wait_s):.2f}s budget")
                    _note_decline(wrapped)
                    raise wrapped from exc
                _note_decline(exc)
                raise
            _write_stats.note_chunk(
                size=len(chunk), queue_ms=0.0,
                encode_ms=(time.perf_counter() - started) * 1000.0)
            if rows is None:
                return None
            out.extend(rows)
        return out
    finally:
        _end_direct_write(backing if bound else None)


def encode_read_texts(
        texts: Sequence[str], *,
        timeout_s: float | None = None,
        max_wait_s: float | None = None) -> list[list[float]] | None:
    """Encode a READ-lane batch through the configured QUERY backing (#17024).

    Read-side callers (kind index/classifier, embeddings batch/search, fallback
    snapshot) must follow ``resolve_backing()``, not the independent write lane
    that :func:`encode_texts` serves. Uses the active query backing directly so
    a non-inprocess backing never falls through to ``EmbeddingModel.get()``
    even when ``TORTOISE_EMBED_WRITE_BACKING=inprocess`` is set explicitly.
    """
    incoming = list(texts)
    if not incoming:
        return []
    budget = resolve_timeout_s() if timeout_s is None else timeout_s
    effective_max_wait = (
        max_wait_s if max_wait_s is not None
        else _QUERY_ENCODE_MAX_WAIT_S.get())
    if effective_max_wait is None and timeout_s is None:
        effective_max_wait = resolve_query_embed_budget_s()
    if effective_max_wait is not None:
        if effective_max_wait <= 0.0:
            exc = QueryEmbedBudgetExceeded(
                "embed seam: read batch has no remaining encode budget")
            _note_decline(exc)
            raise exc
        budget = min(budget, max(0.05, float(effective_max_wait)))
    _begin_direct_write()
    backing = None
    bound = False
    handoff = False
    try:
        try:
            backing = active_backing()
            _direct_write_resolved(backing)
            bound = True
        except BaseException as exc:
            _note_decline(exc)
            raise
        if isinstance(backing, ExternalBacking):
            # #17955 — the same external fast-decline as encode_query: do not
            # open a doomed HTTP batch when remaining budget is below the
            # calibrated external RTT floor.
            fast_decline_s = resolve_external_fast_decline_s()
            if (effective_max_wait is not None and fast_decline_s > 0.0
                    and float(effective_max_wait) < fast_decline_s):
                exc = QueryEmbedBudgetExceeded(
                    f"embed seam: read batch exceeded "
                    f"{float(effective_max_wait):.2f}s budget — fast-decline: "
                    f"below external floor {fast_decline_s:.2f}s, no network "
                    f"call issued")
                _note_decline(exc)
                raise exc
            # ExternalBacking enforces the shared deadline itself via chunked
            # socket timeouts, so it runs on the calling thread with no daemon.
            try:
                rows = backing.encode(incoming, timeout_s=budget)
            except BaseException as exc:
                if (effective_max_wait is not None
                        and isinstance(exc, TimeoutError)
                        and not isinstance(exc, QueryEmbedBudgetExceeded)):
                    wrapped = QueryEmbedBudgetExceeded(
                        f"embed seam: read batch exceeded {budget:.2f}s budget")
                    _note_decline(wrapped)
                    raise wrapped from exc
                _note_decline(exc)
                raise
        else:
            outcome: dict[str, Any] = {}
            finished = threading.Event()

            def _encode() -> None:
                try:
                    outcome["rows"] = backing.encode(incoming, timeout_s=budget)
                except BaseException as exc:  # propagated below
                    outcome["error"] = exc
                finally:
                    _end_direct_write(backing)
                    finished.set()

            # Wall-clock bound: a worker backing spends its 600 s startup wait
            # inside encode() before honoring timeout_s, so waiting on the call
            # itself would let a cold worker outlive the read budget (finding:
            # #17024 review round 3).
            thread = threading.Thread(
                target=_encode, name="embed-seam-read-batch", daemon=True)
            thread.start()
            handoff = True
            if not finished.wait(budget):
                exc = QueryEmbedBudgetExceeded(
                    f"embed seam: read batch exceeded {budget:.2f}s budget")
                _note_decline(exc)
                raise exc
            if "error" in outcome:
                exc = outcome["error"]
                if (effective_max_wait is not None
                        and isinstance(exc, TimeoutError)
                        and not isinstance(exc, QueryEmbedBudgetExceeded)):
                    wrapped = QueryEmbedBudgetExceeded(
                        f"embed seam: read batch exceeded {budget:.2f}s budget")
                    _note_decline(wrapped)
                    raise wrapped from exc
                _note_decline(exc)
                raise exc
            rows = outcome.get("rows")
        if rows is not None and len(rows) != len(incoming):
            exc = ValueError(
                f"backing {getattr(backing, 'name', '?')!r} returned "
                f"{len(rows)} row(s) for {len(incoming)} text(s)")
            _note_decline(exc)
            raise exc
        return rows
    finally:
        if bound and not handoff:
            _end_direct_write(backing)
        elif not bound:
            _end_direct_write(None)


def encode_texts(texts: Sequence[str], *,
                 timeout_s: float | None = None,
                 max_wait_s: float | None = None) -> list[list[float]] | None:
    """Encode a write batch on the LOW-PRIORITY lane (#16528).

    The entry point for work that is ALREADY batched (the store/write funnel,
    the turn window, a backfill). A local batch is split into bounded chunks
    (``TORTOISE_EMBED_WRITE_CHUNK_SIZE``, default 8, clamped ``1..max_batch``)
    and queued through :class:`_Collector`'s ``_write_queue`` so an arriving
    query is served between chunks and never waits behind a long write batch.
    An independent ``external`` write backing runs over HTTP on the caller's
    thread without queueing behind the local query ONNX pass, and an independent
    ``worker`` write backing (a separate process) also runs directly so its cold
    boot cannot block the shared collector that serves live queries.

    Returns ``None`` when the encoder is unavailable; raises on a backing
    failure, so the caller keeps its own decline bookkeeping.

    ⛔ ZERO TEXTS IS NOT A BATCH: ``[]`` answers ``[]`` WITHOUT consulting a
    backing. This is a CONTRACT statement, not a fix for a wasteful live path —
    the only in-repo caller, ``compute_embeddings``, already returns early on an
    empty fold (``tortoise/embeddings.py``) and never reaches here with ``[]``.
    It matters because ``encode_texts`` is a PUBLIC seam entry point, and
    without the guard the same empty input got a DIFFERENT answer per backing:
    ``None`` from an unloaded in-process backing, ``RuntimeError`` from an
    ``external`` one with no url, ``[]`` from a live one — three answers to a
    question with no rows in it. ``[]`` is the only one that matches
    ``len(rows) == len(texts)``, which every caller then indexes.

    ⛔ MATERIALISED ONCE, THEN TESTED. ``if not texts`` reads the TRUTHINESS of
    whatever was passed, and an array-like batch (``np.array([...])``) has no
    single truth value — it raises ``ValueError: The truth value of an array with
    more than one element is ambiguous``, where the ``list(texts)`` below accepted
    it. On a PUBLIC entry point that traded one contract hole for a smaller one,
    so the batch is materialised first and the emptiness test reads the LIST.
    """
    incoming = list(texts)
    if not incoming:
        return []
    _write_stats.note_submission()
    write_name = resolve_write_backing()
    query_name = resolve_backing()
    # Injected test backing is the seam's universal backing (see
    # active_write_backing), so only route an independent write when nothing is
    # injected. An external write (HTTP) and an independent worker write (a
    # separate process) do not share the local query collector's forward pass,
    # so they run directly instead of blocking live queries behind a boot.
    effective_max_wait = (
        max_wait_s if max_wait_s is not None else _WRITE_ENCODE_MAX_WAIT_S.get()
    )
    if _injected is None and (
            write_name == BACKING_EXTERNAL
            or (write_name == BACKING_WORKER
                and query_name != BACKING_WORKER)):
        return _encode_texts_direct_write(
            incoming, timeout_s, max_wait_s=effective_max_wait)
    # Resolve BEFORE taking the collector, mirroring encode_query's F3 ordering:
    # a first resolution deliberately retires the collector it replaced, and
    # doing that from inside the collector's own fire would stop itself.
    active_backing()
    active_write_backing()
    collector = _collector_for()
    write_lane = current_write_priority_lane()
    chunk_size = resolve_write_chunk_size()
    budget = resolve_timeout_s() if timeout_s is None else timeout_s
    deadline = (
        time.monotonic() + max(0.0, float(effective_max_wait))
        if effective_max_wait is not None else None
    )
    rows: list[list[float]] = []
    overload_eligible = (
        write_lane == PRIORITY_LANE_BACKGROUND
        and resolve_write_host_backpressure()
    )
    offset = 0
    while offset < len(incoming):
        effective_chunk = (
            1 if (overload_eligible and _write_host_overloaded()) else chunk_size
        )
        chunk = incoming[offset:offset + effective_chunk]
        offset += len(chunk)
        chunk_max_wait = (
            max(0.0, deadline - time.monotonic())
            if deadline is not None else None
        )
        chunk_rows = collector.submit_write(
            chunk, timeout_s=budget, max_wait_s=chunk_max_wait,
            lane=write_lane)
        if chunk_rows is None:
            return None
        rows.extend(chunk_rows)
    return rows

def _write_lane_status(query_backing: str) -> dict:
    """#16528 additive write-lane telemetry for ``seam_status()`` / ``/health``."""
    write_backing = resolve_write_backing()
    collector = _collector
    queued = 0
    if collector is not None:
        with collector._wakeup:
            queued = len(collector._write_queue)
        priority = collector.priority_snapshot()
    else:
        priority = _priority_snapshot_zero()
    return {
        "backing": write_backing,
        # `external` always serves writes off the shared query path, even when
        # the write lever inherits it (#16528 review P3).
        "independent": (write_backing != query_backing
                        or write_backing == BACKING_EXTERNAL),
        "chunk_size": resolve_write_chunk_size(),
        "host_backpressure": resolve_write_host_backpressure(),
        "yield_ms": resolve_write_yield_ms(),
        "queued": queued,
        "queued_by_lane": priority["queued"],
        "priority": priority,
        "async_queue": _async_queue_status(),
        **_write_stats.snapshot(),
    }


def seam_status() -> dict:
    """The seam's declared state and its per-backing distributions.

    Shape (stable — ``/health`` publishes it verbatim under ``embed_seam``)::

        {"backing": "inprocess" | "worker" | "external",
         "max_wait_ms": 0.0, "max_batch": 32, "timeout_s": 30.0,
         "last_decline": "<Type: message>" | null,
         "last_decline_age_s": 1.2 | null,
         "injected": false,
         "backing_state": {...},        # the backing's own describe()
         "latency": {"submissions":…, "batches":…, "coalesced":…,
                     "declines":…, "median_batch":…,
                     "collect_ms": {"n","window","p50","p95","max"},
                     "wait_ms": {"n","window","p50","p95","max"},
                     "encode_ms": {...}, "batch_size": {...}},
         "latency_stale": false,       # do the two blocks above describe
                                       # the CONFIGURED backing?
         "backings": {                  # EVERY backing, selected or not
             "inprocess": {"max_wait_ms": 0.0, "selected": true,
                           "latency": {...}, "latency_stale": false},
             "worker":    {"max_wait_ms": 20.0, "selected": false,
                           "latency": null, "latency_stale": false},
             "external":  {"max_wait_ms": 20.0, "selected": false,
                           "latency": null, "latency_stale": false}},
         "write_lane": {...}}   # #16528 additive write-lane telemetry

    ⛔ EVERY ``backings[*]`` ENTRY CARRIES ALL FOUR KEYS — ``max_wait_ms``,
    ``selected``, ``latency``, ``latency_stale`` — whichever backing is
    selected (review P3). ``latency`` is ``null`` until that backing has run in
    this process, and ``latency_stale`` answers "do these samples belong to a
    collector that has since been replaced" — the same question the top-level
    flag answers, per backing. A consumer reading a fixed shape must not have to
    branch on which lever is set.

    ⛔ ``backing`` IS THE CONFIGURED CHOICE — always. The state and the
    distributions are the LIVE backing's, and between a lever flip and the next
    encode those are two different backings (review F3): ``backing_state.backing``
    names the one ``backing_state``/``latency`` actually describe, and
    ``latency_stale: true`` says they are not the configured one's, so the next
    encode pays the switch (a boot, for ``worker``). Without that mark the
    pre-switch distribution was published as fresh exactly when an operator was
    reading it to verify a rollout.

    ⛔ ``backings`` lists ALL THREE whatever is selected. The issue's indicator
    is "p50/p95 exported **per backing**", and a table that only appears once you
    have already switched cannot answer "would the other one be better".
    A backing that has never run reports ``null`` percentiles, never 0. A backing
    that ran EARLIER in this process keeps its last distribution — flagged
    ``latency_stale: true``, because those observations belong to a collector that
    has since been retired, not to the one now serving (review F7).

    ⛔ TWO WAITS, and which one is the bound's proof: ``latency.collect_ms`` is
    dequeue->fire, the window-attributable wait that ``max_wait_ms`` bounds;
    ``latency.wait_ms`` is submission->fire, i.e. END-TO-END latency, which also
    includes queueing behind an in-flight encode and is therefore NOT bounded by
    the window (review F5 — on the 0 ms default a healthy process publishes
    non-zero ``wait_ms``, which is not a broken bound).

    Never raises: it is read from a health handler, and a diagnostics surface
    that can 5xx is worse than a missing key.
    """
    try:
        name = resolve_backing()
        backing = _backing
        # ⛔ WHOSE OBSERVATIONS ARE ``latency`` AND ``backing_state``?
        # (review F3 at ``76e58a21bb``.) The live collector encodes through the
        # backing that was ACTIVE when it fired, and normally that is the
        # configured one. Between a LEVER FLIP and the next encode — the
        # documented rollout path, where ``docs/infra-runbook.md`` §4.1.1e tells
        # the operator to verify with ``jq .embed_seam.backing`` — it is not: the
        # configured name has already moved while ``_backing``/``_collector``
        # still belong to the OLD backing, so its counters were published as the
        # NEW backing's, with no ``latency_stale`` mark. An operator verifying a
        # switch therefore read the pre-switch distribution as fresh, which is
        # the one reading this block exists to make impossible.
        #
        # INJECTION IS EXEMPT: an injected backing IS what the collector encodes
        # through, and its own ``describe()`` names it (``backing_state.backing``).
        live_is_configured = (
            _injected is not None or _backing_name is None
            or _backing_name == name)
        per_backing: dict[str, dict] = {}
        for candidate in BACKINGS:
            # ⛔ THE KEY SET IS THE SAME ON EVERY ENTRY (review P3).
            # `latency_stale` used to be written only on the entries that are
            # NOT the live-configured one, so the published shape depended on
            # which backing was selected: `jq .embed_seam.backings.worker`
            # answered without a `latency_stale` key under `worker`, and with one
            # under any other lever. A declared STABLE shape cannot have a key
            # that appears conditionally, so both keys are seeded here and each
            # branch only overwrites them.
            entry: dict[str, Any] = {
                "max_wait_ms": resolve_max_wait_ms(candidate),
                "selected": candidate == name,
                "latency": None,
                "latency_stale": False,
            }
            if candidate == name and _collector is not None \
                    and live_is_configured:
                # The live collector IS this backing's, and it is the configured
                # one — so its numbers are current, not stale.
                entry["latency"] = _collector.snapshot()
            else:
                # A backing that ran EARLIER in this process keeps its last
                # distribution, marked stale; one that has never run is an
                # honest "no observation", never a zero that reads as "instant".
                prior = _backing_snapshots.get(candidate)
                if candidate == _backing_name and _collector is not None:
                    # The LIVE collector belongs to the backing the lever has
                    # moved away from. Its numbers are real and current — but
                    # they are THAT backing's, so they are filed under it and
                    # marked stale, never presented as the configured one's.
                    prior = _collector.snapshot()
                entry["latency"] = prior
                entry["latency_stale"] = prior is not None
            per_backing[candidate] = entry
        view: dict[str, Any] = {
            "backing": name,
            "max_wait_ms": resolve_max_wait_ms(name),
            "max_batch": resolve_max_batch(),
            "timeout_s": resolve_timeout_s(),
            "last_decline": _last_decline,
            "last_decline_age_s": (
                None if _last_decline_at is None
                else round(time.monotonic() - _last_decline_at, 3)),
            "injected": _injected is not None,
            "backing_state": (
                _injected.describe() if _injected is not None
                else (backing.describe() if backing is not None else None)),
            "latency": (
                _collector.snapshot() if _collector is not None else {
                    "submissions": 0, "batches": 0, "coalesced": 0,
                    "declines": 0, "median_batch": None,
                    "collect_ms": _Latency().snapshot(),
                    "wait_ms": _Latency().snapshot(),
                    "encode_ms": _Latency().snapshot(),
                    "batch_size": _Latency().snapshot(),
                    "query_cache": _query_cache.snapshot(),
                    "adaptive_zero_timer_batches": 0,
                    "priority": _priority_snapshot_zero(),
                }),
            #: Do ``latency`` (and the ``backing_state`` above) describe the
            #: CONFIGURED backing? ``false`` ⇒ the lever has moved since the last
            #: encode, ``backing_state.backing`` names the one they DO describe,
            #: and the next encode pays the switch (a boot, for ``worker``).
            "latency_stale": not live_is_configured,
            "backings": per_backing,
            "write_lane": _write_lane_status(name),
        }
        return view
    except Exception as exc:
        # ⛔ ``injected`` IS NOT ``None`` HERE (review P3, cycle 8). It is a
        # question about MODULE STATE, not about the read that failed, and the
        # runbook tells an operator to read ``injected: true`` as "a test installed
        # a backing, nothing above can be trusted" — so a hardcoded ``False``
        # answered "no test hatch" on the one read that cannot know otherwise, and
        # disagreed with :func:`tortoise.hosted_api._embed_seam_health`'s own
        # degraded arm, which publishes every value as ``None``. The read is a
        # total attribute access on a module global, so the never-raise contract
        # holds.
        return {
            "backing": None, "max_wait_ms": None, "max_batch": None,
            "timeout_s": None, "last_decline": None, "last_decline_age_s": None,
            "injected": _injected is not None, "backing_state": None,
            "latency": None, "latency_stale": None, "backings": None,
            "write_lane": None,
            "error": f"{type(exc).__name__}: {exc}"[:200],
        }


def reset_seam() -> None:
    """Tear down everything this module holds — the ONE test/reset hook.

    Stops the collector, closes the configured backing (a worker process is
    terminated, not orphaned), clears the injected one and the decline latch.
    Called from ``conftest`` where it matters and by the seam's own rows.
    """
    global _backing, _backing_name, _collector, _injected
    global _write_backing, _write_backing_name, _write_stats
    global _last_decline, _last_decline_at, _write_boot_kick_running
    _REFUSAL_WARNED.clear()
    _query_cache.clear()
    with _write_boot_kick_lock:
        _write_boot_kick_running = False
    # #16529: drain/stop the async write queue BEFORE tearing the backings down,
    # so queued items still have a live backing and cannot re-resolve one after
    # reset has cleared the seam.
    shutdown_write_async(drain=True)
    with _lock:
        collector, _collector = _collector, None
        backing, _backing = _backing, None
        _backing_name = None
        write_backing, _write_backing = _write_backing, None
        _write_backing_name = None
        _injected = None
        _last_decline = None
        _last_decline_at = None
        _backing_snapshots.clear()
        _write_stats = _WriteStats()
    # ⛔ ONE teardown path, shared with a backing change: stop before close, and
    # defer the close while an encode is still running on this backing
    # (:func:`_retire`). Two hand-rolled copies is how the reset grew a close
    # that could land under an in-flight forward pass while the swap path did not
    # (review F5).
    _retire(_Retired(backing, collector, write_backing))


# ── zero-timer async coalescing for retain/ingest fan-out (#14186) ───────────


def coalescing_write_embedder(*, max_batch_size: int | None = None,
                              max_concurrent_requests: int | None = None):
    """Build a zero-timer async coalescer over this seam's write lane.

    Concurrent async callers share one pending queue and each backend request
    carries up to ``max_batch_size`` texts (default 64); a lone caller is
    dispatched on the next event-loop tick with no batch timer. Each request
    runs :func:`encode_texts` on a worker thread, so the write-lane chunking,
    query priority and #5004/#5275 contracts are unchanged.
    """
    from .embedding_coalescer import (
        MAX_CONCURRENT_REQUESTS,
        CoalescingEmbedder,
        SeamTextsBackend,
    )
    return CoalescingEmbedder(
        SeamTextsBackend(),
        max_batch_size=max_batch_size,
        max_concurrent_requests=(
            MAX_CONCURRENT_REQUESTS if max_concurrent_requests is None
            else max_concurrent_requests),
    )
