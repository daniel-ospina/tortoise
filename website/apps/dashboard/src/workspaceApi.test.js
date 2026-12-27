import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  WorkspaceApiError,
  clearWorkspaceApiCache,
  createWorkspaceApi,
} from './workspaceApi.js'

function jsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() {
      return body
    },
  }
}

function makeFetch(handler) {
  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    return handler(url, init, calls.length)
  }
  return { fetchImpl, calls }
}

test('concurrent identical GETs share one fetch and short TTL reuses the response', async () => {
  const orgId = `org-dedupe-${Date.now()}-${Math.random()}`
  let release
  const gate = new Promise((resolve) => { release = resolve })
  const { fetchImpl, calls } = makeFetch(async () => {
    await gate
    return jsonResponse({ goals: [], count: 0 })
  })
  const api = createWorkspaceApi({ orgId, fetchImpl, cacheTtlMs: 1000 })

  const p1 = api.listGoals({})
  const p2 = api.listGoals({})
  release()
  const [r1, r2] = await Promise.all([p1, p2])
  assert.deepEqual(r1, { goals: [], count: 0 })
  assert.deepEqual(r2, { goals: [], count: 0 })
  assert.equal(calls.length, 1, 'concurrent identical GETs must coalesce')

  const r3 = await api.listGoals({})
  assert.deepEqual(r3, { goals: [], count: 0 })
  assert.equal(calls.length, 1, 'repeat GET inside TTL must reuse cache')
})

test('cache expires after TTL and distinct org/graph scopes do not share entries', async () => {
  const orgId = `org-scope-${Date.now()}-${Math.random()}`
  const { fetchImpl, calls } = makeFetch(async () => jsonResponse({ ok: true }))
  const api = createWorkspaceApi({ orgId, fetchImpl, cacheTtlMs: 25 })
  await api.getFocusOptions({})
  await api.getFocusOptions({})
  assert.equal(calls.length, 1)
  await new Promise((resolve) => setTimeout(resolve, 40))
  await api.getFocusOptions({})
  assert.equal(calls.length, 2, 'expired cache entry must refetch')

  const orgB = createWorkspaceApi({ orgId: `${orgId}-b`, fetchImpl, cacheTtlMs: 1000 })
  const graphA = createWorkspaceApi({ orgId, graphId: 'graph-a', fetchImpl, cacheTtlMs: 1000 })
  const graphB = createWorkspaceApi({ orgId, graphId: 'graph-b', fetchImpl, cacheTtlMs: 1000 })
  await orgB.getFocusOptions({})
  await graphA.getFocusOptions({})
  await graphB.getFocusOptions({})
  assert.equal(calls.length, 5, 'org and graph scopes must be cached separately')
})

test('mutations invalidate cached and in-flight GETs and stale reads cannot evict fresh data', async () => {
  const orgId = `org-mut-${Date.now()}-${Math.random()}`
  let goalsVersion = 1
  let holdRead = true
  let releaseRead
  const { fetchImpl, calls } = makeFetch(async (url, init) => {
    if ((init.method || 'GET') === 'POST') {
      goalsVersion += 1
      return jsonResponse({ created: true })
    }
    const versionAtStart = goalsVersion
    if (holdRead) {
      await new Promise((resolve) => { releaseRead = resolve })
    }
    return jsonResponse({ goals: [versionAtStart], count: 1 })
  })
  const api = createWorkspaceApi({ orgId, fetchImpl, cacheTtlMs: 1000 })

  const staleInflight = api.listGoals({})
  await new Promise((resolve) => setTimeout(resolve, 0))
  assert.ok(releaseRead, 'pre-mutation GET should be in flight')
  await api.createGoal({ title: 'Ship it' })

  holdRead = false
  const fresh = await api.listGoals({})
  assert.deepEqual(fresh.goals, [2], 'mutation must invalidate cached/in-flight GET')

  releaseRead()
  const stale = await staleInflight
  assert.deepEqual(stale.goals, [1], 'the in-flight read resolves its caller')

  const again = await api.listGoals({})
  assert.deepEqual(again.goals, [2], 'stale read must not evict post-mutation cache entry')
  assert.equal(
    calls.filter((c) => (c.init.method || 'GET') === 'GET').length,
    2,
    'fresh entry should still be cached after stale read settled',
  )
})

test('a rejecting GET clears cache/in-flight state so the next call retries', async () => {
  const orgId = `org-reject-${Date.now()}-${Math.random()}`
  let fail = true
  let calls = 0
  const fetchImpl = async () => {
    calls += 1
    if (fail) return jsonResponse({ detail: 'boom' }, 503)
    return jsonResponse({ goals: [], count: 0 })
  }
  const api = createWorkspaceApi({ orgId, fetchImpl, cacheTtlMs: 1000 })
  await assert.rejects(() => api.listGoals({}), (err) => err instanceof WorkspaceApiError && err.status === 503)
  fail = false
  const data = await api.listGoals({})
  assert.deepEqual(data, { goals: [], count: 0 })
  assert.equal(calls, 2, 'rejected GET must not stay cached/in-flight')
})

test('explicit clear helper drops the cached entry and non-GET errors still propagate', async () => {
  const orgId = `org-clear-${Date.now()}-${Math.random()}`
  const { fetchImpl, calls } = makeFetch(async (url, init) => {
    if ((init.method || 'GET') === 'DELETE') {
      return jsonResponse({ detail: { message: 'nope' } }, 409)
    }
    return jsonResponse({ goals: [], count: 0 })
  })
  const api = createWorkspaceApi({ orgId, fetchImpl, cacheTtlMs: 1000 })
  await api.listGoals({})
  await api.listGoals({})
  assert.equal(calls.length, 1)
  api.clearCache()
  await api.listGoals({})
  assert.equal(calls.length, 2)

  await assert.rejects(
    () => api.deleteOperator('op-1'),
    (err) => err instanceof WorkspaceApiError && err.status === 409 && /nope/.test(err.message),
  )
  clearWorkspaceApiCache({ orgId })
})

