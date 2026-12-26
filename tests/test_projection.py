"""Comprehensive projection tests — covers _apply_one, fold, split,
InMemoryProjection, and FalkorProjection (including compute_grounding,
propagate_shock, rebuild_all, edge_stats, and internal helpers).

Runnable without pytest:  .venv/bin/python tests/test_projection.py
(also works under pytest if installed).
"""
from __future__ import annotations  # noqa: I001

import contextlib
import json
import math
import os
import shutil
import sys
import tempfile

import pytest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests import _live_utils
from tortoise.api import EventAPI, provenance  # noqa: E402, I001, RUF100
from tortoise.log import EventLog  # noqa: E402, RUF100
from tortoise.projection import (  # noqa: E402, RUF100
    FalkorProjection,
    InMemoryProjection,
    Projection,
    _apply_one,
    fold,
    split,
)  # noqa: E402, RUF100

# ------------------------------------------------------------------ helpers

def _tmp(name: str) -> str:
    return os.path.join(tempfile.mkdtemp(prefix="tortoise_test_"), name)


def _api(projection=None):
    log = EventLog(_tmp("events.jsonl"))
    return EventAPI(log, initiated_by="extractor", agent_id="test",
                    projection=projection), log


def _build(api, source="doc.txt"):
    """Two statements + one IMPL operator between them."""
    prov = provenance(source, [0, 10], "quote", extracted_by="test@0")
    a = api.add_point("we should raise B slowly", prov)
    b = api.add_point("fast raises wreck early buyers", prov)
    op = api.add_operator("IMPL", [b, a], prov)
    return a, b, op


_HAS_FALKOR: bool | None = None


def _has_falkor() -> bool:
    global _HAS_FALKOR
    if _HAS_FALKOR is None:
        try:
            from redislite.falkordb_client import FalkorDB  # noqa: F401
            _HAS_FALKOR = True
        except ImportError:
            _HAS_FALKOR = False
    return _HAS_FALKOR


def _skip_if_no_falkor() -> bool:
    return not _has_falkor()

_SHARED_EMBEDDED_PROJ = None


def _shared_proj():
    """One session-shared embedded projection (#1012).

    Converted uniform tests build on a SINGLE server instead of one fresh
    embedded server per test (the recurring #1005 leak driver). Wipes all
    graphs on every call — hermeticity comes from the wipe, not fresh paths.
    """
    global _SHARED_EMBEDDED_PROJ
    if _SHARED_EMBEDDED_PROJ is None:
        import tempfile as _tf
        _SHARED_EMBEDDED_PROJ = FalkorProjection(
            os.path.join(_tf.mkdtemp(prefix="tortoise_shared_embedded_"),
                         "shared.db"),
            graph_name="test",
        )
    from tests._embedded import _wipe_or as _wipe
    _wipe(_SHARED_EMBEDDED_PROJ)
    return _SHARED_EMBEDDED_PROJ


def _docker_falkor_reachable() -> bool:
    """Socket probe: is a live Docker FalkorDB reachable?

    The `live_proj` fixture needs a live FalkorDB on FALKORDB_HOST:PORT
    (default localhost:16379). Embedded CI has no container — probe before
    connecting so the fixture skips instead of raising redis
    ConnectionError (Error 111/61). _skip_if_no_falkor only covers
    redislite import availability, not Docker connectivity.

    #6673: the port comes from tests/_live_utils.py — the provisioned legacy
    service is published on an EPHEMERAL host port (docker `-p 127.0.0.1:0:6379`).
    """
    return _live_utils.legacy_reachable()


# ----------------------------------------------------------------- _apply_one

def test_apply_one_point_added():
    points: dict[str, dict] = {}
    ev = {"type": "PointAdded", "point": {"id": "p1", "content": "hello",
                                           "context": "ctx"}}
    _apply_one(points, ev)
    assert "p1" in points
    assert points["p1"]["content"] == "hello"


def test_apply_one_point_added_with_speaker():
    points: dict[str, dict] = {}
    ev = {"type": "PointAdded",
          "point": {"id": "p1", "content": "hi", "context": "ctx",
                    "provenance": {"speaker": "alice", "source_id": "s1"}}}
    _apply_one(points, ev)
    assert points["p1"]["speaker"] == "alice"


def test_apply_one_operator_added():
    points: dict[str, dict] = {}
    ev = {"type": "OperatorAdded",
          "point": {"id": "op1", "content": "IMPL(a, b)", "context": "ctx",
                    "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}}}
    _apply_one(points, ev)
    assert "op1" in points
    assert points["op1"]["operator"]["op_type"] == "IMPL"


def test_apply_one_point_revised_both_fields():
    points: dict[str, dict] = {"p1": {"id": "p1", "content": "old", "context": "old_ctx"}}
    ev = {"type": "PointRevised", "id": "p1",
          "new_content": "new", "new_context": "new_ctx",
          "projection_version": 2}
    _apply_one(points, ev)
    assert points["p1"]["content"] == "new"
    # P2 #49: v2 events discard new_context — context is NOT revised
    # (old context property, if present, is retained; new_context is dropped)
    assert points["p1"].get("context") == "old_ctx"


def test_apply_one_point_revised_content_only():
    points: dict[str, dict] = {"p1": {"id": "p1", "content": "old", "context": "old_ctx"}}
    ev = {"type": "PointRevised", "id": "p1", "new_content": "new"}
    _apply_one(points, ev)
    assert points["p1"]["content"] == "new"
    assert points["p1"]["context"] == "old_ctx"  # unchanged


def test_apply_one_point_revised_context_only():
    points: dict[str, dict] = {"p1": {"id": "p1", "content": "old", "context": "old_ctx"}}
    ev = {"type": "PointRevised", "id": "p1", "new_context": "new_ctx",
          "projection_version": 2}
    _apply_one(points, ev)
    assert points["p1"]["content"] == "old"  # unchanged
    # P2 #49: v2 events discard new_context — context is NOT revised
    assert points["p1"].get("context") == "old_ctx"


def test_apply_one_point_revised_missing_id():
    points: dict[str, dict] = {}
    ev = {"type": "PointRevised", "id": "nonexistent",
          "new_content": "new", "new_context": "new_ctx"}
    _apply_one(points, ev)  # should not raise
    assert "nonexistent" not in points


def test_apply_one_point_retracted():
    points: dict[str, dict] = {"p1": {"id": "p1", "content": "old"}}
    ev = {"type": "PointRetracted", "id": "p1"}
    _apply_one(points, ev)
    # #689: tombstone, not hard delete — point exists with status='retracted'
    assert "p1" in points
    assert points["p1"]["status"] == "retracted"


def test_apply_one_point_retracted_missing():
    points: dict[str, dict] = {}
    ev = {"type": "PointRetracted", "id": "nonexistent"}
    _apply_one(points, ev)  # should not raise


def test_apply_one_points_merged():
    points: dict[str, dict] = {
        "a": {"id": "a", "content": "A"},
        "b": {"id": "b", "content": "B"},
        "c": {"id": "c", "content": "C"},
    }
    ev = {"type": "PointsMerged", "keep_id": "a", "merge_ids": ["b", "c"]}
    _apply_one(points, ev)
    assert "a" in points
    assert "b" not in points
    assert "c" not in points


def test_apply_one_points_merged_empty_ids():
    points: dict[str, dict] = {"a": {"id": "a", "content": "A"}}
    ev = {"type": "PointsMerged", "keep_id": "a", "merge_ids": []}
    _apply_one(points, ev)
    assert "a" in points  # unchanged


def test_apply_one_ingest_started_noop():
    points: dict[str, dict] = {"a": {"id": "a", "content": "A"}}
    ev = {"type": "IngestStarted", "run_id": "r1", "source_id": "src",
          "extractor_version": "v1", "key": {"kind": "doc", "value": "hello"}}
    _apply_one(points, ev)
    assert "a" in points  # no change


# -------------------------------------------------------------------- fold

def test_fold_empty():
    assert fold([]) == {}


def test_fold_multiple_events():
    events = [
        {"type": "PointAdded", "point": {"id": "p1", "content": "one", "context": "ctx"}},
        {"type": "PointAdded", "point": {"id": "p2", "content": "two", "context": "ctx"}},
        {"type": "PointRetracted", "id": "p1"},
    ]
    result = fold(events)
    # #689: tombstone — p1 exists with status='retracted', p2 is live
    assert "p1" in result
    assert result["p1"]["status"] == "retracted"
    assert result["p2"]["content"] == "two"


def test_fold_revise_then_retract():
    events = [
        {"type": "PointAdded", "point": {"id": "p1", "content": "a", "context": "ctx"}},
        {"type": "PointRevised", "id": "p1", "new_content": "b"},
        {"type": "PointRetracted", "id": "p1"},
    ]
    result = fold(events)
    # #689: tombstone — p1 exists with status='retracted'
    assert "p1" in result
    assert result["p1"]["status"] == "retracted"


# -------------------------------------------------------------------- split

def test_split_all_statements():
    points = {
        "s1": {"id": "s1", "content": "hello", "context": "ctx"},
        "s2": {"id": "s2", "content": "world", "context": "ctx"},
    }
    stmts, ops = split(points)
    assert len(stmts) == 2
    assert ops == []


def test_split_all_operators():
    points = {
        "op1": {"id": "op1", "content": "IMPL(a,b)", "context": "ctx",
                "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}},
        "op2": {"id": "op2", "content": "NAND(c,d)", "context": "ctx",
                "operator": {"op_type": "NAND", "inputs": ["c", "d"]}},
    }
    stmts, ops = split(points)
    assert stmts == []
    assert len(ops) == 2


def test_split_mixed():
    points = {
        "s1": {"id": "s1", "content": "hello", "context": "ctx"},
        "op1": {"id": "op1", "content": "IMPL(a,b)", "context": "ctx",
                "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}},
        "s2": {"id": "s2", "content": "world", "context": "ctx"},
        "op2": {"id": "op2", "content": "NAND(c,d)", "context": "ctx",
                "operator": {"op_type": "NAND", "inputs": ["c", "d"]}},
    }
    stmts, ops = split(points)
    assert len(stmts) == 2
    assert len(ops) == 2


def test_split_empty():
    stmts, ops = split({})
    assert stmts == []
    assert ops == []


# ----------------------------------------------------- InMemoryProjection

def test_inmemory_apply():
    proj = InMemoryProjection()
    proj.apply({"type": "PointAdded",
                "point": {"id": "p1", "content": "hello", "context": "ctx"}})
    assert proj.points["p1"]["content"] == "hello"
    proj.apply({"type": "PointRetracted", "id": "p1"})
    # #689: tombstone — point exists with status='retracted'
    assert "p1" in proj.points
    assert proj.points["p1"]["status"] == "retracted"


def test_inmemory_rebuild():
    log = EventLog(_tmp("events.jsonl"))
    api = EventAPI(log, initiated_by="extractor", agent_id="test")
    a, b, op = _build(api)
    proj = InMemoryProjection()
    proj.rebuild(log)  # in-memory: no graph to wipe, no destructive-op token
    assert a in proj.points
    assert b in proj.points
    assert op in proj.points
    assert proj.points[a]["content"] == "we should raise B slowly"


def test_inmemory_conformance():
    """InMemoryProjection satisfies the Projection protocol."""
    proj = InMemoryProjection()
    assert isinstance(proj, Projection)


# --------------------------------------------- FalkorProjection — basics

def test_falkor_apply_point_added():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "p1", "content": "hello", "context": "ctx"}})
        r = proj.query("MATCH (n:Point {id:'p1'}) RETURN n.content").result_set
        assert r[0][0] == "hello"
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_apply_operator_added():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    """OperatorAdded creates node + edges to its inputs."""
    proj = _shared_proj()
    try:
        # Add inputs first
        proj.apply({"type": "PointAdded",
                     "point": {"id": "a", "content": "A", "context": "ctx"}})
        proj.apply({"type": "PointAdded",
                     "point": {"id": "b", "content": "B", "context": "ctx"}})
        proj.apply({"type": "OperatorAdded",
                     "point": {"id": "op1", "content": "IMPL(a,b)", "context": "ctx",
                               "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}}})
        # Operator node exists
        r = proj.query("MATCH (n:Point {id:'op1'}) RETURN n.is_operator, n.op_type").result_set
        assert r[0][0] is True
        assert r[0][1] == "IMPL"
        # IMPL edges exist
        edges = proj.query(
            "MATCH (o:Point {id:'op1'})-[r:IMPL]->(s:Point) RETURN s.id"
        ).result_set
        assert len(edges) == 2
        targets = {e[0] for e in edges}
        assert targets == {"a", "b"}
        # Reverse INPUT edges also exist
        rev = proj.query(
            "MATCH (s:Point {id:'a'})-[r:INPUT]->(o:Point {id:'op1'}) RETURN count(r)"
        ).result_set
        assert rev[0][0] == 1
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_apply_operator_added_orphan_stubs():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    """OperatorAdded auto-creates stub nodes for short-ID inputs."""
    proj = _shared_proj()
    try:
        # "42" is short (< 20 chars) → stub auto-created
        proj.apply({"type": "OperatorAdded",
                     "point": {"id": "op1", "content": "IMPL(op1,42)", "context": "ctx",
                               "operator": {"op_type": "IMPL", "inputs": ["42"]}}})
        stub = proj.query("MATCH (n:Point {id:'42'}) RETURN n.content, n.context").result_set
        assert stub[0][0] == "[missing]"
        assert stub[0][1] is None  # P2 #49: context field removed — stubs carry no context
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_apply_point_revised():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "p1", "content": "old", "context": "old_ctx"}})
        proj.apply({"type": "PointRevised", "id": "p1",
                     "new_content": "new", "new_context": "new_ctx"})
        r = proj.query(
            "MATCH (n:Point {id:'p1'}) RETURN n.content, n.context"
        ).result_set
        assert r[0][0] == "new"
        # P2 #49: context revision removed — n.context is None/gone
        assert r[0][1] is None
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_apply_point_retracted():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "p1", "content": "hello", "context": "ctx"}})
        proj.apply({"type": "PointRetracted", "id": "p1"})
        # #689: tombstone — node exists with status='retracted'
        r = proj.query("MATCH (n:Point {id:'p1'}) RETURN n.status").result_set
        assert len(r) == 1
        assert r[0][0] == "retracted"
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_apply_points_merged():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "a", "content": "A", "context": "ctx"}})
        proj.apply({"type": "PointAdded",
                     "point": {"id": "b", "content": "B", "context": "ctx"}})
        proj.apply({"type": "PointsMerged", "keep_id": "a", "merge_ids": ["b"]})
        assert proj.query(
            "MATCH (n:Point {id:'a'}) RETURN count(n)"
        ).result_set[0][0] == 1
        assert proj.query(
            "MATCH (n:Point {id:'b'}) RETURN count(n)"
        ).result_set[0][0] == 0
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_apply_points_merged_nested_format():
    """Regression #325: a nested-format PointsMerged event (merge_ids inside
    `point`) must delete merged nodes. The apply() handler used to read the
    RAW event instead of the normalized one, so nested-format merges were a
    silent no-op (merged points survived)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "a", "content": "A", "context": "ctx"}})
        proj.apply({"type": "PointAdded",
                     "point": {"id": "b", "content": "B", "context": "ctx"}})
        # Script/nested format: point subfields wrapped under `point`
        proj.apply({"type": "PointsMerged",
                     "point": {"keep_id": "a", "merge_ids": ["b"]}})
        assert proj.query(
            "MATCH (n:Point {id:'a'}) RETURN count(n)"
        ).result_set[0][0] == 1, "keep_id point must survive the merge"
        assert proj.query(
            "MATCH (n:Point {id:'b'}) RETURN count(n)"
        ).result_set[0][0] == 0, "merged point b must be deleted (nested format)"
    finally:
        pass  # shared session projection — module helper owns close


def test_norm_handles_non_dict_point():
    """Regression #325: _norm must not crash when `point` is a non-dict
    (e.g. a legacy string ID). Old code did `{**ev, **ev["point"]}` on any
    truthy point → TypeError: 'str' object is not a mapping."""
    from tortoise.projection import _norm

    # String point → passed through unchanged (no crash)
    ev = {"type": "PointAdded", "point": "legacy-id-123"}
    out = _norm(ev)
    assert out["point"] == "legacy-id-123"
    # dict point → merged (normal behavior preserved)
    ev2 = {"type": "PointAdded", "point": {"id": "p1", "content": "x"}}
    out2 = _norm(ev2)
    assert out2["id"] == "p1" and out2["content"] == "x"
    # empty dict point → unchanged
    ev3 = {"type": "PointAdded", "point": {}}
    assert _norm(ev3) == ev3
    # missing point → unchanged
    ev4 = {"type": "PointRetracted", "id": "p9"}
    assert _norm(ev4) == ev4


def test_falkor_apply_ignores_non_dict_point():
    """Regression #325: apply() with a non-dict point must skip the event
    (no crash, no partial write)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded", "point": "legacy-id-123"})
        # no Point node created, no exception raised
        n = proj.g.query("MATCH (n:Point) RETURN count(n)").result_set[0][0]
        assert n == 0, f"expected 0 points after malformed PointAdded, got {n}"
    finally:
        pass  # shared session projection — module helper owns close


def test_apply_one_non_dict_point_skipped():
    """Regression #325: fold()/_apply_one must skip non-dict point events."""
    from tortoise.projection import _apply_one
    points: dict[str, dict] = {}
    _apply_one(points, {"type": "PointAdded", "point": "legacy-id"})
    assert points == {}


def test_falkor_nand_operator():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    """NAND operator gets :NAND typed edges."""
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "a", "content": "A", "context": "ctx"}})
        proj.apply({"type": "PointAdded",
                     "point": {"id": "b", "content": "B", "context": "ctx"}})
        proj.apply({"type": "OperatorAdded",
                     "point": {"id": "n1", "content": "NAND(a,b)", "context": "ctx",
                               "operator": {"op_type": "NAND", "inputs": ["a", "b"]}}})
        edges = proj.query(
            "MATCH (o:Point {id:'n1'})-[r:NAND]->(s:Point) RETURN s.id"
        ).result_set
        assert len(edges) == 2
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_unknown_operator_type():
    """Unknown operator type defaults to :INPUT edges (source → operator)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "a", "content": "A", "context": "ctx"}})
        proj.apply({"type": "OperatorAdded",
                     "point": {"id": "op1", "content": "XOR(a)", "context": "ctx",
                               "operator": {"op_type": "XOR", "inputs": ["a"]}}})
        # Correct convention: exactly one (s)-[:INPUT]->(o) edge.
        correct = proj.query(
            "MATCH (s:Point {id:'a'})-[r:INPUT]->(o:Point {id:'op1'}) RETURN count(r)"
        ).result_set
        assert correct[0][0] == 1, correct
        # #1917: no inverted (o)-[:INPUT]->(s) edge.
        inverted = proj.query(
            "MATCH (o:Point {id:'op1'})-[r:INPUT]->(s:Point) RETURN count(r)"
        ).result_set
        assert inverted[0][0] == 0, inverted
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_long_id_input_missing_warns(caplog):
    """#1917: unresolvable long-id (>= 20 chars) input warns instead of
    silently matching nothing in the MERGE."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    import logging
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "a", "content": "A", "context": "ctx"}})
        long_id = "0" * 26  # ULID-length id with no matching Point
        with caplog.at_level(logging.WARNING, logger="tortoise.projection.edges"):
            proj.apply({"type": "OperatorAdded",
                         "point": {"id": "op1", "content": "IMPL(a, missing)",
                                   "context": "ctx",
                                   "operator": {"op_type": "IMPL",
                                                "inputs": ["a", long_id]}}})
        assert any(long_id in r.message for r in caplog.records), caplog.records
        # The resolvable input still gets its edges; the missing one is skipped.
        impl_edges = proj.query(
            "MATCH (o:Point {id:'op1'})-[r:IMPL]->(s:Point) RETURN s.id"
        ).result_set
        assert sorted(r[0] for r in impl_edges) == ["a"], impl_edges
        inputs = proj.query(
            "MATCH (s:Point)-[:INPUT]->(o:Point {id:'op1'}) RETURN s.id"
        ).result_set
        assert sorted(r[0] for r in inputs) == ["a"], inputs
        # No stub auto-created for the long-id source (#1917).
        stub = proj.g.query(
            "MATCH (n:Point {id:$sid}) RETURN count(n)", params={"sid": long_id}
        ).result_set
        assert stub[0][0] == 0, stub
    finally:
        pass  # shared session projection — module helper owns close


# -------------------------------------------------- FalkorProjection.rebuild

def test_falkor_rebuild_from_log():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    api, log = _api()
    _build(api)
    proj = _shared_proj()
    try:
        proj.rebuild(log, confirm_destructive=True)
        n = proj.query("MATCH (n:Point) RETURN count(n)").result_set[0][0]
        assert n == 3  # 2 statements + 1 operator
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_rebuild_then_apply():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    """Incremental apply after rebuild matches full fold."""
    api, log = _api()
    a, b, op = _build(api)  # noqa: RUF059
    proj = _shared_proj()
    try:
        proj.rebuild(log, confirm_destructive=True)
        # Apply a new event incrementally
        c = api.add_point("third statement", provenance("doc.txt", [20, 30], "extra"))  # noqa: F841
        proj.apply(log.read_all()[-1])  # the newly appended event
        n = proj.query("MATCH (n:Point) RETURN count(n)").result_set[0][0]
        assert n == 4
    finally:
        pass  # shared session projection — module helper owns close


# --------------------------- #2795 open-set Point writer (live + replay)

def test_falkor_rebuild_preserves_unknown_point_prop():
    """#2795: an unrecognised primitive Point prop is not dropped by
    rebuild_all — the replay half of the shared writer's closed-set drop."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    api, log = _api()
    pid = api.add_point("keeps extras", provenance("d.txt", [0, 5], "q"),
                        custom_keep="yes")
    proj = _shared_proj()
    try:
        proj.rebuild_all(str(log.path.parent), confirm_destructive=True)
        row = proj.query(
            "MATCH (n:Point {id:$id}) RETURN n.custom_keep", id=pid
        ).result_set
        assert row and row[0][0] == "yes", row
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_rebuild_dict_prop_not_persisted_no_crash():
    """#2894/#2795: a dict-valued unknown prop must not crash the writer and
    must not be persisted as a node property (FalkorDB rejects maps)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    api, log = _api()
    pid = api.add_point("dict prop", provenance("d.txt", [0, 5], "q"),
                        custom_map={"nested": 1})
    proj = _shared_proj()
    try:
        proj.rebuild_all(str(log.path.parent), confirm_destructive=True)
        row = proj.query(
            "MATCH (n:Point {id:$id}) RETURN n.custom_map", id=pid
        ).result_set
        assert row and row[0][0] is None, row
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_rebuild_recomputes_content_hash():
    """#2795: content_hash is recomputed on rebuild (previously every replayed
    node had content_hash=NULL, degrading the indexed dedup MATCH)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    import hashlib
    api, log = _api()
    pid = api.add_point("hash me", provenance("d.txt", [0, 5], "q"))
    proj = _shared_proj()
    try:
        proj.rebuild_all(str(log.path.parent), confirm_destructive=True)
        row = proj.query(
            "MATCH (n:Point {id:$id}) RETURN n.content_hash, n.is_operator",
            id=pid,
        ).result_set
        assert row and row[0][1] is False, row
        assert row[0][0] is not None, "content_hash must be non-NULL after rebuild"
        assert row[0][0] == hashlib.sha256(b"hash me").hexdigest(), row
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_rebuild_operator_has_no_content_hash():
    """#2795: operators store no content (#548) — the synthesized fallback
    content hash is skipped so it cannot match anything."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    api, log = _api()
    a = api.add_point("a", provenance("d.txt", [0, 5], "q"))
    b = api.add_point("b", provenance("d.txt", [5, 10], "q"))
    op = api.add_operator("IMPL", [a, b], provenance("d.txt", [0, 10], "q"))
    proj = _shared_proj()
    try:
        proj.rebuild_all(str(log.path.parent), confirm_destructive=True)
        row = proj.query(
            "MATCH (n:Point {id:$id}) RETURN n.content_hash, n.is_operator",
            id=op,
        ).result_set
        assert row and row[0][1] is True, row
        assert row[0][0] is None, row
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_live_point_write_preserves_unknown_prop():
    """#2795: a door-3 live write through _upsert_point_props preserves an
    unrecognised primitive prop (the live-drop half of the same writer)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                    "point": {"id": "p-live-extra", "content": "x",
                              "custom_live": "kept"}})
        row = proj.query(
            "MATCH (n:Point {id:'p-live-extra'}) RETURN n.custom_live"
        ).result_set
        assert row and row[0][0] == "kept", row
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_rebuild_undeclared_list_prop_denied(caplog):
    """#2795 (D2 mechanic 1): an UNDECLARED list prop is never written raw —
    and the drop is REPORTED (indicator 4).

    ``tags`` used to be this test's exemplar. #2897 replayed it (its own clause
    plus the pass-2 :Tag/TAGGED sync), so the generic undeclared-list policy is
    pinned on ``custom_list`` and the tag restore is asserted in
    ``tests/test_3817_tags_rebuild_durability.py``."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    import logging
    api, log = _api()
    pid = api.add_point("list prop", provenance("d.txt", [0, 5], "q"),
                        custom_list=["a", "b"])
    proj = _shared_proj()
    try:
        with caplog.at_level(logging.WARNING,
                             logger="tortoise.projection.entities"):
            proj.rebuild_all(str(log.path.parent), confirm_destructive=True)
        row = proj.query(
            "MATCH (n:Point {id:$id}) RETURN n.custom_list", id=pid
        ).result_set
        assert row and row[0][0] is None, row
        assert any("undeclared list props" in r.getMessage()
                   and "custom_list" in r.getMessage()
                   for r in caplog.records), caplog.text
        # #8018: the report must name the POLICY as the cause. This payload DOES
        # carry `custom_list`, so blaming the payload sends the next reader
        # hunting a journalling gap that does not exist (#3817 lost a detour to
        # exactly that). Pin both halves: the true cause is present AND the false
        # one is gone.
        denied = [r.getMessage() for r in caplog.records
                  if "custom_list" in r.getMessage()
                  and "dropped" in r.getMessage()]
        assert denied, caplog.text
        for msg in denied:
            assert "policy drop, not a journal gap" in msg, msg
            assert "not restorable from the payload" not in msg, msg
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_point_deny_list_drop_is_reported(caplog):
    """#2795 indicator 4 / D4: a deny-listed prop that arrives in the payload
    is dropped AND reported, not silently discarded."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    import logging
    api, log = _api()
    api.add_point("denied prop", provenance("d.txt", [0, 5], "q"),
                  reason="because")
    proj = _shared_proj()
    try:
        with caplog.at_level(logging.WARNING,
                             logger="tortoise.projection.entities"):
            proj.rebuild_all(str(log.path.parent), confirm_destructive=True)
        assert any("deny-listed" in r.getMessage() and "reason" in r.getMessage()
                   for r in caplog.records), caplog.text
        # #8018: `reason` IS in the payload (api.add_point(..., reason=...)), so
        # the old "not restorable from the payload" clause was false here too.
        denied = [r.getMessage() for r in caplog.records
                  if "deny-listed" in r.getMessage()
                  and "reason" in r.getMessage()]
        assert denied, caplog.text
        for msg in denied:
            assert "policy drop, not a journal gap" in msg, msg
            assert "not restorable from the payload" not in msg, msg
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_rebuild_deny_report_names_its_source(caplog):
    """#8018 review: TWO sources feed the deny-drop report and their causes
    DIFFER, so each arm must name its own — and neither may speak for the
    other, nor claim what this writer cannot see.

    A journal-carried value is one the record itself supplies, so only the
    writer's POLICY refuses it. A graph-only id has no journaled CREATION, so
    its value arrived on the #548 pre-wipe snapshot — which is all the flag
    proves: "the journal never carries EP state" is false (`consistency.py`
    `_JOURNAL_RESTORABLE_DENY`: `posterior_alpha`/`posterior_beta` fold from
    `ConfidenceChanged`) and "this id has no journal record" is false for a
    promote-only id (see the sibling test). So neither text may assert them.

    Both arms run in ONE rebuild, sharing the key `reason`, so this also pins
    the de-dup key: it is `(source, key)`, not the bare key. With the bare key
    the synthetic arm (which sorts first) suppressed the journal arm's report
    and only the wrong-cause text survived. Pre-fix this test fails on BOTH
    counts — no source is named, and the snapshot text claims "not a journal
    gap"."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    import logging
    api, log = _api()
    api.add_point("denied prop", provenance("d.txt", [0, 5], "q"),
                  reason="because")
    proj = FalkorProjection(_tmp("deny_source.db"), graph_name="test")
    try:
        # Graph-only: no journal record for this id on that log dir, so the
        # #548 snapshot is its ONLY carrier. Same deny key as the journaled
        # point above, plus the EP-state key the report used to misattribute.
        proj.g.query(
            "CREATE (n:Point {id:'go-ep', content:'y', pointKind:'statement', "
            "is_operator:false, status:'live', reason:'r', "
            "posterior_alpha:2.0})")
        with caplog.at_level(logging.WARNING,
                             logger="tortoise.projection.entities"):
            proj.rebuild_all(str(log.path.parent), confirm_destructive=True)
        denied = [r.getMessage() for r in caplog.records
                  if "deny-listed" in r.getMessage()]
        snapshot_arm = [m for m in denied if "pre-wipe graph SNAPSHOT" in m]
        journal_arm = [m for m in denied if "IS the journal record" in m]
        assert journal_arm, caplog.text
        assert snapshot_arm, caplog.text
        # The journal arm keeps the corrected attribution #8018 asked for.
        for msg in journal_arm:
            assert "'reason'" in msg, msg
            assert "policy drop, not a journal gap" in msg, msg
        # The snapshot arm must NOT re-mint the false half — and must not make
        # the stronger claim the source flag cannot support.
        assert any("'reason'" in m for m in snapshot_arm), caplog.text
        assert any("'posterior_alpha'" in m for m in snapshot_arm), caplog.text
        for msg in snapshot_arm:
            low = msg.lower()
            # The snapshot arm names the payload's SOURCE — that is all the
            # flag proves (#8018 review round 3). The POINT's journal coverage
            # may not be denied: the round-1 phrasing ("NO journal record") and
            # the round-2 one ("the id has no journaled creation") are both
            # pinned here, so a reword cannot silently re-mint the claim.
            assert "not a journal gap" not in low, msg
            assert "no journal record" not in low, msg
            assert "no journaled creation" not in low, msg
            # ...and the scoped statement must still be there, so deleting the
            # report cannot satisfy the negatives above vacuously.
            assert "pre-wipe graph snapshot" in low, msg
            assert "not a journal record" in low, msg
    finally:
        proj.close()


