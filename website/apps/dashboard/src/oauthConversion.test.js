import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { buildSync } from 'esbuild'

const bundle = buildSync({
  entryPoints: [fileURLToPath(new URL('../functions/welcome.ts', import.meta.url))],
  bundle: true, write: false, format: 'esm', platform: 'neutral',
})
const { onRequestGet } = await import('data:text/javascript;base64,' +
  Buffer.from(bundle.outputFiles[0].text).toString('base64'))

const sessionRow = { handle: 'h', user_id: 'u1', refresh_token: 'r', revoked: 0,
  created_at: Date.now(), expires_at: Date.now() + 60_000 }

function env(assetBody = '<html><body>reset</body></html>') {
  const db = {
    async exec() {},
    prepare() {
      return {
        bind() { return this },
        async first() { return sessionRow },
        async run() { return { meta: { changes: 1 } } },
      }
    },
  }
  return {
    SESSIONS: db,
    APP_ORIGIN: 'https://app.example',
    ASSETS: { async fetch() { return new Response(assetBody, { status: 200 }) } },
  }
}

function callWelcome(url, environment = env()) {
  return onRequestGet({
    request: new Request(url, { headers: { Cookie: '__Host-session=h' } }),
    env: environment,
  })
}

test('OAuth returns directly to the validated destination without a tracking page', async () => {
  for (const next of ['', '/team?session_id=abc', '/?claim=1']) {
    const res = await callWelcome('https://app.example/welcome?oauth=1&next=' + encodeURIComponent(next))
    assert.equal(res.status, 302)
    assert.equal(res.headers.get('Location'), 'https://app.example' + next)
    assert.equal(await res.text(), '')
  }
})

test('welcome oauth landing rejects an unsafe next and falls back to the app root', async () => {
  const res = await callWelcome('https://app.example/welcome?oauth=1&next=%2F%2Fevil.example')
  assert.equal(res.status, 302)
  assert.equal(res.headers.get('Location'), 'https://app.example')
})

test('plain welcome still redirects signed-in visitors to the app', async () => {
  const res = await callWelcome('https://app.example/welcome')
  assert.equal(res.status, 302)
  assert.equal(res.headers.get('Location'), 'https://app.example')
})

test('reset welcome still serves the reset asset', async () => {
  const res = await callWelcome('https://app.example/welcome?reset=1',
    env('<html><body>reset-panel</body></html>'))
  assert.equal(res.status, 200)
  assert.match(await res.text(), /reset-panel/)
  assert.match(res.headers.get('Content-Security-Policy'), /default-src 'self'/)
})
