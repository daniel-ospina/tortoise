"""#16675 & #13105 — MCP create_entity and event search latency regressions.

Behavior-level regressions for the three root causes that caused >10s 504s on
``live-v4``:

1. ``entity_type="event"`` search (dense + lexical) no longer scans
   ``public.journal_event`` via ``read_lifecycle_events`` — ``public.event``
   stores ``status``/``isClosed``/``pipelineSlot`` directly in ``props`` and
   is not in ``EVENT_STREAM_FOLDS``; ``object``/``subject`` folds narrow
   ``read_lifecycle_events`` by ``target_ids`` (and ``targets`` for Object) so
   they hit the indexed ``record_lifecycle_events_for_batch`` RPC and skip the
   call entirely on empty tables.
2. Live ``bounded=True`` DERIVED entity writes (``tortoise_create_entity``)
   bound their total write-lane wait (queue + encode) to
   ``WRITE_EMBED_ENCODE_BUDGET_S`` instead of blocking on a contended/throttled
   write lane up to ``DEFAULT_TIMEOUT_S`` (30s), while ``bounded=False``
   (Point truth vectors, #5004) and replay scopes remain unbounded.
3. ``metering.get_graph_storage_reading`` caches usable answers (measured or
   ``absent``) for 60s (#13105), invalidates on ``record_graph_storage_reading``,
   and never caches fault readings; ``_lookup_entity_ids_by_name_in_record``
   calls the targeted hardened entity-name lookup RPC (``record_object_ids_by_name``
   or ``record_subject_ids_by_name``) and never a cross-table scan.
"""
from __future__ import annotations

import contextlib
import threading
import time
from datetime import UTC, datetime, timedelta

from tests._freshness import fresh_iso
from tortoise import (
    allowance_gate,
    cache_projection,
    derived_embedding,
    embed_seam,
    embeddings,
    metering,
    monitoring,
    record_lexical,
    record_projection,
    record_serve,
    record_vector,
)

# ── 1. Event search & narrowed lifecycle folds ───────────────────────────────


def test_event_search_cages_props_without_scanning_journal_events(monkeypatch):
    """Neither dense nor lexical Event search may call ``read_lifecycle_events``."""
    scope = record_vector._Scope(org_id="org-1", graph_id="g-1")

    def _forbid_journal(*args, **kwargs):
        raise AssertionError("Event search must never scan public.journal_event")

    monkeypatch.setattr(cache_projection, "read_lifecycle_events", _forbid_journal)
    monkeypatch.setattr(record_vector, "_folded_terminal_keys", _forbid_journal)

    # Dense leg: cages status + position directly in SQL, drops both on () opt-in.
    executed_vec: list[tuple[str, tuple]] = []

    class _VecCursor:
        def execute(self, sql, params=None):
            executed_vec.append((sql, tuple(params or ())))

        def fetchall(self):
            return [("ev-live-1", 0.12, "2026-12-17T00:00:00Z")]

        def fetchone(self):
            return (1,)

        def close(self):
            pass

    class _VecConn:
        def cursor(self):
            return _VecCursor()

        def close(self):
            pass

    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: _VecConn())
    monkeypatch.setattr(record_projection, "scope_connection",
                        lambda conn, org_id: conn.cursor())

    hits = record_vector.vector_search(
        scope, "event", [0.1, 0.2], limit=5, record_dsn="postgresql://test")
    assert [h[0] for h in hits] == ["ev-live-1"]
    knn_sqls = [sql for sql, _ in executed_vec if "FROM public.event" in sql]
    assert knn_sqls, executed_vec
    assert "t.props->>'status'" in knn_sqls[0]
    assert "isClosed" in knn_sqls[0] and "pipelineSlot" in knn_sqls[0]

    executed_vec.clear()
    record_vector.vector_search(
        scope, "event", [0.1, 0.2], limit=5,
        excluded_statuses=(), record_dsn="postgresql://test")
    opt_in_sqls = [sql for sql, _ in executed_vec if "FROM public.event" in sql]
    assert opt_in_sqls
    assert "t.props->>'status'" not in opt_in_sqls[0]
    assert "isClosed" not in opt_in_sqls[0]

    # Lexical leg: runs `record_lexical_search_event` first and checks terminal
    # status/position ONLY for returned candidate PKs (`t.node_key = ANY(%s)`);
    # skips the props check completely on `excluded_statuses=()`.
    executed_lex: list[tuple[str, tuple]] = []

    class _LexCursor:
        description = (("key",), ("score",), ("_node_key",))

        def __init__(self):
            self._rows = []

        def execute(self, sql, params=None):
            executed_lex.append((sql, tuple(params or ())))
            if "FROM public.event AS t" in sql:
                self._rows = [("ev-deprecated", "ev-deprecated"), ("ev-closed", "ev-closed")]
            elif "record_lexical_search_event" in sql:
                self._rows = [
                    ("ev-deprecated", 0.95, "ev-deprecated"),
                    ("ev-live-1", 0.9, "ev-live-1"),
                    ("ev-closed", 0.8, "ev-closed"),
                ]
            else:
                self._rows = []

        def fetchall(self):
            return list(self._rows)

        def close(self):
            pass

    class _LexConn:
        def cursor(self):
            return _LexCursor()

        def close(self):
            pass

    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: _LexConn())
    lex_hits = record_lexical.text_search(
        scope, "event", "release", limit=5, record_dsn="postgresql://test")
    assert [h[0] for h in lex_hits] == ["ev-live-1"]
    rpc_calls = [p for sql, p in executed_lex if "record_lexical_search_event" in sql]
    assert len(rpc_calls) == 1
    props_checks = [(sql, p) for sql, p in executed_lex if "FROM public.event AS t" in sql]
    assert len(props_checks) == 1
    assert "t.node_key = ANY(%s)" in props_checks[0][0]
    assert set(props_checks[0][1][2]) == {"ev-deprecated", "ev-live-1", "ev-closed"}

    executed_lex.clear()
    record_lexical.text_search(
        scope, "event", "release", limit=5,
        excluded_statuses=(), record_dsn="postgresql://test")
    assert not any("FROM public.event AS t" in sql for sql, _ in executed_lex)
    rpc_opt_in = [p for sql, p in executed_lex if "record_lexical_search_event" in sql]
    assert rpc_opt_in and rpc_opt_in[0][4] is None


