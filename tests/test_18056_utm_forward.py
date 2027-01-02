"""#18056 — cookie-less, consent-safe UTM forwarding to the auth surface.

`premiselabs.co` -> `app.premiselabs.co/auth` is a cross-subdomain navigation
under `Referrer-Policy: no-referrer` (#736 / #17704), so incoming acquisition
UTMs are lost unless the outbound link carries them. `website/assets/utm-forward.js`
copies the five allowlisted keys (#17903's vocabulary) from the landing URL onto
outbound `/auth` links, incoming winning over hardcoded CTA `utm_*`, while
non-UTM placement markers (`ref=`) pass through untouched.

Three layers here:
  * static — allowlist/bounds parity with the server/browser twins, the script
    is loaded on every page that links to `/auth`, and it uses no cookie,
    storage or network API;
  * unit — `tests/js/utm_forward.test.mjs` run under `node --test`;
  * e2e — the real blog SSR output in Chromium (Playwright, route-intercepted,
    no network): paid preservation, organic non-contamination, zero storage.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "website" / "assets" / "utm-forward.js"
UTM_TS = REPO_ROOT / "website" / "apps" / "dashboard" / "functions" / "_shared" / "auth" / "utm.ts"
SIGNUP_HTML = REPO_ROOT / "website" / "apps" / "dashboard" / "public" / "signup.html"

# The four pages known to link to /auth today. They are the FLOOR of the
# population, not the population: `_auth_linking_pages()` derives the real set
# from the markup so a new marketing page that links to `/auth` cannot ship
# without the forwarder and still pass this guard.
UTM_SURFACE_PAGES = (
    REPO_ROOT / "website" / "product.html",
    REPO_ROOT / "website" / "tortoise-for-product-teams.html",
    REPO_ROOT / "website" / "self-hosted.html",
    REPO_ROOT / "website" / "docs.html",
)

AUTH_LINK_RE = re.compile(
    r"""href=["'](?:https://app\.premiselabs\.co)?/auth(?:["'?#/])"""
)


def _auth_linking_pages() -> list[Path]:
    """Every static page under `website/` that links to the auth surface."""
    return [
        page
        for page in sorted((REPO_ROOT / "website").glob("*.html"))
        if AUTH_LINK_RE.search(page.read_text(encoding="utf-8"))
    ]

PAID_QUERY = (
    "utm_source=x&utm_medium=cpc&utm_campaign=paid_harness_exp1"
    "&utm_content=ptr_x_paid_1b_copy&utm_term=memory"
)

# The legacy CTA deliberately carries a campaign value DISTINCT from the paid
# landing's (`blog_cta_legacy` vs `paid_harness_exp1`): identical values would
# let a forwarder that skipped `utm_campaign` pass, because the hardcoded value
# would already equal the expected one.
LEGACY_CTA = (
    "https://app.premiselabs.co/auth?utm_source=blog&utm_medium=article"
    "&utm_campaign=blog_cta_legacy&utm_content=ptr_blog_cta_bottom"
    "&ref=ptr_blog_cta_bottom"
)
ORGANIC_CTA = "https://app.premiselabs.co/auth?ref=ptr_blog_cta_top"


def _utm_keys(text: str, anchor: str) -> list[str]:
    start = text.index(anchor)
    body = text[start: text.index("]", start)]
    return re.findall(r'"(utm_[a-z]+)"', body)


def _code(text: str) -> str:
    """Source with its comments dropped, so a guard reads executable code."""
    text = re.sub(r"/\*[\s\S]*?\*/", "", text)
    return re.sub(r"^\s*//.*$", "", text, flags=re.M)


# The exact value-vocabulary regex each twin must carry, in executable code.
# A character-class SUBSTRING check passed on the commented-out mention in
# `utm-forward.js` and still passed when the class was widened (measured), so
# the guard asserts the whole literal per file: the forwarder spells it as a
# reject-set (no `$` anchor in a same-origin product-page script — the
# price-fragment gate reads `$` as an assembled price), the server and signup
# twins as an anchored accept-set.
VALUE_VOCAB_REGEX = {
    "utm-forward.js": "var UTM_VALUE_BAD_RE = /[^A-Za-z0-9._~+\\-:=% ]/;",
    "utm.ts": "const UTM_VALUE_RE = /^[A-Za-z0-9._~+\\-:=% ]+$/;",
    "signup.html": "var UTM_VALUE_RE = /^[A-Za-z0-9._~+\\-:=% ]+$/;",
}

