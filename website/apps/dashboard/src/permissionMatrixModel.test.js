// permissionMatrixModel.test.js — Stage 5 (#17585) unit tests for the reusable
// 4-column permission matrix state model, User ∩ Agent ceiling enforcement,
// narrow-vs-widen delta classification, wire payloads, and 150-graph filter speed.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  agentPatchFromMatrix,
  apiKeyPayloadFromMatrix,
  clampMatrixToCeiling,
  classifyScopeDelta,
  computeCeilingConstraints,
  emptyCaps,
  filterMatrixGraphs,
  graphColumnState,
  matrixFromConnectedAgent,
  normalizeServerEquivalentAllMode,
  prepareConnectedAgentMatrix,
  setMatrixAllGraphsMode,
  shareTriState,
  summarizeMatrix,
  summarizeScopeDeltaAdded,
  toggleGraphCell,
  toggleSpaceCell,
  userCeilingForRole,
  validateApiKeyMatrix,
  validateConnectedAgentMatrix,
} from './permissionMatrixModel.js'

const GRAPHS = [
  { graph_id: 'g_prod', name: 'Product' },
  { graph_id: 'g_eng', name: 'Engineering' },
  { graph_id: 'g_sales', name: 'Sales' },
]

const SPACES = {
  g_eng: [
    { scope_id: 'core', name: 'Core' },
    { scope_id: 'infra', name: 'Infra' },
  ],
}

test('#17585: Graph -> Space -> Raw Source toggles compute indeterminate parent states', () => {
  let m = { mode: 'selected', allCaps: emptyCaps(), graphs: {}, spaces: {} }
  // Grant Read across all 3 graphs
  for (const g of GRAPHS) {
    m = toggleGraphCell(m, g.graph_id, 'read', true, { graphs: GRAPHS, spacesByGraph: SPACES })
  }
  assert.equal(graphColumnState(m, 'g_eng', 'read', SPACES.g_eng), 'checked')
  assert.equal(graphColumnState(m, 'g_eng', 'write', SPACES.g_eng), 'unchecked')

  // Grant Write + Delete only on Engineering / Core space -> parent becomes mixed ([–])
  m = toggleSpaceCell(m, 'g_eng', 'core', 'write', true, { graphs: GRAPHS, spacesByGraph: SPACES })
  m = toggleSpaceCell(m, 'g_eng', 'core', 'delete', true, { graphs: GRAPHS, spacesByGraph: SPACES })

  assert.equal(graphColumnState(m, 'g_eng', 'write', SPACES.g_eng), 'mixed')
  assert.equal(graphColumnState(m, 'g_eng', 'delete', SPACES.g_eng), 'mixed')
  assert.equal(graphColumnState(m, 'g_eng', 'share', SPACES.g_eng), 'unchecked')

  // Raw Source requires Read: turning Read off clears allow_raw_sources
  m = toggleSpaceCell(m, 'g_eng', 'core', 'allow_raw_sources', true, { graphs: GRAPHS, spacesByGraph: SPACES })
  assert.equal(m.spaces.g_eng.core.allow_raw_sources, true)
  m = toggleSpaceCell(m, 'g_eng', 'core', 'read', false, { graphs: GRAPHS, spacesByGraph: SPACES })
  assert.equal(m.spaces.g_eng.core.allow_raw_sources, false)
  assert.equal(m.spaces.g_eng.core.write, false)
})

test('#17585: User ∩ Agent ceiling enforces role caps and flags capped grants', () => {
  const viewerCeiling = userCeilingForRole('viewer')
  const memberCeiling = userCeilingForRole('member')
  assert.deepEqual(viewerCeiling.actions, ['read'])
  assert.equal(memberCeiling.actions.includes('share_external'), false)
  assert.equal(memberCeiling.actions.includes('share_internal'), true)

  const stored = matrixFromConnectedAgent({
    capabilities: ['read', 'write', 'share_external'],
    graph_scope: { mode: 'all' },
  }, GRAPHS)

  const viewerCheck = computeCeilingConstraints(stored, viewerCeiling)
  assert.equal(viewerCheck.capped, true)
  assert.deepEqual(viewerCheck.cappedActions, ['write', 'share_external'])

  const memberCheck = computeCeilingConstraints(stored, memberCeiling)
  assert.equal(memberCheck.capped, true)
  assert.deepEqual(memberCheck.cappedActions, ['share_external'])

  const ownerCheck = computeCeilingConstraints(stored, userCeilingForRole('owner'))
  assert.equal(ownerCheck.capped, false)
})

test('#17585: classifyScopeDelta distinguishes narrowing vs widening accurately', () => {
  const before = matrixFromConnectedAgent({
    capabilities: ['read', 'write'],
    graph_scope: { mode: 'selected', graphs: { g_prod: ['read', 'write'], g_eng: ['read'] } },
  }, GRAPHS)

  // Narrowing: removing write from g_prod
  const narrowed = toggleGraphCell(before, 'g_prod', 'write', false, { graphs: GRAPHS })
  assert.equal(classifyScopeDelta(before, narrowed, GRAPHS).kind, 'narrowing')

  // Widening: adding delete on g_prod
  const widened = toggleGraphCell(before, 'g_prod', 'delete', true, { graphs: GRAPHS })
  assert.equal(classifyScopeDelta(before, widened, GRAPHS).kind, 'widening')

  // Unchanged
  assert.equal(classifyScopeDelta(before, before, GRAPHS).kind, 'unchanged')
})

