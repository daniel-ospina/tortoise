"""#16839 / #16892 — Complementary live record_write hardening on top of #16831.

Behavioural regressions covering:
1. Bounded per-tenant SKOS seed-failure cooldown on live writes: a savepointed
   57014 seed failure sets the 60s cooldown so immediate subsequent live writes
   skip SAVEPOINT + seed SQL, concurrent waiters entering via `_SeedCooldownActive`
   release their savepoint cleanly without rollback, and expiry restores seeding
   through the real pre-check.
2. Correlated `AND NOT EXISTS` anti-join across all 8 `uq_relation_identity`
   columns in all 6 `backfill_kind_concept_relations` statements before
   `FOR KEY SHARE OF c`.
3. `_write_records_with_retry` computes `derived_embedding_columns` once across
   `57014`/`55P03` retry attempts instead of once per retry.
4. #16892: live writes seed only the bounded shipped scheme/concept/link
   vocabulary and mark the tenant seeded without running the unbounded 6-table
   `backfill_kind_concept_relations` scan or taking the org-wide exclusive
   advisory lock inside the savepoint, while explicit
   `seed_type_schemes_to_store` / `ensure_record_type_schemes_seeded(..., backfill_relations=True)`
   callers preserve full `#16191` advisory-locked relation backfill.
"""
from __future__ import annotations

import concurrent.futures
import threading
from collections.abc import Mapping
from types import SimpleNamespace

from tortoise import live_write, monitoring
from tortoise import record_projection as rp
from tortoise import record_writer as rw
from tortoise import skos_type_seeder as seeder

DSN = "postgresql://u:p@h:5432/tortoise"
ORG_A = "org-16839-a"
GRAPH_A = "graph-16839-a"
RECORD = {"type": "PointCreated", "id": "p_16839", "content": "Live fact"}

# Captured at import time, before the autouse `_skos_backfill_isolation` fixture
# stubs the scheduler: tests exercising the real background path restore this.
_REAL_SCHEDULE_SKOS_RELATION_BACKFILL = rw._schedule_skos_relation_backfill


class _PgError(Exception):
    def __init__(self, pgcode: str, message: str = "pg error") -> None:
        super().__init__(message)
        self.pgcode = pgcode


class _FakeDriverCursor:
    def __init__(self, conn: _FakeDriverConn) -> None:
        self._conn = conn
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params=None) -> None:
        self._conn.statements.append((sql, params))

    def fetchone(self):
        return (True,)


class _FakeDriverConn:
    """Minimal psycopg2-shaped double satisfying `_has_driver_identity`."""

    def __init__(self) -> None:
        self.info = SimpleNamespace(transaction_status=0)
        self.autocommit = False
        self.closed = 0
        self.statements: list[tuple[str, object]] = []
        self.committed = 0
        self.rolled_back = 0

    def cursor(self) -> _FakeDriverCursor:
        return _FakeDriverCursor(self)

    def commit(self) -> None:
        self.committed += 1

    def rollback(self) -> None:
        self.rolled_back += 1

    def close(self) -> None:
        self.closed = 1


def _reset_state(monkeypatch) -> None:
    seeder._SEEDED_RECORD_TENANTS.clear()
    seeder._RECORD_SEED_COOLDOWN_UNTIL.clear()
    seeder._SEED_KEY_LOCKS.clear()
    rw._reset_skos_backfill_state()
    monkeypatch.setattr(rw, "record_dsn", lambda dsn=None: DSN)
    monkeypatch.setattr(rw, "record_live_allocate", lambda: False)
    monkeypatch.setattr(rw, "_measure_written_bytes", lambda *a, **kw: None)
    monkeypatch.setattr(rw, "_record_written_bytes", lambda *a, **kw: None)
    monkeypatch.setattr(
        rp, "replay",
        lambda records, conn, **kw: SimpleNamespace(
            events=len(records), statements=1, first_seq=1, last_seq=1),
    )


