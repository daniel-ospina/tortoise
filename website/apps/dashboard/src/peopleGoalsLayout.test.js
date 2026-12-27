import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  layoutGoalMindMapOrg,
  layoutPeopleGoalsGraph,
  layoutPersonFocusMindMap,
} from './sense-making-ui/layoutEngine.js'

test('layoutPeopleGoalsGraph arranges 3 L->R lanes, anchors Unowned gap node, sizes nested agents, and breaks cycles', () => {
  const layout = layoutPeopleGoalsGraph({
    people: [
      {
        id: 'p1',
        title: 'Alice',
        delegated_agents: [
          { id: 'a1', title: 'Triage Bot' },
          { id: 'a2', title: 'Release Bot' },
          { id: 'a3', title: 'QA Bot' },
        ],
      },
      { id: 'p2', title: 'Bob', delegated_agents: [] },
    ],
    goals: [
      { id: 'g1', title: 'Primary Goal A', owners: [{ id: 'p1', title: 'Alice' }] },
      { id: 'g2', title: 'Sub Goal B', owners: [{ id: 'p2', title: 'Bob' }] },
      { id: 'g3', title: 'Unowned Goal C', owners: [] },
    ],
    ownershipEdges: [
      { id: 'oe1', from_id: 'p1', to_id: 'g1', predicate: 'ownedBy' },
      { id: 'oe2', from_id: 'p2', to_id: 'g2', predicate: 'ownedBy' },
    ],
    goalEdges: [
      { id: 'ge1', from_id: 'g1', to_id: 'g2', predicate: 'hasPart' },
      // Cycle back-edge must not hang or collapse lanes
      { id: 'ge2', from_id: 'g2', to_id: 'g1', predicate: 'hasPart' },
    ],
    unownedGoalIds: ['g3'],
  })

  const byId = new Map(layout.nodes.map((n) => [n.id, n]))
  assert.ok(byId.has('__unowned__'), 'Unowned gap node must appear when unownedGoalIds is non-empty')
  const unowned = byId.get('__unowned__')
  const alice = byId.get('p1')
  const bob = byId.get('p2')
  const g1 = byId.get('g1')
  const g2 = byId.get('g2')

  assert.ok(alice.x < g1.x, 'People lane must sit left of Primary Goals lane')
  assert.ok(g1.x < g2.x, 'Primary Goal lane must sit left of Sub-Goal lane')
  assert.ok(unowned.y > alice.y && unowned.y > bob.y, 'Unowned gap node must be anchored at bottom of lane 0')
  assert.ok(alice.h > bob.h, 'Person with nested AI agents must reserve taller card height')
  assert.ok(layout.edges.some((e) => e.from_id === '__unowned__' && e.to_id === 'g3'))
  assert.ok(layout.edges.every((e) => typeof e.d === 'string' && e.d.length > 0), 'Every edge must carry a renderable path')
  assert.deepEqual(layout.lanes.map((l) => l.label), ['People & Teams', 'Primary Goals', 'Sub-Goals'])

  // When unownedGoalIds is empty, no __unowned__ node is rendered
  const noGap = layoutPeopleGoalsGraph({
    people: [{ id: 'p1', title: 'Alice' }],
    goals: [{ id: 'g1', title: 'Goal A' }],
    ownershipEdges: [{ id: 'oe1', from_id: 'p1', to_id: 'g1' }],
    unownedGoalIds: [],
  })
  assert.equal(noGap.nodes.some((n) => n.id === '__unowned__'), false)

  // A 3-goal hasPart chain stays clamped to the 3 lanes with routed intra-lane edges and unclipped width.
  // Each permutation is independently discriminating: an anchor goal d0 pulls d3 to a lower barycenter
  // than d2 so removing the lane-2 depth comparator fails even on the mid-first ordering.
  const goalOrders = [
    [
      { id: 'd0', title: 'Anchor Goal' },
      { id: 'd1', title: 'Top Goal' },
      { id: 'd2', title: 'Z-Mid Goal' },
      { id: 'd3', title: 'A-Leaf Goal' },
    ],
    [
      { id: 'd0', title: 'Anchor Goal' },
      { id: 'd1', title: 'Top Goal' },
      { id: 'd3', title: 'A-Leaf Goal' },
      { id: 'd2', title: 'Z-Mid Goal' },
    ],
  ]
  for (const goalList of goalOrders) {
    const deep = layoutPeopleGoalsGraph({
      people: [
        { id: 'p0', title: 'Aaron' },
        { id: 'p1', title: 'Zoe' },
        { id: 'p2', title: 'Zora' },
      ],
      goals: goalList,
      ownershipEdges: [
        { id: 'oe0', from_id: 'p0', to_id: 'd0', predicate: 'ownedBy' },
        { id: 'oe1', from_id: 'p1', to_id: 'd1', predicate: 'ownedBy' },
        { id: 'oe2', from_id: 'p2', to_id: 'd2', predicate: 'ownedBy' },
      ],
      goalEdges: [
        { id: 'de0', from_id: 'd0', to_id: 'd3', predicate: 'hasPart' },
        { id: 'de1', from_id: 'd1', to_id: 'd2', predicate: 'hasPart' },
        { id: 'de2', from_id: 'd2', to_id: 'd3', predicate: 'hasPart' },
      ],
    })
    assert.deepEqual(deep.lanes.map((l) => l.label), ['People & Teams', 'Primary Goals', 'Sub-Goals'])
    const deepById = new Map(deep.nodes.map((n) => [n.id, n]))
    assert.ok(deep.nodes.every((n) => n.lane >= 0 && n.lane < deep.lanes.length), 'No goal may be placed outside the 3 lanes')
    assert.equal(deepById.get('d2').x, deepById.get('d3').x, 'Deeper sub-goals share the sub-goal column')
    assert.ok(deepById.get('d1').x < deepById.get('d2').x)
    assert.ok(deepById.get('d2').y < deepById.get('d3').y, 'Shallower sub-goal sorts above deeper sub-goal regardless of input order or title')
    const intra = deep.edges.find((e) => e.from_id === 'd2' && e.to_id === 'd3')
    assert.ok(intra && typeof intra.d === 'string' && intra.d.length > 0, 'Intra-lane link must render')
    assert.ok(deep.nodes.every((n) => n.x + n.w <= deep.width), 'No node may overflow the layout width')
    assert.ok(deep.edges.every((e) => typeof e.pillX !== 'number' || e.pillX + 16 <= deep.width), 'Edge labels must fit inside the layout width')
  }

  // R4 P2-1: 7-goal hasPart chain in reversed input order must preserve true depth ordering beyond depth 4.
  const chain7 = layoutPeopleGoalsGraph({
    people: [{ id: 'p1', title: 'Alice' }],
    goals: [
      { id: 'g0', title: 'G0' },
      { id: 'g6', title: 'G6' },
      { id: 'g5', title: 'G5' },
      { id: 'g4', title: 'G4' },
      { id: 'g3', title: 'G3' },
      { id: 'g2', title: 'G2' },
      { id: 'g1', title: 'G1' },
    ],
    ownershipEdges: [{ id: 'ce0', from_id: 'p1', to_id: 'g0', predicate: 'ownedBy' }],
    goalEdges: [0, 1, 2, 3, 4, 5].map((i) => ({
      id: `ch${i}`, from_id: `g${i}`, to_id: `g${i + 1}`, predicate: 'hasPart',
    })),
  })
  const c7ById = new Map(chain7.nodes.map((n) => [n.id, n]))
  for (let i = 1; i < 6; i += 1) {
    assert.ok(c7ById.get(`g${i}`).y < c7ById.get(`g${i + 1}`).y, `g${i} must sit above g${i + 1} in reversed 7-goal chain`)
  }

  // P2-5: <720px mobile override for .sm-branch-columns must follow its base two-column declaration
  const tokensCss = readFileSync(new URL('./sense-making-ui/tokens.css', import.meta.url), 'utf8')
  const baseIdx = tokensCss.indexOf('.sm-branch-columns {\n  display: grid;')
  const mobileIdx = tokensCss.indexOf('.sm-branch-columns {\n    grid-template-columns: 1fr;')
  assert.ok(baseIdx >= 0 && mobileIdx > baseIdx, 'Mobile .sm-branch-columns rule must appear after base rule')
})

