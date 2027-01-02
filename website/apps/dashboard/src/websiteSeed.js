// Shared by the background onboarding import and the empty-map form.
export const WEBSITE_SEED_ENDPOINT = '/v1/onboarding/seed-website'
export const SPINE_HREF = '#/map/spine'
export const SEED_POLL_INTERVAL_MS = 1500
export const SEED_POLL_TIMEOUT_MS = 120000
export const VALUE_PROPOSITION_KIND = 'product-strategy:valueProposition'
export const CUSTOMER_SEGMENT_KIND = 'product-strategy:customerSegment'

export const SEED_ERROR_COPY = Object.freeze({
  invalid_url: 'Enter a full public website URL, like https://example.com.',
  blocked_url: 'That address is not public. Enter your public website URL, or skip for now.',
  fetch_failed: 'We could not reach that website. Check the URL and try again, or skip for now.',
  forbidden: "You do not have permission to change this Organization's Business Map.",
  not_found: 'We could not find that Organization or graph.',
  busy: 'The service is busy right now. Try again in a moment, or skip for now.',
  quota_exceeded: 'Your Organization has reached its Business Map limit. Try again later or skip for now.',
  server_error: 'Something went wrong while reading your website. Try again, or skip for now.',
})

const DEFAULT_ERROR = 'We could not map that website right now. Try again, or skip for now.'

export function normalizeWebsiteUrl(raw) {
  const value = String(raw ?? '').trim()
  if (!value) return ''
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(value)) return value
  return `https://${value}`
}

export function buildWebsiteSeedPayload({ url, extraUrl = '', maxPages = 5 } = {}) {
  const primary = normalizeWebsiteUrl(url)
  const extra = normalizeWebsiteUrl(extraUrl)
  return {
    url: primary,
    extra_urls: extra ? [extra] : [],
    max_pages: maxPages,
  }
}

function validateSingleUrl(raw, { label }) {
  const invalidUrl = `Enter a public ${label} like https://example.com.`
  // URL silently strips tabs and newlines, which can change the destination.
  if (raw.length > 2048 || /[\t\r\n]/.test(raw)) return invalidUrl
  let parsed
  try {
    parsed = new URL(raw)
  } catch {
    return invalidUrl
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return `Enter a public ${label} that starts with https://.`
  }
  // Chromium can serialize a space as %20 in the hostname. Escapes in paths
  // and queries are fine, but a parsed HTTP(S) hostname should have none.
  if (!parsed.hostname || parsed.hostname.includes('%') || parsed.username || parsed.password) {
    return invalidUrl
  }
  return null
}

export function validateWebsiteSeedInput({ url, extraUrl = '' } = {}) {
  const primary = normalizeWebsiteUrl(url)
  if (!primary) return 'Enter your website URL first, or skip for now.'
  const primaryErr = validateSingleUrl(primary, { label: 'website URL' })
  if (primaryErr) return primaryErr
  const extra = normalizeWebsiteUrl(extraUrl)
  if (extra) {
    const extraErr = validateSingleUrl(extra, { label: 'URL' })
    if (extraErr) return extraErr
  }
  return null
}

function pluralize(count, singular, pluralForm = `${singular}s`) {
  return `${count} ${count === 1 ? singular : pluralForm}`
}

function joinList(parts) {
  if (parts.length === 0) return ''
  if (parts.length === 1) return parts[0]
  if (parts.length === 2) return `${parts[0]} and ${parts[1]}`
  return `${parts.slice(0, -1).join(', ')}, and ${parts[parts.length - 1]}`
}

export const BUCKET_LABELS = Object.freeze({
  products: 'Product',
  segments: 'Customer segment',
  pain_points: 'Pain point',
  features: 'Feature',
  other: 'Item',
})

const GENERIC_KIND_TOKENS = new Set([
  'object', 'subject', 'event', 'point', 'entity', 'source', 'staging',
])

