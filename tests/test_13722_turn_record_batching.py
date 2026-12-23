"""#13722 — a capture's turn carrier is one batched record write, not 3N round trips.

The pre-fix `_turn_row_statements` emitted an identity, a point upsert and a
CONTAINS relation per turn, so a 500-turn capture executed 1,501 SQL statements
inside the ACK-critical record phase and produced the `/v1/sessions` 10 s
wait-bound breaches and `record_write` tail at production DB latency.
"""
from __future__ import annotations

from tests.test_record_writer_seam import FakeConnection
from tortoise import monitoring
from tortoise import record_projection as rp
from tortoise import record_writer as rw

_ORG = "org-13722-batch"
_GRAPH = "graph-13722-batch"
_SESSION = "sess-13722-batch"


def _carrier(count: int) -> dict:
    return {
        "type": rp.TURNS_RECORD_TYPE,
        "id": "ev-carrier",
        "sessionId": _SESSION,
        "contains_session": _SESSION,
        "turns": [
            {
                "id": f"{_SESSION}_t{i}",
                "content": f"turn {i}",
                "pointKind": "event",
                "speaker": "user",
                "is_episodic": True,
                "status": "draft",
                "createdAt": "2026-10-25T00:00:00Z",
                "embedding": None,
            }
            for i in range(count)
        ],
    }


def test_a_200_turn_carrier_replays_in_bounded_round_trips():
    carrier = _carrier(200)
    conn = FakeConnection()
    report = rp.replay(
        [carrier], conn, org_id=_ORG, graph_id=_GRAPH, position=True)

    # Pre-fix: 600 plan statements plus prologue/journal. Post-fix: a bounded
    # number of batched statements regardless of turn count.
    assert report.statements <= 10, report.statements
    assert len(conn.executed) <= 15, len(conn.executed)

    point_inserts = [s for s in rp.replay_plan(
        [carrier], org_id=_ORG, graph_id=_GRAPH)
        if s.sql.startswith("INSERT INTO public.point")]
    relation_inserts = [s for s in rp.replay_plan(
        [carrier], org_id=_ORG, graph_id=_GRAPH)
        if s.sql.startswith("INSERT INTO public.relation")]
    assert point_inserts and relation_inserts
    assert [_row_count(s) for s in point_inserts] == [100, 100], (
        [_row_count(s) for s in point_inserts])
    assert len(relation_inserts) == 2
    assert f"{_SESSION}_t0" in point_inserts[0].params
    assert f"{_SESSION}_t99" in point_inserts[0].params
    assert f"{_SESSION}_t100" not in point_inserts[0].params
    assert f"{_SESSION}_t100" in point_inserts[1].params
    assert f"{_SESSION}_t199" in point_inserts[1].params

    point_params = " ".join(
        str(p) for st in point_inserts for p in st.params)
    relation_params = " ".join(
        str(p) for st in relation_inserts for p in st.params)
    for i in range(200):
        turn_id = f"{_SESSION}_t{i}"
        assert turn_id in point_params, f"turn {turn_id} missing from row batch"
        assert turn_id in relation_params, (
            f"turn {turn_id} missing from CONTAINS batch")


def test_turn_batch_preserves_optional_column_semantics():
    carrier = _carrier(2)
    # The second turn omits the unattestable pair; that omission must stay an
    # omitted column (preserving any stored value), never a NULL overwrite.
    carrier["turns"][1].pop("status")
    carrier["turns"][1].pop("createdAt")
    point_inserts = [s for s in rp.replay_plan(
        [carrier], org_id=_ORG, graph_id=_GRAPH)
        if s.sql.startswith("INSERT INTO public.point")]
    assert len(point_inserts) == 2, [s.sql for s in point_inserts]

    without = next(s for s in point_inserts if f"{_SESSION}_t1" in str(s.params))
    with_attested = next(
        s for s in point_inserts if f"{_SESSION}_t0" in str(s.params))
    cols_without = without.sql.split(" VALUES ")[0]
    cols_with = with_attested.sql.split(" VALUES ")[0]
    assert "status" in cols_with and "created_at" in cols_with
    assert "status" not in cols_without and "created_at" not in cols_without


