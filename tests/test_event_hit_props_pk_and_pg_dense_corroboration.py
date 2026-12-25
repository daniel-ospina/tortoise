"""Tests for PK-indexed cold hit props (#17402 follow-up) and Postgres dense corroboration (#17348)."""
from __future__ import annotations

import math
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tortoise import record_lexical, record_vector


class _FakeCursor:
    def __init__(self, rows=None, description=None, *, fail: bool = False):
        self.rows = list(rows or [])
        self.description = description
        self.fail = fail
        self.executed: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params=()):
        self.executed.append((sql, tuple(params) if params is not None else ()))
        if self.fail:
            raise RuntimeError("boom")

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConn:
    def __init__(self, cur: _FakeCursor):
        self._cur = cur
        self.closed = False
        self.committed = 0

    def cursor(self):
        return self._cur

    def commit(self):
        self.committed += 1

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def test_read_hit_props_event_uses_primary_key_and_verifies_search_key(monkeypatch):
    """_read_hit_props('event', ...) must query t.node_key = ANY(%s) (event_pkey),
    never coalesce(t.event_id, t.node_key) = ANY(%s), and ignore rows whose
    coalesced search key does not match a requested ID.
    """
    cur = _FakeCursor(
        rows=[
            # Matching row: node_key == event_id == 'ev_1'
            ("ev_1", "ev_1", "Launch", "Subject A", "decision", "kc_1", "live", None),
            # Mismatched search key: node_key == 'ev_2' but event_id == 'ev_other'
            ("ev_2", "ev_other", "Other", "Subject B", "decision", None, "live", None),
        ]
    )
    conn = _FakeConn(cur)
    monkeypatch.setattr("tortoise.record_serve.open_record", lambda **kw: conn)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, org: cur)

    res = record_lexical._read_hit_props(
        "event",
        ["ev_1", "ev_2"],
        carried=("org_1", "g_1"),
        timeout_ms=500,
    )

    assert len(cur.executed) == 1
    sql, params = cur.executed[0]
    assert "t.node_key = ANY(%s)" in sql
    assert "coalesce(t.event_id, t.node_key) = ANY(%s)" not in sql
    assert params == ("org_1", "g_1", ["ev_1", "ev_2"])
    assert set(res.keys()) == {"ev_1"}
    assert res["ev_1"]["name"] == "Launch"
    assert res["ev_1"]["subject"] == "Subject A"
    assert conn.closed is True


def test_read_hit_props_object_uses_targeted_pk_fold_not_full_label_prefetch(monkeypatch):
    """_read_hit_props('object', ...) must use _folded_props_for_ids (PK-indexed
    bounded fold) instead of _folded_terminal_keys (which prefetches all objects
    and fails with 'Lifecycle fold over budget' on >10k-object graphs).
    """
    cur = _FakeCursor(
        rows=[("obj_1", "obj_1", "Alice", "person", None, None, {})],
        description=[(c,) for c in ("node_key", "id", "name", "object_kind", "superseded_by", "superseded_at", "props")],
    )
    conn = _FakeConn(cur)
    monkeypatch.setattr("tortoise.record_serve.open_record", lambda **kw: conn)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, org: cur)
    monkeypatch.setattr(
        record_vector,
        "_fold_prefetch_select",
        lambda table: "t.node_key, t.id, t.name, t.object_kind, t.superseded_by, t.superseded_at, t.props",
    )

    # Guard: _folded_terminal_keys must NOT be called at all.
    def _fail_full_fold(*args, **kwargs):
        raise AssertionError("_folded_terminal_keys should not be called by _read_hit_props")

    monkeypatch.setattr(record_vector, "_folded_terminal_keys", _fail_full_fold)

    lifecycle_calls: list[dict] = []

    def _fake_read_events(_conn, **kwargs):
        lifecycle_calls.append(kwargs)
        return []

    monkeypatch.setattr("tortoise.cache_projection.read_lifecycle_events", _fake_read_events)
    monkeypatch.setattr(
        "tortoise.cache_projection.node_from_row",
        lambda label, row: SimpleNamespace(key=row["id"], props={"name": row["name"], "status": "live"}),
    )
    monkeypatch.setattr(
        "tortoise.cache_projection.apply_event_stream_folds",
        lambda nodes, events: nodes,
    )

    res = record_lexical._read_hit_props(
        "object",
        ["obj_1", "obj_missing"],
        carried=("org_1", "g_1"),
        timeout_ms=500,
    )

    assert len(cur.executed) == 1
    sql, params = cur.executed[0]
    assert "FROM public.object AS t" in sql
    assert "t.node_key = ANY(%s)" in sql
    assert params == ("org_1", "g_1", ["obj_1", "obj_missing"])
    assert len(lifecycle_calls) == 1
    assert lifecycle_calls[0]["target_ids"] == ["obj_1"]
    assert lifecycle_calls[0]["targets"] == ["Alice"]
    assert res == {"obj_1": {"name": "Alice", "status": "live"}}


