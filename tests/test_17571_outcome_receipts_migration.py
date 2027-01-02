"""#17571 Stage 1 — `public.outcome_sink_receipts` migration, unified append-only
trigger, two-tier DB privileges, FORCE RLS, bidirectional SQL CHECK parity, and
`record_backup` round-trip.

DB-free unit tests always run in `core`. Live Postgres tests skip ONLY when
`TEST_RECORD_DB_URI` (or `TEST_RECORD_SCRATCH_URI` for the restore drill) is
unset; CI `test-record-postgres` sets both and fails on any skip.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock, call
from urllib.parse import urlsplit, urlunsplit

import pytest

from tortoise import outcome_sink as osink
from tortoise import record_backup as rb
from tortoise import record_projection as rp
from tortoise.hosted_backup import MemoryStorage

pytestmark = pytest.mark.record_postgres

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_NAME = "20261231010000_record_outcome_sink_receipts.sql"
MIGRATION_PATH = REPO_ROOT / "supabase" / "migrations" / MIGRATION_NAME
TABLE_NAME = "outcome_sink_receipts"
RECORD_DB_ENV = "TEST_RECORD_DB_URI"
SCRATCH_DB_ENV = "TEST_RECORD_SCRATCH_URI"
PG_CLIENT_IMAGE_ENV = "TEST_RECORD_PG_CLIENT_IMAGE"
_DRILL_KEY = b"0123456789abcdef0123456789abcdef"

_EXPECTED_COLUMN_TYPES = {
    "org_id": "text",
    "graph_id": "text",
    "receipt_id": "text",
    "metrics_window": "text",
    "event_id": "text",
    "schema_version": "text",
    "payload_json": "jsonb",
    "cache_fold_disclosure": "jsonb",
    "commit_attempt_id": "uuid",
    "created_at": "timestamptz",
}

_PROD_COMPAT_PREAMBLE = """
DO $$ BEGIN
  CREATE ROLE anon NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
  CREATE ROLE authenticated NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
  CREATE ROLE service_role NOLOGIN BYPASSRLS;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT ALL ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT ON TABLES TO authenticated;

