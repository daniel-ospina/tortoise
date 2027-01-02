"""Coarse-grained regression coverage for #16154 (MCP P0 reliability) and #16890.

All tests run purely against disposable fakes/tmp_path/embedded SDK instances.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from types import SimpleNamespace

import pytest
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

from tortoise import (
    embed_seam,
    fallback_snapshot,
    mcp_auth,
    mcp_server,
    monitoring,
    read_stages,
)
from tortoise import record_projection as rp
from tortoise import record_writer as rw
from tortoise import skos_type_seeder as seeder
from tortoise.embeddings import EmbeddingModel
from tortoise.search_engine import QUERY_EMBED_BUDGET_EXCEEDED

# ── #16890: graph-bound credential self-match ────────────────────────────────

_ORG = "org_3326a01ea34ae595d84de5d8f9"
_DEFAULT_STABLE = "g_2b7e4c9d1a6f8035"
_DEFAULT_NS = f"{_ORG}_{_DEFAULT_STABLE}"

_DEFAULT_ROW = {
    "graph_id": "default",
    "stable_id": _DEFAULT_STABLE,
    "org_id": _ORG,
    "name": "live-v4",
    "kind": "default",
    "namespace": _DEFAULT_NS,
    "status": "active",
}
_CUSTOM_ROW = {
    "graph_id": "g_custom_1",
    "stable_id": "g_custom_1",
    "org_id": _ORG,
    "name": "Research",
    "kind": "custom",
    "namespace": f"{_ORG}_g_custom_1",
    "status": "active",
}
_DUP_1 = {
    "graph_id": "g_dup_1",
    "stable_id": "g_dup_1",
    "org_id": _ORG,
    "name": "Shared",
    "kind": "custom",
    "namespace": f"{_ORG}_g_dup_1",
    "status": "active",
}
_DUP_2 = {
    "graph_id": "g_dup_2",
    "stable_id": "g_dup_2",
    "org_id": _ORG,
    "name": "Shared",
    "kind": "custom",
    "namespace": f"{_ORG}_g_dup_2",
    "status": "active",
}
_DELETED = {
    "graph_id": "g_deleted",
    "stable_id": "g_deleted",
    "org_id": _ORG,
    "name": "Deleted",
    "kind": "custom",
    "namespace": f"{_ORG}_g_deleted",
    "status": "deleted",
}
_FOREIGN = {
    "graph_id": "g_foreign",
    "stable_id": "g_foreign",
    "org_id": "org_other",
    "name": "Foreign",
    "kind": "custom",
    "namespace": "org_other_g_foreign",
    "status": "active",
}
_ALL_ROWS = [_DEFAULT_ROW, _CUSTOM_ROW, _DUP_1, _DUP_2, _DELETED, _FOREIGN]


def test_graph_bound_default_and_custom_credential_self_match_only(monkeypatch):
    """#16890: graph-bound credential accepts its own graph and refuses all others."""
    monkeypatch.setattr(mcp_auth, "reachable_graph_rows", lambda org_id: _ALL_ROWS)
    monkeypatch.setattr(
        "tortoise.supabase_control.is_supabase_enabled", lambda: True)

    tok_org = mcp_auth._current_org_id.set(_ORG)
    tok_gid = mcp_auth._current_graph_id.set(_DEFAULT_STABLE)
    tok_ns = mcp_auth._current_graph_namespace.set(_DEFAULT_NS)
    try:
        for self_ref in (_DEFAULT_NS, _DEFAULT_STABLE, "live-v4", "default"):
            plan = mcp_auth.apply_graph_target(self_ref)
            if self_ref == "default":
                assert plan is None
            else:
                assert plan is not None and plan["kind"] == "default"
            assert mcp_auth.record_tenant_for_graph(plan) is None
            assert mcp_auth._current_graph_id.get() == _DEFAULT_STABLE
            assert mcp_auth._current_graph_namespace.get() == _DEFAULT_NS

        for bad_ref in (
            "g_custom_1",
            "Research",
            "g_unknown",
            "Shared",
            "g_deleted",
            "g_foreign",
        ):
            with pytest.raises(mcp_auth.GraphTargetError):
                mcp_auth.apply_graph_target(bad_ref)
            assert mcp_auth._current_graph_id.get() == _DEFAULT_STABLE
            assert mcp_auth._current_graph_namespace.get() == _DEFAULT_NS
    finally:
        mcp_auth._current_graph_namespace.reset(tok_ns)
        mcp_auth._current_graph_id.reset(tok_gid)
        mcp_auth._current_org_id.reset(tok_org)

    # Custom-graph-bound credential keeps accepting itself and refusing default/others.
    tok_org = mcp_auth._current_org_id.set(_ORG)
    tok_gid = mcp_auth._current_graph_id.set("g_custom_1")
    tok_ns = mcp_auth._current_graph_namespace.set(f"{_ORG}_g_custom_1")
    try:
        for self_ref in ("g_custom_1", f"{_ORG}_g_custom_1", "Research"):
            plan = mcp_auth.apply_graph_target(self_ref)
            assert plan is not None and plan["graph_id"] == "g_custom_1"
        for bad_ref in ("default", _DEFAULT_STABLE, _DEFAULT_NS, "live-v4", "g_unknown"):
            with pytest.raises(mcp_auth.GraphTargetError):
                mcp_auth.apply_graph_target(bad_ref)
            assert mcp_auth._current_graph_id.get() == "g_custom_1"
    finally:
        mcp_auth._current_graph_namespace.reset(tok_ns)
        mcp_auth._current_graph_id.reset(tok_gid)
        mcp_auth._current_org_id.reset(tok_org)


