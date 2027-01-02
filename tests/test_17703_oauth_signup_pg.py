"""Exercise both auth triggers with a lock held by another PostgreSQL session."""
from __future__ import annotations

import os
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = pytest.mark.record_postgres

SUPABASE = Path(__file__).resolve().parents[1] / "supabase"
RECEIPTS = "20261229071703_oauth_signup_receipts.sql"


@pytest.fixture(scope="module")
def receipt_db():
    dsn = os.environ.get("TEST_RECORD_DB_URI")
    if not dsn:
        pytest.skip("requires the test-record-postgres service")
    import psycopg2

    db = f"signup_{uuid4().hex}"
    with closing(psycopg2.connect(dsn)) as admin, admin.cursor() as cur:
        admin.autocommit = True
        cur.execute(f'CREATE DATABASE "{db}"')
        try:
            def connect():
                return closing(psycopg2.connect(dsn, dbname=db))

            with connect() as setup, setup.cursor() as sql:
                setup.autocommit = True
                bootstrap = (SUPABASE / "tests/pglite/bootstrap.sql").read_text()
                # Roles are shared across databases on the CI server.
                sql.execute("SELECT rolname FROM pg_roles")
                for role, in sql.fetchall():
                    bootstrap = bootstrap.replace(f"CREATE ROLE {role} ", f"-- CREATE ROLE {role} ")
                sql.execute(bootstrap)
                for _ in range(2):
                    sql.execute((SUPABASE / "migrations" / RECEIPTS).read_text())
                sql.execute((SUPABASE / "tests" / RECEIPTS).read_text())
                sql.execute("GRANT USAGE ON SCHEMA auth TO authenticated")
                sql.execute("GRANT INSERT, SELECT ON auth.users, auth.sessions TO authenticated")
            yield connect
        finally:
            cur.execute(f'DROP DATABASE "{db}"')


@pytest.mark.parametrize("provider", ["github", "email"])
def test_locked_receipts_do_not_block_auth(receipt_db, provider):
    uid, sid = str(uuid4()), str(uuid4())
    with receipt_db() as locker, receipt_db() as auth, locker.cursor() as lock, auth.cursor() as sql:
        auth.autocommit = True
        sql.execute("SET ROLE authenticated")
        sql.execute("SET statement_timeout = '1s'")
        sql.execute("SET lock_timeout = 0")
        if provider == "email":
            # A returning email user has no OAuth receipt at all.
            sql.execute("INSERT INTO auth.users (id, last_sign_in_at) VALUES (%s, now())", (uid,))
        lock.execute("LOCK TABLE public.oauth_signup_receipts IN ACCESS EXCLUSIVE MODE")
        if provider == "github":
            sql.execute("INSERT INTO auth.users (id, raw_app_meta_data) VALUES (%s, %s)",
                        (uid, '{"provider":"github"}'))
            assert "OAuth signup receipt unavailable (55P03)" in auth.notices[-1]
        sql.execute("INSERT INTO auth.sessions (id, user_id) VALUES (%s, %s)", (sid, uid))
        assert "OAuth signup session binding unavailable (55P03)" in auth.notices[-1]
        sql.execute("SHOW lock_timeout")
        assert sql.fetchone() == ("0",)
        sql.execute("SELECT user_id FROM auth.sessions WHERE id = %s", (sid,))
        assert sql.fetchone() == (uid,)