def test_folded_props_for_ids_declines_on_truncated_events_or_over_budget(monkeypatch):
    from tortoise.cache_projection import LifecycleEventStreamTruncated

    scope = record_vector._Scope(org_id="org_1", graph_id="g_1")
    cur = _FakeCursor()
    conn = _FakeConn(cur)

    # Empty ids: zero queries, empty dict
    assert record_vector._folded_props_for_ids(conn, cur, scope, "object", []) == {}
    assert cur.executed == []

    # Over bind budget: returns None without querying
    monkeypatch.setattr(record_vector, "_FOLDED_TERMINAL_KEY_BUDGET", 2)
    assert record_vector._folded_props_for_ids(conn, cur, scope, "object", ["a", "b", "c"]) is None

    # Truncated lifecycle event stream: returns None -> _read_hit_props raises RecordTextDeclined
    monkeypatch.setattr(record_vector, "_FOLDED_TERMINAL_KEY_BUDGET", 10)
    cur2 = _FakeCursor(
        rows=[("obj_1", "obj_1", "Alice")],
        description=[("node_key",), ("id",), ("name",)],
    )
    conn2 = _FakeConn(cur2)
    monkeypatch.setattr(record_vector, "_fold_prefetch_select", lambda table: "t.node_key, t.id, t.name")
    monkeypatch.setattr("tortoise.record_serve.open_record", lambda **kw: conn2)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, org: cur2)
    monkeypatch.setattr(
        "tortoise.cache_projection.node_from_row",
        lambda label, row: SimpleNamespace(key=row["id"], props={"name": row["name"]}),
    )

    def _raise_trunc(*args, **kwargs):
        raise LifecycleEventStreamTruncated("too many events")

    monkeypatch.setattr("tortoise.cache_projection.read_lifecycle_events", _raise_trunc)

    with pytest.raises(record_lexical.RecordTextDeclined, match="Lifecycle fold over budget"):
        record_lexical._read_hit_props("object", ["obj_1"], carried=("org_1", "g_1"), timeout_ms=500)