def test_graph_bound_idless_default_row_matches_only_its_own_namespace(monkeypatch):
    """#16890 F4: the namespace arm matches an id-less default row, nothing looser."""
    idless_default = {k: v for k, v in _DEFAULT_ROW.items() if k != "stable_id"}
    monkeypatch.setattr(
        mcp_auth, "reachable_graph_rows", lambda org_id: [idless_default])
    monkeypatch.setattr(
        "tortoise.supabase_control.is_supabase_enabled", lambda: True)
    tok_org = mcp_auth._current_org_id.set(_ORG)
    tok_gid = mcp_auth._current_graph_id.set(_DEFAULT_NS)
    tok_ns = mcp_auth._current_graph_namespace.set(_DEFAULT_NS)
    try:
        assert mcp_auth.apply_graph_target("default") is None
        tok_bad_ns = mcp_auth._current_graph_namespace.set("org_other_g_default")
        try:
            with pytest.raises(mcp_auth.GraphTargetError):
                mcp_auth.apply_graph_target("default")
        finally:
            mcp_auth._current_graph_namespace.reset(tok_bad_ns)
    finally:
        mcp_auth._current_graph_namespace.reset(tok_ns)
        mcp_auth._current_graph_id.reset(tok_gid)
        mcp_auth._current_org_id.reset(tok_org)


# ── #16154: hybrid search timeout protections ────────────────────────────────


def test_saturated_hybrid_search_burns_query_budget_once_and_discloses(
    sdk_factory, monkeypatch,
):
    """#16154: decision + point legs share a budget-declined encode sentinel."""
    calls: list[str] = []

    class _FakeEncoder:
        def encode(self, texts, batch_size=32, show_progress_bar=False):
            return [[0.1, 0.2, 0.3, 0.4] for _ in texts]

    def _timeout_encode_query(text: str, *, max_wait_s=None):
        calls.append(text)
        raise embed_seam.QueryEmbedBudgetExceeded("saturated")

    monkeypatch.setattr(embed_seam, "QUERY_EMBED_BUDGET_S", 0.25)
    monkeypatch.setattr(embed_seam, "encode_query", _timeout_encode_query)
    monkeypatch.setattr(
        EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: _FakeEncoder()))
    monkeypatch.setattr(
        EmbeddingModel, "await_read_ready_reason",
        classmethod(lambda cls, budget: None))

    sdk = sdk_factory()
    try:
        sdk._create_point(
            "statement", "unique governance evals claim for budget sharing")
        sdk.create_entity(
            "event", "unique governance evals decision for budget sharing",
            eventKind="decision")
        trace: list[dict] = []
        status: dict = {}
        rows = sdk._tortoise_fts_query(
            "unique governance evals claim",
            limit=5,
            leg_trace=trace,
            read_status_out=status,
            _include_decisions=True,
        )
        assert len(calls) == 1, f"encode_query ran {len(calls)} times: {calls}"
        assert any("unique governance evals claim" in (r.get("content") or "") for r in rows)
        assert any("unique governance evals decision" in (r.get("content") or "") for r in rows)
        vec_entries = [e for e in trace if e.get("leg") == "vector"]
        assert vec_entries and vec_entries[0].get("reason") == QUERY_EMBED_BUDGET_EXCEEDED
        assert vec_entries[0].get("degraded") is True
    finally:
        sdk.close()


def test_query_embed_budget_decline_marks_the_truncation_marker_incomplete(
    sdk_factory, monkeypatch,
):
    """#13108: a dense leg whose bounded query encode timed out is a LOST leg.

    The plain point read (hosted GET /v1/search, MCP tortoise_search) runs no
    decision leg; the dense leg is never submitted because its query encode
    raised ``QueryEmbedBudgetExceeded``.  That is the leg's own deadline
    expiring — not the absent-embedder capability gap — so the always-on
    completeness marker must report the delivered rows as incomplete.
    """
    class _FakeEncoder:
        def encode(self, texts, batch_size=32, show_progress_bar=False):
            return [[0.1, 0.2, 0.3, 0.4] for _ in texts]

    def _timeout_encode_query(text: str, *, max_wait_s=None):
        raise embed_seam.QueryEmbedBudgetExceeded("saturated")

    monkeypatch.setattr(embed_seam, "encode_query", _timeout_encode_query)
    monkeypatch.setattr(
        EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: _FakeEncoder()))
    monkeypatch.setattr(
        EmbeddingModel, "await_read_ready_reason",
        classmethod(lambda cls, budget: None))

    sdk = sdk_factory()
    try:
        sdk._create_point(
            "statement", "unique dense-leg budget decline marker claim")
        trace: list[dict] = []
        status: dict = {}
        trunc: dict = {}
        rows = sdk._tortoise_fts_query(
            "unique dense-leg budget decline marker",
            limit=10,
            leg_trace=trace,
            read_status_out=status,
            _truncation_out=trunc,
        )
        assert rows, "the keyword leg should still answer"
        vec_entries = [e for e in trace if e.get("leg") == "vector"]
        assert vec_entries and vec_entries[0].get("reason") == QUERY_EMBED_BUDGET_EXCEEDED
        assert status.get("retrieval") == "keyword_only", status
        assert trunc.get("truncated") is True, trunc
        assert "total_available" not in trunc, trunc
    finally:
        sdk.close()


