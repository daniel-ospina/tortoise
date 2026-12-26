import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { measurementBadgeForNode, sanitizeDisplayText, statusBadgeForNode } from './vocabulary.js'
import {
  barGeometryForSchedule,
  buildTimelineTicks,
  computeDependencyPath,
  computeTimelineBounds,
  formatScheduleWindow,
  formatWorkProgress,
  groupTimelineItems,
  isGoalEntity,
  nodeBranchKey,
  parseIsoDayMs,
  scheduleSourceLabel,
  toDateInputValue,
} from './workScheduleHelpers.js'

const TRACK_WIDTH = 720
const LANE_HEADER_HEIGHT = 28
const ROW_HEIGHT = 50
const HEADER_HEIGHT = 54

function matchesTimelineFilter(item, qLower) {
  if (!qLower) return true
  const ownerText = Array.isArray(item?.owners)
    ? item.owners.map((o) => o?.title || '').join(' ')
    : ''
  const agentText = Array.isArray(item?.delegated_agents)
    ? item.delegated_agents.map((a) => a?.title || '').join(' ')
    : ''
  const groupText = Array.isArray(item?.parent_groups)
    ? item.parent_groups.map((g) => g?.title || '').join(' ')
    : ''
  const cycleText = item?.schedule?.planning_cycle?.title || ''
  const hay = `${item?.title || ''} ${item?.kind_label || ''} ${ownerText} ${agentText} ${groupText} ${cycleText}`.toLowerCase()
  return hay.includes(qLower)
}

