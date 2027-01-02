"""Durable per-tenant event store — `:GraphEvent` nodes in the org's graph.

#432 (subscriptions + claim lifecycle): the SDK emit hook writes graph-change
events here. The graph namespace IS the org partition — there is NO `org_id`
property (plan-review P2): the SDK writes into its own graph, and REST/MCP
isolation comes from the namespace (server-derived, never client-supplied).

Schema (idempotent; mirror sdk.py `_ensure_registry_indexes` pattern):
- exact-match index on `event_id` FIRST, then a unique constraint
  (FalkorDB requires the index before the constraint)
- plain index on `seq` (per-graph = per-org cursor reads)

Delivery: at-least-once. `append_event` catches a unique-constraint violation
on `event_id` (duplicate append) → logs and skips (never crashes the
mutation) — `event_id` is a server-side ULID, so a collision is a retry
artifact, never legitimate data. `read_after` additionally dedups (defense in
depth).

⛔ EVERY OTHER LOSS IS NAMED (#9208). A store write that is REFUSED (e.g.
§17.1's third door refusing an undeclared write) or that fails for any other
reason must never be swallowed into the same no-op as a duplicate: the feed
would simply stop while `poll_events` kept answering `[]`, making "quiet" and
"dead" the same reply. Such a failure is recorded here as a NAMED degraded
state (`record_degraded`/`degraded`), and `poll_events` REFUSES to answer while
it is set. The state is deliberately NOT cleared by a later successful write:
the events in the gap never reached the store, so a subscriber parked below
them would silently under-read forever. Acknowledging it is explicit
(`clear_degraded`).

⚠️ TWO SCOPES, STATED so neither is over-read. It is keyed by STORE + GRAPH
(the `:GraphEvent` namespace IS the org partition, so one tenant's dead feed
must not refuse another tenant's poll, and two databases are two stores even
under one name), and it lives in PROCESS MEMORY — a peer process cannot see it,
and a peer process cannot ACKNOWLEDGE it either (the acknowledgement is a Python
call in the process that observed the loss; from outside, the only exit is a
restart of that worker). What it does guarantee is the property the issue
targets — **a `poll_events` caller in a process that emitted for a graph cannot
be told "nothing happened" over lost events.**

⚠️ AND ONE CONSUMER IS NOT COVERED, named rather than implied: the webhook
delivery sweep (`webhook_delivery.dispatch_pending`) reads `read_after`
directly, so its `if not events: continue` still treats an empty page as
"caught up". Wiring
the degraded state into the delivery/retry state machine changes a
delivery-loss decision that `#8098` deliberately keeps in the dispatch state
machine, so it is a follow-up, not a silent part of this fix.

§17.1 — THIS MODULE DECLARES ITS OWN LANE (#9124 part 1). Every mutating
statement here goes through the projection's write handle (`proj.g`), which since
#9124 DETECTS a write that arrives with no declared lane. The store is a SECOND
durable store rather than a projection of the JSONL journal, so it belongs to
neither the live nor the replay lane:

* `_graph_metadata_write_scope` for the store's own bookkeeping — the schema DDL
  (`ensure_event_schema`), the `:GraphEventMeta` allocator (`next_seq`), the
  append (`append_event`) and the retention purges. That lane states two
  obligations and both hold, spelled out at `next_seq`/`append_event`: no journal
  record describes a `:GraphEvent` row (a payload-only emit writes one with no
  JSONL record at all — see `capture_watermark`), and a rebuild does not replay
  the rows (#4664): it CARRIES the counter (`capture_watermark` →
  `reestablish_watermark`) and raises `first_seq`, so a parked subscriber gets
  the truthful 410 instead of `[]` forever. A declared truncation with a cursor
  contract, not corruption.
* the watermark in `reestablish_watermark`, whose lane is stated by its CALLER
  and opened HERE, at the handle: `rebuild_all` puts back the value it CAPTURED
  before the wipe and names that leg (`pre-wipe-restore: …`, `#9210`), while
  the journal engine `rebuild()` — which ALSO puts back a captured value, taken
  by `capture_watermark` before its own wipe — keeps the engine's method-wide
  `"replay"` and is a DEFERRED instance of the same defect, left to `#9213`
  rather than claimed truthful (it was claimed to "re-derive" the value from
  the journal, which the code refutes; see the helper's docstring). The
  declaration has to live at the write because an inner scope SHADOWS an outer
  one (`_cache_write_authorized` is a `ContextVar`), so a `with` at the call
  site could not state the lane at all.

⚠️ The declarations are NOT a licence for the swallow: `append_event` and
`_refresh_first_seq` still catch bare `Exception` (a store failure must never
crash the mutation), so an UNDECLARED write here would degrade with only a
WARNING as its trace. #9208 landed the NAMED degraded mode above; what is still
missing is the DOOR that sets it when a write is REFUSED — that is arming the
guarded handle (#9124 part 2), not a declaration.
"""
from __future__ import annotations

import contextlib
import functools
import json
import logging
import math
import os
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)


class SupportParentChanged(RuntimeError):
    """The support head, comparison or EP epoch changed before publication."""


class ChangeFeedDegraded(RuntimeError):
    """The `:GraphEvent` change feed is KNOWN-INCOMPLETE in this process.

    A NAMED degraded mode (#9208), the shape `#8577`'s capture drain uses,
    rather than a silent no-op. Raised by `poll_events` when a change-feed
    write has been refused or lost: a short page is then indistinguishable from
    a quiet stream, so answering at all would report success over lost events.

    The alternative the issue also allowed — letting the refusal propagate out
    of the emitting door — was rejected because `_emit_event` is best-effort BY
    CONTRACT and many doors emit AFTER their cache write (`delete_point`,
    `promote_point`, the dedupe folds), so a raise there would report a failed
    mutation that actually landed. The FEED's consumer is the party that can
    act on a dead feed, so the signal belongs there.
    """


class RecordCoverageRefused(ChangeFeedDegraded):
    """The RECORD does not provably cover the graph, so no row may be served.

    `#15857` (`#13094` PR 2). A subclass of :class:`ChangeFeedDegraded` on purpose,
    and NOT a second exception type beside it:

    * the two states need the SAME transport answer — ``GET /v1/events`` maps
      ``ChangeFeedDegraded`` to **503** ("the feed's store is broken, not your
      request"), and an uncovered record is exactly that, one diagnosis over;
    * they must stay DISTINGUISHABLE in the message, and the subclass carries its
      own (which population, how many rows short, what to run).

    ⛔ WHAT IT IS NOT: the ``#9208`` ``_DEGRADED`` latch. That latch is permanent
    for the process and is cleared only by an operator call, which is correct for
    an event that is LOST (it can never be recovered by a later write) and WRONG
    here: an uncovered record is repaired by a BACKFILL, and a latch would keep
    503ing every poll on the box until a restart even after the record caught up.
    So this refusal is raised from a re-measurable verdict (:func:`event_record.
    verify_record_coverage`, cached for :data:`event_record.COVERAGE_TTL_SECONDS`)
    and it latches nothing: at most 30 s after the backfill, the gate passes on
    its own evidence.

    ⛔ And it is NEVER raised on the ``graph`` or ``mirror`` rungs. Those read the
    graph, whose population IS the authority, so a record-side shortfall is not a
    reason to refuse a poll — latching on `mirrors_to_record()` was the rejected
    `#9208` proposal this class deliberately does not resurrect.
    """


#: The named degraded state of a GRAPH's change feed (#9208), keyed by
#: ``(store identity, graph name)``. Empty = no change-feed write has been
#: refused/lost in this process. A dict per store+graph, not a bool, so the
#: refusal can NAME the diagnosis instead of only the symptom.
#:
#: KEYED BY STORE + GRAPH, not process-global. The `:GraphEvent` store is
#: per-graph (the namespace IS the org partition), so a dead feed on one tenant
#: must not refuse another tenant's poll; and the identity half is needed because
#: the graph name alone does not name a STORE — two embedded databases both called
#: `tortoise` are different stores. A process-global flag also latched a whole
#: session on any deliberate, expected refusal (a suite driving the #5379
#: allocator ceiling on purpose), which is the same over-read in the other
#: direction.
_DEGRADED: dict[tuple[str, str], dict[str, Any]] = {}
# Retain ordinary losses independently so scoped errors never describe passive rows.
_SCOPED_DEGRADED: dict[tuple[str, str], dict[str, Any]] = {}

#: Guards `_DEGRADED`, because it is touched from BOTH thread populations.
#:
#: `record_degraded` runs off the event loop on the hosted path — the write is
#: offloaded through `hosted_api._graph_offload` (→ `_cp_offload` →
#: `monitoring.run_control_plane_call`) onto the dedicated #3498 `graph` pool,
#: NOT `asyncio.to_thread`, whose shared default executor is the #3060
#: starvation path the repo avoids — so the `:GraphEvent` emit leg executes on a
#: graph-pool worker, while `degraded_graphs()` is called from the `async def`
#: health route ON the loop (`hosted_api.health()` → `_change_feed_health`). `sorted(_DEGRADED.items())` materialises a list
#: while a peer thread may insert, which raises ``RuntimeError: dictionary
#: changed size during iteration`` — and `/health` swallows that, so it would
#: answer ``change_feed.degraded: false`` at the exact moment a second feed went
#: degraded, on the only out-of-process view of the state. The same lock makes
#: `lost` an atomic read-modify-write; the count is QUOTED TO THE CONSUMER
#: ("N event(s) are unaccounted for"), so an undercount is a false number about
#: data loss rather than a cosmetic one.
_DEGRADED_LOCK = threading.Lock()


@functools.cache
def _canonical_path(path: str) -> str:
    """ONE store, ONE key — however its path is spelled.

    Keying on the raw string splits the state for a single database reached
    through a symlinked deployment directory, a `~`-spelled home, or a relative
    path: a refused write recorded under one spelling would leave a poll
    through the other answering `[]` over the lost event — the exact silence
    this module exists to break. So the path half uses the repo's canonical
    identity, the same normalisation `projection._prewipe_db_path_identity` and
    `fallback_snapshot.snapshot_key` apply (`realpath(abspath(expanduser()))`,
    which is what makes macOS's `/tmp` -> `/private/tmp` compare EQUAL).

    ⛔ MEMOISED per raw spelling, and the memo is part of the fix, not an
    optimisation. The normalisation reads MUTABLE ambient state — the process
    cwd (`abspath`) and the symlinks along the path (`realpath`) — while both
    the WRITER (`record_degraded` -> `_graph_key`) and the READER
    (`degraded()` -> `_graph_key`) re-derive the key on every call. Re-deriving
    would let a recorded loss become un-findable by the very poll it must
    refuse: `chdir` after a relative `_path` was recorded, or a repointed
    symlinked parent, moves the key out from under the state, `degraded()`
    answers `None`, and `poll_events` returns `[]` over the lost event — the
    silence this module exists to break, reintroduced by the fix for a
    different one. Pinning the resolution for the process lifetime makes a
    projection's identity stable, which is what the raw-string key was, and
    takes the per-poll `realpath` syscalls off the `poll_events` path.

    `:memory:` is left ALONE deliberately: it names no file, `abspath` would
    fold the caller's cwd into the key, and two cwds would then be two keys for
    the one embedded daemon — an arbitrary identity is worse than a shared one.
    """
    if path == ":memory:":
        return path
    try:
        return os.path.realpath(os.path.abspath(os.path.expanduser(path)))
    except (OSError, ValueError):  # pragma: no cover — defensive
        return str(path)


def _store_identity(proj) -> str:
    """Which STORE this projection talks to — its file, or its HOST:PORT.

    The PORT is part of the identity, not decoration. One host can carry several
    FalkorDB servers, and this repo's own environment runs two on loopback —
    `localhost:6379` (the test matrix) and `localhost:16379` (canonical/dev) —
    both with the default graph name `tortoise`. Keyed on the host alone, a
    refused write on one would permanently refuse `poll_events` on the other.

    The port is read from the connection pool, the same seam
    `tests/_embedded._projection_host` uses: `FalkorProjection` records `_host`
    but not `_port`, and the client keeps it in
    `connection.connection_pool.connection_kwargs`. Every step is `getattr`-guarded
    because callers reach here with lightweight projection stubs, and `None`
    simply degrades to the host-only key rather than raising from an error path.
    """
    path = getattr(proj, "_path", None)
    if path:
        return f"file:{_canonical_path(str(path))}"
    host = getattr(proj, "_host", None)
    if not host:
        return ""
    port = getattr(proj, "_port", None)
    if port is None:
        pool = getattr(getattr(getattr(proj, "db", None), "connection", None),
                       "connection_pool", None)
        kwargs = getattr(pool, "connection_kwargs", None)
        port = kwargs.get("port") if isinstance(kwargs, dict) else None
    return f"host:{host}:{port}" if port is not None else f"host:{host}"


def _graph_key(proj) -> tuple[str, str]:
    """The store partition key: (store identity, graph name)."""
    return (_store_identity(proj), str(getattr(proj, "graph_name", None) or ""))


