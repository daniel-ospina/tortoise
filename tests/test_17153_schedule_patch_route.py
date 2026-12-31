"""#17153 PR 2 tests for temporal schedule patching on PATCH /v1/sense-making/entities/{id}."""

from __future__ import annotations

import contextlib
import os
from operator import methodcaller

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
from tests._org_teardown import drop_namespace_graphs
from tortoise.config import is_db_uri
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated


@pytest.fixture
def schedule_ns():
    # Docker honors test_ names across tmp_path values. Replays share only the prefix.
    namespace = f"test_team_17153_{os.urandom(8).hex()}"
    yield namespace

    # Some tests reopen the graph after the HTTP client is torn down.
    if is_db_uri(os.environ.get("TORTOISE_DB_URI")):
        with TortoiseSDK(namespace=namespace) as sdk:
            survivors = drop_namespace_graphs(sdk, namespace)
            assert not survivors


def _write_cypher(sdk: TortoiseSDK, cypher: str, params: dict | None = None):
    return methodcaller("query", cypher, params=params)(sdk._get_proj().g)


def _setup_client(tmp_path, monkeypatch, schedule_ns, *, role: str = "owner"):
    db_file = str(tmp_path / "schedule_patch.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.com")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop)
    monkeypatch.setattr(ha, "_async_audit", _noop)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    role_box = {"role": role}
    org = {
        "org_id": schedule_ns,
        "key_id": "k-17153-patch",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": schedule_ns,
        "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": False,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000002",
        "max_users": 25,
        "max_graphs": 10,
        "max_points": 50000,
        "max_api_keys": 5,
        "max_sessions": None,
    }

    async def _override_org():
        return {**org, "membership_role": role_box["role"]}

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    return TestClient(app), db_file, role_box


def _teardown_client():
    app.dependency_overrides.pop(get_current_org_session_ungated, None)
    for ns in list(ha._FALLBACK_KEEPALIVE):
        anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
        if anchor is not None:
            with contextlib.suppress(Exception):
                anchor.close()


def test_patch_entity_temporal_schedule_lifecycle_and_validation(tmp_path, monkeypatch, schedule_ns):
    client, db_file, role_box = _setup_client(tmp_path, monkeypatch, schedule_ns)
    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
    try:
        item_id = seed.create_entity("object", "Rollout checklist", objectKind="core:WorkItem")["node"]["id"]
        evt_id = seed.create_entity("event", "Release cutover", eventKind="milestone")["node"]["id"]
        # Seed legacy validFrom/validTo directly on the Event to confirm clearing removes fallback properties too.
        _write_cypher(
            seed,
            "MATCH (e:Event {eventId: $eid}) SET e.validFrom = '2027-02-01', e.validTo = '2027-02-10'",
            params={"eid": evt_id},
        )
    finally:
        seed.close()

    try:
        # Initially unscheduled on timeline
        r0 = client.get("/v1/sense-making/work?view=timeline")
        assert r0.status_code == 200, r0.text
        b0 = r0.json()
        assert [i["id"] for i in b0["items"]] == []
        assert [i["id"] for i in b0["unscheduled"]["items"]] == [item_id]

        # 1. Invalid ISO string returns 422
        r_bad = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "not-a-date"},
        )
        assert r_bad.status_code == 422

        # 2. Inverted range in single PATCH returns 422 without mutating node
        r_inv = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "2027-03-10", "validTo": "2027-03-01"},
        )
        assert r_inv.status_code == 422
        check_inv = client.get("/v1/sense-making/work?view=timeline").json()
        assert [i["id"] for i in check_inv["unscheduled"]["items"]] == [item_id]

        # 3. Assign validFrom/validTo on Object -> moves from unscheduled to scheduled items
        r_set = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "2027-01-15", "validTo": "2027-02-28"},
        )
        assert r_set.status_code == 200, r_set.text
        b1 = client.get("/v1/sense-making/work?view=timeline").json()
        assert [i["id"] for i in b1["items"]] == [item_id]
        assert b1["items"][0]["schedule"]["valid_from"] == "2027-01-15"
        assert b1["items"][0]["schedule"]["valid_to"] == "2027-02-28"
        assert b1["items"][0]["schedule"]["source"] == "explicit"
        assert b1["unscheduled"]["items"] == []

        # 4. Inverted update against stored validTo returns 422 and preserves stored dates
        r_inv_stored = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "2027-03-05"},
        )
        assert r_inv_stored.status_code == 422
        b_after_inv = client.get("/v1/sense-making/work?view=timeline").json()
        assert b_after_inv["items"][0]["schedule"]["valid_from"] == "2027-01-15"
        assert b_after_inv["items"][0]["schedule"]["valid_to"] == "2027-02-28"

        # 5. Clear dates with empty strings -> moves Object back to unscheduled
        r_clr = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "", "validTo": ""},
        )
        assert r_clr.status_code == 200, r_clr.text
        b2 = client.get("/v1/sense-making/work?view=timeline").json()
        assert b2["items"] == []
        assert [i["id"] for i in b2["unscheduled"]["items"]] == [item_id]

        # 6. Event update maps validFrom/validTo -> startedAt/endedAt
        r_evt = client.patch(
            f"/v1/sense-making/entities/{evt_id}",
            json={"validFrom": "2027-02-05", "validTo": "2027-02-12"},
        )
        assert r_evt.status_code == 200, r_evt.text
        verify = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
        try:
            rows = verify._get_proj().g.ro_query(
                "MATCH (e:Event {eventId: $eid}) RETURN e.startedAt, e.endedAt, e.validFrom, e.validTo",
                params={"eid": evt_id},
            ).result_set
            assert rows[0][0] == "2027-02-05"
            assert rows[0][1] == "2027-02-12"
        finally:
            verify.close()

        # 7. Clearing Event dates with None clears startedAt/endedAt AND legacy validFrom/validTo
        r_evt_clr = client.patch(
            f"/v1/sense-making/entities/{evt_id}",
            json={"validFrom": None, "validTo": None},
        )
        assert r_evt_clr.status_code == 200, r_evt_clr.text
        verify = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
        try:
            rows = verify._get_proj().g.ro_query(
                "MATCH (e:Event {eventId: $eid}) RETURN e.startedAt, e.endedAt, e.validFrom, e.validTo",
                params={"eid": evt_id},
            ).result_set
            assert rows[0][0] is None
            assert rows[0][1] is None
            assert rows[0][2] is None
            assert rows[0][3] is None
        finally:
            verify.close()

        # 8. Read-only viewer gets 403
        role_box["role"] = "viewer"
        r_ro = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "2027-01-10"},
        )
        assert r_ro.status_code == 403
    finally:
        _teardown_client()


def test_patch_entity_layer_disambiguation_and_rollback_isolation(tmp_path, monkeypatch, schedule_ns):
    import tortoise.sense_making_routes as smr

    client, db_file, _role_box = _setup_client(tmp_path, monkeypatch, schedule_ns)
    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
    try:
        # Seed a colliding Subject and Object sharing id='collision'
        _write_cypher(
            seed,
            "CREATE (:Subject {id: 'collision', name: 'Alice Owner', subjectKind: 'person', status: 'live'}) "
            "CREATE (:Object {id: 'collision', name: 'Collision Work', objectKind: 'core:WorkItem', status: 'live', validTo: '2027-04-01'})",
        )
    finally:
        seed.close()

    try:
        # 1. Bare PATCH without layer is rejected as 409 leaving both untouched
        r_ambig = client.patch(
            "/v1/sense-making/entities/collision",
            json={"validTo": "2027-05-05"},
        )
        assert r_ambig.status_code == 409, r_ambig.text

        verify = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
        try:
            rows = verify._get_proj().g.ro_query(
                "MATCH (n) WHERE n.id = 'collision' RETURN labels(n), n.validTo ORDER BY head(labels(n))"
            ).result_set
            assert rows == [[["Object"], "2027-04-01"], [["Subject"], None]]
        finally:
            verify.close()

        # 2. Layer='Object' mutates ONLY the Object node
        r_obj = client.patch(
            "/v1/sense-making/entities/collision",
            json={"layer": "Object", "validTo": "2027-05-05"},
        )
        assert r_obj.status_code == 200, r_obj.text
        assert r_obj.json()["entity"]["layer"] == "Object"

        verify = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
        try:
            rows = verify._get_proj().g.ro_query(
                "MATCH (n) WHERE n.id = 'collision' RETURN labels(n), n.validTo ORDER BY head(labels(n))"
            ).result_set
            assert rows == [[["Object"], "2027-05-05"], [["Subject"], None]]
        finally:
            verify.close()

        # 3. Layer='Subject' mutates ONLY the Subject node and returns Subject entity
        r_subj = client.patch(
            "/v1/sense-making/entities/collision",
            json={"layer": "Subject", "validTo": "2027-06-06"},
        )
        assert r_subj.status_code == 200, r_subj.text
        assert r_subj.json()["entity"]["layer"] == "Subject"

        verify = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
        try:
            rows = verify._get_proj().g.ro_query(
                "MATCH (n) WHERE n.id = 'collision' RETURN labels(n), n.validTo ORDER BY head(labels(n))"
            ).result_set
            assert rows == [[["Object"], "2027-05-05"], [["Subject"], "2027-06-06"]]
        finally:
            verify.close()

        # 4. Injected history-read failure rolls back ONLY the targeted layer
        def _boom(*_args, **_kwargs):
            raise RuntimeError("history read boom")

        monkeypatch.setattr(smr, "entity_history_and_sources", _boom)
        r_fail = client.patch(
            "/v1/sense-making/entities/collision",
            json={"layer": "Object", "validTo": "2027-08-08"},
        )
        assert r_fail.status_code >= 500

        verify = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
        try:
            rows = verify._get_proj().g.ro_query(
                "MATCH (n) WHERE n.id = 'collision' RETURN labels(n), n.validTo ORDER BY head(labels(n))"
            ).result_set
            assert rows == [[["Object"], "2027-05-05"], [["Subject"], "2027-06-06"]]
        finally:
            verify.close()
    finally:
        _teardown_client()


