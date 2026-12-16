// captureStatus.test.js — run with node --test (Node 20+, zero deps: the
// derivation is pure, no jsdom/React needed) (#1728 Slice 3, Tasks 16-17).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  CAPTURE_ACTION_START,
  CAPTURE_ACTION_START_BOTH,
  CAPTURE_ACTION_START_REPO,
  CAPTURE_ACTION_START_REPOS,
  CAPTURE_ACTION_STOP,
  CAPTURE_ACTION_STOP_BOTH,
  CAPTURE_ACTION_STOP_REPO,
  CAPTURE_ACTION_STOP_REPOS,
  CAPTURE_STATES,
  captureActionForHarness,
  captureActionLabel,
  captureClaimForHarness,
  captureCopySentence,
  captureRecordCommand,
  captureErrorForHarness,
  captureScopeForHarness,
  captureScopeLabelForHarness,
  captureStatusForHarness,
  captureStatusLabelForHarness,
  harnessConnectionEvidence,
  lastErrorForHarness,
} from './captureStatus.js'
import { HARNESS_CAPTURE_SCOPE_LABEL, HARNESS_CAPTURE_SUPPORT } from './harnesses.js'

test('canonical 4-state vocabulary is off → install-pending → waiting → active', () => {
  assert.deepEqual(CAPTURE_STATES, ['off', 'install-pending', 'waiting', 'active'])
})

test('recording off-switch ⇒ every harness reads off, even with probe + receipt', () => {
  const st = { session_recording: false, install_probe_claude: 't', session_capture_receipt_claude: 't' }
  assert.equal(captureStatusForHarness(st, 'claude'), 'off')
})

test('recording on, no probe ⇒ install-pending (the derivation; the row\'s render is proved in captureRowsDom.test.jsx)', () => {
  const st = { session_recording: true }
  assert.equal(captureStatusForHarness(st, 'claude'), 'install-pending')
})

test('probe seen, no receipt ⇒ waiting (waiting shown only after a probe)', () => {
  const st = { session_recording: true, install_probe_claude: '2026-08-25T00:00:00Z' }
  assert.equal(captureStatusForHarness(st, 'claude'), 'waiting')
})

test('receipt observed ⇒ active (receipt authoritative over probe)', () => {
  const st = {
    session_recording: true,
    install_probe_claude: '2026-08-25T00:00:00Z',
    session_capture_receipt_claude: '2026-08-25T01:00:00Z',
  }
  assert.equal(captureStatusForHarness(st, 'claude'), 'active')
})

test('test_reenable_with_receipt_active — re-enable resolves receipt-authoritative', () => {
  // decline (consent cleared) then re-enable: probe + receipt survive the
  // decline (never cleared), so the harness is ACTIVE immediately — no
  // regression to install-pending.
  const declined = {
    session_recording: false,
    install_probe_pi: '2026-08-25T00:00:00Z',
    session_capture_receipt_pi: '2026-08-25T01:00:00Z',
  }
  assert.equal(captureStatusForHarness(declined, 'pi'), 'off')
  const reenabled = { ...declined, session_recording: true }
  assert.equal(captureStatusForHarness(reenabled, 'pi'), 'active')
  // probe only ⇒ waiting after re-enable; neither ⇒ install-pending
  assert.equal(captureStatusForHarness({ session_recording: true, install_probe_pi: 't' }, 'pi'), 'waiting')
  assert.equal(captureStatusForHarness({ session_recording: true }, 'pi'), 'install-pending')
})

test('per-harness status is isolated (claude receipt does not activate pi)', () => {
  const st = { session_recording: true, session_capture_receipt_claude: 't' }
  assert.equal(captureStatusForHarness(st, 'claude'), 'active')
  assert.equal(captureStatusForHarness(st, 'pi'), 'install-pending')
})

test('last-error sub-line reads the REGISTERED per-harness key, not client state', () => {
  const st = { session_capture_last_error_claude: 'provider 503', session_capture_last_error_pi: null }
  assert.equal(lastErrorForHarness(st, 'claude'), 'provider 503')
  assert.equal(lastErrorForHarness(st, 'pi'), null)
  assert.equal(lastErrorForHarness(null, 'claude'), null)
})

// ── #3428/#2937 (lane B3, option (a)): the success screen's capture CLAIM ──
// The property that matters for the lane's exit evidence is NEGATIVE: no
// harness may print the present-tense sentence without a server-observed
// receipt. It is asserted here as a VALUE because main.jsx has no React
// runtime harness in this repo — the source-text tripwire can prove a sentence
// is present, not that it is true for the harness rendering it.

