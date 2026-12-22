import { useEffect, useSyncExternalStore } from 'react'
import { pollWebsiteSeed, submitWebsiteSeed } from './websiteSeed.js'

// The organization creation handler owns the only POST. A new map tab or
// resumed wizard only needs the server job ID to check that import.
const POST_TIMEOUT = 30_000
const POLL_TIMEOUT = 5 * 60_000
const STATUS_TTL = 10 * 60_000
const CHANGE = 'tortoise:website-import'
const memory = new Map()

function keyFor(orgId) {
  return orgId ? `tortoise.websiteImport.${orgId}` : ''
}

function read(key) {
  if (!key) return null
  if (memory.has(key)) return memory.get(key)
  try { return window.localStorage.getItem(key) } catch { return null }
}

function parse(raw) {
  try {
    const record = JSON.parse(raw)
    if (Number.isFinite(record?.expiresAt) && ['loading', 'done', 'error'].includes(record.status)) {
      return record
    }
  } catch { /* Discard a corrupt browser hint. */ }
  return null
}

function save(key, status, ttl = STATUS_TTL, jobId) {
  // Do not store the submitted URL, server response, or map contents.
  const raw = JSON.stringify({ status, expiresAt: Date.now() + ttl, jobId })
  try {
    window.localStorage.setItem(key, raw)
    memory.delete(key)
  } catch {
    // Storage can be disabled. Keep setup and progress working in this tab.
    memory.set(key, raw)
  }
  window.dispatchEvent(new Event(CHANGE))
  return raw
}

function subscribe(update) {
  window.addEventListener('storage', update)
  window.addEventListener(CHANGE, update)
  return () => {
    window.removeEventListener('storage', update)
    window.removeEventListener(CHANGE, update)
  }
}

export async function startOnboardingWebsite({ orgId, url }) {
  const key = keyFor(orgId)
  if (!key || !url?.trim()) return
  const current = parse(read(key))
  if (current?.status === 'loading' && current.expiresAt > Date.now()) return
  const pending = save(key, 'loading', POST_TIMEOUT)
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), POST_TIMEOUT)
  try {
    const { jobId, preview } = await submitWebsiteSeed({ orgId, url, signal: controller.signal })
    if (read(key) !== pending) return
    if (preview) save(key, 'done')
    else save(key, 'loading', POLL_TIMEOUT, jobId)
  } catch {
    if (read(key) === pending) save(key, 'error')
  } finally {
    clearTimeout(timeout)
  }
}

export function useOnboardingWebsite(orgId) {
  const key = keyFor(orgId)
  const raw = useSyncExternalStore(subscribe, () => read(key), () => null)
  const { status, expiresAt, jobId } = parse(raw) || {}
  useEffect(() => {
    if (!status || !key) return
    const controller = new AbortController()
    function finish(status) {
      if (!controller.signal.aborted && read(key) === raw) save(key, status)
    }
    const remaining = expiresAt - Date.now()
    const timeout = setTimeout(() => {
      if (read(key) !== raw) return
      if (status === 'loading' && remaining > 0) {
        finish('error')
      } else {
        memory.delete(key)
        try { window.localStorage.removeItem(key) } catch { /* Storage disabled. */ }
        window.dispatchEvent(new Event(CHANGE))
      }
    }, Math.max(remaining, 0))
    if (remaining > 0 && status === 'loading' && jobId) {
      pollWebsiteSeed({ orgId, jobId, signal: controller.signal, pollTimeoutMs: remaining })
        .then(() => finish('done'), () => finish('error'))
    }
    return () => {
      clearTimeout(timeout)
      controller.abort()
    }
  }, [orgId, key, raw, status, expiresAt, jobId])
  return expiresAt > Date.now() ? status : 'idle'
}