function humanizeKindLabel(kind) {
  const raw = String(kind ?? '').trim()
  if (!raw) return ''
  const tail = raw.split(':').pop().trim()
  if (!tail || GENERIC_KIND_TOKENS.has(tail.toLowerCase())) return ''
  const words = tail
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2')
    .replace(/[_-]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .toLowerCase()
  if (!words || GENERIC_KIND_TOKENS.has(words)) return ''
  return `${words.charAt(0).toUpperCase()}${words.slice(1)}`
}

export function formatEntityBucketLabel(bucket, kind = '') {
  const key = String(bucket || '').trim()
  if (key === 'products' || key === 'segments' || key === 'pain_points' || key === 'features') {
    return BUCKET_LABELS[key]
  }
  return humanizeKindLabel(kind) || BUCKET_LABELS.other
}

export function formatSeedSummary(counts = {}) {
  const products = Number(counts.products) || 0
  const segments = Number(counts.segments) || 0
  const painPoints = Number(counts.pain_points) || 0
  const features = Number(counts.features) || 0
  const other = Number(counts.other) || 0
  const parts = []
  if (products > 0) parts.push(pluralize(products, 'product'))
  if (painPoints > 0) parts.push(pluralize(painPoints, 'pain point'))
  if (features > 0) parts.push(pluralize(features, 'feature'))
  if (segments > 0) parts.push(pluralize(segments, 'customer segment'))
  if (other > 0) parts.push(pluralize(other, 'item'))
  if (parts.length === 0) {
    return 'We read your site, but did not find products or features to map yet. You can add them below.'
  }
  return `We mapped ${joinList(parts)} from your site.`
}

function normalizeProposal(raw) {
  if (!raw || typeof raw !== 'object') return null
  const text = String(raw.text ?? raw.name ?? raw.value ?? '').trim()
  const quote = String(raw.quote ?? raw.source_quote ?? raw.sourceQuote ?? raw.verbatim_quote ?? text).trim()
  const id = String(raw.id ?? raw.entity_id ?? '').trim()
  const sourceUrl = String(raw.source_url ?? raw.sourceUrl ?? '').trim()
  if (!text && !quote) return null
  return { ...raw, id, text: text || quote, quote, source_url: sourceUrl }
}

export function getProductProposal(preview) {
  const raw = preview?.proposals?.product ?? preview?.product_proposal ?? preview?.productProposal
  if (!raw || typeof raw !== 'object') return null
  const name = String(raw.name ?? raw.text ?? '').trim()
  if (!name) return null
  return { ...raw, name, source_url: String(raw.source_url ?? raw.sourceUrl ?? '').trim() }
}

export function getValuePropositionProposal(preview) {
  const raw =
    preview?.proposals?.value_proposition ??
    preview?.proposals?.valueProposition ??
    preview?.value_proposition_proposal ??
    preview?.valuePropositionProposal ??
    preview?.value_proposition ??
    preview?.valueProposition
  return normalizeProposal(raw)
}

export function getValuePropositionProposals(preview) {
  const primary = getValuePropositionProposal(preview)
  const supporting = preview?.proposals?.sub_propositions
  if (!Array.isArray(supporting)) return primary ? [primary] : []

  const proposals = primary ? [primary] : []
  const seenIds = new Set(primary?.id ? [primary.id] : [])
  for (const raw of supporting) {
    const proposal = normalizeProposal(raw)
    if (!proposal?.id || seenIds.has(proposal.id)) continue
    seenIds.add(proposal.id)
    proposals.push(proposal)
  }
  return proposals
}

function apiUrl(path, { orgId = '', graphId = null, baseUrl = '/api' } = {}) {
  const params = new URLSearchParams()
  if (orgId) params.set('org_id', String(orgId))
  if (graphId && graphId !== 'default') params.set('graph_id', String(graphId))
  const qs = params.toString()
  return `${baseUrl}${path}${qs ? `?${qs}` : ''}`
}

const WRITE_ERROR_COPY = Object.freeze({
  forbidden: 'You do not have permission to make that change.',
  busy: 'The service is busy right now. Try again in a moment.',
  quota_exceeded: 'Your Organization has reached its map limit. Try again later.',
})

function writeErrorMessage(data, status) {
  const code = data && typeof data === 'object' ? data.code || data.detail?.code : null
  if (code && WRITE_ERROR_COPY[code]) return WRITE_ERROR_COPY[code]
  if (status === 401 || status === 403) return WRITE_ERROR_COPY.forbidden
  if (status === 409) return 'That item is already on your map.'
  if (status === 422) return 'Check that text and try again.'
  if (status === 429) return WRITE_ERROR_COPY.busy
  if (status === 404) return 'We could not find that item anymore.'
  if (status >= 500) return 'Something went wrong while saving. Try again.'
  return 'Could not save that change. Try again.'
}

async function writeApi(fetchImpl, url, { method = 'POST', body = undefined, signal } = {}) {
  const doFetch = fetchImpl || globalThis.fetch.bind(globalThis)
  const headers = {}
  const init = { method, credentials: 'same-origin', headers, signal }
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json'
    init.body = JSON.stringify(body)
  }
  const res = await doFetch(url, init)
  const data = await readJson(res)
  if (!res.ok) {
    const err = new Error(writeErrorMessage(data, res.status))
    err.status = res.status
    err.code = data?.code || data?.detail?.code || null
    err.detail = typeof data?.detail === 'string' ? data.detail : null
    throw err
  }
  return data
}

