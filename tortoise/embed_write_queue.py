"""#16529 — bounded background WRITE-embedding queue (D1 Option A Slice 2).

WHAT THIS IS. A single daemon consumer over a bounded in-memory FIFO of
:class:`PendingWriteEmbed` items. Each item carries a batch of texts, an
``on_vectors`` callback and an optional ``on_decline`` callback. The worker
drains one item at a time through :func:`tortoise.embed_seam.encode_texts`, so
every item inherits the Slice-1 (#16528) write-lane guarantees:

* queries preempt queued write chunks;
* chunks are bounded by ``TORTOISE_EMBED_WRITE_CHUNK_SIZE``;
* the host-overload yield applies only to the write lane;
* ``TORTOISE_EMBED_WRITE_BACKING=external`` (and an independent ``worker``)
  serves the encode off the shared query collector;
* a dead backing fails closed (#7795) and an armed refusal is surfaced (#5275).

⛔ THE QUEUE IS NOT A STORE. It is in-memory coordination only. If a process
dies — or the queue refuses an item, the backing fails, or a callback raises —
the affected ROWS simply stay without a vector; a dead process cannot log
anything. Nothing is silently dropped while the process runs:
the queue increments ``dropped_full`` / ``failed`` and invokes the caller's
``on_decline``. An ACCEPTED item that later fails, or is dropped by a
stopped/timed-out shutdown, also emits a latched repair hint; a SUBMIT-time
decline does NOT (the caller answers it with a synchronous encode, so the row
is embedded — runbook §4.1.1e). The two shipped recovery tools are:

* ``tools/record_vector_backfill.py`` — the record's derived embedding columns;
* ``graph-scripts/backfill_embeddings.py`` — graph nodes whose ``embedding``
  is null.

Those tools are the recovery path; the queue never claims durability for its
items and has no replay of its own.

The module's write is :func:`apply_deferred_embedding`, which lands a deferred
vector on a derived ``:Subject`` / ``:Object`` node through the canonical
:func:`tortoise.vector_write.set_embedding_clause` seam (with the in-query
``#4524`` clear guard). It is declared in
``tortoise/embed_writer_register.py`` and refuses any other label.
"""
from __future__ import annotations

import atexit
import collections
import contextlib
import contextvars
import dataclasses
import itertools
import logging
import os
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

LOGGER = logging.getLogger(__name__)

DEFAULT_QUEUE_MAX = 1024
DEFAULT_DRAIN_S = 5.0
IDLE_WAIT_S = 0.5

#: One warning per label per reason so a sustained outage does not flood the
#: process output; reset by :func:`reset_repair_hint` (and by
#: ``embed_seam.reset_seam``).
_REPAIR_HINT_LATCH: set[str] = set()
_REPAIR_HINT_LOCK = threading.Lock()
_FORK_LOCK = threading.Lock()


#: Bounded state for the deferred-write freshness guard (#16529):
#:
#: * `_WRITE_GEN` is keyed by `(label, key)` and holds
#:   ``[current_generation, outstanding_refs, last_completed, pending_tokens]``
#:   (#17955). A claim appends its token to ``pending_tokens`` and takes a
#:   reference; :func:`release_deferred_generation` removes it and drops the
#:   entry at zero pending claims, so the map is bounded by the number of
#:   OUTSTANDING writes (bounded by the queue size), never by the universe of
#:   nodes a long-lived server has written. ``failed=True`` removes a claim
#:   whose row write rolled back before commit, restoring the prior
#:   authoritative token (``max(last_completed, pending[-1])``); a normal
#:   release keeps a completed newer token authoritative while older work is
#:   still pending. Evicting by cap was wrong: an evicted key read generation 0,
#:   so an older deferred item matched it and overwrote a newer fallback vector.
#: * the write locks are a FIXED striped table, not one lock per key: a
#:   per-key dict would itself grow without bound. 64 stripes keep unrelated
#:   entities from stalling each other in practice with a constant footprint.
_KEY_LOCK_STRIPES = 64


