export class WorkspaceApiError extends Error {
  constructor(message, { status = 500, detail = null } = {}) {
    super(message)
    this.name = 'WorkspaceApiError'
    this.status = status
    this.detail = detail
  }
}

function normalizeGraphParam(graphId) {
  if (typeof graphId !== 'string') return null
  const trimmed = graphId.trim()
  if (!trimmed || trimmed === 'default') return null
  return trimmed
}

const DEFAULT_FETCH = (...args) => globalThis.fetch(...args)
const DEFAULT_CACHE_TTL_MS = 20_000

// Cross-instance GET cache keyed by org/graph scope + fetch impl + URL.
// MapView can recreate the api instance on a graph/org change, so the cache
// lives here rather than on one instance. A mutation advances the scope
// generation and drops both cached and in-flight entries so a stale response
// can never be reused or written back after a write.
const _getCache = new Map()
const _getInflight = new Map()
const _scopeGenerations = new Map()
const _activeScopeByFetch = new Map()
const _fetchIds = new WeakMap()
let _nextFetchId = 1

function fetchIdFor(fn) {
  if (typeof fn !== 'function') return 0
  let id = _fetchIds.get(fn)
  if (!id) {
    id = _nextFetchId++
    _fetchIds.set(fn, id)
  }
  return id
}

function scopePrefix(orgKey) {
  return `${encodeURIComponent(String(orgKey ?? ''))}\u0000`
}

function scopeGeneration(orgKey) {
  return _scopeGenerations.get(orgKey) ?? 0
}

function bumpScopeGeneration(orgKey) {
  _scopeGenerations.set(orgKey, scopeGeneration(orgKey) + 1)
}

function invalidateScope(orgKey) {
  bumpScopeGeneration(orgKey)
  const prefix = scopePrefix(orgKey)
  for (const key of [..._getCache.keys()]) {
    if (key.startsWith(prefix)) _getCache.delete(key)
  }
  for (const key of [..._getInflight.keys()]) {
    if (key.startsWith(prefix)) _getInflight.delete(key)
  }
}

export function clearWorkspaceApiCache({ orgId = '' } = {}) {
  invalidateScope(String(orgId ?? ''))
}

