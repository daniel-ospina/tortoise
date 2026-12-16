import { useState } from 'react'
import { SpatialEdges } from './SpatialEdges.jsx'
import {
  confidenceBadgeForNode,
  displayPredicateLabel,
  measurementBadgeForNode,
  statusBadgeForNode,
} from './vocabulary.js'

const COMPARATORS = ['<=', '<', '>=', '>', '==']

export function GoalCascadeMap({
  cascade = null,
  canWrite = true,
  feeds = null,
  onZoom = null,
  onOpenDecision = null,
  onOpenHistory = null,
  onOpenConnect = null,
  onCreateTarget = null,
  onPatchEntity = null,
  onPromoteEntity = null,
  onRetractEntity = null,
  onOpenDataSources = null,
}) {
  const [zoomMode, setZoomMode] = useState('Balanced')
  const [showDrafts, setShowDrafts] = useState(true)
  const [showRelated, setShowRelated] = useState(false)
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

  if (!cascade || !cascade.root) {
    return (
      <div className="sm-root">
        <p className="sm-dim">Select a goal to view its cascade map.</p>
      </div>
    )
  }

  const root = cascade.root
  const parentContexts = Array.isArray(cascade.parent_contexts) ? cascade.parent_contexts : []
  const indicators = Array.isArray(cascade.indicators) ? cascade.indicators : []
  const orphanTargets = Array.isArray(cascade.targets) ? cascade.targets : []
  const rawNodes = Array.isArray(cascade.nodes) ? cascade.nodes : []
  const visibleNodes = rawNodes.filter((n) => showDrafts || (!n.is_draft && n.status !== 'draft'))
  const rawEdges = Array.isArray(cascade.edges) ? cascade.edges : []
  const relatedNeighbors = Array.isArray(cascade.related_neighbors) ? cascade.related_neighbors : []
  const relatedDecisions = Array.isArray(cascade.related_decisions) ? cascade.related_decisions : []
  const topics = Array.isArray(cascade.topics) ? cascade.topics : []

  const rootStatus = statusBadgeForNode(root)
  const rootMeasure = measurementBadgeForNode({ ...root, measurement_status: cascade.measurement_status || root.measurement_status })
  const rootConf = confidenceBadgeForNode(root)

  const positions = { [root.id]: { x: 380, y: 40 } }
  visibleNodes.forEach((n, idx) => {
    const colCount = Math.max(1, visibleNodes.length)
    const span = 620
    const step = span / (colCount + 1)
    positions[n.id] = { x: 70 + step * (idx + 1), y: 185 }
  })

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
          {parentContexts.length > 0 ? (
            <>
              <span className="sm-dim">Parent goals:</span>
              {parentContexts.map((p) => (
                <button
                  key={p.id}
                  type="button"
                  className="sm-chip-btn"
                  onClick={() => onZoom?.(p.id)}
                >
                  ↑ {p.title}
                </button>
              ))}
            </>
          ) : (
            <span className="sm-dim">Goal Cascade Map</span>
          )}
        </div>

        <div className="sm-pill-group">
          {['Overview', 'Balanced', 'Detailed'].map((mode) => (
            <button
              key={mode}
              type="button"
              className={`sm-chip-btn ${zoomMode === mode ? 'active' : ''}`}
              onClick={() => setZoomMode(mode)}
            >
              {mode}
            </button>
          ))}
          <button
            type="button"
            className={`sm-chip-btn ${showDrafts ? 'active' : ''}`}
            onClick={() => setShowDrafts((v) => !v)}
          >
            Drafts
          </button>
          <button
            type="button"
            className={`sm-chip-btn ${showRelated ? 'active' : ''}`}
            onClick={() => setShowRelated((v) => !v)}
          >
            Related ({relatedNeighbors.length})
          </button>
        </div>
      </div>

      <section className="sm-card focal" aria-label="Focal goal">
        <div className="sm-card-header">
          <div>
            <span className="sm-dim">{root.kind_label || 'Goal'}</span>
            {editingId === root.id ? (
              <div className="sm-pill-group" style={{ marginTop: 4 }}>
                <input
                  className="sm-input"
                  aria-label="Edit entity title"
                  value={editTitle}
                  onChange={(e) => setEditTitle(e.target.value)}
                />
                <button type="button" className="sm-btn primary" disabled={busy} onClick={() => handleSaveRename(root.id)}>Save</button>
                <button type="button" className="sm-btn" onClick={() => setEditingId(null)}>Cancel</button>
              </div>
            ) : (
              <h2 className="sm-card-title">{root.title}</h2>
            )}
          </div>

          <div className="sm-pill-group">
            {typeof onOpenHistory === 'function' && (
              <button type="button" className="sm-chip-btn" onClick={() => onOpenHistory(root.id)}>
                Sources &amp; History
              </button>
            )}
            {canWrite && (
              <>
                {typeof onOpenConnect === 'function' && (
                  <button type="button" className="sm-btn primary" onClick={() => onOpenConnect(root)}>
                    + Connect
                  </button>
                )}
                {typeof onCreateTarget === 'function' && (
                  <button type="button" className="sm-btn" onClick={() => setTargetFormOpen((v) => !v)}>
                    + Add target
                  </button>
                )}
                {typeof onPatchEntity === 'function' && editingId !== root.id && (
                  <button
                    type="button"
                    className="sm-chip-btn"
                    onClick={() => {
                      setEditingId(root.id)
                      setEditTitle(root.title || '')
                    }}
                  >
                    Rename
                  </button>
                )}
                {root.is_draft && typeof onPromoteEntity === 'function' && (
                  <button type="button" className="sm-btn primary" disabled={busy} onClick={() => handlePromote(root.id)}>
                    Publish
                  </button>
                )}
                {typeof onRetractEntity === 'function' && (
                  confirmRetractId === root.id ? (
                    <button type="button" className="sm-btn danger" disabled={busy} onClick={() => handleRetract(root.id)}>
                      Confirm retract
                    </button>
                  ) : (
                    <button type="button" className="sm-chip-btn" onClick={() => setConfirmRetractId(root.id)}>
                      Retract
                    </button>
                  )
                )}
              </>
            )}
          </div>
        </div>

        <div className="sm-pill-group">
          <span className={`sm-pill ${rootStatus.tone}`}><span>Status:</span> <span>{rootStatus.label}</span></span>
          <span className={`sm-pill ${rootMeasure.tone}`}><span>Measurement:</span> <span>{rootMeasure.label}</span></span>
          <span className={`sm-pill ${rootConf.tone}`}><span>Confidence:</span> <span>{rootConf.label}</span></span>
          {topics.map((topic) => (
            <span key={topic} className="sm-pill accent">{topic}</span>
          ))}
        </div>

        {targetFormOpen && canWrite && (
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
                  {connectedFeeds.map((cf, idx) => (
                    <option key={cf.source_id || idx} value={`${cf.source_type || 'feed'}:${cf.feed_slug || cf.source_type || 'default'}`}>
                      Connected · {cf.name || cf.feed_slug || cf.source_type}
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

        {zoomMode !== 'Overview' && (indicators.length > 0 || orphanTargets.length > 0) && (
          <div className="sm-tier-grid" aria-label="Indicators and targets">
            {indicators.map((ind) => {
              const feedLabel =
                ind.feed?.source_title
                || ind.feed?.sources?.[0]?.name
                || ind.feed?.feed_slug
                || ind.feed?.source_type
              return (
                <div key={ind.id} className="sm-card">
                  <div className="sm-card-header">
                    <div>
                      <span className="sm-dim">{ind.kind_label || 'Indicator'}</span>
                      <div style={{ fontWeight: 600 }}>{ind.title}</div>
                    </div>
                    {feedLabel && (
                      <span className="sm-pill accent">{feedLabel}</span>
                    )}
                  </div>
                {(ind.targets || []).map((tgt) => (
                  <div key={tgt.id} className="sm-dim">
                    Target: {tgt.display_text || `${tgt.comparator} ${tgt.threshold}`}
                  </div>
                ))}
                {zoomMode === 'Detailed' && (ind.readings || []).length > 0 && (
                  <div className="sm-dim">
                    Latest: {ind.readings[0].raw_value ?? ind.readings[0].value}{ind.readings[0].unit || ''}
                  </div>
                )}
                </div>
              )
            })}
            {orphanTargets.map((tgt) => (
              <div key={tgt.id} className="sm-card">
                <span className="sm-dim">Target</span>
                <div>{tgt.title || tgt.display_text}</div>
              </div>
            ))}
          </div>
        )}
      </section>

      <SpatialEdges
        edges={rawEdges}
        positions={positions}
        canWrite={canWrite}
      />

      <section aria-label="Child commitments and work">
        {visibleNodes.length === 0 ? (
          <p className="sm-dim">No child initiatives or sub-goals linked at this zoom level yet.</p>
        ) : (
          <div className="sm-tier-grid">
            {visibleNodes.map((node) => {
              const st = statusBadgeForNode(node)
              const cf = confidenceBadgeForNode(node)
              const ms = node.measurement_status ? measurementBadgeForNode(node) : null
              return (
                <article key={node.id} className="sm-card">
                  <div className="sm-card-header">
                    <div>
                      <span className="sm-dim">{node.kind_label || 'Item'}</span>
                      {editingId === node.id ? (
                        <div className="sm-pill-group">
                          <input
                            className="sm-input"
                            aria-label="Edit child title"
                            value={editTitle}
                            onChange={(e) => setEditTitle(e.target.value)}
                          />
                          <button type="button" className="sm-btn primary" disabled={busy} onClick={() => handleSaveRename(node.id)}>Save</button>
                        </div>
                      ) : (
                        <h3 className="sm-card-title">{node.title}</h3>
                      )}
                    </div>
                    {typeof onZoom === 'function' && (
                      <button
                        type="button"
                        className="sm-chip-btn"
                        aria-label={`Zoom into ${node.title}`}
                        onClick={() => onZoom(node.id)}
                      >
                        Zoom ↗
                      </button>
                    )}
                  </div>

                  <div className="sm-pill-group">
                    <span className={`sm-pill ${st.tone}`}><span>Status:</span> <span>{st.label}</span></span>
                    {ms && <span className={`sm-pill ${ms.tone}`}><span>Measurement:</span> <span>{ms.label}</span></span>}
                    <span className={`sm-pill ${cf.tone}`}><span>Confidence:</span> <span>{cf.label}</span></span>
                    {node.has_more_children && (
                      <span className="sm-pill accent">
                        +{node.child_count || ''} nested
                      </span>
                    )}
                  </div>

                  <div className="sm-hover-dock">
                    {typeof onOpenHistory === 'function' && (
                      <button type="button" className="sm-chip-btn" onClick={() => onOpenHistory(node.id)}>
                        History
                      </button>
                    )}
                    {canWrite && typeof onOpenConnect === 'function' && (
                      <button type="button" className="sm-chip-btn" onClick={() => onOpenConnect(node)}>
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
                      <button type="button" className="sm-btn primary" disabled={busy} onClick={() => handlePromote(node.id)}>
                        Publish
                      </button>
                    )}
                    {canWrite && typeof onRetractEntity === 'function' && (
                      confirmRetractId === node.id ? (
                        <button type="button" className="sm-btn danger" disabled={busy} onClick={() => handleRetract(node.id)}>
                          Confirm retract
                        </button>
                      ) : (
                        <button type="button" className="sm-chip-btn" onClick={() => setConfirmRetractId(node.id)}>
                          Retract
                        </button>
                      )
                    )}
                  </div>
                </article>
              )
            })}
          </div>
        )}
      </section>

      {showRelated && (
        <section className="sm-card" aria-label="Related non-epistemic links">
          <div className="sm-card-header">
            <h3 className="sm-card-title">Related links</h3>
            <span className="sm-dim">Contextual only — never rolls up confidence</span>
          </div>
          {relatedNeighbors.length === 0 ? (
            <p className="sm-dim">No related neighbors at this scope.</p>
          ) : (
            <div className="sm-pill-group">
              {relatedNeighbors.map((rel) => (
                <div key={rel.id} className="sm-edge-pill">
                  <span>{rel.title}</span>
                  <span className="sm-dim">{displayPredicateLabel({ display_label: rel.edge_label, predicate: 'related' })}</span>
                  {typeof onZoom === 'function' && (
                    <button type="button" className="sm-chip-btn" onClick={() => onZoom(rel.id)}>Open</button>
                  )}
                  {canWrite && typeof onOpenConnect === 'function' && (
                    <button type="button" className="sm-chip-btn" onClick={() => onOpenConnect(root, { toEntity: rel })}>
                      Promote
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {relatedDecisions.length > 0 && (
        <section className="sm-card" aria-label="Related decisions">
          <span className="sm-dim">Related decisions</span>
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
                  {dec.title}
                </button>
              )
            })}
          </div>
        </section>
      )}
    </div>
  )
}