def test_seed_failure_cooldown_skips_immediate_retries_and_recovers_after_expiry(
    monkeypatch,
) -> None:
    """A 57014 seed failure inside the live-write savepoint sets the bounded
    per-tenant cooldown so immediate subsequent live writes skip SAVEPOINT + seed
    SQL, concurrent waiters hitting _SeedCooldownActive release without rollback,
    and expiry restores seeding through the real pre-check."""
    _reset_state(monkeypatch)

    clock = {"now": 1000.0}
    monkeypatch.setattr(seeder.time, "monotonic", lambda: clock["now"])

    probe_calls: list[str] = []
    seed_calls: list[str] = []
    fail_probe = {"active": True}

    def _fake_probe(conn, *, org_id="", graph_id=""):
        probe_calls.append(org_id)
        if fail_probe["active"]:
            raise _PgError("57014", "canceling statement due to statement timeout")
        return False

    def _fake_seed(**kw):
        seed_calls.append(kw.get("org_id", ""))
        return {"applied": 1}

    monkeypatch.setattr(seeder, "_record_vocabulary_present", _fake_probe)
    monkeypatch.setattr(seeder, "seed_type_schemes_to_store", _fake_seed)

    # Write 1: probe fails with 57014 inside savepoint -> rolled back, cooldown set.
    conn1 = _FakeDriverConn()
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: conn1)
    res1 = rw.write_live_record(
        RECORD, tenant=(ORG_A, GRAPH_A), seq=1, allocate=False,
    )
    assert res1 is not None and res1.applied
    assert res1.seed_cache_key == ""
    assert (DSN, ORG_A, GRAPH_A) not in seeder._SEEDED_RECORD_TENANTS
    assert probe_calls == [ORG_A]
    assert any(
        sql == "ROLLBACK TO SAVEPOINT tortoise_skos_seed" for sql, _ in conn1.statements
    )
    assert seeder.record_type_schemes_seed_in_cooldown(
        conn1, org_id=ORG_A, graph_id=GRAPH_A, cache_key=DSN,
    )

    # Write 2 (in cooldown): skips both SAVEPOINT and probe/seed SQL entirely.
    fail_probe["active"] = False
    conn2 = _FakeDriverConn()
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: conn2)
    res2 = rw.write_live_record(
        RECORD, tenant=(ORG_A, GRAPH_A), seq=2, allocate=False,
    )
    assert res2 is not None and res2.applied
    assert res2.seed_cache_key == ""
    assert probe_calls == [ORG_A]
    assert seed_calls == []
    assert not any(sql.startswith("SAVEPOINT ") for sql, _ in conn2.statements)
    assert (DSN, ORG_A, GRAPH_A) not in seeder._SEEDED_RECORD_TENANTS

    # Concurrent waiter arm: cooldown turns active after SAVEPOINT opened ->
    # _SeedCooldownActive releases savepoint cleanly without ROLLBACK TO.
    with monkeypatch.context() as mp:
        mp.setattr(
            seeder,
            "record_type_schemes_seed_in_cooldown",
            lambda *_a, **_kw: False,
        )
        conn_waiter = _FakeDriverConn()
        writer = rw.RecordWriter(dsn=DSN, connect=lambda _dsn: conn_waiter)
        res_waiter = writer.write(
            [RECORD], org_id=ORG_A, graph_id=GRAPH_A,
            position=False, defer_seed_mark=True,
        )
    assert res_waiter.outcome is rw.RecordWriteOutcome.APPLIED
    assert res_waiter.seed_cache_key == ""
    assert any(
        sql == "SAVEPOINT tortoise_skos_seed" for sql, _ in conn_waiter.statements
    )
    assert any(
        sql == "RELEASE SAVEPOINT tortoise_skos_seed"
        for sql, _ in conn_waiter.statements
    )
    assert not any(sql.startswith("ROLLBACK TO") for sql, _ in conn_waiter.statements)

    # Advance past cooldown expiry: real pre-check returns False, Write 3 retries
    # seeding, clears cooldown, and marks tenant on commit.
    clock["now"] += seeder.RECORD_SEED_FAILURE_COOLDOWN_SECONDS + 1.0
    assert not seeder.record_type_schemes_seed_in_cooldown(
        conn2, org_id=ORG_A, graph_id=GRAPH_A, cache_key=DSN,
    )
    conn3 = _FakeDriverConn()
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: conn3)
    res3 = rw.write_live_record(
        RECORD, tenant=(ORG_A, GRAPH_A), seq=3, allocate=False,
    )
    assert res3 is not None and res3.applied
    assert res3.seed_cache_key == DSN
    assert probe_calls == [ORG_A, ORG_A]
    assert seed_calls == [ORG_A]
    assert (DSN, ORG_A, GRAPH_A) in seeder._SEEDED_RECORD_TENANTS
    assert (DSN, ORG_A, GRAPH_A) not in seeder._RECORD_SEED_COOLDOWN_UNTIL


def test_backfill_kind_concept_relations_filters_existing_edges_with_not_exists() -> None:
    """All 6 backfill statements skip already-linked rows via correlated
    NOT EXISTS matching all 8 uq_relation_identity columns before FOR KEY SHARE."""
    conn = _FakeDriverConn()
    seeder.backfill_kind_concept_relations(conn, org_id=ORG_A, graph_id=GRAPH_A)

    assert len(conn.statements) == len(seeder._BACKFILL_REL_SPECS) == 6
    for (table, entity_label, rel_type, col), (sql, params) in zip(
        seeder._BACKFILL_REL_SPECS, conn.statements, strict=True,
    ):
        assert f"FROM public.{table} e" in sql
        assert "AND NOT EXISTS (" in sql
        assert "SELECT 1 FROM public.relation r" in sql
        assert "r.org_id = e.org_id" in sql
        assert "r.graph_id = e.graph_id" in sql
        assert "r.rel_type = %s" in sql
        assert "r.src_label = %s" in sql
        assert "r.src_key = e.node_key" in sql
        assert "r.tgt_label = 'Concept'" in sql
        assert f"r.tgt_key = e.{col}" in sql
        assert "r.idx = 0" in sql
        assert sql.index("AND NOT EXISTS (") < sql.index("FOR KEY SHARE OF c")
        assert params == (rel_type, entity_label, ORG_A, GRAPH_A, rel_type, entity_label)


def test_write_records_with_retry_computes_derived_embeddings_once_across_retries(
    monkeypatch,
) -> None:
    """Retrying 57014/55P03 aborts reuses derived embeddings instead of
    re-running CPU embedding derivation on every attempt."""
    _reset_state(monkeypatch)
    monkeypatch.setattr(rw, "LIVE_WRITE_RETRY_BACKOFF_SECONDS", 0.001)
    monkeypatch.setattr(seeder, "_has_driver_identity", lambda _c: False)

    derived_calls: list[str] = []

    def _fake_derived(rec):
        derived_calls.append(str(rec.get("id", "")))
        return rw._DerivedEmbedding(columns={"embedding": [0.1, 0.2]}, skipped=None)

    attempts = {"n": 0}

    def _flaky_replay(records, conn, **kw):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise rp.RecordStatementError("timeout") from _PgError("57014")
        if attempts["n"] == 2:
            raise rp.RecordStatementError("lock") from _PgError("55P03")
        return SimpleNamespace(
            events=len(records), statements=1, first_seq=1, last_seq=1)

    monkeypatch.setattr(rw, "derived_embedding_columns", _fake_derived)
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: _FakeDriverConn())
    monkeypatch.setattr(rp, "replay", _flaky_replay)

    res = rw.write_live_record(
        RECORD, tenant=(ORG_A, GRAPH_A), seq=1, allocate=False,
    )
    assert res is not None and res.applied
    assert attempts["n"] == 3
    assert len(derived_calls) == 1
    assert rw._RETRY_DERIVED_EMBEDDING_CACHE.get() is None


