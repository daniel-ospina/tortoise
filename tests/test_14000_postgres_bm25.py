"""#14000 — Postgres BM25 (`pg_search`) keyword leg, identifier fixture, and cost/GB.

Coarse-grained behaviour tests:

1. The shipped lexical leg reaches the five-row `#8933` identifier fixture 5/5,
   reusing the already-shipped ``underscore_run_terms`` / identifier-alias /
   phrase seams.
2. ``TORTOISE_RECORD_LEXICAL_ENGINE=tsvector`` (the default) is byte-identical
   to today's statement; an invalid value fails safe to ``tsvector``.
3. ``TORTOISE_RECORD_LEXICAL_ENGINE=pg_search`` builds tenant-scoped ParadeDB
   BM25 SQL (``@@@`` + ``paradedb.score``) across all served labels, honouring
   ``excluded_statuses`` / ``kinds`` / ``kind_concept_ids`` / hit props.
4. When pg_search is unavailable (42883 / 42704 / 42703 / 0A000 / missing
   function / XX000 pg_search missing-index panic), the leg falls back to
   tsvector and DECLARES the fallback on the leg trace
   (``pg_search_unavailable_fallback_tsvector``) — never claiming BM25 ran
   (#2952). Tenant/permission refusals (42501) and unrelated XX000 errors still
   fail closed.
5. The optional BM25 index script is not a migration, and the cost/GB evidence
   cites `product/pricing.json`'s two rates.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from tortoise import record_lexical as rl
from tortoise.sparse import or_query_terms, underscore_run_terms

pytestmark = pytest.mark.record_postgres

ROOT = Path(__file__).resolve().parent.parent

#: The five-row `#8933` identifier fixture from tools/m3_fts_leg_recall.py.
FIXTURES: tuple[tuple[str, str], ...] = (
    ("ERR-4032", "ERR-4032"),
    ("INV-2024-0091", "INV-2024-0091"),
    ("abc_def", "abc_def"),
    ("test_7949_capstone_verdict_check", "test_7949_capstone_verdict_check"),
    ("ERR-4032 retry", "ERR-4032"),
)


#: The five fixture rows, as `(node_key, stored content, query)` on `public.point`.
LIVE_FIXTURE_ROWS: tuple[tuple[str, str, str], ...] = (
    ("p_err_4032", "ERR-4032", "ERR-4032"),
    ("p_inv", "INV-2024-0091", "INV-2024-0091"),
    ("p_abc_def", "abc_def", "abc_def"),
    ("p_capstone", "test_7949_capstone_verdict_check", "test_7949_capstone_verdict_check"),
    ("p_err_retry", "ERR-4032 retry", "ERR-4032"),
)


def test_identifier_fixture_is_carried_by_the_shipped_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SHIPPED statement carries every #8933 fixture's match terms.

    This replaces a Python regex simulator that re-implemented PostgreSQL
    tokenisation and never called `record_lexical` at all — replacing the
    shipped match with `FALSE` or changing `TS_CONFIG` left it green, and its
    regex mis-modelled the tokeniser the docstring cited (PG keeps `'-4032'`
    from `'ERR-4032'`; the regex yielded `'4032'`). The behaviour defended is
    the statement the product actually sends: it must match on
    `to_tsvector(<TS_CONFIG>, …)` against `plainto_tsquery(<TS_CONFIG>, …)` and
    bind the raw query plus every OR-union term (identifier aliases, phrases,
    and the `_`-preserving composites).
    """
    monkeypatch.setenv(rl.ENGINE_ENV, rl.ENGINE_TSVECTOR)
    scope = SimpleNamespace(org_id="org_alpha", graph_id="graph_alpha")
    # The tokeniser the docstring's model cites is the one declared setting.
    assert rl.TS_CONFIG == "simple"
    tsv = f"to_tsvector('simple', {rl.LABEL_SERVED['point'][2]})"
    for _stored, query in FIXTURES:
        terms, _degenerate = or_query_terms(query)
        stmt = rl.text_statement("point", scope, query, 5)
        assert stmt is not None
        sql, params = stmt
        # The WHERE clause IS the tsvector match at the declared config — not a
        # constant (`FALSE`), and not a different config.
        assert f"{tsv} @@ " in sql, sql
        assert "plainto_tsquery('simple', %s)" in sql, sql
        # Exact tier binds the raw query; union tier binds the OR terms.
        assert query in params, (query, params)
        for term in terms:
            assert term in params, (query, term, params)
        # The RPC form (the armed producer) carries the same terms as an array.
        rpc_stmt = rl.rpc_text_statement("point", scope, query, 5)
        assert rpc_stmt is not None
        rpc_sql, rpc_params = rpc_stmt
        assert "record_lexical_search_point" in rpc_sql
        assert query in rpc_params
        assert list(terms) in rpc_params

    # The `_`-preserving seam is the term the identifier fixtures ride.
    for stored, query in FIXTURES:
        if "_" in stored:
            assert stored in underscore_run_terms(query), (stored, query)
            terms, _ = or_query_terms(query)
            assert stored in terms, (stored, terms)