export function createWorkspaceApi({
  orgId,
  graphId = null,
  fetchImpl = null,
  cacheTtlMs = DEFAULT_CACHE_TTL_MS,
} = {}) {
  const doFetch = fetchImpl || DEFAULT_FETCH
  const scopedGraph = normalizeGraphParam(graphId)
  const orgKey = String(orgId ?? '')
  const fetchKey = fetchIdFor(doFetch)
  const ttlMs = Number.isFinite(cacheTtlMs) ? Math.max(0, cacheTtlMs) : DEFAULT_CACHE_TTL_MS
  const scopeKey = `${orgKey}\u0000${scopedGraph || ''}`
  const previousScope = _activeScopeByFetch.get(fetchKey)
  if (previousScope && previousScope.scopeKey !== scopeKey) {
    // Scope switch: drop both the scope we left and any old entries for the
    // scope we are entering, so switching back inside the TTL refetches.
    invalidateScope(previousScope.orgKey)
    invalidateScope(orgKey)
  }
  _activeScopeByFetch.set(fetchKey, { scopeKey, orgKey })

  function buildUrl(path, extraParams = {}) {
    const params = new URLSearchParams()
    if (orgId) params.set('org_id', String(orgId))
    if (scopedGraph) params.set('graph_id', scopedGraph)
    for (const [k, v] of Object.entries(extraParams)) {
      if (v !== undefined && v !== null && v !== '') {
        params.set(k, String(v))
      }
    }
    const qs = params.toString()
    return `/api/v1${path}${qs ? `?${qs}` : ''}`
  }

  function cacheKeyFor(url) {
    const graphKey = encodeURIComponent(scopedGraph || '')
    return `${scopePrefix(orgKey)}${graphKey}\u0000${fetchKey}\u0000${url}`
  }

  async function performRequest(url, init) {
    const res = await doFetch(url, init)
    let data = null
    try {
      data = await res.json()
    } catch {
      data = null
    }
    if (!res.ok) {
      const msg =
        (data && (data.detail?.message || (typeof data.detail === 'string' ? data.detail : null) || data.message || data.error)) ||
        `Request failed (${res.status})`
      throw new WorkspaceApiError(msg, { status: res.status, detail: data?.detail || null })
    }
    return data
  }

  async function requestJson(path, { method = 'GET', params = {}, body = undefined, noCache = false } = {}) {
    const headers = {}
    const init = { method, credentials: 'same-origin', headers }
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json'
      const payload =
        scopedGraph && body && typeof body === 'object' && !body.graph_id
          ? { ...body, graph_id: scopedGraph }
          : body
      init.body = JSON.stringify(payload)
    }
    const url = buildUrl(path, params)
    const upperMethod = String(method || 'GET').toUpperCase()
    if (upperMethod !== 'GET') {
      // Invalidate before and after the write so concurrent reads cannot
      // populate the cache with pre-mutation data and never serve it after.
      invalidateScope(orgKey)
      try {
        return await performRequest(url, init)
      } finally {
        invalidateScope(orgKey)
      }
    }
    if (ttlMs <= 0 || noCache) {
      // Coalesce identical concurrent GETs even when cross-request reuse is
      // disabled (the live-refreshing Spine read uses this path).
      const key = cacheKeyFor(url)
      const existing = _getInflight.get(key)
      if (existing) return existing
      const promise = performRequest(url, init).finally(() => {
        if (_getInflight.get(key) === promise) _getInflight.delete(key)
      })
      _getInflight.set(key, promise)
      return promise
    }
    const key = cacheKeyFor(url)
    const inflight = _getInflight.get(key)
    if (inflight) return inflight
    const now = Date.now()
    const cached = _getCache.get(key)
    if (cached) {
      if (cached.expiresAt > now) return cached.promise
      _getCache.delete(key)
    }
    const generation = scopeGeneration(orgKey)
    const dropOwnEntry = () => {
      if (_getCache.get(key)?.promise === promise) _getCache.delete(key)
    }
    const promise = performRequest(url, init).then(
      (data) => {
        // A mutation that started after this GET must not leave stale data.
        if (scopeGeneration(orgKey) !== generation) dropOwnEntry()
        return data
      },
      (err) => {
        dropOwnEntry()
        throw err
      },
    ).finally(() => {
      if (_getInflight.get(key) === promise) _getInflight.delete(key)
    })
    _getCache.set(key, { promise, expiresAt: now + ttlMs })
    _getInflight.set(key, promise)
    return promise
  }

  return {
    clearCache: () => invalidateScope(orgKey),
    listGoals: ({
      includeDrafts = true,
      includeCompleted = false,
      product = null,
      segment = null,
      owner = null,
      lifecycle = null,
    } = {}) =>
      requestJson('/sense-making/goals', {
        params: {
          include_drafts: includeDrafts ? 'true' : 'false',
          include_completed: includeCompleted ? 'true' : undefined,
          product,
          segment,
          owner,
          lifecycle,
        },
      }),
    createGoal: (body) => requestJson('/sense-making/goals', { method: 'POST', body }),
    getGoalCascade: (goalId, depth = 2) =>
      requestJson(`/sense-making/goals/${encodeURIComponent(goalId)}`, {
        params: { depth, include_drafts: 'true' },
      }),
    getGoalWorkItems: (
      goalId,
      {
        openLimit = 5,
        openOffset = 0,
        closedLimit = 5,
        closedOffset = 0,
        includeDrafts = false,
      } = {},
    ) =>
      requestJson(`/sense-making/goals/${encodeURIComponent(goalId)}/work`, {
        params: {
          open_limit: openLimit,
          open_offset: openOffset,
          closed_limit: closedLimit,
          closed_offset: closedOffset,
          include_drafts: includeDrafts ? 'true' : undefined,
        },
      }),
    getPeopleGoals: ({
      personId = null,
      product = null,
      segment = null,
      owner = null,
      lifecycle = null,
      includeDrafts = false,
      includeCompleted = false,
      limit = 100,
      workLimit = 5,
      workOffset = 0,
    } = {}) =>
      requestJson('/sense-making/people', {
        params: {
          person_id: personId || undefined,
          product,
          segment,
          owner,
          lifecycle,
          include_drafts: includeDrafts ? 'true' : undefined,
          include_completed: includeCompleted ? 'true' : undefined,
          limit,
          work_limit: workLimit,
          work_offset: workOffset,
        },
      }),
    getWorkCascade: ({
      groupBy = 'goal',
      view = 'cascade',
      parentId = null,
      parentLayer = null,
      product = null,
      segment = null,
      owner = null,
      lifecycle = null,
      includeDrafts = false,
      includeCompleted = false,
      limit = 50,
      offset = 0,
      unlinkedLimit = 25,
      unlinkedOffset = 0,
    } = {}) =>
      requestJson('/sense-making/work', {
        params: {
          group_by: groupBy,
          view: view && view !== 'cascade' ? view : undefined,
          parent_id: parentId,
          parent_layer: parentLayer || undefined,
          product,
          segment,
          owner,
          lifecycle,
          include_drafts: includeDrafts ? 'true' : undefined,
          include_completed: includeCompleted ? 'true' : undefined,
          limit,
          offset,
          unlinked_limit: unlinkedLimit,
          unlinked_offset: unlinkedOffset,
        },
      }),
    getFocusOptions: ({ includeDrafts = false } = {}) =>
      requestJson('/sense-making/focus-options', {
        params: {
          include_drafts: includeDrafts ? 'true' : 'false',
        },
      }),
    getBusinessSpine: ({
      goalId = null,
      q = null,
      stage = null,
      contestedOnly = false,
      product = null,
      segment = null,
      owner = null,
      lifecycle = null,
      includeDrafts = false,
      limit = 200,
      offset = 0,
    } = {}) =>
      requestJson('/sense-making/spine', {
        // Spine is a live view: website-seed completion and the explicit
        // Refresh Business Spine action expect the next read to hit the API.
        // Keep concurrent in-flight dedupe, but no post-resolve TTL reuse.
        noCache: true,
        params: {
          goal_id: goalId,
          q,
          stage,
          contested_only: contestedOnly ? 'true' : undefined,
          product,
          segment,
          owner,
          lifecycle,
          include_drafts: includeDrafts ? 'true' : undefined,
          limit,
          offset,
        },
      }),
    getReconciliationInbox: ({ kind, showAll = false } = {}) =>
      requestJson('/reconciliation/inbox', {
        noCache: true,
        params: { kind, ...(showAll ? { show_all: true } : { limit: 5 }) },
      }),
    submitReconciliationFeedback: (body) =>
      requestJson('/reconciliation/feedback', { method: 'POST', body }),
    approveSupersession: (transitionId, body = {}) =>
      requestJson(`/sense-making/supersessions/${encodeURIComponent(transitionId)}/approve`, {
        method: 'POST',
        body,
      }),
    rejectSupersession: (transitionId, body = {}) =>
      requestJson(`/sense-making/supersessions/${encodeURIComponent(transitionId)}/reject`, {
        method: 'POST',
        body,
      }),
    restoreSupersession: (entityId, body = {}) =>
      requestJson(`/sense-making/supersessions/${encodeURIComponent(entityId)}/restore`, {
        method: 'POST',
        body,
      }),
    getCanonicalDriftQueue: ({ limit = 50 } = {}) =>
      requestJson('/sense-making/drift', {
        params: { limit },
      }),
    writebackCanonicalDrift: (entityId, body = {}) =>
      requestJson(`/sense-making/drift/${encodeURIComponent(entityId)}/writeback`, {
        method: 'POST',
        body,
      }),
    snoozeCanonicalDrift: (entityId, body = {}) =>
      requestJson(`/sense-making/drift/${encodeURIComponent(entityId)}/snooze`, {
        method: 'POST',
        body,
      }),
    dismissCanonicalDrift: (entityId, body = {}) =>
      requestJson(`/sense-making/drift/${encodeURIComponent(entityId)}/dismiss`, {
        method: 'POST',
        body,
      }),
    restoreCanonicalDrift: (entityId, body = {}) =>
      requestJson(`/sense-making/drift/${encodeURIComponent(entityId)}/restore`, {
        method: 'POST',
        body,
      }),
    getClarifyQueue: ({ limit = 5, includeSnoozed = false } = {}) =>
      requestJson('/sense-making/clarify', {
        params: {
          limit,
          include_snoozed: includeSnoozed ? 'true' : 'false',
        },
      }),
    batchAcceptClarify: ({ itemIds = null, minConfidence = 0.85 } = {}) =>
      requestJson('/sense-making/clarify/batch-accept', {
        method: 'POST',
        body: {
          item_ids: Array.isArray(itemIds) ? itemIds : null,
          min_confidence: minConfidence,
        },
      }),
    snoozeClarifyItem: (itemId, { days = 14, mute = false } = {}) =>
      requestJson(`/sense-making/clarify/${encodeURIComponent(itemId)}/snooze`, {
        method: 'POST',
        body: { days, mute },
      }),
    dismissClarifyItem: (itemId, body = {}) =>
      requestJson(`/sense-making/clarify/${encodeURIComponent(itemId)}/dismiss`, {
        method: 'POST',
        body,
      }),
    resolveEntityHoldMerge: (itemId, body = {}) =>
      requestJson(`/sense-making/entity-holds/${encodeURIComponent(itemId)}/merge`, {
        method: 'POST',
        body,
      }),
    resolveEntityHoldKeepSeparate: (itemId, body = {}) =>
      requestJson(`/sense-making/entity-holds/${encodeURIComponent(itemId)}/keep-separate`, {
        method: 'POST',
        body,
      }),
    unmergeEntity: (entityId, body = {}) =>
      requestJson(`/sense-making/entities/${encodeURIComponent(entityId)}/unmerge`, {
        method: 'POST',
        body,
      }),
    listDecisions: ({
      includeLoggedNotes = false,
      product = null,
      segment = null,
      owner = null,
      lifecycle = null,
    } = {}) =>
      requestJson('/sense-making/decisions', {
        params: {
          include_logged_notes: includeLoggedNotes ? 'true' : 'false',
          product,
          segment,
          owner,
          lifecycle,
        },
      }),
    getDecisionGraph: (decisionId) =>
      requestJson(`/sense-making/decisions/${encodeURIComponent(decisionId)}`),
    getEntityHistory: (entityId) =>
      requestJson(`/sense-making/entities/${encodeURIComponent(entityId)}/history`),
    getModelBlueprint: ({ includeEmpty = false, includeDrafts = true } = {}) =>
      requestJson('/sense-making/model/blueprint', {
        params: {
          include_empty: includeEmpty ? 'true' : 'false',
          include_drafts: includeDrafts ? 'true' : 'false',
        },
      }),
    getModelKindInstances: (kindSlug, { limit = 40, offset = 0, includeDrafts = true } = {}) =>
      requestJson(`/sense-making/model/kinds/${encodeURIComponent(kindSlug)}`, {
        params: {
          limit,
          offset,
          include_drafts: includeDrafts ? 'true' : 'false',
        },
      }),
    getEntityNeighborhood: (entityId, { edgeRoles = null, neighborKinds = null, limit = 36, includeDrafts = true } = {}) =>
      requestJson(`/sense-making/entities/${encodeURIComponent(entityId)}/neighborhood`, {
        params: {
          edge_roles: Array.isArray(edgeRoles) ? edgeRoles.join(',') : edgeRoles,
          neighbor_kinds: Array.isArray(neighborKinds) ? neighborKinds.join(',') : neighborKinds,
          limit,
          include_drafts: includeDrafts ? 'true' : 'false',
        },
      }),
    getFeeds: () => requestJson('/sense-making/indicators/feeds'),
    search: (q, opts = {}) =>
      requestJson('/sense-making/search', {
        params: {
          q,
          limit: opts?.limit,
          types: opts?.types,
          kinds: opts?.kinds,
        },
      }),
    getCandidates: ({ suggest = false, ...body }) =>
      requestJson('/relations/candidates', {
        method: 'POST',
        params: { suggest: suggest ? 'true' : 'false' },
        body,
      }),
    linkRelation: (body) => requestJson('/relations/link', { method: 'POST', body }),
    unlinkRelation: (body) => requestJson('/relations/unlink', { method: 'POST', body }),
    createGoalTarget: (goalId, body) =>
      requestJson(`/sense-making/goals/${encodeURIComponent(goalId)}/targets`, { method: 'POST', body }),
    patchEntity: (entityId, body) =>
      requestJson(`/sense-making/entities/${encodeURIComponent(entityId)}`, { method: 'PATCH', body }),
    promoteEntity: (entityId, body = {}) =>
      requestJson(`/sense-making/entities/${encodeURIComponent(entityId)}/promote`, { method: 'POST', body }),
    retractEntity: (entityId, body = {}) =>
      requestJson(`/sense-making/entities/${encodeURIComponent(entityId)}/retract`, { method: 'POST', body }),
    deleteOperator: (operatorId) =>
      requestJson(`/operators/${encodeURIComponent(operatorId)}`, { method: 'DELETE' }),
    mitigateRelation: (body) => requestJson('/relations/mitigate', { method: 'POST', body }),
    selectDecisionOption: (decisionId, optionId) =>
      requestJson(`/decisions/${encodeURIComponent(decisionId)}/select`, {
        method: 'POST',
        body: { option_id: optionId },
      }),
    promoteDecisionOption: (decisionId, optionId, goalId) =>
      requestJson(`/decisions/${encodeURIComponent(decisionId)}/promote-option`, {
        method: 'POST',
        body: { option_id: optionId, goal_id: goalId },
      }),
  }
}
