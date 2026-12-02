// captureStatus.test.js — run with node --test (Node 20+, zero deps: the
// derivation is pure, no jsdom/React needed) (#1728 Slice 3, Tasks 16-17).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  CAPTURE_STATES,
  captureClaimForHarness,
  captureErrorForHarness,
  captureStatusForHarness,
  captureStatusLabelForHarness,
  CAPTURE_ROW_STATE_WORD,
  CAPTURE_RECORD_START_SENTENCE,
  CAPTURE_RECORD_STOP_SENTENCE,
  captureRecordSentenceForHarness,
  captureRecorderObservedForHarness,
  captureRowStateWordForHarness,
  lastErrorForHarness,
} from './captureStatus.js'
import { HARNESS_CAPTURE_STATUS_LABEL, HARNESS_CAPTURE_SUPPORT } from './harnesses.js'

test('canonical 4-state vocabulary is off → install-pending → waiting → active', () => {
  assert.deepEqual(CAPTURE_STATES, ['off', 'install-pending', 'waiting', 'active'])
})

test('recording off-switch ⇒ every harness reads off, even with probe + receipt', () => {
  const st = { session_recording: false, install_probe_claude: 't', session_capture_receipt_claude: 't' }
  assert.equal(captureStatusForHarness(st, 'claude'), 'off')
})