test('#3428: the capture claim is present-tense ONLY on an observed receipt', () => {
  const withReceipt = { session_recording: true, session_capture_receipt_claude: '2026-09-16T00:00:00Z' }
  assert.equal(captureClaimForHarness(withReceipt, 'claude'), 'present')
  // a PROBE (install confirmed server-side) may print the future-tense claim…
  assert.equal(captureClaimForHarness({ session_recording: true, install_probe_claude: 't' }, 'claude'), 'future')
  // …but NOTHING observed is 'install-pending' (#3782), never a promise
  assert.equal(captureClaimForHarness({ session_recording: true }, 'claude'), 'install-pending')
  // a receipt for a DIFFERENT harness must not leak the tense across harnesses
  assert.equal(captureClaimForHarness({ session_recording: true, session_capture_receipt_cursor: 't' }, 'claude'), 'install-pending')
})

// ── #3782: the collapse that made the success screen promise an unobserved ──
// capture. The deployed screen printed "Tortoise will capture your agent's
// sessions." for a projection where BOTH `install_probe_claude` and
// `session_capture_receipt_claude` were null, while the SAME deployment's
// Settings page said Claude Code was "not installed yet" (the wording #5450
// corrected — the server had observed nothing, which is not "not installed").
// `captureStatusForHarness` already computed the truthful `install-pending`;
// `captureClaimForHarness` collapsed it (and `waiting`) into `'future'`, so
// "nothing observed" and "install detected, capture pending" printed the
// identical promise. This test EXECUTES the real function over the three states
// the issue measured, so a source-text scan cannot pass it vacuously.
//
// NAMED MUTATION that reinstates the defect — must RED this test:
//   CLAIM_INSTALL_PENDING_AS_FUTURE
//   In `captureClaimForHarness`, replace
//     `if (status === 'install-pending') return 'install-pending'`
//   with the old catch-all `return 'future'` (re-collapsing the honest state
//   into the promise). Verified RED before this change was committed; reverting
//   the line restores GREEN.
test('#3782: an UNOBSERVED harness resolves to install-pending, not a future promise', () => {
  // (1) a receipt WAS observed → the present-tense sentence is truthful
  assert.equal(
    captureClaimForHarness({ session_recording: true, session_capture_receipt_claude: '2026-09-17T00:00:00Z' }, 'claude'),
    'present',
    'an observed receipt yields the present-tense sentence')
  // (2) the EXACT live state from #3782: recording on, probe null, receipt null
  //     → the honest pending state the rows render as `No sessions yet`
  assert.equal(
    captureClaimForHarness({ session_recording: true, install_probe_claude: null, session_capture_receipt_claude: null }, 'claude'),
    'install-pending',
    'nothing observed must NOT be reported as a future capture (#3782)')
  // (3) no capture install path at all (capability false) → no sentence
  assert.equal(
    captureClaimForHarness({ session_recording: true, install_probe_claude: 't' }, 'claude-desktop'),
    'none',
    'a harness with no install path prints no capture sentence')
})

test('#3428: an unknown projection prints NO capture sentence (fail-honest)', () => {
  // Absent/null state is the pre-load case: we know nothing about recording, so
  // the honest output is silence — never the present-tense claim, and not the
  // future-tense one either (that would assert a capability we have not read).
  assert.equal(captureClaimForHarness(null, 'claude'), 'none')
  assert.equal(captureClaimForHarness(undefined, 'claude'), 'none')
  assert.equal(captureClaimForHarness({}, 'claude'), 'none')
})

