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

from types import SimpleNamespace

from tortoise import live_write
from tortoise import record_projection as rp
from tortoise import record_writer as rw
from tortoise import skos_type_seeder as seeder

DSN = "postgresql://u:p@h:5432/tortoise"
ORG_A = "org-16839-a"
GRAPH_A = "graph-16839-a"
RECORD = {"type": "PointCreated", "id": "p_16839", "content": "Live fact"}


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
        if sql == rp.TENANT_GUC_SQL and params:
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
