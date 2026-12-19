// sessionReadOrder.test.js — #16270
//
// A read-only `/api/session` check that finds a locally absent, revoked or
// expired row must reject the request WITHOUT deleting the browser cookie. A
// delayed response about an old account must not erase a newer sign-in. A
// provider-rejected refresh positively revokes the D1 row and is therefore the
// same read-only rejection; only a revocation we could not persist falls back to
// the existing cookie-clearing safety net. Explicit logout still clears it.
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
  const initialRows = Array.isArray(initialRow)
    ? initialRow
    : initialRow
      ? [initialRow]
      : []
  const rows = new Map(initialRows.map((r) => [r.handle, { ...r }]))
  let primary = initialRows.length ? rows.get(initialRows[0].handle) : null

  const state = {
    rows,
    revokeAttempts: 0,
    deadRevokeAttempts: 0,
    beforeTokenLookup: null,
    get row() {
      return primary
    },
    set row(value) {
      if (value === null) {
        if (primary) rows.delete(primary.handle)
        primary = null
      } else {
        rows.set(value.handle, value)
        primary = value
      }
    },
  }

  const db = {
    async exec() {
      if (opts.failExec) throw new Error('D1 exec unavailable')
    },
    prepare(sql) {
      return {
        bind: (...args) => ({
          async first() {
            const liveRow = (handle) => {
              const row = rows.get(handle)
              return row && row.handle === handle && row.revoked === 0 ? row : null
            }
            if (/^SELECT handle,user_id,refresh_token,revoked,created_at,expires_at\b/.test(sql)) {
              if (opts.failFirstLookup) throw new Error('D1 first lookup unavailable')
              const row = liveRow(args[0])
              return row ? { ...row } : null
            }
            if (/^SELECT handle, refresh_token, access_token, access_token_expires_at, expires_at\b/.test(sql)) {
              if (state.beforeTokenLookup) {
                const hook = state.beforeTokenLookup
                state.beforeTokenLookup = null
                hook(state)
              }
              if (opts.failSecondLookup) throw new Error('D1 second lookup unavailable')
              const row = liveRow(args[0])
              return row ? { ...row } : null
            }
            if (/^SELECT access_token, access_token_expires_at, refresh_token\b/.test(sql)) {
              if (opts.failDeadReRead) throw new Error('D1 dead-session re-read failed')
              const row = liveRow(args[0])
              return row
                ? {
                    access_token: row.access_token,
                    access_token_expires_at: row.access_token_expires_at,
                    refresh_token: row.refresh_token,
                  }
                : null
            }
            if (/^SELECT access_token, access_token_expires_at\b/.test(sql)) {
              const row = liveRow(args[0])
              return row
                ? {
                    access_token: row.access_token,
                    access_token_expires_at: row.access_token_expires_at,
                  }
                : null
            }
            throw new Error(`unexpected SELECT: ${sql}`)
          },
          async run() {
            const normalized = sql.replace(/\s+/g, ' ')
            if (/^UPDATE sessions SET revoked = 1 WHERE handle = \?1 AND revoked = 0$/.test(sql)) {
              state.revokeAttempts += 1
              if (opts.failRevoke) throw new Error('D1 revoke write failed')
              if (opts.revokeNoChange) return { meta: { changes: 0 } }
              const row = rows.get(args[0])
              if (row && row.handle === args[0] && row.revoked === 0) {
                row.revoked = 1
                return { meta: { changes: 1 } }
              }
              return { meta: { changes: 0 } }
            }
            if (
              /^UPDATE sessions SET revoked = 1, access_token = NULL, access_token_expires_at = NULL WHERE handle = \?1 AND revoked = 0 AND refresh_token = \?2$/.test(
                normalized,
              )
            ) {
              state.deadRevokeAttempts += 1
              if (opts.failDeadRevoke) throw new Error('D1 dead-session revoke write failed')
              const row = rows.get(args[0])
              if (
                row &&
                row.handle === args[0] &&
                row.revoked === 0 &&
                row.refresh_token === args[1]
              ) {
                row.revoked = 1
                row.access_token = null
                row.access_token_expires_at = null
                return { meta: { changes: 1 } }
              }
              return { meta: { changes: 0 } }
            }
            if (
              /^UPDATE sessions SET refresh_token = \?2, access_token = \?3, access_token_expires_at = \?4 WHERE handle = \?1 AND revoked = 0 AND refresh_token = \?5$/.test(
                normalized,
              )
            ) {
              if (opts.failRefreshWrite) throw new Error('D1 refresh write failed')
              const row = rows.get(args[0])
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

async function callSessionGet(db, path = '/api/session', handle = HANDLE) {
  const { onRequestGet } = await sessionApi()
  const res = await onRequestGet({
    request: new Request(`${APP}${path}`, {
      headers: { Cookie: `__Host-session=${handle}` },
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

test('a late provider-rejected GET preserves a replacement sign-in', async () => {
  const oldHandle = 'handle-old-16270'
  const newHandle = 'handle-new-16270'
  const now = Date.now()
  const { db, state } = createDb([
    liveRow({
      handle: oldHandle,
      user_id: 'user-old',
      refresh_token: 'old-refresh',
      access_token: 'old-stale',
      access_token_expires_at: now - 1_000,
    }),
    liveRow({
      handle: newHandle,
      user_id: 'user-new',
      refresh_token: 'new-refresh',
      access_token: 'new-access',
      access_token_expires_at: now + 3_600_000,
    }),
  ])

  // The replacement sign-in is the browser's current cookie. A late response
  // for the old check must carry zero Set-Cookie so it cannot erase it.
  let browserCookie = newHandle
  const responder = (url) => {
    if (url.includes('/auth/v1/token')) {
      return providerResponse({ error_code: 'invalid_grant' }, 400)
    }
    if (url.includes('/auth/v1/user')) {
      return providerResponse(
        {
          id: 'user-new',
          email: 'new@example.test',
          user_metadata: { display_name: 'New User' },
        },
        200,
      )
    }
    throw new Error(`unexpected provider call: ${url}`)
  }

  const late = await withFetch(responder, () =>
    callSessionGet(db, '/api/session', oldHandle),
  )
  assert.equal(late.status, 401)
  assert.deepEqual(late.body, { error: 'not_signed_in' })
  assert.equal(late.setCookie, null, 'the late provider-rejected 401 must emit zero Set-Cookie')
  assert.match(late.cacheControl, /no-store/)
  assert.equal(state.rows.get(oldHandle).revoked, 1, 'the old row must be revoked')
  assert.equal(state.rows.get(newHandle).revoked, 0, 'the replacement row must stay live')

  // Deliver the late response (no Set-Cookie leaves the cookie untouched).
  if (late.setCookie) browserCookie = 'unexpected-cookie-write'
  assert.equal(browserCookie, newHandle)

  const next = await withFetch(responder, () =>
    callSessionGet(db, '/api/session', browserCookie),
  )
  assert.equal(next.status, 200, 'the next read must still see the replacement session')
  assert.equal(next.body.user.id, 'user-new')
  assert.equal(next.setCookie, null)
})

test('a provider-rejected refresh revokes D1 so a later provider outage returns 401', async () => {
  const { db, state } = createDb(
    liveRow({ access_token: 'stale', access_token_expires_at: Date.now() - 1_000 }),
  )
  const rejected = await withFetch(
    () => providerResponse({ error_code: 'invalid_grant' }, 400),
    () => callSessionGet(db),
  )
  assert.equal(rejected.status, 401)
  assert.deepEqual(rejected.body, { error: 'not_signed_in' })
  assert.equal(rejected.setCookie, null, 'the revoke is positive local invalidity: no cookie write')
  assert.equal(state.rows.get(HANDLE).revoked, 1)
  assert.equal(state.rows.get(HANDLE).access_token, null)
  assert.equal(state.rows.get(HANDLE).access_token_expires_at, null)

  // A later provider outage must not resurrect the former user via a cached
  // or still-refreshable row: the revoked row is rejected locally first.
  const outage = await withFetch(
    () => {
      throw new Error('provider outage after rejected refresh')
    },
    () => callSessionGet(db),
  )
  assert.equal(outage.status, 401)
  assert.deepEqual(outage.body, { error: 'not_signed_in' })
  assert.equal(outage.setCookie, null)
  assert.equal(state.rows.get(HANDLE).revoked, 1)
})

test('a concurrent refresh rotation wins over a stale invalid_grant', async () => {
  // The winning rotation replaces the refresh token and caches a fresh access
  // token before our stale invalid_grant arrives. The CAS must miss and re-read
  // the winner rather than revoke or fail the live session.
  {
    const { db, state } = createDb(
      liveRow({
        refresh_token: 'r-old',
        access_token: 'stale',
        access_token_expires_at: Date.now() - 1_000,
      }),
    )
    const res = await withFetch(
      (url) => {
        if (url.includes('/auth/v1/token')) {
          state.row.refresh_token = 'r-winner'
          state.row.access_token = 'winner-token'
          state.row.access_token_expires_at = Date.now() + 3_600_000
          return providerResponse({ error_code: 'invalid_grant' }, 400)
        }
        return providerResponse({ id: 'user-1', email: 'u@example.test' }, 200)
      },
      () => callSessionGet(db),
    )
    assert.equal(res.status, 200)
    assert.equal(res.body.user.id, 'user-1')
    assert.equal(
      res.body.user.email,
      'u@example.test',
      'the winner token must be served (profile fetch reached), not degraded unavailable',
    )
    assert.equal(res.setCookie, null)
    assert.equal(state.deadRevokeAttempts, 1, 'the CAS revocation must have been attempted')
    assert.equal(state.row.revoked, 0, 'a winning rotation must stay live')
    assert.equal(state.row.refresh_token, 'r-winner')
  }

  // A winner that has rotated the refresh token but has not cached an access
  // token yet must yield a retryable result, never a sign-out.
  {
    const { db, state } = createDb(
      liveRow({
        refresh_token: 'r-old',
        access_token: 'stale',
        access_token_expires_at: Date.now() - 1_000,
      }),
    )
    const res = await withFetch(
      (url) => {
        if (url.includes('/auth/v1/token')) {
          state.row.refresh_token = 'r-winner'
          state.row.access_token = null
          state.row.access_token_expires_at = null
          return providerResponse({ error_code: 'invalid_grant' }, 400)
        }
        throw new Error('profile must not be fetched without a usable token')
      },
      () => callSessionGet(db),
    )
    assert.equal(res.status, 200, 'unavailable keeps the degraded 200, not a sign-out')
    assert.deepEqual(res.body.user, { id: 'user-1' })
    assert.equal(res.setCookie, null)
    assert.equal(state.row.revoked, 0)
    assert.equal(state.row.refresh_token, 'r-winner')
  }
})

test('a D1 CAS revocation failure preserves the clearCookie fallback', async () => {
  const { db, state } = createDb(
    liveRow({ access_token: 'stale', access_token_expires_at: Date.now() - 1_000 }),
    { failDeadRevoke: true },
  )
  const res = await withFetch(
    () => providerResponse({ error_code: 'invalid_grant' }, 400),
    () => callSessionGet(db),
  )
  assert.equal(res.status, 401)
  assert.deepEqual(res.body, { error: 'not_signed_in' })
  assert.match(res.setCookie ?? '', /__Host-session=/, 'the fallback must still expire the cookie')
  assert.match(res.setCookie ?? '', /Max-Age=0/)
  assert.match(res.cacheControl, /no-store/)
  assert.equal(state.deadRevokeAttempts, 1)
  assert.equal(state.row.revoked, 0, 'the row was not revoked, so localInvalid must stay unset')
})

test('store and provider faults keep their stage outcomes', async () => {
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

test('the real token helper keeps reason no_session and marks positive local invalidity', async () => {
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
    const { db, state } = createDb(
      liveRow({ access_token: 'stale', access_token_expires_at: Date.now() - 1_000 }),
    )
    const result = await withFetch(
      () => providerResponse({ error_code: 'invalid_grant' }, 400),
      () => getAccessTokenForSession(envFor(db), HANDLE),
    )
    assert.equal(result.ok, false)
    assert.equal(result.reason, 'no_session')
    assert.equal(result.localInvalid, true, 'a persisted provider-rejection revoke is local evidence')
    assert.equal(state.row.revoked, 1)
  }

  {
    const { db, state } = createDb(
      liveRow({ access_token: 'stale', access_token_expires_at: Date.now() - 1_000 }),
      { failDeadRevoke: true },
    )
    const result = await withFetch(
      () => providerResponse({ error_code: 'invalid_grant' }, 400),
      () => getAccessTokenForSession(envFor(db), HANDLE),
    )
    assert.equal(result.ok, false)
    assert.equal(result.reason, 'no_session')
    assert.equal(
      result.localInvalid,
      undefined,
      'an unpersisted provider rejection keeps the clearCookie safety net',
    )
    assert.equal(state.row.revoked, 0)
  }
})