test('#17585: wire serializers match /v1/me/agents and /v1/team/keys contracts', () => {
  let m = { mode: 'selected', allCaps: emptyCaps(), graphs: {}, spaces: {} }
  m = toggleGraphCell(m, 'g_prod', 'write', true, { graphs: GRAPHS })
  m = toggleGraphCell(m, 'g_eng', 'read', true, { graphs: GRAPHS })

  const agentPatch = agentPatchFromMatrix(m)
  assert.deepEqual(agentPatch, {
    capabilities: ['read', 'write'],
    graph_scope: {
      mode: 'selected',
      graphs: {
        g_prod: ['read', 'write'],
        g_eng: ['read'],
      },
    },
  })

  const mWithDelete = toggleGraphCell(m, 'g_prod', 'delete', true, { graphs: GRAPHS })
  const keyPayload = apiKeyPayloadFromMatrix(mWithDelete, GRAPHS)
  assert.deepEqual(keyPayload, {
    graph_id: 'g_prod',
    scopes: ['graphs:read', 'graphs:write'],
    read_scope_mode: 'selected',
    read_graph_ids: ['g_eng'],
  })
})

test('#17585: Builder 150-graph filter stays well under 50ms and summary reads cleanly', () => {
  const manyGraphs = Array.from({ length: 150 }, (_, i) => ({
    graph_id: `g_cust_${String(i).padStart(3, '0')}`,
    name: `Customer ${i} Workspace`,
  }))
  const t0 = performance.now()
  const hits = filterMatrixGraphs(manyGraphs, { query: 'customer 14' })
  const elapsedMs = performance.now() - t0
  assert.ok(hits.length > 0, 'matching graphs found')
  assert.ok(elapsedMs < 50, `expected < 50ms filter time, got ${elapsedMs.toFixed(2)}ms`)

  let m = { mode: 'selected', allCaps: emptyCaps(), graphs: {}, spaces: {} }
  m = toggleGraphCell(m, 'g_prod', 'read', true, { graphs: GRAPHS, spacesByGraph: SPACES })
  m = toggleGraphCell(m, 'g_sales', 'read', true, { graphs: GRAPHS, spacesByGraph: SPACES })
  m = toggleGraphCell(m, 'g_eng', 'read', true, { graphs: GRAPHS, spacesByGraph: SPACES })
  m = toggleSpaceCell(m, 'g_eng', 'core', 'write', true, { graphs: GRAPHS, spacesByGraph: SPACES })
  m = toggleSpaceCell(m, 'g_eng', 'core', 'delete', true, { graphs: GRAPHS, spacesByGraph: SPACES })
  const line = summarizeMatrix(m, GRAPHS, { advanced: true, spacesByGraph: SPACES })
  assert.match(line, /Engineering \/ Core \(Read, Write, Delete\)/)
  assert.match(line, /Raw sources off/)
  assert.match(line, /Share off/)
})