@pytest.mark.skipif(
    not os.environ.get("TEST_RECORD_DB_URI"),
    reason="TEST_RECORD_DB_URI not set — live Postgres 16 tsvector fixture requires a Postgres instance",
)
def test_identifier_fixture_passes_5_of_5_on_live_shipped_leg() -> None:
    """Execute the SHIPPED tsvector statement on Postgres 16 for all five rows.

    The correctness gate: each fixture row is returned for its own query by
    `record_lexical.text_statement` — the SQL the product runs, not a model of
    it. Running the DDL/statement against a real instance is what catches a
    tokeniser mismatch the expression vocabulary would hide.
    """
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.test_9078_record_written_by_production_path import _ensure_record_schema

    owner_dsn = os.environ["TEST_RECORD_DB_URI"]
    conn = psycopg2.connect(owner_dsn)
    conn.autocommit = True
    try:
        _ensure_record_schema(conn)
        cur = conn.cursor()
        tag = uuid.uuid4().hex[:8]
        org_id, graph_id = f"org14000_{tag}", f"g14000_{tag}"
        try:
            cur.execute(
                "INSERT INTO public.organizations (id, name, graph_name) VALUES (%s, %s, %s)",
                (org_id, org_id, graph_id),
            )
            cur.execute(
                "INSERT INTO public.graphs (id, org_id, name, namespace) VALUES (%s, %s, %s, %s)",
                (graph_id, org_id, graph_id, f"org_{org_id}_{graph_id}"),
            )
            cur.execute(
                "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                "SELECT %s, %s, 'Point', k FROM unnest(%s::text[]) AS k",
                (org_id, graph_id, [k for k, _c, _q in LIVE_FIXTURE_ROWS]),
            )
            for node_key, content, _query in LIVE_FIXTURE_ROWS:
                cur.execute(
                    """
                    INSERT INTO public.point (
                        org_id, graph_id, node_key, id, content, search_keys, quote,
                        point_kind, status, created_at, updated_at, props
                    ) VALUES (%s, %s, %s, %s, %s, '', '', 'fact', 'live',
                              '2026-12-05T00:00:00Z', '2026-12-06T00:00:00Z', '{}'::jsonb)
                    """,
                    (org_id, graph_id, node_key, node_key, content),
                )
            cur.execute("ANALYZE public.point")

            scope = SimpleNamespace(org_id=org_id, graph_id=graph_id)
            outcomes = []
            for node_key, _content, query in LIVE_FIXTURE_ROWS:
                stmt = rl.text_statement("point", scope, query, 5)
                assert stmt is not None
                sql, params = stmt
                cur.execute(sql, params)
                keys = [row[0] for row in cur.fetchall()]
                outcomes.append((node_key, query, keys, node_key in keys))
            hits = sum(1 for *_rest, ok in outcomes if ok)
            assert hits == 5, f"identifier fixture {hits}/5: {outcomes}"
        finally:
            # Delete children before parents: `graphs.org_id` references
            # `organizations(id)` with no ON DELETE CASCADE (mirrors
            # tests/test_16614_lexical_rls_rpc.py).
            cleanup = conn.cursor()
            for table in ("point", "node_identity"):
                cleanup.execute(
                    f"DELETE FROM public.{table} WHERE org_id = %s",
                    (org_id,),
                )
            cleanup.execute(
                "DELETE FROM public.graphs WHERE id = %s AND org_id = %s",
                (graph_id, org_id),
            )
            cleanup.execute(
                "DELETE FROM public.organizations WHERE id = %s",
                (org_id,),
            )
            cleanup.close()
    finally:
        conn.close()


