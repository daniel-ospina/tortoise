import { describe, test, expect, vi, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/react'
import {
  BusinessSpineView,
  ClarifyDrawer,
  DriftDrawer,
  GoalCascadeMap,
  DecisionArgumentGraph,
  ConnectComposer,
  HistoryDrawer,
  SpatialEdges,
  isMitigableEdge,
  DecisionRankingCard,
  GoalCascadeCard,
  EntitySummaryCard,
  SpatialCanvas,
} from './sense-making-ui/index.js'
import { MapView } from './MapView.jsx'

afterEach(() => {
  cleanup()
})

function makeCascadeFixture(overrides = {}) {
  return {
    root: {
      id: 'goal-1',
      title: 'Zero-downtime releases',
      kind: 'core:goal',
      kind_label: 'Goal',
      layer: 'Object',
      status: 'live',
      is_draft: false,
      is_terminal: false,
      goal_state: 'active',
      ep_state: 'measured',
      belief: 0.78,
      belief_label: '78% confidence',
      measurement_status: 'met',
      why: {
        support_chain: [{ point_id: 'claim-sup-1', label: 'Canary rollout verified' }],
        assessment: [{ judgement_id: 'jdg-1', state: 'met' }],
      },
    },
    measurement_status: 'met',
    indicators: [
      {
        id: 'ind-1',
        title: 'Change failure rate',
        kind: 'dev:doraMetric',
        kind_label: 'DORA metric',
        feed: { source_type: 'github', feed_slug: 'deployments', source_id: 'src-gh', source_title: 'GitHub Deployments' },
        targets: [
          {
            id: 'tgt-1',
            title: 'Keep CFR <= 5%',
            comparator: '<=',
            threshold: 5,
            dwell: 2,
            display_text: '<= 5 (dwell 2)',
          },
        ],
        readings: [{ reading_id: 'rd-1', value: 2.1, raw_value: '2.1%', unit: '%', started_at: '2026-12-15T10:00:00Z' }],
        assessment: { state: 'met' },
      },
    ],
    targets: [],
    nodes: [
      {
        id: 'init-1',
        title: 'Automated canary gates',
        kind: 'core:Project',
        kind_label: 'Initiative',
        layer: 'Object',
        status: 'live',
        is_draft: false,
        goal_state: 'active',
        ep_state: 'absent',
        belief: null,
        belief_label: 'Unmeasured',
        depth: 1,
        has_more_children: true,
        child_count: 2,
      },
      {
        id: 'init-draft',
        title: 'Shadow traffic replay',
        kind: 'core:Project',
        kind_label: 'Initiative',
        layer: 'Object',
        status: 'draft',
        is_draft: true,
        ep_state: 'baseline',
        belief: 0.5,
        belief_label: 'Starting estimate',
        depth: 1,
        has_more_children: false,
        child_count: 0,
      },
    ],
    edges: [
      {
        id: 'edge-1',
        from_id: 'init-1',
        to_id: 'goal-1',
        predicate: 'addresses',
        display_label: 'Addresses goal',
        mechanism: 'IMPL',
        edge_kind: 'operator',
        operator_id: 'op-1',
        signal_label: 'Supports goal (0.82)',
        mitigations: [],
      },
      {
        id: 'edge-2',
        from_id: 'init-draft',
        to_id: 'goal-1',
        predicate: 'addresses',
        display_label: 'Addresses goal',
        mechanism: 'IMPL',
        epistemic: true,
        edge_kind: 'direct',
        operator_id: null,
        signal_label: 'Unverified direct link',
        mitigations: [],
      },
    ],
    related_neighbors: [
      {
        id: 'rel-1',
        title: 'Legacy release playbook',
        kind: 'core:Project',
        kind_label: 'Initiative',
        epistemic: false,
        edge_label: 'Related',
      },
    ],
    parent_contexts: [
      { id: 'goal-parent', title: 'Platform Reliability 2027', kind_label: 'Goal', measurement_status: 'met' },
    ],
    related_decisions: [
      { id: 'dec-1', title: 'Pick canary controller', is_finished: false, is_concluded: false },
    ],
    topics: ['Delivery Speed', 'Safety'],
    capabilities: { can_write: true },
    ...overrides,
  }
}

function makeDecisionFixture(overrides = {}) {
  return {
    decision: {
      id: 'dec-1',
      decision_id: 'dec-1',
      title: 'Pick canary controller',
      is_finished: false,
      is_concluded: false,
      selected: ['opt-1'],
    },
    options: [
      {
        id: 'opt-1',
        option_id: 'opt-1',
        title: 'Argo Rollouts',
        kind_label: 'Option',
        rank: 1,
        role: 'primary',
        confidence: 0.84,
        ep_state: 'measured',
        belief_label: '84% scenario confidence',
        signal_label: 'Strong weighted support (0.84)',
      },
      {
        id: 'opt-2',
        option_id: 'opt-2',
        title: 'Manual nginx weight edits',
        kind_label: 'Option',
        rank: 2,
        role: 'alternative',
        confidence: null,
        ep_state: 'absent',
        belief_label: 'Unmeasured',
        signal_label: 'Weighted objections outweigh support',
      },
    ],
    nodes: [
      {
        id: 'claim-sup',
        title: 'Automated metric rollback cuts MTTR by 60%',
        kind: 'statement',
        kind_label: 'Claim',
        ep_state: 'measured',
        belief: 0.9,
        belief_label: '90% confidence',
        sources: [{ id: 'src-1', title: 'SRE benchmark report', url: 'https://example.com/sre' }],
      },
      {
        id: 'claim-ref',
        title: 'Requires cluster CRD upgrade',
        kind: 'statement',
        kind_label: 'Claim',
        ep_state: 'measured',
        belief: 0.72,
        belief_label: '72% confidence',
      },
    ],
    edges: [
      {
        id: 'e-sup',
        from_id: 'claim-sup',
        to_id: 'opt-1',
        mechanism: 'IMPL',
        display_label: 'Supports',
        signal_label: 'High weighted support',
        signal_weight: 0.86,
        operator_id: 'op-sup-1',
        mitigations: [
          {
            id: 'mit-1',
            reason: 'Staging metrics lag by 45 seconds',
            charge: 'decrease',
            magnitude: 'moderate',
            action_label: 'Mitigates relevance',
            effective_factor: 0.65,
          },
        ],
      },
      {
        id: 'e-ref',
        from_id: 'claim-ref',
        to_id: 'opt-1',
        mechanism: 'NAND',
        display_label: 'In tension with',
        signal_label: 'Moderate concern',
        signal_weight: 0.35,
        operator_id: 'op-ref-1',
        mitigations: [],
      },
    ],
    affected_goals: [{ id: 'goal-1', title: 'Zero-downtime releases' }],
    ranking_unavailable: false,
    ranking_error: null,
    capabilities: { can_write: true },
    ...overrides,
  }
}

describe('GoalCascadeMap', () => {
  test('renders 3-tier spatial cascade, orthogonal axes, honest unmeasured/prior labels, zoom parent contexts, and handoffs', () => {
    const onZoom = vi.fn()
    const onOpenDecision = vi.fn()
    const onOpenHistory = vi.fn()
    render(
      <GoalCascadeMap
        cascade={makeCascadeFixture()}
        canWrite={true}
        onZoom={onZoom}
        onOpenDecision={onOpenDecision}
        onOpenHistory={onOpenHistory}
      />,
    )

    expect(screen.getByText('Zero-downtime releases')).toBeTruthy()
    expect(screen.getByText('Automated canary gates')).toBeTruthy()
    expect(screen.getByText('Unmeasured')).toBeTruthy()
    expect(screen.getByText('Starting estimate')).toBeTruthy()
    expect(screen.getByText(/Change failure rate/)).toBeTruthy()
    expect(screen.getByText(/Platform Reliability 2027/)).toBeTruthy()

    // Orthogonal axis markers present without conflating Status / Measurement / Confidence
    expect(screen.getAllByText(/Measurement/i).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/Confidence/i).length).toBeGreaterThan(0)

    // Related items hidden unless toggled, Drafts toggleable
    expect(screen.queryByText('Legacy release playbook')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /Related/i }))
    expect(screen.getByText('Legacy release playbook')).toBeTruthy()

    // Clicking a card opens the pinned side inspector and applies causal dimming to non-lineage cards
    fireEvent.click(screen.getByRole('article', { name: 'Automated canary gates' }))
    expect(screen.getByLabelText('Inspector panel')).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Shadow traffic replay' }).className).toContain('sm-dimmed')

    // Zoom cue triggers onZoom
    fireEvent.click(screen.getByRole('button', { name: /Zoom into Automated canary gates/i }))
    expect(onZoom).toHaveBeenCalledWith('init-1')

    // Decision handoff
    fireEvent.click(screen.getByRole('button', { name: /Pick canary controller/i }))
    expect(onOpenDecision).toHaveBeenCalledWith('dec-1')
  })

  test('auto-folds >= 3 delivered leaf initiatives into a compact stub that expands on click', () => {
    const cascade = makeCascadeFixture({
      nodes: [
        { id: 'd1', title: 'Delivered gate A', kind_label: 'Work', status: 'delivered', goal_state: 'achieved', depth: 1 },
        { id: 'd2', title: 'Delivered gate B', kind_label: 'Work', status: 'delivered', goal_state: 'achieved', depth: 1 },
        { id: 'd3', title: 'Delivered gate C', kind_label: 'Work', status: 'delivered', goal_state: 'achieved', depth: 1 },
        { id: 'act-1', title: 'Active initiative', kind_label: 'Initiative', status: 'live', ep_state: 'absent', belief_label: 'Unmeasured', depth: 1 },
      ],
      edges: [
        { id: 'ed1', from_id: 'd1', to_id: 'goal-1', predicate: 'addresses', mechanism: 'IMPL' },
        { id: 'ed2', from_id: 'd2', to_id: 'goal-1', predicate: 'addresses', mechanism: 'IMPL' },
        { id: 'ed3', from_id: 'd3', to_id: 'goal-1', predicate: 'addresses', mechanism: 'IMPL' },
        { id: 'ed4', from_id: 'act-1', to_id: 'goal-1', predicate: 'addresses', mechanism: 'IMPL' },
      ],
    })
    render(<GoalCascadeMap cascade={cascade} canWrite={false} />)
    expect(screen.queryByText('Delivered gate A')).toBeNull()
    const stubBtn = screen.getByRole('button', { name: /3 delivered/i })
    fireEvent.click(stubBtn)
    expect(screen.getByText('Delivered gate A')).toBeTruthy()
    expect(screen.getByText('Delivered gate C')).toBeTruthy()
  })

  test('supports indicator+target+feed creation, inline edit, publish, retract with confirmation, and hides mutations when canWrite=false', async () => {
    const onCreateTarget = vi.fn().mockResolvedValue({ ok: true })
    const onPatchEntity = vi.fn().mockResolvedValue({ ok: true })
    const onPromoteEntity = vi.fn().mockResolvedValue({ ok: true })
    const onRetractEntity = vi.fn().mockResolvedValue({ ok: true })

    const { rerender } = render(
      <GoalCascadeMap
        cascade={makeCascadeFixture()}
        canWrite={true}
        feeds={{
          connected: [{ source_type: 'github', feed_slug: 'deployments', name: 'GitHub Deployments' }],
          catalog: [{ key: 'pagerduty', name: 'PagerDuty Incidents', active: true }],
        }}
        onCreateTarget={onCreateTarget}
        onPatchEntity={onPatchEntity}
        onPromoteEntity={onPromoteEntity}
        onRetractEntity={onRetractEntity}
      />,
    )

    // Open Focal goal pinned side inspector
    fireEvent.click(screen.getByRole('region', { name: 'Focal goal' }))
    fireEvent.click(screen.getByRole('button', { name: /\+ Add target/i }))
    fireEvent.change(screen.getByLabelText(/Indicator name/i), { target: { value: 'Lead time for changes' } })
    fireEvent.change(screen.getByLabelText(/Threshold/i), { target: { value: '24' } })
    fireEvent.click(screen.getByRole('button', { name: /Save target/i }))

    await waitFor(() => expect(onCreateTarget).toHaveBeenCalledTimes(1))
    expect(onCreateTarget.mock.calls[0][1]).toMatchObject({
      indicator_name: 'Lead time for changes',
      threshold: 24,
    })

    // Publish draft initiative directly on card
    fireEvent.click(screen.getByRole('button', { name: /Publish/i }))
    await waitFor(() => expect(onPromoteEntity).toHaveBeenCalledWith('init-draft'))

    // Retract shows 2-step confirmation inside inspector and honest non-undo banner (ONTOLOGY §4.3)
    fireEvent.click(screen.getByRole('button', { name: 'Retract' }))
    fireEvent.click(screen.getByRole('button', { name: 'Confirm retract' }))
    await waitFor(() => expect(onRetractEntity).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(screen.getByText(/retracted and archived/i)).toBeTruthy())
    expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull()

    // Read-only mode strips all write buttons cleanly
    rerender(<GoalCascadeMap cascade={makeCascadeFixture()} canWrite={false} />)
    expect(screen.getByText(/Read-only view/i)).toBeTruthy()
    expect(screen.queryByRole('button', { name: /\+ Add target/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /Publish/i })).toBeNull()
  })

  test('a rejected retract reports an error and never claims the item was retracted', async () => {
    const onRetractEntity = vi.fn().mockRejectedValue(new Error('Forbidden: key lacks graphs:write'))
    render(
      <GoalCascadeMap
        cascade={makeCascadeFixture()}
        canWrite={true}
        onRetractEntity={onRetractEntity}
      />,
    )

    fireEvent.click(screen.getByRole('region', { name: 'Focal goal' }))
    fireEvent.click(screen.getByRole('button', { name: 'Retract' }))
    fireEvent.click(screen.getByRole('button', { name: 'Confirm retract' }))

    await waitFor(() => expect(screen.getByText(/graphs:write/i)).toBeTruthy())
    expect(screen.queryByText(/retracted and archived/i)).toBeNull()
    expect(screen.getByRole('button', { name: 'Confirm retract' })).toBeTruthy()
  })

  test('renders the backend no_target measurement status as honest copy, never the raw token', () => {
    const fixture = makeCascadeFixture({ measurement_status: 'no_target' })
    fixture.root = { ...fixture.root, measurement_status: 'no_target' }
    const { container } = render(<GoalCascadeMap cascade={fixture} canWrite={false} />)

    expect(screen.getAllByText('No target yet').length).toBeGreaterThan(0)
    expect(container.textContent).not.toContain('no_target')
  })
})

