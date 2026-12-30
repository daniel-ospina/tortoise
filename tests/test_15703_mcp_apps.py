from __future__ import annotations

import json

import pytest
from fastmcp.apps import UI_MIME_TYPE
from starlette.testclient import TestClient

from tortoise import mcp_auth, mcp_server, sense_making
from tortoise.sdk import TortoiseSDK
from tortoise.ui_bundles import load_ui_bundle


def _seed_calibrated_point(sdk: TortoiseSDK, content: str, *, kind: str = "statement", alpha: float = 8.0, beta: float = 2.0) -> str:
    res = sdk.create_entity("point", content, pointKind=kind)
    pid = res["node"]["id"]
    sdk._set_point_baseline(pid, alpha, beta, source="set-by-author")
    return pid


def _expected_served_bundle(bundle_name: str, origin: str = "") -> str:
    html = load_ui_bundle(bundle_name)
    meta = f'<meta name="tortoise-workspace-origin" content="{origin}" />'
    return html.replace('<meta name="viewport"', f"{meta}\n<meta name=\"viewport\"", 1)


@pytest.mark.anyio
@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat UI meta surface")
async def test_mcp_tool_ui_meta_and_resources_list_and_read(monkeypatch):
    monkeypatch.delenv("TORTOISE_DASHBOARD_URL", raising=False)
    tools = await mcp_server.mcp.list_tools()
    by_name = {t.name: t for t in tools}
    assert len(mcp_server.TOOL_REGISTRY) == 29
    assert len(by_name) in (26, 29)
    assert set(by_name).issubset({t.name for t in mcp_server.TOOL_REGISTRY})

    rank_tool = by_name["tortoise_rank_options"]
    assert (rank_tool.meta or {}).get("ui", {}).get("resourceUri") == "ui://tortoise/decision-card.html"

    get_tool = by_name["tortoise_get_entity"]
    assert (get_tool.meta or {}).get("ui", {}).get("resourceUri") == "ui://tortoise/goal-cascade-card.html"

    conf_tool = by_name["tortoise_check_confidence"]
    assert "ui" not in (conf_tool.meta or {})

    resources = await mcp_server.mcp.list_resources()
    res_by_uri = {str(r.uri): r for r in resources}
    assert "ui://tortoise/decision-card.html" in res_by_uri
    assert "ui://tortoise/goal-cascade-card.html" in res_by_uri

    for uri, bundle_name in (
        ("ui://tortoise/decision-card.html", "decision-card"),
        ("ui://tortoise/goal-cascade-card.html", "goal-cascade-card"),
    ):
        res_obj = res_by_uri[uri]
        assert res_obj.mime_type == UI_MIME_TYPE
        ui_meta = (res_obj.meta or {}).get("ui") or {}
        assert ui_meta.get("csp") == {
            "connectDomains": [],
            "resourceDomains": [],
            "frameDomains": [],
            "baseUriDomains": [],
        }
        read_res = await mcp_server.mcp.read_resource(uri)
        contents = getattr(read_res, "contents", None) or read_res
        first = contents[0]
        text = getattr(first, "content", None) or getattr(first, "text", None)
        # The served HTML carries the server-configured dashboard origin in a <meta>
        # (the card's allowlist authority is the served document, never the payload).
        assert text == _expected_served_bundle(bundle_name)

    # A configured custom / self-host dashboard origin is served in the meta.
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.com/team")
    read_res = await mcp_server.mcp.read_resource("ui://tortoise/decision-card.html")
    contents = getattr(read_res, "contents", None) or read_res
    first = contents[0]
    text = getattr(first, "content", None) or getattr(first, "text", None)
    assert text == _expected_served_bundle("decision-card", origin="https://dash.example.com")


