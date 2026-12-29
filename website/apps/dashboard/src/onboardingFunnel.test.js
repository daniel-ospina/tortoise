import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { buildSync } from 'esbuild'
import { JSDOM, VirtualConsole } from 'jsdom'

const page = readFileSync(new URL('../public/signup.html', import.meta.url), 'utf8')

async function submit({ consent, login = false, status = 200, data = { user: { id: 'u1' } }, conversions }) {
  const calls = []
  const requests = []
  const { window } = new JSDOM(page, {
    url: 'https://app.example/auth' + (login ? '?mode=login' : ''),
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
    window.fetch = async path => {
      requests.push(path)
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
  assert.deepEqual(await submit({ consent: 'granted' }), [
    ['identify', 'u1'], ['user_signed_up', { provider: 'email' }],
  ])
  for (const consent of ['denied', undefined]) assert.deepEqual(await submit({ consent }), [])
  assert.deepEqual(await submit({ consent: 'granted', data: { confirmationRequired: true } }), [])
  assert.deepEqual(await submit({ consent: 'granted', status: 400 }), [])
})

for (const error of ['session_unavailable', 'session_store_unavailable']) {
  test(`confirmed email signup with ${error} tracks once with consent`, async () => {
    const data = { error, accountCreated: true, confirmationRequired: false, user: { id: 'u1' } }
    assert.deepEqual(await submit({ consent: 'granted', status: 503, data }), [
      ['identify', 'u1'], ['user_signed_up', { provider: 'email' }],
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

test('returning password login never tracks a signup', async () => {
  assert.deepEqual(await submit({ consent: 'granted', login: true }), [])
})

const bundle = buildSync({
  entryPoints: [fileURLToPath(new URL('../functions/auth/callback.ts', import.meta.url))],
  bundle: true, write: false, format: 'esm', platform: 'neutral',
})
const { onRequestGet } = await import('data:text/javascript;base64,' +
  Buffer.from(bundle.outputFiles[0].text).toString('base64'))

test('OAuth callback delegates after session mint and isolates telemetry failure', async t => {
  let kind = 'signin'
  let failStore = false
  const calls = []
  const pending = []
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
  assert.deepEqual(calls, [['https://api.example/v1/onboarding/oauth-signup', {
    method: 'POST', headers: { Authorization: 'Bearer access' }, redirect: 'error',
  }]])
  kind = 'link'
  assert.equal((await callback()).status, 302)
  kind = 'signin'
  failStore = true
  assert.equal((await callback()).status, 503)
  assert.equal(calls.length, 1)
})
