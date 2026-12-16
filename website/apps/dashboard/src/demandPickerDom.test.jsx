// demandPickerDom.test.jsx — #15900: the real MemorySources picker rendered in
// jsdom, exercising one-click interest in both surfaces, member-scoped attempt
// coordination, Organization targeting and recovery on the settled outcome.
import { test, afterEach } from 'vitest'
import assert from 'node:assert/strict'
import React from 'react'
import { render, cleanup, act, createEvent, fireEvent } from '@testing-library/react'
import { MemorySources } from './main.jsx'
import {
  DEMAND_ATTEMPT_STORAGE_PREFIX, DEMAND_HISTORY_PARTIAL_COPY,
  createDemandSession, refreshDemandHistory, runDemandInterest,
} from './demandCapture.js'
import { DATA_SOURCES_ORDER } from './integrationsGrid.js'

// Deterministic animation frame: no fixed sleeps for focus restoration.
let rafQueue = []
const fakeRaf = (cb) => { rafQueue.push(cb); return rafQueue.length }
if (typeof globalThis.requestAnimationFrame !== 'function') globalThis.requestAnimationFrame = fakeRaf
if (typeof window !== 'undefined') window.requestAnimationFrame = fakeRaf

afterEach(() => {
  cleanup()
  rafQueue = []
  try { localStorage.clear() } catch { /* optional */ }
})

const ORG_A = 'org-a'
const ORG_B = 'org-b'
const RECEIPT_A = 'a'.repeat(32)
const RECEIPT_B = 'b'.repeat(32)

function deferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

function memoryStorage() {
  const data = new Map()
  return {
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => { data.set(key, String(value)) },
    removeItem: (key) => { data.delete(key) },
    entries: () => [...data.entries()],
  }
}

function sharedLocks() {
  const queues = new Map()
  return {
    request(name, callback) {
      const prev = queues.get(name) || Promise.resolve()
      const run = prev.then(() => callback())
      queues.set(name, run.then(() => undefined, () => undefined))
      return run
    },
  }
}

function newSession(overrides = {}) {
  return createDemandSession({
    storage: overrides.storage || memoryStorage(),
    locks: overrides.locks || sharedLocks(),
  })
}

const settle = async (turns = 24) => {
  for (let i = 0; i < turns; i += 1) {
    await act(async () => { await Promise.resolve() })
  }
}

const flushFrame = async () => {
  await settle(4)
  const queued = rafQueue
  rafQueue = []
  if (queued.length) await act(async () => { for (const cb of queued) cb(Date.now()) })
  await settle(8)
}

const receiptFor = (org) => (org === ORG_A ? RECEIPT_A : RECEIPT_B)

const history = ({
  org = ORG_A, positive = [], status = 200, unreadable = false, orgKey = receiptFor(org),
} = {}) => ({
  ok: !unreadable && status === 200,
  status,
  clicks: new Map(positive.map(([key, count = 1]) => [key, count])),
  partial: false,
  unreadable,
  orgKey,
  reason: unreadable ? 'unreadable demand read' : null,
})

const writeOk = (key, org = ORG_A, extra = {}) => ({
  ok: true, status: 200, integrationKey: key, replayed: false, clickCount: 1,
  orgKey: receiptFor(org), reason: null, ...extra,
})

function props(overrides = {}) {
  const session = overrides.demandSession || newSession()
  return {
    state: {
      github_connected: false, session_recording: false, capture_extract: true,
      auto_inject: true, github_docs_indexed: false, github_indexed_at: null,
    },
    loading: false,
    wizardHarness: null,
    github: { busy: false, connected: false, repos: 0 },
    issuesWantOn: false,
    docsWantOn: false,
    indexJob: null,
    docsJob: null,
    memoryBusy: null,
    memoryErrors: {},
    isOwnerAdmin: true,
    onToggleIssues() {},
    onToggleDocs() {},
    onToggleSessions() {},
    onToggleCaptureExtract() {},
    onToggleAutoInject() {},
    onConnectGithub() {},
    onIndexDocs() {},
    onReindexGithub() {},
    reposList: [],
    reposLoaded: false,
    reposLoadFailed: false,
    branchLists: {},
    docsScope: { repos: [], branches: {} },
    issuesScope: { repos: [] },
    onDocsScopeChange() {},
    onIssuesScopeChange() {},
    onLoadBranches() {},
    order: DATA_SOURCES_ORDER,
    surface: 'settings',
    recordDemandClick: async ({ integrationKey, orgId }) => writeOk(integrationKey, orgId),
    loadDemandHistory: async ({ orgId }) => history({ org: orgId }),
    demandOrgId: ORG_A,
    demandOrgName: 'Acorn Studio',
    demandMemberId: 'member-a',
    demandSession: session,
    ...overrides,
  }
}

