// wizardFlow.test.js — run with node --test (Node 20+, zero deps: pure
// module, no jsdom/React needed) (#1997 W1).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import {
  BUILD_CATALOG_PLACEHOLDER,
  LEGACY_LABELS,
  WIZARD_FORK_OPTIONS,
  WIZARD_STEPS,
  durableKeyName,
  forkAnswerLocked,
  forkChangeabilityNote,
  forkChoiceClause,
  forkStepState,
  orgNameError,
  resolveBuildCatalog,
  wizardStageLabel,
  wizardStepAnnouncement,
  wizardStepSub,
} from './wizardFlow.js'

test('#3513: FIVE human steps — data-sources at index 3, done at index 4', () => {
  assert.equal(WIZARD_STEPS.length, 5)
  assert.deepEqual(WIZARD_STEPS.map((s) => s.id), [
    'org-create', 'fork', 'connect', 'data-sources', 'done',
  ])
  assert.equal(WIZARD_STEPS[3].id, 'data-sources')
  assert.equal(WIZARD_STEPS[4].id, 'done')
})

test('every step has a label + sub (renderable)', () => {
  for (const s of WIZARD_STEPS) {
    assert.ok(s.label && s.label.length > 0, `${s.id} label`)
    assert.ok(s.sub && s.sub.length > 0, `${s.id} sub`)
  }
})

test('DE2E-2 copy sweep: no team/workspace in any step or fork copy', () => {
  const allCopy = [
    ...WIZARD_STEPS.flatMap((s) => [s.label, s.sub]),
    ...WIZARD_FORK_OPTIONS.flatMap((o) => [o.label, o.description]),
  ].join(' ')
  assert.ok(!/\bteam\b/i.test(allCopy), 'no "team" in wizard copy')
  assert.ok(!/workspace/i.test(allCopy), 'no "workspace" in wizard copy')
  assert.ok(/Organization/i.test(allCopy), 'Organization copy present')
})

test('fork options are self + build + unsure (#2407) with Organization-aware copy', () => {
  assert.deepEqual(WIZARD_FORK_OPTIONS.map((o) => o.id), ['self', 'build', 'unsure'])
  const copy = WIZARD_FORK_OPTIONS.flatMap((o) => [o.label, o.description]).join(' ')
  assert.ok(!/\bteam\b/i.test(copy))
  assert.ok(!/workspace/i.test(copy))
})

// #3218: reported copy defects on the fork card.
test('#3218: fork copy is first-person, names the SDK on the build branch, and never contradicts itself', () => {
  const [self, build, unsure] = WIZARD_FORK_OPTIONS
  assert.equal(self.label, 'For my internal setup', 'the self option reads in the first person')
  assert.match(build.description, /Tortoise SDK/,
    'the build branch ends in an SDK call (connect-build step 2) — the description must name it')
  assert.match(build.description, /capability catalog/,
    'the catalog promise stays (the registry-backed list still renders)')
  // #2407 semantics: ONLY 'unsure' leaves fork NULL, so only it may promise a
  // later answer. A description that says "you pick once" AND "any time" read
  // as one self-contradicting sentence (the reported defect).
  assert.match(unsure.description, /any time/i, 'the deferral path names the later answer')
  assert.doesNotMatch(unsure.description, /pick once|once per/i,
    'the permanence wording belongs on the step sub, not on the deferral option')
  // #14907: the step sub states the BOUND, not a permanence. The server now
  // accepts a different answer while onboarding is incomplete and still refuses
  // one once it is complete (state.py SET_UNTIL_COMPLETE), so any copy promising
  // "once per Organization" would be false — that is the assertion here, and it
  // guards the OTHER direction too (a sub that drops the bound entirely tells
  // the user the answer is frozen only after they are refused).
  assert.match(WIZARD_STEPS[1].sub, /until setup is finished/i,
    'the step states the bound: the answer can change until setup is finished')
  assert.doesNotMatch(WIZARD_STEPS[1].sub, /once per Organization/i,
    'the set-once claim is false since #14907 — the server accepts a changed answer while setup is open')
})

