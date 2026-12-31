// AdvancedPermissionsHub.jsx — Stage 5 (#17585):
// Team & Enterprise Advanced Permission Management panels inside
// `Graphs & Access` sub-tabs:
//   - Graphs & Spaces: Rollout + Spaces + Space-level agent guardrails
//   - People & Groups: Groups CRUD + reusable 4-column PermissionMatrix for
//     Member & Group Space grants (/v1/permissions/groups, /space-grants)
//   - Agents & Keys: Org & member-connected agents directory + Admin Kill-Switch
//     (/v1/permissions/agents, /grants, /disable, /revoke) + Public Read Endpoints
//   - Activity: Pending Quarantine queue + Dual-identity Audit Log +
//     "Preview Effective Access" (User ∩ Agent) checker (/v1/permissions/effective)
//
// Retires internal migration plumbing ("untagged items", manual "Backfill
// untagged items", comma-separated item-ID inputs) from primary customer UX.
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { PermissionMatrix } from './PermissionMatrix.jsx'
import {
  canonicalGraphId,
  capsFromPermissionBooleans,
  emptyCaps,
  permissionBooleansFromCaps,
} from './permissionMatrixModel.js'
import { graphLabel, selectorGraphs } from './packs.js'
import { revealablePlaintext } from './sessionKey.js'

const PERM_ROOT = '/v1/permissions/'
const RESTRICTED_PRESET = 'restricted_exec_hr_finance'

const PRESET_LABELS = Object.freeze({
  org_open: 'Org Open',
  team_scoped: 'Team Scoped',
  [RESTRICTED_PRESET]: 'Restricted',
})

const AUDIT_LABELS = Object.freeze({
  policy_shadow_would_deny: 'Would be blocked in Enforce mode',
  policy_denied: 'Blocked by policy',
  agent_disabled: 'Agent disabled (kill-switch)',
  agent_revoked: 'Agent revoked (kill-switch)',
  agent_scope_update: 'Agent permissions updated',
})

function qs(values) {
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(values)) {
    if (v !== undefined && v !== null && v !== '') sp.set(k, String(v))
  }
  const s = sp.toString()
  return s ? `?${s}` : ''
}

function isPublicPublishableSpace(s) {
  return Boolean(s && s.is_public_queryable === true && s.preset !== RESTRICTED_PRESET)
}

function samePermissionBooleans(a, b) {
  if (!a || !b) return false
  return Boolean(a.can_read) === Boolean(b.can_read)
    && Boolean(a.can_write) === Boolean(b.can_write)
    && Boolean(a.can_delete) === Boolean(b.can_delete)
    && Boolean(a.can_share_internal) === Boolean(b.can_share_internal)
    && Boolean(a.can_share_external) === Boolean(b.can_share_external)
    && Boolean(a.allow_raw_sources) === Boolean(b.allow_raw_sources)
}

function hasAnyPermissionBoolean(p) {
  return Boolean(
    p && (
      p.can_read
      || p.can_write
      || p.can_delete
      || p.can_share_internal
      || p.can_share_external
    ),
  )
}

function intersectPermissionBooleans(a, b) {
  const can_read = Boolean(a?.can_read && b?.can_read)
  return {
    can_read,
    can_write: Boolean(a?.can_write && b?.can_write),
    can_delete: Boolean(a?.can_delete && b?.can_delete),
    can_share_internal: Boolean(a?.can_share_internal && b?.can_share_internal),
    can_share_external: Boolean(a?.can_share_external && b?.can_share_external),
    allow_raw_sources: Boolean(can_read && a?.allow_raw_sources && b?.allow_raw_sources),
  }
}

function unionPermissionBooleans(list) {
  let can_read = false
  let can_write = false
  let can_delete = false
  let can_share_internal = false
  let can_share_external = false
  let allow_raw_sources = false
  for (const p of list) {
    if (!p) continue
    if (p.can_read) can_read = true
    if (p.can_write) can_write = true
    if (p.can_delete) can_delete = true
    if (p.can_share_internal) can_share_internal = true
    if (p.can_share_external) can_share_external = true
    if (p.can_read && p.allow_raw_sources) allow_raw_sources = true
  }
  return {
    can_read,
    can_write,
    can_delete,
    can_share_internal,
    can_share_external,
    allow_raw_sources: Boolean(can_read && allow_raw_sources),
  }
}

function isPermanentGrant(row) {
  return Boolean(row && !row.expires_at && row.grant_source !== 'jit')
}

function isGrantCurrentlyActive(row, nowMs = Date.now()) {
  if (!row || row.status !== 'active' || row.revoked_at) return false
  if (row.expires_at != null && row.expires_at !== '') {
    const expMs = Date.parse(row.expires_at)
    if (!Number.isFinite(expMs) || expMs <= nowMs) return false
  }
  return true
}

function matchingGrantsForSpace(grants, graph, gid, scopeId) {
  return grants.filter(
    (r) => r.scope_id === scopeId && (
      r.graph_id === gid
      || r.graph_id === graph.graph_id
      || (graph.kind === 'default' && r.graph_id === 'default')
    ),
  )
}

function unionPermissionCaps(rows) {
  const out = emptyCaps()
  for (const row of rows) {
    const c = capsFromPermissionBooleans(row)
    for (const k of Object.keys(out)) {
      if (c[k]) out[k] = true
    }
  }
  if (!out.read) out.allow_raw_sources = false
  return out
}

const EMPTY_MATRIX_SAVE = Object.freeze({
  saving: false,
  principalKey: '',
  principalLabel: '',
  notice: '',
  error: '',
  completedVersion: 0,
})
const EMPTY_FEEDBACK = Object.freeze({ notice: '', noticeSeq: 0, error: '' })
const BLANK_ENDPOINT_KEY_ERROR =
  'Endpoint created, but no usable one-time API key was returned. Check the endpoint list and revoke/recreate it before using.'
const EMPTY_SET = Object.freeze(new Set())
const EMPTY_OBJ = Object.freeze({})

function isEndpointUnsupported(err) {
  return err?.status === 404
    || err?.status === 501
    || err?.upstreamStatus === 404
    || err?.upstreamStatus === 501
}

function addIdToOrgSetMap(prev, orgKey, id) {
  const cur = prev[orgKey]
  if (cur && cur.has(id)) return prev
  const next = new Set(cur || [])
  next.add(id)
  return { ...prev, [orgKey]: next }
}

function removeIdFromOrgSetMap(prev, orgKey, id) {
  const cur = prev[orgKey]
  if (!cur || !cur.has(id)) return prev
  const next = new Set(cur)
  next.delete(id)
  if (next.size === 0) {
    const { [orgKey]: _removed, ...rest } = prev
    return rest
  }
  return { ...prev, [orgKey]: next }
}

function clearOrgItemFeedback(prev, targetOrg, opKey = null) {
  const cur = prev[targetOrg]
  if (!cur) return prev
  if (!opKey) {
    const { [targetOrg]: _removed, ...rest } = prev
    return rest
  }
  const prevErrors = cur.errors || {}
  if (!cur.notice && !Object.prototype.hasOwnProperty.call(prevErrors, opKey)) return prev
  const nextErrors = { ...prevErrors }
  delete nextErrors[opKey]
  if (Object.keys(nextErrors).length === 0) {
    const { [targetOrg]: _removed, ...rest } = prev
    return rest
  }
  return { ...prev, [targetOrg]: { notice: '', noticeSeq: 0, errors: nextErrors } }
}

function setOrgItemSuccessFeedback(prev, targetOrg, opKey, notice, noticeSeq = 0) {
  const nextErrors = { ...(prev[targetOrg]?.errors || {}) }
  if (opKey) delete nextErrors[opKey]
  return {
    ...prev,
    [targetOrg]: {
      notice: notice || '',
      noticeSeq: notice ? noticeSeq : 0,
      errors: nextErrors,
    },
  }
}

function setOrgItemErrorFeedback(prev, targetOrg, opKey, errorMsg, { clearNotice = false } = {}) {
  return {
    ...prev,
    [targetOrg]: {
      notice: clearNotice ? '' : (prev[targetOrg]?.notice || ''),
      noticeSeq: clearNotice ? 0 : (prev[targetOrg]?.noticeSeq || 0),
      errors: {
        ...(prev[targetOrg]?.errors || {}),
        [opKey]: errorMsg,
      },
    },
  }
}

function flattenOrgItemFeedback(raw) {
  if (!raw) return EMPTY_FEEDBACK
  return {
    notice: raw.notice || '',
    noticeSeq: raw.noticeSeq || 0,
    error: Object.values(raw.errors || {}).filter(Boolean).join(' '),
  }
}

function reconcileConfigAfterMutation(prev, targetOrg, path, method, body, res = null) {
  if (!prev || (prev.org_id && targetOrg && prev.org_id !== targetOrg)) return prev
  if (method === 'DELETE' && path.startsWith('spaces/')) {
    const rawId = path.slice('spaces/'.length).split('?')[0]
    let deletedScopeId = rawId
    try { deletedScopeId = decodeURIComponent(rawId) } catch { /* keep raw */ }
    const nextSpaces = Array.isArray(prev.spaces)
      ? prev.spaces.filter((s) => s.scope_id !== deletedScopeId)
      : prev.spaces
    const nextDefault = prev.default_space_id === deletedScopeId ? null : prev.default_space_id
    const nextEndpoints = Array.isArray(prev.public_endpoints)
      ? prev.public_endpoints.reduce((acc, ep) => {
        const orig = Array.isArray(ep.allowed_scope_ids) ? ep.allowed_scope_ids : []
        const rem = orig.filter((id) => id !== deletedScopeId)
        if (orig.length > 0 && rem.length === 0 && !ep.revoked_at) return acc
        acc.push(rem.length === orig.length ? ep : { ...ep, allowed_scope_ids: rem })
        return acc
      }, [])
      : prev.public_endpoints
    return { ...prev, spaces: nextSpaces, default_space_id: nextDefault, public_endpoints: nextEndpoints }
  }
  if (method === 'POST' && path === 'public-endpoints' && res && res.key_id && revealablePlaintext(res.api_key)) {
    const curEndpoints = Array.isArray(prev.public_endpoints) ? prev.public_endpoints : []
    if (curEndpoints.some((ep) => ep.key_id === res.key_id)) return prev
    const createdEp = {
      key_id: res.key_id,
      public_slug: res.public_slug || body?.public_slug || '',
      label: res.label || body?.label || '',
      graph_id: res.graph_id || body?.graph_id || 'default',
      allowed_scope_ids: Array.isArray(res.allowed_scope_ids)
        ? res.allowed_scope_ids
        : (Array.isArray(body?.allowed_scope_ids) ? body.allowed_scope_ids : []),
      query_url: res.query_url || '',
      revoked_at: null,
    }
    return { ...prev, public_endpoints: [...curEndpoints, createdEp] }
  }
  if (method === 'DELETE' && path.startsWith('public-endpoints/')) {
    const rawId = path.slice('public-endpoints/'.length).split('?')[0]
    let deletedKeyId = rawId
    try { deletedKeyId = decodeURIComponent(rawId) } catch { /* keep raw */ }
    const nextEndpoints = Array.isArray(prev.public_endpoints)
      ? prev.public_endpoints.filter((ep) => ep.key_id !== deletedKeyId)
      : prev.public_endpoints
    return { ...prev, public_endpoints: nextEndpoints }
  }
  if (method === 'PUT' && path === 'config' && body && typeof body === 'object') {
    return {
      ...prev,
      ...(body.enabled !== undefined ? { enabled: Boolean(body.enabled) } : {}),
      ...(body.mode !== undefined ? { mode: body.mode } : {}),
      ...(body.default_space_id !== undefined ? { default_space_id: body.default_space_id } : {}),
    }
  }
  if (method === 'POST' && /^quarantine\/[^/?]+\/decision(?:\?|$)/.test(path)) {
    const curCount = Number(prev.pending_quarantine_count)
    if (!Number.isFinite(curCount) || curCount <= 0) return prev
    return { ...prev, pending_quarantine_count: curCount - 1 }
  }
  return prev
}

async function executeSpaceMatrixSave({
  request,
  targetOrg,
  savePrincipal,
  saveDraft,
  saveGraphs,
  saveSpaces,
  saveSpaceGrants,
  snapshotGrants,
  shouldContinue,
}) {
  const saveNowMs = Date.now()
  if (snapshotGrants.some((g) => !isGrantCurrentlyActive(g, saveNowMs))) {
    return {
      ok: false,
      attemptedWrites: 0,
      shouldReload: true,
      notice: '',
      error: 'A temporary Space grant expired while you were editing. Permissions were reloaded — review and save again.',
    }
  }
  let attemptedWrites = 0
  let expiredDuringSave = false
  try {
    const assertGrantsStillLive = (nowMs) => {
      if (snapshotGrants.some((row) => !isGrantCurrentlyActive(row, nowMs))) {
        expiredDuringSave = true
        throw new Error(
          attemptedWrites > 0
            ? 'A temporary Space grant expired during save after earlier changes were applied. Permissions were reloaded — review and save again.'
            : 'A temporary Space grant expired while you were editing. Permissions were reloaded — review and save again.',
        )
      }
    }
    const assertCanContinue = () => {
      if (!shouldContinue()) {
        if (attemptedWrites > 0) {
          throw new Error(
            'Saving Space permissions was interrupted after earlier changes were applied. Permissions were reloaded — review and save again.',
          )
        }
        return false
      }
      return true
    }
    for (const g of saveGraphs) {
      const gid = canonicalGraphId(g)
      if (!gid) continue
      for (const sp of saveSpaces) {
        if (!assertCanContinue()) {
          return { ok: false, aborted: true, attemptedWrites: 0, shouldReload: false, notice: '', error: '' }
        }
        const stepNowMs = Date.now()
        assertGrantsStillLive(stepNowMs)
        const existing = saveSpaceGrants.filter(
          (row) => isGrantCurrentlyActive(row, stepNowMs)
            && row.principal_id === savePrincipal.principalId
            && (row.principal_type || 'user') === savePrincipal.principalType,
        )
        const desired = saveDraft.spaces?.[gid]?.[sp.scope_id] || emptyCaps()
        const anyOn = desired.read || desired.write || desired.delete
          || desired.share_internal || desired.share_external
        const priors = matchingGrantsForSpace(existing, g, gid, sp.scope_id)
        const capsPayload = permissionBooleansFromCaps(desired)
        const priorUnionPayload = permissionBooleansFromCaps(unionPermissionCaps(priors))
        // Skip untouched Spaces (including existing all-false grants) so saving
        // one Space never overwrites or deletes a concurrent admin's edit.
        if (samePermissionBooleans(capsPayload, priorUnionPayload)) continue

        if (anyOn && priors.length > 0) {
          // Two-pass plan across ALL matching active grants (e.g. preset + jit)
          // so the server-side union matches `capsPayload` exactly with at most
          // one PATCH or DELETE per grant row, adding ONLY missing permission
          // bits to an appropriate permanent grant without promoting temporary
          // JIT permissions into permanent ones.
          const planned = priors.map((prior) => {
            const before = permissionBooleansFromCaps(capsFromPermissionBooleans(prior))
            const clamped = intersectPermissionBooleans(before, capsPayload)
            return {
              prior,
              before,
              next: hasAnyPermissionBoolean(clamped) ? clamped : null,
            }
          })
          const surviving = planned.filter((p) => p.next !== null)
          if (surviving.length === 0) {
            const anchor = planned.find((p) => isPermanentGrant(p.prior)) || planned[0]
            anchor.next = { ...capsPayload }
          } else {
            const survivingUnion = unionPermissionBooleans(surviving.map((p) => p.next))
            const missingKeys = Object.keys(capsPayload).filter(
              (k) => Boolean(capsPayload[k]) && !Boolean(survivingUnion[k]),
            )
            if (missingKeys.length > 0) {
              const nonRawMissing = missingKeys.filter((k) => k !== 'allow_raw_sources')
              const needsRaw = missingKeys.includes('allow_raw_sources')
              if (nonRawMissing.length > 0) {
                const anchor = surviving.find((p) => isPermanentGrant(p.prior)) || surviving[0]
                const merged = { ...anchor.next }
                for (const k of nonRawMissing) merged[k] = true
                merged.allow_raw_sources = Boolean(merged.can_read && merged.allow_raw_sources)
                anchor.next = merged
              }
              if (needsRaw) {
                // Attach allow_raw_sources to a surviving row that already carries
                // can_read (preferring permanent grants) so adding Raw sources never
                // promotes a temporary can_read grant into a permanent one.
                const rawAnchor = surviving.find((p) => p.next.can_read && isPermanentGrant(p.prior))
                  || surviving.find((p) => p.next.can_read)
                  || surviving.find((p) => isPermanentGrant(p.prior))
                  || surviving[0]
                rawAnchor.next = {
                  ...rawAnchor.next,
                  can_read: true,
                  allow_raw_sources: true,
                }
              }
            }
          }
          for (const step of planned) {
            if (!assertCanContinue()) {
              return { ok: false, aborted: true, attemptedWrites: 0, shouldReload: false, notice: '', error: '' }
            }
            assertGrantsStillLive(Date.now())
            if (step.next === null) {
              attemptedWrites += 1
              await request(
                PERM_ROOT + `space-grants/${encodeURIComponent(step.prior.grant_id)}` + qs({ org_id: targetOrg }),
                { method: 'DELETE' },
              )
            } else if (!samePermissionBooleans(step.next, step.before)) {
              attemptedWrites += 1
              await request(
                PERM_ROOT + `space-grants/${encodeURIComponent(step.prior.grant_id)}`,
                {
                  method: 'PATCH',
                  body: JSON.stringify({ org_id: targetOrg, ...step.next }),
                },
              )
            }
          }
        } else if (anyOn && priors.length === 0) {
          attemptedWrites += 1
          await request(PERM_ROOT + 'space-grants', {
            method: 'POST',
            body: JSON.stringify({
              org_id: targetOrg,
              principal_id: savePrincipal.principalId,
              principal_type: savePrincipal.principalType,
              scope_id: sp.scope_id,
              graph_id: gid,
              ...capsPayload,
            }),
          })
        } else if (!anyOn && priors.length > 0) {
          for (const prior of priors) {
            if (!assertCanContinue()) {
              return { ok: false, aborted: true, attemptedWrites: 0, shouldReload: false, notice: '', error: '' }
            }
            assertGrantsStillLive(Date.now())
            attemptedWrites += 1
            await request(
              PERM_ROOT + `space-grants/${encodeURIComponent(prior.grant_id)}` + qs({ org_id: targetOrg }),
              { method: 'DELETE' },
            )
          }
        }
      }
    }
    return {
      ok: true,
      attemptedWrites,
      shouldReload: true,
      notice: attemptedWrites > 0
        ? `Saved Space permissions for ${savePrincipal.label}.`
        : 'No Space permission changes to save.',
      error: '',
    }
  } catch (ex) {
    return {
      ok: false,
      attemptedWrites,
      shouldReload: attemptedWrites > 0 || expiredDuringSave,
      notice: '',
      error: ex?.message || 'Could not save Space permissions.',
    }
  }
}

/**
 * Shared hook loading the Team/Enterprise permissions snapshot for `Graphs & Access`.
 */