def test_http_app_resource_access_and_deleg0_rejection(tmp_path, monkeypatch):
    reg_db = tmp_path / "reg.db"
    reg_sdk = TortoiseSDK(db_path=str(reg_db), namespace="test_reg_ns")
    read_org = {
        "org_id": "org-ui-test",
        "key_id": "k-read",
        "tier": "pro",
        "scopes": ["graphs:read"],
        "delegation_depth": 1,
        "graph_id": None,
        "graph_namespace": "team_org_ui",
    }
    deleg0_org = {
        "org_id": "org-ui-test",
        "key_id": "k-deleg0",
        "tier": "pro",
        "scopes": ["keys:manage"],
        "delegation_depth": 0,
    }
    limits = {"max_graph_nodes": 10000, "max_users_per_team": 10, "max_graphs_per_team": 5}

    monkeypatch.setattr(
        reg_sdk,
        "_apikey_verify",
        lambda token: (
            {**read_org, "limits": limits}
            if token == "tt_read_only"
            else ({**deleg0_org, "limits": limits} if token == "tt_deleg0_nodata" else None)
        ),
    )

    try:
        http_app = mcp_server.create_http_app(auth_mode="tenant", _registry_sdk=reg_sdk)
        with TestClient(http_app) as client:
            headers_base = {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
            denied = client.post(
                "/",
                headers={**headers_base, "Authorization": "Bearer tt_deleg0_nodata"},
                json={"jsonrpc": "2.0", "id": 1, "method": "resources/list", "params": {}},
            )
            assert denied.status_code == 403

            init_r = client.post(
                "/",
                headers={**headers_base, "Authorization": "Bearer tt_read_only"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test-client", "version": "1.0"},
                    },
                },
            )
            assert init_r.status_code == 200, init_r.text
            sid = init_r.headers.get("mcp-session-id")
            sess_headers = {**headers_base, "Authorization": "Bearer tt_read_only"}
            if sid:
                sess_headers["mcp-session-id"] = sid

            client.post(
                "/",
                headers=sess_headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            )
            read_r = client.post(
                "/",
                headers=sess_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "resources/read",
                    "params": {"uri": "ui://tortoise/decision-card.html"},
                },
            )
            assert read_r.status_code == 200, read_r.text
            assert "Tortoise Decision Card" in read_r.text
    finally:
        reg_sdk.close()


