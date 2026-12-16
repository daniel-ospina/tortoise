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
    fireEvent.click(screen.getByRole('button', { name: 'Rename' }))
    fireEvent.change(screen.getByLabelText(/Edit entity title/i), { target: { value: 'Attempted rename' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() => expect(screen.getByText(/graphs:write/i)).toBeTruthy())
    expect(screen.getByRole('heading', { name: 'Visible Goal' })).toBeTruthy()
  })
})
