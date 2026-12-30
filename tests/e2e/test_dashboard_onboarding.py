"""#1997 (W1) onboarding wizard e2e (RUN_DASHBOARD_E2E opt-in, two-origin harness).

Journey coverage: the 5 HUMAN wizard steps (org-create →
fork card → connect-consent → data sources → done), the fork checkpoint (self + build;
the build pick records NO catalog-presented step — #3913), the connect step's
key affordances, and the re-entry card.
The done step exits WITHOUT patching onboarding_complete (accept-and-drop).

#2710 / #2711 / #2755 / #2756 (2026-09-09 connect-step fixes) brought this spec
to the SHIPPED post-#2698 UI and added the owner/admin connect branch:
  - the connect step has 4 harness FAMILIES (Claude / Codex / Cursor / Pi)
    with a second-level SURFACE row (#2912): Claude → Code / Desktop / Web,
    Codex → CLI / Desktop. ChatGPT is key-less OAuth and is filtered OUT of
    the wizard chooser (#2698);
  - the dead pre-#2698 "Copy setup" button is gone — setup content is a
    WizardPromptCard with its own Copy control;
  - an owner/admin who lands on the connect step with no in-memory key gets an
    in-flow mint CTA (never-expiring) + a paste escape, and leaving the wizard
    must NOT pop the shared key-create modal (either exit path); #3783: when the
    org ALREADY holds a usable durable key (its plaintext is shown once and is
    not in memory), the step offers that existing key instead of the mint CTA —
    minting a second there spent the free tier's whole key allowance;
  - #2865: the connect chooser is no longer owner/admin-only — a member with
    no key reaches the key-less OAuth Claude Desktop/Web leaves (asserted in
    `test_member_without_key_reaches_keyless_claude_connectors`); on a KEYED
    leaf a member still gets the paste escape only (never the mint CTA, which
    would 403 server-side);
  - the shown-once key row must not overflow at any phone width;
  - WizardPromptCard must not nest interactive elements, and a drag-select
    inside it must not overwrite the clipboard;
  - Codex has a CLI/Desktop surface toggle and Desktop reaches
    ~/.codex/config.toml.

Test-review hardening (2026-09-10): mock `role`/`mint_status`/`key_rows` cover
the paste REFUSAL paths and the 402 mint cap (a rejected paste must never
advance, and a capped mint must keep the paste escape), the mint-free exit is
asserted for BOTH wizard exits, the connect step's own advance is exercised and
now proves it writes NO `harness-connected` checkpoint (#3428/#2937 — the
assertion is the opposite of the one this line used to index), the drag-select
check proves a selection was
actually made, the clipboard assert compares against the card's own text, the
390px check is bracketed across widths with an over-long token and covers the
build fork's FOURTH key row, and the catalog check is backed by a registry-only
mock name (not the offline fallback).

**CI lane:** this spec is opt-in (`RUN_DASHBOARD_E2E`) and, since #4221, IS
wired into `.github/workflows/ci.yml` — the `dashboard-e2e` job's step runs it
alongside `test_keys_table_mixed.py` / `test_graphs_management.py` /
`test_ship_test_onboarding.py`, against the same two-origin harness. Run it
locally against a fresh `dist/` whenever the connect step changes.
"""
from __future__ import annotations

import json
import os
import re
import time
from urllib.parse import parse_qs

import pytest
from playwright.sync_api import Page, expect

if not os.environ.get("RUN_DASHBOARD_E2E"):
    pytest.skip("dashboard e2e: opt-in via RUN_DASHBOARD_E2E=1", allow_module_level=True)

# #11057: the browser-free half of "which tile did that dialog open" — importable
# and testable without this module's opt-in (see the module's own docstring).
from tests.e2e.dialog_tile_key import tile_key_for_dialog_name
from tests.e2e.test_session_login_flow import (
    APP_HOST,
    AUTH_HOST,
    DASHBOARD_URL,
    _bff_path,
    _goto_local_dashboard,
    _is_bff_api,
    _preflight_local_servers,
    _proxy_body,
    _seed_local_session_cookie,
)


def _query_org_id(url: str) -> str:
    """Return the first ``org_id`` query parameter from a request URL."""
    return (parse_qs(url.partition("?")[2].partition("#")[0]).get("org_id") or [""])[0]


@pytest.fixture(scope="module", autouse=True)
def _local_preview_servers() -> None:
    """#2744: fail fast (one clear error) when :8788/:8790 are not serving."""
    _preflight_local_servers()

# #2698: ChatGPT is key-less OAuth — deliberately NOT a wizard harness choice.
# #2912: level 1 = the harness family, level 2 = the surface (only Claude and
# Codex have one).
WIZARD_HARNESS_FAMILIES = ["Claude", "Codex", "Grok Build (Cursor)", "Pi", "Hermes", "Antigravity",
                           "ChatGPT", "Grok Bot"]
WIZARD_CLAUDE_SURFACES = ["Claude Code", "Claude Desktop", "Claude Web"]
WIZARD_CODEX_SURFACES = ["Codex CLI", "Codex Desktop"]

MINTED_KEY = "tt_minted_0123456789abcdef0123456789abcdef"
# #2711: a realistic worst case for the unbreakable token (72 chars, no
# separators) — the pre-fix row pushed Copy off-screen at 390px.
LONG_MINTED_KEY = "tt_" + "0123456789abcdef" * 4 + "beef"
PASTED_KEY = "tt_connect_abcdef0123456789"
PASTED_KEY_2 = "tt_connect_fedcba9876543210"
# A never-expiring durable row matching PASTED_KEY (durableConnectKey resolves
# the pasted plaintext against the org's key rows — an unknown key is refused).
DURABLE_ROW = {"id": "k-paste", "name": "agent key", "key_prefix": PASTED_KEY[:10],
               "created_via": "dashboard", "enabled": True, "expires_at": None,
               "revoked_at": None}

# #3513: the Data-sources step renders its grid from the onboarding projection
# (`MemorySources state={onboarding}` — main.jsx). `_wire` DEFAULTs to a 401,
# which leaves `onboarding` null and the step renders its "Couldn't load memory
# sources" card INSTEAD of the grid — so any spec that asserts the grid must
# SERVE a projection. `fork` is deliberately ABSENT: the re-entry door then
# resumes ON the fork card (`resumeStep` → step 1, #2005) and `_walk_to_connect`
# reaches the connect step. `github_connected` is false so the done screen CAN be
# checked for the ABSENCE of the deleted incomplete-setup variant ("GitHub was not
# connected" — #14907 wave 3 removed it: a data source must never be reported on a
# page that is not about it).
GRID_PROJECTION = {"org_id": "team_o", "status": "active",
                   "onboarding_complete": False, "completed_steps": [],
                   "session_recording": False, "github_connected": False}


def _row(prefix: str, **over) -> dict:
    """A key row matching `prefix`, overridable for the refusal cases."""
    row = {"id": f"k-{prefix}", "name": "agent key", "key_prefix": prefix[:10],
           "created_via": "dashboard", "enabled": True, "expires_at": None,
           "revoked_at": None}
    row.update(over)
    return row


def _session(user_id: str) -> dict:
    return {"access_token": "fake.eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.sig",
            "refresh_token": "rt", "expires_in": 3600,
            "expires_at": int(time.time()) + 3600, "token_type": "bearer",
            "user": {"id": user_id, "email": f"{user_id}@premise-labs.dev",
                     "user_metadata": {"display_name": "Onboarding Test"}}}


def _seed_cookie(page: Page, user_id: str) -> None:
    # #2744: seed BOTH the loopback (what the local preview reads) and the
    # prod parent-domain cookie (session-coherent intercepted redirects).
    _seed_local_session_cookie(page, user_id, _session(user_id))


def _wire(page: Page, *, seed_objects: list = None,  # noqa: RUF013
          role: str | None = None, key_rows: list | None = None,
          max_api_keys: int | None = None,
          minted_key: str = MINTED_KEY, mint_status: int = 200,
          mint_error_detail: str = "API key cap reached",
          onboarding_projection: dict | None = None,
          demand_failures: list | None = None,
          orgs: list[dict] | None = None,
          org_keys: dict[str, str] | None = None,
          demand_get_statuses: list | None = None,
          demand_partial: bool = False,
          demand_seed: dict[str, list[tuple[str, int]]] | None = None,
          target=None) -> dict:
    """Route harness: the API mocks for the wizard journey. Returns the
    capture dict ({objects, points, state_patches, org_create, checkpoint,
    mint}).

    `role` mirrors the /v1/organizations membership role — the connect step branches on
    it (owner/admin → harness tabs + prompt cards; member → paste escape only).
    Omitting it (the pre-#2710 shape) is the MEMBER path.
    `key_rows` is the org's key table — durableConnectKey resolves a pasted
    plaintext against it (so a refusal case is just a differently-shaped row).
    `mint_status` fails POST /v1/team/keys (402 = the tier cap, the only
    reachable non-transport mint failure).
    `onboarding_projection` serves `GET /v1/onboarding/state` (default: none —
    the pre-existing 401 fall-through, so `serverHarnessConnected` stays false).
    `demand_failures` (#3514/#15900) is a QUEUE of failure specs returned by
    `POST /v1/data-sources/demand` (`int` status or `(status, body[, committed])`).
    `orgs`, `org_keys`, `demand_get_statuses`, `demand_partial`, and `demand_seed`
    parameterize multi-org switching, no-org empty state, partial history, and
    access denial / recovery journeys.

    The popup's TRANSIENT loading state cannot be sampled through a SYNC ROUTE
    HANDLER (what this harness builds): the handler runs on the test thread, so
    holding the response open blocks the very thread that would have to read the
    DOM — the assertion could only ever sample the settled state (measured: it
    did exactly that, 10/10 polls read "Recorded"). It is therefore driven from
    the PAGE instead, by `_hold_demand_response` (which patches the page's own
    `fetch`, so the request is still really made and React is really in `sending`
    for the whole hold), and sampled in the browser by
    `test_focus_stays_in_the_dialog_while_the_post_is_in_flight` (it asserts
    `aria-busy="true"` AND that focus stays inside the dialog while it is true).
    What the two JS suites still own is the half they settle more cheaply and
    deterministically than a browser run: the state machine
    (`demandCapture.test.js`, a node unit suite) and the disabled binding + the
    sending label (`demandCaptureRender.test.js`, a static source pin).
    #3428/#2937 (lane B3, review cycle 2 P2-2): the wizard reads `st.onboarding`,
    so this is the runtime seam that makes the Connected screen reachable — it
    turns the capture-tense gating from source-pinned into runtime-proven.
    """
    cap = {"objects": [], "points": [], "state": [], "org_create": [],
           "checkpoint": [], "mint": [], "capabilities": 0,
           # #3514 / #15900: every demand POST (body, idempotency header, pinned
           # Organization, outcome) and every history GET (pinned Organization).
           "demand": [], "demand_gets": []}
    demand_remaining = list(demand_failures or [])
    demand_get_remaining = list(demand_get_statuses or [])
    seed_objects = seed_objects or [{"id": "obj-1", "name": "Onboarding Test", "objectKind": "project", "status": "in_progress"}]
    rows = key_rows if key_rows is not None else []

    default_org_id = (
        onboarding_projection.get("org_id", "team_o")
        if isinstance(onboarding_projection, dict) and "org_id" in onboarding_projection
        else "team_o"
    )
    org_row = {"org_id": default_org_id, "name": "Onboarding Test"}
    if role is not None:
        org_row["role"] = role
    if orgs is not None:
        org_rows = [{**row, **({"role": role} if role is not None and "role" not in row else {})} for row in orgs]
    else:
        org_rows = [{**org_row, "org_name": "Onboarding Test"}]
    org_by_id = {row["org_id"]: row for row in org_rows if row.get("org_id")}
    key_map = dict(org_keys or {})
    seeded_clicks = {
        oid: {k: v for k, v in items}
        for oid, items in (demand_seed or {}).items()
    }

    def _org_key(oid: str) -> str:
        if oid in key_map:
            return key_map[oid]
        if oid == default_org_id:
            return "a" * 32
        slug = re.sub(r"[^A-Za-z0-9]", "", oid or "org") or "org"
        return (slug * ((32 // len(slug)) + 1))[:32]

    def handle(route):
        url = route.request.url
        method = route.request.method
        # #1828: loadAll pins ?org_id= on overview reads — match on the
        # query-stripped path so /v1/team/keys?org_id=… still resolves.
        path = _bff_path(url)
        if _is_bff_api(url):
            if path.endswith("/v1/organizations") and method == "GET":
                # #2494: the mock's org row must carry the name in the field the
                # dashboard reads (`org_name`) — otherwise the account menu's
                # organization row renders "No organization".
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps(org_rows))
                return
            if path.endswith("/v1/team/keys") and method == "POST":
                # #2710: the wizard's mint CTA rides this endpoint. The body is
                # captured so the journey can assert it carries NO expires_in
                # (Never-only embed contract, #2426 decision 2).
                cap["mint"].append(json.loads(route.request.post_data or "{}"))
                if mint_status != 200:
                    route.fulfill(status=mint_status, content_type="application/json",
                                  body=json.dumps({"detail": mint_error_detail}))
                    return
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"id": "k-mint", "key": minted_key,
                                               "api_key": minted_key,
                                               "expires_at": None,
                                               "created_via": "dashboard"}))
                return
            if path.endswith("/v1/session/key") and method == "POST":
                # #2167: the mount NEVER mints a bootstrap key (the old
                # tt_onb_key mint mock is gone) — loud 500 + counter so a
                # regression mint fails the journey instead of silently
                # passing the wizard walk.
                cap["session_key_posts"] = cap.get("session_key_posts", 0) + 1
                route.fulfill(status=500, content_type="application/json",
                              body=json.dumps({"detail": "#2167 zero-mint tripwire"}))
                return
            if path.endswith("/v1/team") or path.endswith("/v1/team/"):
                req_org_id = _query_org_id(url)
                active_org = org_by_id.get(req_org_id) or (org_rows[0] if org_rows else org_row)
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({**active_org, "tier": "free", "graph_ready": True,
                                               **({"max_api_keys": max_api_keys} if max_api_keys is not None else {}),
                                               "point_count": 0,
                                               "subscription_status": "active",
                                               "checkout_price_ids": {"solo": "price_solo", "pro": "price_pro", "team": "price_team"},
                                               "write_ops_limit": 1000, "write_ops_used": 0}))
                return
            if path.endswith("/v1/capabilities") and method == "GET":
                # #2004 (W8): the registry-backed build catalog. The mock
                # returns a module name that exists ONLY here, so the fork test
                # can tell a registry-backed render from the static offline
                # fallback (wizardFlow.js BUILD_CATALOG_PLACEHOLDER).
                # #2763 (fixed): the fetch is gated on the FORK CARD — the step
                # that renders the catalog — so this payload reaches it and
                # REPLACES the static placeholder (never merges). The test
                # asserts the registry-only name below and the fallback's
                # absence.
                cap["capabilities"] += 1
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"modules": [
                                  {"name": "Registry-only module", "kind": "extractor",
                                   "description": "present only in the mocked registry"}]}))
                return
            if path.endswith("/v1/sessions") or path.endswith("/v1/team/keys") or path.endswith("/backups"):
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"sessions": [], "keys": rows, "backups": []}))
                return
            if path.endswith("/v1/objects") and method == "POST":
                body = json.loads(route.request.post_data or "{}")
                cap["objects"].append(body)
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps(seed_objects[0]))
                return
            if path.endswith("/v1/points") and method == "POST":
                body = json.loads(route.request.post_data or "{}")
                cap["points"].append(body)
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"id": "point-1", "content": body.get("content", "")}))
                return
            # #3514 (epic #1714 J4): the coming-soon click. The body is
            # captured so the record's contract (which integration, which
            # surface, the CLICK action) and the idempotency header are asserted
            # from what the browser actually sent — never from the client
            # module's own constants.
            if path.endswith("/v1/data-sources/demand") and method == "GET":
                org_id = _query_org_id(url)
                if demand_get_remaining:
                    spec = demand_get_remaining.pop(0)
                    st, payload = spec if isinstance(spec, tuple) else (spec, {"detail": "demand history refused"})
                    cap["demand_gets"].append({"org_id": org_id, "status": st})
                    route.fulfill(status=st, content_type="application/json", body=json.dumps(payload))
                    return
                cap["demand_gets"].append({"org_id": org_id, "status": 200})
                totals: dict[str, int] = dict(seeded_clicks.get(org_id, {}))
                seen_keys: set[tuple[str, str]] = set()
                for d in cap["demand"]:
                    if d.get("committed") and d.get("org_id") == org_id:
                        k = d["body"].get("integration_key")
                        ikey = d.get("idempotency_key") or ""
                        if (k, ikey) not in seen_keys:
                            seen_keys.add((k, ikey))
                            totals[k] = totals.get(k, 0) + 1
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({
                                  "ok": True, "source": "local_jsonl",
                                  "truncated": bool(demand_partial), "org_key": _org_key(org_id),
                                  "demand": [{"integration_key": k, "click_count": v,
                                              "org_count": 1} for k, v in totals.items()],
                              }))
                return
            if path.endswith("/v1/data-sources/demand") and method == "POST":
                body = json.loads(route.request.post_data or "{}")
                org_id = _query_org_id(url)
                ikey = route.request.headers.get("x-idempotency-key")
                entry = {
                    "body": body,
                    "idempotency_key": ikey,
                    "org_id": org_id,
                }
                cap["demand"].append(entry)
                if demand_remaining:
                    spec = demand_remaining.pop(0)
                    if isinstance(spec, tuple) and len(spec) == 3:
                        status, payload, committed = spec
                    elif isinstance(spec, tuple):
                        status, payload = spec
                        committed = False
                    else:
                        status = spec
                        payload = {"detail": {
                            "recorded": False,
                            "message": "the click was not recorded — please retry",
                        }}
                        committed = False
                    entry["status"] = status
                    entry["committed"] = bool(committed)
                    route.fulfill(status=status, content_type="application/json",
                                  body=json.dumps(payload))
                    return
                key = body.get("integration_key")
                matching_prior = any(
                    d.get("committed") and d.get("org_id") == org_id
                    and d["body"].get("integration_key") == key
                    and d.get("idempotency_key") == ikey
                    for d in cap["demand"][:-1]
                )
                writes_before = len({
                    d.get("idempotency_key")
                    for d in cap["demand"][:-1]
                    if d.get("committed") and d.get("org_id") == org_id
                    and d["body"].get("integration_key") == key
                }) + int(seeded_clicks.get(org_id, {}).get(key, 0))
                replayed = matching_prior
                entry["status"] = 200
                entry["replayed"] = replayed
                entry["committed"] = True
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({
                                  "ok": True, "integration_key": key,
                                  "org_key": _org_key(org_id),
                                  "replayed": replayed,
                                  "click_count": writes_before + (0 if replayed else 1)}))
                return
            if path.endswith("/v1/onboarding/state") and method == "GET":
                # #3428/#2937 (lane B3, review cycle 2 P2-2): the runtime seam
                # for the Connected screen. The app reads `st.onboarding`, so
                # the projection must be WRAPPED — a bare projection would be
                # silently ignored and the branch would stay unreachable.
                req_org_id = _query_org_id(url)
                if onboarding_projection is None:
                    route.fulfill(status=401, content_type="application/json", body="{}")
                    return
                proj = onboarding_projection(req_org_id) if callable(onboarding_projection) else (
                    onboarding_projection[req_org_id]
                    if isinstance(onboarding_projection, dict)
                    and req_org_id in onboarding_projection
                    and isinstance(onboarding_projection[req_org_id], dict)
                    else onboarding_projection
                )
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"onboarding": proj}))
                return
            if path.endswith("/v1/onboarding/state") and method == "PATCH":
                cap["state"].append(json.loads(route.request.post_data or "{}"))
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"onboarding_complete": True}))
                return
            # #1997 (W1): a RETURNING user's org-create step used to post to
            # /v1/onboarding/team (one-shot team_created → 409 → advance).
            # #2323 (Option B): org-holding accounts now see a read-only
            # step — this stub stays as a loud tripwire (cap['org_create']
            # must stay EMPTY on the journey) rather than a silent 409.
            if path.endswith("/v1/onboarding/team") and method == "POST":
                cap["org_create"].append(json.loads(route.request.post_data or "{}"))
                route.fulfill(status=409, content_type="application/json",
                              body=json.dumps({"detail": "Sub-team already created"}))
                return
            # #1997 (W1), revised by #3913: the fork checkpoint is the ONLY
            # client write — `catalog-presented` must never appear here (the
            # assertions below pin exactly that).
            if path.endswith("/v1/onboarding/state/checkpoint") and method == "POST":
                body = json.loads(route.request.post_data or "{}")
                cap["checkpoint"].append(body)
                fork = body.get("fork")
                onboarding = {"fork": fork, "status": "active",
                              "onboarding_complete": False, "completed_steps": []}
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"created_steps": [], "noop_steps": [],
                                                "onboarding": onboarding}))
                return
            if path.endswith("/v1/onboarding/github/connect") and method == "POST":
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"auth_url": "https://github.com/login/oauth/authorize?fake"}))
                return
            if path.endswith("/v1/onboarding/github/status"):
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"connected": False, "repos_count": None}))
                return
            route.fulfill(status=401, content_type="application/json", body="{}")
            return
        if url.startswith(AUTH_HOST):
            from tests.e2e.test_session_login_flow import AUTH_ORIGIN
            _proxy_body(route, AUTH_ORIGIN + url[len(AUTH_HOST):], page)
            return
        if url.startswith(APP_HOST):
            local = DASHBOARD_URL.rstrip("/") + url[len(APP_HOST):]
            ctype = "application/javascript" if local.endswith(".js") else ("text/css" if local.endswith(".css") else "text/html")
            resp = page.request.get(local)
            route.fulfill(status=resp.status, content_type=ctype, body=resp.body())
            return
        route.continue_()

    (target or page).route("**/*", handle)
    return cap


def _walk_to_fork(page: Page) -> None:
    """Re-entry → the fork card, from wherever the Organization's state resumes.

    #2005 (W9): the re-entry door DERIVES its entry step from the per-org
    projection instead of restarting at step 0 (#2327), so this walk has two
    legitimate shapes for the SAME fixture account:

      * the projection is unmocked (the GET 401s — the DEFAULT in `_wire`), so
        there is no per-org state to resume: the door opens at STEP 0, the
        read-only org summary, which advances to the fork card. That is the
        first-timer shape and the branch below still asserts it (#2323: an
        account that already holds an org never mints a second one).
      * the projection IS served and carries no fork VALUE: the once-per-org
        fork question is open, so the door lands ON the fork card and step 0 is
        skipped — which is the point of the change ("resume setup goes back to
        creating a new org again" was the live defect).

    Journeys whose projection already carries a fork value resume PAST this
    card entirely; they do not call this helper.
    """
    # #2744: the DOCUMENT always loads from the local built-dist preview.
    _goto_local_dashboard(page)
    expect(page.locator("body")).to_contain_text("Continue setup", timeout=20_000)
    page.get_by_role("button", name="Continue setup").click()
    # Either landing is valid here, so wait for the stage heading to settle on
    # ONE of the two before deciding — never for a specific one.
    title = page.locator(".welcome-title")
    expect(title).to_have_text(
        re.compile("Your Organization|Choose how you'll use Tortoise"), timeout=10_000)
    if title.inner_text().startswith("Your Organization"):
        # STEP 0: create/join org — an account that already holds an org sees a
        # read-only summary (never a second mint, #2323) and advances. #2912:
        # the header h1 names the stage for this read-only state. #2364
        # round-1 (kept through the merge): the org-holder step must never
        # re-read the org-create title, wherever it renders.
        expect(page.locator("body")).not_to_contain_text("Create your Organization", timeout=10_000)
        expect(page.locator("body")).to_contain_text("You're set up in", timeout=5_000)
        page.get_by_role("button", name="Continue →").click()
    # STEP 1: fork card (was step 2 before orientation removal).
    expect(page.locator("body")).to_contain_text("Choose how you'll use Tortoise", timeout=10_000)


