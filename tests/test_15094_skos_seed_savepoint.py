"""#15094 — SKOS Type Scheme seeding is isolated in a PostgreSQL SAVEPOINT.

`RecordWriter.write` seeds best-effort SKOS Type Schemes in the same transaction
as the journal replay (#15783), but a seed statement error aborts the enclosing
transaction unless isolated. The write then failed with
`InFailedSqlTransaction/25P02` and lost the record. The seed now runs under
`SAVEPOINT tortoise_skos_seed`: success releases it, failure rolls back to it
and releases it, leaving the transaction healthy for `record_projection.replay`.

Overrides the original #15783 shared-transaction instruction per the recorded
OVERRIDES relay on #15783 (issuecomment-7851454026, 2026-12-18).
"""

from __future__ import annotations

import logging
import os
import uuid
from types import SimpleNamespace

import pytest

from tortoise import record_writer as rw
from tortoise import skos_type_seeder as seeder

pytestmark = pytest.mark.record_postgres

ORG, GRAPH = "org-15094", "graph-15094"
DSN = "postgresql://record.test/db"

RECORD = {
    "type": "PointAdded",
    "ts": "2026-12-18T00:00:00Z",
    "id": "p-15094",
    "point": {"id": "p-15094", "content": "savepoint isolation",
              "pointKind": "claim"},
}


class _PgError(Exception):
    """A driver-shaped SQL failure carrying its SQLSTATE."""

    def __init__(self, sqlstate: str, message: str) -> None:
        super().__init__(message)
        self.pgcode = sqlstate
        self.sqlstate = sqlstate


class _TxnCursor:
    def __init__(self, conn: _TxnConn) -> None:
        self._conn = conn

    def __enter__(self) -> _TxnCursor:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def execute(self, sql: str, params: object = None) -> None:
        self._conn.execute(sql, params)


class _TxnConn:
    """A DB-API double modeling PostgreSQL's aborted-transaction rule.

    After a failed statement every statement fails ``25P02`` until
    ``ROLLBACK TO SAVEPOINT`` clears the aborted state. `info` gives it real
    driver identity so the savepoint path is exercised.
    """

    def __init__(self, *, autocommit: bool = False) -> None:
        self.info = object()
        self.autocommit = autocommit
        self.aborted = False
        self.savepoints: set[str] = set()
        self.statements: list[str] = []
        self.commits = 0

    def cursor(self) -> _TxnCursor:
        return _TxnCursor(self)

    def commit(self) -> None:
        if self.aborted:
            raise _PgError("25P02", "cannot commit an aborted transaction")
        self.commits += 1

    def rollback(self) -> None:
        self.aborted = False
        self.savepoints.clear()

    def close(self) -> None:
        pass

    def execute(self, sql: str, params: object = None) -> None:
        stmt = " ".join(sql.split())
        self.statements.append(stmt)
        if stmt.startswith("ROLLBACK TO SAVEPOINT "):
            name = stmt.split()[-1]
            if name not in self.savepoints:
                raise _PgError("3B001", f"savepoint {name} does not exist")
            self.aborted = False
            return
        if self.aborted:
            raise _PgError(
                "25P02",
                "current transaction is aborted, commands ignored until end "
                "of transaction block",
            )
        if stmt.startswith("SAVEPOINT "):
            self.savepoints.add(stmt.split()[-1])
            return
        if stmt.startswith("RELEASE SAVEPOINT "):
            name = stmt.split()[-1]
            if name not in self.savepoints:
                raise _PgError("3B001", f"savepoint {name} does not exist")
            self.savepoints.remove(name)
            return
        if "missing_seed_table" in stmt:
            self.aborted = True
            raise _PgError(
                "42P01", 'relation "missing_seed_table" does not exist')


def _install_writer_mocks(monkeypatch, conn, *, seed_sql: str,
                          replay_calls: list[tuple[str, str]],
                          seed_calls: list[tuple[str, str]] | None = None):
    def _seed(target, *, org_id="", graph_id="", cache_key="", defer_mark=False, backfill_relations=True):
        if seed_calls is not None:
            seed_calls.append((org_id, graph_id))
        with target.cursor() as cur:
            cur.execute(seed_sql)

    def _replay(records, target, *, org_id="", graph_id="", start_seq=1,
                position=True, allocate=False, carried_positions=False,
                derived=None):
        with target.cursor() as cur:
            cur.execute("INSERT INTO public.journal_event")
        replay_calls.append((org_id, graph_id))
        return SimpleNamespace(
            events=len(records), statements=1,
            first_seq=start_seq, last_seq=start_seq + len(records) - 1,
        )

    monkeypatch.setattr(seeder, "ensure_record_type_schemes_seeded", _seed)
    monkeypatch.setattr(rw.record_projection, "replay", _replay)
    monkeypatch.setattr(rw, "_measure_written_bytes", lambda *_a, **_kw: None)
    return rw.RecordWriter(dsn=DSN, connect=lambda _dsn: conn)