export function usePermissionsData({ permRequest, orgId, graphId, enabled }) {
  const [config, setConfig] = useState(null)
  const [loading, setLoading] = useState(false)
  const [loadedScopeKey, setLoadedScopeKey] = useState('')
  const currentScopeKey = (enabled && orgId && typeof permRequest === 'function')
    ? `${orgId}:${graphId || ''}`
    : ''
  const [pendingMutCountByOrg, setPendingMutCountByOrg] = useState(() => ({}))
  const [pendingSpaceMutCountByOrg, setPendingSpaceMutCountByOrg] = useState(() => ({}))
  const [spaceMutErrorByOrg, setSpaceMutErrorByOrg] = useState(() => ({}))
  const [matrixSaveByOrg, setMatrixSaveByOrg] = useState(() => ({}))
  const [groupMutCountByOrg, setGroupMutCountByOrg] = useState(() => ({}))
  const [deletedGroupIdsByOrg, setDeletedGroupIdsByOrg] = useState(() => ({}))
  const [groupsVersionByOrg, setGroupsVersionByOrg] = useState(() => ({}))
  const [groupFeedbackByOrg, setGroupFeedbackByOrg] = useState(() => ({}))
  const [pendingOrgAgentsByOrg, setPendingOrgAgentsByOrg] = useState(() => ({}))
  const [orgAgentStatusByOrg, setOrgAgentStatusByOrg] = useState(() => ({}))
  const [orgAgentsVersionByOrg, setOrgAgentsVersionByOrg] = useState(() => ({}))
  const [orgAgentFeedbackByOrg, setOrgAgentFeedbackByOrg] = useState(() => ({}))
  const [pendingRevokeEndpointsByOrg, setPendingRevokeEndpointsByOrg] = useState(() => ({}))
  const [creatingEndpointByOrg, setCreatingEndpointByOrg] = useState(() => ({}))
  const [endpointFeedbackByOrg, setEndpointFeedbackByOrg] = useState(() => ({}))
  const [pendingQuarantineByOrg, setPendingQuarantineByOrg] = useState(() => ({}))
  const [resolvedQuarantineByOrg, setResolvedQuarantineByOrg] = useState(() => ({}))
  const [quarantineVersionByOrg, setQuarantineVersionByOrg] = useState(() => ({}))
  const [quarantineFeedbackByOrg, setQuarantineFeedbackByOrg] = useState(() => ({}))
  const [quarantineCountByOrg, setQuarantineCountByOrg] = useState(() => ({}))
  const [serverEndpointsByOrg, setServerEndpointsByOrg] = useState(() => ({}))
  const [deletedSpacesByOrg, setDeletedSpacesByOrg] = useState(() => ({}))
  const [unsupported, setUnsupported] = useState(false)
  const [error, setError] = useState('')
  const [version, setVersion] = useState(0)
  const reqRef = useRef(permRequest)
  reqRef.current = permRequest
  const activeOrgRef = useRef(orgId)
  activeOrgRef.current = orgId
  const enabledRef = useRef(enabled)
  enabledRef.current = enabled
  const mountedRef = useRef(true)
  const inFlightOpsRef = useRef(new Set())
  const matrixSaveRunningRef = useRef(new Set())
  const pendingQuarantineRef = useRef(new Set())
  const resolvedQuarantineRef = useRef(new Set())
  const pendingOrgAgentsRef = useRef(new Set())
  const pendingEndpointCreateRef = useRef(new Set())
  const orgAgentClockRef = useRef(0)
  const feedbackNoticeSeqRef = useRef(0)
  const nextOrgAgentTick = useCallback(() => {
    orgAgentClockRef.current += 1
    return orgAgentClockRef.current
  }, [])
  const quarantineSyncClockRef = useRef(0)
  const quarantineSyncByOrgRef = useRef({})
  const pendingQuarantineStartClockRef = useRef(new Map())
  const alreadyAbsentPendingRef = useRef(new Set())
  const configSnapshotClockByOrgRef = useRef({})
  const ambiguousQuarantineReconcileByOrgRef = useRef({})
  const revokedEndpointsByOrgRef = useRef({})
  const createdEndpointsByOrgRef = useRef({})
  const deletedSpacesByOrgRef = useRef({})
  const configRef = useRef(config)
  configRef.current = config

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  const reload = useCallback(() => {
    if (!mountedRef.current) return
    if (enabledRef.current && activeOrgRef.current && typeof reqRef.current === 'function') {
      setLoading(true)
    }
    setVersion((v) => v + 1)
  }, [])

  useEffect(() => {
    if (!enabled || !orgId || typeof reqRef.current !== 'function') {
      setConfig(null)
      setLoadedScopeKey('')
      setLoading(false)
      return undefined
    }
    const scopeKeyAtLoad = `${orgId}:${graphId || ''}`
    const ctrl = new AbortController()
    const loadStartClock = ++quarantineSyncClockRef.current
    setLoading(true)
    setError('')
    setUnsupported(false)
    reqRef.current(
      PERM_ROOT + 'config' + qs({ org_id: orgId, graph_id: graphId || undefined }),
      { signal: ctrl.signal },
    )
      .then((data) => {
        if (!ctrl.signal.aborted && mountedRef.current) {
          if (data?.org_id && data.org_id !== orgId) {
            setError('Permissions loaded for another organization. Reload to continue.')
            setConfig(null)
          } else {
            const synced = quarantineSyncByOrgRef.current[orgId]
            const rawCount = Number(data?.pending_quarantine_count)
            const serverCount = Number.isFinite(rawCount) && rawCount >= 0 ? rawCount : 0
            const nextCount = (synced && synced.clock > loadStartClock)
              ? synced.count
              : serverCount
            if (!synced || synced.clock <= loadStartClock) {
              const prefix = `${orgId}:`
              let hasPendingBeforeLoad = false
              for (const [pendingKey, startedAt] of pendingQuarantineStartClockRef.current.entries()) {
                if (!pendingKey.startsWith(prefix)) continue
                if (startedAt < loadStartClock) {
                  hasPendingBeforeLoad = true
                  break
                }
              }
              if (hasPendingBeforeLoad) {
                configSnapshotClockByOrgRef.current[orgId] = Math.max(
                  configSnapshotClockByOrgRef.current[orgId] || 0,
                  loadStartClock,
                )
              } else {
                delete ambiguousQuarantineReconcileByOrgRef.current[orgId]
              }
              const preserveIds = (
                !hasPendingBeforeLoad
                && synced?.itemIds instanceof Set
                && synced.itemIds.size === nextCount
              )
                ? synced.itemIds
                : null
              quarantineSyncByOrgRef.current[orgId] = {
                count: nextCount,
                clock: loadStartClock,
                itemIds: preserveIds,
              }
            }
            setQuarantineCountByOrg((prev) => (prev[orgId] === nextCount ? prev : { ...prev, [orgId]: nextCount }))
            const deletedSpaces = deletedSpacesByOrgRef.current[orgId]
            const rawServerSpaces = Array.isArray(data?.spaces) ? data.spaces : []
            const reconciledServerSpaces = deletedSpaces && deletedSpaces.size > 0
              ? rawServerSpaces.filter((s) => !s?.scope_id || !deletedSpaces.has(s.scope_id))
              : rawServerSpaces
            const rawServerEps = Array.isArray(data?.public_endpoints) ? data.public_endpoints : []
            for (const ep of rawServerEps) {
              if (ep?.revoked_at && ep?.key_id) {
                if (!revokedEndpointsByOrgRef.current[orgId]) {
                  revokedEndpointsByOrgRef.current[orgId] = new Set()
                }
                revokedEndpointsByOrgRef.current[orgId].add(ep.key_id)
                createdEndpointsByOrgRef.current[orgId]?.delete(ep.key_id)
              }
            }
            const confirmedRevoked = revokedEndpointsByOrgRef.current[orgId]
            const reconciledServerEps = []
            const revokedServerEps = []
            for (const ep of rawServerEps) {
              if (!ep) continue
              if (ep.revoked_at || (ep.key_id && confirmedRevoked?.has(ep.key_id))) {
                revokedServerEps.push(ep)
                if (ep.key_id) createdEndpointsByOrgRef.current[orgId]?.delete(ep.key_id)
                continue
              }
              if (deletedSpaces && deletedSpaces.size > 0) {
                const orig = Array.isArray(ep.allowed_scope_ids) ? ep.allowed_scope_ids : []
                const rem = orig.filter((id) => !deletedSpaces.has(id))
                if (orig.length > 0 && rem.length === 0) {
                  if (ep.key_id) {
                    if (!revokedEndpointsByOrgRef.current[orgId]) {
                      revokedEndpointsByOrgRef.current[orgId] = new Set()
                    }
                    revokedEndpointsByOrgRef.current[orgId].add(ep.key_id)
                    createdEndpointsByOrgRef.current[orgId]?.delete(ep.key_id)
                  }
                  revokedServerEps.push(ep)
                  continue
                }
                const nextEp = rem.length === orig.length ? ep : { ...ep, allowed_scope_ids: rem }
                reconciledServerEps.push(nextEp)
                if (nextEp.key_id && createdEndpointsByOrgRef.current[orgId]?.has(nextEp.key_id)) {
                  createdEndpointsByOrgRef.current[orgId].set(nextEp.key_id, nextEp)
                }
              } else {
                reconciledServerEps.push(ep)
                if (ep.key_id && createdEndpointsByOrgRef.current[orgId]?.has(ep.key_id)) {
                  createdEndpointsByOrgRef.current[orgId].set(ep.key_id, ep)
                }
              }
            }
            let mergedCreatedEndpoints = false
            const createdMap = createdEndpointsByOrgRef.current[orgId]
            if (createdMap && createdMap.size > 0) {
              const presentKeyIds = new Set(reconciledServerEps.map((ep) => ep.key_id).filter(Boolean))
              for (const [keyId, cachedEp] of Array.from(createdMap.entries())) {
                if (revokedEndpointsByOrgRef.current[orgId]?.has(keyId)) {
                  createdMap.delete(keyId)
                  continue
                }
                if (presentKeyIds.has(keyId)) continue
                const orig = Array.isArray(cachedEp.allowed_scope_ids) ? cachedEp.allowed_scope_ids : []
                const rem = deletedSpaces && deletedSpaces.size > 0
                  ? orig.filter((id) => !deletedSpaces.has(id))
                  : orig
                if (orig.length > 0 && rem.length === 0) {
                  createdMap.delete(keyId)
                  if (!revokedEndpointsByOrgRef.current[orgId]) {
                    revokedEndpointsByOrgRef.current[orgId] = new Set()
                  }
                  revokedEndpointsByOrgRef.current[orgId].add(keyId)
                  revokedServerEps.push(cachedEp)
                  continue
                }
                const survivingEp = rem.length === orig.length ? cachedEp : { ...cachedEp, allowed_scope_ids: rem }
                createdMap.set(keyId, survivingEp)
                reconciledServerEps.push(survivingEp)
                mergedCreatedEndpoints = true
              }
            }
            const latestConfirmedRevoked = revokedEndpointsByOrgRef.current[orgId]
            const activeServerEps = reconciledServerEps.filter((ep) => !ep.revoked_at)
            setServerEndpointsByOrg((prev) => ({
              ...prev,
              [orgId]: {
                keyIds: new Set(activeServerEps.map((ep) => ep.key_id).filter(Boolean)),
                slugs: new Set(activeServerEps.map((ep) => ep.public_slug).filter(Boolean)),
                revokedKeyIds: new Set([
                  ...revokedServerEps.map((ep) => ep.key_id).filter(Boolean),
                  ...(latestConfirmedRevoked ? Array.from(latestConfirmedRevoked) : []),
                ]),
                revokedSlugs: new Set(revokedServerEps.map((ep) => ep.public_slug).filter(Boolean)),
                seq: (prev[orgId]?.seq || 0) + 1,
              },
            }))
            let nextData = (data && synced && synced.clock > loadStartClock)
              ? { ...data, pending_quarantine_count: synced.count }
              : data
            if (nextData) {
              const spacesChanged = Array.isArray(nextData.spaces) && deletedSpaces && deletedSpaces.size > 0
              const defaultDeleted = Boolean(nextData.default_space_id && deletedSpaces?.has(nextData.default_space_id))
              const endpointsChanged = Array.isArray(nextData.public_endpoints) && (
                (latestConfirmedRevoked && latestConfirmedRevoked.size > 0)
                || (deletedSpaces && deletedSpaces.size > 0)
                || mergedCreatedEndpoints
              )
              if (spacesChanged || defaultDeleted || endpointsChanged) {
                nextData = {
                  ...nextData,
                  ...(spacesChanged ? { spaces: reconciledServerSpaces } : {}),
                  ...(defaultDeleted ? { default_space_id: null } : {}),
                  ...(endpointsChanged ? { public_endpoints: reconciledServerEps } : {}),
                }
              }
            }
            setConfig(nextData)
          }
          setLoadedScopeKey(scopeKeyAtLoad)
          setLoading(false)
        }
      })
      .catch((err) => {
        if (!ctrl.signal.aborted && mountedRef.current) {
          if (isEndpointUnsupported(err)) {
            setUnsupported(true)
            setConfig(null)
            delete quarantineSyncByOrgRef.current[orgId]
            delete ambiguousQuarantineReconcileByOrgRef.current[orgId]
            setQuarantineCountByOrg((prev) => {
              if (!Object.prototype.hasOwnProperty.call(prev, orgId)) return prev
              const { [orgId]: _removed, ...rest } = prev
              return rest
            })
          } else {
            setError(err?.message || 'Could not load permissions configuration.')
            if (ambiguousQuarantineReconcileByOrgRef.current[orgId] && typeof reqRef.current === 'function') {
              const fallbackClock = ++quarantineSyncClockRef.current
              reqRef.current(
                PERM_ROOT + 'quarantine' + qs({ org_id: orgId, status: 'pending' }),
                { signal: ctrl.signal },
              )
                .then((qData) => {
                  if (ctrl.signal.aborted || !mountedRef.current || activeOrgRef.current !== orgId) return
                  const synced = quarantineSyncByOrgRef.current[orgId]
                  if (synced && synced.clock > fallbackClock) return
                  delete ambiguousQuarantineReconcileByOrgRef.current[orgId]
                  const rawItems = Array.isArray(qData?.items) ? qData.items : []
                  const pendingItems = rawItems.filter((item) => {
                    const itemKey = String(item.quarantine_id ?? item.id)
                    return !resolvedQuarantineRef.current.has(`${orgId}:${itemKey}`)
                  })
                  const pendingIds = new Set(pendingItems.map((item) => String(item.quarantine_id ?? item.id)))
                  const nextCount = pendingItems.length
                  const prefix = `${orgId}:`
                  for (const pendingKey of pendingQuarantineRef.current) {
                    if (!pendingKey.startsWith(prefix)) continue
                    const qId = pendingKey.slice(prefix.length)
                    if (!pendingIds.has(qId)) {
                      alreadyAbsentPendingRef.current.add(pendingKey)
                    }
                  }
                  delete configSnapshotClockByOrgRef.current[orgId]
                  quarantineSyncByOrgRef.current[orgId] = {
                    count: nextCount,
                    clock: fallbackClock,
                    itemIds: pendingIds,
                  }
                  setQuarantineCountByOrg((prev) => (prev[orgId] === nextCount ? prev : { ...prev, [orgId]: nextCount }))
                  setConfig((prev) => {
                    if (!prev || (prev.org_id && prev.org_id !== orgId)) return prev
                    if (prev.pending_quarantine_count === nextCount) return prev
                    return { ...prev, pending_quarantine_count: nextCount }
                  })
                })
                .catch(() => {
                  // Keep existing config error and leave reconciliation armed for next refresh.
                })
            }
          }
          setLoading(false)
        }
      })
    return () => ctrl.abort()
  }, [enabled, orgId, graphId, version])

  const mutate = useCallback(async (path, body, method = 'POST') => {
    if (typeof reqRef.current !== 'function') throw new Error('Permissions client unavailable')
    const targetOrg = orgId || ''
    const target = method === 'DELETE'
      ? path + (path.includes('?') ? '&' : '?') + (targetOrg ? new URLSearchParams({ org_id: targetOrg }).toString() : '')
      : path
    const clean = target.endsWith('?') || target.endsWith('&') ? target.slice(0, -1) : target
    const opKey = `${targetOrg}:${method}:${clean}`
    if ((method === 'DELETE' || method === 'PUT') && inFlightOpsRef.current.has(opKey)) {
      throw new Error('A matching permissions update is already in progress.')
    }
    const qMatch = method === 'POST' ? /^quarantine\/([^/?]+)\/decision(?:\?|$)/.exec(path) : null
    let quarantineId = null
    if (qMatch) {
      try { quarantineId = decodeURIComponent(qMatch[1]) } catch { quarantineId = qMatch[1] }
    }
    const qKey = quarantineId !== null ? `${targetOrg}:${quarantineId}` : null
    if (qKey && (pendingQuarantineRef.current.has(qKey) || resolvedQuarantineRef.current.has(qKey))) {
      throw new Error('A decision for this quarantined write is already in progress or completed.')
    }
    const epRevokeMatch = method === 'DELETE' ? /^public-endpoints\/([^/?]+)(?:\?|$)/.exec(path) : null
    let revokeEndpointId = null
    if (epRevokeMatch) {
      try { revokeEndpointId = decodeURIComponent(epRevokeMatch[1]) } catch { revokeEndpointId = epRevokeMatch[1] }
    }
    const isCreateEndpoint = method === 'POST' && path === 'public-endpoints'
    if (isCreateEndpoint && pendingEndpointCreateRef.current.has(targetOrg)) {
      throw new Error('A public endpoint is already being created for this organization.')
    }
    const endpointOpKey = isCreateEndpoint
      ? 'create'
      : (revokeEndpointId !== null ? `revoke:${revokeEndpointId}` : null)
    const payload = body === undefined ? undefined : (targetOrg ? { org_id: targetOrg, ...body } : body)
    const isSpaceOrConfig = path === 'config' || path === 'spaces' || path.startsWith('spaces/')
    inFlightOpsRef.current.add(opKey)
    if (qKey) {
      pendingQuarantineRef.current.add(qKey)
      pendingQuarantineStartClockRef.current.set(qKey, ++quarantineSyncClockRef.current)
    }
    if (isCreateEndpoint) pendingEndpointCreateRef.current.add(targetOrg)
    if (mountedRef.current) {
      setPendingMutCountByOrg((prev) => ({ ...prev, [targetOrg]: (prev[targetOrg] || 0) + 1 }))
      if (isSpaceOrConfig) {
        setPendingSpaceMutCountByOrg((prev) => ({ ...prev, [targetOrg]: (prev[targetOrg] || 0) + 1 }))
        setSpaceMutErrorByOrg((prev) => {
          if (!prev[targetOrg]) return prev
          const { [targetOrg]: _removed, ...rest } = prev
          return rest
        })
      }
      if (isCreateEndpoint) {
        setCreatingEndpointByOrg((prev) => ({ ...prev, [targetOrg]: true }))
      }
      if (revokeEndpointId !== null) {
        setPendingRevokeEndpointsByOrg((prev) => addIdToOrgSetMap(prev, targetOrg, revokeEndpointId))
      }
      if (endpointOpKey) {
        setEndpointFeedbackByOrg((prev) => clearOrgItemFeedback(prev, targetOrg, endpointOpKey))
      }
      if (quarantineId !== null) {
        setPendingQuarantineByOrg((prev) => addIdToOrgSetMap(prev, targetOrg, quarantineId))
        setQuarantineFeedbackByOrg((prev) => clearOrgItemFeedback(prev, targetOrg, quarantineId))
      }
    }
    try {
      const res = await reqRef.current(PERM_ROOT + clean, {
        method,
        ...(payload !== undefined ? { body: JSON.stringify(payload) } : {}),
      })
      if (qKey) resolvedQuarantineRef.current.add(qKey)
      if (method === 'DELETE' && path.startsWith('spaces/')) {
        const rawSpaceId = path.slice('spaces/'.length).split('?')[0]
        let deletedScopeId = rawSpaceId
        try { deletedScopeId = decodeURIComponent(rawSpaceId) } catch { /* keep raw */ }
        if (deletedScopeId) {
          if (!deletedSpacesByOrgRef.current[targetOrg]) {
            deletedSpacesByOrgRef.current[targetOrg] = new Set()
          }
          deletedSpacesByOrgRef.current[targetOrg].add(deletedScopeId)
          if (mountedRef.current) {
            setDeletedSpacesByOrg((prev) => addIdToOrgSetMap(prev, targetOrg, deletedScopeId))
          }
          const deletedSet = deletedSpacesByOrgRef.current[targetOrg]
          const curCfg = configRef.current
          if (curCfg && (!curCfg.org_id || curCfg.org_id === targetOrg) && Array.isArray(curCfg.public_endpoints)) {
            for (const ep of curCfg.public_endpoints) {
              if (!ep?.key_id || ep.revoked_at) continue
              const orig = Array.isArray(ep.allowed_scope_ids) ? ep.allowed_scope_ids : []
              if (orig.length > 0 && orig.every((id) => deletedSet.has(id))) {
                if (!revokedEndpointsByOrgRef.current[targetOrg]) {
                  revokedEndpointsByOrgRef.current[targetOrg] = new Set()
                }
                revokedEndpointsByOrgRef.current[targetOrg].add(ep.key_id)
                createdEndpointsByOrgRef.current[targetOrg]?.delete(ep.key_id)
              }
            }
          }
          const createdMap = createdEndpointsByOrgRef.current[targetOrg]
          if (createdMap && createdMap.size > 0) {
            for (const [keyId, ep] of Array.from(createdMap.entries())) {
              const orig = Array.isArray(ep.allowed_scope_ids) ? ep.allowed_scope_ids : []
              const rem = orig.filter((id) => !deletedSet.has(id))
              if (orig.length > 0 && rem.length === 0) {
                createdMap.delete(keyId)
                if (!revokedEndpointsByOrgRef.current[targetOrg]) {
                  revokedEndpointsByOrgRef.current[targetOrg] = new Set()
                }
                revokedEndpointsByOrgRef.current[targetOrg].add(keyId)
              } else if (rem.length !== orig.length) {
                createdMap.set(keyId, { ...ep, allowed_scope_ids: rem })
              }
            }
          }
        }
      } else if (method === 'POST' && path === 'spaces') {
        const createdScopeId = String(res?.scope_id || body?.scope_id || '').trim()
        const deletedSet = deletedSpacesByOrgRef.current[targetOrg]
        if (createdScopeId && deletedSet) {
          deletedSet.delete(createdScopeId)
          deletedSet.delete(createdScopeId.toLowerCase())
          if (mountedRef.current) {
            setDeletedSpacesByOrg((prev) => removeIdFromOrgSetMap(
              removeIdFromOrgSetMap(prev, targetOrg, createdScopeId),
              targetOrg,
              createdScopeId.toLowerCase(),
            ))
          }
        }
      }
      if (isCreateEndpoint && res && res.key_id) {
        if (!createdEndpointsByOrgRef.current[targetOrg]) {
          createdEndpointsByOrgRef.current[targetOrg] = new Map()
        }
        createdEndpointsByOrgRef.current[targetOrg].set(res.key_id, {
          key_id: res.key_id,
          public_slug: res.public_slug || body?.public_slug || '',
          label: res.label || body?.label || '',
          graph_id: res.graph_id || body?.graph_id || 'default',
          allowed_scope_ids: Array.isArray(res.allowed_scope_ids)
            ? res.allowed_scope_ids
            : (Array.isArray(body?.allowed_scope_ids) ? body.allowed_scope_ids : []),
          query_url: res.query_url || '',
          revoked_at: null,
        })
      } else if (revokeEndpointId !== null) {
        createdEndpointsByOrgRef.current[targetOrg]?.delete(revokeEndpointId)
      }
      if (mountedRef.current) {
        if (isCreateEndpoint) {
          const key = revealablePlaintext(res?.api_key)
          const slugLabel = String(res?.public_slug || body?.public_slug || '').trim()
          const noticeSeq = key ? ++feedbackNoticeSeqRef.current : 0
          setEndpointFeedbackByOrg((prev) => (
            key
              ? setOrgItemSuccessFeedback(
                prev,
                targetOrg,
                'create',
                slugLabel ? `Public endpoint "${slugLabel}" created.` : 'Public endpoint created.',
                noticeSeq,
              )
              : setOrgItemErrorFeedback(prev, targetOrg, 'create', BLANK_ENDPOINT_KEY_ERROR, { clearNotice: true })
          ))
        } else if (revokeEndpointId !== null) {
          if (!revokedEndpointsByOrgRef.current[targetOrg]) {
            revokedEndpointsByOrgRef.current[targetOrg] = new Set()
          }
          revokedEndpointsByOrgRef.current[targetOrg].add(revokeEndpointId)
          const noticeSeq = ++feedbackNoticeSeqRef.current
          setEndpointFeedbackByOrg((prev) => setOrgItemSuccessFeedback(
            prev,
            targetOrg,
            `revoke:${revokeEndpointId}`,
            'Public endpoint revoked.',
            noticeSeq,
          ))
        }
        let reconciledQuarantineCount = null
        if (quarantineId !== null) {
          const decClock = ++quarantineSyncClockRef.current
          const known = quarantineSyncByOrgRef.current[targetOrg]
          const qIdStr = String(quarantineId)
          const startedAt = qKey ? pendingQuarantineStartClockRef.current.get(qKey) : undefined
          const configSnapClock = configSnapshotClockByOrgRef.current[targetOrg] || 0
          const alreadyAbsent = Boolean(qKey && alreadyAbsentPendingRef.current.has(qKey))
          const interveningConfig = Boolean(startedAt != null && configSnapClock > startedAt)
          const resPendingCount = res && res.pending_quarantine_count !== undefined && res.pending_quarantine_count !== null
            ? Number(res.pending_quarantine_count)
            : NaN
          if (Number.isFinite(resPendingCount) && resPendingCount >= 0) {
            reconciledQuarantineCount = resPendingCount
            delete ambiguousQuarantineReconcileByOrgRef.current[targetOrg]
            const nextIds = known?.itemIds instanceof Set ? new Set(known.itemIds) : null
            if (nextIds) nextIds.delete(qIdStr)
            quarantineSyncByOrgRef.current[targetOrg] = {
              count: reconciledQuarantineCount,
              clock: decClock,
              itemIds: nextIds && nextIds.size === reconciledQuarantineCount ? nextIds : null,
            }
            setQuarantineCountByOrg((prev) => (
              prev[targetOrg] === reconciledQuarantineCount ? prev : { ...prev, [targetOrg]: reconciledQuarantineCount }
            ))
          } else if (alreadyAbsent && known && typeof known.count === 'number') {
            reconciledQuarantineCount = known.count
            const nextIds = known.itemIds instanceof Set ? new Set(known.itemIds) : null
            if (nextIds) nextIds.delete(qIdStr)
            quarantineSyncByOrgRef.current[targetOrg] = {
              count: reconciledQuarantineCount,
              clock: decClock,
              itemIds: nextIds,
            }
          } else if (interveningConfig && known && typeof known.count === 'number') {
            reconciledQuarantineCount = known.count
            ambiguousQuarantineReconcileByOrgRef.current[targetOrg] = true
            const nextIds = known.itemIds instanceof Set ? new Set(known.itemIds) : null
            if (nextIds) nextIds.delete(qIdStr)
            quarantineSyncByOrgRef.current[targetOrg] = {
              count: reconciledQuarantineCount,
              clock: decClock,
              itemIds: nextIds,
            }
          } else if (known && known.itemIds instanceof Set) {
            const nextIds = new Set(known.itemIds)
            nextIds.delete(qIdStr)
            reconciledQuarantineCount = nextIds.size
            quarantineSyncByOrgRef.current[targetOrg] = {
              count: reconciledQuarantineCount,
              clock: decClock,
              itemIds: nextIds,
            }
            setQuarantineCountByOrg((prev) => (
              prev[targetOrg] === reconciledQuarantineCount ? prev : { ...prev, [targetOrg]: reconciledQuarantineCount }
            ))
          } else if (known && typeof known.count === 'number') {
            reconciledQuarantineCount = Math.max(0, known.count - 1)
            quarantineSyncByOrgRef.current[targetOrg] = {
              count: reconciledQuarantineCount,
              clock: decClock,
              itemIds: null,
            }
            setQuarantineCountByOrg((prev) => (
              prev[targetOrg] === reconciledQuarantineCount ? prev : { ...prev, [targetOrg]: reconciledQuarantineCount }
            ))
          } else {
            setQuarantineCountByOrg((prev) => {
              if (typeof prev[targetOrg] !== 'number') return prev
              const dec = Math.max(0, prev[targetOrg] - 1)
              quarantineSyncByOrgRef.current[targetOrg] = { count: dec, clock: decClock, itemIds: null }
              return { ...prev, [targetOrg]: dec }
            })
          }
          setResolvedQuarantineByOrg((prev) => addIdToOrgSetMap(prev, targetOrg, quarantineId))
          setQuarantineVersionByOrg((prev) => ({ ...prev, [targetOrg]: (prev[targetOrg] || 0) + 1 }))
          const noticeSeq = ++feedbackNoticeSeqRef.current
          setQuarantineFeedbackByOrg((prev) => setOrgItemSuccessFeedback(
            prev,
            targetOrg,
            quarantineId,
            body?.decision === 'approve' ? 'Quarantined write approved.' : 'Quarantined write rejected.',
            noticeSeq,
          ))
        }
        if (activeOrgRef.current === targetOrg) {
          setConfig((prev) => {
            const updated = reconcileConfigAfterMutation(prev, targetOrg, path, method, body, res)
            if (
              quarantineId !== null
              && reconciledQuarantineCount !== null
              && updated
              && (!updated.org_id || updated.org_id === targetOrg)
            ) {
              return { ...updated, pending_quarantine_count: reconciledQuarantineCount }
            }
            return updated
          })
          reload()
        }
      }
      return res
    } catch (ex) {
      if (mountedRef.current) {
        if (isSpaceOrConfig) {
          setSpaceMutErrorByOrg((prev) => ({
            ...prev,
            [targetOrg]: ex?.message || 'Could not update Spaces configuration.',
          }))
        }
        if (isCreateEndpoint) {
          setEndpointFeedbackByOrg((prev) => setOrgItemErrorFeedback(
            prev,
            targetOrg,
            'create',
            ex?.message || 'Could not create public endpoint.',
            { clearNotice: true },
          ))
        } else if (revokeEndpointId !== null) {
          setEndpointFeedbackByOrg((prev) => setOrgItemErrorFeedback(
            prev,
            targetOrg,
            `revoke:${revokeEndpointId}`,
            ex?.message || 'Could not revoke public endpoint.',
          ))
        }
        if (quarantineId !== null) {
          setQuarantineFeedbackByOrg((prev) => setOrgItemErrorFeedback(
            prev,
            targetOrg,
            quarantineId,
            ex?.message || 'Could not resolve quarantined write.',
          ))
        }
      }
      throw ex
    } finally {
      inFlightOpsRef.current.delete(opKey)
      if (qKey) {
        pendingQuarantineRef.current.delete(qKey)
        pendingQuarantineStartClockRef.current.delete(qKey)
        alreadyAbsentPendingRef.current.delete(qKey)
        const prefix = `${targetOrg}:`
        let hasRemainingInOrg = false
        for (const key of pendingQuarantineStartClockRef.current.keys()) {
          if (key.startsWith(prefix)) { hasRemainingInOrg = true; break }
        }
        if (!hasRemainingInOrg) {
          delete configSnapshotClockByOrgRef.current[targetOrg]
        }
      }
      if (isCreateEndpoint) pendingEndpointCreateRef.current.delete(targetOrg)
      if (mountedRef.current) {
        setPendingMutCountByOrg((prev) => {
          const nextCount = Math.max(0, (prev[targetOrg] || 1) - 1)
          if (nextCount === 0) {
            const { [targetOrg]: _removed, ...rest } = prev
            return rest
          }
          return { ...prev, [targetOrg]: nextCount }
        })
        if (isSpaceOrConfig) {
          setPendingSpaceMutCountByOrg((prev) => {
            const nextCount = Math.max(0, (prev[targetOrg] || 1) - 1)
            if (nextCount === 0) {
              const { [targetOrg]: _removed, ...rest } = prev
              return rest
            }
            return { ...prev, [targetOrg]: nextCount }
          })
        }
        if (isCreateEndpoint) {
          setCreatingEndpointByOrg((prev) => {
            if (!prev[targetOrg]) return prev
            const { [targetOrg]: _removed, ...rest } = prev
            return rest
          })
        }
        if (revokeEndpointId !== null) {
          setPendingRevokeEndpointsByOrg((prev) => removeIdFromOrgSetMap(prev, targetOrg, revokeEndpointId))
        }
        if (quarantineId !== null) {
          setPendingQuarantineByOrg((prev) => removeIdFromOrgSetMap(prev, targetOrg, quarantineId))
        }
      }
    }
  }, [orgId, reload])

  const runGroupMutation = useCallback(async ({
    targetOrg = '',
    kind = 'update',
    groupId = '',
    requestUrl,
    method = 'POST',
    body = undefined,
    successNotice = '',
    fallbackError = 'Could not update group.',
  }) => {
    if (!targetOrg || typeof reqRef.current !== 'function') return { ok: false }
    const opKey = `${targetOrg}:group:${kind}:${groupId || requestUrl}`
    if (inFlightOpsRef.current.has(opKey)) {
      return { ok: false, duplicate: true }
    }
    inFlightOpsRef.current.add(opKey)
    if (mountedRef.current) {
      setGroupMutCountByOrg((prev) => ({ ...prev, [targetOrg]: (prev[targetOrg] || 0) + 1 }))
      setGroupFeedbackByOrg((prev) => {
        if (!prev[targetOrg]) return prev
        const { [targetOrg]: _removed, ...rest } = prev
        return rest
      })
    }
    try {
      await reqRef.current(requestUrl, {
        method,
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
      })
      if (mountedRef.current) {
        if (kind === 'delete' && groupId) {
          setDeletedGroupIdsByOrg((prev) => addIdToOrgSetMap(prev, targetOrg, groupId))
        }
        setGroupsVersionByOrg((prev) => ({ ...prev, [targetOrg]: (prev[targetOrg] || 0) + 1 }))
        setGroupFeedbackByOrg((prev) => ({
          ...prev,
          [targetOrg]: { notice: successNotice, error: '' },
        }))
      }
      return { ok: true }
    } catch (ex) {
      const msg = ex?.message || fallbackError
      if (mountedRef.current) {
        setGroupFeedbackByOrg((prev) => ({
          ...prev,
          [targetOrg]: { notice: '', error: msg },
        }))
      }
      return { ok: false, error: msg }
    } finally {
      inFlightOpsRef.current.delete(opKey)
      if (mountedRef.current) {
        setGroupMutCountByOrg((prev) => {
          const nextCount = Math.max(0, (prev[targetOrg] || 1) - 1)
          if (nextCount === 0) {
            const { [targetOrg]: _removed, ...rest } = prev
            return rest
          }
          return { ...prev, [targetOrg]: nextCount }
        })
      }
    }
  }, [])

  const clearGroupFeedback = useCallback(() => {
    const targetOrg = activeOrgRef.current || ''
    if (!mountedRef.current) return
    setGroupFeedbackByOrg((prev) => {
      if (!prev[targetOrg]) return prev
      const { [targetOrg]: _removed, ...rest } = prev
      return rest
    })
  }, [])

  const runOrgAgentAction = useCallback(async ({ targetOrg = '', agentId = '', agentName = '', action = 'disable' }) => {
    if (!targetOrg || !agentId || typeof reqRef.current !== 'function') return { ok: false }
    const key = `${targetOrg}:${agentId}`
    if (pendingOrgAgentsRef.current.has(key)) return { ok: false, duplicate: true }
    pendingOrgAgentsRef.current.add(key)
    if (mountedRef.current) {
      setPendingOrgAgentsByOrg((prev) => addIdToOrgSetMap(prev, targetOrg, agentId))
      setOrgAgentFeedbackByOrg((prev) => clearOrgItemFeedback(prev, targetOrg, agentId))
    }
    try {
      const res = await reqRef.current(PERM_ROOT + `agents/${encodeURIComponent(agentId)}/${action}`, {
        method: 'POST',
        body: JSON.stringify({ org_id: targetOrg }),
      })
      const nextStatus = res?.status || (action === 'disable' ? 'disabled' : 'revoked')
      const successNotice = action === 'disable'
        ? `Disabled agent "${agentName || agentId}" immediately (policy epoch bumped).`
        : `Revoked agent "${agentName || agentId}" permanently (policy epoch bumped).`
      if (mountedRef.current) {
        const settledAt = nextOrgAgentTick()
        setOrgAgentStatusByOrg((prev) => ({
          ...prev,
          [targetOrg]: { ...(prev[targetOrg] || {}), [agentId]: { status: nextStatus, settledAt } },
        }))
        setOrgAgentsVersionByOrg((prev) => ({ ...prev, [targetOrg]: (prev[targetOrg] || 0) + 1 }))
        const noticeSeq = ++feedbackNoticeSeqRef.current
        setOrgAgentFeedbackByOrg((prev) => setOrgItemSuccessFeedback(prev, targetOrg, agentId, successNotice, noticeSeq))
      }
      return { ok: true, status: nextStatus }
    } catch (ex) {
      const msg = ex?.message || `Could not ${action} agent.`
      if (mountedRef.current) {
        setOrgAgentFeedbackByOrg((prev) => setOrgItemErrorFeedback(prev, targetOrg, agentId, msg))
      }
      return { ok: false, error: msg }
    } finally {
      pendingOrgAgentsRef.current.delete(key)
      if (mountedRef.current) {
        setPendingOrgAgentsByOrg((prev) => removeIdFromOrgSetMap(prev, targetOrg, agentId))
      }
    }
  }, [nextOrgAgentTick])

  const reconcileOrgAgentsRead = useCallback((targetOrg, readStartedAt, fetchedAgents = null) => {
    if (!targetOrg || !readStartedAt || !mountedRef.current) return
    setOrgAgentStatusByOrg((prev) => {
      const cur = prev[targetOrg] || {}
      let changed = false
      const next = {}
      for (const [aid, entry] of Object.entries(cur)) {
        const status = typeof entry === 'object' && entry !== null ? entry.status : entry
        const settledAt = typeof entry === 'object' && entry !== null ? (entry.settledAt || 0) : 0
        if (status === 'revoked' || settledAt > readStartedAt) {
          next[aid] = entry
        } else {
          changed = true
        }
      }
      if (Array.isArray(fetchedAgents)) {
        for (const a of fetchedAgents) {
          if (a?.agent_id && a.status === 'revoked') {
            const existing = next[a.agent_id]
            const existingStatus = typeof existing === 'object' && existing !== null ? existing.status : existing
            if (existingStatus !== 'revoked') {
              next[a.agent_id] = { status: 'revoked', settledAt: Infinity }
              changed = true
            }
          }
        }
      }
      if (!changed) return prev
      if (Object.keys(next).length === 0) {
        if (!prev[targetOrg]) return prev
        const { [targetOrg]: _removed, ...rest } = prev
        return rest
      }
      return { ...prev, [targetOrg]: next }
    })
  }, [])

  const clearOrgAgentFeedback = useCallback((agentId = null) => {
    const targetOrg = activeOrgRef.current || ''
    if (!mountedRef.current) return
    setOrgAgentFeedbackByOrg((prev) => clearOrgItemFeedback(prev, targetOrg, agentId))
  }, [])

  const clearEndpointFeedback = useCallback((opKey = null) => {
    const targetOrg = activeOrgRef.current || ''
    if (!mountedRef.current) return
    setEndpointFeedbackByOrg((prev) => clearOrgItemFeedback(prev, targetOrg, opKey))
  }, [])

  const clearQuarantineFeedback = useCallback((quarantineId = null) => {
    const targetOrg = activeOrgRef.current || ''
    if (!mountedRef.current) return
    setQuarantineFeedbackByOrg((prev) => clearOrgItemFeedback(prev, targetOrg, quarantineId))
  }, [])

  const runMatrixSave = useCallback(async (params) => {
    const targetOrg = params?.targetOrg || ''
    if (!targetOrg || typeof reqRef.current !== 'function') return null
    if (matrixSaveRunningRef.current.has(targetOrg)) return null
    matrixSaveRunningRef.current.add(targetOrg)
    if (mountedRef.current) {
      setMatrixSaveByOrg((prev) => {
        const cur = prev[targetOrg] || EMPTY_MATRIX_SAVE
        return {
          ...prev,
          [targetOrg]: {
            saving: true,
            principalKey: params.savePrincipal?.key || '',
            principalLabel: params.savePrincipal?.label || '',
            notice: '',
            error: '',
            completedVersion: cur.completedVersion,
          },
        }
      })
    }
    try {
      const result = await executeSpaceMatrixSave({
        request: (url, opts) => reqRef.current(url, opts),
        ...params,
        shouldContinue: () => mountedRef.current && activeOrgRef.current === targetOrg,
      })
      if (mountedRef.current) {
        setMatrixSaveByOrg((prev) => {
          const cur = prev[targetOrg] || EMPTY_MATRIX_SAVE
          return {
            ...prev,
            [targetOrg]: {
              saving: false,
              principalKey: params.savePrincipal?.key || cur.principalKey,
              principalLabel: params.savePrincipal?.label || cur.principalLabel,
              notice: result.notice || '',
              error: result.error || '',
              completedVersion: result.shouldReload ? cur.completedVersion + 1 : cur.completedVersion,
            },
          }
        })
      }
      return result
    } finally {
      matrixSaveRunningRef.current.delete(targetOrg)
    }
  }, [])

  const clearMatrixSaveStatus = useCallback(() => {
    const targetOrg = activeOrgRef.current || ''
    if (!mountedRef.current) return
    setMatrixSaveByOrg((prev) => {
      const cur = prev[targetOrg]
      if (!cur || (!cur.notice && !cur.error)) return prev
      return {
        ...prev,
        [targetOrg]: {
          ...cur,
          notice: '',
          error: '',
        },
      }
    })
  }, [])

  const orgKey = orgId || ''
  const mutating = (pendingMutCountByOrg[orgKey] || 0) > 0
  const spaceMutating = (pendingSpaceMutCountByOrg[orgKey] || 0) > 0
  const spaceMutationError = spaceMutErrorByOrg[orgKey] || ''
  const matrixSave = matrixSaveByOrg[orgKey] || EMPTY_MATRIX_SAVE
  const groupMutating = (groupMutCountByOrg[orgKey] || 0) > 0
  const deletedGroupIds = deletedGroupIdsByOrg[orgKey] || EMPTY_SET
  const groupsVersion = groupsVersionByOrg[orgKey] || 0
  const groupFeedback = groupFeedbackByOrg[orgKey] || EMPTY_FEEDBACK
  const pendingOrgAgentIds = pendingOrgAgentsByOrg[orgKey] || EMPTY_SET
  const orgAgentStatusOverrides = orgAgentStatusByOrg[orgKey] || EMPTY_OBJ
  const orgAgentsVersion = orgAgentsVersionByOrg[orgKey] || 0
  const rawOrgAgentFeedback = orgAgentFeedbackByOrg[orgKey] || null
  const orgAgentFeedback = useMemo(
    () => flattenOrgItemFeedback(rawOrgAgentFeedback),
    [rawOrgAgentFeedback],
  )
  const pendingRevokeEndpointIds = pendingRevokeEndpointsByOrg[orgKey] || EMPTY_SET
  const creatingPublicEndpoint = Boolean(creatingEndpointByOrg[orgKey])
  const rawEndpointFeedback = endpointFeedbackByOrg[orgKey] || null
  const endpointFeedback = useMemo(
    () => flattenOrgItemFeedback(rawEndpointFeedback),
    [rawEndpointFeedback],
  )
  const pendingQuarantineIds = pendingQuarantineByOrg[orgKey] || EMPTY_SET
  const resolvedQuarantineIds = resolvedQuarantineByOrg[orgKey] || EMPTY_SET
  const quarantineVersion = quarantineVersionByOrg[orgKey] || 0
  const rawQuarantineFeedback = quarantineFeedbackByOrg[orgKey] || null
  const quarantineFeedback = useMemo(
    () => flattenOrgItemFeedback(rawQuarantineFeedback),
    [rawQuarantineFeedback],
  )

  const syncPendingQuarantineCount = useCallback((targetOrg, count, itemIds = null) => {
    if (!mountedRef.current || !targetOrg || activeOrgRef.current !== targetOrg) return
    if (typeof count !== 'number' || !Number.isFinite(count) || count < 0) return
    const syncClock = ++quarantineSyncClockRef.current
    const idSet = Array.isArray(itemIds) ? new Set(itemIds.map(String)) : null
    if (idSet) {
      const prefix = `${targetOrg}:`
      for (const pendingKey of pendingQuarantineRef.current) {
        if (!pendingKey.startsWith(prefix)) continue
        const qId = pendingKey.slice(prefix.length)
        if (!idSet.has(qId)) {
          alreadyAbsentPendingRef.current.add(pendingKey)
        }
      }
      delete configSnapshotClockByOrgRef.current[targetOrg]
      delete ambiguousQuarantineReconcileByOrgRef.current[targetOrg]
    }
    quarantineSyncByOrgRef.current[targetOrg] = { count, clock: syncClock, itemIds: idSet }
    setQuarantineCountByOrg((prev) => (prev[targetOrg] === count ? prev : { ...prev, [targetOrg]: count }))
    setConfig((prev) => {
      if (!prev || (prev.org_id && prev.org_id !== targetOrg)) return prev
      if (prev.pending_quarantine_count === count) return prev
      return { ...prev, pending_quarantine_count: count }
    })
  }, [])

  const pendingQuarantineCount = Object.prototype.hasOwnProperty.call(quarantineCountByOrg, orgKey)
    ? quarantineCountByOrg[orgKey]
    : (config?.pending_quarantine_count || 0)
  const serverEndpointsSnapshot = serverEndpointsByOrg[orgKey] || null
  const deletedSpaceIds = deletedSpacesByOrg[orgKey] || EMPTY_SET

  const effectiveLoading = loading || (
    Boolean(currentScopeKey)
    && !error
    && !unsupported
    && loadedScopeKey !== currentScopeKey
  )

  return {
    config,
    pendingQuarantineCount,
    serverEndpointsSnapshot,
    deletedSpaceIds,
    loading: effectiveLoading,
    mutating,
    spaceMutating,
    spaceMutationError,
    matrixSave,
    runMatrixSave,
    clearMatrixSaveStatus,
    groupMutating,
    deletedGroupIds,
    groupsVersion,
    groupFeedback,
    runGroupMutation,
    clearGroupFeedback,
    pendingOrgAgentIds,
    orgAgentStatusOverrides,
    orgAgentsVersion,
    orgAgentFeedback,
    runOrgAgentAction,
    clearOrgAgentFeedback,
    startOrgAgentsRead: nextOrgAgentTick,
    reconcileOrgAgentsRead,
    pendingRevokeEndpointIds,
    creatingPublicEndpoint,
    endpointFeedback,
    clearEndpointFeedback,
    pendingQuarantineIds,
    resolvedQuarantineIds,
    quarantineVersion,
    quarantineFeedback,
    clearQuarantineFeedback,
    syncPendingQuarantineCount,
    unsupported,
    error,
    version,
    reload,
    mutate,
  }
}

