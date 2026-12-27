import { useLayoutEffect } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MapView } from './MapView.jsx'
import { GoalCascadeMap } from './sense-making-ui/GoalCascadeMap.jsx'
import { GoalWorkBranchPanel, InlineOwnerEditor, InlineTitleEditor } from './sense-making-ui/GraphInlineEditors.jsx'
import { PeopleGoalsGraph } from './sense-making-ui/PeopleGoalsGraph.jsx'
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

function makeBaseFetch({ canWrite = true, onGoalWork = null, onPeopleFocus = null } = {}) {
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
      if (s.includes('person_id=p-alice')) {
        if (onPeopleFocus) return onPeopleFocus(s)
        return jsonResponse(makePeopleFocusPayload({ canWrite }))
      }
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
    expect(onNavigateHash).toHaveBeenCalledWith('#/map/people')
    expect(screen.getByText('🤖 Triage Bot')).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Unowned goals gap' })).toBeTruthy()
    expect(screen.getByRole('region', { name: 'Unattached AI agents' })).toBeTruthy()
    expect(screen.getByText(/Orphan Bot/)).toBeTruthy()

    // Click Alice card -> enters Person Focus Mind Map with ← Full graph button
    fireEvent.click(screen.getByRole('article', { name: 'Alice' }))
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())
    expect(onNavigateHash).toHaveBeenCalledWith('#/map/people/p-alice')
    expect(screen.getByRole('button', { name: '← Full graph' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Audit SLOs' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Triage Bot' })).toBeTruthy()

    // Return to full overview graph
    fireEvent.click(screen.getByRole('button', { name: '← Full graph' }))
    await waitFor(() => expect(screen.getByText('People → Goals Graph')).toBeTruthy())
    expect(onNavigateHash).toHaveBeenLastCalledWith('#/map/people')
  })

  test('People & Roles lens wires + Connect and unattached-agent Assign into the connect composer', async () => {
    const { fetchMock } = makeBaseFetch()
    render(
      <MapView
        orgId="org-17152-connect"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByRole('button', { name: 'People & Roles' })).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'People & Roles' }))
    await waitFor(() => expect(screen.getByText('People → Goals Graph')).toBeTruthy())

    fireEvent.click(screen.getByRole('button', { name: 'Connect from Alice' }))
    const composer = await screen.findByRole('region', { name: 'Connect knowledge' })
    expect(within(composer).getByText('Connect from Alice')).toBeTruthy()
    fireEvent.click(within(composer).getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Connect knowledge' })).toBeNull())

    fireEvent.click(screen.getByRole('button', { name: 'Assign' }))
    const agentComposer = await screen.findByRole('region', { name: 'Connect knowledge' })
    expect(within(agentComposer).getByText('Connect from Orphan Bot')).toBeTruthy()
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

  test('Person Focus Mind Map paginates direct work with Show more and appends the next page', async () => {
    const { fetchMock } = makeBaseFetch({
      onPeopleFocus: (s) => {
        const offset = Number(new URL(s, 'http://localhost').searchParams.get('work_offset') || 0)
        const payload = makePeopleFocusPayload()
        if (offset === 0) {
          payload.direct_work_items = {
            items: [{ id: 'dw-1', title: 'Audit SLOs', status: 'active' }],
            total: 2,
            limit: 5,
            offset: 0,
            has_more: true,
          }
        } else {
          payload.direct_work_items = {
            items: [{ id: 'dw-2', title: 'Review budget', status: 'active' }],
            total: 2,
            limit: 5,
            offset: 1,
            has_more: false,
          }
        }
        return jsonResponse(payload)
      },
    })
    render(
      <MapView
        orgId="org-17152-direct-work"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )

    await waitFor(() => expect(screen.getByRole('button', { name: 'People & Roles' })).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'People & Roles' }))
    await waitFor(() => expect(screen.getByText('People → Goals Graph')).toBeTruthy())
    fireEvent.click(screen.getByRole('article', { name: 'Alice' }))
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())

    expect(screen.getByText('Audit SLOs')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Show more direct work (1 left)' }))

    await waitFor(() => expect(screen.getByText('Review budget')).toBeTruthy())
    expect(screen.getByText('Audit SLOs')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /Show more direct work/ })).toBeNull()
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

  test('P1-1: unsaved title on Goal A never overwrites Goal B after switching goals', async () => {
    const patches = []
    const onPatchEntity = vi.fn(async (id, body) => {
      patches.push({ id, body })
      return { ok: true }
    })
    const onGetGoalWorkItems = vi.fn(async (gid) => ({
      goal_id: gid,
      goal: { id: gid, title: gid === 'g-1' ? 'Goal A' : 'Goal B' },
      owners: [],
      open: { items: [], total: 0, has_more: false },
      closed: { items: [], total: 0, has_more: false },
    }))
    const { rerender } = render(
      <GoalWorkBranchPanel
        key="g-1"
        goal={{ id: 'g-1', title: 'Goal A' }}
        canWrite
        onGetGoalWorkItems={onGetGoalWorkItems}
        onPatchEntity={onPatchEntity}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Edit title for Goal A' }))
    fireEvent.change(screen.getByLabelText('Edit entity title'), { target: { value: 'New title for A' } })
    rerender(
      <GoalWorkBranchPanel
        key="g-2"
        goal={{ id: 'g-2', title: 'Goal B' }}
        canWrite
        onGetGoalWorkItems={onGetGoalWorkItems}
        onPatchEntity={onPatchEntity}
      />,
    )
    expect(screen.queryByLabelText('Edit entity title')).toBeNull()
    expect(screen.getByText('Goal B')).toBeTruthy()
    expect(patches).toEqual([])

    // Also test InlineTitleEditor directly without changing its React key
    const { rerender: rerenderTitle } = render(
      <InlineTitleEditor entityId="e-1" title="Title 1" canWrite onPatchEntity={onPatchEntity} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Edit title for Title 1' }))
    fireEvent.change(screen.getByLabelText('Edit entity title'), { target: { value: 'Draft 1' } })
    rerenderTitle(
      <InlineTitleEditor entityId="e-2" title="Title 2" canWrite onPatchEntity={onPatchEntity} />,
    )
    expect(screen.queryByLabelText('Edit entity title')).toBeNull()
    expect(screen.getByText('Title 2')).toBeTruthy()
    expect(patches).toEqual([])
  })

  test('P1-2: direct mount on #/map/people/p-alice preserves person_id and renders Person Focus Mind Map', async () => {
    const requestedUrls = []
    const { fetchMock } = makeBaseFetch()
    const spyFetch = vi.fn(async (url, init) => {
      requestedUrls.push(String(url))
      return fetchMock(url, init)
    })
    render(
      <MapView
        orgId="org-17152-deep"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={spyFetch}
        initialRoute={{ kind: 'people', id: 'p-alice', graphId: 'default' }}
      />,
    )
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())
    expect(requestedUrls.some((u) => u.includes('/sense-making/people?') && u.includes('person_id=p-alice'))).toBe(true)
    expect(screen.getByRole('button', { name: '← Full graph' })).toBeTruthy()
  })

  test('P2-1: switching goals while Show more is pending on A leaves B pagination enabled', async () => {
    let resolveAMore
    const onGetGoalWorkItems = vi.fn((gid, opts) => {
      if (gid === 'g-1' && opts.openOffset > 0) {
        return new Promise((resolve) => { resolveAMore = resolve })
      }
      return Promise.resolve({
        goal_id: gid,
        goal: { id: gid, title: gid === 'g-1' ? 'Goal A' : 'Goal B' },
        owners: [],
        open: makeWorkBatch('open', 7, opts.openOffset, opts.openLimit, 'in_progress'),
        closed: { items: [], total: 0, has_more: false },
      })
    })
    const { rerender } = render(
      <GoalWorkBranchPanel goal={{ id: 'g-1', title: 'Goal A' }} canWrite onGetGoalWorkItems={onGetGoalWorkItems} />,
    )
    const moreA = await screen.findByRole('button', { name: '+ 2 more open · Show more' })
    fireEvent.click(moreA)
    await waitFor(() => expect(resolveAMore).toBeTruthy())

    rerender(
      <GoalWorkBranchPanel goal={{ id: 'g-2', title: 'Goal B' }} canWrite onGetGoalWorkItems={onGetGoalWorkItems} />,
    )
    const moreB = await screen.findByRole('button', { name: '+ 2 more open · Show more' })
    expect(moreB.disabled).toBe(false)
    resolveAMore({
      goal_id: 'g-1',
      goal: { id: 'g-1', title: 'Goal A' },
      owners: [],
      open: makeWorkBatch('open', 7, 5, 5, 'in_progress'),
      closed: { items: [], total: 0, has_more: false },
    })
    await new Promise((r) => setTimeout(r, 20))
    expect(moreB.disabled).toBe(false)
  })

  test('P2-2: mutation refresh after loading 105 items requests bounded pages <= 100', async () => {
    const calls = []
    const onGetGoalWorkItems = vi.fn(async (gid, opts) => {
      calls.push(opts)
      return {
        goal_id: gid,
        goal: { id: gid, title: 'Big Goal' },
        owners: [],
        open: makeWorkBatch('open', 105, opts.openOffset, opts.openLimit, 'in_progress'),
        closed: { items: [], total: 0, has_more: false },
      }
    })
    const { rerender } = render(
      <GoalWorkBranchPanel
        goal={{ id: 'g-big', title: 'Big Goal' }}
        canWrite
        mutationRev={0}
        onGetGoalWorkItems={onGetGoalWorkItems}
      />,
    )
    await waitFor(() => expect(screen.getByText('Open task 5')).toBeTruthy())
    for (let step = 0; step < 20; step += 1) {
      const btn = screen.queryByRole('button', { name: /more open · Show more/i })
      if (!btn) break
      fireEvent.click(btn)
      const expected = Math.min(105, (step + 2) * 5)
      // eslint-disable-next-line no-await-in-loop
      await waitFor(() => expect(screen.getByText(`Open task ${expected}`)).toBeTruthy())
    }
    await waitFor(() => expect(screen.getByText('Open task 105')).toBeTruthy())
    calls.length = 0
    rerender(
      <GoalWorkBranchPanel
        goal={{ id: 'g-big', title: 'Big Goal' }}
        canWrite
        mutationRev={1}
        onGetGoalWorkItems={onGetGoalWorkItems}
      />,
    )
    await waitFor(() => expect(calls.length).toBeGreaterThanOrEqual(2))
    expect(calls.every((c) => c.openLimit <= 100 && c.closedLimit <= 100)).toBe(true)
    expect(calls.some((c) => c.openOffset === 100)).toBe(true)
  })

  test('P2-3: revoking canWrite mid-edit closes edit form and prevents patch calls', async () => {
    const onPatchEntity = vi.fn(async () => ({ ok: true }))
    const { rerender } = render(
      <InlineTitleEditor entityId="g-1" title="Original" canWrite onPatchEntity={onPatchEntity} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Edit title for Original' }))
    fireEvent.change(screen.getByLabelText('Edit entity title'), { target: { value: 'Unauthorized edit' } })
    rerender(
      <InlineTitleEditor entityId="g-1" title="Original" canWrite={false} onPatchEntity={onPatchEntity} />,
    )
    expect(screen.queryByLabelText('Edit entity title')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Save' })).toBeNull()
    expect(onPatchEntity).not.toHaveBeenCalled()
  })

  test('P2-4: Person Focus pickMode invokes onPick for eligible goals and skips disabled IDs', async () => {
    const onPick = vi.fn()
    const onZoomGoal = vi.fn()
    render(
      <PeopleGoalsGraph
        peopleData={makePeopleFocusPayload({ canWrite: true })}
        canWrite
        pickMode={{
          active: true,
          sourceId: 'p-alice',
          sourceTitle: 'Alice',
          disabledIds: new Set(['p-alice']),
          onPick,
          onCancel: vi.fn(),
        }}
        onZoomGoal={onZoomGoal}
      />,
    )
    fireEvent.click(screen.getByRole('article', { name: 'Focused person' }))
    expect(onPick).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('article', { name: 'Reliability 2027' }))
    expect(onPick).toHaveBeenCalledTimes(1)
    expect(onPick.mock.calls[0][0].id).toBe('g-1')
  })

  test('P2-7 & two-step Retract: standalone goal cards show owner pills and 0 open · 0 done, and GoalWorkBranchPanel confirms retract', async () => {
    const onOpenPerson = vi.fn()
    const onRetractEntity = vi.fn(async () => ({ ok: true }))
    render(
      <GoalCascadeMap
        overview={{
          goals: [
            {
              id: 'solo-1',
              title: 'Standalone Goal',
              status: 'active',
              owners: [{ id: 'p-alice', title: 'Alice', predicate: 'ownedBy' }],
              open_work_count: 0,
              closed_work_count: 0,
            },
          ],
          edges: [],
        }}
        canWrite
        onOpenPerson={onOpenPerson}
        onGetGoalWorkItems={async () => ({
          goal_id: 'solo-1',
          goal: { id: 'solo-1', title: 'Standalone Goal', status: 'active' },
          owners: [{ id: 'p-alice', title: 'Alice', predicate: 'ownedBy' }],
          open: { items: [], total: 0, has_more: false },
          closed: { items: [], total: 0, has_more: false },
        })}
        onRetractEntity={onRetractEntity}
      />,
    )
    const soloCard = screen.getByRole('article', { name: 'Standalone Goal' })
    expect(within(soloCard).getByText('0 open · 0 done')).toBeTruthy()
    fireEvent.click(within(soloCard).getByRole('button', { name: 'Alice' }))
    expect(onOpenPerson).toHaveBeenCalledWith('p-alice')

    fireEvent.click(soloCard)
    const panel = await screen.findByRole('region', { name: 'Goal work items drill-down' })
    fireEvent.click(within(panel).getByRole('button', { name: 'Retract' }))
    expect(onRetractEntity).not.toHaveBeenCalled()
    fireEvent.click(within(panel).getByRole('button', { name: 'Confirm retract' }))
    await waitFor(() => expect(onRetractEntity).toHaveBeenCalledTimes(1))
    expect(onRetractEntity).toHaveBeenCalledWith('solo-1')
  })

  test('P1-3: deep-linked person survives async default-graph resolution (registry mode)', async () => {
    const { fetchMock } = makeBaseFetch()
    const base = {
      orgId: 'org-17152-async',
      fetchImpl: fetchMock,
      initialRoute: { kind: 'people', id: 'p-alice', graphId: 'default' },
    }
    const { rerender } = render(<MapView {...base} graphs={[]} graphsStatus="loading" />)
    rerender(
      <MapView
        {...base}
        graphs={[{ graph_id: 'g_registry', stable_id: 'default', name: 'Default', is_default: true }]}
        graphsStatus="ok"
      />,
    )
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())
    expect(screen.queryByText('People → Goals Graph')).toBeNull()
  })

  test('P1-4: deep-linked person survives async stable_id default-graph resolution', async () => {
    const { fetchMock } = makeBaseFetch()
    const base = {
      orgId: 'org-17152-stable',
      fetchImpl: fetchMock,
      initialRoute: { kind: 'people', id: 'p-alice', graphId: 'g_live_v4' },
    }
    const { rerender } = render(<MapView {...base} graphs={[]} graphsStatus="loading" />)
    rerender(
      <MapView
        {...base}
        graphs={[{ graph_id: 'default', stable_id: 'g_live_v4', name: 'Default', is_default: true }]}
        graphsStatus="ok"
      />,
    )
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())
    expect(screen.queryByText('People → Goals Graph')).toBeNull()
  })

  test('P2-8: retracting a goal closes the drill-down panel once the goal leaves the payload', async () => {
    const onRetractEntity = vi.fn(async () => ({ ok: true }))
    const onGetGoalWorkItems = vi.fn(async (gid) => ({
      goal_id: gid,
      goal: { id: gid, title: 'Reliability 2027', kind_label: 'Goal', status: 'active' },
      owners: [{ id: 'p-alice', title: 'Alice', predicate: 'ownedBy' }],
      open: { items: [], total: 0, has_more: false },
      closed: { items: [], total: 0, has_more: false },
    }))
    const props = { canWrite: true, onRetractEntity, onGetGoalWorkItems }
    const { rerender } = render(
      <PeopleGoalsGraph peopleData={makePeopleOverviewPayload()} {...props} />,
    )
    fireEvent.click(screen.getByRole('article', { name: 'Reliability 2027' }))
    const panel = await screen.findByRole('region', { name: 'Goal work items drill-down' })
    fireEvent.click(within(panel).getByRole('button', { name: 'Retract' }))
    fireEvent.click(within(panel).getByRole('button', { name: 'Confirm retract' }))
    await waitFor(() => expect(onRetractEntity).toHaveBeenCalledWith('g-1'))

    const reloaded = makePeopleOverviewPayload()
    reloaded.goals = reloaded.goals.filter((g) => g.id !== 'g-1')
    rerender(<PeopleGoalsGraph peopleData={reloaded} mutationRev={1} {...props} />)
    await waitFor(() =>
      expect(screen.queryByRole('region', { name: 'Goal work items drill-down' })).toBeNull(),
    )
  })

  test('P2-9: People & Roles cards are keyboard-activatable with Enter and Space', async () => {
    const { fetchMock } = makeBaseFetch()
    render(
      <MapView
        orgId="org-17152-kbd"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByRole('button', { name: 'People & Roles' })).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'People & Roles' }))
    await waitFor(() => expect(screen.getByText('People → Goals Graph')).toBeTruthy())

    const aliceCard = screen.getByRole('article', { name: 'Alice' })
    expect(aliceCard.tabIndex).toBe(0)
    // Keys inside nested controls must not activate the card itself.
    fireEvent.keyDown(within(aliceCard).getByRole('button', { name: /Edit title/ }), { key: 'Enter' })
    await new Promise((resolve) => setTimeout(resolve, 50))
    expect(screen.queryByText('Person Focus Mind Map')).toBeNull()
    expect(screen.getByText('People → Goals Graph')).toBeTruthy()
    fireEvent.keyDown(aliceCard, { key: 'Enter' })
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())

    fireEvent.click(screen.getByRole('button', { name: '← Full graph' }))
    await waitFor(() => expect(screen.getByText('People → Goals Graph')).toBeTruthy())
    const goalCard = screen.getByRole('article', { name: 'Reliability 2027' })
    expect(goalCard.tabIndex).toBe(0)
    fireEvent.keyDown(goalCard, { key: ' ' })
    expect(await screen.findByRole('region', { name: 'Goal work items drill-down' })).toBeTruthy()
  })

  test('a non-default graph deep link keeps its loaded goals when the graph list arrives', async () => {
    const { fetchMock } = makeBaseFetch()
    const spyFetch = vi.fn((url, init) => fetchMock(url, init))
    const initialRoute = { kind: 'goals', id: null, graphId: 'g_eng' }
    const { rerender } = render(
      <MapView
        orgId="org-17152-graph-list"
        graphs={[]}
        graphsStatus="loading"
        fetchImpl={spyFetch}
        initialRoute={initialRoute}
      />,
    )
    await waitFor(() => expect(screen.getByRole('button', { name: 'Goal Mind Map (2)' })).toBeTruthy())
    rerender(
      <MapView
        orgId="org-17152-graph-list"
        graphsStatus="ok"
        graphs={[
          { graph_id: 'g_eng', name: 'Engineering', is_default: false },
          { graph_id: 'g_def', name: 'Default', is_default: true },
        ]}
        fetchImpl={spyFetch}
        initialRoute={initialRoute}
      />,
    )
    await new Promise((r) => setTimeout(r, 50))
    expect(screen.getByRole('button', { name: 'Goal Mind Map (2)' })).toBeTruthy()
  })

  test('inline owner picker in the Goal Mind Map offers people already owning goals', async () => {
    const empty = { items: [], total: 0, limit: 5, offset: 0, has_more: false }
    const { fetchMock, writes } = makeBaseFetch({
      onGoalWork: (s) => {
        const parsed = new URL(s, 'http://localhost')
        const gid = decodeURIComponent(parsed.pathname.split('/').slice(-2)[0] || '')
        return jsonResponse({
          goal_id: gid,
          goal: { id: gid, title: gid === 'g-2' ? 'Orphan Goal' : 'Reliability 2027', kind_label: 'Goal', status: 'active' },
          owners: gid === 'g-1' ? [{ id: 'p-alice', title: 'Alice', predicate: 'ownedBy' }] : [],
          open: empty,
          closed: empty,
        })
      },
    })
    render(
      <MapView
        orgId="org-17152-owner-candidates"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
      />,
    )
    await waitFor(() => expect(screen.getByRole('button', { name: 'Goal Mind Map (2)' })).toBeTruthy())
    fireEvent.click(screen.getByRole('article', { name: 'Orphan Goal' }))
    const panel = await screen.findByRole('region', { name: 'Goal work items drill-down' })
    fireEvent.click(within(panel).getAllByRole('button', { name: 'Edit owners' })[0])
    const dlg = within(panel).getByRole('dialog', { name: 'Edit owners' })
    const candidate = within(dlg).getByRole('button', { name: /Alice/ })
    expect(candidate.className).toContain('sm-owner-candidate-btn')
    fireEvent.click(candidate)
    await waitFor(() =>
      expect(
        writes.some(
          (w) =>
            w.method === 'POST'
            && w.url.includes('/relations/link')
            && w.body?.from_id === 'g-2'
            && w.body?.to_id === 'p-alice',
        ),
      ).toBe(true),
    )
  })

  test('R2 fixes & coverage: focus pickMode disables owned goals, genuine scope change clears person, owner reset, connected 0/0 counts, and same-goal mutationRev race', async () => {
    // 1. Person Focus Connect -> Pick on map via MapView disables already-owned g-1 and allows unconnected g-sub
    const peopleRequests = []
    const { fetchMock } = makeBaseFetch()
    const spyFetch = vi.fn(async (url, init) => {
      const s = String(url)
      if (s.includes('/sense-making/people?')) peopleRequests.push(s)
      return fetchMock(url, init)
    })
    const { rerender } = render(
      <MapView
        orgId="org-17152-r3"
        graphs={[{ graph_id: 'g_reg_default', stable_id: 'default', name: 'Default', is_default: true }, { graph_id: 'g_eng', name: 'Eng' }]}
        graphsStatus="ok"
        fetchImpl={spyFetch}
        initialRoute={{ kind: 'people', id: 'p-alice', graphId: 'default' }}
      />,
    )
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'Connect from Alice' }))
    fireEvent.click(await screen.findByRole('button', { name: /Pick on map/i }))
    const ownedCard = screen.getByRole('article', { name: 'Reliability 2027' })
    const subCard = screen.getByRole('article', { name: 'Zero P0s' })
    expect(ownedCard.className).toContain('sm-pick-off')
    expect(ownedCard.className).not.toContain('sm-pick-target')
    expect(subCard.className).toContain('sm-pick-target')
    fireEvent.click(subCard)
    await waitFor(() => expect(screen.getByText('Zero P0s')).toBeTruthy())

    // 2. Genuine orgId scope change clears selectedPersonId (subsequent People request omits person_id)
    peopleRequests.length = 0
    rerender(
      <MapView
        orgId="org-17152-r3-other"
        graphs={[{ graph_id: 'g_other', name: 'Other', is_default: true }]}
        graphsStatus="ok"
        fetchImpl={spyFetch}
        initialRoute={{ kind: 'people', id: 'p-alice', graphId: 'default' }}
      />,
    )
    await waitFor(() => expect(screen.getByText('People → Goals Graph')).toBeTruthy())
    expect(peopleRequests.some((u) => !u.includes('person_id='))).toBe(true)

    // 3. InlineOwnerEditor resets dialog state on entityId change
    cleanup()
    const { rerender: rerenderOwner } = render(
      <InlineOwnerEditor
        entityId="e-1"
        owners={[{ id: 'p-alice', title: 'Alice' }]}
        canWrite
        onLinkRelation={vi.fn(async () => ({ ok: true }))}
        onUnlinkRelation={vi.fn(async () => ({ ok: true }))}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Edit owners' }))
    expect(screen.getByRole('dialog', { name: 'Edit owners' })).toBeTruthy()
    rerenderOwner(
      <InlineOwnerEditor
        entityId="e-2"
        owners={[]}
        canWrite
        onLinkRelation={vi.fn(async () => ({ ok: true }))}
        onUnlinkRelation={vi.fn(async () => ({ ok: true }))}
      />,
    )
    expect(screen.queryByRole('dialog', { name: 'Edit owners' })).toBeNull()

    // 4. Connected overview card in GoalCascadeMap renders numeric 0 open · 0 done
    cleanup()
    render(
      <GoalCascadeMap
        overview={{
          goals: [
            { id: 'c-1', title: 'Parent Zero', status: 'active', open_work_count: 0, closed_work_count: 0 },
            { id: 'c-2', title: 'Child Zero', status: 'active', open_work_count: 0, closed_work_count: 0 },
          ],
          edges: [{ id: 'ce-1', from_id: 'c-1', to_id: 'c-2', predicate: 'hasPart' }],
        }}
        canWrite={false}
      />,
    )
    expect(within(screen.getByRole('article', { name: 'Parent Zero' })).getByText('0 open · 0 done')).toBeTruthy()

    // 5. Same-goal mutationRev race ignores stale response from mutationRev=0 after mutationRev=1 resolves
    cleanup()
    const revResolvers = {}
    const onGetGoalWorkItems = vi.fn((gid) => new Promise((resolve) => {
      if (!revResolvers.first) revResolvers.first = () => resolve({
        goal_id: gid,
        goal: { id: gid, title: 'Race Goal' },
        owners: [],
        open: { items: [{ id: 'old-1', title: 'STALE REV0 ITEM', status: 'active' }], total: 1, has_more: false },
        closed: { items: [], total: 0, has_more: false },
      })
      else revResolvers.second = () => resolve({
        goal_id: gid,
        goal: { id: gid, title: 'Race Goal' },
        owners: [],
        open: { items: [{ id: 'new-1', title: 'FRESH REV1 ITEM', status: 'active' }], total: 1, has_more: false },
        closed: { items: [], total: 0, has_more: false },
      })
    }))
    const { rerender: rerenderPanel } = render(
      <GoalWorkBranchPanel goal={{ id: 'g-race', title: 'Race Goal' }} mutationRev={0} onGetGoalWorkItems={onGetGoalWorkItems} />,
    )
    await waitFor(() => expect(revResolvers.first).toBeTruthy())
    rerenderPanel(
      <GoalWorkBranchPanel goal={{ id: 'g-race', title: 'Race Goal' }} mutationRev={1} onGetGoalWorkItems={onGetGoalWorkItems} />,
    )
    await waitFor(() => expect(revResolvers.second).toBeTruthy())
    revResolvers.second()
    await waitFor(() => expect(screen.getByText('FRESH REV1 ITEM')).toBeTruthy())
    revResolvers.first()
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByText('STALE REV0 ITEM')).toBeNull()
    expect(screen.getByText('FRESH REV1 ITEM')).toBeTruthy()
  })

  test('R4 P2-1: focus pickMode disables goal-linked work owned by focused person in both directions', async () => {
    const focusWithOwnedTask = makePeopleFocusPayload()
    focusWithOwnedTask.owned_goals[0].open_work_items = [
      { id: 'open-1', title: 'Open task 1', status: 'in_progress', owners: [{ id: 'p-alice', title: 'Alice', predicate: 'ownedBy' }] },
    ]
    const { fetchMock } = makeBaseFetch()
    const customFetch = vi.fn(async (url, init) => {
      if (String(url).includes('/sense-making/people?') && String(url).includes('person_id=p-alice')) {
        return jsonResponse(focusWithOwnedTask)
      }
      return fetchMock(url, init)
    })
    render(
      <MapView
        orgId="org-17152-r4-owners"
        graphs={[{ graph_id: 'g_reg_default', name: 'Default', is_default: true }]}
        graphsStatus="ok"
        fetchImpl={customFetch}
        initialRoute={{ kind: 'people', id: 'p-alice', graphId: 'g_reg_default' }}
      />,
    )
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())

    // Forward direction: Connect from Alice -> Pick on map disables Open task 1
    fireEvent.click(screen.getByRole('button', { name: 'Connect from Alice' }))
    fireEvent.click(await screen.findByRole('button', { name: /Pick on map/i }))
    const taskCard = screen.getByRole('article', { name: 'Open task 1' })
    expect(taskCard.className).toContain('sm-pick-off')
    expect(taskCard.className).not.toContain('sm-pick-target')

    // Reverse direction: Connect from Open task 1 -> Pick on map disables Alice
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))
    fireEvent.click(screen.getByRole('button', { name: 'Connect from Open task 1' }))
    fireEvent.click(await screen.findByRole('button', { name: /Pick on map/i }))
    const aliceCard = screen.getByRole('article', { name: 'Focused person' })
    expect(aliceCard.className).toContain('sm-pick-off')
    expect(aliceCard.className).not.toContain('sm-pick-target')
  })

  test('R4 P3-2: early mount click on GoalCascadeMap survives initial passive effects', async () => {
    function EarlyClickHost() {
      useLayoutEffect(() => {
        const card = screen.getByRole('article', { name: 'Parent Zero' })
        fireEvent.click(card)
      }, [])
      return (
        <GoalCascadeMap
          overview={{
            goals: [
              { id: 'c-1', title: 'Parent Zero', status: 'active', open_work_count: 0, closed_work_count: 0 },
              { id: 'c-2', title: 'Child Zero', status: 'active', open_work_count: 0, closed_work_count: 0 },
            ],
            edges: [{ id: 'ce-1', from_id: 'c-1', to_id: 'c-2', predicate: 'hasPart' }],
          }}
          canWrite={false}
        />
      )
    }
    render(<EarlyClickHost />)
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.getByRole('complementary', { name: 'Inspector panel' })).toBeTruthy()
    expect(within(screen.getByRole('complementary', { name: 'Inspector panel' })).getByText('Parent Zero')).toBeTruthy()
  })

  test('R5 P2-2: owning both parent and sub-goal renders one card with zero duplicate-key warnings', async () => {
    const focusDup = makePeopleFocusPayload()
    focusDup.owned_goals.push({
      id: 'g-sub',
      title: 'Zero P0s',
      kind_label: 'Goal',
      status: 'active',
      owners: [{ id: 'p-alice', title: 'Alice', predicate: 'ownedBy' }],
      sub_goals: [],
      open_work_items: [],
      open_work_count: 0,
      closed_work_count: 0,
    })
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      const { fetchMock } = makeBaseFetch()
      const customFetch = vi.fn(async (url, init) => {
        if (String(url).includes('/sense-making/people?') && String(url).includes('person_id=p-alice')) {
          return jsonResponse(focusDup)
        }
        return fetchMock(url, init)
      })
      render(
        <MapView
          orgId="org-17152-r5-dedup"
          graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
          fetchImpl={customFetch}
          initialRoute={{ kind: 'people', id: 'p-alice', graphId: 'default' }}
        />,
      )
      await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())
      const cards = screen.getAllByRole('article', { name: 'Zero P0s' })
      expect(cards.length).toBe(1)
      fireEvent.click(cards[0])
      expect(cards[0].className).toContain('selected')
      const dupKeyErrors = errSpy.mock.calls.filter((args) => args.join(' ').toLowerCase().includes('same key'))
      expect(dupKeyErrors).toEqual([])
    } finally {
      errSpy.mockRestore()
    }
  })

  test('R5 P2-3: leaving and re-entering focus resets Show more loading and ignores stale resolution', async () => {
    let resolveStale = null
    const { fetchMock } = makeBaseFetch({
      onPeopleFocus: (s) => {
        const offset = Number(new URL(s, 'http://localhost').searchParams.get('work_offset') || 0)
        if (offset > 0) {
          return new Promise((resolve) => {
            resolveStale = () => {
              const next = makePeopleFocusPayload()
              next.direct_work_items = {
                items: [{ id: 'dw-stale', title: 'STALE WORK ITEM', status: 'active' }],
                total: 2,
                limit: 5,
                offset: 1,
                has_more: false,
              }
              resolve(jsonResponse(next))
            }
          })
        }
        const page0 = makePeopleFocusPayload()
        page0.direct_work_items = {
          items: [{ id: 'dw-1', title: 'Audit SLOs', status: 'active' }],
          total: 2,
          limit: 5,
          offset: 0,
          has_more: true,
        }
        return jsonResponse(page0)
      },
    })
    render(
      <MapView
        orgId="org-17152-r5-loading"
        graphs={[{ graph_id: 'default', name: 'Default', is_default: true }]}
        fetchImpl={fetchMock}
        initialRoute={{ kind: 'people', id: 'p-alice', graphId: 'default' }}
      />,
    )
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'Show more direct work (1 left)' }))
    await waitFor(() => expect(resolveStale).toBeTruthy())

    fireEvent.click(screen.getByRole('button', { name: '← Full graph' }))
    await waitFor(() => expect(screen.getByText('People → Goals Graph')).toBeTruthy())
    fireEvent.click(screen.getByRole('article', { name: 'Alice' }))
    await waitFor(() => expect(screen.getByText('Person Focus Mind Map')).toBeTruthy())

    const btn = screen.getByRole('button', { name: 'Show more direct work (1 left)' })
    expect(btn.disabled).toBe(false)
    resolveStale()
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByText('STALE WORK ITEM')).toBeNull()
  })
})