test('offline fallback mirrors the 3 canonical catalog module names (W8 #2004 endpoint contract)', () => {
  assert.deepEqual(BUILD_CATALOG_PLACEHOLDER.map((m) => m.name), [
    'Session recorder', 'Session extractor', 'Document indexer',
  ])
  for (const m of BUILD_CATALOG_PLACEHOLDER) {
    assert.ok(m.kind === 'indexer' || m.kind === 'extractor', `${m.name} kind`)
    assert.ok(m.description && m.description.length > 0, `${m.name} description`)
  }
})

test('resolveBuildCatalog prefers the registry payload and falls back offline (W8 #2004)', () => {
  const endpoint = [
    { name: 'Session recorder', kind: 'indexer', description: 'd' },
    { name: 'Document extractor', kind: 'extractor', description: 'planned', available: false },
  ]
  // endpoint rows win (incl. future/planned modules — presentation is
  // copy-driven, never a billing gate)
  assert.equal(resolveBuildCatalog(endpoint), endpoint)
  assert.equal(resolveBuildCatalog(endpoint).length, 2)
  // empty / null / malformed → the offline fallback (never a blank catalog)
  for (const bad of [null, undefined, [], {}, { modules: [] }]) {
    assert.equal(resolveBuildCatalog(bad), BUILD_CATALOG_PLACEHOLDER, `fallback for ${JSON.stringify(bad)}`)
  }
  // malformed ROWS (shape-incomplete array) also fall back — never renders
  // empty-name items or (undefined) kinds
  for (const bad of [[{}], [{ name: null, kind: 'indexer', description: 'd' }], [{ name: 'x' }]]) {
    assert.equal(resolveBuildCatalog(bad), BUILD_CATALOG_PLACEHOLDER, `fallback for rows ${JSON.stringify(bad)}`)
  }
})

test('DE2E-3: org-name validation — required + charset mirror of the server', () => {
  assert.match(orgNameError(''), /required/i)
  assert.match(orgNameError('   '), /required/i)
  assert.match(orgNameError('a'.repeat(65)), /invalid/i)
  assert.equal(orgNameError('has space'), null)
  assert.equal(orgNameError('acme'), null)
  assert.equal(orgNameError('acme-prod_2'), null)
})

test('LEGACY_LABELS archived-not-deleted (A0 rollback path, DE2E-1)', () => {
  assert.equal(LEGACY_LABELS.length, 5)
  assert.deepEqual(LEGACY_LABELS, [
    "Connect your tool", "Memory sources", "Your agent's toolkit",
    "Seed your graph", "You're set",
  ])
})

test('#1998 forkStepState: fork card ASKS when unset, renders SET summary when persisted', () => {
  assert.equal(forkStepState(null), 'ask')
  assert.equal(forkStepState(undefined), 'ask')
  assert.equal(forkStepState(''), 'ask')
  assert.equal(forkStepState('self'), 'set')
  assert.equal(forkStepState('build'), 'set')
})

test('#2407 forkStepState: an unsure answer never consumes the fork — the card keeps ASKING', () => {
  // "Not sure yet — decide later" records fork_unsure_at; fork stays None, so
  // the card must keep rendering as an ask (and 'unsure' is never a stored
  // fork value). A later explicit pick lands as a fresh fork write (200 while
  // setup is open, never a 409 — SET_UNTIL_COMPLETE, #14907).
  assert.equal(forkStepState('unsure'), 'ask')
})

test('#1998 DE2E-12: an INHERITED fork (org B) is a SET summary — never re-asks', () => {
  // org B's node carries the inherited fork at creation (server-side
  // resolve_init_fork_compact); the client renders a read-only summary.
  assert.equal(forkStepState('build'), 'set')
})

