import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { buildSync } from 'esbuild'
import { JSDOM, VirtualConsole } from 'jsdom'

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

async function runPage(html, { url, json, consent = 'denied', twq = null }) {
  const requests = []
  const dataLayer = []
  const virtualConsole = new VirtualConsole()
  virtualConsole.on('jsdomError', () => {})
  const dom = new JSDOM(html, {
    url,
    runScripts: 'dangerously',
    virtualConsole,
    beforeParse(window) {
      window.consentState = () => consent
      if (twq) window.twq = twq
      window.dataLayer = dataLayer
      window.fetch = async (path, init) => {
        requests.push({ path, init })
        return { ok: true, status: 200, json: async () => json }
      }
    },
  })
  await new Promise(resolve => setTimeout(resolve, 40))
  return { window: dom.window, requests, dataLayer }
}

test('welcome oauth landing renders server-validated target and conversion script', async () => {
  const res = await callWelcome(
    'https://app.example/welcome?oauth=1&next=%2Fteam%3Fsession_id%3Dabc')
  assert.equal(res.status, 200)
  assert.match(res.headers.get('Content-Security-Policy'), /default-src 'self'/)
  assert.equal(res.headers.get('Cache-Control'), 'no-store')
  const html = await res.text()
  // Consent-gated GTM loader must be present; the endpoint and x_signup
  // behavior are asserted in the JSDOM tests below rather than by pinning
  // the inline script's source text.
  assert.ok(html.includes('consent.js'))
  const targetMatch = html.match(/var target = ("(?:[^"\\]|\\.)*");/)
  assert.ok(targetMatch, 'target literal missing from landing page')
  assert.equal(JSON.parse(targetMatch[1]),
    'https://app.example/team?session_id=abc')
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

test('rendered oauth landing consumes marker once and pushes x_signup', async () => {
  const res = await callWelcome('https://app.example/welcome?oauth=1')
  const html = await res.text()
  const page = await runPage(html, {
    url: 'https://app.example/welcome?oauth=1',
    json: { fired: true, conversion_id: 'u1', email: 'person@example.com' },
  })
  try {
    assert.deepEqual(page.requests.map(r => r.path), [
      '/api/v1/onboarding/x-conversion',
      '/api/v1/onboarding/oauth-signup',
    ])
    for (const request of page.requests) {
      assert.equal(request.init.method, 'POST')
      assert.equal(request.init.credentials, 'same-origin')
      assert.equal(request.init.headers['Content-Type'], 'application/json')
    }
    const pushed = JSON.parse(JSON.stringify(
      page.dataLayer.filter(e => e.event === 'x_signup')))
    assert.deepEqual(pushed, [{
      event: 'x_signup', email: 'person@example.com', conversion_id: 'u1',
    }])
  } finally {
    page.window.close()
  }
})

test('rendered oauth landing pushes nothing for a returning login', async () => {
  const res = await callWelcome('https://app.example/welcome?oauth=1')
  const page = await runPage(await res.text(), {
    url: 'https://app.example/welcome?oauth=1', json: { fired: false },
  })
  try {
    assert.deepEqual(page.requests.map(r => r.path), [
      '/api/v1/onboarding/x-conversion',
      '/api/v1/onboarding/oauth-signup',
    ])
    assert.equal(page.dataLayer.filter(e => e.event === 'x_signup').length, 0)
  } finally {
    page.window.close()
  }
})

test('consented oauth landing waits for the X pixel before navigating', async () => {
  const res = await callWelcome('https://app.example/welcome?oauth=1')
  const navigations = []
  const virtualConsole = new VirtualConsole()
  virtualConsole.on('jsdomError', (e) => {
    if (/navigation/i.test(String(e && e.message))) navigations.push(e)
  })
  const dataLayer = []
  const dom = new JSDOM(await res.text(), {
    url: 'https://app.example/welcome?oauth=1',
    runScripts: 'dangerously',
    virtualConsole,
    beforeParse(window) {
      window.consentState = () => 'granted'
      window.dataLayer = dataLayer
      window.fetch = async () => ({
        ok: true, status: 200,
        json: async () => ({ fired: true, conversion_id: 'u1', email: 'p@example.com' }),
      })
    },
  })
  try {
    await new Promise(resolve => setTimeout(resolve, 60))
    assert.equal(dataLayer.filter(e => e.event === 'x_signup').length, 1)
    // The X pixel script (uwt.js) has not loaded yet: the page must stay put,
    // including past the 2s conversion-fetch guard (the pixel wait owns its
    // own 2.5s window).
    await new Promise(resolve => setTimeout(resolve, 2040))
    assert.equal(navigations.length, 0)
    dom.window.twq = { exe() {} }
    await new Promise(resolve => setTimeout(resolve, 250))
    assert.equal(navigations.length, 1)
  } finally {
    dom.window.close()
  }
})

test('rendered oauth landing logs a non-PII claim-backstop failure', async () => {
  const res = await callWelcome('https://app.example/welcome?oauth=1')
  const warnings = []
  const requests = []
  const virtualConsole = new VirtualConsole()
  virtualConsole.on('jsdomError', () => {})
  virtualConsole.on('warn', (...args) => warnings.push(args.join(' ')))
  const dom = new JSDOM(await res.text(), {
    url: 'https://app.example/welcome?oauth=1',
    runScripts: 'dangerously',
    virtualConsole,
    beforeParse(window) {
      window.consentState = () => 'denied'
      window.fetch = async (path) => {
        requests.push(path)
        if (path === '/api/v1/onboarding/oauth-signup') {
          return { ok: false, status: 503, json: async () => ({}) }
        }
        return { ok: true, status: 200, json: async () => ({ fired: false }) }
      }
    },
  })
  try {
    await new Promise(resolve => setTimeout(resolve, 40))
    assert.deepEqual(requests, [
      '/api/v1/onboarding/x-conversion',
      '/api/v1/onboarding/oauth-signup',
    ])
    assert.equal(warnings.length, 1)
    const warning = JSON.parse(warnings[0])
    assert.equal(warning.event, 'oauth_signup_telemetry')
    assert.equal(warning.outcome, 'landing_claim_failed')
    assert.equal(warning.status, 503)
    assert.deepEqual(Object.keys(warning).sort(), ['event', 'outcome', 'reason', 'status'])
  } finally {
    dom.window.close()
  }
})
