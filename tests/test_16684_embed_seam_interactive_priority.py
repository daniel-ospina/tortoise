"""#16684 — embed_seam interactive priority and bounded query wait.

Coarse behavioral coverage of the three guarantees:

1. Interactive query and interactive-write tickets preempt queued
   ``background_capture`` tickets, and background capture cannot starve: after a
   bounded run of consecutive interactive batches one background chunk is
   promoted.
2. An interactive ``search_knowledge(query=...)`` served while the embed seam
   is saturated by a background capture returns FTS + structural results inside
   the query-embed budget, and the dense-leg decline is EXPLICITLY disclosed in
   the search trace/status (``query_embed_budget_exceeded``), never a silent
   keyword-only fallback (#13108).
3. ``/v1/sessions`` background capture Point truth embeds are classified
   ``background_capture`` but keep the unbounded #5004 wait policy — only the
   priority changes, never the truth-vector guarantee.
"""
from __future__ import annotations

import threading
import time

from tortoise import embed_seam, embeddings
from tortoise.embeddings import EmbeddingModel
from tortoise.search_engine import (
    QUERY_EMBED_BUDGET_EXCEEDED,
    declared_degraded_read,
)


def _wait_until(predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class _GateBacking:
    """First encode blocks until released; every call records its texts."""

    name = "gate"

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self._lock = threading.Lock()
        self.first_entered = threading.Event()
        self.release_first = threading.Event()

    def encode(self, texts, *, timeout_s=None):
        with self._lock:
            first = not self.calls
            self.calls.append(list(texts))
        if first:
            self.first_entered.set()
            if not self.release_first.wait(5.0):
                raise AssertionError("test never released the blocker")
        return [[float(len(t)), 1.0] for t in texts]

    def close(self) -> None:
        return None

    def describe(self) -> dict:
        return {"backing": self.name}


def _queue_write(texts: list[str], out: dict, key: str, *,
                 lane: str | None = None) -> threading.Thread:
    def _run():
        try:
            if lane == "background_capture":
                with embed_seam.background_capture_lane():
                    out[key] = embed_seam.encode_texts(texts, timeout_s=5.0)
            else:
                with embed_seam.interactive_write_lane():
                    out[key] = embed_seam.encode_texts(texts, timeout_s=5.0)
        except BaseException as exc:  # pragma: no cover — asserted below
            out[f"{key}_error"] = exc
    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread


def _queue_query(text: str, out: dict, key: str) -> threading.Thread:
    def _run():
        try:
            out[key] = embed_seam.encode_query(text)
        except BaseException as exc:  # pragma: no cover — asserted below
            out[f"{key}_error"] = exc
    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread


def test_interactive_query_and_write_preempt_queued_background_capture(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_WRITE_CHUNK_SIZE, "1")
    monkeypatch.setenv(embed_seam.ENV_WRITE_PRIORITY_BURST, "10")
    monkeypatch.setenv(embed_seam.ENV_WRITE_BACKGROUND_AGE_S, "100")
    backing = _GateBacking()
    embed_seam.install_backing(backing)
    try:
        # One blocker occupies the single collector thread.
        blocker_out: dict = {}
        blocker = _queue_query("blocker", blocker_out, "blocker")
        assert backing.first_entered.wait(5.0)
        collector = embed_seam._collector
        assert collector is not None

        out: dict = {}
        bg_threads = [
            _queue_write([f"bg{i}"], out, f"bg{i}",
                         lane="background_capture")
            for i in range(2)
        ]
        assert _wait_until(lambda: len(collector._write_queue) >= 2)
        query_thread = _queue_query("interactive-query", out, "query")
        iw_thread = _queue_write(["interactive-write"], out, "iw",
                                 lane="interactive_write")
        assert _wait_until(
            lambda: len(collector._query_queue) >= 1
            and len(collector._write_queue) >= 3)

        backing.release_first.set()
        for thread in [blocker, query_thread, iw_thread, *bg_threads]:
            thread.join(timeout=5.0)
            assert not thread.is_alive()

        assert "blocker_error" not in out and "query_error" not in out
        assert "iw_error" not in out
        assert "bg0_error" not in out and "bg1_error" not in out

        served = [call[0] for call in backing.calls[1:]]
        assert served[0] == "interactive-query", served
        assert served[1] == "interactive-write", served
        assert set(served[2:]) == {"bg0", "bg1"}, served

        priority = embed_seam.seam_status()["write_lane"]["priority"]
        assert priority["served"]["interactive_query"] >= 1
        assert priority["served"]["interactive_write"] >= 1
        assert priority["served"]["background_capture"] >= 2
    finally:
        backing.release_first.set()
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_background_capture_is_not_starved_by_interactive_burst(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_WRITE_CHUNK_SIZE, "1")
    monkeypatch.setenv(embed_seam.ENV_WRITE_PRIORITY_BURST, "2")
    monkeypatch.setenv(embed_seam.ENV_WRITE_BACKGROUND_AGE_S, "100")
    backing = _GateBacking()
    embed_seam.install_backing(backing)
    try:
        blocker_out: dict = {}
        blocker = _queue_query("blocker", blocker_out, "blocker")
        assert backing.first_entered.wait(5.0)
        collector = embed_seam._collector
        assert collector is not None

        out: dict = {}
        bg_thread = _queue_write(
            ["bg0"], out, "bg0", lane="background_capture")
        assert _wait_until(lambda: len(collector._write_queue) >= 1)
        iw_threads = [
            _queue_write([f"iw{i}"], out, f"iw{i}",
                         lane="interactive_write")
            for i in range(5)
        ]
        assert _wait_until(lambda: len(collector._write_queue) >= 6)

        backing.release_first.set()
        for thread in [blocker, bg_thread, *iw_threads]:
            thread.join(timeout=5.0)
            assert not thread.is_alive()

        served = [call[0] for call in backing.calls[1:]]
        assert "bg0" in served, served
        # Bounded fairness: after burst_limit (2) interactive batches the
        # background chunk is promoted, so it is served before the tail of the
        # interactive backlog (not last).
        assert served.index("bg0") <= 2, served
        assert served.index("bg0") < len(served) - 1, served

        priority = embed_seam.seam_status()["write_lane"]["priority"]
        assert priority["background_fairness_promotions"] >= 1
    finally:
        backing.release_first.set()
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


class _FakeEncoder:
    """Minimal deterministic encoder for the in-process read/write setup."""

    def encode(self, texts, batch_size=32, show_progress_bar=False):
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]


