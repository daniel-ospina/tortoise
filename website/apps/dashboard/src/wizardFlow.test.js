// wizardFlow.test.js — run with node --test (Node 20+, zero deps: pure
// module, no jsdom/React needed) (#1997 W1).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import {
  WIZARD_STEPS, WIZARD_FORK_OPTIONS, BUILD_CATALOG_PLACEHOLDER,
  resolveBuildCatalog, orgNameError, orgNameCollisionPrefix, LEGACY_LABELS, forkStepState,
  durableKeyName,
  forkAnswerChangeable,
  wizardStageLabel, wizardStepSub, wizardStepAnnouncement,
  WIZARD_ATTRIBUTION_QUESTION, WIZARD_ATTRIBUTION_HELPER,
  WIZARD_ATTRIBUTION_OTHER_LABEL, WIZARD_ATTRIBUTION_QUESTION_VERSION,
  WIZARD_ATTRIBUTION_OPTIONS, WIZARD_ATTRIBUTION_FREE_TEXT_MAX,
  attributionEligible, attributionAwaitingStatus, attributionOrgCompleted,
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
    'a "pick once" claim on the deferral option would contradict the deferral')
  // ⛔ #14907 stage 6 — THE SET-ONCE CLAIM IS GONE, because the rule it stated is
  // gone: `state.py::write_fork` now accepts a different answer while the
  // Organization's setup is unfinished (`CHANGEABLE_WHILE_OPEN`, **OVERRIDES**
  // the old `SET_ONCE` + 409 `fork_already_set`). The inverse pin below keeps the
  // retired wording from creeping back — a "you choose once" sentence would now
  // be a false claim about a server that accepts a second answer.
  // ⛔ AND NOTHING REPLACES IT ON THE SUB (final review, P2): the changeability
  // is stated on the CARD (`forkAnswerChangeable`), which is the only place that
  // knows about a COMPACT Organization. THIS COMMENT said the sub states it —
  // wrong, and a future editor following it would restore a claim the pin below
  // forbids.
  // ⛔ AND THE LEDE MAKES NO CHANGEABILITY CLAIM AT ALL (final review, P2): it
  // renders for every Organization, and a COMPACT one cannot change its answer —
  // the CARD states the changeability where it applies (`forkAnswerChangeable`).
  assert.doesNotMatch(WIZARD_STEPS[1].sub, /can change it/i,
    'the lede must not promise a change a compact Organization cannot make')
  assert.doesNotMatch(WIZARD_STEPS[1].sub, /once per|pick once/i,
    'the retired set-once claim must not come back: the server accepts a change')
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

test('DE2E-3: org-name validation — required + free-text display-name mirror of the server', () => {
  assert.match(orgNameError(''), /required/i)
  assert.match(orgNameError('   '), /required/i)
  assert.match(orgNameError('a'.repeat(65)), /invalid/i)
  assert.match(orgNameError('Ben\x00O\'Hara'), /invalid/i)
  assert.match(orgNameError('line\nbreak'), /invalid/i)
  assert.match(orgNameError('bidi\u202e'), /invalid/i)
  for (const name of [
    'has space', 'acme', 'acme-prod_2', "Ben O'Hara", 'Ben O\u2019Hara',
    '\u00d3 h\u00c1ra & Co.', 'Acme, Inc.', '(Acme) + / !', '\u7ec4\u7ec7 \u540d\u79f0',
    "'Quoted'", '.NET Shop',
  ]) {
    assert.equal(orgNameError(name), null, `should accept ${JSON.stringify(name)}`)
  }
  assert.equal(orgNameError('\ud83d\ude80'.repeat(64)), null, '64 non-BMP code points allowed')
  assert.match(orgNameError('\ud83d\ude80'.repeat(65)), /invalid/i)
})

test('#16812: collision prefix slices 55 Unicode code points (surrogate-safe)', () => {
  const name = 'a' + '\ud83d\ude80'.repeat(60)
  const prefix = orgNameCollisionPrefix(name)
  const lone = /[\uD800-\uDFFF]/
  const stripped = prefix.replace(/[\uD800-\uDBFF][\uDC00-\uDFFF]/g, '')
  assert.equal(lone.test(stripped), false, 'prefix must not contain a lone surrogate')
  assert.equal(Array.from(prefix.trimEnd()).length, 55, 'prefix holds 55 code points')
  assert.equal(orgNameCollisionPrefix(''), '')
  assert.equal(orgNameCollisionPrefix('Acme'), 'Acme ')
})