def _walk_to_connect(page: Page) -> None:
    """The shared prefix of every journey: re-entry → (step 0 when the
    projection carries no per-org state) → fork SELF → connect. The account
    already holds an org (_wire's team_row). #2005 (W9): the entry step is
    derived, so the step-0 read-only summary is the branch `_walk_to_fork`
    takes only when the GET /v1/onboarding/state mock 401s."""
    _walk_to_fork(page)
    # #3218: the self-fork option is first-person now.
    page.get_by_role("button", name="For my internal setup").click()
    expect(page.locator("body")).to_contain_text("Connect your agent", timeout=10_000)
    # #14907: NOTHING is pre-selected any more (the state starts `null`), so the
    # connect page renders the picker and NO per-harness surface until a leaf is
    # picked — `wizardHarness && (…)` wraps every numbered block and the advance
    # button is `disabled` while the pick is empty. Every downstream journey in
    # this module was written against the old `useState('claude')` default, so the
    # shared walk now MAKES that pick explicitly instead of inheriting it. Two
    # clicks, deliberately: a family click only REVEALS its surfaces (#14907), it
    # does not select one.
    page.get_by_role("button", name="Claude", exact=True).click()
    page.get_by_role("button", name="Claude Code").click()
    # ⛔ #14907: the picker arm offers NO "Skip for now" — the advance is its only
    # forward control. Asserted from the BROWSER because the helpers themselves
    # take the advance when it exists, so a resurrected skip would be silently
    # ignored by every journey rather than caught.
    assert page.get_by_role("button", name="Skip for now").count() == 0, \
        "the connect step's picker arm must offer no 'Skip for now' (#14907)"


def _untick_all_harnesses(page: Page) -> None:
    """Clear the checklist (#14907 wave 3 made the picker MULTI-select).

    Journeys written for the single-select model switch surfaces mid-test; with a
    checklist, clicking a second surface ADDS it, so the page keeps the first
    harness's blocks and the next assertion counts two leaves' worth. Clearing
    first restores the single-harness premise those journeys were written on.

    A surface is toggled off by clicking it; a single-surface FAMILY is toggled by
    clicking the family row (its click both reveals and toggles). A multi-surface
    family's row only reveals, so it is left alone.

    ⛔ #14907 wave 3: the "is it ticked?" signal used here is `data-picked` on the
    FAMILY row, deliberately NOT an ARIA attribute. The row carries two facts and
    `main.jsx` gives each its own state (`aria-pressed` = a leaf of this family is
    ticked, `aria-expanded` = its surfaces are showing), but a journey that clears a
    checklist must not become the reason one of them can never be re-pointed — and
    the round that read "revealed" off `aria-pressed` did exactly this: a picked
    single-surface family read as unticked, so the loop clicked it forever
    (toggle off → row re-reads as unpressed → toggle on). A surface row's tick IS
    `aria-pressed`, because that button selects and does nothing else."""
    for _ in range(20):  # bounded: at most one click per ticked leaf
        pressed_surface = page.locator('.harness-surface[aria-pressed="true"]')
        if pressed_surface.count():
            pressed_surface.first.click()
            continue
        pressed_family = page.locator('.harness-family[data-picked="true"]')
        if pressed_family.count():
            pressed_family.first.click()
            continue
        return
    raise AssertionError("the harness checklist did not clear — refusing to loop forever")


def _pick_only(page: Page, family: str, surface: str | None = None) -> None:
    """Leave EXACTLY ONE harness ticked: `surface` of `family`, or the family
    itself when it has no surfaces (Cursor / Pi / ChatGPT)."""
    _untick_all_harnesses(page)
    if surface is not None:
        page.get_by_role("button", name=family, exact=True).click()
        page.get_by_role("button", name=surface).click()
    else:
        page.get_by_role("button", name=family, exact=True).click()


def _take_advance_warning(page: Page) -> None:
    """#14907 WAVE 3 (DECISION 13): take the advance warning if it is shown.

    Advancing the harness step with nothing observed for a harness this product
    CAN observe raises a warning dialog. It never blocks — "Continue anyway" is
    always offered — so every journey takes that control and says so, instead of
    the dialog being an invisible surprise for the assertions that follow.

    The dialog is deliberately absent for a leaf with no recorder (Claude Web and
    friends), which is pinned by its own test; here the helper is a no-op then.

    ⛔ WAIT FOR THE OUTCOME, never sample it. The handler awaits its own projection
    refresh before it decides, so right after the click the dialog is legitimately
    not on screen yet and an immediate `.count()` reads "no warning" — the helper
    then waits for the next page and finds it never came (measured: three journeys
    failed exactly that way). So wait for EITHER outcome and act on the one that
    arrived."""
    page.wait_for_function(
        """(expected) => !!document.querySelector("[role='dialog']")
            || ((document.querySelector(".welcome-title") || {}).textContent || "").trim() === expected""",
        arg="Data sources",
        timeout=15_000,
    )
    warn = page.get_by_role("dialog")
    if warn.count():
        expect(warn).to_contain_text("Continue anyway", timeout=10_000)
        warn.get_by_role("button", name="Continue anyway").click()


def _advance_connect_to_data_sources(page: Page) -> None:
    """Take the connect step's ONLY forward control (#14907).

    "Skip for now" is deleted from the picker arm — the advance is the only way
    forward and Back the only way out — so every journey that used to skip past
    connect takes the advance instead. It lands on the SAME step (the
    data-sources grid, index 3); the one difference is that the advance clears
    `wizardPaused` where the old skip set it, and #14907's done heading no longer
    distinguishes the two.

    The label is the advance's, and it is one of two literals: a keyed leaf reads
    "Done — continue to data sources" (the destination it actually goes to), a
    key-less OAuth leaf reads its own `HARNESS_CONTINUE_LABEL` ("I've connected it
    — Continue →"). Both are matched here so callers do not care which.
    """
    advance = page.get_by_role(
        "button",
        name=re.compile(
            r"Done — continue to data sources"          # keyed leaves (#14907)
            r"|I've connected it — Continue"             # key-less OAuth leaves
        ),
    )
    if advance.count():
        advance.first.click()
        _take_advance_warning(page)
    else:
        # ⛔ #14907 scoped "the advance is the only forward control" to the arm it
        # describes. The BUILD fork and the mint-cap remedy render NO advance
        # button at all — measured: the build fork's connect step offers exactly
        # ['← Back', 'Skip for now'] — so its skip is the only way forward and
        # reading the spec bullet literally here would strand the user with just
        # "← Back" (recorded as an OVERRIDES on PR #14918).
        page.get_by_role("button", name="Skip for now").click()
    expect(page.locator(".welcome-title")).to_have_text(
        "Data sources", timeout=10_000)


def _measure_key_row(page: Page) -> dict:
    """Measure the rendered shown-once key row: document overflow, the row's
    own overflow, and whether the Copy button is inside the viewport."""
    return page.evaluate("""() => {
      const code = [...document.querySelectorAll('code')].find(c => (c.textContent||'').trim().startsWith('tt_'));
      const row = code ? code.parentElement : null;
      const btn = row ? row.querySelector('button') : null;
      const b = btn ? btn.getBoundingClientRect() : null;
      return { scrollWidth: document.documentElement.scrollWidth,
               clientWidth: document.documentElement.clientWidth,
               rowOverflow: row ? row.scrollWidth - row.clientWidth : null,
               codeWidth: code ? Math.round(code.getBoundingClientRect().width) : null,
               viewport: window.innerWidth,
               copyBtnRight: b ? b.right : null };
    }""")


def _wait_until(fn, *, page: Page, timeout_ms: int = 5_000, message: str = "") -> None:
    """Bounded poll (the sync Playwright API's expect.poll is unavailable in
    this env) — replaces instantaneous reads that can race a React effect.

    ⛔ `page` IS REQUIRED, AND THE WAIT IS `page.wait_for_timeout()` — NEVER
    `time.sleep()`. Playwright's SYNC api runs the event loop on a DISPATCHER
    FIBER and switches into the caller's greenlet only while a Playwright call
    is in flight (`SyncBase._sync` → `wait_for_future(loop,
    self._dispatcher_fiber, task)`); route handlers run on the CALLER's
    greenlet, so they are dispatched only during a Playwright call. A
    `time.sleep()` poll holds that greenlet for the whole budget, so a request
    that lands mid-wait is never handled and the predicate can never observe it
    — no timeout value fixes it.

    That is what red-ed `dashboard-e2e` at `2963b8a44` (and passed the five
    heads before it): the capabilities poll below reads a HOST-side counter that
    only a route handler advances, so it returned immediately when the fetch had
    already been dispatched by the preceding `expect(...)` and span the full 5 s
    reporting `False` when it had not. Measured on playwright 1.62: a page fetch
    issued 1 s after the click was still uncounted after `time.sleep(3)`, and
    was counted after `page.wait_for_timeout(300)`.

    Making `page` required makes the unsafe spelling unrepresentable. Callers
    whose `fn` is itself a `page.evaluate(...)` are unaffected — an evaluate
    pumps too — but they pass `page` like everyone else so no call site can
    silently drift back to the dead-poll shape.
    """
    deadline = time.time() + timeout_ms / 1000
    last = None
    while time.time() < deadline:
        last = fn()
        if last:
            return
        page.wait_for_timeout(50)  # PUMPS the dispatcher: route handlers run here
    raise AssertionError(f"timed out after {timeout_ms}ms waiting for {message}: {last!r}")


def test_wait_until_pumps_the_dispatcher_so_a_late_route_handler_is_observed() -> None:
    """The HELPER's contract, with no browser — the `_wait_until` half of the
    `dashboard-e2e` red at `2963b8a44`.

    A route handler fires on the caller's greenlet, so a request that lands while
    `_wait_until` is polling is dispatched only on the next Playwright call. The
    stub page models exactly that: its `wait_for_timeout` is the pump, and the
    counter advances on the second pump — never before it. So this fails on a
    `time.sleep()` poll in BOTH directions: pre-fix the `page=` kwarg does not
    exist (TypeError), and a body reverted to `time.sleep` leaves `handled` at 0
    and times out. The browser half — the fork card's real fetch — stays in
    `test_first_timer_wizard_build_fork_records_no_catalog_presented`.
    """

    class _StubPage:
        """Stands in for a `Page`: `wait_for_timeout` IS the dispatcher pump."""

        def __init__(self) -> None:
            self.pumps = 0
            self.handled = 0

        def wait_for_timeout(self, ms: int) -> None:
            assert ms > 0, "a zero-length pump would not dispatch a pending handler"
            self.pumps += 1
            if self.pumps >= 2:  # the handler queued mid-wait runs HERE
                self.handled = 1

    stub = _StubPage()
    _wait_until(lambda: stub.handled == 1, page=stub, timeout_ms=2_000,
                message="a host-side counter that only a route handler advances")
    assert stub.handled == 1, "the poll returned without the handler ever running"
    assert stub.pumps >= 2, (
        "the poll must PUMP (page.wait_for_timeout) — a sleeping poll can never "
        "observe a handler that fires while it waits")


def _mint_from_connect(page: Page) -> None:
    """#2710: the documented connect-step path — mint from inside the wizard."""
    page.get_by_role("button", name="Create an API key").click()
    # #3232: the DEFAULT leaf (Claude Code) now renders TWO prompt cards
    # (set up + restart/verify), so this wait must name the first — a bare
    # locator is a Playwright strict-mode violation on any two-block leaf.
    expect(page.locator(".wizard-prompt-card").first).to_be_visible(timeout=10_000)


def _expect_left_wizard(page: Page) -> None:
    """Wait for the wizard TREE to be gone AND the dashboard to actually mount
    (a [data-tab=keys] nav button) — a stray queued modal is opened by a
    dashboard effect one tick after the wizard unmounts, so the absence check
    must not be an instantaneous snapshot."""
    expect(page.locator(".wizard-prompt-card")).to_have_count(0, timeout=15_000)
    expect(page.get_by_text("You're all set")).to_have_count(0, timeout=15_000)
    expect(page.locator(".harness-family")).to_have_count(0, timeout=15_000)
    expect(page.locator('[data-tab="access"]')).to_be_visible(timeout=15_000)
    page.wait_for_timeout(400)  # bounded: one settle tick after the mount


@pytest.mark.parametrize("website", ["", "acme.example"], ids=["skip", "background"])
def test_new_organization_website_and_first_action(page: Page, website: str) -> None:
    """A website import runs alongside setup and follows the map into a new tab."""
    _seed_cookie(page, "u-first-org")
    context = page.context
    _wire(page, role="owner", onboarding_projection=GRID_PROJECTION, target=context)
    org = {"org_id": "team_o", "org_name": "Acme", "role": "owner"}
    memberships = []
    imports = []
    finished = False
    spine_orgs = []

    def provision(route):
        # A concurrent invite appears first in the membership list, both
        # during setup and when the new map tab selects its organization.
        memberships.append({**org, "org_id": "team_other", "org_name": "Other"})
        memberships.append(org)
        route.fulfill(status=201, json={**org, "graph_name": "org_team_o"})

    def seed(route):
        req = route.request
        if req.method == "POST":
            imports.append((_query_org_id(req.url), req.post_data_json))
            route.fulfill(status=202, json={"job_id": "job-acme", "status": "started"})
        else:
            route.fulfill(json={"job_id": "job-acme", "status": "completed" if finished else "started"})

    def spine(route):
        spine_orgs.append(_query_org_id(route.request.url))
        items = [{"id": "acme-app", "name": "Acme App", "kind_label": "Product"}] if finished else []
        route.fulfill(json={
            "items": items, "total_count": len(items), "capabilities": {"can_write": True},
            "columns": [{"id": "products_features", "label": "Products & Features", "items": items}],
        })

    context.route("**/api/v1/organizations", lambda route: route.fulfill(json=memberships))
    context.route("**/api/provision", provision)
    context.route("**/api/v1/onboarding/seed-website**", seed)
    context.route("**/api/v1/sense-making/**", lambda route: route.fulfill(json={}))
    context.route("**/api/v1/sense-making/spine**", spine)
    _goto_local_dashboard(page)
    page.get_by_label("Organization name", exact=True).fill("Acme")
    site = page.get_by_label("Website (optional)")
    create = page.get_by_role("button", name="Create Organization")
    # Chromium can encode a space in a hostname as %20 or silently drop a tab.
    for invalid in ("bad address", "bad%20address.example", "bad\taddress.example"):
        site.fill(invalid)
        expect(site).to_have_attribute("aria-invalid", "false")
        create.click()
        expect(site).to_have_attribute("aria-invalid", "true")
        expect(page.get_by_role("alert").filter(has_text="website URL")).to_be_visible()
        assert not memberships and not imports
    site.fill(website)
    expect(page.get_by_label(re.compile("pricing", re.I))).to_have_count(0)
    create.click()
    expect(page.get_by_role("button", name="For my internal setup")).to_be_visible(timeout=10_000)
    if website:
        _wait_until(lambda: bool(imports), page=page, message="website submitted before connecting")
        assert imports[0][0] == org["org_id"]
        assert imports[0][1]["url"] == "https://acme.example"
        assert not imports[0][1].get("extra_urls")
    page.get_by_role("button", name="For my internal setup").click()
    page.get_by_role("button", name="Claude", exact=True).click()
    page.get_by_role("button", name="Claude Code").click()
    _advance_connect_to_data_sources(page)
    expect(page.locator(".website-seed")).to_have_count(0)
    _skip_data_sources_to_done(page)
    expect(page.get_by_role("link", name="See the map of my business")).to_have_attribute(
        "href", "/#/map/spine?org=team_o",
    )
    with context.expect_page() as opened:
        page.get_by_role("link", name="See the map of my business").click()
    business_map = opened.value
    try:
        expect(business_map.locator(".sm-spine-layout")).to_be_visible(timeout=15_000)
        expect(page.get_by_role("button", name="Make a decision")).to_be_visible()
        if website:
            expect(business_map.get_by_text("Reading your website", exact=False)).to_be_visible()
            expect(business_map.get_by_label("Website URL")).to_have_count(0)
            finished = True
            expect(business_map.locator('[data-spine-id="acme-app"]')).to_be_visible(timeout=10_000)
        else:
            expect(business_map.get_by_text("Your map is empty", exact=False)).to_be_visible()
            expect(business_map.get_by_label("Website URL")).to_be_visible()
        assert set(spine_orgs) == {org["org_id"]}
        assert len(imports) == (1 if website else 0)
    finally:
        business_map.close()


def test_first_timer_wizard_human_steps(page: Page) -> None:
    """#1997 (W1) + #2323 (Option B): a returning-style session (team
    exists, empty graph) walks the NEW 5 HUMAN steps (epic plan P1, #3513
    inserted data-sources at index 3):
    org-create/join → fork card → connect-consent → data-sources → done.
    The org-create step is a READ-ONLY summary for accounts that already
    hold an org — it NEVER mints a second org (cap['org_create'] stays
    empty). The done step exits WITHOUT patching onboarding_complete
    (accept-and-drop: the node's fork-aware gate owns completion).

    #2710/#2865: this journey is the MEMBER row (no role). #2865 removed the
    owner/admin-only gate on the connect chooser, so a member now REACHES the
    harness families; the member's key-LESS OAuth journey is asserted in
    `test_member_without_key_reaches_keyless_claude_connectors`. This journey
    lands on the DEFAULT leaf (Claude Code, a KEYED leaf), where a member still
    gets the paste escape ONLY — never the owner/admin mint CTA, which would
    403 server-side."""
    _seed_cookie(page, "u-onb")
    cap = _wire(page, key_rows=[DURABLE_ROW])
    _walk_to_connect(page)
    # #16779: Claude Code is now OAuth-first (keyless for members too). Switch to
    # Pi (the keyed local harness) to exercise the member paste-escape journey.
    _pick_only(page, "Pi")
    # #2865: the chooser is no longer owner/admin-only — a member reaches every
    # harness family (the OAuth leaves need no mint). #9660 added the ChatGPT
    # family, #15545 the Hermes one, #15607 the Antigravity one, and Grok Bot
    # makes EIGHT; the count is asserted
    # against the rendered row rather than derived, so a family disappearing is
    # a failure here.
    assert page.locator(".harness-family").count() == 8, \
        "members must reach the harness chooser (#2865 removed the role gate)"
    # #2912 (test-review P2): the member LEDE, measured rather than inferred.
    # Pi is KEYED, so the member paste lede stays.
    # "Pick which harness to connect." would be a lie here, and the string the
    # issue reported as vague must not come back.
    expect(page.locator(".welcome-lede")).to_have_text(
        "Paste an API key to connect your agent.", timeout=10_000)
    assert "Pick which harness to connect" not in page.locator(".welcome-lede").inner_text()
    assert "Connect Tortoise to your Organization" not in page.locator(".welcome-head").inner_text()
    # The mint CTA is owner/admin render-gated (POST /v1/team/keys is
    # _require_owner_admin server-side) — a member must never see a 403 button,
    # and on a KEYED leaf gets the paste row directly instead.
    assert page.get_by_role("button", name="Create an API key").count() == 0, \
        "members must not see the owner/admin mint CTA"
    expect(page.get_by_role("button", name="Use this key")).to_be_visible(timeout=5_000)
    page.get_by_label("Paste an API key").fill(PASTED_KEY)
    page.get_by_role("button", name="Use this key").click()
    # The pasted durable key is accepted (row-truth match) → the keyed leaf now
    # renders its setup prompt (procedure step 2) and the wizard can advance.
    expect(page.locator(".wizard-prompt-card").first).to_be_visible(timeout=5_000)
    # #3232: the default Claude Code leaf now renders the restart/verify block, so
    # its advance reads "Done — continue to data sources" (the same group as
    # Pi/Cursor); the single-block "I've set it up" label is for leaves with no
    # second part.
    # #14907: the wizard's forward control changed twice — "Skip for now" is
    # deleted from the picker arm (the advance is the ONLY forward control) and
    # the advance's label now names the step it actually goes to.
    expect(page.get_by_role("button", name="Done — continue to data sources")).to_be_visible(timeout=5_000)
    _advance_connect_to_data_sources(page)
    # #3513: the connect step's Skip now lands on the DATA-SOURCES step (index
    # 3) — the integrations grid — not on done. It is the single source-list
    # presentation in the product. The GRID itself is asserted in the dedicated
    # grid specs below: it renders only from a served onboarding projection
    # (GRID_PROJECTION), while this journey deliberately keeps `_wire`'s default
    # 401 so the walk still exercises the step-0 read-only org summary shape.
    expect(page.locator(".welcome-title")).to_have_text(
        "Data sources", timeout=10_000)
    # #14918 review cycle 6: the data-sources step now carries ONE forward
    # control. Its old `Skip` set `wizardPaused` and advanced to the SAME index
    # as `Continue`, and `wizardStageLabel` no longer selects on `paused`, so the
    # two were identical in outcome. Continue does NOT block on an incomplete
    # connection (blocking an opt-in wizard is worse than a partial state), so
    # it is the control that advances here.
    page.get_by_role("button", name="Continue →", exact=True).click()
    # STEP 4: done — NO `harness-connected` write and NO onboarding_complete
    # PATCH (the node's gate owns completion; accept-and-drop).
    # ⛔ #14907 WAVE 3 (DECISION 12): the last page is a SUCCESS SCREEN. Its
    # heading is one string in every connection state. This walk reaches it with nothing
    # connected and must read the same page — that is the point of the change:
    # the connection is reported on the HARNESS step now, not here.
    expect(page.locator(".welcome-title")).to_have_text("You're all set", timeout=10_000)
    expect(page.locator(".welcome-lede")).to_have_text(
        "What would you like to do first?", timeout=10_000)
    done = page.locator("div.done")
    expect(done.locator(".wizard-prompt-text")).to_have_count(0)
    expect(done.get_by_role("link", name="See the map of my business")).to_be_visible()
    done.get_by_role("button", name="Make a decision").click()
    # the owner's prompt, VERBATIM, in the block the copy button copies
    expect(done.locator(".wizard-prompt-text")).to_contain_text(
        "Let's use Tortoise Decide skill to determine what we should prioritize over the next two weeks.",
        timeout=10_000)
    expect(done.locator(".wizard-prompt-text")).to_contain_text(
        "Store the relevant business context, evidence and decision rationale in Tortoise "
        "so we can build on them in future sessions.")
    # Picking a question changes only the starter prompt. The repository
    # import is a separate action, not a fourth decision or a persona.
    expect(done.get_by_role("button", name="Copy the prompt")).to_be_visible(timeout=5_000)
    priority = done.get_by_role("button", name="What should we prioritize in the next two weeks?")
    expect(priority).to_have_attribute("aria-pressed", "true")
    done.get_by_role("button", name="Which assumption should we test next?").click()
    expect(done.locator(".wizard-prompt-text")).to_contain_text("which assumption about our product")
    done.get_by_role("button", name="Import repository docs and decisions").click()
    expect(done.locator(".wizard-prompt-text")).to_contain_text("tortoise_ingest")
    done.get_by_role("button", name="Should we build or buy?").click()
    expect(done.locator(".wizard-prompt-text")).to_contain_text(
        "build a capability in-house or adopt an existing tool", timeout=5_000)
    assert done.locator(".wizard-prompt-text").evaluate(
        "el => el.scrollHeight <= el.clientHeight + 1"
    ), "#15970: Step 5 Engineering prompt must render unclipped without vertical scroll"
    priority.click()
    expect(done.locator(".wizard-prompt-text")).to_contain_text(
        "what we should prioritize over the next two weeks", timeout=5_000)
    assert done.locator(".wizard-prompt-text").evaluate(
        "el => el.scrollHeight <= el.clientHeight + 1"
    ), "#15970: Step 5 Product prompt must render unclipped without vertical scroll"
    expect(done.locator(".done-payoff")).to_contain_text(
        "Your context, evidence, and decision are saved to Tortoise.", timeout=5_000)
    # and none of the deleted reporting (and no em dashes on Step 5)
    done_text = done.inner_text()
    assert "—" not in done_text, "#15763: Step 5 copy must not contain em dashes"
    for gone in ("We haven't seen", "GitHub was not connected", "Back to sources",
                 "Finish connecting", "Open Setup guide", "Go to dashboard"):
        assert gone not in done_text, f"#14907 wave 3 deleted this from the last page: {gone!r}"
    # The only exit is the header's ("Open my dashboard →") — the done step's own
    # "Go to dashboard" / "Open Setup guide" buttons were owner-rejected.
    page.locator("header").get_by_role("button", name="Open my dashboard →").click()

    # #2494: account menu expansion — after the dashboard loads ("Overview loaded"
    # status), click the account menu trigger and verify both labeled sections
    # (Personal Account with Log out, Organization with org name).
    expect(page.locator("body")).to_contain_text("Overview loaded", timeout=10_000)
    page.get_by_role("button", name=re.compile(r"^Account menu — .*")).click()
    account_menu = page.locator('.account-menu')
    expect(account_menu).to_be_visible(timeout=5_000)
    # Personal Account section: identity, Profile button, Log out button.
    expect(account_menu).to_contain_text("Personal Account")
    expect(account_menu.get_by_role("button", name="Profile")).to_be_visible()
    expect(account_menu.locator('.account-menu-logout')).to_be_visible()
    expect(account_menu.locator('.account-menu-logout')).to_contain_text("Log out")
    # Divider between sections.
    expect(account_menu.locator('.account-menu-divider')).to_be_visible()
    # Organization section: org name, create button.
    expect(account_menu).to_contain_text("Organization")
    expect(account_menu).to_contain_text("Onboarding Test")
    expect(account_menu.get_by_role("button", name=re.compile(r"Create new organization"))).to_be_visible()
    # Close the menu (Escape key).
    page.locator('[aria-label^="Account menu —"]').press("Escape")
    expect(account_menu).not_to_be_visible()

    assert not any("onboarding_complete" in p for p in cap["state"]), \
        f"done step must NOT patch onboarding_complete: {cap['state']}"
    # #2323: an org-holding journey NEVER mints a second org through the
    # wizard org-create step.
    assert cap["org_create"] == [], f"#2323 violated: org_create fired: {cap['org_create']}"
    # #2167: the whole wizard journey issues ZERO POST /v1/session/key (the
    # mount mint is deleted; connect-step durable sourcing is #2211-owned and
    # rides POST /v1/team/keys)
    assert cap.get("session_key_posts", 0) == 0, f"zero-mint violated: {cap.get('session_key_posts')} session-key POSTs"