def coverage_store_key(proj=None, *, graph=None,
                       graph_name: str | None = None) -> tuple[str, str] | None:
    """The SAME ``(store identity, graph name)`` key, from a proj OR a raw handle.

    `#15857`: the coverage verdict's cache key includes the store+graph pair, and
    two of the doors that consult it hold a RAW graph handle rather than a
    projection (`webhook_delivery.event_head_seq` is handed ``proj.g`` or
    ``db.select_graph(name)`` on purpose — the sweep must not open an SDK to ask).

    ⛔ THE RAW ARM MUST NOT GUESS, AND IT MUST NOT SILENTLY MISS EITHER (review
    finding 2). Keying it on the graph NAME alone would let two stores that both
    hold a graph called ``tortoise`` share one verdict — the exact cross-store
    conflation :func:`_store_identity` refuses for a projection (this repo's own
    environment runs two servers on loopback, both with that default name). So the
    identity comes from ``graph.client`` through `cypher_guard._client_store_key`,
    the repo's ONE raw-handle derivation: it already handles BOTH shapes (a vendor
    client keeps its pool under ``.connection``, a raw redis-like client keeps it
    directly) and carries the Redis DB index.

    ⛔ THE EARLIER CUT READ ``graph.connection``, WHICH NO HANDLE HAS — measured on
    the pinned client: ``falkordb.Graph.__init__`` sets ``_name``, ``client``,
    ``schema`` and ``execute_command``, and nothing else, so that arm returned
    ``None`` on EVERY production handle and the key degenerated to the ``id()``
    fallback. Since `hosted_api` and the webhook dispatch build a FRESH
    ``select_graph(...)`` handle per call, the id differed every time and the
    verdict never hit the cache: the webhook sweep paid a full two-store census per
    graph per pass, which is exactly the cost R5 exists to remove.

    So: ``None`` when the handle cannot name its store — which the CALLER must read
    as "do not cache" (a key it cannot trust is not a key). An uncacheable handle
    costs a measurement per call and can never falsely share one.
    """
    if proj is not None:
        return _graph_key(proj)
    from .cypher_guard import _client_store_key

    name = graph_name if graph_name is not None else getattr(graph, "name", None)
    ident = _client_store_key(getattr(graph, "client", None))
    if ident is None:
        return None
    return ident, str(name or "")


def record_degraded(proj, stage: str, event_type: str, event_id: str | None,
                    exc: BaseException) -> dict[str, Any]:
    """Record that a `:GraphEvent` write was refused or lost (#9208).

    `stage` names the statement that failed, because the defects share a symptom
    but not a diagnosis — and a reader must be told WHICH one it is, not only
    that something went wrong:

    * ``"emit"`` — the hook's own leg (the `seq` allocator, the schema DDL);
    * ``"append"`` — the row write, and the store PROVABLY does not hold it
      (the post-failure re-read found nothing), so the event is LOST;
    * ``"append-unverified"`` — the row write failed AND the store could not be
      read back, so the row may or may not have landed. Reported as a guess
      about nothing would be the same collapse this function exists to undo.

    ``lost`` counts the events this graph has lost in this process; it only ever
    grows, matching the fact that those rows can never be delivered.

    ``stage``/``event_type``/``error`` describe the MOST RECENT failure, and the
    FIRST one is kept beside them as ``first_stage``/``first_error``: a graph can
    fail twice for different reasons (`append` then `append-unverified`), and the
    first is often the only provable one — the order matters, because
    ``append-unverified`` is by definition the stage that could NOT be proven —
    so overwriting it would discard the diagnosis a reader needs. Both are
    recorded rather than one being chosen.

    Called from BOTH swallows (`TortoiseSDK._emit_event` and `append_event`) so
    the two cannot record different diagnoses for the same failure, and so a
    reader has one place to look.
    """
    from .shared_state.events import POLL_ONLY_EVENT_TYPES

    key = _graph_key(proj)
    error = f"{type(exc).__name__}: {exc}"[:400]
    with _DEGRADED_LOCK:
        states = (_DEGRADED,) if event_type in POLL_ONLY_EVENT_TYPES else (_SCOPED_DEGRADED, _DEGRADED)
        for feed in states:
            previous = feed.get(key)
            state = {
                "graph": key[1],
                "stage": stage,
                "event_type": event_type,
                "event_id": event_id,
                "error": error,
                "first_stage": stage if previous is None else previous["first_stage"],
                "first_error": error if previous is None else previous["first_error"],
                "lost": 1 if previous is None else int(previous["lost"]) + 1,
            }
            feed[key] = state
        return state


def degraded(proj, *, scoped: bool = False) -> dict[str, Any] | None:
    """This graph's named degraded state, or ``None`` when its feed is healthy.

    Deliberately LOCK-FREE, unlike the three writers under `_DEGRADED_LOCK`: a
    single `dict.get` is atomic under the GIL and under free-threaded CPython's
    per-object dict locks, and `record_degraded` PUBLISHES a freshly built dict
    (never mutates one in place), so a reader here always sees a whole state.
    Taking the lock would also serialise every `poll_events` call against an
    emitting thread's error path for no gain. Keep it that way: this is a single
    lookup, NOT a read-modify-write (the writers are the read-modify-writes).
    """
    return (_SCOPED_DEGRADED if scoped else _DEGRADED).get(_graph_key(proj))


def degraded_graphs() -> list[dict[str, Any]]:
    """EVERY degraded feed in this process — the read side for surface reports.

    `degraded(proj)` needs a projection, which a reporting surface (``/health``)
    does not have; the key is `(store, graph)` and only a projection can compute
    it, so the listing carries `store` alongside the state. Copies, never the
    live dicts, so a reporter cannot mutate the state by holding one.

    Sorted by `(store, graph)` so a report is stable across calls (a dict order
    would make an operator diff meaningless).
    """
    # The SNAPSHOT is taken under the lock and the list is built outside it:
    # sorting/building under the lock would hold an emitting thread's error path
    # behind a health reporter. `sorted` on a private list cannot resize under us.
    with _DEGRADED_LOCK:
        snapshot = list(_DEGRADED.items())
    return [
        {
            "store": store,
            "graph": state["graph"],
            "stage": state["stage"],
            "event_type": state["event_type"],
            "first_stage": state["first_stage"],
            "lost": state["lost"],
            "error": state["error"],
            # Both diagnoses, for the same reason `degraded()` carries both: a
            # reporter that forwarded only the CURRENT stage would still hide
            # the first, often only provable, one (#9208 review).
            "first_error": state["first_error"],
        }
        for (store, _graph), state in sorted(snapshot)
    ]


def clear_degraded(graph_name: str | None = None) -> None:
    """Acknowledge the loss and re-enable polling (#9208).

    Explicit on purpose: the events in the gap were never written, so a
    successful write afterwards does not repair them — clearing on success
    would restore the silence the state exists to break. An operator (or a
    replay from the tail) is the acknowledgement.

    ``graph_name=None`` clears EVERY store+graph in this process (the operator's
    "I have dealt with this", and the test suite's isolation); naming one graph
    clears that graph in every store.

    ⚠️ THIS IS A PYTHON CALL IN THE PROCESS THAT HOLDS THE STATE, and there is
    no REST/MCP/CLI surface for it yet (#9208's recorded residual): the state is
    process memory, so a peer process — including an operator's shell on the same
    host — cannot clear it, and neither can the HTTP client that receives the
    503. The exits are (a) this call inside that process, or (b) restarting that
    worker. `degraded_graphs()` is what makes the state visible from outside
    (``GET /health`` → ``change_feed``), so an operator can at least SEE which
    worker needs it.
    """
    with _DEGRADED_LOCK:
        for feed in (_DEGRADED, _SCOPED_DEGRADED):
            if graph_name is None:
                feed.clear()
            else:
                for key in list(feed):
                    if key[1] == str(graph_name):
                        feed.pop(key, None)


_SCHEMA_ATTR = "_tortoise_event_schema"

# The largest ``last_seq`` the store will carry. Two hard ceilings apply, and
# the lower one wins:
#
# * DOUBLE PRECISION (the binding one). `ensure_event_schema` puts a RANGE
#   index on `:GraphEvent.seq`, and FalkorDB compares numeric ranges in double
#   precision, where integers above 2**53 are no longer all representable — so
#   `read_after`'s `WHERE e.seq > $after` SILENTLY DROPS rows in that range.
#   Verified on FalkorDB 4.20.4: with the index, `e.seq > 9007199254740992`
#   returns the row at 2**53+2 but NOT the one at 2**53+1 (2**53+1 rounds to
#   2**53 in a double, so it fails `> 2**53`); without the index both are
#   returned. A counter in that range therefore re-creates the exact #4653 harm
#   this guard exists to prevent — events that exist and are never delivered —
#   with no 410 to tell the subscriber. `MAX_SEQ` is the last counter value for
#   which the immediately following `seq` is still compared exactly.
# * INT64 (the wrap ceiling). The bump is `m.last_seq + 1` in 64-bit
#   arithmetic, so a counter at INT64_MAX would WRAP to INT64_MIN — there is no
#   saturating step in the engine (reproduced on FalkorDB 4.20.4).
#
# Both ceilings are enforced ON THE ALLOCATOR by ``next_seq`` (#5379): a bump
# that would leave the domain is REFUSED (``ValueError``) rather than written,
# so no undeliverable ``seq`` can be minted at all, and the counter is left
# where it is for the repair path to fix. Enforcing it at the reference point is
# what makes the domain an invariant of the STORE rather than of the two rebuild
# boundaries above — they can only bound what a wipe CARRY, never what a live
# emitter is handed.
#
# ``first_seq`` is NOT bumped and is compared app-side in `poll_events` (never
# through the index), so it may legitimately sit ABOVE ``MAX_SEQ`` — e.g.
# ``MAX_SEQ + 1``, the floor of a log whose last write was ``MAX_SEQ`` — and is
# bounded only by ``MAX_INT64``.
MAX_INT64 = 2 ** 63 - 1
MAX_SEQ = 2 ** 53 - 1


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _record_span_for_proj(proj) -> dict | None:
    """`event_record.record_span` for this projection's tenant, or ``None``.

    ``None`` means "no usable tenant, or no record DSN" — the two conditions the
    caller must handle differently from an EMPTY span (which is a real answer:
    this tenant holds no record rows). Kept here rather than in `event_record`
    because the projection→tenant resolution is this module's caller contract.
    """
    from . import event_record

    tenant = event_record.resolve_tenant_for_proj(proj)
    if tenant is None:
        return None
    org_id, graph_id = tenant
    # ⛔ `open_record_for_read()` RAISES for "no DSN" (a `RecordServeError`) and
    # for an unreachable record (a `RecordUnavailable`) — it never returns None,
    # so without this guard the documented ``None`` arm was DEAD and the
    # exception escaped BEFORE `reestablish_watermark`'s monotone
    # `:GraphEventMeta` write, leaving a rebuild without its watermark (the state
    # that lets `next_seq` re-issue used seqs) and aborting the purge floor.
    # A span nobody could read is "no answer", never a zero.
    try:
        conn = event_record.open_record_for_read()
    except Exception as exc:  # noqa: BLE001, RUF100 - absence is not a zero
        logger.warning(
            "event_store: the change feed's record could not be opened for a "
            "span read (%s: %s) — treating the record span as unavailable "
            "(#13094)", type(exc).__name__, exc)
        return None
    try:
        return event_record.record_span(conn, org_id=org_id, graph_id=graph_id)
    except Exception as exc:  # noqa: BLE001, RUF100 - same rule as the open
        logger.warning(
            "event_store: the change feed's record span read failed (%s: %s) — "
            "treating it as unavailable (#13094)", type(exc).__name__, exc)
        return None
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def ensure_event_schema(proj) -> None:
    """Create index + unique constraint for :GraphEvent (idempotent, non-fatal).

    Runs once per projection (cached on the projection object). Constraint
    creation is wrapped — FalkorDB #664 crash reports on string-property
    unique constraints; the defensive try/except + verification pattern keeps
    schema creation non-fatal.

    ⛔ NO DDL IN ``record_only`` (#13094 PR 1). On that rung the graph holds ZERO
    ``:GraphEvent`` nodes and is not the write home at all, so issuing three
    ``CREATE INDEX``/``GRAPH.CONSTRAINT`` statements would be paying the graph
    for a label the cutover has already retired — and, on a post-strip graph, a
    reader must not mint the store's schema for a shape the product no longer
    writes. The cache flag is NOT set on that path, so a later rollback to a
    graph-writing rung still creates the schema on its first append.
    """
    from . import event_record

    if getattr(proj, _SCHEMA_ATTR, False):
        return
    if not event_record.writes_to_graph():
        return
    # Lazy import: `tortoise.projection` imports THIS module lazily for the same
    # reason (see its `capture_watermark` call sites), so neither direction can
    # form an import cycle.
    from .projection import _graph_metadata_write_scope
    g = proj.g
    # §17.1 (#9124): DDL IS GRAPH METADATA — no journal record describes an
    # index and a rebuild recreates it, so the schema sweep declares the
    # graph-metadata lane instead of arriving at the write handle undeclared.
    # Same reasoning as `FalkorProjection._ensure_indexes`.
    with _graph_metadata_write_scope("event-store-schema"):
        try:
            # Exact-match index first — the constraint requires it (Pattern Research).
            g.query("CREATE INDEX FOR (n:GraphEvent) ON (n.event_id)")
        except Exception:  # noqa: BLE001, RUF100
            logger.debug("event_store: event_id index may already exist")
        try:
            g.query(
                "GRAPH.CONSTRAINT CREATE tortoise_ge_uid UNIQUE NODE GraphEvent "
                "PROPERTIES 1 event_id"
            )
        except Exception:  # noqa: BLE001, RUF100
            logger.debug("event_store: unique constraint may already exist")
        try:
            g.query("CREATE INDEX FOR (n:GraphEvent) ON (n.seq)")
        except Exception:  # noqa: BLE001, RUF100
            logger.debug("event_store: seq index may already exist")
    setattr(proj, _SCHEMA_ATTR, True)


