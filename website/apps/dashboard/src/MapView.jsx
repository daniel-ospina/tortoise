import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { BusinessModelMap } from './BusinessModelMap.jsx'
import { ReconciliationInbox } from './sense-making-ui/ReconciliationInbox.jsx'
import { MapSearchBar } from './MapSearchBar.jsx'
import { KnowledgeSourcesView } from './KnowledgeSourcesView.jsx'
import { useOnboardingWebsite } from './onboardingWebsite.js'
import { WebsiteSeedStep } from './WebsiteSeedStep.jsx'
import {
  BusinessSpineView,
  ClarifyDrawer,
  ConnectComposer,
  DecisionArgumentGraph,
  DriftDrawer,
  GoalCascadeMap,
  HistoryDrawer,
  MapFocusBar,
  PeopleGoalsGraph,
  ProjectionStatusBanner,
  WorkCascadeView,
  WorkTimelineView,
  confidenceBadgeForNode,
  driftHeadlineForSystem,
  formatLastSyncedAgo,
  sanitizeDisplayText,
  statusBadgeForNode,
} from './sense-making-ui/index.js'
import { createWorkspaceApi } from './workspaceApi.js'
import { graphLabel, selectorGraphs } from './packs.js'
import { buildMapHash, normalizeMapKind } from './workspaceRoute.js'

function isStructuredDecision(d) {
  if (!d) return false
  if (typeof d.structured === 'boolean') return d.structured
  if (typeof d.option_count === 'number') return d.option_count > 0
  return true
}

function modeForInitialRoute(route) {
  const norm = normalizeMapKind(route?.kind)
  if (norm === 'sources') return 'sources'
  if (norm === 'spine') return 'spine'
  if (norm === 'people') return 'people'
  if (norm === 'decisions') return 'decision'
  if (norm === 'work') return 'work'
  if (norm === 'data-model') return 'model'
  if (norm === 'entity') return 'entity'
  return 'goal'
}

function modelViewForRoute(id, view) {
  if (id) return 'instances'
  return view === 'reconciliation' ? 'reconciliation' : 'blueprint'
}

function topLevelStorageKey(orgId, graphId) {
  return `tortoise.topLevelGoals.${orgId || 'org'}.${graphId || 'default'}`
}

function readTopLevelGoalIds(orgId, graphId) {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return new Set()
    const raw = window.localStorage.getItem(topLevelStorageKey(orgId, graphId))
    const parsed = raw ? JSON.parse(raw) : []
    return new Set(Array.isArray(parsed) ? parsed.filter((x) => typeof x === 'string' && x) : [])
  } catch {
    return new Set()
  }
}

function saveTopLevelGoalIds(orgId, graphId, idSet) {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return
    window.localStorage.setItem(topLevelStorageKey(orgId, graphId), JSON.stringify([...idSet]))
  } catch {
    /* ignore storage faults */
  }
}

function isDefaultGraphRow(graph) {
  return Boolean(graph && (graph.kind === 'default' || graph.is_default === true))
}

function graphOptionLabel(graph) {
  const label = graphLabel(graph)
  if (!isDefaultGraphRow(graph)) return label
  // A graph whose display name already IS its id (e.g. "default") must not
  // read "default (default)".
  return label === graph.graph_id ? label : `${label} (default)`
}

function truncateLabel(text, maxLen = 48) {
  const clean = String(text || '').replace(/\s+/g, ' ').trim()
  if (!clean || clean.length <= maxLen) return clean
  return `${clean.slice(0, maxLen - 1).trimEnd()}…`
}

