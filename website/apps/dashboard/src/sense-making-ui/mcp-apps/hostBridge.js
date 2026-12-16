const ALLOWED_HOSTNAMES = new Set([
  'tortoise.premiselabs.co',
  'dash.premiselabs.co',
  '127.0.0.1',
  'localhost',
])

export function extractToolResultPayload(data) {
  if (!data || typeof data !== 'object') return null
  if (data.jsonrpc !== '2.0' || data.method !== 'ui/notifications/tool-result') return null
  const params = data.params
  if (!params || typeof params !== 'object') return null
  if (params.structuredContent && typeof params.structuredContent === 'object') {
    return params.structuredContent
  }
  if (params.structured_content && typeof params.structured_content === 'object') {
    return params.structured_content
  }
  if (params.result?.structuredContent && typeof params.result.structuredContent === 'object') {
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