def test_duplicate_turn_ids_use_per_turn_last_write_wins():
    carrier = _carrier(2)
    dup_id = carrier["turns"][0]["id"]
    carrier["turns"][1]["id"] = dup_id
    # Same column shape on both rows: otherwise shape-grouping alone splits
    # them into two statements and this test cannot see the duplicate guard.
    carrier["turns"][0]["content"] = "first"
    carrier["turns"][1]["content"] = "second"
    statements = rp.mutations_for(
        carrier, org_id=_ORG, graph_id=_GRAPH)
    point_inserts = [s for s in statements
                     if s.sql.startswith("INSERT INTO public.point")]
    # Duplicate ids cannot share one ON CONFLICT DO UPDATE statement; the
    # fallback emits the original per-turn upsert in order (last write wins).
    assert len(point_inserts) == 2, [s.sql[:60] for s in statements]
    assert point_inserts[0].sql.count("), (") == 0
    assert point_inserts[1].sql.count("), (") == 0
    assert "first" in str(point_inserts[0].params)
    assert "second" in str(point_inserts[1].params)


def test_record_write_publishes_substage_latency():
    conn = FakeConnection()
    writer = rw.RecordWriter(
        dsn="postgresql://u:p@127.0.0.1:5432/db", connect=lambda _dsn: conn)
    record = {
        "type": "PointAdded", "id": "p-13722-timing",
        "point": {"id": "p-13722-timing", "content": "x",
                  "pointKind": "statement"},
    }
    result = writer.write(
        [record], org_id=_ORG, graph_id=_GRAPH, position=False)
    assert result.applied is True, result
    stages = monitoring.write_stage_latency_snapshot()
    for stage in ("record_derive", "record_connect", "record_replay"):
        assert stage in stages, (stage, sorted(stages))


def _row_count(statement: rp.Statement) -> int:
    return statement.sql.count("), (") + 1


def test_embedded_turns_cap_point_batch_size_for_hnsw_budget():
    carrier = _carrier(100)
    for turn in carrier["turns"]:
        turn["embedding"] = [0.1, 0.2]
    statements = rp.replay_plan([carrier], org_id=_ORG, graph_id=_GRAPH)
    point_inserts = [s for s in statements
                     if s.sql.startswith("INSERT INTO public.point")]
    relation_inserts = [s for s in statements
                        if s.sql.startswith("INSERT INTO public.relation")]
    assert len(point_inserts) == 7, [s.sql[:60] for s in point_inserts]
    assert all(_row_count(s) <= rp._TURN_POINT_EMBEDDED_BATCH_SIZE
               for s in point_inserts)
    assert len(relation_inserts) == 1
    point_params = " ".join(str(p) for st in point_inserts for p in st.params)
    for i in range(100):
        assert f"{_SESSION}_t{i}" in point_params


