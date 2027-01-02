"""#16614 — hardened SECURITY DEFINER lexical search RPCs under tortoise_record_app RLS.

Verifies the five non-negotiable invariants that restore GIN index usage
(`point_text_fts_15708` and the four sibling FTS GIN indexes) under
`tortoise_record_app` (`NOBYPASSRLS`) without weakening R6 tenancy:

1. `SECURITY DEFINER`, `STABLE`, `SET search_path = pg_catalog, public`
   (`pg_catalog` first, never `pg_temp`).
2. Zero caller-supplied `org_id` parameter; tenant read strictly from
   `NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')`
   with fail-closed `RAISE EXCEPTION ... USING ERRCODE = '42501'`.
3. `REVOKE ALL ... FROM PUBLIC, anon, authenticated` and
   `GRANT EXECUTE ... TO tortoise_record_app`.
4. Static parameterized SQL only (zero dynamic `EXECUTE`) matching each
   GIN index's `to_tsvector('simple', ...)` expression byte-for-byte.
5. Graceful migration-skew fallback in `record_lexical.text_search` ONLY
   on `42883` (`UndefinedFunction` naming `record_lexical_search_`), never
   on `42501` or other errors.
"""
from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from tortoise import record_lexical as rl
from tortoise import record_projection as rp

pytestmark = pytest.mark.record_postgres

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATION_NAME = "20261217010000_record_lexical_rls_search_rpc.sql"
MIGRATION_PATH = REPO_ROOT / "supabase" / "migrations" / MIGRATION_NAME

_EXPECTED_RPCS = (
    "record_lexical_search_point",
    "record_lexical_search_object",
    "record_lexical_search_subject",
    "record_lexical_search_event",
    "record_lexical_search_source",
)


