"""#16529 — D1 Option A Slice 2: bounded async write-embedding queue + HTTP server.

Pins:

* ``WriteEmbedQueue`` order, bounded-full non-silent rejection (``dropped_full``
  + ``on_decline``, and NO repair hint on a submit-time decline), backing-failure
  decline and shutdown-drop decline (accepted items, which DO emit the latched
  repair hint naming the two recovery tools), and shutdown drain;
* the additive ``write_lane.async_queue`` telemetry nested inside the existing
  ``write_lane`` block, with ``_EMBED_SEAM_HEALTH_KEYS`` unchanged;
* the opt-in deferred embedding hook on the derived ``:Subject`` / ``:Object``
  folds (sync default untouched) landing a vector through the canonical
  ``set_embedding_clause`` writer;
* the vendor-neutral stdlib HTTP embed server: ``POST /embed`` round-trip via
  real ``encode_texts`` + ``TORTOISE_EMBED_WRITE_BACKING=external``, plus
  400 / 401 / 413 / 503 fail-closed arms and ``GET /health``.
"""
from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

from tortoise import embed_seam, embed_write_queue, embeddings
from tortoise import hosted_api as ha
from tortoise.embed_http_server import EmbedHttpServer
from tortoise.embed_write_queue import WriteEmbedQueue


