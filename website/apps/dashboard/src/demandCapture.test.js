// demandCapture.test.js — #3514 / #15900: the client interest contract and
// session reconciliation rules.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  DEMAND_ACTION_CLICK, DEMAND_PATH, DEMAND_SURFACE_SETTINGS, DEMAND_SURFACE_WIZARD,
  createDemandSession, demandAccessCopy, demandConfirmed, demandInterestState,
  demandKeyFor, demandPath, demandPayload, demandUnconfirmedCopy,
  newDemandKey, parseDemandRead, readDemand, readDemandWrite, recordDemand,
  refreshDemandHistory, runDemandInterest,
} from './demandCapture.js'

test('#3514/#15900: payload keeps the pinned body and pins the route to one Organization', async () => {
  const body = demandPayload('slack', { surface: DEMAND_SURFACE_WIZARD })
  assert.deepEqual(Object.keys(body).sort(), ['action', 'integration_key', 'surface'])
  assert.equal(body.integration_key, 'slack')
  assert.equal(body.action, DEMAND_ACTION_CLICK)
  assert.equal(body.surface, DEMAND_SURFACE_WIZARD)
  assert.equal('org_key' in body, false)
  assert.equal(demandPath(' org/1 '), `${DEMAND_PATH}?org_id=org%2F1`)
  assert.equal(demandPath('   '), '')

  const calls = []
  const request = async (path, opts) => {
    calls.push({ path, opts })
    return { ok: true, integration_key: 'slack', org_key: 'r'.repeat(32), replayed: false, click_count: null }
  }
  const outcome = await recordDemand({
    integrationKey: 'slack', surface: DEMAND_SURFACE_SETTINGS,
    idempotencyKey: 'demand-slack-x', orgId: 'org-a', request,
  })
  assert.equal(outcome.ok, true)
  assert.equal(calls.length, 1)
  assert.equal(calls[0].path, '/v1/data-sources/demand?org_id=org-a')
  assert.equal(calls[0].opts.method, 'POST')
  assert.equal(calls[0].opts.headers['X-Idempotency-Key'], 'demand-slack-x')
  assert.deepEqual(JSON.parse(calls[0].opts.body), {
    integration_key: 'slack', action: 'click', surface: DEMAND_SURFACE_SETTINGS,
  })

  const none = await recordDemand({ integrationKey: 'slack', surface: '', idempotencyKey: 'k', orgId: '', request })
  assert.equal(none.ok, false)
  assert.equal(calls.length, 1, 'no Organization means no request at all')
})

test('#3514/#15900: an idempotency key is stable per Organization/tile and safe as a header', () => {
  const store = new Map()
  const first = demandKeyFor(store, 'slack', { random: () => 'r1' })
  assert.equal(demandKeyFor(store, 'slack', { random: () => 'r2' }), first)
  assert.notEqual(demandKeyFor(store, 'linear', { random: () => 'r3' }), first)
  assert.match(newDemandKey('github_documents', { random: () => 'abc' }), /^[A-Za-z0-9._-]+$/)
})

test('#15900: write responses require a valid matching receipt before claiming a save', () => {
  const base = { ok: true, integration_key: 'slack', org_key: 'r'.repeat(32), replayed: false, click_count: null }
  assert.equal(readDemandWrite(base, 'slack').ok, true)
  assert.equal(readDemandWrite({ ...base, click_count: 2 }, 'slack').ok, true)
  assert.equal(readDemandWrite({ ...base, click_count: 2 }, 'linear').ok, false)
  assert.equal(readDemandWrite({ ...base, ok: false }, 'slack').ok, false)
  assert.equal(readDemandWrite({ ...base, org_key: '' }, 'slack').ok, false)
  assert.equal(readDemandWrite({ ...base, replayed: 'no' }, 'slack').ok, false)
  assert.equal(readDemandWrite({ ...base, click_count: 0 }, 'slack').ok, false)
  assert.equal(readDemandWrite({ ...base, click_count: -1 }, 'slack').ok, false)
  assert.equal(readDemandWrite(base, 'slack', { expectedOrgKey: 'x'.repeat(32) }).ok, false)

  const replayNull = readDemandWrite(
    { ...base, replayed: true, click_count: null }, 'slack',
  )
  assert.equal(replayNull.ok, true)
  assert.equal(demandConfirmed(replayNull, { integrationKey: 'slack', clicks: new Map() }), false)
  assert.equal(demandConfirmed(replayNull, {
    integrationKey: 'slack', clicks: new Map([['slack', 1]]),
  }), true)
  assert.equal(demandConfirmed(
    readDemandWrite({ ...base, replayed: true, click_count: 1 }, 'slack'),
    { integrationKey: 'slack' },
  ), true)
  assert.equal(demandConfirmed(
    readDemandWrite(base, 'slack', { expectedOrgKey: 'r'.repeat(32) }),
    { integrationKey: 'slack', orgKey: 'r'.repeat(32) },
  ), true)
})