test('#3428: a harness with no capture install path prints NO capture sentence', () => {
  // HARNESS_CAPTURE_SUPPORT false (the backfill-only leaves, the cloud-hosted
  // surfaces) ⇒ 'none' EVEN with a stray receipt: capability decides whether any
  // capture sentence may be printed at all.
  // #3818: codex LEFT this loop — it now has a capture seam
  // (tortoise/codex-hooks/session-end.sh).  #3819: cursor LEFT it too
  // (tortoise/cursor-hooks/session-end.sh).  Both are asserted as
  // capture-capable in their own tests below.  They are NOT members of this
  // 'none' set any more.
  for (const h of ['claude-desktop', 'claude-web', 'chatgpt']) {
    assert.equal(
      captureClaimForHarness({ session_recording: true, [`session_capture_receipt_${h}`]: 't' }, h),
      'none', `${h} must print no capture sentence`)
  }
  // ⛔ #14918 review cycle 19: 'codexDesktop' LEFT this set, the same way `codex`
  // (#3818) and `cursor` (#3819) left it above — it is no longer "a UI-only leaf
  // with no capability entry". This PR's `HARNESS_RECORDER` declares it recordable
  // (`codexDesktop: 'codex'`), and `captureStatusForHarness` ALREADY returned
  // `install-pending` for it; only `HARNESS_CAPTURE_SUPPORT` was missing the entry,
  // so the claim gate returned 'none' in every state and the done screen printed no
  // capture sentence for a leaf whose product installs a recorder. Support is now
  // DERIVED from the codex seam, so the sentence is the honest "nothing observed
  // yet" — the same line every other recorder leaf gets.
  // ⛔ NEVER call these with a chooser LEAF in production: `harness` is a SEAM and
  // the state keys are built from it (`session_capture_receipt_${harness}`), while
  // the server writes only its registered capture values (no `codexDesktop`). This
  // assertion pins the DERIVATION given a leaf, which is why 'install-pending' is
  // the right answer here and a permanent false negative if a caller ever does it —
  // `main.jsx` resolves the leaf through `HARNESS_RECORDER` first, pinned in
  // `captureExtractTripwire.test.js` (#14918 c20/c21).
  assert.equal(captureClaimForHarness({ session_recording: true }, 'codexDesktop'),
    'install-pending',
    'codexDesktop is recordable (HARNESS_RECORDER) — it gets the honest '
    + 'install-pending line, not silence')
})

test('#3818: codex is capture-capable — the tense follows the RECEIPT, never the flag alone', () => {
  // #3818 wired tortoise/codex-hooks/session-end.sh into HARNESS_CAPTURE_SEAM,
  // so HARNESS_CAPTURE_SUPPORT.codex derives true and codex joins the
  // claude/pi class: it MAY print a capture sentence. The #3428/#3782 invariant
  // is unchanged on BOTH sides of that flag — capability is a PRECONDITION,
  // never a claim, so with NOTHING observed codex can not reach the
  // present-tense sentence, and only an observed receipt unlocks it.
  //
  // boundary (capability true, no receipt): NO present-tense claim
  assert.equal(
    captureClaimForHarness({ session_recording: true }, 'codex'),
    'install-pending',
    'codex with no receipt must NOT claim a present-tense capture (#3428/#3782)')
  // an observed probe states the future — still not the present tense
  assert.equal(captureClaimForHarness({ session_recording: true, install_probe_codex: 't' }, 'codex'), 'future')
  // a receipt for a DIFFERENT harness must not leak the tense across harnesses
  assert.equal(
    captureClaimForHarness({ session_recording: true, session_capture_receipt_claude: 't' }, 'codex'),
    'install-pending')
  // an observed codex receipt is what unlocks the present-tense sentence
  assert.equal(
    captureClaimForHarness({ session_recording: true, session_capture_receipt_codex: '2026-09-17T00:00:00Z' }, 'codex'),
    'present')
})

test('#3428: the recording off-switch silences the claim entirely', () => {
  const off = { session_recording: false, session_capture_receipt_claude: 't' }
  assert.equal(captureClaimForHarness(off, 'claude'), 'none')
})

test('#3819: cursor is capture-capable — the tense follows the RECEIPT, never the flag alone', () => {
  // #3819 wired tortoise/cursor-hooks/session-end.sh into HARNESS_CAPTURE_SEAM,
  // so HARNESS_CAPTURE_SUPPORT.cursor derives true and cursor joins the
  // claude/pi/codex class: it MAY print a capture sentence. The #3428/#3782
  // invariant is unchanged on BOTH sides of that flag — capability is a
  // PRECONDITION, never a claim, so with NOTHING observed cursor can not reach
  // the present-tense sentence, and only an observed receipt unlocks it.
  //
  // boundary (capability true, no receipt): NO present-tense claim
  assert.equal(
    captureClaimForHarness({ session_recording: true }, 'cursor'),
    'install-pending',
    'cursor with no receipt must NOT claim a present-tense capture (#3428/#3782)')
  // an observed probe states the future — still not the present tense
  assert.equal(captureClaimForHarness({ session_recording: true, install_probe_cursor: 't' }, 'cursor'), 'future')
  // a receipt for a DIFFERENT harness must not leak the tense across harnesses
  assert.equal(
    captureClaimForHarness({ session_recording: true, session_capture_receipt_codex: 't' }, 'cursor'),
    'install-pending')
  // an observed cursor receipt is what unlocks the present-tense sentence
  assert.equal(
    captureClaimForHarness({ session_recording: true, session_capture_receipt_cursor: '2026-09-18T00:00:00Z' }, 'cursor'),
    'present')
})