def test_default_engine_is_tsvector_and_invalid_value_fails_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = SimpleNamespace(org_id="org_alpha", graph_id="graph_alpha")
    monkeypatch.delenv(rl.ENGINE_ENV, raising=False)
    assert rl.lexical_engine() == rl.ENGINE_TSVECTOR
    baseline = {
        entity_type: rl.text_statement(entity_type, scope, "abc_def", 5)
        for entity_type in rl.LABEL_SERVED
    }
    for entity_type, stmt in baseline.items():
        assert stmt is not None
        sql, _params = stmt
        assert "@@@" not in sql
        assert "paradedb.score" not in sql
        assert "to_tsvector('simple'" in sql, entity_type

    monkeypatch.setenv(rl.ENGINE_ENV, "not-an-engine")
    assert rl.lexical_engine() == rl.ENGINE_TSVECTOR
    for entity_type in rl.LABEL_SERVED:
        assert rl.text_statement(entity_type, scope, "abc_def", 5) == baseline[entity_type]

    monkeypatch.setenv(rl.ENGINE_ENV, "tsvector")
    for entity_type in rl.LABEL_SERVED:
        assert rl.text_statement(entity_type, scope, "abc_def", 5) == baseline[entity_type]


def test_pg_search_statement_covers_all_labels_and_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(rl.ENGINE_ENV, rl.ENGINE_PG_SEARCH)
    scope = SimpleNamespace(org_id="org_alpha", graph_id="graph_alpha")
    for entity_type, (table, _key, _expr, _recency, extra) in rl.LABEL_SERVED.items():
        stmt = rl.text_statement(
            entity_type,
            scope,
            "abc_def ERR-4032",
            7,
            excluded_statuses=("superseded",),
            kinds=["fact"],
            kind_concept_ids=["cpt_1"],
            include_hit_props=True,
        )
        assert stmt is not None
        sql, params = stmt
        assert f"FROM public.{table} AS t" in sql
        assert "t.org_id = %s AND t.graph_id = %s" in sql
        assert "t.node_key @@@ paradedb.parse(%s::text, lenient => true)" in sql
        assert "paradedb.score(t.node_key) AS score" in sql
        assert "ORDER BY score DESC" in sql
        assert params[0] == scope.org_id
        assert params[1] == scope.graph_id
        # Our tokeniser terms ride into the BM25 parse string.
        bm25_query = params[2]
        assert "abc_def" in bm25_query
        assert "err4032" in bm25_query
        # Scope/filter params: kinds + kind_concept_ids were bound.
        assert ["fact"] in params
        assert ["cpt_1"] in params
        assert params[-1] == 7
        if entity_type == "point":
            assert "coalesce(t.status, '') NOT IN" in sql
        if entity_type in ("source", "document"):
            assert extra in sql
        # Tenant org_id appears ONLY in the scope predicate.
        assert list(params).count(scope.org_id) == 1


def test_pg_search_query_text_carries_identifier_terms() -> None:
    for stored, query in FIXTURES:
        text = rl.bm25_query_text(query)
        if "_" in stored:
            assert stored in text, (stored, text)
        elif stored.startswith("ERR-4032"):
            assert "err4032" in text, text
            assert '"err 4032"' in text, text
        elif stored.startswith("INV-2024"):
            assert "inv20240091" in text, text