class TestUtmForwardStatic:
    def test_allowlist_and_bounds_match_the_server_and_signup_twins(self):
        js = SCRIPT.read_text(encoding="utf-8")
        ts = UTM_TS.read_text(encoding="utf-8")
        signup = SIGNUP_HTML.read_text(encoding="utf-8")
        expected = [
            "utm_source",
            "utm_medium",
            "utm_campaign",
            "utm_content",
            "utm_term",
        ]
        assert _utm_keys(js, "var UTM_KEYS = [") == expected
        assert _utm_keys(ts, "export const UTM_KEYS = [") == expected
        assert _utm_keys(signup, "var UTM_KEYS = [") == expected
        for name, text in (("utm-forward.js", js), ("utm.ts", ts), ("signup.html", signup)):
            code = _code(text)
            assert "UTM_VALUE_MAX = 256" in code, f"{name} lost the 256-char bound"
            assert VALUE_VOCAB_REGEX[name] in code, (
                f"{name} lost or drifted from the shared value vocabulary "
                f"(expected `{VALUE_VOCAB_REGEX[name]}`)"
            )

    def test_forwarder_is_cookie_storage_and_network_free(self):
        code = _code(SCRIPT.read_text(encoding="utf-8"))
        for forbidden in (
            "document.cookie",
            "localStorage",
            "sessionStorage",
            "indexedDB",
            "fetch(",
            "XMLHttpRequest",
            "sendBeacon",
        ):
            assert forbidden not in code, (
                f"utm-forward.js uses {forbidden}; #528/#736/#17704 forbid cookies "
                "and browser storage before consent"
            )

    def test_every_auth_linking_page_loads_the_forwarder(self):
        assert SCRIPT.is_file(), "website/assets/utm-forward.js is missing"
        pages = _auth_linking_pages()
        assert set(UTM_SURFACE_PAGES) <= set(pages), (
            "the derived page set lost one of the four known auth-linking "
            f"pages: {sorted(p.name for p in pages)}"
        )
        for page in pages:
            html = page.read_text(encoding="utf-8")
            assert '<script src="/assets/utm-forward.js" defer></script>' in html, (
                f"{page.name} links to the auth surface but never loads the "
                "UTM forwarder"
            )


