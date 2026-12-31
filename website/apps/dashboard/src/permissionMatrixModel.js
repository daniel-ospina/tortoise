// permissionMatrixModel.js — Stage 5 (#17585 / D16 / D17 / D18):
// Pure state, hierarchy, tri-state indeterminate rollup, User ∩ Agent ceiling
// enforcement, narrow-vs-widen delta classification, and plain-English summary
// engine for the single reusable 4-column Permission Matrix.
//
// Zero React/DOM imports so `node --test` unit-tests every invariant directly
// and `PermissionMatrix.jsx` stays thin and deterministic.

export const MATRIX_ACTIONS = Object.freeze([
  'read',
  'write',
  'delete',
  'share_internal',
  'share_external',
])

export const STANDARD_COLUMNS = Object.freeze([
  Object.freeze({ id: 'read', label: 'Read' }),
  Object.freeze({ id: 'write', label: 'Write' }),
  Object.freeze({ id: 'delete', label: 'Delete' }),
])

export const SHARE_SUB_COLUMNS = Object.freeze([
  Object.freeze({ id: 'share_internal', label: 'Internal', fullLabel: 'Share (Internal)' }),
  Object.freeze({ id: 'share_external', label: 'External', fullLabel: 'Share (External)' }),
])

export const SEARCH_THRESHOLD = 10

export function canonicalGraphId(g) {
  if (!g) return ''
  const id = g.stable_id || g.graph_id || g.id || ''
  return typeof id === 'string' && id.trim() ? id.trim() : ''
}

export function canonicalGraphName(g) {
  if (!g) return ''
  const name = typeof g.name === 'string' && g.name.trim() ? g.name.trim() : ''
  return name || canonicalGraphId(g)
}

export function emptyCaps() {
  return {
    read: false,
    write: false,
    delete: false,
    share_internal: false,
    share_external: false,
    allow_raw_sources: false,
  }
}

export function capsFromActionList(actions, allowRaw = false) {
  const set = new Set(Array.isArray(actions) ? actions : [])
  const read = set.has('read')
  return {
    read,
    write: set.has('write'),
    delete: set.has('delete'),
    share_internal: set.has('share_internal'),
    share_external: set.has('share_external'),
    allow_raw_sources: Boolean(read && allowRaw),
  }
}

export function capsFromPermissionBooleans(row) {
  if (!row || typeof row !== 'object') return emptyCaps()
  const read = Boolean(row.can_read)
  return {
    read,
    write: Boolean(row.can_write),
    delete: Boolean(row.can_delete),
    share_internal: Boolean(row.can_share_internal),
    share_external: Boolean(row.can_share_external),
    allow_raw_sources: Boolean(read && (row.allow_raw_sources === true || row.raw_read === true)),
  }
}

export function actionListFromCaps(caps) {
  if (!caps) return []
  const out = []
  for (const a of MATRIX_ACTIONS) {
    if (caps[a]) out.push(a)
  }
  return out
}

export function permissionBooleansFromCaps(caps) {
  const c = caps || emptyCaps()
  return {
    can_read: Boolean(c.read),
    can_write: Boolean(c.write),
    can_delete: Boolean(c.delete),
    can_share_internal: Boolean(c.share_internal),
    can_share_external: Boolean(c.share_external),
    allow_raw_sources: Boolean(c.read && c.allow_raw_sources),
  }
}

/**
 * Role -> default User ∩ Agent ceiling matching `tortoise/agent_permissions.py`.
 */
export function userCeilingForRole(role, { graphIds = null, spaces = null } = {}) {
  const r = String(role || '').trim().toLowerCase()
  let actions
  if (r === 'owner' || r === 'admin') {
    actions = [...MATRIX_ACTIONS]
  } else if (r === 'member') {
    actions = ['read', 'write', 'delete', 'share_internal']
  } else if (r === 'viewer') {
    actions = ['read']
  } else {
    actions = [...MATRIX_ACTIONS]
  }
  return { actions, graphIds, spaces }
}

/**
 * Tri-state rollup for a boolean list: 'checked' | 'unchecked' | 'mixed'.
 */
export function triStateOf(values) {
  const list = Array.isArray(values) ? values : []
  if (list.length === 0) return 'unchecked'
  let trues = 0
  for (const v of list) if (v) trues += 1
  if (trues === 0) return 'unchecked'
  if (trues === list.length) return 'checked'
  return 'mixed'
}

/**
 * Collapsed Share column tri-state for a single caps record, considering only
 * editable Share sub-actions when `allowedActions` is supplied.
 */
export function shareTriState(caps, allowedActions = null) {
  if (!caps) return 'unchecked'
  const canInt = !Array.isArray(allowedActions) || allowedActions.includes('share_internal')
  const canExt = !Array.isArray(allowedActions) || allowedActions.includes('share_external')
  const vals = []
  if (canInt) vals.push(Boolean(caps.share_internal))
  if (canExt) vals.push(Boolean(caps.share_external))
  return vals.length > 0 ? triStateOf(vals) : 'unchecked'
}

/**
 * Resolve effective capabilities for a single Space under a Graph.
 * Only inherits graph-level caps when the graph has not yet been split into
 * explicit per-Space entries; once `matrix.spaces[graphId]` exists, omitted
 * Spaces are off (emptyCaps).
 */
export function spaceCapsFor(matrix, graphId, scopeId) {
  if (!matrix) return emptyCaps()
  if (matrix.mode === 'all') return matrix.allCaps || emptyCaps()
  const graphSpaces = matrix.spaces?.[graphId]
  if (graphSpaces && typeof graphSpaces === 'object') {
    return graphSpaces[scopeId] || emptyCaps()
  }
  return matrix.graphs?.[graphId] || emptyCaps()
}

/**
 * Effective tri-state for a Graph row column, accounting for child Spaces and
 * `userCeiling` editability when present on Team/Enterprise.
 */
export function graphColumnState(matrix, graphId, column, spacesForGraph = [], userCeiling = null) {
  if (!matrix) return 'unchecked'
  const spaceList = Array.isArray(spacesForGraph) ? spacesForGraph : []
  const isActionEditableOnSpace = (sid) => {
    if (!userCeiling) return true
    const lim = ceilingForSpace(userCeiling, graphId, sid)
    if (!lim.allowed) return false
    if (!Array.isArray(lim.actions)) return true
    if (column === 'share') {
      return lim.actions.includes('share_internal') || lim.actions.includes('share_external')
    }
    return lim.actions.includes(column)
  }
  if (matrix.mode === 'all') {
    const allCaps = matrix.allCaps || emptyCaps()
    if (userCeiling && spaceList.length > 0) {
      const editable = spaceList.filter((s) => isActionEditableOnSpace(s.scope_id))
      if (editable.length === 0) return 'unchecked'
    }
    if (column === 'share') {
      const allowed = userCeiling ? allowedActionsForGraph(userCeiling, graphId) : null
      return shareTriState(allCaps, allowed)
    }
    return allCaps[column] ? 'checked' : 'unchecked'
  }
  const spaceMap = matrix.spaces?.[graphId]
  if (spaceList.length > 0 && spaceMap) {
    const editableSpaces = userCeiling
      ? spaceList.filter((s) => isActionEditableOnSpace(s.scope_id))
      : spaceList
    const effectiveList = editableSpaces.length > 0 ? editableSpaces : spaceList
    const vals = effectiveList.map((s) => {
      const sc = spaceMap[s.scope_id] || emptyCaps()
      if (column === 'share') {
        const lim = userCeiling ? ceilingForSpace(userCeiling, graphId, s.scope_id) : null
        const acts = Array.isArray(lim?.actions) ? lim.actions : null
        const out = []
        if (!acts || acts.includes('share_internal')) out.push(Boolean(sc.share_internal))
        if (!acts || acts.includes('share_external')) out.push(Boolean(sc.share_external))
        return out.length > 0 ? out : [false]
      }
      return [Boolean(sc[column])]
    }).flat()
    return triStateOf(vals)
  }
  const gc = matrix.graphs?.[graphId] || emptyCaps()
  if (column === 'share') {
    const allowed = userCeiling ? allowedActionsForGraph(userCeiling, graphId) : null
    return shareTriState(gc, allowed)
  }
  return gc[column] ? 'checked' : 'unchecked'
}

/**
 * Toggle a single capability on a caps object while enforcing:
 *   - turning off `read` also turns off `allow_raw_sources` (Raw Source requires Read)
 *   - turning on `write` automatically turns on `read` (Write implies Read)
 */
