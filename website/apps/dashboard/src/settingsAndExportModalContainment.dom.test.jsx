// settingsAndExportModalContainment.dom.test.jsx — Stage 5 (#17585) History & Modal Containment DOM tests (Shard 4/4)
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
import { HostedConnectorsPanel } from './HostedConnectorsPanel.jsx'
import { PermissionMatrix } from './PermissionMatrix.jsx'
import { ProfileTab } from './profile.jsx'
import { App } from './main.jsx'
import { makeFullAppFetch } from './settingsAndExportTestHelpers.mjs'

vi.setConfig({ testTimeout: 15000 })

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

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

test('Round 62 P1: returning via Forward to Delete account or GitHub disconnect receipts while Configured packs is open defers the receipt without locking Configured packs', async () => {
  // Variant A: Delete account receipt returning on Forward behind Configured packs
  let resolveDeleteAccount = null
  const { fetchMock: baseFetchA } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/packs')) {
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ revision: 1, configured: [], available: [] }),
        text: async () => JSON.stringify({ revision: 1, configured: [], available: [] }),
      }
    }
    if (u.includes('/v1/user/account') && method === 'DELETE') {
      await new Promise((resolve) => { resolveDeleteAccount = resolve })
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({
          teams_deleted: ['team-solo-r62'],
          hard_delete_after: '2027-02-01T00:00:00Z',
        }),
        text: async () => JSON.stringify({
          teams_deleted: ['team-solo-r62'],
          hard_delete_after: '2027-02-01T00:00:00Z',
        }),
      }
    }
    return baseFetchA(url, init)
  }))
  window.history.replaceState({}, '', '/#/access/graphs')

  const viewA = render(<App />)
  await screen.findByRole('button', { name: 'Configured packs for graph Research' }, { timeout: 15000 })

  // Navigate to Profile, start account deletion, press Back to Graphs & Access, open Configured packs
  fireEvent.click(screen.getByRole('button', { name: /Account menu/i }))
  fireEvent.click(await screen.findByRole('button', { name: 'Profile' }, { timeout: 10000 }))
  fireEvent.click(await screen.findByRole('button', { name: 'Delete account' }, { timeout: 10000 }))
  const delDlgA = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Delete account"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  fireEvent.click(within(delDlgA).getByRole('button', { name: 'Delete my account' }))
  await waitFor(() => expect(typeof resolveDeleteAccount).toBe('function'), { timeout: 10000 })

  window.history.back()
  fireEvent.click(await screen.findByRole('button', { name: 'Configured packs for graph Research' }, { timeout: 10000 }))
  const packsDlgA = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-labelledby="packs-modal-title"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  // Resolve DELETE while Configured packs is open, then press Forward back to Profile
  resolveDeleteAccount()
  await new Promise((r) => setTimeout(r, 80))

  window.history.forward()
  await waitFor(() => {
    expect(document.getElementById('delete-account-heading')).toBeTruthy()
  }, { timeout: 10000 })

  // Configured packs MUST stay interactive with zero inert ancestors; Delete account receipt MUST defer
  expect(packsDlgA.closest('[inert]')).toBeNull()
  expect(document.querySelector('[role="dialog"][aria-label="Delete account"]')).toBeNull()
  const closePacksA = within(packsDlgA).getByRole('button', { name: /Close/i })
  expect(closePacksA.closest('[inert]')).toBeNull()
  fireEvent.click(closePacksA)

  // Once Configured packs closes, Deletion scheduled receipt surfaces cleanly with zero inert ancestors
  const receiptDlgA = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Delete account"]')
    expect(el).toBeTruthy()
    expect(el.textContent).toContain('Deletion scheduled')
    return el
  }, { timeout: 10000 })
  expect(receiptDlgA.closest('[inert]')).toBeNull()
  expect(within(receiptDlgA).getByRole('button', { name: 'Sign out' }).closest('[inert]')).toBeNull()
  viewA.unmount()

  // Variant B: GitHub disconnect warning returning on Forward behind Configured packs
  let resolveDisconnect = null
  let githubConnected = true
  const { fetchMock: baseFetchB } = makeFullAppFetch({
    onboardingState: { github_connected: true, github_account: 'octocat' },
  })
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/packs')) {
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ revision: 1, configured: [], available: [] }),
        text: async () => JSON.stringify({ revision: 1, configured: [], available: [] }),
      }
    }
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
    return baseFetchB(url, init)
  }))
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  await screen.findByRole('button', { name: 'Configured packs for graph Research' }, { timeout: 15000 })

  // Navigate to Settings -> Integrations, submit GitHub disconnect, press Back, open Configured packs
  fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
  const ghRowB = await waitFor(() => {
    const row = document.querySelector('[data-integration-row="github"]')
    expect(row).toBeTruthy()
    return row
  }, { timeout: 10000 })
  fireEvent.click(within(ghRowB).getByRole('button', { name: /Configure/i }))
  fireEvent.click(await screen.findByRole('button', { name: 'Disconnect GitHub' }, { timeout: 10000 }))
  const discDlgB = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  fireEvent.click(within(discDlgB).getByRole('button', { name: 'Disconnect' }))
  await waitFor(() => expect(typeof resolveDisconnect).toBe('function'), { timeout: 10000 })

  window.history.back()
  fireEvent.click(await screen.findByRole('button', { name: 'Configured packs for graph Research' }, { timeout: 10000 }))
  const packsDlgB = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-labelledby="packs-modal-title"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  resolveDisconnect()
  await new Promise((r) => setTimeout(r, 80))

  window.history.forward()
  await waitFor(() => {
    expect(document.getElementById('settings-memory-heading')).toBeTruthy()
  }, { timeout: 10000 })

  // Configured packs MUST stay interactive with zero inert ancestors; GitHub warning MUST defer
  expect(packsDlgB.closest('[inert]')).toBeNull()
  expect(document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')).toBeNull()
  const closePacksB = within(packsDlgB).getByRole('button', { name: /Close/i })
  expect(closePacksB.closest('[inert]')).toBeNull()
  fireEvent.click(closePacksB)

  // Once Configured packs closes, GitHub warning surfaces cleanly with zero inert ancestors
  const warnDlgB = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')
    expect(el).toBeTruthy()
    expect(el.textContent).toContain('revocation was not confirmed')
    return el
  }, { timeout: 10000 })
  expect(warnDlgB.closest('[inert]')).toBeNull()
  expect(within(warnDlgB).getByRole('button', { name: 'Close' }).closest('[inert]')).toBeNull()
}, 60000)

