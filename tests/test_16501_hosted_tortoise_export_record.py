"""#16501 — hosted ``format=tortoise`` export reads the record, not FalkorDB.

The default hosted export format took only ``events`` from ``public.graph_event``
and scanned FalkorDB for every Point/entity/edge. Under cache eviction (§2.0:
Postgres is the system of record, FalkorDB a derived hot cache) that silently
dropped ``record_only``/evicted nodes and every SKOS
``ConceptScheme``/``Concept``/``TAGGED``/``HAS_KIND``/``BROADER`` edge the cache
did not hold — while ``format=jsonld``/``turtle`` exported them from the same
record.

One cohesive end-to-end file through the hosted routes, against a Postgres
record stub and a POISONED FalkorDB stub (any Cypher ``MATCH`` raises):

1. org + graph export under ``record_only``/``record_read`` ship evicted
   points, entities, SKOS schemes/concepts and taxonomy edges from the record
   with ZERO FalkorDB scans, and the snapshot's ``Meta`` pin nodes do not leak;
2. ``events``/``events_total`` truncation survives a filtered export;
3. ``live_only`` / ``exclude_episodic`` filter the record nodes/edges cleanly;
4. a named custom graph exports ITS rows (never the default graph's);
5. cross-tenant refusal maps to 500; an uncovered record (ChangeFeedDegraded)
   maps to 503.
"""
from __future__ import annotations

import os
import sqlite3
from types import SimpleNamespace

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import tortoise.hosted_api as ha_mod  # noqa: I001
import tortoise.record_projection as rp_mod
from tortoise import event_record as er
from tortoise.event_store import RecordCoverageRefused
from tortoise.hosted_api import app, get_current_user
from tests._http_fixtures import (
    patched_tortoise_sdk,
    quiesce_testclient_background_work,
)
from tests._verdict import verdict_client
from tests.fake_control_plane import FakeControlPlane
from tests.test_portable_export import _PgLikeConn, _init_record_sqlite
from tests.test_supabase_control import FREE_TEAM, _membership_row

ORG_ID = "org-16501"
OWNER_UID = "00000000-0000-4000-8000-000000000001"
DEFAULT_GID = "g-default-1"
CUSTOM_GID = "g-custom-2"


