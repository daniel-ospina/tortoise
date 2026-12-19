"""Zero-timer async embed coalescing for retain/ingest fan-out (#14186).

Hindsight v1.3.3 delta (``embedding_coalescer.py``, commit ``8c67c156b``):
concurrent callers park on one shared pending list, and the dispatcher hands
each backend request whatever has accumulated. Nothing waits on a batch timer —
a caller that arrives while a backend slot is free is dispatched after a single
event-loop tick (``asyncio.sleep(0)``) — so a lone interactive caller adds no
timer latency while a fan-out of N naturally forms batches up to
:data:`DEFAULT_MAX_BATCH_SIZE` (64). At most :data:`MAX_CONCURRENT_REQUESTS`
(4) backend requests are in flight so background ingest cannot saturate the
executor.

The synchronous seam collector (:class:`tortoise.embed_seam._Collector`) stays
the query/write path; this module is the async layer for retain/ingest callers
already running on an event loop.
"""

from __future__ import annotations

import asyncio
import inspect
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

__all__ = [
    "DEFAULT_MAX_BATCH_SIZE",
    "MAX_CONCURRENT_REQUESTS",
    "CoalescerStats",
    "CoalescingEmbedder",
    "EmbeddingsBackend",
    "SeamTextsBackend",
    "resolve_max_batch_size",
]

#: How many backend requests may be in flight at once. Extra slots only matter
#: once more than one batch worth of text is pending; each slot also occupies a
#: thread of the default executor, so this stays small.
MAX_CONCURRENT_REQUESTS = 4

#: Fallback per-request batch size when a backend publishes no ``batch_size``.
DEFAULT_MAX_BATCH_SIZE = 64


class EmbeddingsBackend(Protocol):
    """Minimal async backend contract; ``batch_size`` and ``dimension`` are optional."""

    async def encode(self, texts: list[str]) -> list[list[float]]: ...


@dataclass
class _Waiter:
    """One caller's texts and the future its embeddings are delivered to."""

    texts: list[str]
    future: asyncio.Future[list[list[float]]]


@dataclass
class CoalescerStats:
    """Running totals of what the coalescer actually sent (no per-request log)."""

    texts: int = 0
    requests: int = 0
    largest_request: int = 0

    def record(self, batch_texts: int) -> None:
        self.texts += batch_texts
        self.requests += 1
        self.largest_request = max(self.largest_request, batch_texts)

    def describe(self) -> str:
        if not self.requests:
            return "Embeddings: no texts embedded"
        return (
            f"Embeddings: {self.texts} texts in {self.requests} backend request(s) "
            f"(avg {self.texts / self.requests:.1f}, max {self.largest_request} "
            "texts per request)"
        )


