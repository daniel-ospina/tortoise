import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { buildSync } from 'esbuild'
import { JSDOM, VirtualConsole } from 'jsdom'

const page = readFileSync(new URL('../public/signup.html', import.meta.url), 'utf8')

async function submit({ consent, login = false, status = 200, data = { user: { id: 'u1' } }, conversions, search = '', bodies }) {
  const calls = []
  const requests = []
  const { window } = new JSDOM(page, {
    url: 'https://app.example/auth' + (login ? '?mode=login' : '') + search,
    runScripts: 'dangerously',
    virtualConsole: new VirtualConsole(),
  })
  try {
    if (conversions) window.dataLayer = conversions
    if (consent) window.consentState = () => consent
    window.posthog = {
      identify: id => calls.push(['identify', id]),
      capture: (event, props) => calls.push([event, { ...props }]),
    }
    window.fetch = async (path, init) => {
      requests.push(path)
      if (bodies) bodies.push(JSON.parse(init.body))
      return Response.json(data, { status })
    }
    window.document.getElementById('email').value = 'person@example.com'
    window.document.getElementById('password').value = 'example-password'
    await window.signUpWithEmail(new window.Event('submit'))
    assert.deepEqual(requests, [login ? '/auth/password' : '/auth/signup'])
    return calls
  } finally {
    window.close()
  }
}

test('email signup identifies the BFF user without identities only with consent', async () => {
  assert.deepEqual(await submit({ consent: 'granted' }), [['identify', 'u1']])
  for (const consent of ['denied', undefined]) assert.deepEqual(await submit({ consent }), [])
  assert.deepEqual(await submit({ consent: 'granted', data: { confirmationRequired: true } }), [])
  assert.deepEqual(await submit({ consent: 'granted', status: 400 }), [])
})

for (const error of ['session_unavailable', 'session_store_unavailable']) {
  test(`confirmed email signup with ${error} identifies once with consent`, async () => {
    const data = { error, accountCreated: true, confirmationRequired: false, user: { id: 'u1' } }
    assert.deepEqual(await submit({ consent: 'granted', status: 503, data }), [
      ['identify', 'u1'],
    ])
    assert.deepEqual(await submit({ consent: 'denied', status: 503, data }), [])
  })
}

test('503 without explicit creation and a valid user ID emits no signup events', async () => {
  const error = 'session_store_unavailable'
  for (const data of [
    { error }, { error, user: { id: 'u1' } },
    { error, accountCreated: 'true', user: { id: 'u1' } },
    { error, accountCreated: true, user: {} },
    { error, accountCreated: true, user: { id: '  ' } },
  ]) {
    const conversions = []
    assert.deepEqual(await submit({ consent: 'granted', status: 503, data, conversions }), [])
    assert.deepEqual(conversions, [])
  }
})

test('signup never queues advertising, including analytics-only and pending confirmation', async () => {
  for (const consent of [undefined, 'denied', 'granted']) {
    for (const data of [{ user: { id: 'u1', email: 'synthetic' } }, { confirmationRequired: true }]) {
      const conversions = []
      await submit({ consent, data, conversions })
      assert.deepEqual(conversions, [])
    }
  }
})

test('returning password login never tracks a signup', async () => {
  assert.deepEqual(await submit({ consent: 'granted', login: true }), [])
})

test('email signup carries bounded UTMs into the request', async () => {
  const bodies = []
  const calls = await submit({
    consent: 'granted', bodies,
    search: '?utm_source=x&utm_medium=cpc&utm_campaign=launch&utm_content=ad1&utm_term=memory&extra=drop',
  })
  assert.deepEqual(calls, [['identify', 'u1']])
  assert.deepEqual(bodies[0].utm, {
    utm_source: 'x', utm_medium: 'cpc', utm_campaign: 'launch',
    utm_content: 'ad1', utm_term: 'memory',
  })
  assert.equal(bodies[0].extra, undefined)
})