def test_data_sources_grid_renders_in_order_and_continue_reaches_done(page: Page) -> None:
    """#3513: the Data-sources step renders the integrations grid as the single
    source-list presentation — shipped tiles first in the pinned order, the
    Coming-soon group LOWER in the same grid at FULL contrast with a badge and
    never disabled — and Continue reaches `done` at index 4."""
    _seed_cookie(page, "u-onb")
    _wire(page, key_rows=[DURABLE_ROW], onboarding_projection=GRID_PROJECTION)
    _walk_to_connect(page)
    # #14907: "Skip for now" is deleted from the connect step; the advance is the
    # only forward control and lands on the same data-sources step.
    _advance_connect_to_data_sources(page)
    expect(page.locator(".integrations-grid")).to_be_visible(timeout=10_000)
    # the sr-only step count reads "of 5" (the literal regression this pins).
    # #15900: the six coming-soon tiles each carry an sr-only role=status
    # announcement inside the wizard, so a descendant locator matched seven
    # nodes and hit Playwright strict mode. Scope to the step announcement's
    # OWN direct child span inside `.wizard`.
    expect(page.locator(".wizard > span.sr-only[role='status']")).to_contain_text("of 5", timeout=5_000)
    # RENDER ORDER is asserted on the DOM, not inferred from the array literal:
    # sessions → issues → docs, then the coming-soon group.
    keys = page.locator(".integration-tile").evaluate_all(
        "els => els.map(e => e.dataset.integrationKey)")
    # #14907: the wizard mount EXCLUDES the recording tile — recording is decided
    # on the harness step (block 4) — so `agent_sessions` must not lead the grid
    # here at all. That exclusion is the user-visible fix; asserting the new first
    # two keys AND the tile's absence is what makes a revert red.
    assert keys[:2] == ["github_issues", "github_documents"], keys
    assert "agent_sessions" not in keys, \
        f"the wizard mount must not present the recording tile: {keys}"
    assert {"slack", "linear", "supabase_org", "asana", "google_drive",
            "notion"}.issubset(set(keys[2:])), keys
    # a coming-soon tile: badge, full contrast, still clickable (never disabled)
    coming = page.locator(".integration-tile.coming-soon").first
    expect(coming.locator(".integration-badge")).to_have_text("Show interest")
    assert coming.is_disabled() is False, "a coming-soon tile must stay clickable (the click is the signal)"
    assert coming.evaluate("el => getComputedStyle(el).opacity") == "1", \
        "a coming-soon tile must be FULL contrast — never opacity-muted into reading as disabled"

    # #8327 review P1: the panels must ACTUALLY collapse. `.toggle-row` sets
    # `display: flex` (author origin outranks the UA `[hidden]` sheet), so the
    # `hidden` attribute alone left all four panels on screen while each tile's
    # aria-expanded advertised the opposite. Assert the COMPUTED display, not
    # the attribute: the recording tile opens two sibling panels by default,
    # and expanding another tile collapses them (one at a time).
    def _visible_panel_count() -> int:
        return page.locator(".integration-panel").evaluate_all(
            "els => els.filter(e => getComputedStyle(e).display !== 'none').length")

    # ⛔ #14907: the sessions panel is SETTINGS ONLY. Recording is decided on the
    # harness step (block 4), and the recording TILE is excluded from the wizard
    # mount, so this page must render NO sessions panel at all — the old
    # "default-open tile shows two panels" premise is gone with the tile.
    assert page.locator("#integration-panel-sessions").count() == 0, \
        "the wizard mount must render no sessions panel (#14907: settings only)"
    expect(page.locator("#integration-panel-issues")).to_be_hidden()
    assert _visible_panel_count() == 0, \
        "no panel is open at entry — the wizard grid presents SOURCES, not recording"
    issues_tile = page.locator('.integration-tile[data-integration-key="github_issues"]')
    issues_tile.click()
    source_dialog = page.locator('.integration-source-modal[role="dialog"][aria-modal="true"]')
    expect(source_dialog).to_be_visible()
    expect(page.locator("#integration-panel-issues")).to_be_visible()
    assert _visible_panel_count() == 1, \
        "opening one source modal must display only that source panel"
    # #16013: close the source modal via Escape (#16013 review P2: this comment used
    # to claim "restoring focus" while asserting only that the dialog hid — the
    # restore was exercised by NO test in the repo, so a future edit to
    # openSourceModal/closeSourceModal would red nothing). The restore is DEFERRED
    # one animation frame (closeSourceModal → requestAnimationFrame → restoreFocus),
    # so this waits for it exactly as the coming-soon block below does.
    #
    # ⛔ THE FOCUS-IN PRECONDITION IS PART OF THE PROOF (#16013 review round 3):
    # `activeElement` is still the CLICKED TILE if the dialog never took focus, so the
    # poll below would return on its first tick and the block would go green while the
    # restore it names is never exercised. The sibling coming-soon block asserts this
    # too (the focused element is its Close button).
    # ⛔ ASSERT CONTAINMENT, NOT IDENTITY (#16032 review P2): the predicate this
    # started as (`getAttribute('role') == "dialog"`) pinned WHICH element inside the
    # dialog owns initial focus — today the container (`main.jsx` → `el.focus()`), but
    # the conventional alternative is the first focusable, which is the Close button
    # and carries no `role`, and the sibling dialog already argues for it. That edit
    # is legitimate and would have reddened this block with a message falsely saying
    # focus never moved in. `closest()` matches the container itself too, so this
    # holds for either convention — the same idiom used 3 screens down (~line 1311).
    _wait_until(lambda: page.evaluate(
        "() => !!(document.activeElement && document.activeElement.closest"
        " && document.activeElement.closest(\"[role='dialog']\"))"
    ), page=page,
        message="focus moved INTO the source modal before Escape — otherwise the "
                "restore assertion below cannot distinguish a restore from never leaving")
    page.keyboard.press("Escape")
    expect(source_dialog).to_be_hidden()
    _wait_until(lambda: page.evaluate(
        "() => document.activeElement && document.activeElement.dataset.integrationKey"
    ) == "github_issues", page=page,
        message="focus returned to the tile that opened the source modal, never <body>")
    # Continue does not block on an incomplete connection and reaches done.
    page.get_by_role("button", name="Continue →").click()
    expect(page.locator("div.done")).to_be_visible(timeout=10_000)
    # ⛔ #14907 WAVE 3: the incomplete-setup variant is DELETED. It printed
    # "GitHub was not connected, so issue and document indexing will start once
    # the connection completes" UNCONDITIONALLY whenever the Organization's GitHub
    # flag was off — including for a user who never opened the GitHub tile, on the
    # one page that is not about data sources (owner-rejected). Assert its absence
    # at both grains: the text and the gating flag.
    expect(page.locator("div.done")).not_to_contain_text("GitHub was not connected", timeout=5_000)
    # Step 5 opens on the choice, with prompts behind Make a decision.
    expect(page.locator(".welcome-lede")).to_have_text(
        "What would you like to do first?", timeout=5_000)
    page.get_by_role("button", name="Make a decision").click()
    expect(page.locator("div.done")).to_contain_text("Decide skill", timeout=5_000)


def test_coming_soon_modal_dialog_contract_and_skip_reaches_done(page: Page) -> None:
    """#3513 / #15900: the Coming-soon dialog's pinned contract — role=dialog,
    aria-modal, aria-labelledby on the "Coming soon" heading, Close as the only
    action, initial focus into the dialog, Escape closes and returns focus to
    the invoking tile — and the tile is keyboard reachable (Enter activates)."""
    _seed_cookie(page, "u-onb")
    _wire(page, key_rows=[DURABLE_ROW], onboarding_projection=GRID_PROJECTION)
    _walk_to_connect(page)
    # #14907: "Skip for now" is deleted from the connect step; the advance is the
    # only forward control and lands on the same data-sources step.
    _advance_connect_to_data_sources(page)
    expect(page.locator(".integrations-grid")).to_be_visible(timeout=10_000)

    dialog = page.locator("[role='dialog']")
    coming = page.locator(".integration-tile.coming-soon").first
    # keyboard reachability: the tile is a real tab stop and Enter activates it
    coming.focus()
    page.keyboard.press("Enter")
    expect(dialog).to_be_visible(timeout=5_000)
    assert dialog.get_attribute("aria-modal") == "true"
    assert dialog.get_attribute("aria-labelledby") == "integration-modal-title"
    expect(page.locator("#integration-modal-title")).to_have_text("Coming soon")
    # initial focus moved INTO the dialog (the Close button autofocuses)
    assert page.evaluate("() => document.activeElement && document.activeElement.textContent.trim()") == "Close"
    # Escape closes and returns focus to the invoking tile. The restore is
    # DEFERRED one animation frame (main.jsx closeComingSoon →
    # requestAnimationFrame → dialogFocus.restoreFocus), so an instantaneous
    # read samples <body> in the tick React detaches the focused Close button
    # (this is exactly how the spec redded dashboard-e2e on the first head).
    # The deferral is intentional and pinned by integrationsGridRender.test.js;
    # this side waits for it.
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    _wait_until(lambda: page.evaluate(
        "() => document.activeElement && document.activeElement.dataset.integrationKey") is not None,
        page=page,
        message="focus returned to the tile that opened the dialog, never <body>")
    # The single forward control reaches done (#14918 review cycle 6: the
    # redundant same-destination Skip is gone).
    page.get_by_role("button", name="Continue →", exact=True).click()
    expect(page.locator("div.done")).to_be_visible(timeout=10_000)


# ── #3514 (epic #1714 J4): the coming-soon click is RECORDED ───────────

#: The reveal control's accessible name. `comingSoonShowMoreLabel`
#: (integrationsGrid.js) builds it as ``Show ${hidden} more`` — i.e. `Show 3
#: more`, never a backslash. ONE compiled pattern, and the guard that uses it
#: self-checks its liveness (#3514 review P2): the pre-fix form was the RAW
#: string ``r"Show \\d+ more"``, whose pattern is `Show \\d+ more` — a LITERAL
#: backslash followed by `d+` — so `count() == 0` was true in EVERY code state
#: and the anti-rot guard the docstring promises did not exist.
_SHOW_MORE = re.compile(r"Show \d+ more")


def _open_grid(page: Page, **wire_kwargs) -> dict:
    """Walk to the Data-sources step with the grid rendered (the #3513 prefix).

    `wire_kwargs` go straight to `_wire` (`demand_failures=[503]` drives the
    failure path). Returns the capture dict so a spec can assert what the
    BROWSER sent rather than what the client module believes it sends.
    """
    _seed_cookie(page, "u-onb")
    cap = _wire(page, key_rows=[DURABLE_ROW], onboarding_projection=GRID_PROJECTION,
                **wire_kwargs)
    _walk_to_connect(page)
    # #14907: "Skip for now" is deleted from the connect step; the advance is the
    # only forward control and lands on the same data-sources step.
    _advance_connect_to_data_sources(page)
    expect(page.locator(".integrations-grid")).to_be_visible(timeout=10_000)
    return cap


def _open_coming_soon(page: Page, key: str | None = None, index: int = 0):
    """Open a coming-soon dialog BY TILE KEY (or position); returns (dialog, key).

    Keyboard activation — `focus` + Enter — because the tile is a real tab stop
    and Enter opening the dialog is #3513's pinned contract, so every spec that
    comes through here keeps that path exercised (the alternative, four
    hand-inlined copies of this walk, is what #8975's review P3 flagged: two of
    them were dead code).

    THE TWO DEFECTS THAT REDDED `dashboard-e2e` AT `6962fe46f` (#11057), both in
    THIS helper rather than in the app:

    1. `closeComingSoon` restores focus to the invoking tile ONE ANIMATION FRAME
       later (`requestAnimationFrame` → `dialogFocus.restoreFocus` — the
       deliberate deferral `test_coming_soon_modal_dialog_contract_and_skip_reaches_done`
       already waits for, and pins). A `focus()` issued before that frame is
       therefore UNDONE by it, and the Enter below activates the PREVIOUS tile.
       Settle that frame, then PROVE the focus state with a retrying assertion
       before sending the key.
    2. `tile_key` used to be `key or <the locator's own data attribute>`, i.e. the
       request echoed back to itself, so `assert opened_key == key` in the
       callers could NEVER red. With (1) live, the loop in
       `test_every_coming_soon_tile_captures_its_click` re-opened an already
       RECORDED tile, the equality still passed, and the spec then spent its
       time waiting on a control a recorded tile did not render — a CI timeout
       with no useful signal. The key now comes from the dialog's OWN body, so a
       wrong dialog reds HERE, immediately, naming the tile that opened.
    """
    tile = (page.locator(f'.integration-tile[data-integration-key="{key}"]') if key
            else page.locator(".integration-tile.coming-soon").nth(index))
    wanted = key or tile.get_attribute("data-integration-key")
    # (1) Let a previous dialog's deferred focus restore land BEFORE taking focus.
    # Two frames: the restore is itself scheduled in one, so the second is the
    # first in which its effect is guaranteed visible to this read.
    page.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    tile.focus()
    # A RETRYING, web-first assertion — not a one-shot read. `focus()` and
    # `press()` are not actionability-checked, so a stale restore can land a
    # frame later under load; the convergent practice is to prove the focus
    # state with an assertion that re-polls before the key is sent, never a
    # fixed sleep (Playwright's own writing-tests guidance, and every flake
    # playbook: `focus()` + `press()` race rendering). The two frames above
    # settle the app's KNOWN one-frame deferral; this proves the outcome.
    try:
        expect(tile).to_be_focused(timeout=5_000)
    except AssertionError as error:
        raise AssertionError(
            f"focus is not on tile {wanted!r} before Enter — a deferred restore stole it"
        ) from error
    page.keyboard.press("Enter")
    dialog = page.locator("[role='dialog']")
    expect(dialog).to_be_visible(timeout=5_000)
    # (2) The returned key is OBSERVED from the dialog, never the request echoed.
    return dialog, _dialog_tile_key(page, dialog)


def _tile_key_for_dialog_name(name: str, rendered: list) -> str:
    """Map the tile NAME a dialog renders to its integration key.

    Kept as a module-level alias so a spec reads as one walk; the body (and its
    own docstring) live in `tests/e2e/dialog_tile_key.py` (#10305's split,
    applied to this observation), and that body's browser-free TEST lives in
    `tests/test_dialog_tile_key.py`.

    ⛔ Deliberately NOT re-tested here. A test in THIS module runs only under
    `RUN_DASHBOARD_E2E=1`, so a copy below the opt-in would be the exact
    claim/reality mismatch #11057 review ISSUE-1 found — a "cheap arm" that only
    ever executes inside the expensive dashboard-e2e job it was extracted from.
    """
    return tile_key_for_dialog_name(name, rendered)


def _dialog_tile_key(page: Page, dialog) -> str:
    """The integration key of the tile the OPENED dialog describes."""
    name = dialog.locator("#integration-modal-body strong").first.inner_text()
    rendered = page.locator(".integration-tile.coming-soon").evaluate_all(
        "els => els.map(e => [e.dataset.integrationKey, e.getAttribute('aria-label') || ''])")
    return _tile_key_for_dialog_name(name, rendered)


def test_the_dialog_tile_key_alias_delegates_to_the_shared_mapping() -> None:
    """The module-level alias is the shared mapping — nothing more.

    The CASES that pin `tile_key_for_dialog_name` (the dialog decides the key,
    an unnameable name raises, whitespace/punctuation, the em-dash separator)
    live in `tests/test_dialog_tile_key.py`, which runs in every default python
    lane. They used to live HERE, below this module's `RUN_DASHBOARD_E2E`
    opt-in, where they reported `1 skipped` and executed nothing — the "cheap
    arm" only ever ran in this expensive job (#11057 review ISSUE-1).

    This module keeps the path exercised (the grid walk that calls the alias)
    without duplicating the mapping's suite in a place that cannot run it.
    """
    rendered = [("supabase_org", "Supabase \u2014 Show interest"),
                ("slack", "Slack \u2014 Show interest"),
                ("linear", "Linear \u2014 Show interest")]
    assert _tile_key_for_dialog_name("Slack.", rendered) == "slack"


def _hold_demand_response(page: Page, *, method: str = "POST") -> None:
    """Deterministically gate /v1/data-sources/demand fetch calls inside the page.

    Holding requests on the page side keeps the Playwright test thread free to
    sample `aria-busy="true"` and `document.activeElement`, or drive an org switch,
    without any brittle clock sleep. Call `_release_demand_hold(page)` when ready.
    """
    page.add_init_script("""
    (() => {
      const targetMethod = __TARGET_METHOD__
      const realFetch = window.fetch.bind(window)
      let holdDone = false
      try { holdDone = sessionStorage.getItem('__ttHoldDone') === '1' } catch {}
      window.__ttDemandHoldActive = !holdDone
      window.__ttDemandGates = []
      window.fetch = (input, init) => {
        const url = (typeof input === 'string') ? input : ((input && input.url) || '')
        const m = ((init && init.method) || (typeof input === 'object' && input && input.method) || 'GET').toUpperCase()
        if (!url.includes('/v1/data-sources/demand') || !window.__ttDemandHoldActive
            || (targetMethod !== 'ALL' && m !== targetMethod)) {
          return realFetch(input, init)
        }
        return new Promise((resolve, reject) => {
          window.__ttDemandGates.push({
            url,
            method: m,
            run: () => realFetch(input, init).then(resolve, reject),
          })
        })
      }
    })()
    """.replace("__TARGET_METHOD__", json.dumps(method.upper())))


def _release_demand_hold(page: Page, *, count: int | None = None, match: str | None = None) -> None:
    """Release held demand fetch calls deterministically (all, matching `match`, or first `count`)."""
    page.evaluate("""({ count, match }) => {
      const gates = window.__ttDemandGates || []
      if (match) {
        const keep = []
        let released = 0
        for (const gate of gates) {
          if (gate.url.includes(match) && (count == null || released < count)) {
            released += 1
            gate.run()
          } else {
            keep.push(gate)
          }
        }
        gates.length = 0
        gates.push(...keep)
        return
      }
      if (count == null) {
        window.__ttDemandHoldActive = false
        try { sessionStorage.setItem('__ttHoldDone', '1') } catch {}
        while (gates.length) gates.shift().run()
      } else {
        for (let i = 0; i < count && gates.length; i += 1) gates.shift().run()
      }
    }""", {"count": count, "match": match})


