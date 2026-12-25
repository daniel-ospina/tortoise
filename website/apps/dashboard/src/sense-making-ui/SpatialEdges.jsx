import { displayPredicateLabel } from './vocabulary.js'

// Structural/business relations never assert support/refute evidence.
// Mirrors the backend's structural-vs-argument split; Goal CASCADE edges carry
// only `predicate`/`mechanism`, never `edge_class`/`visual_role`.
const STRUCTURAL_PREDICATES = new Set([
  'measuredBy', 'hasTarget', 'hasPart', 'contains', 'decomposesInto', 'partOf',
  'partOfSprint', 'addresses', 'dependsOn', 'gatedBy', 'consideredIn',
  'selectedIn', 'ownedBy', 'managedBy', 'assignedTo', 'holds', 'serves',
  'realises', 'implements', 'access', 'produces', 'producedBy', 'causes',
  'transacts', 'funds', 'fixes', 'manifests', 'blocks', 'protects',
  'belongsTo', 'related',
])

export function isEpistemicEdge(edge) {
  if (edge?.edge_class === 'structural') return false
  if (edge?.predicate && STRUCTURAL_PREDICATES.has(edge.predicate)) return false
  return Boolean(
    edge?.epistemic
    || edge?.operator_id
    || ['IMPL', 'NAND', 'coherence'].includes(edge?.mechanism),
  )
}

const NON_MITIGABLE_PREDICATES = new Set([
  'related', 'ownedBy', 'managedBy', 'authoredBy', 'participatesIn', 'realises',
  'transacts', 'marks', 'funds', 'protects',
])

// `/v1/relations/mitigate` accepts mechanism Literal["IMPL", "NAND", "coherence"]
// only. Coherence operators remain mitigable even when their predicate is
// classified structural for visualization (`serves`, `decomposesInto`,
// `dependsOn`, etc.), except for neutral non-epistemic predicates or neutral
// (`direction === '-'`) edges (which EP skips across all mechanisms);
// IMPL/NAND/absent-mechanism edges still require `isEpistemicEdge(edge)`.
export function isMitigableEdge(edge) {
  if (edge?.isRelated || edge?.direction === '-') return false
  if (edge?.predicate && NON_MITIGABLE_PREDICATES.has(edge.predicate)) return false
  const mechanism = edge?.mechanism
  if (mechanism === 'coherence') return true
  if (!isEpistemicEdge(edge)) return false
  return mechanism == null || mechanism === 'IMPL' || mechanism === 'NAND'
}

function edgeKeyOf(edge, idx = 0) {
  return String(edge?.id || edge?.operator_id || `${edge?.from_id || ''}:${edge?.predicate || ''}:${edge?.to_id || ''}:${idx}`)
}

function edgeVisualKind(edge) {
  if (edge?.isRelated || edge?.predicate === 'related') return 'related'
  if (edge?.edge_class === 'structural') return 'slate'
  if (edge?.isStubEdge) return 'stub'
  if (edge?.tone === 'bad' || edge?.mechanism === 'NAND' || edge?.predicate === 'refutes') return 'bad'
  const mitigations = Array.isArray(edge?.mitigations) ? edge.mitigations : []
  if (edge?.tone === 'warn' || edge?.mechanism === 'coherence' || mitigations.length > 0) return 'warn'
  if (edge?.tone === 'ok' || edge?.predicate === 'supports') return 'ok'
  if (edge?.tone === 'slate') return 'slate'
  if (isEpistemicEdge(edge)) return 'cyan'
  return 'slate'
}

function edgeStrokeColor(kind, isSelected) {
  if (isSelected) return '#38bdf8'
  if (kind === 'bad') return '#f87171'
  if (kind === 'warn') return '#fbbf24'
  if (kind === 'ok') return '#4ade80'
  if (kind === 'cyan') return '#06b6d4'
  return '#64748b'
}

function edgeMarkerId(kind, isSelected) {
  if (isSelected) return 'url(#sm-arrow-hl)'
  if (kind === 'bad') return 'url(#sm-arrow-red)'
  if (kind === 'warn') return 'url(#sm-arrow-amber)'
  if (kind === 'ok') return 'url(#sm-arrow-green)'
  if (kind === 'cyan') return 'url(#sm-arrow-cyan)'
  return 'url(#sm-arrow-slate)'
}

function EdgeGlyph({ kind, mitigations, mechanism, edge }) {
  if ((Array.isArray(mitigations) && mitigations.length > 0) || mechanism === 'coherence') {
    return (
      <svg width="10" height="10" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M6.8 1.5L2.5 6.8h3.4L5.2 10.5l4.3-5.3H6.1l.7-3.7z" />
      </svg>
    )
  }
  if (kind === 'bad') {
    return (
      <svg width="10" height="10" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
        <circle cx="6" cy="6" r="4.5" />
        <path d="M3 9L9 3" />
      </svg>
    )
  }
  if (kind === 'ok' || kind === 'cyan') {
    if (
      edge?.edge_class === 'structural'
      || edge?.epistemic === false
      || (edge?.predicate && STRUCTURAL_PREDICATES.has(edge.predicate))
      || (edge?.visual_role && edge.visual_role !== 'epistemic')
    ) {
      return null
    }
    return (
      <svg width="10" height="10" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M6 10V2M2.5 5.5L6 2l3.5 3.5" />
      </svg>
    )
  }
  return null
}

