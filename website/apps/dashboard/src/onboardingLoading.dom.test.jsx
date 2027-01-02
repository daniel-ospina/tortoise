// #18083: executed DOM tests for onboarding/wizard loading feedback.
//
// Every async onboarding action must render an animated indicator while its
// promise is pending and clear it deterministically when the promise settles
// or rejects. These tests drive the real components with pending promises, so
// a spinner that only exists in CSS, or one that survives a settled request,
// reddens here.
import React from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import { InlineSpinner } from './LoadingIndicator.jsx'
import { WizardAttribution } from './WizardAttribution.jsx'
import { WebsiteSeedStep } from './WebsiteSeedStep.jsx'
import { OrganizationLoading } from './OrganizationLoading.jsx'
import { MemorySources } from './main.jsx'
import { DATA_SOURCES_ORDER } from './integrationsGrid.js'

const here = dirname(fileURLToPath(import.meta.url))
const indexCss = readFileSync(join(here, 'index.css'), 'utf8')

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  try { localStorage.clear() } catch { /* optional */ }
})

function jsonResponse(body, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: async () => body }
}

function response(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

const PREVIEW = {
  seeded_pages: [{ url: 'https://acme.com/', title: 'Acme', source_id: 'src_1' }],
  counts: {
    products: 1, segments: 2, pain_points: 3, features: 4, other: 0, total_entities: 10,
  },
  entities: [],
  warnings: [],
  spine_path: '/map/spine',
}

const settle = async () => {
  await waitFor(() => expect(true).toBe(true))
}

function memorySourceProps(overrides = {}) {
  return {
    state: {
      github_connected: false, session_recording: false, capture_extract: true,
      auto_inject: true, github_docs_indexed: false, github_indexed_at: null,
    },
    loading: false,
    wizardHarness: null,
    github: { busy: false, connected: false, repos: 0 },
    issuesWantOn: false,
    docsWantOn: false,
    indexJob: null,
    docsJob: null,
    memoryBusy: null,
    memoryErrors: {},
    isOwnerAdmin: true,
    onToggleIssues() {},
    onToggleDocs() {},
    onToggleSessions() {},
    onToggleCaptureExtract() {},
    onToggleAutoInject() {},
    onConnectGithub() {},
    onIndexDocs() {},
    onReindexGithub() {},
    reposList: [],
    reposLoaded: false,
    reposLoadFailed: false,
    branchLists: {},
    docsScope: { repos: [], branches: {} },
    issuesScope: { repos: [] },
    onDocsScopeChange() {},
    onIssuesScopeChange() {},
    onLoadBranches() {},
    order: DATA_SOURCES_ORDER,
    surface: 'settings',
    ...overrides,
  }
}

describe('InlineSpinner', () => {
  test('#18083: the decorative spinner animates and reduced motion keeps a static ring', () => {
    const view = render(<InlineSpinner />)
    const spinner = view.container.querySelector('.inline-spinner')
    expect(spinner).toBeTruthy()
    expect(spinner.getAttribute('aria-hidden')).toBe('true')
    expect(indexCss).toMatch(/@keyframes inline-spin/)
    expect(indexCss).toMatch(/\.inline-spinner\s*\{[^}]*animation:\s*inline-spin/)
    expect(indexCss).toMatch(
      /@media \(prefers-reduced-motion: reduce\)\s*\{\s*\.inline-spinner\s*\{[^}]*animation:\s*none/,
    )
    // The pre-existing organization-loading contract is preserved.
    const org = render(<OrganizationLoading />)
    expect(org.getByRole('status').textContent).toContain('Creating your organization')
    expect(org.container.querySelector('svg[aria-hidden="true"]')).toBeTruthy()
    expect(org.queryByRole('progressbar')).toBeNull()
  })
})

describe('WizardAttribution loading feedback', () => {
  test('#18083: pending submit shows a busy spinner and clears when the promise resolves', async () => {
    let resolveSubmit
    const pending = new Promise((resolve) => { resolveSubmit = resolve })
    const fetchImpl = vi.fn((url) => {
      if (String(url).includes('/attribution/shown')) return Promise.resolve(jsonResponse({ created: true }))
      return pending
    })
    const onDone = vi.fn()
    render(<WizardAttribution orgId="org-1" fetchImpl={fetchImpl} onDone={onDone} />)
    fireEvent.click(screen.getByRole('radio', { name: 'GitHub' }))
    const continueBtn = screen.getByRole('button', { name: 'Continue' })
    fireEvent.click(continueBtn)

    expect(continueBtn.getAttribute('aria-busy')).toBe('true')
    expect(continueBtn.disabled).toBe(true)
    expect(continueBtn.querySelector('.inline-spinner')).toBeTruthy()
    expect(continueBtn.textContent).toContain('Saving…')
    expect(screen.getByRole('button', { name: 'Skip for now' }).disabled).toBe(true)
    expect(continueBtn.closest('form').getAttribute('aria-busy')).toBe('true')
    // Duplicate click while pending must not start a second request.
    fireEvent.click(continueBtn)
    expect(fetchImpl.mock.calls.filter(([u]) => String(u).includes('/attribution?'))).toHaveLength(1)

    resolveSubmit(jsonResponse({ status: 'answered', created: true }))
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1))
    expect(continueBtn.querySelector('.inline-spinner')).toBeNull()
    expect(continueBtn.getAttribute('aria-busy')).toBe('false')
    expect(continueBtn.closest('form').getAttribute('aria-busy')).toBe('false')
  })

  test('#18083: a rejected submit clears the spinner and announces the failure', async () => {
    let rejectSubmit
    const pending = new Promise((_, reject) => { rejectSubmit = reject })
    const fetchImpl = vi.fn((url) => {
      if (String(url).includes('/attribution/shown')) return Promise.resolve(jsonResponse({ created: true }))
      return pending
    })
    render(<WizardAttribution orgId="org-1" fetchImpl={fetchImpl} />)
    fireEvent.click(screen.getByRole('radio', { name: 'GitHub' }))
    const continueBtn = screen.getByRole('button', { name: 'Continue' })
    fireEvent.click(continueBtn)
    expect(continueBtn.querySelector('.inline-spinner')).toBeTruthy()

    rejectSubmit(new Error('network down'))
    await waitFor(() => expect(screen.getByRole('alert').textContent).toMatch(/Could not save/))
    expect(continueBtn.querySelector('.inline-spinner')).toBeNull()
    expect(continueBtn.disabled).toBe(false)
    expect(continueBtn.getAttribute('aria-busy')).toBe('false')
  })
})