test('#17585 review P0/P1/P2: apiKeyPayloadFromMatrix fails closed on empty/multi-write and uses _OWNER_SCOPE_ALLOWLIST only', () => {
  // Empty All-graphs must NEVER return { scopes: [] } (which POST /v1/team/keys treats as unrestricted tt_ owner key)
  const emptyAll = { mode: 'all', allCaps: emptyCaps(), graphs: {}, spaces: {} }
  assert.equal(validateApiKeyMatrix(emptyAll, GRAPHS).ok, false)
  assert.ok(apiKeyPayloadFromMatrix(emptyAll, GRAPHS).__invalid, 'empty all-graphs must return __invalid')

  // Empty Selected must fail closed too
  const emptySelected = { mode: 'selected', allCaps: emptyCaps(), graphs: {}, spaces: {} }
  assert.equal(validateApiKeyMatrix(emptySelected, GRAPHS).ok, false)
  assert.ok(apiKeyPayloadFromMatrix(emptySelected, GRAPHS).__invalid, 'empty selected must return __invalid')

  // Read + Write + Delete emits ONLY allowlisted 'graphs:read' + 'graphs:write'
  // (NEVER 'graphs:delete', which is graph-lifecycle deletion, nor unallowlisted
  // 'graphs:delete_content' / 'graphs:share_*'). On non-agent API keys,
  // `graphs:write` bundles content Delete (`agent_permissions.py` + `key_permissions.py`).
  const withDelete = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: {
      g_prod: { ...emptyCaps(), read: true, write: true, delete: true, share_internal: true, share_external: true },
    },
    spaces: {},
  }
  const delPayload = apiKeyPayloadFromMatrix(withDelete, GRAPHS)
  assert.deepEqual(delPayload, {
    graph_id: 'g_prod',
    scopes: ['graphs:read', 'graphs:write'],
  })

  // Round 19 P1-1: Write without Delete AND Delete without Write MUST fail closed in both
  // `all` and `selected` modes so the dashboard never lies about content deletion or
  // emits graph-lifecycle `graphs:delete`.
  const writeWithoutDeleteAll = {
    mode: 'all',
    allCaps: { ...emptyCaps(), read: true, write: true, delete: false },
    graphs: {},
    spaces: {},
  }
  assert.equal(validateApiKeyMatrix(writeWithoutDeleteAll, GRAPHS).ok, false)
  assert.ok(apiKeyPayloadFromMatrix(writeWithoutDeleteAll, GRAPHS).__invalid)

  const deleteWithoutWriteAll = {
    mode: 'all',
    allCaps: { ...emptyCaps(), read: false, write: false, delete: true },
    graphs: {},
    spaces: {},
  }
  assert.equal(validateApiKeyMatrix(deleteWithoutWriteAll, GRAPHS).ok, false)
  assert.ok(apiKeyPayloadFromMatrix(deleteWithoutWriteAll, GRAPHS).__invalid)

  const writeWithoutDeleteSelected = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: { g_prod: { ...emptyCaps(), read: true, write: true, delete: false } },
    spaces: {},
  }
  assert.equal(validateApiKeyMatrix(writeWithoutDeleteSelected, GRAPHS).ok, false)
  assert.ok(apiKeyPayloadFromMatrix(writeWithoutDeleteSelected, GRAPHS).__invalid)

  const deleteOnlySingle = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: { g_prod: { ...emptyCaps(), delete: true } },
    spaces: {},
  }
  assert.equal(validateApiKeyMatrix(deleteOnlySingle, GRAPHS).ok, false)
  assert.ok(apiKeyPayloadFromMatrix(deleteOnlySingle, GRAPHS).__invalid)

  // Multiple write+delete graphs must fail closed instead of silently widening to all org graphs
  const multiWrite = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: {
      g_prod: { ...emptyCaps(), read: true, write: true, delete: true },
      g_eng: { ...emptyCaps(), read: true, write: true, delete: true },
    },
    spaces: {},
  }
  assert.equal(validateApiKeyMatrix(multiWrite, GRAPHS).ok, false)
  assert.ok(apiKeyPayloadFromMatrix(multiWrite, GRAPHS).__invalid, 'multi-write must fail closed')

  // Round 17 P2-2: selecting a literal `default` graph (lacking stable_id) alongside a named
  // graph MUST fail closed instead of silently dropping Default from read_graph_ids.
  const graphsWithLiteralDefault = [
    { graph_id: 'default', name: 'Default', kind: 'default' },
    { graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom' },
  ]
  const defaultPlusNamed = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: {
      default: { ...emptyCaps(), read: true },
      g_bbbbbbbbbbbbbbbb: { ...emptyCaps(), read: true },
    },
    spaces: {},
  }
  assert.equal(validateApiKeyMatrix(defaultPlusNamed, graphsWithLiteralDefault).ok, false)
  assert.ok(
    apiKeyPayloadFromMatrix(defaultPlusNamed, graphsWithLiteralDefault).__invalid,
    'literal default graph without stable_id must fail closed instead of dropping Default',
  )

  // Round 18 P1-1: Delete-only on G0 + Read on G1 fails closed.
  const deleteWithoutReadPlusOtherRead = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: {
      g_prod: { ...emptyCaps(), delete: true },
      g_eng: { ...emptyCaps(), read: true },
    },
    spaces: {},
  }
  assert.equal(validateApiKeyMatrix(deleteWithoutReadPlusOtherRead, GRAPHS).ok, false)
  assert.ok(apiKeyPayloadFromMatrix(deleteWithoutReadPlusOtherRead, GRAPHS).__invalid)

  // Round 18 P2-2: Server enforces MAX_READ_GRAPH_IDS = 50 on read_graph_ids.
  // 51 graphs (1 write+delete primary + 50 additional read graphs) passes; 52 graphs fails closed.
  // Independently, 50 read-only graphs passes and 51 read-only graphs fails closed.
  const graphs51 = Array.from({ length: 51 }, (_, i) => ({ graph_id: `g_m_${i}`, name: `G${i}` }))
  const mat51 = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: Object.fromEntries(
      graphs51.map((g, idx) => [g.graph_id, { ...emptyCaps(), read: true, write: idx === 0, delete: idx === 0 }]),
    ),
    spaces: {},
  }
  assert.equal(validateApiKeyMatrix(mat51, graphs51).ok, true)
  assert.equal(apiKeyPayloadFromMatrix(mat51, graphs51).read_graph_ids.length, 50)

  const graphs52 = Array.from({ length: 52 }, (_, i) => ({ graph_id: `g_m_${i}`, name: `G${i}` }))
  const mat52 = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: Object.fromEntries(
      graphs52.map((g, idx) => [g.graph_id, { ...emptyCaps(), read: true, write: idx === 0, delete: idx === 0 }]),
    ),
    spaces: {},
  }
  assert.equal(validateApiKeyMatrix(mat52, graphs52).ok, false)
  assert.ok(apiKeyPayloadFromMatrix(mat52, graphs52).__invalid)

  const mat50ReadOnly = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: Object.fromEntries(
      graphs51.slice(0, 50).map((g) => [g.graph_id, { ...emptyCaps(), read: true }]),
    ),
    spaces: {},
  }
  assert.equal(validateApiKeyMatrix(mat50ReadOnly, graphs51).ok, true)
  assert.equal(apiKeyPayloadFromMatrix(mat50ReadOnly, graphs51).read_graph_ids.length, 50)

  const mat51ReadOnly = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: Object.fromEntries(
      graphs51.map((g) => [g.graph_id, { ...emptyCaps(), read: true }]),
    ),
    spaces: {},
  }
  assert.equal(validateApiKeyMatrix(mat51ReadOnly, graphs51).ok, false)
  assert.ok(apiKeyPayloadFromMatrix(mat51ReadOnly, graphs51).__invalid)

  // Round 18 P1-2 + Round 19 P1-2: validateConnectedAgentMatrix rejects literal `default`
  // selection both directly in `selected` mode AND when Space-scoped `mode: 'all'` would
  // materialize `default` without a `stable_id`.
  assert.equal(validateConnectedAgentMatrix({
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: { default: { ...emptyCaps(), read: true } },
    spaces: {},
  }).ok, false)
  assert.equal(validateConnectedAgentMatrix({
    mode: 'all',
    allCaps: { ...emptyCaps(), read: true },
    graphs: {},
    spaces: {},
  }, {
    includeSpaces: true,
    graphs: graphsWithLiteralDefault,
    spacesByGraph: {
      default: [{ scope_id: 'core', name: 'Core', preset: 'team_scoped' }],
      g_bbbbbbbbbbbbbbbb: [{ scope_id: 'core', name: 'Core', preset: 'team_scoped' }],
    },
  }).ok, false)
  assert.equal(validateConnectedAgentMatrix({
    mode: 'all',
    allCaps: { ...emptyCaps(), read: true },
    graphs: {},
    spaces: {},
  }, {
    includeSpaces: true,
    graphs: [
      { graph_id: 'default', stable_id: 'g_def_stable', name: 'Default', kind: 'default' },
      { graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom' },
    ],
    spacesByGraph: {
      g_def_stable: [{ scope_id: 'core', name: 'Core', preset: 'team_scoped' }],
      g_bbbbbbbbbbbbbbbb: [{ scope_id: 'core', name: 'Core', preset: 'team_scoped' }],
    },
  }).ok, true)
  assert.equal(validateConnectedAgentMatrix({
    mode: 'all',
    allCaps: { ...emptyCaps(), read: true },
    graphs: {},
    spaces: {},
  }).ok, true)

  // Round 20 P1-1 & P1-2:
  // (a) Preserving All graphs (`preserveAllMode: true`) keeps All graphs without materializing.
  assert.equal(validateConnectedAgentMatrix({
    mode: 'all',
    allCaps: { ...emptyCaps(), read: true },
    graphs: {},
    spaces: {},
  }, {
    includeSpaces: true,
    preserveAllMode: true,
    graphs: graphsWithLiteralDefault,
    spacesByGraph: {
      g_bbbbbbbbbbbbbbbb: [{ scope_id: 'core', name: 'Core', preset: 'team_scoped' }],
    },
  }).ok, true)

  // (b) Space-enforced selected-mode matrix MUST fail closed when a selected graph has zero
  // accessible Spaces instead of silently omitting `graph_scope.spaces`.
  assert.equal(validateConnectedAgentMatrix({
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: { g_bbbbbbbbbbbbbbbb: { ...emptyCaps(), read: true } },
    spaces: {},
  }, {
    includeSpaces: true,
    graphs: [{ graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom' }],
    spacesByGraph: {},
  }).ok, false)

  // (c) clampMatrixToCeiling respects per-Space ceiling (`userCeiling.spaces`), dropping
  // unauthorized catalog Spaces and clamping per-Space actions/raw access.
  const clampedSpaces = clampMatrixToCeiling({
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: { g_prod: { ...emptyCaps(), read: true, write: true } },
    spaces: {
      g_prod: {
        core: { ...emptyCaps(), read: true, write: true, allow_raw_sources: true },
        other: { ...emptyCaps(), read: true, write: true },
      },
    },
  }, {
    actions: ['read', 'write', 'delete', 'share_internal', 'share_external'],
    graphIds: ['g_prod'],
    spaces: {
      g_prod: {
        core: { name: 'Core', actions: ['read'], allow_raw_sources: false },
      },
    },
  }, GRAPHS, SPACES)
  assert.deepEqual(Object.keys(clampedSpaces.spaces.g_prod), ['core'])
  assert.equal(clampedSpaces.spaces.g_prod.core.read, true)
  assert.equal(clampedSpaces.spaces.g_prod.core.write, false)
  assert.equal(clampedSpaces.spaces.g_prod.core.allow_raw_sources, false)
  assert.equal(clampedSpaces.graphs.g_prod.write, false)
})

test('#17585 review P1/P2: clampMatrixToCeiling strips ceiling-exceeding caps, spaces serialize completely, and selected->all with empty graphs classifies as widening', () => {
  const capped = {
    mode: 'all',
    allCaps: { ...emptyCaps(), read: true, write: true, delete: true, share_external: true },
    graphs: {},
    spaces: {},
  }
  const clampedViewer = clampMatrixToCeiling(capped, userCeilingForRole('viewer'), GRAPHS)
  assert.deepEqual(agentPatchFromMatrix(clampedViewer), {
    capabilities: ['read'],
    graph_scope: { mode: 'all' },
  })

  const clampedMember = clampMatrixToCeiling(capped, userCeilingForRole('member'), GRAPHS)
  assert.equal(agentPatchFromMatrix(clampedMember).capabilities.includes('share_external'), false)

  // Spaces serialization populates every selected graph when includeSpaces is true
  const selectedWithSpaces = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: { g_eng: { ...emptyCaps(), read: true, write: true } },
    spaces: {},
  }
  const spacePatch = agentPatchFromMatrix(selectedWithSpaces, {
    includeSpaces: true,
    spacesByGraph: SPACES,
  })
  assert.deepEqual(spacePatch.graph_scope.spaces, {
    g_eng: {
      core: { actions: ['read', 'write'], allow_raw_sources: false },
      infra: { actions: ['read', 'write'], allow_raw_sources: false },
    },
  })

  // selected -> all with empty graphs array MUST classify as 'widening', never 'narrowing'
  const sel = { mode: 'selected', allCaps: emptyCaps(), graphs: { g_eng: { ...emptyCaps(), read: true } }, spaces: {} }
  const allWide = { mode: 'all', allCaps: { ...emptyCaps(), read: true, write: true }, graphs: {}, spaces: {} }
  assert.equal(classifyScopeDelta(sel, allWide, []).kind, 'widening')

  // Round 13 P1-2: selected -> all on a secondary org (where only the agent's existing graph is known)
  // MUST classify as 'widening' both when dropping write AND when retaining read unchanged!
  const secondaryGraph = [{ graph_id: 'g_sec', name: 'g_sec' }]
  const secBeforeRW = { mode: 'selected', allCaps: emptyCaps(), graphs: { g_sec: { ...emptyCaps(), read: true, write: true } }, spaces: {} }
  const secAfterAllRead = { mode: 'all', allCaps: { ...emptyCaps(), read: true }, graphs: {}, spaces: {} }
  assert.equal(classifyScopeDelta(secBeforeRW, secAfterAllRead, secondaryGraph).kind, 'widening')
  const secBeforeR = { mode: 'selected', allCaps: emptyCaps(), graphs: { g_sec: { ...emptyCaps(), read: true } }, spaces: {} }
  assert.equal(classifyScopeDelta(secBeforeR, secAfterAllRead, secondaryGraph).kind, 'widening')
  // Narrowing all -> selected on a single known graph is 'narrowing', never silently 'unchanged'
  assert.equal(classifyScopeDelta(secAfterAllRead, secBeforeR, secondaryGraph).kind, 'narrowing')

  // Round 10 P1-2: removing the final Space on a Space-enforced org MUST emit
  // explicit `spaces: {}` alongside `graphs: {}` so PATCH /v1/me/agents accepts it.
  const emptySpacesMatrix = { mode: 'selected', allCaps: emptyCaps(), graphs: {}, spaces: {} }
  assert.deepEqual(
    agentPatchFromMatrix(emptySpacesMatrix, { includeSpaces: true, spacesByGraph: SPACES }),
    {
      capabilities: [],
      graph_scope: { mode: 'selected', graphs: {}, spaces: {} },
    },
  )

  // Round 16 P1-2: hydrating and clamping an asymmetric per-graph agent MUST preserve
  // explicit write+delete without synthesizing `read` onto an untouched graph.
  const asymmetric = matrixFromConnectedAgent({
    capabilities: ['read', 'write', 'delete'],
    graph_scope: {
      mode: 'selected',
      graphs: {
        g_prod: ['read', 'write', 'delete'],
        g_eng: ['write', 'delete'],
      },
    },
  }, GRAPHS)
  assert.equal(asymmetric.graphs.g_eng.read, false)
  assert.equal(asymmetric.graphs.g_eng.write, true)
  assert.equal(asymmetric.graphs.g_eng.delete, true)
  const editedProd = toggleGraphCell(asymmetric, 'g_prod', 'delete', false, { graphs: GRAPHS })
  const clampedAsym = clampMatrixToCeiling(editedProd, userCeilingForRole('owner'), GRAPHS)
  assert.deepEqual(agentPatchFromMatrix(clampedAsym), {
    capabilities: ['read', 'write', 'delete'],
    graph_scope: {
      mode: 'selected',
      graphs: {
        g_prod: ['read', 'write'],
        g_eng: ['write', 'delete'],
      },
    },
  })
})

