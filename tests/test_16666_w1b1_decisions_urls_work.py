"""Wave 1B.1 (#16666 Part 1) behavioral tests:
- Structured Decisions vs. 0-option logged notes split
- Phase-1 Canonical Map URL schema & MCP deep-links (zero new MCP tools)
- Lazy-expandable Work Cascade & Focus Bar backend projections + HTTP routes
"""
from __future__ import annotations

import contextlib
import json
import os
from operator import methodcaller

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
from tortoise import mcp_auth, mcp_server, sense_making
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated


def _write_cypher(sdk: TortoiseSDK, cypher: str, params: dict | None = None):
    return methodcaller("query", cypher, params=params)(sdk._get_proj().g)


class _NoWriteDoorGraph:
    """Graph proxy failing on the write-capable query door, delegating everything else."""

    def __init__(self, inner):
        self._inner = inner

    def query(self, cypher, *a, **kw):
        raise AssertionError(f"Work Cascade used the write query door: {str(cypher)[:80]}")

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _DenySetPolicy:
    def __init__(self, denied: set[str]):
        self._denied = set(denied)
        self.allowed_ids = None

    def allows_node(self, entity_id: str) -> bool:
        return entity_id not in self._denied


def test_decisions_structured_vs_logged_notes_and_url_schema(sdk_factory, monkeypatch):
    """Structured decisions (options / goal-linked) separate cleanly from 0-option logged notes;
    Phase-1 canonical URLs normalize legacy aliases and preserve query parameters."""
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import build_workspace_url, list_sense_making_decisions

        goal = sdk.create_entity("object", "Zero-defect releases", objectKind="core:goal")["node"]["id"]
        dec_opts = sdk.create_entity("event", "Pick rollout engine", eventKind="decision")["node"]["id"]
        opt_a = sdk.create_entity("object", "Argo Rollouts", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt_a, dec_opts)

        dec_goal_linked = sdk.create_entity("event", "Pause risky deploy window", eventKind="decision")["node"]["id"]
        sdk.link_entities("addresses", dec_goal_linked, goal, direction="->")

        dec_note = sdk.create_entity(
            "event", "The lane job prefix name repair", eventKind="decision"
        )["node"]["id"]

        # Default read: structured decisions only, honest logged_notes_count
        default_res = list_sense_making_decisions(sdk)
        default_ids = {d["decision_id"] for d in default_res["decisions"]}
        assert dec_opts in default_ids
        assert dec_goal_linked in default_ids
        assert dec_note not in default_ids
        assert default_res["structured_count"] == 2
        assert default_res["logged_notes_count"] == 1
        assert default_res["include_logged_notes"] is False
        by_id = {d["decision_id"]: d for d in default_res["decisions"]}
        assert by_id[dec_opts]["structured"] is True
        assert by_id[dec_opts]["decision_class"] == "structured"
        assert by_id[dec_goal_linked]["linked_goal_count"] == 1

        # Opt-in include_logged_notes=True reveals logged note after structured decisions
        with_notes = list_sense_making_decisions(sdk, include_logged_notes=True)
        assert len(with_notes["decisions"]) == 3
        assert with_notes["decisions"][-1]["decision_id"] == dec_note
        assert with_notes["decisions"][-1]["structured"] is False
        assert with_notes["decisions"][-1]["decision_class"] == "logged_note"

        # Visibility policy hides denied logged notes and goal-links cleanly
        hidden = list_sense_making_decisions(sdk, visibility=_DenySetPolicy({dec_note, goal}))
        assert hidden["logged_notes_count"] == 1  # dec_goal_linked lost its only visible goal link
        assert {d["decision_id"] for d in hidden["decisions"]} == {dec_opts}

        # Phase-1 canonical URL builder + legacy normalization + query params
        monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://app.premiselabs.co")
        assert build_workspace_url("goals", None) == "https://app.premiselabs.co/#/map/goals"
        assert build_workspace_url("goal", "g_1") == "https://app.premiselabs.co/#/map/goals/g_1"
        assert build_workspace_url("work", None) == "https://app.premiselabs.co/#/map/work"
        assert build_workspace_url("work", "w_1", graph_id="eng") == "https://app.premiselabs.co/#/map/work/w_1?graph=eng"
        assert build_workspace_url("decision", "d_1", product="Core API", segment="SMB", owner="team_a", lifecycle="active", drawer="clarify") == (
            "https://app.premiselabs.co/#/map/decisions/d_1"
            "?product=Core%20API&segment=SMB&owner=team_a&lifecycle=active&drawer=clarify"
        )
        assert build_workspace_url("model", None) == "https://app.premiselabs.co/#/map/data-model"
        assert build_workspace_url("data-model", "dev:issue") == "https://app.premiselabs.co/#/map/data-model/dev%3Aissue"
        assert build_workspace_url("entity", "pt_9") == "https://app.premiselabs.co/#/map/entity/pt_9"
        with pytest.raises(ValueError, match="drawer"):
            build_workspace_url("goals", "g_1", drawer="bogus")
        with pytest.raises(ValueError, match="entity_id"):
            build_workspace_url("entity", None)
    finally:
        sdk.close()


