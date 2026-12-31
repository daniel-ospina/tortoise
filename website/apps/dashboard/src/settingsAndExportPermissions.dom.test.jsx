// settingsAndExportPermissions.dom.test.jsx — Stage 5 (#17585) Connected Agents & Permissions Matrix DOM tests (Shard 2/4)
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
