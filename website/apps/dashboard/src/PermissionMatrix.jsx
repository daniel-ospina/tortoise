// PermissionMatrix.jsx — Stage 5 (#17585 / D16 / D17 / D18):
// The single reusable collapsible permission matrix component used across:
//   - Graphs & Access → Agents & Keys (API keys + Org agents)
//   - Graphs & Access → People & Groups (Member + Group space grants)
//   - Profile → Connected Agents (user self-service scope narrowing/widening)
//
// Adapts automatically by tier:
//   - Free / Solo / Builder (`advanced=false`): 3 columns (Read | Write | Delete)
//   - Team / Enterprise (`advanced=true`): 4 columns (Read | Write | Delete | Share ▾)
//     where Share expands inline into Internal & External, and Graph rows
//     collapse/expand into Space → Raw Source rows with indeterminate [–] parents.
// Scales smoothly past 100+ graphs with auto-search (> 10 graphs) and "All graphs".
import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  SEARCH_THRESHOLD,
  SHARE_SUB_COLUMNS,
  STANDARD_COLUMNS,
  actionListFromCaps,
  allowedActionsForGraph,
  canonicalGraphId,
  canonicalGraphName,
  ceilingForSpace,
  computeCeilingConstraints,
  emptyCaps,
  filterMatrixGraphs,
  graphColumnState,
  isGraphAllowedByCeiling,
  materializeSelectedMode,
  setMatrixAllGraphsMode,
  shareTriState,
  spaceCapsFor,
  summarizeMatrix,
  toggleAllGraphsColumn,
  toggleGraphCell,
  toggleSpaceCell,
  triStateOf,
} from './permissionMatrixModel.js'

function TriCheckbox({
  state = 'unchecked', // 'checked' | 'unchecked' | 'mixed'
  disabled = false,
  ariaLabel,
  title,
  onChange,
  dataCol,
}) {
  const ref = useRef(null)
  useEffect(() => {
    if (ref.current) {
      ref.current.indeterminate = state === 'mixed'
    }
  }, [state])
  const checked = state === 'checked'
  return (
    <input
      ref={ref}
      type="checkbox"
      className="pm-checkbox"
      checked={checked}
      aria-checked={state === 'mixed' ? 'mixed' : checked}
      aria-label={ariaLabel}
      title={title}
      disabled={disabled}
      data-col={dataCol}
      onChange={(e) => onChange(e.target.checked)}
    />
  )
}

