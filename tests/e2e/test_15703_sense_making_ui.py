from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from collections.abc import Generator
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import Browser, expect

if not os.environ.get("RUN_DASHBOARD_E2E"):
    pytest.skip("dashboard e2e: opt-in via RUN_DASHBOARD_E2E=1", allow_module_level=True)

from tests.e2e.auth.bff_test_helpers import ensure_dashboard_dist
from tortoise import hosted_api as ha
from tortoise import mcp_server
from tortoise.sdk import TortoiseSDK

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DIST_DIR = REPO_ROOT / "website" / "apps" / "dashboard" / "dist"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_calibrated(sdk: TortoiseSDK, text: str, *, kind: str = "statement", alpha: float = 8.0, beta: float = 2.0) -> str:
    pid = sdk.create_entity("point", text, pointKind=kind)["node"]["id"]
    sdk._set_point_baseline(pid, alpha, beta, source="set-by-author")
    return pid


@pytest.fixture()
def e2e_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[dict, None, None]:
    # Same contract as the sibling dashboard e2e suites: build (mtime-cached)
    # rather than rely on a tracked dist, and fail loudly if the toolchain is absent.
    ensure_dashboard_dist()
    if not (DIST_DIR / "index.html").is_file():
        pytest.fail(f"Dashboard dist missing at {DIST_DIR} — run `npm run build` in website/apps/dashboard")

    db_file = str(tmp_path / "e2e_sm.db")
    role_state = {"role": "owner", "org_id": "team-e2e-sm", "graph_ns": "team_e2e_sm"}
    test_limits = {"max_users_per_team": 25, "max_graphs_per_team": 10, "max_graph_nodes": 50000}

    # Keep one persistent embedded FalkorDB client per E2E namespace and serialize offloads
    # so concurrent browser requests never close/unlink the shared redislite socket mid-flight.
    orig_close = TortoiseSDK.close
    shared_sdk = TortoiseSDK(db_path=db_file, namespace=role_state["graph_ns"])
    day1_sdk = TortoiseSDK(db_path=db_file, namespace="test_team_e2e_day1")
    day1_dec_sdk = TortoiseSDK(db_path=db_file, namespace="test_team_e2e_day1_dec")
    shared_sdk._get_proj()
    day1_sdk._get_proj()
    day1_dec_sdk._get_proj()
    dec_only_id = day1_dec_sdk.create_entity("event", "Choose telemetry sink", eventKind="decision")["node"]["id"]
    dec_opt_1 = day1_dec_sdk.create_entity("object", "ClickHouse", objectKind="core:Project")["node"]["id"]
    dec_opt_2 = day1_dec_sdk.create_entity("object", "BigQuery", objectKind="core:Project")["node"]["id"]
    day1_dec_sdk.link_entities("consideredIn", dec_opt_1, dec_only_id)
    day1_dec_sdk.link_entities("consideredIn", dec_opt_2, dec_only_id)

    sdk_map = {
        ("team-e2e-sm", None): shared_sdk,
        ("team-e2e-day1", None): day1_sdk,
        ("team-e2e-day1", "g_dec_only"): day1_dec_sdk,
    }
    e2e_sdk_lock = threading.Lock()

    async def _noop_async(*_a, **_kw):
        return None

    async def _serialized_offload(fn, op="", **_kw):
        import anyio

        def _locked():
            with e2e_sdk_lock:
                return fn()

        return await anyio.to_thread.run_sync(_locked)

    async def _fake_resolve_graph_ns(org_id: str, graph_id: str) -> str | None:
        if org_id == "team-e2e-day1" and graph_id == "g_dec_only":
            return "test_team_e2e_day1_dec"
        return None

    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.com")
    monkeypatch.setattr(ha, "_resolve_graph_data_namespace", _fake_resolve_graph_ns)
    monkeypatch.setattr(
        ha,
        "_data_sdk",
        lambda org, attach_projection=False: sdk_map.get((org.get("org_id"), org.get("graph_id")))
        or sdk_map.get((org.get("org_id"), None), shared_sdk),
    )
    monkeypatch.setattr(shared_sdk, "close", lambda: None)
    monkeypatch.setattr(day1_sdk, "close", lambda: None)
    monkeypatch.setattr(day1_dec_sdk, "close", lambda: None)
    monkeypatch.setattr(ha, "_cp_offload", _serialized_offload)
    monkeypatch.setattr(ha, "_graph_offload", _serialized_offload)
    monkeypatch.setattr(ha, "_read_offload", _serialized_offload)
    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_async)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_async_audit", _noop_async)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    async def _fake_org_dep(request: Request):
        return {
            "org_id": role_state["org_id"],
            "key_id": None,
            "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000001",
            "tier": "pro",
            "graph_id": None,
            "graph_namespace": role_state["graph_ns"],
            "membership_role": role_state["role"],
            "limits": test_limits,
        }

    orig_override = ha.app.dependency_overrides.get(ha.get_current_org_session_ungated)
    ha.app.dependency_overrides[ha.get_current_org_session_ungated] = _fake_org_dep

    # Seed realistic live-FalkorDB sense-making fixture using persistent shared_sdk
    sdk = shared_sdk
    parent_goal = sdk.create_entity("object", "Platform Reliability 2027", objectKind="core:goal")["node"]["id"]
    root_goal = sdk.create_entity("object", "Zero-downtime releases", objectKind="core:goal")["node"]["id"]
    sdk.link_entities("hasPart", parent_goal, root_goal)

    child_init = sdk.create_entity("object", "Automated canary gates", objectKind="core:Project")["node"]["id"]
    sdk.link_entities("IMPL", child_init, root_goal, direction="->", operator=True, label="addresses")
    grand_task = sdk.create_entity("object", "Add rollout webhook", objectKind="core:WorkItem")["node"]["id"]
    sdk.link_entities("hasPart", child_init, grand_task)

    draft_child = sdk.create_entity("object", "Shadow traffic replay", objectKind="core:Project", status="draft")["node"]["id"]
    sdk.link_entities("IMPL", draft_child, root_goal, direction="->", operator=True, label="addresses")

    related_doc = sdk.create_entity("object", "Legacy runbook", objectKind="core:Project")["node"]["id"]
    sdk.link_entities("related", root_goal, related_doc)

    unmeasured_goal = sdk.create_entity("object", "Unmeasured Objective", objectKind="core:goal")["node"]["id"]

    xss_title = '<script>window.__smXss=1</script><img src=x onerror="window.__smXss=2">Safe goal'
    xss_goal = sdk.create_entity("object", xss_title, objectKind="core:goal")["node"]["id"]

    # Seed open Decision with weighted evidence + mitigation + goal link
    dec_id = sdk.create_entity("event", "Pick canary controller", eventKind="decision")["node"]["id"]
    opt_a = sdk.create_entity("object", "Argo Rollouts", objectKind="core:Project")["node"]["id"]
    opt_b = sdk.create_entity("object", "Manual nginx", objectKind="core:Project")["node"]["id"]
    sdk.link_entities("consideredIn", opt_a, dec_id)
    sdk.link_entities("consideredIn", opt_b, dec_id)
    sdk.link_entities("addresses", opt_a, root_goal, direction="->")

    sup_claim = _seed_calibrated(sdk, "Automated rollback cuts MTTR by 60%", alpha=9.0, beta=1.0)
    ref_claim = _seed_calibrated(sdk, "Requires CRD upgrade across clusters", alpha=7.0, beta=3.0)
    sub_claim = _seed_calibrated(sdk, "Webhook latency spikes under burst load", alpha=7.0, beta=3.0)
    sdk.link_entities("supports", sup_claim, opt_a, operator=True, direction="->")
    sdk.link_entities("refutes", ref_claim, opt_b, operator=True, direction="->")
    sdk.link_entities("refutes", sub_claim, sup_claim, operator=True, direction="->")

    # Seed a 0-option recorded Decision with a long title, distinct content, and a direct claim
    zero_opt_dec = sdk.create_entity(
        "event",
        "The lane job prefix name repair was applied across orchestrators to avoid cross-run collisions",
        eventKind="decision",
    )["node"]["id"]
    from operator import methodcaller

    methodcaller(
        "query",
        "MATCH (e:Event {eventId:$did}) SET e.content=$c",
        params={"did": zero_opt_dec, "c": "Return None instead of raising ValueError when cursor validation fails."},
    )(sdk._get_proj().g)
    zero_opt_claim = _seed_calibrated(sdk, "Legacy worker scripts still assume non-empty prefix", alpha=7.0, beta=3.0)
    sdk.link_entities("refutes", zero_opt_claim, zero_opt_dec, operator=True, direction="->")

    # Seed realistic Object/Subject business-model topology for Unified Search & Model View
    svc_api = sdk.create_entity("object", "Checkout API", objectKind="dev:api")["node"]["id"]
    db_orders = sdk.create_entity("object", "Orders DB", objectKind="dev:database")["node"]["id"]
    team_plat = sdk.create_entity("subject", "Platform Engineering", subjectKind="core:Team")["node"]["id"]
    arch_dec = sdk.create_entity("event", "Adopt circuit breaker for Checkout API", eventKind="decision")["node"]["id"]
    sdk.link_entities("dependsOn", svc_api, db_orders)
    sdk.link_entities("ownedBy", svc_api, team_plat)
    sdk.link_entities("related", svc_api, root_goal)
    sdk.link_entities("consideredIn", svc_api, arch_dec)

    # Seed planning cycle, dated work with non-blocking drift advisory, dependency arrow & unscheduled item (#17153)
    planning_cycle = sdk.create_entity(
        "object",
        "Q1 2027",
        objectKind="product-strategy:planningCycle",
        validFrom="2027-01-01",
        validTo="2027-03-31",
    )["node"]["id"]
    unsched_work = sdk.create_entity("object", "Backfill webhook logs", objectKind="core:WorkItem")["node"]["id"]
    sdk.link_entities("hasPart", planning_cycle, child_init)
    sdk.link_entities("hasPart", planning_cycle, grand_task)
    sdk.update_knowledge(grand_task, validFrom="2027-02-01", validTo="2027-04-20")
    sdk.link_entities("ownedBy", child_init, team_plat)
    sdk.link_entities("ownedBy", grand_task, team_plat)
    dep_blocker = sdk.create_entity(
        "object", "Verify canary metrics", objectKind="pm:card", validFrom="2027-01-10", validTo="2027-02-05"
    )["node"]["id"]
    dep_blocked = sdk.create_entity(
        "object", "Promote canary to 100%", objectKind="pm:card", validFrom="2027-02-06", validTo="2027-03-10"
    )["node"]["id"]
    sdk.link_entities("hasPart", planning_cycle, dep_blocker)
    sdk.link_entities("hasPart", planning_cycle, dep_blocked)
    sdk.link_entities("ownedBy", dep_blocker, team_plat)
    sdk.link_entities("ownedBy", dep_blocked, team_plat)
    sdk.link_entities("blocks", dep_blocker, dep_blocked, direction="->")

    wrapper = FastAPI()

    @wrapper.get("/api/session")
    async def api_session():
        return {
            "user": {"id": "9f2c1a40-0000-4a00-8000-000000000001", "email": "e2e@premise-labs.dev", "displayName": "E2E User"},
            "expiresAt": int(time.time()) + 3600,
        }

    @wrapper.get("/api/v1/organizations")
    async def api_orgs():
        return [{"org_id": role_state["org_id"], "name": "E2E Org"}]

    @wrapper.get("/api/v1/team")
    async def api_team():
        return {"org_id": role_state["org_id"], "org_name": "E2E Org", "tier": "pro", "anon": False, "graph_ready": True, "point_count": 8}

    @wrapper.get("/api/v1/graphs")
    async def api_graphs():
        if role_state["org_id"] == "team-e2e-day1":
            return [
                {"graph_id": "default", "name": "Default", "kind": "default"},
                {"graph_id": "g_dec_only", "name": "Architecture Decisions", "kind": "custom"},
            ]
        return [{"graph_id": "default", "name": "Default", "is_default": True}]

    @wrapper.get("/api/v1/onboarding/state")
    async def api_onboarding():
        return {"onboarding": {"onboarding_complete": True}}

    @wrapper.get("/api/v1/user/identity")
    async def api_identity():
        return {"methods": [], "login_methods": 0, "keys_tier": 0, "banner": {"show": False}}

    @wrapper.get("/api/v1/team/keys")
    async def api_keys():
        return []

    @wrapper.get("/api/v1/sessions")
    async def api_sessions():
        return []

    @wrapper.get("/api/v1/team/alerts")
    async def api_alerts():
        return []

    @wrapper.get("/api/v1/backups")
    async def api_backups():
        return {"backups": []}

    @wrapper.get("/api/v1/graphs/{gid}/backups")
    async def api_graph_backups(gid: str):
        return {"backups": []}

    @wrapper.get("/api/v1/organizations/{org_id}/members")
    async def api_members(org_id: str):
        return []

    @wrapper.get("/_test/mcp-app-frame")
    async def mcp_app_frame():
        # Serve through the production helper: the deployment's configured origin is
        # injected into the document's <meta>, never taken from the payload.
        html = mcp_server._ui_bundle_with_configured_origin("decision-card")
        return HTMLResponse(
            content=html,
            headers={
                "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'",
            },
        )

    @wrapper.get("/_test/mcp-app-host")
    async def mcp_app_host():
        host_html = """<!doctype html>
<html><body>
<iframe id="app-frame" src="/_test/mcp-app-frame" style="width:100%;height:360px;border:0;"></iframe>
<script>
const frame = document.getElementById('app-frame');
window.addEventListener('message', (ev) => {
  if (ev.data && ev.data.method === 'ui/notifications/initialized') {
    frame.contentWindow.postMessage({
      jsonrpc: '2.0',
      method: 'ui/notifications/tool-result',
      params: {
        _meta: {
          ui: {
            kind: 'decision_ranking',
            decision: { id: 'dec-csp', title: '<img src=x onerror="window.__mcpXss=1">Live Decision Card' },
            options: [
              { id: 'opt-csp', option_id: 'opt-csp', rank: 1, title: 'Canary Cutover', ep_state: 'measured', belief_label: '88% scenario confidence', signal_label: 'Strong weighted support' }
            ],
            workspaceUrl: 'https://dash.example.com/#/map/decision/dec-csp'
          }
        },
        structuredContent: {
          decision_id: 'dec-csp',
          workspace_url: 'https://dash.example.com/#/map/decision/dec-csp'
        }
      }
    }, '*');
  }
});
</script>
</body></html>"""
        return HTMLResponse(host_html)

    # Mount the real hosted_api app under /api so /api/v1/sense-making/*, /relations/*, /decisions/* run natively!
    wrapper.mount("/api", ha.app)
    wrapper.mount("/", StaticFiles(directory=str(DIST_DIR), html=True), name="dashboard")

    port = _free_port()
    config = uvicorn.Config(wrapper, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "E2E server failed to start"

    try:
        yield {
            "base_url": f"http://127.0.0.1:{port}",
            "sdk": shared_sdk,
            "role_state": role_state,
            "parent_goal": parent_goal,
            "root_goal": root_goal,
            "child_init": child_init,
            "draft_child": draft_child,
            "unmeasured_goal": unmeasured_goal,
            "xss_goal": xss_goal,
            "dec_id": dec_id,
            "zero_opt_dec": zero_opt_dec,
            "unsched_work": unsched_work,
        }
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        orig_close(day1_dec_sdk)
        orig_close(day1_sdk)
        orig_close(shared_sdk)
        if orig_override is None:
            ha.app.dependency_overrides.pop(ha.get_current_org_session_ungated, None)
        else:
            ha.app.dependency_overrides[ha.get_current_org_session_ungated] = orig_override


def test_sense_making_goal_cascade_decision_graph_readonly_xss_and_strict_csp(browser: Browser, e2e_server: dict) -> None:
    base_url = e2e_server["base_url"]
    root_goal = e2e_server["root_goal"]
    dec_id = e2e_server["dec_id"]
    zero_opt_dec = e2e_server["zero_opt_dec"]
    unmeasured_goal = e2e_server["unmeasured_goal"]
    xss_goal = e2e_server["xss_goal"]
    role_state = e2e_server["role_state"]
    shot_dir = Path(os.environ["SM_E2E_SCREENSHOT_DIR"]) if os.environ.get("SM_E2E_SCREENSHOT_DIR") else None

    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    console_errors: list[str] = []
    page_errors: list[str] = []
    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    try:
        # ── Scenario 0: Default All-Goals Overview landing & single-row toolbar ──
        page.goto(f"{base_url}/#/map", wait_until="domcontentloaded", timeout=20_000)
        expect(page.locator(".sm-breadcrumbs").get_by_text("Goal Mind Map (4)", exact=True)).to_be_visible(timeout=15_000)
        expect(page.get_by_role("article", name="Platform Reliability 2027")).to_be_visible()
        expect(page.get_by_role("article", name="Zero-downtime releases")).to_be_visible()
        overview_toolbar = page.locator(".sm-map-toolbar").bounding_box()
        assert overview_toolbar and overview_toolbar["height"] < 68, f"Toolbar wrapped on All-Goals view: {overview_toolbar}"
        if shot_dir:
            shot_dir.mkdir(parents=True, exist_ok=True)
            page.wait_for_timeout(300)
            page.screenshot(path=str(shot_dir / "verify_all_goals.png"))

        page.get_by_role("button", name="Zoom into Zero-downtime releases").click()
        expect(page.get_by_role("button", name="← All goals (4)")).to_be_visible(timeout=15_000)
        page.get_by_role("button", name="← All goals (4)").click()
        expect(page.locator(".sm-breadcrumbs").get_by_text("Goal Mind Map (4)", exact=True)).to_be_visible(timeout=15_000)

        # ── Scenario 1: Goal Cascade Journey ──────────────────────────────────
        page.goto(f"{base_url}/#/map/goal/{root_goal}", wait_until="domcontentloaded", timeout=20_000)
        expect(page.get_by_role("heading", name="Zero-downtime releases")).to_be_visible(timeout=15_000)
        expect(page.get_by_text("Automated canary gates")).to_be_visible()
        # Draft children are requested (include_drafts=true) and publishable from the map
        expect(page.get_by_text("Shadow traffic replay")).to_be_visible(timeout=10_000)
        page.get_by_role("button", name="Publish").click()
        expect(page.get_by_text("Shadow traffic replay")).to_be_visible(timeout=10_000)
        expect(page.get_by_role("button", name="Publish")).to_have_count(0, timeout=10_000)
        expect(page.get_by_text("Status:").first).to_be_visible()
        expect(page.get_by_text("Measurement:").first).to_be_visible()
        expect(page.get_by_text("Confidence:").first).to_be_visible()

        # Zero backend jargon on the rendered map
        body_text = page.locator("main").inner_text()
        for bad_term in ("measuredBy", "hasTarget", "challenges", "opposes"):
            assert bad_term not in body_text, f"Unexpected backend/banned term on Map UI: {bad_term}"

        # Create Indicator + Target on root goal via Pinned Side Inspector
        page.get_by_role("region", name="Focal goal").click()
        page.get_by_role("button", name="+ Add target").click()
        page.get_by_label("Indicator name").fill("Latency p95")
        page.get_by_label("Threshold").fill("200")
        page.get_by_role("button", name="Save target").click()
        expect(page.get_by_text("Latency p95").first).to_be_visible(timeout=10_000)

        # Inline rename root goal inside Pinned Side Inspector
        page.get_by_role("button", name="Rename").first.click()
        page.get_by_label("Edit entity title").fill("Zero-downtime releases v2")
        page.get_by_role("button", name="Save").click()
        expect(page.get_by_role("heading", name="Zero-downtime releases v2").first).to_be_visible(timeout=10_000)

        # Open Related on canvas, inspect Related card, promote to composer, and open History
        page.get_by_role("button", name="Related (2)").click()
        expect(page.get_by_role("article", name="Checkout API")).to_be_visible()
        expect(page.get_by_role("article", name="Legacy runbook")).to_be_visible()
        page.get_by_role("article", name="Legacy runbook").click()
        page.get_by_role("button", name="Promote").click()
        expect(page.get_by_role("radiogroup", name="Allowed relationships")).to_be_visible(timeout=10_000)
        page.get_by_role("button", name="Close").first.click()
        page.get_by_role("region", name="Focal goal").click()
        page.get_by_role("button", name="Sources & History").first.click()
        expect(page.get_by_label("Sources and History")).to_be_visible(timeout=10_000)

        # Zoom into child initiative & see pinned Parent goals bar
        page.get_by_role("button", name="Zoom into Automated canary gates").click()
        expect(page.get_by_role("button", name="↑ Zero-downtime releases v2")).to_be_visible(timeout=10_000)

        # Exercise live ConnectComposer search + Pick on map (GET /api/v1/sense-making/search returns {items})
        page.get_by_role("button", name="+ Connect").first.click()
        expect(page.get_by_role("button", name="Pick on map")).to_be_visible()
        page.get_by_placeholder("Search existing knowledge to connect...").fill("runbook")
        expect(page.get_by_label("Search matches").get_by_role("button", name="Legacy runbook")).to_be_visible(timeout=10_000)
        page.get_by_label("Search matches").get_by_role("button", name="Legacy runbook").click()
        expect(page.get_by_role("radiogroup", name="Allowed relationships")).to_be_visible(timeout=10_000)
        page.get_by_role("button", name="Close").first.click()

        # ── Scenario 2: Decision Argument Graph, Depth-2 Sub-Claim, Mitigation & Promote ──
        page.goto(f"{base_url}/#/map/decision/{dec_id}", wait_until="domcontentloaded", timeout=20_000)
        expect(page.get_by_role("heading", name="Pick canary controller")).to_be_visible(timeout=15_000)
        expect(page.get_by_role("heading", name="Argo Rollouts")).to_be_visible()
        expect(page.get_by_text("Webhook latency spikes under burst load")).to_be_visible()

        dec_text = page.locator("main").inner_text()
        assert "+1/-0" not in dec_text and "+2/-1" not in dec_text

        # Mitigate relevance on supporting line via on-edge '+' control
        page.get_by_role("button", name="Adjust relevance").first.click()
        page.get_by_placeholder("e.g. Regional DNS TTL adds 45s delay").fill("Staging metrics lag 30s")
        page.get_by_role("button", name="Save relevance adjustment").click()
        expect(page.locator(".sm-node-mitigation").get_by_text("Staging metrics lag 30s")).to_be_visible(timeout=10_000)

        # Choose & promote option to goal -> navigates back to Goal Cascade Map
        page.get_by_role("button", name="Choose").first.click()
        expect(page.get_by_text("Chosen")).to_be_visible(timeout=10_000)
        page.get_by_role("button", name="Create Initiative under Goal →").click()
        expect(page).to_have_url(re.compile(rf"#/map/goals/{re.escape(root_goal)}"), timeout=10_000)
        expect(page.get_by_role("region", name="Focal goal").get_by_role("heading", name="Zero-downtime releases v2")).to_be_visible(timeout=10_000)

        # ── Scenario 2b: Zero-option Decision Event via Unified Map Search ────
        search_box = page.get_by_role("combobox", name="Search map")
        search_box.click()
        search_box.fill("lane job prefix")
        expect(page.get_by_role("option", name=re.compile(r"The lane job prefix name repair"))).to_be_visible(timeout=10_000)
        page.get_by_role("option", name=re.compile(r"The lane job prefix name repair")).click()
        expect(page).to_have_url(re.compile(rf"#/map/decisions/{re.escape(zero_opt_dec)}"), timeout=10_000)
        expect(page.get_by_role("region", name="Decision overview node")).to_be_visible(timeout=15_000)
        expect(page.get_by_text("Return None instead of raising ValueError when cursor validation fails.")).to_be_visible()
        expect(page.get_by_text("Legacy worker scripts still assume non-empty prefix")).to_be_visible()
        expect(page.get_by_text("No compared options linked yet — showing 1 claim")).to_be_visible()
        dec_toolbar = page.locator(".sm-map-toolbar").bounding_box()
        assert dec_toolbar and dec_toolbar["height"] < 68, f"Toolbar wrapped on Decision view: {dec_toolbar}"
        if shot_dir:
            shot_dir.mkdir(parents=True, exist_ok=True)
            page.wait_for_timeout(300)
            page.screenshot(path=str(shot_dir / "verify_zero_option_decision.png"))

        # ── Scenario 2c: Unified Search, Entity Neighborhood, Work Cascade, & Data Model ─
        search_box = page.get_by_role("combobox", name="Search map")
        search_box.click()
        search_box.fill("Checkout")
        checkout_opt = page.get_by_role("group", name="Business Model").get_by_role("option", name=re.compile(r"^Checkout API"))
        expect(checkout_opt).to_be_visible(timeout=10_000)
        expect(page.get_by_role("group", name="Business Model")).to_be_visible()
        if shot_dir:
            page.wait_for_timeout(200)
            page.screenshot(path=str(shot_dir / "verify_map_search.png"))

        checkout_opt.click()
        expect(page.get_by_role("region", name="Focused entity")).to_be_visible(timeout=15_000)
        expect(page.get_by_role("article", name="Orders DB")).to_be_visible()
        expect(page.get_by_role("button", name=re.compile(r"Platform Engineering")).first).to_be_visible()
        expect(page.get_by_role("button", name=re.compile(r"Zero-downtime releases v2 →"))).to_be_visible()
        nh_toolbar = page.locator(".sm-map-toolbar").bounding_box()
        assert nh_toolbar and nh_toolbar["height"] < 68, f"Toolbar wrapped on Neighborhood view: {nh_toolbar}"
        if shot_dir:
            page.wait_for_timeout(300)
            page.screenshot(path=str(shot_dir / "verify_entity_neighborhood.png"))

        # Switch to unified Goals & Work -> Cascade -> verify tree-table, Role / Owner grouping & Focus Bar
        page.get_by_role("button", name="Goals & Work", exact=True).click()
        page.get_by_role("button", name="Cascade", exact=True).click()
        expect(page.get_by_role("table", name="Work cascade")).to_be_visible(timeout=15_000)
        expect(page.get_by_role("button", name="Group by Role / Owner", exact=True)).to_be_visible()
        expect(page.get_by_label("Filter by product or area")).to_be_visible()
        work_toolbar = page.locator(".sm-map-toolbar").bounding_box()
        assert work_toolbar and work_toolbar["height"] < 68, f"Toolbar wrapped on Work view: {work_toolbar}"

        page.get_by_role("button", name="Group by Role / Owner", exact=True).click()
        expect(page.get_by_role("table", name="Work cascade").get_by_text("Platform Engineering")).to_be_visible(timeout=15_000)

        # Switch to Timeline -> cycle band, bars, SVG dependency arrow, drift advisory & unscheduled tray (#17153)
        page.get_by_role("button", name="Timeline", exact=True).click()
        expect(page).to_have_url(re.compile(r"#/map/work\?.*view=timeline"), timeout=10_000)
        expect(page.get_by_role("region", name="Schedule timeline")).to_be_visible(timeout=15_000)
        expect(page.get_by_text(re.compile(r"Q1 2027 · Jan 1 – Mar 31"))).to_be_visible()
        expect(page.locator("[data-dep-edge]").first).to_be_attached()
        expect(page.get_by_text("Outside cycle").first).to_be_visible()
        unsched_tray = page.get_by_role("region", name="Unscheduled / No target date").locator(".sm-tray-header")
        expect(unsched_tray).to_have_attribute("aria-expanded", "false")
        unsched_tray.click()
        unsched_row = page.locator("tr", has_text="Backfill webhook logs")
        expect(unsched_row).to_be_visible(timeout=10_000)
        unsched_row.get_by_role("button", name="Set dates").click()
        page.get_by_label("Start date").fill("2027-02-10")
        page.get_by_label("Target / end date").fill("2027-02-25")
        page.get_by_role("button", name="Save dates").click()
        expect(page.get_by_role("button", name=re.compile(r"Backfill webhook logs \(Feb 10 – Feb 25\)"))).to_be_visible(timeout=15_000)

        # Deep-link compatibility: #/map/goals -> Goal Mind Map, #/map/work -> Cascade
        page.goto(f"{base_url}/#/map/goals", wait_until="domcontentloaded", timeout=20_000)
        expect(page.get_by_role("button", name=re.compile(r"^Goal Mind Map \(4\)$"))).to_have_attribute("aria-pressed", "true", timeout=15_000)
        page.goto(f"{base_url}/#/map/work", wait_until="domcontentloaded", timeout=20_000)
        expect(page.get_by_role("table", name="Work cascade")).to_be_visible(timeout=15_000)

        # Mobile (360px) sanity check: no horizontal document overflow on unified Goals & Work
        page.set_viewport_size({"width": 360, "height": 780})
        page.wait_for_timeout(200)
        overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        assert overflow <= 2, f"Unexpected mobile horizontal overflow: {overflow}px"
        page.set_viewport_size({"width": 1440, "height": 900})

        # Switch to Data Model tab -> renders unpopulated conceptual schema map
        page.get_by_role("button", name="Data Model", exact=True).click()
        expect(page.get_by_label("Data Model reference map")).to_be_visible(timeout=15_000)
        expect(page.get_by_role("article", name="API", exact=True)).to_be_visible()
        expect(page.get_by_role("article", name="Database", exact=True)).to_be_visible()
        expect(page.get_by_role("article", name="Team")).to_be_visible()
        bp_toolbar = page.locator(".sm-map-toolbar").bounding_box()
        assert bp_toolbar and bp_toolbar["height"] < 68, f"Toolbar wrapped on Data Model view: {bp_toolbar}"
        if shot_dir:
            page.wait_for_timeout(300)
            page.screenshot(path=str(shot_dir / "verify_model_blueprint.png"))

        # Cross-view navigation back to Entity Neighborhood & Linked Goal bridge
        search_box.click()
        search_box.fill("Checkout")
        page.get_by_role("group", name="Business Model").get_by_role("option", name=re.compile(r"^Checkout API")).click()
        expect(page.get_by_role("button", name=re.compile(r"Zero-downtime releases v2 →"))).to_be_visible(timeout=15_000)
        page.get_by_role("button", name=re.compile(r"Zero-downtime releases v2 →")).click()
        expect(page).to_have_url(re.compile(rf"#/map/goals/{re.escape(root_goal)}"), timeout=10_000)
        expect(page.get_by_role("region", name="Focal goal").get_by_role("heading", name="Zero-downtime releases v2")).to_be_visible(timeout=10_000)

        # ── Scenario 3a: Read-only viewer role & Unmeasured honesty ───────────
        role_state["role"] = "viewer"
        page.goto(f"{base_url}/#/map/goal/{unmeasured_goal}", wait_until="domcontentloaded", timeout=20_000)
        expect(page.get_by_text("Read-only view")).to_be_visible(timeout=15_000)
        expect(page.get_by_role("region", name="Focal goal").get_by_text("Unmeasured", exact=True)).to_be_visible()
        assert "50%" not in page.locator("main").inner_text()
        assert page.get_by_role("button", name="+ Add target").count() == 0

        # ── Scenario 3b: XSS inert text rendering ─────────────────────────────
        page.goto(f"{base_url}/#/map/goal/{xss_goal}", wait_until="domcontentloaded", timeout=20_000)
        expect(page.get_by_role("heading", name="Safe goal", exact=False)).to_be_visible(timeout=15_000)
        expect(page.locator("main")).to_contain_text("<script>window.__smXss=1</script>")
        assert page.evaluate("window.__smXss") is None

        assert console_errors == [], f"Unexpected console errors on Dashboard Map: {console_errors}"
        assert page_errors == [], f"Unexpected page errors on Dashboard Map: {page_errors}"

        # ── Scenario 3c: Strict CSP single-file MCP App iframe verification ───
        csp_violations: list[str] = []
        external_requests: list[str] = []
        app_console_errors: list[str] = []
        app_page = context.new_page()
        app_page.on("pageerror", lambda err: app_console_errors.append(str(err)))
        app_page.on(
            "console",
            lambda m: (
                csp_violations.append(m.text)
                if "content security policy" in m.text.lower() or "csp" in m.text.lower()
                else (app_console_errors.append(m.text) if m.type == "error" else None)
            ),
        )
        app_page.on(
            "request",
            lambda req: external_requests.append(req.url) if not req.url.startswith(base_url) else None,
        )

        app_page.goto(f"{base_url}/_test/mcp-app-host", wait_until="networkidle", timeout=20_000)
        iframe = app_page.frame_locator("#app-frame")
        expect(iframe.get_by_text("Live Decision Card", exact=False)).to_be_visible(timeout=10_000)
        expect(iframe.locator("body")).to_contain_text('<img src=x onerror="window.__mcpXss=1">')
        expect(iframe.get_by_text("Canary Cutover")).to_be_visible()
        expect(iframe.get_by_role("link", name="Open full map ↗")).to_be_visible()
        assert iframe.locator("body").evaluate("() => window.__mcpXss") is None
        assert app_page.evaluate("window.__mcpXss") is None
        assert csp_violations == [], f"Strict CSP violation: {csp_violations}"
        assert external_requests == [], f"Strict CSP bundle made unexpected external requests: {external_requests}"
        assert app_console_errors == [], f"Strict CSP bundle console errors: {app_console_errors}"

        # ── Scenario 3d: Day-1 empty graph "+ Add a goal here" ─────────
        role_state["org_id"] = "team-e2e-day1"
        role_state["graph_ns"] = "test_team_e2e_day1"
        role_state["role"] = "owner"
        day1_page = context.new_page()
        day1_errors: list[str] = []
        day1_page.on("pageerror", lambda err: day1_errors.append(str(err)))
        day1_page.on("console", lambda m: day1_errors.append(m.text) if m.type == "error" else None)
        day1_page.goto(f"{base_url}/#/map", wait_until="domcontentloaded", timeout=20_000)
        expect(day1_page.get_by_label("Active graph")).to_be_visible(timeout=15_000)
        quick_switch = day1_page.get_by_role("button", name="Architecture Decisions")
        expect(quick_switch).to_be_visible(timeout=15_000)
        expect(day1_page.get_by_role("button", name="+ Add a goal here")).to_be_visible(timeout=15_000)

        # Multi-graph empty-state quick-switch into a decision-only custom graph -> auto-opens Decision
        quick_switch.click()
        expect(day1_page).to_have_url(re.compile(r"#/map\?graph=g_dec_only"), timeout=10_000)
        expect(day1_page.get_by_role("heading", name="Choose telemetry sink")).to_be_visible(timeout=15_000)
        expect(day1_page.get_by_role("heading", name="ClickHouse")).to_be_visible()

        # Switch back to default via the labeled Graph dropdown & create the first goal
        day1_page.get_by_label("Active graph").select_option("default")
        expect(day1_page.get_by_role("button", name="+ Add a goal here")).to_be_visible(timeout=15_000)
        day1_page.get_by_role("button", name="+ Add a goal here").click()
        day1_page.get_by_label("Goal title").fill("Zero-defect deploys")
        day1_page.get_by_role("button", name="Create Goal").click()
        expect(day1_page.get_by_role("heading", name="Zero-defect deploys")).to_be_visible(timeout=15_000)
        assert day1_errors == [], f"Unexpected Day-1 console/page errors: {day1_errors}"
    finally:
        context.close()


def test_w3a_business_spine_matrix_hover_trace_and_contested_lock_in_undo(
    e2e_server: dict, browser: Browser
) -> None:
    """Wave 3A E2E: 1440px 4-column Business Spine, hover-to-trace, no binary stage cue,
    Contested badge -> Approve & Lock In -> 8s Undo toast restore, and zero jargon."""
    from tortoise.probabilistic_supersession import evaluate_and_record_supersession

    base_url = e2e_server["base_url"]
    sdk: TortoiseSDK = e2e_server["sdk"]
    role_state = e2e_server["role_state"]
    role_state["role"] = "owner"
    role_state["org_id"] = "team-e2e-sm"
    role_state["graph_ns"] = "team_e2e_sm"

    seg_id = sdk.create_entity(
        "object", "Mid-Market SaaS Teams", objectKind="product-strategy:customerSegment"
    )["node"]["id"]
    pain_id = sdk.create_entity(
        "object", "Slow quarterly alignment", objectKind="product-strategy:customerProblem"
    )["node"]["id"]
    prod_id = sdk.create_entity(
        "object", "Living Operating Spine", objectKind="product-strategy:product"
    )["node"]["id"]
    prod_v2_id = sdk.create_entity(
        "object", "Living Operating Spine v2", objectKind="product-strategy:product"
    )["node"]["id"]
    journey_id = sdk.create_entity(
        "object", "Executive Planning Flow", objectKind="product-strategy:userJourney"
    )["node"]["id"]
    ops_id = sdk.create_entity(
        "object", "Daily Ops Retry Ticket", objectKind="core:WorkItem"
    )["node"]["id"]
    assert ops_id

    sdk.link_entities("related", seg_id, pain_id)
    sdk.link_entities("related", prod_id, pain_id)
    sdk.link_entities("related", prod_id, journey_id)

    proj = sdk._get_proj()
    for idx in range(1, 4):
        proj.g.query(
            "MERGE (s:Source {id: $sid}) "
            "SET s.url = $url, s.title = $title, s.credibilityTier = 'T1', s.sourceKind = 'document' "
            "WITH s MATCH (n {id: $nid}) MERGE (n)-[:references]->(s)",
            params={
                "sid": f"e2e_spine_src_{idx}",
                "url": f"https://example.com/spine-doc-{idx}",
                "title": f"Spine Evidence {idx}",
                "nid": prod_id,
            },
        )

    should_settle, _rec = evaluate_and_record_supersession(
        sdk,
        prod_id,
        prod_v2_id,
        label="Object",
        extra_sources=[
            {"id": "e2e_chal_src_1", "url": "https://example.com/chal-e2e", "credibilityTier": "T2"}
        ],
    )
    assert should_settle is False

    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

    try:
        page.goto(f"{base_url}/#/map/spine", wait_until="domcontentloaded", timeout=20_000)
        expect(page.get_by_role("region", name="Markets & Segments")).to_be_visible(timeout=15_000)
        expect(page.get_by_role("region", name="Pain Points & Jobs")).to_be_visible()
        expect(page.get_by_role("region", name="Products & Features")).to_be_visible()
        expect(page.get_by_role("region", name="Journeys & Workflows")).to_be_visible()

        # Zero Daily Ops leakage on Business Spine
        main_text = page.locator("main").inner_text()
        assert "Daily Ops Retry Ticket" not in main_text
        for forbidden in ("IMPL", "NAND", "objectKind", "SPRT", "LLR", "Staging"):
            assert forbidden not in main_text

        # No binary stage cue or stage filter dropdown on Business Map
        seg_card = page.locator(f'[data-spine-id="{seg_id}"]')
        expect(seg_card).to_be_visible()
        assert "sm-spine-card-emerging" not in (seg_card.get_attribute("class") or "")
        assert "sm-spine-card-established" not in (seg_card.get_attribute("class") or "")
        assert seg_card.get_attribute("data-spine-stage") is None
        assert page.get_by_label("Filter by establishment stage").count() == 0

        # Hover-to-trace highlights linked pain card and dims unrelated journey card
        seg_card.scroll_into_view_if_needed()
        grid = page.locator(".sm-spine-grid")
        grid_top = grid.evaluate("(grid) => grid.getBoundingClientRect().top")
        seg_card.hover()
        assert grid.evaluate("(grid) => grid.getBoundingClientRect().top") == grid_top
        pain_card = page.locator(f'[data-spine-id="{pain_id}"]')
        journey_card = page.locator(f'[data-spine-id="{journey_id}"]')
        expect(pain_card).to_have_class(re.compile(r"sm-spine-card-traced"), timeout=5_000)
        expect(journey_card).to_have_class(re.compile(r"sm-spine-card-dimmed"), timeout=5_000)

        # Click contested product card -> Inspector Supporting context + Approve & Lock In -> 8s Undo toast
        prod_card = page.locator(f'[data-spine-id="{prod_id}"]')
        expect(prod_card).to_contain_text(re.compile(r"Update suggested|Likely outdated"))
        prod_card.click()
        expect(page.get_by_label("Supporting context")).to_be_visible(timeout=10_000)
        approve_btn = page.get_by_role("button", name="Approve & Lock In")
        expect(approve_btn).to_be_enabled()
        approve_btn.click()

        # 8-second Undo toast appears -> clicking Undo calls restore and brings card back
        undo_btn = page.get_by_role("button", name="Undo", exact=True)
        expect(undo_btn).to_be_visible(timeout=10_000)
        undo_btn.click()
        expect(page.locator(f'[data-spine-id="{prod_id}"]')).to_be_visible(timeout=15_000)

        assert errors == [], f"Unexpected console/page errors on Business Spine: {errors}"
    finally:
        context.close()


def test_w3a_business_spine_narrow_viewport_long_title_keeps_controls_in_bounds(
    e2e_server: dict, browser: Browser
) -> None:
    """At 375px width, a long spine card title must truncate in the trace bar without
    widening .sm-spine-grid, shifting it vertically, or clipping Clear selection."""
    base_url = e2e_server["base_url"]
    sdk: TortoiseSDK = e2e_server["sdk"]
    role_state = e2e_server["role_state"]
    role_state["role"] = "owner"
    role_state["org_id"] = "team-e2e-sm"
    role_state["graph_ns"] = "team_e2e_sm"

    long_title = (
        "Enterprise Cross-Regional Revenue Expansion and Multi-Quarter Customer Retention "
        "Initiative for Regulated Healthcare Accounts"
    )
    seg_id = sdk.create_entity(
        "object", long_title, objectKind="product-strategy:customerSegment"
    )["node"]["id"]

    context = browser.new_context(viewport={"width": 375, "height": 812})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

    try:
        page.goto(f"{base_url}/#/map/spine", wait_until="domcontentloaded", timeout=20_000)
        card = page.locator(f'[data-spine-id="{seg_id}"]')
        expect(card).to_be_visible(timeout=15_000)
        grid = page.locator(".sm-spine-grid")
        trace_bar = page.locator(".sm-spine-trace-bar")
        before_top = grid.evaluate("(el) => el.getBoundingClientRect().top")

        card.hover()
        expect(trace_bar).to_have_attribute("data-active", "true", timeout=5_000)
        hover_metrics = grid.evaluate("(el) => ({ top: el.getBoundingClientRect().top, width: el.getBoundingClientRect().width })")
        assert hover_metrics["top"] == before_top
        assert hover_metrics["width"] <= 375, hover_metrics

        card.click()
        clear_btn = page.get_by_role("button", name="Clear selection")
        expect(clear_btn).to_be_visible(timeout=5_000)
        click_grid = grid.evaluate("(el) => ({ top: el.getBoundingClientRect().top, width: el.getBoundingClientRect().width })")
        bar_rect = trace_bar.evaluate("(el) => ({ width: el.getBoundingClientRect().width, right: el.getBoundingClientRect().right })")
        btn_rect = clear_btn.evaluate("(el) => ({ right: el.getBoundingClientRect().right })")
        assert click_grid["top"] == before_top
        assert click_grid["width"] <= 375, click_grid
        assert bar_rect["right"] <= 375, bar_rect
        assert btn_rect["right"] <= 375, btn_rect
        assert errors == [], f"Unexpected console/page errors at 375px: {errors}"
    finally:
        context.close()


def test_w4b_clarify_drawer_badge_batch_accept_snooze_dismiss_and_deep_link(
    browser: Browser, e2e_server: dict
) -> None:
    """Wave 4B (#15903 Pt 2): Low-Fatigue Clarify Drawer, header badge,
    ?drawer=clarify deep-link, Batch Accept, Snooze 14d, Mute similar, Dismiss,
    and zero internal jargon."""
    import json as _json

    base_url = e2e_server["base_url"]
    role_state = e2e_server["role_state"]
    role_state["role"] = "owner"
    role_state["org_id"] = "team-e2e-sm"
    role_state["graph_ns"] = "team_e2e_sm"

    clarify_state: dict = {
        "items": [
            {
                "id": "clarify_e2e_1",
                "kind": "bridge_to_spine",
                "summary": "Connect 'Checkout Reliability' to the 'Payments' product area?",
                "confidence": 0.92,
                "impact": 0.85,
                "voi_score": 0.782,
                "entity_ids": ["ent_checkout"],
                "source_ids": ["src_1"],
                "payload": {},
                "pattern_key": "bridge:checkout",
                "status": "open",
                "snoozed_until": None,
                "created_at": "2026-12-17T12:00:00Z",
                "updated_at": "2026-12-17T12:00:00Z",
                "workspace_url": f"{base_url}/#/map/entity/ent_checkout?drawer=clarify",
                "capabilities": {"can_write": True, "can_promote": True, "can_writeback": False},
            },
            {
                "id": "clarify_e2e_2",
                "kind": "merge_entities",
                "summary": "Combine duplicate items 'API Gateway' and 'Gateway Service'?",
                "confidence": 0.74,
                "impact": 0.7,
                "voi_score": 0.518,
                "entity_ids": ["ent_gw_1", "ent_gw_2"],
                "source_ids": ["src_2"],
                "payload": {"survivor_id": "ent_gw_1", "candidate_id": "ent_gw_2"},
                "pattern_key": "merge:gateway",
                "status": "open",
                "snoozed_until": None,
                "created_at": "2026-12-17T12:00:00Z",
                "updated_at": "2026-12-17T12:00:00Z",
                "workspace_url": f"{base_url}/#/map/entity/ent_gw_1?drawer=clarify",
                "capabilities": {"can_write": True, "can_promote": True, "can_writeback": False},
            },
        ],
        "requests": [],
    }

    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

    def _handle_clarify_route(route) -> None:
        req = route.request
        url = req.url
        method = req.method.upper()
        body = {}
        if req.post_data:
            try:
                body = _json.loads(req.post_data)
            except Exception:
                body = {}
        clarify_state["requests"].append((method, url, body))

        if method == "POST" and "/sense-making/clarify/batch-accept" in url:
            accepted = list(body.get("item_ids") or [])
            clarify_state["items"] = [
                it for it in clarify_state["items"] if it["id"] not in accepted
            ]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=_json.dumps(
                    {
                        "accepted_ids": accepted,
                        "skipped_ids": [],
                        "count": len(accepted),
                        "results": [],
                        "capabilities": {"can_write": True, "can_promote": True},
                        "workspace_url": f"{base_url}/#/map/spine?drawer=clarify",
                    }
                ),
            )
            return

        if method == "POST" and "/snooze" in url:
            item_id = url.split("/sense-making/clarify/")[1].split("/snooze")[0]
            clarify_state["items"] = [
                it for it in clarify_state["items"] if it["id"] != item_id
            ]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=_json.dumps(
                    {
                        "id": item_id,
                        "status": "muted" if body.get("mute") else "open",
                        "snoozed_until": "2027-01-01T00:00:00Z",
                    }
                ),
            )
            return

        if method == "POST" and "/dismiss" in url:
            item_id = url.split("/sense-making/clarify/")[1].split("/dismiss")[0]
            clarify_state["items"] = [
                it for it in clarify_state["items"] if it["id"] != item_id
            ]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=_json.dumps({"id": item_id, "status": "dismissed"}),
            )
            return

        items = clarify_state["items"]
        route.fulfill(
            status=200,
            content_type="application/json",
            body=_json.dumps(
                {
                    "items": items,
                    "count": len(items),
                    "total_open": len(items),
                    "fatigue_cap": 5,
                    "batch_accept_eligible": sum(1 for i in items if i["confidence"] >= 0.85),
                    "capabilities": {"can_write": True, "can_promote": True},
                    "workspace_url": f"{base_url}/#/map/spine?drawer=clarify",
                }
            ),
        )

    page.route("**/api/v1/sense-making/clarify**", _handle_clarify_route)

    try:
        # Deep-link ?drawer=clarify opens ClarifyDrawer directly
        page.goto(f"{base_url}/#/map/spine?drawer=clarify", wait_until="domcontentloaded", timeout=20_000)
        drawer = page.get_by_label("Clarify queue")
        expect(drawer).to_be_visible(timeout=15_000)

        # Header badge shows Clarify · 2
        badge = page.locator('[data-map-clarify-badge="true"]')
        expect(badge).to_contain_text("Clarify · 2")

        # Zero internal jargon or managed-provider names in drawer
        drawer_text = drawer.inner_text()
        for forbidden in (
            "VOI",
            "voi_score",
            "IMPL",
            "NAND",
            "objectKind",
            "SPRT",
            "LLR",
            "Staging",
            "ConsolidationClarify",
            "pattern_key",
            "Stripe",
            "Attio",
            "PostHog",
        ):
            assert forbidden not in drawer_text

        # Batch Accept high-confidence item
        batch_btn = drawer.get_by_role("button", name="Accept high-confidence (1)")
        expect(batch_btn).to_be_visible()
        batch_btn.click()
        expect(drawer).to_contain_text("Accepted 1 high-confidence suggestion.", timeout=10_000)
        expect(badge).to_contain_text("Clarify · 1")

        # Dismiss remaining item -> calm empty state + notice persisted
        drawer.get_by_role("button", name="Dismiss", exact=True).click()
        expect(drawer).to_contain_text(
            "Everything looks clear — no open questions waiting for your input.", timeout=10_000
        )
        expect(drawer).to_contain_text("Question dismissed.")
        expect(badge).to_have_text("Clarify")

        # Close drawer clears ?drawer=clarify from URL hash
        drawer.get_by_role("button", name="Close", exact=True).click()
        expect(drawer).not_to_be_visible(timeout=5_000)
        assert "drawer=clarify" not in page.url

        assert errors == [], f"Unexpected console/page errors on Clarify drawer: {errors}"
    finally:
        context.close()