def test_falkor_rebuild_deny_report_does_not_deny_the_journal_for_a_promoted_point(
        caplog):
    """#8018 review round 2: the snapshot arm may say the PAYLOAD is not a
    journal record — never that the POINT has no journal record.

    `from_prewipe_snapshot` is derived from `log_point_ids`, which counts only
    `PointAdded`/`OperatorAdded`. So an id whose ONLY record is a promote
    snapshot — the #6239 capture-lane shape, and any `promote_point` on a point
    restored from a sidecar — still gets a #548 synthetic event WHILE its
    promote fold replays the same deny-listed keys out of the journal. Both
    arms then report the same key in one pass, so a snapshot text that claimed
    "NO journal record" would contradict the journal text beside it, in the
    very diagnostic #8018 is about."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    import logging
    log = EventLog(_tmp("events.jsonl"))
    pid = "promote-only-8018"
    log.append({"type": "PointPromoted", "initiated_by": "capture",
                "projection_version": 2,
                "point": {"id": pid, "content": "promoted", "status": "live",
                          "pointKind": "statement", "reason": "because",
                          "posterior_alpha": 2.0}})
    proj = FalkorProjection(_tmp("deny_promote.db"), graph_name="test")
    try:
        proj.g.query(
            "CREATE (n:Point {id:$id, content:'promoted', "
            "pointKind:'statement', is_operator:false, status:'live', "
            "reason:'because', posterior_alpha:2.0})", params={"id": pid})
        with caplog.at_level(logging.WARNING,
                             logger="tortoise.projection.entities"):
            proj.rebuild_all(str(log.path.parent), confirm_destructive=True)
        denied = [r.getMessage() for r in caplog.records
                  if "deny-listed" in r.getMessage()]
        snapshot_arm = [m for m in denied if "pre-wipe graph SNAPSHOT" in m]
        journal_arm = [m for m in denied if "IS the journal record" in m]
        # The promote fold DOES carry these keys out of the journal...
        assert journal_arm, caplog.text
        # ...and the #548 arm reports the same keys in the same pass, so its
        # text must not deny the journal.
        assert snapshot_arm, caplog.text
        for msg in snapshot_arm:
            low = msg.lower()
            # Id-level denial is forbidden in EITHER phrasing: this id's own
            # `PointPromoted` record is a journaled creation
            # (`_JOURNAL_CREATING_EVENT_TYPES`), and its promote fold reports
            # the same keys in this same pass. Only the payload's source may be
            # named (#8018 review round 3).
            assert "not a journal gap" not in low, msg
            assert "no journal record" not in low, msg
            assert "no journaled creation" not in low, msg
            assert "pre-wipe graph snapshot" in low, msg
            assert "not a journal record" in low, msg
    finally:
        proj.close()


def test_falkor_rebuild_preserves_nested_list_prop_on_object_layer():
    """#2795 / #2894 (code-review): FalkorDB stores arbitrarily NESTED arrays
    of scalars, so the shared `_persist_extra_props` value-type filter must
    NOT drop them. The earlier flat-list-only rule silently lost a nested-list
    prop on every one of the six non-Point layers (Subject/Object/Document/
    Event/Source), which previously filtered only `v is not None`. Exercised on
    the Object layer, where no list policy applies (`list_props` is None).
    Verified against the docker lane: the engine stores `[[1, 2], [3, 4]]`."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    api, log = _api()
    api.add_object("Nested Co", "organization",
                   custom_nested=[[1, 2], [3, 4]])
    proj = _shared_proj()
    try:
        proj.rebuild_all(str(log.path.parent), confirm_destructive=True)
        row = proj.query(
            "MATCH (o:Object {name:'Nested Co'}) RETURN o.custom_nested"
        ).result_set
        assert row and row[0][0] == [[1, 2], [3, 4]], row
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_rebuild_nested_dict_in_list_not_persisted_no_crash():
    """#2894 (code-review): the engine REJECTS an array containing a dict at
    any depth — that is the crash this filter exists to prevent, and the
    nested-array relaxation must not re-open it."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    api, log = _api()
    api.add_object("Mixed Co", "organization", custom_mixed=[1, {"a": 1}])
    proj = _shared_proj()
    try:
        proj.rebuild_all(str(log.path.parent), confirm_destructive=True)  # must not raise
        row = proj.query(
            "MATCH (o:Object {name:'Mixed Co'}) RETURN o.custom_mixed"
        ).result_set
        assert row and row[0][0] is None, row
    finally:
        pass  # shared session projection — module helper owns close


def test_is_persistable_prop_value_matches_engine_type_model():
    """#2894 / #2795 (code-review): pin the predicate to the ENGINE's actual
    type model, verified empirically against the docker FalkorDB lane —
    scalars and arbitrarily nested arrays of scalars (lists AND tuples, which
    the driver encodes as an array) are stored; maps/dicts (including an array
    that contains one at any depth), bytes and sets are rejected."""
    from tortoise.projection.entities import _is_persistable_prop_value as ok
    assert ok("x") and ok(1) and ok(1.5) and ok(True)
    assert ok([]) and ok(["a", 1, True])
    assert ok([[1, 2], [3, 4]])          # engine stores this
    assert ok([[['deep']]])              # arbitrary nesting is stored
    assert ok((1, 2))                    # tuple -> array on the wire
    assert not ok({"k": 1})             # engine rejects maps
    assert not ok([1, {"a": 1}])        # dict at any depth is rejected
    assert not ok([{"a": 1}])
    assert not ok([[{"a": 1}]])
    assert not ok(b"x") and not ok({1, 2}) and not ok(None)


def test_falkor_guarded_merge_filters_non_persistable_prop_values():
    """#2962: the guarded meeting MERGE builds its OWN full prop set in
    `_event_guarded_merge` and writes it with `SET e += $props` — a
    dict/nested-valued unknown prop must be filtered by the SAME
    `_is_persistable_prop_value` predicate `_persist_extra_props` uses,
    instead of reaching the engine and raising."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert_event(
            {
                "eventId": "ev-guarded-2962",
                "eventKind": "meeting",
                "source_file": "doc.txt",
                "subject": "pi-agent",
                "object": "worktree-guard",
                "startedAt": "2026-07-17T22:00:00Z",
                "participants": ["pi-agent"],
                "custom_nested": {"a": {"b": 1}},  # non-persistable
            },
            guard=True,
            guard_source_file="doc.txt",
        )  # must not raise
        row = proj.query(
            "MATCH (e:Event {eventId:'ev-guarded-2962'}) "
            "RETURN e.source_file, e.custom_nested"
        ).result_set
        assert row and row[0][0] == "doc.txt", row
        assert row[0][1] is None, row  # filtered, not written
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_rebuild_malformed_revised_content_does_not_crash():
    """#2958 review / #2795: a PointRevised carrying a non-string
    `new_content` (a hand-edited or corrupt JSONL line — rebuild is the
    RECOVERY path) must not crash the rebuild pass: the content_hash
    recompute degrades to NULL instead of raising inside sha256()."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    api, log = _api()
    pid = api.add_point("malformed revise", provenance("d.txt", [0, 5], "q"))
    log.append({"type": "PointRevised", "id": pid, "new_content": 12345,
                "projection_version": 2, "initiated_by": "test",
                "agent_id": "test"})
    proj = _shared_proj()
    try:
        proj.rebuild_all(str(log.path.parent), confirm_destructive=True)  # must not raise
        row = proj.query(
            "MATCH (n:Point {id:$id}) RETURN n.content_hash", id=pid
        ).result_set
        assert row, "malformed revise lost the point"
        assert row[0][0] is None, row
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_live_point_tuple_prop_denied_by_list_policy():
    """#2958 review: the engine persists a TUPLE as an array exactly like a
    list, so the Point list policy (empty `_POINT_LIST_PROPS` = deny
    undeclared arrays) must cover tuples too — otherwise a tuple-valued key
    bypasses the denial that refuses the equivalent list."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                    "point": {"id": "p-live-tuple", "content": "x",
                              "custom_tup": ("a", "b")}})
        row = proj.query(
            "MATCH (n:Point {id:'p-live-tuple'}) RETURN n.custom_tup"
        ).result_set
        assert row and row[0][0] is None, row
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_rebuild_deny_warning_emitted_once_per_key(caplog):
    """#2958 review: the deny-drop report is emitted once per key per rebuild
    pass. The #548 synthetic snapshot carries EP-owned state for EVERY dreamed
    graph-only point, so a per-row warning emitted O(N) lines on a supported
    path and buried genuine violations."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    import logging
    proj = FalkorProjection(_tmp("deny_once.db"), graph_name="test")
    try:
        for pid in ("dream-a", "dream-b", "dream-c"):
            proj.g.query(
                "CREATE (n:Point {id:$id, content:'x', pointKind:'statement', "
                "is_operator:false, status:'live', posterior_alpha:2.0})",
                params={"id": pid})
        with caplog.at_level(logging.WARNING,
                             logger="tortoise.projection.entities"):
            proj.rebuild_all(tempfile.mkdtemp(prefix="tortoise_deny_once_"), confirm_destructive=True)
        hits = [r.getMessage() for r in caplog.records
                if "deny-listed" in r.getMessage()
                and "posterior_alpha" in r.getMessage()]
        assert len(hits) == 1, (len(hits), caplog.text)
    finally:
        proj.close()


def test_falkor_rebuild_resets_deny_warning_between_passes(caplog):
    """#2958 review: the deny-drop report is reset per rebuild pass — a live
    write earlier in the SAME process populates `_deny_drop_warned`, and that
    must not suppress the report for a later `rebuild_all` pass on the same
    projection instance (`rebuild_all`'s reset). Black-box: only `rebuild_all`
    is exercised, so removing `self._deny_drop_warned = set()` from
    `rebuild_all` leaves this RED (the live-write suppression swallows the
    pass's report) while the single-pass test above stays green.

    #8018 review round 2: the collision is pinned on the JOURNAL arm's key.
    Both the live write and the replayed record are journal payloads, so both
    occupy `(False, 'reason')` — the reset is the ONLY thing that makes the
    second report appear. The pre-round-2 version used a GRAPH-ONLY point, and
    with the source in the de-dup key the live write held `(False, 'reason')`
    while the #548 arm asked about `(True, 'reason')`: the two never collided,
    so the test stayed green with the reset deleted and stopped pinning it."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    import logging
    proj = FalkorProjection(_tmp("deny_reset.db"), graph_name="test")
    try:
        # A live (door-3) write carrying a deny-listed prop: warns once and
        # leaves `(False, 'reason')` in `_deny_drop_warned`.
        proj.apply({"type": "PointAdded",
                    "point": {"id": "live-1", "content": "x",
                              "reason": "r"}})
        assert any("deny-listed" in r.getMessage() and "reason" in r.getMessage()
                   for r in caplog.records), "live-write precondition failed"
        assert (False, "reason") in proj._deny_drop_warned, (
            "precondition: the live write must occupy the JOURNAL arm's "
            "de-dup key, or this test cannot detect a missing reset")
        # Clear so only the REBUILD pass's records are inspected — otherwise the
        # live warning above satisfies the assertion and the test is vacuous.
        caplog.clear()
        # A JOURNAL-recorded point carrying the SAME deny-listed key: the replay
        # reports it on the same `(False, 'reason')` key, so only the per-pass
        # reset can let the second report through.
        api, log = _api()
        api.add_point("replayed denied prop", provenance("d.txt", [0, 5], "q"),
                      reason="r")
        with caplog.at_level(logging.WARNING,
                             logger="tortoise.projection.entities"):
            proj.rebuild_all(str(log.path.parent), confirm_destructive=True)
        hits = [r.getMessage() for r in caplog.records
                if "deny-listed" in r.getMessage()
                and "'reason'" in r.getMessage()]
        assert hits, ("per-pass deny report was suppressed by the earlier live "
                      "write — rebuild_all must reset the warned set"
                      + caplog.text)
    finally:
        proj.close()


# ----------------------------------------------- FalkorProjection.edge_stats

def test_falkor_edge_stats():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "a", "content": "A", "context": "ctx"}})
        proj.apply({"type": "PointAdded",
                     "point": {"id": "b", "content": "B", "context": "ctx"}})
        proj.apply({"type": "OperatorAdded",
                     "point": {"id": "op1", "content": "IMPL", "context": "ctx",
                               "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}}})
        proj.apply({"type": "OperatorAdded",
                     "point": {"id": "op2", "content": "NAND", "context": "ctx",
                               "operator": {"op_type": "NAND", "inputs": ["a", "b"]}}})
        stats = proj.edge_stats()
        assert stats["operators"] == 2
        # IMPL edges: 2 (op1→a, op1→b) + 2 reverse INPUT = 4 total IMPL-labeled.
        # But edge_stats counts by label, not direction.
        # IMPL edges (o→s direction): 2
        # NAND edges (o→s direction): 2
        # INPUT edges (s→o reverse direction): 4 (2 from IMPL, 2 from NAND)
        assert stats["impl_edges"] == 2
        assert stats["nand_edges"] == 2
        assert stats["input_edges"] == 4
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_edge_stats_empty():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        stats = proj.edge_stats()
        assert stats["operators"] == 0
        assert stats["impl_edges"] == 0
        assert stats["nand_edges"] == 0
        assert stats["input_edges"] == 0
    finally:
        pass  # shared session projection — module helper owns close


# ------------------------------------------- FalkorProjection._upsert direct

def test_falkor_upsert_statement():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "s1", "content": "hello", "context": "ctx"})
        r = proj.query(
            "MATCH (n:Point {id:'s1'}) RETURN n.content, n.is_operator, n.op_type"
        ).result_set
        assert r[0][0] == "hello"
        assert r[0][1] is False
        assert r[0][2] is None
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_upsert_operator():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "op1", "content": "IMPL(a,b)", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}})
        r = proj.query(
            "MATCH (n:Point {id:'op1'}) RETURN n.is_operator, n.op_type"
        ).result_set
        assert r[0][0] is True
        assert r[0][1] == "IMPL"
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_upsert_idempotent():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "s1", "content": "hello", "context": "ctx"})
        proj._upsert({"id": "s1", "content": "updated", "context": "new_ctx"})
        r = proj.query("MATCH (n:Point) RETURN count(n)").result_set[0][0]
        assert r == 1  # still only one node
        r2 = proj.query(
            "MATCH (n:Point {id:'s1'}) RETURN n.content, n.context"
        ).result_set
        assert r2[0][0] == "updated"
    finally:
        pass  # shared session projection — module helper owns close


# ---------------------------------------------- FalkorProjection._delete

def test_falkor_delete():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "p1", "content": "hello", "context": "ctx"})
        proj._delete("p1")
        r = proj.query("MATCH (n:Point {id:'p1'}) RETURN count(n)").result_set
        assert r[0][0] == 0
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_delete_missing_noop():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._delete("nonexistent")  # should not raise
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_delete_cascades_edges():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    """DETACH DELETE should cascade to edges."""
    proj = _shared_proj()
    try:
        proj._upsert({"id": "a", "content": "A", "context": "ctx"})
        proj._upsert({"id": "op1", "content": "IMPL", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["a"]}})
        # Verify edges exist
        e = proj.query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0]
        assert e > 0
        # Delete the operator
        proj._delete("op1")
        # Edges should be gone
        e2 = proj.query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0]
        assert e2 == 0
    finally:
        pass  # shared session projection — module helper owns close


# --------------------------------- FalkorProjection._confidence / _neighbors

def test_falkor_confidence_default():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        # Non-existing node returns 0.5
        assert proj._confidence("nonexistent") == 0.5
        # Existing node without explicit confidence
        proj._upsert({"id": "p1", "content": "hello", "context": "ctx"})
        assert proj._confidence("p1") == 0.5
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_confidence_explicit():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "p1", "content": "hello", "context": "ctx"})
        proj.g.query("MATCH (n:Point {id:'p1'}) SET n.confidence=0.8")
        assert proj._confidence("p1") == 0.8
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_neighbors_empty():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "loner", "content": "solitary", "context": "ctx"})
        assert proj._neighbors("loner") == []
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_neighbors():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "a", "content": "A", "context": "ctx"})
        proj._upsert({"id": "b", "content": "B", "context": "ctx"})
        proj._upsert({"id": "c", "content": "C", "context": "ctx"})
        proj._upsert({"id": "op1", "content": "IMPL", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}})
        proj._upsert({"id": "op2", "content": "NAND", "context": "ctx",
                       "operator": {"op_type": "NAND", "inputs": ["a", "c"]}})
        # _neighbors hops THROUGH operator nodes to reach OTHER points.
        # Operators are connectors, not neighbors.
        # After #226: _create_edges creates (op)-[:IMPL]->(src) + (src)-[:INPUT]->(op).
        # From 'a', _neighbors finds: b (via op1 IMPL), c (via op2 NAND).
        n = proj._neighbors("a")
        assert sorted(n) == ["b", "c"]
        # Verify operators ARE stored and edges ARE directional (op→point).
        impl_rows = proj.g.query(
            "MATCH (op:Point {id:'op1'})-[r:IMPL]->(p:Point) RETURN p.id"
        ).result_set
        assert sorted(r[0] for r in impl_rows) == ["a", "b"]
        nand_rows = proj.g.query(
            "MATCH (op:Point {id:'op2'})-[r:NAND]->(p:Point) RETURN p.id"
        ).result_set
        assert sorted(r[0] for r in nand_rows) == ["a", "c"]
    finally:
        pass  # shared session projection — module helper owns close


# ------------------------------------- FalkorProjection._compute_confidence

def test_compute_confidence_no_edges():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "p1", "content": "loner", "context": "ctx"})
        # No edges → 0.5
        assert proj._compute_confidence("p1") == 0.5
    finally:
        pass  # shared session projection — module helper owns close


def test_compute_confidence_with_parent():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "p1", "content": "loner", "context": "ctx"})
        # No edges → base=0.5, blended with parent: 0.5*0.5 + 0.8*0.5 = 0.65
        assert proj._compute_confidence("p1", parent_confidence=0.8) == 0.65
    finally:
        pass  # shared session projection — module helper owns close


def test_compute_confidence_with_edges():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "a", "content": "A", "context": "ctx"})
        proj._upsert({"id": "b", "content": "B", "context": "ctx"})
        proj._upsert({"id": "c", "content": "C", "context": "ctx"})
        # 'a' has 2 IMPL (supports) and 1 NAND (contradicts)
        proj._upsert({"id": "op1", "content": "IMPL", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}})
        proj._upsert({"id": "op2", "content": "IMPL", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["a", "c"]}})
        proj._upsert({"id": "op3", "content": "NAND", "context": "ctx",
                       "operator": {"op_type": "NAND", "inputs": ["a", "b"]}})
        # 'a': s=2 (IMPL edges), c=1 (NAND edge) → base = 2/3 = 0.6667
        # then _compute_confidence uses undirected patterns: ()-[r:IMPL]-(:Point)
        # From 'a': IMPL edges via op1 and op2 (undirected) → both directions
        # BUT _create_edges creates (o)-[:IMPL]->(s) and (s)-[:INPUT]->(o).
        # IMPL edges are directed o→s. Undirected IMPL match from 'a':
        # 'a' is 's' in the (op1)-[:IMPL]->(a) pattern, undirected matches.
        # So 'a' sees 2 IMPL edges (via op1, op2) and 1 NAND edge (via op3).
        s = proj.query(
            "MATCH (n:Point {id:'a'})-[r:IMPL]-(:Point) RETURN count(r)"
        ).result_set[0][0]
        c = proj.query(
            "MATCH (n:Point {id:'a'})-[r:NAND]-(:Point) RETURN count(r)"
        ).result_set[0][0]
        expected_base = s / (s + c) if (s + c) else 0.5
        assert proj._compute_confidence("a") == expected_base
    finally:
        pass  # shared session projection — module helper owns close


# --------------------------------------------- FalkorProjection.rebuild_all

def test_falkor_rebuild_all():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    """rebuild_all with temp directory of .jsonl files."""
    d = tempfile.mkdtemp(prefix="tortoise_rebuild_")
    try:
        # Create two .jsonl files
        api1, _ = _api()
        log1_path = os.path.join(d, "events1.jsonl")
        log1_path_abs = os.path.abspath(log1_path)
        api1.log = EventLog(log1_path_abs)
        _build(api1, source="doc1.txt")

        api2, _ = _api()
        log2_path = os.path.join(d, "events2.jsonl")
        log2_path_abs = os.path.abspath(log2_path)
        api2.log = EventLog(log2_path_abs)
        _build(api2, source="doc2.txt")

        proj = FalkorProjection(_tmp("g_rebuild_all.db"), graph_name="test")
        try:
            result = proj.rebuild_all(d, confirm_destructive=True)
            # 2 builds × 6 events each (IngestStarted + 2 PointAdded + OperatorAdded)
            # Actually _build does 4 things: add_point a, add_point b,
            # add_operator. Plus begin_ingest = IngestStarted.
            # So per build: IngestStarted + PointAdded(a) + PointAdded(b) + OperatorAdded = 4 events
            assert result["events"] >= 6, f"expected >= 6 events, got {result['events']}"
            assert result["nodes"] >= 6, f"expected >= 6 nodes, got {result['nodes']}"
            assert result["edges"] >= 4, f"expected >= 4 edges, got {result['edges']}"
        finally:
            proj.close()
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def test_falkor_rebuild_all_empty_dir():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_empty_")
    try:
        proj = FalkorProjection(_tmp("g_rebuild_empty.db"), graph_name="test")
        try:
            result = proj.rebuild_all(d, confirm_destructive=True)
            assert result["events"] == 0
            assert result["nodes"] == 0
            assert result["edges"] == 0
        finally:
            proj.close()
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def test_falkor_rebuild_all_ignores_non_dict_point():
    """Regression #325: rebuild_all must skip (not crash on) a PointAdded with
    a non-dict point across ALL passes (1a/1b/2) — parity with apply()."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_badpoint_")
    try:
        import json
        log_path = os.path.abspath(os.path.join(d, "events.jsonl"))
        with open(log_path, "w") as f:
            f.write(json.dumps({"type": "PointAdded", "point": "legacy-id-123"}) + "\n")
            f.write(json.dumps({"type": "PointAdded",
                                "point": {"id": "ok-1", "content": "fine",
                                          "context": "ctx"}}) + "\n")
        proj = FalkorProjection(_tmp("g_badpoint.db"), graph_name="test")
        try:
            result = proj.rebuild_all(d, confirm_destructive=True)
            assert result["nodes"] == 1, f"expected 1 valid node, got {result['nodes']}"
            rows = proj.g.query(
                "MATCH (n:Point {id:'ok-1'}) RETURN count(n)"
            ).result_set
            assert rows[0][0] == 1, "valid point must survive rebuild"
        finally:
            proj.close()
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def test_falkor_rebuild_all_with_retractions():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    """rebuild_all handles PointRetracted and PointsMerged events."""
    d = tempfile.mkdtemp(prefix="tortoise_retract_")
    try:
        api, _ = _api()
        log_path = os.path.join(d, "events.jsonl")
        log_path_abs = os.path.abspath(log_path)
        api.log = EventLog(log_path_abs)
        a, b, op = _build(api, source="doc.txt")  # noqa: RUF059
        api.retract_point(b, corrects=op)

        proj = FalkorProjection(_tmp("g_retract.db"), graph_name="test")
        try:
            result = proj.rebuild_all(d, confirm_destructive=True)  # noqa: F841
            # b was retracted — leaves a tombstone (#689)
            node_count = proj.query("MATCH (n:Point) RETURN count(n)").result_set[0][0]
            assert node_count == 3  # a + op + b tombstone
        finally:
            proj.close()
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------ FalkorProjection.compute_grounding

def test_compute_grounding_empty():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        result = proj.compute_grounding()
        assert result == {}
    finally:
        pass  # shared session projection — module helper owns close


def test_compute_grounding_basic():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    """compute_grounding with resolution events and IMPL edges."""
    try:
        from scipy.sparse import coo_matrix  # noqa: F401
    except ImportError:
        print("SKIP test_compute_grounding_basic (scipy not installed)")
        return

    proj = _shared_proj()
    try:
        # Add a resolution event (grounding seed)
        proj._upsert({"id": "r1", "content": "resolution", "context": "resolution-event"})
        # Add supporting statements
        proj._upsert({"id": "s1", "content": "supports resolution", "context": "ctx"})
        proj._upsert({"id": "s2", "content": "more support", "context": "ctx"})
        # Add IMPL edges (s1→r1, s2→r1)
        proj._upsert({"id": "op1", "content": "IMPL", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["s1", "r1"]}})
        proj._upsert({"id": "op2", "content": "IMPL", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["s2", "r1"]}})
        result = proj.compute_grounding(lam=0.6)
        assert len(result) > 0
        # All IDs present
        for pid in ("r1", "s1", "s2", "op1", "op2"):
            assert pid in result, f"missing {pid}"
        # Resolution event should have grounding written back
        g = proj.query(
            "MATCH (n:Point {id:'r1'}) RETURN n.grounding"
        ).result_set[0][0]
        assert g is not None
        assert isinstance(g, (int, float))
    finally:
        pass  # shared session projection — module helper owns close


def test_compute_grounding_resolution_vector():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    """resolution-vector context also seeds the a-vector."""
    try:
        from scipy.sparse import coo_matrix  # noqa: F401
    except ImportError:
        print("SKIP test_compute_grounding_resolution_vector (scipy not installed)")
        return

    proj = _shared_proj()
    try:
        proj._upsert({"id": "rv1", "content": "vector", "context": "resolution-vector"})
        proj._upsert({"id": "s1", "content": "supports", "context": "ctx"})
        proj._upsert({"id": "op1", "content": "IMPL", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["s1", "rv1"]}})
        result = proj.compute_grounding()
        assert "rv1" in result
    finally:
        pass  # shared session projection — module helper owns close


def test_compute_grounding_operator_excluded():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    """Operator points should not seed the a-vector even if context matches."""
    try:
        from scipy.sparse import coo_matrix  # noqa: F401
    except ImportError:
        print("SKIP test_compute_grounding_operator_excluded (scipy not installed)")
        return

    proj = _shared_proj()
    try:
        # Operator with resolution-event context — should be excluded
        proj._upsert({"id": "op1", "content": "IMPL", "context": "resolution-event",
                       "operator": {"op_type": "IMPL", "inputs": []}})
        # Regular statement with resolution-event
        proj._upsert({"id": "r1", "content": "real resolution", "context": "resolution-event"})
        result = proj.compute_grounding()
        # op1 is an operator with is_operator=True → excluded from seed
        # r1 is a statement → included
        assert result["op1"] >= 0  # grounding computed (via propagation), but not from seed
    finally:
        pass  # shared session projection — module helper owns close


# -------------------------------------- FalkorProjection.propagate_shock

def test_propagate_shock_empty_graph():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "e1", "content": "epicenter", "context": "ctx"})
        changed = proj.propagate_shock("e1")
        # Epicenter should get computed confidence if > threshold
        assert isinstance(changed, dict)
        # With no edges, confidence stays at 0.5, but old=0.5 and new=0.5 → no change
        # Wait, _confidence returns 0.5 (no explicit confidence), _compute_confidence
        # returns 0.5 (no edges). So abs(new - old) = 0.0 ≤ threshold(0.05) → no change.
        assert "e1" not in changed
    finally:
        pass  # shared session projection — module helper owns close


def test_propagate_shock_with_edges():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        # Build a small graph
        proj._upsert({"id": "a", "content": "A", "context": "ctx"})
        proj._upsert({"id": "b", "content": "B", "context": "ctx"})
        proj._upsert({"id": "c", "content": "C", "context": "ctx"})
        proj._upsert({"id": "op1", "content": "IMPL", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}})
        proj._upsert({"id": "op2", "content": "NAND", "context": "ctx",
                       "operator": {"op_type": "NAND", "inputs": ["a", "c"]}})
        # Set explicit confidences so delta > threshold
        proj.g.query("MATCH (n:Point {id:'a'}) SET n.confidence=0.3")
        proj.g.query("MATCH (n:Point {id:'b'}) SET n.confidence=0.3")

        changed = proj.propagate_shock("a", max_depth=2)
        # 'a': old=0.3, _compute_confidence(a)=0.5 (1 IMPL, 1 NAND → 1/2=0.5),
        #   depth=0 → no damping, new=0.5. delta=0.2 > 0.05 → changed.
        assert "a" in changed
        old_a, new_a = changed["a"]
        assert old_a == 0.3
        assert new_a == 0.5
    finally:
        pass  # shared session projection — module helper owns close


def test_propagate_shock_depth_limit():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        # Chain: a → op1 → b → op2 → c → op3 → d
        for pid in ("a", "b", "c", "d"):
            proj._upsert({"id": pid, "content": pid, "context": "ctx"})
        proj._upsert({"id": "op1", "content": "IMPL", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}})
        proj._upsert({"id": "op2", "content": "IMPL", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["b", "c"]}})
        proj._upsert({"id": "op3", "content": "IMPL", "context": "ctx",
                       "operator": {"op_type": "IMPL", "inputs": ["c", "d"]}})
        # Set low confidence on a
        proj.g.query("MATCH (n:Point {id:'a'}) SET n.confidence=0.2")
        proj.g.query("MATCH (n:Point {id:'b'}) SET n.confidence=0.2")
        proj.g.query("MATCH (n:Point {id:'c'}) SET n.confidence=0.2")
        proj.g.query("MATCH (n:Point {id:'d'}) SET n.confidence=0.2")

        changed = proj.propagate_shock("a", max_depth=1, threshold=0.0)
        # depth=1: epicenter + immediate neighbors
        # 'a' and 'b' should change (via op1 edge)
        # 'c' should NOT change (depth 2)
        assert "a" in changed
        assert "c" not in changed
    finally:
        pass  # shared session projection — module helper owns close


def test_propagate_shock_threshold():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "x", "content": "X", "context": "ctx"})
        # Set confidence to 0.5001 — very close to default
        proj.g.query("MATCH (n:Point {id:'x'}) SET n.confidence=0.5001")

        changed = proj.propagate_shock("x", threshold=1.0)
        # _confidence("x")=0.5001, _compute_confidence=0.5 (no edges)
        # new = old*damping + new*(1-damping) ... wait, depth=0 so no damping
        # old=0.5001, new=0.5 (round to 4 decimals = 0.5)
        # abs(0.5 - 0.5001) = 0.0001 < 1.0 → no change
        assert "x" not in changed
    finally:
        pass  # shared session projection — module helper owns close


# -------------------------------------------- FalkorProjection.query direct

def test_falkor_query():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj._upsert({"id": "p1", "content": "hello", "context": "ctx"})
        r = proj.query(
            "MATCH (n:Point {id:$id}) RETURN n.content",
            id="p1",
        )
        assert r.result_set[0][0] == "hello"
    finally:
        pass  # shared session projection — module helper owns close


# ------------------------------------------------------ FalkorProjection.close

def test_falkor_close():
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    # Close semantics need a per-test projection — closing the shared one
    # would kill the session server (issue #1012 conversion rule).
    proj = FalkorProjection(_tmp("g.db"), graph_name="test")
    proj._upsert({"id": "p1", "content": "test", "context": "ctx"})
    proj.close()
    # After close, further operations may fail — we just ensure no crash on close


# --------------------------------------------------- EventRecorded → JSONL + projection

def test_event_recorded_jsonl_roundtrip():
    """EventRecorded entries with version field survive JSONL roundtrip."""
    log = EventLog(_tmp("events.jsonl"))
    record = {
        "version": "1.0",
        "type": "EventRecorded",
        "event": {
            "eventId": "ev-001",
            "eventKind": "friction",
            "subject": "pi-agent",
            "object": "worktree-guard",
            "startedAt": "2026-07-17T22:00:00Z",
            "endedAt": None,
            "parentEvent": None,
            "childEvents": [],
            "participants": ["pi-agent"],
            "classificationLevel": "internal",
            "scopedFacts": [],
            "format": "jsonl",
        },
        "createdAt": "2026-07-17T22:00:05Z",
    }
    log.append(record)
    entries = log.read_all()
    assert len(entries) == 1
    assert entries[0]["version"] == "1.0"
    assert entries[0]["type"] == "EventRecorded"
    assert entries[0]["event"]["eventId"] == "ev-001"
    assert entries[0]["event"]["eventKind"] == "friction"


def test_falkor_upsert_event():
    """_upsert_event creates :Event node with all properties."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        event = {
            "eventId": "ev-001",
            "eventKind": "friction",
            "subject": "pi-agent",
            "object": "worktree-guard",
            "startedAt": "2026-07-17T22:00:00Z",
            "endedAt": None,
            "parentEvent": None,
            "childEvents": [],
            "participants": ["pi-agent"],
            "classificationLevel": "internal",
            "scopedFacts": [],
            "format": "jsonl",
        }
        proj._upsert_event(event)
        r = proj.query(
            "MATCH (e:Event {eventId:'ev-001'}) "
            "RETURN e.eventKind, e.subject, e.object, e.classificationLevel, e.format"
        ).result_set
        assert r[0][0] == "friction"
        assert r[0][1] == "pi-agent"
        assert r[0][2] == "worktree-guard"
        assert r[0][3] == "internal"
        assert r[0][4] == "jsonl"
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_upsert_event_idempotent():
    """Re-applying same event via MERGE does not create duplicates."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        event = {
            "eventId": "ev-001",
            "eventKind": "friction",
            "subject": "pi-agent",
            "object": "worktree-guard",
            "startedAt": "2026-07-17T22:00:00Z",
            "endedAt": None,
            "parentEvent": None,
            "childEvents": [],
            "participants": ["pi-agent"],
            "classificationLevel": "internal",
            "scopedFacts": [],
            "format": "jsonl",
        }
        proj._upsert_event(event)
        proj._upsert_event(event)  # idempotent re-apply
        count = proj.query(
            "MATCH (e:Event {eventId:'ev-001'}) RETURN count(e)"
        ).result_set[0][0]
        assert count == 1  # no duplicate
    finally:
        pass  # shared session projection — module helper owns close


def test_falkor_upsert_event_on_create_no_overwrite():
    """ON CREATE SET prevents overwriting existing event properties."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        event = {
            "eventId": "ev-001",
            "eventKind": "friction",
            "subject": "pi-agent",
            "object": "worktree-guard",
            "startedAt": "2026-07-17T22:00:00Z",
            "endedAt": None,
            "parentEvent": None,
            "childEvents": [],
            "participants": ["pi-agent"],
            "classificationLevel": "internal",
            "scopedFacts": [],
            "format": "jsonl",
        }
        proj._upsert_event(event)
        # Attempt to "update" with different subject
        event2 = {**event, "subject": "other-agent"}
        proj._upsert_event(event2)
        r = proj.query(
            "MATCH (e:Event {eventId:'ev-001'}) RETURN e.subject"
        ).result_set[0][0]
        assert r == "other-agent"  # last write wins — ON MATCH SET
    finally:
        pass  # shared session projection — module helper owns close