def _wait_until(predicate, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture(autouse=True)
def _fresh_repair_hint():
    embed_write_queue.reset_repair_hint()
    yield


@pytest.fixture(autouse=True)
def _loaded_local_embedder_for_fake_seam(monkeypatch):
    """These tests inject `embed_seam.encode_texts` while the default backing is
    in-process; the shared encoder's in-process precheck must see a loaded
    model (the real model is never used because encode_texts is patched)."""
    monkeypatch.setattr(embeddings.EmbeddingModel, "get",
                        classmethod(lambda cls: object()))
    embed_seam.reset_seam()
    embed_write_queue.reset_repair_hint()


class _GatedEmbed:
    """embed_fn that blocks the first call until released."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls: list[list[str]] = []
        self._lock = threading.Lock()

    def __call__(self, texts, **kwargs):
        with self._lock:
            self.calls.append(list(texts))
            first = len(self.calls) == 1
        if first:
            self.entered.set()
            if not self.release.wait(10.0):
                raise AssertionError("first encode was never released")
        return [[float(len(t)), float(ord(t[0]))] for t in texts]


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
        return [[float(len(t)), float(ord(t[0]))] for t in texts]

    def close(self) -> None:
        return None

    def describe(self) -> dict:
        return {"backing": self.name}


def _request(method: str, url: str, *, body: bytes | None = None,
             headers: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=body, method=method,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8")
        try:
            parsed = json.loads(payload)
        except Exception:
            parsed = {"raw": payload}
        return exc.code, parsed


def _post_embed(server: EmbedHttpServer, payload, *,
                token: str | None = None,
                raw: bytes | None = None) -> tuple[int, dict]:
    headers = {"content-type": "application/json"}
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    body = raw if raw is not None else json.dumps(payload).encode("utf-8")
    return _request("POST", server.embed_url, body=body, headers=headers)


# ── queue semantics ─────────────────────────────────────────────────────────


def test_queue_preserves_order_and_runs_callbacks():
    """FIFO order with MULTIPLE items actually queued behind a blocked first
    encode (so a LIFO `pop()` mutation is observable)."""
    started = threading.Event()
    release = threading.Event()
    encode_calls: list[list[str]] = []

    def _embed(texts):
        encode_calls.append(list(texts))
        if len(encode_calls) == 1:
            started.set()
            assert release.wait(5.0)
        return [[float(len(t)), float(ord(t[0]))] for t in texts]

    q = WriteEmbedQueue(max_queue=8, embed_fn=_embed)
    seen: list[tuple[list[str], list[list[float]]]] = []
    lock = threading.Lock()

    def _cb(texts):
        def on_vectors(rows):
            with lock:
                seen.append((list(texts), rows))
        return on_vectors

    try:
        assert q.submit(["a", "bb"], on_vectors=_cb(["a", "bb"]), label="t1")
        assert started.wait(10.0)
        assert q.submit(["ccc"], on_vectors=_cb(["ccc"]), label="t2")
        assert q.submit(["dddd"], on_vectors=_cb(["dddd"]), label="t3")
        assert q.stats()["queued"] == 2
        release.set()
        assert q.wait_for_drain(10.0)
        assert q.stop(drain=True)
        stats = q.stats()
        assert stats["completed"] == 3
        assert stats["failed"] == 0
        assert [texts for texts, _ in seen] == [["a", "bb"], ["ccc"], ["dddd"]]
        assert seen[0][1] == [[1.0, 97.0], [2.0, 98.0]]
    finally:
        release.set()
        q.stop(drain=False, timeout=2.0)


def test_full_queue_rejects_non_silently_and_reports_telemetry(caplog):
    """A full queue returns False, calls on_decline, counts dropped_full and
    exposes oldest_pending_s — and emits NO repair hint at submit time (the
    fold answers the decline with a synchronous encode)."""
    import logging

    gated = _GatedEmbed()
    q = WriteEmbedQueue(max_queue=1, embed_fn=gated)
    declines: list[str] = []
    accepted: list[list[str]] = []
    try:
        assert q.submit(["first"], on_vectors=lambda rows: None,
                        on_decline=declines.append, label="full-test")
        assert gated.entered.wait(10.0)
        # Worker is IN FLIGHT on the first item; the queue holds one pending item.
        assert q.submit(["second"], on_vectors=lambda rows: None,
                        on_decline=declines.append, label="full-test")
        with caplog.at_level(logging.WARNING):
            assert not q.submit(["third"], on_vectors=lambda rows: None,
                                on_decline=declines.append, label="full-test")
        assert declines == ["queue_full"], declines
        assert _wait_until(lambda: (q.stats()["oldest_pending_s"] or 0) > 0)
        stats = q.stats()
        assert stats["dropped_full"] == 1
        assert stats["queued"] == 1
        assert stats["in_flight"] == 1
        assert stats["enqueued"] == 2
        assert stats["oldest_pending_s"] is not None
        assert stats["oldest_pending_s"] > 0
        # A SUBMIT-time decline does NOT emit the "remain without a vector"
        # repair hint: the caller (the derived fold) answers it with a
        # synchronous encode, so the row is embedded (runbook §4.1.1e). The
        # hint is for accepted items that later fail (see the backing-failure
        # test below).
        assert "remain without a vector" not in caplog.text
        gated.release.set()
        assert q.wait_for_drain(10.0)
        accepted = gated.calls
        assert accepted == [["first"], ["second"]]
    finally:
        gated.release.set()
        q.stop(drain=False, timeout=2.0)


def test_backing_failure_declines_and_names_the_repair(caplog):
    import logging

    def _boom(texts):
        raise RuntimeError("backing exploded")

    q = WriteEmbedQueue(max_queue=4, embed_fn=_boom)
    declines: list[str] = []
    try:
        with caplog.at_level(logging.WARNING,
                             logger="tortoise.embed_write_queue"):
            assert q.submit(["x"], on_vectors=lambda rows: None,
                            on_decline=declines.append, label="fail-test")
            assert _wait_until(lambda: q.stats()["failed"] == 1)
        stats = q.stats()
        assert stats["completed"] == 0
        # `/health` publishes `last_error` unauthenticated: exception TYPE only,
        # while `on_decline` (in-process) still carries the detail.
        assert "RuntimeError" in (stats["last_error"] or "")
        assert "backing exploded" not in (stats["last_error"] or "")
        assert any("backing exploded" in d for d in declines), declines
        # The worker's own decline emits the latched repair hint (no manual
        # `_note_repair_hint` call): an ACCEPTED item that fails is vectorless.
        assert "tools/record_vector_backfill.py" in caplog.text
        assert "graph-scripts/backfill_embeddings.py" in caplog.text
    finally:
        q.stop(drain=False, timeout=2.0)


def test_queue_callbacks_run_in_the_submitters_context():
    """The worker runs `on_vectors` in the submitter's ContextVar context, so a
    deferred write inherits the fold's §17.1 write lane and the record tenant
    the #13610 mirror gate resolves through."""
    import contextvars

    carrier = contextvars.ContextVar("carrier", default=None)
    q = WriteEmbedQueue(
        max_queue=4, embed_fn=lambda texts: [[1.0] for _ in texts])
    seen: list[str | None] = []
    carrier.set("tenant-ctx")
    try:
        assert q.submit(["a"], on_vectors=lambda rows: seen.append(carrier.get()),
                        label="ctx")
        assert q.wait_for_drain(10.0)
        assert seen == ["tenant-ctx"]
    finally:
        assert q.stop(drain=True)


def test_queue_start_failure_last_error_is_type_only(monkeypatch):
    """A thread-start failure publishes only the exception TYPE on /health's
    last_error while on_decline still receives the detailed reason."""
    q = WriteEmbedQueue(max_queue=2)

    def _boom_start():
        raise RuntimeError("secret thread pool detail")

    monkeypatch.setattr(q, "_ensure_started", _boom_start)
    declines: list[str] = []
    try:
        assert q.submit(["x"], on_vectors=lambda rows: None,
                        on_decline=declines.append, label="start-fail") is False
        last_error = q.stats()["last_error"] or ""
        assert "queue_start_failed: RuntimeError" in last_error
        assert "secret thread pool detail" not in last_error
        assert q.stats()["failed"] == 1
        assert declines and "secret thread pool detail" in declines[0]
    finally:
        q.stop(drain=False, timeout=2.0)


def test_callback_failure_last_error_is_type_only():
    """The on_vectors (landed-0) failure branch publishes only the exception
    TYPE on /health — never the raised message."""
    def _boom_cb(rows):
        raise RuntimeError("secret node id obj-123")

    q = WriteEmbedQueue(max_queue=2,
                        embed_fn=lambda texts: [[1.0] for _ in texts])
    try:
        assert q.submit(["x"], on_vectors=_boom_cb, label="cb")
        assert _wait_until(lambda: q.stats()["failed"] == 1)
        last_error = q.stats()["last_error"] or ""
        assert "RuntimeError" in last_error
        assert "secret node id" not in last_error
    finally:
        q.stop(drain=False, timeout=2.0)


def test_shutdown_drains_accepted_items_before_exiting():
    def _slow(texts):
        time.sleep(0.05)
        return [[1.0] for _ in texts]

    q = WriteEmbedQueue(max_queue=4, embed_fn=_slow)
    done: list[list[float]] = []

    def _cb(rows):
        done.append(rows)

    assert q.submit(["a"], on_vectors=_cb, label="drain")
    assert q.submit(["b"], on_vectors=_cb, label="drain")
    assert q.stop(drain=True, timeout=10.0) is True
    stats = q.stats()
    assert stats["completed"] == 2, stats
    assert stats["queued"] == 0
    assert stats["in_flight"] == 0
    assert len(done) == 2


def test_empty_encoded_vector_is_failed_not_completed():
    q = WriteEmbedQueue(max_queue=4, embed_fn=lambda texts: [[] for _ in texts])
    declines: list[str] = []
    try:
        assert q.submit(["x"], on_vectors=lambda rows: None,
                        on_decline=declines.append, label="empty-vec")
        assert _wait_until(lambda: q.stats()["failed"] == 1)
        stats = q.stats()
        assert stats["completed"] == 0
        assert stats["failed"] == 1
        assert "EMPTY vector" in (stats["last_error"] or "")
        assert declines, declines
    finally:
        q.stop(drain=False, timeout=2.0)


def test_stale_generation_token_does_not_overwrite_newer_write():
    from tortoise.embed_write_queue import (
        apply_deferred_embedding,
        deferred_generation,
        release_deferred_generation,
    )

    class _G:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        def query(self, cypher, params=None, timeout=None):
            self.calls.append((cypher, dict(params or {})))

            class _R:
                result_set = [[1]] if "RETURN count(n) AS landed" in cypher else []

            return _R()

    g = _G()
    stale = deferred_generation("Subject", "sub-gen-1")
    newer = deferred_generation("Subject", "sub-gen-1")
    assert newer != stale
    assert apply_deferred_embedding(
        g, label="Subject", key_value="sub-gen-1", vector=[1.0],
        generation=stale) is False
    assert apply_deferred_embedding(
        g, label="Subject", key_value="sub-gen-1", vector=[2.0],
        generation=newer) is True
    assert len(g.calls) == 1 and g.calls[0][1]["emb"] == [2.0]
    release_deferred_generation("Subject", "sub-gen-1")
    release_deferred_generation("Subject", "sub-gen-1")
    # A token is never reused after the entry is dropped.
    again = deferred_generation("Subject", "sub-gen-1")
    assert again not in (stale, newer)
    release_deferred_generation("Subject", "sub-gen-1")
    assert apply_deferred_embedding(
        g, label="Subject", key_value="sub-gen-1", vector=[3.0],
        generation=stale) is False


def test_generation_state_bounded_and_freshness_guard_holds_after_churn():
    """The freshness state is bounded by OUTSTANDING deferred items (not by the
    universe of nodes), and churn on other keys never makes a stale deferred
    item overwrite a newer vector."""
    from tortoise.embed_write_queue import (
        apply_deferred_embedding,
        deferred_generation,
        release_deferred_generation,
    )

    class _G:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        def query(self, cypher, params=None, timeout=None):
            self.calls.append((cypher, dict(params or {})))

            class _R:
                result_set = ([[1]] if "RETURN count(n) AS landed" in cypher
                              else [])

            return _R()

    g = _G()
    stale = deferred_generation("Subject", "sub-churn")
    newer = deferred_generation("Subject", "sub-churn")
    assert apply_deferred_embedding(
        g, label="Subject", key_value="sub-churn", vector=[2.0],
        generation=newer) is True
    # Churn many unrelated keys through the map.
    for i in range(500):
        token = deferred_generation("Subject", f"other-{i}")
        release_deferred_generation("Subject", f"other-{i}")
        assert token > 0
    assert apply_deferred_embedding(
        g, label="Subject", key_value="sub-churn", vector=[9.0],
        generation=stale) is False
    assert len(g.calls) == 1 and g.calls[0][1]["emb"] == [2.0]
    release_deferred_generation("Subject", "sub-churn")
    release_deferred_generation("Subject", "sub-churn")
    from tortoise import embed_write_queue as ewq
    assert ("Subject", "other-0") not in ewq._WRITE_GEN
    assert ("Subject", "sub-churn") not in ewq._WRITE_GEN


def test_newer_deferred_submission_invalidates_older_deferred_landing():
    """Two accepted deferred writes for one node get distinct epochs: the older
    item skips instead of overwriting the newer write's vector with a stale
    vector (even if the newer item later fails or is abandoned)."""
    from tortoise.embed_write_queue import (
        apply_deferred_embedding,
        deferred_generation,
        release_deferred_generation,
    )

    class _G:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        def query(self, cypher, params=None, timeout=None):
            self.calls.append((cypher, dict(params or {})))

            class _R:
                result_set = ([[1]] if "RETURN count(n) AS landed" in cypher
                              else [])

            return _R()

    g = _G()
    older = deferred_generation("Object", "obj-gen-order")
    newer = deferred_generation("Object", "obj-gen-order")
    try:
        assert older < newer
        assert apply_deferred_embedding(
            g, label="Object", key_value="obj-gen-order", vector=[1.0],
            generation=older) is False
        assert apply_deferred_embedding(
            g, label="Object", key_value="obj-gen-order", vector=[2.0],
            generation=newer) is True
        assert [c[1]["emb"] for c in g.calls] == [[2.0]]
    finally:
        release_deferred_generation("Object", "obj-gen-order")
        release_deferred_generation("Object", "obj-gen-order")


def test_early_decline_of_accepted_item_releases_generation_ref(monkeypatch):
    """A worker that declines an item before submit() returns True must still
    release the claimed generation ref (no entry left in _WRITE_GEN)."""
    from tortoise import embed_write_queue as ewq
    from tortoise.projection import entities

    token = ewq.deferred_generation("Subject", "sub-early-decline")

    def _submit_fast_decline(texts, *, on_vectors, on_decline=None,
                             label=None):
        assert on_decline is not None
        on_decline("backing cold")
        return True

    monkeypatch.setattr(embed_seam, "submit_write_async", _submit_fast_decline)
    proj = _fold_proj(_fold_store())
    try:
        assert entities._submit_deferred_entity_embedding(
            proj, label="Subject", key_value="sub-early-decline",
            text="x", width=None, label_kind="subject",
            generation=token) is True
        assert ("Subject", "sub-early-decline") not in ewq._WRITE_GEN
    finally:
        ewq.release_deferred_generation("Subject", "sub-early-decline")


def test_fold_exception_after_claim_releases_generation_ref(monkeypatch):
    """An exception between the token claim and the MERGE must not leak the
    _WRITE_GEN entry."""
    from tortoise import embed_write_queue as ewq
    from tortoise.projection import entities

    class _BoomStore:
        def query(self, *a, **k):
            raise RuntimeError("boom")

    monkeypatch.delenv(embed_seam.ENV_WRITE_ASYNC, raising=False)
    monkeypatch.setattr(entities, "_derived_mirror_required",
                        lambda *a, **k: True)
    monkeypatch.setattr(embeddings, "encode_for_row",
                        lambda *a, **k: [0.5, 0.5], raising=True)
    proj = _fold_proj(_BoomStore())
    with pytest.raises(RuntimeError):
        entities._EntityHandlers._upsert_subject(
            proj, {"id": "sub-boom-claim", "name": "n"})
    assert ("Subject", "sub-boom-claim") not in ewq._WRITE_GEN


def test_fold_claims_token_before_clear_and_merge(monkeypatch):
    """An older deferred landing attempted DURING the fold's first clear/MERGE
    query must be skipped: the fold already claimed its newer token before that
    query. A claim placed after clear/MERGE would let the older vector land."""
    from tortoise.embed_write_queue import (
        apply_deferred_embedding,
        deferred_generation,
        release_deferred_generation,
    )
    from tortoise.projection import entities

    older = deferred_generation("Subject", "sub-claim-order")

    class _Store:
        def __init__(self) -> None:
            self.queries: list[tuple[str, dict]] = []
            self.older_landed: bool | None = None

        def query(self, cypher, params=None, timeout=None):
            self.queries.append((cypher, dict(params or {})))
            if self.older_landed is None and "REMOVE s.embedding" in cypher:
                self.older_landed = apply_deferred_embedding(
                    self, label="Subject", key_value="sub-claim-order",
                    vector=[9.0], generation=older)

            class _R:
                result_set = ([[1]] if "RETURN count(n) AS landed" in cypher
                              else [])

            return _R()

    monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
    monkeypatch.setattr(entities, "_derived_mirror_required",
                        lambda *a, **k: True)
    monkeypatch.setattr(
        embed_seam, "encode_texts",
        lambda texts, **kw: [[1.0, 2.0] for _ in texts])
    store = _Store()
    proj = _fold_proj(store)
    try:
        entities._EntityHandlers._upsert_subject(
            proj, {"id": "sub-claim-order", "name": "alice"})
        assert store.older_landed is False, (
            "an older deferred landing wrote during the fold's clear/MERGE "
            "query — the fold claimed its token too late")
    finally:
        release_deferred_generation("Subject", "sub-claim-order")
        embed_seam.shutdown_write_async(drain=True)


def test_sync_fold_write_invalidates_older_deferred_token(monkeypatch):
    """A synchronous fold claims a newer token BEFORE its clear/MERGE, so an
    older in-flight deferred item skips instead of overwriting the sync vector."""
    from tortoise.embed_write_queue import (
        apply_deferred_embedding,
        deferred_generation,
        release_deferred_generation,
    )
    from tortoise.projection import entities

    monkeypatch.delenv(embed_seam.ENV_WRITE_ASYNC, raising=False)
    monkeypatch.setattr(entities, "_derived_mirror_required",
                        lambda *a, **k: True)
    monkeypatch.setattr(embeddings, "encode_for_row",
                        lambda *a, **k: [0.5, 0.5], raising=True)
    store = _fold_store()
    proj = _fold_proj(store)
    older = deferred_generation("Subject", "sub-sync-inval")
    try:
        entities._EntityHandlers._upsert_subject(
            proj, {"id": "sub-sync-inval", "name": "zoe"})
        assert apply_deferred_embedding(
            proj.g, label="Subject", key_value="sub-sync-inval",
            vector=[9.0], generation=older) is False
        assert not any("RETURN count(n) AS landed" in c for c, _ in store.queries)
    finally:
        release_deferred_generation("Subject", "sub-sync-inval")


def test_sync_fold_without_vector_keeps_older_deferred_token(monkeypatch):
    """A synchronous fold that writes NO vector (gate-refused text) must not
    claim a newer token: the ALREADY-ACCEPTED deferred landing for the same
    node is still the vector for the stored text."""
    from tortoise.embed_write_queue import (
        apply_deferred_embedding,
        deferred_generation,
        release_deferred_generation,
    )
    from tortoise.projection import entities

    monkeypatch.delenv(embed_seam.ENV_WRITE_ASYNC, raising=False)
    monkeypatch.setattr(entities, "_derived_mirror_required",
                        lambda *a, **k: True)
    monkeypatch.setattr(embeddings, "encode_for_row",
                        lambda *a, **k: None, raising=True)
    store = _fold_store()
    proj = _fold_proj(store)
    older = deferred_generation("Subject", "sub-sync-null")
    try:
        entities._EntityHandlers._upsert_subject(
            proj, {"id": "sub-sync-null", "name": "#4716"})
        assert apply_deferred_embedding(
            proj.g, label="Subject", key_value="sub-sync-null",
            vector=[0.25], generation=older) is True
        assert any("RETURN count(n) AS landed" in c for c, _ in store.queries)
    finally:
        release_deferred_generation("Subject", "sub-sync-null")


def test_concurrent_folds_for_same_key_are_serialized(monkeypatch):
    """Two concurrent deferred folds for the SAME :Object must not interleave
    their clear/MERGE: the per-key guard makes claim + clear + MERGE + enqueue
    one ordered critical section, so the last MERGE's vector is its own text's."""
    from tortoise.projection import entities

    events: list[tuple[str, str]] = []
    lock = threading.Lock()
    first_started = threading.Event()
    release_first = threading.Event()
    b_attempted = threading.Event()
    b_acquired = threading.Event()
    t_b: threading.Thread

    class _Store:
        def query(self, cypher, params=None, timeout=None):
            tag = (params or {}).get("title")
            is_merge = "MERGE (o:Object" in cypher
            if is_merge:
                with lock:
                    events.append(("start", tag))
                if tag == "A":
                    first_started.set()
                    release_first.wait(5.0)
                with lock:
                    events.append(("end", tag))

            class _R:
                def __init__(self) -> None:
                    self.result_set: list = (
                        [[1]] if "RETURN count(n) AS landed" in cypher else [])

            return _R()

    class _Proj:
        required_embedding_dim = None
        _SUBJECT_HANDLED = frozenset()
        _OBJECT_HANDLED = frozenset()

        def __init__(self) -> None:
            self.g = _Store()

        def _resolve_live_kind_concept_id(self, *a, **k):
            return None

        def _sync_entity_kind_concept_edges(self, *a, **k):
            return None

        def _persist_extra_props(self, *a, **k):
            return None

        def _union_entity_aliases(self, *a, **k):
            return None

    # Prove B is actually contending for the SAME key guard (a fixed sleep
    # would let B merely arrive late and pass even with the guard removed).
    real_guard = embed_write_queue.key_guard

    def _spy_guard(label, key_value):
        inner = real_guard(label, key_value)

        class _Spy:
            def acquire(self, *a, **k):
                if threading.current_thread() is t_b:
                    b_attempted.set()
                got = inner.acquire(*a, **k)
                if threading.current_thread() is t_b:
                    b_acquired.set()
                return got

            def release(self):
                return inner.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *exc):
                self.release()
                return False

        return _Spy()

    monkeypatch.setattr(embed_write_queue, "key_guard", _spy_guard)
    monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
    monkeypatch.setattr(entities, "_derived_mirror_required",
                        lambda *a, **k: True)
    monkeypatch.setattr(embed_seam, "submit_write_async", lambda *a, **k: False)
    monkeypatch.setattr(embeddings, "encode_for_row", lambda *a, **k: [1.0, 2.0])

    proj = _Proj()
    # Same Object id for both folds: A starts and blocks inside its guarded
    # section's MERGE; B must wait for A to release the guard.
    t_a = threading.Thread(target=entities._EntityHandlers._upsert_object,
                           args=(proj, {"id": "obj-serial-key-1", "name": "n",
                                        "title": "A"}))
    t_b = threading.Thread(target=entities._EntityHandlers._upsert_object,
                           args=(proj, {"id": "obj-serial-key-1", "name": "n",
                                        "title": "B"}))
    try:
        t_a.start()
        assert first_started.wait(10.0)
        t_b.start()
        assert b_attempted.wait(10.0), (
            "B never reached the per-key guard (is the guard wired?)")
        assert not b_acquired.is_set(), (
            "B acquired the per-key guard while A still held it")
        with lock:
            assert events == [("start", "A")], events
        release_first.set()
    finally:
        release_first.set()
        t_a.join(timeout=10)
        t_b.join(timeout=10)
    assert events == [("start", "A"), ("end", "A"),
                      ("start", "B"), ("end", "B")], events