def test_failed_seed_sql_rolls_back_to_savepoint_and_replay_commits(
        monkeypatch, caplog) -> None:
    conn = _TxnConn()
    monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())
    replay_calls: list[tuple[str, str]] = []
    seed_calls: list[tuple[str, str]] = []
    writer = _install_writer_mocks(
        monkeypatch, conn, seed_sql="SELECT * FROM missing_seed_table",
        replay_calls=replay_calls, seed_calls=seed_calls,
    )

    with caplog.at_level(logging.WARNING, logger="tortoise.record_writer"):
        result = writer.write(
            [RECORD], org_id=ORG, graph_id=GRAPH, defer_seed_mark=False)

    assert result.outcome is rw.RecordWriteOutcome.APPLIED
    assert result.seed_cache_key == ""
    assert seed_calls == [(ORG, GRAPH)]
    assert replay_calls == [(ORG, GRAPH)]
    assert not conn.aborted
    assert conn.savepoints == set()
    assert conn.statements == [
        "SAVEPOINT tortoise_skos_seed",
        "SELECT * FROM missing_seed_table",
        "ROLLBACK TO SAVEPOINT tortoise_skos_seed",
        "RELEASE SAVEPOINT tortoise_skos_seed",
        "INSERT INTO public.journal_event",
    ]
    assert (DSN, ORG, GRAPH) not in seeder._SEEDED_RECORD_TENANTS
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING]
    assert any(
        "_PgError" in message
        and 'relation "missing_seed_table" does not exist' in message
        for message in warnings
    ), warnings
    conn.commit()
    assert conn.commits == 1


def test_success_path_releases_savepoint_and_sets_seed_cache_key(
        monkeypatch) -> None:
    conn = _TxnConn()
    monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())
    replay_calls: list[tuple[str, str]] = []
    writer = _install_writer_mocks(
        monkeypatch, conn, seed_sql="SELECT 1", replay_calls=replay_calls,
    )

    result = writer.write(
        [RECORD], org_id=ORG, graph_id=GRAPH, defer_seed_mark=True)

    assert result.outcome is rw.RecordWriteOutcome.APPLIED
    assert result.seed_cache_key == DSN
    assert conn.savepoints == set()
    assert "SAVEPOINT tortoise_skos_seed" in conn.statements
    assert "RELEASE SAVEPOINT tortoise_skos_seed" in conn.statements
    assert not any(s.startswith("ROLLBACK TO") for s in conn.statements)
    assert (DSN, ORG, GRAPH) not in seeder._SEEDED_RECORD_TENANTS


def test_autocommit_connection_does_not_issue_savepoint(monkeypatch) -> None:
    conn = _TxnConn(autocommit=True)
    monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())
    replay_calls: list[tuple[str, str]] = []
    writer = _install_writer_mocks(
        monkeypatch, conn, seed_sql="SELECT 1", replay_calls=replay_calls,
    )

    result = writer.write(
        [RECORD], org_id=ORG, graph_id=GRAPH, defer_seed_mark=True)

    assert result.outcome is rw.RecordWriteOutcome.APPLIED
    assert result.seed_cache_key == DSN
    assert not any(
        s.startswith(("SAVEPOINT", "ROLLBACK TO SAVEPOINT", "RELEASE SAVEPOINT"))
        for s in conn.statements
    ), conn.statements


def test_real_postgres_seed_failure_does_not_abort_record_transaction(
        monkeypatch, caplog) -> None:
    dsn = os.environ.get("TEST_RECORD_DB_URI")
    if not dsn:
        pytest.skip(
            "TEST_RECORD_DB_URI not set — no Postgres carrying the record "
            "migrations")
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _seed_tenant,
    )

    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    _ensure_record_schema(admin)
    org, graph = _new_tenant()
    _seed_tenant(admin, (org, graph))
    app_conn = psycopg2.connect(_app_role_dsn(dsn))
    app_conn.autocommit = False
    point_id = f"p-15094-{uuid.uuid4().hex[:8]}"
    record = {
        "type": "PointAdded",
        "ts": "2026-12-18T00:00:00Z",
        "id": point_id,
        "point": {"id": point_id, "content": "savepoint isolation",
                  "pointKind": "claim"},
    }
    monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())

    def _failing_seed(conn, *, org_id="", graph_id="", cache_key="",
                      defer_mark=False, backfill_relations=True):
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM public.table_missing_for_15094")

    monkeypatch.setattr(
        seeder, "ensure_record_type_schemes_seeded", _failing_seed)

    try:
        with caplog.at_level(logging.WARNING, logger="tortoise.record_writer"):
            write = rw.RecordWriter(dsn=dsn).write(
                [record], org_id=org, graph_id=graph, conn=app_conn,
                first_seq=1)

        assert write.outcome is rw.RecordWriteOutcome.APPLIED
        assert write.seed_cache_key == ""
        assert (dsn, org, graph) not in seeder._SEEDED_RECORD_TENANTS
        warnings = [r.getMessage() for r in caplog.records
                    if r.levelno == logging.WARNING]
        assert any(
            "UndefinedTable" in message
            and "table_missing_for_15094" in message
            for message in warnings
        ), warnings

        # The transaction must still be usable (no 25P02) and commit cleanly.
        with app_conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)
        app_conn.commit()

        with admin.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM public.journal_event "
                "WHERE org_id = %s AND graph_id = %s AND seq = 1",
                (org, graph),
            )
            assert cur.fetchone()[0] == 1
            cur.execute(
                "SELECT COUNT(*) FROM public.point "
                "WHERE org_id = %s AND graph_id = %s",
                (org, graph),
            )
            assert cur.fetchone()[0] == 1
    finally:
        if not app_conn.closed:
            app_conn.rollback()
            app_conn.close()
        if not admin.closed:
            admin.close()
