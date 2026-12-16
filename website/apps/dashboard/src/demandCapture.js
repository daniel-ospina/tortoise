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
// Organization history and this member's attempt are DIFFERENT facts. The
// GET aggregate is Organization-wide (a colleague's earlier click shows there),
// so it can display verified Organization interest and corroborate a fresh
// read — but it must never suppress this member's first intentional click.
// Attempt coordination is scoped to (signed-in member, Organization, tile) and
// persisted as a claim BEFORE the POST, across both pickers, tabs and reload:
// Web Locks (when present) serialise concurrent pages, and browser storage
// holds the claim id so a reload reuses the same identity and rechecks by
// reading only. The stored claim is coordination evidence only — never proof of
// authorization or of a confirmed save (only a server receipt or a fresh read
// ordered after the attempt may show "Interest recorded").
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

export const DEMAND_HISTORY_PARTIAL_COPY = 'Some earlier requests may be missing.'
export const DEMAND_ACCESS_NO_ORG_COPY = 'Choose an Organization to show interest.'
export const DEMAND_ACCESS_SIGN_IN_COPY = 'Sign in again to show interest.'
export const DEMAND_ACCESS_FORBIDDEN_PREFIX = 'You need access to'

export const DEMAND_ATTEMPT_STORAGE_PREFIX = 'tt_demand_attempt_v1:'

const REQUEST_TIMEOUT_MS = 10000

const trimOrg = (orgId) => (typeof orgId === 'string' ? orgId.trim() : '')
const validOrgKey = (value) => typeof value === 'string' && value.length > 0 && value === value.trim()
const positiveCount = (value) => Number.isSafeInteger(value) && value > 0
const validAttemptId = (value) => typeof value === 'string' && /^[A-Za-z0-9._-]{1,200}$/.test(value)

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