const tile = (root, key) => root.querySelector(`[data-integration-key="${key}"]`)
const badge = (root, key) => tile(root, key).querySelector('.integration-badge').textContent
const dialog = (root) => root.querySelector('[role="dialog"]')
const buttons = (root) => [...root.querySelectorAll('button')]

test('one click opens Coming soon immediately with Close only and records once for the selected Organization', async () => {
  const pending = deferred()
  const calls = []
  const view = render(<MemorySources {...props({
    recordDemandClick: (args) => { calls.push(args); return pending.promise },
  })} />)
  const { container } = view
  await settle()

  assert.equal(badge(container, 'slack'), 'Show interest')
  fireEvent.click(tile(container, 'slack'))

  const dialogEl = dialog(container)
  assert.ok(dialogEl, 'the notice opens immediately, before any response')
  assert.equal(dialogEl.querySelector('#integration-modal-title').textContent, 'Coming soon')
  assert.match(dialogEl.querySelector('#integration-modal-body').textContent, /Slack/)
  assert.match(dialogEl.querySelector('#integration-modal-body').textContent, /available yet/)
  assert.doesNotMatch(dialogEl.textContent, /deliver|48.?hour|date|Retry|try again|not confirmed/i,
    'no delivery promise and no technical retry copy in the dialog')
  const dialogButtons = buttons(dialogEl)
  assert.equal(dialogButtons.length, 1, 'Close is the only dialog action')
  assert.equal(dialogButtons[0].textContent.trim(), 'Close')

  // The request is observed before dismissal, carrying the selected Organization.
  await settle(6)
  assert.equal(calls.length, 1)
  assert.equal(calls[0].orgId, ORG_A)
  assert.equal(calls[0].integrationKey, 'slack')
  assert.equal(calls[0].surface, 'settings')
  assert.ok(calls[0].idempotencyKey)
  assert.equal(demandPendingOnDialog(dialogEl), true)

  // Close can dismiss while the request is still pending; release settles later.
  fireEvent.click(dialogButtons[0])
  await settle()
  assert.equal(dialog(container), null)
  await act(async () => { pending.resolve(writeOk('slack')) })
  await settle()
  assert.equal(badge(container, 'slack'), 'Interest recorded')
})

function demandPendingOnDialog(el) {
  return el.getAttribute('aria-busy') === 'true'
}

test('both pickers share one pending click; rapid clicks combine and working connectors still open setup', async () => {
  const storage = memoryStorage()
  const locks = sharedLocks()
  const session = newSession({ storage, locks })
  const pending = deferred()
  const calls = []
  const loads = []
  const recordDemandClick = (args) => { calls.push(args); return pending.promise }
  const loadDemandHistory = async ({ orgId }) => { loads.push(orgId); return history({ org: orgId }) }
  const wizard = render(<MemorySources {...props({
    demandSession: session, surface: 'wizard', recordDemandClick, loadDemandHistory,
  })} />)
  const settings = render(<MemorySources {...props({
    demandSession: session, surface: 'settings', recordDemandClick, loadDemandHistory,
  })} />)
  await settle()

  assert.equal(tile(wizard.container, 'agent_sessions'), null, 'wizard keeps its recording exclusion')
  assert.ok(tile(settings.container, 'agent_sessions'), 'Settings keeps the recording tile')
  assert.deepEqual(loads, [ORG_A], 'history is read once per Organization across the shared session')

  const slackWizard = tile(wizard.container, 'slack')
  fireEvent.click(slackWizard)
  fireEvent.click(slackWizard)
  fireEvent.click(tile(settings.container, 'slack'))
  await settle()
  assert.equal(calls.length, 1, 'overlapping clicks across both pickers make one write')
  assert.equal(calls[0].orgId, ORG_A)
  assert.equal(badge(settings.container, 'slack'), 'Show interest', 'active in-flight stays default on tile')
  assert.equal(dialog(wizard.container).getAttribute('aria-busy'), 'true')

  await act(async () => { pending.resolve(writeOk('slack')) })
  await settle()
  assert.equal(badge(wizard.container, 'slack'), 'Interest recorded')
  assert.equal(badge(settings.container, 'slack'), 'Interest recorded')

  // Every shipped connector still opens its real setup, with no demand write.
  fireEvent.click(tile(settings.container, 'github_issues'))
  const sourceDialog = settings.container.querySelector('.integration-source-modal')
  assert.ok(sourceDialog, 'GitHub Issues setup opens')
  assert.match(sourceDialog.textContent, /GitHub Issues/)
  assert.equal(calls.length, 1)
})

