"""#17152 PR 1 tests for people_goals_projection, goal_work_items_projection,
list_sense_making_goals enrichment, and HTTP routes:
- People -> Goals Graph overview across 4 company topologies (solo + AI, squads,
  functional hierarchy, shared multi-owner matrix + unowned gap)
- Person Focus Mind Map (owned goals -> sub-goals + open work preview, direct
  work items, delegated AI agents + active tasks, org links)
- Goal Work Items 5-item pagination (open + newest-closed)
- Strict ReadVisibilityPolicy fail-closed denial checks
"""
from __future__ import annotations

import contextlib
import os
from operator import methodcaller

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated
from tortoise.sense_making import (
    SenseMakingNotFoundError,
    goal_work_items_projection,
    list_sense_making_goals,
    people_goals_projection,
)


def _write_cypher(sdk: TortoiseSDK, cypher: str, params: dict | None = None):
    return methodcaller("query", cypher, params=params)(sdk._get_proj().g)


class _DenySetPolicy:
    def __init__(self, denied: set[str]):
        self._denied = set(denied)
        self.allowed_ids = None

    def allows_node(self, entity_id: str) -> bool:
        return entity_id not in self._denied


def _setup_client(tmp_path, monkeypatch, *, namespace: str = "test_17152_people", role: str = "owner"):
    db_file = str(tmp_path / f"{namespace}.db")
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

    org = {
        "org_id": namespace,
        "key_id": f"k-{namespace}",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": namespace,
        "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": False,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000001715",
        "max_users": 25,
        "max_graphs": 10,
        "max_points": 50000,
        "max_api_keys": 5,
        "max_sessions": None,
        "membership_role": role,
    }

    async def _override_org():
        return dict(org)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    return TestClient(app), db_file


def _teardown_client():
    app.dependency_overrides.pop(get_current_org_session_ungated, None)
    for ns in list(ha._FALLBACK_KEEPALIVE):
        anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
        if anchor is not None:
            with contextlib.suppress(Exception):
                anchor.close()