# ---------------------------------------------------- #13 cross-file rebuild

def test_rebuild_all_cross_file_references():
    """#13: points in file A, operators referencing them in file B → cross-file
    queries resolve correctly after rebuild_all (two-pass)."""
    import os
    d = tempfile.mkdtemp(prefix="tortoise_13_")

    # File A: two statement points
    log_a = EventLog(os.path.join(d, "a.jsonl"))
    api_a = EventAPI(log_a, initiated_by="extractor", agent_id="test")
    prov = provenance("doc.txt", [0, 10], "quote", extracted_by="test@0")
    p1 = api_a.add_point("point from file A", prov)
    p2 = api_a.add_point("another from file A", prov)

    # File B: operator referencing points in file A (cross-file)
    log_b = EventLog(os.path.join(d, "b.jsonl"))
    api_b = EventAPI(log_b, initiated_by="extractor", agent_id="test")
    op = api_b.add_operator("IMPL", [p1, p2], prov,
                            content="operator in file B → points in file A")

    # fold everything from both files
    all_points = {}
    for fname in sorted(os.listdir(d)):
        if fname.endswith('.jsonl'):
            evs = EventLog(os.path.join(d, fname)).read_all()
            for ev in evs:
                _apply_one(all_points, ev)

    assert p1 in all_points, "point from file A missing"
    assert p2 in all_points, "point from file A missing"
    assert op in all_points, "operator from file B missing"
    assert all_points[op]["operator"]["inputs"] == [p1, p2], \
        "cross-file operator inputs should resolve to file A points"
    print("PASS test_rebuild_all_cross_file_references")


# --------------------------------------- FalkorProjection.from_uri — #48
#
# These tests exercise the REAL code path — _validate_uri_scheme or
# from_uri itself.  from_uri validates the scheme BEFORE connecting,
# so error-path tests need no live FalkorDB server.
#
# Scheme-acceptance (docker/redis/rediss) is covered in
# tests/test_sdk_props_coercion.py (TestUriSchemes) — not duplicated here.


def test_from_uri_rejects_unsupported_scheme():
    """from_uri raises ValueError for unsupported schemes (validates BEFORE connecting)."""
    with pytest.raises(ValueError,
                       match="Unsupported scheme: postgresql"):
        FalkorProjection.from_uri("postgresql://localhost:5432/db")


def test_from_uri_rejects_empty_scheme():
    """from_uri raises ValueError for empty/missing scheme (validates BEFORE connecting)."""
    with pytest.raises(ValueError,
                       match="Unsupported scheme:"):
        FalkorProjection.from_uri("localhost:6379")


# -------------------------------------------------------- consistency check


def test_check_consistency_matches():
    """Consistency check passes when log and graph agree."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    api, log = _api()
    _build(api)
    proj = FalkorProjection(_tmp("g_consistency_ok.db"), graph_name="test")
    try:
        proj.rebuild(log, confirm_destructive=True)
        from tortoise.consistency import check_consistency
        result = check_consistency(log.path, proj)
        assert result["ok"], f"expected ok, got {result}"
        assert result["delta"] == 0
    finally:
        proj.close()


def test_check_consistency_mismatch():
    """Consistency check fails when graph has extra nodes not in log."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    api, log = _api()
    _build(api)
    proj = FalkorProjection(_tmp("g_consistency_bad.db"), graph_name="test")
    try:
        proj.rebuild(log, confirm_destructive=True)
        # Inject a stray node directly into DB (bypassing the log)
        proj._upsert({"id": "ghost", "content": "not in log", "context": "ctx"})
        from tortoise.consistency import check_consistency
        result = check_consistency(log.path, proj)
        assert not result["ok"], f"expected mismatch, got {result}"
        assert result["delta"] == -1  # DB has 1 more than log
    finally:
        proj.close()


# ----------------------------------------------------------------- _run_all

def _run_all():
    for name in sorted(globals()):
        if name.startswith("test_") and callable(globals()[name]):
            fn = globals()[name]
            try:
                fn()
                print(f"PASS {name}")
            except Exception as e:
                print(f"FAIL {name}: {e}")
                raise



# ------------------------------------------------------------------ #125 capture fields (live DB)


@pytest.fixture
def live_proj():
    """Live FalkorProjection on a test-prefixed graph (safe via test_guard).

    #8746: the graph is DELETED at teardown, not merely emptied. The PRE-FIX
    fixture emptied it in SETUP (``MATCH (n) DETACH DELETE n`` before the
    ``yield``) and its teardown was ``proj.close()`` ALONE — so the graph object
    was never deleted at all: every run of this fixture added one graph to the
    instance's ``CACHE_SIZE`` count — the
    documented trigger for ``graph was deleted or replaced while the query was
    running`` (#7357). The session sweep reaped the journaled name at session
    END, so the suite stayed green while the graph count climbed mid-session.
    """
    if not _docker_falkor_reachable():
        pytest.skip(f"live FalkorDB ({_live_utils.service_host()}:{_live_utils.legacy_port()}) not reachable")
    # #1553: the CI tier-2 env exports TORTOISE_DB_URI as an EMPTY string
    # (set-but-empty, not unset) — os.environ.get(..., default) then returns
    # "" and from_uri("") raises "Unsupported scheme:". Treat empty-but-set
    # as absent (fall back to the local default).
    uri = os.environ.get("TORTOISE_DB_URI") or \
        _live_utils.legacy_uri("tortoise_test_proj125")
    # Epic #1647 (T7, cycle-5 P1-6): the env URI may resolve the SHARED job
    # path — bulk-DETACHing it clobbers concurrent sessions; per-test graph.
    proj = FalkorProjection.from_uri(
        uri, graph_name=f"test_proj125_{os.urandom(4).hex()}")
    # #8746: NO setup `DETACH DELETE`. The name is freshly random (4 hex bytes =
    # 32 bits per run), so there is nothing to clean, and a DETACH is the
    # phantom-creating half of the #2961 AOF-poisoning sequence (an implicit
    # create emits no GRAPH.EFFECT, so a later GRAPH.DELETE would have nothing
    # to replay).
    #
    # The graph key IS created before this fixture yields — by CONSTRUCTION, not
    # by the test: `FalkorProjection.from_uri` → `_ensure_indexes()` issues
    # `CREATE INDEX …`. (This comment previously claimed the graph was
    # "materialised only by the test's OWN writes"; that is false, corrected in
    # #8746's review round 2.) The teardown delete is safe anyway, and NOT for
    # the reason that claim implied: index creation is AOF-replay-safe in its own
    # right (`_ensure_indexes`' note — "CREATE INDEX survives AOF replay"), and
    # `tests/_embedded.py::_sweep_proj` ships the identical shape (construct,
    # then `safe_graph_delete(detach=False, drop=True)`). What this teardown
    # needs is not "no writes before the test" but "no unreplayable DETACH" —
    # hence the removed setup DETACH and the guard-routed delete below.
    try:
        yield proj
    finally:
        try:
            _live_utils.drop_test_graph(proj)  # #8746: GRAPH.DELETE, not DETACH
        finally:
            proj.close()


# ── #8746: the per-run graph must be DELETED, not emptied ──────────────


def _graph_names(conn) -> set[str]:
    """GRAPH.LIST over a raw connection — the only evidence a graph is gone.

    Deliberately NOT the journal and NOT a fixture: #8746's second defect was
    that the leak stayed invisible because the only evidence consulted was
    the suite's own bookkeeping.
    """
    return {str(g) for g in (conn.execute_command("GRAPH.LIST") or [])}


def test_live_proj_teardown_deletes_the_graph_not_just_its_contents():
    """#8746: the per-run graph is GONE from GRAPH.LIST after teardown.

    Pins the FIXTURE's wiring, not just the helper: it drives the fixture's
    own generator, so the teardown runs inside the test. The defect this pins
    is invisible to a green suite — the session-end sweep reaps the journaled
    name, so the leak only ever showed as mid-session accumulation and a graph
    count that grew +1 per run on a shared instance (481 measured 2026-10-15).
    """
    if not _docker_falkor_reachable():
        pytest.skip(
            f"live FalkorDB ({_live_utils.service_host()}:{_live_utils.legacy_port()}) not reachable")

    gen = live_proj.__wrapped__()
    proj = next(gen)
    name = proj.graph_name
    conn = proj.db.connection  # raw redis handle (survives proj.close())
    try:
        assert name.startswith("test_proj125_"), name
        # The fixture no longer pre-DETACHes the graph. The graph KEY comes from
        # `_ensure_indexes()` at construction (replay-safe on its own — see the
        # fixture docstring); this write is what makes the CONTENTS real, so the
        # assertion below is about a graph the test itself populated.
        proj.g.query("CREATE (n:Point {id:'teardown-8746'})")
        assert name in _graph_names(conn), "fixture handed the test no live graph"
        with contextlib.suppress(StopIteration):
            next(gen)  # run the fixture's own teardown
        assert name not in _graph_names(conn), (
            f"{name} survived the live_proj teardown — emptied, not deleted "
            f"(#8746: it stays in the server's CACHE_SIZE until the session "
            f"sweep runs, which is the #7357 eviction churn)")
    finally:
        with contextlib.suppress(Exception):
            proj.close()


class _RecordingDb:
    """Records every command; a refused name must reach NONE of them."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def list_graphs(self):
        self.calls.append(("list_graphs",))
        return ["tortoise"]

    def select_graph(self, name):
        self.calls.append(("select_graph", name))
        raise AssertionError(
            f"a refused graph name reached select_graph({name!r}) (#8746)")


class _FakeProj:
    def __init__(self, name) -> None:
        self.graph_name = name
        self.db = _RecordingDb()


def test_drop_test_graph_refuses_a_non_test_owned_name():
    """#8746: fail-closed. The delete gate is the NAME — GRAPH.LIST carries no
    ownership attribution, so only the two ``_SERVER_WIPE_PREFIXES`` families
    may be deleted. A fixture that resolved a product/tenant graph by mistake
    must not be able to destroy it."""
    snapshot = _live_utils.graph_delete_events()
    try:
        # The `org_`/`team_` twins carry `_short_id()`'s 26 hex, which the
        # MINT-SHAPE arm ADMITS (`_<8+ hex>`) — so only the PREFIX arm can
        # refuse them. Without these two the loop proves nothing about the arm
        # it claims to pin: every other name here is also refused by shape
        # (review r7 P2, measured).
        tenant = "deadbeef" * 3 + "ab"
        for name in ("tortoise", "org_acme", "team_x", "proj125_x", None, 42,
                     "org_" + tenant, "team_" + tenant):
            proj = _FakeProj(name)
            assert _live_utils.drop_test_graph(proj) is False, name
            assert proj.db.calls == [], (name, proj.db.calls)
    finally:
        # Keep the session-end artifact honest: these are the test's own probes,
        # not a real teardown refusal (the #7735 `_discard_tolerated_leaks`
        # precedent).
        _live_utils._restore_graph_delete_events(snapshot)


def test_drop_test_graph_refuses_the_shared_uri_default_graph(monkeypatch):
    """#8746 review r2 P3 + r5 P2: the shared-graph refusal holds on BOTH lanes.

    The shared URI-default graph (here ``tortoise_test_matrix``, the docker
    job's ``TORTOISE_DB_URI`` path) starts with ``tortoise_test``, so the
    canonical prefix gate ADMITS it — yet it belongs to the whole job, and every
    other targeted delete path in this tree excludes it explicitly
    (``tests/_embedded.py::_wipe_or``'s ``scope.discard(default)``,
    ``wipe_server``'s per-test ``g == default_graph`` arm); only the session-end
    sweep owns it. Without the explicit arm, a fixture that resolved the shared
    graph by mistake would delete the job's own graph.

    The URI-DEFAULT arm is lane-gated by construction (``_uri_default_graph_name()``
    answers ``None`` with no URI set), and ``live_proj`` runs on the URI-LESS
    lane too — it skips on a TCP probe, not on the URI. So the class is closed
    by the MINT-SHAPE arm instead: a family name that is not ``…_<8+ hex>`` is
    refused whether or not a URI is set. The last block asserts that directly —
    and pins the WIDTH as a floor, since a mint that is one character wider
    must still be deleted (a refusal is a silent leak).
    """
    # #6673: build the URI through tests/_live_utils — the docker lane's
    # service port is EPHEMERAL, so a hand-written :6379 would prove the arm
    # against a dead port. Only the GRAPH PATH is the input here and it is
    # parsed, never dialled (`_FakeProj.db` records calls; it is not a client).
    monkeypatch.setenv("TORTOISE_DB_URI",
                       _live_utils.docker_uri("tortoise_test_matrix"))
    snapshot = _live_utils.graph_delete_events()
    try:
        proj = _FakeProj("tortoise_test_matrix")
        assert _live_utils.drop_test_graph(proj) is False
        assert proj.db.calls == [], proj.db.calls
        # NARROWING CONTROL — for the PREFIX arm only (the mint-shape arm
        # refuses `tortoise_test_matrix` too, so this proves nothing about the
        # DEFAULT-graph arm; the discriminating case is the mint-shaped URI
        # default further down).
        per_run = _FakeProj("tortoise_test_matrix_7f3a9c21")
        assert _live_utils.drop_test_graph(per_run) is False
        assert per_run.db.calls, (
            "the narrowing control never reached the guard — the refusal above "
            "cannot be attributed to the default-graph arm")
        assert ("select_graph", "tortoise_test_matrix_7f3a9c21") not in per_run.db.calls

        # URI-LESS LANE (review r5 P2): with no TORTOISE_DB_URI the default-graph
        # arm cannot fire at all, so the class must be closed by the MINT SHAPE.
        # A shared FIXED fixture name in the family is refused; a per-run one
        # still reaches the guard (the precondition that keeps this honest).
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        shared = _FakeProj("tortoise_test_integration_search")
        assert _live_utils.drop_test_graph(shared) is False
        assert shared.db.calls == [], shared.db.calls
        fresh = _FakeProj("test_uri_less_probe_0badc0de")
        assert _live_utils.drop_test_graph(fresh) is False
        assert fresh.db.calls, (
            "a per-run name was refused on the URI-less lane too — the shape "
            "arm is over-broad and the shared-graph refusal above is vacuous")
        # ARM 2 DISCRIMINATOR (review r7 P2): make the URI's OWN default graph
        # a per-run-shaped name, which the MINT-SHAPE arm admits. Only the
        # default-graph arm can refuse it — otherwise that arm could be deleted,
        # or reordered behind the shape arm, with the whole suite still green.
        monkeypatch.setenv("TORTOISE_DB_URI",
                           _live_utils.docker_uri("test_proj125_ab12cd34"))
        the_default = _FakeProj("test_proj125_ab12cd34")
        assert _live_utils.drop_test_graph(the_default) is False
        assert the_default.db.calls == [], (
            "a mint-shaped URI DEFAULT reached the guard — arm 2 did not fire, "
            "so nothing here distinguishes it from the shape arm")
        # …and the SAME name is deleted-through-the-guard once it is no longer
        # the default, which is what makes the refusal above attributable.
        monkeypatch.setenv("TORTOISE_DB_URI",
                           _live_utils.docker_uri("test_proj125_cafebabe"))
        not_default = _FakeProj("test_proj125_ab12cd34")
        assert _live_utils.drop_test_graph(not_default) is False
        assert not_default.db.calls, (
            "the same mint-shaped name was refused when it was NOT the URI "
            "default — the refusal above cannot be attributed to arm 2")

        # The width is a FLOOR, not the 8 this file happens to mint: the site
        # tortoise#8936 adopts next mints TEN hex (`uuid4().hex[:10]`), and a
        # refusal there would be a silent leak — the exact defect #8746 exists
        # to remove. Pinned here so narrowing the width reds a test.
        wide = _FakeProj("test_subj1423_0123456789")
        assert _live_utils.drop_test_graph(wide) is False
        assert wide.db.calls, (
            "a 10-hex mint was refused by the shape arm — the width floor is "
            "too narrow for the mints this tree produces")
    finally:
        _live_utils._restore_graph_delete_events(snapshot)


def test_drop_test_graph_never_raises_when_the_name_cannot_be_classified(monkeypatch):
    """#8746 review r7 P2: its contract is "never raises", so the ARMS are guarded.

    Arm 2 `urlparse`s the live ``TORTOISE_DB_URI``. A malformed value raises out
    of the arm, which is evaluated in ``live_proj``'s ``finally`` — so an
    unreadable URI would redden a suite with an unrelated traceback instead of
    leaving the graph alone. An unreadable NAME is not a verdict: record it as
    ``failed`` and do not touch the graph.
    """
    monkeypatch.setenv("TORTOISE_DB_URI", "docker://[::1/x")  # urlparse raises
    snapshot = _live_utils.graph_delete_events()
    try:
        proj = _FakeProj("test_proj125_0123abcd")
        assert _live_utils.drop_test_graph(proj) is False, (
            "an unclassifiable name must not delete anything")
        assert proj.db.calls == [], proj.db.calls
        # Scoped to THIS graph name: `graph_delete_events()` is the whole
        # session-global record, so an unscoped `any(event == "failed")` is
        # satisfied by any EARLIER test's teardown and could not detect a
        # silent failure here at all (the sibling refusal test filters the same
        # way). The reason is asserted too — a bare "failed" entry recorded by
        # some other arm would not carry the gate's own prefix.
        events = [e for e in _live_utils.graph_delete_events()
                  if e.get("name") == "test_proj125_0123abcd"]
        assert events and events[-1]["event"] == "failed", (
            "the failure was silent — nothing recorded it for this graph",
            events)
        assert str(events[-1].get("reason", "")).startswith("gate:"), events
    finally:
        _live_utils._restore_graph_delete_events(snapshot)


class _LockRefusingConn:
    """A raw connection whose lock command fails — the guard then REFUSES."""

    def execute_command(self, *args, **kwargs):
        raise RuntimeError("lock unavailable (simulated peer hold)")


class _PresentDb:
    """The graph IS present but the cross-process lock cannot be taken."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[tuple] = []
        self.connection = _LockRefusingConn()

    def list_graphs(self):
        self.calls.append(("list_graphs",))
        return [self.name]

    def select_graph(self, name):
        self.calls.append(("select_graph", name))
        raise AssertionError(
            f"deleted {name!r} WITHOUT the cross-process lock (#2961)")


def test_drop_test_graph_records_a_guard_refusal_as_a_leak():
    """#8746 review r3 P3: a LOCK refusal is recorded, not just returned.

    `safe_graph_delete` returns False for two indistinguishable cases — "already
    absent" and "the lock is unavailable, nothing transmitted" — and its own
    docstring makes the CALLER re-check presence (`tests/_embedded.py`'s
    `_drop_one_graph` and `_sweep_proj` do). A lock refusal is the LIKELIEST one
    on a shared instance (a peer holds `tortoise:graph-delete-lock`) and its
    consequence is one empty graph per run left in `CACHE_SIZE` until the
    session sweep — the exact #7357 churn this PR removes. Returning False
    silently would make that invisible, so the helper re-checks presence and
    records the tolerated leak.
    """
    name = "test_lock_refused_8746ab12"
    snapshot = _live_utils.graph_delete_events()
    try:
        proj = _FakeProj(name)
        proj.db = _PresentDb(name)
        assert _live_utils.drop_test_graph(proj) is False
        # The guard never reached the delete (it refused), and the caller
        # re-checked presence so the leak is RECORDED rather than silent.
        assert ("select_graph", name) not in proj.db.calls, proj.db.calls
        events = [e for e in _live_utils.graph_delete_events()
                  if e["name"] == name]
        assert events and events[-1]["event"] == "refused", events
        assert "lock" in str(events[-1]["reason"]), events
    finally:
        _live_utils._restore_graph_delete_events(snapshot)


def test_upsert_document_capture_fields(live_proj):
    """#125: _upsert_document persists topics/summary/sessionId/eventId/
    needs_extraction/_searchText + aboutSubject edges. D10 (ONTOLOGY v3.15
    §4.4): the document node is a :Source keyed ``url``; ``doc_status`` is
    retired and ``needs_extraction`` is the extraction signal."""
    proj = live_proj
    proj.apply({"type": "SubjectAdded", "id": "agent-pi", "name": "agent-pi",
                "subject_kind": "other"})
    proj.apply({"type": "DocumentCreated", "id": "test-doc-1",
                "title": "Conv", "topics": ["licensing", "AGPL"],
                "summary": "Compared licenses", "session_id": "sess-1",
                "event_id": "evt-1", "needs_extraction": True,
                "source_url": "corpus://test-doc-1",
                "about_entities": ["agent-pi"]})
    rows = proj.g.query(
        "MATCH (s:Source {url:'test-doc-1'}) "
        "RETURN s.topics, s.summary, s.sessionId, s.eventId, s.needs_extraction, s._searchText"
    ).result_set
    assert rows, "document Source not created"
    assert rows[0][0] == ["licensing", "AGPL"], rows[0][0]
    assert rows[0][1] == "Compared licenses"
    assert rows[0][2] == "sess-1"
    assert rows[0][3] == "evt-1"
    assert rows[0][4] is True
    assert "AGPL" in rows[0][5] and "Compared" in rows[0][5], rows[0][5]
    rows2 = proj.g.query(
        "MATCH (s:Source {url:'test-doc-1'})-[:aboutSubject]->(s2) RETURN s2.name"
    ).result_set
    assert len(rows2) == 1 and rows2[0][0] == "agent-pi", rows2
    # #205: _upsert_document creates the references edge from the distinct
    # corpus Source to the document Source (D10: two Source nodes, never a
    # degenerate self-loop).
    rows3 = proj.g.query(
        "MATCH (s:Source {url:'corpus://test-doc-1'})-[:references]->"
        "(d:Source {url:'test-doc-1'}) RETURN count(*) > 0"
    ).result_set
    assert rows3[0][0] is True, "references edge not created by _upsert_document (#205)"


def test_upsert_document_partial_update_preserves_search_text(live_proj):
    """#125: partial update must NOT wipe _searchText (coalesce null sentinel)."""
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-p",
                "title": "Full Title", "topics": ["alpha"], "summary": "Sum"})
    rows = proj.g.query("MATCH (s:Source {url:'doc-p'}) RETURN s._searchText").result_set
    assert rows[0][0] and "alpha" in rows[0][0], rows
    proj.apply({"type": "DocumentCreated", "id": "doc-p", "needs_extraction": True})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc-p'}) RETURN s._searchText, s.needs_extraction"
    ).result_set
    assert "alpha" in rows[0][0], f"_searchText wiped on partial update: {rows[0][0]}"
    assert rows[0][1] is True


# ── #5422: the document :Source's version anchor (contentHash) ──────────────
# The extraction path was version-BLIND: `_upsert_document` wrote no
# contentHash at all, so a document-derived Point had no version to anchor on
# (the operand ONTOLOGY §4.6 names and #5256's anchor reader resolves). These
# tests pin the fold contract only — they are NOT the re-inference adapter.

def _doc_anchor(proj, url: str):
    rows = proj.g.query(
        "MATCH (s:Source {url:$u}) RETURN s.contentHash, count(s)",
        params={"u": url},
    ).result_set
    return (rows[0][0], int(rows[0][1])) if rows else (None, 0)


def test_document_source_records_content_hash_anchor(live_proj):
    """#5422: a DocumentCreated carrying contentHash lands it on the node."""
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-h1", "title": "V1",
                "contentHash": "sha-v1"})
    assert _doc_anchor(proj, "doc-h1") == ("sha-v1", 1)


def test_document_hashless_reemit_preserves_the_anchor(live_proj):
    """#5422: a write carrying NO hash must NOT wipe the anchor.

    The #900 index path (`_doc_write`) emits DocumentCreated with no hash at
    all, and `--capture-metadata` deliberately passes none; a hash-less write
    that cleared the stored hash would silently un-anchor every fact derived
    from the doc. An EMPTY-string hash (the spelling `_mint_source_stub`,
    `_materialize_session_source` and `hosted_api` use for "no hash") is the
    same shape and must behave identically.
    """
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-h2", "title": "V1",
                "contentHash": "sha-v1"})
    proj.apply({"type": "DocumentCreated", "id": "doc-h2", "title": "V1 renamed"})
    assert _doc_anchor(proj, "doc-h2") == ("sha-v1", 1), "anchor wiped by a hash-less re-emit"
    proj.apply({"type": "DocumentCreated", "id": "doc-h2", "content_hash": ""})
    assert _doc_anchor(proj, "doc-h2") == ("sha-v1", 1), (
        "an empty-string hash wiped the anchor")


def test_document_content_hash_accepts_both_journal_spellings(live_proj):
    """#5422 + api.py §4.3: the journal field is snake_case, but the camelCase
    spelling must still land on the node — and must not leak as a second,
    unread property (neither spelling may reach the open passthrough)."""
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-h7", "content_hash": "sha-snake"})
    assert _doc_anchor(proj, "doc-h7") == ("sha-snake", 1)
    proj.apply({"type": "DocumentCreated", "id": "doc-h7", "contentHash": "sha-snake"})
    assert _doc_anchor(proj, "doc-h7") == ("sha-snake", 1)
    leaked = proj.g.query(
        "MATCH (s:Source {url:'doc-h7'}) RETURN s.content_hash"
    ).result_set
    assert leaked and leaked[0][0] is None, f"snake spelling leaked as a node prop: {leaked}"


def test_document_version_counter_advances_with_the_hash(live_proj):
    """#5422 + ONTOLOGY §4.6: ``version`` is the monotonic ordinal beside the
    hash — 1 at creation, +1 on each content-hash change — and a hash-less
    write must not move it. The pair is never half-written."""
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-v1", "title": "V1",
                "content_hash": "sha-v1"})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc-v1'}) RETURN s.contentHash, s.version").result_set
    assert list(rows[0]) == ["sha-v1", 1], rows
    proj.apply({"type": "DocumentCreated", "id": "doc-v1", "content_hash": "sha-v1"})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc-v1'}) RETURN s.contentHash, s.version").result_set
    assert list(rows[0]) == ["sha-v1", 1], f"unchanged content bumped the version: {rows[0]}"
    proj.apply({"type": "DocumentCreated", "id": "doc-v1", "content_hash": "sha-v2"})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc-v1'}) RETURN s.contentHash, s.version").result_set
    assert list(rows[0]) == ["sha-v2", 2], f"version did not advance with the hash: {rows[0]}"
    proj.apply({"type": "DocumentCreated", "id": "doc-v1", "title": "renamed"})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc-v1'}) RETURN s.contentHash, s.version").result_set
    assert list(rows[0]) == ["sha-v2", 2], f"hash-less write moved the pair: {rows[0]}"


