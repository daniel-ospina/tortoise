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
        trace: list[dict] = []
        status: dict = {}
        rows = sdk._tortoise_fts_query(
            "unique governance evals claim",
            limit=5,
            leg_trace=trace,
            read_status_out=status,
        )
        assert len(calls) == 1, f"encode_query ran {len(calls)} times: {calls}"
        assert any("unique governance evals" in (r.get("content") or "") for r in rows)
        vec_entries = [e for e in trace if e.get("leg") == "vector"]
        assert vec_entries and vec_entries[0].get("reason") == QUERY_EMBED_BUDGET_EXCEEDED
        assert vec_entries[0].get("degraded") is True
    finally:
        sdk.close()


def test_background_capture_chunks_shrink_to_one_under_host_overload(monkeypatch):
    """#16154: overloaded host splits background capture batches into 1-text chunks."""
    started = threading.Event()
    release_first = threading.Event()
    recorded_batches: list[list[str]] = []
    order: list[str] = []
    lock = threading.Lock()

    class _TrackingBacking:
        name = "inprocess"

        def encode(self, texts, *, timeout_s=None):
            with lock:
                first = not recorded_batches
                batch = list(texts)
                recorded_batches.append(batch)
                order.append(f"batch:{','.join(batch)}")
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
        assert order[1] == "batch:Q", order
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

        def query(self, cypher, timeout=None):
            self.timeouts.append(timeout)
            if "count(n)" in cypher:
                return SimpleNamespace(result_set=[[len(self._rows)]])
            return SimpleNamespace(result_set=self._rows)

    rows = [
        [f"p{i}", f"claim text alpha {i}", "statement", "live", False, "", False, "", ""]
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
                "tortoise_get_entity", {"id": "p_1"})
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
        if getattr(comp, "name", None) == "tortoise_check_connection"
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

    assert "tortoise_choices" in mcp_server._MCP_INTERACTIVE_WRITE_TOOLS
    assert "tortoise_choices" not in mcp_server._MCP_INTERACTIVE_READ_TOOLS


# ── #16154: interactive write protections ────────────────────────────────────


def test_live_skos_seed_skips_backfill_records_error_and_backs_off(monkeypatch):
    """#16154: live writes skip historical backfill, mark error stage, and back off exponentially."""
    seeder._SEEDED_RECORD_TENANTS.clear()
    seeder._RECORD_SEED_COOLDOWN_UNTIL.clear()
    seeder._RECORD_SEED_FAILURE_STREAK.clear()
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
            return (False,)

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


def test_http_onboarding_offloads_and_write_timeout_salvages_and_tracks(monkeypatch):
    """#16154: HTTP onboarding queues off-loop; write-lane timeout salvages done or records outcome."""
    org_id = "org_16154_onboard"
    mcp_server._onboarding_state_cache.pop(org_id, None)

    queued_ops: list[tuple[str, str]] = []
    ran_inline: list[str] = []
    monkeypatch.setattr(
        mcp_server, "_run_onboarding_auto_complete_sync",
        lambda oid, dec: ran_inline.append(f"{oid}:{dec}"),
    )
    monkeypatch.setattr(
        monitoring, "submit_control_plane_best_effort",
        lambda fn, *, pool, op, on_refused=None: queued_ops.append((pool, op)),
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