def test_spine_inline_website_seed_degraded_banner_and_search_placeholder(
    browser: Browser, e2e_server: dict
) -> None:
    """Clickthrough regressions: degraded ProjectionStatusBanner on /map/spine,
    inline WebsiteSeedStep on an empty Spine (Enter submit, preview chips,
    warnings, Refresh), and no duplicate (⌘K) inside MapSearchBar placeholder."""
    import json as _json

    base_url = e2e_server["base_url"]
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

    seeded_state = {"done": False}
    preview_payload = {
        "seeded_pages": [{"url": "https://acme.com/", "title": "Acme", "source_id": "src_e2e"}],
        "counts": {
            "products": 1,
            "segments": 1,
            "pain_points": 0,
            "features": 1,
            "other": 0,
            "total_entities": 3,
        },
        "entities": [
            {"id": "e1", "name": "Acme Cloud", "bucket": "products"},
            {"id": "e2", "name": "DevOps teams", "bucket": "segments"},
            {"id": "e3", "name": "Canary gates", "bucket": "features"},
        ],
        "warnings": ["Skipped /changelog (no main content)."],
        "spine_path": "/map/spine",
    }

    def _handle_spine(route):
        if seeded_state["done"]:
            item = {
                "id": "e1",
                "name": "Acme Cloud",
                "title": "Acme Cloud",
                "kind_label": "Product",
                "grounding": {"stage": "emerging", "stage_label": "Emerging"},
                "neighbors": [],
                "capabilities": {"can_write": True, "can_promote": False},
            }
            body = {
                "columns": [
                    {"id": "markets_segments", "label": "Markets & Segments", "items": [], "total": 0},
                    {"id": "pain_points_jobs", "label": "Pain Points & Jobs", "items": [], "total": 0},
                    {"id": "products_features", "label": "Products & Features", "items": [item], "total": 1},
                    {"id": "journeys_workflows", "label": "Journeys & Workflows", "items": [], "total": 0},
                ],
                "strips": [],
                "items": [item],
                "total_count": 1,
                "contested_count": 0,
                "established_count": 0,
                "emerging_count": 1,
                "projection_status": {
                    "healthy": False,
                    "cache_degraded": True,
                    "partial_cache": False,
                    "reason": "projection_storage_pressure",
                },
                "capabilities": {"can_write": True, "can_promote": False},
            }
        else:
            body = {
                "columns": [
                    {"id": "markets_segments", "label": "Markets & Segments", "items": [], "total": 0},
                    {"id": "pain_points_jobs", "label": "Pain Points & Jobs", "items": [], "total": 0},
                    {"id": "products_features", "label": "Products & Features", "items": [], "total": 0},
                    {"id": "journeys_workflows", "label": "Journeys & Workflows", "items": [], "total": 0},
                ],
                "strips": [],
                "items": [],
                "total_count": 0,
                "contested_count": 0,
                "established_count": 0,
                "emerging_count": 0,
                "projection_status": {
                    "healthy": False,
                    "cache_degraded": True,
                    "partial_cache": False,
                    "reason": "projection_storage_pressure",
                },
                "capabilities": {"can_write": True, "can_promote": False},
            }
        route.fulfill(status=200, content_type="application/json", body=_json.dumps(body))

    def _handle_seed(route):
        if route.request.method == "POST":
            seeded_state["done"] = True
            route.fulfill(
                status=202,
                content_type="application/json",
                body=_json.dumps({
                    "job_id": "job-e2e-1",
                    "status": "started",
                    "status_url": "/v1/onboarding/seed-website/job-e2e-1",
                }),
            )
            return
        route.fulfill(
            status=200,
            content_type="application/json",
            body=_json.dumps({
                "job_id": "job-e2e-1",
                "status": "completed",
                "result": preview_payload,
            }),
        )

    page.route("**/api/v1/sense-making/spine**", _handle_spine)
    page.route("**/api/v1/onboarding/seed-website**", _handle_seed)

    try:
        page.goto(f"{base_url}/#/map/spine", wait_until="domcontentloaded", timeout=20_000)
        expect(page.get_by_text("Your map is empty")).to_be_visible(timeout=15_000)
        expect(
            page.get_by_text(
                "Live graph view is catching up — recent changes are safely saved and will appear shortly."
            )
        ).to_be_visible()

        placeholder = page.get_by_label("Search map").get_attribute("placeholder") or ""
        assert "(⌘K)" not in placeholder, f"Duplicate (⌘K) in placeholder: {placeholder!r}"

        # Enter key submits the form and renders preview chips + warnings
        url_input = page.get_by_label("Website URL")
        url_input.fill("https://acme.com")
        url_input.press("Enter")
        expect(page.get_by_role("list", name="Mapped items preview")).to_be_visible(timeout=10_000)
        expect(page.get_by_text("Acme Cloud")).to_be_visible()
        expect(page.get_by_text("Skipped /changelog (no main content).")).to_be_visible()

        # Refresh CTA pulls the newly seeded Spine immediately
        page.get_by_role("link", name="Refresh Business Map").click()
        expect(page.locator('[data-spine-id="e1"]')).to_be_visible(timeout=10_000)
        assert errors == [], f"Unexpected console/page errors: {errors}"
    finally:
        context.close()