def _seed_record(conn: sqlite3.Connection, *, org_id: str, graph_id: str,
                 suffix: str = "") -> None:
    """Seed one graph's record rows: evicted Points, an Object, a Source (which
    makes the snapshot emit a ``Meta`` pin), two SKOS tables, and taxonomy edges."""
    pt = f"pt-live{suffix}"
    conn.execute(
        "INSERT INTO node_identity VALUES (?, ?, 'Point', ?)", (org_id, graph_id, pt)
    )
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, "
        "status, cache_tier) VALUES (?, ?, ?, ?, ?, 'statement', 'live', 'record_only')",
        (org_id, graph_id, pt, pt, f"evicted claim {suffix}"),
    )
    # episodic turn point + session (for exclude_episodic)
    turn = f"pt-turn{suffix}"
    conn.execute(
        "INSERT INTO node_identity VALUES (?, ?, 'Point', ?)", (org_id, graph_id, turn)
    )
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, "
        "status, cache_tier) VALUES (?, ?, ?, ?, 'raw turn', 'turn', 'live', 'record_only')",
        (org_id, graph_id, turn, turn),
    )
    sess = f"sess-1{suffix}"
    conn.execute(
        "INSERT INTO node_identity VALUES (?, ?, 'Session', ?)", (org_id, graph_id, sess)
    )
    # sqlite returns int 1 for a boolean column while `_is_episodic_node`
    # requires Python `is True`, so carry the flag in the props tail instead.
    conn.execute(
        "INSERT INTO session (org_id, graph_id, node_key, id, props) "
        "VALUES (?, ?, ?, ?, '{\"isEpisodic\": true, \"is_episodic\": true}')",
        (org_id, graph_id, sess, sess),
    )
    # non-live point (for live_only)
    old = f"pt-superseded{suffix}"
    conn.execute(
        "INSERT INTO node_identity VALUES (?, ?, 'Point', ?)", (org_id, graph_id, old)
    )
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, "
        "status, cache_tier) VALUES (?, ?, ?, ?, 'old claim', 'statement', "
        "'superseded', 'record_only')",
        (org_id, graph_id, old, old),
    )
    # Object with a kind concept
    obj = f"obj-1{suffix}"
    conn.execute(
        "INSERT INTO node_identity VALUES (?, ?, 'Object', ?)", (org_id, graph_id, obj)
    )
    conn.execute(
        "INSERT INTO object (org_id, graph_id, node_key, id, name, object_kind, "
        "kind_concept_id) VALUES (?, ?, ?, ?, 'AuthRule', 'rule', ?)",
        (org_id, graph_id, obj, obj, f"cpt-parent{suffix}"),
    )
    # Source — its recovery props make `export_snapshot_from_record` emit a
    # `Meta` pin (`skos:Source:...`), which the export must NOT leak.
    src = f"src-1{suffix}"
    conn.execute(
        "INSERT INTO node_identity VALUES (?, ?, 'Source', ?)", (org_id, graph_id, src)
    )
    conn.execute(
        "INSERT INTO source (org_id, graph_id, node_key, id, url, source_kind, "
        "document_kind, title) VALUES (?, ?, ?, ?, ?, 'document', 'spec', 'Spec')",
        (org_id, graph_id, src, src, f"https://example.test/{suffix or 'doc'}"),
    )
    # SKOS ConceptScheme + Concepts
    scheme = f"sch-1{suffix}"
    conn.execute(
        "INSERT INTO concept_scheme (org_id, graph_id, id, slug, role, "
        "governance_mode, title, description, created_at, updated_at) "
        "VALUES (?, ?, ?, 'core:objectTypes', 'kind', 'governed', 'Object Types', "
        "'Desc', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
        (org_id, graph_id, scheme),
    )
    for cid, slug, pref, status in (
        (f"cpt-parent{suffix}", "core:rule", "Rule", "live"),
        (f"cpt-child{suffix}", "dev:issue", "Issue", "live"),
        (f"cpt-deprecated{suffix}", "core:oldType", "Old Type", "deprecated"),
    ):
        conn.execute(
            "INSERT INTO node_identity VALUES (?, ?, 'Concept', ?)",
            (org_id, graph_id, cid),
        )
        conn.execute(
            "INSERT INTO concept (org_id, graph_id, node_key, id, scheme_id, slug, "
            "pref_label, alt_labels, definition, status, origin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, '[\"Policy\"]', 'def', ?, 'core')",
            (org_id, graph_id, cid, cid, scheme, slug, pref, status),
        )
    # Taxonomy edges: HAS_KIND, TAGGED (live), TAGGED (episodic), BROADER,
    # TAGGED (to a non-live concept), CONTAINS (episodic session -> turn).
    for rel, src_label, src_key, tgt_label, tgt_key in (
        ("HAS_KIND", "Object", obj, "Concept", f"cpt-parent{suffix}"),
        ("TAGGED", "Point", pt, "Concept", f"cpt-child{suffix}"),
        ("TAGGED", "Point", turn, "Concept", f"cpt-child{suffix}"),
        ("TAGGED", "Point", pt, "Concept", f"cpt-deprecated{suffix}"),
        ("BROADER", "Concept", f"cpt-child{suffix}", "Concept", f"cpt-parent{suffix}"),
        ("CONTAINS", "Session", sess, "Point", turn),
    ):
        conn.execute(
            "INSERT INTO relation (org_id, graph_id, rel_type, src_label, src_key, "
            "tgt_label, tgt_key, idx) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (org_id, graph_id, rel, src_label, src_key, tgt_label, tgt_key),
        )
    conn.commit()