test('#2325/#2333: durableKeyName carries org + date and is collision-guarded — repeated connects never collide', () => {
  const date = new Date('2026-09-06T14:32:07Z')
  // org-anchored, UTC date+minute, sortable
  const n1 = durableKeyName('acme', date)
  assert.equal(n1, 'key for acme 2026-09-06 14:32 UTC')
  // two mints in the same minute against the same existing name → distinct
  const n2 = durableKeyName('acme', date, [n1])
  assert.ok(n2 !== n1, 'same-minute mint must not collide')
  assert.match(n2, /\(2\)$/)
  const n3 = durableKeyName('acme', date, [n1, n2])
  assert.match(n3, /\(3\)$/)
  // fallback org label when the org name is missing
  assert.match(durableKeyName('', date), /^key for your organization /)
  assert.match(durableKeyName(null, date), /^key for your organization /)
  // a different minute stamps differently (no false collision across mints)
  const later = new Date('2026-09-06T15:01:00Z')
  assert.notEqual(durableKeyName('acme', later), n1)
  // existingNames that are null/empty never force a suffix
  assert.equal(durableKeyName('acme', date, [null, '', undefined]), n1)
})

test('#2325 (review P2): labels never exceed the server\'s 64-char clamp, and the date survives long org names', () => {
  // max-length legal org name (server + orgNameError allow 64)
  const date = new Date('2026-09-06T14:32:07Z')
  const orgs = ['a'.repeat(64), 'a'.repeat(38), 'very-long-organization-name-which-is-forty-plus-chars', 'abcdefghijklmnopqrstuvwxyz0123456789-ABCDEFGHIJKLMN']
  for (const org of orgs) {
    const n = durableKeyName(org, date)
    assert.ok(n.length <= 64, `label ${n.length} > 64 for org len ${org.length}: ${n}`)
    assert.ok(n.includes('2026-09-06 14:32 UTC'), `date must survive truncation: ${n}`)
  }
  // two same-minute mints for a long org stay distinct even after the clamp
  const m1 = durableKeyName('a'.repeat(38), date)
  const m2 = durableKeyName('a'.repeat(38), date, [m1])
  assert.notEqual(m1, m2, 'long-org same-minute mints must stay distinct')
  assert.ok(m2.length <= 64)
})

// #2912 (PR-gate UX P1): the wizard header and the sr-only step announcement
// share ONE stage-name derivation. Before this the header hard-coded the plain
// step label, so the paused reconnect rendered <h1>You're all set</h1> directly
// above the lede "your agent isn't connected yet" — the headline said the
// opposite of the state. The overrides are pure logic, so they are unit-tested
// here instead of pinned by a source grep.
test('#3513: the sr-only announcement derives its count from WIZARD_STEPS — "of 5", never a literal', () => {
  assert.equal(wizardStepAnnouncement(0, { hasOrg: false }), 'Step 1 of 5: Create your Organization')
  assert.equal(wizardStepAnnouncement(3, {}), 'Step 4 of 5: Additional data sources')
  assert.equal(wizardStepAnnouncement(4, { connected: true }), "Step 5 of 5: You're all set")
  // the announcement and the visible <h1> share one derivation, so they cannot
  // drift (the #2912 rule); the done-step overrides still apply here.
  // #14907: the not-connected arm names the ACTION and the harness it happens in.
  assert.equal(wizardStepAnnouncement(4, { paused: true }), 'Step 5 of 5: Finish connecting')
  assert.equal(wizardStepAnnouncement(4, { harnessName: 'Claude Code' }),
    'Step 5 of 5: Finish connecting in Claude Code')
})