test('#17585 Round 22 P1 & P2: normalizeServerEquivalentAllMode predicts mode=all collapse and graphColumnState/shareTriState honor ceilings', () => {
  const twoGraphs = [
    { graph_id: 'g_default', name: 'Default', status: 'active' },
    { graph_id: 'g_work', name: 'Work', status: 'active' },
  ]
  const before = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: {
      g_default: { ...emptyCaps(), read: true },
      g_work: { ...emptyCaps(), read: true, write: true },
    },
    spaces: {},
  }
  const afterUniform = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: {
      g_default: { ...emptyCaps(), read: true },
      g_work: { ...emptyCaps(), read: true },
    },
    spaces: {},
  }

  // Uniform full-org selected matrix collapses to mode='all' -> widening from selected!
  const collapsed = normalizeServerEquivalentAllMode(afterUniform, {
    graphs: twoGraphs,
    includeSpaces: false,
    hasFullGraphCatalog: true,
  })
  assert.equal(collapsed.mode, 'all')
  assert.equal(collapsed.allCaps.read, true)
  assert.equal(classifyScopeDelta(before, collapsed, twoGraphs).kind, 'widening')

  // Secondary org using server-reported `all_graphs_equivalent_ids` collapses even
  // without a local graph catalog.
  const collapsedSecondary = normalizeServerEquivalentAllMode(afterUniform, {
    graphs: [],
    includeSpaces: false,
    hasFullGraphCatalog: false,
    serverCollapseGraphIds: ['g_default', 'g_work'],
  })
  assert.equal(collapsedSecondary.mode, 'all')

  // Does NOT collapse when Space enforcement is on, a restricted graph exists,
  // `serverCollapseGraphIds` is null, or a graph-bound API key forbids All graphs.
  assert.equal(
    normalizeServerEquivalentAllMode(afterUniform, {
      graphs: twoGraphs,
      includeSpaces: true,
      hasFullGraphCatalog: true,
    }).mode,
    'selected',
  )
  assert.equal(
    normalizeServerEquivalentAllMode(afterUniform, {
      graphs: [...twoGraphs, { graph_id: 'g_secret', name: 'Secret', restricted: true }],
      includeSpaces: false,
      hasFullGraphCatalog: true,
    }).mode,
    'selected',
  )
  assert.equal(
    normalizeServerEquivalentAllMode(afterUniform, {
      graphs: twoGraphs,
      includeSpaces: false,
      hasFullGraphCatalog: true,
      serverCollapseGraphIds: null,
    }).mode,
    'selected',
  )
  assert.equal(
    normalizeServerEquivalentAllMode(afterUniform, {
      graphs: twoGraphs,
      includeSpaces: false,
      hasFullGraphCatalog: true,
      ceiling: { actions: ['read'], allowAllGraphs: false },
    }).mode,
    'selected',
  )

  // Round 22 P2: graphColumnState & shareTriState roll up only editable Spaces/Share actions
  const mixedSpaces = [
    { scope_id: 'alpha', name: 'Alpha' },
    { scope_id: 'beta', name: 'Beta' },
  ]
  const mixedCeiling = {
    actions: ['read', 'write'],
    graphIds: ['g_work'],
    spaces: {
      g_work: {
        alpha: { name: 'Alpha', actions: ['read', 'write'], allow_raw_sources: false },
        beta: { name: 'Beta', actions: ['read'], allow_raw_sources: false },
      },
    },
  }
  const mixedMatrix = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: { g_work: { ...emptyCaps(), read: true, write: true } },
    spaces: {
      g_work: {
        alpha: { ...emptyCaps(), read: true, write: true },
        beta: { ...emptyCaps(), read: true, write: false },
      },
    },
  }
  assert.equal(graphColumnState(mixedMatrix, 'g_work', 'write', mixedSpaces, mixedCeiling), 'checked')
  assert.equal(shareTriState({ ...emptyCaps(), share_internal: true }, ['read', 'share_internal']), 'checked')
  assert.equal(shareTriState({ ...emptyCaps(), share_internal: true }, ['read', 'share_internal', 'share_external']), 'mixed')
})