def test_patch_entity_point_validity_precision_and_strict_iso(tmp_path, monkeypatch, schedule_ns):
    client, db_file, _role_box = _setup_client(tmp_path, monkeypatch, schedule_ns)
    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
    try:
        pt_unknown = seed._create_point(
            "statement",
            "End unknown claim",
            validFrom="2026-01-01",
            validToPrecision="unknown",
        )["id"]
        pt_day = seed._create_point(
            "statement",
            "Day precision end claim",
            validFrom="2026-01-01",
            validTo="2027-05-05",
            validToPrecision="day",
        )["id"]
        pt_legacy = seed._create_point(
            "statement",
            "Legacy no precision claim",
            validFrom="2026-01-01",
        )["id"]
        item_id = seed.create_entity("object", "ISO checks item", objectKind="core:WorkItem")["node"]["id"]
    finally:
        seed.close()

    try:
        # 1. Point with validToPrecision='unknown' rejects validTo update with 422
        r_unk = client.patch(
            f"/v1/sense-making/entities/{pt_unknown}",
            json={"validTo": "2027-05-05"},
        )
        assert r_unk.status_code == 422, r_unk.text

        # 2. Point with validToPrecision='day' rejects clearing validTo with 422
        r_day_clr = client.patch(
            f"/v1/sense-making/entities/{pt_day}",
            json={"validTo": ""},
        )
        assert r_day_clr.status_code == 422, r_day_clr.text

        # Verify both Points remained intact
        verify = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
        try:
            u_row = verify._get_proj().g.ro_query(
                "MATCH (p:Point {id: $id}) RETURN p.validTo, p.validToPrecision",
                params={"id": pt_unknown},
            ).result_set
            assert u_row == [[None, "unknown"]]
            d_row = verify._get_proj().g.ro_query(
                "MATCH (p:Point {id: $id}) RETURN p.validTo, p.validToPrecision",
                params={"id": pt_day},
            ).result_set
            assert d_row == [["2027-05-05", "day"]]
        finally:
            verify.close()

        # 3. Legacy Point without precision accepts validTo
        r_leg = client.patch(
            f"/v1/sense-making/entities/{pt_legacy}",
            json={"validTo": "2027-05-05"},
        )
        assert r_leg.status_code == 200, r_leg.text

        # 4. Strict ISO-8601 boundary parity with workScheduleHelpers.js
        for bad in ("2027-01-01X12:00", "2027-01-01T12:00+00:99", "2027-02-29", "2027-01-01T24:00:00Z"):
            r_bad = client.patch(f"/v1/sense-making/entities/{item_id}", json={"validFrom": bad})
            assert r_bad.status_code == 422, f"{bad} unexpectedly returned {r_bad.status_code}: {r_bad.text}"

        for good in ("2028-02-29", "0001-01-01", "2027-01-01T23:30:00"):
            r_ok = client.patch(f"/v1/sense-making/entities/{item_id}", json={"validFrom": good})
            assert r_ok.status_code == 200, f"{good} unexpectedly returned {r_ok.status_code}: {r_ok.text}"
    finally:
        _teardown_client()


def test_timeline_cross_page_dependencies_and_goal_measurement_statuses(tmp_path, monkeypatch, schedule_ns):
    from tortoise.sense_making import work_cascade_projection

    client, db_file, _role_box = _setup_client(tmp_path, monkeypatch, schedule_ns)
    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
    try:
        # Cross-page scheduled + unscheduled dependencies
        card_a = seed.create_entity("object", "Alpha step", objectKind="pm:card", validFrom="2027-01-05", validTo="2027-01-20")["node"]["id"]
        card_b = seed.create_entity("object", "Beta step", objectKind="pm:card", validFrom="2027-02-05", validTo="2027-02-20")["node"]["id"]
        card_u = seed.create_entity("object", "Unscheduled step", objectKind="pm:card")["node"]["id"]
        seed.link_entities("blocks", card_b, card_a)  # card_a blocks card_b
        seed.link_entities("blocks", card_u, card_a)  # card_a blocks card_u

        # Goals exercising all 4 authoritative measurement_status values
        g_met = seed.create_entity("object", "Goal Met", objectKind="core:goal")["node"]["id"]
        g_unmet = seed.create_entity("object", "Goal Unmet", objectKind="core:goal")["node"]["id"]
        g_unknown = seed.create_entity("object", "Goal Pending", objectKind="core:goal")["node"]["id"]
        g_none = seed.create_entity("object", "Goal No Target", objectKind="core:goal")["node"]["id"]

        ind_met = seed.create_entity("object", "Latency Met", objectKind="core:indicator")["node"]["id"]
        tgt_met = seed.create_entity("object", "Target Met", objectKind="core:target", comparator="<=", threshold=100.0, dwell=1)["node"]["id"]
        seed.link_entities("measuredBy", g_met, ind_met, direction="->")
        seed.link_entities("hasTarget", ind_met, tgt_met, direction="->")
        seed.create_entity(
            "event",
            "Met reading",
            eventKind="measurement",
            aboutObject=ind_met,
            value=50.0,
            unit="ms",
            startedAt="2027-01-01T00:00:00Z",
        )

        ind_unmet = seed.create_entity("object", "Latency Unmet", objectKind="core:indicator")["node"]["id"]
        tgt_unmet = seed.create_entity("object", "Target Unmet", objectKind="core:target", comparator="<=", threshold=100.0, dwell=1)["node"]["id"]
        seed.link_entities("measuredBy", g_unmet, ind_unmet, direction="->")
        seed.link_entities("hasTarget", ind_unmet, tgt_unmet, direction="->")
        seed.create_entity(
            "event",
            "Unmet reading",
            eventKind="measurement",
            aboutObject=ind_unmet,
            value=250.0,
            unit="ms",
            startedAt="2027-01-01T00:00:00Z",
        )

        ind_unk = seed.create_entity("object", "Latency Pending", objectKind="core:indicator")["node"]["id"]
        tgt_unk = seed.create_entity("object", "Target Pending", objectKind="core:target", comparator="<=", threshold=100.0, dwell=1)["node"]["id"]
        seed.link_entities("measuredBy", g_unknown, ind_unk, direction="->")
        seed.link_entities("hasTarget", ind_unk, tgt_unk, direction="->")

        # Evaluate judgements for met and unmet goals
        from tortoise import goal_judgement

        goal_judgement.judge_and_record(
            seed, goal_id=g_met, indicator_id=ind_met,
            target=goal_judgement.Target(target_id=tgt_met, comparator="<=", threshold=100.0, dwell=1),
        )
        goal_judgement.judge_and_record(
            seed, goal_id=g_unmet, indicator_id=ind_unmet,
            target=goal_judgement.Target(target_id=tgt_unmet, comparator="<=", threshold=100.0, dwell=1),
        )

        # Verify authoritative measurement_status directly on work_cascade_projection
        res = work_cascade_projection(seed, group_by="goal")
        by_id = {g["id"]: g.get("measurement_status") for g in res["groups"]}
        assert by_id[g_met] == "met", by_id
        assert by_id[g_unmet] == "unmet", by_id
        assert by_id[g_unknown] == "unknown", by_id
        assert by_id[g_none] == "no_target", by_id
    finally:
        seed.close()

    try:
        p1 = client.get("/v1/sense-making/work?view=timeline&limit=1&offset=0&unlinked_limit=1&unlinked_offset=0").json()
        p2 = client.get("/v1/sense-making/work?view=timeline&limit=1&offset=1&unlinked_limit=1&unlinked_offset=0").json()
        assert [i["id"] for i in p1["items"]] == [card_a]
        assert [i["id"] for i in p2["items"]] == [card_b]
        p1_deps = {(d["blocker_id"], d["blocked_id"]) for d in p1["dependencies"]}
        p2_deps = {(d["blocker_id"], d["blocked_id"]) for d in p2["dependencies"]}
        assert (card_a, card_b) in p1_deps
        assert (card_a, card_u) in p1_deps
        assert (card_a, card_b) in p2_deps
    finally:
        _teardown_client()


def test_r2_excluded_node_fanout_hybrid_point_promote_retract_and_aliases(tmp_path, monkeypatch, schedule_ns):
    from tortoise.exceptions import NameAlreadyHeld

    client, db_file, _role_box = _setup_client(tmp_path, monkeypatch, schedule_ns)
    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
    try:
        g = seed._get_proj().g
        # R2 P1-2: :Object + :Object:Tag sharing id='tagdup'
        g.query("CREATE (n:Object {id: 'tagdup', name: 'WorkItem', objectKind: 'pm:card', status: 'live'})")
        g.query("CREATE (t:Object:Tag {id: 'tagdup', name: 'TagTwin', status: 'live'})")

        # R2 P1-3: Hybrid :Point:Object with validToPrecision='unknown'
        g.query(
            "CREATE (h:Point:Object {id: 'hy', content: 'Hybrid', objectKind: 'pm:card', "
            "status: 'live', validToPrecision: 'unknown'})"
        )
        # Public intake rejects _target_label directly and inside nested props
        with pytest.raises(ValueError, match="_target_label"):
            seed.update_knowledge("hy", _target_label="Object", validTo="2027-08-01")
        with pytest.raises(ValueError, match="_target_label"):
            seed.update_knowledge("hy", props={"_target_label": "Object", "validTo": "2027-08-01"})
        # Internal _target_label='Object' still enforces hybrid :Point precision guard
        with pytest.raises(ValueError, match="unknown"):
            seed._update_entity("hy", _target_label="Object", validTo="2027-08-01")
        hy_vt = g.query("MATCH (h:Point:Object {id: 'hy'}) RETURN h.validTo").result_set[0][0]
        assert hy_vt is None

        # R2 P1-4: Colliding :Subject and :Object sharing id='colpr'
        g.query("CREATE (s:Subject {id: 'colpr', name: 'OwnerX', subjectKind: 'person', status: 'draft'})")
        g.query("CREATE (o:Object {id: 'colpr', name: 'CardX', objectKind: 'pm:card', status: 'draft'})")
        # R2 P2-7: Another :Subject holds 'Taken', rename Object colpr -> 'Taken' succeeds
        g.query("CREATE (s2:Subject {id: 'other-subj', name: 'Taken', subjectKind: 'person', status: 'live'})")
        # Hybrid :Object:Subject renaming to 'Taken' MUST still refuse
        g.query("CREATE (hs:Object:Subject {id: 'hy-os', name: 'HyOS', objectKind: 'pm:card', subjectKind: 'person', status: 'live'})")
        with pytest.raises(NameAlreadyHeld):
            seed._update_entity("hy-os", _target_label="Object", name="Taken")

        # R2 P1-5: Alias-only :Object nodes (eventId only, url only, HTTPS URL only)
        g.query("CREATE (a1:Object {eventId: 'ev-only-obj', name: 'EvOnly', objectKind: 'pm:card', status: 'live'})")
        g.query("CREATE (a2:Object {url: 'urlonly', name: 'UrlOnly', objectKind: 'pm:card', status: 'live'})")
        g.query("CREATE (a3:Object {url: 'https://example.com/item/1', name: 'HttpsOnly', objectKind: 'pm:card', status: 'live'})")
        # :Object with canonical id + slash URL alias
        g.query(
            "CREATE (a4:Object {id: 'obj-slash', url: 'https://example.com/item/2', "
            "name: 'HasIdAndUrl', objectKind: 'pm:card', status: 'live'})"
        )
        # :Source with url only (writable via secondary probe)
        g.query("CREATE (src:Source {url: 'https://example.com/doc/1', title: 'Doc', status: 'live'})")
        # :Event with eventId only
        g.query("CREATE (ev:Event {eventId: 'ev-only-evt', name: 'Ev', eventKind: 'milestone', status: 'live'})")
    finally:
        seed.close()

    try:
        # P1-2: PATCH on tagdup with layer=Object returns 409 and mutates neither node
        r_tag = client.patch("/v1/sense-making/entities/tagdup", json={"layer": "Object", "validTo": "2027-05-01"})
        assert r_tag.status_code == 409, r_tag.text

        # P1-4: promote & retract without layer return 409; with layer=Object update ONLY Object
        assert client.post("/v1/sense-making/entities/colpr/promote", json={}).status_code == 409
        assert client.post("/v1/sense-making/entities/colpr/retract", json={}).status_code == 409

        r_prom = client.post("/v1/sense-making/entities/colpr/promote", json={"layer": "Object"})
        assert r_prom.status_code == 200, r_prom.text
        r_ren = client.patch("/v1/sense-making/entities/colpr", json={"layer": "Object", "name": "Taken"})
        assert r_ren.status_code == 200, r_ren.text
        r_ret = client.post("/v1/sense-making/entities/colpr/retract", json={"layer": "Object"})
        assert r_ret.status_code == 200, r_ret.text

        # P1-5: alias-only :Object nodes refuse with 422 instead of fake 200
        assert client.patch("/v1/sense-making/entities/ev-only-obj", json={"validTo": "2027-06-01"}).status_code == 422
        assert client.patch("/v1/sense-making/entities/urlonly", json={"validTo": "2027-06-01"}).status_code == 422
        assert client.patch("/v1/sense-making/entities/https://example.com/item/1", json={"validTo": "2027-06-01"}).status_code == 422
        # Canonical id + slash URL alias works both raw and %2F-encoded
        r_raw = client.patch("/v1/sense-making/entities/https://example.com/item/2", json={"validTo": "2027-06-01"})
        assert r_raw.status_code == 200, r_raw.text
        r_enc = client.patch("/v1/sense-making/entities/https%3A%2F%2Fexample.com%2Fitem%2F2", json={"validTo": "2027-06-02"})
        assert r_enc.status_code == 200, r_enc.text
        # Slash-URL Source (secondary writable probe, using writable `name` prop per #3998/D30) and eventId-only Event succeed
        r_src = client.patch("/v1/sense-making/entities/https://example.com/doc/1", json={"name": "Doc Updated"})
        assert r_src.status_code == 200, r_src.text
        r_ev = client.patch("/v1/sense-making/entities/ev-only-evt", json={"validTo": "2027-06-04"})
        assert r_ev.status_code == 200, r_ev.text
    finally:
        _teardown_client()

    verify = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
    try:
        vg = verify._get_proj().g
        tag_rows = vg.query("MATCH (n:Object {id: 'tagdup'}) RETURN labels(n), n.validTo").result_set
        assert all(row[1] is None for row in tag_rows), tag_rows
        subj_status = vg.query("MATCH (s:Subject {id: 'colpr'}) RETURN s.status, s.name").result_set[0]
        obj_status = vg.query("MATCH (o:Object {id: 'colpr'}) RETURN o.status, o.name").result_set[0]
        assert subj_status == ["draft", "OwnerX"], subj_status
        assert obj_status == ["deprecated", "Taken"], obj_status
        for q in (
            "MATCH (n:Object {eventId: 'ev-only-obj'}) RETURN n.validTo",
            "MATCH (n:Object {url: 'urlonly'}) RETURN n.validTo",
            "MATCH (n:Object {url: 'https://example.com/item/1'}) RETURN n.validTo",
        ):
            assert vg.query(q).result_set[0][0] is None
        assert vg.query("MATCH (n:Object {id: 'obj-slash'}) RETURN n.validTo").result_set[0][0] == "2027-06-02"
        assert vg.query("MATCH (n:Source {url: 'https://example.com/doc/1'}) RETURN n.name").result_set[0][0] == "Doc Updated"
        assert vg.query("MATCH (n:Event {eventId: 'ev-only-evt'}) RETURN n.endedAt").result_set[0][0] == "2027-06-04"
    finally:
        verify.close()


