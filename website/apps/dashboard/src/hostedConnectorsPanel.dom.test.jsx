import React from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { HostedConnectorsPanel } from './HostedConnectorsPanel.jsx'

afterEach(() => {
  cleanup()
})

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
})
