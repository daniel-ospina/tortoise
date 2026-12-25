// #17295 (Wave 0): API-key access/graph scope derivations (pure, node --test).
//
// The Create API key modal submits one of four shapes:
//   Read + Write + All graphs  -> legacy full-access payload (no scopes/graph)
//   Read-only + All graphs     -> { scopes: ["graphs:read"] }
//   Read-only + graph g_...    -> { graph_id: g_..., scopes: ["graphs:read"] }
//   Read + Write + graph g_... -> { graph_id: g_..., scopes: ["graphs:read", "graphs:write"] }
// A graph option value always uses the row's real id (stable_id || graph_id)
// and never the literal "default" sentinel.

export const KEY_ACCESS_READWRITE = 'readwrite'
export const KEY_ACCESS_READONLY = 'readonly'
export const KEY_GRAPH_ALL = 'all'

export function keyApiGraphId(g) {
  if (!g) return ''
  const id = g.stable_id || g.graph_id || ''
  return id
}

export function keyGraphOptions(graphs) {
  const rows = Array.isArray(graphs) ? graphs : []
  return rows
    .filter((g) => g && (g.status || 'active') === 'active')
    .map((g) => ({
      id: keyApiGraphId(g),
      name: g.name || keyApiGraphId(g) || g.graph_id || '',
    }))
    .filter((g) => g.id && g.id !== 'default')
}

export function keyScopePayload(access, graphId) {
  const selectedGraph = (graphId && graphId !== KEY_GRAPH_ALL
    && graphId !== 'default') ? graphId : null
  const readonly = access === KEY_ACCESS_READONLY
  if (!readonly && !selectedGraph) return {}
  const payload = {}
  if (selectedGraph) payload.graph_id = selectedGraph
  payload.scopes = readonly
    ? ['graphs:read']
    : ['graphs:read', 'graphs:write']
  return payload
}

export function keyAccessLabel(k) {
  const scopes = Array.isArray(k && k.scopes) ? k.scopes : []
  if (scopes.length === 0) return 'Full access'
  // Any non-data scope (keys:manage, team:manage, graphs:delete, …) is
  // broader than a read-only data credential — never badge it Read-only.
  if (scopes.some((s) => s !== 'graphs:read' && s !== 'graphs:write')) {
    return 'Custom'
  }
  if (scopes.includes('graphs:write')) return 'Read + Write'
  if (scopes.includes('graphs:read')) return 'Read-only'
  return 'Custom'
}

export function keyGraphLabel(k, graphs) {
  const gid = k && k.graph_id
  if (!gid) return 'All graphs'
  const rows = Array.isArray(graphs) ? graphs : []
  const row = rows.find((g) => g && (g.stable_id === gid || g.graph_id === gid))
  return (row && row.name) || gid
}
