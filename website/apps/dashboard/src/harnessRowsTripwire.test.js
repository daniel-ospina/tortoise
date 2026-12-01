// harnessRowsTripwire.test.js — the static half of the Settings → Memory
// sources recording rows (#3700 → #4915 → #14907).
// (CI-run via dashboard-js-tests.)
//
// WHAT CHANGED AND WHY THIS FILE IS NOT JUST DELETED. Its subject used to be
// #3700's DISCLOSURE ("· harness reported by your agent"), which #14907 deleted
// from every row. A deleted deliverable's tests go with it — but this file also
// carries the only guard on two things the DOM lane structurally cannot see,
// because they are about `main.jsx` and about COMMENT truth rather than about a
// rendered component:
//
//   1. that `main.jsx` still MOUNTS the row component at all, once, inside
//      `MemorySources`, forwarding the props it reads (a DOM test renders the
//      component, so an unmounted component leaves the DOM lane green);
//   2. that the copy-carrier claims a reader consults — the `#3802`
//      reference-only block, the mount-site comment, and the three "what
//      renders this" notes (harnesses.test.js, captureStatus.js, the snapshot
//      generator) — still describe the code, including after #14907 moved the
//      row's wording again.
//
// So the file is NARROWED, not kept whole: every attribution assertion is gone,
// and what replaces it pins the #14907 row — the state word comes from the copy
// module, the action sentence comes from the copy module (never a literal), the
// deleted words are not rendered by the card, and the support gate still decides
// whether a row carries a claim or a reason. The RENDER-level proof is
// `harnessRowsDom.test.jsx` (vitest + jsdom); it and this file are complementary.
//
// WHAT THIS FILE DOES NOT DO: it cannot see CSS or a DOM-level edit. That is the
// DOM lane's job, and #4915 exists because each hardening of a source pin invited
// the next evasion (see that file for the PR #4890 round-by-round list).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import { stripComments } from './testSupport.js'

const here = dirname(fileURLToPath(import.meta.url))
const mainJsx = readFileSync(join(here, 'main.jsx'), 'utf8')
const cardJsx = readFileSync(join(here, 'harnessStatusCard.jsx'), 'utf8')
const harnessesJs = readFileSync(join(here, 'harnesses.js'), 'utf8')
// Every scan below reads comment-stripped source.
const mainCode = stripComments(mainJsx)
const cardCode = stripComments(cardJsx)

// The state words #14907 DELETED from the product, spelled as literals on
// purpose: they are no longer exported by any copy module, and a test that reads
// its expectation from the code under test cannot catch a rename back.
const DELETED_WORDS_PATTERN = 'not yet observed|installed — waiting for first capture'

// The harness-status card's head — from its class attribute to that div's own
// close (the head's children are <span>s, so the first `</div>` after the class
// is the head's). Slicing keeps the assertions on the ROW rather than the file.
const headStart = cardCode.indexOf('harness-status-head')
assert.notEqual(headStart, -1, 'the harness-status card head must exist')
const headEnd = cardCode.indexOf('</div>', headStart)
assert.notEqual(headEnd, -1, 'the harness-status card head must be closed')
const head = cardCode.slice(headStart, headEnd)

