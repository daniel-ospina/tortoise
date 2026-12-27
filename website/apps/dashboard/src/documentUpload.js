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
  pdf_ocr_page_limit: 'This scanned PDF is over the OCR page limit (5 pages) — split it and upload the pages you need.',
  pdf_ocr_failed: "We couldn't read this scanned PDF with OCR. Try a clearer scan or the source text.",
  encrypted_pdf: 'This PDF is password-protected — remove the password and upload it again.',
  corrupt_document: "This file looks corrupt or truncated — re-export it and try again.",
  zip_bomb_refused: 'This file was refused because it expands too far — re-export it as a normal document.',
  empty_document: 'This file contains no text to extract.',
  payload_too_large: 'This file is over the ingestion size limit — split it and upload the parts.',
  unsupported_format: "That file type isn't supported yet.",
})

export function uploadErrorMessage(data, status) {
  const detail = data && typeof data === 'object' ? data.detail : null
  const reason = detail && typeof detail === 'object' ? detail.reason : null
  if (reason && REASON_COPY[reason]) return REASON_COPY[reason]
  const message =
    (detail && typeof detail === 'object' && (detail.message || detail.error)) ||
    (typeof detail === 'string' ? detail : '') ||
    (data && typeof data === 'object' && (data.message || data.error)) ||
    ''
  if (message) return String(message)
  if (status === 401) return 'Your session expired — sign in and try again.'
  if (status === 403) return "You don't have permission to upload files to this graph."
  if (status === 402) return 'Your Organization has reached its ingestion limit.'
  if (status === 413) return 'This upload is too large — split the file and try again.'
  if (status === 422) return "That file couldn't be read — check it and try again."
  if (status === 429) return 'The service is busy right now — try again in a moment.'
  if (status >= 500) return 'Something went wrong while ingesting — try again.'
  return 'Upload failed — try again.'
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
    warnings: Array.isArray(body.warnings) ? body.warnings : [],
    redactions: Number(body.capture_redactions || 0),
  }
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
  onProgress = null,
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