test('Round 62 P2-1: failed account deletion and GitHub disconnect (HTTP 503) preserve error and retry dialogs across browser Back and Forward', async () => {
  // Variant A: Delete account HTTP 503 across Back/Forward
  let resolveDelete503 = null
  const { fetchMock: baseFetchA } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/v1/user/account') && method === 'DELETE') {
      await new Promise((resolve) => { resolveDelete503 = resolve })
      return {
        ok: false,
        status: 503,
        headers: { get: () => 'application/json' },
        json: async () => ({ detail: 'Account service temporarily unavailable' }),
        text: async () => JSON.stringify({ detail: 'Account service temporarily unavailable' }),
      }
    }
    return baseFetchA(url, init)
  }))
  window.history.replaceState({}, '', '/#settings-memory-heading')

  const viewA = render(<App />)
  await waitFor(() => {
    expect(document.getElementById('settings-memory-heading')).toBeTruthy()
  }, { timeout: 15000 })

  fireEvent.click(screen.getByRole('button', { name: /Account menu/i }))
  fireEvent.click(await screen.findByRole('button', { name: 'Profile' }, { timeout: 10000 }))
  fireEvent.click(await screen.findByRole('button', { name: 'Delete account' }, { timeout: 10000 }))
  const delDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Delete account"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  fireEvent.click(within(delDlg).getByRole('button', { name: 'Delete my account' }))
  await waitFor(() => expect(typeof resolveDelete503).toBe('function'), { timeout: 10000 })

  window.history.back()
  await waitFor(() => {
    expect(document.getElementById('settings-memory-heading')).toBeTruthy()
  }, { timeout: 10000 })

  resolveDelete503()
  await new Promise((r) => setTimeout(r, 80))

  window.history.forward()
  const errDlgA = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Delete account"]')
    expect(el).toBeTruthy()
    expect(el.textContent).toContain('Account service temporarily unavailable')
    return el
  }, { timeout: 10000 })
  expect(within(errDlgA).getByRole('button', { name: 'Delete my account' }).disabled).toBe(false)

  // Also verify pressing Back AFTER the 503 error is visible (busy === false) preserves the error dialog
  window.history.back()
  await waitFor(() => {
    expect(document.getElementById('settings-memory-heading')).toBeTruthy()
    expect(document.querySelector('[role="dialog"][aria-label="Delete account"]')).toBeNull()
  }, { timeout: 10000 })
  window.history.forward()
  const errDlgA2 = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Delete account"]')
    expect(el).toBeTruthy()
    expect(el.textContent).toContain('Account service temporarily unavailable')
    return el
  }, { timeout: 10000 })
  expect(within(errDlgA2).getByRole('button', { name: 'Delete my account' }).disabled).toBe(false)

  fireEvent.click(within(errDlgA2).getByRole('button', { name: 'Cancel' }))
  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-label="Delete account"]')).toBeNull()
    expect(document.activeElement).not.toBe(document.body)
    expect(document.activeElement?.isConnected).toBe(true)
  }, { timeout: 10000 })
  viewA.unmount()

  // Variant B: GitHub disconnect HTTP 503 across Back/Forward
  let resolveDisconnect503 = null
  const { fetchMock: baseFetchB } = makeFullAppFetch({
    onboardingState: { github_connected: true, github_account: 'octocat' },
  })
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/v1/onboarding/github/disconnect') && method === 'POST') {
      await new Promise((resolve) => { resolveDisconnect503 = resolve })
      return {
        ok: false,
        status: 503,
        headers: { get: () => 'application/json' },
        json: async () => ({ detail: 'GitHub revoke temporarily unavailable' }),
        text: async () => JSON.stringify({ detail: 'GitHub revoke temporarily unavailable' }),
      }
    }
    return baseFetchB(url, init)
  }))
  window.history.replaceState({}, '', '/#/')

  render(<App />)
  await screen.findByRole('button', { name: 'Settings' }, { timeout: 15000 })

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
  await waitFor(() => expect(typeof resolveDisconnect503).toBe('function'), { timeout: 10000 })

  window.history.back()
  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')).toBeNull()
  }, { timeout: 10000 })

  resolveDisconnect503()
  await new Promise((r) => setTimeout(r, 80))

  window.history.forward()
  const errDlgB = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')
    expect(el).toBeTruthy()
    expect(el.textContent).toContain('GitHub revoke temporarily unavailable')
    return el
  }, { timeout: 10000 })
  expect(within(errDlgB).getByRole('button', { name: 'Disconnect' }).disabled).toBe(false)

  // Also verify pressing Back AFTER the 503 error is visible (busy === false) preserves the error dialog
  window.history.back()
  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')).toBeNull()
  }, { timeout: 10000 })
  window.history.forward()
  const errDlgB2 = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')
    expect(el).toBeTruthy()
    expect(el.textContent).toContain('GitHub revoke temporarily unavailable')
    return el
  }, { timeout: 10000 })
  expect(within(errDlgB2).getByRole('button', { name: 'Disconnect' }).disabled).toBe(false)
}, 60000)

