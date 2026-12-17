import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  READABLE_ZOOM,
  computeInitialViewport,
  computeLayoutMetrics,
  computeLineage,
  computeTransitiveImplied,
  foldCompletedNodes,
  layoutDecisionGraph,
  layoutGoalCascade,
  layoutGoalsOverview,
} from './sense-making-ui/layoutEngine.js'

test('layoutGoalCascade places multi-tier cascades cleanly with zero arrows behind cards', () => {
  const layout = layoutGoalCascade({
    root: { id: 'g-1', title: 'Reach $1M ARR', ep_state: 'measured', belief: 0.72 },
    indicators: [
      { id: 'ind-1', title: 'ARR', readings: [{ value: 680 }], targets: [{ display_text: '>= 1000' }] },
    ],
    nodes: [
      { id: 'init-a', title: 'Enterprise Launch', tier: 1, ep_state: 'measured', belief: 0.76 },
      { id: 'init-b', title: 'Agency Partnerships', tier: 1, ep_state: 'absent' },
      { id: 'leaf-1', title: 'SAML SSO', tier: 2, status: 'delivered', goal_state: 'achieved', ep_state: 'measured', belief: 0.92 },
      { id: 'leaf-2', title: 'Workspace RBAC', tier: 2, ep_state: 'measured', belief: 0.81 },
    ],
    edges: [
      { id: 'e-1', from_id: 'init-a', to_id: 'g-1', predicate: 'addresses', mechanism: 'IMPL' },
      { id: 'e-2', from_id: 'init-b', to_id: 'g-1', predicate: 'addresses', mechanism: 'IMPL' },
      { id: 'e-3', from_id: 'g-1', to_id: 'init-a', predicate: 'hasPart' },
      { id: 'e-4', from_id: 'init-a', to_id: 'leaf-1', predicate: 'hasPart' },
      { id: 'e-5', from_id: 'init-a', to_id: 'leaf-2', predicate: 'hasPart' },
    ],
    zoomMode: 'Balanced',
  })

  const root = layout.nodes.find((n) => n.id === 'g-1')
  const initA = layout.nodes.find((n) => n.id === 'init-a')
  const leaf1 = layout.nodes.find((n) => n.id === 'leaf-1')
  assert.ok(root && initA && leaf1)
  assert.ok(root.y < initA.y && initA.y < leaf1.y, 'expected top-down tier separation')

  const metrics = computeLayoutMetrics(layout)
  assert.equal(metrics.behind, 0, `expected zero behind-card arrows: ${JSON.stringify(metrics.detail.behind)}`)
})

test('layoutGoalCascade routes skip-level diamond edges around tier-1 cards with zero occluded arrows', () => {
  const layout = layoutGoalCascade({
    root: { id: 'root', title: 'Zero-downtime releases', ep_state: 'measured', belief: 0.8 },
    nodes: [
      { id: 'm1', title: 'Canary rollouts', tier: 1 },
      { id: 'm2', title: 'Traffic shadowing', tier: 1 },
      { id: 'm3', title: 'Rollback probes', tier: 1 },
      { id: 'w1', title: 'Shared health webhook', tier: 2 },
    ],
    edges: [
      { id: 'e1', from_id: 'm1', to_id: 'root', predicate: 'addresses', mechanism: 'IMPL' },
      { id: 'e2', from_id: 'm2', to_id: 'root', predicate: 'addresses', mechanism: 'IMPL' },
      { id: 'e3', from_id: 'm3', to_id: 'root', predicate: 'addresses', mechanism: 'IMPL' },
      { id: 'e4', from_id: 'm1', to_id: 'w1', predicate: 'hasPart' },
      { id: 'e5', from_id: 'm3', to_id: 'w1', predicate: 'hasPart' },
      // Skip-level direct link with mitigation so it must be routed rather than hidden
      { id: 'e-skip', from_id: 'w1', to_id: 'root', predicate: 'addresses', mechanism: 'IMPL', mitigations: [{ id: 'mit-skip', reason: 'Needs cluster DNS' }] },
    ],
    relatedNeighbors: [
      { id: 'rel-1', title: 'Legacy deploy playbook', edge_label: 'Related' },
    ],
    showRelated: true,
  })

  assert.ok(layout.nodes.some((n) => n.id === 'rel-1' && n.isRelated))
  const metrics = computeLayoutMetrics(layout)
  assert.equal(metrics.behind, 0, `skip-level routing placed arrow behind card: ${JSON.stringify(metrics.detail.behind)}`)
})