def test_stop_without_drain_declines_pending_and_is_prompt(caplog):
    import logging

    gated = _GatedEmbed()
    q = WriteEmbedQueue(max_queue=4, embed_fn=gated)
    declines: list[str] = []
    assert q.submit(["first"], on_vectors=lambda rows: None,
                    on_decline=declines.append, label="stop-test")
    assert gated.entered.wait(10.0)
    assert q.submit(["second"], on_vectors=lambda rows: None,
                    on_decline=declines.append, label="stop-test")
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="tortoise.embed_write_queue"):
        gone = q.stop(drain=False, timeout=0.5)
    elapsed = time.monotonic() - started
    assert elapsed < 2.0
    # The blocked in-flight item keeps the consumer alive, but the pending item
    # was declined non-silently and the queue is empty.
    stats = q.stats()
    assert stats["queued"] == 0
    assert stats["failed"] >= 1
    assert stats["dropped_full"] == 0
    assert any("queue_stopped_before_encode" in d for d in declines), declines
    # An ACCEPTED item dropped by a stopped shutdown remains vectorless and
    # DOES emit the repair hint (name the pending-item reason specifically,
    # so the in-flight warning cannot satisfy this assertion on its own).
    assert "queue_stopped_before_encode" in caplog.text
    assert "tools/record_vector_backfill.py" in caplog.text
    assert "graph-scripts/backfill_embeddings.py" in caplog.text
    gated.release.set()
    assert _wait_until(lambda: q.stop(drain=False, timeout=2.0))
    assert gone is False, (
        "stop() reported the consumer gone while it was still in flight")


