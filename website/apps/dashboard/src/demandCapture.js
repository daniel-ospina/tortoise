// demandCapture.js — #3514 / #15900: the unavailable-tile interest client.
//
// The contract is the existing demand API (tortoise/demand.py,
// hosted_api.py): POST/GET /v1/data-sources/demand with the body
// {integration_key, action, surface} and the server-derived org_key. #15900
// pins every request to the SELECTED Organization with ?org_id=, requires
// server confirmation before claiming a save, and reconciles uncertain results
// by READING the same Organization's history — never by blind resubmission.
// The tile click itself is the interest signal; there is no second "Register
// interest" step.
//
// Kept pure (no React/DOM) so the request/receipt/session rules are
// node --test unit-tested without a bundler.

import { comingSoonTiles, CONNECTOR_KEY_TO_TILES, INTEGRATION_TILES } from './integrationsGrid.js'

const demandKeys = new Set(comingSoonTiles().map((tile) => tile.key))
// Rows for shipped keys are valid server facts too; they must not mark a read
// partial (only an unknown key or an unusable row does that).
const knownReadKeys = new Set([
  ...INTEGRATION_TILES.map((tile) => tile.key),
  ...Object.keys(CONNECTOR_KEY_TO_TILES),
])

//: The demand route, exactly as `hosted_api.py` mounts it.
export const DEMAND_PATH = '/v1/data-sources/demand'

//: The one action this client sends. A dismissal is not demand.
export const DEMAND_ACTION_CLICK = 'click'

export const DEMAND_SURFACE_WIZARD = 'wizard'
export const DEMAND_SURFACE_SETTINGS = 'settings'

//: Post-action state names (kept for the pure state helpers/tests).
export const DEMAND_IDLE = 'idle'
export const DEMAND_SENDING = 'sending'
export const DEMAND_RECORDED = 'recorded'
export const DEMAND_FAILED = 'failed'

export const DEMAND_RECORDED_LABEL = 'Interest recorded'
export const DEMAND_RECORDED_COPY = "We saved your Organization's interest."
export const DEMAND_HISTORY_PARTIAL_COPY = 'Some earlier requests may be missing.'
export const DEMAND_ACCESS_NO_ORG_COPY = 'Choose an Organization to show interest.'
export const DEMAND_ACCESS_SIGN_IN_COPY = 'Sign in again to show interest.'
export const DEMAND_ACCESS_FORBIDDEN_PREFIX = 'You need access to'

const REQUEST_TIMEOUT_MS = 10000

const trimOrg = (orgId) => (typeof orgId === 'string' ? orgId.trim() : '')
const validOrgKey = (value) => typeof value === 'string' && value.length > 0 && value === value.trim()
const positiveCount = (value) => Number.isSafeInteger(value) && value > 0

/**
 * The demand route PINNED to one Organization.
 *
 * Without ?org_id= the server resolves memberships[0] and a multi-membership
 * user records or reads the wrong Organization. No Organization means NO URL:
 * callers must not send the request at all.
 */
export function demandPath(orgId) {
  const id = trimOrg(orgId)
  if (!id) return ''
  return `${DEMAND_PATH}?org_id=${encodeURIComponent(id)}`
}

/** The pinned request body. `org_key` is absent BY DESIGN (server-derived). */
export function demandPayload(integrationKey, { surface = '', action = DEMAND_ACTION_CLICK } = {}) {
  if (typeof integrationKey !== 'string' || integrationKey.trim() === '') return null
  return { integration_key: integrationKey.trim(), action, surface: surface || '' }
}

/** A header-safe idempotency key for one (session, Organization, tile) pair. */
export function newDemandKey(integrationKey, { random } = {}) {
  const tail = typeof random === 'function'
    ? String(random())
    : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
  return `demand-${integrationKey}-${tail}`
}

/** Reuse the key minted for this Organization/tile within the session. */
export function demandKeyFor(store, integrationKey, { random } = {}) {
  if (store.has(integrationKey)) return store.get(integrationKey)
  const key = newDemandKey(integrationKey, { random })
  store.set(integrationKey, key)
  return key
}

export function demandInitialState() {
  return { status: DEMAND_IDLE, clickCount: null, replayed: false, status_http: null }
}

export function demandSending(state = demandInitialState()) {
  return { ...state, status: DEMAND_SENDING }
}