def test_17153_work_invalid_date_and_mobile_viewport(
    browser: Browser, e2e_server: dict
) -> None:
    """Real Chromium check for R2 P2-10 (invalid date never clears validFrom)
    and 360x800 narrow-viewport layout for Work Cascade & Timeline."""
    import json as _json

    base_url = e2e_server["base_url"]
    context = browser.new_context(viewport={"width": 360, "height": 800})
    page = context.new_page()
    errors: list[str] = []
    patch_bodies: list[dict] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

    work_item = {
        "id": "wk-e2e-1",
        "layer": "Object",
        "title": "Mobile Timeline Feature with a Reasonably Long Title",
        "kind_label": "Work item",
        "status": "live",
        "parent_groups": [
            {
                "id": "g-e2e-1",
                "title": "Growth Goal",
                "kind_label": "Goal",
                "measurement_status": "met",
            }
        ],
        "schedule": {
            "valid_from": "2027-01-10",
            "valid_to": "2027-01-25",
            "own_valid_from": "2027-01-10",
            "own_valid_to": "2027-01-25",
            "source": "explicit",
            "is_scheduled": True,
        },
    }

    def _handle_work(route):
        if "view=timeline" in route.request.url:
            body = {
                "mode": "timeline",
                "view": "timeline",
                "group_by": "goal",
                "items": [work_item],
                "total_scheduled": 1,
                "has_more": False,
                "unscheduled": {
                    "label": "Unscheduled / No target date",
                    "collapsed_by_default": True,
                    "items": [],
                    "total_count": 0,
                    "has_more": False,
                },
                "planning_cycles": [],
                "dependencies": [],
                "capabilities": {"can_write": True},
            }
        else:
            body = {
                "groups": [work_item],
                "total_groups": 1,
                "has_more": False,
                "unlinked": {
                    "label": "Not linked",
                    "collapsed_by_default": True,
                    "items": [],
                    "total_count": 0,
                    "has_more": False,
                },
                "capabilities": {"can_write": True},
            }
        route.fulfill(status=200, content_type="application/json", body=_json.dumps(body))

    def _handle_patch(route):
        patch_bodies.append(_json.loads(route.request.post_data or "{}"))
        route.fulfill(
            status=200,
            content_type="application/json",
            body=_json.dumps({"entity": {"id": "wk-e2e-1"}}),
        )

    page.route("**/api/v1/sense-making/work**", _handle_work)
    page.route("**/api/v1/sense-making/entities/wk-e2e-1**", _handle_patch)

    try:
        page.goto(f"{base_url}/#/map/work?view=timeline", wait_until="domcontentloaded", timeout=20_000)
        expect(page.get_by_text("On target")).to_be_visible(timeout=15_000)

        overflow_tl = page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"
        )
        assert overflow_tl, "Timeline caused horizontal document overflow at 360px"

        page.get_by_role("button", name="Mobile Timeline Feature with a Reasonably Long Title").first.click()
        page.get_by_role("button", name="Edit dates").click()

        # Clear a single segment of the existing date via Backspace in real Chromium
        # so native validity.badInput becomes true and input_value() becomes "" across locales.
        start_input = page.get_by_label("Start date")
        start_input.focus()
        page.keyboard.press("Backspace")
        assert start_input.evaluate("el => el.validity.badInput") is True, (
            f"Expected badInput=True, got value={start_input.input_value()!r}"
        )
        assert start_input.input_value() == ""
        page.get_by_role("button", name="Save dates").click()
        expect(page.locator(".sm-field-error[role='alert']")).to_be_visible(timeout=5_000)
        assert patch_bodies == [], f"Invalid date must not PATCH: {patch_bodies}"

        # Explicit Clear start resets the stuck badInput segment and removes validFrom cleanly
        page.get_by_role("button", name="Clear start").click()
        assert start_input.evaluate("el => el.validity.badInput") is False
        # R3 P1-2: typing an incomplete replacement ('1') after Clear start MUST revoke clear intent and block Save
        start_input.focus()
        page.keyboard.type("1")
        assert start_input.evaluate("el => el.validity.badInput") is True
        page.get_by_role("button", name="Save dates").click()
        expect(page.locator(".sm-field-error[role='alert']")).to_be_visible(timeout=5_000)
        assert patch_bodies == [], f"Incomplete replacement after Clear start must not PATCH: {patch_bodies}"

        # Clear end + incomplete replacement ('1') in Timeline from a fresh form
        # so a stale start-date badInput cannot mask an end-date guard regression.
        page.get_by_role("button", name="Cancel").click()
        page.get_by_role("button", name="Edit dates").click()
        start_input = page.get_by_label("Start date")
        end_input = page.get_by_label("Target / end date")
        page.get_by_role("button", name="Clear end").click()
        assert start_input.evaluate("el => el.validity.badInput") is False
        assert end_input.evaluate("el => el.validity.badInput") is False
        end_input.focus()
        page.keyboard.type("1")
        assert start_input.evaluate("el => el.validity.badInput") is False
        assert end_input.evaluate("el => el.validity.badInput") is True
        page.get_by_role("button", name="Save dates").click()
        expect(page.locator(".sm-field-error[role='alert']")).to_be_visible(timeout=5_000)
        assert patch_bodies == [], f"Incomplete replacement after Clear end must not PATCH: {patch_bodies}"

        # Fresh Edit dates -> Clear start -> Save dates succeeds cleanly
        page.get_by_role("button", name="Cancel").click()
        page.get_by_role("button", name="Edit dates").click()
        page.get_by_role("button", name="Clear start").click()
        page.get_by_role("button", name="Save dates").click()
        expect(page.locator(".sm-schedule-form")).to_have_count(0, timeout=10_000)
        assert patch_bodies == [{"validFrom": "", "layer": "Object"}], patch_bodies

        # Verify Cascade at 360px AND both Clear start/end + partial replacement ('1') sequences
        page.goto(f"{base_url}/#/map/work", wait_until="domcontentloaded", timeout=20_000)
        expect(page.get_by_text("Mobile Timeline Feature with a Reasonably Long Title")).to_be_visible(timeout=15_000)
        overflow_cascade = page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"
        )
        assert overflow_cascade, "Cascade caused horizontal document overflow at 360px"

        page.get_by_text("Mobile Timeline Feature with a Reasonably Long Title").click()
        page.get_by_role("button", name="Edit dates").click()
        c_start = page.get_by_label("Start date")
        page.get_by_role("button", name="Clear start").click()
        assert c_start.evaluate("el => el.validity.badInput") is False
        c_start.focus()
        page.keyboard.type("1")
        assert c_start.evaluate("el => el.validity.badInput") is True
        page.get_by_role("button", name="Save dates").click()
        expect(page.locator(".sm-field-error[role='alert']")).to_be_visible(timeout=5_000)
        assert patch_bodies == [{"validFrom": "", "layer": "Object"}], patch_bodies

        # Clear end + incomplete replacement ('1') in Cascade from a fresh form
        # so a stale start-date badInput cannot mask an end-date guard regression.
        page.get_by_role("button", name="Cancel").click()
        page.get_by_role("button", name="Edit dates").click()
        c_start = page.get_by_label("Start date")
        c_end = page.get_by_label("Target / end date")
        page.get_by_role("button", name="Clear end").click()
        assert c_start.evaluate("el => el.validity.badInput") is False
        assert c_end.evaluate("el => el.validity.badInput") is False
        c_end.focus()
        page.keyboard.type("1")
        assert c_start.evaluate("el => el.validity.badInput") is False
        assert c_end.evaluate("el => el.validity.badInput") is True
        page.get_by_role("button", name="Save dates").click()
        expect(page.locator(".sm-field-error[role='alert']")).to_be_visible(timeout=5_000)
        assert patch_bodies == [{"validFrom": "", "layer": "Object"}], patch_bodies
        assert errors == [], f"Unexpected console/page errors: {errors}"
    finally:
        context.close()


