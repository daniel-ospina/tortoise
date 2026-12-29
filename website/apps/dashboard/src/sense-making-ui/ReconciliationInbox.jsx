import { useEffect, useState } from 'react'
import {
  driftSyncActionLabel,
  formatLastSyncedAgo,
  plainSignalCredibilityLabel,
  safeExternalUrl,
} from './vocabulary.js'
import './reconciliation.css'

const filters = {
  '': 'All',
  held: 'Held Entities',
  unmerge: 'Unmerge',
  contradiction: 'Contradictions',
  drift: 'Canonical Drift',
  contested: 'Contested Supersessions',
  link: 'Link Candidates',
  clarify: 'Clarify',
}

const actions = {
  held: ['merge', 'keep_separate'],
  unmerge: ['unmerge'],
  contradiction: ['accept'],
  drift: ['sync'],
  contested: ['accept', 'keep_contested', 'reject'],
  link: ['accept'],
  clarify: ['accept'],
}

const labels = {
  merge: 'Merge',
  keep_separate: 'Keep Separate',
  unmerge: 'Unmerge',
  accept: 'Accept',
  keep_contested: 'Keep Contested',
  reject: 'Keep previous',
  snooze: 'Snooze',
  dismiss: 'Dismiss',
}

const undoLabels = {
  merge: 'Undo merge',
  snooze: 'Unsnooze',
  dismiss: 'Restore',
  unmerge: 'Undo unmerge',
}

function OfficialState({ value }) {
  if (!value || typeof value !== 'object') return <span>{String(value ?? 'No recorded value')}</span>
  return (
    <dl className="sm-reconcile-fields">
      {Object.entries(value).map(([key, entry]) => (
        <div key={key}>
          <dt>{key}</dt>
          <dd>{entry && typeof entry === 'object' ? JSON.stringify(entry) : String(entry ?? '—')}</dd>
        </div>
      ))}
    </dl>
  )
}

function Source({ source, fallback, children, officialState }) {
  const { label, value, sourceDate, tier, quote, url, independence } = source || {}
  const href = safeExternalUrl(url)
  return (
    <section className="sm-reconcile-source" aria-label={label || fallback}>
      <div className="sm-pill-group">
        <strong>{label || fallback}</strong>
        {tier && <span className="sm-pill">{plainSignalCredibilityLabel(tier) || tier}</span>}
        {independence && <span className="sm-pill">{independence}</span>}
      </div>
      {children}
      <div className="sm-reconcile-value">
        {officialState === undefined ? value || 'No recorded value' : <OfficialState value={officialState} />}
      </div>
      {quote && <blockquote>{quote}</blockquote>}
      <div className="sm-pill-group sm-dim">
        {sourceDate && <time dateTime={sourceDate}>{sourceDate}</time>}
        {href && <a href={href} target="_blank" rel="noopener noreferrer">View source ↗</a>}
      </div>
    </section>
  )
}

function Comparison({ item, onAction, disabled }) {
  const [selection, setSelection] = useState('')
  const { kind, candidates = [], capabilities, system_name: system } = item
  const multiple = kind === 'held' && candidates.length > 1
  const chosen = multiple ? candidates.find((candidate) => candidate.id === selection) : candidates[0]
  const right = multiple
    ? chosen?.source || { label: 'Possible match', value: chosen?.name || 'Select a record to compare' }
    : item.right
  const left = multiple ? { ...item.left, independence: right.independence } : item.left
  const impactUrl = safeExternalUrl(multiple ? chosen?.workspace_url : item.workspace_url)
  const isDrift = kind === 'drift'
  const primary = item.clarify_kind === 'entity_hold' && !candidates.length
    ? ['keep_separate']
    : actions[kind] || []
  return (
    <article className="sm-card" aria-label={item.title} tabIndex={0}>
      <div className="sm-card-header">
        <h3 className="sm-card-title">
          {item.title}{item.entity_name && ` · ${item.entity_name}`}
        </h3>
        <span className="sm-dim">{filters[kind]}</span>
      </div>
      {item.relation === 'IMPL' && <p>Proposed connection — the first statement supports the second.</p>}
      {kind === 'contradiction' && <p>Accept to confirm that these sources disagree.</p>}
      <div className="sm-reconcile-pair">
        <Source source={left} fallback="Source A" officialState={item.official_state}>
          {isDrift && <strong>Official state</strong>}
          {isDrift && <span className="sm-dim">{formatLastSyncedAgo(item.last_synced_at)}</span>}
        </Source>
        <Source source={right} fallback="Source B">
          {multiple && (
            <select
              className="sm-select"
              aria-label="Choose a match"
              value={chosen?.id || ''}
              onChange={(event) => setSelection(event.target.value)}
              disabled={disabled}
            >
              <option value="">Choose a match</option>
              {candidates.map(({ id, name }) => <option key={id} value={id}>{name || id}</option>)}
            </select>
          )}
          {isDrift && Number.isFinite(item.reality_confidence) && (
            <span className="sm-dim">Reality confidence {Math.round(item.reality_confidence * 100)}%</span>
          )}
        </Source>
      </div>
      <div className="sm-pill-group sm-dim">
        {Number.isFinite(item.affected_count) && (
          <span>{item.affected_count} connected {item.affected_count === 1 ? 'record' : 'records'}</span>
        )}
        {impactUrl && <a href={impactUrl} target="_blank" rel="noopener noreferrer">Inspect impact ↗</a>}
      </div>
      {capabilities?.can_write === true ? (
        <div className="sm-pill-group">
          {[...primary, 'snooze', 'dismiss'].map((action) => {
            const permitted = action === 'sync'
              ? capabilities.can_writeback === true
              : !primary.includes(action) || capabilities.can_promote === true
            const needsChoice = action === 'merge' && multiple && !chosen
            return (
              <button
                key={action}
                type="button"
                disabled={disabled || !permitted || needsChoice}
                title={permitted ? undefined : 'You do not have permission for this action.'}
                className={action === primary[0] ? 'sm-btn primary' : 'sm-btn'}
                onClick={() => onAction(item, action, action === 'merge' ? (chosen?.id ?? item.pair_ids?.[1]) : undefined)}
              >
                {action === 'sync' ? driftSyncActionLabel(system) : labels[action]}
              </button>
            )
          })}
        </div>
      ) : <span className="sm-dim">Read only</span>}
    </article>
  )
}