def test_folded_terminal_keys_narrows_lifecycle_read_and_skips_when_empty(monkeypatch):
    """Subject/Object folds narrow ``read_lifecycle_events`` and skip on 0 rows."""
    scope = record_vector._Scope(org_id="org-1", graph_id="g-1")
    calls: list[dict] = []

    class _Node:
        def __init__(self, label, row):
            self.label = label
            self.key = row["id"]
            self.props = {k: v for k, v in row.items()
                          if k not in ("id", "has_embedding_vec")}

    class _NoopCursor:
        def execute(self, sql, params=None):
            pass

    def _spy_lifecycle(conn, **kwargs):
        calls.append(kwargs)
        return ()

    monkeypatch.setattr(cache_projection, "node_from_row", _Node)
    monkeypatch.setattr(cache_projection, "read_lifecycle_events", _spy_lifecycle)

    # 1. Empty table -> 0 lifecycle reads.
    monkeypatch.setattr(record_vector, "_rows_as_dicts", lambda cur: [])
    assert record_vector._folded_terminal_keys(
        object(), _NoopCursor(), scope, "subject", None) == ([], 0)
    assert calls == []

    # 2. Subject -> narrowed by target_ids only (no Object connector name arm).
    monkeypatch.setattr(
        record_vector, "_rows_as_dicts",
        lambda cur: [
            {"id": "sub-1", "name": "Alice", "has_embedding_vec": True},
            {"id": "sub-2", "name": "Bob", "has_embedding_vec": False},
        ],
    )
    keys, avail = record_vector._folded_terminal_keys(
        object(), _NoopCursor(), scope, "subject", None)
    assert (keys, avail) == ([], 1)
    assert len(calls) == 1
    assert calls[0]["target_ids"] == ["sub-1", "sub-2"]
    assert calls[0]["targets"] is None

    # 3. Object -> narrowed by BOTH target_ids AND display names.
    calls.clear()
    monkeypatch.setattr(
        record_vector, "_rows_as_dicts",
        lambda cur: [
            {"id": "obj-1", "name": "Acme", "has_embedding_vec": True},
        ],
    )
    record_vector._folded_terminal_keys(
        object(), _NoopCursor(), scope, "object", None)
    assert len(calls) == 1
    assert calls[0]["target_ids"] == ["obj-1"]
    assert calls[0]["targets"] == ["Acme"]


# ── 2. Bounded write-lane embedding on live DERIVED writes ───────────────────