describe('WebsiteSeedStep loading feedback', () => {
  test('#18083: pending website read shows the spinner and teardown follows error and success', async () => {
    let resolveFetch
    const pending = new Promise((resolve) => { resolveFetch = resolve })
    const fetchMock = vi.fn().mockImplementationOnce(() => pending)
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} pollIntervalMs={0} />)
    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'acme.com' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))

    const status = screen.getByRole('status')
    expect(status.querySelector('.inline-spinner')).toBeTruthy()
    const submitBtn = screen.getByRole('button', { name: /Map my website/i })
    expect(submitBtn.getAttribute('aria-busy')).toBe('true')
    expect(submitBtn.querySelector('.inline-spinner')).toBeTruthy()
    expect(submitBtn.disabled).toBe(true)
    expect(screen.getByRole('button', { name: /Skip for now/i }).disabled).toBe(true)

    // Error settle: spinner and busy state are gone, the alert is visible.
    resolveFetch(response({ error: 'raw internal', code: 'blocked_url' }, 422))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toMatch(/not public/i)
    expect(screen.queryByRole('status')).toBeNull()
    expect(screen.getByRole('button', { name: /Retry/i }).querySelector('.inline-spinner')).toBeNull()
  })

  test('#18083: pending website read resolves to the preview with no spinner left behind', async () => {
    let resolveFetch
    const pending = new Promise((resolve) => { resolveFetch = resolve })
    const fetchMock = vi.fn()
      .mockImplementationOnce(() => pending)
      .mockResolvedValueOnce(response({
        job_id: 'job-1', status: 'completed', result: PREVIEW,
      }, 200))
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} pollIntervalMs={0} />)
    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'https://acme.com' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))
    expect(screen.getByRole('status').querySelector('.inline-spinner')).toBeTruthy()

    resolveFetch(response({
      job_id: 'job-1', status: 'started', status_url: '/v1/onboarding/seed-website/job-1',
    }, 202))
    await waitFor(() => expect(screen.getByText(/We mapped 1 product/i)).toBeTruthy())
    expect(screen.queryByText(/Reading your website/i)).toBeNull()
    expect(document.querySelector('.inline-spinner')).toBeNull()
  })

  test('#18083: pending value-proposition confirm shows a button spinner and clears on resolve', async () => {
    const preview = {
      ...PREVIEW,
      proposals: {
        product: { id: 'prod-1', name: 'Acme Tools', source_url: 'https://acme.com/' },
        value_proposition: {
          id: 'vp-1',
          text: 'Acme Tools helps operations teams fix Slow handoffs.',
          quote: 'Acme Tools helps operations teams fix Slow handoffs with one Shared workspace.',
          source_url: 'https://acme.com/',
        },
      },
    }
    let resolvePatch
    const pendingPatch = new Promise((resolve) => { resolvePatch = resolve })
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(response({ job_id: 'job-vp', status: 'started', status_url: '/v1/onboarding/seed-website/job-vp' }, 202))
      .mockResolvedValueOnce(response({ job_id: 'job-vp', status: 'completed', result: preview }, 200))
      .mockImplementationOnce(() => pendingPatch)
      .mockResolvedValueOnce(response({ entity_id: 'vp-1', status: 'live' }, 200))
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} pollIntervalMs={0} />)
    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'https://acme.com' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))
    await waitFor(() => expect(screen.getByLabelText('Value proposition')).toBeTruthy())

    const confirmBtn = screen.getByRole('button', { name: 'Confirm' })
    fireEvent.click(confirmBtn)
    expect(confirmBtn.getAttribute('aria-busy')).toBe('true')
    expect(confirmBtn.disabled).toBe(true)
    expect(confirmBtn.querySelector('.inline-spinner')).toBeTruthy()
    expect(screen.getByRole('button', { name: /Skip/i }).disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Confirm' }).closest('section').getAttribute('aria-busy')).toBe('true')

    resolvePatch(response({ entity_id: 'vp-1' }, 200))
    await waitFor(() => expect(screen.getByText('Added to your map.')).toBeTruthy())
    expect(document.querySelector('.inline-spinner')).toBeNull()
  })

  test('#18083: pending value-proposition reject clears the spinner and shows the error', async () => {
    const preview = {
      ...PREVIEW,
      proposals: {
        value_proposition: {
          id: 'vp-2',
          text: 'A calmer way to start.',
          quote: 'A calmer way to start.',
          source_url: 'https://acme.com/',
        },
      },
    }
    let rejectPatch
    const pendingPatch = new Promise((_, reject) => { rejectPatch = reject })
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(response({ job_id: 'job-vp2', status: 'started', status_url: '/v1/onboarding/seed-website/job-vp2' }, 202))
      .mockResolvedValueOnce(response({ job_id: 'job-vp2', status: 'completed', result: preview }, 200))
      .mockImplementationOnce(() => pendingPatch)
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} pollIntervalMs={0} />)
    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'https://acme.com' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))
    await waitFor(() => expect(screen.getByLabelText('Value proposition')).toBeTruthy())

    const confirmBtn = screen.getByRole('button', { name: 'Confirm' })
    fireEvent.click(confirmBtn)
    expect(confirmBtn.querySelector('.inline-spinner')).toBeTruthy()
    rejectPatch(new Error('patch failed'))
    await waitFor(() => expect(screen.getByRole('alert').textContent).toMatch(/patch failed/i))
    expect(screen.getByRole('button', { name: 'Confirm' }).querySelector('.inline-spinner')).toBeNull()
    expect(screen.getByRole('button', { name: 'Confirm' }).disabled).toBe(false)
    expect(screen.getByRole('button', { name: 'Confirm' }).closest('section').getAttribute('aria-busy')).toBe('false')
  })

  test('#18083: customer-details save keeps a spinner while pending, then clears on settle and reject', async () => {
    const preview = {
      ...PREVIEW,
      proposals: {
        product: { id: 'prod-1', name: 'Acme Tools', source_url: 'https://acme.com/' },
      },
    }
    let resolveLink
    const pendingLink = new Promise((resolve) => { resolveLink = resolve })
    let rejectGoal
    const pendingGoal = new Promise((_, reject) => { rejectGoal = reject })
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(response({ job_id: 'job-d', status: 'started', status_url: '/v1/onboarding/seed-website/job-d' }, 202))
      .mockResolvedValueOnce(response({ job_id: 'job-d', status: 'completed', result: preview }, 200))
      .mockImplementationOnce(() => pendingLink)
      .mockResolvedValueOnce(response({ entity_id: 'seg-1', status: 'live' }, 200))
      .mockImplementationOnce(() => pendingGoal)
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} pollIntervalMs={0} />)
    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'https://acme.com' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))
    await waitFor(() => expect(screen.getByLabelText('Customer segment')).toBeTruthy())

    fireEvent.change(screen.getByLabelText('Customer segment'), { target: { value: 'Operations teams' } })
    const addBtn = screen.getByRole('button', { name: /Add to my map/i })
    fireEvent.click(addBtn)
    expect(addBtn.getAttribute('aria-busy')).toBe('true')
    expect(addBtn.querySelector('.inline-spinner')).toBeTruthy()
    expect(addBtn.disabled).toBe(true)
    expect(screen.getByRole('button', { name: /Add to my map/i }).closest('section').getAttribute('aria-busy')).toBe('true')

    resolveLink(response({ to_id: 'seg-1' }, 200))
    await waitFor(() => expect(screen.getByText('Saved to your map.')).toBeTruthy())
    expect(document.querySelector('.inline-spinner')).toBeNull()

    // Reject path on the next save: the busy state clears and the alert shows.
    fireEvent.change(screen.getByLabelText('First goal'), { target: { value: 'Launch' } })
    const addAgain = screen.getByRole('button', { name: /Add to my map/i })
    fireEvent.click(addAgain)
    expect(addAgain.querySelector('.inline-spinner')).toBeTruthy()
    rejectGoal(new Error('goal failed'))
    await waitFor(() => expect(screen.getByRole('alert').textContent).toMatch(/goal failed/i))
    expect(screen.getByRole('button', { name: /Add to my map/i }).querySelector('.inline-spinner')).toBeNull()
  })
})

