// demandCapture.test.js — #3514 / #15900: the client interest contract,
// member-scoped attempt coordination and Organization reconciliation rules.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  DEMAND_ACTION_CLICK, DEMAND_ATTEMPT_STORAGE_PREFIX, DEMAND_PATH,
  DEMAND_SURFACE_SETTINGS, DEMAND_SURFACE_WIZARD,
  createDemandSession, demandAccessCopy, demandConfirmed, demandHistoryStatus, demandInterestState,
  demandInterestPending, demandPath, demandPayload, demandRecordedCopy, demandUnconfirmedCopy,
  newDemandKey, parseDemandRead, readDemand, readDemandWrite, recordDemand,
  refreshDemandHistory, runDemandInterest,
} from './demandCapture.js'

const RECEIPT = 'r'.repeat(32)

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

function freshSession(overrides = {}) {
  const options = {
    storage: overrides.storage === undefined ? memoryStorage() : overrides.storage,
  }
  if (overrides.locks !== undefined) options.locks = overrides.locks
  return createDemandSession(options)
}

const historyOk = (clicks = [], { orgKey = RECEIPT, partial = false } = {}) => ({
  ok: true,
  status: 200,
  clicks: new Map(clicks),
  partial,
  unreadable: false,
  orgKey,
})

const writeOk = (key, { orgKey = RECEIPT, clickCount = 1, replayed = false } = {}) => ({
  ok: true,
  status: 200,
  integrationKey: key,
  replayed,
  clickCount,
  orgKey,
})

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
    return { ok: true, integration_key: 'slack', org_key: RECEIPT, replayed: false, click_count: null }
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

test('#3514/#15900: an idempotency key is header-safe and unique per attempt mint', () => {
  assert.match(newDemandKey('github_documents', { random: () => 'abc' }), /^[A-Za-z0-9._-]+$/)
})

test('#15900: write responses require a valid matching receipt before claiming a save', () => {
  const base = { ok: true, integration_key: 'slack', org_key: RECEIPT, replayed: false, click_count: null }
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
    readDemandWrite(base, 'slack', { expectedOrgKey: RECEIPT }),
    { integrationKey: 'slack', orgKey: RECEIPT },
  ), true)
})

test('#15900: GET parsing distinguishes valid, partial and unreadable history', async () => {
  const parsed = parseDemandRead({
    ok: true, org_key: RECEIPT, truncated: false,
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
  assert.equal(parseDemandRead({ ok: true, org_key: RECEIPT, demand: {}, truncated: false }).ok, false)

  const calls = []
  const request = async (path, opts) => {
    calls.push({ path, opts })
    return { ok: true, org_key: RECEIPT, truncated: true, demand: [{ integration_key: 'slack', click_count: 1 }] }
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
  const session = freshSession()
  let resolveWrite
  const calls = []
  const recordDemandClick = (args) => {
    calls.push(args)
    return new Promise((resolve) => { resolveWrite = resolve })
  }
  const first = runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'slack', surface: 'settings', recordDemandClick,
    loadDemandHistory: async () => historyOk(),
  })
  const second = runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'slack', surface: 'wizard', recordDemandClick,
    loadDemandHistory: async () => historyOk(),
  })
  assert.equal(calls.length, 1)
  assert.equal(calls[0].orgId, 'org-a')
  assert.equal(calls[0].surface, 'settings')
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'default')
  assert.equal(demandInterestPending(session, 'org-a', 'slack'), true)
  resolveWrite(writeOk('slack'))
  await Promise.all([first, second])
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')
  const repeat = await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'slack', surface: 'settings', recordDemandClick,
  })
  assert.equal(repeat.sent, false)
  assert.equal(calls.length, 1)
})

