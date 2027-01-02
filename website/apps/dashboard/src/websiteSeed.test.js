// #16989: pure helper tests for the optional website seed card.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  SEED_ERROR_COPY,
  addCustomerSegment,
  addFirstGoal,
  buildWebsiteSeedPayload,
  confirmValueProposition,
  formatEntityBucketLabel,
  formatSeedSummary,
  getProductProposal,
  getValuePropositionProposal,
  normalizeWebsiteUrl,
  seedErrorMessage,
  seedWebsite,
  skipValueProposition,
  validateWebsiteSeedInput,
} from './websiteSeed.js'

test('website URL normalization and payload build', () => {
  assert.equal(normalizeWebsiteUrl('  acme.com  '), 'https://acme.com')
  assert.equal(normalizeWebsiteUrl('http://acme.com'), 'http://acme.com')
  assert.equal(normalizeWebsiteUrl('acme.com:8080'), 'https://acme.com:8080')
  assert.equal(validateWebsiteSeedInput({ url: 'acme.com:8080' }), null)
  assert.equal(normalizeWebsiteUrl(''), '')
  assert.equal(validateWebsiteSeedInput({ url: '' }), 'Enter your website URL first, or skip for now.')
  assert.match(validateWebsiteSeedInput({ url: 'ftp://acme.com' }), /public website URL/)
  assert.equal(validateWebsiteSeedInput({ url: 'acme.com' }), null)
  assert.match(validateWebsiteSeedInput({ url: 'https://user:pass@acme.com' }), /public website URL/)
  assert.match(
    validateWebsiteSeedInput({ url: 'acme.com', extraUrl: 'ftp://acme.com/pricing' }),
    /public URL/,
  )
  assert.equal(validateWebsiteSeedInput({ url: 'acme.com', extraUrl: 'acme.com/pricing' }), null)
  assert.deepEqual(
    buildWebsiteSeedPayload({ url: 'acme.com', extraUrl: 'acme.com/pricing', maxPages: 4 }),
    { url: 'https://acme.com', extra_urls: ['https://acme.com/pricing'], max_pages: 4 },
  )
  assert.deepEqual(
    buildWebsiteSeedPayload({ url: 'https://acme.com' }),
    { url: 'https://acme.com', extra_urls: [], max_pages: 5 },
  )
})

test('preview summary uses calm singular/plural copy', () => {
  assert.equal(
    formatSeedSummary({ products: 1, segments: 2, pain_points: 3, features: 4 }),
    'We mapped 1 product, 3 pain points, 4 features, and 2 customer segments from your site.',
  )
  assert.match(formatSeedSummary({ products: 0, segments: 0, pain_points: 0, features: 0 }), /did not find products or features/)
  assert.equal(
    formatSeedSummary({ products: 0, segments: 0, pain_points: 0, features: 0, other: 2 }),
    'We mapped 2 items from your site.',
  )
  assert.equal(
    formatSeedSummary({ products: 0, segments: 0, pain_points: 0, features: 0, other: 1 }),
    'We mapped 1 item from your site.',
  )
  assert.equal(
    formatSeedSummary({ products: 1, segments: 1, pain_points: 1, features: 1, other: 1 }),
    'We mapped 1 product, 1 pain point, 1 feature, 1 customer segment, and 1 item from your site.',
  )
  assert.equal(
    formatSeedSummary({ products: 1, segments: 0, pain_points: 2, features: 1, other: 3 }),
    'We mapped 1 product, 2 pain points, 1 feature, and 3 items from your site.',
  )
  assert.equal(formatEntityBucketLabel('products'), 'Product')
  assert.equal(formatEntityBucketLabel('segments', 'product-strategy:customerSegment'), 'Customer segment')
  assert.equal(formatEntityBucketLabel('pain_points'), 'Pain point')
  assert.equal(formatEntityBucketLabel('features'), 'Feature')
  assert.equal(formatEntityBucketLabel('other', 'product-strategy:userJourney'), 'User journey')
  assert.equal(formatEntityBucketLabel('other', 'core:workflow'), 'Workflow')
  assert.equal(formatEntityBucketLabel('other', 'finance:revenueStream'), 'Revenue stream')
  assert.equal(formatEntityBucketLabel('other', 'core:Object'), 'Item')
  assert.equal(formatEntityBucketLabel('unknown'), 'Item')
})