test('layoutGoalCascade handles cyclic and bidirectional graphs without NaN or infinite loops', () => {
  const layout = layoutGoalCascade({
    root: { id: 'r', title: 'Core reliability' },
    nodes: [
      { id: 'a', title: 'Service A' },
      { id: 'b', title: 'Service B' },
      { id: 'c', title: 'Service C' },
    ],
    edges: [
      { id: 'e1', from_id: 'r', to_id: 'a', predicate: 'hasPart' },
      { id: 'e2', from_id: 'a', to_id: 'b', predicate: 'dependsOn', direction: '<->' },
      { id: 'e3', from_id: 'b', to_id: 'c', predicate: 'dependsOn' },
      { id: 'e4', from_id: 'c', to_id: 'a', predicate: 'dependsOn' },
      { id: 'self', from_id: 'b', to_id: 'b', predicate: 'related' },
    ],
  })

  for (const n of layout.nodes) {
    assert.ok(Number.isFinite(n.x) && Number.isFinite(n.y), `non-finite position on ${n.id}`)
  }
  const lin = computeLineage('b', layout.edges)
  assert.ok(lin.nodeIds.has('b') && lin.nodeIds.has('r'))
})

test('foldCompletedNodes collapses >= 3 delivered leaf items into a stub unless kept or unfolded', () => {
  const root = { id: 'g', title: 'Goal' }
  const nodes = [
    { id: 'd1', title: 'Delivered 1', status: 'delivered', goal_state: 'achieved' },
    { id: 'd2', title: 'Delivered 2', status: 'done' },
    { id: 'd3', title: 'Delivered 3', lifecycle_badge: 'Delivered' },
    { id: 'act', title: 'Open work', status: 'live' },
  ]
  const edges = [
    { id: 'e1', from_id: 'g', to_id: 'd1', predicate: 'hasPart' },
    { id: 'e2', from_id: 'g', to_id: 'd2', predicate: 'hasPart' },
    { id: 'e3', from_id: 'g', to_id: 'd3', predicate: 'hasPart' },
    { id: 'e4', from_id: 'g', to_id: 'act', predicate: 'hasPart' },
  ]

  const collapsed = foldCompletedNodes(root.id, nodes, edges)
  assert.equal(collapsed.stubs.length, 1)
  assert.equal(collapsed.stubs[0].count, 3)
  assert.deepEqual(collapsed.nodes.map((n) => n.id), ['act'])

  const kept = foldCompletedNodes(root.id, nodes, edges, { keepId: 'd2' })
  assert.deepEqual(kept.nodes.map((n) => n.id), ['d2', 'act'])

  const expanded = foldCompletedNodes(root.id, nodes, edges, { expandedGroups: new Set(['g']) })
  assert.equal(expanded.nodes.length, 4)
  assert.equal(expanded.stubs[0].open, true)
})

test('computeTransitiveImplied hides redundant IMPL links while keeping NAND and mitigated links', () => {
  const edges = [
    { id: 'a-b', from_id: 'a', to_id: 'b', mechanism: 'IMPL', predicate: 'addresses' },
    { id: 'b-c', from_id: 'b', to_id: 'c', mechanism: 'IMPL', predicate: 'addresses' },
    { id: 'a-c-impl', from_id: 'a', to_id: 'c', mechanism: 'IMPL', predicate: 'addresses' },
    { id: 'a-c-nand', from_id: 'a', to_id: 'c', mechanism: 'NAND', predicate: 'refutes' },
    {
      id: 'a-c-mit',
      from_id: 'a',
      to_id: 'c',
      mechanism: 'IMPL',
      predicate: 'addresses',
      mitigations: [{ id: 'm1', reason: 'Critical caveat' }],
    },
  ]
  const implied = computeTransitiveImplied(['a', 'b', 'c'], edges)
  assert.equal(implied.has('a-c-impl'), true)
  assert.equal(implied.has('a-c-nand'), false)
  assert.equal(implied.has('a-c-mit'), false)
})