describe('DecisionArgumentGraph', () => {
  test('renders weighted argument graph (zero +2/-1 counts), edge mitigations with + cue, ranking banner, and read-only gating', () => {
    const onChoose = vi.fn()
    const onPromoteOption = vi.fn()
    const onMitigateEdge = vi.fn()

    const fixture = makeDecisionFixture({
      ranking_unavailable: true,
      ranking_error: 'Option B lacks calibrated evidence',
    })

    const { container, rerender } = render(
      <DecisionArgumentGraph
        decisionGraph={fixture}
        canWrite={true}
        onChooseOption={onChoose}
        onPromoteOption={onPromoteOption}
        onMitigateEdge={onMitigateEdge}
      />,
    )

    expect(screen.getByText('Pick canary controller')).toBeTruthy()
    expect(screen.getByText('Argo Rollouts')).toBeTruthy()
    expect(screen.getByText(/Option B lacks calibrated evidence/)).toBeTruthy()
    expect(container.textContent).not.toMatch(/\+\d+\s*\/\s*-\d+/)
    expect(screen.getByText(/Staging metrics lag by 45 seconds/)).toBeTruthy()

    // Edge mitigation + button invokes handler
    fireEvent.click(screen.getAllByRole('button', { name: /Adjust relevance|\+/i })[0])
    expect(onMitigateEdge).toHaveBeenCalled()

    // Choose option + promote to goal
    fireEvent.click(screen.getAllByRole('button', { name: /Choose/i })[0])
    expect(onChoose).toHaveBeenCalledWith('opt-1')
    fireEvent.click(screen.getByRole('button', { name: /Create Initiative under Goal/i }))
    expect(onPromoteOption).toHaveBeenCalledWith('opt-1', 'goal-1')

    // All Options comparison toggle works cleanly
    fireEvent.click(screen.getByRole('button', { name: /All Options/i }))
    expect(screen.getByText('Manual nginx weight edits')).toBeTruthy()

    // Read-only hides write buttons
    rerender(<DecisionArgumentGraph decisionGraph={makeDecisionFixture()} canWrite={false} />)
    expect(screen.queryByRole('button', { name: /Create Initiative under Goal/i })).toBeNull()
  })

  test('renders depth-2 claim-on-claim sub-arguments and floating edge-level mitigation card', () => {
    const base = makeDecisionFixture()
    base.nodes.push({
      id: 'claim-sub',
      title: 'Canary analysis runs on dedicated metrics store',
      kind: 'statement',
      kind_label: 'Claim',
      ep_state: 'measured',
      belief: 0.85,
      belief_label: '85% confidence',
    })
    base.edges.push({
      id: 'e-sub',
      from_id: 'claim-sub',
      to_id: 'claim-sup',
      mechanism: 'IMPL',
      display_label: 'Supports',
      operator_id: 'op-sub',
      mitigations: [],
    })

    const { container } = render(<DecisionArgumentGraph decisionGraph={base} canWrite={true} />)
    expect(screen.getByText('Canary analysis runs on dedicated metrics store')).toBeTruthy()
    const mitCard = container.querySelector('.sm-node-mitigation')
    expect(mitCard).toBeTruthy()
    expect(mitCard.textContent).toContain('Staging metrics lag by 45 seconds')
    expect(screen.getByRole('button', { name: 'Supports', exact: false })).toBeTruthy()
  })
})

describe('SpatialEdges', () => {
  test('offers Adjust relevance on IMPL and structural-predicate coherence operators, never neutral predicates even on coherence', () => {
    const onMitigateEdge = vi.fn()
    render(
      <SpatialEdges
        edges={[
          { id: 'e-impl', from_id: 'a', to_id: 'b', mechanism: 'IMPL', display_label: 'Supports', mitigations: [] },
          { id: 'e-serves', operator_id: 'op-srv', from_id: 'a', to_id: 'c', edge_class: 'structural', predicate: 'serves', mechanism: 'coherence', display_label: 'Serves', mitigations: [] },
          { id: 'e-decomp', operator_id: 'op-dec', from_id: 'a', to_id: 'd', edge_class: 'structural', predicate: 'decomposesInto', mechanism: 'coherence', display_label: 'Decomposes into', mitigations: [] },
          { id: 'e-dep', operator_id: 'op-dep', from_id: 'a', to_id: 'e', edge_class: 'structural', predicate: 'dependsOn', mechanism: 'coherence', display_label: 'Depends on', mitigations: [] },
          { id: 'e-owned', from_id: 'a', to_id: 'f', edge_class: 'structural', predicate: 'ownedBy', mechanism: null, display_label: 'Owned by', mitigations: [] },
          { id: 'e-owned-coh', operator_id: 'op-own-coh', from_id: 'a', to_id: 'h', predicate: 'ownedBy', mechanism: 'coherence', display_label: 'Owned by coherence', mitigations: [] },
          { id: 'e-rel-coh', operator_id: 'op-rel-coh', from_id: 'a', to_id: 'i', predicate: 'related', mechanism: 'coherence', display_label: 'Related coherence', mitigations: [] },
          { id: 'e-rel', from_id: 'a', to_id: 'g', mechanism: 'related', predicate: 'related', display_label: 'Related', mitigations: [] },
          { id: 'e-neutral-coh', operator_id: 'op-neut-coh', from_id: 'a', to_id: 'j', predicate: 'coherence', mechanism: 'coherence', direction: '-', display_label: 'Neutral coherence', mitigations: [] },
          { id: 'e-neutral-impl', operator_id: 'op-neut-impl', from_id: 'a', to_id: 'k', mechanism: 'IMPL', direction: '-', display_label: 'Neutral IMPL', mitigations: [] },
          { id: 'e-funds-coh', operator_id: 'op-funds-coh', from_id: 'a', to_id: 'l', predicate: 'funds', mechanism: 'coherence', direction: '->', display_label: 'Funds coherence', mitigations: [] },
        ]}
        positions={{
          a: { x: 10, y: 10 },
          b: { x: 200, y: 10 },
          c: { x: 200, y: 60 },
          d: { x: 200, y: 110 },
          e: { x: 200, y: 160 },
          f: { x: 200, y: 210 },
          g: { x: 200, y: 260 },
          h: { x: 200, y: 310 },
          i: { x: 200, y: 360 },
          j: { x: 200, y: 410 },
          k: { x: 200, y: 460 },
          l: { x: 200, y: 510 },
        }}
        canWrite={true}
        onMitigateEdge={onMitigateEdge}
      />,
    )

    expect(screen.getByText('Serves')).toBeTruthy()
    expect(screen.getByText('Decomposes into')).toBeTruthy()
    expect(screen.getByText('Depends on')).toBeTruthy()
    expect(screen.getByText('Owned by coherence')).toBeTruthy()
    expect(screen.getByText('Related coherence')).toBeTruthy()
    expect(screen.getByText('Neutral coherence')).toBeTruthy()
    expect(screen.getByText('Neutral IMPL')).toBeTruthy()
    expect(screen.getByText('Funds coherence')).toBeTruthy()
    expect(isMitigableEdge({ mechanism: 'coherence', direction: ' - ' })).toBe(true)
    expect(isMitigableEdge({ mechanism: 'coherence', direction: '-' })).toBe(false)
    expect(isMitigableEdge({ mechanism: 'coherence', predicate: 'transacts', direction: '->' })).toBe(false)
    const buttons = screen.getAllByRole('button', { name: /Adjust relevance/i })
    expect(buttons).toHaveLength(4)
    fireEvent.click(buttons[0])
    expect(onMitigateEdge).toHaveBeenCalledWith(expect.objectContaining({ mechanism: 'IMPL' }))
    fireEvent.click(buttons[1])
    expect(onMitigateEdge).toHaveBeenCalledWith(expect.objectContaining({ predicate: 'serves', mechanism: 'coherence' }))
    fireEvent.click(buttons[2])
    expect(onMitigateEdge).toHaveBeenCalledWith(expect.objectContaining({ predicate: 'decomposesInto', mechanism: 'coherence' }))
    fireEvent.click(buttons[3])
    expect(onMitigateEdge).toHaveBeenCalledWith(expect.objectContaining({ predicate: 'dependsOn', mechanism: 'coherence' }))
  })
})