def test_folded_props_for_ids_uses_carrier_population_for_16224_parity(monkeypatch):
    """#16224: _folded_props_for_ids must expand carrier_population_nodes before
    real apply_event_stream_folds so an id-pinned close event targeting a
    same-named sibling does not falsely fold the requested live :Object terminal,
    and declines (None) when carrier_population_nodes overflows its bind budget.
    """
    import tortoise.cache_projection as cp

    scope = record_vector._Scope(org_id="org_1", graph_id="g_1")
    cur = _FakeCursor(
        rows=[("manual-1", "manual-1", "example/widgets-2#7", "pm:issue", None, None, {})],
        description=[(c,) for c in ("node_key", "id", "name", "object_kind", "superseded_by", "superseded_at", "props")],
    )
    conn = _FakeConn(cur)
    monkeypatch.setattr(
        record_vector,
        "_fold_prefetch_select",
        lambda table: "t.node_key, t.id, t.name, t.object_kind, t.superseded_by, t.superseded_at, t.props",
    )
    monkeypatch.setattr(
        cp,
        "node_from_row",
        lambda label, row: cp.RecordNode(
            label=label,
            key=row["id"],
            props={"id": row["id"], "name": row["name"], "status": "live"},
        ),
    )

    # Id-pinned close event targeting sibling imported-1 that shares name "example/widgets-2#7"
    close_event = cp.LifecycleEvent(
        seq=1,
        event_kind="github.issue.closed",
        object_name="example/widgets-2#7",
        target_object_id="imported-1",
    )
    monkeypatch.setattr(cp, "read_lifecycle_events", lambda *a, **kw: (close_event,))

    sibling_node = cp.RecordNode(
        label="Object",
        key="imported-1",
        props={"id": "imported-1", "name": "example/widgets-2#7", "status": "live"},
    )
    carrier_calls: list[dict] = []

    def _fake_carrier(_cur, **kwargs):
        carrier_calls.append(kwargs)
        return [*kwargs["nodes"], sibling_node]

    monkeypatch.setattr("tortoise.record_serve.carrier_population_nodes", _fake_carrier)

    props = record_vector._folded_props_for_ids(conn, cur, scope, "object", ["manual-1"])
    assert len(carrier_calls) == 1
    assert carrier_calls[0]["label"] == "Object"
    assert carrier_calls[0]["drop_vector_payloads"] is True
    assert props is not None
    assert set(props.keys()) == {"manual-1"}
    # Because imported-1 is in the carrier population, manual-1 stays live (not closed)!
    assert props["manual-1"]["status"] == "live"
    assert not props["manual-1"].get("isClosed")

    # Sanity check: without sibling in carrier population, real apply_event_stream_folds
    # WOULD falsely fold manual-1 closed — proving this test is non-vacuous!
    monkeypatch.setattr(
        "tortoise.record_serve.carrier_population_nodes",
        lambda _cur, **kwargs: list(kwargs["nodes"]),
    )
    without_sibling = record_vector._folded_props_for_ids(conn, cur, scope, "object", ["manual-1"])
    assert without_sibling is not None
    assert without_sibling["manual-1"].get("isClosed") is True

    # Overflowing carrier_population_nodes (returns None) must decline cleanly
    monkeypatch.setattr("tortoise.record_serve.carrier_population_nodes", lambda *a, **kw: None)
    assert record_vector._folded_props_for_ids(conn, cur, scope, "object", ["manual-1"]) is None


def test_folded_props_for_ids_subject_path(monkeypatch):
    scope = record_vector._Scope(org_id="org_1", graph_id="g_1")
    cur = _FakeCursor(
        rows=[("sub_1", "sub_1", "Security", "domain", None, None, {})],
        description=[(c,) for c in ("node_key", "id", "name", "subject_kind", "superseded_by", "superseded_at", "props")],
    )
    conn = _FakeConn(cur)
    monkeypatch.setattr(
        record_vector,
        "_fold_prefetch_select",
        lambda table: "t.node_key, t.id, t.name, t.subject_kind, t.superseded_by, t.superseded_at, t.props",
    )
    monkeypatch.setattr(
        "tortoise.cache_projection.node_from_row",
        lambda label, row: SimpleNamespace(key=row["id"], props={"name": row["name"], "status": "live"}),
    )
    monkeypatch.setattr("tortoise.cache_projection.read_lifecycle_events", lambda *a, **kw: [])
    monkeypatch.setattr("tortoise.cache_projection.apply_event_stream_folds", lambda nodes, events: nodes)

    props = record_vector._folded_props_for_ids(conn, cur, scope, "subject", ["sub_1"])
    assert props == {"sub_1": {"name": "Security", "status": "live"}}
    assert "FROM public.subject AS t" in cur.executed[0][0]


