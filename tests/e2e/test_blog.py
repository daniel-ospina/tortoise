"""Blog E2E suite (#1800) — Tortoise blog + CMS verification gate.

Covers the epic's high-level E2E scenarios that are verifiable against a
deployed surface:

  E2E-1  /blog + /blog/<slug> server-rendered (200, content present, SEO head)
  E2E-7  host isolation — the blog is served on its CANONICAL origin
         (premiselabs.co) and the product host 301s /blog* to it in one hop;
         /blogpost /blog-extra NOT redirected
  E2E-11 /blog/feed.xml + /blog/sitemap.xml valid XML (published-only)
  E2E-12 /admin/* → 302 /auth?next=<path> (no session; no content leaked;
         #3080 return-to so login comes BACK to the console). Asserted on the
         APP origin — the console's home since #4171 (#4409); the marketing
         host's own `302 → app.*/admin` hand-off is asserted separately.
         ⛔ The DOCUMENT paths only: an ASSET under `/admin/assets/` is
         deliberately refused with 401, never redirected (#3955) — see
         `test_admin_gate_return_to_is_scoped_to_admin`.
  E2E-8  agent API rejects bad actors (401 no/invalid key; no anonymous write)
  E2E-14 sanitized SSR (no <script> in rendered post bodies)
  robots.txt lists the blog sitemap

Harness contract (follows test_legal_pages.py):
  - RUN_BLOG_E2E=1 REQUIRED — first statement is a runtime module skip; bare
    collection never errors.
  - BASE_URL / TORTISE_HOST / APP_HOST env (BASE_URL and TORTISE_HOST default
    to http://127.0.0.1:8788; APP_HOST defaults to https://app.premiselabs.co,
    so a LOCAL run MUST pass it — otherwise the ALLOW_PROD guard skips the module
    rather than letting it call production).

Run locally against a `wrangler pages dev` preview of the MARKETING project:
  RUN_BLOG_E2E=1 BASE_URL=http://127.0.0.1:8788 \
    TORTISE_HOST=http://127.0.0.1:8788 APP_HOST=http://127.0.0.1:8788 \
    pytest tests/e2e/test_blog.py -v

  That covers the blog legs only. The two ADMIN-GATE probes assert on the origin
  that SERVES the gate; the marketing preview does not (its `/admin` branch
  redirects to the hardcoded `APP_ORIGIN`), so they self-skip when APP_HOST and
  TORTISE_HOST are the same server. To exercise the gate, run the dashboard
  harness instead: `tests/e2e/auth/test_admin_app_origin.py`.

Post-deploy (CI / manual):
  RUN_BLOG_E2E=1 BASE_URL=https://premiselabs.co \
    TORTISE_HOST=https://tortoise.premiselabs.co \
    APP_HOST=https://app.premiselabs.co pytest tests/e2e/test_blog.py -v

Write-path tests (#4220): the two tests that CREATE rows are marked
``blog_write`` and are NOT run by the deploy job — a deploy must not mutate
production content. They run on demand against a chosen target:
  RUN_BLOG_E2E=1 ALLOW_PROD=1 BASE_URL=https://premiselabs.co \
    TORTISE_HOST=https://tortoise.premiselabs.co BLOG_E2E_AGENT_KEY=... \
    pytest tests/e2e/test_blog.py -v -m blog_write
Also available as the `Blog write E2E (manual)` workflow (workflow_dispatch).
Both write tests DELETE the row they created (agent API DELETE, in a
``finally:``) and assert it is gone — see #4220.
"""

from __future__ import annotations

import contextlib
import os
import re
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urljoin, urlparse

import pytest
import requests

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("RUN_BLOG_E2E") != "1",
        reason="RUN_BLOG_E2E=1 required (blog e2e suite)",
    ),
    # #4387: this suite is live-by-design when opt-in (production assertions
    # require ALLOW_PROD=1), so the suite egress guard must delegate to the
    # real network for it rather than block its `requests` calls.
    pytest.mark.integration,
]

# Harness contract (test_legal_pages.py convention): no production assertions
# pre-merge — ALLOW_PROD=1 is required to point at https:// URLs. APP is in this
# guard because it is the only origin whose DEFAULT is an https production URL:
# a local run that passes only BASE_URL/TORTISE_HOST would otherwise keep its
# default and make live calls to app.premiselabs.co.
COMPANY = os.environ.get("BASE_URL", "http://127.0.0.1:8788").rstrip("/")
TORTISE = os.environ.get("TORTISE_HOST", "http://127.0.0.1:8788").rstrip("/")
# The BFF/session origin (#4054/#4171). The admin console is SERVED here — the
# marketing origin only redirects to it — so any assertion about the gate's
# behaviour belongs on this origin. Local runs point every host at one wrangler
# server (APP_HOST=http://127.0.0.1:8788), in which case the host split does not
# exist and the cross-host leg is skipped (see `_SEPARATE_HOSTS`).
APP = os.environ.get("APP_HOST", "https://app.premiselabs.co").rstrip("/")

# ⛔ RE-DERIVED EXPLICITLY (#11765). This used to read `APP != TORTISE`, which was
# a trap: TORTISE is being retired as the blog's origin, so any lane that repointed
# it (or that pointed BASE_URL at it) would silently change whether the three
# ADMIN-GATE probes below run or skip — a gate changing its own population without
# anyone touching it. The property those probes actually need is "APP is a DIFFERENT
# server from the ones this suite drives", because a local run points every host at
# one wrangler server, whose `/admin` branch redirects to the hardcoded APP_ORIGIN
# and therefore does NOT serve the gate. Expressed against BOTH other origins, that
# stays true no matter which host this epic decides to serve the blog from.
_SEPARATE_HOSTS = APP not in (COMPANY, TORTISE)

