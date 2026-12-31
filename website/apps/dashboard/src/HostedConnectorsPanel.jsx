import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  applyBackgroundInert,
  containTabFocus,
  hasActiveInertModal,
  subscribeActiveInertModals,
  rememberRestoreTarget,
  deferRestoreFocus,
  cancelDeferredRestore,
} from './dialogFocus.js'
import {
  CONNECTOR_CATALOG_PATH,
  areRequiredConfigFieldsSet,
  buildPreviewSignature,
  canConfirmConnectorConfig,
  connectorStatusLabel,
  connectorTileStatus,
  consumeHostedOAuthTx,
  formatConnectorMetricValue,
  humanizeSlug,
  initialMethodId,
  isMethodFormComplete,
  isUnsupportedCatalogFailure,
  safeConnectorApiPath,
  safeExternalRedirect,
  saveHostedOAuthTx,
} from './hostedConnectors.js'

function withOrgQuery(path, orgId) {
  if (!orgId) return path
  const sep = path.includes('?') ? '&' : '?'
  return `${path}${sep}org_id=${encodeURIComponent(orgId)}`
}

function defaultValuesFromFields(fields) {
  const out = {}
  for (const field of Array.isArray(fields) ? fields : []) {
    if (!field || !field.name) continue
    if (Object.prototype.hasOwnProperty.call(field, 'default')) {
      out[field.name] = field.default
    } else if (field.type === 'checkbox') {
      out[field.name] = false
    } else {
      out[field.name] = ''
    }
  }
  return out
}

function fieldResetValue(field) {
  if (field && Object.prototype.hasOwnProperty.call(field, 'default')) {
    return field.default
  }
  return field?.type === 'checkbox' ? false : ''
}

function buildCleanConfigValues(fields, graphsList, existingGraphId) {
  return {
    ...defaultValuesFromFields(fields),
    ...(existingGraphId
      ? { graph_id: existingGraphId }
      : (Array.isArray(graphsList) && graphsList.length > 0 ? { graph_id: graphsList[0].id } : {})),
  }
}

function collectDependentFields(fields, rootName) {
  const list = Array.isArray(fields) ? fields : []
  const dependents = []
  const visited = new Set([rootName])
  const queue = [rootName]
  while (queue.length > 0) {
    const parent = queue.shift()
    for (const f of list) {
      if (!f?.name || visited.has(f.name)) continue
      if (f.depends_on === parent) {
        visited.add(f.name)
        dependents.push(f)
        queue.push(f.name)
      }
    }
  }
  return dependents
}

function previewRowValue(row) {
  return formatConnectorMetricValue(row)
}

function defaultNavigate(url) {
  if (typeof window !== 'undefined' && window.location) {
    window.location.assign(url)
  }
}

function getSessionStorage() {
  if (typeof window === 'undefined') return null
  try {
    return window.sessionStorage || null
  } catch {
    return null
  }
}

