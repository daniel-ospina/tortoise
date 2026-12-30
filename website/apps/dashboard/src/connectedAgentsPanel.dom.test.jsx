// connectedAgentsPanel.dom.test.jsx — Stage 5 (#17585) DOM tests for personal
// Profile → Connected Agents (available to all users incl. non-admin members):
// multi-org grouping, Capped by your access badge, live narrowing immediately,
// single-confirm widening without OAuth re-connect, pause/resume, and revoke.
import React from 'react'
import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { ConnectedAgentsPanel } from './ConnectedAgentsPanel.jsx'

afterEach(() => cleanup())

const TEAMS = [
  { org_id: 'org_work', org_name: 'Work Org', role: 'member', tier: 'team' },
  { org_id: 'org_personal', org_name: 'Personal Org', role: 'owner', tier: 'solo' },
]

const AGENTS = [
  {
    agent_id: 'ag_claude_work',
    kind: 'oauth',
    label: 'Claude Desktop',
    org_id: 'org_work',
    org_name: 'Work Org',
    status: 'active',
    capabilities: ['read', 'write', 'share_external'],
    graph_scope: { mode: 'selected', graphs: { g_eng: ['read', 'write'] } },
    last_used_at: '2026-12-29T10:00:00Z',
  },
  {
    agent_id: 'ag_cursor_personal',
    kind: 'oauth',
    label: 'Cursor',
    org_id: 'org_personal',
    org_name: 'Personal Org',
    status: 'active',
    capabilities: ['read'],
    graph_scope: { mode: 'selected', graphs: { g_notes: ['read'] } },
    last_used_at: '2026-12-28T10:00:00Z',
  },
]

test('#17585: groups agents by Organization, shows Capped by your access for non-admin member, narrows immediately, confirms widening, pauses & revokes', async () => {
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && !opts.method) {
      return { agents: AGENTS }
    }
    if (opts.method === 'PATCH') {
      const body = JSON.parse(opts.body)
      const id = path.split('/').pop()
      const base = AGENTS.find((a) => a.agent_id === id)
      return { agent: { ...base, ...body } }
    }
    if (opts.method === 'DELETE') {
      return { revoked: true }
    }
    throw new Error(`Unexpected call: ${opts.method || 'GET'} ${path}`)
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org_work"
      teams={TEAMS}
      currentOrgGraphs={[
        { graph_id: 'g_eng', name: 'Engineering' },
        { graph_id: 'g_docs', name: 'Docs' },
      ]}
      graphsByOrg={{
        org_work: [
          { graph_id: 'g_eng', name: 'Engineering' },
          { graph_id: 'g_docs', name: 'Docs' },
        ],
        org_personal: [{ graph_id: 'g_notes', name: 'Personal Notes' }],
      }}
    />,
  )

  await screen.findByText('Claude Desktop')
  expect(screen.getByText('Work Org')).toBeTruthy()
  expect(screen.getByText('Personal Org')).toBeTruthy()

  // Work Org agent has share_external while user role is member -> Capped by your access
  const workRow = screen.getByText('Claude Desktop').closest('li')
  expect(within(workRow).getByText('Capped by your access')).toBeTruthy()

  // Live narrowing on Claude Desktop saves immediately without confirmation prompt
  // AND clamps away ceiling-exceeding share_external so PATCH never 403s.
  fireEvent.click(within(workRow).getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(within(workRow).getByLabelText('Engineering — Write'))
  fireEvent.click(within(workRow).getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => {
    expect(api).toHaveBeenCalledWith(
      '/v1/me/agents/ag_claude_work',
      expect.objectContaining({ method: 'PATCH' }),
    )
  })
  const workPatchCall = api.mock.calls.find(([p, o]) => p === '/v1/me/agents/ag_claude_work' && o?.method === 'PATCH')
  const workPatchBody = JSON.parse(workPatchCall[1].body)
  expect(workPatchBody.capabilities).toEqual(['read'])
  expect(workPatchBody.capabilities).not.toContain('share_external')
  expect(screen.queryByRole('button', { name: 'Confirm & widen' })).toBeNull()

  // Widening on Personal Org Cursor requires a single confirmation before PATCH
  const personalRow = screen.getByText('Cursor').closest('li')
  fireEvent.click(within(personalRow).getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(within(personalRow).getByLabelText('Personal Notes — Write'))
  fireEvent.click(within(personalRow).getByRole('button', { name: 'Save permissions' }))
  const confirmBtn = await within(personalRow).findByRole('button', { name: 'Confirm & widen' })
  expect(api.mock.calls.filter(([p, o]) => p === '/v1/me/agents/ag_cursor_personal' && o?.method === 'PATCH')).toHaveLength(0)

  fireEvent.click(confirmBtn)
  await waitFor(() => {
    expect(api).toHaveBeenCalledWith(
      '/v1/me/agents/ag_cursor_personal',
      expect.objectContaining({ method: 'PATCH' }),
    )
  })

  // Pause sends status: 'paused'
  fireEvent.click(within(personalRow).getByRole('button', { name: 'Pause' }))
  await waitFor(() => {
    expect(api).toHaveBeenCalledWith(
      '/v1/me/agents/ag_cursor_personal',
      expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ status: 'paused' }) }),
    )
  })

  // Revoke sends DELETE after inline confirm and removes row
  fireEvent.click(within(personalRow).getByRole('button', { name: 'Revoke' }))
  fireEvent.click(within(personalRow).getByRole('button', { name: 'Confirm revoke' }))
  await waitFor(() => {
    expect(api).toHaveBeenCalledWith(
      '/v1/me/agents/ag_cursor_personal',
      expect.objectContaining({ method: 'DELETE' }),
    )
  })
  expect(screen.queryByText('Cursor')).toBeNull()
})

