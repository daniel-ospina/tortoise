"""Regression coverage for record-only lexical search (#17654)."""
import concurrent.futures
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

from tortoise import (
    cache_projection,
    ep_visibility,
    graph_text_index,
    record_lexical,
    record_projection,
    record_serve,
    residency,
    sdk,
    search_engine,
)


@pytest.fixture
def record(monkeypatch):
    monkeypatch.setattr(record_lexical, "armed", lambda *args: True)
    monkeypatch.setattr(record_lexical, "_resolve_scope",
                        lambda _: SimpleNamespace(org_id="org", graph_id="graph"))
    opens = []

    def open_record(*args, **kwargs):
        opens.append(kwargs)
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(record_serve, "open_record", open_record)
    monkeypatch.setattr(record_projection, "scope_connection", lambda *a: object())
    return opens


def bind_visibility(monkeypatch, spaces, namespace):
    space_context = ContextVar("test_spaces", default=frozenset({"worker-space"}))
    graph_context = ContextVar("test_graph", default="worker-graph")
    space_context.set(spaces)
    graph_context.set(namespace)
    monkeypatch.setattr(ep_visibility, "current_allowed_space_ids", space_context.get)
    monkeypatch.setattr(ep_visibility, "current_graph_namespace", graph_context.get)


@pytest.mark.parametrize("spaces", [None, frozenset({"space-a", "space-b"})])
@pytest.mark.parametrize("backend", ["rpc", "tsvector", "pg_search"])
@pytest.mark.parametrize("entity", ["source", "object"])
def test_searcher_carries_visibility_through_both_nomination_streams(
    monkeypatch, record, spaces, backend, entity,
):
    engine = (record_lexical.ENGINE_PG_SEARCH if backend == "pg_search"
              else record_lexical.ENGINE_TSVECTOR)
    monkeypatch.setattr(record_lexical, "lexical_engine", lambda: engine)
    statements = []

    def rows(cursor, sql, params):
        if backend == "tsvector" and "public.record_lexical_search_" in sql:
            cause = RuntimeError("record_lexical_search_ RPC unavailable")
            cause.pgcode = "42883"
            raise record_lexical.RecordTextError("missing RPC") from cause
        statements.append((sql, params))
        return []

    monkeypatch.setattr(record_lexical, "_search_rows", rows)
    bind_visibility(monkeypatch, spaces, "request-graph")
    search = record_lexical.searcher(kinds=("T1",), hit_props={},
                                     nominate_resident_tiers=True)
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(search, entity, "harbor", 5, ()).result() == []
    assert len(statements) == (2 if entity == "object" else 1)
    expected_scopes = 1 if entity == "object" else 2
    for sql, params in statements:
        assert "worker-graph" not in params
        if spaces is not None:
            assert params.count(sorted(spaces)) == expected_scopes
            assert params.count("request-graph") == expected_scopes
        elif backend == "rpc":
            assert params.count("request-graph") == expected_scopes
        else:
            assert "record_item_allowed_by_space" not in sql


def test_fold_denial_marks_live_declaration_partial(monkeypatch, caplog):
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    instance = sdk.TortoiseSDK.__new__(sdk.TortoiseSDK)
    graph = object()
    instance._proj = SimpleNamespace(g=graph)
    source = f"meta:{residency.DECLARATION_META_KEY}"
    complete = residency.ResidencyDeclaration(coverage=residency.COVERAGE_COMPLETE, source=source)
    declared = complete
    writes = []
    active_scope = None

    @contextmanager
    def scope(reason):
        nonlocal active_scope
        active_scope = reason
        try:
            yield
        finally:
            active_scope = None

    def write(g, declaration):
        nonlocal declared
        assert g is graph
        writes.append((active_scope, declaration.coverage))
        declared = residency.ResidencyDeclaration(coverage=declaration.coverage, source=source)

    monkeypatch.setattr(sdk, "_graph_metadata_write_scope", scope)
    monkeypatch.setattr(residency, "read_declaration", lambda g: declared)
    monkeypatch.setattr(cache_projection, "write_declaration", write)
    instance._mark_cache_skipped_write()
    instance._mark_cache_skipped_write()
    assert writes == [("cache-fold-denial", residency.COVERAGE_PARTIAL)]
    declared = complete
    instance._mark_cache_skipped_write(skipped=False)
    monkeypatch.setenv("TORTOISE_RESIDENCY", "0")
    instance._mark_cache_skipped_write()
    assert len(writes) == 1
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    instance._mark_cache_skipped_write()
    assert writes == [("cache-fold-denial", residency.COVERAGE_PARTIAL)] * 2

    def unavailable(*args):
        raise OSError("graph unavailable")

    declared = complete
    monkeypatch.setattr(cache_projection, "write_declaration", unavailable)
    instance._mark_cache_skipped_write()
    monkeypatch.setattr(residency, "read_declaration", unavailable)
    instance._mark_cache_skipped_write()
    assert instance._cache_skipped_writes
    assert sum("Could not mark graph partial" in r.message for r in caplog.records) == 2


