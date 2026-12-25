// #17295 (Wave 0): API-key access/graph scope derivations.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  KEY_ACCESS_READONLY,
  KEY_ACCESS_READWRITE,
  KEY_GRAPH_ALL,
  keyAccessLabel,
  keyApiGraphId,
  keyGraphLabel,
  keyGraphOptions,
  keyScopePayload,
  KEY_WRITES_NONE,
  KEY_READS_ALL,
  KEY_READS_NONE,
  KEY_READS_SELECTED,
  keyMintPayload,
  keyPermissions,
  keySummaryLine,
  keyAlsoReadsGraphs,
  keyWriteGraphOptions,
} from './keyScope.js'

test('keyScopePayload: four modal combinations map to the exact body', () => {
  assert.deepEqual(keyScopePayload(KEY_ACCESS_READWRITE, KEY_GRAPH_ALL), {})
  assert.deepEqual(keyScopePayload(KEY_ACCESS_READONLY, KEY_GRAPH_ALL), {
    scopes: ['graphs:read'],
  })
  assert.deepEqual(keyScopePayload(KEY_ACCESS_READONLY, 'g_prod'), {
    graph_id: 'g_prod',
    scopes: ['graphs:read'],
  })
  assert.deepEqual(keyScopePayload(KEY_ACCESS_READWRITE, 'g_prod'), {
    graph_id: 'g_prod',
    scopes: ['graphs:read', 'graphs:write'],
  })
  // Legacy callers passing no access/graph keep the legacy full-access body.
  assert.deepEqual(keyScopePayload(undefined, undefined), {})
  // The default sentinel is never submitted as a graph_id.
  assert.deepEqual(keyScopePayload(KEY_ACCESS_READONLY, 'default'), {
    scopes: ['graphs:read'],
  })
})

test('keyGraphOptions: active graphs only, real id, never literal default', () => {
  const opts = keyGraphOptions([
    { graph_id: 'default', stable_id: 'g_def', name: 'Prod', kind: 'default', status: 'active' },
    { graph_id: 'g_dev', name: 'Dev', kind: 'custom', status: 'active' },
    { graph_id: 'default', name: 'Derived', kind: 'default', status: 'active' },
    { graph_id: 'g_gone', name: 'Gone', kind: 'custom', status: 'deleted' },
  ])
  assert.deepEqual(opts, [
    { id: 'g_def', name: 'Prod' },
    { id: 'g_dev', name: 'Dev' },
  ])
  assert.equal(keyApiGraphId({ graph_id: 'default' }), 'default')
})

test('keyAccessLabel: plain-English badge for each key shape', () => {
  assert.equal(keyAccessLabel({ scopes: [] }), 'Full access')
  assert.equal(keyAccessLabel({}), 'Full access')
  assert.equal(keyAccessLabel({ scopes: ['graphs:read'] }), 'Read-only')
  assert.equal(keyAccessLabel({ scopes: ['graphs:read', 'graphs:write'] }), 'Read + Write')
  assert.equal(keyAccessLabel({ scopes: ['keys:manage'] }), 'Custom')
  // An admin scope alongside graphs:read must never be badged Read-only.
  assert.equal(keyAccessLabel({ scopes: ['graphs:read', 'keys:manage'] }), 'Custom')
  assert.equal(keyAccessLabel({ scopes: ['graphs:read', 'graphs:write', 'team:manage'] }), 'Custom')
})

test('keyGraphLabel: All graphs for org-wide, graph name for bound real id', () => {
  const graphs = [
    { graph_id: 'default', stable_id: 'g_def', name: 'Prod' },
    { graph_id: 'g_dev', name: 'Dev' },
  ]
  assert.equal(keyGraphLabel({ graph_id: null }, graphs), 'All graphs')
  assert.equal(keyGraphLabel({ graph_id: 'g_def' }, graphs), 'Prod')
  assert.equal(keyGraphLabel({ graph_id: 'g_dev' }, graphs), 'Dev')
  assert.equal(keyGraphLabel({ graph_id: 'g_unknown' }, graphs), 'g_unknown')
})


test('keyMintPayload: Writes to All graphs is the legacy full-access body', () => {
  assert.deepEqual(keyMintPayload(KEY_GRAPH_ALL, KEY_READS_NONE, []), {})
  assert.deepEqual(keyMintPayload(KEY_GRAPH_ALL, KEY_READS_ALL, []), {})
})