test('#3428: a receipt-less Pi stays install-pending / future, never present', () => {
  // Pi's capability flag is true and its capture seam is implemented (#3575 was
  // resolved by the in-repo seam), so the tense follows the RECEIPT: with no
  // receipt the honest projections are 'install-pending' (#3782) and, once a
  // probe arrives, 'future' — never the present-tense sentence. The
  // receipt-bearing case (Pi DOES reach 'present') is asserted in the next test.
  assert.equal(captureClaimForHarness({ session_recording: true }, 'pi'), 'install-pending')
  assert.equal(captureClaimForHarness({ session_recording: true, install_probe_pi: 't' }, 'pi'), 'future')
})

test('#3428: GIVEN capture capability, the tense follows the RECEIPT', () => {
  // `HARNESS_CAPTURE_SUPPORT` is a HARD PRECONDITION —
  // `if (!HARNESS_CAPTURE_SUPPORT[harness]) return 'none'` runs BEFORE the
  // receipt read — so flipping Pi's flag makes these assertions fail: the test
  // requires the flag to stay true (the receipt-less-'none' case is pinned by
  // the loops above, e.g. cursor with a receipt).
  // A receipt-less Pi must read 'install-pending' (#3782 — never 'present',
  // never a promise) whichever way the flag or the seam moves, so the screen
  // cannot start claiming an unobserved capture. Both sides of that boundary
  // are asserted here — the receipt-less case and the receipt-bearing one — so
  // neither can be described without the other being pinned.
  assert.equal(captureClaimForHarness({ session_recording: true }, 'pi'), 'install-pending')
  assert.equal(captureClaimForHarness({ session_recording: true, session_capture_receipt_pi: 't' }, 'pi'), 'present')
})