async function createLinkedDraftObject({
  value,
  kind,
  fromId,
  predicate = 'related',
  orgId,
  graphId,
  fetchImpl,
  baseUrl,
  signal,
}) {
  let linked
  try {
    linked = await writeApi(
      fetchImpl,
      apiUrl('/v1/relations/link', { orgId, graphId, baseUrl }),
      {
        method: 'POST',
        body: {
          from_id: fromId,
          predicate,
          draft_target: { layer: 'Object', kind, title: value },
          ...(String(graphId ?? '').trim() === 'default' ? {} : { graph_id: graphId }),
        },
        signal,
      },
    )
  } catch (err) {
    // A retry after a failed promote re-sends the same draft; the server
    // refuses it with the existing holder's id, which we can promote instead.
    if (err.status === 409 && err.detail) {
      const quoted = [...String(err.detail).matchAll(/'([^']+)'/g)].map((m) => m[1])
      const existingId = quoted.length ? quoted[quoted.length - 1] : ''
      if (!existingId) throw err
      linked = { to_id: existingId }
    } else {
      throw err
    }
  }
  const targetId = String(linked?.to_id || '').trim()
  if (targetId) {
    await writeApi(
      fetchImpl,
      apiUrl(`/v1/sense-making/entities/${encodeURIComponent(targetId)}/promote`, {
        orgId,
        graphId,
        baseUrl,
      }),
      { method: 'POST', body: {}, signal },
    )
  }
  return { ...linked, id: targetId || linked?.id || '' }
}

function hasGraphScope(graphId) {
  return Boolean(graphId && String(graphId).trim() && graphId !== 'default')
}

export async function confirmValueProposition({
  proposal,
  text,
  productId = '',
  fromId = '',
  orgId = '',
  graphId = null,
  fetchImpl = null,
  baseUrl = '/api',
  signal,
} = {}) {
  const value = String(text ?? proposal?.text ?? '').trim()
  if (!value) throw new Error('Write a value proposition first.')
  const id = String(proposal?.id ?? '').trim()
  const proposalProductId = String(proposal?.product_id ?? '').trim()
  if (id) {
    // An existing draft already carries its product association from the
    // server; only an explicit product may add a link the backend declined.
    const linkFromId = String(proposalProductId || productId || '').trim()
    if (linkFromId) {
      await writeApi(
        fetchImpl,
        apiUrl('/v1/relations/link', { orgId, graphId, baseUrl }),
        {
          method: 'POST',
          body: {
            from_id: linkFromId,
            to_id: id,
            predicate: 'realises',
            ...(String(graphId ?? '').trim() === 'default' ? {} : { graph_id: graphId }),
          },
          signal,
        },
      )
    }
    await writeApi(
      fetchImpl,
      apiUrl(`/v1/sense-making/entities/${encodeURIComponent(id)}`, { orgId, graphId, baseUrl }),
      { method: 'PATCH', body: { name: value }, signal },
    )
    await writeApi(
      fetchImpl,
      apiUrl(`/v1/sense-making/entities/${encodeURIComponent(id)}/promote`, { orgId, graphId, baseUrl }),
      { method: 'POST', body: {}, signal },
    )
    return { id, text: value, status: 'live' }
  }
  const linkFromId = String(proposalProductId || productId || fromId || '').trim()
  if (linkFromId) {
    return createLinkedDraftObject({
      value,
      kind: VALUE_PROPOSITION_KIND,
      fromId: linkFromId,
      predicate: 'realises',
      orgId,
      graphId,
      fetchImpl,
      baseUrl,
      signal,
    })
  }
  if (hasGraphScope(graphId)) {
    throw new Error('Refresh the map and try again.')
  }
  return writeApi(fetchImpl, apiUrl('/v1/objects', { orgId, baseUrl }), {
    method: 'POST',
    body: { name: value, objectKind: VALUE_PROPOSITION_KIND, status: 'live' },
    signal,
  })
}