def test_coming_soon_click_is_recorded_with_its_success_state(page: Page) -> None:
    """#3514 / #15900: clicking an unbuilt tile RECORDS which integration, for
    which Organization. The click itself is the signal: the notice opens
    immediately with Close as the only action while the POST reconciles in the
    background. The POST body is asserted from what the BROWSER sent —
    integration_key + the `click` action + the mount's `surface`, a pinned
    `org_id` query, and NO client-supplied `org_key`. The in-flight state is
    sampled in the browser by
    `test_focus_stays_in_the_dialog_while_the_post_is_in_flight` (which holds
    the response open with `_hold_demand_response`); `demandCapture.test.js`
    and `demandPickerDom.test.jsx` cover the state machine and picker actions.
    """
    cap = _open_grid(page)

    # The mount performed its history read pinned to the selected Organization.
    _wait_until(lambda: len(cap["demand_gets"]) >= 1, page=page,
                message="the picker read its Organization history")
    assert all(g["org_id"] == GRID_PROJECTION["org_id"] for g in cap["demand_gets"]), cap["demand_gets"]

    tile = page.locator(".integration-tile.coming-soon").first
    key = tile.get_attribute("data-integration-key")
    # the state-bearing aria-label (#3514/#15900 tile contract): name AND state.
    label = tile.get_attribute("aria-label")
    assert label and "show interest" in label.lower(), f"tile aria-label must name its state: {label!r}"

    dialog, opened_key = _open_coming_soon(page)
    assert opened_key == key, (opened_key, key)
    expect(dialog.locator("#integration-modal-title")).to_have_text("Coming soon")
    expect(dialog.get_by_role("button", name="Close")).to_be_visible()
    assert dialog.get_by_role("button").count() == 1, "Close is the only dialog action"

    # The background POST settles the tile without a second click.
    expect(tile.locator(".integration-badge")).to_have_text("Interest recorded", timeout=10_000)

    assert len(cap["demand"]) == 1, cap["demand"]
    sent = cap["demand"][0]
    assert sent["body"] == {"integration_key": key, "action": "click", "surface": "wizard"}, sent
    assert sent["org_id"] == GRID_PROJECTION["org_id"], sent
    assert "org_key" not in sent["body"], "org_key is server-derived — the client must not send one"
    assert sent["idempotency_key"], "the click must carry an idempotency key (a replay, not a double record)"


def test_settings_mount_one_click_targets_selected_organization_and_keeps_focus(page: Page) -> None:
    """#15900: the Settings mount uses the same picker, pins both verbs to the
    selected Organization, sends nothing while browsing/filtering, and keeps
    focus contained in both directions with restoration to the filtered tile."""
    _seed_cookie(page, "u-settings-grid")
    cap = _wire(page, role="owner", key_rows=[DURABLE_ROW],
                onboarding_projection=GRID_PROJECTION)
    page.goto(DASHBOARD_URL + "#settings-memory-heading", wait_until="domcontentloaded")
    expect(page.locator("#settings-memory-heading")).to_be_focused(timeout=10_000)
    expect(page.locator(".integrations-grid")).to_be_visible(timeout=10_000)
    _wait_until(lambda: len(cap["demand_gets"]) >= 1, page=page,
                message="the Settings picker read its Organization history")
    assert all(g["org_id"] == GRID_PROJECTION["org_id"] for g in cap["demand_gets"]), cap["demand_gets"]

    search = page.get_by_role("searchbox", name="Search integrations")
    search.fill("slack")
    slack = page.locator('.integration-tile[data-integration-key="slack"]')
    expect(slack).to_be_visible()
    search.fill("zzzz")
    expect(page.get_by_text("No matching integrations")).to_be_visible()
    page.get_by_role("button", name="Clear filters").click()
    # Shipped connector still opens its real setup; browsing wrote nothing.
    page.locator('.integration-tile[data-integration-key="github_issues"]').click()
    expect(page.locator(".integration-source-modal")).to_be_visible()
    page.keyboard.press("Escape")
    assert cap["demand"] == [], f"browsing must never record demand: {cap['demand']}"

    search.fill("slack")
    slack.focus()
    page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible(timeout=5_000)
    expect(dialog.locator("#integration-modal-title")).to_have_text("Coming soon")
    expect(dialog.get_by_role("button", name="Close")).to_be_visible()
    assert dialog.get_by_role("button").count() == 1, "Close is the only dialog action"
    body = dialog.inner_text().lower()
    assert "deliver" not in body and "48" not in body, f"no delivery promise: {body!r}"

    in_dialog = "() => !!(document.activeElement && document.activeElement.closest(\"[role='dialog']\"))"
    assert page.evaluate(in_dialog), "initial focus is inside the dialog"
    page.keyboard.press("Tab")
    assert page.evaluate(in_dialog), "Tab stays contained in the dialog"
    page.keyboard.press("Shift+Tab")
    assert page.evaluate(in_dialog), "Shift+Tab stays contained in the dialog"

    expect(slack.locator(".integration-badge")).to_have_text("Interest recorded", timeout=10_000)
    assert len(cap["demand"]) == 1, cap["demand"]
    sent = cap["demand"][0]
    assert sent["org_id"] == GRID_PROJECTION["org_id"], sent
    assert sent["body"] == {"integration_key": "slack", "action": "click", "surface": "settings"}, sent
    assert sent["idempotency_key"]
    assert "org_key" not in sent["body"]

    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    _wait_until(lambda: page.evaluate(
        "() => document.activeElement && document.activeElement.dataset.integrationKey") == "slack",
        page=page, message="focus returned to the filtered invoking tile")
    assert search.input_value() == "slack", "closing keeps the filtered catalog context"
    # Reopening the recorded tile never posts again.
    page.keyboard.press("Enter")
    expect(dialog).to_be_visible(timeout=5_000)
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    assert len(cap["demand"]) == 1


def test_second_open_of_a_recorded_tile_does_not_record_twice(page: Page) -> None:
    """#3514 / #15900: a second click/open of a recorded tile never posts again."""
    cap = _open_grid(page)

    tile = page.locator(".integration-tile.coming-soon").first
    key = tile.get_attribute("data-integration-key")
    dialog, _opened = _open_coming_soon(page)
    expect(tile.locator(".integration-badge")).to_have_text("Interest recorded", timeout=10_000)
    page.get_by_role("button", name="Close").click()
    expect(dialog).to_have_count(0)

    _dialog, reopened_key = _open_coming_soon(page, key=key)
    assert reopened_key == key
    expect(page.locator("#integration-modal-title")).to_have_text("Coming soon")
    expect(page.get_by_role("button", name="Close")).to_be_visible()
    expect(tile.locator(".integration-badge")).to_have_text("Interest recorded", timeout=5_000)
    assert len(cap["demand"]) == 1, f"a second open must not record again: {cap['demand']}"


def test_demand_failure_stays_unconfirmed_without_a_retry(page: Page) -> None:
    """#15900: an uncertain write never reads as saved, offers no technical
    retry, and never causes a blind second POST."""
    cap = _open_grid(page, demand_failures=[503])

    tile = page.locator(".integration-tile.coming-soon").first
    key = tile.get_attribute("data-integration-key")
    dialog, opened_key = _open_coming_soon(page)
    assert opened_key == key
    expect(dialog.locator("#integration-modal-title")).to_have_text("Coming soon")
    expect(dialog.get_by_role("button", name="Close")).to_be_visible()
    assert dialog.get_by_role("button").count() == 1
    expect(tile.locator(".integration-badge")).to_have_text("Interest unconfirmed", timeout=10_000)
    assert page.get_by_role("button", name="Retry").count() == 0
    assert "Interest recorded" not in tile.inner_text()

    page.get_by_role("button", name="Close").click()
    expect(dialog).to_have_count(0)
    _dialog, reopened_key = _open_coming_soon(page, key=key)
    assert reopened_key == key
    expect(tile.locator(".integration-badge")).to_have_text("Interest unconfirmed", timeout=5_000)
    assert len(cap["demand"]) == 1, "an uncertain attempt must not be resent"


def test_every_coming_soon_tile_captures_its_click(page: Page) -> None:
    """#3514 / #15900: no coming-soon tile loses its click."""
    cap = _open_grid(page)

    assert _SHOW_MORE.search("Show 3 more"), \
        "the reveal matcher must be LIVE against the label comingSoonShowMoreLabel builds"
    assert page.get_by_role("button", name=_SHOW_MORE).count() == 0, \
        "every coming-soon tile is on first paint today — a reveal control would mean this test skipped one"
    keys = page.locator(".integration-tile.coming-soon").evaluate_all(
        "els => els.map(e => e.dataset.integrationKey)")
    assert len(keys) >= 3, keys

    for key in keys:
        dialog, opened_key = _open_coming_soon(page, key=key)
        assert opened_key == key
        tile = page.locator(f'.integration-tile[data-integration-key="{key}"]')
        expect(tile.locator(".integration-badge")).to_have_text("Interest recorded", timeout=10_000)
        expect(dialog.get_by_role("button", name="Close")).to_be_visible()
        page.get_by_role("button", name="Close").click()
        expect(dialog).to_have_count(0)

    assert [d["body"]["integration_key"] for d in cap["demand"]] == keys, cap["demand"]


def test_focus_stays_in_the_dialog_while_the_post_is_in_flight(page: Page) -> None:
    """#3514 / #15900: the notice opens immediately while its background POST is
    in flight, and focus stays on a real control inside the dialog.

    Both halves are asserted against the RUNTIME, with the response held open by
    `_hold_demand_response` so the in-flight window lasts long enough to sample:
    focus stays INSIDE the dialog while `aria-busy="true"`, and Escape still
    closes it mid-request.
    """
    _hold_demand_response(page)  # BEFORE the navigation _open_grid performs
    _open_grid(page)
    dialog, _key = _open_coming_soon(page)
    _wait_until(
        lambda: page.evaluate("() => (window.__ttDemandGates || []).length >= 1"),
        page=page, timeout_ms=5_000,
        message="demand POST entered the deterministic hold gate",
    )

    # Sample the REAL focus, in the browser, while the POST is held in flight.
    samples = []
    for _ in range(3):
        sample = page.evaluate(
            "() => {"
            "  const status = document.querySelector('.integration-modal');"
            "  const active = document.activeElement;"
            "  return {"
            "    busy: !!(status && status.getAttribute('aria-busy') === 'true'),"
            "    tag: active ? active.tagName : null,"
            "    inDialog: !!(active && active.closest && active.closest(\"[role='dialog']\")),"
            "    text: active ? (active.textContent || '').trim().slice(0, 16) : null,"
            "  }"
            "}")
        if sample["busy"]:
            samples.append(sample)

    assert samples, (
        "the in-flight state was never observed, so this probe proves nothing — "
        "the page-side hold (or the aria-busy binding) is broken, not the focus")
    assert all(s["inDialog"] for s in samples), (
        f"focus must stay INSIDE the dialog while the POST is in flight: {samples}")
    assert {s["tag"] for s in samples} == {"BUTTON"}, (
        f"a focusable CONTROL must hold focus mid-request, never <body>: {samples}")

    # ... and Escape still closes it, mid-request (the document-level handler).
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0, timeout=3_000)
    _release_demand_hold(page)


def test_owner_connect_step_mints_never_expiring_key_in_flow(page: Page) -> None:
    """#2710: an owner/admin with NO in-memory key must be able to complete the
    connect step from inside the wizard.

    Pre-fix: the step showed the dead sentence "Create an API key to see the
    setup prompt." with no control, pill clicks were no-ops, and the queued
    auto-open modal then popped a stray "Create new API key" (30-day default)
    on the dashboard after exit. Now: the shipped two-level harness chooser
    renders, the mint CTA mints a NEVER-expiring key (the connect step's own
    Never-only contract), the prompt card renders, the step's OWN advance writes
    NO harness-connected checkpoint (the human writer is deleted — #3428/#2937;
    the step now reports the server projection), and the HEADER exit leaks no
    modal."""
    _seed_cookie(page, "u-owner")
    cap = _wire(page, role="owner")
    _walk_to_connect(page)

    # #2698/#2912 shipped chooser: every family at the top level; #9660 added
    # ChatGPT (key-less OAuth) as the fifth.
    family_names = page.locator(".harness-family").all_inner_texts()
    assert family_names == WIZARD_HARNESS_FAMILIES, f"connect-step family row drifted: {family_names}"
    # Level 2: Claude expands to its three surfaces; the default is Claude Code.
    surface_names = page.locator(".harness-surface").all_inner_texts()
    assert [s.split("\n")[0] for s in surface_names] == WIZARD_CLAUDE_SURFACES, \
        f"the Claude family must offer its three surfaces: {surface_names}"

    # #16779: Claude Code is now OAuth-first (no Block 1 API key). Pick Pi — the
    # keyed local harness — to exercise the in-flow key-mint journey and pills.
    _pick_only(page, "Pi")
    block_titles = page.locator(".wizard-block-title").all_inner_texts()
    assert block_titles[0].endswith("Get your API key"), block_titles
    assert block_titles[1].endswith("Set up Pi"), block_titles
    assert page.locator(".wizard-prompt-card").count() >= 1, \
        "the instructions must render without a key (#14907's first defect)"
    cards_text = " ".join(page.locator(".wizard-prompt-card").all_inner_texts())
    assert "tt_" not in cards_text, \
        f"a key-less prompt must not embed a key: {cards_text!r}"
    assert not re.search(r"^Key:\s*$", cards_text, re.MULTILINE), "a missing key must not leave a blank credential"
    assert "password manager" in cards_text

    # The promised path exists: the sentence AND its affordance.
    # #14907: the prompt renders WITHOUT a key now, so the sentence states what a
    # key actually adds (inclusion) instead of promising to reveal what is on screen.
    expect(page.locator("body")).to_contain_text("Create an API key to include it in the setup prompt.")
    expect(page.get_by_role("button", name="Create an API key")).to_be_visible()

    _mint_from_connect(page)
    # #2912: the key-mode pills live in the KEY block, so they appear only once
    # a key exists (there is nothing to include/separate before that). Pill
    # clicks are display-mode toggles — assert the CLICK DID ITS JOB (the mode
    # actually switched) rather than a dialog count that cannot change inside
    # the wizard tree (test-review P2: that assertion was vacuous).
    separate_pill = page.get_by_role("button", name="Key separate from prompt")
    included_pill = page.get_by_role("button", name="Key included in prompt")
    expect(separate_pill).to_be_visible(timeout=5_000)
    separate_pill.click()
    assert "active" in (separate_pill.get_attribute("class") or ""), \
        "the 'separate' pill must become the selected mode (pure toggle, no modal)"
    assert "active" not in (included_pill.get_attribute("class") or "")
    expect(page.locator(".wizard-prompt-card").first).to_contain_text("password manager")
    expect(page.locator(".wizard-prompt-card").first).not_to_contain_text(MINTED_KEY)
    # back to the default mode so the prompt embeds the key (the mode labelled
    # "Fastest, puts the key in the prompt"); both pill states are pure toggles.
    included_pill.click()
    assert "active" in (included_pill.get_attribute("class") or "")
    # The wizard mint is Never-only: no expires_in on the wire.
    assert len(cap["mint"]) == 1, f"expected ONE wizard mint, got {cap['mint']}"
    body = cap["mint"][0]
    assert "expires_in" not in body, \
        f"the wizard connect mint must never expire (no expires_in): {body}"
    assert body.get("name"), "the wizard mint names the key row (distinguishable rows, #2325)"
    # The prompt card carries the minted plaintext (shown once, in-memory only).
    card = page.locator(".wizard-prompt-card").first
    expect(card).to_be_visible()
    assert MINTED_KEY in card.inner_text(), "the minted key must be embedded in the prompt"

    # Leaving the wizard via the HEADER exit must NOT surface the shared
    # key-create modal (#2710). Pre-fix this popped a 30-day-default modal.
    # #3428/#2937 (lane B3, EXIT EVIDENCE — the negative control): take the
    # connect step's OWN advance (not Skip) with NOTHING connected and assert
    # the wizard cannot reach Connected. The deleted human writer is exactly
    # what used to make this pass as a false positive, so this control is the
    # direct test of the fix.
    # #3232: Claude Code is a two-block leaf now — its advance reads "Done …".
    # #14907: and that advance is the connect step's ONLY forward control
    # ("Skip for now" is deleted), so it names the step it actually goes to.
    page.get_by_role("button", name="Done — continue to data sources").click()
    _take_advance_warning(page)
    # #3513: the connect advance lands on the Data-sources step (index 3), so the
    # journey must take THAT step's advance before `div.done` exists at all
    # (`wizardStep === 4`). Dropping this line left the test red on the WALK, not
    # only on the copy — the retargeted assertions below would never be reached.
    _skip_data_sources_to_done(page)
    # VISIBLE final screen. review cycle 6 (item 2): the deleted observation
    # phrase was also text inside the sr-only step announcement (clipped, not
    # display:none), so an unscoped `body` assertion would still pass if only the
    # `.done` body reverted to a connection claim.
    # ⛔ #14907 WAVE 3 (DECISION 12): the page makes NO connection claim at all any
    # more — heading, sentence and capture claim are all deleted — so this control
    # now asserts the STRONGER property: the same success screen renders whether or
    # not anything connected, and nothing on it reports the server's observation.
    expect(page.locator(".welcome-title")).to_have_text("You're all set", timeout=10_000)
    done_text = page.locator("div.done").inner_text()
    for claim in ("Your agent is connected", "is capturing your agent",
                  "We haven't seen", "Finish connecting"):
        assert claim not in done_text, \
            f"#14907 wave 3 deleted this claim from the last page: {claim!r}"
    page.get_by_role("button", name="Make a decision").click()
    expect(page.locator("div.done")).to_contain_text("Copy the prompt", timeout=5_000)
    assert not any(c.get("step") == "harness-connected" for c in cap["checkpoint"]), \
        f"#3428: the connect step's advance must NOT write the harness-connected checkpoint: {cap['checkpoint']}"
    page.locator("header").get_by_role("button", name="Open my dashboard →").click(timeout=15_000)
    _expect_left_wizard(page)
    assert page.locator("[role=dialog]").count() == 0, \
        "#2710: a stray key-create modal leaked onto the dashboard after the header exit"
    assert page.get_by_text("Create new API key").count() == 0, \
        "#2710: the queued create-key modal (30-day default) must never surface post-exit"


def test_owner_wizard_complete_exit_after_mint_is_modal_free(page: Page) -> None:
    """#2710 (both exit paths): the wizard exit on the path an owner actually takes
    after minting must clear the shared modal.

    ⛔ #14907 WAVE 3: there is only ONE exit now. DECISION 12 deleted the last
    page's own "Go to dashboard"/"Open Setup guide" buttons, and the header's
    "Open my dashboard →" (`wizardComplete`) is the only way out of the wizard.
    This journey therefore still exercises the case it was written for — a mint
    inside the connect step, an advance to the last page, then the exit — and a
    leak here would ship untested, exactly as before."""
    _seed_cookie(page, "u-owner-exit")
    _wire(page, role="owner")
    _walk_to_connect(page)
    _pick_only(page, "Pi")
    _mint_from_connect(page)
    _advance_connect_to_data_sources(page)
    # #3513: the connect skip lands on the Data-sources step; take its Skip.
    _skip_data_sources_to_done(page)
    # #14907 wave 3: the last page is the success screen in every state.
    expect(page.locator(".welcome-title")).to_have_text("You're all set", timeout=10_000)
    page.locator("header").get_by_role("button", name="Open my dashboard →").click(timeout=15_000)
    _expect_left_wizard(page)
    assert page.locator("[role=dialog]").count() == 0, \
        "#2710: the wizardComplete exit leaked the shared key-create modal"
    assert page.get_by_text("Create new API key").count() == 0, \
        "#2710: the wizardComplete exit must not surface the queued create-key modal"


def test_owner_connect_step_paste_toggle_reaches_prompt_card(page: Page) -> None:
    """#2710: the owner/admin paste escape — an owner who holds a durable key's
    plaintext can paste it without leaving the wizard. #3783: an org that
    ALREADY has a usable durable row must be offered that key, not a mint CTA
    that would spend the free tier's last key slot."""
    _seed_cookie(page, "u-owner2")
    cap = _wire(page, role="admin", key_rows=[DURABLE_ROW])
    _walk_to_connect(page)
    _pick_only(page, "Pi")
    # No in-memory key + a usable durable row → the EXISTING-key affordance.
    # (Pre-#3783 this rendered the mint CTA, which is the reported defect.)
    assert page.get_by_role("button", name="Create an API key").count() == 0, \
        "#3783: an existing usable key must not present the mint CTA"
    expect(page.get_by_role("button", name="Use an existing key")).to_be_visible()
    assert "already has an API key" in page.locator("body").inner_text(), \
        "#3783: the step must name the key that already exists"
    page.get_by_role("button", name="Paste a saved key").click()
    expect(page.locator("#wizard-paste-row")).to_be_visible(timeout=5_000)
    page.get_by_label("Paste an API key").fill(PASTED_KEY)
    page.get_by_role("button", name="Use this key").click()
    card = page.locator(".wizard-prompt-card").first
    expect(card).to_be_visible(timeout=10_000)
    assert PASTED_KEY in card.inner_text(), "the pasted key must be embedded in the prompt"
    assert cap["mint"] == [], f"pasting must not mint a second key: {cap['mint']}"


@pytest.mark.parametrize("refusal,row,alert", [
    ("unknown", None, "does not match any key"),
    ("expiring", _row(PASTED_KEY_2, expires_at="2099-01-01T00:00:00Z"), "It expires"),
    ("revoked", _row(PASTED_KEY_2, revoked_at="2026-01-01T00:00:00Z"), "revoked or disabled"),
    ("disabled", _row(PASTED_KEY_2, enabled=False), "revoked or disabled"),
    ("bootstrap-row", _row(PASTED_KEY_2, created_via="bootstrap"), "login session"),
])
def test_owner_connect_paste_refusals_never_advance(page: Page, refusal, row, alert) -> None:
    """#2710 (test-review P1): the paste escape's REFUSAL paths. A key that is
    unknown / expiring / revoked / disabled / session-scoped must surface the
    documented alert and keep the user on the connect step — no advance, no
    mint, no prompt card. Pre-fix (and for a regression that treats the paste
    as truth) the wizard would silently advance with an unusable key."""
    _seed_cookie(page, f"u-refuse-{refusal}")
    # A different key takes the last slot. A failed paste must explain how
    # to free a slot even if the rejected key itself didn't count toward it.
    rows = [_row("tt_unrelated_slot")] + ([row] if row else [])
    cap = _wire(page, role="owner", key_rows=rows, max_api_keys=1)
    _walk_to_connect(page)
    _pick_only(page, "Pi")
    page.get_by_role("button", name="Paste a saved key").click()
    page.get_by_label("Paste an API key").fill(PASTED_KEY_2)
    page.get_by_role("button", name="Use this key").click()
    # ⛔ #14918 review cycle 8: the wizard's block 4 renders its OWN alert when the
    # Organization's capture settings could not be read (an unknown state must not
    # be rendered as "off"), so an unscoped `[role=alert]` is ambiguous here. Scope
    # to the alert that carries the refusal copy this assertion is about.
    alert_el = page.locator("[role=alert]", has_text=alert)
    expect(alert_el).to_be_visible(timeout=5_000)
    assert alert in alert_el.inner_text(), \
        f"the {refusal} refusal must explain itself: {alert_el.inner_text()!r}"
    expect(alert_el).to_contain_text("revoke a key")
    # #14907 un-gated the instructions, so "no prompt card" is no longer the
    # signal — what a refusal must guarantee is that the REFUSED key is never
    # embedded in one (that would hand the user a prompt that cannot work).
    refused_cards = " ".join(page.locator(".wizard-prompt-card").all_inner_texts())
    assert PASTED_KEY_2 not in refused_cards, \
        f"a {refusal} key must never be embedded in a setup prompt: {refused_cards!r}"
    assert cap["mint"] == [], f"a refused paste must not mint: {cap['mint']}"