@pytest.mark.parametrize(
    ("entity_type", "table_fragment"),
    [
        ("point", "FROM public.point AS t"),
        ("object", "FROM public.object AS t"),
        ("event", "FROM public.event AS t"),
    ],
)
def test_score_record_dense_similarity_pk_lookup_and_clamping(
    monkeypatch, entity_type: str, table_fragment: str
):
    cur = _FakeCursor(
        rows=[
            ("id_high", 0.15),         # sim = 0.85
            ("id_low", 0.82),          # sim = 0.18
            ("id_neg", 1.40),          # sim clamped to 0.0
            ("id_nan", float("nan")),  # skipped
            ("id_inf", float("inf")),  # skipped
            ("id_unrequested", 0.05),  # filtered out
            ("id_high", 0.10),         # duplicate: max wins -> 0.90
        ]
    )
    conn = _FakeConn(cur)
    scoped_orgs: list[str] = []
    open_calls: list[tuple] = []

    def _fake_open(dsn, *, statement_timeout_ms=None):
        open_calls.append((dsn, statement_timeout_ms))
        return conn

    def _fake_scope(c, org_id):
        scoped_orgs.append(org_id)
        return cur

    monkeypatch.setattr("tortoise.record_serve.open_record", _fake_open)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", _fake_scope)

    res = record_vector.score_record_dense_similarity(
        entity_type,
        ["id_high", "id_low", "id_neg", "id_nan"],
        [0.5, 0.5],
        carried=("org_1", "g_1"),
        record_dsn="postgresql://unit-test",
        timeout_ms=1200,
    )

    assert open_calls == [("postgresql://unit-test", 500)]  # capped at 500ms
    assert scoped_orgs == ["org_1"]
    assert len(cur.executed) == 1
    sql, params = cur.executed[0]
    assert table_fragment in sql
    assert "t.node_key = ANY(%s)" in sql
    assert "t.embedding_vec IS NOT NULL" in sql
    assert params[0] == "[0.5,0.5]"
    assert params[1:3] == ("org_1", "g_1")
    assert res == {
        "id_high": pytest.approx(0.90),
        "id_low": pytest.approx(0.18),
        "id_neg": pytest.approx(0.0),
    }
    assert conn.closed is True


def test_score_record_dense_similarity_fails_open(monkeypatch):
    # Unsupported entity type / empty inputs / non-finite vectors
    assert record_vector.score_record_dense_similarity("document", ["d1"], [1.0], carried=("o", "g"), record_dsn="pg") == {}
    assert record_vector.score_record_dense_similarity("event", [], [1.0], carried=("o", "g"), record_dsn="pg") == {}
    assert record_vector.score_record_dense_similarity("event", ["e1"], [], carried=("o", "g"), record_dsn="pg") == {}
    assert record_vector.score_record_dense_similarity("event", ["e1"], [math.nan], carried=("o", "g"), record_dsn="pg") == {}

    # No DSN / no scope
    monkeypatch.setattr("tortoise.record_writer.record_dsn", lambda: None)
    assert record_vector.score_record_dense_similarity("event", ["e1"], [1.0], carried=("o", "g")) == {}
    monkeypatch.setattr(record_vector, "_resolve_scope", lambda carried=None: None)
    assert record_vector.score_record_dense_similarity("event", ["e1"], [1.0], record_dsn="pg") == {}

    # Unparseable / low / None timeout_ms falls back cleanly without raising
    seen_timeouts: list[int | None] = []
    ok_cur = _FakeCursor(rows=[("e1", 0.25)])
    ok_conn = _FakeConn(ok_cur)
    monkeypatch.setattr(
        record_vector,
        "_resolve_scope",
        lambda carried=None: record_vector._Scope(org_id="o", graph_id="g"),
    )
    monkeypatch.setattr(
        "tortoise.record_serve.open_record",
        lambda dsn, *, statement_timeout_ms=None: (seen_timeouts.append(statement_timeout_ms) or ok_conn),
    )
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, org: ok_cur)
    assert record_vector.score_record_dense_similarity("event", ["e1"], [1.0], record_dsn="pg", timeout_ms="bad") == {
        "e1": pytest.approx(0.75)
    }
    assert record_vector.score_record_dense_similarity("event", ["e1"], [1.0], record_dsn="pg", timeout_ms=1) == {
        "e1": pytest.approx(0.75)
    }
    assert record_vector.score_record_dense_similarity("event", ["e1"], [1.0], record_dsn="pg", timeout_ms=None) == {
        "e1": pytest.approx(0.75)
    }
    assert seen_timeouts == [400, 50, 400]

    # DB failure fails open cleanly without raising (and logs via LOG_NAME)
    monkeypatch.setattr(
        record_vector,
        "_resolve_scope",
        lambda carried=None: record_vector._Scope(org_id="o", graph_id="g"),
    )
    failing_cur = _FakeCursor(fail=True)
    failing_conn = _FakeConn(failing_cur)
    monkeypatch.setattr("tortoise.record_serve.open_record", lambda dsn, **kw: failing_conn)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, org: failing_cur)
    assert record_vector.score_record_dense_similarity("event", ["e1"], [1.0], record_dsn="pg") == {}
    assert failing_conn.closed is True


