"""Wave 3B.3 — Decision verbs cleanup & shared Decision → Work promotion handoff.

Behavioral coverage for:
* `write_question(..., choice=None)` filing an OPEN decision Event (live, no
  endedAt, `consideredIn` menu, zero `selectedIn`, per-option evidence);
* `record_decision(decision_id=..., selected_option_id=..., promote_to_work=True)`
  recording `selectedIn`, promoting the WorkItem, wiring `addresses` to the Goal
  and a durable semantic edge (`produces`/`realises`, never `related`), while
  the legacy humanApproval claims path stays intact;
* `POST /v1/decisions/{id}/promote-option` sharing the same helper and semantic
  handoff edge;
* `tortoise_link_entities(..., relation="selectedIn", to_id=[decision_id])`
  reaching the relation arm instead of `_create_operator`.
"""
from __future__ import annotations

import contextlib
import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
import tortoise.mcp_server as mcp_server
from tortoise.hosted_api import (
    TortoiseSDK,
    app,
    get_current_org_session_ungated,
)


def _rows(sdk, cypher: str, **params):
    return sdk._get_proj().g.ro_query(cypher, params=params).result_set


def _count(sdk, cypher: str, **params) -> int:
    rows = _rows(sdk, cypher, **params)
    return int(rows[0][0]) if rows else 0


def test_write_question_open_decision_menu_zero_selection_and_rankable(sdk_factory):
    sdk = sdk_factory()
    try:
        filed = sdk._write_question(
            ["JSON", "YAML"],
            [
                {"option_index": 0, "text": "JSON parses natively"},
                {"option_index": 1, "text": "YAML indentation is error-prone",
                 "polarity": "refutes"},
            ],
            choice=None,
        )
        assert filed["selected_option_id"] is None
        assert filed["outcome"] is None
        assert filed["status"] == "open"
        assert len(filed["option_ids"]) == 2

        decision_id = filed["decision_id"]
        opts = filed["option_ids"]
        event = _rows(
            sdk,
            "MATCH (d:Event) WHERE d.id = $d OR d.eventId = $d "
            "RETURN d.eventKind, d.status, d.endedAt",
            d=decision_id,
        )[0]
        assert event[0] == "decision" and event[1] == "live" and not event[2]

        menu = {
            r[0] for r in _rows(
                sdk,
                "MATCH (o)-[:consideredIn]->(d:Event) "
                "WHERE d.id = $d OR d.eventId = $d "
                "RETURN coalesce(o.id, o.eventId)",
                d=decision_id,
            )
        }
        assert menu == set(opts)
        assert _count(
            sdk,
            "MATCH (s)-[:selectedIn]->(d:Event) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(*)",
            d=decision_id,
        ) == 0

        # Options stay draft and are rankable as a what-if population.
        statuses = {
            r[0]: r[1] for r in _rows(
                sdk,
                "MATCH (o:Object) WHERE o.id IN $ids RETURN o.id, o.status",
                ids=opts,
            )
        }
        assert statuses == {opts[0]: "draft", opts[1]: "draft"}
        ranked = sdk._rank_options(decision_id)
        assert len(ranked["options"]) == 2
        assert ranked["selected"] == []

        # Per-option evidence attached to the right option with the right
        # mechanism (supports=IMPL, refutes=NAND).
        assert _count(
            sdk,
            "MATCH (op:Point {is_operator:true})-[:IMPL]->(o:Object {id:$oid}) "
            "RETURN count(op)",
            oid=opts[0],
        ) >= 1
        assert _count(
            sdk,
            "MATCH (op:Point {is_operator:true})-[:NAND]->(o:Object {id:$oid}) "
            "RETURN count(op)",
            oid=opts[1],
        ) >= 1

        # A plain-string evidence entry is ambiguous for an open multi-option
        # decision and fails closed WITHOUT mutating the graph.
        nodes_before = _count(sdk, "MATCH (n) RETURN count(n)")
        with pytest.raises(ValueError, match="ambiguous"):
            sdk._write_question(["A", "B"], ["supports?"], choice=None)
        assert _count(sdk, "MATCH (n) RETURN count(n)") == nodes_before
    finally:
        sdk.close()