export function applyCapsToggle(caps, column, nextChecked, ceilingActions = null, allowRaw = true) {
  const allowed = ceilingActions ? new Set(ceilingActions) : null
  const canSet = (action) => !allowed || allowed.has(action)
  const next = { ...(caps || emptyCaps()) }
  if (column === 'share') {
    if (nextChecked) {
      if (canSet('share_internal')) next.share_internal = true
      if (canSet('share_external')) next.share_external = true
    } else {
      next.share_internal = false
      next.share_external = false
    }
    return next
  }
  if (column === 'allow_raw_sources') {
    next.allow_raw_sources = Boolean(nextChecked && next.read && allowRaw)
    return next
  }
  if (!canSet(column) && nextChecked) return next
  next[column] = Boolean(nextChecked)
  if (column === 'write' && next.write && canSet('read')) {
    next.read = true
  }
  if (column === 'read' && !next.read) {
    next.allow_raw_sources = false
    next.write = false
  }
  return next
}

/**
 * Determine whether a graph is accessible under `userCeiling` (global graphIds,
 * per-graph API key bindings, and Space-enforced `allowed_spaces`).
 */
export function isGraphAllowedByCeiling(userCeiling, gid) {
  if (!gid) return false
  if (!userCeiling) return true
  if (Array.isArray(userCeiling.graphIds) && !userCeiling.graphIds.includes(gid)) return false
  if (userCeiling.graphActions && typeof userCeiling.graphActions === 'object') {
    const ga = userCeiling.graphActions[gid]
    if (!Array.isArray(ga) || ga.length === 0) return false
  }
  if (userCeiling.spaces && typeof userCeiling.spaces === 'object') {
    const sm = userCeiling.spaces[gid]
    if (!sm || typeof sm !== 'object' || Object.keys(sm).length === 0) return false
  }
  return true
}

/**
 * Resolve the allowed action list for a graph under `userCeiling` (or `null` when uncapped).
 */
export function allowedActionsForGraph(userCeiling, gid, fallbackCeilingActions = null) {
  if (!userCeiling) return Array.isArray(fallbackCeilingActions) ? fallbackCeilingActions : null
  if (!isGraphAllowedByCeiling(userCeiling, gid)) return []
  let allowed = Array.isArray(userCeiling.actions)
    ? new Set(userCeiling.actions)
    : (Array.isArray(fallbackCeilingActions) ? new Set(fallbackCeilingActions) : new Set(MATRIX_ACTIONS))
  if (userCeiling.graphActions && typeof userCeiling.graphActions === 'object') {
    const ga = userCeiling.graphActions[gid]
    const gaSet = new Set(Array.isArray(ga) ? ga : [])
    allowed = new Set([...allowed].filter((a) => gaSet.has(a)))
  }
  if (userCeiling.spaces && typeof userCeiling.spaces === 'object') {
    const sm = userCeiling.spaces[gid]
    const union = new Set()
    if (sm && typeof sm === 'object') {
      for (const rule of Object.values(sm)) {
        for (const a of (Array.isArray(rule?.actions) ? rule.actions : [])) union.add(a)
      }
    }
    allowed = new Set([...allowed].filter((a) => union.has(a)))
  }
  return MATRIX_ACTIONS.filter((a) => allowed.has(a))
}

/**
 * Resolve the effective action list & raw-source flag for a Space under `userCeiling`.
 */
export function ceilingForSpace(userCeiling, gid, sid, fallbackCeilingActions = null) {
  if (!userCeiling) {
    const acts = Array.isArray(fallbackCeilingActions) ? fallbackCeilingActions : null
    return { allowed: true, actions: acts, allowRaw: !acts || acts.includes('read') }
  }
  if (!isGraphAllowedByCeiling(userCeiling, gid)) {
    return { allowed: false, actions: [], allowRaw: false }
  }
  const graphActs = new Set(allowedActionsForGraph(userCeiling, gid, fallbackCeilingActions) || MATRIX_ACTIONS)
  if (userCeiling.spaces && typeof userCeiling.spaces === 'object') {
    const sMap = userCeiling.spaces[gid]
    if (!sMap || !Object.prototype.hasOwnProperty.call(sMap, sid)) {
      return { allowed: false, actions: [], allowRaw: false }
    }
    const rule = sMap[sid]
    const sActs = Array.isArray(rule?.actions)
      ? MATRIX_ACTIONS.filter((a) => graphActs.has(a) && rule.actions.includes(a))
      : MATRIX_ACTIONS.filter((a) => graphActs.has(a))
    return {
      allowed: sActs.length > 0,
      actions: sActs,
      allowRaw: sActs.includes('read') && Boolean(rule?.allow_raw_sources),
    }
  }
  const acts = MATRIX_ACTIONS.filter((a) => graphActs.has(a))
  return { allowed: acts.length > 0, actions: acts, allowRaw: acts.includes('read') }
}

/**
 * Recompute a graph's union caps from its child Space rows.
 */
function recomputeGraphFromSpaces(spaceMap, spaceList) {
  const out = emptyCaps()
  for (const s of spaceList) {
    const sc = spaceMap[s.scope_id] || emptyCaps()
    for (const a of MATRIX_ACTIONS) {
      if (sc[a]) out[a] = true
    }
    if (sc.allow_raw_sources && sc.read) out.allow_raw_sources = true
  }
  return out
}

/**
 * Expand `mode === 'all'` into explicit per-graph entries so a user can edit
 * one graph or space without losing the others. When `userCeiling` is supplied,
 * inaccessible graphs/spaces and ceiling-exceeding actions are omitted so
 * narrowing an accessible graph never leaves an inaccessible graph checked.
 */
export function materializeSelectedMode(matrix, graphs = [], spacesByGraph = {}, userCeiling = null) {
  if (!matrix || matrix.mode !== 'all') return matrix
  const base = { ...(matrix.allCaps || emptyCaps()) }
  const nextGraphs = {}
  const nextSpaces = {}
  for (const g of graphs) {
    const gid = canonicalGraphId(g)
    if (!gid || g.restricted) continue
    if (userCeiling && !isGraphAllowedByCeiling(userCeiling, gid)) continue
    const sList = spacesByGraph[gid] || []
    if (sList.length > 0) {
      const sMap = {}
      for (const s of sList) {
        if (userCeiling) {
          const scLimit = ceilingForSpace(userCeiling, gid, s.scope_id)
          if (!scLimit.allowed) continue
          const clamped = emptyCaps()
          for (const a of MATRIX_ACTIONS) {
            if (base[a] && (!scLimit.actions || scLimit.actions.includes(a))) clamped[a] = true
          }
          clamped.allow_raw_sources = Boolean(clamped.read && base.allow_raw_sources && scLimit.allowRaw)
          if (actionListFromCaps(clamped).length > 0) {
            sMap[s.scope_id] = clamped
          }
        } else {
          sMap[s.scope_id] = { ...base }
        }
      }
      if (Object.keys(sMap).length > 0) {
        nextSpaces[gid] = sMap
        nextGraphs[gid] = recomputeGraphFromSpaces(
          sMap,
          Object.keys(sMap).map((scope_id) => ({ scope_id })),
        )
      }
    } else if (userCeiling) {
      const gActs = allowedActionsForGraph(userCeiling, gid)
      const clamped = emptyCaps()
      for (const a of MATRIX_ACTIONS) {
        if (base[a] && (!gActs || gActs.includes(a))) clamped[a] = true
      }
      clamped.allow_raw_sources = Boolean(clamped.read && base.allow_raw_sources)
      if (actionListFromCaps(clamped).length > 0) nextGraphs[gid] = clamped
    } else {
      nextGraphs[gid] = { ...base }
    }
  }
  return {
    mode: 'selected',
    allCaps: base,
    graphs: nextGraphs,
    spaces: nextSpaces,
  }
}

/**
 * Toggle the master "All graphs" row or one column on "All graphs".
 */
export function toggleAllGraphsColumn(matrix, column, nextChecked, ceilingActions = null) {
  const base = applyCapsToggle(matrix?.allCaps || emptyCaps(), column, nextChecked, ceilingActions)
  return {
    mode: 'all',
    allCaps: base,
    graphs: {},
    spaces: {},
  }
}

/**
 * Switch between "All graphs" mode and explicit per-graph selection.
 */
