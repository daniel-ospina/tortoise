"""#17300 — Entity-name lookup indexes and hardened SECURITY DEFINER Subject RPC.

Covers:
1. Migration `20261224030000_record_entity_name_lookup_indexes.sql` is
   registered in `record_projection.RECORD_MIGRATIONS` and satisfies all five
   security invariants from #16656 (`SECURITY DEFINER`, `STABLE`,
   `SET search_path = pg_catalog, public`, `plan_cache_mode = force_custom_plan`,
   no caller-supplied `org_id`, fail-closed `42501`, strict ACLs, static SQL).
2. `public.object` lookup uses pure LEAKPROOF columns (`name` and
   `canonical_name`, never `props->>'canonical_name'`) and drops the
   `canonical_name` arm when `folded` is empty.
3. `public.subject` lookup calls `record_subject_ids_by_name` without passing
   `org_id`, falls back inside a SAVEPOINT ONLY on outer SQLSTATE `42883`
   naming `record_subject_ids_by_name(`, and fails closed on `42501` or nested
   PL/pgSQL `42883`.
"""
from __future__ import annotations

import contextlib
import re
from pathlib import Path

import pytest

from tortoise import record_projection as rp
from tortoise.sdk import TortoiseSDK

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATION_NAME = "20261224030000_record_entity_name_lookup_indexes.sql"
MIGRATION_PATH = REPO_ROOT / "supabase" / "migrations" / MIGRATION_NAME


def _strip_sql_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def test_17300_migration_indexes_and_five_security_invariants() -> None:
    assert MIGRATION_NAME in rp.RECORD_MIGRATIONS
    sql = _strip_sql_comments(MIGRATION_PATH.read_text(encoding="utf-8"))
    assert "pg_temp" not in sql.lower()

    assert re.search(
        r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+idx_object_canonical_name\s+"
        r"ON\s+public\.object\s*\(\s*org_id\s*,\s*graph_id\s*,\s*canonical_name\s*\)\s+"
        r"WHERE\s+canonical_name\s+IS\s+NOT\s+NULL\s*;",
        sql,
        re.S | re.I,
    )
    assert re.search(
        r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+idx_subject_props_canonical_name\s+"
        r"ON\s+public\.subject\s*\(\s*org_id\s*,\s*graph_id\s*,\s*\(props\s*->>\s*'canonical_name'\)\s*\)\s+"
        r"WHERE\s+\(props\s*->>\s*'canonical_name'\)\s+IS\s+NOT\s+NULL\s*;",
        sql,
        re.S | re.I,
    )

    fn_match = re.search(
        r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+public\.record_subject_ids_by_name\s*\((.*?)\)\s*"
        r"RETURNS\s+TABLE\((.*?)\)(.*?)AS\s*\$\$(.*?)\$\$\s*;",
        sql,
        re.S | re.I,
    )
    assert fn_match is not None
    param_list, _returns_cols, attrs, body = fn_match.groups()
    attrs_norm = _norm_ws(attrs)
    assert "security definer" in attrs_norm
    assert "stable" in attrs_norm
    assert "set search_path = pg_catalog, public" in attrs_norm
    assert "set plan_cache_mode = force_custom_plan" in attrs_norm
    assert "org_id" not in param_list.lower()
    assert not re.search(r"\bexecute\b", body, re.I)

    body_norm = _norm_ws(body)
    assert "nullif(pg_catalog.current_setting('app.current_org_id', true), '')" in body_norm
    assert "errcode = '42501'" in body_norm
    assert len(re.findall(r"(?<![\w])org_id\s*=", body_norm)) == 2
    assert len(re.findall(r"(?<![\w])graph_id\s*=", body_norm)) == 2

    assert re.search(
        r"REVOKE\s+ALL\s+ON\s+FUNCTION\s+public\.record_subject_ids_by_name\s*\([^)]+\)\s*"
        r"FROM\s+PUBLIC\s*,\s*anon\s*,\s*authenticated\s*;",
        sql,
        re.S | re.I,
    )
    assert re.search(
        r"GRANT\s+EXECUTE\s+ON\s+FUNCTION\s+public\.record_subject_ids_by_name\s*\([^)]+\)\s*"
        r"TO\s+tortoise_record_app\s*;",
        sql,
        re.S | re.I,
    )


