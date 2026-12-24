"""#12949 — live fold, record placement and record-sourced rebuild agree.

A freshly-written tenant (Objects, Points, an IMPL Operator and an Event) used
to report ``record-reconcile`` divergent forever:

* the operator's ``operator`` edge descriptor sat in the record's open props
  tail while the live fold encodes it as IMPL/INPUT edges and never writes the
  property; ``pointKind`` was ``''`` in the record (a journal-seam synthesis)
  and absent on the cache node;
* ``_upsert_event`` wrote ``subject``/``object``/``startedAt``/``participants``/
  ``classificationLevel``/``format`` defaults while the record columns stayed
  NULL.

The fix makes every record-producing ``:Event`` writer state those create-time
defaults in the journal payload (the fold doors stamp them before journaling;
the raw writers carry them in props) while the record placement records only
what the payload states — a historical or repair payload that omitted them
stays NULL, matching the live node. It also drops ``operator`` from the record
props tail for ``:Point`` rows only (the relation rows carry it; on other
labels it is a user property) and stops synthesizing ``pointKind``. Raw session
re-index writers preserve already-stated Event fields instead of clobbering
them with defaults.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

RECORD_DB_ENV = "TEST_RECORD_DB_URI"


# ── 1. record placement (store-free) ────────────────────────────────────────


def test_event_fold_defaults_are_stamped_by_the_write_doors(monkeypatch):
    """The six fold defaults are stated on the payload before journaling."""
    from tortoise.api import EventAPI
    from tortoise.live import EVENT_FOLD_DEFAULTS, fill_event_fold_defaults
    from tortoise.sdk import TortoiseSDK

    flat = fill_event_fold_defaults({
        "eventId": "e-flat", "eventKind": "meeting", "subject": "alice",
        "object": "",
    })
    for key, default in EVENT_FOLD_DEFAULTS.items():
        if key in ("subject", "object"):
            continue  # stated values (including "") survive
        assert flat[key] == default, (key, flat)
    assert flat["subject"] == "alice"
    assert flat["object"] == ""

    nested = {"event": {"eventId": "e-nested", "eventKind": "meeting"}}
    fill_event_fold_defaults(nested)
    assert nested["event"]["participants"] == []
    assert nested["event"]["classificationLevel"] == "internal"
    assert "subject" not in nested, "the flat envelope is not the event carrier"

    class _Log:
        durable = False

        def __init__(self):
            self.events = []

        def append(self, event):
            self.events.append(event)
            return len(self.events)

    api = EventAPI(_Log(), initiated_by="extractor", agent_id="t")
    emitted = api._emit("EventRecorded", id="e-api", eventKind="meeting",
                        name="api", subject="bob")
    for key in EVENT_FOLD_DEFAULTS:
        assert key in emitted, (key, emitted)
    assert emitted["subject"] == "bob"
    assert api.log.events and api.log.events[-1]["format"] == "jsonl"

    class _Proj:
        def __init__(self):
            self.applied = []

        def apply(self, event):
            self.applied.append(event)

    sdk = object.__new__(TortoiseSDK)
    sdk._journal_write_failures = 0
    sdk._refuse_unapproved_kinds_in_record = lambda *a, **k: None
    proj = _Proj()
    sdk_event = {"type": "EventRecorded", "id": "e-sdk",
                 "eventKind": "meeting", "name": "sdk"}
    TortoiseSDK._apply_and_journal(sdk, proj, sdk_event, journal=False)
    applied = proj.applied[0]
    for key in EVENT_FOLD_DEFAULTS:
        assert key in applied, (key, applied)

    from tortoise import live_write
    from tortoise.mining import ConversationMiner

    captured = {}
    monkeypatch.setattr(
        live_write, "write",
        lambda record, **kw: captured.setdefault("record", record))

    class _Api:
        log = _Log()
        projection = None

    miner_event = {"eventId": "e-miner", "eventKind": "observation",
                   "subject": "s", "object": "o"}
    ConversationMiner._emit_event(_Api(), miner_event)
    record = captured["record"]["event"]
    for key in EVENT_FOLD_DEFAULTS:
        assert key in record, (key, record)


def test_operator_exclusion_is_scoped_to_point_records():
    """`operator` is user data on an Object, an edge descriptor on a Point."""
    from tortoise import record_projection as rp

    object_stmts = rp.mutations_for(
        {"type": "ObjectRegistered", "id": "o-1", "name": "Carrier",
         "objectKind": "goal", "operator": "alice"},
        org_id="o", graph_id="g",
    )
    object_upsert = next(s for s in object_stmts
                         if "INSERT INTO public.object" in s.sql)
    bound = dict(zip(object_upsert.param_columns, object_upsert.params,
                     strict=True))
    assert json.loads(bound["props"]).get("operator") == "alice", bound

    point_stmts = rp.mutations_for(
        {"type": "OperatorAdded",
         "point": {"id": "op-1", "is_operator": True, "op_type": "IMPL",
                   "direction": "bidirectional", "status": "live",
                   "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}}},
        org_id="o", graph_id="g",
    )
    point_upsert = next(s for s in point_stmts
                        if "INSERT INTO public.point" in s.sql)
    pbound = dict(zip(point_upsert.param_columns, point_upsert.params,
                      strict=True))
    assert "operator" not in json.loads(pbound["props"])


def _stored_session_props():
    return {
        "id": "session_s1", "eventId": "session_s1",
        "eventKind": "AgentSession", "file_hash": "old-hash",
        "subject": "alice", "object": "bob",
        "participants": ["p1", "p2"], "format": "custom-format",
        "startedAt": "2026-01-01T00:00:00+00:00",
        "capturedAt": "2026-01-01T00:00:05+00:00",
        "embedding": None,
    }


def _assert_preserved(props):
    assert props["subject"] == "alice", props
    assert props["object"] == "bob", props
    assert props["participants"] == ["p1", "p2"], props
    assert props["format"] == "custom-format", props


def _assert_preserved_timestamps(props):
    assert props["startedAt"] == "2026-01-01T00:00:00+00:00", props
    assert props["capturedAt"] == "2026-01-01T00:00:05+00:00", props


def test_session_event_write_preserves_stated_fields_on_reindex(monkeypatch):
    """The SDK raw session writer keeps stated values on ON MATCH."""
    from tortoise import sdk as sdk_mod
    from tortoise.sdk import TortoiseSDK

    stored = _stored_session_props()

    class _Result:
        def __init__(self, rows):
            self.result_set = rows

    class _Graph:
        def __init__(self):
            self.queries = []

        def query(self, query, params=None):
            self.queries.append((query, params))
            if "RETURN properties(e)" in query:
                return _Result([[dict(stored)]])
            return _Result([])

    class _Proj:
        def __init__(self):
            self.g = _Graph()

    proj = _Proj()
    monkeypatch.setattr(sdk_mod, "_derived_mirror_required", lambda label: False)
    sdk = object.__new__(TortoiseSDK)
    sdk._get_proj = lambda: proj
    sdk._session_embedding = lambda *a, **k: None
    sdk._connect_issue_objects = lambda *a, **k: None
    emitted = []
    sdk._emit_event = lambda type_, **kw: emitted.append((type_, kw))

    TortoiseSDK._session_event_write(
        sdk, {"title": "t"}, "body", "sess.md", "session_s1", "s1",
        "new-hash", "t", False, None, "sess.md", "sess.md")

    merge = next((q, p) for q, p in proj.g.queries if "MERGE (e:Event" in q)
    _assert_preserved(merge[1]["props"])
    _assert_preserved(merge[1]["match_props"])
    _assert_preserved(emitted[0][1])
    _assert_preserved_timestamps(merge[1]["props"])
    _assert_preserved_timestamps(emitted[0][1])


def test_session_indexer_cli_preserves_stated_fields_on_reindex(
        monkeypatch, capsys, tmp_path):
    """The CLI raw session writer keeps stated values on a re-index."""
    from tortoise import sdk as sdk_mod
    from tortoise import session_indexer

    stored = _stored_session_props()

    class _Result:
        def __init__(self, rows):
            self.result_set = rows

    class _Graph:
        def query(self, query, params=None):
            if "RETURN properties(e)" in query:
                return _Result([[dict(stored)]])
            return _Result([])

    class _Proj:
        def __init__(self):
            self.g = _Graph()

    proj = _Proj()
    captured = {}

    class _SDK:
        def __init__(self, *a, **k):
            pass

        def _get_proj(self):
            return proj

        def _event_raw_write_door(self, proj_, statement, **kw):
            captured["statement"] = statement
            captured["kw"] = kw
            return True

        def _connect_issue_objects(self, *a, **k):
            pass

    monkeypatch.setattr(sdk_mod, "TortoiseSDK", _SDK)
    monkeypatch.setattr(sdk_mod, "_derived_mirror_required", lambda label: False)
    monkeypatch.setattr(session_indexer, "compute_session_embedding",
                        lambda *a, **k: None)
    monkeypatch.setattr(
        session_indexer, "extract_metadata",
        lambda *a, **k: {"summary": "s", "keywords": [], "topics": [],
                         "narrative_arc": [], "issues": [], "prs": [],
                         "critical_decisions": []})
    session = tmp_path / "sess.md"
    session.write_text("---\ntitle: T\n---\nuser: hi\n", encoding="utf-8")
    # main() writes TORTOISE_DB_URI directly from --db; seed monkeypatch with the
    # ambient value so pytest's undo restores it (absent is recorded as NOTSET
    # and deleted on teardown).
    monkeypatch.setenv("TORTOISE_DB_URI", os.environ.get("TORTOISE_DB_URI") or "")
    monkeypatch.setattr(sys, "argv", [
        "session_indexer", str(session), "--db",
        "docker://:x@localhost:1/g", "--no-llm",
    ])
    session_indexer.main()
    capsys.readouterr()
    assert "MATCH (e:Event" in captured["statement"]
    _assert_preserved(captured["kw"]["props"])
    _assert_preserved_timestamps(captured["kw"]["props"])


def test_operator_record_placement_keeps_the_descriptor_out_of_the_props_tail():
    """`operator` lives in relation rows, not in the node's props."""
    from tortoise import record_projection as rp

    stmts = rp.mutations_for(
        {"type": "OperatorAdded",
         "point": {"id": "op1", "is_operator": True, "op_type": "IMPL",
                   "direction": "bidirectional", "status": "live",
                   "operator": {"op_type": "IMPL", "inputs": ["a", "b"]}}},
        org_id="o", graph_id="g",
    )
    upsert = next(s for s in stmts if "INSERT INTO public.point" in s.sql)
    bound = dict(zip(upsert.param_columns, upsert.params, strict=True))
    assert "operator" not in json.loads(bound["props"])
    rel_types = {
        s.params[2] for s in stmts
        if "INSERT INTO public.relation" in s.sql
        and s.params[:2] == ("o", "g")
    }
    assert {"IMPL", "INPUT"} <= rel_types


