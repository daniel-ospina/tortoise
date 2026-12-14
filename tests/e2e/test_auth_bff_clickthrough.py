"""
Real-browser clickthrough for the #3501 BFF auth flow.

Unlike `tests/e2e/auth/test_bff_flow.py` (HTTP-level), this drives an actual
Chromium through the flow and asserts the properties that only a browser can
demonstrate:

  1. the session cookie is genuinely `HttpOnly` — `document.cookie` cannot see it
  2. `document.cookie` exposes NO session material at all (the property the whole
     redesign exists to obtain — the old flow put tokens where JS could read them)
  3. the redirect chain completes and the app's own session endpoint agrees

Harness: serve the `tortoise-dashboard` project with
`wrangler pages dev dist` (the BFF and the session cookie issuance live there
since #4054), mock Supabase Auth locally (real ES256 + real S256).
Opt-in via AUTH_CLICKTHROUGH=1.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest

from tests.e2e.auth.bff_test_helpers import (
    d1_sqlite_files,
    ensure_dashboard_dist,
    pick_free_port,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
# #4054: the BFF moved to the `tortoise-dashboard` project. These suites
# must boot THAT Pages project — serving website/ would answer /auth/*
# with the SPA fallback and no session would ever be minted.
DASHBOARD_DIR = REPO_ROOT / "website" / "apps" / "dashboard"
MOCK = REPO_ROOT / "tests" / "e2e" / "auth" / "mock_supabase.mjs"

# Ports are claimed at runtime. Both e2e modules previously defaulted to the
# SAME pair (8993/8994) and are run in one pytest invocation in CI, and
# `_wait()` returns True for ANY listener — so a stale wrangler from a
# previous run (built from older code) could be silently adopted.
APP_PORT = int(os.environ.get("AUTH_CT_APP_PORT", "9000"))
MOCK_PORT = int(os.environ.get("AUTH_CT_MOCK_PORT", "9001"))
APP = f"http://localhost:{APP_PORT}"
MOCK_URL = f"http://localhost:{MOCK_PORT}"

pytestmark = pytest.mark.skipif(
    os.environ.get("AUTH_CLICKTHROUGH") != "1",
    reason="opt-in: set AUTH_CLICKTHROUGH=1 (spawns a local server + browser)",
)


def _stop(proc) -> None:
    """Terminate a process group and REAP it.

    Without the wait, a subsequent module's readiness probe can succeed against
    this dying server and adopt it — green, testing stale code.
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        return
    try:
        proc.wait(timeout=15)
    except Exception:
        # Escalate to SIGKILL; the process may already be gone, which is fine.
        with contextlib.suppress(Exception):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)


def _wait(port: int, timeout: float = 90.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.4)
    return False


