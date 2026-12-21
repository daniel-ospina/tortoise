import { useEffect, useMemo, useState } from 'react'
import { SpatialCanvas } from './SpatialCanvas.jsx'
import { isEpistemicEdge, isMitigableEdge } from './SpatialEdges.jsx'
import {
  computeLineage,
  layoutDecisionGraph,
} from './layoutEngine.js'
import {
  confidenceBadgeForNode,
  displayPredicateLabel,
  safeExternalUrl,
  sanitizeDisplayText,
} from './vocabulary.js'

function claimToneClass(mechanism) {
  if (mechanism === 'NAND') return 'sm-tone-bad'
  if (mechanism === 'coherence') return 'sm-tone-warn'
  return 'sm-tone-good'
}

function kindKickerText(kindLabel) {
  const raw = String(kindLabel || '').trim()
  if (!raw) return 'Criterion'
  const lower = raw.toLowerCase()
  if (lower.includes('requirement')) return 'Requirement'
  if (lower.includes('standard')) return 'Standard'
  if (lower.includes('rule')) return 'Rule'
  if (lower.includes('budget')) return 'Budget'
  if (lower.includes('customer problem') || lower.includes('customerproblem')) return 'Customer problem'
  if (lower.includes('constraint')) return 'Constraint'
  if (lower.includes('goal')) return 'Goal criterion'
  return raw
}

function nodeKickerText(node) {
  const role = node?.role || 'claim'
  if (role === 'decision') return 'Decision'
  if (role === 'option') return 'Option'
  if (role === 'goal') return 'Goal criterion'
  if (role === 'criterion') return kindKickerText(node?.kind_label)
  const layer = String(node?.layer || '').trim().toLowerCase()
  if (layer === 'object' || layer === 'subject') {
    return sanitizeDisplayText(node?.kind_label, 'Linked item')
  }
  if (node?.mechanism === 'NAND') return 'Counter-claim'
  if (node?.mechanism === 'coherence') return 'Necessary condition'
  return 'Supporting claim'
}

function entityDeepLink(id) {
  return `#/map/entity/${encodeURIComponent(String(id || ''))}`
}

function optionBarColor(opt) {
  if (opt?.ep_state === 'absent') return '#64748b'
  const c = Number(opt?.confidence ?? opt?.belief)
  if (!Number.isFinite(c)) return '#06b6d4'
  if (c >= 0.68) return '#4ade80'
  if (c >= 0.45) return '#fbbf24'
  return '#f87171'
}

function optionBarWidth(opt) {
  if (opt?.ep_state === 'absent') return 0
  const c = Number(opt?.confidence ?? opt?.belief)
  if (!Number.isFinite(c)) return 0
  return Math.max(6, Math.min(100, Math.round(c * 100)))
}

