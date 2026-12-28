import {
  clarifyBatchAcceptLabel,
  clarifyConfidenceBadge,
  clarifyEmptyMessage,
  clarifyKindLabel,
  clarifyReadOnlyNote,
  clarifySubtitle,
  sanitizeDisplayText,
} from './vocabulary.js'

const HIGH_CONFIDENCE_THRESHOLD = 0.85

function resolveItemCanWrite(item, fallbackCanWrite) {
  if (typeof item?.capabilities?.can_write === 'boolean') {
    return item.capabilities.can_write
  }
  return Boolean(fallbackCanWrite)
}

function resolveItemCanPromote(item, fallbackCanWrite) {
  if (typeof item?.capabilities?.can_promote === 'boolean') {
    return item.capabilities.can_promote
  }
  return resolveItemCanWrite(item, fallbackCanWrite)
}

function resolveItemCanAccept(item, fallbackCanWrite) {
  if (!resolveItemCanWrite(item, fallbackCanWrite)) return false
  if (item?.kind === 'entity_hold') return false
  if (item?.kind === 'merge_entities' && item?.capabilities?.can_promote === false) {
    return false
  }
  return true
}

export function ClarifyDrawer({
  items = [],
  totalOpen = 0,
  canWrite = false,
  actionBusy = false,
  loading = false,
  notice = '',
  error = '',
  onAcceptItem = null,
  onBatchAccept = null,
  onResolveHoldMerge = null,
  onResolveHoldKeepSeparate = null,
  onSnoozeItem = null,
  onMuteItem = null,
  onDismissItem = null,
  onViewEntity = null,
  onClose = null,
}) {
  const queueItems = Array.isArray(items) ? items : []
  const effectiveTotalOpen = Math.max(Number(totalOpen) || 0, queueItems.length)
  const showOverflowCount = effectiveTotalOpen > queueItems.length && queueItems.length > 0

  const batchEligibleIds = queueItems
    .filter(
      (item) =>
        item?.id &&
        typeof item?.confidence === 'number' &&
        item.confidence >= HIGH_CONFIDENCE_THRESHOLD &&
        resolveItemCanAccept(item, canWrite),
    )
    .map((item) => item.id)

  const anyItemWritable = queueItems.some((item) => resolveItemCanWrite(item, canWrite))

  return (
    <aside className="sm-card sm-clarify-drawer" aria-label="Clarify queue">
      <div className="sm-card-header">
        <div>
          <div className="sm-clarify-title-row">
            <h3 className="sm-card-title">Clarify</h3>
            {showOverflowCount && (
              <span className="sm-pill sm-pill-xs dim">
                Showing top {queueItems.length} of {effectiveTotalOpen}
              </span>
            )}
          </div>
          <p className="sm-dim sm-clarify-subtitle">{clarifySubtitle()}</p>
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

      {batchEligibleIds.length > 0 && typeof onBatchAccept === 'function' && (
        <div className="sm-clarify-batch">
          <button
            type="button"
            className="sm-btn primary sm-btn-xs"
            disabled={actionBusy}
            onClick={() => onBatchAccept(batchEligibleIds)}
          >
            {clarifyBatchAcceptLabel(batchEligibleIds.length)}
          </button>
        </div>
      )}

      {queueItems.length === 0 ? (
        <p className="sm-dim">
          {loading ? 'Loading open questions…' : clarifyEmptyMessage()}
        </p>
      ) : (
        <ul className="sm-clarify-list">
          {queueItems.map((item) => {
            const kindLabel = clarifyKindLabel(item.kind)
            const confBadge = clarifyConfidenceBadge(item.confidence)
            const itemCanWrite = resolveItemCanWrite(item, canWrite)
            const itemCanPromote = resolveItemCanPromote(item, canWrite)
            const itemCanAccept = resolveItemCanAccept(item, canWrite)
            const primaryEntityId =
              Array.isArray(item.entity_ids) && typeof item.entity_ids[0] === 'string' && item.entity_ids[0].trim()
                ? item.entity_ids[0].trim()
                : null
            const summaryText = sanitizeDisplayText(item.summary, kindLabel)
            const holdCandidates =
              item.kind === 'entity_hold' && Array.isArray(item?.payload?.candidates)
                ? item.payload.candidates.filter((c) => c && typeof c.id === 'string' && c.id)
                : []
            const holdHasMergeTarget =
              holdCandidates.length > 0 || Boolean(item?.payload?.candidate_id)

            return (
              <li
                key={item.id}
                className="sm-clarify-item"
                data-clarify-id={item.id}
              >
                <div className="sm-clarify-item-header">
                  <span className="sm-pill sm-pill-xs dim">{kindLabel}</span>
                  <span className={`sm-pill sm-pill-xs ${confBadge.tone}`}>{confBadge.label}</span>
                </div>

                <p className="sm-clarify-summary">{summaryText}</p>

                <div className="sm-pill-group sm-clarify-actions">
                  {item.kind === 'entity_hold' && itemCanWrite && itemCanPromote && holdHasMergeTarget && typeof onResolveHoldMerge === 'function' && (
                    holdCandidates.length > 1 ? (
                      holdCandidates.map((cand) => (
                        <button
                          key={cand.id}
                          type="button"
                          className="sm-btn primary sm-btn-xs"
                          disabled={actionBusy}
                          onClick={() => onResolveHoldMerge(item, cand.id)}
                        >
                          {`Merge into ${cand.name || cand.id}`}
                        </button>
                      ))
                    ) : (
                      <button
                        type="button"
                        className="sm-btn primary sm-btn-xs"
                        disabled={actionBusy}
                        onClick={() => onResolveHoldMerge(item)}
                      >
                        Merge
                      </button>
                    )
                  )}
                  {item.kind === 'entity_hold' && itemCanWrite && itemCanPromote && typeof onResolveHoldKeepSeparate === 'function' && (
                    <button
                      type="button"
                      className="sm-btn sm-btn-xs"
                      disabled={actionBusy}
                      onClick={() => onResolveHoldKeepSeparate(item)}
                    >
                      Keep Separate
                    </button>
                  )}
                  {itemCanAccept && typeof onAcceptItem === 'function' && (
                    <button
                      type="button"
                      className="sm-btn primary sm-btn-xs"
                      disabled={actionBusy}
                      onClick={() => onAcceptItem(item)}
                    >
                      Accept
                    </button>
                  )}
                  {itemCanWrite && typeof onSnoozeItem === 'function' && (
                    <button
                      type="button"
                      className="sm-btn sm-btn-xs"
                      disabled={actionBusy}
                      onClick={() => onSnoozeItem(item)}
                    >
                      Snooze 14d
                    </button>
                  )}
                  {itemCanWrite && typeof onMuteItem === 'function' && (
                    <button
                      type="button"
                      className="sm-btn sm-btn-xs"
                      disabled={actionBusy}
                      onClick={() => onMuteItem(item)}
                    >
                      Mute similar
                    </button>
                  )}
                  {itemCanWrite && typeof onDismissItem === 'function' && (
                    <button
                      type="button"
                      className="sm-btn sm-btn-xs"
                      disabled={actionBusy}
                      onClick={() => onDismissItem(item)}
                    >
                      Dismiss
                    </button>
                  )}
                  {primaryEntityId && typeof onViewEntity === 'function' && (
                    <button
                      type="button"
                      className="sm-chip-btn sm-btn-xs"
                      disabled={actionBusy}
                      onClick={() => onViewEntity(primaryEntityId)}
                    >
                      View item
                    </button>
                  )}
                </div>
              </li>
            )
          })}
        </ul>
      )}

      {queueItems.length > 0 && !anyItemWritable && (
        <p className="sm-dim sm-readonly-note">{clarifyReadOnlyNote()}</p>
      )}
    </aside>
  )
}
