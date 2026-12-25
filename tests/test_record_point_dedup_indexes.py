"""#17371 — Bounded point-dedup lookup indexes + hardened SECURITY DEFINER RPC.

Covers:
1. Migration `20261225020000_record_point_dedup_indexes.sql` is registered in
   `record_projection.RECORD_MIGRATIONS`, creates two bounded
   `pg_catalog.md5(...)` partial B-tree indexes (`idx_point_dedup_key_md5` and
   `idx_point_dedup_content_md5`) matching the exact non-operator predicate,
   and defines hardened `record_point_dedup_hit` satisfying all five #16656
   security invariants with exact equality rechecks on both arms.
2. `tortoise/sdk.py` routes `_resolve_record_dedup_hit` through
   `public.record_point_dedup_hit` without passing `org_id`, passes
   `p_content=None` when `key_only=True`, uses SAVEPOINT only when
   `autocommit=False`, falls back ONLY on outer SQLSTATE `42883` naming
   `record_point_dedup_hit`, and fails closed on `42501`, inner PL/pgSQL
   `42883`, and unrelated `42883`.
3. Live PostgreSQL 16 proof (when `TEST_RECORD_DB_URI` is set): catalog posture,
   ACLs, >2,704-byte key/content without `54000`, ASCII trim parity vs NBSP
   preservation, operator and non-string-key exclusion, cross-tenant/graph
   isolation, `42501` without GUC, and zero Seq Scans on `public.point` across
   repeated lookups under `tortoise_record_app`.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import uuid
from pathlib import Path

import pytest

from tortoise import record_projection as rp
from tortoise.sdk import _KEY_INDEX_TRIM_SET, TortoiseSDK

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATION_NAME = "20261225020000_record_point_dedup_indexes.sql"
MIGRATION_PATH = REPO_ROOT / "supabase" / "migrations" / MIGRATION_NAME

_EXPECTED_INDEXES = (
    "idx_point_dedup_key_md5",
    "idx_point_dedup_content_md5",
)


def _strip_sql_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _incompressible_text(seed: str, length: int = 3500) -> str:
    """Build a deterministic pseudo-random lowercase ASCII string >2,704 bytes."""
    chunks: list[str] = []
    counter = 0
    total = 0
    while total < length:
        digest = hashlib.sha256(f"{seed}:{counter}".encode()).hexdigest()
        chunks.append(digest)
        total += len(digest)
        counter += 1
    return "".join(chunks)[:length]


def test_17371_migration_indexes_and_five_security_invariants() -> None:
    assert MIGRATION_NAME in rp.RECORD_MIGRATIONS
    sql = _strip_sql_comments(MIGRATION_PATH.read_text(encoding="utf-8"))
    assert "pg_temp" not in sql.lower()

    assert re.search(
        r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+idx_point_dedup_key_md5\s+"
        r"ON\s+public\.point\s*\(\s*org_id\s*,\s*graph_id\s*,\s*point_kind\s*,\s*"
        r"pg_catalog\.md5\(pg_catalog\.btrim\(props\s*->>\s*'key'\s*,\s*E' \\t\\n\\x0b\\f\\r'\)\)\s*\)\s+"
        r"WHERE\s+pg_catalog\.jsonb_typeof\(props\s*->\s*'key'\)\s*=\s*'string'\s+"
        r"AND\s+\(is_operator\s+IS\s+NULL\s+OR\s+is_operator\s*=\s*false\)\s+"
        r"AND\s+\(op_type\s+IS\s+NULL\s+OR\s+is_operator\s*=\s*false\)\s*;",
        sql,
        re.S | re.I,
    )
    assert re.search(
        r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+idx_point_dedup_content_md5\s+"
        r"ON\s+public\.point\s*\(\s*org_id\s*,\s*graph_id\s*,\s*point_kind\s*,\s*"
        r"pg_catalog\.md5\(content\)\s*\)\s+"
        r"WHERE\s+content\s+IS\s+NOT\s+NULL\s+"
        r"AND\s+\(is_operator\s+IS\s+NULL\s+OR\s+is_operator\s*=\s*false\)\s+"
        r"AND\s+\(op_type\s+IS\s+NULL\s+OR\s+is_operator\s*=\s*false\)\s*;",
        sql,
        re.S | re.I,
    )

    m = re.search(
        r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+public\.record_point_dedup_hit\s*\((.*?)\)\s*"
        r"RETURNS\s+TABLE\((.*?)\)(.*?)AS\s*\$\$(.*?)\$\$\s*;",
        sql,
        re.S | re.I,
    )
    assert m is not None
    param_list, _returns_cols, attrs, body = m.groups()
    attrs_norm = _norm_ws(attrs)
    assert "security definer" in attrs_norm
    assert "stable" in attrs_norm
    assert "set search_path = pg_catalog, public" in attrs_norm
    assert "set plan_cache_mode = force_custom_plan" in attrs_norm
    assert "org_id" not in param_list.lower()
    assert not re.search(r"\bexecute\b", body, re.I)

    body_norm = _norm_ws(body)
    tenant_assign = re.search(
        r"(\w+)\s*:=\s*nullif\(pg_catalog\.current_setting\('app\.current_org_id', true\), ''\)",
        body_norm,
    )
    assert tenant_assign is not None
    tenant_var = re.escape(tenant_assign.group(1))
    assert re.search(
        rf"if\s+{tenant_var}\s+is\s+null\s+then\s+raise\s+exception[^;]*errcode\s*=\s*'42501'",
        body_norm,
    )
    assert len(re.findall(rf"\bp\.org_id\s*=\s*{tenant_var}\b", body_norm)) == 2
    assert len(re.findall(r"\bp\.graph_id\s*=\s*p_graph_id\b", body_norm)) == 2
    assert len(re.findall(r"\bp\.point_kind\s*=\s*p_point_kind\b", body_norm)) == 2
    assert "pg_catalog.md5(pg_catalog.btrim(p.props ->> 'key', e' \\t\\n\\x0b\\f\\r')) = pg_catalog.md5(p_key_trimmed)" in body_norm
    assert "pg_catalog.btrim(p.props ->> 'key', e' \\t\\n\\x0b\\f\\r') = p_key_trimmed" in body_norm
    assert "pg_catalog.md5(p.content) = pg_catalog.md5(p_content)" in body_norm
    assert "and p.content = p_content" in body_norm

    assert re.search(
        r"REVOKE\s+ALL\s+ON\s+FUNCTION\s+public\.record_point_dedup_hit\s*\([^)]+\)\s*"
        r"FROM\s+PUBLIC\s*,\s*anon\s*,\s*authenticated\s*;",
        sql,
        re.S | re.I,
    )
    assert re.search(
        r"GRANT\s+EXECUTE\s+ON\s+FUNCTION\s+public\.record_point_dedup_hit\s*\([^)]+\)\s*"
        r"TO\s+tortoise_record_app\s*;",
        sql,
        re.S | re.I,
    )


def test_17371_rpc_dispatch_savepoints_and_fail_closed(monkeypatch) -> None:
    class _Diag:
        def __init__(self, primary: str, context: str | None = None):
            self.message_primary = primary
            self.context = context

    class _PgError(Exception):
        def __init__(self, msg: str, pgcode: str, *, diag=None):
            super().__init__(msg)
            self.pgcode = pgcode
            self.diag = diag

    class _Conn:
        def __init__(self, autocommit: bool = False):
            self.autocommit = autocommit

    class _Cur:
        def __init__(self, handler, conn=None):
            self._handler = handler
            self.connection = conn
            self.executed: list[tuple[str, tuple | None]] = []
            self._row: tuple | None = None
            self.tx_aborted = False
            self.savepoints: list[str] = []

        def execute(self, sql, params=None):
            self.executed.append((sql, tuple(params) if params is not None else None))
            s = sql.strip()
            if s.startswith("SAVEPOINT "):
                assert not self.tx_aborted
                self.savepoints.append(s.split()[1])
                self._row = None
                return
            if s.startswith("ROLLBACK TO SAVEPOINT "):
                self.tx_aborted = False
                self._row = None
                return
            if s.startswith("RELEASE SAVEPOINT "):
                self.savepoints.remove(s.split()[2])
                self._row = None
                return
            assert not self.tx_aborted
            try:
                self._row = self._handler(sql, params)
            except Exception:
                if self.connection is not None and not self.connection.autocommit:
                    self.tx_aborted = True
                raise

        def fetchone(self):
            return self._row

    def _make_sdk(cur: _Cur, conn: _Conn) -> TortoiseSDK:
        @contextlib.contextmanager
        def _scoped(_org_id):
            yield conn, cur

        sdk = object.__new__(TortoiseSDK)
        sdk._pg_record_scope = lambda: ("org-secret", "g-1")
        sdk._scoped_pg_record = _scoped
        return sdk

    monkeypatch.setattr(
        "tortoise.record_serve.read_node",
        lambda _conn, **kw: {"id": kw["key"], "content": "pg"},
    )

    # 1a. Happy path with autocommit=False uses SAVEPOINT -> SELECT -> RELEASE, no org_id param.
    conn_tx = _Conn(autocommit=False)
    cur_tx = _Cur(lambda _sql, _p: ("pt-1",), conn=conn_tx)
    hit = _make_sdk(cur_tx, conn_tx)._resolve_record_dedup_hit(
        "hello", pointKind="statement", key="  k1  ", key_only=False,
    )
    assert hit == ("pt-1", {"id": "pt-1", "content": "pg"})
    assert [s.split()[0] for s, _ in cur_tx.executed] == ["SAVEPOINT", "SELECT", "RELEASE"]
    assert cur_tx.executed[0][0] == "SAVEPOINT tortoise_point_dedup_rpc"
    assert cur_tx.executed[2][0] == "RELEASE SAVEPOINT tortoise_point_dedup_rpc"
    assert "public.record_point_dedup_hit(%s, %s, %s, %s, %s)" in cur_tx.executed[1][0]
    assert cur_tx.executed[1][1] == ("g-1", "statement", "hello", "k1", False)
    assert "org-secret" not in cur_tx.executed[1][1]
    assert cur_tx.savepoints == []

    # 1b. key_only=True passes p_content=None; autocommit=True emits no SAVEPOINT.
    conn_auto = _Conn(autocommit=True)
    cur_auto = _Cur(lambda _sql, _p: ("pt-2",), conn=conn_auto)
    hit2 = _make_sdk(cur_auto, conn_auto)._resolve_record_dedup_hit(
        "ignored", pointKind="statement", key="\u00a0nbsp\u00a0", key_only=True,
    )
    assert hit2 == ("pt-2", {"id": "pt-2", "content": "pg"})
    assert len(cur_auto.executed) == 1
    assert cur_auto.executed[0][1] == ("g-1", "statement", None, "\u00a0nbsp\u00a0", True)

    # 2. Outer 42883 naming record_point_dedup_hit falls back in BOTH autocommit modes.
    def _missing_rpc(sql, _params):
        if "record_point_dedup_hit(" in sql:
            raise _PgError(
                "function public.record_point_dedup_hit(text, text, text, text, boolean) does not exist",
                "42883",
                diag=_Diag("function public.record_point_dedup_hit(text, text, text, text, boolean) does not exist"),
            )
        return ("pt-fb",)

    for autocommit in (False, True):
        conn_fb = _Conn(autocommit=autocommit)
        cur_fb = _Cur(_missing_rpc, conn=conn_fb)
        assert _make_sdk(cur_fb, conn_fb)._resolve_record_dedup_hit(
            "hello", pointKind="statement", key="k1", key_only=True,
        ) == ("pt-fb", {"id": "pt-fb", "content": "pg"})
        assert cur_fb.savepoints == []
        assert any("SAVEPOINT" in s for s, _ in cur_fb.executed) is (not autocommit)
        fb_sql, fb_params = cur_fb.executed[-1]
        assert "FROM public.point" in fb_sql
        assert "jsonb_typeof(props->'key') = 'string'" in fb_sql
        assert fb_params[4] == _KEY_INDEX_TRIM_SET

    # 3. 42501, inner PL/pgSQL 42883, prefix collision, and unrelated 42883 ALL fail closed.
    for bad_exc in (
        _PgError("app.current_org_id is required", "42501"),
        _PgError(
            "function public.record_point_dedup_hit(text, text, text, text, boolean) does not exist",
            "42883",
            diag=_Diag(
                "function public.record_point_dedup_hit(text, text, text, text, boolean) does not exist",
                context="PL/pgSQL function record_point_dedup_hit",
            ),
        ),
        _PgError(
            "function public.record_point_dedup_hit(text, text, text, text, boolean) does not exist\nCONTEXT:  PL/pgSQL",
            "42883",
            diag=None,
        ),
        _PgError(
            "function public.old_record_point_dedup_hit(text, text, text, text, boolean) does not exist",
            "42883",
            diag=_Diag("function public.old_record_point_dedup_hit(text, text, text, text, boolean) does not exist"),
        ),
        _PgError(
            "function public.other_fn(text) does not exist",
            "42883",
            diag=_Diag("function public.other_fn(text) does not exist"),
        ),
    ):
        def _bad_rpc(sql, _params, _exc=bad_exc):
            if "record_point_dedup_hit(" in sql:
                raise _exc
            raise AssertionError(f"must fail closed for {_exc!r}")

        conn_bad = _Conn(autocommit=False)
        cur_bad = _Cur(_bad_rpc, conn=conn_bad)
        with pytest.raises(_PgError):
            _make_sdk(cur_bad, conn_bad)._resolve_record_dedup_hit(
                "hello", pointKind="statement", key="k1", key_only=False,
            )
        assert cur_bad.savepoints == []


@pytest.mark.skipif(
    not os.environ.get("TEST_RECORD_DB_URI"),
    reason="TEST_RECORD_DB_URI not set — live Postgres 16 test requires Postgres",
)
def test_17371_live_pg16_bounded_md5_indexes_isolation_and_planner() -> None:
    """Live PostgreSQL 16 verification for #17371 under tortoise_record_app."""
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
        cur = owner_conn.cursor()
        app_dsn = _app_role_dsn(owner_dsn)

        # 1. Catalog security posture, ACLs, and index presence
        cur.execute(
            """
            SELECT p.oid::regprocedure::text, p.prosecdef, p.provolatile, p.proconfig
            FROM pg_catalog.pg_proc p
            JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public' AND p.proname = 'record_point_dedup_hit'
            """,
        )
        rows = cur.fetchall()
        assert len(rows) == 1, f"Expected 1 overload for record_point_dedup_hit, got {rows}"
        sig, prosecdef, provolatile, proconfig = rows[0]
        assert prosecdef is True
        assert provolatile == "s"
        cfg = set(proconfig or ())
        assert "search_path=pg_catalog, public" in cfg
        assert "plan_cache_mode=force_custom_plan" in cfg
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
        assert cur.fetchone() == (False, False, False, True)

        cur.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'point'",
        )
        present_indexes = {r[0] for r in cur.fetchall()}
        assert set(_EXPECTED_INDEXES).issubset(present_indexes)

        tag = uuid.uuid4().hex[:8]
        org1, g1a, g1b = f"org1_{tag}", f"g1a_{tag}", f"g1b_{tag}"
        org2, g2 = f"org2_{tag}", f"g2_{tag}"

        def _seed_pt(
            org: str,
            graph: str,
            pid: str,
            kind: str,
            content: str,
            props: dict,
            *,
            is_operator: bool | None = None,
            op_type: str | None = None,
        ) -> None:
            cur.execute(
                "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                "VALUES (%s, %s, 'Point', %s)",
                (org, graph, pid),
            )
            cur.execute(
                "INSERT INTO public.point "
                "(org_id, graph_id, node_key, id, point_kind, content, is_operator, op_type, props) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)",
                (org, graph, pid, pid, kind, content, is_operator, op_type, json.dumps(props)),
            )

        try:
            cur.execute(
                "INSERT INTO public.organizations (id, name, graph_name) VALUES "
                "(%s, %s, %s), (%s, %s, %s)",
                (org1, org1, g1a, org2, org2, g2),
            )
            cur.execute(
                "INSERT INTO public.graphs (id, org_id, name, namespace) VALUES "
                "(%s, %s, %s, %s), (%s, %s, %s, %s), (%s, %s, %s, %s)",
                (
                    g1a, org1, g1a, f"org_{org1}_{g1a}",
                    g1b, org1, g1b, f"org_{org1}_{g1b}",
                    g2, org2, g2, f"org_{org2}_{g2}",
                ),
            )

            # 2. >2,704-byte incompressible key & content must not raise 54000
            big_key = _incompressible_text(f"k-{tag}", 3500)
            big_content = _incompressible_text(f"c-{tag}", 3500)
            _seed_pt(org1, g1a, f"pt-big-{tag}", "statement", big_content, {"key": big_key})
            for idx_name in _EXPECTED_INDEXES:
                cur.execute(f"DROP INDEX IF EXISTS public.{idx_name}")
            cur.execute(MIGRATION_PATH.read_text(encoding="utf-8"))

            # 3. Edge cases: ASCII trim parity (incl. \x0b vertical tab and literal 'v'), NBSP distinction, operator exclusion, non-string key, isolation
            _seed_pt(org1, g1a, f"pt-tab-{tag}", "statement", "tab content", {"key": "\ttabkey\t"})
            _seed_pt(org1, g1a, f"pt-vtab-{tag}", "statement", "vtab content", {"key": "\vvtkey\v"})
            _seed_pt(org1, g1a, f"pt-litv-{tag}", "statement", "litv content", {"key": "vkeyv"})
            _seed_pt(org1, g1a, f"pt-nbsp-{tag}", "statement", "nbsp content", {"key": "\u00a0nkey\u00a0"})
            _seed_pt(org1, g1a, f"pt-plain-{tag}", "statement", "plain content", {"key": "nkey"})
            _seed_pt(org1, g1a, f"pt-op-{tag}", "statement", "op content", {"key": "opkey"}, is_operator=True)
            _seed_pt(org1, g1a, f"pt-opt-{tag}", "statement", "opt content", {"key": "optkey"}, op_type="SUPPORTS")
            _seed_pt(org1, g1a, f"pt-num-{tag}", "statement", "num content", {"key": 12345})
            _seed_pt(org1, g1b, f"pt-g1b-{tag}", "statement", f"shared-{tag}", {"key": f"shared-k-{tag}"})
            _seed_pt(org2, g2, f"pt-g2-{tag}", "statement", f"shared-{tag}", {"key": f"shared-k-{tag}"})

            # 4. Filler rows so planner strictly prefers the bounded md5 partial B-tree indexes
            cur.execute(
                """
                WITH ids AS (
                    SELECT 'pt_fill_' || %s || '_' || g AS pid, g
                    FROM generate_series(1, 5000) g
                ), ins_ni AS (
                    INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
                    SELECT %s, %s, 'Point', pid FROM ids
                )
                INSERT INTO public.point (org_id, graph_id, node_key, id, point_kind, content, is_operator, props)
                SELECT %s, %s, pid, pid, 'statement',
                       'fill-content-' || g || '-' || repeat('x', 80),
                       false,
                       jsonb_build_object('key', 'fill-key-' || g)
                FROM ids
                """,
                (tag, org1, g1a, org1, g1a),
            )
            cur.execute("ANALYZE public.point")

            app_conn = psycopg2.connect(app_dsn)
            try:
                # 4a. Unset / empty tenant GUC fails closed with 42501
                for setting in (None, ""):
                    c = app_conn.cursor()
                    if setting is not None:
                        c.execute("SELECT set_config('app.current_org_id', %s, true)", (setting,))
                    with pytest.raises(psycopg2.Error) as exc_info:
                        c.execute(
                            "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                            (g1a, "statement", "x", "x", False),
                        )
                    assert exc_info.value.pgcode == "42501"
                    app_conn.rollback()

                ac = rp.scope_connection(app_conn, org1)
                # Oversized key & content exact match + mismatch
                ac.execute(
                    "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                    (g1a, "statement", None, big_key, True),
                )
                assert [r[0] for r in ac.fetchall()] == [f"pt-big-{tag}"]
                ac.execute(
                    "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                    (g1a, "statement", big_content, None, False),
                )
                assert [r[0] for r in ac.fetchall()] == [f"pt-big-{tag}"]
                ac.execute(
                    "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                    (g1a, "statement", big_content[:-1] + ("0" if big_content[-1] != "0" else "1"), None, False),
                )
                assert ac.fetchall() == []

                # Trim parity (incl. \x0b and literal 'v') vs NBSP distinction
                ac.execute(
                    "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                    (g1a, "statement", None, "tabkey", True),
                )
                assert [r[0] for r in ac.fetchall()] == [f"pt-tab-{tag}"]
                ac.execute(
                    "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                    (g1a, "statement", None, "vtkey", True),
                )
                assert [r[0] for r in ac.fetchall()] == [f"pt-vtab-{tag}"]
                ac.execute(
                    "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                    (g1a, "statement", None, "vkeyv", True),
                )
                assert [r[0] for r in ac.fetchall()] == [f"pt-litv-{tag}"]
                ac.execute(
                    "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                    (g1a, "statement", None, "key", True),
                )
                assert ac.fetchall() == []
                ac.execute(
                    "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                    (g1a, "statement", None, "\u00a0nkey\u00a0", True),
                )
                assert [r[0] for r in ac.fetchall()] == [f"pt-nbsp-{tag}"]
                ac.execute(
                    "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                    (g1a, "statement", None, "nkey", True),
                )
                assert [r[0] for r in ac.fetchall()] == [f"pt-plain-{tag}"]

                # Operator / non-string-key / cross-tenant / cross-graph exclusion
                for miss_c, miss_k, miss_ko in (
                    ("op content", "opkey", False),
                    ("opt content", "optkey", False),
                    ("no match", "12345", True),
                    (f"shared-{tag}", f"shared-k-{tag}", False),
                ):
                    ac.execute(
                        "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                        (g1a, "statement", miss_c, miss_k, miss_ko),
                    )
                    assert ac.fetchall() == []
                ac.execute(
                    "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                    (g2, "statement", f"shared-{tag}", f"shared-k-{tag}", False),
                )
                assert ac.fetchall() == []
                app_conn.commit()

                # 4b. Planner proof under tortoise_record_app across 7 repeated calls per arm
                def _flush_stats() -> tuple[dict[str, int], int]:
                    fc = app_conn.cursor()
                    fc.execute("SELECT pg_stat_force_next_flush()")
                    app_conn.commit()
                    fc.close()
                    cur.execute("SELECT pg_stat_clear_snapshot()")
                    idx_counts: dict[str, int] = {}
                    for idx in _EXPECTED_INDEXES:
                        cur.execute("SELECT pg_stat_get_numscans(%s::regclass)", (f"public.{idx}",))
                        idx_counts[idx] = int(cur.fetchone()[0])
                    cur.execute("SELECT pg_stat_get_numscans(%s::regclass)", ("public.point",))
                    return idx_counts, int(cur.fetchone()[0])

                before_idx, before_tbl = _flush_stats()
                for _ in range(7):
                    ac = rp.scope_connection(app_conn, org1)
                    ac.execute(
                        "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                        (g1a, "statement", None, "tabkey", True),
                    )
                    ac.fetchall()
                    ac.execute(
                        "SELECT node_key FROM public.record_point_dedup_hit(%s, %s, %s, %s, %s)",
                        (g1a, "statement", "plain content", None, False),
                    )
                    ac.fetchall()
                    app_conn.commit()
                after_idx, after_tbl = _flush_stats()

                assert after_tbl - before_tbl == 0, (
                    f"Expected ZERO Seq Scans on public.point (got delta {after_tbl - before_tbl})"
                )
                for idx in _EXPECTED_INDEXES:
                    delta = after_idx[idx] - before_idx[idx]
                    assert delta >= 7, (
                        f"Expected index {idx} to be scanned >=7 times across 7 calls (got delta {delta})"
                    )
            finally:
                app_conn.close()
        finally:
            cur.execute("BEGIN")
            cur.execute("SELECT set_config('app.record_journal_purge', 'on', true)")
            cur.execute("DELETE FROM public.point WHERE org_id IN (%s, %s)", (org1, org2))
            cur.execute("DELETE FROM public.node_identity WHERE org_id IN (%s, %s)", (org1, org2))
            cur.execute("DELETE FROM public.graphs WHERE org_id IN (%s, %s)", (org1, org2))
            cur.execute("DELETE FROM public.organizations WHERE id IN (%s, %s)", (org1, org2))
            cur.execute("COMMIT")
    finally:
        owner_conn.close()