function EdgeArrowDefs() {
  return (
    <defs>
      <marker id="sm-arrow-hl" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
        <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#38bdf8" />
      </marker>
      <marker id="sm-arrow-cyan" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
        <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#06b6d4" />
      </marker>
      <marker id="sm-arrow-green" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
        <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#4ade80" />
      </marker>
      <marker id="sm-arrow-red" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
        <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#f87171" />
      </marker>
      <marker id="sm-arrow-amber" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
        <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#fbbf24" />
      </marker>
      <marker id="sm-arrow-slate" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
        <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#64748b" />
      </marker>
    </defs>
  )
}

function pillTextForEdge(edge, compact = false) {
  const mitigations = Array.isArray(edge?.mitigations) ? edge.mitigations : []
  if (mitigations.length > 0 && compact) {
    const anyIncrease = mitigations.some((m) => m.charge === 'increase')
    const allDecrease = mitigations.every((m) => m.charge !== 'increase')
    return allDecrease ? 'Mitigated' : anyIncrease ? 'Boosted' : 'Adjusted'
  }
  const base = displayPredicateLabel(edge)
  if (edge?.isRelated || edge?.predicate === 'related') return 'Related'
  if (mitigations.length > 0) return `${base} · ${mitigations.length} note${mitigations.length > 1 ? 's' : ''}`
  return base
}

