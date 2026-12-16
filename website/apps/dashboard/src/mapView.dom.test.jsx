import { useState } from 'react'
import { describe, test, expect, vi, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react'
import { MapView } from './MapView.jsx'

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

    await waitFor(() => expect(screen.getByText(/\+ Create your first Goal/i)).toBeTruthy())
    expect(fetchMock.mock.calls.every(([u]) => String(u).includes('org_id=org-alpha'))).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: /Connect Data sources/i }))
    expect(onOpenDataSources).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole('button', { name: /\+ Create your first Goal/i }))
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
    expect(screen.queryByText(/\+ Create your first Goal/i)).toBeNull()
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
    expect(goalCalls.length).toBeGreaterThan(0)
    expect(goalCalls.every((u) => u.includes('include_drafts=true'))).toBe(true)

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

    render(
      <MapView
        orgId="org-1"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        initialRoute={{ kind: 'goal', id: 'g-1', graphId: 'default' }}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('heading', { name: 'Visible Goal' })).toBeTruthy())
    fireEvent.click(screen.getByRole('region', { name: 'Focal goal' }))
    fireEvent.click(screen.getByRole('button', { name: 'Retract' }))
    fireEvent.click(screen.getByRole('button', { name: 'Confirm retract' }))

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
    expect(screen.queryByText(/Start mapping goals/i)).toBeNull()
    const decSelect = screen.getByLabelText('Decision selector')
    expect(decSelect.value).toBe('dec-only-1')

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

    expect(screen.getByText('Graph')).toBeTruthy()
    await waitFor(() => expect(screen.getByText(/No goals or decisions found in/i)).toBeTruthy())
    expect(screen.getByText(/Switch to another graph/i)).toBeTruthy()

    const graphSelect = screen.getByLabelText('Active graph')
    expect(graphSelect.options[0].text).toContain('Default')
    expect(graphSelect.options[1].text).toContain('Engineering')

    // Click the one-click switch button inside the empty card
    fireEvent.click(screen.getByRole('button', { name: 'Engineering' }))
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

    expect(screen.getByText(/Loading knowledge map for/i)).toBeTruthy()
    expect(screen.getByLabelText('Active graph').options[0].text.toLowerCase()).toContain('loading')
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
    expect(screen.getByText(/Loading knowledge map for/i)).toBeTruthy()

    releaseGoals()
    await waitFor(() => expect(screen.getByText(/No goals or decisions found in/i)).toBeTruthy())

    rerender(
      <MapView
        orgId="org-load"
        graphs={[]}
        graphsStatus="error"
        onRetryGraphs={onRetryGraphs}
        fetchImpl={fetchMock}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Retry graphs' }))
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
})
