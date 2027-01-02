"""Playwright E2E suite for the legal pages (#657) — negation-safe verification gate.

Covers plan checks #1-#10 (T7 of docs/plans/2026-08-08-657-legal-pages-plan.md):

  #1  /privacy 200 + negation-safe canonical block
  #2  /tos 200 + negation-safe block + eligibility + carve-outs + dollar guard
      (== 1, the "$5M" AUG) + fees keywords + Pricing Page hyperlink
  #3  /license + /dpa 200 (both REQUIRED — G-gate ③/⑨ LOCKED)
  #4  footer legal links on self-hosted/faq (marketing) and auth/signup (app
      origin, #4054) — the FOOTER_PAGES / APP_FOOTER_PAGES tuples; the BASE_URL
      half is unconditional, the TORTISE_HOST half is gated on
      TORTISE_HOST_CHECK; product.html's footer is covered by the tortoise-host
      half only. /signin and /welcome are NOT in either set: both redirect to
      /auth, which is already covered.
  #5  company-host redirects, split by ORIGIN (#4054) and INVERTED by #11762:
      `premiselabs.co` is the ONE marketing host now. The product set (docs, FAQ,
      security, self-hosted, license, design-partners-intro, investors) 301 →
      `premiselabs.co/tortoise/…`; the pages that govern the BUSINESS (privacy,
      tos, dpa) are SERVED at the ROOT and are not redirected; `/signin` is an
      alias for an app-origin page and 301s → `app.premiselabs.co/auth` in ONE
      hop; the app-only pages (auth, signup, welcome, invite-accept)
      301 → app.premiselabs.co on EVERY host, because this project no longer
      holds their assets. Dev/preview keep the product-set pass-through (200),
      and the PRODUCT-host copies 301 onto the company host (gated).
      `aviso-privacidad` was RETIRED in #9486 and 301s to `/privacy` on every
      host — it is no longer a canonical-consolidation subject, and its hop has
      its own test.
  #6  middleware routing — the product host's root 301s onto
      `premiselabs.co/tortoise`; premiselabs.co serves the index marker and
      `/tortoise` serves the product marker (gated)
  #7  same-viewport acceptance (.legal-accept vs .providers + #btn-submit at
      1280x720 AND 375x667) + DOM parentage + mocked email signup + mocked
      GitHub OAuth click. Run on the APP origin, which serves the page and the
      BFF it calls: the signup POSTs to the same-origin /auth/signup (the page
      no longer calls api.premiselabs.co/v1/signup/email directly — the BFF
      route performs that upstream call server-side) and the OAuth
      button navigates to the BFF's /auth/start. The confirmation-email funnel
      (200 with confirmationRequired) is covered in test_signup_form_safety_e2e.
  #8  link crawl — enumerated page set final-200 + tortoise root (gated) +
      third-party external links
  #9  mobile render @375px — no horizontal scroll + minimum content + headings
  #10 served-content assertions — revision history, consent-banner sentence,
      repo-state IFF local tree markers, per-tool conditional framing,
      consent.js banner presence, placeholder-leak regexes (broad + D4-shape),
      present-tense guard == pinned expected subset, full-document tag balance
      + section titles, draft↔render fidelity, effective-date format once per
      legal page

Harness contract (cycle-4 P1-1, pinned):
  - RUN_LEGAL_E2E=1 REQUIRED — the FIRST executable statement is a runtime
    module skip; bare collection of this module NEVER errors (skip is the
    guaranteed outcome on every surface that collects tests/e2e/ without it).
    NEVER pytest.exit() — it aborts the whole pytest session.
  - ALLOW_PROD=1 required to point BASE_URL/APP_BASE_URL/TORTISE_HOST at
    https:// URLs (no production assertions pre-merge; local runs pass
    http://127.0.0.1).
  - TORTISE_HOST_CHECK == "1" gates the tortoise.* tests (#4 tortoise-host
    half, #5, #6, #8) — the post-deploy CI job (follow-up #677) sets it only
    when its host preflight is green (the tortoise root 301s onto the canonical
    product URL and that target carries the product marker); a skipped
    tortoise.* test is GREEN-WITH-ANNOTATION by design.

Run locally against a wrangler pages dev preview (TWO servers — #4054 split
the auth surface onto the app origin; the marketing origin only 301s to it):
  cd website && npx wrangler@4 pages dev . --port 8788 --ip 127.0.0.1
  cd website/apps/dashboard && npm ci && npm run build
    && npx wrangler@4 pages dev dist --port 8790 --ip 127.0.0.1 --d1 SESSIONS
  RUN_LEGAL_E2E=1 BASE_URL=http://127.0.0.1:8788 \
    APP_BASE_URL=http://127.0.0.1:8790 \
    TORTISE_HOST=http://127.0.0.1:8788 TORTISE_HOST_CHECK=1 \
    python -m pytest tests/e2e/test_legal_pages.py -v

APP_BASE_URL is REQUIRED for local runs: /auth, /signup, /welcome and
/invite-accept are rendered by the app origin, and following the marketing
origin's 301 would assert against DEPLOYED PRODUCTION.

Run against production (manual post-deploy verification — the pages deploy
workflow `deploy-pages.yml` has two post-deploy steps in the `deploy` job
(`Post-deploy — sign-in is actually reachable`, and since #3620
`Post-deploy — internal paths are not publicly served`) plus the separate
`verify-legal` job, which is this suite; #677 shipped `verify-legal`):
  RUN_LEGAL_E2E=1 ALLOW_PROD=1 BASE_URL=https://premiselabs.co \
    APP_BASE_URL=https://app.premiselabs.co \
    TORTISE_HOST=https://tortoise.premiselabs.co \
    python -m pytest tests/e2e/test_legal_pages.py -v
"""
from __future__ import annotations

import html as html_lib
import json
import os
import re
import time
import uuid
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest

# ── Opt-in short-circuit (cycle-4 P1-1) — FIRST executable statement. ──────
# A plain module-level runtime call: pytest.skip() in module code skips the
# whole module at collection WITHOUT erroring. NEVER pytest.exit().
if not os.environ.get("RUN_LEGAL_E2E"):
    pytest.skip("legal suite: opt-in via RUN_LEGAL_E2E=1", allow_module_level=True)

# ── Harness guard (cycle-4 P1-1) — refuse production URLs pre-merge. ───────
BASE_URL = os.environ.get("BASE_URL", "https://premiselabs.co")
TORTISE_HOST = os.environ.get("TORTISE_HOST", "https://tortoise.premiselabs.co")
if (
    BASE_URL.startswith("https://")
    or TORTISE_HOST.startswith("https://")
    # #4054: the auth surface lives on the app origin, so an https APP_BASE_URL
    # is a production assertion too. Checking only the two origins above would
    # let `BASE_URL=http://127.0.0.1:8788 APP_BASE_URL=https://app.premiselabs.co`
    # run the auth-surface tests against production pre-merge.
    or os.environ.get("APP_BASE_URL", "").startswith("https://")
) and os.environ.get("ALLOW_PROD") != "1":
    pytest.skip(
        "no production assertions pre-merge — set ALLOW_PROD=1 to test production",
        allow_module_level=True,
    )

# Imported here rather than with the stdlib block above ON PURPOSE: the two opt-in
# skips immediately above are this module's pinned harness contract ("FIRST
# executable statement"), so bare collection must reach them before anything that
# could fail to import. The helper is pure stdlib today, but the contract is what
# keeps collection error-free in every lane, so it does not depend on that.
from tests._html_links import blog_entry_hrefs  # noqa: E402

# ── App origin (#4054) ────────────────────────────────────────────────────
# The auth surface — /auth, /signup, /welcome, /invite-accept — moved to the
# `tortoise-dashboard` Pages project at app.premiselabs.co. The marketing
# origin only 301s those paths there (functions/_middleware.ts + _redirects),
# so a PAGE-level assertion on them must run against the APP origin. Following
# the 301 from BASE_URL lands on DEPLOYED PRODUCTION — which is what this suite
# did before the split: it "passed" against premiselabs.co's live auth page
# while the branch's own page was never exercised, exactly the pre-merge
# production assertion the ALLOW_PROD guard above exists to forbid.
#
# Production runs (ALLOW_PROD=1) default to the real app origin. Local runs MUST
# set APP_BASE_URL (the dashboard `wrangler pages dev dist` origin); `_app_url()`
# fails loudly rather than silently asserting against production.
APP_BASE_URL = os.environ.get("APP_BASE_URL", "")
if not APP_BASE_URL and BASE_URL.startswith("https://"):
    APP_BASE_URL = "https://app.premiselabs.co"

# Browser-level network log noise from deliberately-failed requests (real
# 401s from the app root's boot after the mocked sign-in redirect —
# rest/v1/org_memberships, /v1/onboarding/state fire ~100-500ms after commit;
# review P1 c60) — NOT page JS errors; the zero-console-errors assertion in the
# mocked-signup test filters it (same filter the signup safety suite uses).
_RESOURCE_LOG_RE = re.compile(r"Failed to load resource")

# ── Lazy playwright import — bare collection must never error. ─────────────
from playwright.sync_api import Error as PlaywrightError  # noqa: E402
from playwright.sync_api import Page, expect  # noqa: E402
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError  # noqa: E402

# ── Tortoise-host check contract (cycle-4 P2-1). ───────────────────────────
TORTISE_HOST_CHECK = os.environ.get("TORTISE_HOST_CHECK") == "1"

# ── Product-root marker (cycle-4 P2-2; re-cut by PR #9652). ───────────────
# The tortoise host 301s `/` onto `premiselabs.co/tortoise`, which serves
# `website/product.html` (the `functions/_middleware.ts` rewrite), so this marker
# is how the suite proves the post-301 target is the product page and not a
# legacy landing. It is deliberately STRUCTURAL — an attribute on the page's
# `<html>` element, not marketing copy.
#
# ⛔ This constant is a CI CONTRACT with TWO other surfaces; move all three or
# none:
#   1. `.github/workflows/deploy-pages.yml` — the `verify-legal` host preflight
#      fetches the canonical product URL DIRECTLY and FIRST (it does not
#      "follow" the 301 — nothing in that step passes `-L`), greps THAT response
#      for this exact string, and only then probes the tortoise host's root 301
#      and exports `TORTISE_HOST_CHECK=1`. Its
#      STALE shapes (no answer, a `200` from an older deployment, a `5xx`) only
#      `::warning::` and skip the host-map comparison. The OTHER shapes are
#      `::error::` as a CATCH-ALL, not a list of two: a wrong 301 target, and
#      EVERY OTHER STATUS — a non-301 3xx, a 4xx, and any 1xx or any 2xx that is
#      not `200`. ⛔ That set is CLOSED — a complement framing (this comment said
#      "ANY OTHER ANSWER" until a review cycle caught it) is false, because the
#      three stale shapes are themselves "other answers" and the gate does not
#      red them. The canonical
#      product URL's own `200` + marker is asserted BEFORE the hop is probed, so
#      its misses (not `200` after bounded retries, or a missing marker) red for
#      a different reason: they are THIS deploy's artifact, not the host map.
#      ⛔ Only a WRONG-TARGET 301 is deduction. The non-301 3xx and the 4xx are
#      BOTH fail-closed judgements with an accepted false-red risk: a stale Pages
#      target CAN answer a non-301 3xx carrying a Location (measured —
#      `tortoise-landing-v2.pages.dev/index.html` → `308 → /`, and `/docs/` →
#      `308 → /docs`), and it can answer a 4xx (unmeasured — no completed run has
#      ever logged one). The 3xx arm is safe TODAY only because the probed path
#      `/` answers `200` on both named targets, which is a measurement, not a
#      proof.
#   2. `tests/test_website_static.py::TestProductRootMarkerContract` — pinned so
#      the two strings cannot drift, the marker still occurs in the committed
#      page, and it stays structural.
# The pin used to be the hero `<h1>` ("Agent memory that"); PR #8597 and PR
# #9652 each had to move it, and a hero rewrite is what would break it next.
# Attribute markers are stripped by `_clean()`, so read the RAW document when
# asserting it (see `_assert_serves_product`).
#
# ⛔ Bound BEFORE `TORTISE_EMULATED` below: that module-level call reads this
# name, and its own bare `except Exception` would swallow the resulting
# NameError into a constant `False` (canary silently dead on every local run).
PRODUCT_ROOT_MARKER = 'data-page="product"'

# ── Company-root marker (PR #9813). ───────────────────────────────────────
# The company host (`premiselabs.co/`) serves `website/index.html`. The pin
# here used to be a sentence of the hero copy — "the primary function of memory
# is not recall, but learning" — which PR #9813's hero rewrite deleted, exactly
# as it deleted the product host's prose pin twice before (PR #8597, #9652).
# Same remedy, one page over: page IDENTITY, not marketing copy, so the hero
# stays owner-editable and `_clean()` can never be involved (attributes are
# stripped by tag-stripping, so this is asserted on the RAW body).
#
# Paired pins for this string:
#   1. `website/index.html` — the `<html>` element must carry it.
#   2. `tests/test_website_static.py::TestCompanyRootMarkerContract` — pinned
#      so the marker occurs in the committed page, stays structural, and does
#      not collide with the product marker.
COMPANY_ROOT_MARKER = 'data-page="company"'

