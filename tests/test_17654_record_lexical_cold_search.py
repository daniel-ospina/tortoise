"""Regression coverage for record-only lexical search (#17654)."""
from __future__ import annotations

import concurrent.futures
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from contextvars import ContextVar
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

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
        if backend == "rpc":
            expected = sorted(spaces) if spaces is not None else None
            # Each RPC's Space argument immediately precedes its namespace,
            # including both halves of the combined Source nomination.
            assert [params[i - 1] for i, arg in enumerate(params)
                    if arg == "request-graph"] == [expected] * expected_scopes
        elif spaces is not None:
            assert params.count(sorted(spaces)) == expected_scopes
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
    assert deadlines == [base / 1000]


@pytest.mark.parametrize("leg,text_s,delay_s", [
    ("structural", 0, 0.75), ("structural", 0.65, 0.9), ("vector", 0.8, 0.657),
])
def test_only_record_fts_can_outlive_the_graph_deadline(monkeypatch, leg, text_s, delay_s):
    monkeypatch.setenv(search_engine.RECORD_TEXT_LEG_BUDGET_ENV, "1500")
    monkeypatch.setattr(graph_text_index, "enabled", lambda: False)

    def search(*args, **kwargs):
        time.sleep(text_s)
        return [("cold", 1.0)]

    def delayed(*args, **kwargs):
        time.sleep(delay_s)
        return [("late", 1.0)]

    monkeypatch.setattr(search_engine, f"run_{leg}_query", delayed)
    trace = []
    start = time.monotonic()
    hits = search_engine.degradation_chain(
        object(), "harbor", None, [1.0], {"fts": True, leg: True},
        pg_text=search, leg_trace=trace)
    elapsed = time.monotonic() - start
    assert hits == {"fts": [("cold", 1.0)]}
    assert [(e["leg"], e["reason"]) for e in trace] == [
        ("fts", "record_text"), ("fts", "ok"), (leg, "timeout")]
    assert max(0.48, text_s) <= elapsed < (text_s + 0.18 if text_s else 0.70)


def test_graph_only_operator_timeout_has_no_record_diagnostic(monkeypatch):
    monkeypatch.setenv(search_engine.RECORD_TEXT_LEG_BUDGET_ENV, "1500")
    monkeypatch.setattr(search_engine, "_breaker_allow", lambda _: True)
    monkeypatch.setattr(search_engine, "_breaker_record", lambda *a: None)
    release = Event()
    budgets = []

    def stalled_graph(cypher, *, timeout, **kwargs):
        budgets.append(timeout)
        release.wait(5)
        return SimpleNamespace(result_set=[])

    trace = []
    reader = Mock()
    try:
        assert search_engine.degradation_chain(
            SimpleNamespace(query=stalled_graph), "harbor", None, None, {"fts": True},
            entity_type="operator", pg_text=reader, leg_trace=trace,
        ) == {}
    finally:
        release.set()
    reader.assert_not_called()
    assert budgets == [500]
    assert trace == [search_engine._trace_entry(
        "fts", ran=True, degraded=True, reason="timeout", count=0)]


@pytest.mark.parametrize("mixed,traced", [(False, True), (True, True), (True, False)])
def test_stalled_record_without_graph_gets_collector_diagnostic(monkeypatch, caplog, mixed, traced):
    monkeypatch.setenv(search_engine.RECORD_TEXT_LEG_BUDGET_ENV, "600")
    monkeypatch.setattr(graph_text_index, "enabled", lambda: False)
    monkeypatch.setattr(search_engine, "run_structural_query", lambda *a, **kw: [])
    release = Event()

    def search(*args, **kwargs):
        release.wait(5)
        return [("late", 1.0)]

    search.residency_reason = "residency-miss"
    search.residency_source = "meta:residency"
    search.residency_declaration_read = "partial"
    trace = [] if traced else None
    started = time.monotonic()
    try:
        assert search_engine.degradation_chain(
            object(), "harbor", None, None, {"fts": True, "structural": mixed},
            pg_text=search, leg_trace=trace,
        ) == {}
    finally:
        release.set()
    assert 0.58 <= time.monotonic() - started < 0.90
    assert any(r.levelname == "WARNING" and "record lexical" in r.message
               and "timeout_ms=600" in r.message for r in caplog.records)
    if trace is None:
        return
    assert [e["reason"] for e in trace] == ["record_text_declined", "timeout"]
    assert trace[0] == search_engine._trace_entry(
        "fts", ran=True, degraded=True, reason="record_text_declined", count=0,
        declined=True, provenance="record_lexical", residency="residency-miss",
        residency_source="meta:residency", residency_declaration_read="partial",
        error_type="TimeoutError", detail="collector deadline after 600ms")


def test_completed_record_does_not_warn_on_untraced_graph_timeout(monkeypatch, caplog):
    monkeypatch.setattr(graph_text_index, "enabled", lambda: True)
    monkeypatch.setattr(search_engine, "_breaker_allow", lambda _: True)
    monkeypatch.setattr(search_engine, "_breaker_record", lambda *a: None)
    release = Event()
    fallback = Event()

    def stalled_graph(*args, **kwargs):
        fallback.set()
        release.wait(5)
        return SimpleNamespace(result_set=[])

    try:
        assert search_engine.degradation_chain(
            SimpleNamespace(query=stalled_graph), "harbor", None, None, {"fts": True},
            pg_text=lambda *a, **kw: [], leg_trace=None, elevated_timeout_ms=250,
        ) == {}
    finally:
        release.set()
    assert fallback.is_set()
    assert "record lexical leg exceeded collector deadline" not in caplog.text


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
        and "elapsed_ms=" in r.message
        and f"wait_ms={wait} timeout_ms={budget} detail={entry['detail']}" in r.message
        for r in caplog.records
    )


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_exact_hits_survive_cancelled_backfill(monkeypatch, record, caplog, rollback_fails):
    from tortoise import record_writer

    monkeypatch.setattr(record_lexical, "lexical_engine", lambda: record_lexical.ENGINE_TSVECTOR)
    scope = SimpleNamespace(org_id="org", graph_id="graph")
    conn = Mock()
    cursor = conn.cursor.return_value
    discard = Mock(wraps=record_writer.discard_connection)
    monkeypatch.setattr(record_writer, "discard_connection", discard)
    if rollback_fails:
        conn.rollback.side_effect = OSError("connection lost")
    monkeypatch.setattr(record_serve, "open_record", lambda *a, **kw: conn)
    monkeypatch.setattr(record_projection, "scope_connection", lambda c, org: c.cursor())
    terms_seen = []
    cancelled = TimeoutError("private query")
    cancelled.pgcode = "57014"

    def execute(sql, params):
        assert "public.record_lexical_search_point" in sql
        terms_seen.append(params[2])
        if params[2] and len(params[2]) > 1:
            raise cancelled

    cursor.execute.side_effect = execute
    cursor.fetchall.return_value = [("exact", 0.8)]
    assert record_lexical.text_search(scope, "point", "harbor charter", 5) == [("exact", 0.8)]
    first, second = terms_seen
    assert first is None and set(second) == {"harbor", "charter"}
    conn.rollback.assert_called_once_with()
    if rollback_fails:
        discard.assert_called_once_with(conn)
    else:
        discard.assert_not_called()
    assert any(r.levelname == "WARNING" and "TimeoutError" in r.message
               and "sqlstate=57014" in r.message for r in caplog.records)
    assert "private query" not in caplog.text

    terms_seen.clear()
    assert record_lexical.text_search(scope, "point", "harbor", 5) == [("exact", 0.8)]
    assert terms_seen == [["harbor"]]

    # No exact matches means a failed expansion is a failed search, never
    # an empty answer. The SQLSTATE also reaches the FTS trace.
    cursor.fetchall.return_value = []
    trace = []
    monkeypatch.setattr(graph_text_index, "enabled", lambda: False)
    monkeypatch.setattr(search_engine, "_breaker_allow", lambda _: False)
    assert search_engine.run_fts_query(
        object(), "harbor charter", pg_text=record_lexical.searcher(), leg_trace=trace,
    ) == []
    assert trace[0]["reason"] == "record_text_declined"
    assert trace[0]["detail"].endswith("(TimeoutError sqlstate=57014)")


@pytest.mark.parametrize("budget,detail", [
    (1500, "expansion cancelled"), (100, "insufficient time for lexical backfill"),
])
def test_incomplete_backfill_with_only_terminal_exact_hits_declines(monkeypatch, record, budget, detail):
    from tortoise import record_vector

    clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr(record_lexical, "time", clock)
    monkeypatch.setattr(record_vector, "time", clock)
    monkeypatch.setattr(record_lexical, "lexical_engine", lambda: record_lexical.ENGINE_TSVECTOR)
    monkeypatch.setattr(graph_text_index, "enabled", lambda: False)
    monkeypatch.setattr(search_engine, "_breaker_allow", lambda _: False)
    monkeypatch.setattr(record_projection, "scope_connection", lambda *a: Mock())
    monkeypatch.setattr(record_vector, "_folded_candidate_terminal_keys", lambda *a, **kw: {"dead"})

    def search(cursor, sql, params):
        if params[2] is None:
            return [("dead", 0.9)]
        raise record_lexical.RecordTextError("expansion cancelled")

    monkeypatch.setattr(record_lexical, "_search_rows", search)
    trace = []
    assert search_engine.run_fts_query(
        object(), "harbor charter", entity_type="object",
        pg_text=record_lexical.searcher(timeout_ms=budget), leg_trace=trace,
    ) == []
    assert trace[0]["reason"] == "record_text_declined"
    assert trace[0]["detail"] == detail


@pytest.mark.parametrize("reserve,wait_ms", [(False, 600), (True, 400)])
def test_delayed_backfill_cancels_before_collector(monkeypatch, record, reserve, wait_ms):
    monkeypatch.setattr(record_lexical, "lexical_engine", lambda: record_lexical.ENGINE_TSVECTOR)
    monkeypatch.setenv(search_engine.RECORD_TEXT_LEG_BUDGET_ENV, "600")
    monkeypatch.setattr(graph_text_index, "enabled", lambda: reserve)
    monkeypatch.setattr(search_engine, "_breaker_allow", lambda _: False)
    conn = Mock()
    cursor = conn.cursor.return_value
    monkeypatch.setattr(record_serve, "open_record", lambda *a, **kw: conn)
    monkeypatch.setattr(record_projection, "scope_connection", lambda c, org: c.cursor())
    bounds = []

    def execute(sql, params):
        if params[2] is None:
            time.sleep(0.07)
            return
        bound = re.search(r"SET LOCAL statement_timeout = (\d+)", sql)
        bounds.append(int(bound[1]) if bound else 600)
        time.sleep(bounds[0] / 1000)
        cancelled = TimeoutError()
        cancelled.pgcode = "57014"
        raise cancelled

    cursor.execute.side_effect = execute
    cursor.fetchall.return_value = [("exact", 0.8)]
    trace = []
    hits = search_engine.degradation_chain(
        object(), "harbor charter", None, None, {"fts": True},
        pg_text=record_lexical.searcher(timeout_ms=600), leg_trace=trace)
    assert hits == {"fts": [("exact", 0.8)]}, trace
    assert len(bounds) == 1 and 0 < bounds[0] <= wait_ms - 70 - 100
    conn.rollback.assert_called_once_with()
    assert [e["reason"] for e in trace] == [
        "record_text_expansion_incomplete", "record_text", "ok"]
    assert trace[0]["degraded"] and trace[0]["provenance"] == "record_lexical"


@pytest.mark.parametrize("exact,limit,budget,expected", [
    (["exact"], 3, None, ["exact", "a", "b"]),
    ([], 4, 1500, ["a", "b"]),
    (["exact"], 1, 1500, ["exact"]),
    (["exact"], 3, 50, ["exact"]),
])
def test_exact_first_page_and_backfill_budget(monkeypatch, record, exact, limit, budget, expected):
    monkeypatch.setattr(record_lexical, "lexical_engine", lambda: record_lexical.ENGINE_TSVECTOR)
    scope = SimpleNamespace(org_id="org", graph_id="graph")
    expanded = []

    def rows(cursor, sql, params):
        expanded.append(params[2] is not None)
        backfill = ["a", "exact", "a", "b"] if exact else ["a", "b"]
        ids = backfill if expanded[-1] else exact
        return [(pid, 0.7) for pid in ids]

    monkeypatch.setattr(record_lexical, "_search_rows", rows)
    hits = record_lexical.text_search(scope, "point", "harbor charter", limit, timeout_ms=budget)
    assert [pid for pid, _ in hits] == expected
    assert expanded == ([False] if expected == exact else [False, True])


@pytest.fixture
def rpc_cursor(monkeypatch, record):
    monkeypatch.setattr(record_lexical, "lexical_engine", lambda: record_lexical.ENGINE_TSVECTOR)
    conn = Mock()
    monkeypatch.setattr(record_serve, "open_record", lambda *a, **kw: conn)
    monkeypatch.setattr(record_projection, "scope_connection", lambda c, org: c.cursor())
    return conn, conn.cursor.return_value


def cancel_statement():
    cancelled = TimeoutError("cancelled statement")
    cancelled.pgcode = "57014"
    raise cancelled