# ── seam wiring + /health shape ─────────────────────────────────────────────


def test_seam_async_queue_status_nested_and_health_keys_unchanged(monkeypatch):
    """The additive block lives INSIDE write_lane; health keys do not grow."""
    monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
    monkeypatch.setenv(embed_seam.ENV_WRITE_QUEUE_MAX, "1")
    gated = _GatedEmbed()
    monkeypatch.setattr(embed_seam, "encode_texts", gated)
    assert "async_queue" not in ha._EMBED_SEAM_HEALTH_KEYS
    assert "write_lane" in ha._EMBED_SEAM_HEALTH_KEYS

    accepted = embed_seam.submit_write_async(
        ["a"], on_vectors=lambda rows: None, label="seam-test")
    assert accepted is True
    assert gated.entered.wait(10.0)
    assert embed_seam.submit_write_async(
        ["b"], on_vectors=lambda rows: None, label="seam-test") is True
    # Queue holds max=1 pending while the worker is in flight -> third declines.
    assert embed_seam.submit_write_async(
        ["c"], on_vectors=lambda rows: None, label="seam-test") is False
    status = embed_seam.seam_status()
    block = status["write_lane"]["async_queue"]
    for key in ("enabled", "max_size", "queued", "in_flight", "enqueued",
                "completed", "dropped_full", "failed", "oldest_pending_s",
                "last_error"):
        assert key in block, key
    assert block["enabled"] is True
    assert block["max_size"] == 1
    assert block["queued"] == 1
    assert block["in_flight"] == 1
    assert block["dropped_full"] == 1
    health = ha._embed_seam_health()
    assert health["write_lane"]["async_queue"]["enabled"] is True
    gated.release.set()
    embed_seam.shutdown_write_async(drain=True)
    # Default OFF preserves the sync path.
    monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "0")
    assert embed_seam.submit_write_async(
        ["d"], on_vectors=lambda rows: None) is False
    assert embed_seam.seam_status()["write_lane"]["async_queue"]["enabled"] is False