class _ScopedProbeCursor(_FakeDriverCursor):
    def __init__(self, conn: _ScopedProbeConn) -> None:
        super().__init__(conn)
        self._conn: _ScopedProbeConn = conn
        self._next_row: tuple[object, ...] = (True,)

    def execute(self, sql: str, params=None) -> None:
        super().execute(sql, params)
        self._conn.trace.append(sql)
        self.rowcount = 0
        if (sql == rp._TENANT_SET_SQL and params) or (sql in rp.TENANT_GUC_PROLOGUE_SQLS and params):
            self._conn.current_org_id = str(params[0])
            self._next_row = (self._conn.current_org_id,)
        elif sql == rp.TENANT_SCOPE_SQL:
            self._next_row = (self._conn.current_org_id, False)
        elif sql == rp.TENANT_SCOPE_VERIFY_SQL:
            self._next_row = (self._conn.current_org_id,)
        elif "exp_scheme" in sql:
            self._next_row = (self._conn.probe_present,)
        elif sql.startswith("INSERT INTO public.relation"):
            self.rowcount = self._conn.relation_rowcount
            self._next_row = ()
        else:
            self._next_row = (True,)

    def fetchone(self):
        return self._next_row


class _ScopedProbeConn(_FakeDriverConn):
    """Driver-shaped fake supporting scope_connection, SKOS probe, and backfill."""

    def __init__(
        self,
        *,
        probe_present: bool = False,
        relation_rowcount: int = 0,
    ) -> None:
        super().__init__()
        self.probe_present = probe_present
        self.relation_rowcount = relation_rowcount
        self.current_org_id: str | None = None
        self.trace: list[str] = []

    def cursor(self) -> _ScopedProbeCursor:
        return _ScopedProbeCursor(self)


def test_live_write_seeds_core_vocabulary_and_marks_seeded_without_relation_backfill(
    monkeypatch,
) -> None:
    """#16892: live writes run the bounded scheme/concept/link probe and seed,
    release the savepoint, and mark the tenant seeded without invoking the
    unbounded 6-table backfill or taking the org-wide exclusive advisory lock."""
    _reset_state(monkeypatch)
    # Keep the real daemon worker from racing conn2 or running _default_connect
    # after test teardown.
    monkeypatch.setattr(rw, "_schedule_skos_relation_backfill", lambda **kw: False)
    assert seeder._SKIP_RECORD_SEED_BACKFILL.get() is False

    replay_calls: list[tuple[int, str, str]] = []

    def _fake_replay_seed(events, conn, *, org_id="", graph_id=""):
        replay_calls.append((len(events), org_id, graph_id))
        return len(events)

    def _timeout_backfill(conn, *, org_id="", graph_id=""):
        raise _PgError("57014", "canceling statement due to statement timeout")

    monkeypatch.setattr(live_write, "replay_seed_events", _fake_replay_seed)
    monkeypatch.setattr(seeder, "backfill_kind_concept_relations", _timeout_backfill)

    conn1 = _ScopedProbeConn(probe_present=False)
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: conn1)
    res1 = rw.write_live_record(
        RECORD, tenant=(ORG_A, GRAPH_A), seq=1, allocate=False,
    )
    assert res1 is not None and res1.applied
    assert res1.seed_cache_key == DSN
    assert len(replay_calls) == 1
    assert replay_calls[0][0] > 100
    assert replay_calls[0][1:] == (ORG_A, GRAPH_A)

    sqls1 = [sql for sql, _ in conn1.statements]
    assert "SAVEPOINT tortoise_skos_seed" in sqls1
    assert "RELEASE SAVEPOINT tortoise_skos_seed" in sqls1
    assert not any(sql.startswith("ROLLBACK TO") for sql in sqls1)
    assert not any("pg_advisory_xact_lock(" in sql for sql in sqls1)

    probe_sqls = [sql for sql in sqls1 if "exp_scheme" in sql]
    assert len(probe_sqls) == 1
    probe_sql = probe_sqls[0]
    for vocab_table in ("public.concept_scheme", "public.concept", "public.relation"):
        assert vocab_table in probe_sql
    for entity_table in (
        "public.point", "public.object", "public.subject",
        "public.event", "public.source",
    ):
        assert entity_table not in probe_sql

    assert (DSN, ORG_A, GRAPH_A) in seeder._SEEDED_RECORD_TENANTS
    assert (DSN, ORG_A, GRAPH_A) not in seeder._RECORD_SEED_COOLDOWN_UNTIL
    assert seeder._SKIP_RECORD_SEED_BACKFILL.get() is False

    # Next live write hits the in-memory seeded cache and skips SAVEPOINT + seed.
    conn2 = _ScopedProbeConn(probe_present=False)
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: conn2)
    res2 = rw.write_live_record(
        RECORD, tenant=(ORG_A, GRAPH_A), seq=2, allocate=False,
    )
    assert res2 is not None and res2.applied
    assert len(replay_calls) == 1
    assert not any(sql.startswith("SAVEPOINT ") for sql, _ in conn2.statements)