def _seed_org_graph(sdk: TortoiseSDK) -> dict[str, str]:
    maya = sdk.create_entity("subject", "Maya Chen", subjectKind="naturalPerson")["node"]["id"]
    leo = sdk.create_entity("subject", "Leo Kim", subjectKind="naturalPerson")["node"]["id"]
    priya = sdk.create_entity("subject", "Priya Rao", subjectKind="naturalPerson")["node"]["id"]
    platform = sdk.create_entity("subject", "Platform Team", subjectKind="team")["node"]["id"]
    lead_role = sdk.create_entity("subject", "Onboarding Lead", subjectKind="role")["node"]["id"]
    release_bot = sdk.create_entity("subject", "Release Bot", subjectKind="agent")["node"]["id"]
    stray_bot = sdk.create_entity("subject", "Orphan Bot", subjectKind="agent")["node"]["id"]
    acme_cust = sdk.create_entity("subject", "Acme Corp", subjectKind="customer")["node"]["id"]

    g_north = sdk.create_entity("object", "Grow Active Teams 3x", objectKind="core:goal")["node"]["id"]
    g_trial = sdk.create_entity("object", "Cut Trial Setup < 5m", objectKind="core:goal")["node"]["id"]
    g_core = sdk.create_entity("object", "Ship Core App v1", objectKind="core:goal")["node"]["id"]
    g_tax = sdk.create_entity("object", "EU Tax Compliance", objectKind="core:goal")["node"]["id"]
    sg_import = sdk.create_entity("object", "1-Click Import", objectKind="core:goal")["node"]["id"]

    # Hierarchy & ownership
    sdk.link_entities("hasPart", g_north, g_trial)
    sdk.link_entities("hasPart", g_north, g_core)
    sdk.link_entities("hasPart", g_trial, sg_import)

    sdk.link_entities("ownedBy", g_north, maya)
    sdk.link_entities("ownedBy", g_core, maya)
    sdk.link_entities("ownedBy", g_core, platform)
    sdk.link_entities("ownedBy", g_trial, leo)
    sdk.link_entities("ownedBy", g_trial, priya)
    sdk.link_entities("ownedBy", sg_import, leo)
    # g_tax intentionally owned ONLY by stray_bot -> must still be flagged unowned!
    sdk.link_entities("ownedBy", g_tax, stray_bot)

    # Org topology: team, role, reporting line, delegated AI agent
    sdk.link_entities("memberOf", maya, platform)
    sdk.link_entities("holdsRole", leo, lead_role)
    sdk.link_entities("reportsTo", leo, maya)
    sdk.link_entities("managedBy", release_bot, platform)

    # Direct work items + agent work item
    direct_maya = sdk.create_entity("object", "Partner Brief", objectKind="core:WorkItem")["node"]["id"]
    sdk.link_entities("ownedBy", direct_maya, maya)
    agent_task = sdk.create_entity("object", "Tag canary build", objectKind="core:WorkItem")["node"]["id"]
    sdk.link_entities("ownedBy", agent_task, release_bot)

    # 7 open + 7 closed work items under g_trial
    open_ids = []
    closed_ids = []
    for idx in range(7):
        wid = sdk.create_entity("object", f"Open trial task {idx + 1}", objectKind="core:WorkItem")["node"]["id"]
        sdk.link_entities("addresses", wid, g_trial, direction="->")
        if idx == 0:
            sdk.link_entities("ownedBy", wid, leo)
        open_ids.append(wid)
    for idx in range(7):
        wid = sdk.create_entity("object", f"Closed trial task {idx + 1}", objectKind="core:WorkItem")["node"]["id"]
        sdk.link_entities("addresses", wid, g_trial, direction="->")
        _write_cypher(
            sdk,
            "MATCH (w:Object {id:$id}) SET w.isClosed = true, w.endedAt = $ts",
            params={"id": wid, "ts": f"2026-12-{10 + idx:02d}T12:00:00Z"},
        )
        closed_ids.append(wid)

    # Direct work item for Leo (not linked to g_trial)
    direct_leo = sdk.create_entity("object", "Call onboarding cohort", objectKind="core:WorkItem")["node"]["id"]
    sdk.link_entities("ownedBy", direct_leo, leo)

    return {
        "maya": maya,
        "leo": leo,
        "priya": priya,
        "platform": platform,
        "lead_role": lead_role,
        "release_bot": release_bot,
        "stray_bot": stray_bot,
        "acme_cust": acme_cust,
        "g_north": g_north,
        "g_trial": g_trial,
        "g_core": g_core,
        "g_tax": g_tax,
        "sg_import": sg_import,
        "direct_maya": direct_maya,
        "direct_leo": direct_leo,
        "agent_task": agent_task,
        "open_0": open_ids[0],
        "closed_latest": closed_ids[-1],
        "closed_oldest": closed_ids[0],
    }