@pytest.mark.parametrize("entity", ["object", "subject"])
@pytest.mark.parametrize("failure", [
    "secondary_exact", "secondary_empty", "secondary_expanded", "secondary_fold", "no_primary",
])
def test_named_nomination_cancellation(monkeypatch, rpc_cursor, caplog, entity, failure):
    from tortoise import record_vector

    conn, cursor = rpc_cursor
    calls, secondary_sql = [], []

    def fold(conn, cur, scope, label, keys, excluded, *, folded_props, arm):
        if failure == "secondary_fold" and "resident" in keys:
            cancel_statement()
        folded_props.update({key: {"id": key} for key in keys})
        return set()

    def execute(sql, params=()):
        if "SAVEPOINT" in sql:
            return
        assert f"public.record_lexical_search_{entity}" in sql
        secondary = params[7] is not None
        expanded = params[2] is not None
        calls.append((secondary, expanded))
        if secondary:
            secondary_sql.append(sql)
            if failure == "secondary_exact" or (expanded and failure != "secondary_fold"):
                cancel_statement()
            cursor.fetchall.return_value = (
                [] if failure == "secondary_empty" else [("resident", 0.9, "2026-12-25")])
        else:
            cursor.fetchall.return_value = (
                [] if failure == "no_primary" else [("primary", 0.8, "2026-12-24")])

    cursor.execute.side_effect = execute
    monkeypatch.setattr(record_vector, "_folded_candidate_terminal_keys", fold)
    props, trace = {}, []
    search = record_lexical.searcher(
        kinds=("wanted",), hit_props=props, nominate_resident_tiers=True,
        timeout_ms=1500, status_trace=trace)
    if failure == "no_primary":
        # The secondary exact hit is itself usable even on an empty primary.
        expected = [("resident", 0.9)]
    elif failure in ("secondary_exact", "secondary_empty", "secondary_fold"):
        expected = [("primary", 0.8)]
    else:
        expected = [("resident", 0.9), ("primary", 0.8)]
    assert search(entity, "harbor charter", 2, ()) == expected
    assert set(props) == {key for key, _ in expected}
    assert calls[:3] == [(False, False), (False, True), (True, False)]
    if failure != "no_primary":
        assert all("SET LOCAL statement_timeout" in sql for sql in secondary_sql)
    assert calls[3:] == ([] if failure in ("secondary_exact", "secondary_fold") else [(True, True)])
    if failure in ("secondary_exact", "secondary_empty", "secondary_fold"):
        conn.rollback.assert_called_once_with()
        assert "secondary nomination" in caplog.text
    else:
        assert "ROLLBACK TO SAVEPOINT" in cursor.execute.call_args.args[0]
    assert any(r.levelname == "WARNING" and "sqlstate=57014" in r.message for r in caplog.records)
    assert [e["reason"] for e in trace] == ["record_text_expansion_incomplete"]
    assert trace[0]["degraded"] and trace[0]["count"] == len(expected)


@pytest.mark.parametrize("entity", ["object", "subject"])
@pytest.mark.parametrize("failure", [
    "prefetch", "events", "budget", "lock", "lock_no_primary", "ceiling", "slow_fold",
])
def test_secondary_lifecycle_obeys_record_deadline(monkeypatch, caplog, entity, failure):
    from tortoise import record_vector

    if failure == "ceiling":
        monkeypatch.setattr(record_serve, "RECORD_STATEMENT_TIMEOUT_MS", 40)
    elapsed = 0.0
    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(record_lexical, "time", clock)
    monkeypatch.setattr(record_vector, "time", clock)
    monkeypatch.setattr(record_lexical, "lexical_engine", lambda: record_lexical.ENGINE_TSVECTOR)
    cursor = Mock()
    conn = SimpleNamespace(autocommit=False, cursor=lambda: cursor, close=Mock(), rollback=Mock())
    cursor.connection = conn
    cursor.fetchone.return_value = ("org", False)
    cursor.description = (("id",), ("name",), ("node_key",))
    monkeypatch.setattr(record_serve, "open_record", lambda *a, **kw: conn)
    bounds = {}
    secondary = False

    def execute(sql, params=()):
        nonlocal elapsed, secondary
        cursor.fetchall.return_value = []
        if "record_lexical_search_" in sql:
            secondary = bool(params[7])
            if secondary:
                # Simulate RPC and transport latency before the next statement.
                elapsed += {"budget": 0.65, "slow_fold": 0.20}.get(failure, 0.55)
                cursor.fetchall.return_value = [("other", 0.9, None)]
            elif failure != "lock_no_primary":
                cursor.fetchall.return_value = [("primary", 0.8, None)]
            return
        if f"FROM public.{entity} AS t" in sql:
            stage = "prefetch"
            cursor.fetchall.return_value = [(key, "Harbor charter", key) for key in params[2]]
        elif "record_lifecycle_events_for_batch" in sql:
            stage = "events"
        else:
            return
        if not secondary and failure == "slow_fold" and stage == "events":
            elapsed += 0.28  # A second fold this slow would outlast the remaining budget.
        if secondary:
            match = re.search(r"SET LOCAL statement_timeout = (\d+)", sql)
            bounds[stage] = int(match[1]) if match else 1500
            if failure.startswith("lock"):
                locked = RuntimeError("private driver message")
                locked.pgcode = "55P03"
                raise locked
            if failure == stage or (failure == "ceiling" and stage == "events"):
                elapsed += bounds[stage] / 1000
                cancel_statement()
            elapsed += 0.025

    cursor.execute.side_effect = execute
    trace, props = [], {}

    def search():
        return record_lexical.text_search(
            SimpleNamespace(org_id="org", graph_id="graph"), entity, "harbor charter", 1,
            excluded_statuses=(), kinds=("wanted",), hit_props=props, nominate_resident_tiers=True,
            timeout_ms=1500, status_trace=trace)

    token = record_lexical.record_read_deadline.set(1.2)
    try:
        if failure == "lock_no_primary":
            with pytest.raises(RuntimeError, match="private driver message"):
                search()
            assert not props and not trace
            return
        hits = search()
    finally:
        record_lexical.record_read_deadline.reset(token)
    assert hits == [("primary", 0.8)] and set(props) == {"primary"}
    assert elapsed < 1.2
    assert [e["reason"] for e in trace] == ["record_text_expansion_incomplete"]
    assert trace[0]["degraded"] and trace[0]["count"] == 1
    conn.rollback.assert_called_once_with()
    assert secondary
    if failure in ("budget", "slow_fold"):
        assert not bounds
    else:
        assert 0 < bounds["prefetch"] <= 70
        if failure == "events":
            assert 0 < bounds["events"] <= bounds["prefetch"] - 24
        if failure == "ceiling":
            assert bounds == {"prefetch": 40, "events": 40}
        code = "55P03" if failure == "lock" else "57014"
        assert any(r.levelname == "WARNING" and f"sqlstate={code}" in r.message for r in caplog.records)
        assert "private driver message" not in caplog.text


@pytest.mark.parametrize("refill", [False, True], ids=["secondary", "primary_refill"])
@pytest.mark.parametrize("broken_at", ["SAVEPOINT", "ROLLBACK TO SAVEPOINT", "fold"])
def test_optional_read_disconnect_keeps_only_verified_hits(
    monkeypatch, rpc_cursor, caplog, broken_at, refill,
):
    from tortoise import record_vector, record_writer

    conn, cursor = rpc_cursor
    conn.rollback.side_effect = OSError("connection closed")
    discard = Mock(wraps=record_writer.discard_connection)
    monkeypatch.setattr(record_writer, "discard_connection", discard)
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_MIN_WINDOW", 2)
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_OVERFETCH", 1)
    class DriverDisconnected(Exception):
        pgcode = None  # psycopg2 exposes the attribute even without a server reply

    verified = []
    streams = []

    def fold(conn, cur, scope, label, keys, excluded, *, folded_props, arm):
        if "unverified" in keys:
            raise DriverDisconnected("connection closed")
        verified.extend(keys)
        folded_props.update({key: {"id": key} for key in keys})
        return {"archived", "b"} if refill else {"archived"}

    def execute(sql, params=()):
        if sql.startswith(broken_at):
            raise OSError("connection closed")
        if "SAVEPOINT" in sql:
            return
        streams.append((params[4], params[7]))
        if not params[4] and not params[7]:
            cursor.fetchall.return_value = [("a", 0.8, None), ("b", 0.7, None)]
        elif params[2] is None:
            cursor.fetchall.return_value = [("archived", 0.9, None)]
        elif broken_at == "fold":
            cursor.fetchall.return_value = [("unverified", 0.9, None)]
        else:
            cancel_statement()

    cursor.execute.side_effect = execute
    monkeypatch.setattr(record_vector, "_folded_candidate_terminal_keys", fold)
    props, trace = {}, []
    search = record_lexical.searcher(
        kinds=("wanted",), hit_props=props, nominate_resident_tiers=True, status_trace=trace)
    expected = [("a", 0.8)] if refill else [("a", 0.8), ("b", 0.7)]
    assert search("object", "harbor charter", 2) == expected
    assert verified == ["a", "b", "archived"] and set(props) == {key for key, _ in expected}
    optional = (["a", "b"], None) if refill else (None, ["wanted"])
    assert streams == [(None, None)] + [optional] * (1 if broken_at == "SAVEPOINT" else 2)
    assert [e["reason"] for e in trace] == ["record_text_expansion_incomplete"]
    assert trace[0]["degraded"] and trace[0]["count"] == len(expected)
    assert "keeping verified hits" in caplog.text
    if broken_at.startswith("ROLLBACK"):
        assert "sqlstate=57014" in caplog.text
    discard.assert_called_once_with(conn)


def test_optional_reads_leave_time_for_lifecycle_checks(monkeypatch, rpc_cursor):
    from tortoise import record_vector

    _, cursor = rpc_cursor
    elapsed = 0.0
    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(record_lexical, "time", clock)
    monkeypatch.setattr(record_vector, "time", clock)
    bounds = []

    def execute(sql, params=()):
        nonlocal elapsed
        elapsed += 0.055  # include savepoint setup and recovery round trips
        if "SAVEPOINT" in sql:
            return
        if params[2] is None and params[7] is None:
            cursor.fetchall.return_value = [("exact", 0.8, None)]
            return
        bound = re.search(r"SET LOCAL statement_timeout = (\d+)", sql)
        bounds.append(int(bound[1]) if bound else 1500)
        elapsed += bounds[-1] / 1000
        cancel_statement()

    def fold(conn, cur, scope, label, keys, excluded, *, folded_props, arm):
        arm.guard()
        folded_props.update({key: {"id": key} for key in keys})
        return set()

    cursor.execute.side_effect = execute
    monkeypatch.setattr(record_vector, "_folded_candidate_terminal_keys", fold)
    trace = []
    search = record_lexical.searcher(
        kinds=("wanted",), hit_props={}, nominate_resident_tiers=True,
        timeout_ms=1500, status_trace=trace)
    token = record_lexical.record_read_deadline.set(1.2)
    try:
        assert search("object", "harbor charter", 2, ()) == [("exact", 0.8)]
    finally:
        record_lexical.record_read_deadline.reset(token)
    assert len(bounds) == 2 and all(0 < b <= 240 for b in bounds)
    assert elapsed < 1.2
    assert [e["reason"] for e in trace] == ["record_text_expansion_incomplete"]