# The blog's own cross-host property, kept separate on purpose: it asks whether the
# CANONICAL origin and the retired one are different servers, which is what makes the
# 301 leg assertable at all. A local run points both at 127.0.0.1:8788, where the same
# URL cannot be both 200 and a 301, so that leg self-skips.
_BLOG_HOSTS_DIFFER = COMPANY != TORTISE

# ⛔ THE TWO ORIGINS THIS SUITE GRADES robots.txt's SITEMAP HOST AGAINST (#11976 review).
# A run pointed at one of these fetches the sitemap URL robots.txt names AS WRITTEN.
# Any other target — a local wrangler server, a Pages preview, a staging host — grades
# its own PATH instead: robots.txt names an ABSOLUTE production URL, so fetching it as
# written from a target that does not serve it reads and asserts on the DEPLOYED
# document, which is a false green plus an unintended production read.
#
#    premiselabs.co            serves the blog (robots.txt names THIS host's index)
#    tortoise.premiselabs.co   the retired origin; 301s /blog* to the company origin
#                              (`_middleware.ts:567-574`, `_lib.ts:63-68`). The as-written
#                              arm FOLLOWS that hop rather than grading it (see the note on
#                              the probe below); the hop's direction is asserted in
#                              `test_host_isolation_blog`.
#
# Nothing else belongs here: since #11766 robots.txt names only the marketing host's
# sitemap index, and `app.premiselabs.co` advertises its own sitemap from its own project's
# file. Keying the mode on
# `ALLOW_PROD` or on the scheme was wrong twice over — that flag says "https targets
# are permitted", not "this target is production", and a preview is https too.
# Membership is tested against `.hostname` (lower-case, port-stripped), not `.netloc`.
# Keep in step with #11766's repoint.
_PRODUCTION_ORIGIN_HOSTS = frozenset({"premiselabs.co", "tortoise.premiselabs.co"})


def _as_written_or_rebased(url: str) -> str:
    """`url` fetched AS WRITTEN against a production origin, rebased onto `COMPANY` otherwise.

    robots.txt (and a sitemap index inside it) names ABSOLUTE production URLs, so a run
    against a local wrangler server, a Pages preview or a staging host cannot answer them:
    fetching them verbatim read and asserted on the DEPLOYED document, which is a false green
    plus an unintended production read (see `_PRODUCTION_ORIGIN_HOSTS`). Against a production
    origin the URL is fetched as written — the only arm where the URL the file names is the
    URL actually REQUESTED, so a host that does not resolve reds as a transport error.

    Redirects are followed on that arm by design: an advertised URL is correct as long as its
    document ANSWERS, so a 301 onto a sitemap document is accepted. The predicate is the
    TARGET's identity, never `ALLOW_PROD` (which says "https targets are permitted") and never
    the scheme (a preview is https too).
    """
    if urlparse(COMPANY).hostname in _PRODUCTION_ORIGIN_HOSTS:
        return url
    parsed = urlparse(url)
    target = urljoin(f"{COMPANY}/", parsed.path.lstrip("/"))
    if parsed.query:
        target += f"?{parsed.query}"
    return target
if os.environ.get("ALLOW_PROD") != "1" and any(
    h.startswith("https://") for h in (COMPANY, TORTISE, APP)
):
    # `allow_module_level` is REQUIRED: without it pytest raises
    # "Using pytest.skip outside of a test" and INTERRUPTS collection, so a local
    # run that omitted APP_HOST errored out instead of running (or skipping).
    pytest.skip(
        "ALLOW_PROD=1 required for https targets (no production assertions pre-merge)",
        allow_module_level=True,
    )
SESSION = requests.Session()
SESSION.headers["User-Agent"] = "tortoise-blog-e2e"


def test_blog_index_ssr() -> None:
    """E2E-1: /blog is server-rendered HTML with the blog chrome.

    Fetched on the CANONICAL origin (#11762/#11763, landed as #12031). The retired
    product host now 301s every /blog path here, and `requests` follows redirects
    by default — so probing TORTISE would still return this document while grading
    the redirect rather than the SSR, and would stop being a test of the host the
    epic declares. Repointed when #12031's inversion landed (review P2).

    #12031's Pages deploy has since completed, so `{COMPANY}/blog` now answers 200
    directly and the single hop this request used to follow is gone. The DESTINATION
    contract is deliberately not asserted here even so: it is owned in ONE place —
    `test_host_isolation_blog`, which asserts it strictly and is the reason a
    half-applied move cannot pass silently. This test grades the DOCUMENT.
    """
    r = SESSION.get(f"{COMPANY}/blog", timeout=20)
    assert r.status_code == 200
    assert "text/html" in r.headers.get("content-type", "")
    body = r.text
    assert "<title>Blog" in body  # SEO head rendered server-side
    assert 'rel="canonical"' in body
    assert "/consent.js" in body  # analytics head