test('switching org/graph scope invalidates cached entries so switching back refetches', async () => {
  const orgId = `org-switch-${Date.now()}-${Math.random()}`
  const { fetchImpl, calls } = makeFetch(async () => jsonResponse({ ok: true }))
  const apiA = createWorkspaceApi({ orgId, graphId: 'graph-a', fetchImpl, cacheTtlMs: 5000 })
  await apiA.getFocusOptions({})
  assert.equal(calls.length, 1)

  const apiB = createWorkspaceApi({ orgId, graphId: 'graph-b', fetchImpl, cacheTtlMs: 5000 })
  await apiB.getFocusOptions({})
  assert.equal(calls.length, 2)

  const apiA2 = createWorkspaceApi({ orgId, graphId: 'graph-a', fetchImpl, cacheTtlMs: 5000 })
  await apiA2.getFocusOptions({})
  assert.equal(calls.length, 3, 'switch back to graph-a must not serve pre-switch cache')

  // Re-creating the SAME scope keeps sharing the live cache.
  const apiA3 = createWorkspaceApi({ orgId, graphId: 'graph-a', fetchImpl, cacheTtlMs: 5000 })
  await apiA3.getFocusOptions({})
  assert.equal(calls.length, 3)
})

test('live-refresh spine reads coalesce in flight but are not reused after settling', async () => {
  const orgId = `org-spine-${Date.now()}-${Math.random()}`
  let release
  const gate = new Promise((resolve) => { release = resolve })
  let calls = 0
  const fetchImpl = async () => {
    calls += 1
    if (calls === 1) await gate
    return jsonResponse({ items: [], total_count: 0 })
  }
  const api = createWorkspaceApi({ orgId, fetchImpl, cacheTtlMs: 5000 })
  const p1 = api.getBusinessSpine({})
  const p2 = api.getBusinessSpine({})
  release()
  await Promise.all([p1, p2])
  assert.equal(calls, 1, 'concurrent spine reads still coalesce')
  await api.getBusinessSpine({})
  assert.equal(calls, 2, 'spine refresh must hit the API instead of reusing TTL cache')
})

test('getWorkCascade omits default view=cascade and sends view=timeline, group_by=owner, and parent_layer when supplied', async () => {
  const orgId = `org-work-${Date.now()}-${Math.random()}`
  const seen = []
  const fetchImpl = async (url) => {
    seen.push(String(url))
    return jsonResponse({ groups: [], items: [] })
  }
  const api = createWorkspaceApi({ orgId, fetchImpl, cacheTtlMs: 0 })
  await api.getWorkCascade({ groupBy: 'goal' })
  await api.getWorkCascade({ groupBy: 'owner', view: 'timeline', parentId: 'subj-1', parentLayer: 'Subject' })
  assert.equal(seen[0].includes('view='), false, 'default cascade view is omitted')
  assert.equal(seen[0].includes('parent_layer='), false, 'absent parent_layer is omitted')
  assert.match(seen[1], /group_by=owner/)
  assert.match(seen[1], /view=timeline/)
  assert.match(seen[1], /parent_id=subj-1/)
  assert.match(seen[1], /parent_layer=Subject/)
})

test('getPeopleGoals, getGoalWorkItems, and unlinkRelation hit expected routes and invalidate cache', async () => {
  const orgId = `org-people-${Date.now()}-${Math.random()}`
  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url: String(url), method: init?.method || 'GET', body: init?.body ? JSON.parse(init.body) : null })
    return jsonResponse({ ok: true, mode: 'overview', people: [], goals: [] })
  }
  const api = createWorkspaceApi({ orgId, fetchImpl, cacheTtlMs: 5000 })

  await api.getPeopleGoals({ personId: 'p:1', product: 'Core', limit: 20, workLimit: 5, workOffset: 5 })
  assert.match(calls[0].url, /\/sense-making\/people\?/)
  assert.match(calls[0].url, /person_id=p%3A1/)
  assert.match(calls[0].url, /product=Core/)
  assert.match(calls[0].url, /work_offset=5/)

  await api.getGoalWorkItems('g/1', { openLimit: 5, openOffset: 5, closedLimit: 5, closedOffset: 0, includeDrafts: true })
  assert.match(calls[1].url, /\/sense-making\/goals\/g%2F1\/work\?/)
  assert.match(calls[1].url, /open_offset=5/)
  assert.match(calls[1].url, /include_drafts=true/)

  // Cached repeat hits nothing until unlinkRelation invalidates the scope
  await api.getGoalWorkItems('g/1', { openLimit: 5, openOffset: 5, closedLimit: 5, closedOffset: 0, includeDrafts: true })
  assert.equal(calls.length, 2)

  await api.unlinkRelation({ from_id: 'g/1', to_id: 'p:1', predicate: 'ownedBy' })
  assert.equal(calls[2].method, 'POST')
  const unlinkUrl = new URL(calls[2].url, 'http://local.test')
  assert.equal(unlinkUrl.pathname, '/api/v1/relations/unlink')
  assert.equal(unlinkUrl.searchParams.get('org_id'), orgId)
  assert.deepEqual(calls[2].body, { from_id: 'g/1', to_id: 'p:1', predicate: 'ownedBy' })

  await api.getGoalWorkItems('g/1', { openLimit: 5, openOffset: 5, closedLimit: 5, closedOffset: 0, includeDrafts: true })
  assert.equal(calls.length, 4, 'unlinkRelation must invalidate cached GET reads')
})
