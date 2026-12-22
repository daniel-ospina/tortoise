import { useMemo, useState } from 'react'
import {
  driftHeadlineForSystem,
  formatLastSyncedAgo,
  groundingBadgeForNode,
  sanitizeDisplayText,
  supersessionBadgeForState,
} from './vocabulary.js'

const READ_ONLY_PROMOTE_NOTE =
  'Read-only view — locking in updates requires a contributor or owner role.'

const DEFAULT_COLUMN_LIMIT = 8

const DEFAULT_COLUMNS = [
  { id: 'markets_segments', label: 'Markets & Segments', items: [], total: 0 },
  { id: 'pain_points_jobs', label: 'Pain Points & Jobs', items: [], total: 0 },
  { id: 'products_features', label: 'Products & Features', items: [], total: 0 },
  { id: 'journeys_workflows', label: 'Journeys & Workflows', items: [], total: 0 },
]

const DEFAULT_STRIPS = [
  { id: 'marketing_positioning', label: 'Marketing & Positioning', items: [], total: 0 },
  { id: 'system_architecture', label: 'System Architecture', items: [], total: 0 },
  { id: 'governance_constraints', label: 'Governance & Constraints', items: [], total: 0 },
]

function SpineCard({
  card,
  drift = null,
  resolvedNeighborCount = null,
  isSelected,
  isTraced,
  isDimmed,
  onHover,
  onSelect,
  onOpenDrift = null,
}) {
  const grounding = card?.grounding || {}
  const isEmerging = grounding.stage !== 'established'
  const groundingBadge = groundingBadgeForNode(grounding)
  const supBadge = supersessionBadgeForState(card?.supersession)
  const showSupBadge = Boolean(supBadge && card?.supersession?.band !== 'settled')
  const showDriftBadge = Boolean(drift && drift.has_drift !== false)
  const driftHeadline = showDriftBadge ? driftHeadlineForSystem(drift.system_name) : null
  const driftLastSynced = showDriftBadge ? formatLastSyncedAgo(drift.last_synced_at) : null
  const neighborCount =
    typeof resolvedNeighborCount === 'number'
      ? resolvedNeighborCount
      : Array.isArray(card?.neighbors)
        ? card.neighbors.length
        : 0

  const classes = [
    'sm-spine-card',
    isEmerging ? 'sm-spine-card-emerging' : 'sm-spine-card-established',
    isSelected ? 'sm-spine-card-active' : '',
    isTraced ? 'sm-spine-card-traced' : '',
    isDimmed ? 'sm-spine-card-dimmed' : '',
    showSupBadge ? 'sm-spine-card-contested' : '',
  ]
    .filter(Boolean)
    .join(' ')

  return (
    <div
      className={classes}
      data-spine-id={card.id}
      data-spine-stage={isEmerging ? 'emerging' : 'established'}
      onMouseEnter={() => onHover(card.id)}
      onMouseLeave={() => onHover(null)}
      onFocus={() => onHover(card.id)}
      onBlur={() => onHover(null)}
      onClick={() => onSelect(card.id)}
    >
      <button
        type="button"
        className="sm-spine-card-main"
        aria-pressed={isSelected}
      >
        <div className="sm-spine-card-top">
          <span className="sm-spine-card-kind">
            {sanitizeDisplayText(card.kind_label || 'Business item', 'Business item')}
          </span>
          <span className={`sm-pill sm-pill-xs ${groundingBadge.tone}`}>
            {groundingBadge.label}
          </span>
        </div>

        <div className="sm-spine-card-title">{card.name || card.title}</div>

        {card.description && (
          <div className="sm-spine-card-desc">{card.description}</div>
        )}
      </button>

      <div className="sm-spine-card-footer">
        {showDriftBadge && (
          <button
            type="button"
            className="sm-drift-pill-btn"
            data-drift-pill={card.id}
            onClick={(e) => {
              e.stopPropagation()
              onOpenDrift?.(card.id)
            }}
          >
            {driftHeadline}
          </button>
        )}
        {driftLastSynced && (
          <span className="sm-drift-card-meta">{driftLastSynced}</span>
        )}
        {showSupBadge && (
          <span className={`sm-pill sm-pill-xs ${supBadge.tone}`}>
            {supBadge.label}
          </span>
        )}
        {neighborCount > 0 && (
          <span className="sm-spine-card-links">
            {neighborCount} {neighborCount === 1 ? 'link' : 'links'}
          </span>
        )}
      </div>
    </div>
  )
}