test('#2912 + #3428: wizardStageLabel names the stage, with org-holding and not-connected overrides', () => {
  // the plain case: the step's own label, for every step EXCEPT the done step,
  // whose own label is a connection CLAIM (asserted separately below).
  for (const [i, s] of WIZARD_STEPS.entries()) {
    if (i === 4) continue
    assert.equal(wizardStageLabel(i), s.label, `step ${i} label`)
  }
  // #3513: the new data-sources step is a plain step (no override).
  assert.equal(wizardStageLabel(3), WIZARD_STEPS[3].label)
  assert.equal(wizardStageLabel(3, { paused: true }), WIZARD_STEPS[3].label,
    '`paused` selects no string anywhere since #14907 — it must not leak into data-sources either')
  // step 0 on an org-holding account is a read-only summary
  assert.equal(wizardStageLabel(0, { hasOrg: true }), 'Your Organization')
  assert.equal(wizardStageLabel(0, { hasOrg: false }), WIZARD_STEPS[0].label)
  // other steps are unaffected by hasOrg (the header used to leak the receipt
  // "Your Organization" above every later step)
  assert.equal(wizardStageLabel(2, { hasOrg: true }), WIZARD_STEPS[2].label)
  // ⛔ #14907 (owner direction): the observation phrases are DELETED. The
  // not-connected <h1> names the outstanding ACTION (and, when the connect step
  // really offered one, the harness it happens in) instead of reporting an
  // internal fact in internal words. `paused` no longer selects a string — it
  // stays in the signature because both call sites pass it — so the paused,
  // unpaused and fork arms all read the same heading.
  assert.equal(wizardStageLabel(4, { paused: true }), 'Finish connecting')
  assert.equal(wizardStageLabel(4), 'Finish connecting')
  assert.equal(wizardStageLabel(4, { connected: false }), 'Finish connecting')
  assert.equal(wizardStageLabel(4, { connected: true }), "You're all set")
  // the harness name is the caller's `harnessPickEstablished`-gated value, so a
  // branch that never offered the picker passes null and the suffix is dropped
  // rather than naming a harness the user never saw.
  assert.equal(wizardStageLabel(4, { harnessName: 'Claude Code' }), 'Finish connecting in Claude Code')
  assert.equal(wizardStageLabel(4, { harnessName: null }), 'Finish connecting')
  // the build fork never offers a harness (its step 2 is the SDK call), so it
  // gets its own suffix instead of naming an agent it does not have.
  assert.equal(wizardStageLabel(4, { buildFork: true }), 'Finish connecting in your app')
  assert.equal(wizardStageLabel(4, { buildFork: true, harnessName: 'Claude Code' }),
    'Finish connecting in your app')
  // `connected` outranks the build fork; `paused` selects nothing, so it cannot
  // override anything (asserted below).
  assert.equal(wizardStageLabel(4, { buildFork: true, connected: true }), "You're all set")
  assert.equal(wizardStageLabel(4, { connected: true, paused: true }), "You're all set")
  // `paused` changes nothing anywhere — both readings agree (#14907 deleted the
  // paused phrase; the option stays for call shape, pinned below).
  assert.equal(wizardStageLabel(2, { paused: true }), WIZARD_STEPS[2].label)
  // `connected` is likewise a done-step-only override
  assert.equal(wizardStageLabel(2, { connected: true }), WIZARD_STEPS[2].label)
  // the three step-2 ledes are distinct — the header says what each fork does
  assert.equal(WIZARD_STEPS[2].sub, 'Pick which harness to connect.')
  assert.ok(!/Connect Tortoise to your Organization/.test(WIZARD_STEPS[2].sub))
})

test('#2912 (PR-gate UX): the done-step sub does not repeat the card body verbatim', () => {
  // the done-step body ends with "Open Settings → Setup guide to follow what
  // happens next"; the header sub used to end with the same sentence, so one
  // viewport stated it twice.
  assert.ok(!/Open Settings/.test(WIZARD_STEPS[4].sub),
    'the Settings pointer belongs to the card body only')
})

test('#2912/#3513 (PR-gate UX): the data-sources sub does not restate its card body', () => {
  // The Data-sources body (main.jsx) says "Choose what Tortoise should remember.
  // Everything here is optional and can be changed any time from Settings →
  // Memory sources." The header sub must state something else — the guided
  // action belongs in exactly one of the two.
  const sub = WIZARD_STEPS[3].sub
  for (const restated of [/choose/i, /pick/i, /optional/i, /change/i, /any time/i, /Settings/]) {
    assert.ok(!restated.test(sub),
      `the data-sources lede restates the card body: ${sub}`)
  }
})

