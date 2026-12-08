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
// #14907 wave 3 (code-review P2): the status strip's containment is a TREE fact
// (the strip lives inside `renderHarnessGroup`), so it is read from the parsed
// module rather than from a file-wide text match that cannot fail for its reason.
import { parseModule } from './wizardRenderedCopy.js'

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
test('#14907 w3: the connect page states the PER-HARNESS observation, and it names the harness', () => {
  // ⛔ This pin used to assert the OPPOSITE ("the org-scope observation, never a
  // harness name"), because the line read the Organization-wide
  // `harness-connected` edge, which records no harness — naming one would have
  // credited whichever harness the user happened to click (#14918 cycles 9-10).
  // DECISION 12 gives the harness step a line that reads PER-HARNESS evidence
  // (`harnessConnectionEvidence`), so the name is now what makes the line true
  // rather than what makes it false. The guard it protected stays deleted:
  // `connectionObtainedThisVisit` existed only to license a name taken from the
  // org-wide edge.
  // ⛔ code-review P2: the anchor is the STRIP's own class, not `mainJsx.indexOf(
  // 'wizardStep === 2')`. That page-wide offset happened to sit before the strip
  // only because the old rationale comment mentioned the expression; deleting the
  // comment (this same review) moved the first occurrence past the strip and made
  // this pin report "the live region vanished" over a region that is present.
  // The strip is unique — the test above pins exactly one — so its class is the
  // stable locator.
  const captionFrom = statusRegionAt(mainJsx.indexOf('className="harness-connect-status"'))
  assert.notEqual(captionFrom, -1, 'the live region vanished from the connect step — re-derive this pin')
  const caption = mainJsx.slice(captionFrom, mainJsx.indexOf('</div>', captionFrom))
  assert.match(caption, /harnessSeenLine\(displayName\)/,
    'the connected line comes from the shared helper, named for the harness')
  assert.match(caption, /harnessNotSeenLine\(displayName\)/,
    'and so does the not-connected line — one fact, one pair of sentences')
  assert.doesNotMatch(caption, /Success\. Your agent called Tortoise\./,
    'the anonymous org-wide sentence is deleted: it named no agent, which is why it could not say which one connected')
  assert.doesNotMatch(mainJsx, /connectionObtainedThisVisit/,
    'the visit-flip gate existed only to license a name from the org-wide edge; it must not return')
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
  // ⛔ The map is keyed by capture SEAM; a harness LEAF is a chooser name.
  // Asserting the LEAF form (as this pin first did) certified the wrong keying:
  // `HARNESS_CAPTURE_REQUIRES_OPT_IN['codexDesktop']` is `undefined` while
  // `HARNESS_RECORDER['codexDesktop'] === 'codex'`, so the clause silently
  // disappeared on the one leaf whose recorder is gated by the opt-in. The pin
  // now requires the indirection, which is what makes it follow the recorder.
  // #14907 wave 3: the group's `leaf`, not the page's pick.
  assert.match(block4, /HARNESS_CAPTURE_REQUIRES_OPT_IN\[HARNESS_RECORDER\[leaf\]\]/,
    'the opt-in clause must index the SEAM-keyed map through HARNESS_RECORDER — a leaf '
    + 'lookup is undefined for codexDesktop and drops the clause on the leaf whose '
    + 'recorder (codex) is the one TORTOISE_CAPTURE gates')
  assert.doesNotMatch(block4, /HARNESS_CAPTURE_REQUIRES_OPT_IN\[leaf\]/,
    'a bare LEAF index must not return — it is the bug, not the fix')
  assert.match(block4, /TORTOISE_CAPTURE=1/,
    'the per-leaf clause names the actual opt-in — a vague "opt in" is not the instruction')
})