def test_background_capture_chunks_shrink_to_one_under_host_overload(monkeypatch):
    """#16154: overloaded host splits background capture batches into 1-text chunks."""
    started = threading.Event()
    release_first = threading.Event()
    recorded_batches: list[list[str]] = []
    lock = threading.Lock()

    class _TrackingBacking:
        name = "inprocess"

        def encode(self, texts, *, timeout_s=None):
            with lock:
                first = not recorded_batches
                batch = list(texts)
                recorded_batches.append(batch)
            if first:
                started.set()
                release_first.wait(timeout=5.0)
            return [[0.5, 0.5] for _ in texts]

        def close(self) -> None:
            return None

        def describe(self) -> dict:
            return {"backing": self.name}

    monkeypatch.setattr(embed_seam, "resolve_write_chunk_size", lambda: 8)
    monkeypatch.setattr(embed_seam, "resolve_write_host_backpressure", lambda: True)
    monkeypatch.setattr(embed_seam, "_write_host_overloaded", lambda: True)
    monkeypatch.setattr(embed_seam, "resolve_write_yield_ms", lambda: 0.0)
    embed_seam.install_backing(_TrackingBacking())
    try:
        bg_out: dict = {}
        q_out: dict = {}

        def _run_bg():
            with embed_seam.background_capture_lane():
                bg_out["rows"] = embed_seam.encode_texts(
                    ["t0", "t1", "t2", "t3"], timeout_s=5.0)

        bg = threading.Thread(target=_run_bg, daemon=True)
        bg.start()
        assert started.wait(timeout=5.0)

        q = threading.Thread(
            target=lambda: q_out.setdefault("vec", embed_seam.encode_query("Q")),
            daemon=True,
        )
        q.start()
        # Wait until the query ticket is queued behind the single in-flight text.
        deadline = time.monotonic() + 2.0
        collector = embed_seam._collector_for()
        while time.monotonic() < deadline:
            with collector._wakeup:
                if collector._query_queue:
                    break
            time.sleep(0.005)
        release_first.set()
        q.join(timeout=5.0)
        bg.join(timeout=5.0)

        assert not q.is_alive() and not bg.is_alive()
        assert recorded_batches[0] == ["t0"], recorded_batches
        assert len(bg_out["rows"]) == 4
    finally:
        release_first.set()
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_fallback_snapshot_skips_neural_encode_on_large_or_skipped_corpus(
    monkeypatch,
):
    """#16154: build_snapshot never runs synchronous neural encode over large/skipped corpora."""
    encode_calls: list[int] = []

    class _CountingEncoder:
        model_id = "fake-bge"

        def encode(self, texts, show_progress_bar=False):
            encode_calls.append(len(texts))
            return [[0.1, 0.2] for _ in texts]

    class _FakeGraph:
        def __init__(self, rows):
            self._rows = rows
            self.timeouts: list[object] = []

        def query(self, cypher, params=None, timeout=None):
            self.timeouts.append(timeout)
            if "count(n)" in cypher:
                return SimpleNamespace(result_set=[[len(self._rows)]])
            return SimpleNamespace(result_set=self._rows)

    # #16965: the snapshot query now returns a 10th column, labels(n), which the
    # builder grades strictly before a row enters the cached corpus.
    rows = [
        [f"p{i}", f"claim text alpha {i}", "statement", "live", False, "", False, "", "", ["Point"]]
        for i in range(6)
    ]
    graph = _FakeGraph(rows)
    proj = SimpleNamespace(g=graph)
    monkeypatch.setattr(
        EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: _CountingEncoder()))

    # 1. Corpus exceeds MAX_NEURAL_SNAPSHOT_POINTS -> skips neural encode, uses TF-IDF.
    monkeypatch.setattr(fallback_snapshot, "MAX_NEURAL_SNAPSHOT_POINTS", 3)
    with read_stages.request_stages(read_stages.begin()):
        snap_cap = fallback_snapshot.build_snapshot(proj)
    assert snap_cap is not None
    assert snap_cap["model_id"] is None
    assert encode_calls == []
    assert all(t == 1500 for t in graph.timeouts)

    # 2. skip_neural_snapshot(True) -> skips even under the point cap.
    monkeypatch.setattr(fallback_snapshot, "MAX_NEURAL_SNAPSHOT_POINTS", 500)
    with fallback_snapshot.skip_neural_snapshot(True):
        snap_skip = fallback_snapshot.build_snapshot(proj)
    assert snap_skip is not None
    assert snap_skip["model_id"] is None
    assert encode_calls == []

    # 3. A skipped-neural build must never publish into the shared cache.
    store = fallback_snapshot.FallbackSnapshotStore()
    key = ("16154-graph", ("file", "/tmp/16154"), None)
    encode_calls.clear()
    with fallback_snapshot.skip_neural_snapshot(True):
        snap_uncached = fallback_snapshot.get_or_build(
            proj, key, store=store)
    assert snap_uncached is not None
    assert snap_uncached["model_id"] is None
    assert store._store.get(key) is None
    assert encode_calls == []
    snap_healthy = fallback_snapshot.get_or_build(proj, key, store=store)
    assert snap_healthy is not None
    assert snap_healthy["model_id"] == "fake-bge"
    assert store._store.get(key) is snap_healthy


