"""#17955 — query-embed cache, adaptive zero-timer coalescing, external
resilience, and deferred record-derived write embeddings.

Four coarse behavioral guarantees:

1. A repeated/normalised interactive query is served from the bounded LRU/TTL
   cache with NO external HTTP call; the key isolates URL/model/pooling/format
   changes and the cache is strictly bounded by entries/bytes.
2. After consecutive singleton batches, the collector switches to zero-timer
   firing so an idle interactive read does not pay the fixed 20 ms window.
3. An external backing with too little remaining read budget fast-declines
   WITHOUT opening a doomed HTTP request (cached answers still win), and
   repeated transport failures open a fail-fast circuit that recovers after its
   cooldown.
4. Under ``TORTOISE_EMBED_WRITE_ASYNC=1`` an eligible derived record column is
   written as NULL first, deferred to the async write queue AFTER commit, and
   its vector lands through a guarded UPDATE; ``/health`` reports the queue
   counters (enqueued/completed/failed) and query cache hits.
"""
from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

from tortoise import embed_seam, embeddings, record_writer
from tortoise import hosted_api as hosted_api
from tortoise import skos_type_seeder


def _wait_until(predicate, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class _RecordingBacking:
    """A minimal in-process backing recording each encode call."""

    name = "recording"

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self._lock = threading.Lock()

    def encode(self, texts, *, timeout_s=None):
        with self._lock:
            self.calls.append(list(texts))
        return [[float(len(t)), float(ord(t[0]) if t else 0)] for t in texts]

    def close(self) -> None:
        return None

    def describe(self) -> dict:
        return {"backing": self.name}


def _external_backing_with(handler) -> embed_seam.ExternalBacking:
    backing = embed_seam.ExternalBacking()
    backing._http_client = httpx.Client(transport=httpx.MockTransport(handler))
    return backing


def test_query_cache_hits_bypass_http_isolate_identity_and_are_bounded(
        monkeypatch):
    calls: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        texts = body.get("texts") or body.get("input") or body.get("text")
        return httpx.Response(
            200, json={"vectors": [[float(len(t)), 1.0] for t in texts]})

    backing = _external_backing_with(_handler)
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "https://embed.test/v1")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_MODEL, "model-a")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "default")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_POOLING, "cls")
    monkeypatch.setenv(embed_seam.ENV_MAX_WAIT_MS, "0")
    monkeypatch.setattr(embed_seam, "_construct", lambda _name: backing)
    embed_seam.reset_seam()
    try:
        first = embed_seam.encode_query("hello   world")
        assert len(calls) == 1
        # Whitespace-normalised repeat: cache hit, no second HTTP call.
        second = embed_seam.encode_query(" hello world ")
        assert second == first and len(calls) == 1
        # A caller mutating its copy must not corrupt the cached vector.
        second[0] = 999.0
        assert embed_seam.encode_query("hello world") == first

        # Each identity component invalidates the cache.
        monkeypatch.setenv(embed_seam.ENV_EXTERNAL_MODEL, "model-b")
        embed_seam.encode_query("hello world")
        assert len(calls) == 2
        monkeypatch.setenv(embed_seam.ENV_EXTERNAL_POOLING, "mean")
        embed_seam.encode_query("hello world")
        assert len(calls) == 3
        monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "openai")
        embed_seam.encode_query("hello world")
        assert len(calls) == 4
        monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL,
                           "https://embed.test/v2")
        embed_seam.encode_query("hello world")
        assert len(calls) == 5

        # Strictly bounded: inserting beyond max_entries evicts LRU entries.
        monkeypatch.setenv(embed_seam.ENV_QUERY_CACHE_MAX_ENTRIES, "2")
        for index in range(6):
            embed_seam.encode_query(f"bounded query {index}")
        cache = embed_seam.seam_status()["latency"]["query_cache"]
        assert cache["entries"] <= 2, cache
        assert cache["evictions"] >= 1, cache
        assert cache["cache_hits"] >= 2, cache

        # Byte cap is enforced independently of the entry cap.
        monkeypatch.setenv(embed_seam.ENV_QUERY_CACHE_MAX_ENTRIES, "100")
        monkeypatch.setenv(embed_seam.ENV_QUERY_CACHE_MAX_BYTES, "4000")
        for index in range(8):
            embed_seam.encode_query("x" * 300 + str(index))
        cache = embed_seam.seam_status()["latency"]["query_cache"]
        assert cache["bytes"] <= 4000, cache
        assert cache["entries"] < 100, cache
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()
        backing.close()


