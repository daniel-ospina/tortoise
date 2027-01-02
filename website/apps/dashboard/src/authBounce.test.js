// authBounce.test.js — #3930. The regression guard for the app-origin auth bounce.
//
// THE PROPERTY UNDER TEST
// -----------------------
// A signed-out visit to a real app pathname must carry that pathname (and its
// query) across the bounce to /auth, so the visitor is returned to the page they
// asked for — and the value must be a same-origin PATH, so the bounce cannot
// become an open redirect.
//
// WHY IT IS A PURE-MODULE TEST PLUS TWO PINS
// ------------------------------------------
// The dashboard has no React test runtime, so — like sessionGate.test.js — the
// behaviour is proven by executing the real extracted module, and the wiring is
// pinned by reading main.jsx as TEXT. A pure test would pass even if main.jsx
// never called the module; the wiring pin would pass even if the module were
// wrong. The third pin is the producer↔consumer MIRROR: the /auth page's inline
// allowlist cannot import this module (inline HTML in the ASSETS project, vs a
// Vite bundle), so the two route lists are copies — and a silent drift between
// them is exactly the #3930 symptom (a return-to emitted but dropped).
//
// NON-VACUITY: the wiring pin EXECUTES the real `bounceToAuth` body against the
// real module and asserts the destination it emits, so it cannot be satisfied
// by a decoy token elsewhere in the function (a text pin could — see the note
// at the pin). The regression itself is proven red by the branch's RED run.

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { stripComments } from './testSupport.js'
import {
  APP_RETURN_ROUTES,
  APP_SUBTREE_ROUTES,
  authBounceTarget,
  billingReturnHash,
  isAppReturnPath,
} from './authBounce.js'

const here = dirname(fileURLToPath(import.meta.url))
const dashboardRoot = join(here, '..')
// HTML comments are stripped too: `stripComments` handles JS `//` and `/* */`,
// but signup.html is HTML, so a decoy declaration left in a `<!-- -->` comment
// could otherwise satisfy (or red) the pins below.
const signupHtml = stripComments(
  readFileSync(join(dashboardRoot, 'public', 'signup.html'), 'utf8').replace(/<!--[\s\S]*?-->/g, ''),
)
const mainJsx = stripComments(readFileSync(join(here, 'main.jsx'), 'utf8'))

/** The `next` the bounce offers, or null when it offers none. */
function nextOf(target) {
  return new URLSearchParams(target.split('#')[0].replace(/^\/auth/, '')).get('next')
}

// ── the allowlist ──────────────────────────────────────────────────────────

test('accepts the app origin real pathname routes', () => {
  // Single pages: exact form and the trailing-slash form. Both are routed —
  // `_redirects` 200-rewrites `/team/`, and main.jsx's welcome mode accepts
  // `/welcome/`.
  for (const path of ['/welcome', '/welcome/', '/team', '/team/']) {
    assert.equal(isAppReturnPath(path), true, `${path} is a real app route`)
  }
  // The console is a SUBTREE: functions/admin/[[path]].ts serves the shell at
  // any depth, so its sub-paths are real destinations.
  for (const path of ['/admin', '/admin/', '/admin/blog', '/admin/blog/edit', '/admin/assets/index-DS3aDc5i.js']) {
    assert.equal(isAppReturnPath(path), true, `${path} is a real console route`)
  }
})

test('rejects everything that is not an app route', () => {
  for (const path of [
    // single pages do NOT own sub-paths — /team/x and /welcome/x 404
    '/team/x',
    '/welcome/x',
    // prefix confusion
    '/welcomex',
    '/welcomex/y',
    '/welcomes',
    '/administrator',
    '/administer',
    // the app root: the default landing needs no return-to
    '/',
    // the auth page itself: carrying it as a return-to would loop
    '/auth',
    '/auth/callback',
    // off the allowlist entirely
    '/blog',
    '/signin',
    '/nonsense-probe-xyz',
    // not a pathname at all
    '',
    null,
    undefined,
    42,
  ]) {
    assert.equal(isAppReturnPath(path), false, `${String(path)} must not be a return-to`)
  }
})

// ── the bounce target ──────────────────────────────────────────────────────