def test_budget_declined_read_skips_neural_snapshot_and_near_deadline_fallback(
    sdk_factory, monkeypatch,
):
    """#16154 F4: budget-exceeded read skips neural snapshot; near-deadline skips legacy fallback."""
    encode_calls: list[int] = []
    captured_snaps: list[dict] = []

    class _CountingEncoder:
        model_id = "fake-bge"

        def encode(self, texts, batch_size=32, show_progress_bar=False):
            encode_calls.append(len(texts))
            return [[0.1, 0.2, 0.3, 0.4] for _ in texts]

    def _timeout_encode_query(text, *, max_wait_s=None):
        raise embed_seam.QueryEmbedBudgetExceeded("saturated")

    monkeypatch.setattr(embed_seam, "encode_query", _timeout_encode_query)
    monkeypatch.setattr(
        EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: _CountingEncoder()))
    monkeypatch.setattr(
        EmbeddingModel, "await_read_ready_reason",
        classmethod(lambda cls, budget: None))

    real_search_snapshot = fallback_snapshot.search_snapshot

    def _recording_search_snapshot(query, snap, **kw):
        captured_snaps.append(snap)
        return real_search_snapshot(query, snap, **kw)

    monkeypatch.setattr(
        fallback_snapshot, "search_snapshot", _recording_search_snapshot)
    fallback_snapshot._store.clear()

    sdk = sdk_factory()
    try:
        sdk._create_point("statement", "unrelated stored content zeta zeta")
        encode_calls.clear()
        sdk._tortoise_fts_query("zzzzunmatchedquery", limit=5)
        assert captured_snaps, "fallback snapshot tier did not run"
        assert captured_snaps[0]["model_id"] is None
        assert encode_calls == []
    finally:
        sdk.close()
        fallback_snapshot._store.clear()

    # Near-deadline read: legacy self._query fallback must be skipped and
    # disclosed, with the truncation sink marked incomplete.
    sdk = sdk_factory()
    try:
        sdk._create_point("statement", "unrelated stored content omega omega")
        encode_calls.clear()
        snaps_before = len(captured_snaps)
        legacy_calls: list[int] = []
        monkeypatch.setattr(
            sdk, "_query", lambda *a, **k: legacy_calls.append(1) or [])
        trace: list[dict] = []
        trunc: dict = {}
        status: dict = {}
        timeline = read_stages.begin(started_at=time.monotonic() - 9.0)
        with read_stages.request_stages(timeline):
            rows = sdk._tortoise_fts_query(
                "zzzzunmatchedquery", limit=5, leg_trace=trace,
                read_status_out=status, _truncation_out=trunc)
        assert rows == []
        assert legacy_calls == []
        assert len(captured_snaps) == snaps_before
        assert encode_calls == []
        assert any(
            e.get("leg") == "fallback"
            and e.get("reason") == "budget_exhausted"
            and e.get("degraded") is True
            for e in trace), trace
        assert not any(
            e.get("reason") == "tfidf_snapshot" for e in trace), trace
        assert trunc.get("truncated") is True, trunc
    finally:
        sdk.close()


def test_budget_declined_read_never_encodes_query_for_cached_neural_snapshot(
    sdk_factory, monkeypatch,
):
    """#16908 P2: a cached NEURAL snapshot must not encode off-budget on a budget-declined read."""
    encode_calls: list[int] = []

    class _CountingEncoder:
        model_id = "fake-bge"

        def encode(self, texts, batch_size=32, show_progress_bar=False):
            encode_calls.append(len(texts))
            return [[0.1, 0.2, 0.3, 0.4] for _ in texts]

    def _timeout_encode_query(text, *, max_wait_s=None):
        raise embed_seam.QueryEmbedBudgetExceeded("saturated")

    monkeypatch.setattr(embed_seam, "encode_query", _timeout_encode_query)
    monkeypatch.setattr(
        EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: _CountingEncoder()))
    monkeypatch.setattr(
        EmbeddingModel, "await_read_ready_reason",
        classmethod(lambda cls, budget: None))
    fallback_snapshot._store.clear()

    captured_snaps: list[dict] = []
    real_search_snapshot = fallback_snapshot.search_snapshot

    def _recording_search_snapshot(query, snap, **kw):
        captured_snaps.append(snap)
        return real_search_snapshot(query, snap, **kw)

    monkeypatch.setattr(
        fallback_snapshot, "search_snapshot", _recording_search_snapshot)

    sdk = sdk_factory()
    try:
        sdk._create_point(
            "statement", "cached neural snapshot corpus omega omega")
        proj = sdk._get_proj()
        key = fallback_snapshot.snapshot_key(
            proj, getattr(sdk, "_namespace", None))
        # Build a HEALTHY (neural) snapshot and cache it in the shared store —
        # the shape a <=500-point graph has after any healthy fallback read
        # within the 60s TTL.
        snap_neural = fallback_snapshot.get_or_build(
            proj, key, store=fallback_snapshot._store)
        assert snap_neural is not None and snap_neural["model_id"] == "fake-bge"
        assert fallback_snapshot._store.get(key) is snap_neural
        encode_calls.clear()

        # A budget-declined read that REACHES the snapshot tier hits that
        # CACHED neural snapshot: scoring must not call model.encode on the
        # request thread, and falls back to the sparse scorer.
        sdk._tortoise_fts_query("zzzzunmatchedquery", limit=5)
        assert captured_snaps, "fallback snapshot tier did not run"
        assert captured_snaps[0]["model_id"] == "fake-bge", captured_snaps[0]
        assert encode_calls == [], (
            "budget-declined read encoded its query through the neural model: "
            f"{encode_calls}")
    finally:
        sdk.close()
        fallback_snapshot._store.clear()


def test_commit_time_abandoned_ticket_never_enters_backing_encode():
    """#16154 F4: abandonment rechecked at commit time prevents a blocking encode."""
    encode_calls: list[list[str]] = []
    ticket = embed_seam._Ticket("abandoned-before-encode")

    class _Backing:
        name = "fake"

        def encode(self, texts, *, timeout_s=None):
            encode_calls.append(list(texts))
            return [[0.1, 0.2] for _ in texts]

        def close(self) -> None:
            return None

        def describe(self) -> dict:
            return {"backing": self.name}

    def _factory():
        # Abandoned AFTER the first pass, BEFORE per-ticket commit.
        ticket.abandoned = True
        return _Backing()

    collector = embed_seam._Collector(_factory)
    collector._fire([ticket])
    assert encode_calls == []