class _PgError(Exception):
    def __init__(self, msg: str, pgcode: str | None = None):
        super().__init__(msg)
        self.pgcode = pgcode


class _FakeCursor:
    def __init__(self, behavior):
        self._behavior = behavior
        self.executed: list[tuple[str, tuple]] = []
        self._rows: list = []

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.executed.append((sql, params))
        row = self._behavior(sql, params)
        self._rows = row if isinstance(row, list) else []

    def fetchall(self) -> list:
        return list(self._rows)


class _FakeConn:
    def __init__(self, behavior):
        self.cursor_obj = _FakeCursor(behavior)
        self.rollbacks = 0
        self.closed = False

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


def _install_fakes(monkeypatch, behavior):
    from tortoise import record_projection, record_serve

    conn = _FakeConn(behavior)
    opens: list[dict] = []

    def _open(*args, **kwargs):
        opens.append(kwargs)
        return conn

    monkeypatch.setattr(record_serve, "open_record", _open)
    monkeypatch.setattr(
        record_projection, "scope_connection",
        lambda c, org_id: c.cursor_obj,
    )
    return conn, opens


def test_pg_search_text_search_executes_bm25_sql_with_tenant_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(rl.ENGINE_ENV, rl.ENGINE_PG_SEARCH)
    scope = SimpleNamespace(org_id="org_alpha", graph_id="graph_alpha")
    conn, _opens = _install_fakes(
        monkeypatch,
        lambda sql, params: [("point_1", 1.25)] if "paradedb.score" in sql else [],
    )
    rows = rl.text_search(scope, "point", "abc_def", 5)
    assert rows == [("point_1", 1.25)]
    assert len(conn.cursor_obj.executed) == 1
    sql, params = conn.cursor_obj.executed[0]
    assert "@@@" in sql and "paradedb.score(t.node_key)" in sql
    assert params[0] == scope.org_id
    assert params[1] == scope.graph_id
    assert "abc_def" in params[2]


@pytest.mark.parametrize(
    "pgcode,msg",
    [
        ("42883", "function paradedb.parse(text, boolean) does not exist"),
        ("42704", 'operator class "bm25" does not exist'),
        ("42703", "column t.node_key does not exist"),
        ("0A000", "access method \"bm25\" does not exist"),
        (None, "function paradedb.score(text) does not exist"),
        (
            "XX000",
            "pg_search: could not determine the index to use for this query",
        ),
    ],
)
def test_pg_search_unavailable_declares_fallback_to_tsvector(
    monkeypatch: pytest.MonkeyPatch, pgcode: str | None, msg: str,
) -> None:
    monkeypatch.setenv(rl.ENGINE_ENV, rl.ENGINE_PG_SEARCH)
    scope = SimpleNamespace(org_id="org_alpha", graph_id="graph_alpha")

    def behavior(sql: str, params: tuple):
        if "paradedb.score" in sql:
            raise _PgError(msg, pgcode)
        if "record_lexical_search_point" in sql:
            return [("point_fallback", 0.5)]
        return []

    conn, opens = _install_fakes(monkeypatch, behavior)
    trace: list[dict] = []
    rows = rl.text_search(scope, "point", "dhow charter", 5, status_trace=trace)
    assert rows == [("point_fallback", 0.5)]
    assert conn.rollbacks == 1
    assert len(opens) == 2
    bm25, exact, expanded = conn.cursor_obj.executed
    assert "@@@" in bm25[0]
    assert "record_lexical_search_point" in exact[0]
    assert expanded[0] == exact[0]
    assert exact[1][2] is None
    assert set(expanded[1][2]) == {"dhow", "charter"}
    # #2952: the fallback is DECLARED, and it never claims BM25 ran.
    fallback_entries = [
        e for e in trace if e.get("reason") == rl.PG_SEARCH_UNAVAILABLE_FALLBACK
    ]
    assert len(fallback_entries) == 1, trace
    entry = fallback_entries[0]
    assert entry["mechanism"] == rl.PG_SEARCH_FALLBACK_MECHANISM
    assert entry["mechanism"] != "bm25"
    assert entry.get("declined") is True