export function SpatialEdges({
  edges = [],
  positions = {},
  mitigations = [],
  width = 760,
  height = 240,
  overlay = false,
  canWrite = false,
  focusLineage = null,
  selectedEdgeId = null,
  compactPills = false,
  onSelectEdge = null,
  onMitigateEdge = null,
}) {
  if (overlay) {
    const rendered = (Array.isArray(edges) ? edges : [])
      .map((edge, idx) => ({ edge, key: edgeKeyOf(edge, idx), idx }))
      .filter(({ edge }) => Boolean(edge?.d))

    const hasFocus = Boolean(focusLineage && focusLineage.edgeIds && focusLineage.edgeIds.size > 0)

    return (
      <>
        <svg
          className="sm-edges-svg"
          width={width}
          height={height}
          viewBox={`0 0 ${width} ${height}`}
          aria-label="Relationship connector diagram"
        >
          <EdgeArrowDefs />
          {rendered.map(({ edge, key }) => {
            const isSelected = Boolean(selectedEdgeId && key === String(selectedEdgeId))
            const inFocus = Boolean(focusLineage?.edgeIds?.has(key))
            if (edge.implied && !inFocus && !isSelected) return null
            const kind = edgeVisualKind(edge)
            const stroke = edgeStrokeColor(kind, isSelected)
            const marker = edge.isRelated || edge.isStubEdge ? undefined : edgeMarkerId(kind, isSelected)
            const markerStart = edge.direction === '<->' && !edge.isRelated ? marker : undefined
            const dimmed = hasFocus && !inFocus && !isSelected
            const dashed = edge.isRelated || edge.isStubEdge || edge.implied || edge.edge_class === 'structural' || edge.edge_kind === 'direct' || edge.isBackEdge

            return (
              <path
                key={key}
                d={edge.d}
                fill="none"
                stroke={stroke}
                strokeWidth={isSelected ? 2.5 : edge.isRelated ? 1.4 : 1.9}
                strokeDasharray={dashed ? '5 4' : undefined}
                markerStart={markerStart}
                markerEnd={marker}
                className={dimmed ? 'sm-edge-dimmed' : undefined}
              />
            )
          })}

          {(Array.isArray(mitigations) ? mitigations : []).map((m, mIdx) => {
            if (!m?.arrowD) return null
            const parentKey = m.edge ? edgeKeyOf(m.edge) : ''
            const dimmed = hasFocus && !focusLineage?.edgeIds?.has(parentKey) && (!selectedEdgeId || String(selectedEdgeId) !== parentKey)
            return (
              <path
                key={m.id || `mit-arrow-${mIdx}`}
                d={m.arrowD}
                fill="none"
                stroke="#fbbf24"
                strokeWidth="1.9"
                strokeDasharray="4 3"
                markerEnd="url(#sm-arrow-amber)"
                className={dimmed ? 'sm-edge-dimmed' : undefined}
              />
            )
          })}
        </svg>

        <div className="sm-pills-layer">
          {rendered.map(({ edge, key }) => {
            if (edge.implied || edge.isStubEdge) return null
            if (typeof edge.pillX !== 'number' || typeof edge.pillY !== 'number') return null
            const kind = edgeVisualKind(edge)
            const isSelected = Boolean(selectedEdgeId && key === String(selectedEdgeId))
            const inFocus = Boolean(focusLineage?.edgeIds?.has(key))
            const dimmed = hasFocus && !inFocus && !isSelected
            const mitigationsList = Array.isArray(edge.mitigations) ? edge.mitigations : []
            const label = pillTextForEdge(edge, compactPills)
            const showPlus =
              canWrite
              && isMitigableEdge(edge)
              && typeof onMitigateEdge === 'function'

            return (
              <div
                key={`pill-${key}`}
                className={`sm-edge-pill ${kind} ${isSelected ? 'active' : ''} ${dimmed ? 'sm-dimmed' : ''}`}
                style={{ left: `${edge.pillX}px`, top: `${edge.pillY}px` }}
              >
                <button
                  type="button"
                  className="sm-edge-pill-main"
                  onClick={(ev) => {
                    ev.stopPropagation()
                    onSelectEdge?.(edge)
                  }}
                  title={edge.signal_label || label}
                >
                  <EdgeGlyph kind={kind} mitigations={mitigationsList} mechanism={edge?.mechanism} edge={edge} />
                  <span>{label}</span>
                </button>
                {showPlus && (
                  <button
                    type="button"
                    className="sm-edge-plus"
                    aria-label="Adjust relevance"
                    title="Add claim to adjust relevance on this link"
                    onClick={(ev) => {
                      ev.stopPropagation()
                      onMitigateEdge(edge)
                    }}
                  >
                    +
                  </button>
                )}
              </div>
            )
          })}
        </div>
      </>
    )
  }

  // Standalone fallback mode for direct call sites and isolated unit tests
  if (!Array.isArray(edges) || edges.length === 0) return null

  const rendered = []
  edges.forEach((edge, idx) => {
    const fromPos = positions[edge.from_id]
    const toPos = positions[edge.to_id]
    if (!fromPos || !toPos) return

    const dx = toPos.x - fromPos.x
    const c1x = fromPos.x + dx * 0.45
    const c2x = toPos.x - dx * 0.45
    const pathD = `M ${fromPos.x} ${fromPos.y} C ${c1x} ${fromPos.y}, ${c2x} ${toPos.y}, ${toPos.x} ${toPos.y}`
    const midX = (fromPos.x + toPos.x) / 2
    const midY = (fromPos.y + toPos.y) / 2
    const kind = edgeVisualKind(edge)
    const mitList = Array.isArray(edge.mitigations) ? edge.mitigations : []

    rendered.push({
      key: edgeKeyOf(edge, idx),
      edge,
      kind,
      pathD,
      midX,
      midY,
      stroke: edgeStrokeColor(kind, false),
      marker: edgeMarkerId(kind, false),
      mitigations: mitList,
    })
  })

  if (rendered.length === 0) return null

  return (
    <div className="sm-edges-wrap">
      <svg
        width="100%"
        viewBox={`0 0 ${width} ${height}`}
        aria-label="Relationship connector diagram"
        style={{ display: 'block', maxHeight: `${height}px` }}
      >
        <EdgeArrowDefs />
        {rendered.map((item) => (
          <g key={item.key}>
            <path
              d={item.pathD}
              fill="none"
              stroke={item.stroke}
              strokeWidth="2"
              strokeDasharray={item.edge.edge_kind === 'direct' ? '4 4' : undefined}
              markerEnd={item.marker}
            />
            {item.mitigations.map((mit, mIdx) => {
              const mitY = Math.max(18, item.midY - 34 - mIdx * 16)
              return (
                <path
                  key={mit.id || `mit-line-${mIdx}`}
                  d={`M ${item.midX + 30} ${mitY} Q ${item.midX + 18} ${(mitY + item.midY) / 2}, ${item.midX} ${item.midY}`}
                  fill="none"
                  stroke="#fbbf24"
                  strokeWidth="1.5"
                  strokeDasharray="3 3"
                  markerEnd="url(#sm-arrow-amber)"
                />
              )
            })}
          </g>
        ))}
      </svg>

      <div className="sm-edge-list">
        {rendered.map((item) => {
          const label = displayPredicateLabel(item.edge)
          const showMitigate = canWrite && isMitigableEdge(item.edge) && typeof onMitigateEdge === 'function'
          return (
            <span key={item.key} className={`sm-edge-pill-inline ${item.kind}`}>
              <span>{label}</span>
              {item.edge.signal_label && <span className="sm-dim">{item.edge.signal_label}</span>}
              {showMitigate && (
                <button
                  type="button"
                  className="sm-edge-plus"
                  aria-label="Adjust relevance"
                  title="Adjust relevance on this connection"
                  onClick={() => onMitigateEdge(item.edge)}
                >
                  +
                </button>
              )}
            </span>
          )
        })}
      </div>
    </div>
  )
}