def test_explicit_seed_type_schemes_to_store_preserves_lock_order_and_relation_backfill(
    monkeypatch,
) -> None:
    """#16892 / #16191: explicit callers keep exclusive org advisory lock before
    replay_seed_events followed by all 6 backfill_kind_concept_relations scans;
    ensure_record_type_schemes_seeded honors explicit backfill_relations overrides."""
    _reset_state(monkeypatch)
    active_trace: list[str] = []

    def _fake_replay_seed(events, conn, *, org_id="", graph_id=""):
        active_trace.append("replay_seed_events")
        return len(events)

    monkeypatch.setattr(live_write, "replay_seed_events", _fake_replay_seed)

    # (a) seed_type_schemes_to_store defaults to backfill_relations=True.
    conn1 = _ScopedProbeConn(probe_present=False, relation_rowcount=1)
    active_trace = conn1.trace
    summary1 = seeder.seed_type_schemes_to_store(
        record_conn=conn1, org_id=ORG_A, graph_id=GRAPH_A,
    )
    lock_idx1 = next(
        i for i, sql in enumerate(conn1.trace)
        if "pg_advisory_xact_lock(hashtextextended('record-skos:' || %s, 0))" in sql
    )
    replay_idx1 = conn1.trace.index("replay_seed_events")
    backfill_idxs1 = [
        i for i, sql in enumerate(conn1.trace)
        if sql.startswith("INSERT INTO public.relation")
    ]
    assert lock_idx1 < replay_idx1
    assert len(backfill_idxs1) == 6
    assert all(idx > replay_idx1 for idx in backfill_idxs1)
    assert summary1["applied"] > 100
    assert summary1["backfilled_relations"] == 6

    # (b) ensure_record_type_schemes_seeded(..., backfill_relations=True) keeps full backfill.
    conn2 = _ScopedProbeConn(probe_present=False, relation_rowcount=1)
    active_trace = conn2.trace
    summary2 = seeder.ensure_record_type_schemes_seeded(
        conn2, org_id=ORG_A, graph_id=GRAPH_A, cache_key=DSN,
        backfill_relations=True,
    )
    lock_idx2 = next(
        i for i, sql in enumerate(conn2.trace)
        if "pg_advisory_xact_lock(hashtextextended('record-skos:' || %s, 0))" in sql
    )
    replay_idx2 = conn2.trace.index("replay_seed_events")
    backfill_idxs2 = [
        i for i, sql in enumerate(conn2.trace)
        if sql.startswith("INSERT INTO public.relation")
    ]
    assert lock_idx2 < replay_idx2
    assert len(backfill_idxs2) == 6
    assert all(idx > replay_idx2 for idx in backfill_idxs2)
    assert summary2 is not None and summary2["backfilled_relations"] == 6

    # (c) ensure_record_type_schemes_seeded(..., backfill_relations=False) skips lock + backfill.
    seeder._SEEDED_RECORD_TENANTS.clear()
    conn3 = _ScopedProbeConn(probe_present=False, relation_rowcount=1)
    active_trace = conn3.trace
    summary3 = seeder.ensure_record_type_schemes_seeded(
        conn3, org_id=ORG_A, graph_id=GRAPH_A, cache_key=DSN,
        backfill_relations=False,
    )
    assert "replay_seed_events" in conn3.trace
    assert not any("pg_advisory_xact_lock(" in sql for sql in conn3.trace)
    assert not any(sql.startswith("INSERT INTO public.relation") for sql in conn3.trace)
    assert summary3 is not None and summary3["backfilled_relations"] == 0
    assert (DSN, ORG_A, GRAPH_A) in seeder._SEEDED_RECORD_TENANTS


def test_explicit_backfill_runs_even_after_live_write_core_seed_and_probe_hit(
    monkeypatch,
) -> None:
    """#16892 P2: explicit ``ensure_record_type_schemes_seeded(..., backfill_relations=True)``
    still acquires the #16191 exclusive advisory lock under ``scope_connection``
    and runs ``backfill_kind_concept_relations`` (without replaying ~300 seed
    events) both when cached in ``_SEEDED_RECORD_TENANTS`` and after cache clear
    with ``probe_present=True``."""
    _reset_state(monkeypatch)
    replay_calls: list[int] = []

    def _fake_replay_seed(events, conn, *, org_id="", graph_id=""):
        replay_calls.append(len(events))
        return len(events)

    monkeypatch.setattr(live_write, "replay_seed_events", _fake_replay_seed)
    # Keep live write from running a background worker in this test.
    monkeypatch.setattr(rw, "_schedule_skos_relation_backfill", lambda **kw: False)

    # Step 1: live write core-seeds the tenant and marks _SEEDED_RECORD_TENANTS.
    live_conn = _ScopedProbeConn(probe_present=False)
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: live_conn)
    res = rw.write_live_record(
        RECORD, tenant=(ORG_A, GRAPH_A), seq=1, allocate=False,
    )
    assert res is not None and res.applied
    assert (DSN, ORG_A, GRAPH_A) in seeder._SEEDED_RECORD_TENANTS
    assert len(replay_calls) == 1

    # Step 2 (in-process cache hit): explicit backfill_relations=True MUST NOT
    # short-circuit; it skips replay_seed_events, acquires the #16191 lock under
    # scope_connection, and runs all 6 backfill_kind_concept_relations queries.
    conn_cached = _ScopedProbeConn(probe_present=True, relation_rowcount=2)
    summary_cached = seeder.ensure_record_type_schemes_seeded(
        conn_cached, org_id=ORG_A, graph_id=GRAPH_A, cache_key=DSN,
        backfill_relations=True,
    )
    assert summary_cached is not None
    assert summary_cached["applied"] == 0
    assert summary_cached["backfilled_relations"] == 12
    assert len(replay_calls) == 1  # no redundant replay_seed_events
    assert conn_cached.current_org_id == ORG_A
    lock_idx_c = next(
        i for i, sql in enumerate(conn_cached.trace)
        if "pg_advisory_xact_lock(hashtextextended('record-skos:' || %s, 0))" in sql
    )
    backfill_idxs_c = [
        i for i, sql in enumerate(conn_cached.trace)
        if sql.startswith("INSERT INTO public.relation")
    ]
    assert len(backfill_idxs_c) == 6
    assert all(idx > lock_idx_c for idx in backfill_idxs_c)

    # Step 3 (cache cleared, DB probe_present=True): explicit backfill_relations=True
    # STILL acquires the #16191 lock and runs backfill without replaying seed events.
    seeder._SEEDED_RECORD_TENANTS.clear()
    conn_probed = _ScopedProbeConn(probe_present=True, relation_rowcount=3)
    summary_probed = seeder.ensure_record_type_schemes_seeded(
        conn_probed, org_id=ORG_A, graph_id=GRAPH_A, cache_key=DSN,
        backfill_relations=True,
    )
    assert summary_probed is not None
    assert summary_probed["applied"] == 0
    assert summary_probed["backfilled_relations"] == 18
    assert len(replay_calls) == 1  # still no redundant replay_seed_events
    assert any("exp_scheme" in sql for sql in conn_probed.trace)
    lock_idx_p = next(
        i for i, sql in enumerate(conn_probed.trace)
        if "pg_advisory_xact_lock(hashtextextended('record-skos:' || %s, 0))" in sql
    )
    backfill_idxs_p = [
        i for i, sql in enumerate(conn_probed.trace)
        if sql.startswith("INSERT INTO public.relation")
    ]
    assert len(backfill_idxs_p) == 6
    assert all(idx > lock_idx_p for idx in backfill_idxs_p)
    assert (DSN, ORG_A, GRAPH_A) in seeder._SEEDED_RECORD_TENANTS