def test_mcp_ui_enrichment_skipped_when_deadline_near_and_reads_use_read_pool(
    monkeypatch,
):
    """#16154: UI enrichment skips near deadline; HTTP MCP reads run on read pool."""
    enrich_called: list[str] = []
    monkeypatch.setattr(
        mcp_server, "_build_ui_enrichment_sync",
        lambda name, arguments, payload: (enrich_called.append(name) or (None, None)),
    )

    sample_result = ToolResult(
        content=[TextContent(type="text", text='{"id": "p_1"}')],
        structured_content={"id": "p_1"},
    )

    async def _fake_original(name, arguments, *, version=None, run_middleware=True):
        return sample_result

    monkeypatch.setattr(mcp_server, "_original_call_tool", _fake_original)

    async def _run_enrich_skip():
        tok = mcp_server._WAIT_BOUND_DEADLINE.set(time.monotonic() + 0.2)
        try:
            res = await mcp_server._dispatch_with_ui_enrichment_inner(
                "tortoise_get", {"id_or_url": "p_1"})
            assert res is sample_result
        finally:
            mcp_server._WAIT_BOUND_DEADLINE.reset(tok)

    asyncio.run(_run_enrich_skip())
    assert enrich_called == []

    # Verify interactive read tool runs on dedicated `tortoise-read-*` pool thread in HTTP mode.
    provider = getattr(mcp_server.mcp, "_local_provider", None)
    components = getattr(provider, "_components", {})
    read_tool = next(
        comp for comp in components.values()
        if getattr(comp, "name", None) == "tortoise_search"
    )
    seen_threads: list[str] = []
    orig_fn = read_tool.fn

    def _probe_fn(*args, **kwargs):
        seen_threads.append(threading.current_thread().name)
        return {"connected": True}

    monkeypatch.setattr(read_tool, "fn", _probe_fn)
    try:
        async def _run_read():
            tok_mode = mcp_auth._transport_mode.set("http")
            tok_dl = mcp_server._WAIT_BOUND_DEADLINE.set(time.monotonic() + 10.0)
            try:
                return await read_tool.run({})
            finally:
                mcp_server._WAIT_BOUND_DEADLINE.reset(tok_dl)
                mcp_auth._transport_mode.reset(tok_mode)

        res = asyncio.run(_run_read())
        assert res is not None
        assert seen_threads and seen_threads[0].startswith("tortoise-read"), seen_threads
    finally:
        monkeypatch.setattr(read_tool, "fn", orig_fn)

    assert "tortoise_write_tool" in mcp_server._MCP_INTERACTIVE_WRITE_TOOLS
    assert "tortoise_write_tool" not in mcp_server._MCP_INTERACTIVE_READ_TOOLS
    assert "tortoise_admin_tool" in mcp_server._MCP_INTERACTIVE_WRITE_TOOLS
    assert "tortoise_admin_tool" not in mcp_server._MCP_INTERACTIVE_READ_TOOLS
    admin_tool = next(
        comp for comp in components.values()
        if getattr(comp, "name", None) == "tortoise_admin_tool"
    )
    assert admin_tool.__class__.__name__ == "_WriteLaneFunctionTool"


def test_mcp_ui_enrichment_timeout_clamped_inside_deadline(monkeypatch):
    """#16908 P3: the UI-enrichment call's timeout is clamped to the remaining deadline."""
    seen_timeouts: list[float | None] = []

    async def _fake_run_control_plane_call(fn, *, op, pool="auth", timeout=None, **kw):
        seen_timeouts.append(timeout)
        return (None, None)

    monkeypatch.setattr(
        monitoring, "run_control_plane_call", _fake_run_control_plane_call)
    monkeypatch.setattr(
        mcp_server, "_build_ui_enrichment_sync",
        lambda name, arguments, payload: (None, None),
    )
    sample_result = ToolResult(
        content=[TextContent(type="text", text='{"id": "p_1"}')],
        structured_content={"id": "p_1"},
    )

    async def _fake_original(name, arguments, *, version=None, run_middleware=True):
        return sample_result

    monkeypatch.setattr(mcp_server, "_original_call_tool", _fake_original)

    async def _run_clamped():
        tok = mcp_server._WAIT_BOUND_DEADLINE.set(time.monotonic() + 1.5)
        try:
            res = await mcp_server._dispatch_with_ui_enrichment_inner(
                "tortoise_get", {"id_or_url": "p_1"})
            assert res is sample_result
        finally:
            mcp_server._WAIT_BOUND_DEADLINE.reset(tok)

    asyncio.run(_run_clamped())
    assert len(seen_timeouts) == 1, seen_timeouts
    # rem=1.5 -> min(2.0, max(0.2, rem - 0.3)) = 1.2. An unclamped 2.0 is RED.
    assert seen_timeouts[0] is not None
    assert 0.9 <= seen_timeouts[0] <= 1.21, seen_timeouts


