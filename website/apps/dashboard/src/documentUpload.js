// #17486: pure helpers for the Dashboard document upload door.
export const UPLOAD_ACCEPT = '.pdf,.docx,.html,.htm,.md,.txt,.csv,.tsv,.xlsx,.xls,.xlsm,.xlsb,.ods,.vtt,.srt'
export const MAX_UPLOAD_BYTES = 10_000_000
export const SUPPORTED_UPLOAD_EXTENSIONS = [
  '.pdf', '.docx', '.html', '.htm', '.md', '.txt', '.csv', '.tsv',
  '.xlsx', '.xls', '.xlsm', '.xlsb', '.ods', '.vtt', '.srt',
]
export const SOURCE_KIND_OPTIONS = [
  { value: 'document', label: 'Document' },
  { value: 'meeting_transcript', label: 'Meeting transcript' },
  { value: 'spreadsheet', label: 'Spreadsheet' },
]

const TRANSCRIPT_EXTENSIONS = new Set(['.vtt', '.srt'])
const SPREADSHEET_EXTENSIONS = new Set([
  '.csv', '.tsv', '.xlsx', '.xls', '.xlsm', '.xlsb', '.ods',
])

export function fileExtension(filename) {
  const base = String(filename || '').trim().replace(/\\/g, '/').split('/').pop() || ''
  const idx = base.lastIndexOf('.')
  return idx > 0 ? base.slice(idx).toLowerCase() : ''
}

export function defaultSourceKindForFilename(filename) {
  const ext = fileExtension(filename)
  if (TRANSCRIPT_EXTENSIONS.has(ext)) return 'meeting_transcript'
  if (SPREADSHEET_EXTENSIONS.has(ext)) return 'spreadsheet'
  return 'document'
}

export function defaultTitleForFilename(filename) {
  const base = String(filename || '').trim().replace(/\\/g, '/').split('/').pop() || ''
  const idx = base.lastIndexOf('.')
  return idx > 0 ? base.slice(0, idx) : base
}

export function validateUploadFile(file) {
  const name = String(file?.name || '').trim()
  if (!name) return 'That file has no name.'
  const ext = fileExtension(name)
  if (!SUPPORTED_UPLOAD_EXTENSIONS.includes(ext)) {
    return `Unsupported file type${ext ? ` (${ext})` : ''} — upload PDF, DOCX, HTML, Markdown/TXT, CSV/TSV, XLSX/XLS/XLSM/XLSB/ODS, or VTT/SRT transcripts.`
  }
  const size = Number(file?.size || 0)
  if (size <= 0) return 'That file is empty.'
  if (size > MAX_UPLOAD_BYTES) {
    const mb = (size / (1024 * 1024)).toFixed(1)
    return `That file is ${mb} MB — the upload limit is 10 MB per file.`
  }
  return null
}

export function uploadEndpoint({ orgId = '', graphId = 'default', baseUrl = '/api' } = {}) {
  const graph = String(graphId || 'default').trim() || 'default'
  const params = new URLSearchParams()
  if (orgId) params.set('org_id', String(orgId))
  const qs = params.toString()
  return `${baseUrl}/v1/graphs/${encodeURIComponent(graph)}/documents${qs ? `?${qs}` : ''}`
}

export function sourcesEndpoint({ orgId = '', graphId = 'default', baseUrl = '/api', limit = 20 } = {}) {
  const graph = String(graphId || 'default').trim() || 'default'
  const params = new URLSearchParams()
  if (orgId) params.set('org_id', String(orgId))
  params.set('limit', String(limit))
  return `${baseUrl}/v1/graphs/${encodeURIComponent(graph)}/documents?${params.toString()}`
}