@pytest.mark.parametrize("override,expected", [
    (None, 1500), ("bad", 1500), ("0", 1500), ("-5", 1500),
    ("50", 500), ("700", 700), ("50000", 15000),
])
def test_record_budget_reads_dynamic_env_and_clamps(monkeypatch, override, expected):
    env = search_engine.RECORD_TEXT_LEG_BUDGET_ENV
    monkeypatch.setenv(env, "900")
    assert search_engine.record_text_leg_budget_ms() == 900
    if override is None:
        monkeypatch.delenv(env)
    else:
        monkeypatch.setenv(env, override)
    assert search_engine.record_text_leg_budget_ms() == expected


@pytest.mark.parametrize("record_enabled,fts,query,elevated,expected", [
    (True, True, "harbor", None, 1500),
    (False, True, "harbor", None, 500),
    (True, False, "harbor", None, None),
    (True, True, "", None, None),
    (True, True, "harbor", 180, 180),
])
def test_only_active_record_fts_extends_chain_deadline(
    monkeypatch, record_enabled, fts, query, elevated, expected,
):
    monkeypatch.delenv(search_engine.RECORD_TEXT_LEG_BUDGET_ENV, raising=False)
    budgets = {}
    deadlines = []
    as_completed = concurrent.futures.as_completed

    def collect(futures, *, timeout):
        deadlines.append(timeout)
        return as_completed(futures, timeout=timeout)

    def runner(leg):
        def run(*args, timeout_ms, **kwargs):
            budgets[leg] = timeout_ms
            return [("p1", 1.0)]
        return run

    monkeypatch.setattr(concurrent.futures, "as_completed", collect)
    for leg in ("fts", "vector", "structural"):
        monkeypatch.setattr(search_engine, f"run_{leg}_query", runner(leg))
    search_engine.degradation_chain(
        object(), query, None, [1.0], {"fts": fts, "vector": True, "structural": True},
        pg_text=(lambda *a: []) if record_enabled else None, elevated_timeout_ms=elevated,
    )
    base = elevated or 500
    assert budgets == {"vector": base, "structural": base,
                       **({"fts": expected} if expected is not None else {})}
    assert deadlines == [max(base, expected or 0) / 1000]


@pytest.mark.parametrize("budget,reserve,wait", [(1500, True, 1200), (600, True, 400),
                                                 (1500, False, 1500)])
