// ConnectedAgentsPanel.jsx — Stage 5 (#17585):
// Personal `Profile → Connected Agents` surface available to ALL authenticated
// users (owners, admins, members, and viewers).
//
// Backed by Stage 3 endpoints:
//   GET    /v1/me/agents
//   PATCH  /v1/me/agents/{agent_id}
//   DELETE /v1/me/agents/{agent_id}
//
// Groups connected agents cleanly by Organization (current org first), shows
// honest `Capped by your access` badges (`User ∩ Agent`), supports live
// narrowing immediately, and requires a single confirmation before widening
// inside the user's own access ceiling (no OAuth re-connect needed).
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { PermissionMatrix } from './PermissionMatrix.jsx'
import {
  agentPatchFromMatrix,
  canonicalGraphId,
  classifyScopeDelta,
  computeCeilingConstraints,
  matrixFromConnectedAgent,
  normalizeServerEquivalentAllMode,
  prepareConnectedAgentMatrix,
  summarizeMatrix,
  summarizeScopeDeltaAdded,
  userCeilingForRole,
  validateConnectedAgentMatrix,
} from './permissionMatrixModel.js'
import { formatRelativeTime } from './memorySourcesStatus.js'
import { PROFILE_AGENTS_SECTION_ID } from './dashboardNav.js'

function groupAgentsByOrg(agents = [], currentOrgId = '') {
  const map = new Map()
  for (const agent of Array.isArray(agents) ? agents : []) {
    if (!agent || !agent.agent_id) continue
    const orgId = agent.org_id || 'unknown'
    if (!map.has(orgId)) {
      map.set(orgId, {
        orgId,
        orgName: agent.org_name || orgId,
        agents: [],
      })
    }
    map.get(orgId).agents.push(agent)
  }
  const groups = [...map.values()]
  groups.sort((a, b) => {
    if (a.orgId === currentOrgId && b.orgId !== currentOrgId) return -1
    if (b.orgId === currentOrgId && a.orgId !== currentOrgId) return 1
    return String(a.orgName).localeCompare(String(b.orgName))
  })
  return groups
}

function isUniformNonEmptySelectedScope(graphScope) {
  if (!graphScope || graphScope.mode !== 'selected' || 'spaces' in graphScope) return false
  const entries = Object.entries(graphScope.graphs || {})
    .filter(([, acts]) => Array.isArray(acts) && acts.length > 0)
  if (entries.length === 0) return false
  const first = entries[0][1]
  return entries.every(([, acts]) => acts.length === first.length && acts.every((a, i) => a === first[i]))
}

function grantSignature(agent) {
  return JSON.stringify({
    capabilities: Array.isArray(agent?.capabilities) ? agent.capabilities : [],
    graph_scope: agent?.graph_scope || null,
  })
}

function hydrateSignature(agent, orgGraphs, orgSpaces, includeSpaces) {
  const spaceKeys = {}
  for (const [gid, list] of Object.entries(orgSpaces || {})) {
    spaceKeys[gid] = (Array.isArray(list) ? list : []).map((s) => s?.scope_id).filter(Boolean).sort()
  }
  return JSON.stringify({
    grant: grantSignature(agent),
    includeSpaces: Boolean(includeSpaces),
    graphs: (Array.isArray(orgGraphs) ? orgGraphs : []).map(canonicalGraphId).filter(Boolean).sort(),
    spaces: spaceKeys,
  })
}

function mergeGraphLists(a = [], b = []) {
  const out = []
  const seen = new Set()
  for (const list of [a, b]) {
    for (const g of Array.isArray(list) ? list : []) {
      const gid = canonicalGraphId(g)
      if (!gid || seen.has(gid)) continue
      seen.add(gid)
      out.push(g)
    }
  }
  return out
}

function mergeSpaceMaps(a = {}, b = {}) {
  const out = {}
  const gids = new Set([...Object.keys(a || {}), ...Object.keys(b || {})])
  for (const gid of gids) {
    const list = []
    const seen = new Set()
    for (const src of [a?.[gid], b?.[gid]]) {
      for (const s of Array.isArray(src) ? src : []) {
        const sid = s?.scope_id
        if (!sid || seen.has(sid)) continue
        seen.add(sid)
        list.push(s)
      }
    }
    if (list.length > 0) out[gid] = list
  }
  return out
}

function formatLastUsed(iso) {
  if (!iso) return 'Never used'
  const rel = formatRelativeTime(iso, Date.now())
  return rel ? `Active ${rel}` : `Active ${iso}`
}

function combinedSessionError(s) {
  const parts = []
  if (s.error) parts.push(s.error)
  if (s.agentErrors && s.agentErrors.size > 0) {
    const entries = [...s.agentErrors.entries()].filter(([, msg]) => Boolean(msg))
    if (entries.length === 1) {
      const [, msg] = entries[0]
      if (!parts.includes(msg)) parts.push(msg)
    } else if (entries.length > 1) {
      const labelById = new Map(
        (Array.isArray(s.agents) ? s.agents : [])
          .filter((a) => a && a.agent_id)
          .map((a) => [a.agent_id, a.label || a.agent_id]),
      )
      for (const [agentId, msg] of entries) {
        const label = labelById.get(agentId) || agentId
        const tagged = msg.toLowerCase().includes(String(label).toLowerCase())
          ? msg
          : `${label}: ${msg}`
        parts.push(tagged)
      }
    }
  }
  return parts.join(' · ')
}

export function createConnectedAgentsSession() {
  return {
    disposed: false,
    agents: [],
    hasLoaded: false,
    unsupported: false,
    notice: '',
    error: '',
    agentErrors: new Map(),
    pendingError: false,
    errorToken: 0,
    agentErrorTokens: new Map(),
    busyTokens: new Map(),
    busyIds: new Set(),
    unreconciledIds: new Set(),
    clock: 0,
    agentPermMutEnd: new Map(),
    agentStatusMutStart: new Map(),
    agentStatusMutEnd: new Map(),
    agentLoadStart: new Map(),
    agentStatus: new Map(),
    deletedMutEnd: new Map(),
    activeReload: null,
    activeClearLoading: null,
    activeReconcileEditor: null,
    listeners: new Set(),
    emit() {
      for (const fn of this.listeners) fn()
    },
  }
}

export function useConnectedAgentsSession(enabled = true) {
  const ref = useRef(null)
  if (!ref.current) ref.current = createConnectedAgentsSession()
  const prevEnabledRef = useRef(enabled)
  if (prevEnabledRef.current && !enabled) {
    ref.current.disposed = true
    ref.current = createConnectedAgentsSession()
  }
  prevEnabledRef.current = enabled
  return ref.current
}