test('#15900: a colleague earlier click in Organization history never suppresses this member first request', async () => {
  const storage = memoryStorage()
  const locks = sharedLocks()
  const session = freshSession({ storage, locks })
  const calls = []
  const recordDemandClick = async (args) => {
    calls.push(args)
    return writeOk(args.integrationKey)
  }
  const loadDemandHistory = async () => historyOk([['slack', 1]])

  // The Organization already has a row (a colleague's click).
  await refreshDemandHistory({ session, orgId: 'org-a', loadDemandHistory })
  assert.equal(demandInterestState(session, 'org-a', 'slack', 'member-b'), 'recorded')

  // This member's first intentional click still records their own attempt.
  const result = await runDemandInterest({
    session, memberId: 'member-b', orgId: 'org-a', integrationKey: 'slack',
    surface: 'settings', recordDemandClick, loadDemandHistory,
  })
  assert.equal(result.sent, true)
  assert.equal(calls.length, 1)
  assert.equal(calls[0].orgId, 'org-a')

  // Independent members/Organizations/tiles keep distinct identities + keys.
  const memberA = await runDemandInterest({
    session, memberId: 'member-a', orgId: 'org-a', integrationKey: 'slack',
    surface: 'settings', recordDemandClick, loadDemandHistory,
  })
  const otherOrg = await runDemandInterest({
    session, memberId: 'member-b', orgId: 'org-b', integrationKey: 'slack',
    surface: 'settings', recordDemandClick, loadDemandHistory,
  })
  const otherTile = await runDemandInterest({
    session, memberId: 'member-b', orgId: 'org-a', integrationKey: 'linear',
    surface: 'settings', recordDemandClick, loadDemandHistory,
  })
  assert.equal(memberA.sent, true)
  assert.equal(otherOrg.sent, true)
  assert.equal(otherTile.sent, true)
  assert.equal(new Set(calls.map((c) => c.idempotencyKey)).size, 4)
  assert.deepEqual(calls.map((c) => c.orgId), ['org-a', 'org-a', 'org-b', 'org-a'])

  // No sensitive identifiers are stored — only hashed scope + the claim id.
  for (const [key, value] of storage.entries()) {
    assert.ok(key.startsWith(DEMAND_ATTEMPT_STORAGE_PREFIX), key)
    for (const raw of ['member-a', 'member-b', 'org-a', 'org-b']) {
      assert.equal(key.includes(raw), false, `storage key leaks ${raw}`)
      assert.equal(value.includes(raw), false, `storage value leaks ${raw}`)
    }
  }
})

test('#15900: claims are written before sending and coordinate independent pages; reload rechecks by reading only', async () => {
  const storage = memoryStorage()
  const locks = sharedLocks()
  const pageOne = freshSession({ storage, locks })
  const pageTwo = freshSession({ storage, locks })
  const calls = []
  let claimVisibleBeforeSend = false

  const recordDemandClick = async (args) => {
    calls.push(args)
    claimVisibleBeforeSend = storage.entries().some(([, raw]) => {
      try { return JSON.parse(raw).id === args.idempotencyKey } catch { return false }
    })
    // The response is "lost" (client times out, no receipt).
    return { ok: false, status: null, reason: 'request timed out' }
  }
  const unavailableHistory = async () => ({
    ok: false, status: 503, clicks: new Map(), partial: false, unreadable: true,
  })

  const results = await Promise.all([
    runDemandInterest({
      session: pageOne, memberId: 'member-1', orgId: 'org-a', integrationKey: 'slack',
      surface: 'settings', recordDemandClick, loadDemandHistory: unavailableHistory,
    }),
    runDemandInterest({
      session: pageTwo, memberId: 'member-1', orgId: 'org-a', integrationKey: 'slack',
      surface: 'wizard', recordDemandClick, loadDemandHistory: unavailableHistory,
    }),
  ])
  assert.equal(calls.length, 1, 'two overlapping pages emit exactly one write')
  assert.equal(claimVisibleBeforeSend, true, 'the claim existed in shared storage before POST')
  assert.equal(results.filter((r) => r.sent).length, 1)
  assert.equal(demandInterestState(pageOne, 'org-a', 'slack', 'member-1'), 'unconfirmed')
  assert.equal(demandInterestState(pageTwo, 'org-a', 'slack', 'member-1'), 'unconfirmed')

  // Independent reload at > marker expiry: the stored claim reuses identity
  // and rechecks by reading only — even with history unavailable, no resend.
  const reloaded = freshSession({ storage, locks })
  const reload = await runDemandInterest({
    session: reloaded, memberId: 'member-1', orgId: 'org-a', integrationKey: 'slack',
    surface: 'settings', recordDemandClick, loadDemandHistory: unavailableHistory,
  })
  assert.equal(reload.sent, false)
  assert.equal(calls.length, 1, 'a reload never blindly resends an uncertain attempt')
  assert.equal(demandInterestState(reloaded, 'org-a', 'slack', 'member-1'), 'unconfirmed')

  // A fresh ordered read that DOES see the row confirms without a write.
  const confirming = await runDemandInterest({
    session: reloaded, memberId: 'member-1', orgId: 'org-a', integrationKey: 'slack',
    surface: 'settings', recordDemandClick,
    loadDemandHistory: async () => historyOk([['slack', 1]]),
  })
  assert.equal(confirming.sent, false)
  assert.equal(confirming.confirmed, true)
  assert.equal(calls.length, 1)
  assert.equal(demandInterestState(reloaded, 'org-a', 'slack', 'member-1'), 'recorded')

  // Unavailable browser storage degrades to memory-only coordination (same
  // page still combines; no crash). Exact limit: no cross-page durable claim.
  const brokenStorage = {
    getItem() { throw new Error('storage unavailable') },
    setItem() { throw new Error('storage unavailable') },
  }
  const memoryOnly = freshSession({ storage: brokenStorage, locks: sharedLocks() })
  let memoryCalls = 0
  await runDemandInterest({
    session: memoryOnly, memberId: 'member-1', orgId: 'org-a', integrationKey: 'slack',
    surface: 'settings',
    recordDemandClick: async () => { memoryCalls += 1; return writeOk('slack') },
  })
  await runDemandInterest({
    session: memoryOnly, memberId: 'member-1', orgId: 'org-a', integrationKey: 'slack',
    surface: 'settings',
    recordDemandClick: async () => { memoryCalls += 1; return writeOk('slack') },
  })
  assert.equal(memoryCalls, 1)
})