test('search, focus, filtering and shipped controls never send a request; no selection sends no request', async () => {
  const session = newSession()
  const calls = []
  const loads = []
  const recordDemandClick = async (args) => { calls.push(args); return writeOk(args.integrationKey, args.orgId) }
  const loadDemandHistory = async ({ orgId }) => { loads.push(orgId); return history({ org: orgId }) }
  const view = render(<MemorySources {...props({
    demandSession: session, recordDemandClick, loadDemandHistory,
  })} />)
  const { container } = view
  await settle()
  const search = container.querySelector('input[type="search"]')
  assert.ok(search)
  fireEvent.focus(search)
  fireEvent.change(search, { target: { value: 'slack' } })
  assert.ok(tile(container, 'slack'), 'the matching integration stays visible')
  assert.equal(tile(container, 'linear'), null, 'non-matching catalog tiles are filtered out')
  assert.ok(tile(container, 'github_issues'), 'shipped sources are not filtered away')

  fireEvent.change(search, { target: { value: '' } })
  fireEvent.click(container.querySelector('[data-filter="analytics-bi"]'))
  assert.equal(tile(container, 'slack'), null, 'Slack is filtered out of the rendered catalog')
  assert.ok(tile(container, 'supabase_org'), 'Supabase remains under Analytics & BI')

  fireEvent.change(search, { target: { value: 'zzzz' } })
  assert.match(container.querySelector('.integration-catalog-status').textContent, /No matching integrations/)
  const clear = buttons(container).find((b) => b.textContent.trim() === 'Clear filters')
  assert.ok(clear)
  fireEvent.click(clear)
  assert.equal(container.querySelector('input[type="search"]').value, '')
  assert.ok(tile(container, 'linear'), 'Clear filters restores the catalog')

  // A shipped connector opens its own setup — no demand write.
  fireEvent.click(tile(container, 'github_issues'))
  assert.ok(container.querySelector('.integration-source-modal'))
  assert.equal(calls.length, 0)
  assert.deepEqual(loads, [ORG_A])

  // No selected Organization: no read and no write on Settings OR Wizard; the dialog names the action.
  fireEvent.click(container.querySelector('.integration-source-modal .ghost'))
  for (const surface of ['settings', 'wizard']) {
    const noOrg = render(<MemorySources {...props({
      surface,
      demandSession: newSession(), recordDemandClick, loadDemandHistory,
      demandOrgId: '', demandOrgName: '',
    })} />)
    await settle()
    assert.deepEqual(loads, [ORG_A], `no selection (${surface}) sends no GET`)
    assert.equal(badge(noOrg.container, 'slack'), 'View details')
    fireEvent.click(tile(noOrg.container, 'slack'))
    await settle()
    const noOrgDialog = dialog(noOrg.container)
    assert.ok(noOrgDialog)
    assert.match(noOrgDialog.textContent, /Choose an Organization to show interest/)
    assert.equal(noOrgDialog.querySelectorAll('button').length, 1)
    assert.equal(calls.length, 0, `no selection (${surface}) sends no POST`)
  }
})