def _strip_sql_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def test_16614_migration_hardened_five_invariants_and_gin_parity() -> None:
    """Static audit of all five hardened SECURITY DEFINER lexical search RPCs."""
    assert MIGRATION_NAME in rp.RECORD_MIGRATIONS, (
        f"{MIGRATION_NAME} must be registered in record_projection.RECORD_MIGRATIONS"
    )
    raw = MIGRATION_PATH.read_text(encoding="utf-8")
    sql = _strip_sql_comments(raw)

    # Invariant 1 (global): pg_temp must never appear in any search_path clause.
    assert "pg_temp" not in sql.lower(), (
        "SECURITY DEFINER migration must NEVER reference pg_temp"
    )

    fn_blocks = re.findall(
        r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+public\.(\w+)\s*\((.*?)\)\s*"
        r"RETURNS\s+TABLE\((.*?)\)(.*?)AS\s*\$\$(.*?)\$\$\s*;",
        sql,
        re.S | re.I,
    )
    found_names = [name for name, *_ in fn_blocks]
    assert found_names == list(_EXPECTED_RPCS), (
        f"Expected RPCs {list(_EXPECTED_RPCS)}, found {found_names}"
    )

    for fn_name, param_list, returns_cols, attrs, body in fn_blocks:
        # Invariant 1: SECURITY DEFINER + STABLE + SET search_path = pg_catalog, public
        attrs_norm = _norm_ws(attrs)
        assert "security definer" in attrs_norm, f"{fn_name}: missing SECURITY DEFINER"
        assert "stable" in attrs_norm, f"{fn_name}: missing STABLE"
        assert "set search_path = pg_catalog, public" in attrs_norm, (
            f"{fn_name}: must pin `SET search_path = pg_catalog, public`"
        )
        assert "set plan_cache_mode = force_custom_plan" in attrs_norm, (
            f"{fn_name}: must set `plan_cache_mode = force_custom_plan` so "
            "generic plans do not regress to scanning idx_*_scope"
        )

        # Invariant 2: ZERO caller-supplied org_id parameter; fail-closed GUC check
        assert "org_id" not in param_list.lower(), (
            f"{fn_name}: MUST NOT accept an org_id parameter ({param_list})"
        )
        body_norm = _norm_ws(body)
        assert "nullif(pg_catalog.current_setting('app.current_org_id', true), '')" in body_norm, (
            f"{fn_name}: must read tenant strictly from NULLIF(current_setting('app.current_org_id', true), '')"
        )
        assert "if v_org_id is null then raise exception" in body_norm, (
            f"{fn_name}: must RAISE EXCEPTION immediately when app.current_org_id is NULL/empty"
        )
        assert "errcode = '42501'" in body_norm, (
            f"{fn_name}: missing-GUC refusal must raise ERRCODE 42501"
        )

        # Invariant 4: static parameterized SQL ONLY (zero dynamic EXECUTE)
        assert not re.search(r"\bexecute\b", body, re.I), (
            f"{fn_name}: must use static parameterized SQL only (found EXECUTE in body)"
        )
        assert "t.org_id = v_org_id" in body_norm, (
            f"{fn_name}: must filter table rows by t.org_id = v_org_id"
        )
        assert "node_key text, hit_key text, score double precision" in _norm_ws(returns_cols), (
            f"{fn_name}: unexpected RETURNS TABLE shape: {returns_cols}"
        )

        # Invariant 3: REVOKE ALL FROM PUBLIC, anon, authenticated; GRANT EXECUTE TO tortoise_record_app
        assert re.search(
            rf"REVOKE\s+ALL\s+ON\s+FUNCTION\s+public\.{fn_name}\s*\([^)]+\)\s*"
            r"FROM\s+PUBLIC\s*,\s*anon\s*,\s*authenticated\s*;",
            sql,
            re.I | re.S,
        ), f"{fn_name}: missing REVOKE ALL FROM PUBLIC, anon, authenticated"
        assert re.search(
            rf"GRANT\s+EXECUTE\s+ON\s+FUNCTION\s+public\.{fn_name}\s*\([^)]+\)\s*"
            r"TO\s+tortoise_record_app\s*;",
            sql,
            re.I | re.S,
        ), f"{fn_name}: missing GRANT EXECUTE TO tortoise_record_app"

    # Invariant 4 (GIN expression parity): each RPC's to_tsvector expression
    # matches record_lexical.LABEL_SERVED byte-for-byte.
    body_by_name = {name: _norm_ws(body) for name, _, _, _, body in fn_blocks}
    for entity_type, (_table, _key, text_expr, _rec, _extra) in rl.LABEL_SERVED.items():
        fn_name = rl.RPC_FUNCTION_FOR_LABEL[entity_type]
        expected_tsv = _norm_ws(f"to_tsvector('simple', {text_expr}) @@ v_match_q")
        assert expected_tsv in body_by_name[fn_name], (
            f"{fn_name} ({entity_type}): WHERE predicate does not match LABEL_SERVED "
            f"GIN expression:\n  expected: {expected_tsv}"
        )

    # ORDER BY parity: each RPC's tie-break tail must match text_statement's,
    # so a score tie windows the same rows on both paths (#13103).
    scope = SimpleNamespace(org_id="org", graph_id="g")
    for entity_type, fn_name in rl.RPC_FUNCTION_FOR_LABEL.items():
        direct_sql, _ = rl.text_statement(entity_type, scope, "dhow", 10)
        direct_order = direct_sql.split("ORDER BY", 1)[1].split("LIMIT", 1)[0]
        expected_tail = _norm_ws(direct_order).replace("score desc", "3 desc", 1)
        rpc_tails = re.findall(
            r"order by (.*?) limit p_limit", body_by_name[fn_name]
        )
        assert rpc_tails, f"{fn_name}: no ORDER BY ... LIMIT clause found"
        for tail in rpc_tails:
            assert tail == expected_tail, (
                f"{fn_name} ({entity_type}): ORDER BY tail diverges from direct "
                f"text_statement:\n  rpc:      {tail}\n  expected: {expected_tail}"
            )