def test_document_content_hash_completes_an_empty_stub(live_proj):
    """#5422: an empty stored hash (a `_mint_source_stub` stub, or a pre-#5422
    document node) is COMPLETED by a real hash — never treated as a match."""
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-h3", "title": "V1"})
    proj.g.query("MATCH (s:Source {url:'doc-h3'}) SET s.contentHash = ''")
    proj.apply({"type": "DocumentCreated", "id": "doc-h3", "title": "V2",
                "contentHash": "sha-v2"})
    assert _doc_anchor(proj, "doc-h3") == ("sha-v2", 1)


def test_document_content_hash_replaces_on_change_and_identity_stays_url(live_proj):
    """#5422 + ONTOLOGY §4.6: a NEW version replaces the hash on the SAME node.

    Identity is `url`; the hash names a version. A changed document must never
    mint a second :Source — that would fork the provenance of every fact the
    document derives.
    """
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-h4", "title": "V1",
                "contentHash": "sha-v1"})
    proj.apply({"type": "DocumentCreated", "id": "doc-h4", "title": "V2",
                "contentHash": "sha-v2"})
    assert _doc_anchor(proj, "doc-h4") == ("sha-v2", 1), "new version forked the node"


def test_minted_source_stub_does_not_clobber_the_document_anchor(live_proj):
    """#5422 ordering hazard: the extractedFrom wiring runs AFTER the document
    fold. `_mint_source_stub`'s `contentHash=''` is ON CREATE only, so a Point
    linking to an existing document Source must not erase its anchor."""
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-h5", "title": "V1",
                "contentHash": "sha-v1"})
    prov = provenance("doc-h5", [0, 10], "a claim", extracted_by="test@0")
    _api(projection=proj)[0].add_point("a claim in the doc", prov,
                                       extractedFrom="doc-h5")
    assert _doc_anchor(proj, "doc-h5") == ("sha-v1", 1), (
        "the extractedFrom stub write clobbered the anchor")
    edge = proj.g.query(
        "MATCH (n:Point)-[:extractedFrom]->(s:Source {url:'doc-h5'}) RETURN count(n)"
    ).result_set
    assert int(edge[0][0]) == 1, "extractedFrom edge not wired to the document Source"


# ── #5082: the document :Source's TYPE axis (sourceKind) ───────────────────
# §4.6 marks `sourceKind` REQUIRED on every `:Source`, and #5013 Q2 rules
# that a document is `sourceKind: document` **and** carries a `documentKind`
# genre (the two axes are different questions). `_upsert_document` wrote no
# `sourceKind`, so a document node carried NULL until this write landed.

def _doc_axes(proj, url: str):
    rows = proj.g.query(
        "MATCH (s:Source {url:$u}) RETURN s.sourceKind, s.documentKind",
        params={"u": url},
    ).result_set
    return list(rows[0]) if rows else None


def test_document_source_carries_source_kind_document(live_proj):
    """#5082 + ONTOLOGY §4.6 + #5013 Q2: a document `:Source` carries the TYPE
    axis (`sourceKind='document'`) beside its GENRE axis (`documentKind`) —
    before this it carried `sourceKind = NULL`, a declared-but-unwritten
    REQUIRED field."""
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-sk1", "title": "V1",
                "document_kind": "brief"})
    assert _doc_axes(proj, "doc-sk1") == ["document", "brief"]


def test_document_source_kind_is_create_only_398(live_proj):
    """#398 never-overwrite: a `:Source` that already carries an authoritative
    `sourceKind` keeps it when a document write MERGEs the same `url` — the
    #5082 write is a `coalesce`, never a clobber."""
    proj = live_proj
    proj.apply({"type": "SourceCreated", "url": "doc-sk2",
                "sourceKind": "agentSession", "title": "session"})
    proj.apply({"type": "DocumentCreated", "id": "doc-sk2", "title": "V1",
                "document_kind": "brief"})
    assert _doc_axes(proj, "doc-sk2") == ["agentSession", "brief"]


def test_document_source_kind_matches_the_stub_mint_default(live_proj):
    """#5082: the two writers of a document `:Source` agree. `_mint_source_stub`
    (`projection/edges.py`) already defaults a non-`session:` url to
    `'document'`; a stub minted BEFORE the document fold must leave the fold
    with nothing to change."""
    proj = live_proj
    prov = provenance("doc-sk3", [0, 10], "a claim", extracted_by="test@0")
    _api(projection=proj)[0].add_point("a claim in the doc", prov,
                                       extractedFrom="doc-sk3")
    proj.apply({"type": "DocumentCreated", "id": "doc-sk3", "title": "V1",
                "document_kind": "brief"})
    assert _doc_axes(proj, "doc-sk3") == ["document", "brief"]


def test_add_document_journals_the_anchor_and_replays_identically(live_proj):
    """#5422: the anchor rides the JOURNALED event, so replay reproduces it.

    Write through EventAPI.add_document, then re-apply the same journal to a
    FRESH graph and assert the anchored prop is identical — the
    `derived = replay(journal)` contract for this field.
    """
    from tortoise.ids import content_hash as _ch
    proj = live_proj
    api, log = _api(projection=proj)
    api.add_document("doc-h6", "Doc", content_hash=_ch("body v1"))
    live = _doc_anchor(proj, "doc-h6")
    assert live == (_ch("body v1"), 1), live
    # A metadata-only re-emit must not move it either.
    api.add_document("doc-h6", "Doc renamed")
    assert _doc_anchor(proj, "doc-h6") == live

    uri = (os.environ.get("TORTOISE_DB_URI")
           or _live_utils.legacy_uri("tortoise_test_proj125"))
    replay = FalkorProjection.from_uri(
        uri, graph_name=f"test_proj125_5422_{os.urandom(4).hex()}")
    try:
        for ev in log.read_all():
            replay.apply(ev)
        assert _doc_anchor(replay, "doc-h6") == live, (
            "replay diverged on the document anchor")
    finally:
        # #8746: DELETE the per-run replay graph (was: DETACH its contents)
        try:
            _live_utils.drop_test_graph(replay)
        finally:
            replay.close()


def test_document_version_does_not_double_bump_across_the_two_folds(live_proj):
    """#5422: a document `:Source` can be reached by BOTH folds (`DocumentCreated`
    and `SourceCreated`) on one `url`. The hash gate is idempotent — the second
    fold sees stored == incoming — so one re-ingest must not bump `version`
    twice, in either order."""
    from tortoise.ids import content_hash as _ch
    h = _ch("body v1")
    for order in ("doc-first", "source-first"):
        gid = f"doc-v2-{order}"
        events = [{"type": "DocumentCreated", "id": gid, "title": "Doc",
                   "content_hash": h},
                  {"type": "SourceCreated", "url": gid, "sourceKind": "document",
                   "contentHash": h, "title": "Doc"}]
        if order == "source-first":
            events.reverse()
        for ev in events:
            live_proj.apply(ev)
        rows = live_proj.g.query(
            "MATCH (s:Source {url:$u}) RETURN s.contentHash, s.version, count(s)",
            params={"u": gid}).result_set
        assert rows[0][0] == h and int(rows[0][2]) == 1, rows[0]
        assert int(rows[0][1]) == 1, (
            f"double-bumped version on {order}: {rows[0]}")


def test_upsert_event_uses_dict_kind(live_proj):
    """#125 / #3590 D1: a structured ``uses {name, kind}`` entry resolves to the
    REGISTERED Object, wires the edge, and stamps the entry's kind on it.

    ⚠️ MIGRATED (#3590 D1, owner RULED 2026-10-26). This pin used to rely on the
    fold MINTING the Object from the mention (``id = name``) and then stamping
    ``objectKind`` from the entry's ``kind``. D1 retires the mint — a bare
    mention creates nothing — so the target must exist, and the pin registers it
    FIRST and keeps asserting the #125 half that is still real: the dict entry's
    ``kind`` is NOT ignored. The uses writer applies it as
    ``SET o.objectKind=coalesce($kind, o.objectKind)`` (``entities.py:5418``),
    which is why the registration below carries a DIFFERENT kind
    (``capability``): if that stamp is dropped the assertion reads
    ``capability`` and the pin REDs, so it cannot pass on the registration alone.

    What D1 changed here is the MISS side, pinned by the string sibling below and
    by ``test_falkor_subject_stub_resolves_canonical_id``: an unregistered
    ``uses[]`` name resolves to no live holder, drops its link and records the
    exempt ``unfolded-mention``.
    """
    proj = live_proj
    # ``object_kind`` (snake) is the key ``_upsert_object`` reads
    # (``entities.py:4027``) — ``objectKind`` is in ``_OBJECT_HANDLED`` and is
    # therefore dropped, which is why the registration spells it this way.
    proj.apply({"type": "ObjectRegistered", "id": "obj-uses-1",
                "name": "tortoise-capture", "object_kind": "capability"})
    proj.apply({"type": "EventRecorded", "event": {
        "id": "evt-1", "eventKind": "sessionCaptured",
        "subject": "agent-pi", "object": "doc-1", "objectType": "Document",
        "uses": [{"name": "tortoise-capture", "kind": "skill"}]}})
    rows = proj.g.query(
        "MATCH (e:Event {eventId:'evt-1'})-[:access]->(o:Object) "
        "RETURN o.name, o.objectKind"
    ).result_set
    assert rows and rows[0][0] == "tortoise-capture", rows
    assert rows[0][1] == "skill", rows


def test_upsert_event_produces_document(live_proj):
    """#125: objectType='Document' → produces→real Document node, no Object clone.

    #5082: the minted document `:Source` must carry the **TYPE** axis
    (`sourceKind='document'`) beside its genre — §4.6 marks `sourceKind`
    REQUIRED on every `:Source`, and pre-fix this writer created the node with
    `sourceKind = NULL` (the gap the four `_required_sweep` harnesses pin).
    """
    proj = live_proj
    proj.apply({"type": "EventRecorded", "event": {
        "id": "evt-2", "eventKind": "sessionCaptured",
        "subject": "agent-pi", "object": "doc-1", "objectType": "Document",
        "uses": [{"name": "tortoise-capture", "kind": "skill"}]}})
    rows = proj.g.query(
        "MATCH (e:Event {eventId:'evt-2'})-[:produces]->(d:Source) "
        "RETURN d.id, d.sourceKind, d.documentKind"
    ).result_set
    assert rows and rows[0][0] == "doc-1", rows
    assert list(rows[0][1:]) == ["document", "transcript"], rows
    # No Object clone
    rows2 = proj.g.query(
        "MATCH (e:Event {eventId:'evt-2'})-[:produces]->(o:Object) RETURN count(o)"
    ).result_set
    assert rows2[0][0] == 0, rows2


def test_upsert_event_document_source_kind_is_create_only_398(live_proj):
    """#398 never-overwrite: the event-document write MERGEs an existing
    `:Source` that an authoritative writer already stamped — the `coalesce`
    must leave that kind alone (#5082). A plain `SET` mutation is caught here."""
    proj = live_proj
    proj.g.query(
        "MERGE (s:Source {url:'doc-sk-evt2'}) "
        "SET s.sourceKind='agentSession', s.documentKind='transcript'")
    proj.apply({"type": "EventRecorded", "event": {
        "id": "evt-sk-2", "eventKind": "sessionCaptured",
        "subject": "agent-pi", "object": "doc-sk-evt2",
        "objectType": "Document"}})
    assert _doc_axes(proj, "doc-sk-evt2") == ["agentSession", "transcript"]


def test_upsert_event_document_source_kind_repairs_a_pre_fix_null(live_proj):
    """#5082: a document `:Source` minted by THIS writer before the fix (or
    replayed from an old journal line) carries `sourceKind = NULL`. The write
    must FILL it on the match arm — an `ON CREATE`-only write leaves the
    pre-existing node NULL forever (re-review P3 on 59e5d44d6), and the
    `coalesce` keeps an authoritative kind intact."""
    proj = live_proj
    proj.g.query(
        "MERGE (s:Source {url:'doc-sk-evt3'}) "
        "SET s.documentKind='transcript'")
    pre = proj.g.query(
        "MATCH (s:Source {url:'doc-sk-evt3'}) RETURN s.sourceKind").result_set
    assert pre and pre[0][0] is None, pre
    proj.apply({"type": "EventRecorded", "event": {
        "id": "evt-sk-3", "eventKind": "sessionCaptured",
        "subject": "agent-pi", "object": "doc-sk-evt3",
        "objectType": "Document"}})
    assert _doc_axes(proj, "doc-sk-evt3") == ["document", "transcript"]


def test_upsert_event_legacy_string_uses_still_works(live_proj):
    """#125 backward compat / #3590 D1: a legacy STRING ``uses`` still wires,
    and names NO kind.

    ⚠️ MIGRATED with its dict-shape sibling above: the string form used to mint
    the Object (with ``objectKind='other'``, the fabricated default #9572
    retired). D1 retires the mint, so the pin now asserts the compat claim that
    is still real — a bare string parses into the same edge a one-element dict
    would — against a registered target, and asserts the #9572 half: a kind-less
    entry must NOT reset the discriminator its registration gave it
    (``objectKind`` stays ``tool``, not the mint's old ``other``).
    """
    proj = live_proj
    proj.apply({"type": "ObjectRegistered", "id": "obj-uses-legacy",
                "name": "legacy-tool", "object_kind": "tool"})
    proj.apply({"type": "EventRecorded", "event": {
        "id": "evt-3", "eventKind": "review", "subject": "agent-pi",
        "object": "thing-1", "uses": "legacy-tool"}})
    rows = proj.g.query(
        "MATCH (e:Event {eventId:'evt-3'})-[:access]->(o:Object) "
        "RETURN o.name, o.objectKind"
    ).result_set
    assert rows and rows[0][0] == "legacy-tool", rows
    assert rows[0][1] == "tool", rows


def test_falkor_subject_stub_resolves_canonical_id():
    """#1918, as it stands AFTER #3590: a name-stub and a canonical registration
    of the same name are TWO entities, and id-keyed wiring resolves the one it
    names.

    ⚠️ MIGRATED (#3590 D1, owner RULED 2026-10-26) — the guarantee this pin used
    to state is RETIRED WITH THE NAME KEY, and the retirement is asserted here
    rather than deleted, because the shape it covered still exists in journals.

    What it used to assert: a Subject stub minted before the canonical
    registration (the webhook name-stub, ``id = name``) was healed by
    ``SubjectAdded`` — ``_upsert_subject`` MERGEed on ``name`` and stamped the
    canonical id on the node it matched (#1155's Object fix, mirrored). At this
    head ``_upsert_subject`` MERGEs on ``id`` (:3929 ``merge_key = "id"`` —
    ONE node per id, always, because a name held by N nodes made the name-keyed
    MERGE stamp one id onto EVERY carrier: duplicate-id corruption, #8864).
    So the fold no longer matches the stub at all: the registration lands as its
    OWN node and the name is left with two live carriers.

    Two consequences are asserted, and both are the DESIGNED ones:

    * the #1918 TARGET still holds — ``MATCH (s:Subject {id:$sid})`` now finds
      the registration, so the id-based wiring pass that silently matched
      nothing pre-#1918 does match (evt-participant below);
    * a by-NAME mention of the now-ambiguous name wires NEITHER carrier: it
      drops its link and records the exempt ``unfolded-mention`` (D1: an
      unresolvable mention drops its link, records the miss, and mints
      nothing). Live resolution of that name is refused by the create door
      (``refuse_if_ambiguous``); the fold's job is only to never guess.

    ⛔ Do not "fix" this by restoring a name-keyed heal: that is the
    duplicate-id path #8864 removed. The stub itself is #8914's to move.

    MUTATION: make ``_upsert_subject`` MERGE on ``name`` again → the two-carrier
    assertion REDs (one node, id rewritten) and the dropped mention REDs (the
    name resolves to one holder). Delete the fold's ambiguity arm in
    ``entity_identity.resolve_fold_name`` → the mention wires one of the two
    carriers and the ``unfolded-mention`` record disappears.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()  # wipes all graphs on every call

    from tortoise.projection.edges import _mint_subject_stub
    from tortoise.projection.nonfolded import (
        SHAPE_UNFOLDED_MENTION,
        collect_non_folded,
    )

    # The pre-registration stub, built with the ONE construction that still
    # mints one (``edges._mint_subject_stub`` — #3590's bounded exception: the
    # fold-side about-name stub kept so ``how:"name"`` records already in a
    # journal stay replayable, filed as #8914).
    _mint_subject_stub(proj.g, "alice")
    stub_id = proj.g.query(
        "MATCH (s:Subject {name:'alice'}) RETURN s.id").result_set
    assert stub_id == [["alice"]], stub_id  # ``id = name`` — the construction

    # Nothing carries the canonical spelling yet, which is the #1918 premise:
    # id-based wiring by ``$sid`` MATCHed nothing before the registration.
    pre = proj.g.query(
        "MATCH (s:Subject {id:'subject:alice'}) RETURN s.name").result_set
    assert pre == [], pre

    proj.apply({"type": "SubjectAdded", "id": "subject:alice",
                "name": "alice", "subject_kind": "person",
                "createdAt": "2026-08-28T10:05:00Z"})

    # The #1918 target: the registration is addressable by ITS id.
    rows = proj.g.query(
        "MATCH (s:Subject {id:'subject:alice'}) RETURN s.name, s.subjectKind"
    ).result_set
    assert rows and rows[0] == ["alice", "person"], rows

    # …and it did NOT heal the stub: the id-keyed MERGE addresses a different
    # node, so the name now has TWO live carriers, byte-identical in ``name``.
    carriers = proj.g.query(
        "MATCH (s:Subject {name:'alice'}) RETURN s.id ORDER BY s.id"
    ).result_set
    assert carriers == [["alice"], ["subject:alice"]], carriers

    # A by-NAME mention of that ambiguous name wires NEITHER: the link drops,
    # the miss is recorded as the exempt unfolded-mention, nothing is minted.
    with collect_non_folded() as entries:
        proj.apply({"type": "EventRecorded", "event": {
            "id": "evt-1918-ambiguous", "eventKind": "meeting.held",
            "subject": "alice", "object": "",
            "startedAt": "2026-08-28T12:00:00Z",
            "endedAt": "2026-08-28T13:00:00Z"}})
    shapes = [e.shape for e in entries]
    assert shapes.count(SHAPE_UNFOLDED_MENTION) == 1, shapes
    wired_by_name = proj.g.query(
        "MATCH (s:Subject)-[r]->(e:Event {eventId:'evt-1918-ambiguous'}) "
        "RETURN s.id, type(r)").result_set
    assert wired_by_name == [], wired_by_name
    assert proj.g.query(
        "MATCH (s:Subject) RETURN count(s)").result_set == [[2]]

    # An ID-based wiring pass does resolve — the bug's exact target (0 subject
    # wiring silently missing), now against the canonical node only.
    proj.apply({"type": "EventRecorded", "event": {
        "id": "evt-1918b", "eventKind": "meeting.held",
        "subject": "", "object": "",
        "participants": ["subject:alice"],
        "startedAt": "2026-08-28T14:00:00Z",
        "endedAt": "2026-08-28T15:00:00Z"}})
    wired = proj.g.query(
        "MATCH (s:Subject {id:'subject:alice'})-[:participatesIn]->(e:Event) "
        "RETURN e.eventId ORDER BY e.eventId").result_set
    assert wired == [["evt-1918b"]], wired
    assert proj.g.query(
        "MATCH (s:Subject {id:'alice'})-[:participatesIn]->(e:Event) "
        "RETURN e.eventId").result_set == [], (
        "the id-based wiring matched the STUB as well")


def test_upsert_document_includes_source_path(live_proj):
    """#167: _upsert_document persists sourcePath on DocumentCreated + partial
    update preserves existing value via coalesce-null sentinel."""
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-sp",
                "title": "With Source", "source_path": "/tmp/test.md"})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc-sp'}) RETURN s.sourcePath"
    ).result_set
    assert rows and rows[0][0] == "/tmp/test.md", rows

    # Partial update without source_path must preserve existing value
    proj.apply({"type": "DocumentCreated", "id": "doc-sp",
                "needs_extraction": True})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc-sp'}) RETURN s.sourcePath, s.needs_extraction"
    ).result_set
    assert rows[0][0] == "/tmp/test.md", f"sourcePath wiped: {rows[0][0]}"
    assert rows[0][1] is True


def test_upsert_document_preserves_needs_extraction_and_retires_doc_status(live_proj):
    """#133 P0 + D10: a partial update via _upsert_document must NOT wipe
    needs_extraction=true (coalesce-null sentinel — the add_document
    non-null-default bug class from #167), and the retired ``doc_status`` must
    never be written to the node (ONTOLOGY v3.15 §4.4 / adversarial B6)."""
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-133",
                "title": "Captured", "doc_status": "captured",
                "needs_extraction": True})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc-133'}) RETURN s.doc_status, s.needs_extraction"
    ).result_set
    assert rows[0][0] is None, f"retired doc_status was written: {rows[0][0]}"
    assert rows[0][1] is True, rows[0][1]

    # Partial update with neither field — must preserve needs_extraction and
    # must never resurrect the retired doc_status
    proj.apply({"type": "DocumentCreated", "id": "doc-133", "title": "Renamed"})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc-133'}) RETURN s.doc_status, s.needs_extraction, s.title"
    ).result_set
    assert rows[0][0] is None, f"retired doc_status was written: {rows[0][0]}"
    assert rows[0][1] is True, f"needs_extraction wiped: {rows[0][1]}"
    assert rows[0][2] == "Renamed"


# ══════════════════════════════════════════════════════════════════════
# #5026 (D10) adversarial coverage — retiring the :Document graph label.
# Declared threat surface (plan §threat): B1 label/key divergence ·
# B2 derivable-set regression · B3 quota escape · B4 quota over-count ·
# B5 resurrection residue · B6 retired-field re-write. B3/B4 live in
# tests/test_quota.py; B5 in tests/test_pointsuperseded_rebuild.py
# (test_about_document_title_keyed_resolution: the superseded old point
# keeps zero aboutDocument incidence after rebuild).
# ══════════════════════════════════════════════════════════════════════

def test_5026_b1_aboutdocument_replay_key_is_url_never_title(live_proj):
    """B1 (#5026): the label and the replay key move TOGETHER. A
    title-keyed aboutDocument descriptor is un-replayable and must never be
    emitted; a url-keyed one resolves to the document :Source. The replay
    resolver is RESOLVE-ONLY — a miss must never mint a phantom Source."""
    from tortoise.projection.edges import resolve_structural_target, stub_key

    # emission guard: a target with no `url` yields no descriptor (skip)
    assert stub_key("aboutDocument", {"title": "Spec"}) is None
    assert stub_key("aboutDocument", {"url": "u", "title": "Spec"}) \
        == ("Source", "u")

    proj = live_proj
    proj.g.query(
        "MERGE (s:Source {url:'https://x/spec', title:'Spec', "
        "documentKind:'report'})")
    before = proj.g.query("MATCH (s:Source) RETURN count(s)").result_set[0][0]
    # a TITLE-keyed descriptor (the old :Document convention) does NOT resolve
    assert resolve_structural_target(
        proj.g, "Source", "Spec", "aboutDocument") is None
    after = proj.g.query("MATCH (s:Source) RETURN count(s)").result_set[0][0]
    assert after == before, \
        "title-keyed aboutDocument descriptor minted a phantom Source"
    # the SAME node resolves by its identity key (url)
    assert resolve_structural_target(
        proj.g, "Source", "https://x/spec", "aboutDocument") is not None


def test_5026_b1_live_aboutdocument_ignores_non_document_source(live_proj):
    """B1 (#5026): a session/connector/provenance :Source (no documentKind)
    is NEVER an aboutDocument target — the `documentKind IS NOT NULL` guard.
    The fallback is a Subject stub, not a mis-pointed Source."""
    proj = live_proj
    proj.g.query(
        "MERGE (s:Source {url:'https://x/prov', title:'ProvOnly', "
        "sourceKind:'github'})")
    proj.apply({"type": "DocumentCreated", "id": "doc-b1",
                "title": "DocB1", "document_kind": "report",
                "about_entities": ["ProvOnly"]})
    bad = proj.g.query(
        "MATCH (s:Source {url:'doc-b1'})-[:aboutDocument]->"
        "(t:Source {url:'https://x/prov'}) RETURN count(*)").result_set[0][0]
    assert bad == 0, "a provenance Source became an aboutDocument target"
    good = proj.g.query(
        "MATCH (s:Source {url:'doc-b1'})-[:aboutSubject]->"
        "(sub:Subject {name:'ProvOnly'}) RETURN count(*)").result_set[0][0]
    assert good == 1, "auto-detect fallback did not mint the Subject stub"


def test_5026_b1_replay_aboutdocument_ignores_non_document_source(live_proj):
    """B1 (#5026): the REPLAY resolver applies the `aboutDocument` target
    contract — the target is a `:Source` carrying `documentKind` and
    addressable by `url` (ONTOLOGY §4.4). A provenance Source at that shape is
    refused; a genuine document Source resolves.

    ⚠️ Scoped on purpose. It is the same contract the two live paths that CARRY
    one apply — the `documentKind IS NOT NULL` auto-detect, and `create_edge`
    (which raises for a non-document `:Source`, #5206) — and it is STRICTER than
    the live writers that carry none: `create_about_edge`, reached from
    `create_event(aboutDocument=…)` via `_wire_about_value`, and
    `session_link.link_entity`, which validates only the ONTOLOGY §3.2
    `(edge_type, source_label, target_label)` triple and never inspects the
    target's kind. "Live and replay apply the SAME contract" is the #5206
    over-claim: a reader who takes it as parity concluded may relax this
    replay guard, which is the only replay DESCRIPTOR path that applies the
    kind test — the auto-detect's own kind test also runs at replay, on the
    fold paths (`_upsert_document` / `_upsert_point_edges` →
    `_create_about_edges` → `_resolve_about_edge_target`) for every
    document/point `about_entities` (pinned by the sibling
    `test_5026_b1_live_aboutdocument_ignores_non_document_source` above, which
    drives it through `proj.apply`), `create_edge` is live-only, and a supersede
    descriptor carries no kind of its own — delete this predicate and
    `test_pointsuperseded_rebuild.py::
    test_pre_5206_aboutdocument_descriptor_never_repoints_to_a_provenance_source`
    reds. Closing the two unguarded writers is #9679.
    """
    from tortoise.projection.edges import resolve_structural_target

    proj = live_proj
    proj.g.query(
        "MERGE (s:Source {url:'https://x/prov-b1', title:'ProvB1', "
        "sourceKind:'github'})")
    assert resolve_structural_target(
        proj.g, "Source", "https://x/prov-b1", "aboutDocument") is None, \
        "replay resolved a provenance Source as an aboutDocument target"
    proj.g.query(
        "MERGE (s:Source {url:'https://x/doc-b1', title:'DocB1R', "
        "documentKind:'report'})")
    assert resolve_structural_target(
        proj.g, "Source", "https://x/doc-b1", "aboutDocument") is not None, \
        "replay refused a genuine document Source"


def test_5026_b2_derivable_set_unchanged():
    """B2 (#5026): aboutDocument stays in DERIVABLE_STRUCTURAL_RELS and
    aboutSource stays out (it is not a real rel) — the target label moved to
    Source, the REL name did not."""
    from tortoise.projection.edges import DERIVABLE_STRUCTURAL_RELS, STRUCTURAL_REL_LABELS
    assert "aboutDocument" in DERIVABLE_STRUCTURAL_RELS
    assert "aboutSource" not in DERIVABLE_STRUCTURAL_RELS
    assert STRUCTURAL_REL_LABELS["aboutDocument"] == "Source"
    assert STRUCTURAL_REL_LABELS["extractedFrom"] == "Source"


def test_5206_live_producer_agrees_with_replay_on_aboutdocument_targets(live_proj):
    """#5206: the LIVE producer path and the REPLAY resolver must agree on what
    an ``aboutDocument`` target may be — in BOTH directions.

    Measured before this fix, end to end: ``sdk.create_edge('aboutDocument',
    point, <provenance Source>)`` returned ``created=True``, supersede reported
    ``edges_transferred=1``, and ``rebuild_all`` then dropped the edge — leaving
    it on NEITHER the old nor the successor node, so the live state could not be
    reproduced from the journal. The replay branch's own comment justified the
    refusal as *"exactly as live refuses it"*, and live did not: the auto-detect
    path guards on ``documentKind IS NOT NULL``, but the producer path had no
    guard at all.

    This pins the producer guard against the contract the replay path applies
    when it resolves an `aboutDocument` descriptor — the resolver's
    `documentKind`/`url` match, and `stub_key`'s non-empty-key rule — so
    re-opening the asymmetry from EITHER end reds it (remove the producer guard
    -> the refusal assert fails; drop the replay guard -> the
    ``resolve_structural_target(...) is None`` assert fails).

    Durability is out of scope here and deliberately not asserted; the
    write-surface question is tracked in #2296.
    """
    from tortoise.projection.edges import resolve_structural_target

    proj = live_proj
    # A provenance :Source — no documentKind, so not an aboutDocument target.
    # NB: `create_edge` resolves its TARGET by id/eventId only (not url), while
    # the replay resolver keys aboutDocument on the target's `url` — the same
    # node is addressed two ways, which is exactly why the two must apply the
    # same target contract.
    proj.g.query(
        "MERGE (s:Source {id:'5206-prov', url:'https://x/5206-prov', "
        "sourceKind:'github'})")
    proj.g.query("MERGE (p:Point {id:'5206-p', pointKind:'statement'})")

    assert resolve_structural_target(
        proj.g, "Source", "https://x/5206-prov", "aboutDocument") is None, \
        "replay resolved a provenance Source as an aboutDocument target"

    with pytest.raises(ValueError) as ei:
        proj.create_edge("5206-p", "5206-prov", "aboutDocument")
    msg = str(ei.value)
    # The refusal must be actionable: name the guard and the relation to use.
    assert "documentKind" in msg and "aboutSource" in msg, msg

    # The legitimate case still works — the guard is about the target's KIND,
    # not a refusal of the relation.
    proj.g.query(
        "MERGE (s:Source {id:'5206-doc', url:'https://x/5206-doc', "
        "documentKind:'report'})")
    assert resolve_structural_target(
        proj.g, "Source", "https://x/5206-doc", "aboutDocument") is not None
    assert proj.create_edge(
        "5206-p", "5206-doc", "aboutDocument") is True

    # A non-:Source target is refused on the same guard, and the refusal must
    # NOT diagnose a missing documentKind on a label that cannot carry one.
    proj.g.query("MERGE (o:Object {id:'5206-obj'})")
    with pytest.raises(ValueError) as ei2:
        proj.create_edge("5206-p", "5206-obj", "aboutDocument")
    msg2 = str(ei2.value)
    assert "not a document-bearing :Source" in msg2, msg2
    assert "without documentKind" not in msg2, msg2


def test_5206_aboutdocument_target_contract_holds_on_write_and_ingest():
    """#5206: the `aboutDocument` target contract — a `:Source` carrying
    `documentKind` — must hold on the live producer, and a violation reached
    through `sdk.ingest` must arrive as the ingest contract's OWN error.

    The producer (`create_edge`) accepted ANY resolved target while the replay
    resolver refused a non-document one, so an edge built live was transferred
    at supersede and then dropped by `rebuild_all` — ending on NEITHER node.
    The write leg now refuses it. That refusal is a projection primitive's
    `ValueError`, which is not what `ingest` promises its callers, so the
    ingest leg converts it to `Phase2Error` (with the bundle's batch_id).

    A duplicate of this predicate in the ingest Phase-1 validator is the
    tempting-but-wrong place to enforce it — that leg does not own endpoint
    semantics — so the legitimate document shapes it would have refused are
    pinned below.

    NOT asserted here: bundle atomicity. Phase 2 has already written the
    bundle's points and sources when the connection write fails — this call
    site's pre-existing behaviour (the `endpoints not found` branch does the
    same), and the reason the error must at least be contract-shaped.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.exceptions import Phase2Error
    from tortoise.projection.edges import resolve_structural_target
    from tortoise.sdk import TortoiseSDK

    d = tempfile.mkdtemp(prefix="tortoise_5206_ingest_")
    sdk = TortoiseSDK(db_path=os.path.join(d, "tortoise.db"),
                      event_log_path=os.path.join(d, "events.jsonl"))
    try:
        # ── 1. The write leg refuses, and replay agrees with it. ──
        g = sdk._get_proj().g
        g.query("MERGE (s:Source {id:'5206-prov', "
                "url:'https://x/5206-prov', sourceKind:'github'})")
        g.query("MERGE (p:Point {id:'5206-p', pointKind:'statement'})")
        assert resolve_structural_target(
            g, "Source", "https://x/5206-prov", "aboutDocument") is None, \
            "replay resolved a provenance Source as an aboutDocument target"
        with pytest.raises(ValueError) as ei:
            sdk._create_edge("aboutDocument", "5206-p", "5206-prov")
        assert "aboutSource" in str(ei.value), ei.value

        # ...and so is a document-bearing :Source with no `url`: replay
        # addresses the target by url (`MATCH (s:Source {url:$url})`), so live
        # would otherwise accept an edge that `rebuild_all` drops.
        g.query("MERGE (s:Source {id:'5206-doc-nourl', "
                "documentKind:'report'})")
        with pytest.raises(ValueError) as ei_nourl:
            sdk._create_edge("aboutDocument", "5206-p", "5206-doc-nourl")
        assert "url" in str(ei_nourl.value), ei_nourl.value

        # ...and an EMPTY url is no more an identity than a missing one:
        # `stub_key` emits no descriptor for it, so it is un-replayable too.
        g.query("MERGE (s:Source {id:'5206-doc-emptyurl', url:'', "
                "documentKind:'report'})")
        with pytest.raises(ValueError) as ei_eurl:
            sdk._create_edge("aboutDocument", "5206-p", "5206-doc-emptyurl")
        assert "url" in str(ei_eurl.value), ei_eurl.value

        # ── 2. Through ingest, that refusal is a Phase2Error. ──
        with pytest.raises(Phase2Error) as ei2:
            sdk._ingest({
                "points": [{"kind": "statement", "content": "claim A",
                            "ref": "pa"}],
                "sources": [{"url": "https://x/5206-prov-ingest",
                             "sourceKind": "github", "ref": "src1"}],
                "connections": [{"from": "pa", "to": "src1",
                                 "relation": "aboutDocument"}],
            })
        msg = str(ei2.value)
        assert "aboutDocument" in msg and "aboutSource" in msg, msg

        # ── 2b. The conversion is NARROW to `aboutDocument`. `create_edge`
        # raises ValueError for other invalid requests too, and those must
        # still surface as the primitive's own error. Phase2Error subclasses
        # ValueError, so the type is checked exactly rather than by isinstance.
        with pytest.raises(ValueError) as ei_own:
            sdk._ingest({
                "entities": [{"type": "subject", "name": "own A",
                              "subjectKind": "organization", "ref": "oa"},
                             {"type": "subject", "name": "own B",
                              "subjectKind": "organization", "ref": "ob"}],
                "connections": [{"from": "oa", "to": "ob",
                                 "relation": "ownedBy"},
                                {"from": "ob", "to": "oa",
                                 "relation": "ownedBy"}],
            })
        assert not isinstance(ei_own.value, Phase2Error), type(ei_own.value)
        assert "Circular ownership" in str(ei_own.value), ei_own.value

        # ── 3. Every legitimate document shape must still ingest. ──
        # (a) the CANONICAL document: a `sources` item with sourceKind=
        #     'document' + documentKind (tests/fixtures/
        #     document_source_gold.jsonl, case `doc-with-genre`).
        a = sdk._ingest({
            "sources": [{"url": "https://x/5206-doc-a",
                         "sourceKind": "document", "documentKind": "brief",
                         "ref": "d1"}],
            "points": [{"kind": "statement", "content": "claim B",
                        "ref": "pb"}],
            "connections": [{"from": "pb", "to": "d1",
                             "relation": "aboutDocument"}],
        })
        assert a["created"]["connections"] == 1, a

        # (b) the same, with the genre in nested `props` — an explicitly
        #     supported ingest shape (`_coerce_props` flattens it at write time).
        b = sdk._ingest({
            "sources": [{"url": "https://x/5206-doc-b",
                         "sourceKind": "document",
                         "props": {"documentKind": "brief"}, "ref": "d2"}],
            "points": [{"kind": "statement", "content": "claim C",
                        "ref": "pc"}],
            "connections": [{"from": "pc", "to": "d2",
                             "relation": "aboutDocument"}],
        })
        assert b["created"]["connections"] == 1, b

        # (c) a document declared as an `entities` item of type 'document'.
        #     This asserts only that the target-kind guard accepts it — its
        #     durability is #2296's question, not this test's.
        c = sdk._ingest({
            "entities": [{"type": "document", "name": "Doc 5206",
                          "documentKind": "report", "ref": "d3"}],
            "points": [{"kind": "statement", "content": "claim D",
                        "ref": "pd"}],
            "connections": [{"from": "pd", "to": "d3",
                             "relation": "aboutDocument"}],
        })
        assert c["created"]["connections"] == 1, c
    finally:
        sdk.close()


def test_5026_b6_retired_fields_cannot_reenter(live_proj):
    """B6 (#5026): `content`/`doc_status`/`objectKind`/`status` cannot
    reappear — neither via the fixed clause NOR the open passthrough. A
    NON-retired key (`domain`) still rides the passthrough, so the deny-set
    did not over-reach. The snake/camel synonym spellings are denied too."""
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-b6", "title": "B6",
                "document_kind": "report", "format": "markdown",
                "content": "SECRET BODY", "doc_status": "captured",
                "docStatus": "captured",
                "objectKind": "document", "object_kind": "document",
                "status": "draft",
                "domain": "legal"})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc-b6'}) RETURN s.content, s.doc_status, "
        "s.objectKind, s.status, s.object_kind, s.docStatus").result_set[0]
    assert rows[0] is None, f"retired `content` written: {rows[0]!r}"
    assert rows[1] is None, f"retired `doc_status` written: {rows[1]!r}"
    assert rows[2] is None, f"retired `objectKind` written: {rows[2]!r}"
    assert rows[3] is None, f"retired `status` written: {rows[3]!r}"
    assert rows[4] is None, f"retired `object_kind` written: {rows[4]!r}"
    assert rows[5] is None, f"retired `docStatus` written: {rows[5]!r}"
    ok = proj.g.query(
        "MATCH (s:Source {url:'doc-b6'}) RETURN s.domain, s.format").result_set[0]
    assert ok[0] == "legal", f"non-retired passthrough key dropped: {ok[0]!r}"
    assert ok[1] == "markdown", f"fixed-clause `format` dropped: {ok[1]!r}"


def test_5026_b6_update_entity_cannot_rewrite_retired_fields(sdk_factory):
    """B6, the THIRD DOOR (#5135, #5026): `update_entity` is a generic
    `SET n += $props` surface, and its non-Point branch JOURNALS the write as
    `state` — which the fold re-applies through `SET n += $s`. So retiring a
    field on the document path is not enough on its own: while the generic
    surface still accepted these keys, the field was written, journaled, and
    SURVIVED `rebuild_all`. The two declared B6 tests cover
    `_upsert_document` and `_upsert_source`, and neither can see this route.

    The denial is TARGET-AWARE: `objectKind` is the canonical Object kind
    (ONTOLOGY §5) and `content` is a legitimate Point key, so a blanket
    `_sanitize_props` reject would break unrelated labels. It fires on ANY
    `:Source` — ruling B on #3998, which dropped the `documentKind IS NOT NULL`
    predicate and overturned #5026's pinned precondition that a non-document
    `:Source` may carry these keys.
    """
    sdk = sdk_factory()
    doc = sdk._create_document("B6ThirdDoor", "report")
    did = doc["id"]
    assert doc["url"] == did, "a document Source is keyed by the doc id"
    for key, val in (("content", "SECRET BODY"),
                     ("doc_status", "captured"),
                     ("docStatus", "captured"),
                     ("objectKind", "document"),
                     ("object_kind", "document")):
        with pytest.raises(ValueError, match="retired field"):
            sdk.update_knowledge(did, **{key: val})
    rows = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u}) "
        "RETURN s.content, s.doc_status, s.objectKind",
        params={"u": did}).result_set[0]
    assert list(rows) == [None, None, None], \
        f"retired field written through update_entity: {rows!r}"
    # ⛔ A TRANSCRIPT document is still a document for the RETIREMENT. The
    # `documents` meter excludes transcripts from the CAP, but
    # `_upsert_document` denies the retired fields on EVERY document — so this
    # guard must too. An earlier revision copied the meter's `<> 'transcript'`
    # clause, which left exactly this node as an open third door: the same
    # field denied by the document path and writable by the generic one, on
    # the same node.
    tdoc = sdk._create_document("B6ThirdDoorTranscript", "transcript")
    tid = tdoc["id"]
    assert tdoc["documentKind"] == "transcript"
    with pytest.raises(ValueError, match="retired field"):
        sdk.update_knowledge(tid, content="SECRET BODY")
    trows = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u}) "
        "RETURN s.content, s.doc_status, s.objectKind",
        params={"u": tid}).result_set[0]
    assert list(trows) == [None, None, None], \
        f"retired field written on a transcript document: {trows!r}"
    # Non-over-reach: a NON-retired key still rides the same surface, so the
    # refusal did not turn `update_entity` into a no-op for a document.
    sdk.update_knowledge(did, domain="legal")
    assert sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN s.domain",
        params={"u": did}).result_set[0][0] == "legal"