def resolve_max_batch_size(embeddings_backend: Any, slots: int = 1) -> int:
    """Size one hand-off so the slots together fill the backend, and no more.

    A backend that publishes ``batch_size`` already splits oversized lists and
    issues its own concurrent requests, so divide that capacity across the
    coalescer's slots instead of multiplying them. A backend that does its own
    internal batching publishes none and gets :data:`DEFAULT_MAX_BATCH_SIZE`.
    """
    backend_batch_size = getattr(embeddings_backend, "batch_size", None)
    if (
        not isinstance(backend_batch_size, int)
        or isinstance(backend_batch_size, bool)
        or backend_batch_size <= 0
    ):
        return DEFAULT_MAX_BATCH_SIZE
    slot_count = slots if isinstance(slots, int) and slots > 0 else 1
    return max(1, backend_batch_size // slot_count)


class CoalescingEmbedder:
    """Merge concurrent async embed calls into bounded, zero-timer batches."""

    def __init__(
        self,
        backend: EmbeddingsBackend | Any,
        *,
        max_batch_size: int | None = None,
        max_concurrent_requests: int = MAX_CONCURRENT_REQUESTS,
    ) -> None:
        if (
            not isinstance(max_concurrent_requests, int)
            or isinstance(max_concurrent_requests, bool)
            or max_concurrent_requests < 1
        ):
            raise ValueError(
                f"max_concurrent_requests must be a positive int, got {max_concurrent_requests!r}"
            )
        if max_batch_size is not None and (
            not isinstance(max_batch_size, int)
            or isinstance(max_batch_size, bool)
            or max_batch_size < 1
        ):
            raise ValueError(f"max_batch_size must be a positive int, got {max_batch_size!r}")
        self._backend = backend
        self._max_concurrent_requests = max_concurrent_requests
        self._max_batch_size = (
            max_batch_size
            if max_batch_size is not None
            else resolve_max_batch_size(backend, slots=max_concurrent_requests)
        )
        self._slots = asyncio.Semaphore(max_concurrent_requests)
        self._pending: deque[_Waiter] = deque()
        self._dispatcher: asyncio.Task | None = None
        self._in_flight: set[asyncio.Task] = set()
        self._closed = False
        self.stats = CoalescerStats()

    @property
    def max_batch_size(self) -> int:
        return self._max_batch_size

    @property
    def max_concurrent_requests(self) -> int:
        return self._max_concurrent_requests

    @property
    def dimension(self) -> int | None:
        return getattr(self._backend, "dimension", None)

    async def embed_documents_async(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed ``texts``, sharing one backend request where possible."""
        items = list(texts)
        if not items:
            return []
        if self._closed:
            raise RuntimeError("CoalescingEmbedder is closed")
        waiter = _Waiter(
            texts=items,
            future=asyncio.get_running_loop().create_future(),
        )
        self._pending.append(waiter)
        self._ensure_dispatcher()
        return await waiter.future

    def close(self) -> None:
        """Stop dispatching and cancel anything parked.

        Synchronous so it is safe in a ``finally`` while a retain is being
        cancelled. Requests already in flight are left to finish; their
        ``finally`` finds the coalescer closed and dispatches nothing more.
        """
        self._closed = True
        dispatcher, self._dispatcher = self._dispatcher, None
        if dispatcher is not None and not dispatcher.done():
            dispatcher.cancel()
        for waiter in self._pending:
            if not waiter.future.done():
                waiter.future.cancel()
        self._pending.clear()

    async def aclose(self) -> None:
        """Close and wait for requests already in flight to settle."""
        self.close()
        in_flight = list(self._in_flight)
        if in_flight:
            await asyncio.gather(*in_flight, return_exceptions=True)

    def _ensure_dispatcher(self) -> None:
        if self._closed:
            return
        if self._dispatcher is None or self._dispatcher.done():
            self._dispatcher = asyncio.create_task(self._dispatch_loop())

    async def _dispatch_loop(self) -> None:
        """Turn the pending list into backend requests until it runs dry.

        Waiting for a free slot BEFORE taking the batch is what makes this
        coalesce: while every slot is busy the pending list keeps growing and
        the next request carries all of it. A free slot yields once to already
        runnable callers (the producer schedules its whole fan-out in one go),
        then fires with no timer.
        """
        while self._pending:
            await self._slots.acquire()
            try:
                await asyncio.sleep(0)
                batch = self._take_batch()
            except BaseException:
                self._slots.release()
                raise
            if not batch:
                self._slots.release()
                continue
            request = asyncio.create_task(self._run_request(batch))
            self._in_flight.add(request)
            request.add_done_callback(self._in_flight.discard)

    def _take_batch(self) -> list[_Waiter]:
        """Pop whole waiters up to the per-request text budget.

        A waiter is never split across requests so its results can be sliced
        back out by length alone. A single waiter larger than the budget goes
        out on its own and the backend applies its own splitting. Parked callers
        whose future was cancelled are dropped.
        """
        batch: list[_Waiter] = []
        budget = 0
        while self._pending:
            waiter = self._pending[0]
            if waiter.future.done():
                self._pending.popleft()
                continue
            if batch and budget + len(waiter.texts) > self._max_batch_size:
                break
            batch.append(self._pending.popleft())
            budget += len(waiter.texts)
        return batch

    async def _call_backend(self, texts: list[str]) -> Any:
        method = getattr(self._backend, "encode", None)
        if method is None:
            method = getattr(self._backend, "encode_documents_async", None)
        if method is None and callable(self._backend):
            method = self._backend
        if method is None:
            raise TypeError("CoalescingEmbedder backend must provide encode(texts) or be callable")
        result = method(texts)
        if inspect.isawaitable(result):
            result = await result
        return result

    @staticmethod
    def _fail_batch(batch: list[_Waiter], exc: BaseException) -> None:
        for waiter in batch:
            if waiter.future.done():
                continue
            if isinstance(exc, asyncio.CancelledError):
                waiter.future.cancel()
            else:
                waiter.future.set_exception(exc)
                # Retrieve so a departed caller does not log an unhandled error.
                waiter.future.exception()

    async def _run_request(self, batch: list[_Waiter]) -> None:
        try:
            texts = [text for waiter in batch for text in waiter.texts]
            try:
                embeddings = await self._call_backend(texts)
                rows = list(embeddings)
                if len(rows) != len(texts):
                    raise ValueError(
                        f"embedding backend returned {len(rows)} row(s) for {len(texts)} text(s)"
                    )
            except BaseException as exc:
                # Every rider sees the failure; silently dropping them would let
                # a document commit with those facts missing.
                self._fail_batch(batch, exc)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return
            self.stats.record(len(texts))
            offset = 0
            for waiter in batch:
                count = len(waiter.texts)
                if not waiter.future.done():
                    waiter.future.set_result(rows[offset : offset + count])
                offset += count
        finally:
            self._slots.release()
            # A waiter that arrived as the dispatch loop drained has no
            # dispatcher to pick it up; restart one now that a slot is free.
            if self._pending and not self._closed:
                self._ensure_dispatcher()


class SeamTextsBackend:
    """Async adapter over :func:`tortoise.embed_seam.encode_texts`.

    The seam is synchronous (one collector thread), so each hand-off runs in a
    worker thread; the coalescer's concurrency cap bounds those threads. The
    seam's write-lane chunking, query priority and #5004/#5275 contracts are
    unchanged — this adapter only merges the caller-side fan-out.
    """

    async def encode(self, texts: list[str]) -> list[list[float]]:
        from . import embed_seam

        rows = await asyncio.to_thread(embed_seam.encode_texts, list(texts))
        if rows is None:
            raise RuntimeError("embed seam declined the write-lane encode (encoder unavailable)")
        return rows
