import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { measurementBadgeForNode, sanitizeDisplayText, statusBadgeForNode } from './vocabulary.js'
import {
  formatScheduleWindow,
  formatWorkProgress,
  isGoalEntity,
  nodeBranchKey,
  parseIsoDayMs,
  scheduleSourceLabel,
  toDateInputValue,
} from './workScheduleHelpers.js'

function matchesQuickFilter(node, qLower) {
  if (!qLower) return true
  const ownerText = Array.isArray(node?.owners)
    ? node.owners.map((o) => o?.title || '').join(' ')
    : ''
  const agentText = Array.isArray(node?.delegated_agents)
    ? node.delegated_agents.map((a) => a?.title || '').join(' ')
    : ''
  const hay = `${node?.title || ''} ${node?.kind_label || ''} ${ownerText} ${agentText}`.toLowerCase()
  return hay.includes(qLower)
}

function unlinkedFallbackForGroup(groupBy) {
  if (groupBy === 'feature') return 'Not linked to any Feature'
  if (groupBy === 'owner') return 'Unassigned / No owner'
  return 'Not linked to any Goal'
}

function emptyCopyForGroup(groupBy) {
  if (groupBy === 'feature') return 'No features with active work match the current filters.'
  if (groupBy === 'owner') return 'No owners with active work match the current filters.'
  return 'No goals with active work match the current filters.'
}

function groupUnitLabel(groupBy, count) {
  if (groupBy === 'feature') return count === 1 ? 'feature' : 'features'
  if (groupBy === 'owner') return count === 1 ? 'owner' : 'owners'
  return count === 1 ? 'goal' : 'goals'
}

