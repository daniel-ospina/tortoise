import { test } from 'node:test'
import assert from 'node:assert/strict'
import { configuredWorkspaceOrigins, extractToolResultPayload, safeWorkspaceUrl, subscribeHostToolResults, WORKSPACE_ORIGIN_META_NAME } from './sense-making-ui/mcp-apps/hostBridge.js'

test('extractToolResultPayload parses valid ui/notifications/tool-result JSON-RPC 2.0 messages only', () => {
  assert.equal(extractToolResultPayload(null), null)
  assert.equal(extractToolResultPayload({ jsonrpc: '1.0', method: 'ui/notifications/tool-result', params: {} }), null)
  assert.equal(extractToolResultPayload({ jsonrpc: '2.0', method: 'other/event', params: {} }), null)

  const msg = {
    jsonrpc: '2.0',
    method: 'ui/notifications/tool-result',
    params: {
      structuredContent: {
        kind: 'decision_ranking',
        decision: { id: 'dec-1', title: 'Pick DB' },
        options: [],
        workspaceUrl: 'https://tortoise.premiselabs.co/team#/map/decision/dec-1',
      },
    },
  }
  const parsed = extractToolResultPayload(msg)
  assert.equal(parsed.decision.id, 'dec-1')
  assert.equal(parsed.workspaceUrl, 'https://tortoise.premiselabs.co/team#/map/decision/dec-1')

  const metaFirstMsg = {
    jsonrpc: '2.0',
    method: 'ui/notifications/tool-result',
    params: {
      _meta: {
        ui: {
          kind: 'decision_ranking',
          decision: { id: 'dec-rich', title: 'Rich UI Title' },
          options: [{ id: 'opt-1', title: 'Canary' }],
          workspaceUrl: 'https://app.premiselabs.co/#/map/decision/dec-rich',
        },
      },
      structuredContent: {
        decision_id: 'dec-rich',
        workspace_url: 'https://app.premiselabs.co/#/map/decision/dec-rich',
      },
    },
  }
  const metaParsed = extractToolResultPayload(metaFirstMsg)
  assert.equal(metaParsed.decision.title, 'Rich UI Title')
  assert.equal(metaParsed.workspaceUrl, 'https://app.premiselabs.co/#/map/decision/dec-rich')
})

test('subscribeHostToolResults enforces event.source === parentWindow and notifies parent when ready', () => {
  const listeners = new Map()
  const posted = []
  const fakeParent = { postMessage: (msg, origin) => posted.push({ msg, origin }) }
  const fakeWindow = {
    parent: fakeParent,
    addEventListener(type, fn) { listeners.set(type, fn) },
    removeEventListener(type) { listeners.delete(type) },
  }

  const received = []
  const unsub = subscribeHostToolResults((payload) => received.push(payload), fakeWindow)
  assert.equal(posted.length, 1)
  assert.equal(posted[0].msg.method, 'ui/notifications/initialized')

  const onMsg = listeners.get('message')
  assert.ok(typeof onMsg === 'function')

  // Reject spoofed event from non-parent source
  onMsg({
    source: {},
    data: { jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: { structuredContent: { decision: { id: 'bad' } } } },
  })
  assert.equal(received.length, 0)

  // Accept event from real parent source
  onMsg({
    source: fakeParent,
    data: { jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: { structuredContent: { decision: { id: 'good' } } } },
  })
  assert.equal(received.length, 1)
  assert.equal(received[0].decision.id, 'good')

  unsub()
  assert.equal(listeners.size, 0)
})

test('safeWorkspaceUrl accepts allowlisted https origins or localhost test origin and rejects javascript/untrusted origins', () => {
  assert.equal(safeWorkspaceUrl(null), null)
  assert.equal(safeWorkspaceUrl(''), null)
  assert.equal(safeWorkspaceUrl('javascript:alert(1)'), null)
  assert.equal(safeWorkspaceUrl('https://evil.example.com/team#/map/goal/g1'), null)
  assert.equal(
    safeWorkspaceUrl('https://tortoise.premiselabs.co/team#/map/goal/g%201'),
    'https://tortoise.premiselabs.co/team#/map/goal/g%201',
  )
  assert.equal(
    safeWorkspaceUrl('https://app.premiselabs.co/#/map/decision/d1'),
    'https://app.premiselabs.co/#/map/decision/d1',
  )
  assert.equal(
    safeWorkspaceUrl('http://127.0.0.1:4173/team#/map/decision/d1'),
    'http://127.0.0.1:4173/team#/map/decision/d1',
  )
  // Custom / self-host dashboard domains are accepted only when threaded as an
  // explicit configured origin (the card entry reads it from the served document's
  // <meta name="tortoise-workspace-origin">, never from the payload).
  assert.equal(safeWorkspaceUrl('https://dash.example.com/#/map/decision/d1'), null)
  assert.equal(
    safeWorkspaceUrl('https://dash.example.com/#/map/decision/d1', ['https://dash.example.com']),
    'https://dash.example.com/#/map/decision/d1',
  )
  // A different origin is still rejected even when another origin is allowlisted.
  assert.equal(
    safeWorkspaceUrl('https://evil.example.com/#/map/decision/d1', ['https://dash.example.com']),
    null,
  )
})

test('configuredWorkspaceOrigins reads the server-injected <meta>, never a payload field', () => {
  assert.deepEqual(configuredWorkspaceOrigins(null), [])
  assert.deepEqual(configuredWorkspaceOrigins({}), [])

  const fakeDoc = {
    querySelector(selector) {
      assert.equal(selector, `meta[name="${WORKSPACE_ORIGIN_META_NAME}"]`)
      return { getAttribute: (name) => (name === 'content' ? 'https://dash.example.com' : null) }
    },
  }
  assert.deepEqual(configuredWorkspaceOrigins(fakeDoc), ['https://dash.example.com'])
  // A custom origin is accepted only when the served document configures it.
  assert.equal(
    safeWorkspaceUrl('https://dash.example.com/#/map/decision/d1', configuredWorkspaceOrigins(fakeDoc)),
    'https://dash.example.com/#/map/decision/d1',
  )
  // An unconfigured deployment (empty meta) rejects the custom origin.
  const emptyDoc = {
    querySelector: () => ({ getAttribute: () => '' }),
  }
  assert.deepEqual(configuredWorkspaceOrigins(emptyDoc), [])
  assert.equal(safeWorkspaceUrl('https://dash.example.com/#/map/decision/d1', configuredWorkspaceOrigins(emptyDoc)), null)
})