def test_record_decision_refuses_goal_id_without_promote_to_work(sdk_factory):
    sdk = sdk_factory()
    try:
        goal = sdk.create_entity(
            "object", "Goal without work promotion", objectKind="core:goal"
        )["node"]["id"]
        filed = sdk._write_question(["JSON", "YAML"], [], choice=None)
        did = filed["decision_id"]
        chosen = filed["option_ids"][0]
        nodes_before = _count(sdk, "MATCH (n) RETURN count(n)")
        edges_before = _count(sdk, "MATCH ()-[r]->() RETURN count(r)")

        with pytest.raises(
            ValueError, match="goal_id requires promote_to_work=True"
        ):
            sdk._record_decision(
                decision_id=did,
                selected_option_id=chosen,
                goal_id=goal,
            )

        assert _count(sdk, "MATCH (n) RETURN count(n)") == nodes_before
        assert _count(sdk, "MATCH ()-[r]->() RETURN count(r)") == edges_before
        assert _count(
            sdk,
            "MATCH (s)-[:selectedIn]->(d:Event) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(*)",
            d=did,
        ) == 0
    finally:
        sdk.close()


def test_select_decision_option_failed_link_leaves_draft_option_unpromoted(
    sdk_factory, monkeypatch,
):
    import tortoise.decide_wiring as decide_wiring

    sdk = sdk_factory()
    try:
        filed = sdk._write_question(["JSON", "YAML"], [], choice=None)
        did = filed["decision_id"]
        opt = filed["option_ids"][0]

        def _fail_selection(*args, **kwargs):
            raise ValueError("selection link failed")

        monkeypatch.setattr(
            decide_wiring, "_link_with_visibility", _fail_selection
        )
        with pytest.raises(ValueError, match="selection link failed"):
            sdk._record_decision(decision_id=did, selected_option_id=opt)

        row = _rows(sdk, "MATCH (o:Object {id:$id}) RETURN o.status", id=opt)[0]
        assert row[0] == "draft"
        assert _count(
            sdk,
            "MATCH (s)-[:selectedIn]->(d:Event) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(*)",
            d=did,
        ) == 0
    finally:
        sdk.close()


def test_promote_decision_option_rolls_back_selectedin_on_produces_failure(
    sdk_factory, monkeypatch,
):
    import tortoise.decide_wiring as decide_wiring

    sdk = sdk_factory()
    try:
        filed = sdk._write_question(["JSON", "YAML"], [], choice=None)
        did = filed["decision_id"]
        opt = filed["option_ids"][0]
        original_name = _rows(
            sdk, "MATCH (o:Object {id:$id}) RETURN o.name", id=opt
        )[0][0]

        real_link = decide_wiring._link_with_visibility

        def _fail_produces(sdk_arg, visibility, predicate, *args, **kwargs):
            if predicate == decide_wiring.WORK_PRODUCES_PREDICATE:
                raise ValueError("produces write failed")
            return real_link(sdk_arg, visibility, predicate, *args, **kwargs)

        monkeypatch.setattr(decide_wiring, "_link_with_visibility", _fail_produces)
        with pytest.raises(ValueError, match="produces write failed"):
            sdk._record_decision(
                decision_id=did,
                selected_option_id=opt,
                promote_to_work=True,
                work_title="Promoted but rolled back",
            )

        props = _rows(
            sdk, "MATCH (o:Object {id:$id}) RETURN o.status, o.name", id=opt
        )[0]
        assert props[0] == "draft" and props[1] == original_name
        assert _count(
            sdk,
            "MATCH (s)-[:selectedIn]->(d:Event) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(*)",
            d=did,
        ) == 0
        assert _count(
            sdk,
            "MATCH (d:Event)-[:produces]->(o:Object {id:$o}) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(*)",
            o=opt, d=did,
        ) == 0
    finally:
        sdk.close()