test('carries the requested path AND its query as next', () => {
  // The two deep links #3930 exists for: the Stripe return handoff and the
  // recovery panel.
  const stripe = authBounceTarget({ pathname: '/team', search: '?session_id=abc' })
  assert.equal(nextOf(stripe), '/team?session_id=abc', `stripe return lost: ${stripe}`)
  assert.equal(stripe.split('#')[0], '/auth?session_id=abc&next=%2Fteam%3Fsession_id%3Dabc')

  const reset = authBounceTarget({ pathname: '/welcome', search: '?reset=1' })
  assert.equal(nextOf(reset), '/welcome?reset=1', `recovery panel lost: ${reset}`)

  assert.equal(nextOf(authBounceTarget({ pathname: '/welcome', search: '' })), '/welcome')
  assert.equal(nextOf(authBounceTarget({ pathname: '/team/', search: '' })), '/team/')
  assert.equal(nextOf(authBounceTarget({ pathname: '/admin/blog', search: '' })), '/admin/blog')
})

test('the bounce is a same-origin PATH — never an origin', () => {
  // Every accepted target must resolve to the app origin and to an app route.
  // This is the open-redirect assertion at the producer: the value is a path,
  // so it cannot name a host.
  const app = 'https://app.premiselabs.co'
  for (const [pathname, search] of [
    ['/team', '?session_id=abc'],
    ['/welcome', '?reset=1'],
    ['/admin/blog', ''],
    ['/team', '?x=//evil.com'],
  ]) {
    const target = authBounceTarget({ pathname, search })
    const next = nextOf(target)
    assert.ok(next, `no return-to emitted for ${pathname}`)
    const resolved = new URL(next, app)
    assert.equal(resolved.origin, app, `next escaped the origin: ${next} → ${resolved.origin}`)
    assert.equal(isAppReturnPath(resolved.pathname), true, `next is not an app route: ${next}`)
    assert.ok(!next.startsWith('//'), `next is protocol-relative: ${next}`)
  }
})

test('ignores an off-allowlist or absolute pathname', () => {
  for (const pathname of ['/blog', '/', '/auth', 'https://evil.com', '//evil.com', '/..//evil.com', 'javascript:alert(1)']) {
    const target = authBounceTarget({ pathname, search: '' })
    assert.equal(nextOf(target), null, `off-allowlist pathname produced a next: ${pathname} → ${target}`)
    assert.equal(target, '/auth')
  }
})

test('preserves the existing bounce behaviour', () => {
  // The OAuth error banner rides the target; a live credential fragment never
  // does (oauthErrorHash() is the caller's guard — see main.jsx).
  const withError = authBounceTarget({ pathname: '/team', search: '?claim=1', errorHash: '#error=denied' })
  assert.equal(withError, '/auth?claim=1&next=%2Fteam%3Fclaim%3D1#error=denied')

  // No return-to: the query still rides through (the claim card depends on it).
  assert.equal(authBounceTarget({ pathname: '/', search: '?claim=1' }), '/auth?claim=1')
  assert.equal(authBounceTarget({}), '/auth')

  // A caller that forgets the leading '?' must not corrupt the path.
  assert.equal(nextOf(authBounceTarget({ pathname: '/team', search: 'session_id=abc' })), '/team?session_id=abc')
})

test('this module is the single source of next', () => {
  // A caller-supplied `next` must be dropped, not nested: otherwise the bounce
  // would forward a second, unchecked return-to (or nest it inside the emitted
  // one). The consumer validates `next` anyway, but the producer must not rely
  // on that — one carrier, one writer.
  assert.equal(nextOf(authBounceTarget({ pathname: '/', search: '?next=https%3A%2F%2Fevil.com' })), null)
  const nested = authBounceTarget({ pathname: '/team', search: '?next=%2Fadmin&a=1' })
  assert.equal(nextOf(nested), '/team?a=1', `the caller's next was nested: ${nested}`)
})

