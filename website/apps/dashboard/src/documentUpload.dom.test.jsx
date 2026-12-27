import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { DocumentUpload } from './DocumentUpload.jsx'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function file(name, size = 32, type = 'application/octet-stream') {
  const f = new File(['x'], name, { type })
  Object.defineProperty(f, 'size', { value: size })
  return f
}

function sourcesResponse(rows = []) {
  return {
    ok: true,
    status: 200,
    json: async () => ({ documents: rows, count: rows.length }),
  }
}

test('#17486: drag-and-drop upload shows metadata, progress, claims and provenance links', async () => {
  const errors = []
  vi.spyOn(console, 'error').mockImplementation((...args) => errors.push(args))
  const fetchImpl = vi.fn(async () => sourcesResponse([
    { url: 'urn:tortoise:doc:abc', title: 'Q3 review', source_kind: 'meeting_transcript',
      source_date: '2026-09-15', points: 2 },
  ]))
  const uploadImpl = vi.fn(async ({ onProgress }) => {
    onProgress(45)
    return {
      title: 'Q3 review',
      source_url: 'urn:tortoise:doc:abc',
      status: 'extracted',
      points: 2,
      point_ids: ['pt_1', 'pt_2'],
      document: { format: 'vtt' },
      capture_redactions: 1,
    }
  })
  const onUploaded = vi.fn()
  const view = render(
    <DocumentUpload
      orgId="org1"
      graphId="g1"
      fetchImpl={fetchImpl}
      uploadImpl={uploadImpl}
      onUploaded={onUploaded}
    />,
  )

  // Unsupported file is rejected locally; valid VTT gets transcript metadata.
  fireEvent.change(view.getByLabelText('Choose files to upload'), {
    target: { files: [file('script.exe', 12)] },
  })
  expect(view.getByRole('alert').textContent).toMatch(/Unsupported file type/)

  fireEvent.drop(view.getByTestId('upload-dropzone'), {
    dataTransfer: { files: [file('q3-review.vtt', 120, 'text/vtt')] },
  })
  const titleInput = view.getByLabelText('Title for q3-review.vtt')
  expect(titleInput.value).toBe('q3-review')
  expect(view.getByLabelText('Source kind for q3-review.vtt').value).toBe('meeting_transcript')
  fireEvent.change(titleInput, { target: { value: 'Q3 review' } })
  fireEvent.change(view.getByLabelText('Source date for q3-review.vtt'), {
    target: { value: '2026-09-15' },
  })

  const uploadButton = view.getByRole('button', { name: /Upload 1 file/ })
  fireEvent.click(uploadButton)
  await waitFor(() => expect(onUploaded).toHaveBeenCalledTimes(1))
  expect(uploadImpl).toHaveBeenCalledWith(expect.objectContaining({
    title: 'Q3 review',
    sourceKind: 'meeting_transcript',
    sourceDate: '2026-09-15',
    orgId: 'org1',
    graphId: 'g1',
  }))
  await waitFor(() => expect(view.getByText(/Extracted 2 claims/)).toBeTruthy())
  expect(view.getByText(/1 secret redacted/)).toBeTruthy()
  expect(view.getByRole('link', { name: /Open extracted claim in Business Map/ }).getAttribute('href'))
    .toContain('pt_1')
  expect(view.getByRole('link', { name: /View source in Business Map/ }).getAttribute('href'))
    .toContain(encodeURIComponent('urn:tortoise:doc:abc'))
  await waitFor(() => expect(view.getByLabelText('Uploaded sources').textContent).toContain('2 claims'))
  expect(errors).toEqual([])
})

test('#17486: failed upload shows the named reason and Retry re-runs only that file', async () => {
  const fetchImpl = vi.fn(async () => sourcesResponse())
  let calls = 0
  const uploadImpl = vi.fn(async () => {
    calls += 1
    if (calls === 1) {
      const err = new Error('This PDF is a scan and OCR did not produce usable text.')
      err.reason = 'scanned_pdf_no_text'
      throw err
    }
    return {
      title: 'scan', source_url: 'urn:tortoise:doc:scan', status: 'extracted',
      points: 1, point_ids: ['pt_scan'],
    }
  })
  const view = render(
    <DocumentUpload orgId="org1" fetchImpl={fetchImpl} uploadImpl={uploadImpl} />,
  )
  fireEvent.drop(view.getByTestId('upload-dropzone'), {
    dataTransfer: { files: [file('scan.pdf', 120, 'application/pdf')] },
  })
  fireEvent.click(view.getByRole('button', { name: /Upload 1 file/ }))
  await waitFor(() => expect(view.getByRole('alert').textContent).toMatch(/OCR/))
  fireEvent.click(view.getByRole('button', { name: 'Retry' }))
  await waitFor(() => expect(view.getByText(/Extracted 1 claim/)).toBeTruthy())
  expect(uploadImpl).toHaveBeenCalledTimes(2)
})

test('#17486: a 200 receipt with status stored_pending is not shown as extracted', async () => {
  const fetchImpl = vi.fn(async () => sourcesResponse())
  const uploadImpl = vi.fn(async () => ({
    title: 'deferred doc', source_url: 'urn:tortoise:doc:deferred',
    status: 'stored_pending', points: 0, point_ids: [],
    warnings: ['document extraction deferred: token allowance exhausted'],
  }))
  const view = render(
    <DocumentUpload orgId="org1" fetchImpl={fetchImpl} uploadImpl={uploadImpl} />,
  )
  fireEvent.drop(view.getByTestId('upload-dropzone'), {
    dataTransfer: { files: [file('deferred.pdf', 120, 'application/pdf')] },
  })
  fireEvent.click(view.getByRole('button', { name: /Upload 1 file/ }))
  await waitFor(() => expect(view.getByText(/extraction is deferred/)).toBeTruthy())
  expect(view.getByText('Stored (pending)')).toBeTruthy()
})