test('email signup drops unsafe UTMs and truncates overlong values', async () => {
  const bodies = []
  await submit({
    consent: 'granted', bodies,
    search: '?utm_source=' + 'a'.repeat(300) + '&utm_medium=bad%3Cscript%3E&utm_campaign=+ok_1+',
  })
  assert.deepEqual(bodies[0].utm, { utm_source: 'a'.repeat(256), utm_campaign: 'ok_1' })
})

test('OAuth start/landing helpers keep return-to and bound UTMs', () => {
  const { window } = new JSDOM(page, {
    url: 'https://app.example/auth?utm_source=x&utm_medium=cpc&utm_bad=1',
    runScripts: 'dangerously',
    virtualConsole: new VirtualConsole(),
  })
  try {
    assert.equal(window.oauthLandingPath('/'), '/welcome?oauth=1')
    assert.equal(window.oauthLandingPath('/?claim=1'),
      '/welcome?oauth=1&next=%2F%3Fclaim%3D1')
    assert.deepEqual(JSON.parse(JSON.stringify(window.readUtmParams())),
      { utm_source: 'x', utm_medium: 'cpc' })
  } finally {
    window.close()
  }
})

const bundle = buildSync({
  entryPoints: [fileURLToPath(new URL('../functions/auth/callback.ts', import.meta.url))],
  bundle: true, write: false, format: 'esm', platform: 'neutral',
})
const { onRequestGet } = await import('data:text/javascript;base64,' +
  Buffer.from(bundle.outputFiles[0].text).toString('base64'))

test('OAuth callback forwards bounded flow UTMs and drops malformed ones', async t => {
  let utm = JSON.stringify({
    utm_source: 'x', utm_campaign: 'launch', email: 'drop@example.com',
  })
  const calls = []
  const pending = []
  const db = {
    async exec() {},
    prepare() {
      return {
        bind() { return this },
        async first() {
          return { flow_id: 'flow', verifier: 'verifier', kind: 'signin',
            user_id: 'u1', utm, expires_at: Date.now() + 5000, next: '/welcome?oauth=1' }
        },
        async run() { return { meta: { changes: 1 } } },
      }
    },
  }
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url.startsWith('https://auth.example/')) {
      return Response.json({ access_token: 'access', refresh_token: 'refresh', user: { id: 'u1' } })
    }
    calls.push([url, options])
    return new Response(null, { status: 204 })
  })
  const result = await onRequestGet({
    request: new Request('https://app.example/auth/callback?code=code', {
      headers: { Cookie: '__Host-authflow=flow' },
    }),
    env: {
      SESSIONS: db, API_ORIGIN: 'https://api.example',
      SUPABASE_URL: 'https://auth.example', SUPABASE_ANON_KEY: 'anon',
    },
    waitUntil: promise => pending.push(promise),
  })
  assert.equal(result.status, 302)
  assert.equal(result.headers.get('Location'), '/welcome?oauth=1')
  await Promise.all(pending)
  assert.equal(calls.length, 1)
  assert.deepEqual(calls[0][1].headers, {
    Authorization: 'Bearer access', 'Content-Type': 'application/json',
  })
  assert.deepEqual(JSON.parse(calls[0][1].body), {
    utm: { utm_source: 'x', utm_campaign: 'launch' },
  })

  utm = '{not-json'
  const pending2 = []
  await onRequestGet({
    request: new Request('https://app.example/auth/callback?code=code', {
      headers: { Cookie: '__Host-authflow=flow' },
    }),
    env: {
      SESSIONS: db, API_ORIGIN: 'https://api.example',
      SUPABASE_URL: 'https://auth.example', SUPABASE_ANON_KEY: 'anon',
    },
    waitUntil: promise => pending2.push(promise),
  })
  await Promise.all(pending2)
  assert.equal(calls[1][1].method, 'POST')
  assert.deepEqual(calls[1][1].headers, { Authorization: 'Bearer access' })
  assert.equal(calls[1][1].redirect, 'error')
  assert.ok(calls[1][1].signal instanceof AbortSignal)
})