// ── #3700: the per-harness RECEIPT and PROBE attribute the harness to the ──
// AGENT, never to the server. `session_capture_receipt_<harness>` names the
// harness the CALLER declared (`body.harness` on a fresh session — an
// authenticated agent self-report — or the Session's stored harness on a
// re-capture when it has one, and the current caller's declaration when it does
// not), and `install_probe_<h>` names the harness on the probe POST. No
// credential→harness binding exists for tt_/tk_ keys, so the server OBSERVES the
// capture / install signal and not the harness.
//
// ⛔ #14907 stage 4 DELETED the per-row attribution fragment that used to
// disclose that (`HARNESS_ATTRIBUTION` + `harnessAttributionForHarness`), and
// this file moved with it: the row is now a plain state word plus ONE real
// ACTION (`tortoise record on|off --harness <h>`), and an action that names the
// machine it acts on supersedes a caveat that only disclaimed an attribution.
// What survives here is the property that made the fragment necessary in the
// first place — the state WORDS stay plain, so the derivation never upgrades a
// caller-declared fact into a server claim.
test('#3700: the state words stay PLAIN — no harness attribution is baked into one', () => {
  const st = {
    session_recording: true,
    session_capture_receipt_claude: '2026-09-23T00:00:00Z',
    install_probe_pi: '2026-09-23T00:00:00Z',
  }

  // (1) the state VOCABULARY is unchanged — this is the API the derivation
  //     and its renders read.
  assert.equal(captureStatusForHarness(st, 'claude'), 'active')
  assert.equal(captureStatusForHarness(st, 'pi'), 'waiting')

  // (2) the state WORDS are plain, and #14907 replaced the jargon with the
  //     owner's words: `Recording` / `No sessions yet` / `Off`. Baking a
  //     harness note into a label is what once read as though the STATE were
  //     agent-reported, so a label carrying one must fail here.
  assert.equal(captureStatusLabelForHarness(st, 'claude'), 'Recording')
  assert.equal(captureStatusLabelForHarness(st, 'pi'), 'No sessions yet')
  for (const h of ['claude', 'pi', 'cursor']) {
    const word = captureStatusLabelForHarness(st, h)
    assert.ok(!/harness reported by your agent/i.test(word),
      'the attribution must not be baked into a state word')
  }
  // The banned pre-#14907 wordings cannot come back through the table: every
  // state, rendered, over one literal list of the four canonical states.
  const everyWord = [
    { session_recording: false },                                   // off
    { session_recording: true },                                    // install-pending
    { session_recording: true, install_probe_claude: 't' },         // waiting
    { session_recording: true, session_capture_receipt_claude: 't' },  // active
  ].map((state) => captureStatusLabelForHarness(state, 'claude')).join(' | ')
  assert.ok(!/not yet observed|waiting for first capture/i.test(everyWord),
    `the owner-banned wordings are gone from every state: ${everyWord}`)

  // (3) the ONE ACTION a row offers, derived from the same status. `null` is a
  //     real answer: `off` is the Organization switch (a local recorder verb
  //     cannot turn it back on) and an unsupported harness has no recorder.
  assert.equal(captureActionForHarness(st, 'claude'), 'off', 'a recording row offers stop')
  assert.equal(captureActionForHarness(st, 'pi'), 'on', 'an unobserved row offers start')
  assert.equal(captureActionForHarness({ session_recording: true }, 'claude'), 'on',
    'install-pending offers start (record on is idempotent, so it is never wrong)')
  assert.equal(captureActionForHarness({ session_recording: false }, 'claude'), null,
    'the Organization switch is off — no local action can change that')
  assert.equal(HARNESS_CAPTURE_SUPPORT['claude-web'], false)
  assert.equal(captureActionForHarness(st, 'claude-web'), null,
    'no recorder → no action, never an instruction that cannot work')

  // (4) the COPIED sentence carries the command the CLI actually has. The stop
  //     sentence is the spec's, verbatim, including the MCP clause that
  //     `tortoise record off` keeps (#14907: "Leave the MCP connection in
  //     place"). The start sentence mirrors it without a clause that would be
  //     false in that direction (nothing is being left in place).
  assert.equal(captureCopySentence('claude', 'off'),
    'Stop recording Tortoise sessions on this machine: run '
    + '`tortoise record off --harness claude`. Leave the MCP connection in place.')
  assert.equal(captureCopySentence('claude', 'on'),
    'Start recording Tortoise sessions on this machine: run '
    + '`tortoise record on --harness claude`.')
  assert.equal(captureRecordCommand('pi', 'on'), 'tortoise record on --harness pi')
  // The visible sentence and the copied one are the SAME words up to the
  // command — one derivation, so a button cannot copy something else.
  assert.ok(captureCopySentence('codex', 'off').startsWith(CAPTURE_ACTION_STOP.slice(0, -1) + ':'))
  assert.ok(captureCopySentence('codex', 'on').startsWith(CAPTURE_ACTION_START.slice(0, -1) + ':'))

  // (5) the sibling FAILURE sub-line reads a key whose harness is a CALLER
  //     declaration — the REST capture resolves it
  //     `stored or claimed`, the MCP capture records the request's own harness
  //     (#4898). It renders inside a `role="alert"` live region, so it carries
  //     the failure ALONE and must be null (not an empty string) when there is
  //     no error, since the caller uses it as its own render guard.
  const errState = { ...st, session_capture_last_error_claude: 'timed out' }
  assert.equal(captureErrorForHarness(errState, 'claude'), 'Last attempt — timed out')
  assert.ok(!/harness reported by your agent/i.test(
    captureErrorForHarness(errState, 'claude')),
  'the alert must not carry an attribution')
  assert.equal(captureErrorForHarness({ ...st, session_capture_last_error_claude: 'Upgrade your plan.' }, 'claude'),
    'Last attempt — Upgrade your plan.',
    'server detail ending in a full stop must not be followed by a caveat')
  assert.equal(captureErrorForHarness({ ...st, session_capture_last_error_claude: 'empty or blank)' }, 'claude'),
    'Last attempt — empty or blank)',
    'server detail ending in a parenthesis must not be followed by a caveat')
  assert.equal(lastErrorForHarness(errState, 'claude'), 'timed out',
    'the raw accessor keeps returning the bare message')
  assert.equal(captureErrorForHarness(st, 'claude'), null)

  // (6) an undeclared harness keeps the honest plain label. #5450: the label
  //     states what the server OBSERVED (nothing), never the conclusion "not
  //     installed" drawn from that absence — the browser cannot stat the user's
  //     filesystem, so non-installation is a fact the server cannot have.
  assert.equal(captureStatusLabelForHarness(st, 'cursor'), 'No sessions yet')
  assert.equal(captureStatusLabelForHarness(null, 'claude'), 'Off')
  assert.equal(captureStatusLabelForHarness({ session_recording: false }, 'claude'), 'Off')
})

// ── #14907 wave 3: the per-harness CONNECTION evidence ─────────────────────
// One predicate answers "has this harness ever reached Tortoise?" for the harness
// step's status strip, its checkmarks and its advance warning. The invariants
// below are the ones a wrong implementation would violate silently.
test('#14907 w3: connection evidence is per harness, from the probe or the receipt', () => {
  assert.equal(harnessConnectionEvidence({ install_probe_claude: true }, 'claude'), true)
  assert.equal(harnessConnectionEvidence({ session_capture_receipt_claude: true }, 'claude'), true)
  // ⛔ reading the ORGANIZATION's edge would credit the clicked harness — the
  // claim #14918 spent eleven cycles deleting.
  assert.equal(harnessConnectionEvidence({ completed_steps: ['harness-connected'] }, 'claude'), false,
    'the org-wide harness-connected edge is not per-harness evidence')
  // ⛔ another harness's evidence is not this harness's
  assert.equal(harnessConnectionEvidence({ install_probe_codex: true }, 'claude'), false,
    'one harness is never inferred from another')
  // ⛔ recording OFF must not deny a connection: this is a different question from
  // `captureStatusForHarness`, which starts at the recording switch.
  assert.equal(harnessConnectionEvidence({ session_recording: false, install_probe_claude: true }, 'claude'), true,
    'a connected harness that turned recording off is still connected')
})