def next_seq(proj) -> int:
    """Return the next monotonic per-graph event seq (atomic in-graph counter).

    One `:GraphEventMeta` node per graph holds last_seq; MERGE ON CREATE/MATCH
    bumps it in a single GRAPH.QUERY. (Atomicity against the deployed FalkorDB
    version is tracked in the plan Open Items; the concurrency test pins it.)

    #5379 — the bump REFUSES (``ValueError``) rather than writing a ``last_seq``
    outside the store's integer domain ``0 .. MAX_SEQ``. Without this the
    allocator had no ceiling, and BOTH ways out of the domain are undeliverable
    through `read_after`'s `seq > cursor` — the #4653 harm (an event that exists
    and is never delivered, with no 410 to tell the subscriber):

    * Above ``MAX_SEQ`` the `seq` range index compares in double precision, so
      the seq is silently skipped by a cursor that landed just below it (§
      ``MAX_SEQ``).
    * At INT64_MAX the bump WRAPS NEGATIVE, and a negative seq can never satisfy
      `seq > cursor` for any cursor the cursor codec accepts
      (`_decode_cursor` rejects negatives).

    Refusing on the ALLOCATOR — not capping the stored value — is the point: a
    capped-but-returned seq would hand the emitter a seq the store ALREADY
    issued, which is the #4653 collision (two events, one ordering key), and a
    `CASE` that saturates `last_seq` would keep the counter permanently at the
    top so every later emit reused it.

    A counter ALREADY outside the domain — negative (e.g. after a bump the
    pre-#5379 code wrapped), or above ``MAX_SEQ`` (a hand-written or restored
    one) — is refused too, and left UNCHANGED rather than bumped or repaired:
    a refusal must not move the allocator, and re-seeding it here could
    re-issue the seq of an existing `:GraphEvent` (``reestablish_watermark``
    owns repair). A property of another type is refused, never coerced:
    `'5' + 1` cannot be compared, so reporting a seq the node does not hold
    would be a false success (the same refusal `reestablish_watermark` makes).

    The refusal cannot race a concurrent emitter because the bump and the grant
    decision are ONE query. The `granted` marker is computed from the counter's
    PRE-increment value (`prev`, bound before the `SET`), which is the only way
    to tell "this call handed out ``MAX_SEQ``" from "the counter was already at
    ``MAX_SEQ`` and nothing moved" — both leave `last_seq` at ``MAX_SEQ``
    afterwards. Concurrent emitters therefore split the remaining domain
    exactly: each granted bump moves the counter, so the last legal seq is
    handed out once (the live counter test pins it).
    """
    # §17.1 (#9124): the ALLOCATOR is graph metadata. Nothing happened to the
    # corpus that a replay could re-apply — the counter is an ordering BOUND,
    # carried across a rebuild by `capture_watermark`/`reestablish_watermark`
    # rather than recomputed — so this declares the graph-metadata lane, the same
    # declaration `_advance_ep_version` makes for `:EpMeta` (#9123).
    from .projection import _graph_metadata_write_scope
    with _graph_metadata_write_scope("event-store-seq"):
        rows = proj.g.query(
            # `ON CREATE SET m.last_seq = 0` seeds the PRE-increment value, so the
            # one CASE below grants `1` to a fresh graph exactly as the pre-#5379
            # `ON CREATE SET m.last_seq = 1` did; the node is never observable at 0
            # (the seed and the SET are one query, and the counter is only ever
            # visible through this call's RETURN, which sees the post-SET value).
            #
            # `prev >= 0 AND prev < $max` — never `$max > prev`. FalkorDB 4.20.x
            # compares an int64 property holding the wrapped `-9223372036854775807`
            # region (and a parameter as extreme as INT64_MAX) as NEITHER `<` nor
            # `>=` against a positive constant, so the reversed form would read a
            # negative counter as "below the cap" and grant it. The form below is
            # verified correct for every int64 region a counter can hold (#5379).
            "MERGE (m:GraphEventMeta) "
            "ON CREATE SET m.last_seq = 0, m.first_seq = 1 "
            "WITH m, m.last_seq AS prev "
            "SET m.last_seq = CASE WHEN prev >= 0 AND prev < $max "
            "THEN prev + 1 ELSE prev END "
            "RETURN m.last_seq, prev >= 0 AND prev < $max AS granted",
            params={"max": MAX_SEQ},
        ).result_set
    seq, granted = rows[0] if rows else (None, None)
    # `bool` is excluded for the same reason `_validate_event_meta_entry`
    # excludes it: it is an int subclass, and a boolean counter is a corrupt
    # property, not a position.
    if isinstance(seq, bool) or not isinstance(seq, (int, float)):
        raise ValueError(
            f"the :GraphEventMeta.last_seq is {seq!r} ({type(seq).__name__}), "
            f"not a number — the allocator cannot be bumped and must be "
            f"repaired before use (#3902's `_restore_event_meta` fallback owns "
            f"the legacy shape)")
    if granted is not True:
        raise ValueError(
            f"the event-store seq allocator is exhausted: "
            f":GraphEventMeta.last_seq is {int(seq)} and an allocation needs "
            f"0 <= last_seq < {MAX_SEQ}; the next seq it would hand out is "
            f"undeliverable — above {MAX_SEQ} the `seq` range index no longer "
            f"compares exactly (double precision), and a negative counter can "
            f"never satisfy `seq > cursor`. Refusing to mint it (#5379): the "
            f"counter must be repaired BY HAND before emitting — this allocator "
            f"only ever raises `last_seq`, and `reestablish_watermark` REFUSES "
            f"an out-of-domain counter instead of lowering it, so neither can "
            f"repair this state")
    return int(seq)


def capture_watermark(proj) -> dict | None:
    """Read the per-graph ``:GraphEventMeta`` HIGH-WATER MARK, or ``None``.

    #4653: returned as a sidecar-shaped entry (``{"last_seq": int}``) so a
    pre-wipe capture can be carried through a wipe+replay. ``None`` — never
    ``{"last_seq": 0}`` — when no counter node exists: a graph that has never
    emitted an event must come back with no counter, so the next
    ``next_seq`` creates it at 1 exactly as it always did. Inventing a
    counter here would make "never emitted" indistinguishable from "emitted
    an event with seq 0", and ``poll_events``'s ``after_seq == 0`` sentinel
    already owns the latter meaning.

    ``last_seq`` is the part of the watermark that has NO derivable
    substitute, which is why a rebuild has to carry it rather than recompute
    it: the node is the sole record of the highest ``seq`` ever handed out, and
    the JSONL journal carries no ``seq`` at all — ``_emit_event`` even writes a
    ``:GraphEvent`` with no JSONL record for payload-only emits (``sdk.py``
    ``_emit_event("PointRetracted", {"id": ...})``). ``first_seq`` is not
    carried either (its pre-wipe purge floor is lost too), but a truthful
    substitute — ``last_seq + 1`` — is derivable from the carried counter, so
    nothing is lost by leaving it behind.

    A live value outside ``0 .. MAX_SEQ`` RAISES rather than being captured.
    Such a counter is already unusable: above ``MAX_SEQ`` its events are not
    reliably delivered (§ ``MAX_SEQ``), a negative one can never satisfy
    ``read_after``'s ``seq > cursor``, and capturing it would also write a
    rescue file this build's own loader REFUSES — the writer-⊆-loader invariant
    the sidecar depends on. Raising here aborts the rebuild BEFORE the wipe:
    through ``rebuild_all``'s ``capture_failed`` gate, and by propagating
    straight out of the journal-only ``rebuild()``, which has no such gate
    (#2943).
    """
    rows = proj.g.query(
        "MATCH (m:GraphEventMeta) RETURN max(m.last_seq)").result_set
    if not rows or rows[0][0] is None:
        return None
    value = int(rows[0][0])
    if not 0 <= value <= MAX_SEQ:
        raise ValueError(
            f"the live :GraphEventMeta.last_seq is {value}, outside the "
            f"event-store integer domain (0 <= last_seq <= {MAX_SEQ}) — above "
            f"it the seq range index no longer compares exactly, so events "
            f"are silently undeliverable; below it every seq sits under every "
            f"cursor. The counter must be repaired before rebuilding")
    return {"last_seq": value}