def test_17300_object_lookup_is_pure_leakproof_and_omits_empty_folded(monkeypatch) -> None:
    executed: list[tuple[str, tuple]] = []

    class _Cur:
        def execute(self, sql, params=None):
            executed.append((sql, tuple(params or ())))

        def fetchall(self):
            return [("obj-1", "Acme", {})]

    cur = _Cur()

    @contextlib.contextmanager
    def _scoped(_org_id):
        yield object(), cur

    sdk = object.__new__(TortoiseSDK)
    sdk._pg_record_scope = lambda: ("org-1", "g-1")
    sdk._scoped_pg_record = _scoped

    assert sdk._lookup_entity_ids_by_name_in_record("Object", "Acme Corp") == ["obj-1"]
    sql, params = executed[-1]
    assert "props->>'canonical_name'" not in sql
    assert "canonical_name = %s" in sql
    assert params == ("org-1", "g-1", "Acme Corp", "acme corp")

    executed.clear()
    monkeypatch.setattr("tortoise.entity_resolver.normalize_entity_name", lambda _n: "")
    assert sdk._lookup_entity_ids_by_name_in_record("Object", "raw-only") == ["obj-1"]
    sql_empty, params_empty = executed[-1]
    assert "canonical_name" not in sql_empty
    assert params_empty == ("org-1", "g-1", "raw-only")


def test_17300_subject_rpc_savepoint_42883_fallback_and_fail_closed() -> None:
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

    # 1. Outer 42883 (migration skew) rolls back savepoint and falls back cleanly.
    def _missing_rpc(sql, _params):
        if "record_subject_ids_by_name" in sql:
            raise _PgError(
                "function public.record_subject_ids_by_name(text, text, text) does not exist",
                "42883",
                diag=_Diag("function public.record_subject_ids_by_name(text, text, text) does not exist"),
            )
        return [("subj-fallback", "Alice", {})]

    conn1 = _Conn(autocommit=False)
    cur1 = _Cur(_missing_rpc, conn=conn1)
    assert _make_sdk(cur1, conn1)._lookup_entity_ids_by_name_in_record("Subject", "Alice") == ["subj-fallback"]
    assert cur1.savepoints == []
    assert any("FROM public.subject" in s for s, _ in cur1.executed)

    # 2. 42501 (missing tenant GUC / EXECUTE privilege) fails closed — never falls back.
    def _denied_rpc(sql, _params):
        if "record_subject_ids_by_name" in sql:
            raise _PgError("app.current_org_id is required", "42501")
        raise AssertionError("42501 must never fall back to direct SQL")

    conn2 = _Conn(autocommit=False)
    cur2 = _Cur(_denied_rpc, conn=conn2)
    with pytest.raises(_PgError) as exc_info:
        _make_sdk(cur2, conn2)._lookup_entity_ids_by_name_in_record("Subject", "Alice")
    assert exc_info.value.pgcode == "42501"
    assert cur2.savepoints == []

    # 3. Inner PL/pgSQL 42883 (has CONTEXT) fails closed — never falls back.
    def _inner_42883(sql, _params):
        if "record_subject_ids_by_name" in sql:
            raise _PgError(
                "operator does not exist",
                "42883",
                diag=_Diag("operator does not exist", context="PL/pgSQL function record_subject_ids_by_name"),
            )
        raise AssertionError("inner 42883 must never fall back to direct SQL")

    conn3 = _Conn(autocommit=False)
    cur3 = _Cur(_inner_42883, conn=conn3)
    with pytest.raises(_PgError):
        _make_sdk(cur3, conn3)._lookup_entity_ids_by_name_in_record("Subject", "Alice")
    assert cur3.savepoints == []