/**
 * 1. Graphs & Spaces — Rollout controls + Space catalog + Space-level guardrails.
 *    Zero migration/untagged/backfill plumbing in primary customer UX.
 */
export function SpacesAccessPanel({
  config,
  loading,
  mutating = false,
  mutationError = '',
  error,
  graphs = [],
  graphsStatus = 'ok',
  selectedGraphId,
  onSelectGraph,
  mutate,
  onReload,
}) {
  const rows = selectorGraphs(graphs)
  const effectiveGraphId = rows.length > 0
    ? (rows.some((g) => g.graph_id === selectedGraphId) ? selectedGraphId : rows[0].graph_id)
    : (graphsStatus === 'ok' ? 'default' : (selectedGraphId || 'default'))
  const unscopedCount = Number(config?.unscoped_item_count) || 0
  const spaces = useMemo(() => (Array.isArray(config?.spaces) ? config.spaces : []), [config?.spaces])
  const [removedSpaceIds, setRemovedSpaceIds] = useState(() => new Set())
  const visibleSpaces = useMemo(
    () => (removedSpaceIds.size === 0 ? spaces : spaces.filter((s) => !removedSpaceIds.has(s.scope_id))),
    [spaces, removedSpaceIds],
  )
  const [mode, setMode] = useState(config?.enabled ? config.mode : 'off')
  const [defaultSpace, setDefaultSpace] = useState(config?.default_space_id || '')
  const [confirmedEnforce, setConfirmedEnforce] = useState(false)
  const [confirmDeleteSpaceId, setConfirmDeleteSpaceId] = useState(null)
  const [preset, setPreset] = useState('team_scoped')
  const [busy, setBusy] = useState(false)
  const busyRef = useRef(false)
  const mountedRef = useRef(true)
  const spaceRowRefs = useRef(new Map())
  const deleteSpaceBtnRefs = useRef(new Map())
  const deleteSpaceCancelBtnRefs = useRef(new Map())
  const spacesHeadingRef = useRef(null)
  const pendingSpaceFocusRef = useRef(null)
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')

  function isFocusOwnedBySpaceOrLost(scopeId) {
    if (typeof document === 'undefined') return false
    const active = document.activeElement
    if (!active || active === document.body || active === document.documentElement) return true
    const rowEl = spaceRowRefs.current.get(scopeId)
    return Boolean(rowEl && rowEl.contains(active))
  }

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  useEffect(() => {
    setRemovedSpaceIds(new Set())
  }, [config])

  useEffect(() => {
    if (confirmDeleteSpaceId && !visibleSpaces.some((s) => s.scope_id === confirmDeleteSpaceId)) {
      setConfirmDeleteSpaceId(null)
    }
  }, [visibleSpaces, confirmDeleteSpaceId])

  useEffect(() => {
    const intent = pendingSpaceFocusRef.current
    if (!intent) return
    const focusIfReady = (el) => {
      if (el && !el.disabled && typeof el.focus === 'function') {
        pendingSpaceFocusRef.current = null
        el.focus()
        return true
      }
      return false
    }
    if (intent.kind === 'open' && confirmDeleteSpaceId === intent.scopeId) {
      focusIfReady(deleteSpaceCancelBtnRefs.current.get(intent.scopeId))
    } else if (intent.kind === 'cancel' && confirmDeleteSpaceId !== intent.scopeId) {
      focusIfReady(deleteSpaceBtnRefs.current.get(intent.scopeId))
    } else if (intent.kind === 'done' && !visibleSpaces.some((s) => s.scope_id === intent.scopeId)) {
      if (!isFocusOwnedBySpaceOrLost(intent.scopeId)) {
        pendingSpaceFocusRef.current = null
        return
      }
      const nextBtn = intent.nextScopeId ? deleteSpaceBtnRefs.current.get(intent.nextScopeId) : null
      if (nextBtn) {
        focusIfReady(nextBtn)
      } else {
        focusIfReady(spacesHeadingRef.current)
      }
    } else if (intent.kind === 'failed') {
      if (!isFocusOwnedBySpaceOrLost(intent.scopeId)) {
        pendingSpaceFocusRef.current = null
        return
      }
      const btn = deleteSpaceBtnRefs.current.get(intent.scopeId)
      if (btn) {
        focusIfReady(btn)
      } else if (!visibleSpaces.some((s) => s.scope_id === intent.scopeId)) {
        focusIfReady(spacesHeadingRef.current)
      }
    }
  }, [confirmDeleteSpaceId, visibleSpaces, busy, loading, mutating])

  useEffect(() => {
    setMode(config?.enabled ? (config.mode || 'off') : 'off')
    setDefaultSpace(config?.default_space_id || '')
    setConfirmedEnforce(false)
  }, [config?.enabled, config?.mode, config?.default_space_id])

  useEffect(() => {
    setConfirmedEnforce(false)
  }, [selectedGraphId, effectiveGraphId, config?.graph_id, unscopedCount, mode])

  useEffect(() => {
    if (defaultSpace && !visibleSpaces.some((s) => s.scope_id === defaultSpace)) {
      setDefaultSpace('')
    }
  }, [visibleSpaces, defaultSpace])

  if (loading && !config) return <p className="dim small" role="status">Loading Spaces &amp; access rules…</p>
  if (error) {
    return (
      <div className="card">
        <p className="error" role="alert">{error}</p>
        <button type="button" className="ghost small" onClick={onReload}>Retry</button>
      </div>
    )
  }
  if (!config || config.entitled === false) return null
  if (config.schema_pending) {
    return (
      <div className="card">
        <h4>Permissions storage is provisioning</h4>
        <p className="dim small">Database tables for Spaces and access policies are finishing setup.</p>
        <button type="button" className="ghost small" onClick={onReload}>Check status</button>
      </div>
    )
  }

  const enabled = mode !== 'off'
  const controlsDisabled = busy || Boolean(loading) || Boolean(mutating)
  const effectiveDefaultSpace = defaultSpace && visibleSpaces.some((s) => s.scope_id === defaultSpace)
    ? defaultSpace
    : ''
  const showEnforceWarning = (
    mode === 'enforce'
    && (unscopedCount > 0 || rows.length > 1 || graphsStatus !== 'ok')
  )
  const needsEnforceConfirm = (
    showEnforceWarning
    && !(config.enabled && config.mode === 'enforce')
  )

  async function saveRollout(e) {
    e.preventDefault()
    if (controlsDisabled || busyRef.current || (needsEnforceConfirm && !confirmedEnforce)) return
    busyRef.current = true
    setBusy(true); setErr(''); setMsg('')
    try {
      await mutate('config', {
        enabled,
        mode,
        default_space_id: effectiveDefaultSpace || null,
        graph_id: effectiveGraphId,
      }, 'PUT')
      if (mountedRef.current) setMsg('Access rules saved.')
    } catch (ex) {
      if (mountedRef.current) setErr(ex?.message || 'Could not save access rules.')
    } finally {
      busyRef.current = false
      if (mountedRef.current) setBusy(false)
    }
  }

  async function createSpace(e) {
    e.preventDefault()
    if (controlsDisabled || busyRef.current) return
    const form = e.currentTarget
    const fd = new FormData(form)
    const scopeId = String(fd.get('scope_id') || '').trim().toLowerCase()
    const name = String(fd.get('name') || '').trim()
    const description = String(fd.get('description') || '').trim()
    if (!scopeId || !name) return
    if (visibleSpaces.some((s) => String(s.scope_id || '').toLowerCase() === scopeId)) {
      setErr(`Space ID "${scopeId}" already exists.`)
      return
    }
    busyRef.current = true
    setBusy(true); setErr(''); setMsg('')
    try {
      await mutate('spaces', {
        scope_id: scopeId,
        name,
        preset,
        description,
        is_public_queryable: preset !== RESTRICTED_PRESET && fd.has('public'),
      }, 'POST')
      if (mountedRef.current) {
        form.reset()
        setPreset('team_scoped')
        setMsg(`Space "${name}" created.`)
      }
    } catch (ex) {
      if (mountedRef.current) setErr(ex?.message || 'Could not create Space.')
    } finally {
      busyRef.current = false
      if (mountedRef.current) setBusy(false)
    }
  }

  async function deleteSpace(space) {
    if (controlsDisabled || busyRef.current) return
    const curIdx = visibleSpaces.findIndex((s) => s.scope_id === space.scope_id)
    const remaining = visibleSpaces.filter((s) => s.scope_id !== space.scope_id)
    const nextScope = remaining[curIdx] || remaining[curIdx - 1] || remaining[0] || null
    setConfirmDeleteSpaceId((cur) => (cur === space.scope_id ? null : cur))
    busyRef.current = true
    setBusy(true); setErr(''); setMsg('')
    try {
      await mutate(`spaces/${encodeURIComponent(space.scope_id)}`, undefined, 'DELETE')
      if (mountedRef.current) {
        if (isFocusOwnedBySpaceOrLost(space.scope_id)) {
          pendingSpaceFocusRef.current = {
            kind: 'done',
            scopeId: space.scope_id,
            nextScopeId: nextScope?.scope_id || null,
          }
        }
        setRemovedSpaceIds((prev) => {
          const next = new Set(prev)
          next.add(space.scope_id)
          return next
        })
        setDefaultSpace((cur) => (cur === space.scope_id ? '' : cur))
        setMsg(`Space "${space.name || space.scope_id}" removed.`)
      }
    } catch (ex) {
      if (mountedRef.current) {
        if (isFocusOwnedBySpaceOrLost(space.scope_id)) {
          pendingSpaceFocusRef.current = {
            kind: 'failed',
            scopeId: space.scope_id,
          }
        }
        setErr(ex?.message || 'Could not delete Space.')
      }
    } finally {
      busyRef.current = false
      if (mountedRef.current) setBusy(false)
    }
  }

  return (
    <div className="adv-spaces-wrap" style={{ marginTop: 20 }}>
      <div className="row" style={{ marginBottom: 10 }}>
        <div>
          <h3 style={{ margin: 0, fontSize: 16 }}>Spaces &amp; Access Rules</h3>
          <p className="dim small">Organize knowledge inside your graphs into Spaces with Space-level agent guardrails.</p>
        </div>
        {rows.length > 0 && (
          <label className="small" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
            <span className="dim">Active graph</span>
            <select
              aria-label="Spaces graph filter"
              value={effectiveGraphId}
              disabled={busy}
              onChange={(e) => onSelectGraph?.(e.target.value)}
            >
              {rows.map((g) => <option key={g.graph_id} value={g.graph_id}>{graphLabel(g)}</option>)}
            </select>
          </label>
        )}
      </div>

      {msg && <p className="live small" role="status" style={{ marginBottom: 8 }}>{msg}</p>}
      {(err || mutationError) && <p className="error" role="alert" style={{ marginBottom: 8 }}>{err || mutationError}</p>}

      <form className="card" onSubmit={saveRollout} style={{ marginBottom: 14 }}>
        <div className="perm-line">
          <strong>Enforcement rollout</strong>
          <label>
            <span className="dim small">Mode</span>
            <select
              aria-label="Rollout mode"
              value={mode}
              disabled={controlsDisabled}
              onChange={(e) => { setMode(e.target.value); setConfirmedEnforce(false) }}
            >
              <option value="off">Off</option>
              <option value="shadow">Shadow — audit only</option>
              <option value="enforce">Enforce — active</option>
            </select>
          </label>
          <label>
            <span className="dim small">Default space</span>
            <select
              aria-label="Default space"
              value={effectiveDefaultSpace}
              disabled={controlsDisabled}
              onChange={(e) => setDefaultSpace(e.target.value)}
            >
              <option value="">No default</option>
              {visibleSpaces.map((s) => <option key={s.scope_id} value={s.scope_id}>{s.name || s.scope_id}</option>)}
            </select>
          </label>
          <button type="submit" className="small" disabled={controlsDisabled || (needsEnforceConfirm && !confirmedEnforce)}>
            {busy ? 'Saving…' : 'Save rules'}
          </button>
        </div>
        {showEnforceWarning && (
          <div className="perm-warning" style={{ marginTop: 8 }}>
            <p className="small" role="alert" style={{ margin: '0 0 6px' }}>
              Enforcement applies organization-wide across all graphs. Unscoped items are hidden in Enforce mode.
              {unscopedCount > 0
                ? ` The selected graph has ${unscopedCount} untagged ${unscopedCount === 1 ? 'item' : 'items'}.`
                : ''}
            </p>
            {needsEnforceConfirm && (
              <label className="perm-check">
                <input
                  type="checkbox"
                  checked={confirmedEnforce}
                  disabled={controlsDisabled}
                  onChange={(e) => setConfirmedEnforce(e.target.checked)}
                />
                <span className="small">Confirm organization-wide enforcement across all graphs</span>
              </label>
            )}
          </div>
        )}
        {mode === 'shadow' && (
          <p className="dim small" style={{ marginTop: 6 }}>
            Shadow mode logs every request that would be denied in Activity → Audit log without blocking users or agents.
          </p>
        )}
      </form>

      <div className="card">
        <h4 ref={spacesHeadingRef} tabIndex={-1} style={{ marginBottom: 8 }}>Spaces ({visibleSpaces.length})</h4>
        {visibleSpaces.length === 0 ? (
          <p className="dim small">Create a Space to partition team knowledge and set per-Space agent guardrails.</p>
        ) : (
          <ul className="adv-list">
            {visibleSpaces.map((s) => (
              <li
                key={s.scope_id}
                ref={(el) => {
                  if (el) spaceRowRefs.current.set(s.scope_id, el)
                  else spaceRowRefs.current.delete(s.scope_id)
                }}
                className="adv-list-row"
              >
                <div>
                  <strong>{s.name || s.scope_id}</strong> <code>{s.scope_id}</code>
                  <span className="badge">{PRESET_LABELS[s.preset] || s.preset}</span>
                  {isPublicPublishableSpace(s) && <span className="badge perm-safe">Public API Safe</span>}
                  {s.preset === RESTRICTED_PRESET && (
                    <span className="badge pm-capped-badge">Agent guardrail: explicit opt-in only</span>
                  )}
                  {s.description && <p className="dim small">{s.description}</p>}
                </div>
                <div className="adv-row-actions">
                  <span className="dim small">{s.item_count ?? 0} items</span>
                  {confirmDeleteSpaceId === s.scope_id ? (
                    <span className="ca-inline-confirm">
                      <span className="small">
                        Delete {s.name || s.scope_id}? Removes this Space and its assignments across all graphs, and revokes public endpoints left without Spaces.
                      </span>
                      <button
                        type="button"
                        className="small danger"
                        disabled={controlsDisabled}
                        onClick={() => deleteSpace(s)}
                      >
                        Confirm delete
                      </button>
                      <button
                        ref={(el) => {
                          if (el) deleteSpaceCancelBtnRefs.current.set(s.scope_id, el)
                          else deleteSpaceCancelBtnRefs.current.delete(s.scope_id)
                        }}
                        type="button"
                        className="ghost small"
                        disabled={controlsDisabled}
                        onClick={() => {
                          pendingSpaceFocusRef.current = { kind: 'cancel', scopeId: s.scope_id }
                          setConfirmDeleteSpaceId(null)
                        }}
                      >
                        Cancel
                      </button>
                    </span>
                  ) : (
                    <button
                      ref={(el) => {
                        if (el) deleteSpaceBtnRefs.current.set(s.scope_id, el)
                        else deleteSpaceBtnRefs.current.delete(s.scope_id)
                      }}
                      type="button"
                      className="ghost small"
                      disabled={controlsDisabled}
                      onClick={() => {
                        pendingSpaceFocusRef.current = { kind: 'open', scopeId: s.scope_id }
                        setConfirmDeleteSpaceId(s.scope_id)
                      }}
                    >
                      Delete
                    </button>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}

        <form className="perm-line" onSubmit={createSpace} style={{ marginTop: 12 }}>
          <label>
            <span className="dim small">Space name</span>
            <input required name="name" placeholder="Engineering" disabled={controlsDisabled} />
          </label>
          <label>
            <span className="dim small">Space ID</span>
            <input required name="scope_id" placeholder="engineering" pattern="[a-zA-Z0-9_\-]+" disabled={controlsDisabled} />
          </label>
          <label>
            <span className="dim small">Access guardrail</span>
            <select value={preset} disabled={controlsDisabled} onChange={(e) => setPreset(e.target.value)}>
              {Object.entries(PRESET_LABELS).map(([id, label]) => (
                <option key={id} value={id}>{label}</option>
              ))}
            </select>
          </label>
          <label>
            <span className="dim small">Description</span>
            <input name="description" placeholder="Optional description" disabled={controlsDisabled} />
          </label>
          <label className="perm-check">
            <input type="checkbox" name="public" disabled={controlsDisabled || preset === RESTRICTED_PRESET} />
            <span className="small">Public API Safe</span>
          </label>
          <button type="submit" className="small" disabled={controlsDisabled}>+ Create Space</button>
        </form>
      </div>
    </div>
  )
}

/**
 * 2. People & Groups — Group management + reusable 4-column PermissionMatrix
 *    for Member & Group Space grants (/v1/permissions/groups + /space-grants).
 */
export function PeopleGroupsMatrixPanel({
  permRequest,
  orgId,
  graphs = [],
  graphsStatus = 'ok',
  spaces = [],
  members = [],
  version = 0,
  configLoading = false,
  configError = '',
  onReloadConfig = null,
  matrixSave = null,
  runMatrixSave = null,
  onClearMatrixSaveStatus = null,
  groupMutating = false,
  deletedGroupIds = null,
  groupsVersion = 0,
  groupFeedback = null,
  runGroupMutation = null,
  onClearGroupFeedback = null,
}) {
  const [groups, setGroups] = useState([])
  const [spaceGrants, setSpaceGrants] = useState([])
  const [loading, setLoading] = useState(true)
  const [groupsStatus, setGroupsStatus] = useState('loading')
  const [grantsStatus, setGrantsStatus] = useState('loading')
  const [loadedOrgId, setLoadedOrgId] = useState('')
  const [grantsLoadedOrgId, setGrantsLoadedOrgId] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const busyRef = useRef(false)
  const [newGroupName, setNewGroupName] = useState('')
  const [newGroupDesc, setNewGroupDesc] = useState('')
  const [selectedPrincipalKey, setSelectedPrincipalKey] = useState(() => matrixSave?.principalKey || '')
  const [selectedGroupForMember, setSelectedGroupForMember] = useState('')
  const [memberToAdd, setMemberToAdd] = useState('')
  const [draftMatrix, setDraftMatrix] = useState(null)
  const reqRef = useRef(permRequest)
  reqRef.current = permRequest
  const mountedRef = useRef(true)
  const reqSeqRef = useRef(0)
  const activeOrgRef = useRef(orgId)
  activeOrgRef.current = orgId
  const lastHydrationSigRef = useRef('')
  const hydratedGrantsRef = useRef({ orgId: '', principalKey: '', grants: [] })
  const matrixSaveCompletedRef = useRef(matrixSave?.completedVersion || 0)
  matrixSaveCompletedRef.current = matrixSave?.completedVersion || 0
  const matrixSavePrincipalKeyRef = useRef(matrixSave?.principalKey || '')
  matrixSavePrincipalKeyRef.current = matrixSave?.principalKey || ''
  const groupsVersionRef = useRef(groupsVersion || 0)
  groupsVersionRef.current = groupsVersion || 0
  const lastCompletedVersionRef = useRef(matrixSave?.completedVersion || 0)
  const lastGroupsVersionRef = useRef(groupsVersion || 0)
  const groupsHeadingRef = useRef(null)
  const groupRowRefs = useRef(new Map())
  const deleteGroupBtnRefs = useRef(new Map())
  const pendingGroupFocusRef = useRef(null)

  function isFocusOwnedByGroupOrLost(groupId) {
    if (typeof document === 'undefined') return false
    const active = document.activeElement
    if (!active || active === document.body || active === document.documentElement) return true
    const rowEl = groupRowRefs.current.get(groupId)
    return Boolean(rowEl && rowEl.contains(active))
  }

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  useEffect(() => {
    lastHydrationSigRef.current = ''
    hydratedGrantsRef.current = { orgId: '', principalKey: '', grants: [] }
    lastCompletedVersionRef.current = matrixSaveCompletedRef.current
    lastGroupsVersionRef.current = groupsVersionRef.current
    setSelectedPrincipalKey(matrixSavePrincipalKeyRef.current || '')
    setSelectedGroupForMember('')
    setMemberToAdd('')
    setGroups([])
    setSpaceGrants([])
    groupsStatusRef.current = 'loading'
    grantsStatusRef.current = 'loading'
    setGroupsStatus('loading')
    setGrantsStatus('loading')
    setLoadedOrgId('')
    setGrantsLoadedOrgId('')
    setDraftMatrix(null)
    pendingGroupFocusRef.current = null
    setError('')
    setNotice('')
  }, [orgId])

  useEffect(() => {
    if (matrixSave?.saving && matrixSave?.principalKey) {
      setSelectedPrincipalKey(matrixSave.principalKey)
    }
  }, [matrixSave?.saving, matrixSave?.principalKey])

  const activeGraphs = useMemo(() => selectorGraphs(graphs), [graphs])
  const spacesByGraph = useMemo(() => {
    const map = {}
    for (const g of activeGraphs) {
      const gid = canonicalGraphId(g)
      if (gid) map[gid] = spaces
    }
    return map
  }, [activeGraphs, spaces])

  const groupsStatusRef = useRef('loading')
  groupsStatusRef.current = groupsStatus
  const grantsStatusRef = useRef('loading')
  grantsStatusRef.current = grantsStatus

  const loadAll = useCallback(async ({ preserveError = false, keepLoaded = false } = {}) => {
    if (!orgId || typeof reqRef.current !== 'function') return
    const seq = ++reqSeqRef.current
    const targetOrg = orgId
    setLoading(true)
    if (!keepLoaded || groupsStatusRef.current !== 'ok') {
      groupsStatusRef.current = 'loading'
      setGroupsStatus('loading')
    }
    if (!keepLoaded || grantsStatusRef.current !== 'ok') {
      grantsStatusRef.current = 'loading'
      setGrantsStatus('loading')
    }
    if (!preserveError) setError('')
    try {
      const [gRes, sRes] = await Promise.allSettled([
        reqRef.current(PERM_ROOT + 'groups' + qs({ org_id: targetOrg })),
        reqRef.current(PERM_ROOT + 'space-grants' + qs({ org_id: targetOrg })),
      ])
      if (!mountedRef.current || reqSeqRef.current !== seq || activeOrgRef.current !== targetOrg) return
      const gUnsupported = gRes.status === 'rejected' && isEndpointUnsupported(gRes.reason)
      const sUnsupported = sRes.status === 'rejected' && isEndpointUnsupported(sRes.reason)
      if (gRes.status === 'fulfilled') {
        setGroups(Array.isArray(gRes.value?.groups) ? gRes.value.groups : [])
        groupsStatusRef.current = 'ok'
        setGroupsStatus('ok')
        setLoadedOrgId(targetOrg)
      } else if (gUnsupported) {
        setGroups([])
        groupsStatusRef.current = 'unavailable'
        setGroupsStatus('unavailable')
      } else {
        groupsStatusRef.current = 'error'
        setGroupsStatus('error')
      }
      if (sRes.status === 'fulfilled') {
        setSpaceGrants(Array.isArray(sRes.value?.grants) ? sRes.value.grants : [])
        grantsStatusRef.current = 'ok'
        setGrantsStatus('ok')
        setGrantsLoadedOrgId(targetOrg)
      } else if (sUnsupported) {
        setSpaceGrants([])
        grantsStatusRef.current = 'unavailable'
        setGrantsStatus('unavailable')
      } else {
        grantsStatusRef.current = 'error'
        setGrantsStatus('error')
      }
      if (gRes.status === 'rejected' || sRes.status === 'rejected') {
        if (!preserveError) {
          const gErr = gRes.status === 'rejected' && !gUnsupported ? gRes.reason : null
          const sErr = sRes.status === 'rejected' && !sUnsupported ? sRes.reason : null
          if (gErr && sErr) {
            setError(gErr?.message || sErr?.message || 'Could not load groups and space grants.')
          } else if (gErr) {
            setError(gErr?.message || 'Could not load groups.')
          } else if (sErr) {
            setError(sErr?.message || 'Could not load space grants.')
          } else if (gUnsupported && sUnsupported) {
            setError('Space permissions are not available for this organization yet.')
          } else if (gUnsupported) {
            setError('Groups are not available for this organization yet.')
          } else {
            setError('Space permissions are not available for this organization yet.')
          }
        }
        return
      }
    } finally {
      if (mountedRef.current && reqSeqRef.current === seq && activeOrgRef.current === targetOrg) {
        setLoading(false)
      }
    }
  }, [orgId])

  useEffect(() => { loadAll() }, [loadAll, version])

  useEffect(() => {
    const nextVer = matrixSave?.completedVersion || 0
    if (nextVer > lastCompletedVersionRef.current) {
      lastCompletedVersionRef.current = nextVer
      lastHydrationSigRef.current = ''
      loadAll({ preserveError: true })
    }
  }, [matrixSave?.completedVersion, loadAll])

  useEffect(() => {
    const nextVer = groupsVersion || 0
    if (nextVer > lastGroupsVersionRef.current) {
      lastGroupsVersionRef.current = nextVer
      loadAll({ preserveError: true, keepLoaded: true })
    }
  }, [groupsVersion, loadAll])

  const visibleGroups = useMemo(
    () => (deletedGroupIds && deletedGroupIds.size > 0
      ? groups.filter((g) => !deletedGroupIds.has(g.group_id))
      : groups),
    [groups, deletedGroupIds],
  )

  useEffect(() => {
    if (selectedPrincipalKey && selectedPrincipalKey.startsWith('group:')) {
      const gid = selectedPrincipalKey.slice('group:'.length)
      if (deletedGroupIds && deletedGroupIds.has(gid)) {
        setSelectedPrincipalKey('')
      }
    }
  }, [deletedGroupIds, selectedPrincipalKey])

  const pendingMatrixReload = (matrixSave?.completedVersion || 0) > lastCompletedVersionRef.current
  const pendingGroupsReload = (groupsVersion || 0) > lastGroupsVersionRef.current
  const isBusy = busy || Boolean(matrixSave?.saving) || Boolean(groupMutating) || pendingMatrixReload || pendingGroupsReload
  const effectiveNotice = notice || matrixSave?.notice || groupFeedback?.notice || ''
  const effectiveError = error || matrixSave?.error || groupFeedback?.error || ''

  const principalOptions = useMemo(() => {
    const opts = []
    for (const g of visibleGroups) {
      opts.push({
        key: `group:${g.group_id}`,
        principalType: 'group',
        principalId: g.group_id,
        label: `Group · ${g.name || g.group_id}`,
      })
    }
    for (const m of members.filter((x) => x.user_id && x.status !== 'invited')) {
      opts.push({
        key: `user:${m.user_id}`,
        principalType: 'user',
        principalId: m.user_id,
        label: `Member · ${m.email || m.user_id}`,
      })
    }
    return opts
  }, [visibleGroups, members])

  const activePrincipal = useMemo(
    () => principalOptions.find((p) => p.key === selectedPrincipalKey) || principalOptions[0] || null,
    [principalOptions, selectedPrincipalKey],
  )
  const activePrincipalKey = activePrincipal?.key || ''
  const activePrincipalType = activePrincipal?.principalType || ''
  const activePrincipalId = activePrincipal?.principalId || ''

  // Once groups/grants settle for the active org, pin the resolved default
  // principal so creating a group or retrying a failed groups fetch later
  // cannot silently switch away from a member with unsaved matrix edits, while
  // still re-resolving if the currently selected principal disappears.
  useEffect(() => {
    const settledForOrg = (groupsStatus === 'ok' && loadedOrgId === orgId)
      || ((groupsStatus === 'error' || groupsStatus === 'unavailable') && grantsStatus === 'ok' && grantsLoadedOrgId === orgId)
    if (!settledForOrg) return
    if (!selectedPrincipalKey && activePrincipalKey) {
      setSelectedPrincipalKey(activePrincipalKey)
    } else if (
      selectedPrincipalKey
      && principalOptions.length > 0
      && !principalOptions.some((p) => p.key === selectedPrincipalKey)
    ) {
      setSelectedPrincipalKey(principalOptions[0].key)
    }
  }, [groupsStatus, grantsStatus, loadedOrgId, grantsLoadedOrgId, orgId, selectedPrincipalKey, activePrincipalKey, principalOptions])

  // Hydrate matrix only when the selected principal identity or underlying
  // server grants/graphs/spaces data genuinely changes — never when unrelated
  // prop updates (such as delayed members loading) rebuild principalOptions.
  useEffect(() => {
    if (!activePrincipalKey) {
      lastHydrationSigRef.current = ''
      hydratedGrantsRef.current = { orgId: '', principalKey: '', grants: [] }
      setDraftMatrix(null)
      return
    }
    const nowMs = Date.now()
    const matching = spaceGrants.filter(
      (g) => isGrantCurrentlyActive(g, nowMs)
        && g.principal_id === activePrincipalId
        && (g.principal_type || 'user') === activePrincipalType,
    )
    const graphMap = {}
    const spaceMap = {}
    const contributing = []
    for (const g of activeGraphs) {
      const gid = canonicalGraphId(g)
      if (!gid) continue
      spaceMap[gid] = {}
      const union = emptyCaps()
      for (const sp of spaces) {
        const hits = matchingGrantsForSpace(matching, g, gid, sp.scope_id)
        for (const h of hits) contributing.push(h)
        const c = hits.length > 0 ? unionPermissionCaps(hits) : emptyCaps()
        spaceMap[gid][sp.scope_id] = c
        for (const k of Object.keys(union)) if (c[k]) union[k] = true
      }
      graphMap[gid] = union
    }
    const nextMatrix = { mode: 'selected', allCaps: emptyCaps(), graphs: graphMap, spaces: spaceMap }
    const hydrationSig = JSON.stringify({
      orgId,
      key: activePrincipalKey,
      graphs: Object.keys(graphMap),
      spaces: spaces.map((sp) => sp.scope_id),
      matrix: nextMatrix,
    })
    // Always refresh contributing grant metadata (IDs, expirations, sources)
    // even when effective checkbox values are unchanged, so expiry checks use
    // the latest loaded rows without discarding pending unsaved draft edits.
    hydratedGrantsRef.current = {
      orgId,
      principalKey: activePrincipalKey,
      grants: contributing,
    }
    if (hydrationSig === lastHydrationSigRef.current) return
    lastHydrationSigRef.current = hydrationSig
    setDraftMatrix(nextMatrix)
  }, [orgId, activePrincipalKey, activePrincipalType, activePrincipalId, spaceGrants, activeGraphs, spaces])

  async function createGroup(e) {
    e.preventDefault()
    if (!newGroupName.trim() || isBusy || busyRef.current) return
    onClearMatrixSaveStatus?.()
    onClearGroupFeedback?.()
    if (typeof runGroupMutation === 'function') {
      setError(''); setNotice('')
      const out = await runGroupMutation({
        targetOrg: orgId,
        kind: 'create',
        requestUrl: PERM_ROOT + 'groups',
        method: 'POST',
        body: { org_id: orgId, name: newGroupName.trim(), description: newGroupDesc.trim() },
        successNotice: 'Group created.',
        fallbackError: 'Could not create group.',
      })
      if (out?.ok && mountedRef.current) {
        setNewGroupName(''); setNewGroupDesc('')
      }
      return
    }
    busyRef.current = true
    setBusy(true); setError(''); setNotice('')
    try {
      await reqRef.current(PERM_ROOT + 'groups', {
        method: 'POST',
        body: JSON.stringify({ org_id: orgId, name: newGroupName.trim(), description: newGroupDesc.trim() }),
      })
      setNewGroupName(''); setNewGroupDesc('')
      setNotice('Group created.')
      await loadAll({ keepLoaded: true })
    } catch (ex) {
      setError(ex?.message || 'Could not create group.')
    } finally {
      busyRef.current = false
      if (mountedRef.current) setBusy(false)
    }
  }

  const activeMembers = members.filter((m) => m.user_id && m.status !== 'invited')
  const effectiveGroupForMember = visibleGroups.some((g) => g.group_id === selectedGroupForMember)
    ? selectedGroupForMember
    : ''
  const effectiveMemberToAdd = activeMembers.some((m) => m.user_id === memberToAdd)
    ? memberToAdd
    : ''

  useEffect(() => {
    if (selectedGroupForMember && !visibleGroups.some((g) => g.group_id === selectedGroupForMember)) {
      setSelectedGroupForMember('')
    }
  }, [visibleGroups, selectedGroupForMember])

  useEffect(() => {
    const intent = pendingGroupFocusRef.current
    if (!intent) return
    const focusIfReady = (el) => {
      if (el && !el.disabled && typeof el.focus === 'function') {
        pendingGroupFocusRef.current = null
        el.focus()
        return true
      }
      return false
    }
    if (intent.kind === 'done' && !visibleGroups.some((g) => g.group_id === intent.groupId)) {
      if (!isFocusOwnedByGroupOrLost(intent.groupId)) {
        pendingGroupFocusRef.current = null
        return
      }
      const preferred = intent.nextGroupId ? deleteGroupBtnRefs.current.get(intent.nextGroupId) : null
      if (preferred) {
        focusIfReady(preferred)
        return
      }
      for (const g of visibleGroups) {
        const candidate = deleteGroupBtnRefs.current.get(g.group_id)
        if (candidate) {
          focusIfReady(candidate)
          return
        }
      }
      focusIfReady(groupsHeadingRef.current)
    } else if (intent.kind === 'failed') {
      if (!isFocusOwnedByGroupOrLost(intent.groupId)) {
        pendingGroupFocusRef.current = null
        return
      }
      const btn = deleteGroupBtnRefs.current.get(intent.groupId)
      if (btn) {
        focusIfReady(btn)
      } else if (!visibleGroups.some((g) => g.group_id === intent.groupId)) {
        focusIfReady(groupsHeadingRef.current)
      }
    }
  }, [visibleGroups, isBusy, groupsStatus])

  async function deleteGroup(groupId) {
    if (isBusy || busyRef.current) return
    const curIdx = visibleGroups.findIndex((g) => g.group_id === groupId)
    const remaining = visibleGroups.filter((g) => g.group_id !== groupId)
    const nextGroup = remaining[curIdx] || remaining[curIdx - 1] || remaining[0] || null
    onClearMatrixSaveStatus?.()
    onClearGroupFeedback?.()
    const targetOrg = orgId
    if (typeof runGroupMutation === 'function') {
      setError(''); setNotice('')
      const out = await runGroupMutation({
        targetOrg,
        kind: 'delete',
        groupId,
        requestUrl: PERM_ROOT + `groups/${encodeURIComponent(groupId)}` + qs({ org_id: targetOrg }),
        method: 'DELETE',
        successNotice: 'Group deleted.',
        fallbackError: 'Could not delete group.',
      })
      if (mountedRef.current && activeOrgRef.current === targetOrg) {
        if (out?.ok) {
          if (isFocusOwnedByGroupOrLost(groupId)) {
            pendingGroupFocusRef.current = {
              kind: 'done',
              groupId,
              nextGroupId: nextGroup?.group_id || null,
            }
          }
          setGroups((prev) => prev.filter((g) => g.group_id !== groupId))
          setSelectedGroupForMember((cur) => (cur === groupId ? '' : cur))
          setSelectedPrincipalKey((cur) => (cur === `group:${groupId}` ? '' : cur))
        } else if (!out?.duplicate && isFocusOwnedByGroupOrLost(groupId)) {
          pendingGroupFocusRef.current = { kind: 'failed', groupId }
        }
      }
      return
    }
    busyRef.current = true
    setBusy(true); setError(''); setNotice('')
    try {
      await reqRef.current(PERM_ROOT + `groups/${encodeURIComponent(groupId)}` + qs({ org_id: targetOrg }), {
        method: 'DELETE',
      })
      if (!mountedRef.current || activeOrgRef.current !== targetOrg) return
      if (isFocusOwnedByGroupOrLost(groupId)) {
        pendingGroupFocusRef.current = {
          kind: 'done',
          groupId,
          nextGroupId: nextGroup?.group_id || null,
        }
      }
      reqSeqRef.current += 1
      setGroups((prev) => prev.filter((g) => g.group_id !== groupId))
      setSelectedGroupForMember((cur) => (cur === groupId ? '' : cur))
      setSelectedPrincipalKey((cur) => (cur === `group:${groupId}` ? '' : cur))
      setNotice('Group deleted.')
      await loadAll()
    } catch (ex) {
      if (mountedRef.current && activeOrgRef.current === targetOrg) {
        if (isFocusOwnedByGroupOrLost(groupId)) {
          pendingGroupFocusRef.current = { kind: 'failed', groupId }
        }
        setError(ex?.message || 'Could not delete group.')
      }
    } finally {
      busyRef.current = false
      if (mountedRef.current) setBusy(false)
    }
  }

  async function addMemberToGroup(e) {
    e.preventDefault()
    if (!effectiveGroupForMember || !effectiveMemberToAdd || isBusy || busyRef.current || groupsStatus !== 'ok') return
    onClearMatrixSaveStatus?.()
    onClearGroupFeedback?.()
    if (typeof runGroupMutation === 'function') {
      setError(''); setNotice('')
      const out = await runGroupMutation({
        targetOrg: orgId,
        kind: 'add_member',
        groupId: effectiveGroupForMember,
        requestUrl: PERM_ROOT + `groups/${encodeURIComponent(effectiveGroupForMember)}/members`,
        method: 'POST',
        body: { org_id: orgId, user_id: effectiveMemberToAdd },
        successNotice: 'Member added to group.',
        fallbackError: 'Could not add member to group.',
      })
      if (out?.ok && mountedRef.current) setMemberToAdd('')
      return
    }
    busyRef.current = true
    setBusy(true); setError(''); setNotice('')
    try {
      await reqRef.current(PERM_ROOT + `groups/${encodeURIComponent(effectiveGroupForMember)}/members`, {
        method: 'POST',
        body: JSON.stringify({ org_id: orgId, user_id: effectiveMemberToAdd }),
      })
      setMemberToAdd('')
      setNotice('Member added to group.')
      await loadAll({ keepLoaded: true })
    } catch (ex) {
      setError(ex?.message || 'Could not add member to group.')
    } finally {
      busyRef.current = false
      if (mountedRef.current) setBusy(false)
    }
  }

  async function saveMatrixGrants() {
    if (!activePrincipal || !draftMatrix || isBusy || busyRef.current) return
    onClearMatrixSaveStatus?.()
    onClearGroupFeedback?.()
    if (configError) {
      setError('Spaces configuration must finish refreshing before saving Space permissions.')
      setNotice('')
      return
    }
    if (configLoading) {
      setError('Spaces configuration is still refreshing — wait before saving Space permissions.')
      setNotice('')
      return
    }
    if (grantsStatus !== 'ok') {
      setError('Space grants must finish loading before saving Space permissions.')
      setNotice('')
      return
    }
    if (activePrincipal.principalType === 'group' && groupsStatus !== 'ok') {
      setError('Groups must finish loading before saving group Space permissions.')
      setNotice('')
      return
    }
    if (graphsStatus !== 'ok' || activeGraphs.length === 0) {
      setError('Graphs must finish loading before saving Space permissions.')
      setNotice('')
      return
    }
    if (spaces.length === 0) {
      setError('Create a Space under Graphs & Spaces before assigning Space permissions.')
      setNotice('')
      return
    }
    const targetOrg = orgId
    const savePrincipal = activePrincipal
    const saveDraft = draftMatrix
    const saveGraphs = activeGraphs
    const saveSpaces = spaces
    const saveSpaceGrants = spaceGrants
    const snapshotGrants = (
      hydratedGrantsRef.current.orgId === targetOrg
      && hydratedGrantsRef.current.principalKey === savePrincipal.key
    )
      ? [...hydratedGrantsRef.current.grants]
      : []

    if (typeof runMatrixSave === 'function') {
      setError(''); setNotice('')
      await runMatrixSave({
        targetOrg,
        savePrincipal,
        saveDraft,
        saveGraphs,
        saveSpaces,
        saveSpaceGrants,
        snapshotGrants,
      })
      return
    }

    busyRef.current = true
    setBusy(true); setError(''); setNotice('')
    try {
      const result = await executeSpaceMatrixSave({
        request: (url, opts) => reqRef.current(url, opts),
        targetOrg,
        savePrincipal,
        saveDraft,
        saveGraphs,
        saveSpaces,
        saveSpaceGrants,
        snapshotGrants,
        shouldContinue: () => mountedRef.current && activeOrgRef.current === targetOrg,
      })
      if (!mountedRef.current || activeOrgRef.current !== targetOrg) return
      if (result.ok) {
        setNotice(result.notice)
        await loadAll()
      } else if (!result.aborted) {
        if (result.shouldReload) {
          lastHydrationSigRef.current = ''
          await loadAll({ preserveError: true })
          if (mountedRef.current && activeOrgRef.current === targetOrg) setError(result.error)
        } else {
          setError(result.error)
        }
      }
    } finally {
      busyRef.current = false
      if (mountedRef.current) setBusy(false)
    }
  }

  return (
    <div className="adv-groups-wrap" style={{ marginTop: 20 }}>
      {effectiveNotice && <p className="live small" role="status" style={{ marginBottom: 8 }}>{effectiveNotice}</p>}
      {effectiveError && <p className="error" role="alert" style={{ marginBottom: 8 }}>{effectiveError}</p>}

      <div className="card" style={{ marginBottom: 16 }}>
        <h3 ref={groupsHeadingRef} tabIndex={-1} style={{ margin: '0 0 8px', fontSize: 16 }}>Groups</h3>
        {loading && groupsStatus === 'loading' ? <p className="dim small">Loading groups…</p> : groupsStatus === 'unavailable' ? (
          <p className="dim small">Groups are not available for this organization yet.</p>
        ) : (
          <>
            {groupsStatus === 'error' ? (
              <div className="row" style={{ gap: 8, alignItems: 'center', marginBottom: visibleGroups.length > 0 ? 8 : 0 }}>
                <p className="dim small" style={{ margin: 0 }}>
                  {visibleGroups.length > 0
                    ? 'Groups could not be refreshed — shown list may be outdated.'
                    : 'Groups could not be loaded — try again.'}
                </p>
                <button type="button" className="ghost small" onClick={() => loadAll({ keepLoaded: true })}>Retry</button>
              </div>
            ) : null}
            {groupsStatus === 'ok' && visibleGroups.length === 0 ? (
              <p className="dim small">No groups yet. Create a group (e.g., Engineering, Finance, Leadership) to grant Space access once for everyone on the team.</p>
            ) : visibleGroups.length > 0 ? (
              <ul className="adv-list">
                {visibleGroups.map((g) => (
                  <li
                    key={g.group_id}
                    ref={(el) => {
                      if (el) groupRowRefs.current.set(g.group_id, el)
                      else groupRowRefs.current.delete(g.group_id)
                    }}
                    className="adv-list-row"
                  >
                    <div>
                      <strong>{g.name}</strong> <code>{g.group_id}</code>
                      <span className="badge">{g.member_count ?? 0} members</span>
                      {g.description && <p className="dim small">{g.description}</p>}
                    </div>
                    <button
                      ref={(el) => {
                        if (el) deleteGroupBtnRefs.current.set(g.group_id, el)
                        else deleteGroupBtnRefs.current.delete(g.group_id)
                      }}
                      type="button"
                      className="ghost small"
                      disabled={isBusy}
                      onClick={() => deleteGroup(g.group_id)}
                    >
                      Delete
                    </button>
                  </li>
                ))}
              </ul>
            ) : null}

            <form className="perm-line" onSubmit={createGroup} style={{ marginTop: 10 }}>
              <label>
                <span className="dim small">Group name</span>
                <input
                  placeholder="Engineering"
                  value={newGroupName}
                  disabled={isBusy}
                  onChange={(e) => setNewGroupName(e.target.value)}
                />
              </label>
              <label>
                <span className="dim small">Description</span>
                <input
                  placeholder="Optional description"
                  value={newGroupDesc}
                  disabled={isBusy}
                  onChange={(e) => setNewGroupDesc(e.target.value)}
                />
              </label>
              <button type="submit" className="small" disabled={isBusy || !newGroupName.trim()}>
                + Create group
              </button>
            </form>

            {visibleGroups.length > 0 && activeMembers.length > 0 && (
              <form className="perm-line" onSubmit={addMemberToGroup} style={{ marginTop: 10 }}>
                <label>
                  <span className="dim small">Assign member to group</span>
                  <select
                    aria-label="Target group"
                    value={effectiveGroupForMember}
                    disabled={isBusy}
                    onChange={(e) => setSelectedGroupForMember(e.target.value)}
                  >
                    <option value="">Choose group…</option>
                    {visibleGroups.map((g) => <option key={g.group_id} value={g.group_id}>{g.name}</option>)}
                  </select>
                </label>
                <label>
                  <span className="dim small">Member</span>
                  <select
                    aria-label="Member to add to group"
                    value={effectiveMemberToAdd}
                    disabled={isBusy}
                    onChange={(e) => setMemberToAdd(e.target.value)}
                  >
                    <option value="">Choose member…</option>
                    {activeMembers.map((m) => (
                      <option key={m.user_id} value={m.user_id}>{m.email || m.user_id}</option>
                    ))}
                  </select>
                </label>
                <button
                  type="submit"
                  className="ghost small"
                  disabled={isBusy || groupsStatus !== 'ok' || !effectiveGroupForMember || !effectiveMemberToAdd}
                >
                  Add to group
                </button>
              </form>
            )}
          </>
        )}
      </div>

      <div className="card">
        <div className="row" style={{ marginBottom: 10 }}>
          <div>
            <h3 style={{ margin: 0, fontSize: 16 }}>Permission Matrix (People &amp; Groups)</h3>
            <p className="dim small">Configure Read, Write, Delete, and Share (Internal / External) permissions across Graphs, Spaces, and Raw Sources.</p>
          </div>
          {principalOptions.length > 0 && (
            <label className="small" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <span className="dim">Editing</span>
              <select
                aria-label="Select person or group"
                value={activePrincipal?.key || ''}
                disabled={isBusy || Boolean(configLoading) || Boolean(configError)}
                onChange={(e) => {
                  if (!isBusy && !busyRef.current) setSelectedPrincipalKey(e.target.value)
                }}
              >
                {principalOptions.map((p) => (
                  <option key={p.key} value={p.key}>{p.label}</option>
                ))}
              </select>
            </label>
          )}
        </div>

        {configError ? (
          <div>
            <p className="error" role="alert">
              Spaces configuration failed to refresh ({configError}) — retry before editing Space permissions.
            </p>
            {typeof onReloadConfig === 'function' && (
              <button type="button" className="ghost small" onClick={onReloadConfig}>Retry</button>
            )}
          </div>
        ) : configLoading ? (
          <p className="dim small">Refreshing Spaces configuration…</p>
        ) : grantsStatus === 'unavailable' ? (
          <p className="dim small">Space permissions are not available for this organization yet.</p>
        ) : grantsStatus === 'error' ? (
          <div>
            <p className="error" role="alert">Couldn&apos;t load existing Space grants — refresh before editing Space permissions.</p>
            <button type="button" className="ghost small" onClick={() => loadAll({ keepLoaded: true })}>Retry</button>
          </div>
        ) : !activePrincipal ? (
          <p className="dim small">Invite a member or create a group above to assign Space permissions.</p>
        ) : grantsStatus === 'loading' ? (
          <p className="dim small">Loading Space permissions…</p>
        ) : graphsStatus === 'error' ? (
          <p className="error" role="alert">Couldn&apos;t load graphs — retry loading graphs before editing Space permissions.</p>
        ) : graphsStatus === 'denied' ? (
          <p className="dim small">Graph list is only visible to members.</p>
        ) : graphsStatus === 'loading' ? (
          <p className="dim small">Loading graphs…</p>
        ) : activeGraphs.length === 0 ? (
          <p className="dim small">No active graphs available yet. Create a graph under Graphs &amp; Spaces before assigning Space permissions here.</p>
        ) : spaces.length === 0 ? (
          <p className="dim small">No Spaces configured yet. Create a Space under Graphs &amp; Spaces before assigning Space permissions here.</p>
        ) : draftMatrix && (
          <>
            <PermissionMatrix
              value={draftMatrix}
              onChange={(next) => {
                if (!selectedPrincipalKey && activePrincipalKey) {
                  setSelectedPrincipalKey(activePrincipalKey)
                }
                setDraftMatrix(next)
              }}
              graphs={activeGraphs}
              spacesByGraph={spacesByGraph}
              advanced
              allowAllGraphs={false}
              disabled={isBusy}
              ariaLabel={`Space permissions for ${activePrincipal.label}`}
              idPrefix="pg-matrix"
            />
            <div style={{ marginTop: 10 }}>
              <button type="button" className="small" disabled={isBusy} onClick={saveMatrixGrants}>
                {isBusy ? 'Saving…' : 'Save Space permissions'}
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  )
}

/**
 * 3. Organization & Member-Connected Agents Directory + Admin Kill-Switch
 *    + Public Read Endpoints (inside Agents & Keys on Team/Enterprise).
 */
export function OrgAgentsDirectoryPanel({
  permRequest,
  orgId,
  graphs = [],
  graphsStatus = 'ok',
  selectedGraphId = '',
  onSelectGraph = null,
  spaces = [],
  deletedSpaceIds = null,
  endpoints = [],
  issued,
  setIssued,
  mutateConfig,
  version = 0,
  configLoading = false,
  configError = '',
  onReloadConfig = null,
  pendingOrgAgentIds = null,
  orgAgentStatusOverrides = null,
  orgAgentsVersion = 0,
  orgAgentFeedback = null,
  runOrgAgentAction = null,
  onClearOrgAgentFeedback = null,
  startOrgAgentsRead = null,
  reconcileOrgAgentsRead = null,
  pendingRevokeEndpointIds = null,
  creatingPublicEndpoint = false,
  endpointFeedback = null,
  onClearEndpointFeedback = null,
}) {
  const [agents, setAgents] = useState([])
  const [loading, setLoading] = useState(true)
  const [loadStatus, setLoadStatus] = useState('loading')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busyAgentIds, setBusyAgentIds] = useState(() => new Set())
  const busyAgentIdsRef = useRef(new Set())
  const [selectedPubSpaces, setSelectedPubSpaces] = useState([])
  const [pubGraphId, setPubGraphId] = useState(selectedGraphId || '')
  const [pubSlug, setPubSlug] = useState('')
  const [pubLabel, setPubLabel] = useState('')
  const [pubBusy, setPubBusy] = useState(false)
  const [confirmRevokeEndpointId, setConfirmRevokeEndpointId] = useState(null)
  const [revokingEndpointIds, setRevokingEndpointIds] = useState(() => new Set())
  const revokingIdsRef = useRef(new Set())
  const endpointRowRefs = useRef(new Map())
  const revokeEndpointBtnRefs = useRef(new Map())
  const revokeEndpointCancelBtnRefs = useRef(new Map())
  const endpointsHeadingRef = useRef(null)
  const pendingEndpointFocusRef = useRef(null)
  const orgAgentsHeadingRef = useRef(null)
  const orgAgentRowRefs = useRef(new Map())
  const orgAgentDisableBtnRefs = useRef(new Map())
  const orgAgentRevokeBtnRefs = useRef(new Map())
  const pendingOrgAgentFocusRef = useRef(null)
  const revokedOrgAgentIdsRef = useRef(new Set())
  const reqRef = useRef(permRequest)
  reqRef.current = permRequest

  function isFocusOwnedByEndpointOrLost(keyId) {
    if (typeof document === 'undefined') return false
    const active = document.activeElement
    if (!active || active === document.body || active === document.documentElement) return true
    const rowEl = endpointRowRefs.current.get(keyId)
    return Boolean(rowEl && rowEl.contains(active))
  }

  function isFocusOwnedByOrgAgentOrLost(agentId) {
    if (typeof document === 'undefined') return false
    const active = document.activeElement
    if (!active || active === document.body || active === document.documentElement) return true
    const rowEl = orgAgentRowRefs.current.get(agentId)
    return Boolean(rowEl && rowEl.contains(active))
  }

  useEffect(() => {
    if (selectedGraphId) setPubGraphId(selectedGraphId)
  }, [selectedGraphId])
  const mountedRef = useRef(true)
  const reqSeqRef = useRef(0)
  const activeOrgRef = useRef(orgId)
  activeOrgRef.current = orgId
  const orgAgentsVersionRef = useRef(orgAgentsVersion || 0)
  orgAgentsVersionRef.current = orgAgentsVersion || 0
  const lastOrgAgentsVersionRef = useRef(orgAgentsVersion || 0)

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  const prevOrgIdRef = useRef(orgId)
  useEffect(() => {
    if (prevOrgIdRef.current === orgId) return
    prevOrgIdRef.current = orgId
    lastOrgAgentsVersionRef.current = orgAgentsVersionRef.current
    setAgents([])
    setLoadStatus('loading')
    setSelectedPubSpaces([])
    setPubSlug('')
    setPubLabel('')
    setConfirmRevokeEndpointId(null)
    revokingIdsRef.current = new Set()
    setRevokingEndpointIds(new Set())
    revokedOrgAgentIdsRef.current = new Set()
    pendingOrgAgentFocusRef.current = null
    setError('')
    setNotice('')
  }, [orgId])

  const loadAgents = useCallback(async () => {
    if (!orgId || typeof reqRef.current !== 'function') return
    const seq = ++reqSeqRef.current
    const targetOrg = orgId
    const readStartedAt = typeof startOrgAgentsRead === 'function' ? startOrgAgentsRead() : 0
    setLoading(true); setLoadStatus('loading'); setError('')
    try {
      const data = await reqRef.current(PERM_ROOT + 'agents' + qs({ org_id: targetOrg }))
      if (!mountedRef.current || reqSeqRef.current !== seq || activeOrgRef.current !== targetOrg) return
      const fetched = Array.isArray(data?.agents) ? data.agents : []
      for (const row of fetched) {
        if (row?.agent_id && row.status === 'revoked') {
          revokedOrgAgentIdsRef.current.add(row.agent_id)
        }
      }
      if (readStartedAt > 0) reconcileOrgAgentsRead?.(targetOrg, readStartedAt, fetched)
      const reconciled = fetched.map((row) => (
        row?.agent_id && revokedOrgAgentIdsRef.current.has(row.agent_id)
          ? { ...row, status: 'revoked' }
          : row
      ))
      setAgents(reconciled)
      setLoadStatus('ok')
    } catch (ex) {
      if (!mountedRef.current || reqSeqRef.current !== seq || activeOrgRef.current !== targetOrg) return
      if (isEndpointUnsupported(ex)) {
        setAgents([])
        setLoadStatus('unavailable')
      } else {
        setLoadStatus('error')
        setError(ex?.message || 'Could not load organization agents.')
      }
    } finally {
      if (mountedRef.current && reqSeqRef.current === seq && activeOrgRef.current === targetOrg) {
        setLoading(false)
      }
    }
  }, [orgId, startOrgAgentsRead, reconcileOrgAgentsRead])

  useEffect(() => { loadAgents() }, [loadAgents, version])

  useEffect(() => {
    const nextVer = orgAgentsVersion || 0
    if (nextVer > lastOrgAgentsVersionRef.current) {
      lastOrgAgentsVersionRef.current = nextVer
      loadAgents()
    }
  }, [orgAgentsVersion, loadAgents])

  async function killSwitch(agent, action) {
    const agentId = agent?.agent_id
    if (!agentId || busyAgentIdsRef.current.has(agentId) || pendingOrgAgentIds?.has(agentId)) return
    const targetOrg = orgId
    const curIdx = agents.findIndex((row) => row.agent_id === agentId)
    const neighborIds = [
      ...agents.slice(curIdx + 1).map((row) => row.agent_id),
      ...agents.slice(0, Math.max(0, curIdx)).reverse().map((row) => row.agent_id),
    ]
    onClearOrgAgentFeedback?.(agentId)
    if (typeof runOrgAgentAction === 'function') {
      setError(''); setNotice('')
      const out = await runOrgAgentAction({
        targetOrg,
        agentId,
        agentName: agent.name || agentId,
        action,
      })
      if (mountedRef.current && activeOrgRef.current === targetOrg) {
        if (out?.ok) {
          if (out.status === 'revoked') revokedOrgAgentIdsRef.current.add(agentId)
          if (isFocusOwnedByOrgAgentOrLost(agentId)) {
            pendingOrgAgentFocusRef.current = { kind: 'done', agentId, action, neighborIds }
          }
          reqSeqRef.current += 1
          setAgents((prev) => prev.map((row) => (
            row.agent_id === agentId ? { ...row, status: out.status } : row
          )))
        } else if (!out?.duplicate && isFocusOwnedByOrgAgentOrLost(agentId)) {
          pendingOrgAgentFocusRef.current = { kind: 'failed', agentId, action }
        }
      }
      return
    }
    const nextBusy = new Set(busyAgentIdsRef.current)
    nextBusy.add(agentId)
    busyAgentIdsRef.current = nextBusy
    setBusyAgentIds(nextBusy)
    setError(''); setNotice('')
    try {
      const res = await reqRef.current(PERM_ROOT + `agents/${encodeURIComponent(agentId)}/${action}`, {
        method: 'POST',
        body: JSON.stringify({ org_id: targetOrg }),
      })
      if (!mountedRef.current || activeOrgRef.current !== targetOrg) return
      const nextStatus = res?.status || (action === 'disable' ? 'disabled' : 'revoked')
      if (nextStatus === 'revoked') revokedOrgAgentIdsRef.current.add(agentId)
      if (isFocusOwnedByOrgAgentOrLost(agentId)) {
        pendingOrgAgentFocusRef.current = { kind: 'done', agentId, action, neighborIds }
      }
      reqSeqRef.current += 1
      setAgents((prev) => prev.map((row) => (
        row.agent_id === agentId ? { ...row, status: nextStatus } : row
      )))
      setNotice(
        action === 'disable'
          ? `Disabled agent "${agent.name || agentId}" immediately (policy epoch bumped).`
          : `Revoked agent "${agent.name || agentId}" permanently (policy epoch bumped).`,
      )
      await loadAgents()
    } catch (ex) {
      if (mountedRef.current && activeOrgRef.current === targetOrg) {
        if (isFocusOwnedByOrgAgentOrLost(agentId)) {
          pendingOrgAgentFocusRef.current = { kind: 'failed', agentId, action }
        }
        setError(ex?.message || `Could not ${action} agent.`)
      }
    } finally {
      if (busyAgentIdsRef.current.has(agentId)) {
        const after = new Set(busyAgentIdsRef.current)
        after.delete(agentId)
        busyAgentIdsRef.current = after
        if (mountedRef.current) setBusyAgentIds(after)
      }
    }
  }

  useEffect(() => {
    const intent = pendingOrgAgentFocusRef.current
    if (!intent) return
    const focusIfReady = (el) => {
      if (el && !el.disabled && typeof el.focus === 'function') {
        pendingOrgAgentFocusRef.current = null
        el.focus()
        return true
      }
      return false
    }
    const targetRow = agents.find((row) => row.agent_id === intent.agentId)
    const overrideEntry = orgAgentStatusOverrides && orgAgentStatusOverrides[intent.agentId]
    const overrideStatus = overrideEntry && typeof overrideEntry === 'object' ? overrideEntry.status : overrideEntry
    const effectiveStatus = overrideStatus || targetRow?.status || (targetRow ? 'active' : 'revoked')
    const targetBusy = busyAgentIds.has(intent.agentId) || Boolean(pendingOrgAgentIds?.has(intent.agentId))
    if (intent.kind === 'done') {
      const buttonRemoved = intent.action === 'disable'
        ? (effectiveStatus === 'disabled' || effectiveStatus === 'revoked')
        : (effectiveStatus === 'revoked' || !targetRow)
      if (!buttonRemoved) return
      if (!isFocusOwnedByOrgAgentOrLost(intent.agentId)) {
        pendingOrgAgentFocusRef.current = null
        return
      }
      if (intent.action === 'disable' && effectiveStatus === 'disabled' && targetRow) {
        const revokeBtn = orgAgentRevokeBtnRefs.current.get(intent.agentId)
        if (revokeBtn) {
          focusIfReady(revokeBtn)
          return
        }
        if (targetBusy) return
      }
      const candidateOrder = [
        ...(Array.isArray(intent.neighborIds) ? intent.neighborIds : []),
        ...agents.map((row) => row.agent_id),
      ]
      for (const candidateId of candidateOrder) {
        if (candidateId === intent.agentId) continue
        const btn = orgAgentDisableBtnRefs.current.get(candidateId)
          || orgAgentRevokeBtnRefs.current.get(candidateId)
        if (btn && !btn.disabled) {
          focusIfReady(btn)
          return
        }
      }
      focusIfReady(orgAgentsHeadingRef.current)
    } else if (intent.kind === 'failed') {
      if (!isFocusOwnedByOrgAgentOrLost(intent.agentId)) {
        pendingOrgAgentFocusRef.current = null
        return
      }
      const btn = intent.action === 'disable'
        ? orgAgentDisableBtnRefs.current.get(intent.agentId)
        : orgAgentRevokeBtnRefs.current.get(intent.agentId)
      if (btn) {
        focusIfReady(btn)
      } else if (!targetBusy) {
        focusIfReady(orgAgentsHeadingRef.current)
      }
    }
  }, [agents, orgAgentStatusOverrides, busyAgentIds, pendingOrgAgentIds])

  const safeSpaces = spaces.filter(isPublicPublishableSpace)
  const validSelectedPubSpaces = selectedPubSpaces.filter((sid) => safeSpaces.some((s) => s.scope_id === sid))
  const activeEndpoints = (endpoints || []).filter((ep) => !ep.revoked_at)

  useEffect(() => {
    if (confirmRevokeEndpointId && !activeEndpoints.some((ep) => ep.key_id === confirmRevokeEndpointId)) {
      setConfirmRevokeEndpointId(null)
    }
  }, [activeEndpoints, confirmRevokeEndpointId])

  useEffect(() => {
    if (!issued || configLoading || configError) return
    const issuedScopes = Array.isArray(issued.allowed_scope_ids) ? issued.allowed_scope_ids : []
    const lostAllSpaces = Boolean(
      issuedScopes.length > 0
      && deletedSpaceIds
      && deletedSpaceIds.size > 0
      && issuedScopes.every((sid) => deletedSpaceIds.has(sid)),
    )
    if (lostAllSpaces) {
      setIssued?.(null)
      setNotice('')
      onClearEndpointFeedback?.('create')
    }
  }, [issued, deletedSpaceIds, configLoading, configError, setIssued, onClearEndpointFeedback])

  useEffect(() => {
    const intent = pendingEndpointFocusRef.current
    if (!intent) return
    const focusIfReady = (el) => {
      if (el && !el.disabled && typeof el.focus === 'function') {
        pendingEndpointFocusRef.current = null
        el.focus()
        return true
      }
      return false
    }
    if (intent.kind === 'open' && confirmRevokeEndpointId === intent.keyId) {
      focusIfReady(revokeEndpointCancelBtnRefs.current.get(intent.keyId))
    } else if (intent.kind === 'cancel' && confirmRevokeEndpointId !== intent.keyId) {
      focusIfReady(revokeEndpointBtnRefs.current.get(intent.keyId))
    } else if (intent.kind === 'done' && !activeEndpoints.some((ep) => ep.key_id === intent.keyId)) {
      if (!isFocusOwnedByEndpointOrLost(intent.keyId)) {
        pendingEndpointFocusRef.current = null
        return
      }
      const nextBtn = intent.nextKeyId ? revokeEndpointBtnRefs.current.get(intent.nextKeyId) : null
      if (nextBtn) {
        focusIfReady(nextBtn)
      } else {
        focusIfReady(endpointsHeadingRef.current)
      }
    } else if (intent.kind === 'failed') {
      if (!isFocusOwnedByEndpointOrLost(intent.keyId)) {
        pendingEndpointFocusRef.current = null
        return
      }
      const btn = revokeEndpointBtnRefs.current.get(intent.keyId)
      if (btn) {
        focusIfReady(btn)
      } else if (!activeEndpoints.some((ep) => ep.key_id === intent.keyId)) {
        focusIfReady(endpointsHeadingRef.current)
      }
    } else if (intent.kind === 'dismiss-issued' && !issued) {
      const active = typeof document !== 'undefined' ? document.activeElement : null
      if (!active || active === document.body || active === document.documentElement) {
        focusIfReady(endpointsHeadingRef.current)
      } else {
        pendingEndpointFocusRef.current = null
      }
    }
  }, [confirmRevokeEndpointId, activeEndpoints, revokingEndpointIds, pendingRevokeEndpointIds, issued])
  const availableGraphs = selectorGraphs(graphs)
  const effectivePubGraphId = (
    availableGraphs.some((g) => g.graph_id === pubGraphId)
      ? pubGraphId
      : (availableGraphs.some((g) => g.graph_id === selectedGraphId)
        ? selectedGraphId
        : (availableGraphs[0]?.graph_id || 'default'))
  )
  const prevPubGraphRef = useRef(effectivePubGraphId)
  useEffect(() => {
    if (prevPubGraphRef.current !== effectivePubGraphId) {
      prevPubGraphRef.current = effectivePubGraphId
      setSelectedPubSpaces([])
    }
  }, [effectivePubGraphId])

  const pubFormDisabled = pubBusy || Boolean(creatingPublicEndpoint) || Boolean(configLoading)
  const sharedNotice = (() => {
    const agentNotice = orgAgentFeedback?.notice || ''
    const epNotice = endpointFeedback?.notice || ''
    if (agentNotice && epNotice) {
      return (endpointFeedback?.noticeSeq || 0) >= (orgAgentFeedback?.noticeSeq || 0)
        ? epNotice
        : agentNotice
    }
    return agentNotice || epNotice
  })()
  const effectiveNotice = notice || sharedNotice
  const effectiveError = [error, orgAgentFeedback?.error, endpointFeedback?.error]
    .filter(Boolean)
    .filter((msg, idx, arr) => arr.indexOf(msg) === idx)
    .join(' ')

  async function createPublicEndpoint(e) {
    e.preventDefault()
    if (configError || configLoading) {
      setError('Spaces configuration must finish refreshing before creating a public endpoint.')
      setNotice('')
      return
    }
    if (graphsStatus !== 'ok' || availableGraphs.length === 0) {
      setError('Graphs must finish loading before creating a public endpoint.')
      setNotice('')
      return
    }
    const validSelectedSpaces = selectedPubSpaces.filter((sid) => safeSpaces.some((s) => s.scope_id === sid))
    if (!validSelectedSpaces.length || issued || pubBusy || creatingPublicEndpoint) return
    const slug = String(pubSlug || '').trim().toLowerCase()
    const label = String(pubLabel || '').trim()
    if (!slug || !label) return
    onClearEndpointFeedback?.('create')
    setPubBusy(true); setError(''); setNotice('')
    try {
      const res = await mutateConfig('public-endpoints', {
        public_slug: slug,
        label,
        graph_id: effectivePubGraphId,
        allowed_scope_ids: validSelectedSpaces,
      }, 'POST')
      const key = revealablePlaintext(res?.api_key)
      if (key) {
        setIssued?.({
          api_key: key,
          slug: res?.public_slug || slug,
          key_id: res?.key_id || null,
          allowed_scope_ids: validSelectedSpaces,
        })
      }
      if (mountedRef.current) {
        setPubSlug('')
        setPubLabel('')
        setSelectedPubSpaces([])
        if (key) {
          if (!endpointFeedback) setNotice(`Public endpoint "${slug}" created.`)
        } else {
          setNotice('')
          if (!endpointFeedback) setError(BLANK_ENDPOINT_KEY_ERROR)
        }
      }
    } catch (ex) {
      if (mountedRef.current && !endpointFeedback) {
        setError(ex?.message || 'Could not create public endpoint.')
      }
    } finally {
      if (mountedRef.current) setPubBusy(false)
    }
  }

  async function revokePublicEndpoint(ep) {
    if (!ep?.key_id || revokingIdsRef.current.has(ep.key_id) || pendingRevokeEndpointIds?.has(ep.key_id)) return
    const keyId = ep.key_id
    const curIdx = activeEndpoints.findIndex((item) => item.key_id === keyId)
    const remaining = activeEndpoints.filter((item) => item.key_id !== keyId)
    const nextEp = remaining[curIdx] || remaining[curIdx - 1] || remaining[0] || null
    setConfirmRevokeEndpointId((cur) => (cur === keyId ? null : cur))
    revokingIdsRef.current.add(keyId)
    setRevokingEndpointIds((prev) => {
      const next = new Set(prev)
      next.add(keyId)
      return next
    })
    onClearEndpointFeedback?.(`revoke:${keyId}`)
    setError(''); setNotice('')
    try {
      await mutateConfig(`public-endpoints/${encodeURIComponent(keyId)}`, undefined, 'DELETE')
      setIssued?.((cur) => (
        cur && (
          (cur.key_id && cur.key_id === keyId)
          || (!cur.key_id && cur.slug && cur.slug === ep.public_slug)
        )
          ? null
          : cur
      ))
      if (mountedRef.current) {
        if (isFocusOwnedByEndpointOrLost(keyId)) {
          pendingEndpointFocusRef.current = {
            kind: 'done',
            keyId,
            nextKeyId: nextEp?.key_id || null,
          }
        }
        if (!endpointFeedback) {
          setNotice(`Public endpoint "${ep.public_slug || ep.label || keyId}" revoked.`)
        }
      }
    } catch (ex) {
      if (mountedRef.current) {
        if (isFocusOwnedByEndpointOrLost(keyId)) {
          pendingEndpointFocusRef.current = {
            kind: 'failed',
            keyId,
          }
        }
        if (!endpointFeedback) {
          setError(ex?.message || 'Could not revoke public endpoint.')
        }
      }
    } finally {
      revokingIdsRef.current.delete(keyId)
      if (mountedRef.current) {
        setRevokingEndpointIds((prev) => {
          if (!prev.has(keyId)) return prev
          const next = new Set(prev)
          next.delete(keyId)
          return next
        })
      }
    }
  }

  return (
    <div className="adv-agents-wrap" style={{ marginTop: 20 }}>
      {effectiveNotice && <p className="live small" role="status" style={{ marginBottom: 8 }}>{effectiveNotice}</p>}
      {effectiveError && <p className="error" role="alert" style={{ marginBottom: 8 }}>{effectiveError}</p>}

      <div className="card" style={{ marginBottom: 16 }}>
        <div className="row" style={{ marginBottom: 8 }}>
          <div>
            <h3 ref={orgAgentsHeadingRef} tabIndex={-1} style={{ margin: 0, fontSize: 16 }}>Organization &amp; Member-Connected Agents</h3>
            <p className="dim small">Directory of registered agents across this Organization with immediate Admin Kill-Switch controls.</p>
          </div>
          <button type="button" className="ghost small" onClick={loadAgents} disabled={loading}>Refresh</button>
        </div>

        {loading && agents.length === 0 ? <p className="dim small">Loading agents…</p> : loadStatus === 'unavailable' ? (
          <p className="dim small">Organization agent directory is unavailable for this organization.</p>
        ) : loadStatus === 'error' && agents.length === 0 ? (
          <p className="dim small">Organization agents could not be loaded — click Refresh to try again.</p>
        ) : agents.length === 0 ? (
          <p className="dim small">No registered agents in this Organization yet.</p>
        ) : (
          <ul className="adv-list">
            {agents.map((a) => {
              const overrideEntry = orgAgentStatusOverrides && orgAgentStatusOverrides[a.agent_id]
              const overrideStatus = overrideEntry && typeof overrideEntry === 'object' ? overrideEntry.status : overrideEntry
              const effectiveStatus = overrideStatus || a.status || 'active'
              const busy = busyAgentIds.has(a.agent_id) || Boolean(pendingOrgAgentIds?.has(a.agent_id))
              const isInactive = effectiveStatus === 'disabled' || effectiveStatus === 'revoked'
              return (
                <li
                  key={a.agent_id}
                  ref={(el) => {
                    if (el) orgAgentRowRefs.current.set(a.agent_id, el)
                    else orgAgentRowRefs.current.delete(a.agent_id)
                  }}
                  className="adv-list-row"
                  data-org-agent={a.agent_id}
                >
                  <div>
                    <strong>{a.name || a.agent_id}</strong> <code>{a.agent_id}</code>
                    {a.harness && <span className="badge">{a.harness}</span>}
                    <span className={`ca-status-pill ${isInactive ? 'paused' : 'active'}`}>
                      {effectiveStatus}
                    </span>
                    {a.owner_user_id && <p className="dim small">Owner: <code>{a.owner_user_id}</code></p>}
                  </div>
                  <div className="adv-row-actions">
                    {effectiveStatus !== 'disabled' && effectiveStatus !== 'revoked' && (
                      <button
                        ref={(el) => {
                          if (el) orgAgentDisableBtnRefs.current.set(a.agent_id, el)
                          else orgAgentDisableBtnRefs.current.delete(a.agent_id)
                        }}
                        type="button"
                        className="ghost small"
                        disabled={busy}
                        onClick={() => killSwitch(a, 'disable')}
                      >
                        Disable (Kill-Switch)
                      </button>
                    )}
                    {effectiveStatus !== 'revoked' && (
                      <button
                        ref={(el) => {
                          if (el) orgAgentRevokeBtnRefs.current.set(a.agent_id, el)
                          else orgAgentRevokeBtnRefs.current.delete(a.agent_id)
                        }}
                        type="button"
                        className="ghost small"
                        style={{ color: 'var(--red, #f87171)' }}
                        disabled={busy}
                        onClick={() => killSwitch(a, 'revoke')}
                      >
                        Revoke
                      </button>
                    )}
                  </div>
                </li>
              )
            })}
          </ul>
        )}
      </div>

      <div className="card">
        <h3 ref={endpointsHeadingRef} tabIndex={-1} style={{ margin: '0 0 6px', fontSize: 16 }}>Public Read Endpoints</h3>
        <p className="dim small" style={{ marginBottom: 10 }}>
          Publish non-sensitive Public API Safe Spaces as read-only endpoints while Enforce mode is active.
        </p>
        {issued && (
          <div className="perm-key" style={{ marginBottom: 12 }}>
            <strong>One-time Public API key ({issued.slug})</strong>
            <code>{issued.api_key}</code>
            <button
              type="button"
              className="ghost small"
              onClick={() => {
                pendingEndpointFocusRef.current = { kind: 'dismiss-issued' }
                setIssued?.(null)
              }}
            >
              I’ve saved the key
            </button>
          </div>
        )}
        {activeEndpoints.length === 0 ? (
          <p className="dim small">No active public read endpoints.</p>
        ) : (
          <ul className="adv-list">
            {activeEndpoints.map((ep) => {
              const revoking = revokingEndpointIds.has(ep.key_id) || Boolean(pendingRevokeEndpointIds?.has(ep.key_id))
              return (
                <li
                  key={ep.key_id}
                  ref={(el) => {
                    if (el) endpointRowRefs.current.set(ep.key_id, el)
                    else endpointRowRefs.current.delete(ep.key_id)
                  }}
                  className="adv-list-row"
                >
                  <div>
                    <strong>{ep.label}</strong> <code>{ep.public_slug}</code>
                    <p className="dim small">{ep.graph_id || 'Default graph'} · {(ep.allowed_scope_ids || []).join(', ')}</p>
                    <code className="small">{ep.query_url}</code>
                  </div>
                  {confirmRevokeEndpointId === ep.key_id && !revoking ? (
                    <span className="ca-inline-confirm">
                      <span className="small">Revoke {ep.label || ep.public_slug}?</span>
                      <button
                        type="button"
                        className="small danger"
                        disabled={revoking}
                        onClick={() => revokePublicEndpoint(ep)}
                      >
                        Confirm revoke
                      </button>
                      <button
                        ref={(el) => {
                          if (el) revokeEndpointCancelBtnRefs.current.set(ep.key_id, el)
                          else revokeEndpointCancelBtnRefs.current.delete(ep.key_id)
                        }}
                        type="button"
                        className="ghost small"
                        disabled={revoking}
                        onClick={() => {
                          pendingEndpointFocusRef.current = { kind: 'cancel', keyId: ep.key_id }
                          setConfirmRevokeEndpointId(null)
                        }}
                      >
                        Cancel
                      </button>
                    </span>
                  ) : (
                    <button
                      ref={(el) => {
                        if (el) revokeEndpointBtnRefs.current.set(ep.key_id, el)
                        else revokeEndpointBtnRefs.current.delete(ep.key_id)
                      }}
                      type="button"
                      className="ghost small"
                      disabled={revoking}
                      onClick={() => {
                        pendingEndpointFocusRef.current = { kind: 'open', keyId: ep.key_id }
                        setConfirmRevokeEndpointId(ep.key_id)
                      }}
                    >
                      {revoking ? 'Revoking…' : 'Revoke'}
                    </button>
                  )}
                </li>
              )
            })}
          </ul>
        )}

        {configError ? (
          <div style={{ marginTop: 12 }}>
            <p className="error" role="alert">
              Spaces configuration failed to refresh ({configError}) — retry before creating a public endpoint.
            </p>
            {typeof onReloadConfig === 'function' && (
              <button type="button" className="ghost small" onClick={onReloadConfig}>Retry</button>
            )}
          </div>
        ) : safeSpaces.length > 0 && (
          graphsStatus === 'error' ? (
            <p className="error" role="alert" style={{ marginTop: 12 }}>
              Couldn&apos;t load graphs — retry loading graphs before creating a public endpoint.
            </p>
          ) : graphsStatus === 'loading' ? (
            <p className="dim small" style={{ marginTop: 12 }}>Loading graphs…</p>
          ) : graphsStatus === 'denied' ? (
            <p className="dim small" style={{ marginTop: 12 }}>Graph list is only visible to members.</p>
          ) : availableGraphs.length === 0 ? (
            <p className="dim small" style={{ marginTop: 12 }}>
              Create an active graph under Graphs &amp; Spaces before creating a public endpoint.
            </p>
          ) : (
            <form onSubmit={createPublicEndpoint} style={{ marginTop: 12 }}>
              <div className="perm-line" style={{ marginBottom: 8 }}>
                {safeSpaces.map((s) => (
                  <label key={s.scope_id} className="perm-check">
                    <input
                      type="checkbox"
                      disabled={pubFormDisabled}
                      checked={selectedPubSpaces.includes(s.scope_id)}
                      onChange={(e) => setSelectedPubSpaces((prev) => (
                        e.target.checked ? [...prev, s.scope_id] : prev.filter((x) => x !== s.scope_id)
                      ))}
                    />
                    <span className="small">{s.name || s.scope_id}</span>
                  </label>
                ))}
              </div>
              <div className="perm-line">
                <label>
                  <span className="dim small">Graph</span>
                  <select
                    aria-label="Public endpoint graph"
                    value={effectivePubGraphId}
                    disabled={pubFormDisabled}
                    onChange={(e) => {
                      setPubGraphId(e.target.value)
                      onSelectGraph?.(e.target.value)
                    }}
                  >
                    {availableGraphs.map((g) => (
                      <option key={g.graph_id} value={g.graph_id}>
                        {g.name || g.graph_id}{g.kind === 'default' && (g.name || g.graph_id) !== g.graph_id ? ' (default)' : ''}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  <span className="dim small">Public slug</span>
                  <input
                    required
                    name="slug"
                    placeholder="product"
                    pattern="[a-zA-Z0-9_\-]+"
                    disabled={pubFormDisabled}
                    value={pubSlug}
                    onChange={(e) => setPubSlug(e.target.value)}
                  />
                </label>
                <label>
                  <span className="dim small">Label</span>
                  <input
                    required
                    name="label"
                    placeholder="Public Docs API"
                    disabled={pubFormDisabled}
                    value={pubLabel}
                    onChange={(e) => setPubLabel(e.target.value)}
                  />
                </label>
                <button type="submit" className="small" disabled={!validSelectedPubSpaces.length || !!issued || pubFormDisabled}>
                  Create endpoint
                </button>
              </div>
            </form>
          )
        )}
      </div>
    </div>
  )
}

/**
 * 4. Activity sub-tab — Pending Quarantine queue + Dual-identity Audit Log +
 *    "Preview Effective Access" (User ∩ Agent) checker.
 */
export function AccessActivityPanel({
  permRequest,
  orgId,
  graphs = [],
  graphsStatus = 'ok',
  members = [],
  pendingQuarantineCount = 0,
  mutateConfig,
  version = 0,
  pendingQuarantineIds = null,
  resolvedQuarantineIds = null,
  quarantineVersion = 0,
  quarantineFeedback = null,
  onClearQuarantineFeedback = null,
  onQuarantineCountChange = null,
}) {
  const [quarantine, setQuarantine] = useState([])
  const [auditEvents, setAuditEvents] = useState([])
  const [auditFilter, setAuditFilter] = useState('')
  const [agents, setAgents] = useState([])
  const [loading, setLoading] = useState(true)
  const [quarantineStatus, setQuarantineStatus] = useState('loading')
  const [quarantineLoadedOrgId, setQuarantineLoadedOrgId] = useState('')
  const [quarantineLoadError, setQuarantineLoadError] = useState('')
  const [auditStatus, setAuditStatus] = useState('loading')
  const [auditLoadError, setAuditLoadError] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busyQuarantineIds, setBusyQuarantineIds] = useState(() => new Set())
  const busyQuarantineIdsRef = useRef(new Set())

  // Preview Effective Access (User ∩ Agent) state
  const [previewUserId, setPreviewUserId] = useState('')
  const [previewAgentId, setPreviewAgentId] = useState('')
  const [previewGraphId, setPreviewGraphId] = useState('')
  const [previewResult, setPreviewResult] = useState(null)
  const [previewBusy, setPreviewBusy] = useState(false)
  const [previewError, setPreviewError] = useState('')
  const [agentsError, setAgentsError] = useState('')

  const reqRef = useRef(permRequest)
  reqRef.current = permRequest
  const mountedRef = useRef(true)
  const reqSeqRef = useRef(0)
  const previewSeqRef = useRef(0)
  const activeOrgRef = useRef(orgId)
  activeOrgRef.current = orgId
  const resolvedQuarantineIdsRef = useRef(new Set())
  const sharedResolvedQuarantineRef = useRef(resolvedQuarantineIds)
  sharedResolvedQuarantineRef.current = resolvedQuarantineIds
  const quarantineVersionRef = useRef(quarantineVersion || 0)
  quarantineVersionRef.current = quarantineVersion || 0
  const lastQuarantineVersionRef = useRef(quarantineVersion || 0)
  const onQuarantineCountChangeRef = useRef(onQuarantineCountChange)
  onQuarantineCountChangeRef.current = onQuarantineCountChange
  const agentsRef = useRef(agents)
  agentsRef.current = agents
  const previewAgentIdRef = useRef(previewAgentId)
  previewAgentIdRef.current = previewAgentId
  const quarantineHeadingRef = useRef(null)
  const quarantineRowRefs = useRef(new Map())
  const quarantineApproveBtnRefs = useRef(new Map())
  const quarantineRejectBtnRefs = useRef(new Map())
  const pendingQuarantineFocusRef = useRef(null)

  function isFocusOwnedByQuarantineOrLost(itemKey) {
    if (typeof document === 'undefined') return false
    const active = document.activeElement
    if (!active || active === document.body || active === document.documentElement) return true
    const rowEl = quarantineRowRefs.current.get(itemKey)
    return Boolean(rowEl && rowEl.contains(active))
  }

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  useEffect(() => {
    resolvedQuarantineIdsRef.current = new Set()
    lastQuarantineVersionRef.current = quarantineVersionRef.current
    setQuarantine([])
    setAuditEvents([])
    setAgents([])
    setQuarantineStatus('loading')
    setQuarantineLoadedOrgId('')
    setQuarantineLoadError('')
    setAuditStatus('loading')
    setAuditLoadError('')
    setPreviewUserId('')
    setPreviewAgentId('')
    setPreviewGraphId('')
    setPreviewBusy(false)
    setPreviewResult(null)
    setPreviewError('')
    setAgentsError('')
    pendingQuarantineFocusRef.current = null
    setError('')
    setNotice('')
  }, [orgId])

  const activeGraphs = useMemo(() => selectorGraphs(graphs), [graphs])
  const activeMembers = useMemo(
    () => members.filter((m) => m.user_id && m.status !== 'invited'),
    [members],
  )

  useEffect(() => {
    if (activeGraphs.length === 0) {
      if (previewGraphId) setPreviewGraphId('')
      return
    }
    if (!previewGraphId || !activeGraphs.some((g) => canonicalGraphId(g) === previewGraphId)) {
      setPreviewGraphId(canonicalGraphId(activeGraphs[0]))
    }
  }, [activeGraphs, previewGraphId])

  const effectivePreviewGraphId = activeGraphs.some((g) => canonicalGraphId(g) === previewGraphId)
    ? previewGraphId
    : ''

  useEffect(() => {
    if (activeMembers.length > 0 && (!previewUserId || !activeMembers.some((m) => m.user_id === previewUserId))) {
      setPreviewUserId(activeMembers[0].user_id)
    }
  }, [activeMembers, previewUserId])

  useEffect(() => {
    if (previewAgentId && !agents.some((a) => a.agent_id === previewAgentId)) {
      setPreviewAgentId('')
    }
  }, [agents, previewAgentId])

  // Clear stale effective-access preview results whenever any selector changes
  // and invalidate any in-flight preview request targeting the previous tuple.
  useEffect(() => {
    previewSeqRef.current += 1
    setPreviewBusy(false)
    setPreviewResult(null)
    setPreviewError('')
  }, [orgId, previewUserId, previewAgentId, previewGraphId])

  const loadActivity = useCallback(async () => {
    if (!orgId || typeof reqRef.current !== 'function') return
    const seq = ++reqSeqRef.current
    const targetOrg = orgId
    setLoading(true)
    setQuarantineStatus('loading')
    setAuditStatus('loading')
    setError('')
    setQuarantineLoadError('')
    setAuditLoadError('')
    setAgentsError('')
    try {
      const [qRes, aRes, agRes] = await Promise.allSettled([
        reqRef.current(PERM_ROOT + 'quarantine' + qs({ org_id: targetOrg, status: 'pending' })),
        reqRef.current(PERM_ROOT + 'audit' + qs({ org_id: targetOrg, limit: 50, event_type: auditFilter })),
        reqRef.current(PERM_ROOT + 'agents' + qs({ org_id: targetOrg })),
      ])
      if (!mountedRef.current || reqSeqRef.current !== seq || activeOrgRef.current !== targetOrg) return
      let qUnavailable = false
      let aUnavailable = false
      if (qRes.status === 'fulfilled') {
        const serverItems = Array.isArray(qRes.value?.items) ? qRes.value.items : []
        const nextItems = serverItems.filter((item) => {
          const itemKey = String(item.quarantine_id ?? item.id)
          return !resolvedQuarantineIdsRef.current.has(itemKey)
            && !sharedResolvedQuarantineRef.current?.has(itemKey)
        })
        setQuarantine(nextItems)
        setQuarantineLoadedOrgId(targetOrg)
        setQuarantineStatus('ok')
        setQuarantineLoadError('')
        onQuarantineCountChangeRef.current?.(
          targetOrg,
          nextItems.length,
          nextItems.map((item) => String(item.quarantine_id ?? item.id)),
        )
      } else {
        const ex = qRes.reason
        setQuarantine([])
        setQuarantineLoadedOrgId('')
        if (isEndpointUnsupported(ex)) {
          qUnavailable = true
          setQuarantineStatus('unavailable')
        } else {
          setQuarantineStatus('error')
          setQuarantineLoadError(ex?.message || 'Could not load pending quarantined writes.')
        }
      }
      if (aRes.status === 'fulfilled') {
        setAuditEvents(Array.isArray(aRes.value?.events) ? aRes.value.events : [])
        setAuditStatus('ok')
        setAuditLoadError('')
      } else {
        const ex = aRes.reason
        setAuditEvents([])
        if (isEndpointUnsupported(ex)) {
          aUnavailable = true
          setAuditStatus('unavailable')
        } else {
          setAuditStatus('error')
          setAuditLoadError(ex?.message || 'Could not load audit log.')
        }
      }
      if (qUnavailable && aUnavailable) {
        setError('Access activity (quarantine queue and audit log) is unavailable for this organization.')
      } else if (qUnavailable) {
        setQuarantineLoadError('Pending quarantine queue is unavailable for this organization.')
      } else if (aUnavailable) {
        setAuditLoadError('Audit log is unavailable for this organization.')
      }
      if (agRes.status === 'fulfilled') {
        setAgents(Array.isArray(agRes.value?.agents) ? agRes.value.agents : [])
        setAgentsError('')
      } else {
        const err = agRes.reason
        if (isEndpointUnsupported(err)) {
          setAgentsError(
            agentsRef.current.length > 0 || previewAgentIdRef.current
              ? 'Organization agent directory is unavailable — previously loaded agent selection may be outdated.'
              : 'Organization agent directory is unavailable for this organization.',
          )
        } else {
          setAgentsError(err?.message || 'Could not refresh organization agents.')
        }
      }
    } finally {
      if (mountedRef.current && reqSeqRef.current === seq && activeOrgRef.current === targetOrg) {
        setLoading(false)
      }
    }
  }, [orgId, auditFilter])

  useEffect(() => {
    lastQuarantineVersionRef.current = quarantineVersion || 0
    loadActivity()
  }, [loadActivity, version, quarantineVersion])

  const visibleQuarantine = useMemo(
    () => (resolvedQuarantineIds && resolvedQuarantineIds.size > 0
      ? quarantine.filter((item) => !resolvedQuarantineIds.has(String(item.quarantine_id ?? item.id)))
      : quarantine),
    [quarantine, resolvedQuarantineIds],
  )

  useEffect(() => {
    if (quarantineStatus === 'ok' && orgId && quarantineLoadedOrgId === orgId) {
      const visibleIds = visibleQuarantine.map((item) => String(item.quarantine_id ?? item.id))
      onQuarantineCountChangeRef.current?.(orgId, visibleQuarantine.length, visibleIds)
    }
  }, [quarantineStatus, quarantineLoadedOrgId, orgId, visibleQuarantine])
  const effectiveNotice = notice || quarantineFeedback?.notice || ''
  const effectiveError = [error, quarantineLoadError, auditLoadError, quarantineFeedback?.error]
    .filter(Boolean)
    .filter((msg, idx, arr) => arr.indexOf(msg) === idx)
    .join(' ')

  useEffect(() => {
    const intent = pendingQuarantineFocusRef.current
    if (!intent) return
    const focusIfReady = (el) => {
      if (el && !el.disabled && typeof el.focus === 'function') {
        pendingQuarantineFocusRef.current = null
        el.focus()
        return true
      }
      return false
    }
    if (
      intent.kind === 'done'
      && !visibleQuarantine.some((item) => String(item.quarantine_id ?? item.id) === intent.key)
    ) {
      if (!isFocusOwnedByQuarantineOrLost(intent.key)) {
        pendingQuarantineFocusRef.current = null
        return
      }
      const preferred = intent.nextKey ? quarantineApproveBtnRefs.current.get(intent.nextKey) : null
      if (preferred && !preferred.disabled) {
        focusIfReady(preferred)
        return
      }
      for (const item of visibleQuarantine) {
        const k = String(item.quarantine_id ?? item.id)
        const candidate = quarantineApproveBtnRefs.current.get(k)
        if (candidate && !candidate.disabled) {
          focusIfReady(candidate)
          return
        }
      }
      focusIfReady(quarantineHeadingRef.current)
    } else if (intent.kind === 'failed') {
      if (!isFocusOwnedByQuarantineOrLost(intent.key)) {
        pendingQuarantineFocusRef.current = null
        return
      }
      const btn = intent.decision === 'reject'
        ? quarantineRejectBtnRefs.current.get(intent.key)
        : quarantineApproveBtnRefs.current.get(intent.key)
      if (btn) {
        focusIfReady(btn)
      } else if (!visibleQuarantine.some((item) => String(item.quarantine_id ?? item.id) === intent.key)) {
        focusIfReady(quarantineHeadingRef.current)
      }
    }
  }, [visibleQuarantine, busyQuarantineIds, pendingQuarantineIds, quarantineStatus])

  async function decideQuarantine(id, decision) {
    const key = String(id)
    if (
      id == null
      || busyQuarantineIdsRef.current.has(key)
      || resolvedQuarantineIdsRef.current.has(key)
      || pendingQuarantineIds?.has(key)
      || resolvedQuarantineIds?.has(key)
    ) return
    const targetOrg = orgId
    const curIdx = visibleQuarantine.findIndex((item) => String(item.quarantine_id ?? item.id) === key)
    const remaining = visibleQuarantine.filter((item) => String(item.quarantine_id ?? item.id) !== key)
    const nextItem = remaining[curIdx] || remaining[curIdx - 1] || remaining[0] || null
    const nextKey = nextItem ? String(nextItem.quarantine_id ?? nextItem.id) : null
    onClearQuarantineFeedback?.(key)
    const nextBusy = new Set(busyQuarantineIdsRef.current)
    nextBusy.add(key)
    busyQuarantineIdsRef.current = nextBusy
    setBusyQuarantineIds(nextBusy)
    setError(''); setNotice('')
    try {
      await mutateConfig(`quarantine/${encodeURIComponent(id)}/decision`, { decision }, 'POST')
      if (!mountedRef.current || activeOrgRef.current !== targetOrg) return
      if (isFocusOwnedByQuarantineOrLost(key)) {
        pendingQuarantineFocusRef.current = { kind: 'done', key, nextKey }
      }
      resolvedQuarantineIdsRef.current.add(key)
      reqSeqRef.current += 1
      setQuarantine((prev) => prev.filter((item) => String(item.quarantine_id ?? item.id) !== key))
      if (!quarantineFeedback) {
        setNotice(decision === 'approve' ? 'Quarantined write approved.' : 'Quarantined write rejected.')
        await loadActivity()
      }
    } catch (ex) {
      if (mountedRef.current && activeOrgRef.current === targetOrg) {
        if (isFocusOwnedByQuarantineOrLost(key)) {
          pendingQuarantineFocusRef.current = { kind: 'failed', key, decision }
        }
        if (!quarantineFeedback) {
          setError(ex?.message || 'Could not resolve quarantined write.')
        }
      }
    } finally {
      if (busyQuarantineIdsRef.current.has(key)) {
        const after = new Set(busyQuarantineIdsRef.current)
        after.delete(key)
        busyQuarantineIdsRef.current = after
        if (mountedRef.current) setBusyQuarantineIds(after)
      }
    }
  }

  async function runEffectivePreview(e) {
    e.preventDefault()
    if (!previewUserId || !effectivePreviewGraphId || previewBusy) return
    const pSeq = ++previewSeqRef.current
    setPreviewBusy(true); setPreviewError(''); setPreviewResult(null)
    try {
      const data = await reqRef.current(
        PERM_ROOT + 'effective' + qs({
          org_id: orgId,
          graph_id: effectivePreviewGraphId,
          user_id: previewUserId,
          agent_id: previewAgentId || undefined,
          principal_type: 'user',
        }),
      )
      if (!mountedRef.current || previewSeqRef.current !== pSeq) return
      setPreviewResult(data)
    } catch (ex) {
      if (!mountedRef.current || previewSeqRef.current !== pSeq) return
      setPreviewError(ex?.message || 'Could not preview effective access.')
    } finally {
      if (mountedRef.current && previewSeqRef.current === pSeq) {
        setPreviewBusy(false)
      }
    }
  }

  return (
    <div className="adv-activity-wrap">
      {effectiveNotice && <p className="live small" role="status" style={{ marginBottom: 8 }}>{effectiveNotice}</p>}
      {effectiveError && <p className="error" role="alert" style={{ marginBottom: 8 }}>{effectiveError}</p>}

      {/* Preview Effective Access (User ∩ Agent) */}
      <div className="card" style={{ marginBottom: 16 }}>
        <h3 style={{ margin: '0 0 6px', fontSize: 16 }}>Preview Effective Access (User ∩ Agent)</h3>
        <p className="dim small" style={{ marginBottom: 10 }}>
          Verify the exact effective capabilities for any member — alone or acting through a specific agent — on any graph.
        </p>
        <form className="perm-line" onSubmit={runEffectivePreview}>
          <label>
            <span className="dim small">Member</span>
            {activeMembers.length > 0 ? (
              <select
                aria-label="Preview member"
                value={previewUserId}
                onChange={(e) => setPreviewUserId(e.target.value)}
              >
                {activeMembers.map((m) => (
                  <option key={m.user_id} value={m.user_id}>{m.email || m.user_id}</option>
                ))}
              </select>
            ) : (
              <input
                aria-label="Preview member ID"
                placeholder="User UUID"
                value={previewUserId}
                onChange={(e) => setPreviewUserId(e.target.value)}
              />
            )}
          </label>
          <label>
            <span className="dim small">Acting agent (optional)</span>
            <select
              aria-label="Preview agent"
              value={previewAgentId}
              onChange={(e) => setPreviewAgentId(e.target.value)}
            >
              <option value="">Human direct (no agent)</option>
              {agents.map((a) => (
                <option key={a.agent_id} value={a.agent_id}>{a.name || a.agent_id}</option>
              ))}
            </select>
          </label>
          <label>
            <span className="dim small">Graph</span>
            <select
              aria-label="Preview graph"
              value={effectivePreviewGraphId}
              disabled={activeGraphs.length === 0}
              onChange={(e) => setPreviewGraphId(e.target.value)}
            >
              {activeGraphs.length === 0 ? (
                <option value="">
                  {graphsStatus === 'error'
                    ? 'Graphs unavailable'
                    : graphsStatus === 'loading'
                      ? 'Loading graphs…'
                      : 'No active graphs'}
                </option>
              ) : (
                activeGraphs.map((g) => (
                  <option key={canonicalGraphId(g)} value={canonicalGraphId(g)}>{graphLabel(g)}</option>
                ))
              )}
            </select>
          </label>
          <button type="submit" className="small" disabled={previewBusy || !previewUserId || !effectivePreviewGraphId}>
            {previewBusy ? 'Checking…' : 'Preview access'}
          </button>
        </form>

        {graphsStatus === 'error' && activeGraphs.length === 0 && (
          <p className="error small" role="alert" style={{ marginTop: 8 }}>
            Couldn&apos;t load graphs — retry loading graphs before previewing effective access.
          </p>
        )}
        {agentsError && <p className="error small" role="alert" style={{ marginTop: 8 }}>{agentsError}</p>}
        {previewError && <p className="error" role="alert" style={{ marginTop: 8 }}>{previewError}</p>}
        {previewResult && (
          <div className="effective-preview-result" role="status" style={{ marginTop: 10 }}>
            <div className="effective-caps-row">
              {[
                ['Read', previewResult.can_read],
                ['Write', previewResult.can_write],
                ['Delete', previewResult.can_delete],
                ['Share (Internal)', previewResult.can_share_internal],
                ['Share (External)', previewResult.can_share_external],
                ['Raw sources', previewResult.allow_raw_sources],
              ].map(([label, allowed]) => (
                <span key={label} className={`badge ${allowed ? 'perm-safe' : ''}`}>
                  {label}: {allowed ? 'Allowed' : 'Denied'}
                </span>
              ))}
            </div>
            {previewResult.reason && (
              <p className="dim small" style={{ marginTop: 6 }}>
                Resolution: <code>{previewResult.reason}</code>
                {Array.isArray(previewResult.allowed_scope_ids) && previewResult.allowed_scope_ids.length > 0
                  ? ` · Spaces: ${previewResult.allowed_scope_ids.join(', ')}`
                  : ''}
              </p>
            )}
          </div>
        )}
      </div>

      {/* Pending Quarantine Queue */}
      <div className="card" style={{ marginBottom: 16 }}>
        <h3 ref={quarantineHeadingRef} tabIndex={-1} style={{ margin: '0 0 8px', fontSize: 16 }}>
          Pending Quarantine{' '}
          {quarantineStatus === 'ok' && <span className="badge">{visibleQuarantine.length}</span>}
        </h3>
        {quarantineStatus === 'loading' && visibleQuarantine.length === 0 ? <p className="dim small">Loading pending writes…</p> : quarantineStatus === 'unavailable' ? (
          <p className="dim small">Pending quarantine queue is unavailable.</p>
        ) : quarantineStatus === 'error' ? (
          <p className="dim small">Could not load pending quarantined writes.</p>
        ) : visibleQuarantine.length === 0 ? (
          <p className="dim small">No pending quarantined writes.</p>
        ) : (
          <ul className="adv-list">
            {visibleQuarantine.map((item, idx) => {
              const id = item.quarantine_id ?? item.id
              const itemKey = String(id)
              const busy = busyQuarantineIds.has(itemKey) || Boolean(pendingQuarantineIds?.has(itemKey))
              return (
                <li
                  key={id ?? idx}
                  ref={(el) => {
                    if (el) quarantineRowRefs.current.set(itemKey, el)
                    else quarantineRowRefs.current.delete(itemKey)
                  }}
                  className="adv-list-row"
                >
                  <div>
                    <strong>{item.item_id || id}</strong>{' '}
                    {item.created_at && <span className="dim small">{new Date(item.created_at).toLocaleString()}</span>}
                    <p className="dim small">
                      {[item.principal_id, item.agent_id ? `via ${item.agent_id}` : null, item.scope_id, item.reason]
                        .filter(Boolean).join(' · ')}
                    </p>
                  </div>
                  <div className="adv-row-actions">
                    <button
                      ref={(el) => {
                        if (el) quarantineApproveBtnRefs.current.set(itemKey, el)
                        else quarantineApproveBtnRefs.current.delete(itemKey)
                      }}
                      type="button"
                      className="small"
                      disabled={busy || id == null}
                      onClick={() => decideQuarantine(id, 'approve')}
                    >
                      Approve
                    </button>
                    <button
                      ref={(el) => {
                        if (el) quarantineRejectBtnRefs.current.set(itemKey, el)
                        else quarantineRejectBtnRefs.current.delete(itemKey)
                      }}
                      type="button"
                      className="ghost small"
                      disabled={busy || id == null}
                      onClick={() => decideQuarantine(id, 'reject')}
                    >
                      Reject
                    </button>
                  </div>
                </li>
              )
            })}
          </ul>
        )}
      </div>

      {/* Dual-Identity Audit Log */}
      <div className="card">
        <div className="row" style={{ marginBottom: 8 }}>
          <h3 style={{ margin: 0, fontSize: 16 }}>Dual-Identity Audit Log</h3>
          <label className="small" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
            <span className="dim">Event filter</span>
            <select
              aria-label="Filter audit events"
              value={auditFilter}
              onChange={(e) => setAuditFilter(e.target.value)}
            >
              <option value="">All events</option>
              {Object.entries(AUDIT_LABELS).map(([k, v]) => (
                <option key={k} value={k}>{v}</option>
              ))}
            </select>
          </label>
        </div>
        {auditStatus === 'loading' ? <p className="dim small">Loading audit log…</p> : auditStatus === 'unavailable' ? (
          <p className="dim small">Audit log is unavailable.</p>
        ) : auditStatus === 'error' ? (
          <p className="dim small">Could not load audit log.</p>
        ) : auditEvents.length === 0 ? (
          <p className="dim small">No matching audit events.</p>
        ) : (
          <ul className="adv-list">
            {auditEvents.map((ev, idx) => (
              <li key={ev.event_id ?? idx} className="adv-list-row">
                <div>
                  <strong>{AUDIT_LABELS[ev.event_type] || ev.event_type}</strong>{' '}
                  {ev.created_at && <span className="dim small">{new Date(ev.created_at).toLocaleString()}</span>}
                  <p className="dim small">
                    {[
                      ev.actor_user_id || ev.principal_id ? `User: ${ev.actor_user_id || ev.principal_id}` : null,
                      ev.agent_id ? `Agent: ${ev.agent_id}` : null,
                      ev.scope_id ? `Space: ${ev.scope_id}` : null,
                      ev.reason,
                    ].filter(Boolean).join(' · ')}
                  </p>
                </div>
                <details>
                  <summary className="small">Details</summary>
                  <pre className="small">{JSON.stringify(ev, null, 2)}</pre>
                </details>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  )
}