def test_16614_record_lexical_rpc_dispatch_parity_and_fail_closed_fallback(
    monkeypatch,
) -> None:
    """Unit coverage: RPC statement building, zero org_id binding, hit_props join,
    42883 migration-skew fallback, and fail-closed refusal on 42501."""
    scope = SimpleNamespace(org_id="org_secret_tenant", graph_id="g_main")

    # 1. Statement building across all 6 served entity types
    for entity_type, fn_name in rl.RPC_FUNCTION_FOR_LABEL.items():
        stmt = rl.rpc_text_statement(
            entity_type, scope, "dhow charter", 10,
            kinds=["fact"], kind_concept_ids=["cpt_1"],
            keep_numeric=True, expansion_terms=["sail"],
        )
        assert stmt is not None
        sql, params = stmt
        assert f"public.{fn_name}(" in sql
        # Invariant 2: org_id MUST NOT appear in RPC call arguments
        assert scope.org_id not in params, (
            f"{entity_type}: org_id leaked into RPC parameters: {params}"
        )
        assert params[0] == scope.graph_id
        assert params[1] == "dhow charter"
        assert "sail" in params[2]
        assert params[3] == 10
        if entity_type == "source":
            assert params[4] is False
        elif entity_type == "document":
            assert params[4] is True

        # With include_hit_props=True: joins bounded RPC hit set by PK under RLS
        hp_stmt = rl.rpc_text_statement(
            entity_type, scope, "dhow charter", 10, include_hit_props=True,
        )
        assert hp_stmt is not None
        hp_sql, hp_params = hp_stmt
        table = rl.LABEL_SERVED[entity_type][0]
        assert f"JOIN public.{table} AS t ON t.org_id = %s AND t.graph_id = %s AND t.node_key = r.node_key" in hp_sql
        assert "ORDER BY r.ord" in hp_sql
        assert hp_params[-2:] == (scope.org_id, scope.graph_id)
        assert scope.org_id not in hp_params[:-2]

    # Point excluded_statuses=() opts into terminal/history rows (all flags False/None)
    hist_stmt = rl.rpc_text_statement(
        "point", scope, "dhow", 5, excluded_statuses=(),
    )
    assert hist_stmt is not None
    assert hist_stmt[1][4:7] == (None, False, False)

    # 2. text_search happy path, 42883 migration-skew fallback, and 42501 fail-closed
    class _PgError(Exception):
        def __init__(self, msg: str, pgcode: str):
            super().__init__(msg)
            self.pgcode = pgcode

    class _FakeCursor:
        def __init__(self, behavior):
            self._behavior = behavior
            self.executed: list[tuple[str, tuple]] = []
            self._rows: list = []

        def execute(self, sql, params=()):
            self.executed.append((sql, params))
            self._rows = self._behavior(sql, params)

        def fetchall(self):
            return list(self._rows)

    class _FakeConn:
        def __init__(self, behavior):
            self.cursor_obj = _FakeCursor(behavior)
            self.rollbacks = 0
            self.closed = False

        def rollback(self):
            self.rollbacks += 1

        def close(self):
            self.closed = True

    from tortoise import record_projection, record_serve

    # 2a. Happy path uses RPC directly
    happy_conn = _FakeConn(lambda sql, params: [("p1", 0.75)] if "record_lexical_search_point" in sql else [])
    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: happy_conn)
    monkeypatch.setattr(record_projection, "scope_connection", lambda conn, org_id: conn.cursor_obj)
    assert rl.text_search(scope, "point", "dhow charter", 5) == [("p1", 0.75)]
    exact, expanded = happy_conn.cursor_obj.executed
    assert "record_lexical_search_point" in exact[0]
    assert expanded[0] == exact[0]
    assert exact[1][2] is None
    assert set(expanded[1][2]) == {"dhow", "charter"}
    assert happy_conn.rollbacks == 0

    # 2b. Invariant 5: 42883 UndefinedFunction on our RPC rolls back, re-scopes, and falls back
    scope_calls: list[str] = []

    def _skew_behavior(sql, params):
        if "record_lexical_search_point" in sql:
            raise _PgError(
                "function public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[]) does not exist",
                "42883",
            )
        return [("p_fallback", 0.5)]

    skew_conn = _FakeConn(_skew_behavior)
    skew_opens: list[dict] = []

    def _skew_open(*a, **k):
        skew_opens.append(k)
        return skew_conn

    monkeypatch.setattr(record_serve, "open_record", _skew_open)

    def _rec_scope(conn, org_id):
        scope_calls.append(org_id)
        return conn.cursor_obj

    monkeypatch.setattr(record_projection, "scope_connection", _rec_scope)
    assert rl.text_search(scope, "point", "dhow charter", 5) == [("p_fallback", 0.5)]
    assert skew_conn.rollbacks == 1
    assert scope_calls == [scope.org_id, scope.org_id]
    # The fallback re-opens through open_record so the rolled-back transaction's
    # statement_timeout / REPEATABLE READ settings are restored, not reused bare.
    assert len(skew_opens) == 2
    assert len(skew_conn.cursor_obj.executed) == 2
    assert "record_lexical_search_point" in skew_conn.cursor_obj.executed[0][0]
    assert "FROM public.point AS t" in skew_conn.cursor_obj.executed[1][0]

    # 2c. Fail-closed: 42501 (missing GUC or missing EXECUTE grant) MUST NOT fall back
    def _refused_behavior(sql, params):
        raise _PgError("record_lexical_search_point: app.current_org_id is required", "42501")

    refused_conn = _FakeConn(_refused_behavior)
    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: refused_conn)
    monkeypatch.setattr(record_projection, "scope_connection", lambda conn, org_id: conn.cursor_obj)
    with pytest.raises(rl.RecordTextError):
        rl.text_search(scope, "point", "dhow charter", 5)
    assert refused_conn.rollbacks == 0
    assert len(refused_conn.cursor_obj.executed) == 1

    # 2d. Unrelated 42883 (not naming record_lexical_search_) MUST NOT fall back
    def _other_42883(sql, params):
        raise _PgError("operator does not exist: text = integer", "42883")

    other_conn = _FakeConn(_other_42883)
    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: other_conn)
    monkeypatch.setattr(record_projection, "scope_connection", lambda conn, org_id: conn.cursor_obj)
    with pytest.raises(rl.RecordTextError):
        rl.text_search(scope, "point", "dhow charter", 5)
    assert other_conn.rollbacks == 0
    assert len(other_conn.cursor_obj.executed) == 1