function targetKey(
  orgId,
  graphId,
  mode,
  goalId,
  workId,
  workView,
  workGroupBy,
  spineFilterKey,
  decisionId,
  entityId,
  modelKind,
  modelViewPref,
  modelIncludeEmpty,
  neighborFilterKey,
  includeLoggedNotes,
  routeQueryKey,
  personId = '',
) {
  return [
    orgId || '',
    graphId || '',
    mode || '',
    goalId || '',
    workId || '',
    workView || '',
    workGroupBy || '',
    spineFilterKey || '',
    decisionId || '',
    entityId || '',
    modelKind || '',
    modelViewPref || '',
    modelIncludeEmpty ? '1' : '0',
    neighborFilterKey || '',
    includeLoggedNotes ? '1' : '0',
    routeQueryKey || '',
    personId || '',
  ].join('|')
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
  onOpenPacks = null,
  sourcesProps = null,
  onSourcesRendered = null,
}) {
  // A map opened from setup carries its org in the URL; keep that binding on
  // every in-map navigation so reload/share/sign-in cannot substitute another org.
  const boundOrgIdRef = useRef(
    typeof initialRoute?.orgId === 'string' && initialRoute.orgId.trim()
      ? initialRoute.orgId.trim()
      : null,
  )
  const orgIdForHash = (kind) => {
    if (boundOrgIdRef.current) return boundOrgIdRef.current
    return normalizeMapKind(kind) === 'spine' ? orgId : null
  }
  const orderedGraphs = useMemo(() => {
    const sorted = selectorGraphs(graphs)
    return sorted.slice().sort((a, b) => {
      const da = isDefaultGraphRow(a) ? 0 : 1
      const db = isDefaultGraphRow(b) ? 0 : 1
      return da - db
    })
  }, [graphs])
  const initialNormKind = normalizeMapKind(initialRoute?.kind)
  const [graphId, setGraphId] = useState(initialRoute?.graphId || 'default')
  const [routeQuery, setRouteQuery] = useState(() => ({
    product: initialRoute?.product || null,
    segment: initialRoute?.segment || null,
    owner: initialRoute?.owner || null,
    lifecycle: initialRoute?.lifecycle || null,
    drawer: initialRoute?.drawer || null,
  }))
  const [reloadNonce, setReloadNonce] = useState(0)
  const [mode, setMode] = useState(() => modeForInitialRoute(initialRoute))
  const [selectedGoalId, setSelectedGoalId] = useState(
    initialNormKind === 'goals' ? initialRoute.id : null,
  )
  const [selectedWorkId, setSelectedWorkId] = useState(
    initialNormKind === 'work' ? (initialRoute.id || null) : null,
  )
  const [selectedPersonId, setSelectedPersonId] = useState(
    initialNormKind === 'people' ? (initialRoute.id || null) : null,
  )
  const [peopleData, setPeopleData] = useState(null)
  const [loadingMorePeopleWork, setLoadingMorePeopleWork] = useState(false)
  const peopleWorkMoreSeqRef = useRef(0)
  const [selectedSpineId, setSelectedSpineId] = useState(
    initialNormKind === 'spine' ? (initialRoute.id || null) : null,
  )
  const [spineData, setSpineData] = useState(null)
  const [spineFilters, setSpineFilters] = useState({ q: '', contestedOnly: false })
  const [supersessionBusy, setSupersessionBusy] = useState(false)
  const [unmergeBusy, setUnmergeBusy] = useState(false)
  const [historyNotice, setHistoryNotice] = useState('')
  const [driftQueue, setDriftQueue] = useState(null)
  const [driftDrawerOpen, setDriftDrawerOpen] = useState(initialRoute?.drawer === 'drift')
  const [driftDrawerEntityId, setDriftDrawerEntityId] = useState(
    initialRoute?.drawer === 'drift' ? (initialRoute?.id || null) : null,
  )
  const [driftBusy, setDriftBusy] = useState(false)
  const [driftNotice, setDriftNotice] = useState('')
  const [driftError, setDriftError] = useState('')
  const [clarifyQueue, setClarifyQueue] = useState(null)
  const [clarifyDrawerOpen, setClarifyDrawerOpen] = useState(initialRoute?.drawer === 'clarify')
  const [clarifyBusy, setClarifyBusy] = useState(false)
  const [clarifyNotice, setClarifyNotice] = useState('')
  const [clarifyError, setClarifyError] = useState('')
  const [undoToast, setUndoToast] = useState(null)
  const undoTimerRef = useRef(null)
  const keepToastOnNextDrawerExitRef = useRef(false)
  const pendingDriftEntityRef = useRef(null)
  const [workView, setWorkView] = useState(
    initialNormKind === 'work' && initialRoute?.view === 'timeline' ? 'timeline' : 'cascade',
  )
  const [workGroupBy, setWorkGroupBy] = useState(
    initialNormKind === 'work' && (initialRoute?.groupBy === 'feature' || initialRoute?.groupBy === 'owner')
      ? initialRoute.groupBy
      : 'goal',
  )
  const [selectedDecisionId, setSelectedDecisionId] = useState(
    initialNormKind === 'decisions' ? initialRoute.id : null,
  )
  const [selectedEntityId, setSelectedEntityId] = useState(
    initialNormKind === 'entity' ? initialRoute.id : null,
  )
  const [selectedModelKind, setSelectedModelKind] = useState(
    initialNormKind === 'data-model' ? (initialRoute.id || null) : null,
  )
  const [modelViewPref, setModelViewPref] = useState(
    initialNormKind === 'data-model' ? modelViewForRoute(initialRoute.id, initialRoute.view) : 'blueprint',
  )
  const [modelIncludeEmpty, setModelIncludeEmpty] = useState(true)
  const [neighborhoodFilters, setNeighborhoodFilters] = useState({
    limit: 36,
    neighborKinds: null,
  })

  const [goals, setGoals] = useState([])
  const [goalsTruncated, setGoalsTruncated] = useState(false)
  const [goalEdges, setGoalEdges] = useState([])
  const [listProjectionStatus, setListProjectionStatus] = useState({ goals: null, decisions: null })
  const [workData, setWorkData] = useState(null)
  const [focusedWorkItem, setFocusedWorkItem] = useState(null)
  const [workMutationRev, setWorkMutationRev] = useState(0)
  const [loadingMoreWorkGroups, setLoadingMoreWorkGroups] = useState(false)
  const [loadingMoreWorkUnlinked, setLoadingMoreWorkUnlinked] = useState(false)
  const [focusOptions, setFocusOptions] = useState(null)
  const [topLevelGoalIds, setTopLevelGoalIds] = useState(() => readTopLevelGoalIds(orgId, initialRoute?.graphId || 'default'))
  const [decisions, setDecisions] = useState([])
  const [structuredDecisionCount, setStructuredDecisionCount] = useState(0)
  const [loggedNotesCount, setLoggedNotesCount] = useState(0)
  const [includeLoggedNotes, setIncludeLoggedNotes] = useState(false)
  const [feeds, setFeeds] = useState(null)
  const [cascade, setCascade] = useState(null)
  const [decisionGraph, setDecisionGraph] = useState(null)
  const [blueprint, setBlueprint] = useState(null)
  const [modelInstances, setModelInstances] = useState(null)
  const [entityNeighborhood, setEntityNeighborhood] = useState(null)
  const [loadingMoreModel, setLoadingMoreModel] = useState(false)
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
  const scopeGenRef = useRef(0)
  const activeScopeRef = useRef({ orgId: null, graphId: null })
  const prevScopeKeyRef = useRef(null)
  const selectedWorkIdRef = useRef(selectedWorkId)
  const loadedWorkCollectionKeyRef = useRef(null)
  const lastFetchedFocusKeyRef = useRef(null)
  const workFocusReqSeqRef = useRef(0)
  const reloadWorkspaceRef = useRef(null)
  const syncRouteRef = useRef(null)
  const viewContextKeyRef = useRef('')
  const autoSelectedTargetRef = useRef(null)
  const explicitGoalsViewRef = useRef(initialNormKind === 'goals')
  const lastGoalsWorkViewRef = useRef(
    initialNormKind === 'work'
      ? (initialRoute?.view === 'timeline' ? 'timeline' : 'cascade')
      : 'strategy',
  )
  const lastSyncedHashRef = useRef(null)
  const lastRequestedKeyRef = useRef(null)
  const blueprintFetchKeyRef = useRef(null)
  const focusOptionsFetchKeyRef = useRef(null)
  const driftQueueFetchKeyRef = useRef(null)

  // Registry mode assigns the default graph a generated `g_…` id rather than
  // the literal 'default'. Resolve it BEFORE any workspace read so a mount does
  // not fetch once with 'default' and then again after the reconcile sets the
  // state — the effective id is what the api/reload deps key on.
  // #17260: a deep link's `?graph=` may also name a row by its `stable_id` —
  // the only id a Supabase default row has (its `graph_id` is the sentinel).
  // Normalizing to the row's `graph_id` keeps the selector, its options and
  // the API scope on the one id the rest of the dashboard keys on.
  const resolvedGraphId = useMemo(() => {
    if (orderedGraphs.length > 0 && !orderedGraphs.some((g) => g.graph_id === graphId)) {
      const byStableId = orderedGraphs.find((g) => g.stable_id && g.stable_id === graphId)
      if (byStableId?.graph_id) return byStableId.graph_id
      if (graphId === 'default') {
        const defaultRow = orderedGraphs.find(isDefaultGraphRow) || orderedGraphs[0]
        if (defaultRow?.graph_id) return defaultRow.graph_id
      }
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
  const websiteStatus = useOnboardingWebsite(
    mode === 'spine' && (resolvedGraphId === 'default' || isDefaultGraphRow(activeGraphObj)) ? orgId : '',
  )
  const previousWebsiteStatus = useRef(websiteStatus)
  useEffect(() => {
    // A map opened before the import finished may already have read an empty spine.
    if (previousWebsiteStatus.current === 'loading' && websiteStatus === 'done') {
      lastRequestedKeyRef.current = null
      setReloadNonce((n) => n + 1)
    }
    previousWebsiteStatus.current = websiteStatus
  }, [websiteStatus])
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
    if (mode === 'sources' && typeof onSourcesRendered === 'function') {
      onSourcesRendered()
    }
  }, [mode, onSourcesRendered])

  useEffect(() => {
    if (!connectState || connectState.targetEdge) {
      setPickModeActive(false)
    }
  }, [connectState])

  const initialKind = normalizeMapKind(initialRoute?.kind)
  const initialId = initialRoute?.id || null
  const initialGraphId = initialRoute?.graphId || null
  const initialProduct = initialRoute?.product || null
  const initialSegment = initialRoute?.segment || null
  const initialOwner = initialRoute?.owner || null
  const initialLifecycle = initialRoute?.lifecycle || null
  const initialDrawer = initialRoute?.drawer || null
  const initialView = initialRoute?.view || null
  const initialGroupBy = initialRoute?.groupBy || null

  useEffect(() => {
    if (!initialKind) return
    const nextQuery = {
      product: initialProduct,
      segment: initialSegment,
      owner: initialOwner,
      lifecycle: initialLifecycle,
      drawer: initialDrawer,
    }
    const routeHash = buildMapHash({
      kind: initialKind,
      id: initialId,
      graphId: initialGraphId,
      orgId: orgIdForHash(initialKind),
      ...nextQuery,
      view: initialView,
      groupBy: initialKind === 'work' ? initialGroupBy : null,
    })
    if (lastSyncedHashRef.current === routeHash) {
      lastSyncedHashRef.current = null
      return
    }
    lastSyncedHashRef.current = null
    setRouteQuery(nextQuery)
    const nextGraphId = initialGraphId || 'default'
    if (nextGraphId !== graphId) {
      scopeGenRef.current += 1
      clearGraphView()
      setLoading(true)
      setReloadNonce((n) => n + 1)
    }
    setGraphId(nextGraphId)
    explicitGoalsViewRef.current = initialKind === 'goals'
    if (initialKind === 'sources') {
      setMode('sources')
      setSelectedSpineId(null)
      setSelectedGoalId(null)
      setSelectedWorkId(null)
      setSelectedPersonId(null)
      setSelectedDecisionId(null)
      setSelectedEntityId(null)
      setSelectedModelKind(null)
    } else if (initialKind === 'spine') {
      setMode('spine')
      setSelectedSpineId(initialId || null)
      setSelectedGoalId(null)
      setSelectedWorkId(null)
      setSelectedPersonId(null)
      setSelectedDecisionId(null)
      setSelectedEntityId(null)
      setSelectedModelKind(null)
    } else if (initialKind === 'decisions') {
      setMode('decision')
      setSelectedDecisionId(initialId || null)
      setSelectedSpineId(null)
      setSelectedGoalId(null)
      setSelectedWorkId(null)
      setSelectedPersonId(null)
      setSelectedEntityId(null)
      setSelectedModelKind(null)
    } else if (initialKind === 'work') {
      const nextWorkView = initialView === 'timeline' ? 'timeline' : 'cascade'
      const nextGroupBy =
        initialGroupBy === 'goal' || initialGroupBy === 'feature' || initialGroupBy === 'owner'
          ? initialGroupBy
          : 'goal'
      setMode('work')
      setWorkView(nextWorkView)
      setWorkGroupBy(nextGroupBy)
      lastGoalsWorkViewRef.current = nextWorkView
      setSelectedWorkId(initialId || null)
      setSelectedSpineId(null)
      setSelectedGoalId(null)
      setSelectedPersonId(null)
      setSelectedDecisionId(null)
      setSelectedEntityId(null)
      setSelectedModelKind(null)
    } else if (initialKind === 'people') {
      setMode('people')
      setSelectedPersonId(initialId || null)
      setSelectedSpineId(null)
      setSelectedGoalId(null)
      setSelectedWorkId(null)
      setSelectedDecisionId(null)
      setSelectedEntityId(null)
      setSelectedModelKind(null)
    } else if (initialKind === 'goals') {
      lastGoalsWorkViewRef.current = 'strategy'
      setMode('goal')
      setSelectedGoalId(initialId || null)
      setSelectedSpineId(null)
      setSelectedWorkId(null)
      setSelectedPersonId(null)
      setSelectedDecisionId(null)
      setSelectedEntityId(null)
      setSelectedModelKind(null)
    } else if (initialKind === 'data-model') {
      setMode('model')
      setSelectedModelKind(initialId || null)
      setModelViewPref(modelViewForRoute(initialId, initialView))
      setSelectedSpineId(null)
      setSelectedGoalId(null)
      setSelectedWorkId(null)
      setSelectedPersonId(null)
      setSelectedDecisionId(null)
      setSelectedEntityId(null)
    } else if (initialKind === 'entity' && initialId) {
      setMode('entity')
      setSelectedEntityId(initialId)
      setNeighborhoodFilters({ limit: 36, neighborKinds: null })
      setSelectedSpineId(null)
      setSelectedGoalId(null)
      setSelectedWorkId(null)
      setSelectedPersonId(null)
      setSelectedDecisionId(null)
      setSelectedModelKind(null)
    } else {
      lastGoalsWorkViewRef.current = 'strategy'
      setMode('goal')
      setSelectedSpineId(null)
      setSelectedGoalId(null)
      setSelectedWorkId(null)
      setSelectedPersonId(null)
      setSelectedDecisionId(null)
      setSelectedEntityId(null)
      setSelectedModelKind(null)
      setModelViewPref('blueprint')
    }
  }, [
    initialKind,
    initialId,
    initialGraphId,
    initialProduct,
    initialSegment,
    initialOwner,
    initialLifecycle,
    initialDrawer,
    initialView,
    initialGroupBy,
  ])

  const api = useMemo(
    () => createWorkspaceApi({ orgId, graphId: resolvedGraphId, fetchImpl }),
    [orgId, resolvedGraphId, fetchImpl],
  )

  const neighborFilterKey = useMemo(
    () => `${neighborhoodFilters.limit}:${(neighborhoodFilters.neighborKinds || []).join(',')}`,
    [neighborhoodFilters.limit, neighborhoodFilters.neighborKinds],
  )

  const spineFilterKey = useMemo(
    () => `${spineFilters.q || ''}|${spineFilters.contestedOnly ? '1' : '0'}`,
    [spineFilters.q, spineFilters.contestedOnly],
  )

  const routeQueryKey = useMemo(
    () => [
      routeQuery.product || '',
      routeQuery.segment || '',
      routeQuery.owner || '',
      routeQuery.lifecycle || '',
    ].join('|'),
    [
      routeQuery.product,
      routeQuery.segment,
      routeQuery.owner,
      routeQuery.lifecycle,
    ],
  )

  const currentScopeKey = `${orgId || ''}|${resolvedGraphId || ''}`
  if (prevScopeKeyRef.current !== null && prevScopeKeyRef.current !== currentScopeKey) {
    scopeGenRef.current += 1
  }
  prevScopeKeyRef.current = currentScopeKey
  activeScopeRef.current = { orgId, graphId: resolvedGraphId }
  selectedWorkIdRef.current = selectedWorkId

  useEffect(() => () => {
    scopeGenRef.current += 1
  }, [])

  const workCollectionKey = useMemo(
    () => [
      orgId || '',
      resolvedGraphId || '',
      workView || '',
      workGroupBy || '',
      routeQueryKey || '',
    ].join('|'),
    [orgId, resolvedGraphId, workView, workGroupBy, routeQueryKey],
  )

  const reloadWorkspace = useCallback(async (opts = {}) => {
    if (!orgId) return
    const startScopeGen = scopeGenRef.current
    const startOrgId = orgId
    const startGraphId = resolvedGraphId
    const isScopeCurrent = () =>
      scopeGenRef.current === startScopeGen &&
      activeScopeRef.current.orgId === startOrgId &&
      activeScopeRef.current.graphId === startGraphId
    if (!isScopeCurrent()) return
    const effectiveSelectedWorkId =
      Object.prototype.hasOwnProperty.call(opts, 'selectedWorkId')
        ? opts.selectedWorkId
        : selectedWorkIdRef.current
    lastRequestedKeyRef.current = targetKey(
      orgId,
      resolvedGraphId,
      mode,
      selectedGoalId,
      mode === 'work' ? '' : effectiveSelectedWorkId,
      workView,
      workGroupBy,
      spineFilterKey,
      selectedDecisionId,
      selectedEntityId,
      selectedModelKind,
      modelViewPref,
      modelIncludeEmpty,
      neighborFilterKey,
      includeLoggedNotes,
      routeQueryKey,
      mode === 'people' ? (selectedPersonId || '') : '',
    )
    const seq = ++loadSeqRef.current
    const isCurrent = () => loadSeqRef.current === seq && isScopeCurrent()
    setLoading(true)
    setUnavailableError('')

    async function loadDecisionDetail(targetDid, { autoSelected = false } = {}) {
      try {
        const dGraph = await api.getDecisionGraph(targetDid)
        if (!isCurrent()) return
        setDecisionGraph(dGraph)
        setCascade(null)
        setModelInstances(null)
        setEntityNeighborhood(null)
        if (typeof dGraph?.capabilities?.can_write === 'boolean') {
          setCanWrite(dGraph.capabilities.can_write)
        }
        if (autoSelected) {
          autoSelectedTargetRef.current = targetKey(
            orgId,
            resolvedGraphId,
            'decision',
            null,
            null,
            workView,
            workGroupBy,
            spineFilterKey,
            targetDid,
            null,
            null,
            modelViewPref,
            modelIncludeEmpty,
            neighborFilterKey,
            includeLoggedNotes,
            routeQueryKey,
          )
          lastRequestedKeyRef.current = autoSelectedTargetRef.current
          setMode('decision')
          setSelectedDecisionId(targetDid)
          setSelectedSpineId(null)
          setSelectedGoalId(null)
          setSelectedWorkId(null)
          setSelectedPersonId(null)
          setSelectedEntityId(null)
          setSelectedModelKind(null)
        }
      } catch (err) {
        if (!isCurrent()) return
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
        if (!isCurrent()) return
        setCascade(cRes)
        setDecisionGraph(null)
        setModelInstances(null)
        setEntityNeighborhood(null)
        if (typeof cRes?.capabilities?.can_write === 'boolean') {
          setCanWrite(cRes.capabilities.can_write)
        }
        if (autoSelected) {
          autoSelectedTargetRef.current = targetKey(
            orgId,
            resolvedGraphId,
            'goal',
            targetGid,
            null,
            workView,
            workGroupBy,
            spineFilterKey,
            null,
            null,
            null,
            modelViewPref,
            modelIncludeEmpty,
            neighborFilterKey,
            includeLoggedNotes,
            routeQueryKey,
          )
          lastRequestedKeyRef.current = autoSelectedTargetRef.current
          setMode('goal')
          setSelectedGoalId(targetGid)
          setSelectedSpineId(null)
          setSelectedWorkId(null)
          setSelectedPersonId(null)
          setSelectedDecisionId(null)
          setSelectedEntityId(null)
          setSelectedModelKind(null)
        }
      } catch (err) {
        if (!isCurrent()) return
        if (err?.status === 403 || err?.status === 404) {
          setUnavailableError('Requested item is not found or unavailable in this graph.')
          setCascade(null)
        } else {
          setActionError(err?.message || 'Could not load goal cascade.')
        }
      }
    }

    async function loadModelDetail(bpData, { autoSelected = false } = {}) {
      setCascade(null)
      setDecisionGraph(null)
      setEntityNeighborhood(null)
      const shouldLoadInstances = Boolean(selectedModelKind) || modelViewPref === 'instances'
      if (shouldLoadInstances) {
        const targetSlug = selectedModelKind || 'all'
        try {
          const instRes = await api.getModelKindInstances(targetSlug, {
            limit: 40,
            offset: 0,
            includeDrafts: true,
          })
          if (!isCurrent()) return
          setModelInstances(instRes)
          if (typeof instRes?.capabilities?.can_write === 'boolean') {
            setCanWrite(instRes.capabilities.can_write)
          }
        } catch (err) {
          if (!isCurrent()) return
          setModelInstances(null)
          setActionError(err?.message || 'Could not load model instances.')
        }
      } else {
        setModelInstances(null)
      }
      if (autoSelected) {
        autoSelectedTargetRef.current = targetKey(
          orgId,
          resolvedGraphId,
          'model',
          null,
          null,
          workView,
          workGroupBy,
          spineFilterKey,
          null,
          null,
          null,
          modelViewPref,
          modelIncludeEmpty,
          neighborFilterKey,
          includeLoggedNotes,
          routeQueryKey,
        )
        lastRequestedKeyRef.current = autoSelectedTargetRef.current
        setMode('model')
        setSelectedSpineId(null)
        setSelectedGoalId(null)
        setSelectedWorkId(null)
        setSelectedPersonId(null)
        setSelectedDecisionId(null)
        setSelectedEntityId(null)
        setSelectedModelKind(null)
      }
    }

    try {
      const blueprintKey = `${orgId}:${resolvedGraphId}:${modelIncludeEmpty}:${reloadNonce}`
      const shouldFetchBlueprint =
        mode === 'model' || blueprintFetchKeyRef.current !== blueprintKey
      const includeFocusDrafts =
        routeQuery.lifecycle === 'include_drafts' || routeQuery.lifecycle === 'all'
      const focusOptionsKey = `${orgId}:${resolvedGraphId}:${includeFocusDrafts ? 1 : 0}:${reloadNonce}`
      const shouldFetchFocusOptions = focusOptionsFetchKeyRef.current !== focusOptionsKey
      const driftQueueKey = `${orgId}:${resolvedGraphId}:${reloadNonce}`
      const shouldFetchDriftQueue = driftQueueFetchKeyRef.current !== driftQueueKey
      const focusParams = {
        product: routeQuery.product,
        segment: routeQuery.segment,
        owner: routeQuery.owner,
        lifecycle: routeQuery.lifecycle,
      }
      const hasFocusFilters = Boolean(
        focusParams.product ||
          focusParams.segment ||
          focusParams.owner ||
          (focusParams.lifecycle && focusParams.lifecycle !== 'active'),
      )
      const [gRes, dRes, fRes, bpRes, focusRes, driftRes, clarifyRes] = await Promise.all([
        api.listGoals({
          ...focusParams,
          includeDrafts: includeFocusDrafts,
        }),
        api.listDecisions({ includeLoggedNotes, ...focusParams }),
        api.getFeeds().catch(() => ({ connected: [], catalog: [] })),
        shouldFetchBlueprint
          ? api.getModelBlueprint({ includeEmpty: modelIncludeEmpty, includeDrafts: true }).catch(() => null)
          : Promise.resolve(null),
        shouldFetchFocusOptions
          ? api.getFocusOptions({ includeDrafts: includeFocusDrafts }).catch(() => null)
          : Promise.resolve(null),
        shouldFetchDriftQueue
          ? api.getCanonicalDriftQueue({ limit: 50 }).then(
              (res) => ({ ok: true, data: res || { items: [], total: 0 } }),
              () => ({ ok: false, data: null }),
            )
          : Promise.resolve(null),
        api.getClarifyQueue({ limit: 5, includeSnoozed: false }).catch(() => ({
          items: [],
          count: 0,
          total_open: 0,
        })),
      ])
      if (!isCurrent()) return
      if (driftRes !== null) {
        if (driftRes.ok) {
          setDriftQueue(driftRes.data)
          driftQueueFetchKeyRef.current = driftQueueKey
        } else {
          setDriftQueue((prev) => prev || { items: [], total: 0 })
        }
      }
      setClarifyQueue(clarifyRes || { items: [], count: 0, total_open: 0 })
      const gList = Array.isArray(gRes?.goals) ? gRes.goals : []
      const rawDecisions = Array.isArray(dRes?.decisions) ? dRes.decisions : []
      const structuredDecisions = rawDecisions.filter(isStructuredDecision)
      const nextStructuredCount =
        typeof dRes?.structured_count === 'number'
          ? dRes.structured_count
          : structuredDecisions.length
      const nextLoggedNotesCount =
        typeof dRes?.logged_notes_count === 'number'
          ? dRes.logged_notes_count
          : rawDecisions.filter((d) => !isStructuredDecision(d)).length
      const visibleDecisions = includeLoggedNotes ? rawDecisions : structuredDecisions
      setGoals(gList)
      setGoalsTruncated(gRes?.truncated === true)
      setGoalEdges(Array.isArray(gRes?.edges) ? gRes.edges : [])
      setListProjectionStatus({
        goals: gRes?.projection_status || null,
        decisions: dRes?.projection_status || null,
      })
      setDecisions(visibleDecisions)
      setStructuredDecisionCount(nextStructuredCount)
      setLoggedNotesCount(nextLoggedNotesCount)
      setFeeds(fRes)
      if (bpRes !== null) {
        setBlueprint(bpRes)
        blueprintFetchKeyRef.current = blueprintKey
      }
      if (focusRes !== null) {
        setFocusOptions(focusRes)
        focusOptionsFetchKeyRef.current = focusOptionsKey
      } else if (bpRes?.focus_options) {
        setFocusOptions(bpRes.focus_options)
      }

      const caps =
        gRes?.capabilities ||
        dRes?.capabilities ||
        bpRes?.capabilities ||
        focusRes?.capabilities ||
        driftRes?.data?.capabilities ||
        clarifyRes?.capabilities
      if (caps && typeof caps.can_write === 'boolean') {
        setCanWrite(caps.can_write)
      }

      if (mode === 'spine') {
        setCascade(null)
        setDecisionGraph(null)
        setModelInstances(null)
        setEntityNeighborhood(null)
        try {
          const sRes = await api.getBusinessSpine({
            q: spineFilters.q || null,
            contestedOnly: Boolean(spineFilters.contestedOnly),
            ...focusParams,
            includeDrafts: includeFocusDrafts,
            limit: 200,
            offset: 0,
          })
          if (!isCurrent()) return
          setSpineData(sRes)
          if (sRes?.focus_options) {
            setFocusOptions(sRes.focus_options)
          }
          if (typeof sRes?.capabilities?.can_write === 'boolean') {
            setCanWrite(sRes.capabilities.can_write)
          }
        } catch (spineErr) {
          if (!isCurrent()) return
          setSpineData(null)
          setActionError(spineErr?.message || 'Could not load Business Map.')
        }
      } else if (mode === 'work') {
        setCascade(null)
        setDecisionGraph(null)
        setModelInstances(null)
        setEntityNeighborhood(null)
        try {
          const wRes = await api.getWorkCascade({
            groupBy: workGroupBy,
            view: workView,
            ...focusParams,
            limit: 50,
            offset: 0,
            unlinkedLimit: 25,
            unlinkedOffset: 0,
          })
          if (!isCurrent()) return
          loadedWorkCollectionKeyRef.current = workCollectionKey
          setWorkData(wRes)
          if (wRes?.focus_options) {
            setFocusOptions(wRes.focus_options)
          }
          if (typeof wRes?.capabilities?.can_write === 'boolean') {
            setCanWrite(wRes.capabilities.can_write)
          }
          if (effectiveSelectedWorkId) {
            const inGroups = (wRes?.groups || []).find((g) => g?.id === effectiveSelectedWorkId)
            const inItems = (wRes?.items || []).find((it) => it?.id === effectiveSelectedWorkId)
            const inUnlinked = (wRes?.unlinked?.items || []).find((u) => u?.id === effectiveSelectedWorkId)
            const inUnscheduled = (wRes?.unscheduled?.items || []).find((u) => u?.id === effectiveSelectedWorkId)
            const foundLocal = inGroups || inItems || inUnlinked || inUnscheduled
            if (foundLocal) {
              lastFetchedFocusKeyRef.current = `${workCollectionKey}|${effectiveSelectedWorkId}`
              setFocusedWorkItem(foundLocal)
            } else {
              lastFetchedFocusKeyRef.current = `${workCollectionKey}|${effectiveSelectedWorkId}`
              try {
                const childRes = await api.getWorkCascade({
                  groupBy: workGroupBy,
                  parentId: effectiveSelectedWorkId,
                  ...focusParams,
                  limit: 1,
                  offset: 0,
                })
                if (!isCurrent()) return
                setFocusedWorkItem(childRes?.parent || null)
              } catch (focusErr) {
                if (!isCurrent()) return
                setFocusedWorkItem(null)
                if (focusErr?.status === 403 || focusErr?.status === 404) {
                  setUnavailableError('Requested item is not found or unavailable in this graph.')
                }
              }
            }
          } else {
            lastFetchedFocusKeyRef.current = null
            setFocusedWorkItem(null)
          }
        } catch (workErr) {
          if (!isCurrent()) return
          loadedWorkCollectionKeyRef.current = null
          lastFetchedFocusKeyRef.current = null
          setWorkData(null)
          setActionError(workErr?.message || 'Could not load work cascade.')
        }
      } else if (mode === 'people') {
        setCascade(null)
        setDecisionGraph(null)
        setModelInstances(null)
        setEntityNeighborhood(null)
        try {
          const pRes = await api.getPeopleGoals({
            personId: selectedPersonId || null,
            ...focusParams,
            includeDrafts: includeFocusDrafts,
            includeCompleted: routeQuery.lifecycle === 'all',
            limit: 100,
            workLimit: 5,
            workOffset: 0,
          })
          if (!isCurrent()) return
          setPeopleData(pRes)
          if (typeof pRes?.capabilities?.can_write === 'boolean') {
            setCanWrite(pRes.capabilities.can_write)
          }
        } catch (peopleErr) {
          if (!isCurrent()) return
          setPeopleData(null)
          if (peopleErr?.status === 403 || peopleErr?.status === 404) {
            setUnavailableError('Requested person or team is not found or unavailable in this graph.')
          } else {
            setActionError(peopleErr?.message || 'Could not load people and roles.')
          }
        }
      } else if (mode === 'decision') {
        const autoCandidate =
          structuredDecisions[0]?.decision_id ||
          structuredDecisions[0]?.id ||
          (includeLoggedNotes ? (visibleDecisions[0]?.decision_id || visibleDecisions[0]?.id || null) : null)
        const targetDid = selectedDecisionId || autoCandidate
        if (targetDid) {
          await loadDecisionDetail(targetDid, { autoSelected: !selectedDecisionId })
        } else {
          // Stay on Decisions lens and render the honest 0-structured-decisions empty state
          setCascade(null)
          setDecisionGraph(null)
          setModelInstances(null)
          setEntityNeighborhood(null)
        }
      } else if (mode === 'model') {
        await loadModelDetail(bpRes, { autoSelected: false })
      } else if (mode === 'entity') {
        setCascade(null)
        setDecisionGraph(null)
        setModelInstances(null)
        if (selectedEntityId) {
          try {
            const nhRes = await api.getEntityNeighborhood(selectedEntityId, {
              limit: neighborhoodFilters.limit,
              neighborKinds: neighborhoodFilters.neighborKinds,
              includeDrafts: true,
            })
            if (!isCurrent()) return
            setEntityNeighborhood(nhRes)
            // Keep an explicit ?drawer=supersession history deep-link alive while
            // the entity neighborhood finishes loading; otherwise the history
            // drawer remounts and its controls detach under the user (#17488).
            if (routeQuery.drawer !== 'supersession') {
              setHistoryState({ data: null, loading: false, error: '' })
            }
            if (typeof nhRes?.capabilities?.can_write === 'boolean') {
              setCanWrite(nhRes.capabilities.can_write)
            }
          } catch (nhErr) {
            if (!isCurrent()) return
            setEntityNeighborhood(null)
            if (nhErr?.status === 404 || nhErr?.status === 403 || !nhErr?.status) {
              setHistoryState({ data: null, loading: true, error: '' })
              try {
                const hist = await api.getEntityHistory(selectedEntityId)
                if (!isCurrent()) return
                setHistoryState({ data: hist, loading: false, error: '' })
              } catch (err) {
                if (!isCurrent()) return
                setHistoryState({ data: null, loading: false, error: '' })
                if (err?.status === 403 || err?.status === 404) {
                  setUnavailableError('Requested item is not found or unavailable in this graph.')
                } else {
                  setActionError(err?.message || 'Could not load item.')
                }
              }
            } else {
              setActionError(nhErr?.message || 'Could not load entity neighborhood.')
            }
          }
        }
      } else if (mode === 'sources') {
        setCascade(null)
        setDecisionGraph(null)
        setModelInstances(null)
        setEntityNeighborhood(null)
      } else if (selectedGoalId) {
        await loadGoalDetail(selectedGoalId, { autoSelected: false })
      } else if (gList.length > 1 || (hasFocusFilters && gList.length === 1)) {
        // Multi-goal graphs (or focus-filtered results) land on the All-Goals overview
        // so the Focus Bar stays visible instead of trapping the user in a detail view.
        setCascade(null)
        setDecisionGraph(null)
        setModelInstances(null)
        setEntityNeighborhood(null)
      } else if (gList.length === 1 && gList[0]?.id) {
        await loadGoalDetail(gList[0].id, { autoSelected: true })
      } else if (!hasFocusFilters && !explicitGoalsViewRef.current && structuredDecisions.length > 0) {
        const fallbackDid = structuredDecisions[0]?.decision_id || structuredDecisions[0]?.id || null
        if (fallbackDid) {
          await loadDecisionDetail(fallbackDid, { autoSelected: true })
        } else {
          setCascade(null)
          setDecisionGraph(null)
        }
      } else if (!hasFocusFilters && !explicitGoalsViewRef.current && nextLoggedNotesCount > 0) {
        setMode('decision')
        setCascade(null)
        setDecisionGraph(null)
        setModelInstances(null)
        setEntityNeighborhood(null)
      } else {
        setCascade(null)
        setDecisionGraph(null)
        setModelInstances(null)
        setEntityNeighborhood(null)
      }
    } catch (err) {
      if (!isCurrent()) return
      setActionError(err?.message || 'Could not load knowledge map.')
    } finally {
      if (isCurrent()) {
        setLoading(false)
        setLoadedOnce(true)
      }
    }
  }, [
    api,
    orgId,
    resolvedGraphId,
    mode,
    selectedGoalId,
    selectedPersonId,
    workView,
    workGroupBy,
    workCollectionKey,
    spineFilterKey,
    spineFilters.q,
    spineFilters.contestedOnly,
    selectedDecisionId,
    selectedEntityId,
    selectedModelKind,
    modelViewPref,
    modelIncludeEmpty,
    neighborhoodFilters.limit,
    neighborhoodFilters.neighborKinds,
    neighborFilterKey,
    includeLoggedNotes,
    routeQuery.product,
    routeQuery.segment,
    routeQuery.owner,
    routeQuery.lifecycle,
    routeQueryKey,
    reloadNonce,
  ])

  reloadWorkspaceRef.current = reloadWorkspace
  viewContextKeyRef.current = [
    orgId || '',
    resolvedGraphId || '',
    mode || '',
    workView || '',
    workGroupBy || '',
    routeQueryKey || '',
  ].join('|')

  useEffect(() => {
    if (graphsPending) return
    const currentKey = targetKey(
      orgId,
      resolvedGraphId,
      mode,
      selectedGoalId,
      mode === 'work' ? '' : selectedWorkId,
      workView,
      workGroupBy,
      spineFilterKey,
      selectedDecisionId,
      selectedEntityId,
      selectedModelKind,
      modelViewPref,
      modelIncludeEmpty,
      neighborFilterKey,
      includeLoggedNotes,
      routeQueryKey,
      mode === 'people' ? (selectedPersonId || '') : '',
    )
    if (autoSelectedTargetRef.current && autoSelectedTargetRef.current === currentKey) {
      autoSelectedTargetRef.current = null
      return
    }
    // A graphsStatus transition (e.g. a retry finishing) only changes
    // graphsPending — do not refetch a graph target that was already read.
    if (lastRequestedKeyRef.current === currentKey) return
    setCascade(null)
    setDecisionGraph(null)
    setConnectState(null)
    setPickModeActive(false)
    setHistoryState({ data: null, loading: false, error: '' })
    reloadWorkspace()
  }, [
    reloadWorkspace,
    orgId,
    resolvedGraphId,
    mode,
    selectedGoalId,
    selectedPersonId,
    workView,
    workGroupBy,
    spineFilterKey,
    selectedDecisionId,
    selectedEntityId,
    selectedModelKind,
    modelViewPref,
    modelIncludeEmpty,
    neighborFilterKey,
    includeLoggedNotes,
    routeQueryKey,
    graphsPending,
    reloadNonce,
  ])

  useEffect(() => {
    if (mode !== 'work') return
    if (!selectedWorkId) {
      workFocusReqSeqRef.current += 1
      lastFetchedFocusKeyRef.current = null
      setFocusedWorkItem(null)
      return
    }
    if (!workData || loadedWorkCollectionKeyRef.current !== workCollectionKey) return
    const inGroups = (workData?.groups || []).find((g) => g?.id === selectedWorkId)
    const inItems = (workData?.items || []).find((it) => it?.id === selectedWorkId)
    const inUnlinked = (workData?.unlinked?.items || []).find((u) => u?.id === selectedWorkId)
    const inUnscheduled = (workData?.unscheduled?.items || []).find((u) => u?.id === selectedWorkId)
    const foundLocal = inGroups || inItems || inUnlinked || inUnscheduled
    const focusKey = `${workCollectionKey}|${selectedWorkId}`
    if (foundLocal) {
      workFocusReqSeqRef.current += 1
      lastFetchedFocusKeyRef.current = focusKey
      setFocusedWorkItem(foundLocal)
      return
    }
    if (lastFetchedFocusKeyRef.current === focusKey) return
    lastFetchedFocusKeyRef.current = focusKey
    const fSeq = ++workFocusReqSeqRef.current
    const startScopeGen = scopeGenRef.current
    const startOrgId = orgId
    const startGraphId = resolvedGraphId
    const isFocusCurrent = () =>
      workFocusReqSeqRef.current === fSeq &&
      scopeGenRef.current === startScopeGen &&
      activeScopeRef.current.orgId === startOrgId &&
      activeScopeRef.current.graphId === startGraphId
    api
      .getWorkCascade({
        groupBy: workGroupBy,
        parentId: selectedWorkId,
        product: routeQuery.product,
        segment: routeQuery.segment,
        owner: routeQuery.owner,
        lifecycle: routeQuery.lifecycle,
        limit: 1,
        offset: 0,
      })
      .then((childRes) => {
        if (!isFocusCurrent()) return
        setFocusedWorkItem(childRes?.parent || null)
      })
      .catch((focusErr) => {
        if (!isFocusCurrent()) return
        setFocusedWorkItem(null)
        if (focusErr?.status === 403 || focusErr?.status === 404) {
          setUnavailableError('Requested item is not found or unavailable in this graph.')
        }
      })
  }, [
    mode,
    selectedWorkId,
    workData,
    workCollectionKey,
    workGroupBy,
    routeQuery.product,
    routeQuery.segment,
    routeQuery.owner,
    routeQuery.lifecycle,
    api,
    orgId,
    resolvedGraphId,
  ])

  // A different org or graph means different capabilities — do not carry the
  // previous role's write permission across until the new read answers.
  useEffect(() => {
    setCanWrite(false)
  }, [orgId, resolvedGraphId])

  // A different org or graph also means different entity lists — clear the
  // previous graph's goals/decisions so its options are not selectable while
  // the new graph is loading (picking one would request a foreign id under
  // the new graph and 404), and drop graph-scoped errors from the old one.
  const prevPeopleScopeRef = useRef({
    orgId: orgId || '',
    graphId: resolvedGraphId || '',
    graphCount: orderedGraphs.length,
  })
  // The graphs list resolves asynchronously after mount and can canonicalize
  // the requested selector (`default` -> `g_…`, or a `stable_id` -> `default`);
  // that is the same graph, so a deep-linked person must survive it. This effect
  // runs on every graph-list change, but it must not wipe lens data unless the
  // scope itself changed — wiping without a new `resolvedGraphId` would leave
  // `lastRequestedKeyRef` matching, so the read effect would never refetch.
  useEffect(() => {
    const prevScope = prevPeopleScopeRef.current
    const nextScope = {
      orgId: orgId || '',
      graphId: resolvedGraphId || '',
      graphCount: orderedGraphs.length,
    }
    prevPeopleScopeRef.current = nextScope
    const graphListResolved = prevScope.graphCount === 0 && nextScope.graphCount > 0
    if (
      prevScope.orgId === nextScope.orgId
      && (prevScope.graphId === nextScope.graphId || graphListResolved)
    ) {
      return
    }
    setSelectedPersonId(null)
  }, [orgId, resolvedGraphId, orderedGraphs.length])
  useEffect(() => {
    setGoals([])
    setGoalsTruncated(false)
    setGoalEdges([])
    setListProjectionStatus({ goals: null, decisions: null })
    loadedWorkCollectionKeyRef.current = null
    lastFetchedFocusKeyRef.current = null
    setWorkData(null)
    setPeopleData(null)
    setSpineData(null)
    setDriftQueue(null)
    driftQueueFetchKeyRef.current = null
    setDriftDrawerOpen(false)
    setDriftDrawerEntityId(null)
    setDriftNotice('')
    setDriftError('')
    setClarifyQueue(null)
    setClarifyDrawerOpen(false)
    setClarifyBusy(false)
    setClarifyNotice('')
    setClarifyError('')
    if (undoTimerRef.current) {
      clearTimeout(undoTimerRef.current)
      undoTimerRef.current = null
    }
    setUndoToast(null)
    setFocusedWorkItem(null)
    setFocusOptions(null)
    focusOptionsFetchKeyRef.current = null
    setTopLevelGoalIds(readTopLevelGoalIds(orgId, resolvedGraphId))
    setDecisions([])
    setStructuredDecisionCount(0)
    setLoggedNotesCount(0)
    setIncludeLoggedNotes(false)
    setFeeds(null)
    setBlueprint(null)
    blueprintFetchKeyRef.current = null
    setModelInstances(null)
    setEntityNeighborhood(null)
    setNeighborhoodFilters({ limit: 36, neighborKinds: null })
    setActionError('')
    setUnavailableError('')
    setCreateGoalOpen(false)
    setFirstGoalTitle('')
  }, [orgId, resolvedGraphId])

  const syncRoute = useCallback((nextKind, nextId, nextGraph = resolvedGraphId, queryOverride = null, workOpts = null) => {
    if (typeof onNavigateHash !== 'function') return
    const q = queryOverride || routeQuery
    const nextHash = buildMapHash({
      kind: nextKind,
      id: nextId,
      graphId: nextGraph,
      ...q,
      orgId: orgIdForHash(nextKind),
      view: workOpts?.view ?? (nextKind === 'work' ? workView : null),
      groupBy: nextKind === 'work' ? (workOpts?.groupBy ?? workGroupBy) : null,
    })
    lastSyncedHashRef.current = nextHash
    onNavigateHash(nextHash)
  }, [onNavigateHash, resolvedGraphId, routeQuery, orgId, workView, workGroupBy])
  syncRouteRef.current = syncRoute

  function clearGraphView() {
    autoSelectedTargetRef.current = null
    explicitGoalsViewRef.current = false
    lastRequestedKeyRef.current = null
    // Clear the previous graph's data/errors synchronously so the next paint
    // never shows its empty state/selectors/canvas (or error banner) under the
    // newly selected graph's name.
    setGoals([])
    setGoalsTruncated(false)
    setGoalEdges([])
    setListProjectionStatus({ goals: null, decisions: null })
    loadedWorkCollectionKeyRef.current = null
    lastFetchedFocusKeyRef.current = null
    setWorkData(null)
    setPeopleData(null)
    setSelectedPersonId(null)
    setSpineData(null)
    setDriftQueue(null)
    driftQueueFetchKeyRef.current = null
    setDriftDrawerOpen(false)
    setDriftDrawerEntityId(null)
    setDriftNotice('')
    setDriftError('')
    setClarifyQueue(null)
    setClarifyDrawerOpen(false)
    setClarifyBusy(false)
    setClarifyNotice('')
    setClarifyError('')
    if (undoTimerRef.current) {
      clearTimeout(undoTimerRef.current)
      undoTimerRef.current = null
    }
    setUndoToast(null)
    setFocusedWorkItem(null)
    setFocusOptions(null)
    focusOptionsFetchKeyRef.current = null
    setDecisions([])
    setStructuredDecisionCount(0)
    setLoggedNotesCount(0)
    setIncludeLoggedNotes(false)
    setFeeds(null)
    setCascade(null)
    setDecisionGraph(null)
    setBlueprint(null)
    setModelInstances(null)
    setEntityNeighborhood(null)
    blueprintFetchKeyRef.current = null
    setNeighborhoodFilters({ limit: 36, neighborKinds: null })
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
    explicitGoalsViewRef.current = true
    lastGoalsWorkViewRef.current = 'strategy'
    lastRequestedKeyRef.current = null
    setMode('goal')
    setSelectedSpineId(null)
    setSelectedGoalId(null)
    setSelectedWorkId(null)
    setSelectedPersonId(null)
    setSelectedDecisionId(null)
    setSelectedEntityId(null)
    setSelectedModelKind(null)
    setModelViewPref('blueprint')
    setCascade(null)
    setDecisionGraph(null)
    syncRoute('index', null)
  }

  function handleSelectGraph(nextGraphId) {
    const clearedQuery = {
      ...routeQuery,
      product: null,
      segment: null,
      owner: null,
      drawer: null,
    }
    dismissUndoToast()
    scopeGenRef.current += 1
    setGraphId(nextGraphId)
    setRouteQuery(clearedQuery)
    setSpineFilters({ q: '', contestedOnly: false })
    setSelectedSpineId(null)
    setSelectedGoalId(null)
    setSelectedWorkId(null)
    setSelectedPersonId(null)
    setSelectedDecisionId(null)
    setSelectedEntityId(null)
    setSelectedModelKind(null)
    setModelViewPref('blueprint')
    setMode('goal')
    clearGraphView()
    setLoading(true)
    syncRoute('index', null, nextGraphId, clearedQuery)
  }

  const runWrite = useCallback(async (fn, opts = {}) => {
    const startScopeGen = scopeGenRef.current
    const startOrgId = orgId
    const startGraphId = resolvedGraphId
    const startViewContextKey = viewContextKeyRef.current
    const isStaleScope = () =>
      scopeGenRef.current !== startScopeGen ||
      activeScopeRef.current.orgId !== startOrgId ||
      activeScopeRef.current.graphId !== startGraphId
    setActionError('')
    try {
      const res = await fn()
      if (isStaleScope()) return res
      // A successful write changes counts/kinds, so invalidate cached blueprint, focus options & work branches.
      blueprintFetchKeyRef.current = null
      focusOptionsFetchKeyRef.current = null
      driftQueueFetchKeyRef.current = null
      setWorkMutationRev((v) => v + 1)
      const sameViewContext = viewContextKeyRef.current === startViewContextKey
      const clearingWork = Boolean(
        sameViewContext &&
          opts.clearWorkSelectionId &&
          opts.clearWorkSelectionId === selectedWorkIdRef.current,
      )
      if (clearingWork) {
        setSelectedWorkId(null)
        setFocusedWorkItem(null)
        syncRouteRef.current?.('work', null)
      }
      await reloadWorkspaceRef.current?.(clearingWork ? { selectedWorkId: null } : {})
      return res
    } catch (err) {
      if (isStaleScope()) throw err
      if (opts.reloadOnError) {
        driftQueueFetchKeyRef.current = null
        setWorkMutationRev((v) => v + 1)
        await reloadWorkspaceRef.current?.()
      }
      if (!isStaleScope()) {
        setActionError(err?.message || 'Action was rejected by the server.')
      }
      // Rethrow so callers do not treat a rejected write as success (e.g. a failed
      // Retract must not show a green "retracted" notice or close the editor).
      throw err
    }
  }, [orgId, resolvedGraphId])

  const activeRouteDescriptor = useCallback(() => {
    const activeKind =
      mode === 'sources'
        ? 'sources'
        : mode === 'spine'
          ? 'spine'
          : mode === 'people'
            ? 'people'
            : mode === 'decision'
              ? 'decisions'
              : mode === 'work'
                ? 'work'
                : mode === 'entity'
                  ? 'entity'
                  : mode === 'model'
                    ? 'data-model'
                    : cascade
                      ? 'goals'
                      : 'index'
    const activeId =
      mode === 'sources'
        ? null
        : mode === 'spine'
          ? selectedSpineId
          : mode === 'people'
            ? selectedPersonId
            : mode === 'decision'
              ? selectedDecisionId
              : mode === 'work'
                ? selectedWorkId
                : mode === 'entity'
                  ? selectedEntityId
                  : mode === 'model'
                    ? selectedModelKind
                    : selectedGoalId
    return { activeKind, activeId }
  }, [mode, cascade, selectedSpineId, selectedPersonId, selectedDecisionId, selectedWorkId, selectedEntityId, selectedModelKind, selectedGoalId])

  const handleFocusFilterChange = useCallback(
    (partial) => {
      const nextQuery = { ...routeQuery, ...partial }
      lastRequestedKeyRef.current = null
      setRouteQuery(nextQuery)
      const { activeKind, activeId } = activeRouteDescriptor()
      syncRoute(activeKind, activeId, resolvedGraphId, nextQuery)
    },
    [routeQuery, activeRouteDescriptor, syncRoute, resolvedGraphId],
  )

  const handleClearFocusFilters = useCallback(() => {
    const nextQuery = {
      ...routeQuery,
      product: null,
      segment: null,
      owner: null,
      lifecycle: null,
    }
    lastRequestedKeyRef.current = null
    setRouteQuery(nextQuery)
    const { activeKind, activeId } = activeRouteDescriptor()
    syncRoute(activeKind, activeId, resolvedGraphId, nextQuery)
  }, [routeQuery, activeRouteDescriptor, syncRoute, resolvedGraphId])

  const handleOpenSpine = useCallback((spineId = null) => {
    autoSelectedTargetRef.current = null
    explicitGoalsViewRef.current = false
    lastRequestedKeyRef.current = null
    setMode('spine')
    setSelectedSpineId(spineId || null)
    setSelectedWorkId(null)
    setSelectedPersonId(null)
    setSelectedGoalId(null)
    setSelectedDecisionId(null)
    setSelectedEntityId(null)
    setSelectedModelKind(null)
    historySeqRef.current += 1
    setHistoryState({ data: null, loading: false, error: '' })
    const nextQuery = { ...routeQuery, drawer: null }
    setRouteQuery(nextQuery)
    syncRoute('spine', spineId || null, resolvedGraphId, nextQuery)
  }, [routeQuery, resolvedGraphId, syncRoute])

  const handleOpenWork = useCallback((workId = null, nextView = null, nextGroupBy = null) => {
    const targetView = nextView === 'timeline' || nextView === 'cascade' ? nextView : workView
    const targetGroup =
      nextGroupBy === 'goal' || nextGroupBy === 'feature' || nextGroupBy === 'owner'
        ? nextGroupBy
        : workGroupBy
    autoSelectedTargetRef.current = null
    explicitGoalsViewRef.current = false
    lastGoalsWorkViewRef.current = targetView
    lastRequestedKeyRef.current = null
    setMode('work')
    setWorkView(targetView)
    setWorkGroupBy(targetGroup)
    setSelectedWorkId(workId || null)
    setSelectedSpineId(null)
    setSelectedPersonId(null)
    setSelectedGoalId(null)
    setSelectedDecisionId(null)
    setSelectedEntityId(null)
    setSelectedModelKind(null)
    syncRoute('work', workId || null, resolvedGraphId, null, { view: targetView, groupBy: targetGroup })
  }, [syncRoute, resolvedGraphId, workView, workGroupBy])

  const handleLoadWorkChildren = useCallback(
    (parentId, { offset = 0, parentLayer = null } = {}) =>
      api.getWorkCascade({
        groupBy: workGroupBy,
        parentId,
        parentLayer,
        product: routeQuery.product,
        segment: routeQuery.segment,
        owner: routeQuery.owner,
        lifecycle: routeQuery.lifecycle,
        limit: 50,
        offset,
      }),
    [api, workGroupBy, routeQuery.product, routeQuery.segment, routeQuery.owner, routeQuery.lifecycle],
  )

  const mergeWorkDependencies = (prevDeps, nextDeps) => {
    const out = []
    const seen = new Set()
    for (const dep of [...(Array.isArray(prevDeps) ? prevDeps : []), ...(Array.isArray(nextDeps) ? nextDeps : [])]) {
      if (!dep?.blocker_id || !dep?.blocked_id) continue
      const key = `${dep.blocker_id}->${dep.blocked_id}:${dep.predicate || 'blocks'}`
      if (seen.has(key)) continue
      seen.add(key)
      out.push(dep)
    }
    return out
  }

  const handleLoadMoreWorkGroups = useCallback(async () => {
    if (!workData || loadingMoreWorkGroups) return
    const seq = loadSeqRef.current
    const startScopeGen = scopeGenRef.current
    const startOrgId = orgId
    const startGraphId = resolvedGraphId
    const startCollectionKey = workCollectionKey
    const isPageCurrent = () =>
      loadSeqRef.current === seq &&
      scopeGenRef.current === startScopeGen &&
      activeScopeRef.current.orgId === startOrgId &&
      activeScopeRef.current.graphId === startGraphId &&
      loadedWorkCollectionKeyRef.current === startCollectionKey
    const isTimeline = workView === 'timeline'
    const currentEntries = isTimeline
      ? (Array.isArray(workData.items) ? workData.items : [])
      : (Array.isArray(workData.groups) ? workData.groups : [])
    setLoadingMoreWorkGroups(true)
    try {
      const nextRes = await api.getWorkCascade({
        groupBy: workGroupBy,
        view: workView,
        product: routeQuery.product,
        segment: routeQuery.segment,
        owner: routeQuery.owner,
        lifecycle: routeQuery.lifecycle,
        limit: 50,
        offset: currentEntries.length,
        unlinkedLimit: 1,
        unlinkedOffset: 0,
      })
      if (!isPageCurrent()) return
      setWorkData((prev) => {
        if (!prev) return nextRes
        if (isTimeline) {
          const seen = new Set((prev.items || []).map((it) => it.id))
          const merged = [
            ...(prev.items || []),
            ...((nextRes?.items || []).filter((it) => it?.id && !seen.has(it.id))),
          ]
          return {
            ...prev,
            items: merged,
            total_scheduled: nextRes?.total_scheduled ?? prev.total_scheduled,
            has_more: Boolean(nextRes?.has_more),
            dependencies: mergeWorkDependencies(prev.dependencies, nextRes?.dependencies),
          }
        }
        const seen = new Set((prev.groups || []).map((g) => g.id))
        const merged = [
          ...(prev.groups || []),
          ...((nextRes?.groups || []).filter((g) => g?.id && !seen.has(g.id))),
        ]
        return {
          ...prev,
          groups: merged,
          total_groups: nextRes?.total_groups ?? prev.total_groups,
          has_more: Boolean(nextRes?.has_more),
        }
      })
    } catch (err) {
      if (!isPageCurrent()) return
      setActionError(err?.message || (isTimeline ? 'Could not load more scheduled items.' : 'Could not load more work groups.'))
    } finally {
      setLoadingMoreWorkGroups(false)
    }
  }, [api, orgId, resolvedGraphId, workCollectionKey, workData, loadingMoreWorkGroups, workView, workGroupBy, routeQuery.product, routeQuery.segment, routeQuery.owner, routeQuery.lifecycle])

  const handleLoadMoreWorkUnlinked = useCallback(async () => {
    const isTimeline = workView === 'timeline'
    const bucket = isTimeline ? workData?.unscheduled : workData?.unlinked
    if (!bucket || loadingMoreWorkUnlinked) return
    const seq = loadSeqRef.current
    const startScopeGen = scopeGenRef.current
    const startOrgId = orgId
    const startGraphId = resolvedGraphId
    const startCollectionKey = workCollectionKey
    const isPageCurrent = () =>
      loadSeqRef.current === seq &&
      scopeGenRef.current === startScopeGen &&
      activeScopeRef.current.orgId === startOrgId &&
      activeScopeRef.current.graphId === startGraphId &&
      loadedWorkCollectionKeyRef.current === startCollectionKey
    const currentItems = Array.isArray(bucket.items) ? bucket.items : []
    setLoadingMoreWorkUnlinked(true)
    try {
      const nextRes = await api.getWorkCascade({
        groupBy: workGroupBy,
        view: workView,
        product: routeQuery.product,
        segment: routeQuery.segment,
        owner: routeQuery.owner,
        lifecycle: routeQuery.lifecycle,
        limit: 1,
        offset: 0,
        unlinkedLimit: 25,
        unlinkedOffset: currentItems.length,
      })
      if (!isPageCurrent()) return
      setWorkData((prev) => {
        if (!prev) return nextRes
        if (isTimeline) {
          if (!prev.unscheduled) return nextRes
          const seen = new Set((prev.unscheduled.items || []).map((u) => u.id))
          const merged = [
            ...(prev.unscheduled.items || []),
            ...((nextRes?.unscheduled?.items || []).filter((u) => u?.id && !seen.has(u.id))),
          ]
          return {
            ...prev,
            dependencies: mergeWorkDependencies(prev.dependencies, nextRes?.dependencies),
            unscheduled: {
              ...prev.unscheduled,
              items: merged,
              total_count: nextRes?.unscheduled?.total_count ?? prev.unscheduled.total_count,
              has_more: Boolean(nextRes?.unscheduled?.has_more),
            },
          }
        }
        if (!prev.unlinked) return nextRes
        const seen = new Set((prev.unlinked.items || []).map((u) => u.id))
        const merged = [
          ...(prev.unlinked.items || []),
          ...((nextRes?.unlinked?.items || []).filter((u) => u?.id && !seen.has(u.id))),
        ]
        return {
          ...prev,
          unlinked: {
            ...prev.unlinked,
            items: merged,
            total_count: nextRes?.unlinked?.total_count ?? prev.unlinked.total_count,
            has_more: Boolean(nextRes?.unlinked?.has_more),
          },
        }
      })
    } catch (err) {
      if (!isPageCurrent()) return
      setActionError(err?.message || (isTimeline ? 'Could not load more unscheduled items.' : 'Could not load more unlinked work items.'))
    } finally {
      setLoadingMoreWorkUnlinked(false)
    }
  }, [api, orgId, resolvedGraphId, workCollectionKey, workData, loadingMoreWorkUnlinked, workView, workGroupBy, routeQuery.product, routeQuery.segment, routeQuery.owner, routeQuery.lifecycle])

  const handleBulkPlaceGoals = useCallback(
    (goalIds, targetParentId) =>
      runWrite(async () => {
        for (const gid of goalIds) {
          if (!gid || gid === targetParentId) continue
          await api.linkRelation({
            from_id: targetParentId,
            to_id: gid,
            predicate: 'hasPart',
          })
        }
      }, { reloadOnError: true }),
    [api, runWrite],
  )

  const handleMarkTopLevelGoals = useCallback(
    (goalObjs) => {
      const nextTop = new Set(topLevelGoalIds)
      for (const goal of goalObjs) {
        if (goal?.id) nextTop.add(goal.id)
      }
      setTopLevelGoalIds(nextTop)
      saveTopLevelGoalIds(orgId, resolvedGraphId, nextTop)
    },
    [topLevelGoalIds, orgId, resolvedGraphId],
  )

  const handleSearch = useCallback((q, opts) => api.search(q, opts), [api])
  const handleFetchCandidates = useCallback((req) => api.getCandidates(req), [api])
  const handleConnect = useCallback((body) => runWrite(() => api.linkRelation(body)), [api, runWrite])
  const handleUnlinkRelation = useCallback((body) => runWrite(() => api.unlinkRelation(body)), [api, runWrite])
  const handleGetGoalWorkItems = useCallback((gid, opts) => api.getGoalWorkItems(gid, opts), [api])
  const handleOpenPeople = useCallback((personId = null) => {
    autoSelectedTargetRef.current = null
    explicitGoalsViewRef.current = false
    lastRequestedKeyRef.current = null
    setMode('people')
    setSelectedPersonId(personId || null)
    setSelectedSpineId(null)
    setSelectedGoalId(null)
    setSelectedWorkId(null)
    setSelectedDecisionId(null)
    setSelectedEntityId(null)
    setSelectedModelKind(null)
    syncRoute('people', personId || null, resolvedGraphId)
  }, [syncRoute, resolvedGraphId])
  useEffect(() => {
    peopleWorkMoreSeqRef.current += 1
    setLoadingMorePeopleWork(false)
  }, [mode, selectedPersonId, orgId, resolvedGraphId])
  const handleLoadMoreDirectWork = useCallback(async () => {
    if (mode !== 'people' || !selectedPersonId || loadingMorePeopleWork) return
    const cur = peopleData?.direct_work_items
    if (!cur?.has_more) return
    const seq = loadSeqRef.current
    const moreSeq = ++peopleWorkMoreSeqRef.current
    const reqPersonId = selectedPersonId
    const existing = Array.isArray(cur.items) ? cur.items : []
    setLoadingMorePeopleWork(true)
    try {
      const nextRes = await api.getPeopleGoals({
        personId: reqPersonId,
        product: routeQuery.product,
        segment: routeQuery.segment,
        owner: routeQuery.owner,
        lifecycle: routeQuery.lifecycle,
        includeDrafts: routeQuery.lifecycle === 'include_drafts' || routeQuery.lifecycle === 'all',
        includeCompleted: routeQuery.lifecycle === 'all',
        workLimit: 5,
        workOffset: existing.length,
      })
      if (loadSeqRef.current !== seq || peopleWorkMoreSeqRef.current !== moreSeq) return
      setPeopleData((prev) => {
        if (!prev || prev.mode !== 'focus' || prev.person?.id !== reqPersonId) return prev
        const prevItems = Array.isArray(prev.direct_work_items?.items) ? prev.direct_work_items.items : []
        const seen = new Set(prevItems.map((it) => it?.id))
        const appended = (nextRes?.direct_work_items?.items || []).filter((it) => it?.id && !seen.has(it.id))
        return {
          ...prev,
          direct_work_items: {
            ...(nextRes?.direct_work_items || prev.direct_work_items),
            items: [...prevItems, ...appended],
          },
        }
      })
    } catch (err) {
      if (loadSeqRef.current !== seq || peopleWorkMoreSeqRef.current !== moreSeq) return
      setActionError(err?.message || 'Could not load more direct work items.')
    } finally {
      if (peopleWorkMoreSeqRef.current === moreSeq) setLoadingMorePeopleWork(false)
    }
  }, [api, mode, selectedPersonId, loadingMorePeopleWork, peopleData, routeQuery.product, routeQuery.segment, routeQuery.owner, routeQuery.lifecycle])
  const handleMitigate = useCallback((body) => runWrite(() => api.mitigateRelation(body)), [api, runWrite])
  const handleCloseConnect = useCallback(() => {
    setConnectState(null)
    setPickModeActive(false)
  }, [])

  const handleOpenBlueprint = useCallback((view) => {
    const reconciliation = view === 'reconciliation'
    const nextQuery = { ...routeQuery, drawer: null }
    setRouteQuery(nextQuery)
    setHistoryState({ data: null, loading: false, error: '' })
    setConnectState(null)
    setDriftNotice('')
    setDriftError('')
    autoSelectedTargetRef.current = null
    explicitGoalsViewRef.current = false
    setMode('model')
    setSelectedModelKind(null)
    setModelViewPref(reconciliation ? 'reconciliation' : 'blueprint')
    setModelIncludeEmpty(true)
    setModelInstances(null)
    setSelectedGoalId(null)
    setSelectedWorkId(null)
    setSelectedPersonId(null)
    setSelectedDecisionId(null)
    setSelectedEntityId(null)
    syncRoute('data-model', null, resolvedGraphId, nextQuery, { view: reconciliation ? 'reconciliation' : null })
  }, [syncRoute, resolvedGraphId, routeQuery])

  const handleOpenKind = useCallback((slug) => {
    autoSelectedTargetRef.current = null
    explicitGoalsViewRef.current = false
    setMode('model')
    setSelectedModelKind(slug || 'all')
    setModelViewPref('instances')
    setSelectedGoalId(null)
    setSelectedWorkId(null)
    setSelectedPersonId(null)
    setSelectedDecisionId(null)
    setSelectedEntityId(null)
    syncRoute('data-model', slug || 'all')
  }, [syncRoute])

  const handleOpenAllEntities = useCallback(() => {
    autoSelectedTargetRef.current = null
    explicitGoalsViewRef.current = false
    setMode('model')
    setSelectedModelKind('all')
    setModelViewPref('instances')
    setSelectedGoalId(null)
    setSelectedWorkId(null)
    setSelectedPersonId(null)
    setSelectedDecisionId(null)
    setSelectedEntityId(null)
    syncRoute('data-model', 'all')
  }, [syncRoute])

  const handleOpenEntity = useCallback((entityId) => {
    if (!entityId) return
    autoSelectedTargetRef.current = null
    explicitGoalsViewRef.current = false
    setNeighborhoodFilters({ limit: 36, neighborKinds: null })
    setMode('entity')
    setSelectedEntityId(entityId)
    setSelectedGoalId(null)
    setSelectedWorkId(null)
    setSelectedPersonId(null)
    setSelectedDecisionId(null)
    setSelectedModelKind(null)
    syncRoute('entity', entityId)
  }, [syncRoute])

  const handleOpenGoal = useCallback((goalId) => {
    if (!goalId) return
    autoSelectedTargetRef.current = null
    explicitGoalsViewRef.current = false
    lastGoalsWorkViewRef.current = 'strategy'
    setMode('goal')
    setSelectedGoalId(goalId)
    setSelectedWorkId(null)
    setSelectedPersonId(null)
    setSelectedDecisionId(null)
    setSelectedEntityId(null)
    setSelectedModelKind(null)
    syncRoute('goals', goalId)
  }, [syncRoute])

  const handleOpenDecision = useCallback((decisionId) => {
    if (!decisionId) return
    autoSelectedTargetRef.current = null
    explicitGoalsViewRef.current = false
    setMode('decision')
    setSelectedDecisionId(decisionId)
    setSelectedGoalId(null)
    setSelectedWorkId(null)
    setSelectedPersonId(null)
    setSelectedEntityId(null)
    setSelectedModelKind(null)
    syncRoute('decisions', decisionId)
  }, [syncRoute])

  const handleSelectSearchResult = useCallback(
    (action) => {
      if (!action?.type) return
      if (action.type === 'all_goals') {
        handleShowAllGoals()
      } else if (action.type === 'goal') {
        handleOpenGoal(action.id)
      } else if (action.type === 'decision') {
        handleOpenDecision(action.id)
      } else if (action.type === 'entity') {
        handleOpenEntity(action.id)
      } else if (action.type === 'model_blueprint') {
        handleOpenBlueprint()
      } else if (action.type === 'model_kind') {
        handleOpenKind(action.slug)
      }
    },
    [handleOpenGoal, handleOpenDecision, handleOpenEntity, handleOpenBlueprint, handleOpenKind],
  )

  const handleToggleIncludeEmpty = useCallback(() => {
    setModelIncludeEmpty((prev) => !prev)
  }, [])

  const handleExpandBucket = useCallback((kindSlug) => {
    if (!kindSlug) return
    setNeighborhoodFilters({ limit: 80, neighborKinds: [kindSlug] })
  }, [])

  const handleResetNeighborFilter = useCallback(() => {
    setNeighborhoodFilters({ limit: 36, neighborKinds: null })
  }, [])

  const handleLoadMoreInstances = useCallback(async () => {
    if (!modelInstances || loadingMoreModel) return
    const seq = loadSeqRef.current
    const targetSlug = selectedModelKind || modelInstances?.kind?.canonical_kind || 'all'
    const currentRows = Array.isArray(modelInstances.instances) ? modelInstances.instances : []
    setLoadingMoreModel(true)
    try {
      const nextRes = await api.getModelKindInstances(targetSlug, {
        limit: 40,
        offset: currentRows.length,
        includeDrafts: true,
      })
      if (loadSeqRef.current !== seq) return
      setModelInstances((prev) => {
        if (!prev) return nextRes
        const seenNodes = new Set((prev.instances || []).map((n) => n.id))
        const mergedNodes = [
          ...(prev.instances || []),
          ...((nextRes?.instances || []).filter((n) => n?.id && !seenNodes.has(n.id))),
        ]
        const edgeKey = (e) => e.id || `${e.from_id}|${e.predicate}|${e.to_id}`
        const seenEdges = new Set((prev.edges || []).map(edgeKey))
        const mergedEdges = [
          ...(prev.edges || []),
          ...((nextRes?.edges || []).filter((e) => !seenEdges.has(edgeKey(e)))),
        ]
        return {
          ...nextRes,
          instances: mergedNodes,
          edges: mergedEdges,
        }
      })
    } catch (err) {
      if (loadSeqRef.current !== seq) return
      setActionError(err?.message || 'Could not load more items.')
    } finally {
      setLoadingMoreModel(false)
    }
  }, [api, modelInstances, loadingMoreModel, selectedModelKind])

  async function createGoalAndOpen(title) {
    const trimmed = String(title || '').trim()
    if (!trimmed) throw new Error('Goal title is required.')
    const res = await runWrite(() =>
      api.createGoal({
        title: trimmed,
        kind: 'core:goal',
      }),
    )
    const newId = res?.goal_id || res?.id
    if (newId) {
      setFirstGoalTitle('')
      setCreateGoalOpen(false)
      setMode('goal')
      setSelectedGoalId(newId)
      syncRoute('goals', newId)
    }
    return res
  }

  async function handleCreateFirstGoal(e) {
    e.preventDefault()
    try {
      await createGoalAndOpen(firstGoalTitle)
    } catch {
      // The action banner is set by runWrite; keep the form open for a retry.
    }
  }

  async function handleCopyShareLink() {
    const { activeKind, activeId } = activeRouteDescriptor()
    const hash = buildMapHash({
      kind: activeKind,
      id: activeId,
      graphId: resolvedGraphId,
      ...routeQuery,
      orgId: orgIdForHash(activeKind),
      view: activeKind === 'work' ? workView : modelViewPref,
      groupBy: activeKind === 'work' ? workGroupBy : null,
    })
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
    setDriftDrawerOpen(false)
    setDriftDrawerEntityId(null)
    setClarifyDrawerOpen(false)
    setClarifyNotice('')
    setClarifyError('')
    if (routeQuery.drawer === 'drift' || routeQuery.drawer === 'clarify') {
      const nextQuery = { ...routeQuery, drawer: null }
      setRouteQuery(nextQuery)
      const { activeKind, activeId } = activeRouteDescriptor()
      syncRoute(activeKind, activeId, resolvedGraphId, nextQuery)
    }
    setHistoryNotice('')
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

  useEffect(() => {
    return () => {
      if (undoTimerRef.current) clearTimeout(undoTimerRef.current)
    }
  }, [])

  const showUndoLockInToast = useCallback((entityId, title) => {
    if (undoTimerRef.current) clearTimeout(undoTimerRef.current)
    setUndoToast({ kind: 'supersession', entityId, title: title || entityId })
    undoTimerRef.current = setTimeout(() => {
      setUndoToast(null)
      undoTimerRef.current = null
    }, 8000)
  }, [])

  const showUndoDriftToast = useCallback((entityId, title, systemName) => {
    if (undoTimerRef.current) clearTimeout(undoTimerRef.current)
    setUndoToast({
      kind: 'drift_dismiss',
      entityId,
      title: title || entityId,
      systemName: systemName || 'external system',
    })
    undoTimerRef.current = setTimeout(() => {
      setUndoToast(null)
      undoTimerRef.current = null
    }, 8000)
  }, [])

  const dismissUndoToast = useCallback(() => {
    if (undoTimerRef.current) {
      clearTimeout(undoTimerRef.current)
      undoTimerRef.current = null
    }
    setUndoToast(null)
  }, [])

  const driftItems = useMemo(
    () => (Array.isArray(driftQueue?.items) ? driftQueue.items : []),
    [driftQueue],
  )
  const driftByEntityId = useMemo(() => {
    const map = new Map()
    for (const item of driftItems) {
      if (item?.entity_id) map.set(item.entity_id, item)
    }
    return map
  }, [driftItems])

  const clarifyItems = useMemo(
    () => (Array.isArray(clarifyQueue?.items) ? clarifyQueue.items : []),
    [clarifyQueue],
  )
  const clarifyTotalOpen = useMemo(() => {
    const raw = Number(clarifyQueue?.total_open)
    return Number.isFinite(raw) && raw > 0 ? raw : clarifyItems.length
  }, [clarifyQueue, clarifyItems.length])

  const clearDrawerQuery = useCallback(() => {
    if (routeQuery.drawer) {
      const nextQuery = { ...routeQuery, drawer: null }
      setRouteQuery(nextQuery)
      const { activeKind, activeId } = activeRouteDescriptor()
      syncRoute(activeKind, activeId, resolvedGraphId, nextQuery)
    }
  }, [routeQuery, activeRouteDescriptor, syncRoute, resolvedGraphId])

  const handleOpenDrift = useCallback(
    (entityId = null) => {
      setConnectState(null)
      setPickModeActive(false)
      setHistoryState({ data: null, loading: false, error: '' })
      setClarifyDrawerOpen(false)
      setClarifyNotice('')
      setClarifyError('')
      setDriftNotice('')
      setDriftError('')
      setDriftDrawerOpen(true)
      setDriftDrawerEntityId(entityId || null)
      pendingDriftEntityRef.current = entityId || null
      if (routeQuery.drawer !== 'drift') {
        const nextQuery = { ...routeQuery, drawer: 'drift' }
        setRouteQuery(nextQuery)
        const { activeKind, activeId } = activeRouteDescriptor()
        syncRoute(activeKind, activeId, resolvedGraphId, nextQuery)
      }
    },
    [routeQuery, activeRouteDescriptor, syncRoute, resolvedGraphId],
  )

  const handleOpenClarify = useCallback(() => {
    setConnectState(null)
    setPickModeActive(false)
    setHistoryState({ data: null, loading: false, error: '' })
    setDriftDrawerOpen(false)
    setDriftDrawerEntityId(null)
    setDriftNotice('')
    setDriftError('')
    setClarifyNotice('')
    setClarifyError('')
    setClarifyDrawerOpen(true)
    if (routeQuery.drawer !== 'clarify') {
      const nextQuery = { ...routeQuery, drawer: 'clarify' }
      setRouteQuery(nextQuery)
      const { activeKind, activeId } = activeRouteDescriptor()
      syncRoute(activeKind, activeId, resolvedGraphId, nextQuery)
    }
  }, [routeQuery, activeRouteDescriptor, syncRoute, resolvedGraphId])

  const handleCloseClarify = useCallback(() => {
    setClarifyDrawerOpen(false)
    setClarifyNotice('')
    setClarifyError('')
    clearDrawerQuery()
  }, [clearDrawerQuery])

  const handleAcceptClarifyItem = useCallback(
    async (item) => {
      if (!item?.id) return
      setClarifyBusy(true)
      setClarifyError('')
      setClarifyNotice('')
      try {
        const res = await runWrite(() =>
          api.batchAcceptClarify({ itemIds: [item.id], minConfidence: 0 }),
        )
        const acceptedCount =
          typeof res?.count === 'number'
            ? res.count
            : Array.isArray(res?.accepted_ids)
              ? res.accepted_ids.length
              : 1
        setClarifyNotice(
          acceptedCount > 0
            ? 'Accepted suggestion and updated the map.'
            : 'This suggestion was already resolved.',
        )
      } catch (err) {
        setClarifyError(err?.message || 'Could not accept suggestion.')
      } finally {
        setClarifyBusy(false)
      }
    },
    [api, runWrite],
  )

  const handleBatchAcceptClarify = useCallback(
    async (itemIds) => {
      if (!Array.isArray(itemIds) || itemIds.length === 0) return
      setClarifyBusy(true)
      setClarifyError('')
      setClarifyNotice('')
      try {
        const res = await runWrite(() =>
          api.batchAcceptClarify({ itemIds, minConfidence: 0.85 }),
        )
        const acceptedCount =
          typeof res?.count === 'number'
            ? res.count
            : (Array.isArray(res?.accepted_ids) ? res.accepted_ids.length : itemIds.length)
        setClarifyNotice(
          acceptedCount === 1
            ? 'Accepted 1 high-confidence suggestion.'
            : `Accepted ${acceptedCount} high-confidence suggestions.`,
        )
      } catch (err) {
        setClarifyError(err?.message || 'Could not accept high-confidence suggestions.')
      } finally {
        setClarifyBusy(false)
      }
    },
    [api, runWrite],
  )

  const handleSnoozeClarifyItem = useCallback(
    async (item) => {
      if (!item?.id) return
      setClarifyBusy(true)
      setClarifyError('')
      setClarifyNotice('')
      try {
        await runWrite(() => api.snoozeClarifyItem(item.id, { days: 14, mute: false }))
        setClarifyNotice('Snoozed for 14 days.')
      } catch (err) {
        setClarifyError(err?.message || 'Could not snooze question.')
      } finally {
        setClarifyBusy(false)
      }
    },
    [api, runWrite],
  )

  const handleMuteClarifyItem = useCallback(
    async (item) => {
      if (!item?.id) return
      setClarifyBusy(true)
      setClarifyError('')
      setClarifyNotice('')
      try {
        await runWrite(() => api.snoozeClarifyItem(item.id, { days: 365, mute: true }))
        setClarifyNotice('Muted similar questions.')
      } catch (err) {
        setClarifyError(err?.message || 'Could not mute similar questions.')
      } finally {
        setClarifyBusy(false)
      }
    },
    [api, runWrite],
  )

  const handleDismissClarifyItem = useCallback(
    async (item) => {
      if (!item?.id) return
      setClarifyBusy(true)
      setClarifyError('')
      setClarifyNotice('')
      try {
        await runWrite(() => api.dismissClarifyItem(item.id, {}))
        setClarifyNotice('Question dismissed.')
      } catch (err) {
        setClarifyError(err?.message || 'Could not dismiss question.')
      } finally {
        setClarifyBusy(false)
      }
    },
    [api, runWrite],
  )

  const handleMergeHoldItem = useCallback(
    async (item, targetId = null) => {
      if (!item?.id) return
      setClarifyBusy(true)
      setClarifyError('')
      setClarifyNotice('')
      try {
        await runWrite(() =>
          api.resolveEntityHoldMerge(item.id, targetId ? { target_id: targetId } : {}),
        )
        setClarifyNotice('Merged the entity with the existing one.')
      } catch (err) {
        setClarifyError(err?.message || 'Could not merge the entity.')
      } finally {
        setClarifyBusy(false)
      }
    },
    [api, runWrite],
  )

  const handleKeepSeparateHoldItem = useCallback(
    async (item) => {
      if (!item?.id) return
      setClarifyBusy(true)
      setClarifyError('')
      setClarifyNotice('')
      try {
        await runWrite(() => api.resolveEntityHoldKeepSeparate(item.id, {}))
        setClarifyNotice('Kept the entities separate and guarded the pair.')
      } catch (err) {
        setClarifyError(err?.message || 'Could not keep the entities separate.')
      } finally {
        setClarifyBusy(false)
      }
    },
    [api, runWrite],
  )

  const handleCloseDrift = useCallback(() => {
    setDriftDrawerOpen(false)
    setDriftDrawerEntityId(null)
    setDriftNotice('')
    setDriftError('')
    dismissUndoToast()
    clearDrawerQuery()
  }, [dismissUndoToast, clearDrawerQuery])

  const handleWritebackDrift = useCallback(
    async (item) => {
      if (!item?.entity_id) return
      setDriftBusy(true)
      setDriftError('')
      setDriftNotice('')
      try {
        const res = await runWrite(() => api.writebackCanonicalDrift(item.entity_id, {}))
        const sys = item.system_name || 'external system'
        if (res?.reconverged) {
          setDriftNotice(`Synced to ${sys}.`)
        } else if (res?.writeback?.dry_run) {
          setDriftNotice(`Sync request recorded for ${sys}; waiting for external sync confirmation.`)
        } else {
          setDriftNotice(`Sync submitted to ${sys}.`)
        }
      } catch (err) {
        setDriftError(err?.message || 'Could not sync to external system.')
      } finally {
        setDriftBusy(false)
      }
    },
    [api, runWrite],
  )

  const handleSnoozeDrift = useCallback(
    async (item) => {
      if (!item?.entity_id) return
      setDriftBusy(true)
      setDriftError('')
      setDriftNotice('')
      try {
        await runWrite(() => api.snoozeCanonicalDrift(item.entity_id, { snoozed: true }))
        setDriftDrawerOpen(false)
        setDriftDrawerEntityId(null)
        clearDrawerQuery()
      } catch (err) {
        setDriftError(err?.message || 'Could not snooze sync alert.')
      } finally {
        setDriftBusy(false)
      }
    },
    [api, runWrite, clearDrawerQuery],
  )

  const handleDismissDrift = useCallback(
    async (item) => {
      if (!item?.entity_id) return
      setDriftBusy(true)
      setDriftError('')
      setDriftNotice('')
      try {
        await runWrite(() => api.dismissCanonicalDrift(item.entity_id, {}))
        keepToastOnNextDrawerExitRef.current = true
        setDriftDrawerOpen(false)
        setDriftDrawerEntityId(null)
        clearDrawerQuery()
        showUndoDriftToast(
          item.entity_id,
          item.entity_name || item.entity_id,
          item.system_name,
        )
      } catch (err) {
        setDriftError(err?.message || 'Could not dismiss sync alert.')
      } finally {
        setDriftBusy(false)
      }
    },
    [api, runWrite, clearDrawerQuery, showUndoDriftToast],
  )

  const handleRestoreDrift = useCallback(
    async (entityId) => {
      if (!entityId) return
      dismissUndoToast()
      setDriftBusy(true)
      setDriftError('')
      try {
        await runWrite(() => api.restoreCanonicalDrift(entityId, {}))
      } catch {
        // Error banner handled by runWrite
      } finally {
        setDriftBusy(false)
      }
    },
    [api, runWrite, dismissUndoToast],
  )

  const handleApproveSupersession = useCallback(
    async (transitionId, entityObj = null, supObj = null) => {
      if (!transitionId) return
      setSupersessionBusy(true)
      try {
        const explicitOldId = supObj?.old_id || entityObj?.id || null
        const body = {
          ...(explicitOldId ? { old_id: explicitOldId } : {}),
          ...(supObj?.new_id ? { new_id: supObj.new_id } : {}),
        }
        await runWrite(() => api.approveSupersession(transitionId, body))
        const oldId = explicitOldId || transitionId
        const label = entityObj?.name || entityObj?.title || oldId
        showUndoLockInToast(oldId, label)
        if (historyState.data?.entity?.id === oldId) {
          handleOpenHistory(oldId)
        }
      } catch {
        // Error banner handled by runWrite
      } finally {
        setSupersessionBusy(false)
      }
    },
    [api, runWrite, showUndoLockInToast, historyState.data?.entity?.id],
  )

  const handleRejectSupersession = useCallback(
    async (transitionId, entityObj = null, supObj = null) => {
      if (!transitionId) return
      setSupersessionBusy(true)
      try {
        const explicitOldId = supObj?.old_id || entityObj?.id || null
        const body = {
          ...(explicitOldId ? { old_id: explicitOldId } : {}),
          ...(supObj?.new_id ? { new_id: supObj.new_id } : {}),
        }
        await runWrite(() => api.rejectSupersession(transitionId, body))
        const oldId = explicitOldId || transitionId
        if (historyState.data?.entity?.id === oldId) {
          handleOpenHistory(oldId)
        }
      } catch {
        // Error banner handled by runWrite
      } finally {
        setSupersessionBusy(false)
      }
    },
    [api, runWrite, historyState.data?.entity?.id],
  )

  const handleRestoreSupersession = useCallback(
    async (entityId) => {
      if (!entityId) return
      dismissUndoToast()
      setSupersessionBusy(true)
      try {
        await runWrite(() => api.restoreSupersession(entityId, { old_id: entityId }))
        if (historyState.data?.entity?.id === entityId) {
          handleOpenHistory(entityId)
        }
      } catch {
        // Error banner handled by runWrite
      } finally {
        setSupersessionBusy(false)
      }
    },
    [api, runWrite, dismissUndoToast, historyState.data?.entity?.id],
  )

  const handleUnmergeEntity = useCallback(
    async (receipt) => {
      const mergedId = receipt?.merged_id
      if (!mergedId || !receipt?.merge_id) return
      const seq = ++historySeqRef.current
      setUnmergeBusy(true)
      setHistoryNotice('')
      try {
        await runWrite(() => api.unmergeEntity(mergedId, { merge_id: receipt.merge_id }))
        const focusId = receipt.survivor_id || historyState.data?.entity?.id || mergedId
        if (focusId) {
          const data = await api.getEntityHistory(focusId)
          if (historySeqRef.current !== seq) return
          setHistoryState({ data, loading: false, error: '' })
        }
        if (historySeqRef.current !== seq) return
        setHistoryNotice('Entity unmerged and restored.')
      } catch {
        // Error banner handled by runWrite
      } finally {
        setUnmergeBusy(false)
      }
    },
    [api, runWrite, historyState.data?.entity?.id],
  )

  const handleCloseHistory = useCallback(() => {
    setHistoryNotice('')
    setHistoryState({ data: null, loading: false, error: '' })
    if (routeQuery.drawer) {
      const nextQuery = { ...routeQuery, drawer: null }
      setRouteQuery(nextQuery)
      const { activeKind, activeId } = activeRouteDescriptor()
      syncRoute(activeKind, activeId, resolvedGraphId, nextQuery)
    }
  }, [routeQuery, activeRouteDescriptor, syncRoute, resolvedGraphId])

  // Deep-link `?drawer=supersession` & `?drawer=drift`: open the corresponding
  // drawer directly on the target item and clean up on browser Back / exit.
  const supersessionDrawerOpenedRef = useRef(null)
  const prevDrawerRef = useRef(routeQuery.drawer)
  useEffect(() => {
    const prevDrawer = prevDrawerRef.current
    prevDrawerRef.current = routeQuery.drawer
    const targetId =
      mode === 'spine'
        ? selectedSpineId
        : mode === 'people'
          ? selectedPersonId
          : mode === 'goal'
            ? selectedGoalId
            : mode === 'work'
              ? selectedWorkId
              : mode === 'decision'
                ? selectedDecisionId
                : mode === 'entity'
                  ? selectedEntityId
                  : null

    if (routeQuery.drawer === 'clarify') {
      supersessionDrawerOpenedRef.current = null
      pendingDriftEntityRef.current = null
      setConnectState(null)
      setPickModeActive(false)
      setHistoryState({ data: null, loading: false, error: '' })
      setDriftDrawerOpen(false)
      setDriftDrawerEntityId(null)
      setDriftNotice('')
      setDriftError('')
      setClarifyDrawerOpen(true)
      return
    }
    if (prevDrawer === 'clarify') {
      setClarifyDrawerOpen(false)
      setClarifyNotice('')
      setClarifyError('')
    }

    if (routeQuery.drawer === 'drift') {
      supersessionDrawerOpenedRef.current = null
      setConnectState(null)
      setPickModeActive(false)
      setHistoryState({ data: null, loading: false, error: '' })
      setClarifyDrawerOpen(false)
      setClarifyNotice('')
      setClarifyError('')
      setDriftDrawerOpen(true)
      if (prevDrawer !== 'drift') {
        const explicit = pendingDriftEntityRef.current
        pendingDriftEntityRef.current = null
        if (explicit) {
          setDriftDrawerEntityId(explicit)
        } else if (targetId) {
          setDriftDrawerEntityId(targetId)
        }
      }
      return
    }
    pendingDriftEntityRef.current = null
    if (prevDrawer === 'drift') {
      setDriftDrawerOpen(false)
      setDriftDrawerEntityId(null)
      setDriftNotice('')
      setDriftError('')
      if (keepToastOnNextDrawerExitRef.current) {
        keepToastOnNextDrawerExitRef.current = false
      } else {
        dismissUndoToast()
      }
    }

    if (routeQuery.drawer !== 'supersession') {
      supersessionDrawerOpenedRef.current = null
      if (prevDrawer === 'supersession') {
        setHistoryState({ data: null, loading: false, error: '' })
      }
      return
    }
    if (!targetId) return
    if (mode === 'spine') {
      // BusinessSpineView renders its inline Supersession Inspector when the
      // card is present in spineData; if not present (e.g. already settled/archived),
      // open HistoryDrawer so Restore as active is immediately reachable.
      if (!spineData) return
      const inSpine = Array.isArray(spineData.items) && spineData.items.some((c) => c?.id === targetId)
      if (inSpine) return
    }
    const key = `${resolvedGraphId}:${mode}:${targetId}:supersession`
    if (supersessionDrawerOpenedRef.current === key) return
    supersessionDrawerOpenedRef.current = key
    handleOpenHistory(targetId)
  }, [
    routeQuery.drawer,
    mode,
    selectedSpineId,
    selectedPersonId,
    selectedGoalId,
    selectedWorkId,
    selectedDecisionId,
    selectedEntityId,
    spineData,
    resolvedGraphId,
    dismissUndoToast,
  ])

  const totalModelEntities = Number(blueprint?.total_entities || 0)
  const totalWorkItems = workData?.view === 'timeline'
    ? Number(workData?.total_scheduled || 0) + Number(workData?.unscheduled?.total_count || 0)
    : Number(workData?.total_groups || 0) + Number(workData?.unlinked?.total_count || 0)
  const workDataMatchesView = Boolean(
    workData &&
      ((workView === 'timeline' && workData.view === 'timeline') ||
        (workView === 'cascade' && workData.view !== 'timeline')),
  )
  const hasActiveFocusFilters = Boolean(
    routeQuery.product ||
      routeQuery.segment ||
      routeQuery.owner ||
      (routeQuery.lifecycle && routeQuery.lifecycle !== 'active'),
  )

  // The Day-1 CTA belongs only to a SUCCESSFUL empty read: not before the first
  // load, not while loading, not when filters hide items, and not beside an error banner.
  const isEmptyGraph =
    loadedOnce &&
    !loading &&
    !graphsPending &&
    !hasActiveFocusFilters &&
    goals.length === 0 &&
    structuredDecisionCount === 0 &&
    loggedNotesCount === 0 &&
    totalModelEntities === 0 &&
    totalWorkItems === 0 &&
    Number(spineData?.total_count || 0) === 0 &&
    Number(peopleData?.summary?.people_count || 0) === 0 &&
    mode !== 'model' &&
    mode !== 'work' &&
    mode !== 'people' &&
    mode !== 'spine' &&
    !unavailableError &&
    !actionError

  const isAllGoalsOverview =
    mode === 'goal' &&
    !selectedGoalId &&
    !cascade &&
    (goals.length > 1 || (hasActiveFocusFilters && goals.length === 1)) &&
    !unavailableError
  const shouldExpectInstances = Boolean(selectedModelKind) || modelViewPref === 'instances'
  const showReconciliation = mode === 'model' && modelViewPref === 'reconciliation'
  const hasModelCanvas =
    mode === 'model' && !showReconciliation &&
    (Boolean(modelInstances) || (!shouldExpectInstances && Boolean(blueprint)))
  const hasEntityCanvas = mode === 'entity' && Boolean(entityNeighborhood)
  const hasWorkView = mode === 'work' && workDataMatchesView
  const hasPeopleCanvas = mode === 'people' && Boolean(peopleData)
  const hasSpineView = mode === 'spine' && Boolean(spineData)
  const hasSpatialCanvas =
    (mode === 'goal' && (Boolean(cascade) || isAllGoalsOverview)) ||
    (mode === 'decision' && Boolean(decisionGraph)) ||
    hasPeopleCanvas ||
    hasModelCanvas ||
    hasEntityCanvas
  const hasActiveLensCanvas = hasSpatialCanvas || hasWorkView || hasSpineView || showReconciliation
  const isLoadingCanvas =
    (loading || graphsPending) && !hasActiveLensCanvas && !unavailableError && !actionError
  const historyOpen = Boolean(historyState.data || historyState.loading || historyState.error)

  const pickMode = useMemo(() => {
    if (!pickModeActive || !connectState?.fromEntity || connectState.targetEdge || !hasSpatialCanvas) {
      return null
    }
    const activeEdges = mode === 'decision'
      ? (decisionGraph?.edges || [])
      : mode === 'people'
        ? (peopleData?.mode === 'focus' && peopleData?.person?.id
          ? (() => {
            const pid = peopleData.person.id
            const derived = []
            const addOwners = (node) => {
              if (!node?.id) return
              for (const o of node.owners || []) {
                if (o?.id) derived.push({ from_id: o.id, to_id: node.id, predicate: 'ownedBy' })
              }
            }
            for (const g of peopleData.owned_goals || []) {
              if (!g?.id) continue
              derived.push({ from_id: pid, to_id: g.id, predicate: 'ownedBy' })
              addOwners(g)
              for (const sg of g.sub_goals || []) {
                if (sg?.id) {
                  derived.push({ from_id: g.id, to_id: sg.id, predicate: 'hasPart' })
                  addOwners(sg)
                }
              }
              for (const wi of g.open_work_items || []) {
                if (wi?.id) {
                  derived.push({ from_id: g.id, to_id: wi.id, predicate: 'hasPart' })
                  addOwners(wi)
                }
              }
            }
            for (const dw of peopleData.direct_work_items?.items || []) {
              if (dw?.id) {
                derived.push({ from_id: pid, to_id: dw.id, predicate: 'ownedBy' })
                addOwners(dw)
              }
            }
            for (const ag of peopleData.delegated_agents || []) {
              if (!ag?.id) continue
              derived.push({ from_id: pid, to_id: ag.id, predicate: 'managedBy' })
              addOwners(ag)
              for (const aw of ag.active_work_items || []) {
                if (aw?.id) {
                  derived.push({ from_id: ag.id, to_id: aw.id, predicate: 'ownedBy' })
                  addOwners(aw)
                }
              }
            }
            return derived
          })()
          : [...(peopleData?.ownership_edges || []), ...(peopleData?.goal_edges || [])])
        : mode === 'entity'
          ? (entityNeighborhood?.edges || [])
          : mode === 'model'
            ? (modelInstances?.edges || [])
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
  }, [
    pickModeActive,
    connectState,
    hasSpatialCanvas,
    mode,
    decisionGraph?.edges,
    peopleData?.mode,
    peopleData?.person?.id,
    peopleData?.owned_goals,
    peopleData?.direct_work_items?.items,
    peopleData?.delegated_agents,
    peopleData?.ownership_edges,
    peopleData?.goal_edges,
    entityNeighborhood?.edges,
    modelInstances?.edges,
    cascade?.edges,
    isAllGoalsOverview,
    goalEdges,
  ])

  // The Goals lens never fetches the People overview, so the inline owner picker
  // would open with zero candidates. Fall back to the owners already present on
  // the loaded goals/cascade (remote search still covers everyone else).
  const ownerPeopleCandidates = useMemo(() => {
    if (Array.isArray(peopleData?.people) && peopleData.people.length > 0) return peopleData.people
    const seen = new Map()
    const add = (o) => {
      if (!o?.id || seen.has(String(o.id))) return
      seen.set(String(o.id), {
        id: o.id,
        title: o.title || o.name || o.id,
        kind_label: o.kind_label || o.kind || '',
      })
    }
    for (const g of goals || []) for (const o of g?.owners || []) add(o)
    for (const n of cascade?.nodes || []) for (const o of n?.owners || []) add(o)
    return [...seen.values()]
  }, [peopleData, goals, cascade])

  const activeDriftItem = useMemo(() => {
    if (!driftDrawerOpen) return null
    if (driftDrawerEntityId) {
      return driftByEntityId.get(driftDrawerEntityId) || null
    }
    const contextualId =
      mode === 'entity'
        ? selectedEntityId
        : mode === 'spine'
          ? selectedSpineId
          : mode === 'people'
            ? selectedPersonId
            : mode === 'goal'
              ? selectedGoalId
              : mode === 'work'
                ? selectedWorkId
                : mode === 'decision'
                  ? selectedDecisionId
                  : null
    if (contextualId && driftByEntityId.has(contextualId)) {
      return driftByEntityId.get(contextualId)
    }
    return driftItems[0] || null
  }, [
    driftDrawerOpen,
    driftDrawerEntityId,
    driftByEntityId,
    driftItems,
    mode,
    selectedEntityId,
    selectedSpineId,
    selectedPersonId,
    selectedGoalId,
    selectedWorkId,
    selectedDecisionId,
  ])

  const externalInspector = useMemo(() => {
    if (!hasActiveLensCanvas) return null
    if (connectState && canWrite) {
      return (
        <ConnectComposer
          fromEntity={connectState.fromEntity}
          toEntity={connectState.toEntity}
          targetEdge={connectState.targetEdge}
          contextView={connectState.contextView}
          defaultPredicate={connectState.defaultPredicate}
          canPickOnGraph={hasSpatialCanvas && !connectState.targetEdge}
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
    if (clarifyDrawerOpen) {
      return (
        <ClarifyDrawer
          items={clarifyItems}
          totalOpen={clarifyTotalOpen}
          canWrite={canWrite}
          actionBusy={clarifyBusy}
          loading={loading && !clarifyQueue}
          notice={clarifyNotice}
          error={clarifyError}
          onAcceptItem={handleAcceptClarifyItem}
          onBatchAccept={handleBatchAcceptClarify}
          onResolveHoldMerge={handleMergeHoldItem}
          onResolveHoldKeepSeparate={handleKeepSeparateHoldItem}
          onSnoozeItem={handleSnoozeClarifyItem}
          onMuteItem={handleMuteClarifyItem}
          onDismissItem={handleDismissClarifyItem}
          onViewEntity={handleOpenEntity}
          onClose={handleCloseClarify}
        />
      )
    }
    if (driftDrawerOpen) {
      return (
        <DriftDrawer
          driftItem={activeDriftItem}
          driftItems={driftItems}
          canWrite={canWrite}
          actionBusy={driftBusy}
          notice={driftNotice}
          error={driftError}
          onSelectDriftEntity={(eid) => {
            setDriftDrawerEntityId(eid || null)
            setDriftNotice('')
            setDriftError('')
          }}
          onWriteback={handleWritebackDrift}
          onSnooze={handleSnoozeDrift}
          onDismiss={handleDismissDrift}
          onClose={handleCloseDrift}
        />
      )
    }
    if (historyOpen) {
      return (
        <HistoryDrawer
          history={historyState.data}
          loading={historyState.loading}
          error={historyState.error}
          focusSupersession={routeQuery.drawer === 'supersession'}
          actionBusy={supersessionBusy || unmergeBusy}
          notice={historyNotice}
          onApproveSupersession={handleApproveSupersession}
          onRejectSupersession={handleRejectSupersession}
          onRestoreSupersession={handleRestoreSupersession}
          onUnmerge={handleUnmergeEntity}
          onClose={handleCloseHistory}
        />
      )
    }
    return null
  }, [
    hasActiveLensCanvas,
    hasSpatialCanvas,
    connectState,
    canWrite,
    pickModeActive,
    handleSearch,
    handleFetchCandidates,
    handleConnect,
    handleMitigate,
    handleCloseConnect,
    clarifyDrawerOpen,
    clarifyItems,
    clarifyTotalOpen,
    clarifyBusy,
    clarifyQueue,
    clarifyNotice,
    clarifyError,
    loading,
    handleAcceptClarifyItem,
    handleBatchAcceptClarify,
    handleMergeHoldItem,
    handleKeepSeparateHoldItem,
    handleSnoozeClarifyItem,
    handleMuteClarifyItem,
    handleDismissClarifyItem,
    handleOpenEntity,
    handleCloseClarify,
    driftDrawerOpen,
    activeDriftItem,
    driftItems,
    driftBusy,
    driftNotice,
    driftError,
    handleWritebackDrift,
    handleSnoozeDrift,
    handleDismissDrift,
    handleCloseDrift,
    historyOpen,
    historyState.data,
    historyState.loading,
    historyState.error,
    routeQuery.drawer,
    supersessionBusy,
    unmergeBusy,
    historyNotice,
    handleApproveSupersession,
    handleRejectSupersession,
    handleRestoreSupersession,
    handleUnmergeEntity,
    handleCloseHistory,
  ])

  const selectedGoalObj = goals.find((g) => g.id === selectedGoalId) || null
  const selectedDecisionObj = decisions.find((d) => (d.decision_id || d.id) === selectedDecisionId) || null
  const activeProjectionStatus = useMemo(() => {
    if (mode === 'spine') return spineData?.projection_status || null
    if (mode === 'people') return peopleData?.projection_status || null
    if (mode === 'work') return workData?.projection_status || null
    if (mode === 'decision') {
      return decisionGraph ? decisionGraph.projection_status : listProjectionStatus.decisions
    }
    if (mode === 'model') {
      return modelInstances ? modelInstances.projection_status : blueprint?.projection_status
    }
    if (mode === 'entity') {
      return entityNeighborhood ? entityNeighborhood.projection_status : historyState.data?.projection_status
    }
    return cascade ? cascade.projection_status : listProjectionStatus.goals
  }, [
    mode,
    spineData,
    peopleData,
    workData,
    decisionGraph,
    modelInstances,
    blueprint,
    entityNeighborhood,
    historyState.data,
    cascade,
    listProjectionStatus,
  ])
  const currentFocusLabel =
    mode === 'sources'
      ? 'Sources'
      : mode === 'spine'
      ? 'Business Map'
      : mode === 'people'
        ? (peopleData?.mode === 'focus' ? (peopleData?.person?.title || 'Person Focus') : 'People & Roles')
        : mode === 'goal'
        ? selectedGoalObj?.title || (isAllGoalsOverview ? `All goals (${goals.length})` : cascade?.root?.title || '')
        : mode === 'work'
          ? focusedWorkItem?.title || (workView === 'timeline' ? 'Work Timeline' : 'Work Cascade')
          : mode === 'decision'
            ? selectedDecisionObj?.title || decisionGraph?.decision?.title || ''
            : mode === 'entity'
              ? entityNeighborhood?.entity?.title || historyState.data?.entity?.title || ''
              : modelInstances?.kind?.kind_label || 'Data Model'

  const graphHasAnyItems =
    goals.length > 0 ||
    structuredDecisionCount > 0 ||
    loggedNotesCount > 0 ||
    totalModelEntities > 0 ||
    totalWorkItems > 0 ||
    Number(spineData?.total_count || 0) > 0
  const isDetailView =
    (mode === 'goal' && Boolean(selectedGoalId || cascade)) ||
    (mode === 'decision' && Boolean(selectedDecisionId || decisionGraph))
  const showFocusBar =
    !isDetailView &&
    (mode === 'spine' || mode === 'goal' || mode === 'work' || (mode === 'people' && !selectedPersonId) || mode === 'decision') &&
    !graphsPending &&
    (graphHasAnyItems || hasActiveFocusFilters)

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
                const full = graphOptionLabel(g)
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

          <div className="sm-seg" role="group" aria-label="Map view">
                <button
                  type="button"
                  className={`sm-seg-btn ${mode === 'spine' ? 'active' : ''}`}
                  onClick={() => handleOpenSpine(null)}
                >
                  Business Map
                </button>
                <button
                  type="button"
                  className={`sm-seg-btn ${mode === 'goal' || mode === 'work' ? 'active' : ''}`}
                  aria-pressed={mode === 'goal' || mode === 'work'}
                  onClick={() => {
                    if (mode === 'goal') {
                      if (goals.length === 1 && goals[0]?.id && !hasActiveFocusFilters) {
                        handleOpenGoal(goals[0].id)
                      } else {
                        handleShowAllGoals()
                      }
                      return
                    }
                    if (mode === 'work') {
                      handleOpenWork(null, workView, workGroupBy)
                      return
                    }
                    const remembered = lastGoalsWorkViewRef.current
                    if (remembered === 'cascade' || remembered === 'timeline') {
                      handleOpenWork(null, remembered, workGroupBy)
                    } else if (goals.length === 1 && goals[0]?.id && !hasActiveFocusFilters) {
                      handleOpenGoal(goals[0].id)
                    } else {
                      handleShowAllGoals()
                    }
                  }}
                >
                  Goals &amp; Work
                </button>
                <button
                  type="button"
                  className={`sm-seg-btn ${mode === 'people' ? 'active' : ''}`}
                  aria-pressed={mode === 'people'}
                  onClick={() => handleOpenPeople(null)}
                >
                  People &amp; Roles
                </button>
                <button
                  type="button"
                  className={`sm-seg-btn ${mode === 'decision' ? 'active' : ''}`}
                  disabled={structuredDecisionCount === 0 && loggedNotesCount === 0 && !hasActiveFocusFilters}
                  onClick={() => {
                    const structuredList = decisions.filter(isStructuredDecision)
                    const targetDid =
                      selectedDecisionId ||
                      structuredList[0]?.decision_id ||
                      structuredList[0]?.id ||
                      (includeLoggedNotes ? (decisions[0]?.decision_id || decisions[0]?.id || null) : null)
                    if (targetDid) {
                      handleOpenDecision(targetDid)
                    } else {
                      autoSelectedTargetRef.current = null
                      setMode('decision')
                      setSelectedDecisionId(null)
                      setSelectedGoalId(null)
                      setSelectedWorkId(null)
                      setSelectedEntityId(null)
                      setSelectedModelKind(null)
                      setDecisionGraph(null)
                      syncRoute('decisions', null)
                    }
                  }}
                >
                  Decisions ({structuredDecisionCount})
                </button>
                <button
                  type="button"
                  className={`sm-seg-btn ${mode === 'model' ? 'active' : ''}`}
                  onClick={() => handleOpenBlueprint()}
                >
                  Data Model
                </button>
                {sourcesProps && (
                  <button
                    type="button"
                    className={`sm-seg-btn ${mode === 'sources' ? 'active' : ''}`}
                    aria-pressed={mode === 'sources'}
                    data-knowledge-sources-tab="true"
                    onClick={() => {
                      setMode('sources')
                      syncRoute('sources', null)
                    }}
                  >
                    Sources
                  </button>
                )}
          </div>

          <MapSearchBar
            goals={goals}
            decisions={decisions}
            blueprintKinds={blueprint?.kinds || []}
            blueprintTotal={totalModelEntities}
            currentFocusLabel={currentFocusLabel}
            onSearch={handleSearch}
            onSelect={handleSelectSearchResult}
          />
        </div>

        <div className="sm-toolbar-actions">
          {mode !== 'model' && (
            <>
              <button type="button" className="sm-chip-btn" onClick={() => handleOpenBlueprint('reconciliation')}>
                Reconcile
              </button>
              <button
                type="button"
                className={`sm-clarify-pill-btn ${clarifyDrawerOpen ? 'active' : ''} ${clarifyTotalOpen > 0 ? 'has-items' : ''}`}
                data-map-clarify-badge="true"
                aria-pressed={clarifyDrawerOpen}
                onClick={() => (clarifyDrawerOpen ? handleCloseClarify() : handleOpenClarify())}
              >
                {clarifyTotalOpen > 0 ? `Clarify · ${clarifyTotalOpen}` : 'Clarify'}
              </button>
              {driftItems.length > 0 && (
                <button
                  type="button"
                  className="sm-drift-pill-btn"
                  data-map-drift-badge="true"
                  onClick={() => handleOpenDrift(driftItems[0]?.entity_id || null)}
                >
                  {driftHeadlineForSystem(driftItems[0]?.system_name)}
                  {driftItems.length > 1 ? ` (${driftItems.length})` : ''}
                </button>
              )}
            </>
          )}
          {mode === 'decision' && loggedNotesCount > 0 && (
            <button
              type="button"
              className={`sm-chip-btn ${includeLoggedNotes ? 'active' : ''}`}
              aria-pressed={includeLoggedNotes}
              onClick={() => {
                setIncludeLoggedNotes((prev) => {
                  const next = !prev
                  if (!next && selectedDecisionObj && !isStructuredDecision(selectedDecisionObj)) {
                    setSelectedDecisionId(null)
                    setDecisionGraph(null)
                  }
                  return next
                })
              }}
            >
              Include logged notes ({loggedNotesCount})
            </button>
          )}
          <button type="button" className="sm-chip-btn" onClick={handleCopyShareLink}>
            {copiedNotice || 'Copy link'}
          </button>
        </div>
      </div>

      {mode === 'sources' && sourcesProps && (
        <KnowledgeSourcesView
          orgId={orgId}
          graphId={resolvedGraphId}
          graphs={graphs}
          {...sourcesProps}
        />
      )}

      {mode !== 'sources' && !showReconciliation && <ProjectionStatusBanner status={activeProjectionStatus} />}

      {mode === 'model' && (
        <div className="sm-submode-bar">
          <div className="sm-seg" role="group" aria-label="Data Model view">
            <button
              type="button"
              className={`sm-seg-btn ${!showReconciliation ? 'active' : ''}`}
              aria-pressed={!showReconciliation}
              onClick={() => handleOpenBlueprint()}
            >
              Ontology &amp; Packs
            </button>
            <button
              type="button"
              className={`sm-seg-btn ${showReconciliation ? 'active' : ''}`}
              aria-pressed={showReconciliation}
              onClick={() => handleOpenBlueprint('reconciliation')}
            >
              Entity Reconciliation
            </button>
          </div>
          {!showReconciliation && onOpenPacks && activeGraphObj && (
            <button type="button" className="sm-chip-btn" onClick={(e) => onOpenPacks(resolvedGraphId, e.currentTarget)}>
              Manage packs
            </button>
          )}
        </div>
      )}

      {(mode === 'goal' || mode === 'work') && !unavailableError && (
        <div className="sm-submode-bar">
          <div className="sm-seg" role="group" aria-label="Goals and Work view">
            <button
              type="button"
              className={`sm-seg-btn ${mode === 'goal' ? 'active' : ''}`}
              aria-pressed={mode === 'goal'}
              onClick={() => {
                if (goals.length === 1 && goals[0]?.id && !hasActiveFocusFilters) {
                  handleOpenGoal(goals[0].id)
                } else {
                  handleShowAllGoals()
                }
              }}
            >
              Goal Mind Map ({goals.length})
            </button>
            <button
              type="button"
              className={`sm-seg-btn ${mode === 'work' && workView === 'cascade' ? 'active' : ''}`}
              aria-pressed={mode === 'work' && workView === 'cascade'}
              onClick={() => handleOpenWork(null, 'cascade', workGroupBy)}
            >
              Cascade
            </button>
            <button
              type="button"
              className={`sm-seg-btn ${mode === 'work' && workView === 'timeline' ? 'active' : ''}`}
              aria-pressed={mode === 'work' && workView === 'timeline'}
              onClick={() => handleOpenWork(null, 'timeline', workGroupBy)}
            >
              Timeline
            </button>
          </div>
        </div>
      )}

      {showFocusBar && (
        <MapFocusBar
          options={focusOptions}
          filters={routeQuery}
          loading={loading && !focusOptions}
          onChange={handleFocusFilterChange}
          onClear={handleClearFocusFilters}
        />
      )}

      {isDetailView && hasActiveFocusFilters && (mode === 'goal' || mode === 'decision') && !graphsPending && (
        <div className="sm-banner" role="status" aria-label="Active map filters">
          <span>Map filters are active in this view.</span>
          <button type="button" className="sm-chip-btn" onClick={handleClearFocusFilters}>
            Clear filters
          </button>
        </div>
      )}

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

      {showReconciliation && !graphsPending && (
        <ReconciliationInbox
          key={JSON.stringify([orgId, resolvedGraphId])}
          api={api}
          onVerdict={(body) => runWrite(() => api.submitReconciliationFeedback(body))}
          onWriteback={handleWritebackDrift}
          syncNotice={driftNotice}
          syncBusy={driftBusy}
        />
      )}

      {mode !== 'sources' && isLoadingCanvas && (
        <div className="sm-card sm-loading-card" role="status" aria-live="polite">
          <span className="sm-spinner" aria-hidden="true" />
          <span>
            Loading knowledge map for <strong>{activeGraphName}</strong>…
          </span>
        </div>
      )}

      {mode !== 'sources' && isEmptyGraph && (
        <div className="sm-card">
          <h3 className="sm-card-title">Your map is empty</h3>
          <p className="sm-dim">
            {canWrite
              ? 'Tortoise builds this map automatically as your connected AI agents work — or kick it off here from your website or a goal.'
              : 'Tortoise builds this map automatically as your connected AI agents work.'}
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
                    {graphOptionLabel(g)}
                  </button>
                ))}
              </div>
            </div>
          )}
          <div className="sm-pill-group">
            {typeof onOpenDataSources === 'function' && (
              <button type="button" className="sm-btn" onClick={onOpenDataSources}>
                Connect an agent →
              </button>
            )}
            {canWrite && (
              <button type="button" className="sm-btn" onClick={() => handleOpenSpine(null)}>
                Seed from website
              </button>
            )}
            {canWrite && (
              <button type="button" className="sm-btn primary" onClick={() => setCreateGoalOpen((v) => !v)}>
                + Add a goal here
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

      {mode === 'entity' && !entityNeighborhood && !isLoadingCanvas && (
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
              {driftByEntityId.get(selectedEntityId) && (
                <button
                  type="button"
                  className="sm-drift-pill-btn"
                  onClick={() => handleOpenDrift(selectedEntityId)}
                >
                  {driftHeadlineForSystem(driftByEntityId.get(selectedEntityId).system_name)}
                  {formatLastSyncedAgo(driftByEntityId.get(selectedEntityId).last_synced_at)
                    ? ` · ${formatLastSyncedAgo(driftByEntityId.get(selectedEntityId).last_synced_at)}`
                    : ''}
                </button>
              )}
            </div>
          )}
        </section>
      )}

      {(hasModelCanvas || hasEntityCanvas) && (
        <BusinessModelMap
          viewType={mode === 'entity' ? 'neighborhood' : (modelInstances ? 'instances' : 'blueprint')}
          blueprint={blueprint}
          instancesPayload={modelInstances}
          neighborhood={entityNeighborhood}
          includeEmpty={modelIncludeEmpty}
          onToggleIncludeEmpty={handleToggleIncludeEmpty}
          canWrite={canWrite}
          driftByEntityId={driftByEntityId}
          externalInspector={externalInspector}
          pickMode={pickMode}
          loadingMore={loadingMoreModel}
          onOpenBlueprint={handleOpenBlueprint}
          onOpenKind={handleOpenKind}
          onOpenAllEntities={handleOpenAllEntities}
          onLoadMoreInstances={handleLoadMoreInstances}
          onOpenEntity={handleOpenEntity}
          onOpenGoal={handleOpenGoal}
          onOpenDecision={handleOpenDecision}
          onExpandBucket={handleExpandBucket}
          onResetNeighborFilter={handleResetNeighborFilter}
          activeNeighborKind={neighborhoodFilters.neighborKinds?.[0] || null}
          onOpenDrift={handleOpenDrift}
          onOpenHistory={handleOpenHistory}
          onOpenConnect={(fromEntity, opts = {}) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setDriftDrawerOpen(false)
            setDriftDrawerEntityId(null)
            setClarifyDrawerOpen(false)
            setClarifyNotice('')
            setClarifyError('')
            if (routeQuery.drawer === 'drift' || routeQuery.drawer === 'clarify') clearDrawerQuery()
            setConnectState({
              fromEntity,
              toEntity: opts.toEntity || null,
              contextView: opts.contextView || null,
              defaultPredicate: opts.defaultPredicate || null,
            })
          }}
          onMitigateEdge={(edge) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setDriftDrawerOpen(false)
            setDriftDrawerEntityId(null)
            setClarifyDrawerOpen(false)
            setClarifyNotice('')
            setClarifyError('')
            if (routeQuery.drawer === 'drift' || routeQuery.drawer === 'clarify') clearDrawerQuery()
            setConnectState({ targetEdge: edge })
          }}
          onDeleteOperator={(opId) => runWrite(() => api.deleteOperator(opId)).catch(() => {})}
          onPatchEntity={(eid, body) => runWrite(() => api.patchEntity(eid, body))}
          onPromoteEntity={(eid, body = {}) => runWrite(() => api.promoteEntity(eid, body))}
          onRetractEntity={(eid, body = {}) => runWrite(() => api.retractEntity(eid, body), { clearWorkSelectionId: eid })}
        />
      )}

      {!hasActiveLensCanvas && connectState && canWrite && (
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

      {mode === 'spine' && (spineData || !isLoadingCanvas) && !unavailableError && (
        <BusinessSpineView
          spineData={spineData}
          websiteStatus={websiteStatus}
          onOpenDataSources={onOpenDataSources}
          onCreateGoal={canWrite ? createGoalAndOpen : null}
          driftByEntityId={driftByEntityId}
          selectedId={selectedSpineId}
          focusSupersession={routeQuery.drawer === 'supersession'}
          loading={loading && !spineData}
          actionBusy={supersessionBusy}
          filters={spineFilters}
          hasActiveFilters={Boolean(
            hasActiveFocusFilters ||
              spineFilters.q ||
              spineFilters.contestedOnly,
          )}
          emptyStateCta={
            canWrite ? (
              <WebsiteSeedStep
                orgId={orgId}
                graphId={resolvedGraphId}
                fetchImpl={fetchImpl || undefined}
                showSkip={false}
                ctaLabel="Refresh Business Map"
                onOpenSpine={() => {
                  lastRequestedKeyRef.current = null
                  setReloadNonce((n) => n + 1)
                }}
              />
            ) : null
          }
          externalInspector={externalInspector}
          onFilterChange={(partial) => {
            lastRequestedKeyRef.current = null
            setSpineFilters((prev) => ({ ...prev, ...partial }))
          }}
          onSelectCard={(cid) => {
            setSelectedSpineId(cid)
            if (driftDrawerOpen) {
              setDriftDrawerOpen(false)
              setDriftDrawerEntityId(null)
            }
            if (clarifyDrawerOpen) {
              setClarifyDrawerOpen(false)
              setClarifyNotice('')
              setClarifyError('')
            }
            if (routeQuery.drawer) {
              const nextQuery = { ...routeQuery, drawer: null }
              setRouteQuery(nextQuery)
              syncRoute('spine', cid, resolvedGraphId, nextQuery)
            } else {
              syncRoute('spine', cid)
            }
          }}
          onOpenDrift={handleOpenDrift}
          onOpenHistory={handleOpenHistory}
          onOpenEntity={handleOpenEntity}
          onApproveSupersession={handleApproveSupersession}
          onRejectSupersession={handleRejectSupersession}
          onRestoreSupersession={handleRestoreSupersession}
        />
      )}

      {mode === 'work' && workView === 'cascade' && (workDataMatchesView || !isLoadingCanvas) && !unavailableError && (
        <WorkCascadeView
          workData={workDataMatchesView ? workData : null}
          focusedItem={focusedWorkItem}
          focusedItemId={selectedWorkId}
          cacheRevision={`${resolvedGraphId}:${workMutationRev}`}
          groupBy={workGroupBy}
          loading={loading && !workDataMatchesView}
          loadingMoreGroups={loadingMoreWorkGroups}
          loadingMoreUnlinked={loadingMoreWorkUnlinked}
          canWrite={canWrite}
          externalInspector={externalInspector}
          onChangeGroupBy={(nextGroup) => {
            if (nextGroup === workGroupBy) return
            lastRequestedKeyRef.current = null
            setWorkGroupBy(nextGroup)
            syncRoute('work', selectedWorkId, resolvedGraphId, null, { view: workView, groupBy: nextGroup })
          }}
          onLoadChildren={handleLoadWorkChildren}
          onLoadMoreGroups={handleLoadMoreWorkGroups}
          onLoadMoreUnlinked={handleLoadMoreWorkUnlinked}
          onSelectItem={(wid) => {
            setSelectedWorkId(wid)
            syncRoute('work', wid, resolvedGraphId, null, { view: workView, groupBy: workGroupBy })
          }}
          onOpenGoal={handleOpenGoal}
          onOpenEntity={handleOpenEntity}
          onOpenHistory={handleOpenHistory}
          onOpenConnect={(fromEntity, opts = {}) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setDriftDrawerOpen(false)
            setDriftDrawerEntityId(null)
            setClarifyDrawerOpen(false)
            setClarifyNotice('')
            setClarifyError('')
            if (routeQuery.drawer === 'drift' || routeQuery.drawer === 'clarify') clearDrawerQuery()
            setConnectState({
              fromEntity,
              toEntity: opts.toEntity || null,
              contextView: opts.contextView || null,
              defaultPredicate: opts.defaultPredicate || null,
            })
          }}
          onPatchEntity={(eid, body) => runWrite(() => api.patchEntity(eid, body))}
          onPromoteEntity={(eid, body = {}) => runWrite(() => api.promoteEntity(eid, body))}
          onRetractEntity={(eid, body = {}) => runWrite(() => api.retractEntity(eid, body), { clearWorkSelectionId: eid })}
        />
      )}

      {mode === 'work' && workView === 'timeline' && (workDataMatchesView || !isLoadingCanvas) && !unavailableError && (
        <WorkTimelineView
          workData={workDataMatchesView ? workData : null}
          focusedItem={focusedWorkItem}
          focusedItemId={selectedWorkId}
          groupBy={workGroupBy}
          loading={loading && !workDataMatchesView}
          loadingMoreScheduled={loadingMoreWorkGroups}
          loadingMoreUnscheduled={loadingMoreWorkUnlinked}
          canWrite={canWrite}
          externalInspector={externalInspector}
          onChangeGroupBy={(nextGroup) => {
            if (nextGroup === workGroupBy) return
            lastRequestedKeyRef.current = null
            setWorkGroupBy(nextGroup)
            syncRoute('work', selectedWorkId, resolvedGraphId, null, { view: workView, groupBy: nextGroup })
          }}
          onLoadMoreScheduled={handleLoadMoreWorkGroups}
          onLoadMoreUnscheduled={handleLoadMoreWorkUnlinked}
          onSelectItem={(wid) => {
            setSelectedWorkId(wid)
            syncRoute('work', wid, resolvedGraphId, null, { view: workView, groupBy: workGroupBy })
          }}
          onOpenGoal={handleOpenGoal}
          onOpenEntity={handleOpenEntity}
          onOpenHistory={handleOpenHistory}
          onOpenConnect={(fromEntity, opts = {}) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setDriftDrawerOpen(false)
            setDriftDrawerEntityId(null)
            setClarifyDrawerOpen(false)
            setClarifyNotice('')
            setClarifyError('')
            if (routeQuery.drawer === 'drift' || routeQuery.drawer === 'clarify') clearDrawerQuery()
            setConnectState({
              fromEntity,
              toEntity: opts.toEntity || null,
              contextView: opts.contextView || null,
              defaultPredicate: opts.defaultPredicate || null,
            })
          }}
          onPatchEntity={(eid, body) => runWrite(() => api.patchEntity(eid, body))}
          onPromoteEntity={(eid, body = {}) => runWrite(() => api.promoteEntity(eid, body))}
          onRetractEntity={(eid, body = {}) => runWrite(() => api.retractEntity(eid, body), { clearWorkSelectionId: eid })}
        />
      )}

      {mode === 'goal' && goals.length === 0 && hasActiveFocusFilters && !isLoadingCanvas && !unavailableError && (
        <div className="sm-card" role="region" aria-label="Filtered goals empty state">
          <h3 className="sm-card-title">No goals match the current focus filters</h3>
          <p className="sm-dim">Clear or adjust the Focus Bar filters above to see more goals.</p>
          <div className="sm-pill-group">
            <button type="button" className="sm-btn" onClick={handleClearFocusFilters}>
              Clear filters
            </button>
          </div>
        </div>
      )}

      {mode === 'goal' && loadedOnce && goals.length === 0 && !cascade && !selectedGoalId && !hasActiveFocusFilters && !isLoadingCanvas && !unavailableError && !actionError && !isEmptyGraph && (
        <div className="sm-card" role="region" aria-label="Goals empty state">
          <h3 className="sm-card-title">No goals yet</h3>
          <p className="sm-dim">
            Create your first goal to track targets, indicators, linked work, and decisions here.
          </p>
          <div className="sm-pill-group">
            {canWrite && (
              <button type="button" className="sm-btn primary" onClick={() => setCreateGoalOpen((v) => !v)}>
                + Add a goal here
              </button>
            )}
            {typeof onOpenDataSources === 'function' && (
              <button type="button" className="sm-btn" onClick={onOpenDataSources}>
                Connect an agent →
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

      {mode === 'people' && peopleData && !unavailableError && (
        <PeopleGoalsGraph
          peopleData={peopleData}
          canWrite={canWrite}
          externalInspector={externalInspector}
          pickMode={pickMode}
          includeDrafts={routeQuery.lifecycle === 'include_drafts' || routeQuery.lifecycle === 'all'}
          mutationRev={workMutationRev}
          loadingMoreDirectWork={loadingMorePeopleWork}
          onSelectPerson={handleOpenPeople}
          onBackToOverview={() => handleOpenPeople(null)}
          onLoadMoreDirectWork={handleLoadMoreDirectWork}
          onGetGoalWorkItems={handleGetGoalWorkItems}
          onZoomGoal={handleOpenGoal}
          onOpenEntity={handleOpenEntity}
          onOpenHistory={handleOpenHistory}
          onOpenConnect={(fromEntity, opts = {}) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setDriftDrawerOpen(false)
            setDriftDrawerEntityId(null)
            setClarifyDrawerOpen(false)
            setClarifyNotice('')
            setClarifyError('')
            if (routeQuery.drawer === 'drift' || routeQuery.drawer === 'clarify') clearDrawerQuery()
            setConnectState({
              fromEntity,
              toEntity: opts.toEntity || null,
              contextView: opts.contextView || null,
              defaultPredicate: opts.defaultPredicate || null,
            })
          }}
          onPatchEntity={(eid, body) => runWrite(() => api.patchEntity(eid, body))}
          onLinkRelation={handleConnect}
          onUnlinkRelation={handleUnlinkRelation}
          onSearch={handleSearch}
          onPromoteEntity={(eid, body = {}) => runWrite(() => api.promoteEntity(eid, body))}
          onRetractEntity={(eid, body = {}) => runWrite(() => api.retractEntity(eid, body), { clearWorkSelectionId: eid })}
        />
      )}

      {mode === 'goal' && (cascade || isAllGoalsOverview) && (
        <GoalCascadeMap
          cascade={cascade}
          overview={isAllGoalsOverview ? { goals, edges: goalEdges } : null}
          totalGoalCount={goals.length}
          goalsTruncated={goalsTruncated || hasActiveFocusFilters}
          canWrite={canWrite}
          feeds={feeds}
          externalInspector={externalInspector}
          pickMode={pickMode}
          topLevelGoalIds={topLevelGoalIds}
          onZoom={(id) => {
            autoSelectedTargetRef.current = null
            lastGoalsWorkViewRef.current = 'strategy'
            setMode('goal')
            setSelectedGoalId(id)
            setSelectedWorkId(null)
            setSelectedDecisionId(null)
            setSelectedEntityId(null)
            syncRoute('goals', id)
          }}
          onShowAllGoals={(goals.length > 1 || hasActiveFocusFilters) ? handleShowAllGoals : null}
          onOpenDecision={(did) => {
            setMode('decision')
            setSelectedDecisionId(did)
            syncRoute('decisions', did)
          }}
          onOpenHistory={handleOpenHistory}
          onOpenConnect={(fromEntity, opts = {}) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setDriftDrawerOpen(false)
            setDriftDrawerEntityId(null)
            setClarifyDrawerOpen(false)
            setClarifyNotice('')
            setClarifyError('')
            if (routeQuery.drawer === 'drift' || routeQuery.drawer === 'clarify') clearDrawerQuery()
            setConnectState({ fromEntity, toEntity: opts.toEntity || null, contextView: opts.contextView || null, defaultPredicate: opts.defaultPredicate || null })
          }}
          onMitigateEdge={(edge) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setDriftDrawerOpen(false)
            setDriftDrawerEntityId(null)
            setClarifyDrawerOpen(false)
            setClarifyNotice('')
            setClarifyError('')
            if (routeQuery.drawer === 'drift' || routeQuery.drawer === 'clarify') clearDrawerQuery()
            setConnectState({ targetEdge: edge })
          }}
          onDeleteOperator={(opId) => runWrite(() => api.deleteOperator(opId)).catch(() => {})}
          onCreateTarget={(gid, body) => runWrite(() => api.createGoalTarget(gid, body))}
          onPatchEntity={(eid, body) => runWrite(() => api.patchEntity(eid, body))}
          onPromoteEntity={(eid, body = {}) => runWrite(() => api.promoteEntity(eid, body))}
          onRetractEntity={(eid, body = {}) => runWrite(() => api.retractEntity(eid, body), { clearWorkSelectionId: eid })}
          onBulkPlaceGoals={handleBulkPlaceGoals}
          onMarkTopLevelGoals={handleMarkTopLevelGoals}
          onOpenDataSources={onOpenDataSources}
          onGetGoalWorkItems={handleGetGoalWorkItems}
          onOpenPerson={handleOpenPeople}
          onLinkRelation={handleConnect}
          onUnlinkRelation={handleUnlinkRelation}
          onSearch={handleSearch}
          availablePeople={ownerPeopleCandidates}
          mutationRev={workMutationRev}
          includeDrafts={routeQuery.lifecycle === 'include_drafts' || routeQuery.lifecycle === 'all'}
        />
      )}

      {mode === 'decision' && !decisionGraph && !isLoadingCanvas && !unavailableError && !isEmptyGraph && (
        <div className="sm-card" role="region" aria-label="Decisions empty state">
          <h3 className="sm-card-title">No decisions with compared options yet</h3>
          <p className="sm-dim">
            {loggedNotesCount > 0
              ? `This graph has ${loggedNotesCount} logged ${loggedNotesCount === 1 ? 'note' : 'notes'} without compared options.`
              : 'Record a decision with compared options to weigh arguments and confidence here.'}
          </p>
          {loggedNotesCount > 0 && !includeLoggedNotes && (
            <div className="sm-pill-group">
              <button
                type="button"
                className="sm-btn"
                onClick={() => setIncludeLoggedNotes(true)}
              >
                View {loggedNotesCount} logged {loggedNotesCount === 1 ? 'note' : 'notes'}
              </button>
            </div>
          )}
        </div>
      )}

      {mode === 'decision' && decisions.length > 1 && decisionGraph && (
        <div className="sm-decision-switcher" role="navigation" aria-label="Switch decision">
          {decisions.map((d) => {
            const did = d.decision_id || d.id
            const activeDid = decisionGraph?.decision?.decision_id || decisionGraph?.decision?.id || selectedDecisionId
            const isActive = Boolean(did && did === activeDid)
            const fullTitle = sanitizeDisplayText(d.title || did, 'Decision')
            const shortTitle = fullTitle.length > 42 ? `${fullTitle.slice(0, 41).trimEnd()}…` : fullTitle
            const isNote = !isStructuredDecision(d)
            return (
              <button
                key={did}
                type="button"
                className={`sm-chip-btn sm-btn-xs ${isActive ? 'active' : ''}`}
                aria-pressed={isActive}
                title={fullTitle}
                onClick={() => handleOpenDecision(did)}
              >
                <span>{shortTitle}</span>
                {isNote && <span className="sm-pill dim">Logged note</span>}
              </button>
            )
          })}
        </div>
      )}

      {mode === 'decision' && decisionGraph && (
        <DecisionArgumentGraph
          decisionGraph={decisionGraph}
          canWrite={canWrite}
          externalInspector={externalInspector}
          pickMode={pickMode}
          onOpenEntity={handleOpenEntity}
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
              syncRoute('goals', gid)
            }
          }}
          onMitigateEdge={(edge) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setDriftDrawerOpen(false)
            setDriftDrawerEntityId(null)
            setClarifyDrawerOpen(false)
            setClarifyNotice('')
            setClarifyError('')
            if (routeQuery.drawer === 'drift' || routeQuery.drawer === 'clarify') clearDrawerQuery()
            setConnectState({ targetEdge: edge })
          }}
          onDeleteOperator={(opId) => runWrite(() => api.deleteOperator(opId)).catch(() => {})}
          onOpenConnect={(fromEntity, opts = {}) => {
            setHistoryState({ data: null, loading: false, error: '' })
            setDriftDrawerOpen(false)
            setDriftDrawerEntityId(null)
            setClarifyDrawerOpen(false)
            setClarifyNotice('')
            setClarifyError('')
            if (routeQuery.drawer === 'drift' || routeQuery.drawer === 'clarify') clearDrawerQuery()
            setConnectState({ fromEntity, contextView: opts.contextView || 'claims_only', defaultPredicate: opts.defaultPredicate || null })
          }}
          onOpenHistory={handleOpenHistory}
        />
      )}

      {!hasActiveLensCanvas && clarifyDrawerOpen && (
        <ClarifyDrawer
          items={clarifyItems}
          totalOpen={clarifyTotalOpen}
          canWrite={canWrite}
          actionBusy={clarifyBusy}
          loading={loading && !clarifyQueue}
          notice={clarifyNotice}
          error={clarifyError}
          onAcceptItem={handleAcceptClarifyItem}
          onBatchAccept={handleBatchAcceptClarify}
          onResolveHoldMerge={handleMergeHoldItem}
          onResolveHoldKeepSeparate={handleKeepSeparateHoldItem}
          onSnoozeItem={handleSnoozeClarifyItem}
          onMuteItem={handleMuteClarifyItem}
          onDismissItem={handleDismissClarifyItem}
          onViewEntity={handleOpenEntity}
          onClose={handleCloseClarify}
        />
      )}

      {!hasActiveLensCanvas && !clarifyDrawerOpen && driftDrawerOpen && (
        <DriftDrawer
          driftItem={activeDriftItem}
          driftItems={driftItems}
          canWrite={canWrite}
          actionBusy={driftBusy}
          notice={driftNotice}
          error={driftError}
          onSelectDriftEntity={(eid) => {
            setDriftDrawerEntityId(eid || null)
            setDriftNotice('')
            setDriftError('')
          }}
          onWriteback={handleWritebackDrift}
          onSnooze={handleSnoozeDrift}
          onDismiss={handleDismissDrift}
          onClose={handleCloseDrift}
        />
      )}

      {!hasActiveLensCanvas && !clarifyDrawerOpen && !driftDrawerOpen && historyOpen && (
        <HistoryDrawer
          history={historyState.data}
          loading={historyState.loading}
          error={historyState.error}
          focusSupersession={routeQuery.drawer === 'supersession'}
          actionBusy={supersessionBusy || unmergeBusy}
          notice={historyNotice}
          onApproveSupersession={handleApproveSupersession}
          onRejectSupersession={handleRejectSupersession}
          onRestoreSupersession={handleRestoreSupersession}
          onUnmerge={handleUnmergeEntity}
          onClose={handleCloseHistory}
        />
      )}

      {undoToast && (
        <div className="sm-undo-toast" role="status" aria-live="polite">
          <span>
            {undoToast.kind === 'drift_dismiss' ? (
              <>
                Sync alert dismissed for <strong>{undoToast.title}</strong> ({undoToast.systemName}).
              </>
            ) : (
              <>
                Update locked in for <strong>{undoToast.title}</strong>.
              </>
            )}
          </span>
          <button
            type="button"
            className="sm-btn primary sm-btn-xs"
            disabled={supersessionBusy || driftBusy}
            onClick={() =>
              undoToast.kind === 'drift_dismiss'
                ? handleRestoreDrift(undoToast.entityId)
                : handleRestoreSupersession(undoToast.entityId)
            }
          >
            Undo
          </button>
          <button
            type="button"
            className="sm-chip-btn sm-btn-xs"
            onClick={dismissUndoToast}
          >
            Dismiss
          </button>
        </div>
      )}
    </section>
  )
}