class _ChunkedBackfillCursor(_ScopedProbeCursor):
    def __init__(self, conn: _ChunkedBackfillConn) -> None:
        super().__init__(conn)
        self._chunk_conn = conn
        self._rows: list[tuple[object, ...]] = []
        self._last_sql = ""

    def execute(self, sql: str, params=None) -> None:
        self._last_sql = sql
        self._chunk_conn.statements.append((sql, params))
        self._chunk_conn.trace.append(sql)
        self._chunk_conn.events.append(sql)
        self.rowcount = 0
        if (sql == rp._TENANT_SET_SQL and params) or (sql in rp.TENANT_GUC_PROLOGUE_SQLS and params):
            self._chunk_conn.current_org_id = str(params[0])
            self._next_row = (self._chunk_conn.current_org_id,)
        elif sql == rp.TENANT_SCOPE_SQL:
            self._next_row = (self._chunk_conn.current_org_id, False)
        elif sql == rp.TENANT_SCOPE_VERIFY_SQL:
            self._next_row = (self._chunk_conn.current_org_id,)
        elif "FROM public.record_cursor" in sql:
            self._rows = list(self._chunk_conn.cursor_rows)
            self._next_row = self._rows[0] if self._rows else ()
        elif sql.startswith("WITH batch AS"):
            # Pop next scripted (batch_count, ins_count) row for the target
            # table (default (0, 0)). Plain ints mean both counts equal.
            table = next(
                (t for t, _, _, _ in seeder._BACKFILL_REL_SPECS
                 if f"JOIN public.{t} e" in sql or f"FROM public.{t} e" in sql),
                "",
            )
            queue = self._chunk_conn.table_rowcounts.get(table)
            entry = queue.pop(0) if queue else 0
            if isinstance(entry, Mapping):
                self._next_row = dict(entry)
                ins_count = int(entry.get("ins_count") or 0)
            elif isinstance(entry, tuple):
                self._next_row = (int(entry[0] or 0), int(entry[1] or 0))
                ins_count = self._next_row[1]
            else:
                value = int(entry or 0)
                self._next_row = (value, value)
                ins_count = value
            self.rowcount = ins_count
        elif sql.startswith("SELECT pg_try_advisory_xact_lock("):
            self._next_row = (self._chunk_conn.try_lock_result,)
        elif sql.startswith("INSERT INTO public.relation"):
            self.rowcount = 0
            self._next_row = (True,)
        else:
            self._next_row = (True,)

    def fetchone(self):
        if self._last_sql.startswith("SELECT pg_try_advisory_xact_lock("):
            self._chunk_conn.try_lock_fetchone_calls += 1
        return super().fetchone()

    def fetchall(self):
        return list(self._rows)


class _ChunkedBackfillConn(_ScopedProbeConn):
    def __init__(
        self,
        *,
        table_rowcounts: dict[str, list[int]] | None = None,
        cursor_rows: list[tuple[str, str]] | None = None,
        try_lock_result: bool = True,
    ) -> None:
        super().__init__(probe_present=True)
        self.table_rowcounts: dict[str, list[int]] = {
            k: list(v) for k, v in (table_rowcounts or {}).items()
        }
        self.cursor_rows = list(cursor_rows or [])
        self.try_lock_result = try_lock_result
        self.events: list[str] = []
        self.try_lock_fetchone_calls = 0

    def cursor(self) -> _ChunkedBackfillCursor:
        return _ChunkedBackfillCursor(self)

    def commit(self) -> None:
        self.events.append("commit")
        super().commit()