test('LEGACY_LABELS archived-not-deleted (A0 rollback path, DE2E-1)', () => {
  assert.equal(LEGACY_LABELS.length, 5)
  assert.deepEqual(LEGACY_LABELS, [
    "Connect your tool", "Memory sources", "Your agent's toolkit",
    "Seed your graph", "You're set",
  ])
})

// #14907 stage 6: the fork answer is changeable while setup is unfinished.
// The predicate MIRRORS the server's gate (`state.py::write_fork` accepts a
// change only while the OnboardingState node is `active`), so a wrong answer
// here is either a control that 409s or a locked control the server would have
// accepted. Everything it must NOT treat as changeable is listed, because the
// fail-closed direction is the one that cannot mislead.
test('#14907: the fork answer is changeable until setup is finished', () => {
  assert.equal(forkAnswerChangeable({ status: 'active', fork: 'self' }), true,
    'an open Organization accepts a change')
  assert.equal(forkAnswerChangeable({ status: 'active', onboarding_complete: false }), true)
  assert.equal(forkAnswerChangeable({ status: 'complete', fork: 'self' }), false,
    'a complete Organization keeps its answer — the server 409s')
  assert.equal(forkAnswerChangeable({ status: 'active', onboarding_complete: true }), false,
    'the wire verdict outranks the node status (a grandfathered org is complete)')
  // ⛔ An unread projection is NOT a lock: the SERVER is the gate, and a
  // first-run user's projection arrives a beat late — locking on that beat is the
  // "resume lands on a dead card" defect (found by the browser lane, pinned by
  // `test_fork_answer_is_changeable_while_setup_is_open`).
  assert.equal(forkAnswerChangeable({ status: 'unavailable', onboarding_complete: 'unavailable' }), true,
    'graph down: let the user try; the server answers 503 and the card says so')
  assert.equal(forkAnswerChangeable(null), true, 'an unloaded projection must not disable the card')
  assert.equal(forkAnswerChangeable(undefined), true)
  // ⛔ A COMPACT Organization inherited its fork at creation and is never asked
  // the card (#2005 ind.4); `write_fork` refuses a change for it, so the card
  // must not offer one — regardless of status. Mutation: drop this arm and an
  // active compact org gets enabled options whose click 409s.
  assert.equal(forkAnswerChangeable({ status: 'active', compact: true, fork: 'self' }), false,
    'an inherited answer is not changeable on this card')
  assert.equal(forkAnswerChangeable({ status: 'active', compact: false }), true,
    'compact=false is not a lock')
  // `onboarding_complete` is served as the STRING 'unavailable' on a graph-down
  // read, which is truthy — a bare truthiness test on that field would read as
  // complete (right answer, wrong reason) and, worse, a future 'active' string
  // would read the same way. The explicit `=== true` is the pin.
  assert.equal(forkAnswerChangeable({ status: 'active', onboarding_complete: 'unavailable' }), true,
    'a non-boolean completion value is not a completion verdict')
})

test('#1998 forkStepState: fork card ASKS when unset, renders SET summary when persisted (once per org)', () => {
  assert.equal(forkStepState(null), 'ask')
  assert.equal(forkStepState(undefined), 'ask')
  assert.equal(forkStepState(''), 'ask')
  assert.equal(forkStepState('self'), 'set')
  assert.equal(forkStepState('build'), 'set')
})