def test_owner_connect_paste_rejects_malformed_input(page: Page) -> None:
    """#2710: the pre-`tt_` guard — a value that is not a Tortoise key shape is
    refused with its own message (and empty input cannot be submitted at all)."""
    _seed_cookie(page, "u-malformed")
    _wire(page, role="owner")
    _walk_to_connect(page)
    _pick_only(page, "Pi")
    page.get_by_role("button", name="Paste a saved key").click()
    use = page.get_by_role("button", name="Use this key")
    assert use.is_disabled(), "an empty paste box must not be submittable"
    page.get_by_label("Paste an API key").fill("not-a-tortoise-key")
    use.click()
    # ⛔ #14918 review cycle 8: the wizard's block 4 renders its OWN alert when the
    # Organization's capture settings could not be read (an unknown state must not
    # be rendered as "off"), so an unscoped `[role=alert]` is ambiguous here. Scope
    # to the alert that carries the refusal copy this assertion is about.
    alert_el = page.locator("[role=alert]", has_text="does not look like a Tortoise API key")
    expect(alert_el).to_be_visible(timeout=5_000)
    assert "does not look like a Tortoise API key" in alert_el.inner_text()
    # #14907: the instructions render regardless of a key; the malformed value
    # must not be embedded in one.
    assert "not-a-tortoise-key" not in " ".join(
        page.locator(".wizard-prompt-card").all_inner_texts())


def test_owner_connect_mint_cap_keeps_the_paste_escape(page: Page) -> None:
    """#2710 (test-review P1): the 402 tier cap is the only reachable mint
    failure. It must surface the limit + remedy and KEEP the paste escape open
    (the remedy ends at the paste box) — never dead-end the user again, and
    never advance with no key."""
    _seed_cookie(page, "u-capped")
    cap = _wire(page, role="owner", mint_status=402)
    _walk_to_connect(page)
    _pick_only(page, "Pi")
    page.get_by_role("button", name="Create an API key").click()
    # scoped: block 4 has its own alert when the capture settings were not served
    alert_el = page.locator("[role=alert]", has_text="limit of API keys")
    expect(alert_el).to_be_visible(timeout=10_000)
    assert "limit of API keys" in alert_el.inner_text(), \
        f"the cap must be explained as a limit, not an error: {alert_el.inner_text()!r}"
    assert len(cap["mint"]) == 1, f"the cap still means exactly one attempted mint: {cap['mint']}"
    expect(page.locator("#wizard-paste-row")).to_be_visible(timeout=5_000)
    # #14907 un-gated the instructions; what a capped mint must not do is
    # produce a prompt that names a key the account does not hold.
    capped_cards = " ".join(page.locator(".wizard-prompt-card").all_inner_texts())
    assert "tt_" not in capped_cards, \
        f"a capped mint must not embed a key in a setup prompt: {capped_cards!r}"


@pytest.mark.parametrize("width", [320, 360, 390, 414])
def test_owner_connect_key_row_has_no_horizontal_overflow(page: Page, width: int) -> None:
    """#2711: the shown-once key row (and its Copy button) must fit the
    viewport at phone widths. Measured, not eyeballed: the pre-fix row at
    390px measured scrollWidth 531 vs clientWidth 390 with the Copy button at
    x=481..531 (clipped off-screen). Bracketed across widths (test-review
    P2) with an over-long 72-char token — the worst case for an unbreakable
    `tt_…` string."""
    _seed_cookie(page, f"u-mobile-{width}")
    _wire(page, role="owner", minted_key=LONG_MINTED_KEY)
    page.set_viewport_size({"width": width, "height": 844})
    _walk_to_connect(page)
    _pick_only(page, "Pi")
    _mint_from_connect(page)
    page.get_by_role("button", name="Key separate from prompt").click()
    expect(page.locator("code", has_text="tt_")).to_be_visible(timeout=5_000)
    m = _measure_key_row(page)
    assert m["scrollWidth"] == m["clientWidth"], \
        f"#2711: horizontal overflow at {width}px — {m}"
    assert m["rowOverflow"] is not None and m["rowOverflow"] <= 0, \
        f"#2711: the key ROW itself overflows at {width}px — {m}"
    assert m["copyBtnRight"] is not None and m["copyBtnRight"] <= m["viewport"], \
        f"#2711: the Copy button is clipped off-screen at {width}px — {m}"


def test_build_fork_key_row_has_no_horizontal_overflow(page: Page) -> None:
    """#2711: the BUILD fork's connect step renders a FOURTH shown-once key row
    (its own inline style, which already carries `wordBreak: 'break-all'` and
    no `minWidth`). This is a deliberate boundary PIN, not a regression guard:
    it passes against the pre-fix dist because that row never overflowed — its
    job is to keep the fourth row honest if the three agent-driven rows' shared
    style is ever refactored. Measured at 390px with a 72-char token: the row
    and its Copy button must stay inside the viewport."""
    _seed_cookie(page, "u-buildfork-mobile")
    _wire(page, role="owner", minted_key=LONG_MINTED_KEY)
    page.set_viewport_size({"width": 390, "height": 844})
    _walk_to_fork(page)
    page.get_by_role("button", name=re.compile("Build an application on top")).click()
    page.get_by_role("button", name="Continue →").click()
    expect(page.locator("body")).to_contain_text("Connect your agent", timeout=10_000)
    page.get_by_role("button", name="Create an API key", exact=True).click()
    expect(page.locator("code", has_text="tt_")).to_be_visible(timeout=10_000)
    m = _measure_key_row(page)
    assert m["scrollWidth"] == m["clientWidth"], \
        f"#2711 (build fork): horizontal overflow at 390px — {m}"
    assert m["rowOverflow"] is not None and m["rowOverflow"] <= 0, \
        f"#2711 (build fork): the key ROW overflows at 390px — {m}"
    assert m["copyBtnRight"] is not None and m["copyBtnRight"] <= m["viewport"], \
        f"#2711 (build fork): the Copy button is clipped off-screen — {m}"


def test_connect_prompt_card_has_no_nested_interactive_and_dragselect_is_safe(page: Page) -> None:
    """#2755: WizardPromptCard is a plain region with ONE explicit copy
    control. (1) No interactive element nested in an interactive element
    (WCAG 4.1.2 / 1.3.1). (2) A drag-select inside the card must NOT write to
    the clipboard (pre-fix the whole card was a `role=button` click target, so
    selecting a line copied the entire prompt over the user's clipboard)."""
    # #2744: the DOCUMENT is now the LOCAL preview, so the clipboard grant must
    # target that origin (a grant for APP_HOST no longer matches the document).
    page.context.grant_permissions(["clipboard-read", "clipboard-write"],
                                   origin=DASHBOARD_URL.rstrip("/"))
    _seed_cookie(page, "u-a11y")
    _wire(page, role="owner")
    _walk_to_connect(page)
    card = page.locator(".wizard-prompt-card").first
    nested = page.evaluate("""() => {
      const sel = 'a[href],button,input,select,textarea,[role=button],[role=link],[tabindex]:not([tabindex="-1"])';
      const out = [];
      document.querySelectorAll('[role=button],a[href],button').forEach((el) => {
        const inner = el.querySelectorAll(sel);
        if (inner.length) out.push({ host: el.tagName, label: el.getAttribute('aria-label') || '',
                                     inner: inner.length });
      });
      return out;
    }""")
    assert nested == [], f"#2755: nested interactive elements on the connect step: {nested}"

    sentinel = "SENTINEL-not-overwritten"
    page.evaluate(f"() => navigator.clipboard.writeText({sentinel!r})")
    card.scroll_into_view_if_needed()
    box = card.bounding_box()
    assert box is not None, "#2755: the prompt card has no bounding box"
    # test-review P2: prove the drag actually landed on the card (a drag that
    # misses would make the clipboard assertion vacuous).
    assert box["y"] >= 0 and box["y"] + 40 <= page.viewport_size["height"], \
        f"#2755: the card is not fully in the viewport — the drag would miss: {box}"
    page.mouse.move(box["x"] + 10, box["y"] + 10)
    page.mouse.down()
    page.mouse.move(box["x"] + 150, box["y"] + 40, steps=10)
    page.mouse.up()
    selected = page.evaluate("() => window.getSelection().toString()")
    assert selected, "#2755: the drag-select produced no selection — the check would be vacuous"
    assert page.evaluate("() => navigator.clipboard.readText()") == sentinel, \
        "#2755: a drag-select inside the prompt card overwrote the clipboard"
    # The one explicit control still copies the card's own prompt text.
    card_text = card.inner_text()
    card.locator("button").last.click()
    _wait_until(lambda: page.evaluate("() => navigator.clipboard.readText()") != sentinel,
                page=page, timeout_ms=5_000, message="the explicit copy to resolve")
    copied = page.evaluate("() => navigator.clipboard.readText()")
    assert card_text.startswith(copied), \
        ("#2755: the copy control must copy the FULL prompt (the card's text "
         f"starts with it) — got {len(copied)} chars: {copied[:80]!r}")
    assert len(copied) > 200, "#2755: the copied prompt looks truncated"


@pytest.mark.parametrize("signout_first", [False, True], ids=["newer-unavailable", "earlier-signout"])
def test_account_switch_keeps_the_address_but_not_local_setup(page: Page, signout_first: bool) -> None:
    """Changing accounts clears the old setup. Unavailable alone keeps the draft."""
    _seed_cookie(page, "setup-a")
    projection = dict(GRID_PROJECTION, org_id="abcdef0123456789abcdef0123")
    calls = _wire(page, role="owner", onboarding_projection=projection)
    page.route(re.compile(r".*/auth/?(?:[?].*)?$"),
               lambda route: route.fulfill(content_type="text/html", body="<h1>Signed out</h1>"))
    # A cold load must focus the original section after the session check.
    # Later account changes must instead keep the current page.
    page.goto(DASHBOARD_URL + "#settings-memory-heading", wait_until="domcontentloaded")
    expect(page.locator("#settings-memory-heading")).to_be_focused(timeout=10_000)
    expect(page).to_have_url(re.compile(r"#settings-memory-heading$"))
    keys = page.get_by_role("heading", name="Agents & Keys", exact=True)
    setup = page.get_by_role("button", name="Setup", exact=True)
    page.locator('button[data-tab="access"]').click()
    page.locator('[data-access-subtab="agents"]').click()
    expect(keys).to_be_visible()
    expect(page).to_have_url(re.compile(r"#/access/agents$"))

    def open_instructions(*, delayed=None):
        setup.click()
        title = page.locator(".welcome-title")
        expect(title).to_have_text(re.compile("Your Organization|Choose how you'll use Tortoise"))
        if delayed is not None:
            # Force the summary path by withholding the new account's state
            # until Setup opens. The other path can go straight to the choice.
            expect(title).to_have_text(re.compile("Your Organization"))
            delayed()
            expect(page.locator("body")).to_contain_text("You're set up in")
        if title.inner_text().startswith("Your Organization"):
            page.get_by_role("button", name="Continue →").click()
        page.get_by_role("button", name="For my internal setup").click()
        page.get_by_role("button", name="Antigravity", exact=True).click()

    open_instructions()
    local = page.get_by_role("switch", name=re.compile("local setup", re.I))
    create = page.get_by_role("button", name="Create an API key", exact=True)
    local.check()
    expect(create).to_be_visible()

    # Keep both checks outstanding so we control which response arrives first.
    held = []

    def hold_session(route):
        held.append(route)

    def focus():
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        _wait_until(lambda: bool(held), page=page, message="No session refresh on focus")
        return held.pop()

    def profile(user):
        return {"user": {"id": user, "email": f"{user}@example.test"}}

    def respond(route, status, user=None):
        with page.expect_response(lambda r: r.request == route.request) as response:
            route.fulfill(status=status, json=profile(user) if user else {})
        response.value.finished()

    delayed = []

    def hold_onboarding(route):
        req = route.request
        if req.method == "GET" and _is_bff_api(req.url) and _bff_path(req.url).endswith("/v1/onboarding/state"):
            delayed.append(route)
        else:
            route.fallback()

    def finish_onboarding():
        page.unroute("**/*", hold_onboarding)
        for route in delayed:
            route.fulfill(json={"onboarding": projection})

    page.route("**/api/session", hold_session)
    if signout_first:
        page.route("**/*", hold_onboarding)
        older = focus()
        changed = focus()
        respond(older, 401)
        # Neither the old user's key controls nor the sign-in page belong
        # here while the current identity is unresolved.
        expect(page.get_by_text("Checking your session…", exact=True)).to_be_visible()
        expect(local).to_have_count(0)
        expect(create).to_have_count(0)
        expect(page).to_have_url(re.compile(r"#/access/agents$"))
    else:
        older = focus()
        respond(focus(), 200, "setup-a")
        respond(older, 401)
        expect(local).to_be_checked()
        changed = focus()
        respond(focus(), 503)
        # Let the browser handle the delivered error and paint. Exercise the
        # draft with the other request still blocked, before changing users.
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        expect(local).to_be_checked()
        expect(create).to_be_visible()
        local.uncheck()
        expect(create).to_have_count(0)
        local.check()
        expect(create).to_be_visible()
    page.unroute("**/api/session", hold_session)
    # The same Organization serves both accounts. Any fresh confirmation
    # must resolve as the current user, even if it was already in flight.
    page.route("**/api/session", lambda route: route.fulfill(json=profile("setup-b")))
    respond(changed, 200, "setup-b")
    for pending in held:
        respond(pending, 200, "setup-b")
    expect(keys).to_be_visible(timeout=10_000)
    expect(page).to_have_url(re.compile(r"#/access/agents$"))
    menu = page.get_by_role("button", name=re.compile("^Account menu"))
    menu.click()
    expect(page.get_by_role("group", name="Account identity")).to_contain_text("setup-b@example.test")
    menu.click()
    if signout_first:
        _wait_until(lambda: bool(delayed), page=page, message="No onboarding read for the new account")
    open_instructions(delayed=finish_onboarding if signout_first else None)
    expect(local).not_to_be_checked()
    expect(create).to_have_count(0)
    local.check()
    expect(create).to_be_visible()
    expect(page).to_have_url(re.compile(r"#/setup$"))
    assert not calls["mint"]

    # With no newer check in flight, a current 401 must still sign out.
    page.route("**/api/session", lambda route: route.fulfill(status=401, json={}))
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.get_by_role("heading", name="Signed out")).to_be_visible()
    auth = re.escape(DASHBOARD_URL.rstrip("/") + "/auth")
    expect(page).to_have_url(re.compile(rf"^{auth}/?(?:[?][^#]*)?$"))


@pytest.mark.parametrize("existing_key", [False, True])
def test_antigravity_oauth_survives_a_key_limit_and_cancelled_local_setup(page: Page, existing_key: bool) -> None:
    """#16016. A key limit and a late local check cannot block hosted sign-in."""
    _seed_cookie(page, "u-oauth")
    projection = dict(GRID_PROJECTION, org_id="abcdef0123456789abcdef0123")
    cap = _wire(page, role="owner", mint_status=402, onboarding_projection=projection,
                key_rows=[DURABLE_ROW] if existing_key else [], max_api_keys=1)
    _walk_to_connect(page)
    _untick_all_harnesses(page)
    page.get_by_role("button", name="Antigravity", exact=True).click()
    local = page.get_by_role("switch", name=re.compile("local setup", re.I))
    recording = page.get_by_role("switch", name="Extract agent sessions into memory")
    recheck = page.get_by_role("button", name="Re-check connection")
    create = page.get_by_role("button", name=re.compile("Create (an API key|a new key instead)"))
    paste = page.get_by_label("Paste an API key")
    expect(page.locator(".wizard-block-title").first).to_contain_text("Connect Tortoise over OAuth")
    expect(local).not_to_be_checked()
    expect(create).to_have_count(0)
    expect(paste).to_have_count(0)
    expect(page.get_by_role("button", name="Paste a saved key")).to_have_count(0)
    expect(recording).to_have_count(0)
    expect(recheck).to_have_count(0)
    lede = page.locator(".welcome-lede")
    expect(lede).to_contain_text("OAuth")
    expect(lede).to_contain_text("no API key")
    expect(lede).not_to_contain_text(re.compile("connector", re.I))
    hosted = page.get_by_role("region", name="the connect prompt for Antigravity")
    expect(hosted).to_contain_text("OAuth")
    expect(hosted).to_contain_text("~/.gemini/config/mcp_config.json")
    expect(hosted).to_contain_text("https://api.premiselabs.co/mcp")
    expect(hosted).not_to_contain_text(re.compile(r"--api-key|uv tool install|tortoise install|^Key:", re.M))
    verify = page.get_by_role("region", name="the verify prompt for Antigravity")
    expect(verify).to_contain_text("org_" + projection["org_id"])
    text = verify.inner_text()
    assert text.index('section": "graphs"') < text.index("stop without writing") < text.index("tortoise_admin_tool")
    local.check()
    expect(recording).to_be_visible()
    expect(recheck).to_be_visible()
    page.get_by_role("button", name="← Back").click()
    page.get_by_role("button", name="For my internal setup").click()
    expect(local).to_be_checked()
    expect(create).to_be_visible()

    # The Keys tab has its own 402 state. Reopen setup with that state intact.
    page.get_by_role("button", name="Open my dashboard").click()
    page.locator('[data-tab="access"]').click()
    page.locator('[data-access-subtab="agents"]').click()
    page.get_by_role("button", name="+ New key").click()
    page.get_by_label("New key name").fill("test key")
    page.get_by_role("button", name="Create key", exact=True).click()
    expect(page.get_by_role("dialog")).to_contain_text(re.compile("reached.*limit", re.I))
    page.get_by_role("button", name="Cancel").click()
    page.get_by_role("button", name="Setup", exact=True).click()
    page.get_by_role("button", name="For my internal setup").click()
    expect(local).not_to_be_checked()
    expect(recording).to_have_count(0)
    expect(recheck).to_have_count(0)
    expect(hosted).to_contain_text("https://api.premiselabs.co/mcp")
    expect(paste).to_have_count(0)
    local.press("Space")
    expect(create).to_have_count(0)
    expect(paste).to_be_visible()

    # A mixed selection (Antigravity OAuth-first + Pi keyed) still has one usable
    # key control. Unticking Antigravity leaves Pi (keyed-only), which keeps both
    # a recovery action ("Skip for now") and a way back to OAuth ("Choose another agent").
    page.get_by_role("button", name="Pi", exact=True).click()
    expect(local).to_be_checked()
    expect(paste).to_have_count(1)
    expect(paste).to_be_editable()
    page.get_by_role("button", name="Codex", exact=True).click()
    desktop = page.get_by_role("button", name="Codex Desktop")
    desktop.click()
    expect(desktop).to_have_attribute("aria-pressed", "true")
    cursor = page.get_by_role("button", name="Grok Build (Cursor)", exact=True)
    cursor.click()
    expect(cursor).to_have_attribute("aria-pressed", "true")
    # The Codex picker collapses when Cursor opens. Both sets of instructions remain.
    expect(page.get_by_text("Codex Desktop", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name=re.compile("Set up Pi"))).to_be_visible()
    expect(lede).to_be_visible()
    expect(lede).not_to_contain_text(re.compile("no API key", re.I))
    expect(create).to_have_count(0)
    expect(paste).to_have_count(1)
    expect(paste).to_be_visible()
    expect(paste).to_be_editable()
    expect(recording).to_have_count(1)
    local.first.uncheck()
    expect(paste).to_be_visible()
    expect(recording).to_have_count(1)
    # Untick the OAuth-first leaves so Pi is the sole (keyed-only) selection.
    page.get_by_role("button", name="Codex", exact=True).click()
    page.get_by_role("button", name="Codex Desktop").click()
    page.get_by_role("button", name="Grok Build (Cursor)", exact=True).click()
    page.get_by_role("button", name="Antigravity", exact=True).click()
    expect(paste).to_be_visible()
    expect(page.get_by_role("button", name="Skip for now")).to_be_visible()
    page.get_by_role("button", name="Choose another agent").click()
    page.get_by_role("button", name="Antigravity", exact=True).click()
    expect(paste).to_have_count(0)
    expect(local).not_to_be_checked()

    # Change setup while the hosted check is pending. Only the held response
    # has a probe, so its visible receipt proves the old refresh was applied.
    held = []

    def defer_check(route):
        req = route.request
        if req.method == "GET" and _is_bff_api(req.url) and _bff_path(req.url).endswith("/v1/onboarding/state"):
            held.append(route)
        else:
            route.fallback()

    advance = page.get_by_role("button", name=re.compile("I've connected it"))
    page.route("**/*", defer_check)
    try:
        advance.click()
        _wait_until(lambda: bool(held), page=page, message="No connection check arrived")
        local.press("Enter")
        expect(local).to_be_checked()
        expect(recording).to_be_visible()
    finally:
        page.unroute("**/*", defer_check)
        for route in held:
            route.fulfill(status=200, json={"onboarding": {**projection, "install_probe_antigravity": True}})

    expect(page.get_by_role("status").filter(has_text="Antigravity just called Tortoise")).to_be_visible(timeout=5_000)
    expect(page.get_by_role("dialog")).to_have_count(0)
    expect(advance).to_be_enabled()
    local.uncheck()
    expect(recording).to_have_count(0)
    expect(recheck).to_have_count(0)
    expect(paste).to_have_count(0)
    advance.click(timeout=5_000)
    expect(page.get_by_role("heading", name="Data sources", exact=True)).to_be_visible()
    assert len(cap["mint"]) == 1, "only the explicit Keys tab action should try to mint"


def test_owner_connect_mint_failure_is_visible(page: Page) -> None:
    """#2710 (code-review P1): a NON-402 mint failure must be visible. The error
    is rendered inside the paste disclosure, but only the 402 cap opens it — so a
    suspension 403 / transport failure / the #2326 team-switch guard would have
    silently reverted the button with no feedback and no way forward."""
    _seed_cookie(page, "u-mint-500")
    # api() surfaces `detail` as the Error message, so this sentinel proves the
    # visible alert IS the mint's failure and not some unrelated banner.
    cap = _wire(page, role="owner", mint_status=500,
                mint_error_detail="MINT-FAILURE-SENTINEL")
    _walk_to_connect(page)
    _pick_only(page, "Pi")
    page.get_by_role("button", name="Create an API key").click()
    alert_el = page.locator("[role=alert]", has_text="MINT-FAILURE-SENTINEL")
    expect(alert_el).to_contain_text("MINT-FAILURE-SENTINEL", timeout=10_000)
    assert len(cap["mint"]) == 1, f"exactly one attempted mint: {cap['mint']}"
    # the disclosure stays CLOSED (the 402 path is the only one that opens it) …
    assert page.locator("#wizard-paste-row").count() == 0
    # … so the alert must be visible OUTSIDE it, and the user can retry or paste.
    expect(page.get_by_role("button", name="Create an API key")).to_be_enabled()
    expect(page.get_by_role("button", name="Paste a saved key")).to_be_visible()
    # #14907 un-gated the instructions; the failed mint must not leave a key in one.
    assert "tt_" not in " ".join(
        page.locator(".wizard-prompt-card").all_inner_texts())