CREATE TABLE IF NOT EXISTS public.organizations (
    id text PRIMARY KEY,
    name text NOT NULL,
    graph_name text
);
CREATE TABLE IF NOT EXISTS public.graphs (
    id text PRIMARY KEY,
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    name text NOT NULL,
    namespace text,
    kind text NOT NULL DEFAULT 'custom',
    status text NOT NULL DEFAULT 'active',
    deleted_at timestamptz,
    purged_at timestamptz,
    UNIQUE (org_id, id)
);
"""


def _valid_event_id(seed: str) -> str:
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[
        : osink.OUTCOME_EVENT_ID_HEX_LEN
    ]
    return f"{osink.OUTCOME_EVENT_ID_PREFIX}{digest}"


def _sample_payload(receipt_id: str, window: str = "24h") -> dict[str, Any]:
    return {
        "schema_version": osink.OUTCOME_SINK_SCHEMA_VERSION,
        "receipt_id": receipt_id,
        "post_id": "post_17571_stage1",
        "workspace_id": "ws_stage1",
        "account": "@example",
        "platform": "twitter",
        "artifact_kind": "original",
        "format": "text",
        "draft_tps": ["tp_1"],
        "final_tps": ["tp_1"],
        "added_tps": [],
        "removed_tps": [],
        "retained_tps": ["tp_1"],
        "edit_classification": "verbatim",
        "edit_distance": 0.0,
        "tier": None,
        "published_at": "2026-12-30T12:00:00Z",
        "metrics_snapshot": {
            "window": window,
            "impressions": 100,
            "likes": 5,
            "replies": 1,
            "reposts": 0,
            "saves": 2,
            "profile_visits": 3,
            "follow_backs": 0,
        },
    }


def _replace_db_name(dsn: str, db_name: str) -> str:
    # Preserve the query so the identity guard can reject coordinate overrides.
    return urlunsplit(urlsplit(dsn)._replace(path=f"/{db_name}"))


def _connect_pinned(psycopg2, dsn: str):
    return psycopg2.connect(**rb._connect_kwargs(dsn))


def _refuse_ambiguous_pgport(*labeled_dsns: tuple[str, str]) -> None:
    if os.environ.get("PGPORT"):
        for label, dsn in labeled_dsns:
            if "PGPORT" not in rb.libpq_env(dsn, ambient=True):
                raise rb.RecordRestoreRefused(
                    f"PGPORT is set but the {label} DSN omits an explicit port"
                )


def _driver():
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres, skipping Stage 1 DB check")
    psycopg2 = pytest.importorskip(
        "psycopg2", reason="psycopg2-binary is the record's driver ([postgres] extra)"
    )
    return dsn, psycopg2


def _seed_org_and_graph(cur, org_id: str, graph_id: str) -> None:
    cur.execute(
        "INSERT INTO public.organizations (id, name, graph_name) "
        "VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING",
        (org_id, org_id, graph_id),
    )
    cur.execute(
        "INSERT INTO public.graphs (id, org_id, name, namespace) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
        (graph_id, org_id, graph_id, f"org_{org_id}_{graph_id}"),
    )


def _insert_receipt(
    cur,
    *,
    org_id: str,
    graph_id: str,
    receipt_id: str,
    window: str = "24h",
    event_id: str | None = None,
    schema_version: str = osink.OUTCOME_SINK_SCHEMA_VERSION,
    payload_json: Any = None,
    disclosure: Any = None,
    commit_attempt_id: str | None = None,
) -> str:
    eid = event_id or _valid_event_id(f"{graph_id}:{receipt_id}:{window}")
    attempt = commit_attempt_id or str(uuid.uuid4())
    payload = _sample_payload(receipt_id, window) if payload_json is None else payload_json
    payload_raw = payload if isinstance(payload, str) else json.dumps(payload)
    disc_raw = None if disclosure is None else (
        disclosure if isinstance(disclosure, str) else json.dumps(disclosure)
    )
    cur.execute(
        "INSERT INTO public.outcome_sink_receipts "
        "(org_id, graph_id, receipt_id, metrics_window, event_id, schema_version, "
        " payload_json, cache_fold_disclosure, commit_attempt_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::uuid)",
        (org_id, graph_id, receipt_id, window, eid, schema_version,
         payload_raw, disc_raw, attempt),
    )
    return eid


def _pg_client_runner(workdir: Path):
    explicit_image = os.environ.get(PG_CLIENT_IMAGE_ENV)
    if not explicit_image and shutil.which("pg_dump") and shutil.which("pg_restore"):
        return None
    if explicit_image:
        image = explicit_image
    else:
        from tests.test_9567_record_capstone import _client_image

        image = _client_image()

    def run(argv, *, env=None, capture_output=True, text=True, timeout=None, **_ignored):
        forwarded = {k: v for k, v in (env or {}).items() if k.startswith("PG")}
        cmd = ["docker", "run", "--rm", "--network", "host", "-v", f"{workdir}:{workdir}"]
        for key in sorted(forwarded):
            cmd += ["--env", key]
        cmd += [image, *argv]
        return subprocess.run(
            cmd,
            env={**forwarded, **({"PATH": os.environ["PATH"]} if "PATH" in os.environ else {})},
            capture_output=True,
            text=True,
            timeout=timeout or 300,
        )

    return run


@pytest.fixture(scope="module")
def isolated_record_db():
    """Disposable DB with production-compatible `ON DELETE CASCADE` + `deleted_at`."""
    with _isolated_record_db(*_driver()) as db:
        yield db


@contextlib.contextmanager
def _isolated_record_db(base_dsn, psycopg2):
    from tests.test_9078_record_written_by_production_path import RECORD_MIGRATION_FILES

    db_name = f"tortoise_17571_{uuid.uuid4().hex[:12]}"
    test_dsn = _replace_db_name(base_dsn, db_name)
    rb.refuse_same_database(base_dsn, test_dsn)
    _refuse_ambiguous_pgport(("base", base_dsn), ("test", test_dsn))

    with contextlib.closing(_connect_pinned(psycopg2, base_dsn)) as admin:
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{db_name}"')

    try:
        with contextlib.closing(_connect_pinned(psycopg2, test_dsn)) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SELECT current_database()")
                if cur.fetchone() != (db_name,):
                    raise rb.RecordRestoreRefused(
                        "current_database() differs from the disposable database"
                    )
                cur.execute(_PROD_COMPAT_PREAMBLE)
                for path in RECORD_MIGRATION_FILES:
                    cur.execute(path.read_text(encoding="utf-8"))
            yield test_dsn, conn, psycopg2
    finally:
        with contextlib.closing(_connect_pinned(psycopg2, base_dsn)) as drop_admin:
            drop_admin.autocommit = True
            with drop_admin.cursor() as cur:
                cur.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')


# ── DB-free unit tests ──────────────────────────────────────────────────────


def test_outcome_sink_receipts_registered_in_record_projection_not_node_tables():
    assert MIGRATION_NAME in rp.RECORD_MIGRATIONS
    assert TABLE_NAME in rp.THE_RECORD_TABLES
    assert TABLE_NAME not in rp.NODE_TABLES
    assert rp.table_columns()[TABLE_NAME] == set(_EXPECTED_COLUMN_TYPES)
    assert rp.column_types()[TABLE_NAME] == _EXPECTED_COLUMN_TYPES


def test_migration_defines_unified_append_only_trigger_and_revoke_before_grant():
    sql = MIGRATION_PATH.read_text(encoding="utf-8")

    assert sql.count("CREATE OR REPLACE FUNCTION public.record_table_is_append_only()") == 1
    assert "journal_event_is_append_only" not in sql
    assert re.search(
        r"CREATE\s+OR\s+REPLACE\s+TRIGGER\s+trg_journal_event_append_only\s+"
        r"BEFORE\s+UPDATE\s+OR\s+DELETE\s+ON\s+public\.journal_event\s+"
        r"FOR\s+EACH\s+ROW\s+EXECUTE\s+FUNCTION\s+public\.record_table_is_append_only\(\)\s*;",
        sql,
    )
    assert re.search(
        r"CREATE\s+OR\s+REPLACE\s+TRIGGER\s+trg_outcome_sink_receipts_append_only\s+"
        r"BEFORE\s+UPDATE\s+OR\s+DELETE\s+ON\s+public\.outcome_sink_receipts\s+"
        r"FOR\s+EACH\s+ROW\s+EXECUTE\s+FUNCTION\s+public\.record_table_is_append_only\(\)\s*;",
        sql,
    )

    revoke_idx = sql.index(
        "REVOKE ALL ON public.outcome_sink_receipts FROM tortoise_record_app;"
    )
    grant_idx = sql.index(
        "GRANT SELECT, INSERT ON public.outcome_sink_receipts TO tortoise_record_app;"
    )
    assert revoke_idx < grant_idx


def test_outcome_event_id_constants_and_migration_check_vocabulary():
    assert osink.OUTCOME_EVENT_ID_PREFIX == "outcome_receipt_"
    assert osink.OUTCOME_EVENT_ID_HEX_LEN == 24
    assert osink.OUTCOME_EVENT_ID_PATTERN == r"^outcome_receipt_[0-9a-f]{24}$"

    valid = _valid_event_id("g:r:24h")
    assert re.fullmatch(osink.OUTCOME_EVENT_ID_PATTERN, valid)
    for bad in (
        "wrong_prefix_" + "a" * 24,
        "outcome_receipt_" + "a" * 23,
        "outcome_receipt_" + "a" * 25,
        "outcome_receipt_" + "A" * 24,
    ):
        assert re.fullmatch(osink.OUTCOME_EVENT_ID_PATTERN, bad) is None

    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    window_match = re.search(r"metrics_window\s+text\s+NOT\s+NULL\s+CHECK\s*\(metrics_window\s+IN\s*\(([^)]+)\)\)", sql)
    assert window_match is not None
    sql_windows = set(re.findall(r"'([^']+)'", window_match.group(1)))
    assert sql_windows == osink.METRIC_WINDOWS

    schema_match = re.search(r"schema_version\s+text\s+NOT\s+NULL\s+CHECK\s*\(schema_version\s*=\s*'([^']+)'\)", sql)
    assert schema_match is not None
    assert schema_match.group(1) == osink.OUTCOME_SINK_SCHEMA_VERSION

    eid_match = re.search(r"event_id\s+text\s+NOT\s+NULL\s+CHECK\s*\(event_id\s*~\s*'([^']+)'\)", sql)
    assert eid_match is not None
    assert eid_match.group(1) == osink.OUTCOME_EVENT_ID_PATTERN


# ── Live Postgres tests ─────────────────────────────────────────────────────


def _effective_privs(cur, role: str, table: str) -> set[str]:
    # The owner's default ACL lists all table privileges, including MAINTAIN on PG17+.
    cur.execute(
        "SELECT privilege_type FROM aclexplode(acldefault('r', current_user::regrole::oid)) "
        "WHERE has_table_privilege(%s, %s, privilege_type)",
        (role, f"public.{table}"),
    )
    return {priv for (priv,) in cur.fetchall()}


def _trigger_matches_unified(cur, table: str, trigger_name: str) -> bool:
    cur.execute(
        "SELECT t.tgfoid = 'public.record_table_is_append_only()'::regprocedure "
        "FROM pg_trigger t "
        "WHERE t.tgrelid = %s::regclass AND t.tgname = %s AND NOT t.tgisinternal",
        (f"public.{table}", trigger_name),
    )
    row = cur.fetchone()
    return bool(row and row[0])


def test_pg_two_tier_immutability_grant_drift_repair_and_unified_trigger(isolated_record_db):
    from tests.test_9078_record_written_by_production_path import _app_role_dsn

    test_dsn, owner_conn, psycopg2 = isolated_record_db
    org_id = f"org-17571-imm-{uuid.uuid4().hex[:8]}"
    graph_id = f"g-17571-imm-{uuid.uuid4().hex[:8]}"
    migration_sql = MIGRATION_PATH.read_text(encoding="utf-8")

    with owner_conn.cursor() as cur:
        assert _trigger_matches_unified(cur, "journal_event", "trg_journal_event_append_only")
        assert _trigger_matches_unified(cur, TABLE_NAME, "trg_outcome_sink_receipts_append_only")
        assert _effective_privs(cur, "tortoise_record_app", TABLE_NAME) == {"SELECT", "INSERT"}

        # Drift privileges, reapply migration, confirm REVOKE ALL repairs drift
        # AND both triggers remain wired to the unified function.
        cur.execute(
            "GRANT UPDATE, DELETE, TRUNCATE ON public.outcome_sink_receipts TO tortoise_record_app"
        )
        assert {"UPDATE", "DELETE", "TRUNCATE"} <= _effective_privs(
            cur, "tortoise_record_app", TABLE_NAME
        )
        cur.execute(migration_sql)
        assert _effective_privs(cur, "tortoise_record_app", TABLE_NAME) == {"SELECT", "INSERT"}
        assert _trigger_matches_unified(cur, "journal_event", "trg_journal_event_append_only")
        assert _trigger_matches_unified(cur, TABLE_NAME, "trg_outcome_sink_receipts_append_only")

        _seed_org_and_graph(cur, org_id, graph_id)
        cur.execute(
            "INSERT INTO public.journal_event "
            "(org_id, graph_id, seq, event_type, node_label, node_key, payload) "
            "VALUES (%s, %s, 1, 'EventRecorded', 'Event', 'ev_1', '{\"type\":\"EventRecorded\"}'::jsonb)",
            (org_id, graph_id),
        )
        eid = _insert_receipt(cur, org_id=org_id, graph_id=graph_id, receipt_id="rcpt_imm_1")

    # Runtime role: 42501 even when app.record_journal_purge='on'.
    app_conn = _connect_pinned(psycopg2, _app_role_dsn(test_dsn))
    app_conn.autocommit = False
    try:
        with app_conn.cursor() as cur:
            rp.scope_connection(app_conn, org_id)
            cur.execute("SELECT set_config('app.record_journal_purge', 'on', true)")
            with pytest.raises(Exception) as upd_exc:
                cur.execute(
                    "UPDATE public.outcome_sink_receipts SET receipt_id = 'tampered' "
                    "WHERE org_id = %s AND graph_id = %s",
                    (org_id, graph_id),
                )
            assert getattr(upd_exc.value, "pgcode", None) == "42501"
            app_conn.rollback()

            rp.scope_connection(app_conn, org_id)
            cur.execute("SELECT set_config('app.record_journal_purge', 'on', true)")
            with pytest.raises(Exception) as del_exc:
                cur.execute(
                    "DELETE FROM public.outcome_sink_receipts WHERE org_id = %s AND graph_id = %s",
                    (org_id, graph_id),
                )
            assert getattr(del_exc.value, "pgcode", None) == "42501"
            app_conn.rollback()
    finally:
        app_conn.close()

    # Privileged role (table owner): trigger raises P0001 with table-specific text.
    tx_conn = _connect_pinned(psycopg2, test_dsn)
    tx_conn.autocommit = False
    try:
        with tx_conn.cursor() as cur:
            for table, stmt, expected_op in (
                ("journal_event", "UPDATE public.journal_event SET event_type = 'Tampered' WHERE org_id = %s", "UPDATE"),
                ("journal_event", "DELETE FROM public.journal_event WHERE org_id = %s", "DELETE"),
                (TABLE_NAME, "UPDATE public.outcome_sink_receipts SET receipt_id = 'tampered' WHERE org_id = %s", "UPDATE"),
                (TABLE_NAME, "DELETE FROM public.outcome_sink_receipts WHERE org_id = %s", "DELETE"),
            ):
                cur.execute("SAVEPOINT sp_trig")
                with pytest.raises(Exception) as exc:
                    cur.execute(stmt, (org_id,))
                assert getattr(exc.value, "pgcode", None) == "P0001"
                assert f"public.{table} is append-only: {expected_op} is refused" in str(exc.value)
                cur.execute("ROLLBACK TO SAVEPOINT sp_trig")

            # UPDATE stays refused even when purge GUC is 'on'.
            cur.execute("SELECT set_config('app.record_journal_purge', 'on', true)")
            for table, stmt in (
                ("journal_event", "UPDATE public.journal_event SET event_type = 'Tampered' WHERE org_id = %s"),
                (TABLE_NAME, "UPDATE public.outcome_sink_receipts SET receipt_id = 'tampered' WHERE org_id = %s"),
            ):
                cur.execute("SAVEPOINT sp_upd_purge")
                with pytest.raises(Exception) as exc:
                    cur.execute(stmt, (org_id,))
                assert getattr(exc.value, "pgcode", None) == "P0001"
                assert f"public.{table} is append-only: UPDATE is refused" in str(exc.value)
                cur.execute("ROLLBACK TO SAVEPOINT sp_upd_purge")

            # Authorized DELETE positive control with purge GUC 'on' inside rolled-back savepoint.
            cur.execute("SAVEPOINT sp_auth_del")
            cur.execute("DELETE FROM public.outcome_sink_receipts WHERE org_id = %s", (org_id,))
            assert cur.rowcount == 1
            cur.execute("DELETE FROM public.journal_event WHERE org_id = %s", (org_id,))
            assert cur.rowcount == 1
            cur.execute("ROLLBACK TO SAVEPOINT sp_auth_del")
        tx_conn.rollback()
    finally:
        tx_conn.close()

    # Explicit service_role verification: row-level trigger must refuse UPDATE
    # and DELETE with purge unset, and refuse UPDATE even with purge 'on'.
    svc_conn = _connect_pinned(psycopg2, test_dsn)
    svc_conn.autocommit = False
    try:
        with svc_conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("SELECT current_user")
            assert cur.fetchone()[0] == "service_role"

            for stmt, expected_op in (
                ("UPDATE public.outcome_sink_receipts SET receipt_id = 'tampered' WHERE org_id = %s", "UPDATE"),
                ("DELETE FROM public.outcome_sink_receipts WHERE org_id = %s", "DELETE"),
            ):
                cur.execute("SAVEPOINT sp_svc_trig")
                with pytest.raises(Exception) as exc:
                    cur.execute(stmt, (org_id,))
                assert getattr(exc.value, "pgcode", None) == "P0001"
                assert f"public.{TABLE_NAME} is append-only: {expected_op} is refused" in str(exc.value)
                cur.execute("ROLLBACK TO SAVEPOINT sp_svc_trig")

            cur.execute("SELECT set_config('app.record_journal_purge', 'on', true)")
            cur.execute("SAVEPOINT sp_svc_upd_purge")
            with pytest.raises(Exception) as exc:
                cur.execute(
                    "UPDATE public.outcome_sink_receipts SET receipt_id = 'tampered' WHERE org_id = %s",
                    (org_id,),
                )
            assert getattr(exc.value, "pgcode", None) == "P0001"
            assert f"public.{TABLE_NAME} is append-only: UPDATE is refused" in str(exc.value)
            cur.execute("ROLLBACK TO SAVEPOINT sp_svc_upd_purge")

            cur.execute("SAVEPOINT sp_svc_auth_del")
            cur.execute("DELETE FROM public.outcome_sink_receipts WHERE org_id = %s", (org_id,))
            assert cur.rowcount == 1
            cur.execute("ROLLBACK TO SAVEPOINT sp_svc_auth_del")
        svc_conn.rollback()
    finally:
        svc_conn.close()

    # Graph soft-delete + restore preserves receipt row; purge_org_record as
    # service_role (matching production's EXECUTE grant) cascades both tables.
    with owner_conn.cursor() as cur:
        for previous, status in (("active", "deleted"), ("deleted", "active")):
            cur.execute(
                "UPDATE public.graphs SET status = %s, "
                "deleted_at = CASE WHEN %s THEN now() ELSE NULL END "
                "WHERE org_id = %s AND id = %s AND kind = 'custom' "
                "AND status = %s AND purged_at IS NULL "
                "RETURNING status, deleted_at IS NOT NULL, purged_at",
                (status, status == "deleted", org_id, graph_id, previous),
            )
            assert cur.rowcount == 1
            assert cur.fetchone() == (status, status == "deleted", None)
            cur.execute(
                "SELECT event_id FROM public.outcome_sink_receipts "
                "WHERE org_id = %s AND graph_id = %s",
                (org_id, graph_id),
            )
            assert cur.fetchall() == [(eid,)]

    purge_conn = _connect_pinned(psycopg2, test_dsn)
    purge_conn.autocommit = False
    try:
        with purge_conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("SELECT current_user")
            assert cur.fetchone()[0] == "service_role"
            cur.execute("SELECT public.purge_org_record(%s)", (org_id,))
        purge_conn.commit()
    finally:
        purge_conn.close()

    with owner_conn.cursor() as cur:
        for tbl in ("outcome_sink_receipts", "journal_event", "graphs"):
            cur.execute(f"SELECT count(*) FROM public.{tbl} WHERE org_id = %s", (org_id,))
            assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM public.organizations WHERE id = %s", (org_id,))
        assert cur.fetchone()[0] == 0


def test_pg_rls_force_rls_and_cross_tenant_isolation(isolated_record_db):
    from tests.test_9078_record_written_by_production_path import _app_role_dsn

    test_dsn, owner_conn, psycopg2 = isolated_record_db
    tag = uuid.uuid4().hex[:8]
    org_a, graph_a = f"org-17571-a-{tag}", f"g-17571-a-{tag}"
    graph_a2 = f"g-17571-a2-{tag}"
    org_b, graph_b = f"org-17571-b-{tag}", f"g-17571-b-{tag}"
    tenants = [(org_a, graph_a), (org_a, graph_a2), (org_b, graph_b)]
    shared_eid = _valid_event_id(f"shared-{tag}")

    with owner_conn.cursor() as cur:
        cur.execute(
            "SELECT relrowsecurity, relforcerowsecurity "
            "FROM pg_class WHERE oid = 'public.outcome_sink_receipts'::regclass"
        )
        assert cur.fetchone() == (True, True)
        assert _effective_privs(cur, "authenticated", TABLE_NAME) == {"SELECT"}
        assert _effective_privs(cur, "anon", TABLE_NAME) == set()
        for org, graph in tenants:
            _seed_org_and_graph(cur, org, graph)

    app_conn = _connect_pinned(psycopg2, _app_role_dsn(test_dsn))
    app_conn.autocommit = False
    try:
        # Both keys must be reusable even within the same organization.
        for org, graph in tenants:
            with app_conn, rp.scope_connection(app_conn, org) as cur:
                _insert_receipt(
                    cur, org_id=org, graph_id=graph, receipt_id="rcpt_shared",
                    window="24h", event_id=shared_eid,
                )
                assert cur.rowcount == 1

        with contextlib.closing(_connect_pinned(psycopg2, test_dsn)) as reader:
            for scope, expected in ((org_a, tenants[:2]), (org_b, tenants[2:]), (None, [])):
                with reader, reader.cursor() as cur:
                    cur.execute("SET LOCAL ROLE authenticated")
                    if scope is not None:
                        cur.execute("SELECT set_config('app.current_org_id', %s, true)", (scope,))
                    cur.execute("SELECT org_id, graph_id FROM public.outcome_sink_receipts")
                    assert sorted(cur.fetchall()) == sorted(expected)

        with app_conn.cursor() as cur:
            rp.scope_connection(app_conn, org_a)
            cur.execute(
                "SELECT org_id, graph_id FROM public.outcome_sink_receipts"
            )
            assert sorted(cur.fetchall()) == sorted(tenants[:2])

            with pytest.raises(Exception) as cross_exc:
                _insert_receipt(cur, org_id=org_b, graph_id=graph_b, receipt_id="rcpt_b_cross")
            assert getattr(cross_exc.value, "pgcode", None) == "42501"
            app_conn.rollback()

            # Unset GUC: silent 0 rows on SELECT, loud 42501 on INSERT.
            cur.execute("SELECT count(*) FROM public.outcome_sink_receipts")
            assert cur.fetchone()[0] == 0
            with pytest.raises(Exception) as unscoped_exc:
                _insert_receipt(cur, org_id=org_a, graph_id=graph_a, receipt_id="rcpt_a_unscoped")
            assert getattr(unscoped_exc.value, "pgcode", None) == "42501"
            app_conn.rollback()
    finally:
        app_conn.close()
        with owner_conn.cursor() as cur:
            cur.execute("SELECT public.purge_org_record(%s)", (org_a,))
            cur.execute("SELECT public.purge_org_record(%s)", (org_b,))


def test_pg_bidirectional_check_constraints_and_pk_unique_parity(isolated_record_db):
    test_dsn, owner_conn, psycopg2 = isolated_record_db
    tag = uuid.uuid4().hex[:8]
    org_id, graph_id = f"org-17571-chk-{tag}", f"g-17571-chk-{tag}"

    with owner_conn.cursor() as cur:
        cur.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_catalog.pg_constraint "
            "WHERE conrelid = 'public.outcome_sink_receipts'::regclass AND contype = 'c'"
        )
        defs = [row[0] for row in cur.fetchall()]
        joined = "\n".join(defs)

        win_def = next(d for d in defs if "metrics_window" in d)
        assert set(re.findall(r"'([^']+)'", win_def)) == osink.METRIC_WINDOWS

        ver_def = next(d for d in defs if "schema_version" in d)
        assert re.findall(r"'([^']+)'", ver_def) == [osink.OUTCOME_SINK_SCHEMA_VERSION]

        eid_def = next(d for d in defs if "event_id" in d)
        assert re.findall(r"'([^']+)'", eid_def) == [osink.OUTCOME_EVENT_ID_PATTERN]
        assert "jsonb_typeof(payload_json)" in joined
        assert "jsonb_typeof(cache_fold_disclosure)" in joined

        cur.execute(
            "SELECT c.conname, c.contype, c.conindid, "
            "       ARRAY(SELECT a.attname "
            "             FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord) "
            "             JOIN pg_catalog.pg_attribute a "
            "               ON a.attrelid = c.conrelid AND a.attnum = k.attnum "
            "             ORDER BY k.ord) "
            "FROM pg_catalog.pg_constraint c "
            "WHERE c.conrelid = 'public.outcome_sink_receipts'::regclass "
            "  AND c.contype IN ('p', 'u')"
        )
        key_rows = cur.fetchall()
        assert sorted(contype for _, contype, _, _ in key_rows) == ["p", "u"], (
            f"unexpected key constraints on {TABLE_NAME}: {key_rows}"
        )
        # Standalone unique indexes can reject writes without a pg_constraint row.
        cur.execute(
            "SELECT indexrelid FROM pg_catalog.pg_index "
            "WHERE indrelid = 'public.outcome_sink_receipts'::regclass AND indisunique"
        )
        assert {oid for (oid,) in cur.fetchall()} == {oid for _, _, oid, _ in key_rows}
        key_constraints = {contype: (conname, cols) for conname, contype, _, cols in key_rows}
        pk_conname, pk_cols = key_constraints["p"]
        uq_conname, uq_cols = key_constraints["u"]
        assert pk_cols == ["org_id", "graph_id", "receipt_id", "metrics_window"]
        assert uq_cols == ["org_id", "graph_id", "event_id"]
        assert pk_conname != uq_conname

        _seed_org_and_graph(cur, org_id, graph_id)

    tx_conn = _connect_pinned(psycopg2, test_dsn)
    tx_conn.autocommit = False
    try:
        with tx_conn.cursor() as cur:
            first_eid = None
            inserted_eids: set[str] = set()
            for win in sorted(osink.METRIC_WINDOWS):
                eid = _insert_receipt(cur, org_id=org_id, graph_id=graph_id,
                                      receipt_id="rcpt_win", window=win)
                inserted_eids.add(eid)
                first_eid = first_eid or eid

            # Invalid CHECK values -> 23514.
            bad_cases = (
                {"receipt_id": "bad_w", "window": "48h"},
                {"receipt_id": "bad_e1", "event_id": "wrong_" + "a" * 24},
                {"receipt_id": "bad_e2", "event_id": "outcome_receipt_" + "a" * 23},
                {"receipt_id": "bad_e3", "event_id": "outcome_receipt_" + "a" * 25},
                {"receipt_id": "bad_e4", "event_id": "outcome_receipt_" + "A" * 24},
                {"receipt_id": "bad_s", "schema_version": "dmeer.outcome_sink.v2"},
                {"receipt_id": "bad_p", "payload_json": "[]"},
                {"receipt_id": "bad_d", "disclosure": "123"},
            )
            for kwargs in bad_cases:
                cur.execute("SAVEPOINT sp_bad")
                with pytest.raises(Exception) as exc:
                    _insert_receipt(cur, org_id=org_id, graph_id=graph_id, **kwargs)
                assert getattr(exc.value, "pgcode", None) == "23514", kwargs
                cur.execute("ROLLBACK TO SAVEPOINT sp_bad")

            # Duplicate PK with a distinct valid event_id -> 23505 on pk_conname.
            distinct_eid = _valid_event_id(f"{graph_id}:distinct-pk-test:{tag}")
            assert distinct_eid not in inserted_eids
            cur.execute("SAVEPOINT sp_pk")
            with pytest.raises(Exception) as pk_exc:
                _insert_receipt(cur, org_id=org_id, graph_id=graph_id,
                                receipt_id="rcpt_win", window="24h",
                                event_id=distinct_eid)
            assert getattr(pk_exc.value, "pgcode", None) == "23505"
            assert getattr(getattr(pk_exc.value, "diag", None), "constraint_name", None) == pk_conname
            cur.execute("ROLLBACK TO SAVEPOINT sp_pk")

            # Distinct PK sharing (org_id, graph_id, event_id) -> 23505 on uq_conname.
            cur.execute("SAVEPOINT sp_uq")
            with pytest.raises(Exception) as uq_exc:
                _insert_receipt(cur, org_id=org_id, graph_id=graph_id,
                                receipt_id="rcpt_other", window="24h",
                                event_id=first_eid)
            assert getattr(uq_exc.value, "pgcode", None) == "23505"
            assert getattr(getattr(uq_exc.value, "diag", None), "constraint_name", None) == uq_conname
            cur.execute("ROLLBACK TO SAVEPOINT sp_uq")
        tx_conn.rollback()
    finally:
        tx_conn.close()
        with owner_conn.cursor() as cur:
            cur.execute("SELECT public.purge_org_record(%s)", (org_id,))


@pytest.fixture
def clean_libpq_env(monkeypatch):
    for name in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGPORT"):
        monkeypatch.delenv(name, raising=False)


def test_record_backup_refuses_equivalent_scratch_before_connecting(tmp_path, clean_libpq_env):
    driver = Mock()
    with pytest.raises(rb.RecordRestoreRefused, match="SAME database"):
        _run_backup_round_trip(
            "postgresql://source@127.0.0.1:5432/record",
            "postgresql://scratch@127.0.0.1/record",
            driver,
            tmp_path,
        )
    driver.connect.assert_not_called()


@pytest.mark.parametrize(
    ("source_dsn", "scratch_dsn", "missing_port"),
    [
        (
            "postgresql://source@127.0.0.1/record",
            "postgresql://scratch@127.0.0.1:55432/record",
            "source",
        ),
        (
            "postgresql://source@127.0.0.1:55433/record",
            "postgresql://scratch@127.0.0.1/record",
            "scratch",
        ),
        (
            "postgresql://source@127.0.0.1/record",
            "postgresql://scratch@127.0.0.1/scratch",
            "source",
        ),
    ],
)
@pytest.mark.parametrize("pgport", ["55432", "   "])
def test_record_backup_refuses_ambiguous_ambient_pgport_before_connecting(
    tmp_path, monkeypatch, clean_libpq_env, source_dsn, scratch_dsn, missing_port, pgport
):
    monkeypatch.setenv("PGPORT", pgport)
    driver = Mock()
    with pytest.raises(rb.RecordRestoreRefused, match=rf"PGPORT.*{missing_port} DSN"):
        _run_backup_round_trip(source_dsn, scratch_dsn, driver, tmp_path)
    driver.connect.assert_not_called()


@pytest.mark.parametrize("query", ["", "?connect_timeout=0", "?connect_timeout=13"])
def test_connect_pinned_uses_explicit_libpq_coordinates(monkeypatch, clean_libpq_env, query):
    monkeypatch.setenv("PGPORT", "55432")
    monkeypatch.setenv("PGDATABASE", "other")
    monkeypatch.setenv("PGUSER", "other")
    monkeypatch.setenv("PGCONNECT_TIMEOUT", "99")
    driver = Mock()
    _connect_pinned(driver, "postgresql://source@127.0.0.1/record" + query)
    args, kwargs = driver.connect.call_args
    assert not args
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == "5432"
    assert kwargs["dbname"] == "record"
    assert kwargs["user"] == "source"
    assert kwargs["connect_timeout"] == rb.RECORD_CONNECT_TIMEOUT_S

    _connect_pinned(driver, "postgresql://scratch@127.0.0.1:55432/record")
    assert driver.connect.call_args.kwargs["port"] == "55432"


@pytest.mark.parametrize("query", ["?dbname=base", "?%64bname=base", "?port=55432", ""])
def test_isolated_db_refuses_ambiguous_target_before_connecting(monkeypatch, clean_libpq_env, query):
    if not query:
        monkeypatch.setenv("PGPORT", "   ")
    driver = Mock()
    with (
        pytest.raises(rb.RecordRestoreRefused, match="query string" if query else "PGPORT"),
        _isolated_record_db("postgresql://owner@127.0.0.1/base" + query, driver),
    ):
        pytest.fail("ambiguous database accepted")
    driver.connect.assert_not_called()


def test_isolated_db_checks_identity_before_schema_setup(clean_libpq_env):
    driver = Mock()
    admin, conn, drop_admin = MagicMock(), MagicMock(), MagicMock()
    driver.connect.side_effect = [admin, conn, drop_admin]
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = ("base",)
    with (
        pytest.raises(rb.RecordRestoreRefused, match="current_database"),
        _isolated_record_db("postgresql://owner@127.0.0.1/base?sslmode=disable", driver),
    ):
        pytest.fail("wrong database accepted")
    cur.execute.assert_called_once_with("SELECT current_database()")
    conn.close.assert_called_once()
    db_name = driver.connect.call_args_list[1].kwargs["dbname"]
    assert db_name != "base"
    drop_admin.cursor.return_value.__enter__.return_value.execute.assert_called_once_with(
        f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'
    )
    for connection, expected in zip(
        driver.connect.call_args_list, ("base", db_name, "base"), strict=True
    ):
        assert not connection.args
        assert connection.kwargs["dbname"] == expected
        assert connection.kwargs["sslmode"] == "disable"
        assert connection.kwargs["connect_timeout"] == rb.RECORD_CONNECT_TIMEOUT_S


def test_backup_round_trip_pins_source_scratch_and_verification(tmp_path, monkeypatch, clean_libpq_env):
    from tests import test_9078_record_written_by_production_path as record_tests

    driver = MagicMock()

    def seed_receipt(cursor, *, disclosure, commit_attempt_id, **_):
        cursor.fetchone.return_value = (
            None, None, None, None, "event", None, None, disclosure, commit_attempt_id, None,
        )
        return "event"

    monkeypatch.setattr(record_tests, "_ensure_record_schema", Mock())
    monkeypatch.setattr(f"{__name__}._insert_receipt", seed_receipt)
    monkeypatch.setenv(PG_CLIENT_IMAGE_ENV, "unused")
    verdict = {"verdict": "RESTORED", "scratch_reset": True, "tables": [TABLE_NAME]}
    monkeypatch.setattr(rb, "run_restore_drill", Mock(return_value=verdict))
    _run_backup_round_trip(
        "postgresql://source@127.0.0.1/record?connect_timeout=0",
        "postgresql://scratch@127.0.0.1:55432/record?connect_timeout=13",
        driver,
        tmp_path,
    )
    common = {"host": "127.0.0.1", "dbname": "record", "connect_timeout": rb.RECORD_CONNECT_TIMEOUT_S}
    scratch = call(user="scratch", port="55432", **common)
    assert driver.connect.call_args_list == [
        call(user="source", port="5432", **common), scratch, scratch,
    ]


def test_pg_record_backup_round_trip_reset_scratch_and_pre_migration_refusal(tmp_path):
    source_dsn, psycopg2 = _driver()
    scratch_dsn = os.environ.get(SCRATCH_DB_ENV)
    if not scratch_dsn:
        pytest.skip(f"{SCRATCH_DB_ENV} not set — no scratch Postgres for restore drill")

    _run_backup_round_trip(source_dsn, scratch_dsn, psycopg2, tmp_path)


def _run_backup_round_trip(source_dsn, scratch_dsn, psycopg2, tmp_path):
    rb.refuse_same_database(source_dsn, scratch_dsn)
    _refuse_ambiguous_pgport(("source", source_dsn), ("scratch", scratch_dsn))

    from tests.test_9078_record_written_by_production_path import _ensure_record_schema

    tag = uuid.uuid4().hex[:8]
    org_id, graph_id = f"org-17571-bk-{tag}", f"g-17571-bk-{tag}"
    attempt_id = str(uuid.uuid4())
    disclosure = {
        "cache_fold_denied": True,
        "residency": "record-only",
        "used_mb": 100.5,
        "limit_mb": 100.0,
        "cache_fold": {
            "outcome": "not_applied",
            "dimension": "falkor_mb",
            "detail": "synthetic stage 1 drill",
            "estimated": False,
            "used": 100.5,
            "limit": 100.0,
        },
    }

    source_conn = _connect_pinned(psycopg2, source_dsn)
    source_conn.autocommit = True
    try:
        _ensure_record_schema(source_conn)
        with source_conn.cursor() as cur:
            _seed_org_and_graph(cur, org_id, graph_id)
            eid = _insert_receipt(
                cur,
                org_id=org_id,
                graph_id=graph_id,
                receipt_id="rcpt_bk_1",
                window="72h",
                disclosure=disclosure,
                commit_attempt_id=attempt_id,
            )
            cur.execute(
                "SELECT org_id, graph_id, receipt_id, metrics_window, event_id, "
                "schema_version, payload_json, cache_fold_disclosure, "
                "commit_attempt_id, created_at "
                "FROM public.outcome_sink_receipts WHERE org_id = %s AND graph_id = %s",
                (org_id, graph_id),
            )
            expected_row = cur.fetchone()
            assert expected_row is not None

            cur.execute("SELECT id, org_id FROM public.graphs ORDER BY id")
            tenancies = [(row[1], row[0]) for row in cur.fetchall()]
    finally:
        source_conn.close()

    scratch_conn = _connect_pinned(psycopg2, scratch_dsn)
    scratch_conn.autocommit = True
    try:
        _ensure_record_schema(scratch_conn)
        with scratch_conn.cursor() as cur:
            for pair in tenancies:
                _seed_org_and_graph(cur, *pair)
    finally:
        scratch_conn.close()

    workdir = tmp_path / "record-drill-17571"
    workdir.mkdir(parents=True, exist_ok=True)
    verdict = rb.run_restore_drill(
        source_dsn,
        MemoryStorage(),
        scratch_dsn,
        run=_pg_client_runner(workdir),
        key=_DRILL_KEY,
        workdir=workdir,
        reset_scratch=True,
    )
    assert verdict["verdict"] == "RESTORED", verdict
    assert verdict["scratch_reset"] is True, verdict
    assert TABLE_NAME in verdict["tables"], verdict

    verify_conn = _connect_pinned(psycopg2, scratch_dsn)
    verify_conn.autocommit = True
    try:
        with verify_conn.cursor() as cur:
            cur.execute(
                "SELECT org_id, graph_id, receipt_id, metrics_window, event_id, "
                "schema_version, payload_json, cache_fold_disclosure, "
                "commit_attempt_id, created_at "
                "FROM public.outcome_sink_receipts WHERE org_id = %s AND graph_id = %s",
                (org_id, graph_id),
            )
            restored_row = cur.fetchone()
            assert restored_row == expected_row
            assert restored_row[4] == eid
            assert restored_row[7] == disclosure
            assert restored_row[8] == attempt_id
    finally:
        verify_conn.close()

    # Pre-migration artifact manifest omitting `outcome_sink_receipts` is refused.
    blob = b"fake-pre-migration-dump"
    pre_manifest = {
        "format": rb.RECORD_DUMP_FORMAT,
        "sha256": hashlib.sha256(blob).hexdigest(),
        "tables": [t for t in rp.THE_RECORD_TABLES if t != TABLE_NAME],
        "columns": {t: sorted(cols) for t, cols in rb.record_columns().items() if t != TABLE_NAME},
    }
    with pytest.raises(rb.RecordRestoreRefused, match=TABLE_NAME):
        rb._verify_manifest(pre_manifest, blob)
