import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  parseMapHash,
  buildMapHash,
  normalizeMapKind,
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

const EMPTY_QUERY = {
  graphId: null,
  product: null,
  segment: null,
  owner: null,
  lifecycle: null,
  drawer: null,
}

test('parseMapHash handles Phase-1 canonical routes, legacy aliases, RFC 3986 IDs, and query params without throwing on invalid %', () => {
  assert.deepEqual(parseMapHash('#/map'), { kind: 'index', id: null, ...EMPTY_QUERY })
  assert.deepEqual(parseMapHash('#/workspace'), { kind: 'index', id: null, ...EMPTY_QUERY })

  // Canonical Phase-1 routes (optional :id on goals/work/decisions/data-model)
  assert.deepEqual(parseMapHash('#/map/goals'), { kind: 'goals', id: null, ...EMPTY_QUERY })
  assert.deepEqual(parseMapHash('#/map/goals/obj-123_~.:%2B%2F'), {
    kind: 'goals',
    id: 'obj-123_~.:+/',
    ...EMPTY_QUERY,
  })
  assert.deepEqual(parseMapHash('#/map/work'), { kind: 'work', id: null, ...EMPTY_QUERY })
  assert.deepEqual(parseMapHash('#/map/work/epic-42?graph=eng_prod&lifecycle=active&owner=team_1'), {
    kind: 'work',
    id: 'epic-42',
    ...EMPTY_QUERY,
    graphId: 'eng_prod',
    lifecycle: 'active',
    owner: 'team_1',
  })
  assert.deepEqual(parseMapHash('#/map/decisions'), { kind: 'decisions', id: null, ...EMPTY_QUERY })
  assert.deepEqual(
    parseMapHash('#/map/decisions/evt:abc-1?graph=eng_prod&product=Core%20API&segment=Enterprise&drawer=clarify'),
    {
      kind: 'decisions',
      id: 'evt:abc-1',
      graphId: 'eng_prod',
      product: 'Core API',
      segment: 'Enterprise',
      owner: null,
      lifecycle: null,
      drawer: 'clarify',
    },
  )
  assert.deepEqual(parseMapHash('#/map/data-model'), { kind: 'data-model', id: null, ...EMPTY_QUERY })
  assert.deepEqual(parseMapHash('#/map/data-model/product-strategy%3Aproduct?graph=g9'), {
    kind: 'data-model',
    id: 'product-strategy:product',
    ...EMPTY_QUERY,
    graphId: 'g9',
  })
  assert.deepEqual(parseMapHash('#/workspace/entity/pt-7?graph=team_2&drawer=supersession'), {
    kind: 'entity',
    id: 'pt-7',
    ...EMPTY_QUERY,
    graphId: 'team_2',
    drawer: 'supersession',
  })

  // Legacy route normalization (#/map/goal/:id -> goals, #/map/decision/:id -> decisions, #/map/model -> data-model)
  assert.deepEqual(parseMapHash('#/map/goal/obj-123_~.:%2B%2F'), {
    kind: 'goals',
    id: 'obj-123_~.:+/',
    ...EMPTY_QUERY,
  })
  assert.deepEqual(parseMapHash('#/map/decision/evt:abc-1?graph=eng_prod'), {
    kind: 'decisions',
    id: 'evt:abc-1',
    ...EMPTY_QUERY,
    graphId: 'eng_prod',
  })
  assert.deepEqual(parseMapHash('#/map/model'), { kind: 'data-model', id: null, ...EMPTY_QUERY })
  assert.deepEqual(parseMapHash('#/map/model/product-strategy%3Aproduct?graph=g9'), {
    kind: 'data-model',
    id: 'product-strategy:product',
    ...EMPTY_QUERY,
    graphId: 'g9',
  })

  // Unknown drawer ignored safely; invalid percent encodings / non-map hashes rejected
  assert.deepEqual(parseMapHash('#/map/goals/g1?drawer=invalid_drawer'), {
    kind: 'goals',
    id: 'g1',
    ...EMPTY_QUERY,
  })
  assert.equal(parseMapHash('#/map/entity'), null)
  assert.equal(parseMapHash('#/map/goal/%ZZ'), null)
  assert.equal(parseMapHash('#/map/goals/g1?product=%ZZ'), null)
  assert.equal(parseMapHash('#/overview'), null)
  assert.equal(parseMapHash('#access_token=secret'), null)
  assert.equal(parseMapHash(''), null)
})