def _fresh_key_locks() -> list[Any]:
    # RLock: a fold holds its key guard across claim + clear + MERGE + enqueue
    # and the sync-fallback `apply_deferred_embedding` call re-enters it on the
    # same thread.
    return [threading.RLock() for _ in range(_KEY_LOCK_STRIPES)]


def _reset_locks_after_fork() -> None:
    """Replace inherited module locks in a forked child (may be held elsewhere)."""
    global _REPAIR_HINT_LOCK, _FORK_LOCK, _WRITE_GEN_LOCK, _KEY_LOCKS
    global _GEN_SEQ
    _REPAIR_HINT_LOCK = threading.Lock()
    _FORK_LOCK = threading.Lock()
    _WRITE_GEN_LOCK = threading.Lock()
    _KEY_LOCKS = _fresh_key_locks()
    _GEN_SEQ = itertools.count(1)
    _WRITE_GEN.clear()


if hasattr(os, "register_at_fork"):        # pragma: no branch - platform
    os.register_at_fork(after_in_child=_reset_locks_after_fork)

_WRITE_GEN_LOCK = threading.Lock()
_WRITE_GEN: dict[tuple[str, str], list[int]] = {}
_KEY_LOCKS: list[Any] = _fresh_key_locks()
#: Globally unique write tokens (never reused when an entry is dropped):
#: deleting an entry at zero refs must not let a later claim alias an older
#: token and be mistaken for the newest write.
_GEN_SEQ = itertools.count(1)


def _key_lock(key: tuple[str, str]) -> Any:
    return _KEY_LOCKS[hash(key) % len(_KEY_LOCKS)]


def key_guard(label: str, key_value: str) -> Any:
    """The per-key lock a fold holds across claim + clear + MERGE + enqueue.

    Serializes concurrent folds for the SAME node so their text writes, clears
    and token claims are one ordered critical section; the worker landing
    takes the same lock, so a landing either completes before the next fold's
    clear or sees the newer token and skips (#16529). Re-entrant: the same
    thread's `deferred_generation` / sync-fallback `apply_deferred_embedding`
    re-take it.
    """
    return _key_lock((label, key_value))


def _current_generation_unlocked(entry: list[Any] | None) -> int | None:
    """Latest authoritative token in a ``[current, refs, completed, pending]`` entry."""
    if entry is None:
        return None
    pending = entry[3]
    completed = entry[2]
    newest_pending = pending[-1] if pending else None
    if completed is None:
        return newest_pending
    if newest_pending is None:
        return completed
    return max(completed, newest_pending)


def is_current_generation(label: str, key_value: str,
                          generation: int | None) -> bool:
    """Whether ``generation`` is still the key's latest claimed write token.

    Used by deferred landers (the #17955 record-column path) that check
    freshness under :func:`key_guard` before writing, mirroring
    :func:`apply_deferred_embedding`'s process-local ordering guard.
    """
    if generation is None:
        return True
    with _WRITE_GEN_LOCK:
        current = _current_generation_unlocked(
            _WRITE_GEN.get((label, key_value)))
    return current is not None and generation == current


def current_deferred_generation(label: str, key_value: str) -> int | None:
    """The latest authoritative token for a key, or ``None`` (#17955)."""
    with _WRITE_GEN_LOCK:
        return _current_generation_unlocked(
            _WRITE_GEN.get((label, key_value)))


def deferred_generation(label: str, key_value: str) -> int:
    """Claim the next write token for one node (call BEFORE clear/MERGE).

    The token is globally unique and becomes this key's latest token under the
    SAME per-key lock :func:`apply_deferred_embedding` holds across its
    check+write, so a newer write's claim serializes against an older landing:
    the older landing sees a mismatched token and skips instead of overwriting
    the newer write with a stale vector. Callers must claim BEFORE their
    clear/MERGE (not after) so an older landing cannot slip between the two.

    Takes one reference on the key's entry; the matching
    :func:`release_deferred_generation` MUST run when the item lands, is
    declined, or the synchronous write completes, or the entry would outlive it.
    """
    key = (label, key_value)
    with _key_lock(key), _WRITE_GEN_LOCK:
        entry = _WRITE_GEN.get(key)
        if entry is None:
            # [current, refs, last_completed, pending_tokens]
            entry = [0, 0, None, []]
            _WRITE_GEN[key] = entry
        token = next(_GEN_SEQ)
        entry[1] += 1
        entry[3].append(token)
        entry[0] = _current_generation_unlocked(entry) or 0
        return token