def test_mcp_bulkheads_clamp_to_deadline_and_read_refusal_shape(monkeypatch):
    """#16154: read/write lane bounds stay under the transport deadline; read refusal is retryable."""
    provider = getattr(mcp_server.mcp, "_local_provider", None)
    components = getattr(provider, "_components", {})
    read_tool = next(
        comp for comp in components.values()
        if getattr(comp, "name", None) == "tortoise_search"
    )
    write_tool = next(
        comp for comp in components.values()
        if getattr(comp, "name", None) == "tortoise_write_tool"
    )
    calls: list[dict] = []

    async def _record_call(fn, *, op, pool="auth", timeout=None, **kw):
        calls.append({"op": op, "pool": pool, "timeout": timeout})
        return {"ok": True}

    monkeypatch.setattr(monitoring, "run_control_plane_call", _record_call)

    async def _run_both():
        tok_mode = mcp_auth._transport_mode.set("http")
        tok_dl = mcp_server._WAIT_BOUND_DEADLINE.set(time.monotonic() + 1.0)
        try:
            await read_tool.run({})
            await write_tool.run({"name": "manage_choices", "arguments": {}})
        finally:
            mcp_server._WAIT_BOUND_DEADLINE.reset(tok_dl)
            mcp_auth._transport_mode.reset(tok_mode)

    asyncio.run(_run_both())
    read_call = next(c for c in calls if c["pool"] == "read")
    write_call = next(c for c in calls if c["pool"] == "write")
    assert read_call["op"] == "mcp.read.tortoise_search"
    assert write_call["op"] == "mcp.write.tortoise_write_tool"
    assert read_call["timeout"] is not None and read_call["timeout"] <= 0.6, read_call
    assert write_call["timeout"] is not None and write_call["timeout"] <= 0.6, write_call

    # An already-expired deadline still clamps both lanes to the minimal floor.
    calls.clear()

    async def _run_past_deadline():
        tok_mode = mcp_auth._transport_mode.set("http")
        tok_dl = mcp_server._WAIT_BOUND_DEADLINE.set(time.monotonic() - 1.0)
        try:
            await read_tool.run({})
            await write_tool.run({"name": "manage_choices", "arguments": {}})
        finally:
            mcp_server._WAIT_BOUND_DEADLINE.reset(tok_dl)
            mcp_auth._transport_mode.reset(tok_mode)

    asyncio.run(_run_past_deadline())
    read_past = next(c for c in calls if c["pool"] == "read")
    write_past = next(c for c in calls if c["pool"] == "write")
    assert 0.4 <= read_past["timeout"] <= 0.6, read_past
    assert 0.4 <= write_past["timeout"] <= 0.6, write_past

    async def _raise_offload(fn, *, op, pool="auth", timeout=None, **kw):
        raise monitoring.ControlPlaneOffloadError("read bound expired")

    monkeypatch.setattr(monitoring, "run_control_plane_call", _raise_offload)

    async def _run_refusal():
        tok_mode = mcp_auth._transport_mode.set("http")
        tok_dl = mcp_server._WAIT_BOUND_DEADLINE.set(time.monotonic() + 5.0)
        try:
            return await read_tool.run({})
        finally:
            mcp_server._WAIT_BOUND_DEADLINE.reset(tok_dl)
            mcp_auth._transport_mode.reset(tok_mode)

    res = asyncio.run(_run_refusal())
    blob = repr(getattr(res, "structured_content", None)) + repr(
        getattr(res, "content", None)) + repr(res)
    assert "graph_unavailable" in blob, blob
    assert "retryable" in blob and "True" in blob, blob


def test_connection_report_bounds_query_and_falls_back_without_timeout_kwarg(
    sdk_factory, monkeypatch,
):
    """#16154 F4: advisory scan passes timeout=500 and tolerates a TypeError driver."""
    from tortoise import sdk as sdk_mod

    sdk = sdk_factory()
    try:
        monkeypatch.setattr(sdk_mod, "_composite_write_active", lambda: False)
        seen: list[dict] = []

        class _GraphOk:
            def query(self, cypher, **kw):
                seen.append(kw)
                return SimpleNamespace(
                    result_set=[["p1", "alpha beta", "name", "label", False]])

        monkeypatch.setattr(sdk, "_get_proj", lambda: SimpleNamespace(g=_GraphOk()))
        report = sdk._connection_report({"k1": "alpha beta"})
        assert report["stored"]["checked"]["rows_scanned"] == 1
        assert seen and seen[0].get("timeout") == 500, seen

        class _GraphNoTimeout:
            def query(self, cypher, **kw):
                if "timeout" in kw:
                    raise TypeError("unexpected keyword argument 'timeout'")
                return SimpleNamespace(
                    result_set=[["p1", "alpha beta", "name", "label", False]])

        monkeypatch.setattr(
            sdk, "_get_proj", lambda: SimpleNamespace(g=_GraphNoTimeout()))
        report2 = sdk._connection_report({"k1": "alpha beta"})
        assert report2["stored"]["checked"]["rows_scanned"] == 1
    finally:
        sdk.close()


# ── #16154: interactive write protections ────────────────────────────────────


