import { useState } from 'react'

import {
  safeExternalUrl,
  supersessionBadgeForState,
} from './vocabulary.js'

const READ_ONLY_PROMOTE_NOTE =
  'Read-only view — locking in updates requires a contributor or owner role.'

function plainCredibilityLabel(tier) {
  const clean = String(tier || '').trim().toLowerCase()
  if (!clean) return null
  if (clean === 't0' || clean === 'gold') return 'Verified primary source'
  if (clean === 't1' || clean === 'high') return 'High credibility'
  if (clean === 't2' || clean === 'medium') return 'Medium credibility'
  if (clean === 't3' || clean === 'low') return 'Supporting note'
  if (clean === 't4' || clean === 'unverified') return 'Unverified note'
  return null
}

function describeConfidenceEvent(ev) {
  if (ev?.summary) return ev.summary
  const payload = ev?.payload || {}
  const parts = []
  if (payload.confidence !== undefined && payload.confidence !== null) {
    parts.push(`confidence ${payload.confidence}`)
  }
  if (payload.reason) parts.push(String(payload.reason))
  if (payload.validTo || payload.valid_to) {
    parts.push(`until ${payload.validTo || payload.valid_to}`)
  }
  if (parts.length > 0) {
    const ts = ev?.ts || payload.ts
    return ts ? `${parts.join(' · ')} · ${ts}` : parts.join(' · ')
  }
  return ev?.type || 'Confidence updated'
}

