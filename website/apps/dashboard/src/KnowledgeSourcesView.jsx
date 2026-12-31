// KnowledgeSourcesView.jsx — Stage 5 (#17585 / D19 Option A):
// Lives under `Knowledge → Sources` (`#/map/sources`). Consolidates direct
// knowledge inputs that previously bloated Settings:
//   - Upload files (DocumentUpload)
//   - Captured agent sessions (transcript view, #3520 extraction status,
//     #3885 type-to-confirm deletion with #8670 APG focus/inert containment)
import React, { useEffect, useRef, useState } from 'react'
import { DocumentUpload } from './DocumentUpload.jsx'
import { CAPTURE_OPT_IN_LINE } from './harnesses.js'
import {
  DELETE_CONFIRM_WORD,
  DELETE_CONSEQUENCES,
  kindBadgeClass,
  sessionRowMeta,
  transcriptModel,
  turnRoleClass,
} from './capturedSessions.js'
import { deleteTypedMatches } from './graphs.js'
import {
  applyBackgroundInert,
  containTabFocus,
  rememberFocusedTrigger,
  restoreFocus,
} from './dialogFocus.js'
import { KNOWLEDGE_SOURCES_SECTION_ID } from './dashboardNav.js'

function fmtTime(iso) {
  if (!iso) return '—'
  try { return new Date(iso).toLocaleString() } catch { return iso }
}