describe('ConnectComposer', () => {
  test('query-first narrows to relation candidates with auto-select, non-blocking suggestion, flip, and edge mitigation wording', async () => {
    const onSearch = vi.fn().mockResolvedValue({
      items: [{ id: 'ind-9', title: 'Deployment frequency', kind: 'dev:doraMetric', kind_label: 'DORA metric', layer: 'Object' }],
    })
    const onFetchCandidates = vi.fn().mockResolvedValue({
      mode: 'node_pair',
      from: { id: 'goal-1', title: 'Zero-downtime releases' },
      to: { id: 'ind-9', title: 'Deployment frequency' },
      auto_selected: true,
      suggested_id: 'measuredBy',
      candidates: [
        {
          id: 'measuredBy',
          predicate: 'measuredBy',
          display_label: 'Measured by',
          preview: 'Zero-downtime releases is measured by Deployment frequency',
          flippable: true,
          auto_selected: true,
          write_path: 'operator',
        },
        {
          id: 'related',
          predicate: 'related',
          display_label: 'Related',
          preview: 'Zero-downtime releases is related to Deployment frequency',
          flippable: false,
          write_path: 'structural',
        },
      ],
      primary: [
        {
          id: 'measuredBy',
          predicate: 'measuredBy',
          display_label: 'Measured by',
          preview: 'Zero-downtime releases is measured by Deployment frequency',
          flippable: true,
          auto_selected: true,
          write_path: 'operator',
        },
      ],
      more: [
        {
          id: 'related',
          predicate: 'related',
          display_label: 'Related',
          preview: 'Zero-downtime releases is related to Deployment frequency',
          flippable: false,
          write_path: 'structural',
        },
      ],
    })
    const onConnect = vi.fn().mockResolvedValue({ ok: true })

    render(
      <ConnectComposer
        fromEntity={{ id: 'goal-1', title: 'Zero-downtime releases', kind: 'core:goal' }}
        onSearch={onSearch}
        onFetchCandidates={onFetchCandidates}
        onConnect={onConnect}
      />,
    )

    fireEvent.change(screen.getByPlaceholderText(/Search existing knowledge/i), { target: { value: 'deploy' } })
    await waitFor(() => expect(screen.getByText('Deployment frequency')).toBeTruthy())
    fireEvent.click(screen.getByText('Deployment frequency'))

    await waitFor(() => expect(screen.getByText(/Zero-downtime releases is measured by Deployment frequency/)).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: /Connect/i }))
    await waitFor(() => expect(onConnect).toHaveBeenCalledTimes(1))
    const operatorBody = onConnect.mock.calls[0][0]
    expect(operatorBody.predicate).toBe('measuredBy')
    expect(operatorBody.operator).toBe(true)
    expect(operatorBody.label).toBe('measuredBy')

    // Edge mitigation mode copy check
    render(
      <ConnectComposer
        targetEdge={{
          operator_id: 'op-sup-1',
          from_id: 'claim-sup',
          from_title: 'Automated rollback',
          to_id: 'opt-1',
          to_title: 'Argo Rollouts',
        }}
        onFetchCandidates={vi.fn().mockResolvedValue({
          mode: 'edge_mitigation',
          prompt: 'Add claim to mitigate / boost relevance of Automated rollback on Argo Rollouts',
          primary: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
          more: [],
          candidates: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
        })}
        onMitigate={vi.fn().mockResolvedValue({ ok: true })}
      />,
    )
    await waitFor(() =>
      expect(screen.getByText(/Add claim to mitigate \/ boost relevance of Automated rollback on Argo Rollouts/)).toBeTruthy(),
    )
  })

  test('forwards operator_id on coherence mitigation (without synthetic predicate label) and refuses unsupported mechanisms', async () => {
    const onMitigate = vi.fn().mockResolvedValue({ ok: true })
    const onClose = vi.fn()
    const { rerender } = render(
      <ConnectComposer
        targetEdge={{
          operator_id: 'op-coh-1',
          from_id: 'claim-coh',
          from_title: 'Rollback playbook',
          to_id: 'opt-1',
          to_title: 'Argo Rollouts',
          mechanism: 'coherence',
          predicate: 'serves',
        }}
        onFetchCandidates={vi.fn().mockResolvedValue({
          mode: 'edge_mitigation',
          prompt: 'Add claim to mitigate / boost relevance of Rollback playbook on Argo Rollouts',
          suggested_id: 'decrease:moderate',
          primary: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
          more: [],
          candidates: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
        })}
        onMitigate={onMitigate}
        onClose={onClose}
      />,
    )

    const reason = await screen.findByPlaceholderText(/Regional DNS TTL/i)
    fireEvent.change(reason, { target: { value: 'Playbook applies only to blue/green deploys' } })
    fireEvent.click(screen.getByRole('button', { name: /Save relevance adjustment/i }))

    await waitFor(() => expect(onMitigate).toHaveBeenCalledWith({
      source_id: 'claim-coh',
      target_id: 'opt-1',
      operator_id: 'op-coh-1',
      mechanism: 'coherence',
      reason: 'Playbook applies only to blue/green deploys',
      charge: 'decrease',
      magnitude: 'moderate',
      credibility: undefined,
    }))
    expect(onClose).toHaveBeenCalledTimes(1)

    // Explicit targetEdge.label is preserved alongside operator_id.
    onMitigate.mockClear()
    rerender(
      <ConnectComposer
        targetEdge={{
          operator_id: 'op-coh-2',
          from_id: 'claim-coh',
          from_title: 'Rollback playbook',
          to_id: 'opt-1',
          to_title: 'Argo Rollouts',
          mechanism: 'coherence',
          label: 'serves',
        }}
        onFetchCandidates={vi.fn().mockResolvedValue({
          mode: 'edge_mitigation',
          prompt: 'Add claim to mitigate / boost relevance of Rollback playbook on Argo Rollouts',
          suggested_id: 'decrease:moderate',
          primary: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
          more: [],
          candidates: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
        })}
        onMitigate={onMitigate}
      />,
    )
    const reasonExp = await screen.findByPlaceholderText(/Regional DNS TTL/i)
    fireEvent.change(reasonExp, { target: { value: 'Explicit label preserved with operator_id' } })
    fireEvent.click(screen.getByRole('button', { name: /Save relevance adjustment/i }))
    await waitFor(() => expect(onMitigate).toHaveBeenCalledWith({
      source_id: 'claim-coh',
      target_id: 'opt-1',
      operator_id: 'op-coh-2',
      label: 'serves',
      mechanism: 'coherence',
      reason: 'Explicit label preserved with operator_id',
      charge: 'decrease',
      magnitude: 'moderate',
      credibility: undefined,
    }))

    // Without operator_id, distinct coherence predicate forwards as label.
    onMitigate.mockClear()
    rerender(
      <ConnectComposer
        targetEdge={{
          operator_id: null,
          from_id: 'claim-coh',
          from_title: 'Rollback playbook',
          to_id: 'opt-1',
          to_title: 'Argo Rollouts',
          mechanism: 'coherence',
          predicate: 'serves',
        }}
        onFetchCandidates={vi.fn().mockResolvedValue({
          mode: 'edge_mitigation',
          prompt: 'Add claim to mitigate / boost relevance of Rollback playbook on Argo Rollouts',
          suggested_id: 'decrease:moderate',
          primary: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
          more: [],
          candidates: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
        })}
        onMitigate={onMitigate}
      />,
    )
    const reasonLbl = await screen.findByPlaceholderText(/Regional DNS TTL/i)
    fireEvent.change(reasonLbl, { target: { value: 'Label fallback without operator_id' } })
    fireEvent.click(screen.getByRole('button', { name: /Save relevance adjustment/i }))
    await waitFor(() => expect(onMitigate).toHaveBeenCalledWith({
      source_id: 'claim-coh',
      target_id: 'opt-1',
      mechanism: 'coherence',
      label: 'serves',
      reason: 'Label fallback without operator_id',
      charge: 'decrease',
      magnitude: 'moderate',
      credibility: undefined,
    }))

    // Direct IMPL/NAND edges without operator_id also forward predicate label (or '' for unlabelled),
    // while projected explicit literal mechanism labels or empty labels pass through verbatim.
    const directCases = [
      { mechanism: 'IMPL', predicate: 'D', expectedLabel: 'D' },
      { mechanism: 'NAND', predicate: 'D', expectedLabel: 'D' },
      { mechanism: 'IMPL', predicate: 'IMPL', expectedLabel: '' },
      { mechanism: 'IMPL', label: '', predicate: 'D', expectedLabel: '' },
      { mechanism: 'IMPL', label: 'IMPL', predicate: 'IMPL', expectedLabel: 'IMPL' },
      { mechanism: 'NAND', label: 'NAND', predicate: 'NAND', expectedLabel: 'NAND' },
      { mechanism: 'IMPL', label: '', predicate: 'IMPL', expectedLabel: '' },
      { mechanism: 'NAND', label: '', predicate: 'NAND', expectedLabel: '' },
    ]
    for (const tc of directCases) {
      onMitigate.mockClear()
      rerender(
        <ConnectComposer
          targetEdge={{
            operator_id: null,
            from_id: 'goal-a',
            from_title: 'Goal A',
            to_id: 'goal-b',
            to_title: 'Goal B',
            mechanism: tc.mechanism,
            predicate: tc.predicate,
            ...(tc.label !== undefined ? { label: tc.label } : {}),
          }}
          onFetchCandidates={vi.fn().mockResolvedValue({
            mode: 'edge_mitigation',
            prompt: 'Adjust direct edge',
            suggested_id: 'decrease:moderate',
            primary: [
              { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
            ],
            more: [],
            candidates: [
              { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
            ],
          })}
          onMitigate={onMitigate}
        />,
      )
      const reasonDirect = await screen.findByPlaceholderText(/Regional DNS TTL/i)
      fireEvent.change(reasonDirect, { target: { value: `Direct ${tc.mechanism} ${tc.predicate}` } })
      fireEvent.click(screen.getByRole('button', { name: /Save relevance adjustment/i }))
      await waitFor(() => expect(onMitigate).toHaveBeenCalledWith({
        source_id: 'goal-a',
        target_id: 'goal-b',
        mechanism: tc.mechanism,
        label: tc.expectedLabel,
        reason: `Direct ${tc.mechanism} ${tc.predicate}`,
        charge: 'decrease',
        magnitude: 'moderate',
        credibility: undefined,
      }))
    }

    onMitigate.mockClear()
    rerender(
      <ConnectComposer
        targetEdge={{
          operator_id: 'op-rel-1',
          from_id: 'claim-coh',
          from_title: 'Rollback playbook',
          to_id: 'opt-1',
          to_title: 'Argo Rollouts',
          mechanism: 'related',
        }}
        onFetchCandidates={vi.fn().mockResolvedValue({
          mode: 'edge_mitigation',
          prompt: 'Add claim to mitigate / boost relevance of Rollback playbook on Argo Rollouts',
          suggested_id: 'decrease:moderate',
          primary: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
          more: [],
          candidates: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
        })}
        onMitigate={onMitigate}
      />,
    )

    const reason2 = await screen.findByPlaceholderText(/Regional DNS TTL/i)
    fireEvent.change(reason2, { target: { value: 'Unsupported carrier' } })
    fireEvent.click(screen.getByRole('button', { name: /Save relevance adjustment/i }))

    await waitFor(() => expect(screen.getByRole('alert').textContent).toMatch(/does not support a relevance adjustment/i))
    expect(onMitigate).not.toHaveBeenCalled()

    onMitigate.mockClear()
    rerender(
      <ConnectComposer
        targetEdge={{
          operator_id: 'op-neut-1',
          from_id: 'claim-coh',
          from_title: 'Rollback playbook',
          to_id: 'opt-1',
          to_title: 'Argo Rollouts',
          mechanism: 'coherence',
          direction: '-',
        }}
        onFetchCandidates={vi.fn().mockResolvedValue({
          mode: 'edge_mitigation',
          prompt: 'Add claim to mitigate / boost relevance of Rollback playbook on Argo Rollouts',
          suggested_id: 'decrease:moderate',
          primary: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
          more: [],
          candidates: [
            { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Mitigates relevance · moderate (0.65×)', write_path: 'mitigation' },
          ],
        })}
        onMitigate={onMitigate}
      />,
    )

    const reasonNeutral = await screen.findByPlaceholderText(/Regional DNS TTL/i)
    fireEvent.change(reasonNeutral, { target: { value: 'Neutral edge' } })
    fireEvent.click(screen.getByRole('button', { name: /Save relevance adjustment/i }))

    await waitFor(() => expect(screen.getByRole('alert').textContent).toMatch(/does not support a relevance adjustment/i))
    expect(onMitigate).not.toHaveBeenCalled()
  })

  test('promote/pre-selected target fetches relationship candidates on mount and renders the radiogroup', async () => {
    const onFetchCandidates = vi.fn().mockResolvedValue({
      mode: 'node_pair',
      from: { id: 'goal-1', title: 'Zero-downtime releases' },
      to: { id: 'rel-1', title: 'Legacy release playbook' },
      auto_selected: true,
      suggested_id: 'related',
      candidates: [
        {
          id: 'related',
          predicate: 'related',
          display_label: 'Related',
          preview: 'Zero-downtime releases is related to Legacy release playbook',
          flippable: false,
          auto_selected: true,
          write_path: 'structural',
        },
      ],
      primary: [
        {
          id: 'related',
          predicate: 'related',
          display_label: 'Related',
          preview: 'Zero-downtime releases is related to Legacy release playbook',
          flippable: false,
          auto_selected: true,
          write_path: 'structural',
        },
      ],
      more: [],
    })
    const onConnect = vi.fn().mockResolvedValue({ ok: true })

    render(
      <ConnectComposer
        fromEntity={{ id: 'goal-1', title: 'Zero-downtime releases', kind: 'core:goal' }}
        toEntity={{ id: 'rel-1', title: 'Legacy release playbook', kind: 'core:Project' }}
        onSearch={vi.fn().mockResolvedValue({ items: [] })}
        onFetchCandidates={onFetchCandidates}
        onConnect={onConnect}
      />,
    )

    await waitFor(() => expect(onFetchCandidates).toHaveBeenCalledTimes(1))
    expect(onFetchCandidates.mock.calls[0][0]).toMatchObject({
      from_id: 'goal-1',
      to_id: 'rel-1',
      suggest: false,
    })
    const radiogroup = await screen.findByRole('radiogroup', { name: 'Allowed relationships' })
    expect(radiogroup).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /^Connect$/ }))
    await waitFor(() => expect(onConnect).toHaveBeenCalledTimes(1))
    expect(onConnect.mock.calls[0][0]).toMatchObject({
      from_id: 'goal-1',
      to_id: 'rel-1',
      predicate: 'related',
    })
    // A structural candidate must not carry `label` — /v1/relations/link refuses it with 422.
    expect(onConnect.mock.calls[0][0].label).toBeUndefined()
    expect(onConnect.mock.calls[0][0].operator).toBeUndefined()
  })

  test('draft target with a structural candidate omits label in the submitted body', async () => {
    const onFetchCandidates = vi.fn().mockResolvedValue({
      mode: 'node_pair',
      from: { id: 'goal-1', title: 'Zero-downtime releases' },
      candidates: [
        {
          id: 'related',
          predicate: 'related',
          display_label: 'Related',
          preview: 'Zero-downtime releases is related to Canary cutover hypothesis',
          flippable: false,
          effective_from_id: 'goal-1',
          effective_to_id: null,
          write_path: 'structural',
        },
      ],
      primary: [
        {
          id: 'related',
          predicate: 'related',
          display_label: 'Related',
          preview: 'Zero-downtime releases is related to Canary cutover hypothesis',
          flippable: false,
          effective_from_id: 'goal-1',
          effective_to_id: null,
          write_path: 'structural',
        },
      ],
      more: [],
    })
    const onConnect = vi.fn().mockResolvedValue({ ok: true })

    render(
      <ConnectComposer
        fromEntity={{ id: 'goal-1', title: 'Zero-downtime releases', kind: 'core:goal' }}
        onSearch={vi.fn().mockResolvedValue({ items: [] })}
        onFetchCandidates={onFetchCandidates}
        onConnect={onConnect}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: /\+ Create new draft/i }))
    fireEvent.change(screen.getByLabelText(/Draft title/i), { target: { value: 'Canary cutover hypothesis' } })
    fireEvent.change(screen.getByLabelText(/Kind/i), { target: { value: 'statement' } })
    fireEvent.click(screen.getByRole('button', { name: /Use draft/i }))

    await waitFor(() => expect(onFetchCandidates).toHaveBeenCalledTimes(1))
    fireEvent.click(screen.getByRole('button', { name: /^Connect$/i }))
    await waitFor(() => expect(onConnect).toHaveBeenCalledTimes(1))
    const draftBody = onConnect.mock.calls[0][0]
    expect(draftBody.predicate).toBe('related')
    expect(draftBody.label).toBeUndefined()
    expect(draftBody.operator).toBeUndefined()
    expect(draftBody.draft_target).toMatchObject({ title: 'Canary cutover hypothesis', kind: 'statement' })
  })

  test('draft Claim includes layer=Point and swapped_ends draft sends draft_source+to_id without self-loop', async () => {
    const onFetchCandidates = vi.fn().mockResolvedValue({
      mode: 'node_pair',
      from: { id: 'goal-1', title: 'Zero-downtime releases' },
      candidates: [
        {
          id: 'addresses',
          predicate: 'addresses',
          display_label: 'Addresses goal',
          preview: 'New claim addresses Zero-downtime releases',
          flippable: true,
          swapped_ends: true,
          effective_from_id: null,
          effective_to_id: 'goal-1',
        },
      ],
      primary: [
        {
          id: 'addresses',
          predicate: 'addresses',
          display_label: 'Addresses goal',
          preview: 'New claim addresses Zero-downtime releases',
          flippable: true,
          swapped_ends: true,
          effective_from_id: null,
          effective_to_id: 'goal-1',
        },
      ],
      more: [],
    })
    const onConnect = vi.fn().mockResolvedValue({ ok: true })

    render(
      <ConnectComposer
        fromEntity={{ id: 'goal-1', title: 'Zero-downtime releases', kind: 'core:goal' }}
        onSearch={vi.fn().mockResolvedValue({ items: [] })}
        onFetchCandidates={onFetchCandidates}
        onConnect={onConnect}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: /\+ Create new draft/i }))
    fireEvent.change(screen.getByLabelText(/Draft title/i), { target: { value: 'Canary cutover hypothesis' } })
    fireEvent.change(screen.getByLabelText(/Kind/i), { target: { value: 'statement' } })
    fireEvent.click(screen.getByRole('button', { name: /Use draft/i }))

    await waitFor(() => expect(onFetchCandidates).toHaveBeenCalledTimes(1))
    expect(onFetchCandidates.mock.calls[0][0].draft_target).toMatchObject({
      title: 'Canary cutover hypothesis',
      kind: 'statement',
      layer: 'Point',
    })

    // Flip swapped_ends preview text updates accurately and restores when unflipped
    fireEvent.click(screen.getByRole('button', { name: /⇄ Flip/i }))
    expect(screen.getByText(/Zero-downtime releases → Canary cutover hypothesis/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /⇄ Flip/i }))

    fireEvent.click(screen.getByRole('button', { name: /^Connect$/i }))
    await waitFor(() => expect(onConnect).toHaveBeenCalledTimes(1))
    const submitPayload = onConnect.mock.calls[0][0]
    expect(submitPayload.from_id).toBeUndefined()
    expect(submitPayload.to_id).toBe('goal-1')
    expect(submitPayload.draft_source).toMatchObject({
      title: 'Canary cutover hypothesis',
      kind: 'statement',
      layer: 'Point',
    })
    expect(submitPayload.draft_target).toBeUndefined()

    // Direct edge without operator_id uses canonical ladder (never 'mild')
    const onDirectMitigate = vi.fn().mockResolvedValue({ ok: true })
    render(
      <ConnectComposer
        targetEdge={{
          operator_id: null,
          from_id: 'claim-direct',
          from_title: 'Direct claim',
          to_id: 'opt-1',
          to_title: 'Argo Rollouts',
        }}
        onMitigate={onDirectMitigate}
      />,
    )
    fireEvent.click(screen.getByRole('radio', { name: /Lowers relevance · slight \(0.8×\)/i }))
    expect(screen.queryByText(/mild/i)).toBeNull()
    fireEvent.change(screen.getByPlaceholderText(/Regional DNS TTL/i), { target: { value: 'Cluster quota delay' } })
    fireEvent.click(screen.getByRole('button', { name: /Save relevance adjustment/i }))
    await waitFor(() => expect(onDirectMitigate).toHaveBeenCalledTimes(1))
    expect(onDirectMitigate.mock.calls[0][0].magnitude).toBe('slight')
  })
})

describe('HistoryDrawer & InlineCards & XSS inert rendering', () => {
  test('renders history cleanly, omits Open full map when workspaceUrl is absent, and renders XSS payload as inert text', () => {
    const xssTitle = '<script>alert(1)</script><img src=x onerror=alert(1)>'
    const { container } = render(
      <div>
        <HistoryDrawer
          history={{
            entity: { id: 'goal-1', title: xssTitle },
            sources: [{ id: 'src-1', title: 'Incident retrospective', url: 'https://example.com/retro', credibility_tier: 'high' }],
            revisions: [{ id: 'rev-1', content: 'Updated threshold to 5%', valid_from: '2026-12-01' }],
            readings: [{ reading_id: 'r1', value: 2.1, unit: '%', started_at: '2026-12-15' }],
            confidence_history: [],
            confidence_history_unavailable: true,
            confidence_history_note: 'Detailed belief transition log is only retained when the durable record store is armed.',
          }}
        />
        <DecisionRankingCard
          payload={{ decision: { id: 'd1', title: xssTitle }, options: [], workspaceUrl: 'https://evil.example.com/#/map/decision/d1' }}
          workspaceUrl={null}
        />
        <GoalCascadeCard payload={makeCascadeFixture()} workspaceUrl="https://tortoise.premiselabs.co/team#/map/goal/goal-1" />
        <EntitySummaryCard
          payload={{
            entity: { id: 'p1', title: 'Plain claim', kind_label: 'Claim', ep_state: 'absent', belief_label: 'Unmeasured' },
            workspace_url: 'https://evil.example.com/#/map/entity/p1',
          }}
          workspaceUrl={null}
        />
      </div>,
    )

    expect(container.querySelectorAll('script')).toHaveLength(0)
    expect(container.querySelectorAll('img')).toHaveLength(0)
    expect(container.textContent).toContain(xssTitle)
    // Open full map link appears ONLY for cards with valid workspaceUrl
    const links = screen.getAllByRole('link', { name: /Open full map/i })
    expect(links).toHaveLength(1)
    expect(links[0].getAttribute('href')).toBe('https://tortoise.premiselabs.co/team#/map/goal/goal-1')
  })
})