test('#14907 w3: the LEAF resolves to its recorder seam (no codexDesktop key exists)', () => {
  // The server writes `session_capture_receipt_codex`, never `…_codexDesktop`.
  assert.equal(harnessConnectionEvidence({ session_capture_receipt_codex: true }, 'codexDesktop'), true)
  assert.equal(harnessConnectionEvidence({ install_probe_codex: true }, 'codexDesktop'), true)
  assert.equal(harnessConnectionEvidence({ session_capture_receipt_codex: true }, 'codex'), true)
})

test('#14907 w3: a leaf with no recorder has no evidence, whatever the projection says', () => {
  // The teach-human leaves cannot file a probe or a receipt, so a key named after
  // one is not evidence — and must not be read as if it were.
  for (const leaf of ['claude-desktop', 'claude-web', 'chatgpt']) {
    assert.equal(harnessConnectionEvidence({ [`install_probe_${leaf}`]: true }, leaf), false,
      `${leaf} has no recorder: no evidence can exist for it`)
    assert.equal(harnessConnectionEvidence({}, leaf), false)
  }
  assert.equal(harnessConnectionEvidence(null, 'claude'), false)
  assert.equal(harnessConnectionEvidence({ install_probe_claude: true }, null), false)
})

test('#14958 / #15764: record_off_<h> newer than receipt/probe makes START reachable again; newer receipt restores active', () => {
  const stopped = {
    session_recording: true,
    session_capture_receipt_claude: '2026-12-10T10:00:00Z',
    install_probe_claude: '2026-12-10T09:00:00Z',
    record_off_claude: '2026-12-10T11:00:00+00:00',
  }
  assert.equal(captureStatusForHarness(stopped, 'claude'), 'install-pending',
    'record_off newer than receipt and probe must reconcile out of active so STOP is not permanent')
  assert.equal(captureActionForHarness(stopped, 'claude'), 'on',
    'START sentence must become reachable again after local record off')

  // Newer capture receipt (e.g. another machine or after re-enabling) restores active
  const resumedReceipt = {
    ...stopped,
    session_capture_receipt_claude: '2026-12-10T12:00:00Z',
  }
  assert.equal(captureStatusForHarness(resumedReceipt, 'claude'), 'active')
  assert.equal(captureActionForHarness(resumedReceipt, 'claude'), 'off')

  // `record on` clears record_off and stamps install_probe
  const resumedOn = {
    ...stopped,
    install_probe_claude: '2026-12-10T12:00:00Z',
    record_off_claude: null,
  }
  assert.equal(captureStatusForHarness(resumedOn, 'claude'), 'active')
  assert.equal(captureActionForHarness(resumedOn, 'claude'), 'off')

  // Stopping claude does not affect codex
  const isolated = {
    ...stopped,
    session_capture_receipt_codex: '2026-12-10T10:00:00Z',
  }
  assert.equal(captureStatusForHarness(isolated, 'codex'), 'active')
  assert.equal(captureActionForHarness(isolated, 'codex'), 'off')
})

