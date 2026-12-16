import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  parseMapHash,
  buildMapHash,
  savePendingMapHash,
  consumePendingMapHash,
} from './workspaceRoute.js'

function makeMemoryStorage() {
  const store = new Map()
  return {
    getItem(k) { return store.has(k) ? store.get(k) : null },
    setItem(k, v) { store.set(k, String(v)) },
    removeItem(k) { store.delete(k) },
  }
}

test('parseMapHash handles #/map, #/workspace alias, RFC 3986 IDs, and ?graph= without throwing on invalid %', () => {
  assert.deepEqual(parseMapHash('#/map'), { kind: 'index', id: null, graphId: null })
  assert.deepEqual(parseMapHash('#/workspace'), { kind: 'index', id: null, graphId: null })
  assert.deepEqual(parseMapHash('#/map/goal/obj-123_~.:%2B%2F'), {
    kind: 'goal',
    id: 'obj-123_~.:+/',
    graphId: null,
  })
  assert.deepEqual(parseMapHash('#/map/decision/evt:abc-1?graph=eng_prod'), {
    kind: 'decision',
    id: 'evt:abc-1',
    graphId: 'eng_prod',
  })
  assert.deepEqual(parseMapHash('#/workspace/entity/pt-7?graph=team_2'), {
    kind: 'entity',
    id: 'pt-7',
    graphId: 'team_2',
  })
  assert.equal(parseMapHash('#/map/goal/%ZZ'), null)
  assert.equal(parseMapHash('#/overview'), null)
  assert.equal(parseMapHash('#access_token=secret'), null)
  assert.equal(parseMapHash(''), null)
})

test('buildMapHash constructs canonical #/map/... routes and omits default graph param', () => {
  assert.equal(buildMapHash({ kind: 'index' }), '#/map')
  assert.equal(buildMapHash({ kind: 'goal', id: 'g 1' }), '#/map/goal/g%201')
  assert.equal(buildMapHash({ kind: 'goal', id: 'g1', graphId: 'default' }), '#/map/goal/g1')
  assert.equal(buildMapHash({ kind: 'decision', id: 'dec:1', graphId: 'eng' }), '#/map/decision/dec%3A1?graph=eng')
})

test('savePendingMapHash and consumePendingMapHash round-trip valid map routes once through storage', () => {
  const storage = makeMemoryStorage()
  savePendingMapHash('#/overview', storage)
  assert.equal(consumePendingMapHash(storage), null)

  savePendingMapHash('#/workspace/decision/dec-9?graph=g2', storage)
  const consumed = consumePendingMapHash(storage)
  assert.equal(consumed, '#/map/decision/dec-9?graph=g2')
  assert.equal(consumePendingMapHash(storage), null)
})
