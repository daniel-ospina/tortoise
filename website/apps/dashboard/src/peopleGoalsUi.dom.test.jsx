import { afterEach, describe, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MapView } from './MapView.jsx'
import { clearWorkspaceApiCache } from './workspaceApi.js'

afterEach(() => {
  cleanup()
  clearWorkspaceApiCache()
})

function jsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() {
      return body
    },
  }
}

function makeWorkBatch(prefix, total, offset = 0, limit = 5, status = 'in_progress') {
  const slice = []
  for (let i = offset; i < Math.min(total, offset + limit); i += 1) {
    slice.push({
      id: `${prefix}-${i + 1}`,
      title: `${prefix === 'open' ? 'Open task' : 'Closed task'} ${i + 1}`,
      status,
      kind_label: 'Task',
      owners: i === 0 ? [{ id: 'p-alice', title: 'Alice' }] : [],
    })
  }
  return {
    items: slice,
    total,
    limit,
    offset,
    has_more: offset + slice.length < total,
  }
}

function makePeopleOverviewPayload({ canWrite = true } = {}) {
  return {
    mode: 'overview',
    capabilities: { can_write: canWrite },
    people: [
      {
        id: 'p-alice',
        title: 'Alice',
        kind_label: 'Person',
        goal_count: 1,
        direct_work_count: 1,
        roles: [{ id: 'role-vp', title: 'VP Eng' }],
        teams: [{ id: 'team-plat', title: 'Platform' }],
        delegated_agents: [{ id: 'ag-1', title: 'Triage Bot' }],
      },
    ],
    unattached_agents: [{ id: 'ag-orphan', title: 'Orphan Bot' }],
    goals: [
      {
        id: 'g-1',
        title: 'Reliability 2027',
        kind_label: 'Goal',
        status: 'active',
        owners: [{ id: 'p-alice', title: 'Alice', predicate: 'ownedBy' }],
        open_work_count: 7,
        closed_work_count: 6,
      },
      {
        id: 'g-2',
        title: 'Orphan Goal',
        kind_label: 'Goal',
        status: 'active',
        owners: [],
        open_work_count: 1,
        closed_work_count: 0,
      },
    ],
    ownership_edges: [{ id: 'oe-1', from_id: 'p-alice', to_id: 'g-1', predicate: 'ownedBy' }],
    goal_edges: [{ id: 'ge-1', from_id: 'g-1', to_id: 'g-2', predicate: 'hasPart' }],
    unowned_goal_ids: ['g-2'],
    summary: { people_count: 1, goal_count: 2, unowned_goal_count: 1, delegated_agent_count: 1, unattached_agent_count: 1 },
  }
}

function makePeopleFocusPayload({ canWrite = true } = {}) {
  return {
    mode: 'focus',
    capabilities: { can_write: canWrite },
    person: {
      id: 'p-alice',
      title: 'Alice',
      kind_label: 'Person',
      goal_count: 1,
      direct_work_count: 1,
      delegated_agent_count: 1,
    },
    owned_goals: [
      {
        id: 'g-1',
        title: 'Reliability 2027',
        kind_label: 'Goal',
        status: 'active',
        owners: [{ id: 'p-alice', title: 'Alice', predicate: 'ownedBy' }],
        sub_goals: [{ id: 'g-sub', title: 'Zero P0s', kind_label: 'Goal', status: 'active' }],
        open_work_items: [{ id: 'open-1', title: 'Open task 1', status: 'in_progress' }],
        open_work_count: 7,
        closed_work_count: 6,
      },
    ],
    direct_work_items: { items: [{ id: 'dw-1', title: 'Audit SLOs', status: 'active' }], total: 1, limit: 5, offset: 0, has_more: false },
    delegated_agents: [
      { id: 'ag-1', title: 'Triage Bot', active_work_count: 1, active_work_items: [{ id: 'aw-1', title: 'Sort alerts', status: 'active' }] },
    ],
    related_people: { teams: [{ id: 'team-plat', title: 'Platform' }], roles: [{ id: 'role-vp', title: 'VP Eng' }], reports_to: [], reports: [] },
  }
}