class _PoisonGraph:
    """A FalkorDB handle that RECORDS and REFUSES every Cypher call."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def query(self, cypher, *a, **k):
        self.calls.append(cypher)
        raise AssertionError(
            f"a record-reading export must not scan FalkorDB: {cypher}")


@pytest.fixture
def poison_sdk(monkeypatch):
    """Make every DATA-graph SDK a poisoned stub; registry SDKs stay real."""
    real_make_sdk = ha_mod._make_sdk
    graph = _PoisonGraph()
    fake_sdk = SimpleNamespace(
        _get_proj=lambda: SimpleNamespace(g=graph),
        close=lambda: None,
        _bind_record_tenant=lambda *a, **k: None,
    )

    def _make_sdk(*, namespace=None, graph_name=None):
        if graph_name is not None:
            return fake_sdk
        return real_make_sdk(namespace=namespace, graph_name=graph_name)

    monkeypatch.setattr(ha_mod, "_make_sdk", _make_sdk)
    return graph


@pytest.fixture
def hosted_16501(tmp_path, monkeypatch):
    import tortoise.supabase_control as sc

    quiesce_testclient_background_work(monkeypatch)
    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [], "graphs": []})
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    db_path = str(tmp_path / "hosted.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_path)

    fake.seed("organizations", [dict(FREE_TEAM, id=ORG_ID, graph_name=f"org_{ORG_ID}")])
    fake.seed("org_memberships", [
        _membership_row(org_id=ORG_ID, user_id=OWNER_UID, role="owner"),
    ])
    fake.seed("graphs", [
        {"id": DEFAULT_GID, "org_id": ORG_ID, "name": "default", "kind": "default",
         "namespace": f"org_{ORG_ID}", "status": "active",
         "created_at": "2026-12-01T00:00:00Z"},
        {"id": CUSTOM_GID, "org_id": ORG_ID, "name": "research", "kind": "custom",
         "namespace": f"org_{ORG_ID}_{CUSTOM_GID}", "status": "active",
         "created_at": "2026-12-01T00:00:00Z"},
    ])
    audit_events: list[dict] = []

    async def _cap_audit(request, org_id, operation, **kwargs):
        audit_events.append({"org_id": org_id, "operation": operation, **kwargs})

    monkeypatch.setattr(ha_mod, "_async_audit", _cap_audit)
    from datetime import UTC, datetime
    monkeypatch.setattr(
        ha_mod, "_identity_admin_user",
        lambda uid: {"id": uid,
                     "last_sign_in_at": datetime.now(UTC).isoformat()},
    )
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}

    with patched_tortoise_sdk(db_path), verdict_client(app) as tc:
        yield tc, fake, db_path, audit_events
    app.dependency_overrides.clear()


def _wire_record(monkeypatch, conn: sqlite3.Connection, *, events=(),
                 total: int | None = None, mode: str = "record_only"):
    """Wire the record doors to the sqlite stub; return the recent-events calls."""
    monkeypatch.setenv(er.MODE_ENV, mode)
    monkeypatch.setattr(er, "open_record_for_read",
                        lambda dsn=None: _PgLikeConn(conn))
    monkeypatch.setattr(rp_mod, "scope_connection", lambda c, oid: c.cursor())
    monkeypatch.setattr(er, "require_record_coverage", lambda *a, **k: None)
    monkeypatch.setattr(er, "resolve_tenant_for_proj",
                        lambda _proj: (ORG_ID, DEFAULT_GID))
    rows = [dict(e) for e in events]
    tot = len(rows) if total is None else total
    calls: list[dict] = []

    def _recent(_conn, *, org_id, graph_id, limit):
        calls.append({"org_id": org_id, "graph_id": graph_id, "limit": limit})
        return ([dict(r) for r in rows[:limit]], tot)

    monkeypatch.setattr(er, "record_recent_events", _recent)
    return calls


def test_hosted_tortoise_export_reads_nodes_skos_edges_and_events_from_the_record(
    hosted_16501, poison_sdk, monkeypatch,
):
    """The whole snapshot comes from the record on BOTH record-reading rungs.

    Evicted / ``record_only`` Points, an Object, a Source, SKOS
    ConceptScheme+Concepts and the TAGGED/HAS_KIND/BROADER edges all export;
    the snapshot's Meta pin does not leak; zero FalkorDB scans run.
    """
    tc, _fake, _db, _audit = hosted_16501
    conn = _init_record_sqlite()
    _seed_record(conn, org_id=ORG_ID, graph_id=DEFAULT_GID)
    events = [
        {"seq": 3, "ts": "2026-12-16T00:00:03+00:00", "type": "PointAdded",
         "event_id": "ev-1", "payload": {"id": "pt-live"}},
        {"seq": 2, "ts": "2026-12-16T00:00:02+00:00", "type": "DecisionRecorded",
         "event_id": "ev-2", "payload": {"eventKind": "decision"}},
        {"seq": 1, "ts": "2026-12-16T00:00:01+00:00", "type": "PointAdded",
         "event_id": "ev-3", "payload": {"id": "pt-turn"}},
    ]
    _wire_record(monkeypatch, conn, events=events, mode="record_only")

    r = tc.get(f"/v1/organizations/{ORG_ID}/export?format=tortoise")
    assert r.status_code == 200, r.text
    body = r.json()

    point_ids = {p["id"] for p in body["points"]}
    assert {"pt-live", "pt-turn", "pt-superseded"} <= point_ids
    live = next(p for p in body["points"] if p["id"] == "pt-live")
    assert live["kind"] == "statement" and "pointKind" not in live

    entities = body["entities"]
    labels_by_id = {
        e.get("id"): list(e.get("labels") or []) for e in entities if e.get("id")
    }
    assert labels_by_id["obj-1"] == ["Object"]
    assert labels_by_id["src-1"] == ["Source"]
    assert labels_by_id["cpt-parent"] == ["Concept"]
    assert labels_by_id["cpt-child"] == ["Concept"]
    assert labels_by_id["sch-1"] == ["ConceptScheme"]
    scheme = next(e for e in entities if e.get("id") == "sch-1")
    assert scheme["slug"] == "core:objectTypes"
    # The record snapshot's Meta pin (from the Source's recovery props) must
    # not leak into user entities.
    assert not any("Meta" in (e.get("labels") or []) for e in entities)
    assert not any(str(e.get("key") or "").startswith("skos:") for e in entities)

    edges = body["edges"]
    by_type = {
        (e["type"], e["source"], e["target"]): e
        for e in edges
    }
    assert by_type[("HAS_KIND", "obj-1", "cpt-parent")]["source_labels"] == ["Object"]
    assert by_type[("HAS_KIND", "obj-1", "cpt-parent")]["target_labels"] == ["Concept"]
    assert ("TAGGED", "pt-live", "cpt-child") in by_type
    assert ("BROADER", "cpt-child", "cpt-parent") in by_type

    assert [e["event_id"] for e in body["events"]] == ["ev-1", "ev-2", "ev-3"]
    summary = body["summary"]
    assert summary["events"] == 3
    assert "events_total" not in summary
    assert summary["nodes"] == 13  # 3 points + 7 entities + 3 events
    assert poison_sdk.calls == [], "the record rung must issue ZERO Cypher reads"

    # The `record_read` rung and the per-graph route resolve + export the same
    # record graph (default graph id from the control plane).
    _wire_record(monkeypatch, conn, events=events, mode="record_read")
    r_graph = tc.get(
        f"/v1/graphs/default/export?org_id={ORG_ID}&format=tortoise"
    )
    assert r_graph.status_code == 200, r_graph.text
    gbody = r_graph.json()
    assert {p["id"] for p in gbody["points"]} == {
        "pt-live", "pt-turn", "pt-superseded",
    }
    assert len(gbody["edges"]) == len(edges)
    assert poison_sdk.calls == []


def test_hosted_tortoise_export_truncation_and_filters_survive_on_record_rows(
    hosted_16501, poison_sdk, monkeypatch,
):
    """Truncation metadata survives a filtered export, and both filters drop
    the record's episodic/non-live nodes AND the edges that point at them."""
    tc, _fake, _db, _audit = hosted_16501
    conn = _init_record_sqlite()
    _seed_record(conn, org_id=ORG_ID, graph_id=DEFAULT_GID)
    # The record answers a 2-row newest window out of 5 total.
    calls = _wire_record(
        monkeypatch, conn,
        events=[
            {"seq": 5, "ts": "2026-12-16T00:00:05+00:00", "type": "TurnCaptured",
             "eventKind": "turn", "event_id": "ev-turn",
             "payload": {"id": "pt-turn"}},
            {"seq": 4, "ts": "2026-12-16T00:00:04+00:00", "type": "PointAdded",
             "event_id": "ev-live", "payload": {"id": "pt-live"}},
        ],
        total=5,
    )
    monkeypatch.setattr(ha_mod, "_EXPORT_MAX_EVENTS", 2)

    r_ep = tc.get(
        f"/v1/organizations/{ORG_ID}/export?format=tortoise&exclude_episodic=true"
    )
    assert r_ep.status_code == 200, r_ep.text
    ep = r_ep.json()
    assert calls[-1]["limit"] == 2
    # Episodic turn Point + Session are gone, the live Point remains.
    ep_point_ids = {p["id"] for p in ep["points"]}
    assert "pt-live" in ep_point_ids and "pt-turn" not in ep_point_ids
    assert not any(e.get("id") == "sess-1" for e in ep["entities"])
    # Edges incident to the excluded turn/session are dropped; live taxonomy
    # edges (TAGGED/HAS_KIND/BROADER) survive.
    ep_edges = {(e["type"], e["source"], e["target"]) for e in ep["edges"]}
    assert ("TAGGED", "pt-live", "cpt-child") in ep_edges
    assert ("HAS_KIND", "obj-1", "cpt-parent") in ep_edges
    assert ("BROADER", "cpt-child", "cpt-parent") in ep_edges
    assert ("CONTAINS", "sess-1", "pt-turn") not in ep_edges
    assert ("TAGGED", "pt-turn", "cpt-child") not in ep_edges
    # Episodic events are dropped, the live one kept; the truncation record
    # survives the filter swap.
    assert [e["event_id"] for e in ep["events"]] == ["ev-live"]
    assert ep["summary"]["events"] == 1
    assert ep["summary"]["events_total"] == 5
    assert ep["summary"]["events_truncated"] is True

    # live_only drops the superseded Point and the deprecated Concept (+ edges).
    r_live = tc.get(
        f"/v1/organizations/{ORG_ID}/export?format=tortoise&live_only=true"
    )
    assert r_live.status_code == 200, r_live.text
    live = r_live.json()
    live_point_ids = {p["id"] for p in live["points"]}
    assert "pt-live" in live_point_ids and "pt-superseded" not in live_point_ids
    assert not any(e.get("id") == "cpt-deprecated" for e in live["entities"])
    live_edges = {(e["type"], e["source"], e["target"]) for e in live["edges"]}
    assert ("TAGGED", "pt-live", "cpt-deprecated") not in live_edges
    assert ("TAGGED", "pt-live", "cpt-child") in live_edges
    assert live["summary"]["events_total"] == 5
    assert live["summary"]["events_truncated"] is True
    assert poison_sdk.calls == []


