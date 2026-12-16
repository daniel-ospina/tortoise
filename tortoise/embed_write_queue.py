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
the affected ROWS simply stay without a vector. Nothing is silently dropped:
the queue increments ``dropped_full`` / ``failed``, invokes the caller's
``on_decline`` and emits a latched repair hint naming the two shipped recovery
tools:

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
import dataclasses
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


def reset_repair_hint() -> None:
    """Clear the latched repair hint (test/reset hook)."""
    with _REPAIR_HINT_LOCK:
        _REPAIR_HINT_LATCH.clear()


def _note_repair_hint(label: str, reason: str) -> None:
    """Log ONE repair hint naming the shipped recovery tools."""
    key = label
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
    """One queued batch of texts waiting for its vectors."""

    texts: tuple[str, ...]
    on_vectors: Callable[[list[list[float]]], None]
    on_decline: Callable[[str], None] | None
    label: str
    enqueued_at: float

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
        item = PendingWriteEmbed(
            texts=incoming, on_vectors=on_vectors, on_decline=on_decline,
            label=label, enqueued_at=time.monotonic())
        try:
            self._ensure_started()
        except Exception as exc:      # thread exhaustion, etc.
            self._record_decline(
                item,
                f"queue_start_failed: {type(exc).__name__}: {exc}",
                count_dropped=True)
            return False
        declined: str | None = None
        with self._cond:
            unstartable = self._stopping or self._closed
            if unstartable or len(self._pending) >= self.max_queue:
                declined = "queue_stopped" if unstartable else "queue_full"
            else:
                self._pending.append(item)
                self._enqueued += 1
                self._cond.notify()
        if declined is not None:
            self._record_decline(item, declined, count_dropped=True)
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
        with self._cond:
            self._closed = True
        if drain:
            self._quietly(lambda: self.wait_for_drain(timeout))
        with self._cond:
            self._stopping = True
            thread = self._thread
            self._cond.notify_all()
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout)
        gone = thread is None or not thread.is_alive()
        if not gone:
            # Keep the live consumer reference: a replacement would be a second
            # consumer on the same deque.
            return False
        abandoned: list[PendingWriteEmbed] = []
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._thread = None
            while self._pending:
                abandoned.append(self._pending.popleft())
        for item in abandoned:
            self._record_decline(
                item, "queue_stopped_before_encode", count_dropped=True)
        return True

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
        from . import embed_seam
        return embed_seam.encode_texts(list(texts))

    def _drain_item(self, item: PendingWriteEmbed) -> None:
        try:
            rows = self._embed(item.texts)
        except BaseException as exc:
            reason = f"encode raised {type(exc).__name__}: {exc}"
            self._record_decline(item, reason, error=True)
            return
        if rows is None:
            self._record_decline(
                item, "encode declined (embedder unavailable or backing cold)",
                error=True)
            return
        if len(rows) != len(item.texts):
            self._record_decline(
                item,
                f"encode returned {len(rows)} row(s) for "
                f"{len(item.texts)} text(s)", error=True)
            return
        try:
            item.on_vectors([list(row) for row in rows])
        except BaseException as exc:
            self._record_decline(
                item,
                f"on_vectors raised {type(exc).__name__}: {exc}",
                error=True)
            return
        with self._cond:
            self._completed += 1

    def _record_decline(self, item: PendingWriteEmbed, reason: str, *,
                        error: bool = False,
                        count_dropped: bool = False) -> None:
        with self._cond:
            if error:
                self._failed += 1
            elif count_dropped:
                self._dropped_full += 1
            self._last_error = reason[:400]
        self._run_decline(item, reason)

    def _run_decline(self, item: PendingWriteEmbed, reason: str) -> None:
        _note_repair_hint(item.label, reason)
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
            # the parent's threads do not exist here.
            self._cond = threading.Condition()
            self._cond_pid = os.getpid()
            self._pending = collections.deque()
            self._inflight = None
            self._thread = None
            self._stopping = False
            self._closed = False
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
                             vector: Sequence[float]) -> None:
    """Write a deferred derived vector onto a ``:Subject`` or ``:Object`` node.

    The only deferred write this module performs. It goes through the canonical
    :func:`tortoise.vector_write.set_embedding_clause` builder with the
    in-query ``#4524`` clear guard so an embedded-engine ``vecf32`` overwrite
    cannot silently discard the new value. Any other label is REFUSED — a
    deferred vector may not land on a label this seam's declaration does not
    name.
    """
    if not vector:
        return
    from .vector_write import clear_then_set_prefix, set_embedding_clause

    emb = [float(x) for x in vector]
    params = {"key": key_value, "emb": emb}
    if label == "Subject":
        store.query(
            "MATCH (n:Subject {id: $key}) "
            + clear_then_set_prefix("n", "$emb")
            + "SET " + set_embedding_clause("n", "$emb"),
            params=params)
        return
    if label == "Object":
        store.query(
            "MATCH (n:Object {id: $key}) "
            + clear_then_set_prefix("n", "$emb")
            + "SET " + set_embedding_clause("n", "$emb"),
            params=params)
        return
    raise ValueError(
        f"apply_deferred_embedding refuses label {label!r}: only Subject/Object "
        f"are declared (#16529)")
