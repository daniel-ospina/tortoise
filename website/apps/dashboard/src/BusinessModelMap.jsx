import { useEffect, useMemo, useState } from 'react'
import {
  SpatialCanvas,
  computeLineage,
  confidenceBadgeForNode,
  displayPredicateLabel,
  driftHeadlineForSystem,
  familyLabelForKey,
  formatLastSyncedAgo,
  isEpistemicEdge,
  isMitigableEdge,
  layerLabelForKey,
  layoutEntityNeighborhood,
  layoutModelBlueprint,
  layoutModelInstances,
  packLabelForKey,
  sanitizeDisplayText,
  statusBadgeForNode,
} from './sense-making-ui/index.js'

const FAMILY_ORDER = ['actor', 'offering', 'execution', 'governance', 'problem']

const ROLE_LABELS = {
  containment: 'Structure',
  flow: 'Flow',
  gate: 'Gate',
  stewardship: 'Ownership',
  feedback: 'Feedback',
  epistemic: 'Evidence',
  related: 'Related',
}

// Concept labels come from pack manifests; normalize the acronyms the packs
// spell in sentence case and keep everything else intact.
function displayConceptLabel(label) {
  const raw = String(label || '').trim()
  if (!raw) return raw
  return raw
    .replace(/\bdora metric\b/gi, 'DORA Metric')
    .replace(/\bapi\b/gi, 'API')
}

const GRID_CARD_W = 160
const GRID_CARD_H = 82
const GRID_GAP = 14
const GRID_PAD = 24
const NARROW_LAYOUT_WIDTH = 640
const GRID_NARROW_CARD_W = 144
const GRID_NARROW_GAP = 10
const GRID_NARROW_PAD = 12
const NARROW_MIN_INITIAL_ZOOM = 0.8

// The unpopulated reference map has no edges, so the generic blueprint layout
// packs its cards into a tall 4-column tower and the canvas clamps to 35% zoom
// (clipped). Pick the column count that best fits the 1280×800 canvas room
// instead, keeping every card legible in a horizontal grid. On narrow viewports
// two columns fit the phone width at a readable zoom and top-align naturally.
function layoutCompactBlueprintGrid(kinds, viewportWidth = 1180) {
  const n = kinds.length
  const narrow = Number(viewportWidth) <= NARROW_LAYOUT_WIDTH
  const cardW = narrow ? GRID_NARROW_CARD_W : GRID_CARD_W
  const gap = narrow ? GRID_NARROW_GAP : GRID_GAP
  const pad = narrow ? GRID_NARROW_PAD : GRID_PAD
  let bestCols = Math.min(narrow ? 2 : 4, n)
  if (!narrow) {
    let bestScore = Infinity
    for (let cols = 4; cols <= Math.min(12, n); cols += 1) {
      const rows = Math.ceil(n / cols)
      const width = cols * cardW + (cols - 1) * gap + pad * 2
      const height = rows * GRID_CARD_H + (rows - 1) * gap + pad * 2
      const score = Math.max(width / 1180, height / 456)
      if (score < bestScore) {
        bestScore = score
        bestCols = cols
      }
    }
  }
  bestCols = Math.max(1, bestCols)
  const rows = Math.ceil(n / bestCols)
  const width = bestCols * cardW + (bestCols - 1) * gap + pad * 2
  const height = rows * GRID_CARD_H + (rows - 1) * gap + pad * 2
  const nodes = kinds.map((k, i) => {
    const col = i % bestCols
    const row = Math.floor(i / bestCols)
    const x = pad + col * (cardW + gap)
    const y = pad + row * (GRID_CARD_H + gap)
    return {
      ...k,
      id: k.canonical_kind,
      title: k.kind_label || k.canonical_kind,
      isModelKind: true,
      compact: true,
      w: cardW,
      h: GRID_CARD_H,
      x,
      y,
      cx: x + cardW / 2,
      bottom: y + GRID_CARD_H,
      tier: row,
    }
  })
  return { nodes, stubs: [], mitigations: [], edges: [], width, height, focalIds: nodes.map((n) => n.id) }
}

function readViewportWidth() {
  if (typeof window === 'undefined') return 1180
  const width = Number(window.innerWidth)
  return Number.isFinite(width) && width > 0 ? width : 1180
}

function useViewportWidth() {
  const [width, setWidth] = useState(readViewportWidth)
  useEffect(() => {
    if (typeof window === 'undefined') return undefined
    const onResize = () => setWidth(readViewportWidth())
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])
  return width
}

function formatStructuredEntries(values) {
  if (!values || typeof values !== 'object' || Array.isArray(values)) return []
  return Object.entries(values)
    .filter(([, v]) => v !== null && v !== undefined && v !== '')
    .map(([k, v]) => [sanitizeDisplayText(k), sanitizeDisplayText(Array.isArray(v) ? v.join(', ') : String(v))])
}