test('#15900: GET parsing distinguishes valid, partial and unreadable history', async () => {
  const parsed = parseDemandRead({
    ok: true, org_key: 'r'.repeat(32), truncated: false,
    demand: [
      { integration_key: 'slack', click_count: 2 },
      { integration_key: 'linear', click_count: 0 },
      { integration_key: 'unknown_key', click_count: 3 },
    ],
  })
  assert.equal(parsed.ok, true)
  assert.equal(parsed.clicks.get('slack'), 2)
  assert.equal(parsed.clicks.has('linear'), false, 'non-positive rows are not evidence')
  assert.equal(parsed.partial, true, 'malformed rows make the read partial')

  const invalid = parseDemandRead({ ok: true, demand: [] })
  assert.equal(invalid.ok, false)
  assert.equal(parseDemandRead({ ok: true, org_key: 'r'.repeat(32), demand: {}, truncated: false }).ok, false)

  const calls = []
  const request = async (path, opts) => {
    calls.push({ path, opts })
    return { ok: true, org_key: 'r'.repeat(32), truncated: true, demand: [{ integration_key: 'slack', click_count: 1 }] }
  }
  const read = await readDemand({ orgId: 'org-a', request })
  assert.equal(read.ok, true)
  assert.equal(read.partial, true)
  assert.equal(read.clicks.get('slack'), 1)
  assert.equal(calls[0].path, '/v1/data-sources/demand?org_id=org-a')
  const missing = await readDemand({ orgId: '', request })
  assert.equal(missing.ok, false)
  assert.equal(calls.length, 1, 'unselected Organization sends no read')
})

test('#15900: stalled requests are bounded and never reported as saved', async () => {
  const never = () => new Promise(() => {})
  const write = await recordDemand({
    integrationKey: 'slack', surface: '', idempotencyKey: 'k', orgId: 'org-a',
    request: never, timeoutMs: 15,
  })
  assert.equal(write.ok, false)
  assert.match(write.reason, /timed out/)
  const read = await readDemand({ orgId: 'org-a', request: never, timeoutMs: 15 })
  assert.equal(read.ok, false)
  assert.equal(read.unreadable, true)
})

test('#15900: one click sends once per Organization and combines overlapping attempts', async () => {
  const session = createDemandSession()
  let resolveWrite
  const calls = []
  const recordDemandClick = (args) => {
    calls.push(args)
    return new Promise((resolve) => { resolveWrite = resolve })
  }
  const first = runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'slack', surface: 'settings', recordDemandClick,
    loadDemandHistory: async () => ({ ok: true, status: 200, clicks: new Map(), partial: false, unreadable: false, orgKey: 'r'.repeat(32) }),
  })
  const second = runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'slack', surface: 'wizard', recordDemandClick,
    loadDemandHistory: async () => ({ ok: true, status: 200, clicks: new Map(), partial: false, unreadable: false, orgKey: 'r'.repeat(32) }),
  })
  assert.equal(calls.length, 1)
  assert.equal(calls[0].orgId, 'org-a')
  assert.equal(calls[0].surface, 'settings')
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'unconfirmed')
  resolveWrite({ ok: true, status: 200, integrationKey: 'slack', replayed: false, clickCount: 1, orgKey: 'r'.repeat(32) })
  await Promise.all([first, second])
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')
  assert.equal((await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'slack', surface: 'settings', recordDemandClick,
  })).sent, false)
  assert.equal(calls.length, 1)
})

