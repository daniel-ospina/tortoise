// captureExtractTripwire.test.js — static tripwires for #4258, the per-org
// "capture also extracts into memory" setting (owner ruling on #3892).
//
// main.jsx has no React runtime harness, so — mirroring the other main.jsx
// tripwires — the source structure that must hold is pinned HERE:
//   1. the handler PATCHes the EXISTING /v1/onboarding/state endpoint with the
//      `capture_extract` key (no new endpoint, no new surface, #3863);
//   2. the MemorySources control reads the setting with ABSENCE = ON
//      (`!== false`) and toggles it;
//   3. the LIVE Settings surface passes the handler through.
// The server-side behaviour (store-only on OFF) is proven by the Python tests
// (tests/test_session_extraction_modes.py).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
// ⛔ THE SHARED, QUOTE-AWARE STRIPPER — never a local regex copy. A `//` inside a
// template/string literal (`https://…`) is NOT a comment, and a local 4-replace version
// decided what was code by punctuation instead of lexical position: measured on this
// file's own `main.jsx`, it deleted 641 936 bytes / 9 831 lines (14 508 -> 4 677), its
// largest match opening INSIDE a template literal at line 1291. That is wrong in BOTH
// directions — it red-ed correct code carrying a benign `https://` on the region's line
// (the tag lost its `>`, so `indexOf('>')` slid into the gate), and it satisfied the
// negative assert by DELETION when an ungated duplicate of the sentence sat after a
// `https://` on one line. `testSupport.js` ships the quote-aware version for exactly this
// class; `wizardConnectTripwire.test.js` and `harnessDisclosureTripwire.test.js` already
// import it.
import { stripComments } from './testSupport.js'

const here = dirname(fileURLToPath(import.meta.url))
const mainJsx = readFileSync(join(here, 'main.jsx'), 'utf8')

// The harness page's live region, located by ROLE rather than by an exact tag.
// `<div role="status" aria-live="polite">` is an a11y IMPROVEMENT, and an exact-tag
// pin would report it as "the status region vanished" — a false diagnosis on correct
// code, and one a future author would spend a cycle disproving.
const STATUS_DIV = /<div\b[^>]*\brole="status"/
function statusRegionAt(from = 0) {
  const rel = mainJsx.slice(from).search(STATUS_DIV)
  return rel === -1 ? -1 : from + rel
}

// Comments are stripped before any STRUCTURAL match. Without this the pin reads comment
// PROSE as code: a mutant that removed the child's `wizardHarness &&` condition but left a
// comment quoting it satisfied the positive assert, and the negative one required `{`
// adjacent to the identifier so `{ serverHarnessConnected && (` walked through — measured
// 12 pass / 0 fail with #14907 P1 back. A pin that a comment can satisfy is not a pin.
//
// The stripper is the SHARED one (imported above). It emits JSX-comment RESIDUE rather than
// removing the braces — `{/* … */}` becomes `{ }` and `{ // … }` becomes `{ \n }` — so the
// structural reads below normalise `{\s*}` to a space before they count or slice. That
// normalisation is the price of not hand-rolling a lexer: punctuation stays a helper, never
// the thing that decides what is code.

function slice(startMarker, endMarker, label) {
  const start = mainJsx.indexOf(startMarker)
  assert.notEqual(start, -1, `${label}: start marker not found (${startMarker})`)
  const end = mainJsx.indexOf(endMarker, start + 1)
  assert.notEqual(end, -1, `${label}: end marker not found (${endMarker}) — refusing a slice to EOF`)
  assert.ok(end > start, `${label}: end marker precedes start`)
  return mainJsx.slice(start, end)
}