def test_live_skos_seed_skips_backfill_records_error_and_backs_off(monkeypatch):
    """#16154: live writes skip historical backfill, mark error stage, and back off exponentially."""
    seeder._SEEDED_RECORD_TENANTS.clear()
    seeder._RECORD_SEED_COOLDOWN_UNTIL.clear()
    seeder._RECORD_SEED_FAILURE_STREAK.clear()
    rw._reset_skos_backfill_state()
    seeder._SEED_KEY_LOCKS.clear()

    dsn = "postgresql://u:p@h:5432/tortoise"
    org_id, graph_id = "org-16154-seed", "graph-16154-seed"
    record = {"type": "EventRecorded", "id": "ev_1", "eventKind": "decision"}

    clock = {"now": 5000.0}
    monkeypatch.setattr(seeder.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(rw, "record_dsn", lambda dsn_arg=None: dsn)
    monkeypatch.setattr(rw, "record_live_allocate", lambda: False)
    monkeypatch.setattr(rw, "_measure_written_bytes", lambda *a, **kw: None)
    monkeypatch.setattr(rw, "_record_written_bytes", lambda *a, **kw: None)
    monkeypatch.setattr(
        rp, "replay",
        lambda records, conn, **kw: SimpleNamespace(
            events=len(records), statements=1, first_seq=1, last_seq=1),
    )

    stage_events: list[tuple[str, str]] = []
    monkeypatch.setattr(
        monitoring, "record_write_stage",
        lambda stage, elapsed, *, op="", outcome="ok": stage_events.append((stage, outcome)),
    )
    scheduled: list[dict] = []

    def _capture_backfill(**kw):
        scheduled.append(kw)
        return True

    monkeypatch.setattr(
        rw, "_schedule_skos_relation_backfill", _capture_backfill)

    class _PgError(Exception):
        def __init__(self, pgcode: str) -> None:
            super().__init__("timeout")
            self.pgcode = pgcode

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            return None

        def fetchone(self):
            # Satisfies record_projection._apply_tenant_scope for the deferred
            # backfill pass (tenant read-back == org_id, bypassing=False).
            return (org_id, False)

    class _Conn:
        def __init__(self):
            self.info = SimpleNamespace(transaction_status=0)
            self.autocommit = False

        def cursor(self):
            return _Cursor()

        def commit(self):
            return None

        def rollback(self):
            return None

        def close(self):
            return None

    backfill_flags: list[bool] = []
    fail_mode = {"active": True}

    def _fake_seed(**kw):
        backfill_flags.append(kw.get("backfill_relations"))
        if fail_mode["active"]:
            raise _PgError("57014")
        return {"applied": 1}

    monkeypatch.setattr(seeder, "_record_vocabulary_present", lambda *a, **kw: False)
    monkeypatch.setattr(seeder, "seed_type_schemes_to_store", _fake_seed)
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: _Conn())

    # Attempt 1 fails -> error stage recorded, 60s cooldown.
    res1 = rw.write_live_record(record, tenant=(org_id, graph_id), seq=1, allocate=False)
    assert res1 is not None and res1.applied
    assert backfill_flags == [False]
    assert ("skos_seed", "error") in stage_events
    assert seeder._seed_cooldown_remaining((dsn, org_id, graph_id)) == pytest.approx(60.0)

    # The _SeedCooldownActive race path records its own skip outcome.
    with monkeypatch.context() as m:
        m.setattr(
            seeder, "record_type_schemes_seed_in_cooldown",
            lambda *a, **kw: False)

        def _raise_seed_cooldown(*a, **kw):
            raise seeder._SeedCooldownActive("active")

        m.setattr(
            seeder, "ensure_record_type_schemes_seeded",
            _raise_seed_cooldown)
        stage_events.clear()
        res_cd = rw.write_live_record(
            record, tenant=(org_id, graph_id), seq=1, allocate=False)
        assert res_cd is not None and res_cd.applied
        assert ("skos_seed", "cooldown_skipped") in stage_events
        assert backfill_flags == [False]

    # A _SeedConnectionUnsupported skip (a non-driver stub connection) must
    # not record the seed as outcome="ok" — it never ran (#16908 review P3).
    with monkeypatch.context() as m:
        def _raise_unsupported(*a, **kw):
            raise seeder._SeedConnectionUnsupported("stub connection")

        m.setattr(
            seeder, "ensure_record_type_schemes_seeded", _raise_unsupported)
        stage_events.clear()
        res_unsup = rw.write_live_record(
            record, tenant=("org-16154-unsup", "graph-16154-unsup"),
            seq=1, allocate=False)
        assert res_unsup is not None and res_unsup.applied
        assert ("skos_seed", "unsupported_skipped") in stage_events, stage_events

    # Advance past first cooldown; Attempt 2 fails -> 120s cooldown.
    clock["now"] += 61.0
    res2 = rw.write_live_record(record, tenant=(org_id, graph_id), seq=2, allocate=False)
    assert res2 is not None and res2.applied
    assert backfill_flags == [False, False]
    assert seeder._seed_cooldown_remaining((dsn, org_id, graph_id)) == pytest.approx(120.0)

    # Advance past second cooldown; Attempt 3 succeeds -> marks seeded & clears streak.
    clock["now"] += 121.0
    fail_mode["active"] = False
    res3 = rw.write_live_record(record, tenant=(org_id, graph_id), seq=3, allocate=False)
    assert res3 is not None and res3.applied
    assert (dsn, org_id, graph_id) in seeder._SEEDED_RECORD_TENANTS
    assert (dsn, org_id, graph_id) not in seeder._RECORD_SEED_FAILURE_STREAK
    assert ("skos_seed", "ok") in stage_events
    # The historical backfill is queued on the bounded out-of-band worker,
    # not lost permanently behind the seeded marker (#16892).
    assert len(scheduled) == 1, scheduled
    assert scheduled[0]["dsn"] == dsn
    assert scheduled[0]["org_id"] == org_id
    assert scheduled[0]["graph_id"] == graph_id

    # Exponential cooldown caps at 600 s (60, 120, 240, 480, 600, 600).
    cap_org, cap_graph = "org-16154-cap", "graph-16154-cap"
    fail_mode["active"] = True
    for delay in (60.0, 120.0, 240.0, 480.0, 600.0, 600.0):
        clock["now"] += 1000.0
        res = rw.write_live_record(
            record, tenant=(cap_org, cap_graph), seq=1, allocate=False)
        assert res is not None and res.applied
        assert seeder._seed_cooldown_remaining(
            (dsn, cap_org, cap_graph)) == pytest.approx(delay)


def test_record_seed_failure_backoff_saturates_past_float_exponent(monkeypatch):
    """#16908 P2: a huge failure streak keeps the capped cooldown instead of OverflowError."""
    seeder._RECORD_SEED_COOLDOWN_UNTIL.clear()
    seeder._RECORD_SEED_FAILURE_STREAK.clear()
    clock = {"now": 9000.0}
    monkeypatch.setattr(seeder.time, "monotonic", lambda: clock["now"])
    key = ("postgresql://u:p@h:5432/tortoise", "org-16908", "graph-16908")
    # Past the point where 2 ** (streak - 1) overflows a float (streak 1025).
    seeder._RECORD_SEED_FAILURE_STREAK[key] = 2000
    seeder._note_record_seed_failure(key)
    assert seeder._seed_cooldown_remaining(key) == pytest.approx(
        seeder.RECORD_SEED_FAILURE_COOLDOWN_MAX_SECONDS)