def test_people_goals_overview_focus_and_pagination(tmp_path, monkeypatch):
    client, db_file = _setup_client(tmp_path, monkeypatch, namespace="test_17152_overview")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_overview")
    try:
        ids = _seed_org_graph(sdk)

        # 1. list_sense_making_goals enrichment (owners + open/closed work counts excluding sub-goal)
        goals_res = list_sense_making_goals(sdk, include_drafts=True)
        g_by_id = {g["id"]: g for g in goals_res["goals"]}
        assert g_by_id[ids["g_trial"]]["open_work_count"] == 7
        assert g_by_id[ids["g_trial"]]["closed_work_count"] == 7
        assert {o["id"] for o in g_by_id[ids["g_trial"]]["owners"]} == {ids["leo"], ids["priya"]}
        assert all("operator_id" in o for o in g_by_id[ids["g_trial"]]["owners"])

        # 2. People -> Goals Graph overview
        ov = people_goals_projection(sdk, include_drafts=True)
        assert ov["mode"] == "overview"
        people_by_id = {p["id"]: p for p in ov["people"]}
        assert {ids["maya"], ids["leo"], ids["priya"], ids["platform"], ids["lead_role"]} <= set(people_by_id)
        # External customer & AI agents stay out of top-level human/team/role rows
        assert ids["acme_cust"] not in people_by_id
        assert ids["release_bot"] not in people_by_id
        assert ids["stray_bot"] not in people_by_id
        # Delegated agent nests under accountable Platform Team; orphan agent is listed separately
        assert [a["id"] for a in people_by_id[ids["platform"]]["delegated_agents"]] == [ids["release_bot"]]
        assert [a["id"] for a in ov["unattached_agents"]] == [ids["stray_bot"]]
        # Goal owned only by an unattached AI agent still flags as unowned
        assert ids["g_tax"] in ov["unowned_goal_ids"]
        assert ids["g_trial"] not in ov["unowned_goal_ids"]
        # Org links attached
        assert any(t["id"] == ids["platform"] for t in people_by_id[ids["maya"]]["teams"])
        assert any(r["id"] == ids["lead_role"] for r in people_by_id[ids["leo"]]["roles"])
        assert any(m["id"] == ids["maya"] for m in people_by_id[ids["leo"]]["reports_to"])

        # 3. Person Focus Mind Map: Leo (goal + sub-goal + work preview, direct work excluded dup)
        focus_leo = people_goals_projection(sdk, person_id=ids["leo"], work_limit=5)
        assert focus_leo["mode"] == "focus"
        fg_by_id = {g["id"]: g for g in focus_leo["owned_goals"]}
        assert ids["g_trial"] in fg_by_id
        assert [sg["id"] for sg in fg_by_id[ids["g_trial"]]["sub_goals"]] == [ids["sg_import"]]
        assert len(fg_by_id[ids["g_trial"]]["open_work_items"]) == 5
        assert fg_by_id[ids["g_trial"]]["open_work_count"] == 7
        # Direct work excludes open_0 already linked under g_trial (both overview and focus agree!)
        assert people_by_id[ids["leo"]]["direct_work_count"] == 1
        direct_ids = [w["id"] for w in focus_leo["direct_work_items"]["items"]]
        assert ids["direct_leo"] in direct_ids
        assert ids["open_0"] not in direct_ids
        assert focus_leo["direct_work_items"]["total"] == 1
        # Focus preview work items include populated owners
        open0_preview = next(
            i for i in fg_by_id[ids["g_trial"]]["open_work_items"] if i["id"] == ids["open_0"]
        )
        assert [o["id"] for o in open0_preview["owners"]] == [ids["leo"]]
        # Pagination limit=1 must NOT misclassify Release Bot (managed by Platform Team) as unattached
        ov_lim1 = people_goals_projection(sdk, include_drafts=True, limit=1)
        assert ids["release_bot"] not in {a["id"] for a in ov_lim1["unattached_agents"]}
        assert ids["stray_bot"] in {a["id"] for a in ov_lim1["unattached_agents"]}

        # 4. Person Focus Mind Map: Platform Team (delegated AI agent + active task)
        focus_plat = people_goals_projection(sdk, person_id=ids["platform"])
        assert [a["id"] for a in focus_plat["delegated_agents"]] == [ids["release_bot"]]
        assert [w["id"] for w in focus_plat["delegated_agents"][0]["active_work_items"]] == [ids["agent_task"]]

        # 5. Goal work items 5-item pagination (open + newest-closed)
        page1 = goal_work_items_projection(sdk, ids["g_trial"], open_limit=5, open_offset=0, closed_limit=5, closed_offset=0)
        assert len(page1["open"]["items"]) == 5 and page1["open"]["total"] == 7 and page1["open"]["has_more"] is True
        assert len(page1["closed"]["items"]) == 5 and page1["closed"]["total"] == 7 and page1["closed"]["has_more"] is True
        assert page1["closed"]["items"][0]["id"] == ids["closed_latest"]
        page2 = goal_work_items_projection(sdk, ids["g_trial"], open_limit=5, open_offset=5, closed_limit=5, closed_offset=5)
        assert len(page2["open"]["items"]) == 2 and page2["open"]["has_more"] is False
        assert len(page2["closed"]["items"]) == 2 and page2["closed"]["has_more"] is False
        assert ids["closed_oldest"] in [i["id"] for i in page2["closed"]["items"]]

        # 6. Visibility enforcement fails closed
        vis = _DenySetPolicy({ids["priya"], ids["g_tax"], ids["open_0"], ids["release_bot"]})
        ov_v = people_goals_projection(sdk, visibility=vis)
        assert ids["priya"] not in {p["id"] for p in ov_v["people"]}
        assert ids["g_tax"] not in {g["id"] for g in ov_v["goals"]}
        assert ov_v["summary"]["delegated_agent_count"] == 0
        with pytest.raises(SenseMakingNotFoundError):
            people_goals_projection(sdk, person_id=ids["priya"], visibility=vis)
        gw_v = goal_work_items_projection(sdk, ids["g_trial"], open_limit=20, visibility=vis)
        assert ids["open_0"] not in {i["id"] for i in gw_v["open"]["items"]}
        assert gw_v["open"]["total"] == 6
    finally:
        sdk.close()

    try:
        # 7. HTTP routes
        r_ov = client.get("/v1/sense-making/people")
        assert r_ov.status_code == 200, r_ov.text
        assert r_ov.json()["mode"] == "overview"
        assert "capabilities" in r_ov.json()

        r_focus = client.get(f"/v1/sense-making/people?person_id={ids['platform']}")
        assert r_focus.status_code == 200, r_focus.text
        assert r_focus.json()["mode"] == "focus"

        r_gw = client.get(f"/v1/sense-making/goals/{ids['g_trial']}/work?open_limit=5&closed_limit=5")
        assert r_gw.status_code == 200, r_gw.text
        assert r_gw.json()["open"]["total"] == 7
        assert r_gw.json()["closed"]["total"] == 7

        r_missing = client.get("/v1/sense-making/goals/does-not-exist/work")
        assert r_missing.status_code == 404
    finally:
        _teardown_client()