def test_record_decision_selection_and_work_promotion_writes_semantic_handoff(sdk_factory):
    sdk = sdk_factory()
    try:
        goal = sdk.create_entity(
            "object", "Ship a stable decision flow", objectKind="core:goal"
        )["node"]["id"]
        filed = sdk._write_question(["JSON", "YAML"], [], choice=None)
        did = filed["decision_id"]
        chosen = filed["option_ids"][0]

        result = sdk._record_decision(
            decision_id=did,
            selected_option_id=chosen,
            goal_id=goal,
            promote_to_work=True,
            work_title="Implement JSON option",
        )
        assert result["decision_id"] == did
        assert result["selected_option_id"] == chosen
        assert result["initiative_id"] == chosen
        assert result["work_item_id"] == chosen
        assert result["decision_point_id"] is None

        # Selection recorded from the chosen option -> decision.
        assert _count(
            sdk,
            "MATCH (s)-[:selectedIn]->(d:Event) "
            "WHERE coalesce(s.id, s.eventId) = $s "
            "AND (d.id = $d OR d.eventId = $d) RETURN count(*)",
            s=chosen, d=did,
        ) == 1

        # The WorkItem option was promoted live and renamed by work_title.
        obj = _rows(
            sdk,
            "MATCH (o:Object {id:$id}) RETURN o.status, o.name",
            id=chosen,
        )[0]
        assert obj[0] == "live" and obj[1] == "Implement JSON option"

        # addresses -> goal and a durable semantic produces edge, never `related`.
        assert _count(
            sdk,
            "MATCH (o:Object {id:$o})-[r]->(g:Object {id:$g}) "
            "WHERE (type(r) = 'addresses' OR (type(r) = 'IMPL' AND r.label = 'addresses')) "
            "RETURN count(*)",
            o=chosen, g=goal,
        ) >= 1
        assert _count(
            sdk,
            "MATCH (d:Event)-[:produces]->(o:Object {id:$o}) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(*)",
            o=chosen, d=did,
        ) >= 1
        assert _count(
            sdk,
            "MATCH (o:Object {id:$o})-[:related]-(x) RETURN count(*)",
            o=chosen,
        ) == 0

        # The existing humanApproval claims path is preserved untouched.
        approver = sdk.create_entity(
            "subject", "Reviewer", subjectKind="person"
        )["node"]["id"]
        artifact = sdk.create_entity(
            "object", "Spec doc", objectKind="core:document"
        )["node"]["id"]
        claim = sdk._create_point(
            "statement", "The decision flow is reviewed", status="live"
        )["id"]
        approval = sdk._record_decision(
            approver_id=approver, artifact_id=artifact, point_ids=[claim]
        )
        assert approval["event_id"]
        assert approval["decision_point_id"] is None
        assert _count(
            sdk,
            "MATCH (e:Event {eventId:$e}) RETURN count(*)",
            e=approval["event_id"],
        ) == 1
        assert _count(
            sdk,
            "MATCH (op:Point {is_operator:true})-[:IMPL]->(p:Point {id:$p}) "
            "RETURN count(*)",
            p=claim,
        ) >= 1
    finally:
        sdk.close()


def test_non_object_option_creation_uses_realises_and_produces_edges(sdk_factory):
    sdk = sdk_factory()
    try:
        goal = sdk.create_entity(
            "object", "Reliable rollout", objectKind="core:goal"
        )["node"]["id"]
        point_opt = sdk._create_point(
            "statement", "Canary option", status="live"
        )["id"]
        did = sdk.create_entity(
            "event", "Pick rollout option", eventKind="decision"
        )["node"]["id"]
        sdk.link_entities("consideredIn", point_opt, did)

        result = sdk._record_decision(
            decision_id=did,
            selected_option_id=point_opt,
            goal_id=goal,
            promote_to_work=True,
            work_title="Canary rollout work",
        )
        initiative = result["initiative_id"]
        assert initiative and initiative != point_opt
        assert _count(
            sdk,
            "MATCH (p {id:$p})-[:selectedIn]->(d:Event) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(*)",
            p=point_opt, d=did,
        ) == 1
        assert _count(
            sdk,
            "MATCH (i:Object {id:$i})-[:realises]->(p {id:$p}) RETURN count(*)",
            i=initiative, p=point_opt,
        ) == 1
        assert _count(
            sdk,
            "MATCH (d:Event)-[:produces]->(i:Object {id:$i}) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(*)",
            i=initiative, d=did,
        ) == 1
        assert _count(
            sdk,
            "MATCH (i:Object {id:$i})-[:related]-(x) RETURN count(*)",
            i=initiative,
        ) == 0
        assert _count(
            sdk,
            "MATCH (i:Object {id:$i})-[r]->(g:Object {id:$g}) "
            "WHERE (type(r) = 'addresses' OR (type(r) = 'IMPL' AND r.label = 'addresses')) "
            "RETURN count(*)",
            i=initiative, g=goal,
        ) >= 1
    finally:
        sdk.close()