test('#17585 Round 23 P1-2, P2-1, P2-2: disabled Space enforcement strips stale spaces, incomplete catalog refuses destructive All->Selected, and inactive graphs reconcile out', () => {
  // P1-2: Historical graph_scope.spaces with includeSpaces=false must NOT resurrect Write
  const historicalAgent = {
    capabilities: ['read', 'write'],
    graph_scope: {
      mode: 'selected',
      graphs: { g_work: ['read', 'write'] },
      spaces: { g_work: { alpha: { actions: ['read', 'write'], allow_raw_sources: false } } },
    },
  }
  const hydrated = matrixFromConnectedAgent(historicalAgent, [{ graph_id: 'g_work', name: 'Work' }], {}, { includeSpaces: false })
  assert.deepEqual(hydrated.spaces, {})
  const narrowed = toggleGraphCell(hydrated, 'g_work', 'write', false, { graphs: [{ graph_id: 'g_work', name: 'Work' }] })
  const prepared = prepareConnectedAgentMatrix(narrowed, {
    ceiling: userCeilingForRole('owner'),
    graphs: [{ graph_id: 'g_work', name: 'Work' }],
    includeSpaces: false,
  })
  assert.equal(prepared.graphs.g_work.write, false)
  assert.equal(prepared.graphs.g_work.read, true)
  // Even if stale spaces lingered on an un-rehydrated matrix, prepareConnectedAgentMatrix strips them
  const dirtyPrepared = prepareConnectedAgentMatrix(
    {
      mode: 'selected',
      allCaps: emptyCaps(),
      graphs: { g_work: { ...emptyCaps(), read: true, write: false } },
      spaces: { g_work: { alpha: { ...emptyCaps(), read: true, write: true } } },
    },
    { ceiling: userCeilingForRole('owner'), graphs: [{ graph_id: 'g_work', name: 'Work' }], includeSpaces: false },
  )
  assert.equal(dirtyPrepared.graphs.g_work.write, false)
  assert.deepEqual(dirtyPrepared.spaces, {})

  // P2-1 & Round 24 P1-1: setMatrixAllGraphsMode refuses to wipe mode='all' when no eligible graphs exist
  const allRead = { mode: 'all', allCaps: { ...emptyCaps(), read: true }, graphs: {}, spaces: {} }
  assert.equal(setMatrixAllGraphsMode(allRead, false, []).mode, 'all')
  assert.equal(setMatrixAllGraphsMode(allRead, false, [{ graph_id: 'g_arch', status: 'archived' }]).mode, 'all')
  assert.equal(
    setMatrixAllGraphsMode(
      allRead,
      false,
      [{ graph_id: 'g_work', name: 'Work', status: 'active' }],
      {},
      { actions: ['read', 'write'], graphIds: [], spaces: {} },
    ).mode,
    'all',
  )
  assert.equal(
    setMatrixAllGraphsMode(
      allRead,
      false,
      [{ graph_id: 'g_secret', name: 'Secret', restricted: true, status: 'active' }],
      {},
      userCeilingForRole('owner'),
    ).mode,
    'all',
  )

  // P2-2: activeGraphIds reconciles archived/deleted graphs out of matrixFromConnectedAgent & prepareConnectedAgentMatrix
  const staleAgent = {
    capabilities: ['read', 'write'],
    graph_scope: {
      mode: 'selected',
      graphs: { g_default: ['read'], g_work: ['read', 'write'], g_third: ['read'] },
    },
  }
  const reconciled = matrixFromConnectedAgent(
    staleAgent,
    [{ graph_id: 'g_default', name: 'Default' }, { graph_id: 'g_work', name: 'Work' }],
    {},
    { includeSpaces: false, activeGraphIds: ['g_default', 'g_work'] },
  )
  assert.deepEqual(Object.keys(reconciled.graphs).sort(), ['g_default', 'g_work'])
  const prunedDraft = prepareConnectedAgentMatrix(
    {
      mode: 'selected',
      allCaps: emptyCaps(),
      graphs: {
        g_default: { ...emptyCaps(), read: true },
        g_work: { ...emptyCaps(), read: true },
        g_third: { ...emptyCaps(), read: true },
      },
      spaces: {},
    },
    {
      ceiling: userCeilingForRole('owner'),
      graphs: [{ graph_id: 'g_default', name: 'Default' }, { graph_id: 'g_work', name: 'Work' }],
      includeSpaces: false,
      activeGraphIds: ['g_default', 'g_work'],
    },
  )
  assert.deepEqual(Object.keys(prunedDraft.graphs).sort(), ['g_default', 'g_work'])
})

