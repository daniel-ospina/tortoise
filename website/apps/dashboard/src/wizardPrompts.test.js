// wizardPrompts.test.js — the #4365 onboarding-copy gate.
//
// WHAT THIS FILE GUARANTEES — exact matches only.
//   1. The rendered wizard copy equals the committed snapshot, byte for byte,
//      over EVERY live agent-facing surface: both key modes of the prompts, the
//      universal commands, the workflows prompt (both modes), the captions, the
//      shared onboarding sentence, the shipped set, HARNESS_INTRO,
//      HARNESS_STEPS, and the two capture-install blocks. Any change to what the
//      dashboard hands an agent is therefore a VISIBLE, reviewable, regenerable
//      diff. A surface absent from the snapshot is a surface that can change
//      SILENTLY — so a new live surface must be pinned (see #4885).
//   2. Every hand-pinned required surface still renders, and the snapshot covers
//      exactly those surfaces — so a deleted prompt FAILS instead of silently
//      dropping out of the enumeration.
//   3. The onboarding delivery contract: the config-writing prompts and the
//      workflows prompt (the connector leaves' only surface) carry the shared
//      instructions sentence; that sentence names the served document; and
//      `tortoise-onboarding` is not a member of the shipped set.
//
// WHY EXACT MATCHES ONLY. This file previously also carried a semantic net over
// the rendered prose — an approved-host allowlist, a "tortoise-shaped name
// outside the set" rule, install-verb/negation clause heuristics, and a
// set-statement tail rule. Across EIGHT independent adversarial reviews that net
// produced ~41 findings, every one of them IN THE GUARD and NONE IN THE PRODUCT,
// and one review cycle introduced a bypass in the net while fixing the net:
//
//   * a whole live prompt body was never scanned (the guard read main.jsx as
//     SOURCE TEXT, and a later fix left the surface-scanning block DEAD CODE);
//   * a token at index 0 of a surface was skipped entirely (an empty `before`
//     satisfied `'/<.~'.includes(before)`);
//   * the ` from <url>.` tail was a PREFIX regex, so arbitrary text appended
//     after the legitimate period passed;
//   * the path/`<placeholder>` skip — which is REQUIRED, because the capture
//     snippets legitimately carry `<path-to-tortoise>/…` — hid any name written
//     after `/`, `<`, `.` or `~`;
//   * live agent-facing `<pre>` blocks in main.jsx sit outside the enumeration.
//
// A net whose gaps are silent is worse than no net: it reads as coverage. The
// exact-match gates above cannot have that failure mode — they cannot pass
// unless the bytes are the reviewed bytes. The completeness question (which
// surfaces exist, and what prose may say) is tracked in #4885, where it belongs,
// because it is a surface-enumeration and extraction problem, not a regex one.
//
// The cross-language half of the copy contract — that the set the dashboard
// hands an agent IS the set the shell installer ships — is asserted in
// tests/test_onboarding_variants.py, which can read both artifacts directly.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import {
  DECIDE_PAYOFF_NOTE,
  DECIDE_PROMPT,
  DECIDE_PROMPT_OPTIONS,
  ONBOARDING_INSTRUCTIONS,
  WIZARD_CAPTIONS,
  wizardPromptText,
  wizardWorkflowsText,
} from './wizardPrompts.js'
import {
  HARNESS_CAPTURE_INSTALL,
  HARNESS_INTRO,
  HARNESS_NAMES,
  HARNESS_SELF_INSTALL,
  HARNESS_STEPS,
  PI_CAPTURE_INSTALL,
  SKILLS_LIST,
  CODEX_DESKTOP_COMMAND,
} from './harnesses.js'

const here = dirname(fileURLToPath(import.meta.url))
const snapshot = JSON.parse(readFileSync(join(here, 'wizardPrompts.snapshot.json'), 'utf8'))

// Harnesses with a live wizard surface, DERIVED from the declaration that makes
// a harness one (`HARNESS_SELF_INSTALL`) rather than hand-listed (#16038 review,
// cycle 4): the Antigravity prompt shipped unpinned because a hand-list is not
// forced to grow with a new self-install leaf, which is the #4885 gap itself.
// Deriving keeps a DELETED prompt loud: its harness stays in the declaration, so
// `REQUIRED_SURFACES` below still reds.
const HARNESSES = [...HARNESS_SELF_INSTALL, 'claude-desktop', 'claude-web', 'chatgpt']
// #3430: the ONE config block still rendered (Codex Desktop). The per-harness
// universal commands for agent-driven harnesses were deleted — they reached no
// user, and pinning them let the suite assert a claim the product stopped making.
const COMMAND_HARNESSES = ['codexDesktop']
const KEY = 'tk_snapshot'
const ONBOARDING_URL = 'https://app.premiselabs.co/skills/tortoise-onboarding/SKILL.md'

