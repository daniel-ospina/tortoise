// #17486: pure helpers for the Dashboard document upload door.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  MAX_UPLOAD_BYTES,
  SOURCE_KIND_OPTIONS,
  defaultSourceKindForFilename,
  defaultTitleForFilename,
  sourcesEndpoint,
  summarizeUploadResult,
  uploadDocument,
  uploadEndpoint,
  uploadErrorMessage,
  uploadOutcome,
  validateUploadFile,
} from './documentUpload.js'

test('#17486: file classification selects the right source kind and title', () => {
  assert.equal(defaultSourceKindForFilename('standup.vtt'), 'meeting_transcript')
  assert.equal(defaultSourceKindForFilename('standup.SRT'), 'meeting_transcript')
  assert.equal(defaultSourceKindForFilename('model.xls'), 'spreadsheet')
  assert.equal(defaultSourceKindForFilename('model.ods'), 'spreadsheet')
  assert.equal(defaultSourceKindForFilename('report.pdf'), 'document')
  assert.equal(defaultTitleForFilename('dir/Q3 report.pdf'), 'Q3 report')
  assert.ok(SOURCE_KIND_OPTIONS.some((o) => o.value === 'meeting_transcript'))
})

test('#17486: validation rejects unsupported, empty and oversized files', () => {
  assert.equal(validateUploadFile({ name: 'plan.xls', size: 1200 }), null)
  assert.match(validateUploadFile({ name: 'script.exe', size: 12 }), /Unsupported file type/)
  assert.match(validateUploadFile({ name: 'empty.pdf', size: 0 }), /empty/)
  assert.match(
    validateUploadFile({ name: 'huge.pdf', size: MAX_UPLOAD_BYTES + 1 }),
    /upload limit is 10 MB/,
  )
})

test('#17486: endpoint carries graph and org, and refusals map to actionable copy', () => {
  assert.equal(
    uploadEndpoint({ orgId: 'org 1', graphId: 'g/1' }),
    '/api/v1/graphs/g%2F1/documents?org_id=org+1',
  )
  assert.equal(sourcesEndpoint({ orgId: 'org1', graphId: 'g1', limit: 5 }),
    '/api/v1/graphs/g1/documents?org_id=org1&limit=5')
  assert.match(
    uploadErrorMessage({ detail: { reason: 'scanned_pdf_no_text' } }, 422),
    /scan/,
  )
  assert.match(
    uploadErrorMessage({ detail: { reason: 'pdf_ocr_page_limit' } }, 422),
    /OCR limit/,
  )
  assert.match(uploadErrorMessage({ detail: { message: 'typed refusal' } }, 422), /typed refusal/)
  assert.match(uploadErrorMessage(null, 403), /permission/)
  assert.match(uploadErrorMessage(null, 429), /busy/)
  // BFF proxy machine tokens must fall through to the friendly status copy.
  assert.match(uploadErrorMessage({ error: 'not_signed_in' }, 401), /session expired/)
  assert.match(uploadErrorMessage({ error: 'upstream_unavailable' }, 503), /went wrong/)
  // Curated reason copy wins over a raw server/install sentence.
  const curated = uploadErrorMessage({ detail: { reason: 'scanned_pdf_no_text',
    message: "OCR is not enabled on this server; install the 'ocr' extra." } }, 422)
  assert.match(curated, /scan/)
  assert.doesNotMatch(curated, /install the 'ocr' extra/)
  // An unknown reason keeps the server's customer-facing sentence.
  assert.match(uploadErrorMessage({ detail: { reason: 'other', message: 'Custom server message.' } }, 422), /Custom server message/)
})

test('#17486: uploadOutcome reflects non-success 200 receipt statuses honestly', () => {
  assert.equal(uploadOutcome({ status: 'extracted', points: 2 }).label, 'Ingested')
  assert.match(uploadOutcome({ status: 'skipped_already_processed' }).message, /Already ingested/)
  assert.match(uploadOutcome({ status: 'stored_pending' }).message, /deferred/)
  assert.equal(uploadOutcome({ status: 'failed', points: 0 }).kind, 'error')
  assert.match(uploadOutcome({ status: 'partial', points: 1 }).message, /some sections failed/)
  assert.equal(uploadOutcome({ status: 'quarantined' }).label, 'Held for review')
})

test('#17486: uploadDocument posts base64 JSON and reports progress', async () => {
  class FakeXhr {
    constructor() { this.headers = {}; this.upload = {} }
    open(method, url) { this.method = method; this.url = url }
    setRequestHeader(k, v) { this.headers[k] = v }
    send(body) {
      this.body = JSON.parse(body)
      this.upload.onprogress?.({ lengthComputable: true, loaded: 5, total: 10 })
      this.status = 200
      this.responseText = JSON.stringify({
        title: 'Standup', source_url: 'urn:tortoise:doc:x', status: 'extracted',
        points: 2, point_ids: ['p1', 'p2'], document: { format: 'vtt' },
      })
      this.onload()
    }
  }
  const file = new File(['WEBVTT\n'], 'standup.vtt', { type: 'text/vtt' })
  Object.defineProperty(file, 'size', { value: 12 })
  const progress = []
  const result = await uploadDocument({
    file, title: 'Standup', sourceKind: 'meeting_transcript', sourceDate: '2026-09-15',
    orgId: 'org1', graphId: 'g1', xhrImpl: FakeXhr, onProgress: (p) => progress.push(p),
  })
  assert.equal(progress.at(-1), 100)
  assert.equal(result.points, 2)
  const summary = summarizeUploadResult(result)
  assert.deepEqual(summary.pointIds, ['p1', 'p2'])
  assert.equal(summary.format, 'vtt')
  const warned = summarizeUploadResult({
    status: 'extracted', points: 1,
    warnings: ['document extraction deferred: token allowance exhausted'],
    document: { format: 'pdf', warnings: ['ocr_pages:1', 'unreadable_pages:2', 'pages_with_images:1'] },
  })
  assert.deepEqual(warned.warnings, [
    'document extraction deferred: token allowance exhausted',
    'OCR was used on 1 page.',
    '2 pages could not be read and were skipped.',
    "1 page contains images that were not OCR'd.",
  ])
})

test('#17486: uploadDocument polls a 202 job until completed', async () => {
  class JobXhr {
    constructor() { this.headers = {}; this.upload = {} }
    open(method, url) { this.method = method; this.url = url }
    setRequestHeader(k, v) { this.headers[k] = v }
    send() {
      this.status = 202
      this.responseText = JSON.stringify({
        job_id: 'job-1', status: 'started',
        status_url: '/v1/graphs/g1/documents/uploads/job-1?org_id=org1',
      })
      this.onload()
    }
  }
  let polls = 0
  const fetchImpl = async (url) => {
    polls += 1
    assert.match(url, /\/api\/v1\/graphs\/g1\/documents\/uploads\/job-1/)
    return {
      ok: true,
      status: 200,
      json: async () => (polls === 1
        ? { job_id: 'job-1', status: 'started' }
        : { job_id: 'job-1', status: 'completed',
            result: { status: 'extracted', points: 1, point_ids: ['p1'] } }),
    }
  }
  const file = new File(['WEBVTT\n'], 'standup.vtt')
  Object.defineProperty(file, 'size', { value: 12 })
  const result = await uploadDocument({
    file, orgId: 'org1', graphId: 'g1', xhrImpl: JobXhr,
    fetchImpl, pollIntervalMs: 0,
  })
  assert.equal(result.points, 1)
  assert.equal(polls, 2)
})