@pytest.mark.parametrize("round_trip, outcome", [
    (0.055, "cancel"), (0.065, "duplicate"),
    (0.060, "lifecycle"), (0.064, "lifecycle"), (0.010, "extra"),
    (0.043, "slow_pk"), (0.010, "lifecycle_cancel"),
])
def test_exact_hit_passes_real_lifecycle_checks_before_backfill(monkeypatch, round_trip, outcome, caplog):
    from tortoise import record_vector

    elapsed = 0.0
    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(record_lexical, "time", clock)
    monkeypatch.setattr(record_vector, "time", clock)
    monkeypatch.setattr(record_lexical, "lexical_engine", lambda: record_lexical.ENGINE_TSVECTOR)
    cursor = Mock()

    def rollback():
        nonlocal elapsed
        elapsed += round_trip

    conn = SimpleNamespace(autocommit=False, cursor=lambda: cursor, close=lambda: None, rollback=rollback)
    cursor.connection = conn
    cursor.fetchone.return_value = ("org", False)
    cursor.description = (("id",), ("name",), ("node_key",))
    monkeypatch.setattr(record_serve, "open_record", lambda *a, **kw: conn)
    operations = []
    bound_ms = 1500

    def execute(sql, params=()):
        nonlocal elapsed, bound_ms
        elapsed += round_trip
        cursor.fetchall.return_value = []
        if "record_lexical_search_object" in sql:
            operations.append("exact" if params[2] is None else "expanded")
            if params[2]:
                bound = re.search(r"SET LOCAL statement_timeout = (\d+)", sql)
                bound_ms = int(bound[1]) if bound else 1500
            if params[2] and outcome == "cancel":
                elapsed += bound_ms / 1000
                cancel_statement()
            cursor.fetchall.return_value = [("a", 0.8, None)]
            if params[2] and outcome not in ("cancel", "duplicate"):
                cursor.fetchall.return_value.append(("b", 0.6, None))
        elif "FROM public.object AS t" in sql:
            if outcome == "slow_pk" and "b" in params[2]:
                operations.append("slow lookup")
                elapsed += 0.160
            cursor.fetchall.return_value = [(key, "Harbor charter", key) for key in params[2]]
        elif "record_lifecycle_events_for_batch" in sql:
            operations.append("lifecycle")
            if outcome in ("lifecycle", "slow_pk", "lifecycle_cancel") and "expanded" in operations:
                elapsed += bound_ms / 1000
                cancel_statement()

    cursor.execute.side_effect = execute
    trace, props = [], {}
    token = record_lexical.record_read_deadline.set(1.2)
    try:
        hits = record_lexical.text_search(
            SimpleNamespace(org_id="org", graph_id="graph"), "object", "harbor charter",
            2, timeout_ms=1500, hit_props=props, status_trace=trace)
    finally:
        record_lexical.record_read_deadline.reset(token)
    assert elapsed < 1.2
    expected = [("a", 0.8), ("b", 0.6)] if outcome == "extra" else [("a", 0.8)]
    assert hits == expected and set(props) == {key for key, _ in expected}
    assert props["a"]["name"] == "Harbor charter"
    expected_ops = ["exact", "lifecycle", "expanded"]
    if outcome == "slow_pk":
        expected_ops.append("slow lookup")
    elif outcome in ("extra", "lifecycle_cancel"):
        expected_ops.append("lifecycle")
    assert operations == expected_ops
    if outcome == "lifecycle_cancel":
        assert "sqlstate=57014" in caplog.text
        assert [call.args[0] for call in cursor.execute.call_args_list
                if call.args[0].startswith("ROLLBACK TO SAVEPOINT")] == [
            "ROLLBACK TO SAVEPOINT tortoise_lifecycle_events_rpc",
            "ROLLBACK TO SAVEPOINT lexical_backfill; RELEASE SAVEPOINT lexical_backfill",
        ]
    incomplete = outcome not in ("duplicate", "extra")
    assert [e["reason"] for e in trace] == (["record_text_expansion_incomplete"] if incomplete else [])


@pytest.mark.parametrize("backend", ["rpc", "pg_search"])
def test_missing_backend_on_refill_keeps_first_snapshot(monkeypatch, rpc_cursor, backend):
    from tortoise import record_vector

    conn, cursor = rpc_cursor
    opened = Mock(return_value=conn)
    monkeypatch.setattr(record_serve, "open_record", opened)
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_MIN_WINDOW", 2)
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_OVERFETCH", 1)
    if backend == "pg_search":
        monkeypatch.setattr(record_lexical, "lexical_engine", lambda: record_lexical.ENGINE_PG_SEARCH)

    def fold(conn, cur, scope, label, keys, excluded, *, folded_props, arm):
        folded_props.update({key: {"id": key} for key in keys})
        return {"archived"}

    def execute(sql, params):
        assert ("record_lexical_search_object" if backend == "rpc" else "paradedb") in sql
        if cursor.execute.call_count == 1:
            cursor.fetchall.return_value = [("a", 0.8, None), ("archived", 0.5, None)]
            return
        missing = RuntimeError("record_lexical_search_object missing" if backend == "rpc"
                               else "pg_search index missing")
        missing.pgcode = "42883" if backend == "rpc" else "42704"
        raise missing

    cursor.execute.side_effect = execute
    monkeypatch.setattr(record_vector, "_folded_candidate_terminal_keys", fold)
    trace, props = [], {}
    search = record_lexical.searcher(hit_props=props, status_trace=trace, timeout_ms=1500)
    assert search("object", "harbor charter", 2) == [("a", 0.8)]
    assert props == {"a": {"id": "a"}}
    assert [e["reason"] for e in trace] == ["record_text_expansion_incomplete"]
    opened.assert_called_once()
    conn.rollback.assert_called_once_with()
    assert cursor.execute.call_count == 2


def test_event_including_terminal_preserves_exact_on_disconnect(monkeypatch, rpc_cursor):
    from tortoise import record_writer

    conn, cursor = rpc_cursor
    conn.rollback.side_effect = OSError("lost connection")
    discard = Mock(wraps=record_writer.discard_connection)
    monkeypatch.setattr(record_writer, "discard_connection", discard)

    def execute(sql, params=()):
        if "SAVEPOINT" in sql or params[2]:
            raise OSError("lost connection")
        cursor.fetchall.return_value = [("e", 0.8, "Harbor", None, None, None, "archived", None, "id")]

    cursor.execute.side_effect = execute
    trace, props = [], {}
    search = record_lexical.searcher(hit_props=props, status_trace=trace)
    assert search("event", "harbor charter", 2, ()) == [("e", 0.8)]
    assert props["e"]["status"] == "archived"
    assert [call.args[1][2] is None for call in cursor.execute.call_args_list] == [True, False]
    assert [e["reason"] for e in trace] == ["record_text_expansion_incomplete"]
    discard.assert_called_once_with(conn)


@pytest.mark.parametrize(
    "nodes, expected",
    [
        (["old", "same"], [("same", 0.8)]),
        (["same", "old"], [("same", 0.9)]),
        (["same"], [("same", 0.9)]),
        (["old"], []),
        (["same", "other"], [("same", 0.9)]),
    ],
)
def test_event_filters_physical_nodes_before_deduplicating(rpc_cursor, nodes, expected):
    _, cursor = rpc_cursor

    def execute(sql, params=()):
        if "record_lexical_search_event" in sql:
            cursor.fetchall.return_value = [
                ("same", score, node) for node, score in zip(nodes, (0.9, 0.8), strict=False)
            ]
        else:
            assert "FROM public.event AS t" in sql
            terminal = ("same", "old") if "coalesce(t.event_id" in sql else ("old",)
            cursor.fetchall.return_value = [terminal] if "old" in params[2] else []

    cursor.execute.side_effect = execute
    assert record_lexical.searcher()("event", "harbor", 2) == expected


@pytest.mark.parametrize("expanded, budget", [(False, 10), (True, 10), (False, 3)])
def test_event_refills_full_window_with_shared_legacy_id(monkeypatch, rpc_cursor, expanded, budget):
    from tortoise import record_vector

    _, cursor = rpc_cursor
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_MIN_WINDOW", 3)
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_OVERFETCH", 1)
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_MAX_WINDOW", 3)
    monkeypatch.setattr(record_vector, "_FOLDED_TERMINAL_KEY_BUDGET", budget)
    rows = [
        ("same", 0.9, "id1"),
        ("same", 0.8, "id2"),
        ("same", 0.7, "id3"),
        ("same", 0.6, "id4"),
        ("more", 0.5, "id5"),
    ]

    # An expanded live sibling can fill the first page's last slot. With
    # no surviving exact hit, expansion on refill is mandatory.
    terminal = {"id1", "id2"} if expanded else {"id1", "id2", "id3"}
    refilling = False

    def execute(sql, params=()):
        nonlocal refilling
        if "SAVEPOINT" in sql:
            if refilling:
                raise OSError("optional expansion unavailable")
            return
        if "record_lexical_search_event" in sql:
            refilling = bool(params[4])
            batch = [row for row in rows if row[0] not in (params[4] or ())]
            if expanded and params[2] is None:
                batch = [row for row in batch if row[-1] == "id1"]
            cursor.fetchall.return_value = batch[: params[3]]
        else:
            assert "FROM public.event AS t" in sql
            cursor.fetchall.return_value = [(key,) for key in params[2] if key in terminal]

    cursor.execute.side_effect = execute
    if budget == 3:
        with pytest.raises(record_lexical.RecordTextDeclined):
            record_lexical.searcher()("event", "harbor charter", 2)
        return
    expected = [("same", 0.7 if expanded else 0.6), ("more", 0.5)]
    assert record_lexical.searcher()("event", "harbor charter", 2) == expected


@pytest.mark.parametrize("nominate", [False, True])
def test_distinct_sources_with_shared_url_fill_sql_window(rpc_cursor, nominate):
    _, cursor = rpc_cursor
    rows = [("url", 0.9, "id1", "Harbor charter", "T1", None, None, None),
            ("url", 0.8, "id2", "Harbor charter", "T1", None, None, None)]
    cursor.fetchall.return_value = rows
    props = {}
    search = record_lexical.searcher(kinds=("T1",), hit_props=props, nominate_resident_tiers=nominate)
    assert search("source", "harbor charter", 2) == [("url", 0.9), ("url", 0.8)]
    assert props["url"]["id"] == "id1"
    assert cursor.execute.call_count == (2 if nominate else 1)


@pytest.mark.parametrize("label", ["source", "document"])
def test_shared_url_window_without_hydration(rpc_cursor, label):
    _, cursor = rpc_cursor
    cursor.fetchall.return_value = [("url", 0.9, "id1"), ("url", 0.8, "id2")]
    assert record_lexical.searcher()(label, "harbor charter", 2) == [("url", 0.9), ("url", 0.8)]
    cursor.execute.assert_called_once()
    assert "r.node_key AS _node_key" in cursor.execute.call_args.args[0]


def test_failed_secondary_without_any_matches_raises(rpc_cursor, caplog):
    _, cursor = rpc_cursor

    def execute(sql, params):
        if params[7]:
            cancel_statement()
        cursor.fetchall.return_value = []

    cursor.execute.side_effect = execute
    search = record_lexical.searcher(kinds=("wanted",), hit_props={}, nominate_resident_tiers=True)
    with pytest.raises(record_lexical.RecordTextError, match="sqlstate=57014"):
        search("object", "harbor charter", 2, ())
    assert "keeping verified hits" not in caplog.text


@pytest.mark.parametrize("outcome", ["complete", "cancelled", "skipped", "full_prior"])
def test_source_nomination_exact_first_preserves_both_windows(rpc_cursor, caplog, outcome):
    conn, cursor = rpc_cursor
    calls = []

    def row(key, tier, score):
        return (key, score, key, key, tier, None, "2026-12-24", None)

    exact = [row("prior", "T0", 0.9), row("wanted", "T1", 0.8)]
    if outcome == "full_prior":
        exact.append(row("prior2", "T3", 0.7))

    def execute(sql, params):
        calls.append((sql, params))
        if params[2] is None:
            cursor.fetchall.return_value = exact
        elif outcome == "cancelled":
            cancel_statement()
        elif outcome == "full_prior":
            cursor.fetchall.return_value = [
                row("overflow", "T2", 1.0), row("more", "T1", 0.5)]
        else:
            cursor.fetchall.return_value = [
                row("prior", "T0", 1.0), row("wanted", "T1", 0.99),
                row("more", "T1", 0.5), row("more-prior", "T2", 0.4)]

    cursor.execute.side_effect = execute
    trace, props = [], {}
    search = record_lexical.searcher(
        kinds=("T1",), hit_props=props, nominate_resident_tiers=True, status_trace=trace,
        timeout_ms=50 if outcome == "skipped" else 1500)
    expected = [("prior", 0.9), ("wanted", 0.8)]
    if outcome == "complete":
        expected += [("more", 0.5), ("more-prior", 0.4)]
    elif outcome == "full_prior":
        expected += [("prior2", 0.7), ("more", 0.5)]
    assert search("source", "harbor charter", 2) == expected
    assert set(props) == {key for key, _ in expected}
    assert len(calls) == (1 if outcome == "skipped" else 2)
    for i, (sql, params) in enumerate(calls):
        assert sql.count("public.record_lexical_search_source") == 2
        assert "WHERE EXISTS (SELECT 1 FROM wanted)" in sql
        assert "ORDER BY score DESC, coalesce(nullif(updated_at, ''), created_at, '') DESC, key DESC, node_key" in sql
        assert params[2] == params[13] == (None if i == 0 else ["charter", "harbor"])
        assert params[3] == params[14] == 2
        assert params[5] == ["T1"] and params[16] == ["T0", "T2", "T3", "T4"]
    if outcome == "cancelled":
        conn.rollback.assert_called_once_with()
        assert "sqlstate=57014" in caplog.text
    assert [e["reason"] for e in trace] == (
        ["record_text_expansion_incomplete"] if outcome in ("cancelled", "skipped") else [])