def reestablish_watermark(proj, carried_last_seq: int | None, *,
                          restore_reason: str | None = None) -> int | None:
    """Re-establish ``:GraphEventMeta`` after a wipe+replay (#4653).

    ``restore_reason`` states which lane the carried value came from, and it is
    the CALLER's to state because this helper has two callers with unlike
    authorization: `FalkorProjection.rebuild_all` puts back a value it CAPTURED
    from this graph immediately before the wipe, so it names its restore leg
    (``pre-wipe-restore: :GraphEventMeta watermark (#4653)``, #9210) — the replay
    lane's contract ("this content came FROM the record") is FALSE for it. The
    journal engine `rebuild()` puts back a captured value TOO — it calls
    `capture_watermark` before its own wipe and hands the result here — so the
    same contract is false for it as well; it keeps the default and therefore
    keeps this module's landed declaration (#9224) as a DEFERRED instance of
    that defect, disclosed here and left to `#9213`, NOT because the value
    comes from the replayed log (it does not: the carry is a pre-wipe read of
    the live counter). ⚠️ A blanket restore reason is not the honest fix for
    that caller either: `last_seq` is `max(carried, max(:GraphEvent.seq))`, so
    the stored value can be the REPLAYED seq when it is higher — the two
    sources have to be split before one lane can describe the write. The lane
    is opened at the write below, never at the call site: the
    scope is a `ContextVar`, so an inner declaration shadows an outer one, and a
    `with` around the call would be silently discarded — the exact way the
    watermark went on declaring `"replay"` while restoring captured state.

    The ``last_seq`` monotonicity guard is ``hosted_backup._restore_event_meta``'s
    (#3902): ``last_seq = max(carried, max(:GraphEvent.seq))`` — whatever the
    carried value is, the ordering key must never sit below the top seq the
    replayed log already uses, because that equality IS the collision this
    exists to prevent. The ``first_seq`` rule deliberately DIFFERS from that
    path: the backup/restore sibling carries ``first_seq`` out of the dump
    (there the ``:GraphEvent`` rows are copied, so the purge floor survives),
    while this counterpart always re-derives it — ``min(:GraphEvent.seq)``, or
    ``last_seq + 1`` when the log is empty, which is the ``_refresh_first_seq``
    contract (every cursor below the next write is expired). After a rebuild the
    ``:GraphEvent`` rows are NOT replayed today (#4664), so this is normally
    ``last_seq + 1``: the truthful statement that the stream was truncated,
    which lets ``poll_events`` answer 410 instead of silently returning ``[]``
    forever to a subscriber parked above the fresh counter. Note that
    ``first_seq`` is written only when it would be RAISED — i.e. when this
    write's floor is above the one already stored. It is not lowered, because a
    counter created by ``next_seq`` can still hold ``first_seq = 1`` while
    carrying a high ``last_seq``, and lowering the floor would leave a
    subscriber whose cursor sits under it reading ``[]`` forever instead of
    getting the truthful 410.

    ``carried_last_seq is None``, no replayed event **and** no live counter →
    the node is left ABSENT and ``None`` is returned, mirroring the restore
    path's "old dump, no events, no counter — nothing to seed". A graph that
    never emitted does not gain a counter from a rebuild.

    A value outside ``0 .. MAX_SEQ`` is REFUSED (``ValueError``) rather than
    written, whichever input produced it — the carry, a replayed
    ``:GraphEvent.seq``, or a live counter this monotone write preserved. The
    pre-wipe validator already refuses such a sidecar at the untrusted boundary
    and ``capture_watermark`` refuses to carry one; this is the sink-side half of
    the same guard.

    A counter node missing one of its two properties is the legacy shape
    ``hosted_backup._restore_event_meta`` (#3902) already repairs by falling
    back to ``last_seq + 1`` for a missing ``first_seq``, so this write REPLACES
    a NULL rather than preserving it — the monotone clause is ``IS NULL OR <``
    for exactly that reason. A property of some OTHER type (a string, a list)
    cannot be compared and is left in place by Cypher's ``CASE``, so it is
    REFUSED after the write instead: reporting the proposed value for it would
    claim a repair that never happened (a NULL ``last_seq`` was reported as a
    restored watermark, and the next ``next_seq`` then evaluated ``null + 1``).

    The caller owns error handling: this runs after the wipe, so a raise here
    would leave the store without its watermark — ``rebuild_all``/``rebuild``
    catch and log the consequence rather than propagate it (#2943 "no loss
    without proof").
    """
    rows = proj.g.query(
        "MATCH (e:GraphEvent) RETURN max(e.seq), min(e.seq)").result_set
    max_seq, min_seq = (rows[0] if rows else (None, None))
    max_seq = int(max_seq) if max_seq is not None else None
    min_seq = int(min_seq) if min_seq is not None else None
    # #13094 PR 1 — in a RECORD-READING mode the events live in
    # `public.graph_event`, so the graph's own aggregate above is empty (or a
    # pre-strip residue) and folding only it would carry a watermark with no
    # relation to the stream. The record span is folded in as a SECOND source,
    # never as a replacement: a graph still writing rows during `record_read`
    # keeps contributing, and `record_only` (where the graph aggregate is NULL)
    # gets the record's range. Both directions are monotone-safe because the
    # `last_seq` fold below takes the maximum and `first_seq` takes the minimum.
    from . import event_record

    if event_record.reads_from_record():
        span = _record_span_for_proj(proj)
        if span is None:
            logger.warning(
                "event_store: could not read the change feed's record span while "
                "re-establishing :GraphEventMeta — no tenant/DSN resolvable, so "
                "the watermark is derived from the graph alone (#13094)")
        else:
            if span.get("max_seq") is not None:
                rec_max = int(span["max_seq"])
                max_seq = rec_max if max_seq is None else max(max_seq, rec_max)
            if span.get("min_seq") is not None:
                rec_min = int(span["min_seq"])
                min_seq = rec_min if min_seq is None else min(min_seq, rec_min)
    last_seq = int(carried_last_seq) if carried_last_seq is not None else None
    # A live counter is folded in BEFORE the arithmetic, not left to the
    # monotone write below: `first_seq` is derived from the FINAL `last_seq`
    # (the maximum of the carry, the replayed log and the live counter), and a
    # counter left by a previous run or bumped by a concurrent emitter would
    # otherwise keep a floor below its own value — a subscriber parked between
    # the two would read `[]` forever instead of getting the truthful 410.
    live_rows = proj.g.query(
        "MATCH (m:GraphEventMeta) RETURN max(m.last_seq)").result_set
    live = live_rows[0][0] if live_rows else None
    live = int(live) if live is not None else None
    if live is not None:
        last_seq = live if last_seq is None else max(last_seq, live)
    if max_seq is not None:
        last_seq = max_seq if last_seq is None else max(last_seq, max_seq)
    if last_seq is None:
        return None
    # The bound is applied to the FINAL value, after the fold and the
    # monotonicity guard: checking the carry alone would let an out-of-domain
    # REPLAYED `:GraphEvent.seq` — or a live counter the monotone clause would
    # preserve — through.
    if not 0 <= last_seq <= MAX_SEQ:
        raise ValueError(
            f"the re-established last_seq {last_seq} is outside the event-store "
            f"integer domain (0 <= last_seq <= {MAX_SEQ}) — it came from the "
            f"carried value, from a replayed :GraphEvent.seq, or from a live "
            f"counter the fold above preserved, and a counter beyond that range "
            f"hands out seqs the range index cannot compare exactly (above "
            f"MAX_SEQ) or that no cursor can ever match (below zero), so the "
            f"events would be silently undeliverable")
    first_seq = min_seq if min_seq is not None else last_seq + 1
    if not 0 <= first_seq <= MAX_INT64:
        raise ValueError(
            f"the re-established first_seq {first_seq} (min replayed "
            f":GraphEvent.seq) is outside the event-store integer domain "
            f"(0 <= first_seq <= {MAX_INT64})")
    # The write is MONOTONE against a concurrent emitter. `next_seq` is an
    # atomic in-graph counter (`MERGE ... ON MATCH SET m.last_seq = m.last_seq
    # + 1`) and this leg runs on the LIVE graph after the wipe, so an emitter
    # can bump the counter between the reads above and this write. An
    # unconditional SET would then write a value BELOW the live one and hand
    # the next emitter a `seq` already in use — the collision this function
    # exists to prevent, reintroduced by the repair. `ON CREATE`/`ON MATCH`
    # with the `m.last_seq < $last` guard makes the write take the MAXIMUM, and
    # the RETURN reports what is ACTUALLY stored rather than what was proposed.
    #
    # The guard is `IS NULL OR <`, never a bare `<`: #3902's sibling already
    # treats a counter missing one of its two properties as a legacy shape
    # (`_restore_event_meta` falls back to `last_seq + 1` for a missing
    # `first_seq`), and a bare `<` against NULL evaluates to NULL — so the ELSE
    # branch would KEEP the NULL, the write would report a value it did not
    # store, and a NULL `last_seq` would then make `next_seq` evaluate
    # `null + 1`. NULL is the one live value that must be REPLACED, not
    # preserved: it carries no position to preserve.
    # `first_seq` is raised, never lowered (see the docstring), and its `CASE`
    # reads the PRE-clause value — Cypher evaluates a SET clause against the
    # state before it.
    # §17.1 (#9124, #9210, #9224): this write never arrives at the handle
    # undeclared, but WHICH lane it declares is the caller's to state — this
    # lane's own named restore leg when `rebuild_all` is putting back the value
    # it captured before the wipe (#9210), the engine's replay lane for
    # `rebuild()`, which restores a captured counter as well but keeps the
    # `"replay"` default as a DEFERRED #9213 item (not because its value is
    # journal-derived — see the docstring; a blanket restore reason would be
    # false for the `max(carried, max(:GraphEvent.seq))` leg).
    # `_cache_write_authorized` is the same single-writer ContextVar
    # every scope uses, so an undeclared caller still fails closed on `None`;
    # the lane is opened here because an inner scope shadows an outer one, so a
    # `with` at the call site could never be the declaration.
    # ⛔ The replay lane is declared through the HANDLE-ONLY helper, and its name
    # is IMPORTED rather than re-spelled (`#9391`). Two reasons, both measured by
    # that issue's review: the reason string is now the KEY the raw-query lane's
    # narrowing matches on, so a second literal here would be a second definition
    # of the lane; and a bare `_cache_write_authorized(_REPLAY_WRITE_LANE)` carries
    # no closure, so a lane nested inside this window would re-open the raw-query
    # lane — the exact shape `_replay_write_scope()` exists to prevent. This is
    # the SECOND `replay` declaration site in the tree (the other is
    # `_replay_write_scope()`), so it goes through the same helper.
    # A caller-supplied restore reason keeps the ordinary lane: those lanes are
    # not handle-only, and narrowing them is not this seam's decision.
    from .projection import (
        _REPLAY_WRITE_LANE,
        _cache_write_authorized,
        _handle_only_write_scope,
    )
    scope = (_handle_only_write_scope(_REPLAY_WRITE_LANE, replay=True)
             if not restore_reason
             else _cache_write_authorized(restore_reason))
    with scope:
        rows = proj.g.query(
            "MERGE (m:GraphEventMeta) "
            "ON CREATE SET m.last_seq = $last, m.first_seq = $first "
            "ON MATCH SET m.last_seq = CASE WHEN m.last_seq IS NULL "
            "OR m.last_seq < $last THEN $last ELSE m.last_seq END, "
            "m.first_seq = CASE WHEN m.first_seq IS NULL "
            "OR m.first_seq < $first THEN $first ELSE m.first_seq END "
            "RETURN m.last_seq",
            params={"last": last_seq, "first": first_seq},
        ).result_set
    raw = rows[0][0] if rows else None
    # A NON-NUMERIC stored value is refused, not coerced. `bool` is excluded for
    # the same reason `_validate_event_meta_entry` excludes it. Reaching here
    # means the monotone clause could not compare the live property (Cypher's
    # `'5' < $last` is neither true nor false, so the ELSE branch kept it) or the
    # driver returned no row — and returning the PROPOSED `last_seq` for either
    # (the pre-review behaviour) reported a repair that never happened.
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(
            f"the :GraphEventMeta write stored {raw!r} "
            f"({type(raw).__name__}), not a numeric last_seq — the monotone "
            f"clause only compares numbers, so a counter property of another "
            f"type is preserved rather than replaced and the store is left "
            f"without a usable allocator; repair the counter node before "
            f"rebuilding")
    stored = int(raw)
    # The third input: a live counter the monotone clause preserved. It can
    # itself be out of domain, in which case nothing was written AND the
    # store is left as it was — refused loudly rather than silently
    # reported as repaired.
    if not 0 <= stored <= MAX_SEQ:
        raise ValueError(
            f"the stored :GraphEventMeta.last_seq is {stored}, outside the "
            f"event-store integer domain (0 <= last_seq <= {MAX_SEQ}) — a "
            f"live counter already held that value and this write is "
            f"monotone, so it was preserved rather than lowered; the "
            f"allocator must be repaired before it can be used")
    return stored


def _begin_support_comparison(proj, *, invalidate_only: bool = False) -> str:
    # A refresh can move clamped posteriors without advancing ep_version.
    # Invalidate older rankings even when this pass emits nothing. This is
    # transient coordination only: a rebuild invalidates in-flight tokens.
    from uuid import uuid4

    from .projection import _graph_metadata_write_scope

    token = uuid4().hex
    # A read-triggered or restricted pass only invalidates existing work.
    # It must not initialize a feed or allocate a public cursor.
    match = (
        "MATCH (m:GraphEventMeta) WHERE m.support_generation IS NOT NULL "
        if invalidate_only else
        "MERGE (m:GraphEventMeta) ON CREATE SET m.last_seq = 0, m.first_seq = 1 "
    )
    with _graph_metadata_write_scope("event-store-support-comparison"):
        proj.g.query(
            match + "SET m.support_generation = $token",
            params={"token": token},
        )
    return token


def _support_generation(proj) -> str:
    rows = proj.g.ro_query("MATCH (m:GraphEventMeta) RETURN m.support_generation").result_set
    if not rows or not rows[0][0]:
        raise RuntimeError("Support comparison metadata missing after refresh")
    return rows[0][0]


def append_event(proj, seq: int, type_: str, payload: dict, event_id: str,
                 ts: str | None = None, *,
                 mirror_tenant: tuple[str, str] | None = None,
                 _support_head: str | None = None,
                 _support_snapshot: tuple[int, str] | None = None) -> bool:
    """Append a :GraphEvent node. True on append; False on a dup-skip OR a
    refused/failed write (the two are told apart below — do not read `False` as
    "nothing happened").

    `payload` is the bare domain dict (JSON string); type/event_id/ts live as
    node properties (canonical) — codec encode/decode wiring is deferred to
    the first-upcaster task (#432 Task 4, plan-review P2).

    ``False`` therefore means ONE of two things, and the caller must not read it
    as "nothing happened": a duplicate (no loss) or a REFUSED/failed write (this
    event is LOST). The second is recorded as the named degraded state (#9208)
    that ``degraded()`` reports and ``poll_events`` refuses to answer over; it is
    not raised, because `_emit_event` is best-effort by contract.

    #13094 (steps 1–2 of the store re-home): after the GRAPH row lands, the row
    is MIRRORED into its record home (`event_record.mirror_event`) when this box
    is armed for it. The graph write happens FIRST and stays the authority, so a
    refused mirror loses nothing today — it is recorded as a named mirror deficit
    and seen by the coverage census, never swallowed. Default OFF, so an
    unmirrored deployment is byte-identical: no socket, no statement.

    ``mirror_tenant`` is the caller-carried ``(org_id, graph_id)`` — the same
    resolution `record_writer.record_tenant_effective` documents. ``None`` (the
    default) leaves the scope/env pair to answer, exactly as the live door does.
    """
    ensure_event_schema(proj)
    ts = ts or _iso_now()
    # #13094 PR 1 — the ``record_only`` rung. The graph is not the write home
    # here, so the graph dedupe pre-check and the ``CREATE`` are both skipped and
    # the row goes to `public.graph_event` INSTEAD. ⛔ THE OUTCOME SEMANTICS
    # INVERT ON THIS RUNG: a refused record write is no longer a copy that
    # failed beside an authoritative graph row — it is the event having NO home
    # at all — so it latches the `#9208` degraded state that `poll_events`
    # refuses over, exactly as a refused graph write does on the rungs above.
    from . import event_record

    if not event_record.writes_to_graph():
        return _write_record_append(
            proj, seq=seq, ts=ts, type_=type_, payload=payload,
            event_id=event_id, tenant=mirror_tenant, support_head=_support_head,
            support_snapshot=_support_snapshot)
    # Dedup by event_id — APP-SIDE pre-check (FalkorDBLite has no
    # GRAPH.CONSTRAINT support; the unique constraint stays as the production
    # belt on FalkorDB Cloud, this check is the suspenders that also work in
    # tests). event_id is a server-side ULID, so a collision is a retry
    # artifact, never legitimate data — skip, never crash the mutation.
    if _support_head is None:
        existing = proj.g.query(
            "MATCH (e:GraphEvent {event_id:$id}) RETURN count(e)",
            params={"id": event_id},
        ).result_set
        if existing and existing[0][0] > 0:
            logger.warning("event_store: duplicate event_id %r skipped", event_id)
            return False
    # §17.1 (#9124): the APPEND is graph metadata, declared. The row is not a
    # projection of a JSONL record — a payload-only emit writes one with no JSONL
    # record at all — and a rebuild does not replay it (#4664); the module
    # docstring states both obligations and the cursor contract (`first_seq` is
    # raised so a parked subscriber reads a truthful 410, never `[]` forever).
    from .projection import _graph_metadata_write_scope
    try:
        with _graph_metadata_write_scope("event-store-append"):
            params = {
                "seq": int(seq), "ts": ts, "type": type_,
                "event_id": event_id, "payload": json.dumps(payload, ensure_ascii=False),
            }
            guard = ""
            if _support_head is not None:
                params["head"] = _support_head
                guard = (
                    "OPTIONAL MATCH (previous:GraphEvent {type:$type}) "
                    "WITH previous ORDER BY previous.seq DESC LIMIT 1 "
                    "WITH previous WHERE coalesce(previous.event_id, '') = $head "
                    "AND coalesce(previous.seq, 0) < $seq "
                )
            if _support_snapshot is not None:
                params["epoch"], params["generation"] = _support_snapshot
                guard += (
                    "OPTIONAL MATCH (meta:EpMeta) "
                    "WITH meta WHERE coalesce(meta.ep_version, 0) = $epoch "
                    "MATCH (:GraphEventMeta {support_generation:$generation}) "
                )
            result = proj.g.query(
                guard + "CREATE (e:GraphEvent {seq:$seq, ts:$ts, type:$type, "
                "event_id:$event_id, payload:$payload}) RETURN e.event_id",
                params=params,
            )
            if (_support_head is not None or _support_snapshot is not None) and not result.result_set:
                raise SupportParentChanged
    except SupportParentChanged:
        raise
    except Exception as exc:  # noqa: BLE001, RUF100
        # Belt-and-suspenders: never crash the mutation on a store write error
        # — the read path dedups, and `_emit_event` is best-effort by contract.
        #
        # #9208: but it must NOT be indistinguishable from the duplicate skip
        # above. A duplicate loses NOTHING (the row is already there); any
        # other error loses THIS event, and swallowing it whole left the feed
        # dead while `poll_events` kept answering `[]` — the exact silent
        # deletion §17.1's third door must not produce. So the two are told
        # apart by what the store actually holds, and only a real loss is
        # recorded as the named degraded state.
        verified = _event_row_exists(proj, event_id)
        if verified is True:
            # The unique constraint fired on a retried `event_id`: the row we
            # would have written is already in the store, so nothing is lost.
            logger.warning(
                "event_store: duplicate event_id %r skipped", event_id)
            return False
        if verified is None:
            # The row write failed AND the read-back failed: neither "lost" nor
            # "landed" is provable, so the state names the UNCERTAINTY rather
            # than asserting a loss nobody can confirm.
            state = record_degraded(proj, "append-unverified", type_,
                                    event_id, exc)
            logger.warning(
                "event_store: append failed for event_id %r and the store could "
                "not be read back — the change feed is DEGRADED (%s "
                "unverified, %s: %s); poll_events will refuse to answer until "
                "this is acknowledged (#9208)",
                event_id, state["lost"], type(exc).__name__, exc)
            return False
        state = record_degraded(proj, "append", type_, event_id, exc)
        logger.warning(
            "event_store: append failed for event_id %r — the change feed is "
            "DEGRADED (%s lost, %s: %s); poll_events will refuse to answer "
            "until this is acknowledged (#9208)",
            event_id, state["lost"], type(exc).__name__, exc)
        return False
    # #13094 — the mirror runs AFTER the try/except, on the one path where the
    # GRAPH row provably landed. Inside the `try` it would be indistinguishable
    # from a failed graph write: an exception from it would fall into the #9208
    # handler, whose `_event_row_exists` read-back would then report the event as
    # a DUPLICATE (`False`) — i.e. a mirror fault would be reported as a retry
    # artifact on a row that did land. `_mirror_append` swallows its own failures
    # for the second half of the same reason.
    _mirror_append(proj, seq=seq, ts=ts, type_=type_, payload=payload,
                   event_id=event_id, tenant=mirror_tenant)
    return True