@pytest.mark.parametrize("surface,sync_text", [
    ("Claude Desktop", "Open Claude Desktop → Settings → Connectors"),
    ("Claude Web", "Open claude.ai → Settings → Connectors"),
])
def test_manual_harness_surfaces_are_keyless_oauth(page: Page, surface: str, sync_text: str) -> None:
    """#2865: the two MANUAL Claude surfaces are KEY-LESS OAuth, for every role.

    This test replaces `test_owner_no_key_affordance_on_manual_harness_surfaces`,
    whose `#2710`/`#2912` contract required the opposite: that these surfaces
    show a visible `Create an API key` mint CTA and render ONLY the key block
    until a key lands. #2864 made the hosted `/mcp` endpoint advertise OAuth
    discovery (RFC 9728), so these surfaces connect by sign-in and never ask for
    a credential — the old contract pinned the behaviour this change removes.

    The guarantee that replaces it: no key row, no `Bearer` recipe, no beta
    caveat, and the Continue affordance reachable WITHOUT a key.
    """
    _seed_cookie(page, "u-manual-" + surface.split()[-1].lower())
    _wire(page, role="owner", key_rows=[DURABLE_ROW])
    _walk_to_connect(page)
    # Level 1 → level 2: Claude is already the active family; pick the surface.
    # #14907 wave 3: `_pick_only` — the walk above ticked Claude Code, and with a
    # CHECKLIST the surface click would ADD this one and render both procedures.
    # This journey is about ONE key-less surface (the Continue label below follows
    # the primary pick), so the pick is cleared first.
    _untick_all_harnesses(page)
    page.get_by_role("button", name="Claude", exact=True).click()
    surface_btn = page.get_by_role("button", name=re.compile(re.escape(surface)))
    surface_btn.click()
    expect(surface_btn).to_have_class(re.compile(r"\bactive\b"), timeout=10_000)

    body = page.locator("body").inner_text()
    # (a) No mint CTA and no key row on a key-less surface.
    assert page.get_by_role("button", name="Create an API key").count() == 0, \
        f"{surface}: a key-less OAuth surface must not offer a mint CTA"
    assert "YOUR_API_KEY" not in body, \
        f"{surface}: the placeholder key must not render"
    assert page.locator("code", has_text="…").count() == 0, \
        f"{surface}: no fake '…' key row"
    # (b) No bearer recipe and no beta 'Request headers' caveat.
    assert "Bearer" not in body, \
        f"{surface}: the OAuth surface must not show an Authorization: Bearer recipe"
    assert "Request headers" not in body or "Leave Request headers empty" in body, \
        f"{surface}: the only 'Request headers' mention must be the OAuth 'leave it empty' step"
    # (c) The sign-in / Authorize step is present.
    assert "sign-in" in body or "sign in" in body, \
        f"{surface}: the OAuth recipe must state the sign-in step"
    assert "Authorize" in body or "Add custom connector" in body, \
        f"{surface}: the OAuth recipe must state the connector/Authorize step"
    # (d) Continue is reachable WITHOUT a key — the old no-dead-end guarantee.
    continue_btn = page.get_by_role(
        "button", name=re.compile(r"I've connected it — Continue"))
    expect(continue_btn).to_be_visible(timeout=5_000)
    expect(continue_btn).to_be_enabled()


@pytest.mark.parametrize("surface,connector_lead", [
    ("Claude Desktop", "Open Claude Desktop → Settings → Connectors"),
    ("Claude Web", "Open claude.ai → Settings → Connectors"),
])
def test_member_without_key_reaches_keyless_claude_connectors(
        page: Page, surface: str, connector_lead: str) -> None:
    """#2865 Indicator: a NON-owner, NON-admin member HOLDING NO API KEY selects
    Claude Desktop / Claude Web in the live wizard and is shown a sign-in /
    Authorize path with no key row and no beta caveat, and can Continue — no
    key, no mint.

    This is the row the issue's Indicator actually names. The sibling
    `test_manual_harness_surfaces_are_keyless_oauth` covers an OWNER/admin, so
    on its own it proves the recipe renders but NOT that the `isOwnerAdmin`
    gate stopped hiding these tabs from members — pre-#2865 a member was sent
    past the harness chooser to a paste-a-key row, so an OAuth connect (which
    needs no mint) was unreachable. `role="member"` + no `key_rows` is the
    non-admin, key-less subject.
    """
    _seed_cookie(page, "u-member-" + surface.split()[-1].lower())
    # role="member" (NOT owner/admin) AND no key rows: a member holds no key
    # and cannot mint one (POST /v1/team/keys is _require_owner_admin).
    cap = _wire(page, role="member")
    _walk_to_connect(page)

    # (a) The chooser itself is reachable for a member — the #2865 gate change.
    # Eight families since #9660 added ChatGPT, #15545 added Hermes, #15607
    # added Antigravity, and Grok Bot joined as the eighth.
    expect(page.locator(".harness-family")).to_have_count(8, timeout=10_000)
    expect(page.get_by_role("button", name="Claude", exact=True)).to_be_visible(timeout=5_000)

    # Level 1 → level 2: Claude is already the active family; pick the surface.
    # #14907 wave 3: clear the walk's Claude Code tick first — the picker is a
    # checklist now, so without this both surfaces render (two procedures, two
    # status lines) and the Continue label follows the wrong primary.
    _untick_all_harnesses(page)
    surface_btn = page.get_by_role("button", name=re.compile(re.escape(surface)))
    surface_btn.click()
    expect(surface_btn).to_have_class(re.compile(r"\bactive\b"), timeout=10_000)
    body = page.locator("body").inner_text()

    # (b) NO key affordance of any kind on the key-less OAuth leaf.
    expect(page.locator(".welcome-lede")).to_contain_text(re.compile("connector.*no API key", re.I))
    assert page.get_by_role("button", name="Create an API key").count() == 0, \
        f"{surface}: a member must not see the owner/admin mint CTA"
    assert "Use this key" not in body, \
        f"{surface}: a key-less OAuth leaf must not offer the paste escape"
    assert "Your API key" not in body, f"{surface}: no key row on a key-less leaf"
    # (c) No credential recipe and no beta 'Request headers' caveat survive.
    assert "Bearer" not in body, \
        f"{surface}: must not show an Authorization: Bearer recipe"
    assert "rolling out in Anthropic" not in body, \
        f"{surface}: the beta Request-headers caveat must be gone"
    assert "use the Claude Code surface instead" not in body, \
        f"{surface}: the divert-to-Claude-Code escape hatch must be gone"
    # (d) The OAuth recipe: connector URL → sign-in → Organization → Authorize.
    #     These assertions are presence-only; the ORDER is pinned by
    #     tests/test_harness_mcp_config.py::test_9660_the_org_choice_precedes_authorize_on_every_recipe_carrier.
    assert connector_lead in body, f"{surface}: the connector lead-in must render"
    assert "https://api.premiselabs.co/mcp" in body, \
        f"{surface}: the canonical connector URL must render"
    assert "sign-in" in body or "sign in" in body, \
        f"{surface}: the OAuth recipe must state the sign-in step"
    assert "Authorize" in body, f"{surface}: the OAuth recipe must state the Authorize step"
    # Case-SENSITIVE, because the tenant noun IS capitalised in the recipe copy on
    # every surface — and it is pinned upstream, on the SOURCE carriers, by
    # `test_9660_the_recipe_carriers_use_one_casing_for_the_tenant_noun`. This pin
    # only asserts the step is STATED on the rendered page: `body` is the whole
    # surface's text, so it can say nothing about which card the string came from and
    # neither can it catch per-surface copy drift. What keeps the casing honest is the
    # source pin; this line would red only if the sentence vanished altogether.
    assert "Pick the Organization" in body, \
        f"{surface}: the OAuth recipe must state the org chooser step"
    # (e) Continue is reachable and ENABLED without a key — the guarantee that
    # replaces the pre-#2865 owner-only no-dead-end tripwire.
    continue_btn = page.get_by_role(
        "button", name=re.compile(r"I've connected it — Continue"))
    expect(continue_btn).to_be_visible(timeout=5_000)
    expect(continue_btn).to_be_enabled()
    continue_btn.click()
    # … and a key-less advance must NOT write the harness-connected checkpoint
    # (#2937 is this same handler's KEYLESS leaf — one defect, two variants).
    # The advance now reports the server projection, so with nothing connected
    # it lands on the honest not-connected done step and the exit is still
    # reachable (the user is never trapped).
    expect(page.locator(".harness-families")).to_have_count(0, timeout=10_000)
    # #3513: the keyless advance lands on the Data-sources step; take its Continue.
    _skip_data_sources_to_done(page)
    # #3428 (review cycle 1 P1-3): assert the VISIBLE final screen, not the
    # unscoped body — the step label also lives in the sr-only step
    # announcement, so a body-wide assertion cannot falsify a `.done`-body
    # regression.
    # ⛔ #14907 wave 3: the last page no longer NAMES the harness (DECISION 13:
    # "the done step no longer names a harness at all"), and no longer reports the
    # observation — so this key-less walk asserts the success screen and the
    # untouched checkpoint, which is the #2937 claim the test exists for.
    expect(page.locator(".welcome-title")).to_have_text("You're all set", timeout=10_000)
    expect(page.locator("div.done")).not_to_contain_text(
        re.compile(r"We haven't seen .+ call Tortoise yet"))
    assert not any(c.get("step") == "harness-connected" for c in cap["checkpoint"]), \
        f"#2937/#3428: a key-less advance must NOT write the checkpoint: {cap['checkpoint']}"
    page.get_by_role("button", name="Make a decision").click()
    expect(page.locator("div.done").get_by_role(
        "button", name="Copy the prompt")).to_be_visible(timeout=10_000)


def test_codex_desktop_and_cli_are_oauth_first_with_optional_capture(page: Page) -> None:
    """#16778: Both Codex CLI and Codex Desktop use the unified 3-block
    OAuth-first IA (Connect over OAuth + Tier-1 skills → Restart & verify
    org_<orgId> → Optional: Automatic session capture).

    No API key is created or exposed in Block 1; no raw TOML wall embeds a key;
    when the user opts into Optional: Automatic session capture, BOTH key-mode
    pills ("Key included in prompt" and "Key separate from prompt") are offered
    on both CLI and Desktop, and the surface choice remains reversible."""
    _seed_cookie(page, "u-codex-oauth")
    projection = dict(GRID_PROJECTION, org_id="abcdef0123456789abcdef0123")
    _wire(page, role="owner", onboarding_projection=projection)
    _walk_to_connect(page)
    _untick_all_harnesses(page)

    page.get_by_role("button", name="Codex", exact=True).click()
    group = page.get_by_role("group", name="Codex surface")
    expect(group).to_be_visible(timeout=5_000)
    assert group.locator(".harness-surface").all_inner_texts()[0].startswith("Codex CLI"), \
        "Codex CLI leads the surface row (terminal path)"

    # Codex Desktop: 3-block OAuth-first, no API key block, no false status strip.
    group.get_by_role("button", name="Codex Desktop").click()
    expect(group.get_by_role("button", name="Codex Desktop")).to_have_attribute("aria-pressed", "true")
    desktop_titles = page.locator(".wizard-block-title").all_inner_texts()
    assert len(desktop_titles) == 3, f"Codex Desktop must render 3 OAuth-first blocks, got {desktop_titles}"
    assert desktop_titles[0].endswith("Connect Tortoise over OAuth (no API key)"), desktop_titles
    assert desktop_titles[1].endswith("Restart Codex Desktop, sign in, and verify"), desktop_titles
    assert desktop_titles[2].endswith("Optional: Automatic session capture"), desktop_titles
    assert page.get_by_role("button", name="Create an API key").count() == 0
    assert page.locator(".harness-connect-status").count() == 0, \
        "#16778: OAuth-only Codex Desktop must not render a false unobserved warning strip"

    connect_card = page.get_by_role("region", name="the connect prompt for Codex Desktop")
    expect(connect_card).to_contain_text("https://api.premiselabs.co/mcp")
    expect(connect_card).to_contain_text("~/.agents/skills")
    expect(connect_card).to_contain_text("Remove any bearer_token_env_var or Authorization header")
    expect(connect_card).to_contain_text("https://github.com/daniel-ospina/tortoise/issues")
    assert "tt_" not in connect_card.inner_text()
    verify_card = page.get_by_role("region", name="the verify prompt for Codex Desktop")
    expect(verify_card).to_contain_text("org_" + projection["org_id"])
    expect(verify_card).to_contain_text("stop without writing")

    # Toggling Optional: Automatic session capture reveals the key affordance,
    # both key-mode pills (including on Desktop), and the capture recording block.
    local = page.get_by_role("switch", name=re.compile("local setup", re.I))
    local.check()
    _mint_from_connect(page)
    pills = page.get_by_role("button", name=re.compile("Key (included in|separate from) prompt"))
    expect(pills).to_have_count(2, timeout=5_000)
    page.get_by_role("button", name="Key separate from prompt").click()
    expect(page.locator("code", has_text=MINTED_KEY)).to_be_visible(timeout=5_000)
    capture_card = page.get_by_role("region", name="the local capture prompt for Codex Desktop")
    assert MINTED_KEY not in capture_card.inner_text(), \
        "Key separate from prompt must keep the plaintext key out of the capture prompt"
    desktop_titles_on = page.locator(".wizard-block-title").all_inner_texts()
    assert len(desktop_titles_on) == 4, f"Capture ON adds block 4, got {desktop_titles_on}"
    assert desktop_titles_on[3].endswith("Extract agent sessions into memory"), desktop_titles_on
    local.uncheck()

    # Codex CLI: also 3-block OAuth-first (uses `codex mcp add`, no config.toml TOML wall).
    _pick_only(page, "Codex", "Codex CLI")
    cli_titles = page.locator(".wizard-block-title").all_inner_texts()
    assert len(cli_titles) == 3, f"Codex CLI must render 3 OAuth-first blocks, got {cli_titles}"
    assert cli_titles[0].endswith("Connect Tortoise over OAuth (no API key)"), cli_titles
    assert cli_titles[1].endswith("Sign in, restart Codex, and verify"), cli_titles
    cli_card = page.get_by_role("region", name="the connect prompt for Codex")
    expect(cli_card).to_contain_text("codex mcp add tortoise --url https://api.premiselabs.co/mcp")
    expect(cli_card).to_contain_text("codex mcp login tortoise")
    assert "tt_" not in cli_card.inner_text()

    # Switching to a single-choice family hides the Codex surface row.
    _pick_only(page, "Pi")
    assert page.locator(".harness-surfaces").count() == 0, \
        "the surface row must not leak onto single-choice families (Pi)"


def test_3218_multi_part_procedures_render_a_numbered_step_three(page: Page) -> None:
    """#3218: Pi's connect procedure has two user-visible parts (set up, then
    restart + verify) and Claude Web/Desktop's has two (add the connector,
    then hand Claude the workflows). Each part is its own numbered block — the
    second one used to be a bare caption inside block 2, so the circles said
    (1, 2) while the user had three things to do.

    #2865 interaction: Claude Web/Desktop are now key-less OAuth, so their
    KEY block is gone — the two user-visible parts are (1) add the connector
    and (2) the workflows prompt. #3218's invariant is preserved (the prompt
    hand-off is its own numbered block, not a caption buried in block 1); only
    the count drops from #3218's keyed three to the key-less two."""
    _seed_cookie(page, "u-3218")
    _wire(page, role="owner")
    _walk_to_connect(page)

    # Pi: 1 key → 2 Set up Pi → 3 Restart Pi and verify → 4 Extract sessions
    _pick_only(page, "Pi")
    _mint_from_connect(page)
    titles = page.locator(".wizard-block-title").all_inner_texts()
    assert len(titles) == 4, f"Pi must render four numbered blocks, got {titles}"
    assert titles[0].endswith("Get your API key"), titles
    assert titles[1].endswith("Set up Pi"), titles
    assert titles[2].endswith("Restart Pi and verify"), titles
    assert titles[3].endswith("Extract agent sessions into memory"), titles

    # Claude Web: #2865 made this leaf key-less OAuth, so there is no key
    # block — 1 Add the Claude Web connector → 2 the workflows prompt.
    _pick_only(page, "Claude", "Claude Web")
    titles = page.locator(".wizard-block-title").all_inner_texts()
    assert len(titles) == 2, \
        f"key-less Claude Web must render two numbered blocks, got {titles}"
    assert titles[0].endswith("Add the Claude Web connector"), titles
    assert titles[1].endswith("Give Claude the Tortoise workflows"), titles

    # #16779: Claude Code is now OAuth-first (3 blocks by default: Connect over
    # OAuth → Restart Claude Code and verify → Optional: Automatic session capture;
    # toggling session capture ON adds block 4: Extract agent sessions into memory).
    _pick_only(page, "Claude", "Claude Code")
    titles = page.locator(".wizard-block-title").all_inner_texts()
    assert len(titles) == 3, f"Claude Code (OAuth-first) must render three numbered blocks, got {titles}"
    assert titles[0].endswith("Connect Tortoise over OAuth (no API key)"), titles
    assert titles[1].endswith("Restart Claude Code and verify"), titles
    assert titles[2].endswith("Optional: Automatic session capture"), titles
    page.get_by_role("switch", name=re.compile("local setup", re.I)).check()
    titles_on = page.locator(".wizard-block-title").all_inner_texts()
    assert len(titles_on) == 4, f"Claude Code with capture ON must render four blocks, got {titles_on}"
    assert titles_on[3].endswith("Extract agent sessions into memory"), titles_on


def test_3218_key_row_states_the_visibility_window(page: Page) -> None:
    """#3218: the key surfaces no longer say "(shown once)" — they state the real
    window (visible while on this step) and the recovery path (create one from
    the API Keys page; rotating replaces it).

    The note must render in the DEFAULT 'included' mode too: that mode hides the
    separate key row, and a note gated on the row would leave the commonest
    connect path with no cue at all (review cycle 1, P1)."""
    _seed_cookie(page, "u-3218-key")
    _wire(page, role="owner")
    _walk_to_connect(page)
    _pick_only(page, "Pi")
    _mint_from_connect(page)
    # DEFAULT mode: no separate key row, but the note must still be on screen.
    assert page.locator(".key-row").count() == 0, \
        "the default 'included' mode hides the separate key row"
    note = page.locator(".wizard-note", has_text="Visible only while you're on this step")
    expect(note).to_be_visible(timeout=5_000)
    note_text = note.inner_text()
    assert "API Keys page" in note_text, note_text
    assert "rotating replaces this key" in note_text, note_text
    # Switching to 'separate' shows the row; the note must NOT be duplicated.
    page.get_by_role("button", name="Key separate from prompt").click()
    row = page.locator(".key-row")
    expect(row).to_contain_text("Your API key:", timeout=5_000)
    assert "shown once" not in row.inner_text(), \
        "the row must not claim 'shown once'"
    assert page.locator(".wizard-note", has_text="Visible only while you're on this step").count() == 1, \
        "exactly ONE visibility note may render (not one per key surface)"


def test_first_timer_wizard_build_fork_records_no_catalog_presented(page: Page) -> None:
    """#3913 (owner ruling 2026-09-20): picking the BUILD fork records the fork
    and NO checkpoint step. The build-fork gate is the two acts the server
    OBSERVES — harness-connected + first-points-filed — so the dashboard must
    not write `catalog-presented` (the render-time effect is gone and the pick
    handler's optional mark is gone with it). This is the runtime half of that
    removal: the ONLY client checkpoint on the journey is the fork answer.
    #2323: the org-holding journey never mints a second org.

    #2763 (fixed): the registry fetch was gated on the CONNECT step while the
    # catalog renders one step earlier, so the payload could never reach the
    # card. The gate now names the FORK CARD, and the assertion below is the
    # registry-only name the mock serves — a registry-backed render, not the
    # static offline fallback."""
    _seed_cookie(page, "u-bld")
    cap = _wire(page, role="owner")
    # #2744: the DOCUMENT always loads from the local built-dist preview.
    _goto_local_dashboard(page)
    expect(page.locator("body")).to_contain_text("Continue setup", timeout=20_000)
    page.get_by_role("button", name="Continue setup").click()
    # STEP 0: create/join org (orientation removed per epic #2534). #2912: the
    # org-holding read-only summary shows the stage h1 'Your Organization'.
    # #2364 round-1 (kept through the merge): never 'Create your Organization'
    # on resume/re-entry (#2323 read-only).
    expect(page.locator(".welcome-title")).to_have_text("Your Organization", timeout=10_000)
    expect(page.locator("body")).not_to_contain_text("Create your Organization", timeout=10_000)
    expect(page.locator("body")).to_contain_text("You're set up in", timeout=5_000)
    page.get_by_role("button", name="Continue →").click()
    expect(page.locator("body")).to_contain_text("Choose how you'll use Tortoise", timeout=10_000)
    # STEP 1: fork card — pick the BUILD fork. #2763: the registry fetch is
    # gated on the step that RENDERS the catalog (this card), so the payload
    # reaches it. The mock's module name exists ONLY in the mocked registry and
    # the payload REPLACES the placeholder rather than merging with it, so
    # asserting that name plus the fallback names' absence proves a
    # registry-backed render and not the offline fallback.
    page.get_by_role("button", name=re.compile("Build an application on top")).click()
    expect(page.locator("body")).to_contain_text("Build catalog", timeout=10_000)
    # The fetch is issued by a passive effect when the card mounts — poll
    # instead of snapshotting immediately after the text appears. ⛔ `page=page`
    # is the FIX for the red at 2963b8a44: `cap` is a HOST-side counter advanced
    # by the route handler, and a route handler is dispatched only while the
    # calling thread is inside a Playwright call — a `time.sleep` poll could
    # never see it (see `_wait_until`). The wait is for "at least one"; the
    # EXACTLY ONCE pin is the assert below, so a double fetch still reds.
    _wait_until(lambda: cap["capabilities"] > 0, page=page, timeout_ms=10_000,
                message="the registry catalog fetch from the fork card")  # a PUMPED poll only needs CI-load margin
    assert cap["capabilities"] == 1, (
        "#2004 (W8): the registry catalog must be fetched exactly once, from the "
        f"fork card — observed {cap['capabilities']}")
    expect(page.locator("body")).to_contain_text("Registry-only module", timeout=10_000)
    expect(page.locator("body")).not_to_contain_text("Session recorder")
    page.get_by_role("button", name="Continue →").click()
    expect(page.locator("body")).to_contain_text("Connect your agent", timeout=10_000)
    # #2763: the fetch is once per session and the gate no longer names the
    # connect step at all — advancing past the card must not add a request.
    # This is the SECOND half of the exactly-once pin, so its message names the
    # stage: the failure that red-ed 2963b8a44 was at THIS card's fetch, and a
    # message that cannot say which stage was checked sends the next reader back
    # to the wrong end of the test (it reported `False`, i.e. neither 0 nor 2).
    assert cap["capabilities"] == 1, (
        "#2004 (W8): advancing past the fork card must NOT add a registry fetch — "
        f"the journey must carry exactly one, observed {cap['capabilities']}")
    # #3913: the fork is the ONLY checkpoint the dashboard writes. The old
    # assertion here was the opposite — it required the catalog-presented mark;
    # that write is deleted, so the meaningful pin is now its ABSENCE, and the
    # exact capture proves no OTHER step write was smuggled in beside the fork.
    assert cap["checkpoint"] == [{"fork": "build"}], \
        f"#3913: the build pick must record the fork and NO step: {cap['checkpoint']}"
    assert [c for c in cap["checkpoint"] if c.get("step")] == [], \
        f"#3913: no checkpoint step may be written by the dashboard: {cap['checkpoint']}"
    # the PATCH surface is the other way a catalog mark could return.
    assert [b for b in cap["state"] if b.get("catalog_presented")] == [], \
        f"#3913: no PATCH may record catalog_presented: {cap['state']}"
    assert cap["org_create"] == [], f"#2323 violated: org_create fired: {cap['org_create']}"