test('#2407 forkStepState: an unsure answer never consumes the fork — the card keeps ASKING', () => {
  // "Not sure yet — decide later" records fork_unsure_at; fork stays None, so
  // the card must keep rendering as an ask (and 'unsure' is never a stored
  // fork value). A later explicit pick lands as a fresh fork write (200 —
  // #14907 stage 6 makes the answer changeable while setup is open).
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
  // #16812: truncation is by Unicode code points — a surrogate pair is never
  // split into a lone UTF-16 surrogate. The leading 'a' shifts the 30-code-unit
  // budget so the pre-fix `slice(0, orgMax)` lands INSIDE a surrogate pair
  // (discriminating: reverting Array.from leaves a lone surrogate).
  const lone = /[\uD800-\uDFFF]/
  const stripPairs = (s) => s.replace(/[\uD800-\uDBFF][\uDC00-\uDFFF]/g, '')
  const emoji = durableKeyName('a' + '\ud83d\ude80'.repeat(40), date)
  assert.ok(Array.from(emoji).length <= 64, `label ${Array.from(emoji).length} code points > 64: ${emoji}`)
  assert.ok(emoji.includes('2026-09-06 14:32 UTC'), `date must survive truncation: ${emoji}`)
  assert.equal(lone.test(stripPairs(emoji)), false, 'no lone surrogate in label')
  const emoji2 = durableKeyName('a' + '\ud83d\ude80'.repeat(40), date, [emoji])
  assert.ok(Array.from(emoji2).length <= 64, `collision label ${Array.from(emoji2).length} > 64`)
  assert.equal(lone.test(stripPairs(emoji2)), false, 'no lone surrogate in collision label')
})

// #2912 (PR-gate UX P1): the wizard header and the sr-only step announcement
// share ONE stage-name derivation. Before this the header hard-coded the plain
// step label, so the paused reconnect rendered <h1>You're all set</h1> directly
// above the lede "your agent isn't connected yet" — the headline said the
// opposite of the state. The overrides are pure logic, so they are unit-tested
// here instead of pinned by a source grep.
test('#3513: the sr-only announcement derives its count from WIZARD_STEPS — "of 5", never a literal', () => {
  assert.equal(wizardStepAnnouncement(0, { hasOrg: false }), 'Step 1 of 5: Create your Organization')
  assert.equal(wizardStepAnnouncement(3, {}), 'Step 4 of 5: Data sources')
  assert.equal(wizardStepAnnouncement(4, { connected: true }), "Step 5 of 5: You're all set")
  // the announcement and the visible <h1> share one derivation, so they cannot
  // drift (the #2912 rule).
  // #14907 wave 3 (DECISION 12): the last page is a SUCCESS SCREEN, so the step-5
  // announcement is one string in every self-fork state. The previous arms
  // ("Finish connecting" / "Finish connecting in Claude Code") are deleted with
  // the page's connection report — the connection is now stated, warned about
  // and re-checked on the HARNESS step.
  assert.equal(wizardStepAnnouncement(4, { paused: true }), "Step 5 of 5: You're all set")
  assert.equal(wizardStepAnnouncement(4, { connected: false }), "Step 5 of 5: You're all set")
  // the build fork still states its own outstanding action (it has no harness page)
  assert.equal(wizardStepAnnouncement(4, { buildFork: true }), 'Step 5 of 5: Finish connecting in your app')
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
  // ⛔ #14907 (owner direction): the observation phrases are DELETED, and #14907
  // WAVE 3 (DECISION 12) deletes the not-connected arm with them: the last page
  // is a success screen whose heading is one string whether or not a connection
  // was observed, because the connection is now reported (and warned about) on
  // the harness step. `paused` and `connected` therefore select NOTHING here —
  // both stay in the signature because both call sites pass them.
  assert.equal(wizardStageLabel(4, { paused: true }), "You're all set")
  assert.equal(wizardStageLabel(4), "You're all set")
  assert.equal(wizardStageLabel(4, { connected: false }), "You're all set")
  assert.equal(wizardStageLabel(4, { connected: true }), "You're all set")
  // the build fork never offers a harness (its step 2 is the SDK call) and has no
  // harness page to move the connection check to, so it keeps its own heading in
  // both states instead of claiming an agent takes over.
  assert.equal(wizardStageLabel(4, { buildFork: true }), 'Finish connecting in your app')
  assert.equal(wizardStageLabel(4, { buildFork: true, connected: false }),
    'Finish connecting in your app')
  // A build-fork Organization WITH a connection still reads the success heading:
  // `connected` outranks `buildFork` (#3428 review cycle 6), because that page IS
  // the build fork's one report of the observation — its body says "Connected /
  // keep calling the SDK", which a "Finish connecting" heading would contradict.
  assert.equal(wizardStageLabel(4, { buildFork: true, connected: true }), "You're all set")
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
  // the build fork WITHOUT a connection is suppressed (the body carries the state).
  assert.equal(wizardStepSub(4, { connected: false, buildFork: true }), null)
  // ⛔ #14907 wave 3: the SELF fork's not-connected arm is NOT suppressed any
  // more. The lede is the success screen's one line ("What would you like to do first?") — it reports nothing about the connection, so there is nothing
  // for `connected` to withhold. Suppressing it here would have left the success
  // screen with a heading and no sentence.
  assert.equal(wizardStepSub(4, { connected: false, buildFork: false }), WIZARD_STEPS[4].sub)
  assert.equal(wizardStepSub(4, { buildFork: false }), WIZARD_STEPS[4].sub)
})

