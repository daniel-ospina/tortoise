// wizardResume.test.js — run with node --test (Node 20+, zero deps: the
// derivation is pure, no jsdom/React needed) (#2005 W9).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  resumeStep,
  RESUME_STEP_ORG_CREATE, RESUME_STEP_FORK,
  RESUME_STEP_CONNECT, RESUME_STEP_DATA_SOURCES, RESUME_STEP_DONE,
} from './wizardResume.js'
import { setupGuide } from './setupGuide.js'
import { WIZARD_STEPS, attributionEligible, attributionAwaitingStatus } from './wizardFlow.js'

// A FLOW projection as GET /v1/onboarding/state serves it (jsonb operational
// keys omitted where they are irrelevant to the FLOW derivation).
const active = (over = {}) => ({
  status: 'active', version: 1, compact: false, fork: null,
  completed_steps: ['team-named'], ...over,
})

test('#2005/#3513: the derivation only ever returns a real wizard step', () => {
  assert.equal(WIZARD_STEPS.length, 5, 'the wizard is 5 human steps since #3513')
  // #3513: done moved to index 4 — the derivation's done constant must match
  // the live step list, or a resume door would open the wrong screen.
  assert.equal(RESUME_STEP_DONE, WIZARD_STEPS.length - 1)
  assert.equal(WIZARD_STEPS[RESUME_STEP_DONE].id, 'done')
  const states = [
    null, undefined, {}, active(),
    active({ fork: 'self' }), active({ fork: 'build' }),
    active({ compact: true }), active({ fork_unsure_at: '2026-09-01T00:00:00Z' }),
    active({ status: 'complete' }), active({ onboarding_complete: true }),
    active({ status: 'unavailable', fork: 'unavailable', version: 'unavailable', compact: 'unavailable' }),
    active({ completed_steps: [] }),
    active({ completed_steps: ['team-named', 'harness-connected'] }),
    active({ completed_steps: ['team-named', 'harness-connected', 'first-points-filed'] }),
  ]
  for (const s of states) {
    for (const hasOrg of [true, false]) {
      const step = resumeStep(s, { hasOrg })
      assert.ok(Number.isInteger(step), `integer step for ${JSON.stringify(s)}`)
      assert.ok(step >= 0 && step < WIZARD_STEPS.length,
        `step ${step} is a real wizard step for ${JSON.stringify(s)} hasOrg=${hasOrg}`)
    }
  }
})

test('#2005 door 1: an account with no Organization resumes at org-create', () => {
  assert.equal(resumeStep(null, { hasOrg: false }), RESUME_STEP_ORG_CREATE)
  // a stale org-less projection must not push a first-timer past the door
  assert.equal(resumeStep(active({ fork: 'self' }), { hasOrg: false }), RESUME_STEP_ORG_CREATE)
  // default opts: hasOrg is absent → the safe arm
  assert.equal(resumeStep(active({ fork: 'self' })), RESUME_STEP_ORG_CREATE)
})

test('#2327/#2005 ind.3: a fresh Organization resumes at the FORK card, not org-create', () => {
  // org created (team-named auto-satisfied by the eager init), fork unanswered
  assert.equal(resumeStep(active(), { hasOrg: true }), RESUME_STEP_FORK)
})

test('#2407: the "not sure yet" deferral keeps the fork card open on resume', () => {
  // fork_unsure_at is stamped but fork deliberately stays null, so the card
  // keeps asking — the resume door must land on it.
  const s = active({ fork_unsure_at: '2026-09-01T00:00:00Z' })
  assert.equal(resumeStep(s, { hasOrg: true }), RESUME_STEP_FORK)
  // ...and the Setup-guide card carries the same question as an OPEN, COUNTED
  // row (one state, two registers — the card orders it after connect/seed, the
  // wizard has no later fork step, so the door lands on step 1).
  const forkRow = setupGuide(s).rows.find((r) => r.id === 'fork')
  assert.ok(forkRow, 'the deferred fork question is an open card row')
  assert.equal(forkRow.done, false)
  assert.equal(forkRow.counted, true)
})

