"""Byte-bounded retain/ingest backpressure (#14186; Hindsight 1.3.3 delta).

Port of Hindsight v1.3.3's ``RetainMemoryBudget`` (``memory_budget.py``, commit
``8c67c156b``). The extracted-but-unwritten state a retain holds is bounded in
**estimated bytes** (text + context + vectors), not chunk counts — a terse chunk
and a dense one differ by orders of magnitude in RAM for the same count.

Two anti-deadlock invariants:

* A reservation larger than the whole budget is admitted when nothing else is
  held (``held == 0``), or a single unusually rich chunk would wait forever for
  room only it could free.
* A consumer holding an open batch writes it immediately when a producer is
  blocked on the budget (``PRODUCER_WAITING`` from
  :meth:`RetainMemoryBudget.next_item_or_producer_waiting`), or a small open
  batch plus a large next chunk would leave each side waiting on the other.
"""

from __future__ import annotations

import asyncio
import enum
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

__all__ = [
    "PRODUCER_WAITING",
    "RetainMemoryBudget",
    "estimate_chunk_bytes",
    "estimate_record_bytes",
    "estimate_text_bytes",
]

_T = TypeVar("_T")

#: Cost of one fact beyond its own text: the object, its dict/attrs and the
#: references hanging off it. A flat estimate is a budget, not accounting.
_PER_ITEM_OVERHEAD_BYTES = 512

#: What one Python string costs before its characters. Text outside Latin-1
#: takes two or four bytes per character, so this reads low and is a floor.
_PER_STRING_OVERHEAD_BYTES = 49


class _ProducerWaiting(enum.Enum):
    TOKEN = "producer_waiting"


#: Returned by ``next_item_or_producer_waiting`` instead of a queue item: the
#: queue is empty and a producer is blocked on the budget, so the consumer must
#: write what it holds.
PRODUCER_WAITING = _ProducerWaiting.TOKEN


def _require_bytes(value: int, name: str = "bytes") -> None:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")


def estimate_text_bytes(text: str | None) -> int:
    """Estimated bytes for one string, counting ``None``/empty as header only."""
    return _PER_STRING_OVERHEAD_BYTES + len(text or "")


def _field(item: Any, name: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(name)
    return getattr(item, name, None)


def _embedding_bytes(embedding: Any) -> int:
    if embedding is None:
        return 0
    try:
        length = len(embedding)
    except TypeError:
        return 0
    itemsize = getattr(embedding, "itemsize", None)
    if isinstance(itemsize, int) and not isinstance(itemsize, bool) and itemsize > 0:
        return length * itemsize
    # Plain sequence of Python floats: 8 bytes per float64 value is the floor.
    return length * 8


def estimate_record_bytes(
    *,
    text: str | None,
    context: str | None = None,
    embedding: Any = None,
) -> int:
    """Estimated bytes for one fact (text, optional context, optional vector)."""
    return (
        _PER_ITEM_OVERHEAD_BYTES
        + estimate_text_bytes(text)
        + estimate_text_bytes(context)
        + _embedding_bytes(embedding)
    )


def estimate_chunk_bytes(
    processed: Iterable[Any] = (),
    extracted: Iterable[Any] = (),
    chunk_meta: Iterable[Any] = (),
) -> int:
    """Estimate what one extracted chunk holds while it waits to be written.

    Items may be objects or mappings with the Hindsight field names
    (``fact_text`` / ``context`` / ``embedding`` for facts, ``chunk_text`` for
    chunk metadata). ``None`` fields are tolerated because uploads can retain
    with no context; an estimate that raises would turn a heuristic into a
    failed retain.
    """
    total = 0
    for item in processed:
        total += estimate_record_bytes(
            text=_field(item, "fact_text"),
            context=_field(item, "context"),
            embedding=_field(item, "embedding"),
        )
    for item in extracted:
        total += estimate_record_bytes(
            text=_field(item, "fact_text"),
            context=_field(item, "context"),
        )
    for meta in chunk_meta:
        total += estimate_text_bytes(_field(meta, "chunk_text"))
    return total


@dataclass
class RetainMemoryBudget:
    """Bytes of in-flight retain state one operation may hold at once."""

    limit_bytes: int

    def __post_init__(self) -> None:
        # Fail loudly on a limit that is not a number: every comparison would
        # otherwise "succeed" against a stand-in and make reserve wait forever
        # for room that is never reported.
        if not isinstance(self.limit_bytes, int) or isinstance(self.limit_bytes, bool):
            raise TypeError(
                "RetainMemoryBudget needs an int limit_bytes, got "
                f"{type(self.limit_bytes).__name__}"
            )
        self._held_bytes = 0
        self._room = asyncio.Event()
        self._room.set()
        self._waiters = 0
        self._producer_waiting = asyncio.Event()

    @property
    def held_bytes(self) -> int:
        """Bytes currently reserved: queued facts plus the consumer's open batch."""
        return self._held_bytes

    @property
    def enabled(self) -> bool:
        return self.limit_bytes > 0

    @property
    def producer_waiting(self) -> bool:
        return bool(self._producer_waiting.is_set())

    async def reserve(self, nbytes: int) -> None:
        """Wait until ``nbytes`` fits, then hold it.

        Returns immediately when the budget is disabled and when nothing else is
        held — a reservation larger than the entire budget must be admitted by
        the caller that finds the pipeline empty.
        """
        _require_bytes(nbytes, "nbytes")
        if not self.enabled:
            return
        if self._held_bytes > 0 and self._held_bytes + nbytes > self.limit_bytes:
            self._waiters += 1
            self._producer_waiting.set()
            try:
                while self._held_bytes > 0 and self._held_bytes + nbytes > self.limit_bytes:
                    self._room.clear()
                    await self._room.wait()
            finally:
                self._waiters -= 1
                if self._waiters == 0:
                    self._producer_waiting.clear()
        self._held_bytes += nbytes
        if self._held_bytes >= self.limit_bytes:
            self._room.clear()

    def release(self, nbytes: int) -> None:
        """Give back a reservation once its facts are committed and dropped."""
        _require_bytes(nbytes, "nbytes")
        if not self.enabled:
            return
        self._held_bytes = max(0, self._held_bytes - nbytes)
        if self._held_bytes < self.limit_bytes:
            self._room.set()

    def should_flush(self, batch_bytes: int) -> bool:
        """Whether the consumer should write its open batch of this size now.

        True once the batch reaches half the budget, leaving the other half for
        the producer to keep extracting into while the batch is written.
        """
        _require_bytes(batch_bytes, "batch_bytes")
        if not self.enabled:
            return False
        return batch_bytes * 2 >= self.limit_bytes

    async def next_item_or_producer_waiting(
        self, queue: asyncio.Queue[_T]
    ) -> _T | _ProducerWaiting:
        """Next queue item, or ``PRODUCER_WAITING`` if a producer blocks first.

        For a consumer holding an open batch whose reservation counts toward the
        budget: a producer waiting for room may be waiting on that very batch,
        and waiting for the producer's next item would hang forever. Only an
        empty queue races the signal, so normal batching is unchanged until the
        alternative is a deadlock. ``Queue.get`` is cancellation-safe — an item
        leaves only once the getter resumes — so abandoning the pending get
        loses nothing.
        """
        if not queue.empty() or not self.enabled:
            return await queue.get()
        get = asyncio.ensure_future(queue.get())
        waiting = asyncio.ensure_future(self._producer_waiting.wait())
        try:
            await asyncio.wait({get, waiting}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiting.cancel()
            if not get.done():
                get.cancel()
        if get.done() and not get.cancelled():
            return get.result()
        return PRODUCER_WAITING