def test_r2_iso_parity_and_goal_measurement_failure_omission(tmp_path, monkeypatch, schedule_ns):
    from tortoise import sense_making
    from tortoise.sense_making import _parse_temporal_bound, work_cascade_projection

    bad_iso_cases = (
        "0001-01-01T00:00:00+05:00",
        "0000-01-01",
        "9999-12-31T23:59:00-04:00",
        "２０２７-01-01",
        "\ufeff2027-01-01",
    )
    for bad in bad_iso_cases:
        assert _parse_temporal_bound(bad, is_end=False) is None, f"Should reject {bad!r}"

    client, db_file, _role_box = _setup_client(tmp_path, monkeypatch, schedule_ns)
    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
    try:
        item_id = seed.create_entity("object", "ISO parity item", objectKind="pm:card")["node"]["id"]
        goal_id = seed.create_entity("object", "Timeline Goal", objectKind="core:goal")["node"]["id"]
        child_id = seed.create_entity(
            "object", "Timeline Child", objectKind="pm:card",
            validFrom="2027-02-01", validTo="2027-02-15",
        )["node"]["id"]
        seed.link_entities("addresses", child_id, goal_id, direction="->")
        ind_id = seed.create_entity("object", "Ind", objectKind="core:indicator")["node"]["id"]
        tgt_id = seed.create_entity("object", "Tgt", objectKind="core:target", comparator="<=", threshold=10.0, dwell=1)["node"]["id"]
        seed.link_entities("measuredBy", goal_id, ind_id, direction="->")
        seed.link_entities("hasTarget", ind_id, tgt_id, direction="->")

        # Timeline parent_groups carries authoritative measurement_status
        tl_ok = work_cascade_projection(seed, group_by="goal", view="timeline")
        child_row = next(i for i in tl_ok["items"] if i["id"] == child_id)
        pg = next(p for p in child_row["parent_groups"] if p["id"] == goal_id)
        assert pg.get("measurement_status") == "unknown", pg

        # Reader failure MUST omit measurement_status (never fabricate no_target)
        def _boom_why(*args, **kwargs):
            raise RuntimeError("why boom")

        monkeypatch.setattr(sense_making, "assemble_why_blocks", _boom_why)
        res_why_err = work_cascade_projection(seed, group_by="goal")
        g_why_err = next(g for g in res_why_err["groups"] if g["id"] == goal_id)
        assert "measurement_status" not in g_why_err, g_why_err

        monkeypatch.undo()

        def _boom_ind(*args, **kwargs):
            raise RuntimeError("ind boom")

        monkeypatch.setattr(sense_making, "_collect_indicator_surface", _boom_ind)
        res_ind_err = work_cascade_projection(seed, group_by="goal")
        g_ind_err = next(g for g in res_ind_err["groups"] if g["id"] == goal_id)
        assert "measurement_status" not in g_ind_err, g_ind_err
        monkeypatch.undo()
    finally:
        seed.close()

    try:
        for bad in bad_iso_cases:
            r = client.patch(f"/v1/sense-making/entities/{item_id}", json={"validFrom": bad})
            assert r.status_code == 422, f"{bad!r} returned {r.status_code}: {r.text}"
        # BOM alone must also NOT act as a whitespace clear
        assert client.patch(f"/v1/sense-making/entities/{item_id}", json={"validFrom": "\ufeff"}).status_code == 422
    finally:
        _teardown_client()


def test_r3_point_schedule_edits_and_clears_survive_journal_replay(tmp_path, monkeypatch, schedule_ns):
    import json

    from tortoise.projection import fold

    events = tmp_path / "events"
    events.mkdir()
    log_path = events / "events.jsonl"
    db_file = str(tmp_path / "schedule_patch_r3.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.com")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        kwargs["event_log_path"] = str(log_path)
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop)
    monkeypatch.setattr(ha, "_async_audit", _noop)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    org = {
        "org_id": schedule_ns,
        "key_id": "k-17153-r3",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": schedule_ns,
        "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": False,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000002",
        "max_users": 25,
        "max_graphs": 10,
        "max_points": 50000,
        "max_api_keys": 5,
        "max_sessions": None,
        "membership_role": "owner",
    }

    async def _override_org():
        return dict(org)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)

    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        p1 = seed._create_point("statement", "Dated claim", validFrom="2026-01-01", validFromPrecision="day")["id"]
        p2 = seed._create_point("statement", "Cleared start claim", validFrom="2026-02-01")["id"]
    finally:
        seed.close()

    try:
        r_set = client.patch(f"/v1/sense-making/entities/{p1}", json={"layer": "Point", "validTo": "2027-05-05"})
        assert r_set.status_code == 200, r_set.text
    finally:
        _teardown_client()

    # Rebuild isolated projection after setting validTo
    reb1 = TortoiseSDK(db_path=str(tmp_path / "reb1.db"), namespace=f"{schedule_ns}_replay1")
    try:
        reb1._get_proj().rebuild_all(str(events), confirm_destructive=True)
        row1 = reb1._get_proj().g.query(
            "MATCH (n:Point {id:$id}) RETURN n.validFrom, n.validTo, n.validFromPrecision",
            params={"id": p1},
        ).result_set[0]
        assert row1 == ["2026-01-01", "2027-05-05", "day"], row1
    finally:
        reb1.close()

    # Pure reference fold must agree with rebuilt graph
    raw_events = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
    folded1 = fold(raw_events)
    assert folded1[p1]["validFrom"] == "2026-01-01"
    assert folded1[p1]["validTo"] == "2027-05-05"
    assert folded1[p1]["validFromPrecision"] == "day"

    # Re-attach client and explicitly clear validTo on p1 and validFrom on p2
    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)
    try:
        r_clr1 = client.patch(f"/v1/sense-making/entities/{p1}", json={"layer": "Point", "validTo": ""})
        assert r_clr1.status_code == 200, r_clr1.text
        r_clr2 = client.patch(f"/v1/sense-making/entities/{p2}", json={"layer": "Point", "validFrom": ""})
        assert r_clr2.status_code == 200, r_clr2.text
    finally:
        _teardown_client()

    reb2 = TortoiseSDK(db_path=str(tmp_path / "reb2.db"), namespace=f"{schedule_ns}_replay2")
    try:
        reb2._get_proj().rebuild_all(str(events), confirm_destructive=True)
        r1 = reb2._get_proj().g.query(
            "MATCH (n:Point {id:$id}) RETURN n.validFrom, n.validTo, n.validFromPrecision",
            params={"id": p1},
        ).result_set[0]
        r2 = reb2._get_proj().g.query(
            "MATCH (n:Point {id:$id}) RETURN n.validFrom",
            params={"id": p2},
        ).result_set[0]
        assert r1 == ["2026-01-01", None, "day"], r1
        assert r2 == [None], r2
    finally:
        reb2.close()

    raw_events2 = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
    folded2 = fold(raw_events2)
    assert folded2[p1]["validFrom"] == "2026-01-01"
    assert folded2[p1].get("validTo") is None
    assert folded2[p1]["validFromPrecision"] == "day"
    assert folded2[p2].get("validFrom") is None