export function demandRecorded(state = demandInitialState(), outcome = {}) {
  const count = Number.isInteger(outcome.clickCount) ? outcome.clickCount : null
  return { ...state, status: DEMAND_RECORDED, clickCount: count, replayed: !!outcome.replayed, status_http: null }
}

export function demandFailed(state = demandInitialState(), outcome = {}) {
  return {
    ...state,
    status: DEMAND_FAILED,
    clickCount: null,
    replayed: false,
    status_http: Number.isInteger(outcome?.status) ? outcome.status : null,
  }
}

export function demandBusy(state) {
  return !!state && state.status === DEMAND_SENDING
}

/** Validate a write response before it can be called a save. */
export function readDemandWrite(response, integrationKey, { expectedOrgKey = null } = {}) {
  if (!response || typeof response !== 'object' || response.ok !== true) {
    return { ok: false, status: null, reason: 'unconfirmed response' }
  }
  if (!validOrgKey(response.org_key)) {
    return { ok: false, status: null, reason: 'invalid Organization receipt' }
  }
  if (expectedOrgKey && response.org_key !== expectedOrgKey) {
    return { ok: false, status: null, reason: 'response belongs to another Organization' }
  }
  const key = typeof integrationKey === 'string' ? integrationKey.trim() : ''
  if (typeof response.integration_key !== 'string' || response.integration_key !== key) {
    return { ok: false, status: null, reason: 'response names another integration' }
  }
  if (typeof response.replayed !== 'boolean') {
    return { ok: false, status: null, reason: 'response did not say whether it replayed' }
  }
  const count = response.click_count
  if (count != null && (!Number.isSafeInteger(count) || count < 0)) {
    return { ok: false, status: null, reason: 'invalid count' }
  }
  if (count === 0) {
    return { ok: false, status: null, reason: 'invalid count' }
  }
  return {
    ok: true,
    status: 200,
    integrationKey: response.integration_key,
    clickCount: Number.isInteger(count) ? count : null,
    replayed: response.replayed,
    orgKey: response.org_key,
    reason: null,
  }
}

async function requestWithDeadline(request, path, options, timeoutMs) {
  const limit = Number.isFinite(timeoutMs) && timeoutMs > 0 ? timeoutMs : REQUEST_TIMEOUT_MS
  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null
  let timer
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => {
      const err = new Error('request timed out')
      try { controller?.abort() } catch { /* abort is best-effort */ }
      reject(err)
    }, limit)
  })
  try {
    const call = request(path, controller ? { ...options, signal: controller.signal } : options)
    return await Promise.race([call, deadline])
  } finally {
    clearTimeout(timer)
  }
}

/** POST one click, pinned to orgId. NEVER throws and never fakes a save. */
export async function recordDemand({
  integrationKey, surface, idempotencyKey, orgId, request, expectedOrgKey = null, timeoutMs,
}) {
  const body = demandPayload(integrationKey, { surface })
  if (!body) return { ok: false, status: null, reason: 'no integration key' }
  const path = demandPath(orgId)
  if (!path) return { ok: false, status: null, reason: 'no organization selected' }
  if (typeof request !== 'function') return { ok: false, status: null, reason: 'no request seam' }
  try {
    const response = await requestWithDeadline(request, path, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Idempotency-Key': idempotencyKey,
      },
      body: JSON.stringify(body),
    }, timeoutMs)
    return readDemandWrite(response, body.integration_key, { expectedOrgKey })
  } catch (err) {
    return {
      ok: false,
      status: Number.isInteger(err?.status) ? err.status : null,
      reason: String((err && err.message) || 'request failed'),
    }
  }
}

/** Parse the GET history. Anything not valid shape is UNREADABLE, never empty. */
export function parseDemandRead(body) {
  if (!body || typeof body !== 'object' || body.ok !== true || !Array.isArray(body.demand)
    || !validOrgKey(body.org_key)) {
    return { ok: false, clicks: new Map(), partial: false, unreadable: true }
  }
  const clicks = new Map()
  let partial = body.truncated === true
  if (body.truncated !== undefined && typeof body.truncated !== 'boolean') partial = true
  for (const row of body.demand) {
    if (!row || typeof row !== 'object') { partial = true; continue }
    const key = row.integration_key
    const count = row.click_count
    if (!knownReadKeys.has(key) || !positiveCount(count)) { partial = true; continue }
    if (demandKeys.has(key)) clicks.set(key, count)
  }
  return { ok: true, clicks, partial, orgKey: body.org_key }
}