function SourcesTranscriptPanel({ sessionId, detail, loading, error, onRetry, onClose }) {
  if (loading && !detail) {
    return (
      <div className="session-detail" aria-label={`Session ${sessionId} transcript`}>
        <p className="dim">Loading transcript…</p>
      </div>
    )
  }
  if (error && !detail) {
    return (
      <div className="session-detail" aria-label={`Session ${sessionId} transcript`}>
        <p className="error" role="alert">{error}</p>
        <div style={{ marginTop: '0.5rem', display: 'flex', gap: '0.5rem' }}>
          {onRetry && <button type="button" className="ghost small" onClick={onRetry}>Retry</button>}
          <button type="button" className="ghost small" onClick={onClose}>Close</button>
        </div>
      </div>
    )
  }
  if (!detail) return null
  const tm = transcriptModel(detail)
  return (
    <div className="session-detail" aria-label={`Session ${sessionId} transcript`} style={{ marginTop: 12 }}>
      <div className="row" style={{ marginBottom: 8 }}>
        <div className="dim small">
          Transcript — {tm.counts.turns} turns · {tm.counts.extracted} extracted memory
          {tm.extractionLabel && (
            <span className="dim small" style={{ marginLeft: '0.5rem' }} aria-live="polite">
              · {tm.extractionLabel}
            </span>
          )}
          {tm.actor && <span style={{ marginLeft: '0.5rem' }}>{tm.actor.includes('@') ? `by ${tm.actor}` : tm.actor}</span>}
          {tm.machineId && tm.model && (
            <span className="dim small" style={{ marginLeft: '0.4rem' }} title={`${tm.machineId} · ${tm.model}`}>
              · {tm.machineId} · {tm.model}
            </span>
          )}
          {tm.machineId && !tm.model && (
            <span className="dim small" style={{ marginLeft: '0.4rem' }} title={tm.machineId}>· {tm.machineId}</span>
          )}
          {!tm.machineId && tm.model && (
            <span className="dim small" style={{ marginLeft: '0.4rem' }} title={tm.model}>· {tm.model}</span>
          )}
        </div>
        <button type="button" className="ghost small" onClick={onClose}>Close transcript</button>
      </div>
      {tm.turns.length === 0 ? (
        <p className="dim small">No conversation turns stored for this session.</p>
      ) : (
        <div className="turn-list">
          {tm.turns.map((t, i) => (
            <div key={t.id || `t${i}`} className={`turn-item ${turnRoleClass(t.role)}`}>
              <div className="turn-header">
                <span className="turn-role">{t.role || 'unknown'}</span>
                {t.id && <span className="turn-index">{t.id}</span>}
              </div>
              <div className="turn-content">{t.content}</div>
            </div>
          ))}
        </div>
      )}
      {tm.extracted.length > 0 && (
        <div className="session-section">
          <h3>Extracted memory</h3>
          <div className="extracted-list">
            {tm.extracted.map((p) => (
              <div key={p.id || p.content} className="extracted-item">
                <div className="extracted-header">
                  <span className={`kind-badge ${kindBadgeClass(p.kind)}`}>{p.kind || 'statement'}</span>
                </div>
                <div className="turn-content">{p.content}</div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}

export function KnowledgeSourcesView({
  orgId = '',
  graphId = 'default',
  graphs = [],
  state = null,
  sessions = [],
  sessionsOn = false,
  sessionsLoading = false,
  sessionsLoaded = false,
  onRetrySessions = null,
  selectedSessionId = null,
  onViewSession = null,
  onClearSessionDetail = null,
  sessionDetail = null,
  detailLoading = false,
  sessionDetailError = null,
  onDeleteSession = null,
  deletingSessionId = null,
  sessionsActionError = null,
  onClearSessionsActionError = null,
  onOpenIntegrations = null,
}) {
  const openSessionId = selectedSessionId ? String(selectedSessionId) : null
  const [confirmSessionId, setConfirmSessionId] = useState(null)
  const [sessionConfirmTyped, setSessionConfirmTyped] = useState('')
  const sessionDeleteDialogRef = useRef(null)
  const sessionDeleteInertRef = useRef(null)
  const sessionDeleteRestoreRef = useRef(null)

  const sessionDeleteArmed = !sessionsLoading && !!state && sessionsOn && sessionsLoaded
    && !!confirmSessionId && sessions.some((x) => String(x.id) === confirmSessionId)

  const sessionDeleteClose = () => {
    setConfirmSessionId(null)
    setSessionConfirmTyped('')
    if (sessionDeleteInertRef.current) sessionDeleteInertRef.current()
    restoreFocus(sessionDeleteRestoreRef)
  }

  useEffect(() => {
    if (!sessionDeleteArmed || typeof document === 'undefined') return undefined
    const el = sessionDeleteDialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    sessionDeleteInertRef.current = release
    if (typeof el.focus === 'function'
      && !(el.contains && el.contains(document.activeElement))) el.focus()
    return () => { sessionDeleteInertRef.current = null; release() }
  }, [sessionDeleteArmed])

  return (
    <section className="knowledge-sources" aria-labelledby={KNOWLEDGE_SOURCES_SECTION_ID}>
      <div className="row" style={{ marginBottom: 14 }}>
        <div>
          <h2 id={KNOWLEDGE_SOURCES_SECTION_ID} tabIndex={-1} style={{ marginBottom: 4 }}>
            Sources
          </h2>
          <p className="dim small">
            Upload files directly into your graphs and inspect or remove captured agent sessions for this Organization.
          </p>
        </div>
        {typeof onOpenIntegrations === 'function' && (
          <button type="button" className="ghost small" onClick={onOpenIntegrations}>
            Manage integrations →
          </button>
        )}
      </div>

      <div className="card" style={{ marginBottom: 18 }}>
        <DocumentUpload orgId={orgId} graphId={graphId || 'default'} graphs={graphs} />
      </div>

      <section className="card" aria-labelledby="knowledge-captured-sessions-heading">
        <div className="row" style={{ marginBottom: 6 }}>
          <h3 id="knowledge-captured-sessions-heading" tabIndex={-1} style={{ margin: 0, fontSize: 16 }}>
            Captured sessions
          </h3>
          {typeof onOpenIntegrations === 'function' && (
            <button type="button" className="ghost small" onClick={onOpenIntegrations}>
              Recording settings →
            </button>
          )}
        </div>
        <p className="dim small" style={{ marginBottom: 10 }}>
          When session recording is on, future sessions from machines that opted in (via <code>{CAPTURE_OPT_IN_LINE}</code> on hook harnesses, or by installing the capture extension or plugin) are filed to this Organization as memory sources.
        </p>

        {!sessionsLoading && state && sessionsOn && state.capture_extract === false && (
          <p className="dim small" style={{ marginBottom: 8 }}>
            Extraction into memory is off. New captures are stored and searchable, but not extracted until extraction is turned back on under Settings → Integrations.
          </p>
        )}

        {sessionsLoading ? (
          <p className="dim">Loading capture status…</p>
        ) : !state ? (
          <p className="dim">Couldn’t load capture status. Refresh to retry.</p>
        ) : !sessionsOn ? (
          <p className="dim">
            Session recording is off, so new sessions are not captured. Turn it on under Settings → Integrations.
          </p>
        ) : !sessionsLoaded ? (
          <p className="dim small">
            Couldn&apos;t load captured sessions.{' '}
            {onRetrySessions && (
              <button type="button" className="ghost small" onClick={onRetrySessions}>Retry</button>
            )}
          </p>
        ) : sessions.length === 0 ? (
          <p className="dim">No captured sessions yet — recordings appear here after your agent&apos;s first session.</p>
        ) : (
          <>
            <ul className="captured-sessions" style={{ listStyle: 'none', margin: '0.4rem 0 0', padding: 0 }}>
              {sessions.map((s) => {
                const meta = sessionRowMeta(s)
                const sid = String(s.id)
                const open = openSessionId === sid
                const deleting = deletingSessionId === sid
                return (
                  <li key={sid} className="captured-session" style={{ display: 'flex', flexWrap: 'wrap', gap: '0.75rem', alignItems: 'baseline', padding: '0.45rem 0', borderBottom: '1px solid var(--border,#1e293b)' }}>
                    <span className="small">{fmtTime(s.created_at)}</span>
                    <span className="dim small">{meta.turns} turns · {meta.extracted} extracted</span>
                    {meta.extractionLabel && (
                      <span
                        className="capture-state dim small"
                        aria-live="polite"
                        title={meta.extractionStatus ? `extraction: ${meta.extractionStatus}` : undefined}
                      >
                        {meta.extractionLabel}
                      </span>
                    )}
                    {meta.actor && (
                      <span className="dim small" title={meta.actor}>
                        {meta.actor.includes('@') ? `by ${meta.actor}` : meta.actor}
                      </span>
                    )}
                    {meta.machineId && <span className="dim small">· {meta.machineId}</span>}
                    {meta.model && <span className="dim small">· {meta.model}</span>}
                    <code className="dim small" style={{ marginLeft: 'auto' }}>{sid.slice(0, 12)}…</code>
                    <span style={{ display: 'flex', gap: '0.4rem' }}>
                      <button
                        type="button"
                        className="ghost small"
                        aria-expanded={open}
                        onClick={() => (open ? onClearSessionDetail?.() : onViewSession?.(s.id))}
                        disabled={!!deletingSessionId}
                      >
                        {open ? 'Close' : 'View'}
                      </button>
                      {/* // #3885 (e): arm the type-to-confirm modal */}
                      <button
                        type="button"
                        className="ghost small"
                        style={{ color: 'var(--red,#f87171)' }}
                        disabled={!!deletingSessionId}
                        onClick={() => {
                          rememberFocusedTrigger(sessionDeleteRestoreRef)
                          onClearSessionsActionError?.()
                          setConfirmSessionId(sid)
                          setSessionConfirmTyped('')
                        }}
                      >
                        {deleting ? 'Deleting…' : 'Delete'}
                      </button>
                    </span>
                  </li>
                )
              })}
            </ul>

            {sessionsActionError && !sessionDeleteArmed && (
              <p className="error" role="alert" style={{ marginTop: '0.5rem' }}>{sessionsActionError}</p>
            )}

            {openSessionId && (
              <SourcesTranscriptPanel
                sessionId={openSessionId}
                detail={sessionDetail && String(sessionDetail.id) === openSessionId ? sessionDetail : null}
                loading={detailLoading}
                error={sessionDetailError}
                onRetry={onViewSession ? () => onViewSession(openSessionId) : null}
                onClose={onClearSessionDetail}
              />
            )}

            {sessionDeleteArmed && (() => {
              const ds = sessions.find((x) => String(x.id) === confirmSessionId)
              if (!ds) return null
              const sessionTypedOk = deleteTypedMatches(sessionConfirmTyped, DELETE_CONFIRM_WORD)
              const sessionBusy = deletingSessionId === confirmSessionId
              return (
                <div className="modal-backdrop" onClick={() => { if (!sessionBusy) sessionDeleteClose() }}>
                  <div
                    className="modal graph-delete-modal session-delete-modal"
                    role="dialog"
                    aria-modal="true"
                    aria-label="Delete captured session"
                    onClick={(e) => e.stopPropagation()}
                    ref={sessionDeleteDialogRef}
                    tabIndex={-1}
                    onKeyDown={(e) => {
                      if (e.key === 'Tab') {
                        if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault()
                      }
                    }}
                  >
                    <h3>Delete this captured session?</h3>
                    <p className="danger-note">This cannot be undone — think before you confirm.</p>
                    <ul className="dim small">
                      {DELETE_CONSEQUENCES.map((line) => <li key={line}>{line}</li>)}
                    </ul>
                    <p className="dim small" style={{ margin: '0.6rem 0 0.4rem' }}>
                      Type <code>{DELETE_CONFIRM_WORD}</code> to confirm:
                    </p>
                    <input
                      autoFocus
                      className="delete-confirm-input"
                      value={sessionConfirmTyped}
                      aria-label={`Type ${DELETE_CONFIRM_WORD} to confirm`}
                      onChange={(e) => setSessionConfirmTyped(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && sessionTypedOk && !sessionBusy) {
                          e.preventDefault()
                          onDeleteSession?.(ds.id)
                        }
                        if (e.key === 'Escape' && !sessionBusy) sessionDeleteClose()
                      }}
                    />
                    <div className="new-key-actions" style={{ marginTop: '0.8rem' }}>
                      <button type="button" className="ghost" disabled={sessionBusy} onClick={sessionDeleteClose}>Cancel</button>
                      <button
                        type="button"
                        className="danger"
                        disabled={!sessionTypedOk || sessionBusy}
                        onClick={() => onDeleteSession?.(ds.id)}
                      >
                        {sessionBusy ? 'Deleting…' : 'Delete session'}
                      </button>
                    </div>
                    {sessionsActionError && (
                      <p className="error" role="alert" style={{ margin: '0.8rem 0 0' }}>{sessionsActionError}</p>
                    )}
                  </div>
                </div>
              )
            })()}
          </>
        )}
      </section>
    </section>
  )
}