def test_blog_article_ssr() -> None:
    """E2E-1: an article page (when a published post exists) renders SSR +
    sanitized (E2E-14) + JSON-LD."""
    r = SESSION.get(f"{COMPANY}/blog", timeout=20)
    if r.status_code != 200:
        pytest.skip("blog index unavailable")

    slugs = re.findall(r'href="/blog/([a-z0-9]+(?:-[a-z0-9]+)*)"', r.text)
    slugs = [s for s in slugs if s not in ("feed.xml", "sitemap.xml")]
    if not slugs:
        pytest.skip("no published posts seeded")
    slug = slugs[0]
    a = SESSION.get(f"{COMPANY}/blog/{slug}", timeout=20)
    assert a.status_code == 200
    body = a.text
    assert "application/ld+json" in body  # BlogPosting schema
    assert "og:title" in body
    # E2E-14: only the known-baseline scripts are allowed (ld+json schemas,
    # consent.js, blog-config, blog.js, the cookie-less UTM forwarder of #18056)
    # — any injected/unknown script fails.
    allowed = {
        "application/ld+json",
        "src=\"/consent.js\"",
        "id=\"blog-config\"",
        "src=\"/blog/blog.js\"",
        "src=\"/assets/utm-forward.js\"",
    }
    for m in re.finditer(r"<script([^>]*)>", body):
        attrs = m.group(1)
        assert any(a in attrs for a in allowed), f"unexpected script tag: {attrs}"


def test_host_isolation_blog() -> None:
    """E2E-7: /blog is served on its CANONICAL origin (the company host) and the
    retired product host 301s to it — prefix false-positives NOT redirected.

    ⛔ THE DIRECTION IS THE EPIC'S DECISION, NOT A MEASUREMENT (#11762, owner
    2026-11-10): the blog is content marketing, so it lives at
    ``premiselabs.co/blog`` and ``tortoise.premiselabs.co`` is a PERMANENT 301 to
    it. This asserts the DESTINATION state rather than accepting whichever way the
    redirect currently points — a test that accepts either direction cannot fail
    when the move is undone, which is the fail-open shape the epic's own review
    flagged in a legacy-URL probe. The consequence, stated so the red is never a
    mystery: while the redirect INVERSION (#11763) is unmerged, or if this lands
    before it, this test reds — and that red is TRUE, because a canonical naming a
    URL that 301s back to the page is a loop, not a move.
    """

    def _expect_one_hop(src: str, path: str, target_suffix: str) -> None:
        r = SESSION.get(f"{src}{path}", timeout=20, allow_redirects=False)
        assert r.status_code == 301, f"{src}{path} → {r.status_code} (expected 301)"
        location = r.headers.get("location", "")
        assert location == f"{COMPANY}{target_suffix}", (
            f"{src}{path} must 301 to {COMPANY}{target_suffix} in ONE hop — got {location!r}"
        )

    # The canonical origin SERVES the index. A 301 here would mean the move has not
    # happened; a 404 would mean it was pointed at a target that does not exist (the
    # 301→404 failure #11762 records).
    for path in ("/blog", "/blog/"):
        r = SESSION.get(f"{COMPANY}{path}", timeout=20, allow_redirects=False)
        assert r.status_code == 200, (
            f"{COMPANY}{path} → {r.status_code}; the blog's canonical origin serves it "
            "(#11762 decision), so this is not a redirect source"
        )

    # ⛔ A SLUG-SHAPED path is a DIFFERENT contract, and asserting 200 on it was FALSE
    # on a correct system (#11976 review F1). `any-slug` is not a published post, so
    # the SSR catch-all answers 404 BY CONSTRUCTION (`[[path]].ts` `SLUG_RE.test(slug)`
    # → then `if (!post) return notFound()` → `_lib.ts` `status: 404`). Measured on the
    # live product host: `/blog` → 200, `/blog/` → 200, `/blog/any-slug` → 404. The old
    # triple only worked while ALL THREE were 301, because a redirect happens in the
    # MIDDLEWARE, before any slug is read.
    #
    # So the honest claims are: the canonical origin ANSWERS this path instead of
    # redirecting it (a 301 is the move undone), an unknown slug is a 404 rather than
    # an empty 200, and a REAL post taken from the index is served at 200 — read from
    # the index the way `test_blog_article_ssr` does, so the leg cannot be satisfied by
    # a slug that only exists in this file, and it self-skips when nothing is published.
    unknown = SESSION.get(f"{COMPANY}/blog/any-slug", timeout=20, allow_redirects=False)
    assert unknown.status_code == 404, (
        f"{COMPANY}/blog/any-slug → {unknown.status_code}; the canonical origin serves the "
        "blog (a 301 is the move undone) and an unpublished slug is a 404, not an empty 200"
    )
    slugs = [
        s
        for s in re.findall(
            r'href="/blog/([a-z0-9]+(?:-[a-z0-9]+)*)"',
            SESSION.get(f"{COMPANY}/blog", timeout=20).text,
        )
        if s not in ("feed.xml", "sitemap.xml")
    ]
    if slugs:
        real = SESSION.get(f"{COMPANY}/blog/{slugs[0]}", timeout=20, allow_redirects=False)
        assert real.status_code == 200, (
            f"{COMPANY}/blog/{slugs[0]} → {real.status_code}; a published post must be "
            "SERVED on the canonical origin, not redirected off it"
        )

    # The retired host sends every /blog path to the canonical one. Trailing slashes
    # are normalised by the middleware (`/blog/` → `/blog`), which is why the expected
    # target is spelled per path rather than concatenated.
    if _BLOG_HOSTS_DIFFER:
        for path, suffix in (("/blog", "/blog"), ("/blog/", "/blog"), ("/blog/any-slug", "/blog/any-slug")):
            _expect_one_hop(TORTISE, path, suffix)

    # Direction-independent, and asserted on EVERY origin: the prefix rule is exact,
    # so these must never be redirected. This is the half that protects unrelated
    # pages from the /blog rule, and it is the half a sloppy inversion breaks.
    for origin in {COMPANY, TORTISE}:
        for path in ("/blogpost", "/blog-extra", "/blogpost/x"):
            r = SESSION.get(f"{origin}{path}", timeout=20, allow_redirects=False)
            assert not r.is_redirect and "location" not in r.headers, (
                f"{origin}{path} should NOT redirect (got {r.status_code})"
            )


