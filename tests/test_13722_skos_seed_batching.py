"""#13722 PR-1 — batched SKOS seeding, per-tenant locks, and warm-write trims.

Behavioural coverage against a real Postgres (``TEST_RECORD_DB_URI``), kept to
coarse outputs rather than statement shapes:

1. A fresh seed issues a bounded number of round trips (<= 25 vs ~501 before)
   and produces the exact shipped vocabulary (6 schemes, 170 concepts, 149 SKOS
   links), idempotently.  The ``behavior = '{}'`` upsert guard is preserved.
2. A restart (empty in-memory seeded cache) probes the DB once and marks the
   tenant seeded without re-seeding; the next write stays <= 20 statements.
3. Blocking tenant A's seed does not stall tenant B, and concurrent same-graph
   writers serialize cleanly onto monotonic positions 1 and 2.
4. Under a synthetic 20 ms per-execute RTT, the fresh first write stays under
   2 s and the warm second write under 1 s.
"""
from __future__ import annotations

import contextlib
import os
import threading
import time
import uuid

import pytest

from tortoise import record_writer as rw
from tortoise import skos_type_seeder as seeder
from tortoise.skos_type_seeder import seed_type_schemes_to_store


def _db_or_skip():
    dsn = os.environ.get("TEST_RECORD_DB_URI")
    if not dsn:
        pytest.skip("TEST_RECORD_DB_URI not set — no Postgres carrying the record migrations")
    psycopg2 = pytest.importorskip("psycopg2")
    return dsn, psycopg2


def _helpers():
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _seed_tenant,
    )
    return _app_role_dsn, _ensure_record_schema, _seed_tenant


def _fresh_tenant(admin, psycopg2, dsn):
    _app_role_dsn, _ensure_record_schema, _seed_tenant = _helpers()
    _ensure_record_schema(admin)
    org = f"org-13722-sb-{uuid.uuid4().hex[:8]}"
    graph = f"graph-13722-sb-{uuid.uuid4().hex[:8]}"
    _seed_tenant(admin, (org, graph))
    app = psycopg2.connect(_app_role_dsn(dsn))
    app.autocommit = False
    return org, graph, app


class _CountCursor:
    def __init__(self, cur, log, delay=0.0):
        self._cur, self._log, self._delay = cur, log, delay

    def execute(self, sql, params=None):
        self._log.append(sql)
        if self._delay:
            time.sleep(self._delay)
        return self._cur.execute(sql, params)

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def close(self):
        return self._cur.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False

    @property
    def rowcount(self):
        return getattr(self._cur, "rowcount", -1)


class _CountingConnection:
    """Real psycopg2 connection proxy: counts execute() calls and can add RTT."""

    def __init__(self, raw, *, delay=0.0):
        self._raw = raw
        self.statements: list[str] = []
        self._delay = delay

    @property
    def info(self):
        return self._raw.info

    def cursor(self, *args, **kwargs):
        return _CountCursor(
            self._raw.cursor(*args, **kwargs), self.statements, self._delay)

    def commit(self):
        return self._raw.commit()

    def rollback(self):
        return self._raw.rollback()

    def close(self):
        return self._raw.close()

    def __getattr__(self, name):
        return getattr(self._raw, name)


def _record(idx: int) -> dict:
    point_id = f"p-13722-{idx}-{uuid.uuid4().hex[:8]}"
    return {
        "type": "PointAdded",
        "ts": f"2025-01-01T00:00:0{idx}Z",
        "id": point_id,
        "point": {"id": point_id, "content": "seed batching", "pointKind": "statement"},
    }


def _vocab_counts(admin, org: str, graph: str) -> tuple[int, int, int]:
    with admin.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM public.concept_scheme WHERE org_id=%s AND graph_id=%s",
            (org, graph))
        schemes = cur.fetchone()[0]
        cur.execute(
            "SELECT count(*) FROM public.concept WHERE org_id=%s AND graph_id=%s",
            (org, graph))
        concepts = cur.fetchone()[0]
        cur.execute(
            "SELECT count(*) FROM public.relation WHERE org_id=%s AND graph_id=%s "
            "AND rel_type IN ('BROADER','RELATED','EXACT_MATCH') "
            "AND src_label='Concept' AND tgt_label='Concept'",
            (org, graph))
        links = cur.fetchone()[0]
    return schemes, concepts, links