def test_17488_hold_merge_and_reversible_unmerge_live_ui(
    browser: Browser, e2e_server: dict
) -> None:
    """#17488: resolve a held entity match in Clarify, then unmerge a merged
    entity from its Merge-history receipt in the live Dashboard UI."""
    from tortoise.entity_hold import persist_entity_holds

    base_url = e2e_server["base_url"]
    role_state = e2e_server["role_state"]
    role_state["role"] = "owner"
    role_state["org_id"] = "team-e2e-sm"
    role_state["graph_ns"] = "team_e2e_sm"
    sdk = e2e_server["sdk"]

    cand = sdk.create_entity(
        "object", "Ledger Service", objectKind="core:plan"
    )["node"]["id"]
    hold = persist_entity_holds(
        sdk,
        [{
            "name": "Ledger Services",
            "kind": "core:plan",
            "reason": "vetoed",
            "vetoes": ["identifier_conflict"],
            "candidates": [{"id": cand, "name": "Ledger Service", "kind": "core:plan"}],
        }],
        session_id="e2e-hold",
        source_turns=["We reviewed Ledger Services today."],
    )
    hold_id = hold["items"][0]["id"]
    cand2 = sdk.create_entity(
        "object", "Invoice Cores", objectKind="core:plan"
    )["node"]["id"]
    hold2 = persist_entity_holds(
        sdk,
        [{
            "name": "Invoice Core",
            "kind": "core:plan",
            "reason": "vetoed",
            "vetoes": ["kind_conflict"],
            "candidates": [{"id": cand2, "name": "Invoice Cores", "kind": "core:plan"}],
        }],
        session_id="e2e-hold-2",
        source_turns=["Invoice Core was discussed separately."],
    )
    hold2_id = hold2["items"][0]["id"]

    before_point = sdk.create_entity(
        "point", "Ledger claim attached before merge", pointKind="statement"
    )["node"]["id"]
    sdk.link_entities("aboutObject", before_point, cand)

    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    try:
        page.goto(
            f"{base_url}/#/map/entity/{cand}?drawer=clarify",
            wait_until="domcontentloaded",
            timeout=20_000,
        )
        drawer = page.get_by_label("Clarify queue")
        expect(drawer).to_be_visible(timeout=15_000)
        row = drawer.locator(f'[data-clarify-id="{hold_id}"]')
        expect(row).to_be_visible(timeout=15_000)
        expect(row).to_contain_text("Possible entity match")
        expect(row).to_contain_text("Ledger Services")
        with page.expect_response(
            lambda r: f"/entity-holds/{hold_id}/merge" in r.url and r.request.method == "POST"
        ) as merge_response:
            row.get_by_role("button", name="Merge", exact=True).click()
        merged = merge_response.value.json()
        assert merged["target_id"] == cand
        a_id, b_id = cand, merged["merged_id"]
        merge_id = merged["merge_id"]
        after_point = sdk.create_entity(
            "point", "Ledger claim after the merge", pointKind="statement"
        )["node"]["id"]
        sdk.link_entities("aboutObject", after_point, cand)
        expect(drawer).to_contain_text(
            "Merged the entity with the existing one.", timeout=10_000
        )
        aliases = sdk._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.aliases", params={"id": cand}
        ).result_set[0][0]
        assert "Ledger Services" in aliases
        row2 = drawer.locator(f'[data-clarify-id="{hold2_id}"]')
        expect(row2).to_be_visible(timeout=15_000)
        row2.get_by_role("button", name="Keep Separate", exact=True).click()
        expect(drawer).to_contain_text(
            "Kept the entities separate and guarded the pair.", timeout=10_000
        )
        g_hold = sdk._get_proj().g
        new_rows = g_hold.ro_query(
            "MATCH (n:Object) WHERE n.name = 'Invoice Core' "
            "RETURN n.id, n.never_merge_with"
        ).result_set
        assert len(new_rows) == 1, new_rows
        assert cand2 in (new_rows[0][1] or [])

        page.goto(
            f"{base_url}/#/map/entity/{a_id}?drawer=supersession",
            wait_until="domcontentloaded",
            timeout=20_000,
        )
        hist = page.get_by_label("Sources and History")
        expect(hist).to_be_visible(timeout=15_000)
        expect(hist).to_contain_text("Merge history", timeout=10_000)
        expect(hist).to_contain_text(f'Merged "{b_id}" into "{a_id}"')
        unmerge_btn = hist.get_by_role("button", name="Unmerge", exact=True)
        expect(unmerge_btn).to_be_visible(timeout=10_000)
        unmerge_btn.click()
        confirm_btn = hist.get_by_role("button", name="Confirm unmerge", exact=True)
        expect(confirm_btn).to_be_visible()
        confirm_btn.click()
        expect(hist).to_contain_text(
            "Entity unmerged and restored.", timeout=10_000
        )
        expect(hist).to_contain_text("Reversed", timeout=10_000)
        expect(hist.get_by_role("button", name="Unmerge", exact=True)).to_have_count(0, timeout=10_000)

        g = sdk._get_proj().g
        b_row = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.status, n.resolved_from, n.never_merge_with",
            params={"id": b_id},
        ).result_set[0]
        assert b_row[0] == "live"
        assert b_row[1] is None
        assert a_id in (b_row[2] or [])
        a_aliases = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.aliases, n.never_merge_with",
            params={"id": a_id},
        ).result_set[0]
        assert "Ledger Services" not in (a_aliases[0] or [])
        assert b_id in (a_aliases[1] or [])
        b_edges = [
            r[0] for r in g.ro_query(
                "MATCH (p:Point)-[:aboutObject]->(n:Object {id:$id}) RETURN p.id",
                params={"id": b_id},
            ).result_set
        ]
        assert b_edges == []
        a_edges = [
            r[0] for r in g.ro_query(
                "MATCH (p:Point)-[:aboutObject]->(n:Object {id:$id}) RETURN p.id",
                params={"id": a_id},
            ).result_set
        ]
        assert set(a_edges) == {before_point, after_point}
        assert errors == [], f"Unexpected console/page errors: {errors}"
        receipt = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.name, n.merge_receipt",
            params={"id": b_id},
        ).result_set[0]
        assert receipt[0] == "Ledger Services"
        assert json.loads(receipt[1])["merge_id"] == merge_id
    finally:
        context.close()