describe('Wave 3A BusinessSpineView & HistoryDrawer Contested/Lock-In UI', () => {
  function makeSpineFixture({ canPromote = true } = {}) {
    const seg = {
      id: 'seg-1',
      name: 'Enterprise Platform Teams',
      kind_label: 'Customer Segment',
      column: 'markets_segments',
      strip: null,
      grounding: {
        stage: 'emerging',
        stage_label: 'Emerging',
        score: 0.25,
        distinct_sources: 1,
        decision_links: 0,
        goal_links: 0,
        freshness_label: 'Active recently',
        how_established_summary: 'Backed by 1 independent source',
      },
      supersession: null,
      capabilities: { can_write: true, can_promote: canPromote, can_writeback: false },
      neighbors: ['prod-1'],
    }
    const prod = {
      id: 'prod-1',
      name: 'Living Operating Model',
      kind_label: 'Product',
      column: 'products_features',
      strip: null,
      grounding: {
        stage: 'established',
        stage_label: 'Established',
        score: 0.82,
        distinct_sources: 3,
        decision_links: 2,
        goal_links: 1,
        freshness_label: 'Active recently',
        how_established_summary: 'Backed by 3 independent sources, 2 decisions, and 1 goal',
      },
      supersession: {
        transition_id: 'sup:prod-1->prod-2',
        old_id: 'prod-1',
        new_id: 'prod-2',
        new_title: 'Living Operating Model v2',
        band: 'likely_superseded',
        band_label: 'Likely outdated',
        corroboration_count: 2,
        locked_in: false,
      },
      capabilities: { can_write: true, can_promote: canPromote, can_writeback: false },
      neighbors: ['seg-1'],
    }
    const chan = {
      id: 'chan-1',
      name: 'Developer Docs Portal',
      kind_label: 'Channel',
      column: null,
      strip: 'marketing_positioning',
      grounding: {
        stage: 'established',
        stage_label: 'Established',
        score: 0.7,
        distinct_sources: 2,
        decision_links: 1,
        goal_links: 0,
        freshness_label: 'Steady',
        how_established_summary: 'Backed by 2 independent sources and 1 decision',
      },
      supersession: null,
      capabilities: { can_write: true, can_promote: canPromote, can_writeback: false },
      neighbors: [],
    }
    const gova = {
      id: 'gova-1',
      name: 'Onboarding SLA rule',
      kind_label: 'Rule',
      column: null,
      strip: 'governance_constraints',
      grounding: {
        stage: 'established',
        stage_label: 'Established',
        score: 0.66,
        distinct_sources: 2,
        decision_links: 0,
        goal_links: 0,
        freshness_label: 'Steady',
        how_established_summary: 'Backed by 2 independent sources',
      },
      supersession: null,
      capabilities: { can_write: true, can_promote: canPromote, can_writeback: false },
      neighbors: [],
    }
    return {
      columns: [
        { id: 'markets_segments', label: 'Markets & Segments', items: [seg], total: 1 },
        { id: 'pain_points_jobs', label: 'Pain Points & Jobs', items: [], total: 0 },
        { id: 'products_features', label: 'Products & Features', items: [prod], total: 1 },
        { id: 'journeys_workflows', label: 'Journeys & Workflows', items: [], total: 0 },
      ],
      strips: [
        { id: 'marketing_positioning', label: 'Marketing & Positioning', items: [chan], total: 1 },
        { id: 'system_architecture', label: 'System Architecture', items: [], total: 0 },
        { id: 'governance_constraints', label: 'Governance & Constraints', items: [gova], total: 1 },
      ],
      items: [seg, prod, chan, gova],
      total_count: 4,
      contested_count: 1,
      established_count: 3,
      emerging_count: 1,
    }
  }

  test('keeps the trace slot mounted through hover and selection', () => {
    const spineData = makeSpineFixture({ canPromote: true })
    const onSelectCard = vi.fn()
    const { container, rerender } = render(
      <BusinessSpineView spineData={spineData} onSelectCard={onSelectCard} />,
    )
    const slot = container.querySelector('.sm-spine-trace-bar')
    const segment = container.querySelector('[data-spine-id="seg-1"]')
    expect(slot.getAttribute('data-active')).toBe('false')
    expect(slot.textContent).toBe('')
    fireEvent.mouseEnter(segment)
    expect(slot.getAttribute('data-active')).toBe('true')
    expect(slot.textContent).toContain('Highlighting')
    fireEvent.click(segment)
    expect(onSelectCard).toHaveBeenCalled()
    rerender(<BusinessSpineView spineData={spineData} selectedId="seg-1" onSelectCard={onSelectCard} />)
    fireEvent.mouseLeave(segment)
    expect(container.querySelector('.sm-spine-trace-bar')).toBe(slot)
    expect(slot.getAttribute('data-active')).toBe('true')
    expect(slot.textContent).toContain('Highlighting')
    expect(screen.queryByRole('button', { name: 'Clear selection' })).not.toBeNull()
  })

  test('hovering does not reveal capped column cards or expand collapsed strips', () => {
    const base = makeSpineFixture({ canPromote: true })
    const cards = Array.from({ length: 9 }, (_, i) => ({
      id: `card-${i}`,
      name: `Card ${i}`,
      kind_label: 'Segment',
      column: 'markets_segments',
      strip: null,
      grounding: { stage: 'emerging', stage_label: 'Emerging', score: 0.1 },
      supersession: null,
      capabilities: { can_write: true, can_promote: true, can_writeback: false },
      neighbors: i === 0 ? ['card-8', 'strip-card-1'] : [],
    }))
    const stripCard = {
      ...cards[0],
      id: 'strip-card-1',
      name: 'Strip card',
      column: null,
      strip: 'marketing_positioning',
      neighbors: [],
    }
    const spineData = {
      ...base,
      columns: [
        { id: 'markets_segments', label: 'Markets & Segments', items: cards, total: 9 },
        ...base.columns.slice(1),
      ],
      strips: [
        { id: 'marketing_positioning', label: 'Marketing & Positioning', items: [stripCard], total: 1 },
        ...base.strips.slice(1),
      ],
      items: [...cards, stripCard],
    }
    const { container } = render(<BusinessSpineView spineData={spineData} />)
    fireEvent.mouseEnter(container.querySelector('[data-spine-id="card-0"]'))
    expect(container.querySelector('[data-spine-id="card-8"]')).toBeNull()
    expect(container.querySelector('[data-spine-id="strip-card-1"]')).toBeNull()
    expect(container.querySelector('.sm-spine-column-more').textContent).toContain('Show 1 more')
  })

  test('HistoryDrawer hides Restore for a superseded item retired as archived', () => {
    render(
      <HistoryDrawer
        history={{
          entity: { id: 'p-1', title: 'Archived item', status: 'archived' },
          capabilities: { can_write: true, can_promote: true, can_writeback: false },
          supersession: {
            band: 'settled',
            old_id: 'p-1',
            new_id: 'p-2',
            new_title: 'Successor',
          },
          sources: [],
          revisions: [],
          readings: [],
          confidence_history: [],
        }}
        onRestoreSupersession={vi.fn()}
      />,
    )
    expect(screen.queryByRole('button', { name: /Restore as active/i })).toBeNull()
  })

  test('renders 4-column matrix, collapsible strips, no binary stage cues, hover trace, and Lock-In / read-only gating', () => {
    const onSelectCard = vi.fn()
    const onApprove = vi.fn()
    const onReject = vi.fn()

    const { container, rerender } = render(
      <BusinessSpineView
        spineData={makeSpineFixture({ canPromote: true })}
        selectedId="prod-1"
        focusSupersession
        onSelectCard={onSelectCard}
        onApproveSupersession={onApprove}
        onRejectSupersession={onReject}
      />,
    )

    // 4 primary columns + 3 collapsible strips
    expect(screen.getByRole('region', { name: 'Markets & Segments' })).toBeTruthy()
    expect(screen.getByRole('region', { name: 'Pain Points & Jobs' })).toBeTruthy()
    expect(screen.getByRole('region', { name: 'Products & Features' })).toBeTruthy()
    expect(screen.getByRole('region', { name: 'Journeys & Workflows' })).toBeTruthy()
    expect(screen.getByRole('button', { name: /Marketing & Positioning/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /System Architecture/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /Governance & Constraints/i })).toBeTruthy()

    // Header omits binary Established / Emerging counts and stage filter dropdown
    expect(screen.queryByText('4 items · 1 awaiting review')).not.toBeNull()
    expect(screen.queryByText(/Established/i)).toBeNull()
    expect(screen.queryByText(/Emerging/i)).toBeNull()
    expect(screen.queryByLabelText('Filter by establishment stage')).toBeNull()

    // No binary stage classes or data-spine-stage attributes on cards
    const segBtn = container.querySelector('[data-spine-id="seg-1"]')
    const prodBtn = container.querySelector('[data-spine-id="prod-1"]')
    expect(segBtn.className).not.toContain('sm-spine-card-emerging')
    expect(segBtn.className).not.toContain('sm-spine-card-established')
    expect(prodBtn.className).not.toContain('sm-spine-card-emerging')
    expect(prodBtn.className).not.toContain('sm-spine-card-established')
    expect(segBtn.getAttribute('data-spine-stage')).toBeNull()
    expect(prodBtn.getAttribute('data-spine-stage')).toBeNull()
    // Selected prod-1 traces seg-1 across columns
    expect(segBtn.className).toContain('sm-spine-card-traced')

    // Zero hairball SVG lines at rest
    expect(container.querySelectorAll('svg')).toHaveLength(0)

    // Inspector shows Supporting context + Likely outdated + Approve & Lock In (no stage badge)
    const contextSection = screen.getByLabelText('Supporting context')
    expect(within(contextSection).queryByText('Supporting context')).not.toBeNull()
    expect(contextSection.textContent).not.toMatch(/Established|Emerging/i)
    expect(screen.getByText(/Backed by 3 independent sources, 2 decisions, and 1 goal/i)).toBeTruthy()
    expect(screen.getAllByText('Likely outdated').length).toBeGreaterThan(0)

    const approveBtn = screen.getByRole('button', { name: /Approve & Lock In/i })
    expect(approveBtn.disabled).toBe(false)
    fireEvent.click(approveBtn)
    expect(onApprove).toHaveBeenCalledTimes(1)

    const rejectBtn = screen.getByRole('button', { name: /Keep previous/i })
    fireEvent.click(rejectBtn)
    expect(onReject).toHaveBeenCalledTimes(1)

    // Zero raw internal jargon in rendered text
    const txt = container.textContent
    for (const raw of ['IMPL', 'NAND', 'objectKind', 'T0', 'T4', 'SPRT', 'LLR', 'Staging']) {
      expect(txt).not.toContain(raw)
    }

    // Read-only view hides mutation controls cleanly behind a Read-only note
    rerender(
      <BusinessSpineView
        spineData={makeSpineFixture({ canPromote: false })}
        selectedId="prod-1"
        onSelectCard={onSelectCard}
        onApproveSupersession={onApprove}
        onRejectSupersession={onReject}
      />,
    )
    expect(screen.queryByRole('button', { name: /Approve & Lock In/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /Keep previous/i })).toBeNull()
    expect(screen.getAllByText(/Read-only view/i).length).toBeGreaterThan(0)
  })

  test('HistoryDrawer renders Supporting context without stage badge and Restore as active for settled items', () => {
    const onRestore = vi.fn()
    render(
      <HistoryDrawer
        history={{
          entity: { id: 'prod-1', title: 'Living Operating Model', status: 'superseded' },
          capabilities: { can_write: true, can_promote: true, can_writeback: false },
          grounding: {
            stage: 'established',
            stage_label: 'Established',
            distinct_sources: 3,
            decision_links: 1,
            goal_links: 1,
            freshness_label: 'Active recently',
            how_established_summary: 'Backed by 3 independent sources, 1 decision, and 1 goal',
          },
          supersession: {
            transition_id: 'sup:prod-1->prod-2',
            old_id: 'prod-1',
            new_id: 'prod-2',
            new_title: 'Living Operating Model v2',
            band: 'settled',
            band_label: 'Settled',
            locked_in: true,
          },
          sources: [],
          revisions: [],
          readings: [],
          confidence_history: [],
        }}
        onRestoreSupersession={onRestore}
      />,
    )
    const contextSection = screen.getByLabelText('Supporting context')
    expect(within(contextSection).queryByText('Supporting context')).not.toBeNull()
    expect(contextSection.textContent).not.toMatch(/Established|Emerging/i)
    const restoreBtn = screen.getByRole('button', { name: /Restore as active/i })
    expect(restoreBtn.disabled).toBe(false)
    fireEvent.click(restoreBtn)
    expect(onRestore).toHaveBeenCalledWith('prod-1', expect.objectContaining({ id: 'prod-1' }))
  })

  test('HistoryDrawer does not offer Update review / Restore for terminal items with no supersession', () => {
    render(
      <HistoryDrawer
        history={{
          entity: { id: 'goal-1', title: 'Retired Goal', status: 'deprecated', is_terminal: true },
          capabilities: { can_write: true, can_promote: true, can_writeback: false },
          supersession: null,
          sources: [],
          revisions: [],
          readings: [],
          confidence_history: [],
        }}
        onRestoreSupersession={vi.fn()}
      />,
    )
    expect(screen.queryByLabelText('Update review')).toBeNull()
    expect(screen.queryByRole('button', { name: /Restore as active/i })).toBeNull()
  })

  test('renders column and strip pagination totals (col.total / strip.total) when total > items.length', () => {
    const paginated = makeSpineFixture({ canPromote: true })
    paginated.columns[0].total = 17
    paginated.strips[0].total = 9
    const { container } = render(<BusinessSpineView spineData={paginated} />)
    const colBadge = container.querySelector('[data-spine-column="markets_segments"] .sm-spine-column-header .sm-pill')
    const stripBadge = container.querySelector('[data-spine-strip="marketing_positioning"] .sm-spine-strip-toggle .sm-pill')
    expect(colBadge?.textContent).toBe('17')
    expect(stripBadge?.textContent).toBe('9')
  })

  test('renders outside-current-view copy when a column or strip has total > 0 and zero visible items', () => {
    const filtered = makeSpineFixture({ canPromote: true })
    filtered.columns[1] = { id: 'pain_points_jobs', label: 'Pain Points & Jobs', items: [], total: 28 }
    filtered.columns[3] = { id: 'journeys_workflows', label: 'Journeys & Workflows', items: [], total: 0 }
    filtered.strips[1] = { id: 'system_architecture', label: 'System Architecture', items: [], total: 5 }

    const { container } = render(<BusinessSpineView spineData={filtered} />)

    const painCol = container.querySelector('[data-spine-column="pain_points_jobs"]')
    expect(painCol?.textContent).toContain('28 items outside current view — narrow filters or search to inspect.')
    expect(painCol?.textContent).not.toContain('No items in this column yet.')

    const journeyCol = container.querySelector('[data-spine-column="journeys_workflows"]')
    expect(journeyCol?.textContent).toContain('No items in this column yet.')

    fireEvent.click(screen.getByRole('button', { name: /System Architecture/i }))
    const archStrip = container.querySelector('[data-spine-strip="system_architecture"]')
    expect(archStrip?.textContent).toContain('5 items outside current view — narrow filters or search to inspect.')
    expect(archStrip?.textContent).not.toContain('No items in System Architecture yet.')
  })

  test('caps columns at 8 cards with Show more toggle while always surfacing traced cards past the cap', () => {
    const manyItems = Array.from({ length: 12 }, (_, idx) => ({
      id: `feat-${idx + 1}`,
      name: `Feature ${idx + 1}`,
      kind_label: 'Feature',
      grounding: { stage: 'emerging', stage_label: 'Emerging' },
      neighbors: idx === 0 ? ['feat-11'] : idx === 10 ? ['feat-1'] : [],
    }))
    const data = {
      columns: [
        { id: 'markets_segments', label: 'Markets & Segments', items: [], total: 0 },
        { id: 'pain_points_jobs', label: 'Pain Points & Jobs', items: [], total: 0 },
        { id: 'products_features', label: 'Products & Features', items: manyItems, total: 12 },
        { id: 'journeys_workflows', label: 'Journeys & Workflows', items: [], total: 0 },
      ],
      strips: [],
      items: manyItems,
      total_count: 12,
      contested_count: 0,
      established_count: 0,
      emerging_count: 12,
    }
    const { container, rerender } = render(<BusinessSpineView spineData={data} />)
    const col = container.querySelector('[data-spine-column="products_features"]')
    expect(col.querySelectorAll('.sm-spine-card')).toHaveLength(8)
    const moreBtn = screen.getByRole('button', { name: 'Show 4 more' })
    expect(moreBtn).toBeTruthy()

    // Selecting feat-1 surfaces its traced neighbor feat-11 even while collapsed
    rerender(<BusinessSpineView spineData={data} selectedId="feat-1" />)
    expect(col.querySelector('[data-spine-id="feat-11"]')).toBeTruthy()
    expect(col.querySelector('[data-spine-id="feat-11"]').className).toContain('sm-spine-card-traced')
    expect(col.querySelectorAll('.sm-spine-card')).toHaveLength(9)
    expect(screen.getByRole('button', { name: 'Show 3 more' })).toBeTruthy()

    // Expanding shows all 12 and toggles to Show fewer
    fireEvent.click(screen.getByRole('button', { name: 'Show 3 more' }))
    expect(col.querySelectorAll('.sm-spine-card')).toHaveLength(12)
    expect(screen.getByRole('button', { name: 'Show fewer' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Show fewer' }))
    expect(col.querySelectorAll('.sm-spine-card')).toHaveLength(9)
  })

  test('empty Business Map shows honest agent-first copy and inline CTA when unfiltered', async () => {
    const empty = { columns: [], strips: [], items: [], total_count: 0, contested_count: 0, established_count: 0, emerging_count: 0 }
    const onCreateGoal = vi.fn(async () => ({ id: 'goal-1' }))
    const { rerender } = render(
      <BusinessSpineView
        spineData={empty}
        hasActiveFilters={false}
        onOpenDataSources={() => {}}
        onCreateGoal={onCreateGoal}
        emptyStateCta={<div data-testid="inline-seed-cta">Seed CTA</div>}
      />,
    )
    expect(screen.getByRole('heading', { name: 'Business Map' })).toBeTruthy()
    expect(screen.getByText('Your map is empty')).toBeTruthy()
    expect(screen.getByText('Tortoise builds this map automatically as your connected AI agents work — or kick it off here from your website or a goal.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Connect an agent →' })).toBeTruthy()
    expect(screen.getByTestId('inline-seed-cta')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: '+ Add a goal here' }))
    fireEvent.change(screen.getByLabelText('Goal title'), { target: { value: '  Trimmed goal  ' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create Goal' }))
    await waitFor(() => expect(onCreateGoal).toHaveBeenCalledWith('Trimmed goal'))
    await waitFor(() => expect(screen.queryByLabelText('Goal title')).toBeNull())

    const rejectedGoal = vi.fn(async () => { throw new Error('nope') })
    rerender(
      <BusinessSpineView
        spineData={empty}
        hasActiveFilters={false}
        onCreateGoal={rejectedGoal}
      />,
    )
    expect(
      screen.getByText('Tortoise builds this map automatically as your connected AI agents work — or add a goal here.'),
    ).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '+ Add a goal here' }))
    fireEvent.change(screen.getByLabelText('Goal title'), { target: { value: 'Keep me' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create Goal' }))
    await waitFor(() => expect(rejectedGoal).toHaveBeenCalledWith('Keep me'))
    expect(screen.getByLabelText('Goal title').value).toBe('Keep me')

    rerender(
      <BusinessSpineView
        spineData={empty}
        hasActiveFilters={false}
        onOpenDataSources={() => {}}
      />,
    )
    expect(
      screen.getByText('Tortoise builds this map automatically as your connected AI agents work.'),
    ).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Connect an agent →' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: '+ Add a goal here' })).toBeNull()

    rerender(
      <BusinessSpineView
        spineData={empty}
        hasActiveFilters
        emptyStateCta={<div data-testid="inline-seed-cta">Seed CTA</div>}
      />,
    )
    expect(screen.getByText('No Business Map items match the current filters')).toBeTruthy()
    expect(screen.queryByTestId('inline-seed-cta')).toBeNull()
  })

  test('MapView clears sticky ?drawer=supersession on close/Back/graph-switch and avoids Spine refetch on card click', async () => {
    const spineFixture = makeSpineFixture({ canPromote: true })
    const historyPayload = {
      entity: { id: 'archived-1', title: 'Archived Positioning', kind_label: 'Product', status: 'superseded' },
      capabilities: { can_write: true, can_promote: true, can_writeback: false },
      grounding: {
        stage: 'established',
        stage_label: 'Established',
        distinct_sources: 3,
        decision_links: 1,
        goal_links: 1,
        freshness_label: 'Active recently',
        how_established_summary: 'Backed by 3 independent sources, 1 decision, and 1 goal',
      },
      supersession: {
        transition_id: 'sup:archived-1->prod-1',
        old_id: 'archived-1',
        new_id: 'prod-1',
        new_title: 'Living Operating Model',
        band: 'settled',
        band_label: 'Settled',
        locked_in: true,
      },
      sources: [],
      revisions: [],
      readings: [],
      confidence_history: [],
    }

    let spineFetchCount = 0
    const fetchMock = vi.fn(async (url, init = {}) => {
      const s = String(url)
      const jsonResp = (body, status = 200) =>
        new Response(JSON.stringify(body), {
          status,
          headers: { 'Content-Type': 'application/json' },
        })
      if (init.method === 'POST' && s.includes('/supersessions/') && s.includes('/approve')) {
        return jsonResp({ status: 'approved', locked_in: true })
      }
      if (s.includes('/sense-making/spine')) {
        spineFetchCount += 1
        return jsonResp(spineFixture)
      }
      if (s.includes('/sense-making/entities/archived-1/history')) {
        return jsonResp(historyPayload)
      }
      if (s.includes('/sense-making/goals')) {
        return jsonResp({ goals: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions')) {
        return jsonResp({ decisions: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds')) {
        return jsonResp({ connected: [], catalog: [] })
      }
      return jsonResp({}, 200)
    })

    const graphs = [
      { graph_id: 'default', name: 'Default', is_default: true },
      { graph_id: 'eng', name: 'Engineering' },
    ]

    const onNavigateHash = vi.fn((h) => {
      window.location.hash = h
    })
    window.location.hash = '#/map/spine/archived-1?drawer=supersession'
    const { rerender, container } = render(
      <MapView
        orgId="org-w3a"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: 'archived-1', graphId: 'default', drawer: 'supersession' }}
      />,
    )

    // 1. Deep-link ?drawer=supersession on archived item opens HistoryDrawer
    await waitFor(() => expect(screen.getByRole('button', { name: /Restore as active/i })).toBeTruthy())
    const initialSpineFetches = spineFetchCount

    // 2. Closing HistoryDrawer clears ?drawer=supersession from URL hash
    fireEvent.click(screen.getByRole('button', { name: /^Close$/i }))
    await waitFor(() => expect(screen.queryByRole('button', { name: /Restore as active/i })).toBeNull())
    expect(window.location.hash).not.toContain('drawer=supersession')
    // The map stays bound to its organization across in-map navigation and copy link.
    expect(window.location.hash).toContain('org=org-w3a')
    fireEvent.click(screen.getByRole('button', { name: /Copy link/i }))
    expect(onNavigateHash.mock.calls.at(-1)[0]).toContain('org=org-w3a')

    // 3. Clicking a Spine card to inspect/trace does NOT trigger a /v1/sense-making/spine refetch
    const prodBtn = container.querySelector('[data-spine-id="prod-1"]')
    expect(prodBtn).toBeTruthy()
    fireEvent.click(prodBtn)
    await waitFor(() => expect(screen.getByRole('button', { name: /Approve & Lock In/i })).toBeTruthy())
    expect(spineFetchCount).toBe(initialSpineFetches)

    // 4. Approve & Lock In shows undo toast; switching graphs dismisses undo toast & clears drawer/filters
    fireEvent.click(screen.getByRole('button', { name: /Approve & Lock In/i }))
    await waitFor(() => expect(screen.getByText(/Update locked in for/i)).toBeTruthy())

    // Sync parent route to prod-1 (mirroring main.jsx updating initialRoute from onNavigateHash),
    // then navigate to ?drawer=supersession on archived-1 and simulate browser Back button.
    rerender(
      <MapView
        orgId="org-w3a"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: 'prod-1', graphId: 'default', drawer: null }}
      />,
    )
    rerender(
      <MapView
        orgId="org-w3a"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: 'archived-1', graphId: 'default', drawer: 'supersession' }}
      />,
    )
    await waitFor(() => expect(screen.getByRole('button', { name: /Restore as active/i })).toBeTruthy())

    // Simulate browser Back button removing ?drawer=supersession
    rerender(
      <MapView
        orgId="org-w3a"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: 'archived-1', graphId: 'default', drawer: null }}
      />,
    )
    await waitFor(() => expect(screen.queryByRole('button', { name: /Restore as active/i })).toBeNull())

    // Switch graph via graph selector: undo toast must be dismissed and URL must not keep drawer=supersession
    const graphSelect = screen.getByLabelText(/Active graph/i)
    fireEvent.change(graphSelect, { target: { value: 'eng' } })
    await waitFor(() => expect(screen.queryByText(/Update locked in for/i)).toBeNull())
    expect(window.location.hash).not.toContain('drawer=supersession')
  })
})