test('#3725: wizardStepSub carries every pre-existing head-lede arm', () => {
  // plain case: every step renders its own sub EXCEPT the two suppressed arms.
  assert.equal(wizardStepSub(1), WIZARD_STEPS[1].sub)
  assert.equal(wizardStepSub(2), WIZARD_STEPS[2].sub)
  assert.equal(wizardStepSub(0), WIZARD_STEPS[0].sub)
  // step 0 is suppressed only for an org-holding account (read-only summary).
  assert.equal(wizardStepSub(0, { hasOrg: true }), null)
  assert.equal(wizardStepSub(0, { hasOrg: false }), WIZARD_STEPS[0].sub)
  // #14907 wave 3: the self-fork done lede is the success screen's one line and
  // renders in BOTH connection states (it claims nothing about the connection).
  assert.equal(wizardStepSub(4), WIZARD_STEPS[4].sub)
  assert.equal(wizardStepSub(4, { connected: false }), WIZARD_STEPS[4].sub)
  assert.equal(wizardStepSub(4, { connected: true }), WIZARD_STEPS[4].sub,
    'buildFork defaults false — a self-fork caller keeps the step sub')
  // the build fork is the ONE suppressed arm (buildFork is a done-step-only
  // override, so it suppresses in both connection states).
  // (`connected` still selects the build fork's HEADING — see wizardStageLabel —
  // but no longer its lede: the suppression is about the "your agent" subject.)
  assert.equal(wizardStepSub(4, { connected: true, buildFork: true }), null)
  assert.equal(wizardStepSub(4, { connected: false, buildFork: true }), null)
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
  // The self-fork screen (now the success screen: a prompt and one control) has
  // no such body, so it keeps the lede; only the build fork — whose body closes
  // with "Keep calling the SDK from your app." — is suppressed. Pinned together
  // so a future edit that nulls BOTH (blanking the self-fork header) or NEITHER
  // (restoring the contradiction) reds here.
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
// ── #17566 D8: post-signup attribution options + pure eligibility ───────────
test('#17566 D8: the 13 exact §3 options, in order, with the §3 helper and question', () => {
  assert.equal(WIZARD_ATTRIBUTION_QUESTION, 'How did you first hear about us?')
  assert.equal(WIZARD_ATTRIBUTION_HELPER,
    'This helps us understand where people find Tortoise. One tap — you can skip.')
  assert.equal(WIZARD_ATTRIBUTION_QUESTION_VERSION, 'd8_v1')
  assert.equal(WIZARD_ATTRIBUTION_FREE_TEXT_MAX, 200)
  assert.equal(WIZARD_ATTRIBUTION_OTHER_LABEL,
    'Where? (optional — no personal information, please)')
  assert.deepEqual(WIZARD_ATTRIBUTION_OPTIONS.map((o) => o.label), [
    'X / Twitter',
    'LinkedIn',
    'Friend or colleague',
    'Google or other search',
    'GitHub',
    'Blog or docs',
    'Newsletter or email',
    'Community (Discord, Slack, forum, Reddit, Hacker News, Product Hunt)',
    'Event or conference',
    'AI assistant / chatbot answer',
    'Podcast or video',
    'Other',
    'Prefer not to say',
  ])
  assert.deepEqual(WIZARD_ATTRIBUTION_OPTIONS.map((o) => o.id), [
    'x', 'linkedin', 'word_of_mouth', 'search', 'github', 'blog_docs',
    'newsletter', 'community', 'event', 'ai_assistant', 'podcast_video',
    'other', 'prefer_not_to_say',
  ])
  assert.ok(!WIZARD_ATTRIBUTION_OPTIONS.some((o) => o.id === 'unknown'),
    'unknown is a skip sentinel, never a selectable answer')
})

test('#17566 D8: attributionEligible is true only at the pre-fork point of a pending selected org', () => {
  const base = {
    hasOrg: true, orgId: 'org-1', statusOrgId: 'org-1', status: 'pending',
    step: 1, completed: false, oauthReturn: false,
  }
  assert.equal(attributionEligible(base), true)
  assert.equal(attributionEligible({ ...base, step: 0 }), true)
  // never interrupt later steps, completed setups, OAuth returns, or org-create
  for (const step of [2, 3, 4]) assert.equal(attributionEligible({ ...base, step }), false)
  assert.equal(attributionEligible({ ...base, hasOrg: false }), false)
  assert.equal(attributionEligible({ ...base, orgId: '' }), false)
  assert.equal(attributionEligible({ ...base, completed: true }), false)
  assert.equal(attributionEligible({ ...base, oauthReturn: true }), false)
  // only a server-confirmed pending status shows the screen
  for (const status of ['', 'loading', 'answered', 'skipped', 'unavailable']) {
    assert.equal(attributionEligible({ ...base, status }), false, `status=${JSON.stringify(status)}`)
  }
  // a response for a different org is discarded
  assert.equal(attributionEligible({ ...base, statusOrgId: 'org-2' }), false)
})

test('#17566 D8: completed org A does not suppress D8 for a switched-to pending org B', () => {
  const a = {
    onboarding: { status: 'active', onboarding_complete: true },
    onboardingOrgId: 'org-a', currentOrgId: 'org-a',
  }
  assert.equal(attributionOrgCompleted(a), true)
  // switch without reload: the live projection still belongs to A -> not completed for B
  assert.equal(attributionOrgCompleted({ ...a, currentOrgId: 'org-b' }), false)
  // B's pending projection lands (onboarding_complete false, no fork)
  const b = {
    onboarding: { status: 'active', onboarding_complete: false },
    onboardingOrgId: 'org-b', currentOrgId: 'org-b',
  }
  assert.equal(attributionOrgCompleted(b), false)
  const gate = { hasOrg: true, orgId: 'org-b', step: 1, completed: attributionOrgCompleted(b), oauthReturn: false }
  // waiting state blocks the fork flash, then the pending GET renders D8 for B
  assert.equal(attributionAwaitingStatus({ ...gate, statusOrgId: '', status: '' }), true)
  assert.equal(attributionEligible({ ...gate, statusOrgId: 'org-b', status: 'pending' }), true)
  // the graph-down sentinel never reads as complete
  assert.equal(attributionOrgCompleted({
    ...b, onboarding: { ...b.onboarding, onboarding_complete: 'unavailable' },
  }), false)
})

test('#17566 D8: attributionAwaitingStatus holds the pre-fork area only while status loads', () => {
  const base = {
    hasOrg: true, orgId: 'org-1', statusOrgId: 'org-1', status: 'loading',
    step: 1, completed: false, oauthReturn: false,
  }
  assert.equal(attributionAwaitingStatus(base), true)
  assert.equal(attributionAwaitingStatus({ ...base, status: '' }), true)
  assert.equal(attributionAwaitingStatus({ ...base, status: null }), true)
  // an org switch makes the old org's status unusable -> the new org waits
  assert.equal(attributionAwaitingStatus({ ...base, status: 'pending', statusOrgId: 'org-old' }), true)
  // resolved statuses do not hold the wizard
  for (const status of ['pending', 'answered', 'skipped', 'unavailable']) {
    assert.equal(attributionAwaitingStatus({ ...base, status }), false, `status=${JSON.stringify(status)}`)
  }
  // later steps / completed / OAuth returns are never held
  for (const step of [2, 3, 4]) assert.equal(attributionAwaitingStatus({ ...base, step }), false)
  assert.equal(attributionAwaitingStatus({ ...base, completed: true }), false)
  assert.equal(attributionAwaitingStatus({ ...base, oauthReturn: true }), false)
  assert.equal(attributionAwaitingStatus({ ...base, hasOrg: false }), false)
  assert.equal(attributionAwaitingStatus({ ...base, orgId: '' }), false)
})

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
