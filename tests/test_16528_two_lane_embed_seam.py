"""#16528 — two-lane priority embed seam (D1 Option A Slice 1).

Pins the write-lane split on top of #14186/#16516:
* queries are drained strictly ahead of queued write chunks and a chunked write
  batch is interleaved with arriving queries;
* write chunks are bounded, ordered, and counted in the additive ``write_lane``
  block without touching query ``latency`` counters;
* host CPU-overload yields ONLY the write lane (bounded, waking immediately for
  a query), with the toggle and fail-open monitoring path;
* an independent ``external`` write backing serves HTTP off the local ONNX queue,
  uses the ``TORTOISE_EMBED_WRITE_EXTERNAL_*`` fallback levers, and fails closed
  (#7795) / enforces #5275 armed refusals;
* ``compute_embeddings`` decides local-model availability from the WRITE backing.
"""
from __future__ import annotations

import http.client
import http.server
import io
import json
import threading
import time
import urllib.error

import numpy as np
import pytest

from tortoise import embed_seam, embeddings


def _wait_until(predicate, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class _RecordingBacking:
    name = "recording"

    def __init__(self, *, delay_s: float = 0.0) -> None:
        self.delay_s = delay_s
        self.calls: list[list[str]] = []
        self._lock = threading.Lock()

    def encode(self, texts, *, timeout_s=None):
        if self.delay_s:
            time.sleep(self.delay_s)
        with self._lock:
            self.calls.append(list(texts))
        return [[float(len(t)), float(ord(t[0]) if t else 0)]
                for t in texts]

    def close(self) -> None:
        return None

    def describe(self) -> dict:
        return {"backing": self.name}


class _GatedBacking(_RecordingBacking):
    """First encode blocks until released; later calls record and return."""

    name = "gated"

    def __init__(self) -> None:
        super().__init__()
        self.first_entered = threading.Event()
        self.release_first = threading.Event()
        self._n = 0

    def encode(self, texts, *, timeout_s=None):
        with self._lock:
            n = self._n
            self._n += 1
            self.calls.append(list(texts))
        if n == 0:
            self.first_entered.set()
            if not self.release_first.wait(10.0):
                raise AssertionError("test never released first encode")
        return [[float(len(t)), float(ord(t[0]) if t else 0)]
                for t in texts]


class _EmbedServer:
    def __init__(self) -> None:
        self.requests: list[tuple[str | None, dict]] = []
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("content-length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.requests.append(
                    (self.headers.get("authorization"), body))
                payload = json.dumps({
                    "vectors": [[9.0, 8.0] for _ in body.get("texts", [])]
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                return None

        self._server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/embed"
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        return False


def test_query_preempts_queued_write_chunks_and_chunks_are_ordered(
        monkeypatch):
    """A live query is served between write chunks, never behind the whole batch."""
    embedded = _GatedBacking()
    embed_seam.install_backing(embedded)
    try:
        monkeypatch.setenv(embed_seam.ENV_WRITE_CHUNK_SIZE, "2")
        writer_out: dict = {}
        query_out: dict = {}

        def _write():
            try:
                writer_out["value"] = embed_seam.encode_texts(
                    ["w1", "w2", "w3", "w4", "w5", "w6"], timeout_s=5.0)
            except BaseException as exc:  # pragma: no cover — asserted below
                writer_out["error"] = exc

        writer = threading.Thread(target=_write, daemon=True)
        writer.start()
        assert embedded.first_entered.wait(10.0)
        collector = embed_seam._collector
        assert collector is not None
        assert len(collector._write_queue) == 0  # chunk 1 is in-flight

        def _query():
            try:
                query_out["value"] = embed_seam.encode_query("q")
            except BaseException as exc:  # pragma: no cover — asserted below
                query_out["error"] = exc

        reader = threading.Thread(target=_query, daemon=True)
        reader.start()
        assert _wait_until(lambda: len(collector._query_queue) >= 1)

        embedded.release_first.set()
        reader.join(timeout=10.0)
        writer.join(timeout=10.0)
        assert not reader.is_alive() and not writer.is_alive()
        assert "error" not in query_out, query_out
        assert "error" not in writer_out, writer_out
        assert query_out["value"] == [1.0, float(ord("q"))]
        assert len(writer_out["value"]) == 6
        # Chunk 1 was already in flight; the waiting query MUST beat chunk 2+.
        assert embedded.calls == [
            ["w1", "w2"], ["q"], ["w3", "w4"], ["w5", "w6"],
        ], embedded.calls

        status = embed_seam.seam_status()
        write_lane = status["write_lane"]
        assert write_lane["submissions"] == 1
        assert write_lane["chunks"] == 3
        assert write_lane["chunk_sizes"]["n"] == 3
        assert write_lane["queue_ms"]["n"] == 3
        assert write_lane["encode_ms"]["n"] == 3
        # Query-only latency counters stay query-only.
        assert status["latency"]["submissions"] == 1
        assert status["latency"]["batches"] == 1
        assert status["latency"]["encode_ms"]["n"] == 1
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_write_chunk_size_is_clamped_and_chunks_split_in_order(monkeypatch):
    backing = _RecordingBacking()
    embed_seam.install_backing(backing)
    try:
        monkeypatch.setenv(embed_seam.ENV_WRITE_CHUNK_SIZE, "2")
        rows = embed_seam.encode_texts(["a", "bb", "ccc", "dddd", "eeeee"])
        assert rows is not None
        assert [int(row[0]) for row in rows] == [1, 2, 3, 4, 5]
        assert [len(call) for call in backing.calls] == [2, 2, 1]
        assert embed_seam.seam_status()["write_lane"]["chunks"] == 3

        # Clamped above max_batch and below 1.
        monkeypatch.setenv(embed_seam.ENV_MAX_BATCH, "3")
        monkeypatch.setenv(embed_seam.ENV_WRITE_CHUNK_SIZE, "99")
        assert embed_seam.resolve_write_chunk_size() == 3
        monkeypatch.setenv(embed_seam.ENV_WRITE_CHUNK_SIZE, "0")
        assert embed_seam.resolve_write_chunk_size() == 1
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_host_overload_yields_only_writes_while_queries_run_unthrottled(
        monkeypatch):
    backing = _RecordingBacking()
    embed_seam.install_backing(backing)
    monkeypatch.setenv(embed_seam.ENV_WRITE_YIELD_MS, "400")
    overloaded = {"value": True}
    monkeypatch.setattr(
        "tortoise.monitoring.capacity_snapshot",
        lambda: {"reasons": ["cpu-steal"] if overloaded["value"] else []},
    )
    try:
        writer_out: dict = {}

        def _write():
            try:
                writer_out["value"] = embed_seam.encode_texts(
                    ["w1", "w2"], timeout_s=5.0)
            except BaseException as exc:  # pragma: no cover — asserted below
                writer_out["error"] = exc

        writer = threading.Thread(target=_write, daemon=True)
        writer.start()
        assert _wait_until(
            lambda: embed_seam._collector is not None
            and len(embed_seam._collector._write_queue) >= 1)
        # Give the collector a moment to enter the overload yield; it must not
        # start the write chunk while the host is reported starved.
        time.sleep(0.05)
        assert backing.calls == [], (
            "the write lane started a chunk while host overload was reported")

        query_started = time.monotonic()
        query_vec = embed_seam.encode_query("q")
        query_elapsed = time.monotonic() - query_started
        assert query_vec == [1.0, float(ord("q"))]
        assert query_elapsed < 0.35, (
            f"query was throttled by overload yield: {query_elapsed:.3f}s")
        # The query beat the queued write and the write still has not started.
        assert backing.calls == [["q"]], backing.calls

        # Let the bounded yield expire and the write finish.
        overloaded["value"] = False
        writer.join(timeout=10.0)
        assert not writer.is_alive()
        assert "error" not in writer_out, writer_out
        assert backing.calls == [["q"], ["w1", "w2"]], backing.calls
        lane = embed_seam.seam_status()["write_lane"]
        assert lane["overload_yields"] >= 1
        assert lane["yield_wait_ms"]["n"] >= 1
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_host_overload_yield_toggle_and_monitoring_error_fail_open(
        monkeypatch):
    backing = _RecordingBacking()
    embed_seam.install_backing(backing)
    monkeypatch.setattr(
        "tortoise.monitoring.capacity_snapshot",
        lambda: {"reasons": ["load-above-cpus"]},
    )
    try:
        monkeypatch.setenv(embed_seam.ENV_WRITE_HOST_BACKPRESSURE, "0")
        monkeypatch.setenv(embed_seam.ENV_WRITE_YIELD_MS, "1000")
        rows = embed_seam.encode_texts(["a"], timeout_s=5.0)
        assert rows == [[1.0, float(ord("a"))]]
        assert embed_seam.seam_status()["write_lane"]["overload_yields"] == 0
        embed_seam.reset_seam()

        backing = _RecordingBacking()
        embed_seam.install_backing(backing)
        monkeypatch.delenv(embed_seam.ENV_WRITE_HOST_BACKPRESSURE)
        monkeypatch.setenv(embed_seam.ENV_WRITE_YIELD_MS, "1000")

        def _explode():
            raise RuntimeError("capacity unreadable")

        monkeypatch.setattr(
            "tortoise.monitoring.capacity_snapshot", _explode)
        rows = embed_seam.encode_texts(["b"], timeout_s=5.0)
        assert rows == [[1.0, float(ord("b"))]]
        assert embed_seam.seam_status()["write_lane"]["overload_yields"] == 0
        embed_seam.reset_seam()

        # Malformed snapshot shapes (non-iterable / unhashable reasons) must
        # also fail open without killing the collector thread.
        backing = _RecordingBacking()
        embed_seam.install_backing(backing)
        monkeypatch.setattr(
            "tortoise.monitoring.capacity_snapshot",
            lambda: {"reasons": 5})
        assert embed_seam.encode_texts(["c"], timeout_s=5.0) == [
            [1.0, float(ord("c"))]]
        monkeypatch.setattr(
            "tortoise.monitoring.capacity_snapshot",
            lambda: {"reasons": [{"unhashable": True}]})
        assert embed_seam.encode_texts(["d"], timeout_s=5.0) == [
            [1.0, float(ord("d"))]]
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_independent_external_write_backing_bypasses_local_onnx(
        monkeypatch):
    """Writes go over HTTP while a local query encode is blocked in ONNX."""
    class _BlockingModel:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []
            self.entered = threading.Event()
            self.release = threading.Event()

        def encode(self, texts):
            self.calls.append(list(texts))
            self.entered.set()
            if not self.release.wait(10.0):
                raise AssertionError("test never released query encode")
            return np.array([[1.0, 2.0] for _ in texts], dtype=np.float32)

    model = _BlockingModel()
    monkeypatch.setattr(
        embeddings.EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: model))
    monkeypatch.setattr("tortoise.embeddings.ensure_embed_threads", lambda: None)
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_INPROCESS)
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_TOKEN, "fallback-token")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_MODEL, "fallback-model")
    with _EmbedServer() as server:
        monkeypatch.setenv(embed_seam.ENV_WRITE_EXTERNAL_URL, server.url)
        monkeypatch.setenv(embed_seam.ENV_WRITE_CHUNK_SIZE, "1")
        query_out: dict = {}

        def _query():
            try:
                query_out["value"] = embed_seam.encode_query("q")
            except BaseException as exc:  # pragma: no cover — asserted below
                query_out["error"] = exc

        reader = threading.Thread(target=_query, daemon=True)
        reader.start()
        try:
            assert model.entered.wait(10.0)
            # Query is blocked INSIDE local ONNX; the external write must not
            # wait behind it (no queueing on the local collector).
            rows = embed_seam.encode_texts(["a", "b"], timeout_s=5.0)
            assert rows == [[9.0, 8.0], [9.0, 8.0]]
            assert model.calls == [["q"]], (
                "the write path fell back to the local model instead of HTTP")
            # Bounded chunking still applies to the direct HTTP lane.
            assert len(server.requests) == 2
            for authorization, body in server.requests:
                # Write-specific URL with query-level token/model fallback.
                assert authorization == "Bearer fallback-token"
                assert body["model"] == "fallback-model"
            assert [body["texts"] for _, body in server.requests] == [
                ["a"], ["b"]]
            assert reader.is_alive(), (
                "the external write waited for the blocked local query encode")
        finally:
            model.release.set()
            reader.join(timeout=10.0)
        assert not reader.is_alive()
        assert query_out.get("value") == [1.0, 2.0], query_out
        lane = embed_seam.seam_status()["write_lane"]
        assert lane["backing"] == embed_seam.BACKING_EXTERNAL
        assert lane["independent"] is True
        assert lane["chunks"] == 2
        assert lane["chunk_sizes"]["max"] == 1.0
    embed_seam.reset_seam()


