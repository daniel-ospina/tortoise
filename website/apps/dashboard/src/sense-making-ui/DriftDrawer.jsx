import {
  driftDismissActionLabel,
  driftHeadlineForSystem,
  driftInternalRealityLabel,
  driftOfficialRecordLabel,
  driftReadOnlyWritebackNote,
  driftSnoozeActionLabel,
  driftSyncActionLabel,
  formatLastSyncedAgo,
  formatRelativeTime,
  plainSignalCredibilityLabel,
  realityConfidenceBadge,
  realityConfidenceSummary,
  resolveSystemName,
} from './vocabulary.js'

const READ_ONLY_TRIAGE_NOTE =
  'Read-only view — snoozing or dismissing sync alerts requires a contributor or owner role.'

function formatOfficialStateEntries(officialState) {
  if (officialState === null || officialState === undefined || officialState === '') {
    return []
  }
  if (typeof officialState === 'string') {
    return [['State', officialState]]
  }
  if (Array.isArray(officialState)) {
    return officialState.map((v, idx) => [
      `Item ${idx + 1}`,
      typeof v === 'object' && v !== null ? JSON.stringify(v) : String(v),
    ])
  }
  if (typeof officialState === 'object') {
    return Object.entries(officialState)
      .filter(([, v]) => v !== null && v !== undefined && v !== '')
      .map(([k, v]) => [
        k,
        typeof v === 'object' && v !== null ? JSON.stringify(v) : String(v),
      ])
  }
  return [['State', String(officialState)]]
}