test('layoutGoalMindMapOrg creates top-down tidy org-chart, preserves multi-parent edges, handles cycles, and places standalone row', () => {
  const layout = layoutGoalMindMapOrg({
    goals: [
      { id: 'r1', title: 'North Star', owners: [{ id: 'p1', title: 'Alice' }], open_work_count: 3, closed_work_count: 1 },
      { id: 'c1', title: 'Child One' },
      { id: 'c2', title: 'Child Two' },
      { id: 's1', title: 'Standalone Goal' },
    ],
    edges: [
      { id: 'e1', from_id: 'c1', to_id: 'r1', predicate: 'addresses' },
      { id: 'e2', from_id: 'r1', to_id: 'c2', predicate: 'hasPart' },
      // Secondary cross-link into c2 must be preserved
      { id: 'e3', from_id: 'c1', to_id: 'c2', predicate: 'dependsOn' },
      // Cycle edge back to root must be broken safely
      { id: 'e4', from_id: 'c2', to_id: 'r1', predicate: 'hasPart' },
    ],
  })

  const byId = new Map(layout.nodes.map((n) => [n.id, n]))
  const r1 = byId.get('r1')
  const c1 = byId.get('c1')
  const c2 = byId.get('c2')
  const s1 = byId.get('s1')

  assert.ok(c1.y > r1.y && c2.y > r1.y, 'Children must sit below parent in Org-Chart layout')
  assert.ok(s1.y > Math.max(c1.y, c2.y), 'Standalone goal must sit below the connected tree forest')
  assert.ok(r1.h > c1.h, 'Goal with owners and work counts must reserve extra vertical height')
  for (const id of ['e1', 'e2', 'e3', 'e4']) {
    assert.ok(layout.edges.some((e) => e.id === id), `Edge ${id} must remain represented`)
  }
  assert.ok(layout.edges.every((e) => typeof e.d === 'string' && e.d.length > 0), 'Every edge must carry a renderable path')

  // R4 P2-2: owning both a parent goal and its sub-goal deduplicates the node while preserving all edges.
  const dedup = layoutPersonFocusMindMap({
    person: { id: 'p1', title: 'Alice' },
    ownedGoals: [
      { id: 'g1', title: 'Parent Goal', sub_goals: [{ id: 'g2', title: 'Shared Sub-Goal' }] },
      { id: 'g2', title: 'Shared Sub-Goal', sub_goals: [] },
    ],
  })
  assert.equal(dedup.nodes.length, new Set(dedup.nodes.map((n) => n.id)).size, 'Focus nodes must have unique IDs')
  for (const key of ['p1->g1', 'p1->g2', 'g1->g2']) {
    assert.ok(dedup.edges.some((e) => e._key === key), `Expected edge ${key}`)
  }
  assert.ok(dedup.edges.every((e) => typeof e.pillX !== 'number' || e.pillX + 16 <= dedup.width), 'Focus arc labels must fit inside width')
})