def test_hosted_graph_export_reads_the_named_graph_from_the_record(
    hosted_16501, poison_sdk, monkeypatch,
):
    """A named custom graph exports ITS rows, never the default graph's."""
    tc, _fake, _db, _audit = hosted_16501
    conn = _init_record_sqlite()
    _seed_record(conn, org_id=ORG_ID, graph_id=DEFAULT_GID, suffix="")
    _seed_record(conn, org_id=ORG_ID, graph_id=CUSTOM_GID, suffix="-custom")
    calls = _wire_record(monkeypatch, conn)

    r_custom = tc.get(
        f"/v1/graphs/{CUSTOM_GID}/export?org_id={ORG_ID}&format=tortoise"
    )
    assert r_custom.status_code == 200, r_custom.text
    custom = r_custom.json()
    assert calls[-1]["graph_id"] == CUSTOM_GID
    custom_ids = {p["id"] for p in custom["points"]}
    assert custom_ids == {
        "pt-live-custom", "pt-turn-custom", "pt-superseded-custom",
    }
    # the default graph's rows never leak into the named graph's export
    custom_entity_ids = {e.get("id") for e in custom["entities"] if e.get("id")}
    assert "obj-1-custom" in custom_entity_ids
    assert "obj-1" not in custom_entity_ids
    assert "sch-1" not in custom_entity_ids
    r_default = tc.get(
        f"/v1/graphs/default/export?org_id={ORG_ID}&format=tortoise"
    )
    assert r_default.status_code == 200, r_default.text
    default = r_default.json()
    assert calls[-1]["graph_id"] == DEFAULT_GID
    assert {p["id"] for p in default["points"]} == {
        "pt-live", "pt-turn", "pt-superseded",
    }
    assert not any(str(e.get("id") or "").endswith("-custom")
                   for e in default["entities"])
    assert poison_sdk.calls == []