test('both mounts with a second membership target GET and POST to the selected Organization; delayed A never leaks into B', async () => {
  const storage = memoryStorage()
  const locks = sharedLocks()
  const session = newSession({ storage, locks })
  const calls = []
  const loads = []
  const pendingAWrite = deferred()
  const pendingAHistory = deferred()
  let holdAHistory = true
  const recordDemandClick = (args) => {
    calls.push(args)
    if (args.orgId === ORG_A && args.integrationKey === 'slack') return pendingAWrite.promise
    return Promise.resolve(writeOk(args.integrationKey, args.orgId))
  }
  const loadDemandHistory = async ({ orgId }) => {
    loads.push(orgId)
    if (orgId === ORG_B) return history({ org: ORG_B, positive: [['linear', 1]] })
    if (holdAHistory) { holdAHistory = false; return pendingAHistory.promise }
    return history({ org: ORG_A })
  }
  const shared = {
    demandSession: session, recordDemandClick, loadDemandHistory,
  }
  const settings = render(<MemorySources {...props({ ...shared, surface: 'settings' })} />)
  const wizard = render(<MemorySources {...props({ ...shared, surface: 'wizard' })} />)
  await settle()
  assert.deepEqual(loads, [ORG_A], 'one Organization history read shared by both mounts')
  assert.equal(tile(wizard.container, 'agent_sessions'), null, 'wizard keeps its recording exclusion')
  assert.ok(tile(settings.container, 'agent_sessions'), 'Settings keeps its recording tile')

  fireEvent.click(tile(wizard.container, 'slack'))
  await settle()
  assert.equal(calls.length, 1)
  assert.equal(calls[0].orgId, ORG_A)
  assert.equal(calls[0].surface, 'wizard')

  // Switch BOTH mounts to the second membership while A's write/history are held.
  settings.rerender(<MemorySources {...props({
    ...shared, surface: 'settings', demandOrgId: ORG_B, demandOrgName: 'Elm Studio',
  })} />)
  wizard.rerender(<MemorySources {...props({
    ...shared, surface: 'wizard', demandOrgId: ORG_B, demandOrgName: 'Elm Studio',
  })} />)
  await settle()
  assert.deepEqual(loads, [ORG_A, ORG_B], 'each Organization gets its own GET')
  assert.equal(dialog(settings.container), null, 'switching Organization closes the old notice')
  assert.equal(badge(settings.container, 'slack'), 'Show interest')
  assert.equal(badge(wizard.container, 'slack'), 'Show interest')
  assert.equal(badge(settings.container, 'linear'), 'Interest recorded', 'B shows B server history only')

  // An intentional click in B targets B, never A.
  fireEvent.click(tile(settings.container, 'slack'))
  await settle()
  assert.equal(calls.length, 2)
  assert.equal(calls[1].orgId, ORG_B)
  assert.equal(calls[1].surface, 'settings')
  assert.equal(badge(wizard.container, 'slack'), 'Interest recorded')

  // Resolve A's held write first, then A's held history independently while B is on screen: B stays untouched.
  await act(async () => { pendingAWrite.resolve(writeOk('slack', ORG_A)) })
  await settle()
  assert.equal(badge(settings.container, 'slack'), 'Interest recorded', 'B remains settled after delayed A write')
  assert.equal(badge(settings.container, 'notion'), 'Show interest')
  await act(async () => { pendingAHistory.resolve(history({ org: ORG_A, positive: [['notion', 1]] })) })
  await settle()
  assert.equal(badge(settings.container, 'notion'), 'Show interest', 'A delayed history never leaks to B')

  settings.rerender(<MemorySources {...props({
    ...shared, surface: 'settings', demandOrgId: ORG_A, demandOrgName: 'Acorn Studio',
  })} />)
  wizard.rerender(<MemorySources {...props({
    ...shared, surface: 'wizard', demandOrgId: ORG_A, demandOrgName: 'Acorn Studio',
  })} />)
  await settle()
  assert.equal(badge(settings.container, 'slack'), 'Interest recorded')
  assert.equal(badge(settings.container, 'notion'), 'Interest recorded', 'A own delayed history is kept')
  assert.equal(badge(wizard.container, 'linear'), 'Show interest', 'B history never leaks to A')
  assert.equal(calls.length, 2, 'returning to A reuses A state, no new write')
})

test('a lost reply reconciles with a fresh read ordered after the attempt and never blind-POSTs', async () => {
  const calls = []
  const loadOrder = []
  let loadCount = 0
  const recordDemandClick = async (args) => {
    calls.push(args)
    loadOrder.push('POST')
    return { ok: false, status: null, reason: 'request timed out' }
  }
  const loadDemandHistory = async ({ orgId }) => {
    loadCount += 1
    loadOrder.push(`GET-${loadCount}`)
    return loadCount === 1
      ? history({ org: orgId })
      : history({ org: orgId, positive: [['slack', 1]] })
  }
  const { container } = render(<MemorySources {...props({ recordDemandClick, loadDemandHistory })} />)
  await settle()
  fireEvent.click(tile(container, 'slack'))
  await settle()
  assert.equal(calls.length, 1, 'the uncertain attempt is not resent')
  assert.equal(badge(container, 'slack'), 'Interest recorded')
  assert.equal(loadCount, 2, 'the reconciliation read is a fresh read after the attempt')
  assert.deepEqual(loadOrder, ['GET-1', 'POST', 'GET-2'])

  fireEvent.click(tile(container, 'slack'))
  await settle()
  assert.equal(calls.length, 1, 'reopening a confirmed tile never posts again')
})

test('an uncertain result stays unconfirmed with no retry UI and no second POST', async () => {
  const calls = []
  const recordDemandClick = async (args) => {
    calls.push(args)
    return { ok: false, status: 503, reason: 'upstream_unavailable' }
  }
  const loadDemandHistory = async ({ orgId }) => history({ org: orgId })
  const { container } = render(<MemorySources {...props({ recordDemandClick, loadDemandHistory })} />)
  await settle()
  fireEvent.click(tile(container, 'slack'))
  await settle()
  assert.equal(calls.length, 1)
  assert.equal(badge(container, 'slack'), 'Interest unconfirmed')
  const dialogEl = dialog(container)
  assert.equal(dialogEl.querySelectorAll('button').length, 1)
  assert.equal(dialogEl.querySelector('button').textContent.trim(), 'Close')
  assert.doesNotMatch(dialogEl.textContent, /Retry|not confirmed|try again/i)

  fireEvent.click(tile(container, 'slack'))
  await settle()
  assert.equal(calls.length, 1, 'a repeat action only reconciles history')
  assert.equal(badge(container, 'slack'), 'Interest unconfirmed')
})