test('Round 62 P2-2: closing a restored GitHub disconnect warning after Back and Forward lands focus on a connected Integrations control instead of document.body', async () => {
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

  // Back to Overview unmounts SettingsTab (clearing activeConfigPanel), resolve while off-tab, then Forward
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

  // Closing the restored warning unmounts the transient GitHub card -> focus MUST land on a connected Integrations control
  fireEvent.click(within(outcomeDlg).getByRole('button', { name: 'Close' }))
  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-label="Disconnect GitHub"]')).toBeNull()
    expect(document.getElementById('settings-github-heading')).toBeNull()
    expect(document.querySelector('[inert]')).toBeNull()
    expect(document.activeElement).not.toBe(document.body)
    expect(document.activeElement?.isConnected).toBe(true)
  }, { timeout: 10000 })
  const ghRowBtn = document.querySelector('[data-integration-row="github"] button')
  const integrationsHeading = document.getElementById('settings-memory-heading')
  expect([ghRowBtn, integrationsHeading]).toContain(document.activeElement)
}, 60000)

test('Round 63 P1: delayed hosted connector return defers ConnectorModal behind open Connect a data source picker until picker closes', async () => {
  let resolveCatalog = null
  const alphaConnector = {
    source_type: 'alpha_feed',
    name: 'Alpha Feed',
    description: 'Connect weekly aggregate metrics.',
    connected: true,
    configured: false,
    sync_status: null,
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
  }
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    if (u.includes('/v1/connectors/alpha_feed/projects')) {
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ projects: [{ id: 'p_1', name: 'Main' }] }),
        text: async () => JSON.stringify({ projects: [{ id: 'p_1', name: 'Main' }] }),
      }
    }
    if (u.includes('/v1/connectors') && !u.includes('/v1/connectors/alpha_feed/')) {
      await new Promise((resolve) => { resolveCatalog = resolve })
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ connectors: [alphaConnector] }),
        text: async () => JSON.stringify({ connectors: [alphaConnector] }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/?hosted_connector=alpha_feed&status=connected')

  render(<App />)
  const connectBtn = await screen.findByRole('button', { name: /\+ Connect data source/i }, { timeout: 15000 })
  await waitFor(() => expect(typeof resolveCatalog).toBe('function'), { timeout: 10000 })

  // Open + Connect data source before the delayed hosted-connector catalog resolves
  fireEvent.click(connectBtn)
  const pickerDlg = await waitFor(() => {
    const el = document.querySelector('.connect-source-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  // Resolve the catalog while the picker is open
  resolveCatalog()
  await new Promise((r) => setTimeout(r, 80))

  // Picker MUST stay interactive with zero inert ancestors; ConnectorModal MUST defer until picker closes
  expect(pickerDlg.closest('[inert]')).toBeNull()
  expect(document.querySelector('[role="dialog"][aria-labelledby="hosted-connector-title-alpha_feed"]')).toBeNull()
  const closePickerBtn = within(pickerDlg).getByRole('button', { name: /Close/i })
  expect(closePickerBtn.closest('[inert]')).toBeNull()
  fireEvent.click(closePickerBtn)

  // Once picker closes, ConnectorModal surfaces cleanly with zero inert ancestors and usable Close button
  const connDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-labelledby="hosted-connector-title-alpha_feed"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  expect(connDlg.closest('[inert]')).toBeNull()
  expect(connDlg.textContent).toContain('Connected. Review your settings and preview data before saving.')
  const closeConnBtn = within(connDlg).getByRole('button', { name: /Close/i })
  expect(closeConnBtn.closest('[inert]')).toBeNull()
  fireEvent.click(closeConnBtn)

  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-labelledby="hosted-connector-title-alpha_feed"]')).toBeNull()
    expect(document.querySelector('[inert]')).toBeNull()
  }, { timeout: 10000 })
}, 60000)