export function setMatrixAllGraphsMode(matrix, useAll, graphs = [], spacesByGraph = {}, userCeiling = null) {
  if (useAll) {
    if (userCeiling?.allowAllGraphs === false) return matrix
    const union = unionCapabilities(matrix)
    const fallback = actionListFromCaps(union).length > 0
      ? { ...union, allow_raw_sources: false }
      : { ...emptyCaps(), read: true }
    return { mode: 'all', allCaps: fallback, graphs: {}, spaces: {} }
  }
  const active = (Array.isArray(graphs) ? graphs : []).filter(
    (g) => g && (!g.status || g.status === 'active') && canonicalGraphId(g),
  )
  if (active.length === 0) return matrix
  const hasEligible = active.some((g) => {
    const gid = canonicalGraphId(g)
    if (!gid || g.restricted) return false
    if (userCeiling && !isGraphAllowedByCeiling(userCeiling, gid)) return false
    const sList = spacesByGraph[gid] || []
    if (userCeiling && sList.length > 0) {
      return sList.some((s) => ceilingForSpace(userCeiling, gid, s.scope_id).allowed)
    }
    return true
  })
  if (!hasEligible) return matrix
  const materialized = materializeSelectedMode(matrix, active, spacesByGraph, userCeiling)
  const hasSurvivingActions = Object.values(materialized.graphs || {}).some(
    (gc) => actionListFromCaps(gc).length > 0,
  )
  if (
    !hasSurvivingActions
    && actionListFromCaps(matrix?.allCaps || emptyCaps()).length > 0
  ) {
    return matrix
  }
  return materialized
}

/**
 * Toggle a column on a Graph row (cascading to all child Spaces if present).
 */
export function toggleGraphCell(matrix, graphId, column, nextChecked, {
  graphs = [],
  spacesByGraph = {},
  ceilingActions = null,
  userCeiling = null,
} = {}) {
  const base = matrix?.mode === 'all'
    ? materializeSelectedMode(matrix, graphs, spacesByGraph, userCeiling)
    : {
        mode: 'selected',
        allCaps: { ...(matrix?.allCaps || emptyCaps()) },
        graphs: { ...(matrix?.graphs || {}) },
        spaces: { ...(matrix?.spaces || {}) },
      }
  if (userCeiling && !isGraphAllowedByCeiling(userCeiling, graphId)) return base
  const sList = spacesByGraph[graphId] || []
  if (sList.length > 0) {
    const hadExplicitSpaces = Boolean(base.spaces[graphId])
    const existingSpaces = { ...(base.spaces[graphId] || {}) }
    for (const s of sList) {
      const scLimit = ceilingForSpace(userCeiling, graphId, s.scope_id, ceilingActions)
      if (!scLimit.allowed) continue
      const current = existingSpaces[s.scope_id] || (hadExplicitSpaces ? emptyCaps() : (base.graphs[graphId] || emptyCaps()))
      existingSpaces[s.scope_id] = applyCapsToggle(current, column, nextChecked, scLimit.actions, scLimit.allowRaw)
    }
    base.spaces = { ...base.spaces, [graphId]: existingSpaces }
    base.graphs = { ...base.graphs, [graphId]: recomputeGraphFromSpaces(existingSpaces, sList) }
  } else {
    const gActs = allowedActionsForGraph(userCeiling, graphId, ceilingActions)
    const current = base.graphs[graphId] || emptyCaps()
    base.graphs = {
      ...base.graphs,
      [graphId]: applyCapsToggle(current, column, nextChecked, gActs),
    }
    if (base.spaces && Object.prototype.hasOwnProperty.call(base.spaces, graphId)) {
      const nextSpaces = { ...base.spaces }
      delete nextSpaces[graphId]
      base.spaces = nextSpaces
    }
  }
  return base
}

/**
 * Toggle a column (including `allow_raw_sources`) on a Space row under a Graph.
 */
export function toggleSpaceCell(matrix, graphId, scopeId, column, nextChecked, {
  graphs = [],
  spacesByGraph = {},
  ceilingActions = null,
  userCeiling = null,
} = {}) {
  const base = matrix?.mode === 'all'
    ? materializeSelectedMode(matrix, graphs, spacesByGraph, userCeiling)
    : {
        mode: 'selected',
        allCaps: { ...(matrix?.allCaps || emptyCaps()) },
        graphs: { ...(matrix?.graphs || {}) },
        spaces: { ...(matrix?.spaces || {}) },
      }
  const scLimit = ceilingForSpace(userCeiling, graphId, scopeId, ceilingActions)
  if (!scLimit.allowed && nextChecked) return base
  const sList = spacesByGraph[graphId] || []
  const hadExplicitSpaces = Boolean(base.spaces[graphId])
  const existingSpaces = { ...(base.spaces[graphId] || {}) }
  for (const s of sList) {
    if (!existingSpaces[s.scope_id]) {
      // Only inherit graph-level caps when splitting a graph into spaces for
      // the first time; once per-space grants exist, omitted spaces stay off.
      existingSpaces[s.scope_id] = hadExplicitSpaces
        ? emptyCaps()
        : { ...(base.graphs[graphId] || emptyCaps()) }
    }
  }
  const current = existingSpaces[scopeId] || emptyCaps()
  existingSpaces[scopeId] = applyCapsToggle(current, column, nextChecked, scLimit.actions, scLimit.allowRaw)
  base.spaces = { ...base.spaces, [graphId]: existingSpaces }
  base.graphs = { ...base.graphs, [graphId]: recomputeGraphFromSpaces(existingSpaces, sList) }
  return base
}

/**
 * Union of every enabled capability across the matrix.
 */
export function unionCapabilities(matrix) {
  if (!matrix) return emptyCaps()
  if (matrix.mode === 'all') return { ...(matrix.allCaps || emptyCaps()) }
  const out = emptyCaps()
  for (const gc of Object.values(matrix.graphs || {})) {
    for (const a of MATRIX_ACTIONS) if (gc?.[a]) out[a] = true
    if (gc?.allow_raw_sources && gc?.read) out.allow_raw_sources = true
  }
  return out
}

/**
 * Check whether an agent's stored/effective capabilities or graph access are
 * constrained by the human user's live ceiling (User ∩ Agent).
 */
export function computeCeilingConstraints(
  matrix,
  userCeiling,
  declaredCapabilities = null,
  graphs = [],
  spacesByGraph = {},
) {
  if (!userCeiling) return { capped: false, cappedActions: [], cappedGraphs: [] }
  const allowedActions = Array.isArray(userCeiling.actions)
    ? new Set(userCeiling.actions)
    : new Set(MATRIX_ACTIONS)
  const allowedGraphs = Array.isArray(userCeiling.graphIds)
    ? new Set(userCeiling.graphIds)
    : null
  const union = unionCapabilities(matrix)
  if (Array.isArray(declaredCapabilities)) {
    for (const raw of declaredCapabilities) {
      const a = String(raw || '').trim().toLowerCase()
      if (MATRIX_ACTIONS.includes(a)) union[a] = true
    }
  }
  const cappedActions = MATRIX_ACTIONS.filter((a) => union[a] && !allowedActions.has(a))
  const cappedGraphs = []
  let cappedSpacesOrRaw = false
  if (matrix?.mode === 'all') {
    const requestedActs = MATRIX_ACTIONS.filter((a) => union[a])
    if (requestedActs.length > 0) {
      if (userCeiling.allowAllGraphs === false) {
        cappedSpacesOrRaw = true
      }
      if (userCeiling.graphActions && typeof userCeiling.graphActions === 'object') {
        const gaValues = Object.values(userCeiling.graphActions)
        if (gaValues.length === 0) {
          cappedSpacesOrRaw = true
        } else {
          for (const acts of gaValues) {
            const actSet = new Set(Array.isArray(acts) ? acts : [])
            if (requestedActs.some((a) => !actSet.has(a))) {
              cappedSpacesOrRaw = true
              break
            }
          }
        }
      }
      if (userCeiling.spaces && typeof userCeiling.spaces === 'object') {
        const spaceRules = Object.values(userCeiling.spaces)
          .filter((sm) => sm && typeof sm === 'object')
          .flatMap((sm) => Object.values(sm))
        if (spaceRules.length === 0) {
          cappedSpacesOrRaw = true
        } else {
          for (const rule of spaceRules) {
            const actSet = new Set(Array.isArray(rule?.actions) ? rule.actions : [])
            if (
              requestedActs.some((a) => !actSet.has(a))
              || (union.read && union.allow_raw_sources && !rule?.allow_raw_sources)
            ) {
              cappedSpacesOrRaw = true
              break
            }
          }
        }
      }
      for (const g of Array.isArray(graphs) ? graphs : []) {
        const gid = canonicalGraphId(g)
        if (!gid || g.restricted) continue
        if ((allowedGraphs && !allowedGraphs.has(gid)) || !isGraphAllowedByCeiling(userCeiling, gid)) {
          cappedGraphs.push(gid)
          continue
        }
        const sList = spacesByGraph?.[gid] || []
        for (const s of sList) {
          const sLimit = ceilingForSpace(userCeiling, gid, s.scope_id)
          if (
            !sLimit.allowed
            || (Array.isArray(sLimit.actions) && requestedActs.some((a) => !sLimit.actions.includes(a)))
            || (union.read && union.allow_raw_sources && !sLimit.allowRaw)
          ) {
            cappedSpacesOrRaw = true
            break
          }
        }
      }
    }
  } else if (matrix?.mode === 'selected') {
    for (const [gid, gc] of Object.entries(matrix.graphs || {})) {
      if (actionListFromCaps(gc).length === 0) continue
      if ((allowedGraphs && !allowedGraphs.has(gid)) || !isGraphAllowedByCeiling(userCeiling, gid)) {
        cappedGraphs.push(gid)
        continue
      }
      const gAllowed = allowedActionsForGraph(userCeiling, gid)
      if (Array.isArray(gAllowed) && actionListFromCaps(gc).some((a) => !gAllowed.includes(a))) {
        cappedSpacesOrRaw = true
      }
      const mSpaces = matrix.spaces?.[gid]
      if (mSpaces && typeof mSpaces === 'object') {
        for (const [sid, sc] of Object.entries(mSpaces)) {
          if (actionListFromCaps(sc).length === 0) continue
          const sLimit = ceilingForSpace(userCeiling, gid, sid)
          if (
            !sLimit.allowed
            || (Array.isArray(sLimit.actions) && actionListFromCaps(sc).some((a) => !sLimit.actions.includes(a)))
            || (sc.read && sc.allow_raw_sources && !sLimit.allowRaw)
          ) {
            cappedSpacesOrRaw = true
          }
        }
      }
    }
  }
  return {
    capped: cappedActions.length > 0 || cappedGraphs.length > 0 || cappedSpacesOrRaw,
    cappedActions,
    cappedGraphs,
  }
}

