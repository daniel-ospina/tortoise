import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  ConnectComposer,
  DecisionArgumentGraph,
  GoalCascadeMap,
  HistoryDrawer,
  confidenceBadgeForNode,
  statusBadgeForNode,
} from './sense-making-ui/index.js'
import { createWorkspaceApi } from './workspaceApi.js'
import { buildMapHash } from './workspaceRoute.js'

function connectedIdsForSource(sourceId, edges = []) {
  const out = new Set([sourceId])
  for (const e of edges) {
    if (e.from_id === sourceId && e.to_id) out.add(e.to_id)
    if (e.to_id === sourceId && e.from_id) out.add(e.from_id)
  }
  return out
}

export function MapView({
  orgId,
  graphs = [],
  initialRoute = null,
  fetchImpl = null,
  onNavigateHash = null,
  onOpenDataSources = null,
}) {
  const [graphId, setGraphId] = useState(initialRoute?.graphId || 'default')
  const [mode, setMode] = useState(
    initialRoute?.kind === 'decision' ? 'decision' : (initialRoute?.kind === 'entity' ? 'entity' : 'goal'),
  )
  const [selectedGoalId, setSelectedGoalId] = useState(
    initialRoute?.kind === 'goal' ? initialRoute.id : null,
  )
  const [selectedDecisionId, setSelectedDecisionId] = useState(
    initialRoute?.kind === 'decision' ? initialRoute.id : null,
  )
  const [selectedEntityId, setSelectedEntityId] = useState(
    initialRoute?.kind === 'entity' ? initialRoute.id : null,
  )

  const [goals, setGoals] = useState([])
  const [decisions, setDecisions] = useState([])
  const [feeds, setFeeds] = useState(null)
  const [cascade, setCascade] = useState(null)
  const [decisionGraph, setDecisionGraph] = useState(null)
  // Capabilities arrive with the first workspace read; default to read-only so a
  // viewer never sees write controls flash before the server answers (#15703).
  const [canWrite, setCanWrite] = useState(false)
  const [loadedOnce, setLoadedOnce] = useState(false)
  const [loading, setLoading] = useState(false)
  const [unavailableError, setUnavailableError] = useState('')
  const [actionError, setActionError] = useState('')
  const [copiedNotice, setCopiedNotice] = useState('')

  const [connectState, setConnectState] = useState(null)
  const [pickModeActive, setPickModeActive] = useState(false)
  const [historyState, setHistoryState] = useState({ data: null, loading: false, error: '' })
  const [firstGoalTitle, setFirstGoalTitle] = useState('')
  const [createGoalOpen, setCreateGoalOpen] = useState(false)

  const loadSeqRef = useRef(0)
  const historySeqRef = useRef(0)

  useEffect(() => {
    historySeqRef.current += 1
    setHistoryState((prev) => (
      prev.data || prev.loading || prev.error
        ? { data: null, loading: false, error: '' }
        : prev
    ))
  }, [graphId])

  useEffect(() => {
    if (!connectState || connectState.targetEdge) {
      setPickModeActive(false)
    }
  }, [connectState])

  useEffect(() => {
    if (!initialRoute) return
    setGraphId(initialRoute.graphId || 'default')
    if (initialRoute.kind === 'decision' && initialRoute.id) {
      setMode('decision')
      setSelectedDecisionId(initialRoute.id)
      setSelectedEntityId(null)
    } else if (initialRoute.kind === 'goal' && initialRoute.id) {
      setMode('goal')
      setSelectedGoalId(initialRoute.id)
      setSelectedEntityId(null)
    } else if (initialRoute.kind === 'entity' && initialRoute.id) {
      // `#/map/entity/<id>` is a non-goal entity deep link (claims, items): render
      // the item view, not the Goal Cascade Map focal-goal view.
      setMode('entity')
      setSelectedEntityId(initialRoute.id)
      setSelectedGoalId(null)
      setSelectedDecisionId(null)
    } else {
      setMode('goal')
      setSelectedGoalId(null)
      setSelectedDecisionId(null)
      setSelectedEntityId(null)
    }
  }, [initialRoute])

  const api = useMemo(
    () => createWorkspaceApi({ orgId, graphId, fetchImpl }),
    [orgId, graphId, fetchImpl],
  )

  const reloadWorkspace = useCallback(async () => {
    if (!orgId) return
    const seq = ++loadSeqRef.current
    setLoading(true)
    setUnavailableError('')
    try {
      const [gRes, dRes, fRes] = await Promise.all([
        api.listGoals(),
        api.listDecisions(),
        api.getFeeds().catch(() => ({ connected: [], catalog: [] })),
      ])
      if (loadSeqRef.current !== seq) return
      const gList = Array.isArray(gRes?.goals) ? gRes.goals : []
      const dList = Array.isArray(dRes?.decisions) ? dRes.decisions : []
      setGoals(gList)
      setDecisions(dList)
      setFeeds(fRes)

      const caps = gRes?.capabilities || dRes?.capabilities
      if (caps && typeof caps.can_write === 'boolean') {
        setCanWrite(caps.can_write)
      }

      if (mode === 'decision') {
        const targetDid = selectedDecisionId || dList[0]?.decision_id || dList[0]?.id || null
        if (targetDid) {
          try {
            const dGraph = await api.getDecisionGraph(targetDid)
            if (loadSeqRef.current !== seq) return
            setDecisionGraph(dGraph)
            setCascade(null)
            if (typeof dGraph?.capabilities?.can_write === 'boolean') {
              setCanWrite(dGraph.capabilities.can_write)
            }
            if (!selectedDecisionId) setSelectedDecisionId(targetDid)
          } catch (err) {
            if (loadSeqRef.current !== seq) return
            if (err?.status === 403 || err?.status === 404) {
              setUnavailableError('Requested decision is not found or unavailable in this graph.')
              setDecisionGraph(null)
            } else {
              setActionError(err?.message || 'Could not load decision graph.')
            }
          }
        } else {
          setDecisionGraph(null)
        }
      } else if (mode === 'entity') {
        setCascade(null)
        setDecisionGraph(null)
        if (selectedEntityId) {
          setHistoryState({ data: null, loading: true, error: '' })
          try {
            const hist = await api.getEntityHistory(selectedEntityId)
            if (loadSeqRef.current !== seq) return
            setHistoryState({ data: hist, loading: false, error: '' })
          } catch (err) {
            if (loadSeqRef.current !== seq) return
            setHistoryState({ data: null, loading: false, error: '' })
            if (err?.status === 403 || err?.status === 404) {
              setUnavailableError('Requested item is not found or unavailable in this graph.')
            } else {
              setActionError(err?.message || 'Could not load item.')
            }
          }
        }
      } else {
        const targetGid = selectedGoalId || gList[0]?.id || null
        if (targetGid) {
          try {
            const cRes = await api.getGoalCascade(targetGid, 2)
            if (loadSeqRef.current !== seq) return
            setCascade(cRes)
            setDecisionGraph(null)
            if (typeof cRes?.capabilities?.can_write === 'boolean') {
              setCanWrite(cRes.capabilities.can_write)
            }
            if (!selectedGoalId) setSelectedGoalId(targetGid)
          } catch (err) {
            if (loadSeqRef.current !== seq) return
            if (err?.status === 403 || err?.status === 404) {
              setUnavailableError('Requested item is not found or unavailable in this graph.')
              setCascade(null)
            } else {
              setActionError(err?.message || 'Could not load goal cascade.')
            }
          }
        } else {
          setCascade(null)
        }
      }
    } catch (err) {
      if (loadSeqRef.current !== seq) return
      setActionError(err?.message || 'Could not load knowledge map.')
    } finally {
      if (loadSeqRef.current === seq) {
        setLoading(false)
        setLoadedOnce(true)
      }
    }
  }, [api, orgId, mode, selectedGoalId, selectedDecisionId, selectedEntityId])

  useEffect(() => {
    setCascade(null)
    setDecisionGraph(null)
    setConnectState(null)
    setPickModeActive(false)
    setHistoryState({ data: null, loading: false, error: '' })
    reloadWorkspace()
  }, [reloadWorkspace])

  // A different org or graph means different capabilities — do not carry the
  // previous role's write permission across until the new read answers.
  useEffect(() => {
    setCanWrite(false)
  }, [orgId, graphId])

  function syncRoute(nextKind, nextId, nextGraph = graphId) {
    if (typeof onNavigateHash !== 'function') return
    onNavigateHash(buildMapHash({ kind: nextKind, id: nextId, graphId: nextGraph }))
  }

  const runWrite = useCallback(async (fn) => {
    setActionError('')
    try {
      const res = await fn()
      await reloadWorkspace()
      return res
    } catch (err) {
      setActionError(err?.message || 'Action was rejected by the server.')
      // Rethrow so callers do not treat a rejected write as success (e.g. a failed
      // Retract must not show a green "retracted" notice or close the editor).
      throw err
    }
  }, [reloadWorkspace])

  const handleSearch = useCallback((q) => api.search(q), [api])
  const handleFetchCandidates = useCallback((req) => api.getCandidates(req), [api])
  const handleConnect = useCallback((body) => runWrite(() => api.linkRelation(body)), [api, runWrite])
  const handleMitigate = useCallback((body) => runWrite(() => api.mitigateRelation(body)), [api, runWrite])
  const handleCloseConnect = useCallback(() => {
    setConnectState(null)
    setPickModeActive(false)
  }, [])

  async function handleCreateFirstGoal(e) {
    e.preventDefault()
    if (!firstGoalTitle.trim()) return
    let res = null
    try {
      res = await runWrite(() =>
        api.createGoal({
          title: firstGoalTitle.trim(),
          kind: 'core:goal',
        }),
      )
    } catch {
      // The action banner is set by runWrite; keep the form open for a retry.
      return
    }
    const newId = res?.goal_id || res?.id
    if (newId) {
      setFirstGoalTitle('')
      setCreateGoalOpen(false)
      setMode('goal')
      setSelectedGoalId(newId)
      syncRoute('goal', newId)
    }
  }

  async function handleCopyShareLink() {
    const activeKind = mode === 'decision' ? 'decision' : (mode === 'entity' ? 'entity' : (cascade ? 'goal' : 'index'))
    const activeId = mode === 'decision' ? selectedDecisionId : (mode === 'entity' ? selectedEntityId : selectedGoalId)
    const hash = buildMapHash({ kind: activeKind, id: activeId, graphId })
    if (typeof onNavigateHash === 'function') onNavigateHash(hash)
    const fullUrl =
      typeof window !== 'undefined'
        ? `${window.location.origin}${window.location.pathname}${hash}`
        : hash
    try {
      if (navigator?.clipboard?.writeText) {
        await navigator.clipboard.writeText(fullUrl)
        setCopiedNotice('Copied share link')
        setTimeout(() => setCopiedNotice(''), 2000)
      }
    } catch {
      setCopiedNotice(hash)
    }
  }

  async function handleOpenHistory(entityId) {
    const seq = ++historySeqRef.current
    setConnectState(null)
    setPickModeActive(false)
    setHistoryState({ data: null, loading: true, error: '' })
    try {
      const data = await api.getEntityHistory(entityId)
      if (historySeqRef.current !== seq) return
      setHistoryState({ data, loading: false, error: '' })
    } catch (err) {
      if (historySeqRef.current !== seq) return
      setHistoryState({ data: null, loading: false, error: err?.message || 'Could not load history.' })
    }
  }

  // The Day-1 CTA belongs only to a SUCCESSFUL empty read: not before the first
  // load, not while loading, and not beside an error banner.
  const isEmptyGraph =
    loadedOnce && !loading && goals.length === 0 && decisions.length === 0 && !unavailableError && !actionError

  const hasSpatialCanvas = (mode === 'goal' && cascade) || (mode === 'decision' && decisionGraph)
  const historyOpen = Boolean(historyState.data || historyState.loading || historyState.error)

  const pickMode = useMemo(() => {
    if (!pickModeActive || !connectState?.fromEntity || connectState.targetEdge || !hasSpatialCanvas) {
      return null
    }
    const activeEdges = mode === 'decision' ? (decisionGraph?.edges || []) : (cascade?.edges || [])
    return {
      active: true,
      sourceId: connectState.fromEntity.id,
      sourceTitle: connectState.fromEntity.title,
      disabledIds: connectedIdsForSource(connectState.fromEntity.id, activeEdges),
      onPick: (pickedNode) => {
        setConnectState((prev) => (prev ? { ...prev, toEntity: pickedNode } : prev))
        setPickModeActive(false)
      },
      onCancel: () => setPickModeActive(false),
    }
  }, [pickModeActive, connectState, hasSpatialCanvas, mode, decisionGraph?.edges, cascade?.edges])

  const externalInspector = useMemo(() => {
    if (!hasSpatialCanvas) return null
    if (connectState && canWrite) {
      return (
        <ConnectComposer
          fromEntity={connectState.fromEntity}
          toEntity={connectState.toEntity}
          targetEdge={connectState.targetEdge}
          contextView={connectState.contextView}
          defaultPredicate={connectState.defaultPredicate}
          canPickOnGraph={!connectState.targetEdge}
          pickModeActive={pickModeActive}
          onTogglePickMode={() => setPickModeActive((v) => !v)}
          onSearch={handleSearch}
          onFetchCandidates={handleFetchCandidates}
          onConnect={handleConnect}
          onMitigate={handleMitigate}
          onClose={handleCloseConnect}
        />
      )
    }
    if (historyOpen) {
      return (
        <HistoryDrawer
          history={historyState.data}
          loading={historyState.loading}
          error={historyState.error}
          onClose={() => setHistoryState({ data: null, loading: false, error: '' })}
        />
      )
    }
    return null
  }, [
    hasSpatialCanvas,
    connectState,
    canWrite,
    pickModeActive,
    handleSearch,
    handleFetchCandidates,
    handleConnect,
    handleMitigate,
    handleCloseConnect,
    historyOpen,
    historyState.data,
    historyState.loading,
    historyState.error,
  ])

  return (
    <section className="sm-root" aria-label="Knowledge Map">
      <div className="sm-toolbar">
        <div className="sm-pill-group">
          <select
            className="sm-select"
            aria-label="Active graph"
            value={graphId}
            onChange={(e) => {
              const g = e.target.value
              setGraphId(g)
              setSelectedGoalId(null)
              setSelectedDecisionId(null)
              setSelectedEntityId(null)
              setMode('goal')
              syncRoute('index', null, g)
            }}
          >
            {graphs.length === 0 && <option value="default">Default graph</option>}
            {graphs.map((g) => (
              <option key={g.graph_id} value={g.graph_id}>
                {g.name || g.graph_id}
              </option>
            ))}
          </select>

          {goals.length > 0 && (
            <select
              className="sm-select"
              aria-label="Goal selector"
              value={mode === 'goal' ? (selectedGoalId || '') : ''}
              onChange={(e) => {
                const gid = e.target.value
                if (!gid) return
                setMode('goal')
                setSelectedGoalId(gid)
                setSelectedEntityId(null)
                syncRoute('goal', gid)
              }}
            >
              <option value="">Select a goal…</option>
              {goals.map((g) => (
                <option key={g.id} value={g.id}>{g.title}</option>
              ))}
            </select>
          )}

          {decisions.length > 0 && (
            <select
              className="sm-select"
              aria-label="Decision selector"
              value={mode === 'decision' ? (selectedDecisionId || '') : ''}
              onChange={(e) => {
                const did = e.target.value
                if (!did) return
                setMode('decision')
                setSelectedDecisionId(did)
                setSelectedEntityId(null)
                syncRoute('decision', did)
              }}
            >
              <option value="">Select a decision…</option>
              {decisions.map((d) => {
                const did = d.decision_id || d.id
                return <option key={did} value={did}>{d.title}</option>
              })}
            </select>
          )}
        </div>

        <div className="sm-pill-group">
          <button type="button" className="sm-chip-btn" onClick={handleCopyShareLink}>
            {copiedNotice || 'Copy link'}
          </button>
        </div>
      </div>

      {actionError && (
        <div className="sm-banner error" role="alert">
          <span>{actionError}</span>
          <button type="button" className="sm-chip-btn" onClick={() => setActionError('')}>Dismiss</button>
        </div>
      )}

      {unavailableError && (
        <div className="sm-card" role="status">
          <p>{unavailableError}</p>
        </div>
      )}

      {isEmptyGraph && (
        <div className="sm-card">
          <h3 className="sm-card-title">Start mapping goals &amp; decisions</h3>
          <p className="sm-dim">Your graph does not have any goals or decisions yet.</p>
          <div className="sm-pill-group">
            {canWrite && (
              <button type="button" className="sm-btn primary" onClick={() => setCreateGoalOpen((v) => !v)}>
                + Create your first Goal
              </button>
            )}
            {typeof onOpenDataSources === 'function' && (
              <button type="button" className="sm-btn" onClick={onOpenDataSources}>
                Connect Data sources →
              </button>
            )}
          </div>
          {createGoalOpen && canWrite && (
            <form className="sm-form-panel" onSubmit={handleCreateFirstGoal}>
              <label className="sm-field">
                <span>Goal title</span>
                <input
                  className="sm-input"
                  value={firstGoalTitle}
                  onChange={(e) => setFirstGoalTitle(e.target.value)}
                  placeholder="e.g. Achieve 99.9% checkout reliability"
                  required
                />
              </label>
              <button type="submit" className="sm-btn primary">Create Goal</button>
            </form>
          )}
        </div>
      )}

      {mode === 'entity' && (
        <section className="sm-card" aria-label="Item view">
          <div className="sm-card-header">
            <div>
              <span className="sm-dim">{historyState.data?.entity?.kind_label || 'Item'}</span>
            </div>
          </div>
          {historyState.data?.entity && (
            <div className="sm-pill-group">
              <span className={`sm-pill ${statusBadgeForNode(historyState.data.entity).tone}`}>
                {statusBadgeForNode(historyState.data.entity).label}
              </span>
              <span className={`sm-pill ${confidenceBadgeForNode(historyState.data.entity).tone}`}>
                {confidenceBadgeForNode(historyState.data.entity).label}
              </span>
            </div>
          )}
        </section>
      )}

      {!hasSpatialCanvas && connectState && canWrite && (
        <ConnectComposer
          fromEntity={connectState.fromEntity}
          toEntity={connectState.toEntity}
          targetEdge={connectState.targetEdge}
          contextView={connectState.contextView}
          defaultPredicate={connectState.defaultPredicate}
          onSearch={handleSearch}
          onFetchCandidates={handleFetchCandidates}
          onConnect={handleConnect}
          onMitigate={handleMitigate}
          onClose={handleCloseConnect}
        />
      )}

      {mode === 'goal' && cascade && (
        <GoalCascadeMap
          cascade={cascade}
          canWrite={canWrite}
          feeds={feeds}
          externalInspector={externalInspector}
          pickMode={pickMode}
          onZoom={(id) => {
            setMode('goal')
            setSelectedGoalId(id)
            syncRoute('goal', id)
          }}
          onOpenDecision={(did) => {
            setMode('decision')
            setSelectedDecisionId(did)
            syncRoute('decision', did)
          }}
          onOpenHistory={handleOpenHistory}
          onOpenConnect={(fromEntity, opts = {}) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setConnectState({ fromEntity, toEntity: opts.toEntity || null, contextView: opts.contextView || null, defaultPredicate: opts.defaultPredicate || null })
          }}
          onMitigateEdge={(edge) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setConnectState({ targetEdge: edge })
          }}
          onDeleteOperator={(opId) => runWrite(() => api.deleteOperator(opId)).catch(() => {})}
          onCreateTarget={(gid, body) => runWrite(() => api.createGoalTarget(gid, body))}
          onPatchEntity={(eid, body) => runWrite(() => api.patchEntity(eid, body))}
          onPromoteEntity={(eid) => runWrite(() => api.promoteEntity(eid))}
          onRetractEntity={(eid) => runWrite(() => api.retractEntity(eid))}
          onOpenDataSources={onOpenDataSources}
        />
      )}

      {mode === 'decision' && decisionGraph && (
        <DecisionArgumentGraph
          decisionGraph={decisionGraph}
          canWrite={canWrite}
          externalInspector={externalInspector}
          pickMode={pickMode}
          onChooseOption={(oid) =>
            runWrite(() => api.selectDecisionOption(decisionGraph.decision.decision_id || decisionGraph.decision.id, oid)).catch(() => {})
          }
          onPromoteOption={async (oid, gid) => {
            let res = null
            try {
              res = await runWrite(() =>
                api.promoteDecisionOption(decisionGraph.decision.decision_id || decisionGraph.decision.id, oid, gid),
              )
            } catch {
              return
            }
            if (res && gid) {
              setMode('goal')
              setSelectedGoalId(gid)
              syncRoute('goal', gid)
            }
          }}
          onMitigateEdge={(edge) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setConnectState({ targetEdge: edge })
          }}
          onDeleteOperator={(opId) => runWrite(() => api.deleteOperator(opId)).catch(() => {})}
          onOpenConnect={(fromEntity, opts = {}) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setConnectState({ fromEntity, contextView: opts.contextView || 'claims_only', defaultPredicate: opts.defaultPredicate || null })
          }}
          onOpenHistory={handleOpenHistory}
        />
      )}

      {!hasSpatialCanvas && historyOpen && (
        <HistoryDrawer
          history={historyState.data}
          loading={historyState.loading}
          error={historyState.error}
          onClose={() => setHistoryState({ data: null, loading: false, error: '' })}
        />
      )}
    </section>
  )
}
