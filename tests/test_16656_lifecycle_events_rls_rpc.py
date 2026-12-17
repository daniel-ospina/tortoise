"""#16656 — partial targetObjectId index + hardened SECURITY DEFINER batch
lifecycle events RPC under tortoise_record_app RLS.

Verifies the five non-negotiable invariants that restore partial index scans
across all five arms of `_lifecycle_events` (`public.journal_event`) under
`tortoise_record_app` (`NOBYPASSRLS`) without weakening R6 tenancy:

1. `SECURITY DEFINER`, `STABLE`, `SET search_path = pg_catalog, public`
   (`pg_catalog` first, never `pg_temp`) and
   `SET plan_cache_mode = force_custom_plan`.
2. Zero caller-supplied `org_id` parameter; tenant read strictly from
   `NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')`
   with fail-closed `RAISE EXCEPTION ... USING ERRCODE = '42501'`.
3. `REVOKE ALL ... FROM PUBLIC, anon, authenticated` and
   `GRANT EXECUTE ... TO tortoise_record_app`.
4. Static parameterized SQL only (zero dynamic `EXECUTE`) whose five UNION ALL
   arms match all five partial indexes on `public.journal_event` byte-for-byte
   (including the new `idx_journal_event_recorded_target_object_id` for Arm 4).
5. Graceful migration-skew fallback in `cache_projection._lifecycle_events`
   ONLY on `42883` (`UndefinedFunction` naming `record_lifecycle_events_for_batch`),
   never on `42501`, guarded by a `SAVEPOINT` so caller-owned transactions keep
   their snapshot, tenant GUC, and statement_timeout intact.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path

import pytest

from tortoise import cache_projection as cp
from tortoise import record_projection as rp

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = REPO_ROOT / "supabase" / "migrations"
MIGRATION_NAME = "20261217030000_record_lifecycle_events_rls_rpc.sql"
MIGRATION_PATH = MIGRATIONS_DIR / MIGRATION_NAME

_RPC_NAME = "record_lifecycle_events_for_batch"
_EXPECTED_INDEXES = (
    "idx_journal_event_recorded_object",
    "idx_journal_event_recorded_about_entities",
    "idx_journal_event_recorded_about_entities_camel",
    "idx_journal_event_recorded_target_object_id",
    "idx_journal_event_lifecycle_target_id",
)
_INDEX_MIGRATIONS = (
    "20261216030000_record_journal_lifecycle_id_index.sql",
    "20261216030001_record_journal_recorded_indexes.sql",
    MIGRATION_NAME,
)


def _strip_sql_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _extract_index_wheres() -> dict[str, str]:
    wheres: dict[str, str] = {}
    for mig in _INDEX_MIGRATIONS:
        raw = _strip_sql_comments((MIGRATIONS_DIR / mig).read_text(encoding="utf-8"))
        for m in re.finditer(
            r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+(\w+)\s+ON\s+public\.journal_event\b"
            r".*?\bWHERE\s+(.*?)\s*;",
            raw,
            re.S | re.I,
        ):
            wheres[m.group(1)] = _norm_ws(m.group(2))
    return wheres


def test_16656_migration_hardened_five_invariants_and_index_predicate_parity() -> None:
    """Static audit of Arm 4 index + hardened SECURITY DEFINER lifecycle RPC."""
    assert MIGRATION_NAME in rp.RECORD_MIGRATIONS, (
        f"{MIGRATION_NAME} must be registered in record_projection.RECORD_MIGRATIONS"
    )
    raw = MIGRATION_PATH.read_text(encoding="utf-8")
    sql = _strip_sql_comments(raw)

    # Invariant 1 (global): pg_temp must never appear in any search_path clause.
    assert "pg_temp" not in sql.lower(), (
        "SECURITY DEFINER migration must NEVER reference pg_temp"
    )

    # Arm 4 partial index matches `_LIFECYCLE_EVENTS_FOR_BATCH_SQL` expression and predicate.
    assert re.search(
        r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+idx_journal_event_recorded_target_object_id\b"
        r"\s+ON\s+public\.journal_event\s*\(\s*org_id\s*,\s*graph_id\s*,",
        sql,
        re.S | re.I,
    ), "Missing partial btree index idx_journal_event_recorded_target_object_id"

    fn_blocks = re.findall(
        r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+public\.(\w+)\s*\((.*?)\)\s*"
        r"RETURNS\s+TABLE\((.*?)\)(.*?)AS\s*\$\$(.*?)\$\$\s*;",
        sql,
        re.S | re.I,
    )
    assert [name for name, *_ in fn_blocks] == [_RPC_NAME], (
        f"Expected single RPC {_RPC_NAME!r}, found {[n for n, *_ in fn_blocks]}"
    )
    fn_name, param_list, returns_cols, attrs, body = fn_blocks[0]

    # Invariant 1: SECURITY DEFINER + STABLE + search_path + force_custom_plan
    attrs_norm = _norm_ws(attrs)
    assert "security definer" in attrs_norm, f"{fn_name}: missing SECURITY DEFINER"
    assert "stable" in attrs_norm, f"{fn_name}: missing STABLE"
    assert "set search_path = pg_catalog, public" in attrs_norm, (
        f"{fn_name}: must pin `SET search_path = pg_catalog, public`"
    )
    assert "set plan_cache_mode = force_custom_plan" in attrs_norm, (
        f"{fn_name}: must set `plan_cache_mode = force_custom_plan`"
    )

    # Invariant 2: ZERO caller-supplied org_id parameter; fail-closed GUC check
    assert "org_id" not in param_list.lower(), (
        f"{fn_name}: MUST NOT accept an org_id parameter ({param_list})"
    )
    body_norm = _norm_ws(body)
    # Fail-closed on a missing/empty tenant GUC with SQLSTATE 42501. Capture the
    # variable name from the GUC read and tie the raise to THAT variable, so a
    # representation-preserving rename/rewrite stays green but a function that
    # checks a different variable does not.
    tenant_assign = re.search(
        r"(\w+)\s*:?=\s*nullif\(\s*pg_catalog\.current_setting\("
        r"'app\.current_org_id',\s*true\s*\)\s*,\s*''\s*\)",
        body_norm,
    )
    assert tenant_assign, (
        f"{fn_name}: must read tenant from NULLIF(current_setting("
        "'app.current_org_id'), '')"
    )
    tenant_var = re.escape(tenant_assign.group(1))
    assert re.search(
        rf"if\s+{tenant_var}\s+is\s+null\s+then\s+raise\s+exception"
        r"[^;]*errcode\s*=\s*'42501'",
        body_norm,
        re.S,
    ), f"{fn_name}: missing fail-closed 42501 raise for empty/missing tenant GUC"

    # Invariant 3: strict ACLs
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

    # Invariant 4: static parameterized SQL only (zero dynamic EXECUTE)
    assert not re.search(r"\bexecute\b", body, re.I), (
        f"{fn_name}: must use static parameterized SQL only (found EXECUTE)"
    )
    # Derive the returned column contract from the statement Python actually
    # sends, not from a hard-coded spelling of the RETURNS TABLE clause.
    rpc_select = cp._LIFECYCLE_EVENTS_RPC_SQL.split(" FROM ", 1)[0]
    expected_col_names = [
        col.strip().split(".")[-1].strip().lower()
        for col in rpc_select[len("SELECT "):].split(",")
    ]
    returned_names = [
        part.strip().split()[0].lower()
        for part in returns_cols.split(",")
        if part.strip()
    ]
    assert returned_names == expected_col_names, (
        f"{fn_name}: RETURNS TABLE columns {returned_names} do not match "
        f"_LIFECYCLE_EVENTS_RPC_SQL's {expected_col_names}"
    )

    # Every one of the 5 UNION ALL arms must scope org_id + graph_id and match
    # its partial index WHERE predicate. Strip whatever table alias each arm
    # chose instead of pinning `j.`.
    index_wheres = _extract_index_wheres()
    assert set(_EXPECTED_INDEXES).issubset(index_wheres), (
        f"Missing expected partial indexes: {set(_EXPECTED_INDEXES) - set(index_wheres)}"
    )
    aliases = set(re.findall(
        r"from\s+public\.journal_event\s+(?:as\s+)?(\w+)", body_norm))
    assert aliases, f"{fn_name}: must select from public.journal_event"
    body_unaliased = body_norm
    for alias in aliases:
        body_unaliased = re.sub(rf"\b{re.escape(alias)}\.", "", body_unaliased)
    assert len(re.findall(r"(?<![\w])org_id\s*=", body_unaliased)) == 5, (
        "All five UNION ALL arms must filter org_id"
    )
    assert len(re.findall(r"(?<![\w])graph_id\s*=", body_unaliased)) == 5, (
        "All five UNION ALL arms must filter graph_id"
    )
    for idx_name in _EXPECTED_INDEXES:
        pred = index_wheres[idx_name]
        assert pred in body_unaliased, (
            f"{fn_name}: arm predicate does not match partial index {idx_name}:\n"
            f"  index WHERE: {pred}"
        )


def test_16656_lifecycle_events_rpc_dispatch_savepoint_fallback_and_fail_closed() -> None:
    """Unit coverage: batch & single-row RPC dispatch, zero org_id binding,
    SAVEPOINT-guarded 42883 migration-skew fallback, and fail-closed 42501."""

    class _PgDiag:
        def __init__(self, message_primary: str, context: str | None = None):
            self.message_primary = message_primary
            self.context = context

    class _PgError(Exception):
        def __init__(self, msg: str, pgcode: str, *, diag=None):
            super().__init__(msg)
            self.pgcode = pgcode
            self.diag = diag

    class _FakeConn:
        def __init__(self, *, autocommit: bool = False):
            self.autocommit = autocommit
            self.rollbacks = 0

        def rollback(self):
            self.rollbacks += 1

    class _FakeCursor:
        def __init__(self, behavior, *, conn=None):
            self._behavior = behavior
            self.connection = conn
            self.executed: list[tuple[str, tuple | None]] = []
            self._rows: list[dict] = []
            self.tx_aborted = False
            self.savepoints: list[str] = []

        def execute(self, sql, params=None):
            self.executed.append((sql, params))
            stripped = sql.strip()
            if stripped.startswith("SAVEPOINT "):
                assert not self.tx_aborted, "cannot open savepoint on aborted tx"
                self.savepoints.append(stripped.split()[1])
                self._rows = []
                return
            if stripped.startswith("ROLLBACK TO SAVEPOINT "):
                sp = stripped.split()[3]
                assert sp in self.savepoints, f"unknown savepoint {sp}"
                self.tx_aborted = False
                self._rows = []
                return
            if stripped.startswith("RELEASE SAVEPOINT "):
                sp = stripped.split()[2]
                assert sp in self.savepoints, f"unknown savepoint {sp}"
                self.savepoints.remove(sp)
                self._rows = []
                return
            assert not self.tx_aborted, "25P02: transaction is aborted"
            try:
                self._rows = self._behavior(sql, params)
            except Exception:
                if self.connection is not None and not self.connection.autocommit:
                    self.tx_aborted = True
                raise

        def fetchall(self):
            return list(self._rows)

    sample_row = {
        "seq": 7,
        "event_type": "EntityMutated",
        "event_kind": None,
        "object_name": None,
        "target_object_id": None,
        "about_entities": None,
        "about_entities_camel": None,
        "label": "Object",
        "node_id": "obj-1",
        "restatus_status": "archived",
        "birth_status": None,
    }

    # 1. Batch happy path inside a transaction: SAVEPOINT -> RPC (no org_id!) -> RELEASE
    conn = _FakeConn(autocommit=False)
    cur = _FakeCursor(lambda sql, p: [sample_row], conn=conn)
    got = cp._lifecycle_events(
        cur, org_id="org_secret", graph_id="g1",
        targets=["Alpha", "Alpha", ""], target_ids=["obj-1", "obj-1"],
    )
    assert len(got) == 1 and got[0].restatus_status == "archived"
    assert [s for s, _ in cur.executed] == [
        f"SAVEPOINT {cp._LIFECYCLE_EVENTS_RPC_SAVEPOINT}",
        cp._LIFECYCLE_EVENTS_RPC_SQL,
        f"RELEASE SAVEPOINT {cp._LIFECYCLE_EVENTS_RPC_SAVEPOINT}",
    ]
    rpc_params = cur.executed[1][1]
    assert rpc_params == ("g1", ["Alpha"], ["obj-1"], None)
    assert "org_secret" not in rpc_params
    assert conn.rollbacks == 0
    assert cur.savepoints == []

    # 2. Single-row (read_node) happy path also routes via RPC
    sr_cur = _FakeCursor(lambda sql, p: [sample_row], conn=_FakeConn(autocommit=True))
    sr_got = cp._lifecycle_events(
        sr_cur, org_id="org_secret", graph_id="g1",
        target="Alpha", target_id="obj-1",
    )
    assert len(sr_got) == 1
    # autocommit=True skips SAVEPOINT (PG rejects SAVEPOINT outside tx blocks)
    assert [s for s, _ in sr_cur.executed] == [cp._LIFECYCLE_EVENTS_RPC_SQL]
    assert sr_cur.executed[0][1] == ("g1", ["Alpha"], ["obj-1"], None)

    # 3. Empty inputs return () with zero SQL
    empty_cur = _FakeCursor(lambda sql, p: [], conn=_FakeConn(autocommit=False))
    assert cp._lifecycle_events(
        empty_cur, org_id="o", graph_id="g1", targets=["", None], target_ids=[],
    ) == ()
    assert cp._lifecycle_events(
        empty_cur, org_id="o", graph_id="g1", target="", target_id=None,
    ) == ()
    assert empty_cur.executed == []

    # 4. Invariant 5: 42883 UndefinedFunction rolls back SAVEPOINT (NOT conn.rollback())
    #    and falls back to direct SQL while keeping the caller's tx alive!
    def _skew_batch(sql, params):
        if _RPC_NAME in sql:
            raise _PgError(
                "function public.record_lifecycle_events_for_batch(text, text[], text[], integer) does not exist",
                "42883",
            )
        return [sample_row]

    skew_conn = _FakeConn(autocommit=False)
    skew_cur = _FakeCursor(_skew_batch, conn=skew_conn)
    fb_got = cp._lifecycle_events(
        skew_cur, org_id="org_a", graph_id="g1",
        targets=["Alpha"], target_ids=["obj-1"],
    )
    assert len(fb_got) == 1 and fb_got[0].target_id == "obj-1"
    assert skew_conn.rollbacks == 0, "must use SAVEPOINT, never full conn.rollback()"
    assert not skew_cur.tx_aborted
    assert skew_cur.savepoints == []
    sqls = [s for s, _ in skew_cur.executed]
    assert sqls[:4] == [
        f"SAVEPOINT {cp._LIFECYCLE_EVENTS_RPC_SAVEPOINT}",
        cp._LIFECYCLE_EVENTS_RPC_SQL,
        f"ROLLBACK TO SAVEPOINT {cp._LIFECYCLE_EVENTS_RPC_SAVEPOINT}",
        f"RELEASE SAVEPOINT {cp._LIFECYCLE_EVENTS_RPC_SAVEPOINT}",
    ]
    assert "FROM public.journal_event" in sqls[4]
    assert skew_cur.executed[4][1] == (
        "org_a", "g1", ["Alpha"], ["Alpha"], ["Alpha"], ["obj-1"], ["obj-1"],
    )

    # Single-row 42883 falls back to _LIFECYCLE_EVENTS_FOR_ONE_SQL
    sr_skew_cur = _FakeCursor(_skew_batch, conn=_FakeConn(autocommit=False))
    sr_fb = cp._lifecycle_events(
        sr_skew_cur, org_id="org_a", graph_id="g1",
        target="Alpha", target_id="obj-1",
    )
    assert len(sr_fb) == 1
    assert "to_jsonb(%s::text)" in sr_skew_cur.executed[4][0]
    assert sr_skew_cur.executed[4][1] == (
        "org_a", "g1", "Alpha", "Alpha", "Alpha", "obj-1", "obj-1",
    )

    # 4b. Migration-skew with a present psycopg2 Diagnostics (the production
    #     branch): message_primary names the missing RPC and context is None.
    def _skew_batch_diag(sql, params):
        if _RPC_NAME in sql:
            primary = (
                "function public.record_lifecycle_events_for_batch"
                "(text, text[], text[], integer) does not exist"
            )
            raise _PgError(primary, "42883", diag=_PgDiag(primary, None))
        return [sample_row]

    diag_skew_conn = _FakeConn(autocommit=False)
    diag_skew_cur = _FakeCursor(_skew_batch_diag, conn=diag_skew_conn)
    diag_got = cp._lifecycle_events(
        diag_skew_cur, org_id="org_a", graph_id="g1",
        targets=["Alpha"], target_ids=["obj-1"],
    )
    assert len(diag_got) == 1
    assert diag_skew_conn.rollbacks == 0
    assert any(
        "FROM public.journal_event" in s for s, _ in diag_skew_cur.executed
    ), "present psycopg2 Diagnostics must still take the migration-skew fallback"

    # 5. Fail-closed: 42501 MUST NOT fall back
    def _refused_42501(sql, params):
        raise _PgError(
            "record_lifecycle_events_for_batch: app.current_org_id is required",
            "42501",
        )

    refused_cur = _FakeCursor(_refused_42501, conn=_FakeConn(autocommit=False))
    with pytest.raises(_PgError) as exc_info:
        cp._lifecycle_events(
            refused_cur, org_id="org_a", graph_id="g1",
            targets=["Alpha"], target_ids=["obj-1"],
        )
    assert exc_info.value.pgcode == "42501"
    assert not any("FROM public.journal_event" in s for s, _ in refused_cur.executed)

    # 6. Unrelated 42883 MUST NOT fall back (including a 42883 raised INSIDE the
    #    RPC body, which psycopg2 reports with a PL/pgSQL CONTEXT line naming the
    #    function — that must fail closed, not revert to the slow query).
    def _other_42883(sql, params):
        raise _PgError("operator does not exist: text = integer", "42883")

    other_cur = _FakeCursor(_other_42883, conn=_FakeConn(autocommit=False))
    with pytest.raises(_PgError):
        cp._lifecycle_events(
            other_cur, org_id="org_a", graph_id="g1",
            targets=["Alpha"], target_ids=["obj-1"],
        )
    assert not any("FROM public.journal_event" in s for s, _ in other_cur.executed)

    def _inside_rpc_42883(sql, params):
        context = (
            "PL/pgSQL function record_lifecycle_events_for_batch"
            "(text, text[], text[], integer) line 42 at RETURN QUERY"
        )
        raise _PgError(
            "operator does not exist: text = integer\nCONTEXT:  " + context,
            "42883",
            diag=_PgDiag("operator does not exist: text = integer", context),
        )

    inside_cur = _FakeCursor(_inside_rpc_42883, conn=_FakeConn(autocommit=False))
    with pytest.raises(_PgError):
        cp._lifecycle_events(
            inside_cur, org_id="org_a", graph_id="g1",
            targets=["Alpha"], target_ids=["obj-1"],
        )
    assert not any(
        "FROM public.journal_event" in s for s, _ in inside_cur.executed
    )

    # 7. Truncation guard still triggers when raw row count reaches `limit`
    lim_cur = _FakeCursor(lambda sql, p: [sample_row, sample_row], conn=_FakeConn())
    with pytest.raises(cp.LifecycleEventStreamTruncated):
        cp._lifecycle_events(
            lim_cur, org_id="org_a", graph_id="g1",
            targets=["Alpha"], target_ids=["obj-1"], limit=2,
        )
    assert lim_cur.executed[1][1] == ("g1", ["Alpha"], ["obj-1"], 2)


def _walk_plan_nodes(node: dict) -> list[dict]:
    out = [node]
    for child in node.get("Plans") or ():
        out.extend(_walk_plan_nodes(child))
    return out


@pytest.mark.skipif(
    not os.environ.get("TEST_RECORD_DB_URI"),
    reason="TEST_RECORD_DB_URI not set — live Postgres 16 RLS partial-index test requires Postgres",
)
def test_16656_live_pg16_all_five_arms_indexed_under_rls_and_tenant_isolated() -> None:
    """Live Postgres 16 proof under tortoise_record_app (NOBYPASSRLS):
    - Catalog security posture: prosecdef=true, search_path=pg_catalog, public,
      plan_cache_mode=force_custom_plan, strict ACLs.
    - All five partial indexes exist and are scanned across 7 repeated RPC calls
      under tortoise_record_app with ZERO Seq Scan on public.journal_event.
    - EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) of the 5-arm UNION ALL shows
      Index Scan / Bitmap Index Scan on all 5 partial indexes and zero Seq Scan.
    - Exact row-for-row parity with `_LIFECYCLE_EVENTS_FOR_BATCH_SQL` across
      all 5 arms, nested `payload -> 'event'` rows, multi-arm dedup, `ORDER BY
      seq`, and `p_limit`.
    - Cross-tenant isolation (org1 cannot see org2 even with g2; unset/empty
      `app.current_org_id` raises ERRCODE 42501).
    - SAVEPOINT fallback preserves an active REPEATABLE READ transaction,
      `app.current_org_id`, and `statement_timeout`.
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
        cur = owner_conn.cursor()

        # 2026121603000{0,1} are index-only and excluded from RECORD_REAPPLY_STEPS
        # on pre-migrated containers; ensure they exist before asserting index scans.
        for mig in (
            "20261216030000_record_journal_lifecycle_id_index.sql",
            "20261216030001_record_journal_recorded_indexes.sql",
        ):
            cur.execute((MIGRATIONS_DIR / mig).read_text(encoding="utf-8"))

        app_dsn = _app_role_dsn(owner_dsn)

        # 1. Catalog security posture & ACLs
        cur.execute(
            """
            SELECT p.oid::regprocedure::text, p.prosecdef, p.provolatile, p.proconfig
            FROM pg_catalog.pg_proc p
            JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public' AND p.proname = %s
            """,
            (_RPC_NAME,),
        )
        fn_rows = cur.fetchall()
        assert len(fn_rows) == 1, f"Expected 1 overload for {_RPC_NAME}, got {fn_rows}"
        sig, prosecdef, provolatile, proconfig = fn_rows[0]
        assert prosecdef is True, f"{sig}: must be SECURITY DEFINER"
        assert provolatile == "s", f"{sig}: must be STABLE"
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

        cur.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'journal_event'"
        )
        present_indexes = {r[0] for r in cur.fetchall()}
        assert set(_EXPECTED_INDEXES).issubset(present_indexes), (
            f"Missing partial indexes: {set(_EXPECTED_INDEXES) - present_indexes}"
        )

        # 2. Seed two isolated tenants with enough filler rows to make partial indexes strictly win
        tag = uuid.uuid4().hex[:8]
        org1, g1 = f"org1_{tag}", f"g1_{tag}"
        org2, g2 = f"org2_{tag}", f"g2_{tag}"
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
            # 3,000 filler rows across multiple event types so Seq Scan is far more expensive
            cur.execute(
                """
                INSERT INTO public.journal_event (org_id, graph_id, seq, event_type, payload)
                SELECT %s, %s, g, 'PointAdded',
                       jsonb_build_object('id', 'pt_' || g, 'content', repeat('filler ', 30))
                FROM generate_series(1, 2500) g
                UNION ALL
                SELECT %s, %s, 2500 + g, 'EventRecorded',
                       jsonb_build_object(
                           'eventKind', 'noise.event',
                           'object', 'other-obj-' || g,
                           'about_entities', jsonb_build_array('other-snake-' || g),
                           'aboutEntities', jsonb_build_array('other-camel-' || g),
                           'targetObjectId', 'other-tid-' || g
                       )
                FROM generate_series(1, 400) g
                UNION ALL
                SELECT %s, %s, 2900 + g, 'ObjectRegistered',
                       jsonb_build_object('id', 'other-oid-' || g, 'status', 'live')
                FROM generate_series(1, 100) g
                """,
                (org1, g1, org1, g1, org1, g1),
            )

            name_arm1 = f"obj-arm1-{tag}"
            name_arm2 = f"obj-arm2-{tag}"
            name_arm3 = f"obj-arm3-{tag}"
            id_arm4 = f"oid-arm4-{tag}"
            id_arm5_birth = f"oid-arm5-birth-{tag}"
            id_arm5_restatus = f"oid-arm5-restatus-{tag}"

            # Targeted org1 events hitting EVERY arm + nested payload + multi-arm overlap
            targeted_org1 = [
                # seq 5001: Arm 1 (flat EventRecorded object)
                (5001, "EventRecorded", {"eventKind": "github.issue.open", "object": name_arm1}),
                # seq 5002: Arm 2 (EventRecorded about_entities snake_case array)
                (5002, "EventRecorded", {"eventKind": "github.issue.closed", "about_entities": [name_arm2, "noise"]}),
                # seq 5003: Arm 3 (nested payload->event aboutEntities camelCase scalar)
                (5003, "EventRecorded", {
                    "version": "1.0",
                    "event": {"eventKind": "linear.issue.done", "aboutEntities": name_arm3},
                }),
                # seq 5004: Arm 4 (nested payload->event targetObjectId)
                (5004, "EventRecorded", {
                    "version": "1.0",
                    "event": {"eventKind": "github.issue.closed", "object": "renamed-old", "targetObjectId": id_arm4},
                }),
                # seq 5005: Arm 5 birth (ObjectRegistered with string birth status)
                (5005, "ObjectRegistered", {"id": id_arm5_birth, "name": "birth-obj", "status": "superseded"}),
                # seq 5006: Arm 5 restatus (EntityMutated with state.status string)
                (5006, "EntityMutated", {"id": id_arm5_restatus, "label": "Object", "state": {"status": "archived"}}),
                # seq 5007: Non-matching EntityMutated (non-string state.status -> MUST NOT match)
                (5007, "EntityMutated", {"id": id_arm5_restatus, "label": "Object", "state": {"status": 42}}),
                # seq 5008: Multi-arm overlap (matches Arms 1, 2, 3, and 4 simultaneously -> MUST deduplicate to 1 row!)
                (5008, "EventRecorded", {
                    "eventKind": "github.pr.merged",
                    "object": name_arm1,
                    "about_entities": [name_arm2],
                    "aboutEntities": [name_arm3],
                    "targetObjectId": id_arm4,
                }),
                # seq 5009: Non-EventRecorded name-only match must NOT be admitted
                # by the name arms (EventRecorded-only in batch and single-row SQL).
                (5009, "ObjectRegistered", {
                    "id": f"oid-nameonly-{tag}",
                    "name": name_arm1,
                    "status": "superseded",
                    "about_entities": [name_arm1],
                }),
            ]
            for seq, etype, payload in targeted_org1:
                cur.execute(
                    "INSERT INTO public.journal_event (org_id, graph_id, seq, event_type, payload) "
                    "VALUES (%s, %s, %s, %s, %s::jsonb)",
                    (org1, g1, seq, etype, json.dumps(payload)),
                )

            # Tenant 2 holds identical names/ids to verify cross-tenant isolation
            cur.execute(
                "INSERT INTO public.journal_event (org_id, graph_id, seq, event_type, payload) "
                "VALUES (%s, %s, %s, %s, %s::jsonb)",
                (org2, g2, 9001, "EventRecorded", json.dumps({
                    "eventKind": "github.issue.closed",
                    "object": name_arm1,
                    "targetObjectId": id_arm4,
                })),
            )
            cur.execute("ANALYZE public.journal_event")

            batch_names = [name_arm1, name_arm2, name_arm3]
            batch_ids = [id_arm4, id_arm5_birth, id_arm5_restatus]

            # 3. EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) of the 5-arm UNION ALL body
            #    verifies every arm uses its partial index with ZERO Seq Scan.
            cur.execute(
                """
                EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
                SELECT DISTINCT ON (u.seq) u.seq, u.event_type, u.payload
                FROM (
                    SELECT j.seq, j.event_type, j.payload
                    FROM public.journal_event AS j
                    WHERE pg_catalog.cardinality(%s::text[]) > 0
                      AND j.org_id = %s AND j.graph_id = %s
                      AND j.event_type = 'EventRecorded'
                      AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) ->> 'object') IS NOT NULL
                      AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) ->> 'object') = ANY(%s::text[])
                    UNION ALL
                    SELECT j.seq, j.event_type, j.payload
                    FROM public.journal_event AS j
                    WHERE pg_catalog.cardinality(%s::text[]) > 0
                      AND j.org_id = %s AND j.graph_id = %s
                      AND j.event_type = 'EventRecorded'
                      AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) -> 'about_entities') IS NOT NULL
                      AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) -> 'about_entities') ?| %s::text[]
                    UNION ALL
                    SELECT j.seq, j.event_type, j.payload
                    FROM public.journal_event AS j
                    WHERE pg_catalog.cardinality(%s::text[]) > 0
                      AND j.org_id = %s AND j.graph_id = %s
                      AND j.event_type = 'EventRecorded'
                      AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) -> 'aboutEntities') IS NOT NULL
                      AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) -> 'aboutEntities') ?| %s::text[]
                    UNION ALL
                    SELECT j.seq, j.event_type, j.payload
                    FROM public.journal_event AS j
                    WHERE pg_catalog.cardinality(%s::text[]) > 0
                      AND j.org_id = %s AND j.graph_id = %s
                      AND j.event_type = 'EventRecorded'
                      AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) ->> 'targetObjectId') IS NOT NULL
                      AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) ->> 'targetObjectId') = ANY(%s::text[])
                    UNION ALL
                    SELECT j.seq, j.event_type, j.payload
                    FROM public.journal_event AS j
                    WHERE pg_catalog.cardinality(%s::text[]) > 0
                      AND j.org_id = %s AND j.graph_id = %s
                      AND (
                          (j.event_type = 'EntityMutated' AND jsonb_typeof(j.payload -> 'state' -> 'status') = 'string')
                          OR (j.event_type IN ('ObjectRegistered', 'SubjectAdded'))
                      )
                      AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) ->> 'id') = ANY(%s::text[])
                ) AS u
                ORDER BY u.seq ASC
                """,
                (
                    batch_names, org1, g1, batch_names,
                    batch_names, org1, g1, batch_names,
                    batch_names, org1, g1, batch_names,
                    batch_ids, org1, g1, batch_ids,
                    batch_ids, org1, g1, batch_ids,
                ),
            )
            plan_json = cur.fetchone()[0]
            plan_nodes = _walk_plan_nodes(plan_json[0]["Plan"])
            seq_scans = [n for n in plan_nodes if n.get("Node Type") == "Seq Scan"]
            assert not seq_scans, f"Unexpected Seq Scan in 5-arm plan: {seq_scans}"
            used_indexes = {
                n.get("Index Name") for n in plan_nodes if n.get("Index Name")
            }
            assert set(_EXPECTED_INDEXES).issubset(used_indexes), (
                f"Expected all 5 partial indexes in EXPLAIN plan, got {used_indexes}"
            )

            # 4. Run under tortoise_record_app (NOBYPASSRLS): verify index scan counters
            #    across 7 repeated calls (catches generic-plan regression after call 5)
            #    and ZERO Seq Scan on public.journal_event.
            app_conn = psycopg2.connect(app_dsn)
            try:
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
                    cur.execute("SELECT pg_stat_get_numscans('public.journal_event'::regclass)")
                    seq_count = int(cur.fetchone()[0])
                    return idx_counts, seq_count

                before_idx, before_seq = _flush_stats()
                rpc_rows = []
                for _ in range(7):
                    app_cur = rp.scope_connection(app_conn, org1)
                    app_cur.execute(
                        cp._LIFECYCLE_EVENTS_RPC_SQL,
                        (g1, batch_names, batch_ids, None),
                    )
                    rpc_rows = app_cur.fetchall()
                    app_conn.commit()
                after_idx, after_seq = _flush_stats()

                assert after_seq - before_seq == 0, (
                    f"Expected ZERO Seq Scans on public.journal_event under tortoise_record_app "
                    f"(got delta {after_seq - before_seq})"
                )
                for idx in _EXPECTED_INDEXES:
                    delta = after_idx[idx] - before_idx[idx]
                    assert delta >= 7, (
                        f"Expected partial index {idx} to be scanned on all 7 RPC calls "
                        f"(got delta {delta})"
                    )

                # 5. Exact row-for-row parity with direct `_LIFECYCLE_EVENTS_FOR_BATCH_SQL`
                app_cur = rp.scope_connection(app_conn, org1)
                app_cur.execute(
                    cp._LIFECYCLE_EVENTS_FOR_BATCH_SQL + " ORDER BY seq",
                    (org1, g1, batch_names, batch_names, batch_names, batch_ids, batch_ids),
                )
                direct_rows = app_cur.fetchall()
                app_conn.commit()

                assert rpc_rows == direct_rows, (
                    f"RPC rows diverged from direct SQL:\n  rpc:    {rpc_rows}\n  direct: {direct_rows}"
                )
                assert [r[0] for r in rpc_rows] == [5001, 5002, 5003, 5004, 5005, 5006, 5008]

                # End-to-end `_lifecycle_events` (batch + single-row + limit + empty)
                app_cur = rp.scope_connection(app_conn, org1)
                events = cp._lifecycle_events(
                    app_cur, org_id=org1, graph_id=g1,
                    targets=batch_names, target_ids=batch_ids,
                )
                assert [e.seq for e in events] == [5001, 5002, 5003, 5004, 5005, 5006, 5008]
                # Single-row lookup for renamed targetObjectId (Arm 4)
                single = cp._lifecycle_events(
                    app_cur, org_id=org1, graph_id=g1,
                    target="new-renamed-name", target_id=id_arm4,
                )
                assert [e.seq for e in single] == [5004, 5008]
                # Single-row RPC parity with _LIFECYCLE_EVENTS_FOR_ONE_SQL on a
                # non-EventRecorded row that only name-matches (seq 5009): both
                # paths must exclude it and return the same rows.
                app_cur.execute(
                    cp._LIFECYCLE_EVENTS_RPC_SQL,
                    (g1, [name_arm1], [], None),
                )
                rpc_named = [r[0] for r in app_cur.fetchall()]
                app_cur.execute(
                    cp._LIFECYCLE_EVENTS_FOR_ONE_SQL + " ORDER BY seq",
                    (org1, g1, name_arm1, name_arm1, name_arm1, None, None),
                )
                one_named = [r[0] for r in app_cur.fetchall()]
                assert rpc_named == one_named == [5001, 5008], (
                    f"single-row RPC/one-arm SQL diverged: {rpc_named} vs {one_named}"
                )
                # Empty arrays return 0 rows cleanly
                app_cur.execute(cp._LIFECYCLE_EVENTS_RPC_SQL, (g1, [], [], None))
                assert app_cur.fetchall() == []
                # p_limit bounds result count
                app_cur.execute(cp._LIFECYCLE_EVENTS_RPC_SQL, (g1, batch_names, batch_ids, 3))
                assert [r[0] for r in app_cur.fetchall()] == [5001, 5002, 5003]
                app_conn.commit()

                # 6. Cross-tenant isolation + fail-closed 42501
                app_cur = rp.scope_connection(app_conn, org1)
                app_cur.execute(cp._LIFECYCLE_EVENTS_RPC_SQL, (g2, batch_names, batch_ids, None))
                assert app_cur.fetchall() == [], "org1 must see 0 rows of org2 even with g2"
                app_conn.commit()

                app_cur = rp.scope_connection(app_conn, org2)
                app_cur.execute(cp._LIFECYCLE_EVENTS_RPC_SQL, (g2, batch_names, batch_ids, None))
                assert [r[0] for r in app_cur.fetchall()] == [9001]
                app_conn.commit()

                for setup_sql in (
                    "RESET app.current_org_id",
                    "SELECT set_config('app.current_org_id', '', true)",
                ):
                    cu = app_conn.cursor()
                    cu.execute(setup_sql)
                    with pytest.raises(psycopg2.Error) as exc_info:
                        cu.execute(
                            cp._LIFECYCLE_EVENTS_RPC_SQL,
                            (g1, batch_names, batch_ids, None),
                        )
                    assert exc_info.value.pgcode == "42501"
                    app_conn.rollback()
                    cu.close()

                # 7. Real PG16 SAVEPOINT recovery preserves REPEATABLE READ, GUC, and timeout
                sp_cur = app_conn.cursor()
                sp_cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                sp_cur.execute("SET LOCAL statement_timeout = '4321ms'")
                sp_cur.execute(rp.TENANT_GUC_SQL, (org1,))
                sp_cur.execute(f"SAVEPOINT {cp._LIFECYCLE_EVENTS_RPC_SAVEPOINT}")
                with pytest.raises(psycopg2.Error) as missing_exc:
                    sp_cur.execute("SELECT * FROM public.nonexistent_lifecycle_rpc_16656()")
                assert missing_exc.value.pgcode == "42883"
                sp_cur.execute(f"ROLLBACK TO SAVEPOINT {cp._LIFECYCLE_EVENTS_RPC_SAVEPOINT}")
                sp_cur.execute(f"RELEASE SAVEPOINT {cp._LIFECYCLE_EVENTS_RPC_SAVEPOINT}")
                sp_cur.execute(
                    "SELECT current_setting('app.current_org_id', true), "
                    "current_setting('statement_timeout'), "
                    "current_setting('transaction_isolation')"
                )
                assert sp_cur.fetchone() == (org1, "4321ms", "repeatable read")
                app_conn.commit()
                sp_cur.close()
            finally:
                app_conn.close()
        finally:
            # `public.journal_event` is append-only by trigger unless
            # `app.record_journal_purge = 'on'` is set inside a transaction.
            cleanup_conn = psycopg2.connect(owner_dsn)
            try:
                cc = cleanup_conn.cursor()
                cc.execute("SET LOCAL app.record_journal_purge = 'on'")
                cc.execute(
                    "DELETE FROM public.journal_event WHERE org_id IN (%s, %s)",
                    (org1, org2),
                )
                cc.execute("DELETE FROM public.graphs WHERE id IN (%s, %s)", (g1, g2))
                cc.execute("DELETE FROM public.organizations WHERE id IN (%s, %s)", (org1, org2))
                cleanup_conn.commit()
                cc.close()
            finally:
                cleanup_conn.close()
    finally:
        owner_conn.close()