// ── #3725: the header lede is a pure decision, executed here ─────────────────
// The defect this file pins is a HEADING-vs-BODY contradiction:
//   <h1>You're all set</h1>
//   <p class="welcome-lede">Your agent takes over from here.</p>   ← pre-fix
//   ...body: "Connected" / "Keep calling the SDK from your app."
// The pre-fix lede was `WIZARD_STEPS[3].sub` rendered unconditionally once the
// connection was observed, so two live lines in one viewport disagreed about
// who does the work. `wizardStepSub` returns the string (or null) the header
// renders, so the contradiction is now observable by EXECUTION rather than by
// a grep on a render condition.
test('#3725: the done-step lede is suppressed on the BUILD fork (its body says keep calling the SDK)', () => {
  // the exact regression: build fork + server-observed connection.
  const buildForkLede = wizardStepSub(4, { connected: true, buildFork: true })
  assert.equal(buildForkLede, null,
    'the build fork hands over to no agent — its lede must not say one takes over')
  // the assertion the browser shows: no lede string can name an agent there.
  assert.ok(buildForkLede === null || !/agent/i.test(buildForkLede),
    'no "agent" subject may render above the build-fork body')
  // the self fork still renders the step's own sub (the suppression is
  // fork-scoped, not a blanket delete of the done-step lede).
  assert.equal(wizardStepSub(4, { connected: true, buildFork: false }), WIZARD_STEPS[4].sub)
  // and the build fork WITHOUT a connection is suppressed by the connection
  // arm exactly as the self fork is (both are null; the body carries the state).
  assert.equal(wizardStepSub(4, { connected: false, buildFork: true }), null)
  assert.equal(wizardStepSub(4, { connected: false, buildFork: false }), null)
})

test('#3725: wizardStepSub carries every pre-existing head-lede arm', () => {
  // plain case: every step renders its own sub EXCEPT the two suppressed arms.
  assert.equal(wizardStepSub(1), WIZARD_STEPS[1].sub)
  assert.equal(wizardStepSub(2), WIZARD_STEPS[2].sub)
  assert.equal(wizardStepSub(0), WIZARD_STEPS[0].sub)
  // step 0 is suppressed only for an org-holding account (read-only summary).
  assert.equal(wizardStepSub(0, { hasOrg: true }), null)
  assert.equal(wizardStepSub(0, { hasOrg: false }), WIZARD_STEPS[0].sub)
  // #3428: no observed connection ⇒ no lede, on EITHER fork, and the default
  // is the honest one (a caller that forgets `connected` understates).
  assert.equal(wizardStepSub(4), null)
  assert.equal(wizardStepSub(4, { connected: false }), null)
  assert.equal(wizardStepSub(4, { connected: true }), WIZARD_STEPS[4].sub,
    'buildFork defaults false — a self-fork caller keeps the step sub')
  // hasOrg is a step-0-only override; connected/buildFork are done-step-only, so
  // neither leaks into another step's lede (the #2912 leak class).
  assert.equal(wizardStepSub(2, { connected: true, buildFork: true }), WIZARD_STEPS[2].sub)
  assert.equal(wizardStepSub(1, { hasOrg: true }), WIZARD_STEPS[1].sub)
  // #3513: the data-sources step renders its own sub unconditionally — the
  // done-step overrides must not reach it.
  assert.equal(wizardStepSub(3), WIZARD_STEPS[3].sub)
  assert.equal(wizardStepSub(3, { connected: true, buildFork: true }), WIZARD_STEPS[3].sub)
})

test('#3725: the build-fork suppression does not leave the step-3 lede empty without a reason', () => {
  // The rule is "the body already says it", not "suppress on the build fork".
  // The self-fork connected screen has no such body (its body is the capture
  // claim + the harness hand-back), so it keeps the lede; only the build fork
  // — whose body closes with "Keep calling the SDK from your app." — is
  // suppressed. Pinned together so a future edit that nulls BOTH (blanking the
  // self-fork header) or NEITHER (restoring the contradiction) reds here.
  assert.notEqual(wizardStepSub(4, { connected: true, buildFork: false }), null)
  assert.equal(wizardStepSub(4, { connected: true, buildFork: true }), null)
})