describe('Wave 3C.2 Canonical Drift & Writeback UI (#16682)', () => {
  const twoHoursAgoIso = () => new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString()

  function makeDriftItem({
    entityId = 'prod-1',
    entityName = 'Living Operating Model',
    systemName = 'Linear',
    externalId = 'LIN-404',
    canWrite = true,
    canWriteback = false,
  } = {}) {
    return {
      entity_id: entityId,
      entity_name: entityName,
      system_name: systemName,
      system_key: systemName.toLowerCase(),
      external_id: externalId,
      last_synced_at: twoHoursAgoIso(),
      official_state: { status: 'In Progress', owner: 'Platform Team' },
      contradicting_signals: [
        {
          id: 'sig-1',
          text: 'Engineering standup confirmed launch completed yesterday',
          credibility_tier: 'T1',
          observed_at: new Date(Date.now() - 30 * 60 * 1000).toISOString(),
          weight: 0.72,
        },
      ],
      reality_confidence: 0.28,
      severity: 0.72,
      importance: 0.8,
      recency: 0.95,
      priority: 0.81,
      status: 'drift',
      has_drift: true,
      headline: `Out of sync with ${systemName}`,
      official_state_preserved: true,
      capabilities: {
        can_write: canWrite,
        can_promote: canWrite,
        can_writeback: canWriteback,
      },
    }
  }

  test('DriftDrawer renders parameterized {System} comparison, hides Sync when can_writeback is false, and invokes actions when authorized', () => {
    const onWriteback = vi.fn()
    const onSnooze = vi.fn()
    const onDismiss = vi.fn()

    const readOnlyItem = makeDriftItem({
      systemName: 'Linear',
      canWrite: true,
      canWriteback: false,
    })

    const { container, rerender } = render(
      <DriftDrawer
        driftItem={readOnlyItem}
        driftItems={[readOnlyItem]}
        canWrite
        onWriteback={onWriteback}
        onSnooze={onSnooze}
        onDismiss={onDismiss}
      />,
    )

    // Parameterized headline, official record heading, record ID, Last synced ... ago
    expect(screen.getByText('Out of sync with Linear')).toBeTruthy()
    expect(screen.getByLabelText('Official Linear record')).toBeTruthy()
    expect(screen.getByLabelText('What internal signals say')).toBeTruthy()
    expect(screen.getByText('LIN-404')).toBeTruthy()
    expect(screen.getByText(/Last synced 2h ago/i)).toBeTruthy()
    expect(screen.getByText(/Engineering standup confirmed launch completed yesterday/i)).toBeTruthy()
    expect(screen.getByText(/High credibility/i)).toBeTruthy()

    // Zero raw internal jargon (including T0-T4) in rendered text
    const txt = container.textContent
    for (const raw of ['IMPL', 'NAND', 'objectKind', 'T0', 'T1', 'T4', 'SPRT', 'LLR', 'Staging']) {
      expect(txt).not.toContain(raw)
    }

    // can_writeback: false hides Sync to Linear and shows plain-English read-only note
    expect(screen.queryByRole('button', { name: /Sync to Linear/i })).toBeNull()
    expect(screen.getByText(/requires writeback permission/i)).toBeTruthy()

    // Snooze & Dismiss are visible when can_write is true
    fireEvent.click(screen.getByRole('button', { name: /Snooze until next sync/i }))
    expect(onSnooze).toHaveBeenCalledWith(readOnlyItem)
    fireEvent.click(screen.getByRole('button', { name: /^Dismiss$/i }))
    expect(onDismiss).toHaveBeenCalledWith(readOnlyItem)

    // can_writeback: true exposes Sync to {System} parameterized by another system name
    const writableItem = makeDriftItem({
      systemName: 'GitHub',
      externalId: 'GH-912',
      canWrite: true,
      canWriteback: true,
    })
    rerender(
      <DriftDrawer
        driftItem={writableItem}
        driftItems={[writableItem]}
        canWrite
        onWriteback={onWriteback}
        onSnooze={onSnooze}
        onDismiss={onDismiss}
      />,
    )
    expect(screen.getByText('Out of sync with GitHub')).toBeTruthy()
    const syncBtn = screen.getByRole('button', { name: /Sync to GitHub/i })
    fireEvent.click(syncBtn)
    expect(onWriteback).toHaveBeenCalledWith(writableItem)

    // can_write: false hides triage actions and shows the plain-English read-only note
    const triageReadOnlyItem = makeDriftItem({
      systemName: 'GitHub',
      externalId: 'GH-913',
      canWrite: false,
      canWriteback: true,
    })
    rerender(
      <DriftDrawer
        driftItem={triageReadOnlyItem}
        driftItems={[triageReadOnlyItem]}
        canWrite={false}
        onWriteback={onWriteback}
        onSnooze={onSnooze}
        onDismiss={onDismiss}
      />,
    )
    expect(screen.queryByRole('button', { name: /Snooze until next sync/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /^Dismiss$/i })).toBeNull()
    expect(screen.getByText(/Read-only view/i)).toBeTruthy()

    // Empty queue still surfaces action notice / error feedback
    rerender(
      <DriftDrawer
        driftItem={null}
        driftItems={[]}
        notice="Synced to Linear."
        error="Could not sync to external system."
      />,
    )
    expect(screen.getByText('No active sync drift')).toBeTruthy()
    expect(screen.getByText('Synced to Linear.')).toBeTruthy()
    expect(screen.getByText('Could not sync to external system.')).toBeTruthy()
  })

  test('MapView renders drift pills on Spine cards, supports ?drawer=drift deep-link, writeback, snooze, dismiss + 8s Undo toast restore, and clean Back/Close/graph-switch lifecycle', async () => {
    const activeItem = makeDriftItem({
      entityId: 'prod-1',
      entityName: 'Living Operating Model',
      systemName: 'Linear',
      externalId: 'LIN-404',
      canWrite: true,
      canWriteback: true,
    })
    let driftQueueItems = [activeItem]
    const calls = []

    const spinePayload = {
      columns: [
        { id: 'markets_segments', label: 'Markets & Segments', items: [], total: 0 },
        { id: 'pain_points_jobs', label: 'Pain Points & Jobs', items: [], total: 0 },
        {
          id: 'products_features',
          label: 'Products & Features',
          items: [
            {
              id: 'prod-1',
              name: 'Living Operating Model',
              title: 'Living Operating Model',
              kind_label: 'Product',
              grounding: { stage: 'established', stage_label: 'Established' },
              supersession: null,
              capabilities: { can_write: true, can_promote: true, can_writeback: true },
              neighbors: [],
            },
          ],
          total: 1,
        },
        { id: 'journeys_workflows', label: 'Journeys & Workflows', items: [], total: 0 },
      ],
      strips: [
        { id: 'marketing_positioning', label: 'Marketing & Positioning', items: [], total: 0 },
        { id: 'system_architecture', label: 'System Architecture', items: [], total: 0 },
      ],
      items: [
        {
          id: 'prod-1',
          name: 'Living Operating Model',
          title: 'Living Operating Model',
          kind_label: 'Product',
          grounding: { stage: 'established', stage_label: 'Established' },
          supersession: null,
          capabilities: { can_write: true, can_promote: true, can_writeback: true },
          neighbors: [],
        },
      ],
      total_count: 1,
      contested_count: 0,
      established_count: 1,
      emerging_count: 0,
      capabilities: { can_write: true },
    }

    const fetchMock = vi.fn(async (url, init = {}) => {
      const s = String(url)
      const method = init.method || 'GET'
      calls.push(`${method} ${s}`)
      const jsonResp = (body, status = 200) =>
        new Response(JSON.stringify(body), {
          status,
          headers: { 'Content-Type': 'application/json' },
        })
      if (method === 'POST' && s.includes('/sense-making/drift/prod-1/writeback')) {
        return jsonResp({
          entity_id: 'prod-1',
          system_name: 'Linear',
          action: 'writeback',
          writeback: { confirmed: false, dry_run: true, mode: 'dry_run' },
          reconverged: false,
        })
      }
      if (method === 'POST' && s.includes('/sense-making/drift/prod-1/snooze')) {
        driftQueueItems = []
        return jsonResp({ entity_id: 'prod-1', action: 'snooze', snoozed: true })
      }
      if (method === 'POST' && s.includes('/sense-making/drift/prod-1/dismiss')) {
        driftQueueItems = []
        return jsonResp({ entity_id: 'prod-1', action: 'dismiss', dismissed: true, undo_window_seconds: 8 })
      }
      if (method === 'POST' && s.includes('/sense-making/drift/prod-1/restore')) {
        driftQueueItems = [activeItem]
        return jsonResp({ entity_id: 'prod-1', action: 'restore', restored: true })
      }
      if (s.includes('/sense-making/drift')) {
        return jsonResp({
          items: driftQueueItems,
          total: driftQueueItems.length,
          count: driftQueueItems.length,
          capabilities: { can_write: true, can_promote: true, can_writeback: true },
        })
      }
      if (s.includes('/sense-making/spine')) {
        return jsonResp(spinePayload)
      }
      if (s.includes('/sense-making/goals')) {
        return jsonResp({ goals: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/decisions')) {
        return jsonResp({ decisions: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds')) {
        return jsonResp({ connected: [], catalog: [] })
      }
      return jsonResp({}, 200)
    })

    const graphs = [
      { graph_id: 'default', name: 'Default', is_default: true },
      { graph_id: 'eng', name: 'Engineering' },
    ]
    const onNavigateHash = vi.fn((h) => {
      window.location.hash = h
    })
    window.location.hash = '#/map/spine/prod-1?drawer=drift'

    const { rerender, container } = render(
      <MapView
        orgId="org-w3c2"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: 'prod-1', graphId: 'default', drawer: 'drift' }}
      />,
    )

    // 1. Deep-link ?drawer=drift opens DriftDrawer with parameterized copy & Spine card drift pill
    await waitFor(() => expect(screen.getByLabelText('Canonical Drift Comparison')).toBeTruthy())
    expect(screen.getByLabelText('Official Linear record')).toBeTruthy()
    expect(container.querySelector('[data-drift-pill="prod-1"]')?.textContent).toContain(
      'Out of sync with Linear',
    )
    expect(screen.getAllByText(/Last synced 2h ago/i).length).toBeGreaterThan(0)

    // 2. Sync to Linear invokes writeback endpoint
    fireEvent.click(screen.getByRole('button', { name: /Sync to Linear/i }))
    await waitFor(() =>
      expect(calls.some((c) => c.startsWith('POST ') && c.includes('/sense-making/drift/prod-1/writeback'))).toBe(true),
    )

    // 3. Dismiss triggers 8-second Undo toast; clicking Undo invokes restore endpoint
    fireEvent.click(screen.getByRole('button', { name: /^Dismiss$/i }))
    await waitFor(() => expect(screen.getByText(/Sync alert dismissed for/i)).toBeTruthy())
    expect(window.location.hash).not.toContain('drawer=drift')

    fireEvent.click(screen.getByRole('button', { name: /^Undo$/i }))
    await waitFor(() =>
      expect(calls.some((c) => c.startsWith('POST ') && c.includes('/sense-making/drift/prod-1/restore'))).toBe(true),
    )
    await waitFor(() => expect(container.querySelector('[data-drift-pill="prod-1"]')).toBeTruthy())

    // 4. Clicking the Spine card drift pill opens DriftDrawer; Snooze invokes snooze endpoint
    fireEvent.click(container.querySelector('[data-drift-pill="prod-1"]'))
    await waitFor(() => expect(screen.getByLabelText('Canonical Drift Comparison')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: /Snooze until next sync/i }))
    await waitFor(() =>
      expect(calls.some((c) => c.startsWith('POST ') && c.includes('/sense-making/drift/prod-1/snooze'))).toBe(true),
    )
    await waitFor(() => expect(screen.queryByLabelText('Canonical Drift Comparison')).toBeNull())

    // 5. Re-open via ?drawer=drift and verify browser Back cleanly closes drawer and clears state
    driftQueueItems = [activeItem]
    rerender(
      <MapView
        orgId="org-w3c2"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: 'prod-1', graphId: 'default', drawer: null }}
      />,
    )
    rerender(
      <MapView
        orgId="org-w3c2"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: 'prod-1', graphId: 'default', drawer: 'drift' }}
      />,
    )
    await waitFor(() => expect(screen.getByLabelText('Canonical Drift Comparison')).toBeTruthy())

    // Browser Back away from ?drawer=drift closes DriftDrawer
    rerender(
      <MapView
        orgId="org-w3c2"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: 'prod-1', graphId: 'default', drawer: null }}
      />,
    )
    await waitFor(() => expect(screen.queryByLabelText('Canonical Drift Comparison')).toBeNull())

    // 6. Close button on DriftDrawer clears ?drawer=drift, and graph switch cleans up
    rerender(
      <MapView
        orgId="org-w3c2"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: 'prod-1', graphId: 'default', drawer: 'drift' }}
      />,
    )
    await waitFor(() => expect(screen.getByLabelText('Canonical Drift Comparison')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: /^Close$/i }))
    await waitFor(() => expect(screen.queryByLabelText('Canonical Drift Comparison')).toBeNull())
    expect(window.location.hash).not.toContain('drawer=drift')

    // Reopen the drawer, then switch graphs: an open drawer must close and clear ?drawer=drift
    rerender(
      <MapView
        orgId="org-w3c2"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: 'prod-1', graphId: 'default', drawer: null }}
      />,
    )
    rerender(
      <MapView
        orgId="org-w3c2"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: 'prod-1', graphId: 'default', drawer: 'drift' }}
      />,
    )
    await waitFor(() => expect(screen.getByLabelText('Canonical Drift Comparison')).toBeTruthy())
    const graphSelect = screen.getByLabelText(/Active graph/i)
    fireEvent.change(graphSelect, { target: { value: 'eng' } })
    await waitFor(() => expect(screen.queryByLabelText('Canonical Drift Comparison')).toBeNull())
    expect(window.location.hash).not.toContain('drawer=drift')
  })

  test('MapView drift pill opens the clicked non-selected Spine card, not the current selection', async () => {
    const first = makeDriftItem({
      entityId: 'prod-1',
      entityName: 'First Item',
      systemName: 'Linear',
      externalId: 'LIN-1',
      canWrite: true,
      canWriteback: true,
    })
    const second = makeDriftItem({
      entityId: 'prod-2',
      entityName: 'Second Item',
      systemName: 'GitHub',
      externalId: 'GH-2',
      canWrite: true,
      canWriteback: true,
    })
    const makeCard = (id, name) => ({
      id,
      name,
      title: name,
      kind_label: 'Product',
      grounding: { stage: 'established', stage_label: 'Established' },
      supersession: null,
      capabilities: { can_write: true, can_promote: true, can_writeback: true },
      neighbors: [],
    })
    const spinePayload = {
      columns: [
        { id: 'markets_segments', label: 'Markets & Segments', items: [], total: 0 },
        { id: 'pain_points_jobs', label: 'Pain Points & Jobs', items: [], total: 0 },
        {
          id: 'products_features',
          label: 'Products & Features',
          items: [makeCard('prod-1', 'First Item'), makeCard('prod-2', 'Second Item')],
          total: 2,
        },
        { id: 'journeys_workflows', label: 'Journeys & Workflows', items: [], total: 0 },
      ],
      strips: [],
      items: [makeCard('prod-1', 'First Item'), makeCard('prod-2', 'Second Item')],
      total_count: 2,
      contested_count: 0,
      established_count: 2,
      emerging_count: 0,
      capabilities: { can_write: true },
    }
    const fetchMock = vi.fn(async (url) => {
      const s = String(url)
      const jsonResp = (body) =>
        new Response(JSON.stringify(body), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      if (s.includes('/sense-making/drift')) {
        return jsonResp({
          items: [first, second],
          total: 2,
          count: 2,
          capabilities: { can_write: true, can_writeback: true },
        })
      }
      if (s.includes('/sense-making/spine')) return jsonResp(spinePayload)
      if (s.includes('/sense-making/goals')) return jsonResp({ goals: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions')) {
        return jsonResp({ decisions: [], capabilities: { can_write: true } })
      }
      if (s.includes('/sense-making/indicators/feeds')) {
        return jsonResp({ connected: [], catalog: [] })
      }
      return jsonResp({})
    })
    const graphs = [{ graph_id: 'default', name: 'Default', is_default: true }]
    const { container } = render(
      <MapView
        orgId="org-w3c2"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={vi.fn()}
        initialRoute={{ kind: 'spine', id: 'prod-1', graphId: 'default', drawer: null }}
      />,
    )
    await waitFor(() =>
      expect(container.querySelector('[data-drift-pill="prod-2"]')).toBeTruthy(),
    )
    // prod-1 is selected; clicking prod-2's drift pill must open prod-2's comparison
    fireEvent.click(container.querySelector('[data-drift-pill="prod-2"]'))
    await waitFor(() => expect(screen.getByLabelText('Official GitHub record')).toBeTruthy())
    expect(screen.getByText('GH-2')).toBeTruthy()
    expect(screen.queryByLabelText('Official Linear record')).toBeNull()
  })
})