def test_people_goals_empty_graph_and_solo_founder(tmp_path, monkeypatch):
    _client, db_file = _setup_client(tmp_path, monkeypatch, namespace="test_17152_solo")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_solo")
    try:
        empty = people_goals_projection(sdk)
        assert empty["mode"] == "overview"
        assert empty["people"] == []
        assert empty["goals"] == []

        founder = sdk.create_entity("subject", "Solo Founder", subjectKind="naturalPerson")["node"]["id"]
        bot = sdk.create_entity("subject", "Ops Agent", subjectKind="agent")["node"]["id"]
        goal = sdk.create_entity("object", "Launch v1", objectKind="core:goal")["node"]["id"]
        sdk.link_entities("ownedBy", goal, founder)
        sdk.link_entities("managedBy", bot, founder)

        ov = people_goals_projection(sdk)
        assert [p["id"] for p in ov["people"]] == [founder]
        assert [a["id"] for a in ov["people"][0]["delegated_agents"]] == [bot]
        assert ov["unattached_agents"] == []
        assert ov["unowned_goal_ids"] == []
    finally:
        sdk.close()
        _teardown_client()


def test_goal_work_items_blocks_hidden_operator(tmp_path, monkeypatch):
    _client, db_file = _setup_client(tmp_path, monkeypatch, namespace="test_17152_opvis")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_opvis")
    try:
        goal = sdk.create_entity("object", "Secure Goal", objectKind="core:goal")["node"]["id"]
        work = sdk.create_entity("object", "Hidden-linked Work", objectKind="core:WorkItem")["node"]["id"]
        op = sdk.link_entities("addresses", work, goal, operator=True)
        op_id = op["id"] if isinstance(op, dict) else None
        assert op_id
        # Without denial: visible
        res_open = goal_work_items_projection(sdk, goal)
        assert [i["id"] for i in res_open["open"]["items"]] == [work]
        # Denying operator hides the work item
        vis = _DenySetPolicy({op_id})
        res_hidden = goal_work_items_projection(sdk, goal, visibility=vis)
        assert res_hidden["open"]["items"] == []
    finally:
        sdk.close()
        _teardown_client()


