import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { setTimeout as delay } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const script = readFileSync(new URL('../../../consent.js', import.meta.url), 'utf8')
const key = 'tortoise_consent'
const sdk = readFileSync(new URL('../node_modules/posthog-js/dist/array.js', import.meta.url), 'utf8')

function open(t, { saved, url = 'https://example.org/tortoise', blocked = false } = {}) {
  const { window } = new JSDOM('<script></script><footer></footer>', { url, runScripts: 'outside-only' })
  t.after(() => window.close())
  window.fetch = globalThis.fetch
  const { document } = window
  if (saved) window.localStorage.setItem(key, saved)
  if (blocked) Object.defineProperty(window, 'localStorage', { get() { throw Error('blocked') } })
  const decisions = []
  window.addEventListener('tortoise:consent', e => {
    decisions.push([e.detail.state, window.posthog?.at?.(-1)?.[0]])
  })
  window.eval(script)
  document.dispatchEvent(new window.Event('DOMContentLoaded'))
  const button = label => [...document.querySelectorAll('button')].find(b => b.textContent === label)
  const scripts = () => [...document.scripts].filter(s => s.src).map(s => s.src)
  return { window, document, decisions, scripts, button }
}

test('no optional loader until a grant, even on a saved refusal or invalid value', t => {
  for (const saved of [undefined, 'denied', 'unexpected']) {
    const page = open(t, { saved })
    assert.deepEqual(page.scripts(), [])
    if (saved !== 'denied') page.button('Decline').click()
    assert.equal(page.window.consentState(), 'denied')
    assert.deepEqual(page.scripts(), [])
    assert.equal(page.window.posthog, undefined)
    page.button('Privacy choices').click()
    page.button('Allow analytics').click()
    assert.equal(page.window.localStorage.getItem(key), 'granted')
    assert.deepEqual(page.scripts(), ['https://us-assets.i.posthog.com/static/array.js'])
    assert.deepEqual(page.decisions.at(-1), ['granted', 'opt_in_capturing'])
  }
})

test('a returning visitor can withdraw pending analytics and re-enable only once', t => {
  const page = open(t, { saved: 'granted' })
  const { window, button, decisions, scripts } = page
  assert.deepEqual(decisions, [['granted', 'opt_in_capturing']])
  assert.equal(scripts().length, 1)
  const config = window.posthog._i[0][1]
  assert.equal(config.disable_session_recording, true)
  assert.equal(config.cross_subdomain_cookie, false)
  assert.equal(config.opt_out_capturing_persistence_type, 'localStorage')
  assert.equal(config.cookieless_mode, undefined)
  window.posthog.capture('pending')
  button('Privacy choices').click()
  button('Withdraw').click()
  assert.equal(window.localStorage.getItem(key), 'denied')
  assert.equal(window.consentState(), 'denied')
  assert.equal(config.before_send({ event: 'after' }), null)
  assert.deepEqual(Array.from(window.posthog, entry => entry[0]), ['opt_out_capturing'])
  assert.deepEqual(decisions.at(-1), ['denied', 'opt_out_capturing'])
  button('Privacy choices').click()
  button('Allow analytics').click()
  assert.equal(scripts().length, 1)
  assert.equal(window.dataLayer, undefined)
})

test('blocked sign-up storage starts undecided and refusal stays in memory', t => {
  const app = open(t, { url: 'https://app.example.org/auth', blocked: true })
  assert.equal(app.window.consentState(), null)
  assert.deepEqual(app.scripts(), [])
  app.button('Decline').click()
  assert.equal(app.window.consentState(), 'denied')
  assert.deepEqual(app.scripts(), [])
})

for (const flush of ['timer', 'navigation', 'regrant']) {
  test(`withdrawal drops loaded SDK batches and retries across ${flush}`, async t => {
    const { window, button } = open(t, { saved: 'granted' })
    const requests = []
    let responseStatus = 200
    const isEvent = url => /\/(?:i\/v0\/)?e\/?$/.test(new URL(url).pathname)
    window.fetch = async (url, options) => {
      options?.signal?.throwIfAborted()
      if (isEvent(url)) {
        requests.push(options?.signal)
        return new Response('{}', { status: responseStatus })
      }
      return new Response('{}')
    }
    window.navigator.sendBeacon = url => {
      if (isEvent(url)) requests.push(undefined)
      return true
    }
    const config = window.posthog._i[0][1]
    config.request_queue_config = { flush_interval_ms: 250 }
    config.capture_pageview = false
    window.eval(sdk)
    assert.equal(Array.isArray(window.posthog), false)
    await delay(30)
    const initialRequests = requests.length
    responseStatus = 503
    assert.ok(window.posthog.capture('failed-once', {}, { send_instantly: true }))
    await delay(30)
    assert.equal(requests.length, initialRequests + 1)
    assert.ok(window.posthog.capture('pending'))
    assert.equal(requests.length, initialRequests + 1)
    const withdrawnSignal = requests.at(-1)
    button('Privacy choices').click()
    button('Withdraw').click()

    if (flush === 'regrant') {
      button('Privacy choices').click()
      button('Allow analytics').click()
      responseStatus = 200
      assert.ok(window.posthog.capture('new-grant', {}, { send_instantly: true }))
    }
    if (flush !== 'timer') window.dispatchEvent(new window.Event('pagehide'))
    await delay(350)
    const subsequent = requests.slice(initialRequests + 1)
    assert.equal(subsequent.filter(signal => signal === withdrawnSignal).length, 0)
    if (flush === 'regrant') assert.ok(subsequent.length > 0)
    else assert.deepEqual(subsequent, [])
  })
}

test('a withdrawal or storage clear in a sibling tab stops a running SDK', t => {
  for (const next of ['denied', null]) {
    const { window, button } = open(t, { saved: 'granted' })
    let stopped = 0
    window.posthog = { opt_out_capturing() { stopped++ } }
    if (next) window.localStorage.setItem(key, next)
    else window.localStorage.clear()
    window.dispatchEvent(new window.StorageEvent('storage', { key: next && key, newValue: next, storageArea: window.localStorage }))
    assert.equal(stopped, 1)
    assert.notEqual(window.consentState(), 'granted')
    assert.ok(button(next ? 'Privacy choices' : 'Decline'))
  }
})