test('#2005/#1998: the fork question is CLOSED once a fork VALUE is set (never re-asked)', () => {
  for (const fork of ['self', 'build']) {
    const s = active({ fork, completed_steps: ['team-named'] })
    assert.ok(!setupGuide(s).rows.some((r) => r.id === 'fork'),
      `${fork}: the card renders no fork row at all`)
    assert.notEqual(resumeStep(s, { hasOrg: true }), RESUME_STEP_FORK,
      `${fork}: the door must not re-ask`)
  }
})

test('#2005 ind.2 (door 4): fork answered, not connected → the connect step', () => {
  for (const fork of ['self', 'build']) {
    const s = active({ fork, completed_steps: ['team-named'] })
    assert.equal(resumeStep(s, { hasOrg: true }), RESUME_STEP_CONNECT, fork)
  }
})

test('#16013 (Option 2): an active connected Organization resumes at DATA_SOURCES until reviewed or a source is configured', () => {
  // #16013 overrides #3513: a freshly connected org with no data source
  // configured and no explicit Continue past Step 4 lands on DATA_SOURCES,
  // never skipping Step 4 straight to DONE and never walking back to CONNECT.
  const freshConnected = active({
    fork: 'self',
    completed_steps: ['team-named', 'harness-connected'],
  })
  assert.equal(resumeStep(freshConnected, { hasOrg: true }), RESUME_STEP_DATA_SOURCES)

  // Once the user clicks Continue on Step 4 (data_sources_reviewed: true) OR
  // configures any data source, resume advances to DONE.
  assert.equal(
    resumeStep(active({
      fork: 'self',
      completed_steps: ['team-named', 'harness-connected'],
      data_sources_reviewed: true,
    }), { hasOrg: true }),
    RESUME_STEP_DONE,
  )
  for (const flag of ['github_connected', 'github_indexed', 'github_docs_indexed']) {
    assert.equal(
      resumeStep(active({
        fork: 'self',
        completed_steps: ['team-named', 'harness-connected'],
        [flag]: true,
      }), { hasOrg: true }),
      RESUME_STEP_DONE,
      `${flag}=true advances resume past DATA_SOURCES to DONE`,
    )
  }
})

test('a pending agent-side step must NOT walk the user back to connect', () => {
  // connected + first memory filed + decide still open → never back to connect;
  // lands on DATA_SOURCES until reviewed/configured, then DONE.
  const unreviewed = active({
    fork: 'self',
    completed_steps: ['team-named', 'harness-connected', 'first-points-filed'],
  })
  assert.equal(setupGuide(unreviewed).currentStep, 'decide-completed')
  assert.equal(resumeStep(unreviewed, { hasOrg: true }), RESUME_STEP_DATA_SOURCES)

  const reviewed = active({
    fork: 'self',
    completed_steps: ['team-named', 'harness-connected', 'first-points-filed'],
    data_sources_reviewed: true,
  })
  assert.equal(resumeStep(reviewed, { hasOrg: true }), RESUME_STEP_DONE)
})

test('#2005 ind.4: a COMPACT org-B never resumes at the fork card (fork inherited)', () => {
  // state.py resolve_init_fork_compact: compact = creator had prior orgs, and
  // the fork is inherited from the earliest prior org — asked once, in org A.
  const s = active({ compact: true, fork: 'self', completed_steps: ['team-named'] })
  assert.equal(resumeStep(s, { hasOrg: true }), RESUME_STEP_CONNECT)
  // even with the fork value missing, `compact` wins — a compact org is never
  // asked (the card renders no fork row either).
  const noFork = active({ compact: true, fork: null, completed_steps: ['team-named'] })
  assert.equal(resumeStep(noFork, { hasOrg: true }), RESUME_STEP_CONNECT)
  assert.ok(!setupGuide(noFork).rows.some((r) => r.id === 'fork'),
    'the compact card renders no fork row — the door must not invent one')
})