def test_blog_feed_and_sitemap() -> None:
    """E2E-11: feed + sitemap are valid XML (published-only URLs).

    Fetched on the CANONICAL origin (#11765) — the retired host only 301s now, so
    asserting there would grade the redirect, not the document.
    """
    feed = SESSION.get(f"{COMPANY}/blog/feed.xml", timeout=20)
    assert feed.status_code == 200
    assert "application/rss+xml" in feed.headers.get("content-type", "")
    root = ET.fromstring(feed.text)  # raises on malformed XML
    items = root.findall(".//item")
    for item in items:
        link = item.findtext("link") or ""
        assert link.startswith(f"{COMPANY}/blog/"), f"feed link not absolute on the canonical host: {link}"
        guid = item.findtext("guid") or ""
        # A guid on the RETIRED host is a new item to every reader that re-subscribes.
        assert guid.startswith(f"{COMPANY}/blog/"), f"feed guid not on the canonical host: {guid}"

    sitemap = SESSION.get(f"{COMPANY}/blog/sitemap.xml", timeout=20)
    assert sitemap.status_code == 200
    sm = ET.fromstring(sitemap.text)
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    urls = [u.findtext(f"{ns}loc") or "" for u in sm.findall(f"{ns}url")]
    assert urls, "the blog sitemap lists at least one URL"
    assert all(u.startswith(f"{COMPANY}/blog") for u in urls), (
        f"every sitemap loc is on the canonical host — got {urls}"
    )


def test_robots_txt_lists_blog_sitemap() -> None:
    """robots.txt LEADS a crawler to the blog sitemap, and that sitemap RESOLVES.

    ⛔ THE DISCOVERY IS FOLLOWED, NOT PATTERN-MATCHED (#11766). robots.txt now names the
    sitemap INDEX — the shape Google documents for an index ("you don't need to include
    each individual sitemap") — so the blog sitemap sits one hop further away than a
    `/blog/sitemap.xml` substring in the file. A substring probe would red on the
    recommended configuration; asserting nothing would lose the only check that an
    advertised sitemap actually ANSWERS. So: read the `Sitemap:` lines, and for each one
    that is a `<sitemapindex>`, follow its `<loc>`s. Either shape passes; a crawler that
    cannot reach the blog sitemap does not.

    ⛔ The HOST is graded only on a run against a production origin (`_as_written_or_rebased`
    carries the rationale: a non-production target rebases onto `COMPANY`, because robots.txt
    names absolute production URLs those servers do not serve).
    """
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    r = SESSION.get(f"{COMPANY}/robots.txt", timeout=20)
    assert r.status_code == 200
    named = [
        line.split("Sitemap:", 1)[1].strip()
        for line in r.text.splitlines()
        if line.lower().startswith("sitemap:")
    ]
    assert named, "robots.txt advertises no sitemap at all"
    discovered = list(named)
    for advertised in named:
        document = SESSION.get(_as_written_or_rebased(advertised), timeout=20)
        if document.status_code != 200:
            # A dead advertised entry is
            # `tests/test_website_sitemap_contract.py::test_every_served_sitemap_is_
            # advertised_and_every_advertised_one_exists`'s subject on the tree side (that
            # arm walks the SAME robots.txt `Sitemap:` lines this function just read and
            # reds a URL with no file or Function behind it); here it simply contributes
            # no children.
            continue
        try:
            root = ET.fromstring(document.text)
        except ET.ParseError:
            continue
        if root.tag == f"{ns}sitemapindex":
            discovered.extend(
                (loc.text or "").strip() for loc in root.iter(f"{ns}loc") if (loc.text or "").strip()
            )
    blog_sitemaps = [u for u in discovered if "/blog/sitemap.xml" in u]
    assert blog_sitemaps, (
        f"robots.txt must lead a crawler to the blog sitemap — directly, or through the "
        f"sitemap index it advertises. It names {named}",
    )
    for sitemap_url in blog_sitemaps:
        target = _as_written_or_rebased(sitemap_url)
        got = SESSION.get(target, timeout=20)
        assert got.status_code == 200, (
            f"the blog sitemap {sitemap_url} resolves via {target} to "
            f"{got.status_code} (final url {got.url!r}) — a sitemap entry that does "
            f"not answer is dead weight"
        )
        assert "<urlset" in got.text or "<sitemapindex" in got.text, (
            f"{sitemap_url} answered {got.status_code} but is not a sitemap document"
        )
        if urlparse(COMPANY).hostname not in _PRODUCTION_ORIGIN_HOSTS:
            # ⛔ THE REBASE ARM MUST STAY ON THE SERVER UNDER TEST. `requests`
            # follows redirects by default and the as-written arm WANTS that, so
            # the containment has to be asserted here rather than globally: a
            # target that 301s this path to the live origin (a staging domain
            # that redirects to prod is a common setup) would otherwise read and
            # assert on the DEPLOYED document while PASSING — the exact false
            # green the rebase exists to prevent, reached through a redirect
            # instead of a URL that was written out. Compares `.hostname`
            # (lower-cased, port-stripped) on both sides, like the predicate.
            assert urlparse(got.url).hostname == urlparse(COMPANY).hostname, (
                f"{target} left the server under test: {COMPANY} redirected to "
                f"{got.url!r}, so this run graded the deployed document instead of "
                f"the host it was pointed at"
            )


