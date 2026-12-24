import React, { useEffect, useEffectEvent, useRef, useState } from 'react'
import {
  applyBackgroundInert,
  containTabFocus,
  rememberRestoreTarget,
  restoreFocus,
} from './dialogFocus.js'
import {
  CONNECTOR_CATALOG_PATH,
  areRequiredConfigFieldsSet,
  buildPreviewSignature,
  canConfirmConnectorConfig,
  connectorStatusLabel,
  connectorTileStatus,
  formatConnectorMetricValue,
  humanizeSlug,
  initialMethodId,
  isMethodFormComplete,
  isUnsupportedCatalogFailure,
  safeConnectorApiPath,
  safeExternalRedirect,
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

function previewRowValue(row) {
  return formatConnectorMetricValue(row)
}

function ConnectorModal({
  connector,
  api,
  orgId,
  graphs,
  initialReturnStatus,
  initialReturnReason,
  initialOAuthPayload,
  onClose,
  onChanged,
}) {
  const methods = Array.isArray(connector?.connection_methods) ? connector.connection_methods : []
  const setup = connector?.setup && typeof connector.setup === 'object' ? connector.setup : null
  const [view, setView] = useState(
    connector?.connected ? (connector?.configured ? 'manage' : 'configure') : 'choose',
  )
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
    ...defaultValuesFromFields(setup?.fields),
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
  const dialogRef = useRef(null)
  const closeRef = useRef(null)
  const inertReleaseRef = useRef(null)
  const lastParentValRef = useRef({})

  const selectedMethod = methods.find((m) => m.id === selectedMethodId) || methods[0] || null

  const closeModal = useEffectEvent(() => {
    if (inertReleaseRef.current) {
      inertReleaseRef.current()
      inertReleaseRef.current = null
    }
    onClose()
  })

  useEffect(() => {
    const el = dialogRef.current
    let release = null
    if (el && typeof document !== 'undefined') {
      release = applyBackgroundInert(el, document)
      inertReleaseRef.current = release
    }
    const onKeyDown = (e) => {
      if (e.key === 'Escape') closeModal()
    }
    document.addEventListener('keydown', onKeyDown)
    if (closeRef.current && typeof closeRef.current.focus === 'function') {
      closeRef.current.focus()
    } else if (el && typeof el.focus === 'function') {
      el.focus()
    }
    return () => {
      document.removeEventListener('keydown', onKeyDown)
      inertReleaseRef.current = null
      if (release) release()
    }
  }, [])

  const loadSetupMetadata = useEffectEvent(async () => {
    const safeUrl = safeConnectorApiPath(setup?.discover_url)
    if (!safeUrl) return
    setBusy(true)
    setError('')
    try {
      const data = await api(withOrgQuery(safeUrl, orgId), { useSession: true })
      setSetupData(data)
      if (data && typeof data === 'object') {
        setConfigValues((prev) => {
          const next = { ...prev }
          for (const f of Array.isArray(setup.fields) ? setup.fields : []) {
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
      setError(err?.message || 'Could not load connector options.')
    } finally {
      setBusy(false)
    }
  })

  useEffect(() => {
    if (view === 'configure' && connector?.connected && setup?.discover_url && !setupData) {
      loadSetupMetadata()
    }
  }, [view, connector?.connected, setup?.discover_url, setupData])

  const loadDependentOptions = useEffectEvent(async (field, parentVal) => {
    if (!field?.options_url_template || !parentVal) return
    const url = safeConnectorApiPath(
      field.options_url_template.replace('{value}', encodeURIComponent(String(parentVal))),
    )
    if (!url) return
    try {
      const data = await api(withOrgQuery(url, orgId), { useSession: true })
      const key = field.options_response_key
      const list = key && Array.isArray(data?.[key]) ? data[key] : (Array.isArray(data) ? data : [])
      setDependentOptions((prev) => ({ ...prev, [field.options_group || field.name]: list }))
    } catch (err) {
      setError(err?.message || 'Could not load options for the selected item.')
    }
  })

  useEffect(() => {
    if (view !== 'configure' || !setup?.fields) return
    for (const field of setup.fields) {
      if (field?.depends_on && field?.options_url_template) {
        const parentVal = configValues[field.depends_on]
        const prevVal = lastParentValRef.current[field.name]
        if (parentVal && parentVal !== prevVal) {
          lastParentValRef.current[field.name] = parentVal
          loadDependentOptions(field, parentVal)
        } else if (!parentVal && prevVal) {
          lastParentValRef.current[field.name] = ''
          setDependentOptions((prev) => ({ ...prev, [field.options_group || field.name]: [] }))
        }
      }
    }
  }, [view, setup?.fields, configValues])

  async function handleOAuthStart(method) {
    const safeStart = safeConnectorApiPath(method?.start_url)
    if (busy || !safeStart) return
    setBusy(true)
    setError('')
    try {
      const payload = {}
      if (method.region_field?.name) {
        payload[method.region_field.name] = regionValues[method.id] || method.region_field.default
      }
      const res = await api(withOrgQuery(safeStart, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify(payload),
      })
      const target = safeExternalRedirect(res?.auth_url)
      if (!target) {
        throw new Error('Server did not return a valid HTTPS authorization URL.')
      }
      if (res?.oauth_tx && typeof window !== 'undefined' && window.sessionStorage) {
        window.sessionStorage.setItem(`hosted_oauth_tx:${connector.source_type}`, String(res.oauth_tx))
      }
      window.location.assign(target)
    } catch (err) {
      setError(err?.message || 'Could not start authorization.')
      setBusy(false)
    }
  }

  async function handleFormConnect(method, e) {
    e.preventDefault()
    const safeSubmit = safeConnectorApiPath(method?.submit_url)
    if (busy || !safeSubmit) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const payload = {}
      for (const f of Array.isArray(method.fields) ? method.fields : []) {
        payload[f.name] = String(formValues[f.name] || '').trim()
      }
      await api(withOrgQuery(safeSubmit, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify(payload),
      })
      setFormValues({})
      setSetupData(null)
      setPreview(null)
      setPreviewSig('')
      setNotice('Connected. Review your settings and preview before saving.')
      await onChanged?.()
      setView('configure')
    } catch (err) {
      setError(err?.message || 'Connection failed. Check your URL and read-only permissions.')
    } finally {
      setBusy(false)
    }
  }

  async function handlePreview() {
    const safePreview = safeConnectorApiPath(setup?.preview_url)
    if (!safePreview || busy) return
    setBusy(true)
    setError('')
    try {
      const res = await api(withOrgQuery(safePreview, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify(configValues),
      })
      setPreview(res)
      setPreviewSig(buildPreviewSignature(configValues))
    } catch (err) {
      setPreview(null)
      setPreviewSig('')
      setError(err?.message || 'Preview failed.')
    } finally {
      setBusy(false)
    }
  }

  const oauthCompletedRef = useRef(false)
  const completePendingOAuth = useEffectEvent(async (payload) => {
    const oauthMethod = methods.find((m) => m?.kind === 'oauth' && m?.complete_url)
    const safeComplete = safeConnectorApiPath(oauthMethod?.complete_url)
    if (!safeComplete) {
      setError('This connector does not support browser-bound OAuth completion.')
      return
    }
    const txKey = `hosted_oauth_tx:${connector.source_type}`
    let oauthTx = ''
    try {
      oauthTx = (typeof window !== 'undefined' && window.sessionStorage?.getItem(txKey)) || ''
      if (typeof window !== 'undefined' && window.sessionStorage) window.sessionStorage.removeItem(txKey)
    } catch {
      oauthTx = ''
    }
    if (!oauthTx) {
      setError('Sign-in session did not match this browser tab. Please start the connection again.')
      return
    }
    setBusy(true)
    setError('')
    try {
      await api(withOrgQuery(safeComplete, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify({ code: payload.code, state: payload.state, oauth_tx: oauthTx }),
      })
      setSetupData(null)
      setPreview(null)
      setPreviewSig('')
      setNotice('Connected. Review your settings and preview before saving.')
      await onChanged?.()
      setView('configure')
    } catch (err) {
      setError(err?.message || 'Could not complete authorization. Please try again.')
    } finally {
      setBusy(false)
    }
  })

  useEffect(() => {
    if (initialOAuthPayload && !oauthCompletedRef.current) {
      oauthCompletedRef.current = true
      completePendingOAuth(initialOAuthPayload)
    }
  }, [initialOAuthPayload])

  async function handleConfirm() {
    const safeConfirm = safeConnectorApiPath(setup?.confirm_url)
    if (!safeConfirm || busy) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const payload = {
        ...configValues,
        ...(preview?.preview_ticket ? { preview_ticket: preview.preview_ticket } : {}),
      }
      const res = await api(withOrgQuery(safeConfirm, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify(payload),
      })
      setNotice(`Saved and synced (${res?.readings_projected ?? 0} readings).`)
      await onChanged?.()
      setView('manage')
    } catch (err) {
      setError(err?.message || 'Could not save and sync.')
    } finally {
      setBusy(false)
    }
  }

  async function handleSyncNow() {
    const safeSync = safeConnectorApiPath(setup?.sync_url)
    if (!safeSync || busy) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const res = await api(withOrgQuery(safeSync, orgId), {
        method: 'POST',
        useSession: true,
        body: JSON.stringify({}),
      })
      setNotice(`Synced (${res?.readings_projected ?? 0} readings).`)
      await onChanged?.()
    } catch (err) {
      setError(err?.message || 'Sync failed.')
    } finally {
      setBusy(false)
    }
  }

  async function handleDisconnect() {
    const safeDisconnect = safeConnectorApiPath(setup?.disconnect_url)
    if (!safeDisconnect || busy) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      await api(withOrgQuery(safeDisconnect, orgId), {
        method: 'DELETE',
        useSession: true,
      })
      await onChanged?.()
      closeModal()
    } catch (err) {
      setError(err?.message || 'Could not disconnect.')
    } finally {
      setBusy(false)
    }
  }

  const configFields = Array.isArray(setup?.fields) ? setup.fields : []
  const previewReady = areRequiredConfigFieldsSet(configFields, configValues)
  const confirmReady = canConfirmConnectorConfig({
    fields: configFields,
    values: configValues,
    preview,
    previewSignature: previewSig,
  })

  function renderConfigField(field) {
    const val = configValues[field.name] ?? ''
    const update = (nextVal) => setConfigValues((prev) => ({ ...prev, [field.name]: nextVal }))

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
            onChange={(e) => {
              const next = e.target.value
              const match = options.find((o) => o.value === next)
              setConfigValues((prev) => ({
                ...prev,
                [field.name]: next,
                ...(match?.timezone && !prev.timezone_name ? { timezone_name: match.timezone } : {}),
              }))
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
          <input type="checkbox" checked={Boolean(val)} onChange={(e) => update(e.target.checked)} />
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
          placeholder={field.placeholder || ''}
          onChange={(e) => update(field.type === 'number' ? Number(e.target.value) : e.target.value)}
          style={{ width: '100%' }}
        />
      </label>
    )
  }

  return (
    <div
      className="integration-source-modal-backdrop"
      role="presentation"
      onClick={(e) => { if (e.target === e.currentTarget) closeModal() }}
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
          <button ref={closeRef} type="button" className="ghost small" onClick={() => closeModal()} aria-label="Close">Close</button>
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
                    onChange={(e) => setConfigValues((prev) => ({ ...prev, graph_id: e.target.value }))}
                    style={{ width: '100%' }}
                  >
                    {graphs.map((g) => <option key={g.id} value={g.id}>{g.name || g.id}</option>)}
                  </select>
                </label>
              )}

              {setup?.fields?.map(renderConfigField)}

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
                <button type="button" className="ghost small" onClick={() => setView('choose')}>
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
                <button type="button" className="ghost" disabled={busy} onClick={() => setView('choose')}>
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
  initialOpenSource = null,
  initialReturnStatus = null,
  initialReturnReason = null,
  initialOAuthPayload = null,
  onClearReturn = null,
}) {
  const [connectors, setConnectors] = useState(null)
  const [failure, setFailure] = useState(null)
  const [openSource, setOpenSource] = useState(initialOpenSource)
  const [returnInfo, setReturnInfo] = useState(
    initialOpenSource ? { status: initialReturnStatus, reason: initialReturnReason, oauthPayload: initialOAuthPayload } : null,
  )
  const lastTriggerRef = useRef(null)

  const loadCatalog = useEffectEvent(async () => {
    try {
      const data = await api(withOrgQuery(CONNECTOR_CATALOG_PATH, orgId), { useSession: true })
      setFailure(null)
      setConnectors(Array.isArray(data?.connectors) ? data.connectors : [])
    } catch (err) {
      setFailure(err)
      setConnectors(null)
    }
  })

  useEffect(() => {
    if (!api) return
    loadCatalog()
  }, [api, orgId])

  useEffect(() => {
    if (initialOpenSource) {
      setOpenSource(initialOpenSource)
      setReturnInfo({ status: initialReturnStatus, reason: initialReturnReason, oauthPayload: initialOAuthPayload })
    }
  }, [initialOpenSource, initialReturnStatus, initialReturnReason, initialOAuthPayload])

  if (!connectors && !failure) return null
  if (isUnsupportedCatalogFailure(failure)) return null
  if (failure) {
    return (
      <div style={{ marginTop: '1rem' }}>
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
    <div style={{ marginTop: '1.25rem' }}>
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

      {activeConnector && (
        <ConnectorModal
          key={activeConnector.source_type}
          connector={activeConnector}
          api={api}
          orgId={orgId}
          graphs={graphs}
          initialReturnStatus={returnInfo?.status || null}
          initialReturnReason={returnInfo?.reason || null}
          initialOAuthPayload={returnInfo?.oauthPayload || null}
          onClose={() => {
            setOpenSource(null)
            setReturnInfo(null)
            onClearReturn?.()
            requestAnimationFrame(() => restoreFocus(lastTriggerRef))
          }}
          onChanged={() => loadCatalog()}
        />
      )}
    </div>
  )
}