test('#2005 ind.4 / #16013: a compact org-B that is connected resumes at DATA_SOURCES until reviewed, then DONE', () => {
  const unreviewed = active({
    compact: true, fork: 'self',
    completed_steps: ['team-named', 'harness-connected', 'first-points-filed'],
  })
  assert.equal(resumeStep(unreviewed, { hasOrg: true }), RESUME_STEP_DATA_SOURCES)
  const reviewed = active({
    compact: true, fork: 'self',
    completed_steps: ['team-named', 'harness-connected', 'first-points-filed'],
    data_sources_reviewed: true,
  })
  assert.equal(resumeStep(reviewed, { hasOrg: true }), RESUME_STEP_DONE)
})

test('#2005: a completed Organization collapses to the done step', () => {
  // server-owned node status
  assert.equal(resumeStep(
    active({ status: 'complete', fork: 'self' }), { hasOrg: true }),
  RESUME_STEP_DONE)
  // grandfathered: jsonb onboarding_complete=true closes the wire while the
  // node carries no agent step (resolve_wire_completion rule 2)
  assert.equal(resumeStep(
    active({ fork: 'self', onboarding_complete: true }), { hasOrg: true }),
  RESUME_STEP_DONE)
  // compact + complete
  assert.equal(resumeStep(
    active({ compact: true, status: 'complete' }), { hasOrg: true }),
  RESUME_STEP_DONE)
})

test('#2005/#2327: a graph-down read is fail-honest — it never claims progress', () => {
  // flow_unavailable() serves the literal 'unavailable' for EVERY FLOW key
  const unavailable = {
    status: 'unavailable', version: 'unavailable', compact: 'unavailable',
    fork: 'unavailable', completed_steps: 'unavailable',
    member_progress: 'unavailable', last_decide_attempt: 'unavailable',
    fork_unsure_at: 'unavailable',
  }
  assert.equal(setupGuide(unavailable).degraded, true)
  assert.equal(resumeStep(unavailable, { hasOrg: true }), RESUME_STEP_ORG_CREATE)
  // a failed fetch (state never landed) is the same arm
  assert.equal(resumeStep(null, { hasOrg: true }), RESUME_STEP_ORG_CREATE)
  assert.equal(resumeStep(undefined, { hasOrg: true }), RESUME_STEP_ORG_CREATE)
})

test('#2005: the door and the Setup-guide card read ONE state (axis agreement)', () => {
  // For every projection, wherever the card has moved PAST the connect row the
  // door must too — the equality that makes "5 doors, 1 state machine" true.
  const projections = [
    active(),
    active({ fork: 'self' }),
    active({ fork: 'build' }),
    active({ compact: true, fork: 'self' }),
    active({ fork: 'self', completed_steps: ['team-named', 'harness-connected'] }),
    active({ fork: 'self', completed_steps: ['team-named', 'harness-connected', 'first-points-filed'] }),
    active({ compact: true, completed_steps: ['team-named', 'harness-connected'] }),
    active({ status: 'complete', fork: 'self' }),
  ]
  for (const s of projections) {
    const g = setupGuide(s)
    const row = g.rows.find((r) => r.id === 'harness-connected')
    const connected = !!(row && row.done)
    const step = resumeStep(s, { hasOrg: true })
    if (g.collapsed) {
      assert.equal(step, RESUME_STEP_DONE,
        `complete/collapsed must resume at done: ${JSON.stringify(s)}`)
    } else if (connected) {
      assert.ok(step === RESUME_STEP_DATA_SOURCES || step === RESUME_STEP_DONE,
        `connected active org must move past connect (data-sources or done): ${JSON.stringify(s)}`)
    } else if (g.status === 'active') {
      assert.notEqual(step, RESUME_STEP_DONE,
        `not connected and not complete must NOT resume at done: ${JSON.stringify(s)}`)
    }
  }
})