export function ConnectedAgentsPanel({
  api,
  currentOrgId = '',
  teams = [],
  graphsByOrg = {},
  currentOrgGraphs = [],
  spacesByOrg = {},
  currentOrgSpaces = [],
  advancedByOrg = {},
  session: sessionProp = null,
}) {
  const fallbackSessionRef = useRef(null)
  if (!fallbackSessionRef.current) fallbackSessionRef.current = createConnectedAgentsSession()
  const session = sessionProp || fallbackSessionRef.current
  const sessionRef = useRef(session)
  sessionRef.current = session
  const apiRef = useRef(api)
  apiRef.current = api
  const hasApi = typeof api === 'function'

  const [agents, setAgents] = useState(() => session.agents)
  const [loading, setLoading] = useState(() => !session.hasLoaded)
  const [unsupported, setUnsupported] = useState(() => session.unsupported)
  const [error, setError] = useState(() => combinedSessionError(session))
  const [notice, setNotice] = useState(() => session.notice)
  const [editingId, setEditingId] = useState(null)
  const [draftMatrix, setDraftMatrix] = useState(null)
  const [confirmWiden, setConfirmWiden] = useState(null)
  const [staleDraftAgentId, setStaleDraftAgentId] = useState(null)
  const [confirmRevokeId, setConfirmRevokeId] = useState(null)
  const [busyIds, setBusyIds] = useState(() => new Set(session.busyIds))
  const [unreconciledIds, setUnreconciledIds] = useState(() => new Set(session.unreconciledIds))
  const [pendingRefresh, setPendingRefresh] = useState(null)
  const editBtnRefs = useRef(new Map())
  const revokeBtnRefs = useRef(new Map())
  const revokeCancelBtnRefs = useRef(new Map())
  const saveBtnRefs = useRef(new Map())
  const reloadLatestBtnRefs = useRef(new Map())
  const editorCancelBtnRefs = useRef(new Map())
  const widenCancelBtnRefs = useRef(new Map())
  const refreshBtnRef = useRef(null)
  const headingRef = useRef(null)
  const pendingConfirmFocusRef = useRef(null)

  const isFocusOwnedByAgentOrLost = (agentId) => {
    if (typeof document === 'undefined') return false
    const active = document.activeElement
    if (!active || active === document.body) return true
    const row = active.closest?.('[data-agent-id]')
    return Boolean(row && row.getAttribute('data-agent-id') === agentId)
  }

  useEffect(() => {
    const intent = pendingConfirmFocusRef.current
    if (!intent) return
    const activeEl = typeof document !== 'undefined' ? document.activeElement : null
    if (
      intent.interimEl
      && activeEl
      && activeEl !== document.body
      && activeEl !== intent.interimEl
    ) {
      pendingConfirmFocusRef.current = null
      return
    }
    const focusIfReady = (el) => {
      if (el && !el.disabled && typeof el.focus === 'function') {
        pendingConfirmFocusRef.current = null
        el.focus()
        return true
      }
      return false
    }
    if (intent.kind === 'revoke-open' && confirmRevokeId === intent.agentId) {
      focusIfReady(revokeCancelBtnRefs.current.get(intent.agentId))
    } else if (intent.kind === 'revoke-cancel' && confirmRevokeId !== intent.agentId) {
      focusIfReady(revokeBtnRefs.current.get(intent.agentId))
    } else if (intent.kind === 'widen-open' && confirmWiden?.agentId === intent.agentId) {
      focusIfReady(widenCancelBtnRefs.current.get(intent.agentId))
    } else if (intent.kind === 'widen-cancel' && confirmWiden?.agentId !== intent.agentId) {
      const targetBtn = staleDraftAgentId === intent.agentId
        ? reloadLatestBtnRefs.current.get(intent.agentId)
        : saveBtnRefs.current.get(intent.agentId)
      if (!focusIfReady(targetBtn)) {
        if (!intent.interimEl) {
          const fallback = editorCancelBtnRefs.current.get(intent.agentId)
            || editBtnRefs.current.get(intent.agentId)
            || null
          if (fallback && !fallback.disabled && typeof fallback.focus === 'function') {
            pendingConfirmFocusRef.current = { ...intent, interimEl: fallback }
            fallback.focus()
          }
        }
      }
    } else if (intent.kind === 'save-done' && editingId !== intent.agentId) {
      if (activeEl && activeEl !== document.body) {
        const activeRowId = activeEl.closest?.('[data-agent-id]')?.getAttribute('data-agent-id')
        if (activeRowId && activeRowId !== intent.agentId) {
          pendingConfirmFocusRef.current = null
          return
        }
      }
      const editBtn = editBtnRefs.current.get(intent.agentId)
      if (editBtn) {
        focusIfReady(editBtn)
      } else if (!agents.some((a) => a.agent_id === intent.agentId)) {
        const firstRemaining = agents[0] ? editBtnRefs.current.get(agents[0].agent_id) : null
        if (!focusIfReady(firstRemaining) && !focusIfReady(refreshBtnRef.current)) {
          focusIfReady(headingRef.current)
        }
      }
    } else if (intent.kind === 'reload-done' && editingId === intent.agentId && staleDraftAgentId !== intent.agentId) {
      if (!focusIfReady(saveBtnRefs.current.get(intent.agentId))) {
        if (!focusIfReady(editorCancelBtnRefs.current.get(intent.agentId))) {
          focusIfReady(editBtnRefs.current.get(intent.agentId))
        }
      }
    } else if (intent.kind === 'revoke-done' && !agents.some((a) => a.agent_id === intent.revokedAgentId)) {
      if (activeEl && activeEl !== document.body) {
        const activeRowId = activeEl.closest?.('[data-agent-id]')?.getAttribute('data-agent-id')
        if (activeRowId && activeRowId !== intent.revokedAgentId) {
          pendingConfirmFocusRef.current = null
          return
        }
      }
      const nextBtn = intent.nextAgentId ? editBtnRefs.current.get(intent.nextAgentId) : null
      if (!focusIfReady(nextBtn) && !focusIfReady(refreshBtnRef.current)) {
        focusIfReady(headingRef.current)
      }
    }
  }, [confirmRevokeId, confirmWiden, staleDraftAgentId, pendingRefresh, busyIds, editingId, agents, loading])
  const pendingRefreshRef = useRef(null)
  const nextTick = useCallback(() => {
    const s = sessionRef.current
    s.clock += 1
    return s.clock
  }, [])
  const claimErrorToken = useCallback((s, token = null) => {
    const next = token != null ? token : nextTick()
    if (next > s.errorToken) s.errorToken = next
    return next
  }, [nextTick])
  const claimAgentErrorToken = useCallback((s, agentId, token = null) => {
    const next = token != null ? token : nextTick()
    if (agentId && next > (s.agentErrorTokens.get(agentId) || 0)) {
      s.agentErrorTokens.set(agentId, next)
    }
    return next
  }, [nextTick])
  const canWriteError = (s, token) => token != null && token >= s.errorToken
  const canWriteAgentError = (s, agentId, token) => (
    token != null
    && token >= Math.max(s.errorToken, agentId ? (s.agentErrorTokens.get(agentId) || 0) : 0)
  )
  const editingIdRef = useRef(null)
  const draftMatrixRef = useRef(null)
  const draftBaselineMatrixRef = useRef(null)
  const draftBaselineGraphsRef = useRef([])
  const draftBaselineSpacesRef = useRef({})
  const draftBaselineIncludeSpacesRef = useRef(false)
  const draftBaselineCeilingRef = useRef(null)
  const draftBaselineOrigModeRef = useRef('all')
  const draftBaselineActiveGraphIdsRef = useRef(null)
  const draftBaseSignatureRef = useRef(null)
  const draftBaseHydrateSigRef = useRef(null)
  const agentSaveContextRef = useRef(null)
  const editSessionRef = useRef(0)
  const mountedRef = useRef(true)

  const syncFromSession = useCallback(() => {
    if (!mountedRef.current) return
    const s = sessionRef.current
    setAgents(s.agents)
    setUnsupported(s.unsupported)
    setError(combinedSessionError(s))
    setNotice(s.notice)
    setBusyIds(new Set(s.busyIds))
    setUnreconciledIds(new Set(s.unreconciledIds))
  }, [])

  useEffect(() => {
    mountedRef.current = true
    const s = session
    s.listeners.add(syncFromSession)
    syncFromSession()
    return () => {
      mountedRef.current = false
      s.listeners.delete(syncFromSession)
    }
  }, [session, syncFromSession])

  const shouldRefreshSkipAgent = useCallback((agentId, rStart, itemStatus = undefined) => {
    if (!agentId) return false
    const s = sessionRef.current
    if ((s.deletedMutEnd.get(agentId) || 0) > rStart) return true
    if ((s.agentPermMutEnd.get(agentId) || 0) > rStart) return true
    const statusEnd = s.agentStatusMutEnd.get(agentId) || 0
    if (statusEnd > rStart) {
      const statusStart = s.agentStatusMutStart.get(agentId) || 0
      if (statusStart > rStart) return true
      if (itemStatus === undefined) return false
      if (itemStatus !== s.agentStatus.get(agentId)) return true
    }
    return false
  }, [])

  const isRefreshPendingForAgent = useCallback((agentId) => {
    const pr = pendingRefreshRef.current
    if (!pr || !agentId) return false
    return !shouldRefreshSkipAgent(agentId, pr.rStart)
  }, [shouldRefreshSkipAgent])

  const beginAgentOp = (agentId) => {
    const s = sessionRef.current
    if (s.busyTokens.has(agentId)) return null
    const token = nextTick()
    s.busyTokens.set(agentId, token)
    s.busyIds = new Set(s.busyTokens.keys())
    s.emit()
    return token
  }

  const endAgentOp = (s, agentId, token) => {
    if (token == null || s.busyTokens.get(agentId) !== token) return
    s.busyTokens.delete(agentId)
    s.busyIds = new Set(s.busyTokens.keys())
    if (!s.disposed) s.emit()
  }

  const markAgentUnreconciled = useCallback((agentId, targetSession = null) => {
    const s = targetSession || sessionRef.current
    if (!agentId || s.unreconciledIds.has(agentId)) return
    const next = new Set(s.unreconciledIds)
    next.add(agentId)
    s.unreconciledIds = next
    if (!s.disposed) s.emit()
  }, [])

  const clearAgentUnreconciled = useCallback((agentId, targetSession = null) => {
    const s = targetSession || sessionRef.current
    if (!agentId || !s.unreconciledIds.has(agentId)) return
    const next = new Set(s.unreconciledIds)
    next.delete(agentId)
    s.unreconciledIds = next
    if (!s.disposed) s.emit()
  }, [])

  const roleByOrg = useMemo(() => {
    const m = new Map()
    for (const t of Array.isArray(teams) ? teams : []) {
      if (t && t.org_id) m.set(t.org_id, t.role || '')
    }
    return m
  }, [teams])

  const tierByOrg = useMemo(() => {
    const m = new Map()
    for (const t of Array.isArray(teams) ? teams : []) {
      if (t && t.org_id) m.set(t.org_id, t.tier || '')
    }
    return m
  }, [teams])

  const resolveOrgGraphs = useCallback((orgId, agent = null) => {
    const rawBase = (graphsByOrg && Array.isArray(graphsByOrg[orgId]))
      ? graphsByOrg[orgId]
      : (orgId === currentOrgId && Array.isArray(currentOrgGraphs) ? currentOrgGraphs : [])
    const hasBaseCatalog = Boolean(
      (graphsByOrg && Array.isArray(graphsByOrg[orgId]))
      || (orgId === currentOrgId && Array.isArray(currentOrgGraphs) && currentOrgGraphs.length > 0),
    )
    const serverAvail = Array.isArray(agent?.available_graphs) ? agent.available_graphs : null
    const serverCollapseIds = Array.isArray(agent?.all_graphs_equivalent_ids)
      ? agent.all_graphs_equivalent_ids
      : null
    const serverAllowedIds = Array.isArray(agent?.allowed_graph_ids)
      ? agent.allowed_graph_ids
      : null
    const serverGraphActions = agent?.allowed_graph_actions && typeof agent.allowed_graph_actions === 'object'
      ? agent.allowed_graph_actions
      : null
    const serverAllowedSpaces = agent?.allowed_spaces && typeof agent.allowed_spaces === 'object'
      ? agent.allowed_spaces
      : null

    const hasAuthoritativeCatalog = Boolean(
      hasBaseCatalog
      || serverAvail !== null
      || serverCollapseIds !== null
      || serverAllowedIds !== null
      || serverGraphActions !== null
      || serverAllowedSpaces !== null,
    )

    const serverAvailIds = serverAvail
      ? new Set(serverAvail.map(canonicalGraphId).filter(Boolean))
      : null
    const serverCollapseSet = serverCollapseIds
      ? new Set(serverCollapseIds.filter((id) => typeof id === 'string' && id))
      : null

    const baseMetaById = new Map()
    const inactiveBaseIds = new Set()
    const out = []
    const seen = new Set()

    for (const g of rawBase) {
      const gid = canonicalGraphId(g)
      if (!gid) continue
      baseMetaById.set(gid, g)
      if (g.status && g.status !== 'active') {
        inactiveBaseIds.add(gid)
        continue
      }
      if (
        !g.restricted
        && gid !== 'default'
        && (
          (serverCollapseSet && !serverCollapseSet.has(gid))
          || (serverAvailIds && agent?.space_enforcement_enabled === false && !serverAvailIds.has(gid))
        )
      ) {
        inactiveBaseIds.add(gid)
        continue
      }
      if (!seen.has(gid)) {
        seen.add(gid)
        out.push(g)
      }
    }

    if (serverAvail) {
      for (const g of serverAvail) {
        const gid = canonicalGraphId(g)
        if (!gid || seen.has(gid)) continue
        seen.add(gid)
        const baseMeta = baseMetaById.get(gid)
        out.push({
          graph_id: gid,
          stable_id: gid,
          name: g.name || baseMeta?.name || gid,
          kind: g.kind || baseMeta?.kind || 'custom',
          status: 'active',
        })
      }
    }

    const authoritativeExtraIds = new Set()
    for (const list of [serverCollapseIds, serverAllowedIds]) {
      if (!Array.isArray(list)) continue
      for (const gid of list) if (typeof gid === 'string' && gid && gid !== 'default') authoritativeExtraIds.add(gid)
    }
    if (serverGraphActions) {
      for (const gid of Object.keys(serverGraphActions)) if (gid && gid !== 'default') authoritativeExtraIds.add(gid)
    }
    if (serverAllowedSpaces) {
      for (const gid of Object.keys(serverAllowedSpaces)) if (gid && gid !== 'default') authoritativeExtraIds.add(gid)
    }
    for (const gid of authoritativeExtraIds) {
      if (seen.has(gid) || inactiveBaseIds.has(gid)) continue
      if (serverAvailIds && !serverAvailIds.has(gid)) continue
      seen.add(gid)
      const baseMeta = baseMetaById.get(gid)
      out.push({
        graph_id: gid,
        stable_id: gid,
        name: baseMeta?.name || gid,
        kind: baseMeta?.kind || 'custom',
        status: 'active',
      })
    }

    if (!hasAuthoritativeCatalog) {
      const scopeGraphs = agent?.graph_scope?.graphs
      if (scopeGraphs && typeof scopeGraphs === 'object') {
        for (const gid of Object.keys(scopeGraphs)) {
          if (!gid || gid === 'default' || seen.has(gid) || inactiveBaseIds.has(gid)) continue
          seen.add(gid)
          out.push({ graph_id: gid, stable_id: gid, name: gid, status: 'active' })
        }
      }
    }

    const activeGraphIds = hasAuthoritativeCatalog
      ? out.map(canonicalGraphId).filter(Boolean)
      : null

    return {
      graphs: out,
      hasFullGraphCatalog: hasBaseCatalog || serverAvail !== null || serverCollapseIds !== null,
      activeGraphIds,
    }
  }, [graphsByOrg, currentOrgId, currentOrgGraphs])

  const spacesForOrg = useCallback((orgId, agent = null, orgGraphs = []) => {
    const map = {}
    if (agent?.space_enforcement_enabled === false) {
      return map
    }
    // Build optional display-name lookup from admin catalog props (if loaded),
    // without ever granting unauthorized Spaces when server `allowed_spaces` is present.
    const catalogById = new Map()
    const fromOrg = spacesByOrg && spacesByOrg[orgId]
    if (fromOrg && !Array.isArray(fromOrg) && typeof fromOrg === 'object') {
      for (const list of Object.values(fromOrg)) {
        if (!Array.isArray(list)) continue
        for (const s of list) if (s?.scope_id) catalogById.set(s.scope_id, s)
      }
    } else {
      const flat = Array.isArray(fromOrg)
        ? fromOrg
        : (orgId === currentOrgId && Array.isArray(currentOrgSpaces) ? currentOrgSpaces : [])
      for (const s of flat) if (s?.scope_id) catalogById.set(s.scope_id, s)
    }

    const allowedSpaces = agent?.allowed_spaces
    if (allowedSpaces && typeof allowedSpaces === 'object') {
      for (const [gid, sMap] of Object.entries(allowedSpaces)) {
        if (!gid || gid === 'default' || !sMap || typeof sMap !== 'object') continue
        const list = []
        for (const [sid, info] of Object.entries(sMap)) {
          if (!sid) continue
          const cat = catalogById.get(sid)
          list.push({
            scope_id: sid,
            name: info?.name || cat?.name || sid,
            preset: cat?.preset || 'team_scoped',
          })
        }
        if (list.length > 0) map[gid] = list
      }
    } else if (fromOrg && !Array.isArray(fromOrg) && typeof fromOrg === 'object') {
      for (const [gid, list] of Object.entries(fromOrg)) {
        if (Array.isArray(list) && list.length > 0) map[gid] = [...list]
      }
    } else {
      const flat = Array.isArray(fromOrg)
        ? fromOrg
        : (orgId === currentOrgId && Array.isArray(currentOrgSpaces) ? currentOrgSpaces : [])
      if (flat.length > 0) {
        for (const g of orgGraphs) {
          const gid = g?.stable_id || g?.graph_id || g?.id
          if (gid && gid !== 'default') map[gid] = flat
        }
      }
    }
    const rawSpaces = agent?.graph_scope?.spaces
    if (rawSpaces && typeof rawSpaces === 'object') {
      for (const [gid, sMap] of Object.entries(rawSpaces)) {
        if (!sMap || typeof sMap !== 'object') continue
        const existing = Array.isArray(map[gid]) ? map[gid] : []
        const seen = new Set(existing.map((s) => s?.scope_id).filter(Boolean))
        const extras = Object.keys(sMap)
          .filter((sid) => sid && !seen.has(sid))
          .map((sid) => ({ scope_id: sid, name: catalogById.get(sid)?.name || sid }))
        if (extras.length > 0) map[gid] = [...existing, ...extras]
      }
    }
    return map
  }, [spacesByOrg, currentOrgId, currentOrgSpaces])

  const ceilingForAgent = useCallback((agent) => {
    const base = userCeilingForRole(roleByOrg.get(agent.org_id))
    const actions = Array.isArray(agent?.allowed_actions)
      ? base.actions.filter((a) => agent.allowed_actions.includes(a))
      : base.actions
    const graphActions = agent?.allowed_graph_actions && typeof agent.allowed_graph_actions === 'object'
      ? agent.allowed_graph_actions
      : null
    let graphIds = Array.isArray(agent?.allowed_graph_ids)
      ? agent.allowed_graph_ids
      : base.graphIds
    if (graphActions) {
      const gaKeys = Object.keys(graphActions)
      graphIds = Array.isArray(graphIds)
        ? graphIds.filter((gid) => Object.prototype.hasOwnProperty.call(graphActions, gid))
        : gaKeys
    }
    const spaces = agent?.allowed_spaces && typeof agent.allowed_spaces === 'object'
      ? agent.allowed_spaces
      : null
    const allowAllGraphs = agent?.allow_all_graphs !== false
    return { ...base, actions, graphIds, graphActions, spaces, allowAllGraphs }
  }, [roleByOrg])

  const isOrgAdvanced = useCallback((orgId) => {
    if (advancedByOrg && typeof advancedByOrg[orgId] === 'boolean') return advancedByOrg[orgId]
    const tier = String(tierByOrg.get(orgId) || '').toLowerCase()
    return tier === 'team' || tier === 'enterprise'
  }, [advancedByOrg, tierByOrg])

  const loadSeqRef = useRef(0)

  const isDraftPristine = useCallback(() => {
    const cur = draftMatrixRef.current
    const base = draftBaselineMatrixRef.current
    if (!cur || !base) return true
    if (cur.mode !== base.mode) return false
    const delta = classifyScopeDelta(
      base,
      cur,
      draftBaselineGraphsRef.current,
      draftBaselineSpacesRef.current,
    )
    return delta.kind === 'unchanged'
  }, [])

  const reconcileOpenEditor = useCallback((fresh) => {
    const activeEditId = editingIdRef.current
    if (!activeEditId) return
    if (!fresh) {
      if (isFocusOwnedByAgentOrLost(activeEditId)) {
        pendingConfirmFocusRef.current = { kind: 'save-done', agentId: activeEditId }
      }
      editSessionRef.current += 1
      editingIdRef.current = null
      draftMatrixRef.current = null
      draftBaselineMatrixRef.current = null
      draftBaselineGraphsRef.current = []
      draftBaselineSpacesRef.current = {}
      draftBaselineIncludeSpacesRef.current = false
      draftBaselineCeilingRef.current = null
      draftBaselineOrigModeRef.current = 'all'
      draftBaselineActiveGraphIdsRef.current = null
      draftBaseSignatureRef.current = null
      draftBaseHydrateSigRef.current = null
      setEditingId(null)
      setDraftMatrix(null)
      setStaleDraftAgentId(null)
      return
    }
    if (fresh.agent_id !== activeEditId) return
    const ctx = typeof agentSaveContextRef.current === 'function'
      ? agentSaveContextRef.current(fresh)
      : null
    const freshGrantSig = grantSignature(fresh)
    const freshHydrateSig = ctx
      ? hydrateSignature(fresh, ctx.orgGraphs, ctx.orgSpaces, ctx.includeSpaces)
      : freshGrantSig
    const grantChanged = Boolean(
      draftBaseSignatureRef.current && freshGrantSig !== draftBaseSignatureRef.current,
    )
    const hydrateChanged = Boolean(
      draftBaseHydrateSigRef.current && freshHydrateSig !== draftBaseHydrateSigRef.current,
    )
    const freshMatrix = ctx
      ? matrixFromConnectedAgent(fresh, ctx.orgGraphs, ctx.orgSpaces, {
        includeSpaces: ctx.includeSpaces,
        activeGraphIds: ctx.activeGraphIds,
      })
      : null
    const mergedGraphs = ctx
      ? mergeGraphLists(draftBaselineGraphsRef.current, ctx.orgGraphs)
      : draftBaselineGraphsRef.current
    const mergedSpaces = ctx
      ? mergeSpaceMaps(draftBaselineSpacesRef.current, ctx.orgSpaces)
      : draftBaselineSpacesRef.current
    let baselineMatrixChanged = false
    let preparedMatrixChanged = false
    if (freshMatrix && draftBaselineMatrixRef.current) {
      if (freshMatrix.mode !== draftBaselineMatrixRef.current.mode) {
        baselineMatrixChanged = true
      } else {
        const baseDelta = classifyScopeDelta(
          draftBaselineMatrixRef.current,
          freshMatrix,
          mergedGraphs,
          mergedSpaces,
        )
        baselineMatrixChanged = baseDelta.kind !== 'unchanged'
      }
      if (ctx) {
        const basePrepared = prepareConnectedAgentMatrix(draftBaselineMatrixRef.current, {
          ceiling: draftBaselineCeilingRef.current,
          graphs: draftBaselineGraphsRef.current,
          spacesByGraph: draftBaselineSpacesRef.current,
          includeSpaces: draftBaselineIncludeSpacesRef.current,
          preserveAllMode: draftBaselineOrigModeRef.current === 'all'
            && draftBaselineMatrixRef.current.mode === 'all'
            && draftBaselineCeilingRef.current?.allowAllGraphs !== false,
          activeGraphIds: draftBaselineActiveGraphIdsRef.current,
        })
        const freshPrepared = prepareConnectedAgentMatrix(freshMatrix, {
          ceiling: ctx.ceiling,
          graphs: ctx.orgGraphs,
          spacesByGraph: ctx.orgSpaces,
          includeSpaces: ctx.includeSpaces,
          preserveAllMode: ctx.origMode === 'all'
            && freshMatrix.mode === 'all'
            && ctx.ceiling?.allowAllGraphs !== false,
          activeGraphIds: ctx.activeGraphIds,
        })
        if (basePrepared?.mode !== freshPrepared?.mode) {
          preparedMatrixChanged = true
        } else {
          const prepDelta = classifyScopeDelta(
            basePrepared,
            freshPrepared,
            mergedGraphs,
            mergedSpaces,
          )
          preparedMatrixChanged = prepDelta.kind !== 'unchanged'
        }
      }
    }
    const includeSpacesChanged = Boolean(
      ctx && Boolean(ctx.includeSpaces) !== Boolean(draftBaselineIncludeSpacesRef.current),
    )
    const allToSelectedCatalogChanged = Boolean(
      hydrateChanged
      && fresh?.graph_scope?.mode === 'all'
      && draftMatrixRef.current?.mode === 'selected',
    )
    if (grantChanged || hydrateChanged || baselineMatrixChanged || preparedMatrixChanged || includeSpacesChanged) {
      setConfirmWiden((cur) => {
        if (cur?.agentId === activeEditId) {
          if (isFocusOwnedByAgentOrLost(activeEditId)) {
            pendingConfirmFocusRef.current = { kind: 'widen-cancel', agentId: activeEditId }
          }
          return null
        }
        return cur
      })
    }
    if (isDraftPristine()) {
      if (
        (grantChanged || hydrateChanged || baselineMatrixChanged || preparedMatrixChanged || includeSpacesChanged)
        && ctx
        && freshMatrix
      ) {
        draftMatrixRef.current = freshMatrix
        draftBaselineMatrixRef.current = freshMatrix
        draftBaselineGraphsRef.current = ctx.orgGraphs
        draftBaselineSpacesRef.current = ctx.orgSpaces
        draftBaselineIncludeSpacesRef.current = ctx.includeSpaces
        draftBaselineCeilingRef.current = ctx.ceiling
        draftBaselineOrigModeRef.current = ctx.origMode
        draftBaselineActiveGraphIdsRef.current = ctx.activeGraphIds
        draftBaseSignatureRef.current = freshGrantSig
        draftBaseHydrateSigRef.current = freshHydrateSig
        setDraftMatrix(freshMatrix)
      }
      setStaleDraftAgentId((cur) => (cur === activeEditId ? null : cur))
    } else if (
      grantChanged
      || baselineMatrixChanged
      || preparedMatrixChanged
      || includeSpacesChanged
      || allToSelectedCatalogChanged
      || (hydrateChanged && ctx?.includeSpaces && !fresh?.graph_scope?.spaces)
    ) {
      setStaleDraftAgentId(activeEditId)
    }
  }, [isDraftPristine])

  const loadAgents = useCallback(async ({ keepError = false, errorToken = null, errorAgentId = null } = {}) => {
    if (typeof apiRef.current !== 'function') return
    const s = sessionRef.current
    const seq = ++loadSeqRef.current
    const rStart = nextTick()
    const fbToken = errorToken != null ? errorToken : (keepError ? rStart : claimErrorToken(s, rStart))
    const pr = { seq, rStart }
    pendingRefreshRef.current = pr
    setPendingRefresh(pr)
    setLoading(true)
    if (!keepError) {
      s.error = ''
      s.agentErrors.clear()
      s.pendingError = false
    } else {
      s.pendingError = false
    }
    s.unsupported = false
    s.emit()
    try {
      const data = await apiRef.current('/v1/me/agents', { useSession: true })
      if (!mountedRef.current || s.disposed || loadSeqRef.current !== seq) return
      const incoming = Array.isArray(data?.agents) ? data.agents : []
      const incomingById = new Map()
      for (const item of incoming) {
        if (!item || !item.agent_id) continue
        const id = item.agent_id
        incomingById.set(id, item)
        if (!shouldRefreshSkipAgent(id, rStart, item.status)) {
          s.agentLoadStart.set(id, Math.max(s.agentLoadStart.get(id) || 0, rStart))
          s.agentStatus.set(id, item.status)
          if (!s.busyIds.has(id)) clearAgentUnreconciled(id, s)
        }
      }
      for (const existingId of [...s.agentStatus.keys()]) {
        if (incomingById.has(existingId)) continue
        if (!shouldRefreshSkipAgent(existingId, rStart, null)) {
          s.agentLoadStart.set(existingId, Math.max(s.agentLoadStart.get(existingId) || 0, rStart))
          s.agentStatus.delete(existingId)
          if (!s.busyIds.has(existingId)) clearAgentUnreconciled(existingId, s)
        }
      }
      for (const unrecId of [...s.unreconciledIds]) {
        if (incomingById.has(unrecId)) continue
        if (!shouldRefreshSkipAgent(unrecId, rStart, null) && !s.busyIds.has(unrecId)) {
          clearAgentUnreconciled(unrecId, s)
        }
      }
      const prevById = new Map(s.agents.map((a) => [a.agent_id, a]))
      const merged = []
      for (const item of incoming) {
        if (!item || !item.agent_id) continue
        const id = item.agent_id
        if ((s.deletedMutEnd.get(id) || 0) > rStart) continue
        if (shouldRefreshSkipAgent(id, rStart, item.status) && prevById.has(id)) {
          merged.push(prevById.get(id))
        } else {
          merged.push(item)
        }
      }
      s.agents = merged
      s.hasLoaded = true
      s.emit()
      setConfirmWiden((cur) => {
        if (!cur) return null
        const fresh = incomingById.get(cur.agentId) || null
        if (!fresh && !shouldRefreshSkipAgent(cur.agentId, rStart, null)) {
          return null
        }
        return cur
      })
      const activeEditId = editingIdRef.current
      if (activeEditId) {
        const fresh = incomingById.get(activeEditId) || null
        if (!shouldRefreshSkipAgent(activeEditId, rStart, fresh ? fresh.status : null)) {
          reconcileOpenEditor(fresh)
        }
      }
    } catch (err) {
      if (!mountedRef.current || s.disposed || loadSeqRef.current !== seq) return
      if (err?.status === 501 || err?.upstreamStatus === 501 || err?.status === 404) {
        s.unsupported = true
        s.agents = []
      } else if (errorAgentId) {
        if (canWriteAgentError(s, errorAgentId, fbToken)) {
          claimAgentErrorToken(s, errorAgentId, fbToken)
          s.agentErrors.set(errorAgentId, err?.message || 'Could not load connected agents — try again.')
        }
      } else if (canWriteError(s, fbToken)) {
        claimErrorToken(s, fbToken)
        s.error = err?.message || 'Could not load connected agents — try again.'
      }
      s.hasLoaded = true
      s.emit()
    } finally {
      if (mountedRef.current && loadSeqRef.current === seq) {
        pendingRefreshRef.current = null
        setPendingRefresh(null)
        setLoading(false)
      }
    }
  }, [claimAgentErrorToken, claimErrorToken, clearAgentUnreconciled, nextTick, reconcileOpenEditor, shouldRefreshSkipAgent])

  useEffect(() => {
    const s = session
    const clearLoadingCb = () => {
      if (mountedRef.current) setLoading(false)
    }
    s.activeReload = loadAgents
    s.activeClearLoading = clearLoadingCb
    s.activeReconcileEditor = reconcileOpenEditor
    return () => {
      if (s.activeReload === loadAgents) s.activeReload = null
      if (s.activeClearLoading === clearLoadingCb) s.activeClearLoading = null
      if (s.activeReconcileEditor === reconcileOpenEditor) s.activeReconcileEditor = null
    }
  }, [session, loadAgents, reconcileOpenEditor])

  useEffect(() => {
    if (!hasApi) return
    loadAgents({ keepError: Boolean(sessionRef.current.pendingError) })
  }, [hasApi, loadAgents])

  const groups = useMemo(
    () => groupAgentsByOrg(agents, currentOrgId),
    [agents, currentOrgId],
  )

  const openEditor = (agent) => {
    const s = sessionRef.current
    if (s.busyIds.has(agent.agent_id)) return
    if (s.unreconciledIds.has(agent.agent_id)) {
      claimAgentErrorToken(s, agent.agent_id)
      s.agentErrors.set(agent.agent_id, 'Could not reconcile latest permissions after refresh. Click Refresh before editing.')
      s.emit()
      return
    }
    const ctx = agentSaveContext(agent)
    const initialMatrix = matrixFromConnectedAgent(agent, ctx.orgGraphs, ctx.orgSpaces, {
      includeSpaces: ctx.includeSpaces,
      activeGraphIds: ctx.activeGraphIds,
    })
    editSessionRef.current += 1
    editingIdRef.current = agent.agent_id
    draftMatrixRef.current = initialMatrix
    draftBaselineMatrixRef.current = initialMatrix
    draftBaselineGraphsRef.current = ctx.orgGraphs
    draftBaselineSpacesRef.current = ctx.orgSpaces
    draftBaselineIncludeSpacesRef.current = ctx.includeSpaces
    draftBaselineCeilingRef.current = ctx.ceiling
    draftBaselineOrigModeRef.current = ctx.origMode
    draftBaselineActiveGraphIdsRef.current = ctx.activeGraphIds
    draftBaseSignatureRef.current = grantSignature(agent)
    draftBaseHydrateSigRef.current = hydrateSignature(agent, ctx.orgGraphs, ctx.orgSpaces, ctx.includeSpaces)
    const reloadingStaleConflict = staleDraftAgentId === agent.agent_id
    if (reloadingStaleConflict && isFocusOwnedByAgentOrLost(agent.agent_id)) {
      pendingConfirmFocusRef.current = { kind: 'reload-done', agentId: agent.agent_id }
    }
    setEditingId(agent.agent_id)
    setDraftMatrix(initialMatrix)
    setConfirmWiden(null)
    setStaleDraftAgentId(null)
    claimAgentErrorToken(s, agent.agent_id)
    s.notice = ''
    s.error = ''
    s.agentErrors.delete(agent.agent_id)
    s.pendingError = false
    s.emit()
  }

  const closeEditor = () => {
    editSessionRef.current += 1
    editingIdRef.current = null
    draftMatrixRef.current = null
    draftBaselineMatrixRef.current = null
    draftBaselineGraphsRef.current = []
    draftBaselineSpacesRef.current = {}
    draftBaselineIncludeSpacesRef.current = false
    draftBaselineCeilingRef.current = null
    draftBaselineOrigModeRef.current = 'all'
    draftBaselineActiveGraphIdsRef.current = null
    draftBaseSignatureRef.current = null
    draftBaseHydrateSigRef.current = null
    setEditingId(null)
    setDraftMatrix(null)
    setConfirmWiden(null)
    setStaleDraftAgentId(null)
  }

  const agentSaveContext = (agent, matrix = null) => {
    const resolved = resolveOrgGraphs(agent.org_id, agent)
    const orgGraphs = resolved.graphs
    const orgSpaces = spacesForOrg(agent.org_id, agent, orgGraphs)
    const ceiling = ceilingForAgent(agent)
    const hasFullGraphCatalog = resolved.hasFullGraphCatalog
    const activeGraphIds = resolved.activeGraphIds
    const hasActiveSpaces = (agent?.space_enforcement_enabled !== false && Boolean(agent?.graph_scope?.spaces))
      || Object.keys(orgSpaces).length > 0
    const includeSpaces = agent?.space_enforcement_enabled === true
      || (agent?.allowed_spaces != null && typeof agent.allowed_spaces === 'object')
      || (agent?.space_enforcement_enabled !== false && isOrgAdvanced(agent.org_id) && hasActiveSpaces)
    const origMode = agent?.graph_scope?.mode || 'all'
    // When an agent already uses `mode: 'all'` and the user stays in `mode: 'all'`
    // (capability-only edit), omit `graph_scope` on PATCH so the server preserves
    // `mode: 'all'` instead of expanding into catalog Spaces the human may not hold.
    const preserveAllMode = origMode === 'all' && matrix?.mode === 'all' && ceiling.allowAllGraphs !== false
    return { orgGraphs, orgSpaces, ceiling, hasFullGraphCatalog, activeGraphIds, includeSpaces, origMode, preserveAllMode }
  }
  agentSaveContextRef.current = agentSaveContext

  const commitScopePatch = async (agent, matrix, { allowAllCollapse = false } = {}) => {
    const s = sessionRef.current
    if (isRefreshPendingForAgent(agent.agent_id)) return
    if (s.unreconciledIds.has(agent.agent_id)) {
      claimAgentErrorToken(s, agent.agent_id)
      s.agentErrors.set(agent.agent_id, 'Could not reconcile latest permissions after refresh. Click Refresh before saving.')
      s.emit()
      return
    }
    const {
      orgGraphs,
      orgSpaces,
      ceiling,
      activeGraphIds,
      includeSpaces,
      preserveAllMode,
    } = agentSaveContext(agent, matrix)
    const valid = validateConnectedAgentMatrix(matrix, {
      ceiling,
      graphs: orgGraphs,
      spacesByGraph: orgSpaces,
      includeSpaces,
      preserveAllMode,
      activeGraphIds,
    })
    if (!valid.ok) {
      claimAgentErrorToken(s, agent.agent_id)
      s.agentErrors.set(agent.agent_id, valid.error)
      s.emit()
      return
    }
    const opToken = beginAgentOp(agent.agent_id)
    if (opToken == null) return
    const sessionAtStart = editSessionRef.current
    const mStart = nextTick()
    const clamped = prepareConnectedAgentMatrix(matrix, {
      ceiling,
      graphs: orgGraphs,
      spacesByGraph: orgSpaces,
      includeSpaces,
      preserveAllMode,
      activeGraphIds,
    })
    const patch = agentPatchFromMatrix(clamped, {
      includeSpaces,
      spacesByGraph: orgSpaces,
    })
    if (preserveAllMode && patch.graph_scope?.mode === 'all') {
      delete patch.graph_scope
    }
    if (!allowAllCollapse && isUniformNonEmptySelectedScope(patch.graph_scope)) {
      patch.allow_all_graphs_collapse = false
    }
    claimAgentErrorToken(s, agent.agent_id, mStart)
    s.error = ''
    s.agentErrors.delete(agent.agent_id)
    s.pendingError = false
    s.notice = ''
    s.emit()
    try {
      const data = await apiRef.current(`/v1/me/agents/${encodeURIComponent(agent.agent_id)}`, {
        method: 'PATCH',
        useSession: true,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      })
      if (s.disposed) return
      const updated = data?.agent
      const mEnd = nextTick()
      const newerRefreshApplied = (s.agentLoadStart.get(agent.agent_id) || 0) > mStart
      const deletedAfterStart = (s.deletedMutEnd.get(agent.agent_id) || 0) > mStart
      s.agentPermMutEnd.set(agent.agent_id, mEnd)
      s.activeClearLoading?.()
      s.agentErrors.delete(agent.agent_id)
      s.notice = `Updated permissions for ${agent.label || agent.agent_id}.`
      const sameSession = mountedRef.current
        && editingIdRef.current === agent.agent_id
        && editSessionRef.current === sessionAtStart
      if (updated && !newerRefreshApplied && !deletedAfterStart) {
        clearAgentUnreconciled(agent.agent_id, s)
        s.agentStatus.set(agent.agent_id, updated.status)
        s.agents = s.agents.map((a) => (a.agent_id === agent.agent_id ? updated : a))
        s.emit()
        if (sameSession) {
          if (isFocusOwnedByAgentOrLost(agent.agent_id)) {
            pendingConfirmFocusRef.current = { kind: 'save-done', agentId: agent.agent_id }
          }
          closeEditor()
        } else {
          s.activeReconcileEditor?.(updated)
        }
      } else {
        if (updated && !deletedAfterStart) {
          // Retain the committed PATCH result as immediate fallback so a failed
          // reconciliation refresh can never revert the UI to pre-Save state.
          s.agentStatus.set(agent.agent_id, updated.status)
          s.agents = s.agents.map((a) => (a.agent_id === agent.agent_id ? updated : a))
        }
        if (sameSession) {
          if (isFocusOwnedByAgentOrLost(agent.agent_id)) {
            pendingConfirmFocusRef.current = { kind: 'save-done', agentId: agent.agent_id }
          }
          closeEditor()
        } else if (updated && !deletedAfterStart) {
          s.activeReconcileEditor?.(updated)
        }
        if (!deletedAfterStart) {
          // Block further edits until authoritative reconciliation succeeds.
          markAgentUnreconciled(agent.agent_id, s)
          endAgentOp(s, agent.agent_id, opToken)
          s.emit()
          if (typeof s.activeReload === 'function') {
            await s.activeReload({ keepError: true })
          }
        } else {
          s.emit()
        }
      }
    } catch (err) {
      if (s.disposed) return
      const msg = err?.message || 'Could not update agent permissions.'
      const errToken = claimAgentErrorToken(s, agent.agent_id)
      if (err?.status === 409 || err?.upstreamStatus === 409) {
        if (mountedRef.current) {
          setConfirmWiden((cur) => {
            if (cur?.agentId === agent.agent_id) {
              if (isFocusOwnedByAgentOrLost(agent.agent_id)) {
                pendingConfirmFocusRef.current = { kind: 'widen-cancel', agentId: agent.agent_id }
              }
              return null
            }
            return cur
          })
        }
        s.agentErrors.set(agent.agent_id, msg)
        s.pendingError = !s.activeReload
        endAgentOp(s, agent.agent_id, opToken)
        if (typeof s.activeReload === 'function') {
          await s.activeReload({ keepError: true, errorToken: errToken, errorAgentId: agent.agent_id })
        }
        if (s.disposed) return
        if (canWriteAgentError(s, agent.agent_id, errToken)) {
          s.agentErrors.set(agent.agent_id, s.agentErrors.get(agent.agent_id) || msg)
          s.pendingError = !s.activeReload
          s.emit()
        }
        return
      }
      s.agentErrors.set(agent.agent_id, msg)
      s.pendingError = !s.activeReload
      s.emit()
    } finally {
      endAgentOp(s, agent.agent_id, opToken)
    }
  }

  const handleSavePermissions = async (agent) => {
    const s = sessionRef.current
    if (!draftMatrix || isRefreshPendingForAgent(agent.agent_id)) return
    if (s.unreconciledIds.has(agent.agent_id)) {
      claimAgentErrorToken(s, agent.agent_id)
      s.agentErrors.set(agent.agent_id, 'Could not reconcile latest permissions after refresh. Click Refresh before saving.')
      s.emit()
      return
    }
    if (staleDraftAgentId === agent.agent_id) {
      claimAgentErrorToken(s, agent.agent_id)
      s.agentErrors.set(agent.agent_id, 'Permissions changed elsewhere since you opened this editor. Reload latest permissions before saving.')
      s.emit()
      return
    }
    const {
      orgGraphs,
      orgSpaces,
      ceiling,
      hasFullGraphCatalog,
      activeGraphIds,
      includeSpaces,
      preserveAllMode,
    } = agentSaveContext(agent, draftMatrix)
    const valid = validateConnectedAgentMatrix(draftMatrix, {
      ceiling,
      graphs: orgGraphs,
      spacesByGraph: orgSpaces,
      includeSpaces,
      preserveAllMode,
      activeGraphIds,
    })
    if (!valid.ok) {
      claimAgentErrorToken(s, agent.agent_id)
      s.agentErrors.set(agent.agent_id, valid.error)
      s.emit()
      return
    }
    const beforeMatrix = matrixFromConnectedAgent(agent, orgGraphs, orgSpaces, {
      includeSpaces,
      activeGraphIds,
    })
    const beforeEffective = prepareConnectedAgentMatrix(beforeMatrix, {
      ceiling,
      graphs: orgGraphs,
      spacesByGraph: orgSpaces,
      includeSpaces,
      preserveAllMode: (agent?.graph_scope?.mode || 'all') === 'all' && beforeMatrix?.mode === 'all',
      activeGraphIds,
    })
    const afterEffective = prepareConnectedAgentMatrix(draftMatrix, {
      ceiling,
      graphs: orgGraphs,
      spacesByGraph: orgSpaces,
      includeSpaces,
      preserveAllMode,
      activeGraphIds,
    })
    const rawDelta = classifyScopeDelta(beforeEffective, afterEffective, orgGraphs, orgSpaces, { userCeiling: ceiling })
    if (rawDelta.kind === 'unchanged') {
      if (isFocusOwnedByAgentOrLost(agent.agent_id)) {
        pendingConfirmFocusRef.current = { kind: 'save-done', agentId: agent.agent_id }
      }
      closeEditor()
      return
    }
    const afterServerEffective = normalizeServerEquivalentAllMode(afterEffective, {
      graphs: orgGraphs,
      includeSpaces,
      ceiling,
      hasFullGraphCatalog,
      serverCollapseGraphIds: agent?.all_graphs_equivalent_ids,
    })
    const delta = classifyScopeDelta(beforeEffective, afterServerEffective, orgGraphs, orgSpaces, { userCeiling: ceiling })
    if (delta.kind === 'unchanged') {
      if (isFocusOwnedByAgentOrLost(agent.agent_id)) {
        pendingConfirmFocusRef.current = { kind: 'save-done', agentId: agent.agent_id }
      }
      closeEditor()
      return
    }
    if (delta.kind === 'widening' && confirmWiden?.agentId !== agent.agent_id) {
      const convertsToAll = beforeEffective?.mode !== 'all'
        && afterEffective?.mode === 'selected'
        && afterServerEffective?.mode === 'all'
      pendingConfirmFocusRef.current = { kind: 'widen-open', agentId: agent.agent_id }
      setConfirmWiden({
        agentId: agent.agent_id,
        addedCount: delta.added.length,
        convertsToAll,
        addedSummary: summarizeScopeDeltaAdded(delta.added, orgGraphs, orgSpaces),
        summary: summarizeMatrix(afterServerEffective, orgGraphs, {
          advanced: isOrgAdvanced(agent.org_id) || includeSpaces,
          spacesByGraph: orgSpaces,
          userCeiling: ceiling,
        }),
      })
      return
    }
    await commitScopePatch(agent, afterEffective, { allowAllCollapse: false })
  }

  const handleTogglePause = async (agent) => {
    const s = sessionRef.current
    if (s.unreconciledIds.has(agent.agent_id)) {
      claimAgentErrorToken(s, agent.agent_id)
      s.agentErrors.set(agent.agent_id, 'Could not reconcile latest permissions after refresh. Click Refresh before changing status.')
      s.emit()
      return
    }
    const opToken = beginAgentOp(agent.agent_id)
    if (opToken == null) return
    const nextStatus = agent.status === 'paused' ? 'active' : 'paused'
    const mStart = nextTick()
    claimAgentErrorToken(s, agent.agent_id, mStart)
    s.error = ''
    s.agentErrors.delete(agent.agent_id)
    s.pendingError = false
    s.notice = ''
    s.emit()
    try {
      const data = await apiRef.current(`/v1/me/agents/${encodeURIComponent(agent.agent_id)}`, {
        method: 'PATCH',
        useSession: true,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status: nextStatus }),
      })
      if (s.disposed) return
      const updated = data?.agent
      const mEnd = nextTick()
      const newerRefreshApplied = (s.agentLoadStart.get(agent.agent_id) || 0) > mStart
      const deletedAfterStart = (s.deletedMutEnd.get(agent.agent_id) || 0) > mStart
      s.agentStatusMutStart.set(agent.agent_id, mStart)
      s.agentStatusMutEnd.set(agent.agent_id, mEnd)
      s.activeClearLoading?.()
      s.agentErrors.delete(agent.agent_id)
      s.notice = nextStatus === 'paused'
        ? `Paused ${agent.label || agent.agent_id}.`
        : `Resumed ${agent.label || agent.agent_id}.`
      if (updated && !newerRefreshApplied && !deletedAfterStart) {
        s.agentStatus.set(agent.agent_id, updated.status)
        s.agents = s.agents.map((a) => (a.agent_id === agent.agent_id ? updated : a))
        s.emit()
        s.activeReconcileEditor?.(updated)
      } else if (updated && newerRefreshApplied && !deletedAfterStart) {
        // A newer Refresh already applied fresher permissions/conflict state for
        // this agent; never overwrite permission fields or clear a detected
        // conflict with an older status-toggle snapshot. If status diverges,
        // retain ONLY the committed status on the row and trigger authoritative
        // reconciliation while blocking contradictory edits/toggles until it succeeds.
        if (
          s.agentStatus.has(agent.agent_id)
          && s.agentStatus.get(agent.agent_id) !== updated.status
        ) {
          s.agentStatus.set(agent.agent_id, updated.status)
          s.agents = s.agents.map((a) => (
            a.agent_id === agent.agent_id ? { ...a, status: updated.status } : a
          ))
          markAgentUnreconciled(agent.agent_id, s)
          endAgentOp(s, agent.agent_id, opToken)
          s.emit()
          if (typeof s.activeReload === 'function') {
            await s.activeReload({ keepError: true })
          }
        } else {
          s.emit()
        }
      } else if (!updated && !deletedAfterStart) {
        markAgentUnreconciled(agent.agent_id, s)
        endAgentOp(s, agent.agent_id, opToken)
        s.emit()
        if (typeof s.activeReload === 'function') {
          await s.activeReload({ keepError: true })
        }
      } else {
        s.emit()
      }
    } catch (err) {
      if (s.disposed) return
      claimAgentErrorToken(s, agent.agent_id)
      s.agentErrors.set(agent.agent_id, err?.message || 'Could not change agent status.')
      s.pendingError = !s.activeReload
      s.emit()
    } finally {
      endAgentOp(s, agent.agent_id, opToken)
    }
  }

  const handleRevoke = async (agent) => {
    const s = sessionRef.current
    const opToken = beginAgentOp(agent.agent_id)
    if (opToken == null) return
    claimAgentErrorToken(s, agent.agent_id, opToken)
    s.error = ''
    s.agentErrors.delete(agent.agent_id)
    s.pendingError = false
    s.notice = ''
    s.emit()
    try {
      await apiRef.current(`/v1/me/agents/${encodeURIComponent(agent.agent_id)}`, {
        method: 'DELETE',
        useSession: true,
      })
      if (s.disposed) return
      const mEnd = nextTick()
      s.deletedMutEnd.set(agent.agent_id, mEnd)
      s.agentPermMutEnd.set(agent.agent_id, mEnd)
      s.agentStatus.delete(agent.agent_id)
      clearAgentUnreconciled(agent.agent_id, s)
      s.activeClearLoading?.()
      s.agentErrors.delete(agent.agent_id)
      const revokedIdx = s.agents.findIndex((a) => a.agent_id === agent.agent_id)
      const remaining = s.agents.filter((a) => a.agent_id !== agent.agent_id)
      const nextAgent = remaining[revokedIdx] || remaining[revokedIdx - 1] || remaining[0] || null
      if (mountedRef.current && isFocusOwnedByAgentOrLost(agent.agent_id)) {
        pendingConfirmFocusRef.current = {
          kind: 'revoke-done',
          revokedAgentId: agent.agent_id,
          nextAgentId: nextAgent?.agent_id || null,
        }
      }
      s.agents = remaining
      s.notice = `Revoked ${agent.label || agent.agent_id}. Its credentials stopped working immediately.`
      s.emit()
      if (mountedRef.current) {
        if (editingIdRef.current === agent.agent_id) closeEditor()
        setConfirmRevokeId((cur) => (cur === agent.agent_id ? null : cur))
      }
    } catch (err) {
      if (s.disposed) return
      claimAgentErrorToken(s, agent.agent_id)
      s.agentErrors.set(agent.agent_id, err?.message || 'Could not revoke connected agent.')
      s.pendingError = !s.activeReload
      s.emit()
    } finally {
      endAgentOp(s, agent.agent_id, opToken)
    }
  }

  return (
    <section
      className="connected-agents-section"
      aria-labelledby={PROFILE_AGENTS_SECTION_ID}
    >
      <div className="row" style={{ marginBottom: 8 }}>
        <div>
          <h2 ref={headingRef} id={PROFILE_AGENTS_SECTION_ID} tabIndex={-1} style={{ marginBottom: 4 }}>
            Connected Agents
          </h2>
          <p className="dim small">
            Interactive agents you authorized across your Organizations. Effective access is always bounded by your current role (User ∩ Agent).
          </p>
        </div>
        <button ref={refreshBtnRef} type="button" className="ghost small" onClick={() => loadAgents()} disabled={loading}>
          Refresh
        </button>
      </div>

      {notice && <p className="live small" role="status" style={{ marginBottom: 10 }}>{notice}</p>}
      {error && (
        <div className="error-state" role="alert" style={{ marginBottom: 10 }}>
          <p className="error">{error}</p>
          <button type="button" className="ghost small" onClick={() => loadAgents()}>Try again</button>
        </div>
      )}

      {loading && agents.length === 0 ? (
        <p className="dim" role="status">Loading connected agents…</p>
      ) : unsupported ? (
        <p className="dim small">
          Connected-agent self-service requires the hosted control plane.
        </p>
      ) : groups.length === 0 ? (
        error ? null : (
          <div className="card">
            <p className="dim small">
              No connected agents yet. Connect Claude, Cursor, Codex, or another MCP client via OAuth or a personal API key and it will appear here grouped by Organization.
            </p>
          </div>
        )
      ) : (
        <div className="ca-org-groups">
          {groups.map((grp) => {
            const role = roleByOrg.get(grp.orgId) || ''
            const advanced = isOrgAdvanced(grp.orgId)
            return (
              <div
                key={grp.orgId}
                className="card ca-org-group"
                data-agent-org-group={grp.orgId}
              >
                <div className="ca-org-head">
                  <div>
                    <strong>{grp.orgName}</strong>
                    {grp.orgId === currentOrgId && <span className="badge">Current</span>}
                    {role && <span className="badge">{role}</span>}
                  </div>
                  <span className="dim small">
                    {grp.agents.length} connected {grp.agents.length === 1 ? 'agent' : 'agents'}
                  </span>
                </div>

                <ul className="ca-agent-list">
                  {grp.agents.map((agent) => {
                    const isEditing = editingId === agent.agent_id
                    const isBusy = busyIds.has(agent.agent_id)
                    const isPaused = agent.status === 'paused'
                    const agentCtx = agentSaveContext(agent)
                    const agentGraphs = agentCtx.orgGraphs
                    const agentSpaces = agentCtx.orgSpaces
                    const agentCeiling = agentCtx.ceiling
                    const storedMatrix = matrixFromConnectedAgent(agent, agentGraphs, agentSpaces, {
                      includeSpaces: agentCtx.includeSpaces,
                      activeGraphIds: agentCtx.activeGraphIds,
                    })
                    const constraints = computeCeilingConstraints(
                      storedMatrix,
                      agentCeiling,
                      agent.capabilities,
                      agentGraphs,
                      agentSpaces,
                    )
                    const isCapped = Boolean(agent.capped_by_user_access || constraints.capped)
                    const summary = summarizeMatrix(storedMatrix, agentGraphs, {
                      advanced,
                      spacesByGraph: agentSpaces,
                      userCeiling: agentCeiling,
                    })

                    return (
                      <li
                        key={agent.agent_id}
                        className={`ca-agent-row${isPaused ? ' ca-agent-paused' : ''}`}
                        data-agent-id={agent.agent_id}
                      >
                        <div className="ca-agent-main">
                          <div className="ca-agent-title-line">
                            <strong>{agent.label || agent.agent_id}</strong>
                            <span className="badge">{agent.kind === 'oauth' ? 'OAuth' : 'API key'}</span>
                            {agent.key_prefix && <code>{agent.key_prefix}</code>}
                            <span className={`ca-status-pill ${isPaused ? 'paused' : 'active'}`}>
                              {isPaused ? 'Paused' : 'Active'}
                            </span>
                            {isCapped && (
                              <span
                                className="badge pm-capped-badge"
                                data-capped-by-access="true"
                                title="Your current role in this Organization limits this agent's effective permissions (User ∩ Agent)."
                              >
                                Capped by your access
                              </span>
                            )}
                          </div>
                          <p className="dim small ca-agent-summary">{summary}</p>
                          <p className="dim small ca-agent-meta">
                            {formatLastUsed(agent.last_used_at)}
                            {agent.expires_at ? ` · Expires ${new Date(agent.expires_at).toLocaleDateString()}` : ''}
                          </p>
                        </div>

                        <div className="ca-agent-actions">
                          <button
                            ref={(el) => {
                              if (el) editBtnRefs.current.set(agent.agent_id, el)
                              else editBtnRefs.current.delete(agent.agent_id)
                            }}
                            type="button"
                            className="ghost small"
                            disabled={isBusy || (!isEditing && unreconciledIds.has(agent.agent_id))}
                            aria-expanded={isEditing}
                            onClick={() => (isEditing ? closeEditor() : openEditor(agent))}
                          >
                            {isEditing ? 'Close' : 'Edit permissions'}
                          </button>
                          <button
                            type="button"
                            className="ghost small"
                            disabled={isBusy || unreconciledIds.has(agent.agent_id)}
                            onClick={() => handleTogglePause(agent)}
                          >
                            {isPaused ? 'Resume' : 'Pause'}
                          </button>
                          {confirmRevokeId === agent.agent_id ? (
                            <span className="ca-inline-confirm">
                              <button
                                type="button"
                                className="small danger"
                                disabled={isBusy}
                                onClick={() => handleRevoke(agent)}
                              >
                                Confirm revoke
                              </button>
                              <button
                                ref={(el) => {
                                  if (el) revokeCancelBtnRefs.current.set(agent.agent_id, el)
                                  else revokeCancelBtnRefs.current.delete(agent.agent_id)
                                }}
                                type="button"
                                className="ghost small"
                                disabled={isBusy}
                                onClick={() => {
                                  pendingConfirmFocusRef.current = { kind: 'revoke-cancel', agentId: agent.agent_id }
                                  setConfirmRevokeId(null)
                                }}
                              >
                                Cancel
                              </button>
                            </span>
                          ) : (
                            <button
                              ref={(el) => {
                                if (el) revokeBtnRefs.current.set(agent.agent_id, el)
                                else revokeBtnRefs.current.delete(agent.agent_id)
                              }}
                              type="button"
                              className="ghost small"
                              disabled={isBusy}
                              onClick={() => {
                                pendingConfirmFocusRef.current = { kind: 'revoke-open', agentId: agent.agent_id }
                                setConfirmRevokeId(agent.agent_id)
                              }}
                            >
                              Revoke
                            </button>
                          )}
                        </div>

                        {unreconciledIds.has(agent.agent_id) && (
                          <p className="error small" role="alert" style={{ marginTop: 6 }}>
                            Could not reconcile latest permissions after refresh. Click Refresh before editing or changing status.
                          </p>
                        )}

                        {isEditing && draftMatrix && (() => {
                          const ctx = agentSaveContext(agent, draftMatrix)
                          const isStaleConflict = staleDraftAgentId === agent.agent_id
                          const isUnreconciled = unreconciledIds.has(agent.agent_id)
                          const isAgentRefreshPending = Boolean(
                            pendingRefresh
                            && !shouldRefreshSkipAgent(agent.agent_id, pendingRefresh.rStart),
                          )
                          const draftValidation = validateConnectedAgentMatrix(draftMatrix, {
                            ceiling: ctx.ceiling,
                            graphs: ctx.orgGraphs,
                            spacesByGraph: ctx.orgSpaces,
                            includeSpaces: ctx.includeSpaces,
                            preserveAllMode: ctx.preserveAllMode,
                            activeGraphIds: ctx.activeGraphIds,
                          })
                          return (
                          <div className="ca-editor" data-agent-editor={agent.agent_id}>
                            <PermissionMatrix
                              value={draftMatrix}
                              onChange={(next) => {
                                draftMatrixRef.current = next
                                setDraftMatrix(next)
                                setConfirmWiden(null)
                                const s = sessionRef.current
                                if (s.agentErrors.delete(agent.agent_id)) {
                                  s.emit()
                                }
                              }}
                              graphs={ctx.orgGraphs}
                              spacesByGraph={ctx.orgSpaces}
                              advanced={advanced || ctx.includeSpaces}
                              allowAllGraphs={ctx.ceiling.allowAllGraphs !== false && (agent.kind !== 'api_key' || agent.graph_scope?.mode === 'all' || agent.allow_all_graphs === true)}
                              disabled={isBusy}
                              userCeiling={agentCeiling}
                              ariaLabel={`Permissions for ${agent.label || agent.agent_id}`}
                              idPrefix={`ca-${agent.agent_id}`}
                            />

                            {isStaleConflict && (
                              <div className="ca-widen-confirm" role="alert" style={{ marginTop: 8 }}>
                                <p className="small">
                                  Permissions changed elsewhere since you opened this editor. Reload latest permissions before saving to avoid overwriting newer access.
                                </p>
                                <div className="ca-editor-actions">
                                  <button
                                    ref={(el) => {
                                      if (el) reloadLatestBtnRefs.current.set(agent.agent_id, el)
                                      else reloadLatestBtnRefs.current.delete(agent.agent_id)
                                    }}
                                    type="button"
                                    className="small"
                                    disabled={isBusy || isUnreconciled}
                                    onClick={() => openEditor(agent)}
                                  >
                                    Reload latest permissions
                                  </button>
                                </div>
                              </div>
                            )}

                            {!draftValidation.ok && (
                              <p className="error small" role="alert" style={{ marginTop: 8 }}>
                                {draftValidation.error}
                              </p>
                            )}

                            {!isStaleConflict && confirmWiden && confirmWiden.agentId === agent.agent_id && draftValidation.ok && (
                              <div className="ca-widen-confirm" role="alert">
                                <p className="small">
                                  <strong>Widen access for {agent.label || agent.agent_id}?</strong>{' '}
                                  {confirmWiden.convertsToAll
                                    ? `Granting identical permissions across every active graph converts this agent to All graphs (${confirmWiden.summary.replace(/\.$/, '')}), which also covers future graphs.`
                                    : `${confirmWiden.addedSummary ? `Adds ${confirmWiden.addedSummary}. ` : ''}This expands permissions within your current access ceiling (${confirmWiden.summary}) immediately — no OAuth re-connect required.`}
                                </p>
                                <div className="ca-editor-actions">
                                  <button
                                    type="button"
                                    className="small"
                                    disabled={isBusy || isAgentRefreshPending || isUnreconciled}
                                    onClick={() => commitScopePatch(agent, draftMatrix, {
                                      allowAllCollapse: Boolean(confirmWiden?.agentId === agent.agent_id && confirmWiden?.convertsToAll),
                                    })}
                                  >
                                    {isBusy ? 'Saving…' : 'Confirm & widen'}
                                  </button>
                                  <button
                                    ref={(el) => {
                                      if (el) widenCancelBtnRefs.current.set(agent.agent_id, el)
                                      else widenCancelBtnRefs.current.delete(agent.agent_id)
                                    }}
                                    type="button"
                                    className="ghost small"
                                    disabled={isBusy}
                                    onClick={() => {
                                      pendingConfirmFocusRef.current = { kind: 'widen-cancel', agentId: agent.agent_id }
                                      setConfirmWiden(null)
                                    }}
                                  >
                                    Cancel
                                  </button>
                                </div>
                              </div>
                            )}

                            {(isStaleConflict || !confirmWiden || confirmWiden.agentId !== agent.agent_id || !draftValidation.ok) && (
                              <div className="ca-editor-actions">
                                <button
                                  ref={(el) => {
                                    if (el) saveBtnRefs.current.set(agent.agent_id, el)
                                    else saveBtnRefs.current.delete(agent.agent_id)
                                  }}
                                  type="button"
                                  className="small"
                                  disabled={isBusy || isAgentRefreshPending || isStaleConflict || isUnreconciled || !draftValidation.ok}
                                  onClick={() => handleSavePermissions(agent)}
                                >
                                  {isBusy ? 'Saving…' : 'Save permissions'}
                                </button>
                                <button
                                  ref={(el) => {
                                    if (el) editorCancelBtnRefs.current.set(agent.agent_id, el)
                                    else editorCancelBtnRefs.current.delete(agent.agent_id)
                                  }}
                                  type="button"
                                  className="ghost small"
                                  disabled={isBusy}
                                  onClick={() => {
                                    pendingConfirmFocusRef.current = { kind: 'save-done', agentId: agent.agent_id }
                                    closeEditor()
                                  }}
                                >
                                  Cancel
                                </button>
                              </div>
                            )}
                          </div>
                          )
                        })()}
                      </li>
                    )
                  })}
                </ul>
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}