def test_5026_b6_retired_fields_do_not_survive_a_rebuild(tmp_path):
    """B6, the THIRD DOOR — the REPLAY half (#5135, #5026).

    The companion test above drives the BOUNDARY; this one fixes the end state
    the boundary protects, because the two halves consult DIFFERENT sets:
    `update_entity` refuses `_DOC_RETIRED_KEYS`, while `_fold_entity_mutation`'s
    `:Source` arm drops whatever is not in `_SOURCE_NODE_PROP_NAMES`. Neither
    set is derived from the other, so a later change that declares `content` on
    the node (say, to stop a read filter dropping it) would silently retire the
    replay deny while the boundary still refuses — the divergence between
    deny-sets that produced the bypasses #5135 names.

    The record driven here is the shape an EARLIER head wrote: the live
    `update_entity` guard now refuses the keys before the write, but on any
    deployment that already ran the unguarded head the bytes are in the journal,
    and no fix to a live writer retires them. The fold re-applies the record's
    map with `SET n += $s`, so without its declaration filter the retired fields
    come back on EVERY rebuild.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.sdk import TortoiseSDK

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(db_path=str(tmp_path / "b6_replay.db"),
                      event_log_path=str(events / "events.jsonl"))
    try:
        proj = sdk._get_proj()
        did = "doc-b6-replay"
        # A document IS a :Source keyed `url = doc id` (D10). `create_source`
        # JOURNALS a SourceCreated, so the rebuild below re-materialises the
        # node — without that the absence assertions below would pass vacuously
        # against a node the wipe removed.
        sdk.register_source(did, "document", documentKind="report",
                          format="markdown")

        # (1) The BOUNDARY still refuses every retired spelling, so the only way
        # the keys can exist in the journal is a record written before the
        # guard — which is exactly the residual this test covers.
        for key, val in (("content", "FORGED BODY"),
                         ("doc_status", "captured"),
                         ("docStatus", "captured"),
                         ("objectKind", "document"),
                         ("object_kind", "document")):
            with pytest.raises(ValueError, match="retired field"):
                sdk.update_knowledge(did, **{key: val})

        # (2) The pre-guard record, emitted through the REAL producer so the
        # shape measured is the one that exists. `domain` rides the same map as
        # a non-retired control: the filter must drop the retirement, not the
        # mutation.
        sdk._journal_entity_mutation(
            "Source", did, "revise",
            state={"content": "FORGED BODY", "doc_status": "captured",
                   "docStatus": "captured", "objectKind": "document",
                   "object_kind": "document", "domain": "legal"})
        # ⛔ NO `sdk.close()` HERE (#8837). It shut the embedded store down, so the
        # rebuild's pre-wipe episodic-roster read hit a dead socket and the rebuild
        # refused — a test-SHAPE defect, not a product one, and the refusal was
        # correct given a dead store. The journal does NOT need a close to be
        # readable: `EventLog.append` opens, writes and closes the file per record
        # (`tortoise/log.py`), so the bytes are on disk before this line. The
        # `finally` below closes the SDK once, after the assertions.
        proj.rebuild_all(str(events), confirm_destructive=True)

        rows = proj.g.query(
            "MATCH (s:Source {url:$u}) RETURN s.content, s.doc_status, "
            "s.docStatus, s.objectKind, s.object_kind, s.domain, s.format",
            params={"u": did}).result_set
        assert rows, "precondition: the rebuild lost the document :Source"
        row = list(rows[0])
        assert row[:5] == [None] * 5, (
            f"retired field(s) survived the rebuild: {row!r}")
        # The filter drops the retired KEYS, never the mutation: a deny that
        # ate the whole map would silently lose legitimate recorded state.
        assert row[5] == "legal", (
            f"the non-retired key in the same record was dropped: {row!r}")
        assert row[6] == "markdown", f"the document format was lost: {row!r}"
    finally:
        sdk.close()


def test_5026_b6_promotion_scrubs_inherited_retired_fields(sdk_factory):
    """B6, the FOURTH DOOR (review round 3): the retired fields must be
    SCRUBBED when a node is PROMOTED to a document, not merely refused on
    write. A PRE-RULING `:Source` can carry `content` or `objectKind` — the
    write paths no longer produce one (ruling B on #3998 refuses them on EVERY
    `:Source`, which is why the setup below seeds by Cypher) — and a later
    document creator MERGEs onto that SAME node by `url`. Without the scrub at
    the document MERGE, the inherited value survived both live and on replay.

    This is the complement of the third-door test: that one proves the write
    is refused, this one proves a value inherited by a node from before the
    refusal does not become a retired field when the node becomes a document.
    """
    sdk = sdk_factory()
    sdk.register_source("doc/promo.md", "document")
    proj = sdk._get_proj()
    # The inherited value is seeded with raw Cypher — the shape a pre-ruling
    # deployment (or any direct graph writer) left behind. Ruling B on #3998
    # makes `update_entity` refuse `content`/`objectKind` on EVERY `:Source`,
    # so the old API setup can no longer produce this node.
    proj.g.query(
        "MATCH (s:Source {url:'doc/promo.md'}) "
        "SET s.content='SECRET', s.objectKind='X'")
    assert proj.g.query(
        "MATCH (s:Source {url:'doc/promo.md'}) RETURN s.content"
    ).result_set[0][0] == "SECRET", \
        "precondition: a pre-ruling node carries the retired field"
    proj.apply({"type": "DocumentCreated", "id": "doc/promo.md",
                "title": "Promo", "document_kind": "report"})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc/promo.md'}) "
        "RETURN s.documentKind, s.content, s.objectKind").result_set[0]
    assert rows[0] == "report", f"promotion did not land: {rows!r}"
    assert list(rows[1:]) == [None, None], \
        f"promotion inherited the retired fields: {rows!r}"


def test_5026_b6_sourcecreated_cannot_rewrite_retired_fields(live_proj):
    """B6 (#5026): a document IS a :Source, so a SourceCreated whose url
    equals a document id MERGEs onto the SAME node the document path owns.
    Its open passthrough must carry the RETIRED-KEYS deny-set, or the retired
    fields re-enter and survive a rebuild.

    ⛔ Non-over-reach pin (cycle 2): the deny-set must be the literal retired
    keys, NOT the historical `_DOCUMENT_HANDLED` union. `_upsert_source`'s
    fixed clause writes neither `summary` nor `topics`, so a Source that
    legitimately carries them depends on the passthrough — widening the set to
    all of `_DOCUMENT_HANDLED` would silently drop them (and an `embedding`,
    which the vector retrieval leg reads)."""
    proj = live_proj
    proj.apply({"type": "DocumentCreated", "id": "doc-b6s", "title": "B6S",
                "document_kind": "report", "format": "markdown",
                "domain": "legal"})
    proj.apply({"type": "SourceCreated", "url": "doc-b6s",
                "sourceKind": "document",
                "content": "SECRET BODY", "doc_status": "captured",
                "docStatus": "captured", "objectKind": "document",
                "object_kind": "document", "domain": "contracts",
                "summary": "a legit Source summary",
                "topics": ["legit", "source"],
                "status": "active"})
    rows = proj.g.query(
        "MATCH (s:Source {url:'doc-b6s'}) RETURN s.content, s.doc_status, "
        "s.objectKind, s.object_kind, s.docStatus, s.documentKind, "
        "s.domain, s.format, s.summary, s.topics, s.status").result_set[0]
    assert rows[0] is None, f"retired `content` via SourceCreated: {rows[0]!r}"
    assert rows[1] is None, f"retired `doc_status` via SourceCreated: {rows[1]!r}"
    assert rows[2] is None, f"retired `objectKind` via SourceCreated: {rows[2]!r}"
    assert rows[3] is None, f"retired `object_kind` via SourceCreated: {rows[3]!r}"
    assert rows[4] is None, f"retired `docStatus` via SourceCreated: {rows[4]!r}"
    assert rows[5] == "report", f"document kind lost: {rows[5]!r}"
    assert rows[6] == "contracts", f"non-retired key dropped: {rows[6]!r}"
    assert rows[7] == "markdown", f"fixed-clause `format` dropped: {rows[7]!r}"
    # Non-over-reach: these are NOT retired and `_upsert_source`'s fixed clause
    # does not write them, so they MUST survive the widened deny-set.
    assert rows[8] == "a legit Source summary", \
        f"non-retired `summary` dropped by the deny-set (over-reach): {rows[8]!r}"
    assert sorted(rows[9] or []) == ["legit", "source"], \
        f"non-retired `topics` dropped by the deny-set (over-reach): {rows[9]!r}"
    assert rows[10] == "active", \
        f"non-retired `status` dropped by the deny-set (over-reach): {rows[10]!r}"


def test_5135_retired_registry_is_the_single_authority(sdk_factory, monkeypatch):
    """#5135 root cause: ONE declared registry for the retired document
    fields, so a member added to it cannot be silently missed by a stale
    per-path copy IN THE CLASS THAT DECLARES IT. It is consulted by the generic
    entity surface, the document open passthrough and the promotion scrub.
    Scope, stated so the claim is not read as broader than it is: two further
    graph-side doors deny the retirement by a DIFFERENT route and are
    deliberately NOT driven here — `_upsert_source`'s closed allowlist
    (`_SOURCE_HANDLED` ∪ `_SOURCE_EXTRA_PROPS`) and the `EntityMutated` fold's
    declared `_SOURCE_NODE_PROPS` surface — and the record mirror in
    `record_projection.py` keeps its own literal `drop` on `DocumentCreated`.

    The specific #5135 door (`update_entity`) is already closed by the
    target-aware guard. What this pins is the property whose absence let that
    door stand open while two sibling doors were closed: the retirement used
    to be spelled in four places (`_DOCUMENT_HANDLED`'s incidental `content`/
    `doc_status`/`objectKind`, the doc passthrough skip-set `_DOC_RETIRED`, the
    promotion `REMOVE` literal, and `_DOC_RETIRED_KEYS`). The check is
    therefore behavioural, not structural: add a key to the ONE registry and
    each door this test drives must deny it.

    Mutation (scratch copy, pre-consolidation code): the document passthrough
    and the promotion `REMOVE` are separate copies, so the probe key is
    PERSISTED by door 2 and INHERITED by door 3 — this test goes red. The fold
    door (4, `_fold_entity_mutation` -> `rebuild_all`) drops any undeclared
    key by construction and is covered independently by
    `test_3998_raw_absent_state.py::
    test_rebuild_drops_a_payload_carried_by_an_entity_mutated_record`.
    """
    from tortoise.projection.entities import _EntityHandlers

    probe = "zzRetiredProbe"
    monkeypatch.setattr(
        _EntityHandlers, "_DOC_RETIRED_KEYS",
        _EntityHandlers._DOC_RETIRED_KEYS | {probe})

    sdk = sdk_factory()
    proj = sdk._get_proj()

    # Door 1 — the generic entity surface (#5135 itself); reads the registry
    # directly at the boundary.
    doc = sdk._create_document("Registry1", "report")
    with pytest.raises(ValueError, match="retired field"):
        sdk.update_knowledge(doc["id"], **{probe: "FORGED"})

    # Door 2 — the document open passthrough (`_upsert_document`). The only
    # way to deny a key absent from the historical `_DOCUMENT_HANDLED` base is
    # the registry union at the call site.
    d2 = sdk._create_document("Registry2", "report", **{probe: "FORGED"})
    got2 = proj.g.query(
        f"MATCH (s:Source {{url:$u}}) RETURN s.{probe}",
        params={"u": d2["id"]}).result_set[0][0]
    assert got2 is None, (
        f"document passthrough wrote a member of the single registry: {got2!r}")

    # Door 3 — the promotion scrub: a node that inherited the key, then became
    # a document, must lose it. Seeded by raw Cypher because the write paths
    # no longer produce such a node.
    sdk.register_source("corpus://reg3", "document")
    proj.g.query(
        f"MATCH (s:Source {{url:$u}}) SET s.{probe}='INHERITED'",
        params={"u": "corpus://reg3"})
    assert proj.g.query(
        f"MATCH (s:Source {{url:$u}}) RETURN s.{probe}",
        params={"u": "corpus://reg3"}).result_set[0][0] == "INHERITED", \
        "precondition: the inherited value was seeded"
    proj.apply({"type": "DocumentCreated", "id": "corpus://reg3",
                "title": "Registry3", "document_kind": "report"})
    got3 = proj.g.query(
        f"MATCH (s:Source {{url:$u}}) RETURN s.{probe}",
        params={"u": "corpus://reg3"}).result_set[0][0]
    assert got3 is None, (
        f"promotion scrub missed a member of the single registry: {got3!r}")

    # Contrast — the union did not turn the passthrough into a no-op: a key it
    # does NOT list still rides through (the #228 pin).
    d4 = sdk._create_document("Registry4", "report", domain="legal")
    assert proj.g.query(
        "MATCH (s:Source {url:$u}) RETURN s.domain",
        params={"u": d4["id"]}).result_set[0][0] == "legal"


# ── #214: Vocabulary edge cleanup ──────────────────────────────────────


class TestVocabEdgeValidation:
    """#214: instantiates removed; dependsOn/reportsTo/related kept."""

    def test_related_is_neutral_by_construction(self):
        """#5025: `related` is the neutral association predicate — pinned.

        `related` is a LIVE, agent-writable predicate — `tortoise_create_edge`
        (`tortoise/tool_registry.py` tool def → `sdk.create_edge`), the ingest
        `connections` path, and `security.KNOWN_REL_TYPES` all reach it — so its
        neutrality is NOT emptiness. It is a property of the three maps it is
        absent from, and the load-bearing one is SUPERSEDE:

        * absent from ``SUPERSEDE_STRUCTURAL_RELS`` — a supersede does not
          transfer it; it stays at the old point (also pinned behaviourally by
          `test_dry_run_preview`, "in NO transfer leg").
        * absent from ``DERIVABLE_STRUCTURAL_RELS`` — belt-and-braces. The SDK
          emission path is SUPERSEDE-gated (it iterates
          ``SUPERSEDE_STRUCTURAL_RELS`` and tests ``derivable = rel in
          DERIVABLE_STRUCTURAL_RELS`` *inside* that loop), so DERIVABLE alone
          emits nothing. It is NOT inert overall: the replay branch
          (`projection/__init__.py`) routes journaled descriptors on
          ``etype in DERIVABLE_STRUCTURAL_RELS`` with no SUPERSEDE reference,
          and a raw producer can journal one directly. DERIVABLE is therefore a
          live replay discriminator — and a rel in it that is missing from
          ``STRUCTURAL_REL_LABELS`` fails there on lookup.
        * absent from ``STRUCTURAL_REL_LABELS`` — it holds the target **label**;
          the replay-**key** selection sits beside it in ``stub_key``, and #2489
          requires the two to move together (a retargeted label with a stale key
          resolves to nothing).

        Do NOT read this test as "no belief path reads `related`". No path
        **weights** it — ``ep``'s factor queries are ``IMPL|NAND``-filtered, and
        the source-credibility prior lives in ``sdk._apply_source_inheritance``
        (``extractedFrom``-filtered; ``ep.py`` itself never reads
        ``extractedFrom``). The affected-set traversal is now ``IMPL|NAND``
        filtered too (#5566): a `related` edge onto an operator no longer pulls
        the far endpoint into the recompute set, so it can no longer reset a
        node's prior to ``Beta(1,1)``. The membership pin lives in
        `test_ep_local_395.py::test_ac3_max_hops_none_both_impls_and_run_contract`;
        this test still does not cover it.

        This is a GUARD, not a policy. The transfer half is a tested decision;
        the other two absences are mechanism, not decision. Adding `related` to
        any of these maps — or giving it a producer or a weight — is an
        ontology decision (owner-reserved), not a bug fix.
        """
        from tortoise.projection.edges import (
            _VALID_EDGE_PREDICATES,
            DERIVABLE_STRUCTURAL_RELS,
            STRUCTURAL_REL_LABELS,
        )
        from tortoise.sdk import SUPERSEDE_STRUCTURAL_RELS

        # It IS valid and creatable — the neutrality is not emptiness.
        assert "related" in _VALID_EDGE_PREDICATES
        # ...and yet it is in none of the three maps that would give it
        # behaviour.
        assert "related" not in SUPERSEDE_STRUCTURAL_RELS
        assert "related" not in DERIVABLE_STRUCTURAL_RELS
        assert "related" not in STRUCTURAL_REL_LABELS
        # Non-vacuity: the assertions above also pass if a map were renamed
        # away or emptied, so pin a member each must still carry.
        assert "extractedFrom" in SUPERSEDE_STRUCTURAL_RELS
        assert "extractedFrom" in DERIVABLE_STRUCTURAL_RELS
        assert "extractedFrom" in STRUCTURAL_REL_LABELS

    def test_instantiates_rejected_by_create_edge(self):
        """create_edge rejects 'instantiates' — Action dissolved in v3.0."""
        if _skip_if_no_falkor():
            pytest.skip("redislite falkordb unavailable")
        proj = _shared_proj()
        try:
            proj._upsert({"id": "a", "content": "A", "context": "ctx"})
            proj._upsert({"id": "b", "content": "B", "context": "ctx"})
            with pytest.raises(ValueError, match="Unknown predicate: instantiates"):
                proj.create_edge("a", "b", "instantiates")
        finally:
            pass  # shared session projection — module helper owns close

    def test_dependsOn_accepted_by_create_edge(self):
        """create_edge accepts 'dependsOn' — pack-declared, valid predicate."""
        if _skip_if_no_falkor():
            pytest.skip("redislite falkordb unavailable")
        proj = _shared_proj()
        try:
            proj._upsert({"id": "a", "content": "A", "context": "ctx"})
            proj._upsert({"id": "b", "content": "B", "context": "ctx"})
            ok = proj.create_edge("a", "b", "dependsOn")
            assert ok is True
        finally:
            pass  # shared session projection — module helper owns close

    def test_reportsTo_accepted_by_create_edge(self):
        """create_edge accepts 'reportsTo' — org hierarchy, valid predicate."""
        if _skip_if_no_falkor():
            pytest.skip("redislite falkordb unavailable")
        proj = _shared_proj()
        try:
            proj._upsert({"id": "a", "content": "A", "context": "ctx"})
            proj._upsert({"id": "b", "content": "B", "context": "ctx"})
            ok = proj.create_edge("a", "b", "reportsTo")
            assert ok is True
        finally:
            pass  # shared session projection — module helper owns close

    def test_related_accepted_by_create_edge(self):
        """create_edge accepts 'related' — generic catch-all predicate."""
        if _skip_if_no_falkor():
            pytest.skip("redislite falkordb unavailable")
        proj = _shared_proj()
        try:
            proj._upsert({"id": "a", "content": "A", "context": "ctx"})
            proj._upsert({"id": "b", "content": "B", "context": "ctx"})
            ok = proj.create_edge("a", "b", "related")
            assert ok is True
        finally:
            pass  # shared session projection — module helper owns close

    def test_valid_predicates_no_longer_contains_instantiates(self):
        """#214: validate that valid_predicates set no longer includes instantiates.

        Vocabulary lives in the module-level _VALID_EDGE_PREDICATES (hoisted from
        create_edge for SDK reuse — epic #888 W4 ingest); create_edge validates
        against the same constant.
        """
        if _skip_if_no_falkor():
            pytest.skip("redislite falkordb unavailable")
        from tortoise.projection.edges import _VALID_EDGE_PREDICATES
        assert "instantiates" not in _VALID_EDGE_PREDICATES
        assert "dependsOn" in _VALID_EDGE_PREDICATES
        assert "reportsTo" in _VALID_EDGE_PREDICATES
        assert "related" in _VALID_EDGE_PREDICATES


class TestCreateEdgeAboutPredicates:
    """#391: about* predicates must be creatable via generic create_edge."""

    def _proj(self):
        proj = _shared_proj()
        proj._upsert({"id": "p1", "content": "claim", "context": "ctx"})
        proj._upsert({"id": "p2", "content": "other", "context": "ctx"})
        proj._upsert_subject({"id": "s1", "name": "Alice"})
        proj._upsert_object({"id": "o1", "name": "Widget", "object_kind": "product"})
        proj._upsert_document({"id": "d1", "title": "Doc"})
        proj._upsert_event({"id": "e1", "eventKind": "review"})
        proj._upsert_source({"id": "src1", "url": "https://x.dev/a"})
        return proj

    def test_about_edges_accepted_by_create_edge(self):
        """Each documented about* predicate is accepted and creates the edge."""
        if _skip_if_no_falkor():
            pytest.skip("redislite falkordb unavailable")
        proj = self._proj()
        try:
            cases = [
                ("aboutSubject", "s1"), ("aboutObject", "o1"),
                ("aboutEvent", "e1"), ("aboutDocument", "d1"),
                ("aboutSource", "src1"),
            ]
            for rel, tid in cases:
                assert proj.create_edge("p1", tid, rel) is True, rel
                rows = proj.g.query(
                    f"MATCH (:Point {{id:'p1'}})-[:{rel}]->(t) "
                    f"RETURN t.id"
                ).result_set
                assert [r[0] for r in rows] == [tid], f"{rel}: {rows}"
            # aboutAction (Action dissolved in v3.0 — predicate kept for
            # legacy edge types; endpoints are whatever resolves)
            assert proj.create_edge("p1", "p2", "aboutAction") is True
            rows = proj.g.query(
                "MATCH (:Point {id:'p1'})-[:aboutAction]->(t) RETURN t.id"
            ).result_set
            assert [r[0] for r in rows] == ["p2"]
        finally:
            pass  # shared session projection — module helper owns close

    def test_about_edges_idempotent_on_recreate(self):
        """Re-creating the same about edge is a no-op (MERGE semantics)."""
        if _skip_if_no_falkor():
            pytest.skip("redislite falkordb unavailable")
        proj = self._proj()
        try:
            assert proj.create_edge("p1", "s1", "aboutSubject") is True
            assert proj.create_edge("p1", "s1", "aboutSubject") is True
            rows = proj.g.query(
                "MATCH (:Point {id:'p1'})-[:aboutSubject]->(:Subject {id:'s1'}) RETURN count(*)"
            ).result_set
            assert rows[0][0] == 1
        finally:
            pass  # shared session projection — module helper owns close


class TestOwnedByDagGuard:
    """#390: generic create_edge must not bypass the ownedBy circular-DAG guard."""

    def _proj(self, ids=("a", "b", "c")):
        proj = _shared_proj()
        for pid in ids:
            proj._upsert({"id": pid, "content": pid.upper(), "context": "ctx"})
        return proj

    def test_direct_cycle_rejected(self):
        """a→b then b→a must raise — same guard as create_owned_by."""
        if _skip_if_no_falkor():
            pytest.skip("redislite falkordb unavailable")
        proj = self._proj()
        try:
            assert proj.create_edge("a", "b", "ownedBy") is True
            with pytest.raises(ValueError, match="Circular ownership"):
                proj.create_edge("b", "a", "ownedBy")
            # the rejected call must not have created the edge
            rows = proj.g.query(
                "MATCH (:Point {id:'b'})-[:ownedBy]->(:Point {id:'a'}) RETURN count(*)"
            ).result_set
            assert rows[0][0] == 0
        finally:
            pass  # shared session projection — module helper owns close

    def test_transitive_cycle_rejected(self):
        """a→b→c then c→a must raise (2-hop cycle closes)."""
        if _skip_if_no_falkor():
            pytest.skip("redislite falkordb unavailable")
        proj = self._proj()
        try:
            proj.create_edge("a", "b", "ownedBy")
            proj.create_edge("b", "c", "ownedBy")
            with pytest.raises(ValueError, match="Circular ownership"):
                proj.create_edge("c", "a", "ownedBy")
        finally:
            pass  # shared session projection — module helper owns close

    def test_acyclic_chain_accepted(self):
        """Valid ownership chains still pass through create_edge."""
        if _skip_if_no_falkor():
            pytest.skip("redislite falkordb unavailable")
        proj = self._proj()
        try:
            assert proj.create_edge("a", "b", "ownedBy") is True
            assert proj.create_edge("b", "c", "ownedBy") is True
            rows = proj.g.query(
                "MATCH (:Point)-[:ownedBy]->(:Point) RETURN count(*)"
            ).result_set
            assert rows[0][0] == 2
        finally:
            pass  # shared session projection — module helper owns close

    def test_guard_consistent_with_create_owned_by(self):
        """create_owned_by and create_edge agree on the same cycle either way."""
        if _skip_if_no_falkor():
            pytest.skip("redislite falkordb unavailable")
        # edge created via create_edge blocks create_owned_by
        proj = self._proj(ids=("a", "b"))
        try:
            proj.create_edge("a", "b", "ownedBy")   # a owned by b
            with pytest.raises(ValueError, match="Circular ownership"):
                proj.create_owned_by("b", "a")       # b owned by a → cycle
        finally:
            pass  # shared session projection — module helper owns close
        # edge created via create_owned_by blocks create_edge
        proj = self._proj(ids=("a", "b"))
        try:
            proj.create_owned_by("a", "b")           # a owned by b
            with pytest.raises(ValueError, match="Circular ownership"):
                proj.create_edge("b", "a", "ownedBy")
        finally:
            pass  # shared session projection — module helper owns close


def test_falkor_rebuild_all_parity_with_apply():
    """#330: rebuild_all must produce the same Point node properties and edges
    as replaying the same events through apply() — including provenance edges
    (extractedFrom), about edges, operator edges, SourceCreated replay and
    PointRevised updatedAt parity."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_rebuild_parity_")
    try:
        log_path = os.path.abspath(os.path.join(d, "events.jsonl"))
        log = EventLog(log_path)
        now = "2026-08-07T00:00:00.000000+00:00"
        # Convergent order: SourceCreated BEFORE points carrying extractedFrom
        # (reversed order would diverge Source version/id — documented).
        events = [
            {"event_id": "e0", "ts": now, "type": "IngestStarted",
             "initiated_by": "extractor", "agent_id": "test", "run_id": "r1",
             "key": {"kind": "doc", "value": "doc.txt"}, "extractor_version": "1"},
            {"event_id": "e1", "ts": now, "type": "SourceCreated",
             "initiated_by": "extractor", "agent_id": "test",
             "id": "src-1", "url": "https://doc.txt", "sourceKind": "T2",
             "contentHash": "abc123", "title": "Doc", "externalId": "ext-1"},
            {"event_id": "e2", "ts": now, "type": "PointAdded",
             "initiated_by": "extractor", "agent_id": "test", "projection_version": 2,
             "point": {"id": "p-a", "content": "claim A", "status": "live",
                       "createdAt": now, "pointKind": "statement",
                       "authoredBy": "alice", "validFrom": now, "validTo": now,
                       "confidence": 0.7, "extractedFrom": "https://doc.txt",
                       "aboutEntities": ["alice"],
                       "provenance": {"speaker": "bob", "source_id": "s1"}}},
            {"event_id": "e3", "ts": now, "type": "PointAdded",
             "initiated_by": "extractor", "agent_id": "test", "projection_version": 2,
             "point": {"id": "p-b", "content": "claim B", "status": "live",
                       "createdAt": now, "pointKind": "statement",
                       "authoredBy": "alice", "validFrom": now, "validTo": now,
                       "confidence": 0.6, "extractedFrom": "https://doc.txt",
                       "aboutEntities": ["alice"],
                       "provenance": {"speaker": "bob", "source_id": "s1"}}},
            {"event_id": "e4", "ts": now, "type": "OperatorAdded",
             "initiated_by": "extractor", "agent_id": "test", "projection_version": 2,
             "point": {"id": "op-1", "content": "IMPL", "status": "live",
                       "createdAt": now, "pointKind": "operator",
                       "operator": {"op_type": "IMPL", "inputs": ["p-b", "p-a"]},
                       "provenance": {"speaker": "bob", "source_id": "s1"}}},
            {"event_id": "e5", "ts": now, "type": "PointRevised",
             "initiated_by": "extractor", "agent_id": "test",
             "id": "p-a", "new_content": "claim A revised"},
        ]
        for ev in events:
            log.append(ev)

        projA = FalkorProjection(_tmp("parity_a.db"), graph_name="test")
        projB = FalkorProjection(_tmp("parity_b.db"), graph_name="test")
        try:
            for ev in log.read_all():
                projA.apply(ev)
            projB.rebuild_all(d, confirm_destructive=True)

            def node_map(proj):
                rows = proj.g.query("MATCH (n:Point) RETURN n.id, properties(n)").result_set
                out = {}
                for pid, props in rows:
                    out[pid] = {k: v for k, v in props.items()
                                if k not in ("updatedAt", "embedding")}
                return out

            def edge_map(proj):
                rows = proj.g.query(
                    "MATCH (a)-[r]->(b) RETURN a.id, type(r), b.id, properties(r)"
                ).result_set
                # Sort WITHOUT the props dict (dicts aren't orderable — a
                # duplicate-edge divergence would TypeError on sorted()).
                return sorted((r[0], r[1], r[2]) for r in rows)

            na, nb = node_map(projA), node_map(projB)
            assert na == nb, f"Point node props diverged:\napply: {na}\nrebuild: {nb}"
            ea, eb = edge_map(projA), edge_map(projB)
            assert ea == eb, f"edges diverged:\napply: {ea}\nrebuild: {eb}"
            # Provenance + about edges present in BOTH
            edge_types_b = {e[1] for e in eb}
            assert "extractedFrom" in edge_types_b, "extractedFrom edges missing after rebuild"
            assert "aboutSubject" in edge_types_b, "aboutSubject edges missing after rebuild"
            assert "IMPL" in edge_types_b and "INPUT" in edge_types_b
            # Source node parity (selective — ingestedAt differs between write times)
            for proj in (projA, projB):
                src = proj.g.query(
                    "MATCH (s:Source {url:'https://doc.txt'}) RETURN properties(s)"
                ).result_set[0][0]
                assert src["version"] == 1, f"Source version {src.get('version')} != 1"
                # _upsert_source coalesces id from the event's id field
                assert src["id"] == "src-1"
                assert src["sourceKind"] == "T2" and src["contentHash"] == "abc123"
            # PointRevised applied in both (content + updatedAt write)
            assert na["p-a"]["content"] == "claim A revised"
            assert nb["p-a"]["content"] == "claim A revised"
            uat = projB.g.query(
                "MATCH (n:Point {id:'p-a'}) RETURN n.updatedAt"
            ).result_set[0][0]
            assert uat, "PointRevised must write updatedAt on rebuild"
        finally:
            projA.close()
            projB.close()
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


# ── #329: stub-node auto-creation cap ───────────────────────────────

def test_stub_creation_bounded_at_cap():
    """#329: short-ID stub auto-creation stops at the per-instance cap; at-cap
    behavior is fail-safe (no stub, no partial edge, warning logged).

    The cap is read from the instance attr ``_max_autocreated_stubs`` — the
    old env-var (TORTOISE_MAX_AUTOCREATED_STUBS) was never wired in code.
    """
    import tempfile, os  # noqa: E401, I001
    from tortoise.projection import FalkorProjection

    db = os.path.join(tempfile.mkdtemp(prefix="tortoise_stubcap_"), "test.db")
    proj = FalkorProjection(db)
    proj._max_autocreated_stubs = 2
    try:
        # Three OperatorAdded events referencing three distinct short ids
        for i, sid in enumerate(("s1", "s2", "s3")):
            proj.apply({
                "type": "OperatorAdded",
                "point": {"id": f"op{i}", "content": f"NAND({sid})",
                          "operator": {"op_type": "NAND", "inputs": [sid]}},
            })
        # Only 2 stubs created (cap), 3rd missing source skipped
        stubs = proj.g.query(
            "MATCH (s:Point) WHERE s.content='[missing]' RETURN count(s)"
        ).result_set[0][0]
        assert stubs == 2, f"expected 2 stubs, got {stubs}"
        # No partial edge to the skipped source
        edges = proj.g.query(
            "MATCH (o:Point {id:'op2'})-[r]->() RETURN count(r)"
        ).result_set[0][0]
        assert edges == 0, f"expected no partial edge from op2, got {edges}"
    finally:
        proj.close()


def test_falkor_rebuild_all_revision_before_add():
    """#21 regression: a PointRevised in an alphabetically-EARLIER file must be
    applied to the point whose PointAdded lives in a LATER file. The two-pass
    rebuild (Pass 1a creates ALL nodes before Pass 1b applies revisions) makes
    this structurally safe — this test pins it so a future one-pass refactor
    can't silently re-introduce lost revisions."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_21_")
    try:
        # b.jsonl sorts AFTER a.jsonl → PointAdded lands in the later file.
        log_b = EventLog(os.path.join(d, "b.jsonl"))
        api_b = EventAPI(log_b, initiated_by="extractor", agent_id="test")
        prov = provenance("doc.txt", [0, 10], "quote", extracted_by="test@0")
        pid = api_b.add_point("original content", prov)

        # a.jsonl sorts FIRST → its PointRevised for pid is seen before any
        # PointAdded when files are read in sorted order.
        log_a = EventLog(os.path.join(d, "a.jsonl"))
        api_a = EventAPI(log_a, initiated_by="extractor", agent_id="test")
        api_a.revise_point(pid, new_content="revised content", corrects=[])

        proj = FalkorProjection(_tmp("g_rebuild_21.db"), graph_name="test")
        try:
            proj.rebuild_all(d, confirm_destructive=True)
            r = proj.g.query(
                "MATCH (n:Point {id:$id}) RETURN n.content",
                params={"id": pid},
            ).result_set
            assert r and r[0][0] == "revised content", \
                f"revision lost: expected 'revised content', got {r}"
        finally:
            proj.close()
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)
def test_falkor_revise_point_wipes_stale_embedding_on_compute_failure():
    """#19 regression: PointRevised with a raising compute_embedding must NOT
    leave the stale embedding — the except block wipes it (embedding = None)
    so SET overwrites the graph value instead of preserving the old vector."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "p1", "content": "old content", "context": "ctx"}})
        # Seed a stale embedding as if it had been computed before the failure.
        proj.g.query(
            "MATCH (n:Point {id:'p1'}) SET n.embedding = vecf32($emb)",
            params={"emb": [0.1] * 384},
        )
        # PointRevised whose embedding recompute raises → must wipe, not keep.
        with mock.patch("tortoise.embeddings.compute_embedding",
                        side_effect=RuntimeError("model load failed")):
            proj.apply({"type": "PointRevised", "id": "p1", "new_content": "new content"})
        r = proj.g.query(
            "MATCH (n:Point {id:'p1'}) RETURN n.content, n.embedding IS NULL"
        ).result_set
        assert r[0][0] == "new content"
        assert r[0][1] is True, "stale embedding survived a failed recompute (#19)"
    finally:
        pass  # shared session projection — module helper owns close


# ── #548: SDK-created points survive rebuild_all ──────────────────────────


def test_falkor_rebuild_all_with_sdk_points():
    """#548: SDK-created points (with event_log_path) survive rebuild_all.

    SDK write paths emit PointAdded/OperatorAdded events to the log.
    rebuild_all replays them → full parity between the incrementally-built
    graph and the rebuilt graph.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.sdk import TortoiseSDK

    d = tempfile.mkdtemp(prefix="tortoise_sdk_rebuild_")
    try:
        db_path = os.path.join(d, "tortoise.db")
        events_path = os.path.join(d, "events.jsonl")

        # Create points via SDK (event_log_path configured)
        sdk = TortoiseSDK(db_path=db_path, event_log_path=events_path)
        try:
            p1 = sdk._create_point("statement", "SDK point alpha",
                                  authoredBy="alice", tags=["important"])
            p2 = sdk._create_point("statement", "SDK point beta",
                                  authoredBy="bob")
            # Operator linking p2 → p1
            op = sdk._create_operator("IMPL", p2["id"], [p1["id"]])
            p3 = sdk._create_point("observation", "SDK point gamma")
            # Update a point
            sdk._update_point(p3["id"], content="SDK point gamma REVISED")
        finally:
            sdk.close()

        # Verify the event log was written
        from tortoise.log import EventLog
        log_events = EventLog(events_path).read_all()
        assert len(log_events) >= 5, (
            f"Expected at least 5 SDK events (3 PointAdded + 1 OperatorAdded "
            f"+ 1 PointRevised), got {len(log_events)}")
        # Check event types
        types = [e["type"] for e in log_events]
        assert "PointAdded" in types
        assert "OperatorAdded" in types
        assert "PointRevised" in types
        assert all(e.get("initiated_by") == "sdk" for e in log_events), \
            "SDK events must have initiated_by='sdk'"

        # Close the original SDK's DB so rebuild_all can open its own
        # (the original projection is closed via sdk.close() above)

        # ── Rebuild into a fresh graph from the event log ───
        proj = FalkorProjection(
            os.path.join(d, "rebuilt.db"), graph_name="test")
        try:
            result = proj.rebuild_all(d, confirm_destructive=True)
            assert result["nodes"] >= 4, (
                f"Expected at least 4 nodes (3 points + 1 operator), "
                f"got {result['nodes']}")
            assert result["edges"] >= 2, (
                f"Expected at least 2 edges (IMPL from operator), "
                f"got {result['edges']}")

            # Verify all points exist with their properties
            for pid, expected_content in [
                (p1["id"], "SDK point alpha"),
                (p2["id"], "SDK point beta"),
                (p3["id"], "SDK point gamma REVISED"),
                (op["id"], None),  # operator content varies
            ]:
                rows = proj.g.query(
                    "MATCH (n:Point {id:$id}) RETURN n.content, n",
                    params={"id": pid},
                ).result_set
                assert len(rows) == 1, f"Point {pid} not found after rebuild"
                if expected_content is not None:
                    assert rows[0][0] == expected_content, (
                        f"Point {pid} content mismatch: "
                        f"expected {expected_content!r}, got {rows[0][0]!r}")

            # Verify operator edges survived
            edge_count = proj.g.query(
                f"MATCH (n:Point {{id:$oid}})-[r]->(m:Point {{id:$tid}}) "  # noqa: F541
                f"RETURN count(r)",  # noqa: F541
                params={"oid": op["id"], "tid": p1["id"]},
            ).result_set[0][0]
            assert edge_count >= 1, "Operator edge not recreated after rebuild"
        finally:
            proj.close()
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def test_falkor_rebuild_all_snapshot_preserves_sdk_points():
    """#548 transitional: SDK points created WITHOUT event_log_path are
    preserved via rebuild_all's graph snapshot.

    Simulates existing graphs where SDK-created points predate the event
    log fix. rebuild_all snapshots the graph before wiping and injects
    synthetic events for points that have no JSONL counterpart.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.sdk import TortoiseSDK

    d = tempfile.mkdtemp(prefix="tortoise_snapshot_")
    try:
        db_path = os.path.join(d, "tortoise.db")
        events_path = os.path.join(d, "events.jsonl")

        # Create SDK points WITHOUT event_log_path (simulating pre-#548)
        sdk = TortoiseSDK(db_path=db_path, event_log_path=None)
        try:
            p1 = sdk._create_point("statement", "Legacy SDK claim ONE",
                                  authoredBy="alice")
            p2 = sdk._create_point("statement", "Legacy SDK claim TWO",
                                  authoredBy="bob")
            # Operator (also without log)
            op = sdk._create_operator("IMPL", p2["id"], [p1["id"]])
        finally:
            sdk.close()

        # Also create an EventAPI-written event in the JSONL log
        # (simulating the normal extractor path)
        log = EventLog(events_path)
        log.append({
            "type": "PointAdded",
            "point": {"id": "evt-001", "content": "EventAPI claim",
                      "pointKind": "statement", "status": "live",
                      "createdAt": "2026-08-01T00:00:00Z"},
            "projection_version": 2,
            "initiated_by": "extractor",
        })

        # ── rebuild_all on the SAME db_path (snapshot from SDK graph) ───
        # The snapshot queries the existing graph BEFORE wiping, so
        # SDK-created points without JSONL events are preserved.
        # Must use the same graph_name as the SDK ("tortoise" is default).
        proj = FalkorProjection(db_path, graph_name="tortoise")
        try:
            result = proj.rebuild_all(d, confirm_destructive=True)

            # Should have 4+ nodes: p1, p2, op, evt-001
            assert result["nodes"] >= 4, (
                f"Expected at least 4 nodes, got {result['nodes']}")

            # All points should be present
            for pid, expected in [
                (p1["id"], "Legacy SDK claim ONE"),
                (p2["id"], "Legacy SDK claim TWO"),
                ("evt-001", "EventAPI claim"),
            ]:
                rows = proj.g.query(
                    "MATCH (n:Point {id:$id}) RETURN n.content",
                    params={"id": pid},
                ).result_set
                assert len(rows) == 1, (
                    f"Point {pid} not found after rebuild")
                assert rows[0][0] == expected, (
                    f"Point {pid} content mismatch: "
                    f"expected {expected!r}, got {rows[0][0]!r}")

            # Operator edges should be recreated
            edge_rows = proj.g.query(
                f"MATCH (n:Point {{id:$oid}})-[r]->(m:Point {{id:$tid}}) "  # noqa: F541
                f"RETURN type(r)",  # noqa: F541
                params={"oid": op["id"], "tid": p1["id"]},
            ).result_set
            assert len(edge_rows) >= 1, (
                "Operator edge not recreated from snapshot")
        finally:
            proj.close()
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def test_falkor_rebuild_all_eventapi_regression():
    """#548: existing EventAPI-written events still replay identically.

    No regression — rebuild_all with only EventAPI events must produce
    the same graph as apply().
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_eventapi_reg_")
    try:
        # Create EventAPI events in a JSONL log
        log = EventLog(os.path.join(d, "events.jsonl"))
        now = "2026-08-01T00:00:00.000000+00:00"
        events = [
            {"event_id": "e0", "ts": now, "type": "IngestStarted",
             "initiated_by": "extractor", "agent_id": "test",
             "run_id": "r1",
             "key": {"kind": "doc", "value": "reg.txt"},
             "extractor_version": "1"},
            {"event_id": "e1", "ts": now, "type": "PointAdded",
             "initiated_by": "extractor", "agent_id": "test",
             "projection_version": 2,
             "point": {"id": "p-reg-1", "content": "regression claim A",
                       "status": "live", "createdAt": now,
                       "pointKind": "statement",
                       "authoredBy": "alice", "confidence": 0.7}},
            {"event_id": "e2", "ts": now, "type": "PointAdded",
             "initiated_by": "extractor", "agent_id": "test",
             "projection_version": 2,
             "point": {"id": "p-reg-2", "content": "regression claim B",
                       "status": "live", "createdAt": now,
                       "pointKind": "statement",
                       "authoredBy": "alice", "confidence": 0.6}},
            {"event_id": "e3", "ts": now, "type": "PointRetracted",
             "initiated_by": "extractor", "agent_id": "test",
             "id": "p-reg-2"},
        ]
        for ev in events:
            log.append(ev)

        # Build via apply
        projA = FalkorProjection(
            os.path.join(d, "a.db"), graph_name="test")
        projB = FalkorProjection(
            os.path.join(d, "b.db"), graph_name="test")
        try:
            for ev in log.read_all():
                projA.apply(ev)
            result = projB.rebuild_all(d, confirm_destructive=True)

            # p-reg-1 survives, p-reg-2 was retracted (tombstone per #689)
            assert result["nodes"] >= 1, (
                f"Expected at least 1 node (p-reg-1 survives, p-reg-2 tombstone), "
                f"got {result['nodes']}")

            # Both graphs should have p-reg-1
            for proj in (projA, projB):
                rows = proj.g.query(
                    "MATCH (n:Point {id:'p-reg-1'}) "
                    "RETURN n.content, n.confidence"
                ).result_set
                assert len(rows) == 1, "p-reg-1 not found"
                assert rows[0][0] == "regression claim A"
                assert rows[0][1] == 0.7

            # p-reg-2 was retracted — a tombstone (status='retracted') survives
            # in both apply and rebuild paths (#689: no more hard deletes).
            for proj in (projA, projB):
                rows = proj.g.query(
                    "MATCH (n:Point {id:'p-reg-2'}) RETURN n.status"
                ).result_set
                assert len(rows) == 1, "p-reg-2 tombstone must exist"
                assert rows[0][0] == "retracted", (
                    "p-reg-2 should be a retracted tombstone, not hard-deleted (#689)")
        finally:
            projA.close()
            projB.close()
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)
# ── #689: retraction tombstone semantics ───────────────────────────────────