def _write_record_append(proj, *, seq: int, ts: str, type_: str, payload: dict,
                         event_id: str,
                         tenant: tuple[str, str] | None, support_head: str | None = None,
                         support_snapshot: tuple[int, str] | None = None) -> bool:
    """`append_event`'s ``record_only`` arm — the record is the event's ONLY home.

    ⛔ THE FAILURE SEMANTICS ARE NOT THE MIRROR'S. On every graph-writing rung a
    refused mirror loses nothing (the graph row is the authority) and
    `event_record`'s named deficit is the whole report. Here there is no graph
    row: a ``REFUSED`` outcome means the event exists NOWHERE, so it is recorded
    through `record_degraded` — the `#9208` latch `poll_events` refuses to answer
    over — rather than left to the census to notice later.

    ``DUPLICATE`` is NOT a loss: `event_id` is a server-side ULID and the record's
    PRIMARY KEY is `(org_id, graph_id, event_id)`, so a repeat is a retry
    artifact. It is reported as a skip (``False``), exactly as the graph's own
    duplicate skip is, and it does NOT latch the degraded state.
    """
    from . import event_record

    def snapshot_matches() -> bool:
        rows = proj.g.ro_query(
            "MATCH (m:GraphEventMeta) OPTIONAL MATCH (ep:EpMeta) "
            "RETURN coalesce(ep.ep_version, 0), m.support_generation"
        ).result_set
        return bool(rows) and tuple(rows[0]) == support_snapshot

    try:
        # ⛔ THE SAME RESOLUTION THE READERS USE (review P2). The hosted lane
        # carries the tenant BY VALUE on the SDK/projection and enters no ambient
        # scope, so resolving only the ambient/env pair refused `no_tenant` every
        # fold emit — and on THIS rung a refusal is a LOST event that latches
        # `#9208`, so the feed would go degraded over a tenant the request had
        # named all along.
        outcome = event_record.write_event(
            seq, type_, event_id, payload, ts=ts,
            tenant=tenant or event_record.resolve_tenant_for_proj(proj),
            graph=str(getattr(proj, "graph_name", None) or ""),
            **({"_support_head": support_head} if support_head is not None else {}),
            **({"_support_epoch_matches": snapshot_matches} if support_snapshot is not None else {}))
    except Exception as exc:  # noqa: BLE001, RUF100
        # The pre-insert prologue (`record_writer`'s DSN/tenant resolution) can
        # raise; the INSERT itself reports through the outcome. Neither is silent.
        state = record_degraded(proj, "record-write", type_, event_id, exc)
        logger.warning(
            "event_store: record write could not run for event_id %r — the "
            "change feed is DEGRADED (%s lost, %s: %s); the record is the only "
            "home in record_only mode, so this event exists NOWHERE until it "
            "is re-emitted (#13094 / #9208)",
            event_id, state["lost"], type(exc).__name__, exc)
        return False
    if outcome.status == event_record.PARENT_CHANGED:
        raise SupportParentChanged
    if outcome.status == event_record.MIRRORED:
        return True
    if outcome.status == event_record.DUPLICATE:
        logger.warning(
            "event_store: duplicate event_id %r skipped (the record already "
            "holds it — a retry artifact, not a loss)", event_id)
        return False
    # REFUSED (or any status this build does not know): LOST on this rung.
    detail = f"{outcome.refusal or outcome.status}: {outcome.detail or ''}".strip()
    state = record_degraded(proj, "record-write", type_, event_id,
                            RuntimeError(detail))
    logger.warning(
        "event_store: record write REFUSED for event_id %r (%s) — the change "
        "feed is DEGRADED (%s lost); the record is the only home in "
        "record_only mode, so this event exists NOWHERE until it is re-emitted "
        "(#13094 / #9208)",
        event_id, detail, state["lost"])
    return False


def _reads_record() -> bool:
    """Whether this deployment serves the feed from the RECORD (#13094).

    A one-line seam so the mirror's two failure arms ask the same question their
    latches do — and so neither has to import `event_record` a second time.
    """
    from . import event_record

    try:
        return event_record.reads_from_record()
    except Exception:  # noqa: BLE001, RUF100 - an unreadable rung is not "record"
        # Fail-SOFT and FALSE, deliberately, and it is the direction the LOG wants:
        # a rung nobody can read means no reader moves onto the record, so the
        # graph's row is still the one a graph-rung reader consults. It is NOT the
        # direction that silences a diagnosis — this arm has already recorded the
        # deficit, and `_refused`'s own log is the loud half.
        return False


def _mirror_append(proj, *, seq: int, ts: str, type_: str, payload: dict,
                   event_id: str,
                   tenant: tuple[str, str] | None) -> None:
    """Mirror one landed append into the change feed's record home (#13094).

    NEVER raises, and that is not politeness: this runs on the emit path of a
    mutation that has already committed to its graph. `event_record` records its
    own refusals as NAMED deficits, so there is nothing left for an exception to
    add — and a raise here would be caught by `append_event`'s outer handler and
    misreported as a LOST event on the one path where the row provably exists.

    Imported lazily: `event_record` imports `record_writer`, which imports the
    projection stack, so a module-level import would make `event_store` pull the
    whole record write path in at package import time — the opposite of §2.0's
    "an unarmed deployment pays nothing".

    ⛔ The ORDER is the contract, not a detail: the graph row is written and is
    the AUTHORITY, and the record is the copy. A refused copy loses nothing
    today; a refused write to the authority would be `append_event`'s degraded
    state, which is a different signal.
    """
    try:
        from . import event_record

        # ⛔ THE GATE IS THE LADDER'S, NOT THE LEGACY FLAG'S (review P0). This
        # read `mirror_armed()` — `TORTOISE_RECORD_GRAPH_EVENT_MIRROR` only — so
        # selecting a rung with `TORTOISE_RECORD_GRAPH_EVENT_MODE` alone returned
        # HERE, before `mirror_event`'s own gate ever ran: `mirror` and
        # `record_read` wrote the graph and NO record row, recorded no deficit,
        # latched nothing, and `append_event` returned True — while every reader
        # on those rungs asks the record, so the feed served EMPTY and the
        # failure was silent. `mirrors_to_record()` is mode-aware and still maps
        # the legacy flag to `mirror`, so backwards compatibility is preserved.
        if not event_record.mirrors_to_record():
            return
        # ⛔ A PROJECTION-CARRIED TENANT IS THE TENANT (review P2). `tenant` is
        # the caller-carried pair; the readers additionally resolve
        # `proj._record_tenant`, and a write that resolved ONLY the ambient scope
        # would be refused `no_tenant` on the hosted lane — which enters no
        # ambient scope by design — while the read half of the same request
        # answered happily. One resolution for both halves.
        outcome = event_record.mirror_event(
            seq, type_, event_id, payload, ts=ts,
            tenant=tenant or event_record.resolve_tenant_for_proj(proj),
            graph=str(getattr(proj, "graph_name", None) or ""))
        # ⛔ ON A RECORD-READING RUNG A REFUSED COPY IS A LOST EVENT (review P1).
        # The mirror's own log says "the graph holds it, so nothing is lost yet" —
        # true of STORAGE, false of DELIVERY once `reads_from_record()` moved the
        # readers onto `public.graph_event`: `poll_events` would serve a short page
        # and advance the cursor past the hole, with no 410 and nothing latched.
        # So the same #9208 latch `_write_record_append` uses fires here whenever
        # the record is the READ home; on `graph`/`mirror` rungs the graph really
        # is the authority and the deficit map remains the only signal.
        if (event_record.reads_from_record()
                and outcome.status not in (event_record.MIRRORED,
                                           event_record.DUPLICATE)):
            detail = (f"{outcome.refusal or outcome.status}: "
                      f"{outcome.detail or ''}").strip()
            state = record_degraded(proj, "record-write", type_, event_id,
                                    RuntimeError(detail))
            logger.warning(
                "event_store: the change feed's record MIRROR refused "
                "event_id %r (%s) while the RECORD is this box's READ home "
                "(mode=%s) — the feed is DEGRADED (%s lost); the graph holds a "
                "copy no reader consults, so this event is missing from the "
                "served stream until it is re-emitted (#13094 / #9208)",
                event_id, detail, event_record.event_store_mode(),
                state["lost"])
    except Exception as exc:  # noqa: BLE001, RUF100 - the graph holds the row
        # ⛔ A HANDLER THAT ONLY LOGS IS THE SILENCE THE MODULE DOCSTRING FORBIDS
        # (review round 4, P3-3). This one catches the failures that arrive BEFORE
        # `mirror_event`'s own try — the lazy import, `mirror_armed()`, `_tenant()`
        # — so `event_record`'s deficit map never saw them, and because the record
        # is then wholly empty `compare()` answered `no_verdict` ("a tenant/arming
        # question") rather than `short`. Both halves are recorded now.
        detail = f"{type(exc).__name__}: {exc}"
        # ⛔ THE SIBLING ARM'S RULE APPLIES HERE TOO (review P3). This catches the
        # failures that arrive BEFORE `mirror_event`'s own try (the lazy import,
        # the arming gate, the tenant resolution), and on a record-reading rung the
        # consequence is the one the returned-refusal arm now latches: every reader
        # asks `public.graph_event`, so the event is missing from the served stream.
        # "Nothing is lost" was true of storage and false of delivery, and
        # `deficits()` has no production caller — so this arm latches too.
        # ⛔ THE DEFICIT IS RECORDED FIRST, AND EACH ARM HAS ITS OWN GUARD
        # (review P3). They shared ONE `try` with the latch ahead of the deficit,
        # so a raise in `reads_from_record()` — a typo'd rung IS a `ValueError` by
        # design — skipped the deficit this handler exists to record. Two
        # independent sides of one diagnosis must not be able to cancel each
        # other. And the latch asks the SAME fail-soft question the log below
        # asks (`_reads_record()`), because two answers to one question is how
        # the log and the latch drifted apart in the first place.
        try:
            from . import event_record as _er

            with contextlib.suppress(Exception):
                _er.record_refusal(
                    str(getattr(proj, "graph_name", None) or ""),
                    "mirror-unavailable", type_, event_id, detail)
            with contextlib.suppress(Exception):
                if _reads_record():
                    record_degraded(proj, "record-write", type_, event_id,
                                    RuntimeError(detail))
        except Exception:  # noqa: BLE001, RUF100 - a diagnostic must not raise here
            pass
        logger.warning(
            "event_store: the change feed's record mirror could not run for "
            "event_id %r (%s); %s (#13094)",
            event_id, detail,
            ("this box reads the RECORD, so the event is MISSING from the served "
             "stream until it is re-emitted and the feed is now DEGRADED"
             if _reads_record() else
             "the graph holds the row and is also the read home, so nothing is "
             "lost — but the record for this graph is now INCOMPLETE and a "
             "coverage census will report it short"))