def test_work_cascade_lazy_expansion_focus_bar_and_goal_state_independence(sdk_factory, monkeypatch):
    """Work Cascade consumes declared_hierarchy dynamically, pivots Goal/Feature,
    expands lazily by parent_id, paginates unlinked items, slices by Focus Bar,
    enforces ReadVisibilityPolicy + ro_query, and keeps Work progress separate from Goal.goalState (#7860 D5)."""
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import (
            business_model_blueprint,
            focus_bar_options,
            list_sense_making_decisions,
            list_sense_making_goals,
            work_cascade_projection,
        )

        # Entities across Products, Customer Segments, Owners, Goals, Features, Epics, WorkItems
        prod_core = sdk.create_entity("object", "Core Platform", objectKind="product-strategy:product")["node"]["id"]
        seg_ent = sdk.create_entity("object", "Enterprise", objectKind="product-strategy:customerSegment")["node"]["id"]
        team_rel = sdk.create_entity("subject", "Reliability Squad", subjectKind="core:Team")["node"]["id"]
        team_sec = sdk.create_entity("subject", "Hidden Team", subjectKind="core:Team")["node"]["id"]

        goal_active = sdk.create_entity(
            "object", "Cut deploy failures", objectKind="core:goal", goalState="active"
        )["node"]["id"]
        feat_canary = sdk.create_entity(
            "object", "Automated Canary", objectKind="product-strategy:feature"
        )["node"]["id"]
        epic_done = sdk.create_entity(
            "object", "Rollout Pipeline Epic", objectKind="dev:epic", status="live"
        )["node"]["id"]
        task_done_1 = sdk.create_entity(
            "object", "Add canary probe", objectKind="dev:issue", status="live", isClosed=True
        )["node"]["id"]
        task_active = sdk.create_entity(
            "object", "Wire rollback webhook", objectKind="core:WorkItem", status="live"
        )["node"]["id"]
        task_draft = sdk.create_entity(
            "object", "Draft speculative task", objectKind="core:WorkItem", status="draft"
        )["node"]["id"]
        orphan_a = sdk.create_entity(
            "object", "Orphan Campaign A", objectKind="marketing:campaign", status="live"
        )["node"]["id"]
        orphan_b = sdk.create_entity(
            "object", "Orphan WorkItem B", objectKind="core:WorkItem", status="live"
        )["node"]["id"]
        orphan_child = sdk.create_entity(
            "object", "Sub-task under Orphan A", objectKind="core:WorkItem", status="live"
        )["node"]["id"]

        # Goal -> Epic -> Tasks; Feature -> Epic; Orphan A -> Orphan Child
        sdk.link_entities("addresses", epic_done, goal_active, direction="->")
        sdk.link_entities("addresses", task_done_1, goal_active, direction="->")
        sdk.link_entities("hasPart", epic_done, task_active)
        sdk.link_entities("hasPart", epic_done, task_draft)
        sdk.link_entities("addresses", epic_done, feat_canary, direction="->")
        sdk.link_entities("hasPart", orphan_a, orphan_child)

        # Focus links: product, segment, owner + SKOS Tag
        sdk.link_entities("related", goal_active, prod_core)
        sdk.link_entities("related", goal_active, seg_ent)
        sdk.link_entities("ownedBy", goal_active, team_rel)
        sdk.link_entities("ownedBy", epic_done, team_rel)
        sdk.link_entities("ownedBy", orphan_a, team_sec)
        _write_cypher(
            sdk,
            "MATCH (g:Object {id:$gid}) CREATE (tg:Tag {id:'tag_checkout', name:'checkout'}) "
            "MERGE (g)-[:TAGGED]->(tg)",
            {"gid": goal_active},
        )

        dec_focus = sdk.create_entity("event", "Approve canary vendor", eventKind="decision")["node"]["id"]
        sdk.link_entities("consideredIn", epic_done, dec_focus)
        sdk.link_entities("related", dec_focus, prod_core)

        # Verify read-only enforcement: any call through the write-capable query door
        # raises, while every Work Cascade read succeeds through ro_query.
        proj = sdk._get_proj()
        monkeypatch.setattr(proj, "g", _NoWriteDoorGraph(proj.g))

        # 1. Top-level group_by=goal (lazy: returns groups + unlinked tray, NOT grandchildren upfront)
        top = work_cascade_projection(sdk, group_by="goal", unlinked_limit=1, unlinked_offset=0)
        assert top["mode"] == "roots"
        assert top["group_by"] == "goal"
        assert "hasPart" in top["hierarchy_predicates"]
        assert len(top["groups"]) == 1
        g_row = top["groups"][0]
        assert g_row["id"] == goal_active
        # #7860 D5: Goal.goalState stays strictly independent from work progress counts
        assert g_row["goal_state"] == "active"
        assert g_row["work_progress"] == {"done": 1, "active": 1, "draft": 0, "total": 2}
        assert g_row["child_count"] == 1  # active-only default hides task_done_1
        assert g_row["has_children"] is True

        # Unlinked tray is collapsed by default, excludes nested orphan_child, and paginates
        assert top["unlinked"]["collapsed_by_default"] is True
        assert top["unlinked"]["label"] == "Not linked to any Goal"
        assert top["unlinked"]["total_count"] == 2
        assert len(top["unlinked"]["items"]) == 1
        assert top["unlinked"]["has_more"] is True
        page2 = work_cascade_projection(sdk, group_by="goal", unlinked_limit=1, unlinked_offset=1)
        seen_unlinked = {top["unlinked"]["items"][0]["id"], page2["unlinked"]["items"][0]["id"]}
        assert seen_unlinked == {orphan_a, orphan_b}
        assert orphan_child not in seen_unlinked

        # 2. Lazy parent_id expansion: Goal -> Epic -> (Active vs Drafts vs Completed)
        goal_kids_active = work_cascade_projection(sdk, parent_id=goal_active)
        assert [i["id"] for i in goal_kids_active["items"]] == [epic_done]
        goal_kids_with_done = work_cascade_projection(sdk, parent_id=goal_active, lifecycle="include_completed")
        assert {i["id"] for i in goal_kids_with_done["items"]} == {epic_done, task_done_1}
        done_row = next(i for i in goal_kids_with_done["items"] if i["id"] == task_done_1)
        assert done_row["is_done"] is True
        assert done_row["lifecycle_badge"] == "Done"

        epic_kids_active = work_cascade_projection(sdk, parent_id=epic_done)
        assert [i["id"] for i in epic_kids_active["items"]] == [task_active]
        epic_kids_drafts = work_cascade_projection(sdk, parent_id=epic_done, lifecycle="include_drafts")
        assert {i["id"] for i in epic_kids_drafts["items"]} == {task_active, task_draft}

        # 3. Root-pivot group_by=feature
        by_feat = work_cascade_projection(sdk, group_by="feature")
        assert by_feat["unlinked"]["label"] == "Not linked to any Feature"
        assert [f["id"] for f in by_feat["groups"]] == [feat_canary]
        feat_kids = work_cascade_projection(sdk, group_by="feature", parent_id=feat_canary)
        assert [i["id"] for i in feat_kids["items"]] == [epic_done]

        # 4. Focus Bar filtering across Work, Goals, Decisions (by entity ID, SKOS Tag, and Owner)
        by_prod = work_cascade_projection(sdk, product=prod_core, segment=seg_ent, owner=team_rel)
        assert [g["id"] for g in by_prod["groups"]] == [goal_active]
        assert by_prod["unlinked"]["total_count"] == 0

        by_tag = list_sense_making_goals(sdk, product="checkout")
        assert [g["id"] for g in by_tag["goals"]] == [goal_active]

        dec_by_prod = list_sense_making_decisions(sdk, product=prod_core)
        assert [d["decision_id"] for d in dec_by_prod["decisions"]] == [dec_focus]
        dec_miss = list_sense_making_decisions(sdk, owner=team_sec)
        assert dec_miss["decisions"] == []

        # 5. Focus Bar options summary exposed directly and via blueprint, respecting visibility
        opts = focus_bar_options(sdk, visibility=_DenySetPolicy({team_sec}))
        assert any(p["id"] == prod_core for p in opts["products"])
        assert any(p["label"] == "checkout" and p["source"] == "topic" for p in opts["products"])
        assert any(s["id"] == seg_ent for s in opts["segments"])
        assert any(o["id"] == team_rel for o in opts["owners"])
        assert not any(o["id"] == team_sec for o in opts["owners"])

        bp = business_model_blueprint(sdk)
        assert "focus_options" in bp
        assert any(p["id"] == prod_core for p in bp["focus_options"]["products"])

        # Visibility denial on parent_id fails closed
        with pytest.raises(sense_making.SenseMakingNotFoundError):
            work_cascade_projection(sdk, parent_id=orphan_a, visibility=_DenySetPolicy({orphan_a}))
    finally:
        sdk.close()