@pytest.fixture(scope="module")
def running_stack(tmp_path_factory):
    for binary in ("node", "wrangler"):
        if not shutil.which(binary):
            if os.environ.get("AUTH_ALLOW_NO_TOOLCHAIN") == "1":
                pytest.skip(f"{binary} unavailable (AUTH_ALLOW_NO_TOOLCHAIN=1)")
            pytest.fail(
                f"{binary} not available — this suite is the ONLY place the browser-level\n"
                "session properties are asserted; it must not silently skip. Install it or\n"
                "set AUTH_ALLOW_NO_TOOLCHAIN=1 to opt out explicitly."
            )

    # `wrangler pages dev dist` needs the built root (vite copies public/ into
    # dist/); building here keeps the suite self-sufficient rather than depending
    # on `tests/e2e/auth/` having run first in the same job.
    ensure_dashboard_dist()

    global APP_PORT, MOCK_PORT, APP, MOCK_URL
    claimed: set[int] = set()
    APP_PORT = pick_free_port(APP_PORT, claimed)
    MOCK_PORT = pick_free_port(MOCK_PORT, claimed)
    inspector_port = pick_free_port(9300, claimed)
    assert len({APP_PORT, MOCK_PORT, inspector_port}) == 3
    APP = f"http://localhost:{APP_PORT}"
    MOCK_URL = f"http://localhost:{MOCK_PORT}"

    # This module owns a fresh, private D1 root and private child homes. The
    # state must start with no account data, and sibling suites cannot see it.
    persist = tmp_path_factory.mktemp("auth-bff-clickthrough-d1")
    private_home = tmp_path_factory.mktemp("auth-bff-clickthrough-home")
    assert not list(persist.glob("**/*.sqlite")), "private D1 state must start empty"

    child_env = os.environ.copy()
    child_env.update(
        {
            "HOME": str(private_home),
            "XDG_CONFIG_HOME": str(private_home / ".config"),
            "XDG_CACHE_HOME": str(private_home / ".cache"),
            "XDG_DATA_HOME": str(private_home / ".local" / "share"),
            "WRANGLER_SEND_METRICS": "false",
        }
    )
    mock_env = child_env.copy()
    mock_env["MOCK_PORT"] = str(MOCK_PORT)
    mock = subprocess.Popen(
        [shutil.which("node"), str(MOCK)], cwd=str(MOCK.parent), env=mock_env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    assert _wait(MOCK_PORT), "mock supabase failed to start"

    app = subprocess.Popen(
        [
            shutil.which("wrangler"), "pages", "dev", "dist",
            "--port", str(APP_PORT), "--ip", "127.0.0.1",
            "--inspector-port", str(inspector_port),
            "--d1", "SESSIONS",
            "--persist-to", str(persist),
            "-b", f"SUPABASE_URL={MOCK_URL}",
            "-b", "SUPABASE_ANON_KEY=mock-anon-key",
            "-b", f"AUTH_CALLBACK_URL={APP}/auth/callback",
        # Topology as configuration. Without this, /welcome redirects a
        # signed-in visitor to the real app origin and the test client follows
        # that redirect off-box (403). Binding it locally also exercises the
        # config-not-literal change from SCOPE.md 6.
        "-b", f"APP_ORIGIN={APP}",
        ],
        cwd=str(DASHBOARD_DIR),
        env=child_env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    ok = _wait(APP_PORT)
    if not ok:
        _stop(app)
        _stop(mock)
        pytest.fail("wrangler pages dev failed to start")
    time.sleep(2.5)

    yield {"app": APP, "mock": MOCK_URL, "persist": persist, "home": private_home}

    for p in (app, mock):
        _stop(p)


def test_browser_clickthrough_session_is_httponly_and_invisible_to_js(running_stack):
    """The one assertion this whole redesign exists to make true."""
    import playwright.sync_api as playwright_sync  # hard dep: see the note above
    with playwright_sync.sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()

        # Click through: /auth/start -> authorize -> /auth/callback -> /welcome
        page.goto(f"{APP}/auth/start", wait_until="load", timeout=45_000)
        page.wait_for_load_state("load", timeout=30_000)

        # --- the security property -------------------------------------------------
        cookies = {c["name"]: c for c in ctx.cookies()}
        session = cookies.get("__Host-session")
        assert session is not None, (
            f"no __Host-session cookie after clickthrough; url={page.url} "
            f"cookies={list(cookies)}"
        )
        assert session["httpOnly"] is True, "SESSION COOKIE IS READABLE BY JAVASCRIPT"
        assert session["secure"] is True, "session cookie must be Secure"
        assert session["sameSite"].lower() == "lax", session["sameSite"]
        assert session["path"] == "/", session["path"]
        # `__Host-` semantics: no Domain attribute at all.
        assert not session.get("domain", "").startswith("."), (
            f"session cookie must be host-only, got domain={session.get('domain')}"
        )

        # --- JS cannot see it, and no token material leaks into JS ------------------
        visible = page.evaluate("() => document.cookie")
        assert "__Host-session" not in visible, f"JS can read the session cookie: {visible}"
        assert "access_token" not in visible and "refresh_token" not in visible, visible

        # No session material left in storage either — the old flow leaked here.
        storage = page.evaluate(
            "() => JSON.stringify({ls: {...localStorage}, ss: {...sessionStorage}})"
        )
        assert "eyJ" not in storage, f"a JWT is sitting in web storage: {storage[:400]}"
        assert "access_token" not in storage, storage[:400]

        # --- the app agrees ---------------------------------------------------------
        status = page.evaluate(
            "async () => (await fetch('/api/session', {credentials: 'same-origin'})).status"
        )
        assert status == 200, (
            f"/api/session should report signed in, got {status}; page.url={page.url}"
        )

        body = page.evaluate(
            "async () => await (await fetch('/api/session', {credentials:'same-origin'})).json()"
        )
        assert body.get("user", {}).get("id"), body

        browser.close()


def _session_cookie_value(ctx) -> str:
    for cookie in ctx.cookies():
        if cookie["name"] == "__Host-session":
            return cookie["value"]
    raise AssertionError("expected a __Host-session cookie")


def _read_session(page):
    return page.evaluate(
        """async () => {
            const r = await fetch('/api/session', {
                credentials: 'same-origin',
                headers: { Accept: 'application/json' },
            });
            let body = null;
            try { body = await r.json(); } catch (e) { body = null; }
            return { status: r.status, body };
        }"""
    )


def _email_confirm_sign_in(page) -> None:
    """Complete the real email-confirmation GET + explicit POST for identity 1."""
    page.goto(
        f"{APP}/auth/confirm?token_hash=first-identity&type=email",
        wait_until="load",
        timeout=45_000,
    )
    assert "Confirm it's you" in page.content()
    assert "user-456@example.test" in page.content()
    page.click("#continue")
    page.wait_for_url(
        lambda url: url.startswith(APP) and "/auth/confirm" not in url and "/welcome" not in url,
        timeout=45_000,
        wait_until="load",
    )


def _deliver_old_response(page, old_response) -> dict:
    """Deliver the unmodified saved 401 to one live browser read."""
    delivered = {"count": 0}
    exact_url = f"{APP}/api/session"

    def handler(route):
        if route.request.method == "GET" and route.request.url == exact_url:
            delivered["count"] += 1
            route.fulfill(response=old_response)
        else:
            route.fallback()

    page.route(exact_url, handler)
    try:
        result = page.evaluate(
            """async () => {
                const r = await fetch('/api/session', {
                    credentials: 'same-origin',
                    headers: { Accept: 'application/json' },
                });
                let body = null;
                try { body = await r.json(); } catch (e) { body = null; }
                return { status: r.status, body };
            }"""
        )
    finally:
        page.unroute(exact_url, handler)
    assert delivered["count"] == 1, "the saved response must be delivered exactly once"
    assert result["status"] == old_response.status
    return result


@pytest.mark.parametrize("delivery_order", ["early", "late"])
def test_delayed_local_session_rejection_keeps_a_newer_sign_in(running_stack, delivery_order):
    """#16270: browser cookie processing must not erase the newer account."""
    import playwright.sync_api as playwright_sync

    persist = running_stack["persist"]
    with playwright_sync.sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()
        old_api = None
        try:
            # First synthetic identity: the real email-confirmation GET + POST.
            _email_confirm_sign_in(page)

            # The private D1 must hold this synthetic account, with no prior data.
            d1_files = d1_sqlite_files(persist)
            assert d1_files, "D1 state must land under this module's private --persist-to path"
            con = sqlite3.connect(max(d1_files, key=lambda p: p.stat().st_mtime))
            try:
                users = {row[0] for row in con.execute("SELECT DISTINCT user_id FROM sessions")}
            finally:
                con.close()
            assert "user-456" in users, "private D1 must hold this test's confirmed account"
            assert users <= {"user-456", "user-123"}, "private D1 must hold only synthetic accounts"

            first = _read_session(page)
            assert first["status"] == 200, f"first identity read failed: {first['status']}"
            assert first["body"]["user"]["id"] == "user-456"
            old_handle = _session_cookie_value(ctx)

            # Guarded explicit sign-out, then prove the cookie disappears BEFORE
            # any subsequent GET and the old handle is rejected server-side.
            logout_status = page.evaluate(
                """async () => (await fetch('/api/session', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    credentials: 'same-origin',
                })).status"""
            )
            assert logout_status == 200, f"guarded logout failed: {logout_status}"
            assert all(c["name"] != "__Host-session" for c in ctx.cookies()), (
                "explicit logout must remove the browser's HttpOnly session cookie"
            )

            old_api = pw.request.new_context(base_url=APP)
            old_response = old_api.get(
                "/api/session",
                headers={"Cookie": f"__Host-session={old_handle}"},
            )
            assert old_response.status == 401, "the revoked handle must still be rejected"

            if delivery_order == "early":
                # Neutral same-origin document with no scripts; then deliver the
                # old response before the replacement sign-in.
                page.goto(f"{APP}/api/session", wait_until="load", timeout=30_000)
                _deliver_old_response(page, old_response)

            # Second synthetic identity: the real OAuth flow.
            page.goto(f"{APP}/auth/start", wait_until="load", timeout=45_000)
            page.wait_for_url(
                lambda url: url.startswith(APP) and "/auth" not in url and "/welcome" not in url,
                timeout=45_000,
                wait_until="load",
            )
            second = _read_session(page)
            assert second["status"] == 200, f"replacement sign-in lost: {second['status']}"
            assert second["body"]["user"]["id"] == "user-123"

            page.goto(f"{APP}/api/session", wait_until="load", timeout=30_000)
            if delivery_order == "late":
                # Deliver the old 401 only AFTER the replacement sign-in.
                _deliver_old_response(page, old_response)

            after = _read_session(page)
            assert after["status"] == 200, (
                f"{delivery_order}: the delayed 401 erased the newer sign-in ({after['status']})"
            )
            assert after["body"]["user"]["id"] == "user-123", after.get("body")
            assert any(c["name"] == "__Host-session" for c in ctx.cookies())
        finally:
            if old_api is not None:
                old_api.dispose()
            ctx.close()
            browser.close()


def test_retained_invalid_cookie_keeps_signin_card_usable_and_fresh_login_replaces_it(
    running_stack,
):
    """#16270 R4: the sign-in card stays usable with a retained invalid handle."""
    import playwright.sync_api as playwright_sync

    with playwright_sync.sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()
        old_api = None
        try:
            _email_confirm_sign_in(page)
            first = _read_session(page)
            assert first["status"] == 200
            assert first["body"]["user"]["id"] == "user-456"
            old_handle = _session_cookie_value(ctx)

            # Revoke the row from a STANDALONE context so the browser keeps the
            # now-invalid cookie — the retained-invalid-handle state under test.
            old_api = pw.request.new_context(base_url=APP)
            revoked = old_api.post(
                "/api/session",
                headers={
                    "Cookie": f"__Host-session={old_handle}",
                    "Content-Type": "application/json",
                },
            )
            assert revoked.status == 200
            assert _session_cookie_value(ctx) == old_handle

            # Two visits to the sign-in card: the real /api/session probe must
            # reject the invalid handle, keep the cookie, and leave the email
            # form usable without redirecting to an old account or looping.
            for _visit in range(2):
                with page.expect_response(
                    lambda r: urlparse(r.url).path == "/api/session", timeout=15_000
                ) as probe:
                    page.goto(f"{APP}/auth", wait_until="load", timeout=45_000)
                assert probe.value.status == 401
                assert urlparse(page.url).path.startswith("/auth"), page.url
                assert _session_cookie_value(ctx) == old_handle
                page.click("#btn-email")
                page.wait_for_selector("#email-form", state="visible", timeout=5_000)
                assert page.locator("#email").is_enabled()
                page.click("#btn-email-cancel")

            # A fresh sign-in from the card replaces the retained invalid handle.
            page.click("#btn-github")
            page.wait_for_url(
                lambda url: url.startswith(APP) and "/auth" not in url and "/welcome" not in url,
                timeout=45_000,
                wait_until="load",
            )
            replacement = _read_session(page)
            assert replacement["status"] == 200
            assert replacement["body"]["user"]["id"] == "user-123"
            assert _session_cookie_value(ctx) != old_handle
        finally:
            if old_api is not None:
                old_api.dispose()
            ctx.close()
            browser.close()


def test_browser_cross_host_credential_gets_interstitial(running_stack):
    """Class-8 binding, observed in a real browser.

    A credential arriving on a host that never started the flow must NOT
    silently produce a session. This is the fixation vector.
    """
    import playwright.sync_api as playwright_sync  # hard dep: see the note above
    with playwright_sync.sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()
        # Direct callback with no flow cookie present at all.
        page.goto(f"{APP}/auth/callback?code=anything", wait_until="load", timeout=45_000)
        names = {c["name"] for c in ctx.cookies()}
        assert "__Host-session" not in names, (
            f"SECURITY: session minted without a matching flow cookie: {names}"
        )
        assert "interstitial=1" in page.url, page.url
        browser.close()