test('#15900: a lost reply reconciles by reading history without a second write', async () => {
  const session = createDemandSession()
  let calls = 0
  let loads = 0
  const recordDemandClick = async () => {
    calls += 1
    return { ok: false, status: null, reason: 'request timed out' }
  }
  const loadDemandHistory = async ({ orgId }) => {
    loads += 1
    return {
      ok: true, status: 200,
      clicks: loads > 1 ? new Map([['slack', 1]]) : new Map(),
      partial: false, unreadable: false, orgKey: `${orgId}-receipt`,
    }
  }
  await refreshDemandHistory({ session, orgId: 'org-a', loadDemandHistory })
  const first = await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'slack', surface: 'settings',
    recordDemandClick, loadDemandHistory,
  })
  assert.equal(first.sent, true)
  assert.equal(calls, 1)
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded', 'history corroborated the row')
  assert.equal(loads, 2, 'the initial read and the reconciliation read')

  // An uncertain result with no positive evidence stays unconfirmed and a
  // repeat action is read-only.
  const session2 = createDemandSession()
  let calls2 = 0
  const record2 = async () => { calls2 += 1; return { ok: false, status: 503, reason: 'unavailable' } }
  const load2 = async () => ({ ok: true, status: 200, clicks: new Map(), partial: true, unreadable: false, orgKey: 'r'.repeat(32) })
  await runDemandInterest({
    session: session2, orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick: record2, loadDemandHistory: load2,
  })
  assert.equal(demandInterestState(session2, 'org-a', 'linear'), 'unconfirmed')
  await runDemandInterest({
    session: session2, orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick: record2, loadDemandHistory: load2,
  })
  assert.equal(calls2, 1, 'never a blind second POST')
  assert.equal(demandInterestState(session2, 'org-a', 'linear'), 'unconfirmed')
})

test('#15900: Organizations stay isolated and a late denial clears confirmation and blocks writes', async () => {
  const session = createDemandSession()
  const calls = []
  const recordDemandClick = async (args) => {
    calls.push(args)
    return { ok: true, status: 200, integrationKey: args.integrationKey, replayed: false, clickCount: 1, orgKey: `${args.orgId}-receipt` }
  }
  const loadDemandHistory = async ({ orgId }) => ({
    ok: true, status: 200, clicks: orgId === 'org-a' ? new Map([['slack', 1]]) : new Map(),
    partial: false, unreadable: false, orgKey: `${orgId}-receipt`,
  })
  await refreshDemandHistory({ session, orgId: 'org-a', loadDemandHistory })
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')
  assert.equal(demandInterestState(session, 'org-b', 'slack'), 'default', 'no cross-Organization leakage')

  await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick, loadDemandHistory,
  })
  assert.equal(demandInterestState(session, 'org-a', 'linear'), 'recorded')

  // A late 403 from a newer read hides earlier confirmations and blocks writes.
  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => ({ ok: false, status: 403, clicks: new Map(), partial: false, unreadable: true }),
  })
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'forbidden')
  assert.equal(demandInterestState(session, 'org-a', 'linear'), 'forbidden')
  const blocked = await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'notion', surface: 'settings',
    recordDemandClick, loadDemandHistory,
  })
  assert.equal(blocked.sent, false)
  assert.match(demandAccessCopy(session, 'org-a', 'Acorn Studio'), /You need access to Acorn Studio/)
  assert.equal(demandAccessCopy(session, '', ''), 'Choose an Organization to show interest.')
  assert.match(demandUnconfirmedCopy('Slack', 'Acorn Studio'), /couldn.t confirm interest in Slack for Acorn Studio/)
})

test('#15900: history reads dedupe while in flight and never erase a newer confirmed receipt', async () => {
  const session = createDemandSession()
  let loads = 0
  let release
  const loadDemandHistory = () => {
    loads += 1
    return new Promise((resolve) => { release = resolve })
  }
  const first = refreshDemandHistory({ session, orgId: 'org-a', loadDemandHistory })
  const second = refreshDemandHistory({ session, orgId: 'org-a', loadDemandHistory })
  assert.equal(loads, 1, 'one read per active Organization')
  release({ ok: true, status: 200, clicks: new Map([['slack', 1]]), partial: false, unreadable: false, orgKey: 'r'.repeat(32) })
  await Promise.all([first, second])
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')

  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => ({ ok: true, status: 200, clicks: new Map(), partial: true, unreadable: false, orgKey: 'r'.repeat(32) }),
  })
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')
})
