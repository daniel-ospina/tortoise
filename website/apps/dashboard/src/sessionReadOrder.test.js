// sessionReadOrder.test.js — #16270
//
// A read-only `/api/session` check that finds a locally absent, revoked or
// expired row must reject the request WITHOUT deleting the browser cookie. A
// delayed response about an old account must not erase a newer sign-in, while
// explicit logout and a definite provider rejection keep their cookie clearing.
//
// The real handler (`functions/api/session.ts`) and the real token helper
// (`functions/_shared/auth/token.ts`) are bundled from source. Only D1 and the
// provider fetch are fakes, so the classification under test is the shipped one.

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { buildSync } from 'esbuild'

const here = dirname(fileURLToPath(import.meta.url))
const dashboardRoot = join(here, '..')

async function loadTs(entry) {
  const out = buildSync({
    entryPoints: [join(dashboardRoot, entry)],
    bundle: true,
    format: 'esm',
    platform: 'neutral',
    target: 'es2022',
    write: false,
  })
  const code = out.outputFiles[0].text
  return import(`data:text/javascript;base64,${Buffer.from(code).toString('base64')}`)
}

let sessionApiPromise
function sessionApi() {
  sessionApiPromise ??= loadTs('functions/api/session.ts')
  return sessionApiPromise
}

const HANDLE = 'handle-16270'
const APP = 'https://app.example.test'

const liveRow = (over = {}) => ({
  handle: HANDLE,
  user_id: 'user-1',
  refresh_token: 'refresh-0',
  revoked: 0,
  created_at: Date.now() - 60_000,
  expires_at: Date.now() + 3_600_000,
  access_token: 'access-0',
  access_token_expires_at: Date.now() + 3_600_000,
  ...over,
})

/**
 * A small D1 fake faithful to the statements the real handler + token helper
 * issue: both local session lookups, CAS revocation, and the refresh CAS.
 */
function createDb(initialRow, opts = {}) {
  const state = {
    row: initialRow ? { ...initialRow } : null,
    revokeAttempts: 0,
    beforeTokenLookup: null,
  }

  const db = {
    async exec() {
      if (opts.failExec) throw new Error('D1 exec unavailable')
    },
    prepare(sql) {
      return {
        bind: (...args) => ({
          async first() {
            if (/^SELECT handle,user_id,refresh_token,revoked,created_at,expires_at\b/.test(sql)) {
              if (opts.failFirstLookup) throw new Error('D1 first lookup unavailable')
              const row = state.row
              return row && row.handle === args[0] && row.revoked === 0 ? { ...row } : null
            }
            if (/^SELECT handle, refresh_token, access_token, access_token_expires_at, expires_at\b/.test(sql)) {
              if (state.beforeTokenLookup) {
                const hook = state.beforeTokenLookup
                state.beforeTokenLookup = null
                hook(state)
              }
              if (opts.failSecondLookup) throw new Error('D1 second lookup unavailable')
              const row = state.row
              return row && row.handle === args[0] && row.revoked === 0 ? { ...row } : null
            }
            if (/^SELECT access_token, access_token_expires_at\b/.test(sql)) {
              return state.row ? { ...state.row } : null
            }
            throw new Error(`unexpected SELECT: ${sql}`)
          },
          async run() {
            if (/^UPDATE sessions SET revoked = 1 WHERE handle = \?1 AND revoked = 0$/.test(sql)) {
              state.revokeAttempts += 1
              if (opts.failRevoke) throw new Error('D1 revoke write failed')
              if (opts.revokeNoChange) return { meta: { changes: 0 } }
              const row = state.row
              if (row && row.handle === args[0] && row.revoked === 0) {
                row.revoked = 1
                return { meta: { changes: 1 } }
              }
              return { meta: { changes: 0 } }
            }
            if (
              /^UPDATE sessions SET refresh_token = \?2, access_token = \?3, access_token_expires_at = \?4\s+WHERE handle = \?1 AND revoked = 0 AND refresh_token = \?5$/.test(
                sql.replace(/\s+/g, ' '),
              )
            ) {
              if (opts.failRefreshWrite) throw new Error('D1 refresh write failed')
              const row = state.row
              if (
                row &&
                row.handle === args[0] &&
                row.revoked === 0 &&
                row.refresh_token === args[4]
              ) {
                row.refresh_token = args[1]
                row.access_token = args[2]
                row.access_token_expires_at = args[3]
                return { meta: { changes: 1 } }
              }
              return { meta: { changes: 0 } }
            }
            throw new Error(`unexpected RUN: ${sql}`)
          },
        }),
      }
    },
  }
  return { db, state }
}

