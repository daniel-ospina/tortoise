// #18083: executed DOM tests for onboarding/wizard loading feedback.
//
// Every async onboarding action must render an animated indicator while its
// promise is pending and clear it deterministically when the promise settles
// or rejects. These tests drive the real components with pending promises, so
// a spinner that only exists in CSS, or one that survives a settled request,
// reddens here.
import React from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { InlineSpinner } from './LoadingIndicator.jsx'
import { WizardAttribution } from './WizardAttribution.jsx'
import { WebsiteSeedStep } from './WebsiteSeedStep.jsx'
import { MemorySources } from './main.jsx'
import { DATA_SOURCES_ORDER } from './integrationsGrid.js'

function styleRuleFor(selector) {
  return [...document.styleSheets]
    .flatMap((sheet) => {
      try { return [...sheet.cssRules] } catch { return [] }
    })
    .find((rule) => rule.selectorText === selector) || null
}

function reducedMotionRuleFor(selector) {
  return [...document.styleSheets]
    .flatMap((sheet) => {
      try { return [...sheet.cssRules] } catch { return [] }
    })
    .filter((rule) => rule.media && /\(prefers-reduced-motion:\s*reduce\)/.test(rule.media.mediaText || ''))
    .flatMap((rule) => [...rule.cssRules])
    .find((rule) => rule.selectorText === selector) || null
}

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
  await act(async () => { await Promise.resolve() })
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
    indexBusy: false,
    docsBusy: false,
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
    const rule = styleRuleFor('.inline-spinner')
    expect(rule).toBeTruthy()
    expect(rule.cssText).toContain('inline-spin')
    const reduced = reducedMotionRuleFor('.inline-spinner')
    expect(reduced).toBeTruthy()
    expect(reduced.cssText).toMatch(/animation:\s*none/)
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

  test('#18083: pending skip shows the spinner only on Skip and clears on resolve', async () => {
    let resolveSubmit
    const pending = new Promise((resolve) => { resolveSubmit = resolve })
    const fetchImpl = vi.fn((url) => {
      if (String(url).includes('/attribution/shown')) return Promise.resolve(jsonResponse({ created: true }))
      return pending
    })
    const onDone = vi.fn()
    render(<WizardAttribution orgId="org-1" fetchImpl={fetchImpl} onDone={onDone} />)
    const skipBtn = screen.getByRole('button', { name: 'Skip for now' })
    const continueBtn = screen.getByRole('button', { name: 'Continue' })
    fireEvent.click(skipBtn)

    expect(skipBtn.querySelector('.inline-spinner')).toBeTruthy()
    expect(skipBtn.getAttribute('aria-busy')).toBe('true')
    expect(continueBtn.querySelector('.inline-spinner')).toBeNull()
    expect(continueBtn.getAttribute('aria-busy')).toBe('false')
    expect(continueBtn.textContent).not.toContain('Saving')

    resolveSubmit(jsonResponse({ status: 'skipped', created: true }))
    await waitFor(() => expect(onDone).toHaveBeenCalledWith('skipped', 'org-1'))
    expect(skipBtn.querySelector('.inline-spinner')).toBeNull()
    expect(skipBtn.getAttribute('aria-busy')).toBe('false')
  })
})