export function HistoryDrawer({
  history = null,
  loading = false,
  error = null,
  focusSupersession = false,
  actionBusy = false,
  notice = '',
  onApproveSupersession = null,
  onRejectSupersession = null,
  onRestoreSupersession = null,
  onUnmerge = null,
  onClose = null,
}) {
  const [confirmingMergeId, setConfirmingMergeId] = useState(null)
  if (!history && !loading && !error) return null

  const entity = history?.entity || {}
  const grounding = history?.grounding || entity?.grounding || null
  const supersession = history?.supersession || null
  const mergeInfo = history?.merge || entity?.merge || null
  const mergeReceipts = Array.isArray(mergeInfo?.receipts) ? mergeInfo.receipts : []
  const sources = Array.isArray(history?.sources) ? history.sources : []
  const revisions = Array.isArray(history?.revisions) ? history.revisions : []
  const readings = Array.isArray(history?.readings) ? history.readings : []
  const confidenceHistory = Array.isArray(history?.confidence_history) ? history.confidence_history : []
  const canPromote = Boolean(
    history?.capabilities?.can_promote ?? entity?.capabilities?.can_promote ?? false,
  )
  const supBadge = supersessionBadgeForState(supersession)
  const isSettledOrSuperseded = Boolean(
    supersession?.band === 'settled' ||
      supersession?.locked_in ||
      entity?.status === 'superseded',
  )
  // A node retired another way (archived/retracted/deprecated) is refused by
  // the restore endpoint, so do not offer the control for it.
  const canRestore = canPromote &&
    typeof onRestoreSupersession === 'function' &&
    !['archived', 'retracted', 'deprecated', 'outdated'].includes(
      String(entity?.status || '').toLowerCase(),
    )

  return (
    <aside className="sm-card sm-history-drawer" aria-label="Sources and History">
      <div className="sm-card-header">
        <div>
          <span className="sm-dim">Sources &amp; History</span>
          <h3 className="sm-card-title">{entity.title || 'Selected entity'}</h3>
        </div>
        {typeof onClose === 'function' && (
          <button type="button" className="sm-chip-btn" onClick={onClose}>
            Close
          </button>
        )}
      </div>

      {notice && <div className="sm-banner" role="status" aria-live="polite"><span>{notice}</span></div>}
      {loading && <p className="sm-dim">Loading provenance and history…</p>}
      {error && <div className="sm-banner error" role="alert">{error}</div>}

      {history && (
        <>
          {mergeReceipts.length > 0 && (
            <section className="sm-merge-history" aria-label="Merge history">
              <div className="sm-card-header">
                <span className="sm-section-label">Merge history</span>
                <span className="sm-pill sm-pill-xs dim">{mergeReceipts.length}</span>
              </div>
              <ul>
                {mergeReceipts.map((receipt, idx) => {
                  const key = String(receipt.merge_id || idx)
                  const reversed = Boolean(receipt.reversed)
                  const confirming = confirmingMergeId === key
                  const canUnmerge = Boolean(
                    canPromote &&
                      !reversed &&
                      receipt.merged_id &&
                      receipt.merge_id &&
                      typeof onUnmerge === 'function',
                  )
                  const aliasCount = Array.isArray(receipt.added_aliases)
                    ? receipt.added_aliases.length
                    : 0
                  const edgeCount = Array.isArray(receipt.repointed_edges)
                    ? receipt.repointed_edges.length
                    : 0
                  return (
                    <li key={key} className="sm-merge-receipt" data-merge-receipt={receipt.merge_id || 'receipt'}>
                      <div>
                        {reversed
                          ? `Unmerged "${receipt.merged_id}" from "${receipt.survivor_id}"`
                          : `Merged "${receipt.merged_id}" into "${receipt.survivor_id}"`}
                      </div>
                      <div className="sm-dim">
                        {reversed ? 'Reversed' : 'Active'}
                        {receipt.method ? ` · ${receipt.method}` : ''}
                        {receipt.merged_at ? ` · ${receipt.merged_at}` : ''}
                      </div>
                      <div className="sm-dim">
                        Aliases added {aliasCount} · Edges reattached {edgeCount}
                      </div>
                      {canUnmerge && !confirming && (
                        <button
                          type="button"
                          className="sm-btn sm-btn-xs"
                          disabled={actionBusy}
                          onClick={() => setConfirmingMergeId(key)}
                        >
                          Unmerge
                        </button>
                      )}
                      {canUnmerge && confirming && (
                        <div className="sm-pill-group">
                          <button
                            type="button"
                            className="sm-btn primary sm-btn-xs"
                            disabled={actionBusy}
                            onClick={() => {
                              setConfirmingMergeId(null)
                              onUnmerge(receipt)
                            }}
                          >
                            Confirm unmerge
                          </button>
                          <button
                            type="button"
                            className="sm-btn sm-btn-xs"
                            disabled={actionBusy}
                            onClick={() => setConfirmingMergeId(null)}
                          >
                            Cancel
                          </button>
                        </div>
                      )}
                    </li>
                  )
                })}
              </ul>
            </section>
          )}
          {(supersession || isSettledOrSuperseded) && (
            <section
              className={`sm-supersession-panel${focusSupersession ? ' focused' : ''}`}
              aria-label="Update review"
            >
              <div className="sm-card-header">
                <span className="sm-section-label">Update review</span>
                {supBadge && (
                  <span className={`sm-pill ${supBadge.tone}`}>{supBadge.label}</span>
                )}
              </div>

              {supersession && supersession.band !== 'settled' ? (
                <>
                  <p className="sm-dim">
                    Proposed replacement:{' '}
                    <strong>{supersession.new_title || supersession.new_id}</strong>
                  </p>
                  <p className="sm-dim">
                    Corroborated by {Number(supersession.corroboration_count || 0)}{' '}
                    {Number(supersession.corroboration_count || 0) === 1
                      ? 'independent source'
                      : 'independent sources'}
                    .
                  </p>
                  {canPromote && (
                    <div className="sm-pill-group">
                      {typeof onApproveSupersession === 'function' && (
                        <button
                          type="button"
                          className="sm-btn primary sm-btn-xs"
                          disabled={actionBusy}
                          title="Lock in this replacement as active"
                          onClick={() =>
                            onApproveSupersession(
                              supersession.transition_id || entity.id,
                              entity,
                              supersession,
                            )
                          }
                        >
                          Approve &amp; Lock In
                        </button>
                      )}
                      {typeof onRejectSupersession === 'function' && (
                        <button
                          type="button"
                          className="sm-btn sm-btn-xs"
                          disabled={actionBusy}
                          title="Keep the current version active"
                          onClick={() =>
                            onRejectSupersession(
                              supersession.transition_id || entity.id,
                              entity,
                              supersession,
                            )
                          }
                        >
                          Keep previous
                        </button>
                      )}
                    </div>
                  )}
                  {!canPromote && (
                    <p className="sm-dim sm-readonly-note">{READ_ONLY_PROMOTE_NOTE}</p>
                  )}
                </>
              ) : (
                <>
                  <p className="sm-dim">
                    {supersession?.new_title
                      ? `Replaced by ${supersession.new_title}.`
                      : 'This item has been replaced and archived.'}
                  </p>
                  {canRestore && (
                    <div className="sm-pill-group">
                      <button
                        type="button"
                        className="sm-btn sm-btn-xs"
                        disabled={actionBusy}
                        title="Restore this item as active"
                        onClick={() => onRestoreSupersession(entity.id, entity)}
                      >
                        Restore as active
                      </button>
                    </div>
                  )}
                  {!canPromote && (
                    <p className="sm-dim sm-readonly-note">{READ_ONLY_PROMOTE_NOTE}</p>
                  )}
                </>
              )}
            </section>
          )}

          {grounding && (
            <section className="sm-grounding-panel" aria-label="Supporting context">
              <div className="sm-card-header">
                <span className="sm-section-label">Supporting context</span>
              </div>
              {grounding.how_established_summary && (
                <p className="sm-dim">{grounding.how_established_summary}</p>
              )}
              <dl className="sm-grounding-metrics">
                <div>
                  <dt>Independent sources</dt>
                  <dd>{Number(grounding.distinct_sources || 0)}</dd>
                </div>
                <div>
                  <dt>Linked decisions</dt>
                  <dd>{Number(grounding.decision_links || 0)}</dd>
                </div>
                <div>
                  <dt>Linked goals</dt>
                  <dd>{Number(grounding.goal_links || 0)}</dd>
                </div>
                <div>
                  <dt>Freshness</dt>
                  <dd>{grounding.freshness_label || 'Active recently'}</dd>
                </div>
              </dl>
            </section>
          )}

          <section>
            <div className="sm-dim">Sources ({sources.length})</div>
            {sources.length === 0 ? (
              <p className="sm-dim">No linked sources recorded yet.</p>
            ) : (
              <ul>
                {sources.map((src, idx) => {
                  const href = safeExternalUrl(src.url)
                  const tierLabel = plainCredibilityLabel(src.credibility_tier)
                  return (
                    <li key={src.id || idx} className="sm-dim">
                      {href ? (
                        <a className="sm-map-link" href={href} target="_blank" rel="noopener noreferrer">
                          {src.title || href}
                        </a>
                      ) : (
                        <span>{src.title || src.id || 'Source'}</span>
                      )}
                      {tierLabel && ` · ${tierLabel}`}
                    </li>
                  )
                })}
              </ul>
            )}
          </section>

          <section>
            <div className="sm-dim">Revisions ({revisions.length})</div>
            {revisions.length === 0 ? (
              <p className="sm-dim">No revision history recorded.</p>
            ) : (
              <ul>
                {revisions.map((rev, idx) => (
                  <li key={rev.id || idx} className="sm-dim">
                    {rev.content || rev.title || 'Revision'}
                    {rev.valid_from ? ` · from ${rev.valid_from}` : ''}
                    {rev.valid_to ? ` to ${rev.valid_to}` : ''}
                  </li>
                ))}
              </ul>
            )}
          </section>

          {readings.length > 0 && (
            <section>
              <div className="sm-dim">Recent readings ({readings.length})</div>
              <ul>
                {readings.map((rd, idx) => (
                  <li key={rd.reading_id || idx} className="sm-dim">
                    {String(rd.raw_value ?? rd.value ?? '')}{rd.unit ? ` ${rd.unit}` : ''}
                    {rd.started_at ? ` · ${rd.started_at}` : ''}
                  </li>
                ))}
              </ul>
            </section>
          )}

          <section>
            <div className="sm-dim">Confidence transitions</div>
            {confidenceHistory.length > 0 ? (
              <ul>
                {confidenceHistory.map((ev, idx) => (
                  <li key={ev.event_id || idx} className="sm-dim">
                    {describeConfidenceEvent(ev)}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="sm-dim">
                {history.confidence_history_note || 'No confidence change log recorded for this entity.'}
              </p>
            )}
          </section>
        </>
      )}
    </aside>
  )
}