export function WorkCascadeView({
  workData = null,
  focusedItem = null,
  focusedItemId = null,
  cacheRevision = '',
  groupBy = 'goal',
  loading = false,
  loadingMoreGroups = false,
  loadingMoreUnlinked = false,
  canWrite = false,
  externalInspector = null,
  onChangeGroupBy = null,
  onLoadChildren = null,
  onLoadMoreGroups = null,
  onLoadMoreUnlinked = null,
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
  const [expandedIds, setExpandedIds] = useState(() => new Set())
  const [branchMap, setBranchMap] = useState(() => new Map())
  const [unlinkedOpen, setUnlinkedOpen] = useState(false)
  const [selectedKey, setSelectedKey] = useState(focusedItemId || null)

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

  const projectionKey = useMemo(() => {
    const f = workData?.filters || {}
    return [
      groupBy,
      f.product || '',
      f.segment || '',
      f.owner || '',
      f.lifecycle || '',
      workData?.workspace_url || '',
      cacheRevision || '',
    ].join('|')
  }, [groupBy, workData?.filters, workData?.workspace_url, cacheRevision])

  const branchGenerationRef = useRef(0)

  useEffect(() => {
    branchGenerationRef.current += 1
    setExpandedIds(new Set())
    setBranchMap(new Map())
    setUnlinkedOpen(false)
  }, [projectionKey])

  useEffect(() => {
    if (!canWrite) {
      setEditingKey(null)
      setEditingScheduleKey(null)
      setConfirmRetractKey(null)
      setScheduleError('')
    }
  }, [canWrite])

  const groups = useMemo(
    () => (Array.isArray(workData?.groups) ? workData.groups : []),
    [workData?.groups],
  )
  const unlinked = workData?.unlinked || null
  const unlinkedItems = useMemo(
    () => (Array.isArray(unlinked?.items) ? unlinked.items : []),
    [unlinked?.items],
  )
  const unlinkedTotal = Number(unlinked?.total_count ?? unlinkedItems.length)
  const unlinkedLabel = sanitizeDisplayText(
    unlinked?.label || unlinkedFallbackForGroup(groupBy),
    'Not linked',
  )

  const { allNodesByKey, firstNodeById } = useMemo(() => {
    const byKey = new Map()
    const byId = new Map()
    const register = (node) => {
      if (!node?.id) return
      const key = nodeBranchKey(node.id, node.layer)
      byKey.set(key, node)
      if (!byId.has(node.id)) byId.set(node.id, node)
    }
    for (const g of groups) register(g)
    for (const u of unlinkedItems) register(u)
    for (const branch of branchMap.values()) {
      for (const item of branch?.items || []) register(item)
    }
    if (focusedItem?.id) {
      const fKey = nodeBranchKey(focusedItem.id, focusedItem.layer)
      if (!byKey.has(fKey)) byKey.set(fKey, focusedItem)
      if (!byId.has(focusedItem.id)) byId.set(focusedItem.id, focusedItem)
    }
    return { allNodesByKey: byKey, firstNodeById: byId }
  }, [groups, unlinkedItems, branchMap, focusedItem])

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

  useEffect(() => {
    if (focusedItemId && unlinkedItems.some((u) => u?.id === focusedItemId)) {
      setUnlinkedOpen(true)
    }
  }, [focusedItemId, unlinkedItems])

  const fetchBranch = useCallback(
    async (parentId, { offset = 0, append = false, parentLayer = null } = {}) => {
      if (typeof onLoadChildren !== 'function') return
      const key = nodeBranchKey(parentId, parentLayer)
      const generation = branchGenerationRef.current
      setBranchMap((prev) => {
        const next = new Map(prev)
        const existing = next.get(key) || { items: [], total_count: 0, has_more: false, parentLayer }
        next.set(key, { ...existing, parentLayer: parentLayer ?? existing.parentLayer ?? null, loading: true, error: '' })
        return next
      })
      try {
        const res = await onLoadChildren(parentId, { offset, parentLayer })
        if (branchGenerationRef.current !== generation) return
        const incoming = Array.isArray(res?.items) ? res.items : []
        setBranchMap((prev) => {
          const next = new Map(prev)
          const existing = next.get(key)
          const baseItems = append && Array.isArray(existing?.items) ? existing.items : []
          const seen = new Set(baseItems.map((it) => nodeBranchKey(it.id, it.layer)))
          const merged = [...baseItems, ...incoming.filter((it) => it?.id && !seen.has(nodeBranchKey(it.id, it.layer)))]
          next.set(key, {
            items: merged,
            parentLayer: parentLayer ?? existing?.parentLayer ?? res?.parent_layer ?? null,
            total_count: Number(res?.total_count ?? merged.length),
            has_more: Boolean(res?.has_more),
            loading: false,
            loaded: true,
            error: '',
          })
          return next
        })
      } catch (err) {
        if (branchGenerationRef.current !== generation) return
        setBranchMap((prev) => {
          const next = new Map(prev)
          const existing = next.get(key) || { items: [], total_count: 0, has_more: false, parentLayer }
          next.set(key, {
            ...existing,
            parentLayer: parentLayer ?? existing.parentLayer ?? null,
            loading: false,
            loaded: false,
            error: err?.message || 'Could not load nested items.',
          })
          return next
        })
      }
    },
    [onLoadChildren],
  )

  const handleToggleExpand = useCallback(
    (node) => {
      if (!node?.id) return
      const key = nodeBranchKey(node.id, node.layer)
      const isOpen = expandedIds.has(key)
      setExpandedIds((prev) => {
        const next = new Set(prev)
        if (next.has(key)) next.delete(key)
        else next.add(key)
        return next
      })
      if (!isOpen) {
        const existing = branchMap.get(key)
        if (!existing || (!existing.loaded && !existing.loading)) {
          fetchBranch(node.id, { offset: 0, append: false, parentLayer: node.layer || null })
        }
      }
    },
    [expandedIds, branchMap, fetchBranch],
  )

  const handleRowSelect = useCallback(
    (node) => {
      if (!node?.id) return
      setEditingKey(null)
      setEditingScheduleKey(null)
      setScheduleError('')
      setConfirmRetractKey(null)
      setActionError('')
      setSelectedKey(nodeBranchKey(node.id, node.layer))
      onSelectItem?.(node.id)
    },
    [onSelectItem],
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

  const openScheduleEditor = (node) => {
    if (!canWrite || typeof onPatchEntity !== 'function') return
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

  const qLower = quickFilter.trim().toLowerCase()

  const buildRows = useCallback(
    (roots) => {
      const out = []
      const visit = (node, depth, ancestors) => {
        if (!node?.id) return
        const key = nodeBranchKey(node.id, node.layer)
        if (ancestors.has(key)) return
        const branch = branchMap.get(key)
        const isExpanded = expandedIds.has(key)
        const childRows = []

        if (isExpanded) {
          if (branch?.loading && (!branch.items || branch.items.length === 0)) {
            childRows.push({
              type: 'loading',
              key: `loading:${key}`,
              parentId: node.id,
              parentLayer: node.layer || null,
              depth: depth + 1,
            })
          } else if (branch?.error && (!branch.items || branch.items.length === 0)) {
            childRows.push({
              type: 'error',
              key: `error:${key}`,
              parentId: node.id,
              parentLayer: branch.parentLayer ?? node.layer ?? null,
              message: branch.error,
              depth: depth + 1,
            })
          } else if (branch?.items?.length) {
            const nextAncestors = new Set(ancestors)
            nextAncestors.add(key)
            for (const child of branch.items) {
              const collect = (c, d, anc) => {
                if (!c?.id) return []
                const cKey = nodeBranchKey(c.id, c.layer)
                if (anc.has(cKey)) return []
                const cBranch = branchMap.get(cKey)
                const cOpen = expandedIds.has(cKey)
                const descendants = []
                const sub = []
                if (cOpen) {
                  if (cBranch?.loading && (!cBranch.items || cBranch.items.length === 0)) {
                    sub.push({
                      type: 'loading',
                      key: `loading:${cKey}`,
                      parentId: c.id,
                      parentLayer: c.layer || null,
                      depth: d + 1,
                    })
                  } else if (cBranch?.error && (!cBranch.items || cBranch.items.length === 0)) {
                    sub.push({
                      type: 'error',
                      key: `error:${cKey}`,
                      parentId: c.id,
                      parentLayer: cBranch.parentLayer ?? c.layer ?? null,
                      message: cBranch.error,
                      depth: d + 1,
                    })
                  } else if (cBranch?.items?.length) {
                    const nextAnc = new Set(anc)
                    nextAnc.add(cKey)
                    for (const gc of cBranch.items) {
                      descendants.push(...collect(gc, d + 1, nextAnc))
                    }
                    if (cBranch.has_more && !cBranch.error) {
                      sub.push({
                        type: 'load_more',
                        key: `more:${cKey}`,
                        parentId: c.id,
                        parentLayer: cBranch.parentLayer ?? c.layer ?? null,
                        remaining: Math.max(0, cBranch.total_count - cBranch.items.length),
                        offset: cBranch.items.length,
                        loading: Boolean(cBranch.loading),
                        depth: d + 1,
                      })
                    }
                    if (cBranch.error) {
                      sub.push({
                        type: 'error',
                        key: `error:${cKey}`,
                        parentId: c.id,
                        parentLayer: cBranch.parentLayer ?? c.layer ?? null,
                        message: cBranch.error,
                        depth: d + 1,
                        offset: cBranch.items.length,
                      })
                    }
                  }
                }
                if (!qLower || matchesQuickFilter(c, qLower) || descendants.length > 0) {
                  return [
                    { type: 'node', key: `node:${cKey}`, node: c, depth: d, isExpanded: cOpen },
                    ...descendants,
                    ...sub,
                  ]
                }
                return []
              }
              childRows.push(...collect(child, depth + 1, nextAncestors))
            }
            if (branch.has_more && !branch.error) {
              childRows.push({
                type: 'load_more',
                key: `more:${key}`,
                parentId: node.id,
                parentLayer: branch.parentLayer ?? node.layer ?? null,
                remaining: Math.max(0, branch.total_count - branch.items.length),
                offset: branch.items.length,
                loading: Boolean(branch.loading),
                depth: depth + 1,
              })
            }
            if (branch.error) {
              childRows.push({
                type: 'error',
                key: `error:${key}`,
                parentId: node.id,
                parentLayer: branch.parentLayer ?? node.layer ?? null,
                message: branch.error,
                depth: depth + 1,
                offset: branch.items.length,
              })
            }
          }
        }

        if (!qLower || matchesQuickFilter(node, qLower) || childRows.some((r) => r.type === 'node')) {
          out.push({ type: 'node', key: `node:${key}`, node, depth, isExpanded })
          out.push(...childRows)
        }
      }

      for (const root of roots) {
        visit(root, 0, new Set())
      }
      return out
    },
    [branchMap, expandedIds, qLower],
  )

  const mainRows = useMemo(() => buildRows(groups), [buildRows, groups])
  const unlinkedRows = useMemo(
    () => (unlinkedOpen ? buildRows(unlinkedItems) : []),
    [buildRows, unlinkedItems, unlinkedOpen],
  )

  const inspectedNode = selectedKey
    ? allNodesByKey.get(selectedKey) || firstNodeById.get(selectedKey) || null
    : null
  const inspectorOpen = Boolean(externalInspector || inspectedNode)

  function renderTreeRows(rows) {
    return rows.map((row) => {
      if (row.type === 'loading') {
        return (
          <tr key={row.key}>
            <td colSpan={4} style={{ paddingLeft: `${14 + row.depth * 22}px` }} className="sm-dim">
              Loading nested items…
            </td>
          </tr>
        )
      }
      if (row.type === 'error') {
        return (
          <tr key={row.key}>
            <td colSpan={4} style={{ paddingLeft: `${14 + row.depth * 22}px` }} className="sm-dim">
              {row.message}{' '}
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                onClick={() =>
                  fetchBranch(row.parentId, {
                    offset: row.offset ?? 0,
                    append: Boolean(row.offset),
                    parentLayer: row.parentLayer || null,
                  })
                }
              >
                Retry
              </button>
            </td>
          </tr>
        )
      }
      if (row.type === 'load_more') {
        return (
          <tr key={row.key}>
            <td colSpan={4} style={{ paddingLeft: `${14 + row.depth * 22}px` }}>
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                disabled={row.loading}
                onClick={() =>
                  fetchBranch(row.parentId, {
                    offset: row.offset,
                    append: true,
                    parentLayer: row.parentLayer || null,
                  })
                }
              >
                {row.loading ? 'Loading…' : `Load more (${row.remaining} remaining)`}
              </button>
            </td>
          </tr>
        )
      }

      const { node, depth, isExpanded } = row
      const hasChildren = Boolean(node.has_children || Number(node.child_count || 0) > 0)
      const st = statusBadgeForNode(node)
      const progress = formatWorkProgress(node.work_progress)
      const owners = Array.isArray(node.owners) ? node.owners : []
      const delegatedAgents = Array.isArray(node.delegated_agents) ? node.delegated_agents : []
      const schedWindow = formatScheduleWindow(node.schedule)
      const drift = node.schedule?.drift_advisory || null
      const goalBadge = isGoalEntity(node) && node.measurement_status
        ? measurementBadgeForNode(node)
        : null
      const isSelected = selectedKey === nodeBranchKey(node.id, node.layer)
      const cleanTitle = sanitizeDisplayText(node.title || node.id, 'Untitled')
      const kindLabel = sanitizeDisplayText(node.kind_label || 'Work item', 'Work item')

      return (
        <tr
          key={row.key}
          className={`sm-work-row ${isSelected ? 'selected' : ''}`}
          aria-selected={isSelected}
          tabIndex={0}
          onClick={() => handleRowSelect(node)}
          onKeyDown={(ev) => {
            if (ev.target === ev.currentTarget && (ev.key === 'Enter' || ev.key === ' ')) {
              ev.preventDefault()
              handleRowSelect(node)
            }
          }}
        >
          <td>
            <div className="sm-work-item-cell" style={{ paddingLeft: `${depth * 20}px` }}>
              {hasChildren ? (
                <button
                  type="button"
                  className="sm-work-expand-btn"
                  aria-expanded={isExpanded}
                  aria-label={`${isExpanded ? 'Collapse' : 'Expand'} ${cleanTitle}`}
                  onClick={(ev) => {
                    ev.stopPropagation()
                    handleToggleExpand(node)
                  }}
                >
                  {isExpanded ? '▾' : '▸'}
                </button>
              ) : (
                <span className="sm-work-expand-spacer" aria-hidden="true" />
              )}
              <span className="sm-pill dim">{kindLabel}</span>
              <span className="sm-work-title">{cleanTitle}</span>
              {node.is_agent && <span className="sm-pill accent">AI agent</span>}
              {Number(node.child_count || 0) > 0 && (
                <span className="sm-dim" style={{ fontSize: 11 }}>
                  ({node.child_count})
                </span>
              )}
              {schedWindow && (
                <span
                  className="sm-pill dim sm-schedule-pill"
                  title={scheduleSourceLabel(node.schedule?.source)}
                >
                  {schedWindow}
                </span>
              )}
              {drift && (
                <span
                  className="sm-pill warn sm-drift-pill"
                  title={sanitizeDisplayText(drift.message, 'Outside planning cycle')}
                >
                  Outside cycle
                </span>
              )}
            </div>
          </td>
          <td>
            {owners.length > 0 || delegatedAgents.length > 0 ? (
              <div className="sm-pill-group">
                {owners.slice(0, 2).map((o) => (
                  <span key={o.id} className={`sm-pill ${o.is_agent ? 'accent' : 'dim'}`}>
                    {sanitizeDisplayText(o.title || o.id, 'Owner')}
                  </span>
                ))}
                {delegatedAgents.slice(0, 2).map((agent) => (
                  <span key={agent.id} className="sm-pill accent">
                    AI: {sanitizeDisplayText(agent.title || agent.id, 'Agent')}
                  </span>
                ))}
              </div>
            ) : (
              <span className="sm-dim">—</span>
            )}
          </td>
          <td>
            <div className="sm-pill-group">
              <span className={`sm-pill ${st.tone}`}>{st.label}</span>
              {goalBadge && (
                <span className={`sm-pill ${goalBadge.tone}`}>{goalBadge.label}</span>
              )}
            </div>
          </td>
          <td>
            {progress ? (
              <div className="sm-work-progress" aria-label={`Work progress ${progress.label}`}>
                <span className="sm-work-progress-bar" aria-hidden="true">
                  <span className="sm-work-progress-fill" style={{ width: `${progress.pct}%` }} />
                </span>
                <span className="sm-pill dim">{progress.label}</span>
              </div>
            ) : (
              <span className="sm-dim">—</span>
            )}
          </td>
        </tr>
      )
    })
  }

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
          {node.is_agent && <span className="sm-pill accent">AI agent</span>}
          {goalBadge && (
            <span className={`sm-pill ${goalBadge.tone}`}>Goal: {goalBadge.label}</span>
          )}
          {progress && (
            <span className="sm-pill accent">Work progress: {progress.label}</span>
          )}
          {node.edge_label && (
            <span className="sm-pill dim">{sanitizeDisplayText(node.edge_label, 'Linked')}</span>
          )}
        </div>

        {node.description && <p className="sm-dim">{node.description}</p>}

        {(sched || (canWrite && typeof onPatchEntity === 'function')) && (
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

  const totalGroups = Number(workData?.total_groups ?? groups.length)
  const groupsRemaining = Math.max(0, totalGroups - groups.length)
  const unlinkedRemaining = Math.max(0, unlinkedTotal - unlinkedItems.length)

  return (
    <div className="sm-root sm-work-shell" aria-label="Work Cascade">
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
        <div className="sm-pill-group">
          <div className="sm-seg" role="group" aria-label="Group work by">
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
            {totalGroups} {groupUnitLabel(groupBy, totalGroups)}
            {unlinkedTotal > 0 ? ` · ${unlinkedTotal} unlinked` : ''}
          </span>
        </div>

        <div className="sm-pill-group">
          <input
            type="search"
            className="sm-input"
            style={{ width: 220 }}
            aria-label="Filter visible work items"
            placeholder="Quick filter visible rows…"
            value={quickFilter}
            onChange={(e) => setQuickFilter(e.target.value)}
          />
        </div>
      </div>

      <div className={`sm-workspace ${inspectorOpen ? 'has-inspector' : ''}`}>
        <div className="sm-work-shell">
          {loading && groups.length === 0 && unlinkedItems.length === 0 ? (
            <div className="sm-card sm-loading-card" role="status" aria-live="polite">
              <span className="sm-spinner" aria-hidden="true" />
              <span>Loading work cascade…</span>
            </div>
          ) : mainRows.length > 0 ? (
            <div className="sm-work-table-wrap">
              <table className="sm-work-table" aria-label="Work cascade">
                <thead>
                  <tr>
                    <th scope="col">Item</th>
                    <th scope="col">Owner</th>
                    <th scope="col">Status</th>
                    <th scope="col">Progress</th>
                  </tr>
                </thead>
                <tbody>{renderTreeRows(mainRows)}</tbody>
              </table>
            </div>
          ) : (
            <div className="sm-card">
              <p className="sm-dim" style={{ margin: 0 }}>
                {qLower
                  ? `No visible work items match "${quickFilter.trim()}".`
                  : emptyCopyForGroup(groupBy)}
              </p>
            </div>
          )}

          {workData?.has_more && typeof onLoadMoreGroups === 'function' && (
            <div className="sm-pill-group">
              <button
                type="button"
                className="sm-btn"
                disabled={loadingMoreGroups}
                onClick={onLoadMoreGroups}
              >
                {loadingMoreGroups ? 'Loading…' : `Load more (${groupsRemaining} remaining)`}
              </button>
            </div>
          )}

          {unlinkedTotal > 0 && (
            <section className="sm-tray" aria-label={unlinkedLabel}>
              <button
                type="button"
                className="sm-tray-header"
                aria-expanded={unlinkedOpen}
                onClick={() => setUnlinkedOpen((v) => !v)}
              >
                <span>
                  {unlinkedOpen ? '▾' : '▸'} {unlinkedLabel} ({unlinkedTotal})
                </span>
                <span className="sm-dim" style={{ fontSize: 11.5, fontWeight: 400 }}>
                  {unlinkedOpen ? 'Hide unlinked work' : 'Expand to review & link'}
                </span>
              </button>
              {unlinkedOpen && (
                <div className="sm-tray-body">
                  {unlinkedRows.length > 0 ? (
                    <div className="sm-work-table-wrap">
                      <table className="sm-work-table" aria-label={`${unlinkedLabel} items`}>
                        <thead>
                          <tr>
                            <th scope="col">Item</th>
                            <th scope="col">Owner</th>
                            <th scope="col">Status</th>
                            <th scope="col">Progress</th>
                          </tr>
                        </thead>
                        <tbody>{renderTreeRows(unlinkedRows)}</tbody>
                      </table>
                    </div>
                  ) : (
                    <p className="sm-dim" style={{ margin: 0 }}>
                      No unlinked items match &ldquo;{quickFilter.trim()}&rdquo;.
                    </p>
                  )}
                  {unlinked?.has_more && typeof onLoadMoreUnlinked === 'function' && (
                    <div className="sm-pill-group">
                      <button
                        type="button"
                        className="sm-btn"
                        disabled={loadingMoreUnlinked}
                        onClick={onLoadMoreUnlinked}
                      >
                        {loadingMoreUnlinked ? 'Loading…' : `Load more unlinked (${unlinkedRemaining} remaining)`}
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