def test_r3_real_why_block_query_failures_omit_measurement_status(tmp_path, monkeypatch, schedule_ns):
    from tortoise.sense_making import work_cascade_projection

    _client, db_file, _role_box = _setup_client(tmp_path, monkeypatch, schedule_ns)
    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
    try:
        g_with = seed.create_entity("object", "Goal With Target", objectKind="core:goal")["node"]["id"]
        g_without = seed.create_entity("object", "Goal Without Target", objectKind="core:goal")["node"]["id"]
        ind_id = seed.create_entity("object", "Ind R3", objectKind="core:indicator")["node"]["id"]
        tgt_id = seed.create_entity(
            "object", "Tgt R3", objectKind="core:target", comparator="<=", threshold=10.0, dwell=1
        )["node"]["id"]
        seed.link_entities("measuredBy", g_with, ind_id, direction="->")
        seed.link_entities("hasTarget", ind_id, tgt_id, direction="->")

        orig_proj = seed._get_proj()
        orig_ro_query = orig_proj.g.ro_query

        class _FailGraph:
            def __init__(self, predicate):
                self._predicate = predicate

            def ro_query(self, cypher, *args, **kwargs):
                if isinstance(cypher, str) and self._predicate(cypher):
                    raise RuntimeError("injected query boom")
                return orig_ro_query(cypher, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(orig_proj.g, name)

        class _FailProj:
            def __init__(self, predicate):
                self.g = _FailGraph(predicate)

            def __getattr__(self, name):
                return getattr(orig_proj, name)

        # Case A: pinned existence probe fails inside real assemble_why_blocks (swallowed internally)
        monkeypatch.setattr(
            seed,
            "_get_proj",
            lambda: _FailProj(lambda q: "UNWIND $pairs" in q and "judgementState" not in q),
        )
        res_pin = work_cascade_projection(seed, group_by="goal")
        by_pin = {row["id"]: row for row in res_pin["groups"]}
        assert "measurement_status" not in by_pin[g_with], by_pin[g_with]
        assert "measurement_status" not in by_pin[g_without], by_pin[g_without]

        # Case B: assessment query fails inside real assemble_why_blocks (swallowed internally)
        monkeypatch.setattr(
            seed,
            "_get_proj",
            lambda: _FailProj(lambda q: "judgementState" in q),
        )
        res_assess = work_cascade_projection(seed, group_by="goal")
        by_assess = {row["id"]: row for row in res_assess["groups"]}
        assert "measurement_status" not in by_assess[g_with], by_assess[g_with]
        assert "measurement_status" not in by_assess[g_without], by_assess[g_without]
    finally:
        seed.close()
        _teardown_client()


def test_r4_patch_rejects_inverted_point_validity_windows(tmp_path, monkeypatch, schedule_ns):
    client, db_file, _role_box = _setup_client(tmp_path, monkeypatch, schedule_ns)
    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
    try:
        g = seed._get_proj().g
        p_from0 = seed._create_point("statement", "From epoch zero")["id"]
        g.query("MATCH (p:Point {id: $id}) SET p.validFrom = 0", params={"id": p_from0})

        p_to0 = seed._create_point("statement", "To epoch zero")["id"]
        g.query("MATCH (p:Point {id: $id}) SET p.validTo = 0", params={"id": p_to0})

        p_iso_time = seed._create_point(
            "statement", "Afternoon start", validFrom="2027-01-01T13:00:00Z"
        )["id"]
        p_eq = seed._create_point("statement", "Equal day", validFrom="2027-01-01")["id"]

        hy = "hy-r4-win"
        g.query(
            "CREATE (h:Point:Object {id: $id, content: 'Hybrid window', "
            "objectKind: 'pm:card', status: 'live', validFrom: 0})",
            params={"id": hy},
        )

        # Direct SDK _update_entity refuses inverted windows before mutation.
        with pytest.raises(ValueError, match="after validTo"):
            seed._update_entity(p_from0, validTo="1969-12-30")
        with pytest.raises(ValueError, match="after validTo"):
            seed._update_entity(hy, _target_label="Object", validTo="1969-12-30")
    finally:
        seed.close()

    try:
        r1 = client.patch(f"/v1/sense-making/entities/{p_from0}", json={"layer": "Point", "validTo": "1969-12-30"})
        assert r1.status_code == 422, r1.text
        r2 = client.patch(f"/v1/sense-making/entities/{p_to0}", json={"layer": "Point", "validFrom": "1970-01-02"})
        assert r2.status_code == 422, r2.text
        r3 = client.patch(f"/v1/sense-making/entities/{p_iso_time}", json={"layer": "Point", "validTo": "2027-01-01"})
        assert r3.status_code == 422, r3.text
        r4 = client.patch(f"/v1/sense-making/entities/{hy}", json={"layer": "Object", "validTo": "1969-12-30"})
        assert r4.status_code == 422, r4.text
        r_eq = client.patch(f"/v1/sense-making/entities/{p_eq}", json={"layer": "Point", "validTo": "2027-01-01"})
        assert r_eq.status_code == 200, r_eq.text
    finally:
        _teardown_client()

    verify = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
    try:
        vg = verify._get_proj().g
        assert vg.query(
            "MATCH (p:Point {id: $id}) RETURN p.validFrom, p.validTo", params={"id": p_from0}
        ).result_set[0] == [0, None]
        assert vg.query(
            "MATCH (p:Point {id: $id}) RETURN p.validFrom, p.validTo", params={"id": p_to0}
        ).result_set[0] == [None, 0]
        assert vg.query(
            "MATCH (p:Point {id: $id}) RETURN p.validFrom, p.validTo", params={"id": p_iso_time}
        ).result_set[0] == ["2027-01-01T13:00:00Z", None]
        assert vg.query(
            "MATCH (h:Point:Object {id: $id}) RETURN h.validFrom, h.validTo", params={"id": hy}
        ).result_set[0] == [0, None]
        assert vg.query(
            "MATCH (p:Point {id: $id}) RETURN p.validFrom, p.validTo", params={"id": p_eq}
        ).result_set[0] == ["2027-01-01", "2027-01-01"]
    finally:
        verify.close()


def test_r4_sparse_point_added_snapshot_preserves_validity_replay_parity(tmp_path, schedule_ns):
    import json

    from tortoise.consistency import check_consistency
    from tortoise.projection import _replay_write_scope, fold

    events = tmp_path / "events_r4"
    events.mkdir()
    log_path = events / "events.jsonl"
    db_file = str(tmp_path / "sparse_r4.db")
    sdk = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        pid = sdk._create_point("statement", "Initial undated")["id"]
        sdk._update_point(
            pid,
            validFrom="2027-02-01",
            validTo="2027-03-01",
            validFromPrecision="day",
            validToPrecision="day",
        )
        proj = sdk._get_proj()

        def _append_and_apply(ev: dict) -> None:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev) + "\n")
            with _replay_write_scope():
                proj.apply(ev)

        # (1) Sparse non-recreate PointAdded omitting all 4 validity fields
        _append_and_apply({
            "type": "PointAdded",
            "point": {"id": pid, "content": "Sparse restate", "status": "live"},
        })
        raw1 = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
        f1 = fold(raw1)[pid]
        assert (
            f1.get("validFrom"),
            f1.get("validTo"),
            f1.get("validFromPrecision"),
            f1.get("validToPrecision"),
        ) == ("2027-02-01", "2027-03-01", "day", "day"), f1
        c1 = check_consistency(str(log_path), proj)
        assert c1["ok"], c1.get("divergent_points")
        reb1 = TortoiseSDK(db_path=str(tmp_path / "reb_r4_1.db"), namespace=f"{schedule_ns}_replay1")
        try:
            reb1._get_proj().rebuild_all(str(events), confirm_destructive=True)
            row1 = reb1._get_proj().g.query(
                "MATCH (n:Point {id:$id}) RETURN n.validFrom, n.validTo, "
                "n.validFromPrecision, n.validToPrecision",
                params={"id": pid},
            ).result_set[0]
            assert row1 == ["2027-02-01", "2027-03-01", "day", "day"], row1
        finally:
            reb1.close()

        # (2) Partial non-recreate PointAdded restating ONLY validTo
        _append_and_apply({
            "type": "PointAdded",
            "point": {"id": pid, "content": "Partial restate", "status": "live", "validTo": "2027-04-01"},
        })
        raw2 = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
        f2 = fold(raw2)[pid]
        assert (
            f2.get("validFrom"),
            f2.get("validTo"),
            f2.get("validFromPrecision"),
            f2.get("validToPrecision"),
        ) == ("2027-02-01", "2027-04-01", "day", "day"), f2
        c2 = check_consistency(str(log_path), proj)
        assert c2["ok"], c2.get("divergent_points")
        reb2 = TortoiseSDK(db_path=str(tmp_path / "reb_r4_2.db"), namespace=f"{schedule_ns}_replay2")
        try:
            reb2._get_proj().rebuild_all(str(events), confirm_destructive=True)
            row2 = reb2._get_proj().g.query(
                "MATCH (n:Point {id:$id}) RETURN n.validFrom, n.validTo, "
                "n.validFromPrecision, n.validToPrecision",
                params={"id": pid},
            ).result_set[0]
            assert row2 == ["2027-02-01", "2027-04-01", "day", "day"], row2
        finally:
            reb2.close()

        # (3) Delete + recreate sparse PointAdded MUST wipe all 4 validity fields
        _append_and_apply({"type": "EntityMutated", "op": "delete", "label": "Point", "id": pid})
        _append_and_apply({
            "type": "PointAdded",
            "point": {"id": pid, "content": "Recreated bare", "status": "live"},
        })
        raw3 = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
        f3 = fold(raw3)[pid]
        assert (
            f3.get("validFrom"),
            f3.get("validTo"),
            f3.get("validFromPrecision"),
            f3.get("validToPrecision"),
        ) == (None, None, None, None), f3
        c3 = check_consistency(str(log_path), proj)
        assert c3["ok"], c3.get("divergent_points")
        reb3 = TortoiseSDK(db_path=str(tmp_path / "reb_r4_3.db"), namespace=f"{schedule_ns}_replay3")
        try:
            reb3._get_proj().rebuild_all(str(events), confirm_destructive=True)
            row3 = reb3._get_proj().g.query(
                "MATCH (n:Point {id:$id}) RETURN n.validFrom, n.validTo, "
                "n.validFromPrecision, n.validToPrecision",
                params={"id": pid},
            ).result_set[0]
            assert row3 == [None, None, None, None], row3
        finally:
            reb3.close()
    finally:
        sdk.close()


def test_r5_unrelated_point_provenance_does_not_block_event_or_source_update(tmp_path, schedule_ns):
    db_file = str(tmp_path / "r5_event_prov.db")
    sdk = TortoiseSDK(db_path=db_file, namespace=schedule_ns)
    try:
        g = sdk._get_proj().g
        ev = sdk.create_entity("event", "Release milestone", eventKind="milestone")
        ev_id = ev["node"]["eventId"]

        # Ordinary :Point recording provenance via eventId must NOT block Event updates.
        pt_id = sdk._create_point(
            "statement", "Claim citing event", validFrom="2028-01-01"
        )["id"]
        g.query(
            "MATCH (p:Point {id: $pid}) SET p.eventId = $eid",
            params={"pid": pt_id, "eid": ev_id},
        )
        sdk.update_knowledge(ev_id, validTo="2027-01-01")
        ev_row = g.query(
            "MATCH (e:Event {eventId: $eid}) RETURN e.validTo",
            params={"eid": ev_id},
        ).result_set[0]
        pt_row = g.query(
            "MATCH (p:Point {id: $pid}) RETURN p.validFrom, p.validTo",
            params={"pid": pt_id},
        ).result_set[0]
        assert ev_row == ["2027-01-01"], ev_row
        assert pt_row == ["2028-01-01", None], pt_row

        # Hybrid :Point:Event addressed by eventId MUST still refuse inverted windows.
        g.query(
            "CREATE (h:Point:Event {id: 'hy-ev-r5-id', eventId: 'hy-ev-r5', "
            "content: 'Hybrid event', eventKind: 'milestone', status: 'live', "
            "validFrom: '2028-01-01'})"
        )
        with pytest.raises(ValueError, match="after validTo"):
            sdk.update_knowledge("hy-ev-r5", validTo="2027-01-01")
        hy_row = g.query(
            "MATCH (h:Point:Event {eventId: 'hy-ev-r5'}) RETURN h.validFrom, h.validTo"
        ).result_set[0]
        assert hy_row == ["2028-01-01", None], hy_row

        # :Point:Source(url) updates carrying validTo are already refused by the
        # :Source server-managed guard (#3998/D30) before window validation;
        # confirm neither node is mutated and an ordinary Point's `url`
        # provenance does not interfere with unrelated Object updates.
        g.query(
            "CREATE (s:Source {id: 's-key-r5', name: 'PrimarySource', status: 'live'})"
        )
        g.query(
            "CREATE (ps:Point:Source {id: 'p-s-r5', content: 'Preempted hybrid', "
            "url: 's-key-r5', status: 'live', validFrom: '2028-01-01'})"
        )
        with pytest.raises(ValueError, match="server-managed on a :Source"):
            sdk._update_entity("s-key-r5", validTo="2027-01-01")
        assert g.query(
            "MATCH (ps:Point:Source {id: 'p-s-r5'}) RETURN ps.validTo"
        ).result_set[0] == [None]

        g.query(
            "CREATE (ps2:Point:Source {id: 'p-s-only', content: 'URL hybrid only', "
            "url: 's-url-only-r5', status: 'live', validFrom: '2028-01-01'})"
        )
        with pytest.raises(ValueError, match="server-managed on a :Source"):
            sdk._update_entity("s-url-only-r5", validTo="2027-01-01")
        assert g.query(
            "MATCH (ps2:Point:Source {id: 'p-s-only'}) RETURN ps2.validTo"
        ).result_set[0] == [None]

        obj_id = sdk.create_entity("object", "Card sharing url provenance", objectKind="pm:card")["node"]["id"]
        pt_url_id = sdk._create_point("statement", "Claim citing url", validFrom="2028-01-01")["id"]
        g.query(
            "MATCH (p:Point {id: $pid}) SET p.url = $oid",
            params={"pid": pt_url_id, "oid": obj_id},
        )
        sdk.update_knowledge(obj_id, validTo="2027-01-01")
        assert g.query(
            "MATCH (o:Object {id: $oid}) RETURN o.validTo", params={"oid": obj_id}
        ).result_set[0] == ["2027-01-01"]
        assert g.query(
            "MATCH (p:Point {id: $pid}) RETURN p.validFrom, p.validTo", params={"pid": pt_url_id}
        ).result_set[0] == ["2028-01-01", None]
    finally:
        sdk.close()