def test_goal_work_items_rejects_non_goals_and_filters_drafts(tmp_path, monkeypatch):
    client, db_file = _setup_client(tmp_path, monkeypatch, namespace="test_17152_gw_guards")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_gw_guards")
    try:
        person = sdk.create_entity("subject", "Alice", subjectKind="naturalPerson")["node"]["id"]
        cust = sdk.create_entity("subject", "Customer X", subjectKind="customer")["node"]["id"]
        work = sdk.create_entity("object", "Plain Task", objectKind="core:WorkItem")["node"]["id"]
        draft_goal = sdk.create_entity("object", "Draft Goal", objectKind="core:goal", status="draft")["node"]["id"]
        live_goal = sdk.create_entity("object", "Live Goal", objectKind="core:goal")["node"]["id"]
        closed_live = sdk.create_entity("object", "Closed Live", objectKind="core:WorkItem")["node"]["id"]
        closed_draft = sdk.create_entity("object", "Closed Draft", objectKind="core:WorkItem", status="draft")["node"]["id"]
        sdk.link_entities("addresses", closed_live, live_goal, direction="->")
        sdk.link_entities("addresses", closed_draft, live_goal, direction="->")
        _write_cypher(
            sdk,
            "MATCH (w:Object) WHERE w.id IN [$a, $b] SET w.isClosed = true",
            params={"a": closed_live, "b": closed_draft},
        )
        for bad_id in (person, cust, work, draft_goal):
            with pytest.raises(SenseMakingNotFoundError):
                goal_work_items_projection(sdk, bad_id, include_drafts=False)
        # Draft goal IS readable when include_drafts=True
        assert goal_work_items_projection(sdk, draft_goal, include_drafts=True)["goal_id"] == draft_goal
        # Closed draft is excluded when include_drafts=False, included when True
        res_no_drafts = goal_work_items_projection(sdk, live_goal, include_drafts=False)
        assert res_no_drafts["closed"]["total"] == 1
        assert [i["id"] for i in res_no_drafts["closed"]["items"]] == [closed_live]
        res_drafts = goal_work_items_projection(sdk, live_goal, include_drafts=True)
        assert res_drafts["closed"]["total"] == 2
    finally:
        sdk.close()
    try:
        assert client.get(f"/v1/sense-making/goals/{work}/work").status_code == 404
        assert client.get(f"/v1/sense-making/goals/{person}/work").status_code == 404
    finally:
        _teardown_client()