# ── Third-party external-link crawl gate (cycle-8 P1, #747 CI) ────────────
# The crawl fetches unauthenticated third-party hrefs (github.com/LICENSE,
# etc.). From shared CI runner IPs those hosts rate-limit aggressively (429
# persists past the test's single retry) → nondeterministic pre-merge gate.
# CI sets LEGAL_E2E_SKIP_EXTERNAL_CRAWL=1 (skip = green-with-annotation,
# same pattern as the tortoise-host deferral); local runs keep the full crawl.
EXTERNAL_CRAWL_SKIP = pytest.mark.skipif(
    os.environ.get("LEGAL_E2E_SKIP_EXTERNAL_CRAWL") == "1",
    reason="third-party external-link crawl disabled (CI: unauthenticated "
    "third-party fetches from shared runner IPs are rate-limit flaky) — "
    "run locally for the full crawl",
)


def _assert_serves_product(body: str, where: str) -> None:
    """The served document is `product.html` — asserted on the RAW body.

    The marker is a structural attribute on the root element
    (`data-page="product"`), so a hero rewrite cannot move it; `_clean()`
    strips tags and therefore strips attributes too, which is why this reads
    `body` rather than the cleaned text.

    The message names both causes on purpose: a stale marker reported as
    "middleware rewrite broken" blames the wrong file for a copy edit
    (PR #9652 review, P1).
    """
    assert PRODUCT_ROOT_MARKER in body, (
        f"{where}: the root document is not product.html — marker "
        f"{PRODUCT_ROOT_MARKER!r} is absent. Either the middleware rewrite is "
        "broken, or website/product.html's identity moved (then move the "
        "marker in PRODUCT_ROOT_MARKER, the deploy-pages.yml preflight and "
        "tests/test_website_static.py::TestProductRootMarkerContract).")


def _assert_serves_company(body: str, where: str) -> None:
    """The served document is `index.html` — asserted on the RAW body.

    Mirror of `_assert_serves_product`, and structural for the same reason:
    the company root used to be pinned by its hero prose, so every hero rewrite
    re-staled the pin (PR #9813's "not recall, but reasoning & learning"
    deleted the previous sentence). `_clean()` strips tags and therefore strips
    attributes too, which is why this reads `body`.
    """
    assert COMPANY_ROOT_MARKER in body, (
        f"{where}: the root document is not index.html — marker "
        f"{COMPANY_ROOT_MARKER!r} is absent. Either the middleware rewrite is "
        "broken, or website/index.html's identity moved (then move the marker "
        "in COMPANY_ROOT_MARKER and "
        "tests/test_website_static.py::TestCompanyRootMarkerContract).")