def test_r5_out_of_range_numeric_bounds_and_precisions_preserve_replay_parity(tmp_path, schedule_ns):
    import json

    from tortoise.consistency import check_consistency
    from tortoise.projection import _replay_write_scope, fold

    events = tmp_path / "events_r5"
    events.mkdir()
    log_path = events / "events.jsonl"
    db_file = str(tmp_path / "r5_numeric.db")
    sdk = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        proj = sdk._get_proj()

        def _append_and_apply(ev: dict) -> None:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev) + "\n")
            with _replay_write_scope():
                proj.apply(ev)

        def _read_all(graph, pid: str):
            return graph.query(
                "MATCH (n:Point {id:$id}) RETURN n.validFrom, n.validTo, "
                "n.validFromPrecision, n.validToPrecision",
                params={"id": pid},
            ).result_set[0]

        # (1) Existing valid start/precision + same-ID PointAdded with 2**70 bounds/precisions
        pid1 = sdk._create_point("statement", "Undated base")["id"]
        sdk._update_point(pid1, validFrom="2027-01-01", validFromPrecision="day")
        _append_and_apply({
            "type": "PointAdded",
            "point": {
                "id": pid1,
                "content": "Oversized restate",
                "status": "live",
                "validFrom": 2**70,
                "validTo": 2**70,
                "validFromPrecision": 2**70,
                "validToPrecision": 2**70,
            },
        })
        assert _read_all(proj.g, pid1) == ["2027-01-01", None, "day", None]
        raw1 = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
        f1 = fold(raw1)[pid1]
        assert (
            f1.get("validFrom"),
            f1.get("validTo"),
            f1.get("validFromPrecision"),
            f1.get("validToPrecision"),
        ) == ("2027-01-01", None, "day", None), f1
        c1 = check_consistency(str(log_path), proj)
        assert c1["ok"], c1.get("divergent_points")

        # (2) Fresh PointAdded with oversized ints, NUL bound, and list precision
        pid2 = "pt-r5-fresh-bad"
        _append_and_apply({
            "type": "PointAdded",
            "point": {
                "id": pid2,
                "content": "Fresh malformed",
                "status": "live",
                "validFrom": 2**70,
                "validTo": "a\x00b",
                "validFromPrecision": 2**70,
                "validToPrecision": ["day"],
            },
        })
        assert _read_all(proj.g, pid2) == [None, None, None, None]
        raw2 = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
        f2 = fold(raw2)[pid2]
        assert (
            f2.get("validFrom"),
            f2.get("validTo"),
            f2.get("validFromPrecision"),
            f2.get("validToPrecision"),
        ) == (None, None, None, None), f2
        c2 = check_consistency(str(log_path), proj)
        assert c2["ok"], c2.get("divergent_points")

        # (3) PointRevised with oversized validFromPrecision drops cleanly
        pid3 = sdk._create_point("statement", "Revise bad precision")["id"]
        _append_and_apply({
            "type": "PointRevised",
            "id": pid3,
            "validFromPrecision": 2**70,
        })
        assert _read_all(proj.g, pid3) == [None, None, None, None]
        raw3 = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
        f3 = fold(raw3)[pid3]
        assert f3.get("validFromPrecision") is None, f3
        c3 = check_consistency(str(log_path), proj)
        assert c3["ok"], c3.get("divergent_points")

        # Full rebuild agrees on all three points and passes check_consistency
        reb = TortoiseSDK(db_path=str(tmp_path / "reb_r5.db"), namespace=f"{schedule_ns}_replay")
        try:
            reb._get_proj().rebuild_all(str(events), confirm_destructive=True)
            assert _read_all(reb._get_proj().g, pid1) == ["2027-01-01", None, "day", None]
            assert _read_all(reb._get_proj().g, pid2) == [None, None, None, None]
            assert _read_all(reb._get_proj().g, pid3) == [None, None, None, None]
            cr = check_consistency(str(log_path), reb._get_proj())
            assert cr["ok"], cr.get("divergent_points")
        finally:
            reb.close()
    finally:
        sdk.close()


def test_r6_unprojected_journal_writes_enforced_by_patch_and_sdk_validity_guards(
    tmp_path, monkeypatch, schedule_ns
):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.consistency import check_consistency

    events = tmp_path / "events_r6"
    events.mkdir()
    log_path = events / "events.jsonl"
    db_file = str(tmp_path / "schedule_patch_r6.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.com")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        kwargs["event_log_path"] = str(log_path)
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop)
    monkeypatch.setattr(ha, "_async_audit", _noop)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    org = {
        "org_id": schedule_ns,
        "key_id": "k-17153-r6",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": schedule_ns,
        "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": False,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000003",
        "max_users": 25,
        "max_graphs": 10,
        "max_points": 50000,
        "max_api_keys": 5,
        "max_sessions": None,
        "membership_role": "owner",
    }

    async def _override_org():
        return dict(org)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)
    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")

    def _journal_line_count() -> int:
        return len([ln for ln in log_path.read_text().splitlines() if ln.strip()])

    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        g = seed._get_proj().g
        # (1) Codex R6 exact repro: unprojected Point start bound blocks inverted PATCH & SDK write
        p1 = seed._create_point("statement", "Undated R6 window")["id"]
        with cache_fold_denial_scope(denial):
            seed.update_knowledge(p1, validFrom="2028-01-01")
        assert g.query(
            "MATCH (n:Point {id:$id}) RETURN n.validFrom", params={"id": p1}
        ).result_set[0] == [None]

        # (2) Unprojected validToPrecision='unknown' blocks setting validTo
        p2 = seed._create_point("statement", "Undated R6 precision")["id"]
        with cache_fold_denial_scope(denial):
            seed.update_knowledge(p2, validToPrecision="unknown")

        # (3) Unprojected clear supersedes stale FalkorDB validFrom (allows PATCH validTo)
        p3 = seed._create_point("statement", "Cleared R6 start", validFrom="2028-01-01")["id"]
        with cache_fold_denial_scope(denial):
            seed.update_knowledge(p3, validFrom=None)
        assert g.query(
            "MATCH (n:Point {id:$id}) RETURN n.validFrom", params={"id": p3}
        ).result_set[0] == ["2028-01-01"]

        # (4) Unprojected Object start bound blocks inverted PATCH
        o1 = seed.create_entity("object", "Undated R6 card", objectKind="pm:card")["node"]["id"]
        with cache_fold_denial_scope(denial):
            seed.update_knowledge(o1, validFrom="2028-01-01")

        # Direct SDK refusal on p1 must also leave journal untouched
        lines_before_sdk = _journal_line_count()
        with pytest.raises(ValueError, match="after validTo"):
            seed.update_knowledge(p1, validTo="2027-01-01")
        assert _journal_line_count() == lines_before_sdk
    finally:
        seed.close()

    try:
        lines_before = _journal_line_count()
        r_p1 = client.patch(
            f"/v1/sense-making/entities/{p1}",
            json={"layer": "Point", "validTo": "2027-01-01"},
        )
        assert r_p1.status_code == 422, r_p1.text
        assert _journal_line_count() == lines_before

        r_p2 = client.patch(
            f"/v1/sense-making/entities/{p2}",
            json={"layer": "Point", "validTo": "2027-01-01"},
        )
        assert r_p2.status_code == 422, r_p2.text
        assert _journal_line_count() == lines_before

        r_o1 = client.patch(
            f"/v1/sense-making/entities/{o1}",
            json={"layer": "Object", "validTo": "2027-01-01"},
        )
        assert r_o1.status_code == 422, r_o1.text
        assert _journal_line_count() == lines_before

        r_p3 = client.patch(
            f"/v1/sense-making/entities/{p3}",
            json={"layer": "Point", "validTo": "2027-01-01"},
        )
        assert r_p3.status_code == 200, r_p3.text
    finally:
        _teardown_client()

    reb = TortoiseSDK(db_path=str(tmp_path / "reb_r6.db"), namespace=f"{schedule_ns}_replay")
    try:
        reb._get_proj().rebuild_all(str(events), confirm_destructive=True)
        rg = reb._get_proj().g
        assert rg.query(
            "MATCH (n:Point {id:$id}) RETURN n.validFrom, n.validTo", params={"id": p1}
        ).result_set[0] == ["2028-01-01", None]
        assert rg.query(
            "MATCH (n:Point {id:$id}) RETURN n.validTo, n.validToPrecision", params={"id": p2}
        ).result_set[0] == [None, "unknown"]
        assert rg.query(
            "MATCH (n:Point {id:$id}) RETURN n.validFrom, n.validTo", params={"id": p3}
        ).result_set[0] == [None, "2027-01-01"]
        assert rg.query(
            "MATCH (n:Object {id:$id}) RETURN n.validFrom, n.validTo", params={"id": o1}
        ).result_set[0] == ["2028-01-01", None]
        cc = check_consistency(str(log_path), reb._get_proj())
        assert cc["ok"], cc.get("divergent_points")
    finally:
        reb.close()


def _setup_journaled_patch_client(tmp_path, monkeypatch, schedule_ns, name: str):
    events = tmp_path / f"events_{name}"
    events.mkdir()
    log_path = events / "events.jsonl"
    db_file = str(tmp_path / f"{name}.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.com")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        kwargs["event_log_path"] = str(log_path)
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop)
    monkeypatch.setattr(ha, "_async_audit", _noop)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    org = {
        "org_id": schedule_ns,
        "key_id": f"k-{name}",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": schedule_ns,
        "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": False,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000004",
        "max_users": 25,
        "max_graphs": 10,
        "max_points": 50000,
        "max_api_keys": 5,
        "max_sessions": None,
        "membership_role": "owner",
    }

    async def _override_org():
        return dict(org)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    return TestClient(app), db_file, events, log_path