def test_chunked_backfill_loops_until_drained_and_commits_per_chunk() -> None:
    """#16892 / #16958: ``backfill_kind_concept_relations(..., batch_size=N)``
    loops with ``LIMIT %s`` before ``FOR KEY SHARE OF c`` until the candidate
    batch is smaller than N. ``backfill_record_kind_relations`` reaches
    already-core-seeded graphs without gating on ``NOT EXISTS (concept_scheme)``,
    runs one non-blocking drain probe (committed immediately), and takes the
    shared advisory lock + commits per chunk without ever issuing the blocking
    exclusive ``pg_advisory_xact_lock``."""
    # (a) Direct chunked backfill_kind_concept_relations
    conn1 = _ChunkedBackfillConn(table_rowcounts={"point": [2, 2, 1], "object": [1]})
    inserted = seeder.backfill_kind_concept_relations(
        conn1, org_id=ORG_A, graph_id=GRAPH_A, batch_size=2,
    )
    assert inserted == 6
    insert_stmts = [
        (sql, params) for sql, params in conn1.statements
        if sql.startswith("WITH batch AS")
    ]
    # point ran 3 chunks (2, 2, 1); the other 5 tables ran 1 chunk each = 8 total.
    assert len(insert_stmts) == 8
    allowed_params = {
        (rel_type, entity_label, ORG_A, GRAPH_A, entity_label, rel_type, entity_label, 2)
        for _table, entity_label, rel_type, _col in seeder._BACKFILL_REL_SPECS
    }
    for sql, params in insert_stmts:
        assert "FROM public.node_identity ni JOIN public." in sql
        assert "ORDER BY ni.node_key LIMIT %s" in sql
        assert "FOR KEY SHARE OF ni FOR SHARE OF e FOR KEY SHARE OF c" in sql
        assert "ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING" in sql
        assert params in allowed_params

    # (b) backfill_record_kind_relations discovers all org graphs from record_cursor
    # without gating on NOT EXISTS (concept_scheme); one non-blocking probe then
    # shared-locks + commits per chunk.
    conn2 = _ChunkedBackfillConn(
        table_rowcounts={"point": [2, 1]},
        cursor_rows=[(ORG_A, GRAPH_A)],
    )
    summary = seeder.backfill_record_kind_relations(
        conn2, org_id=ORG_A, graph_id=None, batch_size=2,
    )
    assert summary["graphs"] == 1
    assert summary["backfilled_relations"] == 3
    assert summary["backfilled"] == [(ORG_A, GRAPH_A)]
    assert summary["drain_probe_acquired"] is True
    assert conn2.try_lock_fetchone_calls == 1
    # 7 chunks total: 2 for point (2, 1) + 1 each for the other 5 specs.
    assert summary["chunks"] == 7
    # 1 drain-probe commit + 7 per-chunk commits.
    assert conn2.committed == 8
    cursor_sqls = [sql for sql in conn2.trace if "FROM public.record_cursor" in sql]
    assert len(cursor_sqls) == 1
    assert "concept_scheme" not in cursor_sqls[0]
    probe_sqls = [
        sql for sql in conn2.trace
        if sql.startswith("SELECT pg_try_advisory_xact_lock(")
    ]
    assert len(probe_sqls) == 1
    probe_idx = conn2.events.index(probe_sqls[0])
    assert conn2.events[probe_idx + 1] == "commit"
    first_chunk_idx = next(
        i for i, sql in enumerate(conn2.events) if sql.startswith("WITH batch AS")
    )
    assert probe_idx < first_chunk_idx
    shared_lock_sqls = [
        sql for sql in conn2.trace
        if sql.startswith("SELECT pg_advisory_xact_lock_shared(")
    ]
    assert len(shared_lock_sqls) == 7
    assert not any(
        sql.startswith("SELECT pg_advisory_xact_lock(")
        for sql in conn2.trace
    )

    # (c) Two graphs in the same org share ONE org-wide drain probe.
    conn3 = _ChunkedBackfillConn(
        cursor_rows=[(ORG_A, GRAPH_A), (ORG_A, "graph-16839-b")],
    )
    summary3 = seeder.backfill_record_kind_relations(
        conn3, org_id=ORG_A, graph_id=None, batch_size=2,
    )
    assert summary3["graphs"] == 2
    assert summary3["drain_probe_acquired"] is True
    assert len([
        sql for sql in conn3.trace
        if sql.startswith("SELECT pg_try_advisory_xact_lock(")
    ]) == 1
    assert conn3.try_lock_fetchone_calls == 1


def test_backfill_record_kind_relations_skips_probe_without_commit_support() -> None:
    """#16959 P1: a connection that cannot commit (or is autocommit) issues no
    transaction advisory probe and reports drain_probe_acquired as None."""
    conn = _ChunkedBackfillConn(table_rowcounts={"point": [1]})
    conn.commit = None  # type: ignore[assignment]
    summary = seeder.backfill_record_kind_relations(
        conn, org_id=ORG_A, graph_id=GRAPH_A, batch_size=2,
    )
    assert summary["drain_probe_acquired"] is None
    assert summary["chunks"] == 6
    assert not any(
        sql.startswith("SELECT pg_try_advisory_xact_lock(")
        for sql in conn.trace
    )
    assert conn.try_lock_fetchone_calls == 0

    conn_auto = _ChunkedBackfillConn(table_rowcounts={"point": [1]})
    conn_auto.autocommit = True
    summary_auto = seeder.backfill_record_kind_relations(
        conn_auto, org_id=ORG_A, graph_id=GRAPH_A, batch_size=2,
    )
    assert summary_auto["drain_probe_acquired"] is None
    assert not any(
        sql.startswith("SELECT pg_try_advisory_xact_lock(")
        for sql in conn_auto.trace
    )
    assert conn_auto.try_lock_fetchone_calls == 0