export function PermissionMatrix({
  value,
  onChange,
  graphs = [],
  spacesByGraph = {},
  advanced = false,
  allowAllGraphs = true,
  disabled = false,
  userCeiling = null,
  showSearch = null,
  ariaLabel = 'Permission matrix',
  idPrefix = 'pm',
}) {
  const [shareExpanded, setShareExpanded] = useState(false)
  const [expandedGraphs, setExpandedGraphs] = useState(() => new Set())
  const [query, setQuery] = useState('')
  const [selectedOnly, setSelectedOnly] = useState(false)
  const rowRefs = useRef(new Map())
  const selectedOnlyRef = useRef(null)
  const pendingRowFocusRef = useRef(null)

  const activeGraphs = useMemo(
    () => (Array.isArray(graphs) ? graphs : []).filter((g) => g && (g.status || 'active') === 'active' && canonicalGraphId(g)),
    [graphs],
  )

  const showFilterBar = showSearch === true || (showSearch !== false && activeGraphs.length > SEARCH_THRESHOLD)
  const effectiveQuery = showFilterBar ? query : ''
  const effectiveSelectedOnly = showFilterBar ? selectedOnly : false
  useEffect(() => {
    if (!showFilterBar) {
      if (query) setQuery('')
      if (selectedOnly) setSelectedOnly(false)
    }
  }, [showFilterBar, query, selectedOnly])

  const filteredGraphs = useMemo(
    () => filterMatrixGraphs(activeGraphs, {
      query: effectiveQuery,
      selectedOnly: effectiveSelectedOnly,
      matrix: value,
    }),
    [activeGraphs, effectiveQuery, effectiveSelectedOnly, value],
  )

  useEffect(() => {
    const intent = pendingRowFocusRef.current
    if (!intent) return
    const stillVisible = filteredGraphs.some((g) => canonicalGraphId(g) === intent.removedGid)
    if (stillVisible) {
      pendingRowFocusRef.current = null
      return
    }
    pendingRowFocusRef.current = null
    const active = typeof document !== 'undefined' ? document.activeElement : null
    if (active && active !== document.body && active !== document.documentElement) return
    const tryFocusRow = (targetGid) => {
      if (!targetGid) return false
      const rowEl = rowRefs.current.get(targetGid)
      if (!rowEl) return false
      const sameCol = intent.col
        ? rowEl.querySelector(`input[type="checkbox"][data-col="${intent.col}"]:not(:disabled)`)
        : null
      const target = sameCol
        || rowEl.querySelector('input[type="checkbox"]:not(:disabled)')
        || rowEl.querySelector('button:not(:disabled)')
      if (target && typeof target.focus === 'function') {
        target.focus()
        return true
      }
      return false
    }
    if (tryFocusRow(intent.nextGid)) return
    for (const g of filteredGraphs) {
      if (tryFocusRow(canonicalGraphId(g))) return
    }
    if (selectedOnlyRef.current && !selectedOnlyRef.current.disabled) {
      selectedOnlyRef.current.focus()
    }
  }, [filteredGraphs, effectiveSelectedOnly])

  const canSwitchToSelected = useMemo(() => {
    if (activeGraphs.length === 0) return false
    const hasEligible = activeGraphs.some((g) => {
      const gid = canonicalGraphId(g)
      if (!gid || g.restricted) return false
      if (userCeiling && !isGraphAllowedByCeiling(userCeiling, gid)) return false
      const sList = spacesByGraph[gid] || []
      if (userCeiling && sList.length > 0) {
        return sList.some((s) => ceilingForSpace(userCeiling, gid, s.scope_id).allowed)
      }
      return true
    })
    if (!hasEligible) return false
    if (value?.mode === 'all' && actionListFromCaps(value.allCaps || emptyCaps()).length > 0) {
      const mat = materializeSelectedMode(value, activeGraphs, spacesByGraph, userCeiling)
      return Object.values(mat.graphs || {}).some((gc) => actionListFromCaps(gc).length > 0)
    }
    return true
  }, [activeGraphs, spacesByGraph, userCeiling, value])

  const ceilingActions = Array.isArray(userCeiling?.actions) ? userCeiling.actions : null
  const ceilingActionSet = useMemo(
    () => (ceilingActions ? new Set(ceilingActions) : null),
    [ceilingActions],
  )
  const ceilingGraphSet = useMemo(
    () => (Array.isArray(userCeiling?.graphIds) ? new Set(userCeiling.graphIds) : null),
    [userCeiling?.graphIds],
  )

  const constraints = useMemo(
    () => computeCeilingConstraints(value, userCeiling, null, activeGraphs, spacesByGraph),
    [value, userCeiling, activeGraphs, spacesByGraph],
  )

  const summaryLine = useMemo(
    () => summarizeMatrix(value, activeGraphs, { advanced, spacesByGraph, userCeiling }),
    [value, activeGraphs, advanced, spacesByGraph, userCeiling],
  )

  const isActionCapped = (action) => {
    if (!ceilingActionSet) return false
    if (action === 'share') {
      return !ceilingActionSet.has('share_internal') && !ceilingActionSet.has('share_external')
    }
    return !ceilingActionSet.has(action)
  }

  const isGraphCapped = (gid) => Boolean(userCeiling && !isGraphAllowedByCeiling(userCeiling, gid))

  const isGraphActionCapped = (gid, action) => {
    if (isGraphCapped(gid) || isActionCapped(action)) return true
    if (!userCeiling) return false
    const allowed = allowedActionsForGraph(userCeiling, gid, ceilingActions)
    if (!Array.isArray(allowed)) return false
    if (action === 'share') {
      return !allowed.includes('share_internal') && !allowed.includes('share_external')
    }
    return !allowed.includes(action)
  }

  const isSpaceActionCapped = (gid, sid, action) => {
    if (isGraphActionCapped(gid, action)) return true
    if (!userCeiling) return false
    const lim = ceilingForSpace(userCeiling, gid, sid, ceilingActions)
    if (!lim.allowed) return true
    if (!Array.isArray(lim.actions)) return false
    if (action === 'share') {
      return !lim.actions.includes('share_internal') && !lim.actions.includes('share_external')
    }
    return !lim.actions.includes(action)
  }

  const isSpaceRawCapped = (gid, sid) => {
    if (!userCeiling) return false
    const lim = ceilingForSpace(userCeiling, gid, sid, ceilingActions)
    return !lim.allowed || !lim.allowRaw
  }

  const toggleExpandGraph = (gid) => {
    setExpandedGraphs((prev) => {
      const next = new Set(prev)
      if (next.has(gid)) next.delete(gid)
      else next.add(gid)
      return next
    })
  }

  const handleToggleAllMode = (useAll) => {
    if (disabled || typeof onChange !== 'function') return
    onChange(setMatrixAllGraphsMode(value, useAll, activeGraphs, spacesByGraph, userCeiling))
  }

  const handleAllColumn = (col, nextChecked) => {
    if (disabled || typeof onChange !== 'function') return
    onChange(toggleAllGraphsColumn(value, col, nextChecked, ceilingActions))
  }

  const recordSelectedOnlyRemovalFocus = (gid, col) => {
    if (!effectiveSelectedOnly) return
    const curIdx = filteredGraphs.findIndex((g) => canonicalGraphId(g) === gid)
    if (curIdx < 0) return
    const remainingIds = filteredGraphs
      .map((g) => canonicalGraphId(g))
      .filter((id) => id && id !== gid)
    const nextGid = remainingIds[curIdx] || remainingIds[curIdx - 1] || remainingIds[0] || null
    pendingRowFocusRef.current = { removedGid: gid, nextGid, col }
  }

  const handleGraphColumn = (gid, col, nextChecked) => {
    if (disabled || typeof onChange !== 'function') return
    if (!nextChecked) recordSelectedOnlyRemovalFocus(gid, col)
    onChange(toggleGraphCell(value, gid, col, nextChecked, {
      graphs: activeGraphs,
      spacesByGraph,
      ceilingActions,
      userCeiling,
    }))
  }

  const handleSpaceColumn = (gid, sid, col, nextChecked) => {
    if (disabled || typeof onChange !== 'function') return
    if (!nextChecked) recordSelectedOnlyRemovalFocus(gid, col === 'allow_raw_sources' ? 'read' : col)
    onChange(toggleSpaceCell(value, gid, sid, col, nextChecked, {
      graphs: activeGraphs,
      spacesByGraph,
      ceilingActions,
      userCeiling,
    }))
  }

  const colCount = 1 + STANDARD_COLUMNS.length + (advanced ? (shareExpanded ? SHARE_SUB_COLUMNS.length : 1) : 0)

  return (
    <div className="pm-root" data-tier-mode={advanced ? 'advanced' : 'standard'}>
      <div className="pm-toolbar">
        {allowAllGraphs && (
          <label className="pm-all-toggle">
            <input
              type="checkbox"
              checked={value?.mode === 'all'}
              disabled={disabled || (value?.mode === 'all' && !canSwitchToSelected)}
              title={value?.mode === 'all' && !canSwitchToSelected ? 'No eligible graphs available to switch to Selected mode' : undefined}
              onChange={(e) => handleToggleAllMode(e.target.checked)}
            />
            <span>All graphs</span>
          </label>
        )}
        {showFilterBar && (
          <div className="pm-filter-controls">
            <input
              type="search"
              className="pm-search-input"
              aria-label="Filter graphs"
              placeholder={`Filter ${activeGraphs.length} graphs…`}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
            <label className="pm-selected-only">
              <input
                ref={selectedOnlyRef}
                type="checkbox"
                checked={selectedOnly}
                onChange={(e) => setSelectedOnly(e.target.checked)}
              />
              <span>Selected only</span>
            </label>
          </div>
        )}
        {constraints.capped && (
          <span
            className="badge pm-capped-badge"
            data-capped-by-access="true"
            title="Effective permissions are always bounded by User ∩ Agent. Columns or graphs beyond your current role are capped."
          >
            Capped by your access
          </span>
        )}
      </div>

      <div className="pm-table-wrap">
        <table className="pm-table" aria-label={ariaLabel}>
          <thead>
            <tr>
              <th scope="col" className="pm-scope-col">
                {advanced ? 'Graph / Space' : 'Graph'}
              </th>
              {STANDARD_COLUMNS.map((col) => (
                <th scope="col" key={col.id} className="pm-col-head">
                  <span>{col.label}</span>
                  {isActionCapped(col.id) && (
                    <span className="pm-cap-hint" title="Capped by your access">· capped</span>
                  )}
                </th>
              ))}
              {advanced && (
                <th
                  scope="col"
                  className={`pm-col-head ${shareExpanded ? 'pm-share-subhead' : 'pm-share-head'}`}
                >
                  <button
                    type="button"
                    className="ghost small pm-share-toggle"
                    aria-expanded={shareExpanded}
                    onClick={() => setShareExpanded((prev) => !prev)}
                    title={shareExpanded ? 'Collapse Share columns' : undefined}
                  >
                    {shareExpanded ? `${SHARE_SUB_COLUMNS[0].fullLabel} ▴` : 'Share ▾'}
                  </button>
                  {shareExpanded && isActionCapped(SHARE_SUB_COLUMNS[0].id) && (
                    <span className="pm-cap-hint" title="Capped by your access">· capped</span>
                  )}
                </th>
              )}
              {advanced && shareExpanded && SHARE_SUB_COLUMNS.slice(1).map((sc) => (
                <th scope="col" key={sc.id} className="pm-col-head pm-share-subhead">
                  <span>{sc.fullLabel}</span>
                  {isActionCapped(sc.id) && (
                    <span className="pm-cap-hint" title="Capped by your access">· capped</span>
                  )}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {allowAllGraphs && value?.mode === 'all' && (
              <tr className="pm-row pm-row-all" data-pm-row="all">
                <td className="pm-scope-cell">
                  <strong>All graphs</strong>
                  <span className="dim small"> Applies across every accessible graph</span>
                </td>
                {STANDARD_COLUMNS.map((col) => (
                  <td key={col.id} className="pm-cell">
                    <TriCheckbox
                      state={value.allCaps?.[col.id] ? 'checked' : 'unchecked'}
                      disabled={disabled || isActionCapped(col.id)}
                      ariaLabel={`All graphs — ${col.label}`}
                      title={isActionCapped(col.id) ? 'Capped by your access' : undefined}
                      dataCol={col.id}
                      onChange={(next) => handleAllColumn(col.id, next)}
                    />
                  </td>
                ))}
                {advanced && !shareExpanded && (
                  <td className="pm-cell">
                    <TriCheckbox
                      state={shareTriState(value.allCaps, ceilingActions)}
                      disabled={disabled || isActionCapped('share')}
                      ariaLabel="All graphs — Share"
                      title={isActionCapped('share') ? 'Capped by your access' : undefined}
                      dataCol="share"
                      onChange={(next) => handleAllColumn('share', next)}
                    />
                  </td>
                )}
                {advanced && shareExpanded && SHARE_SUB_COLUMNS.map((sc) => (
                  <td key={sc.id} className="pm-cell">
                    <TriCheckbox
                      state={value.allCaps?.[sc.id] ? 'checked' : 'unchecked'}
                      disabled={disabled || isActionCapped(sc.id)}
                      ariaLabel={`All graphs — ${sc.fullLabel}`}
                      title={isActionCapped(sc.id) ? 'Capped by your access' : undefined}
                      dataCol={sc.id}
                      onChange={(next) => handleAllColumn(sc.id, next)}
                    />
                  </td>
                ))}
              </tr>
            )}

            {filteredGraphs.length === 0 && (
              <tr>
                <td colSpan={colCount} className="dim small pm-empty-cell">
                  {activeGraphs.length === 0
                    ? 'No active graphs available.'
                    : 'No graphs match your filter.'}
                </td>
              </tr>
            )}

            {filteredGraphs.map((g, gIdx) => {
              const gid = canonicalGraphId(g)
              const gName = canonicalGraphName(g)
              const gSpaces = advanced && Array.isArray(spacesByGraph[gid]) ? spacesByGraph[gid] : []
              const hasSpaces = gSpaces.length > 0
              const isOpen = hasSpaces && expandedGraphs.has(gid)
              const safeGid = String(gid).replace(/[^a-zA-Z0-9_-]/g, '_')
              const spaceRowIds = gSpaces.map((_, sIdx) => `${idPrefix}-spaces-${safeGid}-${gIdx}-${sIdx}`)
              const graphCapped = isGraphCapped(gid) || Boolean(g.restricted)
              const rowDisabled = disabled || graphCapped

              return (
                <React.Fragment key={gid}>
                  <tr
                    ref={(el) => {
                      if (el) rowRefs.current.set(gid, el)
                      else rowRefs.current.delete(gid)
                    }}
                    className={`pm-row pm-row-graph${graphCapped ? ' pm-row-capped' : ''}`}
                    data-pm-graph={gid}
                  >
                    <td className="pm-scope-cell">
                      <div className="pm-scope-label">
                        {hasSpaces ? (
                          <button
                            type="button"
                            className="ghost small pm-expand-btn"
                            aria-expanded={isOpen}
                            aria-controls={isOpen ? spaceRowIds.join(' ') : undefined}
                            aria-label={`${isOpen ? 'Collapse' : 'Expand'} spaces for ${gName}`}
                            onClick={() => toggleExpandGraph(gid)}
                          >
                            {isOpen ? '▾' : '▸'}
                          </button>
                        ) : (
                          <span className="pm-expand-spacer" aria-hidden="true" />
                        )}
                        <span className="pm-graph-name">{gName}</span>
                        {g.kind === 'default' && <span className="badge">default</span>}
                        {hasSpaces && <span className="dim small">({gSpaces.length} spaces)</span>}
                        {graphCapped && (
                          <span className="badge pm-capped-badge" data-capped-by-access="true">
                            {g.restricted ? 'Restricted' : 'Capped by your access'}
                          </span>
                        )}
                      </div>
                    </td>
                    {STANDARD_COLUMNS.map((col) => {
                      const colCapped = isGraphActionCapped(gid, col.id)
                      const rawSt = graphColumnState(value, gid, col.id, gSpaces, userCeiling)
                      const st = value?.mode === 'all' && colCapped ? 'unchecked' : rawSt
                      const colDisabled = rowDisabled || colCapped
                      return (
                        <td key={col.id} className="pm-cell">
                          <TriCheckbox
                            state={st}
                            disabled={colDisabled}
                            ariaLabel={`${gName} — ${col.label}`}
                            title={colDisabled ? 'Capped by your access' : undefined}
                            dataCol={col.id}
                            onChange={(next) => handleGraphColumn(gid, col.id, next)}
                          />
                        </td>
                      )
                    })}
                    {advanced && !shareExpanded && (() => {
                      const shareCapped = isGraphActionCapped(gid, 'share')
                      const rawSt = graphColumnState(value, gid, 'share', gSpaces, userCeiling)
                      const st = value?.mode === 'all' && shareCapped ? 'unchecked' : rawSt
                      return (
                        <td className="pm-cell">
                          <TriCheckbox
                            state={st}
                            disabled={rowDisabled || shareCapped}
                            ariaLabel={`${gName} — Share`}
                            title={rowDisabled || shareCapped ? 'Capped by your access' : undefined}
                            dataCol="share"
                            onChange={(next) => handleGraphColumn(gid, 'share', next)}
                          />
                        </td>
                      )
                    })()}
                    {advanced && shareExpanded && SHARE_SUB_COLUMNS.map((sc) => {
                      const colCapped = isGraphActionCapped(gid, sc.id)
                      const rawSt = graphColumnState(value, gid, sc.id, gSpaces, userCeiling)
                      const st = value?.mode === 'all' && colCapped ? 'unchecked' : rawSt
                      const colDisabled = rowDisabled || colCapped
                      return (
                        <td key={sc.id} className="pm-cell">
                          <TriCheckbox
                            state={st}
                            disabled={colDisabled}
                            ariaLabel={`${gName} — ${sc.fullLabel}`}
                            title={colDisabled ? 'Capped by your access' : undefined}
                            dataCol={sc.id}
                            onChange={(next) => handleGraphColumn(gid, sc.id, next)}
                          />
                        </td>
                      )
                    })}
                  </tr>

                  {isOpen && gSpaces.map((sp, sIdx) => {
                    const sid = sp.scope_id
                    const sName = sp.name || sid
                    const sc = spaceCapsFor(value, gid, sid)
                    const spaceRawCapped = isSpaceRawCapped(gid, sid)
                    const effectiveRead = Boolean(sc.read && !(value?.mode === 'all' && isSpaceActionCapped(gid, sid, 'read')))
                    const rawDisabled = rowDisabled || spaceRawCapped || !effectiveRead
                    return (
                      <React.Fragment key={`${gid}:${sid}`}>
                        <tr
                          id={spaceRowIds[sIdx]}
                          className="pm-row pm-row-space"
                          data-pm-space={`${gid}:${sid}`}
                        >
                          <td className="pm-scope-cell pm-indent-space">
                            <div className="pm-scope-label">
                              <span className="pm-space-name">{sName}</span>
                              {sp.preset && <span className="badge">{sp.preset}</span>}
                            </div>
                          </td>
                          {STANDARD_COLUMNS.map((col) => {
                            const spCapped = isSpaceActionCapped(gid, sid, col.id)
                            const spState = value?.mode === 'all' && spCapped ? 'unchecked' : (sc[col.id] ? 'checked' : 'unchecked')
                            return (
                              <td key={col.id} className="pm-cell">
                                <TriCheckbox
                                  state={spState}
                                  disabled={rowDisabled || spCapped}
                                  ariaLabel={`${gName} / ${sName} — ${col.label}`}
                                  title={rowDisabled || spCapped ? 'Capped by your access' : undefined}
                                  dataCol={col.id}
                                  onChange={(next) => handleSpaceColumn(gid, sid, col.id, next)}
                                />
                              </td>
                            )
                          })}
                          {advanced && !shareExpanded && (() => {
                            const spShareCapped = isSpaceActionCapped(gid, sid, 'share')
                            const spLim = userCeiling ? ceilingForSpace(userCeiling, gid, sid, ceilingActions) : null
                            const spState = value?.mode === 'all' && spShareCapped
                              ? 'unchecked'
                              : shareTriState(sc, spLim ? spLim.actions : ceilingActions)
                            return (
                              <td className="pm-cell">
                                <TriCheckbox
                                  state={spState}
                                  disabled={rowDisabled || spShareCapped}
                                  ariaLabel={`${gName} / ${sName} — Share`}
                                  title={rowDisabled || spShareCapped ? 'Capped by your access' : undefined}
                                  dataCol="share"
                                  onChange={(next) => handleSpaceColumn(gid, sid, 'share', next)}
                                />
                              </td>
                            )
                          })()}
                          {advanced && shareExpanded && SHARE_SUB_COLUMNS.map((scCol) => {
                            const spCapped = isSpaceActionCapped(gid, sid, scCol.id)
                            const spState = value?.mode === 'all' && spCapped ? 'unchecked' : (sc[scCol.id] ? 'checked' : 'unchecked')
                            return (
                              <td key={scCol.id} className="pm-cell">
                                <TriCheckbox
                                  state={spState}
                                  disabled={rowDisabled || spCapped}
                                  ariaLabel={`${gName} / ${sName} — ${scCol.fullLabel}`}
                                  title={rowDisabled || spCapped ? 'Capped by your access' : undefined}
                                  dataCol={scCol.id}
                                  onChange={(next) => handleSpaceColumn(gid, sid, scCol.id, next)}
                                />
                              </td>
                            )
                          })}
                        </tr>
                        <tr className="pm-row pm-row-raw" data-pm-raw={`${gid}:${sid}`}>
                          <td className="pm-scope-cell pm-indent-raw" colSpan={colCount}>
                            <label className="pm-raw-toggle">
                              <input
                                type="checkbox"
                                checked={Boolean(!spaceRawCapped && effectiveRead && sc.allow_raw_sources)}
                                disabled={rawDisabled}
                                title={spaceRawCapped ? 'Capped by your access' : (!effectiveRead ? 'Requires Read' : undefined)}
                                aria-label={`${gName} / ${sName} — Raw sources (transcripts & originals)`}
                                onChange={(e) => handleSpaceColumn(gid, sid, 'allow_raw_sources', e.target.checked)}
                              />
                              <span className="small">
                                Raw sources (transcripts &amp; uploaded originals)
                                {!effectiveRead
                                  ? <span className="dim"> — requires Read</span>
                                  : spaceRawCapped && <span className="dim"> — Capped by your access</span>}
                              </span>
                            </label>
                          </td>
                        </tr>
                      </React.Fragment>
                    )
                  })}
                </React.Fragment>
              )
            })}
          </tbody>
        </table>
      </div>

      <p className="pm-summary dim small" data-pm-summary="true" role="status" aria-live="polite">
        {summaryLine}
      </p>
    </div>
  )
}

export { triStateOf }
