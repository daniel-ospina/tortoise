<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16270#issuecomment-7709913215 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Keep a new dashboard sign-in when an older read finds an invalid session

## Scope + Plan — #16270

### Confirmed problem

A browser accepts a cookie change even if the page ignores an old answer. With two synthetic users on the [actual local sign-in stack](https://github.com/daniel-ospina/tortoise/issues/16270#issuecomment-7710674305), an old revoked-session response delivered after a new sign-in turned the next independent read from 200 to 401. Delivering it first or removing just the cookie deletion in the probe preserved the new account. [Further controlled runs](https://github.com/daniel-ospina/tortoise/issues/16270#issuecomment-7710540875) reproduced this for missing, revoked and expired rows, including a change between the two reads. High confidence in the cause. No incidence estimate for customers.

**FALSIFIER:** Reject the remedy if either response order loses the new session for those local invalid states, if an invalid session yields an account, if an old account can still use setup controls, or if provider rejection, deliberate sign-out or outage handling regresses.

### Alternatives considered

- Ignoring or cancelling an old page request cannot undo a header already applied by the browser. A second page can also have an outstanding check.
- Avoiding deletion for every 401 would keep a provider-rejected handle whose local row is still valid. In a synthetic control the next provider outage then showed the old user. Rejected under the [decision](https://github.com/daniel-ospina/tortoise/issues/16270#issuecomment-7710540875). Do not revoke a possibly rotated credential in this change.
- **Choose local invalidation only.** Preserve server rejection and remove the cookie write in GET when the store positively reports an absent, revoked or expired local session at either read. Preserve the differing provider result even though today it shares the same internal reason. The signed-out browser can retain an unusable handle up to the remainder of its 400-day lifetime and incur another store read. A new sign-in replaces it. Explicit sign-out clears it.

### Complexity and domains

Standard, one observable correction across the existing GET and a shared internal helper. Treat auth code as high impact in implementation review. No change to the authorization decision, credential rotation, cookie identity, lifetime, public JSON, CSRF policy, UI, redirects, schema or deployment. This is runtime behavior. It does not implement a new enforcement gate. Keep #16270 open while the separate late provider rejection remains unresolved.

### Integration Surface Map

| Surface | Risk | Test layer | Observable result |
| --- | --- | --- | --- |
| Older account check, new sign-in | Delayed 401 removes the new cookie | Chromium, local Pages Functions, D1 and mock identity provider | Independent GET still returns the second user in either delivery order. |
| Both local lookups | Invalid row authorizes, mutates a cookie or revives an old account | Actual bundled GET with controlled store plus D1 session tests | Existing 401 body and no-store, no session cookie change, denied again on the next request. Preserve expired-row revocation. |
| Rejected credentials and outages | False sign-in, false sign-out or changed behavior on another route | Handler, provider and proxy suites | Existing rejected-refresh 401 still clears the cookie. Unavailable store keeps its existing 503. Provider unavailability keeps its existing outcome for a valid row. |
| Logout and account controls | Sign-out fails silently or an old setup survives | Real sign-out, CSRF tests and existing onboarding browser checks | Old session cannot be reused. No prior setup, key prompt or wrong account after a switch. |

### Research

[Initial findings](https://github.com/daniel-ospina/tortoise/issues/16270#issuecomment-7709913215), [delegated policy and counterexample](https://github.com/daniel-ospina/tortoise/issues/16270#issuecomment-7710540875), [real browser proof](https://github.com/daniel-ospina/tortoise/issues/16270#issuecomment-7710674305). The [host-only decision](https://github.com/daniel-ospina/tortoise/issues/3501#issuecomment-5746441260), [origin migration](https://github.com/daniel-ospina/tortoise/pull/4104) and #3485 status contract remain binding. [HTTP cookie processing](https://www.rfc-editor.org/rfc/rfc6265#section-5.3) replaces by scope. [OWASP session guidance](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html#session-expiration) supports retaining server-side invalidation. The issue records the deliberate exception to immediate client deletion. [Playwright's standalone context](https://playwright.dev/python/docs/api/class-apirequestcontext) avoids applying the old response to the live jar early. [Route fulfillment](https://playwright.dev/python/docs/api/class-route#route-fulfill) lets the test deliver a real response later.

### Wiring

At [31ac421d09](https://github.com/daniel-ospina/tortoise/tree/31ac421d09f61b728d582c751fb744b0fadf67d3), server paths are under `website/apps/dashboard/functions/`. Dashboard paths are under `website/apps/dashboard/`.

| Location | Role and boundary |
| --- | --- |
| `api/session.ts:29–90,102–144` | Read the host cookie, distinguish missing input, store failure, locally absent or expired row, token result and authenticated profile. Only change the cookie side effect for local invalidity on GET. Keep explicit guarded logout and its failure behavior intact. |
| `_shared/auth/session.ts:27,346–383,399–448,507–516` | Random handle, cookie scope, 400-day limit, revoked-row filter, revocation and no-store responses. No changes. |
| `_shared/auth/token.ts:47–61,134–179,191–210,215–241` | A second store read can observe a missing or expired row. Rejected refresh also uses no_session. Keep both ok and reason stable and identify a local rejection internally. Do not change refresh coalescing or rotation. |
| `_shared/auth/supabase.ts:186–211,306–315` | Existing provider classification. A definite credential rejection differs from a retryable failure. Leave classification and behavior unchanged. |
| `api/profile.ts:197,242`, `api/provision.ts:154`, `api/sb/[[path]].ts:210–216`, `api/v1/[[path]].ts:104–110` | Unchanged token callers, including their own failure and cookie policies. Never forward any internal discriminator. |
| `api/consent/start.ts:233`, `api/consent/token.ts:255`, `auth/link.ts:182`, `auth/set-email.ts:182`, `auth/update-password.ts:87`, `admin/[[path]].ts:128`, `blog/api/[[path]].ts:108` | Remaining token consumers must retain their own handling of the existing reasons. No new reason or new request. |
| `src/sessionGate.js:24–92`, `src/main.jsx:3677–3681,3930–3932,4002–4025,4072,5430,5601–5623,5883–5921,6356–6385`, `public/signup.html:196,870–893`, `functions/auth/index.ts:45–73` | Account linking and return, identity rechecks, mount, focus (including an older sign-out), deliberate POST logout and sign-in card. The signed-out branch stays on the card. No UI edits. |
| `website/apps/blog-admin/src/lib/session.ts:69–86`, `src/hooks/useAuth.ts:57–84` and `src/lib/session.test.ts:78–85` within blog-admin | Existing GET consumer distinguishes anonymous (401) from unavailable (503) and rechecks on focus. Retain its decisions and test the status boundary unchanged. |
| `tests/e2e/test_auth_bff_clickthrough.py:83–194` and `tests/e2e/auth/mock_supabase.mjs:232–261` | Existing local browser stack and two test identities. Use the existing email confirmation and OAuth flows. Isolate D1 explicitly per the [Pages command](https://developers.cloudflare.com/workers/wrangler/commands/pages/) and `tests/e2e/auth/bff_test_helpers.py:46–60`. |
| `tests/e2e/auth/test_bff_flow.py:304–319,919–947,1104,1271–1388`, `src/tokenRefreshValidation.test.js:35–155,314–335` | Existing real D1, sign-out, provider and expiry checks plus bundled handler testing pattern. Update the obsolete expiry comment if touched. |
| `tests/e2e/test_dashboard_onboarding.py:1719 onward`, `.github/workflows/ci.yml:328–330,2483–2499` | Account-switch controls, auth and real clickthrough selection. Use the existing jobs with their required flags. No new CI lane. |

### Implementation steps

1. In the existing real browser clickthrough suite add a behavior test using the isolated local stack. Use fresh private homes, random available loopback ports through the suite's port settings, no external calls, credentials, raw tokens in output or shared state. Use the test runner’s temporary directory fixture scoped to the browser module to pass an explicit private `--persist-to` path to its Wrangler invocation. Confirm the D1 state lands under that path, with no prior account data. Keep the existing auth suite’s pinned path in a disposable checkout. Use email confirmation (including the explicit POST) for the first synthetic identity and confirm it with a real session read. Save that test context in memory only. Sign out with the guarded POST. Assert directly that the browser's HttpOnly session cookie disappears before any subsequent GET. Independently verify the old handle fails against the server. Use the old cookie only in a standalone test request context to obtain the real 401. Deliver that exact response to a matching browser read once using route fulfillment. In separate runs do this before and after the second synthetic OAuth login. Verify the second user both immediately after login and on an independent, unmocked read after delivery. Never omit headers in the permanent test. Require the old-late case to fail on unchanged product code and the early case to pass. Clean up the contexts and local processes.
2. Use the existing bundled TypeScript test pattern to cover the same handler with an absent or expired row and with an intervening revocation or expiry. Drive the actual GET and real token helper with deterministic store and provider inputs. Exercise the first and second lookups separately. Check visible response, no-store and no cookie change for local invalidity, continued rejection, and that initial expiry preserves attempted revocation even when the write fails. Check definite provider rejection still expires the cookie, while a store or provider problem keeps its existing response for that stage. Preserve existing D1 and proxy tests. Check real initial expired-row revocation in the D1 suite when the write succeeds. Reuse the existing tests and fixtures where sufficient. Avoid implementation-specific call counts.
3. Change only the two runtime modules in the first and third wiring rows. For the first GET lookup keep the 401 errors and expired-row revocation but omit cookie writes for missing, revoked and expired. For the second lookup distinguish locally rejected rows inside the existing failed token result. Preserve the reason all consumers already understand. The GET must suppress the expiration only on positive local evidence. Never return the internal distinction in public data, add a second read to guess the cause, extend a cookie, change a provider result or report success because the cookie still exists. Correct now-stale comments. Verify R1–R4 with isolated mutations.
4. Run the affected Node tests, real auth flow, CSRF, proxy and browser suites on loopback, following the existing jobs. Require actual execution including the browser test, no silent skips or unrelated services. Run the existing blog-admin session mapping tests. Verify existing onboarding account checks independently against a freshly built dashboard. Before publication provide exact revision, tests, timings, red and green evidence with no secrets, reviews and any residuals. Controller independently repeats the full two-identity browser comparison on the merge, including the five local invalid states and the login page controls. Use Refs #16270. No automatic closure of the provider follow-up.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. A delayed local rejection erases a newer sign-in. A real browser using two identities must keep the second user in both orders. Restoring the original cookie deletion must lose the second login in the late case.
- R2. A local rejection takes the wrong path, or access is restored to a stale user. Test missing, revoked and expired rows including changes between lookups. Require original 401 errors, no-store, no cookie write, no restoration even under subsequent provider failure, preserved expiry revocation and no leaked identity. Fail on deletion at either lookup, skipped expiry revocation or acceptance of an invalid handle.
- R3. A genuine provider rejection or outage changes behavior or another consumer breaks. Exercise the actual GET through the token helper and real proxy cases. Distinguish a dead refresh (401 plus deletion) from unavailable storage on initial lookup (503) and a temporary decoration failure on a valid row. A blanket suppression or reason change that confuses these must fail.
- R4. A real sign-out becomes ineffective or a previous account's controls remain usable. Independently check guarded POST success, cookie disappearance before another read, replay of the old handle, CSRF rejection and failed revocation behavior. Verify both account-switch cases in the onboarding browser suite and the sign-in card with a retained invalid handle. Accept no old account, local setup selection or key request on the replacement account. Deliberate removal of logout revocation or deletion must be observable.

**Threat classes** (not adversarial)

**Out of scope — must NOT be raised** unless caused by the change, newly reachable or defeating its objective.

- Other endpoints' stale responses, the separately recorded provider-rejection race, credential rotation or lifetime redesign, unrelated styles, onboarding copy, provider configuration, rollout and production accounts. Preserve their current contracts.

**Acceptance:** R1–R4 have behavioral evidence and clean fresh independent code and test review. No secret exposure, new public field, weaker rejection or unresolved findings on this surface. The residual late provider rejection stays recorded on #16270.

## Independent plan review

**Rounds:** 2 (verifiers: 1 per round, class: code)

1. The verifier found missing consumers and possible shared local test state. Added the live account-switch paths, blog-admin and explicit per-module D1 persistence, plus independent proof of browser cookie deletion at logout.
2. A fresh verifier checked the server, browser, all local invalid states, the provider exception, the research and R1–R4. NO ISSUES FOUND. The mount check also includes the existing read in `src/main.jsx:4385`. [#4104](https://github.com/daniel-ospina/tortoise/pull/4104) and the [session store](https://github.com/daniel-ospina/tortoise/blob/31ac421d09f61b728d582c751fb744b0fadf67d3/docs/engineering/auth/d1-session-store.md) specify the response contract for the #3485 incident. The unused blog-admin sign-out helper is a separate concern. Implementation and mutation evidence remain required.