// ── door wiring tripwire (#2005 W9) ────────────────────────────────────────
//
// The derivation above is only half the fix: the defect WAS three hardcoded
// `setWizardStep(0)` door handlers. This pins the wiring so a future door
// cannot silently re-introduce the restart — the same source-scan pattern the
// sibling wizard tripwires use (wizardArchived/wizardConnectTripwire).
test('#2005: NO door hardcodes the entry step — every door opens via openResumeWizard', async () => {
  const { readFileSync } = await import('node:fs')
  const { fileURLToPath } = await import('node:url')
  const { dirname, join } = await import('node:path')
  const here = dirname(fileURLToPath(import.meta.url))
  const src = readFileSync(join(here, 'main.jsx'), 'utf8')

  // 1. The restart signature: a door that flips welcome mode on AND has already
  //    forced the step. No such site may exist (the wizard's own Back button
  //    sets step 0 but never flips welcome mode, so it is not a door).
  const doorSites = [...src.matchAll(/setWelcomeMode\(true\)/g)]
  assert.ok(doorSites.length >= 2, 'the mount + resume entry sites must exist')
  for (const m of doorSites) {
    const before = src.slice(Math.max(0, m.index - 400), m.index)
    assert.ok(!/setWizardStep\(0\)/.test(before),
      `a welcome-mode entry still hardcodes step 0 (the #2327 restart): ${before.slice(-120)}`)
  }

  // 2. The three re-entry affordances open through the ONE shared handler.
  assert.equal((src.match(/function openResumeWizard\(\)/g) || []).length, 1,
    'exactly one resume door definition')
  assert.equal((src.match(/onClick={openResumeWizard}/g) || []).length, 2,
    'the Setup pill + the empty-state CTA both open via openResumeWizard')
  assert.equal((src.match(/onResumeSetup={openResumeWizard}/g) || []).length, 1,
    'the Settings Setup guide opens via openResumeWizard')

  // 3. The handler must DERIVE the step (never hardcode one) and read the state
  //    the Setup-guide card renders.
  const body = src.slice(src.indexOf('function openResumeWizard()'))
    .slice(0, 400)
  assert.match(body, /setWizardStep\(resumeStep\(onboarding, \{ hasOrg: welcomeHasOrg, graphMissing: overviewGraphMissing \}\)\)/,
    'the resume door derives its step from the per-org projection + the graph fact')
})

// ── #4628: the GRAPH fact outranks the FLOW verdict ─────────────────────────
//
// A collapsed/complete projection is a verdict about the FLOW, and it is
// satisfied by an Organization whose graph does not exist (a deleted graph, or a
// flag set without one ever being created). Landing such a user on DONE names no
// working next step — the done screen's Back control reaches data-sources, never
// connect. With `graphMissing` the door lands on the CONNECT step instead: the
// step whose write creates the graph, whose key gate offers paste and the key-less
// connectors, and which the API Keys tab's own copy names as "the setup step".
test('#4628: a graph-missing Organization never resumes at DONE or DATA_SOURCES', () => {
  // every route past CONNECT in the projection axis: server 'complete', the
  // grandfathered jsonb flag, and a server-observed connection (both unreviewed
  // → DATA_SOURCES and reviewed → DONE)
  const postConnectStates = [
    [active({ status: 'complete', fork: 'self' }), RESUME_STEP_DONE],
    [active({ fork: 'self', onboarding_complete: true }), RESUME_STEP_DONE],
    [active({ compact: true, status: 'complete', fork: 'self' }), RESUME_STEP_DONE],
    [active({ fork: 'self', completed_steps: ['team-named', 'harness-connected'] }), RESUME_STEP_DATA_SOURCES],
    [active({ fork: 'self', completed_steps: ['team-named', 'harness-connected'], data_sources_reviewed: true }), RESUME_STEP_DONE],
    [active({ fork: 'self', completed_steps: ['team-named', 'harness-connected', 'first-points-filed'], github_connected: true }), RESUME_STEP_DONE],
  ]
  for (const [s, expectedWithoutMissing] of postConnectStates) {
    // the axis is real: without the graph fact these land past CONNECT
    assert.equal(resumeStep(s, { hasOrg: true }), expectedWithoutMissing, JSON.stringify(s))
    // …and with it, they resume at the step that creates the graph
    assert.equal(resumeStep(s, { hasOrg: true, graphMissing: true }), RESUME_STEP_CONNECT,
      `a graph-missing Organization must resume at connect: ${JSON.stringify(s)}`)
  }
})

