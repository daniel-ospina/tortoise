"""#14186 — byte-bounded RetainMemoryBudget (Hindsight v1.3.3 delta).

Behavioral coverage: reservations block and wake in bytes; an oversized chunk is
admitted when nothing is held; the flush trigger fires at half the budget; the
PRODUCER_WAITING token breaks the consumer/producer deadlock without losing a
queued item; and byte estimation counts text, context and vectors.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from tortoise.memory_budget import (
    PRODUCER_WAITING,
    RetainMemoryBudget,
    estimate_chunk_bytes,
    estimate_record_bytes,
    estimate_text_bytes,
)


def test_reserve_blocks_until_release_then_wakes():
    async def scenario() -> None:
        budget = RetainMemoryBudget(limit_bytes=100)
        await budget.reserve(80)
        assert budget.held_bytes == 80

        blocked = asyncio.create_task(budget.reserve(50))
        await asyncio.sleep(0)
        assert not blocked.done()
        assert budget.producer_waiting is True

        budget.release(80)
        await asyncio.wait_for(blocked, 1.0)
        assert budget.held_bytes == 50
        assert budget.producer_waiting is False

        budget.release(500)
        assert budget.held_bytes == 0

    asyncio.run(scenario())


def test_oversized_reservation_admitted_when_nothing_is_held():
    async def scenario() -> None:
        budget = RetainMemoryBudget(limit_bytes=100)
        await asyncio.wait_for(budget.reserve(500), 1.0)
        assert budget.held_bytes == 500

        blocked = asyncio.create_task(budget.reserve(20))
        await asyncio.sleep(0)
        assert not blocked.done()

        budget.release(500)
        await asyncio.wait_for(blocked, 1.0)
        assert budget.held_bytes == 20

        disabled = RetainMemoryBudget(limit_bytes=0)
        await asyncio.wait_for(disabled.reserve(10_000), 1.0)
        assert disabled.held_bytes == 0
        assert disabled.enabled is False

    asyncio.run(scenario())


def test_flush_trigger_and_validation():
    budget = RetainMemoryBudget(limit_bytes=100)
    assert budget.should_flush(49) is False
    assert budget.should_flush(50) is True
    assert budget.should_flush(100) is True
    assert RetainMemoryBudget(limit_bytes=0).should_flush(1_000) is False

    for bad in (1.5, True, None, "100"):
        with pytest.raises(TypeError):
            RetainMemoryBudget(limit_bytes=bad)  # type: ignore[arg-type]

    async def scenario() -> None:
        b = RetainMemoryBudget(limit_bytes=100)
        with pytest.raises(ValueError):
            await b.reserve(-1)
        with pytest.raises(TypeError):
            await b.reserve(1.5)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            b.release(-1)

    asyncio.run(scenario())


def test_next_item_returns_queued_item_or_producer_waiting_token():
    async def scenario() -> None:
        budget = RetainMemoryBudget(limit_bytes=100)
        queue: asyncio.Queue[str] = asyncio.Queue()
        await queue.put("chunk-1")
        assert await budget.next_item_or_producer_waiting(queue) == "chunk-1"

        waiting_item = asyncio.create_task(budget.next_item_or_producer_waiting(queue))
        await asyncio.sleep(0)
        assert not waiting_item.done()
        await queue.put("chunk-2")
        assert await asyncio.wait_for(waiting_item, 1.0) == "chunk-2"

        await budget.reserve(100)
        producer = asyncio.create_task(budget.reserve(50))
        await asyncio.sleep(0)
        assert budget.producer_waiting is True
        assert (
            await asyncio.wait_for(budget.next_item_or_producer_waiting(queue), 1.0)
            is PRODUCER_WAITING
        )

        budget.release(100)
        await asyncio.wait_for(producer, 1.0)

    asyncio.run(scenario())


def test_producer_waiting_signal_never_loses_a_raced_item():
    async def scenario() -> None:
        budget = RetainMemoryBudget(limit_bytes=100)
        queue: asyncio.Queue[str] = asyncio.Queue()
        consumer = asyncio.create_task(budget.next_item_or_producer_waiting(queue))
        await asyncio.sleep(0)

        await budget.reserve(100)
        producer = asyncio.create_task(budget.reserve(50))
        await asyncio.sleep(0)
        queue.put_nowait("raced")
        result = await asyncio.wait_for(consumer, 1.0)

        if result is PRODUCER_WAITING:
            assert await budget.next_item_or_producer_waiting(queue) == "raced"
        else:
            assert result == "raced"

        budget.release(100)
        await asyncio.wait_for(producer, 1.0)

    asyncio.run(scenario())


def test_byte_estimation_counts_text_context_and_vectors():
    assert estimate_text_bytes("abc") == 49 + 3
    assert estimate_text_bytes(None) == 49

    processed = [
        SimpleNamespace(
            fact_text="hello",
            context=None,
            embedding=np.zeros(4, dtype=np.float32),
        )
    ]
    extracted = [SimpleNamespace(fact_text="raw", context="ctx")]
    chunk_meta = [SimpleNamespace(chunk_text="chunk body")]

    expected = (512 + (49 + 5) + (49 + 0) + 16) + (512 + (49 + 3) + (49 + 3)) + (49 + 10)
    assert estimate_chunk_bytes(processed, extracted, chunk_meta) == expected

    # Mapping-shaped rows and plain float lists are accepted; a plain list
    # counts 8 bytes per value as the float64 floor.
    assert (
        estimate_record_bytes(text="hello", context=None, embedding=[0.0] * 4)
        == 512 + (49 + 5) + 49 + 32
    )
    assert estimate_chunk_bytes((), (), [{"chunk_text": "chunk body"}]) == 49 + 10
    assert (
        estimate_chunk_bytes(
            [{"fact_text": "hello", "context": None, "embedding": np.zeros(4, dtype=np.float32)}],
            (),
            (),
        )
        == 512 + (49 + 5) + 49 + 16
    )