test('layoutDecisionGraph renders depth-2 claims and wing mitigations hitting edge pills with zero occlusions', () => {
  const layout = layoutDecisionGraph({
    decision: { id: 'dec-1', title: 'Pick canary strategy', selected: ['opt-1'] },
    options: [{ id: 'opt-1', option_id: 'opt-1', title: 'Argo Rollouts', rank: 1, ep_state: 'measured', belief: 0.84 }],
    activeOption: { id: 'opt-1', option_id: 'opt-1', title: 'Argo Rollouts', rank: 1, ep_state: 'measured', belief: 0.84 },
    nodes: [
      { id: 'c1', title: 'Automated rollback cuts MTTR 60%', ep_state: 'measured', belief: 0.9 },
      { id: 'c2', title: 'Requires cluster CRD upgrade', ep_state: 'measured', belief: 0.72 },
      { id: 'sub1', title: 'Staging metrics lag under burst load', ep_state: 'measured', belief: 0.68 },
    ],
    edges: [
      {
        id: 'e1',
        from_id: 'c1',
        to_id: 'opt-1',
        mechanism: 'IMPL',
        display_label: 'Supports',
        mitigations: [{ id: 'mit-1', action_label: 'Mitigates relevance', magnitude: 'moderate', reason: 'DNS TTL delays detection' }],
      },
      {
        id: 'e2',
        from_id: 'c2',
        to_id: 'opt-1',
        mechanism: 'NAND',
        display_label: 'Refutes',
        mitigations: [{ id: 'mit-2', action_label: 'Mitigates relevance', magnitude: 'slight', reason: 'Helm handles CRDs automatically' }],
      },
      {
        id: 'e-sub',
        from_id: 'sub1',
        to_id: 'c1',
        mechanism: 'NAND',
        display_label: 'Refutes',
        mitigations: [],
      },
    ],
    mode: 'graph',
  })

  const opt = layout.nodes.find((n) => n.id === 'opt-1')
  const c1 = layout.nodes.find((n) => n.id === 'c1')
  const sub1 = layout.nodes.find((n) => n.id === 'sub1')
  assert.ok(opt && c1 && sub1)
  assert.ok(opt.y < c1.y && c1.y < sub1.y, 'depth-2 sub-claim must sit cleanly below its parent claim')
  assert.equal(layout.mitigations.length, 2)
  for (const m of layout.mitigations) {
    assert.ok(m.arrowD && m.arrowSegs?.length === 1)
    const endPt = m.arrowSegs[0][3]
    assert.equal(Math.round(endPt.y), Math.round(m.edge.pillY))
  }

  const metrics = computeLayoutMetrics(layout)
  assert.equal(metrics.behind, 0, `unexpected occluded edges: ${JSON.stringify(metrics.detail.behind)}`)
})

test('computeInitialViewport enforces READABLE_ZOOM floor on large canvases', () => {
  const largeLayout = {
    width: 2400,
    height: 1500,
    nodes: [
      { id: 'r', x: 1000, y: 40, w: 296, h: 140 },
      { id: 'far', x: 2000, y: 1200, w: 226, h: 120 },
    ],
    focalIds: ['r'],
  }
  const vp = computeInitialViewport({ layout: largeLayout, roomWidth: 900, roomHeight: 520 })
  assert.ok(vp.k >= READABLE_ZOOM, `expected zoom >= ${READABLE_ZOOM}, got ${vp.k}`)
})

