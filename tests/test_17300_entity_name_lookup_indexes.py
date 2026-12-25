"""#17300 — Bounded entity-name lookup indexes + hardened SECURITY DEFINER RPCs.

Covers:
1. Migration `20261224030000_record_entity_name_lookup_indexes.sql` is
   registered in `record_projection.RECORD_MIGRATIONS`, creates three bounded
   `pg_catalog.md5(...)` partial B-tree indexes (preventing PostgreSQL 54000 on
   >2,704-byte caller-supplied `canonical_name`), and defines symmetrical
   hardened `record_object_ids_by_name` and `record_subject_ids_by_name` RPCs
   satisfying all five #16656 security invariants with operand-pinned tenant and
   graph predicates on every `UNION ALL` arm.
2. `tortoise/sdk.py` routes both `Object` and `Subject` lookups through their
   respective RPC without passing `org_id`, uses SAVEPOINT only when
   `autocommit=False`, passes `folded or None`, falls back ONLY on outer
   SQLSTATE `42883` naming the RPC (`does not exist`, no context), and fails
   closed on `42501`, inner PL/pgSQL `42883`, and unrelated `42883`.
3. Live PostgreSQL 16 proof (when `TEST_RECORD_DB_URI` is set): catalog posture,
   ACLs, oversized 3,500-byte `canonical_name` migration + `replay()` without
   `54000`, legacy JSON-only Object compatibility, cross-tenant and cross-graph
   isolation across every arm, `42501` on missing/empty GUC, and zero Seq Scans
   across 7 repeated calls per lookup arm under `tortoise_record_app`.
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
from tortoise.sdk import TortoiseSDK

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATION_NAME = "20261224030000_record_entity_name_lookup_indexes.sql"
MIGRATION_PATH = REPO_ROOT / "supabase" / "migrations" / MIGRATION_NAME

_EXPECTED_NEW_INDEXES = (
    "idx_object_canonical_name_md5",
    "idx_object_props_canonical_name_md5",
    "idx_subject_props_canonical_name_md5",
)
_ALL_LOOKUP_INDEXES = (
    "idx_object_name",
    "idx_object_canonical_name_md5",
    "idx_object_props_canonical_name_md5",
    "idx_subject_name",
    "idx_subject_props_canonical_name_md5",
)
_RPC_SPECS = (
    ("Object", "record_object_ids_by_name", "public.object", "o", 3),
    ("Subject", "record_subject_ids_by_name", "public.subject", "s", 2),
)


def _strip_sql_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _incompressible_name(seed: str, length: int = 3500) -> str:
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


def test_17300_migration_indexes_and_five_security_invariants() -> None:
    assert MIGRATION_NAME in rp.RECORD_MIGRATIONS
    sql = _strip_sql_comments(MIGRATION_PATH.read_text(encoding="utf-8"))
    assert "pg_temp" not in sql.lower()

    assert re.search(
        r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+idx_object_canonical_name_md5\s+"
        r"ON\s+public\.object\s*\(\s*org_id\s*,\s*graph_id\s*,\s*pg_catalog\.md5\(canonical_name\)\s*\)\s+"
        r"WHERE\s+canonical_name\s+IS\s+NOT\s+NULL\s*;",
        sql,
        re.S | re.I,
    )
    assert re.search(
        r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+idx_object_props_canonical_name_md5\s+"
        r"ON\s+public\.object\s*\(\s*org_id\s*,\s*graph_id\s*,\s*pg_catalog\.md5\(props\s*->>\s*'canonical_name'\)\s*\)\s+"
        r"WHERE\s+\(props\s*->>\s*'canonical_name'\)\s+IS\s+NOT\s+NULL\s*;",
        sql,
        re.S | re.I,
    )
    assert re.search(
        r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+idx_subject_props_canonical_name_md5\s+"
        r"ON\s+public\.subject\s*\(\s*org_id\s*,\s*graph_id\s*,\s*pg_catalog\.md5\(props\s*->>\s*'canonical_name'\)\s*\)\s+"
        r"WHERE\s+\(props\s*->>\s*'canonical_name'\)\s+IS\s+NOT\s+NULL\s*;",
        sql,
        re.S | re.I,
    )

    fn_blocks = {
        m.group(1).lower(): m.groups()[1:]
        for m in re.finditer(
            r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+public\.(\w+)\s*\((.*?)\)\s*"
            r"RETURNS\s+TABLE\((.*?)\)(.*?)AS\s*\$\$(.*?)\$\$\s*;",
            sql,
            re.S | re.I,
        )
    }
    assert set(fn_blocks) == {"record_object_ids_by_name", "record_subject_ids_by_name"}

    for _label, rpc_name, table_name, alias, expected_arms in _RPC_SPECS:
        param_list, _returns_cols, attrs, body = fn_blocks[rpc_name]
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
        assert tenant_assign is not None, f"{rpc_name}: missing tenant GUC read"
        tenant_var = re.escape(tenant_assign.group(1))
        assert re.search(
            rf"if\s+{tenant_var}\s+is\s+null\s+then\s+raise\s+exception[^;]*errcode\s*=\s*'42501'",
            body_norm,
        ), f"{rpc_name}: missing fail-closed 42501 check on {tenant_var}"

        # Split UNION ALL arms inside the subquery and pin EXACT operand equality
        # on every arm so tautologies like `s.org_id = s.org_id` or
        # `s.graph_id = s.graph_id` cannot pass.
        from_match = re.search(r"from\s*\((.*)\)\s*as\s*u\b", body_norm, re.S)
        assert from_match is not None, f"{rpc_name}: missing UNION ALL subquery"
        arms = [arm.strip() for arm in from_match.group(1).split("union all")]
        assert len(arms) == expected_arms, f"{rpc_name}: expected {expected_arms} arms, got {len(arms)}"
        for i, arm in enumerate(arms):
            assert f"from {table_name} as {alias}" in arm, f"{rpc_name} arm {i}: wrong table/alias"
            assert re.search(rf"\b{alias}\.org_id\s*=\s*{tenant_var}\b", arm), (
                f"{rpc_name} arm {i}: missing exact {alias}.org_id = {tenant_var}"
            )
            assert re.search(rf"\b{alias}\.graph_id\s*=\s*p_graph_id\b", arm), (
                f"{rpc_name} arm {i}: missing exact {alias}.graph_id = p_graph_id"
            )
            if i == 0:
                assert re.search(rf"\b{alias}\.name\s*=\s*p_name\b", arm), (
                    f"{rpc_name} arm 0: missing exact {alias}.name = p_name"
                )
            else:
                assert "pg_catalog.md5(" in arm and "= pg_catalog.md5(p_folded)" in arm, (
                    f"{rpc_name} arm {i}: missing md5 index predicate"
                )
                assert re.search(r"=\s*p_folded\b", arm), (
                    f"{rpc_name} arm {i}: missing exact equality recheck = p_folded"
                )

        assert re.search(
            rf"REVOKE\s+ALL\s+ON\s+FUNCTION\s+public\.{rpc_name}\s*\([^)]+\)\s*"
            r"FROM\s+PUBLIC\s*,\s*anon\s*,\s*authenticated\s*;",
            sql,
            re.S | re.I,
        )
        assert re.search(
            rf"GRANT\s+EXECUTE\s+ON\s+FUNCTION\s+public\.{rpc_name}\s*\([^)]+\)\s*"
            r"TO\s+tortoise_record_app\s*;",
            sql,
            re.S | re.I,
        )


@pytest.mark.parametrize(("label", "rpc_name", "table_name", "_alias", "_arms"), _RPC_SPECS)
def test_17300_rpc_dispatch_savepoints_folded_and_fail_closed(
    monkeypatch,
    label: str,
    rpc_name: str,
    table_name: str,
    _alias: str,
    _arms: int,
) -> None:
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
            self._rows: list[tuple] = []
            self.tx_aborted = False
            self.savepoints: list[str] = []

        def execute(self, sql, params=None):
            self.executed.append((sql, tuple(params) if params is not None else None))
            s = sql.strip()
            if s.startswith("SAVEPOINT "):
                assert not self.tx_aborted
                self.savepoints.append(s.split()[1])
                self._rows = []
                return
            if s.startswith("ROLLBACK TO SAVEPOINT "):
                self.tx_aborted = False
                self._rows = []
                return
            if s.startswith("RELEASE SAVEPOINT "):
                self.savepoints.remove(s.split()[2])
                self._rows = []
                return
            assert not self.tx_aborted
            try:
                self._rows = self._handler(sql, params)
            except Exception:
                if self.connection is not None and not self.connection.autocommit:
                    self.tx_aborted = True
                raise

        def fetchall(self):
            return list(self._rows)

    def _make_sdk(cur: _Cur, conn: _Conn) -> TortoiseSDK:
        @contextlib.contextmanager
        def _scoped(_org_id):
            yield conn, cur

        sdk = object.__new__(TortoiseSDK)
        sdk._pg_record_scope = lambda: ("org-secret", "g-1")
        sdk._scoped_pg_record = _scoped
        return sdk

    entity_name = "Acme Corp" if label == "Object" else "Alice"
    folded_name = "acme corp" if label == "Object" else "alice"
    entity_id = "obj-1" if label == "Object" else "subj-1"
    expected_sp = f"tortoise_{label.lower()}_name_rpc"

    # 1a. Happy path with autocommit=False uses SAVEPOINT -> SELECT -> RELEASE
    #     and passes (graph_id, name, folded) without org_id.
    conn_tx = _Conn(autocommit=False)
    cur_tx = _Cur(lambda _sql, _p: [(entity_id, entity_name, {})], conn=conn_tx)
    assert _make_sdk(cur_tx, conn_tx)._lookup_entity_ids_by_name_in_record(label, entity_name) == [entity_id]
    assert [s.split()[0] for s, _ in cur_tx.executed] == ["SAVEPOINT", "SELECT", "RELEASE"]
    assert cur_tx.executed[0][0] == f"SAVEPOINT {expected_sp}"
    assert cur_tx.executed[2][0] == f"RELEASE SAVEPOINT {expected_sp}"
    assert f"public.{rpc_name}(%s, %s, %s)" in cur_tx.executed[1][0]
    assert cur_tx.executed[1][1] == ("g-1", entity_name, folded_name)
    assert "org-secret" not in cur_tx.executed[1][1]
    assert cur_tx.savepoints == []

    # 1b. Happy path with autocommit=True emits ZERO SAVEPOINT statements.
    conn_auto = _Conn(autocommit=True)
    cur_auto = _Cur(lambda _sql, _p: [(entity_id, entity_name, {})], conn=conn_auto)
    assert _make_sdk(cur_auto, conn_auto)._lookup_entity_ids_by_name_in_record(label, entity_name) == [entity_id]
    assert len(cur_auto.executed) == 1
    assert not any("SAVEPOINT" in s for s, _ in cur_auto.executed)
    assert cur_auto.executed[0][1] == ("g-1", entity_name, folded_name)

    # 2. Outer 42883 naming this RPC falls back in BOTH autocommit=False and True
    #    with folded parameter included when non-empty.
    def _missing_rpc(sql, _params):
        if rpc_name in sql:
            raise _PgError(
                f"function public.{rpc_name}(text, text, text) does not exist",
                "42883",
                diag=_Diag(f"function public.{rpc_name}(text, text, text) does not exist"),
            )
        return [(f"{entity_id}-fb", entity_name, {})]

    for autocommit in (False, True):
        conn_fb = _Conn(autocommit=autocommit)
        cur_fb = _Cur(_missing_rpc, conn=conn_fb)
        assert _make_sdk(cur_fb, conn_fb)._lookup_entity_ids_by_name_in_record(label, entity_name) == [f"{entity_id}-fb"]
        assert cur_fb.savepoints == []
        assert any("SAVEPOINT" in s for s, _ in cur_fb.executed) is (not autocommit)
        fb_sql, fb_params = cur_fb.executed[-1]
        assert f"FROM {table_name}" in fb_sql
        assert "canonical_name" in fb_sql
        assert folded_name in fb_params
        if label == "Object":
            assert "props->>'canonical_name' = %s" in fb_sql
            assert fb_params == ("org-secret", "g-1", entity_name, folded_name, folded_name)
        else:
            assert fb_params == ("org-secret", "g-1", entity_name, folded_name)

    # 3. Empty folded name sends None to RPC and omits canonical_name in fallback.
    monkeypatch.setattr("tortoise.entity_resolver.normalize_entity_name", lambda _n: "")
    conn_nf = _Conn(autocommit=False)
    cur_nf = _Cur(_missing_rpc, conn=conn_nf)
    assert _make_sdk(cur_nf, conn_nf)._lookup_entity_ids_by_name_in_record(label, "raw-only") == [f"{entity_id}-fb"]
    rpc_call = next((s, p) for s, p in cur_nf.executed if f"public.{rpc_name}(" in s)
    assert rpc_call[1] == ("g-1", "raw-only", None)
    fb_nf_sql, fb_nf_params = cur_nf.executed[-1]
    assert "canonical_name" not in fb_nf_sql
    assert fb_nf_params == ("org-secret", "g-1", "raw-only")

    # 3b. Positive text-only (diag=None) outer 42883 naming this exact RPC falls back.
    def _missing_rpc_text_only(sql, _params):
        if rpc_name in sql:
            raise _PgError(
                f"function public.{rpc_name}(text, text, text) does not exist",
                "42883",
                diag=None,
            )
        return [(f"{entity_id}-text-fb", entity_name, {})]

    conn_to = _Conn(autocommit=False)
    cur_to = _Cur(_missing_rpc_text_only, conn=conn_to)
    assert _make_sdk(cur_to, conn_to)._lookup_entity_ids_by_name_in_record(label, "raw-only") == [
        f"{entity_id}-text-fb"
    ]
    assert cur_to.savepoints == []
    assert any(f"FROM {table_name}" in s for s, _ in cur_to.executed)

    # 4. 42501 fails closed — never falls back.
    def _denied_rpc(sql, _params):
        if rpc_name in sql:
            raise _PgError("app.current_org_id is required", "42501")
        raise AssertionError("42501 must never fall back to direct SQL")

    conn_42501 = _Conn(autocommit=False)
    cur_42501 = _Cur(_denied_rpc, conn=conn_42501)
    with pytest.raises(_PgError) as exc_info:
        _make_sdk(cur_42501, conn_42501)._lookup_entity_ids_by_name_in_record(label, "raw-only")
    assert exc_info.value.pgcode == "42501"
    assert cur_42501.savepoints == []

    # 5. Inner 42883 (diag.context), text-only CONTEXT:/PL/pgSQL 42883,
    #    prefix/schema collisions, and unrelated 42883 ALL fail closed.
    for bad_exc in (
        _PgError(
            "operator does not exist",
            "42883",
            diag=_Diag(f"function public.{rpc_name}(text, text, text) does not exist", context=f"PL/pgSQL function {rpc_name}"),
        ),
        _PgError(
            f"function public.{rpc_name}(text, text, text) does not exist\nCONTEXT:  PL/pgSQL function {rpc_name}",
            "42883",
            diag=None,
        ),
        _PgError(
            f"function public.{rpc_name}(text, text, text) does not exist\nCONTEXT:  SQL statement \"SELECT 1\"",
            "42883",
            diag=None,
        ),
        _PgError(
            f"function public.{rpc_name}(text, text, text) does not exist\nPL/pgSQL function helper()",
            "42883",
            diag=None,
        ),
        _PgError(
            f"function public.old_{rpc_name}(text, text, text) does not exist",
            "42883",
            diag=_Diag(f"function public.old_{rpc_name}(text, text, text) does not exist"),
        ),
        _PgError(
            f"function public.old_{rpc_name}(text, text, text) does not exist",
            "42883",
            diag=None,
        ),
        _PgError(
            f"function other_schema.{rpc_name}(text, text, text) does not exist",
            "42883",
            diag=_Diag(f"function other_schema.{rpc_name}(text, text, text) does not exist"),
        ),
        _PgError(
            "function public.other_fn(text) does not exist",
            "42883",
            diag=_Diag("function public.other_fn(text) does not exist"),
        ),
        _PgError(
            "function public.other_fn(text) does not exist",
            "42883",
            diag=None,
        ),
    ):
        def _bad_rpc(sql, _params, _exc=bad_exc):
            if rpc_name in sql:
                raise _exc
            raise AssertionError(f"must fail closed for {_exc!r}")

        conn_bad = _Conn(autocommit=False)
        cur_bad = _Cur(_bad_rpc, conn=conn_bad)
        with pytest.raises(_PgError):
            _make_sdk(cur_bad, conn_bad)._lookup_entity_ids_by_name_in_record(label, "raw-only")
        assert cur_bad.savepoints == []


@pytest.mark.skipif(
    not os.environ.get("TEST_RECORD_DB_URI"),
    reason="TEST_RECORD_DB_URI not set — live Postgres 16 test requires Postgres",
)
def test_17300_live_pg16_bounded_md5_indexes_isolation_and_planner() -> None:
    """Live PostgreSQL 16 verification for #17300 under tortoise_record_app."""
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

        # 1. Catalog security posture, ACLs, and bounded index presence
        for _label, rpc_name, _tbl, _alias, _arms in _RPC_SPECS:
            cur.execute(
                """
                SELECT p.oid::regprocedure::text, p.prosecdef, p.provolatile, p.proconfig
                FROM pg_catalog.pg_proc p
                JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public' AND p.proname = %s
                """,
                (rpc_name,),
            )
            rows = cur.fetchall()
            assert len(rows) == 1, f"Expected 1 overload for {rpc_name}, got {rows}"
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
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename IN ('object', 'subject')"
        )
        present_indexes = {r[0] for r in cur.fetchall()}
        assert set(_ALL_LOOKUP_INDEXES).issubset(present_indexes)

        tag = uuid.uuid4().hex[:8]
        org1, g1a, g1b = f"org1_{tag}", f"g1a_{tag}", f"g1b_{tag}"
        org2, g2 = f"org2_{tag}", f"g2_{tag}"

        def _seed_obj(org: str, graph: str, oid: str, name: str, canon: str | None, props: dict) -> None:
            cur.execute(
                "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                "VALUES (%s, %s, 'Object', %s)",
                (org, graph, oid),
            )
            cur.execute(
                "INSERT INTO public.object (org_id, graph_id, node_key, id, name, canonical_name, props) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)",
                (org, graph, oid, oid, name, canon, json.dumps(props)),
            )

        def _seed_subj(org: str, graph: str, sid: str, name: str, props: dict) -> None:
            cur.execute(
                "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                "VALUES (%s, %s, 'Subject', %s)",
                (org, graph, sid),
            )
            cur.execute(
                "INSERT INTO public.subject (org_id, graph_id, node_key, id, name, props) "
                "VALUES (%s, %s, %s, %s, %s, %s::jsonb)",
                (org, graph, sid, sid, name, json.dumps(props)),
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

            # 2. P1 regression: >2,704-byte incompressible canonical_name must not raise 54000
            #    during index creation over existing rows OR during record_projection.replay().
            big_obj_existing = _incompressible_name(f"obj-existing-{tag}", 3500)
            big_subj_existing = _incompressible_name(f"subj-existing-{tag}", 3500)
            _seed_obj(org1, g1a, f"oid-big-pre-{tag}", "BigO1", big_obj_existing, {})
            _seed_subj(org1, g1a, f"sid-big-pre-{tag}", "BigS1", {"canonical_name": big_subj_existing})

            for idx_name in _EXPECTED_NEW_INDEXES:
                cur.execute(f"DROP INDEX IF EXISTS public.{idx_name}")
            cur.execute(MIGRATION_PATH.read_text(encoding="utf-8"))

            big_obj_replay = _incompressible_name(f"obj-replay-{tag}", 3500)
            big_subj_replay = _incompressible_name(f"subj-replay-{tag}", 3500)
            replay_conn = psycopg2.connect(app_dsn)
            replay_conn.autocommit = False
            try:
                rp.replay(
                    [
                        {
                            "type": "ObjectRegistered",
                            "id": f"oid-big-rep-{tag}",
                            "name": "BigO2",
                            "canonical_name": big_obj_replay,
                            "ts": "2026-12-24T00:00:00Z",
                        },
                        {
                            "type": "SubjectAdded",
                            "id": f"sid-big-rep-{tag}",
                            "name": "BigS2",
                            "canonical_name": big_subj_replay,
                            "ts": "2026-12-24T00:00:00Z",
                        },
                    ],
                    replay_conn,
                    org_id=org1,
                    graph_id=g1a,
                    start_seq=1,
                )
                replay_conn.commit()
            finally:
                replay_conn.close()

            # 3. Seed cross-tenant + cross-graph isolation fixtures across EVERY arm
            #    (including canonical-only matches with distinct display names and legacy
            #    JSON-only Object props->>'canonical_name').
            shared_obj_name = f"ObjDisp-{tag}"
            shared_obj_canon = f"obj-canon-only-{tag}"
            shared_obj_legacy = f"obj-legacy-only-{tag}"
            shared_subj_name = f"SubjDisp-{tag}"
            shared_subj_canon = f"subj-canon-only-{tag}"

            for org, graph, suf in ((org1, g1a, "g1a"), (org1, g1b, "g1b"), (org2, g2, "g2")):
                _seed_obj(org, graph, f"oid-disp-{suf}-{tag}", shared_obj_name, None, {})
                _seed_obj(org, graph, f"oid-canon-{suf}-{tag}", f"OtherO-{suf}", shared_obj_canon, {})
                _seed_obj(
                    org, graph, f"oid-leg-{suf}-{tag}", f"LegacyO-{suf}", None,
                    {"canonical_name": shared_obj_legacy},
                )
                _seed_subj(org, graph, f"sid-disp-{suf}-{tag}", shared_subj_name, {})
                _seed_subj(
                    org, graph, f"sid-canon-{suf}-{tag}", f"OtherS-{suf}",
                    {"canonical_name": shared_subj_canon},
                )

            # 4. Seed 5,000 filler rows per table so index plans strictly dominate Seq Scan
            cur.execute(
                """
                WITH ids AS (
                    SELECT 'oid_fill_' || %s || '_' || g AS oid, g
                    FROM generate_series(1, 5000) g
                ), ins_ni AS (
                    INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
                    SELECT %s, %s, 'Object', oid FROM ids
                )
                INSERT INTO public.object (org_id, graph_id, node_key, id, name, canonical_name, props)
                SELECT %s, %s, oid, oid, 'fill-o-' || g, 'fill-oc-' || g,
                       jsonb_build_object('canonical_name', 'fill-op-' || g, 'pad', repeat('x', 80))
                FROM ids
                """,
                (tag, org1, g1a, org1, g1a),
            )
            cur.execute(
                """
                WITH ids AS (
                    SELECT 'sid_fill_' || %s || '_' || g AS sid, g
                    FROM generate_series(1, 5000) g
                ), ins_ni AS (
                    INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
                    SELECT %s, %s, 'Subject', sid FROM ids
                )
                INSERT INTO public.subject (org_id, graph_id, node_key, id, name, props)
                SELECT %s, %s, sid, sid, 'fill-s-' || g,
                       jsonb_build_object('canonical_name', 'fill-sc-' || g, 'pad', repeat('x', 80))
                FROM ids
                """,
                (tag, org1, g1a, org1, g1a),
            )
            cur.execute("ANALYZE public.object")
            cur.execute("ANALYZE public.subject")

            app_conn = psycopg2.connect(app_dsn)
            try:
                # 4a. Unset and empty app.current_org_id fail closed with 42501 on BOTH RPCs.
                for _label, rpc_name, _tbl, _alias, _arms in _RPC_SPECS:
                    for setting in (None, ""):
                        c = app_conn.cursor()
                        if setting is not None:
                            c.execute("SELECT set_config('app.current_org_id', %s, true)", (setting,))
                        with pytest.raises(psycopg2.Error) as exc_info:
                            c.execute(f"SELECT node_key FROM public.{rpc_name}(%s, %s, %s)", (g1a, "x", "x"))
                        assert exc_info.value.pgcode == "42501"
                        app_conn.rollback()

                # 4b. Oversized canonical_name lookup + exact-match verification
                ac = rp.scope_connection(app_conn, org1)
                ac.execute(
                    "SELECT node_key FROM public.record_object_ids_by_name(%s, %s, %s)",
                    (g1a, "no-such-disp", big_obj_existing),
                )
                assert [r[0] for r in ac.fetchall()] == [f"oid-big-pre-{tag}"]
                ac.execute(
                    "SELECT node_key FROM public.record_object_ids_by_name(%s, %s, %s)",
                    (g1a, "no-such-disp", big_obj_replay),
                )
                assert [r[0] for r in ac.fetchall()] == [f"oid-big-rep-{tag}"]
                ac.execute(
                    "SELECT node_key FROM public.record_object_ids_by_name(%s, %s, %s)",
                    (g1a, "no-such-disp", big_obj_replay[:-1] + ("0" if big_obj_replay[-1] != "0" else "1")),
                )
                assert ac.fetchall() == []
                ac.execute(
                    "SELECT node_key FROM public.record_subject_ids_by_name(%s, %s, %s)",
                    (g1a, "no-such-disp", big_subj_existing),
                )
                assert [r[0] for r in ac.fetchall()] == [f"sid-big-pre-{tag}"]
                ac.execute(
                    "SELECT node_key FROM public.record_subject_ids_by_name(%s, %s, %s)",
                    (g1a, "no-such-disp", big_subj_replay),
                )
                assert [r[0] for r in ac.fetchall()] == [f"sid-big-rep-{tag}"]
                app_conn.commit()

                # 4c. Cross-tenant & cross-graph isolation on EVERY arm
                isolation_cases = [
                    ("record_object_ids_by_name", shared_obj_name, None, f"oid-disp-g1a-{tag}"),
                    ("record_object_ids_by_name", "no-disp", shared_obj_canon, f"oid-canon-g1a-{tag}"),
                    ("record_object_ids_by_name", "no-disp", shared_obj_legacy, f"oid-leg-g1a-{tag}"),
                    ("record_subject_ids_by_name", shared_subj_name, None, f"sid-disp-g1a-{tag}"),
                    ("record_subject_ids_by_name", "no-disp", shared_subj_canon, f"sid-canon-g1a-{tag}"),
                ]
                for rpc_name, p_name, p_folded, expected_id in isolation_cases:
                    ac = rp.scope_connection(app_conn, org1)
                    ac.execute(
                        f"SELECT node_key FROM public.{rpc_name}(%s, %s, %s)",
                        (g1a, p_name, p_folded),
                    )
                    assert [r[0] for r in ac.fetchall()] == [expected_id], (
                        f"{rpc_name} leaked across graph/tenant for {(p_name, p_folded)}"
                    )
                    ac.execute(
                        f"SELECT node_key FROM public.{rpc_name}(%s, %s, %s)",
                        (g2, p_name, p_folded),
                    )
                    assert ac.fetchall() == [], (
                        f"{rpc_name} returned org2 row when queried with org2 graph_id"
                    )
                    app_conn.commit()

                # 4d. Planner proof under tortoise_record_app across 7 repeated calls per arm
                def _flush_stats() -> tuple[dict[str, int], dict[str, int]]:
                    fc = app_conn.cursor()
                    fc.execute("SELECT pg_stat_force_next_flush()")
                    app_conn.commit()
                    fc.close()
                    cur.execute("SELECT pg_stat_clear_snapshot()")
                    idx_counts: dict[str, int] = {}
                    for idx in _ALL_LOOKUP_INDEXES:
                        cur.execute("SELECT pg_stat_get_numscans(%s::regclass)", (f"public.{idx}",))
                        idx_counts[idx] = int(cur.fetchone()[0])
                    tbl_counts: dict[str, int] = {}
                    for tbl in ("public.object", "public.subject"):
                        cur.execute("SELECT pg_stat_get_numscans(%s::regclass)", (tbl,))
                        tbl_counts[tbl] = int(cur.fetchone()[0])
                    return idx_counts, tbl_counts

                before_idx, before_tbl = _flush_stats()
                for _ in range(7):
                    ac = rp.scope_connection(app_conn, org1)
                    ac.execute(
                        "SELECT node_key FROM public.record_object_ids_by_name(%s, %s, %s)",
                        (g1a, shared_obj_name, shared_obj_canon),
                    )
                    ac.fetchall()
                    ac.execute(
                        "SELECT node_key FROM public.record_object_ids_by_name(%s, %s, %s)",
                        (g1a, "no-disp", shared_obj_legacy),
                    )
                    ac.fetchall()
                    ac.execute(
                        "SELECT node_key FROM public.record_subject_ids_by_name(%s, %s, %s)",
                        (g1a, shared_subj_name, shared_subj_canon),
                    )
                    ac.fetchall()
                    app_conn.commit()
                after_idx, after_tbl = _flush_stats()

                for tbl in ("public.object", "public.subject"):
                    assert after_tbl[tbl] - before_tbl[tbl] == 0, (
                        f"Expected ZERO Seq Scans on {tbl} (got delta {after_tbl[tbl] - before_tbl[tbl]})"
                    )
                for idx in _ALL_LOOKUP_INDEXES:
                    delta = after_idx[idx] - before_idx[idx]
                    assert delta >= 7, (
                        f"Expected index {idx} to be scanned >=7 times across 7 calls (got delta {delta})"
                    )
            finally:
                app_conn.close()
        finally:
            cur.execute("BEGIN")
            cur.execute("SELECT set_config('app.record_journal_purge', 'on', true)")
            cur.execute("DELETE FROM public.object WHERE org_id IN (%s, %s)", (org1, org2))
            cur.execute("DELETE FROM public.subject WHERE org_id IN (%s, %s)", (org1, org2))
            cur.execute("DELETE FROM public.node_identity WHERE org_id IN (%s, %s)", (org1, org2))
            cur.execute("DELETE FROM public.graphs WHERE org_id IN (%s, %s)", (org1, org2))
            cur.execute("DELETE FROM public.organizations WHERE id IN (%s, %s)", (org1, org2))
            cur.execute("COMMIT")
    finally:
        owner_conn.close()