export function DriftDrawer({
  driftItem = null,
  driftItems = [],
  canWrite = false,
  actionBusy = false,
  notice = '',
  error = '',
  onSelectDriftEntity = null,
  onWriteback = null,
  onSnooze = null,
  onDismiss = null,
  onClose = null,
}) {
  const queueItems = Array.isArray(driftItems) ? driftItems : []
  const activeItem = driftItem || queueItems[0] || null

  if (!activeItem) {
    return (
      <aside className="sm-card sm-drift-drawer" aria-label="Canonical Drift Comparison">
        <div className="sm-card-header">
          <div>
            <span className="sm-dim">Sync comparison</span>
            <h3 className="sm-card-title">No active sync drift</h3>
          </div>
          {typeof onClose === 'function' && (
            <button type="button" className="sm-chip-btn sm-btn-xs" onClick={onClose}>
              Close
            </button>
          )}
        </div>
        {notice && (
          <div className="sm-banner" role="status" aria-live="polite">
            <span>{notice}</span>
          </div>
        )}

        {error && (
          <div className="sm-banner error" role="alert">
            <span>{error}</span>
          </div>
        )}

        <p className="sm-dim">
          No active sync discrepancies are queued for this item in the current graph.
        </p>
      </aside>
    )
  }

  const systemName = resolveSystemName(activeItem.system_name)
  const headline = driftHeadlineForSystem(systemName)
  const officialHeading = driftOfficialRecordLabel(systemName)
  const internalHeading = driftInternalRealityLabel()
  const lastSyncedLabel = formatLastSyncedAgo(activeItem.last_synced_at)
  const officialEntries = formatOfficialStateEntries(activeItem.official_state)
  const signals = Array.isArray(activeItem.contradicting_signals)
    ? activeItem.contradicting_signals
    : []
  const confBadge = realityConfidenceBadge(activeItem.reality_confidence)
  const confSummary = realityConfidenceSummary(activeItem.reality_confidence)

  const itemCaps = activeItem.capabilities || {}
  const canWriteback = itemCaps.can_writeback === true
  const canTriage = Boolean(
    typeof itemCaps.can_write === 'boolean' ? itemCaps.can_write : canWrite,
  )

  return (
    <aside className="sm-card sm-drift-drawer" aria-label="Canonical Drift Comparison">
      <div className="sm-card-header">
        <div>
          <span className="sm-pill sm-pill-xs bad">{headline}</span>
          <h3 className="sm-card-title">{activeItem.entity_name || activeItem.entity_id}</h3>
        </div>
        {typeof onClose === 'function' && (
          <button type="button" className="sm-chip-btn sm-btn-xs" onClick={onClose}>
            Close
          </button>
        )}
      </div>

      {queueItems.length > 1 && typeof onSelectDriftEntity === 'function' && (
        <label className="sm-field">
          <span className="sm-dim">Active sync alerts ({queueItems.length})</span>
          <select
            className="sm-select"
            aria-label="Select drift item"
            value={activeItem.entity_id}
            onChange={(e) => onSelectDriftEntity(e.target.value)}
          >
            {queueItems.map((item) => (
              <option key={item.entity_id} value={item.entity_id}>
                {item.entity_name || item.entity_id} — {driftHeadlineForSystem(item.system_name)}
              </option>
            ))}
          </select>
        </label>
      )}

      {notice && (
        <div className="sm-banner" role="status" aria-live="polite">
          <span>{notice}</span>
        </div>
      )}

      {error && (
        <div className="sm-banner error" role="alert">
          <span>{error}</span>
        </div>
      )}

      <div className="sm-drift-compare">
        <section className="sm-drift-pane sm-drift-official" aria-label={officialHeading}>
          <div className="sm-card-header">
            <span className="sm-section-label">{officialHeading}</span>
            <span className="sm-pill sm-pill-xs dim">Untouched</span>
          </div>

          <div className="sm-drift-meta">
            {activeItem.external_id && (
              <span className="sm-dim">Record ID: <strong>{activeItem.external_id}</strong></span>
            )}
            {lastSyncedLabel && <span className="sm-dim">{lastSyncedLabel}</span>}
          </div>

          {officialEntries.length > 0 ? (
            <dl className="sm-grounding-metrics sm-drift-official-fields">
              {officialEntries.map(([key, val]) => (
                <div key={key}>
                  <dt>{key}</dt>
                  <dd>{val}</dd>
                </div>
              ))}
            </dl>
          ) : (
            <p className="sm-dim">Official record snapshot preserved without local edits.</p>
          )}
        </section>

        <section className="sm-drift-pane sm-drift-internal" aria-label={internalHeading}>
          <div className="sm-card-header">
            <span className="sm-section-label">{internalHeading}</span>
            <span className={`sm-pill sm-pill-xs ${confBadge.tone}`}>{confBadge.label}</span>
          </div>

          <p className="sm-dim">{confSummary}</p>

          {signals.length === 0 ? (
            <p className="sm-dim">No contradicting internal signals visible.</p>
          ) : (
            <ul className="sm-drift-signals">
              {signals.map((sig, idx) => {
                const credLabel = plainSignalCredibilityLabel(sig.credibility_tier)
                const observedRel = formatRelativeTime(sig.observed_at)
                return (
                  <li key={sig.id || idx} className="sm-drift-signal-item">
                    <div className="sm-drift-signal-text">{sig.text || 'Internal signal'}</div>
                    <div className="sm-drift-signal-meta sm-dim">
                      {credLabel && <span>{credLabel}</span>}
                      {observedRel && (
                        <span>{credLabel ? ' · ' : ''}{observedRel}</span>
                      )}
                    </div>
                  </li>
                )
              })}
            </ul>
          )}
        </section>
      </div>

      <section className="sm-drift-actions" aria-label="Reconciliation actions">
        <div className="sm-pill-group">
          {canWriteback && typeof onWriteback === 'function' && (
            <button
              type="button"
              className="sm-btn primary sm-btn-xs"
              disabled={actionBusy}
              onClick={() => onWriteback(activeItem)}
            >
              {driftSyncActionLabel(systemName)}
            </button>
          )}
          {canTriage && typeof onSnooze === 'function' && (
            <button
              type="button"
              className="sm-btn sm-btn-xs"
              disabled={actionBusy}
              onClick={() => onSnooze(activeItem)}
            >
              {driftSnoozeActionLabel()}
            </button>
          )}
          {canTriage && typeof onDismiss === 'function' && (
            <button
              type="button"
              className="sm-btn sm-btn-xs"
              disabled={actionBusy}
              onClick={() => onDismiss(activeItem)}
            >
              {driftDismissActionLabel()}
            </button>
          )}
        </div>

        {!canWriteback && (
          <p className="sm-dim sm-readonly-note">
            {driftReadOnlyWritebackNote(systemName)}
          </p>
        )}
        {!canTriage && (
          <p className="sm-dim sm-readonly-note">{READ_ONLY_TRIAGE_NOTE}</p>
        )}
      </section>
    </aside>
  )
}