test('buildMapHash constructs canonical Phase-1 #/map/... routes, normalizes legacy aliases, preserves query params, and omits default graph', () => {
  assert.equal(normalizeMapKind('goal'), 'goals')
  assert.equal(normalizeMapKind('decision'), 'decisions')
  assert.equal(normalizeMapKind('model'), 'data-model')
  assert.equal(normalizeMapKind('work'), 'work')

  assert.equal(buildMapHash({ kind: 'index' }), '#/map')
  assert.equal(buildMapHash({ kind: 'model' }), '#/map/data-model')
  assert.equal(buildMapHash({ kind: 'data-model' }), '#/map/data-model')
  assert.equal(
    buildMapHash({ kind: 'model', id: 'dev:issue', graphId: 'eng' }),
    '#/map/data-model/dev%3Aissue?graph=eng',
  )
  assert.equal(buildMapHash({ kind: 'goal', id: 'g 1' }), '#/map/goals/g%201')
  assert.equal(buildMapHash({ kind: 'goals', id: 'g1', graphId: 'default' }), '#/map/goals/g1')
  assert.equal(buildMapHash({ kind: 'work', id: 'w-1' }), '#/map/work/w-1')
  assert.equal(buildMapHash({ kind: 'work' }), '#/map/work')
  assert.equal(
    buildMapHash({
      kind: 'decision',
      id: 'dec:1',
      graphId: 'eng',
      product: 'Core API',
      segment: 'SMB',
      owner: 'team_a',
      lifecycle: 'include_drafts',
      drawer: 'drift',
    }),
    '#/map/decisions/dec%3A1?graph=eng&product=Core%20API&segment=SMB&owner=team_a&lifecycle=include_drafts&drawer=drift',
  )
  assert.equal(buildMapHash({ kind: 'decisions', drawer: 'unknown' }), '#/map/decisions')
  assert.equal(buildMapHash({ kind: 'data-model', drawer: 'clarify' }), '#/map/data-model?drawer=clarify')
  assert.equal(
    buildMapHash({ kind: 'entity', id: 'ent_1', drawer: 'clarify' }),
    '#/map/entity/ent_1?drawer=clarify',
  )
})

test('savePendingMapHash and consumePendingMapHash round-trip and normalize valid map routes once through storage', () => {
  const storage = makeMemoryStorage()
  savePendingMapHash('#/overview', storage)
  assert.equal(consumePendingMapHash(storage), null)

  savePendingMapHash('#/workspace/decision/dec-9?graph=g2&owner=squad-1&drawer=clarify', storage)
  const consumed = consumePendingMapHash(storage)
  assert.equal(consumed, '#/map/decisions/dec-9?graph=g2&owner=squad-1&drawer=clarify')
  assert.equal(consumePendingMapHash(storage), null)
})

test('the onboarding map keeps its organization through a sign-in round trip', () => {
  const storage = makeMemoryStorage()
  const hash = buildMapHash({ kind: 'spine', orgId: 'team_o' })
  assert.equal(hash, '#/map/spine?org=team_o')
  assert.equal(parseMapHash('#/map/spine/obj_42?org=team_o&graph=g7').orgId, 'team_o')
  assert.equal(
    buildMapHash({ kind: 'spine', id: 'obj_42', graphId: 'g7', orgId: 'team_o' }),
    '#/map/spine/obj_42?org=team_o&graph=g7',
  )
  assert.equal(parseMapHash('#/map?altitude=spine&org=team_o').orgId, 'team_o')
  assert.equal(savePendingMapHash(hash, storage), true)
  assert.equal(resolveInitialMapRoute('', storage).orgId, 'team_o')
  assert.equal(buildMapHash({ kind: 'decisions', orgId: 'team_o' }), '#/map/decisions?org=team_o')
  assert.equal(parseMapHash('#/map/decisions?org=team_o').orgId, 'team_o')
  assert.equal(savePendingMapHash('#/map/decisions?org=team_o', storage), true)
  assert.equal(resolveInitialMapRoute('', storage).orgId, 'team_o')
  assert.equal(resolveInitialMapRoute('', storage), null)
})