function navigateCards(event) {
  if (event.target.tagName !== 'ARTICLE' || !['ArrowDown', 'ArrowUp'].includes(event.key)) return
  const next = event.key === 'ArrowDown' ? event.target.nextElementSibling : event.target.previousElementSibling
  if (next) {
    event.preventDefault()
    next.focus()
  }
}

export function ReconciliationInbox({ api, onVerdict, onWriteback, syncBusy, syncNotice }) {
  const [kind, setKind] = useState('')
  const [showAll, setShowAll] = useState(false)
  const [revision, setRevision] = useState(0)
  const [queue, setQueue] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [receipts, setReceipts] = useState([])
  const [notice, setNotice] = useState('')
  const [synced, setSynced] = useState(false)
  const disabled = busy || syncBusy

  useEffect(() => {
    let current = true
    api.getReconciliationInbox({ kind, showAll }).then((data) => {
      if (!current) return
      if (!Array.isArray(data?.items)) throw new Error('The review queue is unavailable.')
      setQueue(data)
    }).catch((err) => {
      if (current) setError(err.message || 'Could not load items for review.')
    })
    return () => { current = false }
  }, [api, kind, showAll, revision])

  function refresh() {
    setError('')
    setQueue(null)
    setRevision((n) => n + 1)
  }

  async function resolve(item, verdict, targetId, undoId) {
    setBusy(true)
    setNotice('')
    setSynced(verdict === 'sync')
    try {
      if (verdict === 'sync') {
        await onWriteback(item)
      } else {
        const { id, kind: itemKind, title } = item
        const result = await onVerdict({ id, kind: itemKind, verdict, target_id: targetId, undo_id: undoId })
        if (undoId) {
          setReceipts((previous) => previous.filter((entry) => entry.undoId !== undoId))
          setNotice('Action undone.')
        } else if (result?.undo_id) {
          setReceipts((previous) => [{ id, kind: itemKind, title, verdict, undoId: result.undo_id }, ...previous])
        } else {
          setNotice('Response recorded.')
        }
      }
      refresh()
    } catch {
      // MapView.runWrite owns the error banner. Retain both card and undo receipt for retry.
    } finally {
      setBusy(false)
    }
  }

  const items = queue?.items || []
  const available = [...receipts, ...(queue?.deferred || []).filter(
    (saved) => !receipts.some((entry) => entry.undoId === saved.undoId),
  )]
  return (
    <section className="sm-reconcile" aria-label="Reconciliation inbox">
      <div className="sm-card-header">
        <h2 className="sm-card-title">Review changes</h2>
        {queue && <span className="sm-dim">{items.length} of {queue.total_open} · Highest impact first</span>}
      </div>
      <div className="sm-pill-group" role="group" aria-label="Filter by type">
        {Object.entries(filters).map(([key, label]) => (
          <button
            key={key}
            type="button"
            className={`sm-chip-btn ${key === kind ? 'active' : ''}`}
            aria-pressed={key === kind}
            disabled={disabled}
            onClick={() => {
              if (kind === key) return
              setKind(key)
              setShowAll(false)
              refresh()
            }}
          >
            {label}
            {queue?.counts?.[key] != null && <span aria-hidden="true">{queue.counts[key]}</span>}
          </button>
        ))}
      </div>
      {available.map((receipt) => (
        <div key={receipt.undoId} className="sm-banner" role="status">
          <span>{labels[receipt.verdict]} · {receipt.title}</span>
          <button
            type="button"
            className="sm-btn primary"
            disabled={disabled}
            onClick={() => resolve(receipt, 'undo', undefined, receipt.undoId)}
          >
            {undoLabels[receipt.verdict] || 'Undo'}
          </button>
        </div>
      ))}
      {(notice || (synced && syncNotice)) && <div role="status">{notice || syncNotice}</div>}
      {error ? (
        <div role="alert" className="sm-banner error">
          {error}
          <button type="button" className="sm-btn" onClick={refresh}>Retry</button>
        </div>
      ) : !queue ? (
        <p role="status">Loading items for review…</p>
      ) : !items.length ? (
        <p role="status">Nothing needs review here.</p>
      ) : (
        <div className="sm-reconcile-cards" onKeyDown={navigateCards}>
          {items.map((item) => (
            <Comparison key={item.id} item={item} onAction={resolve} disabled={disabled} />
          ))}
        </div>
      )}
      {queue && (showAll || queue.total_open > items.length) && (
        <button type="button" className="sm-btn" disabled={disabled} onClick={() => {
          setShowAll(!showAll)
          refresh()
        }}>
          {showAll ? 'Show top 5' : 'Show all'}
        </button>
      )}
    </section>
  )
}