test('Round 64 P1: selecting a hosted connector from the picker while a one-time key reveal is queued settles without a mutual deferral loop', async () => {
  let resolveCreateGraph = null
  const alphaConnector = {
    source_type: 'alpha_feed',
    name: 'Alpha Feed',
    description: 'Connect weekly aggregate metrics.',
    connected: false,
    configured: false,
    sync_status: null,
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
  }
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    const method = (init.method || 'GET').toUpperCase()
    if (u.includes('/v1/graphs') && method === 'POST') {
      await new Promise((resolve) => { resolveCreateGraph = resolve })
      return {
        ok: true,
        status: 201,
        headers: { get: () => 'application/json' },
        json: async () => ({
          graph: { graph_id: 'g_newgraph6400001', name: 'Q3 Plan', kind: 'custom', status: 'active' },
          key_plaintext: 'demo-key-640',
        }),
        text: async () => JSON.stringify({
          graph: { graph_id: 'g_newgraph6400001', name: 'Q3 Plan', kind: 'custom', status: 'active' },
          key_plaintext: 'demo-key-640',
        }),
      }
    }
    if (u.includes('/v1/connectors') && !u.includes('/v1/connectors/alpha_feed/')) {
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ connectors: [alphaConnector] }),
        text: async () => JSON.stringify({ connectors: [alphaConnector] }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#/access/graphs')

  render(<App />)
  const nameInput = await screen.findByLabelText('New graph name', {}, { timeout: 15000 })
  fireEvent.change(nameInput, { target: { value: 'Q3 Plan' } })
  fireEvent.click(screen.getByRole('button', { name: '+ Create' }))
  await waitFor(() => expect(typeof resolveCreateGraph).toBe('function'), { timeout: 10000 })

  // Navigate to Settings -> Integrations and open + Connect data source while graph creation is pending
  fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
  const connectBtn = await screen.findByRole('button', { name: /\+ Connect data source/i }, { timeout: 10000 })
  await waitFor(() => {
    expect(document.querySelector('[data-hosted-connector-key="alpha_feed"]')).toBeTruthy()
  }, { timeout: 10000 })
  fireEvent.click(connectBtn)
  const pickerDlg = await waitFor(() => {
    const el = document.querySelector('.connect-source-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  // Complete graph creation while picker is open -> revealKey queues behind picker
  resolveCreateGraph()
  await new Promise((r) => setTimeout(r, 80))
  expect(document.querySelector('[role="dialog"][aria-label="New key — shown once"]')).toBeNull()
  expect(pickerDlg.closest('[inert]')).toBeNull()

  // Select Alpha Feed inside the picker -> revealKey MUST settle cleanly without oscillating against ConnectorModal
  fireEvent.click(within(pickerDlg).getByRole('button', { name: /Alpha Feed/i }))
  const revealDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-label="New key — shown once"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  // Confirm stable state across ticks (zero oscillation / double mount)
  await new Promise((r) => setTimeout(r, 120))
  expect(document.querySelector('[role="dialog"][aria-label="New key — shown once"]')).toBe(revealDlg)
  expect(revealDlg.closest('[inert]')).toBeNull()
  expect(document.querySelector('[role="dialog"][aria-labelledby="hosted-connector-title-alpha_feed"]')).toBeNull()

  // Closing revealKey surfaces Alpha Feed ConnectorModal cleanly with zero inert ancestors
  fireEvent.click(within(revealDlg).getByRole('button', { name: /I saved it/i }))
  const connDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-labelledby="hosted-connector-title-alpha_feed"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  expect(connDlg.closest('[inert]')).toBeNull()
  fireEvent.click(within(connDlg).getByRole('button', { name: /Close/i }))
  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-labelledby="hosted-connector-title-alpha_feed"]')).toBeNull()
    expect(document.querySelector('[inert]')).toBeNull()
  }, { timeout: 10000 })
}, 60000)