test('#4628: the graph fact does not outrank the facts it cannot replace', () => {
  // (1) no Organization — nothing to resume, whatever the graph says
  assert.equal(resumeStep(null, { hasOrg: false, graphMissing: true }), RESUME_STEP_ORG_CREATE)
  assert.equal(resumeStep(active({ fork: 'self' }), { hasOrg: false, graphMissing: true }), RESUME_STEP_ORG_CREATE)
  // (2) the once-per-org fork question — it decides what connect OFFERS, and
  // skipping it would leave `wizardFork` on its untouched default
  assert.equal(resumeStep(active(), { hasOrg: true, graphMissing: true }), RESUME_STEP_FORK)
  assert.equal(resumeStep(active({ fork_unsure_at: '2026-09-01T00:00:00Z' }),
    { hasOrg: true, graphMissing: true }), RESUME_STEP_FORK)
  // (3) a fork already chosen is not re-asked even though the graph is missing
  assert.equal(resumeStep(active({ fork: 'build' }), { hasOrg: true, graphMissing: true }), RESUME_STEP_CONNECT)
  // (4) a degraded projection: `graph_ready` IS a measurement of the thing the
  // step is about, so this lands on connect rather than the fail-honest
  // org-create step (which is right when the graph fact is unknown)
  const unavailable = {
    status: 'unavailable', version: 'unavailable', compact: 'unavailable',
    fork: 'unavailable', completed_steps: 'unavailable',
    member_progress: 'unavailable', last_decide_attempt: 'unavailable',
    fork_unsure_at: 'unavailable',
  }
  assert.equal(resumeStep(unavailable, { hasOrg: true }), RESUME_STEP_ORG_CREATE,
    'without the graph fact a graph-down read stays fail-honest')
  assert.equal(resumeStep(unavailable, { hasOrg: true, graphMissing: true }), RESUME_STEP_CONNECT,
    'with it, the remaining work is the connect step')
  // (5) the default is unchanged: a caller that does not know the graph fact
  // (every other door) keeps the projection's verdict
  assert.equal(resumeStep(active({ status: 'complete', fork: 'self' }), { hasOrg: true }), RESUME_STEP_DONE)
  // (6) no projection at all (the fetch never landed) with an Organization and a
  // missing graph: the graph fact alone names the remaining step
  assert.equal(resumeStep(null, { hasOrg: true, graphMissing: true }), RESUME_STEP_CONNECT)
  assert.equal(resumeStep(undefined, { hasOrg: true, graphMissing: true }), RESUME_STEP_CONNECT)
  // …and a non-boolean `graphMissing` is not the fact (strict, like `hasOrg`'s callers)
  for (const notTrue of [false, undefined, 'true', 1, {}]) {
    assert.equal(resumeStep(active({ status: 'complete', fork: 'self' }), { hasOrg: true, graphMissing: notTrue }),
      RESUME_STEP_DONE, `graphMissing=${JSON.stringify(notTrue)} must not override the projection`)
  }
})