@pytest.fixture
def sense_making_client(tmp_path, monkeypatch):
    db_file = str(tmp_path / "w3b3-sm.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    org = {
        "org_id": "test_team_w3b3_001",
        "key_id": "test-w3b3-key",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": "test_team_w3b3_001",
        "scopes": [],
        "legacy_full_access": True,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000001",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
        "membership_role": "owner",
    }

    async def _override_org():
        return dict(org)

    async def _noop_limit(*_a, **_kw):
        return {"allowed": True}

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)
    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)

    def _seed_sdk() -> TortoiseSDK:
        return TortoiseSDK(db_path=db_file, namespace="test_team_w3b3_001")

    try:
        yield client, _seed_sdk
    finally:
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def test_promote_option_route_uses_shared_helper_and_writes_semantic_edges(sense_making_client):
    client, seed_sdk = sense_making_client
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity(
            "object", "Route goal", objectKind="core:goal"
        )["node"]["id"]
        opt = sdk._create_point(
            "statement", "Route option", status="live"
        )["id"]
        dec = sdk.create_entity(
            "event", "Route decision", eventKind="decision"
        )["node"]["id"]
        sdk.link_entities("consideredIn", opt, dec)
    finally:
        sdk.close()

    resp = client.post(
        f"/v1/decisions/{dec}/promote-option",
        json={"option_id": opt, "goal_id": goal, "title": "Route initiative"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    initiative = body["initiative_id"]
    assert body["decision_id"] == dec
    assert body["goal_id"] == goal
    assert f"#/map/goals/{goal}" in (body.get("workspace_url") or "")

    sdk2 = seed_sdk()
    try:
        assert _count(
            sdk2,
            "MATCH (p {id:$p})-[:selectedIn]->(d:Event) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(*)",
            p=opt, d=dec,
        ) == 1
        assert _count(
            sdk2,
            "MATCH (i:Object {id:$i})-[:realises]->(p {id:$p}) RETURN count(*)",
            i=initiative, p=opt,
        ) == 1
        assert _count(
            sdk2,
            "MATCH (d:Event)-[:produces]->(i:Object {id:$i}) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(*)",
            i=initiative, d=dec,
        ) == 1
        assert _count(
            sdk2,
            "MATCH (i:Object {id:$i})-[r]->(g:Object {id:$g}) "
            "WHERE (type(r) = 'addresses' OR (type(r) = 'IMPL' AND r.label = 'addresses')) "
            "RETURN count(*)",
            i=initiative, g=goal,
        ) >= 1
        assert _count(
            sdk2,
            "MATCH (i:Object {id:$i})-[:related]-(x) RETURN count(*)",
            i=initiative,
        ) == 0
    finally:
        sdk2.close()


def test_tortoise_link_entities_selectedin_single_element_list_is_not_operator(
    sdk_factory, monkeypatch,
):
    sdk = sdk_factory()
    token = mcp_server._transport_mode.set("stdio")
    monkeypatch.setattr(mcp_server, "_is_dev_mode", lambda: True)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
    try:
        opt = sdk.create_entity(
            "object", "List target option", objectKind="WorkItem"
        )["node"]["id"]
        dec = sdk.create_entity(
            "event", "List target decision", eventKind="decision"
        )["node"]["id"]
        sdk.link_entities("consideredIn", opt, dec)

        out = mcp_server.tortoise_link_entities(
            relation="selectedIn", from_id=opt, to_id=[dec]
        )
        assert not (isinstance(out, dict) and out.get("error")), out
        assert _count(
            sdk,
            "MATCH (o {id:$o})-[:selectedIn]->(d:Event) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(*)",
            o=opt, d=dec,
        ) == 1
        assert _count(
            sdk,
            "MATCH (p:Point {is_operator:true}) RETURN count(*)",
        ) == 0
    finally:
        mcp_server._transport_mode.reset(token)
        sdk.close()