test('#15900: a lost reply uses a fresh read ordered after the attempt, never a pre-click read', async () => {
  const session = freshSession()
  const resolvers = []
  const loadDemandHistory = () => new Promise((resolve) => { resolvers.push(resolve) })

  // Mount-time read (pre-click) stays pending.
  const mountRead = refreshDemandHistory({ session, orgId: 'org-a', loadDemandHistory })
  assert.equal(resolvers.length, 1)

  const result = runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'slack', surface: 'settings',
    recordDemandClick: async () => ({ ok: false, status: 503, reason: 'upstream_unavailable' }),
    loadDemandHistory,
  })
  // Let the POST settle and the reconciliation read start.
  for (let i = 0; i < 8; i += 1) await Promise.resolve()
  assert.equal(resolvers.length, 2, 'reconciliation starts a fresh read after the attempt')

  // The pre-click empty read resolving late is ignored.
  resolvers[0](historyOk())
  await mountRead
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'unconfirmed')

  resolvers[1](historyOk([['slack', 1]]))
  const settled = await result
  assert.equal(settled.sent, true)
  assert.equal(settled.confirmed, true)
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')
})

test('#15900: denial persists across failed, malformed, stale and wrong-Organization reads; recovery needs valid authority', async () => {
  const session = freshSession()
  const recordCalls = []
  const recordDemandClick = async (args) => {
    recordCalls.push(args)
    return writeOk(args.integrationKey)
  }
  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => historyOk([['slack', 1]]),
  })
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')

  // A 403 hides confirmation and blocks writes.
  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => ({
      ok: false, status: 403, clicks: new Map(), partial: false, unreadable: true,
    }),
  })
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'forbidden')

  // Failed (503), malformed, wrong-Organization and stale responses never restore.
  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => ({
      ok: false, status: 503, clicks: new Map(), partial: false, unreadable: true,
    }),
  })
  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => historyOk([], { orgKey: 'z'.repeat(32) }),
  })
  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => ({ ok: false, clicks: new Map(), partial: false, unreadable: true }),
  })
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'forbidden')

  // A denied click opens the dialog but never writes while authority is absent.
  const denied = await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick,
    loadDemandHistory: async () => ({
      ok: false, status: 403, clicks: new Map(), partial: false, unreadable: true,
    }),
  })
  assert.equal(denied.sent, false)
  assert.equal(recordCalls.length, 0)
  assert.match(demandAccessCopy(session, 'org-a', 'Acorn Studio'), /You need access to Acorn Studio/)
  assert.equal(demandAccessCopy(session, '', ''), 'Choose an Organization to show interest.')
  assert.match(demandUnconfirmedCopy('Slack', 'Acorn Studio'), /couldn.t confirm interest in Slack for Acorn Studio/)

  // A stale valid read that STARTED before the denial cannot restore either.
  const pendingRead = []
  const staleRead = refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: () => new Promise((resolve) => { pendingRead.push(resolve) }),
    force: true,
  })
  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => ({
      ok: false, status: 403, clicks: new Map(), partial: false, unreadable: true,
    }),
    force: true,
  })
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'forbidden')
  pendingRead[0](historyOk([['slack', 1]]))
  await staleRead
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'forbidden',
    'a stale read never restores access')

  // Current valid authority restores; already admitted rows were preserved.
  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => historyOk([['slack', 1]]),
  })
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')
  assert.equal(demandAccessCopy(session, 'org-a', 'Acorn Studio'), '')
  const recovered = await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick,
    loadDemandHistory: async () => historyOk([['slack', 1]]),
  })
  assert.equal(recovered.sent, true)
  assert.equal(recovered.confirmed, true)
  assert.equal(recordCalls.length, 1)
})

