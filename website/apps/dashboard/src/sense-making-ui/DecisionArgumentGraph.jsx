import { useState } from 'react'
import { SpatialEdges } from './SpatialEdges.jsx'
import { confidenceBadgeForNode, displayPredicateLabel } from './vocabulary.js'

export function DecisionArgumentGraph({
  decisionGraph = null,
  canWrite = true,
  onChooseOption = null,
  onPromoteOption = null,
  onMitigateEdge = null,
  onDeleteOperator = null,
  onOpenConnect = null,
  onOpenHistory = null,
}) {
  const options = Array.isArray(decisionGraph?.options) ? decisionGraph.options : []
  const nodes = Array.isArray(decisionGraph?.nodes) ? decisionGraph.nodes : []
  const edges = Array.isArray(decisionGraph?.edges) ? decisionGraph.edges : []
  const affectedGoals = Array.isArray(decisionGraph?.affected_goals) ? decisionGraph.affected_goals : []
  const decision = decisionGraph?.decision || {}

  const [viewMode, setViewMode] = useState('graph')
  const [selectedOptionId, setSelectedOptionId] = useState(null)

  if (!decisionGraph || !decisionGraph.decision) {
    return (
      <div className="sm-root">
        <p className="sm-dim">Select a decision to view its argument graph.</p>
      </div>
    )
  }

  const activeOptId =
    (selectedOptionId && options.some((o) => (o.option_id || o.id) === selectedOptionId)
      ? selectedOptionId
      : options[0]?.option_id || options[0]?.id) || null
  const activeOption = options.find((o) => (o.option_id || o.id) === activeOptId) || options[0] || null
  const nodesById = new Map(nodes.map((n) => [n.id, n]))
  const selectedIds = new Set(Array.isArray(decision.selected) ? decision.selected : [])

  const optEdges = activeOption
    ? edges.filter((e) => e.to_id === activeOption.id || e.from_id === activeOption.id)
    : []
  const supportEdges = optEdges.filter((e) => e.mechanism === 'IMPL')
  const refuteEdges = optEdges.filter((e) => e.mechanism === 'NAND')

  const positions = {}
  if (activeOption) {
    positions[activeOption.id] = { x: 380, y: 120 }
    supportEdges.forEach((e, idx) => {
      const claimId = e.from_id === activeOption.id ? e.to_id : e.from_id
      positions[claimId] = { x: 110, y: 45 + idx * 70 }
    })
    refuteEdges.forEach((e, idx) => {
      const claimId = e.from_id === activeOption.id ? e.to_id : e.from_id
      positions[claimId] = { x: 650, y: 45 + idx * 70 }
    })
  }

  const primaryGoalId = affectedGoals[0]?.id || null

  function renderArgumentCard(edge, idx) {
    const claimId = edge.from_id === activeOption?.id ? edge.to_id : edge.from_id
    const claim = nodesById.get(claimId) || { id: claimId, title: claimId, ep_state: 'absent', belief_label: 'Unmeasured' }
    const cf = confidenceBadgeForNode(claim)
    const mitigations = Array.isArray(edge.mitigations) ? edge.mitigations : []
    return (
      <article key={edge.id || edge.operator_id || `${claimId}-${idx}`} className="sm-card">
        <div className="sm-card-header">
          <div>
            <span className="sm-dim">{displayPredicateLabel(edge)}</span>
            <h4 className="sm-card-title">{claim.title}</h4>
          </div>
          {typeof onOpenHistory === 'function' && (
            <button type="button" className="sm-chip-btn" onClick={() => onOpenHistory(claim.id)}>
              Sources
            </button>
          )}
        </div>
        <div className="sm-pill-group">
          <span className={`sm-pill ${cf.tone}`}>{cf.label}</span>
          {edge.signal_label && <span className="sm-pill accent">{edge.signal_label}</span>}
        </div>
        {mitigations.map((mit, mIdx) => (
          <div key={mit.id || mIdx} className="sm-card mitigation">
            <div className="sm-pill-group">
              <span className="sm-pill warn">{mit.action_label || 'Mitigates relevance'}</span>
              {mit.magnitude && <span className="sm-dim">{mit.magnitude}</span>}
            </div>
            <div>{mit.content || mit.reason}</div>
          </div>
        ))}
        {canWrite && (
          <div className="sm-hover-dock">
            {typeof onMitigateEdge === 'function' && (
              <button
                type="button"
                className="sm-chip-btn"
                aria-label="Adjust relevance"
                onClick={() => onMitigateEdge(edge)}
              >
                + Relevance note
              </button>
            )}
            {edge.operator_id && typeof onDeleteOperator === 'function' && (
              <button type="button" className="sm-chip-btn" onClick={() => onDeleteOperator(edge.operator_id)}>
                Remove link
              </button>
            )}
          </div>
        )}
      </article>
    )
  }

  return (
    <div className="sm-root">
      {!canWrite && (
        <div className="sm-banner" role="status">
          <span>Read-only view — edits and option selection require a contributor or owner role.</span>
        </div>
      )}

      {decisionGraph.ranking_unavailable && (
        <div className="sm-banner" role="status">
          <span>
            Ranked confidence unavailable: {decisionGraph.ranking_error || 'Options need calibrated evidence before ranking.'}
          </span>
        </div>
      )}

      <div className="sm-toolbar">
        <div>
          <span className="sm-dim">Decision</span>
          <h2 className="sm-card-title">{decision.title}</h2>
        </div>
        <div className="sm-pill-group">
          <button
            type="button"
            className={`sm-chip-btn ${viewMode === 'graph' ? 'active' : ''}`}
            onClick={() => setViewMode('graph')}
          >
            Argument Graph
          </button>
          <button
            type="button"
            className={`sm-chip-btn ${viewMode === 'table' ? 'active' : ''}`}
            onClick={() => setViewMode('table')}
          >
            All Options ({options.length})
          </button>
          {typeof onOpenHistory === 'function' && (
            <button type="button" className="sm-chip-btn" onClick={() => onOpenHistory(decision.id || decision.decision_id)}>
              Sources &amp; History
            </button>
          )}
        </div>
      </div>

      {viewMode === 'table' ? (
        <div className="sm-tier-grid" aria-label="All options comparison">
          {options.map((opt) => {
            const oid = opt.option_id || opt.id
            const cf = confidenceBadgeForNode(opt)
            const chosen = selectedIds.has(oid)
            return (
              <article key={oid} className={`sm-card ${chosen ? 'focal' : ''}`}>
                <div className="sm-card-header">
                  <div>
                    <span className="sm-dim">{opt.rank ? `Rank #${opt.rank}` : 'Option'}</span>
                    <h3 className="sm-card-title">{opt.title}</h3>
                  </div>
                  {chosen && <span className="sm-pill good">Chosen</span>}
                </div>
                <div className="sm-pill-group">
                  <span className={`sm-pill ${cf.tone}`}>{cf.label}</span>
                  {opt.signal_label && <span className="sm-pill accent">{opt.signal_label}</span>}
                </div>
                <div className="sm-pill-group">
                  <button
                    type="button"
                    className="sm-chip-btn"
                    onClick={() => {
                      setSelectedOptionId(oid)
                      setViewMode('graph')
                    }}
                  >
                    Inspect arguments
                  </button>
                  {canWrite && typeof onChooseOption === 'function' && (
                    <button type="button" className="sm-btn primary" onClick={() => onChooseOption(oid)}>
                      Choose
                    </button>
                  )}
                  {canWrite && primaryGoalId && typeof onPromoteOption === 'function' && (
                    <button type="button" className="sm-btn" onClick={() => onPromoteOption(oid, primaryGoalId)}>
                      Create Initiative under Goal →
                    </button>
                  )}
                </div>
              </article>
            )
          })}
        </div>
      ) : (
        <>
          <div className="sm-pill-group" role="tablist" aria-label="Decision options">
            {options.map((opt) => {
              const oid = opt.option_id || opt.id
              const isSelected = activeOption && (activeOption.option_id || activeOption.id) === oid
              return (
                <button
                  key={oid}
                  type="button"
                  role="tab"
                  aria-selected={!!isSelected}
                  className={`sm-chip-btn ${isSelected ? 'active' : ''}`}
                  onClick={() => setSelectedOptionId(oid)}
                >
                  {opt.title} · {opt.belief_label || 'Unmeasured'}
                </button>
              )
            })}
          </div>

          {activeOption && (
            <>
              <div className="sm-arg-columns">
                <section aria-label="Supporting arguments" className="sm-root">
                  <div className="sm-card-header">
                    <span className="sm-dim">Supporting evidence ({supportEdges.length})</span>
                    {canWrite && typeof onOpenConnect === 'function' && (
                      <button
                        type="button"
                        className="sm-chip-btn"
                        onClick={() => onOpenConnect(activeOption, { contextView: 'claims_only', defaultPredicate: 'supports' })}
                      >
                        + Support
                      </button>
                    )}
                  </div>
                  {supportEdges.length === 0 ? (
                    <p className="sm-dim">No supporting claims linked yet.</p>
                  ) : (
                    supportEdges.map(renderArgumentCard)
                  )}
                </section>

                <section className="sm-card focal" aria-label="Focused option">
                  <div className="sm-card-header">
                    <div>
                      <span className="sm-dim">{activeOption.rank ? `Rank #${activeOption.rank}` : 'Option'}</span>
                      <h3 className="sm-card-title">{activeOption.title}</h3>
                    </div>
                    {selectedIds.has(activeOption.id) && <span className="sm-pill good">Chosen</span>}
                  </div>
                  <div className="sm-pill-group">
                    <span className={`sm-pill ${confidenceBadgeForNode(activeOption).tone}`}>
                      {activeOption.belief_label || confidenceBadgeForNode(activeOption).label}
                    </span>
                    {activeOption.signal_label && (
                      <span className="sm-pill accent">{activeOption.signal_label}</span>
                    )}
                  </div>
                  <div className="sm-pill-group">
                    {canWrite && typeof onChooseOption === 'function' && (
                      <button
                        type="button"
                        className="sm-btn primary"
                        onClick={() => onChooseOption(activeOption.option_id || activeOption.id)}
                      >
                        Choose
                      </button>
                    )}
                    {canWrite && primaryGoalId && typeof onPromoteOption === 'function' && (
                      <button
                        type="button"
                        className="sm-btn"
                        onClick={() => onPromoteOption(activeOption.option_id || activeOption.id, primaryGoalId)}
                      >
                        Create Initiative under Goal →
                      </button>
                    )}
                  </div>
                </section>

                <section aria-label="Refuting arguments" className="sm-root">
                  <div className="sm-card-header">
                    <span className="sm-dim">Refuting claims ({refuteEdges.length})</span>
                    {canWrite && typeof onOpenConnect === 'function' && (
                      <button
                        type="button"
                        className="sm-chip-btn"
                        onClick={() => onOpenConnect(activeOption, { contextView: 'claims_only', defaultPredicate: 'refutes' })}
                      >
                        + Refute
                      </button>
                    )}
                  </div>
                  {refuteEdges.length === 0 ? (
                    <p className="sm-dim">No refuting claims linked yet.</p>
                  ) : (
                    refuteEdges.map(renderArgumentCard)
                  )}
                </section>
              </div>

              <SpatialEdges
                edges={optEdges}
                positions={positions}
                canWrite={canWrite}
                onMitigateEdge={onMitigateEdge}
              />
            </>
          )}
        </>
      )}
    </div>
  )
}