describe('WebsiteSeedStep loading feedback', () => {
  test('#18083: pending website read shows the spinner and teardown follows error', async () => {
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

  test('#18083: pending skip shows the VP spinner only on Skip and clears on resolve', async () => {
    const preview = {
      ...PREVIEW,
      proposals: {
        value_proposition: {
          id: 'vp-skip',
          text: 'A calmer way to start.',
          quote: 'A calmer way to start.',
          source_url: 'https://acme.com/',
        },
      },
    }
    let resolveRetract
    const pendingRetract = new Promise((resolve) => { resolveRetract = resolve })
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(response({ job_id: 'job-vps', status: 'started', status_url: '/v1/onboarding/seed-website/job-vps' }, 202))
      .mockResolvedValueOnce(response({ job_id: 'job-vps', status: 'completed', result: preview }, 200))
      .mockImplementationOnce(() => pendingRetract)
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} pollIntervalMs={0} />)
    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'https://acme.com' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))
    await waitFor(() => expect(screen.getByLabelText('Value proposition')).toBeTruthy())

    const confirmBtn = screen.getByRole('button', { name: 'Confirm' })
    const skipBtn = screen.getByRole('button', { name: /Skip \(don't add\)/i })
    fireEvent.click(skipBtn)
    expect(skipBtn.querySelector('.inline-spinner')).toBeTruthy()
    expect(skipBtn.getAttribute('aria-busy')).toBe('true')
    expect(confirmBtn.querySelector('.inline-spinner')).toBeNull()
    expect(confirmBtn.getAttribute('aria-busy')).toBe('false')
    expect(skipBtn.closest('section').getAttribute('aria-busy')).toBe('true')

    resolveRetract(response({ entity_id: 'vp-skip', status: 'archived' }, 200))
    await waitFor(() => expect(screen.queryByLabelText('Value proposition')).toBeNull())
    expect(document.querySelector('.inline-spinner')).toBeNull()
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

function MemorySourcesConnectHarness({ connectPromise, onSettled }) {
  const [github, setGithub] = React.useState({ busy: false, connected: false, repos: 0 })
  const base = memorySourceProps({
    issuesWantOn: true,
    github,
    onConnectGithub: async () => {
      setGithub((g) => ({ ...g, busy: true }))
      try {
        await connectPromise
        onSettled('resolve')
      } catch (err) {
        onSettled('reject', err)
      } finally {
        setGithub({ busy: false, connected: false, repos: 0 })
      }
    },
  })
  return <MemorySources {...base} />
}

describe('MemorySources (wizard data-sources step) loading feedback', () => {
  test('#18083: GitHub connect shows a scoped spinner while pending and clears on resolve and reject', async () => {
    for (const outcome of ['resolve', 'reject']) {
      let settleConnect
      const pending = new Promise((resolve, reject) => {
        settleConnect = outcome === 'resolve' ? resolve : reject
      })
      const onSettled = vi.fn()
      const view = render(<MemorySourcesConnectHarness connectPromise={pending} onSettled={onSettled} />)
      fireEvent.click(view.container.querySelector('[data-integration-key="github_issues"]'))
      await settle()

      const connect = screen.getByRole('button', { name: 'Connect GitHub' })
      expect(connect.getAttribute('aria-busy')).toBe('false')
      expect(connect.querySelector('.inline-spinner')).toBeNull()
      fireEvent.click(connect)

      const connecting = screen.getByRole('button', { name: 'Connecting…' })
      expect(connecting.getAttribute('aria-busy')).toBe('true')
      expect(connecting.disabled).toBe(true)
      expect(connecting.querySelector('.inline-spinner')).toBeTruthy()
      // Only the connect control is busy — no other control spins off this action.
      expect(view.container.querySelectorAll('.inline-spinner')).toHaveLength(1)

      settleConnect(outcome === 'resolve' ? { auth_url: null } : new Error('oauth failed'))
      await waitFor(() => expect(onSettled).toHaveBeenCalledTimes(1))
      expect(onSettled.mock.calls[0][0]).toBe(outcome)
      const settled = await screen.findByRole('button', { name: 'Connect GitHub' })
      expect(settled.getAttribute('aria-busy')).toBe('false')
      expect(settled.querySelector('.inline-spinner')).toBeNull()
      expect(view.container.querySelectorAll('.inline-spinner')).toHaveLength(0)
      cleanup()
    }
  }, 20000)

  test('#18083: only the source toggle being saved reports busy — not the Sync button or unrelated toggles', async () => {
    const connectedState = {
      github_connected: true, session_recording: false, capture_extract: true,
      auto_inject: true, github_docs_indexed: false, github_indexed_at: null,
      issues_enabled: true,
    }
    const base = memorySourceProps({
      state: connectedState,
      issuesWantOn: true,
      github: { busy: false, connected: true, repos: 1 },
      memoryBusy: 'issues',
    })
    const view = render(<MemorySources {...base} />)
    fireEvent.click(view.container.querySelector('[data-integration-key="github_issues"]'))
    await settle()

    const issuesSwitch = screen.getByRole('switch', { name: 'GitHub Issues as a data source' })
    expect(issuesSwitch.getAttribute('aria-busy')).toBe('true')
    expect(issuesSwitch.disabled).toBe(true)
    expect(view.container.querySelector('#integration-panel-issues .inline-spinner')).toBeTruthy()
    // The Sync button is rendered in this connected state, and it is NOT busy
    // while only the source toggle PATCH is in flight.
    const syncBtn = screen.getByRole('button', { name: 'Sync now' })
    expect(syncBtn.getAttribute('aria-busy')).toBe('false')
    expect(syncBtn.querySelector('.inline-spinner')).toBeNull()
    const extractSwitch = screen.getByRole('switch', { name: 'Extract sessions into memory' })
    const autoInjectSwitch = screen.getByRole('switch', { name: 'Automatic memory injection' })
    expect(extractSwitch.getAttribute('aria-busy')).toBe('false')
    expect(autoInjectSwitch.getAttribute('aria-busy')).toBe('false')
    expect(view.container.querySelectorAll('.inline-spinner')).toHaveLength(1)

    // A real sync job DOES drive the Sync button busy state.
    view.rerender(<MemorySources {...base} memoryBusy="" indexJob={{ status: 'started', job_id: 'j1' }} />)
    const syncingBtn = screen.getByRole('button', { name: 'Syncing…' })
    expect(syncingBtn.getAttribute('aria-busy')).toBe('true')
    expect(syncingBtn.querySelector('.inline-spinner')).toBeTruthy()
    expect(screen.getByRole('switch', { name: 'GitHub Issues as a data source' }).getAttribute('aria-busy')).toBe('false')

    view.rerender(<MemorySources {...base} memoryBusy="" />)
    const settledSwitch = await screen.findByRole('switch', { name: 'GitHub Issues as a data source' })
    expect(settledSwitch.getAttribute('aria-busy')).toBe('false')
    expect(settledSwitch.disabled).toBe(false)
    expect(view.container.querySelectorAll('.inline-spinner')).toHaveLength(0)
  }, 20000)

  test('#18083: Docs Sync button busy state follows its own job, not the docs toggle PATCH', async () => {
    const docsState = {
      github_connected: true, session_recording: false, capture_extract: true,
      auto_inject: true, github_docs_indexed: true, github_indexed_at: null,
      docs_enabled: true,
    }
    const base = memorySourceProps({
      state: docsState,
      docsWantOn: true,
      github: { busy: false, connected: true, repos: 1 },
      memoryBusy: 'docs',
    })
    const view = render(<MemorySources {...base} />)
    fireEvent.click(view.container.querySelector('[data-integration-key="github_documents"]'))
    await settle()

    const docsSwitch = screen.getByRole('switch', { name: 'GitHub Docs as a data source' })
    expect(docsSwitch.getAttribute('aria-busy')).toBe('true')
    const syncDocs = screen.getByRole('button', { name: /Sync docs/i })
    expect(syncDocs.getAttribute('aria-busy')).toBe('false')
    expect(syncDocs.querySelector('.inline-spinner')).toBeNull()
    expect(view.container.querySelectorAll('.inline-spinner')).toHaveLength(1)

    view.rerender(<MemorySources {...base} memoryBusy="" docsBusy />)
    const syncingDocs = screen.getByRole('button', { name: 'Syncing…' })
    expect(syncingDocs.getAttribute('aria-busy')).toBe('true')
    expect(syncingDocs.querySelector('.inline-spinner')).toBeTruthy()
    expect(screen.getByRole('switch', { name: 'GitHub Docs as a data source' }).getAttribute('aria-busy')).toBe('false')

    // Once the job object exists the Sync control is replaced by the live
    // DocsIndexStatus line, which carries its own in-progress spinner.
    view.rerender(<MemorySources {...base} memoryBusy="" docsJob={{ status: 'started', job_id: 'jd1' }} />)
    expect(screen.queryByRole('button', { name: /Sync docs/i })).toBeNull()
    expect(view.container.querySelector('#integration-panel-docs .inline-spinner')).toBeTruthy()
    const docsStatus = view.container.querySelector('#integration-panel-docs [role="status"]')
    expect(docsStatus.textContent).toMatch(/Syncing docs/i)

    view.rerender(<MemorySources {...base} memoryBusy="" />)
    expect(view.container.querySelectorAll('.inline-spinner')).toHaveLength(0)
  }, 20000)
})