def test_pg_search_permission_refusal_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(rl.ENGINE_ENV, rl.ENGINE_PG_SEARCH)
    scope = SimpleNamespace(org_id="org_alpha", graph_id="graph_alpha")

    def behavior(sql: str, params: tuple):
        raise _PgError("app.current_org_id is required", "42501")

    conn, opens = _install_fakes(monkeypatch, behavior)
    trace: list[dict] = []
    with pytest.raises(rl.RecordTextError):
        rl.text_search(scope, "point", "dhow charter", 5, status_trace=trace)
    assert conn.rollbacks == 0
    assert len(opens) == 1
    assert len(conn.cursor_obj.executed) == 1
    assert trace == []


@pytest.mark.parametrize(
    "pgcode,msg",
    [
        (
            "42501",
            "pg_search: could not determine the index to use for this query "
            "(permission denied)",
        ),
        ("XX000", "could not determine the index to use for this query"),
        ("XX000", "pg_search: unexpected internal error in index serialization"),
    ],
)
def test_pg_search_unavailable_refusals_and_unrelated_errors_fail_closed(
    monkeypatch: pytest.MonkeyPatch, pgcode: str, msg: str,
) -> None:
    monkeypatch.setenv(rl.ENGINE_ENV, rl.ENGINE_PG_SEARCH)
    scope = SimpleNamespace(org_id="org_alpha", graph_id="graph_alpha")

    def behavior(sql: str, params: tuple):
        raise _PgError(msg, pgcode)

    conn, opens = _install_fakes(monkeypatch, behavior)
    trace: list[dict] = []
    with pytest.raises(rl.RecordTextError):
        rl.text_search(scope, "point", "dhow charter", 5, status_trace=trace)
    assert conn.rollbacks == 0
    assert len(opens) == 1
    assert len(conn.cursor_obj.executed) == 1
    assert trace == []


def test_searcher_threads_status_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(rl.ENGINE_ENV, rl.ENGINE_PG_SEARCH)
    scope = SimpleNamespace(org_id="org_alpha", graph_id="graph_alpha")
    monkeypatch.setattr(rl, "armed", lambda record_dsn=None: True)
    monkeypatch.setattr(rl, "_resolve_scope", lambda carried=None: scope)

    def behavior(sql: str, params: tuple):
        if "paradedb.score" in sql:
            raise _PgError("function paradedb.score(text) does not exist", "42883")
        return [("point_fallback", 0.5)]

    _install_fakes(monkeypatch, behavior)
    trace: list[dict] = []
    searcher = rl.searcher(status_trace=trace)
    assert searcher is not None
    rows = searcher("point", "dhow charter", 5)
    assert rows == [("point_fallback", 0.5)]
    assert any(e.get("reason") == rl.PG_SEARCH_UNAVAILABLE_FALLBACK for e in trace)