def test_bounded_derived_write_declines_cleanly_under_write_lane_contention(
    monkeypatch,
):
    """Live ``bounded=True`` writes decline within budget; unbounded/replay wait."""
    release_slow = threading.Event()
    started_slow = threading.Event()
    encode_calls: list[list[str]] = []

    class _SlowBacking:
        name = "inprocess"

        def encode(self, texts, *, timeout_s):
            encode_calls.append(list(texts))
            started_slow.set()
            release_slow.wait(timeout=2.0)
            return [[0.25] * 4 for _ in texts]

        def describe(self):
            return {"backing": "inprocess", "ready": True}

        def close(self):
            pass

    monkeypatch.setattr(embeddings, "WRITE_EMBED_ENCODE_BUDGET_S", 0.08)
    monkeypatch.setattr(embeddings.EmbeddingModel, "await_write_ready_reason",
                        classmethod(lambda cls, budget: None))
    monkeypatch.setattr(embeddings.EmbeddingModel, "get",
                        classmethod(lambda cls: object()))

    before = monitoring.derived_embed_decline_counts()
    try:
        embed_seam.install_backing(_SlowBacking())
        t0 = time.monotonic()
        with derived_embedding.write_scope("test-create-entity"):
            # Leg 1 (`record_derivation`): blocks at most ~0.08s, not 2.0s.
            vec_rec = derived_embedding.encode(
                "slow contended entity",
                None,
                bounded=True,
                bounded_scope=embeddings.BOUNDED_SCOPE_RECORD_DERIVATION,
            )
            t_after_leg1 = time.monotonic()
            # Leg 2 (`graph_fold`) for the SAME text inside the same scope:
            # declines in ~0ms without queueing a second ONNX encode!
            vec_graph = derived_embedding.encode(
                "slow contended entity",
                4,
                bounded=True,
                bounded_scope=embeddings.BOUNDED_SCOPE_GRAPH_FOLD,
            )
            t_after_leg2 = time.monotonic()

        assert vec_rec is None
        assert vec_graph is None
        assert started_slow.is_set()
        assert (t_after_leg1 - t0) < 0.8
        assert (t_after_leg2 - t_after_leg1) < 0.05
        assert len(encode_calls) == 1, (
            f"second leg in same write_scope queued a duplicate encode: {encode_calls}"
        )

        after = monitoring.derived_embed_decline_counts()
        rec_key = f"{embeddings.BOUNDED_SCOPE_RECORD_DERIVATION}:encode_budget_expired"
        graph_key = f"{embeddings.BOUNDED_SCOPE_GRAPH_FOLD}:encode_budget_expired"
        assert after.get(rec_key, 0) - before.get(rec_key, 0) == 1
        assert after.get(graph_key, 0) - before.get(graph_key, 0) == 1

        # Release the slow backing and verify unbounded (#5004) + replay
        # callers STILL obtain their vectors even if an encode exceeds the
        # bounded write budget.
        release_slow.set()
        vec_unbounded = embeddings.encode_for_row(
            "record truth point", 4, bounded=False)
        assert vec_unbounded == [0.25] * 4

        monkeypatch.setattr(embeddings, "_in_replay_scope", lambda: True)
        vec_replay = embeddings.encode_for_row(
            "replayed entity", 4, bounded=True)
        assert vec_replay == [0.25] * 4
    finally:
        release_slow.set()
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


# ── 3. #13105 graph_storage gauge 60s TTL memo ───────────────────────────────


