"""#13722 — a capture's turn carrier is one batched record write, not 3N round trips.

The pre-fix `_turn_row_statements` emitted an identity, a point upsert and a
CONTAINS relation per turn, so a 500-turn capture executed 1,501 SQL statements
inside the ACK-critical record phase and produced the `/v1/sessions` 10 s
wait-bound breaches and `record_write` tail at production DB latency.
"""
from __future__ import annotations

from tests.test_record_writer_seam import FakeConnection
from tortoise import record_projection as rp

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
    assert len(point_inserts) <= 2 and len(relation_inserts) <= 2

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