export function DecisionArgumentGraph({
  decisionGraph = null,
  canWrite = true,
  externalInspector = null,
  pickMode = null,
  onChooseOption = null,
  onPromoteOption = null,
  onMitigateEdge = null,
  onDeleteOperator = null,
  onOpenConnect = null,
  onOpenHistory = null,
  onOpenEntity = null,
}) {
  const options = Array.isArray(decisionGraph?.options) ? decisionGraph.options : []
  const nodes = Array.isArray(decisionGraph?.nodes) ? decisionGraph.nodes : []
  const edges = Array.isArray(decisionGraph?.edges) ? decisionGraph.edges : []
  const affectedGoals = Array.isArray(decisionGraph?.affected_goals) ? decisionGraph.affected_goals : []
  const decision = decisionGraph?.decision || null
  const graphSourcesByEntity = useMemo(() => {
    const byEntity = new Map()
    const list = Array.isArray(decisionGraph?.sources) ? decisionGraph.sources : []
    for (const src of list) {
      if (!src) continue
      for (const fid of Array.isArray(src.for_entity_ids) ? src.for_entity_ids : []) {
        if (!byEntity.has(fid)) byEntity.set(fid, [])
        byEntity.get(fid).push(src)
      }
    }
    return byEntity
  }, [decisionGraph?.sources])

  const [viewMode, setViewMode] = useState('graph') // 'graph' | 'compare'
  const [selectedOptionId, setSelectedOptionId] = useState(null)
  const [hoveredNodeId, setHoveredNodeId] = useState(null)
  const [inspectorTarget, setInspectorTarget] = useState(null) // { type: 'node', id } | { type: 'edge', edge }

  const decisionKey = decision?.id || decision?.decision_id || ''
  useEffect(() => {
    setInspectorTarget(null)
  }, [decisionKey])

  const activeOptId =
    (selectedOptionId && options.some((o) => (o.option_id || o.id) === selectedOptionId)
      ? selectedOptionId
      : options[0]?.option_id || options[0]?.id) || null
  const activeOption = options.find((o) => (o.option_id || o.id) === activeOptId) || options[0] || null

  const layout = useMemo(
    () =>
      layoutDecisionGraph({
        decision,
        options,
        activeOption,
        nodes,
        edges,
        mode: viewMode,
      }),
    [decision, options, activeOption, nodes, edges, viewMode],
  )

  const focusLineage = useMemo(() => {
    if (pickMode?.active) return null
    if (hoveredNodeId) return computeLineage(hoveredNodeId, layout.edges)
    if (inspectorTarget?.type === 'node') return computeLineage(inspectorTarget.id, layout.edges)
    if (inspectorTarget?.type === 'edge' && inspectorTarget.edge) {
      const e = inspectorTarget.edge
      return {
        nodeIds: new Set([e.from_id, e.to_id]),
        edgeIds: new Set([e.id || e._key]),
      }
    }
    return null
  }, [pickMode?.active, hoveredNodeId, inspectorTarget, layout.edges])

  if (!decisionGraph || !decision) {
    return (
      <div className="sm-root">
        <p className="sm-dim">Select a decision to view its argument graph.</p>
      </div>
    )
  }

  const decId = decision.id || decision.decision_id
  const selectedIds = new Set(Array.isArray(decision.selected) ? decision.selected : [])
  const primaryGoalId = affectedGoals[0]?.id || null
  const nodesById = new Map(nodes.map((n) => [n.id, n]))
  const optionsById = new Map(options.map((o) => [o.option_id || o.id, o]))

  function resolveNodeById(id) {
    if (!id) return null
    if (id === decId) return { ...decision, id: decId, role: 'decision' }
    if (optionsById.has(id)) return { ...optionsById.get(id), role: 'option' }
    if (nodesById.has(id)) return { ...nodesById.get(id), role: nodesById.get(id).role || 'claim' }
    return null
  }

  function sourcesForNode(node) {
    const own = Array.isArray(node?.sources) ? node.sources.filter(Boolean) : []
    if (own.length > 0) return own
    return graphSourcesByEntity.get(node?.id) || []
  }

  function renderSourceCitation(node) {
    const sources = sourcesForNode(node)
    if (sources.length === 0) {
      return <span className="sm-dim">No source cited</span>
    }
    const first = sources[0]
    const href = safeExternalUrl(first.url)
    const title = first.title || first.url || first.id || 'Source'
    return (
      <span className="sm-dim sm-source-cite">
        {href ? (
          <a
            className="sm-map-link"
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            onClick={(ev) => ev.stopPropagation()}
          >
            {title}
          </a>
        ) : (
          title
        )}
        {sources.length > 1 ? ` +${sources.length - 1} more` : ''}
      </span>
    )
  }

  function handleNodeClick(node) {
    if (pickMode?.active) {
      if (pickMode.disabledIds?.has(node.id)) return
      pickMode.onPick?.(node)
      return
    }
    if (viewMode === 'compare' && node.role === 'option') {
      setSelectedOptionId(node.option_id || node.id)
      setViewMode('graph')
      setInspectorTarget(null)
      return
    }
    setInspectorTarget((prev) =>
      prev?.type === 'node' && prev.id === node.id ? null : { type: 'node', id: node.id },
    )
  }

  function handleEdgeSelect(edge) {
    if (pickMode?.active) return
    if (viewMode === 'compare' && edge.from_id && optionsById.has(edge.from_id)) {
      setSelectedOptionId(edge.from_id)
      setViewMode('graph')
      setInspectorTarget(null)
      return
    }
    setInspectorTarget((prev) =>
      prev?.type === 'edge' && prev.edge?.id === edge.id ? null : { type: 'edge', edge },
    )
  }

  const inspectedNode =
    inspectorTarget?.type === 'node' ? resolveNodeById(inspectorTarget.id) : null
  const inspectedEdge = inspectorTarget?.type === 'edge' ? inspectorTarget.edge : null
  const inspectorOpen = Boolean(externalInspector || inspectedNode || inspectedEdge)
  const hasFocusDimming = Boolean(focusLineage && focusLineage.nodeIds.size > 0)

  function renderDock(targetEntity) {
    if (!canWrite || typeof onOpenConnect !== 'function') return null
    return (
      <div className="sm-node-dock">
        <button
          type="button"
          className="sm-dock-btn sm-dock-rest"
          aria-label={`Add claim for ${targetEntity.title}`}
          title="Hover or click to support or refute"
          onClick={(ev) => {
            ev.stopPropagation()
            onOpenConnect(targetEntity, { contextView: 'claims_only', defaultPredicate: 'supports' })
          }}
        >
          +
        </button>
        <button
          type="button"
          className="sm-dock-btn sm-dock-pro sm-dock-expand"
          onClick={(ev) => {
            ev.stopPropagation()
            onOpenConnect(targetEntity, { contextView: 'claims_only', defaultPredicate: 'supports' })
          }}
        >
          ↑ Support
        </button>
        <button
          type="button"
          className="sm-dock-btn sm-dock-con sm-dock-expand"
          onClick={(ev) => {
            ev.stopPropagation()
            onOpenConnect(targetEntity, { contextView: 'claims_only', defaultPredicate: 'refutes' })
          }}
        >
          ⊘ Refute
        </button>
      </div>
    )
  }

  function renderSpatialNode(node) {
    const isDimmed = hasFocusDimming && !focusLineage.nodeIds.has(node.id)
    const isSelected = !pickMode?.active && inspectorTarget?.type === 'node' && inspectorTarget.id === node.id
    const pickDisabled = Boolean(pickMode?.active && pickMode.disabledIds?.has(node.id))
    const pickEligible = Boolean(pickMode?.active && !pickDisabled)

    if (node.role === 'decision') {
      return (
        <section
          key={node.id}
          className={[
            'sm-node focal sm-tone-accent',
            isSelected ? 'selected' : '',
            isDimmed ? 'sm-dimmed' : '',
            pickDisabled ? 'sm-pick-off' : '',
            pickEligible ? 'sm-pick-target' : '',
          ]
            .filter(Boolean)
            .join(' ')}
          style={{ left: `${node.x}px`, top: `${node.y}px`, width: `${node.w}px`, minHeight: `${node.h}px` }}
          aria-label="Decision overview node"
          onMouseEnter={() => !pickMode?.active && setHoveredNodeId(decId)}
          onMouseLeave={() => setHoveredNodeId((cur) => (cur === decId ? null : cur))}
          onClick={(ev) => {
            ev.stopPropagation()
            handleNodeClick(node)
          }}
        >
          <div className="sm-node-top">
            <span className="sm-kicker">
              Decision · {decision.is_concluded ? 'Chosen' : 'Open'}
            </span>
            {affectedGoals[0] && (
              <span
                className="sm-pill accent sm-pill-truncate"
                title={affectedGoals[0].title}
              >
                {affectedGoals[0].title}
              </span>
            )}
          </div>
          <h3 className="sm-node-title">{node.title}</h3>
          {node.description && <p className="sm-node-desc">{node.description}</p>}
          <div className="sm-node-foot">
            <span className="sm-dim">
              {options.length > 0
                ? `${options.length} option${options.length === 1 ? '' : 's'} evaluated`
                : (nodes.length > 0
                  ? `${nodes.length} linked item${nodes.length === 1 ? '' : 's'}`
                  : 'Recorded decision · no options linked')}
            </span>
          </div>
          {viewMode === 'graph' && renderDock({ ...node, id: decId })}
        </section>
      )
    }

    if (node.role === 'option') {
      const oid = node.option_id || node.id
      const chosen = selectedIds.has(oid)
      const cf = confidenceBadgeForNode(node)
      const barPct = optionBarWidth(node)
      const barCol = optionBarColor(node)
      const isFocusedCard = viewMode === 'graph' && activeOption && (activeOption.option_id || activeOption.id) === oid
      const tone = chosen || node.rank === 1 ? 'sm-tone-good' : node.rank === 2 ? 'sm-tone-warn' : 'sm-tone-dim'

      return (
        <section
          key={oid}
          aria-label={isFocusedCard ? 'Focused option' : node.title}
          className={[
            'sm-node',
            isFocusedCard ? 'focal' : '',
            tone,
            node.ep_state === 'absent' ? 'sm-node-unmeasured' : '',
            isSelected ? 'selected' : '',
            isDimmed ? 'sm-dimmed' : '',
            pickDisabled ? 'sm-pick-off' : '',
            pickEligible ? 'sm-pick-target' : '',
          ]
            .filter(Boolean)
            .join(' ')}
          style={{ left: `${node.x}px`, top: `${node.y}px`, width: `${node.w}px`, minHeight: `${node.h}px` }}
          onMouseEnter={() => !pickMode?.active && setHoveredNodeId(oid)}
          onMouseLeave={() => setHoveredNodeId((cur) => (cur === oid ? null : cur))}
          onClick={(ev) => {
            ev.stopPropagation()
            handleNodeClick({ ...node, id: oid })
          }}
        >
          <div className="sm-node-top">
            <span className="sm-kicker">{node.rank ? `Rank #${node.rank} · Option` : 'Option'}</span>
            {chosen && <span className="sm-pill good">Chosen</span>}
          </div>

          <h3 className="sm-node-title">{node.title}</h3>

          <div className="sm-score-row">
            <div className="sm-bar-track">
              <div className="sm-bar-fill" style={{ width: `${barPct}%`, background: barCol }} />
            </div>
            <span className={`sm-pill ${cf.tone}`}>{node.belief_label || cf.label}</span>
          </div>

          {node.signal_label && <div className="sm-dim">{node.signal_label}</div>}

          <div className="sm-node-foot">
            {viewMode === 'compare' && (
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                onClick={(ev) => {
                  ev.stopPropagation()
                  setSelectedOptionId(oid)
                  setViewMode('graph')
                }}
              >
                Inspect arguments
              </button>
            )}
            {canWrite && typeof onChooseOption === 'function' && (
              <button
                type="button"
                className={`sm-btn ${chosen ? 'ok' : 'primary'} sm-btn-xs`}
                onClick={(ev) => {
                  ev.stopPropagation()
                  onChooseOption(oid)
                }}
              >
                Choose
              </button>
            )}
            {canWrite && primaryGoalId && typeof onPromoteOption === 'function' && (
              <button
                type="button"
                className="sm-btn sm-btn-xs"
                onClick={(ev) => {
                  ev.stopPropagation()
                  onPromoteOption(oid, primaryGoalId)
                }}
              >
                Create Initiative under Goal →
              </button>
            )}
          </div>

          {viewMode === 'graph' && renderDock({ ...node, id: oid })}
        </section>
      )
    }

    // Claim / criterion / Goal / business-entity node (role-aware)
    const nodeRole = node.role || 'claim'
    const cf = confidenceBadgeForNode(node)
    const isStructuralNode = nodeRole === 'goal' || nodeRole === 'criterion'
    return (
      <article
        key={node.id}
        aria-label={node.title}
        className={[
          'sm-node',
          isStructuralNode ? 'sm-tone-dim' : claimToneClass(node.mechanism),
          node.ep_state === 'absent' ? 'sm-node-unmeasured' : '',
          node.is_draft ? 'sm-node-draft' : '',
          isSelected ? 'selected' : '',
          isDimmed ? 'sm-dimmed' : '',
          pickDisabled ? 'sm-pick-off' : '',
          pickEligible ? 'sm-pick-target' : '',
        ]
          .filter(Boolean)
          .join(' ')}
        style={{ left: `${node.x}px`, top: `${node.y}px`, width: `${node.w}px`, minHeight: `${node.h}px` }}
        onMouseEnter={() => !pickMode?.active && setHoveredNodeId(node.id)}
        onMouseLeave={() => setHoveredNodeId((cur) => (cur === node.id ? null : cur))}
        onClick={(ev) => {
          ev.stopPropagation()
          handleNodeClick(node)
        }}
      >
        <div className="sm-node-top">
          <span className="sm-kicker">{nodeKickerText(node)}</span>
          <span className={`sm-pill ${cf.tone}`}>{cf.label}</span>
        </div>
        <h4 className="sm-node-title" style={{ fontSize: 12.2, fontWeight: 550 }}>{node.title}</h4>
        {isStructuralNode && (
          <div className="sm-pill-group" style={{ marginTop: 4 }}>
            <a
              className="sm-chip-btn sm-btn-xs"
              href={entityDeepLink(node.id)}
              onClick={(ev) => {
                ev.stopPropagation()
                if (typeof onOpenEntity === 'function') {
                  ev.preventDefault()
                  onOpenEntity(node.id)
                }
              }}
            >
              Open {nodeRole === 'goal' ? 'goal' : 'entity'} →
            </a>
          </div>
        )}
        <div className="sm-node-foot">
          {renderSourceCitation(node)}
          {typeof onOpenHistory === 'function' && (
            <button
              type="button"
              className="sm-chip-btn sm-btn-xs"
              onClick={(ev) => {
                ev.stopPropagation()
                onOpenHistory(node.id)
              }}
            >
              Sources
            </button>
          )}
        </div>
        {renderDock(node)}
      </article>
    )
  }

  function renderMitigationNode(m) {
    const mit = m.mit
    const parentEdgeId = m.edge?.id || m.edge?._key
    const dimmed = hasFocusDimming && (!parentEdgeId || !focusLineage.edgeIds.has(parentEdgeId))
    return (
      <div
        key={m.id}
        className={`sm-node sm-node-mitigation ${dimmed ? 'sm-dimmed' : ''}`}
        style={{ left: `${m.x}px`, top: `${m.y}px`, width: `${m.w}px`, minHeight: `${m.h}px` }}
        role="button"
        tabIndex={0}
        onClick={(ev) => {
          ev.stopPropagation()
          if (m.edge) handleEdgeSelect(m.edge)
        }}
        onKeyDown={(ev) => {
          if (ev.key === 'Enter' || ev.key === ' ') {
            ev.preventDefault()
            if (m.edge) handleEdgeSelect(m.edge)
          }
        }}
      >
        <div className="sm-node-top">
          <span className="sm-kicker" style={{ color: 'var(--sm-amber)' }}>
            ⚡ {mit.action_label || 'Lowers relevance'}
          </span>
          {mit.magnitude && <span className="sm-pill warn">{mit.magnitude}</span>}
        </div>
        <div style={{ fontSize: 12, lineHeight: 1.32, color: '#f8fafc', fontWeight: 500 }}>
          {mit.content || mit.reason}
        </div>
        <div className="sm-node-foot">
          <span className="sm-dim">Points to line pill</span>
        </div>
      </div>
    )
  }

  function renderNodeInspector(node) {
    const cf = confidenceBadgeForNode(node)
    const connectedEdges = layout.edges.filter(
      (e) => e.from_id === node.id || e.to_id === node.id,
    )
    const oid = node.option_id || node.id
    const isChosen = node.role === 'option' && selectedIds.has(oid)

    return (
      <div className="sm-root" aria-label="Selected argument node details">
        <div className="sm-card-header">
          <div>
            <span className="sm-kicker">
              {node.role === 'decision'
                ? 'Decision'
                : node.role === 'option'
                  ? (isChosen ? 'Chosen Option' : 'Option')
                  : nodeKickerText(node)}
            </span>
            <h3 className="sm-card-title">{node.title}</h3>
          </div>
          <button
            type="button"
            className="sm-chip-btn sm-btn-xs"
            aria-label="Close inspector"
            onClick={() => setInspectorTarget(null)}
          >
            Close
          </button>
        </div>

        <div className="sm-pill-group">
          <span className={`sm-pill ${cf.tone}`}>{node.belief_label || cf.label}</span>
          {node.signal_label && <span className="sm-pill accent">{node.signal_label}</span>}
        </div>

        {node.description && <p className="sm-dim">{node.description}</p>}

        <div className="sm-pill-group">
          {(node.role === 'goal' || node.role === 'criterion') && (
            <a
              className="sm-chip-btn"
              href={entityDeepLink(node.id)}
              onClick={(ev) => {
                if (typeof onOpenEntity === 'function') {
                  ev.preventDefault()
                  onOpenEntity(node.id)
                }
              }}
            >
              Open {node.role === 'goal' ? 'goal' : 'entity'} →
            </a>
          )}
          {typeof onOpenHistory === 'function' && (
            <button type="button" className="sm-chip-btn" onClick={() => onOpenHistory(oid)}>
              Sources &amp; History
            </button>
          )}
          {canWrite && typeof onOpenConnect === 'function' && (
            <>
              <button
                type="button"
                className="sm-btn ok"
                onClick={() => onOpenConnect({ ...node, id: oid }, { contextView: 'claims_only', defaultPredicate: 'supports' })}
              >
                + Support
              </button>
              <button
                type="button"
                className="sm-btn danger"
                onClick={() => onOpenConnect({ ...node, id: oid }, { contextView: 'claims_only', defaultPredicate: 'refutes' })}
              >
                + Refute
              </button>
            </>
          )}
          {canWrite && node.role === 'option' && typeof onChooseOption === 'function' && (
            <button type="button" className="sm-btn primary" onClick={() => onChooseOption(oid)}>
              Choose
            </button>
          )}
        </div>

        {Array.isArray(node.sources) && node.sources.length > 0 && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Sources ({node.sources.length})</span>
            {node.sources.map((src, sIdx) => {
              const href = safeExternalUrl(src.url)
              return (
                <div key={src.id || sIdx} className="sm-dim">
                  {href ? (
                    <a className="sm-map-link" href={href} target="_blank" rel="noopener noreferrer">
                      {src.title || href}
                    </a>
                  ) : (
                    <span>{src.title || src.id}</span>
                  )}
                </div>
              )
            })}
          </div>
        )}

        {connectedEdges.length > 0 && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Argument links ({connectedEdges.length})</span>
            {connectedEdges.map((edge, idx) => {
              const otherId = edge.from_id === oid ? edge.to_id : edge.from_id
              const other = resolveNodeById(otherId)
              return (
                <button
                  key={edge.id || idx}
                  type="button"
                  className={`sm-arg-box ${edge.mechanism === 'NAND' ? 'bad' : edge.mitigations?.length ? 'warn' : 'ok'}`}
                  style={{ textAlign: 'left', cursor: 'pointer' }}
                  onClick={() => setInspectorTarget({ type: 'edge', edge })}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 6 }}>
                    <strong style={{ color: '#f8fafc' }}>{other?.title || otherId}</strong>
                    <span className="sm-pill">{displayPredicateLabel(edge)}</span>
                  </div>
                  {edge.signal_label && <span className="sm-dim">{edge.signal_label}</span>}
                </button>
              )
            })}
          </div>
        )}
      </div>
    )
  }

  function renderEdgeInspector(edge) {
    const fromNode = resolveNodeById(edge.from_id)
    const toNode = resolveNodeById(edge.to_id)
    const label = displayPredicateLabel(edge)
    const isStructural = edge.edge_class === 'structural'
    const mitigations = Array.isArray(edge.mitigations) ? edge.mitigations : []
    const canAdjust = canWrite && isEpistemicEdge(edge) && isMitigableEdge(edge) && typeof onMitigateEdge === 'function'

    return (
      <div className="sm-root" aria-label="Selected argument edge details">
        <div className="sm-card-header">
          <div>
            <span className="sm-kicker">{isStructural ? 'Structural criterion link' : label}</span>
            <h3 className="sm-card-title">
              {fromNode?.title || edge.from_id} → {toNode?.title || edge.to_id}
            </h3>
          </div>
          <button
            type="button"
            className="sm-chip-btn sm-btn-xs"
            aria-label="Close inspector"
            onClick={() => setInspectorTarget(null)}
          >
            Close
          </button>
        </div>

        <div className="sm-pill-group">
          <span className={`sm-pill ${isStructural ? '' : edge.mechanism === 'NAND' ? 'bad' : 'good'}`}>{label}</span>
          {edge.signal_label && <span className="sm-pill accent">{edge.signal_label}</span>}
        </div>

        {isStructural && (fromNode || toNode) && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Criterion &amp; entity links</span>
            <div className="sm-pill-group">
              {fromNode && (
                <a className="sm-chip-btn" href={entityDeepLink(fromNode.id)}>
                  {fromNode.title || fromNode.id} →
                </a>
              )}
              {toNode && (
                <a className="sm-chip-btn" href={entityDeepLink(toNode.id)}>
                  {toNode.title || toNode.id} →
                </a>
              )}
            </div>
          </div>
        )}

        <div className="sm-inspector-section">
          <span className="sm-kicker">Relevance modifiers ({mitigations.length})</span>
          {mitigations.length === 0 ? (
            <p className="sm-dim">No relevance modifiers added yet — add one to lower or raise this claim&apos;s relevance.</p>
          ) : (
            mitigations.map((mit, mIdx) => (
              <div key={mit.id || mIdx} className="sm-arg-box warn">
                <div className="sm-pill-group">
                  <span className="sm-pill warn">{mit.action_label || 'Lowers relevance'}</span>
                  {mit.magnitude && <span className="sm-dim">{mit.magnitude}</span>}
                </div>
                <div>{mit.content || mit.reason}</div>
              </div>
            ))
          )}
        </div>

        {canWrite && (
          <div className="sm-pill-group">
            {canAdjust && (
              <button
                type="button"
                className="sm-btn primary"
                aria-label="Adjust relevance"
                onClick={() => onMitigateEdge(edge)}
              >
                + Adjust relevance
              </button>
            )}
            {edge.operator_id && typeof onDeleteOperator === 'function' && (
              <button
                type="button"
                className="sm-btn danger"
                onClick={() => onDeleteOperator(edge.operator_id)}
              >
                Remove link
              </button>
            )}
          </div>
        )}
      </div>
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
          <span className="sm-kicker">Decision</span>
          <h2 className="sm-card-title">{decision.title}</h2>
        </div>
        <div className="sm-pill-group">
          <div className="sm-seg" role="group" aria-label="Decision view mode">
            <button
              type="button"
              className={`sm-seg-btn ${viewMode === 'graph' ? 'active' : ''}`}
              onClick={() => setViewMode('graph')}
            >
              Argument Graph
            </button>
            <button
              type="button"
              className={`sm-seg-btn ${viewMode === 'compare' ? 'active' : ''}`}
              onClick={() => setViewMode('compare')}
            >
              All Options ({options.length})
            </button>
          </div>
          {typeof onOpenHistory === 'function' && (
            <button type="button" className="sm-chip-btn" onClick={() => onOpenHistory(decId)}>
              Sources &amp; History
            </button>
          )}
        </div>
      </div>

      {viewMode === 'graph' && options.length > 0 && (
        <div className="sm-parent-bar" role="tablist" aria-label="Decision options">
          <span className="sm-dim">Focused option:</span>
          <div className="sm-pill-group">
            {options.map((opt) => {
              const oid = opt.option_id || opt.id
              const isSelected = activeOption && (activeOption.option_id || activeOption.id) === oid
              return (
                <button
                  key={oid}
                  type="button"
                  role="tab"
                  aria-selected={Boolean(isSelected)}
                  className={`sm-chip-btn ${isSelected ? 'active' : ''}`}
                  onClick={() => {
                    setSelectedOptionId(oid)
                    setInspectorTarget(null)
                  }}
                >
                  {opt.rank ? `#${opt.rank} ` : ''}{opt.title} · {opt.belief_label || 'Unmeasured'}
                </button>
              )
            })}
          </div>
        </div>
      )}

      {viewMode === 'graph' && options.length === 0 && (
        <div className="sm-parent-bar" role="status">
          <span className="sm-dim">
            {nodes.length > 0
              ? `No compared options linked yet — showing ${nodes.length} claim${nodes.length === 1 ? '' : 's'} connected directly to this decision.`
              : 'No compared options linked yet — click the decision card or hover to connect supporting or refuting claims.'}
          </span>
        </div>
      )}

      <div className={`sm-workspace ${inspectorOpen ? 'has-inspector' : ''}`}>
        <SpatialCanvas
          layout={layout}
          focalKey={`dec:${decId}:${viewMode}:${activeOptId || 'none'}`}
          focusLineage={focusLineage}
          selectedEdgeId={inspectedEdge?.id || inspectedEdge?._key || null}
          pickMode={pickMode}
          canWrite={canWrite}
          compactPills={viewMode === 'graph'}
          onSelectEdge={handleEdgeSelect}
          onMitigateEdge={onMitigateEdge}
          onBackgroundClick={() => {
            if (!pickMode?.active && !externalInspector) setInspectorTarget(null)
          }}
          ariaLabel={viewMode === 'compare' ? 'Decision options comparison map' : 'Decision argument spatial graph'}
        >
          {layout.nodes.map((node) => renderSpatialNode(node))}
          {layout.mitigations.map((m) => renderMitigationNode(m))}
        </SpatialCanvas>

        {inspectorOpen && (
          <aside className="sm-inspector" aria-label="Inspector panel">
            {externalInspector || (inspectedNode ? renderNodeInspector(inspectedNode) : inspectedEdge ? renderEdgeInspector(inspectedEdge) : null)}
          </aside>
        )}
      </div>

      <div className="sm-legend">
        <div className="sm-legend-items">
          <span className="sm-leg-item">
            <span className="sm-leg-line" style={{ background: '#4ade80' }} />
            Supports
          </span>
          <span className="sm-leg-item">
            <span className="sm-leg-line" style={{ background: '#f87171' }} />
            Refutes
          </span>
          <span className="sm-leg-item">
            <span className="sm-leg-dash" />
            Relevance modifier (on the line)
          </span>
        </div>
        <span>Hover any card for Support / Refute · Click + on any line pill to adjust relevance</span>
      </div>
    </div>
  )
}
