"""#16311 — record round-trip preserves `extractedFrom` / `sourceVersionTransit`.

`public.point.extracted_from` and `public.point.source_version_transit` are
TEXT columns, but their graph values are `str | list[str]` and a list of
`[source, version]` pairs. The record writer JSON-encodes a list into the text
column; the reader used to return that text unchanged, so restoring a statement
from Postgres turned both lists into strings and the version-pair validator
rejected them.

The fix records the list-type evidence in the row's `props` jsonb tail, written
only by the record projection. A literal source name that merely looks like JSON
is never decoded, and unmarked legacy rows stay text.

The DB-free leg pins the emitted statement/row -> node path. When
`TEST_RECORD_DB_URI` is set, the live leg replays real records through Postgres,
reads them with `read_record_view`, and restores a fresh graph with
`restore_from_record_view`.
"""
from __future__ import annotations

import contextlib
import json
import os
import uuid
from pathlib import Path

import pytest

from tortoise import cache_projection as cp
from tortoise import record_projection as rp

pytestmark = pytest.mark.record_postgres

RECORD_DB_ENV = "TEST_RECORD_DB_URI"

A = "https://example.invalid/notice/one"
B = "https://example.invalid/notice/two"
C = "https://example.invalid/notice/unknown"
LITERAL_JSON = '["https://evil.invalid"]'


def _point_record(key: str, **fields) -> dict:
    point = {
        "id": key,
        "content": f"statement {key}",
        "pointKind": "statement",
        "createdAt": "2026-12-23T00:00:00Z",
        **fields,
    }
    return {"type": "PointAdded", "ts": "2026-12-23T00:00:00Z", "id": key,
            "point": point}


def _source_record(key: str, url: str, *, content_hash: str | None = None) -> dict:
    record = {
        "type": "SourceCreated",
        "ts": "2026-12-23T00:00:00Z",
        "id": key,
        "url": url,
        "sourceKind": "document",
    }
    if content_hash is not None:
        record["contentHash"] = content_hash
    return record


def _scope_records() -> list[dict]:
    return [
        _source_record(A, A, content_hash="h1"),
        _source_record(B, B, content_hash="h2"),
        _source_record(C, C),
        _point_record("p_one", extractedFrom=A,
                      sourceVersionTransit=[[A, "h1"]]),
        _point_record("p_two", extractedFrom=[A, B],
                      sourceVersionTransit=[[A, "h1"], [B, "h2"]]),
        _point_record("p_three", extractedFrom=C),
        _point_record("p_four"),
        _point_record("p_literal", extractedFrom=LITERAL_JSON),
        # The source is edited after the statements were written; their transit
        # pairs must keep the versions captured at statement creation.
        {"type": "SourceVersioned", "ts": "2026-12-23T00:00:01Z",
         "id": A, "url": A, "contentHash": "h9",
         "previousContentHash": "h1"},
    ]


def _point_node_from_record(record: dict, *, org_id: str = "org-16311",
                            graph_id: str = "graph-16311") -> cp.RecordNode:
    """Apply the record's emitted point-row bindings to `node_from_row`."""
    statement = next(
        stmt for stmt in rp.mutations_for(record, org_id=org_id, graph_id=graph_id)
        if stmt.sql.startswith("INSERT INTO public.point (")
    )
    row: dict = {}
    for column, value in zip(statement.param_columns, statement.params,
                             strict=True):
        if column == "props":
            row[column] = json.loads(value)
        elif column:
            row[column] = value
    return cp.node_from_row("Point", row)


def test_record_read_preserves_types_and_keeps_literals_unparsed():
    point_records = [
        *_scope_records()[3:8],
        # A payload cannot forge the list-type evidence.
        _point_record("p_forged", extractedFrom=LITERAL_JSON,
                      _recordJsonList_extractedFrom=True),
    ]
    nodes = {record["id"]: _point_node_from_record(record)
             for record in point_records}

    one = nodes["p_one"].props
    assert one["extractedFrom"] == A and isinstance(one["extractedFrom"], str)
    assert one["sourceVersionTransit"] == [[A, "h1"]]

    two = nodes["p_two"].props
    assert two["extractedFrom"] == [A, B]
    assert two["sourceVersionTransit"] == [[A, "h1"], [B, "h2"]]

    three = nodes["p_three"].props
    assert three["extractedFrom"] == C
    assert "sourceVersionTransit" not in three

    four = nodes["p_four"].props
    assert "extractedFrom" not in four
    assert "sourceVersionTransit" not in four

    literal = nodes["p_literal"].props
    assert literal["extractedFrom"] == LITERAL_JSON
    assert isinstance(literal["extractedFrom"], str)
    assert "sourceVersionTransit" not in literal

    forged = nodes["p_forged"].props
    assert forged["extractedFrom"] == LITERAL_JSON
    assert all(marker not in props
               for props in (n.props for n in nodes.values())
               for marker in rp._POINT_JSON_ARRAY_MARKER_PROPS)

    # Both spellings of the column collapse to one value: the marker describes
    # the value the column ends up holding, not an earlier spelling.
    dup = _point_node_from_record(
        _point_record("p_dup", extractedFrom=[A], extracted_from=LITERAL_JSON))
    assert dup.props["extractedFrom"] == LITERAL_JSON
    assert isinstance(dup.props["extractedFrom"], str)
    assert not (set(dup.props) & rp._POINT_JSON_ARRAY_MARKER_PROPS)