function makeBaseFetch({ canWrite = true, onGoalWork = null } = {}) {
  const writes = []
  const fetchMock = vi.fn(async (url, init = {}) => {
    const s = String(url)
    const method = init.method || 'GET'
    const body = init.body ? JSON.parse(init.body) : null
    if (method !== 'GET') writes.push({ url: s, method, body })

    if (s.includes('/sense-making/goals?')) {
      return jsonResponse({
        goals: makePeopleOverviewPayload({ canWrite }).goals,
        edges: [{ id: 'ge-1', from_id: 'g-1', to_id: 'g-2', predicate: 'hasPart' }],
        capabilities: { can_write: canWrite },
      })
    }
    if (s.includes('/sense-making/decisions?')) {
      return jsonResponse({ decisions: [], structured_count: 0, logged_notes_count: 0, capabilities: { can_write: canWrite } })
    }
    if (s.includes('/sense-making/indicators/feeds?')) return jsonResponse({ connected: [], catalog: [] })
    if (s.includes('/sense-making/clarify?')) return jsonResponse({ items: [], count: 0, total_open: 0, capabilities: { can_write: canWrite } })
    if (s.includes('/sense-making/drift?')) return jsonResponse({ items: [], total: 0, capabilities: { can_write: canWrite } })
    if (s.includes('/sense-making/model/blueprint?')) return jsonResponse({ kinds: [], edges: [], total_entities: 0, capabilities: { can_write: canWrite } })
    if (s.includes('/sense-making/focus-options?')) return jsonResponse({ products: [], segments: [], owners: [], capabilities: { can_write: canWrite } })
    if (s.includes('/sense-making/people?')) {
      if (s.includes('person_id=p-alice')) return jsonResponse(makePeopleFocusPayload({ canWrite }))
      return jsonResponse(makePeopleOverviewPayload({ canWrite }))
    }
    if (s.includes('/sense-making/goals/') && s.includes('/work?')) {
      if (onGoalWork) return onGoalWork(s)
      const parsed = new URL(s, 'http://localhost')
      const openOffset = Number(parsed.searchParams.get('open_offset') || 0)
      const closedOffset = Number(parsed.searchParams.get('closed_offset') || 0)
      const openLimit = Number(parsed.searchParams.get('open_limit') || 5)
      const closedLimit = Number(parsed.searchParams.get('closed_limit') || 5)
      return jsonResponse({
        goal_id: 'g-1',
        goal: { id: 'g-1', title: 'Reliability 2027', kind_label: 'Goal', status: 'active' },
        owners: [{ id: 'p-alice', title: 'Alice', predicate: 'ownedBy' }],
        open: makeWorkBatch('open', 7, openOffset, openLimit, 'in_progress'),
        closed: makeWorkBatch('closed', 6, closedOffset, closedLimit, 'done'),
      })
    }
    if (s.includes('/sense-making/search?')) {
      return jsonResponse({ items: [{ id: 'p-bob', title: 'Bob', kind_label: 'Person', layer: 'Subject' }] })
    }
    if (method === 'PATCH' && s.includes('/sense-making/entities/')) {
      return jsonResponse({ ok: true, entity: { id: 'g-1', title: body?.name } })
    }
    if (method === 'POST' && (s.includes('/relations/link') || s.includes('/relations/unlink'))) {
      return jsonResponse({ ok: true, created: s.includes('/link'), deleted: s.includes('/unlink') ? 1 : 0 })
    }
    return jsonResponse({}, 404)
  })
  return { fetchMock, writes }
}