test('the SPA bounce never mints the server gate stale marker', () => {
  // `stale=1` arms the /auth page's no-forward loop-breaker and suppresses the
  // session probe. It is a SERVER-gate verdict (welcome.ts, admin/[[path]].ts);
  // the SPA has no session verdict, so forwarding a deep link's `stale=1` would
  // let /team?stale=1 show a signed-in visitor the sign-in card.
  const target = authBounceTarget({ pathname: '/team', search: '?stale=1&session_id=abc' })
  assert.doesNotMatch(target, /(?:^|[?&])stale=1/, `the bounce minted stale=1: ${target}`)
  assert.equal(nextOf(target), '/team?session_id=abc', target)
})

test('tolerates a non-string or absent search and a null options bag', () => {
  // The module is a public, unit-tested seam — the defaults only cover
  // `undefined`, and `null` used to throw or corrupt the emitted path.
  assert.equal(authBounceTarget({ pathname: '/team', search: null }), '/auth?next=%2Fteam')
  assert.equal(authBounceTarget({ pathname: '/team', search: 42 }), '/auth?next=%2Fteam')
  assert.equal(authBounceTarget(null), '/auth')
  assert.equal(authBounceTarget(undefined), '/auth')
})

// ── wiring pin: main.jsx must use the module ───────────────────────────────

/** Extract the LAST top-level `function <name>() { … }` from source by brace
 * counting. LAST, not first: JS hoisting means the last duplicate declaration
 * wins at runtime, so taking the first would read a function that never runs —
 * a correct decoy above an evasive broken body would satisfy the pin. */
function functionBody(src, name) {
  const start = src.lastIndexOf(`function ${name}(`)
  // Uniqueness: the pin must read the ONE declaration that runs. A nested-scope
  // duplicate (inside a later top-level function) would otherwise be picked by
  // lastIndexOf while the effective top-level function stayed broken.
  assert.equal(
    (src.match(new RegExp(`function ${name}\\(`, 'g')) || []).length,
    1,
    `main.jsx declares ${name} more than once — the pin cannot tell which one runs`,
  )
  assert.ok(start !== -1, `${name} not found in main.jsx`)
  const open = src.indexOf('{', start)
  assert.ok(open !== -1, `no body for ${name}`)
  let depth = 0
  for (let i = open; i < src.length; i += 1) {
    if (src[i] === '{') depth += 1
    else if (src[i] === '}') {
      depth -= 1
      if (depth === 0) return src.slice(start, i + 1)
    }
  }
  throw new Error(`unbalanced braces in ${name}`)
}

test('main.jsx delegates its bounce to this module', () => {
  assert.match(mainJsx, /import\s*\{[^}]*\bauthBounceTarget\b[^}]*\}\s*from\s*'\.\/authBounce\.js'/, 'the module is not imported')
  // EXECUTE the real body against the real module. A text pin for the token
  // `pathname: window.location.pathname` is bypassable: a decoy object literal
  // anywhere in the body satisfies it while the call itself drops the pathname.
  // Only running the function proves the pathname is what the destination is
  // built FROM.
  const body = functionBody(mainJsx, 'bounceToAuth')
  const makeBounceToAuth = new Function('window', 'authBounceTarget', `${body}; return bounceToAuth`)
  const calls = []
  const bounce = makeBounceToAuth(
    { location: { pathname: '/team', replace: (u) => calls.push(u) } },
    authBounceTarget,
  )
  bounce('?session_id=abc', '')
  assert.equal(
    calls[0],
    '/auth?session_id=abc&next=%2Fteam%3Fsession_id%3Dabc',
    'a signed-out /team deep link must carry its pathname (and query) to /auth',
  )
  // And a pathname that is NOT an app route must carry nothing: the wiring
  // inherits the module's allowlist rather than forwarding whatever the
  // document's pathname happens to be.
  const calls2 = []
  const bounce2 = makeBounceToAuth(
    { location: { pathname: '/blog', replace: (u) => calls2.push(u) } },
    authBounceTarget,
  )
  bounce2('', '')
  assert.equal(calls2[0], '/auth', 'a non-route pathname must not become a return-to')
  // The pre-#3930 destination built itself from the origin + search + hash only.
  assert.doesNotMatch(mainJsx, /['"]\/auth['"]\s*\+\s*search/, 'the pathname-dropping bounce is back')
})

// ── producer ↔ consumer mirror pin ─────────────────────────────────────────