test('keyMintPayload: Writes to None (Read-only) + Also reads variants', () => {
  assert.deepEqual(keyMintPayload(KEY_WRITES_NONE, KEY_READS_NONE, []), {
    scopes: ['graphs:read'], read_scope_mode: 'selected', read_graph_ids: [],
  })
  assert.deepEqual(keyMintPayload(KEY_WRITES_NONE, KEY_READS_ALL, []), {
    scopes: ['graphs:read'], read_scope_mode: 'all', read_graph_ids: [],
  })
  assert.deepEqual(keyMintPayload(KEY_WRITES_NONE, KEY_READS_SELECTED, ['g_a', 'g_a', 'default']), {
    scopes: ['graphs:read'], read_scope_mode: 'selected', read_graph_ids: ['g_a'],
  })
})

test('keyMintPayload: Writes to a graph + Also reads variants', () => {
  assert.deepEqual(keyMintPayload('g_w', KEY_READS_NONE, []), {
    graph_id: 'g_w', scopes: ['graphs:read', 'graphs:write'],
  })
  assert.deepEqual(keyMintPayload('g_w', KEY_READS_ALL, []), {
    graph_id: 'g_w', scopes: ['graphs:read', 'graphs:write'],
    read_scope_mode: 'all', read_graph_ids: [],
  })
  assert.deepEqual(keyMintPayload('g_w', KEY_READS_SELECTED, ['g_w', 'g_x']), {
    graph_id: 'g_w', scopes: ['graphs:read', 'graphs:write'],
    read_scope_mode: 'selected', read_graph_ids: ['g_x'],
  })
  // Selecting only the write graph = no extra reads (legacy read-selected primary).
  assert.deepEqual(keyMintPayload('g_w', KEY_READS_SELECTED, ['g_w']), {
    graph_id: 'g_w', scopes: ['graphs:read', 'graphs:write'],
  })
})

test('keyWriteGraphOptions / keyAlsoReadsGraphs', () => {
  const graphs = [
    { graph_id: 'default', stable_id: 'g_def', name: 'Prod' },
    { graph_id: 'g_w', name: 'Write graph' },
    { graph_id: 'g_x', name: 'Other graph' },
  ]
  assert.deepEqual(keyWriteGraphOptions(graphs).map((g) => g.id), ['all', 'g_def', 'g_w', 'g_x', 'none'])
  assert.deepEqual(keyAlsoReadsGraphs(graphs, 'g_w').map((g) => g.id), ['g_def', 'g_x'])
  assert.deepEqual(keyAlsoReadsGraphs(graphs, KEY_WRITES_NONE).map((g) => g.id), ['g_def', 'g_w', 'g_x'])
})

test('keyPermissions: exact write/read badges incl. exhausted grant', () => {
  const graphs = [
    { graph_id: 'default', stable_id: 'g_def', name: 'Prod' },
    { graph_id: 'g_w', name: 'Write graph' },
    { graph_id: 'g_x', name: 'Other graph' },
  ]
  assert.deepEqual(keyPermissions({ scopes: [], graph_id: null }, graphs),
    { writeLabel: 'All graphs', readLabel: 'All graphs', exhausted: false })
  assert.deepEqual(keyPermissions({
    scopes: ['graphs:read'], read_scope_mode: 'selected', read_graph_ids: [],
  }, graphs), { writeLabel: 'None', readLabel: 'No read graphs', exhausted: true })
  assert.deepEqual(keyPermissions({
    scopes: ['graphs:read', 'graphs:write'], graph_id: 'g_w',
    read_scope_mode: 'selected', read_graph_ids: ['g_x'],
  }, graphs), { writeLabel: 'Write graph', readLabel: 'Write graph, Other graph', exhausted: false })
  assert.deepEqual(keyPermissions({
    scopes: ['graphs:read'], read_scope_mode: 'all', read_graph_ids: [],
  }, graphs), { writeLabel: 'None', readLabel: 'All graphs', exhausted: false })
})

test('keySummaryLine: plain-English summary for each shape', () => {
  const graphs = [{ graph_id: 'g_w', name: 'Write graph' }]
  assert.match(keySummaryLine('all', KEY_READS_NONE, [], graphs), /all graphs/i)
  assert.match(keySummaryLine(KEY_WRITES_NONE, KEY_READS_NONE, [], graphs), /no readable graphs/i)
  assert.match(keySummaryLine(KEY_WRITES_NONE, KEY_READS_ALL, [], graphs), /read all graphs/i)
  assert.match(keySummaryLine('g_w', KEY_READS_NONE, [], graphs), /Write graph only/)
})
