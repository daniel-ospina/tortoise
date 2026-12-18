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

export function createWorkspaceApi({ orgId, graphId = null, fetchImpl = null } = {}) {
  const doFetch = fetchImpl || globalThis.fetch.bind(globalThis)
  const scopedGraph = normalizeGraphParam(graphId)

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

  async function requestJson(path, { method = 'GET', params = {}, body = undefined } = {}) {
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
    const res = await doFetch(buildUrl(path, params), init)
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

  return {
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
    getWorkCascade: ({
      groupBy = 'goal',
      parentId = null,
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
          parent_id: parentId,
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
    createGoalTarget: (goalId, body) =>
      requestJson(`/sense-making/goals/${encodeURIComponent(goalId)}/targets`, { method: 'POST', body }),
    patchEntity: (entityId, body) =>
      requestJson(`/sense-making/entities/${encodeURIComponent(entityId)}`, { method: 'PATCH', body }),
    promoteEntity: (entityId) =>
      requestJson(`/sense-making/entities/${encodeURIComponent(entityId)}/promote`, { method: 'POST', body: {} }),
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
