// demandPickerDom.test.jsx — #15900: the real MemorySources picker rendered in
// jsdom, exercising one-click interest in both surfaces with isolated loaders.
import { test, afterEach } from 'vitest'
import assert from 'node:assert/strict'
import React from 'react'
import { render, cleanup, act, fireEvent } from '@testing-library/react'
import { MemorySources } from './main.jsx'
import { createDemandSession } from './demandCapture.js'
import { DATA_SOURCES_ORDER } from './integrationsGrid.js'

if (typeof globalThis.requestAnimationFrame !== 'function') {
  globalThis.requestAnimationFrame = (cb) => setTimeout(() => cb(Date.now()), 0)
}

afterEach(() => cleanup())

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

const flush = async () => {
  await act(async () => {
    await Promise.resolve()
    await new Promise((resolve) => setTimeout(resolve, 0))
  })
}

const history = ({ org = ORG_A, positive = [], status = 200, unreadable = false } = {}) => ({
  ok: !unreadable && status === 200,
  status,
  clicks: new Map(positive.map(([key, count = 1]) => [key, count])),
  partial: false,
  unreadable,
  orgKey: org === ORG_A ? RECEIPT_A : RECEIPT_B,
  reason: unreadable ? 'unreadable demand read' : null,
})

const writeOk = (key, org = ORG_A) => ({
  ok: true, status: 200, integrationKey: key, replayed: false, clickCount: null,
  orgKey: org === ORG_A ? RECEIPT_A : RECEIPT_B, reason: null,
})

function props(overrides = {}) {
  const session = overrides.demandSession || createDemandSession()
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
  await flush()

  assert.equal(badge(container, 'slack'), 'Show interest')
  fireEvent.click(tile(container, 'slack'))

  const dialogEl = dialog(container)
  assert.ok(dialogEl, 'the notice opens immediately, before any response')
  assert.equal(dialogEl.querySelector('#integration-modal-title').textContent, 'Coming soon')
  assert.match(dialogEl.querySelector('#integration-modal-body').textContent, /Slack/)
  assert.match(dialogEl.querySelector('#integration-modal-body').textContent, /available yet/)
  const dialogButtons = buttons(dialogEl)
  assert.equal(dialogButtons.length, 1, 'Close is the only dialog action')
  assert.equal(dialogButtons[0].textContent.trim(), 'Close')

  assert.equal(calls.length, 1)
  assert.equal(calls[0].orgId, ORG_A)
  assert.equal(calls[0].integrationKey, 'slack')
  assert.equal(calls[0].surface, 'settings')
  assert.ok(calls[0].idempotencyKey)

  await act(async () => { pending.resolve(writeOk('slack')) })
  await flush()
  assert.equal(badge(container, 'slack'), 'Interest recorded')

  fireEvent.click(dialogButtons[0])
  await flush()
  assert.equal(dialog(container), null)
})

test('both pickers share one pending click; rapid clicks combine and working connectors still open setup', async () => {
  const session = createDemandSession()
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
  await flush()

  assert.equal(tile(wizard.container, 'agent_sessions'), null, 'wizard keeps its recording exclusion')
  assert.ok(tile(settings.container, 'agent_sessions'), 'Settings keeps the recording tile')
  assert.equal(loads.length, 1, 'history is read once per Organization across the shared session')

  const slackWizard = tile(wizard.container, 'slack')
  fireEvent.click(slackWizard)
  fireEvent.click(slackWizard)
  fireEvent.click(tile(settings.container, 'slack'))
  assert.equal(calls.length, 1, 'overlapping clicks across both pickers make one write')
  assert.equal(badge(settings.container, 'slack'), 'Interest unconfirmed')

  await act(async () => { pending.resolve(writeOk('slack')) })
  await flush()
  assert.equal(badge(wizard.container, 'slack'), 'Interest recorded')
  assert.equal(badge(settings.container, 'slack'), 'Interest recorded')

  // Every shipped connector still opens its real setup, with no demand write.
  fireEvent.click(tile(settings.container, 'github_issues'))
  const sourceDialog = settings.container.querySelector('.integration-source-modal')
  assert.ok(sourceDialog, 'GitHub Issues setup opens')
  assert.match(sourceDialog.textContent, /GitHub Issues/)
  assert.equal(calls.length, 1)
})

test('search, focus, filtering and organization/picker switching never send a request', async () => {
  const session = createDemandSession()
  const calls = []
  const loads = []
  const recordDemandClick = async (args) => { calls.push(args); return writeOk(args.integrationKey, args.orgId) }
  const loadDemandHistory = async ({ orgId }) => { loads.push(orgId); return history({ org: orgId }) }
  const view = render(<MemorySources {...props({
    demandSession: session, recordDemandClick, loadDemandHistory,
  })} />)
  const { container } = view
  await flush()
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

  // Switching Organization reads the new Organization's history only — no write.
  view.rerender(<MemorySources {...props({
    demandSession: session, recordDemandClick, loadDemandHistory,
    demandOrgId: ORG_B, demandOrgName: 'Elm Studio',
  })} />)
  await flush()
  assert.deepEqual(loads, [ORG_A, ORG_B])
  assert.equal(calls.length, 0)
})