test('#15900: Organizations stay isolated and a late denial hides confirmation', async () => {
  const session = freshSession()
  const calls = []
  const recordDemandClick = async (args) => {
    calls.push(args)
    return writeOk(args.integrationKey, { orgKey: `${args.orgId}-receipt` })
  }
  const loadDemandHistory = async ({ orgId }) => historyOk(
    orgId === 'org-a' ? [['slack', 1]] : [],
    { orgKey: `${orgId}-receipt` },
  )
  await refreshDemandHistory({ session, orgId: 'org-a', loadDemandHistory })
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')
  assert.equal(demandInterestState(session, 'org-b', 'slack'), 'default', 'no cross-Organization leakage')

  await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick, loadDemandHistory,
  })
  assert.equal(demandInterestState(session, 'org-a', 'linear'), 'recorded')
  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => ({
      ok: false, status: 403, clicks: new Map(), partial: false, unreadable: true,
    }),
  })
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'forbidden')
  assert.equal(demandInterestState(session, 'org-a', 'linear'), 'forbidden')
})

test('#15900: 429 retries preserve identity while 503 and malformed receipts reconcile without resending', async () => {
  const session = freshSession()
  const calls = []
  let status = 429
  const recordDemandClick = async (args) => {
    calls.push(args)
    if (status === 200) return writeOk(args.integrationKey)
    if (status === 429) return { ok: false, status: 429, reason: 'rate cap' }
    if (status === 503) return { ok: false, status: 503, reason: 'upstream_unavailable' }
    return { ok: false, status: null, received: true, reason: 'unconfirmed response' }
  }
  const emptyHistory = async () => historyOk()

  const limited = await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'slack', surface: 'settings',
    recordDemandClick, loadDemandHistory: emptyHistory,
  })
  assert.equal(limited.sent, true)
  assert.equal(limited.confirmed, false)
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'unconfirmed')

  status = 200
  const retried = await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'slack', surface: 'settings',
    recordDemandClick, loadDemandHistory: emptyHistory,
  })
  assert.equal(retried.sent, true)
  assert.equal(retried.confirmed, true)
  assert.equal(calls.length, 2)
  assert.equal(calls[1].idempotencyKey, calls[0].idempotencyKey,
    'a retry after a definite refusal preserves request identity')
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')

  // 503 on a different tile: stays unconfirmed and never resends.
  status = 503
  await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick, loadDemandHistory: emptyHistory,
  })
  const beforeRepeat = calls.length
  await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick, loadDemandHistory: emptyHistory,
  })
  assert.equal(calls.length, beforeRepeat)
  assert.equal(demandInterestState(session, 'org-a', 'linear'), 'unconfirmed')

  // Malformed 200 receipt may have committed: reconcile by fresh read only.
  status = 'malformed'
  const malformedResult = await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'notion', surface: 'settings',
    recordDemandClick,
    loadDemandHistory: async () => historyOk([['notion', 1]]),
  })
  assert.equal(malformedResult.sent, true)
  assert.equal(malformedResult.confirmed, true)
  const beforeMalformedRepeat = calls.length
  const repeated = await runDemandInterest({
    session, orgId: 'org-a', integrationKey: 'notion', surface: 'settings',
    recordDemandClick,
    loadDemandHistory: async () => historyOk([['notion', 1]]),
  })
  assert.equal(repeated.sent, false)
  assert.equal(calls.length, beforeMalformedRepeat)
})

test('#15900: history reads dedupe while in flight and never erase a newer confirmed receipt', async () => {
  const session = freshSession()
  let loads = 0
  let release
  const loadDemandHistory = () => {
    loads += 1
    return new Promise((resolve) => { release = resolve })
  }
  const first = refreshDemandHistory({ session, orgId: 'org-a', loadDemandHistory })
  const second = refreshDemandHistory({ session, orgId: 'org-a', loadDemandHistory })
  assert.equal(loads, 1, 'one read per active Organization')
  release(historyOk([['slack', 1]]))
  await Promise.all([first, second])
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')

  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => historyOk([], { partial: true }),
  })
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')
})