test('layoutGoalsOverview arranges connected hierarchy above standalone rows with zero edge occlusions', () => {
  const empty = layoutGoalsOverview({ goals: [] })
  assert.deepEqual(empty.nodes, [])

  const layout = layoutGoalsOverview({
    goals: [
      { id: 'g-parent', title: 'Platform Reliability', ep_state: 'measured', belief: 0.8 },
      { id: 'g-child', title: 'Zero-downtime releases', ep_state: 'measured', belief: 0.72 },
      { id: 'g-solo-1', title: 'Solo Objective A', ep_state: 'absent' },
      { id: 'g-solo-2', title: 'Solo Objective B', ep_state: 'absent' },
    ],
    edges: [
      { id: 'ge-1', from_id: 'g-parent', to_id: 'g-child', predicate: 'hasPart', epistemic: false },
    ],
  })

  const parent = layout.nodes.find((n) => n.id === 'g-parent')
  const child = layout.nodes.find((n) => n.id === 'g-child')
  const solo1 = layout.nodes.find((n) => n.id === 'g-solo-1')
  const solo2 = layout.nodes.find((n) => n.id === 'g-solo-2')
  assert.ok(parent && child && solo1 && solo2)
  assert.ok(parent.y < child.y, 'connected parent goal must sit above child goal')
  assert.ok(solo1.y > child.y && solo2.y === solo1.y, 'standalone goals should sit in a neat row below')
  assert.equal(computeLayoutMetrics(layout).behind, 0)
})

test('layoutDecisionGraph anchors on the Decision node when options is empty and lays out direct claims', () => {
  const layout = layoutDecisionGraph({
    decision: {
      id: 'dec-0',
      decision_id: 'dec-0',
      title: 'Return None on invalid pagination cursor',
      description: 'Avoid raising ValueError on malformed cursors',
      selected: [],
    },
    options: [],
    activeOption: null,
    nodes: [
      { id: 'cl-1', title: 'Upstream clients handle null cleanly', ep_state: 'measured', belief: 0.8 },
    ],
    edges: [
      { id: 'e-dec', from_id: 'cl-1', to_id: 'dec-0', mechanism: 'IMPL', display_label: 'Supports', mitigations: [] },
    ],
    mode: 'graph',
  })

  const decNode = layout.nodes.find((n) => n.id === 'dec-0')
  const claimNode = layout.nodes.find((n) => n.id === 'cl-1')
  assert.ok(decNode && claimNode)
  assert.equal(decNode.role, 'decision')
  assert.equal(claimNode.role, 'claim')
  assert.ok(decNode.y < claimNode.y)
  assert.equal(computeLayoutMetrics(layout).behind, 0)
})

test('layoutGoalsOverview orients child->parent goal edges so the parent sits above the child', () => {
  const layout = layoutGoalsOverview({
    goals: [
      { id: 'g-parent', title: 'Platform Reliability', ep_state: 'measured', belief: 0.8 },
      { id: 'g-child', title: 'Zero-downtime releases', ep_state: 'measured', belief: 0.72 },
    ],
    edges: [
      { id: 'ge-1', from_id: 'g-child', to_id: 'g-parent', predicate: 'addresses', direction: '->', epistemic: true },
    ],
  })
  const parent = layout.nodes.find((n) => n.id === 'g-parent')
  const child = layout.nodes.find((n) => n.id === 'g-child')
  assert.ok(parent && child)
  assert.ok(parent.y < child.y, 'parent addressed by child goal must sit above the child')
})

test('layoutDecisionGraph does not promote the Decision id into a bogus claim card', () => {
  const layout = layoutDecisionGraph({
    decision: { id: 'dec-1', decision_id: 'dec-1', title: 'Pick option A', selected: [] },
    options: [{ id: 'opt-1', option_id: 'opt-1', title: 'Option A', ep_state: 'measured', belief: 0.7 }],
    activeOption: { id: 'opt-1', option_id: 'opt-1', title: 'Option A', ep_state: 'measured', belief: 0.7 },
    nodes: [
      { id: 'cl-1', title: 'Supporting claim', ep_state: 'measured', belief: 0.8 },
    ],
    edges: [
      { id: 'e-1', from_id: 'cl-1', to_id: 'opt-1', mechanism: 'IMPL', display_label: 'Supports', mitigations: [] },
      { id: 'e-2', from_id: 'cl-1', to_id: 'dec-1', mechanism: 'NAND', display_label: 'Refutes', mitigations: [] },
    ],
    mode: 'graph',
  })
  assert.ok(layout.nodes.some((n) => n.id === 'opt-1'), 'focus option should render')
  assert.ok(layout.nodes.some((n) => n.id === 'cl-1'), 'direct claim should render')
  assert.ok(!layout.nodes.some((n) => n.id === 'dec-1' && n.role === 'claim'), 'decision must not become a bogus claim card')
})