@pytest.mark.skipif(
    not os.environ.get("TEST_RECORD_DB_URI"),
    reason="TEST_RECORD_DB_URI not set — live Postgres 16 RLS GIN test requires a Postgres instance",
)
def test_16614_live_pg16_gin_index_restored_under_rls_and_tenant_isolated() -> None:
    """Live Postgres proof under tortoise_record_app (NOBYPASSRLS):
    - All 5 RPCs carry prosecdef=true, search_path=pg_catalog, public, and strict ACLs.
    - RPC uses point_text_fts_15708 under tortoise_record_app across repeated calls.
    - Exact result/score parity with direct SQL for the live-seeded `point` leg
      (the static audit above covers all five RPC GIN expressions).
    - Cross-tenant isolation holds (org1 cannot see org2 even with org2's graph_id).
    - Missing or empty app.current_org_id fails closed with ERRCODE 42501.
    """
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
    )

    owner_dsn = os.environ["TEST_RECORD_DB_URI"]
    owner_conn = psycopg2.connect(owner_dsn)
    owner_conn.autocommit = True
    try:
        _ensure_record_schema(owner_conn)
        app_dsn = _app_role_dsn(owner_dsn)
        cur = owner_conn.cursor()

        # 1. Verify catalog security posture and ACLs for all 5 RPCs
        for fn_name in _EXPECTED_RPCS:
            cur.execute(
                """
                SELECT p.oid::regprocedure::text, p.prosecdef, p.proconfig
                FROM pg_catalog.pg_proc p
                JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public' AND p.proname = %s
                """,
                (fn_name,),
            )
            rows = cur.fetchall()
            assert len(rows) == 1, f"Expected 1 overload for {fn_name}, got {rows}"
            sig, prosecdef, proconfig = rows[0]
            assert prosecdef is True, f"{sig}: must be SECURITY DEFINER"
            cfg = set(proconfig or ())
            assert "search_path=pg_catalog, public" in cfg, f"{sig}: bad proconfig {cfg}"
            assert "plan_cache_mode=force_custom_plan" in cfg, f"{sig}: missing force_custom_plan {cfg}"
            cur.execute(
                """
                SELECT
                    has_function_privilege('public', %s, 'EXECUTE'),
                    has_function_privilege('anon', %s, 'EXECUTE'),
                    has_function_privilege('authenticated', %s, 'EXECUTE'),
                    has_function_privilege('tortoise_record_app', %s, 'EXECUTE')
                """,
                (sig, sig, sig, sig),
            )
            assert cur.fetchone() == (False, False, False, True), f"{sig}: unexpected ACLs"

        # 2. Seed two isolated tenants with enough point rows to make GIN strictly win
        tag = uuid.uuid4().hex[:8]
        org1, g1 = f"org1_{tag}", f"g1_{tag}"
        org2, g2 = f"org2_{tag}", f"g2_{tag}"
        needle = f"nungwidhow{tag}"
        cur.execute(
            "INSERT INTO public.organizations (id, name, graph_name) VALUES "
            "(%s, %s, %s), (%s, %s, %s)",
            (org1, org1, g1, org2, org2, g2),
        )
        cur.execute(
            "INSERT INTO public.graphs (id, org_id, name, namespace) VALUES "
            "(%s, %s, %s, %s), (%s, %s, %s, %s)",
            (g1, org1, g1, f"org_{org1}_{g1}", g2, org2, g2, f"org_{org2}_{g2}"),
        )
        try:
            cur.execute(
                """
                INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
                SELECT %s, %s, 'Point', 'f1_' || g FROM generate_series(1, 2000) g
                UNION ALL SELECT %s, %s, 'Point', 'p_needle_1'
                UNION ALL SELECT %s, %s, 'Point', 'p_needle_2'
                """,
                (org1, g1, org1, g1, org2, g2),
            )
            cur.execute(
                """
                INSERT INTO public.point (org_id, graph_id, node_key, id, content, search_keys, quote, point_kind, status, created_at, updated_at, props)
                SELECT %s, %s, 'f1_' || g, 'f1_' || g,
                       'routine filler point ' || g || ' sector alpha',
                       'filler', '', 'fact', 'live', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '{}'::jsonb
                FROM generate_series(1, 2000) g
                UNION ALL
                SELECT %s, %s, 'p_needle_1', 'p_needle_1',
                       'the zanzibari vessel ' || %s || ' departs at dawn',
                       'dhow', 'quoted text', 'fact', 'live', '2026-12-05T00:00:00Z', '2026-12-06T00:00:00Z', '{}'::jsonb
                UNION ALL
                SELECT %s, %s, 'p_needle_2', 'p_needle_2',
                       'secret org2 vessel ' || %s || ' departs at dawn',
                       'dhow', '', 'fact', 'live', '2026-12-05T00:00:00Z', '2026-12-06T00:00:00Z', '{}'::jsonb
                """,
                (org1, g1, org1, g1, needle, org2, g2, needle),
            )
            cur.execute("ANALYZE public.point")

            scope1 = SimpleNamespace(org_id=org1, graph_id=g1)
            scope2 = SimpleNamespace(org_id=org2, graph_id=g2)
            query = f"vessel {needle} departs"

            app_conn = psycopg2.connect(app_dsn)
            try:
                def _flush_and_scans(idx: str) -> int:
                    fc = app_conn.cursor()
                    fc.execute("SELECT pg_stat_force_next_flush()")
                    app_conn.commit()
                    fc.close()
                    cur.execute("SELECT pg_stat_clear_snapshot()")
                    cur.execute("SELECT pg_stat_get_numscans(%s::regclass)", (f"public.{idx}",))
                    return int(cur.fetchone()[0])

                # 3. Verify point_text_fts_15708 IS scanned under tortoise_record_app across 7 calls
                rpc_sql, rpc_params = rl.rpc_text_statement("point", scope1, query, 10)
                before_scans = _flush_and_scans("point_text_fts_15708")
                rpc_rows = []
                for _ in range(7):
                    app_cur = rp.scope_connection(app_conn, org1)
                    app_cur.execute(rpc_sql, rpc_params)
                    rpc_rows = app_cur.fetchall()
                    app_conn.commit()
                after_scans = _flush_and_scans("point_text_fts_15708")
                assert after_scans - before_scans >= 7, (
                    f"Expected point_text_fts_15708 to be scanned on all 7 RPC calls "
                    f"(got delta {after_scans - before_scans})"
                )

                # Parity with direct text_statement
                dir_sql, dir_params = rl.text_statement("point", scope1, query, 10)
                app_cur = rp.scope_connection(app_conn, org1)
                app_cur.execute(dir_sql, dir_params)
                dir_rows = app_cur.fetchall()
                app_conn.commit()
                assert len(rpc_rows) == len(dir_rows) == 1
                assert rpc_rows[0][0] == dir_rows[0][0] == "p_needle_1"
                assert abs(float(rpc_rows[0][1]) - float(dir_rows[0][1])) < 1e-6

                # A scoped search on a Record-only schema returns no hits
                # even when the same search without scope has a match.
                app_cur = rp.scope_connection(app_conn, org1)
                app_cur.execute(rpc_sql, (*rpc_params[:-2], [f"space_{tag}"], g1))
                assert app_cur.fetchall() == []
                app_conn.commit()

                # 4. Cross-tenant isolation via text_search
                hit_props: dict[str, dict] = {}
                assert [k for k, _ in rl.text_search(scope1, "point", query, 10, record_dsn=app_dsn, hit_props=hit_props)] == ["p_needle_1"]
                assert hit_props["p_needle_1"]["quote"] == "quoted text"
                assert [k for k, _ in rl.text_search(scope2, "point", query, 10, record_dsn=app_dsn)] == ["p_needle_2"]
                # org1 GUC passing org2's graph_id must return zero rows
                cross_scope = SimpleNamespace(org_id=org1, graph_id=g2)
                assert rl.text_search(cross_scope, "point", query, 10, record_dsn=app_dsn) == []

                # 5. Fail-closed when app.current_org_id is unset or empty
                for setup_sql in (
                    "RESET app.current_org_id",
                    "SELECT set_config('app.current_org_id', '', true)",
                ):
                    cu = app_conn.cursor()
                    cu.execute(setup_sql)
                    with pytest.raises(psycopg2.Error) as exc_info:
                        cu.execute(
                            "SELECT * FROM public.record_lexical_search_point(%s, %s, %s, 10)",
                            (g1, query, [needle]),
                        )
                    assert exc_info.value.pgcode == "42501"
                    app_conn.rollback()
                    cu.close()
            finally:
                app_conn.close()
        finally:
            # Delete children before parents: `graphs.org_id` references
            # `organizations(id)` with no ON DELETE CASCADE.
            for table in ("point", "node_identity"):
                cur.execute(
                    f"DELETE FROM public.{table} WHERE org_id IN (%s, %s)",
                    (org1, org2),
                )
            cur.execute("DELETE FROM public.graphs WHERE id IN (%s, %s)", (g1, g2))
            cur.execute("DELETE FROM public.organizations WHERE id IN (%s, %s)", (org1, org2))
    finally:
        owner_conn.close()
