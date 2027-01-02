"""A cache copy gets only the remainder of the durable identity's window."""
from __future__ import annotations

import os
import subprocess
import sys
from contextlib import closing, contextmanager
from datetime import UTC, datetime

import pytest

from tests.test_9078_record_written_by_production_path import (
    _app_role_dsn,
    _ensure_record_schema,
    _journal_records,
    _new_tenant,
    _record_db,
    _record_replay_db,
    _seed_tenant,
)
from tests.test_9078_record_written_by_production_path import (
    capture_sdk as capture_sdk,
)
from tortoise import projection_eviction as pe
from tortoise import record_projection
from tortoise.api import EventAPI
from tortoise.cache_evictor import Candidate, evict_selected
from tortoise.graph_storage import GraphStorageReading
from tortoise.record_writer import use_record_tenant
from tortoise.sdk import _write_session_and_turns

pytestmark = pytest.mark.record_postgres


@contextmanager
def _probe(tenant):
    probe, close = pe._open_record_probe(*tenant)
    try:
        assert probe
        yield probe
    finally:
        close()


@pytest.fixture
def stores(capture_sdk, monkeypatch):
    tenant = _new_tenant()
    with closing(_record_db()) as admin, admin.cursor() as cur:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
        monkeypatch.setenv("TORTOISE_RECORD_DSN", _app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
        monkeypatch.setenv(pe.WRITE_GRACE_ENV, "1800")
        sdk, path = capture_sdk()
        with closing(sdk), use_record_tenant(*tenant):
            sdk._bind_record_tenant(*tenant)
            yield tenant, sdk, cur, path


def test_admission_survives_restart_and_never_renews_on_touch_or_cache_restore(stores):
    tenant, sdk, cur, _ = stores
    proj = sdk._get_proj()
    api = EventAPI(sdk._get_event_log(), initiated_by="user", projection=proj)
    url = "https://example.invalid/admission"
    source = sdk.register_source(url, "web", summary="first")["id"]
    point = sdk._create_point("statement", "fresh", createdAt="2000-01-01T00:00:00Z")["id"]
    obj = sdk.create_entity("object", "SDK object")["node"]["id"]
    subject = sdk.create_entity("subject", "SDK subject")["node"]["id"]
    event = sdk.create_entity("event", "SDK decision", eventKind="decision", status="live")["node"]["id"]
    doc = sdk.create_entity("document", "Admission note", documentKind="note")["node"]["id"]
    a = api.add_object("API example")
    b = api.add_subject("API person")
    op = sdk._create_operator("IMPL", obj, [a])["id"]
    mitigation = sdk._mitigate_operator(op, "because")["id"]
    assert sdk._event_raw_write_door(
        proj, "MERGE (e:Event {id:$eid}) SET e += $props", event_id="evt-raw",
        props={"id": "evt-raw", "name": "Raw event"}, lane="test_17523")
    for label, key, kind in [("Subject", "sub-direct", "SubjectAdded"),
                             ("Object", "obj-direct", "ObjectRegistered")]:
        sdk._create_entity(label, key, {"name": key}, kind)

    def capture():
        _write_session_and_turns(proj, sdk, "admission-session",
                                 [dict(role="user", content="same text")],
                                 now="2026-12-28T00:00:00Z")

    capture()
    turn = "admission-session_t0"
    keys = [("Source", source), ("Source", doc), ("Point", point), ("Object", obj),
            ("Subject", subject), ("Event", event), ("Object", a), ("Subject", b),
            ("Point", op), ("Point", mitigation), ("Event", "evt-raw"),
            ("Point", turn), ("Object", "obj-direct"), ("Subject", "sub-direct")]
    candidates = [Candidate(-1, k, label) for label, k in keys]
    with _probe(tenant) as probe:
        fresh = probe.read.prefetch(candidates)
        for identity in keys:
            assert fresh[identity] is pe.RecordHold.WRITE_GRACE, identity
        rows = proj.g.ro_query("MATCH (n:Source {id:$id}) RETURN id(n)", params={"id": source})
        candidate = Candidate(rows.result_set[0][0], source, "Source")
        with pe._eviction_write_scope("test fresh hold"):
            held = evict_selected(proj.g, [candidate], record_probe=probe.read,
                                  before_delete=probe.verify, dry_run=False)
        assert held.as_dict()["skipped_write_grace"] == [candidate.as_dict()]
        assert held.metric()["held_write_grace"] == 1
        assert not held.skipped_record_cannot_serve and not held.deleted
    # A new interpreter has no access to the writing process's state.
    subprocess.run([sys.executable, "-c", """
import sys
from tortoise import projection_eviction as pe
from tortoise.cache_evictor import Candidate
probe, close = pe._open_record_probe(*sys.argv[1:3])
try:
    assert probe.read(Candidate(-1, sys.argv[3], 'Source')) is pe.RecordHold.WRITE_GRACE
finally:
    close()
""", *tenant, source], check=True)
    cur.execute("UPDATE public.node_identity SET created_at=now()-interval '1 day' "
                "WHERE org_id=%s AND graph_id=%s", tenant)
    assert sdk.register_source(url, "web", summary="second")["id"] == source
    assert api.add_object("API example") == a
    assert api.add_subject("API person") == b
    assert sdk.create_entity("object", "SDK object")["node"]["id"] == obj
    capture()
    with _probe(tenant) as probe:
        aged = probe.read.prefetch(candidates)
        for identity in keys:
            assert aged[identity] is True, identity
        with pe._eviction_write_scope("test cache-only removal"):
            outcome = evict_selected(proj.g, [candidate], record_probe=probe.read,
                                     before_delete=probe.verify, dry_run=False)
        assert outcome.deleted == (candidate,)
    query = "MATCH (n:Source {id:$id}) RETURN n.id"
    assert not proj.g.ro_query(query, params={"id": source}).result_set
    assert sdk.register_source(url, "web", summary="third")["id"] == source
    assert proj.g.ro_query(query, params={"id": source}).result_set == [[source]]
    with _probe(tenant) as probe:
        assert probe.read(candidate) is True
    cur.execute("DELETE FROM public.node_identity WHERE org_id=%s AND graph_id=%s "
                "AND node_label='Point' AND node_key=%s", (*tenant, turn))
    assert cur.rowcount == 1
    capture()
    with _probe(tenant) as probe:
        assert probe.read(Candidate(-1, turn, "Point")) is pe.RecordHold.WRITE_GRACE


def test_repair_cannot_start_a_window_and_disabled_grace_still_requires_a_record(stores, monkeypatch):
    (org, graph), sdk, cur, path = stores
    key = sdk._create_point("statement", "Replay me")["id"]
    candidate = Candidate(-1, key, "Point")
    event = next(e for e in _journal_records(path) if e["type"] == "PointAdded")
    with monkeypatch.context() as patch:
        patch.setenv(pe.WRITE_GRACE_ENV, "0")
        with _probe((org, graph)) as probe:
            assert probe.read(candidate) is True
            assert probe.read(Candidate(-1, "missing", "Point")) is False
    cur.execute("DELETE FROM public.node_identity WHERE org_id=%s AND graph_id=%s "
                "AND node_label='Point' AND node_key=%s", (org, graph, key))
    assert cur.rowcount == 1
    with closing(_record_replay_db()) as app, app:
        record_projection.replay([event], app, org_id=org, graph_id=graph, position=False)
    with _probe((org, graph)) as probe:
        assert probe.read(candidate) is True


def test_sweep_passes_a_fresh_page_and_reaches_low_water(stores):
    tenant, sdk, cur, _ = stores
    graph = sdk._get_proj().g
    old = [sdk._create_point("statement", f"cold {i}")["id"] for i in range(8)]
    cur.execute("UPDATE public.node_identity SET created_at=now()-interval '1 day' "
                "WHERE org_id=%s AND graph_id=%s", tenant)
    fresh = [sdk._create_point("statement", f"new {i}")["id"] for i in range(2)]

    def resident():
        return {row[0] for row in graph.ro_query("MATCH (p:Point) RETURN p.id").result_set}

    def measure():
        # Use one unit per resident Point so whole-MB rounding cannot hide deletions.
        total = float(len(resident()))
        return GraphStorageReading(
            graph_name=tenant[1], total_mb=total, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(total,), min_mb=total, max_mb=total,
            spread_mb=0.0, measured_at=datetime.now(UTC).isoformat(), ok=True, error=None)

    assert resident() == set(old + fresh)
    target = pe._eviction_low_water_mb(6, 9)
    with _probe(tenant) as probe:
        report = pe.make_room(
            graph, target_mb=target, measure=measure, record_probe=probe.read,
            before_delete=probe.verify, batch=2, max_passes=5, dry_run=False,
            ranked=[pe.ScoredKey("point", k, 0.01, 0, 1, True) for k in fresh + old])
    assert report.ok and report.after_mb <= target, report.as_dict()
    assert report.grace_held == len(fresh)
    assert set(fresh) <= resident()
    assert len(resident()) == len(old + fresh) - report.removed
