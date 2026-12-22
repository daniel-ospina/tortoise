// securityHeaders.test.js — #3525.
//
// WHY THIS FILE EXISTS
// --------------------
// Two properties are easy to state and easy to lose silently:
//
//   1. No response that issues or clears a session/flow cookie is cacheable.
//      Cloudflare can strip `Set-Cookie` from a cached response, and the symptom
//      is an INTERMITTENT missing session — the same shape as the #3485 sign-out
//      loop, so it would be misdiagnosed. `_headers` cannot carry this guarantee
//      either: Cloudflare does not apply `_headers` to Pages Functions responses.
//   2. Every HTML-producing Function gets a Content-Security-Policy, and the
//      policy in `_headers` is byte-identical to the constant the code stamps.
//      `_headers` and the Functions are two copies of one value; without this
//      check they drift and one of the two silently weakens.
//
// The e2e suites (`tests/e2e/auth/*`) assert `no-store` per endpoint over the
// wire; this file is the cheap per-commit guard that fails the moment a NEW
// cookie writer, a lost `no-store`, or a drifted policy is introduced.
//
// The mechanism (esbuild-bundle the real TypeScript, drive it with real Request
// objects) is the one already established in `bffCsrfGuard.test.js`.
//
// WHAT EACH ASSERTION IS ANCHORED TO (learned in review)
// -----------------------------------------------------
// Each check is anchored to what the runtime uses, or to a cross-check that keeps
// a source-level scan non-vacuous — because a source scan has failure modes it
// cannot see: a commented-out line, and a value moved to a block nobody visits
// (the value is still in the file). So:
//   - the interstitial is checked by CALLING it and reading the real response
//     headers/body, not by regexing `confirm.ts`;
//   - each `_headers` value is compared inside the block that actually applies
//     to the surface (`/*` for marketing, `/*` + the four SPA paths);
//   - the four strict SPA paths are cross-checked against `public/_redirects`,
//     the file that decides which request paths serve the app document;
//   - the guarded-site list is cross-checked against every file that builds
//     `text/html` OR names a `.html` asset, so a new HTML producer — including
//     the `welcome.ts` asset-serving pattern, which has no `text/html` literal —
//     cannot be added unguarded;
//   - the cookie-writer scan is an UMBRELLA over a bare `set-cookie` substring
//     (any case, any quote style, any construction), so a call shape, an object
//     key, an array-of-pairs `HeadersInit`, a `const H = "Set-Cookie"`
//     indirection and a template-built `` `set-cookie${""}` `` are all caught;
//     the files allowed to name it without being writers are the three
//     hop-by-hop STRIP-LIST proxies, and their exemption is pinned (below);
//   - the CSP stamp scan counts AST SHAPE — an object property, a
//     `headers.set/append` argument, a member assignment, or a pair in an
//     array-of-pairs `HeadersInit` — so a stamp-shaped string, regex or template
//     cannot inflate the count;
//   - the two audited writers are exempt from the umbrella, and their exemption
//     is paid for structurally: a cookie write inside a function that builds a
//     `Response` must pair it with `no-store` (so a new cacheable helper fails
//     whatever spelling it uses, in a class method or a callback as much as a
//     top-level function);
//   - the scan walks BOTH projects' function trees, over every JS/TS extension.
//
// SOURCE SCANNING NEEDS A REAL LEXER, NOT A STATE MACHINE
// ------------------------------------------------------
// `stripComments` is a hand-rolled quote/regex scanner's job only if it is right
// about every construct — and it was wrong three times in review: it lost track
// of a quote inside a regex character class (`.replace(/[&<>"']/g)` in
// `confirm.ts`), of a nested template literal (`_lib.ts`), and of a `//` after a
// `:` (a ternary or object key). Each desync silently left comments in the
// "stripped" source, so a commented-out stamp still counted and the guard passed
// with the stamp dead. It is therefore NOT hand-rolled: `commentStrippedSource`
// deletes the exact comment ranges `@babel/parser` reports, changing nothing
// else — no transformation of code, so the scans below see the original source
// spelling. (esbuild's `transform` was tried and rejected: it preserves comments
// inside object literals, which is exactly where every stamp lives.)
//
// Declared exception: the stamp count is structural but file-wide, so a
// deliberately dead stamp still counts, and a stamp on a non-HTML response
// counts toward the file total (see the plan doc's `## Residuals`).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs'
import { dirname, join, relative, resolve, basename } from 'node:path'
import { fileURLToPath } from 'node:url'
import { buildSync } from 'esbuild'
import { parse } from '@babel/parser'

const here = dirname(fileURLToPath(import.meta.url))
const dashboardRoot = join(here, '..')
const websiteRoot = join(dashboardRoot, '..', '..')
const repoRoot = join(websiteRoot, '..')

// The two projects stamp the same relaxed value; each has its own module because
// a Pages project's `functions/` cannot import across project roots.
const DASHBOARD_HEADERS_TS = 'website/apps/dashboard/functions/_shared/security-headers.ts'
const MARKETING_HEADERS_TS = 'website/functions/_shared/security-headers.ts'
const DASHBOARD_SESSION_TS = 'website/apps/dashboard/functions/_shared/auth/session.ts'
const DASHBOARD_CONFIRM_TS = 'website/apps/dashboard/functions/auth/confirm.ts'
const DASHBOARD_FUNCTIONS = 'website/apps/dashboard/functions'
const MARKETING_FUNCTIONS = 'website/functions'

/**
 * The HTML-producing sites and the number of CSP stamps each must carry.
 *
 * A named list, not a heuristic: `welcome.ts` serves an HTML asset through
 * `env.ASSETS.fetch` and contains no `text/html` literal (it names the
 * `welcome.html` path instead), so no `text/html`-keyed scan would find it. Test
 * 7 cross-checks the other direction — every file that builds `text/html` OR
 * names a `.html` asset must appear here — so a new producer fails this guard.
 *
 * The COUNT is what makes it bite: `admin/[[path]].ts` constructs the shell
 * response on THREE separate return paths (the ASSETS passthrough, the
 * constructed shell, and `notAnAdmin()`'s 403), so a bare "references a
 * constant" check would still pass after one stamp was deleted.
 */
const HTML_SITES = [
  ['website/apps/dashboard/functions/auth/index.ts', 1],
  ['website/apps/dashboard/functions/welcome.ts', 1],
  ['website/apps/dashboard/functions/auth/confirm.ts', 1],
  ['website/apps/dashboard/functions/admin/[[path]].ts', 3],
  // 2026-11-19 (#10884/#10865 arm B): the consent route's refusal page. ONE
  // construction site (`consentRefusalPage`), so one stamp — and arriving with no
  // stamp at all would have been a page whose URL carries a per-attempt key,
  // served with no policy. It is the fifth HTML producer in this list.
  ['website/apps/dashboard/functions/_shared/auth/consent-refusal.ts', 1],
  // TWO HTML paths: the root marketing document (`RELAXED_CSP`) and the stray
  // authorization-response refusal (#10088 ask 3), which stamps the strict
  // credential-refusal policy — see `STRICT_LOCAL_POLICY` below.
  ['website/functions/_middleware.ts', 2],
  ['website/functions/blog/_lib.ts', 1],
]

/**
 * The policy constant each HTML-producing site is entitled to stamp.
 *
 * The COUNT above proves the stamps are live; this proves they are the RIGHT
 * one. A count alone accepts `ADMIN_CSP` swapped for `RELAXED_CSP` in
 * `admin/[[path]].ts`, which would move the admin console from `script-src 'self'`
 * to `'unsafe-inline'` plus the broad origin set with every test green.
 *
 * `strictCspWithNonce` is a call, not a constant — the same value `isCspValue`
 * already accepts for this site's stamp.
 *
 * An ARRAY means "this site serves more than one HTML path, and the EXACT set of
 * policies its stamps must name is this one" — one policy per path, no more and
 * no fewer. `_middleware.ts` is the only such site: `/` renders the marketing
 * document, the refusal renders a page that must make no outbound request at all.
 */
const HTML_SITE_POLICY = {
  'website/apps/dashboard/functions/auth/index.ts': 'RELAXED_CSP',
  'website/apps/dashboard/functions/welcome.ts': 'RELAXED_CSP',
  'website/apps/dashboard/functions/auth/confirm.ts': 'strictCspWithNonce',
  'website/apps/dashboard/functions/admin/[[path]].ts': 'ADMIN_CSP',
  'website/apps/dashboard/functions/_shared/auth/consent-refusal.ts': 'CONSENT_REFUSAL_CSP',
  'website/functions/_middleware.ts': ['RELAXED_CSP', 'STRAY_RETURN_CSP'],
  'website/functions/blog/_lib.ts': 'RELAXED_CSP',
}

/** The four request paths that must serve the SPA document under `STRICT_CSP`. */
const STRICT_PATHS = ['/', '/team', '/team/', '/index.html']

/**
 * The `_redirects` DESTINATIONS that serve the app document — a 200-rewrite to
 * one of these answers the request with the SPA itself, so its SOURCE path must
 * be pinned to `STRICT_CSP`.
 *
 * Three spellings, because the destination is a fact about the SERVED document
 * rather than about one way of writing it: `/` is what `_redirects` uses today,
 * `/index.html` names the same asset, and `index.html` is the slash-less variant
 * Pages also resolves. The cross-check used to require the destination to be `/`
 * EXACTLY, so an `X /index.html 200` rewrite was dropped BEFORE the pin check and
 * served the session-bearing app under the relaxed policy with the suite green
 * (#4768 gap 4). `STRICT_PATHS` above is what the source path is then held to.
 */
const APP_DOCUMENT_DESTINATIONS = new Set(['/', '/index.html', 'index.html'])

/**
 * The CSP stamp scan reads AST SHAPE (see `stampCount`), not text: a stamp is an
 * object property `"Content-Security-Policy": <const>`, a
 * `headers.set/append("Content-Security-Policy", <const>)` call, an
 * `h["Content-Security-Policy"] = <const>` assignment, or a pair in an
 * array-of-pairs `HeadersInit` (`new Headers([["Content-Security-Policy",
 * <const>]])`). A whole-file
 * regex was tried first and rejected — it counted a stamp-shaped string or regex
 * as a stamp, so a file with zero live stamps could pass.
 *
 * KNOWN FALSE POSITIVE (fail-closed): building the header NAME as an expression
 * (`headers.set(HEADER, RELAXED_CSP)`, or an INTERPOLATED template literal
 * `` `Content-${x}` `` — an interpolation-FREE template key IS read, see
 * `cspHeaderName`) is not counted, so the guard reddens and names the file. It
 * cannot resolve an identifier, and the fix is to name the header at the stamp
 * site. A stamp on a
 * NON-HTML response still counts toward the file total — a source count is not
 * reachability (see the plan doc's `## Residuals`).
 */
/**
 * The two audited cookie writers. They are exempt from the file-level umbrella
 * scan below, so the exemption is paid for STRUCTURALLY: a cookie write inside a
 * function that builds a `Response` must pair it with `no-store` (see
 * `cookieWritesWithEnclosingFunction`). Review proved both cheaper alternatives
 * wrong: a file-level COUNT of write statements missed an aliased header name
 * (`const H = "Set-Cookie"`) and reddened CI on a harmless extraction of the two
 * append loops into one helper, and a rule over only TOP-LEVEL functions missed
 * a class method, a `Response.json` helper, an aliased constructor and a
 * top-level callback — all of which the count had caught.
 */
const AUDITED_COOKIE_WRITERS = new Set([DASHBOARD_SESSION_TS, DASHBOARD_CONFIRM_TS])

/**
 * The four hop-by-hop proxy files strip an UPSTREAM `set-cookie`; they name the
 * header in a comma-terminated array entry and never write a cookie themselves.
 * They are the only files allowed to name the literal without being writers.
 *
 * The exemption is pinned by SHAPE: each must name `set-cookie` EXACTLY ONCE, as
 * a comma-terminated array entry, and match no write form. Pinning with the
 * write form alone was a hiding place — an aliased writer
 * (`const H = "Set-Cookie"; headers.set(H, v)`) added to one of these files
 * matched neither the pin nor (being skipped) the umbrella. The exactly-once
 * rule closes it: a second mention of the token fails the pin whatever shape it
 * takes.
 */
const STRIP_LIST_FILES = new Set([
  'website/apps/dashboard/functions/api/v1/[[path]].ts',
  'website/apps/dashboard/functions/api/provision.ts',
  'website/apps/dashboard/functions/blog/api/[[path]].ts',
  // #4178: the Supabase-directed Token Handler for the blog-admin console.
  'website/apps/dashboard/functions/api/sb/[[path]].ts',
])

/**
 * The UMBRELLA the offender scan uses: a bare `set-cookie` substring, any case.
 *
 * Deliberately NOT anchored to a quote or a call/key shape. The original
 * bare-token scan caught an indirection (`const H = "Set-Cookie"; headers.set(H,
 * v)`) and an array-of-pairs `HeadersInit`; the shape-anchored regex that
 * replaced it silently lost both, and a quoted-literal regex then lost the
 * template-built `` `set-cookie${""}` `` form — regressions caught in this
 * guard's review. A bare substring catches every construction that still spells
 * the token.
 *
 * It is also deliberately FAIL-CLOSED OVER ANY MENTION, not just writes: a
 * read-only use (`res.headers.get("set-cookie")`) in a new file fails too. That
 * is intended — a new file that names the header must be classified once, as an
 * audited writer or as a strip-list proxy — and the failure message says so.
 * The only known evasion is a fully obfuscated name (`"set-" + "cookie"`); that
 * is a documented residual (the plan doc's `## Residuals`), not a hole this
 * scan can close.
 */
const COOKIE_MENTION = /set-cookie/i

