import React from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { HostedConnectorsPanel } from './HostedConnectorsPanel.jsx'
import { oauthTxStorageKey, saveHostedOAuthTx } from './hostedConnectors.js'

afterEach(() => {
  cleanup()
  window.sessionStorage.clear()
})

function deferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const CATALOG_FIXTURE = {
  connectors: [
    {
      source_type: 'alpha_feed',
      name: 'Alpha Feed',
      description: 'Connect weekly aggregate metrics.',
      connected: false,
      configured: false,
      decision_heading: 'Where is your Alpha Feed hosted?',
      connection_methods: [
        {
          id: 'cloud',
          label: 'Alpha Cloud',
          description: 'Hosted cloud OAuth flow.',
          recommended: true,
          kind: 'oauth',
          available: true,
          start_url: '/v1/connectors/alpha_feed/oauth/start',
          complete_url: '/v1/connectors/alpha_feed/oauth/complete',
          region_field: {
            name: 'region',
            label: 'Cloud region',
            default: 'us',
            options: [
              { value: 'us', label: 'US Cloud' },
              { value: 'eu', label: 'EU Cloud' },
            ],
          },
          fields: [],
        },
        {
          id: 'self_hosted',
          label: 'Self-Hosted Alpha',
          description: 'Run on your own HTTPS server.',
          recommended: false,
          kind: 'form',
          available: true,
          submit_url: '/v1/connectors/alpha_feed/connect/self-hosted',
          instructions: ['Create a read-only scoped key.'],
          fields: [
            { name: 'host', label: 'HTTPS URL', type: 'url', required: true, placeholder: 'https://alpha.example.com' },
            { name: 'api_key', label: 'Scoped read-only key', type: 'password', required: true, placeholder: 'key_...' },
          ],
        },
      ],
      setup: {
        discover_url: '/v1/connectors/alpha_feed/projects',
        preview_url: '/v1/connectors/alpha_feed/preview',
        confirm_url: '/v1/connectors/alpha_feed/confirm',
        sync_url: '/v1/connectors/alpha_feed/sync',
        disconnect_url: '/v1/connectors/alpha_feed/disconnect',
        fields: [
          { name: 'project_id', label: 'Project', type: 'select', required: true, options_from: 'projects' },
          {
            name: 'anchor',
            label: 'Return window anchor',
            type: 'radio',
            required: true,
            default: null,
            options: [
              { value: 'entry', label: 'After start' },
              { value: 'completion', label: 'After finish' },
            ],
          },
        ],
      },
    },
  ],
}

const DEPENDENT_CATALOG_FIXTURE = {
  connectors: [
    {
      ...CATALOG_FIXTURE.connectors[0],
      connected: true,
      configured: false,
      setup: {
        ...CATALOG_FIXTURE.connectors[0].setup,
        fields: [
          { name: 'project_id', label: 'Project', type: 'select', required: true, options_from: 'projects' },
          {
            name: 'activation_event',
            label: 'Activation event',
            type: 'select',
            required: true,
            depends_on: 'project_id',
            options_group: 'events',
            options_url_template: '/v1/connectors/alpha_feed/events?project_id={value}',
            options_response_key: 'events',
          },
        ],
      },
    },
  ],
}

