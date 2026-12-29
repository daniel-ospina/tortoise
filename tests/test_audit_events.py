"""Tests for audit event logger — Postgres + JSONL fallback.

Postgres-dependent tests are marked with @pytest.mark.postgres and
skipped when TEST_AUDIT_DB_URI is not set.
"""
from __future__ import annotations  # noqa: I001

import hashlib
import json
import os
import traceback
from datetime import datetime
from pathlib import Path  # noqa: F401
from unittest import mock

import pytest

from tortoise.audit_events import AuditLogger, _HAS_PSYCOPG2
from tortoise.ids import ulid


@pytest.fixture
def audit_logger(tmp_path, monkeypatch):
    """AuditLogger with temp fallback dir."""
    fallback_dir = tmp_path / ".tortoise"
    fallback_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("TORTOISE_AUDIT_DSN", raising=False)
    logger = AuditLogger()
    logger._fallback_dir = fallback_dir
    logger._fallback_path = fallback_dir / "audit_fallback.jsonl"
    return logger


class TestAuditDsnRedaction:
    """#2903: the ``TORTOISE_AUDIT_DSN`` validation error must not echo the DSN.

    Same leak class as #2796 (``backup_config`` / ``secret_store`` /
    ``hosted_backup``): a malformed-but-secret-bearing connection string is
    still secret material, so the error reports a non-reversible fingerprint,
    never a raw prefix. The pre-fix code emitted ``self._dsn[:20]`` — for the
    DSN below that is the scheme plus the password head.
    """

    # 20 chars = "redis://:Hunter2Swor" — includes 12 chars of the password.
    _SECRET_DSN = "redis://:Hunter2Swordfish@host:6379/0"

    def _logger(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TORTOISE_AUDIT_DSN", self._SECRET_DSN)
        fallback_dir = tmp_path / ".tortoise"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        logger = AuditLogger()
        logger._fallback_dir = fallback_dir
        logger._fallback_path = fallback_dir / "audit_fallback.jsonl"
        return logger

    def test_malformed_dsn_is_not_echoed(self, monkeypatch, tmp_path):
        logger = self._logger(monkeypatch, tmp_path)

        with pytest.raises(ValueError, match="postgresql://") as exc:
            logger._connect()

        msg = str(exc.value)
        # Assert on the 20-char prefix the pre-fix code emitted (asserting
        # only "a message exists" would pass vacuously) and on the password
        # head itself.
        assert self._SECRET_DSN[:20] not in msg
        assert "Hunter2Sword" not in msg
        # Pin the fingerprint so a constant/placeholder also fails.
        assert hashlib.sha256(self._SECRET_DSN.strip().encode()).hexdigest()[:8] in msg

    def test_append_path_redacts_dsn_in_rendered_traceback(self, monkeypatch, tmp_path):
        """The leak's destination is a log/telemetry line rendering the
        traceback (the unhandled-exception handler and the purge sweep log
        with ``exc_info=True``). Drive the public ``append`` path and assert
        nothing secret survives rendering."""
        logger = self._logger(monkeypatch, tmp_path)

        with pytest.raises(ValueError) as exc:
            logger.append("team-1", "user-1", "op")

        rendered = "".join(
            traceback.format_exception(type(exc.value), exc.value, exc.value.__traceback__)
        )
        assert self._SECRET_DSN[:20] not in rendered
        assert "Hunter2Sword" not in rendered
        assert hashlib.sha256(self._SECRET_DSN.strip().encode()).hexdigest()[:8] in rendered


@pytest.fixture
def clean_libpq_env(monkeypatch):
    """Keep the developer's libpq routing settings out of mocked connections."""
    for key in ("PGHOST", "PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.usefixtures("clean_libpq_env")
class TestAuditPostgresTLS:
    """#17524: enforce transport policy before handing an audit URL to libpq."""

    @pytest.fixture
    def driver(self, monkeypatch):
        driver = mock.MagicMock()
        monkeypatch.setattr("tortoise.audit_events.psycopg2", driver)
        monkeypatch.setattr("tortoise.audit_events._HAS_PSYCOPG2", True)
        return driver

    @pytest.mark.parametrize("mode", [pytest.param(None, id="missing"), "disable", "allow", "prefer"])
    def test_refusal_preserves_event(self, mode, driver, monkeypatch, tmp_path, caplog):
        dsn = "postgresql://audit:sentinel17524@db.example.com/audit"
        monkeypatch.setenv("TORTOISE_AUDIT_DSN", dsn + (f"?sslmode={mode}" if mode else ""))
        monkeypatch.setenv("TORTOISE_AUDIT_FALLBACK_DIR", str(tmp_path))

        AuditLogger().append("team-1", "user-1", "login")

        driver.connect.assert_not_called()
        assert "sslmode" in caplog.text
        assert "sentinel17524" not in caplog.text
        assert json.loads((tmp_path / "audit_fallback.jsonl").read_text())["operation"] == "login"

    def test_replay_rechecks_ambient_redirect(self, driver, monkeypatch, tmp_path):
        monkeypatch.setenv("TORTOISE_AUDIT_FALLBACK_DIR", str(tmp_path))
        logger = AuditLogger(dsn="postgresql://localhost/audit")
        assert logger._connect()
        logger.close()
        driver.connect.reset_mock()
        fallback = tmp_path / "audit_fallback.jsonl"
        queued = json.dumps({"id": "queued"}) + "\n"
        fallback.write_text(queued)
        monkeypatch.setenv("PGHOSTADDR", "203.0.113.9")

        logger._replay_fallback()

        driver.connect.assert_not_called()
        assert fallback.read_text() == queued

    @pytest.mark.parametrize("dsn", [
        "postgresql://db.example.com/audit?sslmode=require",
        "postgresql://db.example.com/audit?sslmode=verify-ca",
        "postgres://db.example.com/audit?sslmode=verify-full",
        "postgresql://localhost/audit",
        "postgresql://127.0.0.1/audit?sslmode=disable",
        "postgresql://[::1]/audit?sslmode=prefer",
        "postgresql:///audit?host=/var/run/postgresql",
    ])
    def test_allowed_url_reaches_driver(self, dsn, driver):
        assert AuditLogger(dsn=dsn)._connect()
        driver.connect.assert_called_once_with(dsn)

    def test_keyword_dsn_remains_unsupported(self, driver):
        with pytest.raises(ValueError, match="postgresql://"):
            AuditLogger(dsn="host=db.example.com dbname=audit sslmode=require")._connect()
        driver.connect.assert_not_called()


class TestAuditLoggerJSONL:
    """JSONL fallback tests (no Postgres needed)."""

    def test_append_writes_to_jsonl_fallback(self, audit_logger):
        audit_logger.append("team-1", "user-1", "test_op")
        assert audit_logger._fallback_path.exists()
        content = audit_logger._fallback_path.read_text().strip()
        assert content
        event = json.loads(content)
        assert event["org_id"] == "team-1"
        assert event["actor_user_id"] == "user-1"
        assert event["operation"] == "test_op"

    def test_append_includes_all_fields(self, audit_logger):
        audit_logger.append(
            "team-1", "user-1", "team_create",
            resource_type="team", resource_id="t-123",
            ip_address="1.2.3.4", user_agent="pytest",
        )
        content = audit_logger._fallback_path.read_text().strip()
        event = json.loads(content)
        assert event["resource_type"] == "team"
        assert event["resource_id"] == "t-123"
        assert event["ip_address"] == "1.2.3.4"

    def test_append_generates_ulid_id(self, audit_logger):
        audit_logger.append("team-1", None, "op")
        content = audit_logger._fallback_path.read_text().strip()
        event = json.loads(content)
        assert event["id"]
        assert len(event["id"]) > 10

    def test_append_generates_created_at(self, audit_logger):
        audit_logger.append("team-1", None, "op")
        content = audit_logger._fallback_path.read_text().strip()
        event = json.loads(content)
        assert event["created_at"]

    def test_multiple_appends_accumulate(self, audit_logger):
        for i in range(5):
            audit_logger.append("team-1", "user-1", f"op_{i}")
        lines = audit_logger._fallback_path.read_text().strip().split("\n")
        assert len(lines) == 5

    def test_close_does_not_raise(self, audit_logger):
        audit_logger.append("team-1", "user-1", "op")
        audit_logger.close()  # Should not raise

    def test_replay_lock_prevents_concurrent_replay(self, audit_logger):
        """Verify _replay_lock is a threading.Lock."""
        assert hasattr(audit_logger, '_replay_lock')
        import threading
        assert isinstance(audit_logger._replay_lock, type(threading.Lock()))

    def test_fallback_dir_created(self, tmp_path):
        """Fallback dir is created if it doesn't exist."""
        new_dir = tmp_path / "new_fallback"
        logger = AuditLogger(dsn=None)
        logger._fallback_dir = new_dir
        logger._fallback_path = new_dir / "audit_fallback.jsonl"
        logger.append("team-1", "user-1", "op")
        assert new_dir.exists()
        logger.close()


@pytest.mark.usefixtures("clean_libpq_env")
class TestAuditLoggerMockPostgres:
    """Tests with mocked psycopg2 to verify Postgres path is attempted."""

    class _FakeCursor:
        """Captures executed SQL + params for assertions."""

        def __init__(self):
            self.executed = []

        def execute(self, sql, params=None):
            self.executed.append((sql, params))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakeConn:
        autocommit = True

        def __init__(self):
            self.cursor_obj = TestAuditLoggerMockPostgres._FakeCursor()

        def cursor(self):
            return self.cursor_obj

        def close(self):
            pass

    def _logger_with_fake_pg(self, monkeypatch, tmp_path):
        """AuditLogger whose Postgres writes land on a capturing fake conn.

        Injects a fake ``psycopg2`` module (with a capturing connect) into
        tortoise.audit_events — no real Postgres, no psycopg2 install
        needed, so the E2E-9 contract runs in plain CI.
        """
        import types
        monkeypatch.setenv("TORTOISE_AUDIT_DSN", "postgresql://fake:fake@localhost/fake")
        conn = self._FakeConn()
        fake_psycopg2 = types.SimpleNamespace(connect=lambda dsn: conn)
        monkeypatch.setattr("tortoise.audit_events.psycopg2", fake_psycopg2)
        monkeypatch.setattr("tortoise.audit_events._HAS_PSYCOPG2", True)
        logger = AuditLogger()
        logger._fallback_dir = tmp_path / ".tortoise"
        logger._fallback_path = tmp_path / ".tortoise" / "audit_fallback.jsonl"
        return logger, conn

    def _insert_params(self, conn):
        inserts = [
            (sql, params) for sql, params in conn.cursor_obj.executed
            if sql.strip().upper().startswith("INSERT")
        ]
        assert inserts, "no INSERT was executed against the fake Postgres conn"
        return inserts[-1]

    def test_non_uuid_actor_inserted_verbatim(self, monkeypatch, tmp_path):
        """E2E-9 (#771): a NON-UUID actor must insert cleanly.

        Pre-#669 the Supabase audit_events table declared actor_user_id UUID
        (migration 0002) while the logger emits TEXT — any non-UUID actor
        ('service-bootstrap', 'anon-*', ...) failed the INSERT and fell back
        to JSONL. Migration 0006 alters the column to TEXT; this test locks
        the contract: the logger passes the actor through verbatim (no UUID
        coercion anywhere in the INSERT statement or params).
        """
        logger, conn = self._logger_with_fake_pg(monkeypatch, tmp_path)
        logger.append("team-1", "service-bootstrap", "bootstrap",
                     resource_type="team", resource_id="t-1")
        sql, params = self._insert_params(conn)
        assert "actor_user_id" in sql
        assert "%(actor_user_id)s" in sql
        assert params["actor_user_id"] == "service-bootstrap"
        logger.close()

    def test_anon_prefixed_actor_inserted_verbatim(self, monkeypatch, tmp_path):
        """E2E-9: the anon-* actor family (agent signups) lands as TEXT too."""
        logger, conn = self._logger_with_fake_pg(monkeypatch, tmp_path)
        logger.append("team-2", "anon-8f3a1c", "agent_signup")
        sql, params = self._insert_params(conn)  # noqa: RUF059
        assert params["actor_user_id"] == "anon-8f3a1c"
        logger.close()

    def test_postgres_insert_attempted_when_dsn_set(self, monkeypatch, tmp_path):
        """When TORTOISE_AUDIT_DSN is set, Postgres INSERT is attempted."""
        if not _HAS_PSYCOPG2:
            pytest.skip("psycopg2 not installed")

        monkeypatch.setenv("TORTOISE_AUDIT_DSN", "postgresql://fake:fake@localhost/fake")

        fallback_dir = tmp_path / ".tortoise"
        fallback_dir.mkdir(parents=True, exist_ok=True)

        logger = AuditLogger()
        logger._fallback_dir = fallback_dir
        logger._fallback_path = fallback_dir / "audit_fallback.jsonl"

        # Mock psycopg2.connect to fail, so we exercise the fallback path
        with mock.patch("tortoise.audit_events.psycopg2.connect",
                        side_effect=Exception("connection refused")):
            logger.append("team-1", "user-1", "test_op")

        # Should have fallen back to JSONL
        assert logger._fallback_path.exists()
        logger.close()

    def test_replay_binds_detail(self, monkeypatch, tmp_path):
        """JSONL replay binds detail into the INSERT; legacy records land NULL.

        The Postgres-gated class skips when TEST_AUDIT_DB_URI is unset, which
        CI never sets, so this guards the replay binding without a server.
        """
        logger, conn = self._logger_with_fake_pg(monkeypatch, tmp_path)
        event = {
            "id": ulid(), "org_id": "org-1", "actor_user_id": "user-2",
            "operation": "queued", "resource_type": "team", "resource_id": "team-3",
            "ip_address": "192.0.2.4", "user_agent": "pytest",
            "detail": json.dumps({"provider": "oidc", "nested": [1, None, "Zoë"]}),
            "created_at": "2026-12-29T00:00:00+00:00",
        }
        legacy = {k: v for k, v in event.items() if k != "detail"}
        legacy["id"] = ulid()
        legacy["operation"] = "legacy"
        logger._write_fallback(event)
        logger._write_fallback(legacy)

        logger._replay_fallback()

        inserts = [
            (sql, params) for sql, params in conn.cursor_obj.executed
            if sql.strip().upper().startswith("INSERT")
        ]
        assert len(inserts) == 2
        (sql, params), (_legacy_sql, legacy_params) = inserts
        assert "%(detail)s::jsonb" in sql
        assert params["detail"] == event["detail"]
        assert legacy_params["detail"] is None
        assert logger._fallback_file().read_text() == ""
        logger.close()

    def test_noop_when_no_dsn_and_no_psycopg2(self, tmp_path, monkeypatch):
        """Without DSN, works JSONL-only."""
        monkeypatch.delenv("TORTOISE_AUDIT_DSN", raising=False)

        fallback_dir = tmp_path / ".tortoise"
        fallback_dir.mkdir(parents=True, exist_ok=True)

        logger = AuditLogger()
        logger._fallback_dir = fallback_dir
        logger._fallback_path = fallback_dir / "audit_fallback.jsonl"

        logger.append("team-1", "user-1", "test_op")
        assert logger._fallback_path.exists()
        logger.close()

    def test_schema_ddl_is_valid_sql(self):
        """Verify the schema DDL is syntactically plausible."""
        from tortoise.audit_events import _SCHEMA_DDL
        assert "CREATE TABLE IF NOT EXISTS audit_events" in _SCHEMA_DDL
        assert "id TEXT PRIMARY KEY" in _SCHEMA_DDL
        assert "org_id TEXT NOT NULL" in _SCHEMA_DDL


@pytest.mark.postgres
class TestAuditLoggerPostgres:
    """Integration tests requiring a real Postgres instance.

    Set TEST_AUDIT_DB_URI to run these.
    e.g., TEST_AUDIT_DB_URI=postgresql://user:pass@localhost:5432/tortoise_test
    """

    @pytest.fixture
    def pg_logger(self):
        """AuditLogger connected to test Postgres."""
        dsn = os.environ.get("TEST_AUDIT_DB_URI")
        if not dsn:
            pytest.skip("TEST_AUDIT_DB_URI not set")
        logger = AuditLogger(dsn=dsn)
        yield logger
        logger.close()

    def test_append_writes_to_postgres(self, pg_logger):
        pg_logger.append("team-pg", "user-pg", "pg_test_op",
                         resource_type="team", resource_id="pg-1")
        # If we got here without exception, the write succeeded
        # Verify by appending another and checking no fallback was needed
        fb = pg_logger._fallback_file()
        assert not fb.exists() or fb.read_text().strip() == ""

    @pytest.mark.parametrize("detail", [
        pytest.param({"provider": "oidc"}, id="object"),
        pytest.param({"changes": [{"old": None, "new": [True, 42]}]}, id="nested"),
        pytest.param(None, id="sql-null"),
        pytest.param({"name": "Zoë 東京 🐢"}, id="unicode"),
        pytest.param({}, id="empty-object"),
    ])
    def test_replay_detail(self, audit_logger, pg_logger, detail):
        queued_id, live_id = ulid(), ulid()
        audit_logger.append("org", None, "queued", detail=detail, event_id=queued_id)
        pg_logger.append("org", None, "live", detail=detail, event_id=live_id)

        with pg_logger._conn.cursor() as cur:
            cur.execute(
                "SELECT id, detail, detail IS NULL FROM audit_events WHERE id IN %s",
                ((queued_id, live_id),),
            )
            rows = {key: (value, is_null) for key, value, is_null in cur.fetchall()}
        assert rows[live_id] == (detail, detail is None)
        assert rows[queued_id] == rows[live_id]
        assert audit_logger._fallback_file().read_text() == ""

    def test_replay_without_detail_key(self, audit_logger, pg_logger):
        audit_logger.append("org", None, "legacy")
        fallback = audit_logger._fallback_file()
        event = json.loads(fallback.read_text())
        del event["detail"]
        fallback.write_text(json.dumps(event) + "\n")

        pg_logger.append("org", None, "recovered")
        with pg_logger._conn.cursor() as cur:
            cur.execute("SELECT detail IS NULL FROM audit_events WHERE id = %s", (event["id"],))
            assert cur.fetchone() == (True,)
        assert fallback.read_text() == ""

    def test_replay_after_refusals(self, pg_logger, clean_libpq_env, monkeypatch):
        expected = {}
        for mode in ("missing", "disable", "allow", "prefer", "redirect"):
            with monkeypatch.context() as env, mock.patch("psycopg2.connect") as connect:
                dsn = "postgresql://db.example.com/audit"
                if mode == "redirect":
                    dsn = "postgresql://localhost/audit"
                    env.setenv("PGHOSTADDR", "203.0.113.9")
                elif mode != "missing":
                    dsn += f"?sslmode={mode}"
                refused = AuditLogger(dsn=dsn)
                for i in range(3):
                    event_id = ulid()
                    detail = {"mode": mode, "attempt": i}
                    refused.append(
                        "org-1", "user-2", f"op-{mode}-{i}", event_id=event_id,
                        resource_type="team", resource_id="team-3",
                        ip_address="192.0.2.4", user_agent="pytest", detail=detail,
                    )
                    expected[event_id] = detail
                connect.assert_not_called()

        fallback = pg_logger._fallback_file()
        queued = [json.loads(line) for line in fallback.read_text().splitlines()]
        assert {e["id"]: json.loads(e["detail"]) for e in queued} == expected

        pg_logger.append("org-1", None, "recovered")
        with pg_logger._conn.cursor() as cur:
            cur.execute(
                "SELECT id, org_id, actor_user_id, operation, resource_type, resource_id, "
                "ip_address, user_agent, detail, created_at FROM audit_events WHERE id IN %s",
                (tuple(expected),),
            )
            rows = {row[0]: row[1:] for row in cur.fetchall()}
        assert rows.keys() == expected.keys()
        for event in queued:
            assert rows[event["id"]] == (
                event["org_id"], event["actor_user_id"], event["operation"],
                event["resource_type"], event["resource_id"], event["ip_address"],
                event["user_agent"], expected[event["id"]], datetime.fromisoformat(event["created_at"]),
            )
        assert fallback.read_text() == ""

    def test_non_uuid_actor_lands_with_text_value(self, pg_logger):
        """E2E-9 (#771): non-UUID actor round-trips through a real Postgres.

        Runs against a real Postgres (TEST_AUDIT_DB_URI, e.g. a local
        Supabase stack with migrations 0002+0006 applied): the row must land
        with the actor stored verbatim — a UUID-typed column would reject
        'service-bootstrap' with an invalid-input error and silently fall
        back to JSONL.
        """
        actor = "service-bootstrap"
        org_id = "team-e2e9"
        pg_logger.append(org_id, actor, "e2e9_bootstrap",
                         resource_type="team", resource_id=org_id)
        with pg_logger._conn.cursor() as cur:
            cur.execute(
                "SELECT actor_user_id FROM audit_events "
                "WHERE org_id = %s AND operation = 'e2e9_bootstrap' "
                "ORDER BY created_at DESC LIMIT 1",
                (org_id,),
            )
            row = cur.fetchone()
        assert row is not None, "audit row did not land in Postgres"
        assert row[0] == actor, f"actor stored as {row[0]!r}, expected {actor!r}"

    def test_schema_auto_created(self, pg_logger):
        """Verifies the table exists by writing to it (schema auto-create)."""
        pg_logger.append("team-schema", "user-schema", "schema_test")
        # If this doesn't raise, the schema was created successfully

    def test_multiple_appends(self, pg_logger):
        for i in range(3):
            pg_logger.append("team-multi", "user-multi", f"op_{i}")
        # No fallback file should be needed
        fb = pg_logger._fallback_file()
        assert not fb.exists() or fb.read_text().strip() == ""