def test_adaptive_zero_timer_fires_a_lone_query_without_the_window(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_MAX_WAIT_MS, "120")
    monkeypatch.setenv(embed_seam.ENV_COALESCE_IDLE_BATCHES, "1")
    backing = _RecordingBacking()
    embed_seam.install_backing(backing)
    try:
        started = time.monotonic()
        assert embed_seam.encode_query("warmup lone query") is not None
        first_elapsed = time.monotonic() - started
        assert first_elapsed >= 0.08, (
            "the first singleton batch must still honour the configured window")

        started = time.monotonic()
        assert embed_seam.encode_query("second lone query") is not None
        second_elapsed = time.monotonic() - started
        latency = embed_seam.seam_status()["latency"]
        assert latency["adaptive_zero_timer_batches"] >= 1, latency
        assert second_elapsed < 0.06, (
            f"adaptive zero-timer still paid the 120 ms window: "
            f"{second_elapsed:.3f}s")
        assert len(backing.calls) == 2
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_external_fast_decline_before_http_and_circuit_breaker(monkeypatch):
    calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"vectors": [[0.5, 0.75]]})

    backing = _external_backing_with(_handler)
    monkeypatch.setenv(embed_seam.ENV_BACKING, embed_seam.BACKING_EXTERNAL)
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "https://embed.test/v1")
    monkeypatch.setenv(embed_seam.ENV_MAX_WAIT_MS, "0")
    monkeypatch.setattr(embed_seam, "_construct", lambda _name: backing)
    embed_seam.reset_seam()
    try:
        # Too little remaining budget: fast-decline with no HTTP request.
        with pytest.raises(embed_seam.QueryEmbedBudgetExceeded) as excinfo:
            embed_seam.encode_query("late query", max_wait_s=0.05)
        assert "fast-decline" in str(excinfo.value).lower()
        assert calls == []
        status = embed_seam.seam_status()
        assert status["latency"]["priority"]["query_budget_declines"] >= 1
        with pytest.raises(embed_seam.QueryEmbedBudgetExceeded):
            embed_seam.encode_read_texts(["batch"], max_wait_s=0.05)
        assert calls == []

        # A cached answer still wins over the fast-decline gate.
        cached = embed_seam.encode_query("cached query", max_wait_s=1.0)
        assert cached == [0.5, 0.75] and len(calls) == 1
        assert embed_seam.encode_query("cached query", max_wait_s=0.01) == cached
        assert len(calls) == 1
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()
        backing.close()

    # Circuit breaker: consecutive transport failures open it; a call while
    # open issues NO network request; after cooldown a probe recovers it.
    transport_calls: list[str] = []
    fail = {"mode": "timeout"}

    def _breaker_handler(request: httpx.Request) -> httpx.Response:
        transport_calls.append("call")
        if fail["mode"] == "timeout":
            raise httpx.ReadTimeout("timed out")
        if fail["mode"] == "400":
            return httpx.Response(400, text="bad request")
        if fail["mode"] == "500":
            return httpx.Response(500, text="server error")
        return httpx.Response(200, json={"vectors": [[0.25, 0.5]]})

    breaker_backing = _external_backing_with(_breaker_handler)
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_CIRCUIT_FAILURES, "2")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_CIRCUIT_COOLDOWN_S, "0.08")
    monkeypatch.setattr(embed_seam, "_construct", lambda _name: breaker_backing)
    embed_seam.reset_seam()
    try:
        with pytest.raises(TimeoutError):
            embed_seam.encode_query("q1", max_wait_s=1.0)
        with pytest.raises(TimeoutError):
            embed_seam.encode_query("q2", max_wait_s=1.0)
        calls_before_open = len(transport_calls)
        assert calls_before_open >= 2
        with pytest.raises(RuntimeError) as open_err:
            embed_seam.encode_query("q3", max_wait_s=1.0)
        assert "circuit open" in str(open_err.value).lower()
        assert len(transport_calls) == calls_before_open, (
            "an open circuit issued a network call")
        assert breaker_backing.describe()["circuit"]["open"] is True

        time.sleep(0.1)
        fail["mode"] = "ok"
        assert embed_seam.encode_query("q4", max_wait_s=1.0) == [0.25, 0.5]
        circuit = breaker_backing.describe()["circuit"]
        assert circuit["open"] is False
        assert circuit["consecutive_failures"] == 0

        # A half-open probe answered with a non-429 4xx is reachability, not an
        # outage: the circuit must close rather than wedge as "probe in flight".
        fail["mode"] = "timeout"
        with pytest.raises(TimeoutError):
            embed_seam.encode_query("q5", max_wait_s=1.0)
        with pytest.raises(TimeoutError):
            embed_seam.encode_query("q6", max_wait_s=1.0)
        time.sleep(0.1)
        fail["mode"] = "400"
        with pytest.raises(RuntimeError) as bad_request:
            embed_seam.encode_query("q7", max_wait_s=1.0)
        assert "HTTP 400" in str(bad_request.value)
        assert breaker_backing.describe()["circuit"]["open"] is False
        fail["mode"] = "ok"
        assert embed_seam.encode_query("q8", max_wait_s=1.0) == [0.25, 0.5]

        # HTTP 500 is an endpoint outage (eligible for the circuit).
        fail["mode"] = "500"
        with pytest.raises(RuntimeError) as server_error:
            embed_seam.encode_query("q9", max_wait_s=1.0)
        assert "HTTP 500" in str(server_error.value)
        with pytest.raises(RuntimeError):
            embed_seam.encode_query("q10", max_wait_s=1.0)
        calls_before = len(transport_calls)
        with pytest.raises(RuntimeError) as open_500:
            embed_seam.encode_query("q11", max_wait_s=1.0)
        assert "circuit open" in str(open_500.value).lower()
        assert len(transport_calls) == calls_before
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()
        breaker_backing.close()