function providerResponse(body, status = 200) {
  const text = typeof body === 'string' ? body : JSON.stringify(body)
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => text,
    json: async () => (typeof body === 'string' ? JSON.parse(body) : body),
  }
}

async function withFetch(responder, fn) {
  const original = globalThis.fetch
  globalThis.fetch = async (url, init) => responder(String(url), init)
  try {
    return await fn()
  } finally {
    globalThis.fetch = original
  }
}

function envFor(db) {
  return {
    APP_ORIGIN: APP,
    SUPABASE_URL: 'https://provider.example.test',
    SUPABASE_ANON_KEY: 'anon-key',
    SESSIONS: db,
  }
}

async function readResponse(res) {
  const text = await res.text()
  return {
    status: res.status,
    setCookie: res.headers.get('Set-Cookie'),
    cacheControl: res.headers.get('Cache-Control') ?? '',
    body: JSON.parse(text),
  }
}

async function callSessionGet(db, path = '/api/session') {
  const { onRequestGet } = await sessionApi()
  const res = await onRequestGet({
    request: new Request(`${APP}${path}`, {
      headers: { Cookie: `__Host-session=${HANDLE}` },
    }),
    env: envFor(db),
  })
  return readResponse(res)
}

async function callSessionPost(db) {
  const { onRequestPost } = await sessionApi()
  const res = await onRequestPost({
    request: new Request(`${APP}/api/session`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Origin: APP,
        Cookie: `__Host-session=${HANDLE}`,
      },
    }),
    env: envFor(db),
  })
  return readResponse(res)
}

function assertLocalRejection(res, expectedError) {
  assert.equal(res.status, 401, `expected 401, got ${res.status}`)
  assert.deepEqual(res.body, { error: expectedError }, 'public body must not leak internals')
  assert.equal(res.setCookie, null, 'a read-only local rejection must not write the cookie')
  assert.match(res.cacheControl, /no-store/, 'session responses must stay uncacheable')
}

test('a local rejection at the first lookup rejects without touching the cookie', async () => {
  // Absent row — rejected now and on a repeat, with no cookie write.
  {
    const { db } = createDb(null)
    assertLocalRejection(await callSessionGet(db), 'not_signed_in')
    assertLocalRejection(await callSessionGet(db), 'not_signed_in')
  }

  // Revoked row — the local lookup filters it out.
  {
    const { db } = createDb(liveRow({ revoked: 1 }))
    assertLocalRejection(await callSessionGet(db), 'not_signed_in')
  }

  // Expired row — distinct body, revocation attempt preserved, no cookie write.
  {
    const { db, state } = createDb(liveRow({ expires_at: Date.now() - 1 }))
    assertLocalRejection(await callSessionGet(db), 'session_expired')
    assert.equal(state.revokeAttempts, 1, 'initial expiry must attempt revocation')
    assert.equal(state.row.revoked, 1, 'successful expiry revocation must land')
  }

  // Expired row when the revocation write fails — still attempted, still no
  // cookie write, and still the distinct expired response.
  {
    const { db, state } = createDb(liveRow({ expires_at: Date.now() - 1 }), {
      failRevoke: true,
    })
    assertLocalRejection(await callSessionGet(db), 'session_expired')
    assert.equal(state.revokeAttempts, 1, 'failed expiry revocation must still be attempted')
  }
})

test('a local rejection found at the second lookup rejects without touching the cookie', async () => {
  const changes = [
    ['removed', (state) => { state.row = null }],
    ['revoked', (state) => { state.row.revoked = 1 }],
    ['expired', (state) => { state.row.expires_at = Date.now() - 1 }],
  ]

  for (const [label, mutate] of changes) {
    const { db, state } = createDb(liveRow())
    let ran = false
    state.beforeTokenLookup = () => {
      ran = true
      mutate(state)
    }
    const res = await withFetch(
      () => {
        throw new Error('provider must not be needed for a local rejection')
      },
      () => callSessionGet(db),
    )
    assert.equal(ran, true, `${label}: the second lookup must have been reached`)
    assertLocalRejection(res, 'not_signed_in')

    // Still rejected on the next independent read, even with the provider down.
    const again = await withFetch(
      () => {
        throw new Error('provider outage after a local rejection')
      },
      () => callSessionGet(db),
    )
    assert.equal(again.status, 401, `${label}: a locally invalid handle must stay rejected`)
    assert.equal(again.setCookie, null, `${label}: no cookie write on a repeat rejection`)
    assert.match(again.cacheControl, /no-store/)
  }
})