test('429 recovery preserves request identity; malformed receipt reconciles by read; late denial blocks until valid authority', async () => {
  const calls = []
  let writeStatus = 429
  let historyMode = 'empty'
  let denyHistory = false
  const recordDemandClick = async (args) => {
    calls.push(args)
    if (writeStatus === 200) return writeOk(args.integrationKey, args.orgId)
    if (writeStatus === 429) return { ok: false, status: 429, reason: 'rate cap' }
    if (writeStatus === 503) return { ok: false, status: 503, reason: 'upstream_unavailable' }
    return { ok: false, status: null, received: true, reason: 'invalid Organization receipt' }
  }
  const loadDemandHistory = async ({ orgId }) => {
    if (denyHistory) return history({ org: orgId, status: 403, unreadable: true })
    const positive = historyMode === 'slack'
      ? [['slack', 1]]
      : (historyMode === 'notion' ? [['notion', 1]] : [])
    return history({ org: orgId, positive })
  }
  const { container } = render(<MemorySources {...props({ recordDemandClick, loadDemandHistory })} />)
  await settle()

  // 429: definite refusal, unconfirmed, next intentional click reuses key.
  fireEvent.click(tile(container, 'slack'))
  await settle()
  assert.equal(calls.length, 1)
  assert.equal(badge(container, 'slack'), 'Interest unconfirmed')
  const firstKey = calls[0].idempotencyKey
  writeStatus = 200
  fireEvent.click(tile(container, 'slack'))
  await settle()
  assert.equal(calls.length, 2)
  assert.equal(calls[1].idempotencyKey, firstKey, 'retry preserves request identity')
  assert.equal(badge(container, 'slack'), 'Interest recorded')

  // Malformed 200 receipt: reconcile by fresh read, no second POST.
  writeStatus = 'malformed'
  historyMode = 'notion'
  fireEvent.click(tile(container, 'notion'))
  await settle()
  const afterMalformed = calls.length
  assert.equal(badge(container, 'notion'), 'Interest recorded')
  fireEvent.click(tile(container, 'notion'))
  await settle()
  assert.equal(calls.length, afterMalformed)

  // Late 403 -> 503 sticky denial -> valid recovery on ONE shared live session.
  const sharedDenialSession = newSession()
  const deniedArgs = {
    demandSession: sharedDenialSession, recordDemandClick, loadDemandHistory,
  }
  await refreshDemandHistory({
    session: sharedDenialSession, orgId: ORG_A,
    loadDemandHistory: async () => history({ org: ORG_A, positive: [['slack', 1]] }),
    force: true,
  })
  denyHistory = true
  writeStatus = 200
  const denialView = render(<MemorySources {...props(deniedArgs)} />)
  await settle()
  assert.equal(badge(denialView.container, 'slack'), 'View details', '403 hides prior confirmation')
  const beforeDeniedClick = calls.length
  fireEvent.click(tile(denialView.container, 'linear'))
  await settle()
  assert.equal(calls.length, beforeDeniedClick, 'a denied Organization never receives a write')
  const deniedDialog = dialog(denialView.container)
  assert.match(deniedDialog.textContent, /You need access to Acorn Studio to show interest/)
  assert.equal(deniedDialog.querySelectorAll('button').length, 1)
  fireEvent.click(deniedDialog.querySelector('button'))
  await flushFrame()

  // 503 read while denied stays forbidden (sticky denial).
  await refreshDemandHistory({
    session: sharedDenialSession, orgId: ORG_A,
    loadDemandHistory: async () => history({ org: ORG_A, status: 503, unreadable: true }),
    force: true,
  })
  await settle()
  assert.equal(badge(denialView.container, 'slack'), 'View details', '503 never restores authority over 403')

  // Current valid authority on the SAME session restores; the next intentional click records.
  denyHistory = false
  historyMode = 'empty'
  await refreshDemandHistory({
    session: sharedDenialSession, orgId: ORG_A,
    loadDemandHistory: async () => history({ org: ORG_A }),
    force: true,
  })
  await settle()
  fireEvent.click(tile(denialView.container, 'linear'))
  await settle()
  assert.equal(calls.length, beforeDeniedClick + 1)
  assert.equal(badge(denialView.container, 'linear'), 'Interest recorded')
})

