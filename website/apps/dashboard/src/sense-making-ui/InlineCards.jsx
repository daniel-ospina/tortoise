import {
  confidenceBadgeForNode,
  measurementBadgeForNode,
  safeExternalUrl,
  statusBadgeForNode,
} from './vocabulary.js'

function FullMapLink({ workspaceUrl }) {
  const safeHref = safeExternalUrl(workspaceUrl)
  if (!safeHref) return null
  return (
    <a className="sm-map-link" href={safeHref} target="_blank" rel="noopener noreferrer">
      Open full map ↗
    </a>
  )
}

export function DecisionRankingCard({ payload = null, workspaceUrl = undefined }) {
  const decision = payload?.decision || {}
  const options = Array.isArray(payload?.options) ? payload.options : []
  const resolvedUrl = workspaceUrl !== undefined ? workspaceUrl : (payload?.workspaceUrl ?? payload?.workspace_url ?? null)

  return (
    <article className="sm-inline-card" aria-label="Decision ranking summary">
      <div className="sm-card-header">
        <div>
          <span className="sm-dim">Decision</span>
          <h3 className="sm-card-title">{decision.title || 'Decision options'}</h3>
        </div>
        <FullMapLink workspaceUrl={resolvedUrl} />
      </div>

      {payload?.ranking_unavailable && (
        <div className="sm-banner" role="status">
          <span>{payload.ranking_error || 'Live option confidence requires calibrated evidence.'}</span>
        </div>
      )}

      {options.length === 0 ? (
        <p className="sm-dim">No options recorded yet.</p>
      ) : (
        <div className="sm-root">
          {options.slice(0, 4).map((opt) => {
            const cf = confidenceBadgeForNode(opt)
            return (
              <div key={opt.option_id || opt.id} className="sm-card">
                <div className="sm-card-header">
                  <strong>{opt.rank ? `#${opt.rank} ` : ''}{opt.title}</strong>
                  <span className={`sm-pill ${cf.tone}`}>{opt.belief_label || cf.label}</span>
                </div>
                {opt.signal_label && <div className="sm-dim">{opt.signal_label}</div>}
              </div>
            )
          })}
        </div>
      )}
    </article>
  )
}

export function GoalCascadeCard({ payload = null, workspaceUrl = undefined }) {
  const root = payload?.root || {}
  const children = Array.isArray(payload?.nodes) ? payload.nodes : []
  const indicators = Array.isArray(payload?.indicators) ? payload.indicators : []
  const resolvedUrl = workspaceUrl !== undefined ? workspaceUrl : (payload?.workspaceUrl ?? payload?.workspace_url ?? null)

  const st = statusBadgeForNode(root)
  const ms = measurementBadgeForNode({ ...root, measurement_status: payload?.measurement_status || root.measurement_status })
  const cf = confidenceBadgeForNode(root)

  return (
    <article className="sm-inline-card" aria-label="Goal cascade summary">
      <div className="sm-card-header">
        <div>
          <span className="sm-dim">{root.kind_label || 'Goal'}</span>
          <h3 className="sm-card-title">{root.title || 'Goal'}</h3>
        </div>
        <FullMapLink workspaceUrl={resolvedUrl} />
      </div>

      <div className="sm-pill-group">
        <span className={`sm-pill ${st.tone}`}>Status: {st.label}</span>
        <span className={`sm-pill ${ms.tone}`}>Measurement: {ms.label}</span>
        <span className={`sm-pill ${cf.tone}`}>Confidence: {cf.label}</span>
      </div>

      {indicators.length > 0 && (
        <div className="sm-dim">
          Indicators: {indicators.slice(0, 3).map((i) => i.title).join(', ')}
        </div>
      )}

      {children.length > 0 && (
        <div className="sm-pill-group">
          {children.slice(0, 4).map((c) => (
            <span key={c.id} className="sm-pill">{c.title}</span>
          ))}
        </div>
      )}
    </article>
  )
}

export function EntitySummaryCard({ payload = null, workspaceUrl = undefined }) {
  const entity = payload?.entity || payload || {}
  const resolvedUrl = workspaceUrl !== undefined ? workspaceUrl : (payload?.workspaceUrl ?? payload?.workspace_url ?? null)
  const cf = confidenceBadgeForNode(entity)
  const st = statusBadgeForNode(entity)

  return (
    <article className="sm-inline-card" aria-label="Entity summary">
      <div className="sm-card-header">
        <div>
          <span className="sm-dim">{entity.kind_label || 'Knowledge item'}</span>
          <h3 className="sm-card-title">{entity.title || entity.content || entity.name || 'Item'}</h3>
        </div>
        <FullMapLink workspaceUrl={resolvedUrl} />
      </div>
      <div className="sm-pill-group">
        <span className={`sm-pill ${st.tone}`}>Status: {st.label}</span>
        <span className={`sm-pill ${cf.tone}`}>Confidence: {cf.label}</span>
      </div>
    </article>
  )
}