function ConnectorModal({
  connector,
  api,
  orgId,
  graphs,
  surface,
  navigateTo,
  initialReturnStatus,
  initialReturnReason,
  initialOAuthPayload,
  onClose,
  onChanged,
  dialogRef: externalDialogRef = null,
}) {
  const methods = useMemo(
    () => (Array.isArray(connector?.connection_methods) ? connector.connection_methods : []),
    [connector?.connection_methods],
  )
  const setup = connector?.setup && typeof connector.setup === 'object' ? connector.setup : null
  const setupFields = useMemo(
    () => (Array.isArray(setup?.fields) ? setup.fields : []),
    [setup?.fields],
  )
  const discoverUrl = setup?.discover_url || ''
  const [view, setView] = useState(
    initialOAuthPayload || initialReturnStatus === 'error'
      ? 'choose'
      : (connector?.connected ? (connector?.configured ? 'manage' : 'configure') : 'choose'),
  )
  const [justConnected, setJustConnected] = useState(false)
  const [oauthPending, setOauthPending] = useState(() => Boolean(initialOAuthPayload))
  const [setupEpoch, setSetupEpoch] = useState(0)
  const [selectedMethodId, setSelectedMethodId] = useState(() => initialMethodId(connector))
  const [regionValues, setRegionValues] = useState(() => {
    const init = {}
    for (const m of methods) {
      if (m?.region_field?.name) {
        init[m.id] = m.region_field.default || (m.region_field.options?.[0]?.value ?? '')
      }
    }
    return init
  })
  const [formValues, setFormValues] = useState({})
  const [busy, setBusy] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const [error, setError] = useState(
    initialReturnStatus === 'error'
      ? (initialReturnReason || 'Connection failed. Please try again.')
      : '',
  )
  const [notice, setNotice] = useState(
    initialReturnStatus === 'connected'
      ? 'Connected. Review your settings and preview data before saving.'
      : '',
  )
  const [setupData, setSetupData] = useState(null)
  const [dependentOptions, setDependentOptions] = useState({})
  const [configValues, setConfigValues] = useState(() => ({
    ...defaultValuesFromFields(setupFields),
    ...(connector?.config_summary && typeof connector.config_summary === 'object'
      ? Object.fromEntries(
        Object.entries(connector.config_summary).filter(([, v]) => v !== null && v !== undefined),
      )
      : {}),
    ...(Array.isArray(graphs) && graphs.length > 0 && !connector?.graph_id
      ? { graph_id: graphs[0].id }
      : (connector?.graph_id ? { graph_id: connector.graph_id } : {})),
  }))
  const [preview, setPreview] = useState(null)
  const [previewSig, setPreviewSig] = useState('')
  const internalDialogRef = useRef(null)
  const dialogRef = externalDialogRef || internalDialogRef
  const closeRef = useRef(null)
  const inertReleaseRef = useRef(null)
  const mountedRef = useRef(true)
  const busyRef = useRef(busy)
  const onCloseRef = useRef(onClose)
  const apiRef = useRef(api)
  const onChangedRef = useRef(onChanged)
  const methodsRef = useRef(methods)
  const setupFieldsRef = useRef(setupFields)
  const graphsRef = useRef(graphs)
  const graphIdRef = useRef(connector?.graph_id)
  const configValuesRef = useRef(configValues)
  const lastParentValRef = useRef({})
  const depReqIdRef = useRef({})
  const previewReqIdRef = useRef(0)
  const previewInFlightRef = useRef(0)
  const setupReqIdRef = useRef(0)
  const setupInFlightRef = useRef(0)
  const setupRequestedEpochRef = useRef(-1)
  const oauthCompletedRef = useRef(false)
  const oauthNavigatingRef = useRef(false)

  const selectedMethod = methods.find((m) => m.id === selectedMethodId) || methods[0] || null
  const isConnected = Boolean(connector?.connected || justConnected)

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])
  useEffect(() => { busyRef.current = busy }, [busy])
  useEffect(() => {
    if (typeof window === 'undefined') return undefined
    const onPageShow = (e) => {
      if (e?.persisted && oauthNavigatingRef.current) {
        oauthNavigatingRef.current = false
        setBusy(false)
      }
    }
    window.addEventListener('pageshow', onPageShow)
    return () => window.removeEventListener('pageshow', onPageShow)
  }, [])
  useEffect(() => { onCloseRef.current = onClose }, [onClose])
  useEffect(() => { apiRef.current = api }, [api])
  useEffect(() => { onChangedRef.current = onChanged }, [onChanged])
  useEffect(() => { methodsRef.current = methods }, [methods])
  useEffect(() => { setupFieldsRef.current = setupFields }, [setupFields])
  useEffect(() => { graphsRef.current = graphs }, [graphs])
  useEffect(() => { graphIdRef.current = connector?.graph_id }, [connector?.graph_id])
  useEffect(() => { configValuesRef.current = configValues }, [configValues])

  const clearPreview = useCallback(() => {
    previewReqIdRef.current += 1
    setPreview(null)
    setPreviewSig('')
  }, [])

  const resetSetupState = useCallback(({ clearBusy = true } = {}) => {
    setupReqIdRef.current += 1
    previewReqIdRef.current += 1
    setupInFlightRef.current = 0
    previewInFlightRef.current = 0
    if (clearBusy) setBusy(false)
    setSetupData(null)
    setDependentOptions({})
    lastParentValRef.current = {}
    const nextReqIds = {}
    for (const [k, v] of Object.entries(depReqIdRef.current)) {
      nextReqIds[k] = (v || 0) + 1
    }
    depReqIdRef.current = nextReqIds
    setConfigValues(buildCleanConfigValues(setupFieldsRef.current, graphsRef.current, graphIdRef.current))
    setPreview(null)
    setPreviewSig('')
    setSetupEpoch((n) => n + 1)
  }, [])

  const closeModal = useCallback(() => {
    if (inertReleaseRef.current) {
      inertReleaseRef.current()
      inertReleaseRef.current = null
    }
    onCloseRef.current?.()
  }, [])

  useEffect(() => {
    const el = dialogRef.current
    let release = null
    if (el && typeof document !== 'undefined') {
      release = applyBackgroundInert(el, document)
      inertReleaseRef.current = release
    }
    const onKeyDown = (e) => {
      if (e.key === 'Escape' && !busyRef.current) closeModal()
    }
    document.addEventListener('keydown', onKeyDown)
    if (closeRef.current && !closeRef.current.disabled && typeof closeRef.current.focus === 'function') {
      closeRef.current.focus()
    } else if (el && typeof el.focus === 'function') {
      el.focus()
    }
    return () => {
      document.removeEventListener('keydown', onKeyDown)
      inertReleaseRef.current = null
      if (release) release()
    }
  }, [closeModal])

  const loadSetupMetadata = useCallback(async () => {
    const safeUrl = safeConnectorApiPath(discoverUrl)
    if (!safeUrl || !apiRef.current) return
    const reqId = ++setupReqIdRef.current
    setupInFlightRef.current = reqId
    setBusy(true)
    setError('')
    try {
      const data = await apiRef.current(withOrgQuery(safeUrl, orgId), { useSession: true })
      if (!mountedRef.current || setupReqIdRef.current !== reqId) return
      setSetupData(data)
      if (data && typeof data === 'object') {
        const fields = setupFieldsRef.current
        setConfigValues((prev) => {
          const next = { ...prev }
          for (const f of fields) {
            if (!f?.name || !f.prefill_from) continue
            const candidate = data[f.prefill_from]
            if (candidate !== undefined && candidate !== null && (next[f.name] === '' || next[f.name] === undefined)) {
              next[f.name] = candidate
            }
          }
          if (Array.isArray(data.plan_groups)) next.plan_groups = data.plan_groups
          if (data.reporting_currency && !next.reporting_currency) next.reporting_currency = data.reporting_currency
          if (Array.isArray(data.projects) && data.projects.length === 1 && !next.project_id) {
            next.project_id = String(data.projects[0].id)
            if (data.projects[0].timezone && !next.timezone_name) next.timezone_name = data.projects[0].timezone
          }
          return next
        })
      }
    } catch (err) {
      if (!mountedRef.current || setupReqIdRef.current !== reqId) return
      setError(err?.message || 'Could not load connector options.')
    } finally {
      if (mountedRef.current && setupInFlightRef.current === reqId) {
        setupInFlightRef.current = 0
        setBusy(false)
      }
    }
  }, [discoverUrl, orgId])

  useEffect(() => {
    if (
      view === 'configure'
      && isConnected
      && !oauthPending
      && discoverUrl
      && !setupData
      && setupRequestedEpochRef.current !== setupEpoch
    ) {
      setupRequestedEpochRef.current = setupEpoch
      loadSetupMetadata()
    }
  }, [view, isConnected, oauthPending, discoverUrl, setupData, setupEpoch, loadSetupMetadata])

  const loadDependentOptions = useCallback(async (field, parentVal, groupKey, reqId) => {
    if (!field?.options_url_template || !parentVal || !apiRef.current) return
    const url = safeConnectorApiPath(
      field.options_url_template.replace('{value}', encodeURIComponent(String(parentVal))),
    )
    if (!url) return
    try {
      const data = await apiRef.current(withOrgQuery(url, orgId), { useSession: true })
      if (!mountedRef.current || depReqIdRef.current[groupKey] !== reqId) return
      const key = field.options_response_key
      const list = key && Array.isArray(data?.[key]) ? data[key] : (Array.isArray(data) ? data : [])
      setDependentOptions((prev) => ({ ...prev, [groupKey]: list }))
      const validValues = new Set(list.map((item) => (typeof item === 'string' ? item : String(item.id))))
      const groupFieldNames = setupFieldsRef.current
        .filter((f) => f && (f.options_group || f.name) === groupKey)
        .map((f) => f.name)
      const currentVals = configValuesRef.current || {}
      const toClear = groupFieldNames.filter((fname) => {
        const cur = currentVals[fname]
        return cur !== '' && cur !== null && cur !== undefined && !validValues.has(String(cur))
      })
      if (toClear.length > 0) {
        setConfigValues((prev) => {
          const next = { ...prev }
          for (const fname of toClear) next[fname] = ''
          return next
        })
        clearPreview()
      }
    } catch (err) {
      if (!mountedRef.current || depReqIdRef.current[groupKey] !== reqId) return
      setError(err?.message || 'Could not load options for the selected item.')
    }
  }, [orgId, clearPreview])

  useEffect(() => {
    if (view !== 'configure' || !setupFields.length) return
    const seenGroups = new Set()
    for (const field of setupFields) {
      if (!field?.depends_on || !field?.options_url_template) continue
      const groupKey = field.options_group || field.name
      if (seenGroups.has(groupKey)) continue
      seenGroups.add(groupKey)
      const rawParent = configValues[field.depends_on]
      const parentVal = rawParent === null || rawParent === undefined ? '' : String(rawParent)
      const prevVal = lastParentValRef.current[groupKey] ?? ''
      if (parentVal !== prevVal) {
        lastParentValRef.current[groupKey] = parentVal
        const reqId = (depReqIdRef.current[groupKey] || 0) + 1
        depReqIdRef.current[groupKey] = reqId
        setDependentOptions((prev) => ({ ...prev, [groupKey]: [] }))
        if (parentVal) {
          loadDependentOptions(field, parentVal, groupKey, reqId)
        }
      }
    }
  }, [view, setupFields, configValues, loadDependentOptions])

  const updateConfigField = useCallback((fieldName, nextVal, extraPatch = {}) => {
    if (confirming) return
    clearPreview()
    const dependents = collectDependentFields(setupFieldsRef.current, fieldName)
    const depGroups = new Set()
    for (const dep of dependents) {
      if (dep.options_url_template) depGroups.add(dep.options_group || dep.name)
    }
    if (depGroups.size > 0) {
      for (const groupKey of depGroups) {
        depReqIdRef.current[groupKey] = (depReqIdRef.current[groupKey] || 0) + 1
        delete lastParentValRef.current[groupKey]
      }
      setDependentOptions((prev) => {
        const next = { ...prev }
        for (const groupKey of depGroups) next[groupKey] = []
        return next
      })
    }
    setConfigValues((prev) => {
      const next = { ...prev }
      for (const dep of dependents) {
        next[dep.name] = fieldResetValue(dep)
      }
      // A carry patch (project -> timezone) describes the NEW parent value, so it must land after
      // the dependent reset or a declared depends_on would wipe it.
      Object.assign(next, extraPatch)
      next[fieldName] = nextVal
      return next
    })
  }, [clearPreview, confirming])

  const enterChooseView = useCallback(() => {
    resetSetupState()
    setError('')
    setView('choose')
  }, [resetSetupState])

  async function handleOAuthStart(method) {
    const safeStart = safeConnectorApiPath(method?.start_url)
    if (busy || !safeStart || method?.available === false) return
    if (!orgId) {
      setError('Organization context is not ready yet. Please try again.')
      return
    }
    setBusy(true)
    setError('')
    try {
      const payload = {}
      if (method.region_field?.name) {
        payload[method.region_field.name] = regionValues[method.id] || method.region_field.default
      }
      const res = await apiRef.current(withOrgQuery(safeStart, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify(payload),
      })
      const target = safeExternalRedirect(res?.auth_url)
      if (!target) {
        throw new Error('Server did not return a valid HTTPS authorization URL.')
      }
      if (!res?.oauth_tx) {
        throw new Error('Server did not return a browser sign-in session token.')
      }
      const saved = saveHostedOAuthTx(getSessionStorage(), {
        sourceType: connector.source_type,
        tx: res.oauth_tx,
        orgId,
        surface,
      })
      if (!saved) {
        throw new Error('Could not save the sign-in session in this browser tab.')
      }
      const go = navigateTo || defaultNavigate
      oauthNavigatingRef.current = true
      go(target)
    } catch (err) {
      oauthNavigatingRef.current = false
      if (!mountedRef.current) return
      setError(err?.message || 'Could not start authorization.')
      setBusy(false)
    }
  }

  async function handleFormConnect(method, e) {
    e.preventDefault()
    const safeSubmit = safeConnectorApiPath(method?.submit_url)
    if (busy || !safeSubmit || method?.available === false) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const payload = {}
      for (const f of Array.isArray(method.fields) ? method.fields : []) {
        payload[f.name] = String(formValues[f.name] || '').trim()
      }
      await apiRef.current(withOrgQuery(safeSubmit, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify(payload),
      })
      if (!mountedRef.current) return
      setFormValues({})
      setJustConnected(true)
      setOauthPending(false)
      resetSetupState({ clearBusy: false })
      try {
        await onChangedRef.current?.()
        if (!mountedRef.current) return
        setNotice('Connected. Review your settings and preview before saving.')
      } catch {
        if (!mountedRef.current) return
        setNotice('Connected. Could not refresh the connector list yet — you can continue configuring below.')
      }
      if (mountedRef.current) setView('configure')
    } catch (err) {
      if (!mountedRef.current) return
      setError(err?.message || 'Connection failed. Check your URL and read-only permissions.')
    } finally {
      if (mountedRef.current) setBusy(false)
    }
  }

  async function handlePreview() {
    const safePreview = safeConnectorApiPath(setup?.preview_url)
    if (!safePreview || busy) return
    const reqId = ++previewReqIdRef.current
    previewInFlightRef.current = reqId
    const sentValues = { ...configValues }
    setBusy(true)
    setError('')
    try {
      const res = await apiRef.current(withOrgQuery(safePreview, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify(sentValues),
      })
      if (!mountedRef.current || previewReqIdRef.current !== reqId) return
      setPreview(res)
      setPreviewSig(buildPreviewSignature(sentValues))
    } catch (err) {
      if (!mountedRef.current || previewReqIdRef.current !== reqId) return
      clearPreview()
      setError(err?.message || 'Preview failed.')
    } finally {
      if (mountedRef.current && previewInFlightRef.current === reqId) {
        previewInFlightRef.current = 0
        setBusy(false)
      }
    }
  }

  const completePendingOAuth = useCallback(async (payload) => {
    const oauthMethod = methodsRef.current.find((m) => m?.kind === 'oauth' && m?.complete_url)
    const safeComplete = safeConnectorApiPath(oauthMethod?.complete_url)
    if (!safeComplete) {
      setError('This connector does not support browser-bound OAuth completion.')
      return
    }
    const consumed = consumeHostedOAuthTx(getSessionStorage(), {
      sourceType: connector.source_type,
      expectedOrgId: orgId,
      expectedSurface: surface,
    })
    if (!consumed.ok) {
      let msg = 'Sign-in session did not match this browser tab. Please start the connection again.'
      if (consumed.reason === 'org_mismatch') {
        msg = 'This sign-in started in a different organization. Switch back or start the connection again.'
      } else if (consumed.reason === 'surface_mismatch') {
        msg = 'This sign-in started on a different setup screen. Return there or start the connection again.'
      }
      setError(msg)
      return
    }
    setBusy(true)
    setError('')
    try {
      await apiRef.current(withOrgQuery(safeComplete, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify({ code: payload.code, state: payload.state, oauth_tx: consumed.tx }),
      })
      if (!mountedRef.current) return
      setJustConnected(true)
      resetSetupState({ clearBusy: false })
      try {
        await onChangedRef.current?.()
        if (!mountedRef.current) return
        setNotice('Connected. Review your settings and preview before saving.')
      } catch {
        if (!mountedRef.current) return
        setNotice('Connected. Could not refresh the connector list yet — you can continue configuring below.')
      }
      if (mountedRef.current) {
        setOauthPending(false)
        setView('configure')
      }
    } catch (err) {
      if (!mountedRef.current) return
      setError(err?.message || 'Could not complete authorization. Please try again.')
    } finally {
      if (mountedRef.current) {
        setBusy(false)
      }
    }
  }, [connector.source_type, orgId, surface, resetSetupState])

  useEffect(() => {
    if (initialOAuthPayload && orgId && !oauthCompletedRef.current) {
      oauthCompletedRef.current = true
      completePendingOAuth(initialOAuthPayload)
    }
  }, [initialOAuthPayload, orgId, completePendingOAuth])

  const previewReady = areRequiredConfigFieldsSet(setupFields, configValues)
  const confirmReady = canConfirmConnectorConfig({
    fields: setupFields,
    values: configValues,
    preview,
    previewSignature: previewSig,
  })

  async function handleConfirm() {
    const safeConfirm = safeConnectorApiPath(setup?.confirm_url)
    if (!safeConfirm || busy || !confirmReady || !preview?.preview_ticket) return
    setBusy(true)
    setConfirming(true)
    setError('')
    setNotice('')
    try {
      const payload = {
        ...configValues,
        preview_ticket: preview.preview_ticket,
      }
      const res = await apiRef.current(withOrgQuery(safeConfirm, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify(payload),
      })
      if (!mountedRef.current) return
      setNotice(`Saved and synced (${res?.readings_projected ?? 0} readings).`)
      try {
        await onChangedRef.current?.()
      } catch {
        // Keep saved/synced confirmation intact when catalog refresh lags.
      }
      if (mountedRef.current) setView('manage')
    } catch (err) {
      if (!mountedRef.current) return
      setError(err?.message || 'Could not save and sync.')
    } finally {
      if (mountedRef.current) {
        setConfirming(false)
        setBusy(false)
      }
    }
  }

  async function handleSyncNow() {
    const safeSync = safeConnectorApiPath(setup?.sync_url)
    if (!safeSync || busy) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const res = await apiRef.current(withOrgQuery(safeSync, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify({}),
      })
      if (!mountedRef.current) return
      setNotice(`Synced (${res?.readings_projected ?? 0} readings).`)
      try {
        await onChangedRef.current?.()
      } catch {
        // Sync already succeeded; keep the success notice visible.
      }
    } catch (err) {
      if (!mountedRef.current) return
      setError(err?.message || 'Sync failed.')
    } finally {
      if (mountedRef.current) setBusy(false)
    }
  }

  async function handleDisconnect() {
    const safeDisconnect = safeConnectorApiPath(setup?.disconnect_url)
    if (!safeDisconnect || busy) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      await apiRef.current(withOrgQuery(safeDisconnect, orgId), {
        method: 'DELETE',
        useSession: true,
      })
      try {
        await onChangedRef.current?.()
      } catch {
        // Disconnect already succeeded server-side.
      }
      closeModal()
    } catch (err) {
      if (!mountedRef.current) return
      setError(err?.message || 'Could not disconnect.')
    } finally {
      if (mountedRef.current) setBusy(false)
    }
  }

  function renderConfigField(field) {
    const val = configValues[field.name] ?? ''
    const update = (nextVal, extraPatch) => updateConfigField(field.name, nextVal, extraPatch)

    if (field.type === 'radio') {
      return (
        <fieldset key={field.name} style={{ border: '1px solid var(--border, #2a2f3a)', borderRadius: 8, padding: '0.75rem', marginBottom: '0.75rem' }}>
          <legend className="small" style={{ fontWeight: 600 }}>{field.label}</legend>
          {field.help && <p className="dim small" style={{ margin: '0 0 0.5rem' }}>{field.help}</p>}
          {(field.options || []).map((opt) => (
            <label key={opt.value} style={{ display: 'flex', gap: '0.5rem', alignItems: 'flex-start', marginBottom: '0.4rem', cursor: 'pointer' }}>
              <input
                type="radio"
                name={field.name}
                value={opt.value}
                checked={val === opt.value}
                disabled={confirming}
                onChange={() => update(opt.value)}
              />
              <span className="small">
                <strong>{opt.label}</strong>
                {opt.description ? <span className="dim"> — {opt.description}</span> : null}
              </span>
            </label>
          ))}
        </fieldset>
      )
    }

    if (field.type === 'select') {
      let options = Array.isArray(field.options) ? field.options : []
      if (field.options_from && Array.isArray(setupData?.[field.options_from])) {
        options = setupData[field.options_from].map((item) => (
          typeof item === 'string'
            ? { value: item, label: item }
            : { value: String(item.id), label: String(item.name || item.id), timezone: item.timezone }
        ))
      } else if (field.depends_on && Array.isArray(dependentOptions[field.options_group || field.name])) {
        options = dependentOptions[field.options_group || field.name].map((item) => (
          typeof item === 'string'
            ? { value: item, label: item }
            : { value: String(item.id), label: String(item.name || item.id) }
        ))
      }
      return (
        <label key={field.name} style={{ display: 'block', marginBottom: '0.75rem' }}>
          <span className="small" style={{ display: 'block', marginBottom: 4, fontWeight: 600 }}>{field.label}</span>
          <select
            value={String(val)}
            disabled={confirming}
            onChange={(e) => {
              const next = e.target.value
              const match = options.find((o) => o.value === next)
              const extraPatch = match?.timezone ? { timezone_name: match.timezone } : {}
              update(next, extraPatch)
            }}
            style={{ width: '100%' }}
          >
            <option value="">Select…</option>
            {options.map((opt) => (
              <option key={opt.value} value={opt.value}>{opt.label}</option>
            ))}
          </select>
        </label>
      )
    }

    if (field.type === 'checkbox') {
      return (
        <label key={field.name} style={{ display: 'flex', gap: '0.5rem', alignItems: 'center', marginBottom: '0.75rem' }}>
          <input type="checkbox" checked={Boolean(val)} disabled={confirming} onChange={(e) => update(e.target.checked)} />
          <span className="small">{field.label}</span>
        </label>
      )
    }

    return (
      <label key={field.name} style={{ display: 'block', marginBottom: '0.75rem' }}>
        <span className="small" style={{ display: 'block', marginBottom: 4, fontWeight: 600 }}>{field.label}</span>
        <input
          type={field.type === 'number' ? 'number' : 'text'}
          value={String(val)}
          disabled={confirming}
          placeholder={field.placeholder || ''}
          onChange={(e) => update(field.type === 'number' ? (e.target.value === '' ? '' : Number(e.target.value)) : e.target.value)}
          style={{ width: '100%' }}
        />
      </label>
    )
  }

  return (
    <div
      className="integration-source-modal-backdrop"
      role="presentation"
      onClick={(e) => { if (e.target === e.currentTarget && !busy) closeModal() }}
    >
      <div
        ref={dialogRef}
        className="integration-source-modal"
        role="dialog"
        aria-modal="true"
        tabIndex={-1}
        aria-labelledby={`hosted-connector-title-${connector.source_type}`}
        onKeyDown={(e) => {
          if (e.key === 'Tab' && containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) {
            e.preventDefault()
          }
        }}
      >
        <div className="integration-source-modal-head">
          <h3 id={`hosted-connector-title-${connector.source_type}`}>{connector.name}</h3>
          <button ref={closeRef} type="button" className="ghost small" disabled={busy} onClick={() => { if (!busy) closeModal() }} aria-label="Close">Close</button>
        </div>

        <div style={{ padding: '1rem' }}>
          <p className="dim small" style={{ marginTop: 0 }}>{connector.description}</p>
          {notice && <p className="small" role="status" style={{ color: 'var(--accent, #06b6d4)' }}>{notice}</p>}
          {error && <p className="error small" role="alert">{error}</p>}

          {view === 'choose' && (
            <div>
              <h4 style={{ margin: '0 0 0.75rem' }}>{connector.decision_heading || 'Choose how to connect'}</h4>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '0.75rem', marginBottom: '1rem' }}>
                {methods.map((m) => {
                  const active = m.id === selectedMethod?.id
                  return (
                    <button
                      key={m.id}
                      type="button"
                      className={`integration-tile${active ? ' active' : ''}`}
                      style={{ textAlign: 'left', flexDirection: 'column', alignItems: 'flex-start', padding: '0.85rem' }}
                      aria-pressed={active}
                      disabled={busy}
                      onClick={() => { setSelectedMethodId(m.id); setError('') }}
                    >
                      <span style={{ display: 'flex', gap: '0.5rem', alignItems: 'center', width: '100%' }}>
                        <strong>{m.label}</strong>
                        {m.recommended && <span className="integration-badge">Recommended</span>}
                      </span>
                      <span className="dim small" style={{ marginTop: 4 }}>{m.description}</span>
                    </button>
                  )
                })}
              </div>

              {selectedMethod?.kind === 'oauth' && (
                <div>
                  {selectedMethod.region_field && (
                    <fieldset style={{ border: '1px solid var(--border, #2a2f3a)', borderRadius: 8, padding: '0.75rem', marginBottom: '0.75rem' }}>
                      <legend className="small" style={{ fontWeight: 600 }}>{selectedMethod.region_field.label}</legend>
                      {(selectedMethod.region_field.options || []).map((opt) => (
                        <label key={opt.value} style={{ display: 'flex', gap: '0.5rem', marginBottom: '0.35rem', cursor: 'pointer' }}>
                          <input
                            type="radio"
                            name={`region-${connector.source_type}-${selectedMethod.id}`}
                            value={opt.value}
                            disabled={busy}
                            checked={(regionValues[selectedMethod.id] || selectedMethod.region_field.default) === opt.value}
                            onChange={() => setRegionValues((prev) => ({ ...prev, [selectedMethod.id]: opt.value }))}
                          />
                          <span className="small">{opt.label}</span>
                        </label>
                      ))}
                    </fieldset>
                  )}
                  {selectedMethod.available === false ? (
                    <p className="dim small">{selectedMethod.unavailable_reason || 'This option is not available yet.'}</p>
                  ) : (
                    <button
                      type="button"
                      className="btn-primary"
                      disabled={busy}
                      onClick={() => handleOAuthStart(selectedMethod)}
                    >
                      {busy ? 'Opening authorization…' : `Continue with ${selectedMethod.label}`}
                    </button>
                  )}
                </div>
              )}

              {selectedMethod?.kind === 'form' && (
                selectedMethod.available === false ? (
                  <p className="dim small">{selectedMethod.unavailable_reason || 'This option is not available yet.'}</p>
                ) : (
                  <form onSubmit={(e) => handleFormConnect(selectedMethod, e)}>
                    {Array.isArray(selectedMethod.instructions) && selectedMethod.instructions.length > 0 && (
                      <ol className="small dim" style={{ paddingLeft: '1.25rem', marginTop: 0, marginBottom: '0.75rem', lineHeight: 1.5 }}>
                        {selectedMethod.instructions.map((step, idx) => <li key={idx}>{step}</li>)}
                      </ol>
                    )}
                    {(selectedMethod.fields || []).map((f) => (
                      <label key={f.name} style={{ display: 'block', marginBottom: '0.75rem' }}>
                        <span className="small" style={{ display: 'block', marginBottom: 4, fontWeight: 600 }}>{f.label}</span>
                        <input
                          type={f.type || 'text'}
                          required={Boolean(f.required)}
                          disabled={busy}
                          placeholder={f.placeholder || ''}
                          autoComplete="off"
                          value={formValues[f.name] || ''}
                          onChange={(e) => setFormValues((prev) => ({ ...prev, [f.name]: e.target.value }))}
                          style={{ width: '100%' }}
                        />
                      </label>
                    ))}
                    <button
                      type="submit"
                      className="btn-primary"
                      disabled={busy || !isMethodFormComplete(selectedMethod, formValues)}
                    >
                      {busy ? 'Verifying…' : 'Verify & connect'}
                    </button>
                  </form>
                )
              )}
            </div>
          )}

          {view === 'configure' && (
            <div>
              {Array.isArray(graphs) && graphs.length > 1 && (
                <label style={{ display: 'block', marginBottom: '0.75rem' }}>
                  <span className="small" style={{ display: 'block', marginBottom: 4, fontWeight: 600 }}>Target graph</span>
                  <select
                    value={configValues.graph_id || ''}
                    disabled={confirming}
                    onChange={(e) => updateConfigField('graph_id', e.target.value)}
                    style={{ width: '100%' }}
                  >
                    {graphs.map((g) => <option key={g.id} value={g.id}>{g.name || g.id}</option>)}
                  </select>
                </label>
              )}

              {setupFields.map(renderConfigField)}

              {Array.isArray(setupData?.warnings) && setupData.warnings.length > 0 && (
                <ul className="small dim" style={{ paddingLeft: '1.25rem' }}>
                  {setupData.warnings.map((w, i) => <li key={i}>{w}</li>)}
                </ul>
              )}

              <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap', marginTop: '0.75rem' }}>
                <button
                  type="button"
                  className="ghost"
                  disabled={busy || !previewReady}
                  onClick={handlePreview}
                >
                  {busy ? 'Loading…' : 'Preview (nothing saved yet)'}
                </button>
                <button
                  type="button"
                  className="btn-primary"
                  disabled={busy || !confirmReady}
                  onClick={handleConfirm}
                >
                  Confirm & sync
                </button>
                <button type="button" className="ghost small" disabled={confirming} onClick={() => { if (!confirming) enterChooseView() }}>
                  Change connection method
                </button>
              </div>

              {preview && (
                <div style={{ marginTop: '1rem', borderTop: '1px solid var(--border, #2a2f3a)', paddingTop: '0.75rem' }}>
                  <p className="small" style={{ marginTop: 0 }}>
                    <strong>Preview ready</strong> <span className="dim">— nothing saved yet.</span>
                  </p>
                  {preview.return_window_preview?.selected_return_window && (
                    <p className="small dim">
                      Example Sunday entry → next full return week starts{' '}
                      <code>{preview.return_window_preview.selected_return_window.start_utc}</code>
                    </p>
                  )}
                  {Array.isArray(preview.readings) && (
                    <ul className="small" style={{ listStyle: 'none', padding: 0, margin: 0 }}>
                      {preview.readings.map((r) => (
                        <li key={r.slug} style={{ display: 'flex', justifyContent: 'space-between', padding: '0.2rem 0' }}>
                          <span className="dim">{humanizeSlug(r.slug)}</span>
                          <strong>{previewRowValue(r)}</strong>
                        </li>
                      ))}
                    </ul>
                  )}
                  {Array.isArray(preview.weeks) && (
                    <table className="small" style={{ width: '100%', borderCollapse: 'collapse' }}>
                      <thead>
                        <tr>
                          <th style={{ textAlign: 'left' }}>Week (UTC)</th>
                          <th style={{ textAlign: 'right' }}>Starters</th>
                          <th style={{ textAlign: 'right' }}>Completed</th>
                          <th style={{ textAlign: 'right' }}>Returned</th>
                        </tr>
                      </thead>
                      <tbody>
                        {preview.weeks.map((wk) => (
                          <tr key={wk.cohort_start_utc}>
                            <td>{String(wk.cohort_start_utc).slice(0, 10)}</td>
                            <td style={{ textAlign: 'right' }}>{wk.starters}</td>
                            <td style={{ textAlign: 'right' }}>{wk.completed}</td>
                            <td style={{ textAlign: 'right' }}>{wk.returned}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </div>
              )}
            </div>
          )}

          {view === 'manage' && (
            <div>
              <p className="small">
                Status: <strong>{connector.sync_status || 'idle'}</strong>
                {connector.last_sync_at ? <> · Last sync: <code>{connector.last_sync_at}</code></> : null}
              </p>
              {connector.config_summary && (
                <ul className="small dim" style={{ paddingLeft: '1.25rem' }}>
                  {Object.entries(connector.config_summary)
                    .filter(([, v]) => v !== null && v !== undefined && v !== '')
                    .map(([k, v]) => <li key={k}>{humanizeSlug(k)}: <strong>{String(v)}</strong></li>)}
                </ul>
              )}
              <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap', marginTop: '0.75rem' }}>
                <button type="button" className="btn-primary" disabled={busy} onClick={handleSyncNow}>
                  {busy ? 'Syncing…' : 'Sync now'}
                </button>
                <button type="button" className="ghost" disabled={busy} onClick={() => setView('configure')}>
                  Reconfigure
                </button>
                <button type="button" className="ghost" disabled={busy} onClick={enterChooseView}>
                  Reconnect
                </button>
                <button type="button" className="ghost" disabled={busy} onClick={handleDisconnect}>
                  Disconnect
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

export function HostedConnectorsPanel({
  api,
  orgId,
  graphs = [],
  surface = 'settings',
  navigateTo = null,
  initialOpenSource = null,
  initialOpenSeq = 0,
  initialTriggerRef = null,
  initialReturnStatus = null,
  initialReturnReason = null,
  initialOAuthPayload = null,
  onClearReturn = null,
  onCatalogChange = null,
  deferModal = false,
}) {
  const [connectors, setConnectors] = useState(null)
  const [failure, setFailure] = useState(null)
  const [openSource, setOpenSource] = useState(initialOpenSource)
  const [returnInfo, setReturnInfo] = useState(
    initialOpenSource ? { status: initialReturnStatus, reason: initialReturnReason, oauthPayload: initialOAuthPayload } : null,
  )
  const modalDialogRef = useRef(null)
  const [otherInertModalActive, setOtherInertModalActive] = useState(() => hasActiveInertModal(null))
  const lastTriggerRef = useRef(null)
  const panelRef = useRef(null)
  const mountedRef = useRef(true)
  const apiRef = useRef(api)
  const onCatalogChangeRef = useRef(onCatalogChange)
  onCatalogChangeRef.current = onCatalogChange
  const catalogReqIdRef = useRef(0)

  useEffect(() => {
    const sync = () => {
      setOtherInertModalActive(hasActiveInertModal(modalDialogRef.current))
    }
    sync()
    return subscribeActiveInertModals(sync)
  }, [])

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false; cancelDeferredRestore(lastTriggerRef) }
  }, [])
  useEffect(() => {
    apiRef.current = api
  }, [api])

  const loadCatalog = useCallback(async ({ throwOnError = false, preserveOnError = false } = {}) => {
    if (!apiRef.current) return
    const reqId = ++catalogReqIdRef.current
    try {
      const data = await apiRef.current(withOrgQuery(CONNECTOR_CATALOG_PATH, orgId), { useSession: true })
      if (!mountedRef.current || reqId !== catalogReqIdRef.current) return
      const nextList = Array.isArray(data?.connectors) ? data.connectors : []
      setFailure(null)
      setConnectors(nextList)
      onCatalogChangeRef.current?.(nextList)
    } catch (err) {
      if (!mountedRef.current || reqId !== catalogReqIdRef.current) return
      if (!preserveOnError) {
        setFailure(err)
        setConnectors(null)
        onCatalogChangeRef.current?.([])
      }
      if (throwOnError) throw err
    }
  }, [orgId])

  const hasApi = Boolean(api)
  useEffect(() => {
    if (!hasApi) return
    loadCatalog()
  }, [hasApi, loadCatalog])

  useEffect(() => {
    if (initialOpenSource) {
      cancelDeferredRestore(lastTriggerRef)
      if (initialTriggerRef?.current) {
        rememberRestoreTarget(lastTriggerRef, initialTriggerRef.current)
      }
      setOpenSource(initialOpenSource)
      setReturnInfo({ status: initialReturnStatus, reason: initialReturnReason, oauthPayload: initialOAuthPayload })
    }
  }, [initialOpenSource, initialOpenSeq, initialTriggerRef, initialReturnStatus, initialReturnReason, initialOAuthPayload])

  useEffect(() => {
    if (!openSource) return
    if (connectors !== null) {
      const found = Array.isArray(connectors) && connectors.some((c) => c.source_type === openSource)
      if (found) return
      setOpenSource(null)
      setReturnInfo(null)
      onClearReturn?.()
      if (
        typeof document !== 'undefined'
        && (!document.activeElement || document.activeElement === document.body)
        && !hasActiveInertModal()
      ) {
        deferRestoreFocus(lastTriggerRef, {
          fallback: () => {
            const target = panelRef.current?.querySelector('button')
              || document.querySelector('[data-connect-data-source="true"]')
              || document.getElementById('settings-memory-heading')
            if (target && typeof target.focus === 'function') target.focus()
          },
        })
      }
      return
    }
    if (
      failure
      && typeof document !== 'undefined'
      && (!document.activeElement || document.activeElement === document.body)
      && !hasActiveInertModal()
    ) {
      deferRestoreFocus(lastTriggerRef, {
        fallback: () => {
          const target = panelRef.current?.querySelector('button')
            || document.querySelector('[data-connect-data-source="true"]')
            || document.getElementById('settings-memory-heading')
          if (target && typeof target.focus === 'function') target.focus()
        },
      })
    }
  }, [connectors, failure, openSource, onClearReturn])

  const handleCloseModal = useCallback(() => {
    const closingSource = openSource
    setOpenSource(null)
    setReturnInfo(null)
    onClearReturn?.()
    // #17518: the deferred restore is guarded — a frame firing after the user
    // focused another control drops the restore instead of stealing focus.
    deferRestoreFocus(lastTriggerRef, {
      fallback: () => {
        const buttons = Array.from(panelRef.current?.querySelectorAll('[data-hosted-connector-key]') || [])
        const tile = closingSource
          ? buttons.find((el) => el.getAttribute('data-hosted-connector-key') === closingSource)
          : null
        const target = tile || panelRef.current?.querySelector('button')
        if (target && typeof target.focus === 'function') target.focus()
      },
    })
  }, [openSource, onClearReturn])

  const handleModalChanged = useCallback(
    () => loadCatalog({ throwOnError: true, preserveOnError: true }),
    [loadCatalog],
  )

  if (!connectors && !failure) return null
  if (isUnsupportedCatalogFailure(failure)) return null
  if (failure) {
    return (
      <div ref={panelRef} style={{ marginTop: '1rem' }}>
        <p role="alert" className="error small">
          Couldn’t load connected analytics sources.{' '}
          <button type="button" className="ghost small" onClick={() => loadCatalog()}>Retry</button>
        </p>
      </div>
    )
  }
  if (!connectors.length) return null

  const activeConnector = openSource
    ? connectors.find((c) => c.source_type === openSource) || null
    : null

  return (
    <div ref={panelRef} style={{ marginTop: '1.25rem' }}>
      <h4 style={{ margin: '0 0 0.5rem' }}>Analytics &amp; billing sources</h4>
      <ul className="integrations-grid" aria-label="Analytics and billing sources">
        {connectors.map((c) => {
          const st = connectorTileStatus(c)
          const label = connectorStatusLabel(c)
          return (
            <li key={c.source_type} className="integration-tile-cell">
              <button
                type="button"
                className={`integration-tile${activeConnector?.source_type === c.source_type ? ' active' : ''}`}
                data-hosted-connector-key={c.source_type}
                data-state={st}
                aria-haspopup="dialog"
                onClick={(e) => {
                  rememberRestoreTarget(lastTriggerRef, e.currentTarget)
                  setReturnInfo(null)
                  setOpenSource(c.source_type)
                }}
              >
                {c.icon_data_url
                  ? <img className="integration-mark" src={c.icon_data_url} alt="" aria-hidden="true" />
                  : <span className="integration-mark" aria-hidden="true">{String(c.name || '?').slice(0, 2)}</span>}
                <span className="integration-tile-body">
                  <span className="integration-name-row">
                    <span className="integration-name">{c.name}</span>
                  </span>
                  <span className="integration-badge">{label}</span>
                </span>
              </button>
            </li>
          )
        })}
      </ul>

      {activeConnector && !deferModal && !otherInertModalActive && (
        <ConnectorModal
          key={activeConnector.source_type}
          connector={activeConnector}
          api={api}
          orgId={orgId}
          graphs={graphs}
          surface={surface}
          navigateTo={navigateTo}
          initialReturnStatus={returnInfo?.status || null}
          initialReturnReason={returnInfo?.reason || null}
          initialOAuthPayload={returnInfo?.oauthPayload || null}
          onClose={handleCloseModal}
          onChanged={handleModalChanged}
          dialogRef={modalDialogRef}
        />
      )}
    </div>
  )
}