@pytest.mark.parametrize("outcome", ["complete", "cancelled", "no_exact", "full_prior", "both_full"])
def test_source_concept_can_occupy_both_windows_once(rpc_cursor, outcome):
    _, cursor = rpc_cursor
    both = ("both", 0.9, "both", "Harbor charter", "T2", "custom", None, None)
    wanted = ("wanted", 0.8, "wanted", "Harbor", "T1", None, None, None)
    prior = ("prior", 0.7, "prior", "Charter", "T3", None, None, None)

    def execute(sql, params):
        if params[2] is None:
            exact = [] if outcome == "no_exact" else [both, both]
            if outcome == "full_prior":
                exact.append(prior)
            cursor.fetchall.return_value = exact
        elif outcome == "cancelled":
            cancel_statement()
        elif outcome == "full_prior":
            overflow = ("overflow", 1.0, "overflow", "Charter", "T4", None, None, None)
            cursor.fetchall.return_value = [overflow, both, both, wanted]
        else:
            cursor.fetchall.return_value = [both, both, wanted, prior]

    cursor.execute.side_effect = execute
    trace = []
    search = record_lexical.searcher(
        kinds=("T1", "core:conversation"), kind_concept_ids=("custom",),
        hit_props={}, nominate_resident_tiers=True, status_trace=trace)
    hits = search("source", "harbor charter", 1 if outcome == "both_full" else 2)
    if outcome == "both_full":
        cursor.execute.assert_called_once()
        assert cursor.execute.call_args.args[1][2] is None
    if outcome in ("cancelled", "both_full"):
        assert hits == [("both", 0.9)]
    elif outcome == "full_prior":
        assert hits == [("both", 0.9), ("prior", 0.7), ("wanted", 0.8)]
    else:
        assert hits == [("both", 0.9), ("wanted", 0.8), ("prior", 0.7)]
    assert [entry["reason"] for entry in trace] == (
        ["record_text_expansion_incomplete"] if outcome == "cancelled" else [])


def test_record_searcher_init_failure_warns(monkeypatch, record, caplog):
    monkeypatch.setattr(record_lexical, "searcher", Mock(side_effect=OSError("unavailable")))
    assert sdk._record_lexical_searcher() is None
    assert any(r.levelname == "WARNING" and "record lexical searcher unavailable (OSError)"
               in r.message and r.exc_info for r in caplog.records)


@pytest.fixture
def search_sdk(monkeypatch, tmp_path, request):
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(lambda *a, **kw: None))
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    server = getattr(request, "param", "embedded") == "server"
    if server:
        from tests._live_utils import _skip_unless_live_uri

        _skip_unless_live_uri()
    else:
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

    options = {"graph_name": "test_" + uuid.uuid4().hex} if server else {}
    instance = sdk.TortoiseSDK(_skip_embed_warmup=True, **options)
    instance._bind_record_tenant("org", instance._cache_graph_name())
    try:
        if hasattr(request, "param"):
            assert instance._get_proj()._is_embedded is not server
        yield instance
    finally:
        instance.close()


@pytest.fixture
def cold_sdk(record, search_sdk):
    return search_sdk


def point_row(pid, content):
    props = {"content": content, "pointKind": "statement", "status": "active"}
    return (pid, 0.75, *(props.get(key) for key in record_lexical._POINT_FIELDS))


def test_saturated_source_concept_needs_no_expansion(monkeypatch, cold_sdk, rpc_cursor):
    _, cursor = rpc_cursor
    both = ("both", 0.9, "source-id", "Harbor charter", "T2", "custom", None, None)
    calls = []

    def execute(sql, params):
        calls.append(params)
        if params[2] is not None:
            cancel_statement()
        cursor.fetchall.return_value = [both, both]

    # Saturate each SQL window at one, independently of the SDK's wider
    # retrieval pool. Saturating the pool itself always marks a read partial.
    text_search = record_lexical.text_search

    def one_per_window(scope, entity_type, query, limit, **kwargs):
        return text_search(scope, entity_type, query, 1, **kwargs)

    monkeypatch.setattr(record_lexical, "text_search", one_per_window)
    monkeypatch.setattr(cold_sdk, "_resolve_filter_kind_concept_ids", lambda *a, **kw: ["custom"])
    cursor.execute.side_effect = execute
    cold_sdk._get_proj()
    cold_sdk._mark_cache_skipped_write()
    trace, trunc = [], {}
    hits = cold_sdk._tortoise_fts_query(
        "harbor charter", entity_type="source", kind="T1", limit=1,
        leg_trace=trace, _truncation_out=trunc)
    assert [(hit["id"], hit["content"]) for hit in hits] == [("both", "Harbor charter")]
    assert len(calls) == 1
    args = calls[0]
    assert args[2:4] == args[13:15] == (None, 1)
    assert "custom" in args[6] and "T2" in args[16]
    assert not any(e["reason"] == "record_text_expansion_incomplete" for e in trace)
    assert trunc["truncated"] is False


@pytest.mark.parametrize("rescored", [
    [("resident", 1.0)], [("wanted", 1.0)], [("resident", 1.0), ("wanted", 0.85)],
])
def test_bm25_keeps_source_windows_until_prior_tier_check(monkeypatch, cold_sdk, rpc_cursor, rescored):
    _, cursor = rpc_cursor
    cursor.fetchall.return_value = [
        ("prior", 0.9, "prior-id", "Harbor tourism", "T0", None, None, None),
        ("wanted", 0.8, "wanted-id", "Harbor charter", "T1", None, None, None),
    ]
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1")
    bm25 = Mock(return_value=rescored)
    monkeypatch.setattr(search_engine, "run_bm25_query", bm25)
    cold_sdk._get_proj().g._query(
        "CREATE (:Source {url:'resident', id:'other', sourceKind:'T0', title:'Harbor tourism'})")
    cold_sdk._mark_cache_skipped_write()
    hits = cold_sdk._tortoise_fts_query(
        "harbor charter", entity_type="source", kind="T1", limit=1, pool_size=len(rescored))
    bm25.assert_called_once()
    assert [(hit["id"], hit["content"]) for hit in hits] == [("wanted", "Harbor charter")]


@pytest.mark.parametrize("bm25", [False, True], ids=["shipped", "bm25"])
@pytest.mark.parametrize("outcome", ["complete", "cancelled", "skipped"])
def test_expansion_completeness_reaches_sdk(monkeypatch, cold_sdk, rpc_cursor, outcome, bm25):
    from tortoise.truncation import lost_leg_owners

    _, cursor = rpc_cursor
    now = 0.0
    monkeypatch.setattr(record_lexical, "time", SimpleNamespace(monotonic=lambda: now))
    calls = []
    exact = point_row("exact", "Harbor charter")

    def execute(sql, params):
        nonlocal now
        calls.append(params[2])
        if params[2] is None:
            cursor.fetchall.return_value = [exact]
            if outcome == "skipped":
                now += 1.45  # 50 ms left, below the cleanup reserve
        elif outcome == "complete":
            cursor.fetchall.return_value = [exact, point_row("more", "Harbor expansion")]
        else:
            cancel_statement()

    cursor.execute.side_effect = execute
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1" if bm25 else "0")
    resident = cold_sdk._create_point("statement", "Harbor tourism", dedup=False)["id"]
    cold_sdk._mark_cache_skipped_write()
    trace, trunc = [], {}
    hits = cold_sdk._tortoise_fts_query(
        "harbor charter", limit=5, leg_trace=trace, _truncation_out=trunc)
    complete = outcome == "complete"
    assert calls == ([None] if outcome == "skipped" else [None, ["charter", "harbor"]])
    expected = [("exact", "Harbor charter")]
    if complete:
        expected.append(("more", "Harbor expansion"))
    if bm25:
        expected.append((resident, "Harbor tourism"))
    assert [(hit["id"], hit["content"]) for hit in hits] == expected
    fts = [e for e in trace if e["leg"] == "fts"]
    if bm25:
        assert fts[-1]["reason"] == "ok" and fts[-1]["mechanism"] == "bm25"
        assert not lost_leg_owners({"fts": True}, fts, skip_from=len(fts) - 1)
        fts.pop()
    assert [e["reason"] for e in fts] == (
        ([] if complete else ["record_text_expansion_incomplete"]) + ["record_text", "ok"])
    assert lost_leg_owners({"fts": True}, fts) == (set() if complete else {"fts"})
    assert trunc["truncated"] is (not complete)
    assert trunc["_exact"] is complete


@pytest.mark.parametrize("spaces", [None, frozenset({"space-a"})])
def test_cold_point_returns_from_record_when_graph_fts_would_timeout(
    monkeypatch, record, spaces, cold_sdk,
):
    from tortoise.projection import _GuardedGraph

    expected_spaces = sorted(spaces) if spaces is not None else None
    cold_point = "cold-point"
    content = "Harbor charter"
    record_calls = []

    def record_rows(cursor, sql, params):
        assert "public.record_lexical_search_point" in sql
        assert params[9:11] == (expected_spaces, "request-graph")
        record_calls.append(sql)
        return [point_row(cold_point, content)]

    graph_calls = []
    real_query = _GuardedGraph.query

    def graph_query(self, cypher, *args, **kwargs):
        if "db.idx.fulltext.queryNodes" in cypher:
            graph_calls.append(cypher)
            raise TimeoutError("Query timed out")
        return real_query(self, cypher, *args, **kwargs)

    monkeypatch.setattr(_GuardedGraph, "query", graph_query)
    monkeypatch.setattr(record_lexical, "_search_rows", record_rows)
    graph = cold_sdk._get_proj().g
    with sdk._graph_metadata_write_scope("test-complete"):
        residency.declare_residency(
            graph, residency.ResidencyDeclaration(coverage=residency.COVERAGE_COMPLETE))
    bind_visibility(monkeypatch, spaces, "request-graph")
    assert cold_sdk._tortoise_fts_query("harbor charter", limit=5) == []
    assert graph_calls and not record_calls
    graph_calls.clear()

    cold_sdk._mark_cache_skipped_write()
    trace = []
    hits = cold_sdk._tortoise_fts_query("harbor charter", limit=5, leg_trace=trace)
    assert [(hit["id"], hit["content"]) for hit in hits] == [(cold_point, content)], (trace, record_calls)
    assert record_calls and not graph_calls
    assert any(call.get("statement_timeout_ms") == 1500 for call in record)
    assert any(entry["reason"] == "record_text" and entry.get("residency") == "residency-miss"
               for entry in trace)


def test_record_decline_survives_stalled_graph_fallback(monkeypatch, cold_sdk):
    from tortoise.projection import _GuardedGraph

    # With public residency off, only a required record failure applies this marker.
    monkeypatch.setenv("TORTOISE_RESIDENCY", "0")
    apply = Mock(wraps=residency.apply_residency)
    monkeypatch.setattr(residency, "apply_residency", apply)
    release = Event()
    fallback = Event()
    real_query = _GuardedGraph.query

    def stalled_record(*args, **kwargs):
        release.wait(5)
        return []

    def stalled_graph(self, cypher, *args, **kwargs):
        if "db.idx.fulltext.queryNodes" in cypher:
            fallback.set()
            release.wait(5)
            return SimpleNamespace(result_set=[])
        return real_query(self, cypher, *args, **kwargs)

    monkeypatch.setattr(record_lexical, "text_search", stalled_record)
    monkeypatch.setattr(_GuardedGraph, "query", stalled_graph)
    trace, status, trunc = [], {}, {}
    try:
        hits = cold_sdk._tortoise_fts_query(
            "harbor", leg_trace=trace, read_status_out=status, _truncation_out=trunc)
    finally:
        release.set()
    assert fallback.is_set() and not hits
    fts = [e for e in trace if e["leg"] == "fts"]
    assert [e["reason"] for e in fts] == ["record_text_declined", "timeout"]
    assert fts[0]["provenance"] == "record_lexical"
    assert fts[0]["error_type"] == "TimeoutError"
    assert fts[0]["detail"].startswith("timed out after ")
    assert status["status"] == "degraded" and trunc["truncated"]
    assert apply.call_args.args[1] == residency.RESIDENCY_NOT_HOT