/** GET this Organization's recorded interest. NEVER throws. */
export async function readDemand({ orgId, request, timeoutMs, expectedOrgKey = null } = {}) {
  const path = demandPath(orgId)
  if (!path) {
    return {
      ok: false, status: null, clicks: new Map(), partial: false, unreadable: true,
      reason: 'no organization selected',
    }
  }
  if (typeof request !== 'function') {
    return {
      ok: false, status: null, clicks: new Map(), partial: false, unreadable: true,
      reason: 'no request seam',
    }
  }
  try {
    const response = await requestWithDeadline(request, path, { useSession: true }, timeoutMs)
    const parsed = parseDemandRead(response)
    if (!parsed.ok) {
      return {
        ok: false, status: 200, clicks: new Map(), partial: false, unreadable: true,
        reason: 'unreadable demand read',
      }
    }
    if (expectedOrgKey && parsed.orgKey !== expectedOrgKey) {
      return {
        ok: false, status: 200, clicks: new Map(), partial: false, unreadable: true,
        reason: 'response belongs to another Organization',
      }
    }
    return {
      ok: true, status: 200, clicks: parsed.clicks, partial: parsed.partial,
      orgKey: parsed.orgKey, unreadable: false, reason: null,
    }
  } catch (err) {
    return {
      ok: false,
      status: Number.isInteger(err?.status) ? err.status : null,
      clicks: new Map(),
      partial: false,
      unreadable: true,
      reason: String((err && err.message) || 'request failed'),
    }
  }
}

/** Whether an outcome has EARNED the recorded state. */
export function demandConfirmed(outcome, { integrationKey, clicks, orgKey } = {}) {
  if (!outcome || outcome.ok !== true) return false
  if (outcome.integrationKey && outcome.integrationKey !== integrationKey) return false
  if (orgKey && outcome.orgKey && orgKey !== outcome.orgKey) return false
  if (outcome.replayed !== true) return true
  if (positiveCount(outcome.clickCount)) return true
  const count = clicks && typeof clicks.get === 'function' ? clicks.get(integrationKey) : null
  return positiveCount(count)
}

/**
 * Session-scoped state shared by both pickers.
 *
 * Every Organization has its own keys, confirmations, access denial, history
 * and intents, so a late response for A can only settle A. Signing out creates
 * a fresh session (the App resets it on logout), so user state never crosses
 * accounts.
 */
export function createDemandSession() {
  const listeners = new Set()
  const session = {
    version: 0,
    seq: 0,
    signedOut: false,
    signedOutRequestId: 0,
    orgs: new Map(),
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
    notify() {
      session.version += 1
      for (const listener of [...listeners]) {
        try { listener() } catch { /* subscribers are render-only */ }
      }
    },
    nextRequestId() {
      session.seq += 1
      return session.seq
    },
  }
  return session
}

function ensureOrg(session, orgId) {
  let bucket = session.orgs.get(orgId)
  if (!bucket) {
    bucket = {
      keys: new Map(),
      confirmed: new Set(),
      denied: null,
      deniedRequestId: 0,
      orgKey: null,
      intents: new Map(),
      history: { status: 'idle', partial: false, clicks: new Set(), latestSeq: 0, promise: null },
    }
    session.orgs.set(orgId, bucket)
  }
  return bucket
}

/** Observable interest state for one tile in one Organization. */
export function demandInterestState(session, orgId, integrationKey) {
  const id = trimOrg(orgId)
  if (!id) return 'no-org'
  if (session.signedOut) return 'signed-out'
  const bucket = session.orgs.get(id)
  if (!bucket) return 'default'
  if (bucket.denied === 401) return 'signed-out'
  if (bucket.denied) return 'forbidden'
  if (bucket.confirmed.has(integrationKey)) return 'recorded'
  const intent = bucket.intents.get(integrationKey)
  if (intent && intent.status !== 'confirmed') return 'unconfirmed'
  return 'default'
}