const startBundle = buildSync({
  entryPoints: [fileURLToPath(new URL('../functions/auth/start.ts', import.meta.url))],
  bundle: true, write: false, format: 'esm', platform: 'neutral',
})
const start = await import('data:text/javascript;base64,' +
  Buffer.from(startBundle.outputFiles[0].text).toString('base64'))

test('auth/start persists only the bounded UTM allowlist in auth_flows', async () => {
  const inserts = []
  const db = {
    async exec() {},
    prepare(sql) {
      return {
        bind(...args) { this.args = args; this.sql = sql; return this },
        async run() {
          if (this.sql.startsWith('INSERT INTO auth_flows')) inserts.push(this.args)
          return { meta: { changes: 1 } }
        },
        async all() { return { results: [] } },
      }
    },
  }
  const res = await start.onRequestGet({
    request: new Request('https://app.example/auth/start?provider=github&next=%2F&utm_source=x&utm_medium=cpc&utm_campaign=bad%3Cscript%3E&utm_content=' + 'a'.repeat(300)),
    env: { SESSIONS: db, SUPABASE_URL: 'https://auth.example' },
  })
  assert.equal(res.status, 302)
  assert.equal(inserts.length, 1)
  assert.deepEqual(JSON.parse(inserts[0][7]), {
    utm_source: 'x', utm_medium: 'cpc', utm_content: 'a'.repeat(256),
  })
})

test('OAuth callback retries transient telemetry refusals and logs final failure without token', async t => {
  let kind = 'signin'
  let failStore = false
  const calls = []
  const pending = []
  const warnings = []
  const db = {
    async exec() {},
    prepare(sql) {
      return {
        bind() { return this },
        async first() {
          return { flow_id: 'flow', verifier: 'verifier', kind, user_id: 'u1', expires_at: Date.now() + 5000 }
        },
        async run() {
          if (sql.startsWith('INSERT INTO sessions') && failStore) throw Error('unavailable')
          return { meta: { changes: 1 } }
        },
      }
    },
  }
  t.mock.method(console, 'warn', (...args) => warnings.push(args.join(' ')))
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url.startsWith('https://auth.example/')) {
      return Response.json({ access_token: 'access', refresh_token: 'refresh', user: { id: 'u1' } })
    }
    calls.push([url, options])
    throw Error('analytics offline')
  })
  const callback = () => onRequestGet({
    request: new Request('https://app.example/auth/callback?code=code', {
      headers: { Cookie: '__Host-authflow=flow' },
    }),
    env: {
      SESSIONS: db, API_ORIGIN: 'https://api.example',
      SUPABASE_URL: 'https://auth.example', SUPABASE_ANON_KEY: 'anon',
    },
    waitUntil: promise => pending.push(promise),
  })
  const result = await callback()
  assert.equal(result.headers.get('Location'), '/welcome')
  assert.match(result.headers.get('Set-Cookie'), /__Host-session=/)
  assert.equal(pending.length, 1)
  await Promise.all(pending)
  assert.equal(calls.length, 3)
  assert.equal(calls[0][0], 'https://api.example/v1/onboarding/oauth-signup')
  assert.equal(calls[0][1].method, 'POST')
  assert.deepEqual(calls[0][1].headers, { Authorization: 'Bearer access' })
  assert.equal(calls[0][1].redirect, 'error')
  assert.ok(calls[0][1].signal instanceof AbortSignal)
  assert.equal(warnings.length, 1)
  const warning = JSON.parse(warnings[0])
  assert.equal(warning.event, 'oauth_signup_telemetry')
  assert.equal(warning.outcome, 'failed')
  assert.equal(warning.reason, 'Error')
  assert.equal(warning.status, null)
  assert.equal(warning.attempts, 3)
  assert.equal(warning.has_utm, false)
  assert.ok(!warnings[0].includes('access'), 'bearer token must not be logged')
  kind = 'link'
  assert.equal((await callback()).status, 302)
  kind = 'signin'
  failStore = true
  assert.equal((await callback()).status, 503)
  assert.equal(calls.length, 3)
})