test('#17585 review P1: Team/Enterprise Space-enforced org loads spaces in editor and includes graph_scope.spaces on PATCH', async () => {
  const spaceAgent = {
    agent_id: 'ag_team_spaces',
    kind: 'oauth',
    label: 'Team Assistant',
    org_id: 'org_work',
    org_name: 'Work Org',
    status: 'active',
    capabilities: ['read', 'write'],
    graph_scope: {
      mode: 'selected',
      graphs: { g_eng: ['read', 'write'] },
      spaces: {
        g_eng: {
          core: { actions: ['read', 'write'], allow_raw_sources: false },
        },
      },
    },
    last_used_at: '2026-12-29T10:00:00Z',
  }
  const api = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && !opts.method) return { agents: [spaceAgent] }
    if (opts.method === 'PATCH') {
      return { agent: { ...spaceAgent, ...JSON.parse(opts.body) } }
    }
    throw new Error(`Unexpected call: ${opts.method || 'GET'} ${path}`)
  })

  render(
    <ConnectedAgentsPanel
      api={api}
      currentOrgId="org_work"
      teams={TEAMS}
      currentOrgGraphs={[{ graph_id: 'g_eng', name: 'Engineering' }]}
      currentOrgSpaces={[
        { scope_id: 'core', name: 'Core' },
        { scope_id: 'infra', name: 'Infra' },
      ]}
    />,
  )

  await screen.findByText('Team Assistant')
  const row = screen.getByText('Team Assistant').closest('li')
  fireEvent.click(within(row).getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(within(row).getByRole('button', { name: 'Expand spaces for Engineering' }))
  fireEvent.click(within(row).getByLabelText('Engineering / Core — Write'))
  fireEvent.click(within(row).getByRole('button', { name: 'Save permissions' }))

  await waitFor(() => {
    expect(api).toHaveBeenCalledWith(
      '/v1/me/agents/ag_team_spaces',
      expect.objectContaining({ method: 'PATCH' }),
    )
  })
  const patchCall = api.mock.calls.find(([p, o]) => p === '/v1/me/agents/ag_team_spaces' && o?.method === 'PATCH')
  const body = JSON.parse(patchCall[1].body)
  expect(body.graph_scope.spaces).toEqual({
    g_eng: {
      core: { actions: ['read'], allow_raw_sources: false },
    },
  })
})