def test_volunteer_corroboration_floor_rejects_low_cosine_pg_backfilled_event():
    """Confirm that once Postgres dense backfill supplies scores.vector for an
    FTS-only :Event hit, volunteer's _DENSE_CORROBORATION_FLOOR (0.42) rejects
    low-cosine lexical noise and admits high-cosine matches.
    """
    from tortoise.volunteer import _entity_matches_window, _significant_tokens

    window = "can you setup a new user with tester@email.com and check workspace permissions"
    window_tokens = _significant_tokens(window)
    window_lower = window.lower()

    low_content = "The dream path was changed to stage merges for a new workspace copy"
    high_content = "Workspace user permissions setup checklist for onboarding accounts"

    low_hit = {
        "id": "ev_noise",
        "content": low_content,
        "kind": "decision",
        "match_source": "fts",
        "scores": {"fts": 0.9, "vector": 0.14},
    }
    high_hit = {
        "id": "ev_match",
        "content": high_content,
        "kind": "decision",
        "match_source": "fts",
        "scores": {"fts": 0.9, "vector": 0.72},
    }

    matched_low, *_ = _entity_matches_window(
        low_hit,
        window_tokens=window_tokens,
        entity_tokens=_significant_tokens(low_content),
        window_lower=window_lower,
        content_text=low_content,
        entity_type="event",
    )
    matched_high, *_ = _entity_matches_window(
        high_hit,
        window_tokens=window_tokens,
        entity_tokens=_significant_tokens(high_content),
        window_lower=window_lower,
        content_text=high_content,
        entity_type="event",
    )
    assert matched_low is False
    assert matched_high is True


def test_backfill_point_search_tsv_org_id_sets_rls_config(monkeypatch):
    import importlib

    mod = importlib.import_module("tools.backfill_point_search_tsv")

    class _BatchCur(_FakeCursor):
        def __init__(self):
            super().__init__(rows=[(10,)])
            self.rowcount = 5

        def fetchone(self):
            # Initial count = 10, final count = 5
            return (10,) if sum("COUNT" in s.upper() for s, _ in self.executed) <= 1 else (5,)

    cur = _BatchCur()
    conn = _FakeConn(cur)
    fake_psycopg = MagicMock()
    fake_psycopg.connect.return_value = conn
    monkeypatch.setitem(__import__("sys").modules, "psycopg", fake_psycopg)

    out = mod.run_backfill("postgresql://unit", org_id="org_abc", batch_size=10, max_batches=1, sleep_ms=0)

    assert out == {"initial_nulls": 10, "updated": 5, "batches": 1, "remaining": 5}
    set_config_calls = [
        params for sql, params in cur.executed if "set_config('app.current_org_id'" in sql
    ]
    # Initial count tx, batch update tx, and final count tx each set app.current_org_id
    assert set_config_calls == [("org_abc",), ("org_abc",), ("org_abc",)]


