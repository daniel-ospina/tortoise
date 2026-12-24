"""Tests for #13632 (persisted + identity-aware coverage contract + by-value write lane)."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from tortoise import record_vector

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATION_PATH = (
    REPO_ROOT / "supabase" / "migrations" / "20261224010000_record_vector_coverage.sql"
)
_SCOPE = ("org_13632", "graph_13632")
_DSN = "postgresql://localhost/record_13632"


class _FakeConn:
    def __init__(self, cur: _FakeCursor):
        self._cur = cur
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


class _FakeCursor:
    def __init__(self, db: dict[tuple[str, str, str], tuple[int, int, bool, str]],
                 *, record_counts: dict[str, int] | None = None,
                 record_ids: dict[str, set[str]] | None = None,
                 raise_on_load: Exception | None = None,
                 raise_on_upsert: Exception | None = None):
        self.db = db
        self.record_counts = record_counts or {}
        self.record_ids = record_ids or {}
        self.raise_on_load = raise_on_load
        self.raise_on_upsert = raise_on_upsert
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self._rows: list[tuple[Any, ...]] = []
        self._one: tuple[Any, ...] | None = None
        self.closed = False

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.statements.append((sql, tuple(params)))
        self._rows = []
        self._one = None
        if "FROM public.record_vector_coverage" in sql:
            if self.raise_on_load is not None:
                raise self.raise_on_load
            org_id, graph_id = params
            self._rows = [
                (lbl, rv, gv, triv, rsn)
                for (o, g, lbl), (rv, gv, triv, rsn) in self.db.items()
                if o == org_id and g == graph_id
            ]
        elif "INSERT INTO public.record_vector_coverage" in sql:
            if self.raise_on_upsert is not None:
                raise self.raise_on_upsert
            org_id, graph_id, lbl, rv, gv, triv, rsn = params
            prev = self.db.get((org_id, graph_id, lbl))
            if prev is not None:
                rv = max(prev[0], rv)
            self.db[(org_id, graph_id, lbl)] = (rv, gv, bool(triv), str(rsn))
        elif "WHERE NOT EXISTS" in sql and "unnest(" in sql:
            sample_ids, _org_id, _graph_id = params
            table = re.search(r"FROM public\.(\w+) AS t", sql).group(1)
            present = self.record_ids.get(table, set())
            self._rows = [(sid,) for sid in sample_ids if sid not in present]
        elif "SELECT count(*)" in sql:
            table = re.search(r"FROM public\.(\w+) AS t", sql).group(1)
            count = self.record_counts.get(table, 0)
            if "LIMIT %s" in sql:
                cap = int(params[-1])
                count = min(count, cap)
            self._one = (count,)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._one

    def close(self) -> None:
        self.closed = True


def _install_fake_record(monkeypatch, cur: _FakeCursor) -> list[_FakeConn]:
    import tortoise.record_projection as rp
    import tortoise.record_serve as rs

    conns: list[_FakeConn] = []

    def _open(*_args, **_kwargs):
        conn = _FakeConn(cur)
        conns.append(conn)
        return conn

    monkeypatch.setattr(rs, "open_record", _open, raising=True)
    monkeypatch.setattr(rp, "scope_connection", lambda _c, _org: cur, raising=True)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", _DSN)
    monkeypatch.delenv(record_vector.ARMING_ENV, raising=False)
    record_vector.reset_coverage_cache()
    return conns


def test_persisted_coverage_hydrates_on_cold_process_without_graph_query(monkeypatch):
    """Part 1: substantive verdicts persist and re-hydrate in one batch SELECT
    across restarts so mirror_required() and coverage() avoid cold-boot loss."""
    db: dict[tuple[str, str, str], tuple[int, int, bool, str]] = {}
    cur = _FakeCursor(
        db,
        record_counts={"object": 5, "event": 3},
        record_ids={"object": {"o1", "o2"}, "event": {"e1"}},
    )
    conns = _install_fake_record(monkeypatch, cur)
    scope = record_vector._Scope(*_SCOPE)

    v_obj = record_vector.coverage(
        "object", scope,
        graph_vectors=2,
        graph_vector_ids=lambda _lbl, _lim: ["o1", "o2"],
    )
    v_evt = record_vector.coverage(
        "event", scope,
        graph_vectors=1,
        graph_vector_ids=lambda _lbl, _lim: ["e1"],
    )
    assert v_obj.verified is True and v_obj.trivial is False
    assert v_evt.verified is True and v_evt.trivial is False
    assert (*_SCOPE, "object") in db and (*_SCOPE, "event") in db
    assert any(c.commits > 0 for c in conns)

    # Simulate process restart: clear in-memory caches and count fresh queries.
    record_vector.reset_coverage_cache()
    cur.statements.clear()
    graph_calls: list[str] = []

    assert record_vector.mirror_required("object", scope=_SCOPE) is False
    assert record_vector.mirror_required("event", scope=_SCOPE) is False
    hydrated = record_vector.coverage(
        "object", scope,
        graph_population=lambda lbl: (graph_calls.append(lbl) or 99),
    )
    assert hydrated.verified is True and hydrated.trivial is False
    assert graph_calls == []
    load_stmts = [s for s, _ in cur.statements if "FROM public.record_vector_coverage" in s]
    assert len(load_stmts) == 1
    assert not any("SELECT count(*)" in s for s, _ in cur.statements)


def test_trivial_verdict_is_not_persisted_and_skipped_on_read(monkeypatch):
    """Vacuous 0/0 verdicts must never be persisted or promoted from storage."""
    db: dict[tuple[str, str, str], tuple[int, int, bool, str]] = {}
    cur = _FakeCursor(db, record_counts={"object": 0})
    _install_fake_record(monkeypatch, cur)
    scope = record_vector._Scope(*_SCOPE)

    verdict = record_vector.coverage("object", scope, graph_vectors=0)
    assert verdict.verified is True and verdict.trivial is True
    assert db == {}

    # Even if a trivial row appeared in storage, hydration ignores it.
    db[(*_SCOPE, "subject")] = (0, 0, True, "vacuous")
    record_vector.reset_coverage_cache()
    assert record_vector.mirror_required("subject", scope=_SCOPE) is True


def test_persisted_hydration_fails_soft_with_ttl_and_coverage_verified_stays_cache_only(
        monkeypatch):
    """Missing table / DB outage fails soft for COVERAGE_TTL_SECONDS, and
    coverage_verified() never opens a DB connection."""
    db: dict[tuple[str, str, str], tuple[int, int, bool, str]] = {}
    cur = _FakeCursor(db, raise_on_load=RuntimeError("relation does not exist"))
    conns = _install_fake_record(monkeypatch, cur)

    assert record_vector.coverage_verified("object", scope=_SCOPE) is False
    assert conns == []

    # First mirror_required hits DB once, fails soft, and caches the negative miss.
    assert record_vector.mirror_required("object", scope=_SCOPE) is True
    assert len(conns) == 1
    assert record_vector.mirror_required("object", scope=_SCOPE) is True
    assert len(conns) == 1


def test_cardinality_preserving_id_mismatch_fails_closed_without_persisting(monkeypatch):
    """Part 3: 2-vs-2 with disjoint IDs must NOT verify or persist."""
    db: dict[tuple[str, str, str], tuple[int, int, bool, str]] = {}
    cur = _FakeCursor(
        db,
        record_counts={"object": 2},
        record_ids={"object": {"r1", "r2"}},
    )
    _install_fake_record(monkeypatch, cur)
    scope = record_vector._Scope(*_SCOPE)

    verdict = record_vector.coverage(
        "object", scope,
        graph_vectors=2,
        graph_vector_ids=lambda _lbl, _lim: ["g1", "g2"],
    )
    assert verdict.verified is False
    assert verdict.trivial is False
    assert "identity check failed" in verdict.reason
    assert db == {}
    assert record_vector.mirror_required("object", scope=_SCOPE) is True


def test_unkeyed_graph_vector_node_fails_closed_and_zero_graph_skips_sample(monkeypatch):
    """Unkeyed graph vector nodes fail closed; graph_vectors=0 skips sampling."""
    db: dict[tuple[str, str, str], tuple[int, int, bool, str]] = {}
    cur = _FakeCursor(
        db,
        record_counts={"object": 2},
        record_ids={"object": {"g1", "g2"}},
    )
    _install_fake_record(monkeypatch, cur)
    scope = record_vector._Scope(*_SCOPE)

    unkeyed = record_vector.coverage(
        "object", scope,
        graph_vectors=2,
        graph_vector_ids=lambda _lbl, _lim: ["g1", None],  # type: ignore[list-item]
    )
    assert unkeyed.verified is False
    assert "unkeyed" in unkeyed.reason
    assert db == {}

    # Aggregate-only verification (no graph_vector_ids) with graph_vectors > 0
    # must NOT persist a contract row that could mask a cardinality mismatch.
    record_vector.reset_coverage_cache()
    agg_only = record_vector.coverage("object", scope, graph_vectors=2)
    assert agg_only.verified is True and agg_only.trivial is False
    assert db == {}

    record_vector.reset_coverage_cache()
    sampled: list[str] = []
    post_strip = record_vector.coverage(
        "object", scope,
        graph_vectors=0,
        graph_vector_ids=lambda lbl, _lim: (sampled.append(lbl) or ["g1"]),
    )
    assert post_strip.verified is True and post_strip.trivial is False
    assert sampled == []
    assert (*_SCOPE, "object") in db


def test_fake_3tuple_knn_rows_are_ignored_by_hydration(monkeypatch):
    """Strict 5-tuple validation prevents kNN 3-tuple stubs from polluting _COVERAGE."""
    import tortoise.record_projection as rp
    import tortoise.record_serve as rs

    class _ThreeTupleCursor:
        def execute(self, _sql, _params=()):
            pass

        def fetchall(self):
            return [("object", 0.1, "2026-12-24T00:00:00Z")]

        def close(self):
            pass

    cur = _ThreeTupleCursor()
    monkeypatch.setattr(rs, "open_record", lambda *a, **k: _FakeConn(cur), raising=True)
    monkeypatch.setattr(rp, "scope_connection", lambda *a, **k: cur, raising=True)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", _DSN)
    record_vector.reset_coverage_cache()

    assert record_vector.mirror_required("object", scope=_SCOPE) is True


def test_by_value_hosted_sdk_write_doors_retire_event_and_entity_mirrors_on_cold_restart(
        tmp_path, monkeypatch):
    """Part 2: with NO ambient ContextVar, by-value TortoiseSDK write doors hydrate
    persisted contracts and retire the graph mirror for event/object/subject."""
    from tortoise import derived_embedding
    from tortoise.record_writer import record_tenant
    from tortoise.sdk import TortoiseSDK

    db: dict[tuple[str, str, str], tuple[int, int, bool, str]] = {
        (*_SCOPE, "object"): (10, 0, False, "persisted object"),
        (*_SCOPE, "subject"): (4, 0, False, "persisted subject"),
        (*_SCOPE, "event"): (7, 0, False, "persisted event"),
    }
    cur = _FakeCursor(db)
    _install_fake_record(monkeypatch, cur)
    assert record_tenant() is None

    sdk = TortoiseSDK(str(tmp_path / "hosted_13632.db"))
    try:
        sdk._bind_record_tenant(*_SCOPE)
        encode_calls: list[str] = []
        monkeypatch.setattr(
            derived_embedding, "encode",
            lambda text, *_a, **_k: (encode_calls.append(text) or [0.1] * 384),
            raising=True)
        monkeypatch.setattr(
            sdk, "_write_record_projection", lambda *a, **k: None, raising=True)

        # (a) create_entity("object") & create_entity("subject") on cold cache
        sdk.create_entity("object", "gadget-13632", _server_id="obj-13632")
        sdk.create_entity("subject", "alice-13632", _server_id="sub-13632")
        assert encode_calls == []

        # (b) _event_raw_write_door drops graph embedding when persisted event is verified
        record_vector.reset_coverage_cache()
        captured_emb: list[Any] = []
        monkeypatch.setattr(
            sdk, "_journal_event_raw_write",
            lambda _eid, _props, **_kw: (captured_emb.append(_kw.get("embedding")) or True),
            raising=True)
        proj = sdk._get_proj()
        assert sdk._event_raw_write_door(
            proj,
            "MERGE (e:Event {id: $eid}) SET e += $props",
            event_id="evt-13632",
            props={"id": "evt-13632", "eventId": "evt-13632", "name": "test"},
            event_kind="AgentSession",
            embedding=[0.2] * 384,
            lane="test-13632",
        ) is True
        assert captured_emb == [None]

        # (c) _embedding_repair_attempt returns ("retired", None) on cold cache
        record_vector.reset_coverage_cache()
        status, emb = sdk._embedding_repair_attempt(
            "evt-13632", {"title": "test"}, "body", "test", proj, "2026-12-24T00:00:00Z")
        assert (status, emb) == ("retired", None)
    finally:
        sdk.close()


def test_record_vector_coverage_migration_contract():
    """Pin header stamp, DDL shape, RLS, NULLIF policy, grants, and UPSERT columns."""
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    lines = sql.splitlines()
    assert "20261224010000" in lines[1], lines[1]
    assert "CREATE TABLE IF NOT EXISTS public.record_vector_coverage" in sql
    assert "PRIMARY KEY (org_id, graph_id, label)" in sql
    assert "REFERENCES public.graphs (org_id, id) ON DELETE CASCADE" in sql
    assert "ENABLE ROW LEVEL SECURITY" in sql
    assert "FORCE ROW LEVEL SECURITY" in sql
    assert "NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')" in sql
    assert "GRANT SELECT ON public.record_vector_coverage TO authenticated;" in sql
    assert "GRANT SELECT, INSERT, UPDATE ON public.record_vector_coverage TO tortoise_record_app;" in sql
    assert "DELETE ON public.record_vector_coverage TO tortoise_record_app" not in sql

    cols_match = re.search(
        r"INSERT INTO public\.record_vector_coverage\s*\(([^)]+)\)",
        record_vector.COVERAGE_UPSERT_SQL,
    )
    assert cols_match is not None
    cols = {c.strip() for c in cols_match.group(1).split(",")}
    assert cols == {
        "org_id", "graph_id", "label", "record_vectors", "graph_vectors",
        "trivial", "reason", "verified_at", "updated_at",
    }
