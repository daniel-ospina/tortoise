---
title: "Tortoise Website — Architecture"
type: doc
domain: platform
doc_status: live
created: 2026-08-14
ownedBy: organisation-design-team
---

# Tortoise Website — Architecture

Architecture and surface map for the Tortoise web presence: the marketing site,
auth pages, dashboard, and billing. Written 2026-08-14 from the current
`origin/main`; update as surfaces change.

---

## 1. Hosts & routing

| Host | Serves | Deployment |
| --- | --- | --- |
| `premiselabs.co` | Company page (`website/index.html`) | Cloudflare Pages project `premise-labs` |
| `tortoise.premiselabs.co` | **Serves NO page — a PERMANENT 301 (epic #11762)** onto the row above (product set → `/tortoise/…`, legal → the root, blog → `/blog`); **no session is minted here**; the admin-gated blog Functions (`/blog/api/purge`, `generate-seo`, `generate-cover`, `notify-publish`) authenticate via `Authorization: Bearer` (reached through the app-origin `/blog/api/*` Token Handler); the legacy parent-domain `sb-tortoise-auth-token` cookie is no longer accepted by them (see the auth bullet below). The auth surfaces redirect to the app origin (302, except the `/auth` exact path — see the redirect notes below) | Cloudflare Pages project `premise-labs` (same project, host-routed) |
| `app.premiselabs.co` | **The one session-bearing origin (#4054):** the BFF, the dashboard SPA, `/auth*`, `/welcome`, `/invite-accept`, `/admin`, `/api/v1`, `/blog/api` | Cloudflare Pages project `tortoise-dashboard` (separate) |
| `api.premiselabs.co` | Hosted API (FastAPI, `tortoise/hosted_api.py`) | Fly.io app `tortoise-y4mjjq` |

Host routing lives in `website/functions/_middleware.ts`:

> **Functions root:** an unqualified `functions/…` path below is relative to
> `website/apps/dashboard/functions/` (the APP project) — the BFF moved there in #4054. The marketing
> project's `website/functions/` holds only `_middleware.ts` and `blog/**`, so read a bare path
> against the app tree unless it is prefixed.

- `premiselabs.co` + preview hosts root → `index.html` (company page)
- `premiselabs.co/tortoise` + `/tortoise/<page>` → the product page / product pages, **served** by the
  middleware's rewrite over the same `website/*.html` assets — ONE URL per page (epic #11762). This is
  what makes every 301 onto it land on a 200 in the same deploy: a 301 is browser-persistent, so a
  redirect onto a 404 is an outage, not a migration
- `premiselabs.co/blog*` → the blog Functions, served on this host (the middleware no longer 301s
  `/blog*` to the product host; only `/blog/api/*` is special, see §6.6)
- `premiselabs.co/{privacy,tos,dpa}` → served at the company ROOT: those pages govern the business,
  not the product (#11762 settled that fork)
- `tortoise.premiselabs.co/*` → a **PERMANENT 301** onto the paths above. The host, its DNS and its
  Pages binding are a fixture, never a leftover
- `/tortoise-for-product-teams` → the **niche product page** (`website/tortoise-for-product-teams.html`,
  #13645), served at the company ROOT by Pages' pretty-URL resolution — **added alongside** `/tortoise`,
  never replacing it, and NOT a `PRODUCT_PAGES` member: that set 301s its members UNDER the prefix, so
  membership would send this very URL to `/tortoise/tortoise-for-product-teams`, a 404. Its `.html` and
  trailing-slash twins 301 here via `website/_redirects`, and `tortoise.premiselabs.co`'s copy 301s here
  in one hop via the middleware's `ROOT_PAGE` set — one address per document, like every other page
  (#11762). It is **INDEXED** (an experiment nobody can find has no traffic to measure), so its
  `<title>`/`<h1>` name the audience and it links to `/tortoise` for the full story rather than
  duplicating it; `sitemap-product.xml` carries the `<loc>`. Its prices render from the ONE shared
  source `/assets/tortoise-pricing.js`, which `/tortoise` loads too
- `/product`, `/product.html` → 301 to `/tortoise` on BOTH marketing hosts (one canonical product URL)
- **a stray authorization response is refused, not rendered or forwarded** (`?code=…`, #10088 ask 3):
  a 400 with a named error page, on BOTH hosts, and **ahead of the company-host consolidation 301s**
  — the one refusal-shaped branch that supersedes the general "consolidate to the canonical host"
  rule, because a `Location` would carry the credential to a second URL. (`premiselabs.co/product`
  used to be the one exception: it was 404'd ABOVE the guard, so a code on it answered a bare 404.
  #11762 turned that page into a renderable 301 to `/tortoise`, so the exception is gone — a code on
  it now reaches the guard and answers the named refusal, pinned by the suite.) The **exception** is the
  surfaces whose redirects are pinned decisions — `/auth`, `/auth/*` (where `/auth/callback` is the
  one shape that actually redeems a code; its wrong-origin allow-list entry is the OPEN audit
  #8680), `/admin`, and the `APP_ONLY` pages the company host 301s to the app origin — which **skip**
  the guard and return their pinned 30x **below** it. The reason is the pinned decision, NOT
  redemption: only `/auth/callback` exchanges a code, and refusing one on the others would replace a
  decided redirect with a 400 (the signup funnel, the operator console, a stale bookmark — #4328).
  **The host-split applies to `APP_ONLY` ONLY, and the residual is on EVERY host, not just the
  company one** (corrected in PR #10514's review, finding 1 — the earlier text called the whole
  exemption host-split and put the code-carrying `Location` on the company host alone, which the
  middleware contradicts on both counts):
  - the three host-split pages — `/signup`, `/welcome`, `/invite-accept` + `.html` twins — are the
    only host-split shapes. (They are members of the code's `APP_ONLY` set, but so are `/auth` and
    `/auth.html`, which are NOT host-split: the `/auth` 301 branch answers first, unconditionally.
    `APP_ONLY` is therefore NOT a synonym for this class — it is a wider set whose members answer
    differently, and naming the three explicitly is deliberate.) On the exact `premiselabs.co` host
    the middleware 301s them to the app origin with the code in its `Location` (the recorded
    residual); on `tortoise.*`/previews there is no middleware branch to keep, so the request falls
    through to the **backstop** at `_middleware.ts:555` and is refused with the same 400
    (`/signup?code=…` on the tortoise host — pinned by the suite).
  - `/auth`, `/auth.html` (301), `/auth/*` (302) and `/admin`, `/admin/*` (302) are
    **host-independent**: those branches run on every host, so an exempt-shaped request carrying a
    `code` gets a `Location` that carries the code on `premiselabs.co`, on `tortoise.*` and on a
    `*.pages.dev` preview alike, and is never refused. **This is the larger half of the residual**
    and it is the half the #8680 audit has to read — a lane that took the old text at face value
    would have concluded the code-bearing `Location` existed on the company host only.
- **auth surfaces redirect to the app origin — and WHICH layer does it depends on the host:**
  - the middleware's `APP_ONLY` **branch** (`/auth`, `/signup`, `/welcome`, `/invite-accept` + `.html`
    twins) runs **only** on the exact `premiselabs.co` host (`COMPANY_HOSTS`) — but `/auth` and
    `/auth.html` also have their own **unconditional** 301 below, so for those two the branch is not
    what preserves the redirect on `tortoise.*`/previews (`_middleware.ts:457-462`);
  - `/auth` and `/auth.html` 301 **unconditionally** — the redirect #4054 shipped, left alone because
    it is already in browsers' caches and changing it is its own decision — while `/auth/*` answers
    **302** (`#4346`) and `/admin` **302**s (`#4409`), all **unconditionally** (those cover
    `tortoise.*` and previews/dev, so a request never falls through to a deleted asset). A NEW
    branch for a moved surface is 302, not 301: a 301 is browser-persistent and deploy-unreachable.
    Three surfaces, two answers, and the difference is deliberate
  - on the tortoise host the other three (`/signup`, `/welcome`, `/invite-accept` + twins) are 301'd
    by the **static** `website/_redirects`, not by the middleware. Deleting those rules breaks the
    tortoise host — the middleware does not cover it **for an ordinary request**. It DOES answer
    those paths when the request carries a stray `?code=`: the backstop at `_middleware.ts:555`
    returns the 400 before `context.next()` reaches `_redirects`, so `tortoise…/signup?code=…` is a
    refusal, not a 301. Do not "fix" that by adding a middleware redirect for it — the backstop's
    own comment forbids reversing the exemption that way
  A Function beats `_redirects` for inbound routing, so a route with a Function is never affected by
  a static rule; `_redirects` is what covers the paths without one
- HSTS stamped on every middleware response (matches the API's value, #1003)

### Auth backbone

- Supabase project `ybetwichurajbfswfeqa.supabase.co` — PKCE OAuth (GitHub + Google) + email/password
- **Session (current, #4054):** a server-side BFF on the app origin. **As its BFF session**, the
  browser holds only an opaque
  **`__Host-session`** cookie — `HttpOnly; Secure; SameSite=Lax; Path=/`, and **no `Domain`
  attribute**, so the `__Host-` prefix makes it host-only by construction and it can never
  authenticate a second subdomain. The BFF's access/refresh tokens live server-side in D1 (the
  `SESSIONS` binding) and never reach the browser; revoking a session marks its row revoked
  (`revoked = 1`) — the row is retained, not deleted. Issued by
  `website/apps/dashboard/functions/_shared/auth/session.ts`. A **separate legacy** JS-readable
  parent-domain cookie was the last residue of the pre-#4054 design, and **#3524 §9 step 4
  (2026-10-30) closed it**: its only writer, the MCP consent page, was deleted, so nothing issues it
  and nothing accepts it — see the ruling bullet below.
- **OVERRIDES:** the standard cross-subdomain session — a `Domain=.premiselabs.co` cookie shared by
  every subdomain — is **rejected**. It is JS-reachable from any subdomain and forfeits the `__Host-`
  prefix; one session-bearing origin is worth the extra 301. The recorded ruling is the auth-topology
  decision on **#3501 / #4054** (full rationale: the private `premise-labs` repo,
  `engineering/auth/SCOPE.md` §3, §4 W6, §13 — cited across this repo's Functions the same way, and
  deliberately marked as outside this one). The JS-readable bridge
  (`website/assets/supabase-session.js`, cookie `sb-tortoise-auth-token`) was
  **DELETED** (#3559); it was already loaded by no page
  (`tests/test_cross_subdomain_cookie_sync.py` pinned `PAGES = []`, and now proves its absence).
  The cookie's LAST writer was the MCP consent page in `tortoise/oauth.py` (`/oauth/authorize` on
  `api.premiselabs.co`, `Domain=.premiselabs.co`, JS-readable: its inline supabase client, with
  `storage: cookieStorage, storageKey: COOKIE_NAME`, read the cookie back as its own session and
  used that access token as the bearer for `/oauth/consent/preview` and `/oauth/consent`). **That
  page was DELETED by #3524 §9 step 4 (2026-10-30)**: it renders no sign-in, writes no cookie,
  holds no credential and calls no supabase client (`grep -c sb-tortoise tortoise/oauth.py` = 0) —
  it redeems a bound single-use consent token instead of a session. So **nothing on our side issues
  or accepts that legacy cookie any more** — it is issued by nobody and accepted by nobody: the
  blog-admin console's supabase-js data layer
  rides the same-origin `/api/sb/*` Token Handler
  (`website/apps/blog-admin/src/lib/backend.ts`, #4178 — the legacy `src/lib/supabase.ts` adapter
  is DELETED), and `website/functions/blog/_shared/admin-auth.ts`'s legacy COOKIE fallback is
  REMOVED (Bearer only). A browser may still hold a stale copy as **inert residue** — nothing
  writes it, nothing accepts it, and server-side revocation governs. That is this `OVERRIDES`
  ruling holding on EVERY surface. See `docs/auth-architecture.md` §2.1 “Legacy cohort” (the
  closure record) and §4 item 1 (**CLOSED** by #3524), and
  `docs/engineering/auth/consent-identity-bridge.md` for what replaced that page.
- The raw API key (`tt_…`) **never** leaves app-origin (sessionStorage on `app.premiselabs.co` only)

---

## 2. Pages

| Page | File | Purpose |
| --- | --- | --- |
| Company | `website/index.html` | Premise Labs brand page, waitlist form |
| Product | `website/product.html` | Tortoise marketing: features, pricing (Free/Solo/Builder/Team), self-hosted section. **The canonical product page** — the story for every audience |
| Product (niche) | `website/tortoise-for-product-teams.html` | GTM experiment at `/tortoise-for-product-teams` (#13645): the same product told for founders and product teams. Added alongside `/tortoise`, not instead of it. Prices come from the shared `/assets/tortoise-pricing.js`, pinned to product.html's by `tests/test_website_static.py::TestPricingSourceIsShared`; indexed, and its three funnel events are named in its own source and consent-gated through `/consent.js` |
| Self-hosted | `website/self-hosted.html` | Self-hosted setup guide at `/self-hosted` (install, daemon, onboarding, MCP connect, role memory); guarded by `test_harness_mcp_config.py`, crawled by `tests/e2e/test_legal_pages.py` |
| Blog | `website/functions/blog/[[path]].ts` (SSR at `/blog` + `/blog/:slug`) · `website/functions/blog/sitemap.xml.ts` (`/blog/sitemap.xml`) · `website/functions/blog/feed.xml.ts` (`/blog/feed.xml`) · `website/functions/blog/api/posts/[[path]].ts` (agent publish/edit, `/blog/api/posts`) · `website/blog/` (blog.js, the byline avatar) · the shared link-preview card is `website/assets/og-tortoise.jpg`, the same one the static pages use (#11318) | Tortoise blog: server-rendered markdown posts (Supabase `blog_posts`), agent-published with review queue, PostHog + consent |
| Docs | `website/docs.html` | Static docs: what/how/storage-and-search/quickstart/MCP/API. The `#storage` section is the destination of the working-set capacity notices (`#13998` ships `https://premiselabs.co/tortoise/docs#storage`, 0 redirect hops), written in those notices' non-technical voice (⛔ `#14948` wave 2 deleted the `test_website_docs_consistency.py` arm that pinned that voice against this block, so the WORDING is now ungraded — a human editing it is the only check); ⛔ The WORDING of the `#storage` block is what nothing grades (the pins that held it went with that suite). What IS graded — and this list is NOT exhaustive — is its `#storage` / `#mcp` / `#api` ANCHORS (`tests/test_own_site_fragment_targets.py`, `tests/test_harness_mcp_config.py`), the `#mcp` harness ROWS and their commands (`tests/test_harness_mcp_config.py`), its `.skill` links (`tests/test_onboarding_variants.py`), its contact address (`tests/test_contact_form.py`), its sitemap `<loc>` (`tests/test_website_sitemap_contract.py`) and the quickstart's API-key sentence (`tests/test_signup_form_safety.py`); the rest of the page stays the technical account |
| FAQ | `website/faq.html` | Design-objection FAQ at `/faq`: why relationships are stored, how EP confidence is computed, and pointers to pricing/legal for the commercial questions. Defers mechanism detail to `/docs` rather than restating it |
| Auth (single page) | `website/apps/dashboard/public/signup.html`, served at `/auth` by `website/apps/dashboard/functions/auth/index.ts` | Combined Log in / Sign up card — GitHub / Google / email+password (modal login + forgot-password) / API key; `/signin*` 301 → `/auth`; `/signup` is a redirect-free alias |
| Welcome | `website/apps/dashboard/public/welcome.html`, served at `/welcome` by `website/apps/dashboard/functions/welcome.ts` | **Recovery landing only.** The page renders `#loading` / `#error-state` / `#reset-panel` and nothing else — no team creation, no API-key reveal. Post-signup provisioning happens **in the dashboard** (first-run onboarding). `/welcome` 302s a **signed-in** visitor to the app (`/?claim=1` while a claim is pending); no cookie or a dead session 302s `/auth?next=…&stale=1`; an unreachable session store 503s. **Any `reset` present** + a valid session is the one case that renders the page — unless `env.ASSETS` is unbound, in which case it 503s instead |
| Invite accept | `website/apps/dashboard/public/invite-accept.html` | Public team-invite accept page (`/invite-accept?token=…`), reads `/v1/invites/info` |
| Dashboard | `website/apps/dashboard/` (React + Vite) | Session-gated app: Overview / API Keys / Graphs / Members / Billing / **Profile** (login methods + recovery banner, #1765) |
| Legal | `privacy.html` `tos.html` `license.html` `dpa.html` `security.html` | Compliance pages, linked from the footer of the pages that carry the site footer (`index`, `product`, `contact`, `faq`, `self-hosted`) — the legal pages themselves are hand-written documents whose footer is the revisions table. (`aviso-privacidad.html`, the Spanish LFPDPPP notice, was RETIRED in #9486: the controller is UK-resident, so `/aviso-privacidad` 301s to `/privacy`.) |

---

## 3. Auth flows

### Auth (single page — /auth, #1490/#1493; on the app origin since #4054)

```
/auth on app.premiselabs.co (functions/auth/index.ts serves the /signup asset)
  → Supabase PKCE OAuth (GitHub/Google) or email+password or API key
  → app.premiselabs.co/?claim=1 when a tt_ claim marker is in flight
  → the dashboard runs first-run onboarding (team + API key, reveal-once)
```

- `/auth` is served **on the app origin**. Both layers route there, and which one applies depends on
  the host: `/auth` 301s **unconditionally** in `website/functions/_middleware.ts` (covering
  `tortoise.*` and previews/dev); `/signup`, `/welcome` and `/invite-accept` are 301'd by the
  middleware's `APP_ONLY` branch **only on the exact `premiselabs.co` host**, and on the tortoise host
  by the static `website/_redirects`. The visitor lands where the session cookie lives.
- `/signin`, `/signin/`, `/signin.html` → **301 `https://app.premiselabs.co/auth` in ONE hop on BOTH
  marketing hosts** (measured 2026-11-12: the middleware `SIGNIN_ALIAS` branch is host-independent and
  names the app origin directly). The app origin has no `/signin` route at all (it 404s) — `/signin` is
  a marketing-host alias, not a session route.
- `/signup` variants serve the same page as a legacy alias (canonical `/auth`).
- **`/welcome` is not a provisioning page and not a rendered page by default** —
  `functions/welcome.ts` decides: signed in → 302 to the app (with `?claim=1` when the claim marker
  is in flight); no cookie / dead session → 302 `/auth?next=…&stale=1`; store unreachable → 503
  (terminal — a database blip must never be reported as "signed out"); **any `?reset` parameter** +
  a signed-in session → serves the reset-panel asset, the **one** rendered case (§2 Welcome). Team +
  API-key provisioning is the dashboard's first-run onboarding, not this page.

- **Claim branch:** an unclaimed `tt_` key pasted on the dashboard sets a
  non-secret `tt_claim_pending` cookie → OAuth `redirectTo` becomes
  `app.premiselabs.co/?claim=1` (never mints a stray team on welcome).
- **Invite branch:** `?invite_token=` is stashed (sessionStorage on the
  dashboard) → accept fires once `/api/session` reports a session → green
  "Welcome to the organization! Your membership is active." banner.
- **Recovery branch:** forgot-password (auth-page login modal) → GoTrue
  recover email → `/auth/confirm` (verifies the single-use `token_hash`, mints the
  session) → `/welcome?reset=1` → the `#reset-panel` → `POST /auth/update-password`.
  The emailed link is deliberately NOT `/welcome?reset=1`: that route requires a
  session, and a recovering user has none.

### Dashboard session gate (#4054)

The dashboard no longer renders an inline auth card. `main.jsx` asks
`GET /api/session` — the single source of session truth (`200 {user}` / `401` not signed in / `503`
store unreachable) — shows "Checking your session…" while it waits, and on **401** calls
`bounceToAuth(search, errorHash)` (`main.jsx`), which delegates to the pure module
`src/authBounce.js::authBounceTarget({ pathname: window.location.pathname, search, errorHash })`. That
builds a **same-origin** `/auth?<search>&next=<pathname+query>#<errorHash>` target, and `replace()`
(not `push`) is used, so Back cannot land on the signed-out page and re-trigger the bounce. The
**query string is preserved** (it carries the #1224 OAuth error banner) — minus two params the caller may not
supply: `next` (this module is its single writer) and `stale` (a server-gate verdict, not a deep link's) —
and, since #3930, the
**requested pathname** rides as `/auth`'s `next` — the one carrier the auth page reads. The auth page
re-validates that value (origin comparison + the route allowlist mirrored from `authBounce.js`:
`/welcome` and `/team` as single pages, `/admin` as a console subtree) before navigating, so a
forged absolute or protocol-relative value is ignored and the visitor lands on the app root. The
**fragment** is forwarded only when it carries OAuth error params (#1909), never a token — under the
BFF no fragment holds a credential.

Session-gated teams that log in by API key still get a full-page **Protect your account** screen
(connect GitHub/Google for key rotation/recovery).

The **Profile tab** (#1765) is the post-claim identity surface: login-method
inventory (`GET /v1/user/identity`), add GitHub/Google/email+password
(link-intent → vendored `linkIdentity` → link-commit), unlink (atomic
never-below-2 floor), and a recovery banner for single-login-method users
("your account is protected by only one login method…"). `teams.email` is
demoted to a contact field — identity facts live on the Supabase user.

---

## 4. Billing (Stripe)

Backend: `tortoise/hosted_api.py` + `tortoise/billing.py`.

| Endpoint | Purpose |
| --- | --- |
| `POST /v1/billing/checkout` | Stripe Checkout session for a validated price (team auth, catalog-validated) |
| `POST /v1/billing/portal` | Stripe Billing Portal session (upgrade/downgrade/cancel) — 404 until a customer exists |

Dashboard surface: **Upgrade CTA** (per-tier `checkout_price_id`) + **Manage
billing** (portal) on the overview/keys tabs (#310 Task 9). Tiers and limits
are canonical in `product/pricing.json`:

| Tier | $/mo (annual / monthly) | Graphs | Collaborators | API keys | Ingest / Store / Accelerated recall |
| --- | --- | --- | --- | --- | --- |
| Free | $0 | 1 | 1 | 2 | 500k starter / 250 MB / Shared |
| Solo | $15 / $19 | 2 | 1 | 5 | 2.5M / 1 GB / 75 MB |
| Builder (`pro`) | $20 / $25 | ∞ | 2 | ∞ | 3.5M / 1.25 GB / 100 MB |
| Team | $119 / $149 | ∞ | ∞ | ∞ | 20M / 7.5 GB / 600 MB |

Extra capacity (prepaid balance + optional spend caps): Ingest `$1.50 / 1M tokens` · Store `$0.50 / GB-mo` · Accelerated recall `$100 / GB-mo`. Billing is **per team**,
not per seat (#310/#432).

---

## 5. Target architecture (approved direction, 2026-08-14)

> ⚠️ **Host topology superseded (epic #11762):** the item below still says the product lands on
> `tortoise.premiselabs.co`. That host is now a **permanent 301** and the product is served at
> `premiselabs.co/tortoise` — read the URL in the ending state, not in the 2026-08-14 wording.
> What survives here unchanged is the *journey* (one Login control → `/auth`), which is why the
> list is kept rather than rewritten.

The user-approved end state for the auth/marketing surfaces:

1. **Product landing** — `tortoise.premiselabs.co` with a floating transparent
   top menu: only a cyan **Login** button top-right → routes to `/auth`.
2. **Auth page** — one page at `/auth` (combined login/signup card + Premise
   Labs logo; signin.html retired via 301); redirects to the dashboard on
   successful signup.
3. **Dashboard guard** — no OAuth session → redirect to `/auth` (replaces the
   inline auth card as the entry).
4. **Invite accept page** — same design language as the signup page.
5. **Dashboard** — `app.premiselabs.co` (React SPA).
6. **Stripe page** — subscription management (upgrade / downgrade / cancel),
   backed by `/v1/billing/checkout` + `/v1/billing/portal`.

> The new-design work was built into the **dashboard auth card** (#1148) and
> the **invite-accept prototype** (PR #1206: `docs/prototypes/` logo assets +
> `invite-accept.html` topbar with the Premise Labs logo). The combined-card
> design was subsequently applied to the static auth page (`/auth`, served
> from `signup.html` — #1287/#1490/#1493) and `/logo.png` ships from the
> website root (#1323).

---

## 6. Deploy pipeline

`.github/workflows/deploy-pages.yml` (on push to main touching `website/**`,
`tortoise/onboarding/**`, `product/pricing.json`, or the workflow file itself):

1. **deploy** — verifies the onboarding instructions mirror, syncs DNS, deploys
   `website/` → Pages project `premise-labs`. `admin/` is **not** staged here: the
   middleware 302s `/admin` to the app origin before any asset is read (#4171;
   the status is 302 not 301 per `SCOPE.md` §12 — #4409).
2. **deploy-dashboard** — two separate builds: `npm ci && npm run build` in
   `website/apps/dashboard` (the dashboard SPA), then the **blog admin** SPA in
   `website/apps/blog-admin`, copied into `website/apps/dashboard/dist/admin/`
   (#4171). It deploys `dist/` → Pages project `tortoise-dashboard`
   (the app origin: BFF + dashboard + console), then **polls
   app.premiselabs.co until the new bundle hash is served** (the #1086/#1109
   stale-bundle failure mode). Needs `SUPABASE_URL` / `SUPABASE_ANON_KEY` repo
   secrets — the blog-admin env guard throws at runtime, so a missing secret
   would ship a white-screen SPA
3. **verify-legal** — post-deploy E2E on legal pages + signup form safety

Manual deploy (not CI): `website/apps/dashboard/deploy.sh` (same wrangler
command) — the historical source of stale-bundle incidents (#1086, #1109);
avoid for the dashboard.

### Known-issues snapshot (2026-08-14) — all five resolved

The five issues tracked here at the time — #1280 (dashboard black screen), #1281 (topbar logo),
#1225 (post-signup cross-subdomain gap), #1151/#1190 (verify-legal red every deploy) — were all
closed by 2026-08-16. Current web-surface work is tracked on GitHub, not mirrored here; a snapshot
of closed issues reads as live breakage, which is why this table is now a note.

---

## 6.5 SEO & crawler surface (2026-08-17)

Multi-host sitemap + canonical setup added to fix the Google Search Console
coverage report (2026-08-17): "Alternate page with proper canonical tag" on
the 5 legal pages crawled via premiselabs.co, 404s on trailing-slash URLs,
duplicate product/index URLs without canonicals, and 401s on the gated
dashboard.

| Asset | Host | Notes |
| --- | --- | --- |
| `website/robots.txt` | `premiselabs.co` | advertises the **index** (`/sitemap.xml`), which names the three same-host children — the shape Google documents for an index. The retired host **301s** this file along with the sitemaps (`CRAWLER_SURFACE` in `functions/_middleware.ts`), so there is exactly one host a crawler can read it from. ⛔ `app.premiselabs.co/sitemap.xml` is **not** listed: that sitemap belongs to the separate `tortoise-dashboard` Pages project and is advertised by that project's own `apps/dashboard/public/robots.txt` (#11766) |
| `website/sitemap.xml` | `premiselabs.co` | **the conventional `/sitemap.xml` entry point** (#11615): a `<sitemapindex>` naming the three below, every `<loc>` on this host — the protocol's same-site rule for index files is **satisfied**, so the deviation record this row used to carry is deleted rather than reworded (#11766; it asserted the defect #11623 named). That satisfaction depends on the middleware: a root ASSET is not a page, so the retired host served its own 200 copy until `CRAWLER_SURFACE` 301'd it — measured 2026-11-12 (`tortoise.premiselabs.co/sitemap.xml` → 200, an index naming off-host children) |
| `website/sitemap-company.xml` | `premiselabs.co` | two URLs (`/`, `/contact`) — company page + contact form (the contact URL was added by #4705 and this row said "single URL" until 2026-11-09) |
| `website/sitemap-product.xml` | `premiselabs.co` | nine URLs, one per 200: `/tortoise` (the product page), then `docs`, `faq`, `self-hosted`, `security`, `license` **under** the prefix, and `/privacy`, `/tos`, `/dpa` at the company **root** (`LEGAL_AT_ROOT` — those govern the business, not the product). ⛔ `/tortoise/privacy` is a **404**, measured 2026-11-12, so it is not merely a redirect to avoid. The auth URLs are not in this sitemap: `/signin` 301s to `/auth`, and `/auth` itself lives on the app origin (#4054) |
| `website/llms.txt`, `website/llms-full.txt`, `website/setup.md`, `website/.well-known/mcp.json` | `premiselabs.co` | Agent-native discovery root files (#15902). Publicly staged (`config/pages-upload-classification.txt`; `setup.md` is allowlisted with `--include='/setup.md'` ahead of `--exclude='*.md'` in `deploy-pages.yml`) and 301'd off the retired host in one hop via `CRAWLER_SURFACE` |
| `website/_redirects` | **both** premise-labs hosts | trailing-slash 301s → extensionless canonicals; `/index.html → /`; `/sitemap_index.xml → /sitemap.xml` (the second convention tools probe, #11615); `.html` dedupe for non-auth pages. ⛔ Host-agnostic and applied AFTER the middleware on BOTH hosts (`website/_redirects:1-2`) — unlike the rows above, this file is not served, it RULES, and the tortoise host still depends on it for `/signup`, `/welcome` and `/invite-accept` (§ below). Narrowing this cell to one host is the drift no guard can see: `test_the_site_root_is_a_different_page_per_host` (deleted with `test_website_docs_consistency.py` by `#14948` wave 2) never read a markdown table, and no guard reads one now |
| `website/apps/dashboard/public/{robots.txt,sitemap.xml}` | `app.premiselabs.co` | Vite copies `public/` → `dist/` at build time; `dist/` is itself a build artifact (untracked since #3775 — built by `deploy.sh`, `deploy-pages.yml` and the `dashboard-js-tests` CI job before it is served), so `public/` is the only committed copy. This project advertises its own sitemap; the marketing index must not (#11766) |

Rules:
> **The sitemap index is same-host, and needs no deviation record.** Until #11766 `website/sitemap.xml`
> named children on three hosts while being served from all of them, which the Sitemaps protocol
> forbids for index files (`sitemaps.org`, *Using Sitemap index files*: an index "can only specify
> Sitemaps that are found on the same site as the Sitemap index file … not on …
> `http://yourhost.yoursite.com`" — a subdomain is the spec's own counterexample), and that row
> carried an `OVERRIDES:` line to say the departure was deliberate. Epic #11762 moved the product and
> the blog onto the one marketing host, so the **departure is gone**: every child is on
> `premiselabs.co`, the app origin's sitemap is its own project's business, and
> `tests/test_website_sitemap_contract.py::test_the_sitemap_index_is_a_same_host_index` holds the
> property (it was `test_every_sitemap_index_loc_is_on_the_indexes_own_host` until `#14948` wave 2
> moved the sitemap contracts; the host itself is read from the middleware's `COMPANY_ORIGIN`, so
> it cannot drift from where the pages are served).
>
> ⚠️ **Part of this SEO contract is OPEN (#3521):** `/auth` (and `/signup`) now 301 to the app
> origin, so treating them as `tortoise.*` canonicals would hand Google a redirect. The **sitemap**
> side is already done — `website/sitemap-product.xml` omits `/auth` — and since #11766 neither the
> sitemap nor `robots.txt` names an auth surface at all, but the **canonical** side is tracked by
> #3521 and NOT yet done (`public/signup.html` still carries
> `<link rel="canonical" href="https://tortoise.premiselabs.co/auth">`). The rest of this section
> describes the pre-#4054 contract for those URLs.

- **Host consolidation (the core fix, REPLACED by epic #11762):** the 2026-08-17 pass made the
  product surface canonical on `tortoise.premiselabs.co` and 301'd the company host's copies there.
  Epic #11762 **inverts that direction on the owner's 2026-11-10 decision**: there is ONE marketing
  host, `premiselabs.co` — company at the root, product at `/tortoise`, blog at `/blog` — and
  `tortoise.premiselabs.co` is a permanent 301 onto those paths. The consolidation property is
  unchanged (one reachable copy of every page, a 301 as the signal, scoped to the exact host so
  `127.0.0.1` and `*.pages.dev` keep the pass-through the E2E suite runs against); only the
  direction and the owner of each URL changed. The 2026-08-17 decision and its locks (the G-gate
  ③/⑨ contract in `docs/plans/2026-08-08-657-legal-pages-plan.md`) are superseded by this, not
  silently dropped.
- **Canonical tags:** all indexable pages carry `<link rel="canonical">` naming the URL that
  SERVES them (pinned per page by `tests/test_website_static.py::TestProductSetIsServedUnderTheOneHost`):
  `index.html` → `https://premiselabs.co/`, the product set → `https://premiselabs.co/tortoise[/<page>]`
  (`product.html` is the bare `/tortoise`), the legal pages the business owns → `https://premiselabs.co/<page>`
  at the ROOT. No page names `tortoise.premiselabs.co` — that host is a permanent 301, so a canonical
  naming it would point at a redirect back to the document serving it.
- **Auth-gated pages** (`welcome.html`, `invite-accept.html`) are `noindex,nofollow` and excluded from sitemaps. Signup stays indexable (a redirect-free alias of `/auth`); the legacy `/signin` URLs 301 → `/auth`. Keep `.html` auth URLs as-is — OAuth `redirectTo` and invite emails reference them directly.
- **Middleware** (runs before `_redirects`) consolidates the raw product assets onto the ONE
  canonical product URL: `/product`, `/product.html` and (on the product host) `/index.html` 301 →
  `premiselabs.co/tortoise`. They are duplicates of the root rewrite, not separate pages. The raw
  `.html` spellings of the product set normalize onto the extensionless form so the chain is one hop.
  The same block 301s the **crawler surface** (`CRAWLER_SURFACE`: `robots.txt`, `sitemap*.xml`, and the
  agent-native discovery root files `llms.txt`, `llms-full.txt`, `setup.md`, `.well-known/mcp.json`) off
  the retired host — they are root ASSETS, so no page branch matched them and the retired host served
  its own 200 copy of the index until #11766; pinned by
  `tests/test_middleware_host_consolidation.mjs`, which drives the real `onRequest`.
  **Residual (measured 2026-11-12):** the retired host still answers **200** for `/404` (the 404
  document; `/404.html` is a 308 to it) and for the static assets BOTH hosts share. `/index` and
  `/index.html` are 301'd on the retired host (they are the company homepage's raw duplicates).
  **`/contact` is no longer one of these (#13636).** It is a company page at the company ROOT and
  now 301s there like `/privacy`: it was the LAST **marketing** document served from two hosts
  (the 200 still served for `/404` above is not a page), because the
  company-root rows above hold the legal three and the `/contact` rules lived only in
  `website/_redirects` — which is **host-agnostic**: `/contact.html` and `/contact/` there collapse
  SPELLINGS of one page, they never move a page between hosts — so with no branch in the
  middleware `/contact` fell through to `context.next()` and Pages served `website/contact.html`
  with a 200 on both hosts. `CONTACT_AT_ROOT` (exact paths `/contact` and `/contact.html`) hands it
  to the one marketing host in one hop; the exact-path key is load-bearing, because `/contact/submit`
  is a POST endpoint (`functions/contact/submit.ts`) and a prefix row would turn it into a GET and
  drop the body.
  ⛔ **This paragraph used to argue the opposite** — "`/contact` is not [redirected] deliberately:
  adding company pages to this map one at a time is the hand-kept-list decay #11766 exists to undo,
  and the page carries `rel=canonical` to `premiselabs.co/contact`, so the duplicate is consolidated
  rather than competing". #13636 reversed that on the measured outcome: a canonical tag is a hint,
  and the duplicate was still live — Google reports it as "Alternate page with proper canonical
  tag", the exact class #11762 exists to remove — so "consolidated" described the intent, not the
  state. And the clean alternative is not available at this layer: `_redirects` cannot express a
  host-conditional rule, and a blanket "every non-product root path hands off" would 301 the shared
  static assets and the POST endpoints both hosts must still reach. So a set member IS the mechanism;
  a second company page is another member **with a row in
  `tests/test_middleware_host_consolidation.mjs`**, which is the part that keeps the list from
  decaying silently.
  **The company host's own `/index` is the same duplicate and is ALSO still 200** — the surviving
  twin of the paragraph above (measured: `_redirects` carries only `/index.html`). It is left as a
  recorded residual rather than fixed here, because the one-line fix is not one line: adding
  `/index  /  301` made `_in_scope_pages()` DROP `website/index.html` from the blog guard's pinned
  page set (`test_blog_guard_covers_every_served_indexable_page` red with
  `missing=['index.html']` — that suite was deleted by `#14948` wave 2, so this is now a RECORDED
  RESIDUAL WITH NO WITNESS, exactly as `tests/test_middleware_host_consolidation.mjs` states), since
  that derivation reads served-ness off the `/index` route while
  `index.html` is really served at `/`. The redirect would therefore NARROW a different guard's
  coverage — the silent-shrink class that pin exists to catch. The fix is to teach
  `_in_scope_pages()` that `index.html` lives at `/` FIRST, then add the row. Recorded so the next
  lane does not rediscover it as a fresh finding.
- **Search Console submission:** submit `https://premiselabs.co/sitemap.xml` — the index names the
  three same-host children, so they are submitted with it. The app origin's sitemap stays submitted
  from its own property, as it always was — the marketing index no longer names it (#11766).

## 6.6 Blog surface (2026-08-27)

- **Public:** `/blog` (index: card grid, tag filter, SSR) + `/blog/:slug` (article, SSR) via `website/functions/blog/[[path]].ts` — markdown→sanitized HTML, full SEO head (title/meta/OG/Twitter/JSON-LD BlogPosting + BreadcrumbList), canonical, consent.js + PostHog snippet, ASSETS fallback for static assets.
- **Agent API:** `website/functions/blog/api/posts/[[path]].ts` (#1795) — `X-Agent-Key` (sha256 vs `blog_agent_keys`); POST (default `draft` → review queue; `published` on explicit owner instruction, audited) + GET own post by slug (#17057) + optimistic-lock PATCH own posts + DELETE; rate-limited per surface. `website/functions/blog/api/images.ts` (#17059) — `POST /blog/api/images` uploads cover/inline images to the `blog-images` bucket (magic-byte MIME authority, slug/filename sanitised).
- **SEO:** dynamic `sitemap.xml` (published only) + RSS `feed.xml` (published only); a `/blog` + `/blog/…` rule in middleware 301s the **product** host to `premiselabs.co/blog` (`/blog/api/*` excluded — a 301 would turn a POST into a GET and drop the body; exact path-SEGMENT prefix, so `/blogpost` must not match). The blog is SERVED on the company host since #11762, so its sitemap is one of the three `robots.txt` advertises on that host (#11766).
- **Content:** Supabase `blog_posts`/`blog_agent_keys`/`blog_admins` (migration `20260827000001_blog_cms.sql`); admin SPA (ElDato editor port, #1798) served by the admin gate at `/admin` on the app origin — hash-routed (`#/`, `#/new`, `#/edit/:id`, `#/audit`), and for any `/admin/*` CLIENT route the gate falls through to `/admin/index.html` (real assets under `/admin/assets/…` pass through the asset router first); images in `blog-images` bucket.
- **Epic:** docs/epics/2026-08-27-tortoise-blog-cms/.

## 6.7 Icon surface (2026-11-09)

One mark, on every **Pages** origin (`premiselabs.co`, `tortoise.premiselabs.co`, `app.premiselabs.co`), at a URL that moves when the bytes do (#11407). ⚠️ **Not every origin:** the OAuth consent page is a Python string served from the API host (`tortoise/oauth.py:2210`, `_CONSENT_HTML`), it declares no icon, and that origin serves no `/favicon.ico` either (measured: 404) — tracked as **#11699**, and excluded here because no tree on disk holds the file it would have to point at.

| Asset | Where | Served as |
| --- | --- | --- |
| `favicon.ico` | `website/` **and** `website/apps/dashboard/public/` | `/favicon.ico` on both origins — 32 + 48 px PNG payloads |
| `favicon.png` | same two places | `/favicon.png` — 256 px, rounded tile, alpha |
| `apple-touch-icon.png` | same two places | `/apple-touch-icon.png` — 180 px, OPAQUE and square (iOS applies its own mask; pre-rounding double-rounds) |

- **Both copies are the same bytes, and that is asserted.** `app.premiselabs.co` is the separate `tortoise-dashboard` Pages project, so it needs its own copy at `public/` (vite copies `public/` → `dist/`); `tests/test_website_static.py::test_every_surface_declares_the_same_versioned_icon_set` fails if the two ever differ, which is the only thing stopping the two deployments drifting into two different tab icons.
- **The `rel` is graded on BOTH trees, by name.** A count of icon links cannot tell `rel="icon"` from `rel="apple-touch-icon"`, and iOS keys the home-screen bookmark off the latter alone — so the app pages are held to the same name-dispatching guard as the marketing pages (`sizes=` included), and `rel="apple-touch-icon"` swapped for `rel="icon"` reds. `mask-icon` and `apple-touch-icon-precomposed` are *different* relations and are not counted among the trio.
- **No page may blank its icon** (`<link rel="icon" href="data:,">`, the old dashboard SPA trick) **or use the wordmark**: `/logo.png` is 400×244, so a tab squashes it into an unreadable bar. ⚠️ On the MARKETING origin that file exists and is the wordmark; on the APP origin it does not exist at all (measured 2026-11-09: `app.premiselabs.co/logo.png` → 404), so the `signup`/`welcome` tags that pointed at it there were a broken icon request, not a squashed one. All THREE auth pages also draw that wordmark in their top bar — `signup.html:564`, `welcome.html:249`, and `invite-accept.html:87` and `:106` — each as `<img src="/logo.png" alt="Premise Labs" onerror="this.style.display='none'">`, so on the app origin the tag deletes itself and the wordmark slot renders nothing. Pre-existing, tracked as **#11687**, and NOT fixed here because shipping the asset changes what those auth screens look like — an unverified visual is worse than a missing one that looks deliberate.
- **Every href carries `?v=<sha256[:12]>`** of the file's own bytes. Cloudflare serves these with `max-age=14400` (measured: `curl -sI https://tortoise.premiselabs.co/favicon.ico` → `cache-control: public, max-age=14400, must-revalidate`) and a browser keeps a favicon far longer than any response header, so without a version the *old* artwork keeps drawing after a re-export. That four-hour edge cache is the floor of the problem, not its extent: a tab can hold the old mark across restarts, which no response header reaches. Re-exporting an icon without bumping the version fails the guard above. A query is honoured by the edge and by Chromium/Firefox; Safari's behaviour with a query-busted favicon is **not documented by Apple and reported inconsistently**, so if a stale mark ever survives a bump there, the next step is a content-hashed PATH (`/favicon-<sha12>.ico`) rather than a rollback — every source agrees a path change repaints.
- **Three documents are STRINGS in TypeScript, not pages on disk, so no glob reaches them.** They are listed separately in the guard's `self_rendered` map: the blog head in `website/functions/blog/_lib.ts` (also asserted in `tests/test_blog_seo_meta.mjs`), the sign-in interstitial in `website/apps/dashboard/functions/auth/confirm.ts`, and the admin gate's 403 shell in `website/apps/dashboard/functions/admin/[[path]].ts`. All three now declare the trio; before this, the two app-origin ones rendered a full `<head>` with no icon link at all and fell back to the UNVERSIONED `/favicon.ico`. ⚠️ `website/functions/_middleware.ts`'s refusal page is a deliberate EXCEPTION and stays unlinked — but NOT because linking would add a request: a page with no icon link still triggers the browser's implicit `/favicon.ico` probe, so that argument is false as stated. The reason is that it is a refusal screen: it already sets `Referrer-Policy: no-referrer` (verified at `_middleware.ts:148`), its job is to render and send the user nowhere, and a brand mark on it is not worth widening what the refusal path emits. Each is graded in `test_every_surface_declares_the_same_versioned_icon_set` through the same `_surface_icon_violations` predicate as a real page — rel dispatched by name, each of the trio required, `sizes=`, origin resolved, file existence under the SOURCE'S OWN serving root, and the `?v=` recomputed from the bytes. It is NOT an `href` substring match: that was the first cut, and it was rel-BLIND, so `rel="preload"`, a demoted `apple-touch-icon` and a commented-out tag all passed. Each source must render exactly ONE `<head>`, and the guard fails closed if a second document appears in the same file, rather than grading the first and reporting green for both.
- The `/admin` console (`website/apps/blog-admin/index.html`, staged to `dist/admin/` and served on the app origin) declares the same three, or a browser there falls back to the UNVERSIONED `/favicon.ico`. ⚠️ BOTH spellings are graded — the vite source AND its committed `dist/index.html` — because the built artifact is a TRACKED, served file and the repo's source-of-record (#7749): grading only the source while `dist/` kept the pre-fix head is how the deployed `/admin` document could still have had no icon at all with every assertion green.
- Regenerate the raster with `tools/build_site_icons.py --source <owner artwork>`; the source PNG is owner-side and deliberately NOT committed. The tool writes **both** copies (it mirrors into `apps/dashboard/public/` when `--out` is `website/`) ⚠️ but that mirroring is **not machine-checked** — the tool needs macOS `sips` and the owner's artwork, so no test drives it. What IS checked is its outcome: the byte-identity assertion reds if the two trees diverge, so a missed mirror cannot ship quietly. The remaining manual step is re-cutting `?v=<sha256[:12]>` across 14 marketing pages, the five dashboard entry points, `/admin` (both `apps/blog-admin/index.html` and its committed `dist/index.html`), and the three self-rendered heads (`website/functions/blog/_lib.ts`, `…/functions/auth/confirm.ts`, `…/functions/admin/[[path]].ts`) — 24 files in all (`git ls-files 'website/*.html' 'website/**/*.html' 'website/**/*.ts' | xargs grep -l '?v=' | wc -l` is the measurement; ⚠️ a plain `grep -rl` over `website/` also counts the UNTRACKED `apps/dashboard/dist/*.html` that `npm run build` creates, which is why it reads 29 in a worktree where the dashboard JS suite has run — measure the tracked tree, or you will "verify" a number the doc does not claim). The guard names whichever step was missed. ⚠️ A self-rendered head is a `grep` target, not a page: `grep -rl '?v=<old sha>' website/` is the complete list, and it must come back empty.

## 7. Key paths

| What | Where |
| --- | --- |
| Marketing pages | `website/*.html` |
| Auth pages (app origin) | `website/apps/dashboard/public/{signup,welcome,invite-accept}.html` |
| BFF + auth Functions | `website/apps/dashboard/functions/` |
| Host routing / auth 301s | `website/functions/_middleware.ts` |
| Security headers | `website/_headers` |
| Dashboard source | `website/apps/dashboard/src/main.jsx` |
| Dashboard build | `website/apps/dashboard/dist/` — a vite build artifact, untracked since #3775 (source is `src/` + `public/`; built by `deploy.sh`, `deploy-pages.yml` and the `dashboard-js-tests` CI job) |
| Brand logos | `website/assets/premiselabs-logo.png` · prototype copies `docs/prototypes/assets/logo-*.png` |
| Pricing (canonical) | `product/pricing.json` |
| Hosted API | `tortoise/hosted_api.py` (Fly `tortoise-y4mjjq`) |
| Billing | `tortoise/billing.py` |
| Deploy workflow | `.github/workflows/deploy-pages.yml` |