test('#4258: toggleCaptureExtract PATCHes the existing onboarding-state endpoint', () => {
  const body = slice(
    'async function toggleCaptureExtract(next)',
    'async function toggleIssues(',
    'toggleCaptureExtract',
  )
  assert.match(body, /api\(`\/v1\/onboarding\/state\$\{onboardingTeamQ\(\)\}`/,
    'the handler must PATCH the EXISTING /v1/onboarding/state endpoint (no new surface)')
  assert.match(body, /method: 'PATCH'/, 'the handler must use PATCH')
  assert.match(body, /JSON\.stringify\(\{ capture_extract: next \}\)/,
    'the handler must send the capture_extract key')
  assert.match(body, /setMemoryBusy\('extract'\)/,
    'the handler must own its busy slot so concurrent toggles are single-flight')
  assert.match(body, /setRowError\('extract'/,
    'the handler must surface a per-row error')
})

test('#4258: MemorySources reads capture_extract with absence = ON and toggles it', () => {
  const read = slice('const sessionsOn = !!state.session_recording',
    'const docsIndexed =', 'extractOn read')
  assert.match(read, /const extractOn = state\.capture_extract !== false/,
    'absence must read ON (only an explicit false disables extraction)')

  const row = slice('Extraction toggle (#4258)',
    'End extraction toggle (#4258)', 'extraction row')
  assert.match(row, /aria-checked=\{extractOn\}/, 'the switch reflects the setting')
  assert.match(row, /onToggleCaptureExtract\(!extractOn\)/, 'the switch toggles the setting')
  assert.match(row, /disabled=\{!!memoryBusy \|\| !sessionsOn\}/,
    'the switch is disabled while ANY memory row is busy and when recording is off')
  assert.match(row, /memoryErrors\.extract/, 'the row renders its own error')
})

test('#4258: the LIVE Settings surface passes the handler (archived wizard stays untouched)', () => {
  // the live memorySourcesProps object (Settings tab) must carry the handler.
  assert.match(mainJsx, /onToggleCaptureExtract: toggleCaptureExtract,/,
    'the Settings memorySourcesProps must pass onToggleCaptureExtract')
  // The ARCHIVED wizard block is line-count-pinned by overview.test.js (#2361)
  // and site-pinned by overviewSettings.test.js (DE2E-2), so its call site must
  // NOT gain the prop — the component therefore defaults it.
  assert.match(mainJsx, /onToggleCaptureExtract = null/,
    'MemorySources must default the optional handler to null for the archived call site')
  assert.match(mainJsx, /\{onToggleCaptureExtract && \(/,
    'the row must not render where no handler exists (the archived wizard)')
  assert.match(mainJsx, /onToggleCaptureExtract\(!extractOn\)/,
    'the defaulted prop must be the one the row invokes')
})

// ── #14907: the harness step's ONE recording control ────────────────────────
// The spec's block 4 is "one switch … writing `session_recording` **and**
// `capture_extract` in one request". That is this PR's only new WRITE path, and
// a review finding measured that it was pinned by nothing: dropping
// `capture_extract` from the body, or dropping the `capture_extract !== false`
// conjunct from the ON-state derivation, left the whole JS suite green (166/0
// on the affected files), and no e2e touches the switch either. These three
// assertions are the ones those mutants redden.
test('#14907: the harness step writes session_recording AND capture_extract in ONE PATCH', () => {
  const body = slice(
    'async function toggleSessionRecordingAndExtract(next)',
    'async function toggleSessionRecording(next)',
    'toggleSessionRecordingAndExtract',
  )
  assert.match(body, /api\(`\/v1\/onboarding\/state\$\{onboardingTeamQ\(\)\}`/,
    'the control must PATCH the EXISTING /v1/onboarding/state endpoint (no new surface)')
  // ONE request, BOTH keys. Two requests would let a network error leave the
  // page half-applied — the reason the spec collapsed two switches into one.
  const writes = body.match(/JSON\.stringify\(\{[^}]*\}\)/g) || []
  assert.deepEqual(writes, ['JSON.stringify({ session_recording: next, capture_extract: next })'],
    'exactly one body, carrying BOTH keys — a body with one key is the mutant')
  assert.equal((body.match(/method: 'PATCH'/g) || []).length, 1,
    'exactly one PATCH in the handler')
  // Review cycle 2, mutant M5: the PATCH lands but the switch never re-reads
  // `onboarding`, so the control is stuck on its old value and nothing reddened.
  assert.equal((body.match(/await refreshOnboarding\(\)/g) || []).length, 1,
    'the handler must re-read the projection, or the switch is stuck on a stale value')
  // ⛔ review cycle 3: a COUNT alone is satisfied by any position, so hoisting the
  // re-read ABOVE the PATCH — the same user-visible bug (the switch renders the
  // pre-write value, so a click looks like it did nothing) — survived. Pin the
  // ORDER: the write first, then the read that makes the switch show it.
  const patchAt = body.indexOf("method: 'PATCH'")
  const refreshAt = body.indexOf('await refreshOnboarding()')
  assert.ok(patchAt > -1 && refreshAt > -1 && patchAt < refreshAt,
    'the re-read must land AFTER the write (a re-read before it renders the old value)')
})

test('#14907: the recording switch reads BOTH halves, so it is OFF when either is off', () => {
  const read = slice('const wizardRecordingOn =', 'const promptKeyMode =', 'wizardRecordingOn')
  // ⛔ The COMBINATOR is the whole assertion. Matching the two operands as
  // substrings let `&&` -> `||` survive (review cycle 2, mutant M4): `||` makes
  // the right operand's "absence = ON" (`!== false`) TRUE for every
  // Organization, so a recording-OFF org renders an ON switch whose off click
  // writes `session_recording:false, capture_extract:false` — silently turning
  // extraction off. Pin the literal expression, not its pieces.
  // ⛔ review cycle 8 added a THIRD conjunct (`recordingStateKnown`): the switch
  // must not render a state it never loaded. The combinator is still what this
  // asserts — every conjunct ANDed — because `||` anywhere still reads ON for
  // every Organization.
  assert.match(read,
    /const wizardRecordingOn = recordingStateKnown\s*\n\s*&& !!onboarding\.session_recording\s*\n\s*&& \(onboarding\.capture_extract !== false\)/,
    'every conjunct is ANDed: OFF when the state is unknown or either half is off')
  // declared ABOVE the slice start, so read it from the whole file
  assert.match(mainJsx,
    /const recordingStateKnown = Boolean\(onboarding\)/,
    'the derivation must expose whether the projection was READ at all (unknown is not off)')
  // Each conjunct, removed, must leave a DANGLING operator rather than a
  // complete expression (the original mutant dropped a whole half and left a
  // valid `&&` chain). The dangle is spelled differently per half, so assert the
  // accidental VALIDITY instead of one regex: parse it and require a SyntaxError.
  const halves = {
    'onboarding.session_recording': /&&\s*!!\s*\n\s*&&/,
    'onboarding.capture_extract !== false': /&&\s*\(\s*\)/,
    recordingStateKnown: /= \s*\n\s*&&/,
  }
  for (const [half, dangle] of Object.entries(halves)) {
    assert.ok(read.includes(half), `${half} must be one of the conjuncts`)
    assert.match(read.replace(half, ''), dangle,
      `dropping ${half} must leave a dangling conjunction, never a complete expression`)
  }
})

// ⛔ #14918 review cycles 9-10: the harness page's success line must NOT name a
// harness. Its predicate is Organization-wide, so a name there credits a harness
// that never ran — measured twice: (a) the name was re-derived from the live pick,
// so clicking another surface after the edge landed rewrote the sentence;
// (b) the "observed this visit" snapshot froze at app boot, so an edge that
// landed between boot and this page read as a flip. Both were the same mistake,
// so the fix removes the CLAIM rather than guarding it: the page states what the
// Organization observed. The harness name stays on the done step's heading, where
// a pick is actually established.
test('#14918: the connect page states the ORG-scope observation, never a harness name', () => {
  const captionFrom = statusRegionAt(mainJsx.indexOf('wizardStep === 2'))
  assert.notEqual(captionFrom, -1, 'the live region vanished from the connect step — re-derive this pin')
  const caption = mainJsx.slice(captionFrom, mainJsx.indexOf('</div>', captionFrom))
  assert.match(caption, /Success\. Your agent called Tortoise\./,
    'the success line is the org-scope sentence')
  assert.doesNotMatch(caption, /doneHarnessSentenceName|doneHarnessName/,
    'no per-harness subject may appear on a page whose fact is Organization-wide')
  // the guards that "rescued" the name are gone with it — a reinstated ref would
  // be a reinstated falsehood
  assert.doesNotMatch(mainJsx, /connectionObtainedThisVisit/,
    'the visit-flip gate existed only to license the name; with the name gone it must not return')
})

test('#14907: block 4 renders ONE switch wired to the combined handler', () => {
  // ⛔ review cycle 8: block 4 now has TWO mutually-exclusive arms (state known →
  // the switch; state unknown → an honest error line). The invariant is still
  // exactly one SWITCH, and the ordinal must not skip between the arms.
  const block = slice('{recordingCapable && !recordingStateKnown', '</WizardBlock>', 'recording block (unknown arm)')
    + slice('{recordingCapable && recordingStateKnown && (', '</WizardBlock>', 'recording block (known arm)')
  assert.equal((block.match(/role="switch"/g) || []).length, 1,
    'block 4 is ONE switch (two would ask the same question twice)')
  assert.match(block, /aria-checked=\{wizardRecordingOn\}/,
    'the switch renders the combined state, never a local boolean')
  assert.match(block, /onClick=\{\(\) => toggleSessionRecordingAndExtract\(!wizardRecordingOn\)\}/,
    'the switch calls the COMBINED handler — the per-half handler is the mutant')
})

test('#14918 c11: block 4 does not call "not yet loaded" a LOAD FAILURE', () => {
  // ⛔ A load FAILURE and "the mount GET has not resolved yet" are DIFFERENT
  // states, and the unknown arm used to collapse them: `recordingStateKnown`
  // is `Boolean(onboarding)`, which is false in both. The failure path is the
  // one where `onboardingLoading` has already gone false, so the loading
  // window must be excluded or a healthy resume-on-connect shows a red
  // "Couldn't load … refresh to try again".
  //
  // Falsifiable on purpose: `gate` is the text between the arm's condition and
  // its block, so deleting the `!onboardingLoading` conjunct shortens `gate`
  // and reddens here. (Do NOT assert against a slice that BEGINS with the
  // conjunct — that matches itself and can never fail.)
  const gateAt = mainJsx.indexOf('{recordingCapable && !recordingStateKnown')
  assert.notEqual(gateAt, -1, 'block 4\'s unknown arm moved — re-derive this pin')
  const gate = mainJsx.slice(gateAt, mainJsx.indexOf('<WizardBlock', gateAt))
  assert.match(gate, /!onboardingLoading/,
    'the error line must be gated on the load having FINISHED — otherwise the ' +
    'first paint of a healthy page reports a failure (#14918 review cycle 11)')
  assert.match(gate, /\{recordingCapable && !recordingStateKnown && !onboardingLoading && \(\s*$/,
    'the loading conjunct is the LAST term of the arm condition, before the block')
  assert.doesNotMatch(
    slice('{recordingCapable && recordingStateKnown && (', '</WizardBlock>', 'recording block (known arm)'),
    /onboardingLoading/,
    'the KNOWN arm needs no loading gate: a known projection is already loaded')
})

test('#14907 open P1 (applied at #14918 c16): block 4 describes the SETTING, never filing as a fact', () => {
  // ⛔ The block-4 paragraph asserted filing as a PRESENT FACT ("Tortoise files
  // the sessions … records on this machine …"), which the SAME page contradicts:
  // for claude/codex/cursor the setup prompt says filing is OFF until
  // `export TORTOISE_CAPTURE=1` (`HARNESS_CAPTURE_REQUIRES_OPT_IN`), and nothing
  // is filed for ANY leaf until the recorder in blocks 2/3 is installed — yet
  // block 4 renders where neither has happened. A stale Organization is also
  // told this on a page it reached without connecting anything.
  //
  // Falsifiable three ways: restore the present-fact sentence, drop the `When on`
  // conditional, or drop the per-leaf opt-in clause.
  // TWO arms carry this title (the unknown/error arm and the known arm). The COPY
  // lives in the known arm, so take the SECOND occurrence — slicing from the first
  // silently tested the error line and would assert against the wrong block.
  const firstTitle = mainJsx.indexOf('title="Extract agent sessions into memory"')
  assert.notEqual(firstTitle, -1, 'block 4 moved — re-derive this pin')
  const at = mainJsx.indexOf('title="Extract agent sessions into memory"', firstTitle + 1)
  assert.notEqual(at, -1, 'block 4 no longer has two arms — re-derive this pin')
  const block4 = mainJsx.slice(at, mainJsx.indexOf('</WizardBlock>', at))
  assert.match(block4, /When on, sessions this machine records are filed/,
    'block 4 must describe the SETTING ("When on …"), not assert an observed filing')
  assert.doesNotMatch(block4, /Tortoise files the sessions/,
    'the present-fact sentence claimed filing that has not happened — it must not return')
  // ⛔ The map is keyed by capture SEAM; `wizardConnectHarness` is a chooser LEAF.
  // Asserting the LEAF form (as this pin first did) certified the wrong keying:
  // `HARNESS_CAPTURE_REQUIRES_OPT_IN['codexDesktop']` is `undefined` while
  // `HARNESS_RECORDER['codexDesktop'] === 'codex'`, so the clause silently
  // disappeared on the one leaf whose recorder is gated by the opt-in. The pin
  // now requires the indirection, which is what makes it follow the recorder.
  assert.match(block4, /HARNESS_CAPTURE_REQUIRES_OPT_IN\[HARNESS_RECORDER\[wizardConnectHarness\]\]/,
    'the opt-in clause must index the SEAM-keyed map through HARNESS_RECORDER — a leaf '
    + 'lookup is undefined for codexDesktop and drops the clause on the leaf whose '
    + 'recorder (codex) is the one TORTOISE_CAPTURE gates')
  assert.doesNotMatch(block4, /HARNESS_CAPTURE_REQUIRES_OPT_IN\[wizardConnectHarness\]/,
    'a bare LEAF index must not return — it is the bug, not the fix')
  assert.match(block4, /TORTOISE_CAPTURE=1/,
    'the per-leaf clause names the actual opt-in — a vague "opt in" is not the instruction')
})

test('#14907 open P1 (applied at #14918 c16, placement reversed at c22): the success line claims no recency, sits OUTSIDE the picker gate, and is gated on the pick', () => {
  // (a) "just called" asserted recency the standing Organization-wide edge cannot
  //     support: resume → done → Back → Back renders it with nothing having called.
  // (b) the region sat AFTER the picker gate's `</>)}` , so that same path printed
  //     it with `wizardHarness === null` — against "nothing below the picker until
  //     a harness is picked".
  assert.doesNotMatch(mainJsx, /Success\. Your agent just called Tortoise\./,
    'the recency word is unsupportable by a standing edge — it must not return')
  assert.match(mainJsx, /Success\. Your agent called Tortoise\./,
    'the neutral, non-recency sentence is the shipped one')
  // ⛔ ALL OFFSETS ARE COMPUTED ON COMMENT-STRIPPED TEXT. A comment is not code, and a pin
  // that reads it as code is wrong in both directions: a comment QUOTING the required
  // condition satisfied the positive child assert (measured 12/0 with #14907 P1 restored),
  // and a comment CONTAINING a `</>)}` moved `gateClose` onto the decoy and made the window
  // check red a correct change (measured 11/1). Stripping once, before any offset math,
  // removes the whole class instead of patching each site.
  const code = stripComments(mainJsx)
  const gateOpen = code.indexOf("{wizardHarness && (<>{wizardConnectHarness === 'chatgpt' ? (")
  assert.notEqual(gateOpen, -1, 'the picker gate moved — re-derive this pin')
  // Searched from the gate open, so an earlier region elsewhere in the file cannot be
  // picked up; the role form is matched rather than an exact tag, so added attributes are fine.
  const statusRel = code.slice(gateOpen).search(STATUS_DIV)
  const statusAt = statusRel === -1 ? -1 : gateOpen + statusRel
  assert.notEqual(statusAt, -1, 'the status region vanished — re-derive this pin')
  // The gate's close is the LAST fragment terminator before the nav. Taking the last
  // one keeps the pin off a `</>)}` that sits INSIDE the gate, above its own close (a
  // nested fragment, or the prose above) — the direction a first-match read is exposed
  // to. The residual is the narrow window BETWEEN the close and the region: a terminator
  // introduced there would be taken instead, and both asserts would stay green while
  // `gateClose` names a decoy (measured: 12/0 with one inserted, and the pin only reds
  // once the decoy lands AFTER the region, where `statusAt > gateClose` fails loudly).
  // At this head the literal occurs exactly ONCE in the whole window — the close itself —
  // so there is nothing there to confuse it; that unique count is the invariant to
  // re-check before adding anything between the close and the region. Since #14932 the
  // terminator is followed by the always-mounted status region, and only then by the
  // nav.
  const navAt = code.indexOf('<div className="wizard-nav">', statusAt)
  assert.notEqual(navAt, -1, 'the connect nav moved — re-derive this pin')
  const gateClose = code.lastIndexOf('</>)}', navAt)
  assert.ok(gateClose > gateOpen, 'the picker gate close must follow its open')
  // ⛔ #14918 cycle 22 REVERSES the placement this pin first asserted. Cycle 16
  // fixed (b) by moving the REGION inside the picker gate, which broke the
  // cycle-6 rule stated earlier in this same block of main.jsx: a region gated on the picker
  // mounts in the SAME paint frame as its child whenever the pick is already
  // known (an already-connected Organization → user picks a leaf), so the
  // announcement never fires — the exact case an always-mounted empty region
  // exists for. The requirement is therefore the pair, not the position:
  //   the REGION is mounted unconditionally, never gated on the pick — below, and
  //   the CHILD carries the picker + connection requirement — the next assert.
  assert.ok(statusAt > gateClose,
    'the live connection region must render OUTSIDE the picker gate — inside it, it mounts '
    + 'in the same frame as its child when the pick is already known, so the status '
    + 'announcement never fires (#14918 cycle 22 / the cycle-6 rule)')
  // ⛔ POSITION IS NOT ENOUGH. A region wrapped in a gate of its OWN —
  // `{wizardHarness && (<div role="status">…</div>)}` — closes on `)}`, not on
  // `</>)}`, so `gateClose` still names the fragment's close and `statusAt > gateClose`
  // stays TRUE while the region is pick-gated again: the c16 bug, with every assert
  // green (measured at this head: 12 pass / 0 fail with that wrapper applied). The
  // property this pin is named for is that the region is a DIRECT SIBLING of the
  // picker gate, so assert the absence of anything between them.
  // ── the window: COMMENT-TOLERANT, element-intolerant.
  // A comment moved between the gate and the region leaves the property intact and must
  // NOT fail here, so comments are stripped before the check. An ELEMENT placed there
  // does fail, for a reason worth stating precisely: an ungated `<div>` breaks the `>` in
  // the `:empty` gap rule (index.css), and a gated one re-creates the same-paint
  // regression. The message says both instead of blaming the pick gate for a wrapper that
  // has no gate on it.
  const between = code.slice(gateClose + '</>)}'.length, statusAt)
  // A FRAGMENT wrapper (`<>…</>`) contributes no DOM node, so it leaves the region a direct
  // child and the `:empty` rule intact — it must not read as "an element in the window"
  // (measured 11/1 before this). Only real elements are element-shaped here.
  const betweenBare = stripComments(between).replace(/\{\s*\}/g, ' ').replace(/<\/?>/g, '')
  assert.match(betweenBare, /^\s*$/,
    'only whitespace or comments may sit between the picker gate and the live connection '
    + 'region. An element there means the region is no longer a direct child of '
    + '`.harness-connect` (which silently drops the `:empty` gap cancellation); if that '
    + 'element is gated on the pick, the region also mounts in the same paint frame as its '
    + 'child so the announcement never fires — while `statusAt > gateClose` still holds. '
    + 'observed: ' + JSON.stringify(betweenBare.slice(0, 80)))
  // ⛔ AND A WHITESPACE WINDOW IS NOT THE WHOLE STORY. A gate that encloses BOTH the
  // picker and the region leaves that window pristine: `{wizardHarness && (<div
  // className="harness-pick-area">` … picker … region … `</div>)}` closes on `)}`, so
  // `gateClose` still names the inner `</>)}` and the window is whitespace — while the
  // region is pick-gated again, in the same frame as its child (measured: 12 pass /
  // 0 fail). The container is the boundary that catches it: the FIRST pick gate inside
  // `.harness-connect` must be the picker gate itself.
  // ⛔ WHAT THIS PIN IS: A TRIPWIRE OVER MEASURED SHAPES, NOT A PROOF THAT THE REGION IS
  // UNGATED. Review found four successive spellings that walked through this check, each
  // fixed, and the honest way to end that round is to state the surface instead of chasing
  // the next spelling. Caught, each measured red (11 pass / 1 fail):
  //   {wizardHarness && ( · {(wizardHarness) && ( · {!!wizardHarness && ( ·
  //   {Boolean(wizardHarness) && ( · {wizardHarness ? ( … ) : null   — as a wrapper around
  //   the picker AND the region (this assert), or around the region alone (the window
  //   assert); `{wizardHarness &&` dropped from the child; a bare `{\s*serverHarnessConnected`
  //   gate; an ungated element wrapper in the window; and a pick-dependent ATTRIBUTE on the
  //   region tag (`hidden={!wizardHarness}` etc. — asserted just below).
  //   ⛔ AND THE CAPTION'S OWN FRAME, which the position and window asserts above cannot see:
  //   `{wizardHarness && serverHarnessConnected && (<p className="sr-only">connected</p>)}`
  //   with the caption printed UNGATED beside it (and its paren-free twin, closing on `}`
  //   instead of `)}`), a disjunction that names both operands and requires neither
  //   (`{wizardHarness || serverHarnessConnected ? …}`), a second ungated copy of the sentence
  //   inside the region, and one placed outside it (after `.harness-connect` opens, or inside
  //   `.wizard-nav`). Each measured 12 pass / 0 fail before the caption block below and
  //   11 pass / 1 fail after, and each puts the #14907 P1 sentence on a page with no harness
  //   picked.
  // ⛔ NOT CAUGHT, and this is the measured reason rather than a shrug: a gate whose
  // condition steps through a COMPARISON before its `&&` — `wizardHarness !== null &&`,
  // `typeof wizardHarness !== 'undefined' &&`, `wizardHarness === null ? null : ( … )`. A
  // text pin cannot tell that comparison from the file's own legitimate ones: add `===`/
  // `!==` to the detector and its first match inside `.harness-connect` moves onto the
  // file's own legitimate `className={'harness-surface' + (wizardHarness === s.id …}` idiom,
  // 754 chars BEFORE the picker gate (re-derived on the SHARED stripper's output after the
  // local copy was removed — container 259 453, augmented first match 261 436, picker gate
  // 262 190; the numbers this comment carried before were measured on the local copy, whose
  // output was 4 677 bytes long, and were stale the moment the stripper changed) — so
  // `firstGate === gateOpen` fails and the pin reds CORRECT code. Nor is a gate
  // on a DIFFERENT EXPRESSION caught (`{harnessPickEstablished && (`, the codebase's own
  // derived flag, 12/0 measured), nor a compound condition longer than the 64-char span the
  // detector allows.
  // ⛔ AND IT MUST NOT RED CORRECT CODE EITHER — a false failure here asserts a regression
  // that did not happen, which costs the next author a cycle disproving it. MEASURED GREEN
  // (12 pass / 0 fail): a fragment wrapper around the region (`<>…</>` adds no DOM node, so
  // the region is still a direct child), ANY spelling of the child condition that requires
  // both operands in ANY ORDER — parenthesised, `Boolean(…)`, `!!(…)`, `!== null`, ternary,
  // reordered operands, `aria-live="polite"`, and comments — line, block, JSX `{/* */}` and
  // `{ // }` — anywhere in the window or the region. (The reordered-operand case is green
  // because the child assert reads the caption's OWN enclosing expression, never the order
  // the operands happen to be written in: `{serverHarnessConnected && wizardHarness && (`
  // renders the same DOM and closes on nothing, so it is the requirement, not a regression.)
  // The caption is matched by CLASS TOKEN, because a literal `className="wizard-caption"`
  // red-ed `className="wizard-caption dim"`, `"dim wizard-caption"`, `{'wizard-caption'}`
  // and a template literal at 11/1 each; and a SECOND, differently worded caption that is
  // itself correctly gated is not a violation at all — the count that red-ed it has been
  // replaced by the counted SENTENCE, which is the property the P1 names.
  // → What still needs a JSX AST, not a better regex, is filed as #14941 rather than papered
  // over here. This pin stays a tripwire over measured shapes, in both directions, and it
  // says so instead of implying a proof.
  const connectAt = code.lastIndexOf('<div className="harness-connect">', gateOpen)
  assert.ok(connectAt !== -1 && connectAt < gateOpen,
    'the connect container must open before the picker gate — re-derive this pin')
  // Any `{`-headed expression that reaches `wizardHarness` within a short span and then
  // continues into `&&` or `?` counts as a gate on it. `&&`-only let a ternary and a wrapped
  // call through at 12/0; comparisons are excluded on purpose — see the scope note above.
  const PICK_GATE = /\{\s*[^{}]{0,64}?wizardHarness\s*\)*\s*(?:&&|\?)/
  const firstGateRel = code.slice(connectAt).search(PICK_GATE)
  assert.equal(firstGateRel === -1 ? -1 : connectAt + firstGateRel, gateOpen,
    'the first gate on `wizardHarness` inside .harness-connect must be the picker gate '
    + 'itself — an earlier one wraps the region together with the picker, which gates the '
    + 'region on the pick (same paint frame as its child, so no announcement) while the '
    + 'window between the two stays whitespace-only. Scope: this reads the CONDITION, so '
    + 'parens/negation/whitespace variants are caught; a gate written with a DIFFERENT '
    + 'identifier is a different expression and is not caught (see the comment above)')
  // ⛔ COMMENTS STRIPPED. `region` is source TEXT: left raw, a JSX comment sitting inside
  // the region that merely QUOTES the required condition satisfied the positive assert while
  // the shipped code needed only the connection (measured 12 pass / 0 fail with #14907 P1
  // back). The negative assert below likewise has to tolerate whitespace between `{` and the
  // identifier, or `{ serverHarnessConnected && (` escapes it by one space.
  // ⛔ THE REGION TAG ITSELF MUST NOT DEPEND ON THE PICK. An attribute gate keeps the
  // region out of the a11y tree until a harness exists, so picking a leaf exposes it in the
  // same paint frame as its child — the same regression as wrapping it, reached through an
  // attribute rather than a wrapper (measured 12/0 before this assert: `hidden={!wizardHarness}`,
  // `aria-hidden={!wizardHarness}`, and a pick-dependent `style` all walked through).
  const regionTag = code.slice(statusAt, code.indexOf('>', statusAt) + 1)
  assert.doesNotMatch(regionTag, /wizardHarness/,
    'the live connection region TAG must not depend on the pick — an attribute gate '
    + '(`hidden={!wizardHarness}`, `aria-hidden={!wizardHarness}`, a pick-dependent style) '
    + 'keeps the region out of the a11y tree until a harness exists, so its exposure lands '
    + 'in the same paint frame as its child and the announcement never fires. observed tag: '
    + JSON.stringify(regionTag))
  const region = code.slice(statusAt, navAt)
  // ⛔ THE CAPTION IS THE THING THAT IS GATED — anchor on the SENTENCE, then read the frame
  // it renders in. Not a spelling, not an ORDER, and not a class literal. Three earlier
  // versions failed here, all measured:
  //   - a spelling regex red-ed four semantically identical rewrites (11/1 each);
  //   - an order check (`pickAt < connAt`) proved only that *some* gated form exists
  //     somewhere in the region, so a gate kept verbatim around a sibling element while the
  //     caption printed UNGATED stayed 12/0 — a false PASS on the exact #14907 P1 sentence;
  //   - a region-scoped identifier check plus a region-scoped count left the same class of
  //     holes: a paren-free sibling gate (`… && <p className="sr-only">…</p>}`) keeps
  //     `wizardHarness`/`serverHarnessConnected` in the window and closes with `}` rather
  //     than `)}` (12/0), a disjunction that requires NEITHER operand
  //     (`{wizardHarness || serverHarnessConnected ? …}`) names both and closes on nothing
  //     (12/0), and a second ungated copy of the sentence placed OUTSIDE this region slice
  //     (right after `.harness-connect` opens, or inside `.wizard-nav`) is a copy all the
  //     same (12/0).
  // So: the sentence is counted over the WHOLE comment-stripped file, it must sit inside the
  // always-mounted region, and the `{` that encloses its caption must name BOTH operands
  // with no `}` (a gate that already closed) and no `||` (a gate that requires neither).
  // That is order-free and conjunction-explicit, so parenthesised, `Boolean(…)`, `!!(…)`,
  // `!== null`, ternary, reordered operands and a JSX/line comment all stay green.
  const structural = region.replace(/\{\s*\}/g, ' ')   // JSX comment residue, after stripping
  const SENTENCE = /Success\. Your agent called Tortoise\./g
  // ⛔ FILE-WIDE, not region-scoped: the pinned property is "that sentence never renders
  // without a harness picked", and a copy placed elsewhere in the file renders it just the
  // same. Measured 12/0 both ways when this count ran over `region` alone.
  assert.equal((code.match(SENTENCE) || []).length, 1,
    'the connected sentence must appear EXACTLY ONCE in main.jsx (comments stripped) — a '
    + 'second occurrence renders with no harness picked wherever it is placed (#14907 P1)')
  const sentenceAt = structural.search(SENTENCE)
  assert.notEqual(sentenceAt, -1,
    'the connected sentence must render from INSIDE the always-mounted region — outside it, '
    + 'the region mounts in the same paint frame as its child and the announcement never fires')
  // Nearest `<p` before the sentence, matched by CLASS TOKEN. An exact
  // `className="wizard-caption"` literal red-ed four ordinary correct-code edits at 11/1
  // (`className="wizard-caption dim"`, `"dim wizard-caption"`, `{'wizard-caption'}`, a
  // template literal) in a file that uses the braced className idiom 40 lines away.
  const CAPTION_TAG = /<p\b(?=[^>]*\bwizard-caption\b)[^>]*>/
  const capAt = structural.lastIndexOf('<p', sentenceAt)
  assert.notEqual(capAt, -1,
    'the caption element carrying the sentence vanished — re-derive this pin')
  const captionTag = structural.slice(capAt, structural.indexOf('>', capAt) + 1)
  assert.match(captionTag, CAPTION_TAG,
    'the sentence must render inside the `wizard-caption` element (index.css:743 pins its '
    + 'margin:0, which is what keeps the `:empty` gap cancellation at one gap). observed tag: '
    + JSON.stringify(captionTag))
  const openAt = structural.lastIndexOf('{', capAt)
  assert.notEqual(openAt, -1,
    'the expression containing the caption vanished — re-derive this pin')
  const cond = structural.slice(openAt, capAt)
  assert.match(cond, /wizardHarness/,
    'the caption inside the always-mounted region must itself require a picked harness — '
    + 'otherwise #14907 P1 returns and the sentence prints on a page where no harness has '
    + 'been picked. observed condition: ' + JSON.stringify(cond.slice(0, 160)))
  assert.match(cond, /serverHarnessConnected/,
    'the caption inside the always-mounted region must itself require the connection — '
    + 'otherwise the line never appears. observed condition: ' + JSON.stringify(cond.slice(0, 160)))
  assert.doesNotMatch(cond, /\}/,
    'the gate closed BEFORE the caption, so the caption renders ungated: the expression above '
    + 'it gates some other element, and the sentence prints with no harness picked '
    + '(#14907 P1). A `)}`-only negative missed the paren-free form `… && <p className="sr-only">'
    + '…</p>}` at 12/0, which is why this rejects any `}`. observed condition: '
    + JSON.stringify(cond.slice(0, 160)))
  assert.doesNotMatch(cond, /\|\|/,
    'the caption must be gated by a CONJUNCTION of the pick and the connection — a '
    + 'disjunction (`{wizardHarness || serverHarnessConnected ? …}`) names both operands and '
    + 'requires neither, so the sentence prints whenever the server edge exists with no '
    + 'harness picked (#14907 P1). observed condition: ' + JSON.stringify(cond.slice(0, 160)))
  // What must NOT appear is the pick NEGATED (which is how a connection-only gate can look
  // pick-dependent): `wizardHarness === null`, `!wizardHarness`, `Boolean(!wizardHarness)`.
  // This is the one shape the frame check above cannot separate from the requirement — it
  // names both operands and closes on nothing — so it stays an explicit negative.
  const regionBody = region.slice(region.indexOf('>') + 1)
  assert.doesNotMatch(regionBody, /wizardHarness\s*(?:===|==)\s*null|!\s*wizardHarness|Boolean\s*\(\s*!\s*wizardHarness/,
    'the pick must be REQUIRED, not negated — `wizardHarness === null`, `!wizardHarness` and '
    + '`Boolean(!wizardHarness)` make the caption depend on NOT having a pick, which is how a '
    + 'connection-only gate can be made to look pick-aware')
  assert.doesNotMatch(region, /\{\s*serverHarnessConnected\s*&&\s*\(/,
    'a bare connection gate must not return — it prints the sentence with no harness picked, '
    + 'which is the #14907 P1 bug rather than its fix')
})

test('#14907 P2-6 (applied at #14918 c18): the capture disclosure survives on the Settings mount', () => {
  // ⛔ Moving the disclosure to the harness step made it WIZARD-ONLY. Settings →
  // Memory sources — which #14907 keeps as "the only way to change recording
  // later" — then rendered the promise NOWHERE, and the three teach-human leaves
  // (claude-desktop, claude-web, chatgpt) render it nowhere either, because block
  // 4 requires a recorder.
  //
  // Counted, not sliced: there must be exactly TWO render sites — block 4 (the
  // wizard, where recording is decided) and MemorySources (Settings, and the only
  // one the teach-human leaves reach) — and the MemorySources one must be guarded
  // off the wizard mount so each surface shows at most one. Falsifiable: delete the
  // restored paragraph and the count drops to 1.
  const sites = mainJsx.match(/className="dim small integration-disclosure"/g) || []
  assert.equal(sites.length, 2,
    'exactly two disclosure render sites: block 4 (harness step) and MemorySources '
    + '(Settings + the teach-human leaves). Got ' + sites.length)
  const guardAt = mainJsx.indexOf('{surface !== DEMAND_SURFACE_WIZARD && (')
  assert.notEqual(guardAt, -1, 'the MemorySources disclosure must be guarded off the wizard mount')
  const afterGuard = mainJsx.slice(guardAt, guardAt + 400)
  assert.match(afterGuard, /className="dim small integration-disclosure"/,
    'the guarded arm must be the disclosure itself')
  assert.match(afterGuard, /Captured sessions are filed to your Organization/,
    'the disclosure TEXT must be present, not just its class name')
})

test('#14918 c20: the capture claim is asked for the RECORDER seam, never the chooser leaf', () => {
  // ⛔ The call-site half of the leaf-vs-seam fix, and the half that a
  // derivation-only pin cannot see: `captureStatusForHarness` builds
  // `session_capture_receipt_${harness}` from whatever it is handed, and the
  // server writes those keys only for its registered capture values (no
  // `codexDesktop`). Calling it with `wizardHarness` therefore read a key nothing
  // writes and froze the done screen at "Session capture is not yet observed."
  // forever, on the one leaf whose recorder files under `codex`.
  //
  // Falsifiable: passing `wizardHarness` straight in reds this (it reds on the
  // bare-leaf call), and dropping the `|| wizardHarness` fallback reds the first
  // assertion.
  assert.match(mainJsx, /const captureHarness = HARNESS_RECORDER\[wizardHarness\] \|\| wizardHarness/,
    'the claim must be resolved through the recorder map, with the leaf as fallback '
    + 'so every leaf that IS its own seam is unchanged')
  assert.match(mainJsx, /captureClaimForHarness\(onboarding, captureHarness\)/,
    'captureClaimForHarness must receive the resolved seam, not the leaf')
  assert.doesNotMatch(mainJsx, /captureClaimForHarness\(onboarding, wizardHarness\)/,
    'a bare-leaf claim is the bug: the leaf is not a state key the server writes')
  assert.match(mainJsx, /captureStatusLabelForHarness\(onboarding, captureHarness\)/,
    'the status label must be resolved the same way — two derivations of one fact '
    + 'must not disagree about which key they read')
})