describe('People & Roles lens, Goal Mind Map org-chart, drill-down pagination & inline editors (#17152)', () => {
  test('People & Roles tab renders People → Goals Graph, nested AI agents, Unowned gap, unattached agents, and Person Focus Mind Map', async () => {
    const { fetchMock } = makeBaseFetch()
    const onNavigateHash = vi.fn()
    render(
      <MapView
        orgId="org-17152"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
      />,
    )

    // Switch to People & Roles tab
    await waitFor(() => expect(screen.getByRole('button', { name: 'People & Roles' })).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'People & Roles' }))

    await waitFor(() => expect(screen.getByText('People → Goals Graph')).toBeTruthy())
    expect(screen.getByText('🤖 Triage Bot')).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Unowned goals gap' })).toBeTruthy()
    expect(screen.getByRole('region', { name: 'Unattached AI agents' })).toBeTruthy()
    expect(screen.getByText(/Orphan Bot/)).toBeTruthy()

    // Click Alice card -> enters Person Focus Mind Map with ← Full graph button
    fireEvent.click(screen.getByRole('article', { name: 'Alice' }))
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())
    expect(screen.getByRole('button', { name: '← Full graph' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Audit SLOs' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Triage Bot' })).toBeTruthy()

    // Return to full overview graph
    fireEvent.click(screen.getByRole('button', { name: '← Full graph' }))
    await waitFor(() => expect(screen.getByText('People → Goals Graph')).toBeTruthy())
  })

  test('Goal click opens tethered drill-down with 5+Show more open/closed pagination, inline title & owner edits, and clickable Goal Mind Map owner pills', async () => {
    const { fetchMock, writes } = makeBaseFetch()
    render(
      <MapView
        orgId="org-17152-b"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    // Goal Mind Map shows inline owner pill & open/done count badge
    await waitFor(() => expect(screen.getByRole('button', { name: 'Goal Mind Map (2)' })).toBeTruthy())
    const g1Card = screen.getByRole('article', { name: 'Reliability 2027' })
    expect(within(g1Card).getByText('7 open · 6 done')).toBeTruthy()
    expect(within(g1Card).getByRole('button', { name: 'Alice' })).toBeTruthy()

    // Click Goal node -> opens GoalWorkBranchPanel with initial 5 open & 5 closed
    fireEvent.click(g1Card)
    const panel = await screen.findByRole('region', { name: 'Goal work items drill-down' })
    await waitFor(() => expect(within(panel).getByText('Open task 1')).toBeTruthy())
    expect(within(panel).getByText('Open task 5')).toBeTruthy()
    expect(within(panel).queryByText('Open task 6')).toBeNull()
    expect(within(panel).getByText('Closed task 5')).toBeTruthy()
    expect(within(panel).queryByText('Closed task 6')).toBeNull()

    // Show more open (+2) and closed (+1)
    fireEvent.click(within(panel).getByRole('button', { name: '+ 2 more open · Show more' }))
    await waitFor(() => expect(within(panel).getByText('Open task 7')).toBeTruthy())
    fireEvent.click(within(panel).getByRole('button', { name: '+ 1 more closed · Show more' }))
    await waitFor(() => expect(within(panel).getByText('Closed task 6')).toBeTruthy())

    // Inline title pencil on Goal -> PATCH /sense-making/entities/g-1
    fireEvent.click(within(panel).getByRole('button', { name: 'Edit title for Reliability 2027' }))
    const titleInput = within(panel).getByLabelText('Edit entity title')
    fireEvent.change(titleInput, { target: { value: 'Reliability 2028' } })
    fireEvent.click(within(panel).getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(writes.some((w) => w.method === 'PATCH' && w.body?.name === 'Reliability 2028')).toBe(true))

    // Inline owner pencil -> remove owner (unlink), assign existing (link), create+assign draft (link with draft_target)
    fireEvent.click(within(panel).getAllByRole('button', { name: 'Edit owners' })[0])
    const dlg = within(panel).getByRole('dialog', { name: 'Edit owners' })
    fireEvent.click(within(dlg).getByRole('button', { name: 'Remove owner Alice' }))
    await waitFor(() =>
      expect(writes.some((w) => w.url.includes('/relations/unlink') && w.body?.from_id === 'g-1' && w.body?.to_id === 'p-alice')).toBe(true),
    )

    // Assign existing via search
    fireEvent.change(within(dlg).getByLabelText('Search person, team, or role'), { target: { value: 'Bob' } })
    const bobBtn = await within(dlg).findByRole('button', { name: /Bob/ })
    fireEvent.click(bobBtn)
    await waitFor(() =>
      expect(writes.some((w) => w.url.includes('/relations/link') && w.body?.to_id === 'p-bob' && w.body?.predicate === 'ownedBy')).toBe(true),
    )

    // Re-open owner popover and create+assign draft Subject
    fireEvent.click(within(panel).getAllByRole('button', { name: 'Edit owners' })[0])
    const dlg2 = within(panel).getByRole('dialog', { name: 'Edit owners' })
    fireEvent.click(within(dlg2).getByRole('button', { name: '+ Create & assign draft' }))
    fireEvent.change(within(dlg2).getByLabelText('Draft owner name'), { target: { value: 'Growth Lead' } })
    fireEvent.change(within(dlg2).getByLabelText('Draft owner kind'), { target: { value: 'role' } })
    fireEvent.click(within(dlg2).getByRole('button', { name: 'Create & assign' }))
    await waitFor(() =>
      expect(
        writes.some(
          (w) =>
            w.url.includes('/relations/link')
            && w.body?.draft_target?.title === 'Growth Lead'
            && w.body?.draft_target?.kind === 'role'
            && w.body?.draft_target?.layer === 'Subject',
        ),
      ).toBe(true),
    )

    // Clicking owner pill on Goal Mind Map jumps into Person Focus Mind Map
    fireEvent.click(within(g1Card).getByRole('button', { name: 'Alice' }))
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())
  })

  test('ignores stale goal work responses when switching goals rapidly', async () => {
    const resolvers = {}
    const { fetchMock } = makeBaseFetch({
      onGoalWork: (s) => new Promise((resolve) => {
        if (s.includes('/goals/g-1/')) resolvers.g1 = () => resolve(jsonResponse({
          goal_id: 'g-1',
          goal: { id: 'g-1', title: 'Reliability 2027' },
          owners: [],
          open: { items: [{ id: 'stale-1', title: 'STALE ITEM G1', status: 'active' }], total: 1, has_more: false },
          closed: { items: [], total: 0, has_more: false },
        }))
        else resolvers.g2 = () => resolve(jsonResponse({
          goal_id: 'g-2',
          goal: { id: 'g-2', title: 'Orphan Goal' },
          owners: [],
          open: { items: [{ id: 'fresh-2', title: 'FRESH ITEM G2', status: 'active' }], total: 1, has_more: false },
          closed: { items: [], total: 0, has_more: false },
        }))
      }),
    })
    render(
      <MapView
        orgId="org-17152-race"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('button', { name: 'Goal Mind Map (2)' })).toBeTruthy())
    fireEvent.click(screen.getByRole('article', { name: 'Reliability 2027' }))
    await waitFor(() => expect(resolvers.g1).toBeTruthy())
    fireEvent.click(screen.getByRole('article', { name: 'Orphan Goal' }))
    await waitFor(() => expect(resolvers.g2).toBeTruthy())

    resolvers.g2()
    await waitFor(() => expect(screen.getByText('FRESH ITEM G2')).toBeTruthy())
    resolvers.g1()
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByText('STALE ITEM G1')).toBeNull()
    expect(screen.getByText('FRESH ITEM G2')).toBeTruthy()
  })

  test('read-only viewer hides all pencil editors and + Connect buttons', async () => {
    const { fetchMock } = makeBaseFetch({ canWrite: false })
    render(
      <MapView
        orgId="org-17152-ro"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('button', { name: 'Goal Mind Map (2)' })).toBeTruthy())
    expect(screen.queryByRole('button', { name: /Edit title/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /Edit owners/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /Connect from/i })).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'People & Roles' }))
    await waitFor(() => expect(screen.getByText('People → Goals Graph')).toBeTruthy())
    expect(screen.queryByRole('button', { name: /Edit title/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /Edit owners/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /Connect from/i })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Assign' })).toBeNull()
  })
})