def test_build_fork_connected_on_the_two_observed_acts(page: Page) -> None:
    """#3913: the wizard's build path reaches the connected done screen on a
    projection carrying the two OBSERVED acts (harness-connected +
    first-points-filed) and NOT `catalog-presented`, with no catalog row on the
    way. This pins the UI path only — the wizard cursor advances client-side, so
    it would walk the same way before the gate change. The assertions that
    actually pin #3913 live elsewhere: the exact checkpoint capture in
    `test_first_timer_wizard_build_fork_records_no_catalog_presented` above
    (the fork is the ONLY thing written), the per-fork counted rows in the
    dashboard JS unit tests, and the server-side gate in
    test_capabilities_endpoint.py / test_onboarding_auto_complete.py.

    #2005 (W9): the door DERIVES its entry step from this projection. The
    # step-0 → read-only-fork → connect → Skip walk that used to sit here was
    # itself the #2327 restart (every door hardcoded step 0); re-walking a
    # fully-set-up Organization is exactly what the epic's indicator 3 forbids.
    # The read-only FORK card is still covered through the connect step's Back
    # affordance and by the JS unit tests that pin `forkStepState`.

    #16013 (owner decision 2026-12-12, Option 2) OVERRIDES #3513/#14907 here:
    # a connected Organization with no configured data source and no reviewed
    # Step 4 resumes on "Data sources" (index 3), NOT directly on
    # done. Its Continue is the human act that persists `data_sources_reviewed`,
    # and only then does the journey reach done. The reviewed arm (flag already
    # persisted) still resumes straight at done — both arms are asserted below."""
    _seed_cookie(page, "u-bld-2acts")
    proj = {"org_id": "team_o", "fork": "build", "status": "active",
            "onboarding_complete": False,
            "completed_steps": ["team-named", "harness-connected", "first-points-filed"],
            "session_recording": True}
    # The projection handed to the app carries ONLY the two observed acts. That is
    # a fixture premise, not an assertion — the app-derived pin is the done screen
    # below, which must render without a catalog step anywhere in it.
    cap = _wire(page, role="owner", onboarding_projection=proj)
    _goto_local_dashboard(page)
    expect(page.locator("body")).to_contain_text("Continue setup", timeout=20_000)
    page.get_by_role("button", name="Continue setup").click()
    # #16013: the fork is answered (build) and the connection is observed, but
    # Step 4 is unreviewed and no source is configured → the door lands on data
    # sources, never directly on done.
    expect(page.locator(".welcome-title")).to_have_text("Data sources", timeout=10_000)
    page.get_by_role("button", name="Continue →").click()
    # The Continue IS the write the resume keys on, so assert it from the
    # request the browser actually sent — that is what makes a LATER resume land
    # on done (the reviewed arm below).
    assert {"data_sources_reviewed": True} in cap["state"], (
        "#16013: Step 4 Continue must PATCH data_sources_reviewed: true — "
        f"observed {cap['state']}")
    expect(page.locator(".welcome-title")).to_have_text("You're all set", timeout=10_000)
    done = page.locator("div.done")
    expect(done).to_contain_text("Connected", timeout=10_000)
    # No "catalog" text assert here: the done body contains none on any branch,
    # so it would pass unchanged on origin/main and pin nothing (cycle-3 finding).
    # The BUILD branch never renders the SDK/catalog card on this path either.
    expect(page.locator("body")).not_to_contain_text("Build catalog")

    # #16013 reviewed arm: the SAME projection plus the persisted flag resumes
    # straight at done — no data-sources step, no extra human act.
    _seed_cookie(page, "u-bld-2acts-reviewed")
    _wire(page, role="owner", onboarding_projection={**proj, "data_sources_reviewed": True})
    _goto_local_dashboard(page)
    expect(page.locator("body")).to_contain_text("Continue setup", timeout=20_000)
    page.get_by_role("button", name="Continue setup").click()
    expect(page.locator(".welcome-title")).to_have_text("You're all set", timeout=10_000)


def test_resume_door_lands_on_the_fork_card_instead_of_org_create(page: Page) -> None:
    """#2005 (W9) indicator 3 / #2327: a re-entry whose Organization has NOT
    answered the fork card resumes AT the fork card — never back at "Create your
    Organization" (the live defect: "resume setup goes back to creating a new org
    again").

    The projection carries the org (team-named, written by org-create's eager
    init) and NO fork value, which is the once-per-org fork question being open —
    the same arm `forkStepState` gives the card. The read-only org summary is
    skipped because the Organization already exists."""
    _seed_cookie(page, "u-resume-fork")
    _wire(page, role="owner", onboarding_projection={
        "org_id": "team_o", "status": "active", "onboarding_complete": False,
        "completed_steps": ["team-named"], "session_recording": True})
    _goto_local_dashboard(page)
    expect(page.locator("body")).to_contain_text("Continue setup", timeout=20_000)
    page.get_by_role("button", name="Continue setup").click()
    expect(page.locator(".welcome-title")).to_have_text(
        "Choose how you'll use Tortoise", timeout=10_000)
    # the restart this test exists to forbid, asserted in both directions
    expect(page.locator("body")).not_to_contain_text("Create your Organization")
    expect(page.locator("body")).not_to_contain_text("You're set up in")
    # and the card is genuinely ANSWERABLE — a resume that lands on a dead card
    # is no fix. (#14907 stage 6 also makes the answer CHANGEABLE afterwards
    # while setup is open; that path is covered by
    # `test_fork_answer_is_changeable_while_setup_is_open` below.)
    expect(page.get_by_role("button", name="For my internal setup")).to_be_enabled(
        timeout=5_000)
    page.get_by_role("button", name="For my internal setup").click()
    expect(page.locator("body")).to_contain_text("Connect your agent", timeout=10_000)


def test_fork_answer_is_changeable_while_setup_is_open(page: Page) -> None:
    """#14907 stage 6 — the fork answer is CHANGEABLE while setup is unfinished.

    **OVERRIDES:** the fork's server-side set-once rule (`PER_KEY_SEMANTICS['fork']` =
    SET_ONCE, changed → 409 `fork_already_set`); owner decision 2026-11-30,
    recorded on #14907. A permanent answer is too costly for a question that
    moves one checklist item, so the card states the changeability and the
    options stay live.

    The two halves asserted here are the ones only a browser can settle: the
    card SAYS the answer is changeable (a sentence, not a comment), and the
    OTHER option is genuinely clickable after an answer (the pre-#14907 card
    disabled every option at once, which is the "after picking a fork answer the
    other two answers lock forever" defect the owner reported). The server half
    is `write_fork`'s `CHANGEABLE_WHILE_OPEN`, pinned in
    `tests/test_onboarding_state_split_checkpoint.py`."""
    _seed_cookie(page, "u-fork-changeable")
    cap = _wire(page, role="owner")
    # #2744: the document loads from the local built-dist preview, and the
    # entry state settles on the SECOND visit (the first can still render the
    # pre-onboarding shell). Same preamble as the build-fork test above.
    _goto_local_dashboard(page)
    expect(page.locator("body")).to_contain_text("Continue setup", timeout=20_000)
    _goto_local_dashboard(page)
    expect(page.locator("body")).to_contain_text("Continue setup", timeout=20_000)
    page.get_by_role("button", name="Continue setup").click()
    # STEP 0 is the org-holding read-only summary (#2912/#2534), so reaching the
    # fork card takes its own Continue — the same two clicks the build-fork test
    # above makes.
    expect(page.locator(".welcome-title")).to_have_text("Your Organization", timeout=10_000)
    page.get_by_role("button", name="Continue →").click()
    expect(page.locator(".welcome-title")).to_have_text(
        "Choose how you'll use Tortoise", timeout=10_000)

    page.get_by_role("button", name="For my internal setup").click()
    # a self pick advances to the connect step (a BUILD pick stays on the card to
    # show the catalog), so the way back to the card is ← Back — which is also the
    # only real-world path to a change: a user who wants a different answer
    # returns to this step.
    expect(page.locator("body")).to_contain_text("Connect your agent", timeout=10_000)
    page.get_by_role("button", name="← Back").click()
    expect(page.locator(".welcome-title")).to_have_text(
        "Choose how you'll use Tortoise", timeout=10_000)
    # the answer is stated, and so is its changeability
    expect(page.locator("body")).to_contain_text("You chose", timeout=10_000)
    expect(page.locator("body")).to_contain_text("You can change this until setup is finished.")
    # the OTHER real answer is still clickable — not locked by the first pick
    other = page.get_by_role("button", name="Build an application on top")
    expect(other).to_be_enabled(timeout=5_000)
    other.click()
    expect(page.locator("body")).to_contain_text("Build catalog", timeout=10_000)
    # both picks reached the server, in order — the second is not a 409
    assert cap["checkpoint"] == [{"fork": "self"}, {"fork": "build"}], (
        "#14907 stage 6: a changed fork must be WRITTEN, not refused — "
        f"observed {cap['checkpoint']}")


# ── #3428/#2937 (lane B3, review cycle 2 P2-2): runtime coverage for the ──
# Connected branch and its derived capture tense. Before this seam the GET
# /v1/onboarding/state call was unmocked and 401'd, so `serverHarnessConnected`
# was always false and the whole success screen was only pinned by source text.
def _connected_projection(*, receipt: str | None = None, probe: str | None = None) -> dict:
    """A server-observed connection for GET /v1/onboarding/state.

    `completed_steps` carries `harness-connected`; `session_recording` is ON so
    "no sentence" on a key-less leaf is a TRUTH decision (no capture install
    path), never a missing-capability accident. `receipt` names the harness
    whose capture receipt was observed; `probe` names the harness whose install
    PROBE was observed (install confirmed server-side, capture not fired yet).
    With NEITHER, the projection is the #3782 live state — recording on with
    nothing observed for the harness — which must read "No sessions yet"
    (#14907 stage 4: the owner banned "not yet observed"), never a future
    promise. The projection must be WRAPPED by `_wire` (`{"onboarding": …}`) —
    the app reads `st.onboarding`.

    `fork` is deliberately ABSENT: this projection describes the DONE step's
    inputs, and a fork value would put the walk on the build fork's step 2. It
    is no longer about disabled controls — since #14907 stage 6 the fork card's
    options stay enabled while `status` is `active` (the answer became
    changeable until setup is finished). The wizard's local fork choice does not
    need it, and `serverHarnessConnected` reads `completed_steps` only.
    """
    proj = {"org_id": "team_o", "status": "active",
            "onboarding_complete": False,
            "completed_steps": ["team-named", "harness-connected"],
            "session_recording": True}
    if receipt:
        proj[f"session_capture_receipt_{receipt}"] = True
    if probe:
        proj[f"install_probe_{probe}"] = True
    return proj


def _skip_data_sources_to_done(page: Page) -> None:
    """#3513: leave the Data-sources step (index 3) for done (index 4).

    The connect step's skip/advance now lands on the Data-sources step, so any
    journey that used to reach `div.done` one hop after connect must also get
    past this step. Continue — NOT Skip — because Continue leaves
    `wizardPaused` exactly as the caller set it (the connect step's skip pauses,
    its advance does not), so a caller's paused/not-paused reading survives the
    hop; the grid's Skip would pause an advance-path journey and flip the done
    title to the paused wording. Wait on the step TITLE, never on the grid:
    `MemorySources` renders its error card when the onboarding projection is
    unserved (see GRID_PROJECTION), and the step is real either way."""
    expect(page.locator(".welcome-title")).to_have_text("Data sources", timeout=10_000)
    page.get_by_role("button", name="Continue →").click()
    expect(page.locator("div.done")).to_be_visible(timeout=10_000)


def _advance_to_done(page: Page) -> None:
    """Land on the done step from the connect step's advance button (the done
    step's body is gated on the SERVER projection, so how we advanced does not
    matter — this keeps the capture-tense tests focused on the projection).
    #3513: the connect advance lands on the Data-sources step (index 3), so take
    the grid step's own skip to reach done (index 4).

    ⛔ #14907 — "Skip for now" is DELETED from the connect step (the advance is
    the only forward control), so the escape this helper used to take no longer
    exists. The advance lands on the SAME step; the one behavioural difference is
    `wizardPaused`, which #14907 also stops distinguishing (the done heading
    states the outstanding ACTION on both arms), so no caller's reading changes."""
    _advance_connect_to_data_sources(page)
    _skip_data_sources_to_done(page)


def test_done_page_is_one_success_screen_across_every_capture_projection(page: Page) -> None:
    """#3428/#2937 (lane B3) → #14907 WAVE 3 (DECISION 12).

    The four tests this replaces proved the last page's DERIVED capture sentence:
    present tense on a per-harness receipt, future tense (naming the per-machine
    opt-in) after an install probe, the honest "No sessions yet" when neither was
    observed, and silence for a leaf with no capture install path.

    DECISION 12 deletes that sentence, so the tests would now be asserting a
    surface that no longer exists — the coverage moves with the behaviour, to the
    HARNESS step's status strip (`harnessConnectionEvidence`), and this test keeps
    what the old four jointly guaranteed in the direction that still matters:
    the same success screen renders on every one of those projections, and NO
    capture claim leaks back onto it. That is the falsifiable form of "this page
    reports nothing", and it fails loudly if any of the deleted sentences returns.

    (Runtime-proven here because main.jsx is JSX and cannot be imported by the
    JS suite; `captureStatus.test.js` pins the evidence predicate itself.)"""
    projections = [
        ("u-w3-receipt", _connected_projection(receipt="claude")),
        ("u-w3-probe", _connected_projection(probe="claude")),
        ("u-w3-neither", _connected_projection()),
    ]
    for cookie, proj in projections:
        _seed_cookie(page, cookie)
        _wire(page, role="owner", onboarding_projection=proj)
        _walk_to_connect(page)
        _advance_to_done(page)
        expect(page.locator(".welcome-title")).to_have_text("You're all set", timeout=10_000)
        expect(page.locator(".welcome-lede")).to_have_text(
            "What would you like to do first?", timeout=5_000)
        done = page.locator("div.done")
        done.get_by_role("button", name="Make a decision").click()
        expect(done).to_contain_text("Copy the prompt", timeout=5_000)
        text = done.inner_text()
        for claim in ("your agent's sessions", "No sessions yet", "Connected",
                      "We haven't seen", "Finish connecting"):
            assert claim not in text, \
                f"#14907 wave 3: the last page reports nothing about capture or connection: {claim!r} in {text!r}"


def test_build_fork_done_step_never_claims_a_harness_or_filing(page: Page) -> None:
    """#3428/#2937 (lane B3, review cycle 2 P1-2): the self-fork body ("hasn't
    filed anything … head back to Claude Code") is false the moment the user
    runs the wizard's own curl, and names a harness this branch never offered.
    The build leaf must say neither.

    #5378: the older rationale here said the build fork's step-2
    ``POST /v1/points`` "files NO onboarding step", and treated the REST-first
    org's missing completion signal as a separate server-side defect. #3670
    (2026-09-22) landed that signal — an agent-credentialed, non-graph-bound
    ``POST /v1/points`` now files ``harness-connected`` — so these assertions
    pin the leaf's SHAPE only, never the false claim that the REST route files
    nothing."""
    _seed_cookie(page, "u-b3-build")
    _wire(page, role="owner")  # GET unmocked → nothing connected
    _walk_to_fork(page)
    page.get_by_role("button", name=re.compile("Build an application on top")).click()
    page.get_by_role("button", name="Continue →").click()
    expect(page.locator("body")).to_contain_text("Connect your agent", timeout=10_000)
    _advance_to_done(page)
    # review cycle 5 (item 5): the build fork's SKIP path must not fall through
    # to a categorical paused arm above a body that refuses to claim it — this
    # <h1> assertion is what keeps the ordering from silently regressing.
    # review cycle 6 (item 2): the observation phrasing is now the ONLY paused
    # string (the self fork prints it too), so this pins the shared wording.
    # #14907: BOTH observation strings are deleted; the build fork's own arm is
    # `Finish connecting in your app` (wizardFlow.FINISH_CONNECTING_IN_APP).
    expect(page.locator(".welcome-title")).to_have_text(
        "Finish connecting in your app", timeout=10_000)
    text = page.locator("div.done").inner_text()
    assert "we can't tell it's connected yet" in text, \
        f"the build body must state the honest not-observed case: {text!r}"
    assert "hasn't filed anything" not in text, \
        f"#3428 P1-2: the build fork's REST call files a point — this is false: {text!r}"
    assert "Claude Code" not in text, \
        f"#3428 P1-2: the build branch never offers a harness: {text!r}"
    # review cycle 6 (item 10/T3): the `harness-connected` checkpoint assertion
    # that used to sit here was VACUOUS — `_advance_to_done()` clicks "Skip for
    # now", which is state-only and never POSTs a checkpoint, so it could not
    # fail by construction. The deleted writer is covered by the real
    # advance-path controls (the owner connect-step Continue test and the
    # key-less member-advance test) and structurally by
    # wizardConnectTripwire.test.js + distBundle.test.js.
    # review cycle 3 (P1-E + P1-F): the not-connected body may not point at a
    # REST call this branch never rendered (the curl is key-gated) nor at the
    # fork-aware Setup guide, whose only affordance re-enters the wizard at step
    # 0 — always the SDK branch for a build-fork org.
    assert "/v1/points" in text, \
        f"#3428 P1-E: the endpoint must be named, not left as a deictic: {text!r}"
    assert "REST call above" not in text, \
        f"#3428 P1-E: the no-key branch renders no REST call above: {text!r}"
    assert "Setup Guide" not in text, \
        f"#3428 P1-F/P2-10: the unreachable location claim must be gone (and the canonical spelling is 'Setup guide'): {text!r}"


def test_done_page_names_no_harness_and_offers_no_remedy(page: Page) -> None:
    """#3428/#2937 (lane B3) → #14907 WAVE 3 (DECISION 12/13).

    The three tests this replaces pinned the DERIVED not-connected remedy: the
    neutral arm for a fork that never offered a picker (so no harness may be
    named), the "ask an owner or admin for an API key" arm for a member who cannot
    mint, and the deleted fresh-key clause for an owner who hit the wizard's own
    402 cap.

    DECISION 12 deletes the body those clauses repaired, and DECISION 13 records
    the consequence — "the done step no longer names a harness at all, which
    removes the 'which one?' question there". So the surviving contract is the
    one all three shared: NO harness name, NO remedy, no Setup-guide pointer, on
    the forks and roles where those arms were reachable. The path-independence is
    the point — the same page for the unsure fork and for a member.

    ⛔ code-review P2: the docstring used to promise a THIRD arm ("an owner who
    just hit the cap") that was never implemented and whose test
    (`test_wizard_mint_cap_done_step_drops_the_fresh_key_clause`) was deleted with
    no replacement. Two arms are what exists; the page being state-independent is
    why the third adds nothing."""
    # (a) the 'unsure' fork: the connect step's chooser never renders at all.
    _seed_cookie(page, "u-w3-unsure")
    _wire(page, role="owner")  # GET unmocked → nothing connected
    _walk_to_fork(page)
    page.get_by_role("button", name="Not sure yet — decide later").click()
    expect(page.locator("div.done")).to_be_visible(timeout=10_000)
    page.get_by_role("button", name="Make a decision").click()
    text = page.locator("div.done").inner_text()
    for gone in ("Claude", "Cursor", "ask an owner or admin", "Settings → Setup guide",
                 "We haven't seen", "running it creates a fresh key"):
        assert gone not in text, \
            f"#14907 wave 3: the last page names no harness and repairs nothing: {gone!r} in {text!r}"
    assert "Decide skill" in text, f"the page hands over the prompt: {text!r}"

    # (b) a MEMBER on a keyed leaf: the old remedy's mint arm must not print either.
    _seed_cookie(page, "u-w3-member")
    _wire(page, role="member")
    _walk_to_connect(page)
    _advance_to_done(page)
    text = page.locator("div.done").inner_text()
    assert "ask an owner or admin" not in text and "Settings → Setup guide" not in text, \
        f"#14907 wave 3: no remedy renders on the last page: {text!r}"


def test_advance_without_a_connection_warns_and_never_blocks(page: Page) -> None:
    """#14907 WAVE 3 (DECISION 13): leaving the harness step with nothing observed
    for a harness this product CAN observe raises a warning dialog.

    Three properties, all of them the owner's:
      * it never blocks — "Continue anyway" is always offered and lands on the
        data-sources step;
      * "Let me try again" closes it and STAYS on the step;
      * it carries a real diagnosis route — the prompt to hand the agent, which is
        the only party that can see the tools, the config and the error.
    ⛔ And it must NOT appear when a connection HAS been seen for the harness
    (`harnessConnectionEvidence` — a per-harness install probe or capture receipt,
    never the Organization-wide edge), which the second half asserts.

    ⛔ AND IT MUST NOT APPEAR OVER A PROJECTION WE NEVER READ (code-review P1).
    This half used to run with the onboarding GET unmocked, i.e. with `onboarding`
    null — and warning there was the DEFECT, not the expectation: `latest` is null
    on first arrival and on the refresh's failure path, so every leaf reads "no
    evidence" and every Continue claimed "we haven't seen <H> call Tortoise yet"
    from our own missing data. The production fix advances silently in that state;
    the warning's own premise needs a projection that was READ and says nothing is
    observed for the harness, which is what this serves now."""
    _seed_cookie(page, "u-w3-warn")
    _wire(page, role="owner", onboarding_projection={
        "org_id": "team_o", "status": "active", "onboarding_complete": False,
        "completed_steps": ["team-named"], "session_recording": True})
    _walk_to_connect(page)  # picks Claude Code (OAuth-first by default)
    # #16779: OAuth-first Claude Code with session capture OFF has no observable
    # local hook, so turning ON Optional: Automatic session capture activates the
    # observation warning (while OAuth-only stays silent, tested in the strip test).
    page.get_by_role("switch", name=re.compile("local setup", re.I)).check()
    page.get_by_role("button", name=re.compile(r"I've connected it — Continue")).click()

    warn = page.get_by_role("dialog")
    expect(warn).to_be_visible(timeout=10_000)
    expect(warn).to_contain_text("We haven't seen Claude Code call Tortoise yet.")
    # the diagnosis route: the agent prompt, in a copyable block
    expect(warn).to_contain_text("If it keeps failing, give your agent this to find out why:")
    expect(warn.locator(".wizard-prompt-text")).to_contain_text(
        "Tortoise isn't working yet. Find out why and tell me what to do.")
    expect(warn.locator(".wizard-prompt-text")).to_contain_text(
        'follow the section "2. Verify the Connection"')
    expect(warn.get_by_role("button", name="Copy the prompt")).to_be_visible()

    # (1) staying is a real outcome — the dialog closes and the step does not move
    warn.get_by_role("button", name="Let me try again").click()
    expect(page.locator("[role='dialog']")).to_have_count(0, timeout=5_000)
    expect(page.locator(".welcome-title")).to_have_text("Connect your agent harness", timeout=5_000)

    # (2) …and leaving is always possible
    page.get_by_role("button", name=re.compile(r"I've connected it — Continue")).click()
    expect(page.get_by_role("dialog")).to_be_visible(timeout=10_000)
    page.get_by_role("dialog").get_by_role("button", name="Continue anyway").click()
    expect(page.locator(".welcome-title")).to_have_text("Data sources", timeout=10_000)
    # ⛔ No focus assertion is added here, and that is a decision with evidence: this
    # close also ADVANCES a step, and the step-announcement effect (`wizardCardRef
    # .focus()`, declared ~1,850 lines earlier so its setup runs after the dialog
    # cleanup) owns focus on every step change. A build of the PRE-fix commit lands
    # focus on the same element as this head, so an assertion here would pass before
    # and after the dialog's restore was added — a pin that cannot red. The closes
    # that STAY on the step (Escape, backdrop, "Let me try again") are the ones the
    # restore actually fixes, and `dialogContainmentRemainderTripwire` grades that
    # order at the source.