export function fileToBase64(file) {
  if (typeof FileReader !== 'undefined' && typeof FileReader.prototype?.readAsDataURL === 'function') {
    return new Promise((resolve, reject) => {
      const reader = new FileReader()
      reader.onerror = () => reject(new Error('Could not read that file.'))
      reader.onload = () => {
        const text = String(reader.result || '')
        const comma = text.indexOf(',')
        resolve(comma >= 0 ? text.slice(comma + 1) : '')
      }
      reader.readAsDataURL(file)
    })
  }
  if (typeof file?.arrayBuffer === 'function') {
    return file.arrayBuffer().then((buf) => {
      let binary = ''
      const bytes = new Uint8Array(buf)
      for (let i = 0; i < bytes.length; i += 1) binary += String.fromCharCode(bytes[i])
      return btoa(binary)
    })
  }
  return Promise.reject(new Error('Could not read that file.'))
}

function parseJsonSafe(text) {
  try { return JSON.parse(text) } catch { return null }
}

const REASON_COPY = Object.freeze({
  scanned_pdf_no_text: "This PDF is a scan and OCR didn't produce usable text — upload a clearer scan or the source text.",
  pdf_ocr_page_limit: 'This scanned PDF is over the OCR limit (5 pages or its pixel budget) — split it and upload the pages you need.',
  pdf_ocr_failed: "We couldn't read this scanned PDF with OCR. Try a clearer scan or the source text.",
  encrypted_pdf: 'This PDF is password-protected — remove the password and upload it again.',
  corrupt_document: "This file looks corrupt or truncated — re-export it and try again.",
  zip_bomb_refused: 'This file was refused because it expands too far — re-export it as a normal document.',
  empty_document: 'This file contains no text to extract.',
  payload_too_large: 'This file is over the ingestion size limit — split it and upload the parts.',
  unsupported_format: "That file type isn't supported yet.",
})

function statusCopy(status) {
  if (status === 401) return 'Your session expired — sign in and try again.'
  if (status === 403) return "You don't have permission to upload files to this graph."
  if (status === 402) return 'Your Organization has reached its ingestion limit.'
  if (status === 413) return 'This upload is too large — split the file and try again.'
  if (status === 422) return "That file couldn't be read — check it and try again."
  if (status === 429) return 'The service is busy right now — try again in a moment.'
  if (status >= 500) return 'Something went wrong while ingesting — try again.'
  return 'Upload failed — try again.'
}