// The surfaces that MUST render, pinned by HAND — never derived from the renders
// themselves, because a deleted prompt would then simply drop out of the
// enumeration and pass (mutation-verified: deleting pi's step-2 return).
const REQUIRED_SURFACES = [
  'pi/1', 'pi/2',
  'cursor/1', 'cursor/2',
  'claude/1', 'claude/2',
  'codex/1', 'codex/2',
  'hermes/1', 'hermes/2',
  // #16016: `antigravity` is a HARNESS_SELF_INSTALL leaf rendered live by
  // main.jsx, so both of its surfaces are pinned (it was absent entirely).
  'antigravity/1', 'antigravity/2',
  'claude-desktop/2', 'claude-web/2',
  // #9660 owner ruling: the ChatGPT journey renders both its first-job prompt
  // and the shared verify/file body, so both are pinned. Listing it here is
  // what makes a REGRESSION loud: dropping the surface again fails this test
  // instead of silently returning '' like before.
  'chatgpt/1', 'chatgpt/2',
]

// ── 1. The rendered snapshot ───────────────────────────────────────────────
// Regenerate with: node scripts/gen-wizard-prompts-snapshot.mjs
//
// This covers EVERY live, agent-facing surface the dashboard renders — both key
// modes, the wizard prompts, the universal commands, the workflows prompt (both
// modes), the captions, HARNESS_INTRO, HARNESS_STEPS, and the two
// capture-install blocks. It is the gate's primary guard, so a surface absent
// from it could be changed with no failing test and no diff; if a new live
// surface is added, PIN IT HERE (see #4885).
test('#4880: the rendered wizard copy matches the committed snapshot', () => {
  const rendered = {}
  const renderedSeparate = {}
  for (const harness of HARNESSES) {
    for (const step of [1, 2]) {
      // BOTH modes: main.jsx:2906 makes the key mode a live toggle.
      const included = wizardPromptText(harness, step, KEY, 'included')
      if (included) rendered[`${harness}/${step}`] = included
      const separate = wizardPromptText(harness, step, KEY, 'separate')
      if (separate) renderedSeparate[`${harness}/${step}`] = separate
    }
  }
  assert.deepEqual(rendered, snapshot.prompts,
    'the rendered wizard prompts drifted from src/wizardPrompts.snapshot.json — '
    + 'if the copy change is intended, regenerate the snapshot and have it reviewed')
  assert.deepEqual(renderedSeparate, snapshot.promptsSeparate,
    'the rendered SEPARATE-key-mode prompts drifted from the snapshot')
  assert.equal(snapshot.workflows, wizardWorkflowsText(KEY, 'included'),
    'the rendered workflows prompt drifted from the snapshot')
  assert.equal(snapshot.workflowsSeparate, wizardWorkflowsText(KEY, 'separate'),
    'the rendered separate-mode workflows prompt drifted from the snapshot')
  const renderedCommands = {}
  for (const harness of COMMAND_HARNESSES) renderedCommands[harness] = CODEX_DESKTOP_COMMAND(KEY)
  assert.deepEqual(snapshot.commands, renderedCommands,
    'the rendered config block drifted from the snapshot')
  assert.equal(snapshot.onboardingInstructions, ONBOARDING_INSTRUCTIONS,
    'the shared onboarding sentence drifted from the snapshot')
  assert.deepEqual(snapshot.captions, WIZARD_CAPTIONS,
    'the rendered wizard captions drifted from the snapshot')
  assert.equal(snapshot.skillSet, SKILLS_LIST, 'the shipped set drifted from the snapshot')
  // The remaining live surfaces. Each is rendered by main.jsx, so each must be
  // pinned or it can change silently (#4820 review, cycle 9).
  assert.deepEqual(snapshot.harnessIntro, HARNESS_INTRO,
    'the rendered HARNESS_INTRO copy drifted from the snapshot')
  const steps = {}
  for (const harness of Object.keys(HARNESS_NAMES)) {
    const renderedSteps = HARNESS_STEPS(harness, KEY)
    if (Array.isArray(renderedSteps)) steps[harness] = renderedSteps
  }
  assert.deepEqual(snapshot.harnessSteps, steps,
    'the rendered HARNESS_STEPS copy drifted from the snapshot')
  assert.deepEqual(snapshot.captureInstall, HARNESS_CAPTURE_INSTALL,
    'the rendered capture-install copy drifted from the snapshot')
  assert.equal(snapshot.piCaptureInstall, PI_CAPTURE_INSTALL,
    'the rendered Pi capture-install block drifted from the snapshot')
})