@pytest.mark.skipif(
    not _SEPARATE_HOSTS,
    reason="APP_HOST == TORTISE_HOST: that one server is the marketing project, "
    "which does not serve the admin gate (it redirects /admin to APP_ORIGIN)",
)
def test_admin_gate_redirects_unauthenticated() -> None:
    """E2E-12 + #3080: the ADMIN GATE, /admin/* without a session → 302 /auth?next=<path>.

    Asserted on the APP origin: that is where the console is served since #4171
    (`website/apps/dashboard/functions/admin/[[path]].ts`). This test used to hit
    the MARKETING host and expect the bounce — that stopped being true when the
    gate moved (#4171), and it spent the interval failing on `status != 302`.
    Repointed at the origin that owns the behaviour so the assertion tests the
    gate rather than the redirect in front of it (#4409).

    The return-to is load-bearing: without it the post-login redirect always
    landed on the app root, so /admin was unreachable by navigation.
    """
    r = SESSION.get(f"{APP}/admin/blog", timeout=20, allow_redirects=False)
    assert r.status_code == 302
    loc = r.headers.get("location", "")
    assert "/auth" in loc
    # #3080: the bounce must carry an allowlisted return-to.
    assert "next=" in loc, f"return-to missing from bounce: {loc}"
    nxt = parse_qs(urlparse(loc).query).get("next", [""])[0]
    assert nxt == "/admin/blog", f"unexpected return-to: {nxt!r}"
    # Open-redirect guard: a path, never an absolute or protocol-relative URL.
    assert nxt.startswith("/") and not nxt.startswith("//"), f"unsafe return-to: {nxt!r}"
    # No admin content in the redirect target body (loc is root-relative, so
    # resolve it against APP — requests needs an absolute URL).
    a = SESSION.get(urljoin(f"{APP}/", loc), timeout=20)
    assert "Review queue" not in a.text


@pytest.mark.skipif(
    not _SEPARATE_HOSTS,
    reason="APP_HOST == TORTISE_HOST (local single-server run): no host split to assert",
)
def test_marketing_admin_redirects_to_the_app_origin() -> None:
    """#4171/#4409: the marketing host hands /admin to the origin that serves it.

    Single hop (W2 forbids a chain) and a 302, not a 301 (§12: a new branch for a
    moved surface must stay reclaimable). The destination is the console ROOT, so
    a deep path is normalised rather than carried — the console's own routes are
    hash-based (`#/edit/:id`), and a fragment is preserved by the user agent
    across the redirect.
    """
    r = SESSION.get(f"{TORTISE}/admin/blog", timeout=20, allow_redirects=False)
    assert r.status_code == 302, (
        f"marketing /admin/blog -> {r.status_code}; want a single-hop 302 "
        "(§12: a NEW branch for the moved surface is 302, never 301)"
    )
    loc = r.headers.get("location", "")
    assert loc == f"{APP}/admin", (
        f"marketing /admin/blog -> {loc!r}; want exactly {APP + '/admin'!r} "
        "(a chained or off-origin target is the failure this guards)"
    )
    # The console is reachable at the destination (the gate answers, not 404).
    a = SESSION.get(f"{APP}/admin", timeout=20, allow_redirects=False)
    assert a.status_code in (200, 302), f"{APP}/admin -> {a.status_code}, console unreachable"