def test_backfill_record_kind_relations_try_lock_false_still_proceeds() -> None:
    """#16958: when the non-blocking drain probe cannot acquire the exclusive
    lock (try returns False), the backfill still proceeds through shared-locked
    chunks without issuing any blocking exclusive lock."""
    conn = _ChunkedBackfillConn(
        table_rowcounts={"point": [1]},
        try_lock_result=False,
    )
    summary = seeder.backfill_record_kind_relations(
        conn, org_id=ORG_A, graph_id=GRAPH_A, batch_size=2,
    )
    assert summary["graphs"] == 1
    assert summary["chunks"] == 6
    assert summary["drain_probe_acquired"] is False
    assert conn.try_lock_fetchone_calls == 1
    assert conn.committed == 7  # probe commit + 6 chunk commits
    assert len([
        sql for sql in conn.trace
        if sql.startswith("SELECT pg_try_advisory_xact_lock(")
    ]) == 1
    assert len([
        sql for sql in conn.trace
        if sql.startswith("SELECT pg_advisory_xact_lock_shared(")
    ]) == 6
    assert not any(
        sql.startswith("SELECT pg_advisory_xact_lock(")
        for sql in conn.trace
    )


def test_chunked_backfill_row_fallbacks_never_raise_or_loop_forever() -> None:
    """#16892: minimal cursor doubles whose ``fetchone`` returns a 1-tuple
    (``(True,)`` / ``(ORG_A,)``) or ``None`` fall back to ``rowcount`` for
    inserted rows and still terminate after one chunk even when
    ``rowcount >= batch_size``."""

    class _FallbackCursor:
        def __init__(self, conn: _FallbackConn, row: object) -> None:
            self._conn = conn
            self._row = row
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params=None) -> None:
            self._conn.chunks += 1
            if self._conn.chunks > 24:
                raise AssertionError("chunked backfill failed to terminate")
            self.rowcount = 2

        def fetchone(self):
            return self._row

    class _FallbackConn:
        def __init__(self, row: object) -> None:
            self._row = row
            self.chunks = 0

        def cursor(self) -> _FallbackCursor:
            return _FallbackCursor(self, self._row)

    for row in ((True,), (ORG_A,), None):
        conn = _FallbackConn(row)
        inserted = seeder.backfill_kind_concept_relations(
            conn, org_id=ORG_A, graph_id=GRAPH_A, batch_size=2,
        )
        assert inserted == 12  # 6 specs * rowcount=2, one chunk each
        assert conn.chunks == 6


def test_chunked_backfill_continues_after_on_conflict_do_nothing_skip() -> None:
    """#16892 P2: a full candidate batch whose INSERT inserted fewer rows because
    of ON CONFLICT DO NOTHING must continue to the next chunk. Termination keys
    on the candidate batch count, not the inserted count; mapping rows are
    accepted as well as tuples."""
    conn = _ChunkedBackfillConn(
        table_rowcounts={
            # point: full batch (2 candidates) with 1 skip -> must continue;
            # next chunk repeats the shape; final candidate batch is short.
            "point": [(2, 1), (2, 1), (1, 1)],
            # object: mapping row shape, full batch with 1 skip then short.
            "object": [
                {"batch_count": 2, "ins_count": 1},
                {"batch_count": 1, "ins_count": 1},
            ],
        },
    )
    inserted = seeder.backfill_kind_concept_relations(
        conn, org_id=ORG_A, graph_id=GRAPH_A, batch_size=2,
    )
    # point: 1+1+1 = 3 inserted across 3 chunks (would have stopped after 1
    # chunk if the loop keyed on rowcount < batch_size); object: 1+1 = 2 across
    # 2 chunks; other four tables run one empty chunk each.
    assert inserted == 5
    point_stmts = [
        (sql, params) for sql, params in conn.statements
        if sql.startswith("WITH batch AS") and "JOIN public.point e" in sql
    ]
    assert len(point_stmts) == 3
    object_stmts = [
        (sql, params) for sql, params in conn.statements
        if sql.startswith("WITH batch AS") and "JOIN public.object e" in sql
    ]
    assert len(object_stmts) == 2


def test_background_backfill_schedule_recovers_after_worker_backlog_full(
    monkeypatch,
) -> None:
    """#16892 P1: a done Future carrying _WorkerBacklogFull must surface from
    _schedule_skos_relation_backfill so the pending key is discarded and a
    later retry succeeds instead of leaking _SKOS_BACKFILL_PENDING forever."""
    _reset_state(monkeypatch)
    monkeypatch.setattr(
        rw, "_schedule_skos_relation_backfill",
        _REAL_SCHEDULE_SKOS_RELATION_BACKFILL,
    )
    key = (ORG_A, GRAPH_A)

    class _FakeWorker:
        def __init__(self, future: concurrent.futures.Future) -> None:
            self._future = future

        def submit(self, fn):
            return self._future

    rejected = concurrent.futures.Future()
    rejected.set_exception(
        monitoring._WorkerBacklogFull("skos_backfill backlog full (32) — worker wedged")
    )
    monkeypatch.setattr(monitoring, "daemon_worker", lambda _name: _FakeWorker(rejected))
    assert rw._schedule_skos_relation_backfill(
        dsn=DSN, org_id=ORG_A, graph_id=GRAPH_A,
    ) is False
    assert key not in rw._SKOS_BACKFILL_PENDING

    # Backlog clears: the next schedule attempt succeeds and stays in flight.
    accepted = concurrent.futures.Future()
    monkeypatch.setattr(monitoring, "daemon_worker", lambda _name: _FakeWorker(accepted))
    assert rw._schedule_skos_relation_backfill(
        dsn=DSN, org_id=ORG_A, graph_id=GRAPH_A,
    ) is True
    assert key in rw._SKOS_BACKFILL_PENDING
    rw._reset_skos_backfill_state()