def test_external_post_json_bounds_connect_timeout(monkeypatch):
    captured: dict = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"vectors": [[1.0]]}

    class _Client:
        def post(self, url, *, content, headers, timeout):
            captured["timeout"] = timeout
            return _Resp()

    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_CONNECT_TIMEOUT_S, "0.4")
    backing = embed_seam.ExternalBacking()
    backing._http_client = _Client()
    payload = backing._post_json(
        "https://embed.test/v1", b"{}", {"content-type": "application/json"},
        timeout=5.0)
    assert payload == {"vectors": [[1.0]]}
    timeout = captured["timeout"]
    assert timeout.connect == pytest.approx(0.4)
    assert timeout.read == pytest.approx(5.0)


class _FakeCursor:
    def __init__(self, conn) -> None:
        self.conn = conn
        self.rowcount = 1
        self._last_row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))
        if "UPDATE public.object" in sql:
            self.rowcount = 1
        if "current_setting" in sql:
            self._last_row = (self.conn.org_id, False)

    def fetchone(self):
        return self._last_row

    def fetchall(self):
        return []

    def close(self) -> None:
        return None


class _FakeConnection:
    def __init__(self, org_id: str = "org-17955") -> None:
        self.org_id = org_id
        self.executed: list[tuple[str, object]] = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0

    def cursor(self):
        return _FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed += 1