def test_run_fts_query_declares_fallback_on_leg_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A searcher built with no explicit sink still declares its fallback."""
    monkeypatch.setenv(rl.ENGINE_ENV, rl.ENGINE_PG_SEARCH)
    scope = SimpleNamespace(org_id="org_alpha", graph_id="graph_alpha")
    monkeypatch.setattr(rl, "armed", lambda record_dsn=None: True)
    monkeypatch.setattr(rl, "_resolve_scope", lambda carried=None: scope)

    def behavior(sql: str, params: tuple):
        if "paradedb.score" in sql:
            raise _PgError("operator does not exist: text @@@ unknown", "42883")
        return [("point_fallback", 0.5)]

    _install_fakes(monkeypatch, behavior)
    searcher = rl.searcher()
    assert searcher is not None
    from tortoise.search_engine import run_fts_query

    trace: list[dict] = []
    rows = run_fts_query(
        object(), "dhow charter", entity_type="point", limit=5,
        pg_text=searcher, leg_trace=trace,
    )
    assert rows == [("point_fallback", 0.5)]
    assert any(e.get("reason") == rl.PG_SEARCH_UNAVAILABLE_FALLBACK for e in trace), trace


def test_optional_bm25_index_script_is_guarded_and_not_a_migration() -> None:
    script = ROOT / "supabase" / "optional" / "pg_search_bm25_indexes.sql"
    assert script.exists()
    text = script.read_text(encoding="utf-8")
    assert "USING bm25" in text
    assert "pg_extension" in text and "extname = 'pg_search'" in text
    assert "RAISE NOTICE" in text
    for entity_type, (table, *_rest) in rl.LABEL_SERVED.items():
        assert f"ON public.{table}" in text, entity_type
        # Statistics are load-bearing, not tidiness (`20261206000001`).
        assert f"ANALYZE public.{table};" in text, entity_type
    # ⛔ ParadeDB rejects a bare text expression in a bm25 index: every indexed
    # `(props ->> ...)` expression must carry a tokenizer cast with an alias
    # (v0.26.8 panics `indexed expression requires a tokenizer cast with an
    # alias: (props ->> '_aliasText')`; v0.28 docs state the same requirement).
    code = "\n".join(
        line.split("--", 1)[0] for line in text.splitlines()
    )
    occurrences = len(re.findall(r"\(props ->> '_aliasText'\)", code))
    casts = len(re.findall(
        r"\(\(props ->> '_aliasText'\)::pdb\.simple\('alias=[a-z_]+'\)\)",
        code,
    ))
    assert occurrences == casts >= 3, (
        f"{occurrences} alias-mirror expressions, only {casts} tokenizer casts"
    )
    # Concurrent, non-transactional builds: a 3s transactional wrapper rolled
    # back on any real corpus. ParadeDB >= v0.26.0 supports CONCURRENTLY.
    assert code.count("CREATE INDEX CONCURRENTLY IF NOT EXISTS") == 5
    assert "SET LOCAL" not in code
    assert "statement_timeout = '3s'" not in code
    assert "BEGIN;" not in code and "COMMIT;" not in code
    assert "SET lock_timeout = '5s';" in code
    assert "SET statement_timeout = '30min';" in code
    # Guarded via psql so the CONCURRENTLY statements stay outside a transaction.
    assert "\\gset" in text and "\\if :pg_search_installed" in text
    assert "\\else" in text and "\\endif" in text
    # Header states the real row identity and key_field's deprecation.
    assert "(org_id, graph_id, node_key)" in text
    assert "deprecated" in text.lower()
    assert "primary row identity" not in text
    migrations = list((ROOT / "supabase" / "migrations").glob("*.sql"))
    assert migrations
    for migration in migrations:
        sql = migration.read_text(encoding="utf-8")
        assert not re.search(
            r"CREATE\s+EXTENSION[^;]*pg_search", sql, re.I | re.S
        ), f"unguarded pg_search extension in migration {migration.name}"


def test_cost_per_gb_evidence_matches_pricing_and_label_matrix() -> None:
    pricing = json.loads((ROOT / "product" / "pricing.json").read_text())
    storage = pricing["billing"]["storage"]["dimensions"]
    graph_rate = storage["graph_storage"]["overage_price_usd_per_gb_month"]
    pg_rate = storage["postgres_storage"]["overage_price_usd_per_gb_month"]
    ratio = graph_rate / pg_rate
    doc = ROOT / "docs" / "evidence" / "14000-postgres-keyword-cost" / "README.md"
    assert doc.exists()
    text = doc.read_text(encoding="utf-8")
    assert f"${graph_rate:.2f}" in text
    assert f"${pg_rate:.2f}" in text
    assert f"{ratio:.2f}" in text
    # Served labels vs graph-only label.
    for label in rl.LABEL_SERVED:
        assert f"`{label}`" in text
    assert "`operator`" in text and "graph-only" in text.lower()
    assert "tsvector" in text
    assert rl.PG_SEARCH_UNAVAILABLE_FALLBACK in text
    assert "measured" in text.lower() and "derived" in text.lower()