test('#17585 Round 25 P1-1 & P2-2: disjoint Space ceiling blocks All->Selected wipe and flags All-graphs summary as capped', () => {
  const workGraphs = [{ graph_id: 'g_work', name: 'Work', status: 'active' }]
  const workSpaces = { g_work: [{ scope_id: 'alpha', name: 'Alpha' }] }
  const readOnlySpaceCeiling = {
    actions: ['read', 'write', 'delete', 'share_internal', 'share_external'],
    graphIds: ['g_work'],
    spaces: {
      g_work: { alpha: { name: 'Alpha', actions: ['read'], allow_raw_sources: false } },
    },
  }

  // P1-1: Delete-only All-graphs grant has zero surviving actions under Read-only Space ceiling
  const deleteAll = { mode: 'all', allCaps: { ...emptyCaps(), delete: true }, graphs: {}, spaces: {} }
  assert.equal(
    setMatrixAllGraphsMode(deleteAll, false, workGraphs, workSpaces, readOnlySpaceCeiling).mode,
    'all',
  )
  // Round 26 P1-1: validateConnectedAgentMatrix rejects nonempty All-graphs draft when
  // Space materialization yields zero surviving capabilities (preserveAllMode=false),
  // while permitting capability-only preserveAllMode=true edits.
  assert.equal(
    validateConnectedAgentMatrix(deleteAll, {
      ceiling: readOnlySpaceCeiling,
      graphs: workGraphs,
      spacesByGraph: workSpaces,
      includeSpaces: true,
      preserveAllMode: false,
    }).ok,
    false,
  )
  assert.equal(
    validateConnectedAgentMatrix(deleteAll, {
      ceiling: readOnlySpaceCeiling,
      graphs: workGraphs,
      spacesByGraph: workSpaces,
      includeSpaces: true,
      preserveAllMode: true,
    }).ok,
    true,
  )
  // Round 27 P2-2: Space-enforced non-preserved All-graphs draft with an empty accessible
  // graph catalog (`graphs: []`) MUST fail validation instead of submitting unmaterialized mode='all'.
  const readAll = { mode: 'all', allCaps: { ...emptyCaps(), read: true }, graphs: {}, spaces: {} }
  assert.equal(
    validateConnectedAgentMatrix(readAll, {
      ceiling: { actions: ['read'], graphIds: [], spaces: {} },
      graphs: [],
      spacesByGraph: {},
      includeSpaces: true,
      preserveAllMode: false,
    }).ok,
    false,
  )

  // P2-2: All-graphs Read+Write grant under Read-only Space ceiling reports capped=true and summary suffix
  const rwAll = { mode: 'all', allCaps: { ...emptyCaps(), read: true, write: true }, graphs: {}, spaces: {} }
  const constraints = computeCeilingConstraints(rwAll, readOnlySpaceCeiling, ['read', 'write'], workGraphs, workSpaces)
  assert.equal(constraints.capped, true)
  const summary = summarizeMatrix(rwAll, workGraphs, {
    advanced: true,
    spacesByGraph: workSpaces,
    userCeiling: readOnlySpaceCeiling,
  })
  assert.match(summary, /\(capped by your access\)/)

  // Full Space ceiling permitting Read+Write is NOT falsely flagged as capped
  const rwSpaceCeiling = {
    ...readOnlySpaceCeiling,
    spaces: {
      g_work: { alpha: { name: 'Alpha', actions: ['read', 'write'], allow_raw_sources: false } },
    },
  }
  assert.equal(
    computeCeilingConstraints(rwAll, rwSpaceCeiling, ['read', 'write'], workGraphs, workSpaces).capped,
    false,
  )
})