test('Round 64 P2-1: selecting a different connector in the picker does not inherit another connector return status', async () => {
  let resolveCatalog = null
  const alphaConnector = {
    source_type: 'alpha_feed',
    name: 'Alpha Feed',
    description: 'Connected feed.',
    connected: true,
    configured: false,
    sync_status: null,
    decision_heading: 'Where is your Alpha Feed hosted?',
    connection_methods: [
      { id: 'cloud', label: 'Alpha Cloud', description: 'Cloud', recommended: true, kind: 'oauth', available: true, start_url: '/v1/connectors/alpha_feed/oauth/start', fields: [] },
    ],
    setup: { discover_url: '/v1/connectors/alpha_feed/projects', fields: [] },
  }
  const betaConnector = {
    source_type: 'beta_feed',
    name: 'Beta Feed',
    description: 'Disconnected feed.',
    connected: false,
    configured: false,
    sync_status: null,
    decision_heading: 'Where is your Beta Feed hosted?',
    connection_methods: [
      { id: 'cloud', label: 'Beta Cloud', description: 'Cloud', recommended: true, kind: 'oauth', available: true, start_url: '/v1/connectors/beta_feed/oauth/start', fields: [] },
    ],
    setup: { discover_url: '/v1/connectors/beta_feed/projects', fields: [] },
  }
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    if (u.includes('/v1/connectors') && !u.includes('/v1/connectors/alpha_feed/') && !u.includes('/v1/connectors/beta_feed/')) {
      await new Promise((resolve) => { resolveCatalog = resolve })
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ connectors: [alphaConnector, betaConnector] }),
        text: async () => JSON.stringify({ connectors: [alphaConnector, betaConnector] }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/?hosted_connector=alpha_feed&status=connected')

  render(<App />)
  const connectBtn = await screen.findByRole('button', { name: /\+ Connect data source/i }, { timeout: 15000 })
  await waitFor(() => expect(typeof resolveCatalog).toBe('function'), { timeout: 10000 })

  fireEvent.click(connectBtn)
  const pickerDlg = await waitFor(() => {
    const el = document.querySelector('.connect-source-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  resolveCatalog()
  const betaBtn = await within(pickerDlg).findByRole('button', { name: /Beta Feed/i }, { timeout: 10000 })
  fireEvent.click(betaBtn)

  const betaDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-labelledby="hosted-connector-title-beta_feed"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  expect(betaDlg.textContent).toContain('Where is your Beta Feed hosted?')
  expect(betaDlg.textContent).not.toContain('Connected. Review your settings and preview data before saving.')
}, 60000)

test('Round 64 P2-2: leaving Integrations clears stale picker catalog and vanished connector selection restores focus off document.body', async () => {
  // Part A: leaving Integrations -> General -> Integrations with delayed catalog clears stale Alpha Feed from picker
  let catalogCall = 0
  let resolveSecondCatalog = null
  const alphaConnector = {
    source_type: 'alpha_feed',
    name: 'Alpha Feed',
    description: 'Metrics feed.',
    connected: false,
    configured: false,
    sync_status: null,
    decision_heading: 'Where is your Alpha Feed hosted?',
    connection_methods: [],
    setup: { fields: [] },
  }
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    if (u.includes('/v1/connectors') && !u.includes('/v1/connectors/alpha_feed/')) {
      catalogCall += 1
      if (catalogCall === 1) {
        return {
          ok: true,
          status: 200,
          headers: { get: () => 'application/json' },
          json: async () => ({ connectors: [alphaConnector] }),
          text: async () => JSON.stringify({ connectors: [alphaConnector] }),
        }
      }
      await new Promise((resolve) => { resolveSecondCatalog = resolve })
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ connectors: [] }),
        text: async () => JSON.stringify({ connectors: [] }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/#/settings/integrations')

  const viewA = render(<App />)
  await waitFor(() => {
    expect(document.querySelector('[data-hosted-connector-key="alpha_feed"]')).toBeTruthy()
  }, { timeout: 15000 })

  // Switch to General & Policies, then return to Integrations while second catalog load is pending
  fireEvent.click(screen.getByRole('tab', { name: /General & Policies/i }))
  await waitFor(() => {
    expect(document.getElementById('settings-memory-heading')).toBeNull()
  }, { timeout: 10000 })
  fireEvent.click(screen.getByRole('tab', { name: /^Integrations$/i }))
  const connectBtn = await screen.findByRole('button', { name: /\+ Connect data source/i }, { timeout: 10000 })
  await waitFor(() => expect(typeof resolveSecondCatalog).toBe('function'), { timeout: 10000 })

  // Picker MUST NOT display stale Alpha Feed while refreshed catalog is still pending
  fireEvent.click(connectBtn)
  const pickerDlg = await waitFor(() => {
    const el = document.querySelector('.connect-source-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  expect(within(pickerDlg).queryByRole('button', { name: /Alpha Feed/i })).toBeNull()
  resolveSecondCatalog()
  fireEvent.click(within(pickerDlg).getByRole('button', { name: /Close/i }))
  await waitFor(() => {
    expect(document.querySelector('.connect-source-modal[role="dialog"]')).toBeNull()
    expect(document.activeElement).not.toBe(document.body)
  }, { timeout: 10000 })
  viewA.unmount()

  // Part B: HostedConnectorsPanel receiving initialOpenSource that vanishes in loaded catalog restores focus to trigger
  let resolveMissingCatalog = null
  const onClearReturn = vi.fn()
  const triggerRef = { current: null }
  const api = vi.fn(async () => {
    await new Promise((resolve) => { resolveMissingCatalog = resolve })
    return { connectors: [] }
  })
  render(
    <div>
      <button type="button" data-connect-data-source="true" ref={(el) => { triggerRef.current = el }}>
        + Connect data source
      </button>
      <HostedConnectorsPanel
        api={api}
        orgId="org_1"
        initialOpenSource="alpha_feed"
        initialTriggerRef={triggerRef}
        onClearReturn={onClearReturn}
      />
    </div>,
  )
  await waitFor(() => expect(typeof resolveMissingCatalog).toBe('function'), { timeout: 10000 })
  document.body.focus()
  resolveMissingCatalog()
  await waitFor(() => {
    expect(onClearReturn).toHaveBeenCalledTimes(1)
    expect(document.activeElement).toBe(triggerRef.current)
    expect(document.activeElement).not.toBe(document.body)
  }, { timeout: 10000 })
}, 60000)

test('Round 65 P2-1: missing returning connector does not steal focus from an active control when catalog resolves', async () => {
  let resolveCatalog = null
  const betaConnector = {
    source_type: 'beta_feed',
    name: 'Beta Feed',
    description: 'Other feed.',
    connected: false,
    configured: false,
    sync_status: null,
    decision_heading: 'Where is your Beta Feed hosted?',
    connection_methods: [],
    setup: { fields: [] },
  }
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    if (u.includes('/v1/connectors') && !u.includes('/v1/connectors/beta_feed/')) {
      await new Promise((resolve) => { resolveCatalog = resolve })
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ connectors: [betaConnector] }),
        text: async () => JSON.stringify({ connectors: [betaConnector] }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/?hosted_connector=alpha_feed&status=connected')

  render(<App />)
  const filterInput = await screen.findByLabelText('Filter connected integrations', {}, { timeout: 15000 })
  await waitFor(() => expect(typeof resolveCatalog).toBe('function'), { timeout: 10000 })

  filterInput.focus()
  fireEvent.change(filterInput, { target: { value: 'Git' } })
  expect(document.activeElement).toBe(filterInput)

  // Resolve catalog with only Beta Feed (Alpha is missing) -> focus MUST remain on filterInput
  resolveCatalog()
  await waitFor(() => {
    expect(document.querySelector('[data-hosted-connector-key="beta_feed"]')).toBeTruthy()
  }, { timeout: 10000 })
  await new Promise((r) => setTimeout(r, 80))
  expect(document.activeElement).toBe(filterInput)
}, 60000)

test('Round 65 P2-2: selecting the returning connector from the picker restores focus to + Connect data source on close', async () => {
  let resolveCatalog = null
  const alphaConnector = {
    source_type: 'alpha_feed',
    name: 'Alpha Feed',
    description: 'Connected feed.',
    connected: true,
    configured: false,
    sync_status: null,
    decision_heading: 'Where is your Alpha Feed hosted?',
    connection_methods: [
      { id: 'cloud', label: 'Alpha Cloud', description: 'Cloud', recommended: true, kind: 'oauth', available: true, start_url: '/v1/connectors/alpha_feed/oauth/start', fields: [] },
    ],
    setup: { discover_url: '/v1/connectors/alpha_feed/projects', fields: [] },
  }
  const betaConnector = {
    source_type: 'beta_feed',
    name: 'Beta Feed',
    description: 'Disconnected feed.',
    connected: false,
    configured: false,
    sync_status: null,
    decision_heading: 'Where is your Beta Feed hosted?',
    connection_methods: [],
    setup: { fields: [] },
  }
  const { fetchMock: baseFetch } = makeFullAppFetch()
  vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
    const u = String(url)
    if (u.includes('/v1/connectors/alpha_feed/projects')) {
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ projects: [{ id: 'p_1', name: 'Main' }] }),
        text: async () => JSON.stringify({ projects: [{ id: 'p_1', name: 'Main' }] }),
      }
    }
    if (u.includes('/v1/connectors') && !u.includes('/v1/connectors/alpha_feed/')) {
      await new Promise((resolve) => { resolveCatalog = resolve })
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ connectors: [alphaConnector, betaConnector] }),
        text: async () => JSON.stringify({ connectors: [alphaConnector, betaConnector] }),
      }
    }
    return baseFetch(url, init)
  }))
  window.history.replaceState({}, '', '/?hosted_connector=alpha_feed&status=connected')

  render(<App />)
  const connectBtn = await screen.findByRole('button', { name: /\+ Connect data source/i }, { timeout: 15000 })
  await waitFor(() => expect(typeof resolveCatalog).toBe('function'), { timeout: 10000 })

  // Open picker, resolve catalog with Alpha + Beta, then explicitly select Alpha inside the picker
  fireEvent.click(connectBtn)
  const pickerDlg = await waitFor(() => {
    const el = document.querySelector('.connect-source-modal[role="dialog"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })

  resolveCatalog()
  const alphaBtn = await within(pickerDlg).findByRole('button', { name: /Alpha Feed/i }, { timeout: 10000 })
  fireEvent.click(alphaBtn)

  const alphaDlg = await waitFor(() => {
    const el = document.querySelector('[role="dialog"][aria-labelledby="hosted-connector-title-alpha_feed"]')
    expect(el).toBeTruthy()
    return el
  }, { timeout: 10000 })
  fireEvent.click(within(alphaDlg).getByRole('button', { name: /Close/i }))

  // Focus MUST restore to the + Connect data source opener (not the separate Alpha connector tile)
  await waitFor(() => {
    expect(document.querySelector('[role="dialog"][aria-labelledby="hosted-connector-title-alpha_feed"]')).toBeNull()
    expect(document.activeElement).toBe(connectBtn)
  }, { timeout: 10000 })
}, 60000)