def _tortoise_emulated_locally() -> bool:
    """Local middleware-emulation canary (cycle-4 P1-2 discrimination).

    `wrangler pages dev` normalizes the Host header for Pages Functions
    (workers-sdk#165), so Host-spoofed requests may NOT trigger the
    tortoise.* -> product.html rewrite locally. If the middleware file is
    UNCHANGED from HEAD and emulation is broken, the tortoise-host tests
    DEFER to T8 production (skip = green-with-annotation, documented in the
    T7 task output). If the middleware file CHANGED, do NOT skip — that is a
    real regression risk that must fail."""
    hostname = urlsplit(TORTISE_HOST).hostname or ""
    if hostname and not hostname.startswith(("127.", "localhost")):
        return True  # real host (ALLOW_PROD) — run the checks as-is
    try:
        import subprocess

        changed = (
            subprocess.run(
                ["git", "-C", str(REPO_ROOT), "diff", "--quiet", "HEAD", "--", "website/functions/_middleware.ts"],
                capture_output=True,
            ).returncode
            == 1
        )
        if changed:
            return True  # real regression risk — never skip a changed middleware
        import urllib.request

        req = urllib.request.Request(
            TORTISE_HOST + "/", headers={"Host": "tortoise.premiselabs.co"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8", "ignore")
        return PRODUCT_ROOT_MARKER in body
    except (AttributeError, NameError, TypeError, ImportError):
        # ⛔ A moved or renamed seam — `PRODUCT_ROOT_MARKER` renamed, a module
        #   moved — is a PROGRAMMING error, not "emulation unavailable": the
        #   caller reads `False` as "defer to T8" and the family SKIPS green
        #   (#14114 class 2, #14125). The census does not grade this helper
        #   (its imports are stdlib, not own code), so the arm is here because
        #   the property holds, not because a gate demanded it. A genuinely
        #   absent `git` raises `FileNotFoundError` (an `OSError`) and still
        #   falls through to the defer arm.
        raise
    except Exception:
        return False


# ── Paths (repo-relative; the suite reads the committed drafts/titles). ────
REPO_ROOT = Path(__file__).resolve().parents[2]
TORTISE_EMULATED = _tortoise_emulated_locally()
TORTOISE_HOST_SKIP = pytest.mark.skipif(
    not (TORTISE_HOST_CHECK and TORTISE_EMULATED),
    reason="DNS stale or local middleware emulation unavailable (workers-sdk#165) — "
    "tortoise-host checks deferred to T8 production (#657)",
)
WEBSITE_DIR = REPO_ROOT / "website"
DRAFTS_DIR = REPO_ROOT / "docs" / "drafts"
TOS_SECTION_TITLES = DRAFTS_DIR / "2026-08-08-657-tos-section-titles.txt"
PRIVACY_SECTION_TITLES = DRAFTS_DIR / "2026-08-08-657-privacy-section-titles.txt"
TOS_DRAFT = DRAFTS_DIR / "2026-08-08-657-tos-draft.md"
PRIVACY_DRAFT = DRAFTS_DIR / "2026-08-08-657-privacy-draft.md"

LEGAL_PAGES = ("/privacy", "/tos", "/license", "/dpa", "/security")
# The five legal/security surfaces every footer must offer. Matched by PATH SUFFIX,
# not equality, and the reason is the #11762 split: the product pages live under
# `/tortoise`, so their footer links `/tortoise/license` and `/tortoise/security` —
# the same documents, one prefix deeper — while the app-origin pages name them
# ABSOLUTELY (`https://premiselabs.co/tortoise/license`) because a root-relative href
# on app.premiselabs.co is a 404 there (measured: `/license` answered 404 on the app
# origin before #11764). An equality match would have to encode all three shapes and
# would still red the next legitimate one.
FOOTER_LINK_HREFS = ("/privacy", "/tos", "/license", "/dpa", "/security")
FOOTER_SELECTOR = "footer, .legal-footer, .footer"
# The ABSOLUTE canonical Pricing Page URL (reviewer P2): the relative
# '/#pricing-section' form breaks on premiselabs.co, where '/' serves index.html
# with NO pricing content — the id="pricing-section" anchor exists only in
# product.html (served at '/tortoise' on the ONE marketing host via the
# middleware rewrite).
# Since epic #11762 the product page is SERVED at `premiselabs.co/tortoise` (the
# retired host 301s there), so the absolute canonical Pricing Page URL is this one.
PRICING_PAGE_URL = "https://premiselabs.co/tortoise#pricing-section"
FOOTER_PAGES = ("/self-hosted.html", "/faq")
APP_FOOTER_PAGES = ("/auth", "/signup")
# The crawl only walks pages the MARKETING origin serves with a final 200. The
# auth surface (/welcome, /signup, /auth, /invite-accept — the middleware's
# APP_ONLY set, plus /signin, which 301s same-origin to /auth first) leaves for
# the app origin, so crawling it would leave the local server for production.
CRAWL_PAGES = (
    "/self-hosted.html", "/docs.html",
    "/privacy", "/tos", "/license", "/dpa", "/security", "/faq", "/contact",
)

# ── Pinned canonical sentences (T1/T2 Step 2 — the authoritative set; ──────
#    changes only when the approved draft legitimately changes). All
#    assertions compare NORMALIZED (lowercase, tag/entity-stripped,
#    whitespace-collapsed) text, so canonical strings are lowercase here.
PINNED_CANONICAL = {
    "no-training": "we do not use your content or usage data to train ai models",
    "no-sale": "we do not sell your personal information",
    "sharing": "we share limited data with advertising/analytics providers as disclosed",
    "minimal-pii": "we do not intentionally collect sensitive personal information",
    "eligibility": "you must be at least 18 years old",
    "carve-outs": "statutory/gdpr liability, fraud, and willful misconduct are not capped by this limitation of liability section",
    "fees": "we may charge fees for the service based on a combination of subscription, usage-based (metered), and/or per-seat pricing, as defined by the pricing tiers published on the pricing page",
    # Qualified to "EU GDPR Art. 27" in #9486: the policy now DEFINES "the GDPR"
    # as the UK GDPR (plus the EU GDPR where relevant), so an unqualified
    # "GDPR Art. 27" would read as UK GDPR Art. 27 — which requires a UK
    # representative, not an EU one.
    "art27": "we are not currently established in the eu/eea. if we become subject to eu gdpr art. 27, we will designate and disclose an eu representative here.",
    "consent-banner": "you can give or withdraw consent at any time via the consent banner",
    "repo-state": "no analytics tools are currently deployed",
    "posthog-processor": "posthog is a data processor; data is stored in the united states",
    "planned-tools-conditional": "not deployed yet and may be activated with your consent; consent is managed via the consent banner",
    "ga4-gtm-deployed": "google analytics (ga4) — audience and product analytics (google llc), delivered through google tag manager",
    "gtm-consent-gated": "google tag manager itself is loaded only after consent",
    "purposes": "your email address and account information are used to deliver the service, respond to requests, and manage billing; usage data is used to improve the product",
    "art126": "we may request identity verification before acting on any request",
}

# ── Negation guards (cycle-4 P1-5 / P2-4, cycle-5 P1-3). ───────────────────
NO_TRAINING_GUARD = re.compile(
    r"may train|we train|to train our (ai )?models|train(ing)? (on|using) (your|user|customer)"
)
PRESENT_TENSE_GUARD = re.compile(r"we (use|collect|share|sell|process|retain|store|transfer)\b")

# Check #10(e): the expected-match subset = the SUBSET of pinned canonical
# sentences that actually match the guard regex (most canonical sentences
# contain "we do" and do NOT match — e.g. the sharing sentence does).
EXPECTED_GUARD_MATCHES = {
    m.group(0) for s in PINNED_CANONICAL.values() for m in PRESENT_TENSE_GUARD.finditer(s)
}

# Broad template-placeholder check (#10(d1)) and D4-shape check (#10(d2),
# entity RESOLVED at G-gate ② — the former [ENTITY TYPE, ...] placeholder
# must not appear; the free-tier placeholder is lowercase prose and never
# matches this uppercase-only regex).
PLACEHOLDER_RE = re.compile(r"\{\{|\$\{|<INSERT|TODO")
D4_SHAPE_RE = re.compile(r"\[[A-Z][A-Z ,]{8,}\]")
EFFECTIVE_DATE_RE = re.compile(r"effective date:\s*(?:yyyy-mm-dd|\d{4}-\d{2}-\d{2})")

# ── Normalizers ────────────────────────────────────────────────────────────


def _clean(text: str) -> str:
    """Lowercase, strip HTML tags/entities, collapse whitespace.

    Used for ALL content assertions — both sides of every comparison pass
    through this (the guard regexes are lowercase, so both sides normalize).
    Spaces introduced by tag-to-space stripping are collapsed before
    sentence punctuation so '...page</a>.' normalizes to '...page.'.
    """
    text = re.sub(r"<script.*?</script>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+([.,;:!?)\]])", r"\1", text)
    return text.strip().lower()


def _clean_md_line(text: str) -> str:
    """Strip markdown formatting from a single draft line (pre-normalization)."""
    text = re.sub(r"<!--.*?-->", " ", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\*(.+?)\*", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^#{1,6}\s*", "", text)
    text = re.sub(r"^\s*[-*+]\s+", "", text)
    text = re.sub(r"\(outline\s*[^)]*\)", " ", text)
    text = re.sub(r"[<>]", " ", text)
    return text


# ── HTML tag-balance gate (#10(f) — same mechanism as the T4 build gate) ──


class _BalanceParser(HTMLParser):
    """Stack-tracking parser: fails on mismatched closes, non-empty stack at
    EOF, or premature </html>/</body>. Void elements never push."""

    VOID = {"meta", "link", "br", "img", "input", "hr", "source"}  # noqa: RUF012

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.VOID:
            return  # never push void tags (product.html head uses slash-less <meta>/<link>)
        self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        pass  # self-closed <tag/> — never push

    def handle_endtag(self, tag: str) -> None:
        if tag in self.VOID:
            return
        if not self.stack:
            self.errors.append(f"closing </{tag}> with empty stack")
            return
        if tag in ("html", "body") and tag not in self.stack:
            self.errors.append(f"premature </{tag}> (document closed before remaining content)")
            return
        if self.stack[-1] != tag:
            self.errors.append(f"mismatched close </{tag}> vs stack top <{self.stack[-1]}>")
            return
        self.stack.pop()


def _assert_tag_balance(html_text: str) -> None:
    parser = _BalanceParser()
    parser.feed(html_text)
    parser.close()
    problems = list(parser.errors)
    if parser.stack:
        problems.append(f"unclosed tags at EOF: {parser.stack}")
    assert not problems, "HTML tag-balance failures: " + "; ".join(problems)


# ── Draft↔render fidelity helpers (#10(g)) ─────────────────────────────────

_SENTENCE_SPLIT = re.compile(r"(?<!\d)(?<=[.!?])\s+(?=[A-Z0-9\"'\u201c])")

# Document bodies start at these anchors (the meta/drafting-note sections
# before them are NOT rendered content).
DRAFT_BODY_ANCHORS = {
    "tos": (TOS_DRAFT, r"^## 1\. Definitions"),
    "privacy": (PRIVACY_DRAFT, r"^## Scope of this policy"),
}


def _draft_units(line: str) -> list[str]:
    """Normalized sentence units from one draft line. Bold lead-ins are kept
    as their own unit so heading-style lead-ins ('15.4 Eligibility (18+).')
    do not merge with the following sentence in the rendered text."""
    parts = re.split(r"\*\*(.+?)\*\*", line)
    units: list[str] = []
    for i, part in enumerate(parts):
        if not part.strip():
            continue
        cleaned = _clean(_clean_md_line(part))
        if not cleaned:
            continue
        if i % 2 == 1:  # bold segment — single unit
            units.append(cleaned)
        else:
            units.extend(_SENTENCE_SPLIT.split(cleaned))
    return units


def _is_draft_placeholder(unit: str) -> bool:
    """Placeholder forms resolved at build (G-gate resolutions + the pinned
    effective-date forms) — exempt from verbatim containment."""
    return (
        "[effective date" in unit
        or "[jurisdiction of residence to be confirmed" in unit
        or "[free-tier usage limits to be published]" in unit
    )


def _is_antiphrase(unit: str) -> bool:
    """The one draft sentence the renderer intentionally reworded to satisfy
    the anti-phrase guard (P2-4) — the CCPA opt-out lead sentence. The rest
    of that sentence ('because no sale occurs...') IS contained."""
    return "do not sell or share" in unit


def _draft_body_lines(draft_path: Path, anchor: str) -> list[str]:
    raw = draft_path.read_text(encoding="utf-8")
    m = re.search(anchor, raw, flags=re.M)
    assert m, f"draft anchor not found in {draft_path}"
    return [line for line in raw[m.start():].splitlines() if line.strip()]


# ── Local instrumentation scan (#10(c1) repo-state IFF) ────────────────────


def _scan_instrumentation_markers() -> list[str]:
    """Scan the local website/ tree (excl. apps/) for analytics/consent
    instrumentation markers — the shared consent.js module (#658) and any
    page that loads it. The privacy page's repo-state sentence must match
    the ACTUAL local state (IFF by construction)."""
    markers: list[str] = []
    files = sorted(WEBSITE_DIR.glob("*.html")) + sorted(WEBSITE_DIR.glob("*.js"))
    for f in files:
        text = f.read_text(encoding="utf-8", errors="replace")
        if re.search(
            r"<script[^>]*src=[\"']https?://(js\.posthog\.com|connect\.facebook\.net|www\.googletagmanager\.com)",
            text, re.I,
        ):
            markers.append(f"{f.name}: analytics script tag")
        if re.search(r"<script[^>]*src=[\"']/consent\.js", text, re.I):
            markers.append(f"{f.name}: consent.js script tag")
        if re.search(r"posthog\.init\(|fbq\(|gtag\(", text, re.I):
            markers.append(f"{f.name}: analytics init call")
        if re.search(r"googletagmanager\.com/gtm\.js", text, re.I):
            markers.append(f"{f.name}: GTM container loader (gtm.js)")
        if re.search(r"id=[\"']consent-banner|klaro|consent_manager|data-consent", text, re.I):
            markers.append(f"{f.name}: consent-banner markup")
    return markers


# ── Page helpers ───────────────────────────────────────────────────────────


def _goto(page: Page, url: str, status: int = 200) -> str:
    """Fetch ``url`` and assert its status, retrying once on a mismatch.

    This suite runs against LIVE production post-deploy, where a transient 5xx or a
    stale edge response is not a defect — the external-crawl check below retries for
    the same reason. Without this, the two unconditional production assertions added
    for #3950 could redden the post-deploy job on a blip (review finding, #3962).

    A transient navigation TIMEOUT is retried the same way. `page.goto` raises
    `TimeoutError` before it can report a status, so the status retry below never
    saw the flake that reddened `test_company_root_links_to_the_blog` in #8384
    (the same SHA passed on the prior run); the helper's contract is "one retry
    on a transient failure", and a hang is one.

    A transient navigation ERROR is retried the same way, and for the same
    reason (#13096). `page.goto` raises `playwright.sync_api.Error` when the
    navigation never produced a status at all — `net::ERR_NETWORK_CHANGED` means
    the OS reported a network change while Chromium's request was in flight,
    which a runner's ephemeral networking does routinely, and it reddened this
    suite's REQUIRED `legal-e2e` context on #13096 while the same commit's
    neighbours passed. That is the same class as the hang: no page was served,
    so there is no status to assert and nothing here to call a defect. Catching
    only `TimeoutError` made "one retry on a transient failure" true for one
    transient shape and false for the other.

    The retry is bounded at one and the error is RE-RAISED when the retry does
    not clear it, so a genuine navigation failure still fails with its real
    reason (`net::ERR_*`, Chromium's own message) instead of a bare "produced no
    response" that hides what happened.
    """
    resp = None
    last_exc: PlaywrightError | None = None
    for attempt in range(2):  # one retry — the docstring above is the contract
        last_exc = None
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        except PlaywrightTimeoutError:  # a hang: retried, then "no response"
            resp = None
        except PlaywrightError as exc:  # a failed navigation: retried, then re-raised
            resp, last_exc = None, exc
        if attempt == 0 and (resp is None or resp.status != status):
            continue
        break
    if last_exc is not None:
        raise last_exc
    assert resp is not None, f"{url} produced no response"
    assert resp.status == status, f"{url} returned {resp.status} (expected {status})"
    return page.content()


def _app_url(path: str) -> str:
    """Absolute URL on the APP origin for an #4054 auth-surface path.

    Fails (never silently falls back to BASE_URL): the marketing origin only
    301s these paths to the app origin, so a missing APP_BASE_URL would send the
    assertion to deployed production.
    """
    if not APP_BASE_URL:
        pytest.fail(
            "APP_BASE_URL is not set — /auth, /signup, /welcome and "
            "/invite-accept are served by the app origin since #4054 and the "
            "marketing origin only 301s to it. Set APP_BASE_URL to the app "
            "origin (local: the dashboard `wrangler pages dev dist` server, "
            "e.g. http://127.0.0.1:8790); without it these assertions would "
            "follow the 301 into deployed production."
        )
    return APP_BASE_URL + path


def _body_text_clean(page: Page) -> str:
    return _clean(page.evaluate("document.body.innerText"))


def _footer_href_matches(hrefs, wanted: str) -> bool:
    """Does any footer href point at `wanted`, in any of the shapes #11762 creates?

    `/license`, `/tortoise/license` and `https://premiselabs.co/tortoise/license`
    are the SAME document; which spelling is correct depends on the origin serving
    the page. Path suffix accepts all three without accepting a different page.
    """
    for href in hrefs:
        path = urlsplit(href).path if "//" in href else href
        if path == wanted or path.endswith(wanted):
            return True
    return False


def _footer_links_present(content: str) -> None:
    """Raw-HTML half (tortoise-host / crawl tests, no live page): the five
    legal/security hrefs appear in the served document."""
    hrefs = re.findall(r'href="([^"]+)"', content)
    for href in FOOTER_LINK_HREFS:
        assert _footer_href_matches(hrefs, href), f"footer link {href} missing"


def _has_blog_entry(content: str) -> bool:
    """True when the served HTML carries an ANCHOR into the blog (#3950).

    Uses the SAME rule the static guard uses — `blog_entry_hrefs`, which is
    `extract_anchor_hrefs` plus `is_blog_entry`, both in `tests/_html_links.py`.
    That is not a stylistic preference: an earlier revision of this helper
    scanned the raw document, so a commented-out or `<script>`-only anchor
    satisfied the production check while the static guard correctly reported the
    link as lost — and no test could catch the divergence, because importing this
    module runs its module-level `pytest.skip`. The PREDICATE is shared for the
    same reason: while each layer owned a copy, the two could disagree about
    which hrefs count, with the same undetectability.

    `href="/blog"` (the index) and `/blog/<slug>` (a post — its own nav links
    back) both count. A root-relative href is accepted as written; an absolute
    one must name a host the site owns, so `premiselabs.co/blog` (where the blog
    is SERVED since #11762) counts while a typo'd or third-party host does not. And
    because the extractor reads anchors, a `<link rel="prefetch">` is not a way
    in.
    """
    return bool(blog_entry_hrefs(content))


# ═══════════════════════════════════════════════════════════════════════════
# #1 privacy 200 + negation-safe block
# ═══════════════════════════════════════════════════════════════════════════


def test_privacy_200_and_negation_safe_block(page: Page) -> None:
    """GET /privacy → 200; canonical no-training / no-sale / minimal-PII
    commitments with negation guards; anti-phrase ABSENT."""
    content = _goto(page, BASE_URL + "/privacy")
    body = _clean(content)

    # No-training: canonical sentence present AND no positive-training pattern.
    assert PINNED_CANONICAL["no-training"] in body
    assert not NO_TRAINING_GUARD.search(body), "training-positive phrasing found on /privacy"

    # No-sale co-occurrence: both sentences must be present.
    assert PINNED_CANONICAL["no-sale"] in body
    assert "we share limited data with advertising/analytics providers" in body

    # Minimal-PII pair.
    assert "do not intentionally collect" in body
    assert "sensitive personal information" in body

    # Keywords (plan #1): meta, processor, one month, sharing.
    for kw in ("meta", "processor", "one month", "sharing"):
        assert kw in body, f"missing keyword {kw!r} on /privacy"

    # Anti-phrase (P2-4): the CCPA link label does not ship this release.
    assert "do not sell or share" not in body


# ═══════════════════════════════════════════════════════════════════════════
# #2 tos 200 + negation-safe block + eligibility + carve-outs + fees
# ═══════════════════════════════════════════════════════════════════════════


def test_tos_200_and_negation_safe_block(page: Page) -> None:
    """GET /tos → 200; same negation-safe commitments + Business Source
    License boundary + Delaware + liability + DPA + 18+ eligibility + CSA §8
    carve-outs + dollar guard == 1 ($5M AUG) + fee-clause keywords."""
    content = _goto(page, BASE_URL + "/tos")
    body = _clean(content)

    for kw in ("business source license", "delaware", "liability", "dpa"):
        assert kw in body, f"missing keyword {kw!r} on /tos"

    # Same negation-safe block as /privacy.
    assert PINNED_CANONICAL["no-training"] in body
    assert not NO_TRAINING_GUARD.search(body), "training-positive phrasing found on /tos"
    assert PINNED_CANONICAL["no-sale"] in body
    assert "we share limited data with advertising/analytics providers" in body
    assert "do not intentionally collect" in body
    assert "sensitive personal information" in body

    # Eligibility (P2-1): pinned canonical sentence verbatim + visible "18+"
    # marker — never bare "18"/"age" (vacuous: "age" is a substring of "usage").
    assert PINNED_CANONICAL["eligibility"] in body
    assert "18+" in body

    # Anti-phrase absent.
    assert "do not sell or share" not in body

    # CSA §8 carve-outs co-occurrence (cycle-5 P2-5).
    assert "willful misconduct" in body
    assert "not capped" in body
    assert PINNED_CANONICAL["carve-outs"] in body

    # Dollar guard (cycle-4 P1-4, pinned == 1 at cycle-5 P2-2): the sole
    # allowed occurrence is the "$5M" AUG threshold in the license-boundary
    # section — never 0, never more.
    assert len(re.findall(r"\$[0-9]", body)) == 1, "tos body must contain exactly one $N figure ($5M AUG)"

    # Fee clause (G-gate ⑥ LOCKED): canonical sentence + mechanics keywords.
    assert PINNED_CANONICAL["fees"] in body
    assert "30 days" in body and "renewal" in body, "price-change notice mechanics missing"
    assert "non-refundable" in body


def test_tos_pricing_page_hyperlink_resolves(page: Page) -> None:
    """The 'Pricing Page' phrase must be HYPERLINKED (never bare text) with the
    ABSOLUTE canonical URL https://premiselabs.co/tortoise#pricing-section
    (reviewer P2: the relative '/#pricing-section' form breaks on premiselabs.co,
    where '/' serves index.html with NO pricing content — the anchor exists
    only in product.html). The fragment target must EXIST in the served
    product page content — that half is gated and lives in
    test_pricing_page_fragment_exists_on_tortoise_host (a stale tortoise DNS
    must never red this post-deploy job; the /tos href half here is the
    unconditional green signal, #657)."""
    _goto(page, BASE_URL + "/tos")
    anchors = page.evaluate(
        """() => [...document.querySelectorAll('a')]
              .filter(a => a.textContent.includes('Pricing Page'))
              .map(a => ({ text: a.textContent.trim(), href: a.getAttribute('href'), abs: a.href }))"""
    )
    assert anchors, "no anchor with 'Pricing Page' link text found on /tos"
    for a in anchors:
        assert a["href"] and a["href"] != "#", f"Pricing Page href is not resolvable: {a}"
        assert a["href"] == PRICING_PAGE_URL, (
            f"Pricing Page href must be the absolute canonical URL {PRICING_PAGE_URL!r} "
            f"(the relative '/#pricing-section' form breaks on premiselabs.co), got {a['href']!r}"
        )


@TORTOISE_HOST_SKIP
def test_pricing_page_fragment_exists_on_tortoise_host(page: Page) -> None:
    """TORTISE-HOST half of the pricing-fragment assertion (see
    test_tos_pricing_page_hyperlink_resolves): the fragment target must
    actually exist in the product page the tortoise host serves at '/'. Gated
    — a stale tortoise DNS defers to T8 production (green-with-annotation)."""
    t_host = urlsplit(TORTISE_HOST).hostname or "tortoise.premiselabs.co"
    t_spoof = t_host if t_host.startswith("tortoise.") else "tortoise.premiselabs.co"
    product = page.request.get(TORTISE_HOST + "/", headers={"Host": t_spoof}, timeout=15_000).text()
    assert 'id="pricing-section"' in product, \
        "served product page is missing the id=\"pricing-section\" anchor — the Pricing Page href would break"
    assert "Accelerated recall" in product and "Ingest" in product, \
        "served product page is missing the Option B pricing tier/capacity data"


# ═══════════════════════════════════════════════════════════════════════════
# #3 /license + /dpa 200 (both REQUIRED — G-gate ③/⑨ LOCKED)
# ═══════════════════════════════════════════════════════════════════════════


def test_license_and_dpa_serve_200(page: Page) -> None:
    """/license and /dpa both return 200 with substantive content. Both ship
    unconditionally (G-gate ③/⑨ LOCKED 2026-08-08) — no skip-if-not-shipped
    marker. The dollar guard does NOT apply to /license (unguarded by design)."""
    content = _goto(page, BASE_URL + "/license")
    body = _clean(content)
    assert len(body) > 500, "/license renders an empty shell"
    assert "business source license" in body
    assert "not legal advice" in body, "license page must carry the not-legal-advice line"

    content = _goto(page, BASE_URL + "/dpa")
    body = _clean(content)
    assert len(body) > 500, "/dpa renders an empty shell"
    assert "data processing agreement" in body or "processor" in body


# ═══════════════════════════════════════════════════════════════════════════
# #4 footer link presence (cycle-5 P1-1: split — BASE_URL half unconditional)
# ═══════════════════════════════════════════════════════════════════════════


def test_footer_legal_links_on_all_site_pages(page: Page) -> None:
    """UNCONDITIONAL half: the five legal/security links are present in the
    FOOTER element on every page in FOOTER_PAGES (self-hosted, faq) AND
    APP_FOOTER_PAGES (/auth, /signup — the app origin's pages, #4054)
    (G-gate ⑨ link set: Privacy · Terms · License · DPA ·
    Security — all five ship, no conditional). Scoped to the footer element
    via a real locator (footer, .legal-footer, .footer) — not page-wide
    (#3501 dropped /welcome from this set: it redirects to /auth, which is
    already here, so including it only re-tested /auth's footer; /signin left
    for the same reason).
    substring checks (reviewer P3-5a).

    #4054 split: the auth pages are rendered by the APP origin and reached on
    the marketing origin only by a 301, so they are asserted there (this test
    used to follow that 301 into deployed production).
    """
    for url in [BASE_URL + p for p in FOOTER_PAGES] + [
        _app_url(p) for p in APP_FOOTER_PAGES
    ]:
        _goto(page, url)
        footer = page.locator(FOOTER_SELECTOR).first
        expect(footer).to_be_visible()
        hrefs = footer.evaluate(
            "el => [...el.querySelectorAll('a[href]')].map(a => a.getAttribute('href'))"
        )
        for href in FOOTER_LINK_HREFS:
            assert _footer_href_matches(hrefs, href), (
                f"footer link {href} missing on {url} (footer hrefs: {hrefs})")


@TORTOISE_HOST_SKIP
def test_tortoise_host_footer_half(page: Page) -> None:
    """TORTISE-HOST half: the product host now 301s its root onto the ONE
    marketing host (#11762), so this asserts BOTH the redirect and that the
    canonical page a visitor lands on carries the product footer.

    Runs only when TORTISE_HOST_CHECK == 1 (stale-DNS runs skip, never red)."""
    host = urlsplit(TORTISE_HOST).hostname or "tortoise.premiselabs.co"
    spoof = host if host.startswith("tortoise.") else "tortoise.premiselabs.co"
    resp = page.request.get(TORTISE_HOST + "/", headers={"Host": spoof},
                            timeout=15_000, max_redirects=0)
    assert resp.status == 301, (
        f"tortoise host root returned {resp.status} (expected a 301 to the canonical "
        "product URL since #11762 — the product host serves nothing itself)"
    )
    assert resp.headers.get("location") == "https://premiselabs.co/tortoise", (
        f"tortoise root redirects to {resp.headers.get('location')!r}"
    )
    # The canonical target, read same-origin (BASE_URL is the company host in a
    # production run) so this half never depends on tortoise DNS.
    body = _goto(page, BASE_URL + "/tortoise")
    _assert_serves_product(body, "the canonical product URL (footer half)")
    _footer_links_present(body)


# ── #3950: the blog is live but was unreachable — pin the SERVED entry points ──
# These belong here (not only in the static guard) because the tortoise root is
# served by `functions/_middleware.ts`, which fetches `/product.html`: the served
# markup is Function-produced, so a repo-side assertion cannot prove what a
# visitor receives. This suite runs against production post-deploy.


def test_company_root_links_to_the_blog(page: Page) -> None:
    """UNCONDITIONAL half (#3950): the company root must offer the blog.

    `premiselabs.co/` serves `index.html`, which had no blog link at all. Asserted
    on the SERVED page — "the link exists in the repo" is not the property; the
    property is that a visitor can reach it.
    """
    body = _goto(page, BASE_URL + "/")
    assert _has_blog_entry(body), (
        "premiselabs.co/ carries no /blog entry point (#3950): the blog is live but "
        "unreachable when nothing links it. Add the absolute "
        "https://premiselabs.co/blog to index.html's footer bar."
    )


@TORTOISE_HOST_SKIP
def test_tortoise_root_links_to_the_blog(page: Page) -> None:
    """TORTISE-HOST half (#3950): the page the owner actually complained about.

    The product host's root is now a 301 onto `premiselabs.co/tortoise` (#11762), so
    the SERVED landing page is the canonical one — that is where the blog entry
    point is asserted. Gated by TORTISE_HOST_CHECK exactly like the footer half —
    a stale-DNS run skips (green-with-annotation), never reddens.
    """
    host = urlsplit(TORTISE_HOST).hostname or "tortoise.premiselabs.co"
    spoof = host if host.startswith("tortoise.") else "tortoise.premiselabs.co"
    resp = page.request.get(TORTISE_HOST + "/", headers={"Host": spoof},
                            timeout=15_000, max_redirects=0)
    assert resp.status == 301, (
        f"tortoise host root returned {resp.status} (expected a 301, #11762)"
    )
    body = _goto(page, BASE_URL + "/tortoise")
    _assert_serves_product(body, "the canonical product URL (blog entry point)")
    assert _has_blog_entry(body), (
        "the canonical product page carries no /blog entry point (#3950) — this is the "
        "page the owner reported as unreachable. It must offer the blog in the hero's "
        "secondary-link row (above the fold) and in the footer."
    )


# ═══════════════════════════════════════════════════════════════════════════
# #5 cross-host
# ═══════════════════════════════════════════════════════════════════════════


def test_company_host_legal_pages_redirect_to_tortoise(page: Page) -> None:
    """The ONE marketing host (#11762) — where each surface answers on
    premiselabs.co, split by ORIGIN in #4054.

    Epic #11762 INVERTED the 2026-08-17 consolidation: `premiselabs.co` is now the
    only marketing host, so this test answers three different questions about the
    same paths rather than one question about one set.

      - the PRODUCT set (docs, FAQ, security, self-hosted, license,
        design-partners-intro, investors) lives UNDER `/tortoise`, so the company
        host 301s the bare paths there;
      - the pages that govern the BUSINESS (privacy, tos, dpa) stay at the ROOT and
        are SERVED here — they are NOT redirected any more;
      - `/signin` is an alias for an app-origin page, so it resolves there in ONE
        hop (it is deliberately NOT moved under `/tortoise`, which would give it a
        second, wrong canonical).

    APP_ONLY (auth, signup, welcome, invite-accept) moved to the APP origin — the
    BFF and the three pages it serves live in the `tortoise-dashboard` project — so
    those 301 to app.premiselabs.co on EVERY host, unchanged by the host move.

    Redirect targets are constants, so this is safe on stale-DNS runs. Local dev /
    *.pages.dev previews keep the pass-through for the product set (not indexed; the
    suite runs against a dev server).
    """
    prod_company = urlsplit(BASE_URL).hostname == "premiselabs.co"
    # `/aviso-privacidad` is NOT here: it is retired (#9486) and 301s to /privacy —
    # `test_retired_aviso_redirects_to_privacy` pins that hop.
    product_set = ("/docs", "/faq", "/security", "/self-hosted", "/license",
                   "/design-partners-intro", "/investors")
    legal_at_root = ("/privacy", "/tos", "/dpa")
    app_only = ("/auth", "/signup", "/welcome", "/invite-accept")

    for path in product_set + legal_at_root + app_only + ("/signin",):
        r = page.request.get(BASE_URL + path, timeout=15_000, max_redirects=0)
        location = r.headers.get("location")
        if path in app_only:
            # 301 on EVERY host (#4054) — the asset is not in this project.
            assert r.status == 301, f"{path} on {BASE_URL} → {r.status} (expected 301)"
            expected = "https://app.premiselabs.co" + path
            assert location == expected, (
                f"{path} redirects to {location!r} (expected {expected})"
            )
        elif path == "/signin":
            if prod_company:
                # One hop to the app origin: the legacy alias points at `/auth`,
                # which IS an app-origin page. Never under `/tortoise`.
                assert r.status == 301, f"/signin on {BASE_URL} → {r.status} (expected 301)"
                assert location == "https://app.premiselabs.co/auth", (
                    f"/signin redirects to {location!r} (expected the app origin's /auth)"
                )
            else:
                # Dev/preview: `_redirects` answers same-origin, as before.
                assert r.status == 301, f"/signin on {BASE_URL} → {r.status} (expected 301)"
                assert location == "/auth", f"/signin redirects to {location!r} (expected '/auth')"
        elif prod_company and path in product_set:
            assert r.status == 301, f"{path} on premiselabs.co → {r.status} (expected 301)"
            # Pin the raw Location verbatim — the middleware deterministically
            # strips trailing slashes and normalizes `.html`, so a regression would
            # emit a non-canonical URL (a second hop) instead of the exact target.
            expected = "https://premiselabs.co/tortoise" + path
            assert location == expected, (
                f"{path} redirects to {location!r} (expected {expected})"
            )
        elif prod_company and path in legal_at_root:
            # SERVED at the company ROOT (#11762: they govern the business, not the
            # product). A 301 here would mean the inversion regressed.
            assert r.status == 200, (
                f"{path} on premiselabs.co → {r.status} (expected 200: the legal pages "
                "live at the company ROOT since #11762, they are not redirected)"
            )
        else:
            assert r.status == 200, (
                f"{path} on {BASE_URL} → {r.status} (expected 200 dev pass-through)"
            )


def test_retired_aviso_redirects_to_privacy(page: Page) -> None:
    """#9486: the Spanish LFPDPPP notice is RETIRED — every URL shape 301s to
    /privacy, and none 404s.

    The controller's jurisdiction of residence is the United Kingdom, so a
    Mexican LFPDPPP notice has no basis (and asserting one alongside a UK GDPR
    policy is a false statement, not a harmless extra). The file is gone, but a
    retired legal route still has inbound links in archived copies of the site,
    search results and old contract correspondence — so all THREE shapes are
    pinned. `/aviso-privacidad/` and `/aviso-privacidad.html` were separately
    reachable URLs before the retirement, and pinning only the bare path would
    let either of them start returning a 404 unnoticed.

    The FIRST hop is asserted on every host; the terminal hop is gated by
    TORTISE_HOST_CHECK on a production company-host run, because following the
    chain lands on the tortoise host (see the in-test comment).
    """
    prod_company = urlsplit(BASE_URL).hostname == "premiselabs.co"
    # On the COMPANY host the middleware normalizes the `.html` away and strips
    # the trailing slash, so all three shapes consolidate to this ONE canonical
    # path; on every other host it passes through and `_redirects` answers each
    # shape separately.
    consolidated = TORTISE_HOST + "/aviso-privacidad"
    # Exact accepted first hops — a bare `endswith("/privacy")` would also accept
    # `https://anything.example/privacy`.
    privacy_hops = {"/privacy", TORTISE_HOST + "/privacy"}
    for path in ("/aviso-privacidad", "/aviso-privacidad/", "/aviso-privacidad.html"):
        r = page.request.get(BASE_URL + path, timeout=15_000, max_redirects=0)
        assert r.status == 301, f"{path} on {BASE_URL} → {r.status} (expected a 301)"
        location = r.headers.get("location") or ""
        # TWO legitimate first hops, and the assertion accepts exactly those two
        # rather than "anything that ends in /privacy":
        #   · the `_redirects` rule answered → lands on /privacy;
        #   · the company host consolidated to the canonical host first (the
        #     middleware's canonical-host entry is deliberately KEPT) → the
        #     canonical PATH, whose own next hop is /privacy.
        assert location in privacy_hops or location == consolidated, (
            f"{path} redirects to {location!r} — expected one of "
            f"{sorted(privacy_hops)} or {consolidated}"
        )
        # …and the chain terminates on the actual policy, not a loop or a 404.
        # FOLLOWING the chain crosses into the tortoise host on a production run,
        # which is exactly what TORTISE_HOST_CHECK owns (#1151/#1190: an
        # unguarded tortoise-host assertion reds verify-legal on every deploy
        # whose DNS has not propagated). The first-hop half above stays
        # unconditional — its accepted targets are constants.
        if prod_company and not TORTISE_HOST_CHECK:
            continue
        final = page.request.get(BASE_URL + path, timeout=15_000)
        assert final.status == 200, f"{path} resolved to {final.status}, not 200"
        final_url = urlsplit(final.url)
        assert final_url.path.rstrip("/") == "/privacy", (
            f"{path} terminated at {final.url!r} — expected the PATH /privacy "
            f"(a suffix match would also accept https://anywhere.example/privacy)"
        )
        assert "Privacy Policy" in final.text(), (
            f"{path} does not land on the Privacy Policy"
        )


@TORTOISE_HOST_SKIP
def test_cross_host_privacy_and_tos_200(page: Page) -> None:
    """The legal pages are canonical on the COMPANY host now (#11762), so the
    product host 301s them there and THEY 200 at the company root."""
    for path in ("/privacy", "/tos"):
        resp = page.request.get(TORTISE_HOST + path, timeout=15_000, max_redirects=0)
        assert resp.status == 301, (
            f"{path} on {TORTISE_HOST} returned {resp.status} (expected a 301 onto the "
            "company host — legal governs the business, so it landed at the ROOT)"
        )
        assert resp.headers.get("location") == "https://premiselabs.co" + path, (
            f"{path} redirects to {resp.headers.get('location')!r}"
        )
    for path in ("/privacy", "/tos"):
        served = page.request.get(BASE_URL + path, timeout=15_000)
        assert served.status == 200, f"{path} on {BASE_URL} returned {served.status}"
        assert PINNED_CANONICAL["no-training"] in _clean(served.text())


# ═══════════════════════════════════════════════════════════════════════════
# #6 middleware regression (pinned root markers, P2-2)
# ═══════════════════════════════════════════════════════════════════════════


@TORTOISE_HOST_SKIP
def test_middleware_root_rewrites(page: Page) -> None:
    """The product host's root is a 301 onto the ONE marketing host (#11762);
    premiselabs.co/ serves the index marker; premiselabs.co/tortoise serves the
    product marker.

    Host spoofing drives the middleware branch (browsers forbid setting Host on
    navigations, so the raw request API is used)."""
    t_host = urlsplit(TORTISE_HOST).hostname or "tortoise.premiselabs.co"
    t_spoof = t_host if t_host.startswith("tortoise.") else "tortoise.premiselabs.co"
    r = page.request.get(TORTISE_HOST + "/", headers={"Host": t_spoof},
                         timeout=15_000, max_redirects=0)
    assert r.status == 301, (
        f"tortoise root returned {r.status} (expected a 301 onto premiselabs.co/tortoise, "
        "#11762 — the product host serves no page of its own)"
    )
    assert r.headers.get("location") == "https://premiselabs.co/tortoise", (
        f"tortoise root redirects to {r.headers.get('location')!r}"
    )

    b_host = urlsplit(BASE_URL).hostname or "premiselabs.co"
    b_spoof = b_host if b_host.endswith("premiselabs.co") else "premiselabs.co"
    r2 = page.request.get(BASE_URL + "/", headers={"Host": b_spoof}, timeout=15_000)
    assert r2.status == 200
    _assert_serves_company(r2.text(), "premiselabs root (middleware rewrite)")

    # The rewrite that makes every 301 above land on a 200 in the SAME deploy.
    r3 = page.request.get(BASE_URL + "/tortoise", headers={"Host": b_spoof}, timeout=15_000)
    assert r3.status == 200, f"premiselabs.co/tortoise returned {r3.status}"
    _assert_serves_product(r3.text(), "premiselabs.co/tortoise (product rewrite)")


def test_product_route_blocked_on_company_host(page: Page) -> None:
    """The product page has ONE canonical URL (#11762): `/product` and
    `/product.html` are duplicates of it and must CONSOLIDATE onto `/tortoise`
    rather than render a second copy at a second URL — the property the old 404
    protected, expressed as a 301 now that the page is served here.

    UNCONDITIONAL: the target is a constant, so this is safe on stale-DNS runs.

    ⛔ THE SCHEME IS ASSERTED ONLY WHERE THE DEPLOYMENT ANSWERS IT (#12052).
    This is the ONE redirect in the map whose target is on the SAME host as the
    request, and `wrangler pages dev` NORMALIZES a same-origin absolute
    `Location` to the request's own scheme — measured on this job's own preview
    at `origin/main` (`500242fac6`), Host-spoofed `premiselabs.co`:

        GET /product     → Location: http://premiselabs.co/tortoise    (rewritten)
        GET /signin      → Location: https://app.premiselabs.co/auth   (untouched)

    The second row is why the cross-host assertions elsewhere in this file need
    no such carve-out: only a SAME-origin absolute is rewritten, and only the
    local preview's scheme (`http`) differs from production's. So the preview
    pins the CONSOLIDATION TARGET (host + path, which is the property this test
    exists for) and a real company-host run additionally pins the exact https
    string. Asserting `== "https://…"` unconditionally reds `legal-e2e` on every
    PR from a local preview while production answers correctly.

    ⛔ The scheme is NOT left ungraded by that carve-out: the SAME redirect is
    driven through the real `onRequest` in-process — no dev proxy in the path —
    and pinned to the exact `https://premiselabs.co/tortoise` by
    `tests/test_oauth_stray_code_refusal.py::test_a_company_host_product_request_is_REFUSED_not_404d`
    (:309). That file sits on the `onboarding` surface (`config/ci-surfaces.yml`), so it runs for
    every diff that can BREAK the redirect rather than literally on every PR — the unconditional
    grading of this row on every PR is the `legal-e2e` step added for the offline harness. This test keeps what only a served deploy can answer."""
    b_host = urlsplit(BASE_URL).hostname or "premiselabs.co"
    b_spoof = b_host if b_host.endswith("premiselabs.co") else "premiselabs.co"
    prod_company = urlsplit(BASE_URL).hostname == "premiselabs.co"
    for path in ("/product", "/product.html"):
        r = page.request.get(BASE_URL + path, headers={"Host": b_spoof},
                             timeout=15_000, max_redirects=0)
        assert r.status == 301, (
            f"{path} on premiselabs.co → {r.status} (expected a 301 to /tortoise — a "
            "200 here means the product page is reachable at two URLs again)"
        )
        location = r.headers.get("location") or ""
        if prod_company:
            assert location == "https://premiselabs.co/tortoise", (
                f"{path} redirects to {location!r}"
            )
            continue
        # Local preview: accept the dev-normalized absolute OR `_redirects`'
        # same-origin relative form, and pin host+path either way — a bare
        # `endswith("/tortoise")` would also accept any other host.
        parsed = urlsplit(location)
        target_path = parsed.path if parsed.netloc else location
        assert (parsed.hostname in (None, "premiselabs.co")
                and target_path == "/tortoise"
                and not parsed.query), (
            f"{path} redirects to {location!r} — expected one unit of "
            "consolidation onto premiselabs.co/tortoise (a query string, a "
            "second host, or an extra hop is a second URL)"
        )


@TORTOISE_HOST_SKIP
def test_product_served_on_tortoise_host(page: Page) -> None:
    """TORTISE-HOST half: the product host 301s onto the canonical product URL
    (#11762), and that URL SERVES the product page in the same deploy — the
    property that keeps the 301 map safe, since a 301 is browser-persistent.

    Gated — stale tortoise DNS defers to the post-deploy run."""
    t_host = urlsplit(TORTISE_HOST).hostname or "tortoise.premiselabs.co"
    t_spoof = t_host if t_host.startswith("tortoise.") else "tortoise.premiselabs.co"
    r_t = page.request.get(TORTISE_HOST + "/", headers={"Host": t_spoof},
                           timeout=15_000, max_redirects=0)
    assert r_t.status == 301, (
        f"tortoise root returned {r_t.status} (expected a 301 onto the canonical "
        "product URL)"
    )
    assert r_t.headers.get("location") == "https://premiselabs.co/tortoise", (
        f"tortoise root redirects to {r_t.headers.get('location')!r}"
    )
    canonical = page.request.get("https://premiselabs.co/tortoise", timeout=15_000)
    assert canonical.status == 200, (
        f"the 301's target returned {canonical.status} — every redirect in the map must "
        "land on a 200 in the same deploy"
    )
    _assert_serves_product(canonical.text(), "the canonical product URL")


# ═══════════════════════════════════════════════════════════════════════════
# #7 same-viewport acceptance + DOM parentage + mocked clicks
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("viewport", [(1280, 720), (375, 667)])
def test_signup_acceptance_same_viewport(page: Page, viewport: tuple[int, int]) -> None:
    """The acceptance statement is visible in the SAME viewport as the four
    provider options — bounding-box assertion, not mere DOM presence
    (S1 / scope §5.7 #7). The email submit lives in the on-demand modal
    (#1494), so the co-visible set is the acceptance line + the option
    buttons."""
    width, height = viewport
    page.set_viewport_size({"width": width, "height": height})
    _goto(page, _app_url("/signup"))

    accept = page.locator(".legal-accept")
    expect(accept).to_be_visible()

    # Pinned statement text (T5 Step 4, normalized).
    text = _clean(accept.inner_text())
    assert "by creating an account, you agree to the" in text
    assert "terms of service" in text and "privacy policy" in text

    # The four options are all present and visible.
    for btn_id in ("btn-github", "btn-google", "btn-apikey", "btn-email"):
        expect(page.locator("#" + btn_id)).to_be_visible()

    boxes = page.evaluate(
        """() => {
            const r = (sel) => {
                const b = document.querySelector(sel).getBoundingClientRect();
                return {x: b.x, y: b.y, w: b.width, h: b.height};
            };
            return {acc: r('.legal-accept'), prov: r('.providers'),
                    email: r('#btn-email'), apikey: r('#btn-apikey')};
        }"""
    )

    def in_viewport(b: dict) -> bool:
        return b["x"] >= 0 and b["y"] >= 0 and b["x"] + b["w"] <= width and b["y"] + b["h"] <= height

    def x_overlap(a: dict, b: dict) -> bool:
        return min(a["x"] + a["w"], b["x"] + b["w"]) - max(a["x"], b["x"]) > 0

    # Acceptance + options + the modal-launching buttons fully visible together.
    assert all(in_viewport(boxes[k]) for k in ("acc", "prov", "email", "apikey")), \
        f"acceptance not co-visible with options at {width}x{height}: {boxes}"
    # Same visible column (shared x-range) with the neighbours.
    assert x_overlap(boxes["acc"], boxes["prov"]) and x_overlap(boxes["acc"], boxes["email"])


def test_signup_acceptance_dom_structure(page: Page) -> None:
    """DOM parentage (P1-2): .legal-accept is a SIBLING of .providers,
    PRECEDES <form id="email-form"> in document order, and is NOT a
    descendant of the form. Links resolve to /tos and /privacy — asserted as
    the DESTINATION (host + path), see the pin below."""
    _goto(page, _app_url("/signup"))

    struct = page.evaluate(
        """() => {
            const acc = document.querySelector('.legal-accept');
            const prov = document.querySelector('.providers');
            const form = document.querySelector('#email-form');
            const order = new Map([...document.querySelectorAll('*')].map((el, i) => [el, i]));
            return {
                siblingOfProviders: acc && prov && acc.parentElement === prov.parentElement,
                precedesForm: acc && form && order.get(acc) < order.get(form),
                notInForm: acc && form && !form.contains(acc),
            };
        }"""
    )
    assert struct["siblingOfProviders"], ".legal-accept is not a sibling of .providers"
    assert struct["precedesForm"], ".legal-accept does not precede #email-form"
    assert struct["notInForm"], ".legal-accept must not be a descendant of the form"

    # ⛔ THE DESTINATION IS PINNED, NOT THE SPELLING (#12058). This page belongs
    # to the APP origin (`_app_url`), which is its own Pages project, so a
    # root-relative `/tos` here answers 404 — measured, and the reason the markup
    # carries the company host ABSOLUTELY. The ORIGINAL pin required the raw
    # attribute to be EXACTLY `/tos` (`"/tos" in hrefs` is LIST MEMBERSHIP, not a
    # substring test), so it reddened a tree that had just been corrected to
    # `https://premiselabs.co/tos` while passing a root-relative `/tos`; the pin this
    # change REPLACES then compared the PATH only, so the relative form still passed
    # and the 404 the guard exists for stayed green. `a.href` is the
    # browser-resolved URL and the origin is compared whole, so the pin is the
    # destination — while a root-relative `/tos` on this origin still FAILS,
    # because it resolves to the app host, which serves no legal page.
    #
    # The required pair is a SUBSET, not the whole set: the statement may gain a
    # further legal link (a DPA, say) without this guard calling it wrong, and a
    # set cannot see a duplicate. What must NOT appear is a link off the company
    # ORIGIN — the app origin (a root-relative path there 404s) or the retired host
    # (301-only, the property #11762's move exists for). The ORIGIN is pinned
    # whole: `urlsplit(...).hostname` alone accepted `http://premiselabs.co/tos`
    # and `https://premiselabs.co:8443/tos` (measured), so a scheme downgrade or a
    # stray port would pass a legal-accept link the markup never carries. The
    # PATH of an extra link is deliberately not pinned — and ⛔ NOT because
    # something else checks it: the enumerated crawl (`CRAWL_PAGES`) is
    # marketing-origin paths only, and the external crawl SKIPS
    # `_PROJECT_OWNED_HOSTS`, so a company-host link to a path outside that list is
    # not resolved by this suite either.
    #
    # The LABEL is pinned to its destination in the same pass: anchors are collected
    # with their text, so `Terms of Service` pointing at `/privacy` (and the mirror)
    # fails. A destination SET cannot see a swap — both documents are still present.
    links = page.evaluate(
        """() => [...document.querySelectorAll('.legal-accept a')].map(a => ({
            href: a.href, text: (a.textContent || '').trim() }))"""
    )

    def _destination(link: dict) -> tuple[str, str, str]:
        parsed = urlsplit(link["href"])
        return parsed.scheme, parsed.netloc, parsed.path

    destinations = {_destination(link) for link in links}
    assert {("https", "premiselabs.co", "/tos"),
            ("https", "premiselabs.co", "/privacy")} <= destinations, (
        f"legal-accept links wrong: {[link['href'] for link in links]}; the acceptance "
        "statement must link the company host's Terms of Service (/tos) and Privacy "
        "Policy (/privacy) over https")
    off_origin = [link["href"] for link in links
                  if _destination(link)[:2] != ("https", "premiselabs.co")]
    assert not off_origin, (
        f"legal-accept links leave https://premiselabs.co: {off_origin} "
        f"(all: {[link['href'] for link in links]}); on the app origin a root-relative "
        "path 404s, the retired host only 301s, and a scheme downgrade or an odd port "
        "is not the one marketing origin")
    for link in links:
        label = link["text"].lower()
        path = _destination(link)[2]
        if "terms" in label or "tos" in label:
            assert path == "/tos", (
                f"the {link['text']!r} link points at {path!r}, not /tos (all: {links})")
        if "privacy" in label:
            assert path == "/privacy", (
                f"the {link['text']!r} link points at {path!r}, not /privacy "
                f"(all: {links})")


def test_mock_email_signup_created_signs_in_and_redirects(page: Page) -> None:
    """Mocked email-path signup — the #3501/#4054 BFF contract.

    The submit POSTs to the SAME-ORIGIN `/auth/signup` route (supabase-js is
    gone from the page, and the page no longer calls
    api.premiselabs.co/v1/signup/email directly — the route performs that
    upstream call server-side), which creates the account server-side; the page
    then
    navigates to its post-login target. Asserts the request fired with the
    typed payload, the navigation landed off the signup URL on the app origin,
    no queued advertising conversion, and zero console errors.

    Runs on the APP origin (`_app_url`): the page belongs to the
    `tortoise-dashboard` project. `window.__DASHBOARD_BASE_URL` is pinned to
    that origin so the post-login navigation stays on the local server — at its
    production default it would carry the test to app.premiselabs.co.
    """
    email = f"e2e-{uuid.uuid4().hex[:8]}@premise-labs.dev"
    console_errors: list[str] = []
    # _RESOURCE_LOG_RE filter (review P1 c60): in prod mode the /welcome
    # redirect loads the REAL welcome page, whose boot fetches
    # (rest/v1/org_memberships, /v1/onboarding/state) fire real 401 network
    # errors ~100-500ms after commit — the mock session has no live team row.
    # Those are network noise, not page JS errors; the raw == [] assertion
    # raced them. pageerror is still captured unfiltered.
    page.on("console", lambda m: console_errors.append(m.text)
            if m.type == "error" and not _RESOURCE_LOG_RE.search(m.text) else None)
    page.on("pageerror", lambda e: console_errors.append(str(e)))

    fired: dict = {}
    # Keep the post-login navigation on the app origin UNDER TEST — the page
    # defaults __DASHBOARD_BASE_URL to production.
    page.add_init_script(
        f"window.__DASHBOARD_BASE_URL = {json.dumps(APP_BASE_URL)};"
    )
    # The redirect destroys the signup document. Remember only whether
    # advertising was queued, synchronously, across that navigation.
    page.add_init_script("""
        window.dataLayer = [];
        window.dataLayer.push = function (...entries) {
          if (entries.some(entry => entry?.event === 'x_signup')) {
            sessionStorage.setItem('__e2e_x_signup', 'queued');
          }
          return Array.prototype.push.apply(this, entries);
        };
    """)

    def handle(route):
        # Same-origin BFF route (#3501/#4054) — no CORS: the page and the
        # Functions that serve it share the app origin.
        if "/auth/signup" not in route.request.url or route.request.method != "POST":
            route.continue_()
            return
        fired["signup"] = route.request
        route.fulfill(
            status=200,
            content_type="application/json",
            # The BFF's shape: the created user, signed in server-side.
            body=json.dumps({"user": {"id": "mock-user", "email": email,
                                      "identities": [{"id": "mock-id"}]}}),
        )

    page.route("**/auth/signup*", handle)
    _goto(page, _app_url("/signup"))
    expect(page.locator(".legal-accept")).to_be_visible()

    page.locator("#btn-email").click()
    page.locator("#email").fill(email)
    page.locator("#password").fill("E2ePass-12345!")
    page.locator("#btn-submit").click()

    # Created server-side → the page navigates to its post-login target, which
    # __DASHBOARD_BASE_URL pins to the app origin under test (above). The guard
    # must EXCLUDE the signup path: the page was loaded at APP_BASE_URL +
    # "/signup", so an origin-only predicate is satisfied before the navigation
    # and the assertion could never fail.
    signup_url = _app_url("/signup")
    page.wait_for_url(
        lambda url: url.startswith(APP_BASE_URL) and url.rstrip("/") != signup_url,
        timeout=15_000,
    )
    assert page.evaluate("sessionStorage.getItem('__e2e_x_signup')") is None

    # The signup request fired with the typed payload.
    assert "signup" in fired, "/auth/signup request never fired"
    payload = json.loads(fired["signup"].post_data or "{}")
    assert payload.get("email") == email, f"signup payload email mismatch: {payload.get('email')!r}"
    assert payload.get("password") == "E2ePass-12345!"

    # Acceptance block was visible pre-submit + zero console errors.
    assert console_errors == [], f"console errors during email signup: {console_errors}"


def test_mock_github_oauth_fires(page: Page) -> None:
    """Mocked OAuth click: 'Continue with GitHub' navigates to the BFF's
    `/auth/start?provider=github` route (#3501/#4054). The PKCE verifier must be
    minted SERVER-side, so the page cannot build a GoTrue authorize URL itself —
    the route (fulfilled here with a stub document) owns that hop."""
    fired: dict = {}

    def handle(route):
        if "/auth/start" in route.request.url:
            fired["authorize"] = route.request
            route.fulfill(
                status=200,
                content_type="text/html",
                body="<html><head><title>OAuth mock</title></head><body>OAuth mock</body></html>",
            )
            return
        route.continue_()

    page.route("**/auth/start*", handle)
    _goto(page, _app_url("/signup"))
    expect(page.locator(".legal-accept")).to_be_visible()

    page.locator("#btn-github").click()

    deadline = time.time() + 15
    while "authorize" not in fired and time.time() < deadline:
        page.wait_for_timeout(100)
    assert "authorize" in fired, "/auth/start request never fired"
    assert "provider=github" in fired["authorize"].url, \
        f"OAuth start missing provider=github: {fired['authorize'].url}"


# ═══════════════════════════════════════════════════════════════════════════
# #8 0 broken links — enumerated set + tortoise root (gated) + external links
# ═══════════════════════════════════════════════════════════════════════════


def test_crawl_all_pages_final_200(page: Page) -> None:
    """Every enumerated page on BASE_URL resolves with a final 200 status
    (redirects followed — .html variants 308 to extensionless on Pages)."""
    for path in CRAWL_PAGES:
        resp = page.request.get(BASE_URL + path, timeout=15_000, max_redirects=10)
        assert resp.status == 200, f"{path} → {resp.status} (final {resp.url})"


@TORTOISE_HOST_SKIP
def test_crawl_tortoise_root_serves_product(page: Page) -> None:
    """The tortoise-host crawl item: / on the tortoise host 301s onto the ONE
    marketing host (#11762), and the canonical product URL it names returns 200,
    serves the product page, and carries the footer."""
    host = urlsplit(TORTISE_HOST).hostname or "tortoise.premiselabs.co"
    spoof = host if host.startswith("tortoise.") else "tortoise.premiselabs.co"
    resp = page.request.get(TORTISE_HOST + "/", headers={"Host": spoof},
                            timeout=15_000, max_redirects=0)
    assert resp.status == 301, (
        f"tortoise root → {resp.status} (expected a 301 onto the canonical product "
        "URL since #11762)"
    )
    assert resp.headers.get("location") == "https://premiselabs.co/tortoise", (
        f"tortoise root redirects to {resp.headers.get('location')!r}"
    )
    canonical = page.request.get("https://premiselabs.co/tortoise", timeout=15_000)
    assert canonical.status == 200, f"the 301's target → {canonical.status}"
    body = canonical.text()
    _assert_serves_product(body, "the canonical product URL (crawl)")
    _footer_links_present(body)


# Project-owned domains are excluded from the third-party crawl: they are the
# crawl's own enumerated set (already asserted against BASE_URL/TORTISE_HOST),
# a separately-deployed project (app.premiselabs.co — the dashboard, S4), or
# covered by the welcome suite (the tortoise-onboarding instructions mirror,
# app.premiselabs.co/skills/... — #1998; the old onboarding-prompt.md URL is
# archived/retired). Fetching
# them in a local pre-merge run would hit PRODUCTION URLs (P1-3 violation).
_PROJECT_OWNED_HOSTS = ("premiselabs.co", "tortoise.premiselabs.co", "app.premiselabs.co")


@EXTERNAL_CRAWL_SKIP
def test_crawl_external_links_resolve(page: Page) -> None:
    """Third-party hrefs on the site must resolve with a final 200 (15s
    timeout; redirects followed — e.g. github.com LICENSE 301→blob is OK)."""
    external: set[str] = set()
    for path in CRAWL_PAGES:
        resp = page.request.get(BASE_URL + path, timeout=15_000)
        html = resp.text()
        for href in re.findall(r'href="([^"]+)"', html):
            if not href.startswith(("http://", "https://")):
                continue
            host = (urlsplit(href).hostname or "").lower()
            if host.endswith(_PROJECT_OWNED_HOSTS) or host.endswith(".pages.dev"):
                continue
            if host in ("localhost", "127.0.0.1"):
                continue
            external.add(href)

    assert external, "no external links found to crawl"
    failures = []
    for url in sorted(external):
        last: str | None = None
        for _attempt in range(2):  # one retry — GitHub 5xx/rate-limit is transient
            try:
                r = page.request.get(url, timeout=15_000, max_redirects=10)
                if r.status == 200:
                    last = None
                    break
                last = f"{url} → {r.status}"
            except Exception as exc:  # noqa: BLE001, RUF100
                last = f"{url} → {type(exc).__name__}: {exc}"
            time.sleep(1)
        if last:
            failures.append(last)
    assert not failures, "broken external links:\n  " + "\n  ".join(failures)


def test_docs_html_contact_is_mailto(page: Page) -> None:
    """Scope P3-5 'docs.html contains no mailto' SUPERSEDED (owner decision
    2026-08-08): the hello@premiselabs.co mailbox now exists — docs.html
    contact is the mailto (the earlier mailto→GitHub-issues swap is
    REVERSED). The served /docs.html MUST contain mailto:hello@premiselabs.co
    in the raw document (docs.html is also in the crawl + mobile-render sets)."""
    raw = page.request.get(BASE_URL + "/docs.html", timeout=15_000).text()
    # Cloudflare Email Address Obfuscation rewrites mailto: on proxied custom
    # domains (data-cfemail + email-decode script). Accept the plain form
    # (pages.dev) or the obfuscated form (custom domains).
    assert ("mailto:hello@premiselabs.co" in raw) or (
        "data-cfemail" in raw and "email-decode.min.js" in raw
    ), "/docs.html must carry the hello@premiselabs.co contact " \
        "(plain mailto or Cloudflare-obfuscated form)"


# ═══════════════════════════════════════════════════════════════════════════
# #9 mobile render @375px — no horizontal scroll + minimum content + headings
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "origin,path",
    [
        ("marketing", "/privacy"),
        ("marketing", "/tos"),
        ("marketing", "/docs.html"),
        ("marketing", "/security"),
        ("marketing", "/faq"),
        # #4054: the auth screen is rendered by the APP origin — measured there
        # rather than by following the marketing origin's 301 into production.
        ("app", "/signup"),
    ],
)
def test_mobile_render_no_horizontal_scroll(page: Page, origin: str, path: str) -> None:
    """At 375px the page must render without horizontal scroll (S8).
    NOTE: product.html was removed from this set (PR #840) — the product
    page now lives only on the tortoise host and raw page.request fetches
    can't compute layout; its mobile rendering is unchanged by this PR.

    NOTE: /welcome was removed by #3501. It is a pure server redirect, so the
    browser lands on /auth and this test would silently measure /auth's layout
    under a /welcome label. The one case where /welcome DOES render is
    `?reset=1` for a signed-in user, which needs a session this suite does not
    establish — so it is uncovered here rather than mislabelled, and the reset
    panel's own behaviour is pinned by tests/e2e/auth/test_welcome_and_password.py."""
    page.set_viewport_size({"width": 375, "height": 667})
    _goto(page, _app_url(path) if origin == "app" else BASE_URL + path)
    dims = page.evaluate(
        "({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})"
    )
    assert dims["sw"] <= 375, f"{path} horizontal scroll: scrollWidth {dims['sw']} > 375"


# ═══════════════════════════════════════════════════════════════════════════
# The `_goto` retry contract (browser-free — no `page` fixture requested)
# ═══════════════════════════════════════════════════════════════════════════
#
# `_goto` is the SINGLE navigation chokepoint for all 28 call sites in this
# suite, so its contract is the suite's whole flake surface. It is exercised
# here with a `page` double rather than a real browser: the property under test
# is "how many times does the helper navigate, and what does it do with the
# failure", which needs no rendering.


class _NavResponse:
    """Minimal `playwright.sync_api.Response` double: `_goto` only reads `.status`."""

    def __init__(self, status: int) -> None:
        self.status = status


class _NavPage:
    """A `page` double that plays a scripted sequence of navigation outcomes.

    ``outcomes`` is consumed one per ``goto`` call: an exception INSTANCE is
    raised, an int becomes a response with that status. Every call is counted so
    a test can pin how many navigations the helper actually spent.
    """

    def __init__(self, outcomes: list[object]) -> None:
        self._outcomes = list(outcomes)
        self.goto_calls = 0

    def goto(self, url: str, **kwargs: object) -> _NavResponse:
        self.goto_calls += 1
        outcome = self._outcomes.pop(0) if self._outcomes else 200
        if isinstance(outcome, BaseException):
            raise outcome
        assert isinstance(outcome, int), outcome
        return _NavResponse(outcome)

    def content(self) -> str:
        return "<html>served</html>"


def _network_changed(url: str = "http://127.0.0.1:8847/privacy") -> PlaywrightError:
    """The exact failure #13096's required `legal-e2e` context died on."""
    return PlaywrightError(
        f'Page.goto: net::ERR_NETWORK_CHANGED at {url}\n'
        f'Call log:\n- navigating to "{url}"'
    )


def test_goto_spends_its_one_retry_on_a_transient_navigation_error() -> None:
    """`net::ERR_NETWORK_CHANGED` is transient — the helper must retry it once.

    Fails on the pre-fix helper: it caught only `TimeoutError`, so this error
    escaped on the FIRST navigation and the call raised instead of returning the
    served page (#13096).
    """
    page = _NavPage([_network_changed()])  # first navigation fails, second serves
    assert _goto(page, "http://127.0.0.1:8847/privacy") == "<html>served</html>"
    assert page.goto_calls == 2, (
        "a transient navigation error must be retried exactly once — got "
        f"{page.goto_calls} navigation(s), so the helper either gave up on the first "
        "attempt (the #13096 red) or retried more than its contract allows"
    )


def test_goto_still_retries_a_status_mismatch() -> None:
    """The pre-existing retry — "one retry on a mismatch" — survives untouched.

    This pins the OTHER half of the helper: rewriting `_goto` for #13096 moved
    the status check inside a loop, so without this a refactor could silently
    drop the retry that #3962 added and no test would notice. Green on both the
    pre-fix and the fixed helper — it is a regression guard for this change's
    rewrite, not a non-vacuity proof, and it is labelled as such rather than
    claimed as one.
    """
    page = _NavPage([503, 200])  # a transient 5xx, then the real page
    assert _goto(page, "http://127.0.0.1:8847/privacy") == "<html>served</html>"
    assert page.goto_calls == 2, f"a status mismatch must still be retried once — got {page.goto_calls}"


def test_goto_reraises_a_persistent_navigation_error() -> None:
    """A failure the retry does not clear is re-raised with its real reason.

    Two properties, both load-bearing: the retry is BOUNDED at one (not an
    unbounded loop over a genuinely dead origin), and the error is not swallowed
    into a vague "produced no response". Fails on the pre-fix helper, which
    navigated once and re-raised immediately.
    """
    page = _NavPage([_network_changed(), _network_changed()])  # dead on both attempts
    with pytest.raises(PlaywrightError, match=r"net::ERR_NETWORK_CHANGED"):
        _goto(page, "http://127.0.0.1:8847/privacy")
    assert page.goto_calls == 2, (
        f"exactly one retry — got {page.goto_calls} navigation(s) for a persistently "
        "failing origin, so the bound is not one"
    )


def test_legal_pages_minimum_content(page: Page) -> None:
    """The 15/16 sections must ACTUALLY render — a shell with zero horizontal
    scroll must FAIL (P1-4). Inner-text floor + heading counts."""
    floors = {"/privacy": (8000, 17), "/tos": (12000, 16)}  # (chars, h1+h2 count)
    for path, (floor, min_heads) in floors.items():
        _goto(page, BASE_URL + path)
        inner_len = page.evaluate("document.body.innerText.length")
        assert inner_len >= floor, f"{path}: only {inner_len} chars of body text (floor {floor})"
        heads = page.evaluate("document.querySelectorAll('h1,h2').length")
        assert heads >= min_heads, f"{path}: only {heads} h1/h2 headings (need ≥ {min_heads})"


# ═══════════════════════════════════════════════════════════════════════════
# #10 served-content assertions
# ═══════════════════════════════════════════════════════════════════════════


def test_revision_history_present(page: Page) -> None:
    """#10(a): revision-history block on every legal page — heading matches
    /revision|document history/i AND ≥1 changelog entry."""
    for path in LEGAL_PAGES:
        _goto(page, BASE_URL + path)
        body = _body_text_clean(page)
        assert re.search(r"revision|document history", body), f"{path}: no revision-history heading"
        assert "initial publication" in body, f"{path}: no changelog entry"


def test_privacy_consent_banner_sentence(page: Page) -> None:
    """#10(b): EXACT consent-banner sentence on /privacy (normalized)."""
    _goto(page, BASE_URL + "/privacy")
    assert PINNED_CANONICAL["consent-banner"] in _body_text_clean(page)


def test_privacy_repo_state_matches_local_tree(page: Page) -> None:
    """#10(c1): the repo-state sentence ('no analytics tools are currently
    deployed') is present IFF the local website/ tree has NO instrumentation
    markers (BOTH-AND — no vacuous pass). With markers present (consent.js +
    PostHog loader + GTM container live), /privacy must instead assert the
    deployed-processor framing for PostHog and GA4 (via GTM) and the
    conditional framing for the planned tools (Meta / X / LinkedIn)."""
    markers = _scan_instrumentation_markers()
    _goto(page, BASE_URL + "/privacy")
    body = _body_text_clean(page)
    repo_state_present = PINNED_CANONICAL["repo-state"] in body
    if markers:
        assert not repo_state_present, \
            "page claims no tools deployed but local tree has instrumentation markers"
        assert PINNED_CANONICAL["posthog-processor"] in body, \
            "instrumented tree but /privacy lacks PostHog deployed-processor framing"
        assert PINNED_CANONICAL["planned-tools-conditional"] in body, \
            "instrumented tree but /privacy lacks planned-tools conditional framing"
        if any("GTM container" in m for m in markers):
            assert PINNED_CANONICAL["ga4-gtm-deployed"] in body, \
                "GTM present in local tree but /privacy lacks GA4-via-GTM deployed framing"
            assert PINNED_CANONICAL["gtm-consent-gated"] in body, \
                "GTM present in local tree but /privacy lacks GTM consent-gated framing"
    else:
        assert repo_state_present, \
            "local tree has no instrumentation but /privacy does not state deployment status"


def test_privacy_per_tool_conditional_framing(page: Page) -> None:
    """#10(c2): EACH tool name matches via word-boundary regex and has an
    occurrence within 120 chars of a consent/conditional word — NOT bare
    'meta' (false-matches 'metadata')."""
    _goto(page, BASE_URL + "/privacy")
    text = _body_text_clean(page)
    for tool in (r"\bmeta pixel\b", r"\bposthog\b", r"google analytics", r"x \(twitter\)", r"\blinkedin\b"):
        framed = False
        for m in re.finditer(tool, text):
            ctx = text[max(0, m.start() - 120): m.end() + 120]
            if re.search(r"consent|activated|will|may|when|if", ctx):
                framed = True
                break
        assert framed, f"tool {tool!r} has no conditional/consent-framed occurrence on /privacy"


@pytest.mark.parametrize("asset", [
    "product.html", "investors.html", "design-partners-intro.html",
    "tortoise-for-product-teams.html", "apps/dashboard/public/signup.html",
    "apps/dashboard/public/welcome.html",
])
def test_visitor_consent_controls(page: Page, asset: str) -> None:
    """Exercise the actual pages, including gated footers, without contacting vendors."""
    page.set_viewport_size({"width": 375, "height": 667})
    page.add_init_script("Object.defineProperty(navigator, 'webdriver', {value: false})")
    page.route("**/*", lambda route: route.abort())
    page.route("https://site.example/visit", lambda route: route.fulfill(
        path=WEBSITE_DIR / asset, content_type="text/html"))
    page.route("https://site.example/consent.js", lambda route: route.fulfill(
        path=WEBSITE_DIR / "consent.js", content_type="text/javascript"))
    page.goto("https://site.example/visit")
    assert page.evaluate("window.posthog === undefined")
    if asset.endswith("/signup.html"):
        # Analytics must be optional even when the form is taller than the screen.
        page.set_viewport_size({"width": 375, "height": 560})
        page.evaluate("scrollTo(0, document.body.scrollHeight)")
        page.locator("#btn-email").click(timeout=3000)
        page.locator("#email").click(timeout=3000)
        page.locator("#btn-email-cancel").click(timeout=3000)
        assert page.evaluate("window.consentState()") is None
        page.set_viewport_size({"width": 375, "height": 667})
        page.evaluate("scrollTo(0, 0)")
    accept = page.get_by_role("button", name="Allow analytics")
    accept.scroll_into_view_if_needed()
    box = accept.bounding_box()
    assert box and box["x"] + box["width"] <= 375
    start = page.evaluate("scrollY")
    accept.click()
    # The inline form can shrink. A first answer must never jump down to the footer.
    assert page.evaluate("scrollY") <= start
    assert page.evaluate("window.consentState()") == "granted"
    page.get_by_role("button", name="Privacy choices").click(timeout=3000)
    page.get_by_role("button", name="Withdraw").press("Enter")
    assert page.evaluate("window.consentState()") == "denied"
    page.reload()
    assert page.evaluate("window.posthog === undefined")
    assert page.get_by_role("button", name="Privacy choices").is_visible()


def test_consent_js_served_and_banner_present(page: Page) -> None:
    """#10(h): the shared consent module serves 200 with the wired PostHog
    project API key (project 548850, US Cloud) replacing the fail-safe
    placeholder, the held Google Tag Manager container (GTM-WQR34GSC —
    pending verification, #17704) with NO direct gtag loader and no
    advertising pixel loader, plus the banner markup; every tortoise funnel
    page loads it (defer); the company landing page (index.html)
    deliberately does NOT (no analytics per design)."""
    resp = page.request.get(BASE_URL + "/consent.js", timeout=15_000)
    assert resp.status == 200, f"/consent.js status {resp.status}"
    js = resp.text()
    assert "POSTHOG_KEY" in js, "consent.js missing the POSTHOG_KEY constant"
    assert "__POSTHOG_PROJECT_API_KEY__" not in js, \
        "consent.js still contains the fail-safe placeholder (must be replaced)"
    assert "phc_zvBi25UoCxrq79qS7cudZhfAS3XQwEfrzEoZfR2EHkjS" in js, \
        "consent.js missing the wired PostHog project API key"
    assert "tortoise_consent" in js, "consent.js missing the consent-state storage key"
    assert '"consent-banner"' in js, "consent.js missing the banner markup"
    assert 'href="https://premiselabs.co/privacy"' in js, \
        "consent banner must link the company-host Privacy Policy (app origin /privacy 404s, #17079)"
    assert 'href="/privacy"' not in js, \
        "consent banner still uses the app-origin-relative /privacy link (#17079)"
    assert "us.i.posthog.com" in js and "-assets.i.posthog.com" in js, \
        "consent.js missing the US loader (us-assets.i.posthog.com/static/array.js)"

    # #736 GTM unification: GTM container wired and consent-gated; GA4 loads
    # via GTM (no direct gtag loader remains in consent.js).
    assert "GTM-WQR34GSC" in js, "consent.js missing the wired GTM container ID"
    assert "www.googletagmanager.com/gtm.js?id=" in js, \
        "consent.js missing the GTM loader (gtm.js?id=<container>)"
    assert 'event: "gtm.js"' in js, \
        "consent.js missing the dataLayer gtm.start init before the GTM snippet"
    assert "gtag(" not in js, \
        "consent.js still contains a direct gtag loader (GA4 must come via GTM)"
    assert "fbevents.js" not in js and "fbq(" not in js, \
        "consent.js must not carry an advertising pixel loader (#17704)"

    # #13645: the module must EMIT the decision, not merely store it. The niche
    # product page's only page-view capture listens for this event, so a module
    # that writes localStorage and stops leaves every returning visitor's view
    # uncounted (clicks with no denominator) — and no other row reads it. The
    # ORDER of the emit relative to `opt_in_capturing()` cannot be seen in a
    # served-bytes match; it is pinned statically in
    # tests/test_website_static.py::TestConsentSeam.
    #
    # ⛔ CODE, not served prose. #13696 review cycle 2 (P1, measured): matching
    # the RAW bytes let a commented-out dispatch leave every consent row green —
    # the event name survives in a `//` comment and the rows below cannot tell a
    # mention from a call. Same span-cutting rule `_code_only` in
    # tests/test_website_static.py uses for this exact hazard.
    js_code = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    js_code = re.sub(r"(?<!:)//[^\n]*", "", js_code)
    assert "tortoise:consent" in js_code, \
        "consent.js never dispatches the tortoise:consent event (a page that " \
        "waits for it would capture nothing on a return visit)"
    assert 'announceConsent("granted")' in js_code, \
        "consent.js has no granted announcement — a visitor who accepts has no " \
        "page view counted (#13645)"

    # /welcome is excluded: since #3501 it is a pure server redirect, so this
    # request would follow it to /auth (already in this tuple) and re-assert
    # /auth's consent tag under a /welcome label. /auth and /signup moved to the
    # APP origin in #4054 — the marketing origin only 301s them, so they are
    # fetched there (following the 301 would assert against deployed
    # production). /signin is dropped for the same reason /welcome is: it 301s
    # to /auth, which is already in this set.
    for url in [_app_url(p) for p in ("/auth", "/signup")]:
        raw = page.request.get(url, timeout=15_000).text()
        assert re.search(r'<script[^>]+src="/consent\.js"[^>]*>', raw, re.I), \
            f"{url}: missing consent.js script tag"

    raw_index = page.request.get(BASE_URL + "/index.html", timeout=15_000).text()
    assert "consent.js" not in raw_index, \
        "index.html must stay analytics-free (company landing — no instrumentation per design)"


@TORTOISE_HOST_SKIP
def test_product_page_loads_consent_js(page: Page) -> None:
    """TORTISE-HOST half of the consent.js coverage: the product page the
    tortoise host serves at '/' carries consent.js (product.html is a
    consent-carrying funnel page). Gated — stale tortoise DNS defers to T8
    production (#657); premiselabs.co/product is 404 by design, so this can
    only run against the tortoise host (Host spoof, workers-sdk#165)."""
    t_host = urlsplit(TORTISE_HOST).hostname or "tortoise.premiselabs.co"
    t_spoof = t_host if t_host.startswith("tortoise.") else "tortoise.premiselabs.co"
    product_raw = page.request.get(TORTISE_HOST + "/", headers={"Host": t_spoof}, timeout=15_000).text()
    assert re.search(r'<script[^>]+src="/consent\.js"[^>]*>', product_raw, re.I), \
        "tortoise host product page: missing consent.js script tag"


def test_no_template_placeholders(page: Page) -> None:
    """#10(d1): broad template-placeholder regex matches NOTHING on both
    legal pages ({{, ${, <INSERT, TODO)."""
    for path in ("/privacy", "/tos"):
        content = _goto(page, BASE_URL + path)
        assert not PLACEHOLDER_RE.search(content), f"{path}: template placeholder found"


def test_no_d4_shape_placeholders(page: Page) -> None:
    """#10(d2): the D4-shape placeholder regex [A-Z][A-Z ,]{8,} matches
    NOTHING on both pages (count 0, unconditional — the former
    '[ENTITY TYPE, JURISDICTION OF FORMATION TO BE CONFIRMED]' placeholder is
    REPLACED; the free-tier placeholder is lowercase prose and never matches)."""
    for path in ("/privacy", "/tos"):
        content = _goto(page, BASE_URL + path)
        assert len(D4_SHAPE_RE.findall(content)) == 0, f"{path}: D4-shape placeholder found"


def test_present_tense_guard_matches_only_pinned_set(page: Page) -> None:
    """#10(e): the SET of `we (use|collect|share|sell|process|retain|store|
    transfer)\b` matches over the normalized served text equals EXACTLY the
    pinned expected-match subset (the canonical sentences that match the
    guard — typically only the sharing sentence). Any other match fails."""
    for path in ("/privacy", "/tos"):
        _goto(page, BASE_URL + path)
        body = _body_text_clean(page)
        matches = {m.group(0) for m in PRESENT_TENSE_GUARD.finditer(body)}
        assert matches == EXPECTED_GUARD_MATCHES, \
            f"{path}: present-tense guard matches {sorted(matches)} != pinned {sorted(EXPECTED_GUARD_MATCHES)}"


def test_html_structure_and_section_titles(page: Page) -> None:
    """#10(f): FULL-document tag balance over the raw served bytes (same
    stack-tracking gate as T4 Step 5 — VOID set, close-vs-top, EOF-empty,
    no premature </html>/</body>), </body></html> present, all section titles
    from the committed title lists render as body text, heading counts."""
    cases = (("/tos", TOS_SECTION_TITLES), ("/privacy", PRIVACY_SECTION_TITLES))
    for path, titles_file in cases:
        # Balance over the RAW served bytes (page.content() would let the
        # browser parser silently repair a broken template).
        raw = page.request.get(BASE_URL + path, timeout=15_000).text()
        _assert_tag_balance(raw)
        assert "</body>" in raw and raw.rstrip().endswith("</html>"), \
            f"{path}: document not closed with </body></html>"

        titles = [ln.strip() for ln in titles_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(titles) >= 15, f"{path}: title list too short ({len(titles)})"

        _goto(page, BASE_URL + path)
        text = _body_text_clean(page)
        missing = [t for t in titles if _clean(t) not in text]
        assert not missing, f"{path}: section titles missing from body text: {missing}"

        heads = page.evaluate("document.querySelectorAll('h1,h2').length")
        assert heads >= len(titles) + 1, f"{path}: {heads} headings < {len(titles)} sections + title"


def test_effective_date_format_present_once(page: Page) -> None:
    """`Effective date: YYYY-MM-DD` (placeholder form now; real date at T8
    deploy) must appear EXACTLY once per legal page — the canonical
    extractable string (P2-9)."""
    for path in LEGAL_PAGES:
        raw = page.request.get(BASE_URL + path, timeout=15_000).text()
        matches = EFFECTIVE_DATE_RE.findall(_clean(raw))
        assert len(matches) == 1, f"{path}: expected exactly 1 effective-date line, got {len(matches)}: {matches}"


def test_draft_to_render_fidelity(page: Page) -> None:
    """#10(g): every draft sentence ≥ 40 chars (normalized) from the approved
    draft bodies appears in the rendered page text (per page) — closes the
    approve-render gap (paraphrase/drop/reorder detection).

    Documented exemptions:
      - markdown table rows (changelog structure — build-resolved)
      - placeholder forms resolved at build (effective-date / jurisdiction /
        free-tier-limits — G-gate resolutions, plan-pinned sub-40 fragments)
      - the single anti-phrase draft sentence the renderer intentionally
        reworded to satisfy the anti-phrase guard (P2-4)
    """
    cases = (
        (TOS_DRAFT, "/tos", DRAFT_BODY_ANCHORS["tos"][1]),
        (PRIVACY_DRAFT, "/privacy", DRAFT_BODY_ANCHORS["privacy"][1]),
    )
    for draft, page_path, anchor in cases:
        lines = _draft_body_lines(draft, anchor)
        _goto(page, BASE_URL + page_path)
        rendered = _body_text_clean(page)
        checked = 0
        missing: list[str] = []
        for line in lines:
            if _clean(_clean_md_line(line)).startswith("|"):  # table row
                continue
            for unit in _draft_units(line):
                if len(unit) < 40:
                    continue
                if _is_draft_placeholder(unit) or _is_antiphrase(unit):
                    continue
                checked += 1
                if unit not in rendered:
                    missing.append(unit)
        assert not missing, (
            f"{page_path}: {len(missing)} draft sentence(s) ≥40 chars missing from render "
            f"(of {checked} checked):\n  " + "\n  ".join(m[:160] for m in missing[:10])
        )


# ═══════════════════════════════════════════════════════════════════════════
# #11 /security SOC 2 roadmap — negation-safe (issue #309)
# ═══════════════════════════════════════════════════════════════════════════


def test_security_soc2_roadmap_negation_safe(page: Page) -> None:
    """#309: /security renders the SOC 2 roadmap with negation-safe language
    — 'not SOC 2 certified' present, and NO overclaim vocabulary. The
    negation check is strip-then-scan (assert the required phrase, strip it,
    then assert 'certified' absent in the remainder) — a bare-substring or
    lookbehind regex on 'certified' is unsatisfiable against the required
    copy. Also asserts the 5 claim sections, the roadmap milestones, and
    both credential surfaces (runtime vs dashboard)."""
    _goto(page, BASE_URL + "/security")
    body = _body_text_clean(page)

    # 5 claim sections render (scoping-doc section list).
    for heading in ("tls", "encryption at rest", "api key hashing",
                    "audit logging", "soc 2 roadmap"):
        assert heading in body, f"/security missing section heading: {heading}"

    # SOC 2 negation — strip-then-scan (cycle-4 fix; satisfiable by design).
    assert "not soc 2 certified" in body, \
        "/security must state 'not SOC 2 certified'"
    remainder = re.sub("not soc 2 certified", "", body)
    assert "certified" not in remainder, \
        "SOC 2 overclaim: 'certified' appears outside the 'not soc 2 certified' negation"
    for phrase in ("we are soc 2 certified", "soc 2 type i", "soc 2 type ii",
                   "attestation", "certification", "compliant"):
        assert phrase not in body, f"SOC 2 overclaim present on /security: {phrase!r}"

    # Roadmap milestones only — no target date, no auditor name (approved
    # 2026-08-15 decision).
    for milestone in ("scoping", "readiness", "audit"):
        assert milestone in body, f"/security SOC 2 roadmap missing milestone: {milestone}"

    # Credential surfaces attributed per surface (runtime vs dashboard).
    assert "api keys and oauth tokens" in body, "runtime credential surface missing"
    assert "no password system" in body, "runtime block must state it has no password system"
    assert "salted hashing" in body and "supabase" in body, \
        "dashboard block must attribute salted hashing to Supabase Auth"