class TestUtmForwardScript:
    def test_node_unit_suite_passes(self, tmp_path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node is required to execute the forwarder unit suite")
        proc = subprocess.run(
            [node, "--test", "tests/js/utm_forward.test.mjs"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr


# ── Blog SSR fixture (real renderer, stubbed Supabase) ──────────────────────


def _render_blog_article() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node with TypeScript stripping is required to render the blog")
    body = (
        "Intro paragraph.\n\n"
        f"[Legacy paid CTA]({LEGACY_CTA})\n\n"
        f"[Organic CTA]({ORGANIC_CTA})\n"
    )
    post = {
        "id": "1",
        "slug": "utm-test",
        "title": "UTM forwarding fixture",
        "body": body,
        "tags": [],
        "cover_image_url": None,
        "published_at": "2026-01-01T00:00:00Z",
    }
    script = f"""
import {{ onRequestGet }} from "./website/functions/blog/[[path]].ts";
const post = {json.dumps(post)};
globalThis.fetch = async () => Response.json([post]);
const response = await onRequestGet({{
  request: new Request("https://premiselabs.co/blog/utm-test"),
  env: {{
    SUPABASE_URL: "https://project.supabase.co",
    ASSETS: {{ fetch: async () => new Response("", {{ status: 404 }}) }},
  }},
  params: {{ path: ["utm-test"] }},
  waitUntil() {{}},
}});
if (!response.ok) throw new Error(`Article status: ${{response.status}}`);
console.log(await response.text());
"""
    return subprocess.check_output(
        [node, "--experimental-strip-types", "--input-type=module", "-e", script],
        cwd=REPO_ROOT,
        text=True,
        timeout=120,
    )


def test_blog_ssr_loads_the_forwarder():
    html = _render_blog_article()
    assert '<script src="/assets/utm-forward.js" defer></script>' in html
    assert LEGACY_CTA.replace("&", "&amp;") in html or LEGACY_CTA in html
    assert ORGANIC_CTA.replace("&", "&amp;") in html or ORGANIC_CTA in html


# ── Browser e2e (Playwright, everything route-intercepted) ───────────────────


def _browser_available() -> tuple[str | None, object | None]:
    chrome = shutil.which("chromium") or shutil.which("google-chrome")
    if not chrome or not shutil.which("node"):
        return None, None
    api = pytest.importorskip("playwright.sync_api")
    return chrome, api


class TestUtmForwardE2E:
    def _run(self, *, landing: str, cta_text: str) -> tuple[str, dict]:
        chrome, api = _browser_available()
        if not chrome:
            pytest.skip("requires Chromium and Node")
        html = _render_blog_article()
        script = SCRIPT.read_text(encoding="utf-8")
        with api.sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=chrome)
            try:
                context = browser.new_context()
                page = context.new_page()

                def handler(route):
                    url = route.request.url
                    if url.startswith("https://premiselabs.co/assets/utm-forward.js"):
                        route.fulfill(status=200, content_type="application/javascript", body=script)
                    elif url.startswith("https://premiselabs.co/blog/utm-test"):
                        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
                    elif url.startswith("https://app.premiselabs.co/auth"):
                        route.fulfill(status=200, content_type="text/html", body="<h1>auth</h1>")
                    else:
                        route.fulfill(status=204, body="")

                context.route("**/*", handler)
                page.goto("https://premiselabs.co/blog/utm-test" + landing, wait_until="load")
                state = page.evaluate(
                    """() => ({
                        cookie: document.cookie,
                        local: window.localStorage.length,
                        session: window.sessionStorage.length,
                        hrefs: Array.from(document.querySelectorAll('a[href]'))
                            .map(a => a.getAttribute('href')),
                    })"""
                )
                # Markdown external links render with target="_blank", so the
                # auth surface opens in a new tab; capture that tab's URL.
                with context.expect_page(timeout=10_000) as popup_info:
                    page.get_by_role("link", name=cta_text).click()
                popup = popup_info.value
                popup.wait_for_load_state("load")
                popup_url = popup.url
                popup.close()
                return popup_url, state
            finally:
                browser.close()

    def test_paid_visitor_utms_win_over_hardcoded_cta_utm(self):
        url, state = self._run(landing=f"?{PAID_QUERY}", cta_text="Legacy paid CTA")
        parsed = urlparse(url)
        assert parsed.scheme + "://" + parsed.netloc + parsed.path == "https://app.premiselabs.co/auth"
        query = parse_qs(parsed.query)
        assert query["utm_source"] == ["x"]
        assert query["utm_medium"] == ["cpc"]
        assert query["utm_campaign"] == ["paid_harness_exp1"]
        assert query["utm_content"] == ["ptr_x_paid_1b_copy"], (
            "the creative cell was overwritten by the hardcoded CTA utm_content"
        )
        assert query["utm_term"] == ["memory"]
        assert query["ref"] == ["ptr_blog_cta_bottom"], "the non-UTM ref marker must survive"
        # Zero cookies/storage before consent (#528 / #736 / #17704).
        assert state["cookie"] == ""
        assert state["local"] == 0
        assert state["session"] == 0

    def test_organic_visitor_is_not_contaminated(self):
        url, state = self._run(landing="", cta_text="Organic CTA")
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        assert query == {"ref": ["ptr_blog_cta_top"]}, (
            f"an organic visitor's auth URL must carry only the CTA placement marker, got {query}"
        )
        # The page's other auth links (the nav login) stay untouched too.
        app_auth = [h for h in state["hrefs"] if h and "app.premiselabs.co/auth" in h]
        assert any(h == "https://app.premiselabs.co/auth" for h in app_auth), (
            f"nav login link changed on an organic landing: {app_auth!r}"
        )
        assert state["cookie"] == ""
        assert state["local"] == 0
        assert state["session"] == 0