def test_deferred_hook_on_derived_subject_and_object_folds(monkeypatch):
    """TORTOISE_EMBED_WRITE_ASYNC=1 defers the derived encode to the queue and
    lands the vector AFTER the fold's MERGE; the sync path is not called."""
    from tortoise.projection import entities

    class _Store:
        def __init__(self) -> None:
            self.queries: list[tuple[str, dict]] = []
            self.authorized: list[bool] = []

        def query(self, cypher, params=None, timeout=None):
            from tortoise.projection import _CACHE_WRITE_AUTHORIZED

            self.authorized.append(_CACHE_WRITE_AUTHORIZED.get() is not None)
            self.queries.append((cypher, dict(params or {})))
            landed = ("RETURN count(n) AS landed" in cypher)

            class _R:
                def __init__(self) -> None:
                    self.result_set: list = [[1]] if landed else []

            return _R()

    class _Proj:
        required_embedding_dim = None
        _SUBJECT_HANDLED = frozenset()
        _OBJECT_HANDLED = frozenset()

        def __init__(self) -> None:
            self.g = _Store()

        def _resolve_live_kind_concept_id(self, *a, **k):
            return None

        def _sync_entity_kind_concept_edges(self, *a, **k):
            return None

        def _persist_extra_props(self, *a, **k):
            return None

        def _union_entity_aliases(self, *a, **k):
            return None

    monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
    monkeypatch.setattr(entities, "_derived_mirror_required",
                        lambda *a, **k: True)
    encode_calls: list[str] = []
    monkeypatch.setattr(
        embeddings, "encode_for_row",
        lambda *a, **k: encode_calls.append("sync") or [9.0] * 4, raising=True)
    monkeypatch.setattr(
        embed_seam, "encode_texts",
        lambda texts, **kw: [[1.5, 2.5, 3.5, 4.5] for _ in texts])

    proj = _Proj()
    _orig_submit = embed_seam.submit_write_async
    merge_seen_before_submit: list[bool] = []

    def _spy_submit(*a, **k):
        label = k.get("label")
        needle = ("MERGE (o:Object" if label == "object"
                  else "MERGE (s:Subject")
        merge_seen_before_submit.append(any(
            needle in c for c, _ in proj.g.queries))
        return _orig_submit(*a, **k)

    monkeypatch.setattr(embed_seam, "submit_write_async", _spy_submit)
    entities._EntityHandlers._upsert_subject(
        proj, {"id": "sub-16529-a", "name": "alice"})
    entities._EntityHandlers._upsert_object(
        proj, {"id": "obj-16529-a", "name": "widget", "title": ""})
    assert encode_calls == [], "the inline encode ran despite async armed"
    assert merge_seen_before_submit == [True, True], (
        "deferred submission raced the fold's MERGE: "
        f"{merge_seen_before_submit}")
    assert _wait_until(
        lambda: sum("MATCH (n:Subject" in c or "MATCH (n:Object" in c
                    for c, _ in proj.g.queries) >= 2,
        timeout_s=10.0), proj.g.queries
    subject_queries = [
        (i, c, p) for i, (c, p) in enumerate(proj.g.queries)
        if "MATCH (n:Subject" in c]
    object_queries = [
        (i, c, p) for i, (c, p) in enumerate(proj.g.queries)
        if "MATCH (n:Object" in c]
    merge_subject = next(
        i for i, (c, _) in enumerate(proj.g.queries) if "MERGE (s:Subject" in c)
    merge_object = next(
        i for i, (c, _) in enumerate(proj.g.queries) if "MERGE (o:Object" in c)
    assert subject_queries and object_queries, proj.g.queries
    sidx, scypher, sparams = subject_queries[-1]
    oidx, _, oparams = object_queries[-1]
    assert sidx > merge_subject, "deferred Subject write raced its MERGE"
    assert oidx > merge_object, "deferred Object write raced its MERGE"
    assert "vecf32($emb)" in scypher
    assert sparams["key"] == "sub-16529-a"
    assert sparams["emb"] == [1.5, 2.5, 3.5, 4.5]
    assert oparams["key"] == "obj-16529-a"
    # The worker thread declared its §17.1 live-write scope before querying.
    assert proj.g.authorized[sidx] is True, proj.g.authorized
    assert proj.g.authorized[oidx] is True, proj.g.authorized
    embed_seam.shutdown_write_async(drain=True)


# ── HTTP embed server ───────────────────────────────────────────────────────


def _encoder(texts):
    return [[float(len(t)), float(ord(t[0])) if t else 0.0] for t in texts]


def test_http_server_health_ready_and_cold():
    with EmbedHttpServer(encoder=_encoder, model="test-model",
                         dim=2) as server:
        status, health = _request("GET", server.url + "/health")
        assert status == 200, health
        assert health["status"] == "ok"
        assert health["ready"] is True
        assert health["model"] == "test-model"
        assert health["dim"] == 2

    cold = EmbedHttpServer(encoder=None, model="test-model")
    cold.start(preload=False)
    try:
        status, health = _request("GET", cold.url + "/health")
        assert status == 503, health
        assert health["ready"] is False
        status, body = _post_embed(
            cold, {"model": "test-model", "texts": ["a"]})
        assert status == 503, body
    finally:
        cold.shutdown()


def test_http_server_round_trip_through_real_encode_texts(monkeypatch):
    """Real `encode_texts` -> TORTOISE_EMBED_WRITE_BACKING=external -> HTTP."""
    with EmbedHttpServer(encoder=_encoder, model="test-model",
                         dim=2, token="secret") as server:
        monkeypatch.setenv(embed_seam.ENV_WRITE_BACKING, "external")
        monkeypatch.setenv(embed_seam.ENV_WRITE_EXTERNAL_URL, server.embed_url)
        monkeypatch.setenv(embed_seam.ENV_WRITE_EXTERNAL_TOKEN, "secret")
        monkeypatch.setenv(embed_seam.ENV_WRITE_EXTERNAL_MODEL, "test-model")
        monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "0")
        # Reset any injected backing so the external write lane is reached.
        embed_seam.reset_seam()
        rows = embed_seam.encode_texts(["ab", "xyz"])
        assert rows == [[2.0, 97.0], [3.0, 120.0]]
        # And through the async queue on the same external path.
        monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
        got: list[list[list[float]]] = []
        done = threading.Event()

        def _on_vectors(vectors):
            got.append(vectors)
            done.set()

        assert embed_seam.submit_write_async(
            ["hello"], on_vectors=_on_vectors, label="round-trip")
        assert done.wait(10.0)
        assert got == [[[5.0, 104.0]]]
        embed_seam.shutdown_write_async(drain=True)


def test_http_server_fail_closed_arms():
    with EmbedHttpServer(encoder=_encoder, model="test-model", dim=2,
                         token="secret", max_batch=2) as server:
        # Body must exceed the kernel/BufferedReader buffers, else an unread
        # body is absorbed before close and the RST (Broken pipe) never
        # surfaces — a 4 KB body leaves the drain mutant green (review).
        big = b"x" * (8 * 1024 * 1024)
        status, body = _post_embed(server, None, token="wrong", raw=big)
        assert status == 401, body
        status, body = _post_embed(server, None, token="secret",
                                   raw=b"{" + b" " * (8 * 1024 * 1024))
        assert status == 400, body
        assert body.get("error") == "invalid body length", body
        status, body = _post_embed(server, {"model": "test-model",
                                            "texts": ["a"]})
        assert status == 401, body
        status, body = _post_embed(server, {"model": "test-model",
                                             "texts": ["a"]}, token="wrong")
        assert status == 401, body
        status, body = _post_embed(server, {"model": "test-model",
                                            "texts": ["a"]},
                                   token="secret")
        assert status == 200 and body["vectors"] == [[1.0, 97.0]], body
        status, body = _post_embed(server, None, token="secret",
                                   raw=b"{not json")
        assert status == 400, body
        status, body = _post_embed(server, {"model": "wrong-model",
                                             "texts": ["a"]}, token="secret")
        assert status == 400, body
        status, body = _post_embed(server, {"model": "test-model",
                                             "texts": "not-a-list"},
                                   token="secret")
        assert status == 400, body
        status, body = _post_embed(server, {"model": "test-model",
                                             "texts": ["a", "b", "c"]},
                                   token="secret")
        assert status == 413, body

        def _raiser(texts):
            raise RuntimeError("encoder down")

        server.state.encoder = _raiser
        status, body = _post_embed(server, {"model": "test-model",
                                             "texts": ["a"]},
                                   token="secret")
        assert status == 500, body
        assert server.state.snapshot()["errors"] == 9


def test_http_server_over_cap_body_answers_400_not_broken_pipe(monkeypatch):
    """A body over MAX_BODY_BYTES is answered with the documented 400 even
    though the client has already uploaded it (drain before close, no RST)."""
    from tortoise import embed_http_server as ehs

    # Drain is capped at 2x MAX_BODY_BYTES: pick a cap large enough that an
    # 8 MB over-cap body is fully drained (and its unread-buffer RST is
    # observable when the drain is removed), small enough to stay a fast test.
    monkeypatch.setattr(ehs, "MAX_BODY_BYTES", 4 * 1024 * 1024)
    with EmbedHttpServer(encoder=_encoder, model="test-model", dim=2,
                         token="secret") as server:
        status, body = _post_embed(server, None, token="secret",
                                   raw=b"x" * (8 * 1024 * 1024))
        assert status == 400, body
        assert body.get("error") == "invalid body length", body