def release_deferred_generation(
        label: str, key_value: str, *,
        generation: int | None = None, failed: bool = False) -> None:
    """Drop one outstanding deferred item's reference to a key's generation.

    ``generation`` names the claim being released (preferred so concurrent
    claims cannot release someone else's token). ``failed=True`` means that
    claim's row write FAILED/rolled back before commit, so the key's prior
    authoritative token is restored rather than leaving the failed newer token
    permanently newest (which would silently strand an older committed
    deferred vector). A normal release retains the released token as the
    latest completed marker while an older claim is still outstanding.
    """
    key = (label, key_value)
    with _WRITE_GEN_LOCK:
        entry = _WRITE_GEN.get(key)
        if entry is None:
            return
        pending = entry[3]
        released_token = generation
        if generation is not None:
            if generation in pending:
                pending.remove(generation)
        elif pending:
            released_token = pending.pop()
        if released_token is not None and not failed:
            completed = entry[2]
            if completed is None or released_token > completed:
                entry[2] = released_token
        entry[1] = len(pending)
        if not pending:
            del _WRITE_GEN[key]
            return
        entry[0] = _current_generation_unlocked(entry) or 0


def reset_repair_hint() -> None:
    """Clear the latched repair hint (test/reset hook)."""
    with _REPAIR_HINT_LOCK:
        _REPAIR_HINT_LATCH.clear()


def note_repair_hint(label: str, reason: str, *,
                     hint_key: str | None = None) -> None:
    """Public entry point for a caller-side deferred-encode failure hint.

    A fold that declines the queue (or whose synchronous fallback fails) has
    still left a row without a vector; reuse the queue's own latched wording
    so the repair tools are named once rather than duplicated in the fold.
    """
    _note_repair_hint(label, reason, hint_key=hint_key)


def _note_repair_hint(label: str, reason: str, *,
                      hint_key: str | None = None) -> None:
    """Log ONE repair hint per (label, failure category) naming the tools."""
    key = f"{label}:{hint_key or reason}"
    with _REPAIR_HINT_LOCK:
        if key in _REPAIR_HINT_LATCH:
            return
        _REPAIR_HINT_LATCH.add(key)
    LOGGER.warning(
        "embed_write_queue: %s write-embedding item declined (%s). The affected "
        "row(s) remain without a vector; the queue is not a store. Recover with "
        "tools/record_vector_backfill.py (record rows) or "
        "graph-scripts/backfill_embeddings.py (graph nodes) (#16529).",
        label, reason)


@dataclasses.dataclass(frozen=True)
class PendingWriteEmbed:
    """One queued batch of texts waiting for its vectors.

    ``context`` is a snapshot of the SUBMITTER's ``contextvars.Context``. The
    worker runs ``on_vectors`` inside it, so the deferred write inherits the
    fold's ambient carriers — the §17.1 ``_CACHE_WRITE_AUTHORIZED`` lane AND
    the record tenant ContextVar (``record_writer.use_record_tenant``) the
    #13610 mirror gate resolves through. A fresh worker thread has no
    ContextVar state of its own, so without the snapshot the gate would answer
    "no tenant" and keep the graph mirror even after coverage retired it
    (#16529 review).
    """

    texts: tuple[str, ...]
    on_vectors: Callable[[list[list[float]]], None]
    on_decline: Callable[[str], None] | None
    label: str
    enqueued_at: float
    context: contextvars.Context | None = None

    def age_seconds(self, *, now: float | None = None) -> float:
        return max(0.0, (time.monotonic() if now is None else now)
                   - self.enqueued_at)