@pytest.fixture(autouse=True)
def _isolated_seed_state(monkeypatch):
    """No inherited in-memory seed marks or per-key locks between tests."""
    monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())
    seeder._SEED_KEY_LOCKS.clear()
    yield
    seeder._SEED_KEY_LOCKS.clear()


def test_fresh_seed_round_trip_budget_parity_and_idempotence() -> None:
    dsn, psycopg2 = _db_or_skip()
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    app = None
    try:
        org, graph, app = _fresh_tenant(admin, psycopg2, dsn)
        conn = _CountingConnection(app)
        summary = seeder.ensure_record_type_schemes_seeded(
            conn, org_id=org, graph_id=graph)
        assert summary is not None
        assert len(conn.statements) <= 25, (
            f"fresh seed executed {len(conn.statements)} statements — expected <=25")
        assert summary["schemes"] == 6 and summary["concepts"] == 170
        assert summary["links"] == 149, summary
        app.commit()

        assert _vocab_counts(admin, org, graph) == (6, 170, 149)
        # Spot-check link semantics (not just row count): a known RELATED edge.
        with admin.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM public.relation r "
                "JOIN public.concept s ON s.org_id=r.org_id AND s.graph_id=r.graph_id "
                "AND s.node_key=r.src_key "
                "JOIN public.concept t ON t.org_id=r.org_id AND t.graph_id=r.graph_id "
                "AND t.node_key=r.tgt_key "
                "WHERE r.org_id=%s AND r.graph_id=%s AND r.rel_type='RELATED' "
                "AND s.slug='core:rule' AND t.slug='core:standard'",
                (org, graph))
            assert cur.fetchone()[0] == 1

        # Preserve a stored behavior payload through a re-seed with an empty
        # behavior event (the #16015 upsert guard).
        with admin.cursor() as cur:
            cur.execute(
                "UPDATE public.concept SET behavior='{\"marker\": true}'::jsonb "
                "WHERE org_id=%s AND graph_id=%s AND slug='core:Object'",
                (org, graph))
        app.rollback()
        reseed_conn = _CountingConnection(app)
        reseed = seed_type_schemes_to_store(
            record_conn=reseed_conn, org_id=org, graph_id=graph)
        app.commit()
        assert reseed["applied"] == 325
        assert _vocab_counts(admin, org, graph) == (6, 170, 149)
        with admin.cursor() as cur:
            cur.execute(
                "SELECT behavior->>'marker' FROM public.concept "
                "WHERE org_id=%s AND graph_id=%s AND slug='core:Object'",
                (org, graph))
            assert cur.fetchone()[0] == "true"
        # Per-key lock registry cleaned itself up.
        assert seeder._SEED_KEY_LOCKS == {}
    finally:
        with contextlib.suppress(Exception):
            if app is not None:
                app.close()
        admin.close()


def test_restart_probes_db_and_does_not_reseed(monkeypatch) -> None:
    from tortoise import embeddings
    monkeypatch.setattr(embeddings.EmbeddingModel, "get",
                        classmethod(lambda cls, *a, **k: None))
    dsn, psycopg2 = _db_or_skip()
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    app = None
    try:
        org, graph, app = _fresh_tenant(admin, psycopg2, dsn)
        wrapped = _CountingConnection(app)
        seeder.ensure_record_type_schemes_seeded(wrapped, org_id=org, graph_id=graph)
        app.commit()
        assert _vocab_counts(admin, org, graph) == (6, 170, 149)

        # Simulate a process restart: the in-memory cache is gone.
        seeder._SEEDED_RECORD_TENANTS.clear()
        app.rollback()
        counted = _CountingConnection(app)
        write = rw.RecordWriter(dsn=dsn).write(
            [_record(1)], org_id=org, graph_id=graph, conn=counted, first_seq=1)
        assert write.applied
        app.commit()
        assert write.seed_cache_key, "the DB probe should let the post-commit mark run"
        assert len(counted.statements) <= 20, (
            f"restart write executed {len(counted.statements)} statements — expected <=20")
        # It probed the DB rather than re-running the seed.
        with admin.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM public.concept_scheme WHERE org_id=%s AND graph_id=%s",
                (org, graph))
            assert cur.fetchone()[0] == 6
        # And a second cache-miss ensure returns None (probe already present).
        app.rollback()
        seeder._SEEDED_RECORD_TENANTS.clear()
        assert seeder.ensure_record_type_schemes_seeded(
            app, org_id=org, graph_id=graph) is None
        app.rollback()
    finally:
        with contextlib.suppress(Exception):
            if app is not None:
                app.close()
        admin.close()