describe('MemorySources (wizard data-sources step) loading feedback', () => {
  test('#18083: GitHub connect and source toggles expose busy spinners and clear when settled', async () => {
    const base = memorySourceProps({
      issuesWantOn: true,
      github: { busy: true, connected: false, repos: 0 },
    })
    const view = render(<MemorySources {...base} />)
    const tile = view.container.querySelector('[data-integration-key="github_issues"]')
    expect(tile).toBeTruthy()
    fireEvent.click(tile)
    await settle()

    const connecting = screen.getByRole('button', { name: /Connecting…/ })
    expect(connecting.getAttribute('aria-busy')).toBe('true')
    expect(connecting.disabled).toBe(true)
    expect(connecting.querySelector('.inline-spinner')).toBeTruthy()

    view.rerender(<MemorySources {...base} github={{ busy: false, connected: false, repos: 0 }} />)
    const connect = await screen.findByRole('button', { name: 'Connect GitHub' })
    expect(connect.getAttribute('aria-busy')).toBe('false')
    expect(connect.querySelector('.inline-spinner')).toBeNull()

    // Issues toggle busy state with spinner, cleared once memoryBusy resets.
    view.rerender(<MemorySources {...base} github={{ busy: false, connected: true, repos: 1 }} memoryBusy="issues" />)
    const issuesSwitch = await screen.findByRole('switch', { name: 'GitHub Issues as a data source' })
    expect(issuesSwitch.getAttribute('aria-busy')).toBe('true')
    expect(issuesSwitch.disabled).toBe(true)
    expect(document.querySelector('.inline-spinner')).toBeTruthy()

    view.rerender(<MemorySources {...base} github={{ busy: false, connected: true, repos: 1 }} memoryBusy="" />)
    const settledSwitch = screen.getByRole('switch', { name: 'GitHub Issues as a data source' })
    expect(settledSwitch.getAttribute('aria-busy')).toBe('false')
    expect(settledSwitch.disabled).toBe(false)
    expect(document.querySelector('.inline-spinner')).toBeNull()
  })
})