def test_work_cascade_work_kinds_and_filtered_parent_visibility(sdk_factory):
    """Non-work entities linked structurally are not counted as work; active work under a
    lifecycle-filtered parent or root stays reachable and is not mislabeled unlinked."""
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import work_cascade_projection

        goal = sdk.create_entity(
            "object", "Active Goal", objectKind="core:goal", goalState="active"
        )["node"]["id"]
        dec = sdk.create_entity("event", "Decision wired to goal", eventKind="decision")["node"]["id"]
        sdk.link_entities("addresses", dec, goal, direction="->")

        # A Goal whose only structural child is a Decision Event has zero work progress
        only_dec = work_cascade_projection(sdk, parent_id=goal)
        assert only_dec["total_count"] == 0
        assert only_dec["parent"]["work_progress"]["total"] == 0

        # Active task under a closed epic stays reachable (not orphaned by the hidden parent)
        closed_epic = sdk.create_entity(
            "object", "Closed Epic", objectKind="dev:epic", status="live", isClosed=True
        )["node"]["id"]
        active_task = sdk.create_entity(
            "object", "Active Task Under Closed Epic", objectKind="dev:issue", status="live"
        )["node"]["id"]
        sdk.link_entities("hasPart", closed_epic, active_task)
        sdk.link_entities("addresses", closed_epic, goal, direction="->")

        top = work_cascade_projection(sdk, group_by="goal")
        assert active_task in {i["id"] for i in top["unlinked"]["items"]}
        assert closed_epic not in {g["id"] for g in top["groups"]}

        # Active task linked to a lifecycle-filtered goal stays visible under that goal
        closed_goal = sdk.create_entity(
            "object", "Closed Goal", objectKind="core:goal", status="live", isClosed=True
        )["node"]["id"]
        task2 = sdk.create_entity(
            "object", "Active Task Under Closed Goal", objectKind="dev:issue", status="live"
        )["node"]["id"]
        sdk.link_entities("addresses", task2, closed_goal, direction="->")

        top2 = work_cascade_projection(sdk, group_by="goal")
        assert closed_goal in {g["id"] for g in top2["groups"]}
        assert task2 not in {i["id"] for i in top2["unlinked"]["items"]}
    finally:
        sdk.close()