@pytest.mark.anyio
@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat tool dispatch")
async def test_mcp_dispatch_enrichment_deep_links_polymorphism_and_errors(tmp_path, monkeypatch):
    db_file = tmp_path / "mcp_ui.db"
    sdk = TortoiseSDK(db_path=str(db_file), namespace="test_team_mcp_ui")

    orig_sdk = mcp_server.sdk
    orig_cached = mcp_server._sdk
    monkeypatch.setattr(mcp_server, "sdk", sdk)
    monkeypatch.setattr(mcp_server, "_sdk", sdk)
    monkeypatch.delenv("TORTOISE_DASHBOARD_URL", raising=False)
    monkeypatch.setattr(sense_making, "_DEFAULT_HOSTED_DASHBOARD_URL", "")
    # Isolate dispatch ContextVars
    tok_mode = mcp_auth._transport_mode.set("stdio")
    tok_org = mcp_auth._current_org_id.set(None)
    tok_gid = mcp_auth._current_graph_id.set(None)
    tok_gns = mcp_auth._current_graph_namespace.set(None)

    try:
        goal_id = sdk.create_entity("object", "Zero downtime migrations", objectKind="core:goal")["node"]["id"]
        claim_id = _seed_calibrated_point(sdk, "Blue-green cutover avoids lock contention")
        sdk.link_entities("supports", claim_id, goal_id, operator=True, direction="->")

        dec_id = sdk.create_entity("event", "Choose DB rollout plan", eventKind="decision")["node"]["id"]
        opt_id = sdk.create_entity("object", "Dual-write cutover", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt_id, dec_id)
        sdk.link_entities("supports", claim_id, opt_id, operator=True, direction="->")

        # 1. Self-host unconfigured stdio: zero workspace_url in text/structured_content, UI meta intact
        stdio_res = await mcp_server._wrapped_call_tool("tortoise_rank_options", {"decision": dec_id})
        assert not getattr(stdio_res, "is_error", False)
        assert "workspace_url" not in (stdio_res.structured_content or {})
        text_json = json.loads(stdio_res.content[0].text)
        assert "workspace_url" not in text_json
        assert text_json["decision_id"] == dec_id
        assert stdio_res.meta["tortoise"]["server_code"]
        assert stdio_res.meta["ui"]["kind"] == "decision_ranking"
        assert stdio_res.meta["ui"]["workspaceUrl"] is None

        # 2. Configured hosted URL + custom graph: uses control-plane graph_id, NEVER internal namespace
        monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://tortoise.premiselabs.co/team")
        t_gid = mcp_auth._current_graph_id.set("eng-roadmap")
        t_gns = mcp_auth._current_graph_namespace.set("ns_secret_internal_123")
        try:
            hosted_rank = await mcp_server._wrapped_call_tool("tortoise_rank_options", {"decision": dec_id})
            rank_payload = hosted_rank.structured_content
            assert "workspace_url" in rank_payload
            assert "#/map/decisions/" in rank_payload["workspace_url"]
            assert "?graph=eng-roadmap" in rank_payload["workspace_url"]
            assert "ns_secret_internal_123" not in rank_payload["workspace_url"]
            assert json.loads(hosted_rank.content[0].text)["workspace_url"] == rank_payload["workspace_url"]
            assert hosted_rank.meta["ui"]["workspaceUrl"] == rank_payload["workspace_url"]
            # No payload-carried origin: the card's allowlist comes from the served
            # document's server-injected meta, so a payload cannot authorize its own origin.
            assert "workspace_origin" not in rank_payload
            assert "workspaceOrigin" not in hosted_rank.meta["ui"]
            assert "workspace_origin" not in json.loads(hosted_rank.content[0].text)

            # Custom / self-host dashboard origin is emitted verbatim in the deep link
            monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.com/team")
            custom_rank = await mcp_server._wrapped_call_tool("tortoise_rank_options", {"decision": dec_id})
            assert custom_rank.structured_content["workspace_url"].startswith("https://dash.example.com/team/#/map/decisions/")
            assert "workspace_origin" not in custom_rank.structured_content
            monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://tortoise.premiselabs.co/team")

            # Polymorphic tortoise_get_entity: Goal -> goal_cascade (#/map/goals/)
            goal_res = await mcp_server._wrapped_call_tool("tortoise_get_entity", {"id": goal_id, "type": "entity"})
            assert goal_res.meta["ui"]["kind"] == "goal_cascade"
            assert "#/map/goals/" in goal_res.structured_content["workspace_url"]

            # Polymorphic tortoise_get_entity: Project / WorkItem -> #/map/work/
            proj_res = await mcp_server._wrapped_call_tool("tortoise_get_entity", {"id": opt_id, "type": "entity"})
            assert "#/map/work/" in proj_res.structured_content["workspace_url"]

            # Polymorphic tortoise_get_entity: Plain Claim -> entity_summary
            claim_res = await mcp_server._wrapped_call_tool("tortoise_get_entity", {"id": claim_id, "type": "point"})
            assert claim_res.meta["ui"]["kind"] == "entity_summary"
            assert "#/map/entity/" in claim_res.structured_content["workspace_url"]

            # List-returning arm (type='events') -> skipped cleanly, no crash
            events_res = await mcp_server._wrapped_call_tool("tortoise_get_entity", {"id": "events", "type": "events"})
            assert not getattr(events_res, "is_error", False)
            assert "ui" not in (events_res.meta or {})

            # Write tools receive deep link cleanly without touching handler bodies
            wq_res = await mcp_server._wrapped_call_tool(
                "tortoise_write_question",
                {"options": ["EU Edge", "US Edge"], "evidence": ["70% of traffic is EU"], "choice": 0},
            )
            assert "#/map/decisions/" in (wq_res.structured_content or {}).get("workspace_url", "")
            ce_res = await mcp_server._wrapped_call_tool(
                "tortoise_create_entity",
                {"type": "object", "name": "Edge POP expansion", "props": {"objectKind": "core:goal"}},
            )
            assert "#/map/goals/" in (ce_res.structured_content or {}).get("workspace_url", "")
            ce_work = await mcp_server._wrapped_call_tool(
                "tortoise_create_entity",
                {"type": "object", "name": "Edge POP task", "props": {"objectKind": "core:WorkItem"}},
            )
            assert "#/map/work/" in (ce_work.structured_content or {}).get("workspace_url", "")

            # Error/refusal result attaches ZERO meta.ui and zero workspace_url
            err_res = await mcp_server._wrapped_call_tool("tortoise_rank_options", {"decision": "nonexistent-dec-999"})
            assert "ui" not in (err_res.meta or {})
            assert "workspace_url" not in (err_res.structured_content or {})
        finally:
            mcp_auth._current_graph_id.reset(t_gid)
            mcp_auth._current_graph_namespace.reset(t_gns)
    finally:
        mcp_auth._transport_mode.reset(tok_mode)
        mcp_auth._current_org_id.reset(tok_org)
        mcp_auth._current_graph_id.reset(tok_gid)
        mcp_auth._current_graph_namespace.reset(tok_gns)
        mcp_server.sdk = orig_sdk
        mcp_server._sdk = orig_cached
        sdk.close()