// ── #14918 review cycle 15 — "a paused arm" is a claim this module must not make
//
// `paused` stays in `wizardStageLabel` for call SHAPE (both call sites pass it;
// `wizardArchived.test.js` pins that shape) and selects nothing: #14907 deleted
// the "Setup paused — no connection observed yet" phrase. Three present-tense
// claims in this file and `wizardFlow.js`'s own module doc still described a
// paused ARM — the file contradicted itself twenty lines apart. The prose is
// fixed; this is the mechanical half, so a reintroduced arm cannot leave the
// docs quietly wrong again.
test('#14907/#14918: wizardStageLabel SELECTS nothing on `paused` — the option is call shape only', () => {
  const here = dirname(fileURLToPath(import.meta.url))
  const source = readFileSync(join(here, 'wizardFlow.js'), 'utf8')
  const start = source.indexOf('export function wizardStageLabel')
  assert.notEqual(start, -1,
    'the `wizardStageLabel` declaration marker must exist — refusing to pass on a missing marker')
  const end = source.indexOf('\nexport ', start + 1)
  assert.ok(end > start,
    'refusing to slice to EOF: the next top-level export must bound the function')
  // Comment-stripped, so the narrative above the arms cannot satisfy or trip this.
  const body = source.slice(start, end)
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .split('\n').filter((line) => !line.trim().startsWith('//')).join('\n')
  const mentions = body.match(/\bpaused\b/g) || []
  assert.equal(mentions.length, 1,
    'the ONLY mention of `paused` inside wizardStageLabel must be the destructured option. A second '
    + 'mention means a paused ARM exists — which would make `wizardFlow.js` and this file\'s prose wrong '
    + 'rather than right: delete this pin deliberately and update both, or drop the arm')
})

// ── #14907: the fork answer is changeable until setup finishes ───────────
test('#14907: the changeability note is claimed ONLY while setup is unfinished', () => {
  // The server bound is `state.py` SET_UNTIL_COMPLETE: a different answer is
  // accepted while onboarding is incomplete and refused once it is complete. The
  // copy must state exactly that bound and nothing wider — a note that keeps
  // promising a change after completion is a false instruction the user will hit
  // as a 409.
  assert.match(forkChangeabilityNote(false), /until setup is finished/,
    'an unfinished setup says the answer can still change')
  assert.equal(forkChangeabilityNote(true), '',
    'a FINISHED setup must not claim the answer can change')
  // an unreadable projection ('unavailable', graph down) is not evidence of
  // completion — claiming permanence there would be a false claim, and claiming
  // changeability is the harmlessly optimistic direction (the server refuses a
  // real change with a 409, which the card renders).
  assert.match(forkChangeabilityNote('unavailable'), /until setup is finished/)
  assert.match(forkChangeabilityNote(undefined), /until setup is finished/)
})

test('#14907: the choice clause names what was chosen, and nothing for an open card', () => {
  assert.equal(forkChoiceClause('self'), 'internal setup')
  assert.equal(forkChoiceClause('build'), 'to build an application on top')
  assert.equal(forkChoiceClause(null), '', 'an unanswered card states no choice')
  assert.equal(forkChoiceClause('unsure'), '',
    "'unsure' is a deferral, not a fork value — it has no chosen-state clause")
})

test('#14907/#14935: `forkAnswerLocked` names COMPLETION; the card locks on completion AND an answer', () => {
  // #14935: the helper answers half of the rendered lock, and the card applies the
  // other half (`wizardForkLocked && !!wizardFork`, mirroring the server's
  // `n.fork IS NULL OR NOT $os_wire_complete`). Read this title with that: a
  // complete org with no answer is NOT locked, and `wizardForkCardEscapable.test.js`
  // executes the rendered consequence of both halves.
  // The reported defect: after one click every option was disabled, so a
  // misclick could only be corrected by being refused. The gate and the copy are
  // two surfaces of ONE fact, and they must agree.
  assert.equal(forkAnswerLocked(false), false)
  assert.equal(forkAnswerLocked(true), true)
  assert.equal(forkAnswerLocked('unavailable'), false,
    'an unreadable projection must not render dead controls')
  for (const complete of [false, true, 'unavailable', undefined]) {
    assert.equal(forkAnswerLocked(complete),
      forkChangeabilityNote(complete) === '' ,
      'the disabled state and the "you can change this" sentence must be the same fact — ' +
      'a control that forbids what the copy promises is the defect this change removes')
  }
})