export function demandAccessCopy(session, orgId, orgName = '') {
  const id = trimOrg(orgId)
  if (!id) return DEMAND_ACCESS_NO_ORG_COPY
  if (session.signedOut) return DEMAND_ACCESS_SIGN_IN_COPY
  const bucket = session.orgs.get(id)
  if (!bucket || !bucket.denied) return ''
  if (bucket.denied === 401) return DEMAND_ACCESS_SIGN_IN_COPY
  return `${DEMAND_ACCESS_FORBIDDEN_PREFIX} ${orgName || 'this Organization'} to show interest.`
}

export function demandUnconfirmedCopy(integrationName, orgName) {
  const integration = integrationName || 'this integration'
  const org = orgName || 'this Organization'
  return `We couldn\u2019t confirm interest in ${integration} for ${org}.`
}

export function demandInterestPending(session, orgId, integrationKey) {
  const id = trimOrg(orgId)
  if (!id) return false
  const bucket = session.orgs.get(id)
  if (!bucket) return false
  const intent = bucket.intents.get(integrationKey)
  return !!intent && intent.status === 'pending'
}

export function demandHistoryStatus(session, orgId) {
  const id = trimOrg(orgId)
  const bucket = id ? session.orgs.get(id) : null
  return {
    status: bucket ? bucket.history.status : 'idle',
    partial: !!bucket && (bucket.history.partial
      || bucket.history.status === 'partial' || bucket.history.status === 'unreadable'),
  }
}

function applyDenial(session, orgId, status, requestId) {
  if (status === 401) {
    if (requestId < session.signedOutRequestId) return
    session.signedOut = true
    session.signedOutRequestId = requestId
    for (const bucket of session.orgs.values()) {
      if (requestId < bucket.deniedRequestId) continue
      bucket.denied = 401
      bucket.deniedRequestId = Math.max(bucket.deniedRequestId, requestId)
      bucket.confirmed.clear()
      bucket.history.clicks.clear()
    }
    return
  }
  const bucket = ensureOrg(session, orgId)
  if (requestId < bucket.deniedRequestId) return
  bucket.denied = status
  bucket.deniedRequestId = Math.max(bucket.deniedRequestId, requestId)
  bucket.confirmed.clear()
  bucket.history.clicks.clear()
}

/**
 * GET one Organization's history (deduped while in flight). Positive rows
 * confirm only that Organization; a denial clears its confirmation and blocks
 * further writes until a newer successful read proves access again.
 */
export function refreshDemandHistory({ session, orgId, loadDemandHistory, timeoutMs }) {
  const id = trimOrg(orgId)
  if (!id || typeof loadDemandHistory !== 'function') return Promise.resolve(null)
  const bucket = ensureOrg(session, id)
  if (bucket.history.promise) return bucket.history.promise
  const seq = ++bucket.history.latestSeq
  const requestId = session.nextRequestId()
  bucket.history.status = 'loading'
  session.notify()
  const promise = (async () => {
    let result
    try {
      result = await loadDemandHistory({ orgId: id, timeoutMs })
    } catch (err) {
      result = {
        ok: false,
        status: Number.isInteger(err?.status) ? err.status : null,
        clicks: new Map(),
        partial: false,
        unreadable: true,
        reason: String((err && err.message) || 'request failed'),
      }
    }
    bucket.history.promise = null
    if (seq !== bucket.history.latestSeq) return result
    if (result && (result.status === 401 || result.status === 403)) {
      applyDenial(session, id, result.status, requestId)
      bucket.history.status = 'unreadable'
      bucket.history.partial = true
      bucket.history.clicks.clear()
      session.notify()
      return result
    }
    if (requestId <= Math.max(bucket.deniedRequestId, session.signedOutRequestId)) {
      session.notify()
      return result
    }
    if (bucket.denied && requestId > bucket.deniedRequestId) bucket.denied = null
    if (session.signedOut && requestId > session.signedOutRequestId) {
      session.signedOut = false
      for (const other of session.orgs.values()) {
        if (other.denied === 401) other.denied = null
      }
    }
    if (result && result.ok) {
      const orgKey = validOrgKey(result.orgKey) ? result.orgKey : null
      if (orgKey && bucket.orgKey && orgKey !== bucket.orgKey) {
        bucket.history.status = 'unreadable'
        bucket.history.partial = true
        session.notify()
        return result
      }
      if (orgKey && !bucket.orgKey) bucket.orgKey = orgKey
      const clicks = result.clicks instanceof Map ? result.clicks : new Map()
      for (const [key, count] of clicks) {
        if (!demandKeys.has(key) || !positiveCount(count)) continue
        bucket.history.clicks.add(key)
        bucket.confirmed.add(key)
        const intent = bucket.intents.get(key)
        if (intent) intent.status = 'confirmed'
      }
      bucket.history.status = result.partial ? 'partial' : 'ok'
      bucket.history.partial = !!result.partial
    } else {
      bucket.history.status = 'unreadable'
      bucket.history.partial = true
    }
    session.notify()
    return result
  })()
  bucket.history.promise = promise
  return promise
}