def test_probe_reseeds_when_stored_shipped_vocabulary_is_stale() -> None:
    """The restart probe compares CONTENT, not just IDs (#13722 Fix 2).

    A release that changes a shipped label/edge must reach existing tenants:
    the probe therefore refuses a tenant whose stored shipped vocabulary no
    longer matches what seeding would write, and falls through to re-seed.
    """
    dsn, psycopg2 = _db_or_skip()
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    app = None
    try:
        org, graph, app = _fresh_tenant(admin, psycopg2, dsn)
        seeder.ensure_record_type_schemes_seeded(app, org_id=org, graph_id=graph)
        app.commit()
        with admin.cursor() as cur:
            cur.execute(
                "UPDATE public.concept SET pref_label='stale-label' "
                "WHERE org_id=%s AND graph_id=%s AND slug='core:Object'",
                (org, graph))
            cur.execute(
                "SELECT pref_label FROM public.concept "
                "WHERE org_id=%s AND graph_id=%s AND slug='core:Object'",
                (org, graph))
            assert cur.fetchone()[0] == 'stale-label'
        seeder._SEEDED_RECORD_TENANTS.clear()
        app.rollback()
        summary = seeder.ensure_record_type_schemes_seeded(
            app, org_id=org, graph_id=graph)
        app.commit()
        assert summary is not None and summary["concepts"] == 170
        with admin.cursor() as cur:
            cur.execute(
                "SELECT pref_label FROM public.concept "
                "WHERE org_id=%s AND graph_id=%s AND slug='core:Object'",
                (org, graph))
            assert cur.fetchone()[0] != 'stale-label'
    finally:
        with contextlib.suppress(Exception):
            if app is not None:
                app.close()
        admin.close()


def test_blocking_one_tenant_seed_does_not_stall_another() -> None:
    dsn, psycopg2 = _db_or_skip()
    _app_role_dsn, _ensure_record_schema, _seed_tenant = _helpers()
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    block = None
    conns = []
    try:
        _ensure_record_schema(admin)
        org_a, graph_a = f"org-13722-a-{uuid.uuid4().hex[:8]}", f"graph-a-{uuid.uuid4().hex[:8]}"
        org_b, graph_b = f"org-13722-b-{uuid.uuid4().hex[:8]}", f"graph-b-{uuid.uuid4().hex[:8]}"
        _seed_tenant(admin, (org_a, graph_a))
        _seed_tenant(admin, (org_b, graph_b))

        # Hold tenant A's org advisory lock from a separate transaction so A's
        # seed blocks INSIDE its per-key lock.
        block = psycopg2.connect(dsn)
        block.autocommit = False
        with block.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('record-skos:' || %s, 0))",
                (org_a,))
        blocker_pid = block.get_backend_pid()

        result_a: list = []

        def _seed_a():
            conn = psycopg2.connect(_app_role_dsn(dsn))
            conn.autocommit = False
            conns.append(conn)
            try:
                result_a.append(seeder.ensure_record_type_schemes_seeded(
                    conn, org_id=org_a, graph_id=graph_a))
                conn.commit()
            finally:
                conn.close()

        thread_a = threading.Thread(target=_seed_a, daemon=True)
        thread_a.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with admin.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND %s = ANY(pg_blocking_pids(pid))",
                    (blocker_pid,))
                if cur.fetchone()[0]:
                    break
            time.sleep(0.02)
        else:
            pytest.fail("tenant A's seed never blocked on the held advisory lock")

        # Tenant B's write must not wait on A's per-key lock.
        conn_b = psycopg2.connect(_app_role_dsn(dsn))
        conn_b.autocommit = False
        conns.append(conn_b)
        t0 = time.monotonic()
        write_b = rw.RecordWriter(dsn=dsn).write(
            [_record(2)], org_id=org_b, graph_id=graph_b, conn=conn_b, first_seq=1)
        conn_b.commit()
        elapsed_b = time.monotonic() - t0
        assert write_b.applied
        assert elapsed_b < 5.0, f"tenant B write stalled {elapsed_b:.2f}s behind A"
        assert _vocab_counts(admin, org_b, graph_b) == (6, 170, 149)
        assert thread_a.is_alive(), "tenant A's seed should still be blocked"

        block.rollback()
        thread_a.join(timeout=15)
        assert not thread_a.is_alive()
        assert result_a and result_a[0] is not None
        assert _vocab_counts(admin, org_a, graph_a) == (6, 170, 149)
    finally:
        if block is not None:
            with contextlib.suppress(Exception):
                block.rollback()
            with contextlib.suppress(Exception):
                block.close()
        for conn in conns:
            with contextlib.suppress(Exception):
                conn.close()
        admin.close()