def test_search_knowledge_degrades_with_disclosure_when_seam_saturated(
        sdk_factory, monkeypatch):
    monkeypatch.setattr(embed_seam, "QUERY_EMBED_BUDGET_S", 0.25)
    monkeypatch.setattr(
        EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: _FakeEncoder()))
    monkeypatch.setattr(
        EmbeddingModel, "await_read_ready_reason",
        classmethod(lambda cls, budget: None))

    started = threading.Event()
    release = threading.Event()

    class _SaturatingBacking:
        name = "inprocess"

        def encode(self, texts, *, timeout_s=None):
            started.set()
            release.wait(timeout=5.0)
            return [[0.25] * 4 for _ in texts]

        def close(self) -> None:
            return None

        def describe(self) -> dict:
            return {"backing": self.name}

    sdk = sdk_factory()
    try:
        sdk._create_point(
            "statement", "alpha beta gamma unique search term")
        embed_seam.install_backing(_SaturatingBacking())

        bg_out: dict = {}
        bg_thread = _queue_write(
            ["capture turn"], bg_out, "bg", lane="background_capture")
        assert started.wait(5.0), "background capture encode never started"

        t0 = time.monotonic()
        rows = sdk.search_knowledge(
            "alpha beta gamma unique search term", limit=5)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, (
            f"search waited {elapsed:.2f}s despite the 0.25s query embed "
            "budget — it would 504 at the 10s transport bound")
        assert any(
            "unique search term" in (row.get("content") or "")
            for row in rows), rows

        # Explicit disclosure on the search trace / read status (#13108).
        status: dict = {}
        trace: list[dict] = []
        sdk._tortoise_fts_query(
            "alpha beta gamma unique search term", limit=5,
            leg_trace=trace, read_status_out=status)
        vec_entries = [e for e in trace if e.get("leg") == "vector"]
        assert vec_entries, trace
        assert vec_entries[0].get("reason") == QUERY_EMBED_BUDGET_EXCEEDED, trace
        assert vec_entries[0].get("degraded") is True, trace
        assert status.get("retrieval") == "keyword_only", status
        marker = declared_degraded_read(trace)
        assert marker is not None and \
            marker.get("reason") == QUERY_EMBED_BUDGET_EXCEEDED, marker

        release.set()
        bg_thread.join(timeout=5.0)
        assert not bg_thread.is_alive()
        assert "bg_error" not in bg_out and bg_out.get("bg"), bg_out
    finally:
        release.set()
        embed_seam.install_backing(None)
        embed_seam.reset_seam()
        sdk.close()