test('seedWebsite posts the payload, polls the job, and returns the preview', async () => {
  const calls = []
  const preview = { seeded_pages: [{ url: 'https://acme.com', title: 'Acme', source_id: 's1' }], counts: { products: 1 } }
  const responses = [
    { ok: true, status: 202, json: async () => ({ job_id: 'job_1', status: 'started', status_url: '/v1/onboarding/seed-website/job_1' }) },
    { ok: true, status: 200, json: async () => ({ job_id: 'job_1', status: 'started' }) },
    { ok: true, status: 200, json: async () => ({ job_id: 'job_1', status: 'completed', result: preview }) },
  ]
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    return responses.shift()
  }
  const result = await seedWebsite({
    url: 'acme.com',
    extraUrl: 'acme.com/pricing',
    maxPages: 3,
    orgId: 'org_1',
    fetchImpl,
    pollIntervalMs: 0,
  })
  assert.equal(result, preview)
  assert.equal(calls.length, 3)
  assert.equal(calls[0].url, '/api/v1/onboarding/seed-website?org_id=org_1')
  assert.equal(calls[0].init.method, 'POST')
  assert.equal(calls[0].init.headers['Content-Type'], 'application/json')
  assert.deepEqual(JSON.parse(calls[0].init.body), {
    url: 'https://acme.com',
    extra_urls: ['https://acme.com/pricing'],
    max_pages: 3,
  })
  assert.equal(calls[1].url, '/api/v1/onboarding/seed-website/job_1?org_id=org_1')
  assert.equal(calls[1].init.method, 'GET')
})

test('seedWebsite surfaces a failed job with its coded calm error copy', async () => {
  const responses = [
    { ok: true, status: 202, json: async () => ({ job_id: 'job_2', status: 'started', status_url: '/v1/onboarding/seed-website/job_2' }) },
    { ok: false, status: 502, json: async () => ({ error: 'raw internal', code: 'fetch_failed' }) },
  ]
  const fetchImpl = async () => responses.shift()
  await assert.rejects(
    () => seedWebsite({ url: 'https://acme.com', fetchImpl, pollIntervalMs: 0 }),
    (err) => {
      assert.equal(err.code, 'fetch_failed')
      assert.equal(err.status, 502)
      assert.equal(err.message, SEED_ERROR_COPY.fetch_failed)
      return true
    },
  )
})

test('seedWebsite surfaces the coded calm error copy', async () => {
  // POST errors (validation/auth/rate-limit) still map directly.
  const fetchImpl = async () => ({
    ok: false,
    status: 422,
    json: async () => ({ error: 'raw internal message', code: 'blocked_url' }),
  })
  await assert.rejects(
    () => seedWebsite({ url: 'http://127.0.0.1', fetchImpl }),
    (err) => {
      assert.equal(err.code, 'blocked_url')
      assert.equal(err.status, 422)
      assert.equal(err.message, SEED_ERROR_COPY.blocked_url)
      return true
    },
  )
  assert.equal(seedErrorMessage({ code: 'invalid_url' }), SEED_ERROR_COPY.invalid_url)
  assert.equal(seedErrorMessage(new Error('network down')), 'network down')

  const forbidden = async () => ({
    ok: false,
    status: 403,
    json: async () => ({ detail: { error_code: 'INSUFFICIENT_ROLE', message: 'raw' } }),
  })
  await assert.rejects(
    () => seedWebsite({ url: 'https://acme.com', fetchImpl: forbidden }),
    (err) => {
      assert.equal(err.code, 'forbidden')
      assert.equal(err.message, SEED_ERROR_COPY.forbidden)
      return true
    },
  )

  const bffFailed = async () => ({
    ok: false,
    status: 503,
    json: async () => ({
      error: 'upstream_unavailable',
      upstream_status: 502,
      detail: '{"error":"raw internal","code":"fetch_failed"}',
    }),
  })
  await assert.rejects(
    () => seedWebsite({ url: 'https://acme.com', fetchImpl: bffFailed }),
    (err) => {
      assert.equal(err.code, 'fetch_failed')
      assert.equal(err.message, SEED_ERROR_COPY.fetch_failed)
      return true
    },
  )
})


