// dashboardExport.dom.test.jsx — #18081 dashboard export affordance tests.
// Pins the user-visible contract of the Graph & Organization export entry
// points: both scopes render only for owners, every format downloads through
// GET /v1/graphs/{id}/export (or the organization endpoint), and failure
// bodies surface honestly.
import React from 'react'
import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { EXPORT_FORMATS, ExportDialog, executeExportDownload } from './ExportDialog.jsx'
import { App } from './main.jsx'
import { makeFullAppFetch } from './settingsAndExportTestHelpers.mjs'

vi.setConfig({ testTimeout: 15000 })

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

function stubDownloadEnvironment() {
  const created = []
  const revoked = []
  let objectUrlSeq = 0
  class StubURL extends globalThis.URL {}
  StubURL.createObjectURL = vi.fn((blob) => {
    objectUrlSeq += 1
    const url = `blob:test-${objectUrlSeq}`
    created.push({ url, blob })
    return url
  })
  StubURL.revokeObjectURL = vi.fn((url) => { revoked.push(url) })
  vi.stubGlobal('URL', StubURL)
  const clicks = []
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function click() {
    clicks.push({ href: this.href, download: this.download })
  })
  return { created, revoked, clicks }
}

function okExportResponse(filename, body = 'export-bytes') {
  const blob = new Blob([body], { type: 'application/octet-stream' })
  return {
    ok: true,
    status: 200,
    headers: {
      get: (k) => (String(k).toLowerCase() === 'content-disposition'
        ? `attachment; filename="${filename}"`
        : null),
    },
    blob: async () => blob,
  }
}

test('#18081: each export format requests /v1/graphs/{id}/export with org_id and triggers a blob download', async () => {
  const { created, revoked, clicks } = stubDownloadEnvironment()
  const calls = []
  const fetchMock = vi.fn(async (url) => {
    calls.push(String(url))
    const fmt = String(url).match(/format=([^&]+)/)?.[1] || 'tortoise'
    return okExportResponse(`graph.${fmt}`, `body-${fmt}`)
  })
  vi.stubGlobal('fetch', fetchMock)

  expect(EXPORT_FORMATS.map((f) => f.id)).toEqual(
    expect.arrayContaining(['tortoise', 'jsonld', 'turtle']),
  )

  for (const fmt of EXPORT_FORMATS) {
    const outcome = await executeExportDownload({
      orgId: 'org_1',
      graphId: 'g_1',
      format: fmt.id,
    })
    expect(outcome).toEqual({ status: 'ok', filename: `graph.${fmt.id}` })
    const requested = new URL(calls.at(-1), 'http://localhost')
    expect(requested.pathname).toBe('/api/v1/graphs/g_1/export')
    expect(requested.searchParams.get('org_id')).toBe('org_1')
    expect(requested.searchParams.get('format')).toBe(fmt.id)
    expect(created.at(-1).blob.size).toBe(`body-${fmt.id}`.length)
    expect(created.at(-1).blob.type).toBe('application/octet-stream')
    expect(clicks.at(-1)).toEqual({ href: created.at(-1).url, download: `graph.${fmt.id}` })
  }

  expect(clicks).toHaveLength(EXPORT_FORMATS.length)
  // Object URLs are revoked on a deferred timer, never synchronously.
  expect(revoked).toHaveLength(0)
  await vi.waitFor(() => expect(revoked).toHaveLength(EXPORT_FORMATS.length), { timeout: 5000 })
  expect(revoked).toEqual(created.map((c) => c.url))
})

test('#18081: organization-scope export downloads with the selected format and query filters', async () => {
  const { created, revoked, clicks } = stubDownloadEnvironment()
  const fetchMock = vi.fn(async (url) => {
    const requested = new URL(String(url), 'http://localhost')
    expect(requested.pathname).toBe('/api/v1/organizations/org_2/export')
    expect(requested.searchParams.get('format')).toBe('turtle')
    expect(requested.searchParams.get('live_only')).toBe('true')
    expect(requested.searchParams.get('exclude_episodic')).toBe('true')
    return okExportResponse('org-export.ttl')
  })
  vi.stubGlobal('fetch', fetchMock)

  const outcome = await executeExportDownload({
    orgId: 'org_2',
    format: 'turtle',
    liveOnly: true,
    excludeEpisodic: true,
  })
  expect(fetchMock).toHaveBeenCalledTimes(1)
  expect(outcome).toEqual({ status: 'ok', filename: 'org-export.ttl' })
  expect(created).toHaveLength(1)
  expect(created[0].blob.size).toBe('export-bytes'.length)
  expect(clicks).toEqual([{ href: created[0].url, download: 'org-export.ttl' }])
  await vi.waitFor(() => expect(revoked).toEqual([created[0].url]), { timeout: 5000 })
})

test('#18081: a non-reauth failure returns an honest error message and downloads nothing', async () => {
  const { created, clicks } = stubDownloadEnvironment()
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: false,
    status: 500,
    headers: { get: () => 'application/json' },
    json: async () => ({ detail: 'Export storage unavailable' }),
  })))

  const outcome = await executeExportDownload({ orgId: 'org_1', graphId: 'g_1', format: 'jsonld' })
  expect(outcome).toEqual({ status: 'error', message: 'Export storage unavailable' })
  expect(created).toHaveLength(0)
  expect(clicks).toHaveLength(0)

  render(
    <ExportDialog
      open
      orgId="org_1"
      graphId="g_1"
      graphName="Research"
      isOwner
      error={outcome.message}
      onClose={() => {}}
    />,
  )
  expect(screen.getByRole('alert').textContent).toBe('Export storage unavailable')
})

test('#18081: a 500 from the export endpoint surfaces inside the dashboard export dialog', async () => {
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    if (String(url).includes('/export')) {
      return {
        ok: false,
        status: 500,
        headers: { get: () => 'application/json' },
        json: async () => ({ detail: 'Export storage unavailable' }),
        text: async () => JSON.stringify({ detail: 'Export storage unavailable' }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#/access/graphs')
  render(<App />)

  fireEvent.click(await screen.findByRole('button', { name: 'Export organization' }))
  const dlg = await screen.findByRole('dialog', { name: /Export organization/ })
  fireEvent.click(within(dlg).getByRole('button', { name: 'Verify & export' }))

  expect((await within(dlg).findByRole('alert')).textContent).toBe('Export storage unavailable')
  expect(screen.getByRole('dialog', { name: /Export organization/ })).toBe(dlg)
})

test('#18081: owners see both Organization and per-graph Export buttons; members see neither', async () => {
  const owner = makeFullAppFetch({ role: 'owner' })
  vi.stubGlobal('fetch', owner.fetchMock)
  window.history.replaceState({}, '', '/#/access/graphs')
  render(<App />)

  expect(await screen.findByRole('button', { name: 'Export organization' })).toBeTruthy()
  expect(await screen.findByRole('button', { name: 'Export graph Research' })).toBeTruthy()
  cleanup()

  const member = makeFullAppFetch({ role: 'member' })
  vi.stubGlobal('fetch', member.fetchMock)
  window.history.replaceState({}, '', '/#/access/graphs')
  render(<App />)

  // Wait for the Graphs table to finish loading (a member-visible row) before
  // asserting absence, so a slow fetch cannot make the check vacuous.
  await screen.findByRole('cell', { name: /Research/ })
  expect(screen.queryByRole('button', { name: 'Export organization' })).toBeNull()
  expect(screen.queryByRole('button', { name: /^Export graph / })).toBeNull()
})