def test_r7_failed_patch_rollback_preserves_unprojected_schedule_on_point_object_and_event(
    tmp_path, monkeypatch, schedule_ns
):
    from tortoise import sense_making_routes as smr
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.consistency import check_consistency

    client, db_file, events, log_path = _setup_journaled_patch_client(
        tmp_path, monkeypatch, schedule_ns, "r7_rollback"
    )
    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")

    def _journal_count() -> int:
        return len([ln for ln in log_path.read_text().splitlines() if ln.strip()])

    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        pt_id = seed._create_point("statement", "R7 rollback point")["id"]
        obj_id = seed.create_entity("object", "R7 rollback card", objectKind="pm:card")["node"]["id"]
        ev_id = seed.create_entity("event", "R7 rollback event", eventKind="milestone")["node"]["eventId"]
        pt_clr_id = seed._create_point(
            "statement", "R7 rollback cleared", validFrom="2028-01-01"
        )["id"]

        with cache_fold_denial_scope(denial):
            seed.update_knowledge(pt_id, validFrom="2028-01-01")
            seed.update_knowledge(obj_id, validFrom="2028-01-01")
            seed.update_knowledge(ev_id, startedAt="2028-01-01")
            seed.update_knowledge(pt_clr_id, validFrom=None)
    finally:
        seed.close()

    # Refused write before landing must NOT trigger compensating rollback.
    orig_ue = TortoiseSDK._update_entity
    rollback_calls: list[dict] = []

    def _boom_before_write(self, *args, **kwargs):
        if kwargs.get("validTo") == "2029-01-01" and args and args[0] == pt_id:
            raise RuntimeError("pre-write boom")
        rollback_calls.append({"args": args, "kwargs": kwargs})
        return orig_ue(self, *args, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_update_entity", _boom_before_write)
    try:
        lines_before_refuse = _journal_count()
        r_pre = client.patch(
            f"/v1/sense-making/entities/{pt_id}",
            json={"layer": "Point", "validTo": "2029-01-01"},
        )
        assert r_pre.status_code == 500, r_pre.text
        assert rollback_calls == []
        assert _journal_count() == lines_before_refuse
    finally:
        monkeypatch.setattr(TortoiseSDK, "_update_entity", orig_ue)

    # Inject history-read failure after patch lands on Point, Object, Event, and cleared Point.
    def _boom_hist(*_a, **_kw):
        raise RuntimeError("history boom")

    monkeypatch.setattr(smr, "entity_history_and_sources", _boom_hist)
    try:
        for eid, layer in (
            (pt_id, "Point"),
            (obj_id, "Object"),
            (ev_id, "Event"),
            (pt_clr_id, "Point"),
        ):
            r = client.patch(
                f"/v1/sense-making/entities/{eid}",
                json={"layer": layer, "validFrom": "2029-01-01"},
            )
            assert r.status_code == 500, f"{layer}: {r.status_code} {r.text}"
    finally:
        _teardown_client()

    reb = TortoiseSDK(db_path=str(tmp_path / "reb_r7_rb.db"), namespace=f"{schedule_ns}_replay")
    try:
        reb._get_proj().rebuild_all(str(events), confirm_destructive=True)
        rg = reb._get_proj().g
        assert rg.query(
            "MATCH (n:Point {id:$id}) RETURN n.validFrom", params={"id": pt_id}
        ).result_set[0] == ["2028-01-01"]
        assert rg.query(
            "MATCH (n:Object {id:$id}) RETURN n.validFrom", params={"id": obj_id}
        ).result_set[0] == ["2028-01-01"]
        assert rg.query(
            "MATCH (n:Event {eventId:$id}) RETURN n.startedAt", params={"id": ev_id}
        ).result_set[0] == ["2028-01-01"]
        assert rg.query(
            "MATCH (n:Point {id:$id}) RETURN n.validFrom", params={"id": pt_clr_id}
        ).result_set[0] == [None]
        cc = check_consistency(str(log_path), reb._get_proj())
        assert cc["ok"], cc.get("divergent_points")
    finally:
        reb.close()


def test_r7_untargeted_hybrid_updates_enforce_pending_bounds_and_isolate_same_id_nodes(
    tmp_path, monkeypatch, schedule_ns
):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.consistency import check_consistency

    client, db_file, events, log_path = _setup_journaled_patch_client(
        tmp_path, monkeypatch, schedule_ns, "r7_hybrid_untargeted"
    )
    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")

    def _journal_count() -> int:
        return len([ln for ln in log_path.read_text().splitlines() if ln.strip()])

    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        g = seed._get_proj().g
        hy = seed.create_entity("object", "R7 Obj-backed Hybrid", objectKind="pm:card")["node"]["id"]
        g.query("MATCH (n:Object {id:$id}) SET n:Point, n.content = 'Hybrid'", params={"id": hy})

        # Separate same-ID :Point and :Object nodes must stay isolated.
        iso_id = "iso-r7-same-id"
        g.query("CREATE (p:Point {id:$id, content: 'Isolated Point', status: 'live'})", params={"id": iso_id})
        g.query("CREATE (o:Object {id:$id, name: 'Isolated Object', objectKind: 'pm:card', status: 'live'})", params={"id": iso_id})
        # Journal both creation records cleanly so replay sees both distinct labels.
        import json as _json

        from tortoise.projection import _replay_write_scope

        with _replay_write_scope():
            for ev in (
                {"type": "PointAdded", "point": {"id": iso_id, "content": "Isolated Point", "status": "live"}},
                {"type": "ObjectRegistered", "id": iso_id, "name": "Isolated Object", "objectKind": "pm:card", "status": "live"},
            ):
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(_json.dumps(ev) + "\n")

        with cache_fold_denial_scope(denial):
            seed._update_entity(hy, _target_label="Object", validFrom="2028-01-01")
            seed._update_entity(iso_id, _target_label="Object", validFrom="2028-01-01")

        # Untargeted public SDK call on Object-backed hybrid MUST refuse inverted end.
        lines_before = _journal_count()
        with pytest.raises(ValueError, match="after validTo"):
            seed.update_knowledge(hy, validTo="2027-01-01")
        assert _journal_count() == lines_before
    finally:
        seed.close()

    try:
        # HTTP PATCH without layer refuses inverted end (zero new journal entries).
        lines_before = _journal_count()
        r_bad = client.patch(
            f"/v1/sense-making/entities/{hy}",
            json={"validTo": "2027-01-01"},
        )
        assert r_bad.status_code == 422, r_bad.text
        assert _journal_count() == lines_before

        # HTTP PATCH without layer accepts valid end and routes to durable Object layer.
        r_ok = client.patch(
            f"/v1/sense-making/entities/{hy}",
            json={"validTo": "2029-01-01"},
        )
        assert r_ok.status_code == 200, r_ok.text

        # Separate same-ID :Point is NOT blocked by separate :Object's pending validFrom.
        r_iso = client.patch(
            f"/v1/sense-making/entities/{iso_id}",
            json={"layer": "Point", "validTo": "2027-01-01"},
        )
        assert r_iso.status_code == 200, r_iso.text
    finally:
        _teardown_client()

    reb = TortoiseSDK(db_path=str(tmp_path / "reb_r7_hu.db"), namespace=f"{schedule_ns}_replay")
    try:
        reb._get_proj().rebuild_all(str(events), confirm_destructive=True)
        rg = reb._get_proj().g
        assert rg.query(
            "MATCH (n:Object {id:$id}) RETURN n.validFrom, n.validTo", params={"id": hy}
        ).result_set[0] == ["2028-01-01", "2029-01-01"]
        assert rg.query(
            "MATCH (p:Point {id:$id}) RETURN p.validTo", params={"id": iso_id}
        ).result_set[0] == ["2027-01-01"]
        assert rg.query(
            "MATCH (o:Object {id:$id}) RETURN o.validFrom, o.validTo", params={"id": iso_id}
        ).result_set[0] == ["2028-01-01", None]
        cc = check_consistency(str(log_path), reb._get_proj())
        assert cc["ok"], cc.get("divergent_points")
    finally:
        reb.close()


def test_r7_point_backed_hybrid_object_layer_patch_replays_without_state_op_miss(
    tmp_path, monkeypatch, schedule_ns
):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.consistency import check_consistency

    client, db_file, events, log_path = _setup_journaled_patch_client(
        tmp_path, monkeypatch, schedule_ns, "r7_hybrid_pt_backed"
    )
    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")

    def _journal_count() -> int:
        return len([ln for ln in log_path.read_text().splitlines() if ln.strip()])

    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        g = seed._get_proj().g
        hy = seed._create_point("statement", "R7 Pt-backed Hybrid")["id"]
        g.query("MATCH (n:Point {id:$id}) SET n:Object, n.objectKind = 'pm:card'", params={"id": hy})

        with cache_fold_denial_scope(denial):
            seed.update_knowledge(hy, validFrom="2028-01-01")

        # Direct targeted Object write on Point-backed hybrid refuses before mutation.
        lines_before_sdk = _journal_count()
        with pytest.raises(ValueError, match="cannot replay under Object"):
            seed._update_entity(hy, _target_label="Object", validTo="2029-01-01")
        assert _journal_count() == lines_before_sdk
    finally:
        seed.close()

    try:
        # Temporal Object-layer PATCH routes to durable Point layer and replays cleanly.
        r_ok = client.patch(
            f"/v1/sense-making/entities/{hy}",
            json={"layer": "Object", "validTo": "2029-01-01"},
        )
        assert r_ok.status_code == 200, r_ok.text

        # Non-Point-replayable Object-layer PATCH refuses with 422 and zero new entries.
        lines_before_422 = _journal_count()
        r_bad = client.patch(
            f"/v1/sense-making/entities/{hy}",
            json={"layer": "Object", "description": "not-point-replayable"},
        )
        assert r_bad.status_code == 422, r_bad.text
        assert _journal_count() == lines_before_422
    finally:
        _teardown_client()

    reb = TortoiseSDK(db_path=str(tmp_path / "reb_r7_pb.db"), namespace=f"{schedule_ns}_replay")
    try:
        reb._get_proj().rebuild_all(str(events), confirm_destructive=True)
        rg = reb._get_proj().g
        assert rg.query(
            "MATCH (n:Point {id:$id}) RETURN n.validFrom, n.validTo", params={"id": hy}
        ).result_set[0] == ["2028-01-01", "2029-01-01"]
        cc = check_consistency(str(log_path), reb._get_proj())
        assert cc["ok"], cc.get("divergent_points")
    finally:
        reb.close()


def test_r8_hybrid_durable_mapping_replayability_and_symmetric_point_guard(
    tmp_path, monkeypatch, schedule_ns
):
    from tortoise.consistency import check_consistency

    client, db_file, events, log_path = _setup_journaled_patch_client(
        tmp_path, monkeypatch, schedule_ns, "r8_hybrid_replay"
    )

    def _journal_count() -> int:
        return len([ln for ln in log_path.read_text().splitlines() if ln.strip()])

    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        g = seed._get_proj().g
        # (1) Point-backed :Point:Event hybrid
        pe_id = seed._create_point("statement", "R8 Point Event Hybrid")["id"]
        g.query(
            "MATCH (n:Point {id:$id}) SET n:Event, n.eventId = $eid, n.eventKind = 'milestone'",
            params={"id": pe_id, "eid": f"ev-{pe_id}"},
        )
        # (2) Point-backed :Point:Object hybrid
        po_id = seed._create_point("statement", "R8 Point Object Hybrid")["id"]
        g.query(
            "MATCH (n:Point {id:$id}) SET n:Object, n.objectKind = 'pm:card'",
            params={"id": po_id},
        )
        # (3) Object-backed :Point:Object hybrid
        op_id = seed.create_entity("object", "R8 Object Point Hybrid", objectKind="pm:card")["node"]["id"]
        g.query(
            "MATCH (n:Object {id:$id}) SET n:Point, n.content = 'ObjPt'",
            params={"id": op_id},
        )

        # Direct targeted Point write on Object-backed hybrid MUST refuse before mutation.
        lines_before_sdk = _journal_count()
        with pytest.raises(ValueError, match="cannot replay under Point"):
            seed._update_entity(op_id, _target_label="Point", validTo="2029-01-01")
        assert _journal_count() == lines_before_sdk
        assert g.query(
            "MATCH (n:Object {id:$id}) RETURN n.validTo", params={"id": op_id}
        ).result_set[0] == [None]
    finally:
        seed.close()

    try:
        # (1) Point-backed :Point:Event temporal PATCH fails closed under Option A (graph-only Event label).
        lines_before_pe = _journal_count()
        r_pe = client.patch(
            f"/v1/sense-making/entities/{pe_id}",
            json={"validTo": "2029-01-01"},
        )
        assert r_pe.status_code == 422, r_pe.text
        assert _journal_count() == lines_before_pe

        # (2) Point-backed :Point:Object rejects non-Point-replayable description in all forms.
        lines_before_po = _journal_count()
        for payload in (
            {"description": "new desc"},
            {"layer": "Point", "description": "new desc"},
            {"description": "new desc", "validTo": "2029-01-01"},
        ):
            r_po = client.patch(f"/v1/sense-making/entities/{po_id}", json=payload)
            assert r_po.status_code == 422, f"{payload}: {r_po.status_code} {r_po.text}"
            assert _journal_count() == lines_before_po

        # (3) Object-backed :Point:Object with layer='Point' routes to durable Object and replays.
        r_op = client.patch(
            f"/v1/sense-making/entities/{op_id}",
            json={"layer": "Point", "validTo": "2029-01-01"},
        )
        assert r_op.status_code == 200, r_op.text
    finally:
        _teardown_client()

    reb = TortoiseSDK(db_path=str(tmp_path / "reb_r8.db"), namespace=f"{schedule_ns}_replay")
    try:
        reb._get_proj().rebuild_all(str(events), confirm_destructive=True)
        rg = reb._get_proj().g
        assert rg.query(
            "MATCH (n:Point {id:$id}) RETURN n.validTo", params={"id": pe_id}
        ).result_set[0] == [None]
        assert rg.query(
            "MATCH (n:Point {id:$id}) RETURN n.description, n.validTo", params={"id": po_id}
        ).result_set[0] == [None, None]
        assert rg.query(
            "MATCH (n:Object {id:$id}) RETURN n.validTo", params={"id": op_id}
        ).result_set[0] == ["2029-01-01"]
        cc = check_consistency(str(log_path), reb._get_proj())
        assert cc["ok"], cc.get("divergent_points")
    finally:
        reb.close()


def test_r9_exact_durable_pairs_object_event_timeline_and_eventid_only_hybrid(
    tmp_path, monkeypatch, schedule_ns
):
    from tortoise.consistency import check_consistency
    from tortoise.sense_making import work_cascade_projection

    client, db_file, events, log_path = _setup_journaled_patch_client(
        tmp_path, monkeypatch, schedule_ns, "r9_exact_pairs"
    )

    def _journal_count() -> int:
        return len([ln for ln in log_path.read_text().splitlines() if ln.strip()])

    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        g = seed._get_proj().g
        # (1) R9 P2-1: durable Point P referencing separate durable Event E
        p_id = seed._create_point("statement", "R9 Point P")["id"]
        e_id = seed.create_entity("event", "R9 Separate Event E", eventKind="milestone")["node"]["eventId"]
        g.query(
            "MATCH (n:Point {id:$pid}) SET n:Event, n.eventId = $eid, n.eventKind = 'milestone'",
            params={"pid": p_id, "eid": e_id},
        )
        # Direct targeted Event write on P MUST refuse (unrelated Event E must not authorize it).
        lines_before_sdk = _journal_count()
        with pytest.raises(ValueError, match="cannot replay under Event"):
            seed._update_entity(p_id, _target_label="Event", validTo="2030-01-01")
        assert _journal_count() == lines_before_sdk

        # Separate Point-backed :Point:Event carrying endedAt refuses untargeted PATCH validTo.
        pe_end_id = seed._create_point("statement", "R9 PtEvt with endedAt")["id"]
        g.query(
            "MATCH (n:Point {id:$pid}) SET n:Event, n.eventId = $eid, n.endedAt = '2028-01-01'",
            params={"pid": pe_end_id, "eid": f"ev-{pe_end_id}"},
        )

        # (2) R9 P2-2: Object-backed :Object:Event carrying endedAt="2028-01-01"
        o_id = seed.create_entity("object", "R9 ObjEvt Card", objectKind="pm:card")["node"]["id"]
        g.query(
            "MATCH (n:Object {id:$oid}) SET n:Event, n.eventId = $eid, n.endedAt = '2028-01-01'",
            params={"oid": o_id, "eid": f"ev-{o_id}"},
        )
        tl0 = work_cascade_projection(seed, view="timeline")
        item0 = next(it for it in tl0["items"] if it["id"] == o_id)
        assert item0["schedule"]["valid_to"] == "2028-01-01", item0

        # (3) R9 P2-3: Event-backed :Point:Event with ONLY eventId and NO id
        e2_id = seed.create_entity("event", "R9 EventIdOnly Hybrid", eventKind="milestone")["node"]["eventId"]
        g.query(
            "MATCH (n:Event {eventId:$eid}) REMOVE n.id SET n:Point, n.content = 'EvOnlyPt'",
            params={"eid": e2_id},
        )
    finally:
        seed.close()

    try:
        # (1a) HTTP PATCH P with layer=Event refuses temporal edit on graph-only :Event co-label,
        # while non-temporal content edit still routes to durable Point (PointRevised, never EntityMutated(Event, P)).
        lines_before_p = _journal_count()
        r_p_temp = client.patch(
            f"/v1/sense-making/entities/{p_id}",
            json={"layer": "Event", "validTo": "2030-01-01"},
        )
        assert r_p_temp.status_code == 422, r_p_temp.text
        assert _journal_count() == lines_before_p
        r_p = client.patch(
            f"/v1/sense-making/entities/{p_id}",
            json={"layer": "Event", "content": "R9 Point P Renamed"},
        )
        assert r_p.status_code == 200, r_p.text

        # (1b) Point-backed :Point:Event with endedAt fails closed with 422.
        lines_before_pe = _journal_count()
        r_pe = client.patch(
            f"/v1/sense-making/entities/{pe_end_id}",
            json={"validTo": "2029-01-01"},
        )
        assert r_pe.status_code == 422, r_pe.text
        assert _journal_count() == lines_before_pe

        # (2) Object-backed :Object:Event refuses temporal set/clear with 422 (zero journal writes),
        # while non-temporal description edit succeeds and replays cleanly.
        lines_before_o = _journal_count()
        for o_payload in ({"validTo": "2029-01-01"}, {"validTo": None}):
            r_o_bad = client.patch(
                f"/v1/sense-making/entities/{o_id}",
                json=o_payload,
            )
            assert r_o_bad.status_code == 422, f"{o_payload}: {r_o_bad.status_code} {r_o_bad.text}"
            assert _journal_count() == lines_before_o
        r_o_desc = client.patch(
            f"/v1/sense-making/entities/{o_id}",
            json={"description": "R9 ObjEvt Desc"},
        )
        assert r_o_desc.status_code == 200, r_o_desc.text

        # (3) Event-backed :Point:Event with ONLY eventId succeeds on untargeted PATCH.
        r_e2 = client.patch(
            f"/v1/sense-making/entities/{e2_id}",
            json={"validTo": "2029-01-01"},
        )
        assert r_e2.status_code == 200, r_e2.text
    finally:
        _teardown_client()

    reb = TortoiseSDK(db_path=str(tmp_path / "reb_r9.db"), namespace=f"{schedule_ns}_replay")
    try:
        reb._get_proj().rebuild_all(str(events), confirm_destructive=True)
        rg = reb._get_proj().g
        assert rg.query(
            "MATCH (n:Point {id:$pid}) RETURN n.content, n.validTo", params={"pid": p_id}
        ).result_set[0] == ["R9 Point P Renamed", None]
        assert rg.query(
            "MATCH (n:Object {id:$oid}) RETURN n.description, n.endedAt", params={"oid": o_id}
        ).result_set[0] == ["R9 ObjEvt Desc", None]
        e2_props, e2_labels = rg.query(
            "MATCH (n:Event {eventId:$eid}) RETURN properties(n), labels(n)",
            params={"eid": e2_id},
        ).result_set[0]
        assert e2_props["endedAt"] == "2029-01-01"
        from tortoise.sense_making import _build_work_schedule

        e2_sched = _build_work_schedule(e2_props, e2_labels)
        assert e2_sched["valid_to"] == "2029-01-01", e2_sched
        cc = check_consistency(str(log_path), reb._get_proj())
        assert cc["ok"], cc.get("divergent_points")
    finally:
        reb.close()


def test_r10_sota_fail_closed_hybrid_schedule_and_empty_durable_pairs(
    tmp_path, monkeypatch, schedule_ns
):
    from tortoise.consistency import check_consistency
    from tortoise.sense_making import work_cascade_projection

    # --- (A) Journaled store: R10 P2-1, P2-2 (both directions + Event-backed), P2-3 ---
    client, db_file, events, log_path = _setup_journaled_patch_client(
        tmp_path, monkeypatch, schedule_ns, "r10_sota_journaled"
    )

    def _journal_count() -> int:
        return len([ln for ln in log_path.read_text().splitlines() if ln.strip()])

    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        g = seed._get_proj().g
        # P2-1: Object-backed :Object:Event with endedAt="2028-01-01"
        o_id = seed.create_entity("object", "R10 ObjEvt", objectKind="pm:card")["node"]["id"]
        g.query(
            "MATCH (n:Object {id:$oid}) SET n:Event, n.eventId = $eid, n.endedAt = '2028-01-01'",
            params={"oid": o_id, "eid": f"ev-{o_id}"},
        )
        # P2-2 journaled (both directions): Point-backed :Point:Event with startedAt / endedAt
        pe_start_id = seed._create_point("statement", "R10 PtEvt startedAt")["id"]
        g.query(
            "MATCH (n:Point {id:$pid}) SET n:Event, n.eventId = $eid, n.startedAt = '2031-01-01'",
            params={"pid": pe_start_id, "eid": f"ev-{pe_start_id}"},
        )
        pe_end_id = seed._create_point("statement", "R10 PtEvt endedAt")["id"]
        g.query(
            "MATCH (n:Point {id:$pid}) SET n:Event, n.eventId = $eid, n.endedAt = '2028-01-01'",
            params={"pid": pe_end_id, "eid": f"ev-{pe_end_id}"},
        )
        # P2-2 Event-backed :Point:Event carrying graph-only validFrom="2031-01-01"
        ev_backed_id = seed.create_entity(
            "event", "R10 EvBacked Hybrid", eventKind="milestone"
        )["node"]["eventId"]
        g.query(
            "MATCH (n:Event {eventId:$eid}) SET n:Point, n.content = 'EvBackedPt', "
            "n.validFrom = '2031-01-01'",
            params={"eid": ev_backed_id},
        )
        # P2-3: Durable Event E given graph-only :Point and graph-only id="graph-alias"
        e_alias_id = seed.create_entity(
            "event", "R10 Alias Hybrid", eventKind="milestone"
        )["node"]["eventId"]
        g.query(
            "MATCH (n:Event {eventId:$eid}) SET n:Point, n.id = 'graph-alias', "
            "n.content = 'AliasPt'",
            params={"eid": e_alias_id},
        )
    finally:
        seed.close()

    try:
        # P2-1: set & clear refused with 422, zero journal writes
        lines_before = _journal_count()
        for payload in ({"validTo": "2029-01-01"}, {"validTo": None}):
            r = client.patch(f"/v1/sense-making/entities/{o_id}", json=payload)
            assert r.status_code == 422, f"P2-1 {payload}: {r.status_code} {r.text}"
            assert _journal_count() == lines_before

        # P2-2 journaled: both directions refused with 422, zero journal writes
        r_s = client.patch(
            f"/v1/sense-making/entities/{pe_start_id}",
            json={"validTo": "2029-01-01"},
        )
        assert r_s.status_code == 422, r_s.text
        r_e = client.patch(
            f"/v1/sense-making/entities/{pe_end_id}",
            json={"validFrom": "2030-01-01"},
        )
        assert r_e.status_code == 422, r_e.text
        # P2-2 Event-backed graph-only validFrom='2031-01-01' vs PATCH validTo='2029-01-01'
        r_ev = client.patch(
            f"/v1/sense-making/entities/{ev_backed_id}",
            json={"validTo": "2029-01-01"},
        )
        assert r_ev.status_code == 422, r_ev.text
        assert _journal_count() == lines_before

        # P2-3: targeted & untargeted HTTP PATCH refused by resolver with 422 before SDK mutation
        orig_ue = TortoiseSDK._update_entity
        sdk_calls = 0

        def _spy_ue(self, *args, **kwargs):
            nonlocal sdk_calls
            sdk_calls += 1
            return orig_ue(self, *args, **kwargs)

        monkeypatch.setattr(TortoiseSDK, "_update_entity", _spy_ue)
        try:
            for payload in (
                {"layer": "Event", "validTo": "2030-01-01"},
                {"validTo": "2030-01-01"},
            ):
                r_al = client.patch(
                    f"/v1/sense-making/entities/{e_alias_id}",
                    json=payload,
                )
                assert r_al.status_code == 422, f"P2-3 {payload}: {r_al.status_code} {r_al.text}"
                assert "no matching durable record" in r_al.json()["detail"], r_al.text
                assert sdk_calls == 0
                assert _journal_count() == lines_before
        finally:
            monkeypatch.setattr(TortoiseSDK, "_update_entity", orig_ue)
    finally:
        _teardown_client()

    # P2-3: direct SDK _update_entity refuses empty durable pairs with ValueError, zero writes
    sdk_chk = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        lines_before_sdk = _journal_count()
        with pytest.raises(ValueError, match="cannot replay under Event"):
            sdk_chk._update_entity(e_alias_id, _target_label="Event", endedAt="2030-01-01")
        assert _journal_count() == lines_before_sdk
    finally:
        sdk_chk.close()

    # Rebuild succeeds cleanly with zero NonFoldedEventsError and zero divergence
    reb = TortoiseSDK(db_path=str(tmp_path / "reb_r10.db"), namespace=f"{schedule_ns}_replay")
    try:
        reb._get_proj().rebuild_all(str(events), confirm_destructive=True)
        tl_reb = work_cascade_projection(reb, view="timeline")
        all_items = list(tl_reb.get("items") or []) + list(
            (tl_reb.get("unscheduled") or {}).get("items") or []
        )
        o_item = next(it for it in all_items if it["id"] == o_id)
        assert o_item["schedule"]["valid_to"] is None, o_item
        cc = check_consistency(str(log_path), reb._get_proj())
        assert cc["ok"], cc.get("divergent_points")
    finally:
        reb.close()


def test_r10_unjournaled_hybrid_enforces_live_event_precedence(tmp_path, monkeypatch, schedule_ns):
    unj_client, unj_db, _role_box = _setup_client(tmp_path / "unj", monkeypatch, schedule_ns)
    unj_seed = TortoiseSDK(db_path=unj_db, namespace=schedule_ns)
    try:
        assert not unj_seed._hybrid_has_durable_store()
        ug = unj_seed._get_proj().g
        ug.query(
            "CREATE (:Point:Event {id: 'u-start', eventId: 'u-start-ev', "
            "content: 'UnjStart', status: 'live', startedAt: '2031-01-01'})"
        )
        ug.query(
            "CREATE (:Point:Event {id: 'u-end', eventId: 'u-end-ev', "
            "content: 'UnjEnd', status: 'live', endedAt: '2028-01-01'})"
        )
    finally:
        unj_seed.close()

    try:
        r_us = unj_client.patch(
            "/v1/sense-making/entities/u-start",
            json={"validTo": "2029-01-01"},
        )
        assert r_us.status_code == 422, r_us.text
        r_ue = unj_client.patch(
            "/v1/sense-making/entities/u-end",
            json={"validFrom": "2030-01-01"},
        )
        assert r_ue.status_code == 422, r_ue.text
    finally:
        _teardown_client()

    unj_chk = TortoiseSDK(db_path=unj_db, namespace=schedule_ns)
    try:
        assert not unj_chk._hybrid_has_durable_store()
        ug = unj_chk._get_proj().g
        assert ug.query(
            "MATCH (n:Point {id:'u-start'}) RETURN n.validTo"
        ).result_set[0] == [None]
        assert ug.query(
            "MATCH (n:Point {id:'u-end'}) RETURN n.validFrom"
        ).result_set[0] == [None]
    finally:
        unj_chk.close()


def test_r11_durable_vs_live_hybrid_temporal_validation(tmp_path, monkeypatch, schedule_ns):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.consistency import check_consistency

    client, db_file, events, log_path = _setup_journaled_patch_client(
        tmp_path, monkeypatch, schedule_ns, "r11_durable_live"
    )
    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")

    def _journal_count() -> int:
        return len([ln for ln in log_path.read_text().splitlines() if ln.strip()])

    # Phase 1 — Clean journal (ZERO pending unprojected writes):
    # durable Event bounds and durable Point precision must win over live graph overrides.
    seed = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
    try:
        g = seed._get_proj().g
        e_dur_s = seed.create_entity(
            "event", "R11 DurStart", eventKind="milestone", startedAt="2031-01-01"
        )["node"]["eventId"]
        g.query(
            "MATCH (n:Event {eventId:$eid}) SET n:Point, n.startedAt = '2027-01-01', "
            "n.content = 'DurStartPt'",
            params={"eid": e_dur_s},
        )
        e_dur_e = seed.create_entity(
            "event", "R11 DurEnd", eventKind="milestone", endedAt="2028-01-01"
        )["node"]["eventId"]
        g.query(
            "MATCH (n:Event {eventId:$eid}) SET n:Point, n.endedAt = '2032-01-01', "
            "n.content = 'DurEndPt'",
            params={"eid": e_dur_e},
        )
        p_dur_prec = seed._create_point(
            "statement", "R11 DurPointPrec", validToPrecision="unknown"
        )["id"]
        g.query(
            "MATCH (n:Point {id:$pid}) REMOVE n.validToPrecision",
            params={"pid": p_dur_prec},
        )
        assert not seed._has_unprojected_jsonl_writes()
    finally:
        seed.close()

    try:
        lines_before_p1 = _journal_count()
        for eid, payload, label in (
            (e_dur_s, {"validTo": "2029-01-01"}, "P2-1 startedAt"),
            (e_dur_e, {"validFrom": "2030-01-01"}, "P2-1 endedAt"),
            (p_dur_prec, {"validTo": "2029-01-01"}, "P2-1 Point validToPrecision"),
        ):
            r = client.patch(f"/v1/sense-making/entities/{eid}", json=payload)
            assert r.status_code == 422, f"{label}: {r.status_code} {r.text}"
            assert _journal_count() == lines_before_p1

        # Phase 2 — Pending unprojected description writes (R11 P2-2):
        # graph-only Event bounds preserved on the live node must still reject inverted PATCH.
        seed2 = TortoiseSDK(db_path=db_file, namespace=schedule_ns, event_log_path=str(log_path))
        try:
            g2 = seed2._get_proj().g
            e_unp_s = seed2.create_entity(
                "event", "R11 UnpStart", eventKind="milestone"
            )["node"]["eventId"]
            g2.query(
                "MATCH (n:Event {eventId:$eid}) SET n:Point, n.startedAt = '2031-01-01', "
                "n.content = 'UnpStartPt'",
                params={"eid": e_unp_s},
            )
            e_unp_e = seed2.create_entity(
                "event", "R11 UnpEnd", eventKind="milestone"
            )["node"]["eventId"]
            g2.query(
                "MATCH (n:Event {eventId:$eid}) SET n:Point, n.endedAt = '2028-01-01', "
                "n.content = 'UnpEndPt'",
                params={"eid": e_unp_e},
            )
            with cache_fold_denial_scope(denial):
                seed2._update_entity(e_unp_s, _target_label="Event", description="pending")
                seed2._update_entity(e_unp_e, _target_label="Event", description="pending")
            assert seed2._has_unprojected_jsonl_writes()
        finally:
            seed2.close()

        lines_before_p2 = _journal_count()
        for eid, payload, label in (
            (e_unp_s, {"validTo": "2029-01-01"}, "P2-2 startedAt"),
            (e_unp_e, {"validFrom": "2030-01-01"}, "P2-2 endedAt"),
        ):
            r = client.patch(f"/v1/sense-making/entities/{eid}", json=payload)
            assert r.status_code == 422, f"{label}: {r.status_code} {r.text}"
            assert _journal_count() == lines_before_p2
    finally:
        _teardown_client()

    reb = TortoiseSDK(db_path=str(tmp_path / "reb_r11.db"), namespace=f"{schedule_ns}_replay")
    try:
        reb._get_proj().rebuild_all(str(events), confirm_destructive=True)
        rg = reb._get_proj().g
        assert rg.query(
            "MATCH (n:Event {eventId:$eid}) RETURN n.startedAt, n.endedAt",
            params={"eid": e_dur_s},
        ).result_set[0] == ["2031-01-01", None]
        assert rg.query(
            "MATCH (n:Event {eventId:$eid}) RETURN n.startedAt, n.endedAt",
            params={"eid": e_dur_e},
        ).result_set[0] == ["", "2028-01-01"]
        assert rg.query(
            "MATCH (n:Point {id:$pid}) RETURN n.validTo, n.validToPrecision",
            params={"pid": p_dur_prec},
        ).result_set[0] == [None, "unknown"]
        cc = check_consistency(str(log_path), reb._get_proj())
        assert cc["ok"], cc.get("divergent_points")
    finally:
        reb.close()
