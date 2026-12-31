// SettingsIntegrationsMenu.jsx — Stage 5 (#17585 / D19 Option A + 8+ integrations):
// Compact single-line connected integrations directory (scaling smoothly to
// 8-20+ integrations with search + status filters) + prominent
// `+ Connect data source` button opening a searchable, category-filtered picker
// menu (All, Work & Docs, Analytics & BI, Upload) with direct `Upload files`
// shortcut to Knowledge → Sources and `#15900` one-click demand capture.
//
// Copy discipline: always uses "Organization", never "workspace".
import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  CATALOG_ALL,
  INTEGRATION_CATEGORY,
  INTEREST_STATE,
  comingSoonTiles,
  tileActionLabel,
  tileMark,
} from './integrationsGrid.js'
import {
  applyBackgroundInert,
  containTabFocus,
  deferRestoreFocus,
  rememberRestoreTarget,
} from './dialogFocus.js'
import { connectorStatusLabel, connectorTileStatus } from './hostedConnectors.js'

const PICKER_CATEGORIES = Object.freeze([
  Object.freeze({ id: CATALOG_ALL, label: 'All' }),
  Object.freeze({ id: INTEGRATION_CATEGORY.WORK_DOCS, label: 'Work & Docs' }),
  Object.freeze({ id: INTEGRATION_CATEGORY.ANALYTICS_BI, label: 'Analytics & BI' }),
  Object.freeze({ id: 'upload', label: 'Upload' }),
])

const STATUS_FILTERS = Object.freeze([
  Object.freeze({ id: 'all', label: 'All' }),
  Object.freeze({ id: 'active', label: 'Active' }),
  Object.freeze({ id: 'attention', label: 'Needs attention' }),
  Object.freeze({ id: 'paused', label: 'Paused' }),
])

/**
 * Pure builder for the compact connected-integrations list shown in
 * Settings → Integrations. Scales cleanly from 2 to 20+ integrations.
 */
export function buildCompactIntegrationRows({
  githubConnected = false,
  issuesOn = false,
  docsOn = false,
  reposCount = null,
  sessionsOn = false,
  sessionsLoading = false,
  extractOn = true,
  sessionsCount = null,
  hostedConnectors = [],
} = {}) {
  const rows = []

  // Unified GitHub row (combines Connection + Issues + Docs in one row) —
  // preserve unknown state when policy is loading or unavailable.
  const githubKnown = typeof githubConnected === 'boolean'
  const ghActive = githubKnown && githubConnected && (issuesOn || docsOn)
  const ghStatus = !githubKnown ? 'attention' : (!githubConnected ? 'attention' : (ghActive ? 'active' : 'paused'))
  const ghParts = []
  if (!githubKnown) {
    ghParts.push(sessionsLoading ? 'Loading GitHub status…' : 'GitHub status unavailable')
  } else if (!githubConnected) {
    ghParts.push('Not connected — connect OAuth to sync issues & docs')
  } else {
    if (reposCount != null) ghParts.push(`${reposCount} ${reposCount === 1 ? 'repo' : 'repos'}`)
    const enabledStreams = []
    if (issuesOn) enabledStreams.push('Issues')
    if (docsOn) enabledStreams.push('Docs')
    ghParts.push(enabledStreams.length ? `Syncing ${enabledStreams.join(' & ')}` : 'Connected · sync paused')
  }
  rows.push({
    id: 'github',
    name: 'GitHub',
    category: INTEGRATION_CATEGORY.WORK_DOCS,
    logo: '/marks/github.svg',
    mark: 'Gh',
    status: ghStatus,
    statusLabel: !githubKnown ? (sessionsLoading ? 'Loading' : 'Unavailable') : (!githubConnected ? 'Not connected' : (ghActive ? 'Active' : 'Paused')),
    statusKnown: githubKnown,
    statusLoading: !githubKnown && Boolean(sessionsLoading),
    connected: githubKnown ? githubConnected : null,
    scopeSummary: ghParts.join(' · '),
    actionLabel: !githubKnown || githubConnected ? 'Configure' : 'Connect',
  })

  // Agent session recording row — preserve unknown state when policy is loading
  // or unavailable so failed reads never claim recording is paused.
  const sessionsKnown = typeof sessionsOn === 'boolean'
  const sessParts = !sessionsKnown
    ? [sessionsLoading ? 'Loading recording status…' : 'Recording status unavailable']
    : [
      sessionsOn ? 'Recording on' : 'Recording paused',
      sessionsOn ? (extractOn ? 'auto-extract on' : 'extract paused') : 'new sessions ignored',
    ]
  if (typeof sessionsCount === 'number') {
    sessParts.push(`${sessionsCount} captured`)
  }
  rows.push({
    id: 'agent_sessions',
    name: 'Agent session recording',
    searchKeywords: 'Agent sessions session recording capture',
    category: INTEGRATION_CATEGORY.WORK_DOCS,
    logo: null,
    mark: 'S',
    status: !sessionsKnown ? 'attention' : (sessionsOn ? 'active' : 'paused'),
    statusLabel: !sessionsKnown ? (sessionsLoading ? 'Loading' : 'Unavailable') : (sessionsOn ? 'Active' : 'Paused'),
    statusKnown: sessionsKnown,
    statusLoading: !sessionsKnown && Boolean(sessionsLoading),
    connected: sessionsKnown ? true : null,
    scopeSummary: sessParts.join(' · '),
    actionLabel: 'Configure',
    showSessionsLink: true,
  })

  // Hosted connectors (PostHog, Stripe, Linear, HubSpot, etc.)
  for (const c of Array.isArray(hostedConnectors) ? hostedConnectors : []) {
    if (!c || !c.source_type) continue
    const tileSt = connectorTileStatus(c)
    const connected = Boolean(c.connected)
    const configured = Boolean(c.configured)
    const hasError = c.sync_status === 'error' || c.sync_status === 'failed'
    if (!connected && !configured) continue
    const status = hasError ? 'attention' : (configured ? 'active' : 'attention')
    rows.push({
      id: `hosted:${c.source_type}`,
      sourceType: c.source_type,
      name: c.name || c.source_type,
      category: INTEGRATION_CATEGORY.ANALYTICS_BI,
      logo: c.icon_data_url || null,
      mark: String(c.name || c.source_type).slice(0, 2),
      status,
      statusLabel: hasError ? 'Needs attention' : connectorStatusLabel(c) || (tileSt === 'on' ? 'Active' : 'Connected'),
      statusKnown: true,
      statusLoading: false,
      connected: true,
      scopeSummary: hasError
        ? (c.last_sync_at
          ? `Sync failed · last succeeded ${new Date(c.last_sync_at).toLocaleDateString()}`
          : (configured ? 'Sync failed — check configuration' : 'Connection error — finish configuration'))
        : (c.last_sync_at
          ? `Last sync ${new Date(c.last_sync_at).toLocaleDateString()}`
          : (configured ? 'Connected & syncing' : 'Connected — finish configuration')),
      actionLabel: 'Configure',
    })
  }

  return rows
}