/**
 * Build a Matrix state from a Stage 3 `/v1/me/agents` record.
 * When `includeSpaces` is false (e.g. `space_enforcement_enabled === false`),
 * historical `graph_scope.spaces` entries are ignored so graph-level edits are
 * never overwritten by stale Space maps. When `activeGraphIds` is supplied,
 * archived/deleted graph references are reconciled out.
 */
export function matrixFromConnectedAgent(
  agent,
  graphs = [],
  spacesByGraph = {},
  { includeSpaces = true, activeGraphIds = null } = {},
) {
  const caps = capsFromActionList(agent?.capabilities || [])
  const scope = agent?.graph_scope
  if (!scope || scope.mode === 'all') {
    return { mode: 'all', allCaps: caps, graphs: {}, spaces: {} }
  }
  const activeSet = Array.isArray(activeGraphIds) ? new Set(activeGraphIds) : null
  const graphMap = {}
  const spaceMap = {}
  const rawGraphs = scope.graphs && typeof scope.graphs === 'object' ? scope.graphs : {}
  const rawSpaces = includeSpaces && scope.spaces && typeof scope.spaces === 'object'
    ? scope.spaces
    : {}
  for (const [gid, acts] of Object.entries(rawGraphs)) {
    if (activeSet && !activeSet.has(gid)) continue
    graphMap[gid] = capsFromActionList(acts)
    if (includeSpaces && rawSpaces[gid] && typeof rawSpaces[gid] === 'object') {
      spaceMap[gid] = {}
      let anyRaw = false
      for (const [sid, srow] of Object.entries(rawSpaces[gid])) {
        const sc = capsFromActionList(srow?.actions || [], Boolean(srow?.allow_raw_sources))
        spaceMap[gid][sid] = sc
        if (sc.allow_raw_sources) anyRaw = true
      }
      graphMap[gid].allow_raw_sources = anyRaw
    }
  }
  // Ensure spacesByGraph entries exist in spaceMap for graphs that have spaces.
  if (includeSpaces) {
    for (const g of graphs) {
      const gid = canonicalGraphId(g)
      const sList = spacesByGraph[gid] || []
      if (sList.length > 0 && graphMap[gid] && !spaceMap[gid]) {
        spaceMap[gid] = {}
        for (const s of sList) {
          spaceMap[gid][s.scope_id] = { ...graphMap[gid] }
        }
      }
    }
  }
  return { mode: 'selected', allCaps: caps, graphs: graphMap, spaces: spaceMap }
}

/**
 * Clamp a Matrix state to the user's live access ceiling (`User ∩ Agent`).
 * Guarantees any PATCH /v1/me/agents/{id} payload sent by a downgraded member
 * or viewer never retains ceiling-exceeding capabilities or graphs.
 */
export function clampMatrixToCeiling(matrix, userCeiling, graphs = [], spacesByGraph = {}) {
  if (!matrix || !userCeiling) return matrix
  const allowedActions = Array.isArray(userCeiling.actions)
    ? new Set(userCeiling.actions)
    : new Set(MATRIX_ACTIONS)
  const allowedGraphs = Array.isArray(userCeiling.graphIds)
    ? new Set(userCeiling.graphIds)
    : null
  const allowedSpaces = userCeiling.spaces && typeof userCeiling.spaces === 'object'
    ? userCeiling.spaces
    : null
  const allowedGraphActions = userCeiling.graphActions && typeof userCeiling.graphActions === 'object'
    ? userCeiling.graphActions
    : null

  const clampCaps = (caps, spaceRule = null, graphActList = null) => {
    const spaceAllowed = Array.isArray(spaceRule?.actions) ? new Set(spaceRule.actions) : null
    const graphAllowed = Array.isArray(graphActList) ? new Set(graphActList) : null
    const next = emptyCaps()
    for (const a of MATRIX_ACTIONS) {
      if (
        caps?.[a]
        && allowedActions.has(a)
        && (!graphAllowed || graphAllowed.has(a))
        && (!spaceAllowed || spaceAllowed.has(a))
      ) {
        next[a] = true
      }
    }
    const rawAllowed = spaceRule ? Boolean(spaceRule.allow_raw_sources) : true
    next.allow_raw_sources = Boolean(next.read && caps?.allow_raw_sources && rawAllowed)
    return next
  }

  if (matrix.mode === 'all') {
    const clampedAll = clampCaps(matrix.allCaps || emptyCaps())
    const mustMaterialize = (allowedGraphs && graphs.length > 0 && !userCeiling.preserveAllMode)
      || (userCeiling.allowAllGraphs === false && graphs.length > 0)
    if (mustMaterialize) {
      const nextGraphs = {}
      const nextSpaces = {}
      for (const g of graphs) {
        const gid = canonicalGraphId(g)
        if (!gid || g.restricted || !isGraphAllowedByCeiling(userCeiling, gid)) continue
        const gActLimit = allowedGraphActions ? allowedGraphActions[gid] : null
        if (actionListFromCaps(clampedAll).length === 0) continue
        if (allowedSpaces) {
          const allowedForG = allowedSpaces[gid] || {}
          const sMap = {}
          for (const [sid, rule] of Object.entries(allowedForG)) {
            const sc = clampCaps(clampedAll, rule, gActLimit)
            if (actionListFromCaps(sc).length > 0) sMap[sid] = sc
          }
          if (Object.keys(sMap).length > 0) {
            nextSpaces[gid] = sMap
            const union = recomputeGraphFromSpaces(
              sMap,
              Object.keys(sMap).map((scope_id) => ({ scope_id })),
            )
            if (actionListFromCaps(union).length > 0) nextGraphs[gid] = union
          }
        } else {
          const cg = clampCaps(clampedAll, null, gActLimit)
          if (actionListFromCaps(cg).length === 0) continue
          nextGraphs[gid] = cg
          const sList = spacesByGraph[gid] || []
          if (sList.length > 0) {
            nextSpaces[gid] = {}
            for (const s of sList) nextSpaces[gid][s.scope_id] = { ...cg }
          }
        }
      }
      return { mode: 'selected', allCaps: clampedAll, graphs: nextGraphs, spaces: nextSpaces }
    }
    return { mode: 'all', allCaps: clampedAll, graphs: {}, spaces: {} }
  }

  const nextGraphs = {}
  const nextSpaces = {}
  for (const [gid, gc] of Object.entries(matrix.graphs || {})) {
    if (!gid || gid === 'default') continue
    if (!isGraphAllowedByCeiling(userCeiling, gid)) continue
    const gActLimit = allowedGraphActions ? allowedGraphActions[gid] : null
    const sList = spacesByGraph[gid] || []
    const srcSpaces = matrix.spaces?.[gid]
    const allowedForG = allowedSpaces ? (allowedSpaces[gid] || {}) : null
    if (srcSpaces && typeof srcSpaces === 'object') {
      const clampedSpaceMap = {}
      for (const [sid, sc] of Object.entries(srcSpaces)) {
        if (allowedForG && !Object.prototype.hasOwnProperty.call(allowedForG, sid)) continue
        const c = clampCaps(sc, allowedForG ? allowedForG[sid] : null, gActLimit)
        if (actionListFromCaps(c).length > 0) clampedSpaceMap[sid] = c
      }
      if (Object.keys(clampedSpaceMap).length > 0) {
        nextSpaces[gid] = clampedSpaceMap
        const listForRecompute = sList.length > 0
          ? sList
          : Object.keys(clampedSpaceMap).map((scope_id) => ({ scope_id }))
        const union = recomputeGraphFromSpaces(clampedSpaceMap, listForRecompute)
        if (actionListFromCaps(union).length > 0) nextGraphs[gid] = union
      }
    } else if (allowedForG) {
      const clampedSpaceMap = {}
      for (const [sid, rule] of Object.entries(allowedForG)) {
        const c = clampCaps(gc, rule, gActLimit)
        if (actionListFromCaps(c).length > 0) clampedSpaceMap[sid] = c
      }
      if (Object.keys(clampedSpaceMap).length > 0) {
        nextSpaces[gid] = clampedSpaceMap
        const union = recomputeGraphFromSpaces(
          clampedSpaceMap,
          Object.keys(clampedSpaceMap).map((scope_id) => ({ scope_id })),
        )
        if (actionListFromCaps(union).length > 0) nextGraphs[gid] = union
      }
    } else {
      const c = clampCaps(gc, null, gActLimit)
      if (actionListFromCaps(c).length > 0) nextGraphs[gid] = c
    }
  }
  return {
    mode: 'selected',
    allCaps: clampCaps(matrix.allCaps || emptyCaps()),
    graphs: nextGraphs,
    spaces: nextSpaces,
  }
}

