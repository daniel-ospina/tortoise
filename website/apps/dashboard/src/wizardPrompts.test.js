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
  FRICTION_REPORT_LINE,
  LOCAL_CAPTURE_NOTES,
  OAUTH_FIRST_NOTES,
  ONBOARDING_INSTRUCTIONS,
  WIZARD_CAPTIONS,
  wizardPromptText,
  wizardWorkflowsText,
  ANTIGRAVITY_CONFIG_PATH,
  ANTIGRAVITY_LOCAL_NOTE,
  ANTIGRAVITY_OAUTH_NOTE,
  WIZARD_LEDE,
  antigravityLocalSetupText,
  localCaptureSetupText,
} from './wizardPrompts.js'
import {
  CANONICAL_MCP_URL,
  HARNESS_CAPTURE_INSTALL,
  HARNESS_INTRO,
  HARNESS_NAMES,
  HARNESS_OAUTH_FIRST,
  HARNESS_SELF_INSTALL,
  HARNESS_STEPS,
  PI_CAPTURE_INSTALL,
  SKILLS_LIST,
} from './harnesses.js'

const here = dirname(fileURLToPath(import.meta.url))
const snapshot = JSON.parse(readFileSync(join(here, 'wizardPrompts.snapshot.json'), 'utf8'))

// Harnesses with a live wizard surface, DERIVED from the declaration that makes
// a harness one (`HARNESS_SELF_INSTALL`) rather than hand-listed (#16038 review,
// cycle 4): the Antigravity prompt shipped unpinned because a hand-list is not
// forced to grow with a new self-install leaf, which is the #4885 gap itself.
// Deriving keeps a DELETED prompt loud: its harness stays in the declaration, so
// `REQUIRED_SURFACES` below still reds.
const HARNESSES = [...HARNESS_SELF_INSTALL, 'codexDesktop', 'claude-desktop', 'claude-web', 'chatgpt', 'grokbot']
const KEY = 'tk_snapshot'
const ONBOARDING_URL = 'https://premiselabs.co/setup.md'