def test_record_derived_embedding_defers_after_commit_and_lands_with_telemetry(
        monkeypatch):
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record/db")
    monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
    monkeypatch.setattr(
        embeddings.EmbeddingModel, "get", classmethod(lambda cls: object()))
    from tortoise.projection import entities as _entities

    monkeypatch.setattr(
        _entities, "_derived_mirror_required", lambda *_a, **_k: False)
    monkeypatch.setattr(
        skos_type_seeder, "record_type_schemes_seeded",
        lambda *a, **k: True)
    captured: dict = {}

    class _Report:
        events = 1
        statements = 1
        first_seq = 1
        last_seq = 1

    def _fake_replay(records, target, **kwargs):
        captured["derived"] = kwargs.get("derived")
        captured["live_write"] = kwargs.get("live_write")
        return _Report()

    monkeypatch.setattr(record_writer.record_projection, "replay", _fake_replay)
    encode_texts = []
    monkeypatch.setattr(
        embed_seam, "encode_texts",
        lambda texts, **kw: (
            encode_texts.append(list(texts))
            or [[0.25, 0.75] for _ in texts]))

    write_conn = _FakeConnection()
    update_conn = _FakeConnection()
    connections = iter([write_conn, update_conn])
    monkeypatch.setattr(
        record_writer, "_default_connect",
        lambda _dsn, **kw: next(connections))

    embed_seam.reset_seam()
    record = {
        "type": "ObjectRegistered",
        "ts": "2026-12-31T00:00:00Z",
        "id": "obj-17955-defer",
        "name": "deferred object",
    }
    try:
        with record_writer.use_record_tenant("org-17955", "graph-17955"):
            write = record_writer.write_live_record(
                record, durable=True, seq=None,
                tenant=("org-17955", "graph-17955"))
        assert write is not None and write.applied, write
        # The row was written with the derived column CLEARED, not encoded.
        assert captured["derived"] == {0: {"embedding": None}}
        assert encode_texts == [], "the record write encoded synchronously"
        assert len(write.deferred_embeddings) == 1

        # The live door's POST-COMMIT hook submitted the deferred job; wait for
        # the bounded async queue to land the vector through a guarded UPDATE.
        assert _wait_until(
            lambda: embed_seam.seam_status()["write_lane"]["async_queue"]
            ["completed"] >= 1, timeout_s=10.0)
        assert encode_texts == [["deferred object"]]
        updates = [
            (sql, params) for sql, params in update_conn.executed
            if "UPDATE public.object" in sql]
        assert updates, update_conn.executed
        sql, params = updates[-1]
        assert "embedding" in sql
        assert any("0.25" in str(value) for value in params)
        assert {"org-17955", "graph-17955", "obj-17955-defer"}.issubset(
            set(params))
        # The landing connection installed the RLS tenant GUC inside the same
        # transaction before the UPDATE, like the live record door.
        assert any("set_config('app.current_org_id'" in sql
                   for sql, _ in update_conn.executed)
        assert update_conn.commits == 1

        health = hosted_api._embed_seam_health()
        block = health["write_lane"]["async_queue"]
        assert block["enqueued"] >= 1 and block["completed"] >= 1
        assert "cache_hits" in health["latency"]["query_cache"]

        # A failed deferred encode is counted + disclosed, not silent.
        monkeypatch.setattr(
            embed_seam, "encode_texts",
            lambda texts, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
        record_writer._submit_deferred_record_embeddings(
            write.deferred_embeddings)
        assert _wait_until(
            lambda: embed_seam.seam_status()["write_lane"]["async_queue"]
            ["failed"] >= 1, timeout_s=10.0)
        failed = embed_seam.seam_status()["write_lane"]["async_queue"]
        assert failed["failed"] >= 1
        assert failed["last_error"]
    finally:
        embed_seam.shutdown_write_async(drain=True)
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_deferral_gate_mirror_and_required_sync_are_explicit(monkeypatch):
    from tortoise.projection import entities as _entities

    monkeypatch.setattr(
        _entities, "_derived_mirror_required", lambda *_a, **_k: False)
    monkeypatch.setenv("TORTOISE_EMBED_GATE", "1")
    # #5008 identifier-only text must NOT be deferred (the async encoder
    # bypasses encode_for_row's gate), while the same record's semantic text is.
    assert record_writer._record_embedding_deferrable(
        "ObjectRegistered", text="#4716", org_id="o",
        graph_id="g") is False
    assert record_writer._record_embedding_deferrable(
        "ObjectRegistered", text="semantic concept", org_id="o",
        graph_id="g") is True
    # Point truth and PointRevised are required-sync (#5004/#4208).
    assert "PointRevised" not in record_writer._RECORD_DEFERRABLE_EMBEDDINGS
    assert "PointAdded" not in record_writer._RECORD_DEFERRABLE_EMBEDDINGS
    # When the graph mirror is still required, the record column stays sync so
    # the deployment does not gain a second encode of the same text.
    monkeypatch.setattr(
        _entities, "_derived_mirror_required", lambda *_a, **_k: True)
    assert record_writer._record_embedding_deferrable(
        "ObjectRegistered", text="semantic concept", org_id="o",
        graph_id="g") is False


def test_deferred_record_submit_decline_falls_back_synchronously(monkeypatch):
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record/db")
    update_conn = _FakeConnection("org-fallback")

    def _no_second_connection(_dsn, **kw):
        raise AssertionError(
            "submit-decline fallback must reuse the post-commit connection, "
            "not borrow a second pool slot")

    monkeypatch.setattr(record_writer, "_default_connect",
                        _no_second_connection)
    monkeypatch.setattr(record_writer, "_deferred_sync_record_vector",
                        lambda _text: [0.5, 0.25])
    monkeypatch.setattr(
        embed_seam, "submit_write_async", lambda *a, **k: False)
    from tortoise import embed_write_queue as ewq

    plan = record_writer._DeferredRecordEmbedding(
        table="object", node_key="obj-fallback", text="fallback text",
        org_id="org-fallback", graph_id="graph-fallback",
        dsn="postgresql://record/db", record_type="ObjectRegistered")
    record_writer._submit_deferred_record_embeddings(
        [plan], fallback_conn=update_conn)
    updates = [(sql, params) for sql, params in update_conn.executed
               if "UPDATE public.object" in sql]
    assert updates, update_conn.executed
    assert any("0.5" in str(v) for v in updates[-1][1])
    assert ("record_object",
            "org-fallback:graph-fallback:obj-fallback") not in ewq._WRITE_GEN


def test_failed_claim_release_restores_prior_generation():
    from tortoise import embed_write_queue as ewq

    label, key = "record_object", "org-17955:graph-17955:obj-order"
    older = ewq.deferred_generation(label, key)
    newer = ewq.deferred_generation(label, key)
    assert ewq.is_current_generation(label, key, newer)
    # The newer row write failed/rolled back before commit: the older token is
    # restored as current rather than stranded behind the failed newest token.
    ewq.release_deferred_generation(
        label, key, generation=newer, failed=True)
    assert ewq.is_current_generation(label, key, older)
    ewq.release_deferred_generation(
        label, key, generation=older, failed=False)
    assert (label, key) not in ewq._WRITE_GEN

    # A completed newer write keeps its token authoritative while older work
    # is still outstanding, so an older vector still skips.
    older2 = ewq.deferred_generation(label, key)
    newer2 = ewq.deferred_generation(label, key)
    ewq.release_deferred_generation(
        label, key, generation=newer2, failed=False)
    assert not ewq.is_current_generation(label, key, older2)
    ewq.release_deferred_generation(
        label, key, generation=older2, failed=False)
    assert (label, key) not in ewq._WRITE_GEN


def test_borrowed_analytic_tx_keeps_record_embedding_sync_and_leaks_nothing(
        monkeypatch):
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record/db")
    monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
    monkeypatch.setattr(
        embeddings.EmbeddingModel, "get", classmethod(lambda cls: object()))
    from tortoise.projection import entities as _entities
    from tortoise import embed_write_queue as ewq

    monkeypatch.setattr(
        _entities, "_derived_mirror_required", lambda *_a, **_k: False)

    class _Report:
        events = 1
        statements = 1
        first_seq = 1
        last_seq = 1

    captured = {}
    monkeypatch.setattr(
        record_writer.record_projection, "replay",
        lambda records, target, **kw: (
            captured.update(kw) or _Report()))
    encode_texts = []
    monkeypatch.setattr(
        embed_seam, "encode_texts",
        lambda texts, **kw: (
            encode_texts.append(list(texts))
            or [[0.125, 0.375] for _ in texts]))
    monkeypatch.setattr(
        skos_type_seeder, "record_type_schemes_seeded", lambda *a, **k: True)
    conn = _FakeConnection("org-tx")
    record = {
        "type": "ObjectRegistered",
        "ts": "2026-12-31T00:00:00Z",
        "id": "obj-17955-tx",
        "name": "borrowed tx object",
    }
    embed_seam.reset_seam()
    try:
        with record_writer._use_analytic_tx_conn(
                conn, "org-tx", "graph-tx") as post_commit_hooks:
            write = record_writer.write_live_record(
                record, durable=True, seq=None,
                tenant=("org-tx", "graph-tx"))
        assert write is not None and write.applied, write
        assert write.deferred_embeddings == ()
        assert write.embedding_claims == ()
        assert ("record_object", "org-tx:graph-tx:obj-17955-tx") not in ewq._WRITE_GEN
        assert encode_texts == [["borrowed tx object"]]
        # The caller rolled the outer transaction back: no post-commit hooks
        # run, and there is no leaked generation entry to run them for.
        assert post_commit_hooks
    finally:
        embed_seam.shutdown_write_async(drain=True)
        embed_seam.install_backing(None)
        embed_seam.reset_seam()