export async function skipValueProposition({
  proposal,
  orgId = '',
  graphId = null,
  fetchImpl = null,
  baseUrl = '/api',
  signal,
} = {}) {
  const id = String(proposal?.id ?? '').trim()
  if (!id) return { skipped: true }
  await writeApi(
    fetchImpl,
    apiUrl(`/v1/sense-making/entities/${encodeURIComponent(id)}/retract`, { orgId, graphId, baseUrl }),
    { method: 'POST', body: { reason: 'Skipped from website seed' }, signal },
  )
  return { skipped: true }
}

export async function addCustomerSegment({
  name,
  productId = '',
  fromId = '',
  orgId = '',
  graphId = null,
  fetchImpl = null,
  baseUrl = '/api',
  signal,
} = {}) {
  const value = String(name ?? '').trim()
  if (!value) return null
  const linkFromId = String(fromId || productId || '').trim()
  if (linkFromId) {
    return createLinkedDraftObject({
      value,
      kind: CUSTOMER_SEGMENT_KIND,
      fromId: linkFromId,
      predicate: 'targets',
      orgId,
      graphId,
      fetchImpl,
      baseUrl,
      signal,
    })
  }
  if (hasGraphScope(graphId)) {
    throw new Error('Refresh the map and try again.')
  }
  return writeApi(fetchImpl, apiUrl('/v1/objects', { orgId, baseUrl }), {
    method: 'POST',
    body: { name: value, objectKind: CUSTOMER_SEGMENT_KIND, status: 'live' },
    signal,
  })
}

export async function addFirstGoal({
  title,
  orgId = '',
  graphId = null,
  fetchImpl = null,
  baseUrl = '/api',
  signal,
} = {}) {
  const value = String(title ?? '').trim()
  if (!value) return null
  return writeApi(fetchImpl, apiUrl('/v1/sense-making/goals', { orgId, graphId, baseUrl }), {
    method: 'POST',
    body: { title: value },
    signal,
  })
}

function parseDetailObject(data) {
  if (!data) return null
  if (data.detail && typeof data.detail === 'object') return data.detail
  if (typeof data.detail === 'string' && data.detail.trim()) {
    try {
      const parsed = JSON.parse(data.detail)
      if (parsed && typeof parsed === 'object') return parsed
    } catch {
      return null
    }
  }
  return null
}

function resolveErrorCode(data, status) {
  const detail = parseDetailObject(data)
  const rawCode =
    (data && typeof data.code === 'string' && data.code) ||
    (detail && typeof detail.code === 'string' && detail.code) ||
    (detail && typeof detail.error_code === 'string' && detail.error_code) ||
    (data && data.error === 'upstream_unavailable' && data.upstream_status === 502
      ? 'fetch_failed'
      : null)
  if (rawCode) {
    if (
      rawCode === 'INSUFFICIENT_ROLE' ||
      rawCode === 'INSUFFICIENT_SCOPE' ||
      rawCode === 'GRAPH_SCOPE_LOCKED'
    ) {
      return 'forbidden'
    }
    return rawCode
  }
  if (data && data.error === 'upstream_unavailable') return 'busy'
  if (status === 403) return 'forbidden'
  if (status === 404) return 'not_found'
  if (status === 422) return 'invalid_url'
  if (status === 429) return 'busy'
  if (status >= 500) return 'server_error'
  return 'fetch_failed'
}