export function uploadErrorMessage(data, status) {
  const detail = data && typeof data === 'object' ? data.detail : null
  const detailObject = detail && typeof detail === 'object' ? detail : null
  const reason = detailObject ? detailObject.reason : null
  // Prefer the server's own customer-facing sentence (e.g. "OCR is not enabled
  // on this server — install the ocr extra") over a generic reason label.
  const detailText = typeof detail === 'string' ? detail.trim() : ''
  // The BFF puts an upstream 5xx/429 body (often raw JSON/HTML) in `detail`;
  // never render that payload to the customer.
  const rawPayloadDetail = /^[\[{<]/.test(detailText)
  // Curated reason copy wins over server/provider prose so deployment facts or
  // raw exception text can never become the customer-facing alert.
  if (reason && REASON_COPY[reason]) return REASON_COPY[reason]
  const serverMessage =
    (detailObject && (detailObject.message || detailObject.error)) ||
    (!rawPayloadDetail ? detailText : '') ||
    (data && typeof data === 'object' && typeof data.message === 'string' && data.message) ||
    ''
  if (serverMessage && typeof serverMessage === 'string' && serverMessage.trim()) {
    return serverMessage
  }
  // The BFF proxy emits machine tokens like "not_signed_in"/"upstream_unavailable";
  // they are not customer copy, so fall through to the status-specific sentence.
  const rawError = data && typeof data === 'object' && typeof data.error === 'string'
    ? data.error : ''
  if (rawError && /[A-Z]/.test(rawError) && !/^[a-z0-9_]+$/.test(rawError)) return rawError
  if (reason && REASON_COPY[reason]) return REASON_COPY[reason]
  return statusCopy(status)
}

const DOCUMENT_WARNING_COPY = Object.freeze({
  ocr_pages: (n) => `OCR was used on ${n} page${n === 1 ? '' : 's'}.`,
  unreadable_pages: (n) => `${n} page${n === 1 ? '' : 's'} could not be read and ${n === 1 ? 'was' : 'were'} skipped.`,
  pages_with_images: (n) => `${n} page${n === 1 ? '' : 's'} ${n === 1 ? 'contains' : 'contain'} images that were not OCR'd.`,
  cues: (n) => `${n} transcript cue${n === 1 ? '' : 's'} read.`,
  speaker_turns: (n) => `${n} speaker turn${n === 1 ? '' : 's'} preserved.`,
})

export function formatUploadWarning(token) {
  const raw = String(token || '')
  const match = /^([a-z_]+):(\d+)$/.exec(raw)
  if (!match) return raw
  const render = DOCUMENT_WARNING_COPY[match[1]]
  return render ? render(Number(match[2])) : raw
}

export function summarizeUploadResult(result) {
  const body = result && typeof result === 'object' ? result : {}
  const pointIds = Array.isArray(body.point_ids)
    ? body.point_ids.filter((id) => typeof id === 'string' && id.trim())
    : []
  return {
    title: String(body.title || ''),
    sourceUrl: String(body.source_url || ''),
    status: String(body.status || ''),
    points: Number(body.points || 0),
    operators: Number(body.operators || 0),
    pointIds,
    format: body.document?.format || body.tabular_metadata?.kind || '',
    failedSections: Array.isArray(body.failed_sections)
      ? body.failed_sections.map((entry) => String(entry))
      : [],
    warnings: [
      ...(Array.isArray(body.warnings) ? body.warnings : []),
      ...(Array.isArray(body.document?.warnings) ? body.document.warnings : []),
    ].map(formatUploadWarning),
    budgetExhausted: Boolean(body.budget_exhausted),
    budgetUnmeasured: Boolean(body.budget_unmeasured),
    redactions: Number(body.capture_redactions || 0),
  }
}

// The HTTP 200 receipt can still say the extraction did not fully succeed
// (failed/partial/stored_pending), so the per-file surface must show the
// receipt's outcome rather than a generic "Ingested".
export function uploadOutcome(summary) {
  const points = Number(summary?.points || 0)
  const claimWord = points === 1 ? 'claim' : 'claims'
  switch (String(summary?.status || '')) {
    case 'extracted':
      return { kind: 'success', label: 'Ingested', message: `Extracted ${points} ${claimWord}.` }
    case 'skipped_already_processed':
      return { kind: 'success', label: 'Already ingested', message: 'Already ingested — content unchanged, no new claims.' }
    case 'stored_no_extractor':
      return { kind: 'success', label: 'Stored', message: 'Stored — no extraction provider is configured, so claims were not extracted yet.' }
    case 'stored_pending':
      return { kind: 'warning', label: 'Stored (pending)', message: 'Stored — extraction is deferred (token budget or usage unavailable); claims were not extracted yet.' }
    case 'failed':
      return { kind: 'error', label: 'Failed', message: 'Extraction failed — no claims were extracted.' }
    case 'partial':
      return { kind: 'warning', label: 'Partial', message: `Extracted ${points} ${claimWord}, but some sections failed.` }
    case 'quarantined':
      return { kind: 'warning', label: 'Held for review', message: 'This upload was held for review before being added — a graph owner must approve it.' }
    default:
      return { kind: 'success', label: 'Ingested', message: `Extracted ${points} ${claimWord}.` }
  }
}

async function pollUploadJob({
  statusUrl,
  baseUrl = '/api',
  fetchImpl = null,
  onProgress = null,
  pollIntervalMs = 500,
  pollTimeoutMs = 180_000,
} = {}) {
  const doFetch = fetchImpl || (typeof globalThis.fetch === 'function' ? globalThis.fetch.bind(globalThis) : null)
  if (typeof doFetch !== 'function') throw new Error('Upload status polling is not supported in this browser.')
  const raw = String(statusUrl || '')
  const url = /^https?:\/\//.test(raw) ? raw : (/^\/api\//.test(raw) ? raw : `${baseUrl}${raw}`)
  const started = Date.now()
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
  while (Date.now() - started <= pollTimeoutMs) {
    const res = await doFetch(url, { credentials: 'same-origin' })
    const data = await res.json().catch(() => null)
    if (!res.ok) {
      const err = new Error(uploadErrorMessage(data, res.status))
      err.status = res.status
      err.reason = data?.detail?.reason || null
      throw err
    }
    if (data?.status === 'completed') {
      if (typeof onProgress === 'function') onProgress(100)
      return data.result || {}
    }
    if (data?.status === 'quarantined') {
      if (typeof onProgress === 'function') onProgress(100)
      return data
    }
    if (data?.status === 'failed') {
      const err = new Error(uploadErrorMessage({ detail: data.detail || null }, 422))
      err.reason = data?.detail?.reason || null
      throw err
    }
    if (typeof onProgress === 'function') onProgress(95)
    await sleep(pollIntervalMs)
  }
  throw new Error('Ingestion is still running — refresh the Sources list in a moment.')
}

export function uploadDocument({
  file,
  filename = undefined,
  title = '',
  sourceKind = '',
  sourceDate = '',
  orgId = '',
  graphId = 'default',
  baseUrl = '/api',
  xhrImpl = null,
  fetchImpl = null,
  onProgress = null,
  pollIntervalMs = 500,
  pollTimeoutMs = 180_000,
} = {}) {
  const name = filename || file?.name || ''
  const validation = validateUploadFile({ name, size: file?.size ?? 0 })
  if (validation) return Promise.reject(new Error(validation))
  return fileToBase64(file).then((contentBase64) => new Promise((resolve, reject) => {
    const XHR = xhrImpl || globalThis.XMLHttpRequest
    if (typeof XHR !== 'function') {
      reject(new Error('Upload is not supported in this browser.'))
      return
    }
    let xhr
    try { xhr = new XHR() } catch { reject(new Error('Upload is not supported in this browser.')); return }
    xhr.open('POST', uploadEndpoint({ orgId, graphId, baseUrl }), true)
    xhr.setRequestHeader('Content-Type', 'application/json')
    if (xhr.upload) {
      xhr.upload.onprogress = (event) => {
        if (!event || !event.lengthComputable || !event.total) return
        const pct = Math.min(95, Math.max(0, Math.round((event.loaded / event.total) * 90)))
        if (typeof onProgress === 'function') onProgress(pct)
      }
    }
    xhr.onload = () => {
      const data = parseJsonSafe(xhr.responseText)
      if (xhr.status >= 200 && xhr.status < 300) {
        if (data && data.status === 'started' && data.job_id && data.status_url) {
          if (typeof onProgress === 'function') onProgress(95)
          pollUploadJob({
            statusUrl: data.status_url,
            baseUrl,
            fetchImpl,
            onProgress,
            pollIntervalMs,
            pollTimeoutMs,
          }).then(resolve, reject)
          return
        }
        if (typeof onProgress === 'function') onProgress(100)
        resolve(data || {})
        return
      }
      const err = new Error(uploadErrorMessage(data, xhr.status))
      err.status = xhr.status
      err.reason = data?.detail?.reason || null
      reject(err)
    }
    xhr.onerror = () => reject(new Error('Could not reach the server — check your connection and try again.'))
    xhr.onabort = () => reject(Object.assign(new Error('Upload cancelled.'), { aborted: true }))
    const payload = {
      filename: name,
      content_base64: contentBase64,
    }
    const cleanTitle = String(title || '').trim()
    if (cleanTitle) payload.title = cleanTitle
    if (sourceKind) payload.source_kind = sourceKind
    if (sourceDate) payload.source_date = sourceDate
    xhr.send(JSON.stringify(payload))
  }))
}