test('layoutPersonFocusMindMap arranges Person -> Goals -> Sub-Goals/Work + Direct Work + Delegated AI Agents L->R', () => {
  const layout = layoutPersonFocusMindMap({
    person: { id: 'p1', title: 'Alice' },
    ownedGoals: [
      {
        id: 'g1',
        title: 'Reliability',
        sub_goals: [{ id: 'sg1', title: 'Zero P0s' }],
        open_work_items: [{ id: 'w1', title: 'Add canary' }],
      },
    ],
    directWorkItems: [{ id: 'dw1', title: 'Review budget' }],
    delegatedAgents: [
      {
        id: 'ag1',
        title: 'Deploy Agent',
        active_work_items: [{ id: 'aw1', title: 'Ship patch' }],
      },
    ],
  })

  const byId = new Map(layout.nodes.map((n) => [n.id, n]))
  assert.ok(byId.get('p1').x < byId.get('g1').x)
  assert.ok(byId.get('g1').x < byId.get('sg1').x)
  assert.ok(byId.get('g1').x < byId.get('w1').x)
  assert.ok(byId.get('p1').x < byId.get('dw1').x)
  assert.ok(byId.get('p1').x < byId.get('ag1').x)
  assert.ok(byId.get('ag1').x < byId.get('aw1').x)
  assert.ok(layout.edges.every((e) => typeof e.d === 'string' && e.d.length > 0), 'Every edge must carry a renderable path')

  // R4 P2-2: owning both a parent goal and its sub-goal deduplicates the node while preserving all edges.
  const dedup = layoutPersonFocusMindMap({
    person: { id: 'p1', title: 'Alice' },
    ownedGoals: [
      { id: 'g1', title: 'Parent Goal', sub_goals: [{ id: 'g2', title: 'Shared Sub-Goal' }] },
      { id: 'g2', title: 'Shared Sub-Goal', sub_goals: [] },
    ],
  })
  assert.equal(dedup.nodes.length, new Set(dedup.nodes.map((n) => n.id)).size, 'Focus nodes must have unique IDs')
  for (const key of ['p1->g1', 'p1->g2', 'g1->g2']) {
    assert.ok(dedup.edges.some((e) => e._key === key), `Expected edge ${key}`)
  }
  assert.ok(dedup.edges.every((e) => typeof e.pillX !== 'number' || e.pillX + 16 <= dedup.width), 'Focus arc labels must fit inside width')
})
