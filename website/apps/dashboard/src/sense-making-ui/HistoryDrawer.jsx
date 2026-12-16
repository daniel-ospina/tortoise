import { safeExternalUrl } from './vocabulary.js'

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
  onClose = null,
}) {
  if (!history && !loading && !error) return null

  const entity = history?.entity || {}
  const sources = Array.isArray(history?.sources) ? history.sources : []
  const revisions = Array.isArray(history?.revisions) ? history.revisions : []
  const readings = Array.isArray(history?.readings) ? history.readings : []
  const confidenceHistory = Array.isArray(history?.confidence_history) ? history.confidence_history : []

  return (
    <aside className="sm-card" aria-label="Sources and History">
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

      {loading && <p className="sm-dim">Loading provenance and history…</p>}
      {error && <div className="sm-banner error" role="alert">{error}</div>}

      {history && (
        <>
          <section>
            <div className="sm-dim">Sources ({sources.length})</div>
            {sources.length === 0 ? (
              <p className="sm-dim">No linked sources recorded yet.</p>
            ) : (
              <ul>
                {sources.map((src, idx) => {
                  const href = safeExternalUrl(src.url)
                  return (
                    <li key={src.id || idx} className="sm-dim">
                      {href ? (
                        <a className="sm-map-link" href={href} target="_blank" rel="noopener noreferrer">
                          {src.title || href}
                        </a>
                      ) : (
                        <span>{src.title || src.id || 'Source'}</span>
                      )}
                      {src.credibility_tier && ` · ${src.credibility_tier}`}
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