test('provider rejection still clears the cookie while store and provider faults keep their stage outcomes', async () => {
  // A definitive provider rejection of a refresh on a still-live local row
  // keeps the existing 401 + cookie expiration.
  {
    const { db } = createDb(
      liveRow({ access_token: 'stale', access_token_expires_at: Date.now() - 1_000 }),
    )
    const res = await withFetch(
      () => providerResponse({ error_code: 'invalid_grant' }, 400),
      () => callSessionGet(db),
    )
    assert.equal(res.status, 401)
    assert.deepEqual(res.body, { error: 'not_signed_in' })
    assert.match(res.setCookie ?? '', /__Host-session=/, 'provider rejection still expires the cookie')
    assert.match(res.setCookie ?? '', /Max-Age=0/)
    assert.match(res.cacheControl, /no-store/)
  }

  // A retryable provider failure on a valid row keeps the existing degraded
  // 200 — it is not a sign-out and does not clear the cookie.
  {
    const { db } = createDb(
      liveRow({ access_token: 'stale', access_token_expires_at: Date.now() - 1_000 }),
    )
    const res = await withFetch(
      () => providerResponse({ error: 'upstream unavailable' }, 500),
      () => callSessionGet(db),
    )
    assert.equal(res.status, 200)
    assert.equal(res.body.user.id, 'user-1')
    assert.equal(res.setCookie, null)
  }

  // A temporary profile-decoration failure on a valid row remains 200 id-only.
  {
    const { db } = createDb(liveRow())
    const res = await withFetch(
      () => providerResponse({ error: 'profile lookup failed' }, 500),
      () => callSessionGet(db),
    )
    assert.equal(res.status, 200)
    assert.deepEqual(res.body.user, { id: 'user-1' })
    assert.equal(res.setCookie, null)
  }

  // Initial store failure remains 503 and never writes the cookie.
  {
    const { db } = createDb(liveRow(), { failExec: true })
    const res = await withFetch(
      () => {
        throw new Error('provider must not be reached')
      },
      () => callSessionGet(db),
    )
    assert.equal(res.status, 503)
    assert.deepEqual(res.body, { error: 'session_store_unavailable' })
    assert.equal(res.setCookie, null)
    assert.match(res.cacheControl, /no-store/)
  }

  // Second-lookup store failure keeps its existing degraded 200 for that stage.
  {
    const { db } = createDb(liveRow(), { failSecondLookup: true })
    const res = await withFetch(
      () => providerResponse({ error: 'provider must not be reached' }, 500),
      () => callSessionGet(db),
    )
    assert.equal(res.status, 200)
    assert.equal(res.body.user.id, 'user-1')
    assert.equal(res.setCookie, null)
  }
})

test('a failed logout revocation stays 503 and leaves the cookie and live row intact', async () => {
  const cases = [
    ['revoke write throws', { failRevoke: true }, 'session_store_unavailable'],
    ['revoke CAS misses a live row', { revokeNoChange: true }, 'revocation_failed'],
  ]
  for (const [label, opts, expectedError] of cases) {
    const { db, state } = createDb(liveRow(), opts)
    const res = await callSessionPost(db)
    assert.equal(res.status, 503, `${label}: sign-out failure must be 503`)
    assert.equal(res.body.error, expectedError, `${label}: unexpected error body`)
    assert.equal(res.setCookie, null, `${label}: failed sign-out must not clear the cookie`)
    assert.match(res.cacheControl, /no-store/)
    assert.equal(state.revokeAttempts, 1, `${label}: revocation must have been attempted`)
    assert.equal(state.row.revoked, 0, `${label}: the live session row must stay live`)
  }
})

test('the real token helper keeps reason no_session and marks only local row invalidity', async () => {
  const { getAccessTokenForSession } = await loadTs('functions/_shared/auth/token.ts')

  {
    const { db } = createDb(null)
    const result = await getAccessTokenForSession(envFor(db), HANDLE)
    assert.equal(result.ok, false)
    assert.equal(result.reason, 'no_session')
    assert.equal(result.localInvalid, true)
  }

  {
    const { db } = createDb(liveRow({ expires_at: Date.now() - 1 }))
    const result = await getAccessTokenForSession(envFor(db), HANDLE)
    assert.equal(result.ok, false)
    assert.equal(result.reason, 'no_session')
    assert.equal(result.localInvalid, true)
  }

  {
    const { db } = createDb(
      liveRow({ access_token: 'stale', access_token_expires_at: Date.now() - 1_000 }),
    )
    const result = await withFetch(
      () => providerResponse({ error_code: 'invalid_grant' }, 400),
      () => getAccessTokenForSession(envFor(db), HANDLE),
    )
    assert.equal(result.ok, false)
    assert.equal(result.reason, 'no_session')
    assert.equal(result.localInvalid, undefined, 'a provider rejection is not local row evidence')
  }
})