export function BusinessSpineView({
  spineData = null,
  driftByEntityId = null,
  selectedId = null,
  focusSupersession = false,
  loading = false,
  actionBusy = false,
  filters = {},
  hasActiveFilters = false,
  emptyStateCta = null,
  websiteStatus = 'idle',
  externalInspector = null,
  onOpenDataSources = null,
  onCreateGoal = null,
  onFilterChange = null,
  onSelectCard = null,
  onOpenDrift = null,
  onOpenHistory = null,
  onOpenEntity = null,
  onApproveSupersession = null,
  onRejectSupersession = null,
  onRestoreSupersession = null,
}) {
  const [hoveredId, setHoveredId] = useState(null)
  const [goalFormOpen, setGoalFormOpen] = useState(false)
  const [goalTitle, setGoalTitle] = useState('')
  const [goalBusy, setGoalBusy] = useState(false)
  const [expandedColumns, setExpandedColumns] = useState({})
  const [expandedStrips, setExpandedStrips] = useState({
    marketing_positioning: false,
    system_architecture: false,
    governance_constraints: false,
  })

  const columns = useMemo(
    () => (Array.isArray(spineData?.columns) && spineData.columns.length > 0 ? spineData.columns : DEFAULT_COLUMNS),
    [spineData?.columns],
  )
  const strips = useMemo(
    () => (Array.isArray(spineData?.strips) && spineData.strips.length > 0 ? spineData.strips : DEFAULT_STRIPS),
    [spineData?.strips],
  )
  const allItems = useMemo(() => {
    if (Array.isArray(spineData?.items)) return spineData.items
    const collected = []
    for (const col of columns) {
      if (Array.isArray(col.items)) collected.push(...col.items)
    }
    for (const st of strips) {
      if (Array.isArray(st.items)) collected.push(...st.items)
    }
    return collected
  }, [spineData?.items, columns, strips])

  const cardById = useMemo(() => {
    const map = new Map()
    for (const item of allItems) {
      if (item?.id) map.set(item.id, item)
    }
    return map
  }, [allItems])

  const selectedCard = selectedId ? cardById.get(selectedId) || null : null
  const traceSourceId = hoveredId || selectedId || null
  const traceSourceCard = traceSourceId ? cardById.get(traceSourceId) || null : null

  const tracedIds = useMemo(() => {
    if (!traceSourceCard) return null
    const set = new Set([traceSourceCard.id])
    for (const nid of traceSourceCard.neighbors || []) {
      set.add(nid)
    }
    return set
  }, [traceSourceCard])

  const toggleStrip = (stripId) => {
    setExpandedStrips((prev) => ({ ...prev, [stripId]: !prev[stripId] }))
  }

  const toggleColumn = (colId) => {
    setExpandedColumns((prev) => ({ ...prev, [colId]: !prev[colId] }))
  }

  const handleGoalSubmit = async (e) => {
    e.preventDefault()
    const trimmed = goalTitle.trim()
    if (!trimmed || typeof onCreateGoal !== 'function' || goalBusy) return
    setGoalBusy(true)
    try {
      await onCreateGoal(trimmed)
      setGoalTitle('')
      setGoalFormOpen(false)
    } catch {
      // Keep the form open for retry; the parent action banner carries the error.
    } finally {
      setGoalBusy(false)
    }
  }

  const totalCount = Number(spineData?.total_count ?? allItems.length)
  const contestedCount = Number(
    spineData?.contested_count ??
      allItems.filter((c) => c?.supersession && c.supersession.band !== 'settled').length,
  )
  const establishedCount = Number(
    spineData?.established_count ??
      allItems.filter((c) => c?.grounding?.stage === 'established').length,
  )
  const emergingCount = Number(spineData?.emerging_count ?? Math.max(0, totalCount - establishedCount))

  const lookupDrift = (eid) => {
    if (!eid || !driftByEntityId) return null
    if (driftByEntityId instanceof Map) return driftByEntityId.get(eid) || null
    return driftByEntityId[eid] || null
  }
  const selectedDrift = selectedCard ? lookupDrift(selectedCard.id) : null
  const selectedDriftLastSynced = selectedDrift ? formatLastSyncedAgo(selectedDrift.last_synced_at) : null
  const canSeedWebsite = Boolean(emptyStateCta)
  const canAddGoal = typeof onCreateGoal === 'function'
  const emptyMapKickoff =
    canSeedWebsite && canAddGoal
      ? ' — or kick it off here from your website or a goal.'
      : canSeedWebsite
        ? ' — or kick it off here from your website.'
        : canAddGoal
          ? ' — or add a goal here.'
          : ''
  const emptyMapCopy = emptyMapKickoff
    ? `Tortoise builds this map automatically as your connected AI agents work${emptyMapKickoff}`
    : 'Tortoise builds this map automatically as your connected AI agents work.'

  const selectedGrounding = selectedCard?.grounding || null
  const selectedGroundingBadge = selectedGrounding ? groundingBadgeForNode(selectedGrounding) : null
  const selectedSup = selectedCard?.supersession || null
  const selectedSupBadge = supersessionBadgeForState(selectedSup)
  const selectedCanPromote = Boolean(selectedCard?.capabilities?.can_promote)
  const selectedNeighbors = useMemo(() => {
    if (!selectedCard || !Array.isArray(selectedCard.neighbors)) return []
    return selectedCard.neighbors
      .map((nid) => cardById.get(nid))
      .filter(Boolean)
  }, [selectedCard, cardById])
  const tracedSpineNeighborCount = useMemo(() => {
    if (!traceSourceCard || !Array.isArray(traceSourceCard.neighbors)) return 0
    return traceSourceCard.neighbors.filter((nid) => cardById.has(nid)).length
  }, [traceSourceCard, cardById])

  return (
    <div className="sm-spine-layout" aria-label="Business Map">
      <div className="sm-spine-main">
        <div className="sm-spine-header">
          <div className="sm-spine-summary">
            <h2 className="sm-card-title">Business Map</h2>
            <span className="sm-dim">
              {totalCount} {totalCount === 1 ? 'item' : 'items'} · {establishedCount} Established · {emergingCount} Emerging
              {contestedCount > 0 ? ` · ${contestedCount} awaiting review` : ''}
            </span>
          </div>

          <div className="sm-spine-controls">
            <input
              type="search"
              className="sm-input sm-spine-search"
              aria-label="Filter Business Map"
              placeholder="Filter Business Map…"
              value={filters?.q || ''}
              onChange={(e) => onFilterChange?.({ q: e.target.value })}
            />
            <select
              className="sm-select"
              aria-label="Filter by establishment stage"
              value={filters?.stage || 'all'}
              onChange={(e) => onFilterChange?.({ stage: e.target.value === 'all' ? null : e.target.value })}
            >
              <option value="all">All stages</option>
              <option value="established">Established</option>
              <option value="emerging">Emerging</option>
            </select>
            <button
              type="button"
              className={`sm-chip-btn ${filters?.contestedOnly ? 'active' : ''}`}
              aria-pressed={Boolean(filters?.contestedOnly)}
              onClick={() => onFilterChange?.({ contestedOnly: !filters?.contestedOnly })}
            >
              Needs review ({contestedCount})
            </button>
          </div>
        </div>

        {traceSourceCard && (
          <div className="sm-spine-trace-bar" role="status" aria-live="polite">
            <span>
              Highlighting <strong>{traceSourceCard.name || traceSourceCard.title}</strong>
              {tracedSpineNeighborCount > 0
                ? ` and ${tracedSpineNeighborCount} connected ${tracedSpineNeighborCount === 1 ? 'item' : 'items'}`
                : ' (no direct cross-column links yet)'}
            </span>
            {selectedId && (
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                onClick={() => onSelectCard?.(null)}
              >
                Clear selection
              </button>
            )}
          </div>
        )}

        <p className="sm-dim">
          Tortoise builds this map automatically as your connected AI agents work — you can also interact with it directly here.
        </p>
        {websiteStatus === 'loading' && (
          <div className="sm-card sm-loading-card" role="status">
            <span className="sm-spinner" aria-hidden="true" />
            Reading your website. This map will update automatically.
          </div>
        )}
        {websiteStatus === 'error' && (
          <p className="sm-dim" role="status">We couldn’t confirm the website import. You can keep using the map.</p>
        )}
        {loading && !spineData ? (
          <div className="sm-card sm-loading-card" role="status">
            <span className="sm-spinner" aria-hidden="true" />
            <span>Loading Business Map…</span>
          </div>
        ) : websiteStatus === 'loading' && totalCount === 0 && !hasActiveFilters ? null
          : totalCount === 0 ? (
          <div className="sm-card" role="region" aria-label="Empty Business Map">
            {hasActiveFilters ? (
              <>
                <h3 className="sm-card-title">No Business Map items match the current filters</h3>
                <p className="sm-dim">
                  Clear active filters or broaden your search to see your full Business Map.
                </p>
              </>
            ) : (
              <>
                <h3 className="sm-card-title">Your map is empty</h3>
                <p className="sm-dim">
                  {emptyMapCopy}
                </p>
                {(typeof onOpenDataSources === 'function' || typeof onCreateGoal === 'function') && (
                  <div className="sm-pill-group">
                    {typeof onOpenDataSources === 'function' && (
                      <button type="button" className="sm-btn" onClick={onOpenDataSources}>
                        Connect an agent →
                      </button>
                    )}
                    {typeof onCreateGoal === 'function' && (
                      <button
                        type="button"
                        className="sm-btn primary"
                        onClick={() => setGoalFormOpen((v) => !v)}
                      >
                        + Add a goal here
                      </button>
                    )}
                  </div>
                )}
                {goalFormOpen && typeof onCreateGoal === 'function' && (
                  <form className="sm-form-panel" onSubmit={handleGoalSubmit}>
                    <label className="sm-field">
                      <span>Goal title</span>
                      <input
                        className="sm-input"
                        value={goalTitle}
                        onChange={(e) => setGoalTitle(e.target.value)}
                        placeholder="e.g. Achieve 99.9% checkout reliability"
                        required
                      />
                    </label>
                    <button type="submit" className="sm-btn primary" disabled={goalBusy}>
                      Create Goal
                    </button>
                  </form>
                )}
                {emptyStateCta && (
                  <div className="website-seed-inline-wrap">{emptyStateCta}</div>
                )}
              </>
            )}
          </div>
        ) : (
          <>
            <div className="sm-spine-grid" role="region" aria-label="Business Map swimlanes">
              {columns.map((col) => {
                const colItems = Array.isArray(col.items) ? col.items : []
                const isExpanded = Boolean(expandedColumns[col.id])
                const visibleColItems = isExpanded
                  ? colItems
                  : colItems.filter(
                      (card, idx) =>
                        idx < DEFAULT_COLUMN_LIMIT ||
                        card.id === selectedId ||
                        Boolean(tracedIds && tracedIds.has(card.id)),
                    )
                const hiddenCount = Math.max(0, colItems.length - visibleColItems.length)
                const canCollapse = isExpanded && colItems.length > DEFAULT_COLUMN_LIMIT
                return (
                  <section
                    key={col.id}
                    className="sm-spine-column"
                    data-spine-column={col.id}
                    aria-label={col.label}
                  >
                    <header className="sm-spine-column-header">
                      <h3 className="sm-spine-column-title">{col.label}</h3>
                      <span className="sm-pill sm-pill-xs dim">{col.total ?? colItems.length}</span>
                    </header>
                    <div className="sm-spine-column-cards">
                      {colItems.length === 0 ? (
                        Number(col.total || 0) > 0 ? (
                          <p className="sm-dim sm-spine-empty-col">
                            {`${Number(col.total)} ${Number(col.total) === 1 ? 'item' : 'items'} outside current view — narrow filters or search to inspect.`}
                          </p>
                        ) : (
                          <p className="sm-dim sm-spine-empty-col">No items in this column yet.</p>
                        )
                      ) : (
                        <>
                          {visibleColItems.map((card) => {
                            const isSelected = card.id === selectedId
                            const isTraced = Boolean(tracedIds && tracedIds.has(card.id) && card.id !== traceSourceId)
                            const isDimmed = Boolean(tracedIds && !tracedIds.has(card.id))
                            return (
                              <SpineCard
                                key={card.id}
                                card={card}
                                drift={lookupDrift(card.id)}
                                resolvedNeighborCount={Array.isArray(card.neighbors) ? card.neighbors.filter((nid) => cardById.has(nid)).length : 0}
                                isSelected={isSelected}
                                isTraced={isTraced}
                                isDimmed={isDimmed}
                                onHover={setHoveredId}
                                onSelect={(cid) => onSelectCard?.(cid === selectedId ? null : cid)}
                                onOpenDrift={onOpenDrift}
                              />
                            )
                          })}
                          {(hiddenCount > 0 || canCollapse) && (
                            <button
                              type="button"
                              className="sm-spine-column-more"
                              aria-expanded={isExpanded}
                              onClick={() => toggleColumn(col.id)}
                            >
                              {isExpanded ? 'Show fewer' : `Show ${hiddenCount} more`}
                            </button>
                          )}
                        </>
                      )}
                    </div>
                  </section>
                )
              })}
            </div>

            <div className="sm-spine-strips" aria-label="Supporting Business Map strips">
              {strips.map((strip) => {
                const stripItems = Array.isArray(strip.items) ? strip.items : []
                const hasTracedItem = Boolean(
                  tracedIds && stripItems.some((c) => tracedIds.has(c.id)),
                )
                const isOpen = Boolean(expandedStrips[strip.id] || hasTracedItem)
                return (
                  <section
                    key={strip.id}
                    className="sm-spine-strip"
                    data-spine-strip={strip.id}
                    aria-label={strip.label}
                  >
                    <button
                      type="button"
                      className="sm-spine-strip-toggle"
                      aria-expanded={isOpen}
                      onClick={() => toggleStrip(strip.id)}
                    >
                      <span className="sm-spine-strip-title">
                        {isOpen ? '▾' : '▸'} {strip.label}
                      </span>
                      <span className="sm-pill sm-pill-xs dim">{strip.total ?? stripItems.length}</span>
                    </button>
                    {isOpen && (
                      <div className="sm-spine-strip-cards">
                        {stripItems.length === 0 ? (
                          Number(strip.total || 0) > 0 ? (
                            <p className="sm-dim sm-spine-empty-col">
                              {`${Number(strip.total)} ${Number(strip.total) === 1 ? 'item' : 'items'} outside current view — narrow filters or search to inspect.`}
                            </p>
                          ) : (
                            <p className="sm-dim sm-spine-empty-col">No items in {strip.label} yet.</p>
                          )
                        ) : (
                          stripItems.map((card) => {
                            const isSelected = card.id === selectedId
                            const isTraced = Boolean(tracedIds && tracedIds.has(card.id) && card.id !== traceSourceId)
                            const isDimmed = Boolean(tracedIds && !tracedIds.has(card.id))
                            return (
                              <SpineCard
                                key={card.id}
                                card={card}
                                drift={lookupDrift(card.id)}
                                resolvedNeighborCount={Array.isArray(card.neighbors) ? card.neighbors.filter((nid) => cardById.has(nid)).length : 0}
                                isSelected={isSelected}
                                isTraced={isTraced}
                                isDimmed={isDimmed}
                                onHover={setHoveredId}
                                onSelect={(cid) => onSelectCard?.(cid === selectedId ? null : cid)}
                                onOpenDrift={onOpenDrift}
                              />
                            )
                          })
                        )}
                      </div>
                    )}
                  </section>
                )
              })}
            </div>
          </>
        )}
      </div>

      {(externalInspector || selectedCard) && (
        <aside className="sm-spine-inspector" aria-label="Business Map Inspector">
          {externalInspector}

          {selectedCard && !externalInspector && (
            <div className="sm-card">
              <div className="sm-card-header">
                <div>
                  <span className="sm-dim">
                    {sanitizeDisplayText(selectedCard.kind_label || 'Business item', 'Business item')}
                  </span>
                  <h3 className="sm-card-title">{selectedCard.name || selectedCard.title}</h3>
                </div>
                <button
                  type="button"
                  className="sm-chip-btn sm-btn-xs"
                  onClick={() => onSelectCard?.(null)}
                >
                  Close
                </button>
              </div>

              {selectedCard.description && (
                <p className="sm-dim">{selectedCard.description}</p>
              )}

              {selectedDrift && selectedDrift.has_drift !== false && (
                <div className="sm-pill-group">
                  <button
                    type="button"
                    className="sm-drift-pill-btn"
                    onClick={() => onOpenDrift?.(selectedCard.id)}
                  >
                    {driftHeadlineForSystem(selectedDrift.system_name)}
                  </button>
                  {selectedDriftLastSynced && (
                    <span className="sm-drift-card-meta">{selectedDriftLastSynced}</span>
                  )}
                </div>
              )}

              {selectedSup && (
                <section
                  className={`sm-supersession-panel${focusSupersession ? ' focused' : ''}`}
                  aria-label="Update review"
                >
                  <div className="sm-card-header">
                    <span className="sm-section-label">Update review</span>
                    {selectedSupBadge && (
                      <span className={`sm-pill ${selectedSupBadge.tone}`}>
                        {selectedSupBadge.label}
                      </span>
                    )}
                  </div>

                  {selectedSup.band !== 'settled' ? (
                    <>
                      <p className="sm-dim">
                        Proposed replacement:{' '}
                        <strong>{selectedSup.new_title || selectedSup.new_id}</strong>
                      </p>
                      <p className="sm-dim">
                        Corroborated by {Number(selectedSup.corroboration_count || 0)}{' '}
                        {Number(selectedSup.corroboration_count || 0) === 1
                          ? 'independent source'
                          : 'independent sources'}
                        .
                      </p>
                      {selectedCanPromote && (
                        <div className="sm-pill-group">
                          {typeof onApproveSupersession === 'function' && (
                            <button
                              type="button"
                              className="sm-btn primary sm-btn-xs"
                              disabled={actionBusy}
                              title="Approve and lock in this update"
                              onClick={() =>
                                onApproveSupersession(
                                  selectedSup.transition_id || selectedCard.id,
                                  selectedCard,
                                  selectedSup,
                                )
                              }
                            >
                              Approve &amp; Lock In
                            </button>
                          )}
                          {typeof onRejectSupersession === 'function' && (
                            <button
                              type="button"
                              className="sm-btn sm-btn-xs"
                              disabled={actionBusy}
                              title="Keep the previous version active"
                              onClick={() =>
                                onRejectSupersession(
                                  selectedSup.transition_id || selectedCard.id,
                                  selectedCard,
                                  selectedSup,
                                )
                              }
                            >
                              Keep previous
                            </button>
                          )}
                        </div>
                      )}
                      {!selectedCanPromote && (
                        <p className="sm-dim sm-readonly-note">{READ_ONLY_PROMOTE_NOTE}</p>
                      )}
                    </>
                  ) : (
                    <>
                      <p className="sm-dim">
                        Replaced by{' '}
                        <strong>{selectedSup.new_title || selectedSup.new_id}</strong>.
                      </p>
                      {selectedCanPromote && typeof onRestoreSupersession === 'function' && (
                        <div className="sm-pill-group">
                          <button
                            type="button"
                            className="sm-btn sm-btn-xs"
                            disabled={actionBusy}
                            title="Restore this item as active"
                            onClick={() => onRestoreSupersession(selectedCard.id, selectedCard)}
                          >
                            Restore as active
                          </button>
                        </div>
                      )}
                      {!selectedCanPromote && (
                        <p className="sm-dim sm-readonly-note">{READ_ONLY_PROMOTE_NOTE}</p>
                      )}
                    </>
                  )}
                </section>
              )}

              {selectedGrounding && (
                <section className="sm-grounding-panel" aria-label="How well-established">
                  <div className="sm-card-header">
                    <span className="sm-section-label">How well-established</span>
                    {selectedGroundingBadge && (
                      <span className={`sm-pill ${selectedGroundingBadge.tone}`}>
                        {selectedGroundingBadge.label}
                      </span>
                    )}
                  </div>
                  {selectedGrounding.how_established_summary && (
                    <p className="sm-dim">{selectedGrounding.how_established_summary}</p>
                  )}
                  <dl className="sm-grounding-metrics">
                    <div>
                      <dt>Independent sources</dt>
                      <dd>{Number(selectedGrounding.distinct_sources || 0)}</dd>
                    </div>
                    <div>
                      <dt>Linked decisions</dt>
                      <dd>{Number(selectedGrounding.decision_links || 0)}</dd>
                    </div>
                    <div>
                      <dt>Linked goals</dt>
                      <dd>{Number(selectedGrounding.goal_links || 0)}</dd>
                    </div>
                    <div>
                      <dt>Freshness</dt>
                      <dd>{selectedGrounding.freshness_label || 'Active recently'}</dd>
                    </div>
                  </dl>
                </section>
              )}

              {selectedNeighbors.length > 0 && (
                <section aria-label="Connected Business Map items">
                  <div className="sm-section-label">
                    Connected Business Map items ({selectedNeighbors.length})
                  </div>
                  <div className="sm-pill-group">
                    {selectedNeighbors.map((nbr) => (
                      <button
                        key={nbr.id}
                        type="button"
                        className="sm-chip-btn sm-btn-xs"
                        onClick={() => onSelectCard?.(nbr.id)}
                      >
                        {nbr.name || nbr.title}
                      </button>
                    ))}
                  </div>
                </section>
              )}

              <div className="sm-pill-group">
                {typeof onOpenHistory === 'function' && (
                  <button
                    type="button"
                    className="sm-btn sm-btn-xs"
                    onClick={() => onOpenHistory(selectedCard.id)}
                  >
                    Sources &amp; History
                  </button>
                )}
                {typeof onOpenEntity === 'function' && (
                  <button
                    type="button"
                    className="sm-btn sm-btn-xs"
                    onClick={() => onOpenEntity(selectedCard.id)}
                  >
                    Explore links
                  </button>
                )}
              </div>
            </div>
          )}
        </aside>
      )}
    </div>
  )
}