def test_hosted_tortoise_export_refuses_cross_tenant_and_maps_degraded_to_503(
    hosted_16501, poison_sdk, monkeypatch,
):
    """Cross-tenant resolution is refused (500, no leak); an uncovered record
    (``ChangeFeedDegraded``) maps to 503 on both routes."""
    tc, _fake, _db, _audit = hosted_16501
    conn = _init_record_sqlite()
    _seed_record(conn, org_id=ORG_ID, graph_id=DEFAULT_GID)
    _seed_record(conn, org_id="other-org", graph_id=DEFAULT_GID, suffix="-other")
    calls = _wire_record(
        monkeypatch, conn,
        events=[{"seq": 1, "ts": "2026-12-16T00:00:01+00:00", "type": "PointAdded",
                 "event_id": "ev-other", "payload": {"content": "another org event"}}],
    )

    # Force the RESOLVER branch and point the ambient tenant at another org.
    monkeypatch.setattr(ha_mod, "_resolve_default_record_graph_id_sync", lambda _org: None)
    monkeypatch.setattr(er, "resolve_tenant_for_proj",
                        lambda _proj: ("other-org", DEFAULT_GID))
    r_bad = tc.get(f"/v1/organizations/{ORG_ID}/export?format=tortoise")
    assert r_bad.status_code == 500, r_bad.text
    assert "another org event" not in r_bad.text
    assert "pt-live-other" not in r_bad.text

    # The coverage gate's refusal is a degraded store -> 503, not a 500.
    monkeypatch.setattr(er, "resolve_tenant_for_proj",
                        lambda _proj: (ORG_ID, DEFAULT_GID))

    def _refuse(*_a, **_k):
        raise RecordCoverageRefused("the record covers 3 of 9 nodes")

    monkeypatch.setattr(er, "require_record_coverage", _refuse)
    for url in (
        f"/v1/organizations/{ORG_ID}/export?format=tortoise",
        f"/v1/graphs/default/export?org_id={ORG_ID}&format=tortoise",
    ):
        r_deg = tc.get(url)
        assert r_deg.status_code == 503, r_deg.text
        assert "ev-other" not in r_deg.text
    assert calls == [], "the coverage refusal fires before the record read door"
    assert poison_sdk.calls == []