def test_external_write_backing_fails_closed_and_armed_process_refuses(
        monkeypatch):
    local_calls: list[list[str]] = []

    class _LocalModel:
        def encode(self, texts):
            local_calls.append(list(texts))
            return np.array([[1.0, 1.0] for _ in texts], dtype=np.float32)

    monkeypatch.setattr(
        embeddings.EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: _LocalModel()))
    monkeypatch.setattr("tortoise.embeddings.ensure_embed_threads", lambda: None)
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_INPROCESS)
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.delenv(embed_seam.ENV_WRITE_EXTERNAL_URL, raising=False)
    monkeypatch.delenv(embed_seam.ENV_EXTERNAL_URL, raising=False)
    try:
        with pytest.raises(RuntimeError, match="TORTOISE_EMBED_WRITE_EXTERNAL_URL"):
            embed_seam.encode_texts(["x"], timeout_s=5.0)
        assert local_calls == [], (
            "a dead external write backing silently fell back to in-process")
        assert "unset" in (embed_seam.last_decline() or "")
        assert embed_seam.seam_status()["write_lane"]["declines"] >= 1

        # #5275: an armed process must REFUSE when the independent external
        # write backing declines, not return a silent [None] * n.
        from tortoise.exceptions import EmbedderUnavailableError

        monkeypatch.setenv("TORTOISE_EMBEDDING_MODEL_REQUIRED", "1")
        with pytest.raises(EmbedderUnavailableError):
            embeddings.compute_embeddings(["a", "b"])
        assert local_calls == []
    finally:
        embed_seam.reset_seam()


def test_compute_embeddings_uses_write_backing_for_local_availability(
        monkeypatch):
    """Availability/refusal decisions follow WRITE backing, not query backing."""
    monkeypatch.setattr(
        embeddings.EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: None))
    called = {"n": 0}

    def _never(texts, **kwargs):
        called["n"] += 1
        raise AssertionError("encode_texts called for a local write backing")

    real_encode_texts = embed_seam.encode_texts
    monkeypatch.setattr(embed_seam, "encode_texts", _never)
    # Query is external, WRITE is inprocess -> local availability check fires.
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_INPROCESS)
    assert embeddings.compute_embeddings(["a", "b"]) == [None, None]
    assert called["n"] == 0
    monkeypatch.setattr(embed_seam, "encode_texts", real_encode_texts)

    # Query is inprocess, WRITE is external -> local model absence is irrelevant.
    embed_seam.reset_seam()
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_INPROCESS)
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_EXTERNAL)
    with _EmbedServer() as server:
        monkeypatch.setenv(embed_seam.ENV_WRITE_EXTERNAL_URL, server.url)
        rows = embeddings.compute_embeddings(["a", "b"])
    assert rows == [[9.0, 8.0], [9.0, 8.0]]
    embed_seam.reset_seam()

def test_independent_worker_write_ticket_uses_startup_budget(monkeypatch):
    """A cold independent worker write gets the boot budget, not 30 s."""
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_INPROCESS)
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_WORKER)
    bound = embed_seam.resolve_ticket_wait_s(30.0, write_lane=True)
    assert bound >= embed_seam.DEFAULT_WORKER_STARTUP_S
    assert embed_seam.resolve_ticket_wait_s(30.0) < (
        embed_seam.DEFAULT_WORKER_STARTUP_S)


def test_write_ready_gate_follows_write_backing(monkeypatch):
    """A booting QUERY lane must not decline a write served by an external backing."""
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_WORKER)
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.setattr(
        embeddings.EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: None))
    # The query backing is a booting worker; the write backing is external, so
    # no boot is on the write's path. Pre-fix the gate read the QUERY lane and
    # declined with `backing_cold`; the write must be ready.
    assert embed_seam.backing_booting() is True
    assert embeddings.EmbeddingModel.await_write_ready_reason(0.01) is None


def test_an_inprocess_write_lane_still_allows_the_local_warmup(monkeypatch):
    """A remote QUERY lane must not suppress warm-up for an inprocess WRITE lane."""
    from tortoise import sdk

    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_WORKER)
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_INPROCESS)
    # This process runs the write lane's forward pass, so engine init warms it.
    assert sdk._embedder_engine_kick_allowed() is True
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_EXTERNAL)
    assert sdk._embedder_engine_kick_allowed() is False