def test_harness_step_status_strip_names_the_harness_and_re_checks(page: Page) -> None:
    """#14907 WAVE 3 (DECISION 12): the live status strip under the numbered blocks.

    It replaces the anonymous Organization-wide "Success. Your agent called
    Tortoise." line, which could not say WHICH agent because it read an edge that
    records no harness. This one reads per-harness evidence, so it names the
    harness — and it prints nothing at all until there is both a subject (a picked
    harness) and a read (the projection), because "we haven't seen X" over an
    unread projection would be a claim about the user's machine drawn from our own
    missing data."""
    _seed_cookie(page, "u-w3-strip")
    _wire(page, role="owner")  # GET unmocked → onboarding is null (nothing known)
    _walk_to_fork(page)
    page.get_by_role("button", name="For my internal setup").click()
    expect(page.locator("body")).to_contain_text("Connect your agent", timeout=10_000)
    # nothing picked → no strip, no status sentence
    assert page.locator(".harness-connect-status").count() == 0, \
        "#14907: no status before a harness is picked — there is no subject"
    page.get_by_role("button", name="Claude", exact=True).click()
    page.get_by_role("button", name="Claude Code").click()
    # the pick now exists, but `_wire`'s default 401 leaves the projection UNREAD —
    # and "nothing is known yet" must print nothing. Saying "we haven't seen Claude
    # Code call Tortoise yet" over a projection we never received would be a claim
    # about the user's machine drawn from our own missing data.
    expect(page.locator(".wizard-prompt-card").first).to_be_visible(timeout=10_000)
    assert page.locator(".harness-connect-status").count() == 0, \
        "#14907: no status over an unread projection — nothing is known yet"

    # now serve a projection with NO per-harness evidence: OAuth-only Claude Code
    # stays honestly silent; toggling Optional: Automatic session capture ON
    # activates the status strip and Re-check.
    _seed_cookie(page, "u-w3-strip-2")
    _wire(page, role="owner", onboarding_projection={
        "org_id": "team_o", "status": "active", "onboarding_complete": False,
        "completed_steps": ["team-named"], "session_recording": True})
    _walk_to_connect(page)
    assert page.locator(".harness-connect-status").count() == 0, \
        "#16779: OAuth-only Claude Code without capture must stay honestly silent"
    page.get_by_role("switch", name=re.compile("local setup", re.I)).check()
    strip = page.locator(".harness-connect-status")
    expect(strip).to_contain_text("We haven't seen Claude Code call Tortoise yet.", timeout=10_000)
    expect(strip.get_by_role("button", name="Re-check connection")).to_be_visible()
    # ⛔ and it is PER harness: evidence for ANOTHER harness must not turn this line
    # green (the org-wide edge is not per-harness evidence — #14918 cycles 9-10).
    _seed_cookie(page, "u-w3-strip-3")
    _wire(page, role="owner", onboarding_projection={
        "org_id": "team_o", "status": "active", "onboarding_complete": False,
        "completed_steps": ["team-named", "harness-connected"], "session_recording": True,
        "install_probe_codex": True})
    _walk_to_connect(page)  # picks Claude Code
    page.get_by_role("switch", name=re.compile("local setup", re.I)).check()
    expect(page.locator(".harness-connect-status")).to_contain_text(
        "We haven't seen Claude Code call Tortoise yet.", timeout=10_000)

    # …and THIS harness's evidence turns it green, by name
    _seed_cookie(page, "u-w3-strip-4")
    _wire(page, role="owner", onboarding_projection={
        "org_id": "team_o", "status": "active", "onboarding_complete": False,
        "completed_steps": ["team-named"], "session_recording": True,
        "install_probe_claude": True})
    _walk_to_connect(page)
    page.get_by_role("switch", name=re.compile("local setup", re.I)).check()
    expect(page.locator(".harness-connect-status")).to_contain_text(
        "Success. Claude Code just called Tortoise.", timeout=10_000)

    # …and it refuses a leaf the product cannot OBSERVE. Claude Web has no recorder
    # and no per-harness evidence key can ever exist for it (the OAuth attribution
    # is the next wave), so a line here would say "We haven't seen Claude Web call
    # Tortoise yet" to every working connector, permanently, beside a Re-check that
    # re-reads a projection in which that key cannot appear. The chosen arm is
    # SILENCE — the same population the advance warning is scoped to — so the group
    # renders its procedure and no status line at all.
    _seed_cookie(page, "u-w3-strip-teach-human")
    _wire(page, role="owner", onboarding_projection={
        "org_id": "team_o", "status": "active", "onboarding_complete": False,
        "completed_steps": ["team-named"], "session_recording": True})
    _walk_to_connect(page)
    _pick_only(page, "Claude", "Claude Web")
    expect(page.locator(".harness-connect-group")).to_have_count(1, timeout=10_000)
    assert page.locator(".harness-connect-status").count() == 0, \
        "#14907: a teach-human leaf gets no status line — nothing could ever " \
        "contradict an observation claim there"
    assert page.get_by_role("button", name="Re-check connection").count() == 0, \
        "#14907: and no Re-check — it could only re-read a projection in which that " \
        "harness's key cannot appear"
    assert "We haven't seen Claude Web" not in page.locator("body").inner_text(), \
        "#14907: the strip must never claim a connector we cannot observe is unseen"


def test_several_harnesses_in_one_pass_with_a_checkmark_each(page: Page) -> None:
    """#14907 WAVE 3 (DECISION 13): the picker is a CHECKLIST.

    Owner: "i want that screen to allow me several". Ticking Claude Code and
    Cursor renders BOTH procedures, each under its own heading, each with its own
    status line and its own Re-check — and the bubbles show a checkmark for every
    harness the server has evidence for, which is the only signal that may become
    a tick (per-harness install probe / capture receipt; never the Organization
    edge, never a self-reported client name)."""
    _seed_cookie(page, "u-w3-multi")
    _wire(page, role="owner", onboarding_projection={
        "org_id": "team_o", "status": "active", "onboarding_complete": False,
        "completed_steps": ["team-named"], "session_recording": True,
        "install_probe_claude": True})
    _walk_to_fork(page)
    page.get_by_role("button", name="For my internal setup").click()
    expect(page.locator("body")).to_contain_text("Connect your agent", timeout=10_000)

    # tick Claude Code (family → surface: a family click only REVEALS)
    page.get_by_role("button", name="Claude", exact=True).click()
    page.get_by_role("button", name="Claude Code").click()

    # ONE group so far: no heading is needed for a single harness
    expect(page.locator(".harness-connect-group")).to_have_count(1, timeout=10_000)
    assert page.locator(".harness-group-title").count() == 0, \
        "#14907: a single ticked harness needs no group heading"

    # …then Cursor, whose family row IS its surface (single-surface family), so
    # that one click both reveals and ticks it.
    page.get_by_role("button", name="Grok Build (Cursor)", exact=True).click()
    expect(page.locator(".harness-connect-group")).to_have_count(2, timeout=10_000)
    titles = page.locator(".harness-group-title")
    expect(titles).to_have_count(2)
    assert [t.strip().lower() for t in titles.all_inner_texts()] == ["claude code", "grok build (cursor)"], \
        "each group is named, in TICK order, so the page reads 1..n then 1..m"

    # each group carries its own status line and its own Re-check once its
    # local capture lane is opted in (#16779 / #16780: OAuth-first harnesses
    # are observable when local session capture is enabled).
    switches = page.get_by_role("switch", name=re.compile("local setup", re.I))
    switches.nth(0).check()
    switches.nth(1).check()
    strips = page.locator(".harness-connect-status")
    expect(strips).to_have_count(2)
    expect(strips.nth(0)).to_contain_text("Success. Claude Code just called Tortoise.")
    expect(strips.nth(1)).to_contain_text("We haven't seen Grok Build (Cursor) call Tortoise yet.")
    assert strips.nth(0).get_by_role("button", name="Re-check connection").count() == 1
    assert strips.nth(1).get_by_role("button", name="Re-check connection").count() == 1

    # the checkmarks: ONLY the harness with evidence, in its own bubble
    claude = page.get_by_role("button", name=re.compile(r"^Claude\b"))
    cursor = page.get_by_role("button", name=re.compile(r"^Grok Build \(Cursor\)"))
    expect(claude).to_contain_text("✓")
    assert "✓" not in cursor.inner_text(), \
        "#14907: a checkmark is evidence for THAT harness — never inferred from another"

    # un-ticking a harness removes its group and its blocks
    page.get_by_role("button", name="Grok Build (Cursor)", exact=True).click()
    expect(page.locator(".harness-connect-group")).to_have_count(1, timeout=10_000)
    expect(page.locator(".harness-group-title")).to_have_count(0)


def test_demand_delayed_org_switch_wizard_and_settings(page: Page) -> None:
    """#15900: delayed GET/POST responses for Organization A never leak into B on Settings or Wizard."""
    _seed_cookie(page, "u-multi-org")
    orgs = [
        {"org_id": "org-a", "name": "Acorn Studio", "org_name": "Acorn Studio", "role": "owner"},
        {"org_id": "org-b", "name": "Elm Studio", "org_name": "Elm Studio", "role": "owner"},
    ]
    projections = {
        "org-a": {"org_id": "org-a", "status": "active", "onboarding_complete": False,
                  "completed_steps": ["team-named"], "session_recording": False, "github_connected": False},
        "org-b": {"org_id": "org-b", "status": "active", "onboarding_complete": False,
                  "completed_steps": ["team-named"], "session_recording": False, "github_connected": False},
    }
    _hold_demand_response(page, method="ALL")
    cap = _wire(
        page, role="owner", key_rows=[DURABLE_ROW], orgs=orgs,
        org_keys={"org-a": "a" * 32, "org-b": "b" * 32},
        onboarding_projection=projections,
        demand_seed={"org-b": [("linear", 1)]},
    )
    page.goto(DASHBOARD_URL + "#settings-memory-heading", wait_until="domcontentloaded")
    expect(page.locator(".integrations-grid")).to_be_visible(timeout=10_000)
    _wait_until(
        lambda: page.evaluate("() => (window.__ttDemandGates || []).some(g => g.url.includes('org_id=org-a'))"),
        page=page, message="initial org-a demand GET held in flight",
    )

    # Click Slack on org-a (POST queued behind hold), close modal, switch to org-b while BOTH org-a requests are held.
    _open_coming_soon(page, key="slack")
    _wait_until(
        lambda: page.evaluate("() => (window.__ttDemandGates || []).filter(g => g.url.includes('org_id=org-a')).length >= 2"),
        page=page, message="org-a POST queued behind held GET",
    )
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog")).to_have_count(0)

    page.locator(".account-blob-btn").click()
    page.locator(".account-menu button", has_text="Elm Studio").click()
    _wait_until(
        lambda: page.evaluate("() => (window.__ttDemandGates || []).some(g => g.url.includes('org_id=org-b'))"),
        page=page, message="org-b demand GET arrived",
    )
    # Release ONLY org-b GET while org-a GET + POST remain held.
    _release_demand_hold(page, match="org_id=org-b")
    expect(page.locator('.integration-tile[data-integration-key="linear"] .integration-badge')).to_have_text(
        "Interest recorded", timeout=10_000)
    expect(page.locator('.integration-tile[data-integration-key="slack"] .integration-badge')).to_have_text(
        "Show interest", timeout=5_000)

    # Now release org-a held GET + POST while Elm Studio (org-b) is still on screen: org-b stays clean.
    _release_demand_hold(page, match="org_id=org-a")
    _wait_until(lambda: any(d["org_id"] == "org-a" and d.get("status") == 200 for d in cap["demand"]),
                page=page, message="delayed org-a POST completed in background")
    expect(page.locator('.integration-tile[data-integration-key="slack"] .integration-badge')).to_have_text(
        "Show interest", timeout=5_000)

    # Release gate globally and click Slack on org-b -> targets org-b only.
    _release_demand_hold(page)
    _open_coming_soon(page, key="slack")
    expect(page.locator('.integration-tile[data-integration-key="slack"] .integration-badge')).to_have_text(
        "Interest recorded", timeout=10_000)
    assert any(d["org_id"] == "org-b" and d["body"]["integration_key"] == "slack" for d in cap["demand"]), cap["demand"]
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog")).to_have_count(0, timeout=5_000)

    # Switch back to org-a: org-a kept its delayed Slack write and never inherited org-b Linear.
    page.locator(".account-blob-btn").click()
    page.locator(".account-menu button", has_text="Acorn Studio").click()
    expect(page.locator('.integration-tile[data-integration-key="linear"] .integration-badge')).to_have_text(
        "Show interest", timeout=10_000)
    expect(page.locator('.integration-tile[data-integration-key="slack"] .integration-badge')).to_have_text(
        "Interest recorded", timeout=10_000)

    # Wizard mount (<h2> heading) reflects org-a state independently without re-POSTing.
    before_wizard_demand = len(cap["demand"])
    _walk_to_connect(page)
    _advance_connect_to_data_sources(page)
    expect(page.locator("h2.integration-catalog-heading")).to_be_visible(timeout=5_000)
    expect(page.locator('.integration-tile[data-integration-key="slack"] .integration-badge')).to_have_text(
        "Interest recorded", timeout=10_000)
    _open_coming_soon(page, key="slack")
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog")).to_have_count(0, timeout=5_000)
    assert len(cap["demand"]) == before_wizard_demand == 2, cap["demand"]


def test_demand_no_organization_sends_no_requests(page: Page) -> None:
    """#15900: an account with empty /v1/organizations never emits demand GET/POST calls."""
    _seed_cookie(page, "u-no-org")
    cap = _wire(page, orgs=[])
    page.goto(DASHBOARD_URL + "#settings-memory-heading", wait_until="domcontentloaded")
    expect(page.locator(".welcome-title")).to_have_text("Create your Organization", timeout=10_000)
    assert cap["demand_gets"] == [], cap["demand_gets"]
    assert cap["demand"] == [], cap["demand"]


def test_demand_upstream_429_retry_preserves_idempotency_key(page: Page) -> None:
    """#15900: upstream_status=429 retryable refusal preserves X-Idempotency-Key across retry."""
    cap = _open_grid(
        page,
        demand_failures=[(502, {"detail": "rate limited", "upstream_status": 429})],
    )
    slack = page.locator('.integration-tile[data-integration-key="slack"]')
    dialog, _ = _open_coming_soon(page, key="slack")
    expect(slack.locator(".integration-badge")).to_have_text("Interest unconfirmed", timeout=10_000)
    page.get_by_role("button", name="Close").click()
    expect(dialog).to_have_count(0)

    first_key = cap["demand"][0]["idempotency_key"]
    assert cap["demand"][0]["status"] == 502

    dialog, _ = _open_coming_soon(page, key="slack")
    expect(slack.locator(".integration-badge")).to_have_text("Interest recorded", timeout=10_000)
    assert len(cap["demand"]) == 2 and cap["demand"][1]["idempotency_key"] == first_key, cap["demand"]


def test_demand_malformed_2xx_reconciles_with_fresh_get_and_reload(page: Page) -> None:
    """#15900: a malformed committed 2xx receipt reconciles by fresh GET and survives reload without resending."""
    cap = _open_grid(page, demand_failures=[(200, {"weird": True}, True)])
    linear = page.locator('.integration-tile[data-integration-key="linear"]')
    dialog, _ = _open_coming_soon(page, key="linear")
    expect(linear.locator(".integration-badge")).to_have_text("Interest recorded", timeout=10_000)
    assert len(cap["demand"]) == 1 and len(cap["demand_gets"]) >= 2, cap
    page.get_by_role("button", name="Close").click()
    expect(dialog).to_have_count(0)

    page.reload(wait_until="domcontentloaded")
    page.goto(DASHBOARD_URL + "#settings-memory-heading", wait_until="domcontentloaded")
    expect(page.locator('.integration-tile[data-integration-key="linear"] .integration-badge')).to_have_text(
        "Interest recorded", timeout=10_000)
    assert len(cap["demand"]) == 1, "reloading must reconcile without resending POST"


def test_demand_access_denial_403_sticky_503_and_recovery(page: Page) -> None:
    """#15900: in-session 403 -> sticky 503 -> valid 200 restores authority cleanly."""
    _seed_cookie(page, "u-denial")
    cap = _wire(page, role="owner", key_rows=[DURABLE_ROW], onboarding_projection=GRID_PROJECTION,
                demand_get_statuses=[403, 503])
    page.goto(DASHBOARD_URL + "#settings-memory-heading", wait_until="domcontentloaded")
    slack = page.locator('.integration-tile[data-integration-key="slack"]')
    expect(slack.locator(".integration-badge")).to_have_text("View details", timeout=10_000)

    # Click #1 triggers recovery GET -> pops 503 (sticky denial remains).
    dialog, _ = _open_coming_soon(page, key="slack")
    expect(dialog.locator("#integration-access-status")).to_contain_text("You need access to")
    _wait_until(lambda: len(cap["demand_gets"]) >= 2, page=page, message="503 sticky check completed")
    expect(slack.locator(".integration-badge")).to_have_text("View details")
    assert cap["demand"] == [], "denied state never sends POST"
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)

    # Click #2 triggers recovery GET -> gets 200 (restores authority; observes recovery before next POST).
    dialog, _ = _open_coming_soon(page, key="slack")
    expect(slack.locator(".integration-badge")).to_have_text("Show interest", timeout=10_000)
    assert cap["demand"] == [], "authority-recovery click must not auto-POST"
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)

    # Click #3 sends POST normally now that authority is restored.
    dialog, _ = _open_coming_soon(page, key="slack")
    expect(slack.locator(".integration-badge")).to_have_text("Interest recorded", timeout=10_000)
    assert len(cap["demand"]) == 1, cap["demand"]


def test_demand_401_post_shows_sign_in_prompt(page: Page) -> None:
    """#15900: a 401 POST signs out the demand session and surfaces sign-in copy immediately."""
    cap = _open_grid(page, demand_failures=[401])
    dialog, _ = _open_coming_soon(page, key="slack")
    expect(dialog.locator("#integration-access-status")).to_contain_text(
        "Sign in again to show interest.", timeout=5_000)
    assert len(cap["demand"]) == 1


def test_demand_two_tabs_coordinate_one_write(page: Page) -> None:
    """#15900: two tabs sharing BrowserContext coordinate one write via storage + Web Locks."""
    _seed_cookie(page, "u-two-tabs")
    cap = _wire(
        page, role="owner", key_rows=[DURABLE_ROW], onboarding_projection=GRID_PROJECTION,
        target=page.context,
    )
    _hold_demand_response(page, method="POST")
    page.goto(DASHBOARD_URL + "#settings-memory-heading", wait_until="domcontentloaded")
    expect(page.locator(".integrations-grid")).to_be_visible(timeout=10_000)

    tab2 = page.context.new_page()
    try:
        _hold_demand_response(tab2, method="POST")
        tab2.goto(DASHBOARD_URL + "#settings-memory-heading", wait_until="domcontentloaded")
        expect(tab2.locator(".integrations-grid")).to_be_visible(timeout=10_000)

        page.locator('.integration-tile[data-integration-key="slack"]').click()
        _wait_until(lambda: page.evaluate("() => (window.__ttDemandGates || []).length >= 1"),
                    page=page, message="tab1 POST held at gate")
        tab2.locator('.integration-tile[data-integration-key="slack"]').click()
        _release_demand_hold(page)
        _release_demand_hold(tab2)

        expect(page.locator('.integration-tile[data-integration-key="slack"] .integration-badge')).to_have_text(
            "Interest recorded", timeout=10_000)
        expect(tab2.locator('.integration-tile[data-integration-key="slack"] .integration-badge')).to_have_text(
            "Interest recorded", timeout=10_000)
        assert len(cap["demand"]) == 1, f"two coordinated tabs must emit one POST: {cap['demand']}"
    finally:
        tab2.close()


@pytest.mark.parametrize("width", [320, 390])
def test_demand_catalog_structure_live_announcements_and_mobile_layout(page: Page, width: int) -> None:
    """#15900: valid heading/list separation, live announcements, category filtering, and clean phone layout."""
    _seed_cookie(page, f"u-cat-{width}")
    _wire(page, role="owner", key_rows=[DURABLE_ROW], onboarding_projection=GRID_PROJECTION)
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(DASHBOARD_URL + "#settings-memory-heading", wait_until="domcontentloaded")
    expect(page.locator(".integrations-grid")).to_be_visible(timeout=10_000)

    assert page.locator("h4.integration-catalog-heading").is_visible()
    assert page.locator('ul .integration-catalog-head').count() == 0, "controls live outside <ul>"
    assert page.locator('ul[aria-label="Explore integrations"]').count() == 1
    page.locator('.integration-catalog-filters button[data-filter="analytics-bi"]').click()
    expect(page.locator(".integration-catalog-status")).to_contain_text("1 integration matches.")

    mobile_metrics = page.evaluate("""() => {
      const root = document.querySelector('.memory-sources');
      if (!root) return { missing: true };
      const vw = window.innerWidth;
      const overflowing = [];
      for (const el of [root, ...root.querySelectorAll('*')]) {
        if (el.classList && el.classList.contains('sr-only')) continue;
        const r = el.getBoundingClientRect();
        if (r.width === 0 && r.height === 0) continue;
        if (r.right > vw + 1 || el.scrollWidth > el.clientWidth + 1) {
          overflowing.push({ tag: el.tagName, cls: el.className, right: Math.round(r.right), vw, sw: el.scrollWidth, cw: el.clientWidth });
        }
      }
      const chipTooSmall = [...document.querySelectorAll('.integration-catalog-filters button.ghost')]
        .filter(el => {
          const r = el.getBoundingClientRect();
          return r.height < 44 || r.width < 44;
        }).length;
      const controlTooSmall = [...document.querySelectorAll('.integration-catalog-search, .integration-catalog-head > button, .memory-sources > button.ghost.small')]
        .filter(el => {
          const r = el.getBoundingClientRect();
          return (r.width > 0 || r.height > 0) && r.height < 44;
        }).length;
      return { missing: false, vw, overflowing: overflowing.slice(0, 8), tooSmall: chipTooSmall + controlTooSmall };
    }""")
    assert not mobile_metrics["missing"] and not mobile_metrics["overflowing"], (
        f"catalog horizontal overflow at {width}px: {mobile_metrics}")
    assert mobile_metrics["tooSmall"] == 0, f"touch target smaller than 44px at {width}px: {mobile_metrics}"

    dialog, _ = _open_coming_soon(page, key="supabase_org")
    assert page.locator(".integration-modal .wizard-actions button").evaluate(
        "el => el.getBoundingClientRect().height >= 44"), f"modal Close button < 44px at {width}px"
    expect(dialog.locator("#integration-access-status .sr-only")).to_contain_text(
        "Interest recorded for Supabase", timeout=10_000)
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