def test_live_write_schedules_coalesced_background_backfill_without_blocking(
    monkeypatch,
) -> None:
    """#16892 P1: committing a live-write core seed triggers a best-effort,
    coalesced per-(org_id, graph_id) background backfill on ``skos_backfill``
    using its own short-lived connection without blocking the live write."""
    _reset_state(monkeypatch)
    monkeypatch.setattr(
        rw, "_schedule_skos_relation_backfill",
        _REAL_SCHEDULE_SKOS_RELATION_BACKFILL,
    )
    monkeypatch.setattr(
        live_write, "replay_seed_events",
        lambda events, conn, *, org_id="", graph_id="": len(events),
    )

    live_conn = _ScopedProbeConn(probe_present=False)
    bg_conn = _ChunkedBackfillConn(table_rowcounts={"point": [1]})
    bg_started = threading.Event()
    bg_release = threading.Event()
    bg_finished = threading.Event()
    bg_calls: list[tuple[str, str, int]] = []
    seen_batch_sizes: list[object] = []

    real_backfill = seeder.backfill_record_kind_relations

    def _tracked_backfill(conn, *, org_id, graph_id=None, batch_size=None):
        seen_batch_sizes.append(batch_size)
        bg_started.set()
        assert bg_release.wait(timeout=5.0), "background worker was not released"
        try:
            res = real_backfill(
                conn, org_id=org_id, graph_id=graph_id, batch_size=batch_size,
            )
            bg_calls.append((org_id, str(graph_id), res["backfilled_relations"]))
            return res
        finally:
            bg_finished.set()

    monkeypatch.setattr(seeder, "backfill_record_kind_relations", _tracked_backfill)
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: live_conn)
    monkeypatch.setattr(rw, "_open_skos_backfill_connection", lambda _dsn: bg_conn)

    try:
        # Live write must return immediately even while the background worker is blocked.
        res = rw.write_live_record(
            RECORD, tenant=(ORG_A, GRAPH_A), seq=1, allocate=False,
        )
        assert res is not None and res.applied
        assert bg_started.wait(timeout=5.0), "background backfill was not scheduled"
        # Duplicate trigger while in-flight is coalesced to a no-op.
        assert rw._schedule_skos_relation_backfill(
            dsn=DSN, org_id=ORG_A, graph_id=GRAPH_A, live_conn=live_conn,
        ) is False

        # Unblock and wait for completion.
        bg_release.set()
        assert bg_finished.wait(timeout=5.0), "background backfill did not finish"
        monitoring.daemon_worker(rw.SKOS_BACKFILL_WORKER_NAME).drain(timeout=5.0)

        assert bg_calls == [(ORG_A, GRAPH_A, 1)]
        # Scheduler default chunk size is 500 end-to-end (captured and used in SQL).
        assert seen_batch_sizes == [500]
        chunk_stmts = [
            (sql, params) for sql, params in bg_conn.statements
            if sql.startswith("WITH batch AS")
        ]
        assert len(chunk_stmts) == 6
        assert all(params[-1] == 500 for _sql, params in chunk_stmts)
        # 1 drain-probe commit + 6 chunk commits (5 empty tables + point).
        assert bg_conn.committed == 7
        assert bg_conn.closed == 1
        # Duplicate trigger after completion for the same (dsn, org_id, graph_id) is also coalesced.
        assert rw._schedule_skos_relation_backfill(
            dsn=DSN, org_id=ORG_A, graph_id=GRAPH_A, live_conn=live_conn,
        ) is False
        # Missing / non-Postgres DSN is a clean no-op.
        assert rw._schedule_skos_relation_backfill(
            dsn="", org_id=ORG_A, graph_id="other-graph",
        ) is False
        assert rw._schedule_skos_relation_backfill(
            dsn="sqlite:///:memory:", org_id=ORG_A, graph_id="other-graph",
        ) is False
    finally:
        bg_release.set()
        monitoring.daemon_worker(rw.SKOS_BACKFILL_WORKER_NAME).drain(timeout=5.0)
        rw._reset_skos_backfill_state()


def test_background_backfill_retries_when_drain_probe_blocked(monkeypatch) -> None:
    """#16959 P2: a False drain probe triggers bounded retries; done_key is only
    marked once a probe is not False (e.g. a later retry acquires it)."""
    _reset_state(monkeypatch)
    monkeypatch.setattr(seeder, "_has_driver_identity", lambda _c: True)
    done_key = (DSN, ORG_A, GRAPH_A)

    def _run_with_summaries(summaries):
        conn = _FakeDriverConn()
        monkeypatch.setattr(
            rw, "_open_skos_backfill_connection", lambda _dsn: conn,
        )
        calls: list[object] = []

        def _fake_backfill(_conn, *, org_id, graph_id=None, batch_size=2000):
            calls.append(batch_size)
            return summaries.pop(0)

        monkeypatch.setattr(
            seeder, "backfill_record_kind_relations", _fake_backfill,
        )
        rw._run_skos_relation_backfill(
            DSN, ORG_A, GRAPH_A, _drain_retry_delay_s=0.0,
        )
        return calls

    calls = _run_with_summaries([
        {"drain_probe_acquired": False, "backfilled_relations": 0},
        {"drain_probe_acquired": False, "backfilled_relations": 0},
        {"drain_probe_acquired": False, "backfilled_relations": 0},
    ])
    assert calls == [500, 500, 500]  # initial attempt + 2 retries
    assert done_key not in rw._SKOS_BACKFILL_DONE

    rw._reset_skos_backfill_state()
    calls = _run_with_summaries([
        {"drain_probe_acquired": False, "backfilled_relations": 0},
        {"drain_probe_acquired": True, "backfilled_relations": 3},
    ])
    assert calls == [500, 500]
    assert done_key in rw._SKOS_BACKFILL_DONE
