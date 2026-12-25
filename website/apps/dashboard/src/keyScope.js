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


// ── #17317 (Wave 2): full "Writes to" + "Also reads" modal + badges ─────────

export const KEY_WRITES_NONE = 'none'
export const KEY_READS_NONE = 'none'
export const KEY_READS_ALL = 'all'
export const KEY_READS_SELECTED = 'selected'

export function keyWriteGraphOptions(graphs) {
  return [
    { id: KEY_GRAPH_ALL, name: 'All graphs' },
    ...keyGraphOptions(graphs),
    { id: KEY_WRITES_NONE, name: 'None (Read-only)' },
  ]
}

export function keyAlsoReadsGraphs(graphs, writeGraphId) {
  const opts = keyGraphOptions(graphs)
  if (writeGraphId && writeGraphId !== KEY_GRAPH_ALL
      && writeGraphId !== KEY_WRITES_NONE) {
    return opts.filter((g) => g.id !== writeGraphId)
  }
  return opts
}

export function keyMintPayload(writeTo, readMode, readGraphIds) {
  const validIds = (Array.isArray(readGraphIds) ? readGraphIds : [])
    .filter((id) => typeof id === 'string' && id && id !== 'default' && id !== KEY_GRAPH_ALL)
  const uniqueIds = [...new Set(validIds)]
  const writesAll = !writeTo || writeTo === KEY_GRAPH_ALL
  if (writesAll) return {}
  const readOnly = writeTo === KEY_WRITES_NONE
  const primary = readOnly ? null : writeTo
  const payload = {}
  if (primary) payload.graph_id = primary
  payload.scopes = readOnly ? ['graphs:read'] : ['graphs:read', 'graphs:write']
  const mode = readMode || KEY_READS_NONE
  if (readOnly) {
    if (mode === KEY_READS_ALL) {
      payload.read_scope_mode = 'all'
      payload.read_graph_ids = []
    } else {
      payload.read_scope_mode = 'selected'
      payload.read_graph_ids = uniqueIds
    }
    return payload
  }
  // Writes to one graph.
  if (mode === KEY_READS_ALL) {
    payload.read_scope_mode = 'all'
    payload.read_graph_ids = []
  } else if (mode === KEY_READS_SELECTED) {
    const extras = uniqueIds.filter((id) => id !== primary)
    if (extras.length > 0) {
      payload.read_scope_mode = 'selected'
      payload.read_graph_ids = extras
    }
  }
  return payload
}

function _graphName(id, graphs) {
  if (!id) return ''
  const rows = Array.isArray(graphs) ? graphs : []
  const row = rows.find((g) => g && (g.stable_id === id || g.graph_id === id))
  return (row && row.name) || id
}

export function keySummaryLine(writeTo, readMode, readGraphIds, graphs) {
  const writesAll = !writeTo || writeTo === KEY_GRAPH_ALL
  if (writesAll) {
    return 'Read + Write on all graphs: can read and write every graph and manage team settings.'
  }
  const mode = readMode || KEY_READS_NONE
  const ids = (Array.isArray(readGraphIds) ? readGraphIds : [])
    .filter((id) => id && id !== 'default')
  if (writeTo === KEY_WRITES_NONE) {
    if (mode === KEY_READS_ALL) {
      return 'Read-only: can read all graphs but cannot write.'
    }
    if (!ids.length) {
      return 'Read-only: cannot write and has no readable graphs.'
    }
    return `Read-only: can read ${ids.map((id) => _graphName(id, graphs)).join(', ')} but cannot write.`
  }
  const wname = _graphName(writeTo, graphs)
  if (mode === KEY_READS_ALL) {
    return `Read + Write on ${wname}, and can also read all graphs.`
  }
  const extras = mode === KEY_READS_SELECTED ? ids.filter((id) => id !== writeTo) : []
  if (!extras.length) {
    return `Read + Write on ${wname} only.`
  }
  return `Read + Write on ${wname}, and can also read ${extras.map((id) => _graphName(id, graphs)).join(', ')}.`
}

export function keyPermissions(k, graphs) {
  const scopes = Array.isArray(k && k.scopes) ? k.scopes : []
  const hasAll = scopes.length === 0
  const hasRead = hasAll || scopes.includes('graphs:read') || scopes.includes('graphs:write')
  const hasWrite = hasAll || scopes.includes('graphs:write')
  const boundId = k && k.graph_id ? (k.graph_id === 'default' ? '' : k.graph_id) : ''
  let writeLabel = 'None'
  if (hasWrite) {
    writeLabel = boundId ? _graphName(boundId, graphs) : 'All graphs'
  }
  let readLabel = 'No read graphs'
  let exhausted = false
  if (!hasRead) {
    readLabel = 'No read graphs'
    exhausted = true
  } else {
    const mode = (k && k.read_scope_mode) || 'legacy'
    const ids = Array.isArray(k && k.read_graph_ids) ? k.read_graph_ids : []
    if (mode === 'all') {
      readLabel = 'All graphs'
    } else if (mode === 'legacy') {
      if (boundId) readLabel = _graphName(boundId, graphs)
      else readLabel = 'All graphs'
    } else {
      // selected: primary (if bound) first, then granted extras.
      const parsed = ids.filter((id) => typeof id === 'string' && id && id !== 'default')
      const ordered = []
      if (boundId) ordered.push(boundId)
      for (const id of parsed) {
        if (id !== boundId && !ordered.includes(id)) ordered.push(id)
      }
      if (ordered.length === 0) {
        readLabel = 'No read graphs'
        exhausted = true
      } else {
        readLabel = ordered.map((id) => _graphName(id, graphs)).join(', ')
      }
    }
  }
  return { writeLabel, readLabel, exhausted }
}