def _event_row_exists(proj, event_id: str) -> bool | None:
    """Does the store already hold this `event_id`? (#9208's loss discriminator)

    TRI-state on purpose. ``True`` = the row is there, so a failed write lost
    nothing (the unique-constraint race). ``False`` = the store was read and does
    NOT hold it, so this event is provably lost. ``None`` = the read itself
    failed, so neither claim is available.

    Collapsing ``None`` into ``False`` would report "lost" for a transient read
    error on a store that may have committed — a permanent refusal over an
    unproven loss. Collapsing it into ``True`` is the opposite lie. The caller
    names the third outcome instead.
    """
    try:
        rows = proj.g.query(
            "MATCH (e:GraphEvent {event_id:$id}) RETURN count(e)",
            params={"id": event_id},
        ).result_set
    except Exception:  # noqa: BLE001, RUF100
        return None
    return bool(rows and rows[0][0] > 0)


#: The page bound `read_after` enforces. It is the SAME domain `GET /v1/events`
#: already declares — `Query(100, ge=1, le=MAX_PAGE)` (`hosted_api.events_poll`)
#: — and the one `read_after`'s own docstring states. It was declared in
#: two places (#8447 row #6) and silently clamped in two others: this seam
#: (`max(1, min(int(limit), 1000))`, the defect) and the `webhook_delivery`
#: page read, which carried its own copy of the literal.
#:
#: OVERRIDES: TWO departures from AIP-158's `page_size` contract, both the same
#: instrument (#8447) — an out-of-domain ask is REFUSED, never silently
#: rewritten into a page the caller did not ask for:
#:
#:   1. ABOVE the declared maximum, AIP-158's coerce-down is refused (that is
#:      the Google-approved default: an over-max ask is coerced DOWN to the
#:      maximum, and only a NEGATIVE one is an INVALID_ARGUMENT). Coercing here
#:      would be the silent truncation #8447 forbids: `read_after` returns a
#:      bare `list[dict]` and `poll_events`' `next_cursor` is never empty, so a
#:      coerced page is indistinguishable from a drained stream. AIP-158 can
#:      afford coerce-down because its completeness instrument is the
#:      `next_page_token`, which "must be empty" exactly at end-of-collection;
#:      this seam has no such token, which is why the coercion is UNUSABLE here.
#:      (Stated as this seam's reason, NOT as AIP-158's condition — the AIP
#:      does not qualify its coerce-down that way.)
#:   2. A `page_size` of 0 is refused, although AIP-158 says "If the user does
#:      not specify page_size (or specifies 0), the API chooses an appropriate
#:      default ... The API must not return an error." Serving a 1-row page for
#:      an ask of 0 is the same rewritten ask in the other direction, and
#:      `GET /v1/events` has always refused 0 at its own edge (`Query(ge=1)`):
#:      the seam now agrees with its public edge instead of with AIP-158. The
#:      `ge=1` inherited from that route is not itself the recording of this
#:      choice — THIS line is.
#:
#: Both departures are recorded on #8447.
MAX_PAGE = 1000


def read_after(proj, after_seq: int, types: list[str] | None = None,
               limit: int = 100, *, exclude_types: Sequence[str] = (),
               _graph_only: bool = False, _support_lock: bool = False) -> list[dict]:
    """Return events with seq > after_seq, ordered seq ASC, deduped by event_id.

    `types` filters by event type if provided. Exclusions apply before paging,
    so hidden rows cannot advance or starve a scoped cursor. `limit` must
    be an integer in ``1 .. MAX_PAGE`` (default 100).

    ⚠️ ``len(page) < limit`` is NOT evidence that the stream is drained — page
    by ``seq``, passing the last ``seq`` you received as ``after_seq``. Two
    reasons, and only the first is #8447's: an out-of-domain ask is REFUSED
    (see below), and a duplicate ``event_id`` is dropped AFTER the query's
    ``LIMIT`` (defense in depth), so a page of ``limit`` rows can legitimately
    come back with fewer distinct rows while more remain beyond it (pinned by
    ``test_a_duplicate_event_id_inside_a_full_page_shrinks_it``).

    #8447 row #6: an ask OUTSIDE that domain is REFUSED (``ValueError``) rather
    than clamped. It used to be ``max(1, min(int(limit), 1000))`` — so a caller
    asking for 5000 got 1000 rows and was told nothing, and because
    ``len(page) < limit`` the short page read as *the stream is drained* while
    4000 events were still undelivered (the contract #8447 pins: a bounded
    operation returns complete results or says it is incomplete, never a
    silently truncated page indistinguishable from a complete one). Refusing
    at the reference point — rather than capping the caller's ask — is the same
    instrument ``next_seq`` uses for an out-of-domain ``seq`` (#5379). It also
    departs from AIP-158 on TWO counts — it refuses the coerce-down AIP-158
    prescribes for an over-max ``page_size``, and it refuses ``0`` where
    AIP-158 takes the default. See the ``OVERRIDES:`` line above ``MAX_PAGE``
    for why each departure is deliberate.

    Dedup: a duplicate event_id (defense in depth — the unique constraint
    normally prevents them) keeps the FIRST occurrence.

    #13094 PR 1 — ``record_read``/``record_only`` ask the RECORD instead. The
    page contract above is unchanged field for field (the record's `ts` is
    re-serialized to this door's ISO-8601 string and `payload` is parsed, see
    `event_record.record_rows`), so a caller cannot tell which home answered.
    ⛔ A MISSING TENANT OR DSN IN A RECORD-READING MODE IS A `RuntimeError`, never
    an empty page: `[]` here means "the stream ends after your cursor", which is
    the silent subscriber gap (`#8447`/`#4653`) this route is ordered around.
    """
    raw = limit
    try:
        limit = int(raw)
    except (TypeError, ValueError, OverflowError):
        # `int()` alone leaves the seam's own refusal un-named: `inf` used to
        # escape as OverflowError, which a caller catching ValueError (the
        # documented answer) would miss.
        raise ValueError(f"limit must be a whole number, got {raw!r}") from None
    if isinstance(raw, bool) or limit != raw:
        # A VALUE comparison, not an isinstance check, for everything EXCEPT
        # `bool`: `int()` also floors `Decimal('2.9')` and `np.float32(2.9)`,
        # which are not `float` instances — the silent shrink this refuses.
        # `"5000"` is refused too: reporting the converted 5000 would describe a
        # call that never happened (the same rule as the range message below).
        # `bool` needs the explicit test because it IS an `int` subclass:
        # `int(True) == True` and `int(False) == False`, so the value comparison
        # lets `limit=True` through as a 1-row page and sends `limit=False` to
        # the RANGE message ("got 0"), describing a call nobody made. The same
        # rule is already stated in `webhook_delivery._as_seq`.
        raise ValueError(f"limit must be a whole number, got {raw!r}")
    if not 1 <= limit <= MAX_PAGE:
        # Covers 0 and negatives: AIP-158 would take the default for 0, and this
        # refusal is a marked departure (departure 2 in the `OVERRIDES:` line
        # above `MAX_PAGE`) — do not "restore" it to a default-sized page.
        raise ValueError(
            f"limit must be between 1 and {MAX_PAGE}, got {limit}. "
            "An out-of-domain page size is REFUSED rather than clamped: a "
            "silently clamped page is indistinguishable from a complete one, "
            f"so the caller cannot tell {MAX_PAGE} rows from \"the stream ends "
            "here\". Ask for a page within the bound and continue from the "
            "last seq you received (#8447).")
    from . import event_record

    if not _graph_only and event_record.reads_from_record():
        return _read_after_record(proj, after_seq, types, limit, exclude_types,
                                  _support_lock=_support_lock)
    params: dict = {"after": int(after_seq), "limit": limit}
    if types:
        params["types"] = list(types)
        where = " AND e.type IN $types"
    else:
        where = ""
    if exclude_types:
        params["excluded"] = list(exclude_types)
        where += " AND NOT (e.type IN $excluded)"
    rows = proj.g.query(
        "MATCH (e:GraphEvent) WHERE e.seq > $after" + where + " "
        "RETURN properties(e) ORDER BY e.seq ASC LIMIT $limit",
        params=params,
    ).result_set
    out: list[dict] = []
    seen: set[str] = set()
    for (props,) in rows:
        eid = props.get("event_id")
        if eid and eid in seen:
            continue
        if eid:
            seen.add(eid)
        if "payload" in props and isinstance(props.get("payload"), str):
            try:
                props = dict(props)
                props["payload"] = json.loads(props["payload"])
            except (json.JSONDecodeError, TypeError):
                pass
        out.append(props)
    return out


def _read_after_record(proj, after_seq: int, types: list[str] | None,
                       limit: int, exclude_types: Sequence[str] = (), *,
                       _support_lock: bool = False) -> list[dict]:
    """`read_after`'s ``record_read`` arm — the SAME page, from the record home."""
    from . import event_record

    tenant = event_record.resolve_tenant_for_proj(proj)
    if tenant is None:
        raise RuntimeError(
            "the change feed reads from the RECORD in this mode ("
            f"{event_record.MODE_ENV}={event_record.event_store_mode()}) but no "
            "(org_id, graph_id) tenant is resolvable for this projection — an "
            "empty page would claim the stream ended, which is the silent "
            "subscriber gap #4653/#8447 refuse. Bind a tenant on the SDK "
            "(`_bind_record_tenant`), enter `use_record_tenant`, or declare the "
            "single-tenant env pair (#13094).")
    org_id, graph_id = tenant
    # ⛔ THE COVERAGE GATE (`#15857`). A page served from a record that does not
    # provably hold what the graph holds is the silent subscriber gap: `[]`, a
    # short page, or a permuted one, with no 410 and no error. It runs AFTER the
    # tenant resolves (the gate measures a TENANT's record against a graph) and
    # BEFORE the page is read, so no row reaches a caller an unproven home
    # answered. On a verified tenant it is one dict lookup.
    event_record.require_record_coverage(proj, tenant=tenant)
    conn = event_record.open_record_for_read()
    try:
        return event_record.record_rows(
            conn, org_id=org_id, graph_id=graph_id,
            after_seq=int(after_seq), types=types, limit=limit,
            exclude_types=exclude_types,
            **({"_support_lock": True} if _support_lock else {}))
    finally:
        with contextlib.suppress(Exception):
            conn.close()


#: How many rows `latest_for_node` will RETAIN and scan in Python before
#: reporting that it did not find the node.
#:
#: ⚠️ **IT BOUNDS THE RESULT, NOT THE STORE'S WORK, and the difference is stated
#: because an earlier revision of this comment claimed the opposite.**
#: ``ensure_event_schema`` indexes ``event_id`` and ``seq`` only — there is no
#: index on ``type`` — so the query below plans as *label scan → filter → sort →
#: limit* over the graph's event store. Measured on the deployed engine (FalkorDB
#: graph module 42006). So this is a bounded WINDOW and a bounded payload, not a
#: bounded scan: the cost grows with the store, and the retention sweep
#: (``purge_expired`` / ``purge_overflow``) is what actually caps it. A caller
#: must not treat this read as O(``scan``) work. Making the scan itself cheap
#: needs a ``:GraphEvent(type)`` index, which is a change to the store's schema
#: and therefore NOT this change's decision to make silently.
LATEST_FOR_NODE_SCAN = 1000