test('Round 57 P2: summarizeMatrix retains read-only Spaces alongside elevated Spaces and summarizeScopeDeltaAdded formats newly granted Spaces explicitly', () => {
  const graphs = [{ graph_id: 'g_research', name: 'Research' }]
  const spaces = {
    g_research: [
      { scope_id: 's_alpha', name: 'Alpha' },
      { scope_id: 's_beta', name: 'Beta' },
    ],
  }
  const before = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: { g_research: { ...emptyCaps(), read: true, write: true } },
    spaces: {
      g_research: {
        s_alpha: { ...emptyCaps(), read: true, write: true },
        s_beta: emptyCaps(),
      },
    },
  }
  const after = toggleSpaceCell(before, 'g_research', 's_beta', 'read', true, {
    graphs,
    spacesByGraph: spaces,
  })
  const beforeSummary = summarizeMatrix(before, graphs, { advanced: true, spacesByGraph: spaces })
  const afterSummary = summarizeMatrix(after, graphs, { advanced: true, spacesByGraph: spaces })
  assert.match(beforeSummary, /Research \/ Alpha \(Read, Write\)/)
  assert.doesNotMatch(beforeSummary, /Beta/)
  assert.match(afterSummary, /Read on Research \/ Beta/)
  assert.match(afterSummary, /Research \/ Alpha \(Read, Write\)/)

  const delta = classifyScopeDelta(before, after, graphs, spaces)
  assert.equal(delta.kind, 'widening')
  assert.equal(summarizeScopeDeltaAdded(delta.added, graphs, spaces), 'Research / Beta (Read)')
})

