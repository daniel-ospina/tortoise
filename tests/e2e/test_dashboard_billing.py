"""#1623 billing-page e2e (RUN_DASHBOARD_E2E opt-in).

Harness: same two wrangler servers as test_session_login_flow.py. #2744: the
DOCUMENT loads from the local preview (:8790 dashboard, :8788 auth) — never
``app.premiselabs.co``; the prod hosts stay intercepted for app-emitted
prod-origin redirects/subresources (:8790 dashboard dist, api.premiselabs.co →
mocked).

Flows:
1. Free team → Billing tab renders the current-plan card (plan label, usage
   cards, usage bar) + the plan grid; clicking Upgrade on a paid card POSTs
   /v1/billing/checkout with that tier's price_id (the contract).
2. Active subscriber (subscription_status=active) → the page shows the
   "Manage subscription" CTA and POSTs /v1/billing/portal.
"""
from __future__ import annotations

import json
import os
import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.test_session_login_flow import (
    APP_HOST,
    AUTH_HOST,
    DASHBOARD_URL,
    _bff_path,
    _goto_local_dashboard,
    _is_bff_api,
    _preflight_local_servers,
    _seed_local_session_cookie,
    _session_json,
    _wire_prod_domains,
)


@pytest.fixture(scope="module", autouse=True)
def _local_preview_servers() -> None:
    """#2744: fail fast (one clear error) when :8788/:8790 are not serving."""
    _preflight_local_servers()


if not os.environ.get("RUN_DASHBOARD_E2E"):
    pytest.skip("dashboard e2e: opt-in via RUN_DASHBOARD_E2E=1", allow_module_level=True)

# The mock catalog's price ids (mirror tests/test_billing.py VALID_CATALOG).
PRO_PRICE_ID = "price_200proMM"

BILLING_ROW = {
    "subscription_status": None,
    "customer_email": "loop@premise-labs.dev",
    "checkout_price_id": PRO_PRICE_ID,
    "checkout_price_ids": {
        "solo": "price_100soloM",
        "pro": PRO_PRICE_ID,
        "team": "price_300teamM",
    },
    "ingest_tokens_used": 1200,
    "ingest_tokens_limit": 10000,
    "ingest_tokens_period": "monthly",
    "point_count": 42,
    "overage_eligible": False,
    "overage_cost_usd": None,
}


def _open_billing(page: Page) -> None:
    _wire_prod_domains(page, exchange_body=_session_json(),
                       org_row=BILLING_ROW, billing_routes=True)
    _seed_local_session_cookie(page, "loop-user")
    _goto_local_dashboard(page)
    expect(page).to_have_url(re.compile("^" + re.escape(DASHBOARD_URL)), timeout=20_000)
    expect(page.locator("body")).to_contain_text("Graphs", timeout=20_000)
    page.locator('[data-tab="settings"]').click()
    page.locator('[data-settings-section="billing"]').click()
    expect(page.locator("body")).to_contain_text("Billing", timeout=10_000)


def test_billing_tab_renders_plan_and_usage(page: Page) -> None:
    """The Billing tab shows the current plan (free), the usage cards and
    the usage bar from the mocked /v1/team row."""
    _open_billing(page)
    # Current-plan card: plan label + status + usage cards + usage bar.
    expect(page.locator("body")).to_contain_text("Free plan")
    expect(page.locator("section.billing")).to_contain_text("1.2k / 10k · monthly")
    expect(page.locator("body")).to_contain_text("42")
    # Plan grid: the four public tiers.
    expect(page.locator("body")).to_contain_text("Solo")
    expect(page.locator("body")).to_contain_text("Builder")
    expect(page.locator("body")).to_contain_text("Team")
    # Free card is current → "Current plan" badge, no Upgrade CTA.
    expect(page.locator(".plan-card.current")).to_contain_text("Free")


def test_upgrade_posts_checkout_with_tier_price_id(page: Page) -> None:
    """Clicking Upgrade on the Builder card POSTs /v1/billing/checkout with
    the `pro` tier's monthly price id from the mock checkout_price_ids (the
    contract — a free team has no active subscription, so checkout is the path)."""
    _open_billing(page)
    with page.expect_request(lambda r: _bff_path(r.url).endswith("/v1/billing/checkout")) as req_info:
        # The Builder card's Upgrade button (the Builder card contains 'Builder' + 'Upgrade').
        pro_card = page.locator(".plan-card", has_text="Builder")
        pro_card.locator("button", has_text="Upgrade").click()
    req = req_info.value
    body = json.loads(req.post_data or "{}")
    assert body.get("price_id") == PRO_PRICE_ID, body
    assert "org_id=team_loop" in req.url
    # The mocked checkout returns to ?checkout=cancelled (same tab): the return
    # restores the Billing tab, re-enables Upgrade, and strips the param.
    expect(page.locator("section.billing")).to_be_visible(timeout=10_000)
    expect(page).not_to_have_url(re.compile(r"checkout=cancelled"))
    expect(page.locator(".plan-card", has_text="Builder").locator(
        "button", has_text="Upgrade")).to_be_enabled()