test('independent pages sharing member/Organization/tile coordinate one write through storage and locks', async () => {
  const storage = memoryStorage()
  const locks = sharedLocks()
  const calls = []
  const pending = deferred()
  const recordDemandClick = (args) => {
    calls.push(args)
    return pending.promise
  }
  const loadDemandHistory = async ({ orgId }) => history({ org: orgId })
  const pageOne = render(<MemorySources {...props({
    demandSession: newSession({ storage, locks }),
    demandMemberId: 'member-a', recordDemandClick, loadDemandHistory,
  })} />)
  const pageTwo = render(<MemorySources {...props({
    demandSession: newSession({ storage, locks }),
    demandMemberId: 'member-a', recordDemandClick, loadDemandHistory,
  })} />)
  await settle()
  fireEvent.click(tile(pageOne.container, 'slack'))
  fireEvent.click(tile(pageTwo.container, 'slack'))
  await settle()
  assert.equal(calls.length, 1, 'independent pages emit one write for one claim')
  await act(async () => { pending.resolve(writeOk('slack')) })
  await settle()
  assert.equal(badge(pageOne.container, 'slack'), 'Interest recorded')

  // A fresh member scope in the same browser storage records its own request.
  const memberB = render(<MemorySources {...props({
    demandSession: newSession({ storage, locks }),
    demandMemberId: 'member-b', recordDemandClick: async (args) => {
      calls.push(args); return writeOk(args.integrationKey, args.orgId)
    }, loadDemandHistory,
  })} />)
  await settle()
  fireEvent.click(tile(memberB.container, 'slack'))
  await settle()
  assert.equal(calls.length, 2, 'a different signed-in member is a distinct intentional request')
})

test('keyboard focus containment both directions, Escape/Close restore and return to the filtered tile', async () => {
  const { container } = render(<MemorySources {...props()} />)
  await settle()
  const search = container.querySelector('input[type="search"]')
  fireEvent.change(search, { target: { value: 'slack' } })
  const slack = tile(container, 'slack')
  slack.focus()
  fireEvent.click(slack)
  await flushFrame()
  const dialogEl = dialog(container)
  assert.ok(dialogEl)
  const close = dialogEl.querySelector('button')
  assert.equal(document.activeElement, close, 'initial focus is Close inside the dialog')

  // Both Tab directions stay inside the single-control dialog and call preventDefault().
  const tabForward = createEvent.keyDown(dialogEl, { key: 'Tab', shiftKey: false })
  fireEvent(dialogEl, tabForward)
  assert.equal(tabForward.defaultPrevented, true, 'single-button modal traps Tab')
  assert.equal(dialogEl.contains(document.activeElement), true)
  const tabBack = createEvent.keyDown(dialogEl, { key: 'Tab', shiftKey: true })
  fireEvent(dialogEl, tabBack)
  assert.equal(tabBack.defaultPrevented, true, 'single-button modal traps Shift+Tab')
  assert.equal(dialogEl.contains(document.activeElement), true)

  // Escape closes and returns focus to the filtered invoking tile (no sleep).
  fireEvent.keyDown(dialogEl, { key: 'Escape' })
  await flushFrame()
  assert.equal(dialog(container), null)
  assert.equal(document.activeElement, slack, 'focus returns to the filtered tile')
  assert.equal(search.value, 'slack', 'closing keeps the catalog filter context')

  // Vanished invoker falls back to catalog search input cleanly.
  fireEvent.click(slack)
  await flushFrame()
  fireEvent.change(search, { target: { value: 'linear' } })
  fireEvent.click(dialog(container).querySelector('button'))
  await flushFrame()
  assert.equal(document.activeElement, search, 'vanished invoker falls back to search input')
  fireEvent.change(search, { target: { value: 'slack' } })

  // Close button path restores focus to the tile too.
  const restorable = tile(container, 'slack')
  restorable.focus()
  fireEvent.click(restorable)
  await flushFrame()
  fireEvent.click(dialog(container).querySelector('button'))
  await flushFrame()
  assert.equal(document.activeElement, restorable)
})

