// ExportDialog.jsx — Stage 5 (#17585) + Stage 4 (#17584):
// Re-authenticated Export modal for Organization-wide and per-Graph exports.
// Calls GET /v1/organizations/{org_id}/export and GET /v1/graphs/{graph_id}/export
// through the same-origin BFF proxy, intercepts 403 REAUTH_REQUIRED to trigger
// step-up ReauthDialog, and downloads the redacted snapshot cleanly on 200.
import React, { useEffect, useRef, useState } from 'react'
import { applyBackgroundInert, containTabFocus } from './dialogFocus.js'

const API_BASE = '/api'

export const EXPORT_FORMATS = Object.freeze([
  Object.freeze({
    id: 'tortoise',
    label: 'Tortoise JSON (.json)',
    desc: 'Full graph snapshot, entities, edges, events, and organization metadata.',
    ext: 'json',
  }),
  Object.freeze({
    id: 'jsonld',
    label: 'JSON-LD 1.1 (.jsonld)',
    desc: 'Portable linked-data JSON with offline @context.',
    ext: 'jsonld',
  }),
  Object.freeze({
    id: 'turtle',
    label: 'RDF Turtle (.ttl)',
    desc: 'Semantic web RDF Turtle with reified operators and edges.',
    ext: 'ttl',
  }),
])

export function isExportReauthRequired(status, body) {
  if (status !== 403) return false
  const detail = body && typeof body === 'object' ? (body.detail || body) : body
  if (typeof detail === 'string') return /REAUTH_REQUIRED/i.test(detail)
  if (detail && typeof detail === 'object') {
    const code = detail.error_code || detail.code || ''
    const msg = detail.message || ''
    return /REAUTH_REQUIRED/i.test(String(code)) || /REAUTH_REQUIRED/i.test(String(msg))
  }
  return false
}

export function extractExportErrorMessage(status, body) {
  const detail = body && typeof body === 'object' ? (body.detail || body) : body
  if (typeof detail === 'string' && detail.trim()) return detail
  if (detail && typeof detail === 'object') {
    if (typeof detail.message === 'string' && detail.message.trim()) return detail.message
    if (typeof detail.error === 'string' && detail.error.trim()) return detail.error
  }
  if (status === 403) return 'Only organization owners can export graph data.'
  return `Export failed (HTTP ${status}).`
}

function filenameFromResponse(res, fallback) {
  const disp = res?.headers?.get?.('content-disposition') || ''
  const match = disp.match(/filename="?([^";]+)"?/i)
  return (match && match[1]) ? match[1] : fallback
}