@pytest.mark.parametrize("failure", [None, "labels", "operators", "legacy_graph"])
def test_cold_point_eligibility_and_hydration_budget(monkeypatch, cold_sdk, failure):
    from tortoise.projection import _GuardedGraph

    monkeypatch.setattr(record_lexical, "_search_rows",
                        lambda *a: [point_row("cold", "Harbor charter")])
    real_query, real_read = _GuardedGraph.query, _GuardedGraph.ro_query
    budgets, operator_budgets, label_lookups = [], [], []

    def query(self, cypher, *args, **kwargs):
        if "OPTIONAL MATCH (sess:Session)" in cypher:
            budgets.append(kwargs.get("timeout"))
            if failure == "legacy_graph" and "timeout" in kwargs:
                raise TypeError("unexpected keyword argument 'timeout'")
        return real_query(self, cypher, *args, **kwargs)

    def read(self, cypher, *args, **kwargs):
        if "RETURN n.id, labels(n)" in cypher:
            label_lookups.append(kwargs["params"]["ids"])
            if failure == "labels":
                raise TimeoutError("cannot grade labels")
        if "n.is_operator = true OR n.op_type IS NOT NULL" in cypher:
            operator_budgets.append(kwargs.get("timeout"))
            if failure == "operators":
                raise TimeoutError("cannot grade operators")
        return real_read(self, cypher, *args, **kwargs)

    monkeypatch.setattr(_GuardedGraph, "query", query)
    monkeypatch.setattr(_GuardedGraph, "ro_query", read)
    trace, trunc = [], {}
    with ep_visibility.ep_visibility_scope({"cold"}):
        hits = cold_sdk._tortoise_fts_query("harbor", leg_trace=trace, _truncation_out=trunc)
    assert operator_budgets == [500]
    if failure in (None, "legacy_graph"):
        assert [h["id"] for h in hits] == ["cold"], trace
        assert budgets == ([500, None] if failure == "legacy_graph" else [500])
        assert label_lookups == [["cold"]]
    else:
        assert hits == [] and trunc["truncated"] and not trunc["_exact"]
        assert {"leg": "point_eligibility", "ran": False, "degraded": True,
                "reason": "query_failed", "count": 0} in trace


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["hosted", "mcp"])
async def test_cold_point_visibility_and_relevance_at_search_doors(monkeypatch, cold_sdk, door):
    from tortoise import hosted_api, mcp_server, s2_decision_seam

    monkeypatch.setenv("TORTOISE_SEARCH_RELEVANCE_FILTER", "1")
    cold_sdk._get_proj()
    cold_sdk._mark_cache_skipped_write()
    frame = ep_visibility.VisibilityFrame(
        visible_ids=frozenset({"allowed", "wrong-space"}),
        allowed_space_ids=frozenset({"space-a"}), all_spaces=False)
    points = [
        ("wrong-space", "space-b", "Harbor charter secret"),
        ("hidden-id", "space-a", "Harbor charter private"),
        ("allowed", "space-a", "Harbor charter public"),
    ]
    scopes, scored = [], []

    def rows(cursor, sql, params):
        if "public.record_lexical_search_point" not in sql:
            return []
        spaces, graph = params[9:11]
        scopes.append((spaces, graph))
        return [point_row(pid, text) for pid, space, text in points
                if spaces is None or space in spaces]

    def score(query, docs, **kwargs):
        scored.extend(docs)
        return [2.5] * len(docs), {}

    async def open_sdk(org, *, attach_projection):
        return cold_sdk

    monkeypatch.setattr(record_lexical, "_search_rows", rows)
    monkeypatch.setattr(s2_decision_seam, "score_relevance", score)
    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", open_sdk)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: cold_sdk)
    with ep_visibility.bind_request_ep_visibility(
        {"surface": door, "graph_namespace": "request-graph"}, pre_resolved=frame,
    ):
        if door == "hosted":
            reply = await hosted_api.search("harbor charter", limit=5, org={"org_id": "org"})
            hits = reply["results"]
        else:
            token = mcp_server._transport_mode.set("http")
            try:
                reply = mcp_server.tortoise_search("harbor charter", limit=5)
            finally:
                mcp_server._transport_mode.reset(token)
            assert not isinstance(reply, mcp_server._SafeError), reply
            hits = reply["results"]
    assert scopes and all(pair == (["space-a"], "request-graph") for pair in scopes)
    assert scored == ["Harbor charter public"]
    assert [(h["id"], h["content"]) for h in hits] == [("allowed", "Harbor charter public")]
    for forbidden in ("wrong-space", "hidden-id", "secret", "private"):
        assert forbidden not in repr(reply)


@pytest.mark.parametrize("entity", ["source", "document", "event"])
def test_shared_key_fills_window_but_scores_once(cold_sdk, rpc_cursor, entity):
    _, cursor = rpc_cursor

    def row(node, score, title):
        props = {"id": node, "title": title, "sourceKind": "T1", "documentKind": "note",
                 "name": title, "eventKind": "decision"}
        fields = tuple(props.get(key) for key in record_lexical._HIT_FIELDS[entity])
        return ("shared", score, *fields, *((node,) if entity == "event" else ()))

    cursor.fetchall.return_value = [
        row("first", 0.9, "Harbor charter"), row("second", 0.8, "Harbor charter copy"),
    ]
    cold_sdk._get_proj()
    cold_sdk._mark_cache_skipped_write()
    trunc = {}
    hits = cold_sdk._tortoise_fts_query(
        "harbor charter", entity_type=entity, limit=2, pool_size=2,
        include_terminal=entity == "event", _truncation_out=trunc)
    assert [(hit["id"], hit["content"]) for hit in hits] == [("shared", "Harbor charter")]
    assert hits[0]["scores"]["rrf"] == hits[0]["scores"]["fts"] == 0.9
    assert trunc["truncated"] is True


@pytest.fixture
def source_store(monkeypatch, search_sdk):
    """Replay into PostgreSQL and populate the resident graph independently."""
    from tests.test_9078_record_written_by_production_path import _record_db
    from tests.test_record_serve_live import (
        _ensure_record_schema,
        _new_tenant,
        _record_app_dsn,
        _seed,
    )

    tenant = _new_tenant()
    with closing(_record_db()) as conn:
        _ensure_record_schema(conn)
        _seed(conn, tenant)
    dsn = _record_app_dsn()
    monkeypatch.setenv("TORTOISE_RECORD_DSN", dsn)
    search_sdk._bind_record_tenant(*tenant)
    graph = search_sdk._get_proj().g

    def load(records, residents):
        # Replay merges matching URLs. Seed each node separately before
        # restoring the shared URL found in older snapshots.
        events = [dict(type="DocumentCreated" if "documentKind" in row else "SourceCreated",
                       ts="2026-12-13T00:00:00Z", **row) | {"url": row["id"]} for row in records]
        with closing(pytest.importorskip("psycopg2").connect(dsn)) as conn:
            record_projection.replay(events, conn, org_id=tenant[0], graph_id=tenant[1])
            with conn.cursor() as cur:
                for row in records:
                    if row["id"] != row["url"]:
                        cur.execute("UPDATE public.source SET url = %s WHERE org_id = %s "
                                    "AND graph_id = %s AND node_key = %s", (row["url"], *tenant, row["id"]))
                        assert cur.rowcount == 1
            conn.commit()
        if residents:
            graph._query("UNWIND $rows AS row CREATE (s:Source) SET s=row", {"rows": residents})
        search_sdk._mark_cache_skipped_write()
        return search_sdk

    return load


def source_row(key, tier, text, url=None):
    return dict(id=key, url=url or key, sourceKind=tier, title=text, _searchText=text)


@pytest.mark.parametrize("sibling", [False, True], ids=["single", "shared-url"])
@pytest.mark.parametrize("eligibility", ["kind", "concept"], ids=["kind", "concept-id"])
def test_bm25_source_tier_before_scoring(monkeypatch, search_sdk, sibling, eligibility):
    from tortoise import bm25

    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1")
    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "0")
    tier = "T1" if eligibility == "kind" else "T2"
    wanted = source_row("wanted", tier, "Ridge maple forest", "shared")
    if eligibility == "concept":
        # Eligible by kindConceptId alone; the requested kind is T1.
        wanted["kindConceptId"] = "custom"
        monkeypatch.setattr(
            search_sdk, "_resolve_filter_kind_concept_ids", lambda *a, **kw: ["custom"])
    rows = [wanted]
    if sibling:
        rows.append(source_row("other", "T0", "Ridge ridge ridge", "shared"))
    graph = search_sdk._get_proj().g
    graph._query("UNWIND $rows AS row CREATE (s:Source) SET s=row", {"rows": rows})
    search_sdk._mark_cache_skipped_write()

    ranked = []
    rank = bm25.bm25_rank

    def capture(*args, **kwargs):
        result = rank(*args, **kwargs)
        ranked.extend(result)
        return result

    monkeypatch.setattr(bm25, "bm25_rank", capture)
    hits = search_sdk._tortoise_fts_query(
        "ridge", entity_type="source", kind="T1", limit=1, _lexical_only=True
    )
    assert ranked == rank("ridge", [("wanted", wanted["title"])])
    assert [(h["id"], h["content"], h["point_kind"]) for h in hits] == [
        ("shared", wanted["title"], tier)
    ]


@pytest.mark.parametrize("url", ["shared", "distinct"])
@pytest.mark.parametrize("eligibility", ["kind", "concept", "both"])
def test_bm25_document_kind_before_scoring(monkeypatch, search_sdk, url, eligibility):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1")
    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "0")
    kind = "note" if eligibility == "concept" else "guide"
    wanted = dict(source_row("wanted", "document", "Ridge maple forest", "shared"), documentKind=kind)
    if eligibility != "kind":
        wanted["genreConceptId"] = "custom"
        monkeypatch.setattr(
            search_sdk, "_resolve_filter_kind_concept_ids", lambda *a, **kw: ["custom"])
    other = dict(source_row("other", "document", "Ridge ridge ridge", url), documentKind="note")
    graph = search_sdk._get_proj().g
    rankings = []
    rank = search_engine.run_bm25_query

    def capture(*args, **kwargs):
        assert kwargs["limit"] == 1
        result = rank(*args, **kwargs)
        rankings.append(result.copy())
        return result

    monkeypatch.setattr(search_engine, "run_bm25_query", capture)

    def search_after_adding(row):
        graph._query("CREATE (s:Source) SET s=$row", {"row": row})
        search_sdk._mark_cache_skipped_write()
        hits = search_sdk._tortoise_fts_query(
            "ridge", entity_type="document", kind="guide", limit=1, pool_size=1, _lexical_only=True)
        return [(h["id"], h["content"], h["point_kind"]) for h in hits]

    control = search_after_adding(wanted)
    assert control == [("shared", wanted["title"], kind)]
    assert rankings[0][0][0] == "wanted" and rankings[0][0][1] > 0
    hits = search_after_adding(other)
    assert rankings[1] == rankings[0]
    assert hits == control


@pytest.mark.parametrize("pool_size", [2, None], ids=["small", "default"])
def test_promoted_source_survives_full_bm25_window(monkeypatch, source_store, pool_size):
    from tortoise.retrieval import DEFAULT_POOL_SIZE

    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1")
    stale = [source_row(f"stale{i}", "T1", "Coastal shelter") for i in range(pool_size or DEFAULT_POOL_SIZE)]
    promoted = source_row("promoted", "T0", "Coastal shelter register")
    residents = [source_row(row["id"], "T0", "Retired") for row in stale]
    residents.extend([source_row("unrelated", "T0", "Coastal coastal shelter shelter"),
                      promoted | {"sourceKind": "T1"}])
    store = source_store([*stale, promoted], residents)
    ranks = search_engine.run_bm25_query(
        store._get_proj().g, "coastal shelter", entity_type="source", limit=2)
    assert [key for key, _ in ranks] == ["unrelated", "promoted"]
    trace = []
    hits = store._tortoise_fts_query(
        "coastal shelter", entity_type="source", kind="T1", limit=2, pool_size=pool_size,
        _lexical_only=True, leg_trace=trace)
    assert any(e["reason"] == "record_text" and e["count"] == len(stale) + 1 for e in trace)
    assert any(e.get("mechanism") == "bm25" and e["reason"] == "ok" for e in trace)
    assert [(h["id"], h["content"]) for h in hits] == [("promoted", promoted["title"])]


@pytest.mark.parametrize("bm25", ["0", "1"])
@pytest.mark.parametrize("partial", [False, True], ids=["empty", "partial"])
def test_shared_source_url_selects_requested_tier(monkeypatch, source_store, bm25, partial):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", bm25)
    prior = source_row("a-prior", "T0", "Ridge maple", "shared")
    wanted = source_row("z-wanted", "T1", "Ridge ridge maple", "shared")
    residents = [source_row("other", "T0", "Ridge maple")] if partial else []
    store = source_store([prior, wanted], residents)
    trace, trunc = [], {}
    hits = store._tortoise_fts_query(
        "ridge maple", entity_type="source", kind="T1", limit=2,
        _lexical_only=True, leg_trace=trace, _truncation_out=trunc)
    assert any(e["reason"] == "record_text" and e["count"] == 2 for e in trace)
    assert [(h["id"], h["content"], h["point_kind"]) for h in hits] == [
        ("shared", "Ridge ridge maple", "T1")]
    assert trunc["truncated"] is False


@pytest.mark.parametrize("tier,concept", [("T1", None), ("T2", "custom")])
def test_shared_source_url_keeps_eligible_score_and_rank(monkeypatch, cold_sdk, rpc_cursor, tier, concept):
    _, cursor = rpc_cursor
    cursor.fetchall.return_value = [
        ("shared", 0.9, "prior", "Prior", "T0", None, None, None),
        ("peer", 0.8, "peer", "Peer", "T1", None, None, None),
        ("shared", 0.7, "wanted", "Wanted", tier, concept, None, None),
        ("shared", 0.6, "last", "Last", "T1", None, None, None),
    ]
    monkeypatch.setattr(cold_sdk, "_resolve_filter_kind_concept_ids", lambda *a, **kw: ["custom"])
    cold_sdk._get_proj()
    cold_sdk._mark_cache_skipped_write()
    hits = cold_sdk._tortoise_fts_query(
        "ridge maple", entity_type="source", kind="T1", limit=2, _lexical_only=True)
    assert [(h["id"], h["content"], h["scores"]["fts"]) for h in hits] == [
        ("peer", "Peer", 0.8), ("shared", "Wanted", 0.7)]