@pytest.mark.anyio
@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat tool dispatch")
async def test_mcp_selfhost_org_and_fail_closed_visibility(tmp_path, monkeypatch):
    from tortoise import sense_making_routes

    db_file = tmp_path / "mcp_ui_sec.db"
    sdk = TortoiseSDK(db_path=str(db_file), namespace="test_team_mcp_sec")

    monkeypatch.setattr(mcp_server, "sdk", sdk)
    monkeypatch.setattr(mcp_server, "_sdk", sdk)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
    monkeypatch.setattr(mcp_auth, "_get_org_sdk", lambda: sdk)
    monkeypatch.delenv("TORTOISE_DASHBOARD_URL", raising=False)
    tok_mode = mcp_auth._transport_mode.set("http")
    tok_gid = mcp_auth._current_graph_id.set(None)
    tok_gns = mcp_auth._current_graph_namespace.set(None)
    tok_org = mcp_auth._current_org_id.set(mcp_auth.SELFHOST_ORG_ID)

    try:
        dec_id = sdk.create_entity("event", "Selfhost decision", eventKind="decision")["node"]["id"]
        opt_id = sdk.create_entity("object", "Option One", objectKind="core:Project")["node"]["id"]
        claim_id = _seed_calibrated_point(sdk, "Evidence claim")
        sdk.link_entities("consideredIn", opt_id, dec_id)
        sdk.link_entities("supports", claim_id, opt_id, operator=True, direction="->")

        # 1. SELFHOST_ORG_ID must NOT emit hosted app.premiselabs.co links when unconfigured
        sh_res = await mcp_server._wrapped_call_tool("tortoise_rank_options", {"decision": dec_id})
        assert not getattr(sh_res, "is_error", False)
        assert "workspace_url" not in (sh_res.structured_content or {})
        assert sh_res.meta["ui"]["workspaceUrl"] is None

        # 2. Hosted org + failing visibility resolver must FAIL CLOSED (omit _meta.ui and workspace_url)
        def _boom(_org):
            raise RuntimeError("visibility service unavailable")

        monkeypatch.setattr(sense_making_routes, "_resolve_read_visibility", _boom)
        t_hosted = mcp_auth._current_org_id.set("team_hosted_fail")
        try:
            fail_res = await mcp_server._wrapped_call_tool("tortoise_rank_options", {"decision": dec_id})
            assert not getattr(fail_res, "is_error", False)
            assert "ui" not in (fail_res.meta or {})
            assert "workspace_url" not in (fail_res.structured_content or {})
        finally:
            mcp_auth._current_org_id.reset(t_hosted)
    finally:
        mcp_auth._current_org_id.reset(tok_org)
        mcp_auth._current_graph_id.reset(tok_gid)
        mcp_auth._current_graph_namespace.reset(tok_gns)
        mcp_auth._transport_mode.reset(tok_mode)
        sdk.close()