// ── #14907: a RE-ANSWER must not leave the card describing the old choice ──
test('#14907: the fork card reads the MERGED derivation, so a re-answer never renders the previous choice', () => {
  // The defect this pins: the summary and the pressed state read
  // `onboarding.fork` (the server projection) while `handleWizardFork` records
  // a re-answer in LOCAL state only — it does not re-fetch the projection, and
  // a 'build' pick deliberately STAYS on this card. So clicking Build over an
  // answer of 'self' rendered "You chose internal setup" AND marked both
  // options pressed (the old `aria-pressed` OR-ed local with projection).
  // Unreachable before #14907 (the buttons were disabled after one answer);
  // the headline journey now.
  //
  // Source-level pin on purpose: the bug was WIRING in `main.jsx`, which the
  // pure helpers below cannot see. Revert the fix and this reds.
  const here = dirname(fileURLToPath(import.meta.url))
  const main = readFileSync(join(here, 'main.jsx'), 'utf8')

  assert.ok(main.includes('forkChoiceClause(wizardFork)'),
    'the chosen-fork summary must read the merged derivation (`wizardFork`), not the '
    + 'server projection — otherwise a re-answer states the PREVIOUS choice')
  assert.ok(!main.includes('forkChoiceClause(onboarding.fork)'),
    'reading `onboarding.fork` here is the stale-summary defect: the projection does not '
    + 'move on a re-answer until a later refresh')

  assert.ok(main.includes('aria-pressed={wizardFork === opt.id}'),
    'the pressed state must be the merged derivation alone — OR-ing local state with the '
    + 'projection marks TWO options pressed during the window between a re-answer and a refresh')
  assert.ok(!main.includes("aria-pressed={wizardForkChosen === opt.id || (onboarding && onboarding.fork === opt.id)}"),
    'the OR-ed pressed state is the defect this pin exists for')
})

// ── #14907: the DEFERRAL option is not offered on an ANSWERED card ───────
test('#14907: "Not sure yet" is gated on an UNANSWERED card, or it can only 409', () => {
  // 'unsure' is not a fork VALUE — it posts `fork_unsure_at` and leaves `fork`
  // NULL, and the server refuses that once a fork exists ("never asked /
  // already answered"). Before #14907 every option was disabled after an
  // answer; now that re-answering is the point, an ungated deferral renders a
  // control whose only outcome is a 409 whose message ("This organization
  // already chose…") contradicts the "you can change this until setup is
  // finished" sentence directly above it.
  //
  // Source-level pin: the gate is in `main.jsx`'s option map, which the pure
  // helpers cannot see. Revert it and this reds.
  const here = dirname(fileURLToPath(import.meta.url))
  const main = readFileSync(join(here, 'main.jsx'), 'utf8')

  assert.ok(main.includes("(opt.id === 'unsure' && !!wizardFork)"),
    'the deferral option must be gated on the card being UNANSWERED `wizardFork`')

  const optDisabledAt = main.indexOf('const optDisabled')
  assert.notEqual(optDisabledAt, -1,
    'the disabled derivation must be named once so `disabled` and the cursor cannot disagree')
  const disabledBlock = main.slice(optDisabledAt, main.indexOf('return (', optDisabledAt))
  assert.ok(disabledBlock.includes("opt.id === 'unsure' && !!wizardFork"),
    'the `unsure` gate must live in the ONE `optDisabled` derivation, not beside it')
  assert.ok(main.includes('disabled={optDisabled}'),
    'the button must read the derivation rather than re-spelling the condition')
})