test('Value Proposition proposal helpers confirm, promote, and skip the draft', async () => {
  const preview = {
    proposals: {
      product: { id: 'p1', name: 'Acme Tools' },
      value_proposition: {
        id: 'vp1',
        text: 'Acme helps operations teams.',
        quote: 'Acme helps operations teams fix Slow handoffs with one Shared workspace.',
        source_url: 'https://acme.com/',
      },
    },
  }
  assert.deepEqual(getProductProposal(preview), { id: 'p1', name: 'Acme Tools', source_url: '' })
  const vp = getValuePropositionProposal(preview)
  assert.equal(vp.id, 'vp1')
  assert.equal(vp.quote, 'Acme helps operations teams fix Slow handoffs with one Shared workspace.')

  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    return { ok: true, status: 200, json: async () => ({ id: 'vp1' }) }
  }
  await confirmValueProposition({
    proposal: vp,
    text: 'Fix slow handoffs in one shared workspace.',
    orgId: 'org_1',
    fetchImpl,
  })
  assert.equal(calls.length, 2)
  assert.match(calls[0].url, /\/api\/v1\/sense-making\/entities\/vp1\?org_id=org_1$/)
  assert.equal(calls[0].init.method, 'PATCH')
  assert.deepEqual(JSON.parse(calls[0].init.body), { name: 'Fix slow handoffs in one shared workspace.' })
  assert.equal(calls[1].init.method, 'POST')
  assert.match(calls[1].url, /\/promote\?org_id=org_1$/)

  await skipValueProposition({ proposal: vp, orgId: 'org_1', fetchImpl })
  assert.equal(calls[2].init.method, 'POST')
  assert.match(calls[2].url, /\/retract\?org_id=org_1$/)

  await addCustomerSegment({ name: 'Operations teams', orgId: 'org_1', fetchImpl })
  assert.deepEqual(JSON.parse(calls[3].init.body), {
    name: 'Operations teams',
    objectKind: 'product-strategy:customerSegment',
    status: 'live',
  })
  await addFirstGoal({ title: 'Launch the workspace', orgId: 'org_1', fetchImpl })
  assert.deepEqual(JSON.parse(calls[4].init.body), { title: 'Launch the workspace' })
})


test('existing draft confirm links its product before promoting and stops on link failure', async () => {
  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    return { ok: true, status: 200, json: async () => ({ id: 'vp1' }) }
  }
  await confirmValueProposition({
    proposal: { id: 'vp1', text: 'Acme helps operations teams.' },
    text: 'Acme helps operations teams.',
    productId: 'p1',
    orgId: 'org_1',
    fetchImpl,
  })
  assert.equal(calls.length, 3)
  assert.match(calls[0].url, /\/api\/v1\/relations\/link\?org_id=org_1$/)
  assert.deepEqual(JSON.parse(calls[0].init.body), {
    from_id: 'p1',
    to_id: 'vp1',
    predicate: 'realises',
    graph_id: null,
  })
  assert.equal(calls[1].init.method, 'PATCH')
  assert.match(calls[2].url, /\/promote\?org_id=org_1$/)

  const failed = []
  await assert.rejects(
    () => confirmValueProposition({
      proposal: { id: 'vp1', text: 'Acme helps operations teams.' },
      text: 'Acme helps operations teams.',
      productId: 'p1',
      orgId: 'org_1',
      fetchImpl: async (url, init) => {
        failed.push({ url, init })
        return { ok: false, status: 500, json: async () => ({}) }
      },
    }),
    /Something went wrong/,
  )
  assert.equal(failed.length, 1)
  assert.match(failed[0].url, /\/relations\/link/)
})

test('graph-scoped segment and value-proposition writes carry graph_id to the selected map', async () => {
  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    if (url.includes('/relations/link')) {
      return { ok: true, status: 200, json: async () => ({ to_id: 'new-obj-1' }) }
    }
    return { ok: true, status: 200, json: async () => ({ id: 'new-obj-1', status: 'live' }) }
  }
  const segment = await addCustomerSegment({
    name: 'Operations teams',
    productId: 'prod-1',
    orgId: 'org_1',
    graphId: 'graph-2',
    fetchImpl,
  })
  assert.equal(segment.id, 'new-obj-1')
  assert.equal(calls[0].url, '/api/v1/relations/link?org_id=org_1&graph_id=graph-2')
  assert.deepEqual(JSON.parse(calls[0].init.body), {
    from_id: 'prod-1',
    predicate: 'targets',
    draft_target: {
      layer: 'Object',
      kind: 'product-strategy:customerSegment',
      title: 'Operations teams',
    },
    graph_id: 'graph-2',
  })
  assert.equal(calls[1].url, '/api/v1/sense-making/entities/new-obj-1/promote?org_id=org_1&graph_id=graph-2')

  await confirmValueProposition({
    proposal: { id: '', text: 'A calmer way to start.' },
    text: 'A calmer way to start.',
    productId: 'prod-1',
    orgId: 'org_1',
    graphId: 'graph-2',
    fetchImpl,
  })
  assert.equal(calls[2].url, '/api/v1/relations/link?org_id=org_1&graph_id=graph-2')
  const vpBody = JSON.parse(calls[2].init.body)
  assert.equal(vpBody.predicate, 'realises')
  assert.equal(vpBody.draft_target.kind, 'product-strategy:valueProposition')
})