describe('Wave 4B Low-Fatigue Clarify Queue UI (#15903)', () => {
  function makeClarifyItem({
    id = 'clarify_1',
    kind = 'merge_entities',
    summary = 'Merge duplicate items "Checkout API" and "Checkout Service"?',
    confidence = 0.91,
    entityIds = ['ent_1', 'ent_2'],
    canWrite = true,
    canPromote = true,
  } = {}) {
    return {
      id,
      kind,
      summary,
      confidence,
      impact: 0.8,
      voi_score: 0.728,
      entity_ids: entityIds,
      source_ids: ['src_1'],
      payload: { survivor_id: entityIds[0], candidate_id: entityIds[1] },
      pattern_key: 'merge:checkout',
      status: 'open',
      snoozed_until: null,
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
      workspace_url: `https://app.premiselabs.co/#/map/entity/${entityIds[0]}?drawer=clarify`,
      capabilities: {
        can_write: canWrite,
        can_promote: canPromote,
        can_writeback: false,
      },
    }
  }

  test('ClarifyDrawer renders plain-English copy (zero jargon/provider names), filters Batch Accept by promotion authority, invokes per-item actions, hides controls for read-only callers, and persists empty-state notices', () => {
    const onAcceptItem = vi.fn()
    const onBatchAccept = vi.fn()
    const onSnoozeItem = vi.fn()
    const onMuteItem = vi.fn()
    const onDismissItem = vi.fn()
    const onViewEntity = vi.fn()

    const restrictedMerge = makeClarifyItem({
      id: 'clarify_merge_no_promote',
      kind: 'merge_entities',
      summary: 'Combine "Billing Engine" and "Billing Core" into one item?',
      confidence: 0.93,
      entityIds: ['ent_bill_1', 'ent_bill_2'],
      canWrite: true,
      canPromote: false,
    })
    const highBridge = makeClarifyItem({
      id: 'clarify_bridge_high',
      kind: 'bridge_to_spine',
      summary: 'Connect "Checkout Reliability" to the "Payments" product area?',
      confidence: 0.88,
      entityIds: ['ent_rel_1'],
      canWrite: true,
      canPromote: false,
    })
    const mediumClaim = makeClarifyItem({
      id: 'clarify_claim_med',
      kind: 'promote_claim',
      summary: 'Confirm whether "Self-serve onboarding cut setup time by 40%" is still current.',
      confidence: 0.68,
      entityIds: ['ent_claim_1'],
      canWrite: true,
      canPromote: true,
    })
    const fallbackKind = makeClarifyItem({
      id: 'clarify_other',
      kind: 'unrecognized_kind',
      summary: 'Review this suggested map update.',
      confidence: 0.62,
      entityIds: [],
      canWrite: true,
      canPromote: true,
    })

    const { container, rerender } = render(
      <ClarifyDrawer
        items={[restrictedMerge, highBridge, mediumClaim, fallbackKind]}
        totalOpen={12}
        canWrite
        onAcceptItem={onAcceptItem}
        onBatchAccept={onBatchAccept}
        onSnoozeItem={onSnoozeItem}
        onMuteItem={onMuteItem}
        onDismissItem={onDismissItem}
        onViewEntity={onViewEntity}
      />,
    )

    // Plain-English header, overflow indicator, kind labels, and confidence labels
    expect(screen.getByLabelText('Clarify queue')).toBeTruthy()
    expect(screen.getByText('Showing top 4 of 12')).toBeTruthy()
    expect(screen.getByText('Possible duplicate')).toBeTruthy()
    expect(screen.getByText('Suggested connection')).toBeTruthy()
    expect(screen.getByText('Suggested update')).toBeTruthy()
    expect(screen.getByText('Suggested improvement')).toBeTruthy()
    expect(screen.getByText('High confidence (93%)')).toBeTruthy()
    expect(screen.getByText('High confidence (88%)')).toBeTruthy()
    expect(screen.getByText('Needs your input (68%)')).toBeTruthy()

    // Zero internal jargon and zero managed-provider names
    const txt = container.textContent
    for (const forbidden of [
      'VOI',
      'voi_score',
      'IMPL',
      'NAND',
      'objectKind',
      'T0',
      'T1',
      'T4',
      'SPRT',
      'LLR',
      'Staging',
      'ConsolidationClarify',
      'pattern_key',
      'Stripe',
      'Attio',
      'PostHog',
      'CRM',
    ]) {
      expect(txt).not.toContain(forbidden)
    }

    // No nested interactive elements
    expect(container.querySelectorAll('button button')).toHaveLength(0)

    // Batch Accept only includes authorized >=85% items (excludes restrictedMerge with can_promote: false)
    const batchBtn = screen.getByRole('button', { name: 'Accept high-confidence (1)' })
    fireEvent.click(batchBtn)
    expect(onBatchAccept).toHaveBeenCalledWith(['clarify_bridge_high'])

    // Restricted merge item hides Accept but keeps Snooze 14d / Mute similar / Dismiss / View item
    const restrictedRow = container.querySelector('[data-clarify-id="clarify_merge_no_promote"]')
    expect(restrictedRow.textContent).not.toContain('Accept')
    expect(restrictedRow.textContent).toContain('Snooze 14d')

    // Per-item controls on authorized item
    const bridgeRow = container.querySelector('[data-clarify-id="clarify_bridge_high"]')
    fireEvent.click(bridgeRow.querySelector('button.primary'))
    expect(onAcceptItem).toHaveBeenCalledWith(highBridge)

    const buttons = Array.from(bridgeRow.querySelectorAll('button'))
    fireEvent.click(buttons.find((b) => b.textContent === 'Snooze 14d'))
    expect(onSnoozeItem).toHaveBeenCalledWith(highBridge)
    fireEvent.click(buttons.find((b) => b.textContent === 'Mute similar'))
    expect(onMuteItem).toHaveBeenCalledWith(highBridge)
    fireEvent.click(buttons.find((b) => b.textContent === 'Dismiss'))
    expect(onDismissItem).toHaveBeenCalledWith(highBridge)
    fireEvent.click(buttons.find((b) => b.textContent === 'View item'))
    expect(onViewEntity).toHaveBeenCalledWith('ent_rel_1')

    // Read-only callers hide all mutation buttons cleanly and show subtle read-only note
    const readOnlyItem = makeClarifyItem({
      id: 'clarify_ro',
      kind: 'bridge_to_spine',
      confidence: 0.92,
      canWrite: false,
      canPromote: false,
    })
    rerender(
      <ClarifyDrawer
        items={[readOnlyItem]}
        totalOpen={1}
        canWrite={false}
        onAcceptItem={onAcceptItem}
        onBatchAccept={onBatchAccept}
        onSnoozeItem={onSnoozeItem}
        onMuteItem={onMuteItem}
        onDismissItem={onDismissItem}
        onViewEntity={onViewEntity}
      />,
    )
    expect(screen.queryByRole('button', { name: /Accept high-confidence/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /^Accept$/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /Snooze 14d/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /Mute similar/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /^Dismiss$/i })).toBeNull()
    expect(screen.getByText(/Read-only view/i)).toBeTruthy()

    // Empty state still surfaces action confirmation notice and error alert
    rerender(
      <ClarifyDrawer
        items={[]}
        totalOpen={0}
        canWrite
        notice="Accepted 1 high-confidence suggestion."
        error="Could not dismiss question."
      />,
    )
    expect(
      screen.getByText('Everything looks clear — no open questions waiting for your input.'),
    ).toBeTruthy()
    expect(screen.getByText('Accepted 1 high-confidence suggestion.')).toBeTruthy()
    expect(screen.getByText('Could not dismiss question.')).toBeTruthy()
  })

  test('MapView renders Clarify header badge, supports ?drawer=clarify deep-link, Batch/Item actions, mutual drawer exclusion, clean Back/Close/graph-switch reset, and graceful 404 degradation', async () => {
    const highItem = makeClarifyItem({
      id: 'clarify_high',
      kind: 'bridge_to_spine',
      summary: 'Connect "Checkout API" to "Payments"?',
      confidence: 0.91,
      entityIds: ['ent_1'],
      canWrite: true,
      canPromote: true,
    })
    const medItem = makeClarifyItem({
      id: 'clarify_med',
      kind: 'promote_claim',
      summary: 'Confirm "Checkout latency dropped 30%".',
      confidence: 0.72,
      entityIds: ['ent_2'],
      canWrite: true,
      canPromote: true,
    })

    let clarifyItemsState = [highItem, medItem]
    let clarifyReturns404 = false
    let spineFetches = 0
    const recordedCalls = []

    const spinePayload = {
      columns: [
        { id: 'markets_segments', label: 'Markets & Segments', items: [], total: 0 },
        { id: 'pain_points_jobs', label: 'Pain Points & Jobs', items: [], total: 0 },
        {
          id: 'products_features',
          label: 'Products & Features',
          items: [
            {
              id: 'ent_1',
              name: 'Checkout API',
              title: 'Checkout API',
              kind_label: 'Product',
              grounding: { stage: 'established', stage_label: 'Established' },
              supersession: null,
              capabilities: { can_write: true, can_promote: true, can_writeback: false },
              neighbors: [],
            },
          ],
          total: 1,
        },
        { id: 'journeys_workflows', label: 'Journeys & Workflows', items: [], total: 0 },
      ],
      strips: [],
      items: [
        {
          id: 'ent_1',
          name: 'Checkout API',
          title: 'Checkout API',
          kind_label: 'Product',
          grounding: { stage: 'established', stage_label: 'Established' },
          supersession: null,
          capabilities: { can_write: true, can_promote: true, can_writeback: false },
          neighbors: [],
        },
      ],
      total_count: 1,
      contested_count: 0,
      established_count: 1,
      emerging_count: 0,
      capabilities: { can_write: true },
    }

    const fetchMock = vi.fn(async (url, init = {}) => {
      const s = String(url)
      const method = init.method || 'GET'
      const body = init.body ? JSON.parse(init.body) : null
      recordedCalls.push({ method, url: s, body })
      const jsonResp = (payload, status = 200) =>
        new Response(JSON.stringify(payload), {
          status,
          headers: { 'Content-Type': 'application/json' },
        })

      if (method === 'POST' && s.includes('/sense-making/clarify/batch-accept')) {
        const accepted = Array.isArray(body?.item_ids) ? body.item_ids : []
        clarifyItemsState = clarifyItemsState.filter((it) => !accepted.includes(it.id))
        return jsonResp({
          accepted_ids: accepted,
          skipped_ids: [],
          count: accepted.length,
          results: [],
          capabilities: { can_write: true, can_promote: true },
        })
      }
      if (method === 'POST' && s.includes('/sense-making/clarify/') && s.includes('/snooze')) {
        const targetId = s.split('/sense-making/clarify/')[1].split('/snooze')[0]
        clarifyItemsState = clarifyItemsState.filter((it) => it.id !== targetId)
        return jsonResp({
          id: targetId,
          status: body?.mute ? 'muted' : 'open',
          snoozed_until: new Date(Date.now() + 86400_000 * (body?.days || 14)).toISOString(),
        })
      }
      if (method === 'POST' && s.includes('/sense-making/clarify/') && s.includes('/dismiss')) {
        const targetId = s.split('/sense-making/clarify/')[1].split('/dismiss')[0]
        clarifyItemsState = clarifyItemsState.filter((it) => it.id !== targetId)
        return jsonResp({ id: targetId, status: 'dismissed' })
      }
      if (s.includes('/sense-making/clarify')) {
        if (clarifyReturns404) {
          return jsonResp({ detail: 'Not found' }, 404)
        }
        return jsonResp({
          items: clarifyItemsState,
          count: clarifyItemsState.length,
          total_open: clarifyItemsState.length,
          fatigue_cap: 5,
          batch_accept_eligible: clarifyItemsState.filter((i) => i.confidence >= 0.85).length,
          capabilities: { can_write: true, can_promote: true },
        })
      }
      if (s.includes('/sense-making/drift')) {
        return jsonResp({
          items: [
            {
              entity_id: 'ent_1',
              entity_name: 'Checkout API',
              system_name: 'Linear',
              external_id: 'LIN-1',
              official_state: { status: 'Active' },
              contradicting_signals: [],
              reality_confidence: 0.4,
              capabilities: { can_write: true, can_writeback: false },
            },
          ],
          total: 1,
          count: 1,
          capabilities: { can_write: true },
        })
      }
      if (s.includes('/sense-making/spine')) {
        spineFetches += 1
        return jsonResp(spinePayload)
      }
      if (s.includes('/sense-making/goals')) return jsonResp({ goals: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/decisions')) return jsonResp({ decisions: [], capabilities: { can_write: true } })
      if (s.includes('/sense-making/indicators/feeds')) return jsonResp({ connected: [], catalog: [] })
      return jsonResp({})
    })

    const graphs = [
      { graph_id: 'default', name: 'Default', is_default: true },
      { graph_id: 'eng', name: 'Engineering' },
    ]
    const onNavigateHash = vi.fn((h) => {
      window.location.hash = h
    })
    window.location.hash = '#/map/spine'

    const { rerender, container } = render(
      <MapView
        orgId="org-w4b"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: null, graphId: 'default', drawer: null }}
      />,
    )

    // 1. Header badge shows open count; opening & closing DriftDrawer must NOT wipe clarifyQueue or badge
    const clarifyBadge = await waitFor(() => {
      const btn = container.querySelector('[data-map-clarify-badge="true"]')
      expect(btn?.textContent).toBe('Clarify · 2')
      return btn
    })
    fireEvent.click(container.querySelector('[data-map-drift-badge="true"]'))
    await waitFor(() => expect(screen.getByLabelText('Canonical Drift Comparison')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: /^Close$/i }))
    await waitFor(() => expect(screen.queryByLabelText('Canonical Drift Comparison')).toBeNull())
    expect(container.querySelector('[data-map-clarify-badge="true"]')?.textContent).toBe('Clarify · 2')

    fireEvent.click(clarifyBadge)
    await waitFor(() => expect(screen.getByLabelText('Clarify queue')).toBeTruthy())
    expect(window.location.hash).toContain('drawer=clarify')

    // 2. Batch Accept calls /batch-accept with authorized item_ids & refreshes map data
    const spineFetchesBeforeAccept = spineFetches
    fireEvent.click(screen.getByRole('button', { name: 'Accept high-confidence (1)' }))
    await waitFor(() =>
      expect(
        recordedCalls.some(
          (c) =>
            c.method === 'POST' &&
            c.url.includes('/sense-making/clarify/batch-accept') &&
            c.body?.min_confidence === 0.85 &&
            JSON.stringify(c.body?.item_ids) === JSON.stringify(['clarify_high']),
        ),
      ).toBe(true),
    )
    await waitFor(() => expect(spineFetches).toBeGreaterThan(spineFetchesBeforeAccept))
    await waitFor(() => expect(screen.getByText('Accepted 1 high-confidence suggestion.')).toBeTruthy())
    expect(container.querySelector('[data-map-clarify-badge="true"]')?.textContent).toBe('Clarify · 1')

    // 3. Snooze 14d on remaining item sends days: 14, mute: false and keeps confirmation notice in empty state
    fireEvent.click(screen.getByRole('button', { name: 'Snooze 14d' }))
    await waitFor(() =>
      expect(
        recordedCalls.some(
          (c) =>
            c.method === 'POST' &&
            c.url.includes('/sense-making/clarify/clarify_med/snooze') &&
            c.body?.days === 14 &&
            c.body?.mute === false,
        ),
      ).toBe(true),
    )
    await waitFor(() =>
      expect(
        screen.getByText('Everything looks clear — no open questions waiting for your input.'),
      ).toBeTruthy(),
    )
    expect(screen.getByText('Snoozed for 14 days.')).toBeTruthy()

    // 4. Opening Drift closes Clarify; opening Clarify closes Drift
    const driftBadge = container.querySelector('[data-map-drift-badge="true"]')
    fireEvent.click(driftBadge)
    await waitFor(() => expect(screen.getByLabelText('Canonical Drift Comparison')).toBeTruthy())
    expect(screen.queryByLabelText('Clarify queue')).toBeNull()
    expect(window.location.hash).toContain('drawer=drift')
    expect(window.location.hash).not.toContain('drawer=clarify')

    fireEvent.click(container.querySelector('[data-map-clarify-badge="true"]'))
    await waitFor(() => expect(screen.getByLabelText('Clarify queue')).toBeTruthy())
    expect(screen.queryByLabelText('Canonical Drift Comparison')).toBeNull()
    expect(window.location.hash).toContain('drawer=clarify')

    // 5. Close button clears ?drawer=clarify
    fireEvent.click(screen.getByRole('button', { name: /^Close$/i }))
    await waitFor(() => expect(screen.queryByLabelText('Clarify queue')).toBeNull())
    expect(window.location.hash).not.toContain('drawer=clarify')

    // 6. Deep-link ?drawer=clarify opens drawer; browser Back closes it
    rerender(
      <MapView
        orgId="org-w4b"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: null, graphId: 'default', drawer: 'clarify' }}
      />,
    )
    await waitFor(() => expect(screen.getByLabelText('Clarify queue')).toBeTruthy())

    rerender(
      <MapView
        orgId="org-w4b"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: null, graphId: 'default', drawer: null }}
      />,
    )
    await waitFor(() => expect(screen.queryByLabelText('Clarify queue')).toBeNull())

    // 7. Switching graph while Clarify is open resets drawer & degrades gracefully if /clarify returns 404
    clarifyReturns404 = true
    rerender(
      <MapView
        orgId="org-w4b"
        graphs={graphs}
        fetchImpl={fetchMock}
        onNavigateHash={onNavigateHash}
        initialRoute={{ kind: 'spine', id: null, graphId: 'default', drawer: 'clarify' }}
      />,
    )
    await waitFor(() => expect(screen.getByLabelText('Clarify queue')).toBeTruthy())
    const graphSelect = screen.getByLabelText(/Active graph/i)
    fireEvent.change(graphSelect, { target: { value: 'eng' } })
    await waitFor(() => expect(screen.queryByLabelText('Clarify queue')).toBeNull())
    expect(window.location.hash).not.toContain('drawer=clarify')
    await waitFor(() =>
      expect(container.querySelector('[data-map-clarify-badge="true"]')?.textContent).toBe('Clarify'),
    )
  })
})

