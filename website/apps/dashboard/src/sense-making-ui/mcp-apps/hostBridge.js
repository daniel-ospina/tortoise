const ALLOWED_HOSTNAMES = new Set([
  'tortoise.premiselabs.co',
  'app.premiselabs.co',
  'dash.premiselabs.co',
  '127.0.0.1',
  'localhost',
])

// The deployment's dashboard origin is configured by the SERVER and injected into
// the served bundle HTML as a <meta> — never read from the message payload being
// validated (a payload that names its own origin would make this allowlist
// self-authorizing). See `_ui_bundle_with_configured_origin` in tortoise/mcp_server.py.
export const WORKSPACE_ORIGIN_META_NAME = 'tortoise-workspace-origin'

export function configuredWorkspaceOrigins(doc = typeof document !== 'undefined' ? document : null) {
  if (!doc || typeof doc.querySelector !== 'function') return []
  const el = doc.querySelector(`meta[name="${WORKSPACE_ORIGIN_META_NAME}"]`)
  const raw = el && typeof el.getAttribute === 'function' ? el.getAttribute('content') || '' : ''
  return raw.split(',').map((origin) => origin.trim()).filter(Boolean)
}

function isPlainObject(val) {
  return Boolean(val) && typeof val === 'object' && !Array.isArray(val)
}

export function extractToolResultPayload(data) {
  if (!isPlainObject(data)) return null
  if (data.jsonrpc !== '2.0' || data.method !== 'ui/notifications/tool-result') return null
  const params = data.params
  if (!isPlainObject(params)) return null
  // Prefer MCP Apps _meta.ui (rich payload excluded from model-context tokens)
  // before slim structuredContent / result fallbacks.
  if (isPlainObject(params._meta?.ui)) return params._meta.ui
  if (isPlainObject(params.meta?.ui)) return params.meta.ui
  if (isPlainObject(params.result?._meta?.ui)) return params.result._meta.ui
  if (isPlainObject(params.result?.meta?.ui)) return params.result.meta.ui
  if (isPlainObject(params.structuredContent)) {
    return params.structuredContent
  }
  if (isPlainObject(params.structured_content)) {
    return params.structured_content
  }
  if (isPlainObject(params.result?.structuredContent)) {
    return params.result.structuredContent
  }
  return params
}

export function safeWorkspaceUrl(rawUrl, extraOrigins = []) {
  if (typeof rawUrl !== 'string' || !rawUrl.trim()) return null
  try {
    const parsed = new URL(rawUrl.trim())
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return null
    if (parsed.protocol === 'http:' && parsed.hostname !== '127.0.0.1' && parsed.hostname !== 'localhost') {
      return null
    }
    const extraSet = new Set(Array.isArray(extraOrigins) ? extraOrigins : [])
    if (!ALLOWED_HOSTNAMES.has(parsed.hostname) && !extraSet.has(parsed.origin)) {
      return null
    }
    return parsed.toString()
  } catch {
    return null
  }
}

export function subscribeHostToolResults(
  onPayload,
  win = typeof window !== 'undefined' ? window : null,
) {
  if (!win || typeof win.addEventListener !== 'function') {
    return () => {}
  }
  const parentWin = win.parent || null

  function handleMessage(event) {
    if (!parentWin || event?.source !== parentWin) return
    const payload = extractToolResultPayload(event?.data)
    if (payload && typeof onPayload === 'function') {
      onPayload(payload)
    }
  }

  win.addEventListener('message', handleMessage)
  if (parentWin && typeof parentWin.postMessage === 'function') {
    try {
      parentWin.postMessage(
        { jsonrpc: '2.0', method: 'ui/notifications/initialized', params: {} },
        '*',
      )
    } catch {
      // Ignore sandbox postMessage errors when parent is unavailable
    }
  }

  return () => {
    win.removeEventListener('message', handleMessage)
  }
}