def test_focus_mode_survives_200_earlier_goals_and_overview_handles_id_collision(tmp_path, monkeypatch):
    _client, db_file = _setup_client(tmp_path, monkeypatch, namespace="test_17152_cap_collide")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_cap_collide")
    try:
        zoe = sdk.create_entity("subject", "Zoe", subjectKind="naturalPerson")["node"]["id"]
        bot = sdk.create_entity("subject", "Helper Bot", subjectKind="agent")["node"]["id"]
        task = sdk.create_entity("object", "Zoe Direct Task", objectKind="core:WorkItem")["node"]["id"]
        goal_task = sdk.create_entity("object", "Zoe Goal Task", objectKind="core:WorkItem")["node"]["id"]
        zebra = sdk.create_entity("object", "Zebra Goal", objectKind="core:goal")["node"]["id"]
        sub_zebra = sdk.create_entity("object", "Sub Zebra Goal", objectKind="core:goal")["node"]["id"]
        sdk.link_entities("ownedBy", zebra, zoe)
        sdk.link_entities("ownedBy", task, zoe)
        sdk.link_entities("ownedBy", goal_task, zoe)
        sdk.link_entities("addresses", goal_task, zebra, direction="->")
        sdk.link_entities("managedBy", bot, zoe)
        # Operator-mediated hasPart sub-goal under Zebra Goal (P2 #3)
        op_res = sdk._get_proj().g.query(
            "MATCH (p:Object {id:$p}), (c:Object {id:$c}) "
            "CREATE (op:Point {id:'op_sub_zebra_17152', is_operator:true, op_type:'IMPL', label:'hasPart', direction:'->'}) "
            "CREATE (p)-[:INPUT {idx:0}]->(op)-[:IMPL {idx:1, label:'hasPart', direction:'->'}]->(c) "
            "RETURN op.id",
            params={"p": zebra, "c": sub_zebra},
        )
        op_sub_id = str(op_res.result_set[0][0])
        # Seed a colliding Object sharing Zoe's id (simulating cross-label id collision)
        _write_cypher(
            sdk,
            "CREATE (:Object {id:$id, name:'Colliding Object', objectKind:'core:WorkItem', status:'live'})",
            params={"id": zoe},
        )
        # Seed 205 alphabetically earlier unrelated goals
        _write_cypher(
            sdk,
            "UNWIND range(0, 204) AS i "
            "CREATE (:Object {id: 'aaa_goal_' + toString(i), name: 'AAA Goal ' + toString(i), "
            "objectKind: 'core:goal', status: 'live', goalState: 'active'})",
        )

        # Overview still reports Zoe's direct task=1 (excluding goal_task past the 200-goal cap!)
        # and delegated agent despite colliding Object id
        ov = people_goals_projection(sdk, include_drafts=True)
        p_map = {p["id"]: p for p in ov["people"]}
        assert p_map[zoe]["direct_work_count"] == 1
        assert [a["id"] for a in p_map[zoe]["delegated_agents"]] == [bot]

        # R5 P2: Spy on Focus uncapped ownership helper queries (`ogd_` / `ogo_`).
        raw_g = sdk._get_proj().g
        helper_queries: list[str] = []

        class _HelperSpy:
            def ro_query(self, q, params=None):
                qs = str(q)
                if "$ogd_" in qs or "$ogo_" in qs:
                    helper_queries.append(qs)
                return raw_g.ro_query(q, params=params)

            def __getattr__(self, name):
                return getattr(raw_g, name)

        # At 1 owned goal: Focus still finds Zebra Goal past the global 200 goal cap
        # AND its operator-mediated sub-goal, with ZERO uncapped-helper queries.
        sdk._get_proj().g = _HelperSpy()
        try:
            focus = people_goals_projection(sdk, person_id=zoe, include_drafts=True)
        finally:
            sdk._get_proj().g = raw_g
        assert len(helper_queries) == 0
        assert [g["id"] for g in focus["owned_goals"]] == [zebra]
        assert [sg["id"] for sg in focus["owned_goals"][0]["sub_goals"]] == [sub_zebra]
        assert focus["direct_work_items"]["total"] == 1
        assert [a["id"] for a in focus["delegated_agents"]] == [bot]

        # Denying the operator hides the operator-mediated sub-goal
        focus_vis = people_goals_projection(
            sdk, person_id=zoe, include_drafts=True, visibility=_DenySetPolicy({op_sub_id})
        )
        assert focus_vis["owned_goals"][0]["sub_goals"] == []

        # At exactly 200 owned goals (aaa_goal_0..198 + zebra = 200): still ZERO helper queries.
        _write_cypher(
            sdk,
            "UNWIND range(0, 198) AS i "
            "MATCH (g:Object {id: 'aaa_goal_' + toString(i)}), (s:Subject {id:$zoe}) "
            "MERGE (g)-[:ownedBy]->(s)",
            params={"zoe": zoe},
        )
        helper_queries.clear()
        sdk._get_proj().g = _HelperSpy()
        try:
            focus_200 = people_goals_projection(sdk, person_id=zoe, include_drafts=True)
        finally:
            sdk._get_proj().g = raw_g
        assert len(focus_200["owned_goals"]) == 200
        assert focus_200["direct_work_items"]["total"] == 1
        assert len(helper_queries) == 0

        # R4 P2: Assigning the remaining 6 earlier goals to Zoe (206 total;
        # Zebra falls beyond the 200-goal Focus cap): helper FIRES and BOTH
        # Overview and Focus still exclude goal_task and report direct_work == 1 ([task]).
        _write_cypher(
            sdk,
            "UNWIND range(199, 204) AS i "
            "MATCH (g:Object {id: 'aaa_goal_' + toString(i)}), (s:Subject {id:$zoe}) "
            "MERGE (g)-[:ownedBy]->(s)",
            params={"zoe": zoe},
        )
        ov_206 = people_goals_projection(sdk, include_drafts=True)
        p_map_206 = {p["id"]: p for p in ov_206["people"]}
        assert p_map_206[zoe]["direct_work_count"] == 1
        helper_queries.clear()
        sdk._get_proj().g = _HelperSpy()
        try:
            focus_206 = people_goals_projection(sdk, person_id=zoe, include_drafts=True)
        finally:
            sdk._get_proj().g = raw_g
        assert len(helper_queries) > 0
        assert len(focus_206["owned_goals"]) == 200
        assert focus_206["direct_work_items"]["total"] == 1
        assert [w["id"] for w in focus_206["direct_work_items"]["items"]] == [task]
    finally:
        sdk.close()
        _teardown_client()