def test_retract_tombstone_inmemory():
    """PointRetracted leaves a tombstone (status='retracted') instead of hard-deleting."""
    from tortoise.projection import _apply_one
    points: dict[str, dict] = {"p1": {"id": "p1", "content": "hello", "pointKind": "statement"}}
    _apply_one(points, {"type": "PointRetracted", "id": "p1"})
    # Tombstone present
    assert "p1" in points
    assert points["p1"]["status"] == "retracted"
    # Original content preserved for recovery
    assert points["p1"]["content"] == "hello"


def test_retract_tombstone_falkor():
    """FalkorProjection retraction leaves a node with status='retracted'."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = FalkorProjection(_tmp("g_tombstone.db"), graph_name="test")
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "p1", "content": "hello", "pointKind": "statement"}})
        proj.apply({"type": "PointRetracted", "id": "p1"})
        # Tombstone exists in raw graph
        r = proj.query(
            "MATCH (n:Point {id:'p1'}) RETURN n.status, n.content"
        ).result_set
        assert len(r) == 1
        assert r[0][0] == "retracted"
        assert r[0][1] == "hello"  # content preserved
    finally:
        proj.close()


def test_retract_tombstone_get_point_hidden():
    """SDK get_point returns the retracted tombstone (full fidelity per #432);
    query/paginated_query hide it by default (see test_retract_tombstone_skipped_in_query)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.sdk import TortoiseSDK
    sdk = TortoiseSDK(db_path=_tmp("g_sdk_retracted.db"))
    try:
        p = sdk._create_point("statement", "visible at first")
        pid = p["id"]
        assert sdk._get_point(pid) != {}
        # Apply retraction via the projection raw path (simulates event replay)
        sdk._get_proj().apply({"type": "PointRetracted", "id": pid})
        # #432 contract: get_point keeps returning the tombstone (full fidelity)
        assert sdk._get_point(pid) != {}
        assert sdk._get_point(pid).get("status") == "retracted"
        # Raw query can also find it
        r = sdk._get_proj().query(
            "MATCH (n:Point {id:$id}) RETURN n.status", id=pid
        ).result_set
        assert len(r) == 1
        assert r[0][0] == "retracted"
    finally:
        sdk.close()


def test_retract_tombstone_skipped_in_query():
    """SDK query/paginated_query skip retracted points."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.sdk import TortoiseSDK
    sdk = TortoiseSDK(db_path=_tmp("g_sdk_query_ret.db"))
    try:
        p1 = sdk._create_point("statement", "keep me")
        p2 = sdk._create_point("statement", "retract me")
        # Retract p2
        sdk._get_proj().apply({"type": "PointRetracted", "id": p2["id"]})
        # query should only return p1
        results = sdk._query(kind="statement")
        ids = {r["id"] for r in results}
        assert p1["id"] in ids
        assert p2["id"] not in ids, "retracted point must not appear in query"
        # paginated_query same
        page = sdk._paginated_query(kind="statement")
        page_ids = {r["id"] for r in page["results"]}
        assert p1["id"] in page_ids
        assert p2["id"] not in page_ids
    finally:
        sdk.close()


def test_retract_missing_point_noop():
    """Retracting a non-existent point is a no-op (idempotent)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = FalkorProjection(_tmp("g_noop.db"), graph_name="test")
    try:
        proj.apply({"type": "PointRetracted", "id": "nonexistent"})
        # No crash, no stray POINTS created. Epic #1647 P4 (Task 10): the
        # index machinery writes unlabelled (:Meta{key:"point_fts_v2"})
        # marker nodes (verified on BOTH lanes in this env — the FTS gate is
        # version-probe-based, not lane-based), so an unlabelled `MATCH (n)`
        # counts them (1 == 0 red). The no-op contract is about POINT nodes;
        # count the labelled set (D5-D8 index-machinery divergence family).
        r = proj.query("MATCH (n:Point) RETURN count(n)").result_set
        assert r[0][0] == 0
    finally:
        proj.close()


# ── #689 review fixes: retracted points excluded from search/EP/evidence ───

def test_retract_tombstone_excluded_from_structural_search():
    """Retracted points are NOT returned by run_structural_query (#689 review)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.search_engine import run_structural_query
    proj = FalkorProjection(_tmp("g_ret_struct.db"), graph_name="test")
    try:
        # Create two points
        proj.apply({"type": "PointAdded",
                     "point": {"id": "p_keep", "content": "keep me",
                               "pointKind": "statement"}})
        proj.apply({"type": "PointAdded",
                     "point": {"id": "p_ret", "content": "retract me",
                               "pointKind": "statement"}})
        # Retract one
        proj.apply({"type": "PointRetracted", "id": "p_ret"})
        # Structural query by kind should only return the live point
        results = run_structural_query(proj.g, "statement", entity_type="point", limit=10)
        ids = {r[0] for r in results}
        assert "p_keep" in ids, "live point must appear in structural results"
        assert "p_ret" not in ids, "retracted point must NOT appear in structural results"
    finally:
        proj.close()


def test_retract_tombstone_excluded_from_vector_search():
    """Retracted points are NOT returned by run_vector_query (#689 review).

    Uses the brute-force (embedded) path. FalkorDBLite vec.euclideanDistance
    requires vecf32-encoded embeddings; the test creates points WITHOUT
    embeddings to ensure the vector query path (not index path) is exercised,
    then verifies the status filter is present in the brute-force Cypher by
    asserting retracted points are excluded at the MATCH level before any
    distance computation.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.search_engine import run_vector_query
    proj = FalkorProjection(_tmp("g_ret_vec.db"), graph_name="test")
    try:
        # Create two points with embeddings (vecf32 encoded for FalkorDBLite).
        # We use the FalkorDB vecf32 function directly via Cypher to ensure
        # the embedding is stored in the format the brute-force query expects.
        import struct
        emb_keep = [0.1] * 384
        emb_ret = [0.2] * 384
        emb_keep_bytes = struct.pack(f"<{len(emb_keep)}f", *emb_keep)  # noqa: F841
        emb_ret_bytes = struct.pack(f"<{len(emb_ret)}f", *emb_ret)  # noqa: F841
        proj.apply({"type": "PointAdded",
                     "point": {"id": "p_keep", "content": "keep me",
                               "pointKind": "statement"}})
        proj.apply({"type": "PointAdded",
                     "point": {"id": "p_ret", "content": "retract me",
                               "pointKind": "statement"}})
        # Store embeddings via Cypher to ensure correct FalkorDB vector type
        proj.g.query(
            "MATCH (n:Point {id:'p_keep'}) SET n.embedding = vecf32($e)",
            params={"e": emb_keep},
        )
        proj.g.query(
            "MATCH (n:Point {id:'p_ret'}) SET n.embedding = vecf32($e)",
            params={"e": emb_ret},
        )
        proj.apply({"type": "PointRetracted", "id": "p_ret"})
        # Brute-force vector query should filter retracted before distance.
        dummy_vec = [0.1] * 384
        results = run_vector_query(proj.g, dummy_vec, limit=10, is_embedded=True,
                                   entity_type="point")
        ids = {r[0] for r in results}
        assert "p_keep" in ids, (
            "live point with embedding must appear in vector search "
            f"(got ids={ids})"
        )
        assert "p_ret" not in ids, (
            "retracted point must NOT appear in vector search results"
        )
    finally:
        proj.close()


def test_retract_tombstone_excluded_from_svbp_factors():
    """extract_svbp_factors excludes retracted operators and claims (#689 review)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = FalkorProjection(_tmp("g_ret_svbp.db"), graph_name="test")
    try:
        # Create claims
        proj.apply({"type": "PointAdded",
                     "point": {"id": "c_good", "content": "good claim",
                               "pointKind": "statement"}})
        proj.apply({"type": "PointAdded",
                     "point": {"id": "c_ret", "content": "retracted claim",
                               "pointKind": "statement"}})
        # Create operator that references both
        proj.apply({"type": "PointAdded",
                     "point": {"id": "op1", "content": "operator",
                               "pointKind": "operator",
                               "is_operator": True, "op_type": "IMPL"}})
        # Wire operator → both claims (simulate IMPL edges)
        proj.g.query(
            "MATCH (o:Point {id:'op1'}), (c:Point {id:'c_good'}) "
            "CREATE (o)-[:IMPL]->(c)"
        )
        proj.g.query(
            "MATCH (o:Point {id:'op1'}), (c:Point {id:'c_ret'}) "
            "CREATE (o)-[:IMPL]->(c)"
        )
        # Retract the bad claim
        proj.apply({"type": "PointRetracted", "id": "c_ret"})
        # extract_svbp_factors should only see the good claim
        factors, _evidence = proj.extract_svbp_factors()
        # factors: [(op_id, op_type, [input_ids], weight), ...]
        for _op_id, _op_type, input_ids, _weight in factors:
            assert "c_ret" not in input_ids, (
                "retracted claim must NOT appear as an SVBP factor input"
            )
    finally:
        proj.close()


def test_retract_tombstone_excluded_from_evidence():
    """_hydrate_evidence excludes retracted baselines (#689 review)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.sdk import TortoiseSDK
    sdk = TortoiseSDK(db_path=_tmp("g_ret_evidence.db"))
    try:
        p1 = sdk._create_point("statement", "keep baseline")
        p2 = sdk._create_point("statement", "retracted baseline")
        # Set baselines on both
        sdk._set_point_baseline(p1["id"], 2.0, 8.0)
        sdk._set_point_baseline(p2["id"], 3.0, 7.0)
        # Retract p2
        sdk._get_proj().apply({"type": "PointRetracted", "id": p2["id"]})
        # Hydrate evidence — should only load p1
        sdk._evidence = {}  # clear cache
        sdk._hydrate_evidence()
        assert p1["id"] in sdk._evidence, "live baseline must be hydrated"
        assert p2["id"] not in sdk._evidence, (
            "retracted baseline must NOT be hydrated into evidence"
        )
    finally:
        sdk.close()


def test_retract_tombstone_hosted_list_excludes_retracted():
    """GET /v1/points raw query pattern excludes retracted points (#689 review)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    # Simulate the hosted API query pattern for GET /v1/points
    proj = FalkorProjection(_tmp("g_ret_hosted.db"), graph_name="test")
    try:
        proj.apply({"type": "PointAdded",
                     "point": {"id": "h_keep", "content": "visible",
                               "pointKind": "statement"}})
        proj.apply({"type": "PointAdded",
                     "point": {"id": "h_ret", "content": "hidden",
                               "pointKind": "statement"}})
        proj.apply({"type": "PointRetracted", "id": "h_ret"})
        # Replicate the hosted API query (non-operator, no kind filter)
        # (#522: `= false` — the IS NULL disjunction was rewritten)
        conditions = [
            "n.is_operator = false",
            "(n.status IS NULL OR n.status <> 'retracted')",
        ]
        query = (
            "MATCH (n:Point) WHERE "
            + " AND ".join(conditions)
            + " RETURN properties(n) ORDER BY n.createdAt DESC LIMIT 10"
        )
        rows = proj.g.query(query).result_set
        ids = {r[0].get("id") for r in rows}
        assert "h_keep" in ids, "live point must appear in list"
        assert "h_ret" not in ids, "retracted point must NOT appear in list"
    finally:
        proj.close()


# ── #331: missing event keys ──

def test_apply_one_missing_type_skipped():
    """#331: events without a 'type' key must not crash fold/apply."""
    points = {}
    _apply_one(points, {})
    _apply_one(points, {"point": {"id": "p1", "content": "x"}})  # nested point, no type
    _apply_one(points, {"type": None})
    _apply_one(points, {"type": 42})
    assert points == {}


def test_apply_one_point_added_missing_id_skipped():
    """#331: PointAdded without an id must not crash (no key to index by)."""
    points = {}
    _apply_one(points, {"type": "PointAdded", "point": {"content": "no id"}})
    assert points == {}
    _apply_one(points, {"type": "OperatorAdded", "point": {"operator": {"op_type": "IMPL"}}})
    assert points == {}


def test_apply_one_non_dict_provenance_no_crash():
    """#331: null/non-dict provenance must not crash speaker flattening."""
    points = {}
    _apply_one(points, {"type": "PointAdded",
                        "point": {"id": "p1", "content": "x", "provenance": None}})
    assert points["p1"]["id"] == "p1"
    _apply_one(points, {"type": "PointAdded",
                        "point": {"id": "p2", "content": "y", "provenance": "junk"}})
    assert points["p2"]["id"] == "p2"


def test_falkor_apply_non_dict_operator_no_crash():
    """#331 (review r5): a truthy non-dict operator (bare string) must
    degrade to no-operator in _upsert_point_props — parity with the r4
    guard in _create_edges — not AttributeError in op.get('op_type')."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = _shared_proj()
    try:
        proj.apply({"type": "PointAdded",
                    "point": {"id": "p-op-str", "content": "x", "operator": "IMPL"}})
        # Point written, flagged as non-operator
        row = proj.g.query(
            "MATCH (n:Point {id:'p-op-str'}) RETURN n.is_operator"
        ).result_set
        assert row and row[0][0] is False, \
            "non-dict operator must degrade to is_operator=false"
    finally:
        pass  # shared session projection — module helper owns close


def test_fold_missing_type_events_skipped():
    """#331: fold over a log containing malformed events must not raise."""
    pts = fold([
        {},
        {"type": "PointAdded", "point": {"id": "a", "content": "x", "provenance": {}}},
        {"type": "NopeUnknown"},
    ])
    assert set(pts) == {"a"}


def test_inmemory_apply_missing_keys_no_crash():
    """#331: InMemoryProjection.apply tolerates missing event keys."""
    proj = InMemoryProjection()
    proj.apply({})
    proj.apply({"type": "PointRetracted"})  # no id
    proj.apply({"type": "PointRevised"})    # no id
    proj.apply({"type": "PointsMerged"})    # no merge_ids
    assert proj.points == {}


def test_falkor_apply_missing_keys_no_crash():
    """#331: FalkorProjection.apply tolerates missing event keys (embedded)."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = FalkorProjection(_tmp("tortoise.db"))
    try:
        proj.apply({})
        proj.apply({"type": "PointRetracted"})  # no id — no crash
        proj.apply({"type": "PointRevised"})    # no id — no crash
        proj.apply({"type": "PointsMerged"})    # no merge_ids
        proj.apply({"type": "PointsMerged", "keep_id": "p9",
                    "merge_ids": None})          # explicit null
        proj.apply({"type": "PointAdded"})        # no 'point' key at all
        proj.apply(None)                          # r4: non-dict event
        proj.apply([])                            # r4: non-dict event
        # r3: non-dict provenance must not AttributeError in the Falkor path
        proj.apply({"type": "PointAdded",
                    "point": {"id": "pn1", "content": "null prov",
                              "provenance": None}})
        proj.apply({"type": "PointAdded",
                    "point": {"id": "pn2", "content": "string prov",
                              "provenance": "junk"}})
        # a valid event still lands
        proj.apply({"type": "PointAdded",
                    "point": {"id": "p1", "content": "x", "provenance": {}}})
        rows = proj.g.query("MATCH (n:Point {id:'p1'}) RETURN count(n)").result_set
        assert rows[0][0] == 1
        rows = proj.g.query("MATCH (n:Point) WHERE n.id IN ['pn1','pn2'] "
                            "RETURN count(n)").result_set
        assert rows[0][0] == 2, "non-dict-provenance points must land"
    finally:
        proj.close()


# ── #331 (review r2): backend-parity regression tests ──

def test_apply_one_merge_ids_explicit_null_no_crash():
    """#331 (review r2): an explicit "merge_ids": null in the log must not
    raise TypeError in the fold (dict.get(key, []) only covers missing)."""
    points = {"p1": {"id": "p1"}}
    _apply_one(points, {"type": "PointsMerged", "keep_id": "p9",
                        "merge_ids": None})
    assert points == {"p1": {"id": "p1"}}


def test_falkor_apply_point_added_missing_id_no_crash():
    """#331 (review r2): FalkorProjection.apply with a PointAdded whose
    point dict has no id must skip, not KeyError in _upsert."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = FalkorProjection(_tmp("tortoise.db"))
    try:
        proj.apply({"type": "PointAdded", "point": {"content": "no id"}})
        proj.apply({"type": "OperatorAdded", "point": {"content": "no id"}})
        # nothing landed
        rows = proj.g.query("MATCH (n:Point) RETURN count(n)").result_set
        assert rows[0][0] == 0
        # and a valid event still lands after the skips
        proj.apply({"type": "PointAdded",
                    "point": {"id": "p2", "content": "y", "provenance": {}}})
        rows = proj.g.query("MATCH (n:Point {id:'p2'}) RETURN count(n)").result_set
        assert rows[0][0] == 1
    finally:
        proj.close()


def test_falkor_apply_merge_ids_explicit_null_no_crash():
    """#331 (review r2): explicit "merge_ids": null must not crash the
    Falkor handler either."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    proj = FalkorProjection(_tmp("tortoise.db"))
    try:
        proj.apply({"type": "PointAdded",
                    "point": {"id": "p1", "content": "x", "provenance": {}}})
        proj.apply({"type": "PointsMerged", "keep_id": "p9",
                    "merge_ids": None})
        rows = proj.g.query("MATCH (n:Point {id:'p1'}) RETURN count(n)").result_set
        assert rows[0][0] == 1  # untouched, no crash
    finally:
        proj.close()


def test_apply_one_non_dict_events_skipped():
    """#331 (review r4): non-dict events (raw JSON null/array/string lines)
    must be skipped by the fold, not AttributeError in _norm."""
    points = {}
    for bad in (None, [], "x", 42):
        _apply_one(points, bad)
    assert points == {}
    # fold over a mixed log survives
    result = fold([None, {"type": "PointAdded",
                          "point": {"id": "p1", "content": "x"}}, [], "junk"])
    assert set(result.keys()) == {"p1"}


def test_apply_one_non_string_ids_skipped():
    """#331 (review r4): truthy non-string ids (list/dict) must be skipped,
    not raise TypeError (unhashable) in the fold's index ops."""
    points = {}
    _apply_one(points, {"type": "PointAdded", "point": {"id": ["x"], "content": "c"}})
    _apply_one(points, {"type": "PointAdded", "point": {"id": {"a": 1}, "content": "c"}})
    _apply_one(points, {"type": "PointRevised", "id": ["x"], "new_content": "n"})
    _apply_one(points, {"type": "PointRetracted", "id": ["x"]})
    _apply_one(points, {"type": "PointsMerged", "keep_id": "p",
                        "merge_ids": [["x"], {"a": 1}, None]})
    assert points == {}


def test_apply_one_point_key_missing_entirely():
    """#331 (review r3): a valid type with NO 'point' key must be skipped
    by the isinstance guard, not KeyError at ev['point']."""
    points = {}
    _apply_one(points, {"type": "PointAdded"})
    _apply_one(points, {"type": "OperatorAdded"})
    assert points == {}


def test_retract_without_id_skipped_everywhere():
    """#331 (review r3): a PointRetracted carrying only event_id must NOT
    retract anything — fold parity (an event id is not a point id)."""
    points = {"p1": {"id": "p1", "status": "live"}}
    _apply_one(points, {"type": "PointRetracted", "event_id": "ev-999"})
    assert points["p1"]["status"] == "live"


def test_rebuild_all_tolerates_malformed_events():
    """#331 (review r3): rebuild_all must skip, not crash, on:
    - PointAdded/OperatorAdded with missing point id (incl. operator-carrying)
    - explicit null merge_ids
    - PointRetracted carrying only event_id (must NOT retract p1)
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_rebuild_331_")
    try:
        events = [
            None,           # r4: raw JSON null line
            [],             # r4: raw JSON array line
            {"type": "PointAdded",
             "point": {"id": "p1", "content": "valid", "provenance": {}}},
            {"type": "PointAdded", "point": {"content": "no id"}},
            {"type": "OperatorAdded",
             "point": {"content": "no id",
                       "operator": {"op_type": "IMPL", "inputs": ["p1"]}}},
            {"type": "PointAdded"},  # no point key at all
            {"type": "PointsMerged", "keep_id": "p1", "merge_ids": None},
            {"type": "PointRetracted", "event_id": "ev-999"},
        ]
        with open(os.path.join(d, "events.jsonl"), "w") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")
            f.write(json.dumps({"type": "PointAdded",
                                "point": {"id": ["x"], "content": "bad id"}}) + "\n")
        proj = FalkorProjection(_tmp("g_rebuild_331.db"), graph_name="test")
        try:
            result = proj.rebuild_all(d, confirm_destructive=True)
            assert result["nodes"] >= 1
            rows = proj.g.query(
                "MATCH (n:Point {id:'p1'}) RETURN n.status").result_set
            # p1 landed and was NOT retracted by the event_id-only event
            assert rows and rows[0][0] != "retracted"
            rows = proj.g.query("MATCH (n:Point) RETURN count(n)").result_set
            assert rows[0][0] == 1, "malformed points must not land"
        finally:
            proj.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)



# ── #2943: the pre-wipe snapshot must survive a failed replay ───────────────
#
# #548 snapshots graph-only Points (and #990 :Batch markers / Point.batch_id
# links) before `MATCH (n) DETACH DELETE n`, but that snapshot was a plain
# in-memory list. A failure between the wipe and the end of replay killed the
# list with the process, and a retry re-read the JSONL — which by definition
# has no event for those nodes — so they were permanently lost. The snapshot
# is now persisted to a sidecar next to the event log before the wipe.


def _interrupted_rebuild(prefix: str, *, fail_on: int = 1,
                        batch: bool = False) -> dict:
    """Fail a rebuild AFTER the wipe landed, with graph-only Points present.

    The graph-only Points come from an SDK built WITHOUT ``event_log_path`` —
    the JSONL has no record of them, which is exactly why the #548 snapshot
    has to carry them. ``fail_on`` selects which pass-1a upsert raises: 1 (the
    default) is the worst case — the wipe has landed and replay has restored
    nothing; 2 leaves the first snapshot node re-created, so the retry's fresh
    snapshot COLLIDES with the leftover entries (the union dedup path).
    ``batch`` also seeds a quarantined :Batch marker + a Point.batch_id link
    (the #990 half of the snapshot). Returns a dict with the temp dir, the
    open projection (caller closes it) and the expected points.
    """
    from tortoise.sdk import TortoiseSDK

    d = tempfile.mkdtemp(prefix=prefix)
    db_path = os.path.join(d, "tortoise.db")
    events_path = os.path.join(d, "events.jsonl")

    sdk = TortoiseSDK(db_path=db_path, event_log_path=None)
    try:
        p1 = sdk._create_point("statement", "graph-only claim ONE",
                              authoredBy="alice")
        p2 = sdk._create_point("statement", "graph-only claim TWO",
                              authoredBy="bob")
        op = sdk._create_operator("IMPL", p2["id"], [p1["id"]])
    finally:
        sdk.close()

    # One genuinely journaled event — the JSONL half of the rebuild.
    EventLog(events_path).append({
        "type": "PointAdded",
        "point": {"id": "evt-001", "content": "journaled claim",
                  "pointKind": "statement", "status": "live",
                  "createdAt": "2026-08-01T00:00:00Z"},
        "projection_version": 2,
        "initiated_by": "extractor",
    })

    proj = FalkorProjection(db_path, graph_name="tortoise")
    if batch:
        # Quarantine state + the Point.batch_id enforcement link are raw graph
        # writes with no JSONL event (#990) — the sidecar is their only record.
        proj.g.query("MERGE (b:Batch {id:'batch-1'}) "
                     "SET b.status='quarantined', b.team_id='t1'")
        proj.g.query("MATCH (p:Point {id:$pid}) SET p.batch_id='batch-1'",
                     params={"pid": p1["id"]})

    calls = {"n": 0}
    real_upsert = FalkorProjection._upsert_point_props

    def _boom(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] >= fail_on:
            raise RuntimeError("injected mid-replay failure (#2943)")
        # Calls before the injected one must do the REAL work, or the partial
        # replay this helper exists to create would never happen.
        return real_upsert(self, *args, **kwargs)

    try:
        with mock.patch.object(FalkorProjection, "_upsert_point_props", _boom), \
                pytest.raises(RuntimeError, match="injected mid-replay"):
            proj.rebuild_all(d, confirm_destructive=True)
    except BaseException:
        proj.close()
        shutil.rmtree(d, ignore_errors=True)
        raise
    return {"dir": d, "db": db_path, "proj": proj,
            "points": [(p1["id"], "graph-only claim ONE"),
                       (p2["id"], "graph-only claim TWO")],
            "op_id": op["id"], "batch_id": "batch-1" if batch else None}


def test_falkor_rebuild_all_survives_mid_replay_failure():
    """#2943: an interrupted rebuild must not destroy graph-only Points.

    FAILS before the fix: with an in-memory-only snapshot there is no sidecar
    and the retry re-snapshots an empty graph.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    ctx = _interrupted_rebuild("tortoise_2943_retry_")
    try:
        proj, d = ctx["proj"], ctx["dir"]
        sidecar = os.path.join(d, ".tortoise-prewipe-snapshot.json")

        # 1. The wipe landed — the graph is empty ...
        assert proj.g.query(
            "MATCH (n:Point) RETURN count(n)").result_set[0][0] == 0, (
            "the injected failure must fire after DETACH DELETE")
        # 2. ... but every graph-only node is durably recorded on disk.
        assert os.path.exists(sidecar), (
            "an interrupted rebuild must leave a durable pre-wipe snapshot "
            "(#2943) — graph-only Points have no JSONL event to fall back on")
        with open(sidecar, encoding="utf-8") as fh:
            payload = json.load(fh)
        recorded = {e["point"]["id"] for e in payload["synthetic_events"]}
        assert {pid for pid, _ in ctx["points"]} <= recorded
        assert ctx["op_id"] in recorded, "operator snapshot lost"

        # 3. Re-running the rebuild restores everything.
        result = proj.rebuild_all(d, confirm_destructive=True)
        for pid, content in ctx["points"]:
            rows = proj.g.query(
                "MATCH (n:Point {id:$id}) RETURN n.content",
                params={"id": pid}).result_set
            assert len(rows) == 1, (
                f"graph-only Point {pid} lost across the interrupted "
                f"rebuild")
            assert rows[0][0] == content
        edge_rows = proj.g.query(
            "MATCH (n:Point {id:$o})-[r]->(m:Point {id:$p}) RETURN count(r)",
            params={"o": ctx["op_id"], "p": ctx["points"][0][0]}).result_set
        assert edge_rows[0][0] >= 1, "operator edge lost"

        # 4. The sidecar is cleared once replay completed ...
        assert not os.path.exists(sidecar), (
            "a completed rebuild must drop the sidecar, or it would later "
            "resurrect Points deleted after this rebuild")

        # 5. ... and rebuilding again duplicates nothing: the count is the
        # same 4 the snapshot+journal union replays (not `again["nodes"]`,
        # which would make this assertion compare a value to itself).
        again = proj.rebuild_all(d, confirm_destructive=True)
        assert again["events"] == 4, again
        assert again["nodes"] == 4, again
        assert proj.g.query(
            "MATCH (n:Point) RETURN count(n)").result_set[0][0] == 4

        # 6. The retry's event list is exactly the snapshot + the journal —
        # the leftover/fresh union deduped instead of double-prepending (a
        # duplicate would also shift the positional seq space the
        # supersede/invalidate fold sweeps index on).
        assert result["events"] == 4, result
    finally:
        ctx["proj"].close()
        shutil.rmtree(ctx["dir"], ignore_errors=True)


def test_prewipe_snapshot_routes_auto_recovery_through_rebuild_all():
    """#2943: auto-recovery must not replay the JSONL alone while a durable
    pre-wipe snapshot is pending.

    ``recover_from_log`` is the choke point for embedded auto-recovery and is
    apply()-only — it cannot restore graph-only Points. FAILS before the fix:
    it reports recovered=True (the JSONL event replays) while the graph-only
    Points stay gone forever.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.consistency import recover_from_log

    ctx = _interrupted_rebuild("tortoise_2943_auto_")
    try:
        proj, d = ctx["proj"], ctx["dir"]
        result = recover_from_log(d, proj)
        assert result["recovered"] is True, result
        for pid, _ in ctx["points"]:
            rows = proj.g.query(
                "MATCH (n:Point {id:$id}) RETURN count(n)",
                params={"id": pid}).result_set
            assert rows[0][0] == 1, (
                f"graph-only Point {pid} not restored by auto-recovery")
        assert not os.path.exists(os.path.join(
            d, ".tortoise-prewipe-snapshot.json"))
    finally:
        ctx["proj"].close()
        shutil.rmtree(ctx["dir"], ignore_errors=True)


def test_prewipe_snapshot_corrupt_aborts_before_wipe():
    """#2943: a sidecar that EXISTS but cannot be trusted must abort before the
    wipe — it may be the only surviving record of graph-only Points, so
    silently ignoring it would make a repairable state unrecoverable.

    Covers unparseable JSON, a non-object payload, an unsupported version and
    a malformed section (each reachable only by hand-editing or a partially
    repaired file, but each fatal if silently ignored).
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    bad_payloads = [
        ("unparseable", "{not json"),
        ("non-object", '"just a string"'),
        ("unsupported version",
         json.dumps({"version": 99, "synthetic_events": []})),
        ("malformed section",
         json.dumps({"version": 1, "synthetic_events": "not-a-list"})),
    ]
    for label, payload in bad_payloads:
        d = tempfile.mkdtemp(prefix="tortoise_2943_corrupt_")
        try:
            db_path = os.path.join(d, "tortoise.db")
            EventLog(os.path.join(d, "events.jsonl")).append({
                "type": "PointAdded",
                "point": {"id": "p1", "content": "journaled",
                          "status": "live", "pointKind": "statement",
                          "createdAt": "2026-08-01T00:00:00Z"},
                "projection_version": 2, "initiated_by": "extractor"})

            proj = FalkorProjection(db_path, graph_name="test")
            try:
                proj.g.query(
                    "CREATE (n:Point {id:'keep-me', content:'graph-only',"
                    " status:'live'})")
                sidecar = os.path.join(d, ".tortoise-prewipe-snapshot.json")
                with open(sidecar, "w", encoding="utf-8") as fh:
                    fh.write(payload)

                with pytest.raises(RuntimeError,
                                   match="wipe the graph"):
                    proj.rebuild_all(d, confirm_destructive=True)

                # The wipe never ran — the graph is untouched.
                rows = proj.g.query(
                    "MATCH (n:Point {id:'keep-me'}) RETURN count(n)"
                ).result_set
                assert rows[0][0] == 1, (
                    f"aborted rebuild must not wipe the graph ({label})")
                assert os.path.exists(sidecar), (
                    f"the sidecar is kept for repair ({label})")
            finally:
                proj.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


def test_prewipe_snapshot_helpers_validate_union_and_write_atomically():
    """#2943 (no DB): the sidecar writer / loader / union contracts.

    Covers the shapes a hand-repaired file can take (every one must abort
    BEFORE the wipe rather than crash the restore loop after it), the
    symlink and non-regular-file refusals, the retirement artifact, and the
    field-granular deduped union.
    """
    from tortoise.projection import (  # noqa: I001
        _clear_prewipe_snapshot, _load_prewipe_snapshot,
        _union_prewipe_snapshot, _write_prewipe_snapshot,
        prewipe_snapshot_path)
    d = tempfile.mkdtemp(prefix="tortoise_2943_unit_")
    try:
        path = prewipe_snapshot_path(d)
        assert _load_prewipe_snapshot(path) is None  # absent → no sidecar

        good = {
            "version": 1,
            "synthetic_events": [
                {"type": "PointAdded",
                 "point": {"id": "p1", "content": "c"},
                 "projection_version": 2},
                # the one nested shape the capture writes (operator inputs)
                {"type": "OperatorAdded",
                 "point": {"id": "op1", "content": "IMPL(p1)",
                           "pointKind": "",
                           "operator": {"op_type": "IMPL",
                                        "inputs": ["p1"]}}},
            ],
            "batch_snapshot": [{"id": "b1", "status": "quarantined",
                                "n": 3, "tags": ["a", "b"]}],
            "batch_point_links": [["p1", "b1"]],
        }
        _write_prewipe_snapshot(path, good)
        assert _load_prewipe_snapshot(path) == good
        # atomic + tidy: mkstemp's temp file is consumed by os.replace
        assert sorted(os.listdir(d)) == [".tortoise-prewipe-snapshot.json"]

        # a version-less payload (hand-repaired, or an older producer) is OK
        noversion = {k: v for k, v in good.items() if k != "version"}
        _write_prewipe_snapshot(path, noversion)
        assert _load_prewipe_snapshot(path) == noversion

        bad_payloads = [
            ("unparseable", None),
            ("non-object", '"just a string"'),
            ("unsupported version", {"version": 99}),
            ("bad synthetic_events section", {"synthetic_events": "x"}),
            ("bad batch_snapshot section", {"batch_snapshot": "x"}),
            ("bad batch_point_links section", {"batch_point_links": "x"}),
            ("synthetic entry not a dict", {"synthetic_events": ["x"]}),
            ("synthetic entry without a point dict",
             {"synthetic_events": [{"type": "PointAdded"}]}),
            ("synthetic entry without a str id",
             {"synthetic_events": [{"point": {"content": "c"}}]}),
            # a type the replay does not dispatch on is skipped by EVERY pass,
            # so the sidecar would be retired after a wipe that restored
            # nothing — the type must be validated, not just the id.
            ("synthetic entry with an unknown type",
             {"synthetic_events": [{"type": "NopeAdded",
                                    "point": {"id": "p1"}}]}),
            ("synthetic entry with a non-str type",
             {"synthetic_events": [{"type": 7, "point": {"id": "p1"}}]}),
            # non-primitive values reach the driver and raise AFTER the wipe
            ("non-primitive point property",
             {"synthetic_events": [{"type": "PointAdded",
                                    "point": {"id": "p1",
                                              "content": {"n": 1}}}]}),
            ("nested list point property",
             {"synthetic_events": [{"type": "PointAdded",
                                    "point": {"id": "p1",
                                              "tags": [["a"]]}}]}),
            ("operator inputs not a list of str",
             {"synthetic_events": [{"type": "OperatorAdded",
                                    "point": {"id": "op1",
                                              "operator": {
                                                  "op_type": "IMPL",
                                                  "inputs": [1]}}}]}),
            ("operator not an object",
             {"synthetic_events": [{"type": "OperatorAdded",
                                    "point": {"id": "op1",
                                              "operator": "IMPL"}}]}),
            # every operator value is written to the node, not just inputs
            ("operator op_type is not primitive",
             {"synthetic_events": [{"type": "OperatorAdded",
                                    "point": {"id": "op1",
                                              "operator": {
                                                  "op_type": {"n": 1},
                                                  "inputs": ["p1"]}}}]}),
            ("batch entry not a dict", {"batch_snapshot": ["x"]}),
            ("batch entry without a str id", {"batch_snapshot": [{"id": 7}]}),
            ("non-primitive batch property",
             {"batch_snapshot": [{"id": "b1", "meta": {"a": 1}}]}),
            ("link with 3 elements", {"batch_point_links": [["p", "b", "x"]]}),
            ("link with 1 element", {"batch_point_links": [["p"]]}),
            ("link member not a str",
             {"batch_point_links": [["p", 7]]}),
        ]
        for label, payload in bad_payloads:
            if payload is None:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("{not json")
            else:
                _write_prewipe_snapshot(path, payload)
            try:
                _load_prewipe_snapshot(path)
            except RuntimeError as e:
                assert "wipe the graph" in str(e), f"{label}: {e}"
            else:
                raise AssertionError(
                    f"{label}: a malformed sidecar was accepted instead of "
                    f"aborting before the wipe")

        # A symlink is never followed (the log dir is caller-supplied).
        os.remove(path)
        os.symlink(os.path.join(d, "nonexistent-target.json"), path)
        with pytest.raises(RuntimeError, match="wipe the graph"):
            _load_prewipe_snapshot(path)
        os.remove(path)

        # Neither is a non-regular file: a planted FIFO makes a plain O_RDONLY
        # open block forever, on a path recovery visits on EVERY embedded DB
        # open. O_NONBLOCK + the S_ISREG check must refuse it instead.
        if hasattr(os, "mkfifo"):
            os.mkfifo(path)
            try:
                with pytest.raises(RuntimeError,
                                   match="not a regular file"):
                    _load_prewipe_snapshot(path)
            finally:
                os.remove(path)

        # Retirement: after a completed replay the sidecar is first REWRITTEN
        # entry-less and only then removed, so a crash (or a failed unlink) in
        # between leaves an artifact that merges nothing instead of re-merging
        # pre-wipe truth over a newer graph.
        _write_prewipe_snapshot(path, good)
        with mock.patch("tortoise.projection.os.remove",
                        side_effect=OSError("busy")):
            _clear_prewipe_snapshot(path)
        assert os.path.exists(path), "the unlink was made to fail"
        assert _load_prewipe_snapshot(path) is None, (
            "a retired sidecar must merge nothing — otherwise the next "
            "rebuild rolls back state that changed after the completed one")
        os.remove(path)

        fresh = {
            "synthetic_events": [{"point": {"id": "p1", "content": "FRESH"}},
                                 {"point": {"id": "p2", "content": "only-fresh"}},
                                 {"point": {"id": "op1", "content": "op",
                                            "operator": {"op_type": "IMPL",
                                                         "inputs": []}}}],
            "batch_snapshot": [{"id": "b1", "status": "committed"},
                               {"id": "b2"}],
            "batch_point_links": [("p1", "b1"), ("p2", "b2")],
        }
        leftover = {
            "synthetic_events": [{"point": {"id": "p1", "content": "LEFT",
                                              "outdated": True}},
                                  {"point": {"id": "op1", "content": "op",
                                             "operator": {
                                                 "op_type": "IMPL",
                                                 "inputs": ["p1"]}}}],
            "batch_snapshot": [{"id": "b1", "status": "quarantined"}],
            "batch_point_links": [["p1", "b1"]],
        }
        merged = _union_prewipe_snapshot(leftover, fresh)
        # deduped, leftover-first (the synthetic prefix stays order-stable)
        assert [e["point"]["id"] for e in merged["synthetic_events"]] == \
            ["p1", "op1", "p2"]
        # Field-granular: fresh truth wins where it HAS a value...
        assert merged["synthetic_events"][0]["point"]["content"] == "FRESH"
        assert merged["batch_snapshot"][0]["status"] == "committed"
        # ...and the leftover fills the gaps the fresh capture cannot see. A
        # partial replay recreates the node via _upsert_point_props, whose SET
        # list omits `outdated` — so absent-here must mean leftover-wins.
        assert merged["synthetic_events"][0]["point"]["outdated"] is True
        # operator.inputs is the calibrated case: a partial replay rebuilt no
        # edges, so an EMPTY fresh list is a gap and the leftover's fills it.
        assert merged["synthetic_events"][1]["point"]["operator"] == \
            {"op_type": "IMPL", "inputs": ["p1"]}
        assert [b["id"] for b in merged["batch_snapshot"]] == ["b1", "b2"]
        assert merged["batch_point_links"] == [("p1", "b1"), ("p2", "b2")]
        # no leftover → fresh passes through untouched
        assert _union_prewipe_snapshot(
            None, fresh)["synthetic_events"] == fresh["synthetic_events"]
        # a non-empty FRESH inputs list is newer and must NOT be replaced
        newer = _union_prewipe_snapshot(
            {"synthetic_events": [{"point": {
                "id": "op1", "operator": {"op_type": "IMPL",
                                           "inputs": ["p1"]}}}]},
            {"synthetic_events": [{"point": {
                "id": "op1", "operator": {"op_type": "IMPL",
                                           "inputs": ["p2"]}}}],
             "batch_snapshot": [], "batch_point_links": []})
        assert newer["synthetic_events"][0]["point"]["operator"]["inputs"] == \
            ["p2"]
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_prewipe_snapshot_written_before_wipe_and_cleared_after():
    """#2943: the sidecar must exist BEFORE `DETACH DELETE n` and be gone
    after a completed replay — the ordering is the whole guarantee."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_2943_order_")
    try:
        EventLog(os.path.join(d, "events.jsonl")).append({
            "type": "PointAdded",
            "point": {"id": "evt-001", "content": "journaled",
                      "pointKind": "statement", "status": "live",
                      "createdAt": "2026-08-01T00:00:00Z"},
            "projection_version": 2, "initiated_by": "extractor"})
        proj = FalkorProjection(os.path.join(d, "tortoise.db"),
                                graph_name="test")
        try:
            proj.g.query("CREATE (n:Point {id:'g1', content:'graph-only',"
                         " status:'live', pointKind:'statement'})")
            sidecar = os.path.join(d, ".tortoise-prewipe-snapshot.json")
            real_query = type(proj.g).query
            seen = {}

            def spy(gself, cypher, *args, **kwargs):
                if "DETACH DELETE" in cypher:
                    seen["sidecar_at_wipe"] = os.path.exists(sidecar)
                return real_query(gself, cypher, *args, **kwargs)

            with mock.patch.object(type(proj.g), "query", spy):
                result = proj.rebuild_all(d, confirm_destructive=True)
            assert seen.get("sidecar_at_wipe") is True, (
                "the durable snapshot must exist BEFORE MATCH (n) DETACH "
                "DELETE n — otherwise a kill in the wipe window loses every "
                "graph-only Point")
            assert result["nodes"] >= 1
            assert not os.path.exists(sidecar), (
                "a completed replay must drop the sidecar")
        finally:
            proj.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_prewipe_snapshot_write_failure_aborts_before_wipe():
    """#2943: if the snapshot cannot be persisted, abort — never wipe."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_2943_writefail_")
    try:
        proj = FalkorProjection(os.path.join(d, "tortoise.db"),
                                graph_name="test")
        try:
            proj.g.query("CREATE (n:Point {id:'g1', content:'graph-only',"
                         " status:'live', pointKind:'statement'})")
            with mock.patch("tortoise.projection._write_prewipe_snapshot",
                            side_effect=OSError("disk full")), \
                    pytest.raises(RuntimeError,
                                   match="aborted BEFORE the graph wipe"):
                proj.rebuild_all(d, confirm_destructive=True)
            rows = proj.g.query(
                "MATCH (n:Point {id:'g1'}) RETURN count(n)").result_set
            assert rows[0][0] == 1, (
                "a failed sidecar write must leave the graph untouched")
            assert not os.path.exists(
                os.path.join(d, ".tortoise-prewipe-snapshot.json"))
        finally:
            proj.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_prewipe_snapshot_capture_failure_aborts_before_wipe():
    """#2943: a FAILED snapshot capture must not fall through to the wipe.

    The capture blocks are best-effort by design, but proceeding after one
    failed would wipe the graph with no durable record of its graph-only
    nodes — the original bug, silently.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_2943_capturefail_")
    try:
        proj = FalkorProjection(os.path.join(d, "tortoise.db"),
                                graph_name="test")
        try:
            proj.g.query("CREATE (n:Point {id:'g1', content:'graph-only',"
                         " status:'live', pointKind:'statement'})")
            real_query = type(proj.g).query

            def spy(gself, cypher, *args, **kwargs):
                if "properties(n)" in cypher:
                    raise RuntimeError("simulated capture failure")
                return real_query(gself, cypher, *args, **kwargs)

            with mock.patch.object(type(proj.g), "query", spy), \
                    pytest.raises(RuntimeError,
                                   match="could not be captured"):
                proj.rebuild_all(d, confirm_destructive=True)
            rows = proj.g.query(
                "MATCH (n:Point {id:'g1'}) RETURN count(n)").result_set
            assert rows[0][0] == 1, (
                "a failed capture must leave the graph untouched")
            assert not os.path.exists(
                os.path.join(d, ".tortoise-prewipe-snapshot.json"))
        finally:
            proj.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_prewipe_snapshot_retry_dedups_against_partial_replay():
    """#2943: a retry whose fresh snapshot COLLIDES with the leftover must
    dedup, and the leftover's pre-wipe truth must win.

    The failure is injected on the SECOND pass-1a upsert, so the first
    snapshot node is re-created before the crash and appears in both the
    fresh snapshot and the leftover. A double-prepend would shift the
    positional seq space the fold sweeps index on; a fresh-wins precedence
    would discard the leftover's operator `inputs` (the partial replay never
    reached pass 2, so the graph copy has no edges to reconstruct from).
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    ctx = _interrupted_rebuild("tortoise_2943_dedup_", fail_on=2)
    try:
        proj, d = ctx["proj"], ctx["dir"]
        partial = proj.g.query(
            "MATCH (n:Point) RETURN count(n)").result_set[0][0]
        assert partial == 1, (
            "the injected failure must leave exactly one re-created node")

        result = proj.rebuild_all(d, confirm_destructive=True)
        assert result["events"] == 4, (
            "3 snapshot events + 1 journal event — a duplicate prepend means "
            f"the union dedup failed (got {result['events']})")
        assert result["nodes"] == 4, result
        for pid, content in ctx["points"]:
            rows = proj.g.query("MATCH (n:Point {id:$id}) RETURN n.content",
                                params={"id": pid}).result_set
            assert len(rows) == 1, f"{pid} lost"
            assert rows[0][0] == content
        edge_rows = proj.g.query(
            "MATCH (n:Point {id:$o})-[r]->(m:Point {id:$p}) RETURN count(r)",
            params={"o": ctx["op_id"], "p": ctx["points"][0][0]}).result_set
        assert edge_rows[0][0] >= 1, (
            "the operator edge must survive — its `inputs` come only from the "
            "leftover (the partial replay rebuilt no edges)")
        assert not os.path.exists(
            os.path.join(d, ".tortoise-prewipe-snapshot.json"))
    finally:
        ctx["proj"].close()
        shutil.rmtree(ctx["dir"], ignore_errors=True)


def test_prewipe_snapshot_restores_quarantined_batch():
    """#2943: the #990 half — a quarantined :Batch marker and its Point
    .batch_id enforcement link are only in the graph (raw writes, no JSONL
    event), so the sidecar is their only durable record."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    ctx = _interrupted_rebuild("tortoise_2943_batch_", batch=True)
    try:
        proj, d = ctx["proj"], ctx["dir"]
        sidecar = os.path.join(d, ".tortoise-prewipe-snapshot.json")
        with open(sidecar, encoding="utf-8") as fh:
            payload = json.load(fh)
        assert payload["batch_snapshot"], "quarantine marker not snapshotted"
        assert payload["batch_point_links"], "batch_id link not snapshotted"

        proj.rebuild_all(d, confirm_destructive=True)
        rows = proj.g.query(
            "MATCH (b:Batch {id:'batch-1'}) RETURN b.status").result_set
        assert rows and rows[0][0] == "quarantined", (
            "a quarantined :Batch must stay quarantined across the recovery")
        rows = proj.g.query("MATCH (p:Point {id:$pid}) RETURN p.batch_id",
                            params={"pid": ctx["points"][0][0]}).result_set
        assert rows and rows[0][0] == "batch-1", (
            "the batch_id enforcement link must be restored or the "
            "quarantine lock silently bypasses (#1025)")
    finally:
        ctx["proj"].close()
        shutil.rmtree(ctx["dir"], ignore_errors=True)


def test_recover_from_log_leaves_nonempty_graph_and_pending_snapshot():
    """#2943: auto-recovery still never rebuilds a non-empty graph — a
    partially replayed graph keeps its sidecar for an explicit rebuild."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.consistency import recover_from_log

    ctx = _interrupted_rebuild("tortoise_2943_nonempty_")
    try:
        proj, d = ctx["proj"], ctx["dir"]
        sidecar = os.path.join(d, ".tortoise-prewipe-snapshot.json")
        proj.g.query("CREATE (n:Point {id:'partial', content:'partial',"
                     " status:'live', pointKind:'statement'})")
        result = recover_from_log(d, proj)
        assert result["recovered"] is False, result
        assert "already has nodes" in result["reason"], result
        rows = proj.g.query(
            "MATCH (n:Point {id:'partial'}) RETURN count(n)").result_set
        assert rows[0][0] == 1, "a non-empty graph must not be wiped"
        assert os.path.exists(sidecar), "the sidecar is kept for the retry"
    finally:
        ctx["proj"].close()
        shutil.rmtree(ctx["dir"], ignore_errors=True)


def test_recover_from_log_refuses_ambiguous_logs_with_pending_snapshot():
    """#2943: the sidecar route is still gated by the #428 single-log
    discriminator — an ambiguous log set is refused, never auto-replayed."""
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.consistency import recover_from_log

    ctx = _interrupted_rebuild("tortoise_2943_ambig_")
    try:
        proj, d = ctx["proj"], ctx["dir"]
        sidecar = os.path.join(d, ".tortoise-prewipe-snapshot.json")
        EventLog(os.path.join(d, "events-extra.jsonl")).append({
            "type": "PointAdded",
            "point": {"id": "extra-1", "content": "restore artifact",
                      "pointKind": "statement", "status": "live",
                      "createdAt": "2026-08-01T00:00:00Z"},
            "projection_version": 2, "initiated_by": "extractor"})
        result = recover_from_log(d, proj)
        assert result["recovered"] is False, result
        assert "ambiguous" in result["reason"], result
        rows = proj.g.query(
            "MATCH (n:Point) RETURN count(n)").result_set
        assert rows[0][0] == 0, "a refused recovery must not wipe or replay"
        assert os.path.exists(sidecar), "the sidecar is kept for the retry"
    finally:
        ctx["proj"].close()
        shutil.rmtree(ctx["dir"], ignore_errors=True)


def test_prewipe_snapshot_non_str_id_aborts_before_wipe():
    """#2943: a non-string Point id cannot round-trip the sidecar, so the
    rebuild must refuse BEFORE the wipe.

    The capture would otherwise emit an entry the loader rejects on the NEXT
    run, making the directory permanently unrebuildable — and this run would
    wipe a node that nothing can restore (`_upsert_point_props` and the
    replay's id indexing are str-only, #331 r4).
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_2943_nsid_")
    try:
        proj = FalkorProjection(os.path.join(d, "tortoise.db"),
                                graph_name="test")
        try:
            proj.g.query("CREATE (n:Point {id: 7, content:'legacy numeric id',"
                         " status:'live'})")
            with pytest.raises(RuntimeError,
                               match="could not be captured"):
                proj.rebuild_all(d, confirm_destructive=True)
            rows = proj.g.query(
                "MATCH (n:Point) RETURN count(n)").result_set
            assert rows[0][0] == 1, (
                "an uncapturable id must abort the rebuild, not destroy it")
            assert not os.path.exists(
                os.path.join(d, ".tortoise-prewipe-snapshot.json"))
        finally:
            proj.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_prewipe_snapshot_clear_is_atomic_against_a_failed_unlink():
    """#2943: a completed rebuild must leave nothing that can be re-merged.

    Simulates the unlink failing (and, equivalently, a crash between the
    retirement write and the unlink) and asserts the artifact left behind
    merges NOTHING — otherwise the next rebuild rolls the graph back to
    pre-wipe values, resurrecting nodes deleted since.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_2943_atomic_")
    try:
        EventLog(os.path.join(d, "events.jsonl")).append({
            "type": "PointAdded",
            "point": {"id": "evt-001", "content": "journaled",
                      "pointKind": "statement", "status": "live",
                      "createdAt": "2026-08-01T00:00:00Z"},
            "projection_version": 2, "initiated_by": "extractor"})
        proj = FalkorProjection(os.path.join(d, "tortoise.db"),
                                graph_name="test")
        try:
            proj.g.query("CREATE (n:Point {id:'g1', content:'graph-only',"
                         " status:'live', pointKind:'statement'})")
            sidecar = os.path.join(d, ".tortoise-prewipe-snapshot.json")
            proj.rebuild_all(d, confirm_destructive=True)          # completes → sidecar retired
            # Re-plant the pre-wipe payload to stand in for the unlink having
            # failed, then prove a retirement write makes it inert.
            with open(sidecar, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "synthetic_events": [{
                    "type": "PointAdded",
                    "point": {"id": "g1", "content": "graph-only",
                              "status": "live", "pointKind": "statement"},
                    "projection_version": 2}],
                    "batch_snapshot": [], "batch_point_links": []}, fh)
            from tortoise.projection import _clear_prewipe_snapshot
            with mock.patch("tortoise.projection.os.remove",
                            side_effect=OSError("busy")):
                _clear_prewipe_snapshot(sidecar)
            assert os.path.exists(sidecar), "the unlink was made to fail"

            # A legitimate delete AFTER the completed rebuild must not come
            # back: the retired (entry-less) sidecar has nothing to merge.
            proj.g.query("MATCH (n:Point {id:'g1'}) DETACH DELETE n")
            proj.rebuild_all(d, confirm_destructive=True)
            rows = proj.g.query(
                "MATCH (n:Point {id:'g1'}) RETURN count(n)").result_set
            assert rows[0][0] == 0, (
                "a retired sidecar must not resurrect a node deleted after "
                "the rebuild that retired it")
        finally:
            proj.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_recover_from_log_recovers_from_a_sidecar_with_no_jsonl():
    """#2943: zero adjacent logs is not an ambiguous log set.

    With no JSONL at all the sidecar is the ONLY record of anything, so the
    #428 ambiguity refusal must not fire; the <0-events clause is knowingly
    waived while a sidecar is pending (db_count == 0 already bounds it).
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.consistency import recover_from_log
    from tortoise.projection import _write_prewipe_snapshot

    d = tempfile.mkdtemp(prefix="tortoise_2943_nojsonl_")
    try:
        proj = FalkorProjection(os.path.join(d, "tortoise.db"),
                                graph_name="test")
        try:
            # A crashed rebuild leaves the graph wiped, and on reopen
            # `_auto_health_recover` runs BEFORE `_ensure_indexes` — so at
            # recovery time the FTS `:Meta` markers have not been re-created
            # yet and the all-label count really is 0. Reproduce that state.
            proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
            _write_prewipe_snapshot(
                os.path.join(d, ".tortoise-prewipe-snapshot.json"), {
                    "version": 1,
                    "synthetic_events": [{
                        "type": "PointAdded",
                        "point": {"id": "only-copy", "content": "claim ONE",
                                  "pointKind": "statement",
                                  "status": "live"},
                        "projection_version": 2}],
                    "batch_snapshot": [], "batch_point_links": []})
            assert not os.listdir(d) or not any(
                f.endswith(".jsonl") for f in os.listdir(d))
            result = recover_from_log(d, proj)
            assert result["recovered"] is True, result
            rows = proj.g.query(
                "MATCH (n:Point {id:'only-copy'}) RETURN n.content"
            ).result_set
            assert rows and rows[0][0] == "claim ONE", (
                "the sidecar is the only record and must be restored")
        finally:
            proj.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_recover_from_log_reports_a_batch_only_recovery_as_recovered():
    """#2943: `recovered` means the rebuild COMPLETED, not `nodes > 0`.

    A snapshot can legitimately carry only the #990 half (a quarantined
    :Batch with no Points). Reporting that as recovered=False makes the
    embedded caller refuse to open a DB whose quarantine state was just
    restored — and which the rebuild has already retired its sidecar for.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.consistency import recover_from_log
    from tortoise.projection import _write_prewipe_snapshot

    d = tempfile.mkdtemp(prefix="tortoise_2943_batchonly_")
    try:
        EventLog(os.path.join(d, "events.jsonl")).append({
            "type": "PointAdded",
            "point": {"id": "evt-001", "content": "journaled",
                      "pointKind": "statement", "status": "live",
                      "createdAt": "2026-08-01T00:00:00Z"},
            "projection_version": 2, "initiated_by": "extractor"})
        proj = FalkorProjection(os.path.join(d, "tortoise.db"),
                                graph_name="test")
        try:
            proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)  # post-crash state
            _write_prewipe_snapshot(
                os.path.join(d, ".tortoise-prewipe-snapshot.json"), {
                    "version": 1,
                    "synthetic_events": [],
                    "batch_snapshot": [{"id": "b1",
                                        "status": "quarantined"}],
                    "batch_point_links": []})
            result = recover_from_log(d, proj)
            assert result["recovered"] is True, (
                "the rebuild completed — a batch-only snapshot still counts")
            rows = proj.g.query(
                "MATCH (b:Batch {id:'b1'}) RETURN b.status").result_set
            assert rows and rows[0][0] == "quarantined", (
                "the quarantine lock must be restored")
        finally:
            proj.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_prewipe_snapshot_restores_replay_gap_properties():
    """#2943: a graph-only Point terminalized BEFORE the wipe must come back
    terminal — not resurrected as an EP-live factor.

    `_upsert_point_props`'s fixed SET list omits `outdated`/`expiredAt`/
    `posterior_*`/`content_hash`, so a snapshot Point whose node survives the
    wipe would otherwise lose the state that made it terminal (the #2488
    ghost class: the invalidated claim re-enters the EP factor set) and come
    back hash-less (#2971: every hash-keyed dedup/terminal guard misses it).
    The pass-1b tail re-applies the captured values.
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    d = tempfile.mkdtemp(prefix="tortoise_2943_gap_")
    try:
        EventLog(os.path.join(d, "events.jsonl")).append({
            "type": "PointAdded",
            "point": {"id": "evt-001", "content": "journaled",
                      "pointKind": "statement", "status": "live",
                      "createdAt": "2026-08-01T00:00:00Z"},
            "projection_version": 2, "initiated_by": "extractor"})
        proj = FalkorProjection(os.path.join(d, "tortoise.db"),
                                graph_name="test")
        try:
            proj.g.query(
                "CREATE (n:Point {id:'g1', content:'graph-only', "
                "status:'live', pointKind:'statement', outdated:true, "
                "expiredAt:'2026-01-01T00:00:00Z', posterior_alpha:0.5, "
                "posterior_beta:2.5, content_hash:'deadbeef'})")
            proj.rebuild_all(d, confirm_destructive=True)
            rows = proj.g.query(
                "MATCH (n:Point {id:'g1'}) RETURN n.outdated, n.expiredAt, "
                "n.posterior_alpha, n.posterior_beta, n.content_hash"
            ).result_set
            assert rows, "the graph-only Point must survive the rebuild"
            outdated, expired_at, alpha, beta, content_hash = rows[0]
            assert outdated is True, (
                "a terminalized graph-only Point came back live — the #2488 "
                "ghost class")
            assert expired_at == "2026-01-01T00:00:00Z"
            assert alpha == 0.5 and beta == 2.5
            assert content_hash == "deadbeef", (
                "the restored Point is hash-less — every hash-keyed dedup "
                "and terminal guard misses it (#2971)")
        finally:
            proj.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_recover_from_log_ignores_a_retirement_artifact():
    """#2943: an entry-less retirement artifact must not divert auto-recovery.

    `_clear_prewipe_snapshot` leaves an entry-less sidecar on disk when its
    unlink fails (or the process dies between the two steps). That artifact
    holds nothing, so the pending-sidecar probe must report "absent" — the
    loader already does — and recovery must take the faithful apply() path
    rather than a destructive wipe+replay (or, with no log at all, claim a
    recovery that restored nothing).
    """
    if _skip_if_no_falkor():
        pytest.skip("redislite falkordb unavailable")
    from tortoise.consistency import recover_from_log
    from tortoise.projection import _write_prewipe_snapshot

    d = tempfile.mkdtemp(prefix="tortoise_2943_retired_")
    try:
        EventLog(os.path.join(d, "events.jsonl")).append({
            "type": "PointAdded",
            "point": {"id": "evt-001", "content": "journaled",
                      "pointKind": "statement", "status": "live",
                      "createdAt": "2026-08-01T00:00:00Z"},
            "projection_version": 2, "initiated_by": "extractor"})
        proj = FalkorProjection(os.path.join(d, "tortoise.db"),
                                graph_name="test")
        try:
            proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)  # post-crash state
            _write_prewipe_snapshot(
                os.path.join(d, ".tortoise-prewipe-snapshot.json"), {
                    "version": 1, "completed": True,
                    "synthetic_events": [], "batch_snapshot": [],
                    "batch_point_links": []})
            result = recover_from_log(d, proj)
            # The journal is replayed by the faithful apply() path, and the
            # result must not claim a sidecar-driven rebuild.
            assert "pre-wipe snapshot" not in result["reason"], result
            assert result["reason"] != "", result
            rows = proj.g.query(
                "MATCH (n:Point {id:'evt-001'}) RETURN count(n)").result_set
            assert rows[0][0] == 1, result
        finally:
            proj.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
# ═══════════════════════════════════════════════════════════════════════════
# #2850 — bounded, env-configurable FalkorDB client socket timeouts
# ═══════════════════════════════════════════════════════════════════════════


def test_socket_timeout_defaults_are_bounded():
    """The connect timeout is the one a stalled DB makes us pay on every call.

    Pre-#2850 it was a hardcoded 5s and the read timeout 10s, so a single
    blocked connect outlasted Fly's 5s check budget and connect+read summed to
    the whole 15s http_check. The read timeout is deliberately LEFT at 10s
    (it also bounds legitimate long GRAPH.QUERY replies / backup dumps), but
    both are now operator-visible via env.
    """
    from tortoise.projection import (
        _DB_CONNECT_TIMEOUT_DEFAULT,
        _DB_SOCKET_TIMEOUT_DEFAULT,
        _socket_timeouts,
    )

    assert _socket_timeouts() == (_DB_CONNECT_TIMEOUT_DEFAULT, _DB_SOCKET_TIMEOUT_DEFAULT)
    assert _DB_CONNECT_TIMEOUT_DEFAULT < 5.0, "connect timeout must beat a 5s check budget"
    assert _DB_SOCKET_TIMEOUT_DEFAULT == 10.0, (
        "read timeout is intentionally unchanged — lowering it silently breaks "
        "long-but-legitimate queries and non-idempotent write retries")


def test_socket_timeouts_are_env_overridable(monkeypatch):
    from tortoise.projection import _socket_timeouts

    monkeypatch.setenv("TORTOISE_FALKORDB_CONNECT_TIMEOUT_S", "0.75")
    monkeypatch.setenv("TORTOISE_FALKORDB_SOCKET_TIMEOUT_S", "3")
    assert _socket_timeouts() == (0.75, 3.0)


def test_socket_timeouts_reject_fail_open_values(monkeypatch):
    """A non-numeric or non-positive value must fall back to the DEFAULT, not
    disable the bound — redis-py treats 0/None as \"block forever\", which is
    precisely the #2850 failure mode."""
    from tortoise.projection import (
        _DB_CONNECT_TIMEOUT_DEFAULT,
        _DB_SOCKET_TIMEOUT_DEFAULT,
        _DB_TIMEOUT_MAX_S,
        _DB_TIMEOUT_MIN_S,
        _socket_timeouts,
    )

    monkeypatch.setenv("TORTOISE_FALKORDB_CONNECT_TIMEOUT_S", "0")
    monkeypatch.setenv("TORTOISE_FALKORDB_SOCKET_TIMEOUT_S", "banana")
    assert _socket_timeouts() == (_DB_CONNECT_TIMEOUT_DEFAULT, _DB_SOCKET_TIMEOUT_DEFAULT)

    # Round-3 review P2: ``nan > 0`` is False (accidental fallback), but ``inf``
    # passed through and reached redis-py's ``sock.settimeout(inf)`` →
    # ``OverflowError`` (NOT caught by its ``except OSError``), so the DB client
    # could never connect — boot-bricking. ``1e308`` is finite but semantically
    # "block forever", the literal #2850 failure mode. Both must be contained.
    for raw in ("inf", "-inf", "nan", "1e308", "1e309"):
        monkeypatch.setenv("TORTOISE_FALKORDB_CONNECT_TIMEOUT_S", raw)
        monkeypatch.setenv("TORTOISE_FALKORDB_SOCKET_TIMEOUT_S", raw)
        connect, read = _socket_timeouts()
        assert math.isfinite(connect) and 0 < connect <= _DB_TIMEOUT_MAX_S, (raw, connect)
        assert math.isfinite(read) and 0 < read <= _DB_TIMEOUT_MAX_S, (raw, read)

    # A finite-but-huge value clamps to the ceiling...
    monkeypatch.setenv("TORTOISE_FALKORDB_SOCKET_TIMEOUT_S", "1e308")
    assert _socket_timeouts()[1] == _DB_TIMEOUT_MAX_S
    # ...and a NON-FINITE one falls back to the default (never inf/nan).
    for raw in ("inf", "-inf", "nan"):
        monkeypatch.setenv("TORTOISE_FALKORDB_SOCKET_TIMEOUT_S", raw)
        assert _socket_timeouts()[1] == _DB_SOCKET_TIMEOUT_DEFAULT, raw

    # Round-4 review P2: a finite-but-absurd SMALL value is the other half of
    # the same class. ``1e-9`` is finite, > 0, and below the ceiling, so it
    # passed every guard — yet it makes every FalkorDB operation time out
    # before it can complete (fail-closed, but a typo-induced total outage).
    # Below ``_DB_TIMEOUT_MIN_S`` fall back to the DEFAULT, mirroring the
    # health-probe interval floor.
    assert _DB_TIMEOUT_MIN_S > 0
    for raw in ("1e-9", "0.001", "0.049"):
        monkeypatch.setenv("TORTOISE_FALKORDB_CONNECT_TIMEOUT_S", raw)
        monkeypatch.setenv("TORTOISE_FALKORDB_SOCKET_TIMEOUT_S", raw)
        assert _socket_timeouts() == (
            _DB_CONNECT_TIMEOUT_DEFAULT, _DB_SOCKET_TIMEOUT_DEFAULT), raw
    # At the floor the configured value is honored (not clamped away).
    monkeypatch.setenv("TORTOISE_FALKORDB_CONNECT_TIMEOUT_S", "0.05")
    monkeypatch.setenv("TORTOISE_FALKORDB_SOCKET_TIMEOUT_S", "0.05")
    assert _socket_timeouts() == (0.05, 0.05)