// stripComments documents a seam: a regex/char-class literal that exposes a `/*`
// can open a phantom comment whose closer sits mid-file, shrinking the scanned
// region — so the scans below are vacuous if it swallowed the text they look for.
// testSupport.js requires callers to pin scan coverage with sentinels spread
// across the file (a tail sentinel alone does not catch a mid-file swallow), and
// the markers below sit at several points across EACH file this file scans.
test('#3700/#4915: the comment strip kept the files it is scanning', () => {
  for (const marker of [
    /setWelcomeOrgName/,
    /setWizardShowPaste/,
    /revokeKey/,
    /Connectors/,
    /GraphBackupCell/,
    /MemorySources/,
    /createRoot\(\s*document\s*\.\s*getElementById\(\s*['"]root['"]\s*\)/,
  ]) {
    assert.match(mainCode, marker,
      `stripComments dropped ${marker} from main.jsx — every scan here reads its output, so they would be vacuous`)
  }
  for (const marker of [
    /import\s*\{/,
    /export function HarnessStatusCard/,
    /HARNESS_ORDER\.map/,
    /harness-statuses/,
    /harness-status-head/,
    /harness-status-name/,
    /capture-state/,
    /role="alert"/,
  ]) {
    assert.match(cardCode, marker,
      `stripComments dropped ${marker} from harnessStatusCard.jsx — every scan here reads its output, so they would be vacuous`)
  }
})

// #4915: the DOM lane renders the COMPONENT. Only a source read can see that the
// application still mounts it, and where — an unmounted card would leave the DOM
// suite green while the user sees nothing.
test('#4915/#14907: main.jsx mounts the card once, inside MemorySources, with the props it reads', () => {
  const mounts = [...mainCode.matchAll(/<HarnessStatusCard\b[\s\S]{0,240}?\/>/g)].map((m) => m[0])
  assert.equal(mounts.length, 1,
    'exactly one mount — a second one would render a second, unpinned card')
  assert.match(mounts[0], /\bstate=\{state\}/, 'the mount must pass the live state')
  // ⛔ `sessionsOn` is GONE from the mount (#14907) and its absence is pinned:
  // the switch's effect on the row lives inside the ONE status derivation
  // (`captureStatusForHarness` reads `state.session_recording`), so a forwarded
  // prop would be a second, silently ignored input to a claim about recording —
  // exactly the `install-pending && sessionsOn` pointer gate that this change
  // deleted along with the pointer.
  assert.doesNotMatch(mounts[0], /\bsessionsOn=/,
    'the mount must not pass a recording-switch prop the component does not read')
  assert.match(mounts[0], /\bwizardHarness=\{wizardHarness\}/,
    'the mount must pass the wizard pick the `current` row marker is keyed to')
  // #3513 §2: the surface decides whether the manual-install recipe renders at
  // all (epic #1714 decision #2 — the wizard mount never carries it). A mount
  // that stops forwarding it silently reverts to the fail-closed default and
  // the Settings disclosure disappears, which no DOM test can see (the DOM lane
  // renders the component, not this wiring).
  assert.match(mounts[0], /\bsurface=\{surface\}/,
    'the mount must forward the surface the recipe gate depends on')
  const memorySources = mainCode.indexOf('function MemorySources(props)')
  assert.notEqual(memorySources, -1, 'MemorySources must exist')
  const settingsTab = mainCode.indexOf("\ncreateRoot(document.getElementById('root'))", memorySources)
  assert.ok(settingsTab > memorySources, 'MemorySources must close before the app mounts')
  const body = mainCode.slice(memorySources, settingsTab)
  assert.ok(body.includes(mounts[0]),
    'the card must be mounted INSIDE MemorySources — the one Settings/wizard source list')
})

test('#14907: the head renders the state word from the copy module, and no attribution', () => {
  // The head is the name group plus the state word — that is all #14907 leaves
  // there. Both halves are pinned: the word must come from the row-vocabulary
  // helper (never a literal re-typed in the card, and never the raw table), and
  // the deleted attribution must not reappear in the head in ANY form.
  assert.match(head, /\{\s*supported\s*&&\s*<span className="capture-state">\{\s*stateWord\(h\)\s*\}<\/span>\}/,
    'the state word must be the row-vocabulary helper\'s value, rendered under the support gate')
  assert.doesNotMatch(head, /harnessAttribution|HARNESS_ATTRIBUTION|harness reported by your agent/,
    'the head must carry no attribution — #14907 deleted it from the product')
  assert.match(cardCode, /captureRowStateWordForHarness\(\s*state\s*,\s*h\s*,?\s*\)/,
    'the state word\'s source must be the shared row-vocabulary helper')
})

test('#14907: the action sentence comes from the copy module, with the Copy control beside it', () => {
  // ONE assertion over the render expression: the sentence must be the helper's
  // value (so a literal, a re-derivation or a `false &&` fails), the control must
  // be the row's own component with the SAME sentence (a control that copied a
  // reconstruction would paste text the user never saw), and the whole thing must
  // sit under the support gate — a harness with no recorder gets no control.
  assert.match(cardCode,
    /\{\s*supported\s*&&\s*sentence\s*&&\s*\([\s\S]{0,400}?\{\s*sentence\s*\}[\s\S]{0,200}?<RecordSentenceCopy\s+harness=\{\s*h\s*\}\s+sentence=\{\s*sentence\s*\}\s*\/>/,
    'the action must render the copy module\'s sentence and hand THAT value to the Copy control')
  assert.match(cardCode, /const\s+recordSentence\s*=\s*\(h\)\s*=>\s*captureRecordSentenceForHarness\(\s*state\s*,\s*h\s*,?\s*\)/,
    'the sentence must come from captureRecordSentenceForHarness(state, h)')
  assert.doesNotMatch(cardCode, /tortoise record (?:on|off)/,
    'harnessStatusCard.jsx authors no copy: the `tortoise record` verb lives in captureStatus.js')
  assert.doesNotMatch(cardCode, new RegExp(DELETED_WORDS_PATTERN),
    'the deleted state words must not be re-authored in the card')
  assert.doesNotMatch(cardCode, /CAPTURE_INSTALL_POINTER/,
    'the pointer is deleted — the action sentence replaced it')
})

test('#14907: the attribution constant and its helper are GONE from the codebase', () => {
  // Not merely unreferenced: deleted. A surviving constant is an invitation to
  // re-render it, and the words were the owner's complaint.
  const captureStatusJs = readFileSync(join(here, 'captureStatus.js'), 'utf8')
  const harnessesCode = stripComments(harnessesJs)
  assert.doesNotMatch(harnessesCode, /export const HARNESS_ATTRIBUTION/,
    'HARNESS_ATTRIBUTION must be deleted from harnesses.js')
  assert.doesNotMatch(stripComments(captureStatusJs), /harnessAttributionForHarness/,
    'harnessAttributionForHarness must be deleted from captureStatus.js')
  assert.doesNotMatch(harnessesCode, /harness reported by your agent/,
    'the deleted words must not survive anywhere in the copy module')
})

test('#3513 §2: the Settings summary is named per row and its label comes from the copy module', () => {
  // The Settings mount renders this disclosure once per SUPPORTED row, so an
  // un-named summary is four indistinguishable controls (the ambiguity #3700
  // exists to remove), and an inline literal is a second copy home. The DOM lane
  // asserts the USER-visible name; this pins the SHAPE cheaply, so a later edit
  // that drops either cannot land without a source change here.
  //
  // BOTH ids are pinned, in LABEL-FIRST order: name-from-author REPLACES
  // name-from-content (HTML-AAM), so the row group ALONE would make the four
  // controls distinct by discarding the visible label (WCAG 2.5.3 Label in
  // Name). Dropping either id must fail HERE as well as in the DOM lane.
  assert.match(cardCode, /<summary[^>]*\baria-labelledby=\{\s*`manual-install-label-\$\{h\} harness-note-\$\{h\}`\s*\}/,
    'the Settings summary must announce its VISIBLE label AND its own row\'s name group — ' +
    'the label group alone is four identical controls, the row group alone drops what the control does')
  assert.match(cardCode, /<span id=\{\s*`manual-install-label-\$\{h\}`\s*\}>\s*\{\s*CAPTURE_MANUAL_INSTALL_LABEL\s*\}\s*<\/span>/,
    'the summary label must be rendered from the copy module constant inside the id the name references — not a literal re-typed in the card')
  assert.doesNotMatch(cardCode, /Install manually/,
    'harnessStatusCard.jsx authors no copy: the label lives in captureStatus.js')
})

test('#14907: the card indexes no raw table, in the card or the app', () => {
  // The copy dictionaries are read through helpers so a state can never render a
  // word nobody reviewed, and so the card authors no copy. Pinned on both files:
  // `main.jsx` mounts the card and could otherwise reach around it.
  assert.doesNotMatch(cardCode, /HARNESS_CAPTURE_STATUS_LABEL/,
    'harnessStatusCard.jsx must not index the raw label table')
  assert.doesNotMatch(cardCode, /CAPTURE_ROW_STATE_WORD/,
    'harnessStatusCard.jsx must not index the raw row-word table')
  assert.doesNotMatch(mainCode, /HARNESS_ATTRIBUTION/,
    'main.jsx must not reference HARNESS_ATTRIBUTION — the constant is deleted')
  assert.doesNotMatch(mainCode, /HARNESS_CAPTURE_STATUS_LABEL/,
    'main.jsx must not index the raw label table')
  assert.doesNotMatch(mainCode, /CAPTURE_ROW_STATE_WORD/,
    'main.jsx must not index the raw row-word table')
})

test('#3700 / #4896: the row reads its facts through the module bindings', () => {
  // The assertions above pin the render's SHAPE; these pin its SOURCE. The
  // executed suite calls the module helper and never sees the card's binding.
  //
  // Each binding must come from its helper call, and must not be re-declared: a
  // second declaration shadows the pinned binding.
  for (const [name, call] of [
    ['lastError', 'captureErrorForHarness'],
    ['stateWord', 'captureRowStateWordForHarness'],
    ['recordSentence', 'captureRecordSentenceForHarness'],
  ]) {
    assert.match(
      cardCode,
      new RegExp(`const\\s+${name}\\s*=\\s*\\(h\\)\\s*=>\\s*${call}\\(\\s*state\\s*,\\s*h\\s*,?\\s*\\)\\s*(?:;|\\n|$)`),
      `${name} must come from ${call}(state, h)`)
    assert.equal(
      (cardCode.match(new RegExp(`const\\s+${name}\\s*=`, 'g')) || []).length, 1,
      `${name} must be declared once — any second declaration shadows the pinned binding`)
    assert.doesNotMatch(cardCode, new RegExp(`\\b(?:let|var)\\s+${name}\\s*=`),
      `${name} must not be redeclared with let/var, which shadows the pinned binding`)
  }
})

// #3661: the success screen's capture sentence. The install probe proves an
// install was OBSERVED, not that capture will happen: a hook seam files nothing
// until this machine exports TORTOISE_CAPTURE=1, so an unconditional promise is
// false copy on exactly the seams #3661 is about (Pi is the exception —
// installing its extension IS the opt-in). Sliced between the two sibling
// states so the assertions cannot widen to the file.
const doneStart = mainCode.indexOf("doneCaptureClaim === 'present'")
assert.notEqual(doneStart, -1, 'the done screen\'s capture sentences must exist')
const doneEnd = mainCode.indexOf("doneCaptureClaim === 'install-pending'", doneStart)
assert.notEqual(doneEnd, -1, 'the done screen must keep its three capture states')
const done = mainCode.slice(doneStart, doneEnd)

test('#3661: the done screen promises capture only where no opt-in gates it', () => {
  // The gate and its two sentences are pinned as ONE expression, so dropping the
  // map (which renders the promise unconditionally) or swapping the branches
  // fails here rather than silently shipping a capture promise that cannot hold.
  assert.match(
    done,
    // ⛔ #14918 review cycles 18-19: index the map by SEAM, through HARNESS_RECORDER.
    // `HARNESS_CAPTURE_REQUIRES_OPT_IN` is keyed by capture seam (its key set is
    // pinned to `HARNESS_CAPTURE_INSTALL`'s four) while `wizardHarness` is a
    // chooser LEAF; they differ on exactly one value, `codexDesktop → codex`.
    //
    // ⛔ CYCLE 19 CORRECTION TO THE NOTE ABOVE: cycle 18 claimed this site
    // "promised an un-gated capture" for codexDesktop. It did not — the site was
    // INERT there, because `captureClaimForHarness`'s first line consults
    // `HARNESS_CAPTURE_SUPPORT`, which had no `codexDesktop` key, so
    // `doneCaptureClaim` was 'none' in every state and the whole block was skipped.
    // The indirection is correct and NECESSARY, but until cycle 19 added the
    // missing `HARNESS_CAPTURE_SUPPORT` entry it could never fire. Do not restate
    // cycle 18's rationale: the defect was a MISSING MAP ENTRY, not a wrong
    // branch.
    /HARNESS_CAPTURE_REQUIRES_OPT_IN\[\s*HARNESS_RECORDER\[\s*wizardHarness\s*\]\s*\]\s*\?\s*`[\s\S]*?\$\{\s*CAPTURE_OPT_IN_LINE\s*\}[\s\S]*?`\s*:\s*"Tortoise will capture your agent's sessions\. "/,
    'the future-capture sentence must be the per-seam map choosing between the opt-in ' +
    'sentence (naming CAPTURE_OPT_IN_LINE) and the plain promise — never a blanket clause')
  // The receipt state is deliberately NOT gated: it reports an observed fact.
  assert.match(done, /doneCaptureClaim === 'present' && "Tortoise is capturing your agent's sessions\. "/,
    'the present-tense receipt stays unconditional — it states what was observed')
})

test('#3700 / #4896: the failure line renders only on a supported row', () => {
  // #4896: the per-harness failure sub-line used to render on unsupported rows,
  // where the card states the capability is unavailable — a per-harness claim
  // (and, since #3700, a disclosure the predicate would not have produced).
  // Pinned here: the support gate the row derives and the failure line's use of
  // it, plus that the alert renders the helper's value. The sentence itself is
  // pinned by the binding test above and by the executed assertion on
  // `HARNESS_CAPTURE_LAST_ATTEMPT`, which fails if a caveat is added to the copy.
  assert.match(cardCode, /const\s+supported\s*=\s*!!HARNESS_CAPTURE_SUPPORT\[h\]/,
    'the row\'s support gate must be the DOUBLE negation of HARNESS_CAPTURE_SUPPORT[h] — never hard-coded, and never a single `!` (the inverted gate)')
  assert.match(cardCode, /\{\s*supported\s*&&\s*lastError\(h\)\s*&&/,
    'the failure line must sit inside the capture-support guard — with no leading `!`')
  assert.match(cardCode, /role="alert"[\s\S]{0,160}\{\s*lastError\(h\)\s*\}/,
    'the alert must render the helper\'s value')
})

test('#14907: the failure alert stands alone inside its row', () => {
  // #3700 made the alert `aria-describedby` the name group so the announcement
  // carried the attribution. #14907 deletes the attribution, so the linkage has
  // nothing left to carry: re-pointing it at the name group would make the
  // assertive announcement read "Claude Code No sessions yet Last attempt —
  // timed out", restating the row instead of leading with the failure. The
  // alert therefore describes itself with a NAME-ONLY target
  // (`harness-alert-name-${h}`), never the row group.
  //
  // Mutation: describe the alert with the row name group
  // (`harness-note-${h}`) — the announced string then restates the state word.
  assert.doesNotMatch(cardCode, /role="alert"\s+aria-describedby=\{`harness-note-/,
    'the alert must not describe itself with the row name group — that group carries the state word')
  assert.match(cardCode, /id=\{`harness-alert-name-\$\{h\}`\}/,
    'the alert needs a NAME-ONLY target, or two failing rows announce the same sentence')
  const nameId = cardCode.match(/className="harness-status-name"\s+id=\{`([^`]+)`\}/)
  assert.ok(nameId, 'the row name group keeps its id — the Copy control and the summary name reference it')
})

test('#3513 §2: the mount-site comment does not claim the card\'s output is unchanged', () => {
  // The card's DOM output DID change in #3513 §2 — the row now renders from
  // `surface` (pointer on every mount, plus the Settings mount's collapsed
  // manual-install disclosure) — and the comment above the mount is where a
  // reader looks before adding a fourth surface. The `#4915` EXTRACTION was
  // byte-identical; the claim that the OUTPUT is may not be reasserted.
  //
  // Pre-fix the comment read "…the block that used to sit inline here —
  // byte-identical output, one import", so the first assertion fails on it.
  // The second arm keeps the replacement honest: it must say WHAT changed, not
  // merely drop the word.
  const mountAt = mainJsx.indexOf('<HarnessStatusCard state={state} wizardHarness={wizardHarness} surface={surface} />')
  assert.notEqual(mountAt, -1, 'the MemorySources card mount must exist')
  const commentStart = mainJsx.lastIndexOf('{/*', mountAt)
  const commentEnd = mainJsx.indexOf('*/}', commentStart)
  assert.ok(commentStart > -1 && commentEnd > commentStart && commentEnd < mountAt,
    'the mount must carry a comment block directly above it')
  const mountComment = mainJsx.slice(commentStart, commentEnd)
  assert.doesNotMatch(mountComment, /byte-identical output/,
    'the mount-site comment still claims the card renders byte-identical output — ' +
    '#3513 §2 changed the output on purpose (see harnessStatusCard.jsx)')
  assert.match(mountComment, /#3513/,
    'the mount-site comment must scope the #4915 extraction claim and name the change that altered the output')
})

test('#3802: the reference-only block names the LIVE carrier of HARNESS_CAPTURE_INSTALL', () => {
  // `HARNESS_INSTALL`'s block exists to tell a future editor where each
  // reference-only constant's LIVE carrier is. After #3513 §2 the capture
  // recipe's carrier is the Settings mount's collapsed disclosure in
  // `harnessStatusCard.jsx` — NOT a row in `main.jsx` (zero reads of
  // `HARNESS_CAPTURE_INSTALL` there) and NOT "the copy a user actually pastes"
  // (the agent prompt installs the recorder). ⚠️ Since #14907 the row renders the
  // ACTION SENTENCE (`captureRecordSentenceForHarness`) and the
  // `CAPTURE_INSTALL_POINTER` constant is DELETED — never describe that row as
  // rendering a pointer.
  //
  // Pre-fix the bullet read "the Memory-sources capture row in `main.jsx`, the
  // copy a user actually pastes for session capture", so all three arms fail on
  // it: no `harnessStatusCard.jsx`, and both retired phrasings present.
  const blockStart = harnessesJs.indexOf('REFERENCE-ONLY COPY (#3802)')
  assert.notEqual(blockStart, -1, 'the #3802 reference-only block must exist')
  const blockEnd = harnessesJs.indexOf('export const HARNESS_INSTALL = {', blockStart)
  assert.notEqual(blockEnd, -1, 'the reference-only block must precede HARNESS_INSTALL')
  const block = harnessesJs.slice(blockStart, blockEnd)
  const bullet = block.match(/\/\/\s*\*\s*`HARNESS_CAPTURE_INSTALL`[\s\S]*?;\n/)
  assert.ok(bullet, 'the block must list HARNESS_CAPTURE_INSTALL as a shipped-copy carrier')
  const carrier = bullet[0]
  assert.match(carrier, /harnessStatusCard\.jsx/,
    'the carrier must name harnessStatusCard.jsx — that is where the recipe renders')
  assert.doesNotMatch(carrier, /capture row in `main\.jsx`/,
    'the carrier still points at a row in main.jsx, which has no read of this constant')
  assert.doesNotMatch(carrier, /the copy a user actually pastes/,
    'the carrier still calls this "the copy a user actually pastes" — the agent prompt ' +
    'installs the recorder and the row renders the action sentence (#3513 §2 / #3517)')
})

test('#3513 §2: no source still names `main.jsx` as the capture recipe\'s render site', () => {
  // #3513 §2 / #14907: the recipe renders ONLY in the Settings mount's collapsed
  // `details.manual-install` (`harnessStatusCard.jsx`) — the row itself renders
  // STATUS and the ACTION SENTENCE, and `main.jsx` has ZERO reads of
  // `HARNESS_CAPTURE_INSTALL`. Three comments say where each constant renders, and
  // each one sits exactly where a future editor asks "what renders this / what
  // does this test prove" — the `#3802` rationale in `harnesses.test.js` (so the
  // capability claim would name a file that renders nothing), the row-vocabulary
  // note in `captureStatus.js`, and the coverage list in
  // `scripts/gen-wizard-prompts-snapshot.mjs`, the file that calls itself the ONLY
  // copy guard (so a surface would look pinned in a place that does not render
  // it).
  //
  // These are read RAW, not comment-stripped: the claim IS the comment text.
  // Pre-fix each slice names `main.jsx` and none names `harnessStatusCard.jsx`,
  // so every assertion below fails on it.
  const read = (p) => readFileSync(join(here, p), 'utf8')

  // (a) harnesses.test.js — the #3802 rationale and its failure message.
  const harnessTest = read('harnesses.test.js')
  const rationaleStart = harnessTest.indexOf('#3802: the claim must be satisfied by the surface a user RECEIVES')
  assert.notEqual(rationaleStart, -1, 'the #3802 rationale must exist in harnesses.test.js')
  const rationaleEnd = harnessTest.indexOf("test('#3575: HARNESS_INSTALL.pi", rationaleStart)
  assert.notEqual(rationaleEnd, -1, 'the #3802 rationale must end at the next test')
  const rationale = harnessTest.slice(rationaleStart, rationaleEnd)
  assert.match(rationale, /harnessStatusCard\.jsx/,
    'the #3802 rationale must name harnessStatusCard.jsx — that is where the recipe renders')
  assert.doesNotMatch(rationale, /capture row \(main\.jsx\)/,
    'the rationale still calls HARNESS_CAPTURE_INSTALL a capture row in main.jsx, which has ' +
    'zero reads of it since #3513 §2')
  assert.doesNotMatch(rationale, /the capture row a user receives/,
    'the failure message still calls this "the capture row a user receives" — the row renders ' +
    'the action sentence; what renders the recipe is the Settings disclosure')

  // (b) captureStatus.js — the row-vocabulary note that replaced the attribution
  // note (#14907). It must still point at the module that renders the row, and
  // must not resurrect the pointer's wording — the sentence replaced the pointer,
  // so a note still describing a pointer would send an editor to a deleted
  // constant.
  const captureStatus = read('captureStatus.js')
  const rowsStart = captureStatus.indexOf('#14907: the row\'s own vocabulary')
  assert.notEqual(rowsStart, -1, 'the #14907 row-vocabulary note must exist in captureStatus.js')
  // The note ends where the vocabulary it documents begins — the words table.
  const rowsEnd = captureStatus.indexOf('export const CAPTURE_ROW_STATE_WORD', rowsStart)
  assert.notEqual(rowsEnd, -1, 'the row-vocabulary note must precede the words it documents')
  const rowsNote = captureStatus.slice(rowsStart, rowsEnd)
  assert.match(rowsNote, /harnessStatusCard/,
    'the row-vocabulary note must name the module that renders the row (#4915 moved it out of main.jsx)')
  assert.doesNotMatch(rowsNote, /render sites in `?main\.jsx/,
    'the note still points at render sites in main.jsx, which only MOUNTS the card')
  assert.doesNotMatch(captureStatus, /CAPTURE_INSTALL_POINTER/,
    'the install pointer is deleted (#14907) — the action sentence replaced it')

  // (c) the snapshot generator's coverage list — the documented ONLY copy guard.
  const snapshotScript = read('../scripts/gen-wizard-prompts-snapshot.mjs')
  const coverageStart = snapshotScript.indexOf('COVERAGE (#4820 review, cycle 9)')
  assert.notEqual(coverageStart, -1, 'the COVERAGE block must exist in the snapshot generator')
  const coverageEnd = snapshotScript.indexOf('HARNESS_SKILLS is DELIBERATELY absent', coverageStart)
  assert.notEqual(coverageEnd, -1, 'the COVERAGE block must list the absences at its end')
  const coverage = snapshotScript.slice(coverageStart, coverageEnd)
  assert.match(coverage, /HARNESS_CAPTURE_INSTALL[\s\S]{0,400}?harnessStatusCard\.jsx/,
    'the coverage list must name harnessStatusCard.jsx as HARNESS_CAPTURE_INSTALL\'s render site')
  assert.doesNotMatch(coverage, /main\.jsx:10025/,
    'the coverage list still points at main.jsx:10025, where this constant is never read')
  assert.doesNotMatch(coverage, /the Pi capture row/,
    'the coverage list still calls the Pi capture row a live render site — it renders the action sentence')
  assert.doesNotMatch(coverage, /CAPTURE_INSTALL_POINTER/,
    'the coverage list still names CAPTURE_INSTALL_POINTER — that constant was DELETED in #14907, '
    + 'so a note pointing at it sends an editor to code that no longer exists')
})