export function seedErrorMessage(error) {
  const code = error && typeof error === 'object' ? error.code : null
  if (code && SEED_ERROR_COPY[code]) return SEED_ERROR_COPY[code]
  const message = error && typeof error.message === 'string' ? error.message.trim() : ''
  return message || DEFAULT_ERROR
}

function seedError(data, status) {
  const code = resolveErrorCode(data, status)
  const message = SEED_ERROR_COPY[code] || DEFAULT_ERROR
  const err = new Error(message)
  err.code = code
  err.status = status
  return err
}

async function readJson(res) {
  try {
    return await res.json()
  } catch {
    return null
  }
}

function defaultSleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

export async function submitWebsiteSeed({
  url,
  extraUrl = '',
  maxPages = 5,
  orgId = '',
  graphId = null,
  fetchImpl = null,
  baseUrl = '/api',
  signal = undefined,
} = {}) {
  const payload = buildWebsiteSeedPayload({ url, extraUrl, maxPages })
  const params = new URLSearchParams()
  if (orgId) params.set('org_id', String(orgId))
  if (graphId && graphId !== 'default') params.set('graph_id', String(graphId))
  const qs = params.toString()
  const doFetch = fetchImpl || globalThis.fetch.bind(globalThis)
  const res = await doFetch(`${baseUrl}${WEBSITE_SEED_ENDPOINT}${qs ? `?${qs}` : ''}`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal,
  })
  const data = await readJson(res)
  if (!res.ok) throw seedError(data, res.status)
  if (Array.isArray(data?.seeded_pages)) return { preview: data }
  // Persist only a path-safe job identifier. Never follow a URL from storage.
  const jobId = data?.job_id || data?.status_url?.match(/^\/v1\/onboarding\/seed-website\/([\w-]+)(?:\?|$)/)?.[1]
  if (typeof jobId !== 'string' || !/^[\w-]+$/.test(jobId)) throw seedError(null, 500)
  return { jobId }
}

export async function seedWebsite(options = {}) {
  const { preview, jobId } = await submitWebsiteSeed(options)
  return preview || pollWebsiteSeed({ ...options, jobId })
}

export async function pollWebsiteSeed({
  jobId,
  orgId = '',
  fetchImpl = null,
  baseUrl = '/api',
  signal,
  pollIntervalMs = SEED_POLL_INTERVAL_MS,
  pollTimeoutMs = SEED_POLL_TIMEOUT_MS,
  sleepImpl = defaultSleep,
} = {}) {
  if (typeof jobId !== 'string' || !/^[\w-]+$/.test(jobId)) throw seedError(null, 500)
  const query = orgId ? `?org_id=${encodeURIComponent(orgId)}` : ''
  const statusUrl = `${WEBSITE_SEED_ENDPOINT}/${jobId}${query}`
  const doFetch = fetchImpl || globalThis.fetch.bind(globalThis)
  const startedAt = Date.now()
  while (true) {
    if (Date.now() - startedAt > pollTimeoutMs) {
      const err = new Error(SEED_ERROR_COPY.busy)
      err.code = 'busy'
      throw err
    }
    if (pollIntervalMs > 0) await sleepImpl(pollIntervalMs)
    if (signal?.aborted) throw signal.reason
    const pollRes = await doFetch(`${baseUrl}${statusUrl}`, {
      method: 'GET',
      credentials: 'same-origin',
      signal,
    })
    const pollData = await readJson(pollRes)
    if (!pollRes.ok) throw seedError(pollData, pollRes.status)
    if (pollData && pollData.status === 'completed') {
      return pollData.result ?? pollData
    }
    if (pollData && pollData.status === 'failed') {
      const err = new Error(SEED_ERROR_COPY[pollData.code] || pollData.error || DEFAULT_ERROR)
      err.code = pollData.code || 'fetch_failed'
      throw err
    }
  }
}