test('#16076: install scope derivation, badge labels, and scope-aware stop action/copy', () => {
  const t1 = '2026-12-15T10:00:00Z'
  const t2 = '2026-12-15T10:30:00Z'
  const tOff = '2026-12-15T11:00:00+00:00'

  // Legacy unscoped state (no probe_scopes key) stays backward-compatible.
  const unscoped = {
    session_recording: true,
    install_probe_antigravity: t1,
    session_capture_receipt_antigravity: t1,
  }
  assert.equal(captureScopeForHarness(null, 'antigravity'), null)
  assert.equal(captureScopeForHarness(unscoped, 'antigravity'), null)
  assert.equal(captureScopeLabelForHarness(unscoped, 'antigravity'), null)
  assert.equal(captureActionLabel('off'), CAPTURE_ACTION_STOP)
  assert.equal(captureActionLabel('off', null), CAPTURE_ACTION_STOP)
  assert.equal(
    captureCopySentence('antigravity', 'off'),
    'Stop recording Tortoise sessions on this machine: run '
    + '`tortoise record off --harness antigravity`. Leave the MCP connection in place.',
  )

  // Global-only scope keeps the existing global stop copy.
  const globalOnly = {
    ...unscoped,
    probe_scopes: { antigravity: { global: t1, workspaces: {} } },
  }
  const globalScope = captureScopeForHarness(globalOnly, 'antigravity')
  assert.deepEqual(globalScope, { kind: 'global', workspaceCount: 0 })
  assert.equal(captureScopeLabelForHarness(globalOnly, 'antigravity'), HARNESS_CAPTURE_SCOPE_LABEL.global)
  assert.equal(captureActionLabel('off', globalScope), CAPTURE_ACTION_STOP)
  assert.equal(captureCopySentence('antigravity', 'off', globalScope), captureCopySentence('antigravity', 'off'))
  assert.equal(captureActionLabel('on', globalScope), CAPTURE_ACTION_START)
  assert.equal(captureCopySentence('antigravity', 'on', globalScope), captureCopySentence('antigravity', 'on'))

  // Repo-only (1 repo + 2 repos) uses workspace stop wording and count formatting.
  const repoOne = {
    ...unscoped,
    probe_scopes: { antigravity: { global: null, workspaces: { ws_aaa111: t1 } } },
  }
  const repoOneScope = captureScopeForHarness(repoOne, 'antigravity')
  assert.deepEqual(repoOneScope, { kind: 'repo-only', workspaceCount: 1 })
  assert.equal(captureScopeLabelForHarness(repoOne, 'antigravity'), 'installed: repo-only')
  assert.equal(captureActionLabel('off', repoOneScope), CAPTURE_ACTION_STOP_REPO)
  assert.equal(
    captureCopySentence('antigravity', 'off', repoOneScope),
    'Stop recording Tortoise sessions in that repository: run '
    + '`tortoise record off --harness antigravity --scope workspace --dir <repo>`. '
    + 'Leave the MCP connection in place.',
  )
  assert.equal(captureActionLabel('on', repoOneScope), CAPTURE_ACTION_START_REPO)
  assert.equal(
    captureCopySentence('antigravity', 'on', repoOneScope),
    'Start recording Tortoise sessions in that repository: run '
    + '`tortoise record on --harness antigravity --scope workspace --dir <repo>`.',
  )

  const repoTwo = {
    ...unscoped,
    probe_scopes: { antigravity: { global: null, workspaces: { ws_aaa111: t1, ws_bbb222: t2 } } },
  }
  const repoTwoScope = captureScopeForHarness(repoTwo, 'antigravity')
  assert.deepEqual(repoTwoScope, { kind: 'repo-only', workspaceCount: 2 })
  assert.equal(captureScopeLabelForHarness(repoTwo, 'antigravity'), 'installed: repo-only (2 repos)')
  assert.equal(captureActionLabel('off', repoTwoScope), CAPTURE_ACTION_STOP_REPOS)
  assert.equal(
    captureCopySentence('antigravity', 'off', repoTwoScope),
    'Stop recording Tortoise sessions in those repositories: run '
    + '`tortoise record off --harness antigravity --scope workspace --dir <repo>` '
    + 'for each of the 2 repos. Leave the MCP connection in place.',
  )
  assert.equal(captureActionLabel('on', repoTwoScope), CAPTURE_ACTION_START_REPOS)
  assert.equal(
    captureCopySentence('antigravity', 'on', repoTwoScope),
    'Start recording Tortoise sessions in those repositories: run '
    + '`tortoise record on --harness antigravity --scope workspace --dir <repo>` '
    + 'for each of the 2 repos.',
  )

  // Waiting (probe only, no receipt) still offers 'on' even with a workspace scope,
  // and the START copy stays repo-scoped so it does not broaden capture globally.
  const waitingRepo = {
    session_recording: true,
    install_probe_antigravity: t1,
    probe_scopes: { antigravity: { global: null, workspaces: { ws_aaa111: t1 } } },
  }
  assert.equal(captureStatusForHarness(waitingRepo, 'antigravity'), 'waiting')
  assert.equal(captureActionForHarness(waitingRepo, 'antigravity'), 'on')
  const waitingScope = captureScopeForHarness(waitingRepo, 'antigravity')
  assert.equal(captureActionLabel('on', waitingScope), CAPTURE_ACTION_START_REPO)
  assert.equal(
    captureCopySentence('antigravity', 'on', waitingScope),
    'Start recording Tortoise sessions in that repository: run '
    + '`tortoise record on --harness antigravity --scope workspace --dir <repo>`.',
  )

  // Both (1 repo + 2 repos) carries both stop commands in one sentence.
  const bothOne = {
    ...unscoped,
    probe_scopes: { antigravity: { global: t1, workspaces: { ws_aaa111: t1 } } },
  }
  const bothOneScope = captureScopeForHarness(bothOne, 'antigravity')
  assert.deepEqual(bothOneScope, { kind: 'both', workspaceCount: 1 })
  assert.equal(captureScopeLabelForHarness(bothOne, 'antigravity'), 'installed: both')
  assert.equal(captureActionLabel('off', bothOneScope), CAPTURE_ACTION_STOP_BOTH)
  assert.equal(
    captureCopySentence('antigravity', 'off', bothOneScope),
    'Stop recording Tortoise sessions (global and repo-only): run '
    + '`tortoise record off --harness antigravity` for global and '
    + '`tortoise record off --harness antigravity --scope workspace --dir <repo>` '
    + 'for each repo-only install. Leave the MCP connection in place.',
  )
  assert.equal(captureActionLabel('on', bothOneScope), CAPTURE_ACTION_START_BOTH)
  assert.equal(
    captureCopySentence('antigravity', 'on', bothOneScope),
    'Start recording Tortoise sessions (global and repo-only): run '
    + '`tortoise record on --harness antigravity` for global and '
    + '`tortoise record on --harness antigravity --scope workspace --dir <repo>` '
    + 'for each repo-only install.',
  )

  const bothTwo = {
    ...unscoped,
    probe_scopes: { antigravity: { global: t1, workspaces: { ws_aaa111: t1, ws_bbb222: t2 } } },
  }
  const bothTwoScope = captureScopeForHarness(bothTwo, 'antigravity')
  assert.deepEqual(bothTwoScope, { kind: 'both', workspaceCount: 2 })
  assert.equal(captureScopeLabelForHarness(bothTwo, 'antigravity'), 'installed: both (global + 2 repos)')
  assert.equal(
    captureCopySentence('antigravity', 'off', bothTwoScope),
    'Stop recording Tortoise sessions (global and repo-only): run '
    + '`tortoise record off --harness antigravity` for global and '
    + '`tortoise record off --harness antigravity --scope workspace --dir <repo>` '
    + 'for each of the 2 repos. Leave the MCP connection in place.',
  )
  assert.equal(
    captureCopySentence('antigravity', 'on', bothTwoScope),
    'Start recording Tortoise sessions (global and repo-only): run '
    + '`tortoise record on --harness antigravity` for global and '
    + '`tortoise record on --harness antigravity --scope workspace --dir <repo>` '
    + 'for each of the 2 repos.',
  )

  // Global turned off while a repo seam remains transitions both -> repo-only
  // (no record_off_antigravity stamped while workspaces remain).
  const globalOffRepoRemains = {
    ...bothOne,
    probe_scopes: { antigravity: { global: null, workspaces: { ws_aaa111: t1 } } },
  }
  assert.deepEqual(captureScopeForHarness(globalOffRepoRemains, 'antigravity'), { kind: 'repo-only', workspaceCount: 1 })
  assert.equal(captureScopeLabelForHarness(globalOffRepoRemains, 'antigravity'), 'installed: repo-only')
  assert.equal(captureStatusForHarness(globalOffRepoRemains, 'antigravity'), 'active')
  assert.equal(captureActionForHarness(globalOffRepoRemains, 'antigravity'), 'off')

  // Final record_off_antigravity newer than all scope timestamps clears scope.
  const allStopped = {
    ...bothTwo,
    record_off_antigravity: tOff,
  }
  assert.equal(captureScopeForHarness(allStopped, 'antigravity'), null)
  assert.equal(captureScopeLabelForHarness(allStopped, 'antigravity'), null)
  assert.equal(captureStatusForHarness(allStopped, 'antigravity'), 'install-pending')
  assert.equal(captureActionForHarness(allStopped, 'antigravity'), 'on')

  // Malformed/non-string probe_scopes entries are ignored (same timestamp contract
  // as _recordedOffAfter: only ISO strings count as an installed scope).
  const malformed = {
    ...unscoped,
    probe_scopes: { antigravity: { global: {}, workspaces: { a: {}, b: 0, c: null } } },
  }
  assert.equal(captureScopeForHarness(malformed, 'antigravity'), null)
  const nonstringTs = {
    ...unscoped,
    probe_scopes: { antigravity: { global: 1234567890, workspaces: [t1] } },
  }
  assert.equal(captureScopeForHarness(nonstringTs, 'antigravity'), null)
  const malformedStrings = {
    ...unscoped,
    probe_scopes: { antigravity: { global: 'not-a-date', workspaces: { a: 'garbage', b: '   ' } } },
  }
  assert.equal(captureScopeForHarness(malformedStrings, 'antigravity'), null)
})
