const PENDING_MAP_HASH_KEY = 'tortoise.pendingMapHash'
const RFC3986_ID_RE = /^[A-Za-z0-9._~:%+-]+$/
const VALID_DRAWERS = new Set(['clarify', 'drift', 'supersession'])
const VALID_WORK_VIEWS = new Set(['cascade', 'timeline'])
const VALID_WORK_GROUP_BYS = new Set(['goal', 'feature', 'owner'])

const KIND_ALIASES = {
  goal: 'goals',
  goals: 'goals',
  work: 'work',
  people: 'people',
  'people-roles': 'people',
  spine: 'spine',
  'business-spine': 'spine',
  decision: 'decisions',
  decisions: 'decisions',
  model: 'data-model',
  'data-model': 'data-model',
  sources: 'sources',
  entity: 'entity',
  index: 'index',
}

const OPTIONAL_ID_KINDS = new Set(['goals', 'work', 'people', 'spine', 'decisions', 'data-model', 'sources'])

export function normalizeMapKind(kind) {
  if (typeof kind !== 'string') return null
  return KIND_ALIASES[kind.trim()] || null
}

function safeDecode(raw) {
  if (typeof raw !== 'string' || !raw || !RFC3986_ID_RE.test(raw)) return null
  try {
    const decoded = decodeURIComponent(raw)
    return decoded && decoded.trim() ? decoded : null
  } catch {
    return null
  }
}

function safeDecodeQueryParam(raw) {
  if (typeof raw !== 'string' || !raw) return null
  try {
    const decoded = decodeURIComponent(raw.replace(/\+/g, '%20'))
    const trimmed = decoded.trim()
    if (!trimmed) return null
    for (let i = 0; i < trimmed.length; i += 1) {
      if (trimmed.charCodeAt(i) < 32) return null
    }
    return trimmed
  } catch {
    return null
  }
}

function parseRawQueryParams(queryPart) {
  const out = {}
  if (!queryPart) return out
  for (const part of queryPart.split('&')) {
    if (!part) continue
    const eq = part.indexOf('=')
    const rawKey = eq >= 0 ? part.slice(0, eq) : part
    const rawVal = eq >= 0 ? part.slice(eq + 1) : ''
    if (!rawKey || !(rawKey in out)) {
      out[rawKey] = rawVal
    }
  }
  return out
}

export function parseMapHash(rawHash) {
  if (typeof rawHash !== 'string') return null
  const trimmed = rawHash.trim()
  if (!trimmed.startsWith('#/')) return null

  const body = trimmed.slice(2)
  const qIdx = body.indexOf('?')
  const pathPart = qIdx >= 0 ? body.slice(0, qIdx) : body
  const queryPart = qIdx >= 0 ? body.slice(qIdx + 1) : ''
  const segments = pathPart.split('/').filter((s) => s.length > 0)
  if (segments.length === 0) return null

  const root = segments[0]
  if (root !== 'map' && root !== 'workspace' && root !== 'knowledge') return null

  let graphId = null
  let orgId = null
  let product = null
  let segment = null
  let owner = null
  let lifecycle = null
  let drawer = null
  let view = null
  let workGroupBy = null
  let altitudeRedirectSpine = false

  if (queryPart) {
    const rawParams = parseRawQueryParams(queryPart)
    orgId = safeDecode(rawParams.org)
    if (typeof rawParams.altitude === 'string' && rawParams.altitude !== '') {
      const decodedAlt = safeDecodeQueryParam(rawParams.altitude)
      if (decodedAlt && decodedAlt.toLowerCase() === 'spine') {
        altitudeRedirectSpine = true
      }
    }
    if (typeof rawParams.graph === 'string' && rawParams.graph !== '') {
      const decodedGraph = safeDecode(rawParams.graph)
      if (!decodedGraph) return null
      graphId = decodedGraph
    }
    if (typeof rawParams.product === 'string' && rawParams.product !== '') {
      const decoded = safeDecodeQueryParam(rawParams.product)
      if (!decoded) return null
      product = decoded
    }
    if (typeof rawParams.segment === 'string' && rawParams.segment !== '') {
      const decoded = safeDecodeQueryParam(rawParams.segment)
      if (!decoded) return null
      segment = decoded
    }
    if (typeof rawParams.owner === 'string' && rawParams.owner !== '') {
      const decoded = safeDecodeQueryParam(rawParams.owner)
      if (!decoded) return null
      owner = decoded
    }
    if (typeof rawParams.lifecycle === 'string' && rawParams.lifecycle !== '') {
      const decoded = safeDecodeQueryParam(rawParams.lifecycle)
      if (!decoded) return null
      lifecycle = decoded
    }
    if (typeof rawParams.drawer === 'string' && rawParams.drawer !== '') {
      const decoded = safeDecodeQueryParam(rawParams.drawer)
      if (!decoded) return null
      const lowerDrawer = decoded.toLowerCase()
      if (VALID_DRAWERS.has(lowerDrawer)) {
        drawer = lowerDrawer
      }
    }
    if (typeof rawParams.view === 'string' && rawParams.view !== '') {
      const decoded = safeDecodeQueryParam(rawParams.view)
      if (!decoded) return null
      const lowerView = decoded.toLowerCase()
      if (VALID_WORK_VIEWS.has(lowerView) || lowerView === 'reconciliation') {
        view = lowerView
      }
    }
    if (typeof rawParams.group_by === 'string' && rawParams.group_by !== '') {
      const decoded = safeDecodeQueryParam(rawParams.group_by)
      if (!decoded) return null
      const lowerGroupBy = decoded.toLowerCase()
      if (VALID_WORK_GROUP_BYS.has(lowerGroupBy)) {
        workGroupBy = lowerGroupBy
      }
    }
  }

  const queryFields = { graphId, product, segment, owner, lifecycle, drawer }
  if (orgId) queryFields.orgId = orgId
  if (view && VALID_WORK_VIEWS.has(view)) queryFields.view = view
  if (workGroupBy) queryFields.groupBy = workGroupBy

  if (segments.length === 1) {
    return { kind: altitudeRedirectSpine ? 'spine' : 'index', id: null, ...queryFields }
  }

  const normalizedKind = normalizeMapKind(segments[1])
  if (!normalizedKind || normalizedKind === 'index') return null

  const effectiveKind = altitudeRedirectSpine ? 'spine' : normalizedKind

  if (effectiveKind === 'data-model' && view === 'reconciliation' && segments.length === 2 && !drawer) {
    queryFields.view = view
  }
  if (segments.length === 2) {
    if (!OPTIONAL_ID_KINDS.has(effectiveKind)) return null
    return { kind: effectiveKind, id: null, ...queryFields }
  }

  if (segments.length !== 3) return null

  const id = safeDecode(segments[2])
  if (!id) return null

  return { kind: effectiveKind, id, ...queryFields }
}