test('a lost reply reconciles by reading history without a blind second POST', async () => {
  const calls = []
  let loadCount = 0
  const recordDemandClick = async (args) => {
    calls.push(args)
    return { ok: false, status: null, reason: 'request timed out' }
  }
  const loadDemandHistory = async ({ orgId }) => {
    loadCount += 1
    return loadCount === 1
      ? history({ org: orgId })
      : history({ org: orgId, positive: [['slack', 1]] })
  }
  const { container } = render(<MemorySources {...props({ recordDemandClick, loadDemandHistory })} />)
  await flush()
  fireEvent.click(tile(container, 'slack'))
  await flush()
  await flush()
  assert.equal(calls.length, 1, 'the uncertain attempt is not resent')
  assert.equal(badge(container, 'slack'), 'Interest recorded')
  assert.ok(loadCount >= 2, 'history corroborated the committed row')

  fireEvent.click(tile(container, 'slack'))
  await flush()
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
  await flush()
  fireEvent.click(tile(container, 'slack'))
  await flush()
  await flush()
  assert.equal(calls.length, 1)
  assert.equal(badge(container, 'slack'), 'Interest unconfirmed')
  const dialogEl = dialog(container)
  assert.equal(dialogEl.querySelectorAll('button').length, 1)
  assert.equal(dialogEl.querySelector('button').textContent.trim(), 'Close')
  assert.doesNotMatch(dialogEl.textContent, /Retry|not confirmed|try again/i)

  fireEvent.click(tile(container, 'slack'))
  await flush()
  assert.equal(calls.length, 1, 'a repeat action only reconciles history')
  assert.equal(badge(container, 'slack'), 'Interest unconfirmed')
})

test('organization switches isolate held responses and A -> B -> A keeps A own state', async () => {
  const session = createDemandSession()
  const pendingA = deferred()
  const loadsA = []
  const calls = []
  const recordDemandClick = (args) => {
    calls.push(args)
    if (args.orgId === ORG_A) return pendingA.promise
    return Promise.resolve(writeOk(args.integrationKey, args.orgId))
  }
  let holdAHistory = true
  const pendingAHistory = deferred()
  const loadDemandHistory = async ({ orgId }) => {
    if (orgId === ORG_B) return history({ org: ORG_B })
    loadsA.push(orgId)
    if (holdAHistory) {
      holdAHistory = false
      return pendingAHistory.promise
    }
    return history({ org: ORG_A })
  }
  const view = render(<MemorySources {...props({
    demandSession: session, recordDemandClick, loadDemandHistory,
  })} />)
  await flush()
  fireEvent.click(tile(view.container, 'slack'))
  assert.equal(calls.length, 1)
  const heldWrite = calls[0]

  view.rerender(<MemorySources {...props({
    demandSession: session, recordDemandClick, loadDemandHistory,
    demandOrgId: ORG_B, demandOrgName: 'Elm Studio',
  })} />)
  await flush()
  assert.equal(dialog(view.container), null, 'switching Organization closes the old notice')
  assert.equal(badge(view.container, 'slack'), 'Show interest', 'A pending or recorded state never leaks to B')
  assert.equal(badge(view.container, 'linear'), 'Show interest')

  // Resolve A's held write and history while B is on screen: B stays clean.
  await act(async () => {
    pendingA.resolve(writeOk('slack', ORG_A))
    pendingAHistory.resolve(history({ org: ORG_A, positive: [['slack', 1]] }))
  })
  await flush()
  assert.equal(badge(view.container, 'slack'), 'Show interest')
  assert.equal(heldWrite.orgId, ORG_A)

  view.rerender(<MemorySources {...props({
    demandSession: session, recordDemandClick, loadDemandHistory,
    demandOrgId: ORG_A, demandOrgName: 'Acorn Studio',
  })} />)
  await flush()
  assert.equal(badge(view.container, 'slack'), 'Interest recorded')
  assert.equal(calls.length, 1, 'returning to A reuses the confirmed record, no new write')
})

test('a late access denial hides confirmation and blocks further writes', async () => {
  const session = createDemandSession()
  const calls = []
  let denyA = false
  const recordDemandClick = async (args) => {
    calls.push(args)
    return writeOk(args.integrationKey, args.orgId)
  }
  const loadDemandHistory = async ({ orgId }) => {
    if (orgId === ORG_A && denyA) {
      return { ok: false, status: 403, clicks: new Map(), partial: false, unreadable: true, reason: 'No membership in team' }
    }
    return history({ org: orgId, positive: orgId === ORG_A ? [['slack', 1]] : [] })
  }
  const view = render(<MemorySources {...props({
    demandSession: session, recordDemandClick, loadDemandHistory,
  })} />)
  await flush()
  assert.equal(badge(view.container, 'slack'), 'Interest recorded')

  view.rerender(<MemorySources {...props({
    demandSession: session, recordDemandClick, loadDemandHistory,
    demandOrgId: ORG_B, demandOrgName: 'Elm Studio',
  })} />)
  await flush()
  denyA = true
  view.rerender(<MemorySources {...props({
    demandSession: session, recordDemandClick, loadDemandHistory,
  })} />)
  await flush()
  assert.equal(badge(view.container, 'slack'), 'View details', 'the late denial hides the earlier confirmation')
  fireEvent.click(tile(view.container, 'slack'))
  await flush()
  const dialogEl = dialog(view.container)
  assert.ok(dialogEl)
  assert.match(dialogEl.textContent, /You need access to Acorn Studio to show interest/)
  assert.equal(calls.length, 0, 'a denied Organization never receives a write')
  assert.equal(dialogEl.querySelectorAll('button').length, 1)
})

test('keyboard Escape closes the notice and returns focus to the invoking tile', async () => {
  const { container } = render(<MemorySources {...props()} />)
  await flush()
  const slack = tile(container, 'slack')
  slack.focus()
  fireEvent.click(slack)
  const dialogEl = dialog(container)
  assert.ok(dialogEl)
  assert.equal(document.activeElement, dialogEl.querySelector('button'))
  fireEvent.keyDown(dialogEl, { key: 'Escape' })
  await new Promise((resolve) => setTimeout(resolve, 15))
  assert.equal(dialog(container), null)
  assert.equal(document.activeElement, slack)
})
