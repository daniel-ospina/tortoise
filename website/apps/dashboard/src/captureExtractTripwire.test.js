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

const here = dirname(fileURLToPath(import.meta.url))
const mainJsx = readFileSync(join(here, 'main.jsx'), 'utf8')
const indexCss = readFileSync(join(here, 'index.css'), 'utf8')

// The harness page's live region, located by ROLE *and* the `div` tag. The `div` is
// load-bearing, not cosmetic: `main.jsx` holds TEN `role="status"` elements (`<span
// class="sr-only" role="status">` at :1440/:9887/:9897/:11577, `<p … role="status">` at
// :9624/:10984/:11875/:13320/:13589, plus the region itself at :10695), and the two that can
// actually come first in this helper's slice are :9887 and :9897 — both AFTER the
// `wizardStep === 2` offset the caption caller searches from. A tag-agnostic search therefore
// re-anchors to a `.sr-only` step announcer instead of the region and reds the caption
// assertion with "the success line is the org-scope sentence" — loud, but mis-diagnosed.
// What IS tolerated is the ATTRIBUTES on that div: `<div role="status" aria-live="polite">`
// (or `aria-atomic`) is an a11y IMPROVEMENT and must not read as "the region vanished" —
// a false diagnosis on correct code that a future author would spend a cycle disproving.
const STATUS_DIV = /<div\b[^>]*\brole="status"/
function statusRegionAt(from = 0) {
  const rel = mainJsx.slice(from).search(STATUS_DIV)
  return rel === -1 ? -1 : from + rel
}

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
  // (b) the region sat AFTER the picker gate's `</>)}`, so that same path printed it with
  //     `wizardHarness === null` — against "nothing below the picker until a harness is picked".
  assert.doesNotMatch(mainJsx, /Success\. Your agent just called Tortoise\./,
    'the recency word is unsupportable by a standing edge — it must not return')
  assert.match(mainJsx, /Success\. Your agent called Tortoise\./,
    'the neutral, non-recency sentence is the shipped one')

  const gateOpen = mainJsx.indexOf("{wizardHarness && (<>{wizardConnectHarness === 'chatgpt' ? (")
  assert.notEqual(gateOpen, -1, 'the picker gate moved — re-derive this pin')
  // The region is located from the picker gate by ROLE: `<div role="status" aria-live="polite">`
  // is an a11y improvement and must not read as "the region vanished". The `div` tag itself is
  // pinned on purpose — see STATUS_DIV above (several other `role="status"` elements exist).
  const statusRel = mainJsx.slice(gateOpen).search(/<div\b[^>]*\brole="status"/)
  const statusAt = statusRel === -1 ? -1 : gateOpen + statusRel
  assert.notEqual(statusAt, -1, 'the status region vanished — re-derive this pin')
  const navAt = mainJsx.indexOf('<div className="wizard-nav">', statusAt)
  assert.notEqual(navAt, -1, 'the connect nav moved — re-derive this pin')

  // ── the picker gate's close ────────────────────────────────────────────────────────────
  // The LAST `</>)}` before the region whose remainder is only whitespace or comment text.
  // Scanning for the last that SATISFIES the window — rather than plain `lastIndexOf` —
  // means a `</>)}` quoted inside a comment cannot be mistaken for the close and cannot red
  // a correct change (measured: it did, at 11/1, before this).
  const OPENERS = /\{\s*\/\*[\s\S]*?\*\/\s*\}|\{\s*\/\/[^\n]*\n?\s*\}|^[ \t]*\/\/[^\n]*$/gm
  const onlyTrivia = (t) => t.replace(OPENERS, '').replace(/<\/?>/g, '').trim() === ''
  let gateClose = -1
  for (let p = mainJsx.lastIndexOf('</>)}', statusAt); p > gateOpen; p = mainJsx.lastIndexOf('</>)}', p - 1)) {
    if (onlyTrivia(mainJsx.slice(p + '</>)}'.length, statusAt))) { gateClose = p; break }
  }
  // ⛔ THIS IS THE ASSERT THAT CATCHES THE c16 PLACEMENT, and it is the only one that can.
  // A review measured that the old `statusAt > gateClose` was UNFIREABLE: `gateClose` is found by
  // searching BACKWARD from `statusAt`, so it is `≤ statusAt` by construction and the assert
  // could never fail — a dead guard reported as evidence. It is gone. What actually
  // discriminates is the search itself: the close must exist with nothing but whitespace or
  // comment text between it and the region. Put the region INSIDE the gate and no such close
  // exists (`gateClose` stays -1); re-gate the region below the close and the window is no
  // longer trivia. Both measured red at 11/1, with the message below.
  assert.ok(gateClose !== -1,
    'the live connection region must render OUTSIDE the picker gate: no `</>)}` closes the '
    + 'picker gate before it with only whitespace/comments in between, which means the region is '
    + 'inside the gate (it mounts in the same frame as its child when the pick is already known, '
    + 'so the status announcement never fires — #14918 cycle 22 / the cycle-6 rule), or a gate '
    + 'opened between the close and the region')
  // ── the region's own tag must not depend on the pick, on the connection, or remount ──
  // `hidden={!wizardHarness}` / `aria-hidden={!wizardHarness}` / a pick-dependent style all
  // keep the region out of the a11y tree until a harness exists, so its exposure lands in the
  // same paint frame as its child (measured 12/0 before this assert).
  const regionTag = mainJsx.slice(statusAt, mainJsx.indexOf('>', statusAt) + 1)
  // Both conjuncts, not just the pick: `hidden={!serverHarnessConnected}` / `aria-hidden=…` /
  // a connection-dependent `style` is the SAME same-frame regression reached through the other
  // operand — and unlike a pick-gated attribute it is NOT self-announcing, because the picker
  // still works (measured 12/0 while this assert named only `wizardHarness`).
  // ⛔ `wizardConnectHarness` is `wizardHarness` under an identity alias (main.jsx:9365), so the
  // identifier list must name the alias too or a state expression spelled through it walks
  // through (measured 12/0).
  // ⛔ The other axis is not the condition but the ATTRIBUTE, and naming identifiers alone does
  // not cover it — each of these leaves the file GREEN while the announcement never fires
  // (all measured 12/0 against a pin that named only the two state identifiers):
  //   · `key={wizardConnectHarness}` / `key={activeFamily && activeFamily.id}` — a changed
  //     `key` UNMOUNTS and remounts the region, so the new node mounts WITH its child: the
  //     exact one-frame commit this pin exists to prevent;
  //   · `aria-hidden="true"` / `aria-hidden={!x}` — removes the region from the a11y tree;
  //   · `aria-live="off"` — silences the region while leaving it perfectly visible.
  // Only a DYNAMIC key can change, so `key={` is what is forbidden and a constant
  // `key="connect-status"` stays green. `aria-hidden` is forbidden unless the expression is
  // provably non-hiding (`false`, `null`, `undefined` — React omits the attribute for those), so
  // `aria-hidden="false"` / `{false}` / `{"false"}` / `{null}` stay green, while a BARE
  // `aria-hidden` (JSX boolean shorthand ⇒ true) and `aria-hidden = "true"` (spaces around `=`)
  // red — both measured green before this arm was widened. `(?<![\w-])` keeps `data-key` /
  // `data-hidden` out of the check (`.`, so a VALUE named `.hidden` — `data-hidden={mark.hidden}`
  // — is not an attribute and stays green; measured 11/1 before the `.`). `aria-live` is an
  // ALLOW-LIST, not an "off" blocklist: a
  // literal `polite`/`assertive` in either quote style (bare or inside `{}`) is the tolerated
  // improvement, and everything else reds — `aria-live="off"`, `aria-live='off'`,
  // `aria-live={"off"}` (measured 12/0 when only the quoted forms were matched) and a DYNAMIC
  // expression (`aria-live={liveMode}`) that can resolve to `off` at runtime.
  // ⛔ `style=` is forbidden WHOLE (both `style={{ … }}` and `style="…"`): `style={{ display:
  // 'none' }}` / `style={{ visibility: 'hidden' }}` / `style='display:none'` each measured 12/0
  // against a pin that named only state identifiers, and styling this bare tag has no benign
  // purpose — it is a hide-or-move edit and must be re-derived.
  assert.doesNotMatch(
    regionTag,
    /(?<![\w-])key\s*=\s*\{|(?<![\w-])style\s*=|(?<![\w.-])(?:hidden|inert)\b|(?<![\w-])aria-hidden\b(?!\s*=\s*(?:["']?false["']?|\{\s*(?:["']?false["']?|null|undefined)\s*\}))|aria-live\b(?!\s*=\s*(?:"(?:polite|assertive)"|'(?:polite|assertive)'|\{\s*["'](?:polite|assertive)["']\s*\}))|wizardHarness|wizardConnectHarness|serverHarnessConnected/i,
    'the live connection region TAG must not depend on the pick OR the connection, must not be '
    + 'remounted by a changing `key`, must not be `hidden` / `inert` / `aria-hidden`, must not '
    + 'carry a `style=` attribute, and must not silence itself by setting `aria-live` to anything '
    + 'but a literal polite/assertive — a pick- or connection-dependent attribute, or a key that '
    + 'changes on the pick, keeps the region out of the a11y tree until then (or mounts a NEW node '
    + 'with its child already present), so its exposure lands in the same paint frame as the child '
    + 'and the announcement never fires. observed tag: ' + JSON.stringify(regionTag))
  // ── the empty region must stay in the a11y tree, which is a CSS promise ───────────────
  // The fix works because the region is mounted EMPTY before its child arrives, and the only
  // rule that touches it while empty is this `:empty` gap cancellation. Nothing pins that rule,
  // and the natural next edit — make the 25.6px of dead space above the nav go away completely —
  // is `display: none`, which removes the region from the a11y tree and puts its child back in
  // the same frame. `margin` is safe (it cannot), so the pin forbids only the declarations that
  // can, and reds if the rule is renamed away entirely.
  // ⛔ The scan is over the WHOLE stylesheet, not the first matching rule: CSS applies the LAST
  // matching declaration, so a later rule that hides the region would win while a `match(...)[0]`
  // check read the earlier, harmless one. Both appended shapes below were measured GREEN against
  // a first-match pin (each now red): a second `:empty` rule, and a dual selector that needs no
  // `:empty` at all. Comments are STRIPPED for the scan — they are inert CSS, so a comment that
  // merely mentions `display: none` must not red, and stripping also closes the
  // `display /*x*/: none` spelling. The selector tolerates an unquoted attribute and a missing
  // `div`, both of which are real spellings of a rule that hides this element.
  // ⛔ NOT caught, and this is the declared residual: a selector that matches the region WITHOUT
  // naming `role` at all (`.harness-connect > div:empty`, `div[role]`, `div:not(.wizard-nav)`).
  // Deciding those needs a cascade-aware matcher (jsdom `matches()`), which cannot be run in a
  // checkout with no `node_modules` — so it is #14941's structural work, not something this text
  // pin should pretend to do.
  const indexCssNoComments = indexCss.replace(/\/\*[\s\S]*?\*\//g, '')
  // EVERY `:empty` rule for the region, and the EFFECTIVE margin, not the first match: CSS
  // applies the LAST matching declaration, so a later rule — or a second `margin:` in the same
  // block — overrides the cancellation while a `match(...)[0]` read the earlier, harmless one.
  // All of these measured 12/0 against the first-match body assert: appended
  // `:empty { margin: 0 }`, appended `:empty { margin: -1.6rem 0 }`, appended
  // `:empty { margin-top: 0 }`, appended `:empty { margin-bottom: 0 }`, an in-rule
  // `margin: -0.8rem 0; margin: 0`, and the SELECTOR-LIST form `:empty, .connect-build { margin: 0 }`.
  // ⛔ The selector is matched the way the hiding scan below matches it — the rule's selector LIST
  // is split on `,`, and ANY part that names `.harness-connect > div[role=status]:empty` (either
  // quote style, padding inside the brackets, no spaces around `>`, optional ` i` flag) selects the
  // body: a comma-joined override is the most ordinary CSS shape there is, and the literal spelling
  // let it through at 12/0.
  // ⛔ The fold is over the shorthand, the block-axis shorthand, and the longhands (both the
  // physical and the logical ones — `margin-block` IS top/bottom in this dashboard's only writing
  // mode), in file order, and a trailing `!important` is stripped before the value is read
  // (`margin: -0.8rem 0 !important` computes to the same margin and must not red, while
  // `margin: 0 !important` still does). So only the EFFECTIVE value has to be right and an
  // equivalent spelling (`margin-top`/`margin-bottom`, `margin: -0.8rem`, 3-value) stays green.
  // Trailing pseudo-classes are READ (`:empty:hover { margin: 0 }` is a hover-only regression and
  // measured 12/0 when the fragment stopped at `:empty`).
  // ⛔ NO CASCADE ARITHMETIC, AND THE SCAN COVERS EVERY STATE. Two revisions of this assert tried to
  // COMPUTE the effective margin, and both were measurably wrong. A file-order fold reported -0.8rem
  // while an `!important` declaration ABOVE the rule made the real margin 0 (12/0, the dead-space
  // regression live). A literal `:empty`-only selector then missed the SAME element one state later:
  // `.harness-connect > div[role="status"] { margin: 0 !important }` — importance beats specificity,
  // so it wins from outside the `:empty` rule — also 12/0.
  // So this arm does not model the cascade at all. It states an invariant the cascade cannot launder:
  // in EVERY rule whose selector NAMES this element (any state, any pseudo-class), every block-axis
  // margin declaration must be `-0.8rem` on both sides, and a reset (`all:`) is a disagreement by
  // definition. Position, order and `!important` then need no semantics, because no declaration is
  // allowed to disagree in the first place. That is the same trade the JSX arm below makes: pin the
  // text, declare the surface — not "compute the winner".
  const remValue = (token) => {
    // A ZERO is a zero in any unit (`0px`, `0em`, `0%` all measured 11/1 as false REDs before this).
    if (/^[+-]?0+(?:\.0*)?(?:[a-z%]+)?$/i.test(token)) return 0
    // Non-zero values must be `rem`: `-0.8re` is not a unit a browser accepts, so it DROPS — reading
    // it as -0.8rem is the one direction that must fail closed.
    const m = /^([+-]?(?:\d+\.?\d*|\.\d+))rem$/i.exec(token)
    return m ? Number(m[1]) : null
  }
  const REGION_NAMING_SELECTOR = /(?:div)?\[\s*role\s*=\s*["']?status["']?/i
  const EMPTY_REGION_SELECTOR = /^\.harness-connect\s*>\s*div\[\s*role\s*=\s*["']?status["']?(?:\s+i)?\s*\]\s*:\s*empty(?:\s*:\s*[\w-]+(?:\([^)]*\))?)*$/i
  // Depth-aware and LOOPING: `:is(:is(.harness-connect))` is the same wrapper spelling once more, and
  // the paren-blind single-pass version left it wrapped — so a nested wrapper red the container as
  // "premise gone" (measured 11/1) while the CSS was equivalent.
  const unwrapShape = (sel) => {
    let out = sel.trim()
    for (;;) {
      const m = /^:(?:is|where)\(/i.exec(out)
      if (!m) return out
      let depth = 0
      let end = -1
      for (let i = m[0].length - 1; i < out.length; i += 1) {
        if (out[i] === '(') depth += 1
        else if (out[i] === ')') {
          depth -= 1
          if (depth === 0) { end = i; break }
        }
      }
      if (end !== out.length - 1) return out
      out = out.slice(m[0].length, end).trim()
    }
  }
  // ⛔ The LAST compound decides, not the whole selector. A DESCENDANT rule
  // (`.harness-connect > div[role="status"] .wizard-caption { padding-block: 0.8rem }`) merely
  // contains the fragment; reading it as a declaration on the region reds correct code (measured
  // 11/1 where the parent was 12/0, and `index.css` already ships `.wizard-caption { margin: 0 }`).
  // An ANCESTOR anchor still ends with the fragment, so it is still read.
  // BRACKET- AND PAREN-AWARE, not a split: `div[role = "status"]` and `div[role="status" i]` split
  // INSIDE the brackets, so the last token became `"status"]` / `i]` and the whole spacing arm went
  // blind to those spellings — a defect the previous revision introduced, measured (cfd8c28 11/1
  // RED, its parent df52762 12/0 GREEN on `[role="status" i] { min-height: 1.6rem }`).
  const lastCompound = (sel) => {
    let depth = 0
    let cut = 0
    for (let i = 0; i < sel.length; i += 1) {
      const ch = sel[i]
      if (ch === '[' || ch === '(') depth += 1
      else if (ch === ']' || ch === ')') depth -= 1
      else if (depth === 0 && /[\s>+~]/.test(ch)) cut = i + 1
    }
    return sel.slice(cut).trim()
  }
  // ⛔ And the LIST split must be depth-aware too: `:is(.wizard-nav, .wizard-nav-actions)` is ONE
  // selector, but a plain `split(',')` cut it in two — the second half lost its `.harness-connect`
  // prefix, so the nav premise never saw the rule (measured 12/0).
  const splitSelectorList = (sel) => {
    const out = []
    let depth = 0
    let start = 0
    for (let i = 0; i < sel.length; i += 1) {
      const ch = sel[i]
      if (ch === '[' || ch === '(') depth += 1
      else if (ch === ']' || ch === ')') depth -= 1
      else if (ch === ',' && depth === 0) {
        out.push(sel.slice(start, i))
        start = i + 1
      }
    }
    out.push(sel.slice(start))
    return out
  }
  const declaresOnRegion = (sel) => REGION_NAMING_SELECTOR.test(lastCompound(sel))
  // A `:not(...:empty)` that comes AFTER the fragment says "not while empty" and cannot reach the
  // gap; one on an ANCESTOR (`.harness-connect:not(:empty) > …`) is not a negation of this element,
  // which is why the test is anchored at the fragment rather than scanned over the whole part.
  const negatesEmpty = (sel) => {
    const at = sel.search(REGION_NAMING_SELECTOR)
    return at !== -1 && /:not\(\s*[^)]*:empty/i.test(sel.slice(at))
  }
  const regionRules = [] // { body, empty } — every rule that NAMES the element, any state
  for (const [, selectors, body] of indexCssNoComments.matchAll(/([^{}]*)\{([^}]*)\}/g)) {
    const parts = splitSelectorList(selectors).map((one) => one.trim())
    if (!parts.some((one) => REGION_NAMING_SELECTOR.test(one))) continue
    // Two flags, deliberately different:
    //   `empty`        — the STRICT literal shape, used by the "cancels the gap" summary assert;
    //   `reachesEmpty` — "this selector can apply while the region is empty", used by every value
    //                    check. A rule that just omits `:empty` (`.harness-connect >
    //                    div[role=status] { min-height: 1.6rem }`) still applies to the empty region
    //                    and measured 12/0 when the value arms required the literal `:empty` — the
    //                    same mistake the margin arm already closed for `margin: 0 !important`.
    // The ONE exception is a tail that negates the empty state (`:empty:not(:empty)`), which cannot
    // reach it; an earlier `:not(` blanket guard over-corrected, exempting `:empty:not(.x)` (a real
    // hole, 12/0) and calling a correct `:empty:not(.x) { margin: -0.8rem 0 }` "no rule cancels the
    // gap" (a false RED with a false message).
    const reachesEmpty = (one) => declaresOnRegion(one) && !negatesEmpty(one)
    regionRules.push({
      body,
      empty: parts.some((one) => EMPTY_REGION_SELECTOR.test(unwrapShape(one)) && reachesEmpty(one)),
      reachesEmpty: parts.some(reachesEmpty),
    })
  }
  const emptyRegionMargins = [] // { prop, value, top, bottom } — one per declaration, all rules
  const resettingRegionDecls = [] // `all:` — resets the block axis without naming it
  const emptyRegionFinal = [] // { top, bottom } per `:empty` rule, last declaration in the block wins
  for (const { body, empty, reachesEmpty } of regionRules) {
    // The margin arm follows the SAME rule as the spacing arm: a DESCENDANT rule
    // (`.harness-connect > div[role="status"] .wizard-caption { margin: 0 }`) merely contains the
    // fragment and is not a declaration ON the region — it redded correct code (measured 11/1).
    if (!reachesEmpty) continue
    const rule = { top: undefined, bottom: undefined }
    for (const decl of body.split(';')) {
      const colon = decl.indexOf(':')
      if (colon === -1) continue
      const prop = decl.slice(0, colon).trim().toLowerCase()
      const value = decl.slice(colon + 1).replace(/\s*!\s*important\s*$/i, '').trim()
      if (prop === 'all') {
        resettingRegionDecls.push({ prop, value })
        continue
      }
      if (!/^margin(-block|-top|-bottom|-block-start|-block-end)?$/.test(prop)) continue
      const parts = value.split(/\s+/).map(remValue)
      const one = { prop, value, top: undefined, bottom: undefined }
      if (prop === 'margin' || prop === 'margin-block') {
        one.top = parts[0]
        one.bottom = parts.length >= (prop === 'margin' ? 3 : 2)
          ? parts[prop === 'margin' ? 2 : 1]
          : parts[0]
      } else if (prop === 'margin-top' || prop === 'margin-block-start') {
        one.top = parts[0]
      } else {
        one.bottom = parts[0]
      }
      emptyRegionMargins.push(one)
      if (empty) {
        if (one.top !== undefined) rule.top = one.top
        if (one.bottom !== undefined) rule.bottom = one.bottom
      }
    }
    if (empty) emptyRegionFinal.push(rule)
  }
  const disagreeing = emptyRegionMargins.filter((d) => (d.top !== undefined && d.top !== -0.8)
    || (d.bottom !== undefined && d.bottom !== -0.8)).concat(resettingRegionDecls)
  // A NON-MARGIN block-axis declaration on the region restores the same dead space, so it is held to
  // ZERO the same way: `padding-block: 0.8rem` and `min-height: 1.6rem` on the empty region both
  // measured 12/0 against an arm that only read margins.
  const SPACING_PROPS = /^(?:padding|padding-block|padding-block-start|padding-block-end|padding-top|padding-bottom|height|min-height|max-height|block-size|min-block-size|max-block-size|border-top|border-bottom|border-block|border-block-start|border-block-end|border-top-width|border-bottom-width|border-block-width|border-block-start-width|border-block-end-width)$/
  const SIZE_PROPS = /^(?:height|min-height|max-height|block-size|min-block-size|max-block-size)$/
  const spacingOffenders = []
  for (const { body, reachesEmpty } of regionRules) {
    // Every rule that can apply while the region is EMPTY — not only the ones that spell `:empty`.
    if (!reachesEmpty) continue
    for (const decl of body.split(';')) {
      const colon = decl.indexOf(':')
      if (colon === -1) continue
      const prop = decl.slice(0, colon).trim().toLowerCase()
      const value = decl.slice(colon + 1).replace(/\s*!\s*important\s*$/i, '').trim()
      if (!SPACING_PROPS.test(prop)) continue
      // ⛔ POSITIONAL, like the margin arm: reading only the FIRST token let
      // `padding-block: 0 0.8rem`, `padding: 0 0 0.8rem` and `padding: 0 0 0.8rem 0` through at 12/0
      // while their mirror forms red — an accident of token order, not a decision.
      const t = value.split(/\s+/)
      const sides = []
      if (prop === 'padding') {
        sides.push(t[0], t.length >= 3 ? t[2] : t[0])
      } else if (prop === 'padding-block') {
        sides.push(t[0], t.length >= 2 ? t[1] : t[0])
      } else if (prop === 'padding-top' || prop === 'padding-block-start') {
        sides.push(t[0])
      } else if (prop === 'padding-bottom' || prop === 'padding-block-end') {
        sides.push(t[0])
      } else if (SIZE_PROPS.test(prop)) {
        sides.push(/^(?:auto|none)$/i.test(value) ? '0' : t[0])
      } else {
        // a border shorthand: the first length is the width of every side the property sets
        sides.push(/^(?:none)$/i.test(value) ? '0' : t.find((one) => remValue(one) !== null) || t[0])
      }
      if (sides.some((side) => remValue(side) !== 0)) spacingOffenders.push({ prop, value })
    }
  }
  assert.ok(emptyRegionFinal.some((r) => r.top === -0.8 && r.bottom === -0.8),
    'no rule in the literal `.harness-connect > div[role="status"]:empty` shape cancels the gap '
    + 'any more — re-derive this pin, or re-spell the rule: the region must stay mounted and EMPTY '
    + '(a region mounted with its child is announced by nothing) and its one 1.6rem gap must be '
    + 'cancelled with `-0.8rem` on BOTH sides. A single-argument `:is()`/`:where()` wrapper IS read; '
    + 'anything further out is not. rules matched: ' + JSON.stringify(emptyRegionFinal))
  assert.deepEqual(disagreeing, [],
    'every block-axis margin declaration in a rule that NAMES the live region (any state) must '
    + 'cancel the same single 1.6rem rhythm — `-0.8rem` on top AND bottom — and nothing may reset '
    + 'it. A different value IS the regression: `margin: 0` restores 25.6px of dead space above the '
    + 'nav on the state every user sees first, an over-cancel pulls the nav up, and `margin: 0 '
    + '!important` on the SAME element without `:empty` beat the shipped declaration by importance '
    + 'while a `:empty`-only scan stayed green (12/0). Because NO declaration may disagree, '
    + 'position, order and `!important` need no cascade model. ⛔ KNOWN OVER-BLOCKS: a tangled but '
    + 'CORRECT spelling such as `margin: 0; margin-top: -0.8rem; margin-bottom: -0.8rem` reds — '
    + 'spell the value once; `margin: 0` on a rule that does NOT negate the empty state reds (a '
    + '`:not(:empty) { margin: 0 }` rule is green — it cannot reach the empty region); '
    + '`:has(...)`-scoped rules red (they cannot apply while the region is empty); `calc()`/`%`/`em` '
    + 'values and a bare `margin: auto` red. Only `rem` literals and unitless zero '
    + 'are read: a misspelled unit (`-0.8re`) counts as a disagreement, which is the safe direction '
    + 'because a browser DROPS such a declaration. observed disagreements: '
    + JSON.stringify(disagreeing))
  assert.deepEqual(spacingOffenders, [],
    'the empty live region may not carry block-axis spacing of its own — its 25.6px gap is cancelled '
    + 'by MARGIN, so every padding spelling (`padding`, `padding-block`, `padding-block-start|end`, '
    + '`padding-top|bottom`), every size spelling (`height`, `max-height`, `block-size`, '
    + '`min-height`, `min-block-size`, `max-block-size`; `auto`/`none` allowed) and every block-axis '
    + 'border spelling (`border-top|bottom`, `border-block`, `border-block-start|end`, '
    + '`border-top|bottom-width`, `border-block-width`, `border-block-start|end-width`; `none` '
    + 'allowed) must be zero, read POSITIONALLY (`padding-block: 0 0.8rem` is a non-zero END). '
    + 'A non-zero padding or a min-height puts '
    + 'the dead space straight back while the margin still reads `-0.8rem`; both measured 12/0. '
    + 'observed: ' + JSON.stringify(spacingOffenders))
  // ⛔ THE PREMISES the `-0.8rem` arithmetic depends on, pinned the same way. `-0.8rem` on each side
  // cancels exactly ONE 1.6rem gap, and only because the nav's own `margin-top` is zeroed. Both were
  // FIRST-MATCH reads (or absent), and each certified a real spacing regression at 12/0 when changed:
  // a LATER `.harness-connect { gap: 0 }` (same specificity, later wins), `row-gap: 0`,
  // `gap: 1.6rem; gap: 0` inside the shipped rule, a `gap: 0 !important`, and deleting or changing
  // `.harness-connect > .wizard-nav { margin-top: 0 }` while `.wizard-nav` carries `margin-top:
  // 1.25rem` of its own.
  const premiseOffenders = []
  // ⛔ The CONTAINER is decided by the compound that DECLARES, not by the class appearing anywhere in
  // the selector (review R1 at `43aec6e`). The whole-part substring test measured BOTH directions
  // wrong: with the container's own `gap: 1.6rem` deleted and `gap: 1.6rem` parked on a DESCENDANT
  // (`.harness-connect .harness-chooser`, the nav) the premise still read satisfied at 12/0 — the
  // false PASS — while the SHIPPED `.harness-chooser { gap: 0.55rem }` under a container anchor read
  // as a violation at 11/1. `lastCompound` + the class token is the same treatment
  // `declaresOnRegion` already gives the region.
  // ⛔ …and EVERY container in that compound counts, never just the first one found: `:is(
  // .harness-connect, .connect-build) { … gap: 1.6rem }` is behaviour-IDENTICAL to the two blocks it
  // replaces, but crediting one container and not the other red-ed the other as "premise gone"
  // (measured 11/1). The inner list of an unwrapped `:is()`/`:where()` is re-split for the same
  // reason: `unwrapShape` turns `:is(.a, .b)` into ONE part carrying a top-level comma.
  // ⛔ The declaration that must EXIST is a BASE-STATE one: parking the 1.6rem on
  // `.harness-connect:hover` left the base state gapped at 0 and still measured 12/0 when a single
  // counter merely required "some 1.6rem somewhere on the container" — and testing only the LAST
  // compound let an ANCESTOR state (`.wizard-step:hover .harness-connect { gap: 1.6rem }`) certify
  // it, also 12/0. So the state test runs over the whole part, and only STRUCTURAL pseudo-classes
  // (`:first-child`, `:nth-child(2)`, `:not(.x)`) are base-legal — those describe the state every
  // user sees first; `:empty`, `:hover`, `:focus-visible` and the rest do not. State-qualified
  // declarations are still READ for disagreement, they just cannot BE the premise.
  // ⛔ BOTH live containers carry this rhythm, so BOTH are pinned (review R3): the build fork renders
  // `.connect-build` (`main.jsx:10043`, the `isBuildFork` arm of `wizardStep === 2`), and deleting
  // its `gap: 1.6rem`, or dropping its `> .wizard-nav { margin-top: 0 }` half, each measured 12/0
  // while a SINGLE shared counter hid the loss.
  const CONTAINERS = ['harness-connect', 'connect-build']
  const premiseCounts = Object.fromEntries(
    CONTAINERS.map((c) => [c, { gap: 0, gapBase: 0, nav: 0, navBase: 0 }]))
  // ⛔ NO `i` flag: class selectors are CASE-SENSITIVE in standards mode, so `.HARNESS-CONNECT` matches
  // no element — crediting it let a dead rule certify a deleted base gap (measured 12/0). Property
  // names, pseudo-class names and attribute VALUES keep their own flags; class names do not.
  const containerClass = (name) => new RegExp('\\.' + name + '(?![\\w-])')
  // `:is(`/`:where(` are FLATTENED so a wrapper group is read by the same shape tests, and quoted
  // attribute values are blanked first so a benign `aria-label="a:hover"` cannot look like a state.
  const flatten = (one) => one.replace(/:(?:is|where)\(/gi, '(').replace(/"[^"]*"|'[^']*'/g, '""')
  // ⛔ A container class inside a FUNCTIONAL PSEUDO'S ARGUMENT is never the declaring compound:
  // `:not(<container>)` excludes the element, and `:has(<container>)` names a DESCENDANT or ANCESTOR
  // (`gap`/`margin` do not inherit, so such a rule cannot state this element's premise). Both measured
  // 12/0 as certificates. The argument is stripped with a DEPTH-AWARE scan, because a `[^()]*` regex
  // misses a nested argument — `:not(:is(.harness-connect))` and `.wizard:is(.a, .harness-connect)`
  // both measured 12/0 against the regex version.
  // The credit tests read `positive()`; `isBaseState` keeps the full pseudo list, because
  // `:not(:empty)` is exactly the state that must not count as base.
  const stripArgs = (sel) => {
    let out = ''
    let i = 0
    while (i < sel.length) {
      const m = /^:(?:not|has)\(/i.exec(sel.slice(i))
      if (!m) {
        out += sel[i]
        i += 1
        continue
      }
      out += sel.slice(i, i + m[0].length - 1) + '()'
      let depth = 1
      let j = i + m[0].length
      while (j < sel.length && depth > 0) {
        if (sel[j] === '(') depth += 1
        else if (sel[j] === ')') depth -= 1
        j += 1
      }
      i = j
    }
    return out
  }
  const positive = (one) => stripArgs(flatten(one))
  // ⛔ One compound can name a container two ways. A LIST (`:is(.a, .b)` — top-level comma) states
  // BOTH premises; a CONJUNCTION (`.a.b`) names an element that is both, i.e. neither container's
  // own rule, and crediting both was a false PASS (measured 12/0). Credit each hit, or none.
  const creditCompound = (compound) => {
    // Outside a functional-pseudo argument first (so `:has(...)`/`:not(...)` cannot credit), then the
    // whole-group case: a compound that IS a wrapper group (`:is(.a, .b)` flattened to `(.a, .b)`) is
    // a LIST and states BOTH premises; spelled bare with two names (`.a.b`) it is a CONJUNCTION — an
    // element that is both, i.e. neither container's own rule — so it states NEITHER (crediting both
    // measured 12/0). A wrapper group's multi-parenthesised forms are handled by the group test.
    const outside = CONTAINERS.filter((c) => containerClass(c).test(compound.replace(/\([^()]*\)/g, '()')))
    if (outside.length > 1) return []
    if (outside.length === 1) return outside
    // ⛔ A wrapper group followed by structural pseudos (`:is(.harness-connect):not(.x)`) is the same
    // statement as `.harness-connect:not(.x)` — requiring the group to be the WHOLE compound red-ed it
    // (measured 11/1, a false RED on equivalent CSS).
    const lead = /^\(\s*[^()]*\s*\)/.exec(compound)
    if (lead && /^\(\s*[^()]*\s*\)(?::[\w-]+(?:\([^)]*\))?)*$/.test(compound)) {
      return CONTAINERS.filter((c) => containerClass(c).test(lead[0]))
    }
    return []
  }
  // `:has(...)` is deliberately NOT here: whether it matches depends on the rendered subtree, so a
  // rule qualified by it does not state the base state (an ancestor `:has()` parking spot measured
  // 12/0 while it was treated as structural).
  const STRUCTURAL_PSEUDO = /^:(?:first-child|last-child|only-child|first-of-type|last-of-type|only-of-type|nth-child|nth-last-child|nth-of-type|nth-last-of-type|not|root|scope)$/i
  const isBaseState = (one) => {
    const pseudos = flatten(one).match(/::?[\w-]+/g) || []
    if (!pseudos.every((p) => !p.startsWith('::') && STRUCTURAL_PSEUDO.test(p))) return false
    // ⛔ An ATTRIBUTE qualifier is a state too, and it has no pseudo-class token for the test above:
    // `.harness-connect[data-busy] { gap: 1.6rem }` — or `[data-compact]` on an ANCESTOR — holds only
    // while the attribute is present, and each certified a deleted base gap at 12/0. Functional-pseudo
    // arguments are already stripped by `positive()`, so `:not([hidden])` stays base-legal.
    return !/\[[^\]]*\]/.test(positive(one))
  }
  const declaresOnContainer = (one) => creditCompound(lastCompound(positive(one)))
  for (const [, selectors, body] of indexCssNoComments.matchAll(/([^{}]*)\{([^}]*)\}/g)) {
    // Split, unwrap the shape, then split AGAIN: `:is(a, b)` arrives as one part with a top-level
    // comma and each half declares on its own container.
    const parts = splitSelectorList(selectors)
      .map((one) => unwrapShape(one.trim()))
      .flatMap((one) => splitSelectorList(one))
      .map((one) => one.trim())
    // A type- or class-qualified spelling (`.harness-connect > div.wizard-nav`) is a REAL
    // higher-specificity override and measured 12/0 against the plain fragment; the DESCENDANT
    // spelling (`.harness-connect .wizard-nav`) is commoner still and measured 12/0 as well. The nav
    // must be the LAST compound, so a nav CHILD (`.harness-connect > .wizard-nav button`) with its
    // own margin is not mistaken for the nav itself (that was a false RED, measured 11/1).
    // Unwrap nested `:is()`/`:where()` first: `:is(.wizard-nav, .wizard-nav-actions)` was measured
    // 12/0 before this, because the literal `.wizard-nav` no longer ends the part.
    // The nav premise belongs to the container that OWNS the nav — every container class before it —
    // so `.connect-build > .wizard-nav` is the build fork's premise and
    // `.harness-connect > .wizard-nav` is the connect step's (R3: one shared counter let dropping
    // EITHER half of the shared rule pass, measured 12/0), and
    // `:is(.harness-connect, .connect-build) > .wizard-nav` states BOTH.
    const declaresOnNav = (one) => {
      const p = positive(one)
      if (!/\.wizard-nav\b/.test(p)) return []
      // the nav is the declaring compound (`… > .wizard-nav`, `… .wizard-nav`) …
      const navLast = /\.wizard-nav\s*(?::[\w-]+(?:\([^)]*\))?)*\s*$/.test(p)
      // … or it sits in a trailing wrapper group (`> :is(.wizard-nav, .wizard-nav-actions)`) — and
      // only a trailing group whose LAST inner compound is the nav. A bare `/\)\s*$/` also matched
      // any part ending in a functional pseudo-class, so an ordinary margin on a nav CHILD
      // (`.harness-connect > .wizard-nav button:not(:first-child) { margin-top: 0.4rem }`) was read
      // as a nav-premise violation — a false RED this arm introduced (parent 12/0, measured 11/1).
      const navWrapper = /\.wizard-nav\b(?![\w-])(?:\s*,[^()]*)?\s*\)\s*(?:(?::[\w-]+|\([^()]*\))(?:\([^)]*\))?)*$/.test(p)
      if (!navLast && !navWrapper) return []
      const navAt = p.search(/\.wizard-nav\b/)
      // ⛔ The OWNER is the NEAREST compound to the LEFT of the nav that names a container — every
      // container in THAT compound (`:is(.harness-connect, .connect-build) > .wizard-nav` states
      // both), and NOTHING older. Crediting every container anywhere to the left let
      // `.connect-build .harness-connect > .wizard-nav` certify the build fork's premise, and
      // `.wizard-step:not(.connect-build) > .wizard-nav` certified it too — both measured 12/0.
      // ⛔ A SIBLING combinator (`+`/`~`) means the nav is not a descendant of the container at all —
      // `.harness-connect + .wizard-nav` matches nothing here, so it states no premise (measured 12/0).
      const near = (p.slice(0, navAt).match(/[>+~\s]+$/) || [''])[0]
      if (near.includes('+') || near.includes('~')) return []
      let rest = p.slice(0, navAt)
      for (;;) {
        rest = rest.replace(/[\s>+~]+$/, '')
        if (!rest) return []
        let depth = 0
        let cut = 0
        for (let i = 0; i < rest.length; i += 1) {
          const ch = rest[i]
          if (ch === '[' || ch === '(') depth += 1
          else if (ch === ']' || ch === ')') depth -= 1
          else if (depth === 0 && /[\s>+~]/.test(ch)) cut = i + 1
        }
        const owner = creditCompound(rest.slice(cut))
        if (owner.length) return owner
        if (cut === 0) return []
        rest = rest.slice(0, cut)
      }
    }
    const baseParts = parts.filter(isBaseState)
    const gapStateOwners = new Set(parts.flatMap(declaresOnContainer))
    const gapBaseOwners = new Set(baseParts.flatMap(declaresOnContainer))
    const navStateOwners = new Set(parts.flatMap(declaresOnNav))
    const navBaseOwners = new Set(baseParts.flatMap(declaresOnNav))
    if (!gapStateOwners.size && !navStateOwners.size) continue
    for (const decl of body.split(';')) {
      const colon = decl.indexOf(':')
      if (colon === -1) continue
      const prop = decl.slice(0, colon).trim().toLowerCase()
      const value = decl.slice(colon + 1).replace(/\s*!\s*important\s*$/i, '').trim()
      // `all:` resets every property including the gap/rhythm, so it is a disagreement by definition
      // (the region arm already treats it that way); it measured 12/0 when ignored here.
      if (prop === 'all' && gapStateOwners.size) {
        for (const c of gapStateOwners) {
          premiseOffenders.push({ container: c, prop, value, rule: selectors.trim() })
        }
      }
      if (gapStateOwners.size && /^(?:gap|grid-gap|row-gap|grid-row-gap)$/.test(prop)) {
        const first = value.split(/\s+/)[0]
        for (const c of gapStateOwners) {
          premiseCounts[c].gap += 1
          if (gapBaseOwners.has(c)) premiseCounts[c].gapBase += 1
          if (remValue(first) !== 1.6) {
            premiseOffenders.push({ container: c, prop, value, rule: selectors.trim() })
          }
        }
      }
      if (navStateOwners.size && /^(?:margin|margin-block|margin-top|margin-block-start)$/.test(prop)) {
        const tokens = value.split(/\s+/)
        for (const c of navStateOwners) {
          premiseCounts[c].nav += 1
          if (navBaseOwners.has(c)) premiseCounts[c].navBase += 1
          // block-start is the FIRST value of `margin`/`margin-block`; 1 value sets both sides.
          if (remValue(tokens[0]) !== 0) {
            premiseOffenders.push({ container: c, prop, value, rule: selectors.trim() })
          }
        }
      }
    }
  }
  // Each container is counted ON ITS OWN: dropping one half of a shared rule leaves the OTHER
  // container's counter at 1, so a shared total cannot answer "is this premise still stated?".
  for (const c of CONTAINERS) {
    assert.ok(premiseCounts[c].gapBase > 0,
      'the `.' + c + '` BASE-STATE flex gap declaration is gone — the empty region\'s `-0.8rem` top '
      + 'and bottom exist to cancel exactly ONE 1.6rem gap, so this premise has to be stated on the '
      + 'container itself, in a rule that applies to the state every user sees first. Parking the '
      + '1.6rem on a DESCENDANT (`.harness-connect .harness-chooser { gap: 1.6rem }`) does not state '
      + 'it (measured 12/0 against the whole-part substring test); parking it on a STATE, on the '
      + 'container (`.harness-connect:hover`) or on an ANCESTOR (`.wizard-step:hover '
      + '.harness-connect`), leaves the base state at gap 0 (both measured 12/0). The build fork\'s '
      + '`.connect-build` carries the same rhythm (`main.jsx:10043`), so its copy is pinned too '
      + '(deleting it measured 12/0 while only the connect step was counted)')
    assert.ok(premiseCounts[c].navBase > 0,
      'the `.' + c + ' > .wizard-nav { margin-top: 0 }` premise is gone — the gap owns the spacing '
      + 'above the nav, and `.wizard-nav` carries a `margin-top` of its own, so dropping this rule '
      + 'adds a second rhythm to the same step (the arithmetic `1.6 − 0.8 + 0 − 0.8 + 1.6 = 1.6rem` '
      + 'stops holding while the margin still reads `-0.8rem`). It must be a BASE-STATE rule, and it '
      + 'is counted per container, because dropping the `.connect-build` half of the shared rule '
      + 'measured 12/0 when both shared one counter')
  }
  assert.deepEqual(premiseOffenders, [],
    'the `.harness-connect` / `.connect-build` gap must be 1.6rem everywhere it is declared and the '
    + 'nav\'s block-start margin (via `margin`, `margin-block`, `margin-top` or `margin-block-start`) '
    + 'must be 0 — these are the premises the `-0.8rem` cancellation is arithmetic on, so a different '
    + 'value makes the fix WRONG while the margin still reads `-0.8rem`. A LATER `.harness-connect '
    + '{ gap: 0 }`, `row-gap: 0`, `grid-gap: 0`, an `all:` reset, an in-rule `gap: 1.6rem; gap: 0`, a '
    + '`!important` override, and changing/deleting the nav rule all measured 12/0 against '
    + 'first-match and absent reads. Both the container and the nav must be the LAST compound '
    + '(review R1: `.harness-connect .harness-chooser { gap: 0.55rem }` is the chooser\'s own rhythm, '
    + 'not the container\'s, and it measured 11/1 as a false RED while a parked 1.6rem measured 12/0 '
    + 'as a false PASS). Only `rem` literals and unitless zero are read. observed: '
    + JSON.stringify(premiseOffenders))

  // ⛔ DECLARED RESIDUALS for this arm (each MEASURED, not chased):
  //   · AT-RULE SCOPING. The parse reads `@media`/`@supports`/`@layer` wrappers as one block, so an
  //     override written inside one can be MISSED — measured 12/0 for
  //     `@media (min-width: 1px) { <the rule> { margin: 0 } }`, the `@supports` twin,
  //     `@layer o { <the rule> { margin: 0 !important } }`, and the same for the gap premise. This is
  //     the residual a cascade-aware matcher (jsdom `matches()`) would settle: #14941;
  //   · CSS NESTING inside a matched rule (`& { margin: 0 }`): the inner property arrives prefixed,
  //     measured 12/0. `index.css` uses no nesting today;
  //   · only `index.css` is read — the dashboard has one stylesheet today, and this scans that one
  //     WHOLE; a second file imported after it would be invisible;
  //   · an escaped property name (`m\61 rgin: 0`) is not decoded, so a later same-specificity rule
  //     spelled that way can override at 12/0. Not an authoring shape; listed so it is not a surprise;
  //   · COMPOUND-QUALIFIER SATISFIABILITY: a rule whose subject IS the container but whose qualifier
  //     cannot hold (`.harness-connect:not(.harness-connect)`, `.harness-connect:is(.no-such-class)`)
  //     still credits the premise (12/0). Deciding it needs the DOM's class set, which a source-text
  //     pin does not have — the same class of limit as matching below (#14941);
  //   · SPELLING ASYMMETRY in the TOLERANCE direction only (all fail-CLOSED, measured 11/1): a
  //     wrapper group followed by a tail on the REGION shape
  //     (`:is(.harness-connect > div[role="status"]:empty):not(.x)`) and on a NESTED group
  //     (`:is(:is(.harness-connect)):not(.x)`) still red. Widening `unwrapShape` is NOT the fix: an
  //     unwrapped group is re-split, so `:is(.a, .b):hover` would fork into a base-creditable `.a` —
  //     a false PASS. The red carries "re-derive this pin", which is the designed response to a
  //     changed spelling, so these are declared rather than widened;
  //   · a STATE SPELLED AS A CLASS (`.wizard-step.collapsed .harness-connect`, or a class on the container
  //     itself) is indistinguishable from a legitimate qualifier, so it is read as base and a gap
  //     parked behind it satisfies the premise (measured 12/0). A pseudo- or attribute-spelled state
  //     IS caught; a class-spelled one needs the DOM (#14941);
  //   · a TOKENISED rhythm (`gap: var(--rhythm)`, `var(--space-4)` = 1.6rem) reds: only `rem` literals
  //     and unitless zero are read, so this is a declared OVER-BLOCK (fail-closed, 11/1) rather than a
  //     false PASS. `index.css` uses `var(--` heavily;
  //   · the nav's OWN block spacing is read for `margin*` only, so a `padding-top: 1.6rem` on
  //     `.harness-nav` re-adds the same rhythm uncounted (12/0) — outside this arm's stated contract;
  //   · the CONTAINER's own `display: flex; flex-direction: column` is not pinned — `gap` is only a
  //     block-axis rhythm while the container is a column flex box, so `display: block` or
  //     `flex-direction: row` stop the cancellation from meaning anything (measured 12/0). Both
  //     visibly collapse the step's layout, i.e. self-announcing rather than silent;
  //   · a selector that reaches the container without the class name (an attribute match such as
  //     `[class~="harness-connect"]`) is not read — the same class as the region's naming fragment;
  //   · absolute offsets (`position` + `inset-*`), `transform`/`translate` and `order` can move the
  //     region without adding block-axis space, so they are out of scope for this arm entirely
  //     (`order` is self-announcing — the caption renders past the nav);
  //   · an attribute VALUE containing `>` (`aria-label="a > b"`) truncates the tag/region slices, so
  //     the caption pin can misdiagnose a benign label as a changed condition (measured 11/1);
  //   · an `aria-live`/`hidden` set through a JSX SPREAD (`{...{'aria-live': 'off'}}`) is not read —
  //     the tag pin sees text, and a spread is an expression it does not evaluate;
  //   · the `flex`/`flex-basis` shorthands can add block space and are not parsed
  //     (`flex: 0 0 1.6rem` measured 12/0). A `::before`/`::after` on the region IS read — the naming
  //     fragment matches the tag and the value arms gate on "can apply while empty", so a sized
  //     pseudo-element spacer reds (measured 11/1);
  //   · an `!important` on a rule that does NOT name the region (`.wizard-nav { margin-top: 1.6rem
  //     !important }`) beats the nav premise outside every selector this arm reads — a text pin
  //     cannot model importance from a selector it never sees.
  // ⛔ NOT residuals, because they ARE read: an ancestor or descendant anchor
  // (`.wrap .harness-connect > div[role=status]:empty`), `:is(...)`/`:where(...)` (unwrapped for the
  // shape test too), `:not(...)`, a trailing pseudo-class, and a selector list — all of those match
  // the naming fragment and are measured red; a `:not(:empty)` override is a declared over-block
  // instead (it cannot reach the `:empty` state, and it reds). The previous revision's literal
  // selector missed most of them (022f720 caught the ancestor anchor, 68c4dca lost it again); this
  // arm reads the NAMING fragment instead, which is why they are covered.
  // ⛔ SELECTOR SPELLINGS AND CASE (review P2 at f25ef6a): CSS property names, keywords and
  // attribute values are case-INSENSITIVE, and `[role = "status"]` is a legal stylelint spelling,
  // so `display: NONE`, `visibility: HIDDEN`, `DISPLAY: none`, `[role = "status"]` and
  // `[role="status" i]` all hid the region at 12/0 against a case-sensitive scan. Hence the `i`
  // flag, `\s*=\s*` around the operator, and the optional ` i` attribute flag.
  assert.doesNotMatch(
    indexCssNoComments,
    /(?:div)?\[\s*role\s*=\s*["']?status["']?(?:\s+i)?\s*\][^{]*\{[^}]*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|content-visibility\s*:\s*hidden)/i,
    'the live region must stay in the accessibility tree in EVERY rule that NAMES `[role=status]` '
    + '— hiding it with display:none / visibility:hidden|collapse / content-visibility:hidden (the '
    + 'LAST matching rule wins, so a later override is the dangerous one) makes the region and its '
    + 'child enter the a11y tree in the same frame, so the connection is never announced (#14932). '
    + 'Cancel the gap with margin instead. RESIDUAL (declared above, #14941): a rule that hides the '
    + 'region without naming `role` is not caught by this text scan, and a hiding declaration on a '
    + 'COMPOUND selector (`.harness-connect > div.x[role="status"]` is caught; a class-only '
    + 'selector that never names the role is not) is the same residual.')
  // ── nothing on the pick may open between the container and the picker gate ──────────
  // A gate enclosing BOTH the picker and the region leaves the window above pristine: it
  // closes on `)}`, not `</>)}`, so `gateClose` still names the picker's own close while the
  // region is pick-gated again (measured 12/0 before this assert). The detector reads a gate
  // whose condition continues into `&&` or `?` directly, so `{wizardHarness &&`,
  // `{(wizardHarness) &&`, `{!!wizardHarness &&`, `{Boolean(wizardHarness) &&` and
  // `{wizardHarness ? … : null}` are all caught (each measured red).
  // ⛔ NOT read by THIS detector: an IDENTIFIER-FIRST COMPARISON (`{wizardHarness !== null && (`,
  // `{wizardHarness != null && (`). The catcher for those is the CAPTION_GATE literal below
  // (measured red at that assert), NOT the trivia-window assert above — neutralising the literal
  // returns the mutant to 12/0 while the window assert still passes, so do not treat the window as
  // the safety net when re-deriving the literal. Allowing a comparison tail HERE would make this
  // detector match the file's own legitimate `{'…' + (wizardHarness === s.id ? …)}` INSIDE this
  // very window (verified: the widened pattern matches at that site), so the pin would red CORRECT
  // code — the exact trade that this pin's history is made of. Those shapes are also
  // self-announcing: they hide the picker along with the region, so the step is visibly dead
  // rather than silently unannounced.
  // A gate on the `.harness-connect` CONTAINER itself is likewise not caught (before the
  // window, self-announcing).
  const connectAt = mainJsx.lastIndexOf('<div className="harness-connect">', gateOpen)
  // Only the EXISTENCE half can fail: `lastIndexOf(…, gateOpen)` cannot return a position at or
  // after `gateOpen`, and the two markers cannot share an offset, so the old `connectAt < gateOpen`
  // conjunct was unfireable (measured: a second container marker inserted before the gate stayed
  // 12/0). Asserting the half that can fail instead of pairing it with one that cannot.
  assert.notEqual(connectAt, -1,
    'the connect container moved — re-derive this pin')
  assert.doesNotMatch(
    mainJsx.slice(connectAt, gateOpen),
    /\{\s*[^{}]{0,64}?wizardHarness\s*\)*\s*(?:&&|\?)/,
    'no gate on the pick may open between `.harness-connect` and the picker gate — an earlier '
    + 'one encloses the picker AND the region, which gates the region on the pick (same paint '
    + 'frame as its child, so no announcement) while the window between them stays clean')

  // ── the child condition AND the element it gates, pinned LITERALLY ──────────────────
  // ⛔ Four review rounds tried to assert the PROPERTY over source text and every
  // approximation produced BOTH errors — it certified a regression
  // (`{(serverHarnessConnected || wizardHarness) && (`) and it red-ed correct code (a
  // commutative swap, a De Morgan twin, a guarded ternary, a derived boolean). A text pin
  // cannot decide a semantic property of JSX; that is #14941's job.
  // So this pins the SHIPPED TEXT. Any edit to this line — a regression OR an equivalent
  // rewrite — reds, and the message says RE-DERIVE. Cost: friction when someone
  // intentionally rewrites it. Benefit: this pin cannot certify a regression, which is the
  // property that matters. A quieter pin was not.
  // ⛔ ONE EXCEPTION, MEASURED RATHER THAN PREFERRED: the COMMUTATIVE OPERAND SWAP.
  // `{serverHarnessConnected && wizardHarness && (` renders the same DOM as the shipped
  // order and gates the caption on exactly the same two conjuncts, so red-ing it was a
  // FALSE RED that contradicted this pin's own history (`61368d27` deliberately tolerated
  // "either operand order"). The literal therefore admits BOTH orders and no other
  // spelling: both alternatives below are enumerated, conjunctive, and place the caption as
  // the FIRST thing inside the condition, so the tolerance cannot certify a regression.
  // ⛔ NOT A PROPERTY CHECK — and the difference is measured, not asserted. `||`
  // (`{(serverHarnessConnected || wizardHarness) && (`), a negated pick, a connection-only
  // gate, and a gate kept verbatim around a sibling with the caption printed beside it all
  // still RED: each renders the sentence with one conjunct absent, and no enumerated literal
  // matches it. An inferred `lastIndexOf('{')`-window check was measured at 12/0 on the `||`
  // twin, which is the exact regression this pin exists for — so the window form stays out.
  // ⛔ AND THE ANCHOR COVERS THE CAPTION, NOT JUST THE CONDITION. The literal used to stop at
  // the gate's `(` — so a gate kept VERBATIM around a different element, with the caption
  // printed ungated beside it, matched the prefix and stayed 12 pass / 0 fail while printing
  // the #14907 P1 sentence with no harness picked (the review's own M-A mutant, re-measured
  // here). The literal therefore runs through the caption's opening tag: the caption must be
  // the FIRST thing inside that condition, which is what "the caption IS the gated thing"
  // means in source text.
  const regionBody = mainJsx.slice(mainJsx.indexOf('>', statusAt) + 1, navAt)
  const CAPTION_GATE = /^\s*\{(?:wizardHarness && serverHarnessConnected|serverHarnessConnected && wizardHarness) && \(\s*<p className="wizard-caption">/
  assert.match(regionBody, CAPTION_GATE,
    'the live region\'s child condition or the element it gates changed — RE-DERIVE THIS PIN, '
    + 'do not just make it pass. The requirement: the caption element is the FIRST thing '
    + 'inside a condition that requires BOTH `wizardHarness` and `serverHarnessConnected` with '
    + '`&&` — the caption renders only when a harness is picked AND the server has observed '
    + 'the connection, and printing it on the connection alone (or ungated beside a gated '
    + 'sibling) is #14907 P1. Exactly two spellings are accepted and they differ ONLY in '
    + 'operand order: `{wizardHarness && serverHarnessConnected && (` and '
    + '`{serverHarnessConnected && wizardHarness && (`. Anything else — `||`, a negated '
    + 'pick, a connection-only gate, a different wrapper element — is a regression, not a '
    + 'rewrite: do NOT widen this literal, RE-DERIVE it against main.jsx. '
    + 'observed region body: ' + JSON.stringify(regionBody.slice(0, 160)))
  // ⛔ AND THE SENTENCE ITSELF, COUNTED OVER THE WHOLE FILE. The condition above binds ONE
  // site; a SECOND copy of the sentence — inside this region, right after `.harness-connect`
  // opens, or inside `.wizard-nav`, gated or not — prints it with no harness picked and
  // leaves every offset and every assert above intact (all three placements re-measured at
  // 12 pass / 0 fail before this count). Counted on the RAW source on purpose: the previous
  // version of this pin read a comment-stripped view, and that made a copy placed after a
  // `https://` invisible to the negative assert.
  const sentenceCount = (mainJsx.match(/Success\. Your agent called Tortoise\./g) || []).length
  assert.equal(sentenceCount, 1,
    'the connected sentence must appear EXACTLY ONCE in main.jsx — a second occurrence '
    + 'renders it with no harness picked (#14907 P1) wherever it is placed, and the gated site '
    + 'above cannot see it. observed count: ' + sentenceCount)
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

test('#14918 c20 / #14907 w3: per-harness evidence is read through the RECORDER seam, never the chooser leaf', () => {
  // ⛔ The call-site half of the leaf-vs-seam fix, and the half a
  // derivation-only pin cannot see: the per-harness state keys are built as
  // `install_probe_${harness}` / `session_capture_receipt_${harness}` from
  // whatever they are handed, and the server writes them only for its registered
  // capture values (there is no `codexDesktop`). Asking with the LEAF therefore
  // read a key nothing writes and froze the old done screen at "Session capture
  // is not yet observed." forever, on the one leaf whose recorder files under
  // `codex`.
  //
  // #14907 wave 3 MOVED the reader: the done page's claim sentence is deleted
  // (DECISION 12), and the same evidence is now read by the harness step's status
  // strip / checkmarks / advance warning through ONE predicate,
  // `harnessConnectionEvidence`. The PROPERTY is unchanged and is what this pin
  // asserts — resolve the leaf to its seam, with the leaf as fallback so every
  // leaf that IS its own seam is unchanged — so the pin follows the reader
  // instead of being deleted with the call site.
  //
  // Falsifiable both ways: passing the leaf straight in reds this (nothing may
  // build a state key from a bare leaf), and dropping the `|| harness` fallback
  // reds the first assertion.
  const status = readFileSync(join(here, 'captureStatus.js'), 'utf8')
  assert.match(status, /const seam = HARNESS_RECORDER\[harness\]/,
    'the evidence predicate must resolve through the recorder map')
  assert.match(status, /if \(!seam\) return false/,
    'and refuse a harness with no recorder — the teach-human leaves have no evidence to read')
  assert.match(status, /state\[`install_probe_\$\{seam\}`\] \|\| state\[`session_capture_receipt_\$\{seam\}`\]/,
    'both state keys are built from the SEAM')
  assert.match(status, /export function harnessConnectionEvidence\(state, harness\)/,
    'the predicate is the one the harness step reads')
  // …and main.jsx never rebuilds the key itself, and never reads the removed
  // done-page claim derivations.
  assert.doesNotMatch(mainJsx, /captureClaimForHarness\(onboarding, wizardHarness\)/,
    'a bare-leaf claim is the bug: the leaf is not a state key the server writes')
  assert.doesNotMatch(mainJsx, /const captureHarness = /,
    'the done page\'s seam resolution is gone with the sentence it fed (DECISION 12)')
})
