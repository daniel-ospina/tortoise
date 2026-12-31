// settingsAndExportFocusFlows.dom.test.jsx — Stage 5 (#17585) Deep Links, Focus & Navigation DOM tests (Shard 3/4)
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
import { makeFullAppFetch } from './settingsAndExportTestHelpers.mjs'

vi.setConfig({ testTimeout: 15000 })

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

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