export function WorkTimelineView({
  workData = null,
  focusedItem = null,
  focusedItemId = null,
  groupBy = 'goal',
  loading = false,
  loadingMoreScheduled = false,
  loadingMoreUnscheduled = false,
  canWrite = false,
  externalInspector = null,
  onChangeGroupBy = null,
  onLoadMoreScheduled = null,
  onLoadMoreUnscheduled = null,
  onSelectItem = null,
  onOpenGoal = null,
  onOpenEntity = null,
  onOpenHistory = null,
  onOpenConnect = null,
  onPatchEntity = null,
  onPromoteEntity = null,
  onRetractEntity = null,
}) {
  const [quickFilter, setQuickFilter] = useState('')
  const [unscheduledOpen, setUnscheduledOpen] = useState(false)
  const [selectedKey, setSelectedKey] = useState(focusedItemId || null)
  const [hoveredId, setHoveredId] = useState(null)
  const trackColRef = useRef(null)
  const [trackWidth, setTrackWidth] = useState(TRACK_WIDTH)

  const [editingKey, setEditingKey] = useState(null)
  const [editTitle, setEditTitle] = useState('')
  const [editingScheduleKey, setEditingScheduleKey] = useState(null)
  const [initialSchedule, setInitialSchedule] = useState(null)
  const [scheduleFrom, setScheduleFrom] = useState('')
  const [scheduleTo, setScheduleTo] = useState('')
  const [scheduleFromDirty, setScheduleFromDirty] = useState(false)
  const [scheduleToDirty, setScheduleToDirty] = useState(false)
  const [clearFromIntent, setClearFromIntent] = useState(false)
  const [clearToIntent, setClearToIntent] = useState(false)
  const [fromInputKey, setFromInputKey] = useState(0)
  const [toInputKey, setToInputKey] = useState(0)
  const [scheduleError, setScheduleError] = useState('')
  const fromInputRef = useRef(null)
  const toInputRef = useRef(null)
  const [confirmRetractKey, setConfirmRetractKey] = useState(null)
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState('')

  useEffect(() => {
    if (!canWrite) {
      setEditingKey(null)
      setEditingScheduleKey(null)
      setConfirmRetractKey(null)
      setScheduleError('')
    }
  }, [canWrite])

  const scheduledItems = useMemo(
    () => (Array.isArray(workData?.items) ? workData.items : []),
    [workData?.items],
  )
  const unscheduled = workData?.unscheduled || null
  const unscheduledItems = useMemo(
    () => (Array.isArray(unscheduled?.items) ? unscheduled.items : []),
    [unscheduled?.items],
  )
  const planningCycles = useMemo(
    () => (Array.isArray(workData?.planning_cycles) ? workData.planning_cycles : []),
    [workData?.planning_cycles],
  )
  const dependencies = useMemo(
    () => (Array.isArray(workData?.dependencies) ? workData.dependencies : []),
    [workData?.dependencies],
  )

  const totalScheduled = Number(workData?.total_scheduled ?? scheduledItems.length)
  const unscheduledTotal = Number(unscheduled?.total_count ?? unscheduledItems.length)
  const unscheduledLabel = sanitizeDisplayText(
    unscheduled?.label || 'Unscheduled / No target date',
    'Unscheduled / No target date',
  )

  useEffect(() => {
    if (focusedItemId && unscheduledItems.some((u) => u?.id === focusedItemId)) {
      setUnscheduledOpen(true)
    }
  }, [focusedItemId, unscheduledItems])

  const { allNodesByKey, firstNodeById } = useMemo(() => {
    const byKey = new Map()
    const byId = new Map()
    const register = (node) => {
      if (!node?.id) return
      const key = nodeBranchKey(node.id, node.layer)
      byKey.set(key, node)
      if (!byId.has(node.id)) byId.set(node.id, node)
    }
    for (const item of scheduledItems) register(item)
    for (const item of unscheduledItems) register(item)
    if (focusedItem?.id) {
      const fKey = nodeBranchKey(focusedItem.id, focusedItem.layer)
      if (!byKey.has(fKey)) byKey.set(fKey, focusedItem)
      if (!byId.has(focusedItem.id)) byId.set(focusedItem.id, focusedItem)
    }
    return { allNodesByKey: byKey, firstNodeById: byId }
  }, [scheduledItems, unscheduledItems, focusedItem])

  useEffect(() => {
    if (!focusedItemId) {
      setSelectedKey(null)
      return
    }
    setSelectedKey((prev) => {
      if (prev && allNodesByKey.get(prev)?.id === focusedItemId) return prev
      const match = firstNodeById.get(focusedItemId)
      return match ? nodeBranchKey(match.id, match.layer) : focusedItemId
    })
  }, [focusedItemId, allNodesByKey, firstNodeById])

  const qLower = quickFilter.trim().toLowerCase()
  const filteredScheduled = useMemo(
    () => scheduledItems.filter((item) => matchesTimelineFilter(item, qLower)),
    [scheduledItems, qLower],
  )
  const filteredUnscheduled = useMemo(
    () => unscheduledItems.filter((item) => matchesTimelineFilter(item, qLower)),
    [unscheduledItems, qLower],
  )

  const bounds = useMemo(
    () => computeTimelineBounds(filteredScheduled.length > 0 ? filteredScheduled : scheduledItems, planningCycles),
    [filteredScheduled, scheduledItems, planningCycles],
  )
  const ticks = useMemo(
    () => buildTimelineTicks(bounds.startMs, bounds.endMs, 6),
    [bounds.startMs, bounds.endMs],
  )

  const todayPct = useMemo(() => {
    const now = Date.now()
    if (now < bounds.startMs || now > bounds.endMs) return null
    return ((now - bounds.startMs) / bounds.spanMs) * 100
  }, [bounds.startMs, bounds.endMs, bounds.spanMs])

  const cycleBands = useMemo(() => {
    const out = []
    for (const cyc of planningCycles) {
      const geo = barGeometryForSchedule(
        { valid_from: cyc.valid_from, valid_to: cyc.valid_to },
        bounds.startMs,
        bounds.endMs,
        trackWidth,
      )
      if (!geo || geo.isMilestone) continue
      out.push({
        id: cyc.id,
        title: sanitizeDisplayText(cyc.title || cyc.id, 'Planning cycle'),
        window: formatScheduleWindow(cyc),
        leftPct: geo.leftPct,
        widthPct: geo.widthPct,
      })
    }
    return out
  }, [planningCycles, bounds.startMs, bounds.endMs, trackWidth])

  const swimlanes = useMemo(
    () => groupTimelineItems(filteredScheduled, groupBy),
    [filteredScheduled, groupBy],
  )

  const { rowLayout, totalBodyHeight, barCoordsById } = useMemo(() => {
    const rows = []
    const coords = new Map()
    let y = 0
    for (const lane of swimlanes) {
      rows.push({ type: 'lane', key: `lane:${lane.key}`, lane, top: y, height: LANE_HEADER_HEIGHT })
      y += LANE_HEADER_HEIGHT
      for (const item of lane.items) {
        const geo = barGeometryForSchedule(item.schedule, bounds.startMs, bounds.endMs, trackWidth)
        const centerY = y + ROW_HEIGHT / 2
        if (item?.id && geo) {
          coords.set(item.id, { ...geo, centerY, item })
        }
        rows.push({ type: 'item', key: `row:${nodeBranchKey(item.id, item.layer)}`, item, geo, top: y, height: ROW_HEIGHT })
        y += ROW_HEIGHT
      }
    }
    return { rowLayout: rows, totalBodyHeight: Math.max(ROW_HEIGHT, y), barCoordsById: coords }
  }, [swimlanes, bounds.startMs, bounds.endMs, trackWidth])

  const hasTimelineGrid = rowLayout.length > 0
  useEffect(() => {
    if (!hasTimelineGrid) return undefined
    const el = trackColRef.current
    if (!el) return undefined
    const measure = () => {
      const w = Math.round(el.clientWidth || el.getBoundingClientRect?.().width || 0)
      if (w >= 120) {
        setTrackWidth((prev) => (prev === w ? prev : w))
      }
    }
    measure()
    let observer = null
    if (typeof ResizeObserver === 'function') {
      observer = new ResizeObserver(measure)
      observer.observe(el)
    }
    window.addEventListener('resize', measure)
    return () => {
      if (observer) observer.disconnect()
      window.removeEventListener('resize', measure)
    }
  }, [hasTimelineGrid])

  const visibleDependencies = useMemo(() => {
    const out = []
    for (const dep of dependencies) {
      const blockerId = dep?.blocker_id
      const blockedId = dep?.blocked_id
      if (!blockerId || !blockedId || blockerId === blockedId) continue
      const from = barCoordsById.get(blockerId)
      const to = barCoordsById.get(blockedId)
      if (!from || !to) continue
      const x1 = from.isMilestone ? from.xEnd + 6 : from.xEnd
      const x2 = to.isMilestone ? to.xStart - 6 : to.xStart
      const d = computeDependencyPath(x1, from.centerY, x2, to.centerY)
      const blockerTitle = sanitizeDisplayText(from.item?.title || blockerId, blockerId)
      const blockedTitle = sanitizeDisplayText(to.item?.title || blockedId, blockedId)
      out.push({
        key: `${blockerId}->${blockedId}:${dep.predicate || 'blocks'}`,
        blockerId,
        blockedId,
        predicate: dep.predicate || 'blocks',
        displayLabel: sanitizeDisplayText(dep.display_label || 'Blocks', 'Blocks'),
        path: d,
        title: `${blockerTitle} blocks ${blockedTitle}`,
      })
    }
    return out
  }, [dependencies, barCoordsById])

  const inspectedNode = selectedKey
    ? allNodesByKey.get(selectedKey) || firstNodeById.get(selectedKey) || null
    : null
  const activeHighlightId = hoveredId || inspectedNode?.id || null

  const openScheduleEditor = useCallback((node) => {
    if (!canWrite || typeof onPatchEntity !== 'function' || !node?.id) return
    const sched = node.schedule || null
    const isInherited = sched?.source === 'cycle_inherited'
    const rawFrom = sched?.own_valid_from !== undefined
      ? (sched.own_valid_from || '')
      : (isInherited ? '' : (sched?.valid_from || ''))
    const rawTo = sched?.own_valid_to !== undefined
      ? (sched.own_valid_to || '')
      : (isInherited ? '' : (sched?.valid_to || ''))
    const fromDate = toDateInputValue(rawFrom)
    const toDate = toDateInputValue(rawTo)
    setEditingScheduleKey(nodeBranchKey(node.id, node.layer))
    setInitialSchedule({ fromDate, toDate, rawFrom, rawTo, isInherited })
    setScheduleFrom(fromDate)
    setScheduleTo(toDate)
    setScheduleFromDirty(false)
    setScheduleToDirty(false)
    setClearFromIntent(false)
    setClearToIntent(false)
    setScheduleError('')
  }, [canWrite, onPatchEntity])

  const handleSelectRow = useCallback(
    (node, { editDates = false } = {}) => {
      if (!node?.id) return
      setEditingKey(null)
      setConfirmRetractKey(null)
      setActionError('')
      setSelectedKey(nodeBranchKey(node.id, node.layer))
      onSelectItem?.(node.id)
      if (editDates) {
        openScheduleEditor(node)
      } else {
        setEditingScheduleKey(null)
        setScheduleError('')
      }
    },
    [onSelectItem, openScheduleEditor],
  )

  const handleSaveRename = async (node) => {
    if (!canWrite || !node?.id || !editTitle.trim() || typeof onPatchEntity !== 'function') return
    setBusy(true)
    setActionError('')
    try {
      await onPatchEntity(node.id, {
        name: editTitle.trim(),
        title: editTitle.trim(),
        ...(node.layer ? { layer: node.layer } : {}),
      })
      setEditingKey(null)
    } catch (err) {
      setActionError(err?.message || 'Could not rename item.')
    } finally {
      setBusy(false)
    }
  }

  const handleSaveSchedule = async (node, { clear = false } = {}) => {
    if (!canWrite || typeof onPatchEntity !== 'function' || !node?.id) return
    const layerProp = node.layer ? { layer: node.layer } : {}
    let patch
    if (clear) {
      patch = { validFrom: '', validTo: '', ...layerProp }
    } else {
      if (fromInputRef.current?.validity?.badInput) {
        setScheduleError('Enter a valid start date (YYYY-MM-DD).')
        return
      }
      if (toInputRef.current?.validity?.badInput) {
        setScheduleError('Enter a valid target / end date (YYYY-MM-DD).')
        return
      }
      patch = {}
      const trimAscii = (s) => s.replace(/^[ \t\r\n]+|[ \t\r\n]+$/g, '')
      const nextFrom = trimAscii(scheduleFrom)
      const nextTo = trimAscii(scheduleTo)
      const initFrom = initialSchedule?.fromDate ?? ''
      const initTo = initialSchedule?.toDate ?? ''
      if (scheduleFromDirty) {
        if (nextFrom !== '' && parseIsoDayMs(nextFrom, { isEnd: false }) === null) {
          setScheduleError('Enter a valid start date (YYYY-MM-DD).')
          return
        }
        if (nextFrom === '' && initFrom !== '' && !clearFromIntent) {
          setScheduleError('Enter a valid start date (YYYY-MM-DD), or use "Clear start" / "Clear dates" to remove it.')
          return
        }
        if (nextFrom !== initFrom) {
          patch.validFrom = nextFrom
        }
      }
      if (scheduleToDirty) {
        if (nextTo !== '' && parseIsoDayMs(nextTo, { isEnd: true }) === null) {
          setScheduleError('Enter a valid target / end date (YYYY-MM-DD).')
          return
        }
        if (nextTo === '' && initTo !== '' && !clearToIntent) {
          setScheduleError('Enter a valid target / end date (YYYY-MM-DD), or use "Clear end" / "Clear dates" to remove it.')
          return
        }
        if (nextTo !== initTo) {
          patch.validTo = nextTo
        }
      }
      if (Object.keys(patch).length === 0) {
        setEditingScheduleKey(null)
        setScheduleError('')
        return
      }
      const effFrom = 'validFrom' in patch ? patch.validFrom : (initialSchedule?.rawFrom || '')
      const effTo = 'validTo' in patch ? patch.validTo : (initialSchedule?.rawTo || '')
      const effFromMs = effFrom ? parseIsoDayMs(effFrom, { isEnd: false }) : null
      const effToMs = effTo ? parseIsoDayMs(effTo, { isEnd: true }) : null
      if (effFromMs !== null && effToMs !== null && effFromMs > effToMs) {
        setScheduleError('Start date must be on or before target date.')
        return
      }
      patch = { ...patch, ...layerProp }
    }
    setBusy(true)
    setScheduleError('')
    setActionError('')
    try {
      await onPatchEntity(node.id, patch)
      setEditingScheduleKey(null)
      setScheduleFromDirty(false)
      setScheduleToDirty(false)
      setClearFromIntent(false)
      setClearToIntent(false)
    } catch (err) {
      setScheduleError(err?.message || 'Could not save dates.')
    } finally {
      setBusy(false)
    }
  }

  const handlePromote = async (node) => {
    if (!canWrite || typeof onPromoteEntity !== 'function' || !node?.id) return
    setBusy(true)
    setActionError('')
    try {
      await onPromoteEntity(node.id, node.layer ? { layer: node.layer } : {})
    } catch (err) {
      setActionError(err?.message || 'Could not publish draft.')
    } finally {
      setBusy(false)
    }
  }

  const handleRetract = async (node) => {
    if (!canWrite || typeof onRetractEntity !== 'function' || !node?.id) return
    setBusy(true)
    setActionError('')
    try {
      await onRetractEntity(node.id, node.layer ? { layer: node.layer } : {})
      setConfirmRetractKey(null)
      setSelectedKey(null)
    } catch (err) {
      setActionError(err?.message || 'Could not retract item.')
    } finally {
      setBusy(false)
    }
  }

  const inspectorOpen = Boolean(externalInspector || inspectedNode)

  const incidentDeps = useMemo(() => {
    if (!inspectedNode?.id) return { blocks: [], blockedBy: [] }
    const blocks = []
    const blockedBy = []
    for (const dep of dependencies) {
      if (dep.blocker_id === inspectedNode.id && dep.blocked_id) {
        const peer = firstNodeById.get(dep.blocked_id)
        if (peer) blocks.push({ id: dep.blocked_id, peer })
      } else if (dep.blocked_id === inspectedNode.id && dep.blocker_id) {
        const peer = firstNodeById.get(dep.blocker_id)
        if (peer) blockedBy.push({ id: dep.blocker_id, peer })
      }
    }
    return { blocks, blockedBy }
  }, [inspectedNode?.id, dependencies, firstNodeById])

  function renderInspector(node) {
    const st = statusBadgeForNode(node)
    const goalBadge = isGoalEntity(node) && node.measurement_status
      ? measurementBadgeForNode(node)
      : null
    const progress = formatWorkProgress(node.work_progress)
    const owners = Array.isArray(node.owners) ? node.owners : []
    const delegatedAgents = Array.isArray(node.delegated_agents) ? node.delegated_agents : []
    const sched = node.schedule || null
    const schedWindow = formatScheduleWindow(sched)
    const drift = sched?.drift_advisory || null
    const cleanTitle = sanitizeDisplayText(node.title || node.id, 'Untitled')
    const kindLabel = sanitizeDisplayText(node.kind_label || 'Work item', 'Work item')
    const nodeKey = nodeBranchKey(node.id, node.layer)
    const hasOwnSchedule = Boolean(
      sched?.own_valid_from ||
        sched?.own_valid_to ||
        (sched?.source !== 'cycle_inherited' && (sched?.valid_from || sched?.valid_to)),
    )

    return (
      <div className="sm-root" aria-label="Selected work item details">
        <div className="sm-card-header">
          <div style={{ flex: 1, minWidth: 0 }}>
            <span className="sm-kicker">{kindLabel}</span>
            {canWrite && typeof onPatchEntity === 'function' && editingKey === nodeKey ? (
              <div className="sm-pill-group" style={{ marginTop: 6 }}>
                <input
                  className="sm-input"
                  style={{ flex: 1, minWidth: 140 }}
                  aria-label="Edit work item title"
                  value={editTitle}
                  onChange={(e) => setEditTitle(e.target.value)}
                />
                <button
                  type="button"
                  className="sm-btn primary"
                  disabled={busy}
                  onClick={() => handleSaveRename(node)}
                >
                  Save
                </button>
                <button type="button" className="sm-btn" onClick={() => setEditingKey(null)}>
                  Cancel
                </button>
              </div>
            ) : (
              <h3 className="sm-card-title">{cleanTitle}</h3>
            )}
          </div>
          <button
            type="button"
            className="sm-chip-btn sm-btn-xs"
            aria-label="Close inspector"
            onClick={() => {
              setSelectedKey(null)
              setEditingScheduleKey(null)
              onSelectItem?.(null)
            }}
          >
            Close
          </button>
        </div>

        <div className="sm-pill-group">
          <span className={`sm-pill ${st.tone}`}>Status: {st.label}</span>
          {goalBadge && (
            <span className={`sm-pill ${goalBadge.tone}`}>Goal: {goalBadge.label}</span>
          )}
          {progress && (
            <span className="sm-pill accent">Work progress: {progress.label}</span>
          )}
        </div>

        {node.description && <p className="sm-dim">{node.description}</p>}

        <div className="sm-inspector-section">
          <span className="sm-kicker">Schedule</span>
          {schedWindow ? (
            <div className="sm-pill-group">
              <span className="sm-pill dim">{schedWindow}</span>
              <span className="sm-pill dim">{scheduleSourceLabel(sched?.source)}</span>
            </div>
          ) : (
            <span className="sm-dim" style={{ fontSize: 12 }}>No dates set</span>
          )}
          {sched?.planning_cycle?.id && (
            <div className="sm-pill-group">
              <button
                type="button"
                className="sm-owner-chip"
                onClick={() => onOpenEntity?.(sched.planning_cycle.id)}
              >
                Cycle: {sanitizeDisplayText(sched.planning_cycle.title || sched.planning_cycle.id, 'Planning cycle')}
              </button>
            </div>
          )}
          {drift && (
            <div className="sm-drift-advisory-box" role="note">
              <strong className="sm-drift-advisory-title">Outside planning cycle (advisory)</strong>
              <span>{sanitizeDisplayText(drift.message, 'Dates fall outside the assigned planning cycle.')}</span>
            </div>
          )}
          {canWrite && typeof onPatchEntity === 'function' && editingScheduleKey === nodeKey ? (
            <div className="sm-schedule-form">
              {sched?.planning_cycle?.title && sched?.source === 'cycle_inherited' && (
                <p className="sm-dim" style={{ margin: 0, fontSize: 11.5 }}>
                  Inherited from {sanitizeDisplayText(sched.planning_cycle.title, 'planning cycle')}
                  {schedWindow ? `: ${schedWindow}` : ''}. Leave blank to keep inheriting.
                </p>
              )}
              <label className="sm-field">
                <span>Start date</span>
                <div className="sm-pill-group">
                  <input
                    key={`from-${fromInputKey}`}
                    ref={fromInputRef}
                    type="date"
                    className="sm-input"
                    aria-label="Start date"
                    value={scheduleFrom}
                    onInput={() => {
                      setClearFromIntent(false)
                      if (scheduleError) setScheduleError('')
                    }}
                    onChange={(e) => {
                      const val = e.target.value
                      setScheduleFrom(val)
                      setScheduleFromDirty(true)
                      setClearFromIntent(false)
                      if (scheduleError) setScheduleError('')
                    }}
                  />
                  {initialSchedule?.fromDate && !clearFromIntent && (
                    <button
                      type="button"
                      className="sm-chip-btn sm-btn-xs"
                      disabled={busy}
                      onClick={() => {
                        setScheduleFrom('')
                        setScheduleFromDirty(true)
                        setClearFromIntent(true)
                        setFromInputKey((k) => k + 1)
                        setScheduleError('')
                      }}
                    >
                      Clear start
                    </button>
                  )}
                </div>
              </label>
              <label className="sm-field">
                <span>Target / end date</span>
                <div className="sm-pill-group">
                  <input
                    key={`to-${toInputKey}`}
                    ref={toInputRef}
                    type="date"
                    className="sm-input"
                    aria-label="Target / end date"
                    value={scheduleTo}
                    onInput={() => {
                      setClearToIntent(false)
                      if (scheduleError) setScheduleError('')
                    }}
                    onChange={(e) => {
                      const val = e.target.value
                      setScheduleTo(val)
                      setScheduleToDirty(true)
                      setClearToIntent(false)
                      if (scheduleError) setScheduleError('')
                    }}
                  />
                  {initialSchedule?.toDate && !clearToIntent && (
                    <button
                      type="button"
                      className="sm-chip-btn sm-btn-xs"
                      disabled={busy}
                      onClick={() => {
                        setScheduleTo('')
                        setScheduleToDirty(true)
                        setClearToIntent(true)
                        setToInputKey((k) => k + 1)
                        setScheduleError('')
                      }}
                    >
                      Clear end
                    </button>
                  )}
                </div>
              </label>
              {scheduleError && (
                <p className="sm-field-error" role="alert">{scheduleError}</p>
              )}
              <div className="sm-pill-group">
                <button
                  type="button"
                  className="sm-btn primary"
                  disabled={busy}
                  onClick={() => handleSaveSchedule(node)}
                >
                  Save dates
                </button>
                {hasOwnSchedule && (
                  <button
                    type="button"
                    className="sm-chip-btn"
                    disabled={busy}
                    onClick={() => handleSaveSchedule(node, { clear: true })}
                  >
                    Clear dates
                  </button>
                )}
                <button
                  type="button"
                  className="sm-btn"
                  onClick={() => {
                    setEditingScheduleKey(null)
                    setScheduleError('')
                  }}
                >
                  Cancel
                </button>
              </div>
            </div>
          ) : (
            canWrite && typeof onPatchEntity === 'function' && (
              <div>
                <button
                  type="button"
                  className="sm-chip-btn sm-btn-xs"
                  onClick={() => openScheduleEditor(node)}
                >
                  {schedWindow ? 'Edit dates' : 'Set dates'}
                </button>
              </div>
            )
          )}
        </div>

        {(incidentDeps.blocks.length > 0 || incidentDeps.blockedBy.length > 0) && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Dependencies</span>
            {incidentDeps.blocks.length > 0 && (
              <div className="sm-pill-group">
                <span className="sm-dim" style={{ fontSize: 11.5 }}>Blocks:</span>
                {incidentDeps.blocks.map((d) => (
                  <button
                    key={`blk-${d.id}`}
                    type="button"
                    className="sm-owner-chip"
                    onClick={() => handleSelectRow(d.peer || { id: d.id })}
                  >
                    {sanitizeDisplayText(d.peer?.title || d.id, d.id)}
                  </button>
                ))}
              </div>
            )}
            {incidentDeps.blockedBy.length > 0 && (
              <div className="sm-pill-group">
                <span className="sm-dim" style={{ fontSize: 11.5 }}>Blocked by:</span>
                {incidentDeps.blockedBy.map((d) => (
                  <button
                    key={`by-${d.id}`}
                    type="button"
                    className="sm-owner-chip"
                    onClick={() => handleSelectRow(d.peer || { id: d.id })}
                  >
                    {sanitizeDisplayText(d.peer?.title || d.id, d.id)}
                  </button>
                ))}
              </div>
            )}
          </div>
        )}

        {owners.length > 0 && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Owners / Teams ({owners.length})</span>
            <div className="sm-pill-group">
              {owners.map((o) => (
                <button
                  key={o.id}
                  type="button"
                  className="sm-owner-chip"
                  onClick={() => onOpenEntity?.(o.id)}
                >
                  {sanitizeDisplayText(o.title || o.id, 'Owner')}
                </button>
              ))}
            </div>
          </div>
        )}

        {delegatedAgents.length > 0 && (
          <div className="sm-inspector-section">
            <span className="sm-kicker">Delegated AI agents ({delegatedAgents.length})</span>
            <div className="sm-pill-group">
              {delegatedAgents.map((agent) => (
                <button
                  key={agent.id}
                  type="button"
                  className="sm-owner-chip"
                  onClick={() => onOpenEntity?.(agent.id)}
                >
                  AI: {sanitizeDisplayText(agent.title || agent.id, 'Agent')}
                </button>
              ))}
            </div>
          </div>
        )}

        <div className="sm-pill-group">
          {isGoalEntity(node) && typeof onOpenGoal === 'function' && (
            <button type="button" className="sm-btn primary" onClick={() => onOpenGoal(node.id)}>
              Open in Goals →
            </button>
          )}
          {typeof onOpenEntity === 'function' && (
            <button type="button" className="sm-chip-btn" onClick={() => onOpenEntity(node.id)}>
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
          {canWrite && typeof onPatchEntity === 'function' && editingKey !== nodeKey && (
            <button
              type="button"
              className="sm-chip-btn"
              onClick={() => {
                setEditingKey(nodeKey)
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
              onClick={() => handlePromote(node)}
            >
              Publish
            </button>
          )}
          {canWrite && typeof onRetractEntity === 'function' && (
            confirmRetractKey === nodeKey ? (
              <button
                type="button"
                className="sm-btn danger"
                disabled={busy}
                onClick={() => handleRetract(node)}
              >
                Confirm retract
              </button>
            ) : (
              <button
                type="button"
                className="sm-chip-btn"
                onClick={() => setConfirmRetractKey(nodeKey)}
              >
                Retract
              </button>
            )
          )}
        </div>
      </div>
    )
  }

  const scheduledRemaining = Math.max(0, totalScheduled - scheduledItems.length)
  const unscheduledRemaining = Math.max(0, unscheduledTotal - unscheduledItems.length)

  return (
    <div className="sm-root sm-work-shell" aria-label="Work Timeline">
      {!canWrite && (
        <div className="sm-banner" role="status">
          <span>Read-only view — date changes and linking require a contributor or owner role.</span>
        </div>
      )}
      {actionError && (
        <div className="sm-banner error" role="alert">
          <span>{actionError}</span>
          <button type="button" className="sm-chip-btn" onClick={() => setActionError('')}>Dismiss</button>
        </div>
      )}

      <div className="sm-toolbar">
        <div className="sm-pill-group">
          <div className="sm-seg" role="group" aria-label="Group timeline by">
            <button
              type="button"
              className={`sm-seg-btn ${groupBy === 'goal' ? 'active' : ''}`}
              aria-pressed={groupBy === 'goal'}
              onClick={() => onChangeGroupBy?.('goal')}
            >
              Group by Goal
            </button>
            <button
              type="button"
              className={`sm-seg-btn ${groupBy === 'feature' ? 'active' : ''}`}
              aria-pressed={groupBy === 'feature'}
              onClick={() => onChangeGroupBy?.('feature')}
            >
              Group by Feature
            </button>
            <button
              type="button"
              className={`sm-seg-btn ${groupBy === 'owner' ? 'active' : ''}`}
              aria-pressed={groupBy === 'owner'}
              onClick={() => onChangeGroupBy?.('owner')}
            >
              Group by Role / Owner
            </button>
          </div>
          <span className="sm-dim" style={{ fontSize: 12 }}>
            {totalScheduled} scheduled · {unscheduledTotal} unscheduled
            {visibleDependencies.length > 0 ? ` · ${visibleDependencies.length} dependencies` : ''}
          </span>
        </div>

        <div className="sm-pill-group">
          <input
            type="search"
            className="sm-input"
            style={{ width: 220 }}
            aria-label="Filter visible timeline items"
            placeholder="Quick filter timeline…"
            value={quickFilter}
            onChange={(e) => setQuickFilter(e.target.value)}
          />
        </div>
      </div>

      <div className={`sm-workspace ${inspectorOpen ? 'has-inspector' : ''}`}>
        <div className="sm-work-shell">
          {loading && scheduledItems.length === 0 && unscheduledItems.length === 0 ? (
            <div className="sm-card sm-loading-card" role="status" aria-live="polite">
              <span className="sm-spinner" aria-hidden="true" />
              <span>Loading timeline…</span>
            </div>
          ) : rowLayout.length > 0 ? (
            <div className="sm-timeline-scroll" role="region" aria-label="Schedule timeline">
              <div className="sm-timeline-grid">
                <div className="sm-timeline-labels-col">
                  <div className="sm-timeline-label-header" style={{ height: `${HEADER_HEIGHT}px` }}>
                    Item / Lane
                  </div>
                  {rowLayout.map((row) => {
                    if (row.type === 'lane') {
                      const laneGoalBadge =
                        groupBy === 'goal' && row.lane.measurementStatus
                          ? measurementBadgeForNode({ measurement_status: row.lane.measurementStatus })
                          : null
                      return (
                        <div
                          key={row.key}
                          className="sm-timeline-lane-label"
                          style={{ height: `${row.height}px` }}
                        >
                          <span className="sm-kicker">{sanitizeDisplayText(row.lane.title, 'Lane')}</span>
                          {laneGoalBadge && (
                            <span className={`sm-pill ${laneGoalBadge.tone}`}>{laneGoalBadge.label}</span>
                          )}
                          {row.lane.isAgent && <span className="sm-pill accent">AI agent</span>}
                          <span className="sm-dim" style={{ fontSize: 11 }}>({row.lane.items.length})</span>
                        </div>
                      )
                    }
                    const { item } = row
                    const isSelected = selectedKey === nodeBranchKey(item.id, item.layer)
                    const cleanTitle = sanitizeDisplayText(item.title || item.id, 'Untitled')
                    const kindLabel = sanitizeDisplayText(item.kind_label || 'Work item', 'Work item')
                    const progress = formatWorkProgress(item.work_progress)
                    const goalBadge = isGoalEntity(item) && item.measurement_status
                      ? measurementBadgeForNode(item)
                      : null
                    const drift = item.schedule?.drift_advisory || null
                    return (
                      <div
                        key={row.key}
                        role="button"
                        tabIndex={0}
                        aria-selected={isSelected}
                        className={`sm-timeline-row-label ${isSelected ? 'selected' : ''}`}
                        style={{ height: `${row.height}px` }}
                        onClick={() => handleSelectRow(item)}
                        onMouseEnter={() => setHoveredId(item.id)}
                        onMouseLeave={() => setHoveredId((prev) => (prev === item.id ? null : prev))}
                        onKeyDown={(ev) => {
                          if (ev.key === 'Enter' || ev.key === ' ') {
                            ev.preventDefault()
                            handleSelectRow(item)
                          }
                        }}
                      >
                        <div className="sm-timeline-row-title-line">
                          <span className="sm-pill dim">{kindLabel}</span>
                          <span className="sm-work-title">{cleanTitle}</span>
                        </div>
                        <div className="sm-timeline-row-meta">
                          {progress && <span className="sm-pill dim">{progress.label}</span>}
                          {goalBadge && <span className={`sm-pill ${goalBadge.tone}`}>{goalBadge.label}</span>}
                          {drift && (
                            <span
                              className="sm-pill warn sm-drift-pill"
                              title={sanitizeDisplayText(drift.message, 'Outside planning cycle')}
                            >
                              Outside cycle
                            </span>
                          )}
                        </div>
                      </div>
                    )
                  })}
                </div>

                <div ref={trackColRef} className="sm-timeline-track-col">
                  <div className="sm-timeline-axis-header" style={{ height: `${HEADER_HEIGHT}px` }}>
                    <div className="sm-timeline-cycles-row">
                      {cycleBands.map((band) => (
                        <div
                          key={band.id}
                          className="sm-timeline-cycle-band"
                          style={{ left: `${band.leftPct}%`, width: `${band.widthPct}%` }}
                          title={`${band.title}${band.window ? ` (${band.window})` : ''}`}
                        >
                          <span className="sm-timeline-cycle-label">
                            {band.title}
                            {band.window ? ` · ${band.window}` : ''}
                          </span>
                        </div>
                      ))}
                    </div>
                    <div className="sm-timeline-ticks-row">
                      {ticks.map((tick) => (
                        <span
                          key={tick.ms}
                          className="sm-timeline-tick"
                          style={{ left: `${tick.pct}%` }}
                        >
                          {tick.label}
                        </span>
                      ))}
                    </div>
                  </div>

                  <div className="sm-timeline-body" style={{ height: `${totalBodyHeight}px` }}>
                    {cycleBands.map((band) => (
                      <div
                        key={`bg-${band.id}`}
                        className="sm-timeline-cycle-backdrop"
                        style={{ left: `${band.leftPct}%`, width: `${band.widthPct}%` }}
                        aria-hidden="true"
                      />
                    ))}

                    {ticks.map((tick) => (
                      <div
                        key={`grid-${tick.ms}`}
                        className="sm-timeline-gridline"
                        style={{ left: `${tick.pct}%` }}
                        aria-hidden="true"
                      />
                    ))}

                    {todayPct !== null && (
                      <div
                        className="sm-timeline-today-line"
                        style={{ left: `${todayPct}%` }}
                        title="Today"
                        aria-hidden="true"
                      />
                    )}

                    {rowLayout.map((row) => (
                      <div
                        key={`track-${row.key}`}
                        className={`sm-timeline-track-row ${row.type === 'lane' ? 'is-lane' : ''} ${row.item && selectedKey === nodeBranchKey(row.item.id, row.item.layer) ? 'selected' : ''}`}
                        style={{ top: `${row.top}px`, height: `${row.height}px` }}
                      />
                    ))}

                    {visibleDependencies.length > 0 && (
                      <svg
                        className="sm-timeline-deps-svg"
                        width={trackWidth}
                        height={totalBodyHeight}
                        viewBox={`0 0 ${trackWidth} ${totalBodyHeight}`}
                        aria-label="Dependency links"
                      >
                        <defs>
                          <marker
                            id="sm-dep-arrow"
                            viewBox="0 0 10 10"
                            refX="8"
                            refY="5"
                            markerWidth="6"
                            markerHeight="6"
                            orient="auto-start-reverse"
                          >
                            <path d="M 0 1 L 10 5 L 0 9 z" className="sm-timeline-dep-marker" />
                          </marker>
                          <marker
                            id="sm-dep-arrow-hi"
                            viewBox="0 0 10 10"
                            refX="8"
                            refY="5"
                            markerWidth="6"
                            markerHeight="6"
                            orient="auto-start-reverse"
                          >
                            <path d="M 0 1 L 10 5 L 0 9 z" className="sm-timeline-dep-marker is-highlighted" />
                          </marker>
                        </defs>
                        {visibleDependencies.map((dep) => {
                          const isHighlighted = Boolean(
                            activeHighlightId &&
                              (dep.blockerId === activeHighlightId || dep.blockedId === activeHighlightId),
                          )
                          const isDimmed = Boolean(activeHighlightId && !isHighlighted)
                          return (
                            <path
                              key={dep.key}
                              data-dep-edge={`${dep.blockerId}->${dep.blockedId}`}
                              d={dep.path}
                              className={`sm-timeline-dep-path ${isHighlighted ? 'is-highlighted' : ''} ${isDimmed ? 'is-dimmed' : ''}`}
                              markerEnd={isHighlighted ? 'url(#sm-dep-arrow-hi)' : 'url(#sm-dep-arrow)'}
                            >
                              <title>{dep.title}</title>
                            </path>
                          )
                        })}
                      </svg>
                    )}

                    {rowLayout.map((row) => {
                      if (row.type !== 'item' || !row.geo) return null
                      const { item, geo, top, height } = row
                      const cleanTitle = sanitizeDisplayText(item.title || item.id, 'Untitled')
                      const schedWindow = formatScheduleWindow(item.schedule)
                      const isInherited = item.schedule?.source === 'cycle_inherited'
                      const hasDrift = Boolean(item.schedule?.drift_advisory)
                      const isSelected = selectedKey === nodeBranchKey(item.id, item.layer)

                      if (geo.isMilestone) {
                        return (
                          <button
                            key={`bar-${nodeBranchKey(item.id, item.layer)}`}
                            type="button"
                            className={`sm-timeline-milestone ${hasDrift ? 'has-drift' : ''} ${isInherited ? 'is-inherited' : ''} ${isSelected ? 'selected' : ''}`}
                            style={{ left: `${geo.leftPct}%`, top: `${top + height / 2}px` }}
                            aria-label={`${cleanTitle} (${schedWindow})`}
                            title={`${cleanTitle} · ${schedWindow}${hasDrift ? ' · Outside planning cycle' : ''}`}
                            onClick={() => handleSelectRow(item)}
                            onMouseEnter={() => setHoveredId(item.id)}
                            onMouseLeave={() => setHoveredId((prev) => (prev === item.id ? null : prev))}
                          />
                        )
                      }

                      return (
                        <button
                          key={`bar-${item.id}`}
                          type="button"
                          className={`sm-timeline-bar ${hasDrift ? 'has-drift' : ''} ${isInherited ? 'is-inherited' : ''} ${isSelected ? 'selected' : ''}`}
                          style={{
                            left: `${geo.leftPct}%`,
                            width: `${geo.widthPct}%`,
                            top: `${top + 11}px`,
                            height: `${height - 22}px`,
                          }}
                          aria-label={`${cleanTitle} (${schedWindow})`}
                          title={`${cleanTitle} · ${schedWindow}${hasDrift ? ' · Outside planning cycle' : ''}`}
                          onClick={() => handleSelectRow(item)}
                          onMouseEnter={() => setHoveredId(item.id)}
                          onMouseLeave={() => setHoveredId((prev) => (prev === item.id ? null : prev))}
                        >
                          <span className="sm-timeline-bar-text">{cleanTitle}</span>
                        </button>
                      )
                    })}
                  </div>
                </div>
              </div>
            </div>
          ) : (
            <div className="sm-card">
              <p className="sm-dim" style={{ margin: 0 }}>
                {qLower
                  ? `No scheduled items match "${quickFilter.trim()}".`
                  : 'No dated work items yet. Expand the unscheduled tray below to assign real dates.'}
              </p>
            </div>
          )}

          {workData?.has_more && typeof onLoadMoreScheduled === 'function' && (
            <div className="sm-pill-group">
              <button
                type="button"
                className="sm-btn"
                disabled={loadingMoreScheduled}
                onClick={onLoadMoreScheduled}
              >
                {loadingMoreScheduled ? 'Loading…' : `Load more scheduled (${scheduledRemaining} remaining)`}
              </button>
            </div>
          )}

          {unscheduledTotal > 0 && (
            <section className="sm-tray" aria-label={unscheduledLabel}>
              <button
                type="button"
                className="sm-tray-header"
                aria-expanded={unscheduledOpen}
                onClick={() => setUnscheduledOpen((v) => !v)}
              >
                <span>
                  {unscheduledOpen ? '▾' : '▸'} {unscheduledLabel} ({unscheduledTotal})
                </span>
                <span className="sm-dim" style={{ fontSize: 11.5, fontWeight: 400 }}>
                  {unscheduledOpen ? 'Hide unscheduled items' : 'Expand to review & assign dates'}
                </span>
              </button>
              {unscheduledOpen && (
                <div className="sm-tray-body">
                  {filteredUnscheduled.length > 0 ? (
                    <div className="sm-work-table-wrap">
                      <table className="sm-work-table" aria-label={`${unscheduledLabel} items`}>
                        <thead>
                          <tr>
                            <th scope="col">Item</th>
                            <th scope="col">Owner</th>
                            <th scope="col">Status</th>
                            <th scope="col">Schedule</th>
                          </tr>
                        </thead>
                        <tbody>
                          {filteredUnscheduled.map((item) => {
                            const st = statusBadgeForNode(item)
                            const owners = Array.isArray(item.owners) ? item.owners : []
                            const cleanTitle = sanitizeDisplayText(item.title || item.id, 'Untitled')
                            const kindLabel = sanitizeDisplayText(item.kind_label || 'Work item', 'Work item')
                            const isSelected = selectedKey === nodeBranchKey(item.id, item.layer)
                            return (
                              <tr
                                key={nodeBranchKey(item.id, item.layer)}
                                className={`sm-work-row ${isSelected ? 'selected' : ''}`}
                                aria-selected={isSelected}
                                tabIndex={0}
                                onClick={() => handleSelectRow(item)}
                                onKeyDown={(ev) => {
                                  if (ev.target === ev.currentTarget && (ev.key === 'Enter' || ev.key === ' ')) {
                                    ev.preventDefault()
                                    handleSelectRow(item)
                                  }
                                }}
                              >
                                <td>
                                  <div className="sm-work-item-cell">
                                    <span className="sm-pill dim">{kindLabel}</span>
                                    <span className="sm-work-title">{cleanTitle}</span>
                                  </div>
                                </td>
                                <td>
                                  {owners.length > 0 ? (
                                    <div className="sm-pill-group">
                                      {owners.slice(0, 2).map((o) => (
                                        <span key={o.id} className={`sm-pill ${o.is_agent ? 'accent' : 'dim'}`}>
                                          {sanitizeDisplayText(o.title || o.id, 'Owner')}
                                        </span>
                                      ))}
                                    </div>
                                  ) : (
                                    <span className="sm-dim">—</span>
                                  )}
                                </td>
                                <td>
                                  <span className={`sm-pill ${st.tone}`}>{st.label}</span>
                                </td>
                                <td>
                                  {canWrite && typeof onPatchEntity === 'function' ? (
                                    <button
                                      type="button"
                                      className="sm-chip-btn sm-btn-xs"
                                      onClick={(ev) => {
                                        ev.stopPropagation()
                                        handleSelectRow(item, { editDates: true })
                                      }}
                                    >
                                      Set dates
                                    </button>
                                  ) : (
                                    <span className="sm-dim">No target date</span>
                                  )}
                                </td>
                              </tr>
                            )
                          })}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <p className="sm-dim" style={{ margin: 0 }}>
                      No unscheduled items match &ldquo;{quickFilter.trim()}&rdquo;.
                    </p>
                  )}
                  {unscheduled?.has_more && typeof onLoadMoreUnscheduled === 'function' && (
                    <div className="sm-pill-group">
                      <button
                        type="button"
                        className="sm-btn"
                        disabled={loadingMoreUnscheduled}
                        onClick={onLoadMoreUnscheduled}
                      >
                        {loadingMoreUnscheduled ? 'Loading…' : `Load more unscheduled (${unscheduledRemaining} remaining)`}
                      </button>
                    </div>
                  )}
                </div>
              )}
            </section>
          )}
        </div>

        {inspectorOpen && (
          <aside className="sm-inspector" aria-label="Inspector panel">
            {externalInspector || (inspectedNode ? renderInspector(inspectedNode) : null)}
          </aside>
        )}
      </div>
    </div>
  )
}
