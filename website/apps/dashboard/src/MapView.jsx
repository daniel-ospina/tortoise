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
import { graphLabel, selectorGraphs } from './packs.js'
import { buildMapHash } from './workspaceRoute.js'

function isDefaultGraphRow(graph) {
  return Boolean(graph && (graph.kind === 'default' || graph.is_default === true))
}

function truncateLabel(text, maxLen = 48) {
  const clean = String(text || '').replace(/\s+/g, ' ').trim()
  if (!clean || clean.length <= maxLen) return clean
  return `${clean.slice(0, maxLen - 1).trimEnd()}…`
}

function targetKey(orgId, graphId, mode, goalId, decisionId, entityId) {
  return `${orgId || ''}|${graphId || ''}|${mode || ''}|${goalId || ''}|${decisionId || ''}|${entityId || ''}`
}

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
  graphsStatus = 'ok',
  onRetryGraphs = null,
  initialRoute = null,
  fetchImpl = null,
  onNavigateHash = null,
  onOpenDataSources = null,
}) {
  const orderedGraphs = useMemo(() => {
    const sorted = selectorGraphs(graphs)
    return sorted.slice().sort((a, b) => {
      const da = isDefaultGraphRow(a) ? 0 : 1
      const db = isDefaultGraphRow(b) ? 0 : 1
      return da - db
    })
  }, [graphs])
  const [graphId, setGraphId] = useState(initialRoute?.graphId || 'default')
  const [reloadNonce, setReloadNonce] = useState(0)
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
  const [goalEdges, setGoalEdges] = useState([])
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
  const autoSelectedTargetRef = useRef(null)
  const lastSyncedHashRef = useRef(null)
  const lastRequestedKeyRef = useRef(null)

  // Registry mode assigns the default graph a generated `g_…` id rather than
  // the literal 'default'. Resolve it BEFORE any workspace read so a mount does
  // not fetch once with 'default' and then again after the reconcile sets the
  // state — the effective id is what the api/reload deps key on.
  const resolvedGraphId = useMemo(() => {
    if (
      graphId === 'default' &&
      orderedGraphs.length > 0 &&
      !orderedGraphs.some((g) => g.graph_id === 'default')
    ) {
      const defaultRow = orderedGraphs.find(isDefaultGraphRow) || orderedGraphs[0]
      if (defaultRow?.graph_id) return defaultRow.graph_id
    }
    return graphId
  }, [orderedGraphs, graphId])
  // The dashboard loads /v1/graphs asynchronously after MapView mounts. While
  // the default graph id is still unresolved (graphs loading, list empty), do
  // not issue an unscoped workspace read that a registry g_… resolution would
  // immediately have to discard and repeat.
  const graphsPending =
    graphsStatus === 'loading' && orderedGraphs.length === 0 && resolvedGraphId === 'default'

  const activeGraphObj = useMemo(
    () => orderedGraphs.find((g) => g.graph_id === resolvedGraphId) || null,
    [orderedGraphs, resolvedGraphId],
  )
  const activeGraphName = activeGraphObj
    ? graphLabel(activeGraphObj)
    : (resolvedGraphId === 'default' ? 'Default graph' : resolvedGraphId)
  const otherGraphs = useMemo(
    () => orderedGraphs.filter((g) => g.graph_id !== resolvedGraphId),
    [orderedGraphs, resolvedGraphId],
  )

  useEffect(() => {
    if (resolvedGraphId !== graphId) {
      autoSelectedTargetRef.current = null
      setGraphId(resolvedGraphId)
    }
  }, [resolvedGraphId, graphId])

  useEffect(() => {
    historySeqRef.current += 1
    setHistoryState((prev) => (
      prev.data || prev.loading || prev.error
        ? { data: null, loading: false, error: '' }
        : prev
    ))
  }, [resolvedGraphId])

  useEffect(() => {
    if (!connectState || connectState.targetEdge) {
      setPickModeActive(false)
    }
  }, [connectState])

  const initialKind = initialRoute?.kind || null
  const initialId = initialRoute?.id || null
  const initialGraphId = initialRoute?.graphId || null

  useEffect(() => {
    if (!initialKind) return
    const routeHash = buildMapHash({ kind: initialKind, id: initialId, graphId: initialGraphId })
    if (lastSyncedHashRef.current === routeHash) {
      lastSyncedHashRef.current = null
      return
    }
    lastSyncedHashRef.current = null
    const nextGraphId = initialGraphId || 'default'
    if (nextGraphId !== graphId) {
      clearGraphView()
      setLoading(true)
      setReloadNonce((n) => n + 1)
    }
    setGraphId(nextGraphId)
    if (initialKind === 'decision' && initialId) {
      setMode('decision')
      setSelectedDecisionId(initialId)
      setSelectedGoalId(null)
      setSelectedEntityId(null)
    } else if (initialKind === 'goal' && initialId) {
      setMode('goal')
      setSelectedGoalId(initialId)
      setSelectedDecisionId(null)
      setSelectedEntityId(null)
    } else if (initialKind === 'entity' && initialId) {
      // `#/map/entity/<id>` is a non-goal entity deep link (claims, items): render
      // the item view, not the Goal Cascade Map focal-goal view.
      setMode('entity')
      setSelectedEntityId(initialId)
      setSelectedGoalId(null)
      setSelectedDecisionId(null)
    } else {
      setMode('goal')
      setSelectedGoalId(null)
      setSelectedDecisionId(null)
      setSelectedEntityId(null)
    }
  }, [initialKind, initialId, initialGraphId])

  const api = useMemo(
    () => createWorkspaceApi({ orgId, graphId: resolvedGraphId, fetchImpl }),
    [orgId, resolvedGraphId, fetchImpl],
  )

  const reloadWorkspace = useCallback(async () => {
    if (!orgId) return
    lastRequestedKeyRef.current = targetKey(
      orgId, resolvedGraphId, mode, selectedGoalId, selectedDecisionId, selectedEntityId,
    )
    const seq = ++loadSeqRef.current
    setLoading(true)
    setUnavailableError('')

    async function loadDecisionDetail(targetDid, { autoSelected = false } = {}) {
      try {
        const dGraph = await api.getDecisionGraph(targetDid)
        if (loadSeqRef.current !== seq) return
        setDecisionGraph(dGraph)
        setCascade(null)
        if (typeof dGraph?.capabilities?.can_write === 'boolean') {
          setCanWrite(dGraph.capabilities.can_write)
        }
        if (autoSelected) {
          autoSelectedTargetRef.current = targetKey(orgId, resolvedGraphId, 'decision', null, targetDid, null)
          lastRequestedKeyRef.current = autoSelectedTargetRef.current
          setMode('decision')
          setSelectedDecisionId(targetDid)
          setSelectedGoalId(null)
          setSelectedEntityId(null)
        }
      } catch (err) {
        if (loadSeqRef.current !== seq) return
        if (err?.status === 403 || err?.status === 404) {
          setUnavailableError('Requested decision is not found or unavailable in this graph.')
          setDecisionGraph(null)
        } else {
          setActionError(err?.message || 'Could not load decision graph.')
        }
      }
    }

    async function loadGoalDetail(targetGid, { autoSelected = false } = {}) {
      try {
        const cRes = await api.getGoalCascade(targetGid, 2)
        if (loadSeqRef.current !== seq) return
        setCascade(cRes)
        setDecisionGraph(null)
        if (typeof cRes?.capabilities?.can_write === 'boolean') {
          setCanWrite(cRes.capabilities.can_write)
        }
        if (autoSelected) {
          autoSelectedTargetRef.current = targetKey(orgId, resolvedGraphId, 'goal', targetGid, null, null)
          lastRequestedKeyRef.current = autoSelectedTargetRef.current
          setMode('goal')
          setSelectedGoalId(targetGid)
          setSelectedDecisionId(null)
          setSelectedEntityId(null)
        }
      } catch (err) {
        if (loadSeqRef.current !== seq) return
        if (err?.status === 403 || err?.status === 404) {
          setUnavailableError('Requested item is not found or unavailable in this graph.')
          setCascade(null)
        } else {
          setActionError(err?.message || 'Could not load goal cascade.')
        }
      }
    }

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
      setGoalEdges(Array.isArray(gRes?.edges) ? gRes.edges : [])
      setDecisions(dList)
      setFeeds(fRes)

      const caps = gRes?.capabilities || dRes?.capabilities
      if (caps && typeof caps.can_write === 'boolean') {
        setCanWrite(caps.can_write)
      }

      if (mode === 'decision') {
        const targetDid = selectedDecisionId || dList[0]?.decision_id || dList[0]?.id || null
        if (targetDid) {
          await loadDecisionDetail(targetDid, { autoSelected: !selectedDecisionId })
        } else if (!selectedDecisionId && gList.length > 1) {
          autoSelectedTargetRef.current = targetKey(orgId, resolvedGraphId, 'goal', null, null, null)
          lastRequestedKeyRef.current = autoSelectedTargetRef.current
          setMode('goal')
          setSelectedGoalId(null)
          setSelectedDecisionId(null)
          setSelectedEntityId(null)
          setCascade(null)
          setDecisionGraph(null)
        } else if (!selectedDecisionId && gList.length > 0 && gList[0]?.id) {
          await loadGoalDetail(gList[0].id, { autoSelected: true })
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
      } else if (selectedGoalId) {
        await loadGoalDetail(selectedGoalId, { autoSelected: false })
      } else if (gList.length > 1) {
        // Multi-goal graphs land on the All-Goals overview rather than forcing a single goal first
        setCascade(null)
        setDecisionGraph(null)
      } else if (gList.length === 1 && gList[0]?.id) {
        await loadGoalDetail(gList[0].id, { autoSelected: true })
      } else if (dList.length > 0) {
        const fallbackDid = dList[0]?.decision_id || dList[0]?.id || null
        if (fallbackDid) {
          await loadDecisionDetail(fallbackDid, { autoSelected: true })
        } else {
          setCascade(null)
          setDecisionGraph(null)
        }
      } else {
        setCascade(null)
        setDecisionGraph(null)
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
  }, [api, orgId, resolvedGraphId, mode, selectedGoalId, selectedDecisionId, selectedEntityId])

  useEffect(() => {
    if (graphsPending) return
    const currentKey = targetKey(orgId, resolvedGraphId, mode, selectedGoalId, selectedDecisionId, selectedEntityId)
    if (autoSelectedTargetRef.current && autoSelectedTargetRef.current === currentKey) {
      autoSelectedTargetRef.current = null
      return
    }
    // A graphsStatus transition (e.g. a retry finishing) only changes
    // graphsPending — do not refetch a workspace key that was already read.
    if (lastRequestedKeyRef.current === currentKey) return
    setCascade(null)
    setDecisionGraph(null)
    setConnectState(null)
    setPickModeActive(false)
    setHistoryState({ data: null, loading: false, error: '' })
    reloadWorkspace()
  }, [reloadWorkspace, orgId, resolvedGraphId, mode, selectedGoalId, selectedDecisionId, selectedEntityId, graphsPending, reloadNonce])

  // A different org or graph means different capabilities — do not carry the
  // previous role's write permission across until the new read answers.
  useEffect(() => {
    setCanWrite(false)
  }, [orgId, resolvedGraphId])

  // A different org or graph also means different workspace lists — clear the
  // previous graph's goals/decisions so its options are not selectable while
  // the new graph is loading (picking one would request a foreign id under
  // the new graph and 404), and drop graph-scoped errors from the old one.
  useEffect(() => {
    setGoals([])
    setGoalEdges([])
    setDecisions([])
    setFeeds(null)
    setActionError('')
    setUnavailableError('')
    setCreateGoalOpen(false)
    setFirstGoalTitle('')
  }, [orgId, resolvedGraphId])

  function syncRoute(nextKind, nextId, nextGraph = resolvedGraphId) {
    if (typeof onNavigateHash !== 'function') return
    const nextHash = buildMapHash({ kind: nextKind, id: nextId, graphId: nextGraph })
    lastSyncedHashRef.current = nextHash
    onNavigateHash(nextHash)
  }

  function clearGraphView() {
    autoSelectedTargetRef.current = null
    lastRequestedKeyRef.current = null
    // Clear the previous graph's data/errors synchronously so the next paint
    // never shows its empty state/selectors/canvas (or error banner) under the
    // newly selected graph's name.
    setGoals([])
    setGoalEdges([])
    setDecisions([])
    setFeeds(null)
    setCascade(null)
    setDecisionGraph(null)
    setConnectState(null)
    setPickModeActive(false)
    setCanWrite(false)
    setHistoryState({ data: null, loading: false, error: '' })
    setActionError('')
    setUnavailableError('')
    setCreateGoalOpen(false)
    setFirstGoalTitle('')
  }

  function handleShowAllGoals() {
    autoSelectedTargetRef.current = null
    lastRequestedKeyRef.current = null
    setMode('goal')
    setSelectedGoalId(null)
    setSelectedDecisionId(null)
    setSelectedEntityId(null)
    setCascade(null)
    setDecisionGraph(null)
    syncRoute('index', null)
  }

  function handleSelectGraph(nextGraphId) {
    setGraphId(nextGraphId)
    setSelectedGoalId(null)
    setSelectedDecisionId(null)
    setSelectedEntityId(null)
    setMode('goal')
    clearGraphView()
    setLoading(true)
    syncRoute('index', null, nextGraphId)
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
    const hash = buildMapHash({ kind: activeKind, id: activeId, graphId: resolvedGraphId })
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
    loadedOnce && !loading && !graphsPending && goals.length === 0 && decisions.length === 0 && !unavailableError && !actionError

  const isAllGoalsOverview = mode === 'goal' && !selectedGoalId && !cascade && goals.length > 1 && !unavailableError
  const hasSpatialCanvas = (mode === 'goal' && (Boolean(cascade) || isAllGoalsOverview)) || (mode === 'decision' && Boolean(decisionGraph))
  const isLoadingCanvas =
    (loading || graphsPending) && !hasSpatialCanvas && !unavailableError && !actionError
  const historyOpen = Boolean(historyState.data || historyState.loading || historyState.error)

  const pickMode = useMemo(() => {
    if (!pickModeActive || !connectState?.fromEntity || connectState.targetEdge || !hasSpatialCanvas) {
      return null
    }
    const activeEdges = mode === 'decision'
      ? (decisionGraph?.edges || [])
      : (cascade?.edges || (isAllGoalsOverview ? goalEdges : []))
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
  }, [pickModeActive, connectState, hasSpatialCanvas, mode, decisionGraph?.edges, cascade?.edges, isAllGoalsOverview, goalEdges])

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

  const selectedGoalObj = goals.find((g) => g.id === selectedGoalId) || null
  const selectedDecisionObj = decisions.find((d) => (d.decision_id || d.id) === selectedDecisionId) || null

  return (
    <section className="sm-root" aria-label="Knowledge Map">
      <div className="sm-toolbar sm-map-toolbar">
        <div className="sm-toolbar-controls">
          <label className="sm-toolbar-field">
            <span className="sm-toolbar-label">Graph</span>
            <select
              className="sm-select sm-select-graph"
              aria-label="Active graph"
              title={activeGraphName}
              value={resolvedGraphId}
              onChange={(e) => handleSelectGraph(e.target.value)}
            >
              {orderedGraphs.length === 0 && (
                <option value={resolvedGraphId}>
                  {graphsStatus === 'loading'
                    ? 'Loading graphs…'
                    : (resolvedGraphId === 'default' ? 'Default graph' : resolvedGraphId)}
                </option>
              )}
              {orderedGraphs.length > 0 && !orderedGraphs.some((g) => g.graph_id === resolvedGraphId) && (
                <option value={resolvedGraphId}>{truncateLabel(resolvedGraphId, 32)}</option>
              )}
              {orderedGraphs.map((g) => {
                const full = `${graphLabel(g)}${isDefaultGraphRow(g) ? ' (default)' : ''}`
                return (
                  <option key={g.graph_id} value={g.graph_id} title={full}>
                    {truncateLabel(full, 32)}
                  </option>
                )
              })}
            </select>
          </label>

          {graphsStatus === 'error' && typeof onRetryGraphs === 'function' && (
            <button type="button" className="sm-chip-btn" onClick={onRetryGraphs}>
              Retry graphs
            </button>
          )}

          {(goals.length > 0 || decisions.length > 0) && (
            <div className="sm-seg" role="group" aria-label="Map view">
              <button
                type="button"
                className={`sm-seg-btn ${mode === 'goal' ? 'active' : ''}`}
                disabled={goals.length === 0}
                onClick={() => {
                  if (goals.length === 1 && goals[0]?.id) {
                    autoSelectedTargetRef.current = null
                    setMode('goal')
                    setSelectedGoalId(goals[0].id)
                    setSelectedDecisionId(null)
                    setSelectedEntityId(null)
                    syncRoute('goal', goals[0].id)
                  } else if (goals.length > 1) {
                    handleShowAllGoals()
                  }
                }}
              >
                Goals ({goals.length})
              </button>
              <button
                type="button"
                className={`sm-seg-btn ${mode === 'decision' ? 'active' : ''}`}
                disabled={decisions.length === 0}
                onClick={() => {
                  const targetDid = selectedDecisionId || decisions[0]?.decision_id || decisions[0]?.id
                  if (!targetDid) return
                  autoSelectedTargetRef.current = null
                  setMode('decision')
                  setSelectedDecisionId(targetDid)
                  setSelectedGoalId(null)
                  setSelectedEntityId(null)
                  syncRoute('decision', targetDid)
                }}
              >
                Decisions ({decisions.length})
              </button>
            </div>
          )}

          {goals.length > 0 && (
            <label className="sm-toolbar-field">
              <span className="sm-toolbar-label">Goal</span>
              <select
                className="sm-select sm-select-goal"
                aria-label="Goal selector"
                title={selectedGoalObj?.title || (goals.length > 1 ? `All goals (${goals.length})` : 'Select a goal…')}
                value={mode === 'goal' ? (selectedGoalId || '') : ''}
                onChange={(e) => {
                  const gid = e.target.value
                  if (!gid) {
                    if (goals.length > 1) handleShowAllGoals()
                    return
                  }
                  autoSelectedTargetRef.current = null
                  setMode('goal')
                  setSelectedGoalId(gid)
                  setSelectedDecisionId(null)
                  setSelectedEntityId(null)
                  syncRoute('goal', gid)
                }}
              >
                <option value="">{goals.length > 1 ? `All goals (${goals.length})` : 'Select a goal…'}</option>
                {goals.map((g) => (
                  <option key={g.id} value={g.id} title={g.title}>
                    {truncateLabel(g.title, 48)}
                  </option>
                ))}
              </select>
            </label>
          )}

          {decisions.length > 0 && (
            <label className="sm-toolbar-field">
              <span className="sm-toolbar-label">Decision</span>
              <select
                className="sm-select sm-select-decision"
                aria-label="Decision selector"
                title={selectedDecisionObj?.title || 'Select a decision…'}
                value={mode === 'decision' ? (selectedDecisionId || '') : ''}
                onChange={(e) => {
                  const did = e.target.value
                  if (!did) return
                  autoSelectedTargetRef.current = null
                  setMode('decision')
                  setSelectedDecisionId(did)
                  setSelectedGoalId(null)
                  setSelectedEntityId(null)
                  syncRoute('decision', did)
                }}
              >
                <option value="">Select a decision…</option>
                {decisions.map((d) => {
                  const did = d.decision_id || d.id
                  const optTag = d.option_count > 0 ? ` (${d.option_count} opt)` : ''
                  return (
                    <option key={did} value={did} title={d.title}>
                      {truncateLabel(d.title, 46)}{optTag}
                    </option>
                  )
                })}
              </select>
            </label>
          )}
        </div>

        <div className="sm-toolbar-actions">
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

      {isLoadingCanvas && (
        <div className="sm-card sm-loading-card" role="status" aria-live="polite">
          <span className="sm-spinner" aria-hidden="true" />
          <span>
            Loading knowledge map for <strong>{activeGraphName}</strong>…
          </span>
        </div>
      )}

      {isEmptyGraph && (
        <div className="sm-card">
          <h3 className="sm-card-title">Start mapping goals &amp; decisions</h3>
          <p className="sm-dim">
            No goals or decisions found in &ldquo;{activeGraphName}&rdquo; yet.
          </p>
          {otherGraphs.length > 0 && (
            <div className="sm-empty-graphs">
              <span className="sm-empty-graphs-label">Switch to another graph</span>
              <div className="sm-pill-group">
                {otherGraphs.map((g) => (
                  <button
                    key={g.graph_id}
                    type="button"
                    className="sm-chip-btn"
                    onClick={() => handleSelectGraph(g.graph_id)}
                  >
                    {graphLabel(g)}{isDefaultGraphRow(g) ? ' (default)' : ''}
                  </button>
                ))}
              </div>
            </div>
          )}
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

      {mode === 'entity' && !isLoadingCanvas && (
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

      {mode === 'goal' && (cascade || isAllGoalsOverview) && (
        <GoalCascadeMap
          cascade={cascade}
          overview={isAllGoalsOverview ? { goals, edges: goalEdges } : null}
          totalGoalCount={goals.length}
          canWrite={canWrite}
          feeds={feeds}
          externalInspector={externalInspector}
          pickMode={pickMode}
          onZoom={(id) => {
            autoSelectedTargetRef.current = null
            setMode('goal')
            setSelectedGoalId(id)
            setSelectedDecisionId(null)
            setSelectedEntityId(null)
            syncRoute('goal', id)
          }}
          onShowAllGoals={goals.length > 1 ? handleShowAllGoals : null}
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
