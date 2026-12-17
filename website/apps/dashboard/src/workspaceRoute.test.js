import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  parseMapHash,
  buildMapHash,
  savePendingMapHash,
  consumePendingMapHash,
  resolveInitialMapRoute,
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
  assert.deepEqual(parseMapHash('#/map/model'), { kind: 'model', id: null, graphId: null })
  assert.deepEqual(parseMapHash('#/map/model/product-strategy%3Aproduct?graph=g9'), {
    kind: 'model',
    id: 'product-strategy:product',
    graphId: 'g9',
  })
  assert.equal(parseMapHash('#/map/goal/%ZZ'), null)
  assert.equal(parseMapHash('#/overview'), null)
  assert.equal(parseMapHash('#access_token=secret'), null)
  assert.equal(parseMapHash(''), null)
})

test('buildMapHash constructs canonical #/map/... routes and omits default graph param', () => {
  assert.equal(buildMapHash({ kind: 'index' }), '#/map')
  assert.equal(buildMapHash({ kind: 'model' }), '#/map/model')
  assert.equal(buildMapHash({ kind: 'model', id: 'dev:issue', graphId: 'eng' }), '#/map/model/dev%3Aissue?graph=eng')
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

test('savePendingMapHash clears a stale pending entry when the current hash is not a map route', () => {
  const storage = makeMemoryStorage()
  assert.equal(savePendingMapHash('#/map/goal/g1', storage), true)
  assert.equal(savePendingMapHash('#/overview', storage), false)
  assert.equal(storage.getItem('tortoise.pendingMapHash'), null)
  assert.equal(consumePendingMapHash(storage), null)
})

test('resolveInitialMapRoute consumes the pending hash even when the landing hash already parses as a map route', () => {
  const storage = makeMemoryStorage()
  savePendingMapHash('#/map/goal/stale?graph=old', storage)
  assert.deepEqual(resolveInitialMapRoute('#/map/goal/landing', storage), {
    kind: 'goal',
    id: 'landing',
    graphId: null,
  })
  assert.equal(storage.getItem('tortoise.pendingMapHash'), null)
  assert.equal(resolveInitialMapRoute('#/overview', storage), null)
})

test('resolveInitialMapRoute falls back to the pending map hash on a non-map landing and consumes it once', () => {
  const storage = makeMemoryStorage()
  savePendingMapHash('#/workspace/decision/dec-9?graph=g2', storage)
  assert.deepEqual(resolveInitialMapRoute('#/overview', storage), {
    kind: 'decision',
    id: 'dec-9',
    graphId: 'g2',
  })
  assert.equal(storage.getItem('tortoise.pendingMapHash'), null)
  assert.equal(resolveInitialMapRoute('#/overview', storage), null)
})