test('work timeline view and owner group_by query params parse, validate, build, and round-trip cleanly', () => {
  assert.deepEqual(parseMapHash('#/map/work?view=timeline&group_by=owner'), {
    kind: 'work',
    id: null,
    ...EMPTY_QUERY,
    view: 'timeline',
    groupBy: 'owner',
  })
  assert.deepEqual(parseMapHash('#/map/work/epic-1?view=CASCADE&group_by=FEATURE'), {
    kind: 'work',
    id: 'epic-1',
    ...EMPTY_QUERY,
    view: 'cascade',
    groupBy: 'feature',
  })
  // Unknown values are ignored safely, invalid percent encodings return null
  assert.deepEqual(parseMapHash('#/map/work?view=kanban&group_by=sprint'), {
    kind: 'work',
    id: null,
    ...EMPTY_QUERY,
  })
  assert.equal(parseMapHash('#/map/work?view=%ZZ'), null)
  assert.equal(parseMapHash('#/map/work?group_by=%ZZ'), null)

  // Defaults omitted so #/map/work remains byte-identical; non-work kinds omit view/group_by
  assert.equal(buildMapHash({ kind: 'work', view: 'cascade', groupBy: 'goal' }), '#/map/work')
  assert.equal(buildMapHash({ kind: 'work', view: 'timeline' }), '#/map/work?view=timeline')
  assert.equal(
    buildMapHash({ kind: 'work', id: 'epic-7', view: 'timeline', groupBy: 'owner', owner: 'team_a' }),
    '#/map/work/epic-7?owner=team_a&view=timeline&group_by=owner',
  )
  assert.equal(buildMapHash({ kind: 'goals', view: 'timeline', groupBy: 'owner' }), '#/map/goals')

  const storage = makeMemoryStorage()
  savePendingMapHash('#/map/work?view=timeline&group_by=owner', storage)
  assert.equal(consumePendingMapHash(storage), '#/map/work?view=timeline&group_by=owner')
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
    kind: 'goals',
    id: 'landing',
    ...EMPTY_QUERY,
  })
  assert.equal(storage.getItem('tortoise.pendingMapHash'), null)
  assert.equal(resolveInitialMapRoute('#/overview', storage), null)
})

test('resolveInitialMapRoute falls back to the pending map hash on a non-map landing and consumes it once', () => {
  const storage = makeMemoryStorage()
  savePendingMapHash('#/workspace/decision/dec-9?graph=g2', storage)
  assert.deepEqual(resolveInitialMapRoute('#/overview', storage), {
    kind: 'decisions',
    id: 'dec-9',
    ...EMPTY_QUERY,
    graphId: 'g2',
  })
  assert.equal(storage.getItem('tortoise.pendingMapHash'), null)
  assert.equal(resolveInitialMapRoute('#/overview', storage), null)
})

test('Wave 3A Business Spine canonical URLs, ?drawer=supersession, and ?altitude=spine redirect', () => {
  assert.deepEqual(parseMapHash('#/map/spine'), {
    kind: 'spine',
    id: null,
    ...EMPTY_QUERY,
  })
  assert.deepEqual(parseMapHash('#/map/spine/obj_42?drawer=supersession&graph=g7'), {
    kind: 'spine',
    id: 'obj_42',
    ...EMPTY_QUERY,
    graphId: 'g7',
    drawer: 'supersession',
  })
  assert.equal(
    buildMapHash({ kind: 'spine', id: 'obj_42', graphId: 'g7', drawer: 'supersession' }),
    '#/map/spine/obj_42?graph=g7&drawer=supersession',
  )
  // Legacy ?altitude=spine query redirects cleanly to kind='spine'
  assert.deepEqual(parseMapHash('#/map?altitude=spine&segment=seg-1'), {
    kind: 'spine',
    id: null,
    ...EMPTY_QUERY,
    segment: 'seg-1',
  })
  assert.deepEqual(parseMapHash('#/map/data-model?altitude=spine'), {
    kind: 'spine',
    id: null,
    ...EMPTY_QUERY,
  })
})

test('people and people-roles routes parse and round-trip cleanly with optional personId and focus filters', () => {
  assert.equal(normalizeMapKind('people'), 'people')
  assert.equal(normalizeMapKind('people-roles'), 'people')
  assert.deepEqual(parseMapHash('#/map/people'), {
    kind: 'people',
    id: null,
    ...EMPTY_QUERY,
  })
  assert.deepEqual(parseMapHash('#/map/people-roles?product=Core&graph=g5'), {
    kind: 'people',
    id: null,
    ...EMPTY_QUERY,
    product: 'Core',
    graphId: 'g5',
  })
  assert.deepEqual(parseMapHash('#/map/people/subj%3Aalice?graph=g5'), {
    kind: 'people',
    id: 'subj:alice',
    ...EMPTY_QUERY,
    graphId: 'g5',
  })
  assert.equal(
    buildMapHash({ kind: 'people-roles', id: 'subj:alice', graphId: 'g5', product: 'Core' }),
    '#/map/people/subj%3Aalice?graph=g5&product=Core',
  )
  assert.equal(buildMapHash({ kind: 'people' }), '#/map/people')
})