def test_sdk_search_backfills_missing_fts_dense_from_postgres(tmp_path, monkeypatch):
    """End-to-end sdk.search wiring (#17348): when FalkorDB has no embedding on
    an FTS-only :Event hit, sdk.search falls back to score_record_dense_similarity
    only for the missing IDs, passes carried tenant, and populates scores.vector.
    """
    from tortoise.embeddings import EmbeddingModel
    from tortoise.sdk import TortoiseSDK

    fake_model = SimpleNamespace(
        encode_query=lambda _q: [1.0, 0.0, 0.0, 0.0],
        encode=lambda _texts: [[1.0, 0.0, 0.0, 0.0] for _ in _texts],
    )
    monkeypatch.setattr(EmbeddingModel, "get", classmethod(lambda cls, *a, **kw: fake_model))

    sdk = TortoiseSDK(db_path=str(tmp_path / "pg_dense_wiring"), graph_name="pg_dense")
    sdk._record_tenant = ("org_wired", "g_wired")
    try:
        g = sdk._get_proj().g
        # Create two Events matching "zephyr": one with FalkorDB embedding, one NULL.
        g.query(
            "CREATE (:Event {eventId: 'ev_graph_emb', id: 'ev_graph_emb', "
            "name: 'zephyr graph embedded', subject: 'zephyr', eventKind: 'decision', "
            "embedding: vecf32([0.8, 0.6, 0.0, 0.0])})"
        )
        g.query(
            "CREATE (:Event {eventId: 'ev_pg_only', id: 'ev_pg_only', "
            "name: 'zephyr postgres embedded', subject: 'zephyr', eventKind: 'decision'})"
        )

        pg_calls: list[dict] = []

        def _fake_pg_dense(entity_type, ids, query_vec, *, carried=None, record_dsn=None, timeout_ms=None):
            pg_calls.append({"entity_type": entity_type, "ids": list(ids), "carried": carried})
            return {eid: 0.21 for eid in ids if eid == "ev_pg_only"}

        monkeypatch.setattr(record_vector, "score_record_dense_similarity", _fake_pg_dense)

        # Force hybrid search with empty vector leg so both events arrive as FTS-only.
        monkeypatch.setattr(
            "tortoise.search_engine.run_vector_query",
            lambda *a, **kw: [],
        )
        monkeypatch.setattr(
            "tortoise.search_engine.run_fts_query",
            lambda *a, **kw: [("ev_graph_emb", 10.0), ("ev_pg_only", 9.0)],
        )

        results = sdk._tortoise_fts_query(
            "zephyr",
            entity_type="event",
            limit=5,
            _score_fts_dense=True,
            _query_vec_cache={"zephyr": [1.0, 0.0, 0.0, 0.0]},
        )
        by_id = {r["id"]: r for r in results}
        assert "ev_graph_emb" in by_id
        assert "ev_pg_only" in by_id
        # FalkorDB scored ev_graph_emb (cosine 0.8), so Postgres backfill is called ONLY for ev_pg_only!
        assert len(pg_calls) == 1
        assert pg_calls[0]["entity_type"] == "event"
        assert pg_calls[0]["ids"] == ["ev_pg_only"]
        assert pg_calls[0]["carried"] == ("org_wired", "g_wired")
        assert by_id["ev_graph_emb"]["scores"]["vector"] == pytest.approx(0.8, abs=1e-3)
        assert by_id["ev_pg_only"]["scores"]["vector"] == pytest.approx(0.21, abs=1e-6)
    finally:
        sdk.close()