def test_graph_storage_reading_ttl_memo_caches_invalidates_and_never_caches_faults(
    monkeypatch,
):
    """60s TTL memo on ``get_graph_storage_reading`` (#13105)."""
    import tortoise.supabase_control as sc
    from tests.fake_control_plane import FakeControlPlane

    fake = FakeControlPlane()
    # The cached view is evicted once `now()` reaches the period end
    # (`_graph_storage_cache_get`), so the window must bracket the clock: a
    # fixed end quietly expired on its own calendar date and redded the memo
    # assertions with no code change (#9127, #17983).
    clock = datetime.now(UTC)
    fixed = metering.MeteringPeriod(
        start=clock - timedelta(days=15),
        end=clock + timedelta(days=15),
    )
    now_mono = [1000.0]

    monkeypatch.setattr(metering, "_supabase_mode", lambda: True)
    monkeypatch.setattr(metering, "_current_period", lambda org_id: fixed)
    monkeypatch.setattr(metering, "_require_period", lambda org_id, what: fixed)
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    monkeypatch.setattr(metering.time, "monotonic", lambda: now_mono[0])

    read_calls = 0
    real_get = sc.metering_get_graph_storage

    def _counting_get(cp, org_id, period_start):
        nonlocal read_calls
        read_calls += 1
        return real_get(cp, org_id, period_start)

    monkeypatch.setattr(sc, "metering_get_graph_storage", _counting_get)
    allowance_gate.reset_signal_state_for_tests()

    # 1. Absent reading cached within 60s TTL (returned as a fresh copy).
    r1 = metering.get_graph_storage_reading("org-memo")
    assert r1["unmeasured_reason"] == "absent"
    r1["graph_storage_mb"] = 999.0  # mutating caller copy must not poison cache
    r2 = metering.get_graph_storage_reading("org-memo")
    assert r2["graph_storage_mb"] == 0.0
    assert read_calls == 1

    # 2. Recording a fresh gauge reading invalidates cache immediately.
    metering.record_graph_storage_reading(
        "org-memo", total_mb=42.5, samples=100,
        measured_at=fresh_iso())
    r3 = metering.get_graph_storage_reading("org-memo")
    assert r3["measured"] is True and r3["graph_storage_mb"] == 42.5
    assert read_calls == 2

    # 3. Cached hit within 60s, refresh after 60s expiry.
    now_mono[0] += 59.0
    assert metering.get_graph_storage_reading("org-memo")["graph_storage_mb"] == 42.5
    assert read_calls == 2
    now_mono[0] += 2.0
    assert metering.get_graph_storage_reading("org-memo")["graph_storage_mb"] == 42.5
    assert read_calls == 3

    # 4. Fault readings (`read_error`) are NEVER cached — immediate recovery.
    metering.reset_graph_storage_reading_cache("org-memo")

    def _boom(cp, org_id, period_start):
        nonlocal read_calls
        read_calls += 1
        raise RuntimeError("transient outage")

    monkeypatch.setattr(sc, "metering_get_graph_storage", _boom)
    err = metering.get_graph_storage_reading("org-memo")
    assert err["unmeasured_reason"] == "read_error"
    assert read_calls == 4

    monkeypatch.setattr(sc, "metering_get_graph_storage", _counting_get)
    recovered = metering.get_graph_storage_reading("org-memo")
    assert recovered["measured"] is True and recovered["graph_storage_mb"] == 42.5
    assert read_calls == 5


# ── 4. Single-table record name lookup & Object canonical_name column ────────


def test_lookup_entity_ids_by_name_in_record_targets_single_table():
    """``_lookup_entity_ids_by_name_in_record`` queries only the requested table."""
    from tortoise.sdk import TortoiseSDK

    executed: list[tuple[str, tuple]] = []

    class _FakeCur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            executed.append((sql, tuple(params or ())))

        def fetchall(self):
            return [
                ("obj-live", "Acme Corp", {}),
                ("obj-dead", "Acme Corp", {"status": "archived"}),
            ]

    scoped_orgs: list[str] = []
    cur = _FakeCur()

    @contextlib.contextmanager
    def _fake_scoped(org_id):
        scoped_orgs.append(org_id)
        yield object(), cur

    sdk = object.__new__(TortoiseSDK)
    sdk._pg_record_scope = lambda: ("org-1", "g-1")
    sdk._scoped_pg_record = _fake_scoped

    obj_ids = sdk._lookup_entity_ids_by_name_in_record("Object", "Acme Corp")
    assert obj_ids == ["obj-live"]
    assert scoped_orgs == ["org-1"]
    obj_selects = [(s, p) for s, p in executed if s.startswith("SELECT ")]
    assert len(obj_selects) == 1
    obj_sql, obj_params = obj_selects[0]
    assert "FROM public.record_object_ids_by_name(" in obj_sql
    assert "public.subject" not in obj_sql
    assert "UNION ALL" not in obj_sql
    assert "org-1" not in obj_params

    executed.clear()
    scoped_orgs.clear()
    sdk._lookup_entity_ids_by_name_in_record("Subject", "Alice")
    assert scoped_orgs == ["org-1"]
    sub_selects = [(s, p) for s, p in executed if s.startswith("SELECT ")]
    assert len(sub_selects) == 1
    sub_sql, sub_params = sub_selects[0]
    assert "FROM public.record_subject_ids_by_name(" in sub_sql
    assert "public.object" not in sub_sql
    assert "UNION ALL" not in sub_sql
    assert "org-1" not in sub_params
