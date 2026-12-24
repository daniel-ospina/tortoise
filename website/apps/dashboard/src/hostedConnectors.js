// hostedConnectors.js — Provider-neutral pure logic for server-advertised hosted connectors.
//
// Zero provider names, credentials, or adapter logic live in this public module.
// Every connector tile, decision card, form field, instruction step, preview summary,
// and endpoint path comes dynamically from GET /v1/connectors/hosted/catalog.

export const CONNECTOR_CATALOG_PATH = '/v1/connectors/hosted/catalog'

const SAFE_SLUG_RE = /^[a-z][a-z0-9_]{1,63}$/

export function parseHostedConnectorReturn(search, hash = '') {
  if (typeof hash === 'string' && hash.includes('hosted_oauth_return=')) {
    const rawHash = hash.replace(/^#/, '')
    const hp = new URLSearchParams(rawHash)
    const packed = hp.get('hosted_oauth_return')
    if (packed) {
      const inner = new URLSearchParams(packed)
      const sourceType = (inner.get('source_type') || '').trim()
      if (sourceType && SAFE_SLUG_RE.test(sourceType)) {
        const err = (inner.get('error') || '').trim().slice(0, 200)
        if (err) return { sourceType, status: 'error', reason: err }
        const code = (inner.get('code') || '').trim()
        const state = (inner.get('state') || '').trim()
        if (code && state) return { sourceType, status: 'oauth_callback', code, state }
      }
    }
  }
  if (!search || typeof search !== 'string') return null
  const params = new URLSearchParams(search)
  const sourceType = (params.get('hosted_connector') || '').trim()
  const status = (params.get('status') || '').trim()
  if (!sourceType || !SAFE_SLUG_RE.test(sourceType)) return null
  if (status !== 'connected' && status !== 'error') return null
  const reason = (params.get('reason') || '').trim().slice(0, 200) || null
  return { sourceType, status, reason }
}

export function stripHostedConnectorHash(hash) {
  if (!hash || typeof hash !== 'string' || !hash.includes('hosted_oauth_return=')) return hash || ''
  const rawHash = hash.replace(/^#/, '')
  const hp = new URLSearchParams(rawHash)
  hp.delete('hosted_oauth_return')
  const rest = hp.toString()
  return rest ? `#${rest}` : ''
}

export function stripHostedConnectorParams(search) {
  if (!search || typeof search !== 'string') return ''
  const params = new URLSearchParams(search)
  params.delete('hosted_connector')
  params.delete('status')
  params.delete('reason')
  const qs = params.toString()
  return qs ? `?${qs}` : ''
}

export function connectorTileStatus(connector) {
  if (!connector || !connector.connected) return 'not-connected'
  return connector.configured ? 'connected' : 'needs-setup'
}

export function connectorStatusLabel(connector) {
  const status = connectorTileStatus(connector)
  if (status === 'connected') return 'Connected'
  // Keep 'Finish setup' reserved exclusively for connectionObservation.FINISH_SETUP
  // (the unique Overview card mutation anchor in tests/e2e/test_ship_test_onboarding.py).
  if (status === 'needs-setup') return 'Complete setup'
  return 'Set up'
}

export function initialMethodId(connector) {
  const methods = Array.isArray(connector?.connection_methods) ? connector.connection_methods : []
  if (!methods.length) return ''
  const recommended = methods.find((m) => m && m.recommended && m.available !== false)
  if (recommended) return recommended.id
  const firstAvail = methods.find((m) => m && m.available !== false)
  return (firstAvail || methods[0]).id || ''
}

export function isMethodFormComplete(method, values) {
  const fields = Array.isArray(method?.fields) ? method.fields : []
  const map = values && typeof values === 'object' ? values : {}
  for (const field of fields) {
    if (!field || !field.required) continue
    const raw = map[field.name]
    if (typeof raw !== 'string' || !raw.trim()) return false
  }
  return true
}

export function buildPreviewSignature(configValues) {
  const obj = configValues && typeof configValues === 'object' ? configValues : {}
  const keys = Object.keys(obj).sort()
  const norm = {}
  for (const k of keys) norm[k] = obj[k]
  return JSON.stringify(norm)
}

export function areRequiredConfigFieldsSet(fields, values) {
  const list = Array.isArray(fields) ? fields : []
  const map = values && typeof values === 'object' ? values : {}
  for (const field of list) {
    if (!field || !field.required) continue
    const val = map[field.name]
    if (val === null || val === undefined) return false
    if (typeof val === 'string' && !val.trim()) return false
  }
  return true
}

export function oauthTxStorageKey(sourceType) {
  if (typeof sourceType !== 'string' || !SAFE_SLUG_RE.test(sourceType)) return null
  return `hosted_oauth_tx:${sourceType}`
}

export function saveHostedOAuthTx(storage, { sourceType, tx, orgId, surface = 'settings' } = {}) {
  const key = oauthTxStorageKey(sourceType)
  const cleanTx = typeof tx === 'string' ? tx.trim() : ''
  const cleanOrgId = typeof orgId === 'string' ? orgId.trim() : ''
  if (!storage || typeof storage.setItem !== 'function' || !key || !cleanTx || !cleanOrgId) return false
  try {
    storage.setItem(key, JSON.stringify({
      tx: cleanTx,
      orgId: cleanOrgId,
      surface: surface === 'wizard' ? 'wizard' : 'settings',
    }))
    return true
  } catch {
    return false
  }
}

export function peekHostedOAuthTx(storage, sourceType) {
  const key = oauthTxStorageKey(sourceType)
  if (!storage || typeof storage.getItem !== 'function' || !key) return null
  try {
    const raw = storage.getItem(key)
    if (!raw) return null
    const parsed = JSON.parse(raw)
    const tx = typeof parsed?.tx === 'string' ? parsed.tx.trim() : ''
    const orgId = typeof parsed?.orgId === 'string' ? parsed.orgId.trim() : ''
    if (!tx || !orgId) return null
    return { tx, orgId, surface: parsed?.surface === 'wizard' ? 'wizard' : 'settings' }
  } catch {
    return null
  }
}

export function consumeHostedOAuthTx(storage, { sourceType, expectedOrgId, expectedSurface = null } = {}) {
  const key = oauthTxStorageKey(sourceType)
  const cleanExpected = typeof expectedOrgId === 'string' ? expectedOrgId.trim() : ''
  if (!storage || typeof storage.getItem !== 'function' || !key || !cleanExpected) {
    return { ok: false, reason: 'missing' }
  }
  let raw = null
  try {
    raw = storage.getItem(key)
  } catch {
    raw = null
  } finally {
    try {
      if (typeof storage.removeItem === 'function') storage.removeItem(key)
    } catch { /* best-effort one-shot cleanup */ }
  }
  if (!raw) return { ok: false, reason: 'missing' }
  try {
    const parsed = JSON.parse(raw)
    const tx = typeof parsed?.tx === 'string' ? parsed.tx.trim() : ''
    const orgId = typeof parsed?.orgId === 'string' ? parsed.orgId.trim() : ''
    if (!tx || !orgId) return { ok: false, reason: 'missing' }
    if (orgId !== cleanExpected) {
      return { ok: false, reason: 'org_mismatch', expectedOrgId: cleanExpected, actualOrgId: orgId }
    }
    const savedSurface = parsed?.surface === 'wizard' ? 'wizard' : 'settings'
    if (expectedSurface) {
      const normExpectedSurface = expectedSurface === 'wizard' ? 'wizard' : 'settings'
      if (savedSurface !== normExpectedSurface) {
        return {
          ok: false,
          reason: 'surface_mismatch',
          expectedSurface: normExpectedSurface,
          actualSurface: savedSurface,
        }
      }
    }
    return { ok: true, tx, orgId, surface: savedSurface }
  } catch {
    return { ok: false, reason: 'missing' }
  }
}

export function canConfirmConnectorConfig({ fields, values, preview, previewSignature }) {
  if (!areRequiredConfigFieldsSet(fields, values)) return false
  if (!preview || preview.nothing_saved !== true) return false
  if (typeof preview.preview_ticket !== 'string' || !preview.preview_ticket.trim()) return false
  if (!previewSignature) return false
  return buildPreviewSignature(values) === previewSignature
}

export function formatConnectorMetricValue(reading) {
  if (!reading || reading.value === null || reading.value === undefined) {
    if (reading?.status === 'pending') return 'Pending'
    if (reading?.status === 'no_denominator') return 'No data yet'
    return '—'
  }
  const num = Number(reading.value)
  if (!Number.isFinite(num)) return String(reading.value)
  if (reading.currency) {
    const exp = Number.isInteger(reading.exponent) ? reading.exponent : 2
    const scaled = num / Math.pow(10, exp)
    try {
      return new Intl.NumberFormat(undefined, {
        style: 'currency',
        currency: String(reading.currency).toUpperCase(),
      }).format(scaled)
    } catch {
      return `${scaled.toFixed(exp)} ${String(reading.currency).toUpperCase()}`
    }
  }
  if (reading.unit === 'bp') {
    return `${(num / 100).toFixed(2)}%`
  }
  return num.toLocaleString()
}

export function humanizeSlug(slug) {
  return String(slug || '')
    .replace(/[_-]+/g, ' ')
    .replace(/\b\w/g, (ch) => ch.toUpperCase())
}

export function safeExternalRedirect(url) {
  if (typeof url !== 'string' || !url.trim()) return null
  try {
    const parsed = new URL(url.trim())
    if (parsed.protocol !== 'https:') return null
    return parsed.toString()
  } catch {
    return null
  }
}

export function safeConnectorApiPath(path) {
  if (typeof path !== 'string') return null
  const trimmed = path.trim()
  if (!trimmed || !trimmed.startsWith('/v1/connectors/')) return null
  if (
    trimmed.startsWith('//')
    || trimmed.includes('..')
    || trimmed.includes('\\')
    || trimmed.includes('#')
    || /[\r\n]/.test(trimmed)
    || /(?:%2e|%2f|%5c|%00)/i.test(trimmed)
  ) return null
  try {
    const parsed = new URL(trimmed, 'https://placeholder.local')
    if (parsed.origin !== 'https://placeholder.local') return null
    if (parsed.hash) return null
    if (!parsed.pathname.startsWith('/v1/connectors/')) return null
    const decoded = decodeURIComponent(parsed.pathname)
    if (!decoded.startsWith('/v1/connectors/') || decoded.includes('..') || decoded.includes('\\')) return null
    return `${parsed.pathname}${parsed.search}`
  } catch {
    return null
  }
}

export function isUnsupportedCatalogFailure(failure) {
  if (!failure) return false
  return failure.status === 404 || failure.status === 501 || failure.upstreamStatus === 501
}