/**
 * The one-click action: combine overlapping clicks, POST once for the selected
 * Organization, and reconcile an uncertain answer by READING history. Never
 * sends a blind second POST.
 */
export async function runDemandInterest({
  session, orgId, integrationKey, surface, recordDemandClick, loadDemandHistory, timeoutMs,
}) {
  const id = trimOrg(orgId)
  const key = typeof integrationKey === 'string' ? integrationKey.trim() : ''
  if (!id || !key) return { sent: false, reason: 'no organization selected', confirmed: false }
  if (!session) return { sent: false, reason: 'no session', confirmed: false }
  const bucket = ensureOrg(session, id)
  if (session.signedOut || bucket.denied) {
    return { sent: false, reason: 'access denied', confirmed: false }
  }
  if (bucket.confirmed.has(key)) {
    return { sent: false, reason: 'already recorded', confirmed: true }
  }
  const existing = bucket.intents.get(key)
  if (existing) {
    if (existing.status !== 'pending' && typeof loadDemandHistory === 'function') {
      await refreshDemandHistory({ session, orgId: id, loadDemandHistory, timeoutMs })
    }
    return {
      sent: false,
      reason: existing.status === 'uncertain' ? 'reconciled' : 'combined',
      confirmed: bucket.confirmed.has(key),
    }
  }
  if (typeof recordDemandClick !== 'function') {
    return { sent: false, reason: 'no request seam', confirmed: false }
  }
  const idempotencyKey = demandKeyFor(bucket.keys, key)
  const requestId = session.nextRequestId()
  const intent = { status: 'pending', requestId }
  bucket.intents.set(key, intent)
  session.notify()
  let outcome
  try {
    outcome = await recordDemandClick({
      integrationKey: key,
      surface,
      idempotencyKey,
      orgId: id,
      expectedOrgKey: bucket.orgKey,
      timeoutMs,
    })
  } catch (err) {
    outcome = {
      ok: false,
      status: Number.isInteger(err?.status) ? err.status : null,
      reason: String((err && err.message) || 'request failed'),
    }
  }
  if (outcome && (outcome.status === 401 || outcome.status === 403)) {
    applyDenial(session, id, outcome.status, requestId)
    bucket.intents.delete(key)
    session.notify()
    return { sent: true, outcome, confirmed: false }
  }
  const blocked = session.signedOut || bucket.denied
    || requestId <= Math.max(bucket.deniedRequestId, session.signedOutRequestId)
  let confirmed = false
  if (!blocked && outcome && outcome.ok) {
    const expected = bucket.orgKey
    if (expected && outcome.orgKey && outcome.orgKey !== expected) {
      confirmed = false
    } else {
      if (!bucket.orgKey && validOrgKey(outcome.orgKey)) bucket.orgKey = outcome.orgKey
      confirmed = demandConfirmed(outcome, {
        integrationKey: key, clicks: bucket.history.clicks, orgKey: expected || null,
      })
    }
  }
  if (confirmed && !blocked) {
    bucket.confirmed.add(key)
    intent.status = 'confirmed'
    session.notify()
    return { sent: true, outcome, confirmed: true }
  }
  if (!blocked) {
    intent.status = 'uncertain'
    session.notify()
    if (typeof loadDemandHistory === 'function') {
      await refreshDemandHistory({ session, orgId: id, loadDemandHistory, timeoutMs })
    }
    confirmed = !session.signedOut && !bucket.denied && bucket.confirmed.has(key)
    if (confirmed) {
      intent.status = 'confirmed'
      session.notify()
    }
  }
  return { sent: true, outcome, confirmed }
}