test('semantics, live announcements, POST 401/403/429 notifications, partial notice and cross-tab storage sync', async () => {
  // List & heading hierarchy across Wizard (<h2>) and Settings (<h4>), with empty search omitting catalog <ul>.
  const wizView = render(<MemorySources {...props({ surface: 'wizard' })} />)
  await settle()
  assert.ok(wizView.container.querySelector('h2.integration-catalog-heading'), 'Wizard uses <h2> after stage <h1>')
  assert.equal(wizView.container.querySelectorAll('ul').length, 2, 'Data sources + Explore integrations')
  assert.equal(wizView.container.querySelector('ul .integration-catalog-head'), null, 'catalog controls sit outside <ul>')
  fireEvent.change(wizView.container.querySelector('input[type="search"]'), { target: { value: 'no-match-xyz' } })
  assert.equal(wizView.container.querySelectorAll('ul').length, 1, 'empty filter omits empty catalog <ul>')

  const setView = render(<MemorySources {...props({ surface: 'settings' })} />)
  await settle()
  assert.ok(setView.container.querySelector('h4.integration-catalog-heading'), 'Settings uses <h4> after <h3>')

  // Non-inert live announcements while dialog is open AND after closing mid-flight, clearing on org switch.
  const writeGate = deferred()
  const announceSession = newSession()
  const announceView = render(<MemorySources {...props({
    demandSession: announceSession,
    recordDemandClick: () => writeGate.promise,
  })} />)
  await settle()
  fireEvent.click(tile(announceView.container, 'slack'))
  await settle()
  assert.equal(announceView.container.querySelector('#integration-access-status .sr-only'), null)
  assert.equal(announceView.container.querySelector('.memory-sources > p.sr-only[role="status"]').textContent, '')
  await act(async () => { writeGate.resolve(writeOk('slack')) })
  await settle()
  assert.match(
    announceView.container.querySelector('#integration-access-status .sr-only').textContent,
    /Interest recorded for Slack \(Acorn Studio\)\./,
  )
  fireEvent.click(dialog(announceView.container).querySelector('button'))
  await flushFrame()
  assert.equal(
    announceView.container.querySelector('.memory-sources > p.sr-only[role="status"]').textContent,
    '',
    'closing an already-settled dialog must not re-announce in the outer live region',
  )

  // Retrying an unconfirmed (uncertain) tile waits for reconciliation GET before announcing.
  const recSession = newSession()
  const recView = render(<MemorySources {...props({
    demandSession: recSession,
    recordDemandClick: async () => ({ ok: false, status: 503, reason: 'down' }),
    loadDemandHistory: async ({ orgId }) => history({ org: orgId }),
  })} />)
  await settle()
  fireEvent.click(tile(recView.container, 'slack'))
  await settle()
  assert.equal(badge(recView.container, 'slack'), 'Interest unconfirmed')
  fireEvent.click(dialog(recView.container).querySelector('button'))
  await flushFrame()

  const reconcileGate = deferred()
  recView.rerender(<MemorySources {...props({
    demandSession: recSession,
    recordDemandClick: async () => { throw new Error('retry on uncertain must reconcile via GET only') },
    loadDemandHistory: () => reconcileGate.promise,
  })} />)
  fireEvent.click(tile(recView.container, 'slack'))
  await settle()
  assert.equal(dialog(recView.container).getAttribute('aria-busy'), 'true')
  assert.equal(recView.container.querySelector('#integration-access-status .sr-only'), null,
    'reconciliation GET in flight must not announce premature failure')
  await act(async () => { reconcileGate.resolve(history({ org: ORG_A, positive: [['slack', 1]] })) })
  await settle()
  assert.equal(dialog(recView.container).getAttribute('aria-busy'), 'false')
  assert.match(
    recView.container.querySelector('#integration-access-status .sr-only').textContent,
    /Interest recorded for Slack \(Acorn Studio\)\./,
  )
  fireEvent.click(dialog(recView.container).querySelector('button'))
  await flushFrame()

  // Uncorroborated retry announces failure ONLY once reconciliation GET finishes.
  await act(async () => { recSession.notify() })
  recView.rerender(<MemorySources {...props({
    demandSession: recSession,
    recordDemandClick: async () => ({ ok: false, status: 503, reason: 'down' }),
    loadDemandHistory: async ({ orgId }) => history({ org: orgId }),
  })} />)
  fireEvent.click(tile(recView.container, 'linear'))
  await settle()
  fireEvent.click(dialog(recView.container).querySelector('button'))
  await flushFrame()

  const missGate = deferred()
  recView.rerender(<MemorySources {...props({
    demandSession: recSession,
    loadDemandHistory: () => missGate.promise,
  })} />)
  fireEvent.click(tile(recView.container, 'linear'))
  await settle()
  assert.equal(dialog(recView.container).getAttribute('aria-busy'), 'true')
  assert.equal(recView.container.querySelector('#integration-access-status .sr-only'), null)
  await act(async () => { missGate.resolve(history({ org: ORG_A })) })
  await settle()
  assert.match(
    recView.container.querySelector('#integration-access-status .sr-only').textContent,
    /couldn.t confirm interest in Linear for Acorn Studio/i,
  )
  fireEvent.click(dialog(recView.container).querySelector('button'))
  await flushFrame()

  // Background unconfirmed settlement after closing dialog updates non-inert .memory-sources live region.
  const failGate = deferred()
  announceView.rerender(<MemorySources {...props({
    demandSession: announceSession,
    recordDemandClick: () => failGate.promise,
    loadDemandHistory: async ({ orgId }) => history({ org: orgId }),
  })} />)
  fireEvent.click(tile(announceView.container, 'linear'))
  await settle()
  fireEvent.click(dialog(announceView.container).querySelector('button'))
  await flushFrame()
  await act(async () => { failGate.resolve({ ok: false, status: 503, reason: 'down' }) })
  await settle()
  assert.match(
    announceView.container.querySelector('.memory-sources > p.sr-only[role="status"]').textContent,
    /couldn.t confirm interest in Linear for Acorn Studio/i,
  )
  announceView.rerender(<MemorySources {...props({
    demandSession: announceSession, demandOrgId: ORG_B, demandOrgName: 'Elm Studio',
  })} />)
  await settle()
  assert.equal(announceView.container.querySelector('.memory-sources > p.sr-only[role="status"]').textContent, '')

  // Partial history notice renders cleanly in #integration-access-status when tile is not recorded.
  const partialView = render(<MemorySources {...props({
    recordDemandClick: async () => ({ ok: false, status: 503, reason: 'down' }),
    loadDemandHistory: async ({ orgId }) => ({ ...history({ org: orgId }), partial: true }),
  })} />)
  await settle()
  fireEvent.click(tile(partialView.container, 'slack'))
  await settle()
  assert.match(
    partialView.container.querySelector('#integration-access-status').textContent,
    new RegExp(DEMAND_HISTORY_PARTIAL_COPY),
  )

  // POST 401 sign-out, POST 403 forbidden, POST 429 retryable notify() updates UI immediately.
  let postStatus = 429
  const postSession = newSession()
  const postView = render(<MemorySources {...props({
    demandSession: postSession,
    recordDemandClick: async ({ integrationKey }) => ({ ok: false, status: postStatus, integrationKey }),
  })} />)
  await settle()
  fireEvent.click(tile(postView.container, 'slack'))
  await settle()
  assert.equal(badge(postView.container, 'slack'), 'Interest unconfirmed')
  fireEvent.click(dialog(postView.container).querySelector('button'))
  await flushFrame()

  postStatus = 403
  fireEvent.click(tile(postView.container, 'linear'))
  await settle()
  assert.match(postView.container.querySelector('#integration-access-status').textContent, /You need access to Acorn Studio/)
  fireEvent.click(dialog(postView.container).querySelector('button'))
  await flushFrame()

  postStatus = 401
  const signoutSession = newSession()
  const signoutView = render(<MemorySources {...props({
    demandSession: signoutSession,
    recordDemandClick: async () => ({ ok: false, status: 401 }),
  })} />)
  await settle()
  fireEvent.click(tile(signoutView.container, 'slack'))
  await settle()
  assert.match(signoutView.container.querySelector('#integration-access-status').textContent, /Sign in again to show interest/)

  // Cross-tab storage event refreshes history & updates UI.
  const crossStorage = memoryStorage()
  let serverRecorded = false
  let crossReads = 0
  const crossSession = newSession({ storage: crossStorage, locks: sharedLocks() })
  const crossView = render(<MemorySources {...props({
    demandSession: crossSession,
    loadDemandHistory: async ({ orgId }) => {
      crossReads += 1
      return history({ org: orgId, positive: serverRecorded ? [['slack', 1]] : [] })
    },
  })} />)
  await settle()
  assert.equal(crossReads, 1)
  serverRecorded = true
  window.dispatchEvent(new window.StorageEvent('storage', {
    key: `${DEMAND_ATTEMPT_STORAGE_PREFIX}remote-tab`,
  }))
  await settle()
  assert.equal(crossReads, 2)
  assert.equal(badge(crossView.container, 'slack'), 'Interest recorded')

  // Switching demandMemberId within the same Organization clears announcements and resets baseline.
  const memberStorage = memoryStorage()
  const memberSession = newSession({ storage: memberStorage, locks: sharedLocks() })
  await runDemandInterest({
    session: memberSession,
    orgId: ORG_A,
    memberId: 'member-2',
    integrationKey: 'linear',
    surface: 'settings',
    recordDemandClick: async () => ({ ok: false, status: 503, reason: 'down' }),
    loadDemandHistory: async ({ orgId }) => history({ org: orgId }),
  })
  const m1Gate = deferred()
  const memberView = render(<MemorySources {...props({
    demandSession: memberSession,
    demandMemberId: 'member-1',
    recordDemandClick: () => m1Gate.promise,
    loadDemandHistory: async ({ orgId }) => history({ org: orgId }),
  })} />)
  await settle()
  fireEvent.click(tile(memberView.container, 'linear'))
  await settle()
  fireEvent.click(dialog(memberView.container).querySelector('button'))
  await flushFrame()
  memberView.rerender(<MemorySources {...props({
    demandSession: memberSession,
    demandMemberId: 'member-2',
    recordDemandClick: async () => ({ ok: false, status: 503, reason: 'down' }),
    loadDemandHistory: async ({ orgId }) => history({ org: orgId }),
  })} />)
  await settle()
  await act(async () => { m1Gate.resolve({ ok: false, status: 503, reason: 'down' }) })
  await settle()
  assert.equal(
    memberView.container.querySelector('.memory-sources > p.sr-only[role="status"]').textContent,
    '',
    'switching demandMemberId must drop prior member tracking and never announce stored member-2 state',
  )
})