test('default-map segment and value-proposition writes link to the product when an anchor is available', async () => {
  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    if (url.includes('/relations/link')) {
      return { ok: true, status: 200, json: async () => ({ to_id: 'new-obj-1' }) }
    }
    return { ok: true, status: 200, json: async () => ({ id: 'new-obj-1', status: 'live' }) }
  }
  const segment = await addCustomerSegment({
    name: 'Operations teams',
    productId: 'prod-1',
    orgId: 'org_1',
    fetchImpl,
  })
  assert.equal(segment.id, 'new-obj-1')
  assert.equal(calls[0].url, '/api/v1/relations/link?org_id=org_1')
  const segmentBody = JSON.parse(calls[0].init.body)
  assert.equal(segmentBody.from_id, 'prod-1')
  assert.equal(segmentBody.predicate, 'targets')
  assert.equal(segmentBody.graph_id, null)
  assert.equal(calls[1].url, '/api/v1/sense-making/entities/new-obj-1/promote?org_id=org_1')

  await confirmValueProposition({
    proposal: { id: '', text: 'A calmer way.' },
    text: 'A calmer way.',
    productId: 'prod-1',
    orgId: 'org_1',
    fetchImpl,
  })
  assert.equal(calls[2].url, '/api/v1/relations/link?org_id=org_1')
  assert.equal(JSON.parse(calls[2].init.body).predicate, 'realises')
})

test('graph-scoped writes without an anchor refuse instead of using the default map', async () => {
  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    return { ok: true, status: 200, json: async () => ({}) }
  }
  await assert.rejects(
    () => addCustomerSegment({ name: 'Operations teams', orgId: 'org_1', graphId: 'graph-2', fetchImpl }),
    /Refresh the map/,
  )
  await assert.rejects(
    () => confirmValueProposition({ proposal: { id: '', text: 'A calmer way.' }, text: 'A calmer way.', orgId: 'org_1', graphId: 'graph-2', fetchImpl }),
    /Refresh the map/,
  )
  assert.equal(calls.length, 0)
})


test('default-map writes still link a prompted segment or value proposition to the product', async () => {
  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    if (url.includes('/relations/link')) {
      return { ok: true, status: 200, json: async () => ({ to_id: 'new-obj-9' }) }
    }
    return { ok: true, status: 200, json: async () => ({ id: 'new-obj-9' }) }
  }
  await addCustomerSegment({
    name: 'Operations teams',
    productId: 'prod-1',
    orgId: 'org_1',
    fetchImpl,
  })
  const segmentBody = JSON.parse(calls[0].init.body)
  assert.equal(segmentBody.predicate, 'targets')
  assert.equal(segmentBody.from_id, 'prod-1')
  assert.equal(segmentBody.draft_target.kind, 'product-strategy:customerSegment')

  await confirmValueProposition({
    proposal: { id: '', text: 'A calmer way to start.' },
    text: 'A calmer way to start.',
    productId: 'prod-1',
    orgId: 'org_1',
    fetchImpl,
  })
  const links = calls.filter((call) => call.url.includes('/relations/link'))
  assert.equal(links.length, 2)
  assert.equal(JSON.parse(links[1].init.body).predicate, 'realises')
})

test('a retried draft link recovers the existing holder id and promotes it', async () => {
  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    if (url.includes('/relations/link')) {
      return {
        ok: false,
        status: 409,
        json: async () => ({
          detail: "Draft entity 'Operations teams' already exists as 'new-obj-7'.",
        }),
      }
    }
    return { ok: true, status: 200, json: async () => ({ id: 'new-obj-7', status: 'live' }) }
  }
  const saved = await addCustomerSegment({
    name: 'Operations teams',
    productId: 'prod-1',
    orgId: 'org_1',
    graphId: 'graph-2',
    fetchImpl,
  })
  assert.equal(saved.id, 'new-obj-7')
  assert.equal(calls.length, 2)
  assert.match(calls[1].url, /\/v1\/sense-making\/entities\/new-obj-7\/promote/)
})

test('confirmValueProposition prefers the proposal product association over a caller product', async () => {
  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    return { ok: true, status: 200, json: async () => ({ id: 'vp1' }) }
  }
  await confirmValueProposition({
    proposal: { id: 'vp1', text: 'Acme helps teams.', product_id: 'prod-own' },
    text: 'Acme helps teams.',
    productId: 'prod-canonical',
    fromId: 'prod-canonical',
    orgId: 'org_1',
    fetchImpl,
  })
  assert.equal(calls.length, 3)
  assert.match(calls[0].url, /\/api\/v1\/relations\/link/)
  assert.equal(JSON.parse(calls[0].init.body).from_id, 'prod-own')
  assert.equal(JSON.parse(calls[0].init.body).to_id, 'vp1')
})
