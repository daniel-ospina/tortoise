"""Mobile-viewport Playwright tests for the blog mobile-to-desktop handoff CTA (#18057).

Deterministic and offline: the fixture page is rendered by the REAL SSR helpers
(`website/functions/blog/_lib.ts`: `htmlPage` + `handoffCtaHtml`) and the REAL
`website/blog/blog.js` is served through `page.route`, so the test grades the
actual CSS media query, DOM events, UTM sanitization and consent-gated event
contract without needing a Supabase-backed published post.

The fixture response carries a STRICT `script-src 'self'` CSP (no
`'unsafe-inline'`): any inline script or inline handler added to the CTA would
be refused by the browser and surface as a console CSP violation.

Run:  TORTOISE_TEST_CARVE_OUT=1 python -m pytest tests/e2e/test_blog_mobile_handoff.py -q
"""

from __future__ import annotations

import functools
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from playwright.sync_api import Browser, expect

REPO_ROOT = Path(__file__).resolve().parents[2]
BLOG_JS = (REPO_ROOT / "website" / "blog" / "blog.js").read_text(encoding="utf-8")
INCOMING_SEARCH = (
    "?utm_source=x&utm_medium=social&utm_campaign=launch&utm_content=a1&utm_term=memory&evil=1"
)
EXPECTED_UTMS = {
    "utm_source": "x",
    "utm_medium": "social",
    "utm_campaign": "launch",
    "utm_content": "a1",
    "utm_term": "memory",
}
STRICT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'none'; object-src 'none'; base-uri 'none'"
)
MOBILE_VIEWPORT = {"width": 390, "height": 844}
DESKTOP_VIEWPORT = {"width": 1280, "height": 800}

_NODE_SSR = r"""
import { handoffCtaHtml, htmlPage } from "./website/functions/blog/_lib.ts";
const search = process.env.HANDOFF_SEARCH || "";
const config = '<script id="blog-config" type="application/json">' +
  JSON.stringify({ slug: "handoff-test", url: "https://premiselabs.co/blog/handoff-test", title: "Handoff Test" }) +
  "</script>";
const html = htmlPage({
  head: config,
  body: handoffCtaHtml(search) + '<div style="height:2000px"></div>',
  extraHead: '<script src="/blog/blog.js" defer></script>',
});
process.stdout.write(html);
"""


@functools.lru_cache(maxsize=4)
def _render_fixture(search: str) -> str:
    result = subprocess.run(
        [
            "node",
            "--experimental-strip-types",
            "--input-type=module",
            "-e",
            _NODE_SSR,
        ],
        cwd=REPO_ROOT,
        env={**os.environ, "HANDOFF_SEARCH": search},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _init_script(*, consent: str = "granted", share: bool = True) -> str:
    return f"""
window.__consent = {json.dumps(consent)};
window.__events = [];
window.__shared = [];
window.__copied = [];
window.posthog = {{
  capture: function (event, props) {{
    window.__events.push({{ event: event, props: props }});
  }},
}};
window.consentState = function () {{ return window.__consent; }};
Object.defineProperty(navigator, "clipboard", {{
  configurable: true,
  value: {{
    writeText: function (text) {{
      window.__copied.push(text);
      return Promise.resolve();
    }},
  }},
}});
{"navigator.share = function (data) { window.__shared.push(data); return Promise.resolve(); };" if share else ""}
"""


def _open_page(browser: Browser, *, viewport: dict[str, int], consent: str = "granted", share: bool = True):
    context = browser.new_context(viewport=viewport)
    page = context.new_page()
    html = _render_fixture(INCOMING_SEARCH)
    requests: list[tuple[str, str]] = []
    console: list[str] = []
    page.on("request", lambda req: requests.append((req.method, req.url)))
    page.on("console", lambda msg: console.append(msg.text))

    def route_handler(route):
        url = route.request.url
        if url.startswith("https://premiselabs.co/blog/blog.js"):
            route.fulfill(status=200, content_type="application/javascript", body=BLOG_JS)
        elif url.startswith("https://premiselabs.co/blog/handoff-test"):
            route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=html,
                headers={"Content-Security-Policy": STRICT_CSP},
            )
        else:
            route.fulfill(status=404, content_type="text/plain", body="not found")

    page.route("**/*", route_handler)
    page.add_init_script(_init_script(consent=consent, share=share))
    page.goto("https://premiselabs.co/blog/handoff-test" + INCOMING_SEARCH, wait_until="load")
    return context, page, requests, console


def _handoff_url_params(url: str) -> dict[str, str | list[str]]:
    parts = urlsplit(url)
    assert parts.scheme == "https"
    assert parts.netloc == "premiselabs.co"
    assert parts.path == "/tortoise/docs"
    assert parts.fragment == "mcp"
    return parse_qs(parts.query)


def _assert_no_server_requests(requests: list[tuple[str, str]]) -> None:
    """Only same-origin GETs (plus the browser handing the URI to a mail app).

    A `mailto:` entry is the browser's client-side handoff to the reader's own
    mail client, not a network request; anything else must be a same-origin GET.
    """
    for method, url in requests:
        if url.startswith("mailto:"):
            assert method == "GET", f"mailto handoff must not POST: {method} {url}"
            continue
        assert method == "GET", f"handoff must not POST: {method} {url}"
        assert url.startswith("https://premiselabs.co/"), f"unexpected external request: {url}"
        assert "contact/submit" not in url and "smtp" not in url and "mailgun" not in url, url


def _decoded_mailto_body(href: str) -> str:
    assert href.startswith("mailto:?"), f"expected a recipient-less mailto URI, got {href!r}"
    params = parse_qs(href[len("mailto:?"):])
    assert "to" not in params, "handoff mailto must not fix a recipient (reader chooses self)"
    return unquote(params["body"][0])