test('recording on, no probe ⇒ install-pending (the derivation; the row render is proved in harnessRowsDom.test.jsx)', () => {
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
  //     → the honest pending state. Settings words the same FACT as
  //       `No sessions yet`; this comment used to claim one shared string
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
// ⛔ #14907 DELETED THE DISCLOSURE that used to caveat this on the row ("harness
// reported by your agent"). The reasoning is preserved, because it is still true
// and it still constrains what any surface may say: no row claims a harness on
// the server's behalf, so there is nothing left to caveat. What this file tests
// now is the ROW'S OWN VOCABULARY (state words + the action sentence) — the
// helpers `harnessStatusCard.jsx` renders from — executed rather than scanned.
// It pins each helper's DECISION; it cannot pin that the card calls them (that is
// `harnessRowsDom.test.jsx` for the render and `harnessRowsTripwire.test.js` for
// the wiring).
test('#14907: the row words are Recording / No sessions yet / Off', () => {
  const st = {
    session_recording: true,
    session_capture_receipt_claude: '2026-09-23T00:00:00Z',
    install_probe_pi: '2026-09-23T00:00:00Z',
  }
  // the state VOCABULARY is unchanged — this is the API the derivation reads
  assert.equal(captureStatusForHarness(st, 'claude'), 'active')
  assert.equal(captureStatusForHarness(st, 'pi'), 'waiting')
  assert.equal(captureRowStateWordForHarness(st, 'claude'), 'Recording')
  assert.equal(captureRowStateWordForHarness(st, 'pi'), 'No sessions yet')
  assert.equal(captureRowStateWordForHarness(st, 'cursor'), 'No sessions yet')
  assert.equal(captureRowStateWordForHarness({ session_recording: false }, 'claude'), 'Off')
  assert.equal(captureRowStateWordForHarness(null, 'claude'), 'Off')
  // the owner's complaint was the WORDS, and they are deleted, not reworded
  for (const h of ['claude', 'codex', 'cursor', 'pi', 'openclaw']) {
    const word = captureRowStateWordForHarness(st, h)
    assert.ok(!word.includes('not yet observed'), `${h}: "not yet observed" is deleted`)
    assert.ok(!word.includes('waiting for first capture'), `${h}: the probe wording is deleted`)
  }
  // …and the word must be TOTAL over the canonical states: a state added without
  // a word would render `undefined` in a pill.
  for (const state of CAPTURE_STATES) {
    assert.equal(typeof CAPTURE_ROW_STATE_WORD[state], 'string', `${state} needs a row word`)
  }
})

test('#14907: the action sentence names the function, the harness, and the blast radius', () => {
  const recording = { session_recording: true, session_capture_receipt_claude: 't' }
  const idle = { session_recording: true }
  assert.equal(captureRecordSentenceForHarness(recording, 'claude'),
    CAPTURE_RECORD_STOP_SENTENCE('claude'))
  assert.equal(captureRecordSentenceForHarness(idle, 'claude'),
    CAPTURE_RECORD_START_SENTENCE('claude'))
  // a harness with no recorder gets NO sentence — the row renders the reason
  assert.equal(captureRecordSentenceForHarness(idle, 'claude-web'), null)
  assert.equal(captureRecordSentenceForHarness(idle, 'chatgpt'), null)
  // the sentence carries the FUNCTION verb and the harness, and it states what
  // must be left alone — the user is stopping recording, not disconnecting.
  for (const [sentence, verb] of [
    [CAPTURE_RECORD_STOP_SENTENCE('codex'), 'tortoise record off --harness codex'],
    [CAPTURE_RECORD_START_SENTENCE('codex'), 'tortoise record on --harness codex'],
  ]) {
    assert.ok(sentence.includes(verb), `the sentence must carry \`${verb}\` for the agent`)
    assert.ok(sentence.includes('Leave the MCP connection in place'),
      'the sentence must state what is NOT being changed')
    assert.ok(!/tortoise hooks/.test(sentence),
      'the internal diagnostics (`hooks status` / `hooks upgrade`) never reach the interface')
  }
})

test('#14907: the action keys on whether a recorder was OBSERVED, not on the state word', () => {
  // `waiting` and `install-pending` share one state word but differ in what the
  // action can usefully do: a probe proves a recorder is installed, so offering
  // to install one would install what is already there.
  const probed = { session_recording: true, install_probe_pi: 't' }
  const never = { session_recording: true }
  const failed = { session_recording: true, session_capture_last_error_codex: 'x' }
  assert.equal(captureRowStateWordForHarness(probed, 'pi'),
    captureRowStateWordForHarness(never, 'pi'), 'precondition: the words collapse')
  assert.equal(captureRecordSentenceForHarness(probed, 'pi'),
    CAPTURE_RECORD_STOP_SENTENCE('pi'), 'a probed recorder exists — offer to stop it')
  assert.equal(captureRecordSentenceForHarness(never, 'pi'),
    CAPTURE_RECORD_START_SENTENCE('pi'))
  assert.equal(captureRecorderObservedForHarness(failed, 'codex'), false,
    'a recorded FAILURE is not evidence that a recorder is installed')
})

test('#3700/#14907: the failure sub-line is the alert alone, and renders only for a supported row', () => {
  // The per-harness failure sentence is unchanged by #14907: it renders inside a
  // `role="alert"`, so it carries the failure ALONE (no caveat, no row prose) and
  // is null — not an empty string — with no error, since the caller uses it as its
  // own render guard.
  // (4) the sibling FAILURE sub-line reads a key whose harness is a CALLER
  //     declaration — the REST capture resolves it
  //     `stored or claimed`, the MCP capture records the request's own harness
  //     (#4898) — so it is the same defect class. It renders inside a
  //     `role="alert"` live region, so it carries the failure ALONE and must be
  //     null (not an empty string) when there is no error, since the caller uses
  //     it as its own render guard. The row's attribution (3) is what discloses
  //     the harness; a caveat in here would be announced as part of the failure
  //     and would collide with server detail ending in `)` or `.`.
  const errState = { session_recording: true, session_capture_last_error_claude: 'timed out' }
  assert.equal(captureErrorForHarness(errState, 'claude'), 'Last attempt — timed out')
  assert.equal(captureErrorForHarness({ session_recording: true }, 'claude'), null,
    'no error ⇒ null, so the caller can use the return value as its render guard')
  assert.equal(captureErrorForHarness({ session_recording: true, session_capture_last_error_claude: 'Upgrade your plan.' }, 'claude'),
    'Last attempt — Upgrade your plan.',
    'server detail ending in a full stop must not be followed by a caveat')
  assert.equal(captureErrorForHarness({ session_recording: true, session_capture_last_error_claude: 'empty or blank)' }, 'claude'),
    'Last attempt — empty or blank)',
    'server detail ending in a parenthesis must not be followed by a caveat')
  assert.equal(lastErrorForHarness(errState, 'claude'), 'timed out',
    'the raw accessor keeps returning the bare message')
  assert.equal(captureErrorForHarness({ session_recording: true }, 'claude'), null)

  // The DONE screen's sentence is the surviving reader of
  // `HARNESS_CAPTURE_STATUS_LABEL` (#14907 narrowed that table to it — the ROW
  // renders `CAPTURE_ROW_STATE_WORD` instead). #5450 still holds there: the label
  // states what the server OBSERVED (nothing), never the conclusion "not
  // installed" drawn from that absence — the browser cannot stat the user's
  // filesystem, so non-installation is a fact the server cannot have. The
  // exact-value assertion IS the pin: ANY re-wording moves it and reddens here.
  // (Its e2e render is `tests/e2e/test_dashboard_onboarding.py`, which asserts
  // the same string on the done screen.)
  //
  // ⛔ #14935 review (P2): this value MOVED, deliberately. It used to be "not yet
  // observed" — the owner's original complaint, still rendered on the page that
  // complaint was about, while Settings said `No sessions yet` for the same state.
  // The done sentence now uses the row's words plus the clause that explains them,
  // and the guard below reads the LABEL TABLE the sentence interpolates (not a
  // literal declared in this test), so a reintroduction of the complaint string
  // anywhere in that table reddens here.
  //
  // ⛔ IT MOVED A SECOND TIME in the same review (#14935 P2, second pass), and the
  // reason is the difference between WHAT WAS OBSERVED and WHY it is empty. The
  // first fix read "…— nothing is filed until your agent runs one", which names
  // the missing ingredient as a session. This state cannot establish that: no
  // probe and no receipt is exactly the state in which the recorder may not be
  // installed at all (#5450), and it is the state whose ACTION in Settings is
  // START, not wait. So the sentence now claims only the observation and defers
  // the action to the row that carries it. Both values are still pinned exactly:
  // `install-pending` and `waiting` share the row WORD but not the sentence
  // (the probe is what distinguishes them), so the pair is asserted separately.
  const NOTHING_FILED_YET = 'on, but there are no sessions yet — nothing has been '
    + 'observed from this machine, so the Settings row is where to start the recorder'
  assert.equal(captureStatusLabelForHarness({ session_recording: true }, 'cursor'), NOTHING_FILED_YET)
  // `waiting` (an install probe, no receipt) is the same WORD to a reader — the row
  // collapses the pair (`CAPTURE_ROW_STATE_WORD`) — but the install IS observed, so
  // its sentence may say so and must not repeat the nothing-observed clause.
  const INSTALLED_NO_SESSION = 'on, but there are no sessions yet — the recorder is '
    + 'installed and has not filed a session yet'
  assert.equal(captureStatusLabelForHarness({ session_recording: true, install_probe_cursor: true }, 'cursor'),
    INSTALLED_NO_SESSION)
  assert.notEqual(INSTALLED_NO_SESSION, NOTHING_FILED_YET,
    'the pair must not collapse to one sentence: only one of the two states observed an install')
  const complaint = 'not yet observed'
  assert.deepEqual(
    Object.entries(HARNESS_CAPTURE_STATUS_LABEL).filter(([, v]) => v.includes(complaint)), [],
    'the owner\'s complaint string must not survive in the done sentence table')
  // ⛔ THE CROSS-TABLE PIN (#14935 review P3). `main.jsx` renders the label for
  // the install-pending claim (the `doneCaptureClaim === 'install-pending'`
  // clause, through `captureStatusLabelForHarness` — indexing either table from
  // that file is forbidden; cited by expression, not by line, because the line
  // moved twice inside this PR) and Settings renders
  // `CAPTURE_ROW_STATE_WORD['install-pending']` for the same state. So the "one
  // phrase, two homes" claim in that comment is only true if a test HOLDS the
  // two homes together — and until this assertion existed, none did.
  // ⛔ WHAT THIS PIN IS, measured, because two earlier comments here got it
  // backwards (the cycle-2 finding named the wrong direction; my first fix then
  // named a wrong one too): each table was ALREADY pinned to its own literal —
  // re-wording `CAPTURE_ROW_STATE_WORD['install-pending']` reds three
  // pre-existing tests, and re-wording either SENTENCE reds the exact-value pin
  // above, which aborts this test before these lines run. So this is not the
  // first line of defence; it is the JOIN: it fires when someone updates those
  // literals correctly to a NEW wording but lets the two tables diverge, which is
  // the state no other assertion can see.
  const pendingRowWord = CAPTURE_ROW_STATE_WORD['install-pending']
  assert.ok(
    HARNESS_CAPTURE_STATUS_LABEL['install-pending'].toLowerCase().includes(pendingRowWord.toLowerCase()),
    `the done sentence must carry the row's own words (${pendingRowWord}) — these are the two homes of `
    + 'one phrase for one state')
  assert.ok(
    HARNESS_CAPTURE_STATUS_LABEL.waiting.toLowerCase().includes(pendingRowWord.toLowerCase()),
    `the \`waiting\` sentence shares the row WORD (${pendingRowWord}) — the row collapses the pair, `
    + 'so a re-worded row word must move both sentences together')
  // And the pair still differs where the FACTS differ, so the containment above
  // cannot be satisfied by collapsing them into one string.
  assert.notEqual(HARNESS_CAPTURE_STATUS_LABEL['install-pending'], HARNESS_CAPTURE_STATUS_LABEL.waiting)
  assert.equal(captureStatusLabelForHarness(null, 'claude'), 'off')
  assert.equal(captureStatusLabelForHarness({ session_recording: false }, 'claude'), 'off')
})
