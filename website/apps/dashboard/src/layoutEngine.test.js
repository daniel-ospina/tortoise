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
  layoutEntityNeighborhood,
  layoutGoalCascade,
  layoutGoalsOverview,
  layoutModelBlueprint,
  layoutModelInstances,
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
        mitigations: [{ id: 'mit-1', action_label: 'Lowers relevance', magnitude: 'moderate', reason: 'DNS TTL delays detection' }],
      },
      {
        id: 'e2',
        from_id: 'c2',
        to_id: 'opt-1',
        mechanism: 'NAND',
        display_label: 'Refutes',
        mitigations: [{ id: 'mit-2', action_label: 'Lowers relevance', magnitude: 'slight', reason: 'Helm handles CRDs automatically' }],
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

test('computeInitialViewport anchors un-focused oversized pyramid layouts on the top populated band', () => {
  const top1 = { id: 'top-1', x: 1600, y: 32, w: 220, h: 110 }
  const layout = {
    width: 4000,
    height: 1600,
    nodes: [
      top1,
      { id: 'top-2', x: 1860, y: 32, w: 220, h: 110 },
      { id: 'low-left', x: 32, y: 700, w: 220, h: 110 },
      { id: 'low-right', x: 3700, y: 700, w: 220, h: 110 },
    ],
    focalIds: [],
  }
  const vp = computeInitialViewport({ layout, roomWidth: 900, roomHeight: 520 })
  assert.equal(vp.k, READABLE_ZOOM)
  const sx = vp.x + top1.x * vp.k
  const sy = vp.y + top1.y * vp.k
  assert.ok(sx >= 0 && sx + top1.w * vp.k <= 900, `top-1 x out of view: sx=${sx}, right=${sx + top1.w * vp.k}`)
  assert.ok(sy >= 0 && sy + top1.h * vp.k <= 520, `top-1 y out of view: sy=${sy}, bottom=${sy + top1.h * vp.k}`)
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

test('layoutModelBlueprint ranks structural layers while keeping feedback loops non-rank and behind === 0', () => {
  const layout = layoutModelBlueprint({
    kinds: [
      { canonical_kind: 'product-strategy:product', kind_label: 'Product', family: 'offering', count: 2 },
      { canonical_kind: 'product-strategy:feature', kind_label: 'Feature', family: 'offering', count: 4 },
      { canonical_kind: 'dev:issue', kind_label: 'Issue', family: 'execution', count: 12 },
      { canonical_kind: 'dev:bug', kind_label: 'Bug', family: 'problem', count: 3 },
      { canonical_kind: 'core:team', kind_label: 'Team', family: 'actor', count: 2 },
    ],
    edges: [
      { from_kind: 'product-strategy:product', to_kind: 'product-strategy:feature', predicate: 'hasPart', semantics: 'hasPart', visual_role: 'containment', containment_dir: 'parent_to_child', display_label: 'Includes', edge_count: 4 },
      { from_kind: 'dev:issue', to_kind: 'product-strategy:feature', predicate: 'realises', semantics: 'realises', visual_role: 'flow', direction: '->', display_label: 'Implements', edge_count: 5 },
      { from_kind: 'dev:bug', to_kind: 'product-strategy:product', predicate: 'causes', semantics: 'causes', visual_role: 'feedback', is_back_edge: true, display_label: 'Causes', edge_count: 2 },
    ],
    showFeedback: true,
  })
  const product = layout.nodes.find((n) => n.id === 'product-strategy:product')
  const feature = layout.nodes.find((n) => n.id === 'product-strategy:feature')
  const team = layout.nodes.find((n) => n.id === 'core:team')
  assert.ok(product && feature && team)
  assert.ok(product.y < feature.y, 'parent kind should sit above contained child kind')
  assert.ok(team.y > feature.y, 'standalone kind should sit in a balanced row below connected blueprint')
  const metrics = computeLayoutMetrics(layout)
  assert.equal(metrics.behind, 0, `expected zero behind-card arrows: ${JSON.stringify(metrics.detail.behind)}`)

  const hiddenFb = layoutModelBlueprint({
    kinds: [
      { canonical_kind: 'product-strategy:product', kind_label: 'Product', family: 'offering', count: 2 },
      { canonical_kind: 'dev:bug', kind_label: 'Bug', family: 'problem', count: 3 },
    ],
    edges: [
      { from_kind: 'dev:bug', to_kind: 'product-strategy:product', predicate: 'causes', semantics: 'causes', visual_role: 'feedback', display_label: 'Causes', edge_count: 2 },
    ],
    showFeedback: false,
  })
  assert.equal(hiddenFb.edges.length, 0)
})

test('layoutModelInstances and layoutEntityNeighborhood orient parents above focal and children below', () => {
  const nb = layoutEntityNeighborhood({
    entity: { id: 'feat-1', title: 'Checkout Flow', kind_label: 'Feature', family: 'offering', owners: [{ id: 'team-1', title: 'Payments Team' }] },
    nodes: [
      { id: 'prod-1', title: 'Core Commerce', kind_label: 'Product', family: 'offering' },
      { id: 'api-1', title: 'Checkout API', kind_label: 'Api', family: 'offering' },
      { id: 'bug-1', title: 'Card retry timeout', kind_label: 'Bug', family: 'problem' },
    ],
    edges: [
      { id: 'e1', from_id: 'prod-1', to_id: 'feat-1', predicate: 'hasPart', semantics: 'hasPart', visual_role: 'containment', containment_dir: 'parent_to_child', display_label: 'Includes' },
      { id: 'e2', from_id: 'feat-1', to_id: 'api-1', predicate: 'dependsOn', semantics: 'dependsOn', visual_role: 'gate', display_label: 'Depends on' },
      { id: 'e3', from_id: 'bug-1', to_id: 'feat-1', predicate: 'causes', semantics: 'causes', visual_role: 'feedback', display_label: 'Causes' },
    ],
  })
  const prod = nb.nodes.find((n) => n.id === 'prod-1')
  const focal = nb.nodes.find((n) => n.id === 'feat-1')
  const api = nb.nodes.find((n) => n.id === 'api-1')
  assert.ok(prod && focal && api)
  assert.ok(prod.y < focal.y && focal.y < api.y)
  assert.equal(computeLayoutMetrics(nb).behind, 0)

  const inst = layoutModelInstances({
    instances: [
      { id: 'prog-1', title: 'Alpha Program', kind_label: 'Program', family: 'execution' },
      { id: 'inv-1', title: 'Fund Stake Alpha', kind_label: 'Investment', family: 'offering' },
    ],
    edges: [
      { id: 'e-po', from_id: 'prog-1', to_id: 'inv-1', predicate: 'partOf', semantics: 'hasPart', visual_role: 'containment', containment_dir: 'child_to_parent', display_label: 'Part of' },
    ],
  })
  const inv = inst.nodes.find((n) => n.id === 'inv-1')
  const prog = inst.nodes.find((n) => n.id === 'prog-1')
  assert.ok(inv && prog && inv.y < prog.y, 'many_to_one partOf places parent investment above program')
  assert.equal(computeLayoutMetrics(inst).behind, 0)
})

test('layoutModelBlueprint packs multiple disconnected components compactly with behind === 0', () => {
  const kinds = []
  const edges = []
  for (let i = 0; i < 8; i++) {
    const a = `p${i}:alpha`
    const b = `p${i}:beta`
    kinds.push(
      { canonical_kind: a, kind_label: `Alpha ${i}`, family: 'offering', count: 1 },
      { canonical_kind: b, kind_label: `Beta ${i}`, family: 'execution', count: 1 },
    )
    edges.push({
      from_kind: a,
      to_kind: b,
      predicate: 'hasPart',
      semantics: 'hasPart',
      visual_role: 'containment',
      containment_dir: 'parent_to_child',
      display_label: 'Includes',
      edge_count: 1,
    })
  }
  const layout = layoutModelBlueprint({ kinds, edges, showFeedback: true })
  assert.equal(layout.nodes.length, 16)
  assert.ok(layout.width <= 1500, `expected compact packed width <= 1500, got ${layout.width}`)
  assert.equal(computeLayoutMetrics(layout).behind, 0)
})

test('layoutGoalCascade reserves height for direct orphan targets with behind === 0', () => {
  const base = layoutGoalCascade({
    root: { id: 'g-1', title: 'Fast Checkout', ep_state: 'measured', belief: 0.8 },
    indicators: [],
    targets: [],
    nodes: [{ id: 'w-1', title: 'Edge Cache', tier: 1, ep_state: 'absent' }],
    edges: [{ id: 'e-1', from_id: 'g-1', to_id: 'w-1', predicate: 'hasPart', display_label: 'Includes' }],
  })
  const withTargets = layoutGoalCascade({
    root: { id: 'g-1', title: 'Fast Checkout', ep_state: 'measured', belief: 0.8 },
    indicators: [],
    targets: [
      { id: 't-1', display_text: 'Under 1.5s p95' },
      { id: 't-2', display_text: '99.95% uptime' },
    ],
    nodes: [{ id: 'w-1', title: 'Edge Cache', tier: 1, ep_state: 'absent' }],
    edges: [{ id: 'e-1', from_id: 'g-1', to_id: 'w-1', predicate: 'hasPart', display_label: 'Includes' }],
  })
  const baseRoot = base.nodes.find((n) => n.id === 'g-1')
  const tgtRoot = withTargets.nodes.find((n) => n.id === 'g-1')
  // Rendering targets must grow the root card to hold them and never route an edge behind a card.
  assert.equal(withTargets.nodes.length, base.nodes.length)
  assert.ok(tgtRoot.h > baseRoot.h, `expected room for orphan target rows on the root card (${tgtRoot.h} <= ${baseRoot.h})`)
  assert.ok(withTargets.height >= base.height, 'canvas height must accommodate the target rows')
  assert.equal(computeLayoutMetrics(withTargets).behind, 0)
})