/**
 * Serialize a Matrix state into `{ capabilities, graph_scope }` for
 * `PATCH /v1/me/agents/{agent_id}`.
 */
export function agentPatchFromMatrix(matrix, { includeSpaces = false, spacesByGraph = {} } = {}) {
  if (!matrix || matrix.mode === 'all') {
    const capabilities = actionListFromCaps(matrix?.allCaps || emptyCaps())
    return { capabilities, graph_scope: { mode: 'all' } }
  }
  const unionSet = new Set()
  const graphsOut = {}
  const spacesOut = {}
  let hasAnySpaces = false
  for (const [gid, gc] of Object.entries(matrix.graphs || {})) {
    if (!gid || gid === 'default') continue
    const acts = actionListFromCaps(gc)
    if (acts.length === 0) continue
    graphsOut[gid] = acts
    for (const a of acts) unionSet.add(a)
    if (includeSpaces) {
      const sRows = {}
      const explicitSpaces = matrix.spaces?.[gid]
      if (explicitSpaces && typeof explicitSpaces === 'object') {
        for (const [sid, sc] of Object.entries(explicitSpaces)) {
          const sActs = actionListFromCaps(sc)
          if (sActs.length === 0) continue
          sRows[sid] = {
            actions: sActs,
            allow_raw_sources: Boolean(sc.read && sc.allow_raw_sources),
          }
        }
      } else {
        const sList = spacesByGraph[gid] || []
        for (const s of sList) {
          sRows[s.scope_id] = {
            actions: acts,
            allow_raw_sources: Boolean(gc.read && gc.allow_raw_sources),
          }
        }
      }
      if (Object.keys(sRows).length > 0) {
        spacesOut[gid] = sRows
        hasAnySpaces = true
      }
    }
  }
  const capabilities = MATRIX_ACTIONS.filter((a) => unionSet.has(a))
  const graph_scope = { mode: 'selected', graphs: graphsOut }
  if (includeSpaces) {
    if (Object.keys(graphsOut).length === 0) {
      graph_scope.spaces = {}
    } else if (Object.keys(spacesOut).length === Object.keys(graphsOut).length) {
      graph_scope.spaces = spacesOut
    }
  }
  return { capabilities, graph_scope }
}

export const MAX_API_KEY_READ_GRAPHS = 50

/**
 * Clamp a Connected Agent Matrix to the user's live ceiling and materialize
 * `mode: 'all'` into `selected` when Space enforcement (`includeSpaces`) is
 * active AND `preserveAllMode` is false, matching the exact payload shape that
 * `PATCH /v1/me/agents/{id}` receives.
 */
export function prepareConnectedAgentMatrix(
  matrix,
  {
    ceiling = null,
    graphs = [],
    spacesByGraph = {},
    includeSpaces = false,
    preserveAllMode = false,
    activeGraphIds = null,
  } = {},
) {
  let prepared = matrix
  if (prepared?.mode === 'selected') {
    const activeSet = Array.isArray(activeGraphIds) ? new Set(activeGraphIds) : null
    const stripSpaces = !includeSpaces && prepared.spaces && Object.keys(prepared.spaces).length > 0
    const pruneGraphs = Boolean(
      activeSet
      && (
        Object.keys(prepared.graphs || {}).some((gid) => !activeSet.has(gid))
        || Object.keys(prepared.spaces || {}).some((gid) => !activeSet.has(gid))
      ),
    )
    if (stripSpaces || pruneGraphs) {
      const nextGraphs = activeSet
        ? Object.fromEntries(Object.entries(prepared.graphs || {}).filter(([gid]) => activeSet.has(gid)))
        : (prepared.graphs || {})
      const nextSpaces = !includeSpaces
        ? {}
        : (activeSet
            ? Object.fromEntries(Object.entries(prepared.spaces || {}).filter(([gid]) => activeSet.has(gid)))
            : (prepared.spaces || {}))
      prepared = { ...prepared, graphs: nextGraphs, spaces: nextSpaces }
    }
  }
  const effectiveCeiling = ceiling && preserveAllMode
    ? { ...ceiling, preserveAllMode: true }
    : ceiling
  let effective = clampMatrixToCeiling(prepared, effectiveCeiling, graphs, spacesByGraph)
  if (includeSpaces && !preserveAllMode && effective?.mode === 'all' && Array.isArray(graphs) && graphs.length > 0) {
    effective = materializeSelectedMode(effective, graphs, spacesByGraph, effectiveCeiling)
    if (effectiveCeiling) {
      effective = clampMatrixToCeiling(effective, effectiveCeiling, graphs, spacesByGraph)
    }
  }
  if (effective?.mode === 'all' && effective.allCaps?.allow_raw_sources) {
    effective = { ...effective, allCaps: { ...effective.allCaps, allow_raw_sources: false } }
  }
  return effective
}

/**
 * Mirror `tortoise/hosted_api.py` + `agent_permissions.scope_equivalent_to_all`:
 * when a `mode: 'selected'` matrix covers every accessible active graph in an
 * organization with identical non-empty actions (Space enforcement off, no
 * restricted graphs, and no single-graph/selected API-key binding), saving via
 * `PATCH /v1/me/agents/{id}` persists `graph_scope: { mode: 'all' }`, which
 * also grants access to future graphs.
 *
 * Callers run this on the post-edit matrix before `classifyScopeDelta` so an
 * edit that collapses `selected` -> `all` triggers widening confirmation
 * instead of silently enabling All graphs.
 */