@pytest.mark.anyio
@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion")
async def test_mcp_enriched_tools_work_routing_and_expanded_deep_links(tmp_path, monkeypatch):
    """MCP deep-link enrichment routes WorkItem/Project to #/map/work/ (not goals),
    enriches record_decision, search_knowledge, and graph_overview (choices/structure),
    respects visibility, and adds ZERO new MCP tools."""
    db_file = tmp_path / "mcp_w1b1.db"
    sdk = TortoiseSDK(db_path=str(db_file), namespace="test_w1b1_mcp")

    orig_sdk = mcp_server.sdk
    orig_cached = mcp_server._sdk
    monkeypatch.setattr(mcp_server, "sdk", sdk)
    monkeypatch.setattr(mcp_server, "_sdk", sdk)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://app.premiselabs.co")
    tok_mode = mcp_auth._transport_mode.set("stdio")
    tok_org = mcp_auth._current_org_id.set(None)
    tok_gid = mcp_auth._current_graph_id.set("prod-map")
    tok_gns = mcp_auth._current_graph_namespace.set("internal_ns_never_leak")

    try:
        # 0 new MCP tools: registry count untouched
        assert len(mcp_server.TOOL_REGISTRY) == 29

        # WorkItem & Project route to #/map/work/ on BOTH create and get
        ce_proj = await mcp_server._wrapped_call_tool(
            "tortoise_create_entity",
            {"type": "object", "name": "Zero-downtime Epic", "props": {"objectKind": "dev:epic"}},
        )
        proj_id = ce_proj.structured_content["node"]["id"]
        assert f"#/map/work/{proj_id}?graph=prod-map" in ce_proj.structured_content["workspace_url"]
        assert "internal_ns_never_leak" not in ce_proj.structured_content["workspace_url"]

        get_proj = await mcp_server._wrapped_call_tool("tortoise_get_entity", {"id": proj_id, "type": "entity"})
        assert f"#/map/work/{proj_id}?graph=prod-map" in get_proj.structured_content["workspace_url"]

        # tortoise_record_decision attaches a valid non-404 entity URL for the approval Event
        approver = sdk.create_entity("subject", "Lead Reviewer", subjectKind="core:NaturalPerson")["node"]["id"]
        artifact = sdk.create_entity("object", "Rollout Spec", objectKind="core:spec")["node"]["id"]
        claim = sdk.create_entity("point", "Canary probe passed staging", status="live")["node"]["id"]
        sdk._set_point_baseline(claim, 7.0, 3.0, source="set-by-author")
        rec_res = await mcp_server._wrapped_call_tool(
            "tortoise_record_decision",
            {"approver_id": approver, "artifact_id": artifact, "point_ids": [claim]},
        )
        assert not getattr(rec_res, "is_error", False)
        rec_sc = rec_res.structured_content or {}
        assert f"#/map/entity/{rec_sc['event_id']}?graph=prod-map" in rec_sc.get("workspace_url", "")

        # tortoise_search_knowledge attaches top visible entity URL
        search_res = await mcp_server._wrapped_call_tool(
            "tortoise_search_knowledge",
            {"query": "Canary probe passed staging", "mode": "hybrid"},
        )
        assert not getattr(search_res, "is_error", False)
        search_payload = search_res.structured_content or json.loads(search_res.content[0].text)
        assert "#/map/entity/" in search_payload.get("workspace_url", "")
        assert "?graph=prod-map" in search_payload.get("workspace_url", "")

        # tortoise_graph_overview: choices -> #/map/decisions, structure -> #/map/data-model, default summary untouched
        ov_struct = await mcp_server._wrapped_call_tool("tortoise_graph_overview", {"section": "structure"})
        struct_payload = ov_struct.structured_content or json.loads(ov_struct.content[0].text)
        assert struct_payload.get("workspace_url") == "https://app.premiselabs.co/#/map/data-model?graph=prod-map"

        ov_choices = await mcp_server._wrapped_call_tool("tortoise_graph_overview", {"section": "choices"})
        choices_payload = ov_choices.structured_content or json.loads(ov_choices.content[0].text)
        assert choices_payload.get("workspace_url") == "https://app.premiselabs.co/#/map/decisions?graph=prod-map"

        ov_default = await mcp_server._wrapped_call_tool("tortoise_graph_overview", {})
        default_payload = ov_default.structured_content or json.loads(ov_default.content[0].text)
        assert "workspace_url" not in default_payload
    finally:
        mcp_auth._transport_mode.reset(tok_mode)
        mcp_auth._current_org_id.reset(tok_org)
        mcp_auth._current_graph_id.reset(tok_gid)
        mcp_auth._current_graph_namespace.reset(tok_gns)
        mcp_server.sdk = orig_sdk
        mcp_server._sdk = orig_cached
        sdk.close()


