"""#16228 — direct IMPL edges preserve endpoint identities/types in the record.

``TortoiseSDK._create_direct_edge`` journals a ``DirectEdgeCreated`` descriptor
and the record projection replays it into ``public.relation``. The descriptor's
``source_label``/``target_label`` are what tell ``relation.src_label`` /
``tgt_label`` and the endpoint table which node the edge connects: omitting
them made the record default every endpoint to ``Point``, so Object→Object and
mixed Object/Subject links landed no row (while the journal rebuild restored
them), and a colliding id could be attached to the wrong type.

This file pins:
  * the SDK's write-side event carries the verified endpoint labels and attrs;
  * the record's explicit-label path resolves each label's own table;
  * legacy UNTYPED descriptors resolve only when exactly one epistemic table
    holds the id, and never silently attach a colliding id;
  * missing/ambiguous endpoints produce a diagnostic instead of a silent guess;
  * parity across the live graph, journal replay, relation rows,
    ``read_record_view`` and ``export_snapshot_from_record`` on real Postgres;
  * retry/idempotency and distinct-scope isolation.

The Postgres-backed legs skip when ``TEST_RECORD_DB_URI`` is unset (the CI
record job arms it; a local lane can point it at a throwaway pgvector/pg16).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import uuid
from pathlib import Path
from typing import ClassVar

import pytest

from tortoise import cache_projection as cp
from tortoise import export as _export
from tortoise import record_projection as rp
from tortoise.sdk import TortoiseSDK

RECORD_DB_ENV = "TEST_RECORD_DB_URI"


def _journal_sdk(tmp_path: Path):
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = events_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "graph.db"), event_log_path=str(log_path))
    return sdk, events_dir, log_path


def _direct_edges(log_path: Path) -> list[dict]:
    with open(log_path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh
                if line.strip() and '"DirectEdgeCreated"' in line]


def _edge_tuple(record: dict) -> tuple:
    return (record["src"], record["tgt"], record["edge_type"],
            record["direction"], record.get("label"),
            record.get("confidence"), record.get("weight"))


# ════════════════════════════════════════════════════════════════════════════
# 1. Write-side event shape + explicit-label record resolution (DB-free)
# ════════════════════════════════════════════════════════════════════════════


def test_direct_edge_events_carry_verified_endpoint_types(tmp_path):
    sdk, _events_dir, log_path = _journal_sdk(tmp_path)
    try:
        obj_a = sdk._create_object("Obj A")["id"]
        obj_b = sdk._create_object("Obj B")["id"]
        subj = sdk._create_subject("Subj")["id"]
        p1 = sdk._create_point("statement", "P1")["id"]
        p2 = sdk._create_point("statement", "P2")["id"]
        wrote = [
            (obj_a, obj_b, "Object", "Object", "sprint_member", "->", 0.7, 0.4),
            (obj_b, obj_a, "Object", "Object", "caused_by", "<-", None, None),
            (obj_a, subj, "Object", "Subject", "mixed_forward", "->", None, None),
            (subj, obj_b, "Subject", "Object", "mixed_reverse", "->", None, None),
            (p1, p2, "Point", "Point", "true_point", "bidirectional", None, None),
        ]
        for src, tgt, _sl, _tl, label, direction, conf, weight in wrote:
            sdk._create_direct_edge(
                "IMPL", src, tgt, label=label, direction=direction,
                confidence=conf, weight=weight,
            )
        records = _direct_edges(log_path)
        assert len(records) == len(wrote), records
        by_pair = {(r["src"], r["tgt"], r["edge_type"]): r for r in records}
        for src, tgt, sl, tl, label, direction, conf, weight in wrote:
            rec = by_pair[(src, tgt, "IMPL")]
            assert (rec["source_label"], rec["target_label"]) == (sl, tl)
            assert rec["label"] == label
            assert rec["direction"] == direction
            if conf is not None:
                assert rec["confidence"] == conf
            if weight is not None:
                assert rec["weight"] == weight
    finally:
        sdk.close()

    # Explicit labels resolve the matching table, never a guessed Point table.
    object_stmt = rp.mutations_for(
        next(r for r in records if r["source_label"] == "Object"
             and r["target_label"] == "Object"),
        org_id="o", graph_id="g",
    )[0]
    assert "FROM public.object" in object_stmt.sql
    assert "public.point" not in object_stmt.sql
    assert "Object" in object_stmt.params
    mixed_stmt = rp.mutations_for(
        next(r for r in records if r["source_label"] == "Object"
             and r["target_label"] == "Subject"),
        org_id="o", graph_id="g",
    )[0]
    assert "FROM public.object" in mixed_stmt.sql
    assert "FROM public.subject" in mixed_stmt.sql
    assert "public.point" not in mixed_stmt.sql


def test_legacy_untyped_endpoint_is_collision_guarded():
    legacy = {
        "type": "DirectEdgeCreated", "ts": "2026-12-23T00:00:00Z",
        "id": "shared->other:IMPL", "src": "shared", "tgt": "other",
        "edge_type": "IMPL", "label": "legacy",
    }
    stmt = rp.mutations_for(legacy, org_id="o", graph_id="g")[0]
    for table in ("public.point", "public.subject", "public.object", "public.event"):
        assert table in stmt.sql, (table, stmt.sql)
    assert "HAVING count(*) = 1" in stmt.sql
    assert "src.node_label" in stmt.sql and "tgt.node_label" in stmt.sql
    # The legacy path does not default a label into the bound parameters.
    assert "Point" not in stmt.params
    assert "shared" in stmt.params and "other" in stmt.params

    explicit = {
        "type": "DirectEdgeCreated", "ts": "2026-12-23T00:00:00Z",
        "id": "shared->other:IMPL", "src": "shared", "tgt": "other",
        "edge_type": "IMPL", "source_label": "Object", "target_label": "Object",
    }
    explicit_stmt = rp.mutations_for(explicit, org_id="o", graph_id="g")[0]
    assert "FROM public.object" in explicit_stmt.sql
    assert "public.point" not in explicit_stmt.sql
    assert "Object" in explicit_stmt.params

    bad = dict(explicit, source_label="NotALabel")
    with pytest.raises(rp.RecordProjectionError, match="not a record node label"):
        rp.mutations_for(bad, org_id="o", graph_id="g")


class _RecordingCursor:
    description: ClassVar[list] = []

    def __init__(self, conn) -> None:
        self._conn = conn
        self._last = ""

    def execute(self, sql: str, params=None) -> None:
        self._conn.executed.append(sql)
        self._last = sql
        if sql == rp.TENANT_GUC_SQL and params:
            self._conn.guc = params[0]

    @property
    def rowcount(self) -> int:
        return 0 if self._last.startswith("INSERT INTO public.relation") else 1

    def fetchone(self):
        if self._last == rp.TENANT_SCOPE_SQL:
            return (self._conn.guc, False)
        if self._last == rp.CURSOR_PRESENCE_SQL:
            return None
        return (self._conn.guc,)

    def fetchall(self):
        return []


class _RecordingConnection:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.guc = None

    def cursor(self):
        return _RecordingCursor(self)


def test_unwritten_relation_surfaces_a_diagnostic(caplog):
    """A 0-row relation insert (missing or ambiguous endpoint) is never silent."""
    fake = _RecordingConnection()
    records = [{
        "type": "DirectEdgeCreated", "ts": "2026-12-23T00:00:00Z",
        "id": "ghost->other:IMPL", "src": "ghost", "tgt": "other",
        "edge_type": "IMPL", "source_label": "Object",
        "target_label": "Object",
    }]
    with caplog.at_level(logging.WARNING, logger="tortoise.record_projection"):
        rp.replay(records, fake, org_id="o", graph_id="g")
    assert any("produced NO row" in r.message for r in caplog.records)
    assert any("ghost" in r.message for r in caplog.records)


# ════════════════════════════════════════════════════════════════════════════
# 2. Real-Postgres parity, collisions, diagnostics, retry and scope isolation
# ════════════════════════════════════════════════════════════════════════════


def _record_schema():
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres for the record parity leg")
    psycopg2 = pytest.importorskip("psycopg2",
                                   reason="psycopg2-binary is the record's driver")
    from tests.test_9078_record_written_by_production_path import (
        _ensure_record_schema,
    )
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    _ensure_record_schema(conn)
    return conn


def _app_conn():
    dsn = os.environ.get(RECORD_DB_ENV)
    psycopg2 = pytest.importorskip("psycopg2",
                                   reason="psycopg2-binary is the record's driver")
    from tests.test_9078_record_written_by_production_path import _app_role_dsn
    return psycopg2.connect(_app_role_dsn(dsn))


def _seed_tenant(org: str, graph: str) -> None:
    assert _record_schema() is not None
    from tests.test_9078_record_written_by_production_path import _seed_tenant as seed
    conn = _record_schema()
    try:
        seed(conn, (org, graph))
    finally:
        conn.close()


def _tenant(tag: str) -> tuple[str, str]:
    token = uuid.uuid4().hex[:10]
    return f"org-16228-{tag}-{token}", f"graph-16228-{tag}-{token}"


def _live_impl_edges(sdk, ids: set[str]) -> set[tuple]:
    rows = sdk._get_proj().g.query(
        "MATCH (a)-[r:IMPL]->(b) WHERE a.id IN $ids AND b.id IN $ids "
        "RETURN a.id, b.id, r.direction, r.label, r.confidence, r.weight",
        params={"ids": list(ids)},
    ).result_set
    return {tuple(row) for row in rows}


def test_direct_edge_types_parity_live_journal_record_and_export(tmp_path):
    org, graph = _tenant("parity")
    _seed_tenant(org, graph)
    sdk, events_dir, log_path = _journal_sdk(tmp_path)
    try:
        obj_a = sdk._create_object("Obj A")["id"]
        obj_b = sdk._create_object("Obj B")["id"]
        subj = sdk._create_subject("Subj")["id"]
        p1 = sdk._create_point("statement", "P1")["id"]
        p2 = sdk._create_point("statement", "P2")["id"]
        ids = {obj_a, obj_b, subj, p1, p2}
        expected_edges = {
            (obj_a, obj_b, "->", "sprint_member", 0.7, 0.4),
            (obj_b, obj_a, "<-", "caused_by", None, None),
            (obj_a, subj, "->", "mixed_forward", None, None),
            (subj, obj_b, "->", "mixed_reverse", None, None),
            (p1, p2, "bidirectional", "true_point", None, None),
        }
        for src, tgt, direction, label, conf, weight in (
                (obj_a, obj_b, "->", "sprint_member", 0.7, 0.4),
                (obj_b, obj_a, "<-", "caused_by", None, None),
                (obj_a, subj, "->", "mixed_forward", None, None),
                (subj, obj_b, "->", "mixed_reverse", None, None),
                (p1, p2, "bidirectional", "true_point", None, None)):
            sdk._create_direct_edge(
                "IMPL", src, tgt, label=label, direction=direction,
                confidence=conf, weight=weight,
            )
        live_before = _live_impl_edges(sdk, ids)
        assert {(s, t, d, lbl, c, w) for s, t, d, lbl, c, w in live_before} \
            == expected_edges
        expected_coords = {
            ("Object", obj_a, "Object", obj_b, "sprint_member", "->", 0.7, 0.4),
            ("Object", obj_b, "Object", obj_a, "caused_by", "<-", None, None),
            ("Object", obj_a, "Subject", subj, "mixed_forward", "->", None, None),
            ("Subject", subj, "Object", obj_b, "mixed_reverse", "->", None, None),
            ("Point", p1, "Point", p2, "true_point", "bidirectional", None, None),
        }
        with open(log_path, encoding="utf-8") as fh:
            records = [json.loads(line) for line in fh if line.strip()]

        # Replay the SDK journal into Postgres, then read every record surface.
        with contextlib.closing(_app_conn()) as app:
            rp.replay(records, app, org_id=org, graph_id=graph)
            app.commit()
            cur = rp.scope_connection(app, org)
            cur.execute(
                "SELECT src_label, src_key, tgt_label, tgt_key, rel_type, "
                "direction, label, confidence, weight FROM public.relation "
                "WHERE org_id=%s AND graph_id=%s AND rel_type='IMPL'",
                (org, graph),
            )
            rows = {
                (r[0], r[1], r[2], r[3], r[6], r[5], r[7], r[8])
                for r in cur.fetchall()
            }
            app.rollback()
        assert rows == expected_coords, rows

        with contextlib.closing(_app_conn()) as app:
            view = cp.read_record_view(app, org_id=org, graph_id=graph)
            app.rollback()
        view_edges = {
            (r.src_label, r.src_key, r.tgt_label, r.tgt_key, r.rel_type,
             r.props.get("label"), r.props.get("direction"),
             r.props.get("confidence"), r.props.get("weight"))
            for r in view.relations if r.rel_type == "IMPL"
        }
        expected_view = {
            (sl, sk, tl, tk, "IMPL", label, direction, conf, weight)
            for sl, sk, tl, tk, label, direction, conf, weight in (
                ("Object", obj_a, "Object", obj_b, "sprint_member", "->", 0.7, 0.4),
                ("Object", obj_b, "Object", obj_a, "caused_by", "<-", None, None),
                ("Object", obj_a, "Subject", subj, "mixed_forward", "->", None, None),
                ("Subject", subj, "Object", obj_b, "mixed_reverse", "->", None, None),
                ("Point", p1, "Point", p2, "true_point", "bidirectional", None, None),
            )
        }
        assert view_edges == expected_view, view_edges

        with contextlib.closing(_app_conn()) as app:
            snap = _export.export_snapshot_from_record(app, org, graph, graph_name=graph)
            app.rollback()
        assert snap["skipped_edge_count"] == 0, snap["skipped_edge_count"]
        dump_to_coord = {}
        for node in snap["nodes"]:
            label = node["labels"][0]
            props = node["props"]
            key = props.get("id") or props.get("eventId")
            dump_to_coord[node["dump_id"]] = (label, key)
        export_edges = {
            (*dump_to_coord[e["src"]], *dump_to_coord[e["dst"]], e["type"],
             e["props"].get("label"), e["props"].get("direction"),
             e["props"].get("confidence"), e["props"].get("weight"))
            for e in snap["edges"] if e["type"] == "IMPL"
        }
        assert export_edges == {
            (sl, sk, tl, tk, "IMPL", label, direction, conf, weight)
            for sl, sk, tl, tk, label, direction, conf, weight in (
                ("Object", obj_a, "Object", obj_b, "sprint_member", "->", 0.7, 0.4),
                ("Object", obj_b, "Object", obj_a, "caused_by", "<-", None, None),
                ("Object", obj_a, "Subject", subj, "mixed_forward", "->", None, None),
                ("Subject", subj, "Object", obj_b, "mixed_reverse", "->", None, None),
                ("Point", p1, "Point", p2, "true_point", "bidirectional", None, None),
            )
        }, export_edges

        # Journal replay from the same journal restores the same live topology.
        sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
        assert _live_impl_edges(sdk, ids) == live_before
    finally:
        sdk.close()


def test_untyped_collision_missing_diagnostic_retry_and_scope_isolation(caplog):
    org_a, graph_a = _tenant("collision-a")
    org_b, graph_b = _tenant("collision-b")
    for org, graph in ((org_a, graph_a), (org_b, graph_b)):
        _seed_tenant(org, graph)
    ts = "2026-12-23T00:00:00Z"

    def _base_records() -> list[dict]:
        return [
            {"type": "ObjectRegistered", "ts": ts, "id": "collide",
             "name": "Shared Object", "objectKind": "document"},
            {"type": "PointAdded", "ts": ts, "id": "collide",
             "point": {"id": "collide", "content": "Shared Point",
                       "pointKind": "statement"}},
            {"type": "ObjectRegistered", "ts": ts, "id": "other",
             "name": "Other Object", "objectKind": "document"},
        ]

    explicit = {
        "type": "DirectEdgeCreated", "ts": ts, "id": "collide->other:IMPL",
        "src": "collide", "tgt": "other", "edge_type": "IMPL",
        "source_label": "Object", "target_label": "Object",
        "label": "explicit_object", "direction": "->",
    }
    legacy_untyped = {
        "type": "DirectEdgeCreated", "ts": ts, "id": "collide->other:NAND",
        "src": "collide", "tgt": "other", "edge_type": "NAND",
        "label": "legacy_untyped",
    }
    missing = {
        "type": "DirectEdgeCreated", "ts": ts, "id": "ghost->other:IMPL",
        "src": "ghost", "tgt": "other", "edge_type": "IMPL",
        "source_label": "Object", "target_label": "Object",
        "label": "missing_endpoint",
    }
    records_a = [*_base_records(), explicit, legacy_untyped, missing]

    with caplog.at_level(logging.WARNING, logger="tortoise.record_projection"):
        with contextlib.closing(_app_conn()) as app:
            rp.replay(records_a, app, org_id=org_a, graph_id=graph_a)
            app.commit()
        assert any("collide" in r.message and "untyped" in r.message
                   for r in caplog.records), [r.message for r in caplog.records]
        assert any("ghost" in r.message and "produced NO row" in r.message
                   for r in caplog.records)

    def _read_relations(org: str, graph: str) -> list[tuple]:
        with contextlib.closing(_app_conn()) as app:
            cur = rp.scope_connection(app, org)
            cur.execute(
                "SELECT rel_type, src_label, src_key, tgt_label, tgt_key, label "
                "FROM public.relation WHERE org_id=%s AND graph_id=%s "
                "ORDER BY rel_type, src_key, tgt_key",
                (org, graph),
            )
            rows = [tuple(r) for r in cur.fetchall()]
            app.rollback()
        return rows

    # Tenant A: only the explicit Object→Object row exists. The colliding
    # untyped id is NOT guessed onto Point, and the missing endpoint is absent.
    assert _read_relations(org_a, graph_a) == [
        ("IMPL", "Object", "collide", "Object", "other", "explicit_object"),
    ]

    # Retry/idempotency: same journal again does not duplicate or change rows.
    with contextlib.closing(_app_conn()) as app:
        rp.replay(records_a, app, org_id=org_a, graph_id=graph_a)
        app.commit()
    assert _read_relations(org_a, graph_a) == [
        ("IMPL", "Object", "collide", "Object", "other", "explicit_object"),
    ]

    # Tenant B has NO colliding Point, only the Object: the same legacy untyped
    # descriptor resolves uniquely to Object (scope-isolated from tenant A).
    records_b = [
        {"type": "ObjectRegistered", "ts": ts, "id": "collide",
         "name": "Only Object", "objectKind": "document"},
        {"type": "ObjectRegistered", "ts": ts, "id": "other",
         "name": "Other Object", "objectKind": "document"},
        legacy_untyped,
    ]
    with contextlib.closing(_app_conn()) as app:
        rp.replay(records_b, app, org_id=org_b, graph_id=graph_b)
        app.commit()
    assert _read_relations(org_b, graph_b) == [
        ("NAND", "Object", "collide", "Object", "other", "legacy_untyped"),
    ]