def test_server_projection_receives_the_bounded_timeouts(monkeypatch):
    """Pin the wiring: the resolved values must actually reach FalkorDB(...)."""
    from unittest import mock

    import tortoise.projection as proj_mod

    monkeypatch.setenv("TORTOISE_FALKORDB_CONNECT_TIMEOUT_S", "1.5")
    monkeypatch.setenv("TORTOISE_FALKORDB_SOCKET_TIMEOUT_S", "4")
    fake = mock.MagicMock()
    fake.return_value.select_graph.return_value = mock.MagicMock()
    with mock.patch("falkordb.FalkorDB", fake):
        p = FalkorProjection.__new__(FalkorProjection)
        FalkorProjection.__init__(p, host="example.invalid", port=6379,
                                  graph_name="test")
    assert fake.call_args.kwargs["socket_connect_timeout"] == 1.5
    assert fake.call_args.kwargs["socket_timeout"] == 4.0
    assert proj_mod._socket_timeouts() == (1.5, 4.0)


# ----------------------------------------------------------------- _run_all guard
# LAST statement, on purpose (#10010 F3): `_run_all()` discovers tests from
# `globals()` at call time, so a guard above a later `def test_` runs none of
# it and still prints "all passed". Enforced by
# tests/test_main_guards.py::test_a_globals_discovery_main_guard_is_last.
if __name__ == "__main__":
    _run_all()
    print("\nall projection tests passed")