// ── 2. The surface set ─────────────────────────────────────────────────────
test('#4880: every required wizard surface still renders, and the snapshot covers exactly them', () => {
  for (const id of REQUIRED_SURFACES) {
    const [harness, step] = id.split('/')
    assert.ok(wizardPromptText(harness, Number(step), KEY, 'included'),
      `${id}: this surface no longer renders a prompt — a deleted surface must fail, not vanish`)
  }
  assert.deepEqual(Object.keys(snapshot.prompts).sort(), [...REQUIRED_SURFACES].sort(),
    'the snapshot must cover exactly the required surfaces')
})

// ── 3. The onboarding delivery contract ───────────────────────────────────
test('#4365: onboarding is delivered on every live surface, as instructions', () => {
  // The reach invariant: every config-writing prompt carries it inline; the
  // two connector leaves (no installer, no skills directory) get it in the
  // workflows prompt — their only delivery surface.
  for (const harness of HARNESS_SELF_INSTALL) {
    assert.ok(wizardPromptText(harness, 1, KEY, 'included').includes(ONBOARDING_INSTRUCTIONS),
      `${harness}: the step-1 prompt must carry the onboarding instructions`)
  }
  assert.ok(wizardWorkflowsText(KEY, 'included').includes(ONBOARDING_INSTRUCTIONS),
    'the workflows prompt (the connector leaves\' only surface) must carry the instructions')
  assert.ok(ONBOARDING_INSTRUCTIONS.includes(ONBOARDING_URL),
    'the shared sentence names the served instructions document')
  assert.ok(!SKILLS_LIST.includes('onboarding'),
    'onboarding must not be a member of the shipped set')
})

test('#15763 / #16018: Step 5 starter prompts offer role and Day-1 seeding options, default to DECIDE_PROMPT, and use no em dashes', () => {
  assert.deepEqual(
    DECIDE_PROMPT_OPTIONS.map((opt) => opt.id),
    ['product', 'engineering', 'founder', 'seed'],
  )
  assert.equal(DECIDE_PROMPT_OPTIONS[0].text, DECIDE_PROMPT,
    'the default Product option must preserve the owner DECIDE_PROMPT verbatim')
  const seed = DECIDE_PROMPT_OPTIONS.find((opt) => opt.id === 'seed')
  assert.ok(seed, '#16018: Step 5 must offer a Day-1 repo seeding starter prompt')
  assert.match(seed.text, /tortoise_ingest_knowledge/,
    '#16018: the seed prompt must name the ingestion path the durable repo docs go through')
  assert.ok(DECIDE_PAYOFF_NOTE.length > 0, 'the persistent-memory payoff note must be non-empty')
  for (const opt of DECIDE_PROMPT_OPTIONS) {
    assert.ok(!opt.label.includes('—'), `Step 5 option label must not contain an em dash: ${opt.label}`)
    assert.ok(!opt.text.includes('—'), `Step 5 prompt (${opt.id}) must not contain an em dash`)
  }
  assert.ok(!DECIDE_PAYOFF_NOTE.includes('—'), 'Step 5 payoff note must not contain an em dash')
})

