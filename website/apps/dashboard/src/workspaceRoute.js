const PENDING_MAP_HASH_KEY = 'tortoise.pendingMapHash'
const RFC3986_ID_RE = /^[A-Za-z0-9._~:%+-]+$/
const VALID_KINDS = new Set(['goal', 'decision', 'entity', 'model'])

function safeDecode(raw) {
  if (typeof raw !== 'string' || !raw || !RFC3986_ID_RE.test(raw)) return null
  try {
    const decoded = decodeURIComponent(raw)
    return decoded && decoded.trim() ? decoded : null
  } catch {
    return null
  }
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
  if (root !== 'map' && root !== 'workspace') return null

  let graphId = null
  if (queryPart) {
    const params = new URLSearchParams(queryPart)
    const rawGraph = params.get('graph')
    if (rawGraph !== null && rawGraph !== '') {
      const decodedGraph = safeDecode(rawGraph)
      if (!decodedGraph) return null
      graphId = decodedGraph
    }
  }

  if (segments.length === 1) {
    return { kind: 'index', id: null, graphId }
  }
  if (segments.length === 2 && segments[1] === 'model') {
    return { kind: 'model', id: null, graphId }
  }
  if (segments.length !== 3) return null

  const kind = segments[1]
  if (!VALID_KINDS.has(kind)) return null
  const id = safeDecode(segments[2])
  if (!id) return null

  return { kind, id, graphId }
}

export function buildMapHash({ kind = 'index', id = null, graphId = null } = {}) {
  const safeKind = VALID_KINDS.has(kind) ? kind : 'index'
  let base = '#/map'
  if (safeKind === 'model' && !(typeof id === 'string' && id.trim())) {
    base = '#/map/model'
  } else if (safeKind !== 'index' && typeof id === 'string' && id.trim()) {
    base = `#/map/${safeKind}/${encodeURIComponent(id.trim())}`
  }
  if (typeof graphId === 'string' && graphId.trim() && graphId.trim() !== 'default') {
    return `${base}?graph=${encodeURIComponent(graphId.trim())}`
  }
  return base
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
