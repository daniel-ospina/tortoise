import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  repoRoutingEnabled,
  repoRoutingGraphOptions,
  repoRoutingKeyForShort,
  repoRoutingTargetForShort,
  nextRepoRoutingMap,
} from './repoGraphRouting.js'

const rows = [
  { graph_id: 'default', stable_id: 'g_aaaaaaaaaaaaaaaa', name: 'Default', kind: 'default', status: 'active' },
  { graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom', status: 'active' },
  { graph_id: 'g_cccccccccccccccc', name: 'Trash', kind: 'custom', status: 'deleted' },
  { graph_id: 'default', name: 'Unbound sentinel', kind: 'default', status: 'active' },
]

test('#17319 repo routing offers only active real-id graphs and enables on >1', () => {
  const options = repoRoutingGraphOptions(rows)
  assert.deepEqual(options, [
    { id: 'g_aaaaaaaaaaaaaaaa', name: 'Default' },
    { id: 'g_bbbbbbbbbbbbbbbb', name: 'Research' },
  ])
  assert.equal(repoRoutingEnabled(rows), true)
  assert.equal(repoRoutingEnabled([rows[0]]), false)
  assert.equal(repoRoutingEnabled([]), false)
})

test('#17319 per-repo routing matches canonical full keys / short fallback', () => {
  const map = { 'acme/repo1': 'g_bbbbbbbbbbbbbbbb' }
  assert.equal(repoRoutingKeyForShort(map, 'repo1', 'Acme'), 'acme/repo1')
  assert.equal(repoRoutingKeyForShort(map, 'repo1', null), 'acme/repo1')
  assert.equal(repoRoutingTargetForShort(map, 'repo1', 'acme'), 'g_bbbbbbbbbbbbbbbb')
  assert.equal(repoRoutingKeyForShort(map, 'Repo1', 'acme'), 'acme/repo1')
})

test('#17319 next map sets/clears a target and keeps unrelated routes', () => {
  const current = { 'acme/repo1': 'g_bbbbbbbbbbbbbbbb' }
  const set = nextRepoRoutingMap(current, { repo: 'repo2', org: 'acme', graphId: 'g_cccccccccccccccc' })
  assert.deepEqual(set, {
    'acme/repo1': 'g_bbbbbbbbbbbbbbbb',
    'acme/repo2': 'g_cccccccccccccccc',
  })
  const cleared = nextRepoRoutingMap(set, { repo: 'repo1', org: 'acme', graphId: '' })
  assert.deepEqual(cleared, { 'acme/repo2': 'g_cccccccccccccccc' })
})