export function normalizeServerEquivalentAllMode(
  matrix,
  {
    graphs = [],
    includeSpaces = false,
    ceiling = null,
    hasFullGraphCatalog = false,
    serverCollapseGraphIds = undefined,
  } = {},
) {
  if (!matrix || matrix.mode !== 'selected') return matrix
  if (includeSpaces) return matrix
  if (ceiling?.allowAllGraphs === false || ceiling?.graphActions) return matrix
  if (matrix.spaces && Object.keys(matrix.spaces).length > 0) return matrix

  let accessibleIds = null
  if (serverCollapseGraphIds === null) {
    return matrix
  }
  if (Array.isArray(serverCollapseGraphIds)) {
    accessibleIds = [...new Set(serverCollapseGraphIds.filter((id) => typeof id === 'string' && id && id !== 'default'))]
  } else if (hasFullGraphCatalog) {
    const list = Array.isArray(graphs) ? graphs : []
    const active = list.filter((g) => g && (!g.status || g.status === 'active') && canonicalGraphId(g))
    if (active.length === 0) return matrix
    if (active.some((g) => g.restricted === true)) return matrix
    const allowedSet = Array.isArray(ceiling?.graphIds) ? new Set(ceiling.graphIds) : null
    accessibleIds = [...new Set(active.map(canonicalGraphId).filter((gid) => !allowedSet || allowedSet.has(gid)))]
  }
  if (!accessibleIds || accessibleIds.length === 0) return matrix

  const selectedEntries = Object.entries(matrix.graphs || {})
    .filter(([gid, gc]) => gid && gid !== 'default' && actionListFromCaps(gc).length > 0)
  if (selectedEntries.length === 0 || selectedEntries.length !== accessibleIds.length) return matrix

  const selectedIds = new Set(selectedEntries.map(([gid]) => gid))
  for (const gid of accessibleIds) {
    if (!selectedIds.has(gid)) return matrix
  }

  const want = actionListFromCaps(selectedEntries[0][1])
  if (want.length === 0) return matrix
  for (let i = 1; i < selectedEntries.length; i += 1) {
    const acts = actionListFromCaps(selectedEntries[i][1])
    if (acts.length !== want.length || acts.some((a, idx) => a !== want[idx])) {
      return matrix
    }
  }

  return {
    mode: 'all',
    allCaps: capsFromActionList(want),
    graphs: {},
    spaces: {},
  }
}

/**
 * Validate whether a Matrix configuration can be safely represented by
 * `PATCH /v1/me/agents/{agent_id}` without silently discarding an unrepresentable
 * literal `default` graph (lacking a canonical `stable_id`) or omitting required
 * `graph_scope.spaces` mappings in a Space-enforced Organization.
 */
export function validateConnectedAgentMatrix(matrix, options = {}) {
  if (!matrix) {
    return { ok: true, error: '' }
  }
  if (options?.ceiling?.allowAllGraphs === false && matrix.mode === 'all') {
    return {
      ok: false,
      error: 'This API key is bound to specific graphs and cannot use "All graphs".',
    }
  }
  if (matrix.mode === 'selected') {
    const defCaps = matrix.graphs?.default
    if (defCaps && actionListFromCaps(defCaps).length > 0 && isGraphAllowedByCeiling(options?.ceiling, 'default')) {
      return {
        ok: false,
        error: 'The Default graph cannot be targeted individually without a stable graph ID. Enable "All graphs" or deselect Default before saving.',
      }
    }
  }
  const preserveAllMode = Boolean(options?.preserveAllMode)
  if (options && (options.includeSpaces || options.ceiling || (Array.isArray(options.graphs) && options.graphs.length > 0))) {
    const rawGraphs = Array.isArray(options.graphs) ? options.graphs : []
    const rawSpacesByGraph = options.spacesByGraph || {}
    if (options.includeSpaces && !preserveAllMode && matrix.mode === 'all' && rawGraphs.length > 0) {
      const materialized = materializeSelectedMode(matrix, rawGraphs, rawSpacesByGraph, options.ceiling)
      const matDefCaps = materialized.graphs?.default
      if (matDefCaps && actionListFromCaps(matDefCaps).length > 0) {
        return {
          ok: false,
          error: 'The Default graph cannot be targeted individually without a stable graph ID when Space permissions are active. Switch to "Selected graphs" and deselect Default before saving.',
        }
      }
    }
    const effective = prepareConnectedAgentMatrix(matrix, options)
    if (
      matrix.mode === 'all'
      && !preserveAllMode
      && (
        (options.includeSpaces && effective?.mode !== 'selected')
        || (
          actionListFromCaps(matrix.allCaps || emptyCaps()).length > 0
          && effective?.mode === 'selected'
          && !Object.values(effective.graphs || {}).some((gc) => actionListFromCaps(gc).length > 0)
        )
      )
    ) {
      return {
        ok: false,
        error: 'None of the selected permissions are permitted on any accessible graph or Space. Choose permitted permissions before saving.',
      }
    }
    if (effective?.mode === 'selected') {
      const effDefCaps = effective.graphs?.default
      if (effDefCaps && actionListFromCaps(effDefCaps).length > 0) {
        return {
          ok: false,
          error: 'The Default graph cannot be targeted individually without a stable graph ID when Space permissions are active. Switch to "Selected graphs" and deselect Default before saving.',
        }
      }
      if (options.includeSpaces && !preserveAllMode) {
        const ceilingGraphSet = Array.isArray(options.ceiling?.graphIds)
          ? new Set(options.ceiling.graphIds)
          : null
        const selectedGids = Object.entries(matrix.mode === 'selected' ? (matrix.graphs || {}) : (effective.graphs || {}))
          .filter(([gid, gc]) => (
            gid
            && gid !== 'default'
            && actionListFromCaps(gc).length > 0
            && (!ceilingGraphSet || ceilingGraphSet.has(gid))
          ))
          .map(([gid]) => gid)
        for (const gid of selectedGids) {
          const effSpacesForG = effective.spaces?.[gid]
          const hasExplicitSpace = Boolean(
            effSpacesForG
            && typeof effSpacesForG === 'object'
            && Object.values(effSpacesForG).some((sc) => actionListFromCaps(sc).length > 0),
          )
          const hasFallbackSpace = !effSpacesForG && Array.isArray(rawSpacesByGraph[gid]) && rawSpacesByGraph[gid].length > 0
          if (!hasExplicitSpace && !hasFallbackSpace) {
            return {
              ok: false,
              error: 'Select at least one accessible Space for each selected graph before saving.',
            }
          }
        }
      }
    }
  }
  return { ok: true, error: '' }
}

/**
 * Validate whether a Matrix configuration can be safely represented by
 * `POST /v1/team/keys` (`_OWNER_SCOPE_ALLOWLIST` + single primary write graph).
 *
 * Server contract (`tortoise/agent_permissions.py` + `tortoise/key_permissions.py`
 * + `tortoise/hosted_api.py`):
 * - `graphs:read` grants Read only.
 * - `graphs:write` grants Read, Write, AND content Delete on the target scope.
 * - `graphs:delete` is graph-lifecycle deletion only (not content deletion).
 * - Non-agent keys cannot grant Write without content Delete or content Delete
 *   without Write, cannot write to >1 selected graph, cannot target literal
 *   `default` without `stable_id`, and cap `read_graph_ids` at 50.
 */