# ── 2. end-to-end round trip (both stores; skips without a record) ──────────


def _both_stores() -> str:
    dsn = (os.environ.get(RECORD_DB_ENV) or "").strip()
    cache = (os.environ.get("TORTOISE_DB_URI") or "").strip()
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} is not set — no record to reconcile")
    if not cache:
        pytest.fail(
            f"{RECORD_DB_ENV} is set but TORTOISE_DB_URI is not — the record "
            "was provisioned without the cache it is compared against")
    try:
        import psycopg2
    except ImportError:
        pytest.fail("both stores are provisioned but psycopg2 is not installed")
    from tests.test_9078_record_written_by_production_path import (
        _ensure_record_schema,
    )

    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    try:
        _ensure_record_schema(conn)
    finally:
        conn.close()
    return dsn


def _operator_edges(graph, operator_id: str) -> list[tuple]:
    rows = graph.query(
        "MATCH (o:Point {id:$oid})-[r:IMPL|INPUT]-(x) "
        "RETURN type(r), coalesce(x.id, x.eventId, x.name), r.idx "
        "ORDER BY type(r), r.idx, coalesce(x.id, x.eventId, x.name)",
        params={"oid": operator_id},
    ).result_set
    return [tuple(r) for r in rows]


def test_live_fold_reconcile_and_record_rebuild_agree(
        monkeypatch, capsys, tmp_path):
    from tests.test_9078_record_written_by_production_path import _app_role_dsn
    from tortoise import __main__ as cli
    from tortoise import hosted_api
    from tortoise.cache_projection import read_record_view
    from tortoise.projection import FalkorProjection
    from tortoise.record_reconcile import (
        reconcile_record_and_cache,
        record_key_map,
        scan_cache_view,
    )

    owner_dsn = _both_stores()
    app_dsn = _app_role_dsn(owner_dsn)
    run = uuid.uuid4().hex[:8]
    org = f"org12949{run}"
    graph_id = f"g_12949{run}"
    namespace = f"org_{org}"
    rebuild_graph = f"test_12949_rebuild_{run}"

    import psycopg2

    conn = psycopg2.connect(owner_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("INSERT INTO public.organizations (id, name) VALUES (%s, %s)",
                    (org, org))
        cur.execute(
            "INSERT INTO public.graphs (id, org_id, name, namespace) "
            "VALUES (%s, %s, %s, %s)",
            (graph_id, org, graph_id, namespace))
    conn.close()

    monkeypatch.setenv("TORTOISE_RECORD_DSN", app_dsn)
    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(tmp_path / "events"))
    monkeypatch.delenv("TORTOISE_RECORD_ALLOCATE", raising=False)

    sdk = hosted_api._make_sdk(graph_name=namespace)
    sdk._bind_record_tenant(org, graph_id)
    try:
        o1 = sdk._create_object("alpha", objectKind="goal")
        o2 = sdk._create_object("beta", objectKind="goal")
        o3 = sdk._create_object("carrier", objectKind="goal",
                                operator="alice")
        p1 = sdk._create_point("statement", "gamma content", is_episodic=False)
        p2 = sdk._create_point("statement", "delta content", is_episodic=False)
        op = sdk._create_operator("IMPL", o1["id"], [p1["id"]], "supports")
        op2 = sdk._create_operator("IMPL", o2["id"], [p2["id"]],
                                   "anythingUndeclared")
        ev = sdk.create_entity("event", "launch", eventKind="meeting")
        ev_sess = sdk._create_event(
            "session", eventKind="AgentSession", subject="alice",
            object="bob", participants=["u1"], format="custom-format",
            sessionId="s1")
        sess_id = ev_sess["id"]
        sdk._session_event_write(
            {"title": "session"}, "body", "sess.md", sess_id, "s1",
            "new-hash", "session", False, None, "sess.md", "sess.md")
    finally:
        sdk.close()

    # ── record-reconcile: the CLI verdict is clean ──────────────────────────
    args = argparse.Namespace(
        db=os.environ["TORTOISE_DB_URI"], record_dsn=app_dsn,
        org=org, graph=graph_id, cache_graph=namespace,
        timeout_ms=2000, json=True, journal=None,
    )
    code = cli._cmd_record_reconcile(args)
    out = capsys.readouterr()
    payload = json.loads(out.out)
    assert code == 0, out.out
    assert payload["verdict"] == "clean", out.out
    assert payload["field_mismatches"] == 0, out.out
    assert payload["divergent"] == 0, out.out
    assert payload["missing_in_cache"] == 0, out.out
    assert payload["extra_in_cache"] == 0, out.out

    # ── the record row, the live cache and a record-sourced rebuild match ───
    conn = cli._connect_record(app_dsn)
    view = read_record_view(conn, org_id=org, graph_id=graph_id)
    conn.close()
    record = record_key_map(view)
    op_key = f"Point:{op['id']}"
    op2_key = f"Point:{op2['id']}"
    ev_key = f"Event:{ev['node']['id']}"
    obj_op_key = f"Object:{o3['id']}"
    sess_key = f"Event:{sess_id}"

    assert "operator" not in record[op_key]
    assert "pointKind" not in record[op_key]
    assert record[obj_op_key]["operator"] == "alice", record[obj_op_key]
    for prop in ("subject", "object", "startedAt", "participants",
                 "classificationLevel", "format"):
        assert prop in record[ev_key], record[ev_key]
    assert record[sess_key]["subject"] == "alice", record[sess_key]
    assert record[sess_key]["object"] == "bob", record[sess_key]
    assert record[sess_key]["participants"] == ["u1"], record[sess_key]
    assert record[sess_key]["format"] == "custom-format", record[sess_key]

    live_proj = FalkorProjection.from_uri(
        os.environ["TORTOISE_DB_URI"], graph_name=namespace)
    try:
        live_scan = scan_cache_view(live_proj.g)
        live_nodes = live_scan.view
        live_report = reconcile_record_and_cache(
            record, live_nodes, placed=live_scan.placed)
        assert live_report.verdict() == "clean"
        assert live_report.report.field_mismatches == 0
        assert live_nodes[op_key].get("pointKind") is None
        assert "operator" not in live_nodes[op_key]
        assert live_nodes[obj_op_key]["operator"] == "alice"
        for prop in ("subject", "object", "startedAt", "participants",
                     "classificationLevel", "format"):
            assert live_nodes[ev_key][prop] == record[ev_key][prop]
        assert live_nodes[sess_key]["subject"] == "alice"
        assert live_nodes[sess_key]["object"] == "bob"
        assert live_nodes[sess_key]["participants"] == ["u1"]
        assert live_nodes[sess_key]["format"] == "custom-format"
        live_edges = _operator_edges(live_proj.g, op["id"])

        rebuilt_proj = FalkorProjection.from_uri(
            os.environ["TORTOISE_DB_URI"], graph_name=rebuild_graph)
        try:
            rebuilt_proj.rebuild_from_record(view, confirm_destructive=True)
            rebuilt_nodes = scan_cache_view(rebuilt_proj.g).view
            for key in (f"Object:{o1['id']}", f"Object:{o2['id']}",
                        obj_op_key,
                        f"Point:{p1['id']}", f"Point:{p2['id']}",
                        op_key, op2_key, ev_key, sess_key):
                assert rebuilt_nodes[key] == record[key], key
            assert rebuilt_nodes[obj_op_key]["operator"] == "alice"
            assert "operator" not in rebuilt_nodes[op_key]
            assert "pointKind" not in rebuilt_nodes[op_key]
            assert _operator_edges(rebuilt_proj.g, op["id"]) == live_edges
            assert _operator_edges(rebuilt_proj.g, op2["id"]) == \
                _operator_edges(live_proj.g, op2["id"])
        finally:
            rebuilt_proj.close()
    finally:
        live_proj.close()