export function filterCompactIntegrationRows(rows = [], { query = '', status = 'all' } = {}) {
  const q = String(query || '').trim().toLowerCase()
  return (Array.isArray(rows) ? rows : []).filter((row) => {
    if (status !== 'all' && row.status !== status) return false
    if (!q) return true
    const idText = String(row.id || '').toLowerCase()
    return String(row.name || '').toLowerCase().includes(q)
      || String(row.scopeSummary || '').toLowerCase().includes(q)
      || String(row.searchKeywords || '').toLowerCase().includes(q)
      || idText.includes(q)
      || idText.replace(/_/g, ' ').includes(q)
  })
}

export function ConnectDataSourceModal({
  open,
  onClose,
  githubConnected = false,
  hostedConnectors = [],
  interestStates = {},
  onSelectGithub,
  onSelectSessions,
  onSelectUpload,
  onSelectHostedConnector,
  onSelectComingSoon,
}) {
  const [query, setQuery] = useState('')
  const [category, setCategory] = useState(CATALOG_ALL)
  const dialogRef = useRef(null)
  const searchRef = useRef(null)

  useEffect(() => {
    if (!open || typeof document === 'undefined') return undefined
    const el = dialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    if (searchRef.current && typeof searchRef.current.focus === 'function') {
      searchRef.current.focus()
    } else if (typeof el.focus === 'function') {
      el.focus()
    }
    return () => release()
  }, [open])

  const catalogItems = useMemo(() => {
    const items = [
      {
        id: 'github',
        name: 'GitHub',
        category: INTEGRATION_CATEGORY.WORK_DOCS,
        logo: '/marks/github.svg',
        mark: 'Gh',
        desc: 'Sync repositories, issues, pull requests, and markdown docs.',
        badge: typeof githubConnected !== 'boolean' ? 'Unavailable' : (githubConnected ? 'Connected' : 'Ready'),
        kind: 'github',
      },
      {
        id: 'agent_sessions',
        name: 'Agent session recording',
        category: INTEGRATION_CATEGORY.WORK_DOCS,
        logo: null,
        mark: 'S',
        desc: 'Capture agent transcripts automatically into your Organization graph.',
        badge: 'Built-in',
        kind: 'sessions',
      },
      {
        id: 'upload_files',
        name: 'Upload files',
        category: 'upload',
        logo: null,
        mark: '↑',
        desc: 'Upload PDFs, DOCX, Markdown, VTT/SRT transcripts, CSV, or spreadsheets.',
        badge: 'Knowledge → Sources',
        kind: 'upload',
      },
    ]

    for (const c of Array.isArray(hostedConnectors) ? hostedConnectors : []) {
      if (!c || !c.source_type) continue
      items.push({
        id: `hosted:${c.source_type}`,
        sourceType: c.source_type,
        name: c.name || c.source_type,
        category: INTEGRATION_CATEGORY.ANALYTICS_BI,
        logo: c.icon_data_url || null,
        mark: String(c.name || c.source_type).slice(0, 2),
        desc: c.description || 'Sync analytics and operational metrics into your Organization.',
        badge: c.connected ? 'Connected' : 'Ready',
        kind: 'hosted',
      })
    }

    for (const t of comingSoonTiles()) {
      const m = tileMark(t)
      const label = tileActionLabel(t, { interestStates })
      items.push({
        id: t.key,
        tileKey: t.key,
        name: t.name,
        category: t.category || INTEGRATION_CATEGORY.WORK_DOCS,
        logo: m.kind === 'logo' ? m.src : null,
        mark: m.kind === 'monogram' ? m.text : String(t.name).slice(0, 2),
        desc: 'Coming soon — click to record interest for this Organization.',
        badge: label,
        recorded: interestStates[t.key] === INTEREST_STATE.RECORDED,
        kind: 'coming-soon',
      })
    }
    return items
  }, [githubConnected, hostedConnectors, interestStates])

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    return catalogItems.filter((item) => {
      if (category !== CATALOG_ALL && item.category !== category) return false
      if (!q) return true
      const idText = String(item.id || '').toLowerCase()
      return item.name.toLowerCase().includes(q)
        || item.desc.toLowerCase().includes(q)
        || idText.includes(q)
        || idText.replace(/_/g, ' ').includes(q)
    })
  }, [catalogItems, query, category])

  if (!open) return null

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div
        className="modal connect-source-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="connect-source-modal-title"
        ref={dialogRef}
        tabIndex={-1}
        onClick={(e) => e.stopPropagation()}
        onKeyDown={(e) => {
          if (e.key === 'Tab') {
            if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault()
          } else if (e.key === 'Escape') {
            onClose()
          }
        }}
      >
        <div className="connect-source-head">
          <div>
            <h3 id="connect-source-modal-title" style={{ margin: 0 }}>Connect a data source</h3>
            <p className="dim small" style={{ marginTop: 2 }}>
              Choose an integration or direct file upload for this Organization.
            </p>
          </div>
          <button type="button" className="ghost small" aria-label="Close" onClick={onClose}>✕</button>
        </div>

        <div className="connect-source-controls">
          <input
            ref={searchRef}
            type="search"
            className="connect-source-search"
            aria-label="Search data sources"
            placeholder="Search data sources (GitHub, Slack, Upload…)"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <div className="connect-source-cats" role="group" aria-label="Data source categories">
            {PICKER_CATEGORIES.map((cat) => (
              <button
                key={cat.id}
                type="button"
                className={`ghost small${category === cat.id ? ' integration-catalog-chip-active' : ''}`}
                aria-pressed={category === cat.id}
                onClick={() => setCategory(cat.id)}
              >
                {cat.label}
              </button>
            ))}
          </div>
        </div>

        {filtered.length === 0 ? (
          <p className="dim small" role="status" style={{ padding: '12px 0' }}>
            No matching data sources.{' '}
            <button
              type="button"
              className="ghost small"
              onClick={() => {
                setQuery('')
                setCategory(CATALOG_ALL)
                if (searchRef.current && typeof searchRef.current.focus === 'function') {
                  searchRef.current.focus()
                }
              }}
            >
              Clear filters
            </button>
          </p>
        ) : (
          <ul className="connect-source-grid" aria-label="Available data sources">
            {filtered.map((item) => (
              <li key={item.id}>
                <button
                  type="button"
                  className={`connect-source-item${item.recorded ? ' interest-recorded' : ''}`}
                  data-picker-source={item.id}
                  onClick={(e) => {
                    if (item.kind === 'github') {
                      onClose({ restoreFocus: false })
                      onSelectGithub?.()
                    } else if (item.kind === 'sessions') {
                      onClose({ restoreFocus: false })
                      onSelectSessions?.()
                    } else if (item.kind === 'upload') {
                      onClose({ restoreFocus: false })
                      onSelectUpload?.()
                    } else if (item.kind === 'hosted') {
                      onClose({ restoreFocus: false })
                      onSelectHostedConnector?.(item.sourceType)
                    } else if (item.kind === 'coming-soon') {
                      onSelectComingSoon?.(item.tileKey, e.currentTarget)
                    }
                  }}
                >
                  {item.logo
                    ? <img className="integration-mark" src={item.logo} alt="" aria-hidden="true" />
                    : <span className="integration-mark" aria-hidden="true">{item.mark}</span>}
                  <span className="connect-source-item-body">
                    <span className="connect-source-item-top">
                      <strong>{item.name}</strong>
                      <span className="badge">{item.badge}</span>
                    </span>
                    <span className="dim small">{item.desc}</span>
                  </span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  )
}

export function CompactIntegrationsDirectory({
  rows = [],
  onConnectClick,
  onConfigureRow,
  onOpenSources,
}) {
  const [query, setQuery] = useState('')
  const [statusFilter, setStatusFilter] = useState('all')
  const connectRestoreRef = useRef(null)

  const activeCount = useMemo(
    () => rows.filter((r) => r.status === 'active').length,
    [rows],
  )
  const unknownRows = useMemo(
    () => rows.filter((r) => r.statusKnown === false),
    [rows],
  )
  const connectedCount = useMemo(
    () => rows.filter((r) => r.statusKnown !== false && r.connected !== false).length,
    [rows],
  )
  const directorySummary = useMemo(() => {
    if (unknownRows.length > 0 && connectedCount === 0) {
      return unknownRows.some((r) => r.statusLoading)
        ? 'Loading integration status…'
        : 'Integration status unavailable'
    }
    const base = `${activeCount} active of ${connectedCount} connected ${connectedCount === 1 ? 'integration' : 'integrations'}`
    if (unknownRows.length > 0) {
      return `${base} · ${unknownRows.length} unavailable`
    }
    return base
  }, [activeCount, connectedCount, unknownRows])
  const filtered = useMemo(
    () => filterCompactIntegrationRows(rows, { query, status: statusFilter }),
    [rows, query, statusFilter],
  )

  return (
    <div className="compact-integrations">
      <div className="compact-integrations-head">
        <div>
          <span className="dim small">
            {directorySummary}
          </span>
        </div>
        <button
          type="button"
          className="btn-primary small"
          data-connect-data-source="true"
          onClick={(e) => {
            rememberRestoreTarget(connectRestoreRef, e.currentTarget)
            onConnectClick?.(() => deferRestoreFocus(connectRestoreRef))
          }}
        >
          + Connect data source
        </button>
      </div>

      <div className="compact-integrations-filters">
        <input
          type="search"
          className="compact-integrations-search"
          aria-label="Filter connected integrations"
          placeholder="Filter connected integrations…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <div className="compact-integrations-status-pills" role="group" aria-label="Filter by status">
          {STATUS_FILTERS.map((st) => (
            <button
              key={st.id}
              type="button"
              className={`ghost small${statusFilter === st.id ? ' integration-catalog-chip-active' : ''}`}
              aria-pressed={statusFilter === st.id}
              onClick={() => setStatusFilter(st.id)}
            >
              {st.label}
            </button>
          ))}
        </div>
      </div>

      {filtered.length === 0 ? (
        <p className="dim small" role="status" style={{ padding: '10px 0' }}>
          No integrations match this filter.
        </p>
      ) : (
        <ul className="compact-int-list" aria-label="Connected integrations">
          {filtered.map((row) => (
            <li key={row.id} className="compact-int-row" data-integration-row={row.id}>
              <div className="compact-int-lead">
                {row.logo
                  ? <img className="integration-mark compact" src={row.logo} alt="" aria-hidden="true" />
                  : <span className="integration-mark compact" aria-hidden="true">{row.mark}</span>}
                <div className="compact-int-text">
                  <div className="compact-int-title-line">
                    <strong>{row.name}</strong>
                    <span className={`ca-status-pill ${row.status}`}>{row.statusLabel}</span>
                  </div>
                  <span className="dim small compact-int-scope">{row.scopeSummary}</span>
                </div>
              </div>
              <div className="compact-int-actions">
                {row.showSessionsLink && typeof onOpenSources === 'function' && (
                  <button
                    type="button"
                    className="ghost small"
                    onClick={onOpenSources}
                  >
                    View captured sessions →
                  </button>
                )}
                <button
                  type="button"
                  className="ghost small"
                  onClick={(e) => onConfigureRow?.(row, e.currentTarget)}
                >
                  {row.actionLabel || 'Configure'}
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