def test_http_onboarding_offloads_and_write_timeout_salvages_and_tracks(monkeypatch):
    """#16154: HTTP onboarding queues off-loop; write-lane timeout salvages done or records outcome."""
    org_id = "org_16154_onboard"
    mcp_server._onboarding_state_cache.pop(org_id, None)

    queued_ops: list[tuple[str, str]] = []
    ran_inline: list[str] = []
    monkeypatch.setattr(
        mcp_server, "_run_onboarding_auto_complete_sync",
        lambda oid, dec, point: ran_inline.append(f"{oid}:{dec}"),
    )
    monkeypatch.setattr(
        monitoring, "submit_control_plane_best_effort",
        lambda fn, *, pool, op, on_refused=None: (
            queued_ops.append((pool, op)) or True),
    )
    stage_outcomes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        monitoring, "record_write_stage",
        lambda stage, elapsed, *, op="", outcome="ok": stage_outcomes.append((stage, outcome)),
    )

    tok_org = mcp_auth._current_org_id.set(org_id)
    tok_mode = mcp_auth._transport_mode.set("http")
    try:
        mcp_server._maybe_onboarding_auto_complete(decision_observed=True)
    finally:
        mcp_auth._transport_mode.reset(tok_mode)
        mcp_auth._current_org_id.reset(tok_org)

    assert queued_ops == [("metering", "mcp.onboarding_auto_complete")]
    assert ran_inline == []
    assert stage_outcomes == [("onboarding", "queued")]

    # Stdio stays inline.
    tok_org = mcp_auth._current_org_id.set(org_id)
    tok_mode = mcp_auth._transport_mode.set("stdio")
    try:
        mcp_server._maybe_onboarding_auto_complete(decision_observed=False)
    finally:
        mcp_auth._transport_mode.reset(tok_mode)
        mcp_auth._current_org_id.reset(tok_org)

    assert ran_inline == [f"{org_id}:False"]
    assert stage_outcomes[-1] == ("onboarding", "ok")

    # Refused metering submission falls back to inline and never claims "queued".
    stage_outcomes.clear()
    ran_inline.clear()
    queued_ops.clear()
    monkeypatch.setattr(
        monitoring, "submit_control_plane_best_effort",
        lambda fn, *, pool, op, on_refused=None: (
            queued_ops.append((pool, op)) or False),
    )
    org_refused = "org_16154_onboard_refused"
    mcp_server._onboarding_state_cache.pop(org_refused, None)
    tok_org = mcp_auth._current_org_id.set(org_refused)
    tok_mode = mcp_auth._transport_mode.set("http")
    try:
        mcp_server._maybe_onboarding_auto_complete(decision_observed=True)
    finally:
        mcp_auth._transport_mode.reset(tok_mode)
        mcp_auth._current_org_id.reset(tok_org)
    assert queued_ops == [("metering", "mcp.onboarding_auto_complete")]
    assert ran_inline == [f"{org_refused}:True"]
    assert stage_outcomes == [("onboarding", "ok")]

    # 1. Done future at boundary is salvaged instead of returning false timeout error.
    done_fut: concurrent.futures.Future = concurrent.futures.Future()
    done_fut.set_result({"node": {"id": "ev_salvaged"}})
    salvaged, val = mcp_server._salvage_or_track_write_timeout(
        done_fut, "tortoise_create_entity")
    assert salvaged is True
    assert val == {"node": {"id": "ev_salvaged"}}

    # 2. Still-running future registers wait_bound_outcome callback.
    outcomes: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        monitoring, "record_wait_bound_outcome",
        lambda surface, outcome, *, tool=None: outcomes.append((surface, outcome, tool)),
    )
    pending_fut: concurrent.futures.Future = concurrent.futures.Future()
    salvaged, val = mcp_server._salvage_or_track_write_timeout(
        pending_fut, "tortoise_create_entity")
    assert salvaged is False and val is None
    pending_fut.set_result({"node": {"id": "ev_late"}})
    assert outcomes == [(
        monitoring.WAIT_BOUND_SURFACE_MCP, "landed", "tortoise_create_entity")]
    mcp_server._onboarding_jobs_inflight.pop(org_id, None)


def test_http_onboarding_dedupes_inflight_jobs_and_coalesces_decision(monkeypatch):
    """#16154: concurrent HTTP onboarding jobs coalesce per tenant onto one metering job."""
    org_id = "org_16154_onboard_dedupe"
    mcp_server._onboarding_state_cache.pop(org_id, None)
    mcp_server._onboarding_jobs_inflight.pop(org_id, None)
    queued_ops: list[tuple[str, str]] = []
    submitted: list = []
    ran: list[tuple[str, bool]] = []
    stage_outcomes: list[tuple[str, str]] = []

    monkeypatch.setattr(
        mcp_server, "_run_onboarding_auto_complete_sync",
        lambda oid, dec, point: ran.append((oid, dec)),
    )

    def _fake_submit(fn, *, pool, op, on_refused=None):
        queued_ops.append((pool, op))
        submitted.append(fn)
        return True

    monkeypatch.setattr(
        monitoring, "submit_control_plane_best_effort", _fake_submit)
    monkeypatch.setattr(
        monitoring, "record_write_stage",
        lambda stage, elapsed, *, op="", outcome="ok": stage_outcomes.append(
            (stage, outcome)),
    )
    tok_org = mcp_auth._current_org_id.set(org_id)
    tok_mode = mcp_auth._transport_mode.set("http")
    try:
        mcp_server._maybe_onboarding_auto_complete(decision_observed=False)
        mcp_server._maybe_onboarding_auto_complete(decision_observed=True)
        assert queued_ops == [("metering", "mcp.onboarding_auto_complete")]
        assert stage_outcomes == [
            ("onboarding", "queued"), ("onboarding", "deduped")]
        assert ran == []
        submitted[0]()
        assert ran == [(org_id, False), (org_id, True)]
        assert org_id not in mcp_server._onboarding_jobs_inflight
        mcp_server._maybe_onboarding_auto_complete(decision_observed=False)
        assert len(queued_ops) == 2
        submitted[1]()
        assert ran[-1] == (org_id, False)
    finally:
        mcp_auth._transport_mode.reset(tok_mode)
        mcp_auth._current_org_id.reset(tok_org)
        mcp_server._onboarding_jobs_inflight.pop(org_id, None)