test('#15900: stale 401 reads are ignored after newer authority and interrupted pending degrades cleanly after reload', async () => {
  const storage = memoryStorage()
  const session = freshSession({ storage })
  const pending = []
  const staleUnauthorized = refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: () => new Promise((resolve) => { pending.push(resolve) }),
    force: true,
  })
  await refreshDemandHistory({
    session, orgId: 'org-a',
    loadDemandHistory: async () => historyOk([['slack', 1]]),
    force: true,
  })
  pending[0]({ ok: false, status: 401, clicks: new Map(), partial: false, unreadable: true })
  await staleUnauthorized
  assert.equal(session.signedOut, false, 'a pre-200 401 arriving late must not sign the session out')
  assert.equal(demandInterestState(session, 'org-a', 'slack'), 'recorded')

  // An interrupted pending attempt stored across reload reads as unconfirmed (not in-flight pending).
  const writeSession = freshSession({ storage, locks: sharedLocks() })
  let holdResolve
  const inFlight = runDemandInterest({
    session: writeSession, memberId: 'member-1', orgId: 'org-a', integrationKey: 'linear',
    surface: 'settings',
    recordDemandClick: () => new Promise((resolve) => { holdResolve = resolve }),
  })
  for (let i = 0; i < 4; i += 1) await Promise.resolve()
  const reloaded = freshSession({ storage, locks: sharedLocks() })
  await refreshDemandHistory({ session: reloaded, orgId: 'org-a', loadDemandHistory: async () => historyOk() })
  assert.equal(demandInterestPending(reloaded, 'org-a', 'linear', 'member-1'), false)
  assert.equal(demandInterestState(reloaded, 'org-a', 'linear', 'member-1'), 'unconfirmed')
  holdResolve(writeOk('linear'))
  await inFlight
  assert.match(demandRecordedCopy('Slack', 'Acorn Studio'), /^Interest recorded for Slack \(Acorn Studio\)\.$/)
  assert.equal(demandRecordedCopy('Slack', ''), 'Interest recorded for Slack.')
})