describe('HostedConnectorsPanel', () => {
  it('renders nothing when hosted catalog returns 404', async () => {
    const api = vi.fn(async () => {
      const err = new Error('Not found')
      err.status = 404
      throw err
    })
    const { container } = render(<HostedConnectorsPanel api={api} orgId="org_1" />)
    await waitFor(() => expect(api).toHaveBeenCalledTimes(1))
    expect(container.innerHTML).toBe('')
  })

  it('switches cleanly between OAuth and self-hosted form decision cards', async () => {
    const api = vi.fn(async () => CATALOG_FIXTURE)
    render(<HostedConnectorsPanel api={api} orgId="org_1" />)
    const tile = await screen.findByRole('button', { name: /Alpha Feed/i })
    fireEvent.click(tile)

    expect(screen.getByText('Where is your Alpha Feed hosted?')).toBeTruthy()
    expect(screen.getByRole('button', { name: /Continue with Alpha Cloud/i })).toBeTruthy()
    expect(screen.queryByLabelText('HTTPS URL')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: /Self-Hosted Alpha/i }))
    expect(screen.getByLabelText('HTTPS URL')).toBeTruthy()
    expect(screen.getByLabelText('Scoped read-only key')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /Continue with Alpha Cloud/i })).toBeNull()
  })

  it('auto-opens configure on OAuth return and gates confirm on explicit choice + preview', async () => {
    const connectedCatalog = {
      connectors: [{ ...CATALOG_FIXTURE.connectors[0], connected: true, configured: false }],
    }
    const api = vi.fn(async (path, opts) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return connectedCatalog
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        return { projects: [{ id: '42', name: 'Main App', timezone: 'UTC' }] }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/preview')) {
        expect(opts?.method).toBe('POST')
        return {
          nothing_saved: true,
          preview_ticket: 'ticket_abc_123',
          return_window_preview: { selected_return_window: { start_utc: '2026-05-11T00:00:00Z' } },
          weeks: [{ cohort_start_utc: '2026-05-04T00:00:00Z', starters: 10, completed: 6, returned: 3 }],
        }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/confirm')) {
        const sent = JSON.parse(opts?.body || '{}')
        expect(sent.preview_ticket).toBe('ticket_abc_123')
        return { ok: true, readings_projected: 5 }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialReturnStatus="connected"
      />,
    )

    const previewBtn = await screen.findByRole('button', { name: /Preview \(nothing saved yet\)/i })
    const confirmBtn = screen.getByRole('button', { name: /Confirm & sync/i })
    await waitFor(() => expect(api).toHaveBeenCalledWith(
      expect.stringContaining('/v1/connectors/alpha_feed/projects'),
      expect.anything(),
    ))

    // Explicit radio default is null -> both Preview and Confirm stay disabled
    expect(previewBtn.disabled).toBe(true)
    expect(confirmBtn.disabled).toBe(true)

    fireEvent.click(screen.getByLabelText(/After start/i))
    expect(previewBtn.disabled).toBe(false)
    expect(confirmBtn.disabled).toBe(true)

    fireEvent.click(previewBtn)
    await waitFor(() => expect(confirmBtn.disabled).toBe(false))
    expect(screen.getByText(/Preview ready/i)).toBeTruthy()

    // Changing anchor invalidates preview and re-locks Confirm
    fireEvent.click(screen.getByLabelText(/After finish/i))
    expect(confirmBtn.disabled).toBe(true)

    // Re-preview and confirm sends preview_ticket
    fireEvent.click(previewBtn)
    await waitFor(() => expect(confirmBtn.disabled).toBe(false))
    fireEvent.click(confirmBtn)
    await waitFor(() => expect(screen.getByText(/Saved and synced/i)).toBeTruthy())
  })

  it('keeps Confirm locked after edit-and-revert or when preview omits preview_ticket', async () => {
    const connectedCatalog = {
      connectors: [{ ...CATALOG_FIXTURE.connectors[0], connected: true, configured: false }],
    }
    let previewCount = 0
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return connectedCatalog
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        return { projects: [{ id: '42', name: 'Main App', timezone: 'UTC' }] }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/preview')) {
        previewCount += 1
        return previewCount === 1
          ? { nothing_saved: true }
          : { nothing_saved: true, preview_ticket: 'ticket_fresh' }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialReturnStatus="connected"
      />,
    )

    const previewBtn = await screen.findByRole('button', { name: /Preview \(nothing saved yet\)/i })
    const confirmBtn = screen.getByRole('button', { name: /Confirm & sync/i })
    await waitFor(() => expect(api).toHaveBeenCalledWith(
      expect.stringContaining('/v1/connectors/alpha_feed/projects'),
      expect.anything(),
    ))

    fireEvent.click(screen.getByLabelText(/After start/i))
    fireEvent.click(previewBtn)
    await waitFor(() => expect(previewCount).toBe(1))
    expect(confirmBtn.disabled).toBe(true)

    fireEvent.click(previewBtn)
    await waitFor(() => expect(confirmBtn.disabled).toBe(false))

    // Edit and revert must NOT reuse the old preview ticket
    fireEvent.click(screen.getByLabelText(/After finish/i))
    fireEvent.click(screen.getByLabelText(/After start/i))
    expect(confirmBtn.disabled).toBe(true)
    expect(screen.queryByText(/Preview ready/i)).toBeNull()
  })

  it('refuses oauth completion when sessionStorage oauth_tx is missing', async () => {
    window.sessionStorage.clear()
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return CATALOG_FIXTURE
      throw new Error(`Unexpected call: ${path}`)
    })
    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialReturnStatus="oauth_callback"
        initialOAuthPayload={{ code: 'c1', state: 's1' }}
      />,
    )
    expect(await screen.findByText(/did not match this browser tab/i)).toBeTruthy()
    expect(api).not.toHaveBeenCalledWith(expect.stringContaining('/oauth/complete'), expect.anything())
  })

  it('starts OAuth saving org/surface-bound tx, completes via the same key once, and refuses wrong org', async () => {
    const navigateTo = vi.fn()
    const startApi = vi.fn(async (path, opts) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return CATALOG_FIXTURE
      if (path.startsWith('/v1/connectors/alpha_feed/oauth/start?org_id=org_1')) {
        expect(opts?.method).toBe('POST')
        expect(JSON.parse(opts?.body || '{}')).toEqual({ region: 'eu' })
        return { auth_url: 'https://auth.example.com/authorize', oauth_tx: 'tx_roundtrip_1' }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    const { unmount } = render(
      <HostedConnectorsPanel
        api={startApi}
        orgId="org_1"
        surface="settings"
        navigateTo={navigateTo}
      />,
    )
    fireEvent.click(await screen.findByRole('button', { name: /Alpha Feed/i }))
    fireEvent.click(screen.getByLabelText(/EU Cloud/i))
    fireEvent.click(screen.getByRole('button', { name: /Continue with Alpha Cloud/i }))

    await waitFor(() => expect(navigateTo).toHaveBeenCalledWith('https://auth.example.com/authorize'))
    const key = oauthTxStorageKey('alpha_feed')
    expect(JSON.parse(window.sessionStorage.getItem(key) || '{}')).toEqual({
      tx: 'tx_roundtrip_1',
      orgId: 'org_1',
      surface: 'settings',
    })
    unmount()

    let completeBody = null
    let connected = false
    const completeApi = vi.fn(async (path, opts) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) {
        return { connectors: [{ ...CATALOG_FIXTURE.connectors[0], connected, configured: false }] }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/oauth/complete?org_id=org_1')) {
        expect(opts?.method).toBe('POST')
        completeBody = JSON.parse(opts?.body || '{}')
        connected = true
        return { ok: true }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        return { projects: [{ id: '42', name: 'Main App' }] }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    const { unmount: unmount2 } = render(
      <HostedConnectorsPanel
        api={completeApi}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialReturnStatus="oauth_callback"
        initialOAuthPayload={{ code: 'code_1', state: 'state_1' }}
      />,
    )

    await waitFor(() => expect(completeBody).toEqual({
      code: 'code_1',
      state: 'state_1',
      oauth_tx: 'tx_roundtrip_1',
    }))
    expect(window.sessionStorage.getItem(key)).toBeNull()
    expect(await screen.findByRole('button', { name: /Preview \(nothing saved yet\)/i })).toBeTruthy()
    unmount2()

    // Wrong org refuses completion and still removes the stored tx
    saveHostedOAuthTx(window.sessionStorage, {
      sourceType: 'alpha_feed',
      tx: 'tx_wrong_org',
      orgId: 'org_1',
      surface: 'settings',
    })
    const wrongOrgApi = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return CATALOG_FIXTURE
      throw new Error(`Unexpected call: ${path}`)
    })
    render(
      <HostedConnectorsPanel
        api={wrongOrgApi}
        orgId="org_2"
        initialOpenSource="alpha_feed"
        initialReturnStatus="oauth_callback"
        initialOAuthPayload={{ code: 'code_2', state: 'state_2' }}
      />,
    )
    expect(await screen.findByText(/different organization/i)).toBeTruthy()
    expect(window.sessionStorage.getItem(key)).toBeNull()
    expect(wrongOrgApi).not.toHaveBeenCalledWith(expect.stringContaining('/oauth/complete'), expect.anything())
  })

  it('submits trimmed self-hosted form, refuses unavailable forms, and preserves connect success on refresh failure', async () => {
    const unavailableCatalog = {
      connectors: [{
        ...CATALOG_FIXTURE.connectors[0],
        connection_methods: [
          {
            ...CATALOG_FIXTURE.connectors[0].connection_methods[1],
            available: false,
            unavailable_reason: 'Self-hosted option is disabled on this workspace.',
          },
        ],
      }],
    }
    const unavailableApi = vi.fn(async () => unavailableCatalog)
    const { unmount } = render(<HostedConnectorsPanel api={unavailableApi} orgId="org_1" />)
    fireEvent.click(await screen.findByRole('button', { name: /Alpha Feed/i }))
    expect(screen.getByText(/Self-hosted option is disabled on this workspace\./i)).toBeTruthy()
    expect(screen.queryByRole('button', { name: /Verify & connect/i })).toBeNull()
    unmount()

    let catalogCalls = 0
    let submittedBody = null
    let discoverCalled = false
    const api = vi.fn(async (path, opts) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) {
        catalogCalls += 1
        if (catalogCalls === 1) return CATALOG_FIXTURE
        throw new Error('Temporary catalog error')
      }
      if (path.startsWith('/v1/connectors/alpha_feed/connect/self-hosted?org_id=org_1')) {
        expect(opts?.method).toBe('POST')
        submittedBody = JSON.parse(opts?.body || '{}')
        return { ok: true }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        discoverCalled = true
        return { projects: [{ id: '99', name: 'Self-Hosted App' }] }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(<HostedConnectorsPanel api={api} orgId="org_1" />)
    fireEvent.click(await screen.findByRole('button', { name: /Alpha Feed/i }))
    fireEvent.click(screen.getByRole('button', { name: /Self-Hosted Alpha/i }))
    fireEvent.change(screen.getByLabelText('HTTPS URL'), { target: { value: '  https://alpha.example.com  ' } })
    fireEvent.change(screen.getByLabelText('Scoped read-only key'), { target: { value: '  key_secret_1  ' } })
    fireEvent.click(screen.getByRole('button', { name: /Verify & connect/i }))

    await waitFor(() => expect(submittedBody).toEqual({
      host: 'https://alpha.example.com',
      api_key: 'key_secret_1',
    }))
    expect(await screen.findByText(/Could not refresh the connector list yet/i)).toBeTruthy()
    expect(await screen.findByRole('button', { name: /Preview \(nothing saved yet\)/i })).toBeTruthy()
    await waitFor(() => expect(discoverCalled).toBe(true))
  })

  it('syncs now via POST and disconnects via DELETE then closes modal', async () => {
    const configuredCatalog = {
      connectors: [{
        ...CATALOG_FIXTURE.connectors[0],
        connected: true,
        configured: true,
        sync_status: 'healthy',
        config_summary: { project_id: '42' },
      }],
    }
    const calls = []
    const api = vi.fn(async (path, opts) => {
      calls.push({ path, method: opts?.method || 'GET' })
      if (path.startsWith('/v1/connectors/hosted/catalog')) return configuredCatalog
      if (path.startsWith('/v1/connectors/alpha_feed/sync?org_id=org_1')) {
        expect(opts?.method).toBe('POST')
        return { ok: true, readings_projected: 5 }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/disconnect?org_id=org_1')) {
        expect(opts?.method).toBe('DELETE')
        return { ok: true }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(<HostedConnectorsPanel api={api} orgId="org_1" />)
    fireEvent.click(await screen.findByRole('button', { name: /Alpha Feed/i }))

    fireEvent.click(screen.getByRole('button', { name: /Sync now/i }))
    expect(await screen.findByText(/Synced \(5 readings\)\./i)).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: /Disconnect/i }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(calls.some((c) => c.method === 'DELETE' && c.path.includes('/disconnect'))).toBe(true)
  })

  it('loads dependent options, ignores stale responses, and clears child immediately on parent change', async () => {
    const slowA = deferred()
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return DEPENDENT_CATALOG_FIXTURE
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        return {
          projects: [
            { id: 'proj_a', name: 'Project A' },
            { id: 'proj_b', name: 'Project B' },
          ],
        }
      }
      if (path.includes('project_id=proj_a')) return slowA.promise
      if (path.includes('project_id=proj_b')) return { events: [{ id: 'ev_b', name: 'Event B' }] }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialReturnStatus="connected"
      />,
    )

    const projectSelect = await screen.findByLabelText('Project')
    await waitFor(() => expect(screen.getByRole('option', { name: 'Project A' })).toBeTruthy())

    // Start slow Project A request, switch to Project B immediately
    fireEvent.change(projectSelect, { target: { value: 'proj_a' } })
    fireEvent.change(projectSelect, { target: { value: 'proj_b' } })

    await waitFor(() => expect(screen.getByRole('option', { name: 'Event B' })).toBeTruthy())
    const eventSelect = screen.getByLabelText('Activation event')
    fireEvent.change(eventSelect, { target: { value: 'ev_b' } })
    const previewBtn = screen.getByRole('button', { name: /Preview \(nothing saved yet\)/i })
    expect(previewBtn.disabled).toBe(false)

    // Resolving stale Project A response must NOT overwrite Project B options or selection
    slowA.resolve({ events: [{ id: 'ev_a', name: 'Event A' }] })
    await waitFor(() => expect(screen.queryByRole('option', { name: 'Event A' })).toBeNull())
    expect(screen.getByLabelText('Activation event').value).toBe('ev_b')

    // Changing parent back clears child selection immediately and disables Preview
    fireEvent.change(projectSelect, { target: { value: '' } })
    expect(screen.getByLabelText('Activation event').value).toBe('')
    expect(previewBtn.disabled).toBe(true)
  })

  it('carries each project timezone into a declared dependent timezone_name on every project change', async () => {
    const timezoneCatalog = {
      connectors: [{
        ...CATALOG_FIXTURE.connectors[0],
        connected: true,
        configured: false,
        setup: {
          ...CATALOG_FIXTURE.connectors[0].setup,
          fields: [
            { name: 'project_id', label: 'Project', type: 'select', required: true, options_from: 'projects' },
            { name: 'timezone_name', label: 'Timezone', type: 'text', depends_on: 'project_id' },
            CATALOG_FIXTURE.connectors[0].setup.fields[1],
          ],
        },
      }],
    }
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return timezoneCatalog
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        return {
          projects: [
            { id: 'p1', name: 'Project One', timezone: 'UTC' },
            { id: 'p2', name: 'Project Two', timezone: 'Europe/Madrid' },
          ],
        }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialReturnStatus="connected"
      />,
    )

    const projectSelect = await screen.findByLabelText('Project')
    await waitFor(() => expect(screen.getByRole('option', { name: 'Project Two' })).toBeTruthy())

    // The dependent reset must not wipe the carried timezone
    fireEvent.change(projectSelect, { target: { value: 'p1' } })
    expect(screen.getByLabelText('Timezone').value).toBe('UTC')

    // A later project switch refreshes it instead of leaving the first project's timezone behind
    fireEvent.change(projectSelect, { target: { value: 'p2' } })
    expect(screen.getByLabelText('Timezone').value).toBe('Europe/Madrid')
  })

  it('locks configure inputs while a confirm is in flight and drops edits made during it', async () => {
    const confirmResponse = deferred()
    const connectedCatalog = {
      connectors: [{ ...CATALOG_FIXTURE.connectors[0], connected: true, configured: false }],
    }
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return connectedCatalog
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        return { projects: [{ id: '42', name: 'Main App', timezone: 'UTC' }] }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/preview')) {
        return { nothing_saved: true, preview_ticket: 'ticket_busy_1' }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/confirm')) return confirmResponse.promise
      throw new Error(`Unexpected call: ${path}`)
    })

    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialReturnStatus="connected"
      />,
    )

    const previewBtn = await screen.findByRole('button', { name: /Preview \(nothing saved yet\)/i })
    fireEvent.click(screen.getByLabelText(/After start/i))
    fireEvent.click(previewBtn)
    const confirmBtn = screen.getByRole('button', { name: /Confirm & sync/i })
    await waitFor(() => expect(confirmBtn.disabled).toBe(false))

    fireEvent.click(confirmBtn)

    const afterStart = screen.getByLabelText(/After start/i)
    const projectSelect = screen.getByLabelText('Project')
    await waitFor(() => expect(afterStart.disabled).toBe(true))
    expect(projectSelect.disabled).toBe(true)

    // An edit attempted during the in-flight confirm is refused rather than shown as saved
    fireEvent.click(screen.getByLabelText(/After finish/i))
    expect(screen.getByLabelText(/After start/i).checked).toBe(true)

    confirmResponse.resolve({ ok: true, readings_projected: 5 })
    await waitFor(() => expect(screen.getByText(/Saved and synced/i)).toBeTruthy())
  })

  it('ignores stale catalog GET responses that resolve after a newer refresh', async () => {
    const firstCatalog = deferred()
    let calls = 0
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) {
        calls += 1
        if (calls === 1) return firstCatalog.promise
        return { connectors: [{ ...CATALOG_FIXTURE.connectors[0], connected: true, configured: true }] }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    const { rerender } = render(<HostedConnectorsPanel api={api} orgId="org_1" />)
    // Switch org triggers a newer catalog request that finishes first
    rerender(<HostedConnectorsPanel api={api} orgId="org_2" />)
    expect(await screen.findByText('Connected')).toBeTruthy()

    // Older disconnected catalog resolves late and must be ignored
    firstCatalog.resolve(CATALOG_FIXTURE)
    await waitFor(() => expect(screen.getByText('Connected')).toBeTruthy())
    expect(screen.queryByText('Set up')).toBeNull()
  })

  it('traps Tab/Shift+Tab, busy-guards Escape, and restores focus to matching tile on auto-open close', async () => {
    const pendingPreview = deferred()
    const connectedCatalog = {
      connectors: [{ ...CATALOG_FIXTURE.connectors[0], connected: true, configured: false }],
    }
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return connectedCatalog
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        return { projects: [{ id: '42', name: 'Main App' }] }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/preview')) return pendingPreview.promise
      throw new Error(`Unexpected call: ${path}`)
    })

    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialReturnStatus="connected"
      />,
    )

    const dialog = await screen.findByRole('dialog')
    const closeBtn = screen.getByRole('button', { name: 'Close' })
    const changeBtn = screen.getByRole('button', { name: /Change connection method/i })
    await waitFor(() => expect(api).toHaveBeenCalledWith(
      expect.stringContaining('/v1/connectors/alpha_feed/projects'),
      expect.anything(),
    ))

    // Tab wraps from last button to Close; Shift+Tab wraps from Close to last button
    changeBtn.focus()
    fireEvent.keyDown(dialog, { key: 'Tab' })
    expect(document.activeElement).toBe(closeBtn)
    closeBtn.focus()
    fireEvent.keyDown(dialog, { key: 'Tab', shiftKey: true })
    expect(document.activeElement).toBe(changeBtn)

    // Start in-flight preview -> Escape must NOT close and Close must be disabled while busy
    fireEvent.click(screen.getByLabelText(/After start/i))
    fireEvent.click(screen.getByRole('button', { name: /Preview \(nothing saved yet\)/i }))
    expect(closeBtn.disabled).toBe(true)
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.getByRole('dialog')).toBeTruthy()

    pendingPreview.resolve({ nothing_saved: true, preview_ticket: 't_done' })
    await waitFor(() => expect(screen.getByRole('button', { name: /Confirm & sync/i }).disabled).toBe(false))
    await waitFor(() => expect(closeBtn.disabled).toBe(false))

    // Idle Escape closes modal and restores focus to matching connector tile
    fireEvent.keyDown(document, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    const tile = screen.getByRole('button', { name: /Alpha Feed/i })
    await waitFor(() => expect(document.activeElement).toBe(tile))
  })

  it('invalidates an in-flight preview response after edit-and-revert', async () => {
    const pendingPreview = deferred()
    const connectedCatalog = {
      connectors: [{ ...CATALOG_FIXTURE.connectors[0], connected: true, configured: false }],
    }
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return connectedCatalog
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        return { projects: [{ id: '42', name: 'Main App', timezone: 'UTC' }] }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/preview')) return pendingPreview.promise
      throw new Error(`Unexpected call: ${path}`)
    })

    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialReturnStatus="connected"
      />,
    )

    const previewBtn = await screen.findByRole('button', { name: /Preview \(nothing saved yet\)/i })
    const confirmBtn = screen.getByRole('button', { name: /Confirm & sync/i })
    await waitFor(() => expect(api).toHaveBeenCalledWith(
      expect.stringContaining('/v1/connectors/alpha_feed/projects'),
      expect.anything(),
    ))

    fireEvent.click(screen.getByLabelText(/After start/i))
    fireEvent.click(previewBtn)

    // Edit and revert while Preview request is still in flight
    fireEvent.click(screen.getByLabelText(/After finish/i))
    fireEvent.click(screen.getByLabelText(/After start/i))

    pendingPreview.resolve({ nothing_saved: true, preview_ticket: 'ticket_stale_inflight' })
    await waitFor(() => expect(previewBtn.disabled).toBe(false))
    expect(confirmBtn.disabled).toBe(true)
    expect(screen.queryByText(/Preview ready/i)).toBeNull()
  })

  it('resets stale project and child selections on reconnect', async () => {
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return DEPENDENT_CATALOG_FIXTURE
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        return { projects: [{ id: 'proj_a', name: 'Project A' }, { id: 'proj_b', name: 'Project B' }] }
      }
      if (path.includes('project_id=proj_a')) return { events: [{ id: 'ev_a', name: 'Event A' }] }
      if (path.includes('project_id=proj_b')) return { events: [{ id: 'ev_b', name: 'Event B' }] }
      if (path.startsWith('/v1/connectors/alpha_feed/connect/self-hosted')) return { ok: true }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialReturnStatus="connected"
      />,
    )

    const projectSelect = await screen.findByLabelText('Project')
    await waitFor(() => expect(screen.getByRole('option', { name: 'Project A' })).toBeTruthy())
    fireEvent.change(projectSelect, { target: { value: 'proj_a' } })
    await waitFor(() => expect(screen.getByRole('option', { name: 'Event A' })).toBeTruthy())
    fireEvent.change(screen.getByLabelText('Activation event'), { target: { value: 'ev_a' } })
    expect(screen.getByRole('button', { name: /Preview \(nothing saved yet\)/i }).disabled).toBe(false)

    // Switch to reconnect form and connect a new account
    fireEvent.click(screen.getByRole('button', { name: /Change connection method/i }))
    fireEvent.click(screen.getByRole('button', { name: /Self-Hosted Alpha/i }))
    fireEvent.change(screen.getByLabelText('HTTPS URL'), { target: { value: 'https://new.example.com' } })
    fireEvent.change(screen.getByLabelText('Scoped read-only key'), { target: { value: 'key_new_2' } })
    fireEvent.click(screen.getByRole('button', { name: /Verify & connect/i }))

    const resetProject = await screen.findByLabelText('Project')
    await waitFor(() => expect(screen.getByRole('option', { name: 'Project B' })).toBeTruthy())
    expect(resetProject.value).toBe('')
    expect(screen.getByLabelText('Activation event').value).toBe('')
    expect(screen.getByRole('button', { name: /Preview \(nothing saved yet\)/i }).disabled).toBe(true)
  })

  it('refuses oauth completion when stored surface does not match current surface', async () => {
    const key = oauthTxStorageKey('alpha_feed')
    saveHostedOAuthTx(window.sessionStorage, {
      sourceType: 'alpha_feed',
      tx: 'tx_wrong_surface',
      orgId: 'org_1',
      surface: 'wizard',
    })
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return CATALOG_FIXTURE
      throw new Error(`Unexpected call: ${path}`)
    })
    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        surface="settings"
        initialOpenSource="alpha_feed"
        initialReturnStatus="oauth_callback"
        initialOAuthPayload={{ code: 'code_s', state: 'state_s' }}
      />,
    )
    expect(await screen.findByText(/different setup screen/i)).toBeTruthy()
    expect(window.sessionStorage.getItem(key)).toBeNull()
    expect(api).not.toHaveBeenCalledWith(expect.stringContaining('/oauth/complete'), expect.anything())
  })

  it('defers discovery until OAuth reconnect completes', async () => {
    const completeDeferred = deferred()
    const preConnectedCatalog = {
      connectors: [{ ...CATALOG_FIXTURE.connectors[0], connected: true, configured: false }],
    }
    saveHostedOAuthTx(window.sessionStorage, {
      sourceType: 'alpha_feed',
      tx: 'tx_defer_disc',
      orgId: 'org_1',
      surface: 'settings',
    })
    let discoverCalls = 0
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return preConnectedCatalog
      if (path.startsWith('/v1/connectors/alpha_feed/oauth/complete')) return completeDeferred.promise
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        discoverCalls += 1
        return { projects: [{ id: 'proj_new_oauth', name: 'New OAuth Account' }] }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        surface="settings"
        initialOpenSource="alpha_feed"
        initialReturnStatus="oauth_callback"
        initialOAuthPayload={{ code: 'code_new', state: 'state_new' }}
      />,
    )

    await waitFor(() => expect(api).toHaveBeenCalledWith(
      expect.stringContaining('/v1/connectors/alpha_feed/oauth/complete'),
      expect.anything(),
    ))
    expect(discoverCalls).toBe(0)

    completeDeferred.resolve({ ok: true })
    await waitFor(() => expect(discoverCalls).toBe(1))
    expect(await screen.findByRole('option', { name: 'New OAuth Account' })).toBeTruthy()
  })

  it('discards a delayed stale discovery response after reconnect reset', async () => {
    const slowFirstDiscover = deferred()
    let discoverCalls = 0
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return DEPENDENT_CATALOG_FIXTURE
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        discoverCalls += 1
        if (discoverCalls === 1) return slowFirstDiscover.promise
        return {
          projects: [
            { id: 'proj_new_1', name: 'New One' },
            { id: 'proj_new_2', name: 'New Two' },
          ],
        }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/connect/self-hosted')) return { ok: true }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialReturnStatus="connected"
      />,
    )

    await waitFor(() => expect(discoverCalls).toBe(1))

    // Reconnect while the first discovery request is still pending
    fireEvent.click(screen.getByRole('button', { name: /Change connection method/i }))
    fireEvent.click(screen.getByRole('button', { name: /Self-Hosted Alpha/i }))
    fireEvent.change(screen.getByLabelText('HTTPS URL'), { target: { value: 'https://fresh.example.com' } })
    fireEvent.change(screen.getByLabelText('Scoped read-only key'), { target: { value: 'key_fresh_1' } })
    fireEvent.click(screen.getByRole('button', { name: /Verify & connect/i }))

    await waitFor(() => expect(discoverCalls).toBe(2))
    expect(await screen.findByRole('option', { name: 'New One' })).toBeTruthy()
    expect(screen.getByRole('option', { name: 'New Two' })).toBeTruthy()

    // Late resolution of the first account's discovery must be discarded
    slowFirstDiscover.resolve({ projects: [{ id: 'proj_old', name: 'Old Account' }] })
    await new Promise((r) => setTimeout(r, 20))
    await waitFor(() => expect(screen.getByLabelText('Project').value).toBe(''))
    expect(screen.queryByRole('option', { name: 'Old Account' })).toBeNull()
    expect(screen.getByRole('option', { name: 'New One' })).toBeTruthy()
    expect(screen.getByRole('option', { name: 'New Two' })).toBeTruthy()
  })

  it('does not fall back to previous account discovery or clear error on failed OAuth reconnect', async () => {
    const preConnectedCatalog = {
      connectors: [{ ...CATALOG_FIXTURE.connectors[0], connected: true, configured: false }],
    }

    // (a) Valid tx, but POST /oauth/complete rejects
    saveHostedOAuthTx(window.sessionStorage, {
      sourceType: 'alpha_feed',
      tx: 'tx_fail_reconnect',
      orgId: 'org_1',
      surface: 'settings',
    })
    let discoverCalls = 0
    const rejectApi = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return preConnectedCatalog
      if (path.startsWith('/v1/connectors/alpha_feed/oauth/complete')) {
        throw new Error('OAuth exchange rejected by provider')
      }
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        discoverCalls += 1
        return { projects: [{ id: 'proj_old', name: 'Previous Account' }] }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/connect/self-hosted')) {
        return { ok: true }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    const { unmount } = render(
      <HostedConnectorsPanel
        api={rejectApi}
        orgId="org_1"
        surface="settings"
        initialOpenSource="alpha_feed"
        initialReturnStatus="oauth_callback"
        initialOAuthPayload={{ code: 'code_bad', state: 'state_bad' }}
      />,
    )

    expect(await screen.findByText(/OAuth exchange rejected by provider/i)).toBeTruthy()
    await new Promise((r) => setTimeout(r, 20))
    expect(discoverCalls).toBe(0)
    expect(screen.getByText('Where is your Alpha Feed hosted?')).toBeTruthy()
    expect(screen.getByText(/OAuth exchange rejected by provider/i)).toBeTruthy()

    // Completing a form reconnect clears oauthPending and discovers the new account
    fireEvent.click(screen.getByRole('button', { name: /Self-Hosted Alpha/i }))
    fireEvent.change(screen.getByLabelText('HTTPS URL'), { target: { value: 'https://recovered.example.com' } })
    fireEvent.change(screen.getByLabelText('Scoped read-only key'), { target: { value: 'key_rec_1' } })
    fireEvent.click(screen.getByRole('button', { name: /Verify & connect/i }))
    await waitFor(() => expect(discoverCalls).toBe(1))
    unmount()

    // (b) Missing / mismatched oauth_tx on a pre-connected unconfigured connector
    window.sessionStorage.clear()
    let missingTxDiscoverCalls = 0
    const missingTxApi = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return preConnectedCatalog
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        missingTxDiscoverCalls += 1
        return { projects: [{ id: 'proj_old', name: 'Previous Account' }] }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(
      <HostedConnectorsPanel
        api={missingTxApi}
        orgId="org_1"
        surface="settings"
        initialOpenSource="alpha_feed"
        initialReturnStatus="oauth_callback"
        initialOAuthPayload={{ code: 'code_orphan', state: 'state_orphan' }}
      />,
    )

    expect(await screen.findByText(/did not match this browser tab/i)).toBeTruthy()
    await new Promise((r) => setTimeout(r, 20))
    expect(missingTxDiscoverCalls).toBe(0)
    expect(screen.getByText('Where is your Alpha Feed hosted?')).toBeTruthy()
    expect(screen.getByText(/did not match this browser tab/i)).toBeTruthy()
  })

  it('keeps connection actions disabled until catalog refresh settles after OAuth or form reconnect', async () => {
    const preConnectedCatalog = {
      connectors: [{ ...CATALOG_FIXTURE.connectors[0], connected: true, configured: false }],
    }

    // (a) OAuth reconnect with deferred post-complete catalog refresh
    const oauthRefresh = deferred()
    saveHostedOAuthTx(window.sessionStorage, {
      sourceType: 'alpha_feed',
      tx: 'tx_slow_refresh_oauth',
      orgId: 'org_1',
      surface: 'settings',
    })
    let oauthCatalogCalls = 0
    let oauthStartCalls = 0
    let oauthDiscoverCalls = 0
    const oauthApi = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) {
        oauthCatalogCalls += 1
        return oauthCatalogCalls === 1 ? preConnectedCatalog : oauthRefresh.promise
      }
      if (path.startsWith('/v1/connectors/alpha_feed/oauth/complete')) return { ok: true }
      if (path.startsWith('/v1/connectors/alpha_feed/oauth/start')) {
        oauthStartCalls += 1
        return { auth_url: 'https://auth.example.com/authorize', oauth_tx: 'tx_should_not_start' }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        oauthDiscoverCalls += 1
        return { projects: [{ id: 'proj_after_oauth_refresh', name: 'After OAuth Refresh' }] }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    const { unmount } = render(
      <HostedConnectorsPanel
        api={oauthApi}
        orgId="org_1"
        surface="settings"
        initialOpenSource="alpha_feed"
        initialReturnStatus="oauth_callback"
        initialOAuthPayload={{ code: 'code_slow', state: 'state_slow' }}
      />,
    )

    await waitFor(() => expect(oauthCatalogCalls).toBe(2))
    expect(screen.getByText('Where is your Alpha Feed hosted?')).toBeTruthy()
    const oauthBtn = screen.getByRole('button', { name: /Opening authorization/i })
    const cloudCard = screen.getByRole('button', { name: /Alpha Cloud/i })
    const selfHostedCard = screen.getByRole('button', { name: /Self-Hosted Alpha/i })
    const oauthCloseBtn = screen.getByRole('button', { name: 'Close' })
    expect(oauthBtn.disabled).toBe(true)
    expect(cloudCard.disabled).toBe(true)
    expect(selfHostedCard.disabled).toBe(true)
    expect(oauthCloseBtn.disabled).toBe(true)
    fireEvent.click(oauthBtn)
    fireEvent.click(selfHostedCard)
    fireEvent.click(oauthCloseBtn)
    fireEvent.keyDown(document, { key: 'Escape' })
    fireEvent.click(document.querySelector('.integration-source-modal-backdrop'))
    expect(screen.getByRole('dialog')).toBeTruthy()
    expect(oauthStartCalls).toBe(0)
    expect(oauthDiscoverCalls).toBe(0)
    expect(screen.getByText('Where is your Alpha Feed hosted?')).toBeTruthy()

    oauthRefresh.resolve(preConnectedCatalog)
    await waitFor(() => expect(oauthDiscoverCalls).toBe(1))
    expect(await screen.findByRole('option', { name: 'After OAuth Refresh' })).toBeTruthy()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Close' }).disabled).toBe(false))
    unmount()

    // (b) Form reconnect with deferred post-connect catalog refresh
    const formRefresh = deferred()
    let formCatalogCalls = 0
    let formConnectCalls = 0
    let formDiscoverCalls = 0
    const formApi = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) {
        formCatalogCalls += 1
        return formCatalogCalls === 1 ? CATALOG_FIXTURE : formRefresh.promise
      }
      if (path.startsWith('/v1/connectors/alpha_feed/connect/self-hosted')) {
        formConnectCalls += 1
        return { ok: true }
      }
      if (path.startsWith('/v1/connectors/alpha_feed/projects')) {
        formDiscoverCalls += 1
        return { projects: [{ id: 'proj_after_form_refresh', name: 'After Form Refresh' }] }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(<HostedConnectorsPanel api={formApi} orgId="org_1" />)
    fireEvent.click(await screen.findByRole('button', { name: /Alpha Feed/i }))
    fireEvent.click(screen.getByRole('button', { name: /Self-Hosted Alpha/i }))
    fireEvent.change(screen.getByLabelText('HTTPS URL'), { target: { value: 'https://slow.example.com' } })
    fireEvent.change(screen.getByLabelText('Scoped read-only key'), { target: { value: 'key_slow_1' } })
    fireEvent.click(screen.getByRole('button', { name: /Verify & connect/i }))

    await waitFor(() => expect(formCatalogCalls).toBe(2))
    expect(formConnectCalls).toBe(1)
    expect(screen.getByText('Where is your Alpha Feed hosted?')).toBeTruthy()
    const submitBtn = screen.getByRole('button', { name: /Verifying/i })
    const formCloudCard = screen.getByRole('button', { name: /Alpha Cloud/i })
    const formSelfCard = screen.getByRole('button', { name: /Self-Hosted Alpha/i })
    const formCloseBtn = screen.getByRole('button', { name: 'Close' })
    expect(submitBtn.disabled).toBe(true)
    expect(formCloudCard.disabled).toBe(true)
    expect(formSelfCard.disabled).toBe(true)
    expect(formCloseBtn.disabled).toBe(true)
    fireEvent.click(submitBtn)
    fireEvent.click(formCloudCard)
    fireEvent.click(formCloseBtn)
    fireEvent.keyDown(document, { key: 'Escape' })
    fireEvent.click(document.querySelector('.integration-source-modal-backdrop'))
    expect(screen.getByRole('dialog')).toBeTruthy()
    expect(formConnectCalls).toBe(1)
    expect(formDiscoverCalls).toBe(0)
    expect(screen.getByText('Where is your Alpha Feed hosted?')).toBeTruthy()

    formRefresh.resolve(preConnectedCatalog)
    await waitFor(() => expect(formDiscoverCalls).toBe(1))
    expect(await screen.findByRole('option', { name: 'After Form Refresh' })).toBeTruthy()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Close' }).disabled).toBe(false))
  })

  it('resets OAuth navigation busy state on persisted pageshow restore', async () => {
    const navigateTo = vi.fn()
    const api = vi.fn(async (path) => {
      if (path.startsWith('/v1/connectors/hosted/catalog')) return CATALOG_FIXTURE
      if (path.startsWith('/v1/connectors/alpha_feed/oauth/start')) {
        return { auth_url: 'https://auth.example.com/authorize', oauth_tx: 'tx_bfcache_1' }
      }
      throw new Error(`Unexpected call: ${path}`)
    })

    render(<HostedConnectorsPanel api={api} orgId="org_1" navigateTo={navigateTo} />)
    fireEvent.click(await screen.findByRole('button', { name: /Alpha Feed/i }))
    fireEvent.click(screen.getByRole('button', { name: /Continue with Alpha Cloud/i }))

    await waitFor(() => expect(navigateTo).toHaveBeenCalledWith('https://auth.example.com/authorize'))
    const closeBtn = screen.getByRole('button', { name: 'Close' })
    expect(closeBtn.disabled).toBe(true)
    expect(screen.getByRole('button', { name: /Opening authorization/i }).disabled).toBe(true)

    const nonPersisted = new Event('pageshow')
    Object.defineProperty(nonPersisted, 'persisted', { value: false })
    window.dispatchEvent(nonPersisted)
    expect(closeBtn.disabled).toBe(true)

    const persisted = new Event('pageshow')
    Object.defineProperty(persisted, 'persisted', { value: true })
    window.dispatchEvent(persisted)
    await waitFor(() => expect(closeBtn.disabled).toBe(false))
    expect(screen.getByRole('button', { name: /Continue with Alpha Cloud/i }).disabled).toBe(false)

    fireEvent.click(closeBtn)
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })
})