def test_large_content_turns_cap_point_batch_by_text_budget():
    for embedding in (None, [0.1, 0.2]):
        carrier = _carrier(20)
        for turn in carrier["turns"]:
            turn["content"] = "x" * 5000
            turn["embedding"] = embedding
        statements = rp.replay_plan([carrier], org_id=_ORG, graph_id=_GRAPH)
        point_inserts = [s for s in statements
                         if s.sql.startswith("INSERT INTO public.point")]
        assert all(_row_count(s) <= 6 for s in point_inserts), (
            embedding, [_row_count(s) for s in point_inserts])
        assert sum(_row_count(s) for s in point_inserts) == 20
        point_params = " ".join(str(p) for st in point_inserts for p in st.params)
        for i in range(20):
            assert f"{_SESSION}_t{i}" in point_params

    # Every text surface indexed by point_text_fts_15708 enforces the budget.
    for field in ("content", "search_keys", "quote", "_aliasText"):
        carrier = _carrier(20)
        for turn in carrier["turns"]:
            turn["content"] = "ok"
            turn[field] = "z" * 5000
        statements = rp.replay_plan([carrier], org_id=_ORG, graph_id=_GRAPH)
        point_inserts = [s for s in statements
                         if s.sql.startswith("INSERT INTO public.point")]
        assert all(_row_count(s) <= 6 for s in point_inserts), (
            field, [_row_count(s) for s in point_inserts])
        assert sum(_row_count(s) for s in point_inserts) == 20
        seen_ids = [
            f"{_SESSION}_t{i}"
            for i in range(20)
            if any(f"{_SESSION}_t{i}" in st.params for st in point_inserts)
        ]
        assert len(seen_ids) == 20, field
        # Verify row order is preserved across chunks.
        chunk_positions = [
            next(idx for idx, st in enumerate(point_inserts)
                 if f"{_SESSION}_t{i}" in st.params)
            for i in range(20)
        ]
        assert chunk_positions == sorted(chunk_positions), (field, chunk_positions)

    # A single oversized turn still emits alone without looping or dropping.
    oversized = _carrier(1)
    oversized["turns"][0]["content"] = "y" * 50_000
    statements = rp.replay_plan([oversized], org_id=_ORG, graph_id=_GRAPH)
    point_inserts = [s for s in statements
                     if s.sql.startswith("INSERT INTO public.point")]
    assert len(point_inserts) == 1
    assert _row_count(point_inserts[0]) == 1
    assert f"{_SESSION}_t0" in str(point_inserts[0].params)


def test_mixed_vectorless_and_embedded_turns_never_exceed_embedded_cap():
    # Vectorless-first: 30 vectorless followed by 20 embedded turns.
    carrier = _carrier(50)
    for i, turn in enumerate(carrier["turns"]):
        turn["embedding"] = None if i < 30 else [0.1, 0.2]
    statements = rp.replay_plan([carrier], org_id=_ORG, graph_id=_GRAPH)
    point_inserts = [s for s in statements
                     if s.sql.startswith("INSERT INTO public.point")]
    assert sum(_row_count(s) for s in point_inserts) == 50
    for stmt in point_inserts:
        if any(p == [0.1, 0.2] or p == "[0.1, 0.2]" for p in stmt.params):
            assert _row_count(stmt) <= rp._TURN_POINT_EMBEDDED_BATCH_SIZE, (
                _row_count(stmt), stmt.sql[:80])
    point_params = " ".join(str(p) for st in point_inserts for p in st.params)
    for i in range(50):
        assert f"{_SESSION}_t{i}" in point_params

    # Embedded-first: 5 embedded followed by 30 vectorless turns must still cap
    # the statement carrying embedded rows (catches checking only `has_emb`).
    rev_carrier = _carrier(35)
    for i, turn in enumerate(rev_carrier["turns"]):
        turn["embedding"] = [0.1, 0.2] if i < 5 else None
    rev_statements = rp.replay_plan([rev_carrier], org_id=_ORG, graph_id=_GRAPH)
    rev_point_inserts = [s for s in rev_statements
                         if s.sql.startswith("INSERT INTO public.point")]
    assert sum(_row_count(s) for s in rev_point_inserts) == 35
    for stmt in rev_point_inserts:
        if any(p == [0.1, 0.2] or p == "[0.1, 0.2]" for p in stmt.params):
            assert _row_count(stmt) <= rp._TURN_POINT_EMBEDDED_BATCH_SIZE, (
                _row_count(stmt), stmt.sql[:80])

    # Whitespace-formatted empty JSON array is treated as vectorless.
    ws_empty = _carrier(40)
    for turn in ws_empty["turns"]:
        turn["embedding"] = "[ ]"
    ws_statements = rp.replay_plan([ws_empty], org_id=_ORG, graph_id=_GRAPH)
    ws_point_inserts = [s for s in ws_statements
                        if s.sql.startswith("INSERT INTO public.point")]
    assert len(ws_point_inserts) == 1
    assert _row_count(ws_point_inserts[0]) == 40
