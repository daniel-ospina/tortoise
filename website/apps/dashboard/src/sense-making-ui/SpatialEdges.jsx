import { displayPredicateLabel } from './vocabulary.js'

function isEpistemicEdge(edge) {
  return Boolean(
    edge?.epistemic
    || edge?.operator_id
    || ['IMPL', 'NAND', 'coherence'].includes(edge?.mechanism),
  )
}

// `/v1/relations/mitigate` accepts mechanism Literal["IMPL", "NAND"] only. A
// coherence edge has no mitigable carrier, so offering the adjustment on it would
// post mechanism "IMPL" and mint/reuse an IMPL operator on the pair instead of
// touching the coherence bridge (wrong edge). An absent mechanism defaults to
// IMPL, matching the request model's default.
function isMitigableEdge(edge) {
  const mechanism = edge?.mechanism
  return mechanism == null || mechanism === 'IMPL' || mechanism === 'NAND'
}

function edgeStroke(edge) {
  if (edge?.mechanism === 'NAND') return '#f87171'
  if (edge?.mechanism === 'coherence') return '#fbbf24'
  if (isEpistemicEdge(edge)) return '#06b6d4'
  return '#64748b'
}

export function SpatialEdges({
  edges = [],
  positions = {},
  width = 760,
  height = 240,
  canWrite = false,
  onMitigateEdge = null,
}) {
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
    const stroke = edgeStroke(edge)
    const mitigations = Array.isArray(edge.mitigations) ? edge.mitigations : []

    rendered.push({
      key: edge.id || edge.operator_id || `${edge.from_id}-${edge.to_id}-${idx}`,
      edge,
      pathD,
      midX,
      midY,
      stroke,
      mitigations,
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
        <defs>
          <marker id="sm-arrow-cyan" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#06b6d4" />
          </marker>
          <marker id="sm-arrow-red" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#f87171" />
          </marker>
          <marker id="sm-arrow-amber" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#fbbf24" />
          </marker>
          <marker id="sm-arrow-slate" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b" />
          </marker>
        </defs>
        {rendered.map((item) => {
          const markerId =
            item.edge.mechanism === 'NAND'
              ? 'url(#sm-arrow-red)'
              : item.edge.mechanism === 'coherence'
                ? 'url(#sm-arrow-amber)'
                : isEpistemicEdge(item.edge)
                  ? 'url(#sm-arrow-cyan)'
                  : 'url(#sm-arrow-slate)'
          return (
            <g key={item.key}>
              <path
                d={item.pathD}
                fill="none"
                stroke={item.stroke}
                strokeWidth="2"
                strokeDasharray={item.edge.edge_kind === 'direct' ? '4 4' : undefined}
                markerEnd={markerId}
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
          )
        })}
      </svg>

      <div className="sm-edge-list">
        {rendered.map((item) => {
          const label = displayPredicateLabel(item.edge)
          const showMitigate = canWrite && isEpistemicEdge(item.edge) && isMitigableEdge(item.edge) && typeof onMitigateEdge === 'function'
          return (
            <span key={item.key} className="sm-edge-pill">
              <span>{label}</span>
              {item.edge.signal_label && (
                <span className="sm-dim">{item.edge.signal_label}</span>
              )}
              {showMitigate && (
                <button
                  type="button"
                  className="sm-chip-btn"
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