@pytest.mark.parametrize("lookup_fails", [False, True])
def test_merged_source_window_checks_kinds_before_exact_cap(monkeypatch, cold_sdk, rpc_cursor, lookup_fails):
    _, cursor = rpc_cursor
    cursor.fetchall.return_value = [("cold", 0.9, "cold", "Harbor charter", "T1", None, None, None)]
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1")
    graph = cold_sdk._get_proj().g
    graph._query("CREATE (:Source {url:'resident', id:'other', sourceKind:'T1', "
                 "title:'Harbor chart', _searchText:'Harbor chart'})")
    cold_sdk._mark_cache_skipped_write()
    if lookup_fails:
        original = type(graph).ro_query
        failed = False

        def fail_lookup(self, statement, *args, **kwargs):
            nonlocal failed
            if not failed and "n.sourceKind" in statement and "RETURN collect(" in statement:
                failed = True
                raise TimeoutError
            return original(self, statement, *args, **kwargs)

        monkeypatch.setattr(type(graph), "ro_query", fail_lookup)
    trace, trunc = [], {}
    hits = cold_sdk._tortoise_fts_query(
        "harbor charter", entity_type="source", kind="T1", limit=2, pool_size=1,
        _lexical_only=True, leg_trace=trace, _truncation_out=trunc)
    assert any(e.get("mechanism") == "bm25" and e["reason"] == "ok" for e in trace)
    assert [h["id"] for h in hits] == ([] if lookup_fails else ["cold"])
    assert trunc["truncated"] is True
    assert any(e["leg"] == "entity_filters" and e["degraded"] for e in trace) is lookup_fails


@pytest.mark.parametrize("bm25", ["0", "1"], ids=["off", "empty"])
def test_shared_source_url_respects_pool_without_rescoring(monkeypatch, cold_sdk, rpc_cursor, bm25):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", bm25)
    _, cursor = rpc_cursor
    cursor.fetchall.return_value = [
        ("shared", 0.9, "prior", "Prior", "T0", None, None, None),
        ("peer", 0.8, "peer", "Peer", "T1", None, None, None),
        ("shared", 0.7, "wanted", "Wanted", "T1", None, None, None),
        ("promoted", 0.6, "promoted", "Old", "T0", None, None, None),
    ]
    graph = cold_sdk._get_proj().g
    graph._query("CREATE (:Source {url:'promoted', id:'promoted', sourceKind:'T1', "
                 "title:'Current', _searchText:'Current'})")
    cold_sdk._mark_cache_skipped_write()
    hits = cold_sdk._tortoise_fts_query(
        "ridge maple", entity_type="source", kind="T1", limit=3, pool_size=2, _lexical_only=True)
    assert [(h["id"], h["content"]) for h in hits] == [("peer", "Peer"), ("shared", "Wanted")]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("bm25", ["off", "on", "empty"])
def test_shared_url_promoted_node_keeps_own_rank_and_score(monkeypatch, source_store, bm25):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0" if bm25 == "off" else "1")
    # Five, three and one adjacent covers give ts_rank_cd 0.5, 0.3 and 0.1.
    prior = source_row("a-prior", "T0", "Ridge maple ridge maple ridge maple", "shared")
    peer = source_row("peer", "T1", "Ridge maple ridge maple")
    wanted = source_row("z-wanted", "T1", "Ridge maple", "shared")
    current = source_row("a-prior", "T1", "Updated" if bm25 == "empty" else "Updated ridge maple", "shared")
    store = source_store([prior, peer, wanted], [current])
    trace = []

    def search(threshold):
        return store._tortoise_fts_query(
            "ridge maple", entity_type="source", kind="T1", threshold=threshold,
            limit=2, _lexical_only=True, leg_trace=trace)

    hits = search(0.4)
    assert any(e["reason"] == "record_text" and e["count"] == 3 for e in trace)
    # The SDK runs its BM25 scorer only on the embedded backend.
    scores = [e["reason"] for e in trace if e.get("mechanism") == "bm25"]
    expected = ["ok" if bm25 == "on" else "empty_results"]
    assert scores == (expected if store._get_proj()._is_embedded and bm25 != "off" else [])
    assert [(h["id"], h["content"], h["scores"]["fts"]) for h in hits] == [
        ("shared", current["title"], pytest.approx(0.5))]
    assert [(h["id"], h["scores"]["fts"]) for h in search(0)] == [
        ("shared", pytest.approx(0.5)), ("peer", pytest.approx(0.3))]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("bm25", ["0", "1"])
@pytest.mark.parametrize("entity,kind,other", [("source", "T1", "T0"), ("document", "research", "meetingNotes")])
@pytest.mark.parametrize("same_node", [False, True], ids=["sibling", "stale"])
def test_shared_url_residency_is_physical(monkeypatch, source_store, bm25, entity, kind, other, same_node):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", bm25)

    def row(key, value, title):
        if entity == "document":
            return dict(source_row(key, "document", title, "shared"), documentKind=value)
        return source_row(key, value, title, "shared")

    wanted = row("z-wanted", kind, "Ridge ridge maple")
    prior = row("a-prior", other, "Ridge maple")
    resident = row("z-wanted", other, "Retyped ridge maple") if same_node else prior
    store = source_store([prior, wanted], [resident])
    trace, trunc = [], {}
    hits = store._tortoise_fts_query(
        "ridge maple", entity_type=entity, kind=kind, limit=2, _lexical_only=True,
        leg_trace=trace, _truncation_out=trunc)
    assert any(e["reason"] == "record_text" for e in trace)
    expected = [] if same_node else [("shared", wanted["title"], kind, "faulted-in")]
    assert [(h["id"], h["content"], h["point_kind"], h.get("residency")) for h in hits] == expected
    assert trunc["truncated"] is False


def test_shared_url_visibility_uses_winning_node(cold_sdk, rpc_cursor):
    _, cursor = rpc_cursor
    cursor.fetchall.return_value = [
        ("shared", 0.9, "wanted", "Wanted", "T1", None, None, None),
        ("shared", 0.8, "other", "Other", "T1", None, None, None),
    ]
    cold_sdk._get_proj().g._query(
        "CREATE (:Source {url:'shared', id:'other', sourceKind:'T1', title:'Resident sibling'})")
    cold_sdk._mark_cache_skipped_write()

    def visible_to(node):
        with ep_visibility.ep_visibility_scope({node}):
            return cold_sdk._tortoise_fts_query(
                "ridge maple", entity_type="source", kind="T1", limit=2, _lexical_only=True)

    assert [(h["id"], h["content"]) for h in visible_to("wanted")] == [("shared", "Wanted")]
    # The lower-ranked resident was nominated too. Its own score survives
    # when the higher-ranked cold sibling is outside the caller's scope.
    assert [(h["id"], h["content"], h["scores"]["fts"]) for h in visible_to("other")] == [
        ("shared", "Resident sibling", 0.8)]


@pytest.fixture(params=["source", "document"])
def url_search(request, source_store, monkeypatch):
    """One physical winner and, optionally, a sibling at its public URL."""
    entity = request.param
    kind, other = ("T1", "T0") if entity == "source" else ("research", "meetingNotes")
    url = "https://example.test/history"
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")

    def row(key, value, title, address=url):
        if entity == "document":
            return dict(source_row(key, "document", title, address), documentKind=value)
        return source_row(key, value, title, address)

    def setup(*, sibling="other", legacy=False, resident=False, peer=False):
        wanted = row("wanted", kind, "Ridge maple ridge maple ridge maple")
        records = [] if resident == "only" else [wanted]
        residents = []
        if sibling:
            # Let the wanted ID sort first even if a URL lookup drops its
            # uniqueness check and returns the lexicographically first ID.
            key = url if legacy else ("z-sibling" if sibling == "unmatched" else "sibling")
            item = row(key, kind if sibling == "same" else other, "Ridge maple")
            if sibling == "moved-resident":
                residents.append(item | {"url": "moved-url", "title": "Unrelated", "_searchText": "Unrelated"})
            elif sibling in ("unmatched", "moved"):
                records.append(item | {"title": "Unrelated", "_searchText": "Unrelated",
                                       "url": "moved-url" if sibling == "moved" else url})
            else:
                records.append(item)
                residents.append(item | {"title": "Resident sibling", "createdAt": "2099-01-01"})
        if resident:
            residents.append(wanted | {"title": "Current winner", "createdAt": "2001-01-01"})
        if peer:
            second = row("peer", kind, "Ridge maple ridge maple", "peer-url")
            records.append(second)
            residents.append(second | {"createdAt": "2010-01-01"})
        store = source_store(records, residents)

        def search(visible, *, query="ridge maple", lexical=True, **kwargs):
            with ep_visibility.ep_visibility_scope(visible):
                return store._tortoise_fts_query(
                    query, entity_type=entity, kind=kwargs.pop("kind", kind), limit=2, _lexical_only=lexical,
                    threshold=kwargs.pop("threshold", 0.4 if lexical else 0), **kwargs)

        return search, url, wanted["title"]

    return setup


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_legacy_url_visibility_before_scoring(monkeypatch, url_search):
    from tortoise import s2_decision_seam

    search, url, title = url_search(legacy=True)
    scored = []

    def score(query, docs, **kwargs):
        scored.extend(docs)
        return [2.5] * len(docs), {}

    monkeypatch.setenv("TORTOISE_SEARCH_RELEVANCE_FILTER", "1")
    monkeypatch.setattr(s2_decision_seam, "score_relevance", score)
    denied = search({url}, _relevance_filter=True)
    assert scored == []
    assert denied == []
    hits = search({"wanted"}, _relevance_filter=True)
    assert scored == [title]
    assert [(h["id"], h["content"], h["scores"]["fts"]) for h in hits] == [(url, title, 0.5)]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_legacy_url_visibility_after_hydration(monkeypatch, url_search):
    search, url, _ = url_search(legacy=True)
    assert search({url}) == []
    # Exercise the final check independently. Admit the winner at the early
    # check and withdraw its physical grant before the page is materialized.
    visible = {"wanted", url}
    monkeypatch.setattr(ep_visibility, "resolve_visible_ids", lambda: visible)
    original = sdk._fault_in_missing
    hydrated = []

    def withdraw(*args, **kwargs):
        data = original(*args, **kwargs)
        hydrated.extend(data)
        visible.discard("wanted")
        return data

    monkeypatch.setattr(sdk, "_fault_in_missing", withdraw)
    hits = search(visible)
    assert hydrated == ["wanted"]
    assert hits == []


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_unambiguous_url_still_visible(url_search):
    search, url, title = url_search(sibling=None)
    assert [(h["id"], h["content"]) for h in search({url})] == [(url, title)]


def test_unambiguous_url_lookup_failure_is_closed(monkeypatch, url_search):
    search, url, title = url_search(sibling=None)
    lookup = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(record_lexical, "_read_hit_props", lookup)
    trunc = {}
    assert search({url}, _truncation_out=trunc) == []
    assert trunc["truncated"]
    assert [(h["id"], h["content"]) for h in search({"wanted"})] == [(url, title)]
    lookup.assert_called_once()


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_selected_graph_anchor_uses_visible_sibling(monkeypatch, url_search):
    from tortoise import s2_decision_seam

    search, url, _ = url_search(sibling="same", resident=True)
    monkeypatch.setattr(sdk, "_record_lexical_searcher", lambda *a, **kw: None)
    monkeypatch.setattr(sdk, "_record_vector_searcher", lambda *a, **kw: None)
    monkeypatch.setenv("TORTOISE_SEARCH_RELEVANCE_FILTER", "1")
    scored = []

    def score(query, docs, **kwargs):
        scored.extend(docs)
        return [2.5] * len(docs), {}

    monkeypatch.setattr(s2_decision_seam, "score_relevance", score)
    for node, expected in [("wanted", "Current winner"), ("sibling", "Resident sibling")]:
        scored.clear()
        hits = search({node}, threshold=0, _relevance_filter=True)
        assert scored == [expected]
        assert [(h["id"], h["content"]) for h in hits] == [(url, expected)]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("sibling, legacy", [("unmatched", True), ("moved", True), ("unmatched", False)])
def test_unmatched_legacy_url_sibling_is_still_an_identity(url_search, sibling, legacy):
    # Neither the FTS window nor the resident graph includes this sibling.
    search, url, title = url_search(sibling=sibling, legacy=legacy)
    assert search({url}) == []
    assert [(h["id"], h["content"]) for h in search({"wanted"})] == [(url, title)]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_legacy_url_visibility_without_kind(url_search):
    search, url, title = url_search(legacy=True)
    assert search({url}, kind=None) == []
    assert [(h["id"], h["content"]) for h in search({"wanted"}, kind=None)] == [(url, title)]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("lexical", [True, False], ids=["lexical", "multi"])
def test_selected_passages_relevance(monkeypatch, url_search, lexical):
    from tortoise import s2_decision_seam

    search, url, title = url_search(sibling="same")
    scored = []

    def score(query, docs, **kwargs):
        scored.extend(docs)
        return [2.5 if doc == title else 0.0 for doc in docs], {}

    monkeypatch.setenv("TORTOISE_SEARCH_RELEVANCE_FILTER", "1")
    monkeypatch.setattr(s2_decision_seam, "score_relevance", score)
    trace = []
    hits = search({"wanted"}, lexical=lexical, _relevance_filter=True, leg_trace=trace)
    assert scored == [title]
    assert any(e["leg"] == "relevance_filter" and e["count"] == 1 for e in trace)
    assert [(h["id"], h["content"], h["scores"]["fts"]) for h in hits] == [(url, title, 0.5)]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("resident", [False, True], ids=["cold", "current"])