function stageLabelForNode(node) {
  const stage = node?.pipeline_stage ?? node?.stage
  if (!stage) return null
  if (typeof stage === 'string') return stage
  return stage.label || stage.id || null
}

function findNodeForInspector(target, nodes) {
  if (!target || target.type !== 'node') return null
  return nodes.find((n) => n.id === target.id) || null
}

function findEdgeForInspector(target, edges) {
  if (!target || target.type !== 'edge') return null
  return edges.find((e) => (e.id || e._key) === target.id) || target.edge || null
}

export function BusinessModelMap({
  viewType = 'blueprint',
  blueprint = null,
  instancesPayload = null,
  neighborhood = null,
  includeEmpty = false,
  onToggleIncludeEmpty = null,
  canWrite = false,
  driftByEntityId = null,
  externalInspector = null,
  pickMode = null,
  loadingMore = false,
  onOpenBlueprint = null,
  onOpenKind = null,
  onLoadMoreInstances = null,
  onOpenEntity = null,
  onOpenGoal = null,
  onOpenDecision = null,
  onExpandBucket = null,
  onResetNeighborFilter = null,
  activeNeighborKind = null,
  onOpenDrift = null,
  onOpenHistory = null,
  onOpenConnect = null,
  onMitigateEdge = null,
  onDeleteOperator = null,
  onPatchEntity = null,
  onPromoteEntity = null,
  onRetractEntity = null,
}) {
  const [familyFilter, setFamilyFilter] = useState('all')
  const [showFeedback, setShowFeedback] = useState(true)
  const [inspectorTarget, setInspectorTarget] = useState(null)
  const [hoveredNodeId, setHoveredNodeId] = useState(null)
  const [editingId, setEditingId] = useState(null)
  const [editTitle, setEditTitle] = useState('')
  const [confirmRetractId, setConfirmRetractId] = useState(null)
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState('')
  const viewportWidth = useViewportWidth()

  const focalEntityId = neighborhood?.entity?.id || null
  const activeKindSlug = instancesPayload?.kind?.canonical_kind || null

  useEffect(() => {
    setFamilyFilter('all')
    setEditingId(null)
    setConfirmRetractId(null)
    setActionError('')
    setHoveredNodeId(null)
    if (viewType === 'neighborhood' && focalEntityId) {
      setInspectorTarget({ type: 'node', id: focalEntityId })
    } else {
      setInspectorTarget(null)
    }
  }, [viewType, focalEntityId, activeKindSlug])

  const rawBlueprintKinds = useMemo(
    () => (Array.isArray(blueprint?.kinds) ? blueprint.kinds : []),
    [blueprint?.kinds],
  )
  const rawInstances = useMemo(
    () => (Array.isArray(instancesPayload?.instances) ? instancesPayload.instances : []),
    [instancesPayload?.instances],
  )

  const availableFamilies = useMemo(() => {
    const src = viewType === 'blueprint' ? rawBlueprintKinds : viewType === 'instances' ? rawInstances : []
    const present = new Set(src.map((item) => item?.family).filter(Boolean))
    return FAMILY_ORDER.filter((f) => present.has(f))
  }, [viewType, rawBlueprintKinds, rawInstances])

  const visibleKinds = useMemo(() => {
    if (familyFilter === 'all') return rawBlueprintKinds
    return rawBlueprintKinds.filter((k) => k?.family === familyFilter)
  }, [rawBlueprintKinds, familyFilter])

  const visibleInstances = useMemo(() => {
    if (familyFilter === 'all') return rawInstances
    return rawInstances.filter((item) => item?.family === familyFilter)
  }, [rawInstances, familyFilter])

  const conceptTitleById = useMemo(() => {
    const baseLabels = rawBlueprintKinds.map((k) => displayConceptLabel(k?.kind_label || k?.canonical_kind))
    const counts = new Map()
    for (const label of baseLabels) counts.set(label, (counts.get(label) || 0) + 1)
    const out = new Map()
    rawBlueprintKinds.forEach((k, idx) => {
      const base = baseLabels[idx]
      const packLabel = packLabelForKey(k?.pack, k?.canonical_kind)
      // Duplicate kind labels across packs (e.g. dev:issue and pm:issue) get
      // their pack in the card title so the two cards are distinguishable.
      out.set(k.canonical_kind, counts.get(base) > 1 && packLabel ? `${base} · ${packLabel}` : base)
    })
    return out
  }, [rawBlueprintKinds])

  const usesCompactBlueprintGrid = useMemo(() => {
    if (viewType !== 'blueprint') return false
    const blueprintEdges = blueprint?.edges || []
    const isUnpopulatedReference =
      (Number(blueprint?.total_entities || 0) === 0 ||
        visibleKinds.every((k) => k?.is_empty || Number(k?.count || 0) === 0)) &&
      blueprintEdges.length === 0
    return isUnpopulatedReference && visibleKinds.length > 8 && visibleKinds.every((k) => k?.canonical_kind)
  }, [viewType, blueprint?.edges, blueprint?.total_entities, visibleKinds])
  const narrowCompactBlueprint = usesCompactBlueprintGrid && viewportWidth <= NARROW_LAYOUT_WIDTH

  const layout = useMemo(() => {
    if (viewType === 'instances') {
      return layoutModelInstances({
        instances: visibleInstances,
        edges: instancesPayload?.edges || [],
        showFeedback,
      })
    }
    if (viewType === 'neighborhood') {
      return layoutEntityNeighborhood({
        entity: neighborhood?.entity,
        nodes: neighborhood?.nodes || [],
        edges: neighborhood?.edges || [],
        showFeedback,
      })
    }
    const blueprintEdges = blueprint?.edges || []
    if (usesCompactBlueprintGrid) {
      return layoutCompactBlueprintGrid(visibleKinds, viewportWidth)
    }
    return layoutModelBlueprint({
      kinds: visibleKinds,
      edges: blueprintEdges,
      showFeedback,
    })
  }, [
    viewType,
    visibleInstances,
    instancesPayload?.edges,
    neighborhood?.entity,
    neighborhood?.nodes,
    neighborhood?.edges,
    visibleKinds,
    blueprint?.edges,
    showFeedback,
    viewportWidth,
    usesCompactBlueprintGrid,
  ])

  const layoutNodes = useMemo(() => layout?.nodes || [], [layout?.nodes])
  const layoutEdges = useMemo(() => layout?.edges || [], [layout?.edges])
  const allNodesById = useMemo(
    () => new Map(layoutNodes.map((n) => [n.id, n])),
    [layoutNodes],
  )

  const inspectedNode = useMemo(
    () => findNodeForInspector(inspectorTarget, layoutNodes),
    [inspectorTarget, layoutNodes],
  )
  const inspectedEdge = useMemo(
    () => findEdgeForInspector(inspectorTarget, layoutEdges),
    [inspectorTarget, layoutEdges],
  )

  const focusAnchorId = hoveredNodeId || inspectedNode?.id || null
  const focusLineage = useMemo(() => {
    if (!focusAnchorId) return null
    return computeLineage(focusAnchorId, layoutEdges)
  }, [focusAnchorId, layoutEdges])

  const inspectorOpen = Boolean(externalInspector || inspectedNode || inspectedEdge)

  const handleSaveRename = async (entityId) => {
    if (!editTitle.trim() || typeof onPatchEntity !== 'function') return
    setBusy(true)
    setActionError('')
    try {
      await onPatchEntity(entityId, { name: editTitle.trim(), title: editTitle.trim() })
      setEditingId(null)
    } catch (err) {
      setActionError(err?.message || 'Could not rename item.')
    } finally {
      setBusy(false)
    }
  }

  const handlePromote = async (entityId) => {
    if (typeof onPromoteEntity !== 'function') return
    setBusy(true)
    setActionError('')
    try {
      await onPromoteEntity(entityId)
    } catch (err) {
      setActionError(err?.message || 'Could not publish item.')
    } finally {
      setBusy(false)
    }
  }

  const handleRetract = async (entityId) => {
    if (typeof onRetractEntity !== 'function') return
    setBusy(true)
    setActionError('')
    try {
      await onRetractEntity(entityId)
      setConfirmRetractId(null)
      setInspectorTarget(null)
    } catch (err) {
      setActionError(err?.message || 'Could not retract item.')
    } finally {
      setBusy(false)
    }
  }

  const handleNodeClick = (node) => {
    if (pickMode?.active) {
      if (!pickMode.disabledIds?.has(node.id)) {
        pickMode.onPick?.(node)
      }
      return
    }
    setEditingId(null)
    setConfirmRetractId(null)
    setInspectorTarget({ type: 'node', id: node.id })
  }

  const handleEdgeSelect = (edge) => {
    setEditingId(null)
    setConfirmRetractId(null)
    setInspectorTarget({ type: 'edge', id: edge.id || edge._key, edge })
  }

  function renderBlueprintCard(node) {
    const isDimmed = Boolean(focusLineage && !focusLineage.nodeIds.has(node.id))
    const isSelected = inspectedNode?.id === node.id
    const fam = node.family || 'offering'
    const famLabel = familyLabelForKey(fam)
    const sourceBadge = packLabelForKey(node.pack, node.canonical_kind) || (node.layer ? layerLabelForKey(node.layer) : null)
    const displayTitle = conceptTitleById.get(node.canonical_kind) || displayConceptLabel(node.title)

    return (
      <article
        key={node.id}
        aria-label={displayTitle}
        className={[
          'sm-node',
          `sm-family-${fam}`,
          node.compact ? 'sm-node-compact' : '',
          isSelected ? 'sm-selected' : '',
          isDimmed ? 'sm-dimmed' : '',
        ].filter(Boolean).join(' ')}
        style={{
          left: `${node.x}px`,
          top: `${node.y}px`,
          width: `${node.w}px`,
          minHeight: `${node.h}px`,
        }}
        onMouseEnter={() => setHoveredNodeId(node.id)}
        onMouseLeave={() => setHoveredNodeId((cur) => (cur === node.id ? null : cur))}
        onClick={(ev) => {
          ev.stopPropagation()
          handleNodeClick(node)
        }}
      >
        <div className="sm-node-top">
          <span className="sm-kicker">{famLabel}</span>
          {node.compact && sourceBadge
            ? <span className="sm-pill">{sourceBadge}</span>
            : <span className="sm-pill dim">Schema</span>}
        </div>

        <h3 className="sm-node-title">{displayTitle}</h3>

        {!node.compact && (
          <div className="sm-node-foot">
            <div className="sm-pill-group">
              {sourceBadge && <span className="sm-pill">{sourceBadge}</span>}
            </div>
          </div>
        )}
      </article>
    )
  }

  function renderEntityCard(node) {
    const isFocal = Boolean(node.isFocal)
    const isSelected = inspectedNode?.id === node.id
    const isDimmed = Boolean(!isFocal && focusLineage && !focusLineage.nodeIds.has(node.id))
    const isPickTarget = Boolean(pickMode?.active && !pickMode.disabledIds?.has(node.id))
    const isPickDisabled = Boolean(pickMode?.active && pickMode.disabledIds?.has(node.id))
    const fam = node.family || 'offering'
    const owners = Array.isArray(node.owners) ? node.owners : []
    const kvEntries = formatStructuredEntries(node.values).slice(0, 2)
    const st = statusBadgeForNode(node)
    const cf = node.ep_state && node.ep_state !== 'absent' ? confidenceBadgeForNode(node) : null
    const stageLabel = stageLabelForNode(node)
    const NodeTag = isFocal ? 'section' : 'article'

    return (
      <NodeTag
        key={node.id}
        role={isFocal ? 'region' : undefined}
        aria-label={isFocal ? 'Focused entity' : node.title}
        className={[
          'sm-node',
          `sm-family-${fam}`,
          isFocal ? 'sm-node-focal' : '',
          isSelected ? 'sm-selected' : '',
          isDimmed ? 'sm-dimmed' : '',
          isPickTarget ? 'sm-pick-target' : '',
          isPickDisabled ? 'sm-pick-disabled' : '',
        ].filter(Boolean).join(' ')}
        style={{
          left: `${node.x}px`,
          top: `${node.y}px`,
          width: `${node.w}px`,
          minHeight: `${node.h}px`,
        }}
        onMouseEnter={() => !pickMode?.active && setHoveredNodeId(node.id)}
        onMouseLeave={() => setHoveredNodeId((cur) => (cur === node.id ? null : cur))}
        onClick={(ev) => {
          ev.stopPropagation()
          handleNodeClick(node)
        }}
      >
        <div className="sm-node-top">
          <span className="sm-kicker">{node.kind_label || familyLabelForKey(fam)}</span>
          <div className="sm-pill-group">
            {stageLabel && <span className="sm-pill accent">{stageLabel}</span>}
            {!isFocal && typeof onOpenEntity === 'function' && (
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                aria-label={`Focus ${node.title}`}
                onClick={(ev) => {
                  ev.stopPropagation()
                  onOpenEntity(node.id)
                }}
              >
                Focus ↗
              </button>
            )}
          </div>
        </div>

        <h3 className="sm-node-title">{node.title}</h3>

        {kvEntries.length > 0 && (
          <div className="sm-kv-grid">
            {kvEntries.map(([k, v]) => (
              <div key={k} className="sm-kv-row">
                <span className="sm-dim">{k}:</span> <span>{v}</span>
              </div>
            ))}
          </div>
        )}

        <div className="sm-node-foot">
          <div className="sm-pill-group">
            {owners.slice(0, 2).map((o) => (
              <button
                key={o.id}
                type="button"
                className="sm-owner-chip"
                title={`${o.display_label || 'Owner'}: ${o.title}`}
                onClick={(ev) => {
                  ev.stopPropagation()
                  onOpenEntity?.(o.id)
                }}
              >
                {o.title}
              </button>
            ))}
            {(node.is_draft || st.label === 'Archived') && (
              <span className={`sm-pill ${st.tone}`}>{st.label}</span>
            )}
            {cf && <span className={`sm-pill ${cf.tone}`}>{cf.label}</span>}
          </div>
          {canWrite && !isFocal && node.is_draft && typeof onPromoteEntity === 'function' && (
            <button
              type="button"
              className="sm-btn primary sm-btn-xs"
              disabled={busy}
              onClick={(ev) => {
                ev.stopPropagation()
                handlePromote(node.id)
              }}
            >
              Publish
            </button>
          )}
        </div>

        {canWrite && typeof onOpenConnect === 'function' && (
          <button
            type="button"
            className="sm-add-handle"
            aria-label={`Connect from ${node.title}`}
            title="Connect existing item or create a draft"
            onClick={(ev) => {
              ev.stopPropagation()
              onOpenConnect(node)
            }}
          >
            +
          </button>
        )}
      </NodeTag>
    )
  }

  function renderKindInspector(node) {
    const sourceBadge = packLabelForKey(node.pack, node.canonical_kind) || (node.layer ? layerLabelForKey(node.layer) : null)
    const connectedEdges = layoutEdges.filter(
      (e) => e.from_id === node.id || e.to_id === node.id,
    )
    return (
      <div className="sm-root" aria-label="Selected concept details">
        <div className="sm-card-header">
          <div style={{ flex: 1, minWidth: 0 }}>
            <span className="sm-kicker">{familyLabelForKey(node.family)}</span>
            <h3 className="sm-card-title">{conceptTitleById.get(node.canonical_kind) || displayConceptLabel(node.title)}</h3>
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
          <span className="sm-pill dim">Reference map</span>
          {sourceBadge && <span className="sm-pill">{sourceBadge}</span>}
        </div>

        <p className="sm-dim" style={{ margin: 0 }}>
          Shows how this type connects across your installed packs. Open Goals, Work, or Decisions to browse live items.
        </p>

        {connectedEdges.length > 0 && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Relationships ({connectedEdges.length})</span>
            {connectedEdges.map((edge, idx) => {
              const otherId = edge.from_id === node.id ? edge.to_id : edge.from_id
              const other = allNodesById.get(otherId)
              return (
                <button
                  key={edge.id || idx}
                  type="button"
                  className="sm-arg-box"
                  style={{ textAlign: 'left', cursor: 'pointer' }}
                  onClick={() => setInspectorTarget({ type: 'edge', id: edge.id || edge._key, edge })}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 6 }}>
                    <strong style={{ color: '#f8fafc' }}>{other?.title || otherId}</strong>
                    <span className="sm-pill accent">
                      {displayPredicateLabel(edge)}
                    </span>
                  </div>
                </button>
              )
            })}
          </div>
        )}
      </div>
    )
  }

  function renderEntityInspector(node) {
    const isFocal = Boolean(viewType === 'neighborhood' && focalEntityId === node.id)
    const st = statusBadgeForNode(node)
    const cf = confidenceBadgeForNode(node)
    const owners = isFocal
      ? (Array.isArray(neighborhood?.owners) ? neighborhood.owners : [])
      : (Array.isArray(node.owners) ? node.owners : [])
    const linkedGoals = isFocal && Array.isArray(neighborhood?.linked_goals) ? neighborhood.linked_goals : []
    const linkedDecisions = isFocal && Array.isArray(neighborhood?.linked_decisions) ? neighborhood.linked_decisions : []
    const kvEntries = formatStructuredEntries(node.values)
    const stageLabel = stageLabelForNode(node)
    const connectedEdges = layoutEdges.filter((e) => e.from_id === node.id || e.to_id === node.id)
    const nodeDrift =
      driftByEntityId instanceof Map
        ? driftByEntityId.get(node.id) || null
        : driftByEntityId?.[node.id] || null
    const nodeDriftLastSynced = nodeDrift ? formatLastSyncedAgo(nodeDrift.last_synced_at) : null

    return (
      <div className="sm-root" aria-label="Selected item details">
        <div className="sm-card-header">
          <div style={{ flex: 1, minWidth: 0 }}>
            <span className="sm-kicker">{node.kind_label || familyLabelForKey(node.family)}</span>
            {editingId === node.id ? (
              <div className="sm-pill-group" style={{ marginTop: 6 }}>
                <input
                  className="sm-input"
                  style={{ flex: 1, minWidth: 140 }}
                  aria-label="Edit entity title"
                  value={editTitle}
                  onChange={(e) => setEditTitle(e.target.value)}
                />
                <button
                  type="button"
                  className="sm-btn primary"
                  disabled={busy}
                  onClick={() => handleSaveRename(node.id)}
                >
                  Save
                </button>
                <button type="button" className="sm-btn" onClick={() => setEditingId(null)}>
                  Cancel
                </button>
              </div>
            ) : (
              <h3 className="sm-card-title">{node.title}</h3>
            )}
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
          <span className="sm-pill">{familyLabelForKey(node.family)}</span>
          {stageLabel && <span className="sm-pill accent">{stageLabel}</span>}
          <span className={`sm-pill ${st.tone}`}>Status: {st.label}</span>
          {node.ep_state && node.ep_state !== 'absent' && (
            <span className={`sm-pill ${cf.tone}`}>Confidence: {cf.label}</span>
          )}
          {nodeDrift && nodeDrift.has_drift !== false && (
            <button
              type="button"
              className="sm-drift-pill-btn"
              onClick={() => onOpenDrift?.(node.id)}
            >
              {driftHeadlineForSystem(nodeDrift.system_name)}
              {nodeDriftLastSynced ? ` · ${nodeDriftLastSynced}` : ''}
            </button>
          )}
        </div>

        {node.description && <p className="sm-dim">{node.description}</p>}

        {kvEntries.length > 0 && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Details</span>
            <div className="sm-kv-grid">
              {kvEntries.map(([k, v]) => (
                <div key={k} className="sm-kv-row">
                  <span className="sm-dim">{k}:</span> <span>{v}</span>
                </div>
              ))}
            </div>
          </div>
        )}

        {owners.length > 0 && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Owners / Stewards ({owners.length})</span>
            <div className="sm-pill-group">
              {owners.map((o) => (
                <button
                  key={o.id}
                  type="button"
                  className="sm-owner-chip"
                  onClick={() => onOpenEntity?.(o.id)}
                >
                  {o.title}
                  {o.display_label ? ` · ${o.display_label}` : ''}
                </button>
              ))}
            </div>
          </div>
        )}

        {linkedGoals.length > 0 && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Linked Goals ({linkedGoals.length})</span>
            <div className="sm-pill-group">
              {linkedGoals.map((g) => (
                <button
                  key={g.id}
                  type="button"
                  className="sm-btn sm-btn-xs"
                  onClick={() => onOpenGoal?.(g.id)}
                >
                  {g.title} →
                </button>
              ))}
            </div>
          </div>
        )}

        {linkedDecisions.length > 0 && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Linked Decisions ({linkedDecisions.length})</span>
            <div className="sm-pill-group">
              {linkedDecisions.map((d) => {
                const did = d.decision_id || d.id
                return (
                  <button
                    key={did}
                    type="button"
                    className="sm-btn sm-btn-xs"
                    onClick={() => onOpenDecision?.(did)}
                  >
                    {d.title} →
                  </button>
                )
              })}
            </div>
          </div>
        )}

        <div className="sm-pill-group">
          {!isFocal && typeof onOpenEntity === 'function' && (
            <button type="button" className="sm-btn primary" onClick={() => onOpenEntity(node.id)}>
              Focus neighborhood ↗
            </button>
          )}
          {typeof onOpenHistory === 'function' && (
            <button type="button" className="sm-chip-btn" onClick={() => onOpenHistory(node.id)}>
              Sources &amp; History
            </button>
          )}
          {canWrite && typeof onOpenConnect === 'function' && (
            <button type="button" className="sm-btn primary" onClick={() => onOpenConnect(node)}>
              + Connect
            </button>
          )}
          {canWrite && typeof onPatchEntity === 'function' && editingId !== node.id && (
            <button
              type="button"
              className="sm-chip-btn"
              onClick={() => {
                setEditingId(node.id)
                setEditTitle(node.title || '')
              }}
            >
              Rename
            </button>
          )}
          {canWrite && node.is_draft && typeof onPromoteEntity === 'function' && (
            <button
              type="button"
              className="sm-btn primary"
              disabled={busy}
              onClick={() => handlePromote(node.id)}
            >
              Publish
            </button>
          )}
          {canWrite && typeof onRetractEntity === 'function' && (
            confirmRetractId === node.id ? (
              <button
                type="button"
                className="sm-btn danger"
                disabled={busy}
                onClick={() => handleRetract(node.id)}
              >
                Confirm retract
              </button>
            ) : (
              <button
                type="button"
                className="sm-chip-btn"
                onClick={() => setConfirmRetractId(node.id)}
              >
                Retract
              </button>
            )
          )}
        </div>

        {connectedEdges.length > 0 && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Connections ({connectedEdges.length})</span>
            {connectedEdges.map((edge, idx) => {
              const otherId = edge.from_id === node.id ? edge.to_id : edge.from_id
              const other = allNodesById.get(otherId)
              return (
                <button
                  key={edge.id || idx}
                  type="button"
                  className="sm-arg-box"
                  style={{ textAlign: 'left', cursor: 'pointer' }}
                  onClick={() => setInspectorTarget({ type: 'edge', id: edge.id || edge._key, edge })}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 6 }}>
                    <strong style={{ color: '#f8fafc' }}>{other?.title || otherId}</strong>
                    <span className="sm-pill accent">{displayPredicateLabel(edge)}</span>
                  </div>
                </button>
              )
            })}
          </div>
        )}
      </div>
    )
  }

  function renderEdgeInspector(edge) {
    const fromNode = allNodesById.get(edge.from_id)
    const toNode = allNodesById.get(edge.to_id)
    const label = displayPredicateLabel(edge)
    const roleLabel = ROLE_LABELS[edge.visual_role] || 'Connection'
    const mitigations = Array.isArray(edge.mitigations) ? edge.mitigations : []
    const canAdjust =
      viewType !== 'blueprint' &&
      canWrite &&
      isEpistemicEdge(edge) &&
      isMitigableEdge(edge) &&
      typeof onMitigateEdge === 'function'

    return (
      <div className="sm-root" aria-label="Selected connection details">
        <div className="sm-card-header">
          <div>
            <span className="sm-kicker">{roleLabel} · {label}</span>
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
          <span className="sm-pill accent">{label}</span>
          {edge.edge_count > 1 && <span className="sm-pill">{edge.edge_count} links</span>}
          {edge.edge_kind === 'direct' && <span className="sm-pill warn">Direct link</span>}
        </div>

        {viewType !== 'blueprint' && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Relevance adjustments ({mitigations.length})</span>
            {mitigations.length === 0 ? (
              <p className="sm-dim">No caveats or boosts attached to this connection yet.</p>
            ) : (
              mitigations.map((mit, mIdx) => (
                <div key={mit.id || mIdx} className="sm-arg-box warn">
                  <div className="sm-pill-group">
                    <span className="sm-pill warn">{mit.action_label || 'Adjusts relevance'}</span>
                    {mit.magnitude && <span className="sm-dim">{mit.magnitude}</span>}
                  </div>
                  <div>{mit.content || mit.reason}</div>
                </div>
              ))
            )}
          </div>
        )}

        {viewType !== 'blueprint' && canWrite && (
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

  const emptyKindCount = Number(blueprint?.empty_kind_count || 0)
  const kindLabel = instancesPayload?.kind?.kind_label || 'Items'
  const instancesTotal = Number(instancesPayload?.total_count || rawInstances.length)
  const instancesRemaining = Math.max(0, instancesTotal - rawInstances.length)
  const expandBuckets = Array.isArray(neighborhood?.expand_buckets)
    ? neighborhood.expand_buckets.filter((b) => Number(b.remaining || 0) > 0)
    : []

  const canvasAriaLabel =
    viewType === 'blueprint'
      ? 'Data Model reference map'
      : viewType === 'instances'
        ? `${kindLabel} items spatial map`
        : `${neighborhood?.entity?.title || 'Entity'} neighborhood spatial map`

  const totalBlueprintEntities = Number(blueprint?.total_entities || 0)
  const activeBlueprintConceptCount = rawBlueprintKinds.filter(
    (k) => !k?.is_empty && Number(k?.count ?? 0) > 0,
  ).length
  const itemWord = totalBlueprintEntities === 1 ? 'item' : 'items'
  const activeTypeWord = activeBlueprintConceptCount === 1 ? 'type' : 'types'
  const blueprintSubtitle =
    totalBlueprintEntities > 0
      ? !includeEmpty && familyFilter === 'all' && activeBlueprintConceptCount === visibleKinds.length
        ? `${totalBlueprintEntities.toLocaleString()} ${itemWord} across ${activeBlueprintConceptCount} active ${activeTypeWord}`
        : `${totalBlueprintEntities.toLocaleString()} ${itemWord} across ${activeBlueprintConceptCount} active ${activeTypeWord} (showing ${visibleKinds.length})`
      : 'Reference map of installed packs'

  return (
    <div className="sm-root">
      {!canWrite && (
        <div className="sm-banner" role="status">
          <span>Read-only view — edits and linking require a contributor or owner role.</span>
        </div>
      )}
      {actionError && (
        <div className="sm-banner error" role="alert">
          <span>{actionError}</span>
          <button type="button" className="sm-chip-btn" onClick={() => setActionError('')}>Dismiss</button>
        </div>
      )}

      <div className="sm-toolbar">
        <div className="sm-breadcrumbs">
          {viewType === 'blueprint' && (
            <>
              <span className="sm-kicker">
                Data Model · Types your map tracks ({visibleKinds.length}{' '}
                {visibleKinds.length === 1 ? 'type' : 'types'})
              </span>
              <span className="sm-dim" style={{ fontSize: 12 }}>
                {blueprintSubtitle}
              </span>
            </>
          )}
          {viewType === 'instances' && (
            <>
              {typeof onOpenBlueprint === 'function' && (
                <button type="button" className="sm-chip-btn sm-btn-xs" onClick={onOpenBlueprint}>
                  ← Data Model
                </button>
              )}
              <span className="sm-kicker">
                {kindLabel} ({visibleInstances.length}/{instancesTotal})
              </span>
            </>
          )}
          {viewType === 'neighborhood' && (
            <>
              {typeof onOpenBlueprint === 'function' && (
                <button type="button" className="sm-chip-btn sm-btn-xs" onClick={onOpenBlueprint}>
                  ← Data Model
                </button>
              )}
              {neighborhood?.entity?.canonical_kind && typeof onOpenKind === 'function' && (
                <button
                  type="button"
                  className="sm-chip-btn sm-btn-xs"
                  onClick={() => onOpenKind(neighborhood.entity.canonical_kind)}
                >
                  {neighborhood.entity.kind_label || neighborhood.entity.canonical_kind}
                </button>
              )}
              <span className="sm-kicker">
                {neighborhood?.entity?.title || 'Entity'}
              </span>
            </>
          )}
        </div>

        <div className="sm-pill-group">
          {(viewType === 'blueprint' || viewType === 'instances') && availableFamilies.length > 1 && (
            <>
              <div className="sm-pill-group" role="group" aria-label="Filter by family">
                <button
                  type="button"
                  className={`sm-chip-btn sm-btn-xs ${familyFilter === 'all' ? 'active' : ''}`}
                  onClick={() => setFamilyFilter('all')}
                >
                  All
                </button>
                {availableFamilies.map((fam) => (
                  <button
                    key={fam}
                    type="button"
                    className={`sm-chip-btn sm-btn-xs ${familyFilter === fam ? 'active' : ''}`}
                    onClick={() => setFamilyFilter(fam)}
                  >
                    {familyLabelForKey(fam)}
                  </button>
                ))}
              </div>
              <span className="sm-toolbar-divider" aria-hidden="true" />
            </>
          )}

          <div className="sm-pill-group" role="group" aria-label="Display options">
            <button
              type="button"
              className={`sm-chip-btn sm-btn-xs ${showFeedback ? 'active' : ''}`}
              aria-pressed={showFeedback}
              onClick={() => setShowFeedback((v) => !v)}
            >
              Feedback loops
            </button>

            {viewType === 'blueprint' && (emptyKindCount > 0 || !includeEmpty) && typeof onToggleIncludeEmpty === 'function' && (
              <button
                type="button"
                className={`sm-chip-btn sm-btn-xs ${includeEmpty ? 'active' : ''}`}
                aria-pressed={includeEmpty}
                onClick={onToggleIncludeEmpty}
              >
                {includeEmpty ? 'All installed types' : `Show all installed types (+${emptyKindCount})`}
              </button>
            )}
          </div>
        </div>
      </div>

      {viewType === 'neighborhood' && (expandBuckets.length > 0 || activeNeighborKind) && (
        <div className="sm-expand-bar" role="region" aria-label="Expand connected items">
          {activeNeighborKind && typeof onResetNeighborFilter === 'function' && (
            <button
              type="button"
              className="sm-chip-btn sm-btn-xs active"
              onClick={onResetNeighborFilter}
            >
              Reset filter
            </button>
          )}
          {expandBuckets.map((b) => (
            <button
              key={b.canonical_kind}
              type="button"
              className="sm-chip-btn sm-btn-xs"
              onClick={() => onExpandBucket?.(b.canonical_kind)}
            >
              + {b.remaining} {b.kind_label}
            </button>
          ))}
        </div>
      )}

      <div className={`sm-workspace ${inspectorOpen ? 'has-inspector' : ''}`}>
        <SpatialCanvas
          layout={layout}
          focalKey={`${viewType}:${activeKindSlug || focalEntityId || 'blueprint'}:${familyFilter}:${showFeedback ? 1 : 0}:${includeEmpty ? 1 : 0}:${layoutNodes.length}:${narrowCompactBlueprint ? 'narrow' : 'wide'}`}
          focusLineage={focusLineage}
          selectedEdgeId={inspectedEdge?.id || inspectedEdge?._key || null}
          pickMode={pickMode}
          canWrite={canWrite && viewType !== 'blueprint'}
          minInitialZoom={viewType === 'blueprint' ? (narrowCompactBlueprint ? NARROW_MIN_INITIAL_ZOOM : 0.35) : undefined}
          onSelectEdge={handleEdgeSelect}
          onMitigateEdge={viewType !== 'blueprint' ? onMitigateEdge : null}
          onBackgroundClick={() => {
            if (!pickMode?.active && !externalInspector) setInspectorTarget(null)
          }}
          ariaLabel={canvasAriaLabel}
        >
          {layoutNodes.map((node) =>
            node.isModelKind ? renderBlueprintCard(node) : renderEntityCard(node),
          )}
        </SpatialCanvas>

        {inspectorOpen && (
          <aside className="sm-inspector" aria-label="Inspector panel">
            {externalInspector ||
              (inspectedNode
                ? inspectedNode.isModelKind
                  ? renderKindInspector(inspectedNode)
                  : renderEntityInspector(inspectedNode)
                : inspectedEdge
                  ? renderEdgeInspector(inspectedEdge)
                  : null)}
          </aside>
        )}
      </div>

      {viewType === 'instances' && instancesPayload?.has_more && typeof onLoadMoreInstances === 'function' && (
        <div className="sm-pill-group">
          <button
            type="button"
            className="sm-btn"
            disabled={loadingMore}
            onClick={onLoadMoreInstances}
          >
            {loadingMore ? 'Loading…' : `Load more (${instancesRemaining} remaining)`}
          </button>
        </div>
      )}

      {viewType === 'blueprint' && visibleKinds.length === 0 && (
        <p className="sm-dim">No types match the current filter.</p>
      )}
      {viewType === 'instances' && visibleInstances.length === 0 && (
        <p className="sm-dim">No items of this kind in the current view yet.</p>
      )}
    </div>
  )
}