@pytest.mark.parametrize("error,detail", [
    (TimeoutError(), "timed out after {wait}ms"),
    (record_lexical.RecordTextError("record down"), "record down"),
    (record_lexical.RecordTextError(), "no exception message"),
    (record_lexical.RecordTextDeclined("label not served"), "label not served"),
])
def test_record_failure_warns_and_traces(monkeypatch, caplog, budget, reserve, wait, error, detail):
    monkeypatch.setattr(graph_text_index, "enabled", lambda: reserve)
    elapsed = 0
    request_scope = ContextVar("test_request_scope")
    request_scope.set("request")
    monkeypatch.setattr(search_engine, "_breaker_allow", lambda _: True)
    monkeypatch.setattr(search_engine, "_breaker_record", lambda *a: None)
    graph_timeouts = []

    def search(*args, **kwargs):
        assert request_scope.get() == "request"
        raise error

    search.residency_reason = "residency-miss"

    def query(*args, timeout, **kwargs):
        graph_timeouts.append(timeout)
        return SimpleNamespace(result_set=[])

    def remaining(started, timeout):
        nonlocal elapsed
        remaining_ms = timeout - elapsed
        elapsed = remaining_ms
        return remaining_ms

    monkeypatch.setattr(search_engine, "remaining_read_ms", remaining)
    graph = SimpleNamespace(query=query)
    trace = []
    assert search_engine.run_fts_query(
        graph, "harbor", entity_type="point", limit=5, pg_text=search,
        timeout_ms=budget, leg_trace=trace,
    ) == []
    assert graph_timeouts == [budget - wait if reserve else budget]
    entry = next(e for e in trace if e.get("provenance") == "record_lexical")
    assert entry["reason"] == "record_text_declined"
    assert entry["error_type"] == type(error).__name__
    assert entry["detail"] == detail.format(wait=wait)
    assert any(
        r.levelname == "WARNING" and f"error_type={entry['error_type']}" in r.message
        and f"wait_ms={wait} timeout_ms={budget} detail={entry['detail']}" in r.message
        for r in caplog.records
    )


@pytest.mark.parametrize("spaces", [None, frozenset({"space-a"})])
def test_cold_point_returns_from_record_when_graph_fts_would_timeout(
    monkeypatch, record, spaces, tmp_path,
):
    from tortoise.projection import _GuardedGraph

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_POOL_FLOOR", raising=False)
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "cold-search.db"))
    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    monkeypatch.setenv("TORTOISE_GRAPH_FULLTEXT_INDEX", "1")
    monkeypatch.delenv(search_engine.RECORD_TEXT_LEG_BUDGET_ENV, raising=False)
    monkeypatch.setattr(record_lexical, "lexical_engine", lambda: record_lexical.ENGINE_TSVECTOR)
    monkeypatch.setattr(search_engine, "_breaker_allow", lambda _: True)
    monkeypatch.setattr(search_engine, "_breaker_record", lambda *a: None)

    expected_spaces = sorted(spaces) if spaces is not None else None
    cold_point = "cold-point"
    content = "Harbor charter"
    point_props = {"content": content, "pointKind": "statement", "status": "active"}
    record_calls = []

    def record_rows(cursor, sql, params):
        assert "public.record_lexical_search_point" in sql
        assert params[9:11] == (expected_spaces, "request-graph")
        record_calls.append(sql)
        return [(cold_point, 0.75, *(point_props.get(key) for key in record_lexical._POINT_FIELDS))]

    graph_calls = []
    real_query = _GuardedGraph.query

    def graph_query(self, cypher, *args, **kwargs):
        if "db.idx.fulltext.queryNodes" in cypher:
            graph_calls.append(cypher)
            raise TimeoutError("Query timed out")
        return real_query(self, cypher, *args, **kwargs)

    monkeypatch.setattr(_GuardedGraph, "query", graph_query)
    monkeypatch.setattr(record_lexical, "_search_rows", record_rows)
    instance = sdk.TortoiseSDK()
    try:
        instance._bind_record_tenant("org", instance._cache_graph_name())
        graph = instance._get_proj().g
        with sdk._graph_metadata_write_scope("test-complete"):
            residency.declare_residency(
                graph, residency.ResidencyDeclaration(coverage=residency.COVERAGE_COMPLETE))
        bind_visibility(monkeypatch, spaces, "request-graph")
        assert instance._tortoise_fts_query("harbor charter", limit=5) == []
        assert graph_calls and not record_calls
        graph_calls.clear()

        instance._mark_cache_skipped_write()
        trace = []
        hits = instance._tortoise_fts_query("harbor charter", limit=5, leg_trace=trace)
        assert [(hit["id"], hit["content"]) for hit in hits] == [(cold_point, content)], (trace, record_calls)
        assert record_calls and not graph_calls
        assert any(call.get("statement_timeout_ms") == 1500 for call in record)
        assert any(entry["reason"] == "record_text" and entry.get("residency") == "residency-miss"
                   for entry in trace)
    finally:
        instance.close()