export function buildMapHash({
  kind = 'index',
  id = null,
  graphId = null,
  orgId = null,
  product = null,
  segment = null,
  owner = null,
  lifecycle = null,
  drawer = null,
  view = null,
  groupBy = null,
} = {}) {
  const safeKind = normalizeMapKind(kind) || 'index'
  const cleanId = typeof id === 'string' && id.trim() ? id.trim() : null

  let base = '#/map'
  if (safeKind === 'entity') {
    if (cleanId) {
      base = `#/map/entity/${encodeURIComponent(cleanId)}`
    }
  } else if (safeKind !== 'index') {
    base = cleanId
      ? `#/map/${safeKind}/${encodeURIComponent(cleanId)}`
      : `#/map/${safeKind}`
  }

  const queryParts = []
  if (typeof orgId === 'string' && orgId.trim()) {
    queryParts.push(`org=${encodeURIComponent(orgId.trim())}`)
  }
  if (typeof graphId === 'string' && graphId.trim() && graphId.trim() !== 'default') {
    queryParts.push(`graph=${encodeURIComponent(graphId.trim())}`)
  }
  for (const [k, v] of [
    ['product', product],
    ['segment', segment],
    ['owner', owner],
    ['lifecycle', lifecycle],
  ]) {
    if (typeof v === 'string' && v.trim()) {
      queryParts.push(`${k}=${encodeURIComponent(v.trim())}`)
    }
  }
  if (typeof drawer === 'string' && drawer.trim()) {
    const cleanDrawer = drawer.trim().toLowerCase()
    if (VALID_DRAWERS.has(cleanDrawer)) {
      queryParts.push(`drawer=${encodeURIComponent(cleanDrawer)}`)
    }
  }
  if (safeKind === 'data-model' && view === 'reconciliation' && !cleanId && !drawer) {
    queryParts.push('view=reconciliation')
  }
  if (safeKind === 'work') {
    if (typeof view === 'string' && view.trim().toLowerCase() === 'timeline') {
      queryParts.push('view=timeline')
    }
    if (typeof groupBy === 'string') {
      const cleanGroupBy = groupBy.trim().toLowerCase()
      if (cleanGroupBy === 'feature' || cleanGroupBy === 'owner') {
        queryParts.push(`group_by=${encodeURIComponent(cleanGroupBy)}`)
      }
    }
  }
  return queryParts.length > 0 ? `${base}?${queryParts.join('&')}` : base
}

function defaultStorage() {
  try {
    return typeof window !== 'undefined' && window.sessionStorage ? window.sessionStorage : null
  } catch {
    return null
  }
}

function clearPendingMapHash(storage = defaultStorage()) {
  if (!storage) return
  try {
    storage.removeItem(PENDING_MAP_HASH_KEY)
  } catch {
    /* ignore storage faults */
  }
}

export function savePendingMapHash(rawHash, storage = defaultStorage()) {
  if (!storage) return false
  const parsed = parseMapHash(rawHash)
  if (!parsed) {
    // A non-map bounce must not leave an older deep link behind to resurface
    // after a later re-auth.
    clearPendingMapHash(storage)
    return false
  }
  try {
    storage.setItem(PENDING_MAP_HASH_KEY, buildMapHash(parsed))
    return true
  } catch {
    return false
  }
}

export function consumePendingMapHash(storage = defaultStorage()) {
  if (!storage) return null
  try {
    const val = storage.getItem(PENDING_MAP_HASH_KEY)
    storage.removeItem(PENDING_MAP_HASH_KEY)
    const parsed = parseMapHash(val)
    return parsed ? buildMapHash(parsed) : null
  } catch {
    return null
  }
}

// Resolve the landing Map route once on mount: prefer the URL's own map hash but
// ALWAYS consume (and clear) any pending hash so a saved deep link cannot resurface
// after a later non-map auth bounce.
export function resolveInitialMapRoute(rawHash, storage = defaultStorage()) {
  const fromHash = parseMapHash(rawHash)
  const pending = consumePendingMapHash(storage)
  return fromHash || parseMapHash(pending)
}