def test_selected_passages_rerank(monkeypatch, url_search, resident):
    search, url, title = url_search(sibling="same", resident=resident)
    passages = []

    def rerank(query, rows, *, pool):
        passages.extend(row["content"] for row in rows)
        return rows, {"applied": True, "scored": len(rows), "unscored": 0}

    monkeypatch.setenv("TORTOISE_FUSED_RERANK", "1")
    monkeypatch.setattr(sdk, "rerank_pool", rerank)
    hits = search({"wanted"})
    expected = "Current winner" if resident else title
    assert passages == [expected]
    assert [(h["id"], h["content"]) for h in hits] == [(url, expected)]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_selected_recency_ignores_sibling(url_search):
    search, url, _ = url_search(sibling="same", peer=True)
    hits = search({"wanted", "peer"}, threshold=0, recency_field="createdAt", recency_boost=1.0)
    assert [h["id"] for h in hits] == [url, "peer-url"]
    assert hits[0]["scores"]["rrf"] == 0.5


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_selected_recency_still_boosts_resident_peer(url_search):
    search, url, _ = url_search(sibling="same", resident=True, peer=True)
    hits = search({"wanted", "peer"}, threshold=0, recency_field="createdAt", recency_boost=1.0)
    assert [h["id"] for h in hits] == ["peer-url", url]
    assert hits[0]["scores"]["rrf"] == 2 * hits[0]["scores"]["fts"]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_unambiguous_url_vector_only(monkeypatch, url_search):
    search, url, title = url_search(sibling=None)
    monkeypatch.setattr(sdk, "_record_lexical_searcher", lambda *a, **kw: None)
    vector = Mock(return_value=[("wanted", 0.1, None)])

    def vector_reader(*args, source_hits, **kwargs):
        source_hits["wanted"] = dict(id="wanted", url=url, title=title, sourceKind="T1", documentKind="research")
        return vector

    monkeypatch.setattr(sdk, "_record_vector_searcher", vector_reader)
    for scope in ({url}, {"wanted"}, {"unrelated"}):
        hits = search(scope, lexical=False, _disable_structural=True,
                      _query_vec_cache={"ridge maple": [1.0, 0.0]})
        assert vector.called
        expected = [] if "unrelated" in scope else [(url, title, 0.9)]
        assert [(h["id"], h["content"], h["scores"]["vector"]) for h in hits] == expected


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("graph_only", [False, True], ids=["cold", "graph"])
def test_moved_resident_still_owns_legacy_id(monkeypatch, url_search, graph_only):
    search, url, title = url_search(sibling="moved-resident", legacy=True, resident=graph_only)
    if graph_only:
        monkeypatch.setattr(sdk, "_record_lexical_searcher", lambda *a, **kw: None)
        monkeypatch.setattr(sdk, "_record_vector_searcher", lambda *a, **kw: None)
        title = "Current winner"
    assert search({url}, threshold=0) == []
    assert [(h["id"], h["content"]) for h in search({"wanted"}, threshold=0)] == [(url, title)]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_unambiguous_url_before_record_replay(url_search):
    search, url, _ = url_search(sibling=None, resident="only")
    assert [(h["id"], h["content"]) for h in search({"wanted"}, threshold=0)] == [(url, "Current winner")]
    assert [(h["id"], h["content"]) for h in search({url}, threshold=0)] == [(url, "Current winner")]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("structural", [False, True], ids=["lexical", "kind-only"])
def test_url_ownership_without_asking_record_leg(monkeypatch, url_search, structural):
    search, url, _ = url_search(sibling="moved", legacy=True, resident=True)
    unused = Mock()
    monkeypatch.setattr(sdk, "_record_lexical_searcher", lambda *a, **kw: unused if structural else None)
    monkeypatch.setattr(sdk, "_record_vector_searcher", lambda *a, **kw: None if structural else unused)
    trace = []
    options = dict(query=None if structural else "ridge maple", lexical=not structural,
                   threshold=0, leg_trace=trace)
    assert search({url}, **options) == []
    hits = search({"wanted"}, **options)
    assert [(h["id"], h["content"]) for h in hits] == [(url, "Current winner")]
    unused.assert_not_called()
    assert not any(e.get("provenance") == "record_lexical" for e in trace)


@pytest.fixture(params=["source", "document"])
def physical_search(request, source_store):
    """Real record and graph rows with independently controlled physical owners."""
    entity = request.param
    kind = "T1" if entity == "source" else "research"

    def row(key, title, **extra):
        props = source_row(key, kind if entity == "source" else "document", title, "shared")
        if entity == "document":
            props["documentKind"] = kind
        return props | extra

    def seed(records, residents):
        store = source_store(records, residents)

        def search(visible=None, **kwargs):
            with ep_visibility.ep_visibility_scope(visible):
                return store._tortoise_fts_query(
                    "ridge maple", entity_type=entity, kind=kwargs.pop("kind", kind),
                    limit=kwargs.pop("limit", 2),
                    _lexical_only=kwargs.pop("lexical", True), **kwargs)

        return store, search

    return row, seed


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_physical_search_reader_failure_denies_alias(monkeypatch, physical_search):
    row, seed = physical_search
    _, search = seed([row("shared", "Legacy", url="moved")], [row("wanted", "Ridge maple")])
    monkeypatch.setenv("TORTOISE_RECORD_VECTOR_LEG", "0")
    reader = Mock(side_effect=TimeoutError("record reader unavailable"))
    monkeypatch.setattr(record_lexical, "searcher", reader)
    hits = search({"shared"})
    reader.assert_called_once()
    assert hits == []
    assert [h["content"] for h in search({"wanted"})] == ["Ridge maple"]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("resident", [False, True], ids=["cold", "rescored"])
def test_physical_search_visible_runner_up(monkeypatch, physical_search, resident):
    row, seed = physical_search
    visible = row("visible", "Ridge maple")
    store, search = seed([row("hidden", "Ridge maple ridge maple ridge maple"), visible],
                         [visible] if resident else [])
    if resident:
        monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1")
        monkeypatch.setattr(store._get_proj(), "_is_embedded", True)
    trace = []
    hits = search({"visible"}, leg_trace=trace)
    if resident:
        assert any(e.get("mechanism") == "bm25" and e["count"] == 1 for e in trace)
    assert [(h["id"], h["content"], h["scores"]["fts"]) for h in hits] == [
        ("shared", "Ridge maple", pytest.approx(0.1))]
    assert search({"visible"}, threshold=0.4) == []
    assert [h["scores"]["fts"] for h in search()] == [0.5]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("engine", ["fts", "bm25"])
def test_physical_search_graph_score_ownership(monkeypatch, physical_search, engine):
    row, seed = physical_search
    store, search = seed([], [row("hidden", "Ridge maple"), row("visible", "Ocean")])
    if engine == "bm25":
        # Exercise the embedded scorer against both real graph transports.
        # Isolate it from graph FTS, which would otherwise supply the same hit.
        monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1")
        monkeypatch.setattr(store._get_proj(), "_is_embedded", True)
        monkeypatch.setattr(search_engine, "run_fts_query", lambda *a, **kw: [])
    trace = []
    hits = search({"hidden"}, leg_trace=trace)
    assert [(h["id"], h["content"]) for h in hits] == [("shared", "Ridge maple")]
    assert hits[0]["scores"]["fts"] > 0
    if engine == "bm25":
        assert any(e.get("mechanism") == "bm25" and e["count"] == 1 for e in trace)
    assert search({"visible"}) == []


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_physical_search_legacy_stub_requires_unique_url(physical_search):
    row, seed = physical_search
    stub = row("legacy", "Ridge maple")
    del stub["id"]
    _, search = seed([], [stub, row("sibling", "Ocean"), row("other", "Ocean", url="reverse"),
                          stub | {"url": "reverse"}, stub | {"url": "unique", "createdAt": "1998-01-01"}])
    assert [(h["id"], h["content"]) for h in search()] == [("unique", "Ridge maple")]
    assert search({"shared"}) == []
    assert [h["id"] for h in search({"unique"})] == ["unique"]
    ranked, = search({"unique"}, order_by="graph")
    assert ranked["graph_ranking"]["recency_boost"] == 0.0


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_physical_search_legacy_stub_recency(physical_search):
    row, seed = physical_search
    stub = row("legacy", "Ridge maple", createdAt="2010-01-01")
    del stub["id"]
    _, search = seed([], [stub, row("peer", "Ridge maple", url="peer", createdAt="1998-01-01")])
    first, second = search(recency_field="createdAt", recency_boost=1.0)
    assert [first["id"], second["id"]] == ["shared", "peer"]
    assert first["scores"]["rrf"] == 2 * first["scores"]["fts"]


def test_legacy_stub_ties_with_string_ids():
    # A graph-local key is never the record key with the same spelling.
    legs = [[(-1, 1.0)], [("-1", 1.0)]]
    fused = search_engine.rrf_fusion(legs)
    assert list(fused) == list(search_engine.rrf_fusion(legs[::-1])) == ["-1", -1]
    assert search_engine._recency_factors([(-1, "2010-01-01"), ("-1", "2010-01-01")]) == {
        -1: 1.0, "-1": 1.0}


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("stub", [False, True], ids=["named", "stub"])
def test_physical_search_copied_ranker_batch(monkeypatch, physical_search, stub):
    from tortoise.ranking import GraphRanker

    class CopyingRanker(GraphRanker):
        def rerank(self, rows, **kwargs):
            return super().rerank(list(rows), **kwargs)

    row, seed = physical_search
    sibling = row("old", "Other", createdAt="1998-01-01")
    if stub:
        del sibling["id"]
    store, search = seed([row("shared", "Ridge maple", url="moved")], [sibling])
    passages = []

    def rerank(query, rows, *, pool):
        passages.extend(r["content"] for r in rows)
        return rows, {"applied": True, "scored": len(rows), "unscored": 0}

    monkeypatch.setenv("TORTOISE_FUSED_RERANK", "1")
    monkeypatch.setattr(sdk, "rerank_pool", rerank)
    assert [hit["id"] for hit in search()] == ["moved"]
    assert passages == ["Ridge maple"]
    winner, = search({"shared"}, order_by="graph", graph_ranker=CopyingRanker(store._get_proj()))
    assert winner["id"] == "moved"
    assert winner["graph_ranking"]["recency_boost"] == 1.0


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_physical_search_graph_ranker(physical_search):
    row, seed = physical_search
    _, search = seed([row("cold", "Ridge maple"), row("old", "Ridge maple")],
                     [row("old", "Old ridge maple", createdAt="1998-01-01T00:00:00Z")])
    hits = search({"cold"}, order_by="graph")
    assert [(h["id"], h["content"]) for h in hits] == [("shared", "Ridge maple")]
    assert hits[0]["graph_ranking"]["recency_boost"] == 1.0
    own = search({"old"}, order_by="graph")
    assert [(h["content"], h["graph_ranking"]["recency_boost"]) for h in own] == [("Old ridge maple", 0.0)]