test('#14907 w3: the status strip names the harness, prints nothing before a pick or a read, and re-checks on demand', () => {
  // ⛔ THE TEST THIS REPLACES pinned the old Organization-wide success caption: its
  // placement outside the picker gate, the fact that it claimed no recency, and the
  // CSS premise that kept its EMPTY live region from costing a gap (it was mounted
  // empty so a later landing would be announced). DECISION 12 replaces that line
  // with a per-harness status STRIP under the numbered blocks, so the claims below
  // are re-derived rather than relaxed:
  //
  //   (1) it renders only when there is a SUBJECT, a READ and an OBSERVABLE
  //       harness — a harness is ticked (the group exists), the projection has
  //       arrived (`onboarding`), and the leaf has a recorder
  //       (`HARNESS_RECORDER[leaf]`). Printing "we haven't seen X call Tortoise"
  //       over an unread projection would be a claim about the user's machine
  //       drawn from our own missing data; printing it for a teach-human leaf
  //       would make the SAME false claim permanently, because no per-harness
  //       evidence key can exist for one until the OAuth attribution wave — which
  //       is why the chosen arm for those three is SILENCE, with no Re-check to
  //       re-read a projection in which their key cannot appear. (The advance
  //       warning is scoped to the same population, for the same reason.)
  //   (2) it carries the Re-check control, which re-reads the server (the only
  //       source the projection has) and cannot race the advance (shared busy flag).
  //   (3) ⚠️ "just called" IS now the shipped wording — the owner's copy (DECISION
  //       12), kept verbatim, with the caveat recorded where the helper lives: the
  //       evidence is a PAST observation, so the recency word is an affordance and
  //       not a measurement. The old pin banned it from the ORG-WIDE line, where the
  //       standing edge genuinely could not support it; that line is deleted.
  const stripStart = mainJsx.indexOf('<div className="harness-connect-status">')
  assert.notEqual(stripStart, -1, 'the status strip vanished — re-derive this pin')
  const recheckAt = mainJsx.indexOf('Re-check connection', stripStart)
  assert.notEqual(recheckAt, -1, 'the strip lost its Re-check control — re-derive this pin')
  const strip = mainJsx.slice(stripStart, recheckAt)
  // The control's own opening tag: the label comes after `onClick`/`disabled`, so
  // the window runs from just before the label back over its attributes.
  const afterStrip = mainJsx.slice(recheckAt - 400, recheckAt + 100)
  // (1) ALL THREE gates, in the strip's own opening condition
  // #14907 wave 3: the strip lives INSIDE a group (one per ticked harness), so the
  // "a pick exists" half is the group map itself — a group exists only for a ticked
  // leaf. The remaining gates are the READ (nothing prints over an unread
  // projection) and the RECORDER (nothing prints a claim no evidence can ever
  // contradict).
  assert.match(mainJsx.slice(Math.max(0, stripStart - 300), stripStart),
    /\{onboarding && HARNESS_RECORDER\[leaf\] && \(/,
    'the strip requires a READ and a RECORDER — no line over an unread projection, '
    + 'and none for a leaf the product cannot observe (the teach-human leaves)')
  assert.match(mainJsx, /\{wizardHarnesses\.map\(\(leaf\) => \(\s*<div className="harness-connect-group" key=\{leaf\}>/,
    'and it only exists inside a group, i.e. for a ticked harness — no pick, no group, no strip')
  // ⛔ code-review P2: the text pin above cannot FAIL for the reason it names —
  // `renderHarnessGroup` is called from inside the group div, so the strip's own
  // offsets sit EARLIER in the file than the map. Assert the containment that is
  // actually true, on the node: the strip lives inside `renderHarnessGroup` (so a
  // group's leaf is its subject), and exactly ONE strip exists file-wide (a second
  // one placed above the map, or the strip hoisted out of the group, reds here).
  assert.equal((mainJsx.match(/className="harness-connect-status"/g) || []).length, 1,
    'exactly ONE status strip — a second one is how the strip comes back outside the group')
  {
    const ast = parseModule(mainJsx)
    const parents = new Map()
    const stack = [[ast, null]]
    let stripNode = null
    while (stack.length) {
      const [node, parent] = stack.pop()
      if (!node || typeof node.type !== 'string') continue
      parents.set(node, parent)
      if (node.type === 'JSXElement' && (node.openingElement.attributes || []).some((a) =>
        a.type === 'JSXAttribute' && a.name && a.name.name === 'className'
        && a.value && a.value.type === 'StringLiteral'
        && a.value.value === 'harness-connect-status')) stripNode = node
      for (const key of Object.keys(node)) {
        if (key === 'loc' || key === 'start' || key === 'end' || key === 'extra') continue
        const v = node[key]
        if (Array.isArray(v)) v.forEach((c) => stack.push([c, node]))
        else if (v && typeof v.type === 'string') stack.push([v, node])
      }
    }
    assert.ok(stripNode, 'the strip must be a JSX element carrying the class this file pins')
    const chain = []
    for (let p = parents.get(stripNode); p; p = parents.get(p)) chain.push(p)
    assert.ok(
      chain.some((n) => n.type === 'FunctionDeclaration' && n.id && n.id.name === 'renderHarnessGroup'),
      'the strip must live INSIDE `renderHarnessGroup(leaf)` — that function is the group, so its '
      + 'leaf is the strip\'s subject; a strip hoisted out of it is a claim not tied to any pick')
  }
  // ⛔ code-review P2: the bare `<div role="status">` regex pins ONE spelling, so a
  // correct a11y improvement (`aria-live="polite"` alongside the role) redded with a
  // message that misdiagnosed it as "the region vanished". Tolerate attributes.
  assert.match(strip, /<div\b[^>]*\brole="status"/,
    'the line is a live region (a transition into it is announced)')
  // …and the JSX half of the hide-vector detector that went with the old arm: the
  // region must not be made unreachable or unpainted from the element itself. Only
  // the CSS half survived (asserted below), so re-assert the attributes here.
  const regionTag = (strip.match(/<div\b[^>]*\brole="status"[^>]*>/i) || [''])[0]
  assert.doesNotMatch(regionTag, /\binert\b|\bhidden\b|aria-hidden|\bstyle=|\bkey=/i,
    'the live region must not carry a hide vector (inert/hidden/aria-hidden/style/key) — '
    + `got ${regionTag}`)
  assert.match(strip, /harnessConnectionEvidence\(onboarding, leaf\)/,
    'the line reads the PER-HARNESS evidence for the picked leaf (never the org-wide edge)')
  // (2) the control
  assert.match(afterStrip, /onClick=\{wizardRecheckConnection\}/, 'Re-check is wired to the re-read')
  assert.match(afterStrip, /disabled=\{wizardConnectBusy\}/,
    'and shares the busy flag with the advance, so the two cannot both fly')
  assert.match(mainJsx, /async function wizardRecheckConnection\(\) \{[\s\S]{0,220}?refreshOnboarding\(\)/,
    'Re-check asks the SERVER again — the projection read is the only source this line has')
  // (3) the CSS premise that kept an EMPTY region from costing a gap is gone with
  // the empty region: the strip renders WITH its line, so it is never :empty.
  // Comment-stripped: the stylesheet QUOTES the deleted rule in the comment that
  // records why it went, and a pin a comment can satisfy (or break) is neither.
  const css = readFileSync(join(here, 'index.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')
  assert.doesNotMatch(css, /div\[role="status"\]:empty/,
    'the `:empty` gap cancellation existed for a region mounted empty; the strip always has its line')
  // ⛔ the strip's class must not be `harness-status` — that one is the capture
  // step's / Settings' per-harness CARD row (harnessStatusCard.jsx), and a bare rule
  // on it re-lays-out those rows (measured by the PR's verifier: the head stopped
  // separating the harness name from the state pill). One class, one surface.
  assert.equal((mainJsx.match(/"harness-status"/g) || []).length, 0,
    'the connect strip must not borrow the card rows\' class name')
  // ⛔ The STRIP's rule specifically, not "any rule with this class": this pin
  // was satisfied by a blanket rename that moved the CARD ROWS' box chrome
  // (`.harness-status`, harnessStatusCard.jsx) onto the strip's class, stripping
  // every capture-step / Settings row of its border, padding and background with
  // both suites green. So assert the strip's rule carries the FLEX line and its
  // own children rules, and that the card class still owns the box.
  const cssRules = readFileSync(join(here, 'index.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')
  const stripRule = cssRules.slice(cssRules.indexOf('.harness-connect-status {'),
    cssRules.indexOf('}', cssRules.indexOf('.harness-connect-status {')))
  assert.match(stripRule, /display: flex/, 'the strip\'s own rule lays out the line + control')
  assert.doesNotMatch(stripRule, /border:/,
    'the strip must NOT carry the card rows\' box chrome — that is `.harness-status`\' job')
  assert.match(cssRules, /\.harness-connect-status > div\[role="status"\]/,
    'and its live-region child rule exists')
  assert.match(cssRules, /(?:^|\n)\.harness-status \{\s*\n\s*border:/,
    'the per-harness CARD row keeps its own box rule (harnessStatusCard.jsx) — the two classes are not interchangeable')
  // …and the region must still not be hideable by CSS (the defect class that arm
  // existed to catch at all).
  assert.doesNotMatch(
    css,
    /(?:div)?\[\s*role\s*=\s*["']?status["']?(?:\s+i)?\s*\][^{]*\{[^}]*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|content-visibility\s*:\s*hidden)/i,
    'no rule may hide the status region')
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
  // asserts — resolve the leaf to its recorder SEAM — so the pin follows the
  // reader instead of being deleted with the call site.
  //
  // ⛔ code-review P2: this block used to say the predicate resolves the leaf "with
  // the leaf as FALLBACK", and that "dropping the `|| harness` fallback reds the
  // first assertion". Neither was true: the implementation has NO fallback
  // (`if (!seam) return false`), and `/const seam = HARNESS_RECORDER\[harness\]/`
  // is a PREFIX of either shape, so it could not have seen one appear or go. The
  // ABSENCE is the behaviour, and it is what is graded now — a leaf with no
  // recorder reads no evidence at all, rather than silently reading a key the
  // server never writes.
  const status = readFileSync(join(here, 'captureStatus.js'), 'utf8')
  assert.match(status, /const seam = HARNESS_RECORDER\[harness\]/,
    'the evidence predicate must resolve through the recorder map')
  assert.doesNotMatch(status, /HARNESS_RECORDER\[harness\][^\n]*\|\|\s*harness/,
    'there is NO `|| harness` fallback — a leaf without a recorder must read no evidence '
    + 'rather than fall back to a key nothing writes')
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