export function validateApiKeyMatrix(matrix, graphs = []) {
  const validGraphIds = new Set(
    (Array.isArray(graphs) ? graphs : []).map(canonicalGraphId).filter((id) => id && id !== 'default'),
  )
  if (!matrix || matrix.mode === 'all') {
    const caps = matrix?.allCaps || emptyCaps()
    if (!caps.read && !caps.write && !caps.delete) {
      return {
        ok: false,
        error: 'Select at least one permission (Read, Write, or Delete) before creating an API key.',
      }
    }
    if (caps.write && !caps.delete) {
      return {
        ok: false,
        error: 'API keys bundle content Delete with Write. Enable Delete alongside Write, or use a Connected Agent for Write without Delete.',
      }
    }
    if (caps.delete && !caps.write) {
      return {
        ok: false,
        error: 'API keys cannot grant content Delete without Write. Enable Write alongside Delete, or use a Connected Agent for Delete-only access.',
      }
    }
    if (caps.write && !caps.read) {
      return {
        ok: false,
        error: 'API keys bundle Read with Write. Enable Read alongside Write.',
      }
    }
    return { ok: true, error: '' }
  }
  const writeGraphs = []
  const deleteGraphs = []
  const readGraphs = []
  for (const [gid, gc] of Object.entries(matrix.graphs || {})) {
    if (gid === 'default' && (gc?.read || gc?.write || gc?.delete)) {
      return {
        ok: false,
        error: 'The Default graph cannot be targeted individually without a stable graph ID. Enable "All graphs" or deselect Default to create a graph-scoped API key.',
      }
    }
    if (!gid || gid === 'default' || (validGraphIds.size > 0 && !validGraphIds.has(gid))) continue
    if (gc?.write && !gc?.delete) {
      return {
        ok: false,
        error: 'API keys bundle content Delete with Write. Enable Delete alongside Write on that graph, or use a Connected Agent for Write without Delete.',
      }
    }
    if (gc?.delete && !gc?.write) {
      return {
        ok: false,
        error: 'API keys cannot grant content Delete without Write. Enable Write alongside Delete on that graph, or use a Connected Agent for Delete-only access.',
      }
    }
    if (gc?.write && !gc?.read) {
      return {
        ok: false,
        error: 'API keys bundle Read with Write. Enable Read alongside Write on that graph.',
      }
    }
    if (gc?.write) writeGraphs.push(gid)
    if (gc?.delete) deleteGraphs.push(gid)
    if (gc?.read || gc?.write) readGraphs.push(gid)
  }
  if (readGraphs.length === 0 && writeGraphs.length === 0 && deleteGraphs.length === 0) {
    return {
      ok: false,
      error: 'Select at least one graph permission before creating an API key.',
    }
  }
  const mutateTargets = [...new Set([...writeGraphs, ...deleteGraphs])]
  if (mutateTargets.length > 1) {
    return {
      ok: false,
      error: 'API keys can write or delete on either one selected graph (with Read on any others) or All graphs. Choose one target graph or enable "All graphs".',
    }
  }
  const uniqueReads = [...new Set(readGraphs)]
  if (mutateTargets.length === 1) {
    const primary = mutateTargets[0]
    if (uniqueReads.length > 0 && !uniqueReads.includes(primary)) {
      return {
        ok: false,
        error: 'When Read is combined with Write/Delete on a graph-scoped API key, Read must also be enabled on that target graph.',
      }
    }
    const extraReads = uniqueReads.filter((id) => id !== primary)
    if (extraReads.length > MAX_API_KEY_READ_GRAPHS) {
      return {
        ok: false,
        error: `Graph-scoped API keys support at most ${MAX_API_KEY_READ_GRAPHS} additional selected read graphs. Enable "All graphs" or select ${MAX_API_KEY_READ_GRAPHS} or fewer additional graphs.`,
      }
    }
  } else if (uniqueReads.length > MAX_API_KEY_READ_GRAPHS) {
    return {
      ok: false,
      error: `Graph-scoped API keys support at most ${MAX_API_KEY_READ_GRAPHS} explicitly selected read graphs. Enable "All graphs" or select ${MAX_API_KEY_READ_GRAPHS} or fewer graphs.`,
    }
  }
  return { ok: true, error: '' }
}

/**
 * Serialize a Matrix state into a `POST /v1/team/keys` mint payload.
 * Preserves full compatibility with `tortoise/hosted_api.py`'s `/v1/team/keys`
 * contract (`graphs:read`, `graphs:write`; `graph_id`, `read_scope_mode`,
 * `read_graph_ids`). Never emits `graphs:delete` (which is graph-lifecycle
 * deletion, not content deletion).
 * Returns `{ __invalid: '<reason>' }` if the matrix cannot be safely
 * represented without escalation, widening, or capability mismatch.
 */
export function apiKeyPayloadFromMatrix(matrix, graphs = []) {
  const check = validateApiKeyMatrix(matrix, graphs)
  if (!check.ok) {
    return { __invalid: check.error }
  }
  const validGraphIds = new Set(
    (Array.isArray(graphs) ? graphs : []).map(canonicalGraphId).filter((id) => id && id !== 'default'),
  )
  if (!matrix || matrix.mode === 'all') {
    const caps = matrix?.allCaps || emptyCaps()
    if (caps.read && caps.write && caps.delete) {
      return {}
    }
    return { scopes: ['graphs:read'], read_scope_mode: 'all', read_graph_ids: [] }
  }
  const writeGraphs = []
  const readGraphs = []
  for (const [gid, gc] of Object.entries(matrix.graphs || {})) {
    if (!gid || gid === 'default' || (validGraphIds.size > 0 && !validGraphIds.has(gid))) continue
    if (gc?.write) writeGraphs.push(gid)
    if (gc?.read || gc?.write) readGraphs.push(gid)
  }
  const scopes = ['graphs:read']
  if (writeGraphs.length > 0) scopes.push('graphs:write')
  if (writeGraphs.length === 0) {
    return {
      scopes,
      read_scope_mode: 'selected',
      read_graph_ids: [...new Set(readGraphs)],
    }
  }
  const primary = writeGraphs[0]
  const extras = [...new Set(readGraphs)].filter((id) => id !== primary)
  const out = { graph_id: primary, scopes }
  if (extras.length > 0) {
    out.read_scope_mode = 'selected'
    out.read_graph_ids = extras
  }
  return out
}

/**
 * Classify whether editing `before` -> `after` is 'unchanged', 'narrowing', or
 * 'widening' (for Profile → Connected Agents: live narrowing saves immediately;
 * widening inside user ceiling prompts a single confirmation).
 */
export function classifyScopeDelta(before, after, graphs = [], spacesByGraph = {}, { userCeiling = null } = {}) {
  const knownGraphIds = new Set([
    ...graphs.map(canonicalGraphId).filter(Boolean),
    ...Object.keys(before?.graphs || {}),
    ...Object.keys(after?.graphs || {}),
  ])
  const syntheticGraphs = graphs.length > 0
    ? graphs
    : [...knownGraphIds].map((gid) => ({ graph_id: gid, name: gid }))

  const bMat = before?.mode === 'all'
    ? materializeSelectedMode(before, syntheticGraphs, spacesByGraph, userCeiling)
    : (before || { mode: 'selected', graphs: {}, spaces: {} })
  const aMat = after?.mode === 'all'
    ? materializeSelectedMode(after, syntheticGraphs, spacesByGraph, userCeiling)
    : (after || { mode: 'selected', graphs: {}, spaces: {} })

  const added = []
  const removed = []

  // Switching from 'selected' -> 'all' expands scope to all org graphs (and
  // any unlisted/future graphs in the organization) whenever any capability is
  // enabled on `allCaps`, so it ALWAYS classifies as widening.
  if (before?.mode !== 'all' && after?.mode === 'all') {
    const afterAllActs = actionListFromCaps(after.allCaps || emptyCaps())
    if (afterAllActs.length > 0) {
      if (knownGraphIds.size === 0) {
        for (const a of afterAllActs) added.push(`all:${a}`)
      } else {
        added.push('all_graphs')
      }
    }
  } else if (before?.mode === 'all' && after?.mode !== 'all') {
    // Narrowing from 'all' -> 'selected' removes implicit coverage of unlisted
    // and future graphs even when every currently known graph retains its caps.
    removed.push('all_graphs')
  }

  // When both are 'all' and no explicit graphs are known, compare allCaps directly.
  if (before?.mode === 'all' && after?.mode === 'all' && syntheticGraphs.length === 0) {
    for (const a of [...MATRIX_ACTIONS, 'allow_raw_sources']) {
      const bv = Boolean(before.allCaps?.[a])
      const av = Boolean(after.allCaps?.[a])
      if (!bv && av) added.push(a)
      if (bv && !av) removed.push(a)
    }
  } else if (before?.mode === 'all' && after?.mode !== 'all' && syntheticGraphs.length === 0) {
    for (const a of [...MATRIX_ACTIONS, 'allow_raw_sources']) {
      if (before.allCaps?.[a]) removed.push(`all:${a}`)
    }
  } else {
    const graphIds = new Set([
      ...Object.keys(bMat.graphs || {}),
      ...Object.keys(aMat.graphs || {}),
      ...syntheticGraphs.map(canonicalGraphId).filter(Boolean),
    ])
    for (const gid of graphIds) {
      const sList = spacesByGraph[gid] || []
      if (sList.length > 0 && (bMat.spaces?.[gid] || aMat.spaces?.[gid])) {
        for (const s of sList) {
          const bc = spaceCapsFor(bMat, gid, s.scope_id)
          const ac = spaceCapsFor(aMat, gid, s.scope_id)
          for (const a of [...MATRIX_ACTIONS, 'allow_raw_sources']) {
            if (!bc[a] && ac[a]) added.push(`${gid}/${s.scope_id}:${a}`)
            if (bc[a] && !ac[a]) removed.push(`${gid}/${s.scope_id}:${a}`)
          }
        }
      } else {
        const bc = bMat.graphs?.[gid] || emptyCaps()
        const ac = aMat.graphs?.[gid] || emptyCaps()
        for (const a of [...MATRIX_ACTIONS, 'allow_raw_sources']) {
          if (!bc[a] && ac[a]) added.push(`${gid}:${a}`)
          if (bc[a] && !ac[a]) removed.push(`${gid}:${a}`)
        }
      }
    }
    if (before?.mode === 'all' && after?.mode === 'all') {
      for (const a of [...MATRIX_ACTIONS, 'allow_raw_sources']) {
        const bv = Boolean(before.allCaps?.[a])
        const av = Boolean(after.allCaps?.[a])
        if (!bv && av && !added.some((e) => e.endsWith(`:${a}`))) added.push(`all:${a}`)
        if (bv && !av && !removed.some((e) => e.endsWith(`:${a}`))) removed.push(`all:${a}`)
      }
    }
  }

  if (added.length === 0 && removed.length === 0) {
    return { kind: 'unchanged', added, removed }
  }
  if (added.length > 0) {
    return { kind: 'widening', added, removed }
  }
  return { kind: 'narrowing', added, removed }
}