def test_hosted_routes_work_focus_options_and_decisions_split(tmp_path, monkeypatch):
    """HTTP routes /v1/sense-making/work, /v1/sense-making/focus-options, and Focus/Logged-notes params on /goals & /decisions."""
    db_file = str(tmp_path / "sm_w1b1.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)
    org = {
        "org_id": "test_team_w1b1",
        "key_id": "k-w1b1",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": "test_team_w1b1",
        "scopes": ["graphs:read"],
        "legacy_full_access": False,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000002",
        "membership_role": "viewer",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }

    async def _override_org():
        return dict(org)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)

    seed = TortoiseSDK(db_path=db_file, namespace="test_team_w1b1")
    try:
        prod = seed.create_entity("object", "Checkout Product", objectKind="product-strategy:product")["node"]["id"]
        goal = seed.create_entity("object", "99.9% Uptime", objectKind="core:goal", goalState="active")["node"]["id"]
        epic = seed.create_entity("object", "Multi-AZ Failover", objectKind="dev:epic")["node"]["id"]
        seed.link_entities("addresses", epic, goal, direction="->")
        seed.link_entities("related", goal, prod)
        note = seed.create_entity("event", "PR auto-extracted note", eventKind="decision")["node"]["id"]
    finally:
        seed.close()

    try:
        r_work = client.get(f"/v1/sense-making/work?product={prod}")
        assert r_work.status_code == 200, r_work.text
        w_body = r_work.json()
        assert w_body["capabilities"]["can_write"] is False
        assert [g["id"] for g in w_body["groups"]] == [goal]
        assert "#/map/work" in (w_body.get("workspace_url") or "")

        r_kids = client.get(f"/v1/sense-making/work?parent_id={goal}")
        assert r_kids.status_code == 200, r_kids.text
        assert [i["id"] for i in r_kids.json()["items"]] == [epic]

        r_opts = client.get("/v1/sense-making/focus-options")
        assert r_opts.status_code == 200, r_opts.text
        assert any(p["id"] == prod for p in r_opts.json()["products"])

        r_dec_default = client.get("/v1/sense-making/decisions")
        assert r_dec_default.status_code == 200
        assert r_dec_default.json()["decisions"] == []
        assert r_dec_default.json()["logged_notes_count"] == 1

        r_dec_notes = client.get("/v1/sense-making/decisions?include_logged_notes=true")
        assert r_dec_notes.status_code == 200
        assert [d["decision_id"] for d in r_dec_notes.json()["decisions"]] == [note]
    finally:
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()