def test_active_subscriber_manage_subscription_posts_portal(page: Page) -> None:
    """An active subscriber sees 'Manage subscription' and clicking it POSTs
    /v1/billing/portal (plan changes route through the Stripe portal — the
    checkout endpoint 409s on active subscriptions by design)."""
    _wire_prod_domains(page, exchange_body=_session_json(),
                       org_row={**BILLING_ROW, "subscription_status": "active",
                                 "tier": "pro"},
                       billing_routes=True)
    _seed_local_session_cookie(page, "loop-user")
    _goto_local_dashboard(page)
    expect(page).to_have_url(re.compile("^" + re.escape(DASHBOARD_URL)), timeout=20_000)
    expect(page.locator("body")).to_contain_text("Graphs", timeout=20_000)
    # #4639: the redundant HEADER "Manage subscription" is removed — plan
    # management lives on the Billing tab, so the Overview tab carries none.
    expect(page.locator("header button.tier-manage")).to_have_count(0)
    page.locator('[data-tab="settings"]').click()
    page.locator('[data-settings-section="billing"]').click()
    expect(page.locator("body")).to_contain_text("Builder plan", timeout=10_000)
    expect(page.locator("body")).to_contain_text("Active")
    with page.expect_request(lambda r: _bff_path(r.url).endswith("/v1/billing/portal")) as req_info:
        # The Billing row's Manage button (#4639 removed the header one).
        page.locator("button.tier-manage").first.click()
    req = req_info.value
    assert req.method == "POST"
    assert "org_id=team_loop" in req.url


# ── Welcome plan step (first-timer) ─────────────────────────────────────────
def _wire_welcome_flow(page: Page) -> None:
    """Use the cookie session and same-origin provisioning API the wizard uses."""
    from tests.e2e.test_session_login_flow import AUTH_ORIGIN, _proxy_body

    _seed_local_session_cookie(page, "u-welcome")
    teams = []

    def handle(route):
        url = route.request.url
        if _is_bff_api(url):
            path = _bff_path(url)
            if path == "/provision" and route.request.method == "POST":
                assert route.request.post_data_json["org_name"] == "acme"
                team = {**BILLING_ROW, "org_id": "team_welcome", "org_name": "Welcome Team",
                        "tier": "free", "role": "owner", "graph_name": "main"}
                teams.append(team)
                route.fulfill(status=201, json={**team, "api_key": "tt_welcome_key_abcdef0123456789"})
            elif path == "/v1/organizations":
                route.fulfill(json=teams)
            elif path == "/v1/onboarding/state":
                route.fulfill(json={"onboarding": {}})
            elif path == "/v1/team" and teams:
                route.fulfill(json=teams[0])
            else:
                route.fulfill(status=404, json={})
            return
        if url.startswith(AUTH_HOST):
            local = AUTH_ORIGIN + url[len(AUTH_HOST):]
            _proxy_body(route, local, page)
            return
        if url.startswith(APP_HOST):
            local = DASHBOARD_URL.rstrip("/") + url[len(APP_HOST):]
            _proxy_body(route, local, page)
            return
        route.continue_()

    page.route("**/*", handle)


def test_welcome_reveal_shows_welcome_card_then_dashboard_exit(page: Page) -> None:
    """A first-timer (no teams) is NOT auto-provisioned at mount (#2323
    Option B) — the W1 (#1997) wizard renders directly (orientation
    removed per epic #2534), then the
    org-create step provisions in-app with the typed name (tenant-provision
    201). The welcome heading flips to the provisioned org and the header
    'Open my dashboard →' exit (enabled once an org exists) opens the
    dashboard at /."""
    _wire_welcome_flow(page)
    _goto_local_dashboard(page)
    # Teamless first-timer: welcome card (no orientation — removed per epic
    # #2534). Org-create is step 0.
    expect(page.locator("body")).to_contain_text("Create your Organization", timeout=25_000)
    # Org-create step: type the org name → the SUBMIT provisions
    # (tenant-provision with the typed name; 201 carries the plaintext).
    expect(page.locator("body")).to_contain_text("Create your Organization", timeout=10_000)
    page.get_by_label("Organization name").fill("acme")
    page.get_by_role("button", name="Create Organization").click()
    # Provisioned: the org name becomes the welcome-card eyebrow (#2912 — the
    # h1 is now the STAGE, so the provisioned org is the eyebrow above it), and
    # the header exit is enabled once an org exists.
    expect(page.locator(".welcome-eyebrow")).to_have_text("Welcome Team", timeout=20_000)
    # Escape hatch: the header 'Open my dashboard →' (enabled once the org
    # exists) → dashboard shell at /. Scoped to the header — the done-step
    # wizard carries a same-named button.
    page.locator("header").get_by_role("button", name="Open my dashboard →").click()
    # #2744: the exit lands on the local dashboard SHELL root (a hash route is
    # allowed; any other path/query is not — the pre-migration pin was exact).
    expect(page).to_have_url(
        re.compile("^" + re.escape(DASHBOARD_URL) + r"(#.*)?$"), timeout=15_000)
    expect(page.locator("body")).to_contain_text("Graphs & Access", timeout=15_000)