def test_background_capture_point_truth_writes_remain_unbounded(monkeypatch):
    """#5004: the background lane changes priority, never the unbounded wait."""
    monkeypatch.setattr(embeddings, "WRITE_EMBED_ENCODE_BUDGET_S", 0.05)
    monkeypatch.setattr(
        EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: _FakeEncoder()))
    monkeypatch.setattr(
        EmbeddingModel, "await_write_ready_reason",
        classmethod(lambda cls, budget: None))

    class _SlowBacking:
        name = "inprocess"

        def encode(self, texts, *, timeout_s=None):
            time.sleep(0.2)
            return [[0.25] * 4 for _ in texts]

        def close(self) -> None:
            return None

        def describe(self) -> dict:
            return {"backing": self.name}

    embed_seam.install_backing(_SlowBacking())
    try:
        from tortoise.sdk import _capture_turn_embeddings

        t0 = time.monotonic()
        vecs = _capture_turn_embeddings(["capture truth turn"], 4)
        elapsed = time.monotonic() - t0
        assert vecs == [[0.25] * 4], (
            f"background capture Point truth vector was dropped/declined "
            f"under the bounded write budget: {vecs!r}")
        assert elapsed >= 0.15, elapsed
        priority = embed_seam.seam_status()["write_lane"]["priority"]
        assert priority["served"]["background_capture"] >= 1, priority
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_aged_background_backlog_does_not_starve_interactive_traffic(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_WRITE_CHUNK_SIZE, "1")
    monkeypatch.setenv(embed_seam.ENV_WRITE_PRIORITY_BURST, "10")
    monkeypatch.setenv(embed_seam.ENV_WRITE_BACKGROUND_AGE_S, "0.01")
    backing = _GateBacking()
    embed_seam.install_backing(backing)
    try:
        blocker_out: dict = {}
        blocker = _queue_query("blocker", blocker_out, "blocker")
        assert backing.first_entered.wait(5.0)
        collector = embed_seam._collector
        assert collector is not None

        out: dict = {}
        bg_threads = [
            _queue_write([f"bg{i}"], out, f"bg{i}",
                         lane="background_capture")
            for i in range(3)
        ]
        assert _wait_until(lambda: len(collector._write_queue) >= 3)
        # Let all queued background tickets age past the 0.01s fairness limit.
        time.sleep(0.03)

        query_thread = _queue_query("interactive-query", out, "query")
        iw_threads = [
            _queue_write([f"iw{i}"], out, f"iw{i}",
                         lane="interactive_write")
            for i in range(2)
        ]
        assert _wait_until(
            lambda: len(collector._query_queue) >= 1
            and len(collector._write_queue) >= 5)

        backing.release_first.set()
        for thread in [blocker, query_thread, *iw_threads, *bg_threads]:
            thread.join(timeout=5.0)
            assert not thread.is_alive()

        assert not any(k.endswith("_error") for k in out), out
        served = [call[0] for call in backing.calls[1:]]
        # Interactive query runs first (not starved behind the 3 aged bg items).
        assert served[0] == "interactive-query", served
        # Aged background is interleaved 1:1 after an interactive batch, never
        # draining the whole aged backlog ahead of waiting interactive writes.
        assert served[1].startswith("bg"), served
        assert served[2].startswith("iw"), served
        assert served[3].startswith("bg"), served
        assert served[4].startswith("iw"), served

        priority = embed_seam.seam_status()["write_lane"]["priority"]
        assert priority["background_fairness_promotions"] >= 2, priority
    finally:
        backing.release_first.set()
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_mark_interactive_write_preserves_enclosing_background_capture_lane():
    @embed_seam.mark_interactive_write
    def _sample_write() -> str:
        return embed_seam.current_write_priority_lane()

    assert _sample_write() == embed_seam.PRIORITY_LANE_INTERACTIVE_WRITE
    with embed_seam.background_capture_lane():
        assert _sample_write() == embed_seam.PRIORITY_LANE_BACKGROUND
        assert (
            embed_seam.current_write_priority_lane()
            == embed_seam.PRIORITY_LANE_BACKGROUND
        )
    assert _sample_write() == embed_seam.PRIORITY_LANE_INTERACTIVE_WRITE