@pytest.mark.skipif(
    not _SEPARATE_HOSTS,
    reason="APP_HOST == TORTISE_HOST: that one server is the marketing project, "
    "which does not serve the admin gate (it redirects /admin to APP_ORIGIN)",
)
def test_admin_gate_return_to_is_scoped_to_admin() -> None:
    """#3080: the return-to allowlist only ever yields a same-origin /admin path.

    Asserted on the APP origin for the same reason as its sibling above: the
    `next=` return-to is minted by the admin GATE, which lives on the app origin.
    The marketing host answers `/admin*` with a bare `Location: <app>/admin` and
    no query, so probing it here could never satisfy `nxt.startswith("/admin")`
    (#4409).

    ⛔ TWO ARMS, because the gate answers DOCUMENTS and ASSETS differently, and
    asserting 302 for both was the assertion over-reaching — the verdict recorded
    on #11041 (2026-11-09) after this test sat red on trunk from at least
    2026-10-29 (the 401 arm landed 2026-10-03; `verify-blog` on run 40916872873,
    job 123613173637, failed with the identical text):

      - a DOCUMENT path gets the `next=` redirect; the return-to allowlist proof
        lives here, and it is asserted for every document shape;
      - an ASSET path must NEVER be answered with HTML or an HTML redirect:
        #3955 measured that bouncing a module to `/auth` hands the browser HTML
        where it expects JavaScript (MIME rejection → blank console).
        `website/apps/dashboard/functions/admin/[[path]].ts` therefore returns
        401 `Session required.` (text/plain, no-store) for it, and the DOCUMENT's
        own gate still owns the navigation to `/auth`.

    So the asset arm asserts the refusal — status, no `Location`, and a
    NON-HTML body. It is not "accept 401 too": a 302 here, or any body that
    parses as HTML, is the #3955 regression this arm exists to catch.
    """
    document_paths = ("/admin", "/admin/", "/admin/blog")
    for path in document_paths:
        r = SESSION.get(f"{APP}{path}", timeout=20, allow_redirects=False)
        assert r.status_code == 302, f"{path} → {r.status_code}"
        loc = r.headers.get("location", "")
        nxt = parse_qs(urlparse(loc).query).get("next", [""])[0]
        assert nxt.startswith("/admin"), f"{path} → unsafe return-to {nxt!r}"
        assert not nxt.startswith("//"), f"{path} → protocol-relative {nxt!r}"

    asset = SESSION.get(f"{APP}/admin/assets/x.js", timeout=20, allow_redirects=False)
    assert asset.status_code == 401, (
        f"/admin/assets/x.js → {asset.status_code}; an unauthenticated ASSET under "
        "/admin/ must be refused with 401 (#3955), never redirected — a 302 hands "
        "the browser HTML where it expects JavaScript"
    )
    assert "location" not in {k.lower() for k in asset.headers}, (
        f"/admin/assets/x.js → Location {asset.headers.get('location')!r}; an asset "
        "request must not redirect at all (#3955)"
    )
    assert asset.headers.get("content-type", "").startswith("text/plain"), (
        f"/admin/assets/x.js → content-type {asset.headers.get('content-type')!r}; "
        "the refusal must be plain text, never an HTML document (#3955)"
    )
    assert "Session required" in asset.text, (
        f"/admin/assets/x.js → body {asset.text[:120]!r}; expected the gate's own "
        "refusal sentence, not a page"
    )


def test_agent_api_rejects_bad_actors() -> None:
    """E2E-8: the agent publish API rejects unauthenticated writes."""
    url = f"{TORTISE}/blog/api/posts"
    # No key
    r = SESSION.post(url, json={"title": "x", "body": "y"}, timeout=20)
    assert r.status_code == 401, f"no-key → {r.status_code}"
    # Invalid key
    r = SESSION.post(
        url,
        json={"title": "x", "body": "y"},
        headers={"X-Agent-Key": "invalid-key"},
        timeout=20,
    )
    assert r.status_code == 401, f"bad-key → {r.status_code}"
    # Anonymous POST never creates a row (404/401 — no 201)
    assert r.status_code != 201


def test_purge_endpoint_rejects_unauthenticated() -> None:
    """#1865: /blog/api/purge is admin-gated — no session → 401 (no purge fires)."""
    r = SESSION.post(f"{TORTISE}/blog/api/purge", json={"slug": "any-slug"}, timeout=20)
    assert r.status_code == 401, f"purge no-session → {r.status_code}"


def test_agent_api_rejects_unauthenticated_delete() -> None:
    """#4220: the new DELETE surface is not an anonymous delete.

    Mutates nothing (no key → no write), so it runs on every deploy — the
    destructive surface gets a fail-closed check on each one. Falsifiable: a
    change that let DELETE fail open would return 200/404 here, not 401.
    """
    url = f"{TORTISE}/blog/api/posts/any-slug"
    no_key = SESSION.delete(url, timeout=20)
    assert no_key.status_code == 401, f"delete no-key → {no_key.status_code}"
    bad_key = SESSION.delete(url, headers={"X-Agent-Key": "invalid-key"}, timeout=20)
    assert bad_key.status_code == 401, f"delete bad-key → {bad_key.status_code}"


# ── #1864/#1865/#1866: crawler-visibility lifecycle + meta contract ─────────
# These need a VALID agent key (provisioned in blog_agent_keys with
# agent_name='blog-e2e'; pass the raw key as BLOG_E2E_AGENT_KEY). Without it
# the lifecycle tests SKIP — they cannot create/publish posts anonymously.
# The meta-contract negative test (400 on 61/156 chars) also needs the key
# because the agent API rejects invalid keys before validating the body.
AGENT_KEY = os.environ.get("BLOG_E2E_AGENT_KEY", "")
AGENT_HEADERS = {"X-Agent-Key": AGENT_KEY, "Content-Type": "application/json"}
NO_AGENT_KEY = pytest.mark.skipif(
    not AGENT_KEY,
    reason="BLOG_E2E_AGENT_KEY required (provision blog-e2e key in blog_agent_keys)",
)
# #4220: the deploy job runs this file with `-m "not blog_write"`. A test that
# creates/publishes prod content must not run on every deploy — it mutates the
# editorial queue and, if it fails mid-run, leaves residue. These two run on
# demand (workflow_dispatch / explicit local invocation).
BLOG_WRITE = pytest.mark.blog_write


def _delete_post(url: str, slug: str) -> requests.Response:
    """DELETE one of our own posts via the agent API (#4220)."""
    return SESSION.delete(f"{url}/{slug}", headers=AGENT_HEADERS, timeout=20)