def latest_for_node(proj, type_: str, node_id: str, *,
                    scan: int = LATEST_FOR_NODE_SCAN) -> dict | None:
    """The NEWEST event of ``type_`` whose payload names ``node_id``.

    ``read_after`` is a forward cursor: it answers "what happened after X",
    which is the subscriber's question. This answers the OBSERVER's — "when did
    this node's <thing> last change, and what did it change from/to" — for the
    read surfaces that must report a node's last transition without asking a
    client to replay the whole feed. #14592 Phase A's ``…/belief`` is that
    caller: ``ConfidenceChanged`` events already exist and already carry the
    committed ``confidence``/``posterior_alpha``/``posterior_beta``, so the
    transition IS recorded — it simply had no reader.

    ⛔ **THE WINDOW IS REPORTED, NOT HIDDEN.** ``None`` therefore means *"no such
    event in the newest ``scan`` matching events"*, never *"this node never
    changed"*. A caller that renders ``None`` as "never changed" would state
    something this read cannot know, so the scan bound rides the answer
    (``LATEST_FOR_NODE_SCAN``) for the caller to publish alongside it. Events are
    pruned by retention (``purge_expired``) and by the size cap
    (``purge_overflow``), so a bounded window is the honest shape of the store,
    not a shortcut.

    ⚠️ **And the window bounds the RESULT, not the engine's work** — see
    ``LATEST_FOR_NODE_SCAN``. The cost of this read grows with the event store
    (no ``type`` index exists), so it is not a cheap per-request call; the
    caller's own docstring says so rather than implying O(``scan``).

    ``payload`` is stored as a JSON STRING, so the id is matched on the PARSED
    payload — never on a substring match against the text (an id that is a
    prefix of another id, or a value that merely contains the id, would then
    select the wrong row and report another node's transition as this one's).

    A row whose payload will not parse is SKIPPED, not fatal: one malformed row
    cannot be the node's transition (its id is unreadable), and losing the answer
    to it would make one bad write hide every later one.

    Ordering is ``seq DESC``, the store's own total order — the same key
    ``read_after`` pages by — so "newest" cannot depend on wall-clock ``ts``
    ties within one write burst.
    """
    if not isinstance(scan, int) or isinstance(scan, bool) or scan < 1:
        raise ValueError(f"scan must be a positive whole number, got {scan!r}")
    from . import event_record

    if event_record.reads_from_record():
        tenant = event_record.resolve_tenant_for_proj(proj)
        if tenant is None:
            raise RuntimeError(
                "latest_for_node reads from the RECORD in this mode ("
                f"{event_record.MODE_ENV}={event_record.event_store_mode()}) but "
                "no (org_id, graph_id) tenant is resolvable for this projection "
                "— `None` would claim this node never changed, which this read "
                "cannot know (#13094).")
        org_id, graph_id = tenant
        # ⛔ THE COVERAGE GATE (`#15857`): `None` from this read means "no such
        # event in the newest window", which a caller renders as "this node never
        # changed" — a claim only an authoritative home can make. See
        # `_read_after_record` for the ordering rule.
        event_record.require_record_coverage(proj, tenant=tenant)
        conn = event_record.open_record_for_read()
        try:
            return event_record.record_latest_for_node(
                conn, org_id=org_id, graph_id=graph_id, type_=type_,
                node_id=node_id, scan=scan)
        finally:
            with contextlib.suppress(Exception):
                conn.close()
    # `ro_query` (GRAPH.RO_QUERY): this is a READ, and `query` is GRAPH.QUERY —
    # the verb that CREATES the named graph when it does not exist (the rule
    # `cache_eviction.py` states at its own read boundary, and the one the
    # privatisation ratchet holds on an untyped receiver). A reader must not
    # mint the store it was asked to read.
    rows = proj.g.ro_query(
        "MATCH (e:GraphEvent) WHERE e.type = $type "
        "RETURN properties(e) ORDER BY e.seq DESC LIMIT $scan",
        params={"type": type_, "scan": scan},
    ).result_set
    for (props,) in rows:
        if not isinstance(props, dict):
            continue
        payload = props.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (json.JSONDecodeError, TypeError):
                continue
        if not isinstance(payload, dict):
            continue
        if payload.get("id") != node_id:
            continue
        out = dict(props)
        out["payload"] = payload
        return out
    return None


#: The FLOOR of the population the coverage census will WALK (`#15857`).
#:
#: The census is `compare()`, which pairs the two populations row for row, so its
#: cost and its memory are linear in the feed. ⛔ Refusing rather than walking an
#: unbounded population is the fail-closed direction (a tenant that cannot be
#: measured is not served from a home nobody proved) — but the bound must never be
#: BELOW what the product itself calls normal, and that is what this constant was
#: (`#15857` review, P1): it read 250 000 while the store's OWN retention cap is
#: `TORTOISE_EVENT_MAX_PER_TEAM`, default **500 000** (`sdk.py`'s
#: `purge_overflow(proj, max_events=cap)`), so every tenant in the 250k–500k band
#: — the population a change-feed cutover exists FOR — was refused forever, and the
#: remedy the 503 named (`tools/graphevent_cutover.py verify`) inherited the same
#: bound and answered `NO VERDICT`.
#:
#: So the bound is DERIVED (:func:`coverage_max_rows`): the store's declared cap,
#: floored here. ONE number, never two. The memory cost is real and is stated
#: rather than discovered — the census keeps the GRAPH's rows (the RECORD is
#: streamed), so a tenant at the cap is a few hundred MB of transient dicts in ONE
#: worker, once per verdict window (`event_record.COVERAGE_VERIFIED_TTL_SECONDS` for
#: an accepted one, `COVERAGE_TTL_SECONDS` for a refused or `graph_empty` one).
#: That is the price of being able to measure a legal
#: tenant at all; a 503 for a whole permitted population is not a cheaper answer.
COVERAGE_MAX_ROWS_FLOOR = 250_000

#: ⛔ THERE IS NO SECOND CONSTANT HERE ANY MORE. An alias named
#: ``COVERAGE_MAX_ROWS = COVERAGE_MAX_ROWS_FLOOR`` was briefly kept for callers
#: that might still spell the old name; nothing read it, and keeping the
#: ``250_000`` spelling alive is exactly how a bound BELOW the store's own cap can
#: be adopted again (#15857 review, P1). The ONE bound is
#: :func:`coverage_max_rows`, derived from the store's cap.

#: The store's own per-team event cap — the population above which `purge_overflow`
#: trims the graph, i.e. the largest feed the product permits.
_EVENT_CAP_ENV = "TORTOISE_EVENT_MAX_PER_TEAM"
_EVENT_CAP_DEFAULT = 500_000


def coverage_max_rows(env: Mapping[str, str] | None = None) -> int:
    """The census bound: the STORE's own cap, floored at :data:`COVERAGE_MAX_ROWS_FLOOR`.

    ⛔ ONE NUMBER GOVERNS THE BOUND AND THE STORE (`#15857` review, P1). The gate,
    both walks and the operator tool all read this, so a feed the product permits
    is a feed the census can measure — the contradiction that made a legal tenant
    permanently unservable was two numbers that disagreed.

    An unparseable or non-positive value falls back to the default rather than
    answering 0 (a bound of 0 refuses EVERY tenant, which is a worse failure than
    a large walk).
    """
    source = os.environ if env is None else env
    try:
        cap = int(str(source.get(_EVENT_CAP_ENV, _EVENT_CAP_DEFAULT)).strip())
    except (TypeError, ValueError):
        cap = _EVENT_CAP_DEFAULT
    if cap <= 0:
        cap = _EVENT_CAP_DEFAULT
    return max(COVERAGE_MAX_ROWS_FLOOR, cap)


#: ⛔ THE TWO CENSUS READS BELOW SPELL ``graph.ro_query(...)`` DIRECTLY, never
#: through a local alias. `tools/cypher_inventory.py` classifies a `file:line` by
#: the door it is handed (`.query(` / `.ro_query(` / `.execute(`), so a statement
#: passed to an aliased bound method (`door("MATCH …")`) matches no door and is
#: INVISIBLE to the census — a new `:GraphEvent` reader hidden from the inventory
#: that sequences the Cypher→Postgres migration (`#13082`/`#13098`), which is the
#: one population it must not miss. The alias was written for a test-double
#: fallback; the doubles carry `ro_query` the same way a real handle does, so the
#: fallback bought nothing and cost the census its sight.


def graph_event_count(graph) -> int:
    """How many ``:GraphEvent`` nodes this graph holds — ONE aggregate.

    The O(1) half of the coverage gate (`#15857`): a tenant whose graph holds no
    events has nothing to cover, so the gate answers without opening the record at
    all (a fresh tenant, and a post-strip ``record_only`` one — both common, and a
    Postgres round trip each poll for either would be pure cost).

    ⛔ An UNREADABLE count RAISES rather than answering 0. ``0`` is the verdict
    "the graph is empty", and a store that could not be read is not an empty store
    — answering 0 would pass the gate over a graph nobody measured.

    ⛔ ``ro_query``, NOT ``query``: this is a READ, and ``query`` is GRAPH.QUERY —
    the verb that CREATES the named graph when it does not exist. A census must not
    mint the store it was asked to measure.
    """
    rows = graph.ro_query("MATCH (e:GraphEvent) RETURN count(e)").result_set
    if not rows or not rows[0]:
        raise RuntimeError(
            "the :GraphEvent count returned no row — a count that could not be "
            "read is not an empty graph, and the coverage gate must not pass on "
            "it (#15857)")
    return int(rows[0][0] or 0)


def graph_events_for_compare(graph, *, page: int = MAX_PAGE,
                             limit: int | None = None,
                             ) -> tuple[list[dict], int]:
    """The graph's WHOLE ``:GraphEvent`` population, for `event_record.compare()`.

    Returns ``(rows, total)`` where ``total`` is the graph's own aggregate, taken
    first — `compare()` uses it to prove the walk reached the end of the feed
    (``graph_total``), which is the difference between a census and a page.

    ⛔ KEYSET-PAGED BY ``(seq, event_id)``, the same total order the record's own
    readers page by (`event_record.record_journal_rows` says why: ``seq`` is an
    ordering coordinate with a plain index, not a unique key, so two rows can share
    one and an offset page would shift under a concurrent append). Written as
    ``seq > $seq OR (seq = $seq AND event_id > $id)`` rather than a row-value
    comparison, because the row-value form is not in the dialect every supported
    server evaluates.

    ⛔ ``limit`` BOUNDS THE WALK, and exceeding it is a REFUSAL (``ValueError``),
    never a truncated population: a census over part of a feed would certify holes
    it never looked at. :func:`coverage_max_rows` is the bound and the caller names
    the remedy.

    Only the three fields `compare()` decides on are read (``seq``, ``event_id``,
    ``type``) — ``payload`` and ``ts`` are not part of a coverage verdict, and
    shipping them would make the census cost scale with row SIZE as well as count.
    """
    if limit is None:
        limit = coverage_max_rows()
    total = graph_event_count(graph)
    if total > limit:
        raise ValueError(
            f"the :GraphEvent population holds {total} row(s), above the coverage "
            f"census bound of {limit} — refusing rather than measuring part of it. "
            "Run `python -m tools.graphevent_cutover verify` (no request budget) "
            "to census this tenant (#15857)")
    rows: list[dict] = []
    last_seq = -1
    last_id = ""
    while True:
        batch = graph.ro_query(
            "MATCH (e:GraphEvent) "
            "WHERE e.seq > $seq OR (e.seq = $seq AND e.event_id > $id) "
            "RETURN e.seq, e.event_id, e.type "
            "ORDER BY e.seq ASC, e.event_id ASC LIMIT $page",
            params={"seq": last_seq, "id": last_id, "page": int(page)},
        ).result_set
        if not batch:
            return rows, total
        for seq, event_id, type_ in batch:
            rows.append({"seq": seq, "event_id": event_id, "type": type_})
        last_seq = batch[-1][0]
        last_id = batch[-1][1]
        if len(batch) < page:
            return rows, total


def assert_integral_seq(value: Any, *, what: str) -> int:
    """``value`` as an integer `seq`, or a REFUSAL — never a floor (#15857 review).

    ``seq`` is stored as the writer's own number, and a FRACTIONAL one is a
    measured shape in this store (``webhook_delivery`` records a hand-written
    ``3.5``). Anything that COPIES a `seq` between the two homes must refuse such a
    value rather than floor it: ``int(3.5) == 3`` would write the record row at a
    coordinate the graph does not have, permanently — the record is append-only and
    its INSERT is ``ON CONFLICT DO NOTHING``, so re-running with the right value is
    a silent no-op — and it then makes the tenant un-``covered`` forever (a
    fractional `seq` is an ``unorderable`` coordinate to `compare()`), hence
    un-strippable.

    ⛔ The same domain the FEED's own parser accepts (`read_after`/`next_seq`): a
    ``bool`` is refused (it is an ``int`` subclass), an ``int`` is itself, a
    ``float`` only when finite AND integral, a numeric ``str`` that parses as an
    integer; everything else raises.
    """
    if isinstance(value, bool):
        raise ValueError(f"{what}: {value!r} is not a `seq` (a bool is not a coordinate)")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        raise ValueError(f"{what}: {value!r} is a FRACTIONAL `seq` — copying it into "
                         "the record would write the row at a coordinate the graph "
                         "does not have, permanently (append-only, ON CONFLICT DO "
                         "NOTHING), so it is refused rather than floored")
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    raise ValueError(f"{what}: {value!r} is not an integer `seq` — refused rather "
                     "than coerced")



def _delete_graph_events(graph, statement: str, params: dict) -> int:
    """Issue ONE ``:GraphEvent`` delete and answer how many nodes it removed.

    ⛔ THE TREE HAS EXACTLY ONE ``.query(`` SITE FOR A ``:GraphEvent`` DELETE, and
    this is it (`#15857`). It is not ceremony: the privatisation ratchet
    (`tools/sdk_privatise.py --check`) reds on any ADDED untyped ``.query(``
    receiver, and a FalKorDB handle cannot be typed — so a second copy of this
    call in a tool would be a gate failure with no honest way out. Sharing the one
    site makes every caller's delete counted once and measured once.

    Returns the driver's own count, ``0`` when the statement returned no row (a
    batch that landed but reported nothing is not a shortfall this function can
    see; the caller's own verification is what proves the population).
    """
    # §17.1 (#9124): `:GraphEvent` cutover strip is store bookkeeping (the same
    # lane the retention purges declare), so it enters `_graph_metadata_write_scope`
    # instead of arriving at a journal-backed handle undeclared.
    from .projection import _graph_metadata_write_scope
    with _graph_metadata_write_scope("event-store-cutover-strip"):
        rows = graph.query(statement, params=params).result_set
    return int(rows[0][0]) if rows and rows[0][0] is not None else 0