test('#4628 wiring: main.jsx derives the graph fact once and hands it to the door', async () => {
  const { readFileSync } = await import('node:fs')
  const { fileURLToPath } = await import('node:url')
  const { dirname, join } = await import('node:path')
  const here = dirname(fileURLToPath(import.meta.url))
  const src = readFileSync(join(here, 'main.jsx'), 'utf8')
  // ONE derivation, in the literal shape the Overview card renders from — so a
  // door and the card cannot disagree about whether the graph exists.
  assert.equal((src.match(/const overviewGraphMissing =/g) || []).length, 1,
    'exactly one `overviewGraphMissing` derivation')
  assert.match(src, /const overviewGraphMissing =\s*!!team && team\.graph_ready === false && \(team\.point_count \?\? 0\) === 0/,
    'the fact must be the server-state predicate (graph_ready false AND no points)')
  // the card renders from it…
  assert.match(src, /\{tab === 'overview' && team && !showReentryCard && overviewGraphMissing && \(/,
    'the graph-missing card must render from the shared fact')
  // …and the door is told it
  assert.match(src, /resumeStep\(onboarding, \{ hasOrg: welcomeHasOrg, graphMissing: overviewGraphMissing \}\)/,
    'the resume door must receive the graph fact')
})

test('#17566 D8: the attribution screen is not a sixth step — indices 0–4 and the fork door stay intact', () => {
  // The pre-fork D8 screen keeps the five human steps untouched: its Continue or
  // recorded skip returns to the fork index (1), and an already answered/skipped
  // org resumes at the same fork door as any unanswered-fork org.
  assert.equal(WIZARD_STEPS.length, 5)
  assert.equal(RESUME_STEP_FORK, 1)
  assert.equal(resumeStep(active(), { hasOrg: true }), RESUME_STEP_FORK)
  // pending D8 is eligible at the fork index; an answered/skipped org is NOT
  // shown D8 again and its resume step is still the fork index
  assert.equal(attributionEligible({
    hasOrg: true, orgId: 'o1', statusOrgId: 'o1', status: 'pending',
    step: RESUME_STEP_FORK, completed: false, oauthReturn: false,
  }), true)
  for (const status of ['answered', 'skipped']) {
    assert.equal(attributionEligible({
      hasOrg: true, orgId: 'o1', statusOrgId: 'o1', status,
      step: RESUME_STEP_FORK, completed: false, oauthReturn: false,
    }), false)
    assert.equal(attributionAwaitingStatus({
      hasOrg: true, orgId: 'o1', statusOrgId: 'o1', status,
      step: RESUME_STEP_FORK, completed: false, oauthReturn: false,
    }), false)
    assert.equal(resumeStep(active(), { hasOrg: true }), RESUME_STEP_FORK)
  }
  // every state still derives a real step in 0..4 after the helper exists
  for (const s of [null, active(), active({ fork: 'self' }), active({ status: 'complete' })]) {
    for (const hasOrg of [true, false]) {
      const step = resumeStep(s, { hasOrg })
      assert.ok(Number.isInteger(step) && step >= 0 && step < WIZARD_STEPS.length,
        `resume step must stay within 0..4 (got ${step})`)
    }
  }
})

test('#16013 wiring: Step 4 Continue persists data_sources_reviewed via PATCH /v1/onboarding/state', async () => {
  const { readFileSync } = await import('node:fs')
  const { fileURLToPath } = await import('node:url')
  const { dirname, join } = await import('node:path')
  const here = dirname(fileURLToPath(import.meta.url))
  const src = readFileSync(join(here, 'main.jsx'), 'utf8')
  const step3Idx = src.indexOf('{wizardStep === 3 && (')
  const step4Idx = src.indexOf('{wizardStep === 4 && (', step3Idx)
  assert.ok(step3Idx > -1 && step4Idx > step3Idx)
  const step3Slice = src.slice(step3Idx, step4Idx)
  assert.match(step3Slice, /data_sources_reviewed:\s*true/,
    'Step 4 Continue must persist data_sources_reviewed: true')
  assert.match(step3Slice, /\/v1\/onboarding\/state/,
    'Step 4 Continue must PATCH /v1/onboarding/state')
})
