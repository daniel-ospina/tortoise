import { useEffect, useMemo, useRef, useState } from 'react'
import { SpatialCanvas } from './SpatialCanvas.jsx'
import { isMitigableEdge } from './SpatialEdges.jsx'
import {
  GoalWorkBranchPanel,
  InlineOwnerEditor,
  InlineTitleEditor,
} from './GraphInlineEditors.jsx'
import {
  computeLineage,
  layoutGoalCascade,
  layoutGoalMindMapOrg,
} from './layoutEngine.js'
import {
  confidenceBadgeForNode,
  displayPredicateLabel,
  measurementBadgeForNode,
  sanitizeDisplayText,
  statusBadgeForNode,
} from './vocabulary.js'

const COMPARATORS = ['<=', '<', '>=', '>', '==']

function sparklinePoints(readings = []) {
  const nums = readings
    .map((r) => Number(r?.value ?? r?.raw_value))
    .filter((v) => Number.isFinite(v))
    .reverse()
  if (nums.length < 2) return null
  const w = 52
  const h = 16
  const p = 2
  const min = Math.min(...nums)
  const max = Math.max(...nums)
  const span = max - min || 1
  return nums
    .map((v, i) => {
      const x = p + (i / (nums.length - 1)) * (w - p * 2)
      const y = h - p - ((v - min) / span) * (h - p * 2)
      return `${x.toFixed(1)},${y.toFixed(1)}`
    })
    .join(' ')
}

function IndicatorSparkline({ readings = [], met = null }) {
  const pts = sparklinePoints(readings)
  if (!pts) return null
  const color = met === true ? '#4ade80' : met === false ? '#f87171' : '#06b6d4'
  return (
    <svg width="52" height="16" viewBox="0 0 52 16" style={{ flexShrink: 0 }} aria-hidden="true">
      <polyline
        fill="none"
        stroke={color}
        strokeWidth="1.6"
        strokeLinecap="round"
        strokeLinejoin="round"
        points={pts}
      />
    </svg>
  )
}

function cardToneClass(node, isRelated = false) {
  if (isRelated) return 'sm-tone-dim'
  if (node?.goal_state === 'abandoned') return 'sm-tone-bad'
  if (node?.measurement_status === 'met' || node?.goal_state === 'achieved') return 'sm-tone-good'
  if (node?.measurement_status === 'unmet' || node?.measurement_status === 'failing' || node?.is_draft) {
    return 'sm-tone-warn'
  }
  if (node?.ep_state === 'measured') return 'sm-tone-accent'
  return 'sm-tone-dim'
}