def _enable_record_vector(monkeypatch, store, node_id):
    from tests.test_9078_record_written_by_production_path import _record_db
    from tortoise import record_vector

    vector = [1.0] + [0.0] * 383
    with closing(_record_db()) as conn, conn.cursor() as cur:
        cur.execute("UPDATE public.source SET embedding = %s::jsonb "
                    "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                    (str(vector), *store._record_tenant, node_id))
        assert cur.rowcount == 1
    monkeypatch.setenv("TORTOISE_RECORD_VECTOR_LEG", "1")
    monkeypatch.setattr(record_vector, "journal_ready", lambda *a, **kw: True)
    monkeypatch.setattr(record_vector, "coverage", lambda *a, **kw: SimpleNamespace(verified=True, trivial=False))
    monkeypatch.setattr(record_vector, "label_frozen", lambda *a, **kw: True)
    return vector


@pytest.fixture
def physical_vector(monkeypatch, physical_search):
    row, seed = physical_search
    store, search = seed([row("a-sibling", "Ridge maple"), row("z-vector", "Cold vector title")], [])
    vector = _enable_record_vector(monkeypatch, store, "z-vector")
    lexical_reader = sdk._record_lexical_searcher

    def dense(visible=None, *, hybrid=False):
        monkeypatch.setattr(sdk, "_record_lexical_searcher", lexical_reader if hybrid else lambda *a, **kw: None)
        trace = []
        hits = search(visible, lexical=False, _disable_structural=True,
                      _query_vec_cache={"ridge maple": vector}, leg_trace=trace)
        assert any(e.get("mechanism") == "pgvector" and e["count"] == 1 for e in trace)
        return hits

    return dense


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("halfvec", ["0", "1"])
def test_physical_search_vector_identity(monkeypatch, physical_vector, halfvec):
    from tortoise import read_ledger

    monkeypatch.setenv("TORTOISE_RECORD_VECTOR_HALFVEC", halfvec)
    monkeypatch.setenv("TORTOISE_READ_LEDGER", "1")
    ledger = Mock()
    monkeypatch.setattr(read_ledger, "record_rows", ledger)
    monkeypatch.setattr(read_ledger, "record_query", Mock())
    assert physical_vector({"a-sibling"}) == []
    for scope in (None, {"z-vector"}):
        hits = physical_vector(scope)
        assert [(h["id"], h["content"], h["scores"]["vector"]) for h in hits] == [
            ("shared", "Cold vector title", 1.0)]
        assert ledger.call_args.args[:2] == ("Source", [{"id": "z-vector"}])


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_physical_search_hybrid_votes_never_cross_siblings(physical_vector):
    winner, = physical_vector(hybrid=True)
    assert winner["content"] == "Cold vector title"
    assert winner["scores"]["vector"] == 1.0
    assert winner["scores"].get("fts") is None
    sibling, = physical_vector({"a-sibling"}, hybrid=True)
    assert sibling["content"] == "Ridge maple"
    assert sibling["scores"]["fts"] == pytest.approx(0.1)
    assert sibling["scores"].get("vector") is None


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_physical_search_unrestricted_vector_rerank(monkeypatch, physical_vector):
    passages = []

    def rerank(query, rows, *, pool):
        passages.extend(row["content"] for row in rows)
        return rows, {"applied": True, "scored": len(rows), "unscored": 0}

    monkeypatch.setenv("TORTOISE_FUSED_RERANK", "1")
    monkeypatch.setattr(sdk, "rerank_pool", rerank)
    hits = physical_vector()
    assert passages == ["Cold vector title"]
    assert [h["content"] for h in hits] == passages


@pytest.mark.parametrize("engine", ["pg_search", "rpc_fallback"])
@pytest.mark.parametrize("collect", [True, False], ids=["physical", "public"])
def test_direct_source_windows_vote_once(monkeypatch, rpc_cursor, engine, collect):
    conn, cursor = rpc_cursor
    if engine == "pg_search":
        monkeypatch.setattr(record_lexical, "lexical_engine", lambda: record_lexical.ENGINE_PG_SEARCH)
    else:
        missing = RuntimeError("record_lexical_search_source unavailable")
        missing.pgcode = "42883"
        cursor.execute.side_effect = [missing, None]

    both = ("shared", 0.9, "both", "Harbor charter", "T2", "custom", None, None)
    wanted = ("wanted", 0.8, "peer", "Harbor", "T1", None, None, None)
    cursor.fetchall.return_value = [both, both, wanted]
    candidates = {} if collect else None
    props = {}
    search = record_lexical.searcher(
        kinds=("T1",), kind_concept_ids=("custom",), hit_props=props,
        nominate_resident_tiers=True, source_candidates=candidates)
    hits = search("source", "harbor charter", 2)
    sql = cursor.execute.call_args.args[0]
    assert "UNION ALL" in sql
    assert ("paradedb" in sql) is (engine == "pg_search")
    if engine == "rpc_fallback":
        conn.rollback.assert_called_once()
    if collect:
        assert hits == [("both", 0.9), ("peer", 0.8)]
        assert candidates["both"]["url"] == "shared"
    else:
        assert hits == [("shared", 0.9), ("wanted", 0.8)]
        assert props["shared"]["id"] == "both"


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("stub", [False, True], ids=["moved", "legacy"])
@pytest.mark.parametrize("worker", [False, True], ids=["local", "worker"])
def test_physical_search_grounding_requires_verified_owner(physical_search, stub, worker):
    from contextvars import Context

    from tortoise.ranking import GraphRanker

    class WorkerRanker(GraphRanker):
        def rerank(self, rows, **kwargs):
            return Context().run(super().rerank, [dict(row) for row in rows], **kwargs)

    row, seed = physical_search
    winner = row("shared", "Ridge maple", url="moved", credibilityTier="T2")
    if stub:
        del winner["id"]
    store, search = seed([], [winner, row("hidden", "Ocean", credibilityTier="T0")])
    store._get_proj().g._query(
        "CREATE (p:Point {id:'claim', content:'context'}) WITH p "
        "MATCH (s:Source) WHERE s.url IN ['shared', 'moved'] CREATE (p)-[:extractedFrom]->(s)")
    visible = {"claim", "moved" if stub else "shared"}
    ranker = WorkerRanker(store._get_proj()) if worker else None

    def count(scope):
        hit, = search(scope, order_by="graph", graph_ranker=ranker)
        assert hit["id"] == "moved"
        return hit["graph_ranking"]["structural_grounding"]["distinct_sources"]

    assert count(visible) == 1
    assert count(visible | {"hidden"}) == 2


def _capture_source_passages(monkeypatch, scorer):
    from tortoise import s2_decision_seam

    monkeypatch.setenv("TORTOISE_FUSED_RERANK", "1" if scorer == "rerank" else "0")
    monkeypatch.setenv("TORTOISE_FUSED_RERANK_POOL", "2")
    monkeypatch.setenv("TORTOISE_SEARCH_RELEVANCE_FILTER", "1" if scorer == "relevance" else "0")
    monkeypatch.setenv("TORTOISE_SEARCH_RELEVANCE_POOL", "2")
    scored = []

    def score(query, docs, **kwargs):
        scored.extend(docs)
        return [2.5] * len(docs), {}

    def rerank(query, rows, *, pool):
        scored.extend(r["content"] for r in rows[:pool])
        return rows, {"applied": True, "scored": len(scored), "unscored": len(rows) - len(scored)}

    monkeypatch.setattr(s2_decision_seam, "score_relevance", score)
    monkeypatch.setattr(sdk, "rerank_pool", rerank)
    return scored


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("bm25", ["0", "1"])
@pytest.mark.parametrize("scorer", ["off", "relevance", "rerank"])
def test_shared_source_siblings_use_one_pool_slot(monkeypatch, source_store, bm25, scorer):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", bm25)
    scored = _capture_source_passages(monkeypatch, scorer)
    prior = source_row("a-prior", "T0", "Ridge maple ridge maple ridge maple", "shared")
    sibling = source_row("z-wanted", "T1", "Ridge maple ridge maple", "shared")
    peer = source_row("peer", "T1", "Ridge maple")
    current = source_row("a-prior", "T1", "Updated ridge maple", "shared")
    store = source_store([prior, sibling, peer], [current])

    hits = store._tortoise_fts_query(
        "ridge maple", entity_type="source", kind="T1", pool_size=2, limit=2,
        _lexical_only=True, _relevance_filter=scorer == "relevance")
    assert scored == ([] if scorer == "off" else [current["title"], peer["title"]])
    assert [(h["id"], h["content"], h["scores"]["fts"]) for h in hits] == [
        ("shared", current["title"], pytest.approx(0.5)),
        ("peer", peer["title"], pytest.approx(0.1)),
    ]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("worker", [False, True], ids=["local", "worker"])
def test_physical_search_ranker_subset(physical_search, worker):
    from contextvars import Context

    from tortoise.ranking import GraphRanker

    class SubsetRanker(GraphRanker):
        def rerank(self, rows, **kwargs):
            assert [r["id"] for r in rows] == ["shared", "peer"]
            if worker:
                return Context().run(super().rerank, list(rows)[:1], **kwargs)
            return super().rerank([dict(rows[0], id=str(rows[0]["id"]))], **kwargs)

    row, seed = physical_search
    store, search = seed(
        [row("shared", "Ridge maple ridge maple", url="moved"), row("peer", "Ridge maple", url="other")],
        [row("hidden", "Ocean", createdAt="1998-01-01")])
    hit, = search({"shared", "peer"}, order_by="graph", graph_ranker=SubsetRanker(store._get_proj()))
    assert hit["id"] == "moved"
    assert hit["graph_ranking"]["recency_boost"] == 1.0


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_physical_search_confidence_worker(physical_search):
    from contextvars import Context

    from tortoise.ranking import GraphRanker

    reads = []

    class ForwardingReader(GraphRanker):
        def _fetch_signals(self, ids, entity_type):
            signals = Context().run(super()._fetch_signals, list(ids), entity_type)
            reads.append((list(ids), signals))
            return signals

    row, seed = physical_search
    store, search = seed([row("shared", "Ridge maple", url="moved")],
                         [row("hidden", "Ocean", createdAt="1998-01-01")])
    hit, = search({"shared"}, order_by="confidence", graph_ranker=ForwardingReader(store._get_proj()))
    assert hit["id"] == "moved"
    assert reads == [(["shared"], {})]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_bm25_protected_sibling_keeps_record_slot(monkeypatch, physical_search):
    row, seed = physical_search
    hidden = row("hidden", "Ridge maple ridge maple ridge maple")
    visible = row("visible", "Ridge maple")
    peer = row("peer", "Ridge maple ridge maple", url="peer")
    store, search = seed([hidden, visible, peer], [visible, peer])
    scope = {"visible", "peer"}
    assert [h["id"] for h in search(scope)] == ["peer", "shared"]

    # Use the embedded scorer over both real graph transports.
    monkeypatch.setattr(store._get_proj(), "_is_embedded", True)
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1")
    assert [h["id"] for h in search(scope, limit=1)] == ["peer"]
    hits = search(scope)
    assert [h["id"] for h in hits] == ["peer", "shared"]
    assert hits[0]["scores"]["fts"] > 0.4
    assert hits[1]["scores"]["fts"] == pytest.approx(0.1)
    assert [h["id"] for h in search(scope, threshold=0.4)] == ["peer"]

    vector = _enable_record_vector(monkeypatch, store, "peer")
    hybrid = search(scope, lexical=False, _disable_structural=True, _query_vec_cache={"ridge maple": vector})
    assert [h["id"] for h in hybrid] == ["peer", "shared"]
    assert [h["scores"]["rrf"] for h in hybrid] == pytest.approx([11 / 61, 1 / 62])


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
@pytest.mark.parametrize("scorer", ["rerank", "relevance"])
def test_bm25_same_window_siblings_share_one_slot(monkeypatch, physical_search, scorer):
    row, seed = physical_search
    first = row("first", "Ridge maple ridge maple ridge maple")
    second = row("second", "Ridge maple ridge maple")
    peer = row("peer", "Ridge maple", url="peer")
    residents = [first, second, peer]
    store, search = seed(residents, residents)
    monkeypatch.setattr(store._get_proj(), "_is_embedded", True)
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1")
    scored = _capture_source_passages(monkeypatch, scorer)
    trace = []
    hits = search(pool_size=2, _relevance_filter=scorer == "relevance", leg_trace=trace)
    assert [h["id"] for h in hits] == ["shared", "peer"]
    assert scored == [first["title"], peer["title"]]
    assert any(e.get("mechanism") == "bm25" and e["count"] == 3 for e in trace)


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_bm25_sibling_count_does_not_saturate_url_window(monkeypatch, physical_search):
    row, seed = physical_search
    first = row("first", "Ridge maple ridge maple")
    store, search = seed([first], [first, row("second", "Ridge maple")])
    monkeypatch.setattr(store._get_proj(), "_is_embedded", True)
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1")
    trunc, trace = {}, []
    hits = search(kind=None, pool_size=2, _truncation_out=trunc, leg_trace=trace)
    assert [h["id"] for h in hits] == ["shared"]
    assert any(e.get("mechanism") == "bm25" and e["count"] == 2 for e in trace)
    assert trunc["truncated"] is False
    assert trunc["_exact"] is True


def test_bm25_reorders_only_matching_slots_before_resident_only_hits():
    record = [("a", 0.5), ("protected", 0.3), ("b", 0.2), ("cold", 0.1)]
    bm25 = [("extra", 1.0), ("b", 0.9), ("a", 0.8)]
    assert sdk._merge_bm25_hits(record, bm25) == [
        ("b", 0.9), ("protected", 0.3), ("a", 0.8), ("cold", 0.1), ("extra", 1.0)]


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_bm25_url_limit_preserves_late_physical_vote(physical_search):
    row, seed = physical_search
    first = row("first", "Ridge maple ridge maple ridge maple")
    store, _ = seed([], [
        first,
        row("peer", "Ridge maple ridge maple", url="peer"),
        row("last", "Ridge maple"),
    ])
    graph = store._get_proj().g
    entity = "document" if "documentKind" in first else "source"
    hits = search_engine.run_bm25_query(
        graph, "ridge maple", entity_type=entity, physical_sources=True, limit=1)
    assert [key for key, _ in hits] == ["first", "last"]
    assert hits[0][1] > hits[1][1] > 0


@pytest.mark.parametrize("search_sdk", ["embedded", "server"], indirect=True)
def test_bm25_saturated_window_survives_resident_url_change(monkeypatch, physical_search):
    row, seed = physical_search
    first = row("first", "Ridge maple ridge maple ridge maple")
    store, search = seed([first], [
        first, row("second", "Ridge maple ridge maple", url="other"),
        row("third", "Ridge maple", url="outside"),
    ])
    monkeypatch.setattr(store._get_proj(), "_is_embedded", True)
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "1")
    rank = search_engine.run_bm25_query

    def move_after_ranking(graph, *args, **kwargs):
        hits = rank(graph, *args, **kwargs)
        assert [key for key, _ in hits] == ["first", "second"]
        graph._query("MATCH (n:Source {id:'second'}) SET n.url='shared'")
        return hits

    monkeypatch.setattr(search_engine, "run_bm25_query", move_after_ranking)
    trunc = {}
    hits = search(kind=None, pool_size=2, _truncation_out=trunc)
    assert [h["id"] for h in hits] == ["shared"]
    assert trunc["truncated"] is True
    assert trunc["_exact"] is False