def test_a_write_behind_a_booting_query_batch_gets_the_boot_budget(monkeypatch):
    """A write queued behind a query batch paying a worker boot must not time out early."""
    entered = threading.Event()
    release = threading.Event()

    class _SlowQueryBacking:
        name = "slow-query"

        def encode(self, texts, *, timeout_s=None):
            entered.set()
            assert release.wait(10.0)
            return [[1.0, 1.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    class _FastWriteBacking:
        name = "fast-write"

        def encode(self, texts, *, timeout_s=None):
            return [[2.0, 2.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    slow, fast = _SlowQueryBacking(), _FastWriteBacking()
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_WORKER)
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_INPROCESS)
    monkeypatch.setattr(embed_seam, "active_backing", lambda *a, **k: slow)
    monkeypatch.setattr(embed_seam, "active_write_backing",
                        lambda *a, **k: fast)
    monkeypatch.setattr(embed_seam, "backing_booting",
                        lambda *a, **k: not release.is_set())
    # The independent inprocess write backing is itself not booting.
    assert embed_seam.write_backing_booting() is False

    collector = embed_seam._collector_for()
    q_out: dict = {}
    w_out: dict = {}

    def _query():
        try:
            q_out["rows"] = collector.submit("q", timeout_s=5.0)
        except BaseException as exc:
            q_out["error"] = exc

    def _write():
        try:
            w_out["rows"] = embed_seam.encode_texts(["w"], timeout_s=0.5)
        except BaseException as exc:
            w_out["error"] = exc

    query_thread = threading.Thread(target=_query, daemon=True)
    query_thread.start()
    assert entered.wait(10.0)
    write_thread = threading.Thread(target=_write, daemon=True)
    write_thread.start()
    # Pre-fix the write valve was timeout_s + slack (~1.5 s); hold the query
    # batch past it to prove the write is sized for the boot phase instead.
    time.sleep(2.0)
    assert "error" not in w_out, w_out
    release.set()
    query_thread.join(timeout=10.0)
    write_thread.join(timeout=10.0)
    assert not query_thread.is_alive() and not write_thread.is_alive()
    assert "error" not in q_out, q_out
    assert "error" not in w_out, w_out
    assert w_out["rows"] == [[2.0, 2.0]]


def test_a_write_preempted_by_a_later_booting_query_gets_the_boot_budget(
        monkeypatch):
    """A query that arrives AFTER a write is queued and starts a boot must not time it out."""
    q1_entered = threading.Event()
    release_q1 = threading.Event()
    q2_entered = threading.Event()
    release_q2 = threading.Event()
    booting = {"on": False}

    class _QueryBacking:
        name = "query"
        calls = 0

        def encode(self, texts, *, timeout_s=None):
            type(self).calls += 1
            if type(self).calls == 1:
                q1_entered.set()
                assert release_q1.wait(10.0)
                return [[1.0, 1.0] for _ in texts]
            q2_entered.set()
            assert release_q2.wait(10.0)
            return [[3.0, 3.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    class _WriteBacking:
        name = "write"

        def encode(self, texts, *, timeout_s=None):
            return [[2.0, 2.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_WORKER)
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_INPROCESS)
    monkeypatch.setenv(embed_seam.ENV_TIMEOUT_S, "0.5")
    monkeypatch.setattr(embed_seam, "active_backing",
                        lambda *a, **k: _QueryBacking())
    monkeypatch.setattr(embed_seam, "active_write_backing",
                        lambda *a, **k: _WriteBacking())
    monkeypatch.setattr(embed_seam, "backing_booting",
                        lambda *a, **k: booting["on"])
    assert embed_seam.write_backing_booting() is False

    collector = embed_seam._collector_for()
    q_out: dict = {}
    w_out: dict = {}

    def _query(key):
        try:
            q_out[key] = collector.submit(key, timeout_s=5.0)
        except BaseException as exc:
            q_out[key] = exc

    def _write():
        try:
            w_out["rows"] = embed_seam.encode_texts(["w"], timeout_s=0.5)
        except BaseException as exc:
            w_out["error"] = exc

    q1 = threading.Thread(target=_query, args=("q1",), daemon=True)
    q1.start()
    assert q1_entered.wait(10.0)
    write_thread = threading.Thread(target=_write, daemon=True)
    write_thread.start()
    # The write is now queued behind q1 and has already sampled its valve.
    booting["on"] = True
    q2 = threading.Thread(target=_query, args=("q2",), daemon=True)
    q2.start()
    assert _wait_until(lambda: len(collector._query_queue) >= 1)
    release_q1.set()
    assert q2_entered.wait(10.0)
    # Hold the preempting query's boot past the write's initial 1.5 s valve.
    time.sleep(2.0)
    assert "error" not in w_out, w_out
    release_q2.set()
    for thread in (q1, q2, write_thread):
        thread.join(timeout=10.0)
        assert not thread.is_alive()
    assert "error" not in w_out, w_out
    assert w_out["rows"] == [[2.0, 2.0]]


def test_a_local_write_chunk_is_never_abandoned_at_the_ticket_valve(monkeypatch):
    """Once fired, a local write chunk waits for its uninterruptible forward pass."""
    class _SlowInProcessBacking:
        name = "inprocess"

        def encode(self, texts, *, timeout_s=None):
            time.sleep(0.25)
            return [[4.0, 5.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    # Shrink the slack so the pre-fix encode timer (timeout_s + slack) fires
    # while the still-healthy backing is encoding.
    monkeypatch.setattr(embed_seam, "_TICKET_WAIT_SLACK_S", 0.0)
    embed_seam.reset_seam()
    embed_seam.install_backing(_SlowInProcessBacking())
    try:
        rows = embed_seam.encode_texts(["a"], timeout_s=0.05)
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()
    assert rows == [[4.0, 5.0]]


def test_a_configured_write_yield_longer_than_the_request_budget_is_not_a_timeout(
        monkeypatch):
    """The pre-fire valve includes the host-overload yield the chunk may pay."""
    class _FastBacking:
        name = "inprocess"

        def encode(self, texts, *, timeout_s=None):
            return [[1.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    monkeypatch.setattr(embed_seam, "_TICKET_WAIT_SLACK_S", 0.0)
    monkeypatch.setenv(embed_seam.ENV_WRITE_HOST_BACKPRESSURE, "1")
    monkeypatch.setenv(embed_seam.ENV_WRITE_YIELD_MS, "150")
    monkeypatch.setattr(embed_seam, "_write_host_overloaded", lambda: True)
    embed_seam.reset_seam()
    embed_seam.install_backing(_FastBacking())
    try:
        started = time.monotonic()
        rows = embed_seam.encode_texts(["w"], timeout_s=0.05)
        elapsed = time.monotonic() - started
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()
    assert rows == [[1.0]]
    assert elapsed >= 0.10, f"yield did not run: {elapsed:.3f}s"


def test_an_independent_worker_write_boot_does_not_stall_a_live_query(
        monkeypatch):
    """A write on an independent worker process must not block the query collector."""
    write_entered = threading.Event()
    release_write = threading.Event()

    class _QueryBacking:
        name = "inprocess"

        def encode(self, texts, *, timeout_s=None):
            return [[1.0, 1.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    class _BlockingWorkerWriteBacking:
        name = "worker"

        def encode(self, texts, *, timeout_s=None):
            write_entered.set()
            assert release_write.wait(10.0)
            return [[2.0, 2.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_INPROCESS)
    monkeypatch.setenv(embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_WORKER)
    monkeypatch.setenv(embed_seam.ENV_TIMEOUT_S, "5")
    monkeypatch.setattr(embed_seam, "active_backing",
                        lambda *a, **k: _QueryBacking())
    monkeypatch.setattr(embed_seam, "active_write_backing",
                        lambda *a, **k: _BlockingWorkerWriteBacking())
    embed_seam.reset_seam()
    w_out: dict = {}

    def _write():
        try:
            w_out["rows"] = embed_seam.encode_texts(["w"], timeout_s=5.0)
        except BaseException as exc:
            w_out["error"] = exc

    writer = threading.Thread(target=_write, daemon=True)
    writer.start()
    try:
        assert write_entered.wait(10.0)
        q_out: dict = {}

        def _query():
            try:
                q_out["rows"] = embed_seam.encode_query("q")
            except BaseException as exc:
                q_out["error"] = exc

        reader = threading.Thread(target=_query, daemon=True)
        started = time.monotonic()
        reader.start()
        reader.join(timeout=3.0)
        elapsed = time.monotonic() - started
        assert not reader.is_alive(), (
            "the live query was stalled behind the write worker's boot")
        assert "error" not in q_out, q_out
        assert q_out["rows"] == [1.0, 1.0]
        assert elapsed < 2.0, elapsed
    finally:
        release_write.set()
        writer.join(timeout=10.0)
        embed_seam.reset_seam()
    assert not writer.is_alive()
    assert w_out.get("rows") == [[2.0, 2.0]]


def test_a_query_behind_a_shared_worker_write_boot_gets_the_write_call_budget(
        monkeypatch):
    """A query behind a booting shared-worker write chunk waits out boot + request."""
    write_entered = threading.Event()
    release_write = threading.Event()

    class _QueryBacking:
        name = "worker"

        def encode(self, texts, *, timeout_s=None):
            time.sleep(0.7)  # this query batch's own post-fire call budget
            return [[1.0, 1.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    class _WriteBacking:
        name = "worker"

        def encode(self, texts, *, timeout_s=None):
            write_entered.set()
            assert release_write.wait(10.0)
            return [[2.0, 2.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_WORKER)
    monkeypatch.delenv(embed_seam.ENV_WRITE_BACKING, raising=False)
    monkeypatch.setenv(embed_seam.ENV_WORKER_STARTUP_S, "1.0")
    monkeypatch.setenv(embed_seam.ENV_TIMEOUT_S, "0.8")
    monkeypatch.setattr(embed_seam, "_TICKET_WAIT_SLACK_S", 0.0)
    monkeypatch.setattr(embed_seam, "backing_booting", lambda *a, **k: True)
    monkeypatch.setattr(embed_seam, "active_backing",
                        lambda *a, **k: _QueryBacking())
    monkeypatch.setattr(embed_seam, "active_write_backing",
                        lambda *a, **k: _WriteBacking())
    embed_seam.reset_seam()
    w_out: dict = {}
    q_out: dict = {}

    def _write():
        try:
            w_out["rows"] = embed_seam.encode_texts(["w"], timeout_s=0.8)
        except BaseException as exc:
            w_out["error"] = exc

    def _query():
        try:
            q_out["rows"] = embed_seam.encode_query("q")
        except BaseException as exc:
            q_out["error"] = exc

    writer = threading.Thread(target=_write, daemon=True)
    writer.start()
    reader = None
    try:
        assert write_entered.wait(10.0)
        reader = threading.Thread(target=_query, daemon=True)
        reader.start()
        # Without the write call budget the query valve is boot(1.0) + window
        # (~0.02) = ~1.02 s; hold the write past it (boot + request = 1.3 s).
        time.sleep(1.3)
        release_write.set()
        writer.join(timeout=10.0)
        reader.join(timeout=10.0)
        assert not writer.is_alive() and not reader.is_alive()
        assert "error" not in q_out, q_out
        assert q_out["rows"] == [1.0, 1.0]
        assert w_out.get("rows") == [[2.0, 2.0]]
    finally:
        release_write.set()
        writer.join(timeout=10.0)
        if reader is not None:
            reader.join(timeout=10.0)
        embed_seam.reset_seam()


def test_a_retired_direct_write_backing_is_not_closed_under_its_encode(
        monkeypatch):
    """A lever retarget must not close a direct write backing mid-encode."""
    entered = threading.Event()
    release = threading.Event()

    class _Backing:
        name = "external"

        def __init__(self):
            self.closed = False

        def encode(self, texts, *, timeout_s=None):
            entered.set()
            assert release.wait(10.0)
            return [[1.0, 1.0] for _ in texts]

        def close(self):
            self.closed = True

        def describe(self):
            return {"backing": self.name}

    backing = _Backing()
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.setattr(embed_seam, "active_write_backing",
                        lambda *a, **k: backing)
    embed_seam.reset_seam()
    out: dict = {}

    def _write():
        try:
            out["rows"] = embed_seam.encode_texts(["a"], timeout_s=5.0)
        except BaseException as exc:
            out["error"] = exc

    writer = threading.Thread(target=_write, daemon=True)
    writer.start()
    try:
        assert entered.wait(10.0)
        embed_seam._close_replaced_write_backing(backing, None)
        assert backing.closed is False, (
            "the retired backing was closed under an in-flight direct write")
        release.set()
        writer.join(timeout=10.0)
        assert not writer.is_alive()
        assert out.get("rows") == [[1.0, 1.0]]
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not backing.closed:
            time.sleep(0.01)
        assert backing.closed is True, "the deferred close never ran"
    finally:
        release.set()
        writer.join(timeout=10.0)
        embed_seam.reset_seam()


def test_a_query_behind_a_warm_shared_write_chunk_gets_both_call_budgets(
        monkeypatch):
    """A query queued behind a warm write chunk waits out both call budgets."""
    write_entered = threading.Event()
    release_write = threading.Event()

    class _QueryBacking:
        name = "worker"

        def encode(self, texts, *, timeout_s=None):
            time.sleep(0.6)  # this query batch's own call budget
            return [[1.0, 1.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    class _WriteBacking:
        name = "worker"

        def encode(self, texts, *, timeout_s=None):
            write_entered.set()
            assert release_write.wait(10.0)
            return [[2.0, 2.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_WORKER)
    monkeypatch.delenv(embed_seam.ENV_WRITE_BACKING, raising=False)
    monkeypatch.setenv(embed_seam.ENV_TIMEOUT_S, "0.8")
    monkeypatch.setattr(embed_seam, "_TICKET_WAIT_SLACK_S", 0.0)
    monkeypatch.setattr(embed_seam, "backing_booting", lambda *a, **k: False)
    monkeypatch.setattr(embed_seam, "active_backing",
                        lambda *a, **k: _QueryBacking())
    monkeypatch.setattr(embed_seam, "active_write_backing",
                        lambda *a, **k: _WriteBacking())
    embed_seam.reset_seam()
    w_out: dict = {}
    q_out: dict = {}

    def _write():
        try:
            w_out["rows"] = embed_seam.encode_texts(["w"], timeout_s=0.8)
        except BaseException as exc:
            w_out["error"] = exc

    def _query():
        try:
            q_out["rows"] = embed_seam.encode_query("q")
        except BaseException as exc:
            q_out["error"] = exc

    writer = threading.Thread(target=_write, daemon=True)
    writer.start()
    reader = None
    try:
        assert write_entered.wait(10.0)
        reader = threading.Thread(target=_query, daemon=True)
        reader.start()
        # Write consumes 0.6 s of its 0.8 s budget, then the query's own encode
        # takes 0.6 s: total 1.2 s. Pre-fix the valve was 0.8 s (window +
        # timeout_s), so it timed out a healthy pair.
        time.sleep(0.6)
        release_write.set()
        writer.join(timeout=10.0)
        reader.join(timeout=10.0)
        assert not writer.is_alive() and not reader.is_alive()
        assert "error" not in q_out, q_out
        assert q_out["rows"] == [1.0, 1.0]
        assert w_out.get("rows") == [[2.0, 2.0]]
    finally:
        release_write.set()
        writer.join(timeout=10.0)
        if reader is not None:
            reader.join(timeout=10.0)
        embed_seam.reset_seam()


def test_write_lane_reports_independent_for_inherited_external_backing(
        monkeypatch):
    """An external write lane is independent even when it inherits the query lever."""
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.delenv(embed_seam.ENV_WRITE_BACKING, raising=False)
    embed_seam.reset_seam()
    assert embed_seam.seam_status()["write_lane"]["independent"] is True


def test_a_write_boot_probe_error_does_not_kill_the_collector_or_pin_the_flag(
        monkeypatch):
    """A failing boot probe is 'not booting', not a dead collector or stuck flag."""
    class _FastBacking:
        name = "inprocess"

        def encode(self, texts, *, timeout_s=None):
            return [[1.0, 2.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    monkeypatch.setattr(embed_seam, "_TICKET_WAIT_SLACK_S", 0.0)
    embed_seam.reset_seam()
    embed_seam.install_backing(_FastBacking())
    try:
        # Probe raises at the pop: pre-fix this escaped _collect and killed the
        # collector thread, so the write timed out.
        monkeypatch.setattr(
            embed_seam, "write_backing_booting",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("probe boom")))
        rows = embed_seam.encode_texts(["w"], timeout_s=0.2)
        assert rows == [[1.0, 2.0]]
        collector = embed_seam._collector
        assert collector is not None
        assert collector._write_boot_in_flight is False

        # Probe says booting at the pop then raises in _fire_write: pre-fix the
        # flag stayed True forever, sizing later query valves for 600 s.
        calls = {"n": 0}
        observed: dict = {}

        def _flaky_probe(*a, **k):
            calls["n"] += 1
            # Call 1 is `resolve_ticket_wait_s` on the submitter thread, call 2
            # is the pop in `_collect`; call 3 is `_fire_write`.
            if calls["n"] <= 2:
                return True
            col = embed_seam._collector
            observed["flag_at_fire"] = (
                col._write_boot_in_flight if col is not None else None)
            raise RuntimeError("probe boom")

        monkeypatch.setattr(embed_seam, "write_backing_booting", _flaky_probe)
        rows = embed_seam.encode_texts(["w"], timeout_s=0.2)
        assert rows == [[1.0, 2.0]]
        assert observed.get("flag_at_fire") is True, (
            "the pop did not mark the booting write chunk in flight")
        assert collector._write_boot_in_flight is False
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_a_write_valve_is_bounded_under_sustained_query_traffic(monkeypatch):
    """A queued write must still time out when queries keep arriving."""
    class _FastBacking:
        name = "inprocess"

        def encode(self, texts, *, timeout_s=None):
            time.sleep(0.05)
            return [[1.0, 1.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_INPROCESS)
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_INPROCESS)
    monkeypatch.setenv(embed_seam.ENV_TIMEOUT_S, "0.2")
    monkeypatch.setattr(embed_seam, "_TICKET_WAIT_SLACK_S", 0.0)
    monkeypatch.setattr(embed_seam, "active_backing",
                        lambda *a, **k: _FastBacking())
    monkeypatch.setattr(embed_seam, "active_write_backing",
                        lambda *a, **k: _FastBacking())
    embed_seam.reset_seam()
    stop = threading.Event()

    import contextlib
    import itertools

    query_ids = itertools.count()

    def _hammer():
        # Distinct texts: the #17955 query cache intentionally serves repeated
        # identical queries without touching the collector, which would make
        # this test's "sustained query traffic" hammer a no-op.
        while not stop.is_set():
            with contextlib.suppress(BaseException):
                embed_seam.encode_query(f"q-{next(query_ids)}")

    hammers = [threading.Thread(target=_hammer, daemon=True)
               for _ in range(4)]
    for thread in hammers:
        thread.start()
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            embed_seam.encode_texts(["w"], timeout_s=0.2)
        elapsed = time.monotonic() - started
        assert elapsed < 3.0, (
            f"the write valve never fired under sustained query traffic: "
            f"{elapsed:.2f}s")
    finally:
        stop.set()
        for thread in hammers:
            thread.join(timeout=5.0)
        embed_seam.reset_seam()


def test_a_bounded_write_kicks_an_unconstructed_independent_worker_boot(
        monkeypatch):
    """A bounded write kicks an independent worker write boot instead of never booting it."""
    booted = threading.Event()

    class _FakeWorker:
        name = "worker"

        def startup_pending(self):
            return not booted.is_set()

        def _ensure_started(self, timeout_s):
            booted.set()
            return "/tmp/fake-worker.sock"

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_INPROCESS)
    monkeypatch.setenv(embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_WORKER)
    monkeypatch.setattr(embed_seam, "active_write_backing",
                        lambda *a, **k: _FakeWorker())
    embed_seam.reset_seam()
    try:
        reason = embeddings.EmbeddingModel.await_write_ready_reason(0.01)
        assert reason == embeddings._WRITE_DECLINE_BACKING_COLD
        assert booted.wait(5.0), (
            "the bounded write declined without kicking the independent worker "
            "boot — it would never be constructed")
    finally:
        embed_seam.reset_seam()


def test_a_write_backing_kick_is_tracked_so_a_retire_does_not_block_on_its_boot(
        monkeypatch):
    """A kicked worker boot must not block a concurrent retire close."""
    boot_started = threading.Event()
    release_boot = threading.Event()
    closed = threading.Event()

    class _SlowBootWorker:
        name = "worker"

        def startup_pending(self):
            return not release_boot.is_set()

        def _ensure_started(self, timeout_s):
            boot_started.set()
            assert release_boot.wait(10.0)
            return "/tmp/fake-worker.sock"

        def close(self):
            closed.set()

        def describe(self):
            return {"backing": self.name}

    fake = _SlowBootWorker()
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_INPROCESS)
    monkeypatch.setenv(embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_WORKER)
    monkeypatch.setattr(embed_seam, "active_write_backing",
                        lambda *a, **k: fake)
    embed_seam.reset_seam()
    try:
        embed_seam.kick_write_backing_boot()
        assert boot_started.wait(5.0)
        started = time.monotonic()
        embed_seam._close_replaced_write_backing(fake, None)
        elapsed = time.monotonic() - started
        assert elapsed < 0.5, (
            f"a retire blocked on the boot lock for {elapsed:.2f}s")
        assert not closed.is_set()
        release_boot.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not closed.is_set():
            time.sleep(0.01)
        assert closed.is_set(), "the deferred close never ran"
    finally:
        release_boot.set()
        embed_seam.reset_seam()


def test_a_bounded_write_does_not_kick_a_shared_worker_write_boot(monkeypatch):
    """A shared/inherited worker backing is the query lane's to boot."""
    booted = threading.Event()

    class _ShouldNotBeUsed:
        name = "worker"

        def _ensure_started(self, timeout_s):
            booted.set()
            return "/tmp/fake-worker.sock"

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_WORKER)
    monkeypatch.delenv(embed_seam.ENV_WRITE_BACKING, raising=False)
    monkeypatch.setattr(embed_seam, "backing_booting", lambda *a, **k: True)
    monkeypatch.setattr(embed_seam, "active_write_backing",
                        lambda *a, **k: _ShouldNotBeUsed())
    embed_seam.reset_seam()
    try:
        assert embeddings.EmbeddingModel.await_write_ready_reason(0.01) == (
            embeddings._WRITE_DECLINE_BACKING_COLD)
        assert not booted.wait(0.3), (
            "a bounded write kicked a shared worker boot it does not own")
    finally:
        embed_seam.reset_seam()


def test_an_inflight_direct_write_does_not_defer_another_backings_close(
        monkeypatch):
    """Closing an unrelated backing is not deferred by a write on another one."""
    started = threading.Event()
    release = threading.Event()

    class _Backing:
        name = "external"

        def __init__(self):
            self.closed = False
            self.closed_by: threading.Thread | None = None

        def encode(self, texts, *, timeout_s=None):
            started.set()
            assert release.wait(10.0)
            return [[1.0, 1.0] for _ in texts]

        def close(self):
            self.closed = True
            self.closed_by = threading.current_thread()

        def describe(self):
            return {"backing": self.name}

    busy, other = _Backing(), _Backing()
    monkeypatch.setenv(
        embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.setattr(embed_seam, "active_write_backing",
                        lambda *a, **k: busy)
    embed_seam.reset_seam()
    out: dict = {}

    def _write():
        try:
            out["rows"] = embed_seam.encode_texts(["a"], timeout_s=5.0)
        except BaseException as exc:
            out["error"] = exc

    writer = threading.Thread(target=_write, daemon=True)
    writer.start()
    try:
        assert started.wait(10.0)
        embed_seam._close_replaced_write_backing(other, None)
        assert other.closed is True, (
            "no direct write targets this backing, so it was not closed")
        assert other.closed_by is threading.current_thread(), (
            "an unrelated backing's close was deferred by another backing's "
            "in-flight direct write")
    finally:
        release.set()
        writer.join(timeout=10.0)
        embed_seam.reset_seam()


def test_direct_write_records_a_failed_chunk_sample_matching_the_collector(
        monkeypatch):
    """A direct write construction failure records the failed chunk, like the collector."""
    def _no_endpoint(*a, **k):
        raise RuntimeError("no endpoint")

    monkeypatch.setenv(embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.setattr(embed_seam, "active_write_backing", _no_endpoint)
    embed_seam.reset_seam()
    try:
        with pytest.raises(RuntimeError, match="no endpoint"):
            embed_seam.encode_texts(["a", "b"], timeout_s=1.0)
        lane = embed_seam.seam_status()["write_lane"]
        assert lane["submissions"] == 1
        assert lane["declines"] == 1
        assert lane["chunks"] == 1, (
            f"failed chunk recorded no chunk sample: {lane!r}")
    finally:
        embed_seam.reset_seam()


# ── #17024 — vendor-neutral formats, Cloudflare envelope, bounded retry ──────


class _FakeHTTPResponse:
    def __init__(self, payload) -> None:
        self._payload = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _install_fake_urlopen(monkeypatch, responder):
    calls: list[dict] = []

    def _urlopen(request, timeout=None):
        calls.append(json.loads(request.data.decode("utf-8")))
        return responder(len(calls), request, timeout)

    monkeypatch.setattr(embed_seam.urllib.request, "urlopen", _urlopen)
    return calls


def test_external_backing_request_formats_and_pooling(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_MODEL, "test-model")
    payload = {"vectors": [[1.0, 2.0], [3.0, 4.0]]}
    calls = _install_fake_urlopen(
        monkeypatch, lambda n, req, timeout: _FakeHTTPResponse(payload))
    backing = embed_seam.ExternalBacking()

    assert backing.encode(["a", "b"]) == [[1.0, 2.0], [3.0, 4.0]]
    assert calls[-1] == {"model": "test-model", "texts": ["a", "b"]}
    assert backing.describe()["format"] == "default"

    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "  OpenAI ")
    assert backing.encode(["a", "b"]) == [[1.0, 2.0], [3.0, 4.0]]
    assert calls[-1] == {"model": "test-model", "input": ["a", "b"]}
    assert backing.describe()["format"] == "openai"

    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "cloudflare")
    assert backing.encode(["a", "b"]) == [[1.0, 2.0], [3.0, 4.0]]
    assert calls[-1] == {"text": ["a", "b"], "pooling": "cls"}
    assert backing.describe()["format"] == "cloudflare"

    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_POOLING, "mean")
    assert backing.encode(["a", "b"]) == [[1.0, 2.0], [3.0, 4.0]]
    assert calls[-1] == {"text": ["a", "b"], "pooling": "mean"}

    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_POOLING, "none")
    assert backing.encode(["a", "b"]) == [[1.0, 2.0], [3.0, 4.0]]
    assert calls[-1] == {"text": ["a", "b"]}

    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_POOLING, "DEFAULT")
    assert backing.encode(["a", "b"]) == [[1.0, 2.0], [3.0, 4.0]]
    assert calls[-1] == {"text": ["a", "b"]}

    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "bogus")
    with pytest.raises(ValueError, match="bogus"):
        backing.encode(["a"])
    # /health describe() must stay safe even on a bad lever.
    assert backing.describe()["format"] == "bogus"


def test_external_backing_parses_cloudflare_envelope_and_surfaces_failure(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "cloudflare")
    payloads = iter([
        {"success": True, "result": {"data": [[1.0, 2.0], [3.0, 4.0]]}},
        {"success": False, "errors": [{"code": 1000, "message": "bad token"}]},
        {"success": True, "result": {"data": [[]]}},
    ])
    _install_fake_urlopen(
        monkeypatch,
        lambda n, req, timeout: _FakeHTTPResponse(next(payloads)))
    backing = embed_seam.ExternalBacking()
    assert backing.encode(["a", "b"]) == [[1.0, 2.0], [3.0, 4.0]]
    with pytest.raises(ValueError, match="bad token"):
        backing.encode(["a", "b"])
    with pytest.raises(ValueError, match="EMPTY vector"):
        backing.encode(["a"])


@pytest.mark.parametrize("code", [429, 502, 503, 504])
def test_external_backing_retries_transient_http_once(monkeypatch, code):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")

    def responder(n, request, timeout):
        if n == 1:
            raise urllib.error.HTTPError(
                request.full_url, code, "transient", {},
                io.BytesIO(b'{"error":"busy"}'))
        return _FakeHTTPResponse({"vectors": [[1.0, 2.0]]})

    calls = _install_fake_urlopen(monkeypatch, responder)
    assert embed_seam.ExternalBacking().encode(["a"]) == [[1.0, 2.0]]
    assert len(calls) == 2


def test_external_backing_retries_url_error_once(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")

    def responder(n, request, timeout):
        if n == 1:
            raise urllib.error.URLError("connection reset")
        return _FakeHTTPResponse({"vectors": [[1.0, 2.0]]})

    calls = _install_fake_urlopen(monkeypatch, responder)
    assert embed_seam.ExternalBacking().encode(["a"]) == [[1.0, 2.0]]
    assert len(calls) == 2


@pytest.mark.parametrize("code", [400, 401, 403, 404, 422])
def test_external_backing_never_retries_client_errors(monkeypatch, code):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")

    def responder(n, request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, code, "client error", {},
            io.BytesIO(b'{"error":"denied"}'))

    calls = _install_fake_urlopen(monkeypatch, responder)
    with pytest.raises(RuntimeError, match=f"HTTP {code}"):
        embed_seam.ExternalBacking().encode(["a"])
    assert len(calls) == 1


# ── #17024 — non-inprocess backings never load the local PyTorch model ───────


def _forbid_local_model(monkeypatch) -> None:
    def _explode(*args, **kwargs):
        raise AssertionError("EmbeddingModel.get() must not be called")

    monkeypatch.setattr(
        embeddings.EmbeddingModel, "get", classmethod(_explode))


def test_kind_index_default_encoder_uses_seam_when_not_inprocess(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    from tortoise.kind_index import _DefaultEncoder

    monkeypatch.setattr(
        embed_seam, "encode_read_texts",
        lambda texts, **kw: [[1.0, 0.0] for _ in texts])
    vecs, degraded = _DefaultEncoder().encode(["alpha", "beta"])
    assert vecs.shape == (2, 2)
    assert degraded is False

    monkeypatch.setattr(
        embed_seam, "encode_read_texts",
        lambda texts, **kw: [None for _ in texts])
    vecs, degraded = _DefaultEncoder().encode(["alpha", "beta"])
    assert degraded is True
    assert vecs.shape[0] == 2


def test_kind_classifier_external_backing_never_loads_local_model(
        monkeypatch, tmp_path):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    import tortoise.kind_index as ki
    import tortoise.value_extractor as ve
    from tortoise.kind_classifier import KindClassifier

    spec = {"core:Project": {"text": "project", "section": "objects"}}
    monkeypatch.setattr(ve, "compile_kind_index_spec", lambda **kw: spec)
    monkeypatch.setattr(ki, "DEFAULT_CACHE_DIR", tmp_path)
    key = ki.cache_key_for(spec)
    ki._evict_index(key)

    monkeypatch.setattr(
        embed_seam, "encode_read_texts",
        lambda texts, **kw: [[1.0, 0.0] for _ in texts])
    idx = KindClassifier._build_index(None)
    assert idx.degraded is False
    good_path = tmp_path / f"{key}.npz"
    assert good_path.exists()
    before = good_path.read_bytes()

    # A degraded external encode must neither overwrite the good npz nor
    # memo-pin the degraded build. Force the load miss so the build runs.
    def _fail(texts, **kw):
        raise RuntimeError("cloudflare down")

    monkeypatch.setattr(embed_seam, "encode_read_texts", _fail)
    monkeypatch.setattr(ki.KindIndex, "load", classmethod(lambda cls, *a, **k: None))
    ki._evict_index(key)
    degraded_idx = KindClassifier._build_index(None)
    assert degraded_idx.degraded is True
    assert ki._INDEX_CACHE.get(key) is None
    assert good_path.read_bytes() == before


def test_embeddings_encode_and_search_points_use_seam_when_not_inprocess(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    monkeypatch.setattr(
        embed_seam, "encode_read_texts",
        lambda texts, **kw: [[1.0, 0.0] for _ in texts])
    vecs, degraded = embeddings._encode(["a", "b"])
    assert vecs.shape == (2, 2)
    assert degraded is False

    def _rank(texts, **kw):
        return [[1.0, 0.0], [1.0, 0.0], [0.0, 1.0]] if len(texts) == 3 else [
            [1.0, 0.0] for _ in texts]

    monkeypatch.setattr(embed_seam, "encode_read_texts", _rank)
    hits = embeddings.search_points(
        "query", [{"id": "p1", "content": "alpha"},
                  {"id": "p2", "content": "beta"}])
    assert [hit["id"] for hit in hits] == ["p1"]
    assert hits[0]["score_arm"] == "vector"

    monkeypatch.setattr(
        embed_seam, "encode_read_texts",
        lambda texts, **kw: [None for _ in texts])
    vecs, degraded = embeddings._encode(["a", "b"])
    assert degraded is True
    assert vecs.shape[0] == 2


def test_fallback_snapshot_uses_seam_when_not_inprocess(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    from tortoise import fallback_snapshot as fs
    from tortoise.projection.entities import PUBLISHABLE_PAYLOAD_LABELS

    label = sorted(PUBLISHABLE_PAYLOAD_LABELS)[0]

    class _Result:
        def __init__(self, rows):
            self.result_set = rows

    class _Graph:
        def query(self, cypher, **kwargs):
            if "count(n)" in cypher:
                return _Result([[1]])
            return _Result([[
                "p1", "alpha", "Point", "active", False,
                "", False, "", "", [label],
            ]])

    class _Proj:
        g = _Graph()

    monkeypatch.setattr(
        embed_seam, "encode_read_texts",
        lambda texts, **kw: [[1.0, 0.0] for _ in texts])
    snap = fs.build_snapshot(_Proj())
    assert snap is not None
    assert snap["model_id"] == "seam:external"
    assert snap["doc_vecs"].shape == (1, 2)

    monkeypatch.setattr(
        embed_seam, "encode_query", lambda query, **kw: [1.0, 0.0])
    qv = fs._encode_query("query", snap)
    assert np.allclose(qv, [1.0, 0.0])

    monkeypatch.setattr(
        embed_seam, "encode_query", lambda query, **kw: None)
    assert fs._encode_query("query", snap) is None


def test_read_paths_use_query_backing_even_when_write_lane_is_inprocess(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.setenv(embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_INPROCESS)
    _forbid_local_model(monkeypatch)
    calls: list[list[str]] = []

    timeouts: list[float] = []

    class _ReadBacking:
        name = "external"

        def encode(self, texts, *, timeout_s=None):
            calls.append(list(texts))
            timeouts.append(timeout_s)
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(embed_seam, "active_backing", lambda: _ReadBacking())
    with embed_seam.query_encode_budget(0.4):
        vecs, degraded = embeddings._encode(["alpha", "beta"])
    assert vecs.shape == (2, 2)
    assert degraded is False
    assert calls == [["alpha", "beta"]]
    assert timeouts and timeouts[0] <= 0.4


def test_search_points_external_backing_honors_armed_refusal(monkeypatch):
    from tortoise.exceptions import EmbedderUnavailableError

    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.setenv("TORTOISE_EMBEDDING_MODEL_REQUIRED", "1")

    def _fail(texts, **kw):
        raise RuntimeError("remote down")

    monkeypatch.setattr(embed_seam, "encode_read_texts", _fail)
    with pytest.raises(EmbedderUnavailableError):
        embeddings.search_points(
            "query", [{"id": "p1", "content": "alpha"}])


def test_kind_classifier_rebuilds_spec_fitted_degraded_index(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    import tortoise.kind_index as ki
    from tortoise.kind_classifier import KindClassifier

    spec = {
        "core:Event": {"text": "meeting event schedule", "section": "events"},
        "core:Project": {"text": "project ticket workflow", "section": "objects"},
    }
    monkeypatch.setattr(ki, "_TFIDF", None)

    class _GoodEncoder:
        def encode(self, texts):
            return np.asarray(
                [[1.0, 0.0, 0.0, 0.0] if "event" in t
                 else [0.0, 1.0, 0.0, 0.0] for t in texts]), False

    good_index = ki.KindIndex.build(spec, encoder=_GoodEncoder(), persist=False)

    def _remote_down(texts, **kw):
        raise RuntimeError("cloudflare down")

    monkeypatch.setattr(embed_seam, "encode_read_texts", _remote_down)
    clf = KindClassifier(
        index=good_index, encoder=ki._DefaultEncoder(), model=None,
        llm_tail=False)
    out = clf.classify_items(
        [{"id": "e1", "type": "event", "text": "meeting event schedule"}])
    assert out["stats"]["classify_errors"] == 0
    assert out["assignments"]["e1"]["kind"] == "core:Event"
    assert out["assignments"]["e1"]["mode"] == "knn"


def test_kind_classifier_degraded_rebuild_makes_one_remote_call(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    import tortoise.kind_index as ki
    from tortoise.kind_classifier import KindClassifier

    spec = {
        "core:Event": {"text": "meeting event schedule", "section": "events"},
        "core:Project": {"text": "project ticket workflow", "section": "objects"},
    }

    class _GoodEncoder:
        def encode(self, texts):
            return np.asarray(
                [[1.0, 0.0, 0.0, 0.0] if "event" in t
                 else [0.0, 1.0, 0.0, 0.0] for t in texts]), False

    good_index = ki.KindIndex.build(spec, encoder=_GoodEncoder(), persist=False)
    calls = {"n": 0}

    def _flaky(texts, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("cloudflare down")
        # A transient recovery would be a different-width vector; the
        # classifier must never use it against the rebuilt degraded index.
        return [[9.0] * 600 for _ in texts]

    monkeypatch.setattr(embed_seam, "encode_read_texts", _flaky)
    clf = KindClassifier(
        index=good_index, encoder=ki._DefaultEncoder(), model=None,
        llm_tail=False)
    out = clf.classify_items(
        [{"id": "e1", "type": "event", "text": "meeting event schedule"}])
    assert calls["n"] == 1
    assert out["stats"]["classify_errors"] == 0
    assert out["assignments"]["e1"]["kind"] == "core:Event"

    # A transient healthy encode against the still-degraded injected index
    # must be re-encoded into the index's local space, not matmul-crashed.
    out2 = clf.classify_items(
        [{"id": "e2", "type": "event", "text": "meeting event schedule"}])
    assert calls["n"] == 2
    assert out2["stats"]["classify_errors"] == 0
    assert out2["assignments"]["e2"]["kind"] == "core:Event"


def test_kind_classifier_rebuilds_on_same_width_space_mismatch(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    import tortoise.kind_index as ki
    from tortoise.kind_classifier import KindClassifier

    spec = {
        "core:Event": {"text": "event", "section": "events"},
        "core:Project": {"text": "project", "section": "objects"},
    }

    class _GoodEncoder:
        def encode(self, texts):
            return np.asarray(
                [[1.0, 0.0] if "event" in t else [0.0, 1.0]
                 for t in texts]), False

    good_index = ki.KindIndex.build(spec, encoder=_GoodEncoder(), persist=False)
    assert good_index.vectors.shape == (2, 2)

    tv = ki.import_tfidf_vectorizer()()
    tv.fit(["event", "project"])
    monkeypatch.setattr(ki, "_TFIDF", tv)

    def _remote_down(texts, **kw):
        raise RuntimeError("down")

    monkeypatch.setattr(embed_seam, "encode_read_texts", _remote_down)
    clf = KindClassifier(
        index=good_index, encoder=ki._DefaultEncoder(), model=None,
        llm_tail=False)
    out = clf.classify_items(
        [{"id": "e1", "type": "event", "text": "event"}])
    assert clf.index.degraded is True
    assert out["stats"]["classify_errors"] == 0
    assert out["assignments"]["e1"]["kind"] == "core:Event"


def test_kind_classifier_recovers_to_healthy_preserving_installed_namespaces(
        monkeypatch, tmp_path):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    import tortoise.kind_index as ki
    import tortoise.value_extractor as ve
    from tortoise.kind_classifier import KindClassifier

    spec = {
        "core:Event": {"text": "meeting event schedule", "section": "events"},
        "core:Project": {"text": "project ticket workflow", "section": "objects"},
    }
    seen: list = []

    def _compile(**kw):
        seen.append(kw.get("installed_namespaces"))
        return spec

    monkeypatch.setattr(ve, "compile_kind_index_spec", _compile)
    monkeypatch.setattr(ki, "DEFAULT_CACHE_DIR", tmp_path)
    ki._clear_index_cache()
    state = {"up": True}

    def _encode(texts, **kw):
        if not state["up"]:
            raise RuntimeError("down")
        return [[1.0, 0.0] if "event" in t else [0.0, 1.0]
                for t in texts]

    monkeypatch.setattr(embed_seam, "encode_read_texts", _encode)
    try:
        clf = KindClassifier(
            model=None, installed_namespaces=["ns1"], llm_tail=False)
        assert clf.index.degraded is False
        assert seen[-1] == ["ns1"]

        state["up"] = False
        out1 = clf.classify_items(
            [{"id": "e1", "type": "event",
              "text": "meeting event schedule"}])
        assert clf.index.degraded is True
        assert seen[-1] == ["ns1"]
        assert out1["stats"]["classify_errors"] == 0

        state["up"] = True
        out2 = clf.classify_items(
            [{"id": "e2", "type": "event",
              "text": "meeting event schedule"}])
        assert clf.index.degraded is False
        assert seen[-1] == ["ns1"]
        assert out2["stats"]["classify_errors"] == 0
        assert out2["assignments"]["e2"]["kind"] == "core:Event"
    finally:
        ki._clear_index_cache()


def test_kind_classifier_does_not_widen_injected_subset_index(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    import tortoise.kind_index as ki
    import tortoise.value_extractor as ve
    from tortoise.kind_classifier import KindClassifier

    spec = {
        "core:Event": {"text": "meeting event schedule", "section": "events"},
    }

    class _GoodEncoder:
        def encode(self, texts):
            return np.asarray([[1.0, 0.0] for _ in texts]), False

    subset = ki.KindIndex.build(spec, encoder=_GoodEncoder(), persist=False)

    def _explode(**kw):
        raise AssertionError(
            "injected subset index must not recompile the full catalog")

    monkeypatch.setattr(ve, "compile_kind_index_spec", _explode)

    def _remote_down(texts, **kw):
        raise RuntimeError("down")

    monkeypatch.setattr(embed_seam, "encode_read_texts", _remote_down)
    clf = KindClassifier(
        index=subset, encoder=ki._DefaultEncoder(), model=None,
        llm_tail=False)
    out = clf.classify_items(
        [{"id": "e1", "type": "event", "text": "meeting event schedule"}])
    assert clf.index.degraded is True
    assert clf.index.kind_names == ["core:Event"]
    assert out["stats"]["classify_errors"] == 0
    assert out["assignments"]["e1"]["kind"] == "core:Event"


def test_degraded_index_build_never_races_on_global_tfidf(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    import tortoise.kind_index as ki

    def _remote_down(texts, **kw):
        raise RuntimeError("down")

    monkeypatch.setattr(embed_seam, "encode_read_texts", _remote_down)
    sentinel = object()
    monkeypatch.setattr(ki, "_TFIDF", sentinel)
    specs = [
        {"core:Event": {"text": "meeting event schedule",
                        "section": "events"}},
        {"core:Project": {"text": "project ticket workflow",
                          "section": "objects"}},
    ]
    results: list = [None, None]
    errors: list = []

    def _worker(i: int) -> None:
        try:
            results[i] = ki.build_degraded_index(specs[i])
        except BaseException as exc:  # pragma: no cover — asserted below
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,))
               for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)
        assert not thread.is_alive()
    assert not errors
    assert ki._TFIDF is sentinel
    assert results[0].nearest(
        results[0].encode_degraded(["meeting event schedule"])[0], k=1
    )[0][0] == "core:Event"
    assert results[1].nearest(
        results[1].encode_degraded(["project ticket workflow"])[0], k=1
    )[0][0] == "core:Project"

    ki._clear_index_cache()
    try:
        built = ki.KindIndex.build(specs[0], persist=False)
        assert built.degraded is True
        assert ki._TFIDF is sentinel
    finally:
        ki._clear_index_cache()


def test_read_paths_reject_non_finite_neural_vectors(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    monkeypatch.setattr(
        embed_seam, "encode_read_texts",
        lambda texts, **kw: [[float("nan"), 1.0] for _ in texts])
    vecs, degraded = embeddings._encode(["a", "b"])
    assert degraded is True
    assert np.isfinite(vecs).all()

    from tortoise.kind_index import _DefaultEncoder

    v, d = _DefaultEncoder().encode(["alpha"])
    assert d is True
    assert np.isfinite(v).all()


def test_encode_read_texts_bounds_a_slow_backing_wall_clock(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.setenv(embed_seam.ENV_WRITE_BACKING, embed_seam.BACKING_INPROCESS)
    release = threading.Event()

    class _SlowBacking:
        name = "worker"

        def encode(self, texts, *, timeout_s=None):
            release.wait(5.0)
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(embed_seam, "active_backing", lambda: _SlowBacking())
    try:
        started = time.monotonic()
        with pytest.raises(embed_seam.QueryEmbedBudgetExceeded):
            embed_seam.encode_read_texts(["alpha"], max_wait_s=0.1)
        assert time.monotonic() - started < 0.8
    finally:
        release.set()


def test_external_backing_chunks_cloudflare_batches(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "cloudflare")

    def responder(n, request, timeout):
        body = json.loads(request.data.decode("utf-8"))
        return _FakeHTTPResponse(
            {"result": {"data": [[1.0, 2.0] for _ in body["text"]]}})

    calls = _install_fake_urlopen(monkeypatch, responder)
    rows = embed_seam.ExternalBacking().encode(
        [f"t{i}" for i in range(114)])
    assert len(rows) == 114
    assert all(len(c["text"]) <= 32 for c in calls)
    assert sum(len(c["text"]) for c in calls) == 114

    # Cloudflare's 100-item cap binds even when max_batch is raised.
    calls.clear()
    monkeypatch.setenv(embed_seam.ENV_MAX_BATCH, "200")
    rows = embed_seam.ExternalBacking().encode(
        [f"t{i}" for i in range(114)])
    assert len(rows) == 114
    assert all(len(c["text"]) <= 100 for c in calls)
    assert [len(c["text"]) for c in calls] == [100, 14]


def test_external_backing_shared_deadline_expires_mid_batch(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")
    monkeypatch.setenv(embed_seam.ENV_MAX_BATCH, "1")

    def responder(n, request, timeout):
        time.sleep(0.12)
        return _FakeHTTPResponse({"vectors": [[1.0, 2.0]]})

    calls = _install_fake_urlopen(monkeypatch, responder)
    with pytest.raises(TimeoutError, match="deadline exceeded"):
        embed_seam.ExternalBacking().encode(["a", "b"], timeout_s=0.05)
    assert len(calls) == 1


def test_external_backing_stops_after_one_retry(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")

    def responder(n, request, timeout):
        raise urllib.error.URLError("still down")

    calls = _install_fake_urlopen(monkeypatch, responder)
    with pytest.raises(RuntimeError, match="unreachable"):
        embed_seam.ExternalBacking().encode(["a"], timeout_s=5.0)
    assert len(calls) == 2


def test_external_backing_skips_retry_when_deadline_is_close(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")

    def responder(n, request, timeout):
        raise urllib.error.URLError("down")

    calls = _install_fake_urlopen(monkeypatch, responder)
    with pytest.raises(RuntimeError, match="unreachable"):
        embed_seam.ExternalBacking().encode(["a"], timeout_s=0.2)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "first_error",
    [TimeoutError("read timed out"),
     http.client.RemoteDisconnected("closed"),
     urllib.error.URLError(TimeoutError("wrapped timeout"))],
)
def test_external_backing_retries_read_errors_once(monkeypatch, first_error):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")

    def responder(n, request, timeout):
        if n == 1:
            raise first_error
        return _FakeHTTPResponse({"vectors": [[1.0, 2.0]]})

    calls = _install_fake_urlopen(monkeypatch, responder)
    assert embed_seam.ExternalBacking().encode(["a"], timeout_s=5.0) == [
        [1.0, 2.0]]
    assert len(calls) == 2


def test_external_backing_preserves_timeout_error_after_retry(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")

    def responder(n, request, timeout):
        raise TimeoutError("socket timed out")

    calls = _install_fake_urlopen(monkeypatch, responder)
    with pytest.raises(TimeoutError, match="socket timed out"):
        embed_seam.ExternalBacking().encode(["a"], timeout_s=5.0)
    assert len(calls) == 2


def test_external_backing_unwraps_url_error_timeout(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")

    def responder(n, request, timeout):
        raise urllib.error.URLError(TimeoutError("wrapped timeout"))

    calls = _install_fake_urlopen(monkeypatch, responder)
    with pytest.raises(TimeoutError, match="wrapped timeout"):
        embed_seam.ExternalBacking().encode(["a"], timeout_s=5.0)
    assert len(calls) == 2


def test_encode_read_texts_runs_external_backing_inline_with_guard(monkeypatch):
    seen = {}

    class _InlineExternal(embed_seam.ExternalBacking):
        def encode(self, texts, *, timeout_s=None):
            seen["thread"] = threading.current_thread()
            seen["guard_busy"] = embed_seam._direct_writes_busy([self])
            return [[1.0, 2.0] for _ in texts]

    backing = _InlineExternal()
    monkeypatch.setattr(embed_seam, "active_backing", lambda: backing)
    rows = embed_seam.encode_read_texts(["a"], max_wait_s=1.0)
    assert rows == [[1.0, 2.0]]
    assert seen["thread"] is threading.current_thread()
    assert seen["guard_busy"] is True
    assert embed_seam._direct_writes_busy([backing]) is False


@pytest.mark.parametrize(
    ("row", "match"),
    [
        ("ab", "not a list"),
        ({"x": 1.0}, "not a list"),
        ((1.0, 2.0), "not a list"),
        ({1: 2.0}, "not a list"),
        ([True, 1.0], None),
        ([float("nan")], None),
        ([float("inf")], None),
        ([1.0, float("-inf")], None),
    ],
)
def test_external_vector_rejects_malformed_rows(row, match):
    if match is None:
        with pytest.raises(ValueError):
            embed_seam._external_vector(row, 0, "vectors")
    else:
        with pytest.raises(ValueError, match=match):
            embed_seam._external_vector(row, 0, "vectors")


def test_external_rows_rejects_jagged_widths():
    with pytest.raises(ValueError, match="jagged"):
        embed_seam._external_rows({"vectors": [[1.0, 2.0], [3.0]]})


def test_construct_write_external_uses_write_levers_with_query_fallback(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://query.test/embed")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_MODEL, "query-model")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "openai")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_POOLING, "mean")
    write = embed_seam._construct_write(embed_seam.BACKING_EXTERNAL)
    assert write.url() == "http://query.test/embed"
    assert write._format() == "openai"
    assert write._pooling() == "mean"
    assert write.describe()["model"] == "query-model"

    monkeypatch.setenv(
        embed_seam.ENV_WRITE_EXTERNAL_URL, "http://write.test/embed")
    monkeypatch.setenv(embed_seam.ENV_WRITE_EXTERNAL_MODEL, "write-model")
    monkeypatch.setenv(embed_seam.ENV_WRITE_EXTERNAL_FORMAT, "cloudflare")
    monkeypatch.setenv(embed_seam.ENV_WRITE_EXTERNAL_POOLING, "none")
    assert write.url() == "http://write.test/embed"
    assert write._format() == "cloudflare"
    assert write._pooling() == "none"
    assert write.describe()["model"] == "write-model"


def test_external_backing_cloudflare_sanitizes_empty_and_oversized_texts(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "cloudflare")
    calls = _install_fake_urlopen(
        monkeypatch,
        lambda n, request, timeout: _FakeHTTPResponse(
            {"result": {"data": [[1.0, 2.0]] * 3}}))
    long_text = " ".join(f"w{i}" for i in range(600))
    assert embed_seam.ExternalBacking().encode(
        ["", "   \n\t", long_text]) == [[1.0, 2.0]] * 3
    sent = calls[-1]["text"]
    assert sent[0] == " "
    assert sent[1] == " "
    assert len(sent[2].split()) == 350
    assert len(sent[2]) <= 1800


def test_default_encoder_punctuation_only_does_not_poison_global_tfidf(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    import tortoise.kind_index as ki
    from tortoise.kind_classifier import KindClassifier

    def _remote_down(texts, **kw):
        raise RuntimeError("down")

    monkeypatch.setattr(embed_seam, "encode_read_texts", _remote_down)
    monkeypatch.setattr(ki, "_TFIDF", None)

    vectors, degraded = ki._DefaultEncoder().encode(["---"])
    assert degraded is True
    assert vectors.shape == (1, 1)
    assert ki._TFIDF is None
    vectors, degraded = ki._DefaultEncoder().encode(
        ["meeting event schedule"])
    assert degraded is True
    assert ki._TFIDF is not None
    assert ki._TFIDF.transform(["meeting event schedule"]).shape[0] == 1

    spec = {
        "core:Event": {"text": "meeting event schedule", "section": "events"},
        "core:Project": {"text": "project ticket workflow", "section": "objects"},
    }

    class _GoodEncoder:
        def encode(self, texts):
            return np.asarray(
                [[1.0, 0.0] if "event" in t else [0.0, 1.0]
                 for t in texts]), False

    good_index = ki.KindIndex.build(spec, encoder=_GoodEncoder(), persist=False)
    clf = KindClassifier(
        index=good_index, encoder=ki._DefaultEncoder(), model=None,
        llm_tail=False)
    out = clf.classify_items(
        [{"id": "e1", "type": "event", "text": "meeting event schedule"}])
    assert clf.index.degraded is True
    assert out["stats"]["classify_errors"] == 0
    assert out["assignments"]["e1"]["kind"] == "core:Event"


def test_encode_read_texts_wraps_external_timeout_as_budget_exceeded(
        monkeypatch):
    class _TimingOutExternal(embed_seam.ExternalBacking):
        def encode(self, texts, *, timeout_s=None):
            raise TimeoutError("external embedding batch deadline exceeded")

    backing = _TimingOutExternal()
    monkeypatch.setattr(embed_seam, "active_backing", lambda: backing)
    with pytest.raises(embed_seam.QueryEmbedBudgetExceeded):
        embed_seam.encode_read_texts(["a"], max_wait_s=0.5)
    decline = embed_seam.seam_status()["last_decline"]
    assert decline is not None
    assert "QueryEmbedBudgetExceeded" in decline
    assert embed_seam._direct_writes_busy([backing]) is False


def test_external_backing_cloudflare_truncates_unspaced_text(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "http://example.test/embed")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "cloudflare")
    calls = _install_fake_urlopen(
        monkeypatch,
        lambda n, request, timeout: _FakeHTTPResponse(
            {"result": {"data": [[1.0, 2.0], [1.0, 2.0]]}}))
    assert embed_seam.ExternalBacking().encode(
        ["", "x" * 3000]) == [[1.0, 2.0], [1.0, 2.0]]
    sent = calls[-1]["text"]
    assert sent[0] == " "
    assert 0 < len(sent[1]) <= 1800


@pytest.mark.parametrize("row", [["1.0", 2.0], [10**400, 2.0]])
def test_external_vector_rejects_strings_and_overflow(row):
    with pytest.raises(ValueError):
        embed_seam._external_vector(row, 0, "vectors")


def test_kind_index_build_never_persists_degraded_and_encodes_edge_texts(
        monkeypatch, tmp_path):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    import tortoise.kind_index as ki

    spec = {
        "core:Event": {"text": "meeting event schedule", "section": "events"},
        "core:Project": {"text": "project ticket workflow", "section": "objects"},
    }
    key = ki.cache_key_for(spec)
    target = tmp_path / f"{key}.npz"

    class _GoodEncoder:
        def encode(self, texts):
            return np.asarray(
                [[1.0, 0.0] if "event" in t else [0.0, 1.0]
                 for t in texts]), False

    good = ki.KindIndex.build(
        spec, encoder=_GoodEncoder(), persist=True, cache_dir=tmp_path)
    assert good.degraded is False
    assert target.exists()
    before = target.read_bytes()

    def _remote_down(texts, **kw):
        raise RuntimeError("down")

    monkeypatch.setattr(embed_seam, "encode_read_texts", _remote_down)
    ki._clear_index_cache()
    degraded = ki.KindIndex.build(spec, persist=True, cache_dir=tmp_path)
    assert degraded.degraded is True
    assert target.read_bytes() == before

    empty = degraded.encode_degraded([])
    assert empty.shape == (0, degraded.vectors.shape[1])
    none_rows = degraded.encode_degraded([None])
    assert none_rows.shape == (1, degraded.vectors.shape[1])
    ki._clear_index_cache()


def test_fallback_snapshot_encode_query_respects_tighter_query_budget(
        monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)
    from tortoise import fallback_snapshot as fs

    seen = {}

    def _fake_encode_query(query, *, max_wait_s=None):
        seen["max_wait_s"] = max_wait_s
        return [1.0, 0.0]

    monkeypatch.setattr(embed_seam, "encode_query", _fake_encode_query)
    snap = {"model_id": "seam:external"}
    with embed_seam.query_encode_budget(0.01):
        qv = fs._encode_query("query", snap)
    assert np.allclose(qv, [1.0, 0.0])
    assert seen["max_wait_s"] is not None
    assert seen["max_wait_s"] <= 0.01


def test_worker_backing_keeps_local_fallback_while_external_forbids_it(
        monkeypatch):
    """#17024: only BACKING_EXTERNAL bypasses local EmbeddingModel.get();
    BACKING_WORKER keeps the #16154 R4 local fallback path."""
    from tortoise import fallback_snapshot as fs
    from tortoise.projection.entities import PUBLISHABLE_PAYLOAD_LABELS

    label = sorted(PUBLISHABLE_PAYLOAD_LABELS)[0]

    class _Result:
        def __init__(self, rows):
            self.result_set = rows

    class _Graph:
        def query(self, cypher, **kwargs):
            if "count(n)" in cypher:
                return _Result([[1]])
            return _Result([[
                "p1", "alpha", "Point", "active", False,
                "", False, "", "", [label],
            ]])

    class _Proj:
        g = _Graph()

    local_calls: list[list[str]] = []

    class _FakeLocalModel:
        model_id = "local-test-model"

        def encode(self, texts, show_progress_bar=False):
            local_calls.append(list(texts))
            return np.array([[1.0, 2.0] for _ in texts], dtype=np.float32)

    monkeypatch.setattr("tortoise.embeddings.ensure_embed_threads", lambda: None)
    monkeypatch.setattr(embed_seam, "encode_read_texts", lambda texts, **kw: None)

    # Under BACKING_WORKER, both build_snapshot and _encode fall back to local.
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_WORKER)
    monkeypatch.setattr(
        embeddings.EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: _FakeLocalModel()))

    snap = fs.build_snapshot(_Proj())
    assert snap is not None
    assert snap["model_id"] == "local-test-model"
    assert np.allclose(snap["doc_vecs"], [[1.0, 2.0]])
    assert len(local_calls) == 1

    vecs, degraded = embeddings._encode(["beta"])
    assert degraded is False
    assert np.allclose(vecs, [[1.0, 2.0]])
    assert len(local_calls) == 2

    # Under BACKING_EXTERNAL, neither site may call EmbeddingModel.get().
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    _forbid_local_model(monkeypatch)

    ext_snap = fs.build_snapshot(_Proj())
    assert ext_snap is not None
    assert ext_snap["model_id"] is None

    ext_vecs, ext_degraded = embeddings._encode(["beta"])
    assert ext_degraded is True
    assert ext_vecs.shape[0] == 1
