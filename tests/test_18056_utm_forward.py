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
import string
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "website" / "assets" / "utm-forward.js"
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


def _code(text: str) -> str:
    """Source with its comments dropped, so a guard reads executable code."""
    text = re.sub(r"/\*[\s\S]*?\*/", "", text)
    return re.sub(r"^\s*//.*$", "", text, flags=re.M)


# ── Shared parity matrix (one value set, every twin) ────────────────────────
# The forwarder is one of four twins: `website/assets/utm-forward.js`,
# `website/apps/dashboard/functions/_shared/auth/utm.ts`, the signup page's
# inline sanitizer and `tortoise/acquisition.py`. The guard feeds ONE value
# matrix through each twin and compares their OUTPUTS — a source-spelling
# check (a literal `UTM_VALUE_MAX = 256`, a literal regex, an array written
# with single quotes) reds on an IMPROVED implementation with identical
# behavior, and cannot see a divergence that keeps the literal (e.g. validating
# before the bound instead of after).
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
UTM_VALUE_MAX = 256
UTM_VALUE_RE = re.compile(r"^[A-Za-z0-9._~+\-:=% ]+$")

# ECMAScript's WhiteSpace + LineTerminator set — what `String.prototype.trim()`
# strips in the three browser twins (measured in node). Python's `str.strip()`
# strips a DIFFERENT set (it adds \x1c-\x1f and \x85, and misses \ufeff), so the
# server twin uses this same explicit set and the matrix below pins the edges.
JS_TRIM_CHARS = (
    "\t\n\x0b\x0c\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_PYTHON_ONLY_STRIP = ("\x1c", "\x1d", "\x1e", "\x1f", "\x85")

# Every character the vocabulary REJECTS across printable ASCII, C0 controls,
# DEL, NEL and BOM, one case each (value `a<ch>b`): the matrix derives them
# instead of hand-listing a few, so widening a twin's class to accept one of
# these characters diverges loudly.
_ALLOWED_VALUE_CHARS = frozenset(string.ascii_letters + string.digits + "._~+-:=% ")
_REJECTED_VALUE_CHARS = tuple(
    ch
    for ch in sorted(
        set(string.printable) | {chr(c) for c in range(0x20)} | {"\x7f", "\x85", "\ufeff"}
    )
    if ch not in _ALLOWED_VALUE_CHARS
)

# Candidate non-allowlisted keys (analytics params plus the `ref` placement
# marker): a twin that adds any of these to its allowlist must redden the
# parity guard, not only the forwarder's own unit suite.
EXTRA_ANALYTICS_KEYS = (
    "gclid", "fbclid", "msclkid", "gbraid", "wbraid", "utm_id", "utm_ref",
    "ref", "mc_cid", "mc_eid", "twclid", "yclid", "s_kwcid", "igshid",
    "_hsenc", "li_fat_id",
)

NAMED_PARITY_CASES: tuple[tuple[str, dict[str, str]], ...] = (
    (
        "all five accepted",
        {
            "utm_source": "newsletter",
            "utm_medium": "cpc",
            "utm_campaign": "paid_harness_exp1",
            "utm_content": "ptr_x_paid_1b_copy",
            "utm_term": "memory tool",
        },
    ),
    ("padded value is trimmed", {"utm_source": "  newsletter  "}),
    ("vocabulary punctuation", {"utm_campaign": "a.b_c~d+e-f:g=h%20i j"}),
    ("over the 256-char bound", {"utm_content": "a" * 300}),
    ("empty value", {"utm_content": ""}),
    ("whitespace-only value", {"utm_term": "   "}),
    # Bound-then-validate, not validate-then-bound: the canonical order trims,
    # slices to the bound and then validates, so the invalid tail is cut away
    # and the prefix survives. A twin that validates FIRST drops the value.
    ("invalid tail past the bound", {"utm_source": "a" * 256 + "<script>"}),
    ("unknown key", {"utm_bad": "drop", "utm_source": "newsletter"}),
    (
        "unknown candidate keys are dropped",
        {key: "probe" for key in EXTRA_ANALYTICS_KEYS} | {"utm_source": "newsletter"},
    ),
)

PARITY_CASES: tuple[tuple[str, dict[str, str]], ...] = (
    *NAMED_PARITY_CASES,
    # One LEADING whitespace character per case: every character the three
    # browser twins trim, plus the four Python-only separators and NEL, so a
    # trim set that drifts in either direction diverges on its own case.
    *(
        (f"leading trim char {ch!r}", {"utm_source": f"{ch}abc"})
        for ch in sorted(set(JS_TRIM_CHARS) | set(_PYTHON_ONLY_STRIP) | {"\ufeff"})
    ),
    # ONE out-of-vocabulary character per case, in the INTERIOR of the value:
    # `bad<script>` is still dropped by a twin that starts accepting `<` alone
    # (the co-occurring `>` trips it), so a multi-character bucket cannot
    # isolate a widened character.
    *(
        (f"reject interior {ch!r}", {"utm_term": f"a{ch}b"})
        for ch in _REJECTED_VALUE_CHARS
    ),
)


def _canonical_utm(raw: dict[str, str]) -> dict[str, str]:
    """The allowlist/trim/bound/vocabulary rule every twin must agree on."""
    out: dict[str, str] = {}
    for key in UTM_KEYS:
        value = raw.get(key)
        if value is None:
            continue
        value = value.strip(JS_TRIM_CHARS)
        if not value:
            continue
        value = value[:UTM_VALUE_MAX]
        if not UTM_VALUE_RE.fullmatch(value):
            continue
        out[key] = value
    return out


_FORWARDER_NODE_DRIVER = """
import fs from "node:fs";
import vm from "node:vm";
const SOURCE = fs.readFileSync("website/assets/utm-forward.js", "utf8");
const location = new URL("https://premiselabs.co/x");
const window = { location: { href: location.href, search: location.search, origin: location.origin } };
const document = { readyState: "complete", addEventListener() {}, querySelectorAll() { return []; } };
const sandbox = { window, document, URL, URLSearchParams };
sandbox.globalThis = sandbox;
vm.runInNewContext(SOURCE, sandbox, { filename: "utm-forward.js" });
const api = window.TortoiseUtmForward;
const cases = JSON.parse(process.argv[1]);
const out = {};
for (const [name, search] of cases) out[name] = { ...api.sanitizeUtm(search) };
console.log(JSON.stringify(out));
"""

_UTM_TS_NODE_DRIVER = """
const { sanitizeUtm } = await import(
  "./website/apps/dashboard/functions/_shared/auth/utm.ts"
);
const cases = JSON.parse(process.argv[1]);
const out = {};
for (const [name, search] of cases) out[name] = { ...sanitizeUtm(new URLSearchParams(search)) };
console.log(JSON.stringify(out));
"""


def _run_node_utm_driver(driver: str, cases: list[list[str]]) -> dict[str, dict]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute the UTM sanitizer twins")
    flags = (
        ["--experimental-strip-types", "--input-type=module"]
        if driver is _UTM_TS_NODE_DRIVER
        else ["--input-type=module"]
    )
    proc = subprocess.run(
        [node, *flags, "-e", driver, json.dumps(cases)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


# The forwarder is matched as a live <script> ELEMENT, not a raw-text regex:
# a reordered attribute, different quoting/whitespace, a cache-buster or the
# same-origin absolute spelling all follow the same load, while `async`,
# `nomodule`, a non-JavaScript `type`, a commented-out tag, a `<template>` /
# `<noscript>` subtree, an inline `<script>` body and `data-src=` (a tag a
# browser never loads) are all inert and must not satisfy the guard.
_FORWARDER_SRC_RE = re.compile(
    r"^(?:https://premiselabs\.co)?/assets/utm-forward\.js(?:[?#].*)?$",
    re.IGNORECASE,
)

# A browser only runs a classic script whose `type` is absent, empty, or a
# JavaScript MIME type; any other type (e.g. `application/json`) turns the tag
# into an inert data block, so the tag is present while the forwarder never
# executes.
_JS_SCRIPT_TYPES = frozenset(
    {
        "",
        "module",
        "text/javascript",
        "application/javascript",
        "text/ecmascript",
        "application/ecmascript",
    }
)


class _LiveScriptCollector(HTMLParser):
    """Collect <script> start tags a browser with scripting enabled can run.

    HTMLParser already skips comments and treats <script>/<style> bodies as
    CDATA (so `src=` text or tag-shaped text inside them is not an element);
    this collector additionally drops tags inside <template> / <noscript>,
    which never execute.
    """

    _INERT = frozenset({"template", "noscript"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[dict[str, str | None]] = []
        self._inert_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name in self._INERT:
            self._inert_depth += 1
        elif name == "script" and self._inert_depth == 0:
            self.tags.append({key.lower(): value for key, value in attrs})

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._INERT and self._inert_depth > 0:
            self._inert_depth -= 1


def _forwarder_scripts(html: str) -> list[dict[str, str | None]]:
    collector = _LiveScriptCollector()
    collector.feed(html)
    collector.close()
    return [
        attrs
        for attrs in collector.tags
        if _FORWARDER_SRC_RE.match((attrs.get("src") or "").strip())
    ]


def _assert_loads_forwarder(html: str, where: str) -> None:
    tags = _forwarder_scripts(html)
    assert tags, f"{where} never loads the UTM forwarder (/assets/utm-forward.js)"
    for attrs in tags:
        script_type = (
            (attrs.get("type") or "").strip().lower().split(";", 1)[0].strip()
        )
        assert script_type in _JS_SCRIPT_TYPES, (
            f"{where} loads the UTM forwarder as a non-executable script type "
            f"(type={attrs.get('type')!r})"
        )
        assert "nomodule" not in attrs, (
            f"{where} loads the UTM forwarder with nomodule; modern browsers skip it"
        )
        assert "async" not in attrs, (
            f"{where} loads the UTM forwarder async; the decoration must be in "
            f"place before a navigation can read the link"
        )


class TestUtmForwardStatic:
    def test_sanitizers_agree_across_the_twins(self):
        from tortoise.acquisition import normalize_utm

        queries = [[name, "?" + urlencode(raw)] for name, raw in PARITY_CASES]
        expected = {name: _canonical_utm(raw) for name, raw in PARITY_CASES}
        got = {
            "tortoise/acquisition.py": {
                name: normalize_utm(dict(raw)) for name, raw in PARITY_CASES
            },
            "website/assets/utm-forward.js": _run_node_utm_driver(
                _FORWARDER_NODE_DRIVER, queries
            ),
            "website/apps/dashboard/functions/_shared/auth/utm.ts": _run_node_utm_driver(
                _UTM_TS_NODE_DRIVER, queries
            ),
        }
        for name, result in sorted(got.items()):
            assert result == expected, (
                f"{name} diverged from the shared allowlist/bounds/vocabulary: "
                f"{[(k, result.get(k), expected.get(k)) for k in expected if result.get(k) != expected.get(k)]}"
            )

    def test_signup_page_sanitizer_matches_the_shared_matrix(self):
        chrome, api = _browser_available()
        if not chrome:
            pytest.skip("requires Chromium to run the signup page's inline sanitizer")
        html = SIGNUP_HTML.read_text(encoding="utf-8")
        expected = {name: _canonical_utm(raw) for name, raw in PARITY_CASES}
        with api.sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=chrome)
            try:
                context = browser.new_context()
                page = context.new_page()

                def handler(route):
                    if "signup.html" in route.request.url:
                        route.fulfill(
                            status=200,
                            content_type="text/html; charset=utf-8",
                            body=html,
                        )
                    else:
                        route.fulfill(status=204, body="")

                context.route("**/*", handler)
                page.goto(
                    "https://app.premiselabs.co/signup.html",
                    wait_until="domcontentloaded",
                )
                got = {}
                for name, raw in PARITY_CASES:
                    search = "?" + urlencode(raw)
                    got[name] = page.evaluate(
                        """(s) => {
                            history.replaceState(null, "", "/signup.html" + s);
                            return window.readUtmParams();
                        }""",
                        search,
                    )
            finally:
                browser.close()
        assert got == expected, (
            f"signup.html diverged from the shared allowlist/bounds/vocabulary: "
            f"{[(k, got.get(k), expected.get(k)) for k in expected if got.get(k) != expected.get(k)]}"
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
            _assert_loads_forwarder(page.read_text(encoding="utf-8"), page.name)

    def test_inert_or_async_forwarder_tag_is_rejected(self):
        for good in (
            '<script src="/assets/utm-forward.js" defer></script>',
            '<script defer src="https://premiselabs.co/assets/utm-forward.js?v=1"></script>',
        ):
            _assert_loads_forwarder(good, "fixture")
        for bad in (
            '<script type="application/json" src="/assets/utm-forward.js" defer></script>',
            '<script src="/assets/utm-forward.js" async defer></script>',
            '<script nomodule src="/assets/utm-forward.js" defer></script>',
            '<script data-src="/assets/utm-forward.js" defer></script>',
            '<script data-note=\'src="/assets/utm-forward.js"\'></script>',
            '<template><script src="/assets/utm-forward.js" defer></script></template>',
            '<noscript><script src="/assets/utm-forward.js" defer></script></noscript>',
            '<script>var t = \'<script src="/assets/utm-forward.js"></script>\';</script>',
            # Commented-out tags are not executed — including an unterminated
            # opener, which swallows the rest of the document.
            '<!-- <script src="/assets/utm-forward.js" defer></script> -->',
            '<!-- <script src="/assets/utm-forward.js" defer></script>',
        ):
            with pytest.raises(AssertionError):
                _assert_loads_forwarder(bad, "fixture")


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
    _assert_loads_forwarder(html, "the blog SSR article head")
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
        # A CTA that already carries hardcoded utm_* is left byte-identical on
        # an organic landing (#13645 campaign tags, and the pre-content-migration
        # blog CTA): the forwarder must not strip or rewrite authored params.
        assert LEGACY_CTA in state["hrefs"], (
            "an organic landing must leave a hardcoded-utm CTA untouched: "
            f"{state['hrefs']!r}"
        )
        assert state["cookie"] == ""
        assert state["local"] == 0
        assert state["session"] == 0