test('signup.html mirrors the route allowlist and the subtree set', () => {
  function literal(name) {
    const m = signupHtml.match(new RegExp(`var ${name} = (\\[[^\\]]*\\])`))
    assert.ok(m, `${name} literal not found in signup.html — the mirror cannot be checked`)
    return JSON.parse(m[1])
  }
  assert.deepEqual(literal('APP_RETURN_ROUTES'), APP_RETURN_ROUTES, 'the /auth allowlist drifted from src/authBounce.js')
  assert.deepEqual(literal('APP_SUBTREE_ROUTES'), APP_SUBTREE_ROUTES, 'the subtree set drifted from src/authBounce.js')
  // The pre-#3930 consumer hard-coded /admin; a revert must red this pin.
  assert.doesNotMatch(signupHtml, /path !== "\/admin" && path !== "\/admin\/"/, 'the /admin-only predicate is back')
  // The query must ride the return-to, or /team?session_id= loses the handoff.
  assert.match(signupHtml, /var ret = path \+ u\.search/, 'the return-to no longer carries the query')
})

test('both Billing links survive sign-in without forwarding arbitrary fragments', () => {
  const bounce = new Function('window', 'authBounceTarget',
    functionBody(mainJsx, 'bounceToAuth') + '; return bounceToAuth')
  // Both app documents that can carry a Billing fragment: the root and the
  // `/team` Stripe-return document (`_billing_default_success_url`).
  for (const pathname of ['/', '/team', '/team/']) {
    for (const hash of ['#/billing', '#/settings/billing', '#/billing?code=secret', '#access_token=secret', '#//example.com']) {
      let result
      bounce({ location: { pathname, hash, replace: url => { result = url } } }, authBounceTarget)()
      if (hash.includes('=') || hash.includes('//')) {
        assert.ok(!result.includes(hash), 'the raw fragment must not ride the bounce')
        assert.doesNotMatch(result, /secret|example\.com/, 'a credential fragment must never be forwarded')
        continue
      }
      const next = nextOf(result)
      assert.equal(next, '/team?view=billing')
      const destination = new URL(next, 'https://app.premiselabs.co')
      assert.ok(isAppReturnPath(destination.pathname))
      assert.equal(billingReturnHash(destination), '#/settings/billing')
    }
  }
  assert.equal(billingReturnHash({ pathname: '/welcome', search: '?view=billing' }), '')
  assert.equal(billingReturnHash({ pathname: '/team', search: '?session_id=abc' }), '')
})

test('a no-argument bounce keeps the document query', () => {
  // The focus-401 and logout callers bounce with no arguments; the query must
  // still ride as next, or `/team?view=billing` lands on Overview after
  // signing in again (the dashboard skips its first hash sync).
  const bounce = new Function('window', 'authBounceTarget',
    functionBody(mainJsx, 'bounceToAuth') + '; return bounceToAuth')
  let result
  bounce({ location: { pathname: '/team', search: '?view=billing', hash: '', replace: url => { result = url } } }, authBounceTarget)()
  assert.equal(nextOf(result), '/team?view=billing')
  assert.equal(
    billingReturnHash(new URL(nextOf(result), 'https://app.premiselabs.co')),
    '#/settings/billing',
  )
})

test('a Billing bounce keeps the Stripe return handoff on the same document', () => {
  // `/team?session_id=…` is the checkout return; if it also carries a Billing
  // fragment the destination must still name Billing AND keep the session id,
  // or the fulfillment poll never runs and a slow webhook leaves the user Free.
  const target = authBounceTarget({
    pathname: '/team', search: '?session_id=abc', hash: '#/billing',
  })
  assert.equal(nextOf(target), '/team?view=billing&session_id=abc')
  const destination = new URL(nextOf(target), 'https://app.premiselabs.co')
  assert.equal(destination.searchParams.get('session_id'), 'abc')
  assert.equal(billingReturnHash(destination), '#/settings/billing')
  // The module's own `view` marker is not duplicated by a caller-supplied one.
  assert.equal(
    nextOf(authBounceTarget({ pathname: '/team', search: '?view=billing&session_id=abc', hash: '#/billing' })),
    '/team?view=billing&session_id=abc',
  )
})