export function GoalCascadeMap({
  cascade = null,
  overview = null,
  totalGoalCount = 0,
  goalsTruncated = false,
  canWrite = true,
  feeds = null,
  externalInspector = null,
  pickMode = null,
  topLevelGoalIds = null,
  onZoom = null,
  onShowAllGoals = null,
  onOpenDecision = null,
  onOpenHistory = null,
  onOpenConnect = null,
  onMitigateEdge = null,
  onDeleteOperator = null,
  onCreateTarget = null,
  onPatchEntity = null,
  onPromoteEntity = null,
  onRetractEntity = null,
  onBulkPlaceGoals = null,
  onMarkTopLevelGoals = null,
  onOpenDataSources = null,
  onGetGoalWorkItems = null,
  onOpenPerson = null,
  onLinkRelation = null,
  onUnlinkRelation = null,
  onSearch = null,
  availablePeople = [],
  mutationRev = 0,
  includeDrafts = false,
}) {
  const [zoomMode, setZoomMode] = useState('Balanced')
  const [showDrafts, setShowDrafts] = useState(true)
  const [showRelated, setShowRelated] = useState(false)
  const [collapsedIds, setCollapsedIds] = useState(() => new Set())
  const [expandedFoldGroups, setExpandedFoldGroups] = useState(() => new Set())
  const [hoveredNodeId, setHoveredNodeId] = useState(null)
  const [inspectorTarget, setInspectorTarget] = useState(null) // { type: 'node', id } | { type: 'edge', edge }

  const [editingId, setEditingId] = useState(null)
  const [editTitle, setEditTitle] = useState('')
  const [confirmRetractId, setConfirmRetractId] = useState(null)
  const [targetFormOpen, setTargetFormOpen] = useState(false)
  const [indName, setIndName] = useState('')
  const [comparator, setComparator] = useState('<=')
  const [threshold, setThreshold] = useState('0')
  const [dwell, setDwell] = useState('1')
  const [selectedFeed, setSelectedFeed] = useState('')
  const [actionError, setActionError] = useState('')
  const [retractNotice, setRetractNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const [selectedStandaloneIds, setSelectedStandaloneIds] = useState(() => new Set())
  const [bulkTargetGoalId, setBulkTargetGoalId] = useState('')
  const [standaloneTrayPref, setStandaloneTrayPref] = useState(null)

  const root = cascade?.root || null
  const rootId = root?.id || ''
  const isOverview = Boolean(overview && (!cascade || !root))
  const overviewKey = isOverview ? 'overview' : rootId

  const prevOverviewKeyRef = useRef(overviewKey)
  useEffect(() => {
    // Skip the initial run: state already starts at these values, and a late-flushed
    // mount effect would otherwise reset an inspector opened by an early click.
    if (prevOverviewKeyRef.current === overviewKey) return
    prevOverviewKeyRef.current = overviewKey
    setInspectorTarget(null)
    setEditingId(null)
    setTargetFormOpen(false)
    setConfirmRetractId(null)
    setSelectedStandaloneIds(new Set())
    setBulkTargetGoalId('')
    setStandaloneTrayPref(null)
  }, [overviewKey])
  const overviewGoals = useMemo(
    () => (Array.isArray(overview?.goals) ? overview.goals : []),
    [overview?.goals],
  )
  const overviewEdges = useMemo(
    () => (Array.isArray(overview?.edges) ? overview.edges : []),
    [overview?.edges],
  )
  const visibleOverviewGoals = useMemo(
    () => overviewGoals.filter((g) => showDrafts || (!g.is_draft && g.status !== 'draft')),
    [overviewGoals, showDrafts],
  )
  const { connectedOverviewGoals, standaloneOverviewGoals } = useMemo(() => {
    if (!isOverview) {
      return { connectedOverviewGoals: [], standaloneOverviewGoals: [] }
    }
    // A capped goal list computes its edges only among the returned slice, so an
    // edge-less goal may still be linked through a goal that was cut off. Never
    // claim a goal is "Standalone / Unplaced" (or offer placement against it) from
    // an incomplete edge set.
    if (goalsTruncated) {
      return { connectedOverviewGoals: visibleOverviewGoals, standaloneOverviewGoals: [] }
    }
    const validIds = new Set(visibleOverviewGoals.map((g) => g.id))
    const connectedIds = new Set()
    for (const e of overviewEdges) {
      if (e?.from_id && e?.to_id && e.from_id !== e.to_id && validIds.has(e.from_id) && validIds.has(e.to_id)) {
        connectedIds.add(e.from_id)
        connectedIds.add(e.to_id)
      }
    }
    const topSet = topLevelGoalIds instanceof Set ? topLevelGoalIds : new Set(Array.isArray(topLevelGoalIds) ? topLevelGoalIds : [])
    const connected = []
    const standalone = []
    for (const g of visibleOverviewGoals) {
      if (connectedIds.has(g.id) || topSet.has(g.id)) {
        connected.push(g)
      } else {
        standalone.push(g)
      }
    }
    return { connectedOverviewGoals: connected, standaloneOverviewGoals: standalone }
  }, [isOverview, visibleOverviewGoals, overviewEdges, topLevelGoalIds, goalsTruncated])

  const standaloneTrayOpen =
    standaloneTrayPref !== null ? standaloneTrayPref : standaloneOverviewGoals.length <= 10

  useEffect(() => {
    const visibleStandaloneIds = new Set(standaloneOverviewGoals.map((g) => g.id))
    setSelectedStandaloneIds((prev) => {
      if (prev.size === 0) return prev
      let changed = false
      const next = new Set()
      for (const id of prev) {
        if (visibleStandaloneIds.has(id)) {
          next.add(id)
        } else {
          changed = true
        }
      }
      return changed ? next : prev
    })
  }, [standaloneOverviewGoals])

  const bulkTargetCandidates = useMemo(
    () => visibleOverviewGoals.filter((g) => g?.id && !selectedStandaloneIds.has(g.id)),
    [visibleOverviewGoals, selectedStandaloneIds],
  )

  useEffect(() => {
    if (bulkTargetGoalId && !bulkTargetCandidates.some((g) => g.id === bulkTargetGoalId)) {
      setBulkTargetGoalId('')
    }
  }, [bulkTargetGoalId, bulkTargetCandidates])
  const parentContexts = Array.isArray(cascade?.parent_contexts) ? cascade.parent_contexts : []
  const indicators = Array.isArray(cascade?.indicators) ? cascade.indicators : []
  const orphanTargets = Array.isArray(cascade?.targets) ? cascade.targets : []
  const rawNodes = Array.isArray(cascade?.nodes) ? cascade.nodes : []
  const rawEdges = Array.isArray(cascade?.edges) ? cascade.edges : []
  const relatedNeighbors = Array.isArray(cascade?.related_neighbors) ? cascade.related_neighbors : []
  const relatedDecisions = Array.isArray(cascade?.related_decisions) ? cascade.related_decisions : []
  const topics = Array.isArray(cascade?.topics) ? cascade.topics : []

  const visibleRawNodes = useMemo(
    () => rawNodes.filter((n) => showDrafts || (!n.is_draft && n.status !== 'draft')),
    [rawNodes, showDrafts],
  )

  const keepNodeId = inspectorTarget?.type === 'node' ? inspectorTarget.id : null
  const layout = useMemo(
    () => (
      isOverview
        ? layoutGoalMindMapOrg({
            goals: connectedOverviewGoals,
            edges: overviewEdges,
            zoomMode,
          })
        : layoutGoalCascade({
            root,
            nodes: visibleRawNodes,
            edges: rawEdges,
            relatedNeighbors,
            showRelated,
            collapsedIds,
            expandedFoldGroups,
            keepId: keepNodeId,
            zoomMode,
            indicators,
            targets: orphanTargets,
          })
    ),
    [isOverview, connectedOverviewGoals, overviewEdges, root, visibleRawNodes, rawEdges, relatedNeighbors, showRelated, collapsedIds, expandedFoldGroups, keepNodeId, zoomMode, indicators, orphanTargets],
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

  if (!isOverview && (!cascade || !root)) {
    return (
      <div className="sm-root">
        <p className="sm-dim">Select a goal to view its cascade map.</p>
      </div>
    )
  }

  const allNodesById = new Map()
  if (isOverview) {
    for (const g of overviewGoals) {
      if (g?.id) allNodesById.set(g.id, { ...g, isOverviewGoal: true })
    }
  } else if (root) {
    allNodesById.set(root.id, { ...root, isRoot: true })
    for (const n of rawNodes) allNodesById.set(n.id, n)
    for (const rel of relatedNeighbors) {
      if (!allNodesById.has(rel.id)) allNodesById.set(rel.id, { ...rel, isRelated: true })
    }
  }

  const connectedFeeds = Array.isArray(feeds?.connected) ? feeds.connected : []
  const catalogFeeds = Array.isArray(feeds?.catalog) ? feeds.catalog : []

  async function handleSaveRename(entityId) {
    if (!editTitle.trim() || typeof onPatchEntity !== 'function') return
    setBusy(true)
    setActionError('')
    try {
      await onPatchEntity(entityId, { name: editTitle.trim() })
      setEditingId(null)
    } catch (err) {
      setActionError(err?.message || 'Could not update title.')
    } finally {
      setBusy(false)
    }
  }

  async function handleSaveTarget(e) {
    e.preventDefault()
    if (!indName.trim() || typeof onCreateTarget !== 'function') return
    setBusy(true)
    setActionError('')
    try {
      const [sourceType, feedSlug] = selectedFeed ? selectedFeed.split(':') : ['', '']
      await onCreateTarget(root.id, {
        indicator_name: indName.trim(),
        comparator,
        threshold: Number(threshold),
        dwell: Math.max(1, Number(dwell) || 1),
        source_type: sourceType || undefined,
        feed_slug: feedSlug || undefined,
      })
      setIndName('')
      setThreshold('0')
      setDwell('1')
      setSelectedFeed('')
      setTargetFormOpen(false)
    } catch (err) {
      setActionError(err?.message || 'Could not create target.')
    } finally {
      setBusy(false)
    }
  }

  async function handlePromote(entityId) {
    if (typeof onPromoteEntity !== 'function') return
    setBusy(true)
    setActionError('')
    try {
      await onPromoteEntity(entityId)
    } catch (err) {
      setActionError(err?.message || 'Could not publish draft.')
    } finally {
      setBusy(false)
    }
  }

  async function handleRetract(entityId) {
    if (typeof onRetractEntity !== 'function') return
    setBusy(true)
    setActionError('')
    try {
      const res = await onRetractEntity(entityId)
      setConfirmRetractId(null)
      setRetractNotice(res?.label || 'Item retracted and archived.')
    } catch (err) {
      setActionError(err?.message || 'Could not retract item.')
    } finally {
      setBusy(false)
    }
  }

  async function handleBulkPlace() {
    if (
      !bulkTargetGoalId ||
      selectedStandaloneIds.size === 0 ||
      typeof onBulkPlaceGoals !== 'function'
    ) {
      return
    }
    setBusy(true)
    setActionError('')
    try {
      await onBulkPlaceGoals([...selectedStandaloneIds], bulkTargetGoalId)
      setSelectedStandaloneIds(new Set())
      setBulkTargetGoalId('')
    } catch (err) {
      setActionError(err?.message || 'Could not place selected goals.')
    } finally {
      setBusy(false)
    }
  }

  async function handleMarkTopLevel() {
    if (selectedStandaloneIds.size === 0 || typeof onMarkTopLevelGoals !== 'function') return
    setBusy(true)
    setActionError('')
    try {
      const targets = standaloneOverviewGoals.filter((g) => selectedStandaloneIds.has(g.id))
      await onMarkTopLevelGoals(targets)
      setSelectedStandaloneIds(new Set())
    } catch (err) {
      setActionError(err?.message || 'Could not mark selected goals as top-level.')
    } finally {
      setBusy(false)
    }
  }

  function handleNodeClick(node) {
    if (pickMode?.active) {
      if (pickMode.disabledIds?.has(node.id)) return
      pickMode.onPick?.(node)
      return
    }
    setConfirmRetractId(null)
    setEditingId(null)
    setTargetFormOpen(false)
    setInspectorTarget((prev) =>
      prev?.type === 'node' && prev.id === node.id ? null : { type: 'node', id: node.id },
    )
  }

  function handleEdgeSelect(edge) {
    if (pickMode?.active) return
    setInspectorTarget((prev) =>
      prev?.type === 'edge' && prev.edge?.id === edge.id ? null : { type: 'edge', edge },
    )
  }

  const inspectedNode =
    inspectorTarget?.type === 'node' ? allNodesById.get(inspectorTarget.id) || null : null
  const inspectedEdge = inspectorTarget?.type === 'edge' ? inspectorTarget.edge : null
  const inspectorOpen = Boolean(externalInspector || inspectedNode || inspectedEdge)
  const hasFocusDimming = Boolean(focusLineage && focusLineage.nodeIds.size > 0)

  function decisionsForNode(node) {
    if (!node?.id) return []
    return relatedDecisions.filter((dec) => {
      const via = Array.isArray(dec.via_entity_ids) ? dec.via_entity_ids : []
      if (via.length > 0) return via.includes(node.id)
      return node.id === rootId
    })
  }

  function renderSpatialNode(node) {
    const isRoot = Boolean(!isOverview && node.isRoot)
    const isRelated = Boolean(node.isRelated)
    const st = statusBadgeForNode(node)
    const ms =
      isRoot || node.measurement_status
        ? measurementBadgeForNode({
            ...node,
            measurement_status: isRoot
              ? cascade?.measurement_status || node.measurement_status
              : node.measurement_status,
          })
        : null
    const cf = confidenceBadgeForNode(node)
    const isSelected = !pickMode?.active && inspectorTarget?.type === 'node' && inspectorTarget.id === node.id
    const isDimmed = hasFocusDimming && !focusLineage.nodeIds.has(node.id)
    const pickDisabled = Boolean(pickMode?.active && pickMode.disabledIds?.has(node.id))
    const pickEligible = Boolean(pickMode?.active && !pickDisabled)

    const cls = [
      'sm-node',
      isRoot ? 'sm-node-root focal' : '',
      cardToneClass(node, isRelated),
      node.is_draft ? 'sm-node-draft' : '',
      isRelated ? 'sm-node-related' : '',
      node.ep_state === 'absent' && !isRelated ? 'sm-node-unmeasured' : '',
      isSelected ? 'selected' : '',
      isDimmed ? 'sm-dimmed' : '',
      pickDisabled ? 'sm-pick-off' : '',
      pickEligible ? 'sm-pick-target' : '',
    ]
      .filter(Boolean)
      .join(' ')

    const previewIndicators =
      isRoot && zoomMode !== 'Overview'
        ? indicators.slice(0, zoomMode === 'Detailed' ? 4 : 2)
        : []

    const NodeTag = isRoot ? 'section' : 'article'
    const HeadingTag = isRoot ? 'h2' : 'h3'

    return (
      <NodeTag
        key={node.id}
        className={cls}
        aria-label={isRoot ? 'Focal goal' : node.title}
        title={pickDisabled ? 'Already connected or same item' : undefined}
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
          <span className="sm-kicker">{node.kind_label || (isRoot ? 'Goal' : 'Item')}</span>
          <div className="sm-pill-group">
            {!isRoot && !isRelated && typeof onZoom === 'function' && (
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                aria-label={`Zoom into ${node.title}`}
                onClick={(ev) => {
                  ev.stopPropagation()
                  onZoom(node.id)
                }}
              >
                Zoom ↗
              </button>
            )}
            {!isRoot && !isRelated && node.collapsibleCount > 0 && (
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                onClick={(ev) => {
                  ev.stopPropagation()
                  setCollapsedIds((prev) => {
                    const next = new Set(prev)
                    if (next.has(node.id)) next.delete(node.id)
                    else next.add(node.id)
                    return next
                  })
                }}
              >
                {node.hiddenDescendantCount > 0 ? `+${node.hiddenDescendantCount}` : 'Hide'}
              </button>
            )}
          </div>
        </div>

        {isOverview && canWrite && typeof onPatchEntity === 'function' ? (
          <InlineTitleEditor
            entityId={node.id}
            title={node.title}
            canWrite={canWrite}
            onPatchEntity={onPatchEntity}
            headingTag={HeadingTag}
            className="sm-node-title"
          />
        ) : (
          <HeadingTag className="sm-node-title">{node.title}</HeadingTag>
        )}

        {isOverview && (
          (Array.isArray(node.owners) && node.owners.length > 0)
          || (canWrite && (typeof onLinkRelation === 'function' || typeof onUnlinkRelation === 'function'))
        ) && (
          <InlineOwnerEditor
            entityId={node.id}
            owners={node.owners || []}
            canWrite={canWrite}
            availablePeople={availablePeople}
            onOpenPerson={onOpenPerson}
            onSearch={onSearch}
            onLinkRelation={onLinkRelation}
            onUnlinkRelation={onUnlinkRelation}
            compact
          />
        )}

        {decisionsForNode(node).length > 0 && (
          <div className="sm-pill-group" aria-label="Linked decisions" style={{ marginTop: 4 }}>
            {decisionsForNode(node).map((dec) => {
              const did = dec.decision_id || dec.id
              return (
                <a
                  key={did}
                  className="sm-pill accent sm-decision-pill"
                  href={`#/map/decisions/${encodeURIComponent(did)}`}
                  onClick={(ev) => {
                    ev.stopPropagation()
                    if (typeof onOpenDecision === 'function') {
                      ev.preventDefault()
                      onOpenDecision(did)
                    }
                  }}
                >
                  {dec.title}
                </a>
              )
            })}
          </div>
        )}

        {previewIndicators.map((ind) => {
          const latest = ind.readings?.[0]
          const tgt = ind.targets?.[0]
          const met = ind.assessment?.state === 'met' ? true : ind.assessment?.state === 'unmet' ? false : null
          return (
            <div key={ind.id} className="sm-metric-line">
              <div style={{ minWidth: 0 }}>
                <div className="sm-dim" style={{ fontSize: 10.5, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                  {ind.title}
                </div>
                <div className="sm-metric-val">
                  {latest ? `${latest.raw_value ?? latest.value}${latest.unit && !String(latest.raw_value || '').includes(latest.unit) ? latest.unit : ''}` : '—'}
                  {tgt && (
                    <span className="sm-dim" style={{ fontWeight: 400, marginLeft: 4 }}>
                      / {tgt.display_text || `${tgt.comparator} ${tgt.threshold}`}
                    </span>
                  )}
                </div>
              </div>
              <IndicatorSparkline readings={ind.readings || []} met={met} />
            </div>
          )
        })}

        {isRoot && zoomMode !== 'Overview' && orphanTargets.slice(0, 2).map((tgt) => (
          <div key={tgt.id || tgt.display_text || tgt.title} className="sm-metric-line">
            <div style={{ minWidth: 0 }}>
              <div className="sm-dim" style={{ fontSize: 10.5 }}>Target</div>
              <div className="sm-metric-val">
                {sanitizeDisplayText(
                  tgt.display_text || tgt.title || (tgt.comparator && tgt.threshold != null ? `${tgt.comparator} ${tgt.threshold}` : ''),
                  'Target',
                )}
              </div>
            </div>
          </div>
        ))}

        <div className="sm-node-foot">
          <div className="sm-pill-group">
            <span className={`sm-pill ${st.tone}`}>
              {isRoot ? (
                <><span>Status:</span> <span>{st.label}</span></>
              ) : (
                st.label
              )}
            </span>
            {ms && isRoot && (
              <span className={`sm-pill ${ms.tone}`}>
                <span>Measurement:</span> <span>{ms.label}</span>
              </span>
            )}
            {!isRelated ? (
              <span className={`sm-pill ${cf.tone}`}>
                {isRoot ? (
                  <><span>Confidence:</span> <span>{cf.label}</span></>
                ) : (
                  cf.label
                )}
              </span>
            ) : (
              <span className="sm-pill dim">Related</span>
            )}
            {isOverview && (node.open_work_count != null || node.closed_work_count != null) && (
              <span className="sm-pill sm-work-count-pill">
                {Number(node.open_work_count || 0)} open · {Number(node.closed_work_count || 0)} done
              </span>
            )}
            {!isRoot && node.has_more_children && (
              <span className="sm-pill accent">+{node.child_count || ''} nested</span>
            )}
          </div>
          {canWrite && !isRoot && node.is_draft && typeof onPromoteEntity === 'function' && (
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

        {canWrite && !isRelated && typeof onOpenConnect === 'function' && (
          <button
            type="button"
            className="sm-add-handle"
            aria-label={isRoot ? '+ Connect' : `Connect from ${node.title}`}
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

  function renderNodeInspector(node) {
    const isRoot = Boolean(!isOverview && root && node.id === root.id)
    const st = statusBadgeForNode(node)
    const cf = confidenceBadgeForNode(node)
    const ms =
      isRoot || node.measurement_status
        ? measurementBadgeForNode({
            ...node,
            measurement_status: isRoot
              ? cascade?.measurement_status || node.measurement_status
              : node.measurement_status,
          })
        : null
    const connectedEdges = layout.edges.filter(
      (e) => !e.isStubEdge && (e.from_id === node.id || e.to_id === node.id),
    )

    return (
      <div className="sm-root" aria-label="Selected item details">
        <div className="sm-card-header">
          <div style={{ flex: 1, minWidth: 0 }}>
            <span className="sm-kicker">{node.kind_label || (isRoot ? 'Goal' : 'Item')}</span>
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
          <span className={`sm-pill ${st.tone}`}>Status: {st.label}</span>
          {ms && <span className={`sm-pill ${ms.tone}`}>Measurement: {ms.label}</span>}
          <span className={`sm-pill ${cf.tone}`}>Confidence: {cf.label}</span>
          {isRoot && topics.map((topic) => (
            <span key={topic} className="sm-pill accent">{topic}</span>
          ))}
        </div>

        {decisionsForNode(node).length > 0 && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Linked decisions ({decisionsForNode(node).length})</span>
            <div className="sm-pill-group">
              {decisionsForNode(node).map((dec) => {
                const did = dec.decision_id || dec.id
                return (
                  <a
                    key={did}
                    className="sm-pill accent sm-decision-pill"
                    href={`#/map/decisions/${encodeURIComponent(did)}`}
                    onClick={(ev) => {
                      ev.stopPropagation()
                      if (typeof onOpenDecision === 'function') {
                        ev.preventDefault()
                        onOpenDecision(did)
                      }
                    }}
                  >
                    {dec.title} →
                  </a>
                )
              })}
            </div>
          </div>
        )}

        <div className="sm-pill-group">
          {canWrite && node.isRelated && root && typeof onOpenConnect === 'function' && (
            <button
              type="button"
              className="sm-btn primary"
              onClick={() => onOpenConnect(root, { toEntity: node })}
            >
              Promote
            </button>
          )}
          {!isRoot && typeof onZoom === 'function' && (
            <button type="button" className="sm-btn primary" onClick={() => onZoom(node.id)}>
              Zoom in ↗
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
          {canWrite && isRoot && typeof onCreateTarget === 'function' && (
            <button
              type="button"
              className="sm-btn"
              onClick={() => setTargetFormOpen((v) => !v)}
            >
              + Add target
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

        {targetFormOpen && isRoot && canWrite && (
          <form className="sm-form-panel" onSubmit={handleSaveTarget}>
            <div className="sm-tier-grid">
              <label className="sm-field">
                <span>Indicator name</span>
                <input
                  className="sm-input"
                  value={indName}
                  onChange={(e) => setIndName(e.target.value)}
                  placeholder="e.g. Change failure rate"
                  required
                />
              </label>
              <label className="sm-field">
                <span>Comparator</span>
                <select className="sm-select" value={comparator} onChange={(e) => setComparator(e.target.value)}>
                  {COMPARATORS.map((cmp) => (
                    <option key={cmp} value={cmp}>{cmp}</option>
                  ))}
                </select>
              </label>
              <label className="sm-field">
                <span>Threshold</span>
                <input
                  className="sm-input"
                  type="number"
                  step="any"
                  value={threshold}
                  onChange={(e) => setThreshold(e.target.value)}
                />
              </label>
              <label className="sm-field">
                <span>Dwell windows</span>
                <input
                  className="sm-input"
                  type="number"
                  min="1"
                  value={dwell}
                  onChange={(e) => setDwell(e.target.value)}
                />
              </label>
              <label className="sm-field">
                <span>Connect data feed</span>
                <select className="sm-select" value={selectedFeed} onChange={(e) => setSelectedFeed(e.target.value)}>
                  <option value="">Manual readings for now</option>
                  {connectedFeeds.map((cfItem, idx) => (
                    <option
                      key={cfItem.source_id || idx}
                      value={`${cfItem.source_type || 'feed'}:${cfItem.feed_slug || cfItem.source_type || 'default'}`}
                    >
                      Connected · {cfItem.name || cfItem.feed_slug || cfItem.source_type}
                    </option>
                  ))}
                  {catalogFeeds.map((cat) => (
                    <option key={cat.key} value={`${cat.key}:${cat.key}`}>
                      Available connector · {cat.name}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            <div className="sm-pill-group">
              <button type="submit" className="sm-btn primary" disabled={busy}>Save target</button>
              <button type="button" className="sm-btn" onClick={() => setTargetFormOpen(false)}>Cancel</button>
              {typeof onOpenDataSources === 'function' && (
                <button type="button" className="sm-chip-btn" onClick={onOpenDataSources}>
                  Manage in Data sources →
                </button>
              )}
            </div>
          </form>
        )}

        {isRoot && (indicators.length > 0 || orphanTargets.length > 0) && (
          <div className="sm-inspector-section" aria-label="Indicators and targets">
            <span className="sm-kicker">Indicators &amp; Targets</span>
            {indicators.map((ind) => {
              const feedLabel =
                ind.feed?.source_title
                || ind.feed?.sources?.[0]?.name
                || ind.feed?.feed_slug
                || ind.feed?.source_type
              const met = ind.assessment?.state === 'met' ? true : ind.assessment?.state === 'unmet' ? false : null
              return (
                <div key={ind.id} className="sm-arg-box">
                  <div className="sm-card-header">
                    <div>
                      <span className="sm-dim">{ind.kind_label || 'Indicator'}</span>
                      <div style={{ fontWeight: 600, color: '#f8fafc' }}>{ind.title}</div>
                    </div>
                    <IndicatorSparkline readings={ind.readings || []} met={met} />
                  </div>
                  {feedLabel && <span className="sm-pill accent" style={{ alignSelf: 'flex-start' }}>{feedLabel}</span>}
                  {(ind.targets || []).map((tgt) => (
                    <div key={tgt.id} className="sm-dim">
                      Target: {tgt.display_text || `${tgt.comparator} ${tgt.threshold}`}
                    </div>
                  ))}
                  {(ind.readings || []).length > 0 && (
                    <div className="sm-dim">
                      Latest: {ind.readings[0].raw_value ?? ind.readings[0].value}{ind.readings[0].unit && !String(ind.readings[0].raw_value || '').includes(ind.readings[0].unit) ? ind.readings[0].unit : ''}
                    </div>
                  )}
                </div>
              )
            })}
            {orphanTargets.map((tgt) => (
              <div key={tgt.id} className="sm-arg-box">
                <span className="sm-dim">Target</span>
                <div>{tgt.title || tgt.display_text}</div>
              </div>
            ))}
          </div>
        )}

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
                  onClick={() => setInspectorTarget({ type: 'edge', edge })}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 6 }}>
                    <strong style={{ color: '#f8fafc' }}>{other?.title || otherId}</strong>
                    <span className="sm-pill accent">{displayPredicateLabel(edge)}</span>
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
    const fromNode = allNodesById.get(edge.from_id)
    const toNode = allNodesById.get(edge.to_id)
    const label = displayPredicateLabel(edge)
    const isRelated = Boolean(edge.isRelated || edge.predicate === 'related')
    const mitigations = Array.isArray(edge.mitigations) ? edge.mitigations : []
    const canAdjust = canWrite && isMitigableEdge(edge) && typeof onMitigateEdge === 'function'
    const relTarget = toNode?.id === rootId ? fromNode : toNode

    return (
      <div className="sm-root" aria-label="Selected connection details">
        <div className="sm-card-header">
          <div>
            <span className="sm-kicker">Connection · {label}</span>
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
          <span className={`sm-pill ${isRelated ? 'dim' : 'accent'}`}>{label}</span>
          {edge.signal_label && <span className="sm-pill">{edge.signal_label}</span>}
          {edge.edge_kind === 'direct' && <span className="sm-pill warn">Direct link</span>}
        </div>

        {isRelated ? (
          <div className="sm-inspector-section">
            <p className="sm-dim">
              Contextual link only — does not roll up confidence into {root?.title || 'the focal goal'}.
            </p>
            <div className="sm-pill-group">
              {canWrite && relTarget && root && typeof onOpenConnect === 'function' && (
                <button
                  type="button"
                  className="sm-btn primary"
                  onClick={() => onOpenConnect(root, { toEntity: relTarget })}
                >
                  Promote
                </button>
              )}
              {relTarget && typeof onZoom === 'function' && (
                <button type="button" className="sm-btn" onClick={() => onZoom(relTarget.id)}>
                  Open {relTarget.title} ↗
                </button>
              )}
            </div>
          </div>
        ) : (
          <>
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
          </>
        )}
      </div>
    )
  }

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
      {retractNotice && (
        <div className="sm-banner" role="status">
          <span>{retractNotice}</span>
          <button type="button" className="sm-chip-btn" onClick={() => setRetractNotice('')}>Dismiss</button>
        </div>
      )}

      <div className="sm-toolbar">
        <div className="sm-breadcrumbs">
          {isOverview ? (
            <>
              <span className="sm-kicker">Goal Mind Map ({visibleOverviewGoals.length})</span>
              <span className="sm-dim">Click a goal for work items or Zoom ↗ into its cascade</span>
            </>
          ) : (
            <>
              {typeof onShowAllGoals === 'function' && (
                <button
                  type="button"
                  className="sm-chip-btn sm-btn-xs"
                  onClick={onShowAllGoals}
                >
                  ← All goals ({totalGoalCount})
                </button>
              )}
              <span className="sm-dim">Goal Cascade Map</span>
              {parentContexts.length > 0 && root && (
                <span className="sm-dim">· {root.title}</span>
              )}
            </>
          )}
        </div>

        <div className="sm-pill-group">
          <div className="sm-seg" role="group" aria-label="Detail level">
            {['Overview', 'Balanced', 'Detailed'].map((mode) => (
              <button
                key={mode}
                type="button"
                className={`sm-seg-btn ${zoomMode === mode ? 'active' : ''}`}
                onClick={() => setZoomMode(mode)}
              >
                {mode}
              </button>
            ))}
          </div>
          <button
            type="button"
            aria-pressed={showDrafts}
            className={`sm-chip-btn ${showDrafts ? 'active' : ''}`}
            onClick={() => setShowDrafts((v) => !v)}
          >
            Drafts
          </button>
          {!isOverview && (
            <button
              type="button"
              aria-pressed={showRelated}
              className={`sm-chip-btn ${showRelated ? 'active' : ''}`}
              onClick={() => setShowRelated((v) => !v)}
            >
              Related ({relatedNeighbors.length})
            </button>
          )}
        </div>
      </div>

      {parentContexts.length > 0 && (
        <div className="sm-parent-bar">
          <div className="sm-pill-group">
            <span className="sm-dim">Parent goals:</span>
            {parentContexts.map((p) => (
              <button
                key={p.id}
                type="button"
                className="sm-chip-btn sm-btn-xs"
                onClick={() => onZoom?.(p.id)}
              >
                ↑ {p.title}
              </button>
            ))}
          </div>
        </div>
      )}

      <div className={`sm-workspace ${inspectorOpen ? 'has-inspector' : ''}`}>
        {(!isOverview || connectedOverviewGoals.length > 0) ? (
          <SpatialCanvas
            layout={layout}
            focalKey={isOverview ? `overview:${connectedOverviewGoals.map((g) => g.id).join(',')}:${zoomMode}` : `${rootId}:${zoomMode}`}
            focusLineage={focusLineage}
            selectedEdgeId={inspectedEdge?.id || inspectedEdge?._key || null}
            pickMode={pickMode}
            canWrite={canWrite}
            onSelectEdge={handleEdgeSelect}
            onMitigateEdge={onMitigateEdge}
            onBackgroundClick={() => {
              if (!pickMode?.active && !externalInspector) setInspectorTarget(null)
            }}
            ariaLabel={isOverview ? 'Goal Mind Map' : 'Goal cascade spatial map'}
          >
            {layout.nodes.map((node) => renderSpatialNode(node))}

            {layout.stubs.map((stub) => (
              <button
                key={stub.id}
                type="button"
                className={`sm-stub ${hasFocusDimming && !focusLineage.nodeIds.has(stub.parentId) ? 'sm-dimmed' : ''}`}
                style={{
                  left: `${stub.x}px`,
                  top: `${stub.y}px`,
                  width: `${stub.w}px`,
                  height: `${stub.h}px`,
                }}
                onClick={(ev) => {
                  ev.stopPropagation()
                  setExpandedFoldGroups((prev) => {
                    const next = new Set(prev)
                    if (next.has(stub.parentId)) next.delete(stub.parentId)
                    else next.add(stub.parentId)
                    return next
                  })
                }}
              >
                {stub.label}
              </button>
            ))}
          </SpatialCanvas>
        ) : (
          <div className="sm-card" role="region" aria-label="Connected goals overview">
            <p className="sm-dim" style={{ margin: 0 }}>
              No connected goal trees yet. Place standalone goals below under a parent goal or mark them top-level to build your hierarchy.
            </p>
          </div>
        )}

        {inspectorOpen && (
          <aside className="sm-inspector" aria-label="Inspector panel">
            {externalInspector || (
              isOverview && inspectedNode && typeof onGetGoalWorkItems === 'function' ? (
                <GoalWorkBranchPanel
                  key={inspectedNode.id}
                  goal={inspectedNode}
                  canWrite={canWrite}
                  availablePeople={availablePeople}
                  mutationRev={mutationRev}
                  includeDrafts={includeDrafts}
                  onGetGoalWorkItems={onGetGoalWorkItems}
                  onOpenPerson={onOpenPerson}
                  onZoomGoal={onZoom}
                  onOpenHistory={onOpenHistory}
                  onOpenConnect={onOpenConnect}
                  onPatchEntity={onPatchEntity}
                  onLinkRelation={onLinkRelation}
                  onUnlinkRelation={onUnlinkRelation}
                  onSearch={onSearch}
                  onPromoteEntity={onPromoteEntity}
                  onRetractEntity={onRetractEntity}
                  onClose={() => setInspectorTarget(null)}
                />
              ) : inspectedNode ? (
                renderNodeInspector(inspectedNode)
              ) : inspectedEdge ? (
                renderEdgeInspector(inspectedEdge)
              ) : null
            )}
          </aside>
        )}
      </div>

      {isOverview && standaloneOverviewGoals.length > 0 && (
        <section className="sm-tray" aria-label="Standalone and unplaced goals">
          <button
            type="button"
            className="sm-tray-header"
            aria-expanded={standaloneTrayOpen}
            onClick={() => setStandaloneTrayPref(!standaloneTrayOpen)}
          >
            <span>
              {standaloneTrayOpen ? '▾' : '▸'} Standalone / Unplaced Goals ({standaloneOverviewGoals.length})
            </span>
            <span className="sm-dim" style={{ fontSize: 11.5, fontWeight: 400 }}>
              {standaloneTrayOpen ? 'Hide standalone goals' : 'Expand to organize or place'}
            </span>
          </button>

          {standaloneTrayOpen && (
            <div className="sm-tray-body">
              {canWrite && (
                <div className="sm-bulk-bar" role="region" aria-label="Bulk organize standalone goals">
                  <div className="sm-pill-group">
                    <button
                      type="button"
                      className="sm-chip-btn sm-btn-xs"
                      onClick={() => {
                        if (selectedStandaloneIds.size === standaloneOverviewGoals.length) {
                          setSelectedStandaloneIds(new Set())
                        } else {
                          setSelectedStandaloneIds(new Set(standaloneOverviewGoals.map((g) => g.id)))
                        }
                      }}
                    >
                      {selectedStandaloneIds.size === standaloneOverviewGoals.length ? 'Clear selection' : 'Select all'}
                    </button>
                    {selectedStandaloneIds.size > 0 && (
                      <span className="sm-pill accent">
                        {selectedStandaloneIds.size} selected
                      </span>
                    )}
                  </div>

                  {selectedStandaloneIds.size > 0 && (
                    <div className="sm-pill-group">
                      <select
                        className="sm-select"
                        aria-label="Target parent goal"
                        value={bulkTargetGoalId}
                        onChange={(e) => setBulkTargetGoalId(e.target.value)}
                      >
                        <option value="">Choose parent goal…</option>
                        {bulkTargetCandidates.map((cand) => (
                          <option key={cand.id} value={cand.id}>
                            {cand.title}
                          </option>
                        ))}
                      </select>
                      <button
                        type="button"
                        className="sm-btn primary sm-btn-xs"
                        disabled={busy || !bulkTargetGoalId || typeof onBulkPlaceGoals !== 'function'}
                        onClick={handleBulkPlace}
                      >
                        {(() => {
                          const targetObj = bulkTargetCandidates.find((c) => c.id === bulkTargetGoalId)
                          const n = selectedStandaloneIds.size
                          return targetObj
                            ? `Place ${n} selected under ${targetObj.title}`
                            : `Place ${n} selected`
                        })()}
                      </button>
                      <button
                        type="button"
                        className="sm-chip-btn sm-btn-xs"
                        disabled={busy || typeof onMarkTopLevelGoals !== 'function'}
                        onClick={handleMarkTopLevel}
                      >
                        Mark top-level
                      </button>
                    </div>
                  )}
                </div>
              )}

              <div className="sm-standalone-grid">
                {standaloneOverviewGoals.map((goal) => {
                  const st = statusBadgeForNode(goal)
                  const cf = confidenceBadgeForNode(goal)
                  const isChecked = selectedStandaloneIds.has(goal.id)
                  const isSelected = inspectorTarget?.type === 'node' && inspectorTarget.id === goal.id
                  return (
                    <article
                      key={goal.id}
                      aria-label={goal.title}
                      className={`sm-standalone-card ${cardToneClass(goal, false)} ${isSelected ? 'selected' : ''}`}
                      onClick={() => handleNodeClick({ ...goal, isOverviewGoal: true })}
                    >
                      <div className="sm-node-top">
                        {canWrite ? (
                          <label
                            className="sm-standalone-check"
                            onClick={(ev) => ev.stopPropagation()}
                          >
                            <input
                              type="checkbox"
                              aria-label={`Select ${goal.title}`}
                              checked={isChecked}
                              onChange={(ev) => {
                                const checked = ev.target.checked
                                setSelectedStandaloneIds((prev) => {
                                  const next = new Set(prev)
                                  if (checked) next.add(goal.id)
                                  else next.delete(goal.id)
                                  return next
                                })
                              }}
                            />
                            <span className="sm-kicker">{goal.kind_label || 'Goal'}</span>
                          </label>
                        ) : (
                          <span className="sm-kicker">{goal.kind_label || 'Goal'}</span>
                        )}

                        {typeof onZoom === 'function' && (
                          <button
                            type="button"
                            className="sm-chip-btn sm-btn-xs"
                            aria-label={`Zoom into ${goal.title}`}
                            onClick={(ev) => {
                              ev.stopPropagation()
                              onZoom(goal.id)
                            }}
                          >
                            Zoom ↗
                          </button>
                        )}
                      </div>

                      {isOverview && canWrite && typeof onPatchEntity === 'function' ? (
                        <InlineTitleEditor
                          entityId={goal.id}
                          title={goal.title}
                          canWrite={canWrite}
                          onPatchEntity={onPatchEntity}
                          headingTag="h3"
                          className="sm-node-title"
                        />
                      ) : (
                        <h3 className="sm-node-title">{goal.title}</h3>
                      )}

                      {isOverview && (
                        (Array.isArray(goal.owners) && goal.owners.length > 0)
                        || (canWrite && (typeof onLinkRelation === 'function' || typeof onUnlinkRelation === 'function'))
                      ) && (
                        <InlineOwnerEditor
                          entityId={goal.id}
                          owners={goal.owners || []}
                          canWrite={canWrite}
                          availablePeople={availablePeople}
                          onOpenPerson={onOpenPerson}
                          onSearch={onSearch}
                          onLinkRelation={onLinkRelation}
                          onUnlinkRelation={onUnlinkRelation}
                          compact
                        />
                      )}

                      <div className="sm-node-foot">
                        <div className="sm-pill-group">
                          <span className={`sm-pill ${st.tone}`}>{st.label}</span>
                          <span className={`sm-pill ${cf.tone}`}>{cf.label}</span>
                          {isOverview && (goal.open_work_count != null || goal.closed_work_count != null) && (
                            <span className="sm-pill sm-work-count-pill">
                              {Number(goal.open_work_count || 0)} open · {Number(goal.closed_work_count || 0)} done
                            </span>
                          )}
                        </div>
                        {canWrite && goal.is_draft && typeof onPromoteEntity === 'function' && (
                          <button
                            type="button"
                            className="sm-btn primary sm-btn-xs"
                            disabled={busy}
                            onClick={(ev) => {
                              ev.stopPropagation()
                              handlePromote(goal.id)
                            }}
                          >
                            Publish
                          </button>
                        )}
                      </div>
                    </article>
                  )
                })}
              </div>
            </div>
          )}
        </section>
      )}

      {!isOverview && visibleRawNodes.length === 0 && (
        <p className="sm-dim">No child initiatives or sub-goals linked at this zoom level yet.</p>
      )}
      {isOverview && visibleOverviewGoals.length === 0 && (
        <p className="sm-dim">All goals are currently hidden by the Drafts filter.</p>
      )}

      {relatedDecisions.length > 0 && (
        <section className="sm-card" aria-label="Related decisions">
          <span className="sm-kicker">Related decisions</span>
          <div className="sm-pill-group">
            {relatedDecisions.map((dec) => {
              const did = dec.decision_id || dec.id
              return (
                <button
                  key={did}
                  type="button"
                  className="sm-btn"
                  onClick={() => onOpenDecision?.(did)}
                >
                  {dec.title} →
                </button>
              )
            })}
          </div>
        </section>
      )}

      <div className="sm-legend">
        <div className="sm-legend-items">
          <span className="sm-leg-item">
            <span className="sm-leg-line" style={{ background: '#06b6d4' }} />
            Active link
          </span>
          <span className="sm-leg-item">
            <span className="sm-leg-line" style={{ background: '#4ade80' }} />
            On target / Delivered
          </span>
          <span className="sm-leg-item">
            <span className="sm-leg-dash" />
            Caveat / Draft / Related
          </span>
        </div>
        <span>Click any card to inspect &amp; edit · Click any edge pill to inspect · Drag canvas to pan</span>
      </div>
    </div>
  )
}
