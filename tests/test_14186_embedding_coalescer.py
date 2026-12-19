"""#14186 — zero-timer CoalescingEmbedder (Hindsight v1.3.3 delta).

Behavioral coverage: concurrent callers coalesce into bounded, ordered batches;
a lone caller pays no batch timer; in-flight requests are capped; a backend
failure reaches every rider and recovers; close cancels parked callers and
refuses new ones; and the seam factory preserves per-caller vectors.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tortoise import embed_seam
from tortoise.embedding_coalescer import (
    DEFAULT_MAX_BATCH_SIZE,
    MAX_CONCURRENT_REQUESTS,
    CoalescingEmbedder,
    resolve_max_batch_size,
)


def _vector_for(text: str) -> list[float]:
    return [float(len(text)), float(ord(text[0]) if text else 0)]


class _RecordingBackend:
    def __init__(
        self, *, delay_s: float = 0.0, batch_size: int | None = None, row_count_delta: int = 0
    ) -> None:
        self.requests: list[list[str]] = []
        self.active = 0
        self.max_active = 0
        self.delay_s = delay_s
        self.row_count_delta = row_count_delta
        if batch_size is not None:
            self.batch_size = batch_size

    async def encode(self, texts: list[str]) -> list[list[float]]:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            self.requests.append(list(texts))
            rows = [_vector_for(text) for text in texts]
            if self.row_count_delta:
                rows = rows[: max(0, len(rows) + self.row_count_delta)]
            return rows
        finally:
            self.active -= 1


class _FailingBackend:
    def __init__(self) -> None:
        self.requests = 0
        self.fail = True

    async def encode(self, texts: list[str]) -> list[list[float]]:
        self.requests += 1
        if self.fail:
            raise RuntimeError("backend exploded")
        return [_vector_for(text) for text in texts]


class _BlockingBackend:
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def encode(self, texts: list[str]) -> list[list[float]]:
        self.entered.set()
        await self.release.wait()
        return [_vector_for(text) for text in texts]


def test_concurrent_callers_coalesce_into_bounded_ordered_batches():
    async def scenario() -> None:
        backend = _RecordingBackend()
        embedder = CoalescingEmbedder(backend, max_batch_size=6)
        texts = [f"t{i}" for i in range(10)]
        results = await asyncio.gather(*(embedder.embed_documents_async([text]) for text in texts))
        assert results == [[_vector_for(text)] for text in texts]
        assert len(backend.requests) < len(texts)
        assert all(len(batch) <= 6 for batch in backend.requests)
        flattened = [text for batch in backend.requests for text in batch]
        assert sorted(flattened) == sorted(texts)
        assert embedder.stats.texts == len(texts)
        assert embedder.stats.requests == len(backend.requests)
        assert embedder.stats.largest_request <= 6
        assert "10 texts" in embedder.stats.describe()

    asyncio.run(scenario())


def test_lone_caller_pays_no_batch_timer(monkeypatch):
    real_sleep = asyncio.sleep
    delay_args: list[float] = []

    async def recording_sleep(delay, *args, **kwargs):
        delay_args.append(delay)
        return await real_sleep(delay, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", recording_sleep)

    async def scenario() -> None:
        backend = _RecordingBackend()
        embedder = CoalescingEmbedder(backend)
        rows = await embedder.embed_documents_async(["only"])
        assert rows == [_vector_for("only")]
        assert backend.requests == [["only"]]

    asyncio.run(scenario())
    # The dispatcher yields one event-loop tick and never schedules a timer.
    assert delay_args == [0]


def test_concurrency_cap_bounds_in_flight_requests():
    async def scenario() -> None:
        backend = _RecordingBackend(delay_s=0.02)
        embedder = CoalescingEmbedder(backend, max_batch_size=2, max_concurrent_requests=2)
        texts = [f"c{i}" for i in range(12)]
        results = await asyncio.gather(*(embedder.embed_documents_async([text]) for text in texts))
        assert results == [[_vector_for(text)] for text in texts]
        assert backend.max_active <= 2
        assert all(len(batch) <= 2 for batch in backend.requests)
        assert len(backend.requests) >= 6

    asyncio.run(scenario())


def test_batch_size_resolution_follows_backend_capacity():
    assert DEFAULT_MAX_BATCH_SIZE == 64
    assert MAX_CONCURRENT_REQUESTS == 4
    assert resolve_max_batch_size(object(), slots=4) == 64
    assert resolve_max_batch_size(SimpleNamespace(batch_size=128), slots=4) == 32
    assert resolve_max_batch_size(SimpleNamespace(batch_size=3), slots=4) == 1

    async def scenario() -> None:
        backend = _RecordingBackend(batch_size=16)
        embedder = CoalescingEmbedder(backend)
        assert embedder.max_batch_size == 16 // MAX_CONCURRENT_REQUESTS

    asyncio.run(scenario())

    with pytest.raises(ValueError):
        CoalescingEmbedder(object(), max_batch_size=0)
    with pytest.raises(ValueError):
        CoalescingEmbedder(object(), max_concurrent_requests=0)


def test_backend_failure_reaches_every_rider_and_recovers():
    async def scenario() -> None:
        backend = _FailingBackend()
        embedder = CoalescingEmbedder(backend, max_batch_size=4)
        outcomes = await asyncio.gather(
            *(embedder.embed_documents_async([f"f{i}"]) for i in range(3)),
            return_exceptions=True,
        )
        assert all(isinstance(outcome, RuntimeError) for outcome in outcomes)
        assert all("backend exploded" in str(outcome) for outcome in outcomes)
        assert embedder.stats.requests == 0

        backend.fail = False
        assert await embedder.embed_documents_async(["ok"]) == [_vector_for("ok")]
        assert embedder.stats.requests == 1

        bad_rows = CoalescingEmbedder(_RecordingBackend(row_count_delta=-1), max_batch_size=4)
        bad_outcomes = await asyncio.gather(
            bad_rows.embed_documents_async(["a"]),
            bad_rows.embed_documents_async(["b"]),
            return_exceptions=True,
        )
        assert all(isinstance(o, ValueError) for o in bad_outcomes)
        assert bad_rows.stats.requests == 0

    asyncio.run(scenario())


def test_close_cancels_parked_callers_and_refuses_new_calls():
    async def scenario() -> None:
        backend = _BlockingBackend()
        embedder = CoalescingEmbedder(backend, max_concurrent_requests=1)
        first = asyncio.create_task(embedder.embed_documents_async(["first"]))
        await asyncio.wait_for(backend.entered.wait(), 1.0)
        second = asyncio.create_task(embedder.embed_documents_async(["second"]))
        await asyncio.sleep(0)
        assert not second.done()

        embedder.close()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(second, 1.0)
        with pytest.raises(RuntimeError, match="closed"):
            await embedder.embed_documents_async(["late"])

        backend.release.set()
        assert await asyncio.wait_for(first, 1.0) == [_vector_for("first")]

    asyncio.run(scenario())


class _SeamBacking:
    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    def encode(self, texts, *, timeout_s=None):
        self.batches.append(list(texts))
        return [_vector_for(text) for text in texts]

    def close(self) -> None:
        pass

    def describe(self) -> dict:
        return {"backing": "test"}


def test_seam_factory_coalesces_write_lane_without_changing_vectors():
    async def scenario() -> None:
        backing = _SeamBacking()
        embed_seam.install_backing(backing)
        try:
            embedder = embed_seam.coalescing_write_embedder()
            assert embedder.max_batch_size == DEFAULT_MAX_BATCH_SIZE
            texts = ["alpha", "beta", "gamma"]
            results = await asyncio.gather(
                *(embedder.embed_documents_async([text]) for text in texts)
            )
            assert results == [[_vector_for(text)] for text in texts]
            # The seam re-chunks on its write lane; every text was encoded once.
            flattened = [text for batch in backing.batches for text in batch]
            assert sorted(flattened) == sorted(texts)
        finally:
            embed_seam.reset_seam()

    asyncio.run(scenario())