class WriteEmbedQueue:
    """One bounded FIFO and one daemon thread draining it through the seam.

    Fork-safe: the :class:`threading.Condition` records the pid that created
    it, and every entry point checks that pid BEFORE taking the lock, so a
    forked child replaces an inherited (possibly locked) condition instead of
    blocking on it.
    """

    def __init__(self, *, max_queue: int = DEFAULT_QUEUE_MAX,
                 name: str = "tortoise-embed-write-worker",
                 embed_fn: Callable[[Sequence[str]], list[list[float]] | None]
                 | None = None) -> None:
        self.max_queue = max(1, int(max_queue))
        self._name = name
        self._embed_fn = embed_fn
        self._cond = threading.Condition()
        self._cond_pid = os.getpid()
        self._pending: collections.deque[PendingWriteEmbed] = collections.deque()
        self._inflight: PendingWriteEmbed | None = None
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._closed = False
        self._drain_requested = True
        self._atexit_installed = False
        self._enqueued = 0
        self._completed = 0
        self._dropped_full = 0
        self._failed = 0
        self._last_error: str | None = None

    # ── the write side ─────────────────────────────────────────────────────

    def submit(self, texts: Sequence[str], *,
               on_vectors: Callable[[list[list[float]]], None],
               on_decline: Callable[[str], None] | None = None,
               label: str = "write") -> bool:
        """Queue one batch. ``True`` accepted, ``False`` declined (never silent)."""
        incoming = tuple(str(t) for t in texts)
        if not incoming:
            # Nothing to encode: hand the caller an empty aligned result.
            try:
                on_vectors([])
            except Exception:
                return False
            return True
        try:
            context = contextvars.copy_context()
        except Exception:
            context = None
        item = PendingWriteEmbed(
            texts=incoming, on_vectors=on_vectors, on_decline=on_decline,
            label=label, enqueued_at=time.monotonic(), context=context)
        try:
            self._ensure_started()
        except Exception as exc:      # thread exhaustion, etc.
            self._record_decline(
                item,
                f"queue_start_failed: {type(exc).__name__}: {exc}",
                error=True, hint_key="queue_start_failed", hint=False,
                public_reason=(
                    f"queue_start_failed: {type(exc).__name__}"))
            return False
        declined: str | None = None
        unstartable = False
        with self._cond:
            unstartable = self._stopping or self._closed
            if unstartable or len(self._pending) >= self.max_queue:
                declined = "queue_stopped" if unstartable else "queue_full"
            else:
                self._pending.append(item)
                self._enqueued += 1
                self._cond.notify()
        if declined is not None:
            # A SUBMIT-time decline is answered by the caller (the derived
            # folds fall back to a synchronous encode), so it must NOT emit the
            # "remain without a vector" repair hint — the row is embedded
            # (runbook §4.1.1e). Only an ACCEPTED item that later fails or is
            # abandoned is genuinely vectorless.
            self._record_decline(item, declined, error=unstartable,
                                 count_dropped=not unstartable,
                                 hint_key=declined, hint=False)
            return False
        return True

    # ── the read side ──────────────────────────────────────────────────────

    def stats(self) -> dict[str, Any]:
        """A consistent snapshot for ``seam_status`` / ``/health``."""
        self._ensure_not_inherited()
        with self._cond:
            return {
                "max_size": self.max_queue,
                "queued": len(self._pending),
                "in_flight": 1 if self._inflight is not None else 0,
                "enqueued": self._enqueued,
                "completed": self._completed,
                "dropped_full": self._dropped_full,
                "failed": self._failed,
                "oldest_pending_s": self._oldest_pending_locked(),
                "last_error": self._last_error,
            }

    def oldest_pending_s(self) -> float | None:
        self._ensure_not_inherited()
        with self._cond:
            return self._oldest_pending_locked()

    def wait_for_drain(self, timeout: float | None = None) -> bool:
        """Wait until the queue is empty AND no item is in flight.

        Legitimate callers only: :meth:`stop` (and its atexit hook), an
        operator shutdown, and tests. A read path must never wait here.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            self._ensure_not_inherited()
            with self._cond:
                if not self._pending and self._inflight is None:
                    return True
                remaining = (IDLE_WAIT_S if deadline is None
                             else deadline - time.monotonic())
                if remaining <= 0:
                    return False
                self._cond.wait(min(IDLE_WAIT_S, remaining))

    # ── lifecycle ──────────────────────────────────────────────────────────

    def start(self) -> None:
        self._ensure_started()

    def stop(self, *, drain: bool = True,
             timeout: float = DEFAULT_DRAIN_S) -> bool:
        """Stop the consumer, optionally draining first. Returns consumer-gone."""
        self._ensure_not_inherited()
        deadline = time.monotonic() + timeout
        with self._cond:
            self._closed = True
            self._drain_requested = drain
        if drain:
            self._quietly(
                lambda: self.wait_for_drain(max(0.0, deadline - time.monotonic())))
        with self._cond:
            self._stopping = True
            thread = self._thread
            self._cond.notify_all()
        remaining = max(0.0, deadline - time.monotonic())
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(remaining)
        gone = thread is None or not thread.is_alive()
        abandoned: list[PendingWriteEmbed] = []
        inflight_timed_out: PendingWriteEmbed | None = None
        with self._cond:
            if gone:
                self._thread = None
                if self._inflight is not None:
                    # The consumer died with an item in flight: it never
                    # reached ``on_vectors`` and is genuinely abandoned.
                    abandoned.append(self._inflight)
                    self._inflight = None
            elif self._inflight is not None:
                # The consumer is still alive (bounded drain timed out). It may
                # still finish the item, so do not double-decline it, but a
                # process exiting now would lose it silently — say so once.
                inflight_timed_out = self._inflight
            while self._pending:
                abandoned.append(self._pending.popleft())
        # A timed-out drain or a non-draining stop never loses items silently:
        # every ACCEPTED item we did not encode is declined AND emits the
        # repair hint (the row genuinely remains vectorless).
        for item in abandoned:
            self._record_decline(
                item, "queue_stopped_before_encode", error=True,
                hint_key="queue_stopped_before_encode")
        if inflight_timed_out is not None:
            _note_repair_hint(
                inflight_timed_out.label,
                "shutdown timed out while an item was in flight — if the "
                "process exits before it lands the row remains without a vector",
                hint_key="queue_stop_timed_out_inflight")
        # A live consumer must keep its reference: a replacement would be a
        # second consumer on the same deque.
        return gone

    def _ensure_started(self) -> None:
        self._ensure_not_inherited()
        while True:
            cond = self._cond
            with cond:
                if cond is not self._cond:
                    continue
                if self._closed:
                    return
                if self._thread is not None and self._thread.is_alive():
                    return
                self._thread = None
                self._stopping = False
                thread = threading.Thread(target=self._run, name=self._name,
                                          daemon=True)
                thread.start()
                self._thread = thread
                if not self._atexit_installed:
                    self._atexit_installed = True
                    self._quietly(
                        lambda: atexit.register(_drain_at_exit, self))
                return

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._stopping:
                    self._cond.wait(IDLE_WAIT_S)
                if not self._pending:
                    if self._stopping:
                        return
                    continue
                if self._stopping and not self._drain_requested:
                    return
                item = self._pending.popleft()
                self._inflight = item
                self._cond.notify_all()
            self._drain_item(item)
            with self._cond:
                self._inflight = None
                self._cond.notify_all()

    # ── one item ───────────────────────────────────────────────────────────

    def _embed(self, texts: Sequence[str]) -> list[list[float]] | None:
        if self._embed_fn is not None:
            return self._embed_fn(texts)
        # Route through embeddings' shared truncation/metering/armed-refusal
        # contract (compute_embeddings' body) rather than raw encode_texts.
        from . import embeddings
        return embeddings.encode_deferred_texts(list(texts))

    def _drain_item(self, item: PendingWriteEmbed) -> None:
        try:
            rows = self._embed(item.texts)
        except BaseException as exc:
            reason = f"encode raised {type(exc).__name__}: {exc}"
            # `last_error` is published on the UNAUTHENTICATED `/health` (via
            # `write_lane.async_queue.last_error`): keep raw exception text in
            # the log/decline reason, publish the exception TYPE only.
            self._record_decline(item, reason, error=True,
                                 hint_key="encode_raised",
                                 public_reason=(
                                     f"encode raised {type(exc).__name__}"))
            return
        if rows is None:
            self._record_decline(
                item, "encode declined (embedder unavailable or backing cold)",
                error=True, hint_key="encode_declined")
            return
        try:
            row_count = len(rows)
            normalised = [list(row) for row in rows]
        except BaseException as exc:
            self._record_decline(
                item,
                f"encode result could not be normalised: "
                f"{type(exc).__name__}: {exc}",
                error=True, hint_key="encode_result_fault",
                public_reason=(
                    "encode result could not be normalised: "
                    f"{type(exc).__name__}"))
            return
        if row_count != len(item.texts):
            self._record_decline(
                item,
                f"encode returned {row_count} row(s) for "
                f"{len(item.texts)} text(s)", error=True,
                hint_key="encode_row_count")
            return
        if any(not row for row in normalised):
            self._record_decline(
                item, "encode returned an EMPTY vector row", error=True,
                hint_key="encode_empty_vector")
            return
        try:
            if item.context is not None:
                item.context.run(item.on_vectors, normalised)
            else:
                item.on_vectors(normalised)
        except BaseException as exc:
            self._record_decline(
                item,
                f"on_vectors raised {type(exc).__name__}: {exc}",
                error=True, hint_key="callback_failed",
                public_reason=(
                    f"on_vectors raised {type(exc).__name__}"))
            return
        with self._cond:
            self._completed += 1

    def _record_decline(self, item: PendingWriteEmbed, reason: str, *,
                        error: bool = False,
                        count_dropped: bool = False,
                        hint_key: str | None = None,
                        hint: bool = True,
                        public_reason: str | None = None) -> None:
        with self._cond:
            if error:
                self._failed += 1
            elif count_dropped:
                self._dropped_full += 1
            self._last_error = (public_reason or reason)[:400]
        # ⛔ NOT `_note_vectorless_write` / `_note_embed_skip`: those channels
        # are documented as single-writer (`embeddings.encode_for_row`'s BOUNDED
        # decline only, with an `await_write_ready_reason` value) and explicitly
        # exclude a post-bound refusal (wrong-width store, encoder raised). A
        # queue decline is reported by this queue's own telemetry (`failed` /
        # `dropped_full` / `last_error` on /health); the latched repair hint is
        # emitted only when `hint=True` (accepted items that fail or are
        # abandoned, never a submit-time decline the fold answers with sync).
        self._run_decline(item, reason, hint=hint, hint_key=hint_key)

    def _run_decline(self, item: PendingWriteEmbed, reason: str, *,
                     hint: bool = True, hint_key: str | None = None) -> None:
        if hint:
            _note_repair_hint(item.label, reason, hint_key=hint_key)
        if item.on_decline is not None:
            try:
                item.on_decline(reason)
            except Exception:
                LOGGER.exception(
                    "embed_write_queue: on_decline callback raised for %s",
                    item.label)

    # ── fork safety ────────────────────────────────────────────────────────

    def _ensure_not_inherited(self) -> None:
        while True:
            if self._cond_pid == os.getpid():
                return
            cond = self._cond
            if cond is not self._cond or self._cond_pid == os.getpid():
                continue
            # The child owns a fresh condition, empty queue and zeroed counters:
            # the parent's threads do not exist here. `_FORK_LOCK` serialises
            # two threads of a freshly forked child; it is itself re-created in
            # the child by `_reset_locks_after_fork` so it cannot be inherited
            # held.
            with _FORK_LOCK:
                if self._cond_pid == os.getpid():
                    return
                self._cond = threading.Condition()
                self._cond_pid = os.getpid()
                self._pending = collections.deque()
                self._inflight = None
                self._thread = None
                self._stopping = False
                self._closed = False
                self._drain_requested = True
                self._atexit_installed = False
                self._enqueued = 0
                self._completed = 0
                self._dropped_full = 0
                self._failed = 0
                self._last_error = None
                return

    def _oldest_pending_locked(self) -> float | None:
        head = self._pending[0] if self._pending else self._inflight
        if head is None:
            return None
        return round(head.age_seconds(), 3)

    @staticmethod
    def _quietly(fn: Callable[[], Any]) -> None:
        with contextlib.suppress(Exception):
            fn()


def _drain_at_exit(instance: WriteEmbedQueue) -> None:
    instance._quietly(lambda: instance.stop(drain=True, timeout=DEFAULT_DRAIN_S))


def apply_deferred_embedding(store: Any, *, label: str, key_value: str,
                             vector: Sequence[float],
                             generation: int | None = None,
                             scope_reason: str | None = None) -> bool:
    """Write a deferred derived vector onto a ``:Subject`` or ``:Object`` node.

    The only deferred write this module performs. It goes through the canonical
    :func:`tortoise.vector_write.set_embedding_clause` builder with the
    in-query ``#4524`` clear guard so an embedded-engine ``vecf32`` overwrite
    cannot silently discard the new value. Any other label is REFUSED — a
    deferred vector may not land on a label this seam's declaration does not
    name.

    Runs inside ``_live_write_scope(scope_reason)`` on the worker thread: the
    ContextVar the §17.1 handle guard reads is thread-local, so a deferred write
    declares its own lane rather than arriving unauthorized at ``proj.g``.

    FRESHNESS: ``generation`` is the unique token :func:`deferred_generation`
    returned when this write was claimed (BEFORE its clear/MERGE). The claim
    replaced the key's latest token under the same per-key lock held here across
    the check+write, so any newer write (deferred or synchronous, which both
    claim a token) makes an older landing observe a mismatch and SKIP the
    overwrite (returns False). The guard is process-local; cross-process writes
    are not ordered by it. Returns True when the write ran.
    """
    if not vector or not list(vector):
        raise ValueError(
            f"apply_deferred_embedding refuses an empty vector for {label} "
            f"({key_value})")
    from .projection import _live_write_scope
    from .projection.entities import _derived_mirror_required
    from .vector_write import (
        _embedding_door,
        clear_then_set_prefix,
        set_embedding_clause,
    )

    emb = [float(x) for x in vector]
    key = (label, key_value)
    if label == "Subject":
        # #13610: a deferred item enqueued while the graph copy was required
        # must not re-create the vector after coverage verification retired it.
        if not _derived_mirror_required("subject"):
            return False
        cypher = ("MATCH (n:Subject {id: $key}) "
                  + clear_then_set_prefix("n", "$emb")
                  + "SET " + set_embedding_clause("n", "$emb")
                  + " RETURN count(n) AS landed")
    elif label == "Object":
        if not _derived_mirror_required("object"):
            return False
        cypher = ("MATCH (n:Object {id: $key}) "
                  + clear_then_set_prefix("n", "$emb")
                  + "SET " + set_embedding_clause("n", "$emb")
                  + " RETURN count(n) AS landed")
    else:
        raise ValueError(
            f"apply_deferred_embedding refuses label {label!r}: only "
            f"Subject/Object are declared (#16529)")
    params: dict[str, Any] = {"key": key_value, "emb": emb}
    with _key_lock(key):
        if generation is not None:
            with _WRITE_GEN_LOCK:
                entry = _WRITE_GEN.get(key)
                current = entry[0] if entry is not None else None
            if current is None or generation != current:
                return False
        with _live_write_scope(scope_reason or "embed-write-queue"):
            result = _embedding_door(store, cypher, params)
        landed = 0
        rows = getattr(result, "result_set", None) or ()
        try:
            if rows and rows[0]:
                landed = int(rows[0][0] or 0)
        except Exception:
            landed = 0
        if landed <= 0:
            raise RuntimeError(
                f"apply_deferred_embedding landed on 0 {label} node(s) for "
                f"{key_value!r} — the deferred vector was NOT written (#16529)")
        return True