for (const [status, retryAfter, delay] of [
  [504, '1', 100],
  [503, '1', 1000],
  [503, undefined, 100],
  [503, 'invalid', 100],
  [503, '120', 2000],
  [503, '0.01', 100],
  [503, '-1', 100],
  [503, '0', 100],
  [503, ' ', 100],
]) {
  test(`OAuth callback retries ${status} with Retry-After ${retryAfter} after ${delay}ms`, async t => {
    const waits = []
    const timer = globalThis.setTimeout
    t.mock.method(globalThis, 'setTimeout', (fn, ms, ...args) => {
      if (ms === 4000) return timer(fn, ms, ...args)
      waits.push(ms)
      return timer(fn, 0, ...args)
    })
    await retryUntilSuccess(t, status, retryAfter)
    assert.deepEqual(waits, [delay])
  })
}

async function retryUntilSuccess(t, status, retryAfter) {
  const calls = []
  const pending = []
  const warnings = []
  const db = {
    async exec() {},
    prepare() {
      return {
        bind() { return this },
        async first() {
          return { flow_id: 'flow', verifier: 'verifier', kind: 'signin',
            user_id: 'u1', expires_at: Date.now() + 5000 }
        },
        async run() { return { meta: { changes: 1 } } },
      }
    },
  }
  t.mock.method(console, 'warn', (...args) => warnings.push(args.join(' ')))
  t.mock.method(globalThis, 'fetch', async (url) => {
    if (url.startsWith('https://auth.example/')) {
      return Response.json({ access_token: 'access', refresh_token: 'refresh', user: { id: 'u1' } })
    }
    calls.push(url)
    const responseStatus = status
    status = 204
    const headers = retryAfter == null ? {} : { 'Retry-After': retryAfter }
    return new Response(null, { status: responseStatus, headers })
  })
  await onRequestGet({
    request: new Request('https://app.example/auth/callback?code=code', {
      headers: { Cookie: '__Host-authflow=flow' },
    }),
    env: {
      SESSIONS: db, API_ORIGIN: 'https://api.example',
      SUPABASE_URL: 'https://auth.example', SUPABASE_ANON_KEY: 'anon',
    },
    waitUntil: promise => pending.push(promise),
  })
  await Promise.all(pending)
  assert.deepEqual(calls, [
    'https://api.example/v1/onboarding/oauth-signup',
    'https://api.example/v1/onboarding/oauth-signup',
  ])
  assert.deepEqual(warnings, [])
}

test('OAuth callback logs a non-retryable status without retrying', async t => {
  const calls = []
  const pending = []
  const warnings = []
  const db = {
    async exec() {},
    prepare() {
      return {
        bind() { return this },
        async first() {
          return { flow_id: 'flow', verifier: 'verifier', kind: 'signin',
            user_id: 'u1', expires_at: Date.now() + 5000 }
        },
        async run() { return { meta: { changes: 1 } } },
      }
    },
  }
  t.mock.method(console, 'warn', (...args) => warnings.push(args.join(' ')))
  t.mock.method(globalThis, 'fetch', async (url) => {
    if (url.startsWith('https://auth.example/')) {
      return Response.json({ access_token: 'access', refresh_token: 'refresh', user: { id: 'u1' } })
    }
    calls.push(url)
    return new Response(null, { status: 401 })
  })
  await onRequestGet({
    request: new Request('https://app.example/auth/callback?code=code', {
      headers: { Cookie: '__Host-authflow=flow' },
    }),
    env: {
      SESSIONS: db, API_ORIGIN: 'https://api.example',
      SUPABASE_URL: 'https://auth.example', SUPABASE_ANON_KEY: 'anon',
    },
    waitUntil: promise => pending.push(promise),
  })
  await Promise.all(pending)
  assert.equal(calls.length, 1)
  assert.equal(warnings.length, 1)
  const warning = JSON.parse(warnings[0])
  assert.equal(warning.reason, 'http_status')
  assert.equal(warning.status, 401)
  assert.equal(warning.attempts, 1)
})