/** A `set-cookie` WRITE statement — the call, the object key, the pairs element. */
const COOKIE_WRITE =
  /\.(?:append|set)\(\s*["'`]set-cookie["'`]|["'`]set-cookie["'`]\s*:|\[\s*\[\s*["'`]set-cookie["'`]/gi

/**
 * The CSP constants the stamp scan recognises, and the value shapes a stamp may take.
 */
const CSP_CONSTANTS = new Set(['RELAXED_CSP', 'STRICT_CSP', 'ADMIN_CSP'])

/** Every name a policy binding may carry (the constants plus the nonce factory). */
const POLICY_NAMES = new Set([...CSP_CONSTANTS, 'strictCspWithNonce'])

/**
 * The ONE locally-declared policy constant the guard accepts, per site, and why it
 * is deliberately NOT in `CSP_CONSTANTS`.
 *
 * `website/functions/_middleware.ts` serves two HTML responses: the root marketing
 * document (`RELAXED_CSP`, audited above) and the stray authorization-response
 * refusal (#10088 ask 3), which arrives CARRYING an authorization code and must
 * therefore make NO outbound request at all — not even the analytics/beacon origins
 * `RELAXED_CSP` deliberately allows (see the exception recorded in
 * `website/functions/_shared/security-headers.ts`). That policy is declared locally
 * rather than in the shared module because it is not one of the audited marketing
 * policies: adding it there would put a beacon-less policy into the set §3/§4
 * iterate and invite exactly the "unify them" edit that would relax a page holding
 * a credential.
 *
 * Its dashboard sibling is `consent-refusal.ts` (#10884/#10865 arm B): the consent
 * route's failure page, reached by a URL carrying `attempt_key`, held to the same
 * no-outbound rule for the same reason.
 *
 * Accepting the NAME is scoped to the declaring file: in every other file an
 * identifier outside `CSP_CONSTANTS` still records as `(Identifier)` and fails the
 * entitlement check, so this cannot become a general escape hatch. The VALUE is
 * checked separately (`test('the credential-refusal policy is a no-outbound policy…')`)
 * — otherwise a later edit could keep the name and swap in a relaxed value with
 * every assertion green, which is the exact regression this file exists to stop.
 */
const STRICT_LOCAL_POLICY = {
  'website/functions/_middleware.ts': 'STRAY_RETURN_CSP',
  // The SECOND credential-refusal surface, and the first under the dashboard project
  // (#10884/#10865 arm B). `/api/consent/start`'s failure page is reached by a URL
  // carrying `attempt_key` and `state`, so the same rule applies for the same reason:
  // no outbound request at all, the analytics beacon included. It is declared locally
  // rather than in `_shared/security-headers.ts` for the reason stated above — the
  // dashboard's audited set must not grow a beacon-less policy. The VALUE is still
  // pinned, by the test below, which iterates this map.
  'website/apps/dashboard/functions/_shared/auth/consent-refusal.ts': 'CONSENT_REFUSAL_CSP',
}

/** The local policy names `relPath` may stamp, or null when it may stamp none. */
function localPolicyNames(relPath) {
  const name = STRICT_LOCAL_POLICY[relPath]
  return name ? new Set([name]) : null
}

// ── the beacon allowances, shared by §3 (served interstitial) and §4b ────────
//
// Cloudflare Web Analytics is on for this zone, so the edge injects an SRI-pinned
// `https://static.cloudflareinsights.com/beacon.min.js/<version>` tag into HTML
// responses whose REQUEST carries `Accept: text/html` (not a User-Agent test).
//
// Its RUM payload goes to THIS ORIGIN, not to a third party (#4706). Under
// automatic injection the tag carries `data-cf-beacon.version`, and both of the
// beacon's send sites fall back to the RELATIVE `/cdn-cgi/rum?…` in exactly that
// case: `j = window.__cfBeacon.send?.to ?? (window.__cfBeacon.version === undefined
// ? 'https://cloudflareinsights.com/cdn-cgi/rum' : null)` feeds the sender as its
// URL override, and `null` means the relative default. The absolute host is the
// MANUAL-embed path only (a snippet with no `version`) — Cloudflare's FAQ says the
// same: "For automatic injection, this will be the same domain, so ensure your
// `connect-src` includes `'self'`." Measured in a real browser on all eight
// deployed surfaces: every RUM POST → `https://<host>/cdn-cgi/rum` (HTTP 204) and
// ZERO requests to `cloudflareinsights.com` — with the origin removed from
// `connect-src`, and without a single CSP refusal.
//
// So the two halves assert OPPOSITE things: `script-src` MUST name the script
// origin (dropping it blocks the tag — silent analytics loss plus a console error,
// the regression that shipped), and `connect-src` MUST NOT name the third-party
// RUM host (re-adding it is a widening, not a fix).
const BEACON_SCRIPT_ORIGIN = 'https://static.cloudflareinsights.com'
const BEACON_MANUAL_RUM_ORIGIN = 'https://cloudflareinsights.com'

// ── the consent-gated ad-tag origin (#7633) ─────────────────────────────────
//
// The X/Twitter conversion tag is `https://static.ads-twitter.com/uwt.js`. It is
// injected by the consent-gated container `GTM-WQR34GSC` — NOT by any page here —
// which is why `git grep ads-twitter` matches nothing in-tree and why its absence
// from `script-src` looked like an accident rather than a gap. That absence was
// the whole defect: the tag was requested, CSP-blocked on BOTH origins, silently
// never fired, and logged a console violation on a page whose contract is zero
// console errors — with no red check anywhere.
//
// The surface is bounded by `website/consent.js`, which is loaded by the
// pre-#3501 pages ONLY (see its references): it loads GTM when consent is
// `granted`, so the SPA document — `STRICT_CSP` — never reaches it, and the origin
// belongs in the two RELAXED policies and NOWHERE ELSE. Admitting it to a strict
// policy would be gratuitous: a wider `script-src` on the surface that USES the
// session, for a tag that never loads there.

/** The X conversion tag's script origin, as a bare host source. */
const X_TAG_SCRIPT_ORIGIN = 'https://static.ads-twitter.com'

/** The policies entitled to admit it — the ones a consent-granted GTM can reach. */
const CONSENT_TAG_POLICIES = new Set(['marketing.RELAXED_CSP', 'dashboard.RELAXED_CSP'])

/**
 * `script-src` of a policy value as tokens. Absent directive returns `null` so a
 * caller can tell "no script-src" (which falls back to `default-src`) from an
 * empty one — both would admit nothing here, but only one is a policy edit.
 */
function scriptSrcTokens(value) {
  const directive = value.split('; ').find((d) => d === 'script-src' || d.startsWith('script-src '))
  return directive === undefined ? null : directive.replace(/^script-src\s*/, '').split(/\s+/).filter(Boolean)
}

/**
 * The pinned value of every policy expression, keyed the same way as the scan in
 * §4b. The per-directive checks can only prove the beacon is PRESENT; they say
 * nothing about a token added ALONGSIDE it, and a weakening written into a
 * constant and its `_headers` copies together is internally consistent — §4's
 * byte-identity test compares the copies to each other, so it stays green
 * (verified: adding `'unsafe-eval'` or `*` to `STRICT_CSP` and its four `_headers`
 * blocks passed the whole suite). A pin is what makes "a policy changed" a
 * reviewed edit: a legitimate change (a new tag origin, or #4706 dropping the
 * beacon) updates this table in the same commit, which is the operational
 * constraint the plan doc already states.
 *
 * The interstitial's entry uses the nonce sentinel `TESTNONCE`, so it is the
 * value §3 compares against the SERVED policy with its per-response nonce masked
 * out. That is why the served check cannot be satisfied by the sentinel alone.
 */
const PINNED_POLICIES = {
  'marketing.RELAXED_CSP':
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://static.cloudflareinsights.com https://cdnjs.cloudflare.com https://us-assets.i.posthog.com https://www.googletagmanager.com https://connect.facebook.net https://challenges.cloudflare.com https://static.ads-twitter.com; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; font-src 'self' data:; connect-src 'self' https://*.supabase.co https://api.premiselabs.co https://us.i.posthog.com https://us-assets.i.posthog.com https://www.googletagmanager.com https://www.google-analytics.com https://region1.google-analytics.com https://connect.facebook.net https://www.facebook.com https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com https://www.youtube-nocookie.com https://player.vimeo.com; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
  'dashboard.RELAXED_CSP':
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://static.cloudflareinsights.com https://cdnjs.cloudflare.com https://us-assets.i.posthog.com https://www.googletagmanager.com https://connect.facebook.net https://challenges.cloudflare.com https://static.ads-twitter.com; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; font-src 'self' data:; connect-src 'self' https://*.supabase.co https://api.premiselabs.co https://us.i.posthog.com https://us-assets.i.posthog.com https://www.googletagmanager.com https://www.google-analytics.com https://region1.google-analytics.com https://connect.facebook.net https://www.facebook.com https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com https://www.youtube-nocookie.com https://player.vimeo.com; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
  'dashboard.STRICT_CSP':
    "default-src 'self'; script-src 'self' https://static.cloudflareinsights.com; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
  'dashboard.ADMIN_CSP':
    "default-src 'self'; script-src 'self' https://static.cloudflareinsights.com; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; font-src 'self' data:; connect-src 'self' https://*.supabase.co wss://*.supabase.co; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
  'dashboard.strictCspWithNonce':
    "default-src 'self'; script-src 'nonce-TESTNONCE' https://static.cloudflareinsights.com; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
}

/**
 * Everything wrong with one policy VALUE, as a list. Used by §4b, which scans
 * all five declared policies; §3 checks the SERVED interstitial against the pin
 * (the same value, whole-string, which is strictly stronger).
 */
function policyProblems(name, value) {
  const wrong = []
  const parts = value.split('; ')
  const byDirective = new Map(
    parts.map((d) => {
      const sp = d.indexOf(' ')
      return [d.slice(0, sp), d.slice(sp + 1)]
    }),
  )
  // A repeated directive is malformed, and the two consumers disagree about it:
  // this Map keeps the LAST while a browser honours the FIRST. Reject it rather
  // than silently reading the wrong one.
  if (byDirective.size !== parts.length) {
    wrong.push(`${name}: duplicate directive — a browser honours the first, this scan the last`)
  }
  const scriptSrc = byDirective.get('script-src') || ''
  const connectSrc = byDirective.get('connect-src') || ''
  const tokens = (directive) => directive.split(/\s+/).filter(Boolean)

  // TOKEN match, never substring: `https://static.cloudflareinsights.com.evil.test`
  // contains the origin as a prefix and would satisfy an `includes()` — a guard
  // that passes on an origin the browser does not treat as ours.
  if (!tokens(scriptSrc).includes(BEACON_SCRIPT_ORIGIN)) {
    wrong.push(`${name}: script-src omits ${BEACON_SCRIPT_ORIGIN}`)
  }
  if (tokens(connectSrc).includes(BEACON_MANUAL_RUM_ORIGIN)) {
    wrong.push(
      `${name}: connect-src names ${BEACON_MANUAL_RUM_ORIGIN} — that is the MANUAL-embed ` +
        `RUM endpoint; automatic injection POSTs to this origin's own /cdn-cgi/rum (#4706)`,
    )
  }
  // A nonce policy is exempt from nothing here: the edge tag carries no nonce, so
  // a nonce-only `script-src` blocks it. Host sources ARE honoured alongside a
  // nonce — but only while `'strict-dynamic'` is absent, because with it the
  // browser IGNORES every host-source in script-src and blocks the tag. The
  // comment used to assert that assumption; this asserts it instead.
  if (tokens(scriptSrc).some((t) => t.toLowerCase() === "'strict-dynamic'")) {
    wrong.push(
      `${name}: 'strict-dynamic' is present — it makes the browser ignore every ` +
        `host-source in script-src, so ${BEACON_SCRIPT_ORIGIN} would NOT load the tag`,
    )
  }
  // `script-src-elem`, when present, overrides `script-src` for `<script src>`
  // elements — the injected tag is one, so naming the origin only in `script-src`
  // would be inert. `script-src-attr` governs inline event handlers and
  // `javascript:` URLs ONLY: it cannot affect a `<script src>` element, so its
  // presence is not a beacon risk and must NOT redden this (adding it is a
  // legitimate hardening of the `'unsafe-inline'` policies).
  if (byDirective.has('script-src-elem')) {
    wrong.push(
      `${name}: script-src-elem overrides script-src for <script src> — ` +
        `this scan cannot prove the tag loads; remove it or model it here`,
    )
  }
  return wrong
}

function isCspValue(node, extraNames = null) {
  if (!node) return false
  if (node.type === 'Identifier') {
    return CSP_CONSTANTS.has(node.name) || Boolean(extraNames?.has(node.name))
  }
  if (node.type === 'CallExpression' && node.callee?.type === 'Identifier') {
    return node.callee.name === 'strictCspWithNonce'
  }
  return false
}

/** The string value of an object key / argument node, when it is a literal name. */
function nameOf(node) {
  if (node?.type === 'StringLiteral' || node?.type === 'Literal') return String(node.value)
  if (node?.type === 'Identifier') return node.name
  return null
}

/**
 * The method name of a member call on a headers-like object in the DIRECT
 * member-call spellings, including the optional-chained ones (`h?.set(…)`,
 * `h.set?.(…)`), or null when the node is not a member call. Callers filter the
 * result on `set`/`append`; this helper only reads the name.
 *
 * `@babel/parser` gives an optional chain two different node types —
 * `OptionalCallExpression` with an `OptionalMemberExpression` callee — so a scan
 * that checks only `CallExpression`/`MemberExpression` silently drops that
 * spelling. The regex this AST reader replaced matched it, so dropping it is a
 * REGRESSION in coverage, not a tightening.
 *
 * NOT read: an indirection that does not spell `<expr>.set(...)` — a computed
 * template callee (`h[`set`](…)`), a destructured or aliased method
 * (`const { set } = h`), and `.call`/`.apply`/`.bind` forwarding. Those evade
 * every scan here and are tracked with the other completeness gaps (see the plan
 * doc's `## Residuals` and the guard-gaps issue); this helper deliberately does
 * not claim them.
 */
function headerCallMethod(node) {
  if (node?.type !== 'CallExpression' && node?.type !== 'OptionalCallExpression') return null
  const callee = node.callee
  if (callee?.type !== 'MemberExpression' && callee?.type !== 'OptionalMemberExpression') return null
  return nameOf(callee.property)
}

/**
 * The lower-cased CSP header name when `node` is a STRING LITERAL, else null.
 *
 * Header names are case-insensitive (RFC 9110), so a `"content-security-policy"`
 * stamp is the same header as the canonical spelling; and a name held in a
 * VARIABLE or built at runtime is unreadable to this scan. Both are treated as
 * "may be the CSP header" rather than skipped: a browser INTERSECTS two CSP
 * policies, so a beacon-less second stamp beside a valid one narrows the served
 * policy and blocks the beacon.
 */
function cspHeaderName(node) {
  if (node?.type === 'StringLiteral' || node?.type === 'Literal') {
    return String(node.value).toLowerCase()
  }
  // A template key with NO interpolation IS the same literal: `h.set(`Content-Type`, m)`.
  // An interpolation-free template was read by the regex this AST reader replaced,
  // so dropping it would be a regression, not a tightening. An INTERPOLATED
  // template stays unreadable on purpose: the callers fail closed on null.
  if (node?.type === 'TemplateLiteral' && node.expressions?.length === 0) {
    return String(node.quasis?.[0]?.value?.cooked ?? '').toLowerCase()
  }
  return null
}

/**
 * Blank the given `[start, end)` ranges so the scan below sees structure, not text.
 */
function withoutRanges(source, ranges) {
  let out = ''
  let at = 0
  for (const [start, end] of [...ranges].sort((a, b) => a[0] - b[0])) {
    if (start < at || end <= start) continue
    out += `${source.slice(at, start)} ` // a space keeps token separation
    at = end
  }
  return out + source.slice(at)
}

/**
 * Parse with the plugin set the extension needs: TypeScript everywhere, plus the
 * JSX plugin for `.tsx`/`.jsx` (in a `.ts` file the JSX plugin would make a
 * `<Foo>bar` type assertion ambiguous, so it is not enabled there).
 */
function parseSource(source, relPath = 'file.ts') {
  const jsx = /\.[jt]sx$/.test(relPath)
  return parse(source, {
    sourceType: 'module',
    plugins: jsx ? ['typescript', 'jsx'] : ['typescript'],
  })
}

/** `commentStrippedSource` for a repo-relative path. */
function commentStripped(relPath) {
  return commentStrippedSource(readFileSync(join(repoRoot, relPath), 'utf8'), relPath)
}

/**
 * Remove comments by deleting the exact ranges `@babel/parser` reports.
 *
 * Nothing else is touched — no code is transformed, re-printed or minified — so
 * the scans see the original source spelling (a stamped header key and the
 * constant beside it keep their identifiers, which a minifying pass would not
 * guarantee). A parse failure throws, which fails every test that scans: that is
 * the intended fail-closed direction.
 *
 * A hand-rolled quote/regex scanner is NOT used. It was wrong three times in
 * review — a quote inside `/[&<>"']/`, a nested template literal, and a `//`
 * after a `:` each desynced it, so comments silently survived and a
 * commented-out stamp still counted. `esbuild`'s `transform` was tried too and
 * rejected: it PRESERVES comments inside object literals, which is exactly where
 * every stamp lives.
 */
function commentStrippedSource(source, relPath = 'file.ts') {
  const ast = parseSource(source, relPath)
  return withoutRanges(source, (ast.comments ?? []).map((c) => [c.start, c.end]))
}

/** Walk every node of a babel AST (objects and arrays), skipping location metadata. */
function visitNodes(node, fn) {
  if (!node || typeof node !== 'object') return
  if (Array.isArray(node)) {
    for (const child of node) visitNodes(child, fn)
    return
  }
  fn(node)
  for (const key of Object.keys(node)) {
    if (key === 'loc' || key === 'leadingComments' || key === 'trailingComments') continue
    visitNodes(node[key], fn)
  }
}

function functionNodes(ast) {
  const out = []
  visitNodes(ast.program, (node) => {
    if (
      node.type === 'FunctionDeclaration' ||
      node.type === 'FunctionExpression' ||
      node.type === 'ArrowFunctionExpression' ||
      node.type === 'ClassMethod' ||
      node.type === 'ObjectMethod' ||
      node.type === 'ClassPrivateMethod'
    ) {
      out.push(node)
    }
  })
  return out
}

/**
 * Count real CSP stamp APPLICATIONS, from AST shape.
 *
 * A whole-file regex was tried first and rejected: it counted a stamp-shaped
 * STRING or REGEX as a stamp, so a file with zero live stamps could pass
 * (review deleted a file's only stamp and added
 * `const NOTE = 'x "Content-Security-Policy": RELAXED_CSP'`). Counting only the
 * four shapes that actually stamp a header — an object property
 * `"Content-Security-Policy": <const>`, a `headers.set/append("Content-Security-Policy", <const>)`
 * call, an `h["Content-Security-Policy"] = <const>` assignment, and a pair in an
 * array-of-pairs `HeadersInit` — cannot be
 * inflated by any string, template or regex, because text is
 * not a property, an argument, an assignment target or a pair. A header name BUILT as an expression (a variable,
 * a concat, a computed key) counts as an UNATTRIBUTABLE stamp — fail-closed, and
 * the surplus above the expected count names the file.
 */
function countStamps(ast, extraNames = null) {
  let count = 0
  visitNodes(ast.program, (node) => {
    // The same header-name reading as `stampConstants`: case-insensitive, and a
    // computed object key or an unreadable `.set/append` name FAILS CLOSED (counts
    // as a stamp) because a browser INTERSECTS a second CSP — a beacon-less
    // second stamp beside a valid one narrows the policy and blocks the beacon.
    // The over-capture (`map.set(k, n + 1)`, `out[i] = html`) is the documented
    // residual that moved the blog's allocator into `_shared/`; narrowing it by
    // the VALUE's shape opened a fail-open hole (an unreadable name + a literal
    // policy went uncounted), so the shapes are pinned by the reader test below.
    if (node.type === 'ObjectProperty') {
      const name = cspHeaderName(node.key)
      if (name === 'content-security-policy' && isCspValue(node.value, extraNames)) count += 1
      else if (node.computed && name === null) count += 1
      return
    }
    const method = headerCallMethod(node)
    if (method === 'set' || method === 'append') {
      const name = cspHeaderName(node.arguments?.[0])
      if (name === 'content-security-policy' && isCspValue(node.arguments?.[1], extraNames)) count += 1
      else if (name === null) count += 1
    }
    // A third stamp shape: `h["Content-Security-Policy"] = CONST`.
    if (node.type === 'AssignmentExpression' && node.left?.type === 'MemberExpression') {
      const name = cspHeaderName(node.left.property)
      if (name === 'content-security-policy' && isCspValue(node.right, extraNames)) count += 1
      else if (name === null && node.left.computed) count += 1
    }
    // A FOURTH stamp shape: a pair in an array-of-pairs `HeadersInit` —
    // `new Headers([["Content-Security-Policy", RELAXED_CSP]])`. Modelled in BOTH
    // scans because `nonLiteralContentTypes` already models it for `Content-Type`,
    // and a browser INTERSECTS two CSPs, so a pair carrying a beacon-less policy
    // narrows the served policy exactly as a second `.set` does. Without this arm
    // the shape is invisible: the count stays at the pinned value and every
    // name/entitlement assertion stays green while the header is narrowed (#4768
    // gap 5 — verified green before this arm existed).
    //
    // ATTRIBUTION ONLY — deliberately NO fail-closed arm for an unreadable first
    // element, unlike the three shapes above. A 2-element array does not, on its
    // own, signal a headers pair: `Object.entries()` pairs, `[key, value]` tuples
    // and `.map()` callbacks all present that shape, and failing closed on them
    // reds files that stamp no header at all (measured on this tree: the
    // fail-closed form adds +3 to `blog/_lib.ts` and +1 to `auth/confirm.ts`).
    // `nonLiteralContentTypes` draws the same bound for `Content-Type`. The bound
    // is named in the plan doc's `## Residuals` and pinned by the reader test.
    if (node.type === 'ArrayExpression' && node.elements?.length === 2) {
      if (
        cspHeaderName(node.elements[0]) === 'content-security-policy' &&
        isCspValue(node.elements[1], extraNames)
      ) {
        count += 1
      }
    }
  })
  return count
}

function stampCount(relPath) {
  return countStamps(
    parseSource(readFileSync(join(repoRoot, relPath), 'utf8'), relPath),
    localPolicyNames(relPath),
  )
}

/**
 * CSP constant/call names LOCALLY declared in a file. A stamp resolved only by
 * NAME is satisfiable by a local redefinition: a file that declares its own
 * `const ADMIN_CSP = "…script-src 'self'…"` (e.g. a copy carried into a new
 * Pages project, which cannot import across project roots) omits the beacon
 * while every name-based assertion still passes — the exact regression re-ships
 * green. The audited policies must be IMPORTED from the shared module.
 */
/** The shared policy module a Functions file must import its policy from. */
function auditedPolicyModule(relPath) {
  if (relPath.startsWith(`${DASHBOARD_FUNCTIONS}/`)) return DASHBOARD_HEADERS_TS
  if (relPath.startsWith(`${MARKETING_FUNCTIONS}/`)) return MARKETING_HEADERS_TS
  return null
}

/**
 * Resolve a relative import specifier the way the bundler does, trying the
 * `.ts`-appended form too: `_middleware.ts` imports
 * `"./_shared/security-headers.ts"` while `auth/index.ts` imports
 * `"../_shared/security-headers"` — the same module, two spellings.
 */
function resolveImportPath(relPath, specifier) {
  if (!specifier.startsWith('.')) return null
  const base = resolve(dirname(join(repoRoot, relPath)), specifier)
  return [base, `${base}.ts`].find((p) => existsSync(p)) ?? base
}

function badPolicyBindings(relPath) {
  const ast = parseSource(readFileSync(join(repoRoot, relPath), 'utf8'), relPath)
  const bad = []
  const patternNames = (node, what = 'destructured local binding') => {
    if (!node) return
    if (node.type === 'Identifier') {
      if (POLICY_NAMES.has(node.name)) bad.push(`${node.name} (${what})`)
      return
    }
    if (node.type === 'ObjectPattern') node.properties.forEach((p) => patternNames(p.value ?? p.argument ?? p, what))
    if (node.type === 'ArrayPattern') node.elements.forEach((e) => patternNames(e, what))
    if (node.type === 'RestElement') patternNames(node.argument, what)
    if (node.type === 'AssignmentPattern') patternNames(node.left, what)
    // `constructor(private ADMIN_CSP: string)` — the parameter PROPERTY wraps the
    // pattern the binding actually uses.
    if (node.type === 'TSParameterProperty') patternNames(node.parameter, what)
  }
  visitNodes(ast.program, (node) => {
    if (node.type === 'ImportDeclaration') {
      const src = String(node.source?.value ?? '')
      const expected = auditedPolicyModule(relPath)
      const want = expected ? join(repoRoot, expected) : null
      for (const spec of node.specifiers ?? []) {
        const local = spec.local?.name
        if (!POLICY_NAMES.has(local)) continue
        if (spec.type !== 'ImportSpecifier') {
          // A DEFAULT or NAMESPACE binding can name a policy — and be used as the
          // stamp value — without importing OUR module: `import ADMIN_CSP from
          // "../_shared/evil"` binds the name to a foreign, beacon-less value that
          // `isCspValue` accepts and `stampConstants` records as `ADMIN_CSP`. Only
          // a named import of a known module can be proven, so anything else is bad
          // rather than skipped.
          bad.push(
            `${local} (${spec.type === 'ImportDefaultSpecifier' ? 'default' : 'namespace'} import)`,
          )
          continue
        }
        const imported = spec.imported?.name ?? spec.imported?.value
        if (imported !== local) bad.push(`${local} (aliased import of ${imported})`)
        else if (resolveImportPath(relPath, src) !== want) {
          // A SUFFIX match on the specifier is not enough:
          // `../evil/_shared/security-headers` ends in the audited basename but is
          // a different module. Compare the RESOLVED path, so only the real shared
          // module satisfies this.
          bad.push(`${local} (imported from ${src}, not ${expected})`)
        }
      }
      return
    }
    if (node.type === 'VariableDeclarator') {
      patternNames(node.id, 'destructured local binding')
      return
    }
    // PARAMETER patterns bind a name just as a declaration does, and the stamp
    // scan keys on the NAME: a helper whose parameter is called `RELAXED_CSP`,
    // called with a beacon-less literal, passes `stampConstants` while shipping
    // that literal. A parameter is never the shared import, so any policy NAME
    // bound as one is bad.
    if (node.params) node.params.forEach((p) => patternNames(p, 'parameter binding'))
    if (node.type === 'CatchClause') patternNames(node.param, 'catch binding')
    if ((node.type === 'FunctionDeclaration' || node.type === 'ClassDeclaration') && node.id) {
      if (POLICY_NAMES.has(node.id.name)) {
        bad.push(`${node.id.name} (local ${node.type === 'FunctionDeclaration' ? 'function' : 'class'} declaration)`)
      }
    }
  })
  return bad
}

/**
 * The CSP constant/call names stamped in a file, in source order. `stampCount`
 * proves the stamps are live; this proves WHICH policy they name (see
 * `HTML_SITE_POLICY`). Same AST shapes as `stampCount`, so the two cannot
 * disagree about what a stamp is.
 */
function stampNames(ast, extraNames = null) {
  const names = []
  const record = (node) => {
    if (!isCspValue(node, extraNames)) {
      // A stamp whose value is NOT a policy binding — a string literal, a member
      // expression, an unmodelled call — is invisible to every name-based check,
      // and a browser INTERSECTS two CSP headers, so a beacon-less literal added
      // beside a valid named stamp narrows the policy and blocks the beacon with
      // every assertion green. Record the non-binding as a name the caller's
      // "exactly one policy" assertion cannot match, so it fails closed instead.
      if (node) {
        names.push(
          node.type === 'StringLiteral'
            ? `"${String(node.value).slice(0, 40)}"`
            : `(${node.type})`,
        )
      }
      return
    }
    names.push(node.type === 'CallExpression' ? node.callee.name : node.name)
  }
  visitNodes(ast.program, (node) => {
    if (node.type === 'ObjectProperty') {
      const name = cspHeaderName(node.key)
      if (name === 'content-security-policy') {
        record(node.value)
        return
      }
      // A COMPUTED key (`{ [CSP_HDR]: … }`) is as unreadable as a variable passed
      // to `.set`, and the object-property shape is a second way to stamp a header
      // — so it fails closed the same way rather than being dropped. A computed
      // key of non-policy data (`{ [k]: 1 }`) is the documented over-capture.
      if (node.computed && name === null) names.push('(unreadable header name)')
      return
    }
    const method = headerCallMethod(node)
    if (method === 'set' || method === 'append') {
      const name = cspHeaderName(node.arguments?.[0])
      if (name === 'content-security-policy') record(node.arguments?.[1])
      // An UNREADABLE header name (a variable, a concat) means this call may or
      // may not stamp a CSP, so assuming it does not is a fail-open guess.
      else if (name === null) names.push('(unreadable header name)')
    }
    // A third stamp shape: `h["Content-Security-Policy"] = <value>`. Modelled
    // because a browser INTERSECTS a second CSP, and an assignment is the shape a
    // `Headers` object is most often populated with after construction.
    if (node.type === 'AssignmentExpression' && node.left?.type === 'MemberExpression') {
      const name = cspHeaderName(node.left.property)
      if (name === 'content-security-policy') record(node.right)
      else if (name === null && node.left.computed) {
        names.push('(unreadable header name)')
      }
    }
    // The FOURTH stamp shape, kept in step with `countStamps` (the two must not
    // disagree about what a stamp is): a pair in an array-of-pairs `HeadersInit`.
    // ATTRIBUTION ONLY — see the bound recorded in `countStamps`.
    if (node.type === 'ArrayExpression' && node.elements?.length === 2) {
      if (cspHeaderName(node.elements[0]) === 'content-security-policy') record(node.elements[1])
    }
  })
  return names
}

function stampConstants(relPath) {
  return stampNames(
    parseSource(readFileSync(join(repoRoot, relPath), 'utf8'), relPath),
    localPolicyNames(relPath),
  )
}

/**
 * The ATTRIBUTABLE CSP stamps in a file: every name `stampNames` reports except
 * the fail-closed sentinel.
 *
 * The distinction is what makes the classification umbrella below precise.
 * `(unreadable header name)` is the guard's DELIBERATE over-capture —
 * `map.set(k, v)` and a computed member assignment are recorded as if they might
 * stamp a header — so keying the umbrella on the raw stamp names would red ~a
 * dozen files that stamp no header at all. An entry that is NOT the sentinel can
 * only come from an arm that matched the LITERAL header name, which is what makes
 * it evidence that the file stamps a CSP.
 */
function attributableStamps(relPath) {
  return stampConstants(relPath).filter((name) => name !== '(unreadable header name)')
}

/**
 * The string VALUE of an expression built only from string literals: `"a" + "b"`,
 * a template with no substitutions, or either nested. Anything else is null — an
 * interpolated or computed policy is not readable, and the caller fails closed on
 * it rather than assuming the shape it cannot see.
 */
function stringValueOf(node) {
  if (!node) return null
  if (node.type === 'StringLiteral') return String(node.value)
  if (node.type === 'TemplateLiteral' && (node.expressions ?? []).length === 0) {
    return node.quasis.map((q) => q.value.cooked ?? q.value.raw).join('')
  }
  if (node.type === 'BinaryExpression' && node.operator === '+') {
    const left = stringValueOf(node.left)
    const right = stringValueOf(node.right)
    return left === null || right === null ? null : left + right
  }
  return null
}

/** Every declaration of `name` in `relPath`, as resolved strings (null = unreadable). */
function localPolicyValue(relPath, name) {
  const ast = parseSource(readFileSync(join(repoRoot, relPath), 'utf8'), relPath)
  const values = []
  visitNodes(ast.program, (node) => {
    if (
      node.type === 'VariableDeclarator' &&
      node.id?.type === 'Identifier' &&
      node.id.name === name
    ) {
      values.push(stringValueOf(node.init))
    }
  })
  return values
}

/**
 * What is wrong with a CREDENTIAL-REFUSAL policy, or [] when it is the shape it
 * claims. This is the half that keeps `STRICT_LOCAL_POLICY` from being a hole: the
 * guard accepts that NAME for one file, so a later edit could keep the name and
 * swap in anything — including a copy of `RELAXED_CSP` — with the entitlement
 * check still green. The page arrives carrying an authorization code, so the bar
 * is "no outbound request of any kind": `default-src 'none'`, no http(s) origin,
 * no wildcard, nothing embeddable, and not even the beacon the audited policies
 * allow by design.
 */
function refusalPolicyProblems(policy) {
  if (typeof policy !== 'string') {
    return ['the policy is not a plain string constant this scan can read (fail closed)']
  }
  const lower = policy.toLowerCase()
  const problems = []
  if (!/(^|;)\s*default-src\s+'none'/.test(lower)) problems.push("no `default-src 'none'`")
  const origins = lower.match(/https?:\/\//g) ?? []
  if (origins.length) {
    problems.push(
      `carries ${origins.length} http(s) origin(s) — a page that arrives with an ` +
        'authorization code must make NO outbound request, the analytics/beacon ' +
        'origins included',
    )
  }
  if (lower.includes('*')) problems.push('carries a wildcard token')
  if (!/(^|;)\s*base-uri\s+'none'/.test(lower)) problems.push("no `base-uri 'none'`")
  if (!/(^|;)\s*frame-ancestors\s+'none'/.test(lower)) problems.push("no `frame-ancestors 'none'`")
  const script = /(^|;)\s*script-src([^;]*)/.exec(lower)
  if (script && !/^\s*'none'\s*$/.test(script[2])) {
    problems.push("a `script-src` directive that is not 'none' (`default-src 'none'` must govern)")
  }
  return problems
}

/**
 * Identifiers in the file whose value is a `no-store` string — directly, or via
 * another such identifier (`const DEFAULT_CACHE = NO_STORE`).
 *
 * Resolving identifiers rather than matching the literal `NO_STORE` is what lets
 * a pure RENAME or a wrapping constant pass: the value `"no-store"` is what the
 * browser sees, and a guard that demands one particular identifier name is a
 * false positive, not a safety net.
 */
function noStoreIdentifiers(ast) {
  const decls = []
  visitNodes(ast.program, (node) => {
    if (node.type === 'VariableDeclarator' && node.id?.type === 'Identifier') decls.push(node)
  })
  const tokens = new Set()
  for (let pass = 0; pass < 3; pass += 1) {
    for (const d of decls) {
      const init = d.init
      if (!init) continue
      if (init.type === 'StringLiteral' && /no-store/i.test(init.value)) tokens.add(d.id.name)
      else if (
        init.type === 'TemplateLiteral' &&
        init.quasis.length === 1 &&
        /no-store/i.test(init.quasis[0].value.raw)
      ) {
        tokens.add(d.id.name)
      } else if (init.type === 'Identifier' && tokens.has(init.name)) tokens.add(d.id.name)
    }
  }
  return tokens
}

/** Identifiers aliasing the `Response` constructor (`const R = Response`). */
function responseAliases(ast) {
  const aliases = new Set(['Response'])
  visitNodes(ast.program, (node) => {
    if (
      node.type === 'VariableDeclarator' &&
      node.id?.type === 'Identifier' &&
      node.init?.type === 'Identifier' &&
      node.init.name === 'Response'
    ) {
      aliases.add(node.id.name)
    }
  })
  return aliases
}

/**
 * Whether a function body builds a Response at all — `new Response(...)` or
 * `Response.json/redirect/error(...)`, through any resolved alias of `Response`.
 */
function buildsResponse(body, aliases) {
  const ctor = [...aliases].join('|')
  return (
    new RegExp(`\\bnew\\s+(?:${ctor})\\s*\\(`).test(body) ||
    new RegExp(`\\b(?:${ctor})\\s*\\.\\s*(?:json|redirect|error)\\s*\\(`).test(body)
  )
}

/**
 * Every cookie WRITE in the file and the innermost function that encloses it,
 * with the function's source slice.
 *
 * The rule the audited modules are held to is anchored HERE — on the write, not
 * on a file-level count and not only on top-level functions:
 *
 *   a cookie write inside a function that builds a Response requires that
 *   function to pair it with `no-store`.
 *
 * A file-level count of write statements was tried and rejected: it missed an
 * aliased header name and it reddened CI on a harmless extraction of the two
 * append loops into one helper. A rule over only TOP-LEVEL functions was tried
 * and rejected too — review showed it missed a class method, a `Response.json`
 * helper, an aliased constructor and a top-level callback, all of which the
 * count had caught. Anchoring on the write catches every one of those shapes,
 * while a helper that only appends a cookie to its CALLER's `Headers` builds no
 * Response and is correctly exempt.
 */
function cookieWritesWithEnclosingFunction(relPath) {
  const source = commentStripped(relPath)
  const ast = parseSource(source, relPath)
  const fns = functionNodes(ast)
  const out = []
  for (const m of source.matchAll(COOKIE_WRITE)) {
    const at = m.index
    const enclosing = fns
      .filter((n) => n.start <= at && at < n.end)
      .sort((a, b) => a.end - a.start - (b.end - b.start))[0]
    if (!enclosing) continue
    out.push({
      text: m[0],
      name: enclosing.id?.name ?? enclosing.key?.name ?? '(anonymous)',
      body: source.slice(enclosing.start, enclosing.end),
    })
  }
  return { source, ast, writes: out }
}

function loadTs(entry) {
  const out = buildSync({
    entryPoints: [join(repoRoot, entry)],
    bundle: true,
    format: 'cjs',
    platform: 'neutral',
    target: 'es2022',
    write: false,
  })
  const mod = { exports: {} }
  // eslint-disable-next-line no-new-func
  new Function('module', 'exports', out.outputFiles[0].text)(mod, mod.exports)
  return mod.exports
}

function loadDashboardHeaders() {
  return loadTs(DASHBOARD_HEADERS_TS)
}

function loadMarketingHeaders() {
  return loadTs(MARKETING_HEADERS_TS)
}

function loadDashboardSession() {
  return loadTs(DASHBOARD_SESSION_TS)
}

/** Bundle the real interstitial so its response can be inspected, not grepped. */
function loadConfirmModule() {
  return loadTs(DASHBOARD_CONFIRM_TS)
}

/** Every `Content-Security-Policy` value in a `_headers` file, in file order. */
function cspValues(relPath) {
  const values = []
  for (const raw of readFileSync(join(repoRoot, relPath), 'utf8').split('\n')) {
    const line = raw.trim()
    if (/^content-security-policy:/i.test(line)) {
      values.push(line.slice(line.indexOf(':') + 1).trim())
    }
  }
  return values
}

/**
 * Parse a `_headers` file into `{ [path]: { headers: {name: value}, detached: Set<name> } }`.
 * Blocks are `[path]` followed by indented `Name: value` / `! Name` lines.
 */
function parseHeaders(relPath) {
  const blocks = {}
  let current = null
  for (const raw of readFileSync(join(repoRoot, relPath), 'utf8').split('\n')) {
    if (!raw.trim() || raw.trim().startsWith('#')) continue
    if (!/^\s/.test(raw)) {
      current = raw.trim()
      blocks[current] = { headers: {}, detached: new Set() }
      continue
    }
    if (!current) continue
    const line = raw.trim()
    if (line.startsWith('!')) {
      blocks[current].detached.add(line.slice(1).trim().toLowerCase())
      continue
    }
    const idx = line.indexOf(':')
    if (idx === -1) continue
    blocks[current].headers[line.slice(0, idx).trim().toLowerCase()] = line.slice(idx + 1).trim()
  }
  return blocks
}

/** Normalise so a byte comparison tolerates only a trailing `;`/whitespace. */
function normaliseCsp(value) {
  return value.replace(/\s+/g, ' ').replace(/;\s*$/, '').trim()
}

/**
 * Duplicate declarations in a `_headers` file: a block PATH declared more than
 * once, or more than one `Content-Security-Policy` line inside a block.
 *
 * `parseHeaders` is last-wins on both, so a duplicate is invisible to every
 * assertion that reads the parsed form — but it is NOT inert: the edge joins
 * matching rules (and repeated header lines) into one header, so a beacon-less
 * duplicate would narrow the served policy while the guard stayed green.
 */
function headerDuplicates(relPath) {
  const blocks = []
  let current = null
  for (const raw of readFileSync(join(repoRoot, relPath), 'utf8').split('\n')) {
    if (!raw.trim() || raw.trim().startsWith('#')) continue
    if (!/^\s/.test(raw)) {
      current = { path: raw.trim(), csp: 0 }
      blocks.push(current)
      continue
    }
    if (!current) continue
    if (raw.trim().toLowerCase().startsWith('content-security-policy:')) current.csp += 1
  }
  const paths = blocks.map((b) => b.path)
  return [
    ...paths.filter((p, i) => paths.indexOf(p) !== i).map((p) => `${p} (declared more than once)`),
    ...blocks.filter((b) => b.csp > 1).map((b) => `${b.path} (${b.csp} Content-Security-Policy lines)`),
  ]
}

/** Every JS/TS source file under both Pages projects' `functions/` trees. */
const SOURCE_EXTENSIONS = ['ts', 'tsx', 'js', 'jsx', 'mjs']

function walk(dir) {
  const out = []
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name)
    if (entry.isDirectory()) {
      if (entry.name === 'node_modules' || entry.name === 'dist') continue
      out.push(...walk(full))
    } else if (entry.isFile()) {
      out.push(full)
    }
  }
  return out
}

function functionFiles() {
  return functionsRoots()
    .flatMap((root) => walk(join(repoRoot, root)))
    .filter((f) => SOURCE_EXTENSIONS.some((ext) => f.endsWith(`.${ext}`)))
    .map((f) => relative(repoRoot, f))
}

/**
 * The `_headers` files this suite audits — a named list, but one that CANNOT
 * silently fall behind the set that ships: `headersFiles()` derives the real set
 * from the tree and the test below fails if the two disagree in either
 * direction. Before that test existed the list was inlined at each use site, so
 * a third `_headers` file (a new Pages project, or a second one in this project)
 * would have shipped with no CSP and no duplicate/`no-store` audit at all, while
 * every check stayed green — a fail-open, because the guard's coverage was a
 * hand-maintained copy of a fact the tree already held.
 */
const AUDITED_HEADERS = [
  'website/_headers',
  'website/apps/dashboard/public/_headers',
]

/**
 * Every `_headers` file under `website/` — DERIVED, not a literal list, so a new
 * Pages project's `_headers` is found rather than invisible to every check. The
 * walk matches the file NAME the Cloudflare Pages contract requires (a `_headers`
 * file in the project's output root); it deliberately does not try to guess which
 * projects are deployed, because a file that ships is exactly the thing that must
 * not be missed, and an extra match fails the staleness assertion loudly rather
 * than being skipped.
 */
function headersFiles() {
  return walk(websiteRoot)
    .filter((f) => basename(f) === '_headers')
    .map((f) => relative(repoRoot, f))
    .sort()
}

/**
 * Every `.html` file that ships under `website/` — DERIVED, not a literal list,
 * for the same reason the `_headers` set and the `functions/` roots are: the file
 * that can carry a `<meta http-equiv="Content-Security-Policy">` is exactly the
 * file this guard must not be unable to see.
 *
 * `walk()` skips `node_modules` and `dist`, so this is the SOURCE html — a built
 * copy under `dist/` is generated from one of these and would otherwise be read a
 * second time.
 */
function htmlFiles() {
  return walk(websiteRoot)
    .filter((f) => f.endsWith('.html'))
    .map((f) => relative(repoRoot, f))
    .sort()
}

/** A `<meta …>` tag, matched so a quoted `>` inside an attribute cannot end it. */
const META_TAG = /<meta\b(?:[^>"']|"[^"]*"|'[^']*')*>/gi

/** The value of one attribute in a tag, or `null` when the attribute is absent. */
function tagAttribute(tag, name) {
  const m = new RegExp(`(?:^|\\s)${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)'|([^\\s"'>]+))`, 'i').exec(tag)
  return m ? (m[1] ?? m[2] ?? m[3] ?? '') : null
}

/**
 * The `<meta http-equiv="Content-Security-Policy">` CONTENT values in an HTML
 * file, in file order.
 *
 * A meta CSP is a SECOND policy, and CSP §3.1 enforces every delivered policy
 * independently — the browser INTERSECTS them. So a meta policy that does not
 * name the edge-injected beacon's script origin narrows the `_headers` policy
 * (usually to nothing) and blocks the tag: the #4638 regression arriving from a
 * file no earlier check ever opened, because the guard's file universe was the
 * two `functions/` trees' JS/TS sources plus the two `_headers` and never an
 * `.html` document at all (#4768 gap 2 — verified green before this check).
 *
 * A missing `content` attribute is reported as an empty value rather than
 * skipped: an `http-equiv` naming the CSP is a decision about this surface either
 * way, and fail-closed is the direction that gets it read.
 */
function metaCspValues(relPath) {
  const source = readFileSync(join(repoRoot, relPath), 'utf8')
  const out = []
  for (const tag of source.match(META_TAG) ?? []) {
    const equiv = tagAttribute(tag, 'http-equiv')
    if (equiv !== null && equiv.trim().toLowerCase() === 'content-security-policy') {
      out.push(tagAttribute(tag, 'content') ?? '')
    }
  }
  return out
}

/**
 * Every `functions/` tree under `website/` — DERIVED, not a literal list, so a new
 * Pages project's tree is scanned rather than invisible to every check. A tree in
 * a third project fails closed on its own: `auditedPolicyModule` maps only the two
 * known modules, so a policy imported from anywhere else is rejected, and any HTML
 * producer it adds must be classified like the rest.
 */
function functionsRoots() {
  const roots = []
  const visit = (abs) => {
    for (const entry of readdirSync(abs, { withFileTypes: true })) {
      if (!entry.isDirectory()) continue
      if (entry.name === 'node_modules' || entry.name === 'dist' || entry.name.startsWith('.')) continue
      const child = join(abs, entry.name)
      if (entry.name === 'functions') {
        roots.push(relative(repoRoot, child))
        continue
      }
      visit(child)
    }
  }
  visit(join(repoRoot, 'website'))
  return roots.sort()
}

/**
 * Every `Content-Type` value in a file that is NOT a literal — a variable, a
 * concatenation, an interpolated template. Such a value cannot be classified by a
 * textual `html` scan, so the file has to be named instead (see `NON_LITERAL_CT` in
 * the completeness test).
 *
 * Read from the AST, not a regex: a quoted-literal capture truncates at a comma (a
 * media type may contain one) and cannot tell a concatenation that STARTS with a
 * quote from a literal. The three positions a header can be set from are modelled,
 * including `h["Content-Type"] = v` and an array-of-pairs `HeadersInit`.
 */
function nonLiteralContentTypes(relPath) {
  const ast = parseSource(readFileSync(join(repoRoot, relPath), 'utf8'), relPath)
  const out = []
  const isLiteral = (node) =>
    node?.type === 'StringLiteral' ||
    (node?.type === 'TemplateLiteral' && (node.expressions ?? []).length === 0)
  const check = (key, value) => {
    if (cspHeaderName(key) !== 'content-type') return
    if (!isLiteral(value)) out.push(value?.type ?? 'missing value')
  }
  visitNodes(ast.program, (node) => {
    if (node.type === 'ObjectProperty') check(node.key, node.value)
    if (node.type === 'AssignmentExpression' && node.left?.type === 'MemberExpression') {
      check(node.left.property, node.right)
    }
    // An array-of-pairs `HeadersInit`: `new Headers([['Content-Type', mime]])`.
    if (node.type === 'ArrayExpression' && node.elements?.length === 2) {
      check(node.elements[0], node.elements[1])
    }
    const method = headerCallMethod(node)
    if (method === 'set' || method === 'append') check(node.arguments?.[0], node.arguments?.[1])
  })
  return out
}

// ── 1. the comment stripper every source scan depends on ────────────────────

test('commentStrippedSource removes comments and keeps code', () => {
  // Pinned directly, because every other source-level check depends on it and a
  // desynced stripper turns them into silent no-ops. Each construct below broke
  // an earlier hand-rolled scanner:
  //   - a quote inside a regex character class (`confirm.ts`),
  //   - a nested template literal (`blog/_lib.ts`),
  //   - `//` inside a template literal's string content (the interstitial's
  //     embedded JS — NOT a comment, and must survive),
  //   - a `//` after a `:` (ternary / object key),
  //   - a comment inside an OBJECT LITERAL (where every stamp lives — the case
  //     esbuild's `transform` failed to strip).
  const src = [
    'const a = 1 // trailing comment',
    'const url = "https://example.com/x" // after a string',
    'const re = /[&<>"\']/g',
    'const cls = /[/*]/',
    'const t = `<ul>${items.map((it) => `<li>${it}</li>`).join("")}</ul>`',
    'const html = `<script>// "Content-Security-Policy": ADMIN_CSP,</script>`',
    'const o = {',
    '  // "Content-Security-Policy": RELAXED_CSP,',
    '  live: 1,',
    '}',
    '/* block',
    'const hidden = {',
    '  "Content-Security-Policy": ADMIN_CSP,',
    '}',
    '*/',
    'const live = {',
    '  "Content-Security-Policy": STRICT_CSP,',
    '}',
  ].join('\n')
  const out = commentStrippedSource(src)

  assert.doesNotMatch(out, /trailing comment/, 'a `//` comment after code must be removed')
  assert.doesNotMatch(out, /after a string/, 'a `//` comment after a string must be removed')
  assert.match(out, /https:\/\/example\.com/, 'a URL inside a string must survive')
  assert.match(out, /\[&<>"'\]/, 'a regex character class containing quotes must survive')
  assert.match(out, /\[\/\*\]/, 'a regex character class containing `/*` must survive')
  assert.match(out, /<li>/, 'a nested template literal must survive')
  assert.match(
    out,
    /<script>\/\//,
    'a `//` INSIDE a template literal is string content, not a comment — it must survive',
  )
  assert.match(out, /live: 1/, 'code after an object-literal comment must survive')
  assert.doesNotMatch(out, /RELAXED_CSP/, 'the object-literal comment hid a stamp; it must be gone')
  assert.doesNotMatch(out, /hidden/, 'the block comment hid a statement; it must be gone')
  assert.equal(
    (out.match(/Content-Security-Policy/g) ?? []).length,
    2,
    'exactly two mentions may remain: the template-literal string content (not a comment) and the live object',
  )

  // Idempotent and non-destructive: stripping the stripped source changes
  // nothing, so the pass is a comment remover and not a rewriter.
  assert.equal(
    commentStrippedSource(out).replace(/\s+/g, ' '),
    out.replace(/\s+/g, ' '),
    'stripping must be idempotent',
  )
})

// ── 2. every cookie-carrying response is uncacheable ────────────────────────

test('json() and redirect() carry no-store on every cookie-bearing response', async () => {
  const { json, redirect, NO_STORE } = await loadDashboardSession()
  assert.match(NO_STORE, /no-store/, 'NO_STORE must name no-store')

  for (const [label, res] of [
    ['json', json({ ok: true }, { cookies: ['__Host-session=abc'] })],
    ['redirect', redirect('/welcome', ['__Host-session=abc'])],
    ['json (clearing)', json({ ok: true }, { cookies: ['__Host-session=; Max-Age=0'] })],
  ]) {
    assert.match(
      res.headers.get('Cache-Control') ?? '',
      /no-store/,
      `${label} with a cookie must be no-store — got ${res.headers.get('Cache-Control')}`,
    )
    assert.ok(res.headers.get('Set-Cookie'), `${label} must still set the cookie`)
  }
})

test('the only cookie writers are the two audited files', () => {
  // The two audited modules are exempt from the file-level umbrella below, so
  // their exemption is paid for STRUCTURALLY rather than with a count: every
  // top-level function in them that builds a `Response` — and every export that
  // mentions the token at all — must pair that with `no-store`. A pinned count of
  // cookie-WRITE statements was tried first and rejected: it missed an aliased
  // name (`const H = "Set-Cookie"`), and it reddened CI on a harmless extraction
  // of the two identical append loops into one helper.
  for (const rel of AUDITED_COOKIE_WRITERS) {
    assert.match(commentStripped(rel), COOKIE_MENTION, `${rel} must be recognised as naming set-cookie`)
    const { ast, writes } = cookieWritesWithEnclosingFunction(rel)
    assert.ok(writes.length > 0, `${rel} must contain cookie writes — the write scan is broken`)
    const noStore = noStoreIdentifiers(ast)
    const aliases = responseAliases(ast)
    const hasNoStore = (body) =>
      /no-store/i.test(body) || [...noStore].some((t) => new RegExp(`\\b${t}\\b`).test(body))
    const unpinned = writes
      .filter(({ body }) => buildsResponse(body, aliases) && !hasNoStore(body))
      .map(({ name, text }) => `${rel}:${name} (${text})`)
    assert.deepEqual(
      unpinned,
      [],
      'a cookie write inside a function that builds a Response must pair it with no-store',
    )
  }

  // The three strip-list proxies are exempt from the umbrella, so pin the
  // exemption by SHAPE: exactly one mention of the token, as a comma-terminated
  // array entry, and no write form. An aliased writer added to one of these
  // files fails the exactly-once rule (a second mention) whatever shape it
  // takes.
  for (const rel of STRIP_LIST_FILES) {
    const src = commentStripped(rel)
    assert.equal(
      (src.match(/set-cookie/gi) ?? []).length,
      1,
      `${rel} must name set-cookie exactly once (its strip-list entry) — a second mention must be classified`,
    )
    assert.match(
      src,
      /["'`]set-cookie["'`]\s*,/i,
      `${rel}'s single mention must be the comma-terminated strip-list entry`,
    )
    assert.doesNotMatch(
      src,
      COOKIE_WRITE,
      `${rel} writes a cookie — drop it from STRIP_LIST_FILES and make it no-store`,
    )
  }

  const offenders = []
  for (const rel of functionFiles()) {
    if (AUDITED_COOKIE_WRITERS.has(rel) || STRIP_LIST_FILES.has(rel)) continue
    if (COOKIE_MENTION.test(commentStripped(rel))) offenders.push(rel)
  }
  assert.deepEqual(
    offenders,
    [],
    'a file that names set-cookie must be an audited writer or a strip-list proxy (Functions bypass _headers); to allow a read-only use, classify the file explicitly',
  )
})

// ── 3. the /auth/confirm interstitial, driven for real ──────────────────────

test('the /auth/confirm interstitial is nonce-gated and uncacheable', async () => {
  const { emailInterstitial } = loadConfirmModule()
  const res = emailInterstitial('victim@example.com', 'flow-abc', 'recovery')

  assert.match(
    res.headers.get('Cache-Control') ?? '',
    /no-store/,
    'the interstitial sets a flow cookie, so it must be no-store',
  )
  assert.ok(res.headers.get('Set-Cookie'), 'the interstitial must still issue the flow cookie')

  // ⛔ THE HEAD MAKES THREE SAME-ORIGIN ICON REQUESTS AND THIS PAGE'S URL CARRIES
  // `token_hash`. Under the browser default (`strict-origin-when-cross-origin`) a
  // SAME-ORIGIN referrer carries the full path AND query, so without this header the
  // credential would ride along on `/favicon.ico`, `/favicon.png` and
  // `/apple-touch-icon.png` and from there into edge/CDN logs. The same rule and the
  // same remedy as `website/functions/_middleware.ts`'s `strayReturnRefusal`, which
  // `tests/test_oauth_stray_code_refusal.py` grades the same way. This page has no
  // `_headers` counterpart (Cloudflare does not apply `_headers` to Functions output),
  // so the served response is the only place the rule can be enforced.
  assert.equal(
    res.headers.get('Referrer-Policy'),
    'no-referrer',
    'the interstitial must serve Referrer-Policy: no-referrer — it emits icon <link>s ' +
      'while token_hash is in its own URL, so the default policy would leak the ' +
      'credential into the icon requests and their logs (#11670)',
  )

  const csp = res.headers.get('Content-Security-Policy') ?? ''
  const scriptSrc = csp.split(';').find((d) => d.trim().startsWith('script-src')) ?? ''
  assert.match(scriptSrc, /'nonce-/, 'script-src must be nonce-gated')
  assert.doesNotMatch(
    scriptSrc,
    /unsafe-inline/,
    'script-src must not fall back to unsafe-inline',
  )
  assert.match(csp, /style-src [^;]*'unsafe-inline'/, 'styles stay inline (inline <style> block)')

  // Extract without constraining the character class — otherwise the assertion
  // below re-validates a substring the extraction regex just manufactured and
  // can never fail.
  const nonce = /'nonce-([^']+)'/.exec(csp)?.[1]
  assert.ok(nonce, 'the policy must carry a nonce')
  assert.match(nonce, /^[A-Za-z0-9+/]+={0,2}$/, 'the nonce must be base64')

  // The policy this page SERVES must be the pinned interstitial policy, with only
  // the per-response nonce masked out. §4b pins the `TESTNONCE` SENTINEL, and a
  // branch keyed on the nonce value satisfies that sentinel while serving
  // something else — a `script-src-elem` override, `'strict-dynamic'`, a dropped
  // `object-src` — which the sentinel's own scan can never see. This surface has no
  // `_headers` counterpart, so the response is the check; comparing the whole value
  // (not just the two origins) means the served policy is held to the same pin.
  const served = csp.replace(`'nonce-${nonce}'`, "'nonce-TESTNONCE'")
  assert.equal(
    served,
    PINNED_POLICIES['dashboard.strictCspWithNonce'],
    'the SERVED interstitial policy (per-response nonce masked) must equal the pinned policy',
  )

  const html = await res.text()
  assert.ok(
    html.includes(`<script nonce="${nonce}">`),
    'the inline script must carry the SAME nonce the policy authorises',
  )
  assert.ok(html.includes(`<style nonce="${nonce}">`), 'the inline style must carry that nonce')
})

/**
 * Frame protection for the consent interstitial (#4636).
 *
 * The page's whole value is that the user READS which account the link names, so
 * a page that can be embedded in an attacker's frame shows the WRONG chrome
 * around that name, and the name stops being the mitigation. `_headers` never
 * reaches a Function response, so BOTH arms are the response's own
 * responsibility — and both are read off the SERVED response here, because a
 * source scan reports a spelling, not a behaviour.
 *
 * Neither arm is covered elsewhere. `X-Frame-Options` had no assertion at all
 * before this test. And while the policy-equality test above does redden when the
 * served policy drifts, the value it compares against is a pin that a LEGITIMATE
 * policy edit updates in the same commit (see the `PINNED_POLICIES` failure
 * message below) — so the `frame-ancestors` read here is the pin-INDEPENDENT
 * statement of the requirement, and the one check that still reddens if
 * `frame-ancestors 'none'` is deliberately dropped rather than accidentally
 * drifted.
 */
test('the /auth/confirm interstitial cannot be framed', async () => {
  const { emailInterstitial } = loadConfirmModule()
  const res = emailInterstitial('victim@example.com', 'flow-abc', 'recovery')

  assert.equal(
    res.headers.get('X-Frame-Options'),
    'DENY',
    'the interstitial is a consent screen; it must refuse to be framed (X-Frame-Options: DENY)',
  )

  // Read the directive a browser ACTUALLY reads: the FIRST `frame-ancestors`,
  // matched case-insensitively because CSP directive names are case-insensitive.
  // A later duplicate is ignored by CSP, so a policy whose first value is
  // permissive and whose last is `'none'` is NOT protected and must fail here —
  // hence the leading-named read and not a scan for any `'none'`.
  const csp = res.headers.get('Content-Security-Policy') ?? ''
  const frameAncestors = csp
    .split(';')
    .map((d) => d.trim())
    .find((d) => /^frame-ancestors(?:\s|$)/i.test(d))
  assert.equal(
    frameAncestors,
    "frame-ancestors 'none'",
    'the served policy must forbid every ancestor — a subset allowance leaves the interstitial frameable',
  )
})

// ── 4. the policy in `_headers` cannot drift from the code ─────────────────

test('_headers values are byte-identical to the stamped constants', () => {
  const dashboard = loadDashboardHeaders()
  const marketing = loadMarketingHeaders()
  assert.equal(
    marketing.RELAXED_CSP,
    dashboard.RELAXED_CSP,
    'the two projects must carry the SAME relaxed policy',
  )

  // Block-aware, not a file-wide scan: the value has to be attached to `/*`,
  // which is the only block that covers the marketing static surface. A
  // file-wide scan would stay green if the value were moved to another block
  // (e.g. `/docs/*`), leaving every other marketing page with no policy.
  assert.equal(cspValues('website/_headers').length, 1, 'website/_headers must define one CSP')
  const siteHeaders = parseHeaders('website/_headers')
  assert.ok(siteHeaders['/*'], 'website/_headers must define a /* block')
  assert.equal(
    normaliseCsp(siteHeaders['/*'].headers['content-security-policy']),
    normaliseCsp(dashboard.RELAXED_CSP),
    'website/_headers /* must equal RELAXED_CSP',
  )

  const appHeaders = parseHeaders('website/apps/dashboard/public/_headers')
  assert.equal(
    normaliseCsp(appHeaders['/*'].headers['content-security-policy']),
    normaliseCsp(dashboard.RELAXED_CSP),
    'the app default must be RELAXED_CSP',
  )
  for (const path of STRICT_PATHS) {
    const block = appHeaders[path]
    assert.ok(block, `_headers must define a strict block for ${path}`)
    assert.ok(
      block.detached.has('content-security-policy'),
      `${path} must DETACH the inherited relaxed policy before re-adding the strict one`,
    )
    assert.equal(
      normaliseCsp(block.headers['content-security-policy']),
      normaliseCsp(dashboard.STRICT_CSP),
      `${path} must carry STRICT_CSP`,
    )
  }

  // The per-path checks above visit the blocks the guard KNOWS about. The set of
  // blocks that actually carry (or detach) a policy must EQUAL that set: a new
  // block — a new path, or a wildcard like `/*.html` — with its own policy would
  // otherwise ship unvisited, and if it omits the beacon it re-blocks the edge
  // tag with every test green. A block that detaches the inherited policy without
  // re-adding one ships that surface with NO policy at all, which is worse.
  const policyBlocks = (headers) =>
    Object.entries(headers)
      .filter(([, b]) => b.headers['content-security-policy'] || b.detached.has('content-security-policy'))
      .map(([path]) => path)
      .sort()
  assert.deepEqual(
    policyBlocks(parseHeaders('website/_headers')),
    ['/*'],
    'website/_headers carries (or detaches) a CSP on an unaudited block',
  )
  assert.deepEqual(
    policyBlocks(appHeaders),
    ['/*', ...STRICT_PATHS].sort(),
    'dashboard _headers carries (or detaches) a CSP on a block that is not in the ' +
      'audited set — add it to STRICT_PATHS with its pinned constant, or remove it',
  )

  // ...and WHICH blocks may detach is pinned too. `policyBlocks` above accepts a
  // block that both detaches and re-adds (the strict paths' required shape), so it
  // cannot see a `!` added to `/*` — which detaches the inherited policy from the
  // broadest block and, if no policy is re-added there, ships every marketing
  // static asset / every app-origin legacy page with NO policy at all.
  const detachedBlocks = (headers) =>
    Object.entries(headers)
      .filter(([, b]) => b.detached.has('content-security-policy'))
      .map(([path]) => path)
      .sort()
  assert.deepEqual(
    detachedBlocks(parseHeaders('website/_headers')),
    [],
    'website/_headers must not detach a CSP — its only CSP-carrying block must set, not detach',
  )
  assert.deepEqual(
    detachedBlocks(appHeaders),
    [...STRICT_PATHS].sort(),
    'only the strict paths may detach the inherited policy (and each must re-add STRICT_CSP, ' +
      'asserted above) — a detach on any other block drops the CSP from that surface',
  )

  // `parseHeaders` is LAST-wins on both a repeated block path and a repeated
  // `Content-Security-Policy` line, so a beacon-less duplicate that comes FIRST is
  // discarded by every scan above — while the edge JOINS matching rules and
  // repeated header lines, so the served header would carry the beacon-less value
  // and block the beacon with the whole suite green. Duplicates must not exist.
  for (const rel of AUDITED_HEADERS) {
    assert.deepEqual(
      headerDuplicates(rel),
      [],
      `${rel} declares a block or a CSP line more than once — the redundant copy is joined by ` +
        `the edge (and dropped by this scan), so it is never a no-op`,
    )
  }
})

// ── 4a-bis. the `_headers` set is DERIVED, so a new one cannot ship unaudited ─
//
// Every check above works from `AUDITED_HEADERS`. That list is hand-written, and
// a hand-written list is a copy of a fact the tree already holds — so it can fall
// behind. The failure this closes is concrete and was live on `main`: add a third
// `_headers` file (a new Pages project, or a second one in this project) and it
// ships with no CSP, no `no-store` and no duplicate audit, while all 13 checks
// stay green because none of them had ever heard of the file. The guard's coverage
// was the copy, not the tree.
//
test('every `_headers` file that ships is audited (the set is derived, not listed)', () => {
  const derived = headersFiles()

  // Positive control FIRST. A walk that silently returns nothing would make both
  // assertions below vacuous — this suite would pass on a tree with no `_headers`
  // at all, which is the "empty pass" the sibling guard also refuses.
  assert.ok(
    derived.length >= 2,
    `expected to find the two shipped \`_headers\` files, found ${derived.length} ` +
      `(${JSON.stringify(derived)}) — the walk is broken, so the two assertions below ` +
      `would pass vacuously`,
  )

  assert.deepEqual(
    derived.filter((rel) => !AUDITED_HEADERS.includes(rel)),
    [],
    'these `_headers` files ship but are not in AUDITED_HEADERS — add them, and audit them: ' +
      'on a Pages surface a `_headers` file is the ONLY place a static CSP can be declared, ' +
      'and Functions responses bypass it entirely, so a file missing from this list is a ' +
      'surface with no policy and no `no-store` check at all',
  )

  assert.deepEqual(
    AUDITED_HEADERS.filter((rel) => !derived.includes(rel)).sort(),
    [],
    'these AUDITED_HEADERS entries no longer exist in the tree — drop them: an entry that ' +
      'outlives its file reads as coverage while auditing nothing, so a deleted surface ' +
      'would look protected forever',
  )
})

// ── 4a-ter. the DOCUMENT cannot carry its own policy unseen ─────────────────
//
// §4 proves the `_headers` copies agree with the constants. That is only half the
// delivered policy: an HTML document can also carry a
// `<meta http-equiv="Content-Security-Policy">`, and CSP §3.1 enforces every
// delivered policy independently — the browser INTERSECTS them. So a meta policy
// that omits the beacon's script origin narrows the header policy and blocks the
// edge-injected tag, and no check above could see it: the guard's file universe
// was `functions/**/*.{ts,tsx,js,jsx,mjs}` plus the two `_headers`, and it never
// opened an `.html` document (#4768 gap 2 — verified green before this check).
//
test('no served document or Function narrows the policy with a `<meta>` CSP', () => {
  const documents = htmlFiles()
  // Positive control FIRST: a walk that silently returned nothing would make every
  // assertion below vacuous, which is the "empty pass" the sibling guards refuse.
  assert.ok(
    documents.length >= 15,
    `expected the shipped HTML documents, found ${documents.length} — the walk is broken, ` +
      `so the assertions below would pass vacuously`,
  )

  // The allow-list is EMPTY: the fail-closed default. A page carrying a meta policy
  // is a surface whose EFFECTIVE policy is no longer the one this suite pins, so
  // allowing one is a decision that has to be made deliberately — and the beacon
  // origins have to be present in BOTH copies, because the browser reads both.
  const META_CSP_DOCUMENTS = new Map([
    // none
  ])
  const carrying = documents.filter((rel) => metaCspValues(rel).length > 0)
  assert.deepEqual(
    carrying.filter((rel) => !META_CSP_DOCUMENTS.has(rel)),
    [],
    'these HTML documents carry a `<meta http-equiv="Content-Security-Policy">` — a browser ' +
      'INTERSECTS it with the `_headers` policy, so an origin missing here blocks the beacon ' +
      'even though §4 proves the header correct. Audit it (beacon origins in ' +
      'script-src/connect-src) and add it to META_CSP_DOCUMENTS, or remove the tag',
  )
  assert.deepEqual(
    [...META_CSP_DOCUMENTS.keys()].filter((rel) => !carrying.includes(rel)).sort(),
    [],
    'these META_CSP_DOCUMENTS entries no longer carry a meta CSP — drop the stale exemption',
  )

  // The same umbrella over the Functions, because a meta policy ASSEMBLED in code
  // has no `.html` file to read: naming `http-equiv` at all is the decision to
  // build a second policy into a document, and the document walk above cannot see
  // it. Today no Function names it.
  const NON_META_CSP_FILES = new Map([
    // none
  ])
  const building = functionFiles().filter((rel) => /http-equiv/i.test(commentStripped(rel)))
  assert.deepEqual(
    building.filter((rel) => !NON_META_CSP_FILES.has(rel)).sort(),
    [],
    'these Functions name `http-equiv` — a meta CSP assembled in code is invisible to the ' +
      'document walk above, so name the file (with why its meta tag is not a policy) or drop it',
  )
  assert.deepEqual(
    [...NON_META_CSP_FILES.keys()].filter((rel) => !building.includes(rel)).sort(),
    [],
    'these NON_META_CSP_FILES entries no longer name `http-equiv` — drop the stale exemption',
  )
})

// ── 4b. every policy admits the PLATFORM-INJECTED beacon ──────────────────
//
// Cloudflare Web Analytics is on for this zone, so the EDGE injects
// `https://static.cloudflareinsights.com/beacon.min.js/<version>` into HTML
// responses. The trigger is the REQUEST's `Accept` header, not the User-Agent:
// a plain `curl` sends `Accept: */*` and misses the tag, while
// `curl -H 'Accept: text/html' https://premiselabs.co/` SHOWS it (that is the
// cheap pre-merge detector for this whole class). A local
// `wrangler pages dev` preview never sees it either, because it is not the edge
// — which is why the first version of this change shipped a policy that blocked
// it, and only the post-merge `verify-legal` suite (production, real browser,
// asserting zero console errors) noticed: 8 failures.
//
// This test is NOT that check. It pins ORIGIN PRESENCE across every policy — it
// is about the policy's CONTENT, never about the tag being reachable (a unit
// test cannot reach the edge): drop the SCRIPT origin and this fails, which is
// the regression that shipped; name the third-party RUM host in `connect-src` and
// this fails too, because automatic injection never uses it (#4706). The
// edge-observing detector is
// `tests/e2e/audit_prod_csp.py`, a browser audit of the DEPLOYED surfaces — run by
// the scheduled `.github/workflows/prod-csp-monitor.yml` since #4762 (daily, on
// every COMPLETED `Deploy Landing Pages` run on main, and on demand), or locally
// with `ALLOW_PROD=1 .venv/bin/python tests/e2e/audit_prod_csp.py` — so a NEW
// platform-injected origin is observed within a day, or minutes after a deploy,
// and post-merge by `verify-legal`.
test('every policy allows the platform-injected Cloudflare beacon', () => {
  const dashboard = loadDashboardHeaders()
  const marketing = loadMarketingHeaders()

  // The policy LIST is derived, not transcribed. A hand-kept array is how a SIXTH
  // policy expression ships unchecked while this test still claims "every policy",
  // and a NARROWER derivation has the same hole: a policy added to the marketing
  // module, or exported as a FUNCTION rather than a constant, is invisible to
  // `Object.keys(dashboard).filter(k => /_CSP$/.test(k))`. So every export of BOTH
  // modules whose value is a string or a function must be classified here — as a
  // policy to scan, or as a declared non-policy. The VALUES stay literal: pinning
  // them is the entire point.
  const modules = { dashboard, marketing }
  const NON_POLICY_EXPORTS = new Set([
    'dashboard.cspNonce', // returns a bare nonce, not a policy
  ])
  const policies = {
    'marketing.RELAXED_CSP': () => marketing.RELAXED_CSP,
    'dashboard.RELAXED_CSP': () => dashboard.RELAXED_CSP,
    'dashboard.STRICT_CSP': () => dashboard.STRICT_CSP,
    'dashboard.ADMIN_CSP': () => dashboard.ADMIN_CSP,
    'dashboard.strictCspWithNonce': () => dashboard.strictCspWithNonce('TESTNONCE'),
  }

  const discovered = []
  for (const [mod, exported] of Object.entries(modules)) {
    // EVERY export is classified, not only the string/function ones: an
    // object-wrapped policy is invisible to a `typeof` filter, and the moment one
    // is reachable through a stamp the value scan is the wrong instrument to
    // catch it. Classifying every export fails closed on a shape this list does
    // not model.
    for (const [key, value] of Object.entries(exported)) {
      if (value !== undefined) discovered.push(`${mod}.${key}`)
    }
  }
  assert.deepEqual(
    discovered
      .filter((name) => !(name in policies) && !NON_POLICY_EXPORTS.has(name))
      .sort(),
    [],
    'unclassified export(s) in a policy module — classify each one: add it to ' +
      '`policies` if it emits a CSP, or to NON_POLICY_EXPORTS if it does not',
  )

  // The policies are also PINNED BY VALUE (see PINNED_POLICIES). A pin is what
  // makes "a policy changed" a reviewed edit; and §3 compares the SERVED
  // interstitial against the same table, so the sentinel below is not the only
  // thing standing between a nonce-keyed branch and production.
  assert.deepEqual(
    Object.keys(PINNED_POLICIES).sort(),
    Object.keys(policies).sort(),
    'the PINNED_POLICIES table must cover exactly the policies scanned below',
  )
  const changed = Object.entries(PINNED_POLICIES)
    .filter(([name, expected]) => policies[name]() !== expected)
    .map(([name]) => name)
  assert.deepEqual(
    changed,
    [],
    `these policies no longer match their pinned value — if the change is intended, update ` +
      `PINNED_POLICIES in the SAME commit (never to make a weakening test pass):\n  ${changed.join('\n  ')}`,
  )

  const wrong = Object.entries(policies).flatMap(([name, getValue]) =>
    policyProblems(name, getValue()),
  )
  assert.deepEqual(
    wrong,
    [],
    `policies that would block the edge-injected beacon, or widen the RUM half:\n  ${wrong.join('\n  ')}\n` +
      `(if Cloudflare Web Analytics was turned OFF per #4706, flip this expectation ` +
      `— do not re-add the origins)`,
  )
})

// ── 4c. the consent-gated ad-tag origin is admitted exactly where GTM loads ──
//
// #7633's failure was silent in BOTH directions: the origin that had to be present
// was absent, and nothing said so — the tag was requested, blocked, and never
// fired, with every check green. This is the seam that case revealed. It reddens if
// the X tag origin is DROPPED (the tag is blocked again, detectable otherwise only
// by driving a real browser), and if `script-src` is WIDENED (a wildcard host, a
// bare scheme, `'unsafe-eval'`, or `'unsafe-inline'` on a policy that does not
// legitimately declare it). `PINNED_POLICIES` catches a byte change; this one says
// WHICH change and why it matters, at the moment it happens.
test('the consent-gated X tag origin is in the RELAXED policies, and only those', () => {
  // Values derived from the modules' own exports, as in §4b, so a SIXTH policy
  // expression cannot escape by not being added to a hand-kept list here.
  const modules = { dashboard: loadDashboardHeaders(), marketing: loadMarketingHeaders() }
  const NON_POLICY_EXPORTS = new Set(['dashboard.cspNonce'])
  const values = {}
  for (const [mod, exported] of Object.entries(modules)) {
    for (const [key, value] of Object.entries(exported)) {
      if (value === undefined || NON_POLICY_EXPORTS.has(`${mod}.${key}`)) continue
      values[`${mod}.${key}`] = typeof value === 'function' ? value('TESTNONCE') : value
    }
  }
  assert.deepEqual(
    Object.keys(values).sort(),
    Object.keys(PINNED_POLICIES).sort(),
    'this test must scan exactly the pinned policy set — a policy it cannot resolve ' +
      'would let the assertions below pass over a surface they never read',
  )

  const missing = []
  const overbroad = []
  for (const [name, policy] of Object.entries(values)) {
    const tokens = scriptSrcTokens(policy)
    if (tokens === null) {
      missing.push(`${name}: no script-src directive (it would fall back to default-src)`)
      continue
    }
    if (CONSENT_TAG_POLICIES.has(name)) {
      if (!tokens.includes(X_TAG_SCRIPT_ORIGIN)) {
        missing.push(
          `${name}: script-src omits ${X_TAG_SCRIPT_ORIGIN} — the GTM-injected X tag is blocked again (#7633)`,
        )
      }
    } else if (tokens.includes(X_TAG_SCRIPT_ORIGIN)) {
      overbroad.push(
        `${name}: script-src admits ${X_TAG_SCRIPT_ORIGIN}, but \`consent.js\` (and so GTM) never loads on this surface`,
      )
    }
    // Widening checks, over EVERY policy. A TOKEN match, so a prefix impostor
    // (`${X_TAG_SCRIPT_ORIGIN}.evil.test`) cannot satisfy the presence check above —
    // and a wildcard/scheme token here would let ANY origin satisfy it.
    for (const token of tokens) {
      const lower = token.toLowerCase()
      if (token === '*' || token.endsWith('*') || /^(https?|data|blob):$/.test(lower)) {
        overbroad.push(`${name}: script-src carries the broadening token ${token}`)
      }
      if (lower === "'unsafe-eval'") {
        overbroad.push(`${name}: script-src carries 'unsafe-eval'`)
      }
      if (lower === "'unsafe-inline'" && !CONSENT_TAG_POLICIES.has(name)) {
        overbroad.push(
          `${name}: script-src carries 'unsafe-inline', which only the pre-#3501 RELAXED policies declare`,
        )
      }
    }
  }
  assert.deepEqual(
    missing,
    [],
    `the consent-gated X conversion tag is blocked again:\n  ${missing.join('\n  ')}`,
  )
  assert.deepEqual(
    overbroad,
    [],
    `script-src was widened beyond what was reviewed (#7633):\n  ${overbroad.join('\n  ')}`,
  )
})

// ── 5. no HTML-producing Function ships without a policy ───────────────────

test('every HTML-producing Function stamps the CSP on each HTML-producing path', () => {
  const wrong = []
  for (const [rel, expected] of HTML_SITES) {
    const found = stampCount(rel)
    if (found !== expected) wrong.push(`${rel}: expected ${expected} stamp(s), found ${found}`)
  }
  assert.deepEqual(
    wrong,
    [],
    'an HTML-producing path lost its Content-Security-Policy stamp (a stamp must be an object property, a headers.set/append argument, a member assignment, or a pair in an array-of-pairs HeadersInit — a header name built as an expression is not counted)',
  )
})

test('each HTML-producing site stamps the policy constant its surface is entitled to', () => {
  assert.deepEqual(
    Object.keys(HTML_SITE_POLICY).sort(),
    HTML_SITES.map(([rel]) => rel).sort(),
    'HTML_SITE_POLICY must cover exactly the HTML-producing sites listed in HTML_SITES',
  )
  const wrong = []
  for (const [rel, expected] of Object.entries(HTML_SITE_POLICY)) {
    // A site may be entitled to MORE than one policy — one per HTML path — so the
    // assertion is SET equality: an extra stamp reds exactly as a missing one does.
    const entitled = Array.isArray(expected) ? expected : [expected]
    const found = new Set(stampConstants(rel))
    if (found.size !== entitled.length || entitled.some((name) => !found.has(name))) {
      wrong.push(`${rel}: expected ${entitled.join(' + ')}, found ${[...found].join(', ') || '(none)'}`)
    }
    const shadowed = badPolicyBindings(rel)
    if (shadowed.length) {
      wrong.push(
        `${rel}: ${shadowed.join(', ')} — the policy must be IMPORTED under its own ` +
          `name from the shared module; any other binding omits or swaps the beacon origins`,
      )
    }
  }
  assert.deepEqual(
    wrong,
    [],
    'an HTML site stamps a policy other than the one its surface requires — a ' +
      'lower-tier policy (e.g. RELAXED_CSP for the ADMIN_CSP console) silently weakens it',
  )
})

test('the credential-refusal policy is a no-outbound policy, not a relaxed one under a stricter name', () => {
  // `STRICT_LOCAL_POLICY` lets one file stamp ONE identifier the audited set does
  // not contain, because the refusal page (#10088 ask 3) must be served with no
  // outbound allowance at all. That scoping is only safe if the VALUE behind the
  // name is pinned too: otherwise "STRAY_RETURN_CSP" could hold a copy of
  // `RELAXED_CSP` (beacon origins included) and the entitlement test above would
  // stay green while the page holding a credential loads third-party scripts.
  for (const [rel, name] of Object.entries(STRICT_LOCAL_POLICY)) {
    const values = localPolicyValue(rel, name)
    assert.equal(
      values.length,
      1,
      `${rel}: expected exactly one \`${name}\` declaration, found ${values.length} — ` +
        'the policy must be a single readable constant, not a computed or inlined value',
    )
    assert.deepEqual(
      refusalPolicyProblems(values[0]),
      [],
      `${rel}: \`${name}\` is not the credential-refusal shape it claims to be`,
    )
  }

  // ⛔ NON-VACUITY, on the same function the assertion above uses. A name-only
  // check would pass every one of these; the point is that it does not.
  const widenedValue = [
    "default-src 'none'",
    "script-src 'self' 'unsafe-inline' https://static.cloudflareinsights.com",
    "base-uri 'none'",
    "frame-ancestors 'none'",
  ].join('; ')
  assert.notDeepEqual(
    refusalPolicyProblems(widenedValue),
    [],
    'a refusal policy granting a script origin (the beacon) was accepted — the page ' +
      'arrives with an authorization code and must make no outbound request',
  )
  assert.notDeepEqual(
    refusalPolicyProblems("default-src 'self'; base-uri 'none'; frame-ancestors 'none'"),
    [],
    "a refusal policy whose default-src is not 'none' was accepted",
  )
  assert.notDeepEqual(
    refusalPolicyProblems("default-src 'none'; img-src *; base-uri 'none'; frame-ancestors 'none'"),
    [],
    'a refusal policy carrying a wildcard was accepted',
  )
  assert.notDeepEqual(refusalPolicyProblems(null), [], 'an unreadable policy was accepted (must fail closed)')
  // …and the real shape passes, so the four failures above are not the function
  // rejecting everything.
  assert.deepEqual(
    refusalPolicyProblems(
      "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    ),
    [],
  )
})

test('every file that emits or serves HTML is in the guarded site list', () => {
  // The completeness half of the list above: the literal is allowed to be a
  // hand-written list, but adding a new HTML producer must fail HERE instead of
  // shipping unguarded. The predicate covers both shapes — a constructed
  // `text/html` body, and a Function that serves an HTML ASSET by naming it
  // (`welcome.ts`'s `new URL("/welcome.html", …)`, which has no `text/html`
  // literal). A pure asset passthrough (`blog/[[path]].ts` forwards arbitrary
  // favicon/og-image requests to `ASSETS.fetch`) names no `.html` path and is
  // correctly not a requirement.
  const guarded = new Set(HTML_SITES.map(([rel]) => rel))
  const producers = functionFiles().filter((rel) => {
    const src = commentStripped(rel)
    return src.includes('text/html') || /\.html["'`]/.test(src)
  })
  assert.ok(
    producers.length >= 6,
    `expected to find the HTML producers, found ${producers.length} — the scan is broken`,
  )
  const unguarded = producers.filter((rel) => !guarded.has(rel))
  assert.deepEqual(unguarded, [], 'these files build or serve HTML but are not in HTML_SITES')

  // The literal scan above is evadable by ASSEMBLING the media type
  // (`const ct = "text/" + "html"`), so the classification is widened to every
  // source file that mentions `html` at ALL. A file this guard cannot read is then
  // NAMED below rather than silently skipped. Keep the exemption map a
  // hand-audited list: each entry is a claim that the file produces no HTML of its
  // own, and a stale claim fails the second assertion (an exemption that outlives
  // its reason is a hole, not housekeeping).
  const NON_HTML_FILES = new Map([
    [
      'website/functions/blog/[[path]].ts',
      'renders HTML, but stamps no policy itself — every HTML response goes through ' +
        "`_lib.ts::ok()`, and `_lib.ts` IS in HTML_SITES, so its stamp is governed there",
    ],
    ['website/functions/blog/feed.xml.ts', 'RSS/XML feed: `html` appears only in the `escapeHtml` helper'],
  ])
  const mentionsHtml = functionFiles().filter((rel) => /html/i.test(commentStripped(rel)))
  assert.deepEqual(
    mentionsHtml.filter((rel) => !guarded.has(rel) && !NON_HTML_FILES.has(rel)),
    [],
    'these files mention HTML but are neither in HTML_SITES nor named as non-producers — a new ' +
      'HTML surface that builds its media type dynamically would otherwise ship with no policy',
  )
  assert.deepEqual(
    [...NON_HTML_FILES.keys()].filter((rel) => !mentionsHtml.includes(rel)).sort(),
    [],
    'these NON_HTML_FILES entries no longer mention HTML — drop the stale exemption',
  )

  // A Content-Type the scan cannot READ as a literal — a variable, a concat, a
  // forwarded upstream value — is the other way to serve HTML without naming
  // `html` anywhere (`"text/" + "ht" + "ml"`, or a `mime` variable). A textual
  // mention scan is a heuristic, so the files that produce such a type are NAMED
  // rather than assumed harmless: the classification is a decision, not an
  // accident of spelling.
  const NON_LITERAL_CT = new Map([
    [
      'website/apps/dashboard/functions/api/provision.ts',
      'forwards the caller/upstream Content-Type through the proxy (JSON in practice)',
    ],
    [
      'website/functions/blog/api/generate-cover.ts',
      '`mime` comes from the cover image format (png/jpeg/webp), never html',
    ],
    [
      'website/functions/blog/api/images.ts',
      'two non-literal Content-Type sites, neither returning HTML: `rawContentType` is on ' +
        'an INTERNAL `Response` built only to drive `.formData()` (never returned), and ' +
        '`sniffed.mime` is sent only to outbound Supabase Storage after magic-byte sniffing ' +
        'restricts it to `image/png`, `image/jpeg`, or `image/webp`; every returned response ' +
        'is JSON or an empty 204 OPTIONS preflight',
    ],
    [
      'website/functions/contact/submit.ts',
      'the non-literal Content-Type is on an INTERNAL `Response` built only to drive ' +
        '`.formData()` for a form body (`application/x-www-form-urlencoded` or ' +
        '`multipart/form-data`) — it is never returned to the caller, and no returned ' +
        'response carries an html body (the only body-bearing return is JSON; the ' +
        'OPTIONS preflight is an empty 204)',
    ],
  ])
  const unreadableCt = (rel) => nonLiteralContentTypes(rel).length > 0
  assert.deepEqual(
    functionFiles()
      .filter((rel) => unreadableCt(rel) && !guarded.has(rel) && !NON_LITERAL_CT.has(rel))
      .sort(),
    [],
    'these files set a Content-Type this scan cannot read as a literal and are not named — ' +
      'name them (with the reason the type is never html) or make the value a literal',
  )
  assert.deepEqual(
    [...NON_LITERAL_CT.keys()].filter((rel) => !unreadableCt(rel)).sort(),
    [],
    'these NON_LITERAL_CT entries no longer set a non-literal Content-Type — drop the stale exemption',
  )
})

test('every file that stamps a Content-Security-Policy is classified', () => {
  // `stampCount` above runs ONLY over `HTML_SITES` — a hand-written list. So the
  // window it opens (the stamp COUNT, the policy CONSTANT it must equal, and the
  // import provenance of that constant) is opened on six files and nothing else: a
  // `headers.set("Content-Security-Policy", …)` added to any other Function — a
  // new HTML producer, or a header set on a non-HTML response in a file nobody
  // classified — ships with no count, no constant check and no entitlement check
  // (#4768 gap 3 — verified green before this umbrella).
  //
  // This is the umbrella that makes the list a DECISION rather than a copy of the
  // tree: any file with an ATTRIBUTABLE stamp must be in `HTML_SITES`, or named
  // here with the reason its stamp is not an HTML surface. It mirrors the
  // cookie-writer umbrella in §2 — and, like it, the exemptions are pinned in BOTH
  // directions so a stale entry cannot read as coverage.
  //
  // ATTRIBUTABLE only, not the raw count: the fail-closed arms are a deliberate
  // over-capture (`map.set(k, v)`, `out[i] = html`), and keying here on those
  // would red ~a dozen files that stamp no header at all.
  const guarded = new Set(HTML_SITES.map(([rel]) => rel))
  const NON_HTML_CSP_STAMP_FILES = new Map([
    // none: a Function that stamps a literal CSP header is an HTML producer until
    // someone says otherwise, so `HTML_SITES` — with its count and its policy
    // constant — is where it belongs.
  ])
  const stamping = functionFiles().filter((rel) => attributableStamps(rel).length > 0)
  // Positive control: if the scan stopped resolving stamps, every filter below
  // would be empty and the umbrella a no-op.
  assert.ok(
    stamping.length >= HTML_SITES.length,
    `expected the guarded sites to stamp a CSP, found ${stamping.length} — the scan is broken`,
  )
  assert.deepEqual(
    stamping.filter((rel) => !guarded.has(rel) && !NON_HTML_CSP_STAMP_FILES.has(rel)).sort(),
    [],
    'these files stamp a Content-Security-Policy but are not in HTML_SITES — a stamp is the ' +
      'surplus this whole suite is about, so classify it: if the file answers with HTML, add ' +
      'it to HTML_SITES with its count and its policy constant; if it stamps a non-HTML ' +
      'response, name it in NON_HTML_CSP_STAMP_FILES with that reason',
  )
  assert.deepEqual(
    [...NON_HTML_CSP_STAMP_FILES.keys()].filter((rel) => !stamping.includes(rel)).sort(),
    [],
    'these NON_HTML_CSP_STAMP_FILES entries no longer stamp a CSP — drop the stale exemption',
  )
})

test('the strict path set covers every 200-rewrite that serves the app document', () => {
  // `public/_redirects` decides which request paths answer with the SPA
  // document, and those paths must carry STRICT_CSP. The four-path literal in
  // `_headers` and the rewrite table here are two statements of one fact, so a
  // new `X / 200` — or `X /index.html 200`, which serves the same document under a
  // second spelling — rewrite must fail this test (otherwise it silently serves
  // the session-bearing app under the relaxed policy).
  const rewrites = readFileSync(join(repoRoot, 'website/apps/dashboard/public/_redirects'), 'utf8')
    .split('\n')
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith('#'))
    .map((l) => l.split(/\s+/))
    .filter(
      (cols) => cols.length >= 3 && cols[2] === '200' && APP_DOCUMENT_DESTINATIONS.has(cols[1]),
    )
    .map((cols) => cols[0])
  assert.ok(rewrites.length > 0, 'expected the app-document 200-rewrites in public/_redirects')
  const unpinned = rewrites.filter((p) => !STRICT_PATHS.includes(p))
  assert.deepEqual(
    unpinned,
    [],
    'these paths 200-rewrite to the SPA document but are not pinned to STRICT_CSP',
  )
})

test('the guard scans real files (no accidental empty pass)', () => {
  // A guard that silently iterates nothing is a no-op gate. Assert the
  // enumeration found the files it is supposed to protect, and that it covers
  // every JS/TS extension Pages Functions can be written in.
  const files = functionFiles()
  assert.ok(files.length > 20, `expected the functions trees to be scanned, found ${files.length}`)
  // The extension set is a completeness claim, so test it: every regular file in
  // these trees must be one this guard scans. A new `functions/x.js` would
  // otherwise be invisible to every check above.
  const unscanned = functionsRoots()
    .flatMap((root) => walk(join(repoRoot, root)))
    .map((f) => relative(repoRoot, f))
    .filter((f) => !SOURCE_EXTENSIONS.some((ext) => f.endsWith(`.${ext}`)))
  assert.deepEqual(
    unscanned,
    [],
    'these files sit in a Functions tree but are not scanned — add their extension to SOURCE_EXTENSIONS',
  )
  for (const rel of [DASHBOARD_SESSION_TS, DASHBOARD_CONFIRM_TS, MARKETING_HEADERS_TS]) {
    assert.ok(statSync(join(repoRoot, rel)).isFile(), `${rel} must exist`)
  }
})

// ── the readers themselves, pinned ───────────────────────────────────────────

test('the header-call readers see every direct member-call spelling', () => {
  // Pinned directly, for the same reason `commentStrippedSource` is: the scans
  // above all depend on these two readers, and the optional-chained spellings
  // are the ones that were LOST in a refactor once already (`headerCallMethod`
  // exists because of that regression). No file in this repo happens to use
  // `?.set(` or a template-keyed `.set(`, so without THIS test the regression is
  // invisible: narrowing `headerCallMethod` back to `CallExpression` only, or
  // deleting the `TemplateLiteral` branch of `cspHeaderName`, leaves every other
  // test in this file green while the scans silently narrow again.
  const read = (src) => {
    const out = []
    visitNodes(parseSource(src, 'probe.ts').program, (node) => {
      const method = headerCallMethod(node)
      if (method !== null) {
        out.push([method, cspHeaderName(node.arguments?.[0])])
      }
    })
    return out
  }
  const CSP = 'Content-Security-Policy'
  for (const [src, expected] of [
    [`h.set("${CSP}", P)`, [['set', 'content-security-policy']]],
    [`h?.set("${CSP}", P)`, [['set', 'content-security-policy']]],
    [`h.set?.("${CSP}", P)`, [['set', 'content-security-policy']]],
    [`h.set(\`${CSP}\`, P)`, [['set', 'content-security-policy']]],
    ['h.append(`Content-Type`, m)', [['append', 'content-type']]],
    ['h?.append(`Content-Type`, m)', [['append', 'content-type']]],
    // A non-CSP header read as a call still proves the CALL is seen; the scans
    // filter on the name, not on the method.
    ['h.set("X-Other", v)', [['set', 'x-other']]],
  ]) {
    assert.deepEqual(read(src), expected, `not read as a set/append call: ${src}`)
  }
  // An INTERPOLATED template key stays UNREADABLE on purpose: the scans fail
  // closed on a null name, so the call is still seen (method != null) while the
  // header it stamps is treated as unattributable rather than as "not a CSP".
  assert.deepEqual(read('h.set(`Content-${x}`, P)'), [['set', null]])
  // A call that IS a member call is read whatever the method — the callers do
  // the set/append filtering — so a non-set method is a read, not a null.
  assert.deepEqual(read('h.get("Content-Type")'), [['get', 'content-type']])
  assert.deepEqual(read('h.set(SOME_VAR, v)'), [['set', null]])
})

test('the stamp readers fail closed on an unreadable header name, whatever the value', () => {
  // The guard's contract (and docs/plans/2026-09-22-3525-csp-no-store.md §Residuals):
  // a header name that is NOT a literal — a variable passed to `.set`, a computed
  // object key, a computed assignment target — may or may not stamp the CSP, so it
  // is an UNATTRIBUTABLE stamp and fails closed. Gating that branch on the VALUE
  // ("only if it is a known policy constant") is a fail-open hole: a beacon-less
  // second CSP written with a literal or locally-built policy beside a valid one
  // would go uncounted, so `stampCount` stays at the pinned value and both guard
  // tests stay green while the served policy is narrowed (a browser INTERSECTS
  // two CSP headers). Pinned here so the fail-closed half cannot regress silently.
  const count = (src) => countStamps(parseSource(src, 'probe.ts'))
  const names = (src) => stampNames(parseSource(src, 'probe.ts'))

  // The regression shape: an unreadable NAME with a NON-constant policy value.
  assert.equal(count('h.set(HDR_VAR, "default-src \'none\'")'), 1, 'an unreadable .set name with a literal policy fails closed')
  assert.deepEqual(
    names('h.set(HDR_VAR, "default-src \'none\'")'),
    ['(unreadable header name)'],
    'an unreadable .set name with a literal policy is recorded as unattributable',
  )
  assert.equal(count('h.set(HDR_VAR, LOCAL_POLICY)'), 1, 'an unreadable .set name with a built policy fails closed')
  assert.equal(
    count('const o = { [HDR_VAR]: "default-src \'none\'" }'),
    1,
    'a computed object key with a literal policy fails closed',
  )
  assert.equal(count('h[HDR_VAR] = LOCAL_POLICY'), 1, 'a computed assignment of a built policy fails closed')

  // The same shapes carrying a known policy binding must ALSO fail closed — this
  // half already held before; asserted so a future narrowing cannot keep it alone.
  assert.equal(count('h.set(HDR_VAR, RELAXED_CSP)'), 1, 'an unreadable .set name with a policy constant fails closed')
  assert.deepEqual(
    names('h.set(HDR_VAR, RELAXED_CSP)'),
    ['(unreadable header name)'],
    'an unreadable .set name with a policy constant is recorded as unattributable',
  )
  assert.equal(count('h[HDR_VAR] = RELAXED_CSP'), 1, 'a computed assignment of a policy constant fails closed')
  assert.deepEqual(
    names('h[HDR_VAR] = RELAXED_CSP'),
    ['(unreadable header name)'],
    'a computed assignment of a policy constant is recorded as unattributable',
  )

  // The DOCUMENTED residual: a non-header collection write is over-captured. That
  // is why the blog's allocator lives in `_shared/slug.ts` (not an HTML-producing
  // file) rather than the guard being widened; pinning it makes the trade honest.
  assert.equal(count('slugCounts.set(base, n + 1)'), 1, 'a Map.set is over-captured as an unattributable stamp (documented residual)')
  assert.deepEqual(
    names('slugCounts.set(base, n + 1)'),
    ['(unreadable header name)'],
    'a Map.set records the over-capture as an unattributable name',
  )
  assert.equal(
    count('out[tocIndex] = top.length ? "<nav></nav>" : ""'),
    1,
    'a computed member assignment is over-captured as an unattributable stamp (documented residual)',
  )

  // A literal header name with a known constant still counts and is attributed.
  assert.equal(
    count('const h = {"Content-Security-Policy": RELAXED_CSP}'),
    1,
    'a literal CSP object property still counts',
  )
  assert.deepEqual(names('const h = {"Content-Security-Policy": RELAXED_CSP}'), ['RELAXED_CSP'])

  // The FOURTH shape: a pair in an array-of-pairs `HeadersInit`. Pinned in BOTH
  // scans — a shape one of them models and the other does not lets the count and
  // the names disagree about what a stamp is, which is how a beacon-less pair
  // slips past the entitlement check while the count still matches.
  assert.equal(
    count('const h = new Headers([["Content-Security-Policy", "default-src \'none\'"]])'),
    0,
    'a CSP pair whose VALUE is a literal is not a policy binding — the count is not where it bites',
  )
  assert.deepEqual(
    names('const h = new Headers([["Content-Security-Policy", "default-src \'none\'"]])'),
    ['"default-src \'none\'"'],
    'a CSP pair with a literal value is ATTRIBUTED, so the entitlement check can red it',
  )
  assert.equal(
    count('const h = new Headers([["Content-Security-Policy", RELAXED_CSP]])'),
    1,
    'a CSP pair carrying a policy constant counts',
  )
  assert.deepEqual(
    names('const h = new Headers([["Content-Security-Policy", RELAXED_CSP]])'),
    ['RELAXED_CSP'],
    'a CSP pair carrying a policy constant is attributed to it',
  )
  // The bound, pinned: an UNREADABLE first element is NOT modelled in this shape.
  // A 2-element array is not evidence of a headers pair on its own (see the
  // residual note in `countStamps`), so this arm is attribution-only BY DESIGN —
  // asserted here so a future widening or narrowing is a deliberate edit.
  assert.equal(count('const p = [HDR_VAR, "x"]'), 0, 'an unreadable pair element is not modelled')
  assert.deepEqual(
    names('const p = [HDR_VAR, "x"]'),
    [],
    'an unreadable pair element is not attributed',
  )
  // ...and a pair for a header that is not the CSP is not a stamp at all.
  assert.equal(count('const p = [["Content-Type", mime]]'), 0, 'a non-CSP pair is not a stamp')
  assert.deepEqual(names('const p = [["Content-Type", mime]]'), [], 'a non-CSP pair is not attributed')
})