test('#17585 review R2/R20 P1-1: capability-only narrowing on mode=all omits graph_scope and preserves mode=all across admin and member views', async () => {
  const allAgent = {
    agent_id: 'ag_all_oauth',
    kind: 'oauth',
    label: 'Org-Wide Bot',
    org_id: 'org_work',
    org_name: 'Work Org',
    status: 'active',
    capabilities: ['read', 'write'],
    graph_scope: { mode: 'all' },
    last_used_at: '2026-12-29T10:00:00Z',
  }

  // Case 1: Space-enforced org with catalog spaces -> capability-only narrowing on mode=all
  // omits graph_scope (preserving mode=all without expanding into unauthorized catalog spaces).
  const apiEnforced = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && !opts.method) return { agents: [allAgent] }
    if (opts.method === 'PATCH') return { agent: { ...allAgent, ...JSON.parse(opts.body) } }
    throw new Error(`Unexpected call: ${opts.method || 'GET'} ${path}`)
  })
  render(
    <ConnectedAgentsPanel
      api={apiEnforced}
      currentOrgId="org_work"
      teams={TEAMS}
      currentOrgGraphs={[{ graph_id: 'g_eng', name: 'Engineering' }]}
      currentOrgSpaces={[{ scope_id: 'core', name: 'Core' }]}
    />,
  )
  await screen.findByText('Org-Wide Bot')
  const row1 = screen.getByText('Org-Wide Bot').closest('li')
  fireEvent.click(within(row1).getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(within(row1).getByLabelText('All graphs — Write'))
  fireEvent.click(within(row1).getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => {
    expect(apiEnforced).toHaveBeenCalledWith(
      '/v1/me/agents/ag_all_oauth',
      expect.objectContaining({ method: 'PATCH' }),
    )
  })
  const patch1 = JSON.parse(apiEnforced.mock.calls.find(([p, o]) => o?.method === 'PATCH')[1].body)
  expect(patch1).toEqual({ capabilities: ['read'] })
  expect('graph_scope' in patch1).toBe(false)
  cleanup()

  // Case 2: Non-admin member without local space metadata narrowing capabilities on mode=all
  // omits graph_scope so PATCH updates capabilities without hitting 403 space check.
  const apiMember = vi.fn(async (path, opts = {}) => {
    if (path === '/v1/me/agents' && !opts.method) return { agents: [allAgent] }
    if (opts.method === 'PATCH') return { agent: { ...allAgent, ...JSON.parse(opts.body) } }
    throw new Error(`Unexpected call: ${opts.method || 'GET'} ${path}`)
  })
  render(
    <ConnectedAgentsPanel
      api={apiMember}
      currentOrgId="org_work"
      teams={TEAMS}
      currentOrgGraphs={[{ graph_id: 'g_eng', name: 'Engineering' }]}
      currentOrgSpaces={[]}
    />,
  )
  await screen.findByText('Org-Wide Bot')
  const row2 = screen.getByText('Org-Wide Bot').closest('li')
  fireEvent.click(within(row2).getByRole('button', { name: 'Edit permissions' }))
  fireEvent.click(within(row2).getByLabelText('All graphs — Write'))
  fireEvent.click(within(row2).getByRole('button', { name: 'Save permissions' }))
  await waitFor(() => {
    expect(apiMember).toHaveBeenCalledWith(
      '/v1/me/agents/ag_all_oauth',
      expect.objectContaining({ method: 'PATCH' }),
    )
  })
  const patch2 = JSON.parse(apiMember.mock.calls.find(([p, o]) => o?.method === 'PATCH')[1].body)
  expect(patch2).toEqual({ capabilities: ['read'] })
  expect('graph_scope' in patch2).toBe(false)
})