test('#15900: absent write seam, unconfirmed 2xx, null-count replay, rejecting lock and proxy 429 are safe', async () => {
  const storage = memoryStorage()
  const session = freshSession({ storage })
  const noSeam = await runDemandInterest({
    session, memberId: 'member-1', orgId: 'org-a', integrationKey: 'slack', surface: 'settings',
  })
  assert.equal(noSeam.sent, false)
  assert.equal(storage.entries().length, 0, 'missing write seam must not persist an orphan claim')
  assert.equal(demandInterestState(session, 'org-a', 'slack', 'member-1'), 'default')

  // replayed:false with an unconfirmed/mismatched integration must settle via read (not stay pending).
  let badHistoryReads = 0
  const unconfirmedNonReplay = await runDemandInterest({
    session, memberId: 'member-1', orgId: 'org-a', integrationKey: 'slack', surface: 'settings',
    recordDemandClick: async () => ({
      ok: true, status: 200, integrationKey: 'linear', replayed: false, clickCount: 1, orgKey: RECEIPT,
    }),
    loadDemandHistory: async () => { badHistoryReads += 1; return historyOk() },
  })
  assert.equal(unconfirmedNonReplay.confirmed, false)
  assert.equal(badHistoryReads, 1)
  assert.equal(demandInterestState(session, 'org-a', 'slack', 'member-1'), 'unconfirmed')

  // replayed:true with clickCount:null reconciles via fresh ordered GET.
  const replayNullResult = await runDemandInterest({
    session, memberId: 'member-1', orgId: 'org-a', integrationKey: 'notion', surface: 'settings',
    recordDemandClick: async () => ({
      ok: true, status: 200, integrationKey: 'notion', replayed: true, clickCount: null, orgKey: RECEIPT,
    }),
    loadDemandHistory: async () => historyOk([['notion', 1]]),
  })
  assert.equal(replayNullResult.confirmed, true)
  assert.equal(demandInterestState(session, 'org-a', 'notion', 'member-1'), 'recorded')

  // Rejecting Web Locks implementation degrades cleanly to the in-page local lock.
  const failingLocksSession = freshSession({
    locks: { request: async () => { throw new Error('LockManager unavailable') } },
  })
  let lockCalls = 0
  const lockRecovered = await runDemandInterest({
    session: failingLocksSession, orgId: 'org-a', integrationKey: 'asana', surface: 'settings',
    recordDemandClick: async () => { lockCalls += 1; return writeOk('asana') },
  })
  assert.equal(lockCalls, 1)
  assert.equal(lockRecovered.confirmed, true)

  // Proxy 5xx wrapping upstream_status:429 preserves retry identity through recordDemand + runDemandInterest.
  const proxySession = freshSession()
  const proxyKeys = []
  let failProxy = true
  const proxyWrite = (args) => {
    proxyKeys.push(args)
    return recordDemand({
      ...args,
      request: async () => {
        if (failProxy) {
          const err = new Error('upstream rate limit')
          err.status = 502
          err.upstreamStatus = 429
          throw err
        }
        return { ok: true, integration_key: args.integrationKey, org_key: RECEIPT, replayed: false, click_count: 1 }
      },
    })
  }
  const firstProxy = await runDemandInterest({
    session: proxySession, orgId: 'org-a', integrationKey: 'slack', surface: 'settings',
    recordDemandClick: proxyWrite, loadDemandHistory: async () => historyOk(),
  })
  assert.equal(firstProxy.confirmed, false)
  failProxy = false
  const secondProxy = await runDemandInterest({
    session: proxySession, orgId: 'org-a', integrationKey: 'slack', surface: 'settings',
    recordDemandClick: proxyWrite, loadDemandHistory: async () => historyOk(),
  })
  assert.equal(secondProxy.confirmed, true)
  assert.equal(proxyKeys.length, 2)
  assert.equal(proxyKeys[1].idempotencyKey, proxyKeys[0].idempotencyKey)

  // Cross-org 401 GET & cross-verb 401/403 races bypass h.latestSeq and exercise lastAuthOkSeq / deniedRequestId / h.status.
  const crossAuthSession = freshSession()
  let resolveOrgA401
  const staleCrossOrg401 = refreshDemandHistory({
    session: crossAuthSession, orgId: 'org-a',
    loadDemandHistory: () => new Promise((resolve) => { resolveOrgA401 = resolve }),
  })
  await refreshDemandHistory({
    session: crossAuthSession, orgId: 'org-b',
    loadDemandHistory: async () => historyOk([], { orgKey: 'b'.repeat(32) }),
  })
  resolveOrgA401({ ok: false, status: 401, clicks: new Map(), partial: false, unreadable: true })
  await staleCrossOrg401
  assert.equal(crossAuthSession.signedOut, false, 'stale cross-org 401 GET must not sign out newer 200')
  assert.equal(demandInterestState(crossAuthSession, 'org-a', 'slack'), 'default')
  assert.notEqual(demandHistoryStatus(crossAuthSession, 'org-a').status, 'loading')

  let resolvePost403
  const stalePost403 = runDemandInterest({
    session: crossAuthSession, orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick: () => new Promise((resolve) => { resolvePost403 = resolve }),
    loadDemandHistory: async () => historyOk([['slack', 1]]),
  })
  for (let i = 0; i < 4; i += 1) await Promise.resolve()
  await refreshDemandHistory({
    session: crossAuthSession, orgId: 'org-a',
    loadDemandHistory: async () => historyOk([['slack', 1]]),
    force: true,
  })
  resolvePost403({ ok: false, status: 403, reason: 'stale forbidden' })
  await stalePost403
  assert.equal(demandInterestState(crossAuthSession, 'org-a', 'slack'), 'recorded',
    'stale POST 403 must not deny after newer valid GET 200')

  let resolveSlow200
  const slow200Get = refreshDemandHistory({
    session: crossAuthSession, orgId: 'org-b',
    loadDemandHistory: () => new Promise((resolve) => { resolveSlow200 = resolve }),
    force: true,
  })
  await runDemandInterest({
    session: crossAuthSession, orgId: 'org-b', integrationKey: 'asana', surface: 'settings',
    recordDemandClick: async () => ({ ok: false, status: 403, reason: 'forbidden' }),
  })
  assert.equal(demandInterestState(crossAuthSession, 'org-b', 'asana'), 'forbidden')
  resolveSlow200(historyOk([['asana', 1]], { orgKey: 'b'.repeat(32) }))
  await slow200Get
  assert.equal(demandInterestState(crossAuthSession, 'org-b', 'asana'), 'forbidden',
    'stale GET 200 started before newer POST 403 must not restore access')
  assert.equal(demandHistoryStatus(crossAuthSession, 'org-b').status, 'unreadable')

  // Per-org 403 survives global 401 sign-out and recovery on another org.
  const isoAuthSession = freshSession()
  await refreshDemandHistory({
    session: isoAuthSession, orgId: 'org-a',
    loadDemandHistory: async () => ({ ok: false, status: 403, clicks: new Map(), partial: false, unreadable: true }),
  })
  await refreshDemandHistory({
    session: isoAuthSession, orgId: 'org-b',
    loadDemandHistory: async () => ({ ok: false, status: 401, clicks: new Map(), partial: false, unreadable: true }),
  })
  assert.equal(demandInterestState(isoAuthSession, 'org-a', 'slack'), 'signed-out')
  await refreshDemandHistory({
    session: isoAuthSession, orgId: 'org-b',
    loadDemandHistory: async () => historyOk([], { orgKey: 'b'.repeat(32) }),
  })
  assert.equal(demandInterestState(isoAuthSession, 'org-b', 'slack'), 'default')
  assert.equal(demandInterestState(isoAuthSession, 'org-a', 'slack'), 'forbidden',
    're-authenticating org-b must not erase per-org 403 on org-a')

  // Cross-tab ensureAttemptLoaded sync + non-downgrade + cold-start storage read + pending reconciliation.
  const sharedStore = memoryStorage()
  const sessionA = freshSession({ storage: sharedStore, locks: sharedLocks() })
  const sessionB = freshSession({ storage: sharedStore, locks: sharedLocks() })
  await runDemandInterest({
    session: sessionB, memberId: 'm-sync', orgId: 'org-a', integrationKey: 'notion', surface: 'settings',
    recordDemandClick: async () => ({ ok: false, status: 429 }),
    loadDemandHistory: async () => historyOk(),
  })
  assert.equal(demandInterestState(sessionB, 'org-a', 'notion', 'm-sync'), 'unconfirmed')
  await runDemandInterest({
    session: sessionA, memberId: 'm-sync', orgId: 'org-a', integrationKey: 'notion', surface: 'settings',
    recordDemandClick: async (args) => writeOk(args.integrationKey),
    loadDemandHistory: async () => historyOk(),
  })
  let reReadCalls = 0
  let finishReconcile
  const pendingReconcile = runDemandInterest({
    session: sessionB, memberId: 'm-sync', orgId: 'org-a', integrationKey: 'notion', surface: 'settings',
    recordDemandClick: async () => { throw new Error('must not re-POST after sibling settled') },
    loadDemandHistory: () => {
      reReadCalls += 1
      return new Promise((resolve) => { finishReconcile = resolve })
    },
  })
  assert.equal(demandInterestPending(sessionB, 'org-a', 'notion', 'm-sync'), true,
    'reconciliation GET marks attempt pending while in flight')
  await Promise.resolve()
  finishReconcile(historyOk([['notion', 1]]))
  const recResult = await pendingReconcile
  assert.equal(recResult.confirmed, true)
  assert.equal(reReadCalls, 1)
  assert.equal(demandInterestPending(sessionB, 'org-a', 'notion', 'm-sync'), false)
  // Cold-start session (no org bucket yet) sees persisted attempt before any GET.
  const coldSession = freshSession({ storage: sharedStore, locks: sharedLocks() })
  assert.equal(demandInterestState(coldSession, 'org-a', 'notion', 'm-sync'), 'unconfirmed')

  // If storage.setItem fails after a prior retryable write, an in-memory uncertain attempt never downgrades back.
  let blockWrites = false
  const flakyBacking = new Map()
  const flakyStorage = {
    getItem: (k) => (flakyBacking.has(k) ? flakyBacking.get(k) : null),
    setItem: (k, v) => {
      if (blockWrites) throw new Error('QuotaExceededError')
      flakyBacking.set(k, String(v))
    },
    removeItem: (k) => { flakyBacking.delete(k) },
  }
  const flakySession = freshSession({ storage: flakyStorage, locks: sharedLocks() })
  await runDemandInterest({
    session: flakySession, memberId: 'm-flaky', orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick: async () => ({ ok: false, status: 429 }),
    loadDemandHistory: async () => historyOk(),
  })
  blockWrites = true
  let flakyPosts = 1
  await runDemandInterest({
    session: flakySession, memberId: 'm-flaky', orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick: async () => { flakyPosts += 1; return { ok: false, status: 503 } },
    loadDemandHistory: async () => historyOk(),
  })
  assert.equal(demandInterestState(flakySession, 'org-a', 'linear', 'm-flaky'), 'unconfirmed')
  await runDemandInterest({
    session: flakySession, memberId: 'm-flaky', orgId: 'org-a', integrationKey: 'linear', surface: 'settings',
    recordDemandClick: async () => { flakyPosts += 1; return writeOk('linear') },
    loadDemandHistory: async () => historyOk(),
  })
  assert.equal(flakyPosts, 2, 'unpersisted uncertain attempt must not downgrade to retryable for a third POST')

  // Cross-tab pending -> retryable resolution: Tab B caches idle `pending` while
  // Tab A's POST is in flight; when Tab A writes `retryable` (429), Tab B adopts
  // `retryable` and retries POST with the same idempotencyKey.
  const crossRetryStore = memoryStorage()
  const crossRetryLocks = sharedLocks()
  const tabOne = freshSession({ storage: crossRetryStore, locks: crossRetryLocks })
  const tabTwo = freshSession({ storage: crossRetryStore, locks: crossRetryLocks })
  await refreshDemandHistory({ session: tabTwo, orgId: 'org-a', loadDemandHistory: async () => historyOk() })
  const tabPosts = []
  let holdTabOne
  const tabOneRun = runDemandInterest({
    session: tabOne, memberId: 'm-cross-429', orgId: 'org-a', integrationKey: 'asana', surface: 'settings',
    recordDemandClick: (args) => {
      tabPosts.push(args.idempotencyKey)
      return new Promise((resolve) => { holdTabOne = resolve })
    },
    loadDemandHistory: async () => historyOk(),
  })
  for (let i = 0; i < 4; i += 1) await Promise.resolve()
  // Tab B caches `pending` (`!inflight`) from storage via state read.
  assert.equal(demandInterestState(tabTwo, 'org-a', 'asana', 'm-cross-429'), 'unconfirmed')
  holdTabOne({ ok: false, status: 429, reason: 'rate limited' })
  await tabOneRun
  // Tab B's next click adopts `retryable` from storage and retries POST instead of reconciling read-only.
  const tabTwoRetry = await runDemandInterest({
    session: tabTwo, memberId: 'm-cross-429', orgId: 'org-a', integrationKey: 'asana', surface: 'settings',
    recordDemandClick: async (args) => {
      tabPosts.push(args.idempotencyKey)
      return writeOk(args.integrationKey)
    },
    loadDemandHistory: async () => historyOk(),
  })
  assert.equal(tabTwoRetry.sent, true)
  assert.equal(tabTwoRetry.confirmed, true)
  assert.equal(tabPosts.length, 2)
  assert.equal(tabPosts[1], tabPosts[0])
  assert.equal(demandInterestState(tabTwo, 'org-a', 'asana', 'm-cross-429'), 'recorded')

  // A different stored retryable attempt id must NOT downgrade an idle cached pending id.
  const mismatchStore = memoryStorage()
  const mismatchOne = freshSession({ storage: mismatchStore, locks: sharedLocks() })
  const mismatchTwo = freshSession({ storage: mismatchStore, locks: sharedLocks() })
  await refreshDemandHistory({ session: mismatchTwo, orgId: 'org-a', loadDemandHistory: async () => historyOk() })
  let holdMismatch
  const mismatchRun = runDemandInterest({
    session: mismatchOne, memberId: 'm-mismatch', orgId: 'org-a', integrationKey: 'asana', surface: 'settings',
    recordDemandClick: () => new Promise((resolve) => { holdMismatch = resolve }),
    loadDemandHistory: async () => historyOk(),
  })
  for (let i = 0; i < 4; i += 1) await Promise.resolve()
  assert.equal(demandInterestState(mismatchTwo, 'org-a', 'asana', 'm-mismatch'), 'unconfirmed')
  const [[storedKey]] = mismatchStore.entries()
  mismatchStore.setItem(storedKey, JSON.stringify({ v: 1, id: newDemandKey('asana'), state: 'retryable' }))
  const mismatchClick = await runDemandInterest({
    session: mismatchTwo, memberId: 'm-mismatch', orgId: 'org-a', integrationKey: 'asana', surface: 'settings',
    recordDemandClick: async () => { throw new Error('must not POST when retryable id differs from cached pending id') },
    loadDemandHistory: async () => historyOk(),
  })
  assert.equal(mismatchClick.sent, false)
  holdMismatch({ ok: false, status: 503 })
  await mismatchRun
})