@pytest.mark.parametrize(
    ("viewport", "visible"),
    [
        (MOBILE_VIEWPORT, True),
        (DESKTOP_VIEWPORT, False),
    ],
    ids=["mobile-390x844", "desktop-1280x800"],
)
def test_handoff_cta_is_mobile_only(browser: Browser, viewport: dict[str, int], visible: bool) -> None:
    context, page, requests, console = _open_page(browser, viewport=viewport, share=False)
    try:
        cta = page.locator(".handoff")
        if visible:
            expect(cta).to_be_visible()
            expect(cta.locator(".handoff-title")).to_have_text(
                "On your phone? Save the 2-min MCP setup for your laptop."
            )
            expect(page.locator('[data-handoff-action="copy"]')).to_be_visible()
            expect(page.locator('[data-handoff-action="mailto"]')).to_be_visible()
            # navigator.share is unavailable in this arm -> the native button stays hidden.
            expect(page.locator('[data-handoff-action="native_share"]')).to_be_hidden()
        else:
            # Desktop non-intrusion: CSS keeps the CTA out of the layout entirely.
            expect(cta).to_be_hidden()
        _assert_no_server_requests(requests)
        csp = [line for line in console if "Content Security Policy" in line or "Refused to" in line]
        assert csp == [], f"strict CSP violations: {csp!r}"
    finally:
        context.close()


def test_handoff_actions_carry_utms_and_track_when_consented(browser: Browser) -> None:
    context, page, requests, console = _open_page(browser, viewport=MOBILE_VIEWPORT, consent="granted", share=True)
    try:
        # 1-tap native share.
        share = page.locator('[data-handoff-action="native_share"]')
        expect(share).to_be_visible()
        share.click()
        shared = page.evaluate("window.__shared")
        assert len(shared) == 1, f"navigator.share is called once, got {shared!r}"
        params = _handoff_url_params(shared[0]["url"])
        for key, value in EXPECTED_UTMS.items():
            assert params.get(key) == [value], f"{key} must ride the shared handoff URL"
        assert params.get("ref") == ["mobile_handoff"]
        assert "evil" not in params, "unknown query params must not ride the handoff URL"

        # 1-tap copy.
        page.locator('[data-handoff-action="copy"]').click()
        copied = page.evaluate("window.__copied")
        assert copied == [shared[0]["url"]], "copy puts the same sanitized handoff URL on the clipboard"
        toasts = page.locator("body > div").all_text_contents()
        assert any("Link copied" in t for t in toasts), f"copy confirmation toast shown; got {toasts!r}"

        # 1-tap mailto self-send (user-initiated; no server send).
        mail = page.locator('[data-handoff-action="mailto"]')
        href = mail.get_attribute("href") or ""
        body = _decoded_mailto_body(href)
        assert "https://premiselabs.co/tortoise/docs?" in body
        assert "utm_source=x" in body and "utm_campaign=launch" in body
        assert "ref=mobile_handoff" in body
        assert "evil=1" not in body
        assert "\r\n" in body, "RFC 6068 line break (CRLF) separates the copy from the URL"
        assert "\\r\\n" not in body, "line break is real CRLF, not literal backslash escapes"
        mail.dispatch_event("click")

        events = page.evaluate("window.__events")
        handoff_events = [e for e in events if e["event"] == "mobile_handoff_click"]
        assert [(e["props"]["method"], e["props"]["post_slug"]) for e in handoff_events] == [
            ("native_share", "handoff-test"),
            ("copy", "handoff-test"),
            ("mailto", "handoff-test"),
        ], f"consent-gated mobile_handoff_click sequence wrong: {events!r}"

        # Zero server-side outbound email: only GETs to the same-origin fixture.
        _assert_no_server_requests(requests)
        csp = [line for line in console if "Content Security Policy" in line or "Refused to" in line]
        assert csp == [], f"strict CSP violations: {csp!r}"
    finally:
        context.close()


def test_handoff_events_are_consent_gated_and_mailto_works_without_consent(browser: Browser) -> None:
    context, page, requests, _ = _open_page(browser, viewport=MOBILE_VIEWPORT, consent="denied", share=True)
    try:
        page.locator('[data-handoff-action="native_share"]').click()
        page.locator('[data-handoff-action="copy"]').click()
        page.locator('[data-handoff-action="mailto"]').dispatch_event("click")
        page.wait_for_timeout(50)

        assert page.evaluate("window.__events") == [], "no handoff event may fire before consent"
        copied = page.evaluate("window.__copied")
        assert len(copied) == 1 and "ref=mobile_handoff" in copied[0], "copy still works without consent"
        mail_href = page.locator('[data-handoff-action="mailto"]').get_attribute("href") or ""
        assert _decoded_mailto_body(mail_href).find("ref=mobile_handoff") >= 0
        _assert_no_server_requests(requests)
    finally:
        context.close()


def test_handoff_markup_has_no_inline_scripts_or_handlers(browser: Browser) -> None:
    context, page, _, console = _open_page(browser, viewport=MOBILE_VIEWPORT, share=True)
    try:
        assert page.evaluate("document.querySelectorAll('.handoff script').length") == 0
        assert page.evaluate("document.querySelectorAll('.handoff [onclick], .handoff [onload], .handoff [onerror]').length") == 0
        assert page.evaluate("document.querySelector('.handoff').getAttribute('data-handoff')") is not None
        csp = [line for line in console if "Content Security Policy" in line or "Refused to" in line]
        assert csp == [], f"strict script-src 'self' CSP must not be violated: {csp!r}"
    finally:
        context.close()