def test_http_server_non_ascii_bearer_token_answers_401():
    """A non-ASCII bearer token (latin-1-decoded header) must answer 401, not
    crash the handler: `hmac.compare_digest` rejects non-ASCII str input."""
    import http.client
    import urllib.parse

    with EmbedHttpServer(encoder=_encoder, model="test-model", dim=2,
                         token="secret") as server:
        parsed = urllib.parse.urlsplit(server.embed_url)
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port,
                                          timeout=10)
        try:
            conn.request("POST", parsed.path,
                         body=json.dumps({"model": "test-model",
                                          "texts": ["a"]}),
                         headers={"content-type": "application/json",
                                  "authorization": "Bearer t\u00f6k\u00e9n"})
            resp = conn.getresponse()
            assert resp.status == 401, resp.status
            resp.read()
        finally:
            conn.close()


def test_fold_sync_fallback_on_queue_decline_embeds_without_repair_hint(
        monkeypatch, caplog):
    """A submit-time decline is answered by the fold's synchronous encode: the
    vector lands and the "remain without a vector" repair hint is NOT logged
    (runbook §4.1.1e)."""
    import logging

    from tortoise.projection import entities

    class _Store:
        def __init__(self) -> None:
            self.queries: list[tuple[str, dict]] = []

        def query(self, cypher, params=None, timeout=None):
            self.queries.append((cypher, dict(params or {})))

            class _R:
                result_set = ([[1]] if "RETURN count(n) AS landed" in cypher
                              else [])

            return _R()

    class _Proj:
        required_embedding_dim = None
        _SUBJECT_HANDLED = frozenset()
        _OBJECT_HANDLED = frozenset()

        def __init__(self) -> None:
            self.g = _Store()

        def _resolve_live_kind_concept_id(self, *a, **k):
            return None

        def _sync_entity_kind_concept_edges(self, *a, **k):
            return None

        def _persist_extra_props(self, *a, **k):
            return None

        def _union_entity_aliases(self, *a, **k):
            return None

    monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
    monkeypatch.setattr(entities, "_derived_mirror_required",
                        lambda *a, **k: True)
    monkeypatch.setattr(embed_seam, "submit_write_async", lambda *a, **k: False)
    monkeypatch.setattr(embed_seam, "encode_texts",
                        lambda texts, **kw: [[1.5, 2.5] for _ in texts])
    from tortoise import embeddings as _emb
    monkeypatch.setattr(_emb, "encode_for_row",
                        lambda *a, **k: [1.5, 2.5])
    proj = _Proj()
    with caplog.at_level(logging.WARNING, logger="tortoise.embed_write_queue"):
        entities._EntityHandlers._upsert_subject(
            proj, {"id": "sub-fallback-1", "name": "dave"})
    assert any("MATCH (n:Subject" in c for c, _ in proj.g.queries), \
        proj.g.queries
    assert "remain without a vector" not in caplog.text
    from tortoise import embed_write_queue as ewq
    assert ("Subject", "sub-fallback-1") not in ewq._WRITE_GEN
    embed_seam.shutdown_write_async(drain=True)


def test_timed_out_shutdown_clears_singleton_so_next_submit_works(monkeypatch):
    """A drain timeout must not leave a permanently closed singleton behind."""
    gated = _GatedEmbed()
    monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
    monkeypatch.setattr(embed_seam, "encode_texts", gated)
    embed_seam.reset_seam()
    try:
        assert embed_seam.submit_write_async(
            ["first"], on_vectors=lambda rows: None, label="wedge") is True
        assert gated.entered.wait(10.0)
        # Bounded drain times out (wedged backing); the old queue is closed.
        embed_seam.shutdown_write_async(drain=True, timeout=0.05)
        gated.release.set()
        # The singleton was cleared: a new submit builds a fresh queue.
        got: list[list[list[float]]] = []
        assert embed_seam.submit_write_async(
            ["second"], on_vectors=got.append, label="wedge") is True
        assert _wait_until(lambda: bool(got))
    finally:
        gated.release.set()
        embed_seam.shutdown_write_async(drain=True, timeout=2.0)


def test_http_server_ipv6_loopback_bind_url_is_bracketed():
    """`host="::1"` is an allowlisted loopback bind: it must construct on an
    AF_INET6 socket and render a bracketed URL (not raise gaierror)."""
    if not socket.has_ipv6:
        pytest.skip("this build has no IPv6 support")
    server = EmbedHttpServer(host="::1", encoder=_encoder,
                             model="test-model", dim=2)
    try:
        assert server.url.startswith("http://[::1]:")
    finally:
        server.shutdown()


def test_http_server_shutdown_without_start_returns_promptly():
    """`shutdown()` on a never-started server must not block on the
    serve_forever flag (socketserver.BaseServer.shutdown waits forever)."""
    server = EmbedHttpServer(encoder=_encoder, model="test-model", dim=2)
    server.shutdown()


def test_http_server_refuses_empty_token_and_open_bind_without_auth():
    with pytest.raises(ValueError):
        EmbedHttpServer(encoder=_encoder, model="test-model", token="")
    with pytest.raises(ValueError):
        EmbedHttpServer(encoder=_encoder, model="test-model",
                        host="0.0.0.0", token=None)


def _fold_store():
    class _Store:
        def __init__(self) -> None:
            self.queries: list[tuple[str, dict]] = []

        def query(self, cypher, params=None, timeout=None):
            self.queries.append((cypher, dict(params or {})))

            class _R:
                result_set = ([[1]] if "RETURN count(n) AS landed" in cypher
                              else [])

            return _R()

    return _Store()


def _fold_proj(store):
    class _Proj:
        required_embedding_dim = None
        _SUBJECT_HANDLED = frozenset()
        _OBJECT_HANDLED = frozenset()

        def __init__(self) -> None:
            self.g = store

        def _resolve_live_kind_concept_id(self, *a, **k):
            return None

        def _sync_entity_kind_concept_edges(self, *a, **k):
            return None

        def _persist_extra_props(self, *a, **k):
            return None

        def _union_entity_aliases(self, *a, **k):
            return None

    return _Proj()


def test_deferred_fold_clears_stale_vector_when_text_moves(monkeypatch):
    """A deferred re-write that MOVES the composed text clears the old vector
    before the MERGE, so a failed deferred item lands at NULL (repairable) not
    on a stale vector for the previous text."""
    from tortoise.projection import entities

    monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
    monkeypatch.setattr(entities, "_derived_mirror_required",
                        lambda *a, **k: True)
    monkeypatch.setattr(
        embed_seam, "encode_texts",
        lambda texts, **kw: [[1.5, 2.5, 3.5, 4.5] for _ in texts])
    store = _fold_store()
    proj = _fold_proj(store)
    try:
        entities._EntityHandlers._upsert_object(
            proj, {"id": "obj-move-1", "name": "widget", "title": "new"})
        remove_idx = next(
            i for i, (c, _) in enumerate(store.queries)
            if "REMOVE o.embedding" in c)
        merge_idx = next(
            i for i, (c, _) in enumerate(store.queries)
            if "MERGE (o:Object" in c)
        assert remove_idx < merge_idx, store.queries
        cypher, params = store.queries[remove_idx]
        assert "coalesce($title, o.title, '')" in cypher
        assert params["title"] == "new"

        # Subject twin: the deferred arm emits the same pre-MERGE clear.
        entities._EntityHandlers._upsert_subject(
            proj, {"id": "sub-move-1", "name": "alice"})
        remove_s = next(
            i for i, (c, _) in enumerate(store.queries)
            if "REMOVE s.embedding" in c)
        merge_s = next(
            i for i, (c, _) in enumerate(store.queries)
            if "MERGE (s:Subject" in c)
        assert remove_s < merge_s, store.queries
        scypher, sparams = store.queries[remove_s]
        assert "coalesce(s.name, $name, '')" in scypher
        assert sparams["name"] == "alice"
    finally:
        embed_seam.shutdown_write_async(drain=True)