const REQUIRED_SURFACES = [
  'pi/1', 'pi/2',
  'cursor/1', 'cursor/2',
  'claude/1', 'claude/2',
  'codex/1', 'codex/2',
  'codexDesktop/1', 'codexDesktop/2',
  'hermes/1', 'hermes/2',
  'antigravity/1', 'antigravity/2',
  'claude-desktop/2', 'claude-web/2',
  'chatgpt/1', 'chatgpt/2',
  'grokbot/1', 'grokbot/2',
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
  const ORG = 'abcdef0123456789abcdef0123'
  // main.jsx:10235 renders the workflows prompt with the signed-in org id.
  assert.equal(snapshot.workflows, wizardWorkflowsText('', 'included', ORG),
    'the rendered workflows prompt drifted from the snapshot')
  assert.equal(snapshot.workflowsSeparate, wizardWorkflowsText('', 'separate', ORG),
    'the rendered separate-mode workflows prompt drifted from the snapshot')
  assert.equal(snapshot.frictionReportLine, FRICTION_REPORT_LINE,
    'the rendered friction-report cue drifted from the snapshot')
  assert.deepEqual(snapshot.oauthFirstLocalSetup,
    Object.fromEntries(HARNESS_OAUTH_FIRST.map((leaf) => [leaf, {
      included: localCaptureSetupText(leaf, KEY, 'included'),
      separate: localCaptureSetupText(leaf, KEY, 'separate'),
    }])), 'the OAuth-first local capture prompts drifted from the snapshot')
  assert.deepEqual(snapshot.oauthFirstNotes,
    { oauth: OAUTH_FIRST_NOTES, local: LOCAL_CAPTURE_NOTES },
    'the OAuth-first notes drifted from the snapshot')
  assert.deepEqual(snapshot.oauthOrganizationCheck,
    Object.fromEntries([...HARNESS_OAUTH_FIRST, 'claude-desktop', 'claude-web', 'chatgpt', 'grokbot'].map((leaf) => [
      leaf, wizardPromptText(leaf, 2, KEY, 'included', ORG),
    ])), 'the signed-in Organization check drifted from the snapshot')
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
  // #16016: the optional Antigravity local lane, both modes, and the notes and
  // ledes the connect step renders. `separate` is rendered WITH a key so the pin
  // proves the mode ignores it.
  assert.deepEqual(snapshot.antigravityLocalSetup, {
    included: antigravityLocalSetupText(KEY, 'included'),
    separate: antigravityLocalSetupText(KEY, 'separate'),
  }, 'the optional Antigravity local prompt drifted from the snapshot')
  // The ordinary prompts above cover the manual confirmation fallback.
  assert.deepEqual(snapshot.antigravityOrganizationCheck, {
    included: wizardPromptText('antigravity', 2, KEY, 'included', ORG),
    separate: wizardPromptText('antigravity', 2, KEY, 'separate', ORG),
  }, 'the signed-in Organization check drifted from the snapshot')
  assert.deepEqual(snapshot.antigravityNotes,
    { oauth: ANTIGRAVITY_OAUTH_NOTE, local: ANTIGRAVITY_LOCAL_NOTE },
    'the Antigravity notes drifted from the snapshot')
  assert.deepEqual(snapshot.wizardLede, WIZARD_LEDE,
    'the connect-step lede copy drifted from the snapshot')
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
test('#4365 / #17423: onboarding points local harnesses at setup.md and omits it from cloud connectors', () => {
  // Every local config-writing prompt points at the canonical setup guide URL
  // without the legacy "(do not install them as a skill)" phrasing.
  for (const harness of HARNESS_SELF_INSTALL) {
    assert.ok(wizardPromptText(harness, 1, KEY, 'included').includes(ONBOARDING_INSTRUCTIONS),
      `${harness}: the step-1 prompt must carry the setup guide link`)
  }
  assert.ok(ONBOARDING_INSTRUCTIONS.includes(ONBOARDING_URL),
    'the shared sentence names the canonical setup guide')
  assert.ok(!ONBOARDING_INSTRUCTIONS.toLowerCase().includes('do not install them as a skill'),
    'setup.md is a docs page, so the legacy skill-refusal clause is removed')
  // Cloud connectors (ChatGPT, Grok Bot, Claude Web/Desktop) have no local CLI
  // setup step, so they omit the setup-guide pointer and keep workflows + verify.
  for (const body of [
    wizardPromptText('chatgpt', 1, KEY, 'included'),
    wizardPromptText('grokbot', 1, KEY, 'included'),
    wizardWorkflowsText(KEY, 'included'),
  ]) {
    assert.ok(!body.includes(ONBOARDING_INSTRUCTIONS),
      'cloud-connector prompt must omit the CLI setup guide pointer')
    assert.ok(!body.includes(ONBOARDING_URL),
      'cloud-connector prompt must omit the setup.md URL')
    assert.ok(!body.toLowerCase().includes('do not install them as a skill'),
      'cloud-connector prompt must omit the legacy skill-refusal clause')
  }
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
  assert.match(seed.text, /tortoise_ingest/,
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
    // #16016 (owner decision 2026-12-13): an OAuth-FIRST leaf's hosted step-1
    // prompt is key-free by construction, so its key-bearing prompt is the
    // OPTIONAL local one. The case MOVES there (it is re-asserted, all ten
    // properties, on `antigravityLocalSetupText(KEY, 'separate')` in the #16016
    // test below) rather than being deleted: deleting it would leave the
    // password-manager decisions unpinned for this leaf.
    if (HARNESS_OAUTH_FIRST.includes(harness)) continue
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

// #16038 review (cycle 8) → #16016 relocation (owner decision 2026-12-13).
// The guard's POPULATION moved; its point did not. #16038 pinned the ONE command
// that persists Antigravity's key, because an "add the entry, then install"
// sequence let an existing entry swallow the key silently
// (`install_mcp_entry`'s "left unchanged" early return; measured both
// directions). #16016 makes the hosted entry credential-free, so the key now
// exists ONLY for the optional local lane — and the way it can be lost changed:
// handing `--api-key` to `tortoise install antigravity` writes a static token
// into an entry it CREATES, quietly replacing the working OAuth connection. So
// all nine assertions live on the local prompt, re-expressed: the key rides in
// the credential writer (`tortoise init --api-key … --global`), never in the
// MCP-entry writer, and nothing is written "first, then" patched.
test('#16038/#16016: Antigravity persists the key in one step, and the MCP entry stays on OAuth', () => {
  const prompt = antigravityLocalSetupText(KEY, 'included')
  const keyLines = prompt.split('\n').filter((line) => line.includes(KEY))
  assert.equal(keyLines.length, 1,
    'the key must appear on exactly one line — a second copy is another place to leak it')
  assert.match(keyLines[0], new RegExp(`tortoise init --api-key ${KEY} --global`),
    'the key rides in the credential writer, which stores it (0600) for the CLI and hooks')
  assert.ok(prompt.indexOf('stop and ask me') >= 0 && prompt.indexOf('stop and ask me') < prompt.indexOf('tortoise init'))
  // The MCP-entry writer must never receive the key: it is the ONE command that
  // can put a static token into the entry, and the entry has to stay OAuth.
  assert.doesNotMatch(prompt, /tortoise install antigravity[^\n]*--api-key/,
    'the MCP-entry writer must not take the key — an entry it creates would carry a static token')
  const installLines = prompt.split('\n').filter((line) => line.includes('tortoise install antigravity'))
  assert.equal(installLines.length, 1, 'one hooks-install line, and it is the hooks-only form')
  assert.match(installLines[0], /--scope global/,
    'the hooks are global, so the lane does not write a project-level entry')
  assert.match(installLines[0], /leaves it on OAuth/,
    'the copy must say what the install does to the existing entry')
  assert.ok(!/^Key:/m.test(prompt),
    'never a bare Key: line the agent pastes into a file Antigravity does not read it from')
  assert.ok(!/[–—]/.test(prompt), 'the local prompt must contain no em/en dashes')
})

// #16016: the core outcome, as a RENDERED string. Both key modes and both key
// values, because the property is "key-free by construction": whatever the
// caller passes, the hosted prompt cannot carry it.
test('#16016: the hosted Antigravity prompt is OAuth-first and carries no key', () => {
  for (const mode of ['included', 'separate']) {
    for (const key of [KEY, '']) {
      const prompt = wizardPromptText('antigravity', 1, key, mode)
      assert.ok(!prompt.includes(KEY),
        `${mode}: the hosted prompt must never embed a key`)
      assert.doesNotMatch(prompt, /^Key:/m, `${mode}: never a paste placeholder`)
      assert.doesNotMatch(prompt, /--api-key/, `${mode}: no key argument on the hosted path`)
      // Decision 1A (2026-12-18): OAuth-FIRST Tier 1 installs skills keyless,
      // while CLI and capture hooks stay in Tier 2 (Optional: Automatic session capture).
      assert.doesNotMatch(prompt, /uv tool install/, `${mode}: no CLI install on hosted path`)
      assert.doesNotMatch(prompt, /tortoise install antigravity/, `${mode}: no hook installer run on hosted path`)
      assert.match(prompt, /install the Tortoise skills/i, `${mode}: Tier 1 includes OS-neutral skills per Decision 1A`)
      assert.ok(prompt.includes(FRICTION_REPORT_LINE), `${mode}: carries ask-first friction reporting cue`)
      // The entry itself: named once, credential-free, at the canonical URL.
      assert.ok(prompt.includes(ANTIGRAVITY_CONFIG_PATH),
        `${mode}: the prompt names the global config file`)
      const urlLines = prompt.split('\n').filter((line) => line.includes(CANONICAL_MCP_URL))
      assert.equal(urlLines.length, 1, `${mode}: the MCP url must be named exactly once`)
      assert.match(urlLines[0], new RegExp(`"url": "${CANONICAL_MCP_URL.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}"`),
        `${mode}: the entry carries the canonical url and no headers block`)
      // The entry itself must carry no headers block. (An earlier revision wrote a
      // ternary whose two branches were the SAME regex — dead code in a mutation
      // guard; the assertion below is what it evaluated to.)
      assert.doesNotMatch(prompt, /"headers"/,
        `${mode}: the entry itself must not carry a headers block`)
      // The OAuth handshake, honestly: sign-in, org choice, Authorize, and the
      // code paste Antigravity's own docs document. Never "one redirect".
      assert.match(prompt, /OAuth/, `${mode}: it says OAuth`)
      assert.match(prompt, /authorization code/i, `${mode}: the code-paste step stays honest`)
      assert.doesNotMatch(prompt, /one redirect|single redirect|no code to paste/i,
        `${mode}: must not promise a single redirect; the paste is Antigravity's own step`)
      // An existing hosted entry must lose its static credential, or that
      // entry keeps sending a token while the note says no key is stored. This is
      // the one surviving #16038 "remedy" property (the other three described a
      // refresh path this design removes).
      assert.match(prompt, /remove only the Authorization header/i,
        `${mode}: the prompt must say what to do with an existing keyed entry`)
      assert.match(prompt, /name collision[^.\n]*stop without editing/i, `${mode}: preserve an unknown server`)
      assert.match(prompt, /project.*[.]agents[/]mcp_config[.]json.*stop without editing/)
      // And the local lane is scoped OUT, so the served doc's capture section
      // cannot pull an MCP-only user into an install.
      assert.match(prompt, /skip the capture setup/i,
        `${mode}: the prompt tells the agent to skip the served doc's capture install`)
      assert.ok(!/[–—]/.test(prompt), `${mode}: the OAuth prompt must contain no em/en dashes`)
    }
  }
  // The two modes render IDENTICALLY: the mode is not an input to this prompt.
  assert.equal(wizardPromptText('antigravity', 1, KEY, 'included'),
    wizardPromptText('antigravity', 1, '', 'separate'),
    'the hosted prompt must not vary with the key mode')
})

test('#16016: the optional Antigravity local lane is separate, and only it carries a key', () => {
  const included = antigravityLocalSetupText(KEY, 'included')
  const separate = antigravityLocalSetupText(KEY, 'separate')
  assert.ok(included.includes(KEY))
  assert.ok(!separate.includes(KEY), 'separate mode must ignore a key handed to it')
  for (const prompt of [included, separate]) {
    assert.ok(prompt.includes('TORTOISE_API_URL must be unset or exactly ' + new URL(CANONICAL_MCP_URL).origin))
    assert.match(prompt, /uv tool install tortoise-graph/, 'the CLI is installed here, not on the hosted path')
    const installer = prompt.split('\n').filter(line => line.includes('tortoise install antigravity'))
    assert.equal(installer.length, 1, 'install the capture hooks in either key mode')
    assert.match(installer[0], /tortoise install antigravity --scope global\b/)
    assert.doesNotMatch(installer[0], /--api-key\b/, 'keep the hosted entry on OAuth')
    assert.match(prompt, /TORTOISE_CAPTURE/, 'the capture opt-in is named')
    const restart = 'Restart Antigravity (or start a new conversation).'
    assert.deepEqual(prompt.slice(prompt.indexOf(restart)).split('\n').filter(line => line.trim()),
      [restart, 'Docs: https://premiselabs.co/tortoise/docs'],
      'the restart ends the actions in either mode, including on the same line')
  }
  const iCli = included.indexOf('uv tool install tortoise-graph')
  const iInit = included.indexOf('tortoise init --api-key')
  const iHooks = included.indexOf('tortoise install antigravity --scope global')
  const iRestart = included.indexOf('Restart Antigravity (or start a new conversation).')
  assert.ok(iCli > -1 && iInit > -1 && iHooks > -1 && iRestart > -1,
    'every local-setup step renders')
  assert.ok(iCli < iInit, 'install the CLI before storing a credential for it')
  assert.ok(iCli < iHooks, 'install the CLI before the hooks that shell out to it')
  assert.ok(iHooks < iRestart, 'install hooks before restarting the harness')
  // The TEN properties the #16016 loop used to assert on the hosted prompt now
  // hold on the local one (see the loop above, which skips OAuth-FIRST leaves).
  assert.ok(!/^Key:/m.test(separate), 'never a paste placeholder')
  assert.equal((separate.match(/shell profile/gi) || []).length, 1,
    'the only shell-profile mention may be the prohibition')
  assert.match(separate, /Do not add the key to my shell profile/)
  assert.ok(!/export TORTOISE_API_KEY|>>\s*~\/|echo ['"]export/.test(separate),
    'no profile-write command')
  assert.ok(!/~\/\.zshrc/.test(separate), 'no ~/.zshrc')
  assert.ok(!/~\/\.bashrc/.test(separate), 'no ~/.bashrc')
  assert.match(separate, /password manager/i)
  assert.match(separate, /already have access/i)
  assert.ok(!/[–—]/.test(separate), 'no em/en dashes')
  // The two user-facing notes carry the facts the prompts rely on.
  assert.match(ANTIGRAVITY_OAUTH_NOTE, /no API key is created or stored/)
  assert.match(ANTIGRAVITY_OAUTH_NOTE, /Authenticate/)
  assert.match(ANTIGRAVITY_OAUTH_NOTE, /authorization code/)
  assert.match(ANTIGRAVITY_LOCAL_NOTE, /Off by default/)
  assert.match(ANTIGRAVITY_LOCAL_NOTE, /needs a Tortoise API key/)
  for (const copy of [ANTIGRAVITY_OAUTH_NOTE, ANTIGRAVITY_LOCAL_NOTE]) {
    assert.ok(!/[–—]/.test(copy), 'notes must contain no em/en dashes')
  }
})

// #16016 (cycle-1 review finding): a keyless page may say "no key", but
// Antigravity is not a connector. Two sentences exist so the wrong one cannot be
// chosen for it, and this pins the one the owner's decision forbids.
test('#16778/#16779/#16780: every OAuth-FIRST leaf is key-free in Tier 1, verifies org in Step 2, and guards separate mode in Tier 2', () => {
  const org = 'abcdef0123456789abcdef0123'
  for (const leaf of HARNESS_OAUTH_FIRST) {
    // Tier 1: key-free by construction, OS-neutral skills, friction-report cue, no em/en dashes.
    const inc = wizardPromptText(leaf, 1, KEY, 'included')
    const sep = wizardPromptText(leaf, 1, '', 'separate')
    assert.equal(inc, sep, `${leaf}: Tier 1 OAuth prompt must not vary with key or mode`)
    assert.ok(!inc.includes(KEY), `${leaf}: Tier 1 prompt must never embed an API key`)
    assert.doesNotMatch(inc, /^Key:/m, `${leaf}: Tier 1 must never emit a Key: placeholder`)
    assert.ok(inc.includes(CANONICAL_MCP_URL), `${leaf}: Tier 1 names canonical /mcp URL`)
    assert.ok(inc.includes(FRICTION_REPORT_LINE), `${leaf}: Tier 1 includes friction report cue`)
    assert.ok(!/[–—]/.test(inc), `${leaf}: Tier 1 prompt contains no em/en dashes`)
    // Step 2: verifies exact Organization before health check / first memory.
    const verify = wizardPromptText(leaf, 2, KEY, 'included', org)
    assert.match(verify, /tortoise_read_tool\(name="graph_overview", arguments=\{"section": "graphs"\}\)/, `${leaf}: Step 2 confirms org`)
    assert.match(verify, new RegExp(`org_${org}`), `${leaf}: Step 2 checks exact orgId`)
    // Tier 2: optional local capture honors separate-key mode & carries no em/en dashes.
    const localInc = localCaptureSetupText(leaf, KEY, 'included')
    const localSep = localCaptureSetupText(leaf, KEY, 'separate')
    assert.ok(localInc.includes(KEY), `${leaf}: local included carries key`)
    assert.ok(!localSep.includes(KEY), `${leaf}: local separate ignores key`)
    assert.match(localSep, /Do not add the key to my shell profile/, `${leaf}: local separate prohibits shell profile`)
    assert.ok(!/[–—]/.test(localInc) && !/[–—]/.test(localSep), `${leaf}: local prompts have no em/en dashes`)
    // Notes: non-empty, no em/en dashes.
    assert.ok(OAUTH_FIRST_NOTES[leaf]?.length > 0 && !/[–—]/.test(OAUTH_FIRST_NOTES[leaf]), `${leaf}: OAuth note clean`)
    assert.ok(LOCAL_CAPTURE_NOTES[leaf]?.length > 0 && !/[–—]/.test(LOCAL_CAPTURE_NOTES[leaf]), `${leaf}: local note clean`)
  }
})

test('#16016: the connect-step lede never calls Antigravity a connector', () => {
  assert.match(WIZARD_LEDE.oauthConnector, /the connector signs in to Tortoise/,
    'the connector sentence is kept verbatim for the unconditionally key-less leaves')
  assert.doesNotMatch(WIZARD_LEDE.oauthFirst, /connector/i,
    'the OAuth-FIRST sentence must not call the leaf a connector (owner decision 2026-12-13)')
  assert.match(WIZARD_LEDE.oauthFirst, /no API key/i,
    'it still carries the fact that matters to a new user')
  assert.ok(!/[–—]/.test(WIZARD_LEDE.oauthFirst), 'the new sentence uses no em dash')
})

test('verifyWithOrgPrompt without orgId does not repeat "stop without writing"', () => {
  const text = wizardPromptText('claude', 2, KEY, 'included')
  assert.doesNotMatch(text, /stop without writing\.\s*stop without writing/i)
  assert.match(text, /before writing anything, ask me to confirm/i)
})
