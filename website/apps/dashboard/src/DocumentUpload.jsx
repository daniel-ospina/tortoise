import { useEffect, useId, useRef, useState } from 'react'
import { buildMapHash } from './workspaceRoute.js'
import {
  SOURCE_KIND_OPTIONS,
  UPLOAD_ACCEPT,
  defaultSourceKindForFilename,
  defaultTitleForFilename,
  sourcesEndpoint,
  summarizeUploadResult,
  uploadDocument,
  uploadErrorMessage,
  uploadOutcome,
  validateUploadFile,
} from './documentUpload.js'

function statusLabel(item) {
  if (item.status === 'uploading') return `Uploading… ${item.progress}%`
  if (item.status === 'done') return item.result?.outcome?.label || 'Ingested'
  if (item.status === 'error') return 'Failed'
  return 'Queued'
}

function mapLink({ orgId, graphId, entityId }) {
  return buildMapHash({ kind: 'entity', id: entityId, orgId, graphId })
}

export function DocumentUpload({
  orgId = '',
  graphId = 'default',
  graphs = [],
  fetchImpl = null,
  uploadImpl = null,
  onUploaded = null,
} = {}) {
  const headingId = useId()
  const inputRef = useRef(null)
  const nextIdRef = useRef(1)
  const busyRef = useRef(false)
  const sourcesSeqRef = useRef(0)
  const uploadTargetRef = useRef({ orgId, graphId: String(graphId || 'default') })
  const [items, setItems] = useState([])
  const [dragActive, setDragActive] = useState(false)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [targetGraphId, setTargetGraphId] = useState(String(graphId || 'default'))
  const [sources, setSources] = useState([])
  const [sourcesLoading, setSourcesLoading] = useState(false)
  const [sourcesError, setSourcesError] = useState('')

  const graphChoices = Array.isArray(graphs)
    ? graphs.filter((g) => g && (g.graph_id || g.id))
    : []

  useEffect(() => {
    const next = String(graphId || 'default')
    uploadTargetRef.current = { orgId, graphId: next }
    setTargetGraphId(next)
  }, [graphId, orgId])

  async function refreshSources() {
    const doFetch = fetchImpl || (typeof globalThis.fetch === 'function' ? globalThis.fetch.bind(globalThis) : null)
    if (!orgId || typeof doFetch !== 'function') return
    const seq = ++sourcesSeqRef.current
    setSourcesLoading(true)
    setSourcesError('')
    try {
      const res = await doFetch(sourcesEndpoint({ orgId, graphId: targetGraphId }), { credentials: 'same-origin' })
      const data = await res.json().catch(() => null)
      if (seq !== sourcesSeqRef.current) return
      if (!res.ok) throw new Error(uploadErrorMessage(data, res.status))
      setSources(Array.isArray(data?.documents) ? data.documents : [])
    } catch (err) {
      if (seq !== sourcesSeqRef.current) return
      setSourcesError(err?.message || 'Could not load uploaded sources.')
    } finally {
      if (seq === sourcesSeqRef.current) setSourcesLoading(false)
    }
  }

  useEffect(() => {
    let cancelled = false
    if (!orgId) return undefined
    const doFetch = fetchImpl || (typeof globalThis.fetch === 'function' ? globalThis.fetch.bind(globalThis) : null)
    if (typeof doFetch !== 'function') return undefined
    const seq = ++sourcesSeqRef.current
    setSources([])
    setSourcesLoading(true)
    setSourcesError('')
    doFetch(sourcesEndpoint({ orgId, graphId: targetGraphId }), { credentials: 'same-origin' })
      .then(async (res) => {
        const data = await res.json().catch(() => null)
        if (!res.ok) throw new Error(uploadErrorMessage(data, res.status))
        if (!cancelled && seq === sourcesSeqRef.current) {
          setSources(Array.isArray(data?.documents) ? data.documents : [])
        }
      })
      .catch((err) => {
        if (!cancelled && seq === sourcesSeqRef.current) {
          setSourcesError(err?.message || 'Could not load uploaded sources.')
        }
      })
      .finally(() => {
        if (!cancelled && seq === sourcesSeqRef.current) setSourcesLoading(false)
      })
    return () => { cancelled = true }
  }, [orgId, fetchImpl, targetGraphId])

  function updateItem(id, patch) {
    setItems((prev) => prev.map((it) => (it.id === id ? { ...it, ...patch } : it)))
  }

  function addFiles(fileList) {
    const files = Array.from(fileList || [])
    if (files.length === 0) return
    setNotice('')
    setItems((prev) => {
      const next = [...prev]
      for (const file of files) {
        const validationError = validateUploadFile(file)
        next.push({
          id: nextIdRef.current++,
          file,
          title: defaultTitleForFilename(file?.name || ''),
          sourceKind: defaultSourceKindForFilename(file?.name || ''),
          sourceDate: '',
          status: validationError ? 'error' : 'queued',
          progress: 0,
          error: validationError || '',
          validationError: Boolean(validationError),
          result: null,
        })
      }
      return next
    })
  }

  async function uploadOne(item) {
    if (!item || item.validationError) return
    updateItem(item.id, { status: 'uploading', progress: 0, error: '', result: null })
    const impl = uploadImpl || uploadDocument
    const uploadTarget = { orgId, graphId: targetGraphId }
    try {
      const rawResult = await impl({
        file: item.file,
        filename: item.file?.name || item.title,
        title: item.title,
        sourceKind: item.sourceKind,
        sourceDate: item.sourceDate,
        orgId: uploadTarget.orgId,
        graphId: uploadTarget.graphId,
        fetchImpl,
        onProgress: (pct) => updateItem(item.id, { progress: Math.max(0, Math.min(100, Number(pct) || 0)) }),
      })
      const summary = summarizeUploadResult(rawResult)
      const outcome = uploadOutcome(summary)
      const result = { ...summary, outcome, ...uploadTarget }
      if (outcome.kind === 'error') {
        updateItem(item.id, {
          status: 'error', progress: 0, result, error: outcome.message,
        })
        return
      }
      updateItem(item.id, { status: 'done', progress: 100, result, error: '' })
      if (typeof onUploaded === 'function') {
        onUploaded(rawResult, { ...result, file: item.file, itemId: item.id })
      }
      // Only refresh the list the upload actually targeted; a graph/org switch
      // while a slow upload was in flight has its own effect-owned read.
      const liveTarget = uploadTargetRef.current
      if (liveTarget.orgId === uploadTarget.orgId
          && liveTarget.graphId === uploadTarget.graphId) {
        void refreshSources()
      }
    } catch (err) {
      updateItem(item.id, {
        status: 'error',
        error: err?.message || 'Upload failed — try again.',
        progress: 0,
      })
    }
  }

  async function startUpload() {
    if (busyRef.current) return
    const queue = items.filter((it) => it.status === 'queued' && !it.validationError)
    if (queue.length === 0) return
    busyRef.current = true
    setBusy(true)
    setNotice('')
    try {
      for (const item of queue) {
        await uploadOne(item)
      }
    } finally {
      busyRef.current = false
      setBusy(false)
    }
  }

  async function retryItem(id) {
    if (busyRef.current) return
    const item = items.find((it) => it.id === id)
    if (!item || item.validationError) return
    busyRef.current = true
    setBusy(true)
    try {
      await uploadOne(item)
    } finally {
      busyRef.current = false
      setBusy(false)
    }
  }

  function removeItem(id) {
    if (busyRef.current) return
    setItems((prev) => prev.filter((it) => it.id !== id))
  }

  function onDrop(event) {
    event.preventDefault()
    setDragActive(false)
    if (busyRef.current) return
    addFiles(event.dataTransfer?.files)
  }

  const queuedCount = items.filter((it) => it.status === 'queued' && !it.validationError).length

  return (
    <section className="document-upload" aria-labelledby={headingId}>
      <h4 id={headingId}>Upload files</h4>
      <p className="dim small">
        Drag and drop or choose PDFs, DOCX, HTML, Markdown/TXT, VTT/SRT meeting transcripts,
        CSV/TSV, or spreadsheets (XLSX, XLS, XLSM, XLSB, ODS). Up to 10 MB per file.
      </p>

      {graphChoices.length > 0 && (
        <label className="small" style={{ display: 'block', marginBottom: '0.5rem' }}>
          Target graph{' '}
          <select
            aria-label="Target graph"
            value={targetGraphId}
            disabled={busy}
            onChange={(e) => {
              const next = e.target.value
              uploadTargetRef.current = { orgId, graphId: next }
              setTargetGraphId(next)
            }}
          >
            <option value="default">Default graph</option>
            {graphChoices.map((g) => {
              const value = String(g.graph_id || g.id)
              return (
                <option key={value} value={value}>
                  {g.name || value}
                </option>
              )
            })}
          </select>
        </label>
      )}

      <div
        className={`upload-dropzone${dragActive ? ' drag-active' : ''}`}
        data-testid="upload-dropzone"
        style={{
          border: `1px dashed ${dragActive ? 'var(--accent)' : 'rgba(255,255,255,0.2)'}`,
          borderRadius: 8,
          padding: '0.75rem',
          marginBottom: '0.5rem',
        }}
        onDragOver={(e) => { e.preventDefault(); setDragActive(true) }}
        onDragLeave={(e) => { e.preventDefault(); setDragActive(false) }}
        onDrop={onDrop}
      >
        <p className="dim small" style={{ margin: 0 }}>Drop files here</p>
        <input
          ref={inputRef}
          type="file"
          multiple
          accept={UPLOAD_ACCEPT}
          aria-label="Choose files to upload"
          disabled={busy}
          onChange={(e) => {
            addFiles(e.target.files)
            if (inputRef.current) inputRef.current.value = ''
          }}
        />
      </div>

      {notice && <p className="dim small" role="status">{notice}</p>}

      {items.length > 0 && (
        <ul aria-label="Upload queue" style={{ listStyle: 'none', padding: 0, margin: '0.5rem 0' }}>
          {items.map((item) => (
            <li key={item.id} style={{ marginBottom: '0.6rem', borderTop: '1px solid rgba(255,255,255,0.08)', paddingTop: '0.5rem' }}>
              <div className="row" style={{ alignItems: 'baseline', gap: '0.5rem', flexWrap: 'wrap' }}>
                <strong>{item.file?.name || item.title}</strong>
                <span className="dim small">{statusLabel(item)}</span>
              </div>
              {item.status === 'uploading' && (
                <progress max="100" value={item.progress} aria-label={`Upload progress for ${item.file?.name || item.title}`} />
              )}
              {item.status !== 'done' && !item.validationError && (
                <div className="row" style={{ gap: '0.4rem', flexWrap: 'wrap', marginTop: '0.25rem' }}>
                  <input
                    type="text"
                    aria-label={`Title for ${item.file?.name || item.title}`}
                    placeholder="Title"
                    value={item.title}
                    disabled={busy || item.status === 'uploading'}
                    onChange={(e) => updateItem(item.id, { title: e.target.value })}
                  />
                  <select
                    aria-label={`Source kind for ${item.file?.name || item.title}`}
                    value={item.sourceKind}
                    disabled={busy || item.status === 'uploading'}
                    onChange={(e) => updateItem(item.id, { sourceKind: e.target.value })}
                  >
                    {SOURCE_KIND_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                    ))}
                  </select>
                  <input
                    type="date"
                    aria-label={`Source date for ${item.file?.name || item.title}`}
                    value={item.sourceDate}
                    disabled={busy || item.status === 'uploading'}
                    onChange={(e) => updateItem(item.id, { sourceDate: e.target.value })}
                  />
                </div>
              )}
              {item.status === 'error' && item.error && (
                <p className="error small" role="alert" style={{ margin: '0.25rem 0' }}>{item.error}</p>
              )}
              {item.status === 'done' && item.result && (() => {
                const outcome = item.result.outcome || uploadOutcome(item.result)
                const linkOrg = item.result.orgId ?? orgId
                const linkGraph = item.result.graphId ?? targetGraphId
                const notices = [...(item.result.failedSections || []), ...(item.result.warnings || [])]
                return (
                  <div className="dim small" style={{ marginTop: '0.25rem' }}>
                    <p style={{ margin: '0.25rem 0' }}>
                      {outcome.message}
                      {item.result.redactions > 0 ? ` ${item.result.redactions} secret${item.result.redactions === 1 ? '' : 's'} redacted.` : ''}
                    </p>
                    {notices.length > 0 && (
                      <ul className="dim small" style={{ margin: '0.25rem 0', paddingLeft: '1rem' }}>
                        {notices.slice(0, 3).map((notice, index) => (
                          <li key={index}>{notice}</li>
                        ))}
                      </ul>
                    )}
                    {(item.result.pointIds.length > 0 || item.result.sourceUrl) && (
                      <div className="row" style={{ gap: '0.5rem', flexWrap: 'wrap' }}>
                        {item.result.pointIds.length > 0 && (
                          <a href={mapLink({ orgId: linkOrg, graphId: linkGraph, entityId: item.result.pointIds[0] })}>
                            Open extracted claim in Business Map
                          </a>
                        )}
                        {item.result.sourceUrl && (
                          <a href={mapLink({ orgId: linkOrg, graphId: linkGraph, entityId: item.result.sourceUrl })}>
                            View source in Business Map
                          </a>
                        )}
                      </div>
                    )}
                  </div>
                )
              })()}
              <div className="row" style={{ gap: '0.4rem', marginTop: '0.25rem' }}>
                {item.status === 'error' && !item.validationError && (
                  <button type="button" className="ghost small" disabled={busy} onClick={() => retryItem(item.id)}>
                    Retry
                  </button>
                )}
                <button type="button" className="ghost small" disabled={busy} onClick={() => removeItem(item.id)}>
                  Remove
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}

      <div className="row" style={{ gap: '0.5rem', alignItems: 'center' }}>
        <button
          type="button"
          className="btn-primary small"
          disabled={busy || queuedCount === 0}
          onClick={startUpload}
        >
          {busy ? 'Uploading…' : queuedCount === 0 ? 'Upload files' : `Upload ${queuedCount} file${queuedCount === 1 ? '' : 's'}`}
        </button>
        {items.length > 0 && (
          <button
            type="button"
            className="ghost small"
            disabled={busy}
            onClick={() => setItems([])}
          >
            Clear list
          </button>
        )}
      </div>

      <div style={{ marginTop: '0.75rem' }}>
        <h5 className="small" style={{ marginBottom: '0.25rem' }}>Uploaded sources</h5>
        {sourcesLoading && <p className="dim small">Loading uploaded sources…</p>}
        {sourcesError && (
          <p className="dim small">
            {sourcesError}{' '}
            <button type="button" className="ghost small" onClick={refreshSources}>Retry</button>
          </p>
        )}
        {!sourcesLoading && !sourcesError && sources.length === 0 && (
          <p className="dim small">No document sources yet.</p>
        )}
        {sources.length > 0 && (
          <ul aria-label="Uploaded sources" style={{ paddingLeft: '1rem', margin: 0 }}>
            {sources.slice(0, 10).map((source) => {
              const url = String(source?.url || '')
              const label = String(source?.title || url)
              const kind = source?.source_kind || source?.sourceKind || ''
              return (
                <li key={url} className="small">
                  <a href={mapLink({ orgId, graphId: targetGraphId, entityId: url })}>{label}</a>
                  {kind ? ` · ${kind}` : ''}
                  {source?.source_date ? ` · ${source.source_date}` : ''}
                  {source?.points != null ? ` · ${source.points} claim${source.points === 1 ? '' : 's'}` : ''}
                </li>
              )
            })}
          </ul>
        )}
      </div>
    </section>
  )
}