describe('Wave 3B.1 (#16673) entity criteria & decision UI parity', () => {
  test('DecisionArgumentGraph renders role-aware kickers, structural criterion links, source citations and entity deep links', () => {
    const fixture = makeDecisionFixture({
      nodes: [
        {
          id: 'goal-1',
          title: 'Zero-downtime releases',
          kind: 'core:goal',
          kind_label: 'Goal',
          role: 'goal',
          ep_state: 'measured',
          belief: 0.82,
          belief_label: '82% confidence',
          sources: [{ id: 'src-goal', title: 'Q4 Goals doc', url: 'https://example.com/goals' }],
        },
        {
          id: 'req-1',
          title: 'Support SSO admins',
          kind: 'product-strategy:requirement',
          kind_label: 'Requirement',
          role: 'criterion',
          ep_state: 'absent',
          belief_label: 'Unmeasured',
        },
        {
          id: 'claim-sup',
          title: 'Automated metric rollback cuts MTTR by 60%',
          kind: 'statement',
          kind_label: 'Claim',
          role: 'claim',
          mechanism: 'IMPL',
          ep_state: 'measured',
          belief: 0.9,
          belief_label: '90% confidence',
          sources: [{ id: 'src-1', title: 'SRE benchmark report', url: 'https://example.com/sre' }],
        },
        {
          id: 'claim-ref',
          title: 'Requires cluster CRD upgrade',
          kind: 'statement',
          kind_label: 'Claim',
          role: 'claim',
          mechanism: 'NAND',
          ep_state: 'measured',
          belief: 0.72,
          belief_label: '72% confidence',
        },
      ],
      edges: [
        {
          id: 'e-struct-goal',
          from_id: 'opt-1',
          to_id: 'goal-1',
          predicate: 'addresses',
          display_label: 'Works toward',
          mechanism: 'addresses',
          edge_class: 'structural',
          argument_weight: 0,
          signal_weight: 0,
          mitigations: [],
        },
        {
          id: 'e-struct-req',
          from_id: 'opt-1',
          to_id: 'req-1',
          predicate: 'dependsOn',
          display_label: 'Depends on',
          mechanism: 'dependsOn',
          edge_class: 'structural',
          argument_weight: 0,
          signal_weight: 0,
          mitigations: [],
        },
        {
          id: 'e-sup',
          from_id: 'claim-sup',
          to_id: 'opt-1',
          mechanism: 'IMPL',
          display_label: 'Supports',
          signal_label: 'High weighted support',
          signal_weight: 0.86,
          operator_id: 'op-sup-1',
          mitigations: [],
        },
        {
          id: 'e-ref',
          from_id: 'claim-ref',
          to_id: 'opt-1',
          mechanism: 'NAND',
          display_label: 'Refutes',
          signal_label: 'Moderate concern',
          signal_weight: 0.35,
          operator_id: 'op-ref-1',
          mitigations: [],
        },
      ],
    })

    const { container } = render(
      <DecisionArgumentGraph decisionGraph={fixture} canWrite={false} />,
    )

    expect(screen.getByText('Goal criterion')).toBeTruthy()
    expect(screen.getByText('Requirement')).toBeTruthy()
    expect(screen.getByText('Supporting claim')).toBeTruthy()
    expect(screen.getByText('Counter-claim')).toBeTruthy()
    expect(screen.getByText('SRE benchmark report')).toBeTruthy()
    expect(screen.getByText('Works toward')).toBeTruthy()
    const goalLink = screen.getByRole('link', { name: /Open goal/i })
    expect(goalLink.getAttribute('href')).toBe('#/map/entity/goal-1')
    const entityLink = screen.getByRole('link', { name: /Open entity/i })
    expect(entityLink.getAttribute('href')).toBe('#/map/entity/req-1')
    expect(container.textContent).not.toMatch(/\bIMPL\b|\bNAND\b|objectKind|T0|T1|T2|T3|T4|Staging/)
  })

  test('GoalCascadeMap renders clickable linked Decision pills on Goal cards navigating to #/map/decisions/<id>', () => {
    const onOpenDecision = vi.fn()
    const cascade = makeCascadeFixture({
      related_decisions: [
        {
          decision_id: 'dec-1',
          id: 'dec-1',
          title: 'Pick canary controller',
          via_entity_ids: ['goal-1'],
        },
      ],
    })
    render(
      <GoalCascadeMap cascade={cascade} canWrite={false} onOpenDecision={onOpenDecision} />,
    )

    const pill = screen.getByRole('link', { name: /Pick canary controller/i })
    expect(pill.getAttribute('href')).toBe('#/map/decisions/dec-1')
    fireEvent.click(pill)
    expect(onOpenDecision).toHaveBeenCalledWith('dec-1')
  })

  test('SpatialCanvas respects minInitialZoom for wide schemas while defaulting to 70%', () => {
    const wideLayout = { width: 2200, height: 800, nodes: [], edges: [], focalIds: [] }
    const { container, rerender } = render(<SpatialCanvas layout={wideLayout} />)
    expect(container.querySelector('.sm-zoom-pct')?.textContent).toBe('70%')
    rerender(<SpatialCanvas layout={wideLayout} focalKey="blueprint" minInitialZoom={0.35} />)
    expect(container.querySelector('.sm-zoom-pct')?.textContent).toBe('38%')
  })

  test('DecisionArgumentGraph truncates long goal pill, styles low confidence as bad, and uses kind label for non-Point nodes', () => {
    const fixture = makeDecisionFixture({
      affected_goals: [{ id: 'g-long', title: 'Cut median customer onboarding time below two minutes worldwide' }],
      options: [
        {
          option_id: 'opt-win',
          id: 'opt-win',
          title: 'Option A',
          rank: 1,
          ep_state: 'measured',
          confidence: 0.78,
          belief: 0.78,
          belief_label: '78% scenario confidence',
        },
        {
          option_id: 'opt-lose',
          id: 'opt-lose',
          title: 'Option B',
          rank: 2,
          ep_state: 'measured',
          confidence: 0.27,
          belief: 0.27,
          belief_label: 'Refuted · 27% scenario confidence',
        },
      ],
      nodes: [
        {
          id: 'proj-1',
          layer: 'Object',
          kind_label: 'Project',
          title: 'Onboarding Seed & Spine Launch',
          role: 'claim',
          ep_state: 'absent',
        },
      ],
      edges: [
        {
          id: 'e-proj',
          from_id: 'proj-1',
          to_id: 'opt-win',
          predicate: 'addresses',
          display_label: 'Addresses',
          mechanism: 'IMPL',
          mitigations: [],
        },
      ],
    })
    render(<DecisionArgumentGraph decisionGraph={fixture} canWrite={false} />)
    fireEvent.click(screen.getByRole('button', { name: /All Options \(2\)/i }))
    const goalPill = screen.getByTitle('Cut median customer onboarding time below two minutes worldwide')
    expect(goalPill.className).toContain('sm-pill-truncate')
    const lowConfPill = screen.getByText('Refuted · 27% scenario confidence')
    expect(lowConfPill.className).toContain('bad')
    expect(lowConfPill.className).not.toContain('good')

    fireEvent.click(screen.getByRole('button', { name: /Argument Graph/i }))
    expect(screen.getByText('Project')).toBeTruthy()
  })

  test('SpatialEdges omits upward glyph on structural edges while keeping it on epistemic support edges', () => {
    const edges = [
      {
        id: 'e-flow',
        from_id: 'a',
        to_id: 'b',
        display_label: 'Addresses goal',
        predicate: 'addresses',
        mechanism: 'IMPL',
        operator_id: 'op-flow',
        edge_kind: 'operator',
        d: 'M 0 0 L 100 100',
        pillX: 50,
        pillY: 50,
        mitigations: [],
      },
      {
        id: 'e-contain',
        from_id: 'a',
        to_id: 'b2',
        display_label: 'Includes',
        predicate: 'hasPart',
        mechanism: 'IMPL',
        operator_id: 'op-contain',
        edge_kind: 'operator',
        d: 'M 0 0 L 100 120',
        pillX: 60,
        pillY: 60,
        mitigations: [],
      },
      {
        id: 'e-model',
        from_id: 'a',
        to_id: 'b3',
        display_label: 'Implements',
        visual_role: 'flow',
        tone: 'ok',
        edge_kind: 'structural',
        d: 'M 0 20 L 100 140',
        pillX: 70,
        pillY: 80,
        mitigations: [],
      },
      {
        id: 'e-compare',
        from_id: 'a',
        to_id: 'b4',
        display_label: 'Rank #1',
        predicate: 'consideredIn',
        tone: 'ok',
        epistemic: false,
        d: 'M 0 30 L 100 150',
        pillX: 80,
        pillY: 90,
        mitigations: [],
      },
      {
        id: 'e-ep',
        from_id: 'c',
        to_id: 'd',
        display_label: 'Supports',
        mechanism: 'IMPL',
        visual_role: 'epistemic',
        d: 'M 200 0 L 300 100',
        pillX: 250,
        pillY: 50,
        mitigations: [],
      },
    ]
    const { container } = render(<SpatialEdges edges={edges} overlay width={400} height={200} />)
    const flowBtn = container.querySelector('button[title="Addresses goal"]')
    const containBtn = container.querySelector('button[title="Includes"]')
    const modelBtn = container.querySelector('button[title="Implements"]')
    const compareBtn = container.querySelector('button[title="Rank #1"]')
    const epBtn = container.querySelector('button[title="Supports"]')
    expect(flowBtn.querySelector('svg')).toBeNull()
    expect(containBtn.querySelector('svg')).toBeNull()
    expect(modelBtn.querySelector('svg')).toBeNull()
    expect(compareBtn.querySelector('svg')).toBeNull()
    expect(epBtn.querySelector('svg')).not.toBeNull()
  })

  test('GoalCascadeMap renders direct hasTarget orphanTargets on the zoomed root Goal card', () => {
    const cascade = makeCascadeFixture({
      indicators: [],
      targets: [
        { id: 't-1', display_text: 'Under 1.5s p95', title: 'Under 1.5s p95' },
      ],
    })
    render(<GoalCascadeMap cascade={cascade} canWrite={false} />)
    expect(screen.getByText('Under 1.5s p95')).toBeTruthy()
    expect(screen.getByText('Target')).toBeTruthy()
  })

  test('BusinessSpineView excludes off-spine neighbor IDs from card, trace bar, and drawer counts', () => {
    const spineData = {
      total_count: 2,
      established_count: 1,
      emerging_count: 1,
      contested_count: 0,
      columns: [
        {
          id: 'products_features',
          label: 'Products & Features',
          total: 2,
          items: [
            {
              id: 'sp-1',
              name: 'Spine Alpha',
              kind_label: 'Product',
              grounding: { stage: 'established', distinct_sources: 2, decision_links: 0, goal_links: 0 },
              neighbors: ['sp-2', 'off-spine-team-1'],
            },
            {
              id: 'sp-2',
              name: 'Spine Beta',
              kind_label: 'Feature',
              grounding: { stage: 'emerging', distinct_sources: 0, decision_links: 0, goal_links: 0 },
              neighbors: ['sp-1'],
            },
          ],
        },
      ],
      strips: [],
    }
    render(<BusinessSpineView spineData={spineData} selectedId="sp-1" />)
    const card = document.querySelector('[data-spine-id="sp-1"]')
    expect(card.textContent).toContain('1 link')
    expect(card.textContent).not.toContain('2 links')
    const statusBar = screen.getByRole('status')
    expect(statusBar.textContent).toContain('1 connected item')
    expect(screen.getByText('Connected Business Map items (1)')).toBeTruthy()
  })
})