def test_concurrent_same_graph_writers_serialize_positions() -> None:
    dsn, psycopg2 = _db_or_skip()
    _app_role_dsn, _ensure_record_schema, _seed_tenant = _helpers()
    from tortoise import record_allocator as ra

    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    try:
        org, graph, app = _fresh_tenant(admin, psycopg2, dsn)
        try:
            ra.seed(app, org_id=org, graph_id=graph, enumerated_floor=0)
            ra.arm(app, org_id=org, graph_id=graph)
            app.commit()
        finally:
            app.close()

        barrier = threading.Barrier(2)
        outcomes: list[tuple[int, int, bool]] = []
        lock = threading.Lock()
        errors: list[BaseException] = []

        def _write(idx: int):
            conn = psycopg2.connect(_app_role_dsn(dsn))
            conn.autocommit = False
            try:
                barrier.wait(timeout=10)
                write = rw.RecordWriter(dsn=dsn).write(
                    [_record(idx)], org_id=org, graph_id=graph,
                    conn=conn, allocate=True, position=True)
                conn.commit()
                if write.seed_cache_key:
                    seeder.mark_record_type_schemes_seeded(
                        org_id=org, graph_id=graph, cache_key=write.seed_cache_key)
                with lock:
                    outcomes.append((write.first_seq, write.last_seq, write.applied))
            except BaseException as exc:
                with lock:
                    errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=_write, args=(i,), daemon=True)
                   for i in (1, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not errors, errors
        assert len(outcomes) == 2
        assert all(applied for _f, _l, applied in outcomes), outcomes
        positions = sorted(outcomes)
        assert [(first, last) for first, last, _ in positions] == [(1, 1), (2, 2)], outcomes
        assert _vocab_counts(admin, org, graph) == (6, 170, 149)
        with admin.cursor() as cur:
            cur.execute(
                "SELECT seq FROM public.journal_event WHERE org_id=%s AND graph_id=%s "
                "ORDER BY seq", (org, graph))
            assert [r[0] for r in cur.fetchall()] == [1, 2]
        assert seeder._SEED_KEY_LOCKS == {}
    finally:
        admin.close()


def test_synthetic_20ms_rtt_fresh_under_2s_warm_under_1s(monkeypatch) -> None:
    from tortoise import embeddings
    monkeypatch.setattr(embeddings.EmbeddingModel, "get",
                        classmethod(lambda cls, *a, **k: None))
    dsn, psycopg2 = _db_or_skip()
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    app = None
    try:
        org, graph, app = _fresh_tenant(admin, psycopg2, dsn)
        fresh_conn = _CountingConnection(app, delay=0.02)
        t0 = time.perf_counter()
        fresh = rw.RecordWriter(dsn=dsn).write(
            [_record(1)], org_id=org, graph_id=graph, conn=fresh_conn, first_seq=1)
        fresh_elapsed = time.perf_counter() - t0
        app.commit()
        assert fresh.applied
        seeder.mark_record_type_schemes_seeded(
            org_id=org, graph_id=graph, cache_key=fresh.seed_cache_key)

        warm_conn = _CountingConnection(app, delay=0.02)
        t0 = time.perf_counter()
        warm = rw.RecordWriter(dsn=dsn).write(
            [_record(2)], org_id=org, graph_id=graph, conn=warm_conn, first_seq=2)
        warm_elapsed = time.perf_counter() - t0
        app.commit()
        assert warm.applied
        assert fresh_elapsed < 2.0, (
            f"fresh first write took {fresh_elapsed:.2f}s with 20ms/execute RTT")
        assert warm_elapsed < 1.0, (
            f"warm second write took {warm_elapsed:.2f}s with 20ms/execute RTT")
    finally:
        with contextlib.suppress(Exception):
            if app is not None:
                app.close()
        admin.close()