def delete_graph_events(graph, event_ids: Sequence[str], *,
                        batch: int = 10_000) -> int:
    """Delete ``:GraphEvent`` nodes **by `event_id`**, in bounded batches.

    The ONE write door for a cutover strip (`tools/graphevent_cutover.py`, #15857)
    and the same statement shape the retention purges use. It deletes the ids it
    is GIVEN and nothing else:

    * ⛔ NEVER by label. ``MATCH (e:GraphEvent) WITH e LIMIT $batch DETACH DELETE
      e`` deletes whatever the label holds WHEN THE LOOP RUNS, so a row written
      between an operator's approved plan and the first batch — from any process
      still writing this graph — would be deleted although it is in no plan and,
      if its record row has not landed, in no record either: the graph's only
      copy.
    * ``:GraphEventMeta`` IS NEVER TOUCHED (#12894): the statement names
      ``(:GraphEvent)`` only, so the allocator's ``last_seq``/``first_seq`` — the
      watermark every subscriber's cursor is expressed against — is out of its
      reach by construction rather than by a promise.
    * ⛔ NO ``_graph_metadata_write_scope`` HERE. Retention (`purge_expired` /
      `purge_overflow`) is the store's OWN bookkeeping and runs inside that lane;
      a strip is an operator action over a population the census has already
      proved is fully mirrored, and it has been exercised against a real server in
      that shape (the #15857 disposable-tenant proof). Wrapping it here would be a
      different write lane, not a safer one.
    """
    ids = [str(event_id) for event_id in event_ids]
    if not isinstance(batch, int) or isinstance(batch, bool) or batch < 1:
        raise ValueError(f"batch must be a whole number >= 1, got {batch!r}")
    deleted = 0
    for start in range(0, len(ids), batch):
        deleted += _delete_graph_events(
            graph,
            "MATCH (e:GraphEvent) WHERE e.event_id IN $ids "
            "DETACH DELETE e RETURN count(*)",
            {"ids": ids[start:start + batch]})
    return deleted


def _purge_graph_events(proj, selection: str, params: dict) -> int:
    from .shared_state.events import POLL_ONLY_EVENT_TYPES

    # Publish the highest removed ordinary sequence in the same deletion query.
    return _delete_graph_events(
        proj.g,
        selection + " WITH collect(n) AS expired, "
        "max(CASE WHEN n.type IN $passive THEN null ELSE n.seq END) AS removed "
        "OPTIONAL MATCH (m:GraphEventMeta) "
        "WITH m, expired, removed, coalesce(m.scoped_expired_through, m.first_seq, 0) AS prior "
        "FOREACH (meta IN CASE WHEN m IS NULL THEN [] ELSE [m] END | "
        "SET meta.scoped_expired_through = CASE WHEN removed > prior THEN removed ELSE prior END) "
        "WITH expired UNWIND expired AS n DETACH DELETE n RETURN count(*)",
        {**params, "passive": list(POLL_ONLY_EVENT_TYPES)},
    )


def purge_expired(proj, retention_days: int = 30) -> int:
    """Delete :GraphEvent nodes older than `retention_days` (ISO8601 ts cutoff).

    Per-graph = per-org — no org_id filter (plan-review P2). Idempotent.
    Returns the number of deleted nodes.

    ⛔ NO-OP IN ``record_only``, AND THAT IS A P0 GUARD, NOT AN OPTIMISATION
    (#13094 P0 hazard 1). After the strip the graph holds ZERO ``:GraphEvent``
    nodes, so this purge would delete nothing and then call `_refresh_first_seq`,
    whose `min(:GraphEvent.seq)` is NULL on an empty label — which sets
    ``first_seq = last_seq + 1`` and permanently 410s EVERY subscriber cursor
    (`poll_events`' `after_seq < first_seq` guard). The truthful floor after a
    strip is the RECORD's minimum, which `_refresh_first_seq` derives on that
    rung; and there is nothing on the graph to expire in the first place, so
    returning 0 is the honest answer rather than a skipped step.
    """
    from . import event_record

    if event_record.is_record_only():
        # ⛔ THE METADATA STILL CONVERGES (review P1). Returning 0 here is the
        # P0 guard, but it also left the record-derived floor arm below with NO
        # production caller on this rung, so a box that had raised the floor under
        # graph-rung retention kept that stale floor forever. `poll_events` no
        # longer enforces a graph watermark on a record-reading rung (the record is
        # append-only), and this refresh keeps the node truthful for every other
        # reader of it. It cannot storm: the record arm derives the floor from the
        # record's own minimum, never from an empty label.
        _refresh_first_seq(proj)
        return 0
    from datetime import timedelta

    cutoff = (datetime.now(timezone.utc) - timedelta(days=int(retention_days))).isoformat()  # noqa: UP017
    from .projection import _graph_metadata_write_scope
    # §17.1 (#9124): RETENTION is graph metadata — the rows are the store's own
    # bookkeeping, deleted by policy, and a rebuild recreates nothing here because
    # it never replays them (#4664).
    with _graph_metadata_write_scope("event-store-purge"):
        deleted = _purge_graph_events(
            proj, "MATCH (n:GraphEvent) WHERE n.ts < $cutoff WITH n LIMIT 10000",
            {"cutoff": cutoff})
    _refresh_first_seq(proj)
    return deleted


def purge_overflow(proj, max_events: int) -> int:
    """Enforce a per-org size cap: delete the OLDEST events over `max_events`.

    Returns the number of deleted nodes.

    ⛔ NO-OP IN ``record_only`` — the same P0 guard as `purge_expired`, for the
    same reason: the graph has no ``:GraphEvent`` rows to cap, and the read this
    path performs would drive a `_refresh_first_seq` whose empty-label minimum
    is NULL. A size cap on the RECORD is `#13084`/`#9025`'s decision, not this
    change's.
    """
    from . import event_record

    if event_record.is_record_only():
        # The same convergence as `purge_expired`'s arm (review P1): the graph has
        # no rows to cap, but the floor must still follow the record's minimum.
        _refresh_first_seq(proj)
        return 0
    rows = proj.g.query("MATCH (n:GraphEvent) RETURN count(n)").result_set
    total = int(rows[0][0]) if rows and rows[0][0] is not None else 0
    overflow = total - int(max_events)
    if overflow <= 0:
        return 0
    from .projection import _graph_metadata_write_scope
    # §17.1 (#9124): the size-cap purge is the same graph-metadata lane as
    # `purge_expired` above (retention by policy, never replayed by a rebuild).
    with _graph_metadata_write_scope("event-store-purge"):
        deleted = _purge_graph_events(
            proj, "MATCH (n:GraphEvent) WITH n ORDER BY n.seq ASC LIMIT $overflow",
            {"overflow": overflow})
    _refresh_first_seq(proj)
    return deleted


def _refresh_first_seq(proj) -> None:
    """Update the GraphEventMeta first_seq watermark after a purge.

    first_seq = min surviving seq, or last_seq + 1 when the graph is empty
    (every cursor below the next write is then expired). Lets poll_events
    return 410 even when the graph has been fully purged.

    #5379 — the empty-log floor is computed so the addition can neither WRAP
    nor leave the `first_seq` domain ``0 .. MAX_INT64``. This runs after a
    purge, i.e. against the counter as it is ON DISK, which can be one a
    previous build already wrapped to `INT64_MIN` or a hand-written value above
    ``MAX_SEQ``: ``next_seq`` refuses to bump such a counter but does not repair
    it, and a purge does not either. A bare `m.last_seq + 1` at INT64_MAX wrapped
    to `INT64_MIN`, so the floor became NEGATIVE and `poll_events`'s
    `after_seq < first_seq` guard could never fire (no accepted cursor is below
    a negative floor) — a subscriber parked above a truncated stream then read
    `[]` forever instead of getting the truthful 410, which is the #4653 harm
    reached through the watermark rather than through the allocator. The
    overflow is detected by the wrap itself (`m.last_seq + 1 < 0`), NOT by a
    comparison against an INT64_MAX bound — FalkorDB 4.20.x mis-evaluates those
    (see `next_seq`) — and the floor is saturated at ``MAX_INT64``, the top of
    the domain and legitimately ABOVE ``MAX_SEQ`` (§ ``MAX_SEQ``).

    A counter ALREADY below the domain saturates the same way, and the reason is
    the 410 contract itself: ``next_seq`` REFUSES such a counter, so its next
    write is unreachable, and every accepted cursor (every cursor is `>= 1`;
    `after_seq == 0` is the "from the start" sentinel that SKIPS the guard) is
    genuinely expired. Raising the floor to ``0`` — as an earlier draft did —
    left `poll_events`' `after_seq < first_seq` test unable to fire for ANY
    reachable cursor (`1 < 0` is false), so a subscriber parked above the
    truncated stream still read `[]` forever with no 410: the exact #4653 harm
    this change exists to remove, just reached through the already-negative
    branch instead of the wrap branch. Saturation makes both out-of-domain
    inputs produce a floor above every cursor, so both answer 410.
    """
    from . import event_record
    from .projection import _graph_metadata_write_scope

    if event_record.reads_from_record():
        # ⛔ THE FLOOR FOLLOWS THE **READ** HOME (#13094 P0 hazard 1; review P2).
        # It was gated on `record_only`, which left `record_read` exposed: that
        # rung keeps writing the graph, so the purges still run there, and a
        # retention purge that empties the label makes `min(:GraphEvent.seq)`
        # NULL → `first_seq = last_seq + 1` → a FALSE 410 for cursors whose
        # events `read_after` would serve from the RECORD. Whenever the record is
        # the read home, the record's minimum IS the truthful floor. The overflow
        # guard is kept identical: an out-of-domain counter still saturates to
        # MAX_INT64 so both out-of-domain inputs produce a floor above every
        # cursor.
        span = _record_span_for_proj(proj)
        if span is None:
            # No tenant / no DSN: a floor cannot be derived, and RAISING one from
            # an empty graph would be the 410 storm. Leaving the watermark as it
            # is cannot expire a cursor that is not expired, so it is the safe
            # branch — but it is NOT silent, because a floor nobody can derive is
            # a diagnosis an operator needs.
            logger.warning(
                "event_store: cannot re-derive :GraphEventMeta.first_seq in "
                "%s mode — no (org_id, graph_id) tenant or no record "
                "DSN is resolvable, so the floor is left unchanged (#13094)",
                event_record.event_store_mode())
            return
        try:
            with _graph_metadata_write_scope("event-store-purge"):
                proj.g.query(
                    # ⛔ THE GRAPH'S OWN SURVIVING MINIMUM IS THE FIRST CHOICE
                    # (review P1). This arm is reached on `record_read` too, where
                    # the graph is STILL PURGED — so `$mn` alone is wrong in both
                    # directions: with a populated record it would LOWER the floor
                    # under the graph's surviving rows (a silent gap on the
                    # documented rollback), and with an EMPTY record (`min_seq`
                    # None) the coalesce fell through to `last_seq + 1`, raising
                    # the floor above every row the graph holds — a permanent 410
                    # storm after that same rollback. `gmn` (the graph arm's own
                    # population) answers the rollback truthfully, `$mn` covers a
                    # populated record whose minimum predates the surviving graph
                    # rows, and `nxt` stays the both-empty rule.
                    "MATCH (m:GraphEventMeta) "
                    "OPTIONAL MATCH (e:GraphEvent) "
                    "WITH m, min(e.seq) AS gmn, "
                    "CASE WHEN m.last_seq < 0 THEN $max_int64 "
                    "WHEN m.last_seq + 1 < 0 THEN $max_int64 "
                    "ELSE m.last_seq + 1 END AS nxt "
                    "WITH m, coalesce(gmn, $mn, nxt) AS floor "
                    # ⛔ RAISE-ONLY (review P2). The record arm derives from a
                    # home the GRAPH rung will enforce after a documented
                    # rollback, and `record_read` keeps purging the graph — so an
                    # unconditional SET could LOWER the floor to the record's
                    # minimum while the graph's own surviving rows start higher,
                    # and `poll_events` would then serve the gap as "nothing
                    # happened" (#4653/#8447). Nothing on a record rung consults
                    # this node, so lowering buys nothing; the monotone clause is
                    # the same one the rebuild path uses.
                    "SET m.first_seq = CASE WHEN floor < 0 THEN 0 "
                    "WHEN m.first_seq IS NULL OR floor > m.first_seq THEN floor "
                    "ELSE m.first_seq END",
                    params={"max_int64": MAX_INT64,
                            "mn": span.get("min_seq")},
                )
        except Exception:  # noqa: BLE001, RUF100
            pass  # best-effort watermark
        return
    try:
        # §17.1 (#9124): the purge FLOOR is the same graph-metadata lane as the
        # purge that triggers it — it describes the store, not the corpus.
        with _graph_metadata_write_scope("event-store-purge"):
            proj.g.query(
                "MATCH (m:GraphEventMeta) "
                "OPTIONAL MATCH (e:GraphEvent) "
                "WITH m, min(e.seq) AS mn, "
                "CASE WHEN m.last_seq < 0 THEN $max_int64 "
                "WHEN m.last_seq + 1 < 0 THEN $max_int64 "
                "ELSE m.last_seq + 1 END AS nxt "
                "WITH m, coalesce(mn, nxt) AS floor "
                "SET m.first_seq = CASE WHEN floor < 0 THEN 0 ELSE floor END",
                params={"max_int64": MAX_INT64},
            )
    except Exception:  # noqa: BLE001, RUF100
        pass  # best-effort watermark