describe('#17488 Entity hold resolution & reversible unmerge UI', () => {
  test('ClarifyDrawer renders Merge / Keep Separate / Snooze for held entity match and invokes callbacks', () => {
    const onResolveHoldMerge = vi.fn()
    const onResolveHoldKeepSeparate = vi.fn()
    const onSnoozeItem = vi.fn()
    const onAcceptItem = vi.fn()
    const hold = {
      id: 'clarify__entity_hold__abc',
      kind: 'entity_hold',
      summary: 'Is "billing v2 ledger" the same entity as "billing v3 ledger"?',
      confidence: 0.5,
      impact: 0.8,
      voi_score: 0.4,
      entity_ids: ['ent-cand'],
      source_ids: [],
      payload: {
        mention: 'billing v2 ledger',
        candidates: [{ id: 'ent-cand', name: 'billing v3 ledger' }],
        hold_reason: 'vetoed',
        source_quote: 'We reviewed billing v2 ledger today.',
      },
      status: 'open',
      capabilities: { can_write: true, can_promote: true, can_writeback: false },
    }
    const { container } = render(
      <ClarifyDrawer
        items={[hold]}
        totalOpen={1}
        canWrite
        onAcceptItem={onAcceptItem}
        onResolveHoldMerge={onResolveHoldMerge}
        onResolveHoldKeepSeparate={onResolveHoldKeepSeparate}
        onSnoozeItem={onSnoozeItem}
      />,
    )
    expect(screen.getByText('Possible entity match')).toBeTruthy()
    const row = container.querySelector('[data-clarify-id="clarify__entity_hold__abc"]')
    expect(row.textContent).not.toContain('Accept')
    fireEvent.click(within(row).getByRole('button', { name: 'Merge' }))
    expect(onResolveHoldMerge).toHaveBeenCalledWith(hold)
    fireEvent.click(within(row).getByRole('button', { name: 'Keep Separate' }))
    expect(onResolveHoldKeepSeparate).toHaveBeenCalledWith(hold)
    fireEvent.click(within(row).getByRole('button', { name: 'Snooze 14d' }))
    expect(onSnoozeItem).toHaveBeenCalledWith(hold)
    expect(onAcceptItem).not.toHaveBeenCalled()
  })

  test('ClarifyDrawer requires an explicit candidate choice for a multi-candidate hold', () => {
    const onResolveHoldMerge = vi.fn()
    const hold = {
      id: 'clarify__entity_hold__multi',
      kind: 'entity_hold',
      summary: 'Is "Ledger Cores" the same entity as one of the existing entities?',
      confidence: 0.5,
      entity_ids: ['cand-a', 'cand-b'],
      payload: {
        mention: 'Ledger Cores',
        candidates: [
          { id: 'cand-a', name: 'Ledger Core A' },
          { id: 'cand-b', name: 'Ledger Core B' },
        ],
      },
      status: 'open',
      capabilities: { can_write: true, can_promote: true, can_writeback: false },
    }
    const { container } = render(
      <ClarifyDrawer
        items={[hold]}
        totalOpen={1}
        canWrite
        onResolveHoldMerge={onResolveHoldMerge}
      />,
    )
    const row = container.querySelector('[data-clarify-id="clarify__entity_hold__multi"]')
    expect(within(row).queryByRole('button', { name: 'Merge', exact: true })).toBeNull()
    fireEvent.click(within(row).getByRole('button', { name: 'Merge into Ledger Core B' }))
    expect(onResolveHoldMerge).toHaveBeenCalledWith(hold, 'cand-b')
  })

  test('HistoryDrawer shows merge provenance receipt and requires confirmation before Unmerge', () => {
    const onUnmerge = vi.fn()
    const receipt = {
      merge_id: 'em_123',
      survivor_id: 'ent-a',
      merged_id: 'ent-b',
      merged_at: '2026-12-27T16:00:00Z',
      method: 'user_forced',
      added_aliases: ['beta variant'],
      repointed_edges: [{}, {}],
      reversed: false,
    }
    const history = {
      entity: { id: 'ent-a', title: 'Acme Platform Core' },
      capabilities: { can_promote: true },
      merge: { receipts: [receipt], current_receipt: null, can_unmerge: true },
      sources: [],
      revisions: [],
      readings: [],
      confidence_history: [],
    }
    const { container } = render(
      <HistoryDrawer history={history} onUnmerge={onUnmerge} />,
    )
    expect(screen.getByLabelText('Merge history')).toBeTruthy()
    expect(container.textContent).toContain('Merged "ent-b" into "ent-a"')
    expect(container.textContent).toContain('Aliases added 1')
    const unmergeButton = screen.getByRole('button', { name: 'Unmerge' })
    fireEvent.click(unmergeButton)
    expect(onUnmerge).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Confirm unmerge' }))
    expect(onUnmerge).toHaveBeenCalledWith(receipt)

    // Reversed receipts render as history and offer no Unmerge control.
    const reversedHistory = {
      ...history,
      merge: {
        receipts: [{ ...receipt, reversed: true, reversed_at: '2026-12-27T16:05:00Z' }],
        current_receipt: null,
        can_unmerge: false,
      },
    }
    const r2 = render(<HistoryDrawer history={reversedHistory} onUnmerge={onUnmerge} />)
    expect(r2.container.textContent).toContain('Unmerged "ent-b" from "ent-a"')
    expect(within(r2.container).queryByRole('button', { name: 'Unmerge' })).toBeNull()
  })
})
