import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { sanitizeDisplayText, statusBadgeForNode } from './vocabulary.js'

function formatProgress(workProgress) {
  if (!workProgress || typeof workProgress !== 'object') return null
  const done = Number(workProgress.done || 0)
  const total = Number(workProgress.total || 0)
  if (total <= 0) return null
  const pct = Math.max(0, Math.min(100, Math.round((done / total) * 100)))
  return { done, total, pct, label: `${done}/${total} done` }
}

function matchesQuickFilter(node, qLower) {
  if (!qLower) return true
  const ownerText = Array.isArray(node?.owners)
    ? node.owners.map((o) => o?.title || '').join(' ')
    : ''
  const hay = `${node?.title || ''} ${node?.kind_label || ''} ${ownerText}`.toLowerCase()
  return hay.includes(qLower)
}

function isGoalNode(node) {
  const kind = String(node?.canonical_kind || node?.kind || '').toLowerCase()
  return kind === 'goal' || kind === 'core:goal' || kind.endsWith(':goal')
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
  const [selectedId, setSelectedId] = useState(focusedItemId || null)

  const [editingId, setEditingId] = useState(null)
  const [editTitle, setEditTitle] = useState('')
  const [confirmRetractId, setConfirmRetractId] = useState(null)
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState('')

  // Reset cached branches when the root projection context (groupBy / filters / graph / writes) changes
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

  // Bumped whenever the projection changes, so a branch request that was already in
  // flight cannot write pre-change children into the freshly cleared cache.
  const branchGenerationRef = useRef(0)

  useEffect(() => {
    branchGenerationRef.current += 1
    setExpandedIds(new Set())
    setBranchMap(new Map())
    setUnlinkedOpen(false)
  }, [projectionKey])

  useEffect(() => {
    setSelectedId(focusedItemId || null)
  }, [focusedItemId])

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
    unlinked?.label || (groupBy === 'feature' ? 'Not linked to any Feature' : 'Not linked to any Goal'),
    'Not linked',
  )

  const allNodesById = useMemo(() => {
    const map = new Map()
    for (const g of groups) {
      if (g?.id) map.set(g.id, g)
    }
    for (const u of unlinkedItems) {
      if (u?.id && !map.has(u.id)) map.set(u.id, u)
    }
    for (const branch of branchMap.values()) {
      for (const item of branch?.items || []) {
        if (item?.id) map.set(item.id, item)
      }
    }
    if (focusedItem?.id && !map.has(focusedItem.id)) {
      map.set(focusedItem.id, focusedItem)
    }
    return map
  }, [groups, unlinkedItems, branchMap, focusedItem])

  // If a deep-linked item lives in the unlinked tray, auto-expand the tray so the row is visible
  useEffect(() => {
    if (focusedItemId && unlinkedItems.some((u) => u?.id === focusedItemId)) {
      setUnlinkedOpen(true)
    }
  }, [focusedItemId, unlinkedItems])

  const fetchBranch = useCallback(
    async (parentId, { offset = 0, append = false } = {}) => {
      if (typeof onLoadChildren !== 'function') return
      const generation = branchGenerationRef.current
      setBranchMap((prev) => {
        const next = new Map(prev)
        const existing = next.get(parentId) || { items: [], total_count: 0, has_more: false }
        next.set(parentId, { ...existing, loading: true, error: '' })
        return next
      })
      try {
        const res = await onLoadChildren(parentId, { offset })
        if (branchGenerationRef.current !== generation) return
        const incoming = Array.isArray(res?.items) ? res.items : []
        setBranchMap((prev) => {
          const next = new Map(prev)
          const existing = next.get(parentId)
          const baseItems = append && Array.isArray(existing?.items) ? existing.items : []
          const seen = new Set(baseItems.map((it) => it.id))
          const merged = [...baseItems, ...incoming.filter((it) => it?.id && !seen.has(it.id))]
          next.set(parentId, {
            items: merged,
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
          const existing = next.get(parentId) || { items: [], total_count: 0, has_more: false }
          next.set(parentId, {
            ...existing,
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
      const isOpen = expandedIds.has(node.id)
      setExpandedIds((prev) => {
        const next = new Set(prev)
        if (next.has(node.id)) next.delete(node.id)
        else next.add(node.id)
        return next
      })
      if (!isOpen) {
        const existing = branchMap.get(node.id)
        if (!existing || (!existing.loaded && !existing.loading)) {
          fetchBranch(node.id, { offset: 0, append: false })
        }
      }
    },
    [expandedIds, branchMap, fetchBranch],
  )

  const handleRowSelect = useCallback(
    (node) => {
      if (!node?.id) return
      setEditingId(null)
      setConfirmRetractId(null)
      setActionError('')
      setSelectedId(node.id)
      onSelectItem?.(node.id)
    },
    [onSelectItem],
  )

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
      setActionError(err?.message || 'Could not publish draft.')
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
      setSelectedId(null)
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
        if (!node?.id || ancestors.has(node.id)) return
        const branch = branchMap.get(node.id)
        const isExpanded = expandedIds.has(node.id)
        const childRows = []

        if (isExpanded) {
          if (branch?.loading && (!branch.items || branch.items.length === 0)) {
            childRows.push({ type: 'loading', key: `loading:${node.id}`, parentId: node.id, depth: depth + 1 })
          } else if (branch?.error && (!branch.items || branch.items.length === 0)) {
            childRows.push({
              type: 'error',
              key: `error:${node.id}`,
              parentId: node.id,
              message: branch.error,
              depth: depth + 1,
            })
          } else if (branch?.items?.length) {
            const nextAncestors = new Set(ancestors)
            nextAncestors.add(node.id)
            for (const child of branch.items) {
              const collect = (c, d, anc) => {
                if (!c?.id || anc.has(c.id)) return []
                const cBranch = branchMap.get(c.id)
                const cOpen = expandedIds.has(c.id)
                const descendants = []
                const sub = []
                if (cOpen) {
                  if (cBranch?.loading && (!cBranch.items || cBranch.items.length === 0)) {
                    sub.push({ type: 'loading', key: `loading:${c.id}`, parentId: c.id, depth: d + 1 })
                  } else if (cBranch?.error && (!cBranch.items || cBranch.items.length === 0)) {
                    sub.push({ type: 'error', key: `error:${c.id}`, parentId: c.id, message: cBranch.error, depth: d + 1 })
                  } else if (cBranch?.items?.length) {
                    const nextAnc = new Set(anc)
                    nextAnc.add(c.id)
                    for (const gc of cBranch.items) {
                      descendants.push(...collect(gc, d + 1, nextAnc))
                    }
                    if (cBranch.has_more && !cBranch.error) {
                      sub.push({
                        type: 'load_more',
                        key: `more:${c.id}`,
                        parentId: c.id,
                        remaining: Math.max(0, cBranch.total_count - cBranch.items.length),
                        offset: cBranch.items.length,
                        loading: Boolean(cBranch.loading),
                        depth: d + 1,
                      })
                    }
                    if (cBranch.error) {
                      sub.push({ type: 'error', key: `error:${c.id}`, parentId: c.id, message: cBranch.error, depth: d + 1, offset: cBranch.items.length })
                    }
                  }
                }
                if (!qLower || matchesQuickFilter(c, qLower) || descendants.length > 0) {
                  return [
                    { type: 'node', key: `node:${c.id}`, node: c, depth: d, isExpanded: cOpen },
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
                key: `more:${node.id}`,
                parentId: node.id,
                remaining: Math.max(0, branch.total_count - branch.items.length),
                offset: branch.items.length,
                loading: Boolean(branch.loading),
                depth: depth + 1,
              })
            }
            // A failed "Load more" keeps the already-loaded items, so the error row
            // must render BESIDE them — otherwise the failure is silent and no Retry
            // button ever appears.
            if (branch.error) {
              childRows.push({
                type: 'error',
                key: `error:${node.id}`,
                parentId: node.id,
                message: branch.error,
                depth: depth + 1,
                offset: branch.items.length,
              })
            }
          }
        }

        if (!qLower || matchesQuickFilter(node, qLower) || childRows.some((r) => r.type === 'node')) {
          out.push({ type: 'node', key: `node:${node.id}`, node, depth, isExpanded })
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

  const inspectedNode = selectedId ? allNodesById.get(selectedId) || null : null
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
                onClick={() => fetchBranch(row.parentId, { offset: row.offset ?? 0, append: Boolean(row.offset) })}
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
                onClick={() => fetchBranch(row.parentId, { offset: row.offset, append: true })}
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
      const progress = formatProgress(node.work_progress)
      const owners = Array.isArray(node.owners) ? node.owners : []
      const isSelected = selectedId === node.id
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
              {Number(node.child_count || 0) > 0 && (
                <span className="sm-dim" style={{ fontSize: 11 }}>
                  ({node.child_count})
                </span>
              )}
            </div>
          </td>
          <td>
            {owners.length > 0 ? (
              <div className="sm-pill-group">
                {owners.slice(0, 2).map((o) => (
                  <span key={o.id} className="sm-pill dim">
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
    const progress = formatProgress(node.work_progress)
    const owners = Array.isArray(node.owners) ? node.owners : []
    const cleanTitle = sanitizeDisplayText(node.title || node.id, 'Untitled')
    const kindLabel = sanitizeDisplayText(node.kind_label || 'Work item', 'Work item')

    return (
      <div className="sm-root" aria-label="Selected work item details">
        <div className="sm-card-header">
          <div style={{ flex: 1, minWidth: 0 }}>
            <span className="sm-kicker">{kindLabel}</span>
            {editingId === node.id ? (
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
                  onClick={() => handleSaveRename(node.id)}
                >
                  Save
                </button>
                <button type="button" className="sm-btn" onClick={() => setEditingId(null)}>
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
              setSelectedId(null)
              onSelectItem?.(null)
            }}
          >
            Close
          </button>
        </div>

        <div className="sm-pill-group">
          <span className={`sm-pill ${st.tone}`}>Status: {st.label}</span>
          {progress && (
            <span className="sm-pill accent">Work progress: {progress.label}</span>
          )}
          {node.edge_label && (
            <span className="sm-pill dim">{sanitizeDisplayText(node.edge_label, 'Linked')}</span>
          )}
        </div>

        {node.description && <p className="sm-dim">{node.description}</p>}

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

        <div className="sm-pill-group">
          {isGoalNode(node) && typeof onOpenGoal === 'function' && (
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
          </div>
          <span className="sm-dim" style={{ fontSize: 12 }}>
            {totalGroups} {groupBy === 'feature' ? (totalGroups === 1 ? 'feature' : 'features') : (totalGroups === 1 ? 'goal' : 'goals')}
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
                  : groupBy === 'feature'
                    ? 'No features with active work match the current filters.'
                    : 'No goals with active work match the current filters.'}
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