function triggerBlobDownload(blob, filename) {
  if (typeof window === 'undefined' || typeof document === 'undefined') return
  if (typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') return
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.style.display = 'none'
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

/**
 * Execute an Organization or Graph export request.
 * Returns:
 *   { status: 'ok', filename }
 *   { status: 'reauth_required', message }
 *   { status: 'error', message }
 */
export async function executeExportDownload({
  orgId,
  graphId = null,
  format = 'tortoise',
  liveOnly = false,
  excludeEpisodic = false,
}) {
  const params = new URLSearchParams()
  if (graphId) params.set('org_id', orgId)
  params.set('format', format)
  if (liveOnly) params.set('live_only', 'true')
  if (excludeEpisodic) params.set('exclude_episodic', 'true')
  const qs = params.toString()

  const res = graphId
    ? await fetch(`${API_BASE}/v1/graphs/${encodeURIComponent(graphId)}/export?${qs}`, {
        method: 'GET',
        credentials: 'same-origin',
      })
    : await fetch(`${API_BASE}/v1/organizations/${encodeURIComponent(orgId)}/export?${qs}`, {
        method: 'GET',
        credentials: 'same-origin',
      })

  if (!res.ok) {
    let body = null
    try { body = await res.json() } catch { /* non-JSON */ }
    if (isExportReauthRequired(res.status, body)) {
      return {
        status: 'reauth_required',
        message: extractExportErrorMessage(res.status, body),
      }
    }
    return {
      status: 'error',
      message: extractExportErrorMessage(res.status, body),
    }
  }

  const fmtMeta = EXPORT_FORMATS.find((f) => f.id === format) || EXPORT_FORMATS[0]
  const safeBase = (graphId || orgId || 'tortoise').replace(/[^a-zA-Z0-9_-]/g, '_')
  const filename = filenameFromResponse(res, `tortoise-export-${safeBase}.${fmtMeta.ext}`)
  const blob = await res.blob()
  triggerBlobDownload(blob, filename)
  return { status: 'ok', filename }
}

export function ExportDialog({
  open,
  orgId,
  orgName = '',
  graphId = null,
  graphName = '',
  initialFormat = 'tortoise',
  initialLiveOnly = false,
  initialExcludeEpisodic = false,
  isOwner = false,
  busy = false,
  error = '',
  notice = '',
  dialogRef: externalDialogRef = null,
  onClose,
  onStartExport,
}) {
  const [format, setFormat] = useState(initialFormat || 'tortoise')
  const [liveOnly, setLiveOnly] = useState(Boolean(initialLiveOnly))
  const [excludeEpisodic, setExcludeEpisodic] = useState(Boolean(initialExcludeEpisodic))
  const internalDialogRef = useRef(null)
  const dialogRef = externalDialogRef || internalDialogRef
  const prevOpenRef = useRef(false)
  const prevBusyRef = useRef(false)

  useEffect(() => {
    setFormat(initialFormat || 'tortoise')
  }, [initialFormat])

  useEffect(() => {
    setLiveOnly(Boolean(initialLiveOnly))
  }, [initialLiveOnly])

  useEffect(() => {
    setExcludeEpisodic(Boolean(initialExcludeEpisodic))
  }, [initialExcludeEpisodic])

  useEffect(() => {
    if (open && !prevOpenRef.current) {
      setFormat(initialFormat || 'tortoise')
      setLiveOnly(Boolean(initialLiveOnly))
      setExcludeEpisodic(Boolean(initialExcludeEpisodic))
    }
    prevOpenRef.current = Boolean(open)
  }, [open, initialFormat, initialLiveOnly, initialExcludeEpisodic])

  useEffect(() => {
    if (!open || typeof document === 'undefined') return undefined
    const el = dialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    if (typeof el.focus === 'function' && !(el.contains && el.contains(document.activeElement))) {
      el.focus()
    }
    return () => release()
  }, [open])

  useEffect(() => {
    const wasBusy = prevBusyRef.current
    prevBusyRef.current = Boolean(busy)
    if (!open || typeof document === 'undefined') return
    const el = dialogRef.current
    if (!el) return
    const active = document.activeElement
    const lostOutside = !active || active === document.body || active === document.documentElement || !el.contains(active)
    const stuckOnDisabled = Boolean(active && el.contains(active) && active.disabled)
    if (busy) {
      if ((lostOutside || stuckOnDisabled) && typeof el.focus === 'function') el.focus()
    } else if ((wasBusy && (lostOutside || active === el)) || (Boolean(error || notice) && lostOutside)) {
      const target = el.querySelector('button[type="submit"]:not([disabled])')
        || el.querySelector('button:not([disabled])')
        || el
      if (target && typeof target.focus === 'function') target.focus()
    }
  }, [open, busy, error, notice])

  if (!open) return null

  const targetTitle = graphId
    ? `Export graph — ${graphName || graphId}`
    : `Export organization — ${orgName || orgId || 'Organization'}`

  return (
    <div className="modal-backdrop" onClick={() => { if (!busy) onClose?.() }}>
      <div
        className="modal export-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="export-modal-title"
        ref={dialogRef}
        tabIndex={-1}
        onClick={(e) => e.stopPropagation()}
        onKeyDown={(e) => {
          if (e.key === 'Tab') {
            if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault()
          } else if (e.key === 'Escape' && !busy) {
            onClose?.()
          }
        }}
      >
        <h3 id="export-modal-title">{targetTitle}</h3>
        <p className="dim small" style={{ marginTop: 4 }}>
          Exports are redacted for secrets and audited. Fresh sign-in verification is required before any download starts.
        </p>

        {!isOwner ? (
          <p className="error" role="alert" style={{ marginTop: 10 }}>
            Only Organization owners can export data.
          </p>
        ) : (
          <form
            className="export-form"
            onSubmit={(e) => {
              e.preventDefault()
              if (busy) return
              onStartExport?.({
                orgId,
                orgName: orgName || '',
                graphId: graphId || null,
                graphName: graphName || '',
                format,
                liveOnly,
                excludeEpisodic,
              })
            }}
          >
            <fieldset className="export-fieldset">
              <legend className="dim small">Format</legend>
              {EXPORT_FORMATS.map((fmt) => (
                <label key={fmt.id} className="export-option">
                  <input
                    type="radio"
                    name="export-format"
                    value={fmt.id}
                    checked={format === fmt.id}
                    disabled={busy}
                    onChange={() => setFormat(fmt.id)}
                  />
                  <span>
                    <strong>{fmt.label}</strong>
                    <span className="dim small" style={{ display: 'block' }}>{fmt.desc}</span>
                  </span>
                </label>
              ))}
            </fieldset>

            <div className="export-filters">
              <label className="export-check">
                <input
                  type="checkbox"
                  checked={liveOnly}
                  disabled={busy}
                  onChange={(e) => setLiveOnly(e.target.checked)}
                />
                <span className="small">Live knowledge only (exclude superseded records)</span>
              </label>
              <label className="export-check">
                <input
                  type="checkbox"
                  checked={excludeEpisodic}
                  disabled={busy}
                  onChange={(e) => setExcludeEpisodic(e.target.checked)}
                />
                <span className="small">Exclude raw episodic sessions</span>
              </label>
            </div>

            {notice && <p className="live small" role="status">{notice}</p>}
            {error && <p className="error" role="alert">{error}</p>}

            <div className="new-key-actions" style={{ marginTop: 14 }}>
              <button type="button" className="ghost" disabled={busy} onClick={onClose}>
                Cancel
              </button>
              <button type="submit" className="btn-primary" disabled={busy}>
                {busy ? 'Exporting…' : 'Verify & export'}
              </button>
            </div>
          </form>
        )}

        {!isOwner && (
          <div className="new-key-actions" style={{ marginTop: 14 }}>
            <button type="button" className="ghost" autoFocus onClick={onClose}>Close</button>
          </div>
        )}
      </div>
    </div>
  )
}