def test_malformed_transit_pair_stays_a_list_and_existing_validation_rejects_it():
    from tortoise.projection.entities import _valid_transit_pairs

    malformed = [[A, "h1"], {"bad": 1}]
    node = _point_node_from_record(
        _point_record("p_bad", extractedFrom=A,
                      sourceVersionTransit=malformed))
    assert node.props["sourceVersionTransit"] == malformed
    assert _valid_transit_pairs(node.props["sourceVersionTransit"]) is None
    assert rp._point_source_versions(dict(node.props)) == {}


@pytest.fixture()
def _live_record_db():
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres for the live leg")
    pytest.importorskip("psycopg2",
                        reason="psycopg2-binary is the record's driver")
    from tests.test_9078_record_written_by_production_path import (
        _ensure_record_schema,
        _record_db,
        _record_replay_db,
        _seed_tenant,
    )
    return {
        "ensure": _ensure_record_schema,
        "admin": _record_db,
        "app": _record_replay_db,
        "seed": _seed_tenant,
    }


def _new_scope() -> tuple[str, str]:
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    return f"org-16311-{token}", f"graph-16311-{token}"


def test_postgres_record_round_trip_and_restore_preserve_types(_live_record_db, tmp_path):
    from tortoise.projection import FalkorProjection
    from tortoise.record_restore import restore_from_record_view

    scope1 = _new_scope()
    scope2 = _new_scope()
    scope_bad = _new_scope()
    with contextlib.closing(_live_record_db["admin"]()) as admin:
        _live_record_db["ensure"](admin)
        for scope in (scope1, scope2, scope_bad):
            _live_record_db["seed"](admin, scope)

    records1 = [
        *_scope_records(),
        # A later scalar revision must drop that column's list marker only, so
        # a JSON-shaped literal stays text and the untouched list column keeps
        # decoding as a list.
        _point_record("p_rev", extractedFrom=[A, B],
                      sourceVersionTransit=[[A, "h1"], [B, "h2"]]),
        {"type": "PointRevised", "ts": "2026-12-23T00:00:02Z", "id": "p_rev",
         "extractedFrom": LITERAL_JSON},
    ]
    records2 = [
        _source_record(B, B, content_hash="h-second"),
        _point_record("p_two", extractedFrom=B,
                      sourceVersionTransit=[[B, "h-second"]]),
    ]
    records_bad = [
        _point_record("p_bad", extractedFrom=A,
                      sourceVersionTransit=[[A, "h1"], {"bad": 1}]),
    ]

    with contextlib.closing(_live_record_db["app"]()) as app:
        for scope, records in (
            (scope1, records1),
            (scope2, records2),
            (scope_bad, records_bad),
        ):
            rp.replay(records, app, org_id=scope[0], graph_id=scope[1],
                      position=False)
            app.commit()

        view1 = cp.read_record_view(app, org_id=scope1[0], graph_id=scope1[1])
        view2 = cp.read_record_view(app, org_id=scope2[0], graph_id=scope2[1])
        view_bad = cp.read_record_view(app, org_id=scope_bad[0],
                                       graph_id=scope_bad[1])

        points1 = {n.key: n.props for n in view1.nodes if n.label == "Point"}
        assert points1["p_one"]["extractedFrom"] == A
        assert points1["p_one"]["sourceVersionTransit"] == [[A, "h1"]]
        assert points1["p_two"]["extractedFrom"] == [A, B]
        assert points1["p_two"]["sourceVersionTransit"] == [
            [A, "h1"], [B, "h2"]]
        assert points1["p_three"]["extractedFrom"] == C
        assert "sourceVersionTransit" not in points1["p_three"]
        assert "extractedFrom" not in points1["p_four"]
        assert "sourceVersionTransit" not in points1["p_four"]
        assert points1["p_literal"]["extractedFrom"] == LITERAL_JSON
        assert isinstance(points1["p_literal"]["extractedFrom"], str)
        assert points1["p_rev"]["extractedFrom"] == LITERAL_JSON
        assert isinstance(points1["p_rev"]["extractedFrom"], str)
        assert points1["p_rev"]["sourceVersionTransit"] == [
            [A, "h1"], [B, "h2"]]
        assert all(
            not (set(props) & rp._POINT_JSON_ARRAY_MARKER_PROPS)
            for props in points1.values()
        )

        # Distinct scopes with the same point key do not bleed into each other.
        points2 = {n.key: n.props for n in view2.nodes if n.label == "Point"}
        assert points2["p_two"]["extractedFrom"] == B
        assert points2["p_two"]["sourceVersionTransit"] == [[B, "h-second"]]

        bad_nodes = {n.key: n.props for n in view_bad.nodes
                     if n.label == "Point"}
        assert bad_nodes["p_bad"]["sourceVersionTransit"] == [
            [A, "h1"], {"bad": 1}]

        restore_dir = Path(tmp_path) / "restore"
        restore_dir.mkdir()
        target = FalkorProjection(
            str(restore_dir / "graph.db"),
            graph_name="test_16311_restore",
            skip_health_check=True,
            ensure_indexes=False,
        )
        try:
            outcome = restore_from_record_view(
                view1, org_id=scope1[0], graph_id=scope1[1],
                cache_graph="test_16311_restore", project=target)
            assert outcome.nodes_written > 0
            restored = {
                row[0]: (row[1], row[2])
                for row in target.g.ro_query(
                    "MATCH (p:Point) RETURN p.id, p.extractedFrom, "
                    "p.sourceVersionTransit ORDER BY p.id"
                ).result_set
            }
        finally:
            target.close()

    assert restored["p_one"] == (A, [[A, "h1"]])
    assert restored["p_two"] == ([A, B], [[A, "h1"], [B, "h2"]])
    assert restored["p_three"] == (C, None)
    assert restored["p_four"] == (None, None)
    assert restored["p_literal"] == (LITERAL_JSON, None)