def test_deferred_encode_matches_sync_truncation_and_metering(monkeypatch):
    """The async queue encodes the SAME truncated text as compute_embeddings
    and records the same metering call (not raw untruncated encode_texts)."""
    from tortoise import embed_seam, embeddings

    # compute_embeddings' in-process precheck must see a resolved local model.
    monkeypatch.setattr(embeddings.EmbeddingModel, "get",
                        classmethod(lambda cls: object()))
    seen: list[list[str]] = []
    noted: list[list[str]] = []

    def _enc(texts):
        seen.append(list(texts))
        return [[float(len(t))] for t in texts]

    monkeypatch.setattr(embed_seam, "encode_texts", _enc)
    monkeypatch.setattr(
        embeddings, "_note_embed_encode",
        lambda texts, elapsed: noted.append(list(texts)))
    long_text = " ".join(f"w{i}" for i in range(700))
    sync_vecs = embeddings.compute_embeddings([long_text])
    deferred_vecs = embeddings.encode_deferred_texts([long_text])
    assert deferred_vecs == sync_vecs
    assert len(seen) == 2 and seen[0] == seen[1]
    assert len(seen[0][0].split()) == embeddings.EMBED_WORD_BUDGET
    assert len(noted) == 2 and noted[0] == noted[1]


def test_deferred_encode_surfaces_armed_refusal_on_dead_backing(monkeypatch):
    """On a worker/external write backing an encode failure reaches the #5275
    armed-refusal exit instead of silently returning no vectors."""
    from tortoise import embed_seam, embeddings

    monkeypatch.setattr(embed_seam, "resolve_write_backing",
                        lambda: embed_seam.BACKING_EXTERNAL)

    def _boom(texts, **kw):
        raise RuntimeError("external endpoint dead")

    monkeypatch.setattr(embed_seam, "encode_texts", _boom)
    armed: list[str] = []

    class _ArmedRefusal(RuntimeError):
        pass

    def _unavailable(cls, *, context, kind):
        armed.append(kind)
        raise _ArmedRefusal(context)

    monkeypatch.setattr(embeddings.EmbeddingModel, "_unavailable",
                        classmethod(_unavailable))
    with pytest.raises(_ArmedRefusal):
        embeddings.encode_deferred_texts(["hello"])
    assert armed, "the armed refusal exit was not reached"


def test_queue_default_encoder_uses_shared_deferred_helper(monkeypatch):
    """A queue without an injected encoder routes through
    embeddings.encode_deferred_texts (truncation/metering/armed refusal)."""
    from tortoise import embeddings

    calls: list[list[str]] = []

    def _helper(texts, **kw):
        calls.append(list(texts))
        return [[1.0] for _ in texts]

    monkeypatch.setattr(embeddings, "encode_deferred_texts", _helper)
    q = WriteEmbedQueue(max_queue=4)
    got: list[list[list[float]]] = []
    try:
        assert q.submit(["hello"], on_vectors=got.append, label="helper")
        assert q.wait_for_drain(10.0)
        assert got == [[[1.0]]]
        assert calls == [["hello"]]
    finally:
        q.stop(drain=False, timeout=2.0)


def test_deferred_encode_records_skip_not_encode_when_local_model_absent(
        monkeypatch):
    """With an in-process backing and no loaded model, the deferred helper must
    take compute_embeddings' skip path (not record a fake encode)."""
    from tortoise import embed_seam, embeddings

    monkeypatch.setattr(embed_seam, "resolve_write_backing",
                        lambda: embed_seam.BACKING_INPROCESS)
    monkeypatch.setattr(embeddings.EmbeddingModel, "get",
                        classmethod(lambda cls: None))
    counted: list[str] = []
    monkeypatch.setattr(embeddings, "_note_embed_skip",
                        lambda n: counted.append(f"skip:{n}"))
    monkeypatch.setattr(embeddings, "_note_embed_encode",
                        lambda texts, elapsed: counted.append("encode"))
    assert embeddings.encode_deferred_texts(["hello"]) is None
    assert counted == ["skip:1"]


def test_sync_fallback_failure_is_not_silent(monkeypatch, caplog):
    """A queue decline answered by a synchronous encode that RAISES must log
    the repair hint instead of leaving the node vectorless in silence."""
    import logging

    from tortoise.projection import entities

    monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
    monkeypatch.setattr(entities, "_derived_mirror_required",
                        lambda *a, **k: True)
    monkeypatch.setattr(embed_seam, "submit_write_async",
                        lambda *a, **k: False)

    def _boom(*a, **k):
        raise RuntimeError("encoder exploded")

    monkeypatch.setattr(embeddings, "encode_for_row", _boom, raising=True)
    proj = _fold_proj(_fold_store())
    with caplog.at_level(logging.WARNING):
        entities._EntityHandlers._upsert_subject(
            proj, {"id": "sub-fallback-boom", "name": "erin"})
    assert "remain without a vector" in caplog.text
    assert "tools/record_vector_backfill.py" in caplog.text


def test_timed_out_shutdown_warns_about_in_flight_item(caplog):
    """A bounded drain timeout with an item still in flight names the risk once
    (the row may remain vectorless if the process exits)."""
    import logging

    gated = _GatedEmbed()
    q = WriteEmbedQueue(max_queue=4, embed_fn=gated)
    assert q.submit(["first"], on_vectors=lambda rows: None,
                    on_decline=lambda _r: None, label="inflight")
    assert gated.entered.wait(10.0)
    try:
        with caplog.at_level(logging.WARNING,
                             logger="tortoise.embed_write_queue"):
            gone = q.stop(drain=False, timeout=0.2)
        assert gone is False
        assert "shutdown timed out while an item was in flight" in caplog.text
        assert "tools/record_vector_backfill.py" in caplog.text
    finally:
        gated.release.set()
        assert _wait_until(lambda: q.stop(drain=False, timeout=2.0))


def test_http_server_serve_loop_honours_pre_entered_stop():
    """A stop requested before the serve loop enters must return without
    calling serve_forever(); shutdown then returns promptly instead of
    hanging on BaseServer.shutdown() for a loop that never ran."""
    server = EmbedHttpServer(encoder=_encoder, model="test-model", dim=2)
    server._stop_requested.set()
    thread = threading.Thread(target=server._serve_loop, daemon=True)
    thread.start()
    thread.join(timeout=2.0)
    assert not thread.is_alive(), (
        "_serve_loop entered serve_forever despite a pre-entered stop request")
    started = time.monotonic()
    server.shutdown()
    assert time.monotonic() - started < 6.0