function formatActionWords(caps) {
  const words = []
  if (caps.read) words.push('Read')
  if (caps.write) words.push('Write')
  if (caps.delete) words.push('Delete')
  if (caps.share_internal && caps.share_external) words.push('Share (Internal + External)')
  else if (caps.share_internal) words.push('Share (Internal)')
  else if (caps.share_external) words.push('Share (External)')
  return words.join(', ')
}

/**
 * Live plain-English summary line for the permission matrix.
 */
export function summarizeMatrix(matrix, graphs = [], {
  advanced = false,
  spacesByGraph = {},
  userCeiling = null,
} = {}) {
  if (!matrix) return 'No access selected.'
  const nameById = new Map()
  for (const g of graphs) {
    const gid = canonicalGraphId(g)
    if (gid) nameById.set(gid, canonicalGraphName(g))
  }
  const constraints = computeCeilingConstraints(matrix, userCeiling, null, graphs, spacesByGraph)
  const capSuffix = constraints.capped ? ' (capped by your access)' : ''

  if (matrix.mode === 'all') {
    const words = formatActionWords(matrix.allCaps || emptyCaps())
    if (!words) return 'No access selected.'
    const shareNote = advanced && !matrix.allCaps?.share_internal && !matrix.allCaps?.share_external
      ? '; Share off'
      : ''
    return `All graphs: ${words}${shareNote}${capSuffix}.`
  }

  const activeEntries = Object.entries(matrix.graphs || {})
    .filter(([, gc]) => actionListFromCaps(gc).length > 0)
  if (activeEntries.length === 0) {
    return 'No graph access selected.'
  }

  const parts = []
  const readOnlyGraphs = []
  const elevated = []
  let rawSourcesAny = false
  let rawSourcesConsidered = false
  let shareAny = false

  for (const [gid, gc] of activeEntries) {
    const gName = nameById.get(gid) || gid
    if (gc.share_internal || gc.share_external) shareAny = true
    const sList = spacesByGraph[gid] || []
    const sMap = matrix.spaces?.[gid]
    if (advanced && sList.length > 0 && sMap) {
      rawSourcesConsidered = true
      const elevatedSpaces = []
      const readOnlySpaces = []
      for (const s of sList) {
        const sc = sMap[s.scope_id] || emptyCaps()
        if (sc.allow_raw_sources) rawSourcesAny = true
        if (sc.write || sc.delete || sc.share_internal || sc.share_external) {
          elevatedSpaces.push(`${gName} / ${s.name || s.scope_id} (${formatActionWords(sc)})`)
        } else if (sc.read) {
          readOnlySpaces.push(`${gName} / ${s.name || s.scope_id}`)
        }
      }
      if (elevatedSpaces.length > 0) {
        elevated.push(...elevatedSpaces)
        if (readOnlySpaces.length > 0) {
          readOnlyGraphs.push(...readOnlySpaces)
        }
      } else if (readOnlySpaces.length === sList.length && sList.length > 0) {
        readOnlyGraphs.push(gName)
      } else if (readOnlySpaces.length > 0) {
        readOnlyGraphs.push(...readOnlySpaces)
      }
    } else if (gc.write || gc.delete || gc.share_internal || gc.share_external) {
      elevated.push(`${gName} (${formatActionWords(gc)})`)
    } else if (gc.read) {
      readOnlyGraphs.push(gName)
    }
  }

  if (readOnlyGraphs.length > 0) {
    if (readOnlyGraphs.length <= 2) {
      parts.push(`Read on ${readOnlyGraphs.join(' & ')}`)
    } else if (readOnlyGraphs.every((label) => !label.includes(' / '))) {
      parts.push(`Read across ${readOnlyGraphs.length} graphs`)
    } else {
      parts.push(`Read on ${readOnlyGraphs.slice(0, 2).join(' & ')} + ${readOnlyGraphs.length - 2} more`)
    }
  }
  if (elevated.length > 0) {
    if (elevated.length <= 2) {
      parts.push(elevated.join('; '))
    } else {
      parts.push(`${elevated.slice(0, 2).join('; ')} + ${elevated.length - 2} more`)
    }
  }
  if (advanced && rawSourcesConsidered && !rawSourcesAny) {
    parts.push('Raw sources off')
  }
  if (advanced && !shareAny) {
    parts.push('Share off')
  }
  return `${parts.join('; ')}${capSuffix}.`
}

/**
 * Format newly granted `classifyScopeDelta(...).added` entries into explicit
 * human-readable targets + capabilities for widening confirmations.
 */
export function summarizeScopeDeltaAdded(added = [], graphs = [], spacesByGraph = {}) {
  if (!Array.isArray(added) || added.length === 0) return ''
  const graphNameById = new Map()
  for (const g of graphs || []) {
    const gid = canonicalGraphId(g)
    if (gid) graphNameById.set(gid, canonicalGraphName(g))
  }
  const spaceNameByKey = new Map()
  for (const [gid, sList] of Object.entries(spacesByGraph || {})) {
    for (const s of sList || []) {
      if (s?.scope_id) spaceNameByKey.set(`${gid}/${s.scope_id}`, s.name || s.scope_id)
    }
  }
  const actionOrder = ['read', 'write', 'delete', 'share_internal', 'share_external', 'allow_raw_sources']
  const grouped = new Map()
  let hasAllGraphsSwitch = false
  for (const entry of added) {
    if (typeof entry !== 'string' || !entry) continue
    if (entry === 'all_graphs') {
      hasAllGraphsSwitch = true
      continue
    }
    const colon = entry.lastIndexOf(':')
    let targetKey = 'all'
    let action = entry
    if (colon !== -1) {
      targetKey = entry.slice(0, colon)
      action = entry.slice(colon + 1)
    }
    let label = 'All graphs'
    if (targetKey !== 'all') {
      const slash = targetKey.indexOf('/')
      if (slash !== -1) {
        const gid = targetKey.slice(0, slash)
        const sid = targetKey.slice(slash + 1)
        const gName = graphNameById.get(gid) || gid
        const sName = spaceNameByKey.get(`${gid}/${sid}`) || sid
        label = `${gName} / ${sName}`
      } else {
        label = graphNameById.get(targetKey) || targetKey
      }
    }
    if (!grouped.has(label)) grouped.set(label, new Set())
    grouped.get(label).add(action)
  }
  const items = []
  if (hasAllGraphsSwitch) items.push('All graphs')
  for (const [label, acts] of grouped.entries()) {
    const caps = emptyCaps()
    for (const a of actionOrder) {
      if (acts.has(a)) caps[a] = true
    }
    const words = []
    const baseWords = formatActionWords(caps)
    if (baseWords) words.push(baseWords)
    if (caps.allow_raw_sources) words.push('Raw sources')
    items.push(words.length > 0 ? `${label} (${words.join(', ')})` : label)
  }
  if (items.length <= 3) return items.join('; ')
  return `${items.slice(0, 3).join('; ')} + ${items.length - 3} more`
}

/**
 * Fast client-side graph filter for Builder 100+ graph scale (< 50 ms).
 */
export function filterMatrixGraphs(graphs = [], { query = '', selectedOnly = false, matrix = null } = {}) {
  const list = Array.isArray(graphs) ? graphs : []
  const q = String(query || '').trim().toLowerCase()
  if (!q && !selectedOnly) return list
  return list.filter((g) => {
    const gid = canonicalGraphId(g)
    if (selectedOnly && matrix && matrix.mode !== 'all') {
      const gc = matrix.graphs?.[gid]
      if (!gc || actionListFromCaps(gc).length === 0) return false
    }
    if (!q) return true
    const name = canonicalGraphName(g).toLowerCase()
    return name.includes(q) || gid.toLowerCase().includes(q)
  })
}