def _unpublish_best_effort(url: str, slug: str) -> None:
    """PATCH status=draft, ignoring failure (#4316).

    DELETE is DRAFT-ONLY (the recorded lifecycle has no published→deleted
    transition), so a caller that may be facing a PUBLISHED row — the pre-clean
    of a run killed mid-lifecycle — must unpublish first, or the pre-clean's
    DELETE 409s and leaves the stale slug to collide with its own create.
    Best-effort: an absent row 404s, which is the normal case.
    """
    with contextlib.suppress(Exception):
        SESSION.patch(f"{url}/{slug}", json={"status": "draft"},
                      headers=AGENT_HEADERS, timeout=20)


def _delete_post_verified(url: str, slug: str) -> None:
    """Delete `slug` and assert the row is GONE, not merely unpublished (#4220).

    404 on the first call is tolerated — the row may never have been created
    (e.g. the test failed before its POST). A 200 is then re-probed: if the
    DELETE had only unpublished, or silently no-op'd, the second call would
    return 200 again rather than 404. The re-probe is the falsifiable half.
    """
    first = _delete_post(url, slug)
    assert first.status_code in (200, 404), f"cleanup DELETE → {first.status_code} {first.text[:200]}"
    if first.status_code == 200:
        again = _delete_post(url, slug)
        assert again.status_code == 404, (
            f"{slug} still present after DELETE ({again.status_code}) — residue would accumulate"
        )


@BLOG_WRITE
@NO_AGENT_KEY
def test_agent_api_meta_length_contract() -> None:
    """#1866: agent API rejects meta fields beyond the editor/SSR contract
    (60/155) — a 61/156-char value must 400, boundary 60/155 must 200."""
    url = f"{TORTISE}/blog/api/posts"
    long_title = "meta contract e2e " + "x" * 30
    # #4220: a DETERMINISTIC slug. The old `abs(hash(long_title)) % 100000`
    # re-randomised per process (PYTHONHASHSEED), so every run minted a NEW
    # slug — a fresh row per deploy with no name to clean up. One stable slug
    # keeps residue bounded to a single row even if a run is killed outright.
    slug = "meta-contract-e2e"

    # #4220: pre-clean — a crashed prior run can leave this exact slug behind,
    # and then the boundary POST below would 409 instead of 201. Absent is the
    # normal case, so the result is not asserted here.
    _unpublish_best_effort(url, slug)  # #4316: DELETE is draft-only
    _delete_post(url, slug)

    try:
        # Create with over-limit meta fields → 400 validation
        r = SESSION.post(
            url,
            json={
                "title": long_title,
                "body": "body",
                "slug": slug,
                "meta_title": "t" * 61,
                "meta_description": "d" * 156,
            },
            headers=AGENT_HEADERS,
            timeout=20,
        )
        assert r.status_code == 400, f"over-limit meta → {r.status_code}"
        body = r.json()
        assert "meta_title" in body, f"expected meta_title error, got {body}"
        assert "meta_description" in body, f"expected meta_description error, got {body}"

        # Boundary values (60/155) → accepted
        r = SESSION.post(
            url,
            json={
                "title": long_title,
                "body": "body",
                "slug": slug,
                "meta_title": "t" * 60,
                "meta_description": "d" * 155,
            },
            headers=AGENT_HEADERS,
            timeout=20,
        )
        assert r.status_code == 201, f"boundary meta → {r.status_code}"
    finally:
        # #4220: delete the row we created and verify it is gone. The old
        # note — "let the row sit in the review queue" — was the defect.
        _delete_post_verified(url, slug)