test('Round 58 P2-2: classifyScopeDelta honors per-Space userCeiling when materializing All graphs', () => {
  const graphs = [{ graph_id: 'g_research', name: 'Research' }]
  const spaces = {
    g_research: [
      { scope_id: 's_alpha', name: 'Alpha' },
      { scope_id: 's_beta', name: 'Beta' },
    ],
  }
  const ceiling = {
    actions: ['read', 'write'],
    graphIds: null,
    spaces: {
      g_research: {
        s_alpha: { name: 'Alpha', actions: ['read', 'write'], allow_raw_sources: false },
        s_beta: { name: 'Beta', actions: ['read'], allow_raw_sources: false },
      },
    },
  }
  const before = { mode: 'all', allCaps: { ...emptyCaps(), read: true }, graphs: {}, spaces: {} }
  const after = { mode: 'all', allCaps: { ...emptyCaps(), read: true, write: true }, graphs: {}, spaces: {} }
  const delta = classifyScopeDelta(before, after, graphs, spaces, { userCeiling: ceiling })
  assert.equal(delta.kind, 'widening')
  assert.deepEqual(delta.added, ['g_research/s_alpha:write'])
  assert.equal(summarizeScopeDeltaAdded(delta.added, graphs, spaces), 'Research / Alpha (Write)')

  // If every listed Space is read-only, All-graphs Write still classifies as widening (future Spaces/graphs)
  const allReadOnlyCeiling = {
    actions: ['read', 'write'],
    graphIds: null,
    spaces: {
      g_research: {
        s_alpha: { name: 'Alpha', actions: ['read'], allow_raw_sources: false },
        s_beta: { name: 'Beta', actions: ['read'], allow_raw_sources: false },
      },
    },
  }
  const allCappedDelta = classifyScopeDelta(before, after, graphs, spaces, { userCeiling: allReadOnlyCeiling })
  assert.equal(allCappedDelta.kind, 'widening')
  assert.deepEqual(allCappedDelta.added, ['all:write'])
  assert.equal(summarizeScopeDeltaAdded(allCappedDelta.added, graphs, spaces), 'All graphs (Write)')
})

test('Round 59 P2: All-graphs mode strips unpersistable allow_raw_sources in setMatrixAllGraphsMode and prepareConnectedAgentMatrix', () => {
  const graphs = [{ graph_id: 'g_research', name: 'Research' }]
  const spaces = {
    g_research: [{ scope_id: 's_alpha', name: 'Alpha' }],
  }
  const ceiling = {
    actions: ['read'],
    graphIds: null,
    spaces: {
      g_research: {
        s_alpha: { name: 'Alpha', actions: ['read'], allow_raw_sources: true },
      },
    },
  }
  const selectedWithRaw = {
    mode: 'selected',
    allCaps: emptyCaps(),
    graphs: { g_research: { ...emptyCaps(), read: true, allow_raw_sources: true } },
    spaces: {
      g_research: {
        s_alpha: { ...emptyCaps(), read: true, allow_raw_sources: true },
      },
    },
  }
  const switchedToAll = setMatrixAllGraphsMode(selectedWithRaw, true, graphs, spaces, ceiling)
  assert.equal(switchedToAll.mode, 'all')
  assert.equal(switchedToAll.allCaps.read, true)
  assert.equal(switchedToAll.allCaps.allow_raw_sources, false)

  // Defense-in-depth: even if a mode='all' matrix carries allow_raw_sources=true,
  // prepareConnectedAgentMatrix normalizes it off when remaining in mode='all'.
  const directAllRaw = {
    mode: 'all',
    allCaps: { ...emptyCaps(), read: true, allow_raw_sources: true },
    graphs: {},
    spaces: {},
  }
  const prepared = prepareConnectedAgentMatrix(directAllRaw, {
    ceiling,
    graphs,
    spacesByGraph: spaces,
    includeSpaces: true,
    preserveAllMode: true,
  })
  assert.equal(prepared.mode, 'all')
  assert.equal(prepared.allCaps.allow_raw_sources, false)
})
