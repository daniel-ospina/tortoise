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