def test_deferred_landing_and_moved_text_decline_on_real_embedded_graph(
        tmp_path, monkeypatch):
    """Behaviour-level proof on a real embedded graph: a deferred item actually
    lands a vector through the real Cypher, and a moved-text write whose
    deferred item is declined (sync fallback yields no vector) ends at NULL so
    the shipped null-only repair sees it."""
    from tortoise.projection import FalkorProjection, entities

    monkeypatch.setattr(entities, "_derived_mirror_required",
                        lambda *a, **k: True)
    proj = FalkorProjection(str(tmp_path / "embedq-16529.db"),
                            graph_name="tortoise")
    try:
        # Seed a synchronous vector for the node (async off). The width is the
        # store's declared EMBEDDING_DIM so the test runs identically on the
        # embedded lane (no index; any width) and a URI-set lane where the
        # shared graph carries a Point vector index at that width.
        dim = embeddings.EMBEDDING_DIM
        monkeypatch.delenv(embed_seam.ENV_WRITE_ASYNC, raising=False)
        monkeypatch.setattr(embeddings, "encode_for_row",
                            lambda *a, **k: [0.5] * dim, raising=True)
        proj._upsert_object({"id": "obj-real-1", "name": "widget",
                             "title": "A"})
        rows = proj.g.ro_query(
            "MATCH (n:Object {id: $k}) RETURN n.embedding",
            params={"k": "obj-real-1"}).result_set
        assert rows and rows[0][0] is not None

        # Deferred write lands a real vector on the real node.
        monkeypatch.setenv(embed_seam.ENV_WRITE_ASYNC, "1")
        monkeypatch.setattr(
            embed_seam, "encode_texts",
            lambda texts, **kw: [[0.25] * dim for _ in texts])
        proj._upsert_object({"id": "obj-real-1", "name": "widget",
                             "title": "B"})
        embed_seam.shutdown_write_async(drain=True, timeout=10.0)
        rows = proj.g.ro_query(
            "MATCH (n:Object {id: $k}) RETURN n.embedding",
            params={"k": "obj-real-1"}).result_set
        assert rows and rows[0][0] is not None
        landed = list(rows[0][0])
        assert landed and abs(float(landed[0]) - 0.25) < 1e-6

        # Moved text + declined queue + empty sync fallback -> stale vector is
        # cleared and stays NULL.
        monkeypatch.setattr(embed_seam, "submit_write_async",
                            lambda *a, **k: False)
        monkeypatch.setattr(embeddings, "encode_for_row",
                            lambda *a, **k: None, raising=True)
        proj._upsert_object({"id": "obj-real-1", "name": "widget",
                             "title": "C"})
        rows = proj.g.ro_query(
            "MATCH (n:Object {id: $k}) RETURN n.embedding",
            params={"k": "obj-real-1"}).result_set
        assert not rows or rows[0][0] is None, (
            f"moved-text declined write kept a stale vector: {rows}")
    finally:
        embed_seam.shutdown_write_async(drain=True, timeout=5.0)
        proj.close()


def test_lifespan_async_queue_drain_is_off_loop_and_shares_deadline(monkeypatch):
    """The hosted lifespan's queue drain runs off the event-loop thread and
    spends the shared shutdown deadline (not a second budget)."""
    import asyncio

    calls: list[tuple[bool, float]] = []

    def _fake_shutdown(*, drain: bool = True, timeout: float | None = None) -> None:
        calls.append((drain, timeout))
        time.sleep(0.2)

    monkeypatch.setattr(embed_seam, "shutdown_write_async", _fake_shutdown)

    async def _run() -> float:
        tick_at: list[float] = []

        async def _tick() -> None:
            await asyncio.sleep(0.02)
            tick_at.append(time.monotonic())

        started = time.monotonic()
        task = asyncio.create_task(_tick())
        await ha._drain_write_embed_queue(started + 0.5)
        await task
        return tick_at[0] - started

    tick_latency = asyncio.run(_run())
    assert calls and calls[0][0] is True, calls
    assert 0.0 <= calls[0][1] <= 0.5, calls
    assert tick_latency < 0.15, (
        f"queue drain blocked the event loop for {tick_latency:.3f}s")


def test_http_server_handler_timeout_closes_stalled_connection(monkeypatch):
    """A stalled OR slow-dripping client is closed by the whole-request
    deadline, not left pinned to a handler thread."""
    from tortoise import embed_http_server as ehs

    # Pin the PRODUCTION default first, then shorten it for a fast test: deleting
    # or unbounding the class attribute must redden this assertion.
    assert (isinstance(ehs._Handler.timeout, (int, float))
            and 0 < ehs._Handler.timeout <= 60), ehs._Handler.timeout
    monkeypatch.setattr(ehs._Handler, "timeout", 0.3)
    with EmbedHttpServer(encoder=_encoder, model="test-model", dim=2) as server:
        parsed = urllib.parse.urlsplit(server.url)
        # (a) fully idle socket after a partial request
        sock = socket.create_connection((parsed.hostname, parsed.port),
                                        timeout=2.0)
        try:
            sock.sendall(b"POST /embed HTTP/1.1\r\nHost: x\r\n")
            sock.settimeout(3.0)
            assert sock.recv(1024) == b"", "stalled connection was not closed"
        finally:
            sock.close()
        # (b) slowloris: one byte per <timeout> resets a per-recv timeout, so
        # only a whole-request deadline closes the connection.
        drip = socket.create_connection((parsed.hostname, parsed.port),
                                        timeout=2.0)
        try:
            started = time.monotonic()
            closed_on_send = False
            for byte in b"POST /embed HTTP/1.1\r\nHost: x\r\n\r\n":
                try:
                    drip.sendall(bytes([byte]))
                except OSError:
                    closed_on_send = True
                    break
                time.sleep(0.15)
                if time.monotonic() - started > 2.0:
                    break
            if not closed_on_send:
                drip.settimeout(3.0)
                assert drip.recv(1024) == b"", (
                    "slow-dripping connection was not closed by the deadline")
            assert time.monotonic() - started < 2.0
        finally:
            drip.close()


def test_http_server_bounds_concurrent_handlers(monkeypatch):
    """The handler cap refuses a connection beyond max_connections instead of
    spawning unbounded threads."""
    from tortoise import embed_http_server as ehs

    gated = _GatedEmbed()
    monkeypatch.setattr(ehs._Handler, "timeout", 5.0)
    monkeypatch.setattr(ehs._Server, "max_connections", 1)
    with EmbedHttpServer(encoder=gated, model="test-model",
                         dim=2) as server:
        payload = json.dumps({"model": "test-model",
                              "texts": ["a"]}).encode("utf-8")
        first = socket.create_connection(
            (urllib.parse.urlsplit(server.url).hostname,
             urllib.parse.urlsplit(server.url).port), timeout=2.0)
        try:
            first.sendall(
                b"POST /embed HTTP/1.1\r\nHost: x\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n"
                + payload)
            # Deterministic: wait until the first handler is OBSERVABLY inside
            # the encoder (which holds the only slot), not a fixed sleep.
            assert gated.entered.wait(10.0), (
                "first request never occupied the handler slot")
            refused = False
            try:
                urllib.request.urlopen(server.url + "/health", timeout=2.0)
            except (urllib.error.URLError, ConnectionError, OSError):
                refused = True
            assert refused, (
                "a second concurrent connection was served despite "
                "max_connections=1")
        finally:
            gated.release.set()
            first.close()


def test_http_server_rejects_partial_or_empty_vector_answers():
    """An encoder answering fewer rows than texts, or an empty vector row, is
    a 500 (fail-closed), never a 200 with a partial/malformed table."""
    cases = (
        lambda texts: [[1.0] for _ in texts[: max(0, len(texts) - 1)]],
        lambda texts: [[] for _ in texts],
    )
    for encoder in cases:
        with EmbedHttpServer(encoder=encoder, model="test-model",
                             dim=1) as server:
            req = urllib.request.Request(
                server.embed_url,
                data=json.dumps({"model": "test-model",
                                 "texts": ["a", "b"]}).encode("utf-8"),
                headers={"content-type": "application/json"})
            with pytest.raises(urllib.error.HTTPError) as excinfo:
                urllib.request.urlopen(req, timeout=5)
            assert excinfo.value.code == 500, excinfo.value.code
