// #16989: pure helper tests for the optional website seed card.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  SEED_ERROR_COPY,
  buildWebsiteSeedPayload,
  formatEntityBucketLabel,
  formatSeedSummary,
  normalizeWebsiteUrl,
  seedErrorMessage,
  seedWebsite,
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
    /docs or pricing URL/,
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
    'We mapped 1 product, 2 customer segments, 3 pain points, and 4 features from your site. Looks right?',
  )
  assert.match(formatSeedSummary({ products: 0, segments: 0, pain_points: 0, features: 0 }), /could not map/)
  assert.equal(
    formatSeedSummary({ products: 0, segments: 0, pain_points: 0, features: 0, other: 2 }),
    'We mapped 2 items from your site. Looks right?',
  )
  assert.equal(
    formatSeedSummary({ products: 0, segments: 0, pain_points: 0, features: 0, other: 1 }),
    'We mapped 1 item from your site. Looks right?',
  )
  assert.equal(
    formatSeedSummary({ products: 1, segments: 1, pain_points: 1, features: 1, other: 1 }),
    'We mapped 1 product, 1 customer segment, 1 pain point, 1 feature, and 1 other item from your site. Looks right?',
  )
  assert.equal(
    formatSeedSummary({ products: 1, segments: 0, pain_points: 2, features: 1, other: 3 }),
    'We mapped 1 product, 0 customer segments, 2 pain points, 1 feature, and 3 other items from your site. Looks right?',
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