/** A header-safe idempotency key for one (member, Organization, tile) attempt. */
export function newDemandKey(integrationKey, { random } = {}) {
  const tail = typeof random === 'function'
    ? String(random())
    : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
  return `demand-${integrationKey}-${tail}`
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

/**
 * POST one click, pinned to orgId. NEVER throws and never fakes a save.
 * `received: true` records that an HTTP response arrived (a malformed receipt
 * may still have committed server-side, so it must be reconciled by a read).
 */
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
    const parsed = readDemandWrite(response, body.integration_key, { expectedOrgKey })
    return parsed.ok ? parsed : { ...parsed, received: true }
  } catch (err) {
    return {
      ok: false,
      status: Number.isInteger(err?.status) ? err.status : null,
      upstreamStatus: Number.isInteger(err?.upstreamStatus) ? err.upstreamStatus : null,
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

// ── Attempt coordination (member + Organization + tile) ───────────────

function hashText(text) {
  let h1 = 0x811c9dc5
  let h2 = 0x01000193
  const raw = String(text)
  for (let i = 0; i < raw.length; i += 1) {
    const c = raw.charCodeAt(i)
    h1 ^= c
    h1 = Math.imul(h1, 0x01000193)
    h2 = (Math.imul(h2 ^ c, 0x85ebca6b) + i) >>> 0
  }
  return `${(h1 >>> 0).toString(16).padStart(8, '0')}${(h2 >>> 0).toString(16).padStart(8, '0')}`
}

function memberScope(session, memberId) {
  const id = typeof memberId === 'string' ? memberId.trim() : ''
  // Scope only — the raw member id and Organization id never reach storage.
  return id ? `m:${hashText(id)}` : `s:${session.anonId}`
}

function attemptIdentity(session, memberId, orgId, integrationKey) {
  const scope = memberScope(session, memberId)
  const org = trimOrg(orgId)
  const digest = hashText(`${scope}\n${org}\n${integrationKey}`)
  return {
    attemptKey: `${scope}:${integrationKey}`,
    storageKey: `${DEMAND_ATTEMPT_STORAGE_PREFIX}${digest}`,
    lockName: `tt-demand-lock:${digest}`,
  }
}

function resolveStorage(session) {
  if (Object.prototype.hasOwnProperty.call(session, 'storage') && session.storage !== undefined) {
    return session.storage
  }
  try {
    return typeof localStorage !== 'undefined' ? localStorage : null
  } catch {
    return null
  }
}

function resolveLocks(session) {
  if (Object.prototype.hasOwnProperty.call(session, 'locks') && session.locks !== undefined) {
    return session.locks
  }
  try {
    return (typeof navigator !== 'undefined' && navigator.locks) || null
  } catch {
    return null
  }
}

function readStoredAttempt(session, storageKey) {
  const storage = resolveStorage(session)
  if (!storage) return null
  let raw
  try { raw = storage.getItem(storageKey) } catch { return null }
  if (!raw) return null
  let parsed
  try { parsed = JSON.parse(raw) } catch { return null }
  if (!parsed || typeof parsed !== 'object' || !validAttemptId(parsed.id)) return null
  const state = ['pending', 'uncertain', 'retryable', 'settled'].includes(parsed.state)
    ? parsed.state
    : 'pending'
  return { id: parsed.id, state }
}

function writeStoredAttempt(session, storageKey, id, state) {
  const storage = resolveStorage(session)
  if (!storage) {
    session.storageUnavailable = true
    return false
  }
  try {
    storage.setItem(storageKey, JSON.stringify({ v: 1, id, state }))
    return true
  } catch {
    session.storageUnavailable = true
    return false
  }
}

function withLocalLock(session, name, fn) {
  const prev = session.localLocks.get(name)
  let run
  if (!prev) {
    // Start synchronously: one click's claim/POST begins before the first
    // microtask, while a concurrent call still queues behind this one.
    try { run = Promise.resolve(fn()) } catch (err) { run = Promise.reject(err) }
  } else {
    run = prev.then(() => fn())
  }
  const tail = run.then(() => undefined, () => undefined)
  session.localLocks.set(name, tail)
  tail.then(() => {
    if (session.localLocks.get(name) === tail) session.localLocks.delete(name)
  })
  return run
}

async function withAttemptLock(session, name, fn) {
  const locks = resolveLocks(session)
  if (locks && typeof locks.request === 'function') {
    let ran = false
    let out
    try {
      out = await locks.request(name, async () => {
        ran = true
        try { return { ok: true, value: await fn() } } catch (error) { return { ok: false, error } }
      })
    } catch (err) {
      if (ran) throw err
      return withLocalLock(session, name, fn)
    }
    if (!out || out.ok !== true) throw (out && out.error) || new Error('attempt lock failed')
    return out.value
  }
  return withLocalLock(session, name, fn)
}

const ATTEMPT_RANK = { retryable: 1, pending: 2, uncertain: 3, settled: 4, confirmed: 5 }

function attemptRank(state) {
  return ATTEMPT_RANK[state] || 0
}

function ensureAttemptLoaded(session, bucket, identity, integrationKey) {
  const existing = bucket.attempts.get(identity.attemptKey)
  if (existing) {
    if (!existing.inflight && existing.state !== 'confirmed') {
      const stored = readStoredAttempt(session, identity.storageKey)
      if (stored) {
        const storedRank = attemptRank(stored.state)
        const existingRank = attemptRank(existing.state)
        // Cross-tab updates may advance state, resolve a sibling's idle `pending`
        // claim to `retryable` after a 429/401/403 refusal, or adopt a sibling
        // attempt while still `retryable`, without ever downgrading `uncertain`/`settled`.
        const resolvedPending = existing.state === 'pending' && stored.state === 'retryable' && stored.id === existing.id
        if (storedRank > existingRank || resolvedPending || (stored.id !== existing.id && existing.state === 'retryable')) {
          existing.id = stored.id
          existing.state = stored.state
          existing.persisted = true
        }
      }
    }
    return existing
  }
  const stored = readStoredAttempt(session, identity.storageKey)
  if (!stored) return null
  const attempt = {
    id: stored.id,
    state: stored.state,
    integrationKey,
    requestId: 0,
    persisted: true,
    inflight: null,
  }
  bucket.attempts.set(identity.attemptKey, attempt)
  return attempt
}

/**
 * Session-scoped state shared by both pickers.
 *
 * Every Organization has its own history, organization receipt, authority
 * denial and member attempts, so a late response for A can only settle A.
 * Signing out creates a fresh session (App resets it on logout), so user state
 * never crosses accounts; browser-storage keys are additionally hashed per
 * signed-in member + Organization + tile.
 */
export function createDemandSession({ storage, locks } = {}) {
  const listeners = new Set()
  const session = {
    version: 0,
    seq: 0,
    authoritySeq: 0,
    lastAuthOkSeq: 0,
    signedOut: false,
    signedOutRequestId: 0,
    orgs: new Map(),
    anonId: `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`,
    localLocks: new Map(),
    storageUnavailable: false,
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
  if (storage !== undefined) session.storage = storage
  if (locks !== undefined) session.locks = locks
  return session
}

function ensureOrg(session, orgId) {
  let bucket = session.orgs.get(orgId)
  if (!bucket) {
    bucket = {
      denied: null,
      deniedRequestId: 0,
      authoritySeq: 0,
      lastAuthOkSeq: 0,
      orgKey: null,
      attempts: new Map(),
      activeAttempts: new Map(),
      history: {
        status: 'idle',
        partial: false,
        clicks: new Set(),
        latestSeq: 0,
        startedRequestId: 0,
        promise: null,
      },
    }
    session.orgs.set(orgId, bucket)
  }
  return bucket
}

/** Observable interest state for one tile in one Organization. */
export function demandInterestState(session, orgId, integrationKey, memberId = '') {
  const id = trimOrg(orgId)
  if (!id) return 'no-org'
  if (session.signedOut) return 'signed-out'
  const bucket = session.orgs.get(id)
  if (bucket) {
    if (bucket.denied === 401) return 'signed-out'
    if (bucket.denied) return 'forbidden'
    if (bucket.history.clicks.has(integrationKey)) return 'recorded'
  }
  const identity = attemptIdentity(session, memberId, id, integrationKey)
  const bucketForAttempt = bucket || null
  const attempt = bucketForAttempt
    ? (ensureAttemptLoaded(session, bucketForAttempt, identity, integrationKey) || bucketForAttempt.attempts.get(identity.attemptKey))
    : readStoredAttempt(session, identity.storageKey)
  if (attempt) {
    if (attempt.state === 'confirmed') return 'recorded'
    if (attempt.state === 'pending') return attempt.inflight ? 'default' : 'unconfirmed'
    if (attempt.state === 'uncertain' || attempt.state === 'settled' || attempt.state === 'retryable') {
      return 'unconfirmed'
    }
  }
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

export function demandRecordedCopy(integrationName, orgName = '') {
  const integration = typeof integrationName === 'string' && integrationName.trim()
    ? integrationName.trim()
    : 'this integration'
  const org = typeof orgName === 'string' ? orgName.trim() : ''
  return org ? `Interest recorded for ${integration} (${org}).` : `Interest recorded for ${integration}.`
}

export function demandUnconfirmedCopy(integrationName, orgName) {
  const integration = integrationName || 'this integration'
  const org = orgName || 'this Organization'
  return `We couldn\u2019t confirm interest in ${integration} for ${org}.`
}

export function demandInterestPending(session, orgId, integrationKey, memberId = '') {
  const id = trimOrg(orgId)
  if (!id) return false
  const bucket = session.orgs.get(id)
  if (!bucket) return false
  const identity = attemptIdentity(session, memberId, id, integrationKey)
  if ((bucket.activeAttempts.get(identity.attemptKey) || 0) > 0) return true
  const attempt = bucket.attempts.get(identity.attemptKey)
    || ensureAttemptLoaded(session, bucket, identity, integrationKey)
  return !!attempt && attempt.state === 'pending' && !!attempt.inflight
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

function settledHistoryStatus(session, bucket) {
  if (session.signedOut || bucket.denied) return 'unreadable'
  const h = bucket.history
  if (h.partial) return 'partial'
  if (bucket.orgKey || h.clicks.size > 0) return 'ok'
  return 'idle'
}

function recordAuthoritySuccess(session, bucket, requestId) {
  session.authoritySeq = Math.max(session.authoritySeq, requestId)
  session.lastAuthOkSeq = Math.max(session.lastAuthOkSeq, requestId)
  bucket.lastAuthOkSeq = Math.max(bucket.lastAuthOkSeq, requestId)
  if (!bucket.denied || requestId > bucket.deniedRequestId) {
    bucket.authoritySeq = Math.max(bucket.authoritySeq, requestId)
    bucket.denied = null
  }
  if (session.signedOut && requestId > session.signedOutRequestId) {
    session.signedOut = false
    for (const other of session.orgs.values()) {
      if (other.denied === 401 && requestId >= other.deniedRequestId) {
        other.authoritySeq = Math.max(other.authoritySeq, requestId)
        other.lastAuthOkSeq = Math.max(other.lastAuthOkSeq, requestId)
        other.denied = null
      }
    }
  }
}

function confirmCorroboratedAttempt(session, bucket, identity, attempt, key, fresh, afterRequestId) {
  const corroborated = !!fresh && fresh.valid && fresh.requestId > afterRequestId
    && fresh.result && fresh.result.ok
    && fresh.result.clicks instanceof Map
    && positiveCount(fresh.result.clicks.get(key))
  if (!corroborated || session.signedOut || bucket.denied) return false
  attempt.state = 'confirmed'
  writeStoredAttempt(session, identity.storageKey, attempt.id, 'settled')
  session.notify()
  return true
}

/**
 * Apply a denial unless a NEWER authority decision already won. A denial hides
 * earlier confirmations (state precedence) but preserves already admitted
 * history rows — a late denial never erases the server's recorded rows.
 */
function applyDenial(session, orgId, status, requestId) {
  if (status === 401) {
    if (requestId < Math.max(session.signedOutRequestId, session.lastAuthOkSeq)) return false
    session.authoritySeq = Math.max(session.authoritySeq, requestId)
    session.signedOut = true
    session.signedOutRequestId = requestId
    return true
  }
  const bucket = ensureOrg(session, orgId)
  if (requestId < Math.max(bucket.deniedRequestId, bucket.lastAuthOkSeq)) return false
  bucket.authoritySeq = Math.max(bucket.authoritySeq, requestId)
  bucket.denied = status
  bucket.deniedRequestId = Math.max(bucket.deniedRequestId, requestId)
  return true
}

function applyHistoryResult(session, orgId, bucket, result, requestId, apply) {
  const h = bucket.history
  if (!apply) return { applied: false, valid: false }
  if (result && (result.status === 401 || result.status === 403)) {
    const applied = applyDenial(session, orgId, result.status, requestId)
    if (!applied) {
      if (h.status === 'loading') h.status = settledHistoryStatus(session, bucket)
      return { applied: false, valid: false }
    }
    h.status = 'unreadable'
    h.partial = true
    return { applied: true, valid: false }
  }
  if ((bucket.denied && requestId <= bucket.deniedRequestId)
    || (session.signedOut && requestId <= session.signedOutRequestId)) {
    // A stale read never restores authority over a newer 401/403 denial.
    if (h.status === 'loading') h.status = settledHistoryStatus(session, bucket)
    return { applied: false, valid: false }
  }
  if (result && result.ok) {
    const orgKey = validOrgKey(result.orgKey) ? result.orgKey : null
    if (!orgKey || (bucket.orgKey && orgKey !== bucket.orgKey)) {
      // A malformed or wrong-Organization receipt is NOT current valid authority.
      h.status = 'unreadable'
      h.partial = true
      return { applied: true, valid: false }
    }
    recordAuthoritySuccess(session, bucket, requestId)
    if (!bucket.orgKey) bucket.orgKey = orgKey
    const clicks = result.clicks instanceof Map ? result.clicks : new Map()
    for (const [key, count] of clicks) {
      if (!demandKeys.has(key) || !positiveCount(count)) continue
      h.clicks.add(key)
    }
    h.status = result.partial ? 'partial' : 'ok'
    h.partial = !!result.partial
    return { applied: true, valid: true }
  }
  // Failed, malformed or unreadable: keep access denied, keep admitted rows.
  h.status = 'unreadable'
  h.partial = true
  return { applied: true, valid: false }
}

function refreshDemandHistoryInternal({
  session, orgId, loadDemandHistory, timeoutMs, force = false, afterRequestId = 0,
}) {
  const id = trimOrg(orgId)
  if (!session || !id || typeof loadDemandHistory !== 'function') {
    return Promise.resolve({ result: null, applied: false, valid: false, requestId: 0 })
  }
  const bucket = ensureOrg(session, id)
  const h = bucket.history
  if (!force && h.promise) {
    // A read already ORDERED AFTER the attempt is as fresh as a new one.
    if (!afterRequestId || h.startedRequestId > afterRequestId) return h.promise
  }
  const seq = ++h.latestSeq
  const requestId = session.nextRequestId()
  h.startedRequestId = requestId
  h.status = 'loading'
  session.notify()
  let promise
  promise = (async () => {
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
    if (seq !== h.latestSeq) {
      // A newer read superseded this one — never apply its result.
      return { result, applied: false, valid: false, requestId }
    }
    const outcome = applyHistoryResult(session, id, bucket, result, requestId, true)
    if (h.promise === promise) h.promise = null
    session.notify()
    return { result, applied: outcome.applied, valid: outcome.valid, requestId }
  })()
  h.promise = promise
  return promise
}

/**
 * GET one Organization's history (deduped while in flight). A read requested
 * after an attempt (afterRequestId) replaces any pre-attempt in-flight read so
 * a pre-click empty read can never be reused as verification.
 */
export function refreshDemandHistory({
  session, orgId, loadDemandHistory, timeoutMs, force = false, afterRequestId = 0,
}) {
  return refreshDemandHistoryInternal({
    session, orgId, loadDemandHistory, timeoutMs, force, afterRequestId,
  }).then((out) => out.result)
}

function outcomeIsRetryable(outcome) {
  if (!outcome || typeof outcome !== 'object') return false
  const status = outcome.status
  if (status === 429 || outcome.upstreamStatus === 429) return true
  return Number.isInteger(status) && status >= 400 && status < 500
    && status !== 401 && status !== 403
}

/**
 * The one-click action: combine overlapping clicks, POST once for the selected
 * Organization, and reconcile an uncertain answer by READING history — always
 * a FRESH read ordered after the attempt, never a blind second POST.
 */
export async function runDemandInterest({
  session, orgId, memberId = '', integrationKey, surface, recordDemandClick, loadDemandHistory, timeoutMs,
}) {
  const id = trimOrg(orgId)
  const key = typeof integrationKey === 'string' ? integrationKey.trim() : ''
  if (!id || !key) return { sent: false, reason: 'no organization selected', confirmed: false }
  if (!session) return { sent: false, reason: 'no session', confirmed: false }
  const bucket = ensureOrg(session, id)
  const identity = attemptIdentity(session, memberId, id, key)

  // Overlapping same-session clicks combine into the attempt already in flight.
  const existing = ensureAttemptLoaded(session, bucket, identity, key)
  if (existing && existing.inflight) {
    await existing.inflight.catch(() => {})
    return {
      sent: false,
      reason: existing.state === 'confirmed' ? 'already recorded' : 'combined',
      confirmed: existing.state === 'confirmed',
    }
  }
  if (existing && existing.state === 'confirmed' && !bucket.denied && !session.signedOut) {
    return { sent: false, reason: 'already recorded', confirmed: true }
  }

  bucket.activeAttempts.set(identity.attemptKey, (bucket.activeAttempts.get(identity.attemptKey) || 0) + 1)
  try {
    if (session.signedOut || bucket.denied) {
      // A denied click may open the information dialog, never write without
      // authorization. Re-read to see whether current valid authority returns;
      // only a valid read restores, and this invocation writes nothing on the
      // denial path itself.
      if (typeof loadDemandHistory === 'function') {
        await refreshDemandHistoryInternal({
          session, orgId: id, loadDemandHistory, timeoutMs, force: true,
        })
      }
      if (session.signedOut || bucket.denied) {
        return { sent: false, reason: 'access denied', confirmed: false }
      }
      // Authority was restored by that valid read. This click only observed the
      // recovery; the next intentional click claim/sends normally.
      return { sent: false, reason: 'authority restored', confirmed: false }
    }

    let result = { sent: false, reason: 'not started', confirmed: false }
    await withAttemptLock(session, identity.lockName, async () => {
      if (session.signedOut || bucket.denied) {
        result = { sent: false, reason: 'access denied', confirmed: false }
        return
      }
      let attempt = ensureAttemptLoaded(session, bucket, identity, key)
      if (attempt && attempt.state === 'confirmed') {
        result = { sent: false, reason: 'already recorded', confirmed: true }
        return
      }
      if (attempt && ['pending', 'uncertain', 'settled'].includes(attempt.state)) {
        // Existing claim from another tab, an earlier reload or a prior uncertain
        // outcome: recheck by reading ONLY, ordered after the attempt. Never POST.
        let fresh = null
        if (typeof loadDemandHistory === 'function') {
          fresh = await refreshDemandHistoryInternal({
            session, orgId: id, loadDemandHistory, timeoutMs, force: true,
            afterRequestId: attempt.requestId || 0,
          })
        }
        const corroborated = confirmCorroboratedAttempt(
          session, bucket, identity, attempt, key, fresh, attempt.requestId || 0,
        )
        result = { sent: false, reason: corroborated ? 'reconciled' : 'combined', confirmed: corroborated }
        return
      }

      if (typeof recordDemandClick !== 'function') {
        result = { sent: false, reason: 'no request seam', confirmed: false }
        return
      }

      // No claim yet, or an explicit retryable refusal (429 / other 4xx / denial)
      // whose request was never written: claim BEFORE sending, preserving the
      // same idempotency key across retries of that attempt.
      let finishInflight
      const inflight = new Promise((resolve) => { finishInflight = resolve })
      if (!attempt) {
        attempt = {
          id: newDemandKey(key),
          state: 'pending',
          integrationKey: key,
          requestId: 0,
          persisted: false,
          inflight,
        }
        bucket.attempts.set(identity.attemptKey, attempt)
      } else {
        attempt.state = 'pending'
        attempt.inflight = inflight
      }
      const requestId = session.nextRequestId()
      attempt.requestId = requestId

      try {
        attempt.persisted = writeStoredAttempt(session, identity.storageKey, attempt.id, 'pending')
          || attempt.persisted
        // (writeStoredAttempt returns false when storage is unavailable; the memory
        // attempt still coordinates this live page and the claim id is retained.)
        session.notify()

        let outcome
        try {
          outcome = await recordDemandClick({
            integrationKey: key,
            surface,
            idempotencyKey: attempt.id,
            orgId: id,
            expectedOrgKey: bucket.orgKey,
            timeoutMs,
          })
        } catch (err) {
          outcome = {
            ok: false,
            status: Number.isInteger(err?.status) ? err.status : null,
            upstreamStatus: Number.isInteger(err?.upstreamStatus) ? err.upstreamStatus : null,
            reason: String((err && err.message) || 'request failed'),
          }
        }

        if (outcome && (outcome.status === 401 || outcome.status === 403)) {
          applyDenial(session, id, outcome.status, requestId)
          attempt.state = 'retryable'
          writeStoredAttempt(session, identity.storageKey, attempt.id, 'retryable')
          session.notify()
          result = { sent: true, outcome, confirmed: false }
          return
        }

        const expected = bucket.orgKey
        let confirmed = false
        let uncertain = false
        if (outcome && outcome.ok) {
          if (expected && outcome.orgKey && outcome.orgKey !== expected) {
            uncertain = true
          } else if (!expected && validOrgKey(outcome.orgKey)) {
            bucket.orgKey = outcome.orgKey
          }
          if (!uncertain && outcome.replayed === false) {
            confirmed = demandConfirmed(outcome, { integrationKey: key, orgKey: expected || null })
            if (confirmed) {
              if (!bucket.orgKey && validOrgKey(outcome.orgKey)) bucket.orgKey = outcome.orgKey
            } else {
              uncertain = true
            }
          } else if (!uncertain && outcome.replayed === true && positiveCount(outcome.clickCount)) {
            confirmed = true
          } else if (!uncertain) {
            // A replay with no count (or an unverifiable receipt) needs a FRESH
            // read ordered after this attempt — never a pre-attempt empty read.
            uncertain = true
          }
        } else if (outcomeIsRetryable(outcome)) {
          // Definite refusal before any write (rate/cardinality caps, 4xx):
          // preserve the attempt identity so the next intentional click retries
          // safely instead of minting a second key.
          attempt.state = 'retryable'
          writeStoredAttempt(session, identity.storageKey, attempt.id, 'retryable')
          session.notify()
          result = { sent: true, outcome, confirmed: false }
          return
        } else {
          // 5xx, timeout, transport error or a malformed 2xx receipt: the write
          // may have committed. Reconcile by reading only.
          uncertain = true
        }

        if (confirmed) {
          recordAuthoritySuccess(session, bucket, requestId)
          attempt.state = 'confirmed'
          writeStoredAttempt(session, identity.storageKey, attempt.id, 'settled')
          session.notify()
          result = { sent: true, outcome, confirmed: true }
          return
        }
        if (uncertain) {
          attempt.state = 'uncertain'
          writeStoredAttempt(session, identity.storageKey, attempt.id, 'uncertain')
          session.notify()
          if (typeof loadDemandHistory === 'function') {
            const fresh = await refreshDemandHistoryInternal({
              session, orgId: id, loadDemandHistory, timeoutMs, force: true,
              afterRequestId: requestId,
            })
            if (confirmCorroboratedAttempt(session, bucket, identity, attempt, key, fresh, requestId)) {
              confirmed = true
            }
          }
          result = { sent: true, outcome, confirmed }
          return
        }
        result = { sent: true, outcome, confirmed: false }
      } finally {
        attempt.inflight = null
        finishInflight()
      }
    })
    return result
  } finally {
    const next = (bucket.activeAttempts.get(identity.attemptKey) || 1) - 1
    if (next <= 0) bucket.activeAttempts.delete(identity.attemptKey)
    else bucket.activeAttempts.set(identity.attemptKey, next)
    session.notify()
  }
}
