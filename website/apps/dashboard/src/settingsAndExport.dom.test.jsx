// settingsAndExport.dom.test.jsx — Stage 5 (#17585 / D19 Option A) DOM tests:
//   - 8+ integrations compact rows + search/status filter + `+ Connect data source`
//     searchable category picker menu + `Upload files` & `View captured sessions →`
//   - Step-up ExportDialog (`403 REAUTH_REQUIRED` interception + owner gate)
//   - Advanced Permissions Hub (retires untagged/backfill/comma-ID plumbing,
//     Admin Kill-Switch, Preview Effective Access User ∩ Agent)
import React from 'react'
import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import {
  CompactIntegrationsDirectory,
  ConnectDataSourceModal,
  buildCompactIntegrationRows,
  filterCompactIntegrationRows,
} from './SettingsIntegrationsMenu.jsx'
import { ExportDialog, executeExportDownload } from './ExportDialog.jsx'
import {
  AccessActivityPanel,
  OrgAgentsDirectoryPanel,
  PeopleGroupsMatrixPanel,
  SpacesAccessPanel,
  usePermissionsData,
} from './AdvancedPermissionsHub.jsx'
import { ConnectedAgentsPanel } from './ConnectedAgentsPanel.jsx'
import { PermissionMatrix } from './PermissionMatrix.jsx'
import { ProfileTab } from './profile.jsx'
import { App } from './main.jsx'

vi.setConfig({ testTimeout: 15000 })

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

test('#17585 / D19 Option A: 10 connected integrations render as compact rows with search, status filters, and + Connect data source picker', () => {
  const hosted = [
    { source_type: 'posthog', name: 'PostHog', connected: true, configured: true, sync_status: 'ok' },
    { source_type: 'stripe', name: 'Stripe', connected: true, configured: true, sync_status: 'ok' },
    { source_type: 'hubspot', name: 'HubSpot', connected: true, configured: false, sync_status: 'error' },
    { source_type: 'linear', name: 'Linear', connected: true, configured: true, sync_status: 'ok' },
    { source_type: 'notion', name: 'Notion', connected: true, configured: true, sync_status: 'ok' },
    { source_type: 'slack', name: 'Slack', connected: true, configured: true, sync_status: 'ok' },
    { source_type: 'jira', name: 'Jira', connected: true, configured: true, sync_status: 'ok' },
    { source_type: 'zendesk', name: 'Zendesk', connected: true, configured: true, sync_status: 'ok' },
  ]
  const rows = buildCompactIntegrationRows({
    githubConnected: true,
    issuesOn: true,
    docsOn: true,
    reposCount: 14,
    sessionsOn: true,
    sessionsCount: 5,
    hostedConnectors: hosted,
  })
  expect(rows).toHaveLength(10)

  const onConnect = vi.fn()
  const onOpenSources = vi.fn()
  render(
    <CompactIntegrationsDirectory
      rows={rows}
      onConnectClick={onConnect}
      onConfigureRow={() => {}}
      onOpenSources={onOpenSources}
    />,
  )

  expect(screen.getByText('9 active of 10 connected integrations')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: '+ Connect data source' }))
  expect(onConnect).toHaveBeenCalledOnce()

  // View captured sessions shortcut jumps to Knowledge → Sources
  fireEvent.click(screen.getByRole('button', { name: 'View captured sessions →' }))
  expect(onOpenSources).toHaveBeenCalledOnce()

  // Status filter isolates Needs attention (HubSpot)
  fireEvent.click(screen.getByRole('button', { name: 'Needs attention' }))
  expect(screen.getByText('HubSpot')).toBeTruthy()
  expect(screen.queryByText('PostHog')).toBeNull()

  // Search filter works cleanly
  fireEvent.click(screen.getByRole('button', { name: 'All' }))
  fireEvent.change(screen.getByLabelText('Filter connected integrations'), { target: { value: 'zendesk' } })
  expect(screen.getByText('Zendesk')).toBeTruthy()
  expect(screen.queryByText('Stripe')).toBeNull()
})

test('#17585 / D19 Option A: + Connect data source picker filters by category and routes Upload files to Knowledge → Sources', () => {
  const onSelectUpload = vi.fn()
  const onClose = vi.fn()
  render(
    <ConnectDataSourceModal
      open
      onClose={onClose}
      githubConnected={false}
      onSelectUpload={onSelectUpload}
    />,
  )
  fireEvent.click(screen.getByRole('button', { name: 'Upload' }))
  expect(screen.getByText('Upload files')).toBeTruthy()
  expect(screen.queryByText('Slack')).toBeNull()

  fireEvent.click(screen.getByRole('button', { name: /Upload files/ }))
  expect(onClose).toHaveBeenCalledOnce()
  expect(onSelectUpload).toHaveBeenCalledOnce()
})

test('#17585 / #17584: ExportDialog enforces owner gate and executeExportDownload intercepts 403 REAUTH_REQUIRED', async () => {
  const { rerender } = render(
    <ExportDialog open orgId="org_1" orgName="Acme" isOwner={false} onClose={() => {}} />,
  )
  expect(screen.getByRole('alert').textContent).toMatch(/Only Organization owners/)
  expect(screen.queryByRole('button', { name: /Verify & export/ })).toBeNull()

  const onStart = vi.fn()
  rerender(
    <ExportDialog open orgId="org_1" orgName="Acme" graphId="g_1" graphName="Main" isOwner onClose={() => {}} onStartExport={onStart} />,
  )
  fireEvent.click(screen.getByLabelText(/JSON-LD 1.1/))
  fireEvent.click(screen.getByRole('button', { name: 'Verify & export' }))
  expect(onStart).toHaveBeenCalledWith(expect.objectContaining({
    orgId: 'org_1',
    graphId: 'g_1',
    format: 'jsonld',
  }))

  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
    ok: false,
    status: 403,
    json: async () => ({ detail: { error_code: 'REAUTH_REQUIRED', message: 'Recent sign-in required.' } }),
  }))
  const res = await executeExportDownload({ orgId: 'org_1', graphId: 'g_1', format: 'jsonld' })
  expect(res.status).toBe('reauth_required')
})

test('#17585: Advanced Permissions Hub retires migration plumbing and wires Kill-Switch + Preview Effective Access', async () => {
  render(
    <SpacesAccessPanel
      config={{
        org_id: 'org_1',
        entitled: true,
        enabled: true,
        mode: 'shadow',
        default_space_id: 'core',
        spaces: [{ scope_id: 'core', name: 'Core', preset: 'team_scoped', item_count: 10 }],
      }}
      graphs={[{ graph_id: 'g_1', name: 'Main' }]}
      selectedGraphId="g_1"
      mutate={vi.fn()}
    />,
  )
  expect(screen.queryByText(/Backfill untagged items/i)).toBeNull()
  expect(screen.queryByText(/untagged items/i)).toBeNull()
  expect(screen.queryByText(/Item IDs, separated by commas/i)).toBeNull()
  cleanup()

  const permRequest = vi.fn(async (path, opts = {}) => {
    if (path.startsWith('/v1/permissions/agents?')) {
      return { agents: [{ agent_id: 'ag_1', name: 'Build Bot', status: 'active', harness: 'codex' }] }
    }
    if (path.includes('/disable')) {
      return { agent_id: 'ag_1', status: 'disabled', policy_epochs: { agent: 2 } }
    }
    if (path.startsWith('/v1/permissions/quarantine')) return { items: [] }
    if (path.startsWith('/v1/permissions/audit')) return { events: [] }
    if (path.startsWith('/v1/permissions/effective')) {
      return {
        can_read: true,
        can_write: false,
        can_delete: false,
        can_share_internal: true,
        can_share_external: false,
        allow_raw_sources: false,
        reason: 'user_agent_intersection',
        allowed_scope_ids: ['core'],
      }
    }
    return {}
  })

  render(
    <OrgAgentsDirectoryPanel
      permRequest={permRequest}
      orgId="org_1"
      graphs={[{ graph_id: 'g_1', name: 'Main' }]}
      spaces={[]}
      endpoints={[]}
      mutateConfig={vi.fn()}
    />,
  )
  await screen.findByText('Build Bot')
  fireEvent.click(screen.getByRole('button', { name: 'Disable (Kill-Switch)' }))
  await waitFor(() => {
    expect(permRequest).toHaveBeenCalledWith(
      '/v1/permissions/agents/ag_1/disable',
      expect.objectContaining({ method: 'POST' }),
    )
  })
  cleanup()

  render(
    <AccessActivityPanel
      permRequest={permRequest}
      orgId="org_1"
      graphs={[{ graph_id: 'g_1', name: 'Main' }]}
      members={[{ user_id: '11111111-1111-1111-1111-111111111111', email: 'alice@example.com' }]}
      mutateConfig={vi.fn()}
    />,
  )
  await screen.findByText('Preview Effective Access (User ∩ Agent)')
  fireEvent.click(screen.getByRole('button', { name: 'Preview access' }))
  await screen.findByText('Read: Allowed')
  expect(screen.getByText('Write: Denied')).toBeTruthy()
  expect(screen.getByText('Share (External): Denied')).toBeTruthy()
})

test('#17585 review R2 P2-1: PeopleGroupsMatrixPanel matches graph_id=default only on the default graph, never colliding across custom graphs', async () => {
  const permRequest = vi.fn(async (path, opts = {}) => {
    if (path.startsWith('/v1/permissions/groups')) {
      return { groups: [{ group_id: 'grp_1', name: 'Engineers', members: [] }] }
    }
    if (path.startsWith('/v1/permissions/space-grants') && (!opts.method || opts.method === 'GET')) {
      return {
        grants: [
          {
            grant_id: 'gr_default_only',
            principal_type: 'group',
            principal_id: 'grp_1',
            scope_id: 'core',
            graph_id: 'default',
            status: 'active',
            can_read: true,
            can_write: false,
            can_delete: false,
            can_share_internal: false,
            can_share_external: false,
            allow_raw_sources: false,
          },
        ],
      }
    }
    return { ok: true }
  })

  render(
    <PeopleGroupsMatrixPanel
      permRequest={permRequest}
      orgId="org_1"
      graphs={[
        { graph_id: 'g_main', kind: 'default', name: 'Main' },
        { graph_id: 'g_custom', kind: 'custom', name: 'Custom' },
      ]}
      members={[]}
      spaces={[{ scope_id: 'core', name: 'Core' }]}
    />,
  )

  await screen.findByLabelText('Main — Read')
  // Default graph inherits the graph_id='default' grant; Custom graph must NOT!
  expect(screen.getByLabelText('Main — Read').checked).toBe(true)
  expect(screen.getByLabelText('Custom — Read').checked).toBe(false)

  // Saving an edit to Main must PATCH gr_default_only for Main and NEVER DELETE it for Custom
  fireEvent.click(screen.getByLabelText('Main — Write'))
  fireEvent.click(screen.getByRole('button', { name: /Save Space permissions/i }))
  await waitFor(() => {
    expect(permRequest).toHaveBeenCalledWith(
      '/v1/permissions/space-grants/gr_default_only',
      expect.objectContaining({ method: 'PATCH' }),
    )
  })
  const deleteCalls = permRequest.mock.calls.filter(([, o]) => o?.method === 'DELETE')
  expect(deleteCalls).toHaveLength(0)
})

test('#17585 Round 7 & Round 9 P2-5: searching "Agent sessions" and keyword "capture" (without sessionsCount) matches via searchKeywords', () => {
  const rows = buildCompactIntegrationRows({
    githubConnected: true,
    issuesOn: true,
    docsOn: false,
    sessionsOn: true,
  })
  const onConfigure = vi.fn()
  render(
    <CompactIntegrationsDirectory
      rows={rows}
      onConnectClick={() => {}}
      onConfigureRow={onConfigure}
      onOpenSources={() => {}}
    />,
  )
  fireEvent.change(screen.getByLabelText('Filter connected integrations'), {
    target: { value: 'Agent sessions' },
  })
  expect(screen.getByText('Agent session recording')).toBeTruthy()
  expect(screen.queryByText('No integrations match this filter.')).toBeNull()
  expect(screen.queryByText('GitHub')).toBeNull()

  const configureBtn = screen.getByRole('button', { name: 'Configure' })
  fireEvent.click(configureBtn)
  expect(onConfigure).toHaveBeenCalledWith(
    expect.objectContaining({ id: 'agent_sessions' }),
    configureBtn,
  )

  // Without sessionsCount, "capture" appears ONLY in agent_sessions.searchKeywords
  fireEvent.change(screen.getByLabelText('Filter connected integrations'), {
    target: { value: 'capture' },
  })
  expect(screen.getByText('Agent session recording')).toBeTruthy()
})

function makeFullAppFetch({
  delayOnboarding = false,
  role = 'owner',
  tier = 'team',
  members = null,
  pointCount = null,
  onboardingState = null,
  onboardingComplete = true,
  graphsError = false,
  exportReauth = false,
  identityHandler = null,
  hostedConnectorsHandler = null,
  permissionsConfig = null,
  permConfigHandler = null,
  meAgentsHandler = null,
  onPublicEndpointPost = null,
} = {}) {
  let resolveOnboarding = null
  const onboardingGate = delayOnboarding
    ? new Promise((r) => { resolveOnboarding = r })
    : Promise.resolve()

  const jsonRes = (data, status = 200) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (String(k).toLowerCase() === 'content-type' ? 'application/json' : null) },
    json: async () => data,
    text: async () => JSON.stringify(data),
  })

  const fetchMock = vi.fn(async (rawUrl, init = {}) => {
    const url = String(rawUrl)
    if (url.includes('/api/session')) {
      return jsonRes({
        user: { id: 'u-1', email: 'owner@acme.co', displayName: 'Owner' },
        expiresAt: '2099-01-01T00:00:00Z',
      })
    }
    if (url.includes('/export') && exportReauth) {
      return jsonRes({ detail: { error_code: 'REAUTH_REQUIRED', message: 'Recent sign-in required.' } }, 403)
    }
    if (url.includes('/v1/me/agents') && typeof meAgentsHandler === 'function') {
      const out = await meAgentsHandler(url, init)
      if (out) return jsonRes(out.data, out.status ?? 200)
    }
    if (url.includes('/v1/permissions/') && typeof permConfigHandler === 'function') {
      const out = await permConfigHandler(url, init)
      if (out) return jsonRes(out.data, out.status ?? 200)
    }
    if (url.includes('/v1/permissions/public-endpoints') && init?.method === 'POST') {
      const payload = JSON.parse(init.body || '{}')
      onPublicEndpointPost?.(payload)
      return jsonRes({
        public_slug: payload.public_slug || 'pub',
        key_id: 'pk_pub_1',
        api_key: 'pub-demo-key',
      })
    }
    if (url.includes('/v1/permissions/config') && permissionsConfig) {
      const cfg = typeof permissionsConfig === 'function' ? permissionsConfig(url) : permissionsConfig
      return jsonRes(cfg)
    }
    if (url.includes('/v1/permissions/agents')) {
      return jsonRes({ agents: [] })
    }
    if (url.includes('/v1/permissions/groups')) {
      return jsonRes({ groups: [] })
    }
    if (url.includes('/v1/permissions/space-grants')) {
      return jsonRes({ grants: [] })
    }
    if (url.includes('/v1/user/identity') || url.includes('/identities')) {
      if (typeof identityHandler === 'function') {
        const out = await identityHandler(url, init)
        return jsonRes(out.data, out.status ?? 200)
      }
      return jsonRes({ email: 'owner@acme.co', methods: [{ provider: 'email' }] })
    }
    if (url.includes('/v1/connectors/') && typeof hostedConnectorsHandler === 'function') {
      const out = await hostedConnectorsHandler(url, init)
      if (out) return jsonRes(out.data, out.status ?? 200)
    }
    if (url.includes('/v1/team/keys')) {
      return jsonRes([])
    }
    if (url.includes('/v1/team/alerts')) {
      return jsonRes({ alerts: [] })
    }
    if (url.includes('/v1/team')) {
      return jsonRes({
        id: 'org-r8',
        org_id: 'org-r8',
        org_name: 'Acme',
        name: 'Acme',
        tier,
        role,
        ...(pointCount != null ? { point_count: pointCount, graph_ready: true } : {}),
        points_count: pointCount != null ? pointCount : 10,
        max_points: 1000,
        onboarding_completed: onboardingComplete,
      })
    }
    if (url.includes('/v1/organizations')) {
      if (url.includes('/members')) {
        return jsonRes(members || [
          { user_id: '11111111-1111-1111-1111-111111111111', email: 'owner@acme.co', role, status: 'active' },
        ])
      }
      if (url.includes('/usage')) return jsonRes({ points: 10, limit: 1000 })
      return jsonRes([
        {
          id: 'org-r8',
          org_id: 'org-r8',
          org_name: 'Acme',
          name: 'Acme',
          tier,
          role,
          ...(pointCount != null ? { point_count: pointCount, graph_ready: true } : {}),
          points_count: pointCount != null ? pointCount : 10,
          onboarding_completed: onboardingComplete,
        },
      ])
    }
    if (url.includes('/v1/graphs')) {
      if (graphsError) {
        return jsonRes({ detail: 'Control plane temporarily unavailable' }, 503)
      }
      return jsonRes([
        { graph_id: 'default', name: 'Default', kind: 'default', is_default: true, status: 'active' },
        { graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom', is_default: false, status: 'active' },
      ])
    }
    if (url.includes('/v1/onboarding/state')) {
      await onboardingGate
      return jsonRes({
        onboarding: onboardingState || {
          github_connected: false,
          issues_enabled: false,
          session_recording: true,
          capture_extract: true,
          auto_inject: true,
        },
        onboarding_complete: onboardingComplete,
      })
    }
    if (url.includes('/v1/sessions')) {
      return jsonRes({ sessions: [] })
    }
    if (url.includes('/sense-making/goals')) {
      return jsonRes({ goals: [], capabilities: { can_write: true } })
    }
    if (url.includes('/sense-making/decisions')) {
      return jsonRes({ decisions: [], logged_notes_count: 0, capabilities: { can_write: true } })
    }
    if (url.includes('/sense-making/indicators/feeds')) {
      return jsonRes({ connected: [], catalog: [] })
    }
    if (url.includes('/v1/connectors')) {
      return jsonRes({ connectors: [], items: [] })
    }
    if (url.includes('/v1/keys') || url.includes('/v1/agents') || url.includes('/v1/alerts') || url.includes('/v1/demand')) {
      return jsonRes({ keys: [], agents: [], alerts: [], items: [] })
    }
    return jsonRes({})
  })

  return { fetchMock, resolveOnboarding: () => resolveOnboarding?.() }
}

test('#17585 Round 8 P1 & Round 9 P2-6: reopening #/map/sources?graph=g_bbbbbbbbbbbbbbbb preserves the Target graph upload dropdown', async () => {
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/map/sources?graph=g_bbbbbbbbbbbbbbbb')

  render(<App />)

  await waitFor(() => {
    expect(document.getElementById('knowledge-sources-heading')).toBeTruthy()
  })
  await waitFor(() => {
    const uploadTarget = screen.getByLabelText('Target graph')
    expect(uploadTarget.value).toBe('g_bbbbbbbbbbbbbbbb')
  })
  expect(window.location.hash).toContain('graph=g_bbbbbbbbbbbbbbbb')
})

test('#17585 Round 8 P2-1 & Round 9 P2-1: captured-session anchors focus heading after interactive Goals & Work navigation', async () => {
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/map/sources')

  render(<App />)

  await waitFor(() => {
    expect(document.getElementById('knowledge-sources-heading')).toBeTruthy()
  })

  for (const anchorHash of ['#knowledge-captured-sessions-heading', '#settings-capture-heading']) {
    // Interactive click on Goals & Work uses pushState — must NOT swallow the next hashchange!
    fireEvent.click(screen.getByRole('button', { name: /Goals & Work/i }))
    await waitFor(() => {
      expect(document.getElementById('knowledge-captured-sessions-heading')).toBeNull()
    })

    window.history.replaceState({}, '', `/${anchorHash}`)
    window.dispatchEvent(new HashChangeEvent('hashchange'))
    await waitFor(() => {
      const heading = document.getElementById('knowledge-captured-sessions-heading')
      expect(heading, anchorHash).toBeTruthy()
      expect(document.activeElement, anchorHash).toBe(heading)
    })
  }
})

test('#17585 Round 9 P1: ConnectedAgentsPanel persists Space permission removal via PATCH and keeps omitted Space unchecked', async () => {
  let storedAgent = {
    agent_id: 'ag_space_rm',
    org_id: 'org-1',
    label: 'Research Bot',
    harness: 'claude_code',
    status: 'active',
    capabilities: ['read'],
    graph_scope: {
      mode: 'selected',
      graphs: { g_1: ['read'] },
      spaces: {
        g_1: {
          s_alpha: { actions: ['read'], allow_raw_sources: false },
          s_beta: { actions: ['read'], allow_raw_sources: false },
        },
      },
    },
  }
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && (!opts.method || opts.method === 'GET')) {
      return { agents: [storedAgent] }
    }
    if (path === '/v1/me/agents/ag_space_rm' && opts.method === 'PATCH') {
      const body = JSON.parse(opts.body)
      storedAgent = {
        ...storedAgent,
        capabilities: body.capabilities,
        graph_scope: body.graph_scope,
      }
      return { agent: storedAgent }
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      teams={[{ id: 'org-1', org_id: 'org-1', name: 'Acme', tier: 'team', role: 'owner' }]}
      graphsByOrg={{ 'org-1': [{ graph_id: 'g_1', name: 'Main' }] }}
      spacesByOrg={{
        'org-1': {
          g_1: [
            { scope_id: 's_alpha', name: 'Alpha', preset: 'team_scoped' },
            { scope_id: 's_beta', name: 'Beta', preset: 'team_scoped' },
          ],
        },
      }}
      advancedByOrg={{ 'org-1': true }}
    />,
  )

  const editBtn = await screen.findByRole('button', { name: /Edit permissions/i })
  fireEvent.click(editBtn)

  // Expand Spaces under Main
  const expandBtn = await screen.findByRole('button', { name: /Expand spaces for Main/i })
  fireEvent.click(expandBtn)

  const alphaRead = await screen.findByLabelText('Main / Alpha — Read')
  const betaRead = await screen.findByLabelText('Main / Beta — Read')
  expect(alphaRead.checked).toBe(true)
  expect(betaRead.checked).toBe(true)

  // Clear Read on Beta and save -> MUST issue PATCH removing s_beta!
  fireEvent.click(betaRead)
  expect(betaRead.checked).toBe(false)

  fireEvent.click(screen.getByRole('button', { name: /Save permissions/i }))
  await waitFor(() => {
    const patches = api.mock.calls.filter(([, o]) => o?.method === 'PATCH')
    expect(patches).toHaveLength(1)
    const sent = JSON.parse(patches[0][1].body)
    expect(Object.keys(sent.graph_scope.spaces.g_1)).toEqual(['s_alpha'])
  })

  // Reopen editor -> Beta MUST stay unchecked (never resurrected from graph-level read!)
  fireEvent.click(await screen.findByRole('button', { name: /Edit permissions/i }))
  fireEvent.click(await screen.findByRole('button', { name: /Expand spaces for Main/i }))
  expect((await screen.findByLabelText('Main / Alpha — Read')).checked).toBe(true)
  expect((await screen.findByLabelText('Main / Beta — Read')).checked).toBe(false)
})

test('#17585 Round 9 P2-2: PeopleGroupsMatrixPanel does not report fake save success when zero Spaces exist', async () => {
  const permRequest = vi.fn(async (path) => {
    if (path.startsWith('/v1/permissions/groups')) return { groups: [] }
    if (path.startsWith('/v1/permissions/space-grants')) return { grants: [] }
    return {}
  })

  render(
    <PeopleGroupsMatrixPanel
      permRequest={permRequest}
      orgId="org_1"
      graphs={[{ graph_id: 'g_1', name: 'Main', kind: 'default' }]}
      members={[{ user_id: '11111111-1111-1111-1111-111111111111', email: 'alice@acme.co', status: 'active' }]}
      spaces={[]}
    />,
  )

  await screen.findByText(/No Spaces configured yet/i)
  expect(screen.queryByRole('button', { name: /Save Space permissions/i })).toBeNull()
  expect(screen.queryByText(/Saved Space permissions/i)).toBeNull()
})

test('#17585 Round 9 P2-3: Team member (non-admin) is not offered broken Activity audit link or empty Activity sub-tab', async () => {
  const { fetchMock } = makeFullAppFetch({ role: 'member' })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/settings/security')

  render(<App />)

  await screen.findByText('Step-up Export Protection')
  expect(screen.queryByRole('button', { name: /Open Audit Log & Effective Access/i })).toBeNull()

  // Direct navigation to #/access/activity falls back instead of rendering an empty Activity tab
  window.history.replaceState({}, '', '/#/access/activity')
  window.dispatchEvent(new HashChangeEvent('hashchange'))
  await waitFor(() => {
    expect(screen.queryByRole('tab', { name: 'Activity' })).toBeNull()
    expect(screen.queryByRole('tab', { name: 'Graphs & Spaces' })).toBeTruthy()
  })
})

test('#17585 Round 9 P2-4: opening #settings-github-heading in a fresh dashboard opens GitHub card and focuses heading', async () => {
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#settings-github-heading')

  render(<App />)

  await waitFor(() => {
    const heading = document.getElementById('settings-github-heading')
    expect(heading).toBeTruthy()
    expect(document.activeElement).toBe(heading)
  })
})

test('#17585 Round 8 P2-2: Configure on Agent sessions preserves focus & scrollIntoView across delayed onboarding-state load', async () => {
  const { fetchMock, resolveOnboarding } = makeFullAppFetch({ delayOnboarding: true })
  vi.stubGlobal('fetch', fetchMock)
  const scrollSpy = vi.fn()
  const origScroll = HTMLElement.prototype.scrollIntoView
  HTMLElement.prototype.scrollIntoView = scrollSpy
  window.history.replaceState({}, '', '/#/settings')

  try {
    render(<App />)

    const searchInput = await screen.findByLabelText('Filter connected integrations')
    fireEvent.change(searchInput, { target: { value: 'Agent sessions' } })
    const configureBtn = await screen.findByRole('button', { name: 'Configure' })
    fireEvent.click(configureBtn)

    // Still loading onboarding-state: panel is not mounted yet, so no premature scrollIntoView
    expect(document.getElementById('integration-panel-sessions')).toBeNull()
    expect(scrollSpy).not.toHaveBeenCalled()

    // Release delayed onboarding-state response -> panel mounts, scrolls into view, and focuses switch
    resolveOnboarding()
    await waitFor(() => {
      const panel = document.getElementById('integration-panel-sessions')
      expect(panel).toBeTruthy()
      const toggle = panel.querySelector('button[role="switch"]')
      expect(toggle).toBeTruthy()
      expect(document.activeElement).toBe(toggle)
      expect(scrollSpy).toHaveBeenCalled()
    })
  } finally {
    if (origScroll === undefined) delete HTMLElement.prototype.scrollIntoView
    else HTMLElement.prototype.scrollIntoView = origScroll
  }
})

test('#17585 Round 10 P1-1: export 403 REAUTH_REQUIRED suspends ExportDialog so ReauthDialog is never inert, and Cancel reopens ExportDialog', async () => {
  const { fetchMock } = makeFullAppFetch({ exportReauth: true })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)

  const exportBtn = await screen.findByRole('button', { name: 'Export organization' })
  fireEvent.click(exportBtn)
  await waitFor(() => {
    expect(document.getElementById('export-modal-title')).toBeTruthy()
  })

  fireEvent.click(screen.getByRole('button', { name: 'Verify & export' }))

  // ExportDialog must close before ReauthDialog mounts so .dash-header is NOT inert.
  const reauthDialog = await screen.findByRole('dialog', { name: "Confirm it's you" })
  await waitFor(() => {
    expect(document.getElementById('export-modal-title')).toBeNull()
    expect(reauthDialog.closest('[inert]')).toBeNull()
    const header = document.querySelector('.dash-header')
    expect(header?.hasAttribute('inert')).toBe(false)
  })

  // Cancelling ReauthDialog cleanly restores ExportDialog and releases header inertness.
  fireEvent.click(screen.getByRole('button', { name: 'Close' }))
  await waitFor(() => {
    expect(document.getElementById('export-modal-title')).toBeTruthy()
    expect(screen.queryByRole('dialog', { name: "Confirm it's you" })).toBeNull()
  })
})

test('#17585 Round 10 P1-2: ConnectedAgentsPanel removing the final Space emits explicit empty spaces={} in PATCH payload', async () => {
  let storedAgent = {
    agent_id: 'ag_last_space',
    org_id: 'org-1',
    label: 'Single Space Bot',
    harness: 'claude_code',
    status: 'active',
    capabilities: ['read'],
    graph_scope: {
      mode: 'selected',
      graphs: { g_1: ['read'] },
      spaces: {
        g_1: {
          s_alpha: { actions: ['read'], allow_raw_sources: false },
        },
      },
    },
  }
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && (!opts.method || opts.method === 'GET')) {
      return { agents: [storedAgent] }
    }
    if (path === '/v1/me/agents/ag_last_space' && opts.method === 'PATCH') {
      const body = JSON.parse(opts.body)
      storedAgent = {
        ...storedAgent,
        capabilities: body.capabilities,
        graph_scope: { mode: 'selected', graphs: body.graph_scope.graphs },
      }
      return { agent: storedAgent }
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      teams={[{ id: 'org-1', org_id: 'org-1', name: 'Acme', tier: 'team', role: 'owner' }]}
      graphsByOrg={{ 'org-1': [{ graph_id: 'g_1', name: 'Main' }] }}
      spacesByOrg={{
        'org-1': {
          g_1: [{ scope_id: 's_alpha', name: 'Alpha', preset: 'team_scoped' }],
        },
      }}
      advancedByOrg={{ 'org-1': true }}
    />,
  )

  fireEvent.click(await screen.findByRole('button', { name: /Edit permissions/i }))
  fireEvent.click(await screen.findByRole('button', { name: /Expand spaces for Main/i }))
  const alphaRead = await screen.findByLabelText('Main / Alpha — Read')
  expect(alphaRead.checked).toBe(true)

  // Uncheck the final remaining Space and save
  fireEvent.click(alphaRead)
  expect(alphaRead.checked).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: /Save permissions/i }))

  await waitFor(() => {
    const patches = api.mock.calls.filter(([, o]) => o?.method === 'PATCH')
    expect(patches).toHaveLength(1)
    expect(JSON.parse(patches[0][1].body)).toEqual({
      capabilities: [],
      graph_scope: { mode: 'selected', graphs: {}, spaces: {} },
    })
  })
})

test('#17585 Round 10 P1-3: Public endpoint creation honors selected graph across Graphs & Spaces -> Agents & Keys and exposes explicit graph selector', async () => {
  const postedPayloads = []
  const { fetchMock } = makeFullAppFetch({
    permissionsConfig: {
      org_id: 'org-r8',
      entitled: true,
      enabled: true,
      mode: 'enforce',
      default_space_id: 'pub_docs',
      spaces: [
        {
          scope_id: 'pub_docs',
          name: 'Public Docs',
          preset: 'public_api_safe',
          is_public_queryable: true,
          item_count: 4,
        },
      ],
      public_endpoints: [],
    },
    onPublicEndpointPost: (body) => postedPayloads.push(body),
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)

  // Select Research graph under Graphs & Spaces
  const graphFilter = await screen.findByLabelText('Spaces graph filter')
  fireEvent.change(graphFilter, { target: { value: 'g_bbbbbbbbbbbbbbbb' } })

  // Switch to Agents & Keys sub-tab -> Public endpoint graph selector MUST default to Research!
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  const pubGraphSelect = await screen.findByLabelText('Public endpoint graph')
  expect(pubGraphSelect.value).toBe('g_bbbbbbbbbbbbbbbb')

  fireEvent.click(screen.getByLabelText(/Public Docs/))
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'research-docs' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Research Docs' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))

  await waitFor(() => {
    expect(postedPayloads).toHaveLength(1)
    expect(postedPayloads[0]).toEqual(expect.objectContaining({
      public_slug: 'research-docs',
      graph_id: 'g_bbbbbbbbbbbbbbbb',
      allowed_scope_ids: ['pub_docs'],
    }))
  })
})

test('#17585 Round 10 P2-1: PeopleGroupsMatrixPanel blocks false save success when graphs fail to load (unit + full-App 503)', async () => {
  const permRequest = vi.fn(async (path) => {
    if (path.startsWith('/v1/permissions/groups')) return { groups: [] }
    if (path.startsWith('/v1/permissions/space-grants')) return { grants: [] }
    return {}
  })
  render(
    <PeopleGroupsMatrixPanel
      permRequest={permRequest}
      orgId="org_1"
      graphs={[{ graph_id: 'g_1', name: 'Main', kind: 'default' }]}
      graphsStatus="error"
      members={[{ user_id: '11111111-1111-1111-1111-111111111111', email: 'alice@acme.co', status: 'active' }]}
      spaces={[{ scope_id: 'core', name: 'Core' }]}
    />,
  )
  await screen.findByText(/Couldn't load graphs/i)
  expect(screen.queryByRole('button', { name: /Save Space permissions/i })).toBeNull()
  expect(screen.queryByText(/Saved Space permissions/i)).toBeNull()
  cleanup()

  // Full-App integration: HTTP 503 on /v1/graphs blocks Space permission saving under #/access/people
  const { fetchMock } = makeFullAppFetch({
    graphsError: true,
    permissionsConfig: {
      org_id: 'org-r8',
      entitled: true,
      enabled: true,
      mode: 'enforce',
      default_space_id: 'core',
      spaces: [{ scope_id: 'core', name: 'Core', preset: 'team_scoped', item_count: 2 }],
      public_endpoints: [],
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/people')
  render(<App />)

  await screen.findByText(/Couldn't load graphs/i)
  expect(screen.queryByRole('button', { name: /Save Space permissions/i })).toBeNull()
  expect(screen.queryByText(/Saved Space permissions/i)).toBeNull()
})

test('#17585 Round 11 P2-1: PeopleGroupsMatrixPanel blocks saving when /space-grants fails with 503', async () => {
  const permRequest = vi.fn(async (path) => {
    if (path.startsWith('/v1/permissions/groups')) return { groups: [] }
    if (path.startsWith('/v1/permissions/space-grants')) {
      const err = new Error('Control plane unavailable')
      err.status = 503
      throw err
    }
    return {}
  })

  render(
    <PeopleGroupsMatrixPanel
      permRequest={permRequest}
      orgId="org_1"
      graphs={[{ graph_id: 'g_1', name: 'Main', kind: 'default' }]}
      graphsStatus="ok"
      members={[{ user_id: '11111111-1111-1111-1111-111111111111', email: 'alice@acme.co', status: 'active' }]}
      spaces={[{ scope_id: 'core', name: 'Core' }]}
    />,
  )

  await screen.findByText(/Couldn't load existing Space grants/i)
  expect(screen.queryByRole('button', { name: /Save Space permissions/i })).toBeNull()
  expect(screen.queryByText(/Saved Space permissions/i)).toBeNull()
})

test('#17585 Round 11 P2-2: OrgAgentsDirectoryPanel blocks public endpoint creation when graphs fail to load', async () => {
  const postedPayloads = []
  const { fetchMock } = makeFullAppFetch({
    graphsError: true,
    permissionsConfig: {
      org_id: 'org-r8',
      entitled: true,
      enabled: true,
      mode: 'enforce',
      default_space_id: 'pub_docs',
      spaces: [
        {
          scope_id: 'pub_docs',
          name: 'Public Docs',
          preset: 'public_api_safe',
          is_public_queryable: true,
          item_count: 4,
        },
      ],
      public_endpoints: [],
    },
    onPublicEndpointPost: (body) => postedPayloads.push(body),
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)

  await screen.findByText(/Couldn't load graphs — retry loading graphs before creating a public endpoint/i)
  expect(screen.queryByRole('button', { name: 'Create endpoint' })).toBeNull()
  expect(postedPayloads).toHaveLength(0)
})

test('#17585 Round 11 P2-3 & P2-4: AccessActivityPanel clears stale preview on selector change and surfaces 404 activity unavailability', async () => {
  const permRequest = vi.fn(async (path) => {
    if (path.startsWith('/v1/permissions/quarantine') || path.startsWith('/v1/permissions/audit')) {
      const err = new Error('Not found')
      err.status = 404
      throw err
    }
    if (path.startsWith('/v1/permissions/agents')) return { agents: [] }
    if (path.startsWith('/v1/permissions/effective')) {
      return {
        can_read: true,
        can_write: false,
        can_delete: false,
        can_share_internal: false,
        can_share_external: false,
        allow_raw_sources: false,
        reason: 'space_grant',
        allowed_scope_ids: ['core'],
      }
    }
    return {}
  })

  render(
    <AccessActivityPanel
      permRequest={permRequest}
      orgId="org_1"
      graphs={[
        { graph_id: 'g_1', kind: 'default', name: 'Default' },
        { graph_id: 'g_2', kind: 'custom', name: 'Research' },
      ]}
      members={[{ user_id: '11111111-1111-1111-1111-111111111111', email: 'alice@acme.co' }]}
      mutateConfig={vi.fn()}
    />,
  )

  // P2-4: 404 must NEVER render misleading empty-list copy
  await screen.findByText('Pending quarantine queue is unavailable.')
  expect(screen.getByText('Audit log is unavailable.')).toBeTruthy()
  expect(screen.queryByText('No pending quarantined writes.')).toBeNull()
  expect(screen.queryByText('No matching audit events.')).toBeNull()

  // P2-3: Preview for Default, then switch to Research -> stale Read: Allowed must disappear
  fireEvent.click(screen.getByRole('button', { name: 'Preview access' }))
  await screen.findByText('Read: Allowed')
  fireEvent.change(screen.getByLabelText('Preview graph'), { target: { value: 'g_2' } })
  await waitFor(() => {
    expect(screen.queryByText('Read: Allowed')).toBeNull()
  })
})

test('#17585 Round 11 P2-5: ReauthDialog focuses password input after inert cleanup', async () => {
  // P2-5: Enforce real-browser inert focus blocking on HTMLElement.prototype.focus
  const origFocus = HTMLElement.prototype.focus
  HTMLElement.prototype.focus = function inertAwareFocus(...args) {
    if (this.closest && this.closest('[inert]')) return
    return origFocus.apply(this, args)
  }
  try {
    const { fetchMock } = makeFullAppFetch({ exportReauth: true })
    vi.stubGlobal('fetch', fetchMock)
    window.history.replaceState({}, '', '/#/access/graphs')

    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: 'Export organization' }))
    await waitFor(() => { expect(document.getElementById('export-modal-title')).toBeTruthy() })
    fireEvent.click(screen.getByRole('button', { name: 'Verify & export' }))

    const pwInput = await screen.findByLabelText('Password')
    await waitFor(() => {
      expect(document.activeElement).toBe(pwInput)
    })
  } finally {
    HTMLElement.prototype.focus = origFocus
  }
}, 15_000)

test('#17585 Round 11 P2-6: ReauthDialog offers Retry when /v1/user/identity fails with 503', async () => {
  // P2-6: /v1/user/identity 503 -> ReauthDialog never instructs "password above" without a password field,
  // offers Retry loading sign-in methods, and recovers cleanly on retry.
  let failIdentity = true
  const { fetchMock: fetchFailId } = makeFullAppFetch({
    exportReauth: true,
    identityHandler: async () => (
      failIdentity
        ? { status: 503, data: { detail: 'Identity service temporarily unavailable' } }
        : { status: 200, data: { email: 'owner@acme.co', methods: [{ provider: 'email' }] } }
    ),
  })
  vi.stubGlobal('fetch', fetchFailId)
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  fireEvent.click(await screen.findByRole('button', { name: 'Export organization' }))
  await waitFor(() => { expect(document.getElementById('export-modal-title')).toBeTruthy() })
  fireEvent.click(screen.getByRole('button', { name: 'Verify & export' }))

  const retryBtn = await screen.findByRole('button', { name: 'Retry loading sign-in methods' })
  expect(screen.queryByText(/Sign in again with your password above/i)).toBeNull()

  failIdentity = false
  fireEvent.click(retryBtn)
  expect(await screen.findByLabelText('Password')).toBeTruthy()
}, 15_000)

test('#17585 Round 11 P2-7: disconnecting a hosted connector updates both the connector tile and compact directory', async () => {
  let alphaConnected = true
  const makeConnector = () => ({
    source_type: 'alpha_feed',
    name: 'Alpha Feed',
    description: 'Connect weekly aggregate metrics.',
    connected: alphaConnected,
    configured: alphaConnected,
    sync_status: alphaConnected ? 'ok' : null,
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
        fields: [],
      },
    ],
    setup: {
      discover_url: '/v1/connectors/alpha_feed/projects',
      preview_url: '/v1/connectors/alpha_feed/preview',
      confirm_url: '/v1/connectors/alpha_feed/confirm',
      sync_url: '/v1/connectors/alpha_feed/sync',
      disconnect_url: '/v1/connectors/alpha_feed/disconnect',
      fields: [],
    },
  })

  const { fetchMock } = makeFullAppFetch({
    hostedConnectorsHandler: async (url, init) => {
      if (url.includes('/v1/connectors/hosted/catalog')) {
        return { status: 200, data: { connectors: [makeConnector()] } }
      }
      if (url.includes('/v1/connectors/alpha_feed/projects')) {
        return { status: 200, data: { projects: [] } }
      }
      if (url.includes('/v1/connectors/alpha_feed/disconnect') && init?.method === 'DELETE') {
        alphaConnected = false
        return { status: 200, data: { disconnected: true } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/settings')

  render(<App />)

  // Initially Alpha Feed appears in the compact connected directory ("Connected & syncing")
  const compactDir = await screen.findByLabelText('Connected integrations')
  await waitFor(() => {
    expect(compactDir.textContent).toContain('Alpha Feed')
    expect(compactDir.textContent).toContain('Connected & syncing')
  })

  // Open Alpha Feed configuration modal and disconnect it
  const configureBtns = screen.getAllByRole('button', { name: 'Configure' })
  fireEvent.click(configureBtns[configureBtns.length - 1])
  const disconnectBtn = await screen.findByRole('button', { name: /^Disconnect$/i })
  fireEvent.click(disconnectBtn)

  // Both compact directory and refreshed connector tile must converge immediately
  await waitFor(() => {
    expect(compactDir.textContent).not.toContain('Alpha Feed')
    expect(screen.getByRole('button', { name: /Set up/i })).toBeTruthy()
  })
}, 15_000)

test('#17585 Round 12 P2-1 & P2-2: AccessActivityPanel resets previewBusy on selector change during in-flight request and prunes removed agent on refresh', async () => {
  let resolveFirstPreview
  let includeAgent = true
  const effectiveUrls = []
  const permRequest = vi.fn(async (path) => {
    if (path.includes('/quarantine')) return { items: [] }
    if (path.includes('/audit')) return { events: [] }
    if (path.includes('/agents')) {
      return { agents: includeAgent ? [{ agent_id: 'agt_1', name: 'Support Bot' }] : [] }
    }
    if (path.includes('/effective')) {
      effectiveUrls.push(path)
      if (effectiveUrls.length === 1) {
        return new Promise((resolve) => { resolveFirstPreview = resolve })
      }
      return {
        can_read: true,
        can_write: false,
        can_delete: false,
        can_share_internal: false,
        can_share_external: false,
        allow_raw_sources: false,
        ceiling_applied: path.includes('agent_id=agt_1'),
      }
    }
    return {}
  })

  render(
    <AccessActivityPanel
      permRequest={permRequest}
      orgId="org-1"
      graphs={[
        { graph_id: 'g_1', name: 'Default' },
        { graph_id: 'g_2', name: 'Research' },
      ]}
      members={[{ user_id: 'u_1', email: 'alice@acme.co', status: 'active' }]}
      mutateConfig={vi.fn(async () => ({}))}
    />,
  )

  // Wait for agent option to appear and select it
  const agentSelect = await screen.findByLabelText('Preview agent')
  await waitFor(() => { expect(agentSelect.textContent).toContain('Support Bot') })
  fireEvent.change(agentSelect, { target: { value: 'agt_1' } })

  // P2-1: Start an in-flight preview, then change Preview graph before it settles.
  // previewBusy MUST reset so clicking Preview access sends a second request immediately.
  fireEvent.click(screen.getByRole('button', { name: 'Preview access' }))
  await waitFor(() => { expect(effectiveUrls.length).toBe(1) })
  fireEvent.change(screen.getByLabelText('Preview graph'), { target: { value: 'g_2' } })
  const previewBtn = await screen.findByRole('button', { name: 'Preview access' })
  expect(previewBtn.disabled).toBe(false)
  fireEvent.click(previewBtn)
  await screen.findByText('Read: Allowed')
  expect(effectiveUrls.length).toBe(2)
  expect(effectiveUrls[1]).toContain('graph_id=g_2')
  expect(effectiveUrls[1]).toContain('agent_id=agt_1')
  // Settling the discarded first request must not clobber state
  resolveFirstPreview({ can_read: false, allow_raw_sources: false })

  // P2-2: Remove agt_1 on the next audit-filter refresh -> stale preview result clears
  // and subsequent preview omits the removed agent_id.
  includeAgent = false
  fireEvent.change(screen.getByLabelText('Filter audit events'), { target: { value: 'policy_denied' } })
  await waitFor(() => {
    expect(screen.queryByText('Read: Allowed')).toBeNull()
    expect(agentSelect.value).toBe('')
  })
  fireEvent.click(screen.getByRole('button', { name: 'Preview access' }))
  await screen.findByText('Read: Allowed')
  expect(effectiveUrls.length).toBe(3)
  expect(effectiveUrls[2]).not.toContain('agent_id=')
})

test('#17585 Round 12 P2-3: SpacesAccessPanel requires organization-wide Enforce confirmation when graphs fail to load', async () => {
  const mutate = vi.fn(async () => ({}))
  render(
    <SpacesAccessPanel
      config={{ entitled: true, enabled: true, mode: 'shadow', default_space_id: 'eng', spaces: [{ scope_id: 'eng', name: 'Engineering', preset: 'team_scoped' }] }}
      loading={false}
      error=""
      graphs={[]}
      graphsStatus="error"
      selectedGraphId="default"
      onSelectGraph={vi.fn()}
      mutate={mutate}
      onReload={vi.fn()}
    />,
  )

  fireEvent.change(screen.getByLabelText('Rollout mode'), { target: { value: 'enforce' } })
  const confirmCheckbox = await screen.findByLabelText(/Confirm organization-wide enforcement across all graphs/i)
  const saveBtn = screen.getByRole('button', { name: 'Save rules' })
  expect(saveBtn.disabled).toBe(true)
  fireEvent.click(saveBtn)
  expect(mutate).not.toHaveBeenCalled()

  fireEvent.click(confirmCheckbox)
  expect(saveBtn.disabled).toBe(false)
  fireEvent.click(saveBtn)
  await waitFor(() => {
    expect(mutate).toHaveBeenCalledWith('config', expect.objectContaining({ enabled: true, mode: 'enforce' }), 'PUT')
  })
})

test('#17585 Round 12 P2-4 & P2-5: OrgAgentsDirectoryPanel surfaces revoke errors and clears revoked one-time key so Create re-enables', async () => {
  function Harness({ failRevoke = false }) {
    const [endpoints, setEndpoints] = React.useState([])
    const [issued, setIssued] = React.useState(null)
    const mutateConfig = React.useCallback(async (path, body, method) => {
      if (path === 'public-endpoints' && method === 'POST') {
        const created = {
          key_id: 'pub_key_1',
          public_slug: body.public_slug,
          label: body.label,
          graph_id: body.graph_id,
          allowed_scope_ids: body.allowed_scope_ids,
          query_url: `https://api.example.test/public/${body.public_slug}`,
          api_key: 'pub-demo-key-2',
        }
        setEndpoints([created])
        return created
      }
      if (path.startsWith('public-endpoints/') && method === 'DELETE') {
        if (failRevoke) throw new Error('Revocation failed: backend 503')
        setEndpoints([])
        return { revoked: true }
      }
      return {}
    }, [failRevoke])

    return (
      <OrgAgentsDirectoryPanel
        permRequest={async () => ({ agents: [] })}
        orgId="org-1"
        graphs={[{ graph_id: 'g_1', name: 'Default' }]}
        graphsStatus="ok"
        selectedGraphId="g_1"
        spaces={[{ scope_id: 'docs', name: 'Public Docs', preset: 'team_scoped', is_public_queryable: true }]}
        endpoints={endpoints}
        issued={issued}
        setIssued={setIssued}
        mutateConfig={mutateConfig}
      />
    )
  }

  // P2-4: Failed DELETE shows a visible alert error and keeps the endpoint listed
  const { rerender } = render(<Harness failRevoke />)
  fireEvent.click(await screen.findByLabelText('Public Docs'))
  fireEvent.change(screen.getByLabelText('Public slug'), { target: { value: 'docs-api' } })
  fireEvent.change(screen.getByLabelText('Label'), { target: { value: 'Public Docs API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))
  await screen.findByText(/One-time Public API key/i)
  expect(screen.getByRole('button', { name: 'Create endpoint' }).disabled).toBe(true)

  fireEvent.click(screen.getByRole('button', { name: 'Revoke' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm revoke' }))
  expect(await screen.findByText(/Revocation failed: backend 503/i)).toBeTruthy()
  expect(screen.getByText(/One-time Public API key/i)).toBeTruthy()

  // P2-5: Successful DELETE before dismissing key clears the revoked key and re-enables Create
  rerender(<Harness failRevoke={false} />)
  fireEvent.click(screen.getByRole('button', { name: 'Revoke' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm revoke' }))
  await waitFor(() => {
    expect(screen.queryByText(/One-time Public API key/i)).toBeNull()
    expect(screen.getByText('No active public read endpoints.')).toBeTruthy()
  })
  fireEvent.click(screen.getByLabelText('Public Docs'))
  expect(screen.getByRole('button', { name: 'Create endpoint' }).disabled).toBe(false)
})

test('#17585 Round 13 P1-1 & Round 14 P1: OSS 404 on /v1/permissions/config hides Activity tab, falls back to Graphs, and renders no Not Found errors', async () => {
  let permConfigCalls = 0
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async () => {
      permConfigCalls += 1
      return { status: 404, data: { detail: 'Not Found' } }
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/activity')

  render(<App />)
  // Wait for dashboard initialization AND the 404 /v1/permissions/config response to settle
  await waitFor(() => {
    expect(permConfigCalls).toBeGreaterThan(0)
    expect(screen.queryByText(/Checking your session/i)).toBeNull()
  })
  const graphsTab = await screen.findByRole('tab', { name: 'Graphs' })
  expect(graphsTab.getAttribute('aria-selected')).toBe('true')
  expect(screen.queryByRole('tab', { name: /^Activity/i })).toBeNull()
  expect(screen.queryByRole('tab', { name: 'Graphs & Spaces' })).toBeNull()
  expect(screen.getByRole('tab', { name: 'Collaborators' })).toBeTruthy()
  expect(screen.queryByText(/Access activity \(quarantine queue and audit log\) is unavailable/i)).toBeNull()
  expect(screen.queryByText('Not Found')).toBeNull()

  // Round 15 P2-1: Delete graph dialog must open immediately under the OSS 404 Graphs fallback
  // without requiring an extra click on the already-selected Graphs tab!
  fireEvent.click(await screen.findByRole('button', { name: 'Delete graph Research' }))
  expect(await screen.findByRole('dialog')).toBeTruthy()
}, 15_000)

test('#17585 Round 13 P1-2 & P2-3: ConnectedAgentsPanel requires widening confirmation for secondary-org All graphs and ignores stale Refresh after Pause', async () => {
  const patches = []
  let listCall = 0
  let resolveSecondList
  const secAgent = {
    agent_id: 'agt_sec',
    org_id: 'org_secondary',
    label: 'Secondary Bot',
    harness: 'codex',
    status: 'active',
    capabilities: ['read', 'write'],
    graph_scope: { mode: 'selected', graphs: { g_sec: ['read', 'write'] } },
  }
  const api = vi.fn(async (path, opts) => {
    if (path === '/v1/me/agents' && (!opts?.method || opts.method === 'GET')) {
      listCall += 1
      if (listCall === 1) return { agents: [secAgent] }
      return new Promise((resolve) => { resolveSecondList = resolve })
    }
    if (path === '/v1/me/agents/agt_sec' && opts?.method === 'PATCH') {
      const body = JSON.parse(opts.body)
      patches.push(body)
      if (body.status) return { agent: { ...secAgent, status: body.status } }
      return { agent: { ...secAgent, ...body } }
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      teams={[
        { org_id: 'org_primary', name: 'Primary', role: 'owner', tier: 'team' },
        { org_id: 'org_secondary', name: 'Secondary', role: 'owner', tier: 'team' },
      ]}
      currentOrgId="org_primary"
      currentOrgGraphs={[{ graph_id: 'g_pri', name: 'Primary Graph' }]}
    />,
  )

  // P1-2: Open editor for secondary org agent, switch to All graphs, drop Write, save -> MUST ask confirmation!
  fireEvent.click(await screen.findByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs'))
  const writeBoxes = screen.getAllByRole('checkbox', { name: /Write/i })
  fireEvent.click(writeBoxes[0])
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await screen.findByRole('button', { name: /Confirm/i })
  expect(patches.length).toBe(0)
  fireEvent.click(screen.getByRole('button', { name: /Confirm/i }))
  await waitFor(() => { expect(patches.length).toBe(1) })
  expect(patches[0].graph_scope.mode).toBe('all')

  // P2-3: Click Pause while a stale Refresh is pending; stale Refresh resolving active must NOT overwrite Paused or leave Refresh stuck disabled
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  fireEvent.click(screen.getByRole('button', { name: 'Pause' }))
  await screen.findByText('Paused Secondary Bot.')
  expect(screen.getByRole('button', { name: 'Refresh' }).disabled).toBe(false)
  resolveSecondList({ agents: [{ ...secAgent, status: 'active' }] })
  await waitFor(() => {
    expect(screen.getByRole('button', { name: 'Resume' })).toBeTruthy()
  })
  expect(screen.queryByRole('button', { name: 'Pause' })).toBeNull()
})

test('#17585 Round 14 P2-1 & P2-2: ConnectedAgentsPanel keeps Beta draft open on delayed Alpha save and blocks duplicate concurrent Pause per agent', async () => {
  let resolveAlphaSave
  let resolveAlphaPause
  let resolveBetaPause
  const patchCalls = []
  const alpha = {
    agent_id: 'agt_alpha',
    org_id: 'org_1',
    label: 'Alpha Bot',
    harness: 'claude',
    status: 'active',
    capabilities: ['read', 'write'],
    graph_scope: { mode: 'all', graphs: {} },
  }
  const beta = {
    agent_id: 'agt_beta',
    org_id: 'org_1',
    label: 'Beta Bot',
    harness: 'codex',
    status: 'active',
    capabilities: ['read', 'write'],
    graph_scope: { mode: 'all', graphs: {} },
  }
  const api = vi.fn(async (path, opts) => {
    if (path === '/v1/me/agents' && (!opts?.method || opts.method === 'GET')) {
      return { agents: [alpha, beta] }
    }
    if (opts?.method === 'PATCH') {
      const body = JSON.parse(opts.body)
      patchCalls.push({ path, body })
      if (path === '/v1/me/agents/agt_alpha' && !body.status) {
        return new Promise((resolve) => {
          resolveAlphaSave = () => resolve({ agent: { ...alpha, ...body } })
        })
      }
      if (path === '/v1/me/agents/agt_alpha' && body.status === 'paused') {
        return new Promise((resolve) => {
          resolveAlphaPause = () => resolve({ agent: { ...alpha, status: 'paused' } })
        })
      }
      if (path === '/v1/me/agents/agt_beta' && body.status === 'paused') {
        return new Promise((resolve) => {
          resolveBetaPause = () => resolve({ agent: { ...beta, status: 'paused' } })
        })
      }
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      teams={[{ org_id: 'org_1', name: 'Acme', role: 'owner', tier: 'team' }]}
      currentOrgId="org_1"
      currentOrgGraphs={[{ graph_id: 'g_1', name: 'Primary Graph' }]}
    />,
  )

  await screen.findByText('Alpha Bot')
  const alphaRow = document.querySelector('[data-agent-id="agt_alpha"]')
  const betaRow = document.querySelector('[data-agent-id="agt_beta"]')

  // P2-1: Start saving Alpha (narrowing Write -> immediate PATCH, held pending), open Beta's editor,
  // then resolve Alpha's save -> Beta's editor must remain open!
  fireEvent.click(within(alphaRow).getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(within(alphaRow).getAllByRole('checkbox', { name: /Write/i })[0])
  fireEvent.click(within(alphaRow).getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => { expect(typeof resolveAlphaSave).toBe('function') })

  fireEvent.click(within(betaRow).getByRole('button', { name: 'Edit permissions' }))
  expect(document.querySelector('[data-agent-editor="agt_beta"]')).toBeTruthy()
  resolveAlphaSave()
  await screen.findByText('Updated permissions for Alpha Bot.')
  expect(document.querySelector('[data-agent-editor="agt_beta"]')).toBeTruthy()
  fireEvent.click(within(betaRow).getByRole('button', { name: 'Cancel' }))

  // P2-2: Pause Alpha (pending), pause Beta (pending) -> Alpha's Pause button MUST stay disabled
  // and clicking it again MUST NOT issue a duplicate PATCH for Alpha!
  const pauseStartLen = patchCalls.length
  fireEvent.click(within(alphaRow).getByRole('button', { name: 'Pause' }))
  fireEvent.click(within(betaRow).getByRole('button', { name: 'Pause' }))
  expect(within(alphaRow).getByRole('button', { name: 'Pause' }).disabled).toBe(true)
  expect(within(betaRow).getByRole('button', { name: 'Pause' }).disabled).toBe(true)
  fireEvent.click(within(alphaRow).getByRole('button', { name: 'Pause' }))
  expect(patchCalls.slice(pauseStartLen).map((c) => c.path)).toEqual([
    '/v1/me/agents/agt_alpha',
    '/v1/me/agents/agt_beta',
  ])
  resolveAlphaPause()
  resolveBetaPause()
  await waitFor(() => {
    expect(within(alphaRow).getByRole('button', { name: 'Resume' })).toBeTruthy()
    expect(within(betaRow).getByRole('button', { name: 'Resume' })).toBeTruthy()
  })
})

test('#17585 Round 13 P2-1: AccessActivityPanel preserves manual member UUID input when members list is empty', async () => {
  const effectiveUrls = []
  const permRequest = vi.fn(async (path) => {
    if (path.includes('/quarantine')) return { items: [] }
    if (path.includes('/audit')) return { events: [] }
    if (path.includes('/agents')) return { agents: [] }
    if (path.includes('/effective')) {
      effectiveUrls.push(path)
      return { can_read: true, allow_raw_sources: false }
    }
    return {}
  })

  render(
    <AccessActivityPanel
      permRequest={permRequest}
      orgId="org-1"
      graphs={[{ graph_id: 'g_1', name: 'Default' }]}
      members={[]}
      mutateConfig={vi.fn(async () => ({}))}
    />,
  )

  const uuid = '11111111-1111-4111-8111-111111111111'
  const input = await screen.findByLabelText('Preview member ID')
  fireEvent.change(input, { target: { value: uuid } })
  expect(input.value).toBe(uuid)
  const previewBtn = screen.getByRole('button', { name: 'Preview access' })
  expect(previewBtn.disabled).toBe(false)
  fireEvent.click(previewBtn)
  await screen.findByText('Read: Allowed')
  expect(effectiveUrls[0]).toContain(`user_id=${uuid}`)
})

test('#17585 Round 13 P2-2 & P2-4: OrgAgentsDirectoryPanel preserves newer issued key on delayed revoke and allows concurrent revocation of a second endpoint', async () => {
  let resolveAlphaDelete
  const deletedPaths = []

  function ConcurrentRevokeHarness() {
    const [endpoints, setEndpoints] = React.useState([])
    const [issued, setIssued] = React.useState(null)
    const mutateConfig = React.useCallback(async (path, body, method) => {
      if (path === 'public-endpoints' && method === 'POST') {
        const created = {
          key_id: `key_${body.public_slug}`,
          public_slug: body.public_slug,
          label: body.label,
          graph_id: body.graph_id,
          allowed_scope_ids: body.allowed_scope_ids,
          query_url: `https://api.example.test/public/${body.public_slug}`,
          api_key: `tortoise_pub_${body.public_slug}_secret`,
        }
        setEndpoints((prev) => [...prev, created])
        return created
      }
      if (path.startsWith('public-endpoints/') && method === 'DELETE') {
        deletedPaths.push(path)
        const id = path.split('/')[1]
        if (id === 'key_alpha') {
          await new Promise((resolve) => { resolveAlphaDelete = resolve })
        }
        setEndpoints((prev) => prev.filter((ep) => ep.key_id !== id))
        return { revoked: true }
      }
      return {}
    }, [])

    return (
      <OrgAgentsDirectoryPanel
        permRequest={async () => ({ agents: [] })}
        orgId="org-1"
        graphs={[{ graph_id: 'g_1', name: 'Default' }]}
        graphsStatus="ok"
        selectedGraphId="g_1"
        spaces={[{ scope_id: 'docs', name: 'Public Docs', preset: 'team_scoped', is_public_queryable: true }]}
        endpoints={endpoints}
        issued={issued}
        setIssued={setIssued}
        mutateConfig={mutateConfig}
      />
    )
  }

  render(<ConcurrentRevokeHarness />)
  // Create Alpha, start revoking Alpha (held pending), dismiss Alpha's key, then create Beta
  fireEvent.click(await screen.findByLabelText('Public Docs'))
  fireEvent.change(screen.getByLabelText('Public slug'), { target: { value: 'alpha' } })
  fireEvent.change(screen.getByLabelText('Label'), { target: { value: 'Alpha API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))
  await screen.findByText('tortoise_pub_alpha_secret')

  fireEvent.click(screen.getByRole('button', { name: 'Revoke' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm revoke' }))
  await waitFor(() => { expect(deletedPaths).toEqual(['public-endpoints/key_alpha']) })
  fireEvent.click(screen.getByRole('button', { name: /I’ve saved the key/i }))

  fireEvent.click(screen.getByLabelText('Public Docs'))
  fireEvent.change(screen.getByLabelText('Public slug'), { target: { value: 'beta' } })
  fireEvent.change(screen.getByLabelText('Label'), { target: { value: 'Beta API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))
  await screen.findByText('tortoise_pub_beta_secret')

  // P2-2: Resolving delayed Alpha DELETE MUST NOT clear Beta's unsaved one-time key!
  resolveAlphaDelete()
  await waitFor(() => { expect(screen.queryByText('Alpha API')).toBeNull() })
  expect(screen.getByText('tortoise_pub_beta_secret')).toBeTruthy()

  // P2-4: Now create Gamma too, hold Alpha2? Better: re-verify concurrent second-button revoke on Beta while Gamma is pending
  fireEvent.click(screen.getByRole('button', { name: /I’ve saved the key/i }))
  fireEvent.click(screen.getByLabelText('Public Docs'))
  fireEvent.change(screen.getByLabelText('Public slug'), { target: { value: 'alpha' } })
  fireEvent.change(screen.getByLabelText('Label'), { target: { value: 'Alpha Again' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))
  await screen.findByText('Alpha Again')

  // Click Revoke -> Confirm revoke on Alpha Again (held pending), then Revoke -> Confirm revoke on Beta -> MUST send Beta DELETE too!
  const revokeBtns = screen.getAllByRole('button', { name: 'Revoke' })
  fireEvent.click(revokeBtns[1]) // Alpha Again
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm revoke' }))
  expect(revokeBtns[0].disabled).toBe(false)
  fireEvent.click(revokeBtns[0]) // Beta
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm revoke' }))
  await waitFor(() => {
    expect(deletedPaths).toEqual([
      'public-endpoints/key_alpha',
      'public-endpoints/key_alpha',
      'public-endpoints/key_beta',
    ])
  })
  resolveAlphaDelete()
  await waitFor(() => { expect(screen.getByText('No active public read endpoints.')).toBeTruthy() })
})

test('#17585 Round 15 P1: PeopleGroupsMatrixPanel reloads authoritative grants after partial batch save failure so unchecking deletes the persisted grant', async () => {
  let grants = []
  let nextGrantSeq = 1
  const deletedGrantIds = []
  const permRequest = vi.fn(async (path, opts) => {
    const method = opts?.method || 'GET'
    if (path.startsWith('/v1/permissions/groups')) return { groups: [] }
    if (path.startsWith('/v1/permissions/space-grants') && method === 'GET') {
      return { grants: [...grants] }
    }
    if (path === '/v1/permissions/space-grants' && method === 'POST') {
      const body = JSON.parse(opts.body)
      if (body.graph_id === 'g_beta') throw new Error('Beta write failed (500)')
      const created = {
        grant_id: `sg_${nextGrantSeq++}`,
        status: 'active',
        ...body,
      }
      grants = [...grants, created]
      return created
    }
    if (path.startsWith('/v1/permissions/space-grants/') && method === 'DELETE') {
      const gid = path.split('/v1/permissions/space-grants/')[1].split('?')[0]
      deletedGrantIds.push(gid)
      grants = grants.filter((g) => g.grant_id !== gid)
      return { revoked: true }
    }
    return {}
  })

  render(
    <PeopleGroupsMatrixPanel
      permRequest={permRequest}
      orgId="org-1"
      graphs={[
        { graph_id: 'g_alpha', name: 'Alpha' },
        { graph_id: 'g_beta', name: 'Beta' },
      ]}
      graphsStatus="ok"
      spaces={[{ scope_id: 'core', name: 'Core', preset: 'team_scoped' }]}
      members={[{ user_id: '11111111-1111-4111-8111-111111111111', email: 'alice@acme.co' }]}
    />,
  )

  const readAlpha = await screen.findByRole('checkbox', { name: 'Alpha — Read' })
  const readBeta = screen.getByRole('checkbox', { name: 'Beta — Read' })
  fireEvent.click(readAlpha)
  fireEvent.click(readBeta)
  fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))

  // Beta fails after Alpha succeeded -> error alert surfaces AND authoritative reload reflects Alpha checked, Beta unchecked
  expect(await screen.findByText('Beta write failed (500)')).toBeTruthy()
  await waitFor(() => {
    expect(screen.getByRole('checkbox', { name: 'Alpha — Read' }).checked).toBe(true)
    expect(screen.getByRole('checkbox', { name: 'Beta — Read' }).checked).toBe(false)
  })
  expect(grants).toHaveLength(1)

  // Uncheck Alpha and save -> MUST issue DELETE for Alpha's persisted grant instead of no-oping!
  fireEvent.click(screen.getByRole('checkbox', { name: 'Alpha — Read' }))
  fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))
  await screen.findByText(/Saved Space permissions for/i)
  expect(deletedGrantIds).toEqual(['sg_1'])
  expect(grants).toHaveLength(0)
})

test('#17585 Round 15 P2-2, P2-3 & P2-4: per-row busy guards block duplicate Kill-Switch and conflicting Quarantine decisions, and delayed revoke keeps another agent confirmation open', async () => {
  // P2-2: OrgAgentsDirectoryPanel Kill-Switch per-agent busy tracking
  let resolveDisableA
  let resolveDisableB
  const killCalls = []
  const agentsPermRequest = vi.fn(async (path, opts) => {
    if (path.startsWith('/v1/permissions/agents') && (!opts?.method || opts.method === 'GET')) {
      return {
        agents: [
          { agent_id: 'agt_a', name: 'Agent A', status: 'active' },
          { agent_id: 'agt_b', name: 'Agent B', status: 'active' },
        ],
      }
    }
    if (opts?.method === 'POST') {
      killCalls.push(path)
      if (path.includes('agt_a')) return new Promise((r) => { resolveDisableA = r })
      if (path.includes('agt_b')) return new Promise((r) => { resolveDisableB = r })
    }
    return {}
  })

  const { unmount: unmountAgents } = render(
    <OrgAgentsDirectoryPanel
      permRequest={agentsPermRequest}
      orgId="org-1"
      graphs={[{ graph_id: 'g_1', name: 'Default' }]}
      graphsStatus="ok"
      selectedGraphId="g_1"
      spaces={[]}
      endpoints={[]}
      mutateConfig={vi.fn(async () => ({}))}
    />,
  )
  await screen.findByText('Agent A')
  const rowA = document.querySelector('[data-org-agent="agt_a"]')
  const rowB = document.querySelector('[data-org-agent="agt_b"]')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Disable (Kill-Switch)' }))
  fireEvent.click(within(rowB).getByRole('button', { name: 'Disable (Kill-Switch)' }))
  expect(within(rowA).getByRole('button', { name: 'Disable (Kill-Switch)' }).disabled).toBe(true)
  expect(within(rowB).getByRole('button', { name: 'Disable (Kill-Switch)' }).disabled).toBe(true)
  fireEvent.click(within(rowA).getByRole('button', { name: 'Disable (Kill-Switch)' }))
  expect(killCalls).toEqual([
    '/v1/permissions/agents/agt_a/disable',
    '/v1/permissions/agents/agt_b/disable',
  ])
  resolveDisableA({})
  resolveDisableB({})
  await waitFor(() => {
    expect(within(rowA).getByRole('button', { name: 'Disable (Kill-Switch)' }).disabled).toBe(false)
  })
  unmountAgents()

  // P2-3: AccessActivityPanel Quarantine per-item busy tracking
  let resolveQ1
  let resolveQ2
  const qCalls = []
  const { unmount: unmountActivity } = render(
    <AccessActivityPanel
      permRequest={async (path) => {
        if (path.includes('/quarantine')) {
          return {
            items: [
              { quarantine_id: 'q_1', item_id: 'Item Q1', scope_id: 'core' },
              { quarantine_id: 'q_2', item_id: 'Item Q2', scope_id: 'core' },
            ],
          }
        }
        if (path.includes('/audit')) return { events: [] }
        if (path.includes('/agents')) return { agents: [] }
        return {}
      }}
      orgId="org-1"
      graphs={[{ graph_id: 'g_1', name: 'Default' }]}
      members={[]}
      mutateConfig={async (path, body) => {
        qCalls.push({ path, decision: body.decision })
        if (path.includes('q_1')) return new Promise((r) => { resolveQ1 = r })
        if (path.includes('q_2')) return new Promise((r) => { resolveQ2 = r })
        return {}
      }}
    />,
  )
  await screen.findByText('Item Q1')
  const qRows = document.querySelectorAll('.adv-list-row')
  fireEvent.click(within(qRows[0]).getByRole('button', { name: 'Approve' }))
  fireEvent.click(within(qRows[1]).getByRole('button', { name: 'Approve' }))
  expect(within(qRows[0]).getByRole('button', { name: 'Reject' }).disabled).toBe(true)
  fireEvent.click(within(qRows[0]).getByRole('button', { name: 'Reject' }))
  expect(qCalls).toEqual([
    { path: 'quarantine/q_1/decision', decision: 'approve' },
    { path: 'quarantine/q_2/decision', decision: 'approve' },
  ])
  resolveQ1({})
  resolveQ2({})
  await waitFor(() => {
    expect(screen.queryByText('Item Q1')).toBeNull()
    expect(screen.queryByText('Item Q2')).toBeNull()
  })
  unmountActivity()

  // P2-4: ConnectedAgentsPanel delayed Alpha revoke preserves Beta's open confirmation
  let resolveRevokeA
  render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents' && (!opts?.method || opts.method === 'GET')) {
          return {
            agents: [
              { agent_id: 'ca_a', org_id: 'org_1', label: 'Alpha Agent', status: 'active', capabilities: ['read'], graph_scope: { mode: 'all', graphs: {} } },
              { agent_id: 'ca_b', org_id: 'org_1', label: 'Beta Agent', status: 'active', capabilities: ['read'], graph_scope: { mode: 'all', graphs: {} } },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_a' && opts?.method === 'DELETE') {
          return new Promise((r) => { resolveRevokeA = r })
        }
        return {}
      }}
      teams={[{ org_id: 'org_1', name: 'Acme', role: 'owner', tier: 'team' }]}
      currentOrgId="org_1"
      currentOrgGraphs={[{ graph_id: 'g_1', name: 'Default' }]}
    />,
  )
  await screen.findByText('Alpha Agent')
  const caA = document.querySelector('[data-agent-id="ca_a"]')
  const caB = document.querySelector('[data-agent-id="ca_b"]')
  fireEvent.click(within(caA).getByRole('button', { name: 'Revoke' }))
  fireEvent.click(within(caA).getByRole('button', { name: 'Confirm revoke' }))
  fireEvent.click(within(caB).getByRole('button', { name: 'Revoke' }))
  expect(within(caB).getByRole('button', { name: 'Confirm revoke' })).toBeTruthy()
  resolveRevokeA({})
  await screen.findByText(/Revoked Alpha Agent/i)
  expect(within(caB).getByRole('button', { name: 'Confirm revoke' })).toBeTruthy()
})

test('#17585 Round 16 P1-1: PeopleGroupsMatrixPanel reloads authoritative grants when the very first write fails with a lost response', async () => {
  const grants = []
  const reqLog = []
  let failFirstPost = true
  const permRequest = vi.fn(async (path, opts) => {
    const method = opts?.method || 'GET'
    reqLog.push(`${method} ${path}`)
    if (path.includes('/groups')) return { groups: [] }
    if (path.includes('/space-grants') && method === 'GET') {
      return { grants: grants.map((g) => ({ ...g })) }
    }
    if (path.includes('/space-grants') && method === 'POST') {
      const body = JSON.parse(opts.body)
      grants.push({
        grant_id: 'sg_lost_1',
        org_id: 'org-1',
        principal_id: body.principal_id,
        principal_type: body.principal_type,
        scope_id: body.scope_id,
        graph_id: body.graph_id,
        can_read: body.can_read,
        can_write: body.can_write,
        can_delete: body.can_delete,
        can_share_internal: body.can_share_internal,
        can_share_external: body.can_share_external,
        allow_raw_sources: body.allow_raw_sources,
        status: 'active',
      })
      if (failFirstPost) {
        failFirstPost = false
        throw new Error('Network connection dropped after server commit')
      }
      return { grant_id: 'sg_lost_1' }
    }
    if (path.includes('/space-grants/sg_lost_1') && method === 'DELETE') {
      grants.length = 0
      return { revoked: true }
    }
    return {}
  })

  render(
    <PeopleGroupsMatrixPanel
      permRequest={permRequest}
      orgId="org-1"
      graphs={[{ graph_id: 'g_alpha', name: 'Alpha' }]}
      graphsStatus="ok"
      spaces={[{ scope_id: 'core', name: 'Core' }]}
      members={[{ user_id: 'u_1', email: 'alice@acme.co', status: 'active' }]}
      version={0}
    />,
  )

  const alphaRead = await screen.findByLabelText('Alpha — Read')
  expect(alphaRead.checked).toBe(false)
  fireEvent.click(alphaRead)
  fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))

  expect(await screen.findByText(/Network connection dropped after server commit/i)).toBeTruthy()
  // Authoritative reload must reflect the committed grant so unchecking triggers DELETE!
  await waitFor(() => {
    expect(screen.getByLabelText('Alpha — Read').checked).toBe(true)
  })
  fireEvent.click(screen.getByLabelText('Alpha — Read'))
  fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))
  await screen.findByText(/Saved Space permissions/i)
  expect(reqLog.some((r) => r.startsWith('DELETE /v1/permissions/space-grants/sg_lost_1'))).toBe(true)
  expect(grants).toEqual([])
})

test('#17585 Round 16 P1-2: ConnectedAgentsPanel preserves untouched asymmetric per-graph actions (write+delete without read)', async () => {
  let savedPatch = null
  render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents' && (!opts?.method || opts.method === 'GET')) {
          return {
            agents: [
              {
                agent_id: 'ca_asym',
                org_id: 'org_1',
                label: 'Asymmetric API Agent',
                status: 'active',
                capabilities: ['read', 'write', 'delete'],
                graph_scope: {
                  mode: 'selected',
                  graphs: {
                    g_alpha: ['read', 'write', 'delete'],
                    g_beta: ['write', 'delete'],
                  },
                },
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_asym' && opts?.method === 'PATCH') {
          savedPatch = JSON.parse(opts.body)
          return {
            agent: {
              agent_id: 'ca_asym',
              org_id: 'org_1',
              label: 'Asymmetric API Agent',
              status: 'active',
              capabilities: savedPatch.capabilities,
              graph_scope: savedPatch.graph_scope,
            },
          }
        }
        return {}
      }}
      teams={[{ org_id: 'org_1', name: 'Acme', role: 'owner', tier: 'pro' }]}
      currentOrgId="org_1"
      currentOrgGraphs={[
        { graph_id: 'g_alpha', name: 'Alpha' },
        { graph_id: 'g_beta', name: 'Beta' },
      ]}
    />,
  )

  await screen.findByText('Asymmetric API Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect(await screen.findByLabelText('Alpha — Read')).toBeTruthy()
  expect(screen.getByLabelText('Alpha — Read').checked).toBe(true)
  expect(screen.getByLabelText('Beta — Read').checked).toBe(false)
  expect(screen.getByLabelText('Beta — Write').checked).toBe(true)
  expect(screen.getByLabelText('Beta — Delete').checked).toBe(true)

  fireEvent.click(screen.getByLabelText('Alpha — Delete'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await screen.findByText(/Updated permissions for Asymmetric API Agent/i)
  expect(savedPatch).toEqual({
    capabilities: ['read', 'write', 'delete'],
    graph_scope: {
      mode: 'selected',
      graphs: {
        g_alpha: ['read', 'write'],
        g_beta: ['write', 'delete'],
      },
    },
  })
})

test('#17585 Round 16 P2-1 & P2-2: overlapping refreshes never re-enable completed Kill-Switch or allow conflicting Quarantine decisions', async () => {
  // P2-1: OrgAgentsDirectoryPanel overlapping refreshes after concurrent Disable A & B
  const agentList = [
    { agent_id: 'agt_a', name: 'Agent A', status: 'active' },
    { agent_id: 'agt_b', name: 'Agent B', status: 'active' },
  ]
  const killCalls = []
  let getCount = 0
  let resolveRefreshA
  let resolveRefreshB
  const { unmount: unmountAgents } = render(
    <OrgAgentsDirectoryPanel
      permRequest={async (path, opts) => {
        if (path.includes('/agents') && (!opts?.method || opts.method === 'GET')) {
          getCount += 1
          if (getCount === 1) return { agents: agentList.map((a) => ({ ...a })) }
          if (getCount === 2) return new Promise((r) => { resolveRefreshA = r })
          return new Promise((r) => { resolveRefreshB = r })
        }
        if (opts?.method === 'POST') {
          killCalls.push(path)
          const target = agentList.find((a) => path.includes(a.agent_id))
          if (target) target.status = 'disabled'
          return { agent_id: target?.agent_id, status: 'disabled' }
        }
        return {}
      }}
      orgId="org-1"
      graphs={[{ graph_id: 'g_1', name: 'Default' }]}
      graphsStatus="ok"
      selectedGraphId="g_1"
      spaces={[]}
      endpoints={[]}
      mutateConfig={vi.fn(async () => ({}))}
    />,
  )

  await screen.findByText('Agent A')
  const rowA = document.querySelector('[data-org-agent="agt_a"]')
  const rowB = document.querySelector('[data-org-agent="agt_b"]')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Disable (Kill-Switch)' }))
  await waitFor(() => expect(getCount).toBe(2))
  fireEvent.click(within(rowB).getByRole('button', { name: 'Disable (Kill-Switch)' }))
  await waitFor(() => expect(getCount).toBe(3))

  // Resolve A's superseded refresh first while B's refresh is still pending
  resolveRefreshA({ agents: [{ agent_id: 'agt_a', name: 'Agent A', status: 'disabled' }, { agent_id: 'agt_b', name: 'Agent B', status: 'active' }] })
  await Promise.resolve()
  // A must already show disabled with NO Disable button (never re-enabled to send a 2nd Disable A)
  expect(within(rowA).queryByRole('button', { name: 'Disable (Kill-Switch)' })).toBeNull()
  expect(within(rowB).queryByRole('button', { name: 'Disable (Kill-Switch)' })).toBeNull()
  expect(killCalls).toEqual([
    '/v1/permissions/agents/agt_a/disable',
    '/v1/permissions/agents/agt_b/disable',
  ])
  resolveRefreshB({ agents: agentList.map((a) => ({ ...a })) })
  unmountAgents()

  // P2-2: AccessActivityPanel overlapping refreshes with real usePermissionsData mutate
  const qItems = [
    { quarantine_id: 'q_1', item_id: 'Item Q1', scope_id: 'core' },
    { quarantine_id: 'q_2', item_id: 'Item Q2', scope_id: 'core' },
  ]
  const qDecisions = []
  const pendingQRefreshes = []
  let qGetCalls = 0

  function QuarantineHarness() {
    const permRequest = React.useCallback(async (path, opts) => {
      if (path.includes('/config')) return { org_id: 'org-1', entitled: true, enabled: true, mode: 'enforce', spaces: [] }
      if (path.includes('/quarantine') && (!opts?.method || opts.method === 'GET')) {
        qGetCalls += 1
        if (qGetCalls === 1) return { items: qItems.map((q) => ({ ...q })) }
        return new Promise((resolve) => { pendingQRefreshes.push(resolve) })
      }
      if (path.includes('/quarantine/') && opts?.method === 'POST') {
        const body = JSON.parse(opts.body)
        qDecisions.push({ path, decision: body.decision })
        const idx = qItems.findIndex((q) => path.includes(q.quarantine_id))
        if (idx >= 0) qItems.splice(idx, 1)
        return { ok: true }
      }
      if (path.includes('/audit')) return { events: [] }
      if (path.includes('/agents')) return { agents: [] }
      return {}
    }, [])
    const permData = usePermissionsData({ permRequest, orgId: 'org-1', graphId: 'g_1', enabled: true })
    return (
      <AccessActivityPanel
        permRequest={permRequest}
        orgId="org-1"
        graphs={[{ graph_id: 'g_1', name: 'Default' }]}
        members={[]}
        mutateConfig={permData.mutate}
        version={permData.version}
      />
    )
  }

  render(<QuarantineHarness />)
  await screen.findByText('Item Q1')
  const qRow1 = screen.getByText('Item Q1').closest('.adv-list-row')
  const qRow2 = screen.getByText('Item Q2').closest('.adv-list-row')
  fireEvent.click(within(qRow1).getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(pendingQRefreshes.length).toBeGreaterThanOrEqual(1))
  fireEvent.click(within(qRow2).getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(pendingQRefreshes.length).toBeGreaterThanOrEqual(2))

  // Resolve A's superseded refresh(es) while B's newest refresh remains pending
  pendingQRefreshes[0]({ items: [{ quarantine_id: 'q_2', item_id: 'Item Q2', scope_id: 'core' }] })
  await Promise.resolve()
  // Item Q1 and Item Q2 are already removed — Reject A cannot be clicked!
  expect(screen.queryByText('Item Q1')).toBeNull()
  expect(screen.queryByText('Item Q2')).toBeNull()
  expect(qDecisions).toEqual([
    { path: '/v1/permissions/quarantine/q_1/decision', decision: 'approve' },
    { path: '/v1/permissions/quarantine/q_2/decision', decision: 'approve' },
  ])
  while (pendingQRefreshes.length > 0) {
    pendingQRefreshes.shift()({ items: [] })
  }
})

test('#17585 Round 16 P2-3: deleting the selected graph in Graphs & Spaces reconciles permGraphId so Save rules targets the remaining graph', async () => {
  let activeGraphs = [
    { graph_id: 'default', name: 'Default', kind: 'default', is_default: true, status: 'active' },
    { graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom', is_default: false, status: 'active' },
  ]
  const putConfigs = []
  const { fetchMock } = makeFullAppFetch({
    permissionsConfig: {
      org_id: 'org-r8',
      entitled: true,
      enabled: true,
      mode: 'shadow',
      default_space_id: 'core',
      spaces: [{ scope_id: 'core', name: 'Core', preset: 'team_scoped', is_public_queryable: false }],
      public_endpoints: [],
    },
    permConfigHandler: async (url, init) => {
      if (url.includes('/v1/permissions/config') && init?.method === 'PUT') {
        const body = JSON.parse(init.body || '{}')
        putConfigs.push(body)
        return { status: 200, data: { org_id: 'org-r8', entitled: true, ...body } }
      }
      return null
    },
  })
  const mkJson = (data, status = 200) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (String(k).toLowerCase() === 'content-type' ? 'application/json' : null) },
    json: async () => data,
    text: async () => JSON.stringify(data),
  })
  const wrappedFetch = vi.fn(async (rawUrl, init = {}) => {
    const url = String(rawUrl)
    if (url.includes('/v1/graphs/g_bbbbbbbbbbbbbbbb') && init?.method === 'DELETE') {
      activeGraphs = [
        { graph_id: 'default', name: 'Default', kind: 'default', is_default: true, status: 'active' },
      ]
      return mkJson({ deleted: true })
    }
    if (url.includes('/v1/graphs') && (!init?.method || init.method === 'GET')) {
      return mkJson(activeGraphs)
    }
    return fetchMock(rawUrl, init)
  })
  vi.stubGlobal('fetch', wrappedFetch)
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  const graphFilter = await screen.findByLabelText('Spaces graph filter')
  fireEvent.change(graphFilter, { target: { value: 'g_bbbbbbbbbbbbbbbb' } })
  expect(graphFilter.value).toBe('g_bbbbbbbbbbbbbbbb')

  // Delete Research via the Graphs table delete button + confirmation dialog
  fireEvent.click(await screen.findByRole('button', { name: 'Delete graph Research' }))
  const delDialog = await screen.findByRole('dialog')
  const confirmInput = within(delDialog).getByRole('textbox')
  fireEvent.change(confirmInput, { target: { value: 'delete' } })
  fireEvent.click(within(delDialog).getByRole('button', { name: /Delete/i }))

  // Wait for refreshed graph list to reconcile the Spaces graph filter back to default
  // and for the replacement default-graph config reload to re-enable Save rules.
  await waitFor(() => {
    expect(screen.getByLabelText('Spaces graph filter').value).toBe('default')
    expect(screen.getByRole('button', { name: 'Save rules' }).disabled).toBe(false)
  }, { timeout: 10000 })
  fireEvent.click(screen.getByRole('button', { name: 'Save rules' }))
  await screen.findByText(/Access rules saved\./i, {}, { timeout: 10000 })
  expect(putConfigs.length).toBe(1)
  expect(putConfigs[0].graph_id).toBe('default')
})

test('#17585 Round 17 P2-1 & P2-3: deleting selected target group clears Add-to-group selection, and empty quarantine shows count 0 despite stale pendingQuarantineCount', async () => {
  // P2-1: PeopleGroupsMatrixPanel reconciles selectedGroupForMember when that group is deleted
  let groupList = [
    { group_id: 'grp_a', name: 'Alpha', member_count: 0 },
    { group_id: 'grp_b', name: 'Beta', member_count: 0 },
  ]
  const memberPosts = []
  const { unmount: unmountGroups } = render(
    <PeopleGroupsMatrixPanel
      permRequest={async (path, opts) => {
        const method = opts?.method || 'GET'
        if (path.includes('/groups/grp_a') && method === 'DELETE') {
          groupList = groupList.filter((g) => g.group_id !== 'grp_a')
          return { deleted: true }
        }
        if (path.includes('/groups/') && path.includes('/members') && method === 'POST') {
          memberPosts.push(path)
          return { added: true }
        }
        if (path.includes('/groups') && method === 'GET') {
          return { groups: groupList.map((g) => ({ ...g })) }
        }
        if (path.includes('/space-grants') && method === 'GET') {
          return { grants: [] }
        }
        return {}
      }}
      orgId="org-1"
      graphs={[{ graph_id: 'g_1', name: 'Default' }]}
      graphsStatus="ok"
      spaces={[{ scope_id: 'core', name: 'Core' }]}
      members={[{ user_id: 'u_1', email: 'alice@acme.co', status: 'active' }]}
      version={0}
    />,
  )

  const groupSelect = await screen.findByLabelText('Target group')
  fireEvent.change(groupSelect, { target: { value: 'grp_a' } })
  fireEvent.change(screen.getByLabelText('Member to add to group'), { target: { value: 'u_1' } })
  expect(screen.getByRole('button', { name: 'Add to group' }).disabled).toBe(false)

  // Delete Alpha while Beta remains
  const alphaRow = screen.getByText('Alpha', { selector: 'strong' }).closest('.adv-list-row')
  fireEvent.click(within(alphaRow).getByRole('button', { name: 'Delete' }))
  await screen.findByText('Group deleted.')

  // Target group must reset to empty and Add to group must disable (never POST to grp_a!)
  await waitFor(() => {
    expect(screen.getByLabelText('Target group').value).toBe('')
    expect(screen.getByRole('button', { name: 'Add to group' }).disabled).toBe(true)
  })
  fireEvent.click(screen.getByRole('button', { name: 'Add to group' }))
  expect(memberPosts).toEqual([])
  unmountGroups()

  // P2-3: AccessActivityPanel renders authoritative 0 badge when pending queue is empty
  // even when pendingQuarantineCount prop still holds stale count 1.
  let qItems = [{ quarantine_id: 'q_last', item_id: 'Final Item', scope_id: 'core' }]
  render(
    <AccessActivityPanel
      permRequest={async (path) => {
        if (path.includes('/quarantine')) return { items: qItems.map((x) => ({ ...x })) }
        if (path.includes('/audit')) return { events: [] }
        if (path.includes('/agents')) return { agents: [] }
        return {}
      }}
      orgId="org-1"
      graphs={[{ graph_id: 'g_1', name: 'Default' }]}
      members={[]}
      pendingQuarantineCount={1}
      mutateConfig={async (path) => {
        if (path.includes('q_last')) qItems = []
        return { ok: true }
      }}
      version={0}
    />,
  )

  await screen.findByText('Final Item')
  fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
  await screen.findByText('No pending quarantined writes.')
  const quarantineHeading = screen.getByRole('heading', { name: /Pending Quarantine/i })
  expect(within(quarantineHeading).getByText('0')).toBeTruthy()
  expect(within(quarantineHeading).queryByText('1')).toBeNull()
})

test('#17585 Round 18 P1-2 & P2-1: ConnectedAgentsPanel blocks saving literal Default without stable_id, and failed refresh after group delete never leaves deleted group selectable', async () => {
  // P1-2: Connected OAuth agent with literal `default` (no stable_id) + Research:
  // unchecking Research leaves Read on literal Default -> Save MUST be blocked instead of submitting empty graphs!
  const patchCalls = []
  const { unmount: unmountCa } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents' && (!opts?.method || opts.method === 'GET')) {
          return {
            agents: [
              {
                agent_id: 'ca_def',
                org_id: 'org_1',
                label: 'Default OAuth Agent',
                status: 'active',
                capabilities: ['read'],
                graph_scope: { mode: 'all', graphs: {} },
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_def' && opts?.method === 'PATCH') {
          patchCalls.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_1', name: 'Acme', role: 'owner', tier: 'pro' }]}
      currentOrgId="org_1"
      currentOrgGraphs={[
        { graph_id: 'default', name: 'Default', kind: 'default' },
        { graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom' },
      ]}
    />,
  )

  await screen.findByText('Default OAuth Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  const researchRead = await screen.findByLabelText('Research — Read')
  fireEvent.click(researchRead)
  expect(await screen.findByText(/Default graph cannot be targeted individually/i)).toBeTruthy()
  const saveBtn = screen.getByRole('button', { name: 'Save permissions' })
  expect(saveBtn.disabled).toBe(true)
  fireEvent.click(saveBtn)
  expect(patchCalls).toEqual([])
  unmountCa()

  // P2-1: Deleting Alpha succeeds, then follow-up /space-grants refresh fails while /groups returns Beta:
  // Alpha MUST be removed immediately and never re-selectable or submittable!
  let groupList = [
    { group_id: 'grp_a', name: 'Alpha', member_count: 0 },
    { group_id: 'grp_b', name: 'Beta', member_count: 0 },
  ]
  let failSpaceGrants = false
  const memberPosts = []
  render(
    <PeopleGroupsMatrixPanel
      permRequest={async (path, opts) => {
        const method = opts?.method || 'GET'
        if (path.includes('/groups/grp_a') && method === 'DELETE') {
          groupList = groupList.filter((g) => g.group_id !== 'grp_a')
          failSpaceGrants = true
          return { deleted: true }
        }
        if (path.includes('/groups/') && path.includes('/members') && method === 'POST') {
          memberPosts.push(path)
          return { added: true }
        }
        if (path.includes('/groups') && method === 'GET') {
          return { groups: groupList.map((g) => ({ ...g })) }
        }
        if (path.includes('/space-grants') && method === 'GET') {
          if (failSpaceGrants) throw new Error('Transient space-grants 503')
          return { grants: [] }
        }
        return {}
      }}
      orgId="org-1"
      graphs={[{ graph_id: 'g_1', name: 'Default' }]}
      graphsStatus="ok"
      spaces={[{ scope_id: 'core', name: 'Core' }]}
      members={[{ user_id: 'u_1', email: 'alice@acme.co', status: 'active' }]}
      version={0}
    />,
  )

  const groupSelect = await screen.findByLabelText('Target group')
  fireEvent.change(groupSelect, { target: { value: 'grp_a' } })
  fireEvent.change(screen.getByLabelText('Member to add to group'), { target: { value: 'u_1' } })

  const alphaRow = screen.getByText('Alpha', { selector: 'strong' }).closest('.adv-list-row')
  fireEvent.click(within(alphaRow).getByRole('button', { name: 'Delete' }))
  expect(await screen.findByText(/Transient space-grants 503/i)).toBeTruthy()

  // Alpha must be gone from the target group options AND Add to group must be disabled!
  const options = Array.from(screen.getByLabelText('Target group').options).map((o) => o.value)
  expect(options).not.toContain('grp_a')
  expect(screen.getByRole('button', { name: 'Add to group' }).disabled).toBe(true)
  expect(memberPosts).toEqual([])
})

test('Round 19 P1-2 & Round 20 P1-1/P1-2: ConnectedAgentsPanel capability-only All-graphs, unrepresentable Default, and Member Space restoration', async () => {
  // Round 20 P1-1: Admin in Space-enforced org with catalog [Core, Other] who only has access
  // to Core unchecking All graphs — Write MUST omit `graph_scope` (preserving mode='all' and
  // never expanding into unauthorized Other or dropping literal Default).
  const capOnlyPatches = []
  const { unmount: unmountCapOnly } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_team_all',
                kind: 'oauth',
                label: 'Team All Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: { mode: 'all', graphs: {} },
                space_enforcement_enabled: true,
                allowed_spaces: {
                  g_bbbbbbbbbbbbbbbb: {
                    core: { name: 'Core', actions: ['read', 'write'], allow_raw_sources: false },
                  },
                },
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_team_all' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          capOnlyPatches.push(body)
          return {
            agent: {
              agent_id: 'ca_team_all',
              kind: 'oauth',
              label: 'Team All Agent',
              org_id: 'org_team',
              status: 'active',
              capabilities: body.capabilities,
              graph_scope: { mode: 'all', graphs: {} },
              space_enforcement_enabled: true,
              allowed_spaces: {
                g_bbbbbbbbbbbbbbbb: {
                  core: { name: 'Core', actions: ['read', 'write'], allow_raw_sources: false },
                },
              },
            },
          }
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'admin', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[
        { graph_id: 'default', name: 'Default', kind: 'default' },
        { graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom' },
      ]}
      currentOrgSpaces={[
        { scope_id: 'core', name: 'Core', preset: 'team_scoped' },
        { scope_id: 'other', name: 'Other', preset: 'team_scoped' },
      ]}
    />,
  )

  await screen.findByText('Team All Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs — Write'))
  const capOnlySave = screen.getByRole('button', { name: 'Save permissions' })
  expect(capOnlySave.disabled).toBe(false)
  fireEvent.click(capOnlySave)
  await waitFor(() => expect(capOnlyPatches.length).toBe(1))
  expect(capOnlyPatches[0]).toEqual({ capabilities: ['read'] })
  expect('graph_scope' in capOnlyPatches[0]).toBe(false)
  unmountCapOnly()

  // Round 19 P1-2: Switching a selected-mode agent TO All graphs when Space enforcement is
  // active MUST still block unrepresentable literal Default (no stable_id).
  const patchCallsBlocked = []
  const { unmount: unmountBlocked } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_team_def',
                kind: 'oauth',
                label: 'Team OAuth Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_bbbbbbbbbbbbbbbb: ['read'] },
                  spaces: { g_bbbbbbbbbbbbbbbb: { core: { actions: ['read'], allow_raw_sources: false } } },
                },
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_team_def' && opts?.method === 'PATCH') {
          patchCallsBlocked.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'owner', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[
        { graph_id: 'default', name: 'Default', kind: 'default' },
        { graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom' },
      ]}
      currentOrgSpaces={[{ scope_id: 'core', name: 'Core', preset: 'team_scoped' }]}
    />,
  )

  await screen.findByText('Team OAuth Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs'))
  expect(await screen.findByText(/Default graph cannot be targeted individually/i)).toBeTruthy()
  const blockedSave = screen.getByRole('button', { name: 'Save permissions' })
  expect(blockedSave.disabled).toBe(true)
  fireEvent.click(blockedSave)
  expect(patchCallsBlocked).toEqual([])
  unmountBlocked()
})

test('Round 20 P1-2: ConnectedAgentsPanel Member Space restoration and fail-closed missing Spaces', async () => {
  // Round 20 P1-2: Non-admin Member in a Space-enforced Team org (ZERO admin `currentOrgSpaces`
  // prop!) restoring access on an agent whose last Space was cleared (`graphs: {}, spaces: {}`)
  // receives authorized Spaces from `agent.allowed_spaces`, submits explicit `graph_scope.spaces`,
  // and fails closed if `allowed_spaces` is empty.
  const memberRestorePatches = []
  const { unmount: unmountMemberRestore } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_member_cleared',
                kind: 'oauth',
                label: 'Member Cleared Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: [],
                graph_scope: { mode: 'selected', graphs: {}, spaces: {} },
                space_enforcement_enabled: true,
                allowed_graph_ids: ['g_bbbbbbbbbbbbbbbb'],
                allowed_spaces: {
                  g_bbbbbbbbbbbbbbbb: {
                    core: { name: 'Core', actions: ['read'], allow_raw_sources: false },
                  },
                },
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_member_cleared' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          memberRestorePatches.push(body)
          return { agent: { agent_id: 'ca_member_cleared', kind: 'oauth', label: 'Member Cleared Agent', org_id: 'org_team', status: 'active', ...body } }
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'member', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[{ graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom' }]}
      currentOrgSpaces={[]}
    />,
  )

  await screen.findByText('Member Cleared Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('Research — Read'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm & widen' }))
  await waitFor(() => expect(memberRestorePatches.length).toBe(1))
  expect(memberRestorePatches[0]).toEqual({
    capabilities: ['read'],
    graph_scope: {
      mode: 'selected',
      graphs: { g_bbbbbbbbbbbbbbbb: ['read'] },
      spaces: {
        g_bbbbbbbbbbbbbbbb: {
          core: { actions: ['read'], allow_raw_sources: false },
        },
      },
    },
  })
  unmountMemberRestore()

  // Member with Space enforcement ON and `allowed_spaces: {}` sees `Research` capped/disabled
  // immediately, while missing Space catalog (`allowed_spaces: null`, `currentOrgSpaces: []`)
  // fails closed in `validateConnectedAgentMatrix` rather than omitting `graph_scope.spaces`.
  const blockedIncompletePatches = []
  const { unmount: unmountCapped } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_member_nospace',
                kind: 'oauth',
                label: 'Member No Space Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: [],
                graph_scope: { mode: 'selected', graphs: {}, spaces: {} },
                space_enforcement_enabled: true,
                allowed_spaces: {},
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_member_nospace' && opts?.method === 'PATCH') {
          blockedIncompletePatches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'member', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[{ graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom' }]}
      currentOrgSpaces={[]}
    />,
  )

  await screen.findByText('Member No Space Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  const cappedResearchRead = await screen.findByLabelText('Research — Read')
  expect(cappedResearchRead.disabled).toBe(true)
  expect(screen.getByText('Capped by your access')).toBeTruthy()
  expect(blockedIncompletePatches).toEqual([])
  unmountCapped()

  const { unmount: unmountIncomplete } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_member_missing_spaces',
                kind: 'oauth',
                label: 'Member Missing Spaces Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: [],
                graph_scope: { mode: 'selected', graphs: {}, spaces: {} },
                space_enforcement_enabled: true,
                allowed_spaces: null,
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_member_missing_spaces' && opts?.method === 'PATCH') {
          blockedIncompletePatches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'member', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[{ graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom' }]}
      currentOrgSpaces={[]}
    />,
  )

  await screen.findByText('Member Missing Spaces Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('Research — Read'))
  expect(await screen.findByText(/Select at least one accessible Space/i)).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Save permissions' }).disabled).toBe(true)
  expect(blockedIncompletePatches).toEqual([])
  unmountIncomplete()
})

test('Round 19 P2-3: PeopleGroupsMatrixPanel delayed members prop preserves unsaved group draft', async () => {
  const graphsProp = [{ graph_id: 'g_res', name: 'Research' }]
  const spacesProp = [{ scope_id: 'core', name: 'Core' }]
  const permReq = async (path) => {
    if (path.includes('/groups')) return { groups: [{ group_id: 'grp_a', name: 'Alpha', member_count: 0 }] }
    if (path.includes('/space-grants')) return { grants: [] }
    return {}
  }
  const { rerender } = render(
    <PeopleGroupsMatrixPanel
      permRequest={permReq}
      orgId="org-r19"
      graphs={graphsProp}
      graphsStatus="ok"
      spaces={spacesProp}
      members={[]}
      version={0}
    />,
  )

  const researchRead = await screen.findByLabelText('Research — Read')
  expect(researchRead.checked).toBe(false)
  fireEvent.click(researchRead)
  expect(researchRead.checked).toBe(true)

  // Async member list arrives while graphs/spaces/grants are unchanged (even with new array wrappers)
  rerender(
    <PeopleGroupsMatrixPanel
      permRequest={permReq}
      orgId="org-r19"
      graphs={[...graphsProp]}
      graphsStatus="ok"
      spaces={[...spacesProp]}
      members={[{ user_id: 'u_late', email: 'late@acme.co', status: 'active' }]}
      version={0}
    />,
  )

  expect(screen.getByLabelText('Research — Read').checked).toBe(true)
})

test('Round 20 P2: Graphs & Access + Create key shortcut opens a valid Read+Write+Delete modal', async () => {
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/graphs')
  render(<App />)

  const researchCreateBtn = await screen.findByRole(
    'button',
    { name: 'Create key for graph Research' },
    { timeout: 4000 },
  )
  fireEvent.click(researchCreateBtn)

  const dialog = await screen.findByRole('dialog', { name: 'Create API key' })
  expect(within(dialog).getByLabelText('Research — Read').checked).toBe(true)
  expect(within(dialog).getByLabelText('Research — Write').checked).toBe(true)
  expect(within(dialog).getByLabelText('Research — Delete').checked).toBe(true)
  expect(within(dialog).queryByText(/API keys bundle content Delete with Write/i)).toBeNull()
  const submitBtn = within(dialog).getByRole('button', { name: /^Create key$/i })
  expect(submitBtn.disabled).toBe(false)
})

test('Round 21 P1 + P2-1 + P2-2: inaccessible graph narrowing, personal API key ceiling, and capped Raw sources', async () => {
  // Round 21 P1: Two active graphs (`default` and `work`), Space access ONLY to `work/alpha`.
  // Editing an OAuth agent with All graphs + Read/Write and unchecking `work — Write` MUST
  // leave inaccessible `default` unchecked & disabled, keep Save enabled, and PATCH exact
  // narrower `work/alpha` Read scope.
  const p1Patches = []
  const { unmount: unmountP1 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r21_p1',
                kind: 'oauth',
                label: 'Work OAuth Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: { mode: 'all', graphs: {} },
                space_enforcement_enabled: true,
                allowed_actions: ['read', 'write', 'delete', 'share_internal', 'share_external'],
                allowed_graph_ids: ['g_work'],
                allowed_graph_actions: null,
                allow_all_graphs: true,
                allowed_spaces: {
                  g_work: {
                    alpha: { name: 'Alpha', actions: ['read', 'write'], allow_raw_sources: false },
                  },
                },
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r21_p1' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          p1Patches.push(body)
          return { agent: { agent_id: 'ca_r21_p1', kind: 'oauth', label: 'Work OAuth Agent', org_id: 'org_team', status: 'active', ...body } }
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'admin', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[
        { graph_id: 'default', name: 'Default', kind: 'default' },
        { graph_id: 'g_work', name: 'Work', kind: 'custom' },
      ]}
      currentOrgSpaces={[{ scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' }]}
    />,
  )

  await screen.findByText('Work OAuth Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect(screen.getByLabelText('Default — Read').disabled).toBe(true)
  expect(screen.getByLabelText('Default — Read').checked).toBe(false)
  fireEvent.click(await screen.findByLabelText('Work — Write'))
  expect(screen.getByLabelText('Default — Read').checked).toBe(false)
  const saveP1 = screen.getByRole('button', { name: 'Save permissions' })
  expect(saveP1.disabled).toBe(false)
  fireEvent.click(saveP1)
  await waitFor(() => expect(p1Patches.length).toBe(1))
  expect(p1Patches[0]).toEqual({
    capabilities: ['read'],
    graph_scope: {
      mode: 'selected',
      graphs: { g_work: ['read'] },
      spaces: {
        g_work: {
          alpha: { actions: ['read'], allow_raw_sources: false },
        },
      },
    },
  })
  unmountP1()

  // Round 21 P2-1: Admin's read-only personal API key bound to `g_work` MUST disable
  // `Default — Read`, `Work — Write`, and omit `All graphs` so impossible edits are never offered.
  const { unmount: unmountKey } = render(
    <ConnectedAgentsPanel
      api={async (path) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r21_key',
                kind: 'api_key',
                label: 'Work Read Key',
                key_prefix: 'tt_work',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read'],
                graph_scope: { mode: 'selected', graphs: { g_work: ['read'] } },
                space_enforcement_enabled: false,
                allowed_actions: ['read'],
                allowed_graph_ids: ['g_work'],
                allowed_graph_actions: { g_work: ['read'] },
                allow_all_graphs: false,
              },
            ],
          }
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'admin', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[
        { graph_id: 'default', name: 'Default', kind: 'default' },
        { graph_id: 'g_work', name: 'Work', kind: 'custom' },
      ]}
    />,
  )

  await screen.findByText('Work Read Key')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect(screen.queryByLabelText('All graphs')).toBeNull()
  expect(screen.getByLabelText('Default — Read').disabled).toBe(true)
  expect(screen.getByLabelText('Work — Write').disabled).toBe(true)
  expect(screen.getByLabelText('Work — Read').disabled).toBe(false)
  unmountKey()

  // Round 21 P2-2: Raw sources checkbox MUST be disabled with explicit ceiling reason when
  // `allowed_spaces` sets `allow_raw_sources: false`, and enabled + sends PATCH when `true`.
  const rawPatches = []
  render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r21_raw_cap',
                kind: 'oauth',
                label: 'Raw Capped Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_work: ['read'] },
                  spaces: {
                    g_work: {
                      alpha: { actions: ['read'], allow_raw_sources: false },
                      beta: { actions: ['read'], allow_raw_sources: false },
                    },
                  },
                },
                space_enforcement_enabled: true,
                allowed_actions: ['read', 'write'],
                allowed_graph_ids: ['g_work'],
                allowed_spaces: {
                  g_work: {
                    alpha: { name: 'Alpha', actions: ['read'], allow_raw_sources: false },
                    beta: { name: 'Beta', actions: ['read'], allow_raw_sources: true },
                  },
                },
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r21_raw_cap' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          rawPatches.push(body)
          return { agent: { agent_id: 'ca_r21_raw_cap', kind: 'oauth', label: 'Raw Capped Agent', org_id: 'org_team', status: 'active', ...body } }
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'admin', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[{ graph_id: 'g_work', name: 'Work', kind: 'custom' }]}
    />,
  )

  await screen.findByText('Raw Capped Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Work' }))
  const alphaRaw = screen.getByLabelText('Work / Alpha — Raw sources (transcripts & originals)')
  const betaRaw = screen.getByLabelText('Work / Beta — Raw sources (transcripts & originals)')
  expect(alphaRaw.disabled).toBe(true)
  expect(betaRaw.disabled).toBe(false)
  fireEvent.click(betaRaw)
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm & widen' }))
  await waitFor(() => expect(rawPatches.length).toBe(1))
  expect(rawPatches[0].graph_scope.spaces.g_work.beta.allow_raw_sources).toBe(true)
  expect(rawPatches[0].graph_scope.spaces.g_work.alpha.allow_raw_sources).toBe(false)
})

test('Round 22 P2: graph-level Write & Share checkboxes clear cleanly under mixed Space or role ceilings', async () => {
  // Mixed Space ceiling: Work has Alpha (Read+Write) and Beta (Read only).
  // Clicking the graph-level `Work — Write` checkbox MUST clear Alpha — Write and
  // save the exact narrower PATCH without requiring per-Space expansion.
  const mixedPatches = []
  const { unmount: unmountMixed } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r22_mixed',
                kind: 'oauth',
                label: 'Mixed Space Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_work: ['read', 'write'] },
                  spaces: {
                    g_work: {
                      alpha: { actions: ['read', 'write'], allow_raw_sources: false },
                      beta: { actions: ['read'], allow_raw_sources: false },
                    },
                  },
                },
                space_enforcement_enabled: true,
                allowed_actions: ['read', 'write'],
                allowed_graph_ids: ['g_work'],
                allowed_spaces: {
                  g_work: {
                    alpha: { name: 'Alpha', actions: ['read', 'write'], allow_raw_sources: false },
                    beta: { name: 'Beta', actions: ['read'], allow_raw_sources: false },
                  },
                },
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r22_mixed' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          mixedPatches.push(body)
          return { agent: { agent_id: 'ca_r22_mixed', kind: 'oauth', label: 'Mixed Space Agent', org_id: 'org_team', status: 'active', ...body } }
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'admin', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[{ graph_id: 'g_work', name: 'Work', kind: 'custom' }]}
    />,
  )

  await screen.findByText('Mixed Space Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  const workWrite = await screen.findByLabelText('Work — Write')
  expect(workWrite.checked).toBe(true)
  expect(workWrite.indeterminate).toBe(false)
  fireEvent.click(workWrite)
  expect(workWrite.checked).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(mixedPatches.length).toBe(1))
  expect(mixedPatches[0]).toEqual({
    capabilities: ['read'],
    graph_scope: {
      mode: 'selected',
      graphs: { g_work: ['read'] },
      spaces: {
        g_work: {
          alpha: { actions: ['read'], allow_raw_sources: false },
          beta: { actions: ['read'], allow_raw_sources: false },
        },
      },
    },
  })
  unmountMixed()

  // Member role (share_internal allowed, share_external capped): collapsed
  // `Work — Share` checkbox MUST clear share_internal cleanly on click.
  const sharePatches = []
  render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r22_share',
                kind: 'oauth',
                label: 'Member Share Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read', 'share_internal'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_work: ['read', 'share_internal'] },
                },
                space_enforcement_enabled: false,
                allowed_actions: ['read', 'write', 'delete', 'share_internal'],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r22_share' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          sharePatches.push(body)
          return { agent: { agent_id: 'ca_r22_share', kind: 'oauth', label: 'Member Share Agent', org_id: 'org_team', status: 'active', ...body } }
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'member', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[
        { graph_id: 'g_work', name: 'Work', kind: 'custom' },
        { graph_id: 'g_other', name: 'Other', kind: 'custom' },
      ]}
    />,
  )

  await screen.findByText('Member Share Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  const workShare = await screen.findByLabelText('Work — Share')
  expect(workShare.checked).toBe(true)
  fireEvent.click(workShare)
  expect(workShare.checked).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(sharePatches.length).toBe(1))
  expect(sharePatches[0]).toEqual({
    capabilities: ['read'],
    graph_scope: { mode: 'selected', graphs: { g_work: ['read'] } },
    allow_all_graphs_collapse: false,
  })
})

test('Round 22 P1: removing Write into uniform full-org selection requires All-graphs widening confirmation across current and secondary orgs', async () => {
  // Case 1: Current org with two active graphs (Default & Work), Space enforcement OFF.
  // Agent starts with selected { Default: [read], Work: [read, write] }.
  // Unchecking Work — Write makes both graphs uniform [read], which PATCH collapses to
  // mode='all' (covering future graphs). Dashboard MUST ask widening confirmation first!
  const collapsePatches = []
  const { unmount: unmountPrimary } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r22_collapse',
                kind: 'oauth',
                label: 'Claude Desktop',
                org_id: 'org_solo',
                org_name: 'Solo Org',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: {
                  mode: 'selected',
                  graphs: {
                    g_default: ['read'],
                    g_work: ['read', 'write'],
                  },
                },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
                all_graphs_equivalent_ids: ['g_default', 'g_work'],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r22_collapse' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          collapsePatches.push(body)
          return {
            agent: {
              agent_id: 'ca_r22_collapse',
              kind: 'oauth',
              label: 'Claude Desktop',
              org_id: 'org_solo',
              org_name: 'Solo Org',
              status: 'active',
              capabilities: body.capabilities,
              graph_scope: { mode: 'all' },
              space_enforcement_enabled: false,
              allow_all_graphs: true,
              all_graphs_equivalent_ids: ['g_default', 'g_work'],
            },
          }
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[
        { graph_id: 'g_default', name: 'Default', kind: 'default' },
        { graph_id: 'g_work', name: 'Work', kind: 'custom' },
      ]}
    />,
  )

  await screen.findByText('Claude Desktop')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('Work — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))

  // MUST display widening confirmation mentioning All graphs & future graphs with 0 PATCHes sent
  const confirmBtn = await screen.findByRole('button', { name: 'Confirm & widen' })
  expect(screen.getByText(/converts this agent to All graphs/i)).toBeTruthy()
  expect(screen.getByText(/future graphs/i)).toBeTruthy()
  expect(collapsePatches).toEqual([])

  // Confirming sends the PATCH cleanly
  fireEvent.click(confirmBtn)
  await waitFor(() => expect(collapsePatches.length).toBe(1))
  expect(collapsePatches[0]).toEqual({
    capabilities: ['read'],
    graph_scope: { mode: 'selected', graphs: { g_default: ['read'], g_work: ['read'] } },
  })
  unmountPrimary()

  // Case 2: Secondary org (no local graphsByOrg) uses server `all_graphs_equivalent_ids`
  // to detect the exact same mode='all' collapse, AND a no-op save never falsely prompts.
  const secPatches = []
  const { unmount: unmountSec } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r22_sec',
                kind: 'oauth',
                label: 'Secondary OAuth Agent',
                org_id: 'org_other',
                org_name: 'Other Org',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_s1: ['read'], g_s2: ['read', 'write'] },
                },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
                all_graphs_equivalent_ids: ['g_s1', 'g_s2'],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r22_sec' && opts?.method === 'PATCH') {
          secPatches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[
        { org_id: 'org_cur', name: 'Current Org', role: 'owner', tier: 'solo' },
        { org_id: 'org_other', name: 'Other Org', role: 'owner', tier: 'solo' },
      ]}
      currentOrgId="org_cur"
      currentOrgGraphs={[{ graph_id: 'g_cur', name: 'Current' }]}
    />,
  )

  await screen.findByText('Secondary OAuth Agent')
  // No-op save closes cleanly without confirmation or PATCH
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(screen.queryByRole('button', { name: 'Confirm & widen' })).toBeNull()
  expect(secPatches).toEqual([])

  // Unchecking g_s2 — Write triggers All-graphs widening confirmation even without graphsByOrg
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('g_s2 — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(await screen.findByRole('button', { name: 'Confirm & widen' })).toBeTruthy()
  expect(screen.getByText(/converts this agent to All graphs/i)).toBeTruthy()
  expect(secPatches).toEqual([])
  unmountSec()

  // Case 3: When org has a restricted graph (`all_graphs_equivalent_ids: null`),
  // server will NOT collapse to mode='all', so narrowing saves immediately without confirmation.
  const restrictedPatches = []
  render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r22_restricted',
                kind: 'oauth',
                label: 'Restricted-Org Agent',
                org_id: 'org_res',
                org_name: 'Restricted Org',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_default: ['read'], g_work: ['read', 'write'] },
                },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
                all_graphs_equivalent_ids: null,
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r22_restricted' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          restrictedPatches.push(body)
          return { agent: { agent_id: 'ca_r22_restricted', kind: 'oauth', label: 'Restricted-Org Agent', org_id: 'org_res', status: 'active', ...body } }
        }
        return {}
      }}
      teams={[{ org_id: 'org_res', name: 'Restricted Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_res"
      currentOrgGraphs={[
        { graph_id: 'g_default', name: 'Default', kind: 'default' },
        { graph_id: 'g_work', name: 'Work', kind: 'custom' },
        { graph_id: 'g_hr', name: 'HR', kind: 'custom', restricted: true },
      ]}
    />,
  )

  await screen.findByText('Restricted-Org Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('Work — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(restrictedPatches.length).toBe(1))
  expect(screen.queryByRole('button', { name: 'Confirm & widen' })).toBeNull()
})

test('Round 23 P1-1 & P1-2: stale catalog 409 guard, Refresh clears stale confirmation, and disabled Space enforcement persists graph narrowing', async () => {
  // P1-1: Three active graphs loaded; Third is archived/deleted before Save.
  // Dashboard sends allow_all_graphs_collapse=false, server returns 409, dashboard
  // refreshes catalog & surfaces error, then next Save requires All-graphs confirmation.
  let thirdActive = true
  const patchLog = []
  const { unmount: unmountP11 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          const activeIds = thirdActive ? ['g_default', 'g_work', 'g_third'] : ['g_default', 'g_work']
          const avail = activeIds.map((id) => ({
            graph_id: id,
            name: id === 'g_default' ? 'Default' : id === 'g_work' ? 'Work' : 'Third',
            kind: id === 'g_default' ? 'default' : 'custom',
            status: 'active',
          }))
          return {
            agents: [
              {
                agent_id: 'ca_r23_race',
                kind: 'oauth',
                label: 'Race Agent',
                org_id: 'org_solo',
                org_name: 'Solo Org',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_default: ['read'], g_work: ['read', 'write'] },
                },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
                all_graphs_equivalent_ids: activeIds,
                available_graphs: avail,
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r23_race' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          patchLog.push(body)
          if (!thirdActive && body.allow_all_graphs_collapse === false) {
            const err = new Error('Saving uniform permissions across every remaining active graph would convert this agent to All graphs (including future graphs).')
            err.status = 409
            throw err
          }
          return {
            agent: {
              agent_id: 'ca_r23_race',
              kind: 'oauth',
              label: 'Race Agent',
              org_id: 'org_solo',
              org_name: 'Solo Org',
              status: 'active',
              capabilities: body.capabilities,
              graph_scope: { mode: 'all' },
              space_enforcement_enabled: false,
              allow_all_graphs: true,
              all_graphs_equivalent_ids: ['g_default', 'g_work'],
            },
          }
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[
        { graph_id: 'g_default', name: 'Default', kind: 'default' },
        { graph_id: 'g_work', name: 'Work', kind: 'custom' },
        { graph_id: 'g_third', name: 'Third', kind: 'custom' },
      ]}
    />,
  )

  await screen.findByText('Race Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  // First verify Refresh clears an open non-All widening confirmation when Third disappears
  fireEvent.click(await screen.findByLabelText('Default — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(await screen.findByRole('button', { name: 'Confirm & widen' })).toBeTruthy()
  expect(screen.queryByText(/converts this agent to All graphs/i)).toBeNull()
  thirdActive = false
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Confirm & widen' })).toBeNull())

  // Now simulate stale catalog before refresh: restore thirdActive=true on load, then disappear before Save
  thirdActive = true
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh' }).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  thirdActive = false
  fireEvent.click(await screen.findByLabelText('Work — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(await screen.findByText(/convert this agent to All graphs/i)).toBeTruthy()
  expect(patchLog.length).toBe(1)
  expect(patchLog[0].allow_all_graphs_collapse).toBe(false)

  // After automatic refresh from 409, Save permissions now prompts All-graphs confirmation
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  const confirmAllBtn = await screen.findByRole('button', { name: 'Confirm & widen' })
  expect(screen.getByText(/converts this agent to All graphs/i)).toBeTruthy()
  fireEvent.click(confirmAllBtn)
  await waitFor(() => expect(patchLog.length).toBe(2))
  expect(patchLog[1].allow_all_graphs_collapse).toBeUndefined()
  unmountP11()

  // P1-2: Disabling Space enforcement with historical graph_scope.spaces MUST persist
  // graph-level Write removal cleanly via PATCH AND strip untouched sibling graph spaces
  // so uniform full-org collapse is still detected (never silently skipped).
  const spaceOffPatches = []
  const { unmount: unmountSpaceOff } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r23_space_off',
                kind: 'oauth',
                label: 'Historical Space Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_work: ['read', 'write'] },
                  spaces: {
                    g_work: { alpha: { actions: ['read', 'write'], allow_raw_sources: false } },
                  },
                },
                space_enforcement_enabled: false,
                allowed_spaces: null,
                allow_all_graphs: true,
                all_graphs_equivalent_ids: ['g_default', 'g_work'],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r23_space_off' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          spaceOffPatches.push(body)
          return {
            agent: {
              agent_id: 'ca_r23_space_off',
              kind: 'oauth',
              label: 'Historical Space Agent',
              org_id: 'org_team',
              org_name: 'Acme Team',
              status: 'active',
              capabilities: body.capabilities,
              graph_scope: body.graph_scope,
              space_enforcement_enabled: false,
              allowed_spaces: null,
              allow_all_graphs: true,
              all_graphs_equivalent_ids: ['g_default', 'g_work'],
            },
          }
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'owner', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[
        { graph_id: 'g_default', name: 'Default', kind: 'default' },
        { graph_id: 'g_work', name: 'Work', kind: 'custom' },
      ]}
    />,
  )

  await screen.findByText('Historical Space Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('Work — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(spaceOffPatches.length).toBe(1))
  expect(spaceOffPatches[0]).toEqual({
    capabilities: ['read'],
    graph_scope: { mode: 'selected', graphs: { g_work: ['read'] } },
    allow_all_graphs_collapse: false,
  })
  unmountSpaceOff()

  // Sibling graph retains untouched historical `spaces` while Space enforcement is OFF:
  // stripping historical spaces on hydration/clamping ensures uniform collapse still prompts.
  const spaceOffCollapsePatches = []
  render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r23_space_off_2g',
                kind: 'oauth',
                label: 'Two-Graph Historical Space Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_default: ['read'], g_work: ['read', 'write'] },
                  spaces: {
                    g_default: { alpha: { actions: ['read'], allow_raw_sources: false } },
                    g_work: { alpha: { actions: ['read', 'write'], allow_raw_sources: false } },
                  },
                },
                space_enforcement_enabled: false,
                allowed_spaces: null,
                allow_all_graphs: true,
                all_graphs_equivalent_ids: ['g_default', 'g_work'],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r23_space_off_2g' && opts?.method === 'PATCH') {
          spaceOffCollapsePatches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'owner', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[
        { graph_id: 'g_default', name: 'Default', kind: 'default' },
        { graph_id: 'g_work', name: 'Work', kind: 'custom' },
      ]}
    />,
  )

  await screen.findByText('Two-Graph Historical Space Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('Work — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(await screen.findByRole('button', { name: 'Confirm & widen' })).toBeTruthy()
  expect(screen.getByText(/converts this agent to All graphs/i)).toBeTruthy()
  expect(spaceOffCollapsePatches).toEqual([])
}, 15000)

test('Round 23 P2-1 & P2-2: secondary org renders server-identified graphs, restricted-org All adds sibling graph, and archived/deleted graphs reconcile cleanly', async () => {
  // P2-1a: Secondary org (no graphsByOrg) with mode='all' and 3 IDs in all_graphs_equivalent_ids
  // renders all 3 graph rows and preserves Read when switching to Selected graphs.
  const secAllPatches = []
  const { unmount: unmountSecAll } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r23_sec_all',
                kind: 'oauth',
                label: 'Secondary All Bot',
                org_id: 'org_sec',
                org_name: 'Secondary Org',
                status: 'active',
                capabilities: ['read'],
                graph_scope: { mode: 'all' },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
                all_graphs_equivalent_ids: ['g_s1', 'g_s2', 'g_s3'],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r23_sec_all' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          secAllPatches.push(body)
          return { agent: { agent_id: 'ca_r23_sec_all', kind: 'oauth', label: 'Secondary All Bot', org_id: 'org_sec', status: 'active', ...body } }
        }
        return {}
      }}
      teams={[
        { org_id: 'org_cur', name: 'Current Org', role: 'owner', tier: 'solo' },
        { org_id: 'org_sec', name: 'Secondary Org', role: 'owner', tier: 'solo' },
      ]}
      currentOrgId="org_cur"
      currentOrgGraphs={[{ graph_id: 'g_cur', name: 'Current' }]}
    />,
  )

  await screen.findByText('Secondary All Bot')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect(await screen.findByLabelText('g_s1 — Read')).toBeTruthy()
  expect(screen.getByLabelText('g_s2 — Read')).toBeTruthy()
  expect(screen.getByLabelText('g_s3 — Read')).toBeTruthy()
  fireEvent.click(screen.getByLabelText('All graphs'))
  expect(screen.getByLabelText('g_s1 — Read').checked).toBe(true)
  expect(screen.getByLabelText('g_s2 — Read').checked).toBe(true)
  expect(screen.getByLabelText('g_s3 — Read').checked).toBe(true)
  // Uncheck g_s3 so the edit narrows instead of collapsing back to All
  fireEvent.click(screen.getByLabelText('g_s3 — Read'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(secAllPatches.length).toBe(1))
  expect(secAllPatches[0].graph_scope.graphs).toEqual({ g_s1: ['read'], g_s2: ['read'] })
  unmountSecAll()

  // P2-1b: Secondary org with restricted third graph (all_graphs_equivalent_ids: null)
  // and allowed_graph_ids: ['g_a1', 'g_a2'] switching from selected g_a1 -> All graphs
  // prompts widening and adds g_a2 instead of silently closing unchanged.
  const secRestrictedPatches = []
  const { unmount: unmountSecRes } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r23_sec_res',
                kind: 'oauth',
                label: 'Secondary Restricted Bot',
                org_id: 'org_sec_res',
                org_name: 'Restricted Secondary',
                status: 'active',
                capabilities: ['read'],
                graph_scope: { mode: 'selected', graphs: { g_a1: ['read'] } },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
                allowed_graph_ids: ['g_a1', 'g_a2'],
                all_graphs_equivalent_ids: null,
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r23_sec_res' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          secRestrictedPatches.push(body)
          return { agent: { agent_id: 'ca_r23_sec_res', kind: 'oauth', label: 'Secondary Restricted Bot', org_id: 'org_sec_res', status: 'active', ...body } }
        }
        return {}
      }}
      teams={[
        { org_id: 'org_cur', name: 'Current Org', role: 'owner', tier: 'solo' },
        { org_id: 'org_sec_res', name: 'Restricted Secondary', role: 'owner', tier: 'solo' },
      ]}
      currentOrgId="org_cur"
      currentOrgGraphs={[{ graph_id: 'g_cur', name: 'Current' }]}
    />,
  )

  await screen.findByText('Secondary Restricted Bot')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect(await screen.findByLabelText('g_a2 — Read')).toBeTruthy()
  fireEvent.click(screen.getByLabelText('All graphs'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm & widen' }))
  await waitFor(() => expect(secRestrictedPatches.length).toBe(1))
  expect(secRestrictedPatches[0].graph_scope.graphs).toEqual({ g_a1: ['read'], g_a2: ['read'] })
  unmountSecRes()

  // P2-2: Archived and deleted third graph references are reconciled out before display,
  // classification (triggering All-graphs confirmation), and PATCH serialization.
  const reconciledPatches = []
  render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r23_reconcile',
                kind: 'oauth',
                label: 'Reconciled Agent',
                org_id: 'org_solo',
                org_name: 'Solo Org',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: {
                  mode: 'selected',
                  graphs: {
                    g_default: ['read'],
                    g_work: ['read', 'write'],
                    g_archived: ['read'],
                    g_deleted: ['read'],
                  },
                },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
                all_graphs_equivalent_ids: ['g_default', 'g_work'],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r23_reconcile' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          reconciledPatches.push(body)
          return {
            agent: {
              agent_id: 'ca_r23_reconcile',
              kind: 'oauth',
              label: 'Reconciled Agent',
              org_id: 'org_solo',
              org_name: 'Solo Org',
              status: 'active',
              capabilities: body.capabilities,
              graph_scope: { mode: 'all' },
              space_enforcement_enabled: false,
              allow_all_graphs: true,
              all_graphs_equivalent_ids: ['g_default', 'g_work'],
            },
          }
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[
        { graph_id: 'g_default', name: 'Default', kind: 'default', status: 'active' },
        { graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' },
        { graph_id: 'g_archived', name: 'Archived', kind: 'custom', status: 'archived' },
      ]}
    />,
  )

  await screen.findByText('Reconciled Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect(screen.queryByLabelText('Archived — Read')).toBeNull()
  expect(screen.queryByLabelText('g_deleted — Read')).toBeNull()
  fireEvent.click(await screen.findByLabelText('Work — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  const confirmReconciled = await screen.findByRole('button', { name: 'Confirm & widen' })
  expect(screen.getByText(/converts this agent to All graphs/i)).toBeTruthy()
  fireEvent.click(confirmReconciled)
  await waitFor(() => expect(reconciledPatches.length).toBe(1))
  expect(reconciledPatches[0]).toEqual({
    capabilities: ['read'],
    graph_scope: { mode: 'selected', graphs: { g_default: ['read'], g_work: ['read'] } },
  })
})

test('Round 24 P1-1, P2-1 & P2-2: last-graph archival disables All-graphs exit, deleted key read graph stays pruned, and shrinking catalog clears hidden filter', async () => {
  // P1-1: OAuth agent with All graphs + Space enforcement; work is archived on server while
  // parent currentOrgGraphs stays stale. After Refresh (available_graphs: [], allowed_graph_ids: [],
  // allowed_spaces: {}), All graphs toggle MUST disable and preserve the existing grant.
  let workArchived = false
  const p11Patches = []
  const { unmount: unmountP11 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r24_last_arch',
                kind: 'oauth',
                label: 'Last Space Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: { mode: 'all' },
                space_enforcement_enabled: true,
                allow_all_graphs: true,
                allowed_actions: ['read', 'write'],
                allowed_graph_ids: workArchived ? [] : ['g_work'],
                allowed_spaces: workArchived
                  ? {}
                  : { g_work: { alpha: { name: 'Alpha', actions: ['read', 'write'], allow_raw_sources: false } } },
                available_graphs: workArchived
                  ? []
                  : [{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r24_last_arch' && opts?.method === 'PATCH') {
          p11Patches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'admin', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }]}
    />,
  )

  await screen.findByText('Last Space Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  const allToggle = await screen.findByLabelText('All graphs')
  expect(allToggle.disabled).toBe(false)
  workArchived = true
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(screen.getByLabelText('All graphs').disabled).toBe(true))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(p11Patches).toEqual([])
  unmountP11()

  // P2-1: Secondary-org personal key bound to g_default with deleted secondary read graph
  // g_deleted still present in graph_scope (and even if stale in allowed_graph_ids) alongside
  // available_graphs: [g_default] MUST omit g_deleted from rows and PATCH payload.
  const keyPatches = []
  const { unmount: unmountKey } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r24_key',
                kind: 'api_key',
                label: 'Bound Key Secondary',
                org_id: 'org_sec',
                org_name: 'Secondary Org',
                status: 'active',
                capabilities: ['read', 'write', 'delete'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_default: ['read', 'write', 'delete'], g_deleted: ['read'] },
                },
                space_enforcement_enabled: false,
                allow_all_graphs: false,
                allowed_actions: ['read', 'write', 'delete'],
                allowed_graph_ids: ['g_default', 'g_deleted'],
                allowed_graph_actions: { g_default: ['read', 'write', 'delete'], g_deleted: ['read'] },
                available_graphs: [{ graph_id: 'g_default', name: 'Default', kind: 'default', status: 'active' }],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r24_key' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          keyPatches.push(body)
          return { agent: { agent_id: 'ca_r24_key', kind: 'api_key', label: 'Bound Key Secondary', org_id: 'org_sec', status: 'active', ...body } }
        }
        return {}
      }}
      teams={[
        { org_id: 'org_cur', name: 'Current Org', role: 'owner', tier: 'solo' },
        { org_id: 'org_sec', name: 'Secondary Org', role: 'owner', tier: 'solo' },
      ]}
      currentOrgId="org_cur"
      currentOrgGraphs={[{ graph_id: 'g_cur', name: 'Current' }]}
    />,
  )

  await screen.findByText('Bound Key Secondary')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect(await screen.findByLabelText('Default — Write')).toBeTruthy()
  expect(screen.queryByLabelText('g_deleted — Read')).toBeNull()
  fireEvent.click(screen.getByLabelText('Default — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(keyPatches.length).toBe(1))
  expect(keyPatches[0].graph_scope).toEqual({
    mode: 'selected',
    graphs: { g_default: ['read', 'delete'] },
  })
  unmountKey()

  // P2-2: 11 graphs -> search "Graph 10" -> Graph 10 removed & Refresh (10 graphs <= threshold)
  // hides search bar AND immediately clears hidden filter so Graphs 0..9 are visible.
  let graphCount = 11
  render(
    <ConnectedAgentsPanel
      api={async (path) => {
        if (path === '/v1/me/agents') {
          const avail = Array.from({ length: graphCount }, (_, i) => ({
            graph_id: `g_num_${i}`,
            name: `Graph ${i}`,
            kind: 'custom',
            status: 'active',
          }))
          return {
            agents: [
              {
                agent_id: 'ca_r24_filter',
                kind: 'oauth',
                label: 'Filter Shrink Agent',
                org_id: 'org_sec_many',
                org_name: 'Many Graphs Org',
                status: 'active',
                capabilities: ['read'],
                graph_scope: { mode: 'all' },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
                all_graphs_equivalent_ids: avail.map((g) => g.graph_id),
                available_graphs: avail,
              },
            ],
          }
        }
        return {}
      }}
      teams={[
        { org_id: 'org_cur', name: 'Current Org', role: 'owner', tier: 'solo' },
        { org_id: 'org_sec_many', name: 'Many Graphs Org', role: 'owner', tier: 'solo' },
      ]}
      currentOrgId="org_cur"
      currentOrgGraphs={[{ graph_id: 'g_cur', name: 'Current' }]}
    />,
  )

  await screen.findByText('Filter Shrink Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  const searchInput = await screen.findByLabelText('Filter graphs')
  fireEvent.change(searchInput, { target: { value: 'Graph 10' } })
  expect(screen.getByLabelText('Graph 10 — Read')).toBeTruthy()
  expect(screen.queryByLabelText('Graph 0 — Read')).toBeNull()

  graphCount = 10
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(screen.queryByLabelText('Filter graphs')).toBeNull())
  expect(screen.queryByText(/No graphs match your filter/i)).toBeNull()
  expect(screen.getByLabelText('Graph 0 — Read')).toBeTruthy()
  expect(screen.getByLabelText('Graph 9 — Read')).toBeTruthy()
})

test('Round 25 P1-1, P2-1 & P2-2: disjoint Space blocks All-graphs exit, Refresh rehydrates pristine draft & guards dirty draft, and All-graphs summary shows Space cap', async () => {
  // P1-1: Admin OAuth agent with Delete-only All graphs under Read-only Space ceiling (`work/alpha`)
  // MUST keep All graphs toggle disabled so unchecking cannot erase every capability.
  const p11Patches = []
  const { unmount: unmountP11 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r25_del_all',
                kind: 'oauth',
                label: 'Delete-Only All Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['delete'],
                graph_scope: { mode: 'all' },
                space_enforcement_enabled: true,
                allow_all_graphs: true,
                allowed_actions: ['read', 'write', 'delete', 'share_internal', 'share_external'],
                allowed_graph_ids: ['g_work'],
                allowed_spaces: {
                  g_work: { alpha: { name: 'Alpha', actions: ['read'], allow_raw_sources: false } },
                },
                available_graphs: [{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r25_del_all' && opts?.method === 'PATCH') {
          p11Patches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'admin', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }]}
    />,
  )

  await screen.findByText('Delete-Only All Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect((await screen.findByLabelText('All graphs')).disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(p11Patches).toEqual([])
  unmountP11()

  // P2-1: Refresh rehydrates pristine open draft when server grant changed, and flags
  // a conflict without allowing silent overwrite when the user already dirtied the draft.
  let serverCaps = ['read']
  const refreshPatches = []
  const { unmount: unmountRefresh } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r25_refresh',
                kind: 'oauth',
                label: 'Concurrent Refresh Agent',
                org_id: 'org_solo',
                org_name: 'Solo Org',
                status: 'active',
                capabilities: [...serverCaps],
                graph_scope: { mode: 'all' },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
                all_graphs_equivalent_ids: ['g_default'],
                available_graphs: [{ graph_id: 'g_default', name: 'Default', kind: 'default', status: 'active' }],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r25_refresh' && opts?.method === 'PATCH') {
          refreshPatches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[{ graph_id: 'g_default', name: 'Default', kind: 'default', status: 'active' }]}
    />,
  )

  await screen.findByText('Concurrent Refresh Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect((await screen.findByLabelText('All graphs — Write')).checked).toBe(false)
  // Server independently updates to ['read', 'write'] -> Refresh rehydrates pristine draft
  serverCaps = ['read', 'write']
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(screen.getByLabelText('All graphs — Write').checked).toBe(true))
  // Saving untouched editor performs ZERO PATCHes and closes editor
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(refreshPatches).toEqual([])
  expect(screen.queryByLabelText('All graphs — Write')).toBeNull()

  // Dirty draft variant: user checks Delete, server concurrently adds Share -> Refresh flags
  // conflict, disables Save, and Reload latest permissions restores server state.
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs — Delete'))
  expect(screen.getByLabelText('All graphs — Delete').checked).toBe(true)
  serverCaps = ['read']
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  expect(await screen.findByText(/Permissions changed elsewhere/i)).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Save permissions' }).disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Reload latest permissions' }))
  await waitFor(() => expect(screen.getByLabelText('All graphs — Write').checked).toBe(false))
  expect(screen.getByLabelText('All graphs — Delete').checked).toBe(false)
  expect(refreshPatches).toEqual([])
  unmountRefresh()

  // P2-2: All-graphs Read+Write agent under Read-only Space ceiling (`work/alpha`) MUST show
  // `Capped by your access` badge AND `(capped by your access)` in its summary line.
  render(
    <ConnectedAgentsPanel
      api={async (path) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r25_cap_summary',
                kind: 'oauth',
                label: 'Space Capped All Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: { mode: 'all' },
                space_enforcement_enabled: true,
                allow_all_graphs: true,
                allowed_actions: ['read', 'write', 'delete', 'share_internal', 'share_external'],
                allowed_graph_ids: ['g_work'],
                allowed_spaces: {
                  g_work: { alpha: { name: 'Alpha', actions: ['read'], allow_raw_sources: false } },
                },
                available_graphs: [{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }],
              },
            ],
          }
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'admin', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }]}
    />,
  )

  await screen.findByText('Space Capped All Agent')
  const row = screen.getByText('Space Capped All Agent').closest('li')
  expect(within(row).getByText('Capped by your access')).toBeTruthy()
  expect(within(row).getByText(/All graphs: Read, Write; Share off \(capped by your access\)\./)).toBeTruthy()
})

test('Round 26 P1-1, P2-1, P2-2 & P2-3: empty All-graphs save blocked, Refresh inherits new Space, Pause reconciles draft, and pending Refresh blocks Save', async () => {
  // P1-1: Selected Read agent on Space-enforced work/alpha (Read only) -> switch to All graphs,
  // uncheck Read, check Delete -> Save MUST be disabled with validation alert and send 0 PATCHes.
  const p11Patches = []
  const { unmount: unmountP11 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r26_empty_all',
                kind: 'oauth',
                label: 'Space Read Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_work: ['read'] },
                  spaces: { g_work: { alpha: { actions: ['read'], allow_raw_sources: false } } },
                },
                space_enforcement_enabled: true,
                allow_all_graphs: true,
                allowed_actions: ['read', 'write', 'delete', 'share_internal', 'share_external'],
                allowed_graph_ids: ['g_work'],
                allowed_spaces: {
                  g_work: { alpha: { name: 'Alpha', actions: ['read'], allow_raw_sources: false } },
                },
                available_graphs: [{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r26_empty_all' && opts?.method === 'PATCH') {
          p11Patches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'admin', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }]}
    />,
  )

  await screen.findByText('Space Read Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs'))
  fireEvent.click(await screen.findByLabelText('All graphs — Read'))
  fireEvent.click(await screen.findByLabelText('All graphs — Delete'))
  expect(await screen.findByText(/None of the selected permissions are permitted/i)).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Save permissions' }).disabled).toBe(true)
  expect(p11Patches).toEqual([])
  unmountP11()

  // P2-1: Selected graph-level Read (no explicit spaces) under Space enforcement -> new Space
  // `beta` granted before Refresh -> pristine draft inherits BOTH alpha & beta and Save sends 0 PATCHes.
  let includeBeta = false
  const p21Patches = []
  const { unmount: unmountP21 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          const allowedSpaces = {
            g_work: {
              alpha: { name: 'Alpha', actions: ['read'], allow_raw_sources: false },
              ...(includeBeta ? { beta: { name: 'Beta', actions: ['read'], allow_raw_sources: false } } : {}),
            },
          }
          return {
            agents: [
              {
                agent_id: 'ca_r26_inherit',
                kind: 'oauth',
                label: 'Inherited Space Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read'],
                graph_scope: { mode: 'selected', graphs: { g_work: ['read'] } },
                space_enforcement_enabled: true,
                allow_all_graphs: true,
                allowed_actions: ['read'],
                allowed_graph_ids: ['g_work'],
                allowed_spaces: allowedSpaces,
                available_graphs: [{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r26_inherit' && opts?.method === 'PATCH') {
          p21Patches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'admin', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }]}
    />,
  )

  await screen.findByText('Inherited Space Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  includeBeta = true
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh' }).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: 'Expand spaces for Work' }))
  expect(screen.getByLabelText('Work / Alpha — Read').checked).toBe(true)
  expect(screen.getByLabelText('Work / Beta — Read').checked).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(p21Patches).toEqual([])
  unmountP21()

  // P2-2: Pause returning newer server capabilities reconciles an open pristine draft so
  // Save does NOT overwrite Write back to Read only.
  const p22Patches = []
  const { unmount: unmountP22 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r26_pause',
                kind: 'oauth',
                label: 'Pause Reconcile Agent',
                org_id: 'org_solo',
                org_name: 'Solo Org',
                status: 'active',
                capabilities: ['read'],
                graph_scope: { mode: 'all' },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r26_pause' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          p22Patches.push(body)
          if (body.status === 'paused') {
            return {
              agent: {
                agent_id: 'ca_r26_pause',
                kind: 'oauth',
                label: 'Pause Reconcile Agent',
                org_id: 'org_solo',
                org_name: 'Solo Org',
                status: 'paused',
                capabilities: ['read', 'write'],
                graph_scope: { mode: 'all' },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
              },
            }
          }
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[{ graph_id: 'g_default', name: 'Default', kind: 'default' }]}
    />,
  )

  await screen.findByText('Pause Reconcile Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect((await screen.findByLabelText('All graphs — Write')).checked).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: 'Pause' }))
  await waitFor(() => expect(screen.getByLabelText('All graphs — Write').checked).toBe(true))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(p22Patches).toEqual([{ status: 'paused' }])
  unmountP22()

  // P2-3: Pending Refresh disables Save until reconciliation finishes, then flags the
  // dirty-draft conflict instead of overwriting concurrent server Delete.
  let listCalls = 0
  let resolveDelayedRefresh
  const p23Patches = []
  render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          listCalls += 1
          if (listCalls === 1) {
            return {
              agents: [
                {
                  agent_id: 'ca_r26_pending',
                  kind: 'oauth',
                  label: 'Pending Refresh Agent',
                  org_id: 'org_solo',
                  org_name: 'Solo Org',
                  status: 'active',
                  capabilities: ['read', 'write'],
                  graph_scope: { mode: 'all' },
                  space_enforcement_enabled: false,
                  allow_all_graphs: true,
                },
              ],
            }
          }
          return new Promise((resolve) => {
            resolveDelayedRefresh = () => resolve({
              agents: [
                {
                  agent_id: 'ca_r26_pending',
                  kind: 'oauth',
                  label: 'Pending Refresh Agent',
                  org_id: 'org_solo',
                  org_name: 'Solo Org',
                  status: 'active',
                  capabilities: ['read', 'write', 'delete'],
                  graph_scope: { mode: 'all' },
                  space_enforcement_enabled: false,
                  allow_all_graphs: true,
                },
              ],
            })
          })
        }
        if (path === '/v1/me/agents/ca_r26_pending' && opts?.method === 'PATCH') {
          p23Patches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[{ graph_id: 'g_default', name: 'Default', kind: 'default' }]}
    />,
  )

  await screen.findByText('Pending Refresh Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(typeof resolveDelayedRefresh).toBe('function'))
  const saveDuringRefresh = screen.getByRole('button', { name: 'Save permissions' })
  expect(saveDuringRefresh.disabled).toBe(true)
  fireEvent.click(saveDuringRefresh)
  expect(p23Patches).toEqual([])
  resolveDelayedRefresh()
  expect(await screen.findByText(/Permissions changed elsewhere/i)).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Save permissions' }).disabled).toBe(true)
  expect(p23Patches).toEqual([])
})

test('Round 27 P1-1, P2-1, P2-2 & P2-3: cross-agent Pause preserves Refresh, reverted draft rehydrates inherited Space, empty-catalog All-graphs blocked, and Profile focus keeps editor mounted', async () => {
  // P1-1: Open agent A (dirty Write unchecked) -> Refresh pending -> Pause agent B completes ->
  // Save on A stays disabled until Refresh resolves, then Refresh reconciles A (preserving B paused)
  // and flags the dirty-draft conflict so concurrent server Delete on A is never lost.
  let listCalls = 0
  let resolveRefresh
  const p11Patches = []
  const agentABase = {
    agent_id: 'ca_r27_a',
    kind: 'oauth',
    label: 'Agent A',
    org_id: 'org_solo',
    org_name: 'Solo Org',
    status: 'active',
    capabilities: ['read', 'write'],
    graph_scope: { mode: 'all' },
    space_enforcement_enabled: false,
    allow_all_graphs: true,
  }
  const agentBBase = {
    agent_id: 'ca_r27_b',
    kind: 'oauth',
    label: 'Agent B',
    org_id: 'org_solo',
    org_name: 'Solo Org',
    status: 'active',
    capabilities: ['read'],
    graph_scope: { mode: 'all' },
    space_enforcement_enabled: false,
    allow_all_graphs: true,
  }
  const { unmount: unmountP11 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          listCalls += 1
          if (listCalls === 1) return { agents: [agentABase, agentBBase] }
          return new Promise((resolve) => {
            resolveRefresh = () => resolve({
              agents: [
                { ...agentABase, capabilities: ['read', 'write', 'delete'] },
                { ...agentBBase, status: 'active' },
              ],
            })
          })
        }
        if (opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          p11Patches.push({ path, body })
          if (path === '/v1/me/agents/ca_r27_b') {
            return { agent: { ...agentBBase, status: 'paused' } }
          }
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[{ graph_id: 'g_default', name: 'Default', kind: 'default' }]}
    />,
  )

  await screen.findByText('Agent A')
  const rowA = screen.getByText('Agent A').closest('li')
  const rowB = screen.getByText('Agent B').closest('li')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await within(rowA).findByLabelText('All graphs — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(typeof resolveRefresh).toBe('function'))

  // Pausing B completes while Refresh is still pending -> B becomes Paused, Save on A stays disabled!
  fireEvent.click(within(rowB).getByRole('button', { name: 'Pause' }))
  await waitFor(() => expect(within(rowB).getByRole('button', { name: 'Resume' })).toBeTruthy())
  expect(within(rowA).getByRole('button', { name: 'Save permissions' }).disabled).toBe(true)

  // Refresh resolves -> A reconciles & shows conflict (0 PATCHes for A), while B stays Paused!
  resolveRefresh()
  expect(await within(rowA).findByText(/Permissions changed elsewhere/i)).toBeTruthy()
  expect(within(rowA).getByRole('button', { name: 'Save permissions' }).disabled).toBe(true)
  expect(within(rowB).getByRole('button', { name: 'Resume' })).toBeTruthy()
  expect(p11Patches.filter((p) => p.path === '/v1/me/agents/ca_r27_a')).toEqual([])
  unmountP11()

  // P2-1: Unchecking & rechecking Alpha Read restores baseline -> Refresh rehydrates newly
  // added inherited Space Beta and Save sends 0 PATCHes.
  let hasBeta = false
  const p21Patches = []
  const { unmount: unmountP21 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r27_revert',
                kind: 'oauth',
                label: 'Reverted Draft Agent',
                org_id: 'org_team',
                org_name: 'Acme Team',
                status: 'active',
                capabilities: ['read'],
                graph_scope: { mode: 'selected', graphs: { g_work: ['read'] } },
                space_enforcement_enabled: true,
                allow_all_graphs: true,
                allowed_actions: ['read'],
                allowed_graph_ids: ['g_work'],
                allowed_spaces: {
                  g_work: {
                    alpha: { name: 'Alpha', actions: ['read'], allow_raw_sources: false },
                    ...(hasBeta ? { beta: { name: 'Beta', actions: ['read'], allow_raw_sources: false } } : {}),
                  },
                },
                available_graphs: [{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r27_revert' && opts?.method === 'PATCH') {
          p21Patches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_team', name: 'Acme Team', role: 'admin', tier: 'team' }]}
      currentOrgId="org_team"
      currentOrgGraphs={[{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }]}
    />,
  )

  await screen.findByText('Reverted Draft Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Work' }))
  const alphaRead = screen.getByLabelText('Work / Alpha — Read')
  fireEvent.click(alphaRead)
  fireEvent.click(alphaRead)
  expect(alphaRead.checked).toBe(true)
  hasBeta = true
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(screen.getByLabelText('Work / Beta — Read').checked).toBe(true))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(p21Patches).toEqual([])
  unmountP21()

  // P2-2: Secondary org with Space enforcement ON and `available_graphs: []` (0 accessible Spaces)
  // selecting All graphs on a selected agent MUST disable Save with validation error & send 0 PATCHes.
  const p22Patches = []
  const { unmount: unmountP22 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r27_empty_cat',
                kind: 'oauth',
                label: 'Zero-Space Secondary Agent',
                org_id: 'org_sec',
                org_name: 'Secondary Org',
                status: 'active',
                capabilities: ['read'],
                graph_scope: { mode: 'selected', graphs: { g_gone: ['read'] } },
                space_enforcement_enabled: true,
                allow_all_graphs: true,
                allowed_actions: ['read'],
                allowed_graph_ids: [],
                allowed_spaces: {},
                available_graphs: [],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r27_empty_cat' && opts?.method === 'PATCH') {
          p22Patches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[
        { org_id: 'org_cur', name: 'Current Org', role: 'owner', tier: 'solo' },
        { org_id: 'org_sec', name: 'Secondary Org', role: 'admin', tier: 'team' },
      ]}
      currentOrgId="org_cur"
      currentOrgGraphs={[{ graph_id: 'g_cur', name: 'Current' }]}
    />,
  )

  await screen.findByText('Zero-Space Secondary Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs'))
  expect(await screen.findByText(/None of the selected permissions are permitted/i)).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Save permissions' }).disabled).toBe(true)
  expect(p22Patches).toEqual([])
  unmountP22()

  // P2-3: ProfileTab keeps ConnectedAgentsPanel mounted across identity loading/error/success
  // transitions (e.g. window-focus identity refresh) so open unsaved permission edits are never lost.
  const stableApi = vi.fn(async (path) => {
    if (path === '/v1/me/agents') {
      return {
        agents: [
          {
            agent_id: 'ca_r27_focus',
            kind: 'oauth',
            label: 'Focus Stable Agent',
            org_id: 'org_solo',
            org_name: 'Solo Org',
            status: 'active',
            capabilities: ['read', 'write'],
            graph_scope: { mode: 'all' },
          },
        ],
      }
    }
    return {}
  })
  const baseProfileProps = {
    onRetry: () => {},
    onUnlink: () => {},
    unlinkBusy: false,
    onAddOAuth: () => {},
    onAddEmail: () => {},
    addBusy: false,
    addError: '',
    onResend: () => {},
    resendBusy: false,
    connectedAgentsProps: {
      api: stableApi,
      currentOrgId: 'org_solo',
      teams: [{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }],
      currentOrgGraphs: [{ graph_id: 'g_default', name: 'Default', kind: 'default' }],
    },
  }
  const populatedInv = {
    methods: [{ id: 'id_1', provider: 'email', provider_id: 'u1', login: 'alice@acme.co' }],
    login_methods: 1,
    email_confirmed_at: '2026-12-01T00:00:00Z',
    linking_available: true,
  }
  const { rerender } = render(
    <ProfileTab {...baseProfileProps} inv={populatedInv} loading={false} error="" />,
  )

  await screen.findByText('Focus Stable Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  const focusWrite = await screen.findByLabelText('All graphs — Write')
  expect(focusWrite.checked).toBe(true)
  fireEvent.click(focusWrite)
  expect(focusWrite.checked).toBe(false)

  // Simulate window-focus identity refresh: loading=true -> error -> populated
  rerender(<ProfileTab {...baseProfileProps} inv={populatedInv} loading={true} error="" />)
  expect(screen.getByLabelText('All graphs — Write').checked).toBe(false)
  rerender(<ProfileTab {...baseProfileProps} inv={null} loading={false} error="Temporary outage" />)
  expect(screen.getByLabelText('All graphs — Write').checked).toBe(false)
  rerender(<ProfileTab {...baseProfileProps} inv={populatedInv} loading={false} error="" />)
  expect(screen.getByLabelText('All graphs — Write').checked).toBe(false)
}, 15000)

test('Round 28 P1-1, P1-2, P1-3 & P2-1: delayed Pause keeps newer conflict, restored graph flags dirty conflict, Space save skips untouched rows, and narrowed API key disables Write immediately', async () => {
  // P1-1: Open OAuth agent (Read/Write/Delete) -> uncheck Write -> click Pause (server commits
  // paused with stale Read/Write/Delete, delivery delayed) -> another session removes Delete ->
  // Refresh shows conflict -> delayed Pause arrives -> conflict MUST remain and Save MUST stay disabled.
  let resolveDelayedPause
  let p11ListCalls = 0
  const p11SavePatches = []
  const p11Base = {
    agent_id: 'ca_r28_p11',
    kind: 'oauth',
    label: 'Delayed Pause Agent',
    org_id: 'org_solo',
    org_name: 'Solo Org',
    status: 'active',
    capabilities: ['read', 'write', 'delete'],
    graph_scope: { mode: 'all' },
    space_enforcement_enabled: false,
    allow_all_graphs: true,
  }
  const { unmount: unmountP11 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          p11ListCalls += 1
          if (p11ListCalls === 1) return { agents: [p11Base] }
          return {
            agents: [{ ...p11Base, status: 'paused', capabilities: ['read', 'write'] }],
          }
        }
        if (path === '/v1/me/agents/ca_r28_p11' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          if (body.status === 'paused' && Object.keys(body).length === 1) {
            return new Promise((resolve) => {
              resolveDelayedPause = () => resolve({
                agent: { ...p11Base, status: 'paused', capabilities: ['read', 'write', 'delete'] },
              })
            })
          }
          p11SavePatches.push(body)
          return { agent: { ...p11Base, ...body } }
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[{ graph_id: 'g_default', name: 'Default', kind: 'default' }]}
    />,
  )

  await screen.findByText('Delayed Pause Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Pause' }))
  await waitFor(() => expect(typeof resolveDelayedPause).toBe('function'))

  // Newer Refresh observes paused + Delete removed -> flags dirty-draft conflict
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  expect(await screen.findByText(/Permissions changed elsewhere/i)).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Saving…' }).disabled).toBe(true)

  // Delayed Pause response arrives carrying stale Read/Write/Delete -> MUST NOT clear conflict!
  resolveDelayedPause()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Save permissions' })).toBeTruthy())
  expect(screen.getByRole('button', { name: 'Resume' })).toBeTruthy()
  expect(screen.getByText(/Permissions changed elsewhere/i)).toBeTruthy()
  const saveBtn = screen.getByRole('button', { name: 'Save permissions' })
  expect(saveBtn.disabled).toBe(true)
  fireEvent.click(saveBtn)
  expect(p11SavePatches).toEqual([])
  unmountP11()

  // P1-2: Selected grant has Default (Read/Write) + Work (Read); Work is archived when editor
  // opens -> user unchecks Default Write -> Work is restored -> Refresh MUST flag conflict instead
  // of silently letting Save drop Work's existing Read grant.
  let workRestored = false
  const p12Patches = []
  const { unmount: unmountP12 } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          return {
            agents: [
              {
                agent_id: 'ca_r28_p12',
                kind: 'oauth',
                label: 'Restored Graph Agent',
                org_id: 'org_solo',
                org_name: 'Solo Org',
                status: 'active',
                capabilities: ['read', 'write'],
                graph_scope: {
                  mode: 'selected',
                  graphs: { g_default: ['read', 'write'], g_work: ['read'] },
                },
                space_enforcement_enabled: false,
                allow_all_graphs: true,
                available_graphs: workRestored
                  ? [
                    { graph_id: 'g_default', name: 'Default', kind: 'default', status: 'active' },
                    { graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' },
                  ]
                  : [
                    { graph_id: 'g_default', name: 'Default', kind: 'default', status: 'active' },
                  ],
              },
            ],
          }
        }
        if (path === '/v1/me/agents/ca_r28_p12' && opts?.method === 'PATCH') {
          p12Patches.push(JSON.parse(opts.body))
          return {}
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[{ graph_id: 'g_default', name: 'Default', kind: 'default', status: 'active' }]}
    />,
  )

  await screen.findByText('Restored Graph Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('Default — Write'))
  workRestored = true
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  expect(await screen.findByText(/Permissions changed elsewhere/i)).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Save permissions' }).disabled).toBe(true)
  expect(p12Patches).toEqual([])
  // Reloading latest permissions restores Work — Read checked cleanly.
  fireEvent.click(screen.getByRole('button', { name: 'Reload latest permissions' }))
  expect((await screen.findByLabelText('Work — Read')).checked).toBe(true)
  expect(screen.getByLabelText('Default — Write').checked).toBe(true)
  unmountP12()

  // P1-3: PeopleGroupsMatrixPanel with Alpha & Beta both Read/Write -> uncheck Alpha Write ->
  // concurrent admin removes Beta Write on backing store -> Save Space permissions MUST send
  // PATCH ONLY for Alpha, NEVER for untouched Beta, and reload shows Beta Write unchecked.
  const spaceGrantsStore = {
    sg_alpha: {
      grant_id: 'sg_alpha',
      principal_type: 'group',
      principal_id: 'grp_eng',
      scope_id: 'alpha',
      graph_id: 'g_main',
      status: 'active',
      can_read: true,
      can_write: true,
      can_delete: false,
      can_share_internal: false,
      can_share_external: false,
      allow_raw_sources: false,
    },
    sg_beta: {
      grant_id: 'sg_beta',
      principal_type: 'group',
      principal_id: 'grp_eng',
      scope_id: 'beta',
      graph_id: 'g_main',
      status: 'active',
      can_read: true,
      can_write: true,
      can_delete: false,
      can_share_internal: false,
      can_share_external: false,
      allow_raw_sources: false,
    },
  }
  const spaceMutations = []
  const { unmount: unmountP13 } = render(
    <PeopleGroupsMatrixPanel
      permRequest={async (path, opts = {}) => {
        const method = opts.method || 'GET'
        if (path.startsWith('/v1/permissions/groups')) {
          return { groups: [{ group_id: 'grp_eng', name: 'Engineering', member_count: 1 }] }
        }
        if (path.startsWith('/v1/permissions/space-grants') && method === 'GET') {
          return { grants: Object.values(spaceGrantsStore).map((g) => ({ ...g })) }
        }
        if (path.startsWith('/v1/permissions/space-grants/') && method === 'PATCH') {
          const gid = path.split('/v1/permissions/space-grants/')[1].split('?')[0]
          const body = JSON.parse(opts.body)
          spaceMutations.push({ method, grantId: gid, body })
          spaceGrantsStore[gid] = { ...spaceGrantsStore[gid], ...body }
          return spaceGrantsStore[gid]
        }
        spaceMutations.push({ method, path, body: opts.body ? JSON.parse(opts.body) : null })
        return { ok: true }
      }}
      orgId="org_team"
      graphs={[{ graph_id: 'g_main', kind: 'default', name: 'Main' }]}
      graphsStatus="ok"
      members={[]}
      spaces={[
        { scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' },
        { scope_id: 'beta', name: 'Beta', preset: 'team_scoped' },
      ]}
    />,
  )

  fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Main' }))
  const alphaWrite = await screen.findByLabelText('Main / Alpha — Write')
  const betaWrite = screen.getByLabelText('Main / Beta — Write')
  expect(alphaWrite.checked).toBe(true)
  expect(betaWrite.checked).toBe(true)

  // Local admin unchecks Alpha Write; concurrent admin removes Beta Write on server.
  fireEvent.click(alphaWrite)
  expect(alphaWrite.checked).toBe(false)
  spaceGrantsStore.sg_beta.can_write = false

  fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))
  expect(await screen.findByText(/Saved Space permissions for/i)).toBeTruthy()
  expect(spaceMutations).toHaveLength(1)
  expect(spaceMutations[0].grantId).toBe('sg_alpha')
  expect(spaceMutations[0].body.can_write).toBe(false)
  expect(spaceGrantsStore.sg_beta.can_write).toBe(false)
  await waitFor(() => expect(screen.getByLabelText('Main / Beta — Write').checked).toBe(false))
  unmountP13()

  // P2-1 (UI): Narrowing a Work-bound personal API key from Read/Write/Delete to Read applies the
  // PATCH response's committed narrowed ceiling so reopening the editor immediately disables Write/Delete.
  const keyBase = {
    agent_id: 'ca_r28_key',
    kind: 'api_key',
    label: 'Work RW Key',
    org_id: 'org_solo',
    org_name: 'Solo Org',
    status: 'active',
    capabilities: ['read', 'write', 'delete'],
    graph_scope: { mode: 'selected', graphs: { g_work: ['read', 'write', 'delete'] } },
    space_enforcement_enabled: false,
    allow_all_graphs: false,
    allowed_actions: ['read', 'write', 'delete'],
    allowed_graph_ids: ['g_work'],
    allowed_graph_actions: { g_work: ['read', 'write', 'delete'] },
    available_graphs: [{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }],
  }
  render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') return { agents: [keyBase] }
        if (path === '/v1/me/agents/ca_r28_key' && opts?.method === 'PATCH') {
          return {
            agent: {
              ...keyBase,
              capabilities: ['read'],
              graph_scope: { mode: 'selected', graphs: { g_work: ['read'] } },
              allowed_actions: ['read'],
              allowed_graph_actions: { g_work: ['read'] },
            },
          }
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[{ graph_id: 'g_work', name: 'Work', kind: 'custom', status: 'active' }]}
    />,
  )

  await screen.findByText('Work RW Key')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('Work — Write'))
  fireEvent.click(screen.getByLabelText('Work — Delete'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  expect(await screen.findByText(/Updated permissions for Work RW Key/i)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect((await screen.findByLabelText('Work — Read')).disabled).toBe(false)
  expect(screen.getByLabelText('Work — Write').disabled).toBe(true)
  expect(screen.getByLabelText('Work — Delete').disabled).toBe(true)
}, 15000)

test('Round 29 P1-1, P1-2 & P2-1: overlapping Refresh preserves Save and Revoke, multi-grant Space edit updates all active rows, and untouched all-false grant is not deleted', async () => {
  // P1-1 (Save + overlapping Refresh): Save starts -> Refresh starts (reads stale R/W/D) ->
  // Save finishes (R/D) -> reopen editor (Write unchecked) -> stale Refresh finishes ->
  // Write MUST remain unchecked so unchecking Delete sends ["read"], NEVER ["read", "write"].
  let resolveFirstPatch
  let resolveOverlapRefresh
  let listCalls = 0
  const savePatches = []
  const baseAgent = {
    agent_id: 'ca_r29_save',
    kind: 'oauth',
    label: 'Overlap Save Agent',
    org_id: 'org_solo',
    org_name: 'Solo Org',
    status: 'active',
    capabilities: ['read', 'write', 'delete'],
    graph_scope: { mode: 'all' },
    space_enforcement_enabled: false,
    allow_all_graphs: true,
  }
  const { unmount: unmountSave } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          listCalls += 1
          if (listCalls === 1) return { agents: [baseAgent] }
          return new Promise((resolve) => {
            resolveOverlapRefresh = () => resolve({ agents: [baseAgent] })
          })
        }
        if (path === '/v1/me/agents/ca_r29_save' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          savePatches.push(body)
          if (savePatches.length === 1) {
            return new Promise((resolve) => {
              resolveFirstPatch = () => resolve({
                agent: { ...baseAgent, capabilities: body.capabilities },
              })
            })
          }
          return { agent: { ...baseAgent, capabilities: body.capabilities } }
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[{ graph_id: 'g_default', name: 'Default', kind: 'default' }]}
    />,
  )

  await screen.findByText('Overlap Save Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(typeof resolveFirstPatch).toBe('function'))

  // Start overlapping Refresh while PATCH is still in flight
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(typeof resolveOverlapRefresh).toBe('function'))

  // Deliver PATCH (Write removed), reopen editor, then deliver stale Refresh
  resolveFirstPatch()
  expect(await screen.findByText(/Updated permissions for Overlap Save Agent/i)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect((await screen.findByLabelText('All graphs — Write')).checked).toBe(false)

  resolveOverlapRefresh()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh' }).disabled).toBe(false))
  expect(screen.getByLabelText('All graphs — Write').checked).toBe(false)

  // Uncheck Delete and save: MUST send ["read"], NEVER restoring Write!
  fireEvent.click(screen.getByLabelText('All graphs — Delete'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(savePatches).toHaveLength(2))
  expect(savePatches[0]).toEqual({ capabilities: ['read', 'delete'] })
  expect(savePatches[1]).toEqual({ capabilities: ['read'] })
  unmountSave()

  // P1-1 (Revoke + overlapping Refresh): Revoke starts -> Refresh starts (returns active row) ->
  // Revoke finishes -> overlapping Refresh finishes -> revoked agent MUST NOT reappear.
  let resolveRevoke
  let resolveRevokeRefresh
  let revListCalls = 0
  const revAgent = { ...baseAgent, agent_id: 'ca_r29_rev', label: 'Overlap Revoke Agent' }
  const { unmount: unmountRev } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          revListCalls += 1
          if (revListCalls === 1) return { agents: [revAgent] }
          return new Promise((resolve) => {
            resolveRevokeRefresh = () => resolve({ agents: [revAgent] })
          })
        }
        if (path === '/v1/me/agents/ca_r29_rev' && opts?.method === 'DELETE') {
          return new Promise((resolve) => {
            resolveRevoke = () => resolve({ ok: true })
          })
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[{ graph_id: 'g_default', name: 'Default', kind: 'default' }]}
    />,
  )

  await screen.findByText('Overlap Revoke Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Revoke' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm revoke' }))
  await waitFor(() => expect(typeof resolveRevoke).toBe('function'))
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(typeof resolveRevokeRefresh).toBe('function'))

  resolveRevoke()
  expect(await screen.findByText(/Revoked Overlap Revoke Agent/i)).toBeTruthy()
  resolveRevokeRefresh()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh' }).disabled).toBe(false))
  expect(screen.queryByText('Overlap Revoke Agent')).toBeNull()
  unmountRev()

  // P1-2 + P2-1: PeopleGroupsMatrixPanel with two overlapping active grants (preset + jit)
  // on Alpha (both R+W) and an untouched all-false grant on Beta.
  // Unchecking Alpha Write while another admin enables Beta Read on the backing store MUST:
  //   (1) PATCH BOTH Alpha grants to can_write: false (so effective union drops Write), and
  //   (2) Send ZERO PATCH/DELETE calls for untouched all-false Beta, preserving Beta's concurrent Read!
  const grantsStore = {
    sg_alpha_preset: {
      grant_id: 'sg_alpha_preset',
      principal_type: 'group',
      principal_id: 'grp_eng',
      scope_id: 'alpha',
      graph_id: 'g_main',
      grant_source: 'preset',
      status: 'active',
      can_read: true,
      can_write: true,
      can_delete: false,
      can_share_internal: false,
      can_share_external: false,
      allow_raw_sources: false,
    },
    sg_alpha_jit: {
      grant_id: 'sg_alpha_jit',
      principal_type: 'group',
      principal_id: 'grp_eng',
      scope_id: 'alpha',
      graph_id: 'g_main',
      grant_source: 'jit',
      status: 'active',
      can_read: true,
      can_write: true,
      can_delete: false,
      can_share_internal: false,
      can_share_external: false,
      allow_raw_sources: false,
    },
    sg_beta_empty: {
      grant_id: 'sg_beta_empty',
      principal_type: 'group',
      principal_id: 'grp_eng',
      scope_id: 'beta',
      graph_id: 'g_main',
      status: 'active',
      can_read: false,
      can_write: false,
      can_delete: false,
      can_share_internal: false,
      can_share_external: false,
      allow_raw_sources: false,
    },
  }
  const spaceReqs = []
  render(
    <PeopleGroupsMatrixPanel
      permRequest={async (path, opts = {}) => {
        const method = opts.method || 'GET'
        if (path.startsWith('/v1/permissions/groups')) {
          return { groups: [{ group_id: 'grp_eng', name: 'Engineering', member_count: 1 }] }
        }
        if (path.startsWith('/v1/permissions/space-grants') && method === 'GET') {
          return { grants: Object.values(grantsStore).map((g) => ({ ...g })) }
        }
        if (path.startsWith('/v1/permissions/space-grants/') && method === 'PATCH') {
          const gid = path.split('/v1/permissions/space-grants/')[1].split('?')[0]
          const body = JSON.parse(opts.body)
          spaceReqs.push({ method, grantId: gid, body })
          grantsStore[gid] = { ...grantsStore[gid], ...body }
          return grantsStore[gid]
        }
        if (path.startsWith('/v1/permissions/space-grants/') && method === 'DELETE') {
          const gid = path.split('/v1/permissions/space-grants/')[1].split('?')[0]
          spaceReqs.push({ method, grantId: gid })
          delete grantsStore[gid]
          return { revoked: true }
        }
        spaceReqs.push({ method, path, body: opts.body ? JSON.parse(opts.body) : null })
        return { ok: true }
      }}
      orgId="org_team"
      graphs={[{ graph_id: 'g_main', kind: 'default', name: 'Main' }]}
      graphsStatus="ok"
      members={[]}
      spaces={[
        { scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' },
        { scope_id: 'beta', name: 'Beta', preset: 'team_scoped' },
      ]}
    />,
  )

  fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Main' }))
  const alphaWrite = await screen.findByLabelText('Main / Alpha — Write')
  expect(alphaWrite.checked).toBe(true)
  expect(screen.getByLabelText('Main / Beta — Read').checked).toBe(false)

  // Local admin unchecks Alpha Write; concurrent admin enables Beta Read on server.
  fireEvent.click(alphaWrite)
  grantsStore.sg_beta_empty.can_read = true

  fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))
  expect(await screen.findByText(/Saved Space permissions for/i)).toBeTruthy()
  expect(spaceReqs.map((r) => `${r.method}:${r.grantId}`).sort()).toEqual([
    'PATCH:sg_alpha_jit',
    'PATCH:sg_alpha_preset',
  ])
  expect(grantsStore.sg_alpha_preset.can_write).toBe(false)
  expect(grantsStore.sg_alpha_jit.can_write).toBe(false)
  expect(grantsStore.sg_beta_empty.can_read).toBe(true)
  await waitFor(() => expect(screen.getByLabelText('Main / Beta — Read').checked).toBe(true))
  expect(screen.getByLabelText('Main / Alpha — Write').checked).toBe(false)
}, 15000)

test('Round 30 P1-1 & P1-2: adding Space permission preserves JIT lifetime regardless of row order, and failed post-Save reconciliation retains committed state and blocks stale edits', async () => {
  // P1-1: Test BOTH grant orderings ([preset, jit] and [jit, preset]) when permanent preset has Read
  // and expiring JIT has Read + Write. Enabling Delete MUST patch ONLY the permanent preset with
  // { can_read: true, can_write: false, can_delete: true } — never making temporary Write permanent!
  for (const reversed of [false, true]) {
    const presetGrant = {
      grant_id: 'sg_perm_preset',
      principal_type: 'group',
      principal_id: 'grp_eng',
      scope_id: 'alpha',
      graph_id: 'g_main',
      grant_source: 'preset',
      expires_at: null,
      status: 'active',
      can_read: true,
      can_write: false,
      can_delete: false,
      can_share_internal: false,
      can_share_external: false,
      allow_raw_sources: false,
    }
    const jitGrant = {
      grant_id: 'sg_temp_jit',
      principal_type: 'group',
      principal_id: 'grp_eng',
      scope_id: 'alpha',
      graph_id: 'g_main',
      grant_source: 'jit',
      expires_at: new Date(Date.now() + 3600_000).toISOString(),
      status: 'active',
      can_read: true,
      can_write: true,
      can_delete: false,
      can_share_internal: false,
      can_share_external: false,
      allow_raw_sources: false,
    }
    const store = reversed ? [jitGrant, presetGrant] : [presetGrant, jitGrant]
    const reqs = []
    const { unmount } = render(
      <PeopleGroupsMatrixPanel
        permRequest={async (path, opts = {}) => {
          const method = opts.method || 'GET'
          if (path.startsWith('/v1/permissions/groups')) {
            return { groups: [{ group_id: 'grp_eng', name: 'Engineering', member_count: 1 }] }
          }
          if (path.startsWith('/v1/permissions/space-grants') && method === 'GET') {
            return { grants: store.map((g) => ({ ...g })) }
          }
          if (path.startsWith('/v1/permissions/space-grants/') && method === 'PATCH') {
            const gid = path.split('/v1/permissions/space-grants/')[1].split('?')[0]
            const body = JSON.parse(opts.body)
            reqs.push({ method, grantId: gid, body })
            const target = store.find((g) => g.grant_id === gid)
            Object.assign(target, body)
            return { ...target }
          }
          reqs.push({ method, path })
          return { ok: true }
        }}
        orgId="org_team"
        graphs={[{ graph_id: 'g_main', kind: 'default', name: 'Main' }]}
        graphsStatus="ok"
        members={[]}
        spaces={[{ scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' }]}
      />,
    )

    fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Main' }))
    expect((await screen.findByLabelText('Main / Alpha — Read')).checked).toBe(true)
    expect(screen.getByLabelText('Main / Alpha — Write').checked).toBe(true)
    const alphaDelete = screen.getByLabelText('Main / Alpha — Delete')
    expect(alphaDelete.checked).toBe(false)
    fireEvent.click(alphaDelete)
    fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))
    expect(await screen.findByText(/Saved Space permissions for/i)).toBeTruthy()

    expect(reqs).toHaveLength(1)
    expect(reqs[0].grantId).toBe('sg_perm_preset')
    expect(reqs[0].body.can_read).toBe(true)
    expect(reqs[0].body.can_write).toBe(false)
    expect(reqs[0].body.can_delete).toBe(true)
    // After JIT expires, only permanent preset remains -> Read + Delete (Write is NOT permanent!)
    expect(presetGrant.can_write).toBe(false)
    expect(presetGrant.can_delete).toBe(true)
    expect(jitGrant.can_write).toBe(true)
    unmount()
  }

  // P1-2: Save starts (unchecks Write, held) -> Refresh starts and resolves BEFORE Save with stale
  // R/W/D -> Save resolves with R/D -> automatic follow-up Refresh fails with HTTP 503 ->
  // UI MUST retain committed R/D AND disable Edit permissions until a subsequent Refresh succeeds!
  let resolveHeldPatch
  let listCount = 0
  let failFollowup = true
  const patches = []
  const r30Agent = {
    agent_id: 'ca_r30_reconcile',
    kind: 'oauth',
    label: 'Reconcile Guard Agent',
    org_id: 'org_solo',
    org_name: 'Solo Org',
    status: 'active',
    capabilities: ['read', 'write', 'delete'],
    graph_scope: { mode: 'all' },
    space_enforcement_enabled: false,
    allow_all_graphs: true,
  }
  render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          listCount += 1
          if (listCount <= 2) return { agents: [r30Agent] }
          if (failFollowup) {
            const err = new Error('Control plane unavailable (503)')
            err.status = 503
            throw err
          }
          return { agents: [{ ...r30Agent, capabilities: ['read', 'delete'] }] }
        }
        if (path === '/v1/me/agents/ca_r30_reconcile' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          patches.push(body)
          if (patches.length === 1) {
            return new Promise((resolve) => {
              resolveHeldPatch = () => resolve({
                agent: { ...r30Agent, capabilities: body.capabilities },
              })
            })
          }
          return { agent: { ...r30Agent, capabilities: body.capabilities } }
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[{ graph_id: 'g_default', name: 'Default', kind: 'default' }]}
    />,
  )

  await screen.findByText('Reconcile Guard Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(typeof resolveHeldPatch).toBe('function'))

  // Overlapping Refresh completes BEFORE Save with stale Read/Write/Delete
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(listCount).toBe(2))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh' }).disabled).toBe(false))

  // Save resolves with Read + Delete; follow-up reconciliation Refresh fails with 503
  resolveHeldPatch()
  expect(await screen.findByText(/Control plane unavailable \(503\)/i)).toBeTruthy()
  expect(await screen.findByText(/Could not reconcile latest permissions after refresh/i)).toBeTruthy()
  // Committed Read + Delete retained in summary AND Edit permissions blocked pending reconciliation
  expect(screen.getByText(/All graphs: Read, Delete\./i)).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Edit permissions' }).disabled).toBe(true)

  // Recovery: user clicks Refresh after control plane recovers -> guard clears & next edit sends ["read"]
  failFollowup = false
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Edit permissions' }).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect((await screen.findByLabelText('All graphs — Write')).checked).toBe(false)
  fireEvent.click(screen.getByLabelText('All graphs — Delete'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(patches).toHaveLength(2))
  expect(patches[0]).toEqual({ capabilities: ['read', 'delete'] })
  expect(patches[1]).toEqual({ capabilities: ['read'] })
}, 15000)

test('Round 31 P1-1 & P2-1: failed post-Resume reconciliation retains committed Active status and blocks contradictory toggles, and Space grant expiring mid-edit aborts save and reloads', async () => {
  // P1-1: Seed paused OAuth agent -> click Resume (held) -> Refresh returns stale paused ->
  // Resume resolves active -> follow-up reconciliation GET fails 503 ->
  // row MUST reflect committed Active status (not Paused), disable Pause/Resume & Edit until
  // a subsequent Refresh succeeds, and NEVER emit a contradictory Resume PATCH!
  let resolveHeldResume
  let r31ListCount = 0
  let r31FailFollowup = true
  const statusPatches = []
  const pausedAgent = {
    agent_id: 'ca_r31_resume',
    kind: 'oauth',
    label: 'Resume Reconcile Agent',
    org_id: 'org_solo',
    org_name: 'Solo Org',
    status: 'paused',
    capabilities: ['read', 'write'],
    graph_scope: { mode: 'all' },
    space_enforcement_enabled: false,
    allow_all_graphs: true,
  }
  const { unmount: unmountResume } = render(
    <ConnectedAgentsPanel
      api={async (path, opts) => {
        if (path === '/v1/me/agents') {
          r31ListCount += 1
          if (r31ListCount <= 2) return { agents: [pausedAgent] }
          if (r31FailFollowup) {
            const err = new Error('Control plane unavailable (503)')
            err.status = 503
            throw err
          }
          return { agents: [{ ...pausedAgent, status: 'active' }] }
        }
        if (path === '/v1/me/agents/ca_r31_resume' && opts?.method === 'PATCH') {
          const body = JSON.parse(opts.body)
          statusPatches.push(body)
          return new Promise((resolve) => {
            resolveHeldResume = () => resolve({
              agent: { ...pausedAgent, status: body.status },
            })
          })
        }
        return {}
      }}
      teams={[{ org_id: 'org_solo', name: 'Solo Org', role: 'owner', tier: 'solo' }]}
      currentOrgId="org_solo"
      currentOrgGraphs={[{ graph_id: 'g_default', name: 'Default', kind: 'default' }]}
    />,
  )

  await screen.findByText('Resume Reconcile Agent')
  fireEvent.click(screen.getByRole('button', { name: 'Resume' }))
  await waitFor(() => expect(typeof resolveHeldResume).toBe('function'))

  // Overlapping Refresh completes BEFORE Resume with stale Paused snapshot
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(r31ListCount).toBe(2))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh' }).disabled).toBe(false))

  // Resume succeeds (active), then follow-up reconciliation Refresh fails with 503
  resolveHeldResume()
  expect(await screen.findByText(/Control plane unavailable \(503\)/i)).toBeTruthy()
  expect(await screen.findByText(/Could not reconcile latest permissions after refresh/i)).toBeTruthy()
  // Row reflects committed Active status (button is Pause, NOT Resume) AND is disabled pending reconciliation!
  expect(screen.queryByRole('button', { name: 'Resume' })).toBeNull()
  const pauseBtn = screen.getByRole('button', { name: 'Pause' })
  expect(pauseBtn.disabled).toBe(true)
  expect(screen.getByRole('button', { name: 'Edit permissions' }).disabled).toBe(true)
  expect(statusPatches).toEqual([{ status: 'active' }])

  // Subsequent successful Refresh clears unreconciled guard and re-enables Pause & Edit
  r31FailFollowup = false
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Pause' }).disabled).toBe(false))
  expect(screen.getByRole('button', { name: 'Edit permissions' }).disabled).toBe(false)
  unmountResume()

  // P2-1: Group has a temporary Read grant expiring mid-edit. Using deterministic Date.now spy:
  // grant is live at load (t=1000, expires at t=2000), clock advances past expiry (t=3000) before
  // Save -> Save MUST send 0 PATCHes, surface an expiry reload error (NOT fake "Saved"), and
  // reload the matrix with Read & Delete unchecked!
  let fakeNow = Date.parse('2026-12-30T12:00:00.000Z')
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => fakeNow)
  try {
    const expiringGrant = {
      grant_id: 'sg_expiring_jit',
      principal_type: 'group',
      principal_id: 'grp_eng',
      scope_id: 'alpha',
      graph_id: 'g_main',
      grant_source: 'jit',
      expires_at: '2026-12-30T12:00:01.000Z',
      status: 'active',
      can_read: true,
      can_write: false,
      can_delete: false,
      can_share_internal: false,
      can_share_external: false,
      allow_raw_sources: false,
    }
    const writeCalls = []
    render(
      <PeopleGroupsMatrixPanel
        permRequest={async (path, opts = {}) => {
          const method = opts.method || 'GET'
          if (path.startsWith('/v1/permissions/groups')) {
            return { groups: [{ group_id: 'grp_eng', name: 'Engineering', member_count: 1 }] }
          }
          if (path.startsWith('/v1/permissions/space-grants') && method === 'GET') {
            return { grants: [{ ...expiringGrant }] }
          }
          writeCalls.push({ method, path, body: opts.body ? JSON.parse(opts.body) : null })
          return { ok: true }
        }}
        orgId="org_team"
        graphs={[{ graph_id: 'g_main', kind: 'default', name: 'Main' }]}
        graphsStatus="ok"
        members={[]}
        spaces={[{ scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' }]}
      />,
    )

    fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Main' }))
    expect((await screen.findByLabelText('Main / Alpha — Read')).checked).toBe(true)
    fireEvent.click(screen.getByLabelText('Main / Alpha — Delete'))
    expect(screen.getByLabelText('Main / Alpha — Delete').checked).toBe(true)

    // Advance wall clock past grant expiry before clicking Save
    fakeNow = Date.parse('2026-12-30T12:00:02.000Z')
    fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))
    expect(await screen.findByText(/temporary Space grant expired while you were editing/i)).toBeTruthy()
    expect(screen.queryByText(/Saved Space permissions/i)).toBeNull()
    expect(writeCalls).toEqual([])
    const expandBtn = screen.queryByRole('button', { name: 'Expand spaces for Main' })
    if (expandBtn) fireEvent.click(expandBtn)
    await waitFor(() => {
      expect(screen.getByLabelText('Main / Alpha — Read').checked).toBe(false)
      expect(screen.getByLabelText('Main / Alpha — Delete').checked).toBe(false)
    })
  } finally {
    nowSpy.mockRestore()
  }
}, 15000)

test('Round 32 P1-1, P2-1 & P2-2: unchanged-checkbox reload refreshes grant expiry metadata, mid-save expiry stops remaining PATCHes, and deleting unsaved default Space clears config submission', async () => {
  // P1-1: Reload via Add Member replaces long-lived Read grant (14:00Z) with shorter Read grant
  // (12:00:01Z) having identical checkboxes. Advancing clock to 12:00:02Z and clicking Save without
  // touching checkboxes MUST abort with expiry error and send 0 POST/PATCH/DELETE writes!
  let fakeNow = Date.parse('2026-12-30T12:00:00.000Z')
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => fakeNow)
  try {
    let grantVersion = 1
    const p11Writes = []
    const { unmount: unmountP11 } = render(
      <PeopleGroupsMatrixPanel
        permRequest={async (path, opts = {}) => {
          const method = opts.method || 'GET'
          if (path.startsWith('/v1/permissions/groups/') && path.includes('/members') && method === 'POST') {
            grantVersion = 2
            return { added: true }
          }
          if (path.startsWith('/v1/permissions/groups')) {
            return { groups: [{ group_id: 'grp_eng', name: 'Engineering', member_count: grantVersion }] }
          }
          if (path.startsWith('/v1/permissions/space-grants') && method === 'GET') {
            return {
              grants: [
                {
                  grant_id: grantVersion === 1 ? 'sg_long' : 'sg_short',
                  principal_type: 'group',
                  principal_id: 'grp_eng',
                  scope_id: 'alpha',
                  graph_id: 'g_main',
                  grant_source: 'jit',
                  expires_at: grantVersion === 1
                    ? '2026-12-30T14:00:00.000Z'
                    : '2026-12-30T12:00:01.000Z',
                  status: 'active',
                  can_read: true,
                  can_write: false,
                  can_delete: false,
                  can_share_internal: false,
                  can_share_external: false,
                  allow_raw_sources: false,
                },
              ],
            }
          }
          p11Writes.push({ method, path, body: opts.body ? JSON.parse(opts.body) : null })
          return { ok: true }
        }}
        orgId="org_team"
        graphs={[{ graph_id: 'g_main', kind: 'default', name: 'Main' }]}
        graphsStatus="ok"
        members={[{ user_id: 'user_alice', email: 'alice@acme.co', status: 'active' }]}
        spaces={[{ scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' }]}
      />,
    )

    fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Main' }))
    expect((await screen.findByLabelText('Main / Alpha — Read')).checked).toBe(true)

    // Add member triggers reload -> server returns shorter grant (12:00:01Z) with identical checkboxes
    fireEvent.change(screen.getByLabelText('Target group'), { target: { value: 'grp_eng' } })
    fireEvent.change(screen.getByLabelText('Member to add to group'), { target: { value: 'user_alice' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add to group' }))
    expect(await screen.findByText('Member added to group.')).toBeTruthy()

    // Advance past replacement grant's expiry, then Save without editing any checkbox
    fakeNow = Date.parse('2026-12-30T12:00:02.000Z')
    fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))
    expect(await screen.findByText(/temporary Space grant expired while you were editing/i)).toBeTruthy()
    expect(screen.queryByText(/Saved Space permissions/i)).toBeNull()
    expect(p11Writes).toEqual([])
    unmountP11()

    // P2-1: Multi-Space save where Beta POST finishes AFTER Alpha's temporary grant expires MUST
    // stop BEFORE sending PATCH for Alpha, report partial-save expiry error, and reload cleanly.
    fakeNow = Date.parse('2026-12-30T12:00:00.000Z')
    let resolveBetaPost
    const p21Store = [
      {
        grant_id: 'sg_alpha_short',
        principal_type: 'group',
        principal_id: 'grp_eng',
        scope_id: 'alpha',
        graph_id: 'g_main',
        grant_source: 'jit',
        expires_at: '2026-12-30T12:00:01.000Z',
        status: 'active',
        can_read: true,
        can_write: false,
        can_delete: false,
        can_share_internal: false,
        can_share_external: false,
        allow_raw_sources: false,
      },
    ]
    const p21Writes = []
    const { unmount: unmountP21 } = render(
      <PeopleGroupsMatrixPanel
        permRequest={async (path, opts = {}) => {
          const method = opts.method || 'GET'
          if (path.startsWith('/v1/permissions/groups')) {
            return { groups: [{ group_id: 'grp_eng', name: 'Engineering', member_count: 1 }] }
          }
          if (path.startsWith('/v1/permissions/space-grants') && method === 'GET') {
            return { grants: p21Store.map((g) => ({ ...g })) }
          }
          const body = opts.body ? JSON.parse(opts.body) : null
          p21Writes.push({ method, path, body })
          if (path === '/v1/permissions/space-grants' && method === 'POST') {
            return new Promise((resolve) => {
              resolveBetaPost = () => {
                const created = { grant_id: 'sg_beta_new', status: 'active', ...body }
                p21Store.push(created)
                resolve(created)
              }
            })
          }
          return { ok: true }
        }}
        orgId="org_team"
        graphs={[{ graph_id: 'g_main', kind: 'default', name: 'Main' }]}
        graphsStatus="ok"
        members={[]}
        spaces={[
          { scope_id: 'beta', name: 'Beta', preset: 'team_scoped' },
          { scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' },
        ]}
      />,
    )

    fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Main' }))
    fireEvent.click(await screen.findByLabelText('Main / Beta — Read'))
    fireEvent.click(screen.getByLabelText('Main / Alpha — Delete'))
    fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))
    await waitFor(() => expect(typeof resolveBetaPost).toBe('function'))

    // Advance clock past Alpha's expiry before resolving Beta POST
    fakeNow = Date.parse('2026-12-30T12:00:02.000Z')
    resolveBetaPost()
    expect(await screen.findByText(/temporary Space grant expired during save after earlier changes were applied/i)).toBeTruthy()
    expect(screen.queryByText(/Saved Space permissions/i)).toBeNull()
    expect(p21Writes).toHaveLength(1)
    expect(p21Writes[0].method).toBe('POST')
    expect(p21Writes[0].body.scope_id).toBe('beta')
    const expandAfter = screen.queryByRole('button', { name: 'Expand spaces for Main' })
    if (expandAfter) fireEvent.click(expandAfter)
    await waitFor(() => {
      expect(screen.getByLabelText('Main / Beta — Read').checked).toBe(true)
      expect(screen.getByLabelText('Main / Alpha — Read').checked).toBe(false)
      expect(screen.getByLabelText('Main / Alpha — Delete').checked).toBe(false)
    })
    unmountP21()
  } finally {
    nowSpy.mockRestore()
  }

  // P2-2: Selecting Alpha as Default space without saving, deleting Alpha, then clicking Save rules
  // MUST submit default_space_id: null (NEVER the deleted 'alpha' scope_id).
  const putConfigs = []
  let spacesConfig = {
    entitled: true,
    enabled: true,
    mode: 'shadow',
    default_space_id: null,
    spaces: [{ scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' }],
  }
  const mutateConfig = vi.fn(async (path, body, method) => {
    if (method === 'DELETE' && path === 'spaces/alpha') {
      spacesConfig = { ...spacesConfig, spaces: [] }
      return { deleted: true }
    }
    if (method === 'PUT' && path === 'config') {
      putConfigs.push(body)
      return { ok: true }
    }
    return { ok: true }
  })
  const { rerender } = render(
    <SpacesAccessPanel
      config={spacesConfig}
      loading={false}
      error=""
      graphs={[{ graph_id: 'g_main', kind: 'default', name: 'Main' }]}
      graphsStatus="ok"
      selectedGraphId="g_main"
      mutate={mutateConfig}
      onReload={() => {}}
    />,
  )

  const defaultSel = screen.getByLabelText('Default space')
  fireEvent.change(defaultSel, { target: { value: 'alpha' } })
  expect(defaultSel.value).toBe('alpha')
  fireEvent.click(screen.getByRole('button', { name: 'Delete' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm delete' }))
  expect(await screen.findByText(/Space "Alpha" removed/i)).toBeTruthy()

  // Simulate usePermissionsData reload with empty spaces and unchanged default_space_id: null
  rerender(
    <SpacesAccessPanel
      config={spacesConfig}
      loading={false}
      error=""
      graphs={[{ graph_id: 'g_main', kind: 'default', name: 'Main' }]}
      graphsStatus="ok"
      selectedGraphId="g_main"
      mutate={mutateConfig}
      onReload={() => {}}
    />,
  )
  expect(screen.getByText('Spaces (0)')).toBeTruthy()
  expect(screen.getByLabelText('Default space').value).toBe('')
  fireEvent.click(screen.getByRole('button', { name: 'Save rules' }))
  await waitFor(() => expect(putConfigs).toHaveLength(1))
  expect(putConfigs[0]).toEqual({
    enabled: true,
    mode: 'shadow',
    default_space_id: null,
    graph_id: 'g_main',
  })
}, 15000)

test('Round 33 P1-1 & P2-1: PeopleGroupsMatrixPanel locks principal switching and snapshots grants across mid-save reloads; SpacesAccessPanel clears deleted default Space and blocks Save rules until catalog reload resolves', async () => {
  // P1-1: Principal selector is disabled during save AND saveMatrixGrants validates an immutable
  // save-start snapshot of contributing grants even if a mid-save reload updates hydratedGrantsRef.
  let fakeNow = Date.parse('2026-12-30T12:00:00.000Z')
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => fakeNow)
  try {
    let resolveBetaPost
    let grantGetCount = 0
    const p11Store = [
      {
        grant_id: 'sg_alpha_short',
        principal_type: 'group',
        principal_id: 'grp_eng',
        scope_id: 'alpha',
        graph_id: 'g_main',
        grant_source: 'jit',
        expires_at: '2026-12-30T12:00:01.000Z',
        status: 'active',
        can_read: true,
        can_write: false,
        can_delete: false,
        can_share_internal: false,
        can_share_external: false,
        allow_raw_sources: false,
      },
    ]
    const p11Writes = []
    const permRequest = async (path, opts = {}) => {
      const method = opts.method || 'GET'
      if (path.startsWith('/v1/permissions/groups')) {
        return {
          groups: [
            { group_id: 'grp_eng', name: 'Engineering', member_count: 1 },
            { group_id: 'grp_sales', name: 'Sales', member_count: 0 },
          ],
        }
      }
      if (path.startsWith('/v1/permissions/space-grants') && method === 'GET') {
        grantGetCount += 1
        return { grants: p11Store.map((g) => ({ ...g })) }
      }
      const body = opts.body ? JSON.parse(opts.body) : null
      p11Writes.push({ method, path, body })
      if (path === '/v1/permissions/space-grants' && method === 'POST') {
        return new Promise((resolve) => {
          resolveBetaPost = () => {
            const created = { grant_id: 'sg_beta_new', status: 'active', ...body }
            p11Store.push(created)
            resolve(created)
          }
        })
      }
      return { ok: true }
    }
    const baseProps = {
      permRequest,
      orgId: 'org_team',
      graphs: [{ graph_id: 'g_main', kind: 'default', name: 'Main' }],
      graphsStatus: 'ok',
      members: [],
      spaces: [
        { scope_id: 'beta', name: 'Beta', preset: 'team_scoped' },
        { scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' },
      ],
    }

    const { rerender, unmount: unmountP11 } = render(<PeopleGroupsMatrixPanel {...baseProps} version={0} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Main' }))
    expect((await screen.findByLabelText('Main / Alpha — Read')).checked).toBe(true)

    fireEvent.click(screen.getByLabelText('Main / Beta — Read'))
    fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))
    await waitFor(() => expect(typeof resolveBetaPost).toBe('function'))

    // Principal selector MUST be disabled and ignore change attempts while saving
    const principalSel = screen.getByLabelText('Select person or group')
    expect(principalSel.disabled).toBe(true)
    expect(principalSel.value).toBe('group:grp_eng')
    fireEvent.change(principalSel, { target: { value: 'group:grp_sales' } })
    expect(principalSel.value).toBe('group:grp_eng')

    // Advance past Alpha's expiry AND trigger a mid-save version reload (which replaces
    // hydratedGrantsRef.current with [] because Alpha is now expired!) before resolving Beta POST.
    fakeNow = Date.parse('2026-12-30T12:00:02.000Z')
    const getsBeforeVersionBump = grantGetCount
    rerender(<PeopleGroupsMatrixPanel {...baseProps} version={1} />)
    await waitFor(() => expect(grantGetCount).toBeGreaterThan(getsBeforeVersionBump))
    // Wait for hydration effect after the mid-save reload to settle
    await waitFor(() => expect(screen.queryByText('Loading Space permissions…')).toBeNull())

    resolveBetaPost()
    expect(await screen.findByText(/temporary Space grant expired during save after earlier changes were applied/i)).toBeTruthy()
    expect(screen.queryByText(/Saved Space permissions/i)).toBeNull()
    expect(p11Writes).toHaveLength(1)
    expect(p11Writes[0].method).toBe('POST')
    expect(p11Writes[0].body.scope_id).toBe('beta')
    expect(screen.getByLabelText('Select person or group').disabled).toBe(false)

    const expandAfter = screen.queryByRole('button', { name: 'Expand spaces for Main' })
    if (expandAfter) fireEvent.click(expandAfter)
    await waitFor(() => {
      expect(screen.getByLabelText('Main / Beta — Read').checked).toBe(true)
      expect(screen.getByLabelText('Main / Alpha — Read').checked).toBe(false)
    })
    unmountP11()
  } finally {
    nowSpy.mockRestore()
  }

  // P2-1: SpacesAccessPanel wired through real usePermissionsData — deleting unsaved default Space
  // clears the selection immediately and keeps Save rules disabled (and rejects form submit) while
  // the replacement GET /config is still pending; once reconciled, Save rules sends default_space_id: null.
  let configGetCalls = 0
  let resolveReloadConfig
  const putConfigs = []
  let serverSpaces = [{ scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' }]

  function SpacesReloadHarness() {
    const permRequest = React.useCallback(async (path, opts = {}) => {
      const method = opts.method || 'GET'
      if (path.startsWith('/v1/permissions/config') && method === 'GET') {
        configGetCalls += 1
        if (configGetCalls === 1) {
          return {
            org_id: 'org_team',
            entitled: true,
            enabled: true,
            mode: 'shadow',
            default_space_id: null,
            spaces: serverSpaces.map((s) => ({ ...s })),
          }
        }
        return new Promise((resolve) => {
          resolveReloadConfig = () => resolve({
            org_id: 'org_team',
            entitled: true,
            enabled: true,
            mode: 'shadow',
            default_space_id: null,
            spaces: serverSpaces.map((s) => ({ ...s })),
          })
        })
      }
      if (path.startsWith('/v1/permissions/spaces/alpha') && method === 'DELETE') {
        serverSpaces = []
        return { deleted: true }
      }
      if (path === '/v1/permissions/config' && method === 'PUT') {
        const body = JSON.parse(opts.body)
        putConfigs.push(body)
        return { ok: true }
      }
      return { ok: true }
    }, [])
    const permData = usePermissionsData({ permRequest, orgId: 'org_team', graphId: 'g_main', enabled: true })
    return (
      <SpacesAccessPanel
        config={permData.config}
        loading={permData.loading}
        error={permData.error}
        graphs={[{ graph_id: 'g_main', kind: 'default', name: 'Main' }]}
        graphsStatus="ok"
        selectedGraphId="g_main"
        mutate={permData.mutate}
        onReload={permData.reload}
      />
    )
  }

  render(<SpacesReloadHarness />)
  const defaultSel = await screen.findByLabelText('Default space', {}, { timeout: 10000 })
  fireEvent.change(defaultSel, { target: { value: 'alpha' } })
  expect(defaultSel.value).toBe('alpha')

  fireEvent.click(screen.getByRole('button', { name: 'Delete' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm delete' }, { timeout: 10000 }))
  expect(await screen.findByText(/Space "Alpha" removed/i, {}, { timeout: 10000 })).toBeTruthy()
  await waitFor(() => expect(typeof resolveReloadConfig).toBe('function'))

  // While replacement GET /config is still pending:
  // 1) Deleted Space is immediately cleared & removed from the Default space dropdown
  // 2) Save rules is disabled AND direct form submission sends zero PUTs
  const pendingDefaultSel = screen.getByLabelText('Default space')
  expect(pendingDefaultSel.value).toBe('')
  expect(pendingDefaultSel.disabled).toBe(true)
  expect(Array.from(pendingDefaultSel.options).map((o) => o.value)).toEqual([''])
  const saveBtn = screen.getByRole('button', { name: 'Save rules' })
  expect(saveBtn.disabled).toBe(true)
  fireEvent.submit(saveBtn.closest('form'))
  await Promise.resolve()
  expect(putConfigs).toEqual([])

  // Resolve the catalog reload -> Save rules re-enables and sends default_space_id: null
  const finishSecondGet = resolveReloadConfig
  resolveReloadConfig = null
  finishSecondGet()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Save rules' }).disabled).toBe(false))
  expect(screen.getByLabelText('Default space').value).toBe('')
  fireEvent.click(screen.getByRole('button', { name: 'Save rules' }))
  await waitFor(() => expect(putConfigs).toHaveLength(1))
  expect(putConfigs[0]).toEqual({
    org_id: 'org_team',
    enabled: true,
    mode: 'shadow',
    default_space_id: null,
    graph_id: 'g_main',
  })
  // Settle the post-PUT config reload cleanly
  await waitFor(() => expect(typeof resolveReloadConfig).toBe('function'))
  resolveReloadConfig()
}, 15000)

test('Round 34 P1, P2-1 & P2-2: multi-Space save survives tab switch, pending Space delete stays locked across tab switch, and 503 config refresh reconciles deleted Space & blocks dependent editors', async () => {
  // Part 1 (P1): Full-App multi-Space save on People & Groups survives switching to Graphs & Spaces
  // while the first POST is pending, persists BOTH Alpha and Beta, and shows both checked on return.
  const p1Grants = []
  const p1Posts = []
  let resolveAlphaPost = null
  const { fetchMock: p1Fetch } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'shadow',
            default_space_id: null,
            spaces: [
              { scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped', is_public_queryable: false },
              { scope_id: 'beta', name: 'Beta', preset: 'team_scoped', is_public_queryable: false },
            ],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/groups') && method === 'GET') {
        return {
          status: 200,
          data: { groups: [{ group_id: 'grp_eng', name: 'Engineering', member_count: 1 }] },
        }
      }
      if (url.includes('/v1/permissions/space-grants') && method === 'GET') {
        return { status: 200, data: { grants: p1Grants.map((g) => ({ ...g })) } }
      }
      if (url.includes('/v1/permissions/space-grants') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        p1Posts.push(body)
        if (body.scope_id === 'alpha') {
          await new Promise((resolve) => { resolveAlphaPost = resolve })
        }
        const created = { grant_id: `sg_${body.scope_id}`, status: 'active', ...body }
        p1Grants.push(created)
        return { status: 200, data: created }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', p1Fetch)
  window.history.replaceState({}, '', '/#/access/people')

  const { unmount: unmountP1 } = render(<App />)
  fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Default' }, { timeout: 5000 }))
  fireEvent.click(await screen.findByLabelText('Default / Alpha — Read'))
  fireEvent.click(screen.getByLabelText('Default / Beta — Read'))
  fireEvent.click(screen.getByRole('button', { name: 'Save Space permissions' }))

  await waitFor(() => expect(typeof resolveAlphaPost).toBe('function'))
  expect(p1Posts).toHaveLength(1)
  expect(p1Posts[0].scope_id).toBe('alpha')

  // Switch away to Graphs & Spaces while Alpha POST is pending, then resolve Alpha POST
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (2)')
  // While matrix save is in flight, Space delete buttons on Graphs & Spaces are locked
  const alphaRowWhileSaving = screen.getByText('Alpha', { selector: 'strong' }).closest('.adv-list-row')
  expect(within(alphaRowWhileSaving).getByRole('button', { name: 'Delete' }).disabled).toBe(true)

  resolveAlphaPost()
  await waitFor(() => expect(p1Posts).toHaveLength(2))
  expect(p1Posts.map((p) => p.scope_id)).toEqual(['alpha', 'beta'])

  // Return to People & Groups: both Alpha and Beta MUST be checked and save notice shown!
  fireEvent.click(screen.getByRole('tab', { name: 'People & Groups' }))
  expect(await screen.findByText('Saved Space permissions for Group · Engineering.')).toBeTruthy()
  fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Default' }))
  await waitFor(() => {
    expect(screen.getByLabelText('Default / Alpha — Read').checked).toBe(true)
    expect(screen.getByLabelText('Default / Beta — Read').checked).toBe(true)
  })
  unmountP1()

  // Part 2 (P2-1 & P2-2): Full-App pending Space deletion stays locked across tab switch,
  // and if replacement GET /config fails with 503 after DELETE succeeds, Alpha is reconciled out
  // and People & Groups + Agents & Keys block editing until Retry succeeds.
  let serverSpaces = [
    { scope_id: 'alpha', name: 'Alpha', preset: 'org_open', is_public_queryable: true },
    { scope_id: 'beta', name: 'Beta', preset: 'org_open', is_public_queryable: true },
  ]
  let configGetCalls = 0
  let failConfigWith503 = false
  let resolveAlphaDelete = null
  const deleteCalls = []
  const p2GrantPosts = []
  const { fetchMock: p2Fetch } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        configGetCalls += 1
        if (failConfigWith503) {
          return { status: 503, data: { detail: 'config refresh unavailable' } }
        }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'shadow',
            default_space_id: null,
            spaces: serverSpaces.map((s) => ({ ...s })),
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/spaces/alpha') && method === 'DELETE') {
        deleteCalls.push(url)
        await new Promise((resolve) => { resolveAlphaDelete = resolve })
        serverSpaces = serverSpaces.filter((s) => s.scope_id !== 'alpha')
        return { status: 200, data: { deleted: true } }
      }
      if (url.includes('/v1/permissions/groups') && method === 'GET') {
        return {
          status: 200,
          data: { groups: [{ group_id: 'grp_eng', name: 'Engineering', member_count: 1 }] },
        }
      }
      if (url.includes('/v1/permissions/space-grants') && method === 'GET') {
        return { status: 200, data: { grants: [] } }
      }
      if (url.includes('/v1/permissions/space-grants') && method === 'POST') {
        p2GrantPosts.push(JSON.parse(init.body || '{}'))
        return { status: 400, data: { detail: 'unknown space' } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', p2Fetch)
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  await screen.findByText('Spaces (2)', {}, { timeout: 5000 })
  const alphaRow = screen.getByText('Alpha', { selector: 'strong' }).closest('.adv-list-row')
  fireEvent.click(within(alphaRow).getByRole('button', { name: 'Delete' }))
  fireEvent.click(await within(alphaRow).findByRole('button', { name: 'Confirm delete' }))
  await waitFor(() => expect(typeof resolveAlphaDelete).toBe('function'))
  expect(deleteCalls).toHaveLength(1)

  // Switch to People & Groups while DELETE is pending -> matrix must show refreshing, not editable
  fireEvent.click(screen.getByRole('tab', { name: 'People & Groups' }))
  expect(await screen.findByText(/Refreshing Spaces configuration/i)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Save Space permissions' })).toBeNull()

  // Return to Graphs & Spaces while DELETE is STILL pending -> Delete button MUST remain disabled!
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (2)')
  const alphaRowAfterReturn = screen.getByText('Alpha', { selector: 'strong' }).closest('.adv-list-row')
  const alphaDeleteBtnAfterReturn = within(alphaRowAfterReturn).getByRole('button', { name: 'Delete' })
  expect(alphaDeleteBtnAfterReturn.disabled).toBe(true)
  fireEvent.click(alphaDeleteBtnAfterReturn)
  await Promise.resolve()
  expect(deleteCalls).toHaveLength(1)

  // Resolve DELETE and force the replacement GET /config to fail with 503
  failConfigWith503 = true
  const getsBeforeResolve = configGetCalls
  resolveAlphaDelete()
  await waitFor(() => expect(configGetCalls).toBeGreaterThan(getsBeforeResolve))
  expect(await screen.findByText(/config refresh unavailable/i)).toBeTruthy()

  // Open People & Groups -> deleted Alpha MUST NOT be editable and Refresh error + Retry MUST show
  fireEvent.click(screen.getByRole('tab', { name: 'People & Groups' }))
  expect(await screen.findByText(/Spaces configuration failed to refresh/i)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Expand spaces for Default' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Save Space permissions' })).toBeNull()
  expect(p2GrantPosts).toEqual([])

  // Open Agents & Keys -> Public Read Endpoints MUST also block creation until Retry succeeds
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  expect(await screen.findByText(/Spaces configuration failed to refresh/i)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Create endpoint' })).toBeNull()

  // Recover config and click Retry from People & Groups -> only Beta remains, Alpha is gone!
  fireEvent.click(screen.getByRole('tab', { name: 'People & Groups' }))
  failConfigWith503 = false
  fireEvent.click(await screen.findByRole('button', { name: 'Retry' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Default' }))
  expect(await screen.findByLabelText('Default / Beta — Read')).toBeTruthy()
  expect(screen.queryByLabelText('Default / Alpha — Read')).toBeNull()

  // Direct catalog reconciliation assertion: even when GET /config fails with 503 right after
  // DELETE spaces/alpha succeeds, usePermissionsData immediately removes alpha from config.spaces
  // and clears default_space_id if it pointed at alpha.
  let hookSnapshot = null
  let hookGetCount = 0
  function HookReconcileHarness() {
    const permRequest = React.useCallback(async (path, opts = {}) => {
      const method = opts.method || 'GET'
      if (path.startsWith('/v1/permissions/config') && method === 'GET') {
        hookGetCount += 1
        if (hookGetCount === 1) {
          return {
            org_id: 'org_reconcile',
            entitled: true,
            enabled: true,
            mode: 'shadow',
            default_space_id: 'alpha',
            spaces: [
              { scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' },
              { scope_id: 'beta', name: 'Beta', preset: 'team_scoped' },
            ],
          }
        }
        const err = new Error('config 503')
        err.status = 503
        throw err
      }
      if (path.startsWith('/v1/permissions/spaces/alpha') && method === 'DELETE') {
        return { deleted: true }
      }
      return { ok: true }
    }, [])
    const data = usePermissionsData({ permRequest, orgId: 'org_reconcile', graphId: 'g_main', enabled: true })
    hookSnapshot = data
    return (
      <button type="button" onClick={() => data.mutate('spaces/alpha', undefined, 'DELETE')}>
        Delete Alpha Hook
      </button>
    )
  }
  render(<HookReconcileHarness />)
  await waitFor(() => expect(hookSnapshot?.config?.spaces?.map((s) => s.scope_id)).toEqual(['alpha', 'beta']))
  fireEvent.click(screen.getByRole('button', { name: 'Delete Alpha Hook' }))
  await waitFor(() => expect(hookSnapshot?.error).toContain('config 503'))
  expect(hookSnapshot.config.spaces.map((s) => s.scope_id)).toEqual(['beta'])
  expect(hookSnapshot.config.default_space_id).toBeNull()
}, 40000)

test('Round 35 P1 & P2-4: ConnectedAgentsPanel keeps pending Save and Pause locks and reconciles committed permissions & status across Profile tab switches', async () => {
  let agentState = {
    agent_id: 'ag_oauth_r35',
    org_id: 'org-r8',
    org_name: 'Acme',
    kind: 'oauth',
    label: 'Claude Desktop',
    status: 'active',
    capabilities: ['read', 'write', 'delete'],
    graph_scope: { mode: 'all' },
    allowed_actions: ['read', 'write', 'delete', 'share_internal', 'share_external'],
    allow_all_graphs: true,
    space_enforcement_enabled: false,
  }
  const patchPayloads = []
  let resolveFirstPatch = null
  let resolvePausePatch = null
  const { fetchMock } = makeFullAppFetch({
    permissionsConfig: {
      org_id: 'org-r8',
      entitled: true,
      enabled: false,
      mode: 'off',
      default_space_id: null,
      spaces: [],
      public_endpoints: [],
    },
    meAgentsHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (method === 'GET') {
        return { status: 200, data: { agents: [{ ...agentState, capabilities: [...agentState.capabilities] }] } }
      }
      if (method === 'PATCH') {
        const body = JSON.parse(init.body || '{}')
        patchPayloads.push(body)
        if (patchPayloads.length === 1) {
          await new Promise((resolve) => { resolveFirstPatch = resolve })
        } else if (body.status === 'paused') {
          await new Promise((resolve) => { resolvePausePatch = resolve })
        }
        if (Array.isArray(body.capabilities)) {
          agentState = { ...agentState, capabilities: [...body.capabilities] }
        }
        if (body.status) {
          agentState = { ...agentState, status: body.status }
        }
        return { status: 200, data: { agent: { ...agentState, capabilities: [...agentState.capabilities] } } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/profile')

  render(<App />)
  const openProfile = async () => {
    fireEvent.click(screen.getByRole('button', { name: /Account menu/i }))
    fireEvent.click(await screen.findByRole('button', { name: 'Profile' }))
  }

  // P1: Uncheck Delete and click Save (held pending), leave Profile and return BEFORE PATCH resolves
  await screen.findByText('Claude Desktop', {}, { timeout: 5000 })
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  const deleteBox = await screen.findByLabelText('All graphs — Delete')
  expect(deleteBox.checked).toBe(true)
  fireEvent.click(deleteBox)
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(typeof resolveFirstPatch).toBe('function'))
  expect(patchPayloads[0].capabilities).toEqual(['read', 'write'])

  // Navigate to Graphs & Access, then return to Profile while PATCH #1 is STILL pending
  fireEvent.click(screen.getByRole('button', { name: 'Graphs & Access' }))
  await screen.findByRole('region', { name: 'Graphs and Access' })
  await openProfile()
  await screen.findByText('Claude Desktop')
  expect(screen.getByRole('button', { name: 'Edit permissions' }).disabled).toBe(true)
  expect(screen.getByRole('button', { name: 'Pause' }).disabled).toBe(true)

  // Resolve PATCH #1 -> Wait for reconciliation -> Reopen editor -> Delete MUST be unchecked!
  resolveFirstPatch()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Edit permissions' }).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  expect((await screen.findByLabelText('All graphs — Delete')).checked).toBe(false)
  const writeBox = screen.getByLabelText('All graphs — Write')
  expect(writeBox.checked).toBe(true)
  fireEvent.click(writeBox)
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(patchPayloads).toHaveLength(2))
  expect(patchPayloads[1].capabilities).toEqual(['read'])
  expect(agentState.capabilities).toEqual(['read'])

  // P2-4: Click Pause (held pending), navigate away from Profile and return BEFORE PATCH resolves
  await waitFor(() => expect(screen.getByRole('button', { name: 'Pause' }).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: 'Pause' }))
  await waitFor(() => expect(typeof resolvePausePatch).toBe('function'))

  fireEvent.click(screen.getByRole('button', { name: 'Graphs & Access' }))
  await screen.findByRole('region', { name: 'Graphs and Access' })
  await openProfile()
  await screen.findByText('Claude Desktop')
  expect(screen.getByRole('button', { name: 'Pause' }).disabled).toBe(true)

  // Resolve Pause PATCH -> UI MUST reconcile to Paused + Resume (never stale Active + Pause)
  resolvePausePatch()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Resume' }).disabled).toBe(false))
  expect(screen.getByText('Paused')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Pause' })).toBeNull()
}, 40000)

test('Round 35 P2-1, P2-2, P2-3 & P2-5: Quarantine dedup, deleted group invalidation, org-agent disable reconciliation across tab switches, and public-endpoint draft preservation on 400', async () => {
  let groupsList = [
    { group_id: 'grp_eng', name: 'Engineering', member_count: 1 },
    { group_id: 'grp_sales', name: 'Sales', member_count: 0 },
  ]
  let orgAgentsList = [
    { agent_id: 'org_ag_1', name: 'Ops Bot', status: 'active', harness: 'codex' },
  ]
  let quarantineList = [
    { quarantine_id: 'q_r35', item_id: 'Point Q35', scope_id: 'docs', principal_id: 'u-1', reason: 'shadow' },
  ]
  const quarantinePosts = []
  const grantPosts = []
  let resolveApprove = null
  let resolveGroupDelete = null
  let resolveOrgDisable = null
  let endpointPostAttempts = 0

  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: null,
            spaces: [
              { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true },
            ],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine/q_r35/decision') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        quarantinePosts.push(body.decision)
        await new Promise((resolve) => { resolveApprove = resolve })
        quarantineList = []
        return { status: 200, data: { ok: true } }
      }
      if (url.includes('/v1/permissions/quarantine') && method === 'GET') {
        return { status: 200, data: { items: quarantineList.map((q) => ({ ...q })) } }
      }
      if (url.includes('/v1/permissions/audit') && method === 'GET') {
        return { status: 200, data: { events: [] } }
      }
      if (url.includes('/v1/permissions/groups/grp_eng') && method === 'DELETE') {
        await new Promise((resolve) => { resolveGroupDelete = resolve })
        groupsList = groupsList.filter((g) => g.group_id !== 'grp_eng')
        return { status: 200, data: { deleted: true } }
      }
      if (url.includes('/v1/permissions/groups') && method === 'GET') {
        return { status: 200, data: { groups: groupsList.map((g) => ({ ...g })) } }
      }
      if (url.includes('/v1/permissions/space-grants') && method === 'GET') {
        return { status: 200, data: { grants: [] } }
      }
      if (url.includes('/v1/permissions/space-grants') && method === 'POST') {
        grantPosts.push(JSON.parse(init.body || '{}'))
        return { status: 400, data: { detail: 'deleted group' } }
      }
      if (url.includes('/v1/permissions/agents/org_ag_1/disable') && method === 'POST') {
        await new Promise((resolve) => { resolveOrgDisable = resolve })
        orgAgentsList = orgAgentsList.map((a) => (a.agent_id === 'org_ag_1' ? { ...a, status: 'disabled' } : a))
        return { status: 200, data: { status: 'disabled' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') {
        return { status: 200, data: { agents: orgAgentsList.map((a) => ({ ...a })) } }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        endpointPostAttempts += 1
        return { status: 400, data: { detail: 'Public slug "existing-slug" already exists.' } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/activity')

  render(<App />)

  // P2-1: Click Approve on q_r35, switch to Graphs & Spaces, return to Activity -> Reject MUST stay disabled!
  await screen.findByText('Point Q35', {}, { timeout: 5000 })
  fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(typeof resolveApprove).toBe('function'))

  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (1)')
  fireEvent.click(screen.getByRole('tab', { name: /^Activity/i }))
  await screen.findByText('Point Q35')
  const rejectBtn = screen.getByRole('button', { name: 'Reject' })
  expect(rejectBtn.disabled).toBe(true)
  fireEvent.click(rejectBtn)
  await Promise.resolve()
  expect(quarantinePosts).toEqual(['approve'])
  resolveApprove()
  await waitFor(() => expect(screen.queryByText('Point Q35')).toBeNull())

  // P2-2: Delete Engineering on People & Groups, switch away and return while DELETE pending, then resolve -> Engineering MUST disappear from principal selector!
  fireEvent.click(screen.getByRole('tab', { name: 'People & Groups' }))
  const engRow = (await screen.findByText('Engineering', { selector: 'strong' })).closest('.adv-list-row')
  fireEvent.click(within(engRow).getByRole('button', { name: 'Delete' }))
  await waitFor(() => expect(typeof resolveGroupDelete).toBe('function'))

  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (1)')
  fireEvent.click(screen.getByRole('tab', { name: 'People & Groups' }))
  const principalSelPending = await screen.findByLabelText('Select person or group')
  expect(principalSelPending.disabled).toBe(true)
  expect(screen.getByRole('button', { name: /Saving/i }).disabled).toBe(true)

  resolveGroupDelete()
  await waitFor(() => {
    const sel = screen.getByLabelText('Select person or group')
    expect(Array.from(sel.options).map((o) => o.value)).not.toContain('group:grp_eng')
  })
  expect(grantPosts).toEqual([])

  // P2-3: Disable org_ag_1 on Agents & Keys, leave & return while pending, then resolve -> status MUST become disabled!
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  const orgAgentRow = (await screen.findByText('Ops Bot', { selector: 'strong' })).closest('.adv-list-row')
  fireEvent.click(within(orgAgentRow).getByRole('button', { name: 'Disable (Kill-Switch)' }))
  await waitFor(() => expect(typeof resolveOrgDisable).toBe('function'))

  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (1)')
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  const orgAgentRowPending = (await screen.findByText('Ops Bot', { selector: 'strong' })).closest('.adv-list-row')
  expect(within(orgAgentRowPending).getByRole('button', { name: 'Disable (Kill-Switch)' }).disabled).toBe(true)

  resolveOrgDisable()
  await waitFor(() => {
    const row = screen.getByText('Ops Bot', { selector: 'strong' }).closest('.adv-list-row')
    expect(within(row).getByText('disabled')).toBeTruthy()
    expect(within(row).queryByRole('button', { name: 'Disable (Kill-Switch)' })).toBeNull()
  })

  // P2-5: Submit duplicate public endpoint slug (HTTP 400) -> slug, label, and Space checkbox MUST stay preserved!
  const spaceBox = screen.getByLabelText(/Public Docs/)
  const slugInput = screen.getByPlaceholderText('product')
  const labelInput = screen.getByPlaceholderText('Public Docs API')
  fireEvent.click(spaceBox)
  fireEvent.change(slugInput, { target: { value: 'existing-slug' } })
  fireEvent.change(labelInput, { target: { value: 'My Docs API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))

  expect(await screen.findByText(/already exists/i)).toBeTruthy()
  expect(endpointPostAttempts).toBe(1)
  expect(screen.getByPlaceholderText('product').value).toBe('existing-slug')
  expect(screen.getByPlaceholderText('Public Docs API').value).toBe('My Docs API')
  expect(screen.getByLabelText(/Public Docs/).checked).toBe(true)
}, 20000)

test('Round 36 P1: OrgAgentsDirectoryPanel keeps pending public-endpoint creation locked across tab switches so no one-time key is lost', async () => {
  const endpointPosts = []
  let resolveAlphaCreate = null
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: null,
            spaces: [
              { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true },
            ],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        endpointPosts.push(body)
        if (body.public_slug === 'alpha') {
          await new Promise((resolve) => { resolveAlphaCreate = resolve })
        }
        return {
          status: 200,
          data: {
            public_slug: body.public_slug,
            key_id: `pk_${body.public_slug}`,
            api_key: `tortoise_pub_${body.public_slug}_secret`,
          },
        }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  const spaceBox = await screen.findByLabelText(/Public Docs/, {}, { timeout: 5000 })
  fireEvent.click(spaceBox)
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'alpha' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Alpha API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))
  await waitFor(() => expect(typeof resolveAlphaCreate).toBe('function'))
  expect(endpointPosts).toHaveLength(1)

  // Switch to Graphs & Spaces and return to Agents & Keys while alpha creation is STILL pending
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (1)')
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  const returnedSlug = await screen.findByPlaceholderText('product')
  const returnedCreateBtn = screen.getByRole('button', { name: 'Create endpoint' })
  expect(returnedSlug.disabled).toBe(true)
  expect(returnedCreateBtn.disabled).toBe(true)
  fireEvent.submit(returnedCreateBtn.closest('form'))
  await Promise.resolve()
  expect(endpointPosts).toHaveLength(1)

  // Resolve alpha -> one-time key appears and blocks second creation until acknowledged
  resolveAlphaCreate()
  expect(await screen.findByText('tortoise_pub_alpha_secret')).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Create endpoint' }).disabled).toBe(true)
}, 20000)

test('Round 36 P2-1: ConnectedAgentsPanel 409 conflict refresh finally block never releases a newer Pause lock', async () => {
  const agentRow = {
    agent_id: 'ag_lock_r36',
    org_id: 'org-1',
    org_name: 'Acme',
    kind: 'oauth',
    label: 'Lock Bot',
    status: 'active',
    capabilities: ['read', 'write'],
    graph_scope: { mode: 'all' },
    allowed_actions: ['read', 'write', 'delete'],
    allow_all_graphs: true,
    space_enforcement_enabled: false,
  }
  const patchSequence = []
  let getCount = 0
  let resolveConflictGet = null
  let resolvePausePatch = null

  const api = vi.fn(async (url, opts = {}) => {
    const method = opts.method || 'GET'
    if (url === '/v1/me/agents' && method === 'GET') {
      getCount += 1
      if (getCount === 1) return { agents: [{ ...agentRow }] }
      return new Promise((resolve) => {
        resolveConflictGet = () => resolve({ agents: [{ ...agentRow }] })
      })
    }
    if (url === '/v1/me/agents/ag_lock_r36' && method === 'PATCH') {
      const body = JSON.parse(opts.body || '{}')
      if (body.status) {
        patchSequence.push(body.status)
        return new Promise((resolve) => {
          resolvePausePatch = () => resolve({ agent: { ...agentRow, status: body.status } })
        })
      }
      patchSequence.push('save')
      const err = new Error('stale catalog conflict')
      err.status = 409
      throw err
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      teams={[{ org_id: 'org-1', name: 'Acme', role: 'owner', tier: 'team' }]}
    />,
  )
  await screen.findByText('Lock Bot')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))

  // Wait for 409 conflict reconciliation GET to be held pending
  await waitFor(() => expect(typeof resolveConflictGet).toBe('function'))
  expect(patchSequence).toEqual(['save'])

  // Click Pause while 409 conflict GET is still pending
  const pauseBtn = screen.getByRole('button', { name: 'Pause' })
  expect(pauseBtn.disabled).toBe(false)
  fireEvent.click(pauseBtn)
  await waitFor(() => expect(typeof resolvePausePatch).toBe('function'))
  expect(screen.getByRole('button', { name: 'Pause' }).disabled).toBe(true)

  // Complete the 409 conflict GET while Pause is STILL pending -> Pause MUST remain locked!
  expect(screen.getByRole('button', { name: 'Refresh' }).disabled).toBe(true)
  resolveConflictGet()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh' }).disabled).toBe(false))
  await new Promise((resolve) => setTimeout(resolve, 0))
  const pauseBtnAfterConflictGet = screen.getByRole('button', { name: 'Pause' })
  expect(pauseBtnAfterConflictGet.disabled).toBe(true)
  expect(screen.queryByText(/stale catalog conflict/i)).toBeNull()
  fireEvent.click(pauseBtnAfterConflictGet)
  await Promise.resolve()
  expect(patchSequence).toEqual(['save', 'paused'])

  // Resolve Pause cleanly
  resolvePausePatch()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Resume' }).disabled).toBe(false))
}, 15000)

test('Round 36 P2-2: OrgAgentsDirectoryPanel Refresh expires settled disable override and reflects subsequent server revocation', async () => {
  let serverAgent = { agent_id: 'org_ag_r36', name: 'Ops Bot', status: 'active', harness: 'codex' }
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: null,
            spaces: [],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/agents/org_ag_r36/disable') && method === 'POST') {
        serverAgent = { ...serverAgent, status: 'disabled' }
        return { status: 200, data: { status: 'disabled' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') {
        return { status: 200, data: { agents: [{ ...serverAgent }] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  const row = (await screen.findByText('Ops Bot', { selector: 'strong' }, { timeout: 5000 })).closest('.adv-list-row')
  fireEvent.click(within(row).getByRole('button', { name: 'Disable (Kill-Switch)' }))
  await waitFor(() => {
    const r = screen.getByText('Ops Bot', { selector: 'strong' }).closest('.adv-list-row')
    expect(within(r).getByText('disabled')).toBeTruthy()
    expect(within(r).getByRole('button', { name: 'Revoke' })).toBeTruthy()
  })

  // Server later revokes the agent externally -> clicking Refresh MUST show revoked and remove Revoke button!
  serverAgent = { ...serverAgent, name: 'Ops Bot v2', status: 'revoked' }
  const dirHeading = screen.getByText('Organization & Member-Connected Agents')
  const refreshBtn = within(dirHeading.closest('.card')).getByRole('button', { name: 'Refresh' })
  fireEvent.click(refreshBtn)
  await waitFor(() => {
    const r = screen.getByText('Ops Bot v2', { selector: 'strong' }).closest('.adv-list-row')
    expect(within(r).getByText('revoked')).toBeTruthy()
    expect(within(r).queryByRole('button', { name: 'Revoke' })).toBeNull()
  })
}, 20000)

test('Round 36 P2-3: PeopleGroupsMatrixPanel creating an unrelated group preserves unsaved matrix edits', async () => {
  let groupsList = [{ group_id: 'grp_eng', name: 'Engineering', member_count: 1 }]
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'shadow',
            default_space_id: null,
            spaces: [{ scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' }],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/groups') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        groupsList = [...groupsList, { group_id: 'grp_sales', name: body.name, member_count: 0 }]
        return { status: 200, data: { group_id: 'grp_sales', name: body.name } }
      }
      if (url.includes('/v1/permissions/groups') && method === 'GET') {
        return { status: 200, data: { groups: groupsList.map((g) => ({ ...g })) } }
      }
      if (url.includes('/v1/permissions/space-grants') && method === 'GET') {
        return { status: 200, data: { grants: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/people')

  render(<App />)
  fireEvent.click(await screen.findByRole('button', { name: 'Expand spaces for Default' }, { timeout: 5000 }))
  const alphaRead = await screen.findByLabelText('Default / Alpha — Read')
  expect(alphaRead.checked).toBe(false)
  fireEvent.click(alphaRead)
  expect(alphaRead.checked).toBe(true)

  // Create an unrelated group ("Sales") while Engineering has an unsaved Read toggle
  fireEvent.change(screen.getByPlaceholderText('Engineering'), { target: { value: 'Sales' } })
  fireEvent.click(screen.getByRole('button', { name: '+ Create group' }))
  expect(await screen.findByText('Sales', { selector: 'strong' })).toBeTruthy()

  // Engineering stays selected AND its unsaved Alpha Read edit remains checked!
  expect(screen.getByLabelText('Select person or group').value).toBe('group:grp_eng')
  expect(screen.getByLabelText('Default / Alpha — Read').checked).toBe(true)
}, 20000)

test('Round 37 P2-1: PeopleGroupsMatrixPanel creating the first group keeps the active member selected and preserves unsaved edits', async () => {
  let groupsList = []
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'shadow',
            default_space_id: null,
            spaces: [{ scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' }],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/groups') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        groupsList = [...groupsList, { group_id: 'grp_sales', name: body.name, member_count: 0 }]
        return { status: 200, data: { group_id: 'grp_sales', name: body.name } }
      }
      if (url.includes('/v1/permissions/groups') && method === 'GET') {
        return { status: 200, data: { groups: groupsList.map((g) => ({ ...g })) } }
      }
      if (url.includes('/v1/permissions/space-grants') && method === 'GET') {
        return { status: 200, data: { grants: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/people')

  render(<App />)
  const expandBtn = await screen.findByRole('button', { name: 'Expand spaces for Default' }, { timeout: 5000 })
  const principalSelect = screen.getByLabelText('Select person or group')
  expect(principalSelect.value).toBe('user:11111111-1111-1111-1111-111111111111')
  fireEvent.click(expandBtn)
  const alphaRead = await screen.findByLabelText('Default / Alpha — Read')
  expect(alphaRead.checked).toBe(false)
  fireEvent.click(alphaRead)
  expect(alphaRead.checked).toBe(true)

  // Create the organization's first group ("Sales") while the member has an unsaved edit
  fireEvent.change(screen.getByPlaceholderText('Engineering'), { target: { value: 'Sales' } })
  fireEvent.click(screen.getByRole('button', { name: '+ Create group' }))
  expect(await screen.findByText('Sales', { selector: 'strong' })).toBeTruthy()

  // Member stays selected AND unsaved Alpha Read edit remains checked
  expect(screen.getByLabelText('Select person or group').value).toBe('user:11111111-1111-1111-1111-111111111111')
  expect(screen.getByLabelText('Default / Alpha — Read').checked).toBe(true)
}, 20000)

test('Round 37 P2-2: OrgAgentsDirectoryPanel persists public-endpoint create (400) and revoke (503) errors across tab switches', async () => {
  let resolveCreate = null
  let resolveRevoke = null
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: null,
            spaces: [
              { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true },
            ],
            public_endpoints: [
              {
                key_id: 'pk_live',
                public_slug: 'live-docs',
                label: 'Live Docs',
                graph_id: 'default',
                allowed_scope_ids: ['docs'],
                query_url: 'https://api.example.com/public/live-docs',
                revoked_at: null,
              },
            ],
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        await new Promise((resolve) => { resolveCreate = resolve })
        return { status: 400, data: { detail: 'Public slug "dup-slug" already exists.' } }
      }
      if (url.includes('/v1/permissions/public-endpoints/pk_live') && method === 'DELETE') {
        await new Promise((resolve) => { resolveRevoke = resolve })
        return { status: 503, data: { detail: 'Revoke upstream temporarily unavailable.' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') {
        return { status: 200, data: { agents: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  const spaceBox = await screen.findByLabelText(/Public Docs/, {}, { timeout: 5000 })

  // Part 1: Hold POST public-endpoints pending, switch tabs, reject with HTTP 400, return -> alert MUST appear!
  fireEvent.click(spaceBox)
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'dup-slug' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Dup Docs' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))
  await waitFor(() => expect(typeof resolveCreate).toBe('function'))

  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (1)')
  resolveCreate()
  await new Promise((resolve) => setTimeout(resolve, 0))

  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  const createAlert = await screen.findByRole('alert')
  expect(createAlert.textContent).toMatch(/dup-slug.*already exists/i)

  // Part 2: Hold DELETE public-endpoints/pk_live pending, switch tabs, reject with HTTP 503, return -> alert MUST appear!
  const epRow = screen.getByText('Live Docs', { selector: 'strong' }).closest('.adv-list-row')
  fireEvent.click(within(epRow).getByRole('button', { name: 'Revoke' }))
  fireEvent.click(await within(epRow).findByRole('button', { name: 'Confirm revoke' }))
  await waitFor(() => expect(typeof resolveRevoke).toBe('function'))

  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (1)')
  resolveRevoke()
  await new Promise((resolve) => setTimeout(resolve, 0))

  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  const revokeAlert = await screen.findByRole('alert')
  expect(revokeAlert.textContent).toMatch(/Revoke upstream temporarily unavailable/i)
}, 20000)

test('Round 37 P2-3: OrgAgentsDirectoryPanel shows recovery warning instead of fake success when endpoint create returns blank api_key', async () => {
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: null,
            spaces: [
              { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true },
            ],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        return {
          status: 200,
          data: {
            public_slug: 'blank-key-ep',
            key_id: 'pk_blank',
            api_key: '   ',
          },
        }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') {
        return { status: 200, data: { agents: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  const spaceBox = await screen.findByLabelText(/Public Docs/, {}, { timeout: 5000 })
  fireEvent.click(spaceBox)
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'blank-key-ep' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Blank Key API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))

  const alert = await screen.findByRole('alert')
  expect(alert.textContent).toMatch(/no usable one-time API key was returned/i)
  expect(screen.queryByText(/Public endpoint "blank-key-ep" created/i)).toBeNull()
  expect(screen.queryByText(/One-time Public API key/i)).toBeNull()
}, 20000)

test('Round 37 P2-4: ConnectedAgentsPanel stale 409 conflict refresh never overwrites a newer Pause failure alert', async () => {
  const agentRow = {
    agent_id: 'ag_err_r37',
    org_id: 'org-1',
    org_name: 'Acme',
    kind: 'oauth',
    label: 'Error Order Bot',
    status: 'active',
    capabilities: ['read', 'write'],
    graph_scope: { mode: 'all' },
    allowed_actions: ['read', 'write', 'delete'],
    allow_all_graphs: true,
    space_enforcement_enabled: false,
  }
  let getCount = 0
  let resolveConflictGet = null

  const api = vi.fn(async (url, opts = {}) => {
    const method = opts.method || 'GET'
    if (url === '/v1/me/agents' && method === 'GET') {
      getCount += 1
      if (getCount === 1) return { agents: [{ ...agentRow }] }
      return new Promise((resolve) => {
        resolveConflictGet = () => resolve({ agents: [{ ...agentRow }] })
      })
    }
    if (url === '/v1/me/agents/ag_err_r37' && method === 'PATCH') {
      const body = JSON.parse(opts.body || '{}')
      if (body.status) {
        throw new Error('Pause failed, retry')
      }
      const err = new Error('stale catalog conflict')
      err.status = 409
      throw err
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      teams={[{ org_id: 'org-1', name: 'Acme', role: 'owner', tier: 'team' }]}
    />,
  )
  await screen.findByText('Error Order Bot')
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))

  // Wait for 409 conflict reconciliation GET to be held pending
  await waitFor(() => expect(typeof resolveConflictGet).toBe('function'))

  // Trigger Pause while conflict GET is still pending -> Pause fails immediately with its own error
  fireEvent.click(screen.getByRole('button', { name: 'Pause' }))
  expect(await screen.findByText('Pause failed, retry')).toBeTruthy()

  // Complete the older 409 conflict GET -> Pause error MUST remain visible (never overwritten by stale 409)
  resolveConflictGet()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh' }).disabled).toBe(false))
  await new Promise((resolve) => setTimeout(resolve, 0))
  expect(screen.getByText('Pause failed, retry')).toBeTruthy()
  expect(screen.queryByText(/stale catalog conflict/i)).toBeNull()
}, 15000)

test('Round 38 P2-1: OrgAgentsDirectoryPanel preserves endpoint B revoke error when concurrent endpoint A revoke succeeds across tab switches', async () => {
  let endpoints = [
    {
      key_id: 'pk_ep_a',
      public_slug: 'ep-a',
      label: 'Endpoint A',
      graph_id: 'default',
      allowed_scope_ids: ['docs'],
      query_url: 'https://api.example.com/public/ep-a',
      revoked_at: null,
    },
    {
      key_id: 'pk_ep_b',
      public_slug: 'ep-b',
      label: 'Endpoint B',
      graph_id: 'default',
      allowed_scope_ids: ['docs'],
      query_url: 'https://api.example.com/public/ep-b',
      revoked_at: null,
    },
  ]
  let resolveRevokeA = null
  let resolveRevokeB = null
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: null,
            spaces: [
              { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true },
            ],
            public_endpoints: endpoints.map((ep) => ({ ...ep })),
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints/pk_ep_a') && method === 'DELETE') {
        await new Promise((resolve) => { resolveRevokeA = resolve })
        endpoints = endpoints.filter((ep) => ep.key_id !== 'pk_ep_a')
        return { status: 200, data: { revoked: true } }
      }
      if (url.includes('/v1/permissions/public-endpoints/pk_ep_b') && method === 'DELETE') {
        await new Promise((resolve) => { resolveRevokeB = resolve })
        return { status: 503, data: { detail: 'Endpoint B revoke unavailable (503).' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') {
        return { status: 200, data: { agents: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  const rowA = (await screen.findByText('Endpoint A', { selector: 'strong' }, { timeout: 10000 })).closest('.adv-list-row')
  const rowB = screen.getByText('Endpoint B', { selector: 'strong' }).closest('.adv-list-row')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Revoke' }))
  fireEvent.click(await within(rowA).findByRole('button', { name: 'Confirm revoke' }, { timeout: 5000 }))
  fireEvent.click(within(rowB).getByRole('button', { name: 'Revoke' }))
  fireEvent.click(await within(rowB).findByRole('button', { name: 'Confirm revoke' }, { timeout: 5000 }))
  await waitFor(() => expect(typeof resolveRevokeA).toBe('function'))
  await waitFor(() => expect(typeof resolveRevokeB).toBe('function'))

  // Switch away while both revocations are pending; resolve B with 503 first, then A with 200
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (1)')
  resolveRevokeB()
  await new Promise((resolve) => setTimeout(resolve, 0))
  resolveRevokeA()
  await new Promise((resolve) => setTimeout(resolve, 0))

  // Return to Agents & Keys -> Endpoint B MUST remain active AND its 503 failure alert MUST still show!
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  const alert = await screen.findByRole('alert')
  expect(alert.textContent).toMatch(/Endpoint B revoke unavailable \(503\)/i)
  expect(screen.getByText('Endpoint B', { selector: 'strong' })).toBeTruthy()
}, 20000)

test('Round 38 P2-2: PermissionMatrix expanded Space rows have unique IDs referenced cleanly by aria-controls', async () => {
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'shadow',
            default_space_id: null,
            spaces: [
              { scope_id: 'alpha', name: 'Alpha', preset: 'team_scoped' },
              { scope_id: 'beta', name: 'Beta', preset: 'team_scoped' },
            ],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/groups') && method === 'GET') {
        return { status: 200, data: { groups: [{ group_id: 'grp_eng', name: 'Engineering', member_count: 1 }] } }
      }
      if (url.includes('/v1/permissions/space-grants') && method === 'GET') {
        return { status: 200, data: { grants: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/people')

  render(<App />)
  const expandBtn = await screen.findByRole('button', { name: 'Expand spaces for Default' }, { timeout: 10000 })
  expect(expandBtn.getAttribute('aria-controls')).toBeNull()

  fireEvent.click(expandBtn)
  const collapseBtn = await screen.findByRole('button', { name: 'Collapse spaces for Default' })
  const controlsAttr = collapseBtn.getAttribute('aria-controls') || ''
  const ids = controlsAttr.trim().split(/\s+/).filter(Boolean)
  expect(ids).toHaveLength(2)
  expect(new Set(ids).size).toBe(2)
  for (const id of ids) {
    const matches = document.querySelectorAll(`[id="${id}"]`)
    expect(matches).toHaveLength(1)
    expect(matches[0].tagName).toBe('TR')
  }
}, 20000)

test('Round 38 P2-3: + Connect data source picker reflects recorded Organization demand history for coming-soon integrations', async () => {
  const { fetchMock: baseFetch } = makeFullAppFetch()
  const fetchMock = vi.fn(async (input, init) => {
    const url = typeof input === 'string' ? input : String(input?.url || '')
    if (url.includes('/v1/data-sources/demand') && (!init?.method || init.method === 'GET')) {
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'content-type': 'application/json' }),
        json: async () => ({
          ok: true,
          org_key: 'org-r8',
          demand: [{ integration_key: 'slack', click_count: 1 }],
        }),
        text: async () => JSON.stringify({
          ok: true,
          org_key: 'org-r8',
          demand: [{ integration_key: 'slack', click_count: 1 }],
        }),
      }
    }
    return baseFetch(input, init)
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/settings')

  render(<App />)
  const connectBtn = await screen.findByRole('button', { name: '+ Connect data source' }, { timeout: 5000 })
  // Wait for Organization demand history to hydrate in the catalog first
  await waitFor(() => {
    const slackCatalogBtn = document.querySelector('[data-integration-key="slack"]')
    expect(slackCatalogBtn?.textContent || '').toMatch(/Interest recorded/i)
  }, { timeout: 5000 })

  // Open + Connect data source picker -> Slack MUST display "Interest recorded" (NOT "Show interest")!
  fireEvent.click(connectBtn)
  const pickerSlack = await waitFor(() => {
    const el = document.querySelector('[data-picker-source="slack"]')
    expect(el).toBeTruthy()
    return el
  })
  expect(pickerSlack.textContent).toMatch(/Interest recorded/i)
  expect(pickerSlack.textContent).not.toMatch(/Show interest/i)
}, 20000)

test('Round 38 P2-4: Selecting Agent session recording from + Connect data source picker scrolls to and focuses the recording controls', async () => {
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/settings')

  const origScrollIntoView = HTMLElement.prototype.scrollIntoView
  const scrollSpy = vi.fn()
  HTMLElement.prototype.scrollIntoView = scrollSpy
  try {
    render(<App />)
    const connectBtn = await screen.findByRole('button', { name: '+ Connect data source' }, { timeout: 5000 })
    // Wait until the recording panel is mounted & ready
    const sessionsPanel = await waitFor(() => {
      const el = document.getElementById('integration-panel-sessions')
      expect(el).toBeTruthy()
      return el
    }, { timeout: 5000 })
    connectBtn.focus()
    expect(document.activeElement).toBe(connectBtn)

    fireEvent.click(connectBtn)
    const pickerSessions = await waitFor(() => {
      const el = document.querySelector('[data-picker-source="agent_sessions"]')
      expect(el).toBeTruthy()
      return el
    })
    fireEvent.click(pickerSessions)

    // Picker closes, recording panel scrolls into view, and focus moves into the recording panel (NOT back to + Connect data source!)
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(scrollSpy).toHaveBeenCalled()
      expect(sessionsPanel.contains(document.activeElement)).toBe(true)
    }, { timeout: 5000 })
    await new Promise((resolve) => setTimeout(resolve, 25))
    expect(sessionsPanel.contains(document.activeElement)).toBe(true)
    expect(document.activeElement).not.toBe(connectBtn)
  } finally {
    if (origScrollIntoView === undefined) delete HTMLElement.prototype.scrollIntoView
    else HTMLElement.prototype.scrollIntoView = origScrollIntoView
  }
}, 20000)

test('Round 39 P2-1: OrgAgentsDirectoryPanel preserves agent B disable failure when concurrent agent A disable succeeds', async () => {
  let orgAgents = [
    { agent_id: 'org_ag_a', name: 'Agent Alpha', status: 'active', harness: 'codex' },
    { agent_id: 'org_ag_b', name: 'Agent Beta', status: 'active', harness: 'claude' },
  ]
  let resolveDisableA = null
  let resolveDisableB = null
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: null,
            spaces: [],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/agents/org_ag_a/disable') && method === 'POST') {
        await new Promise((resolve) => { resolveDisableA = resolve })
        orgAgents = orgAgents.map((a) => (a.agent_id === 'org_ag_a' ? { ...a, status: 'disabled' } : a))
        return { status: 200, data: { status: 'disabled' } }
      }
      if (url.includes('/v1/permissions/agents/org_ag_b/disable') && method === 'POST') {
        await new Promise((resolve) => { resolveDisableB = resolve })
        return { status: 503, data: { detail: 'Agent Beta disable failed (503).' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') {
        return { status: 200, data: { agents: orgAgents.map((a) => ({ ...a })) } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  const rowA = (await screen.findByText('Agent Alpha', { selector: 'strong' }, { timeout: 5000 })).closest('.adv-list-row')
  const rowB = screen.getByText('Agent Beta', { selector: 'strong' }).closest('.adv-list-row')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Disable (Kill-Switch)' }))
  fireEvent.click(within(rowB).getByRole('button', { name: 'Disable (Kill-Switch)' }))
  await waitFor(() => expect(typeof resolveDisableA).toBe('function'))
  await waitFor(() => expect(typeof resolveDisableB).toBe('function'))

  // Resolve B with HTTP 503 first, then A with HTTP 200
  resolveDisableB()
  const alertAfterB = await screen.findByRole('alert')
  expect(alertAfterB.textContent).toMatch(/Agent Beta disable failed \(503\)/i)

  resolveDisableA()
  await waitFor(() => {
    const rA = screen.getByText('Agent Alpha', { selector: 'strong' }).closest('.adv-list-row')
    expect(within(rA).getByText('disabled')).toBeTruthy()
  })

  // Agent Beta stays active AND its 503 failure alert MUST remain visible (not erased by Agent Alpha's success)
  const alertAfterA = screen.getByRole('alert')
  expect(alertAfterA.textContent).toMatch(/Agent Beta disable failed \(503\)/i)
  const rB = screen.getByText('Agent Beta', { selector: 'strong' }).closest('.adv-list-row')
  expect(within(rB).getByText('active')).toBeTruthy()

  // Switching tabs and returning STILL preserves Agent Beta's unresolved alert
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (0)')
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  expect((await screen.findByRole('alert')).textContent).toMatch(/Agent Beta disable failed \(503\)/i)
}, 20000)

test('Round 39 P2-2: AccessActivityPanel preserves quarantine item B failure when concurrent item A approval succeeds', async () => {
  let quarantineItems = [
    { quarantine_id: 'q_r39_a', item_id: 'Point Alpha', scope_id: 'docs', principal_id: 'u-1', reason: 'shadow' },
    { quarantine_id: 'q_r39_b', item_id: 'Point Beta', scope_id: 'docs', principal_id: 'u-1', reason: 'shadow' },
  ]
  let resolveApproveA = null
  let resolveApproveB = null
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: null,
            spaces: [{ scope_id: 'docs', name: 'Docs', preset: 'org_open' }],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine/q_r39_a/decision') && method === 'POST') {
        await new Promise((resolve) => { resolveApproveA = resolve })
        quarantineItems = quarantineItems.filter((q) => q.quarantine_id !== 'q_r39_a')
        return { status: 200, data: { ok: true } }
      }
      if (url.includes('/v1/permissions/quarantine/q_r39_b/decision') && method === 'POST') {
        await new Promise((resolve) => { resolveApproveB = resolve })
        return { status: 503, data: { detail: 'Quarantine B approval failed (503).' } }
      }
      if (url.includes('/v1/permissions/quarantine') && method === 'GET') {
        return { status: 200, data: { items: quarantineItems.map((q) => ({ ...q })) } }
      }
      if (url.includes('/v1/permissions/audit') && method === 'GET') {
        return { status: 200, data: { events: [] } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') {
        return { status: 200, data: { agents: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/activity')

  render(<App />)
  const rowA = (await screen.findByText('Point Alpha', {}, { timeout: 5000 })).closest('.adv-list-row')
  const rowB = screen.getByText('Point Beta').closest('.adv-list-row')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Approve' }))
  fireEvent.click(within(rowB).getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(typeof resolveApproveA).toBe('function'))
  await waitFor(() => expect(typeof resolveApproveB).toBe('function'))

  // Resolve B with HTTP 503 first, then A with HTTP 200
  resolveApproveB()
  expect((await screen.findByRole('alert')).textContent).toMatch(/Quarantine B approval failed \(503\)/i)

  resolveApproveA()
  await waitFor(() => expect(screen.queryByText('Point Alpha')).toBeNull())

  // Point Beta remains pending AND its 503 failure alert MUST remain visible after A's success and reload
  expect(screen.getByText('Point Beta')).toBeTruthy()
  expect(screen.getByRole('alert').textContent).toMatch(/Quarantine B approval failed \(503\)/i)

  // Switching away and returning STILL preserves Point Beta's unresolved alert
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (1)')
  fireEvent.click(screen.getByRole('tab', { name: /^Activity/i }))
  expect((await screen.findByRole('alert')).textContent).toMatch(/Quarantine B approval failed \(503\)/i)
}, 20000)

test('Round 39 P2-3: ConnectedAgentsPanel keeps failed Pause alert when delayed Profile identity fetch resolves', async () => {
  let resolveIdentity = null
  let agentsGetCount = 0
  const agentRow = {
    agent_id: 'ag_r39_id',
    org_id: 'org-r8',
    org_name: 'Acme',
    kind: 'oauth',
    label: 'Identity Race Bot',
    status: 'active',
    capabilities: ['read', 'write'],
    graph_scope: { mode: 'all' },
    allowed_actions: ['read', 'write'],
    allow_all_graphs: true,
    space_enforcement_enabled: false,
  }
  const { fetchMock: baseFetch } = makeFullAppFetch({
    identityHandler: async () => {
      await new Promise((resolve) => { resolveIdentity = resolve })
      return { status: 200, data: { email: 'owner@acme.co', methods: [{ provider: 'email' }] } }
    },
  })
  const fetchMock = vi.fn(async (input, init = {}) => {
    const url = typeof input === 'string' ? input : String(input?.url || '')
    const method = init.method || 'GET'
    if (url.includes('/v1/me/agents/ag_r39_id') && method === 'PATCH') {
      return {
        ok: false,
        status: 503,
        headers: new Headers({ 'content-type': 'application/json' }),
        json: async () => ({ detail: 'Pause failed, retry' }),
        text: async () => JSON.stringify({ detail: 'Pause failed, retry' }),
      }
    }
    if (url.includes('/v1/me/agents') && method === 'GET') {
      agentsGetCount += 1
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'content-type': 'application/json' }),
        json: async () => ({ agents: [{ ...agentRow }] }),
        text: async () => JSON.stringify({ agents: [{ ...agentRow }] }),
      }
    }
    return baseFetch(input, init)
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/profile')

  render(<App />)
  await screen.findByText('Identity Race Bot', {}, { timeout: 5000 })
  await waitFor(() => expect(typeof resolveIdentity).toBe('function'))
  const getsBeforeIdentity = agentsGetCount

  // Pause fails with HTTP 503 while /v1/user/identity is still pending
  fireEvent.click(screen.getByRole('button', { name: 'Pause' }))
  expect(await screen.findByText('Pause failed, retry')).toBeTruthy()

  // Resolve delayed /v1/user/identity -> parent rerenders with new api closure,
  // but ConnectedAgentsPanel MUST NOT reload or wipe 'Pause failed, retry'!
  resolveIdentity()
  await screen.findByText('Email + password')
  await new Promise((resolve) => setTimeout(resolve, 25))
  expect(screen.getByText('Pause failed, retry')).toBeTruthy()
  expect(agentsGetCount).toBe(getsBeforeIdentity)
}, 20000)

test('Round 39 P2-4: Returning to Settings -> Integrations after visiting Billing & Usage does not replay old recording focus request', async () => {
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/settings')

  const origScrollIntoView = HTMLElement.prototype.scrollIntoView
  const scrollSpy = vi.fn()
  HTMLElement.prototype.scrollIntoView = scrollSpy
  try {
    render(<App />)
    const connectBtn = await screen.findByRole('button', { name: '+ Connect data source' }, { timeout: 5000 })
    const sessionsPanel = await waitFor(() => {
      const el = document.getElementById('integration-panel-sessions')
      expect(el).toBeTruthy()
      return el
    }, { timeout: 5000 })

    // Select Agent session recording via + Connect data source -> focuses recording switch
    fireEvent.click(connectBtn)
    const pickerSessions = await waitFor(() => {
      const el = document.querySelector('[data-picker-source="agent_sessions"]')
      expect(el).toBeTruthy()
      return el
    })
    fireEvent.click(pickerSessions)
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(sessionsPanel.contains(document.activeElement)).toBe(true)
    }, { timeout: 5000 })
    const scrollCountAfterFirstSelect = scrollSpy.mock.calls.length
    expect(scrollCountAfterFirstSelect).toBeGreaterThan(0)

    // Switch to Billing & Usage, then return to Integrations via its tab
    const billingTab = screen.getByRole('tab', { name: 'Billing & Usage' })
    fireEvent.click(billingTab)
    await screen.findByRole('tabpanel', { name: 'Billing and Usage' })

    const integrationsTab = screen.getByRole('tab', { name: 'Integrations' })
    integrationsTab.focus()
    fireEvent.click(integrationsTab)
    await screen.findByRole('tabpanel', { name: 'Integrations' })
    await new Promise((resolve) => setTimeout(resolve, 25))

    // Focus MUST stay on Integrations tab (NOT jump back into recording panel, and NO replay scroll)
    expect(document.activeElement).toBe(integrationsTab)
    expect(scrollSpy.mock.calls.length).toBe(scrollCountAfterFirstSelect)

    // Selecting Agent session recording a second time STILL works!
    const connectBtnAgain = screen.getByRole('button', { name: '+ Connect data source' })
    fireEvent.click(connectBtnAgain)
    const pickerSessionsAgain = await waitFor(() => {
      const el = document.querySelector('[data-picker-source="agent_sessions"]')
      expect(el).toBeTruthy()
      return el
    })
    fireEvent.click(pickerSessionsAgain)
    await waitFor(() => {
      const nextPanel = document.getElementById('integration-panel-sessions')
      expect(nextPanel && nextPanel.contains(document.activeElement)).toBe(true)
      expect(scrollSpy.mock.calls.length).toBeGreaterThan(scrollCountAfterFirstSelect)
    }, { timeout: 5000 })
  } finally {
    if (origScrollIntoView === undefined) delete HTMLElement.prototype.scrollIntoView
    else HTMLElement.prototype.scrollIntoView = origScrollIntoView
  }
}, 20000)

test('Round 40 P2-1: Settings -> Integrations shows unavailable status instead of paused when /v1/onboarding/state fails with 503', async () => {
  window.history.replaceState({}, '', '/#/settings/integrations')
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, opts = {}) => {
    const u = String(url)
    const method = (opts.method || 'GET').toUpperCase()
    if (u.includes('/v1/onboarding/state') && method === 'GET') {
      const data = { detail: 'onboarding state unavailable' }
      return {
        ok: false,
        status: 503,
        headers: { get: (k) => (String(k).toLowerCase() === 'content-type' ? 'application/json' : null) },
        json: async () => data,
        text: async () => JSON.stringify(data),
      }
    }
    return baseFetch(url, opts)
  }))

  render(<App />)
  const sessRow = await waitFor(() => {
    const el = document.querySelector('[data-integration-row="agent_sessions"]')
    expect(el).toBeTruthy()
    expect(el.textContent).toMatch(/Recording status unavailable/i)
    return el
  }, { timeout: 15000 })
  expect(sessRow.textContent).not.toMatch(/Recording paused|new sessions ignored/i)

  const ghRow = document.querySelector('[data-integration-row="github"]')
  expect(ghRow).toBeTruthy()
  expect(ghRow.textContent).toMatch(/GitHub status unavailable/i)
  expect(ghRow.textContent).not.toMatch(/Not connected/i)
}, 30000)

test('Round 40 P2-2: Settings -> Integrations omits "0 captured" when /v1/sessions fails with 503', async () => {
  window.history.replaceState({}, '', '/#/settings/integrations')
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, opts = {}) => {
    const u = String(url)
    const method = (opts.method || 'GET').toUpperCase()
    if (u.includes('/v1/sessions') && method === 'GET') {
      const data = { detail: 'sessions unavailable' }
      return {
        ok: false,
        status: 503,
        headers: { get: (k) => (String(k).toLowerCase() === 'content-type' ? 'application/json' : null) },
        json: async () => data,
        text: async () => JSON.stringify(data),
      }
    }
    return baseFetch(url, opts)
  }))

  render(<App />)
  const sessRow = await waitFor(() => {
    const el = document.querySelector('[data-integration-row="agent_sessions"]')
    expect(el).toBeTruthy()
    expect(el.textContent).toMatch(/Recording on/i)
    return el
  }, { timeout: 15000 })
  const scopeEl = sessRow.querySelector('.compact-int-scope')
  expect(scopeEl).toBeTruthy()
  expect(scopeEl.textContent).not.toMatch(/\b0 captured\b/i)
}, 30000)

test('Round 40 P2-3: ConnectedAgentsPanel preserves both concurrent personal-agent Pause failures without overwriting', async () => {
  const agents = [
    {
      agent_id: 'ag_alpha_r40',
      org_id: 'org-1',
      org_name: 'Acme',
      kind: 'oauth',
      label: 'Alpha Bot',
      status: 'active',
      capabilities: ['read'],
      graph_scope: { mode: 'all' },
      allowed_actions: ['read', 'write'],
      allow_all_graphs: true,
      space_enforcement_enabled: false,
    },
    {
      agent_id: 'ag_beta_r40',
      org_id: 'org-1',
      org_name: 'Acme',
      kind: 'oauth',
      label: 'Beta Bot',
      status: 'active',
      capabilities: ['read'],
      graph_scope: { mode: 'all' },
      allowed_actions: ['read', 'write'],
      allow_all_graphs: true,
      space_enforcement_enabled: false,
    },
  ]
  let rejectAlpha = null
  let rejectBeta = null

  const api = vi.fn(async (url, opts = {}) => {
    const method = opts.method || 'GET'
    if (url === '/v1/me/agents' && method === 'GET') {
      return { agents: agents.map((a) => ({ ...a })) }
    }
    if (url === '/v1/me/agents/ag_alpha_r40' && method === 'PATCH') {
      return new Promise((_, reject) => {
        rejectAlpha = () => reject(new Error('Alpha pause failed'))
      })
    }
    if (url === '/v1/me/agents/ag_beta_r40' && method === 'PATCH') {
      return new Promise((_, reject) => {
        rejectBeta = () => reject(new Error('Beta pause failed'))
      })
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      teams={[{ org_id: 'org-1', name: 'Acme', role: 'owner', tier: 'team' }]}
    />,
  )
  await screen.findByText('Alpha Bot')
  await screen.findByText('Beta Bot')

  const pauseButtons = screen.getAllByRole('button', { name: 'Pause' })
  expect(pauseButtons).toHaveLength(2)
  fireEvent.click(pauseButtons[0])
  fireEvent.click(pauseButtons[1])
  await waitFor(() => {
    expect(typeof rejectAlpha).toBe('function')
    expect(typeof rejectBeta).toBe('function')
  })

  rejectAlpha()
  await waitFor(() => {
    const alert = screen.getByRole('alert')
    expect(alert.textContent).toMatch(/Alpha pause failed/)
  })

  rejectBeta()
  await waitFor(() => {
    const alert = screen.getByRole('alert')
    expect(alert.textContent).toMatch(/Beta pause failed/)
    expect(alert.textContent).toMatch(/Alpha pause failed/)
  })
}, 15000)

test('Round 40 P2-4: Overview "Open Goal & Decision Map ->" opens #/map index instead of stale #/map/sources', async () => {
  window.history.replaceState({}, '', '/#/map/sources')
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, opts = {}) => {
    const u = String(url)
    if (u.includes('/v1/team') && !u.includes('/v1/team/keys') && !u.includes('/v1/team/alerts')) {
      const res = await baseFetch(url, opts)
      const data = await res.json()
      const enriched = { ...data, point_count: 10, graph_ready: true }
      return {
        ...res,
        json: async () => enriched,
        text: async () => JSON.stringify(enriched),
      }
    }
    return baseFetch(url, opts)
  }))

  render(<App />)
  await waitFor(() => {
    expect(document.getElementById('knowledge-sources-heading')).toBeTruthy()
  }, { timeout: 15000 })

  fireEvent.click(screen.getByRole('button', { name: 'Overview' }))
  const openMapBtn = await screen.findByRole('button', { name: /Open Goal & Decision Map/i }, { timeout: 15000 })
  expect(window.location.hash).toBe('#/overview')

  fireEvent.click(openMapBtn)
  await waitFor(() => {
    expect(window.location.hash).toBe('#/map')
    expect(document.getElementById('knowledge-sources-heading')).toBeNull()
  }, { timeout: 15000 })
}, 30000)

test('Round 41 P1-1 & P2-1: resumed export after provider reauth unlocks on 503 even before orgs load and preserves format + filters on retry', async () => {
  window.history.replaceState({}, '', '/?reauth=1#/access/graphs')
  sessionStorage.setItem('tt_reauth_pending', JSON.stringify({
    uid: 'u-1',
    exportSpec: {
      orgId: 'org-r8',
      orgName: 'Acme',
      graphId: null,
      graphName: '',
      format: 'jsonld',
      liveOnly: true,
      excludeEpisodic: true,
    },
  }))

  let resolveOrgs = null
  const exportUrls = []
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, opts = {}) => {
    const u = String(url)
    if (u.includes('/v1/organizations') && !u.includes('/export') && !u.includes('/members') && !u.includes('/usage')) {
      await new Promise((r) => { resolveOrgs = r })
      return baseFetch(url, opts)
    }
    if (u.includes('/v1/organizations/org-r8/export')) {
      exportUrls.push(u)
      const data = { detail: 'Export service temporarily unavailable' }
      return {
        ok: false,
        status: 503,
        headers: { get: (k) => (String(k).toLowerCase() === 'content-type' ? 'application/json' : null) },
        json: async () => data,
        text: async () => JSON.stringify(data),
      }
    }
    return baseFetch(url, opts)
  }))

  try {
    render(<App />)

    // First resumed export finishes with 503 BEFORE /v1/organizations resolves —
    // dialog MUST unlock (Cancel enabled, error shown, NOT stuck on "Exporting…")!
    await waitFor(() => {
      expect(exportUrls.length).toBe(1)
      expect(screen.getByText(/Export service temporarily unavailable/i)).toBeTruthy()
      const cancelBtn = screen.getByRole('button', { name: 'Cancel' })
      expect(cancelBtn.disabled).toBe(false)
    }, { timeout: 15000 })

    // Release delayed /v1/organizations load, then click Verify & export to retry
    resolveOrgs?.()
    const retryBtn = await screen.findByRole('button', { name: 'Verify & export' }, { timeout: 15000 })
    expect(retryBtn.disabled).toBe(false)
    fireEvent.click(retryBtn)

    await waitFor(() => {
      expect(exportUrls.length).toBe(2)
    }, { timeout: 15000 })
    expect(exportUrls[0]).toContain('format=jsonld')
    expect(exportUrls[0]).toContain('live_only=true')
    expect(exportUrls[0]).toContain('exclude_episodic=true')
    expect(exportUrls[1]).toContain('format=jsonld')
    expect(exportUrls[1]).toContain('live_only=true')
    expect(exportUrls[1]).toContain('exclude_episodic=true')

    // Escape / Cancel must cleanly dismiss the dialog
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull()
    }, { timeout: 10000 })
  } finally {
    sessionStorage.removeItem('tt_reauth_pending')
    window.history.replaceState({}, '', '/#/overview')
  }
}, 30000)

test('Round 41 P2-2: switching organizations does not display the previous org integration status when the new org onboarding read fails', async () => {
  window.history.replaceState({}, '', '/#/settings/integrations')
  const { fetchMock: baseFetch } = makeFullAppFetch()
  const jsonRes = (data, status = 200) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (String(k).toLowerCase() === 'content-type' ? 'application/json' : null) },
    json: async () => data,
    text: async () => JSON.stringify(data),
  })
  const orgList = [
    { id: 'org-acme', org_id: 'org-acme', name: 'Acme', org_name: 'Acme', tier: 'team', role: 'owner', points_count: 10, onboarding_completed: true },
    { id: 'org-beta', org_id: 'org-beta', name: 'Beta', org_name: 'Beta', tier: 'team', role: 'owner', points_count: 5, onboarding_completed: true },
  ]
  vi.stubGlobal('fetch', vi.fn(async (url, opts = {}) => {
    const u = String(url)
    if (u.includes('/v1/organizations') && !u.includes('/members') && !u.includes('/usage')) {
      return jsonRes(orgList)
    }
    if (u.includes('/v1/team') && !u.includes('/keys') && !u.includes('/alerts')) {
      const isBeta = u.includes('org_id=org-beta')
      return jsonRes(isBeta ? orgList[1] : orgList[0])
    }
    if (u.includes('/v1/onboarding/state')) {
      if (u.includes('org_id=org-beta')) {
        return jsonRes({ detail: 'beta onboarding unavailable' }, 503)
      }
      return jsonRes({
        onboarding: {
          github_connected: false,
          issues_enabled: false,
          session_recording: true,
          capture_extract: true,
          auto_inject: true,
        },
        onboarding_complete: true,
      })
    }
    if (u.includes('/v1/sessions') && u.includes('org_id=org-beta')) {
      return jsonRes({ sessions: [{ id: 'sess-b1', created_at: '2026-12-30T10:00:00Z', turn_count: 2 }] })
    }
    return baseFetch(url, opts)
  }))

  render(<App />)
  await waitFor(() => {
    const el = document.querySelector('[data-integration-row="agent_sessions"]')
    expect(el && el.textContent).toMatch(/Recording on/i)
  }, { timeout: 15000 })

  // Switch from Acme to Beta via the Account / Organization switcher
  fireEvent.click(screen.getByRole('button', { name: /Account menu/i }))
  fireEvent.click(await screen.findByRole('button', { name: /Beta/i }))

  await waitFor(() => {
    const sessRow = document.querySelector('[data-integration-row="agent_sessions"]')
    expect(sessRow).toBeTruthy()
    const scope = sessRow.querySelector('.compact-int-scope')
    expect(scope && scope.textContent).toMatch(/Recording status unavailable/i)
    expect(scope && scope.textContent).toMatch(/1 captured/i)
    expect(scope && scope.textContent).not.toMatch(/Recording on/i)
    const ghRow = document.querySelector('[data-integration-row="github"]')
    expect(ghRow && ghRow.textContent).toMatch(/GitHub status unavailable/i)
    expect(ghRow && ghRow.textContent).not.toMatch(/Not connected/i)
  }, { timeout: 15000 })
}, 30000)

test('Round 41 P2-3: editing Beta permissions preserves Alpha pause failure, and identical concurrent errors identify both agents', async () => {
  const agents = [
    {
      agent_id: 'ag_alpha_r41',
      org_id: 'org-1',
      org_name: 'Acme',
      kind: 'oauth',
      label: 'Alpha Bot',
      status: 'active',
      capabilities: ['read'],
      graph_scope: { mode: 'all' },
      allowed_actions: ['read', 'write'],
      allow_all_graphs: true,
      space_enforcement_enabled: false,
    },
    {
      agent_id: 'ag_beta_r41',
      org_id: 'org-1',
      org_name: 'Acme',
      kind: 'oauth',
      label: 'Beta Bot',
      status: 'active',
      capabilities: ['read'],
      graph_scope: { mode: 'all' },
      allowed_actions: ['read', 'write'],
      allow_all_graphs: true,
      space_enforcement_enabled: false,
    },
  ]
  const api = vi.fn(async (url, opts = {}) => {
    const method = opts.method || 'GET'
    if (url === '/v1/me/agents' && method === 'GET') {
      return { agents: agents.map((a) => ({ ...a })) }
    }
    if (url.startsWith('/v1/me/agents/') && method === 'PATCH') {
      throw new Error('Service unavailable')
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      teams={[{ org_id: 'org-1', name: 'Acme', role: 'owner', tier: 'team' }]}
    />,
  )
  await screen.findByText('Alpha Bot')
  await screen.findByText('Beta Bot')

  // Open Beta's permission editor, fail Alpha's Pause, then toggle Beta's Write checkbox
  const editButtons = screen.getAllByRole('button', { name: 'Edit permissions' })
  fireEvent.click(editButtons[1])
  const writeBox = await screen.findByLabelText('All graphs — Write')

  const pauseButtons = screen.getAllByRole('button', { name: 'Pause' })
  fireEvent.click(pauseButtons[0])
  await waitFor(() => {
    expect(screen.getByRole('alert').textContent).toMatch(/Service unavailable/)
  })

  // Toggling Beta's checkbox MUST NOT hide Alpha's Pause error!
  fireEvent.click(writeBox)
  expect(screen.getByRole('alert').textContent).toMatch(/Service unavailable/)

  // Now fail Beta's Pause with the exact same "Service unavailable" error ->
  // alert MUST identify BOTH Alpha Bot and Beta Bot distinctly!
  fireEvent.click(pauseButtons[1])
  await waitFor(() => {
    const alertText = screen.getByRole('alert').textContent
    expect(alertText).toMatch(/Alpha Bot: Service unavailable/)
    expect(alertText).toMatch(/Beta Bot: Service unavailable/)
  })
}, 20000)

test('Round 41 P2-4: exiting Setup preserves active dashboard sub-route hashes (#/settings/billing, #/access/agents, #/map/sources)', async () => {
  for (const routeHash of ['#/settings/billing', '#/access/agents', '#/map/sources']) {
    window.history.replaceState({}, '', `/${routeHash}`)
    const { fetchMock } = makeFullAppFetch()
    vi.stubGlobal('fetch', fetchMock)

    const { unmount } = render(<App />)
    const setupBtn = await screen.findByRole('button', { name: 'Setup' }, { timeout: 15000 })
    fireEvent.click(setupBtn)
    const exitBtn = await screen.findByRole('button', { name: /Open my dashboard/i }, { timeout: 15000 })
    await waitFor(() => expect(exitBtn.disabled).toBe(false), { timeout: 10000 })
    fireEvent.click(exitBtn)

    await waitFor(() => {
      expect(window.location.hash).toBe(routeHash)
    }, { timeout: 10000 })
    unmount()
  }
}, 40000)

test('Round 41 P2-5 & P2-6: unavailable GitHub Configure card shows error instead of Connect GitHub, directory avoids "0 active of 2 connected", and selecting GitHub from picker focuses the GitHub card', async () => {
  window.history.replaceState({}, '', '/#/settings/integrations')
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, opts = {}) => {
    const u = String(url)
    if (u.includes('/v1/onboarding/state')) {
      const data = { detail: 'onboarding state unavailable' }
      return {
        ok: false,
        status: 503,
        headers: { get: (k) => (String(k).toLowerCase() === 'content-type' ? 'application/json' : null) },
        json: async () => data,
        text: async () => JSON.stringify(data),
      }
    }
    return baseFetch(url, opts)
  }))

  const origScrollIntoView = HTMLElement.prototype.scrollIntoView
  const scrollSpy = vi.fn()
  HTMLElement.prototype.scrollIntoView = scrollSpy
  try {
    render(<App />)
    await waitFor(() => {
      const ghRow = document.querySelector('[data-integration-row="github"]')
      expect(ghRow && ghRow.textContent).toMatch(/GitHub status unavailable/i)
    }, { timeout: 15000 })

    // P2-5 (directory summary): must NOT claim "0 active of 2 connected integrations"
    expect(screen.getByText('Integration status unavailable')).toBeTruthy()
    expect(screen.queryByText(/0 active of 2 connected/i)).toBeNull()

    // P2-6 (picker focus) + P2-5 (card body): open + Connect data source, select GitHub
    const connectBtn = screen.getByRole('button', { name: '+ Connect data source' })
    connectBtn.focus()
    fireEvent.click(connectBtn)
    const pickerGithub = await waitFor(() => {
      const el = document.querySelector('[data-picker-source="github"]')
      expect(el).toBeTruthy()
      return el
    })
    fireEvent.click(pickerGithub)

    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull()
      const heading = document.getElementById('settings-github-unavailable-heading')
      expect(heading).toBeTruthy()
      expect(document.activeElement).toBe(heading)
      expect(scrollSpy.mock.calls.length).toBeGreaterThan(0)
    }, { timeout: 10000 })

    // Wait past any deferred focus-restore timer (deferRestoreFocus) — focus MUST stay
    // on the GitHub card heading and never jump back to "+ Connect data source"!
    await new Promise((resolve) => setTimeout(resolve, 60))
    expect(document.activeElement).toBe(document.getElementById('settings-github-unavailable-heading'))

    // Card must show unavailable alert, NOT "Connect GitHub" button!
    expect(screen.getByText(/Couldn't load GitHub status/i)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Connect GitHub' })).toBeNull()
  } finally {
    if (origScrollIntoView === undefined) delete HTMLElement.prototype.scrollIntoView
    else HTMLElement.prototype.scrollIntoView = origScrollIntoView
  }
}, 30000)

test('Round 42 P1: entering Setup and returning does not dispose ConnectedAgentsSession or discard an in-flight permission save', async () => {
  window.history.replaceState({}, '', '/#/profile/agents')
  let storedAgent = {
    agent_id: 'ag_setup_r42',
    org_id: 'org-r8',
    org_name: 'Acme',
    kind: 'oauth',
    label: 'Setup Survival Bot',
    status: 'active',
    capabilities: ['read', 'write', 'delete'],
    graph_scope: { mode: 'all' },
    allowed_actions: ['read', 'write', 'delete'],
    allow_all_graphs: true,
    space_enforcement_enabled: false,
  }
  const patchPayloads = []
  let releaseFirstPatch = null

  const { fetchMock } = makeFullAppFetch({
    meAgentsHandler: async (url, init = {}) => {
      const method = (init.method || 'GET').toUpperCase()
      if (url.endsWith('/v1/me/agents') && method === 'GET') {
        return { data: { agents: [{ ...storedAgent }] } }
      }
      if (url.includes('/v1/me/agents/ag_setup_r42') && method === 'PATCH') {
        const payload = JSON.parse(init.body || '{}')
        patchPayloads.push(payload)
        if (patchPayloads.length === 1) {
          await new Promise((resolve) => { releaseFirstPatch = resolve })
        }
        storedAgent = {
          ...storedAgent,
          capabilities: payload.capabilities || storedAgent.capabilities,
        }
        return { data: { agent: { ...storedAgent } } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('Setup Survival Bot', {}, { timeout: 15000 })

  // 1. Uncheck Delete and click Save permissions (PATCH held in flight)
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await screen.findByLabelText('All graphs — Delete'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => expect(typeof releaseFirstPatch).toBe('function'), { timeout: 10000 })

  // 2. Enter Setup and exit back via "Open my dashboard ->" while PATCH is still in flight
  fireEvent.click(screen.getByRole('button', { name: 'Setup' }))
  const exitBtn = await screen.findByRole('button', { name: /Open my dashboard/i }, { timeout: 15000 })
  await waitFor(() => expect(exitBtn.disabled).toBe(false), { timeout: 10000 })
  fireEvent.click(exitBtn)
  await screen.findByText('Setup Survival Bot', {}, { timeout: 15000 })

  // 3. Release first PATCH response -> MUST reconcile onto the live session (NOT discarded!)
  releaseFirstPatch()
  await waitFor(() => {
    const editBtn = screen.getByRole('button', { name: 'Edit permissions' })
    expect(editBtn.disabled).toBe(false)
  }, { timeout: 10000 })

  // 4. Reopen editor: Delete MUST already be unchecked! Uncheck Write and save ->
  //    second PATCH MUST send ["read"], NEVER restoring "delete"!
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  const deleteBox = await screen.findByLabelText('All graphs — Delete')
  expect(deleteBox.checked).toBe(false)
  fireEvent.click(screen.getByLabelText('All graphs — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))

  await waitFor(() => expect(patchPayloads.length).toBe(2), { timeout: 10000 })
  expect(patchPayloads[0].capabilities).toEqual(['read', 'write'])
  expect(patchPayloads[1].capabilities).toEqual(['read'])
}, 30000)

test('Round 42 P2: initial /v1/permissions/config 503 surfaces error and Retry on Agents & Keys and People & Groups, and Retry restores both panels', async () => {
  window.history.replaceState({}, '', '/#/access/agents')
  let failConfig = true
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        if (failConfig) {
          return { status: 503, data: { detail: 'Permissions config temporarily unavailable' } }
        }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 0,
          },
        }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)

  // Agents & Keys must show the config error and a working Retry control
  await waitFor(() => {
    expect(screen.getByText(/Permissions config temporarily unavailable/i)).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy()
  }, { timeout: 15000 })

  // Switching to People & Groups must also surface the error and Retry control
  fireEvent.click(screen.getByRole('tab', { name: /People & Groups/i }))
  await waitFor(() => {
    expect(screen.getByText(/Permissions config temporarily unavailable/i)).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy()
  }, { timeout: 15000 })

  // Restore endpoint and click Retry directly from People & Groups -> panels restore!
  failConfig = false
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
  await screen.findByText(/Permission Matrix/i, {}, { timeout: 15000 })

  // Switching back to Agents & Keys must now show Organization & Member-Connected Agents + Public Read Endpoints
  fireEvent.click(screen.getByRole('tab', { name: /Agents & Keys/i }))
  await screen.findByText(/Organization & Member-Connected Agents/i, {}, { timeout: 15000 })
  expect(screen.getByRole('heading', { name: 'Public Read Endpoints' })).toBeTruthy()
}, 30000)

test('Round 43 P2-1: AccessActivityPanel keeps selected preview agent and reports error when /v1/permissions/agents fails on filter change', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  let failAgents = false
  const previewRequests = []
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 0,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine')) {
        return { status: 200, data: { items: [] } }
      }
      if (url.includes('/v1/permissions/audit')) {
        return { status: 200, data: { events: [] } }
      }
      if (url.includes('/v1/permissions/agents')) {
        if (failAgents) {
          return { status: 503, data: { detail: 'Organization agents refresh failed' } }
        }
        return {
          status: 200,
          data: {
            agents: [{ agent_id: 'ag_narrow_r43', name: 'Narrow Bot', status: 'active', harness: 'claude' }],
          },
        }
      }
      if (url.includes('/v1/permissions/effective')) {
        previewRequests.push(url)
        const hasAgent = url.includes('agent_id=ag_narrow_r43')
        return {
          status: 200,
          data: {
            can_read: true,
            can_write: !hasAgent,
            can_delete: false,
            can_share_internal: false,
            can_share_external: false,
            allow_raw_sources: false,
            reason: hasAgent ? 'agent_narrowed' : 'owner_direct',
          },
        }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  const agentSelect = await screen.findByLabelText('Preview agent', {}, { timeout: 15000 })
  await waitFor(() => {
    expect(agentSelect.querySelector('option[value="ag_narrow_r43"]')).toBeTruthy()
  }, { timeout: 10000 })

  // Select the narrow agent and run initial preview -> Write: Denied
  fireEvent.change(agentSelect, { target: { value: 'ag_narrow_r43' } })
  fireEvent.click(screen.getByRole('button', { name: 'Preview access' }))
  await screen.findByText('Write: Denied', {}, { timeout: 10000 })

  // Fail /v1/permissions/agents and change the audit event filter
  failAgents = true
  const auditFilter = screen.getByLabelText('Filter audit events')
  fireEvent.change(auditFilter, { target: { value: 'policy_denied' } })

  await screen.findByText(/Organization agents refresh failed/i, {}, { timeout: 10000 })
  // Selected agent MUST remain ag_narrow_r43 (NEVER reset to "" / Human direct!)
  expect(agentSelect.value).toBe('ag_narrow_r43')

  // Clicking Preview access MUST still send agent_id=ag_narrow_r43 and keep Write: Denied
  fireEvent.click(screen.getByRole('button', { name: 'Preview access' }))
  await waitFor(() => expect(previewRequests.length).toBe(2), { timeout: 10000 })
  expect(previewRequests[1]).toContain('agent_id=ag_narrow_r43')
  expect(screen.getByText('Write: Denied')).toBeTruthy()
}, 30000)

test('Round 43 P2-2: cold #settings-github-heading deep link focuses unavailable GitHub card heading on fast onboarding 503', async () => {
  window.history.replaceState({}, '', '/#settings-github-heading')
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, opts = {}) => {
    const u = String(url)
    if (u.includes('/v1/onboarding/state')) {
      const data = { detail: 'onboarding state unavailable' }
      return {
        ok: false,
        status: 503,
        headers: { get: (k) => (String(k).toLowerCase() === 'content-type' ? 'application/json' : null) },
        json: async () => data,
        text: async () => JSON.stringify(data),
      }
    }
    if (u.includes('/v1/team') && !u.includes('/keys') && !u.includes('/alerts')) {
      await new Promise((r) => setTimeout(r, 40))
    }
    return baseFetch(url, opts)
  }))

  render(<App />)
  await waitFor(() => {
    const heading = document.getElementById('settings-github-unavailable-heading')
    expect(heading).toBeTruthy()
    expect(document.activeElement).toBe(heading)
  }, { timeout: 15000 })
}, 30000)

test('Round 43 P2-3: initial 503 errors on Connected Agents, Org Agents, and Groups never display misleading empty-state claims', async () => {
  const { fetchMock } = makeFullAppFetch({
    meAgentsHandler: async (url) => {
      if (url.includes('/v1/me/agents')) {
        return { status: 503, data: { detail: 'Personal agents unavailable' } }
      }
      return null
    },
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 0,
          },
        }
      }
      if (url.includes('/v1/permissions/agents')) {
        return { status: 503, data: { detail: 'Org agents directory unavailable' } }
      }
      if (url.includes('/v1/permissions/groups')) {
        return { status: 503, data: { detail: 'Groups directory unavailable' } }
      }
      if (url.includes('/v1/permissions/space-grants')) {
        return { status: 200, data: { grants: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  // 1. Profile -> Connected Agents
  window.history.replaceState({}, '', '/#/profile/agents')
  const first = render(<App />)
  await screen.findByText(/Personal agents unavailable/i, {}, { timeout: 15000 })
  expect(screen.queryByText(/No connected agents yet/i)).toBeNull()
  first.unmount()

  // 2. Access -> Agents & Keys
  window.history.replaceState({}, '', '/#/access/agents')
  const second = render(<App />)
  await screen.findByText(/Org agents directory unavailable/i, {}, { timeout: 15000 })
  expect(screen.queryByText(/No registered agents in this Organization yet/i)).toBeNull()
  second.unmount()

  // 3. Access -> People & Groups
  window.history.replaceState({}, '', '/#/access/people')
  const third = render(<App />)
  await screen.findByText(/Groups directory unavailable/i, {}, { timeout: 15000 })
  expect(screen.queryByText(/No groups yet\./i)).toBeNull()
  third.unmount()
}, 30000)

test('Round 44 P2-1: Activity tab quarantine badge updates to 0 when quarantine queue refreshes empty', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  let pendingItems = [
    { quarantine_id: 'q-ext-1', item_id: 'pt-1', principal_id: 'u-1', reason: 'shadow_quarantine' },
  ]
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 1,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine')) {
        return { status: 200, data: { items: pendingItems } }
      }
      if (url.includes('/v1/permissions/audit')) {
        return { status: 200, data: { events: [] } }
      }
      if (url.includes('/v1/permissions/agents')) {
        return { status: 200, data: { agents: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  const activityTab = await screen.findByRole('tab', { name: /Activity/i }, { timeout: 15000 })
  await waitFor(() => {
    const badge = activityTab.querySelector('.access-quarantine-badge')
    expect(badge && badge.textContent).toBe('1')
  }, { timeout: 10000 })

  // External resolution clears the queue; changing the audit filter refreshes quarantine -> 0
  pendingItems = []
  fireEvent.change(screen.getByLabelText('Filter audit events'), { target: { value: 'policy_denied' } })

  await screen.findByText(/No pending quarantined writes/i, {}, { timeout: 10000 })
  await waitFor(() => {
    expect(activityTab.querySelector('.access-quarantine-badge')).toBeNull()
  }, { timeout: 10000 })
}, 30000)

test('Round 44 P2-2: PeopleGroupsMatrixPanel attributes groups vs space-grants 503 failures independently', async () => {
  // Case A: /v1/permissions/groups returns 200 [] while /v1/permissions/space-grants returns 503
  window.history.replaceState({}, '', '/#/access/people')
  let failGroups = false
  let failGrants = true
  let groupList = []
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 0,
          },
        }
      }
      if (url.includes('/v1/permissions/groups')) {
        if (failGroups) return { status: 503, data: { detail: 'Groups refresh failed' } }
        return { status: 200, data: { groups: groupList } }
      }
      if (url.includes('/v1/permissions/space-grants')) {
        if (failGrants) return { status: 503, data: { detail: 'Space grants unavailable' } }
        return { status: 200, data: { grants: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  const first = render(<App />)
  await screen.findByText(/Couldn't load existing Space grants/i, {}, { timeout: 15000 })
  // Groups succeeded with [] -> MUST show honest empty state, NEVER "Groups could not be loaded"!
  expect(screen.getByText(/No groups yet\./i)).toBeTruthy()
  expect(screen.queryByText(/Groups could not be loaded/i)).toBeNull()
  first.unmount()

  // Case B: reverse failure — /v1/permissions/groups fails 503 while /v1/permissions/space-grants returns 200
  failGroups = true
  failGrants = false
  const second = render(<App />)
  await screen.findByText(/Groups could not be loaded/i, {}, { timeout: 15000 })
  // Space grants succeeded -> MUST NOT claim Space grants failed to load!
  expect(screen.queryByText(/Couldn't load existing Space grants/i)).toBeNull()
  second.unmount()
}, 30000)

test('Round 44 P2-3: Effective Access preview disables submission and does not call /v1/permissions/effective when /v1/graphs fails', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  const effectiveCalls = []
  const { fetchMock } = makeFullAppFetch({
    graphsError: true,
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 0,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine')) return { status: 200, data: { items: [] } }
      if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      if (url.includes('/v1/permissions/effective')) {
        effectiveCalls.push(url)
        return { status: 200, data: { can_read: true } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  const previewBtn = await screen.findByRole('button', { name: 'Preview access' }, { timeout: 15000 })
  await screen.findByText(/Couldn't load graphs/i, {}, { timeout: 10000 })
  await waitFor(() => {
    const memberSelect = screen.getByLabelText('Preview member')
    expect(memberSelect.value).toBeTruthy()
  }, { timeout: 10000 })
  expect(previewBtn.disabled).toBe(true)
  expect(screen.getByLabelText('Preview graph').disabled).toBe(true)

  fireEvent.click(previewBtn)
  await new Promise((r) => setTimeout(r, 30))
  expect(effectiveCalls).toHaveLength(0)
}, 30000)

test('Round 44 P2-4: selecting Agent session recording from picker focuses unavailable alert instead of body on onboarding 503', async () => {
  window.history.replaceState({}, '', '/#/settings/integrations')
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, opts = {}) => {
    const u = String(url)
    if (u.includes('/v1/onboarding/state')) {
      const data = { detail: 'onboarding state unavailable' }
      return {
        ok: false,
        status: 503,
        headers: { get: (k) => (String(k).toLowerCase() === 'content-type' ? 'application/json' : null) },
        json: async () => data,
        text: async () => JSON.stringify(data),
      }
    }
    return baseFetch(url, opts)
  }))

  render(<App />)
  const connectBtn = await screen.findByRole('button', { name: '+ Connect data source' }, { timeout: 15000 })
  await screen.findByText(/Couldn't load data sources/i, {}, { timeout: 10000 })

  connectBtn.focus()
  fireEvent.click(connectBtn)
  const pickerSessions = await waitFor(() => {
    const el = document.querySelector('[data-picker-source="agent_sessions"]')
    expect(el).toBeTruthy()
    return el
  })
  fireEvent.click(pickerSessions)

  await waitFor(() => {
    expect(screen.queryByRole('dialog')).toBeNull()
    const unavailableAlert = document.getElementById('memory-sources-unavailable-alert')
    expect(unavailableAlert).toBeTruthy()
    expect(document.activeElement).toBe(unavailableAlert)
  }, { timeout: 10000 })
}, 30000)

test('Round 45 P2-1: retrying failed Groups preserves selected member and unsaved Space permission edits', async () => {
  window.history.replaceState({}, '', '/#/access/people')
  let groupsFail = true
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-alpha', name: 'Alpha Space', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 0,
          },
        }
      }
      if (url.includes('/v1/permissions/groups')) {
        if (groupsFail) return { status: 503, data: { detail: 'groups down' } }
        return {
          status: 200,
          data: {
            groups: [{ group_id: 'grp_sales', name: 'Sales', member_count: 1 }],
          },
        }
      }
      if (url.includes('/v1/permissions/space-grants')) {
        return { status: 200, data: { grants: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText(/Groups could not be loaded — try again\./i, {}, { timeout: 15000 })
  const expandBtns = await screen.findAllByRole('button', { name: /Expand spaces for/i }, { timeout: 10000 })
  fireEvent.click(expandBtns[0])
  const alphaRead = (await screen.findAllByLabelText(/Alpha Space — Read/i, {}, { timeout: 10000 }))[0]
  expect(alphaRead.checked).toBe(false)
  fireEvent.click(alphaRead)
  expect(alphaRead.checked).toBe(true)

  groupsFail = false
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }))

  await screen.findByText('Sales', { selector: 'strong' }, { timeout: 10000 })
  const principalSelect = screen.getByLabelText('Select person or group')
  expect(principalSelect.value).toBe('user:11111111-1111-1111-1111-111111111111')
  expect(screen.getAllByLabelText(/Alpha Space — Read/i)[0].checked).toBe(true)
}, 30000)

test('Round 45 P2-2: delayed /v1/permissions/config never restores a stale quarantine badge over an empty queue', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  let resolveConfig = null
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        return await new Promise((resolve) => {
          resolveConfig = () => resolve({
            status: 200,
            data: {
              org_id: 'org-r8',
              entitled: true,
              enabled: true,
              mode: 'enforce',
              spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
              public_endpoints: [],
              pending_quarantine_count: 1,
            },
          })
        })
      }
      if (url.includes('/v1/permissions/quarantine')) {
        return { status: 200, data: { items: [] } }
      }
      if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText(/No pending quarantined writes\./i, {}, { timeout: 15000 })
  await waitFor(() => expect(typeof resolveConfig).toBe('function'))
  resolveConfig()

  // Switch to Graphs & Spaces to confirm the delayed /v1/permissions/config response hydrated,
  // while verifying the Activity tab badge never reverted to the stale pending_quarantine_count: 1.
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (1)', {}, { timeout: 10000 })
  const activityTab = screen.getByRole('tab', { name: /^Activity/i })
  expect(activityTab.querySelector('.access-quarantine-badge')).toBeNull()
}, 30000)

test('Round 45 P2-3: AccessActivityPanel preserves successful Quarantine or Audit data when the sibling request fails 503', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  let auditFail = false
  let quarantineFail = false
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 1,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine')) {
        if (quarantineFail) return { status: 503, data: { detail: 'quarantine down' } }
        return {
          status: 200,
          data: {
            items: [{ quarantine_id: 'q_r45', item_id: 'Point Q45', scope_id: 'sp-eng', reason: 'quarantine_write' }],
          },
        }
      }
      if (url.includes('/v1/permissions/audit')) {
        if (auditFail) return { status: 503, data: { detail: 'audit down' } }
        return {
          status: 200,
          data: {
            events: [{ event_id: 'ev_r45', event_type: 'policy_denied', reason: 'blocked_scope' }],
          },
        }
      }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('Point Q45', {}, { timeout: 15000 })
  await screen.findByText('blocked_scope', {}, { timeout: 10000 })

  // Audit fails 503 while Quarantine succeeds
  auditFail = true
  fireEvent.change(screen.getByLabelText('Filter audit events'), { target: { value: 'policy_denied' } })
  await screen.findByText('Could not load audit log.', {}, { timeout: 10000 })
  expect(screen.getByText('Point Q45')).toBeTruthy()
  expect(screen.queryByText('Could not load pending quarantined writes.')).toBeNull()

  // Reverse: Quarantine fails 503 while Audit succeeds
  auditFail = false
  quarantineFail = true
  fireEvent.change(screen.getByLabelText('Filter audit events'), { target: { value: '' } })
  await screen.findByText('Could not load pending quarantined writes.', {}, { timeout: 10000 })
  expect(screen.getByText('blocked_scope')).toBeTruthy()
  expect(screen.queryByText('Could not load audit log.')).toBeNull()
}, 30000)

test('Round 45 P2-4: expanding and collapsing Share in PermissionMatrix preserves keyboard focus on the toggle button', async () => {
  window.history.replaceState({}, '', '/#/access/people')
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-alpha', name: 'Alpha Space', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 0,
          },
        }
      }
      if (url.includes('/v1/permissions/groups')) return { status: 200, data: { groups: [] } }
      if (url.includes('/v1/permissions/space-grants')) return { status: 200, data: { grants: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  const shareBtn = await screen.findByRole('button', { name: /Share ▾/i }, { timeout: 15000 })
  shareBtn.focus()
  expect(document.activeElement).toBe(shareBtn)

  fireEvent.click(shareBtn)
  await waitFor(() => expect(shareBtn.getAttribute('aria-expanded')).toBe('true'))
  expect(shareBtn.isConnected).toBe(true)
  expect(document.activeElement).toBe(shareBtn)

  fireEvent.click(shareBtn)
  await waitFor(() => expect(shareBtn.getAttribute('aria-expanded')).toBe('false'))
  expect(shareBtn.isConnected).toBe(true)
  expect(document.activeElement).toBe(shareBtn)
}, 30000)

test('Round 45 P2-5: OrgAgentsDirectoryPanel shows unavailability instead of empty directory on /v1/permissions/agents 404 and 501', async () => {
  for (const status of [404, 501]) {
    window.history.replaceState({}, '', '/#/access/agents')
    const { fetchMock } = makeFullAppFetch({
      permConfigHandler: async (url) => {
        if (url.includes('/v1/permissions/config')) {
          return {
            status: 200,
            data: {
              org_id: 'org-r8',
              entitled: true,
              enabled: true,
              mode: 'enforce',
              spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
              public_endpoints: [],
              pending_quarantine_count: 0,
            },
          }
        }
        if (url.includes('/v1/permissions/agents')) {
          return { status, data: { detail: 'unsupported' } }
        }
        return null
      },
    })
    vi.stubGlobal('fetch', fetchMock)

    const view = render(<App />)
    await screen.findByText(/Organization agent directory is unavailable for this organization\./i, {}, { timeout: 15000 })
    expect(screen.queryByText(/No registered agents in this Organization yet\./i)).toBeNull()
    view.unmount()
  }
}, 30000)

test('Round 46 P2-1: Activity tab quarantine badge stays authoritative on config 503 and after off-tab approval', async () => {
  // Scenario A: /v1/permissions/config returns 503 while /v1/permissions/quarantine returns 1 item
  window.history.replaceState({}, '', '/#/access/activity')
  const { fetchMock: fetchA } = makeFullAppFetch({
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        return { status: 503, data: { detail: 'config temporarily unavailable' } }
      }
      if (url.includes('/v1/permissions/quarantine')) {
        return {
          status: 200,
          data: {
            items: [{ quarantine_id: 'q_r46_a', item_id: 'Point Q46A', scope_id: 'sp-eng', reason: 'quarantine_write' }],
          },
        }
      }
      if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchA)

  const viewA = render(<App />)
  await screen.findByText('Point Q46A', {}, { timeout: 15000 })
  await waitFor(() => {
    const badge = screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')
    expect(badge?.textContent).toBe('1')
  })
  viewA.unmount()

  // Scenario B: Approve only pending item, switch to Graphs & Spaces, fail config refresh with 503 -> badge clears to 0
  window.history.replaceState({}, '', '/#/access/activity')
  let resolveDecision = null
  let failConfigRefresh = false
  const { fetchMock: fetchB } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config')) {
        if (failConfigRefresh) {
          return { status: 503, data: { detail: 'config refresh failed' } }
        }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 1,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine/q_r46_b/decision') && method === 'POST') {
        await new Promise((resolve) => { resolveDecision = resolve })
        return { status: 200, data: { ok: true } }
      }
      if (url.includes('/v1/permissions/quarantine')) {
        return {
          status: 200,
          data: {
            items: [{ quarantine_id: 'q_r46_b', item_id: 'Point Q46B', scope_id: 'sp-eng', reason: 'quarantine_write' }],
          },
        }
      }
      if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchB)

  const viewB = render(<App />)
  await screen.findByText('Point Q46B', {}, { timeout: 15000 })
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('1')
  })

  fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(typeof resolveDecision).toBe('function'))
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (1)', {}, { timeout: 10000 })

  failConfigRefresh = true
  resolveDecision()
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')).toBeNull()
  }, { timeout: 10000 })
  viewB.unmount()
}, 30000)

test('Round 46 P2-2: proxy-wrapped HTTP 503 with upstream_status 501 renders unavailable states across permission panels', async () => {
  const proxy501 = () => ({
    status: 503,
    data: {
      error: 'upstream_unavailable',
      upstream_status: 501,
      detail: 'RAW_UPSTREAM_501_DIAGNOSTIC',
    },
  })
  const makeConfig = () => ({
    status: 200,
    data: {
      org_id: 'org-r8',
      entitled: true,
      enabled: true,
      mode: 'enforce',
      spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
      public_endpoints: [],
      pending_quarantine_count: 0,
    },
  })
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) return makeConfig()
      if (url.includes('/v1/permissions/agents')) return proxy501()
      if (url.includes('/v1/permissions/groups')) return proxy501()
      if (url.includes('/v1/permissions/space-grants')) return proxy501()
      if (url.includes('/v1/permissions/quarantine')) return proxy501()
      if (url.includes('/v1/permissions/audit')) return proxy501()
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  await screen.findByText(/Organization agent directory is unavailable for this organization\./i, {}, { timeout: 15000 })
  expect(screen.queryByText(/RAW_UPSTREAM_501_DIAGNOSTIC/i)).toBeNull()
  expect(screen.queryByText(/click Refresh to try again/i)).toBeNull()

  fireEvent.click(screen.getByRole('tab', { name: 'People & Groups' }))
  await screen.findByText(/Groups are not available for this organization yet\./i, {}, { timeout: 10000 })
  expect(screen.getAllByText(/Space permissions are not available for this organization yet\./i).length).toBeGreaterThan(0)
  expect(screen.queryByText(/RAW_UPSTREAM_501_DIAGNOSTIC/i)).toBeNull()
  expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull()

  fireEvent.click(screen.getByRole('tab', { name: /^Activity/i }))
  await screen.findByText('Pending quarantine queue is unavailable.', {}, { timeout: 10000 })
  expect(screen.getByText('Audit log is unavailable.')).toBeTruthy()
  expect(screen.queryByText(/RAW_UPSTREAM_501_DIAGNOSTIC/i)).toBeNull()
}, 30000)

test('Round 46 P2-3: AccessActivityPanel warns explicitly when /v1/permissions/agents returns 404 or 501 while an agent is selected', async () => {
  for (const failStatus of [404, 501]) {
    window.history.replaceState({}, '', '/#/access/activity')
    let failAgents = false
    const { fetchMock } = makeFullAppFetch({
      permConfigHandler: async (url) => {
        if (url.includes('/v1/permissions/config')) {
          return {
            status: 200,
            data: {
              org_id: 'org-r8',
              entitled: true,
              enabled: true,
              mode: 'enforce',
              spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
              public_endpoints: [],
              pending_quarantine_count: 0,
            },
          }
        }
        if (url.includes('/v1/permissions/quarantine')) return { status: 200, data: { items: [] } }
        if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
        if (url.includes('/v1/permissions/agents')) {
          if (failAgents) return { status: failStatus, data: { detail: 'unsupported' } }
          return { status: 200, data: { agents: [{ agent_id: 'ag_r46', name: 'Agent R46', status: 'active' }] } }
        }
        return null
      },
    })
    vi.stubGlobal('fetch', fetchMock)

    const view = render(<App />)
    const agentSelect = await screen.findByLabelText('Preview agent', {}, { timeout: 15000 })
    await waitFor(() => {
      expect(Array.from(agentSelect.options).some((o) => o.value === 'ag_r46')).toBe(true)
    })
    fireEvent.change(agentSelect, { target: { value: 'ag_r46' } })
    expect(agentSelect.value).toBe('ag_r46')

    failAgents = true
    fireEvent.change(screen.getByLabelText('Filter audit events'), { target: { value: 'policy_denied' } })

    await screen.findByText(/Organization agent directory is unavailable — previously loaded agent selection may be outdated\./i, {}, { timeout: 10000 })
    expect(screen.getByLabelText('Preview agent').value).toBe('ag_r46')
    view.unmount()
  }
}, 30000)

test('Round 46 P2-4: ConnectedAgentsPanel preserves keyboard focus across Revoke and Widen confirmation open and cancel', async () => {
  const agentRow = {
    agent_id: 'ag_focus_r46',
    org_id: 'org-1',
    org_name: 'Acme',
    kind: 'oauth',
    label: 'Focus Bot',
    status: 'active',
    capabilities: ['read'],
    graph_scope: { mode: 'selected', graphs: { g_1: ['read'] } },
    allowed_actions: ['read', 'write', 'delete'],
    allow_all_graphs: true,
    space_enforcement_enabled: false,
  }
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && (!opts.method || opts.method === 'GET')) {
      return { agents: [agentRow] }
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      currentOrgName="Acme"
      currentOrgGraphs={[{ graph_id: 'g_1', name: 'Main', status: 'active' }]}
      teams={[{ org_id: 'org-1', org_name: 'Acme', role: 'owner', plan: 'free' }]}
    />,
  )

  const revokeBtn = await screen.findByRole('button', { name: 'Revoke' }, { timeout: 10000 })
  revokeBtn.focus()
  fireEvent.click(revokeBtn)

  await waitFor(() => {
    const cancelBtn = screen.getByRole('button', { name: 'Cancel' })
    expect(cancelBtn.closest('.ca-inline-confirm')).toBeTruthy()
    expect(document.activeElement).toBe(cancelBtn)
  })

  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  await waitFor(() => {
    const restoredRevoke = screen.getByRole('button', { name: 'Revoke' })
    expect(document.activeElement).toBe(restoredRevoke)
  })

  // Open editor, widen from read -> read+write, click Save permissions -> focus moves into widen confirmation
  fireEvent.click(screen.getByRole('button', { name: 'Edit permissions' }))
  const writeBox = await screen.findByLabelText('Main — Write')
  fireEvent.click(writeBox)
  const saveBtn = screen.getByRole('button', { name: 'Save permissions' })
  saveBtn.focus()
  fireEvent.click(saveBtn)

  await waitFor(() => {
    const confirmBox = document.querySelector('.ca-widen-confirm')
    expect(confirmBox).toBeTruthy()
    expect(confirmBox.contains(document.activeElement)).toBe(true)
    expect(document.activeElement).not.toBe(document.body)
  })

  const widenCancel = within(document.querySelector('.ca-widen-confirm')).getByRole('button', { name: 'Cancel' })
  widenCancel.focus()
  fireEvent.click(widenCancel)

  await waitFor(() => {
    const restoredSave = screen.getByRole('button', { name: 'Save permissions' })
    expect(document.activeElement).toBe(restoredSave)
  })
}, 20000)

test('Round 46 P2-5: GitHub configuration Done restores keyboard focus to the initiating directory control', async () => {
  window.history.replaceState({}, '', '/#/settings/integrations')
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  const githubRow = await waitFor(() => {
    const el = document.querySelector('[data-integration-row="github"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 15000 })
  const dirBtn = within(githubRow).getByRole('button')
  dirBtn.focus()
  fireEvent.click(dirBtn)

  const doneBtn = await screen.findByRole('button', { name: 'Done' }, { timeout: 10000 })
  doneBtn.focus()
  expect(document.activeElement).toBe(doneBtn)
  fireEvent.click(doneBtn)

  await waitFor(() => {
    expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
    expect(document.activeElement).toBe(dirBtn)
  })
  await new Promise((r) => setTimeout(r, 100))
  expect(document.activeElement).toBe(dirBtn)
}, 30000)

test('Round 47 P2-2: Activity quarantine badge never double-decrements when a queue refresh already removed the approved item', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  let resolveApproveFirst = null
  let failConfigRefresh = false
  let serverQuarantine = [
    { quarantine_id: 'q_r47_1', item_id: 'Point R47-1', scope_id: 'sp-eng', reason: 'quarantine_write' },
    { quarantine_id: 'q_r47_2', item_id: 'Point R47-2', scope_id: 'sp-eng', reason: 'quarantine_write' },
  ]
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config')) {
        if (failConfigRefresh) return { status: 503, data: { detail: 'config refresh down' } }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 2,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine/q_r47_1/decision') && method === 'POST') {
        // Server processes approval immediately, while HTTP response is delayed
        serverQuarantine = serverQuarantine.filter((item) => item.quarantine_id !== 'q_r47_1')
        await new Promise((resolve) => { resolveApproveFirst = resolve })
        return { status: 200, data: { ok: true } }
      }
      if (url.includes('/v1/permissions/quarantine')) {
        return { status: 200, data: { items: serverQuarantine.map((q) => ({ ...q })) } }
      }
      if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('Point R47-1', {}, { timeout: 15000 })
  await screen.findByText('Point R47-2')
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('2')
  })

  // Approve first item and hold its POST response
  const firstRow = screen.getByText('Point R47-1').closest('.adv-list-row')
  fireEvent.click(within(firstRow).getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(typeof resolveApproveFirst).toBe('function'))

  // Trigger overlapping queue refresh via audit filter -> returns only Point R47-2 (badge drops 2 -> 1)
  fireEvent.change(screen.getByLabelText('Filter audit events'), { target: { value: 'policy_denied' } })
  await waitFor(() => {
    expect(screen.queryByText('Point R47-1')).toBeNull()
    expect(screen.getByText('Point R47-2')).toBeTruthy()
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('1')
  }, { timeout: 10000 })

  // Switch to Graphs & Spaces, release delayed approval POST, fail config refresh -> badge MUST remain 1 (never 0)
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  await screen.findByText('Spaces (1)', {}, { timeout: 10000 })
  failConfigRefresh = true
  resolveApproveFirst()
  await new Promise((r) => setTimeout(r, 60))

  const badge = screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')
  expect(badge?.textContent).toBe('1')
}, 30000)

test('Round 47 P2-3: cancelling widening during an in-flight Refresh keeps focus off body and restores Save once enabled', async () => {
  const agentRow = {
    agent_id: 'ag_r47_ref',
    org_id: 'org-1',
    org_name: 'Acme',
    kind: 'oauth',
    label: 'Refresh Focus Bot',
    status: 'active',
    capabilities: ['read'],
    graph_scope: { mode: 'selected', graphs: { g_1: ['read'] } },
    allowed_actions: ['read', 'write', 'delete'],
    allow_all_graphs: true,
    space_enforcement_enabled: false,
  }
  let getCalls = 0
  let resolveSecondGet = null
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && (!opts.method || opts.method === 'GET')) {
      getCalls += 1
      if (getCalls === 2) {
        return await new Promise((resolve) => {
          resolveSecondGet = () => resolve({ agents: [agentRow] })
        })
      }
      return { agents: [agentRow] }
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      currentOrgName="Acme"
      currentOrgGraphs={[{ graph_id: 'g_1', name: 'Main', status: 'active' }]}
      teams={[{ org_id: 'org-1', org_name: 'Acme', role: 'owner', plan: 'free' }]}
    />,
  )

  fireEvent.click(await screen.findByRole('button', { name: 'Edit permissions' }, { timeout: 10000 }))
  fireEvent.click(await screen.findByLabelText('Main — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  const widenBox = await waitFor(() => {
    const el = document.querySelector('.ca-widen-confirm')
    expect(el).toBeTruthy()
    return el
  })

  // Start Refresh and hold its response
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
  await waitFor(() => expect(typeof resolveSecondGet).toBe('function'))

  // Cancel widening while Refresh keeps Save disabled -> focus MUST NOT drop to body
  const widenCancel = within(widenBox).getByRole('button', { name: 'Cancel' })
  widenCancel.focus()
  fireEvent.click(widenCancel)
  await waitFor(() => {
    expect(document.querySelector('.ca-widen-confirm')).toBeNull()
    expect(document.activeElement).not.toBe(document.body)
    expect(document.activeElement?.tagName).toBe('BUTTON')
  })

  // Complete Refresh -> focus restores to now-enabled Save permissions button
  resolveSecondGet()
  await waitFor(() => {
    const saveBtn = screen.getByRole('button', { name: 'Save permissions' })
    expect(saveBtn.disabled).toBe(false)
    expect(document.activeElement).toBe(saveBtn)
  }, { timeout: 5000 })
}, 20000)

test('Round 47 P2-4: successful Confirm & widen and Confirm revoke on last agent preserve keyboard focus', async () => {
  let storedAgent = {
    agent_id: 'ag_r47_ok',
    org_id: 'org-1',
    org_name: 'Acme',
    kind: 'oauth',
    label: 'Confirm Focus Bot',
    status: 'active',
    capabilities: ['read'],
    graph_scope: { mode: 'selected', graphs: { g_1: ['read'] } },
    allowed_actions: ['read', 'write', 'delete'],
    allow_all_graphs: true,
    space_enforcement_enabled: false,
  }
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && (!opts.method || opts.method === 'GET')) {
      return { agents: storedAgent ? [storedAgent] : [] }
    }
    if (path === '/v1/me/agents/ag_r47_ok' && opts.method === 'PATCH') {
      storedAgent = {
        ...storedAgent,
        capabilities: ['read', 'write'],
        graph_scope: { mode: 'selected', graphs: { g_1: ['read', 'write'] } },
      }
      return { agent: storedAgent }
    }
    if (path === '/v1/me/agents/ag_r47_ok' && opts.method === 'DELETE') {
      storedAgent = null
      return { revoked: true }
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      currentOrgName="Acme"
      currentOrgGraphs={[{ graph_id: 'g_1', name: 'Main', status: 'active' }]}
      teams={[{ org_id: 'org-1', org_name: 'Acme', role: 'owner', plan: 'free' }]}
    />,
  )

  // Part A: Successful Confirm & widen returns focus to Edit permissions
  fireEvent.click(await screen.findByRole('button', { name: 'Edit permissions' }, { timeout: 10000 }))
  fireEvent.click(await screen.findByLabelText('Main — Write'))
  fireEvent.click(screen.getByRole('button', { name: 'Save permissions' }))
  const confirmWidenBtn = await screen.findByRole('button', { name: 'Confirm & widen' })
  confirmWidenBtn.focus()
  fireEvent.click(confirmWidenBtn)

  await waitFor(() => {
    expect(document.querySelector('[data-agent-editor="ag_r47_ok"]')).toBeNull()
    const editBtn = screen.getByRole('button', { name: 'Edit permissions' })
    expect(editBtn.disabled).toBe(false)
    expect(document.activeElement).toBe(editBtn)
  }, { timeout: 5000 })

  // Part B: Successful Confirm revoke on last agent returns focus to Refresh (not body)
  const revokeBtn = screen.getByRole('button', { name: 'Revoke' })
  revokeBtn.focus()
  fireEvent.click(revokeBtn)
  const confirmRevokeBtn = await screen.findByRole('button', { name: 'Confirm revoke' })
  confirmRevokeBtn.focus()
  fireEvent.click(confirmRevokeBtn)

  await waitFor(() => {
    expect(screen.queryByRole('button', { name: 'Revoke' })).toBeNull()
    const refreshBtn = screen.getByRole('button', { name: 'Refresh' })
    expect(document.activeElement).toBe(refreshBtn)
  }, { timeout: 5000 })
}, 20000)

test('Round 47 P2-5: Settings and Graphs & Access tablists use roving tabindex and arrow-key navigation', async () => {
  // Part A: Graphs & Access sub-tabs (#/access/activity)
  window.history.replaceState({}, '', '/#/access/activity')
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url) => {
      if (url.includes('/v1/permissions/config')) {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: 0,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine')) return { status: 200, data: { items: [] } }
      if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  const viewA = render(<App />)
  const activityTab = await screen.findByRole('tab', { name: /^Activity/i }, { timeout: 15000 })
  const accessTabs = Array.from(document.querySelectorAll('[data-access-subtab]'))
  expect(accessTabs.map((t) => t.tabIndex)).toEqual([-1, -1, -1, 0])

  activityTab.focus()
  fireEvent.keyDown(activityTab, { key: 'ArrowLeft' })
  await waitFor(() => {
    const agentsTab = screen.getByRole('tab', { name: 'Agents & Keys' })
    expect(agentsTab.getAttribute('aria-selected')).toBe('true')
    expect(agentsTab.tabIndex).toBe(0)
    expect(document.activeElement).toBe(agentsTab)
  })
  viewA.unmount()

  // Part B: Settings sidebar categories (#/settings/integrations)
  window.history.replaceState({}, '', '/#/settings/integrations')
  const viewB = render(<App />)
  const integrationsTab = await screen.findByRole('tab', { name: 'Integrations' }, { timeout: 15000 })
  const settingsTabs = Array.from(document.querySelectorAll('[data-settings-section]'))
  expect(settingsTabs.map((t) => t.tabIndex)).toEqual([0, -1, -1, -1])

  integrationsTab.focus()
  fireEvent.keyDown(integrationsTab, { key: 'ArrowDown' })
  await waitFor(() => {
    const billingTab = screen.getByRole('tab', { name: 'Billing & Usage' })
    expect(billingTab.getAttribute('aria-selected')).toBe('true')
    expect(billingTab.tabIndex).toBe(0)
    expect(document.activeElement).toBe(billingTab)
  })

  const billingTab = screen.getByRole('tab', { name: 'Billing & Usage' })
  fireEvent.keyDown(billingTab, { key: 'ArrowRight' })
  await waitFor(() => {
    const generalTab = screen.getByRole('tab', { name: 'General & Policies' })
    expect(generalTab.getAttribute('aria-selected')).toBe('true')
    expect(generalTab.tabIndex).toBe(0)
    expect(document.activeElement).toBe(generalTab)
  })
  viewB.unmount()
}, 30000)

test('Round 48 P1-1: deleting a Space and revoking a Public Endpoint require explicit confirmation before issuing DELETE', async () => {
  const spaceDeletes = []
  const endpointDeletes = []
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: null,
            spaces: [
              { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true },
              { scope_id: 'guide', name: 'User Guide', preset: 'org_open', is_public_queryable: true },
            ],
            public_endpoints: [
              {
                key_id: 'pk_r48',
                public_slug: 'docs-api',
                label: 'Docs API',
                graph_id: 'default',
                allowed_scope_ids: ['guide'],
                query_url: 'https://api.example.com/public/docs-api',
                revoked_at: null,
              },
            ],
            pending_quarantine_count: 0,
          },
        }
      }
      if (url.includes('/v1/permissions/spaces/docs') && method === 'DELETE') {
        spaceDeletes.push(url)
        return { status: 200, data: { deleted: true } }
      }
      if (url.includes('/v1/permissions/public-endpoints/pk_r48') && method === 'DELETE') {
        endpointDeletes.push(url)
        return { status: 200, data: { revoked: true } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  const spaceRow = (await screen.findByText('Public Docs', { selector: 'strong' }, { timeout: 15000 })).closest('.adv-list-row')
  const delBtn = within(spaceRow).getByRole('button', { name: 'Delete' })
  delBtn.focus()
  fireEvent.click(delBtn)

  // First click MUST NOT send DELETE and must focus Cancel
  expect(spaceDeletes).toHaveLength(0)
  const spaceCancel = await within(spaceRow).findByRole('button', { name: 'Cancel' })
  await waitFor(() => expect(document.activeElement).toBe(spaceCancel))
  fireEvent.click(spaceCancel)
  await waitFor(() => expect(document.activeElement).toBe(within(spaceRow).getByRole('button', { name: 'Delete' })))
  expect(spaceDeletes).toHaveLength(0)

  // Arm again and confirm -> sends exactly one DELETE
  fireEvent.click(within(spaceRow).getByRole('button', { name: 'Delete' }))
  fireEvent.click(await within(spaceRow).findByRole('button', { name: 'Confirm delete' }))
  await waitFor(() => expect(spaceDeletes).toHaveLength(1))

  // Switch to Agents & Keys and verify Public Endpoint Revoke also requires confirmation
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  const epRow = (await screen.findByText('Docs API', { selector: 'strong' }, { timeout: 10000 })).closest('.adv-list-row')
  const revBtn = within(epRow).getByRole('button', { name: 'Revoke' })
  revBtn.focus()
  fireEvent.click(revBtn)

  expect(endpointDeletes).toHaveLength(0)
  const epCancel = await within(epRow).findByRole('button', { name: 'Cancel' })
  await waitFor(() => expect(document.activeElement).toBe(epCancel))
  fireEvent.click(epCancel)
  await waitFor(() => expect(document.activeElement).toBe(within(epRow).getByRole('button', { name: 'Revoke' })))
  expect(endpointDeletes).toHaveLength(0)

  fireEvent.click(within(epRow).getByRole('button', { name: 'Revoke' }))
  fireEvent.click(await within(epRow).findByRole('button', { name: 'Confirm revoke' }))
  await waitFor(() => expect(endpointDeletes).toHaveLength(1))
}, 30000)

test('Round 48 P2-1: single active graph in Shadow mode with unscoped items requires confirmation before Enforce PUT', async () => {
  const putPayloads = []
  const mutate = vi.fn(async (path, body, method) => {
    if (path === 'config' && method === 'PUT') putPayloads.push(body)
    return { ok: true }
  })
  render(
    <SpacesAccessPanel
      config={{
        entitled: true,
        enabled: true,
        mode: 'shadow',
        default_space_id: null,
        unscoped_item_count: 12,
        spaces: [{ scope_id: 'docs', name: 'Docs', preset: 'team_scoped' }],
      }}
      loading={false}
      error=""
      graphs={[{ graph_id: 'g_only', kind: 'default', name: 'Only Graph' }]}
      graphsStatus="ok"
      selectedGraphId="g_only"
      mutate={mutate}
      onReload={() => {}}
    />,
  )

  fireEvent.change(screen.getByLabelText('Rollout mode'), { target: { value: 'enforce' } })
  expect(screen.getByText(/12 untagged items/i)).toBeTruthy()
  const saveBtn = screen.getByRole('button', { name: 'Save rules' })
  expect(saveBtn.disabled).toBe(true)
  fireEvent.submit(saveBtn.closest('form'))
  await Promise.resolve()
  expect(putPayloads).toHaveLength(0)

  fireEvent.click(screen.getByLabelText(/Confirm organization-wide enforcement/i))
  expect(saveBtn.disabled).toBe(false)
  fireEvent.click(saveBtn)
  await waitFor(() => expect(putPayloads).toHaveLength(1))
  expect(putPayloads[0].mode).toBe('enforce')
}, 15000)

test('Round 48 P2-2: deleting the last Space of a public endpoint reconciles its one-time key, creation notice, and Create button', async () => {
  let serverSpaces = [
    { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true },
    { scope_id: 'guide', name: 'User Guide', preset: 'org_open', is_public_queryable: true },
  ]
  let serverEndpoints = []
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: null,
            spaces: serverSpaces.map((s) => ({ ...s })),
            public_endpoints: serverEndpoints.map((ep) => ({ ...ep })),
            pending_quarantine_count: 0,
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        const created = {
          key_id: 'pk_docs_only',
          public_slug: body.public_slug,
          label: body.label,
          graph_id: body.graph_id || 'default',
          allowed_scope_ids: body.allowed_scope_ids,
          query_url: `https://api.example.com/public/${body.public_slug}`,
          api_key: 'demo-key-111',
          revoked_at: null,
        }
        serverEndpoints = [created]
        return { status: 200, data: created }
      }
      if (url.includes('/v1/permissions/spaces/docs') && method === 'DELETE') {
        serverSpaces = serverSpaces.filter((s) => s.scope_id !== 'docs')
        serverEndpoints = []
        return { status: 200, data: { deleted: true } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  fireEvent.click(await screen.findByLabelText('Public Docs', {}, { timeout: 15000 }))
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'docs-only' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Docs Only API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))
  await screen.findByText('demo-key-111')
  expect(screen.getByText(/Public endpoint "docs-only" created/i)).toBeTruthy()

  // Delete docs under Graphs & Spaces
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const docsRow = (await screen.findByText('Public Docs', { selector: 'strong' }, { timeout: 10000 })).closest('.adv-list-row')
  fireEvent.click(within(docsRow).getByRole('button', { name: 'Delete' }))
  fireEvent.click(await within(docsRow).findByRole('button', { name: 'Confirm delete' }))
  await screen.findByText(/Space "Public Docs" removed/i)
  await screen.findByText('Spaces (1)')

  // Return to Agents & Keys: stale one-time key & create notice MUST be gone and Create endpoint re-enabled
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  await screen.findByText('No active public read endpoints.')
  expect(screen.queryByText('demo-key-111')).toBeNull()
  expect(screen.queryByText(/Public endpoint "docs-only" created/i)).toBeNull()
  fireEvent.click(screen.getByLabelText('User Guide'))
  expect(screen.getByRole('button', { name: 'Create endpoint' }).disabled).toBe(false)
}, 30000)

test('Round 48 P2-3: graph switch config load preserves quarantine item reconciliation and never double-decrements badge', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  let resolveApproveFirst = null
  let failConfigRefresh = false
  let serverPendingCount = 2
  let serverQuarantine = [
    { quarantine_id: 'q_r48_1', item_id: 'Point R48-1', scope_id: 'sp-eng', reason: 'quarantine_write' },
    { quarantine_id: 'q_r48_2', item_id: 'Point R48-2', scope_id: 'sp-eng', reason: 'quarantine_write' },
  ]
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        if (failConfigRefresh) return { status: 503, data: { detail: 'config refresh failed' } }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: serverPendingCount,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine/q_r48_1/decision') && method === 'POST') {
        serverQuarantine = serverQuarantine.filter((item) => item.quarantine_id !== 'q_r48_1')
        serverPendingCount = 1
        await new Promise((resolve) => { resolveApproveFirst = resolve })
        return { status: 200, data: { ok: true } }
      }
      if (url.includes('/v1/permissions/quarantine') && method === 'GET') {
        return { status: 200, data: { items: serverQuarantine.map((q) => ({ ...q })) } }
      }
      if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('Point R48-1', {}, { timeout: 15000 })
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('2')
  })

  // Approve first item (delayed POST), refresh Activity -> remaining item [q_r48_2] (badge 1)
  const firstRow = screen.getByText('Point R48-1').closest('.adv-list-row')
  fireEvent.click(within(firstRow).getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(typeof resolveApproveFirst).toBe('function'))
  fireEvent.change(screen.getByLabelText('Filter audit events'), { target: { value: 'policy_denied' } })
  await waitFor(() => {
    expect(screen.queryByText('Point R48-1')).toBeNull()
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('1')
  }, { timeout: 10000 })

  // Switch to Graphs & Spaces and switch to the second graph (triggers fresh /config returning count 1)
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const graphSel = await screen.findByLabelText('Spaces graph filter', {}, { timeout: 10000 })
  const secondGraphOpt = Array.from(graphSel.options).find((o) => o.value !== graphSel.value)
  expect(secondGraphOpt).toBeTruthy()
  fireEvent.change(graphSel, { target: { value: secondGraphOpt.value } })
  await new Promise((r) => setTimeout(r, 40))

  // Release delayed approval POST and fail subsequent config refresh with 503 -> badge MUST stay 1!
  failConfigRefresh = true
  resolveApproveFirst()
  await new Promise((r) => setTimeout(r, 60))
  expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('1')
}, 30000)

test('Round 48 P2-4: delayed agent A save or revoke completion never steals focus from agent B open confirmation', async () => {
  let resolveAPatch = null
  let agentsState = [
    {
      agent_id: 'ag_r48_a',
      org_id: 'org-1',
      org_name: 'Acme',
      kind: 'oauth',
      label: 'Agent Alpha',
      status: 'active',
      capabilities: ['read'],
      graph_scope: { mode: 'selected', graphs: { g_1: ['read'] } },
      allowed_actions: ['read', 'write'],
      allow_all_graphs: true,
      space_enforcement_enabled: false,
    },
    {
      agent_id: 'ag_r48_b',
      org_id: 'org-1',
      org_name: 'Acme',
      kind: 'oauth',
      label: 'Agent Beta',
      status: 'active',
      capabilities: ['read'],
      graph_scope: { mode: 'selected', graphs: { g_1: ['read'] } },
      allowed_actions: ['read', 'write'],
      allow_all_graphs: true,
      space_enforcement_enabled: false,
    },
  ]
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && (!opts.method || opts.method === 'GET')) {
      return { agents: agentsState.map((a) => ({ ...a })) }
    }
    if (path === '/v1/me/agents/ag_r48_a' && opts.method === 'PATCH') {
      return await new Promise((resolve) => {
        resolveAPatch = () => {
          const updated = {
            ...agentsState[0],
            capabilities: ['read', 'write'],
            graph_scope: { mode: 'selected', graphs: { g_1: ['read', 'write'] } },
          }
          agentsState = [updated, agentsState[1]]
          resolve({ agent: updated })
        }
      })
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      currentOrgName="Acme"
      currentOrgGraphs={[{ graph_id: 'g_1', name: 'Main', status: 'active' }]}
      teams={[{ org_id: 'org-1', org_name: 'Acme', role: 'owner', plan: 'free' }]}
    />,
  )

  const rowA = (await screen.findByText('Agent Alpha', {}, { timeout: 10000 })).closest('[data-agent-id]')
  const rowB = screen.getByText('Agent Beta').closest('[data-agent-id]')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await within(rowA).findByLabelText('Main — Write'))
  fireEvent.click(within(rowA).getByRole('button', { name: 'Save permissions' }))
  fireEvent.click(await within(rowA).findByRole('button', { name: 'Confirm & widen' }))
  await waitFor(() => expect(typeof resolveAPatch).toBe('function'))

  // While A's PATCH is pending, open B's Revoke confirmation and focus B's Cancel
  fireEvent.click(within(rowB).getByRole('button', { name: 'Revoke' }))
  const cancelB = await within(rowB).findByRole('button', { name: 'Cancel' })
  await waitFor(() => expect(document.activeElement).toBe(cancelB), { timeout: 5000 })

  // Complete A's PATCH -> focus MUST remain on B's Cancel button!
  resolveAPatch()
  await waitFor(() => expect(document.querySelector('[data-agent-editor="ag_r48_a"]')).toBeNull(), { timeout: 5000 })
  expect(document.activeElement).toBe(cancelB)
}, 20000)

test('Round 48 P2-5: agent A HTTP 409 conflict reload does not dismiss agent B open widening confirmation', async () => {
  let rejectA409 = null
  const agentsState = [
    {
      agent_id: 'ag_409_a',
      org_id: 'org-1',
      org_name: 'Acme',
      kind: 'oauth',
      label: 'Conflict Alpha',
      status: 'active',
      capabilities: ['read'],
      graph_scope: { mode: 'selected', graphs: { g_1: ['read'] } },
      allowed_actions: ['read', 'write'],
      allow_all_graphs: true,
      space_enforcement_enabled: false,
    },
    {
      agent_id: 'ag_409_b',
      org_id: 'org-1',
      org_name: 'Acme',
      kind: 'oauth',
      label: 'Editing Beta',
      status: 'active',
      capabilities: ['read'],
      graph_scope: { mode: 'selected', graphs: { g_1: ['read'] } },
      allowed_actions: ['read', 'write'],
      allow_all_graphs: true,
      space_enforcement_enabled: false,
    },
  ]
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && (!opts.method || opts.method === 'GET')) {
      return { agents: agentsState.map((a) => ({ ...a })) }
    }
    if (path === '/v1/me/agents/ag_409_a' && opts.method === 'PATCH') {
      return await new Promise((_, reject) => {
        rejectA409 = () => {
          const err = new Error('stale catalog conflict on A')
          err.status = 409
          reject(err)
        }
      })
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      currentOrgName="Acme"
      currentOrgGraphs={[{ graph_id: 'g_1', name: 'Main', status: 'active' }]}
      teams={[{ org_id: 'org-1', org_name: 'Acme', role: 'owner', plan: 'free' }]}
    />,
  )

  const rowA = (await screen.findByText('Conflict Alpha', {}, { timeout: 10000 })).closest('[data-agent-id]')
  const rowB = screen.getByText('Editing Beta').closest('[data-agent-id]')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await within(rowA).findByLabelText('Main — Write'))
  fireEvent.click(within(rowA).getByRole('button', { name: 'Save permissions' }))
  fireEvent.click(await within(rowA).findByRole('button', { name: 'Confirm & widen' }))
  await waitFor(() => expect(typeof rejectA409).toBe('function'))

  // Switch editor to B, widen Write, open B's widening confirmation
  fireEvent.click(within(rowB).getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(await within(rowB).findByLabelText('Main — Write'))
  fireEvent.click(within(rowB).getByRole('button', { name: 'Save permissions' }))
  const cancelB = await waitFor(() => {
    const box = rowB.querySelector('.ca-widen-confirm')
    expect(box).toBeTruthy()
    const btn = within(box).getByRole('button', { name: 'Cancel' })
    expect(document.activeElement).toBe(btn)
    return btn
  }, { timeout: 5000 })

  // Reject A with HTTP 409 -> reload runs with unchanged data for B; B's confirmation & focus MUST survive!
  rejectA409()
  await screen.findByText(/stale catalog conflict on A/i, {}, { timeout: 5000 })
  await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh' }).disabled).toBe(false))
  expect(rowB.querySelector('.ca-widen-confirm')).toBeTruthy()
  expect(document.activeElement).toBe(cancelB)
}, 20000)

test('Round 48 P2-6: legacy #/members on a solo Free organization keeps an active keyboard-reachable sub-tab', async () => {
  window.history.replaceState({}, '', '/#/members')
  const { fetchMock } = makeFullAppFetch({
    tier: 'free',
    members: [{ user_id: '11111111-1111-1111-1111-111111111111', email: 'owner@acme.co', role: 'owner', status: 'active' }],
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByRole('heading', { name: 'Collaborators' }, { timeout: 15000 })
  const subTabs = Array.from(document.querySelectorAll('[data-access-subtab]'))
  const selected = subTabs.filter((t) => t.getAttribute('aria-selected') === 'true')
  const reachable = subTabs.filter((t) => t.tabIndex === 0)
  expect(selected).toHaveLength(1)
  expect(reachable).toHaveLength(1)
  expect(selected[0]).toBe(reachable[0])
  expect(selected[0].getAttribute('data-access-subtab')).toBe('people')
}, 30000)

test('Round 48 P2-7: Overview Open Setup guide routes to Settings -> General & Policies with Setup guide heading', async () => {
  window.history.replaceState({}, '', '/#/overview')
  const { fetchMock } = makeFullAppFetch({
    pointCount: 10,
    onboardingComplete: false,
    onboardingState: {
      status: 'active',
      fork: 'self',
      completed_steps: ['harness-connected'],
      github_connected: false,
      github_indexed: false,
      github_docs_indexed: false,
      capture_installed: false,
      session_recording: true,
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  const openGuideBtn = await screen.findByRole('button', { name: /Open Setup guide/i }, { timeout: 15000 })
  fireEvent.click(openGuideBtn)

  await screen.findByRole('heading', { name: 'Setup guide' }, { timeout: 10000 })
  const generalTab = screen.getByRole('tab', { name: 'General & Policies' })
  expect(generalTab.getAttribute('aria-selected')).toBe('true')
  expect(window.location.hash).toContain('#/settings/general')
}, 30000)

test('Round 49 P1-1: newly issued one-time endpoint key survives an initial stale config refresh omitting the endpoint', async () => {
  let configCallsAfterCreate = 0
  let createdEndpoint = null
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        let eps = []
        if (createdEndpoint) {
          configCallsAfterCreate += 1
          // First refresh after POST is eventually consistent and omits the new endpoint;
          // second refresh includes it active.
          if (configCallsAfterCreate >= 2) {
            eps = [{ ...createdEndpoint }]
          }
        }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: 'docs',
            spaces: [
              { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true, item_count: 3 },
            ],
            public_endpoints: eps,
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        createdEndpoint = {
          key_id: 'pk_stale_r49',
          public_slug: body.public_slug,
          label: body.label,
          graph_id: body.graph_id || 'default',
          allowed_scope_ids: body.allowed_scope_ids,
          query_url: `https://api.example.com/public/${body.public_slug}`,
          revoked_at: null,
        }
        return {
          status: 200,
          data: {
            ...createdEndpoint,
            api_key: 'demo-key-222',
          },
        }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  fireEvent.click(await screen.findByLabelText('Public Docs', {}, { timeout: 15000 }))
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'docs-stale' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Docs Stale API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))

  // Wait for first (stale) post-create config refresh to finish — one-time key MUST survive!
  await waitFor(() => expect(configCallsAfterCreate).toBeGreaterThanOrEqual(1), { timeout: 10000 })
  await new Promise((r) => setTimeout(r, 40))
  expect(screen.getByText('demo-key-222')).toBeTruthy()

  // Trigger a second refresh by switching graphs under Graphs & Spaces and returning to Agents & Keys
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const graphSel = await screen.findByLabelText('Spaces graph filter', {}, { timeout: 10000 })
  const secondGraphOpt = Array.from(graphSel.options).find((o) => o.value !== graphSel.value)
  fireEvent.change(graphSel, { target: { value: secondGraphOpt.value } })
  await waitFor(() => expect(configCallsAfterCreate).toBeGreaterThanOrEqual(2), { timeout: 10000 })

  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  await screen.findByText('Docs Stale API', { selector: 'strong' }, { timeout: 10000 })
  expect(screen.getByText('demo-key-222')).toBeTruthy()
}, 30000)

test('Round 49 P2-1: config-only refresh after graph switch does not double-decrement quarantine without intervening Activity refresh', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  let resolveApproveFirst = null
  let failConfigRefresh = false
  let serverPendingCount = 2
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        if (failConfigRefresh) return { status: 503, data: { detail: 'config refresh failed' } }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: serverPendingCount,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine/q_r49_1/decision') && method === 'POST') {
        serverPendingCount = 1
        await new Promise((resolve) => { resolveApproveFirst = resolve })
        return { status: 200, data: { ok: true } }
      }
      if (url.includes('/v1/permissions/quarantine') && method === 'GET') {
        return {
          status: 200,
          data: {
            items: [
              { quarantine_id: 'q_r49_1', item_id: 'Point R49-1', scope_id: 'sp-eng', reason: 'quarantine_write' },
              { quarantine_id: 'q_r49_2', item_id: 'Point R49-2', scope_id: 'sp-eng', reason: 'quarantine_write' },
            ],
          },
        }
      }
      if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('Point R49-1', {}, { timeout: 15000 })
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('2')
  }, { timeout: 10000 })

  // Approve item 1 (server count drops 2 -> 1, response held); DO NOT refresh Activity
  const firstRow = screen.getByText('Point R49-1').closest('.adv-list-row')
  fireEvent.click(within(firstRow).getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(typeof resolveApproveFirst).toBe('function'))

  // Switch directly to Graphs & Spaces and switch graphs (config-only refresh returns count 1)
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const graphSel = await screen.findByLabelText('Spaces graph filter', {}, { timeout: 10000 })
  const secondGraphOpt = Array.from(graphSel.options).find((o) => o.value !== graphSel.value)
  fireEvent.change(graphSel, { target: { value: secondGraphOpt.value } })
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('1')
  }, { timeout: 10000 })

  // Release delayed approval POST and fail subsequent config refresh with 503 -> badge MUST stay 1!
  failConfigRefresh = true
  resolveApproveFirst()
  await new Promise((r) => setTimeout(r, 60))
  expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('1')
}, 30000)

test('Round 49 P2-2: delayed endpoint A revocation never steals focus from endpoint B open confirmation', async () => {
  let resolveRevokeA = null
  let endpoints = [
    { key_id: 'pk_a', public_slug: 'ep-a', label: 'Endpoint A', graph_id: 'default', allowed_scope_ids: ['docs'], query_url: 'https://api.example.com/public/ep-a', revoked_at: null },
    { key_id: 'pk_b', public_slug: 'ep-b', label: 'Endpoint B', graph_id: 'default', allowed_scope_ids: ['docs'], query_url: 'https://api.example.com/public/ep-b', revoked_at: null },
  ]
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true }],
            public_endpoints: endpoints.map((e) => ({ ...e })),
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints/pk_a') && method === 'DELETE') {
        await new Promise((resolve) => { resolveRevokeA = resolve })
        endpoints = endpoints.filter((e) => e.key_id !== 'pk_a')
        return { status: 200, data: { revoked: true } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  const rowA = (await screen.findByText('Endpoint A', { selector: 'strong' }, { timeout: 15000 })).closest('.adv-list-row')
  const rowB = screen.getByText('Endpoint B', { selector: 'strong' }).closest('.adv-list-row')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Revoke' }))
  fireEvent.click(await within(rowA).findByRole('button', { name: 'Confirm revoke' }))
  await waitFor(() => expect(typeof resolveRevokeA).toBe('function'))

  // Open endpoint B confirmation and verify Cancel is focused
  fireEvent.click(within(rowB).getByRole('button', { name: 'Revoke' }))
  const cancelB = await within(rowB).findByRole('button', { name: 'Cancel' })
  await waitFor(() => expect(document.activeElement).toBe(cancelB), { timeout: 5000 })

  // Complete endpoint A's revocation -> focus MUST stay on endpoint B's Cancel!
  resolveRevokeA()
  await waitFor(() => expect(screen.queryByText('Endpoint A', { selector: 'strong' })).toBeNull(), { timeout: 10000 })
  expect(document.activeElement).toBe(cancelB)
}, 30000)

test('Round 49 P2-3: delayed Space deletion never steals focus after keyboard navigation to another control', async () => {
  let resolveDeleteSpace = null
  let spaces = [
    { scope_id: 'sp_a', name: 'Space Alpha', preset: 'team_scoped', item_count: 1 },
  ]
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'shadow',
            spaces: spaces.map((s) => ({ ...s })),
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/spaces/sp_a') && method === 'DELETE') {
        await new Promise((resolve) => { resolveDeleteSpace = resolve })
        spaces = []
        return { status: 200, data: { deleted: true } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  const rowA = (await screen.findByText('Space Alpha', { selector: 'strong' }, { timeout: 15000 })).closest('.adv-list-row')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Delete' }))
  fireEvent.click(await within(rowA).findByRole('button', { name: 'Confirm delete' }))
  await waitFor(() => expect(typeof resolveDeleteSpace).toBe('function'))

  // User navigates focus to the Graphs & Spaces tab while DELETE is in flight
  const graphsTab = screen.getByRole('tab', { name: 'Graphs & Spaces' })
  graphsTab.focus()
  expect(document.activeElement).toBe(graphsTab)

  // Complete DELETE -> focus MUST remain on Graphs & Spaces tab, not jump to Spaces heading!
  resolveDeleteSpace()
  await screen.findByText('Spaces (0)', {}, { timeout: 10000 })
  expect(document.activeElement).toBe(graphsTab)
}, 30000)

test('Round 49 P2-4: failed endpoint revocation restores keyboard focus to re-enabled Revoke button', async () => {
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true }],
            public_endpoints: [
              { key_id: 'pk_fail', public_slug: 'ep-fail', label: 'Failing Endpoint', graph_id: 'default', allowed_scope_ids: ['docs'], query_url: 'https://api.example.com/public/ep-fail', revoked_at: null },
            ],
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints/pk_fail') && method === 'DELETE') {
        return { status: 503, data: { detail: 'Endpoint revoke failed (503).' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  const row = (await screen.findByText('Failing Endpoint', { selector: 'strong' }, { timeout: 15000 })).closest('.adv-list-row')
  fireEvent.click(within(row).getByRole('button', { name: 'Revoke' }))
  const confirmBtn = await within(row).findByRole('button', { name: 'Confirm revoke' })
  confirmBtn.focus()
  fireEvent.click(confirmBtn)

  await screen.findByText(/Endpoint revoke failed \(503\)/i, {}, { timeout: 10000 })
  await waitFor(() => {
    const revokeBtn = within(row).getByRole('button', { name: 'Revoke' })
    expect(revokeBtn.disabled).toBe(false)
    expect(document.activeElement).toBe(revokeBtn)
  }, { timeout: 5000 })
}, 30000)

test('Round 49 P2-5: browser Back from Agents & Keys to #/access/graphs preserves Forward navigation', async () => {
  const { fetchMock } = makeFullAppFetch({
    permissionsConfig: {
      org_id: 'org-r8',
      entitled: true,
      enabled: true,
      mode: 'shadow',
      spaces: [{ scope_id: 'core', name: 'Core', preset: 'team_scoped' }],
      public_endpoints: [],
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  await screen.findByText('Spaces (1)', {}, { timeout: 15000 })

  // Navigate to Agents & Keys (pushes #/access/agents)
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  await screen.findByRole('heading', { name: 'Public Read Endpoints' }, { timeout: 10000 })
  expect(window.location.hash).toBe('#/access/agents')

  // Browser Back -> lands on #/access/graphs without clobbering forward history
  window.history.back()
  await screen.findByText('Spaces (1)', {}, { timeout: 10000 })
  await new Promise((r) => setTimeout(r, 30))
  expect(window.location.hash).toBe('#/access/graphs')

  // Browser Forward -> MUST return to Agents & Keys (#/access/agents)!
  window.history.forward()
  await screen.findByRole('heading', { name: 'Public Read Endpoints' }, { timeout: 10000 })
  expect(window.location.hash).toBe('#/access/agents')
}, 30000)

test('Round 49 P2-6: switching Spaces graph filter resets Enforce confirmation when warning scope changes', async () => {
  const putCalls = []
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        const isResearch = url.includes('g_bbbbbbbbbbbbbbbb')
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            graph_id: isResearch ? 'g_bbbbbbbbbbbbbbbb' : 'default',
            entitled: true,
            enabled: true,
            mode: 'shadow',
            default_space_id: 'core',
            unscoped_item_count: isResearch ? 57 : 1,
            spaces: [{ scope_id: 'core', name: 'Core', preset: 'team_scoped', item_count: 5 }],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/config') && method === 'PUT') {
        putCalls.push(JSON.parse(init.body || '{}'))
        return { status: 200, data: { ok: true } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  const modeSel = await screen.findByLabelText('Mode', {}, { timeout: 15000 })
  fireEvent.change(modeSel, { target: { value: 'enforce' } })
  expect(await screen.findByText(/1 untagged item\./i, {}, { timeout: 10000 })).toBeTruthy()
  const confirmCb = screen.getByLabelText(/Confirm organization-wide enforcement across all graphs/i)
  fireEvent.click(confirmCb)
  expect(confirmCb.checked).toBe(true)

  // Switch to Research graph (57 untagged items) -> confirmation MUST reset and block Save rules!
  const graphSel = screen.getByLabelText('Spaces graph filter')
  fireEvent.change(graphSel, { target: { value: 'g_bbbbbbbbbbbbbbbb' } })
  expect(await screen.findByText(/57 untagged items\./i, {}, { timeout: 10000 })).toBeTruthy()
  expect(screen.getByLabelText(/Confirm organization-wide enforcement across all graphs/i).checked).toBe(false)
  expect(screen.getByRole('button', { name: 'Save rules' }).disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Save rules' }))
  expect(putCalls).toHaveLength(0)
}, 30000)

test('Round 49 P2-7: Space deletion inline confirmation discloses cross-graph and public-endpoint impact', async () => {
  render(
    <SpacesAccessPanel
      config={{
        org_id: 'org_1',
        entitled: true,
        enabled: true,
        mode: 'enforce',
        default_space_id: 'docs',
        spaces: [
          { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true, item_count: 4 },
        ],
      }}
      graphs={[{ graph_id: 'g_1', name: 'Main' }]}
      selectedGraphId="g_1"
      mutate={vi.fn()}
    />,
  )

  const row = screen.getByText('Public Docs', { selector: 'strong' }).closest('.adv-list-row')
  fireEvent.click(within(row).getByRole('button', { name: 'Delete' }))
  expect(
    within(row).getByText(/Removes this Space and its assignments across all graphs, and revokes public endpoints left without Spaces\./i),
  ).toBeTruthy()
})

test('Round 50: concurrent out-of-order quarantine approvals where earlier fails and later commits first never double-decrement', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  let resolveA = null
  let resolveB = null
  let failConfigRefresh = false
  let serverPendingCount = 3
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        if (failConfigRefresh) return { status: 503, data: { detail: 'config refresh unavailable' } }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: serverPendingCount,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine/q_r50_a/decision') && method === 'POST') {
        await new Promise((resolve) => { resolveA = resolve })
        return { status: 503, data: { detail: 'Item A decision failed (503).' } }
      }
      if (url.includes('/v1/permissions/quarantine/q_r50_b/decision') && method === 'POST') {
        serverPendingCount = 2
        await new Promise((resolve) => { resolveB = resolve })
        return { status: 200, data: { ok: true } }
      }
      if (url.includes('/v1/permissions/quarantine') && method === 'GET') {
        return {
          status: 200,
          data: {
            items: [
              { quarantine_id: 'q_r50_a', item_id: 'Point R50-A', scope_id: 'sp-eng', reason: 'quarantine_write' },
              { quarantine_id: 'q_r50_b', item_id: 'Point R50-B', scope_id: 'sp-eng', reason: 'quarantine_write' },
              { quarantine_id: 'q_r50_c', item_id: 'Point R50-C', scope_id: 'sp-eng', reason: 'quarantine_write' },
            ],
          },
        }
      }
      if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('Point R50-A', {}, { timeout: 15000 })
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('3')
  }, { timeout: 10000 })

  // Start A (will fail 503) then B (commits on server immediately -> server count drops 3 -> 2)
  fireEvent.click(within(screen.getByText('Point R50-A').closest('.adv-list-row')).getByRole('button', { name: 'Approve' }))
  fireEvent.click(within(screen.getByText('Point R50-B').closest('.adv-list-row')).getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(typeof resolveA).toBe('function'))
  await waitFor(() => expect(typeof resolveB).toBe('function'))

  // Switch directly to Graphs & Spaces and switch graphs -> config-only read returns 2
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const graphSel = await screen.findByLabelText('Spaces graph filter', {}, { timeout: 10000 })
  const secondGraphOpt = Array.from(graphSel.options).find((o) => o.value !== graphSel.value)
  fireEvent.change(graphSel, { target: { value: secondGraphOpt.value } })
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('2')
  }, { timeout: 10000 })

  // Now fail A (503) first, then succeed B while subsequent config reload fails 503 -> badge MUST stay 2 (A + C)!
  failConfigRefresh = true
  resolveA()
  await new Promise((r) => setTimeout(r, 30))
  resolveB()
  await new Promise((r) => setTimeout(r, 60))
  expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('2')
}, 30000)

test('Round 50 P2-1: explicitly revoked endpoint clears its one-time key even if never previously observed active', async () => {
  let configCallsAfterCreate = 0
  let createdEndpoint = null
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        let eps = []
        if (createdEndpoint) {
          configCallsAfterCreate += 1
          // First refresh omits the new endpoint; second returns it explicitly revoked.
          if (configCallsAfterCreate >= 2) {
            eps = [{ ...createdEndpoint, revoked_at: '2026-12-30T21:00:00Z' }]
          }
        }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: 'docs',
            spaces: [
              { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true, item_count: 3 },
            ],
            public_endpoints: eps,
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        createdEndpoint = {
          key_id: 'pk_rev_r50',
          public_slug: body.public_slug,
          label: body.label,
          graph_id: body.graph_id || 'default',
          allowed_scope_ids: body.allowed_scope_ids,
          query_url: `https://api.example.com/public/${body.public_slug}`,
          revoked_at: null,
        }
        return { status: 200, data: { ...createdEndpoint, api_key: 'demo-key-333' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  fireEvent.click(await screen.findByLabelText('Public Docs', {}, { timeout: 15000 }))
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'docs-rev' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Docs Rev API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))

  // First refresh omits the endpoint -> key survives
  await waitFor(() => expect(configCallsAfterCreate).toBeGreaterThanOrEqual(1), { timeout: 10000 })
  expect(screen.getByText('demo-key-333')).toBeTruthy()

  // Switch graphs -> second refresh returns the endpoint with revoked_at set -> key MUST clear & Create re-enable!
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const graphSel = await screen.findByLabelText('Spaces graph filter', {}, { timeout: 10000 })
  const secondGraphOpt = Array.from(graphSel.options).find((o) => o.value !== graphSel.value)
  fireEvent.change(graphSel, { target: { value: secondGraphOpt.value } })
  await waitFor(() => expect(configCallsAfterCreate).toBeGreaterThanOrEqual(2), { timeout: 10000 })

  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  await screen.findByText('No active public read endpoints.', {}, { timeout: 10000 })
  expect(screen.queryByText('demo-key-333')).toBeNull()
  fireEvent.click(screen.getByLabelText('Public Docs'))
  expect(screen.getByRole('button', { name: 'Create endpoint' }).disabled).toBe(false)
}, 30000)

test('Round 50 P2-2: stale config refresh never resurrects a successfully revoked public endpoint', async () => {
  const initialEndpoints = [
    { key_id: 'pk_stale_a', public_slug: 'ep-a', label: 'Endpoint A', graph_id: 'default', allowed_scope_ids: ['docs'], query_url: 'https://api.example.com/public/ep-a', revoked_at: null },
    { key_id: 'pk_stale_b', public_slug: 'ep-b', label: 'Endpoint B', graph_id: 'default', allowed_scope_ids: ['docs'], query_url: 'https://api.example.com/public/ep-b', revoked_at: null },
  ]
  let revokedA = false
  let postRevokeConfigReads = 0
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        if (revokedA) postRevokeConfigReads += 1
        // Deliberately return the stale pre-revocation list even after DELETE succeeded
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true }],
            public_endpoints: initialEndpoints.map((e) => ({ ...e })),
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints/pk_stale_a') && method === 'DELETE') {
        revokedA = true
        return { status: 200, data: { revoked: true } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  const rowA = (await screen.findByText('Endpoint A', { selector: 'strong' }, { timeout: 15000 })).closest('.adv-list-row')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Revoke' }))
  fireEvent.click(await within(rowA).findByRole('button', { name: 'Confirm revoke' }))

  await waitFor(() => expect(postRevokeConfigReads).toBeGreaterThanOrEqual(1), { timeout: 10000 })
  await new Promise((r) => setTimeout(r, 40))
  expect(screen.queryByText('Endpoint A', { selector: 'strong' })).toBeNull()
  expect(screen.getByText('Endpoint B', { selector: 'strong' })).toBeTruthy()
}, 30000)

test('Round 50 P2-3: quarantine badge does not undercount when new write C replaces approved write A before config refresh', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  let resolveApproveA = null
  let failConfigRefresh = false
  let serverItems = [
    { quarantine_id: 'q_r50p23_a', item_id: 'Point R50P23-A', scope_id: 'sp-eng', reason: 'quarantine_write' },
    { quarantine_id: 'q_r50p23_b', item_id: 'Point R50P23-B', scope_id: 'sp-eng', reason: 'quarantine_write' },
  ]
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        if (failConfigRefresh) return { status: 503, data: { detail: 'config reload failed' } }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: serverItems.length,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine/q_r50p23_a/decision') && method === 'POST') {
        // Server removes A AND receives new write C, so pending count remains 2 ([B, C])!
        serverItems = [
          { quarantine_id: 'q_r50p23_b', item_id: 'Point R50P23-B', scope_id: 'sp-eng', reason: 'quarantine_write' },
          { quarantine_id: 'q_r50p23_c', item_id: 'Point R50P23-C', scope_id: 'sp-eng', reason: 'quarantine_write' },
        ]
        await new Promise((resolve) => { resolveApproveA = resolve })
        return { status: 200, data: { ok: true } }
      }
      if (url.includes('/v1/permissions/quarantine') && method === 'GET') {
        return { status: 200, data: { items: serverItems.map((q) => ({ ...q })) } }
      }
      if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('Point R50P23-A', {}, { timeout: 15000 })
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('2')
  }, { timeout: 10000 })

  // Approve A (delayed response; server now holds [B, C] = count 2)
  fireEvent.click(within(screen.getByText('Point R50P23-A').closest('.adv-list-row')).getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(typeof resolveApproveA).toBe('function'))

  // Switch directly to Graphs & Spaces and switch graphs -> config returns count 2
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const graphSel = await screen.findByLabelText('Spaces graph filter', {}, { timeout: 10000 })
  const secondGraphOpt = Array.from(graphSel.options).find((o) => o.value !== graphSel.value)
  fireEvent.change(graphSel, { target: { value: secondGraphOpt.value } })
  await new Promise((r) => setTimeout(r, 40))

  // Release A's response and fail post-commit config reload -> badge MUST stay 2 (never 1)!
  failConfigRefresh = true
  resolveApproveA()
  await new Promise((r) => setTimeout(r, 60))
  expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('2')
}, 30000)

test('Round 50 P2-4: saving unchanged agent permissions restores keyboard focus to Edit permissions', async () => {
  const api = vi.fn(async (path) => {
    if (path === '/v1/me/agents') {
      return {
        agents: [
          {
            agent_id: 'ag_r50_unchanged',
            org_id: 'org-1',
            org_name: 'Acme',
            kind: 'oauth',
            label: 'Unchanged Bot',
            status: 'active',
            capabilities: ['read'],
            graph_scope: { mode: 'selected', graphs: { g_1: ['read'] } },
            allowed_actions: ['read', 'write', 'delete'],
            allow_all_graphs: true,
            space_enforcement_enabled: false,
          },
        ],
      }
    }
    return { ok: true }
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      currentOrgGraphs={[{ graph_id: 'g_1', stable_id: 'g_1', name: 'Main', status: 'active' }]}
    />,
  )

  const row = (await screen.findByText('Unchanged Bot', {}, { timeout: 10000 })).closest('[data-agent-id]')
  fireEvent.click(within(row).getByRole('button', { name: 'Edit permissions' }))
  const saveBtn = await within(row).findByRole('button', { name: 'Save permissions' })
  saveBtn.focus()
  fireEvent.click(saveBtn)

  await waitFor(() => {
    const editBtn = within(row).getByRole('button', { name: 'Edit permissions' })
    expect(document.activeElement).toBe(editBtn)
  }, { timeout: 5000 })
}, 20000)

test('Round 50 P2-5: Reload latest permissions on a conflicted agent draft restores keyboard focus inside editor', async () => {
  let serverCaps = ['read']
  const api = vi.fn(async (path) => {
    if (path === '/v1/me/agents') {
      return {
        agents: [
          {
            agent_id: 'ag_r50_reload',
            org_id: 'org-1',
            org_name: 'Acme',
            kind: 'oauth',
            label: 'Conflict Reload Bot',
            status: 'active',
            capabilities: serverCaps,
            graph_scope: { mode: 'selected', graphs: { g_1: serverCaps } },
            allowed_actions: ['read', 'write', 'delete'],
            allow_all_graphs: true,
            space_enforcement_enabled: false,
          },
        ],
      }
    }
    return { ok: true }
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      currentOrgGraphs={[{ graph_id: 'g_1', stable_id: 'g_1', name: 'Main', status: 'active' }]}
    />,
  )

  const row = (await screen.findByText('Conflict Reload Bot', {}, { timeout: 10000 })).closest('[data-agent-id]')
  fireEvent.click(within(row).getByRole('button', { name: 'Edit permissions' }))
  // Make draft dirty, change server permissions, and click Refresh to trigger stale conflict
  fireEvent.click(await within(row).findByLabelText('Main — Delete'))
  serverCaps = ['read', 'write']
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))

  const reloadBtn = await within(row).findByRole('button', { name: 'Reload latest permissions' }, { timeout: 10000 })
  reloadBtn.focus()
  fireEvent.click(reloadBtn)

  await waitFor(() => {
    expect(within(row).queryByRole('button', { name: 'Reload latest permissions' })).toBeNull()
    const saveBtn = within(row).getByRole('button', { name: 'Save permissions' })
    expect(document.activeElement).toBe(saveBtn)
  }, { timeout: 5000 })
}, 20000)

test('Round 50 P2-6: Selected only filtering transfers keyboard focus when unchecking a checkbox hides its row', async () => {
  const graphs = Array.from({ length: 11 }, (_, idx) => ({
    graph_id: `g_${idx + 1}`,
    stable_id: `g_${idx + 1}`,
    name: `Graph ${idx + 1}`,
    status: 'active',
  }))

  function Harness() {
    const [matrix, setMatrix] = React.useState({
      mode: 'selected',
      allCaps: { read: false, write: false, delete: false, share_internal: false, share_external: false, allow_raw_sources: false },
      graphs: {
        g_1: { read: true, write: false, delete: false, share_internal: false, share_external: false, allow_raw_sources: false },
        g_2: { read: true, write: false, delete: false, share_internal: false, share_external: false, allow_raw_sources: false },
      },
      spaces: {},
    })
    return <PermissionMatrix value={matrix} onChange={setMatrix} graphs={graphs} />
  }

  render(<Harness />)
  const selectedOnlyCb = screen.getByLabelText('Selected only')
  fireEvent.click(selectedOnlyCb)

  const g1Read = screen.getByLabelText('Graph 1 — Read')
  const g2Read = screen.getByLabelText('Graph 2 — Read')
  g1Read.focus()
  expect(document.activeElement).toBe(g1Read)

  // Uncheck Graph 1 -> row 1 disappears and focus MUST transfer to Graph 2 — Read (never document.body)
  fireEvent.click(g1Read)
  await waitFor(() => {
    expect(screen.queryByLabelText('Graph 1 — Read')).toBeNull()
    expect(document.activeElement).toBe(g2Read)
  })

  // Uncheck final remaining row Graph 2 -> focus MUST fall back to Selected only checkbox (never document.body)
  fireEvent.click(g2Read)
  await waitFor(() => {
    expect(screen.queryByLabelText('Graph 2 — Read')).toBeNull()
    expect(document.activeElement).toBe(selectedOnlyCb)
  })
})

test('Round 51 P2-1: quarantine badge reconciles to 1 when intervening config refresh precedes server commit and post-commit config fails 503', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  let resolveApproveA = null
  let failConfigRefresh = false
  let serverItems = [
    { quarantine_id: 'q_r51_a', item_id: 'Point R51-A', scope_id: 'sp-eng', reason: 'quarantine_write' },
    { quarantine_id: 'q_r51_b', item_id: 'Point R51-B', scope_id: 'sp-eng', reason: 'quarantine_write' },
  ]
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        if (failConfigRefresh) return { status: 503, data: { detail: 'config reload failed' } }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: serverItems.length,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine/q_r51_a/decision') && method === 'POST') {
        // Delay server-side commit until resolveApproveA() runs!
        await new Promise((resolve) => { resolveApproveA = resolve })
        serverItems = serverItems.filter((item) => item.quarantine_id !== 'q_r51_a')
        return { status: 200, data: { ok: true } }
      }
      if (url.includes('/v1/permissions/quarantine') && method === 'GET') {
        return { status: 200, data: { items: serverItems.map((q) => ({ ...q })) } }
      }
      if (url.includes('/v1/permissions/audit')) return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/agents')) return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('Point R51-A', {}, { timeout: 15000 })
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('2')
  }, { timeout: 10000 })

  // Approve A while delaying server-side commit
  fireEvent.click(within(screen.getByText('Point R51-A').closest('.adv-list-row')).getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(typeof resolveApproveA).toBe('function'))

  // Switch graphs -> config refresh returns count 2 (A has NOT committed yet)
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const graphSel = await screen.findByLabelText('Spaces graph filter', {}, { timeout: 10000 })
  const secondGraphOpt = Array.from(graphSel.options).find((o) => o.value !== graphSel.value)
  fireEvent.change(graphSel, { target: { value: secondGraphOpt.value } })
  await new Promise((r) => setTimeout(r, 40))

  // Commit A and fail post-commit /config with 503 -> badge MUST reconcile to 1!
  failConfigRefresh = true
  resolveApproveA()
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: /^Activity/i }).querySelector('.access-quarantine-badge')?.textContent).toBe('1')
  }, { timeout: 10000 })
}, 30000)

test('Round 51 P2-2: explicitly revoked endpoint from config snapshot never reappears on a later stale active snapshot', async () => {
  const endpointBase = {
    key_id: 'pk_r51_ext_rev',
    public_slug: 'ext-rev-docs',
    label: 'Externally Revoked API',
    graph_id: 'default',
    allowed_scope_ids: ['docs'],
    query_url: 'https://api.example.com/public/ext-rev-docs',
  }
  let configReadNum = 0
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        configReadNum += 1
        // 1st read: active; 2nd read: explicitly revoked; 3rd+ read: stale active
        const ep = configReadNum === 2
          ? { ...endpointBase, revoked_at: '2026-12-30T21:10:00Z' }
          : { ...endpointBase, revoked_at: null }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true }],
            public_endpoints: [ep],
          },
        }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  await screen.findByText('Externally Revoked API', { selector: 'strong' }, { timeout: 15000 })

  // Switch graphs twice: 2nd config read reports revoked_at, 3rd config read returns stale active
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const graphSel = await screen.findByLabelText('Spaces graph filter', {}, { timeout: 10000 })
  const firstGraph = graphSel.value
  const secondGraph = Array.from(graphSel.options).find((o) => o.value !== firstGraph).value
  fireEvent.change(graphSel, { target: { value: secondGraph } })
  await waitFor(() => expect(configReadNum).toBeGreaterThanOrEqual(2), { timeout: 10000 })

  fireEvent.change(graphSel, { target: { value: firstGraph } })
  await waitFor(() => expect(configReadNum).toBeGreaterThanOrEqual(3), { timeout: 10000 })

  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  await screen.findByText('No active public read endpoints.', {}, { timeout: 10000 })
  expect(screen.queryByText('Externally Revoked API', { selector: 'strong' })).toBeNull()
}, 30000)

test('Round 51 P2-3: deleting the sole Space backing a public endpoint prevents stale config refresh from restoring Space or endpoint', async () => {
  let deleted = false
  let postDeleteConfigReads = 0
  const staleConfig = {
    org_id: 'org-r8',
    entitled: true,
    enabled: true,
    mode: 'enforce',
    default_space_id: 'docs',
    spaces: [
      { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true, item_count: 2 },
    ],
    public_endpoints: [
      {
        key_id: 'pk_r51_sole_space',
        public_slug: 'docs-only',
        label: 'Endpoint A',
        graph_id: 'default',
        allowed_scope_ids: ['docs'],
        query_url: 'https://api.example.com/public/docs-only',
        revoked_at: null,
      },
    ],
  }
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        if (deleted) postDeleteConfigReads += 1
        // Always return the stale pre-deletion configuration even after DELETE succeeds
        return {
          status: 200,
          data: {
            ...staleConfig,
            spaces: staleConfig.spaces.map((s) => ({ ...s })),
            public_endpoints: staleConfig.public_endpoints.map((e) => ({ ...e, allowed_scope_ids: [...e.allowed_scope_ids] })),
          },
        }
      }
      if (url.includes('/v1/permissions/spaces/docs') && method === 'DELETE') {
        deleted = true
        return { status: 200, data: { deleted: true } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  const spaceRow = (await screen.findByText('Public Docs', { selector: 'strong' }, { timeout: 15000 })).closest('.adv-list-row')
  fireEvent.click(within(spaceRow).getByRole('button', { name: 'Delete' }))
  fireEvent.click(await within(spaceRow).findByRole('button', { name: 'Confirm delete' }))

  await waitFor(() => expect(postDeleteConfigReads).toBeGreaterThanOrEqual(1), { timeout: 10000 })
  expect(screen.getByText('Spaces (0)')).toBeTruthy()

  // Navigate to Agents & Keys: Endpoint A MUST NOT reappear and deleted Space MUST NOT be selectable
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  await screen.findByText('No active public read endpoints.', {}, { timeout: 10000 })
  expect(screen.queryByText('Endpoint A', { selector: 'strong' })).toBeNull()
  expect(screen.queryByLabelText('Public Docs')).toBeNull()
}, 30000)

test('Round 51 P2-4: permanently revoked organization agent never reverts to active on a stale directory refresh', async () => {
  let revoked = false
  let postRevokeAgentReads = 0
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [],
            public_endpoints: [],
          },
        }
      }
      if (url.includes('/v1/permissions/agents/org_ag_r51/revoke') && method === 'POST') {
        revoked = true
        return { status: 200, data: { status: 'revoked' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') {
        if (revoked) postRevokeAgentReads += 1
        // Stale directory response still reports the agent as active
        return {
          status: 200,
          data: {
            agents: [{ agent_id: 'org_ag_r51', name: 'Stale Revoke Bot', status: 'active', harness: 'codex' }],
          },
        }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  const row = (await screen.findByText('Stale Revoke Bot', { selector: 'strong' }, { timeout: 15000 })).closest('.adv-list-row')
  fireEvent.click(within(row).getByRole('button', { name: 'Revoke' }))

  await waitFor(() => expect(postRevokeAgentReads).toBeGreaterThanOrEqual(1), { timeout: 10000 })
  await new Promise((r) => setTimeout(r, 40))
  const updatedRow = screen.getByText('Stale Revoke Bot', { selector: 'strong' }).closest('.adv-list-row')
  expect(within(updatedRow).getByText('revoked')).toBeTruthy()
  expect(within(updatedRow).queryByRole('button', { name: 'Disable (Kill-Switch)' })).toBeNull()
  expect(within(updatedRow).queryByRole('button', { name: 'Revoke' })).toBeNull()
}, 30000)

test('Round 51 P2-5: endpoint revoked on first config refresh clears both its key and creation notice while Agents & Keys stays mounted', async () => {
  let createdEndpoint = null
  let postCreateConfigReads = 0
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        const eps = createdEndpoint
          ? (() => {
            postCreateConfigReads += 1
            return [{ ...createdEndpoint, revoked_at: '2026-12-30T21:15:00Z' }]
          })()
          : []
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: 'docs',
            spaces: [{ scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true }],
            public_endpoints: eps,
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        createdEndpoint = {
          key_id: 'pk_r51_notice',
          public_slug: body.public_slug,
          label: body.label,
          graph_id: body.graph_id || 'default',
          allowed_scope_ids: body.allowed_scope_ids,
          query_url: `https://api.example.com/public/${body.public_slug}`,
          revoked_at: null,
        }
        return { status: 200, data: { ...createdEndpoint, api_key: 'demo-key-444' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  fireEvent.click(await screen.findByLabelText('Public Docs', {}, { timeout: 15000 }))
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'docs-r51' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Docs R51 API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))

  await waitFor(() => expect(postCreateConfigReads).toBeGreaterThanOrEqual(1), { timeout: 10000 })
  await waitFor(() => {
    expect(screen.queryByText('demo-key-444')).toBeNull()
    expect(screen.getByText('No active public read endpoints.')).toBeTruthy()
    expect(screen.queryByText(/Public endpoint "docs-r51" created/i)).toBeNull()
  }, { timeout: 10000 })
}, 30000)

test('Round 51 P2-6: keyboard focus transfers cleanly after Quarantine Approve, Group Delete, Org Agent Disable/Revoke, and saving endpoint key', async () => {
  let quarantineItems = [
    { quarantine_id: 'q_r51f_a', item_id: 'Write Alpha', scope_id: 'docs', reason: 'quarantine_write' },
    { quarantine_id: 'q_r51f_b', item_id: 'Write Beta', scope_id: 'docs', reason: 'quarantine_write' },
  ]
  let groupsList = [
    { group_id: 'grp_r51_a', name: 'Alpha', member_count: 1 },
    { group_id: 'grp_r51_b', name: 'Beta', member_count: 1 },
  ]
  let orgAgentsList = [
    { agent_id: 'ag_r51_1', name: 'Agent One', status: 'active', harness: 'codex' },
    { agent_id: 'ag_r51_2', name: 'Agent Two', status: 'active', harness: 'claude' },
  ]
  let publicEndpoints = []
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: 'docs',
            spaces: [{ scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true }],
            public_endpoints: publicEndpoints.map((e) => ({ ...e })),
            pending_quarantine_count: quarantineItems.length,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine/q_r51f_a/decision') && method === 'POST') {
        quarantineItems = quarantineItems.filter((q) => q.quarantine_id !== 'q_r51f_a')
        return { status: 200, data: { ok: true } }
      }
      if (url.includes('/v1/permissions/quarantine') && method === 'GET') {
        return { status: 200, data: { items: quarantineItems.map((q) => ({ ...q })) } }
      }
      if (url.includes('/v1/permissions/audit') && method === 'GET') return { status: 200, data: { events: [] } }
      if (url.includes('/v1/permissions/groups/grp_r51_a') && method === 'DELETE') {
        groupsList = groupsList.filter((g) => g.group_id !== 'grp_r51_a')
        return { status: 200, data: { deleted: true } }
      }
      if (url.includes('/v1/permissions/groups') && method === 'GET') {
        return { status: 200, data: { groups: groupsList.map((g) => ({ ...g })) } }
      }
      if (url.includes('/v1/permissions/space-grants') && method === 'GET') return { status: 200, data: { grants: [] } }
      if (url.includes('/v1/permissions/agents/ag_r51_1/disable') && method === 'POST') {
        orgAgentsList = orgAgentsList.map((a) => (a.agent_id === 'ag_r51_1' ? { ...a, status: 'disabled' } : a))
        return { status: 200, data: { status: 'disabled' } }
      }
      if (url.includes('/v1/permissions/agents/ag_r51_1/revoke') && method === 'POST') {
        orgAgentsList = orgAgentsList.map((a) => (a.agent_id === 'ag_r51_1' ? { ...a, status: 'revoked' } : a))
        return { status: 200, data: { status: 'revoked' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') {
        return { status: 200, data: { agents: orgAgentsList.map((a) => ({ ...a })) } }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        const created = {
          key_id: 'pk_r51_saved',
          public_slug: body.public_slug,
          label: body.label,
          graph_id: body.graph_id || 'default',
          allowed_scope_ids: body.allowed_scope_ids,
          query_url: `https://api.example.com/public/${body.public_slug}`,
          revoked_at: null,
        }
        publicEndpoints = [created]
        return { status: 200, data: { ...created, api_key: 'demo-key-555' } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/activity')

  render(<App />)

  // 1. Quarantine Approve moves focus to remaining item Beta's Approve button
  const qRowA = (await screen.findByText('Write Alpha', { selector: 'strong' }, { timeout: 15000 })).closest('.adv-list-row')
  const approveA = within(qRowA).getByRole('button', { name: 'Approve' })
  approveA.focus()
  fireEvent.click(approveA)
  await waitFor(() => {
    expect(screen.queryByText('Write Alpha', { selector: 'strong' })).toBeNull()
    const qRowB = screen.getByText('Write Beta', { selector: 'strong' }).closest('.adv-list-row')
    expect(document.activeElement).toBe(within(qRowB).getByRole('button', { name: 'Approve' }))
  }, { timeout: 10000 })

  // 2. Group Delete moves focus to remaining group Beta's Delete button
  fireEvent.click(screen.getByRole('tab', { name: 'People & Groups' }))
  const gRowA = (await screen.findByText('Alpha', { selector: 'strong' }, { timeout: 10000 })).closest('.adv-list-row')
  const delAlpha = within(gRowA).getByRole('button', { name: 'Delete' })
  delAlpha.focus()
  fireEvent.click(delAlpha)
  await waitFor(() => {
    expect(screen.queryByText('Alpha', { selector: 'strong' })).toBeNull()
    const gRowB = screen.getByText('Beta', { selector: 'strong' }).closest('.adv-list-row')
    const delBeta = within(gRowB).getByRole('button', { name: 'Delete' })
    expect(delBeta.disabled).toBe(false)
    expect(document.activeElement).toBe(delBeta)
  }, { timeout: 10000 })

  // 3. Org Agent Disable moves focus to same row's Revoke; Revoke moves focus to Agent Two's Disable
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  const agRow1 = (await screen.findByText('Agent One', { selector: 'strong' }, { timeout: 10000 })).closest('.adv-list-row')
  const disable1 = within(agRow1).getByRole('button', { name: 'Disable (Kill-Switch)' })
  disable1.focus()
  fireEvent.click(disable1)
  await waitFor(() => {
    const r1 = screen.getByText('Agent One', { selector: 'strong' }).closest('.adv-list-row')
    expect(within(r1).queryByRole('button', { name: 'Disable (Kill-Switch)' })).toBeNull()
    const rev1 = within(r1).getByRole('button', { name: 'Revoke' })
    expect(rev1.disabled).toBe(false)
    expect(document.activeElement).toBe(rev1)
  }, { timeout: 10000 })

  const rev1 = within(screen.getByText('Agent One', { selector: 'strong' }).closest('.adv-list-row')).getByRole('button', { name: 'Revoke' })
  rev1.focus()
  fireEvent.click(rev1)
  await waitFor(() => {
    const r1 = screen.getByText('Agent One', { selector: 'strong' }).closest('.adv-list-row')
    expect(within(r1).queryByRole('button', { name: 'Revoke' })).toBeNull()
    const r2 = screen.getByText('Agent Two', { selector: 'strong' }).closest('.adv-list-row')
    expect(document.activeElement).toBe(within(r2).getByRole('button', { name: 'Disable (Kill-Switch)' }))
  }, { timeout: 10000 })

  // 4. "I’ve saved the key" transfers focus to Public Read Endpoints heading (not document.body)
  fireEvent.click(screen.getByLabelText('Public Docs'))
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'saved-key-ep' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Saved Key API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))
  const savedBtn = await screen.findByRole('button', { name: /I’ve saved the key/i }, { timeout: 10000 })
  savedBtn.focus()
  fireEvent.click(savedBtn)
  await waitFor(() => {
    expect(screen.queryByRole('button', { name: /I’ve saved the key/i })).toBeNull()
    expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Public Read Endpoints' }))
  }, { timeout: 10000 })
}, 60000)

test('Round 51 P2-7: dismissed GitHub configuration from #settings-github-heading does not reopen on ordinary Settings navigation', async () => {
  window.history.replaceState({}, '', '/#settings-github-heading')
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await waitFor(() => {
    expect(document.getElementById('settings-github-heading')).toBeTruthy()
  }, { timeout: 15000 })
  const doneBtn = screen.getByRole('button', { name: 'Done' })
  fireEvent.click(doneBtn)

  await waitFor(() => {
    expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
    expect(document.getElementById('settings-github-heading')).toBeNull()
  })

  // Visit Graphs & Access, then return to Settings -> GitHub configuration MUST stay closed
  fireEvent.click(screen.getByRole('button', { name: 'Graphs & Access' }))
  await screen.findByRole('tab', { name: 'Graphs & Spaces' }, { timeout: 10000 })

  fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
  await screen.findByRole('heading', { name: 'Integrations' }, { timeout: 10000 })
  expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
  expect(document.getElementById('settings-github-heading')).toBeNull()

  // A subsequent explicit #settings-github-heading deep link still reopens it cleanly
  window.location.hash = '#settings-github-heading'
  fireEvent(window, new HashChangeEvent('hashchange'))
  expect(await screen.findByRole('button', { name: 'Done' }, { timeout: 10000 })).toBeTruthy()
}, 30000)

test('Round 52 P1: temporary endpoint omission in a stale config refresh never discards an unacknowledged one-time key', async () => {
  let createdEndpoint = null
  let postCreateConfigReads = 0
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        let eps = []
        if (createdEndpoint) {
          postCreateConfigReads += 1
          // 1st post-create read: active; 2nd read: temporary omission []; 3rd+ read: active again
          eps = postCreateConfigReads === 2 ? [] : [{ ...createdEndpoint }]
        }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: 'docs',
            spaces: [{ scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true }],
            public_endpoints: eps,
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        createdEndpoint = {
          key_id: 'pk_r52_temp_omit',
          public_slug: body.public_slug,
          label: body.label,
          graph_id: body.graph_id || 'default',
          allowed_scope_ids: body.allowed_scope_ids,
          query_url: `https://api.example.com/public/${body.public_slug}`,
          revoked_at: null,
        }
        return { status: 200, data: { ...createdEndpoint, api_key: 'demo-key-666' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  fireEvent.click(await screen.findByLabelText('Public Docs', {}, { timeout: 15000 }))
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'docs-r52' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Docs R52 API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))

  await screen.findByText('demo-key-666', {}, { timeout: 10000 })
  await waitFor(() => expect(postCreateConfigReads).toBeGreaterThanOrEqual(1), { timeout: 10000 })

  // Switch graphs twice: 2nd read omits endpoint, 3rd read returns it active again
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const graphSel = await screen.findByLabelText('Spaces graph filter', {}, { timeout: 10000 })
  const firstGraph = graphSel.value
  const secondGraph = Array.from(graphSel.options).find((o) => o.value !== firstGraph).value
  fireEvent.change(graphSel, { target: { value: secondGraph } })
  await waitFor(() => expect(postCreateConfigReads).toBeGreaterThanOrEqual(2), { timeout: 10000 })

  fireEvent.change(graphSel, { target: { value: firstGraph } })
  await waitFor(() => expect(postCreateConfigReads).toBeGreaterThanOrEqual(3), { timeout: 10000 })

  // Return to Agents & Keys: both endpoint AND unacknowledged one-time key MUST remain!
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  await screen.findByText('Docs R52 API', { selector: 'strong' }, { timeout: 10000 })
  expect(screen.getByText('demo-key-666')).toBeTruthy()
}, 30000)

test('Round 52 P2-1: subsequent endpoint revocation notice supersedes an earlier agent disable notice on Agents & Keys', async () => {
  let orgAgents = [
    { agent_id: 'ag_r52_n', name: 'Notice Bot', status: 'active', harness: 'codex' },
  ]
  let endpoints = [
    {
      key_id: 'pk_r52_n',
      public_slug: 'notice-ep',
      label: 'Notice Endpoint',
      graph_id: 'default',
      allowed_scope_ids: ['docs'],
      query_url: 'https://api.example.com/public/notice-ep',
      revoked_at: null,
    },
  ]
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true }],
            public_endpoints: endpoints.map((e) => ({ ...e })),
          },
        }
      }
      if (url.includes('/v1/permissions/agents/ag_r52_n/disable') && method === 'POST') {
        orgAgents = orgAgents.map((a) => ({ ...a, status: 'disabled' }))
        return { status: 200, data: { status: 'disabled' } }
      }
      if (url.includes('/v1/permissions/agents/ag_r52_n/revoke') && method === 'POST') {
        orgAgents = orgAgents.map((a) => ({ ...a, status: 'revoked' }))
        return { status: 200, data: { status: 'revoked' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') {
        return { status: 200, data: { agents: orgAgents.map((a) => ({ ...a })) } }
      }
      if (url.includes('/v1/permissions/public-endpoints/pk_r52_n') && method === 'DELETE') {
        endpoints = []
        return { status: 200, data: { revoked: true } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  const agRow = (await screen.findByText('Notice Bot', { selector: 'strong' }, { timeout: 15000 })).closest('.adv-list-row')
  fireEvent.click(within(agRow).getByRole('button', { name: 'Disable (Kill-Switch)' }))
  await screen.findByText(/Disabled agent "Notice Bot"/i, {}, { timeout: 10000 })

  // Without leaving Agents & Keys, revoke the public endpoint -> latest revocation notice MUST win!
  const epRow = screen.getByText('Notice Endpoint', { selector: 'strong' }).closest('.adv-list-row')
  fireEvent.click(within(epRow).getByRole('button', { name: 'Revoke' }))
  fireEvent.click(await within(epRow).findByRole('button', { name: 'Confirm revoke' }))

  await waitFor(() => {
    expect(screen.queryByText('Notice Endpoint', { selector: 'strong' })).toBeNull()
    expect(screen.getByText(/Public endpoint revoked\./i)).toBeTruthy()
    expect(screen.queryByText(/Disabled agent "Notice Bot"/i)).toBeNull()
  }, { timeout: 10000 })

  // A subsequent agent revoke supersedes the endpoint revocation notice too!
  const agRow2 = screen.getByText('Notice Bot', { selector: 'strong' }).closest('.adv-list-row')
  fireEvent.click(within(agRow2).getByRole('button', { name: 'Revoke' }))
  await waitFor(() => {
    expect(screen.getByText(/Revoked agent "Notice Bot"/i)).toBeTruthy()
    expect(screen.queryByText(/Public endpoint revoked\./i)).toBeNull()
  }, { timeout: 10000 })
}, 30000)

test('Round 52 P2-2: delayed Setup exit teams reload does not overwrite a newer Settings sub-section URL', async () => {
  window.history.replaceState({}, '', '/#/settings/billing')
  let delayNextTeams = false
  let resolveDelayedTeams = null
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    if (delayNextTeams && u.includes('/v1/organizations') && (!init.method || init.method === 'GET')) {
      delayNextTeams = false
      await new Promise((resolve) => { resolveDelayedTeams = resolve })
    }
    return baseFetch(url, init)
  }))

  render(<App />)
  await waitFor(() => {
    const billingTab = screen.getByRole('tab', { name: 'Billing & Usage' })
    expect(billingTab.getAttribute('aria-selected')).toBe('true')
  }, { timeout: 15000 })
  expect(window.location.hash).toBe('#/settings/billing')

  // Enter Setup, arm delayed /v1/teams, then exit Setup via "Open my dashboard →"
  fireEvent.click(screen.getByRole('button', { name: 'Setup' }))
  const exitBtn = await screen.findByRole('button', { name: /Open my dashboard/i }, { timeout: 10000 })
  delayNextTeams = true
  fireEvent.click(exitBtn)
  await waitFor(() => expect(typeof resolveDelayedTeams).toBe('function'), { timeout: 10000 })

  // Navigate to General & Policies while delayed Setup reload is still in flight
  const generalTab = await screen.findByRole('tab', { name: 'General & Policies' }, { timeout: 10000 })
  fireEvent.click(generalTab)
  await waitFor(() => {
    expect(screen.getByRole('tab', { name: 'General & Policies' }).getAttribute('aria-selected')).toBe('true')
    expect(window.location.hash).toBe('#/settings/general')
  }, { timeout: 10000 })

  // Release delayed Setup reload -> URL MUST remain #/settings/general (never revert to #/settings/billing)!
  resolveDelayedTeams()
  await new Promise((r) => setTimeout(r, 80))
  expect(screen.getByRole('tab', { name: 'General & Policies' }).getAttribute('aria-selected')).toBe('true')
  expect(window.location.hash).toBe('#/settings/general')
}, 30000)

test('Round 53 P2-1: stale config refresh temporarily omitting a created endpoint preserves the active row and Revoke control', async () => {
  let createdEndpoint = null
  let postCreateConfigReads = 0
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        let eps = []
        if (createdEndpoint) {
          postCreateConfigReads += 1
          // 1st post-create read: active; 2nd read: temporary omission []
          eps = postCreateConfigReads === 2 ? [] : [{ ...createdEndpoint }]
        }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: 'docs',
            spaces: [{ scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true }],
            public_endpoints: eps,
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        createdEndpoint = {
          key_id: 'pk_r53_keep_row',
          public_slug: body.public_slug,
          label: body.label,
          graph_id: body.graph_id || 'default',
          allowed_scope_ids: body.allowed_scope_ids,
          query_url: `https://api.example.com/public/${body.public_slug}`,
          revoked_at: null,
        }
        return { status: 200, data: { ...createdEndpoint, api_key: 'demo-key-777' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  fireEvent.click(await screen.findByLabelText('Public Docs', {}, { timeout: 15000 }))
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'docs-r53' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Docs R53 API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))

  await screen.findByText('demo-key-777', {}, { timeout: 10000 })
  await screen.findByText('Docs R53 API', { selector: 'strong' }, { timeout: 10000 })
  await waitFor(() => expect(postCreateConfigReads).toBeGreaterThanOrEqual(1), { timeout: 10000 })

  // Switch graphs once so the 2nd post-create config refresh omits the endpoint
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const graphSel = await screen.findByLabelText('Spaces graph filter', {}, { timeout: 10000 })
  const secondGraph = Array.from(graphSel.options).find((o) => o.value !== graphSel.value).value
  fireEvent.change(graphSel, { target: { value: secondGraph } })
  await waitFor(() => expect(postCreateConfigReads).toBeGreaterThanOrEqual(2), { timeout: 10000 })

  // Return to Agents & Keys immediately (before any 3rd refresh): row, Revoke button, and key MUST all remain!
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  const row = (await screen.findByText('Docs R53 API', { selector: 'strong' }, { timeout: 10000 })).closest('.adv-list-row')
  expect(within(row).getByRole('button', { name: 'Revoke' })).toBeTruthy()
  expect(screen.getByText('demo-key-777')).toBeTruthy()
  expect(screen.queryByText('No active public read endpoints.')).toBeNull()
}, 60000)

test('Round 53 P2-2: approving a quarantined write triggers a single Activity refresh instead of three competing refreshes', async () => {
  window.history.replaceState({}, '', '/#/access/activity')
  let approvedA = false
  let postApproveQuarantineReads = 0
  let postApproveAuditReads = 0
  let postApproveAgentReads = 0
  let items = [
    { quarantine_id: 'q_r53_a', item_id: 'Write R53-A', scope_id: 'sp-eng', reason: 'quarantine_write' },
    { quarantine_id: 'q_r53_b', item_id: 'Write R53-B', scope_id: 'sp-eng', reason: 'quarantine_write' },
  ]
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            spaces: [{ scope_id: 'sp-eng', name: 'Engineering', preset: 'team_scoped' }],
            public_endpoints: [],
            pending_quarantine_count: items.length,
          },
        }
      }
      if (url.includes('/v1/permissions/quarantine/q_r53_a/decision') && method === 'POST') {
        approvedA = true
        items = items.filter((q) => q.quarantine_id !== 'q_r53_a')
        return { status: 200, data: { ok: true } }
      }
      if (url.includes('/v1/permissions/quarantine') && method === 'GET') {
        if (approvedA) {
          postApproveQuarantineReads += 1
          if (postApproveQuarantineReads >= 2) {
            return { status: 503, data: { detail: 'unexpected extra refresh' } }
          }
        }
        return { status: 200, data: { items: items.map((q) => ({ ...q })) } }
      }
      if (url.includes('/v1/permissions/audit') && method === 'GET') {
        if (approvedA) postApproveAuditReads += 1
        return { status: 200, data: { events: [] } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') {
        if (approvedA) postApproveAgentReads += 1
        return { status: 200, data: { agents: [] } }
      }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  const rowA = (await screen.findByText('Write R53-A', { selector: 'strong' }, { timeout: 15000 })).closest('.adv-list-row')
  fireEvent.click(within(rowA).getByRole('button', { name: 'Approve' }))

  await waitFor(() => {
    expect(screen.queryByText('Write R53-A', { selector: 'strong' })).toBeNull()
    expect(postApproveQuarantineReads).toBe(1)
  }, { timeout: 10000 })
  await new Promise((r) => setTimeout(r, 80))

  expect(postApproveQuarantineReads).toBe(1)
  expect(postApproveAuditReads).toBe(1)
  expect(postApproveAgentReads).toBe(1)
  expect(screen.getByText('Write R53-B', { selector: 'strong' })).toBeTruthy()
  expect(screen.queryByText(/unexpected extra refresh/i)).toBeNull()
}, 30000)

test('Round 53 P2-3: browser Back from Integrations with Connect data source open disarms the picker on return', async () => {
  window.history.replaceState({}, '', '/#/settings/general')
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('Setup guide', { selector: 'h3' }, { timeout: 15000 })

  // Switch to Integrations and open Connect data source picker
  const intTab = document.querySelector('[data-settings-section="integrations"]')
  expect(intTab).toBeTruthy()
  fireEvent.click(intTab)
  const connectBtn = await waitFor(() => {
    const el = document.querySelector('[data-connect-data-source="true"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  fireEvent.click(connectBtn)
  await waitFor(() => {
    const dlg = document.querySelector('.connect-source-modal[role="dialog"]')
    expect(dlg).toBeTruthy()
  }, { timeout: 10000 })

  // Navigate back to General & Policies via browser Back
  window.history.back()
  await screen.findByText('Setup guide', { selector: 'h3' }, { timeout: 10000 })

  // Return to Integrations -> picker MUST NOT reopen or capture focus!
  const intTab2 = document.querySelector('[data-settings-section="integrations"]')
  intTab2.focus()
  fireEvent.click(intTab2)
  await waitFor(() => {
    expect(document.querySelector('[data-connect-data-source="true"]')).toBeTruthy()
  }, { timeout: 10000 })
  expect(document.querySelector('.connect-source-modal[role="dialog"]')).toBeNull()
  expect(document.activeElement).toBe(intTab2)
}, 60000)

test('Round 53 P2-4: closing a hosted connector dialog opened from the compact directory returns focus to the initiating Configure button', async () => {
  window.history.replaceState({}, '', '/#/settings/integrations')
  const { fetchMock: baseFetch } = makeFullAppFetch()
  const connectorRow = {
    source_type: 'alpha_feed',
    name: 'Alpha Feed',
    description: 'Connect weekly aggregate metrics.',
    connected: true,
    configured: true,
    sync_status: 'ok',
    last_sync_at: '2026-12-29T12:00:00Z',
    setup: {
      discover_url: '/v1/connectors/alpha_feed/projects',
      preview_url: '/v1/connectors/alpha_feed/preview',
      confirm_url: '/v1/connectors/alpha_feed/confirm',
      sync_url: '/v1/connectors/alpha_feed/sync',
      disconnect_url: '/v1/connectors/alpha_feed/disconnect',
      fields: [],
    },
  }
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    if (u.includes('/v1/connectors/hosted/catalog') && (!init.method || init.method === 'GET')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({ connectors: [connectorRow] }),
        text: async () => JSON.stringify({ connectors: [connectorRow] }),
      }
    }
    if (u.includes('/v1/connectors/alpha_feed/projects') && (!init.method || init.method === 'GET')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({ projects: [] }),
        text: async () => JSON.stringify({ projects: [] }),
      }
    }
    return baseFetch(url, init)
  }))

  render(<App />)
  const dirRow = await waitFor(() => {
    const el = document.querySelector('[data-integration-row="hosted:alpha_feed"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 15000 })
  const dirConfigureBtn = within(dirRow).getByRole('button', { name: 'Configure' })
  dirConfigureBtn.focus()
  expect(document.activeElement).toBe(dirConfigureBtn)
  fireEvent.click(dirConfigureBtn)

  const dialog = await screen.findByRole('dialog', {}, { timeout: 10000 })
  const closeBtn = within(dialog).getByRole('button', { name: /Close/i })
  fireEvent.click(closeBtn)

  await waitFor(() => {
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(document.activeElement).toBe(dirConfigureBtn)
  }, { timeout: 10000 })
}, 60000)

test('Round 53 P2-5: failed hosted connector synchronization without last_sync_at never claims Connected & syncing', () => {
  const rows = buildCompactIntegrationRows({
    githubConnected: true,
    issuesOn: true,
    docsOn: false,
    reposCount: 2,
    sessionsOn: true,
    extractOn: true,
    sessionsCount: 3,
    hostedConnectors: [
      {
        source_type: 'alpha_feed',
        name: 'Alpha Feed',
        connected: true,
        configured: true,
        sync_status: 'failed',
        last_sync_at: null,
      },
    ],
  })
  const feedRow = rows.find((r) => r.id === 'hosted:alpha_feed')
  expect(feedRow).toBeTruthy()
  expect(feedRow.status).toBe('attention')
  expect(feedRow.statusLabel).toBe('Needs attention')
  expect(feedRow.scopeSummary).not.toMatch(/Connected & syncing/i)
  expect(feedRow.scopeSummary).toMatch(/Sync failed/i)

  const attention = filterCompactIntegrationRows(rows, { status: 'attention' })
  expect(attention.map((r) => r.id)).toContain('hosted:alpha_feed')
})

test('Round 54 P1: temporarily omitting both Space and endpoint in a stale config snapshot never suppresses the endpoint or discards its one-time key', async () => {
  let createdEndpoint = null
  let postCreateConfigReads = 0
  const docsSpace = { scope_id: 'docs', name: 'Public Docs', preset: 'org_open', is_public_queryable: true, item_count: 2 }
  const { fetchMock } = makeFullAppFetch({
    permConfigHandler: async (url, init = {}) => {
      const method = init.method || 'GET'
      if (url.includes('/v1/permissions/config') && method === 'GET') {
        let spaces = [{ ...docsSpace }]
        let eps = []
        if (createdEndpoint) {
          postCreateConfigReads += 1
          // 1st post-create read: active endpoint + Space
          // 2nd read: stale snapshot temporarily omits BOTH Space and endpoint
          // 3rd+ read: active endpoint + Space return
          if (postCreateConfigReads === 2) {
            spaces = []
            eps = []
          } else {
            spaces = [{ ...docsSpace }]
            eps = [{ ...createdEndpoint }]
          }
        }
        return {
          status: 200,
          data: {
            org_id: 'org-r8',
            entitled: true,
            enabled: true,
            mode: 'enforce',
            default_space_id: spaces.length ? 'docs' : null,
            spaces,
            public_endpoints: eps,
          },
        }
      }
      if (url.includes('/v1/permissions/public-endpoints') && method === 'POST') {
        const body = JSON.parse(init.body || '{}')
        createdEndpoint = {
          key_id: 'pk_r54_both_omit',
          public_slug: body.public_slug,
          label: body.label,
          graph_id: body.graph_id || 'default',
          allowed_scope_ids: body.allowed_scope_ids,
          query_url: `https://api.example.com/public/${body.public_slug}`,
          revoked_at: null,
        }
        return { status: 200, data: { ...createdEndpoint, api_key: 'demo-key-888' } }
      }
      if (url.includes('/v1/permissions/agents') && method === 'GET') return { status: 200, data: { agents: [] } }
      return null
    },
  })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/access/agents')

  render(<App />)
  fireEvent.click(await screen.findByLabelText('Public Docs', {}, { timeout: 15000 }))
  fireEvent.change(screen.getByPlaceholderText('product'), { target: { value: 'docs-r54' } })
  fireEvent.change(screen.getByPlaceholderText('Public Docs API'), { target: { value: 'Docs R54 API' } })
  fireEvent.click(screen.getByRole('button', { name: 'Create endpoint' }))

  await screen.findByText('demo-key-888', {}, { timeout: 10000 })
  await waitFor(() => expect(postCreateConfigReads).toBeGreaterThanOrEqual(1), { timeout: 10000 })

  // Switch graphs twice: 2nd read omits both Space and endpoint; 3rd read restores both
  fireEvent.click(screen.getByRole('tab', { name: 'Graphs & Spaces' }))
  const graphSel = await screen.findByLabelText('Spaces graph filter', {}, { timeout: 10000 })
  const firstGraph = graphSel.value
  const secondGraph = Array.from(graphSel.options).find((o) => o.value !== firstGraph).value
  fireEvent.change(graphSel, { target: { value: secondGraph } })
  await waitFor(() => expect(postCreateConfigReads).toBeGreaterThanOrEqual(2), { timeout: 10000 })

  fireEvent.change(graphSel, { target: { value: firstGraph } })
  await waitFor(() => expect(postCreateConfigReads).toBeGreaterThanOrEqual(3), { timeout: 10000 })

  // Return to Agents & Keys: endpoint row, Revoke control, and unacknowledged key MUST all remain!
  fireEvent.click(screen.getByRole('tab', { name: 'Agents & Keys' }))
  const row = (await screen.findByText('Docs R54 API', { selector: 'strong' }, { timeout: 10000 })).closest('.adv-list-row')
  expect(within(row).getByRole('button', { name: 'Revoke' })).toBeTruthy()
  expect(screen.getByText('demo-key-888')).toBeTruthy()
}, 60000)

test('Round 54 P2-2: leaving Integrations via browser Back clears an open GitHub disconnect confirmation dialog', async () => {
  window.history.replaceState({}, '', '/#/settings/general')
  const { fetchMock } = makeFullAppFetch({
    onboardingState: {
      github_connected: true,
      issues_enabled: false,
      session_recording: true,
      capture_extract: true,
      auto_inject: true,
    },
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('Setup guide', { selector: 'h3' }, { timeout: 15000 })

  // General -> Integrations -> Configure GitHub -> Disconnect GitHub
  fireEvent.click(document.querySelector('[data-settings-section="integrations"]'))
  const ghRow = await waitFor(() => {
    const el = document.querySelector('[data-integration-row="github"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  fireEvent.click(within(ghRow).getByRole('button'))
  const disconnectBtn = await screen.findByRole('button', { name: /Disconnect GitHub/i }, { timeout: 10000 })
  fireEvent.click(disconnectBtn)
  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')).toBeTruthy()
  }, { timeout: 10000 })

  // Browser Back -> General & Policies
  window.history.back()
  await screen.findByText('Setup guide', { selector: 'h3' }, { timeout: 10000 })

  // Return to Integrations -> Disconnect GitHub confirmation MUST stay closed!
  const intTab = document.querySelector('[data-settings-section="integrations"]')
  intTab.focus()
  fireEvent.click(intTab)
  await waitFor(() => {
    expect(document.querySelector('[data-integration-row="github"]')).toBeTruthy()
  }, { timeout: 10000 })
  expect(document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')).toBeNull()
}, 60000)

test('Round 54 P2-3: moving focus to integration search cancels delayed Agent session recording focus jump', async () => {
  const { fetchMock, resolveOnboarding } = makeFullAppFetch({ delayOnboarding: true })
  vi.stubGlobal('fetch', fetchMock)
  window.history.replaceState({}, '', '/#/settings')

  render(<App />)
  const sessRow = await waitFor(() => {
    const el = document.querySelector('[data-integration-row="agent_sessions"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 15000 })
  fireEvent.click(within(sessRow).getByRole('button', { name: 'Configure' }))

  // Focus the integration search input and type while onboarding is still loading
  const searchInput = screen.getByLabelText('Filter connected integrations')
  searchInput.focus()
  fireEvent.change(searchInput, { target: { value: 'git' } })
  expect(document.activeElement).toBe(searchInput)

  // Resolve delayed onboarding -> focus MUST stay in searchInput (never jump to recording switch)!
  resolveOnboarding()
  await waitFor(() => {
    expect(document.getElementById('integration-panel-sessions')).toBeTruthy()
  }, { timeout: 10000 })
  await new Promise((r) => setTimeout(r, 40))
  expect(document.activeElement).toBe(searchInput)
  expect(searchInput.value).toBe('git')
}, 60000)

test('Round 54 P2-4: dismissing ExportDialog after browser Back detaches its opener moves focus to a live fallback control', async () => {
  window.history.replaceState({}, '', '/#/settings/general')
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('Setup guide', { selector: 'h3' }, { timeout: 15000 })

  // General -> Security & Audit -> Export Organization data
  fireEvent.click(document.querySelector('[data-settings-section="security"]'))
  const exportBtn = await screen.findByRole('button', { name: /Export Organization data/i }, { timeout: 10000 })
  exportBtn.focus()
  fireEvent.click(exportBtn)
  await waitFor(() => {
    expect(document.getElementById('export-modal-title')).toBeTruthy()
  }, { timeout: 10000 })

  // Browser Back returns to General & Policies (detaching Export Organization data opener)
  window.history.back()
  await screen.findByText('Setup guide', { selector: 'h3' }, { timeout: 10000 })
  expect(exportBtn.isConnected).toBe(false)

  // Dismiss ExportDialog via Cancel -> focus MUST move to a live control (not document.body)!
  const cancelBtn = within(document.querySelector('.export-modal')).getByRole('button', { name: 'Cancel' })
  fireEvent.click(cancelBtn)
  await waitFor(() => {
    expect(document.getElementById('export-modal-title')).toBeNull()
    expect(document.activeElement).not.toBe(document.body)
    expect(document.activeElement?.isConnected).toBe(true)
  }, { timeout: 10000 })
}, 60000)

test('Round 55 P2: browser Back to Knowledge Sources while ExportDialog is open keeps newly mounted content inert, preserves Escape containment, and defers deep-link focus until close', async () => {
  window.history.replaceState({}, '', '/#/map/sources')
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await waitFor(() => {
    expect(document.getElementById('knowledge-sources-heading')).toBeTruthy()
  }, { timeout: 15000 })

  // Navigate to Graphs & Access and open Export organization
  fireEvent.click(screen.getByRole('button', { name: 'Graphs & Access' }))
  const exportBtn = await screen.findByRole('button', { name: 'Export organization' }, { timeout: 10000 })
  exportBtn.focus()
  fireEvent.click(exportBtn)
  const exportDialogEl = await waitFor(() => {
    const el = document.querySelector('.export-modal[role="dialog"]')
    expect(el).toBeTruthy()
    expect(el.contains(document.activeElement)).toBe(true)
    return el
  }, { timeout: 10000 })

  // Browser Back returns to #/map/sources while ExportDialog remains open:
  // 1) Newly mounted Sources content MUST be inside an inert subtree,
  // 2) Focus MUST stay inside ExportDialog (NOT jump to knowledge-sources-heading),
  // 3) Pressing Escape on activeElement MUST close ExportDialog and THEN land focus on knowledge-sources-heading!
  window.history.back()
  await waitFor(() => {
    const sourcesHeading = document.getElementById('knowledge-sources-heading')
    expect(sourcesHeading).toBeTruthy()
    expect(sourcesHeading.closest('[inert]')).toBeTruthy()
  }, { timeout: 10000 })
  expect(exportDialogEl.contains(document.activeElement)).toBe(true)
  expect(document.activeElement?.id).not.toBe('knowledge-sources-heading')

  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  await waitFor(() => {
    expect(document.querySelector('.export-modal[role="dialog"]')).toBeNull()
    const sourcesHeading = document.getElementById('knowledge-sources-heading')
    expect(sourcesHeading).toBeTruthy()
    expect(sourcesHeading.closest('[inert]')).toBeNull()
    expect(document.activeElement).toBe(sourcesHeading)
  }, { timeout: 10000 })
}, 60000)

test('Round 56 P1: Delete graph does not rearm over an active Export dialog across Back and Forward navigation', async () => {
  window.history.replaceState({}, '', '/#/settings/security')
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByRole('button', { name: /Export Organization data/i }, { timeout: 15000 })

  // Navigate to Graphs & Access and open Delete graph for Research
  fireEvent.click(screen.getByRole('button', { name: 'Graphs & Access' }))
  const delResearchBtn = await screen.findByRole('button', { name: 'Delete graph Research' }, { timeout: 10000 })
  fireEvent.click(delResearchBtn)
  await waitFor(() => {
    expect(document.querySelector('.graph-delete-modal[role="dialog"]')).toBeTruthy()
  }, { timeout: 10000 })

  // Press Back to Security & Audit and open Export Organization data
  window.history.back()
  const exportBtn = await screen.findByRole('button', { name: /Export Organization data/i }, { timeout: 10000 })
  exportBtn.focus()
  fireEvent.click(exportBtn)
  const exportDlg = await waitFor(() => {
    const el = document.querySelector('.export-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  // Press Forward back to Graphs & Access -> Delete graph MUST NOT rearm or make Export inert!
  window.history.forward()
  await waitFor(() => {
    const delBtn = document.querySelector('button[aria-label="Delete graph Research"]')
    expect(delBtn).toBeTruthy()
    expect(delBtn.closest('[inert]')).toBeTruthy()
  }, { timeout: 10000 })
  expect(document.querySelector('.graph-delete-modal[role="dialog"]')).toBeNull()
  expect(exportDlg.closest('[inert]')).toBeNull()
  expect(exportDlg.contains(document.activeElement)).toBe(true)

  // Escape MUST still dismiss Export cleanly
  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  await waitFor(() => {
    expect(document.querySelector('.export-modal[role="dialog"]')).toBeNull()
  }, { timeout: 10000 })
}, 60000)

test('Round 56 P2-1: Configured packs and Create key modals defer deep-link focus on Back to Knowledge Sources and land focus on Escape', async () => {
  // Variant A: Configured packs
  window.history.replaceState({}, '', '/#/map/sources')
  const { fetchMock: baseFetchA } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    if (String(url).includes('/packs')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({ revision: 1, configured: [], available: [] }),
        text: async () => JSON.stringify({ revision: 1, configured: [], available: [] }),
      }
    }
    return baseFetchA(url, init)
  }))

  const viewA = render(<App />)
  await waitFor(() => {
    expect(document.getElementById('knowledge-sources-heading')).toBeTruthy()
  }, { timeout: 15000 })

  fireEvent.click(screen.getByRole('button', { name: 'Graphs & Access' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Configured packs for graph Research' }, { timeout: 10000 }))
  const packsDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-labelledby="packs-modal-title"]')
    expect(el).toBeTruthy()
    expect(el.contains(document.activeElement)).toBe(true)
    return el
  }, { timeout: 10000 })

  window.history.back()
  await waitFor(() => {
    const heading = document.getElementById('knowledge-sources-heading')
    expect(heading).toBeTruthy()
    expect(heading.closest('[inert]')).toBeTruthy()
  }, { timeout: 10000 })
  expect(packsDlg.contains(document.activeElement)).toBe(true)

  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-labelledby="packs-modal-title"]')).toBeNull()
    const heading = document.getElementById('knowledge-sources-heading')
    expect(heading?.closest('[inert]')).toBeNull()
    expect(document.activeElement).toBe(heading)
  }, { timeout: 10000 })
  viewA.unmount()

  // Variant B: Create key for Research
  window.history.replaceState({}, '', '/#/map/sources')
  const { fetchMock: fetchB } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchB)

  const viewB = render(<App />)
  await waitFor(() => {
    expect(document.getElementById('knowledge-sources-heading')).toBeTruthy()
  }, { timeout: 15000 })

  fireEvent.click(screen.getByRole('button', { name: 'Graphs & Access' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Create key for graph Research' }, { timeout: 10000 }))
  const keyDlg = await waitFor(() => {
    const el = document.querySelector('.key-create-modal[role="dialog"]')
    expect(el).toBeTruthy()
    expect(el.contains(document.activeElement)).toBe(true)
    return el
  }, { timeout: 10000 })

  window.history.back()
  await waitFor(() => {
    const heading = document.getElementById('knowledge-sources-heading')
    expect(heading).toBeTruthy()
    expect(heading.closest('[inert]')).toBeTruthy()
  }, { timeout: 10000 })
  expect(keyDlg.contains(document.activeElement)).toBe(true)

  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  await waitFor(() => {
    expect(document.querySelector('.key-create-modal[role="dialog"]')).toBeNull()
    const heading = document.getElementById('knowledge-sources-heading')
    expect(heading?.closest('[inert]')).toBeNull()
    expect(document.activeElement).toBe(heading)
  }, { timeout: 10000 })
  viewB.unmount()
}, 60000)

test('Round 56 P2-2: failed export recovers keyboard containment after busy-disabled submit blur so Escape closes the dialog', async () => {
  let resolveExport = null
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    if (String(url).includes('/export')) {
      await new Promise((resolve) => { resolveExport = resolve })
      return {
        ok: false,
        status: 503,
        headers: { get: () => null },
        json: async () => ({ detail: 'Export upstream unavailable (503).' }),
        text: async () => JSON.stringify({ detail: 'Export upstream unavailable (503).' }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  fireEvent.click(await screen.findByRole('button', { name: 'Export organization' }, { timeout: 15000 }))
  const exportDlg = await waitFor(() => {
    const el = document.querySelector('.export-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  const submitBtn = within(exportDlg).getByRole('button', { name: 'Verify & export' })
  submitBtn.focus()
  expect(document.activeElement).toBe(submitBtn)
  fireEvent.click(submitBtn)
  await waitFor(() => expect(typeof resolveExport).toBe('function'), { timeout: 10000 })

  // During busy state, focus MUST move off the disabled submit button onto the dialog container
  expect(submitBtn.disabled).toBe(true)
  await waitFor(() => {
    expect(document.activeElement).toBe(exportDlg)
  }, { timeout: 10000 })

  // Also simulate Chromium dropping focus to document.body while busy
  const activeBeforeBlur = document.activeElement
  if (activeBeforeBlur && activeBeforeBlur !== document.body && typeof activeBeforeBlur.blur === 'function') {
    if ('disabled' in activeBeforeBlur && activeBeforeBlur.disabled) {
      activeBeforeBlur.disabled = false
      activeBeforeBlur.blur()
      activeBeforeBlur.disabled = true
    } else {
      activeBeforeBlur.blur()
    }
  }
  expect(document.activeElement).toBe(document.body)

  // Resolve HTTP 503 failure -> focus MUST recover inside ExportDialog (re-enabled submit button) so Escape closes it!
  resolveExport()
  await screen.findByText(/Export upstream unavailable \(503\)/i, {}, { timeout: 10000 })
  await waitFor(() => {
    expect(exportDlg.contains(document.activeElement)).toBe(true)
    expect(document.activeElement).not.toBe(document.body)
    expect(document.activeElement).toBe(submitBtn)
  }, { timeout: 10000 })

  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  await waitFor(() => {
    expect(document.querySelector('.export-modal[role="dialog"]')).toBeNull()
  }, { timeout: 10000 })
}, 60000)

test('Round 57 P1-1: graph creation completing while ExportDialog is open serializes the one-time key reveal until Export closes without locking either dialog', async () => {
  let resolveCreateGraph = null
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/v1/graphs') && method === 'POST') {
      await new Promise((resolve) => { resolveCreateGraph = resolve })
      return {
        ok: true,
        status: 201,
        json: async () => ({
          graph: { graph_id: 'g_newgraph1111111', name: 'NewGraph', kind: 'custom', status: 'active' },
          key_plaintext: 'demo-key-777',
        }),
        text: async () => JSON.stringify({
          graph: { graph_id: 'g_newgraph1111111', name: 'NewGraph', kind: 'custom', status: 'active' },
          key_plaintext: 'demo-key-777',
        }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  const newGraphInput = await screen.findByLabelText('New graph name', {}, { timeout: 15000 })
  fireEvent.change(newGraphInput, { target: { value: 'NewGraph' } })
  const createBtn = screen.getByRole('button', { name: '+ Create' })
  fireEvent.click(createBtn)
  await waitFor(() => expect(typeof resolveCreateGraph).toBe('function'), { timeout: 10000 })

  // Open Export organization before graph creation finishes
  const exportBtn = screen.getByRole('button', { name: 'Export organization' })
  fireEvent.click(exportBtn)
  const exportDlg = await waitFor(() => {
    const el = document.querySelector('.export-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  // Complete graph creation with one-time key while Export is open
  resolveCreateGraph()
  await new Promise((r) => setTimeout(r, 80))

  // Export MUST stay interactive (zero inert ancestors, usable Cancel button) and reveal MUST wait
  expect(exportDlg.closest('[inert]')).toBeNull()
  expect(document.querySelector('[role="dialog"][aria-label="New key — shown once"]')).toBeNull()
  const cancelBtn = within(exportDlg).getByRole('button', { name: 'Cancel' })
  expect(cancelBtn.disabled).toBe(false)
  fireEvent.click(cancelBtn)

  // Once Export closes, the preserved one-time key reveal MUST mount cleanly and stay interactive
  const revealDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="New key — shown once"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  expect(document.querySelector('.export-modal[role="dialog"]')).toBeNull()
  expect(revealDlg.closest('[inert]')).toBeNull()
  expect(revealDlg.textContent).toContain('demo-key-777')
  const savedBtn = within(revealDlg).getByRole('button', { name: 'I saved it' })
  expect(savedBtn.closest('[inert]')).toBeNull()
  fireEvent.click(savedBtn)

  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-label="New key — shown once"]')).toBeNull()
    expect(document.querySelector('[inert]')).toBeNull()
  }, { timeout: 10000 })
}, 60000)

test('Round 57 P1-2: browser Back and Forward while one-time key reveal is open keeps reveal interactive and never leaves Sources or Graphs inert', async () => {
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/v1/graphs') && method === 'POST') {
      return {
        ok: true,
        status: 201,
        json: async () => ({
          graph: { graph_id: 'g_newgraph2222222', name: 'RevealNavGraph', kind: 'custom', status: 'active' },
          key_plaintext: 'demo-key-888',
        }),
        text: async () => JSON.stringify({
          graph: { graph_id: 'g_newgraph2222222', name: 'RevealNavGraph', kind: 'custom', status: 'active' },
          key_plaintext: 'demo-key-888',
        }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#/map/sources')

  render(<App />)
  await waitFor(() => {
    expect(document.getElementById('knowledge-sources-heading')).toBeTruthy()
  }, { timeout: 15000 })

  // Navigate to Graphs & Access and create a graph -> opens one-time key reveal
  fireEvent.click(screen.getByRole('button', { name: 'Graphs & Access' }))
  const newGraphInput = await screen.findByLabelText('New graph name', {}, { timeout: 10000 })
  fireEvent.change(newGraphInput, { target: { value: 'RevealNavGraph' } })
  fireEvent.click(screen.getByRole('button', { name: '+ Create' }))

  const revealDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="New key — shown once"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  expect(revealDlg.textContent).toContain('demo-key-888')

  // Press Back to #/map/sources -> reveal MUST stay mounted and interactive (zero inert ancestors),
  // while newly mounted Sources sits inert behind it
  window.history.back()
  await waitFor(() => {
    const heading = document.getElementById('knowledge-sources-heading')
    expect(heading).toBeTruthy()
    expect(heading.closest('[inert]')).toBeTruthy()
  }, { timeout: 10000 })
  const revealOnBack = document.querySelector('[role="dialog"][aria-label="New key — shown once"]')
  expect(revealOnBack).toBeTruthy()
  expect(revealOnBack.closest('[inert]')).toBeNull()
  expect(within(revealOnBack).getByRole('button', { name: 'I saved it' }).closest('[inert]')).toBeNull()

  // Press Forward back to Graphs & Access -> reveal STILL interactive with zero inert ancestors!
  window.history.forward()
  await waitFor(() => {
    expect(document.querySelector('button[aria-label="Delete graph Research"]')).toBeTruthy()
  }, { timeout: 10000 })
  const revealOnForward = document.querySelector('[role="dialog"][aria-label="New key — shown once"]')
  expect(revealOnForward).toBeTruthy()
  expect(revealOnForward.closest('[inert]')).toBeNull()

  // Dismiss reveal -> entire dashboard MUST have zero inert elements and usable buttons
  fireEvent.click(within(revealOnForward).getByRole('button', { name: 'I saved it' }))
  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-label="New key — shown once"]')).toBeNull()
    expect(document.querySelector('[inert]')).toBeNull()
  }, { timeout: 10000 })
  expect(screen.getByRole('button', { name: 'Export organization' }).closest('[inert]')).toBeNull()
}, 60000)

test('Round 57 P2: permission widening confirmation and live summary explicitly name newly granted Read-only Space Beta alongside elevated Space Alpha', async () => {
  const storedAgent = {
    agent_id: 'ag_space_widen',
    label: 'Research Assistant',
    org_id: 'org-1',
    org_name: 'Acme',
    status: 'active',
    capabilities: ['read', 'write'],
    graph_scope: {
      mode: 'selected',
      graphs: { g_research: ['read', 'write'] },
      spaces: {
        g_research: {
          s_alpha: { actions: ['read', 'write'], allow_raw_sources: false },
        },
      },
    },
  }
  const patchBodies = []
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && (!opts.method || opts.method === 'GET')) {
      return { agents: [storedAgent] }
    }
    if (path === '/v1/me/agents/ag_space_widen' && opts.method === 'PATCH') {
      const body = JSON.parse(opts.body)
      patchBodies.push(body)
      return {
        agent: {
          ...storedAgent,
          capabilities: body.capabilities,
          graph_scope: body.graph_scope,
        },
      }
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      teams={[{ id: 'org-1', org_id: 'org-1', name: 'Acme', tier: 'team', role: 'owner' }]}
      graphsByOrg={{ 'org-1': [{ graph_id: 'g_research', name: 'Research' }] }}
      spacesByOrg={{
        'org-1': {
          g_research: [
            { scope_id: 's_alpha', name: 'Alpha', preset: 'team_scoped' },
            { scope_id: 's_beta', name: 'Beta', preset: 'team_scoped' },
          ],
        },
      }}
      advancedByOrg={{ 'org-1': true }}
    />,
  )

  fireEvent.click(await screen.findByRole('button', { name: /Edit permissions/i }))
  fireEvent.click(await screen.findByRole('button', { name: /Expand spaces for Research/i }))

  const initialSummary = document.querySelector('.pm-summary[role="status"]')?.textContent || ''
  expect(initialSummary).toContain('Research / Alpha (Read, Write)')
  expect(initialSummary).not.toContain('Beta')

  // Enable Read on Research / Beta
  const betaRead = await screen.findByLabelText('Research / Beta — Read')
  expect(betaRead.checked).toBe(false)
  fireEvent.click(betaRead)
  expect(betaRead.checked).toBe(true)

  // Updated live summary MUST explicitly name Research / Beta alongside Research / Alpha
  const updatedSummary = document.querySelector('.pm-summary[role="status"]')?.textContent || ''
  expect(updatedSummary).toContain('Research / Beta')
  expect(updatedSummary).toContain('Research / Alpha (Read, Write)')

  // Click Save permissions -> widening confirmation MUST explicitly identify Beta and Read!
  fireEvent.click(screen.getByRole('button', { name: /Save permissions/i }))
  const confirmBox = await waitFor(() => {
    const el = document.querySelector('.ca-widen-confirm')
    expect(el).toBeTruthy()
    return el
  })
  expect(confirmBox.textContent).toContain('Research / Beta (Read)')
  expect(confirmBox.textContent).toContain('Read on Research / Beta')

  // Confirm & widen -> PATCH adds s_beta Read
  fireEvent.click(within(confirmBox).getByRole('button', { name: 'Confirm & widen' }))
  await waitFor(() => expect(patchBodies).toHaveLength(1))
  expect(patchBodies[0].graph_scope.spaces.g_research.s_beta.actions).toEqual(['read'])
}, 60000)

test('Round 58 P1: graph creation completing while + Connect data source picker is open defers key reveal until picker closes without locking either dialog', async () => {
  let resolveCreateGraph = null
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/v1/graphs') && method === 'POST') {
      await new Promise((resolve) => { resolveCreateGraph = resolve })
      return {
        ok: true,
        status: 201,
        json: async () => ({
          graph: { graph_id: 'g_newgraph3333333', name: 'PickerOverlapGraph', kind: 'custom', status: 'active' },
          key_plaintext: 'demo-key-666',
        }),
        text: async () => JSON.stringify({
          graph: { graph_id: 'g_newgraph3333333', name: 'PickerOverlapGraph', kind: 'custom', status: 'active' },
          key_plaintext: 'demo-key-666',
        }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  const newGraphInput = await screen.findByLabelText('New graph name', {}, { timeout: 15000 })
  fireEvent.change(newGraphInput, { target: { value: 'PickerOverlapGraph' } })
  fireEvent.click(screen.getByRole('button', { name: '+ Create' }))
  await waitFor(() => expect(typeof resolveCreateGraph).toBe('function'), { timeout: 10000 })

  // Navigate to Settings -> Integrations and open + Connect data source picker
  fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
  const pickerBtn = await screen.findByRole('button', { name: /\+ Connect data source/i }, { timeout: 10000 })
  fireEvent.click(pickerBtn)
  const pickerDlg = await waitFor(() => {
    const el = document.querySelector('.connect-source-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  // Complete graph creation with one-time key while picker is open
  resolveCreateGraph()
  await new Promise((r) => setTimeout(r, 80))

  // Picker MUST remain interactive (zero inert ancestors, usable Close button) and reveal MUST wait
  expect(pickerDlg.closest('[inert]')).toBeNull()
  expect(document.querySelector('[role="dialog"][aria-label="New key — shown once"]')).toBeNull()
  const closePickerBtn = within(pickerDlg).getByRole('button', { name: /Close/i })
  expect(closePickerBtn.closest('[inert]')).toBeNull()
  fireEvent.click(closePickerBtn)

  // Once picker closes, the preserved one-time key reveal MUST surface cleanly with zero inert ancestors
  const revealDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="New key — shown once"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  expect(revealDlg.closest('[inert]')).toBeNull()
  expect(revealDlg.textContent).toContain('demo-key-666')
  const savedBtn = within(revealDlg).getByRole('button', { name: 'I saved it' })
  expect(savedBtn.closest('[inert]')).toBeNull()
  fireEvent.click(savedBtn)

  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-label="New key — shown once"]')).toBeNull()
    expect(document.querySelector('[inert]')).toBeNull()
  }, { timeout: 10000 })
}, 60000)

test('Round 58 P2-1: returning from Setup via browser Back restores background inert containment for a pending one-time key reveal', async () => {
  let resolveCreateGraph = null
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/v1/graphs') && method === 'POST') {
      await new Promise((resolve) => { resolveCreateGraph = resolve })
      return {
        ok: true,
        status: 201,
        json: async () => ({
          graph: { graph_id: 'g_newgraph4444444', name: 'SetupReturnGraph', kind: 'custom', status: 'active' },
          key_plaintext: 'demo-key-555',
        }),
        text: async () => JSON.stringify({
          graph: { graph_id: 'g_newgraph4444444', name: 'SetupReturnGraph', kind: 'custom', status: 'active' },
          key_plaintext: 'demo-key-555',
        }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  const newGraphInput = await screen.findByLabelText('New graph name', {}, { timeout: 15000 })
  fireEvent.change(newGraphInput, { target: { value: 'SetupReturnGraph' } })
  fireEvent.click(screen.getByRole('button', { name: '+ Create' }))
  await waitFor(() => expect(typeof resolveCreateGraph).toBe('function'), { timeout: 10000 })

  // Navigate to Settings, then enter Setup (welcomeMode=true)
  fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
  await screen.findByRole('button', { name: /\+ Connect data source/i }, { timeout: 10000 })
  fireEvent.click(screen.getByRole('button', { name: 'Setup' }))
  await waitFor(() => {
    expect(document.querySelector('.setup-header')).toBeNull()
  }, { timeout: 10000 })

  // Complete graph creation while Setup is displayed, then press browser Back to Settings
  resolveCreateGraph()
  await new Promise((r) => setTimeout(r, 80))
  window.history.back()

  const revealDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="New key — shown once"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  expect(revealDlg.textContent).toContain('demo-key-555')
  expect(revealDlg.closest('[inert]')).toBeNull()
  // Background header MUST be marked inert when returning from Setup with an active reveal!
  await waitFor(() => {
    const header = document.querySelector('header.dash-header')
    expect(header).toBeTruthy()
    expect(header.hasAttribute('inert')).toBe(true)
  }, { timeout: 10000 })

  fireEvent.click(within(revealDlg).getByRole('button', { name: 'I saved it' }))
  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-label="New key — shown once"]')).toBeNull()
    expect(document.querySelector('[inert]')).toBeNull()
  }, { timeout: 10000 })
}, 60000)

test('Round 58 P2-2: All-graphs Write widening confirmation omits read-only Space Beta under per-Space ceiling', async () => {
  const storedAgent = {
    agent_id: 'ag_all_space_cap',
    label: 'All Graphs Bot',
    org_id: 'org-1',
    org_name: 'Acme',
    status: 'active',
    capabilities: ['read'],
    allowed_actions: ['read', 'write'],
    allowed_spaces: {
      g_research: {
        s_alpha: { name: 'Alpha', actions: ['read', 'write'], allow_raw_sources: false },
        s_beta: { name: 'Beta', actions: ['read'], allow_raw_sources: false },
      },
    },
    graph_scope: {
      mode: 'all',
      graphs: {},
      spaces: {},
    },
  }
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && (!opts.method || opts.method === 'GET')) {
      return { agents: [storedAgent] }
    }
    if (path === '/v1/me/agents/ag_all_space_cap' && opts.method === 'PATCH') {
      const body = JSON.parse(opts.body)
      return { agent: { ...storedAgent, capabilities: body.capabilities, graph_scope: body.graph_scope } }
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      teams={[{ id: 'org-1', org_id: 'org-1', name: 'Acme', tier: 'team', role: 'member' }]}
      graphsByOrg={{ 'org-1': [{ graph_id: 'g_research', name: 'Research' }] }}
      spacesByOrg={{
        'org-1': {
          g_research: [
            { scope_id: 's_alpha', name: 'Alpha', preset: 'team_scoped' },
            { scope_id: 's_beta', name: 'Beta', preset: 'team_scoped' },
          ],
        },
      }}
      advancedByOrg={{ 'org-1': true }}
    />,
  )

  fireEvent.click(await screen.findByRole('button', { name: /Edit permissions/i }))
  fireEvent.click(await screen.findByRole('button', { name: /Expand spaces for Research/i }))

  // Beta Write checkbox MUST be disabled and unchecked under the read-only Space ceiling
  const betaWrite = await screen.findByLabelText('Research / Beta — Write')
  expect(betaWrite.disabled).toBe(true)
  expect(betaWrite.checked).toBe(false)

  // Enable All graphs — Write and click Save permissions
  const allWrite = await screen.findByLabelText('All graphs — Write')
  fireEvent.click(allWrite)
  expect(allWrite.checked).toBe(true)
  expect(betaWrite.checked).toBe(false)

  fireEvent.click(screen.getByRole('button', { name: /Save permissions/i }))
  const confirmBox = await waitFor(() => {
    const el = document.querySelector('.ca-widen-confirm')
    expect(el).toBeTruthy()
    return el
  })
  expect(confirmBox.textContent).toContain('Adds Research / Alpha (Write).')
  expect(confirmBox.textContent).not.toContain('Beta')
}, 60000)

test('Round 59 P2: re-enabling All graphs clears per-Space Raw sources instead of confirming an unpersisted grant, while Space mode persists Raw sources', async () => {
  let storedAgent = {
    agent_id: 'ag_raw_all_mode',
    label: 'Raw Sources Bot',
    org_id: 'org-1',
    org_name: 'Acme',
    status: 'active',
    capabilities: ['read'],
    allowed_actions: ['read'],
    allowed_spaces: {
      g_research: {
        s_alpha: { name: 'Alpha', actions: ['read'], allow_raw_sources: true },
        s_beta: { name: 'Beta', actions: ['read'], allow_raw_sources: false },
      },
    },
    graph_scope: {
      mode: 'all',
      graphs: {},
      spaces: {},
    },
  }
  const patchBodies = []
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && (!opts.method || opts.method === 'GET')) {
      return { agents: [storedAgent] }
    }
    if (path === '/v1/me/agents/ag_raw_all_mode' && opts.method === 'PATCH') {
      const body = JSON.parse(opts.body)
      patchBodies.push(body)
      storedAgent = {
        ...storedAgent,
        capabilities: body.capabilities,
        graph_scope: body.graph_scope || storedAgent.graph_scope,
      }
      return { agent: storedAgent }
    }
    return {}
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org-1"
      teams={[{ id: 'org-1', org_id: 'org-1', name: 'Acme', tier: 'team', role: 'owner' }]}
      graphsByOrg={{ 'org-1': [{ graph_id: 'g_research', name: 'Research' }] }}
      spacesByOrg={{
        'org-1': {
          g_research: [
            { scope_id: 's_alpha', name: 'Alpha', preset: 'team_scoped' },
            { scope_id: 's_beta', name: 'Beta', preset: 'team_scoped' },
          ],
        },
      }}
      advancedByOrg={{ 'org-1': true }}
    />,
  )

  fireEvent.click(await screen.findByRole('button', { name: /Edit permissions/i }))
  fireEvent.click(await screen.findByRole('button', { name: /Expand spaces for Research/i }))

  // Enable Raw sources on Research / Alpha -> switches draft to selected mode with Raw sources checked
  const alphaRaw = await screen.findByLabelText(/Research \/ Alpha — Raw sources/i)
  expect(alphaRaw.checked).toBe(false)
  fireEvent.click(alphaRaw)
  expect(alphaRaw.checked).toBe(true)

  // Re-enable All graphs -> Raw sources MUST immediately clear (All graphs cannot grant per-Space Raw sources)
  const allGraphsToggle = screen.getByLabelText(/^All graphs$/i)
  fireEvent.click(allGraphsToggle)
  expect(allGraphsToggle.checked).toBe(true)
  expect(alphaRaw.checked).toBe(false)

  // Saving unchanged All graphs MUST NOT show a false Raw sources confirmation or send a no-op PATCH
  fireEvent.click(screen.getByRole('button', { name: /Save permissions/i }))
  await waitFor(() => {
    expect(document.querySelector('[data-agent-editor="ag_raw_all_mode"]')).toBeNull()
  })
  expect(document.querySelector('.ca-widen-confirm')).toBeNull()
  expect(patchBodies).toHaveLength(0)

  // Now enable Raw sources on Research / Alpha and save WITHOUT switching back to All graphs -> MUST confirm & persist!
  fireEvent.click(await screen.findByRole('button', { name: /Edit permissions/i }))
  fireEvent.click(await screen.findByRole('button', { name: /Expand spaces for Research/i }))
  const alphaRaw2 = await screen.findByLabelText(/Research \/ Alpha — Raw sources/i)
  fireEvent.click(alphaRaw2)
  expect(alphaRaw2.checked).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: /Save permissions/i }))
  const confirmBox = await waitFor(() => {
    const el = document.querySelector('.ca-widen-confirm')
    expect(el).toBeTruthy()
    return el
  })
  expect(confirmBox.textContent).toContain('Research / Alpha (Raw sources)')
  fireEvent.click(within(confirmBox).getByRole('button', { name: 'Confirm & widen' }))
  await waitFor(() => expect(patchBodies).toHaveLength(1))
  expect(patchBodies[0].graph_scope?.mode).toBe('selected')
  expect(patchBodies[0].graph_scope?.spaces?.g_research?.s_alpha?.allow_raw_sources).toBe(true)
}, 60000)

test('Round 60 P1: resumed Export after password reauth defers behind an active Configured packs dialog until it closes', async () => {
  let exportCalls = 0
  let identityCalls = 0
  let resolveDelayedIdentity = null
  const { fetchMock: baseFetch } = makeFullAppFetch({
    identityHandler: async () => {
      identityCalls += 1
      if (identityCalls >= 2) {
        await new Promise((resolve) => { resolveDelayedIdentity = resolve })
      }
      return {
        status: 200,
        data: {
          email: 'owner@acme.co',
          methods: [{ provider: 'email' }],
        },
      }
    },
  })
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/auth/password') && method === 'POST') {
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ ok: true }),
        text: async () => JSON.stringify({ ok: true }),
      }
    }
    if (u.includes('/packs')) {
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ revision: 1, configured: [], available: [] }),
        text: async () => JSON.stringify({ revision: 1, configured: [], available: [] }),
      }
    }
    if (u.includes('/export')) {
      exportCalls += 1
      if (exportCalls === 1) {
        return {
          ok: false,
          status: 403,
          headers: { get: () => 'application/json' },
          json: async () => ({ detail: { code: 'REAUTH_REQUIRED', message: 'Fresh sign-in required.' } }),
          text: async () => JSON.stringify({ detail: { code: 'REAUTH_REQUIRED', message: 'Fresh sign-in required.' } }),
        }
      }
      return {
        ok: false,
        status: 503,
        headers: { get: () => 'application/json' },
        json: async () => ({ detail: 'Export upstream unavailable (503).' }),
        text: async () => JSON.stringify({ detail: 'Export upstream unavailable (503).' }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  fireEvent.click(await screen.findByRole('button', { name: 'Export organization' }, { timeout: 15000 }))
  const exportDlg = await waitFor(() => {
    const el = document.querySelector('.export-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  fireEvent.click(within(exportDlg).getByRole('button', { name: 'Verify & export' }))

  // ReauthDialog opens -> submit password (triggers delayed identity refresh)
  const reauthDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Confirm it\'s you"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  const pwdInput = await within(reauthDlg).findByLabelText(/Password/i, {}, { timeout: 10000 })
  fireEvent.change(pwdInput, { target: { value: 'correct-pass' } })
  fireEvent.click(within(reauthDlg).getByRole('button', { name: /^Confirm$/i }))
  await waitFor(() => expect(typeof resolveDelayedIdentity).toBe('function'), { timeout: 10000 })

  // While identity refresh is pending, open Configured packs for Research
  fireEvent.click(await screen.findByRole('button', { name: 'Configured packs for graph Research' }, { timeout: 10000 }))
  const packsDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-labelledby="packs-modal-title"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  // Resolve identity refresh -> resumed export runs and returns HTTP 503 while Configured packs is open
  resolveDelayedIdentity()
  await waitFor(() => expect(exportCalls).toBe(2), { timeout: 10000 })
  await new Promise((r) => setTimeout(r, 80))

  // Configured packs MUST stay interactive with zero inert ancestors; Export MUST wait until packs closes
  expect(packsDlg.closest('[inert]')).toBeNull()
  expect(document.querySelector('.export-modal[role="dialog"]')).toBeNull()
  const closePacksBtn = within(packsDlg).getByRole('button', { name: /Close/i })
  expect(closePacksBtn.closest('[inert]')).toBeNull()
  fireEvent.click(closePacksBtn)

  // Once Configured packs closes, Export surfaces with the preserved 503 error and Escape dismisses it cleanly
  const resumedExportDlg = await waitFor(() => {
    const el = document.querySelector('.export-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  expect(resumedExportDlg.closest('[inert]')).toBeNull()
  expect(resumedExportDlg.textContent).toContain('Export upstream unavailable (503)')
  expect(resumedExportDlg.contains(document.activeElement)).toBe(true)

  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  await waitFor(() => {
    expect(document.querySelector('.export-modal[role="dialog"]')).toBeNull()
    expect(document.querySelector('[inert]')).toBeNull()
  }, { timeout: 10000 })
}, 60000)

test('Round 60 P2-1: pending graph deletion does not reopen over Export across Back/Forward and preserves Export focus on 503 failure', async () => {
  let resolveDelete = null
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/v1/graphs/g_bbbbbbbbbbbbbbbb') && method === 'DELETE') {
      await new Promise((resolve) => { resolveDelete = resolve })
      return {
        ok: false,
        status: 503,
        json: async () => ({ detail: 'Delete graph unavailable (503).' }),
        text: async () => JSON.stringify({ detail: 'Delete graph unavailable (503).' }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#/settings/security')

  render(<App />)
  await screen.findByRole('button', { name: /Export Organization data/i }, { timeout: 15000 })

  // Navigate to Graphs & Access, confirm Delete graph Research (delayed DELETE)
  fireEvent.click(screen.getByRole('button', { name: 'Graphs & Access' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Delete graph Research' }, { timeout: 10000 }))
  const delDlg = await waitFor(() => {
    const el = document.querySelector('.graph-delete-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  fireEvent.change(within(delDlg).getByLabelText('Type delete to confirm'), { target: { value: 'delete' } })
  fireEvent.click(within(delDlg).getByRole('button', { name: 'Delete graph' }))
  await waitFor(() => expect(typeof resolveDelete).toBe('function'), { timeout: 10000 })

  // Press Back to Security & Audit, open Export Organization data, then press Forward to Graphs & Access
  window.history.back()
  const exportBtn = await screen.findByRole('button', { name: /Export Organization data/i }, { timeout: 10000 })
  fireEvent.click(exportBtn)
  const exportDlg = await waitFor(() => {
    const el = document.querySelector('.export-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  window.history.forward()
  await waitFor(() => {
    expect(document.querySelector('button[aria-label="Delete graph Research"]')).toBeTruthy()
  }, { timeout: 10000 })

  // Delete graph MUST NOT remount over Export while DELETE is pending
  expect(document.querySelector('.graph-delete-modal[role="dialog"]')).toBeNull()
  expect(exportDlg.closest('[inert]')).toBeNull()
  expect(exportDlg.contains(document.activeElement)).toBe(true)

  // Resolve pending DELETE with HTTP 503 -> Export MUST remain focused and dismissible via Escape
  resolveDelete()
  await new Promise((r) => setTimeout(r, 80))
  expect(exportDlg.closest('[inert]')).toBeNull()
  expect(exportDlg.contains(document.activeElement)).toBe(true)
  expect(document.activeElement).not.toBe(document.body)

  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  await waitFor(() => {
    expect(document.querySelector('.export-modal[role="dialog"]')).toBeNull()
    expect(document.querySelector('[inert]')).toBeNull()
  }, { timeout: 10000 })
}, 60000)

test('Round 60 P2-2: Clear filters in Connect a data source picker restores focus to search input so Escape closes the modal', async () => {
  window.history.replaceState({}, '', '/#/settings/integrations')
  const { fetchMock } = makeFullAppFetch()
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  fireEvent.click(await screen.findByRole('button', { name: /\+ Connect data source/i }, { timeout: 15000 }))
  const pickerDlg = await waitFor(() => {
    const el = document.querySelector('.connect-source-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  const searchInput = within(pickerDlg).getByLabelText('Search data sources')
  fireEvent.change(searchInput, { target: { value: 'zzzz-unmatched-source' } })
  const clearBtn = await within(pickerDlg).findByRole('button', { name: 'Clear filters' }, { timeout: 10000 })
  clearBtn.focus()
  expect(document.activeElement).toBe(clearBtn)
  fireEvent.click(clearBtn)

  // Clear filters unmounts itself -> focus MUST land on search input (never document.body) so Escape closes picker!
  await waitFor(() => {
    expect(document.activeElement).toBe(searchInput)
    expect(pickerDlg.contains(document.activeElement)).toBe(true)
  }, { timeout: 10000 })

  fireEvent.keyDown(document.activeElement, { key: 'Escape' })
  await waitFor(() => {
    expect(document.querySelector('.connect-source-modal[role="dialog"]')).toBeNull()
    expect(document.querySelector('[inert]')).toBeNull()
  }, { timeout: 10000 })
}, 60000)

test('Round 61 P1: delayed login-method unlink 403 REAUTH_REQUIRED defers ReauthDialog behind open Connect a data source picker until picker closes', async () => {
  let resolveUnlink = null
  const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
  try {
    const { fetchMock: baseFetch } = makeFullAppFetch({
      identityHandler: async () => ({
        status: 200,
        data: {
          email: 'owner@acme.co',
          email_confirmed_at: '2026-01-01T00:00:00Z',
          login_methods: 3,
          methods: [
            { id: 'id_email', provider: 'email', provider_id: 'p_email' },
            { id: 'id_github', provider: 'github', provider_id: 'p_github', login: 'octocat' },
            { id: 'id_google', provider: 'google', provider_id: 'p_google', login: 'owner@acme.co' },
          ],
        },
      }),
    })
    vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
      const u = String(url)
      const method = (init.method || 'GET').toUpperCase()
      if (u.includes('/v1/user/identity/unlink') && method === 'POST') {
        await new Promise((resolve) => { resolveUnlink = resolve })
        return {
          ok: false,
          status: 403,
          headers: { get: () => 'application/json' },
          json: async () => ({ detail: 'REAUTH_REQUIRED' }),
          text: async () => JSON.stringify({ detail: 'REAUTH_REQUIRED' }),
        }
      }
      return baseFetch(url, init)
    }))
    window.history.replaceState({}, '', '/#/profile')

    render(<App />)
    const removeBtns = await screen.findAllByRole('button', { name: 'Remove' }, { timeout: 15000 })
    expect(removeBtns.length).toBeGreaterThanOrEqual(1)
    fireEvent.click(removeBtns[0])
    await waitFor(() => expect(typeof resolveUnlink).toBe('function'), { timeout: 10000 })

    // Navigate to Settings -> Integrations and open + Connect data source while unlink is pending
    fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
    fireEvent.click(await screen.findByRole('button', { name: /\+ Connect data source/i }, { timeout: 10000 }))
    const pickerDlg = await waitFor(() => {
      const el = document.querySelector('.connect-source-modal[role="dialog"]')
      expect(el).toBeTruthy()
      return el
    }, { timeout: 10000 })

    // Resolve unlink with 403 REAUTH_REQUIRED while picker is open
    resolveUnlink()
    await new Promise((r) => setTimeout(r, 80))

    // Picker MUST stay interactive with zero inert ancestors; ReauthDialog MUST defer until picker closes
    expect(pickerDlg.closest('[inert]')).toBeNull()
    expect(document.querySelector('[role="dialog"][aria-label="Confirm it\'s you"]')).toBeNull()
    const closePickerBtn = within(pickerDlg).getByRole('button', { name: /Close/i })
    expect(closePickerBtn.closest('[inert]')).toBeNull()
    fireEvent.click(closePickerBtn)

    // Once picker closes, ReauthDialog surfaces cleanly with zero inert ancestors and usable controls
    const reauthDlg = await waitFor(() => {
      const el = document.querySelector('[role="dialog"][aria-label="Confirm it\'s you"]')
      expect(el).toBeTruthy()
      return el
    }, { timeout: 10000 })
    expect(reauthDlg.closest('[inert]')).toBeNull()
    const closeReauthBtn = within(reauthDlg).getByRole('button', { name: /Close/i })
    expect(closeReauthBtn.closest('[inert]')).toBeNull()
    fireEvent.click(closeReauthBtn)

    await waitFor(() => {
      expect(document.querySelector('[role="dialog"][aria-label="Confirm it\'s you"]')).toBeNull()
      expect(document.querySelector('[inert]')).toBeNull()
    }, { timeout: 10000 })
  } finally {
    confirmSpy.mockRestore()
  }
}, 60000)

test('Round 61 P2-1: browser Back and Forward during pending account deletion preserves the Deletion scheduled receipt', async () => {
  let resolveDeleteAccount = null
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/v1/user/account') && method === 'DELETE') {
      await new Promise((resolve) => { resolveDeleteAccount = resolve })
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({
          teams_deleted: ['team-solo-1'],
          hard_delete_after: '2027-02-01T00:00:00Z',
        }),
        text: async () => JSON.stringify({
          teams_deleted: ['team-solo-1'],
          hard_delete_after: '2027-02-01T00:00:00Z',
        }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#settings-memory-heading')

  render(<App />)
  await waitFor(() => {
    expect(document.getElementById('settings-memory-heading')).toBeTruthy()
  }, { timeout: 15000 })

  // Navigate to Profile via account menu
  fireEvent.click(screen.getByRole('button', { name: /Account menu/i }))
  fireEvent.click(await screen.findByRole('button', { name: 'Profile' }, { timeout: 10000 }))
  fireEvent.click(await screen.findByRole('button', { name: 'Delete account' }, { timeout: 10000 }))
  const delDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Delete account"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  fireEvent.click(within(delDlg).getByRole('button', { name: 'Delete my account' }))
  await waitFor(() => expect(typeof resolveDeleteAccount).toBe('function'), { timeout: 10000 })

  // Press Back while DELETE is pending, resolve with receipt, then press Forward back to Profile
  window.history.back()
  await waitFor(() => {
    expect(document.getElementById('settings-memory-heading')).toBeTruthy()
  }, { timeout: 10000 })

  resolveDeleteAccount()
  await new Promise((r) => setTimeout(r, 80))

  window.history.forward()
  const receiptDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Delete account"]')
    expect(el).toBeTruthy()
    expect(el.textContent).toContain('Deletion scheduled')
    return el
  }, { timeout: 10000 })
  expect(receiptDlg.textContent).toContain('team-solo-1')
  expect(within(receiptDlg).getByRole('button', { name: 'Sign out' })).toBeTruthy()
}, 60000)

test('Round 61 P2-2: browser Back and Forward during pending GitHub disconnect preserves unconfirmed-revocation warning', async () => {
  let resolveDisconnect = null
  let githubConnected = true
  const { fetchMock: baseFetch } = makeFullAppFetch({
    onboardingState: { github_connected: true, github_account: 'octocat' },
  })
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/v1/onboarding/github/disconnect') && method === 'POST') {
      await new Promise((resolve) => { resolveDisconnect = resolve })
      githubConnected = false
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ revoked: false, revoke_reason: 'network' }),
        text: async () => JSON.stringify({ revoked: false, revoke_reason: 'network' }),
      }
    }
    if (u.includes('/v1/onboarding/state') && method === 'GET') {
      const payload = {
        onboarding: {
          github_connected: githubConnected,
          issues_enabled: false,
          session_recording: true,
          capture_extract: true,
          auto_inject: true,
        },
      }
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => payload,
        text: async () => JSON.stringify(payload),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#/')

  render(<App />)
  await screen.findByRole('button', { name: 'Settings' }, { timeout: 15000 })

  // Navigate from Overview to Settings -> Integrations, configure GitHub, confirm Disconnect
  fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
  const ghRow = await waitFor(() => {
    const row = document.querySelector('[data-integration-row="github"]')
    expect(row).toBeTruthy()
    return row
  }, { timeout: 10000 })
  fireEvent.click(within(ghRow).getByRole('button', { name: /Configure/i }))
  fireEvent.click(await screen.findByRole('button', { name: 'Disconnect GitHub' }, { timeout: 10000 }))
  const discDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  fireEvent.click(within(discDlg).getByRole('button', { name: 'Disconnect' }))
  await waitFor(() => expect(typeof resolveDisconnect).toBe('function'), { timeout: 10000 })

  // Press Back to Overview while disconnect is pending, resolve with unconfirmed revocation, then press Forward
  window.history.back()
  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')).toBeNull()
  }, { timeout: 10000 })

  resolveDisconnect()
  await new Promise((r) => setTimeout(r, 80))

  window.history.forward()
  const outcomeDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')
    expect(el).toBeTruthy()
    expect(el.textContent).toContain('revocation was not confirmed')
    return el
  }, { timeout: 10000 })
  expect(outcomeDlg.textContent).toContain('GitHub → Settings → Applications')
}, 60000)