@BLOG_WRITE
@NO_AGENT_KEY
def test_publish_lifecycle_crawler_visibility() -> None:
    """#1864 + #1865: the crawler-visibility lifecycle —
    draft → 404+noindex → publish → 200 → unpublish (agent path) → 404+noindex;
    plus robots.txt Disallow and admin-shell X-Robots-Tag."""
    # robots.txt hardening (#1864)
    robots = SESSION.get(f"{TORTISE}/robots.txt", timeout=20)
    assert robots.status_code == 200
    assert "Disallow: /admin" in robots.text, "robots.txt missing Disallow: /admin"

    # Admin shell: unauthenticated → 302 (no shell served), so the noindex
    # header can't be asserted anonymously; the gate redirect is the contract
    # (already covered by test_admin_gate_redirects_unauthenticated).
    # The X-Robots-Tag on non-published blog responses is asserted below.

    # #4220: a stable slug by default (an explicit RUN_ID still overrides).
    # A per-run random slug minted a NEW row every run; one stable slug bounds
    # residue to a single row if a run is killed outright.
    run_seed = os.environ.get("RUN_ID") or "crawler"
    slug = f"lifecycle-e2e-{run_seed[:8]}"
    url = f"{TORTISE}/blog/api/posts"
    title = f"Lifecycle E2E {slug}"

    # #4220: pre-clean — a crashed prior run can leave this slug PUBLISHED, which
    # would fail the "draft → 404" assertion below. Unpublish (DELETE is
    # draft-only — #4316) then delete it first (absent is the normal case, so
    # the result is not asserted here).
    _unpublish_best_effort(url, slug)
    _delete_post(url, slug)

    def create() -> None:
        r = SESSION.post(
            url,
            json={"title": title, "body": "draft body", "slug": slug},
            headers=AGENT_HEADERS,
            timeout=20,
        )
        assert r.status_code == 201, f"create → {r.status_code} {r.text[:200]}"

    def unpublish_agent() -> None:
        r = SESSION.patch(
            f"{url}/{slug}",
            json={"status": "draft"},
            headers=AGENT_HEADERS,
            timeout=20,
        )
        assert r.status_code == 200, f"unpublish → {r.status_code} {r.text[:200]}"

    def published() -> None:
        r = SESSION.patch(
            f"{url}/{slug}",
            json={"status": "published"},
            headers=AGENT_HEADERS,
            timeout=20,
        )
        assert r.status_code == 200, f"publish → {r.status_code} {r.text[:200]}"

    def article_visible() -> tuple[int, str]:
        # Document probe → the CANONICAL origin. On the retired product host every
        # /blog path is a 301 now, so probing it here would grade the redirect.
        a = SESSION.get(f"{COMPANY}/blog/{slug}", timeout=20)
        return a.status_code, a.headers.get("x-robots-tag", "")

    def article_in_feed_sitemap() -> tuple[bool, bool]:
        feed = SESSION.get(f"{COMPANY}/blog/feed.xml", timeout=20).text
        sitemap = SESSION.get(f"{COMPANY}/blog/sitemap.xml", timeout=20).text
        return slug in feed, slug in sitemap

    try:
        create()
        # Draft: invisible to crawlers (404 + explicit noindex)
        code, tag = article_visible()
        assert code == 404, f"draft → {code}"
        assert "noindex" in tag, f"draft x-robots-tag missing noindex: {tag!r}"
        in_feed, in_sitemap = article_in_feed_sitemap()
        assert not in_feed and not in_sitemap, "draft leaked into feed/sitemap"

        # Publish: indexable (200, no noindex, present in feed/sitemap)
        published()
        code, tag = article_visible()
        assert code == 200, f"published → {code}"
        assert "noindex" not in tag, f"published x-robots-tag has noindex: {tag!r}"
        in_feed, in_sitemap = article_in_feed_sitemap()
        assert in_feed and in_sitemap, "published missing from feed/sitemap"

        # Unpublish via the agent API: back to 404 + noindex; #1865 expects
        # the edge cache to be purged (the origin 404 + no-store is the
        # contract; the purge itself is verified by the immediate 404 here).
        unpublish_agent()
        code, tag = article_visible()
        assert code == 404, f"unpublished → {code}"
        assert "noindex" in tag, f"unpublished x-robots-tag missing noindex: {tag!r}"
        in_feed, in_sitemap = article_in_feed_sitemap()
        assert not in_feed and not in_sitemap, "unpublished leaked into feed/sitemap"
    finally:
        # #4220: take the row off the public surface first (best-effort — it may
        # still be PUBLISHED if the run died mid-lifecycle), then DELETE it and
        # verify it is gone. The old cleanup stopped at the unpublish and left
        # the row in the production review queue forever.
        with contextlib.suppress(Exception):
            unpublish_agent()
        _delete_post_verified(url, slug)


@BLOG_WRITE
@NO_AGENT_KEY
def test_delete_refuses_a_published_post() -> None:
    """#4316 P1: DELETE is DRAFT-ONLY — a published post must survive it.

    The recorded lifecycle (plan §W4) is draft → published → archived
    (terminal): there is no published→deleted transition. `created_by` is the
    CREATOR while an operator publishes with `published_by`, so without the
    draft-only guard the agent key could irreversibly destroy an
    operator-approved, LIVE article.

    Falsifiable in both directions: pre-fix, the DELETE returns 200 and the
    article disappears; and the still-served assertion catches a 409 that
    deleted anyway (a refusal that is not real).
    """
    url = f"{TORTISE}/blog/api/posts"
    slug = "lifecycle-e2e-published-delete"

    def patch(payload: dict) -> requests.Response:
        return SESSION.patch(f"{url}/{slug}", json=payload, headers=AGENT_HEADERS, timeout=20)

    # Pre-clean: a crashed prior run can leave this slug published (DELETE is
    # draft-only) or draft. Unpublish, then delete; absent is the normal case.
    _unpublish_best_effort(url, slug)
    _delete_post(url, slug)

    try:
        r = SESSION.post(
            url,
            json={"title": f"Delete guard {slug}", "body": "live body", "slug": slug},
            headers=AGENT_HEADERS,
            timeout=20,
        )
        assert r.status_code == 201, f"create → {r.status_code} {r.text[:200]}"
        r = patch({"status": "published"})
        assert r.status_code == 200, f"publish → {r.status_code} {r.text[:200]}"

        refused = _delete_post(url, slug)
        assert refused.status_code == 409, (
            f"DELETE published → {refused.status_code} (want 409) {refused.text[:200]}"
        )
        assert refused.json().get("error") == "published", refused.text[:200]

        # The refusal must be REAL: the published article is still served.
        live = SESSION.get(f"{COMPANY}/blog/{slug}", timeout=20)
        assert live.status_code == 200, (
            f"published post gone after a refused DELETE ({live.status_code}) — the guard deleted it anyway"
        )

        # And the draft-only guard is a status gate, not a broken delete: once
        # unpublished, the same call removes the row.
        assert patch({"status": "draft"}).status_code == 200, "unpublish failed"
        assert _delete_post(url, slug).status_code == 200, "draft DELETE after unpublish failed"
    finally:
        with contextlib.suppress(Exception):
            patch({"status": "draft"})
        _delete_post_verified(url, slug)
