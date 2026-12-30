import { useState } from 'react'
import { describe, test, expect, vi, afterEach } from 'vitest'
import { act, render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react'
import { BusinessModelMap } from './BusinessModelMap.jsx'
import { MapView } from './MapView.jsx'
import { WorkCascadeView } from './sense-making-ui/WorkCascadeView.jsx'
import { WorkTimelineView } from './sense-making-ui/WorkTimelineView.jsx'
import { clearWorkspaceApiCache } from './workspaceApi.js'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('MapView', () => {
  test('renders Day-1 empty CTAs when graph has no goals or decisions and routes ?org_id= on creation', async () => {
    const fetchMock = vi.fn(async (url, init = {}) => {
      const s = String(url)
      if (init.method === 'POST' && s.includes('/sense-making/goals')) {
        return jsonResponse({ goal_id: 'g-new', id: 'g-new', title: 'Ship SLO dashboard', status: 'live', goal_state: 'active' }, 200)
      }
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions?')) return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/goals/g-new')) {
        return jsonResponse({
          root: { id: 'g-new', title: 'Ship SLO dashboard', kind_label: 'Goal', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured' },
          measurement_status: 'unmeasured',
          indicators: [],
          targets: [],
          nodes: [],
          edges: [],
          related_neighbors: [],
          parent_contexts: [],
          related_decisions: [],
          topics: [],
          capabilities: { can_write: true },
        })
      }
      return jsonResponse({}, 404)
    })

    const onOpenDataSources = vi.fn()
    render(
      <MapView
        orgId="org-alpha"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }, { graph_id: 'eng', name: 'Engineering' }]}
        fetchImpl={fetchMock}
        onOpenDataSources={onOpenDataSources}
      />,
    )

    await waitFor(() => expect(screen.getByText('Your map is empty')).toBeTruthy())
    expect(screen.getByText('Tortoise builds this map automatically as your connected AI agents work — or kick it off here from your website or a goal.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Seed from website' })).toBeTruthy()
    expect(fetchMock.mock.calls.every(([u]) => String(u).includes('org_id=org-alpha'))).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: /Connect an agent/i }))
    expect(onOpenDataSources).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole('button', { name: /\+ Add a goal here/i }))
    fireEvent.change(screen.getByLabelText(/Goal title/i), { target: { value: 'Ship SLO dashboard' } })
    fireEvent.click(screen.getByRole('button', { name: /^Create Goal$/i }))
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(
          ([u, init]) => String(u).includes('/sense-making/goals') && init?.method === 'POST',
        ),
      ).toBe(true),
    )
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Ship SLO dashboard' })).toBeTruthy())
  })

  test('empty map Seed from website CTA switches to the Business Map view', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions?')) return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/spine?')) {
        return jsonResponse({ columns: [], strips: [], items: [], total_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-seed"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByText('Your map is empty')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'Seed from website' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Business Map' }).className).toContain('active'),
    )
    expect(screen.getByRole('heading', { name: 'Business Map' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Start from your website' })).toBeTruthy()
  })

  test('guards org switches against late stale responses, enforces read-only capabilities, and handles shared 403/404 cleanly', async () => {
    let resolveOrgA
    const pendingOrgA = new Promise((res) => { resolveOrgA = res })

    const fetchMock = vi.fn((url) => {
      const s = String(url)
      if (s.includes('org_id=org-a') && s.includes('/sense-making/goals?')) {
        return pendingOrgA
      }
      if (s.includes('org_id=org-b') && s.includes('/sense-making/goals?')) {
        return Promise.resolve(jsonResponse({
          goals: [{ id: 'g-b', title: 'Org B North Star', kind_label: 'Goal', ep_state: 'measured', belief: 0.9 }],
          capabilities: { can_write: false },
        }))
      }
      if (s.includes('org_id=org-b') && s.includes('/sense-making/decisions?')) {
        return Promise.resolve(jsonResponse({ decisions: [], capabilities: { can_write: false } }))
      }
      if (s.includes('org_id=org-b') && s.includes('/sense-making/goals/g-b')) {
        return Promise.resolve(jsonResponse({
          root: { id: 'g-b', title: 'Org B North Star', kind_label: 'Goal', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured' },
          measurement_status: 'unmeasured',
          indicators: [],
          targets: [],
          nodes: [],
          edges: [],
          related_neighbors: [],
          parent_contexts: [],
          related_decisions: [],
          topics: [],
          capabilities: { can_write: false },
        }))
      }
      if (s.includes('org_id=org-b') && s.includes('/sense-making/indicators/feeds')) {
        return Promise.resolve(jsonResponse({ connected: [], catalog: [] }))
      }
      return Promise.resolve(jsonResponse({ goals: [], decisions: [] }))
    })

    const { rerender } = render(
      <MapView orgId="org-a" graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]} fetchImpl={fetchMock} />,
    )

    rerender(
      <MapView orgId="org-b" graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]} fetchImpl={fetchMock} />,
    )

    await waitFor(() => expect(screen.getByRole('heading', { name: 'Org B North Star' })).toBeTruthy())

    // Now resolve the stale org-a response; Org B must remain intact and never flash Org A data
    resolveOrgA(jsonResponse({
      goals: [{ id: 'g-a', title: 'STALE ORG A GOAL', kind_label: 'Goal' }],
      capabilities: { can_write: true },
    }))
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByText('STALE ORG A GOAL')).toBeNull()
    expect(screen.getByText(/Read-only view/i)).toBeTruthy()
  })

  test('renders non-leaking message on 403/404 deep link and non-destructive banner on write 403', async () => {
    const fetchMock = vi.fn(async (url, init = {}) => {
      const s = String(url)
      if (init.method === 'PATCH' && s.includes('/sense-making/entities/g-1')) {
        return jsonResponse({ detail: 'Forbidden: key lacks graphs:write' }, 403)
      }
      if (s.includes('/sense-making/goals/missing-id')) {
        return jsonResponse({ detail: 'Not found or access denied' }, 404)
      }
      if (s.includes('/sense-making/goals/g-1')) {
        return jsonResponse({
          root: { id: 'g-1', title: 'Visible Goal', kind_label: 'Goal', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured' },
          measurement_status: 'unmeasured',
          indicators: [],
          targets: [],
          nodes: [],
          edges: [],
          related_neighbors: [],
          parent_contexts: [],
          related_decisions: [],
          topics: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({
          goals: [{ id: 'g-1', title: 'Visible Goal', kind_label: 'Goal' }],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      return jsonResponse({}, 404)
    })

    const { rerender } = render(
      <MapView
        orgId="org-1"
        graphs={[{ graph_id: 'custom-g', name: 'Custom Graph' }]}
        initialRoute={{ kind: 'goal', id: 'missing-id', graphId: 'custom-g' }}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByText(/not found or unavailable/i)).toBeTruthy())
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('graph_id=custom-g'))).toBe(true)

    rerender(
      <MapView
        orgId="org-1"
        graphs={[{ graph_id: 'custom-g', name: 'Custom Graph' }]}
        initialRoute={{ kind: 'goal', id: 'g-1', graphId: 'custom-g' }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Visible Goal' })).toBeTruthy())
    fireEvent.click(screen.getByRole('region', { name: 'Focal goal' }))
    fireEvent.click(screen.getByRole('button', { name: 'Rename' }))
    fireEvent.change(screen.getByLabelText(/Edit entity title/i), { target: { value: 'Attempted rename' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() => expect(screen.getAllByText(/graphs:write/i).length).toBeGreaterThan(0))
    // The rejected rename must not close the editor and discard the in-progress title.
    expect(screen.getByLabelText(/Edit entity title/i).value).toBe('Attempted rename')
    expect(screen.getByRole('button', { name: 'Save' })).toBeTruthy()
  })

  test('treats an absent capabilities signal as read-only, never assuming write access', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [{ id: 'g-1', title: 'Visible Goal', kind_label: 'Goal' }] })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [] })
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      if (s.includes('/sense-making/goals/g-1')) {
        return jsonResponse({
          root: { id: 'g-1', title: 'Visible Goal', kind_label: 'Goal', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured' },
          measurement_status: 'unmeasured',
          indicators: [],
          targets: [],
          nodes: [],
          edges: [],
          related_neighbors: [],
          parent_contexts: [],
          related_decisions: [],
          topics: [],
        })
      }
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-1"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('heading', { name: 'Visible Goal' })).toBeTruthy())
    // Unknown capability is not write access: the write controls stay hidden.
    expect(screen.getByText(/Read-only view/i)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Rename' })).toBeNull()
    expect(fetchMock.mock.calls.filter(([u]) => String(u).includes('/sense-making/goals/g-1'))).toHaveLength(1)
  })

  test('a failed initial load shows the error banner without the Day-1 empty panel', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ detail: 'Backend unavailable' }, 500)
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ detail: 'Backend unavailable' }, 500)
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-1"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy())
    expect(screen.queryByText(/\+ Add a goal here/i)).toBeNull()
    expect(screen.queryByText(/No goals yet/i)).toBeNull()
  })

  test('requests include_drafts so draft children render and can be published', async () => {
    let promoted = false
    const fetchMock = vi.fn(async (url, init = {}) => {
      const s = String(url)
      if (init.method === 'POST' && s.includes('/sense-making/entities/init-draft/promote')) {
        promoted = true
        return jsonResponse({ ok: true }, 200)
      }
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [{ id: 'g-1', title: 'Visible Goal', kind_label: 'Goal' }], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      if (s.includes('/sense-making/goals/g-1')) {
        const includeDrafts = s.includes('include_drafts=true')
        const nodes = []
        if (includeDrafts && !promoted) {
          nodes.push({
            id: 'init-draft',
            title: 'Shadow traffic replay',
            kind: 'core:Project',
            kind_label: 'Initiative',
            layer: 'Object',
            status: 'draft',
            is_draft: true,
            ep_state: 'baseline',
            belief_label: 'Starting estimate',
            depth: 1,
            has_more_children: false,
            child_count: 0,
          })
        }
        return jsonResponse({
          root: { id: 'g-1', title: 'Visible Goal', kind_label: 'Goal', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured' },
          measurement_status: 'unmeasured',
          indicators: [],
          targets: [],
          nodes,
          edges: [],
          related_neighbors: [],
          parent_contexts: [],
          related_decisions: [],
          topics: [],
          capabilities: { can_write: true },
        })
      }
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-1"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'goal', id: 'g-1', graphId: 'default' }}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('heading', { name: 'Visible Goal' })).toBeTruthy())
    const goalCalls = fetchMock.mock.calls
      .map(([u]) => String(u))
      .filter((u) => u.includes('/sense-making/goals'))
    const cascadeCalls = goalCalls.filter((u) => u.includes('/sense-making/goals/g-1'))
    expect(cascadeCalls.length).toBeGreaterThan(0)
    expect(cascadeCalls.every((u) => u.includes('include_drafts=true'))).toBe(true)

    await waitFor(() => expect(screen.getByText('Shadow traffic replay')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: /^Publish$/ }))
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(
          ([u, init]) => String(u).includes('/sense-making/entities/init-draft/promote') && init?.method === 'POST',
        ),
      ).toBe(true),
    )
    await waitFor(() => expect(screen.queryByRole('button', { name: /^Publish$/ })).toBeNull())
  })

  test('keeps the drift queue across card navigation and refreshes it after a write', async () => {
    const goals = [
      { id: 'g-1', title: 'First Goal', kind_label: 'Goal' },
      { id: 'g-2', title: 'Second Goal', kind_label: 'Goal' },
    ]
    const fetchMock = vi.fn(async (url, init = {}) => {
      const path = String(url)
      if (path.includes('/sense-making/drift?')) return jsonResponse({ items: [], total: 0 })
      if (path.includes('/sense-making/goals?')) return jsonResponse({ goals, edges: [], capabilities: { can_write: true } })
      if (path.includes('/sense-making/goals/g-1')) {
        return jsonResponse({ root: goals[0], nodes: [], edges: [], capabilities: { can_write: true } })
      }
      if (init.method === 'POST' && path.includes('/sense-making/entities/g-1/retract')) {
        return jsonResponse({ id: 'g-1' })
      }
      return jsonResponse({})
    })
    const driftCalls = () => fetchMock.mock.calls.filter(([url]) => String(url).includes('/sense-making/drift?'))
    render(
      <MapView orgId="org-drift" graphs={[{ graph_id: 'default', is_default: true }]} fetchImpl={fetchMock} />,
    )

    fireEvent.click(await screen.findByRole('article', { name: 'First Goal' }))
    expect(driftCalls()).toHaveLength(1)

    fireEvent.click(await screen.findByRole('button', { name: 'Retract' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm retract' }))
    await waitFor(() => expect(driftCalls()).toHaveLength(2))

    // Clear the lower-level 20s GET cache so only MapView's driftQueueFetchKeyRef
    // prevents a redundant drift fetch on selection/zoom navigation.
    clearWorkspaceApiCache({ orgId: 'org-drift' })
    fireEvent.click(await screen.findByRole('button', { name: 'Zoom into First Goal' }))
    await screen.findByRole('region', { name: 'Focal goal' })
    expect(driftCalls()).toHaveLength(2)
  })

  test('retries the drift queue after a failed fetch instead of caching an empty result', async () => {
    let driftAttempts = 0
    const goals = [
      { id: 'g-1', title: 'First Goal', kind_label: 'Goal' },
      { id: 'g-2', title: 'Second Goal', kind_label: 'Goal' },
    ]
    const fetchMock = vi.fn(async (url) => {
      const path = String(url)
      if (path.includes('/sense-making/drift?')) {
        driftAttempts += 1
        if (driftAttempts === 1) return jsonResponse({ detail: 'Unavailable' }, 503)
        return jsonResponse({ items: [{ entity_id: 'e-1', title: 'Stale item', status: 'pending' }], total: 1 })
      }
      if (path.includes('/sense-making/goals?')) return jsonResponse({ goals, edges: [], capabilities: { can_write: true } })
      if (path.includes('/sense-making/goals/g-1')) {
        return jsonResponse({ root: goals[0], nodes: [], edges: [], capabilities: { can_write: true } })
      }
      return jsonResponse({})
    })
    render(
      <MapView orgId="org-drift-retry" graphs={[{ graph_id: 'default', is_default: true }]} fetchImpl={fetchMock} />,
    )

    fireEvent.click(await screen.findByRole('article', { name: 'First Goal' }))
    await waitFor(() => expect(driftAttempts).toBe(1))

    clearWorkspaceApiCache({ orgId: 'org-drift-retry' })
    fireEvent.click(await screen.findByRole('button', { name: 'Zoom into First Goal' }))
    await screen.findByRole('region', { name: 'Focal goal' })
    await waitFor(() => expect(driftAttempts).toBe(2))
  })

  test('closes a deep-linked history drawer when opening Business Map', async () => {
    const navigated = []
    const goal = { id: 'g-1', title: 'Visible Goal', kind_label: 'Goal' }
    const fetchMock = vi.fn(async (url) => {
      const path = String(url)
      if (path.includes('/sense-making/goals?')) return jsonResponse({ goals: [goal] })
      if (path.includes('/sense-making/goals/g-1')) return jsonResponse({ root: goal, nodes: [], edges: [] })
      if (path.includes('/sense-making/entities/g-1/history')) return jsonResponse({ entity: { ...goal, title: 'Goal history' } })
      if (path.includes('/sense-making/spine?')) return jsonResponse({ columns: [], items: [], total_count: 0 })
      return jsonResponse({})
    })
    render(
      <MapView
        orgId="org-drawer"
        graphs={[{ graph_id: 'default', is_default: true }]}
        initialRoute={{ kind: 'goals', id: 'g-1', graphId: 'default', drawer: 'supersession' }}
        fetchImpl={fetchMock}
        onNavigateHash={(hash) => navigated.push(hash)}
      />,
    )

    await screen.findByRole('heading', { name: 'Goal history' })
    fireEvent.click(screen.getByRole('button', { name: 'Business Map' }))
    await screen.findByRole('heading', { name: 'Business Map' })
    expect(screen.queryByRole('complementary', { name: 'Sources and History' })).toBeNull()
    expect(navigated.at(-1)).toBe('#/map/spine?org=org-drawer')
  })

  test('a rejected retract never reports success and keeps the confirmation state', async () => {
    const fetchMock = vi.fn(async (url, init = {}) => {
      const s = String(url)
      if (init.method === 'POST' && s.includes('/sense-making/entities/g-1/retract')) {
        return jsonResponse({ detail: 'Forbidden: key lacks graphs:write' }, 403)
      }
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [{ id: 'g-1', title: 'Visible Goal', kind_label: 'Goal' }], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      if (s.includes('/sense-making/goals/g-1')) {
        return jsonResponse({
          root: { id: 'g-1', title: 'Visible Goal', kind_label: 'Goal', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured' },
          measurement_status: 'unmeasured',
          indicators: [],
          targets: [],
          nodes: [],
          edges: [],
          related_neighbors: [],
          parent_contexts: [],
          related_decisions: [],
          topics: [],
          capabilities: { can_write: true },
        })
      }
      return jsonResponse({}, 404)
    })

    // Flush the initial projection and inspector reset before selecting the goal.
    await act(async () => {
      render(
        <MapView
          orgId="org-1"
          graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
          initialRoute={{ kind: 'goal', id: 'g-1', graphId: 'default' }}
          fetchImpl={fetchMock}
        />,
      )
    })

    fireEvent.click(screen.getByRole('region', { name: 'Focal goal' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Retract' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm retract' }))

    await waitFor(() => expect(screen.getAllByText(/graphs:write/i).length).toBeGreaterThan(0))
    expect(screen.queryByText(/retracted and archived/i)).toBeNull()
    expect(screen.getByRole('button', { name: 'Confirm retract' })).toBeTruthy()
  })

  test('supports Pick on map inside ConnectComposer docked in the pinned side inspector', async () => {
    const fetchMock = vi.fn(async (url, init = {}) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [{ id: 'g-1', title: 'Visible Goal', kind_label: 'Goal' }], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      if (s.includes('/sense-making/goals/g-1')) {
        return jsonResponse({
          root: { id: 'g-1', title: 'Visible Goal', kind_label: 'Goal', status: 'live', ep_state: 'measured', belief: 0.78, belief_label: '78% confidence' },
          measurement_status: 'met',
          indicators: [],
          targets: [],
          nodes: [
            { id: 'init-1', title: 'Canary gates', kind: 'core:Project', kind_label: 'Initiative', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured', depth: 1 },
            { id: 'init-2', title: 'Shadow traffic', kind: 'core:Project', kind_label: 'Initiative', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured', depth: 1 },
          ],
          edges: [
            { id: 'e-1', from_id: 'init-1', to_id: 'g-1', predicate: 'addresses', mechanism: 'IMPL' },
            { id: 'e-2', from_id: 'init-2', to_id: 'g-1', predicate: 'addresses', mechanism: 'IMPL' },
          ],
          related_neighbors: [],
          parent_contexts: [],
          related_decisions: [],
          topics: [],
          capabilities: { can_write: true },
        })
      }
      if (init.method === 'POST' && s.includes('/relations/candidates')) {
        return jsonResponse({
          mode: 'node_pair',
          auto_selected: true,
          suggested_id: 'dependsOn',
          candidates: [
            { id: 'dependsOn', predicate: 'dependsOn', display_label: 'Depends on', preview: 'Canary gates depends on Shadow traffic', write_path: 'structural' },
          ],
          primary: [
            { id: 'dependsOn', predicate: 'dependsOn', display_label: 'Depends on', preview: 'Canary gates depends on Shadow traffic', write_path: 'structural' },
          ],
          more: [],
        })
      }
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-1"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'goal', id: 'g-1', graphId: 'default' }}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('article', { name: 'Canary gates' })).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'Connect from Canary gates' }))
    fireEvent.click(screen.getByRole('button', { name: 'Pick on map' }))
    expect(screen.getByText(/Click a highlighted card on the map/i)).toBeTruthy()
    expect(screen.getByRole('region', { name: 'Focal goal' }).className).toContain('sm-pick-off')

    // Pick eligible Shadow traffic node directly from the canvas
    fireEvent.click(screen.getByRole('article', { name: 'Shadow traffic' }))
    await waitFor(() => expect(screen.getByRole('radiogroup', { name: 'Allowed relationships' })).toBeTruthy())
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/relations/candidates'))).toBe(true)
  })

  test('renders a #/map/entity/<id> deep link as an item view, never the Goal Cascade focal-goal view', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [{ id: 'g-1', title: 'Visible Goal', kind_label: 'Goal' }], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      if (s.includes('/sense-making/entities/claim-9/history')) {
        return jsonResponse({
          entity: {
            id: 'claim-9',
            title: 'Automated rollback cuts MTTR',
            kind_label: 'Claim',
            status: 'live',
            ep_state: 'absent',
            belief_label: 'Unmeasured',
          },
          sources: [],
          revisions: [],
          readings: [],
          confidence_history: [],
        })
      }
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-1"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'entity', id: 'claim-9', graphId: 'default' }}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('heading', { name: 'Automated rollback cuts MTTR' })).toBeTruthy())
    expect(screen.getByRole('region', { name: 'Item view' })).toBeTruthy()
    expect(screen.queryByRole('region', { name: 'Focal goal' })).toBeNull()
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/sense-making/entities/claim-9/history'))).toBe(true)
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/sense-making/goals/claim-9'))).toBe(false)
  })

  test('auto-opens first decision when a graph has zero goals and >= 1 decisions without double-fetching', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({
          decisions: [
            { decision_id: 'dec-only-1', id: 'dec-only-1', title: 'Adopt Cloud Run for workers', status: 'live' },
          ],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions/dec-only-1')) {
        return jsonResponse({
          decision: { id: 'dec-only-1', decision_id: 'dec-only-1', title: 'Adopt Cloud Run for workers', status: 'live', selected: [] },
          options: [
            { id: 'opt-1', option_id: 'opt-1', title: 'Cloud Run', rank: 1, confidence: 0.72, ep_state: 'measured', belief_label: '72% confidence' },
          ],
          nodes: [],
          edges: [],
          affected_goals: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-dec"
        graphs={[{ graph_id: 'default', name: 'Main', kind: 'default' }]}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('heading', { name: 'Adopt Cloud Run for workers' })).toBeTruthy())
    expect(screen.getByRole('heading', { name: 'Cloud Run' })).toBeTruthy()
    expect(screen.queryByText(/Your map is empty/i)).toBeNull()
    expect(screen.queryByLabelText('Goal selector')).toBeNull()
    expect(screen.queryByLabelText('Decision selector')).toBeNull()
    expect(screen.getByLabelText('Search map')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Decisions (1)' }).className).toContain('active')

    const decDetailCalls = fetchMock.mock.calls.filter(([u]) => String(u).includes('/sense-making/decisions/dec-only-1'))
    expect(decDetailCalls).toHaveLength(1)
  })

  test('shows labeled Graph switcher, empty-graph switch shortcuts, loading state, and avoids initialRoute echo loops', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('graph_id=eng')) {
        if (s.includes('/sense-making/goals?')) {
          return jsonResponse({ goals: [{ id: 'g-eng', title: 'Cut p99 latency', kind_label: 'Goal' }], capabilities: { can_write: true } })
        }
        if (s.includes('/sense-making/decisions?')) {
          return jsonResponse({ decisions: [], capabilities: { can_write: true } })
        }
        if (s.includes('/sense-making/goals/g-eng')) {
          return jsonResponse({
            root: { id: 'g-eng', title: 'Cut p99 latency', kind_label: 'Goal', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured' },
            measurement_status: 'no_target',
            indicators: [],
            targets: [],
            nodes: [],
            edges: [],
            related_neighbors: [],
            parent_contexts: [],
            related_decisions: [],
            topics: [],
            capabilities: { can_write: true },
          })
        }
      }
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      return jsonResponse({}, 404)
    })

    function Harness() {
      const [route, setRoute] = useState({ kind: 'index', id: null, graphId: null })
      return (
        <MapView
          orgId="org-multi"
          graphs={[
            { graph_id: 'eng', name: 'Engineering', kind: 'custom' },
            { graph_id: 'default', name: 'Default', kind: 'default' },
          ]}
          initialRoute={route}
          fetchImpl={fetchMock}
          onNavigateHash={(nextHash) => {
            const qIdx = nextHash.indexOf('?graph=')
            const g = qIdx >= 0 ? decodeURIComponent(nextHash.slice(qIdx + 7)) : null
            setRoute({ kind: 'index', id: null, graphId: g })
          }}
        />
      )
    }

    render(<Harness />)

    expect(screen.getByLabelText('Active graph')).toBeTruthy()
    // The empty-state card offers a one-click switch to the other graph.
    await waitFor(() => expect(screen.getByRole('button', { name: /Engineering/ })).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: /Engineering/ }))
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Cut p99 latency' })).toBeTruthy())

    const goalDetailCalls = fetchMock.mock.calls.filter(([u]) => String(u).includes('/sense-making/goals/g-eng'))
    expect(goalDetailCalls).toHaveLength(1)
  })

  test('renders honest loading status while fetching, Retry graphs button on graphsStatus=error, and reconciles registry default graph IDs', async () => {
    let releaseGoals
    const pendingGoals = new Promise((res) => { releaseGoals = res })
    const onRetryGraphs = vi.fn()
    const fetchMock = vi.fn((url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        // Fresh Response per call: a Response body can be consumed only once.
        return pendingGoals.then(() => jsonResponse({ goals: [], capabilities: { can_write: false } }))
      }
      if (s.includes('/sense-making/decisions?')) return Promise.resolve(jsonResponse({ decisions: [] }))
      if (s.includes('/sense-making/indicators/feeds?')) return Promise.resolve(jsonResponse({ connected: [], catalog: [] }))
      return Promise.resolve(jsonResponse({}))
    })

    const { rerender } = render(
      <MapView
        orgId="org-load"
        graphs={[]}
        graphsStatus="loading"
        fetchImpl={fetchMock}
      />,
    )

    expect(screen.getByRole('status')).toBeTruthy()
    // No workspace read is issued while the default graph id is still loading.
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/sense-making/goals?'))).toBe(false)

    rerender(
      <MapView
        orgId="org-load"
        graphs={[]}
        graphsStatus="ok"
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() =>
      expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/sense-making/goals?'))).toBe(true),
    )
    expect(screen.getByRole('status')).toBeTruthy()

    releaseGoals()
    await waitFor(() => expect(screen.queryByRole('status')).toBeNull())
    // Empty graph keeps the Map view switcher + Search visible (no dead-end),
    // while the redundant empty filter bar is hidden.
    expect(screen.getByRole('group', { name: 'Map view' })).toBeTruthy()
    expect(screen.getByLabelText('Search map')).toBeTruthy()
    expect(screen.queryByRole('region', { name: 'Focus filters' })).toBeNull()

    rerender(
      <MapView
        orgId="org-load"
        graphs={[]}
        graphsStatus="error"
        onRetryGraphs={onRetryGraphs}
        fetchImpl={fetchMock}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: /retry/i }))
    expect(onRetryGraphs).toHaveBeenCalledTimes(1)

    rerender(
      <MapView
        orgId="org-load"
        graphs={[{ graph_id: 'g_reg_default', name: 'Primary Graph', kind: 'default' }]}
        graphsStatus="ok"
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByLabelText('Active graph').value).toBe('g_reg_default'))
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([u]) =>
          String(u).includes('/sense-making/goals?') && String(u).includes('graph_id=g_reg_default'),
        ),
      ).toBe(true),
    )
  })

  test('reconciles a ?graph=<stable_id> deep link to the promoted default row (#17260)', async () => {
    const fetchMock = vi.fn((url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return Promise.resolve(jsonResponse({ goals: [], capabilities: { can_write: true } }))
      }
      if (s.includes('/sense-making/decisions?')) {
        return Promise.resolve(jsonResponse({ decisions: [], capabilities: { can_write: true } }))
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return Promise.resolve(jsonResponse({ connected: [], catalog: [] }))
      }
      return Promise.resolve(jsonResponse({}, 404))
    })

    const { rerender } = render(
      <MapView
        orgId="org-stable"
        graphs={[
          { graph_id: 'default', stable_id: 'g_live_v4', name: 'live-v4', kind: 'default' },
          { graph_id: 'g_eng', stable_id: 'g_eng', name: 'Engineering', kind: 'custom' },
        ]}
        graphsStatus="ok"
        initialRoute={{ kind: 'decisions', id: 'd-1', graphId: 'g_live_v4' }}
        fetchImpl={fetchMock}
      />,
    )

    // The Supabase default row keeps `graph_id="default"` and carries its real
    // id in `stable_id`, so the deep link must resolve to THAT row: the selector
    // shows its name and selects it instead of a raw-id unknown-graph option.
    await waitFor(() => {
      expect(screen.getByLabelText('Active graph').value).toBe('default')
      expect(screen.getByRole('option', { name: /live-v4/ })).toBeTruthy()
    })
    expect(screen.queryByRole('option', { name: /g_live_v4/ })).toBeNull()
    await waitFor(() =>
      expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/sense-making/decisions?'))).toBe(true),
    )
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('graph_id=g_live_v4'))).toBe(false)

    // Fail closed: an id matching no row is left untouched for the server to refuse.
    rerender(
      <MapView
        orgId="org-stable"
        graphs={[{ graph_id: 'default', stable_id: 'g_live_v4', name: 'live-v4', kind: 'default' }]}
        graphsStatus="ok"
        initialRoute={{ kind: 'decisions', id: 'd-1', graphId: 'g_unknown_row' }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByLabelText('Active graph').value).toBe('g_unknown_row'))
  })

  test('reconciles a registry-mode default graph id before the first workspace read (no double-fetch)', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [{ id: 'g-1', title: 'Visible Goal', kind_label: 'Goal' }], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      if (s.includes('/sense-making/goals/g-1')) {
        return jsonResponse({
          root: { id: 'g-1', title: 'Visible Goal', kind_label: 'Goal', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured' },
          measurement_status: 'unmeasured',
          indicators: [],
          targets: [],
          nodes: [],
          edges: [],
          related_neighbors: [],
          parent_contexts: [],
          related_decisions: [],
          topics: [],
          capabilities: { can_write: true },
        })
      }
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-reg"
        graphs={[{ graph_id: 'g_reg_default', name: 'Primary Graph', kind: 'default' }]}
        graphsStatus="ok"
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('heading', { name: 'Visible Goal' })).toBeTruthy())
    expect(screen.getByLabelText('Active graph').value).toBe('g_reg_default')
    const goalListCalls = fetchMock.mock.calls.filter(([u]) => String(u).includes('/sense-making/goals?'))
    expect(goalListCalls).toHaveLength(1)
    expect(String(goalListCalls[0][0])).toContain('graph_id=g_reg_default')
  })

  test('lands on All-Goals overview for multi-goal graphs and supports Zoom in, All goals back button, and mode toggle', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({
          goals: [
            { id: 'g-1', title: 'Reliability 2027', kind_label: 'Goal', status: 'live', ep_state: 'measured', belief: 0.8 },
            { id: 'g-2', title: '5-minute onboarding goal', kind_label: 'Goal', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured' },
          ],
          edges: [
            { id: 'e-g12', from_id: 'g-1', to_id: 'g-2', predicate: 'hasPart', display_label: 'Contains', epistemic: false },
          ],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({
          decisions: [
            { decision_id: 'd-0', id: 'd-0', title: 'Short Recorded Decision Without Options Compared', option_count: 0, status: 'live' },
          ],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      if (s.includes('/sense-making/goals/g-1')) {
        return jsonResponse({
          root: { id: 'g-1', title: 'Reliability 2027', kind_label: 'Goal', status: 'live', ep_state: 'measured', belief: 0.8 },
          measurement_status: 'unmeasured',
          indicators: [],
          targets: [],
          nodes: [],
          edges: [],
          related_neighbors: [],
          parent_contexts: [],
          related_decisions: [],
          topics: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions/d-0')) {
        return jsonResponse({
          decision: {
            id: 'd-0',
            decision_id: 'd-0',
            title: 'Short Recorded Decision Without Options Compared',
            description: 'Details explain why the guard was kept minimal.',
            status: 'live',
            selected: [],
          },
          options: [],
          nodes: [
            { id: 'cl-direct', title: 'Downstream tests need explicit null check', ep_state: 'measured', belief: 0.75, belief_label: '75% confidence' },
          ],
          edges: [
            { id: 'ed-direct', from_id: 'cl-direct', to_id: 'd-0', mechanism: 'NAND', display_label: 'Refutes', mitigations: [] },
          ],
          affected_goals: [],
          capabilities: { can_write: true },
        })
      }
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-overview"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    // Multi-goal graphs land directly on Goal Mind Map overview without fetching a single cascade
    await waitFor(() => expect(screen.getByRole('button', { name: 'Goal Mind Map (2)' })).toBeTruthy())
    expect(screen.getByRole('article', { name: 'Reliability 2027' })).toBeTruthy()
    expect(screen.getByRole('article', { name: '5-minute onboarding goal' })).toBeTruthy()
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/sense-making/goals/g-1'))).toBe(false)

    // Drill into g-1 cascade via Zoom ↗, then return via ← All goals (2)
    fireEvent.click(screen.getByRole('button', { name: 'Zoom into Reliability 2027' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '← All goals (2)' })).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: '← All goals (2)' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Goal Mind Map (2)' })).toBeTruthy())

    // Switch via Decisions (0) when only a 0-option logged note exists -> honest empty state, then opt-in reveals the logged note
    fireEvent.click(screen.getByRole('button', { name: 'Decisions (0)' }))
    await waitFor(() => expect(screen.getByText(/No decisions with compared options yet/i)).toBeTruthy())
    expect(screen.getByText(/This graph has 1 logged note/i)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /View 1 logged note/i }))
    await waitFor(() => expect(screen.getByRole('region', { name: 'Decision overview node' })).toBeTruthy())
    expect(screen.getByText('Details explain why the guard was kept minimal.')).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Downstream tests need explicit null check' })).toBeTruthy()
    expect(screen.getByText(/No compared options linked yet — showing 1 claim/i)).toBeTruthy()
  })

  test('truncates long Goal and Decision labels inside search popover options while preserving full tooltip text', async () => {
    const longGoalTitle = 'Achieve sub-150ms p99 API latency across every regional PoP before Q4 general availability'
    const longDecTitle = 'Choose multi-region failover strategy across edge PoPs and regional orchestrators to prevent collisions'
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({
          goals: [
            { id: 'g-long', title: longGoalTitle, kind_label: 'Goal' },
            { id: 'g-2', title: 'Second Goal', kind_label: 'Goal' },
          ],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({
          decisions: [{ decision_id: 'd-long', id: 'd-long', title: longDecTitle, option_count: 2, structured: true }],
          structured_count: 1,
          logged_notes_count: 0,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-trunc"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('button', { name: 'Goal Mind Map (2)' })).toBeTruthy())
    const searchInput = screen.getByLabelText('Search map')
    fireEvent.focus(searchInput)
    await waitFor(() => expect(screen.getByRole('listbox', { name: 'Search map results' })).toBeTruthy())

    const goalOption = screen.getByRole('option', { name: /Achieve sub-150ms p99 API latency/i })
    const decOption = screen.getByRole('option', { name: /Choose multi-region failover strategy/i })
    const goalText = goalOption.querySelector('.sm-search-opt-title').textContent
    const decText = decOption.querySelector('.sm-search-opt-title').textContent
    expect(goalText.endsWith('…')).toBe(true)
    expect(goalText.length).toBeLessThanOrEqual(48)
    expect(goalOption.getAttribute('title')).toBe(longGoalTitle)
    expect(decText.endsWith('…')).toBe(true)
    expect(decText.length).toBeLessThanOrEqual(48)
    expect(decOption.getAttribute('title')).toBe(longDecTitle)
  })

  test('supports Cmd+K grouped search across Business Model, People & Teams, Goals, Decisions, and Data Model with keyboard navigation', async () => {
    const navigated = []
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({
          goals: [{ id: 'g-rel', title: 'Reliability 2027', kind_label: 'Goal' }],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/goals/g-rel')) {
        return jsonResponse({
          root: { id: 'g-rel', title: 'Reliability 2027', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
          measurement_status: 'no_target',
          indicators: [],
          targets: [],
          nodes: [],
          edges: [],
          related_neighbors: [],
          parent_contexts: [],
          related_decisions: [],
          topics: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/model/blueprint')) {
        return jsonResponse({
          total_entities: 4,
          total_objects: 3,
          total_subjects: 1,
          active_kind_count: 2,
          empty_kind_count: 0,
          recommended_view: 'instances',
          kinds: [
            { canonical_kind: 'dev:service', kind_label: 'Services', family: 'offering', count: 3, layer: 'Object', is_empty: false },
            { canonical_kind: 'core:Team', kind_label: 'Teams', family: 'actor', count: 1, layer: 'Subject', is_empty: false },
          ],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/search?')) {
        return jsonResponse({
          items: [
            { id: 'svc-1', layer: 'object', kind: 'dev:service', kind_label: 'Service', search_group: 'Objects', canonical_kind: 'dev:service', family: 'offering', title: 'Checkout Service' },
            { id: 'team-1', layer: 'subject', kind: 'core:Team', kind_label: 'Team', search_group: 'Subjects', canonical_kind: 'core:Team', family: 'actor', title: 'Checkout Squad' },
          ],
          count: 2,
        })
      }
      if (s.includes('/sense-making/entities/svc-1/neighborhood')) {
        return jsonResponse({
          entity: { id: 'svc-1', layer: 'Object', kind: 'dev:service', canonical_kind: 'dev:service', kind_label: 'Service', family: 'offering', title: 'Checkout Service', status: 'live', ep_state: 'absent' },
          owners: [{ id: 'team-1', title: 'Checkout Squad', kind_label: 'Team', display_label: 'Owned by' }],
          nodes: [],
          edges: [],
          expand_buckets: [],
          linked_goals: [],
          linked_decisions: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-search"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
        onNavigateHash={(h) => navigated.push(h)}
      />,
    )

    await waitFor(() => expect(screen.getByRole('heading', { name: 'Reliability 2027' })).toBeTruthy())
    fireEvent.keyDown(window, { key: 'k', metaKey: true })
    const searchInput = screen.getByLabelText('Search map')
    fireEvent.change(searchInput, { target: { value: 'Checkout' } })

    await waitFor(() => expect(screen.getByRole('group', { name: 'Business Model' })).toBeTruthy())
    expect(screen.getByRole('group', { name: 'People & Teams' })).toBeTruthy()
    expect(screen.queryByRole('group', { name: 'Objects' })).toBeNull()
    expect(screen.queryByRole('group', { name: 'Subjects' })).toBeNull()

    // Select Checkout Service via Enter -> opens entity neighborhood
    fireEvent.keyDown(searchInput, { key: 'Enter' })
    await waitFor(() => expect(screen.getByRole('region', { name: 'Focused entity' })).toBeTruthy())
    expect(navigated.at(-1)).toBe('#/map/entity/svc-1')
  })

  test('renders unpopulated Data Model reference map, Kind Instances pagination, Entity Neighborhood, owner chips, expand chips, and Goal/Decision bridges', async () => {
    const navigated = []
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [{ id: 'g-1', title: 'Zero-defect Checkout', kind_label: 'Goal' }], edges: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [{ decision_id: 'd-1', id: 'd-1', title: 'Adopt Canary', option_count: 1 }], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/goals/g-1')) {
        return jsonResponse({
          root: { id: 'g-1', title: 'Zero-defect Checkout', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
          measurement_status: 'no_target',
          indicators: [],
          targets: [],
          nodes: [],
          edges: [],
          related_neighbors: [],
          parent_contexts: [],
          related_decisions: [],
          topics: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions/d-1')) {
        return jsonResponse({
          decision: { decision_id: 'd-1', id: 'd-1', title: 'Adopt Canary', status: 'live' },
          options: [{ option_id: 'opt-1', id: 'opt-1', title: 'Gradual rollout', status: 'live' }],
          nodes: [],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/model/blueprint')) {
        const withEmpty = s.includes('include_empty=true')
        return jsonResponse({
          total_entities: 30,
          total_objects: 26,
          total_subjects: 4,
          active_kind_count: 2,
          empty_kind_count: 1,
          recommended_view: 'blueprint',
          kinds: [
            { canonical_kind: 'dev:service', kind_label: 'Services', family: 'offering', count: 18, layer: 'Object', is_empty: false },
            { canonical_kind: 'core:Team', kind_label: 'Teams', family: 'actor', count: 12, layer: 'Subject', is_empty: false },
            ...(withEmpty ? [{ canonical_kind: 'dev:incident', kind_label: 'Incidents', family: 'problem', count: 0, layer: 'Object', is_empty: true }] : []),
          ],
          edges: [
            { id: 'bp-e1', from_kind: 'dev:service', to_kind: 'core:Team', predicate: 'ownedBy', display_label: 'Owned by', visual_role: 'stewardship', direction: '->', edge_count: 12 },
          ],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/model/kinds/dev%3Aservice')) {
        const offset2 = s.includes('offset=1')
        if (offset2) {
          return jsonResponse({
            kind: { canonical_kind: 'dev:service', kind_label: 'Services', family: 'offering' },
            total_count: 2,
            limit: 40,
            offset: 1,
            has_more: false,
            instances: [
              { id: 'svc-2', layer: 'Object', kind: 'dev:service', canonical_kind: 'dev:service', kind_label: 'Service', family: 'offering', title: 'Ledger API', status: 'live', ep_state: 'absent', owners: [] },
            ],
            edges: [],
            capabilities: { can_write: true },
          })
        }
        return jsonResponse({
          kind: { canonical_kind: 'dev:service', kind_label: 'Services', family: 'offering' },
          total_count: 2,
          limit: 40,
          offset: 0,
          has_more: true,
          instances: [
            { id: 'svc-1', layer: 'Object', kind: 'dev:service', canonical_kind: 'dev:service', kind_label: 'Service', family: 'offering', title: 'Checkout API', status: 'live', ep_state: 'absent', owners: [{ id: 'team-1', title: 'Platform Team', display_label: 'Owned by' }] },
          ],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/entities/svc-1/neighborhood')) {
        const filteredDeploy = s.includes('neighbor_kinds=dev%3Adeployment')
        return jsonResponse({
          entity: { id: 'svc-1', layer: 'Object', kind: 'dev:service', canonical_kind: 'dev:service', kind_label: 'Service', family: 'offering', title: 'Checkout API', status: 'live', ep_state: 'absent' },
          owners: [{ id: 'team-1', title: 'Platform Team', kind_label: 'Team', display_label: 'Owned by' }],
          nodes: [
            { id: 'db-1', layer: 'Object', kind: 'dev:dataStore', canonical_kind: 'dev:dataStore', kind_label: 'Data Store', family: 'offering', title: 'Orders DB', status: 'live', ep_state: 'absent' },
            ...(filteredDeploy ? [{ id: 'dep-1', layer: 'Object', kind: 'dev:deployment', canonical_kind: 'dev:deployment', kind_label: 'Deployment', family: 'execution', title: 'Prod EU-West', status: 'live', ep_state: 'absent' }] : []),
          ],
          edges: [
            { id: 'e-dep', from_id: 'svc-1', to_id: 'db-1', predicate: 'dependsOn', display_label: 'Depends on', visual_role: 'flow', direction: '<-' },
          ],
          expand_buckets: filteredDeploy
            ? []
            : [{ canonical_kind: 'dev:deployment', kind_label: 'Deployment', family: 'execution', visual_role: 'flow', total: 2, shown: 0, remaining: 2 }],
          linked_goals: [{ id: 'g-1', title: 'Zero-defect Checkout', kind_label: 'Goal' }],
          linked_decisions: [{ decision_id: 'd-1', id: 'd-1', title: 'Adopt Canary' }],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/entities/team-1/neighborhood')) {
        return jsonResponse({
          entity: { id: 'team-1', layer: 'Subject', kind: 'core:Team', canonical_kind: 'core:Team', kind_label: 'Team', family: 'actor', title: 'Platform Team', status: 'live', ep_state: 'absent' },
          owners: [],
          nodes: [{ id: 'svc-1', layer: 'Object', canonical_kind: 'dev:service', kind_label: 'Service', family: 'offering', title: 'Checkout API', status: 'live', ep_state: 'absent' }],
          edges: [{ id: 'e-own', from_id: 'svc-1', to_id: 'team-1', predicate: 'ownedBy', display_label: 'Owned by', visual_role: 'stewardship', direction: '->' }],
          expand_buckets: [],
          linked_goals: [],
          linked_decisions: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    const { rerender } = render(
      <MapView
        orgId="org-model"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'model', id: null, graphId: null }}
        fetchImpl={fetchMock}
        onNavigateHash={(h) => navigated.push(h)}
      />,
    )

    // Unpopulated Data Model reference map (legacy #/map/model normalizes cleanly; includes core + pack types with zero raw instance counts on cards)
    await waitFor(() => expect(screen.getByLabelText('Data Model reference map')).toBeTruthy())
    expect(screen.getByRole('article', { name: 'Services' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Teams' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Incidents' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: /Open instances/i })).toBeNull()

    // Direct deep-link to kind instances (#/map/data-model/dev:service) + Load more pagination
    rerender(
      <MapView
        orgId="org-model"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'data-model', id: 'dev:service', graphId: null }}
        fetchImpl={fetchMock}
        onNavigateHash={(h) => navigated.push(h)}
      />,
    )
    await waitFor(() => expect(screen.getByRole('article', { name: 'Checkout API' })).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: /Load more/i }))
    await waitFor(() => expect(screen.getByRole('article', { name: 'Ledger API' })).toBeTruthy())

    // Focus Checkout API -> Entity Neighborhood
    fireEvent.click(screen.getByRole('button', { name: 'Focus Checkout API' }))
    await waitFor(() => expect(screen.getByRole('region', { name: 'Focused entity' })).toBeTruthy())
    expect(screen.getByRole('article', { name: 'Orders DB' })).toBeTruthy()

    // Expand bucket adds Deployment neighbor
    fireEvent.click(screen.getByRole('button', { name: /\+ 2 Deployment/i }))
    await waitFor(() => expect(screen.getByRole('article', { name: 'Prod EU-West' })).toBeTruthy())

    // Click Goal bridge in Inspector -> switches cleanly to Goal Cascade Map
    fireEvent.click(screen.getByRole('button', { name: /Zero-defect Checkout →/i }))
    await waitFor(() => expect(screen.getByRole('region', { name: 'Focal goal' })).toBeTruthy())
    expect(navigated.at(-1)).toBe('#/map/goals/g-1')
  })

  test('opens the Decisions empty state on initial load when the graph has only logged notes', async () => {
    const fetchMock = vi.fn(async (url) => {
      if (String(url).includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 2 })
      }
      return jsonResponse({})
    })
    render(
      <MapView orgId="org-notes-only" graphs={[{ graph_id: 'default', is_default: true }]} fetchImpl={fetchMock} />,
    )

    await screen.findByRole('heading', { name: 'No decisions with compared options yet' })
    expect(screen.getByRole('button', { name: 'View 2 logged notes' }).textContent).toBe('View 2 logged notes')
  })

  test('splits structured decisions from 0-option logged notes and preserves Phase-1 URL query params on Copy link', async () => {
    const navigated = []
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [], edges: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        const includeNotes = s.includes('include_logged_notes=true')
        return jsonResponse({
          decisions: includeNotes
            ? [
                {
                  decision_id: 'note-1',
                  id: 'note-1',
                  title: 'The lane job prefix name repair',
                  option_count: 0,
                  structured: false,
                  decision_class: 'logged_note',
                },
              ]
            : [],
          structured_count: 0,
          logged_notes_count: 1,
          include_logged_notes: includeNotes,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions/note-1')) {
        return jsonResponse({
          decision: { id: 'note-1', decision_id: 'note-1', title: 'The lane job prefix name repair', status: 'live' },
          options: [],
          nodes: [],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/indicators/feeds?')) {
        return jsonResponse({ connected: [], catalog: [] })
      }
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-split"
        graphs={[{ graph_id: 'g-live', name: 'Live Graph' }]}
        initialRoute={{
          kind: 'decisions',
          id: null,
          graphId: 'g-live',
          product: 'Core',
          segment: 'Enterprise',
          owner: 'team-1',
          lifecycle: 'active',
          drawer: 'clarify',
        }}
        fetchImpl={fetchMock}
        onNavigateHash={(h) => navigated.push(h)}
      />,
    )

    const goalsRequest = fetchMock.mock.calls.find(([url]) => String(url).includes('/sense-making/goals?'))
    const goalsParams = new URL(goalsRequest[0], 'http://localhost').searchParams
    expect(goalsParams.get('lifecycle')).toBe('active')
    expect(goalsParams.get('include_drafts')).toBe('false')

    // Badge shows 0 structured decisions, NEVER auto-selecting the 0-option logged note
    await waitFor(() => expect(screen.getByText(/No decisions with compared options yet/i)).toBeTruthy())
    expect(screen.getByRole('button', { name: 'Decisions (0)' })).toBeTruthy()
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/sense-making/decisions/note-1'))).toBe(false)

    // Copy link preserves canonical #/map/decisions + ?graph=&product=&segment=&owner=&lifecycle=&drawer=
    fireEvent.click(screen.getByRole('button', { name: 'Copy link' }))
    expect(navigated.at(-1)).toBe(
      '#/map/decisions?graph=g-live&product=Core&segment=Enterprise&owner=team-1&lifecycle=active&drawer=clarify',
    )

    // Toggle "Include logged notes (1)" loads the logged note on demand
    fireEvent.click(screen.getByRole('button', { name: 'Include logged notes (1)' }))
    await waitFor(() => expect(screen.getByRole('region', { name: 'Decision overview node' })).toBeTruthy())
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('include_logged_notes=true'))).toBe(true)
  })

  test('renders dedicated Work Cascade tree-table with pivot toggle, lazy expansion, quick filter, unlinked tray, and deep-linked inspector', async () => {
    const navigated = []
    let page2Attempts = 0
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [{ id: 'g-1', title: 'Zero-downtime releases', kind_label: 'Goal' }], edges: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/focus-options')) {
        return jsonResponse({
          products: [{ id: 'prod-core', label: 'Checkout Core', source: 'entity' }],
          segments: [{ id: 'seg-ent', label: 'Enterprise', source: 'entity' }],
          owners: [{ id: 'team-plat', label: 'Platform Team' }],
          lifecycles: [
            { value: 'active', label: 'Active only' },
            { value: 'include_drafts', label: 'Include drafts' },
            { value: 'include_completed', label: 'Include completed' },
            { value: 'all', label: 'All items' },
          ],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/work?') && s.includes('parent_id=g-1') && s.includes('offset=1')) {
        page2Attempts += 1
        if (page2Attempts === 1) {
          return jsonResponse({ detail: 'Could not load the next page' }, 500)
        }
        return jsonResponse({
          mode: 'children',
          group_by: 'goal',
          parent_id: 'g-1',
          parent: { id: 'g-1', title: 'Zero-downtime releases', kind_label: 'Goal', status: 'live', work_progress: { done: 4, active: 8, draft: 0, total: 12 }, child_count: 2, has_children: true },
          items: [
            {
              id: 'epic-rollbacks',
              title: 'Instant rollback checks',
              kind_label: 'Initiative',
              status: 'live',
              owners: [{ id: 'team-plat', title: 'Platform Team' }],
              work_progress: { done: 1, active: 1, draft: 0, total: 2 },
              child_count: 0,
              has_children: false,
            },
          ],
          total_count: 2,
          has_more: false,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/work?') && s.includes('parent_id=g-1')) {
        return jsonResponse({
          mode: 'children',
          group_by: 'goal',
          parent_id: 'g-1',
          parent: { id: 'g-1', title: 'Zero-downtime releases', kind_label: 'Goal', status: 'live', work_progress: { done: 4, active: 8, draft: 0, total: 12 }, child_count: 1, has_children: true },
          items: [
            {
              id: 'epic-canary',
              title: 'Automated canary gates',
              kind_label: 'Initiative',
              status: 'live',
              owners: [{ id: 'team-plat', title: 'Platform Team' }],
              work_progress: { done: 4, active: 8, draft: 0, total: 12 },
              child_count: 0,
              has_children: false,
            },
          ],
          total_count: 2,
          has_more: true,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/work?') && s.includes('parent_id=wi-orphan')) {
        return jsonResponse({
          mode: 'children',
          group_by: 'goal',
          parent_id: 'wi-orphan',
          parent: {
            id: 'wi-orphan',
            title: 'Backfill webhook audit logs',
            kind_label: 'Work item',
            status: 'live',
            owners: [{ id: 'team-plat', title: 'Platform Team' }],
            work_progress: { done: 0, active: 0, draft: 0, total: 0 },
            child_count: 0,
            has_children: false,
          },
          items: [],
          total_count: 0,
          has_more: false,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/work?')) {
        const byFeature = s.includes('group_by=feature')
        return jsonResponse({
          mode: 'roots',
          group_by: byFeature ? 'feature' : 'goal',
          filters: { product: null, segment: null, owner: null, lifecycle: 'active' },
          groups: byFeature
            ? [
                {
                  id: 'feat-rollout',
                  title: 'Progressive Rollouts',
                  kind_label: 'Feature',
                  status: 'live',
                  owners: [{ id: 'team-plat', title: 'Platform Team' }],
                  work_progress: { done: 2, active: 3, draft: 0, total: 5 },
                  child_count: 1,
                  has_children: true,
                },
              ]
            : [
                {
                  id: 'g-1',
                  title: 'Zero-downtime releases',
                  kind_label: 'Goal',
                  status: 'live',
                  goal_state: 'active',
                  owners: [{ id: 'team-plat', title: 'Platform Team' }],
                  work_progress: { done: 4, active: 8, draft: 0, total: 12 },
                  child_count: 1,
                  has_children: true,
                },
              ],
          total_groups: 1,
          has_more: false,
          unlinked: {
            label: byFeature ? 'Not linked to any Feature' : 'Not linked to any Goal',
            collapsed_by_default: true,
            items: [
              {
                id: 'wi-orphan',
                title: 'Backfill webhook audit logs',
                kind_label: 'Work item',
                status: 'live',
                owners: [],
                work_progress: { done: 0, active: 0, draft: 0, total: 0 },
                child_count: 0,
                has_children: false,
              },
            ],
            total_count: 1,
            has_more: false,
          },
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-work"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'work', id: null, graphId: null }}
        fetchImpl={fetchMock}
        onNavigateHash={(h) => navigated.push(h)}
      />,
    )

    // Tree-table renders Goal group with separate progress badge (4/12 done) and collapsed unlinked tray
    await waitFor(() => expect(screen.getByText('Zero-downtime releases')).toBeTruthy())
    expect(screen.getByText('4/12 done')).toBeTruthy()
    const unlinkedBtn = screen.getByRole('button', { name: /Not linked to any Goal \(1\)/i })
    expect(unlinkedBtn.getAttribute('aria-expanded')).toBe('false')

    // Lazy branch expansion fetches parent_id=g-1 on click
    fireEvent.click(screen.getByRole('button', { name: 'Expand Zero-downtime releases' }))
    await waitFor(() => expect(screen.getByText('Automated canary gates')).toBeTruthy())
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/sense-making/work?') && String(u).includes('parent_id=g-1'))).toBe(true)

    // A failed "Load more" surfaces an error row with Retry instead of failing silently,
    // and clicking Retry preserves offset=1 and already-loaded children.
    fireEvent.click(screen.getByRole('button', { name: /Load more \(1 remaining\)/i }))
    const retryBtn = await waitFor(() => screen.getByRole('button', { name: 'Retry' }))
    expect(screen.getByText('Could not load the next page')).not.toBeNull()
    fireEvent.click(retryBtn)
    await waitFor(() => expect(screen.getByText('Instant rollback checks')).not.toBeNull())
    expect(screen.getByText('Automated canary gates')).not.toBeNull()
    const offset1Calls = fetchMock.mock.calls.filter(
      ([u]) => String(u).includes('/sense-making/work?') && String(u).includes('parent_id=g-1') && String(u).includes('offset=1'),
    )
    expect(offset1Calls.length).toBe(2)

    // Quick-filter narrows visible rows
    fireEvent.change(screen.getByLabelText('Filter visible work items'), { target: { value: 'canary' } })
    expect(screen.getByText('Automated canary gates').textContent).toBe('Automated canary gates')
    expect(screen.getByRole('button', { name: 'Collapse Zero-downtime releases' }).getAttribute('aria-expanded')).toBe('true')
    fireEvent.change(screen.getByLabelText('Filter visible work items'), { target: { value: '' } })

    // Keyboard selection: a row is reachable with Tab + Enter (no mouse required)
    const canaryRow = screen.getByText('Automated canary gates').closest('tr')
    expect(canaryRow.tabIndex).toBe(0)
    fireEvent.keyDown(canaryRow, { key: 'Enter' })
    await waitFor(() => expect(screen.getByLabelText('Selected work item details')).toBeTruthy())
    expect(navigated.at(-1)).toBe('#/map/work/epic-canary')

    // Expand unlinked tray and select an item -> opens Inspector and updates #/map/work/:id
    fireEvent.click(unlinkedBtn)
    await waitFor(() => expect(screen.getByText('Backfill webhook audit logs')).toBeTruthy())
    fireEvent.click(screen.getByText('Backfill webhook audit logs'))
    await waitFor(() => expect(screen.getByLabelText('Selected work item details')).toBeTruthy())
    expect(navigated.at(-1)).toBe('#/map/work/wi-orphan')

    // Pivot to Group by Feature
    fireEvent.click(screen.getByRole('button', { name: 'Group by Feature' }))
    await waitFor(() => expect(screen.getByText('Progressive Rollouts')).toBeTruthy())
    expect(screen.getByRole('button', { name: /Not linked to any Feature \(1\)/i })).toBeTruthy()
  })

  test('persists Focus Bar filters into URL hash and propagates them across Goals, Work, and Decisions', async () => {
    const navigated = []
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/focus-options')) {
        return jsonResponse({
          products: [{ id: 'prod-core', label: 'Checkout Core', source: 'entity' }],
          segments: [{ id: 'seg-ent', label: 'Enterprise', source: 'entity' }],
          owners: [{ id: 'team-plat', label: 'Platform Team' }],
          lifecycles: [
            { value: 'active', label: 'Active only' },
            { value: 'include_drafts', label: 'Include drafts' },
            { value: 'include_completed', label: 'Include completed' },
            { value: 'all', label: 'All items' },
          ],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/goals/g-1')) {
        return jsonResponse({
          root: { id: 'g-1', title: 'Reliability 2027', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
          nodes: [],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({
          goals: [
            { id: 'g-1', title: 'Reliability 2027', kind_label: 'Goal' },
            { id: 'g-2', title: 'Onboarding 2027', kind_label: 'Goal' },
          ],
          edges: [{ id: 'e-1', from_id: 'g-1', to_id: 'g-2', predicate: 'hasPart' }],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/work?')) {
        return jsonResponse({
          mode: 'roots',
          group_by: 'goal',
          groups: [],
          total_groups: 0,
          has_more: false,
          unlinked: { label: 'Not linked to any Goal', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-focus"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
        onNavigateHash={(h) => navigated.push(h)}
      />,
    )

    await waitFor(() => expect(screen.getByLabelText('Filter by product or area')).toBeTruthy())
    await waitFor(() => expect(screen.getByRole('option', { name: 'Checkout Core' })).toBeTruthy())
    expect(screen.queryByLabelText('Filter by customer segment')).toBeNull()
    expect(screen.queryByRole('option', { name: 'Enterprise' })).toBeNull()

    // Select Product + Lifecycle filters -> URL hash and API requests update
    fireEvent.change(screen.getByLabelText('Filter by product or area'), { target: { value: 'prod-core' } })
    expect(navigated.at(-1)).toBe('#/map?product=prod-core')
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([u]) => String(u).includes('/sense-making/goals?') && String(u).includes('product=prod-core')),
      ).toBe(true),
    )

    fireEvent.change(screen.getByLabelText('Filter by lifecycle'), { target: { value: 'include_completed' } })
    expect(navigated.at(-1)).toBe('#/map?product=prod-core&lifecycle=include_completed')

    // Switch to Work lens via unified Goals & Work -> Cascade -> same Focus Bar params are sent to /sense-making/work
    fireEvent.click(screen.getByRole('button', { name: 'Goals & Work' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Cascade' }))
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(
          ([u]) =>
            String(u).includes('/sense-making/work?') &&
            String(u).includes('product=prod-core') &&
            String(u).includes('lifecycle=include_completed'),
        ),
      ).toBe(true),
    )

    // Clear filters resets URL query params
    fireEvent.click(screen.getByRole('button', { name: 'Clear filters' }))
    expect(navigated.at(-1)).toBe('#/map/work')

    // Entering a Goal detail view hides the Focus Bar (it takes no focus params)
    fireEvent.click(screen.getByRole('button', { name: /Goal Mind Map \(2\)/i }))
    await waitFor(() => expect(screen.getByLabelText('Filter by product or area')).not.toBeNull())
    fireEvent.click(await screen.findByRole('article', { name: 'Reliability 2027' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Zoom into Reliability 2027' }))
    await screen.findByRole('region', { name: 'Focal goal' })
    expect(screen.queryByLabelText('Filter by product or area')).toBeNull()
  })

  test('auto-collapses >10 Standalone Goals tray and supports multi-select bulk placement and Mark top-level', async () => {
    const standaloneGoals = Array.from({ length: 11 }, (_, idx) => ({
      id: `g-solo-${idx + 1}`,
      title: `Standalone Goal ${idx + 1}`,
      kind_label: 'Goal',
      status: 'live',
      ep_state: 'absent',
      is_draft: idx === 2,
    }))
    const allGoals = [
      { id: 'g-parent', title: 'North Star 2027', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
      { id: 'g-child', title: 'Sub-goal Alpha', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
      ...standaloneGoals,
    ]
    const linkedCalls = []

    const fetchMock = vi.fn(async (url, init = {}) => {
      const s = String(url)
      if (init.method === 'POST' && s.includes('/relations/link')) {
        linkedCalls.push(JSON.parse(init.body))
        return jsonResponse({ ok: true }, 200)
      }
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({
          goals: allGoals,
          edges: [{ id: 'e-parent', from_id: 'g-parent', to_id: 'g-child', predicate: 'hasPart' }],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-bulk"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    // Auto-collapsed when >10 standalone goals exist
    const trayToggle = await waitFor(() =>
      screen.getByRole('button', { name: /Standalone \/ Unplaced Goals \(11\)/i }),
    )
    expect(trayToggle.getAttribute('aria-expanded')).toBe('false')

    // Expand tray -> multi-select 2 standalone goals -> Place 2 selected under North Star 2027
    fireEvent.click(trayToggle)
    expect(trayToggle.getAttribute('aria-expanded')).toBe('true')
    fireEvent.click(screen.getByLabelText('Select Standalone Goal 1'))
    fireEvent.click(screen.getByLabelText('Select Standalone Goal 2'))
    fireEvent.change(screen.getByLabelText('Target parent goal'), { target: { value: 'g-parent' } })
    fireEvent.click(screen.getByRole('button', { name: 'Place 2 selected under North Star 2027' }))

    await waitFor(() => expect(linkedCalls).toHaveLength(2))
    expect(linkedCalls).toEqual([
      { from_id: 'g-parent', to_id: 'g-solo-1', predicate: 'hasPart' },
      { from_id: 'g-parent', to_id: 'g-solo-2', predicate: 'hasPart' },
    ])

    // Mark top-level on Standalone Goal 3 moves it out of the standalone tray as a
    // LOCAL view preference: the goal's achievement axis (`goalState`) must NOT be
    // written — patching it to 'active' would silently rewrite a met/blocked goal.
    fireEvent.click(screen.getByLabelText('Select Standalone Goal 3'))
    fireEvent.click(screen.getByRole('button', { name: 'Mark top-level' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /Standalone \/ Unplaced Goals \(10\)/i })).toBeTruthy(),
    )
    const entityWrites = fetchMock.mock.calls.filter(([url, init]) =>
      String(url).includes('/sense-making/entities/g-solo-3') &&
      (init?.method === 'PATCH' || init?.method === 'POST'),
    )
    expect(entityWrites).toHaveLength(0)
  })

  test('reloads goals when a partial bulk placement fails midway', async () => {
    const goals = [
      { id: 'g-parent', title: 'North Star 2027', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
      { id: 'g-child', title: 'Sub-goal Alpha', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
      { id: 'g-solo-1', title: 'Solo One', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
      { id: 'g-solo-2', title: 'Solo Two', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
    ]
    let linkAttempt = 0
    let goalListCalls = 0
    const fetchMock = vi.fn(async (url, init = {}) => {
      const s = String(url)
      if (init.method === 'POST' && s.includes('/relations/link')) {
        linkAttempt += 1
        if (linkAttempt === 1) return jsonResponse({ ok: true }, 200)
        return jsonResponse({ detail: 'Link rejected' }, 500)
      }
      if (s.includes('/sense-making/goals?')) {
        goalListCalls += 1
        return jsonResponse({
          goals,
          edges: [{ id: 'e-parent', from_id: 'g-parent', to_id: 'g-child', predicate: 'hasPart' }],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-partial-bulk"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByLabelText('Select Solo One')).not.toBeNull())
    const beforePlaceCalls = goalListCalls
    const soloOne = screen.getByLabelText('Select Solo One')
    const soloTwo = screen.getByLabelText('Select Solo Two')
    fireEvent.click(soloOne)
    await waitFor(() => expect(soloOne.checked).toBe(true))
    fireEvent.click(soloTwo)
    await waitFor(() => expect(soloTwo.checked).toBe(true))
    fireEvent.change(screen.getByLabelText('Target parent goal'), { target: { value: 'g-parent' } })
    const placeBtn = await screen.findByRole('button', { name: 'Place 2 selected under North Star 2027' })
    fireEvent.click(placeBtn)

    await waitFor(() => expect(screen.getAllByText(/Link rejected/i).length).toBeGreaterThan(0))
    await waitFor(() => expect(goalListCalls).toBeGreaterThan(beforePlaceCalls))
  })

  test('WorkCascadeView keeps filtered 3-level ancestors in pre-order and ignores stale branch responses', async () => {
    const workData = {
      groups: [
        {
          id: 'root',
          title: 'Root Goal',
          kind_label: 'Goal',
          status: 'live',
          work_progress: { done: 0, active: 1, draft: 0, total: 1 },
          child_count: 1,
          has_children: true,
        },
      ],
      total_groups: 1,
      has_more: false,
      unlinked: { label: 'Not linked', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
    }
    const loadChildren = vi.fn(async (parentId) => {
      if (parentId === 'root') {
        return {
          items: [
            { id: 'mid', title: 'Middle Initiative', kind_label: 'Initiative', status: 'live', child_count: 1, has_children: true },
          ],
          total_count: 1,
          has_more: false,
        }
      }
      return {
        items: [
          { id: 'leaf', title: 'Canary Check', kind_label: 'Work item', status: 'live', child_count: 0, has_children: false },
        ],
        total_count: 1,
        has_more: false,
      }
    })

    const { container } = render(
      <WorkCascadeView workData={workData} groupBy="goal" onLoadChildren={loadChildren} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Expand Root Goal' }))
    await waitFor(() => expect(screen.getByText('Middle Initiative')).not.toBeNull())
    fireEvent.click(screen.getByRole('button', { name: 'Expand Middle Initiative' }))
    await waitFor(() => expect(screen.getByText('Canary Check')).not.toBeNull())

    fireEvent.change(screen.getByLabelText('Filter visible work items'), { target: { value: 'Canary' } })
    const rowOrder = Array.from(container.querySelectorAll('.sm-work-row')).map((r) => r.textContent)
    expect(rowOrder).toHaveLength(3)
    expect(rowOrder[0]).toContain('Root Goal')
    expect(rowOrder[1]).toContain('Middle Initiative')
    expect(rowOrder[2]).toContain('Canary Check')
    cleanup()

    // Deferred stale response must not repopulate the cache after projection reset.
    let resolveStale
    const staleLoad = vi.fn()
      .mockImplementationOnce(() => new Promise((resolve) => { resolveStale = resolve }))
      .mockResolvedValueOnce({
        items: [{ id: 'fresh-leaf', title: 'Fresh Branch Child', kind_label: 'Work item', status: 'live', child_count: 0, has_children: false }],
        total_count: 1,
        has_more: false,
      })
    const { rerender } = render(
      <WorkCascadeView workData={workData} groupBy="goal" cacheRevision={1} onLoadChildren={staleLoad} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Expand Root Goal' }))
    await waitFor(() => expect(staleLoad).toHaveBeenCalledTimes(1))

    rerender(
      <WorkCascadeView workData={workData} groupBy="feature" cacheRevision={2} onLoadChildren={staleLoad} />,
    )
    await act(async () => {
      resolveStale({
        items: [{ id: 'stale-leaf', title: 'Stale Branch Child', kind_label: 'Work item', status: 'live', child_count: 0, has_children: false }],
        total_count: 1,
        has_more: false,
      })
    })
    expect(screen.queryByText('Stale Branch Child')).toBeNull()

    // Reopening Root Goal must re-fetch rather than serve the stale cached branch.
    fireEvent.click(screen.getByRole('button', { name: 'Expand Root Goal' }))
    await waitFor(() => expect(staleLoad).toHaveBeenCalledTimes(2))
    expect(await screen.findByText('Fresh Branch Child')).not.toBeNull()
    expect(screen.queryByText('Stale Branch Child')).toBeNull()
  })

  test('filtering down to a single goal keeps filter-clear controls accessible on overview and detail view', async () => {
    const navigated = []
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/focus-options')) {
        return jsonResponse({
          products: [{ id: 'prod-core', label: 'Checkout Core', source: 'entity' }],
          segments: [],
          owners: [],
          lifecycles: [{ value: 'active', label: 'Active only' }],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/goals/g-1')) {
        return jsonResponse({
          root: { id: 'g-1', title: 'Reliability 2027', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
          nodes: [],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/goals?')) {
        const filtered = s.includes('product=prod-core')
        return jsonResponse({
          goals: filtered
            ? [{ id: 'g-1', title: 'Reliability 2027', kind_label: 'Goal' }]
            : [
                { id: 'g-1', title: 'Reliability 2027', kind_label: 'Goal' },
                { id: 'g-2', title: 'Growth 2027', kind_label: 'Goal' },
              ],
          edges: filtered ? [] : [{ id: 'e-1', from_id: 'g-1', to_id: 'g-2', predicate: 'hasPart' }],
          truncated: false,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-single-filter"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
        onNavigateHash={(h) => navigated.push(h)}
      />,
    )

    await waitFor(() => expect(screen.getByRole('button', { name: /^Goal Mind Map \(2\)$/i })).toBeTruthy())
    await waitFor(() => expect(screen.getByLabelText('Filter by product or area')).toBeTruthy())

    // Filtering down to 1 goal must stay on overview with Focus Bar & Clear filters visible,
    // and must not falsely classify a connected goal as unplaced when filtering hides its parent.
    fireEvent.change(screen.getByLabelText('Filter by product or area'), { target: { value: 'prod-core' } })
    expect(navigated.at(-1)).toBe('#/map?product=prod-core')
    await waitFor(() => expect(screen.getByRole('button', { name: /^Goal Mind Map \(1\)$/i })).toBeTruthy())
    expect(screen.getByRole('button', { name: 'Clear filters' })).toBeTruthy()
    expect(screen.queryByRole('region', { name: 'Focal goal' })).toBeNull()
    expect(screen.queryByText(/Standalone \/ Unplaced Goals/i)).toBeNull()

    // Clicking Goal Mind Map (1) while filtered stays on overview rather than trapping in detail view.
    fireEvent.click(screen.getByRole('button', { name: /^Goal Mind Map \(1\)$/i }))
    expect(screen.getByRole('button', { name: 'Clear filters' })).toBeTruthy()

    // Explicitly zooming into the goal hides irrelevant dropdowns, keeping Clear filters & All goals.
    fireEvent.click(await screen.findByRole('article', { name: 'Reliability 2027' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Zoom into Reliability 2027' }))
    await screen.findByRole('region', { name: 'Focal goal' })
    expect(screen.queryByLabelText('Filter by product or area')).toBeNull()
    expect(screen.getByRole('button', { name: /All goals/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Clear filters' })).toBeTruthy()

    // Clear filters removes the query param and restores all goals.
    fireEvent.click(screen.getByRole('button', { name: 'Clear filters' }))
    await waitFor(() => expect(screen.getByRole('button', { name: /^Goal Mind Map \(2\)$/i })).toBeTruthy())
    expect(navigated.at(-1)).not.toContain('product=prod-core')
  })

  test('reads write capabilities from the wrapped drift-queue response fallback', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/drift?')) {
        return jsonResponse({ items: [], total: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/goals/g-1')) {
        return jsonResponse({
          root: { id: 'g-1', title: 'Drift Cap Goal', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
          nodes: [],
          edges: [],
        })
      }
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({
          goals: [
            { id: 'g-1', title: 'Drift Cap Goal', kind_label: 'Goal', status: 'live' },
            { id: 'g-2', title: 'Second Goal', kind_label: 'Goal', status: 'live' },
          ],
          edges: [],
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0 })
      }
      if (s.includes('/sense-making/focus-options')) {
        return jsonResponse({ products: [], segments: [], owners: [], lifecycles: [] })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-drift-caps"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    fireEvent.click(await screen.findByRole('article', { name: 'Drift Cap Goal' }))
    expect(await screen.findByRole('button', { name: 'Retract' })).toBeTruthy()
  })

  test('does not claim goals are unplaced when the goal list was truncated', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({
          goals: [
            { id: 'g-1', title: 'Alpha goal', kind_label: 'Goal', status: 'live' },
            { id: 'g-2', title: 'Beta goal', kind_label: 'Goal', status: 'live' },
          ],
          edges: [],
          count: 2,
          truncated: true,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-trunc"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByText('Alpha goal')).toBeTruthy())
    expect(screen.getByText('Beta goal')).toBeTruthy()
    // Edges only span the capped slice, so "unplaced" cannot be inferred from them.
    expect(screen.queryByRole('button', { name: /Standalone \/ Unplaced Goals/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /Place .* selected/i })).toBeNull()
  })

  test('BusinessModelMap normalizes API/DORA Metric labels, disambiguates duplicate Issue cards, and lays out 51 unpopulated concepts as a compact horizontal grid', () => {
    const kinds = [
      { canonical_kind: 'dev:api', kind_label: 'Api', family: 'offering', count: 0, layer: 'Object', pack: 'dev', is_empty: true },
      { canonical_kind: 'dev:doraMetric', kind_label: 'Dora Metric', family: 'execution', count: 0, layer: 'Object', pack: 'dev', is_empty: true },
      { canonical_kind: 'dev:issue', kind_label: 'Issue', family: 'execution', count: 0, layer: 'Object', pack: 'dev', is_empty: true },
      { canonical_kind: 'pm:issue', kind_label: 'Issue', family: 'execution', count: 0, layer: 'Object', pack: 'project-management', is_empty: true },
      ...Array.from({ length: 47 }, (_, i) => ({
        canonical_kind: `core:concept${i}`,
        kind_label: `Concept ${i}`,
        family: 'offering',
        count: 0,
        layer: 'Object',
        pack: 'core',
        is_empty: true,
      })),
    ]
    const { container } = render(<BusinessModelMap viewType="blueprint" blueprint={{ total_entities: 0, kinds, edges: [] }} includeEmpty />)
    expect(screen.getByRole('article', { name: 'API' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'DORA Metric' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Issue · Dev' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Issue · Project Management' })).toBeTruthy()
    const articles = screen.getAllByRole('article')
    expect(articles.length).toBe(51)
    expect(articles.every((el) => el.className.includes('sm-node-compact'))).toBe(true)
    const cardHeader = window.getComputedStyle(container.querySelector('.sm-node-compact .sm-node-top'))
    expect(cardHeader.flexDirection).toBe('column')
  })

  test('#17143: narrow viewport lays out the compact Data Model as two top-aligned columns', () => {
    const originalWidth = window.innerWidth
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 390 })
    try {
      const kinds = Array.from({ length: 12 }, (_, i) => ({
        canonical_kind: `core:concept${i}`,
        kind_label: `Concept ${i}`,
        family: 'offering',
        count: 0,
        layer: 'Object',
        pack: 'core',
        is_empty: true,
      }))
      const { container } = render(<BusinessModelMap viewType="blueprint" blueprint={{ total_entities: 0, kinds, edges: [] }} includeEmpty />)
      const articles = screen.getAllByRole('article')
      const lefts = [...new Set(articles.map((el) => el.style.left))]
      expect(lefts).toHaveLength(2)
      expect(articles[0].style.top).toBe('12px')
      expect(articles[1].style.top).toBe('12px')
      expect(articles[2].style.top).not.toBe('12px')
      expect(container.querySelector('.sm-world').style.transform).toContain('scale(0.8)')
    } finally {
      Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: originalWidth })
    }
  })

  test('#17143: narrow viewport leaves a populated Data Model layout and zoom unchanged', () => {
    const originalWidth = window.innerWidth
    const kinds = Array.from({ length: 30 }, (_, i) => ({
      canonical_kind: `core:concept${i}`,
      kind_label: `Concept ${i}`,
      family: 'offering',
      count: 3,
      layer: 'Object',
      pack: 'core',
      is_empty: false,
    }))
    const blueprint = { total_entities: 90, kinds, edges: [] }
    try {
      Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 1280 })
      const wide = render(<BusinessModelMap viewType="blueprint" blueprint={blueprint} includeEmpty />)
      const wideTransform = wide.container.querySelector('.sm-world').style.transform
      cleanup()
      Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 390 })
      const narrow = render(<BusinessModelMap viewType="blueprint" blueprint={blueprint} includeEmpty />)
      const narrowTransform = narrow.container.querySelector('.sm-world').style.transform
      expect(narrowTransform).toBe(wideTransform)
      expect(narrowTransform).not.toContain('scale(0.8)')
    } finally {
      Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: originalWidth })
    }
  })

  test('BusinessModelMap subtitle shows entity count when populated and unpopulated copy when empty', () => {
    const populated = {
      total_entities: 11437,
      kinds: [
        { canonical_kind: 'dev:service', kind_label: 'Services', family: 'offering', count: 18, layer: 'Object', is_empty: false },
        { canonical_kind: 'core:Team', kind_label: 'Teams', family: 'actor', count: 12, layer: 'Subject', is_empty: false },
      ],
      edges: [],
    }
    const { rerender } = render(<BusinessModelMap viewType="blueprint" blueprint={populated} />)
    expect(
      screen.getByText(`${Number(11437).toLocaleString()} items across 2 active types`),
    ).toBeTruthy()
    expect(screen.queryByText('Reference map of installed packs')).toBeNull()
    expect(screen.getByText('Data Model · Types your map tracks (2 types)')).toBeTruthy()

    const empty = {
      total_entities: 0,
      kinds: [
        { canonical_kind: 'dev:service', kind_label: 'Services', family: 'offering', count: 0, layer: 'Object', is_empty: true },
        { canonical_kind: 'core:Team', kind_label: 'Teams', family: 'actor', count: 0, layer: 'Subject', is_empty: true },
      ],
      edges: [],
    }
    rerender(<BusinessModelMap viewType="blueprint" blueprint={empty} includeEmpty />)
    expect(screen.getByText('Reference map of installed packs')).toBeTruthy()

    const mixed = {
      total_entities: 45,
      kinds: [
        { canonical_kind: 'dev:service', kind_label: 'Services', family: 'offering', count: 30, layer: 'Object', is_empty: false },
        { canonical_kind: 'core:Team', kind_label: 'Teams', family: 'actor', count: 15, layer: 'Subject', is_empty: false },
        { canonical_kind: 'dev:api', kind_label: 'API', family: 'offering', count: 0, layer: 'Object', is_empty: true },
      ],
      edges: [],
    }
    rerender(<BusinessModelMap viewType="blueprint" blueprint={mixed} includeEmpty />)
    expect(screen.getByText('45 items across 2 active types (showing 3)')).toBeTruthy()

    const singular = {
      total_entities: 1,
      kinds: [
        { canonical_kind: 'dev:service', kind_label: 'Services', family: 'offering', count: 1, layer: 'Object', is_empty: false },
      ],
      edges: [],
    }
    rerender(<BusinessModelMap viewType="blueprint" blueprint={singular} />)
    expect(screen.getByText('1 item across 1 active type')).toBeTruthy()

    // Family filter narrows visible concepts without falsely claiming all active concepts are shown
    rerender(<BusinessModelMap viewType="blueprint" blueprint={mixed} />)
    fireEvent.click(screen.getByRole('button', { name: 'People & teams' }))
    expect(screen.getByText('45 items across 2 active types (showing 1)')).toBeTruthy()
  })

  test('MapSearchBar omits redundant (⌘K) suffix from placeholder text', () => {
    render(
      <MapView
        orgId="org-search"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'spine', graphId: 'default' }}
        fetchImpl={async (url) => {
          if (String(url).includes('/sense-making/spine')) {
            return new Response(JSON.stringify({ columns: [], strips: [], items: [], total_count: 0, capabilities: { can_write: true } }), { status: 200, headers: { 'Content-Type': 'application/json' } })
          }
          return new Response(JSON.stringify({ items: [], goals: [], decisions: [], kinds: [], edges: [], capabilities: { can_write: true } }), { status: 200, headers: { 'Content-Type': 'application/json' } })
        }}
      />,
    )
    const searchInput = screen.getByLabelText('Search map')
    expect(searchInput.getAttribute('placeholder') || '').not.toContain('(⌘K)')
  })

  test('renders the calm catching-up banner for degraded cache projection_status and hides it when healthy or omitted', async () => {
    const goals = [
      { id: 'g-proj-1', title: 'Goal Alpha', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
      { id: 'g-proj-2', title: 'Goal Beta', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
    ]
    const fetchWithStatus = (projectionStatus) => vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({
          goals,
          edges: [],
          capabilities: { can_write: true },
          ...(projectionStatus ? { projection_status: projectionStatus } : {}),
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/drift')) return jsonResponse({ items: [], total: 0 })
      if (s.includes('/sense-making/clarify')) return jsonResponse({ items: [], count: 0, total_open: 0 })
      if (s.includes('/sense-making/model/blueprint')) {
        return jsonResponse({ total_entities: 0, kinds: [], edges: [], capabilities: { can_write: true } })
      }
      return jsonResponse({}, 404)
    })

    const degraded = render(
      <MapView
        orgId="org-proj"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchWithStatus({
          healthy: false,
          cache_degraded: true,
          partial_cache: false,
          reason: 'cache_fold_lag',
        })}
      />,
    )
    await waitFor(() => expect(screen.getByRole('article', { name: 'Goal Alpha' })).toBeTruthy())
    const banner = screen.getByRole('status')
    expect(banner.textContent).toBe(
      'Live graph view is catching up — recent changes are safely saved and will appear shortly.',
    )
    expect(banner.getAttribute('data-projection-status')).toBe('cache_degraded')
    degraded.unmount()

    const healthy = render(
      <MapView
        orgId="org-proj"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchWithStatus({
          healthy: true,
          cache_degraded: false,
          partial_cache: false,
          reason: null,
        })}
      />,
    )
    await waitFor(() => expect(screen.getByRole('article', { name: 'Goal Alpha' })).toBeTruthy())
    expect(screen.queryByRole('status')).toBeNull()
    expect(document.querySelector('[data-projection-status]')).toBeNull()
    healthy.unmount()

    render(
      <MapView
        orgId="org-proj"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchWithStatus(null)}
      />,
    )
    await waitFor(() => expect(screen.getByRole('article', { name: 'Goal Alpha' })).toBeTruthy())
    expect(screen.queryByRole('status')).toBeNull()
  })

  test('renders the partial-cache working-memory banner when only partial_cache is true', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({
          goals: [
            { id: 'g-part-1', title: 'Goal Alpha', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
            { id: 'g-part-2', title: 'Goal Beta', kind_label: 'Goal', status: 'live', ep_state: 'absent' },
          ],
          edges: [],
          capabilities: { can_write: true },
          projection_status: {
            healthy: false,
            cache_degraded: false,
            partial_cache: true,
            reason: 'eviction_partial_cache',
          },
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/drift')) return jsonResponse({ items: [], total: 0 })
      if (s.includes('/sense-making/clarify')) return jsonResponse({ items: [], count: 0, total_open: 0 })
      if (s.includes('/sense-making/model/blueprint')) {
        return jsonResponse({ total_entities: 0, kinds: [], edges: [], capabilities: { can_write: true } })
      }
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-proj-part"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByRole('article', { name: 'Goal Alpha' })).toBeTruthy())
    const banner = screen.getByRole('status')
    expect(banner.textContent).toBe(
      'Showing active working memory — older archived items remain safely saved and will load on demand.',
    )
    expect(banner.getAttribute('data-projection-status')).toBe('partial_cache')
  })

  test('renders unfiltered Goals empty state when Spine items exist with zero goals', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [], edges: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/spine?')) {
        return jsonResponse({ total_count: 2, columns: [], strips: [], items: [] })
      }
      if (s.includes('/sense-making/model/blueprint')) {
        return jsonResponse({ total_entities: 2, active_kind_count: 1, empty_kind_count: 0, kinds: [{ canonical_kind: 'product-strategy:product', kind_label: 'Product', family: 'offering', count: 2, layer: 'Object', pack: 'product-strategy' }], edges: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/drift')) return jsonResponse({ items: [], total: 0 })
      if (s.includes('/sense-making/clarify')) return jsonResponse({ items: [], count: 0, total_open: 0 })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-empty-goals"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'goals', id: null, graphId: null }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByRole('region', { name: 'Goals empty state' })).toBeTruthy())
    expect(screen.getByRole('button', { name: 'Goal Mind Map (0)' }).disabled).toBe(false)
    expect(screen.getByText('No goals yet')).toBeTruthy()
    expect(screen.getByRole('button', { name: /\+ Add a goal here/i })).toBeTruthy()
    // No dead-end: the switcher and Search stay reachable on the empty Goals view.
    expect(screen.getByRole('group', { name: 'Map view' })).toBeTruthy()
    expect(screen.getByLabelText('Search map')).toBeTruthy()
  })

  test('renders pack badges on Data Model blueprint cards to disambiguate duplicate kind labels and separates Display options toolbar group', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions?')) return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      if (s.includes('/sense-making/model/blueprint')) {
        return jsonResponse({
          total_entities: 6,
          active_kind_count: 2,
          empty_kind_count: 1,
          kinds: [
            { canonical_kind: 'dev:issue', kind_label: 'Issue', family: 'execution', count: 3, layer: 'Object', pack: 'dev' },
            { canonical_kind: 'pm:issue', kind_label: 'Issue', family: 'execution', count: 2, layer: 'Object', pack: 'project-management' },
            { canonical_kind: 'core:goal', kind_label: 'Goal', family: 'governance', count: 1, layer: 'Object', pack: 'core' },
          ],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/drift')) return jsonResponse({ items: [], total: 0 })
      if (s.includes('/sense-making/clarify')) return jsonResponse({ items: [], count: 0, total_open: 0 })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-pack-badges"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'data-model', id: null, graphId: null }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByLabelText('Data Model reference map')).toBeTruthy())
    expect(screen.getByRole('group', { name: 'Display options' })).toBeTruthy()
    const devIssue = screen.getByRole('article', { name: 'Issue · Dev' })
    const pmIssue = screen.getByRole('article', { name: 'Issue · Project Management' })
    expect(devIssue.textContent).toContain('Dev')
    expect(pmIssue.textContent).toContain('Project Management')
    const goalCard = screen.getByRole('article', { name: 'Goal' })
    expect(goalCard.textContent).toContain('Core')
    expect(goalCard.textContent).not.toContain('Business Model')
  })

  test('renders decision switcher when logged notes are included alongside structured decisions and labels logged notes in search', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions?')) {
        const includeNotes = s.includes('include_logged_notes=true')
        return jsonResponse({
          decisions: [
            { decision_id: 'd-struct', id: 'd-struct', title: 'Adopt Canary', option_count: 2, structured: true, decision_class: 'structured' },
            ...(includeNotes
              ? [{ decision_id: 'd-note', id: 'd-note', title: 'Fix ro_query timeout', option_count: 0, structured: false, decision_class: 'logged_note' }]
              : []),
          ],
          structured_count: 1,
          logged_notes_count: 1,
          include_logged_notes: includeNotes,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions/d-struct')) {
        return jsonResponse({
          decision: { id: 'd-struct', decision_id: 'd-struct', title: 'Adopt Canary', status: 'live' },
          options: [{ option_id: 'o-1', id: 'o-1', title: 'Gradual', status: 'live' }],
          nodes: [],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions/d-note')) {
        return jsonResponse({
          decision: { id: 'd-note', decision_id: 'd-note', title: 'Fix ro_query timeout', status: 'live' },
          options: [],
          nodes: [],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/search?')) {
        return jsonResponse({
          items: [
            { id: 'd-note', title: 'Fix ro_query timeout', layer: 'Event', kind: 'decision', search_group: 'decision', option_count: 0, structured: false, decision_class: 'logged_note' },
          ],
          query: 'ro_query',
          count: 1,
        })
      }
      if (s.includes('/sense-making/model/blueprint')) return jsonResponse({ total_entities: 0, kinds: [], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/drift')) return jsonResponse({ items: [], total: 0 })
      if (s.includes('/sense-making/clarify')) return jsonResponse({ items: [], count: 0, total_open: 0 })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-dec-switcher"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'decisions', id: 'd-struct', graphId: null }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByText('Adopt Canary')).toBeTruthy())
    expect(screen.queryByRole('navigation', { name: 'Switch decision' })).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Include logged notes (1)' }))
    await waitFor(() => expect(screen.getByRole('navigation', { name: 'Switch decision' })).toBeTruthy())
    const switcher = screen.getByRole('navigation', { name: 'Switch decision' })
    expect(switcher.textContent).toContain('Logged note')

    fireEvent.click(screen.getByRole('button', { name: /Fix ro_query timeout/i }))
    await waitFor(() => expect(screen.getByText('Recorded decision · no options linked')).toBeTruthy())

    const searchInput = screen.getByLabelText('Search map')
    fireEvent.change(searchInput, { target: { value: 'ro_query' } })
    await waitFor(() => {
      const group = screen.getByRole('group', { name: 'Decisions' })
      expect(group.textContent).toContain('Logged note')
    })
  })

  test('stays on Goals empty state when clicking Goals (0) even if structured decisions exist', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({
          decisions: [{ decision_id: 'd-1', id: 'd-1', title: 'Adopt Canary', option_count: 2, structured: true, decision_class: 'structured' }],
          structured_count: 1,
          logged_notes_count: 0,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions/d-1')) {
        return jsonResponse({
          decision: { id: 'd-1', decision_id: 'd-1', title: 'Adopt Canary', status: 'live' },
          options: [{ option_id: 'o-1', id: 'o-1', title: 'Gradual', status: 'live' }],
          nodes: [],
          edges: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/model/blueprint')) return jsonResponse({ total_entities: 0, kinds: [], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/drift')) return jsonResponse({ items: [], total: 0 })
      if (s.includes('/sense-making/clarify')) return jsonResponse({ items: [], count: 0, total_open: 0 })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-goals-zero-with-dec"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'index', id: null, graphId: null }}
        fetchImpl={fetchMock}
      />,
    )
    // Initial load still auto-opens the structured decision.
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Adopt Canary' })).toBeTruthy())
    expect(screen.getByRole('button', { name: 'Decisions (1)' }).className).toContain('active')

    // Explicitly clicking Goals & Work shows the Goals empty state instead of bouncing back to Decisions.
    fireEvent.click(screen.getByRole('button', { name: 'Goals & Work' }))
    await waitFor(() => expect(screen.getByRole('region', { name: 'Goals empty state' })).toBeTruthy())
    expect(screen.getByText('No goals yet')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Goals & Work' }).className).toContain('active')
    expect(screen.getByRole('button', { name: 'Goal Mind Map (0)' }).className).toContain('active')
  })

  test('a direct #/map/goals deep link stays on the Goals empty state when structured decisions exist', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({
          decisions: [{ decision_id: 'd-1', id: 'd-1', title: 'Adopt Canary', option_count: 2, structured: true, decision_class: 'structured' }],
          structured_count: 1,
          logged_notes_count: 0,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/model/blueprint')) return jsonResponse({ total_entities: 0, kinds: [], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/drift')) return jsonResponse({ items: [], total: 0 })
      if (s.includes('/sense-making/clarify')) return jsonResponse({ items: [], count: 0, total_open: 0 })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-goals-deeplink"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'goals', id: null, graphId: null }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByRole('region', { name: 'Goals empty state' })).toBeTruthy())
    expect(screen.getByText('No goals yet')).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Adopt Canary' })).toBeNull()
  })

  test('a direct #/map/goals deep link stays on the Goals empty state after async registry graph resolution', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions/d-1')) {
        return jsonResponse({
          decision: { id: 'd-1', title: 'Adopt Canary', display_text: 'Adopt Canary', role: 'decision' },
          options: [{ id: 'o-1', title: 'Option A', role: 'considered', node_role: 'option' }],
          nodes: [],
          edges: [],
          affected_goals: [],
          sources: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({
          decisions: [{ decision_id: 'd-1', id: 'd-1', title: 'Adopt Canary', option_count: 2, structured: true, decision_class: 'structured' }],
          structured_count: 1,
          logged_notes_count: 0,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/model/blueprint')) return jsonResponse({ total_entities: 0, kinds: [], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/drift')) return jsonResponse({ items: [], total: 0 })
      if (s.includes('/sense-making/clarify')) return jsonResponse({ items: [], count: 0, total_open: 0 })
      return jsonResponse({}, 404)
    })

    const { rerender } = render(
      <MapView
        orgId="org-goals-async-registry"
        graphs={[]}
        graphsStatus="loading"
        initialRoute={{ kind: 'goals', id: null, graphId: null }}
        fetchImpl={fetchMock}
      />,
    )
    rerender(
      <MapView
        orgId="org-goals-async-registry"
        graphs={[{ graph_id: 'g_reg_default', name: 'Primary', is_default: true }]}
        graphsStatus="ok"
        initialRoute={{ kind: 'goals', id: null, graphId: null }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByRole('region', { name: 'Goals empty state' })).toBeTruthy())
    expect(screen.getByText('No goals yet')).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Adopt Canary' })).toBeNull()

    rerender(
      <MapView
        orgId="org-goals-async-registry"
        graphs={[{ graph_id: 'g_reg_default', name: 'Primary', is_default: true }]}
        graphsStatus="ok"
        initialRoute={{ kind: 'index', id: null, graphId: null }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Adopt Canary' })).toBeTruthy())
  })

  test('a selected goal cascade does not render beside the Goals empty state', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals/g-closed')) {
        return jsonResponse({
          root: { id: 'g-closed', title: 'Closed Goal', kind_label: 'Goal', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured' },
          measurement_status: 'unmeasured',
          indicators: [], targets: [], nodes: [], edges: [],
          related_neighbors: [], parent_contexts: [], related_decisions: [], topics: [],
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions?')) return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/model/blueprint')) return jsonResponse({ total_entities: 2, active_kind_count: 1, empty_kind_count: 0, kinds: [{ canonical_kind: 'product-strategy:product', kind_label: 'Product', family: 'offering', count: 2, layer: 'Object', pack: 'product-strategy' }], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/drift')) return jsonResponse({ items: [], total: 0 })
      if (s.includes('/sense-making/clarify')) return jsonResponse({ items: [], count: 0, total_open: 0 })
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-goal-cascade-empty"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'goals', id: 'g-closed', graphId: null }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByText('Closed Goal')).toBeTruthy())
    expect(screen.queryByText('No goals yet')).toBeNull()
  })

  test('an org-bound map keeps ?org= when navigating to a non-spine view', async () => {
    const navigated = []
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/spine')) {
        return jsonResponse({ columns: [], strips: [], items: [], total_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/work')) {
        return jsonResponse({ groups: [], unlinked: [], items: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions?')) return jsonResponse({ decisions: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 200)
    })

    render(
      <MapView
        orgId="org-bound"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'spine', id: null, graphId: 'default', orgId: 'org-bound' }}
        fetchImpl={fetchMock}
        onNavigateHash={(h) => navigated.push(h)}
      />,
    )
    await waitFor(() => expect(screen.getByRole('button', { name: 'Goals & Work' })).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'Goals & Work' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Cascade' }))
    await waitFor(() => expect(navigated.at(-1)).toContain('org=org-bound'))
    expect(navigated.at(-1)).toContain('#/map/work')
  })

  // The initial render and owner expansion can exceed Vitest's default timeout under CI load.
  test('unifies Goals & Work into 5 top-level tabs with 3 sub-modes, owner grouping, parent_layer expansion, AI agents, and drift advisories', async () => {
    const navigated = []
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) {
        return jsonResponse({ goals: [{ id: 'g-1', title: 'Reliability 2027', kind_label: 'Goal' }], edges: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions?')) {
        return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/work?') && s.includes('parent_id=subj-alice')) {
        return jsonResponse({
          mode: 'children',
          view: 'cascade',
          group_by: 'owner',
          parent_id: 'subj-alice',
          parent_layer: 'Subject',
          items: [
            {
              id: 'epic-1',
              layer: 'Object',
              title: 'Zero-downtime deploy',
              kind_label: 'Epic',
              status: 'live',
              is_agent: false,
              delegated_agents: [{ id: 'agent-1', title: 'Release Bot', is_agent: true }],
              owners: [{ id: 'subj-alice', title: 'Alice Lead' }],
              schedule: {
                valid_from: '2027-01-01',
                valid_to: '2027-04-20',
                own_valid_from: '2027-01-01',
                own_valid_to: '2027-04-20',
                source: 'explicit',
                is_scheduled: true,
                planning_cycle: { id: 'cyc-q1', title: 'Q1 2027', valid_from: '2027-01-01', valid_to: '2027-03-31' },
                drift_advisory: { code: 'outside_planning_cycle', advisory: true, message: "Override window ends after planning cycle 'Q1 2027' (2027-03-31)." },
              },
              work_progress: { done: 2, active: 2, draft: 0, total: 4 },
              child_count: 0,
              has_children: false,
            },
          ],
          total_count: 1,
          has_more: false,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/work?')) {
        return jsonResponse({
          mode: 'roots',
          view: 'cascade',
          group_by: 'owner',
          filters: { product: null, segment: null, owner: null, lifecycle: 'active' },
          groups: [
            {
              id: 'subj-alice',
              layer: 'Subject',
              title: 'Alice Lead',
              kind_label: 'Role',
              status: 'live',
              is_agent: false,
              delegated_agents: [{ id: 'agent-1', title: 'Release Bot', is_agent: true }],
              work_progress: { done: 2, active: 2, draft: 0, total: 4 },
              child_count: 1,
              has_children: true,
            },
          ],
          total_groups: 1,
          has_more: false,
          unlinked: { label: 'Unassigned / No owner', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    await act(async () => {
      render(
        <MapView
          orgId="org-unified-17153"
          graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
          initialRoute={{ kind: 'work', id: null, graphId: null, groupBy: 'owner' }}
          fetchImpl={fetchMock}
          onNavigateHash={(h) => navigated.push(h)}
        />,
      )
    })

    // Exactly 5 top-level Map view tabs (incl. People & Roles) + 3 Goals & Work sub-modes
    expect(screen.getByText('Alice Lead')).toBeTruthy()
    const topTabs = Array.from(screen.getByRole('group', { name: 'Map view' }).querySelectorAll('button')).map((b) => b.textContent.trim())
    expect(topTabs.length).toBe(5)
    expect(topTabs[1]).toBe('Goals & Work')
    expect(topTabs[2]).toBe('People & Roles')
    const subTabs = Array.from(screen.getByRole('group', { name: 'Goals and Work view' }).querySelectorAll('button')).map((b) => b.textContent.trim())
    expect(subTabs).toEqual(['Goal Mind Map (1)', 'Cascade', 'Timeline'])

    // Group by Role / Owner active, lazy expand sends parent_layer=Subject
    expect(screen.getByRole('button', { name: 'Group by Role / Owner' }).getAttribute('aria-pressed')).toBe('true')
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Expand Alice Lead' }))
    })
    expect(screen.getByText('Zero-downtime deploy')).toBeTruthy()
    expect(
      fetchMock.mock.calls.some(([u]) => String(u).includes('parent_id=subj-alice') && String(u).includes('parent_layer=Subject')),
    ).toBe(true)
    expect(screen.getAllByText('AI: Release Bot').length).toBeGreaterThan(0)
    expect(screen.getByText('Outside cycle')).toBeTruthy()
    expect(screen.getByText('Jan 1 – Apr 20')).toBeTruthy()
  }, 20_000)

  test('renders WorkTimelineView with cycle bands, SVG dependency arrows, drift advisory, collapsed unscheduled tray, 1-click Set dates PATCH, and read-only guard', async () => {
    const patchCalls = []
    const navigated = []
    const makeTimelinePayload = (canWrite) => ({
      mode: 'timeline',
      view: 'timeline',
      group_by: 'owner',
      filters: { product: null, segment: null, owner: null, lifecycle: 'active' },
      items: [
        {
          id: 'epic-a',
          layer: 'Object',
          title: 'Canary Pipeline',
          kind_label: 'Goal',
          canonical_kind: 'core:goal',
          status: 'live',
          measurement_status: 'met',
          owners: [{ id: 'team-plat', title: 'Platform Team' }],
          parent_groups: [{ id: 'team-plat', title: 'Platform Team', kind_label: 'Team', is_agent: false }],
          work_progress: { done: 2, active: 2, draft: 0, total: 4 },
          schedule: {
            valid_from: '2027-01-05',
            valid_to: '2027-02-15',
            own_valid_from: '2027-01-05',
            own_valid_to: '2027-02-15',
            source: 'explicit',
            is_scheduled: true,
            planning_cycle: { id: 'cyc-q1', title: 'Q1 2027', valid_from: '2027-01-01', valid_to: '2027-03-31' },
            drift_advisory: null,
          },
        },
        {
          id: 'epic-b',
          layer: 'Object',
          title: 'Rollout Cutover',
          kind_label: 'Epic',
          status: 'live',
          owners: [{ id: 'team-plat', title: 'Platform Team' }],
          parent_groups: [{ id: 'team-plat', title: 'Platform Team', kind_label: 'Team', is_agent: false }],
          work_progress: { done: 0, active: 1, draft: 0, total: 1 },
          schedule: {
            valid_from: '2027-02-16',
            valid_to: '2027-04-20',
            own_valid_from: '2027-02-16',
            own_valid_to: '2027-04-20',
            source: 'explicit',
            is_scheduled: true,
            planning_cycle: { id: 'cyc-q1', title: 'Q1 2027', valid_from: '2027-01-01', valid_to: '2027-03-31' },
            drift_advisory: { code: 'outside_planning_cycle', advisory: true, message: "Override window ends after planning cycle 'Q1 2027' (2027-03-31)." },
          },
        },
      ],
      total_scheduled: 2,
      unscheduled: {
        label: 'Unscheduled / No target date',
        collapsed_by_default: true,
        items: [
          {
            id: 'wi-unsched',
            layer: 'Object',
            title: 'Backfill audit logs',
            kind_label: 'Work item',
            status: 'live',
            owners: [],
            work_progress: { done: 0, active: 0, draft: 0, total: 0 },
            schedule: { valid_from: null, valid_to: null, source: 'unscheduled', is_scheduled: false, planning_cycle: null, drift_advisory: null },
          },
        ],
        total_count: 1,
        has_more: false,
      },
      planning_cycles: [{ id: 'cyc-q1', title: 'Q1 2027', valid_from: '2027-01-01', valid_to: '2027-03-31' }],
      dependencies: [{ from_id: 'epic-a', to_id: 'epic-b', blocker_id: 'epic-a', blocked_id: 'epic-b', predicate: 'blocks', display_label: 'Blocks' }],
      capabilities: { can_write: canWrite },
    })

    const makeFetch = (canWrite) => vi.fn(async (url, init = {}) => {
      const s = String(url)
      if (init.method === 'PATCH' && s.includes('/sense-making/entities/wi-unsched')) {
        patchCalls.push(JSON.parse(init.body))
        return jsonResponse({ entity: { id: 'wi-unsched', title: 'Backfill audit logs' } })
      }
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], edges: [], capabilities: { can_write: canWrite } })
      if (s.includes('/sense-making/decisions?')) return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: canWrite } })
      if (s.includes('/sense-making/work?') && s.includes('view=timeline')) {
        return jsonResponse(makeTimelinePayload(canWrite))
      }
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      return jsonResponse({}, 404)
    })

    const { unmount } = render(
      <MapView
        orgId="org-timeline-17153"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'work', id: null, graphId: null, view: 'timeline', groupBy: 'owner' }}
        fetchImpl={makeFetch(true)}
        onNavigateHash={(h) => navigated.push(h)}
      />,
    )

    // Cycle band, bars, SVG arrow, drift advisory, #7860 D5 separation, collapsed tray
    await waitFor(() => expect(screen.getByRole('region', { name: 'Schedule timeline' })).toBeTruthy())
    expect(screen.getByText(/Q1 2027 · Jan 1 – Mar 31/)).toBeTruthy()
    expect(document.querySelector('[data-dep-edge="epic-a->epic-b"]')).toBeTruthy()
    expect(screen.getByText('Outside cycle')).toBeTruthy()
    expect(screen.getByText('2/4 done')).toBeTruthy()
    expect(screen.getByText('On target')).toBeTruthy()
    const trayBtn = screen.getByRole('button', { name: /Unscheduled \/ No target date \(1\)/i })
    expect(trayBtn.getAttribute('aria-expanded')).toBe('false')

    // Expand tray and assign real dates -> fires PATCH /api/v1/sense-making/entities/wi-unsched
    fireEvent.click(trayBtn)
    fireEvent.click(await screen.findByRole('button', { name: 'Set dates' }))
    fireEvent.change(screen.getByLabelText('Start date'), { target: { value: '2027-02-01' } })
    fireEvent.change(screen.getByLabelText('Target / end date'), { target: { value: '2027-02-20' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save dates' }))
    await waitFor(() => expect(patchCalls.length).toBe(1))
    expect(patchCalls[0]).toEqual({ validFrom: '2027-02-01', validTo: '2027-02-20', layer: 'Object' })

    // Read-only viewer hides Set dates control
    unmount()
    render(
      <MapView
        orgId="org-timeline-ro-17153"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'work', id: null, graphId: null, view: 'timeline', groupBy: 'owner' }}
        fetchImpl={makeFetch(false)}
      />,
    )
    await waitFor(() => expect(screen.getByRole('region', { name: 'Schedule timeline' })).toBeTruthy())
    expect(screen.getByText(/Read-only view/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /Unscheduled \/ No target date \(1\)/i }))
    await waitFor(() => expect(screen.getByText('Backfill audit logs')).toBeTruthy())
    expect(screen.queryByRole('button', { name: 'Set dates' })).toBeNull()
  })

  test('disambiguates colliding Subject and Object IDs across selection and PATCH layer', async () => {
    const onPatchEntity = vi.fn(async () => ({}))
    const workData = {
      groups: [
        {
          id: 'collision',
          layer: 'Subject',
          title: 'Alice Owner',
          kind_label: 'Person',
          status: 'live',
          child_count: 1,
          has_children: true,
        },
      ],
      total_groups: 1,
      has_more: false,
      unlinked: {
        label: 'Unassigned / No owner',
        collapsed_by_default: true,
        items: [
          {
            id: 'collision',
            layer: 'Object',
            title: 'Collision Initiative',
            kind_label: 'Initiative',
            status: 'live',
            child_count: 0,
            has_children: false,
            schedule: {
              valid_from: '2027-01-10',
              valid_to: '2027-02-01',
              own_valid_from: '2027-01-10',
              own_valid_to: '2027-02-01',
              source: 'explicit',
              is_scheduled: true,
            },
          },
        ],
        total_count: 1,
        has_more: false,
      },
    }

    render(
      <WorkCascadeView
        workData={workData}
        groupBy="owner"
        canWrite={true}
        onPatchEntity={onPatchEntity}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: /Unassigned \/ No owner \(1\)/i }))
    const objRow = (await screen.findByText('Collision Initiative')).closest('tr')
    const subjRow = screen.getByText('Alice Owner').closest('tr')
    fireEvent.click(objRow)
    expect(objRow.getAttribute('aria-selected')).toBe('true')
    expect(subjRow.getAttribute('aria-selected')).toBe('false')

    fireEvent.click(screen.getByRole('button', { name: 'Edit dates' }))
    fireEvent.change(screen.getByLabelText('Target / end date'), { target: { value: '2027-03-05' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save dates' }))
    await waitFor(() => expect(onPatchEntity).toHaveBeenCalledTimes(1))
    expect(onPatchEntity).toHaveBeenCalledWith('collision', { validTo: '2027-03-05', layer: 'Object' })
  })

  test('schedule editor tracks dirty fields, preserves raw timestamps, and avoids materializing inherited bounds', async () => {
    const onPatchEntity = vi.fn(async () => ({}))
    const workData = {
      mode: 'timeline',
      view: 'timeline',
      group_by: 'goal',
      items: [
        {
          id: 'item-ts',
          layer: 'Object',
          title: 'Timestamped Task',
          kind_label: 'Work item',
          status: 'live',
          schedule: {
            valid_from: '2027-01-10T14:30:00Z',
            valid_to: '2027-02-01',
            own_valid_from: '2027-01-10T14:30:00Z',
            own_valid_to: '2027-02-01',
            source: 'explicit',
            is_scheduled: true,
          },
        },
        {
          id: 'item-inh',
          layer: 'Object',
          title: 'Inherited Task',
          kind_label: 'Work item',
          status: 'live',
          schedule: {
            valid_from: '2027-01-01',
            valid_to: '2027-03-31',
            own_valid_from: null,
            own_valid_to: null,
            source: 'cycle_inherited',
            is_scheduled: true,
            planning_cycle: { id: 'cyc-q1', title: 'Q1 2027', valid_from: '2027-01-01', valid_to: '2027-03-31' },
          },
        },
      ],
      total_scheduled: 2,
      unscheduled: { label: 'Unscheduled / No target date', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
      planning_cycles: [{ id: 'cyc-q1', title: 'Q1 2027', valid_from: '2027-01-01', valid_to: '2027-03-31' }],
      dependencies: [],
    }

    render(
      <WorkTimelineView
        workData={workData}
        groupBy="goal"
        canWrite={true}
        onPatchEntity={onPatchEntity}
      />,
    )

    // Editing only validTo on a timestamped item omits validFrom from PATCH
    fireEvent.click(screen.getAllByRole('button', { name: /Timestamped Task/i })[0])
    fireEvent.click(screen.getByRole('button', { name: 'Edit dates' }))
    fireEvent.change(screen.getByLabelText('Target / end date'), { target: { value: '2027-02-15' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save dates' }))
    await waitFor(() => expect(onPatchEntity).toHaveBeenCalledTimes(1))
    expect(onPatchEntity).toHaveBeenNthCalledWith(1, 'item-ts', { validTo: '2027-02-15', layer: 'Object' })

    // Editing only validTo on a cycle-inherited item shows hint, hides Clear dates, and omits validFrom
    fireEvent.click(screen.getAllByRole('button', { name: /Inherited Task/i })[0])
    fireEvent.click(screen.getByRole('button', { name: 'Edit dates' }))
    expect(screen.getByText(/Inherited from Q1 2027/i)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Clear dates' })).toBeNull()
    expect(screen.getByLabelText('Start date').value).toBe('')
    expect(screen.getByLabelText('Target / end date').value).toBe('')
    fireEvent.change(screen.getByLabelText('Target / end date'), { target: { value: '2027-04-20' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save dates' }))
    await waitFor(() => expect(onPatchEntity).toHaveBeenCalledTimes(2))
    expect(onPatchEntity).toHaveBeenNthCalledWith(2, 'item-inh', { validTo: '2027-04-20', layer: 'Object' })
  })

  test('timeline pagination merges and deduplicates dependencies across scheduled and unscheduled pages', async () => {
    const itemA = {
      id: 'item-a', layer: 'Object', title: 'Alpha Step', kind_label: 'Work item', status: 'live',
      schedule: { valid_from: '2027-01-05', valid_to: '2027-01-20', source: 'explicit', is_scheduled: true },
    }
    const itemB = {
      id: 'item-b', layer: 'Object', title: 'Beta Step', kind_label: 'Work item', status: 'live',
      schedule: { valid_from: '2027-02-05', valid_to: '2027-02-20', source: 'explicit', is_scheduled: true },
    }
    const itemC = {
      id: 'item-c', layer: 'Object', title: 'Gamma Step', kind_label: 'Work item', status: 'live',
      schedule: { valid_from: '2027-03-05', valid_to: '2027-03-20', source: 'explicit', is_scheduled: true },
    }
    const unsched1 = {
      id: 'un-1', layer: 'Object', title: 'Unsched One', kind_label: 'Work item', status: 'live',
      schedule: { valid_from: null, valid_to: null, source: 'unscheduled', is_scheduled: false },
    }
    const unsched2 = {
      id: 'un-2', layer: 'Object', title: 'Unsched Two', kind_label: 'Work item', status: 'live',
      schedule: { valid_from: null, valid_to: null, source: 'unscheduled', is_scheduled: false },
    }
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions?')) return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/work?') && s.includes('view=timeline')) {
        if (s.includes('unlinked_offset=1')) {
          return jsonResponse({
            mode: 'timeline', view: 'timeline', group_by: 'goal',
            items: [itemA], total_scheduled: 3, has_more: false,
            unscheduled: { label: 'Unscheduled / No target date', collapsed_by_default: true, items: [unsched2], total_count: 2, has_more: false },
            planning_cycles: [],
            dependencies: [{ blocker_id: 'un-1', blocked_id: 'un-2', predicate: 'blocks', display_label: 'Blocks' }],
            capabilities: { can_write: true },
          })
        }
        if (s.includes('offset=2')) {
          return jsonResponse({
            mode: 'timeline', view: 'timeline', group_by: 'goal',
            items: [itemC], total_scheduled: 3, has_more: false,
            unscheduled: { label: 'Unscheduled / No target date', collapsed_by_default: true, items: [unsched1], total_count: 2, has_more: true },
            planning_cycles: [],
            dependencies: [{ blocker_id: 'item-b', blocked_id: 'item-c', predicate: 'blocks', display_label: 'Blocks' }],
            capabilities: { can_write: true },
          })
        }
        return jsonResponse({
          mode: 'timeline', view: 'timeline', group_by: 'goal',
          items: [itemA, itemB], total_scheduled: 3, has_more: true,
          unscheduled: { label: 'Unscheduled / No target date', collapsed_by_default: true, items: [unsched1], total_count: 2, has_more: true },
          planning_cycles: [],
          dependencies: [{ blocker_id: 'item-a', blocked_id: 'item-b', predicate: 'blocks', display_label: 'Blocks' }],
          capabilities: { can_write: true },
        })
      }
      return jsonResponse({}, 404)
    })

    render(
      <MapView
        orgId="org-tl-paging-17153"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'work', id: null, graphId: null, view: 'timeline', groupBy: 'goal' }}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(document.querySelector('[data-dep-edge="item-a->item-b"]')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: /Load more scheduled \(1 remaining\)/i }))
    await waitFor(() => expect(document.querySelector('[data-dep-edge="item-b->item-c"]')).toBeTruthy())
    // Page 1 arrow is preserved after loading page 2
    expect(document.querySelector('[data-dep-edge="item-a->item-b"]')).toBeTruthy()

    // Unscheduled pagination merges dependencies cleanly and exposes peer chips once loaded
    fireEvent.click(screen.getByRole('button', { name: /Unscheduled \/ No target date \(2\)/i }))
    fireEvent.click(await screen.findByRole('button', { name: /Load more unscheduled \(1 remaining\)/i }))
    await waitFor(() => expect(screen.getByText('Unsched Two')).toBeTruthy())
    fireEvent.click(screen.getByText('Unsched One'))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Unsched Two' })).toBeTruthy())
  })

  test('WorkTimelineView scales SVG viewBox and dependency endpoints to measured track width', async () => {
    const origRO = globalThis.ResizeObserver
    const roCallbacks = []
    globalThis.ResizeObserver = class MockResizeObserver {
      constructor(cb) { this.cb = cb }
      observe(el) { roCallbacks.push({ cb: this.cb, el }) }
      disconnect() {}
    }
    const clientWidthSpy = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(function () {
      return this.classList?.contains('sm-timeline-track-col') ? 1080 : 0
    })

    try {
      const workData = {
        mode: 'timeline', view: 'timeline', group_by: 'goal',
        items: [
          {
            id: 'w-left', layer: 'Object', title: 'Left Task', kind_label: 'Work item', status: 'live',
            schedule: { valid_from: '2027-01-01', valid_to: '2027-01-31', source: 'explicit', is_scheduled: true },
          },
          {
            id: 'w-right', layer: 'Object', title: 'Right Task', kind_label: 'Work item', status: 'live',
            schedule: { valid_from: '2027-02-15', valid_to: '2027-03-15', source: 'explicit', is_scheduled: true },
          },
        ],
        total_scheduled: 2,
        unscheduled: { label: 'Unscheduled / No target date', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
        planning_cycles: [],
        dependencies: [{ blocker_id: 'w-left', blocked_id: 'w-right', predicate: 'blocks', display_label: 'Blocks' }],
      }

      render(<WorkTimelineView workData={workData} groupBy="goal" />)
      await waitFor(() => {
        const svg = document.querySelector('.sm-timeline-deps-svg')
        expect(svg?.getAttribute('viewBox')).toMatch(/^0 0 1080 /)
      })
      const pathD = document.querySelector('[data-dep-edge="w-left->w-right"]')?.getAttribute('d') || ''
      const match = /,\s*([0-9.]+)\s+[0-9.]+$/.exec(pathD)
      expect(match).toBeTruthy()
      expect(Number(match[1])).toBeGreaterThan(600)
    } finally {
      clientWidthSpy.mockRestore()
      globalThis.ResizeObserver = origRO
    }
  })

  test('renders all four #7860 D5 goal achievement badges independently of work progress', () => {
    const workData = {
      groups: [
        { id: 'g-met', layer: 'Object', title: 'Goal Met', kind_label: 'Goal', canonical_kind: 'core:goal', status: 'live', measurement_status: 'met', work_progress: { done: 1, active: 2, draft: 0, total: 3 } },
        { id: 'g-unmet', layer: 'Object', title: 'Goal Unmet', kind_label: 'Goal', canonical_kind: 'core:goal', status: 'live', measurement_status: 'unmet', work_progress: { done: 3, active: 0, draft: 0, total: 3 } },
        { id: 'g-unk', layer: 'Object', title: 'Goal Pending', kind_label: 'Goal', canonical_kind: 'core:goal', status: 'live', measurement_status: 'unknown', work_progress: { done: 2, active: 2, draft: 0, total: 4 } },
        { id: 'g-none', layer: 'Object', title: 'Goal Unset', kind_label: 'Goal', canonical_kind: 'core:goal', status: 'live', measurement_status: 'no_target', work_progress: { done: 0, active: 1, draft: 0, total: 1 } },
      ],
      total_groups: 4,
      has_more: false,
      unlinked: { label: 'Not linked to any Goal', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
    }

    render(<WorkCascadeView workData={workData} groupBy="goal" />)
    expect(screen.getByText('On target')).toBeTruthy()
    expect(screen.getByText('Off target')).toBeTruthy()
    expect(screen.getByText('Pending reading')).toBeTruthy()
    expect(screen.getByText('No target yet')).toBeTruthy()
    expect(screen.getByText('2/4 done')).toBeTruthy()
    expect(screen.getByText('3/3 done')).toBeTruthy()
  })

  test('external work route navigation without group_by resets grouping back to Goal', async () => {
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      if (s.includes('/sense-making/goals?')) return jsonResponse({ goals: [], edges: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions?')) return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: true } })
      if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
      if (s.includes('/sense-making/work?')) {
        return jsonResponse({
          mode: 'roots', view: 'cascade', group_by: s.includes('group_by=owner') ? 'owner' : 'goal',
          groups: [], total_groups: 0, has_more: false,
          unlinked: { label: 'Unlinked', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
          capabilities: { can_write: true },
        })
      }
      return jsonResponse({}, 404)
    })

    const { rerender } = render(
      <MapView
        orgId="org-route-back-17153"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'work', id: null, graphId: null, view: 'cascade', groupBy: 'owner' }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Group by Role / Owner' }).getAttribute('aria-pressed')).toBe('true'),
    )

    // Back navigation to canonical #/map/work (omitted group_by) resets to 'goal'
    rerender(
      <MapView
        orgId="org-route-back-17153"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'work', id: null, graphId: null, view: 'cascade', groupBy: null }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Group by Goal' }).getAttribute('aria-pressed')).toBe('true'),
    )
    expect(screen.getByRole('button', { name: 'Group by Role / Owner' }).getAttribute('aria-pressed')).toBe('false')
  })

  test('downgrading canWrite closes open Rename and Schedule editors in Cascade and Timeline views', async () => {
    const onPatchEntity = vi.fn(async () => ({}))
    const cascadeData = {
      groups: [
        {
          id: 'g-1', layer: 'Object', title: 'Alpha Goal', kind_label: 'Goal', status: 'live',
          schedule: { valid_from: '2027-01-01', valid_to: '2027-02-01', own_valid_from: '2027-01-01', own_valid_to: '2027-02-01', source: 'explicit', is_scheduled: true },
        },
      ],
      total_groups: 1,
      has_more: false,
      unlinked: { label: 'Not linked', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
    }
    const { rerender: rerenderCascade } = render(
      <WorkCascadeView workData={cascadeData} groupBy="goal" canWrite={true} onPatchEntity={onPatchEntity} />,
    )
    fireEvent.click(screen.getByText('Alpha Goal'))
    fireEvent.click(screen.getByRole('button', { name: 'Rename' }))
    fireEvent.click(screen.getByRole('button', { name: 'Edit dates' }))
    expect(screen.getByLabelText('Edit work item title')).toBeTruthy()
    expect(screen.getByLabelText('Start date')).toBeTruthy()

    rerenderCascade(
      <WorkCascadeView workData={cascadeData} groupBy="goal" canWrite={false} onPatchEntity={onPatchEntity} />,
    )
    await waitFor(() => {
      expect(screen.queryByLabelText('Edit work item title')).toBeNull()
      expect(screen.queryByRole('button', { name: 'Save' })).toBeNull()
      expect(screen.queryByLabelText('Start date')).toBeNull()
    })
    cleanup()

    const tlData = {
      mode: 'timeline', view: 'timeline', group_by: 'goal',
      items: [
        {
          id: 't-1', layer: 'Object', title: 'Timeline Task', kind_label: 'Work item', status: 'live',
          schedule: { valid_from: '2027-01-01', valid_to: '2027-02-01', own_valid_from: '2027-01-01', own_valid_to: '2027-02-01', source: 'explicit', is_scheduled: true },
        },
      ],
      total_scheduled: 1,
      unscheduled: { label: 'Unscheduled / No target date', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
      planning_cycles: [],
      dependencies: [],
    }
    const { rerender: rerenderTl } = render(
      <WorkTimelineView workData={tlData} groupBy="goal" canWrite={true} onPatchEntity={onPatchEntity} />,
    )
    fireEvent.click(screen.getAllByRole('button', { name: /Timeline Task/i })[0])
    fireEvent.click(screen.getByRole('button', { name: 'Rename' }))
    fireEvent.click(screen.getByRole('button', { name: 'Edit dates' }))
    expect(screen.getByLabelText('Edit work item title')).toBeTruthy()
    expect(screen.getByLabelText('Start date')).toBeTruthy()

    rerenderTl(
      <WorkTimelineView workData={tlData} groupBy="goal" canWrite={false} onPatchEntity={onPatchEntity} />,
    )
    await waitFor(() => {
      expect(screen.queryByLabelText('Edit work item title')).toBeNull()
      expect(screen.queryByRole('button', { name: 'Save' })).toBeNull()
      expect(screen.queryByLabelText('Start date')).toBeNull()
    })
  })

  test('R2 P1-1: stale schedule write completion after switching graphs or orgs does not restore old rows or write controls', async () => {
    let resolvePatch
    const patchDeferred = new Promise((resolve) => { resolvePatch = resolve })
    const makeFetchFor = (rowsByGraph, canWriteByGraph) =>
      vi.fn(async (url, init = {}) => {
        const u = String(url)
        const method = (init?.method || 'GET').toUpperCase()
        const parsed = new URL(u, 'http://localhost')
        const gParam = parsed.searchParams.get('graph_id') || 'g-a'
        if (method === 'PATCH' && u.includes('/sense-making/entities/item-a')) {
          return patchDeferred
        }
        if (u.includes('/sense-making/goals')) {
          return { ok: true, status: 200, json: async () => ({ goals: [], edges: [], capabilities: { can_write: Boolean(canWriteByGraph[gParam]) } }) }
        }
        if (u.includes('/sense-making/decisions')) {
          return { ok: true, status: 200, json: async () => ({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: Boolean(canWriteByGraph[gParam]) } }) }
        }
        if (u.includes('/sense-making/indicators/feeds')) {
          return { ok: true, status: 200, json: async () => ({ connected: [], catalog: [] }) }
        }
        if (u.includes('/sense-making/model/blueprint')) {
          return { ok: true, status: 200, json: async () => ({ kinds: [], capabilities: { can_write: Boolean(canWriteByGraph[gParam]) } }) }
        }
        if (u.includes('/sense-making/focus-options')) {
          return { ok: true, status: 200, json: async () => ({ products: [], segments: [], owners: [] }) }
        }
        if (u.includes('/sense-making/drift')) {
          return { ok: true, status: 200, json: async () => ({ items: [], total: 0 }) }
        }
        if (u.includes('/sense-making/clarify')) {
          return { ok: true, status: 200, json: async () => ({ items: [], count: 0, total_open: 0 }) }
        }
        if (u.includes('/sense-making/work')) {
          const items = rowsByGraph[gParam] || []
          return {
            ok: true,
            status: 200,
            json: async () => ({
              mode: 'timeline',
              view: 'timeline',
              group_by: 'goal',
              items,
              total_scheduled: items.length,
              has_more: false,
              unscheduled: { label: 'Unscheduled / No target date', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
              planning_cycles: [],
              dependencies: [],
              capabilities: { can_write: Boolean(canWriteByGraph[gParam]) },
            }),
          }
        }
        return { ok: true, status: 200, json: async () => ({}) }
      })

    const graphItems = {
      'g-a': [{
        id: 'item-a', layer: 'Object', title: 'Graph A Task', kind_label: 'Work item', status: 'live',
        schedule: { valid_from: '2027-01-05', valid_to: '2027-01-20', own_valid_from: '2027-01-05', own_valid_to: '2027-01-20', source: 'explicit', is_scheduled: true },
      }],
      'g-b': [{
        id: 'item-b', layer: 'Object', title: 'Graph B Readonly Task', kind_label: 'Work item', status: 'live',
        schedule: { valid_from: '2027-02-05', valid_to: '2027-02-20', own_valid_from: '2027-02-05', own_valid_to: '2027-02-20', source: 'explicit', is_scheduled: true },
      }],
    }
    const fetchMock = makeFetchFor(graphItems, { 'g-a': true, 'g-b': false })
    const { rerender } = render(
      <MapView
        orgId="org-r2-1"
        graphs={[
          { graph_id: 'g-a', name: 'Graph A', is_default: true },
          { graph_id: 'g-b', name: 'Graph B', is_default: false },
        ]}
        initialRoute={{ kind: 'work', id: null, graphId: 'g-a', view: 'timeline', groupBy: 'goal' }}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getAllByRole('button', { name: /Graph A Task/i }).length).toBeGreaterThan(0))
    fireEvent.click(screen.getAllByRole('button', { name: /Graph A Task/i })[0])
    fireEvent.click(screen.getByRole('button', { name: 'Edit dates' }))
    fireEvent.change(screen.getByLabelText('Target / end date'), { target: { value: '2027-01-25' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save dates' }))

    // Switch to read-only graph B while PATCH for graph A is still in flight
    rerender(
      <MapView
        orgId="org-r2-1"
        graphs={[
          { graph_id: 'g-a', name: 'Graph A', is_default: true },
          { graph_id: 'g-b', name: 'Graph B', is_default: false },
        ]}
        initialRoute={{ kind: 'work', id: null, graphId: 'g-b', view: 'timeline', groupBy: 'goal' }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getAllByRole('button', { name: /Graph B Readonly Task/i }).length).toBeGreaterThan(0))
    expect(screen.getByText(/Read-only view/i)).toBeTruthy()

    // Now resolve the stale PATCH from graph A
    resolvePatch({ ok: true, status: 200, json: async () => ({ entity: { id: 'item-a' } }) })
    await new Promise((r) => setTimeout(r, 40))

    expect(screen.getAllByRole('button', { name: /Graph B Readonly Task/i }).length).toBeGreaterThan(0)
    expect(screen.queryByText('Graph A Task')).toBeNull()
    expect(screen.getByText(/Read-only view/i)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Edit dates' })).toBeNull()
  })

  test('R2 P2-6 & P2-8: selecting an item loaded on timeline page 2 preserves loaded rows and dependency arrow, and Goal lanes show achievement badges', async () => {
    const itemA = {
      id: 'item-1', layer: 'Object', title: 'Step A', kind_label: 'Work item', status: 'live',
      parent_groups: [{ id: 'g-1', title: 'Growth Goal', kind_label: 'Goal', measurement_status: 'met' }],
      schedule: { valid_from: '2027-01-01', valid_to: '2027-01-10', source: 'explicit', is_scheduled: true },
    }
    const itemB = {
      id: 'item-2', layer: 'Object', title: 'Step B', kind_label: 'Work item', status: 'live',
      parent_groups: [{ id: 'g-1', title: 'Growth Goal', kind_label: 'Goal', measurement_status: 'met' }],
      schedule: { valid_from: '2027-01-12', valid_to: '2027-01-20', source: 'explicit', is_scheduled: true },
    }
    const itemC = {
      id: 'item-3', layer: 'Object', title: 'Step C', kind_label: 'Work item', status: 'live',
      parent_groups: [{ id: 'g-1', title: 'Growth Goal', kind_label: 'Goal', measurement_status: 'met' }],
      schedule: { valid_from: '2027-01-22', valid_to: '2027-01-30', source: 'explicit', is_scheduled: true },
    }
    const workCalls = []
    const fetchMock = vi.fn(async (url) => {
      const u = String(url)
      if (u.includes('/sense-making/goals')) return { ok: true, status: 200, json: async () => ({ goals: [], edges: [], capabilities: { can_write: false } }) }
      if (u.includes('/sense-making/decisions')) return { ok: true, status: 200, json: async () => ({ decisions: [], structured_count: 0, logged_notes_count: 0 }) }
      if (u.includes('/sense-making/indicators/feeds')) return { ok: true, status: 200, json: async () => ({ connected: [], catalog: [] }) }
      if (u.includes('/sense-making/model/blueprint')) return { ok: true, status: 200, json: async () => ({ kinds: [] }) }
      if (u.includes('/sense-making/focus-options')) return { ok: true, status: 200, json: async () => ({ products: [], segments: [], owners: [] }) }
      if (u.includes('/sense-making/drift')) return { ok: true, status: 200, json: async () => ({ items: [], total: 0 }) }
      if (u.includes('/sense-making/clarify')) return { ok: true, status: 200, json: async () => ({ items: [], count: 0, total_open: 0 }) }
      if (u.includes('/sense-making/work')) {
        const parsed = new URL(u, 'http://localhost')
        const offset = Number(parsed.searchParams.get('offset') || 0)
        workCalls.push(offset)
        if (offset === 0) {
          return {
            ok: true, status: 200,
            json: async () => ({
              mode: 'timeline', view: 'timeline', group_by: 'goal',
              items: [itemA, itemB], total_scheduled: 3, has_more: true,
              unscheduled: { label: 'Unscheduled', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
              planning_cycles: [], dependencies: [], capabilities: { can_write: false },
            }),
          }
        }
        return {
          ok: true, status: 200,
          json: async () => ({
            mode: 'timeline', view: 'timeline', group_by: 'goal',
            items: [itemC], total_scheduled: 3, has_more: false,
            unscheduled: { label: 'Unscheduled', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
            planning_cycles: [],
            dependencies: [{ blocker_id: 'item-2', blocked_id: 'item-3', predicate: 'blocks', display_label: 'Blocks' }],
            capabilities: { can_write: false },
          }),
        }
      }
      return { ok: true, status: 200, json: async () => ({}) }
    })

    render(
      <MapView
        orgId="org-r2-page2"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'work', id: null, graphId: null, view: 'timeline', groupBy: 'goal' }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getAllByRole('button', { name: /Step A/i }).length).toBeGreaterThan(0))
    expect(screen.getByText('On target')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /Load more scheduled/i }))
    await waitFor(() => expect(document.querySelector('[data-dep-edge="item-2->item-3"]')).toBeTruthy())

    const callsBeforeSelect = workCalls.length
    fireEvent.click(screen.getAllByRole('button', { name: /Step C/i })[0])
    await waitFor(() => expect(screen.getByText('Step C', { selector: 'h3' })).toBeTruthy())
    expect(document.querySelector('[data-dep-edge="item-2->item-3"]')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /Load more scheduled/i })).toBeNull()
    expect(workCalls.length).toBe(callsBeforeSelect)
  })

  test('R2 P1-4 & P2-10: promote/retract forward layer, and invalid date input never becomes destructive clear', async () => {
    const onPatchEntity = vi.fn(async () => ({}))
    const onPromoteEntity = vi.fn(async () => ({}))
    const onRetractEntity = vi.fn(async () => ({}))
    const data = {
      groups: [
        {
          id: 'dup-id', layer: 'Object', title: 'Draft Object', kind_label: 'Work item', status: 'draft', is_draft: true,
          schedule: { valid_from: '2027-01-10', valid_to: '2027-01-20', own_valid_from: '2027-01-10', own_valid_to: '2027-01-20', source: 'explicit', is_scheduled: true },
        },
      ],
      total_groups: 1,
      has_more: false,
      unlinked: { label: 'Not linked', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
    }
    render(
      <WorkCascadeView
        workData={data}
        groupBy="goal"
        canWrite={true}
        onPatchEntity={onPatchEntity}
        onPromoteEntity={onPromoteEntity}
        onRetractEntity={onRetractEntity}
      />,
    )
    fireEvent.click(screen.getByText('Draft Object'))
    fireEvent.click(screen.getByRole('button', { name: 'Publish' }))
    await waitFor(() => expect(onPromoteEntity).toHaveBeenCalledWith('dup-id', { layer: 'Object' }))

    // Invalid date normalized to '' by jsdom/browser must NOT silently clear validFrom
    fireEvent.click(screen.getByRole('button', { name: 'Edit dates' }))
    fireEvent.change(screen.getByLabelText('Start date'), { target: { value: '2027-02-29' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save dates' }))
    expect(await screen.findByText(/Clear start/i, { selector: '[role="alert"]' })).toBeTruthy()
    expect(onPatchEntity).not.toHaveBeenCalled()

    // Explicit Clear start permits clearing validFrom cleanly
    fireEvent.click(screen.getByRole('button', { name: 'Clear start' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save dates' }))
    await waitFor(() => expect(onPatchEntity).toHaveBeenCalledWith('dup-id', { validFrom: '', layer: 'Object' }))

    fireEvent.click(screen.getByRole('button', { name: 'Retract' }))
    fireEvent.click(screen.getByRole('button', { name: 'Confirm retract' }))
    await waitFor(() => expect(onRetractEntity).toHaveBeenCalledWith('dup-id', { layer: 'Object' }))
  })

  test('R3 P2-1: late schedule write completion refreshes the latest grouping instead of restoring old grouping', async () => {
    let resolvePatch
    const patchDeferred = new Promise((resolve) => { resolvePatch = resolve })
    const groupRequests = []
    const fetchMock = vi.fn(async (url, init = {}) => {
      const u = String(url)
      const method = (init?.method || 'GET').toUpperCase()
      const parsed = new URL(u, 'http://localhost')
      if (method === 'PATCH' && u.includes('/sense-making/entities/item-g')) {
        return patchDeferred
      }
      if (u.includes('/sense-making/goals')) return { ok: true, status: 200, json: async () => ({ goals: [], edges: [], capabilities: { can_write: true } }) }
      if (u.includes('/sense-making/decisions')) return { ok: true, status: 200, json: async () => ({ decisions: [], structured_count: 0, logged_notes_count: 0 }) }
      if (u.includes('/sense-making/indicators/feeds')) return { ok: true, status: 200, json: async () => ({ connected: [], catalog: [] }) }
      if (u.includes('/sense-making/model/blueprint')) return { ok: true, status: 200, json: async () => ({ kinds: [] }) }
      if (u.includes('/sense-making/focus-options')) return { ok: true, status: 200, json: async () => ({ products: [], segments: [], owners: [] }) }
      if (u.includes('/sense-making/drift')) return { ok: true, status: 200, json: async () => ({ items: [], total: 0 }) }
      if (u.includes('/sense-making/clarify')) return { ok: true, status: 200, json: async () => ({ items: [], count: 0, total_open: 0 }) }
      if (u.includes('/sense-making/work')) {
        const gb = parsed.searchParams.get('group_by') || 'goal'
        if (!parsed.searchParams.get('parent_id')) {
          groupRequests.push(gb)
        }
        const items = gb === 'owner'
          ? [{
              id: 'item-o', layer: 'Object', title: 'Owner Grouped Task', kind_label: 'Work item', status: 'live',
              parent_groups: [{ id: 'own-1', title: 'Alice Owner', kind_label: 'Owner' }],
              schedule: { valid_from: '2027-02-01', valid_to: '2027-02-15', own_valid_from: '2027-02-01', own_valid_to: '2027-02-15', source: 'explicit', is_scheduled: true },
            }]
          : [{
              id: 'item-g', layer: 'Object', title: 'Goal Grouped Task', kind_label: 'Work item', status: 'live',
              parent_groups: [{ id: 'goal-1', title: 'Main Goal', kind_label: 'Goal' }],
              schedule: { valid_from: '2027-01-05', valid_to: '2027-01-20', own_valid_from: '2027-01-05', own_valid_to: '2027-01-20', source: 'explicit', is_scheduled: true },
            }]
        return {
          ok: true, status: 200,
          json: async () => ({
            mode: 'timeline', view: 'timeline', group_by: gb,
            items, total_scheduled: items.length, has_more: false,
            unscheduled: { label: 'Unscheduled', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
            planning_cycles: [], dependencies: [], capabilities: { can_write: true },
          }),
        }
      }
      return { ok: true, status: 200, json: async () => ({}) }
    })

    render(
      <MapView
        orgId="org-r3-grouping"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'work', id: null, graphId: null, view: 'timeline', groupBy: 'goal' }}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getAllByRole('button', { name: /Goal Grouped Task/i }).length).toBeGreaterThan(0))
    fireEvent.click(screen.getAllByRole('button', { name: /Goal Grouped Task/i })[0])
    fireEvent.click(screen.getByRole('button', { name: 'Edit dates' }))
    fireEvent.change(screen.getByLabelText('Target / end date'), { target: { value: '2027-01-28' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save dates' }))

    // Switch grouping to Owner while PATCH is in flight
    fireEvent.click(screen.getByRole('button', { name: 'Group by Role / Owner' }))
    await waitFor(() => expect(screen.getAllByRole('button', { name: /Owner Grouped Task/i }).length).toBeGreaterThan(0))

    // Resolve the original PATCH — must reload 'owner', never revert to 'goal'
    resolvePatch({ ok: true, status: 200, json: async () => ({ entity: { id: 'item-g' } }) })
    await waitFor(() => expect(groupRequests.length).toBeGreaterThanOrEqual(3))

    expect(groupRequests).toEqual(['goal', 'owner', 'owner'])
    expect(screen.getByRole('button', { name: 'Group by Role / Owner' }).getAttribute('aria-pressed')).toBe('true')
    expect(screen.getAllByRole('button', { name: /Owner Grouped Task/i }).length).toBeGreaterThan(0)
    expect(screen.queryByText('Goal Grouped Task')).toBeNull()
  })

  test('R3 P1-2: partial input after Clear start revokes clear intent and blocks destructive clear in both Cascade and Timeline', async () => {
    const onPatchEntity = vi.fn(async () => ({}))
    const item = {
      id: 'item-cbi', layer: 'Object', title: 'Clear Guard Item', kind_label: 'Work item', status: 'live',
      schedule: { valid_from: '2027-01-10', valid_to: '2027-01-20', own_valid_from: '2027-01-10', own_valid_to: '2027-01-20', source: 'explicit', is_scheduled: true },
    }
    const cascadeData = {
      groups: [item], total_groups: 1, has_more: false,
      unlinked: { label: 'Not linked', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
    }
    const timelineData = {
      mode: 'timeline', view: 'timeline', group_by: 'goal', items: [item], total_scheduled: 1, has_more: false,
      unscheduled: { label: 'Unscheduled', collapsed_by_default: true, items: [], total_count: 0, has_more: false },
      planning_cycles: [], dependencies: [],
    }
    for (const [label, el] of [
      ['Cascade', <WorkCascadeView key="c" workData={cascadeData} groupBy="goal" canWrite={true} onPatchEntity={onPatchEntity} />],
      ['Timeline', <WorkTimelineView key="t" workData={timelineData} groupBy="goal" canWrite={true} onPatchEntity={onPatchEntity} />],
    ]) {
      render(el)
      fireEvent.click(screen.getAllByText(/Clear Guard Item/i)[0])
      fireEvent.click(screen.getByRole('button', { name: 'Edit dates' }))
      fireEvent.click(screen.getByRole('button', { name: 'Clear start' }))
      const startInput = screen.getByLabelText('Start date')
      Object.defineProperty(startInput, 'validity', { configurable: true, get: () => ({ badInput: true }) })
      fireEvent.input(startInput)
      fireEvent.click(screen.getByRole('button', { name: 'Save dates' }))
      expect(await screen.findByText(/Enter a valid start date/i, { selector: '[role="alert"]' }), label).toBeTruthy()
      expect(onPatchEntity, label).not.toHaveBeenCalled()
      cleanup()
    }
  })

  test('#17585 Round 7 P1/P2: Knowledge → Sources stays visible after async map loads (1-goal & logged-notes) and Copy link emits #/map/sources', async () => {
    const writeText = vi.fn(async () => {})
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    })

    const fixtures = [
      {
        label: 'single-goal graph',
        goals: [{ id: 'g-1', title: 'Primary Goal', status: 'live', goal_state: 'active' }],
        decisions: [],
      },
      {
        label: 'logged-notes-only graph',
        goals: [],
        decisions: [{ decision_id: 'd-note-1', id: 'd-note-1', title: 'Logged note', status: 'logged', structured: false }],
      },
    ]

    for (const fx of fixtures) {
      clearWorkspaceApiCache()
      writeText.mockClear()
      let resolveGoals
      const goalsLoaded = new Promise((r) => { resolveGoals = r })
      const fetchMock = vi.fn(async (url) => {
        const s = String(url)
        if (s.includes('/sense-making/goals?')) {
          resolveGoals()
          return jsonResponse({ goals: fx.goals, capabilities: { can_write: true } })
        }
        if (s.includes('/sense-making/decisions?')) {
          return jsonResponse({
            decisions: fx.decisions,
            logged_notes_count: fx.decisions.length,
            capabilities: { can_write: true },
          })
        }
        if (s.includes('/sense-making/indicators/feeds?')) {
          return jsonResponse({ connected: [], catalog: [] })
        }
        if (s.includes('/sense-making/goals/g-1')) {
          return jsonResponse({
            root: { id: 'g-1', title: 'Primary Goal', kind_label: 'Goal', status: 'live' },
            indicators: [], targets: [], nodes: [], edges: [],
            related_neighbors: [], parent_contexts: [], related_decisions: [], topics: [],
            capabilities: { can_write: true },
          })
        }
        return jsonResponse({}, 404)
      })

      render(
        <MapView
          orgId="org-sources"
          graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
          initialRoute={{ kind: 'sources', id: null }}
          fetchImpl={fetchMock}
          sourcesProps={{
            state: { session_recording: true, capture_extract: true },
            sessions: [],
            sessionsOn: true,
            sessionsLoading: false,
            sessionsLoaded: true,
          }}
        />,
      )

      await goalsLoaded
      await waitFor(() => {
        const heading = document.getElementById('knowledge-captured-sessions-heading')
        expect(heading, fx.label).toBeTruthy()
        expect(heading.textContent.trim(), fx.label).toBe('Captured sessions')
        expect(heading.getAttribute('tabindex'), fx.label).toBe('-1')
      })
      // Ensure async load did NOT redirect away from Sources to goal detail or decision lens
      expect(screen.queryByRole('heading', { name: 'Primary Goal' }), fx.label).toBeNull()

      const copyBtn = screen.queryByRole('button', { name: /Copy link/i })
      if (copyBtn) {
        fireEvent.click(copyBtn)
        await waitFor(() => expect(writeText, fx.label).toHaveBeenCalled())
        expect(writeText.mock.calls[0][0], fx.label).toContain('#/map/sources')
      }
      cleanup()
    }
  })
})