test('#16016: separate-key mode never emits a Key: placeholder or forces shell profile, and prompts for password manager / secret store', () => {
  // Derived, not hand-listed (#16038 review, cycle 5): a hand-list is not forced
  // to grow with a new self-install leaf, which is how the Antigravity prompt
  // shipped unpinned. A new leaf must be asserted against these properties.
  for (const harness of HARNESS_SELF_INSTALL) {
    const prompt = wizardPromptText(harness, 1, KEY, 'separate')
    assert.ok(!prompt.includes(`Key: ${KEY}`), `${harness}: separate mode must not embed the key`)
    assert.ok(!/^Key:/m.test(prompt), `${harness}: separate mode must not leave a Key: paste placeholder`)
    // #16038 review (cycle 8): ban the INSTRUCTION SHAPE, not just the nouns —
    // "Append it to your shell profile." used to pass this loop. The only
    // permitted mention of a shell profile is the prohibition itself.
    assert.equal((prompt.match(/shell profile/gi) || []).length, 1,
      `${harness}: the only shell-profile mention may be the prohibition`)
    assert.match(prompt, /Do not add the key to my shell profile/,
      `${harness}: separate mode must prohibit the shell profile explicitly`)
    assert.ok(!/export TORTOISE_API_KEY|>>\s*~\/|echo ['"]export/.test(prompt),
      `${harness}: separate mode must not hand over a profile-write command`)
    assert.ok(!/~\/\.zshrc/.test(prompt), `${harness}: separate mode must not name ~/.zshrc`)
    assert.ok(!/~\/\.bashrc/.test(prompt), `${harness}: separate mode must not name ~/.bashrc`)
    assert.match(prompt, /password manager/i, `${harness}: separate mode must reference the user's password manager / secret store`)
    assert.match(prompt, /already have access/i, `${harness}: separate mode lets the agent use the secret store directly if it already has access`)
    assert.ok(!/[–—]/.test(prompt), `${harness}: separate-mode prompt must contain no em/en dashes`)
  }
})

// #16038 review (cycle 8): the INCLUDED arm's one-step mechanism had no
// assertion at all — reverting it to add-then-install left every suite green
// because the only guard was the snapshot byte-diff, whose documented repair is
// regenerating that snapshot. Antigravity has no `${VAR}` indirection and the
// installer writes `api_key` only when it CREATES the entry, so add-then-install
// silently drops the key; this pins the one command that actually writes it.
test('#16038: Antigravity included mode creates the entry WITH the key in one step', () => {
  const prompt = wizardPromptText('antigravity', 1, KEY, 'included')
  assert.match(prompt,
    new RegExp(`tortoise install antigravity --api-key ${KEY} --scope global`),
    'the key must ride inside the installer command that creates the entry')
  // #16038 review (cycle 10): the assertions above only prove the installer is
  // CALLED somewhere. A prompt that adds the entry first and then runs the
  // installer (the silent no-op: an existing entry swallows the key) passed
  // them, and regenerating the snapshot - the documented repair for a red
  // copy snapshot - put it back green. So the line that NAMES the server must BE
  // the installer command, and there must be exactly one such line.
  const urlLines = prompt.split('\n').filter((l) => l.includes('api.premiselabs.co/mcp/'))
  assert.equal(urlLines.length, 1, 'the MCP url must be named exactly once')
  assert.match(urlLines[0], /tortoise install antigravity --api-key .* --scope global/,
    'the url line must BE the one-step installer, never a separate add-the-entry step')
  // #16038 review (cycle 11): the two assertions above still passed a single-line
  // "Add Tortoise MCP at <url> first, then run the installer" (measured) — which
  // is the same silent no-op. One step is a one-step instruction, so no ordering
  // conjunction may appear in this arm at all; if a future edit genuinely needs
  // one, that red is the review it should get.
  assert.doesNotMatch(urlLines[0], /\bthen\b/i,
    'the url line is ONE step: no "add it first, then install" sequencing on that line, ' +
    'which would create the entry first and let the installer drop the key')
  assert.match(prompt, /remove it first with tortoise install antigravity --uninstall/,
    'an existing entry keeps its form and would swallow the key, so the prompt must say to remove it')
  // #16038 review (cycle 14): "remove it first" without a re-install leaves a user
  // who already had an entry with NO entry at all, because the uninstall also
  // removes the capture hooks (measured). The sequence must close.
  assert.match(prompt, /Then re-run the install command above/,
    'the removal must be followed by the re-install, or it deletes the entry it exists to refresh')
  assert.doesNotMatch(prompt, /--uninstall --scope global/,
    'the uninstall must keep its default scope so it covers BOTH config files: removing ' +
    'only the global one leaves a project entry the installer will NOT correct (it accepts ' +
    '--scope global --api-key alongside it and writes a divergent pair, and Antigravity ' +
    'documents no precedence), so the key can be inert with nothing on screen saying so')
  assert.match(prompt, /--uninstall --dir/,
    'the uninstall resolves the project file from --dir (default: the cwd), so the copy ' +
    'must name the project folder or the remedy silently misses that entry')
  assert.ok(!/^Key:/m.test(prompt),
    'never a bare Key: line the agent pastes into a file Antigravity does not read it from')
})
