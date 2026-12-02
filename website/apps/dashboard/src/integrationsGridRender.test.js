// integrationsGridRender.test.js — #3513: the RENDERED contract of the
// Data-sources step and the integration grid, pinned against the real source.
//
// WHY A SOURCE PIN AND NOT ONLY AN E2E SPEC. The dashboard e2e spec
// (tests/e2e/test_dashboard_onboarding.py) drives the built bundle and is the
// stronger check — it runs in the `dashboard-e2e` CI job. This file is the
// fast, always-run backstop for the STRUCTURAL contract (step indices, the
// branch wiring, the dialog attributes, the single-presentation rule) so a
// refactor that drops the grid fails here without a browser. The two are
// complementary: e2e owns the interaction, this owns the wiring. Reads main.jsx
// / wizardFlow.js as TEXT (the wizardConnectTripwire.test.js pattern).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { WIZARD_STEPS } from './wizardFlow.js'
import { DATA_SOURCES_ORDER } from './integrationsGrid.js'
import { DEMAND_SURFACE_SETTINGS, DEMAND_SURFACE_WIZARD } from './demandCapture.js'
// ⛔ The MOUNT pins below read STRIPPED source, not raw. A JSX comment holding the
// same text satisfies a raw `src.match` — `{/* <HarnessStatusCard state={state}
// surface={surface} /> */}` — so a raw pin certifies a tree with NO card mounted at
// all: measured on this file's first cut, that mutant left THIS file 16/16 green (and,
// against a stale `dist/`, the static suite 1205/1205; after `npm test`'s rebuild it is
// 1204/1205 — the one catch is `distBundle.test.js`'s presence ratchet, which sees total
// ABSENCE in a built bundle and nothing about the mount SITE). The record of a source pin
// being walked round six times is `captureRowsDom.test.jsx`'s header, and the JSX-comment
// case is one of them. `stripComments` is what the comment-strip-aware pins use
// (`wizardConnectTripwire`, `mintTripwire`, `tdzDepsTripwire`, `keyExpiryTripwire`) —
// NOT every sibling, which is why these pins say which form they use.
import { stripComments } from './testSupport.js'
// The containment arm below walks the AST, not a text slice (#14960 finding 1):
// `parseModule` / `jsxElementsNamed` are the same Babel parse
// `@vitejs/plugin-react` already runs on main.jsx, and they answer "which node
// ENCLOSES this element", which no string index can.
import { enclosingDeclarationName, jsxElementsNamed, parseModule } from './wizardRenderedCopy.js'

const here = dirname(fileURLToPath(import.meta.url))
const src = readFileSync(join(here, 'main.jsx'), 'utf8')
// ⛔ EVERY MOUNT AND ELEMENT-BEHAVIOUR LITERAL below is matched against
// `mainCode`, never raw `src` — a JSX comment quoting a mount, a `<ul>`, an
// `<img>` or a dialog attribute satisfies a raw match, so a raw pin certifies a
// tree with no such node in it (#14960; converted one class at a time as reviews
// found them: the mounts in cycles 1-2, the sr-only region and the grid in
// cycle 3, the logo branch, the Show-more gate, the dialog focus pair and the
// fail-closed default in cycle 4, the dialog CONTRACT and the shared prop bundle
// in cycle 5). EXCEPT the THREE raw readers named below, which need raw source
// for a stated reason — if that number ever changes, change this sentence:
//   * `doneBranch()` — its BOUND is the `⛔ ARCHIVED` marker, which IS comment
//     text (stripping first would delete it). Its CONTENT is graded through
//     `doneCode()` below, which IS stripped — the bound and the claim are two
//     different things, and grading the content raw was a false pass (#14960
//     cycle 6: a commented-out `← Back` left the whole suite green);
//   * the negative scan `assert.doesNotMatch(src, /of 4:/)` — raw is the
//     fail-closed side there (a comment containing `of 4:` trips it);
//   * `parseModule(src)` — that one is an AST, not a text match: a JSX comment
//     parses to `JSXEmptyExpression`, never a `JSXElement`.
const mainCode = stripComments(src)
// The grid's OPENING TAG: `<ul>` plus its two STATIC attributes. ONE regex,
// used by the presence row and by `gridSlice()`'s start anchor, so a reflow can
// never red one and green the other. Whitespace-tolerant on purpose: prettier
// wrapping the attributes onto separate lines is a benign rewrite and used to
// red `gridSlice()` with the grid intact (#14960 cycle 5).
const GRID_OPEN = /<ul\b[^>]*\bclassName="integrations-grid"[^>]*\baria-label="Memory sources"/
const indexCss = readFileSync(join(here, 'index.css'), 'utf8')

// The live wizard's step-3 branch (the Data-sources screen) up to the next
// top-level branch. Anchored on the exact guard so a renumber fails loud.
function dataSourcesBranch() {
  // ⛔ STRIPPED (see `mainCode`): every assertion made over this slice is a claim
  // about the MOUNT, so it must not be satisfiable by a comment quoting the mount.
  // Both anchors are code (`wizardStep === 3` guards), so they index `mainCode`
  // unchanged — this is a conversion, not an offset.
  const start = mainCode.indexOf('{wizardStep === 3 && (')
  assert.ok(start > -1, 'the Data-sources step (wizardStep === 3) must render')
  const end = mainCode.indexOf('{wizardStep === 4 && (', start)
  assert.ok(end > start, 'the done step (wizardStep === 4) must follow the Data-sources step')
  return mainCode.slice(start, end)
}

// The live `done` branch, BOUNDED at the ARCHIVED rollback marker. An
// unbounded slice to EOF also contains the dead legacy render, which carries a
// byte-identical `← Back` button — so a live-handler assertion evaluated over it
// is satisfied by dead code and cannot fail on the regression it names (review
// P2). Refuse a slice to EOF, the wizardConnectTripwire.test.js pattern.
function doneBranch() {
  const start = src.indexOf('{wizardStep === 4 && (')
  assert.ok(start > -1, 'the done step (wizardStep === 4) must render')
  const end = src.indexOf('⛔ ARCHIVED', start)
  assert.ok(end > start,
    'the ARCHIVED rollback marker must follow the live done branch — refusing a slice to EOF')
  return src.slice(start, end)
}

// ⛔ THE BOUND IS RAW, THE CONTENT IS NOT (#14960 cycle 6). `doneBranch`'s end
// anchor IS the `⛔ ARCHIVED` comment, so stripping inside it would delete the
// bound — but every assertion made over its CONTENT is a claim about an element
// (the `← Back` button, the back-to-grid affordance), and a JSX comment quoting
// that button satisfied the raw slice: measured, replacing the live button with
// `{/* <button …>← Back</button> */}` left this file 16/16 and the whole static
// suite 1206/1206 GREEN with no Back control rendered. So the content is graded
// through this.
const doneCode = () => stripComments(doneBranch())

test('#3513: the Data-sources step is index 3 and done is index 4', () => {
  assert.equal(WIZARD_STEPS.length, 5)
  assert.equal(WIZARD_STEPS[3].id, 'data-sources')
  assert.equal(WIZARD_STEPS[4].id, 'done')
})

test('#3513: the step renders the grid through the ONE shared component', () => {
  const branch = dataSourcesBranch()
  assert.match(branch, /<MemorySources\s*\{\.\.\.memorySourcesProps\}\s*order=\{DATA_SOURCES_ORDER\}/,
    'the wizard mount must pass the explicit order')
  // #3514: `surface` is BACK, and this time it is READ — it is the request
  // body's `surface` field (`tortoise/demand.py::DEMAND_PROPS`), so the wizard
  // click is distinguishable from a Settings click in the demand record. The
  // earlier P2 dropped it because nothing read it; the wizard mount now must
  // pass its own value, and `demandCaptureRender.test.js` pins that the
  // component consumes it. #3513 §2 (which landed after this branch diverged)
  // pins the SAME prop for the recipe gate, so the value is the shared constant
  // `DEMAND_SURFACE_WIZARD` (= 'wizard') rather than a second string literal:
  // one prop, one value, two readers — the full surface assertion lives in the
  // dedicated test below.
  assert.match(branch, /surface=\{DEMAND_SURFACE_WIZARD\}/,
    'the wizard mount must declare its surface (the recipe gate AND the demand record read it)')
  // review P2: the wizard is the ONE mount that knows the connect-step pick, so
  // it must pass it — null when no pick was established, so the 'claude' default
  // is never presented as a user choice.
  assert.match(branch, /wizardHarness=\{harnessPickEstablished \? wizardHarness : null\}/,
    "the wizard mount must mark the user's own harness row current")
})

test('#3513/#14918: ONE forward control reaches done (index 4); Back lands on connect', () => {
  const branch = dataSourcesBranch()
  // ⛔ #14918 review cycle 6: this arm used to render TWO forward controls side
  // by side — `Skip` (which set `wizardPaused`) and `Continue`, both advancing
  // to index 4. `wizardStageLabel` no longer selects on `paused`, so the two
  // were identical in outcome: a redundant control plus a write to state
  // nothing reads. The count is now 1 DELIBERATELY — `wizardStep(4)` is reached
  // by the single Continue, and Back is the only other way off the step.
  assert.equal((branch.match(/setWizardStep\(4\)/g) || []).length, 1,
    'the grid step must offer exactly ONE control that advances to index 4')
  assert.doesNotMatch(branch, />Skip</,
    'a second forward control that reaches the same index is the redundancy #14918 removed')
  assert.match(branch, /onClick=\{\(\) => setWizardStep\(2\)\}>← Back<\/button>/,
    'Back from the grid lands on the connect step')
})

test('#3513: the done step Back handler lands on the grid (index 3), not connect', () => {
  const branch = doneBranch()
  // Non-vacuity: the dead ARCHIVED block below holds a byte-identical Back
  // button, so the slice must exclude it — otherwise this assertion passes on
  // the archived copy alone and the live handler is unpinned (review P2).
  assert.doesNotMatch(branch, /⛔ ARCHIVED/, 'the done slice must exclude the dead rollback render')
  assert.match(doneCode(), /onClick=\{\(\) => setWizardStep\(3\)\}>← Back<\/button>/,
    'Back from done must land on the Data-sources step so the renumber cannot re-fire the advance')
  assert.doesNotMatch(doneCode(), /onClick=\{\(\) => setWizardStep\(2\)\}>← Back<\/button>/,
    'the done step must not Back into connect')
})

test('#3513: done names the incomplete GitHub setup and offers the grid again', () => {
  const code = doneCode()
  assert.match(code, /!githubConnected && \(/, 'the incomplete-setup variant is gated on the unconnected org')
  assert.match(code, /GitHub was not connected/, 'it names what did not finish')
  assert.match(code, /Back to sources/, 'and carries a back-to-grid affordance')
})

test('#3513: the sr-only announcement no longer hardcodes the step count', () => {
  assert.doesNotMatch(src, /of 4:/, 'no "of 4" literal may survive the renumber')
  assert.match(mainCode, /setWizardStepAnnounce\(wizardStepAnnouncement\(wizardStep,/,
    'the announcement is the one derived helper (count from WIZARD_STEPS)')
  // Whitespace-tolerant on purpose (#14960 cycle 4): the exact single-line form
  // reddened a prettier reflow and an added `aria-atomic="true"`, i.e. it graded
  // SPELLING. The mount pins 40 lines below tolerate both; so does this.
  // …and attribute-ORDER-tolerant (#14960 cycle 6): `aria-atomic="true"` inserted
  // in the MIDDLE reddened the previous form, while appending it did not — an
  // asymmetry that graded spelling rather than the region.
  assert.match(mainCode,
    /<span\b[^>]*\bclassName="sr-only"[^>]*\brole="status"[^>]*\baria-live="polite"[^>]*>\s*\{wizardStepAnnounce\}\s*<\/span>/,
    'the sr-only region still renders the announced string')
})

test('#3513: MemorySources renders the tile grid as the single source-list presentation', () => {
  // …and whitespace/prop-tolerant for the same reason: `<ul` + its two STATIC
  // attributes, not one exact line, so a reflow or an added attribute is not a
  // corpse (a reflowed `<ul>` reddened the same three rows a DELETED grid does).
  assert.match(mainCode, GRID_OPEN, 'the grid is the list presentation')
  assert.match(mainCode, /\{gridTiles\.map\(\(t\) => \{/, 'it maps the ordered tiles')
  // the SAME component is mounted at all three sites (the two live mounts plus
  // the dead ARCHIVED block); the LIVE mounts declare which surface they are
  // (#3513 §2 — the surface decides whether the manual-install recipe renders —
  // and, since #3514, which surface the demand record names). The dead block
  // renders its own inline subset and is not a spread site, so it carries none.
  assert.equal((mainCode.match(/<MemorySources/g) || []).length, 3,
    'Settings + wizard + the dead archived block')
})

// #14907: the grid's END anchor is resolved FROM the grid's start — the moved
// "Captured sessions are filed…" disclosure now renders on the harness step,
// ABOVE the grid, so a bare `indexOf('integration-disclosure')` would slice
// backwards into an empty window and every assertion below would pass over
// nothing.
function gridSlice(source) {
  // called with `mainCode`: both anchors are code, so a commented-out grid cannot
  // satisfy the slice (the cycle-3 finding — a JSX comment quoting the `<ul>`
  // left three rows green). The start anchor is the SAME whitespace-tolerant
  // regex as the presence row above: anchoring on the exact single-line spelling
  // reddened both rows below under a prettier reflow with the grid intact
  // (#14960 cycle 5, the "grades spelling" class).
  const startMatch = GRID_OPEN.exec(source)
  assert.ok(startMatch, 'the integrations grid must render')
  const start = startMatch.index
  // The panel that follows the grid bounds it. (#14907 moved the old
  // `integration-disclosure` anchor out of this component and onto the harness
  // step, above the grid, so it can no longer terminate the slice.)
  const end = source.indexOf('id="integration-panel-issues"', start)
  assert.ok(end > start, 'the issues panel must follow the grid — refusing a backwards slice')
  return source.slice(start, end)
}

test('#3513: every tile is a real button with a state-bearing aria-label and no disabled state', () => {
  const grid = gridSlice(mainCode)
  assert.match(grid, /<button/, 'a tile is a real interactive control')
  assert.match(grid, /aria-label=\{tileAriaLabel\(t, tileStatusInputs\)\}/,
    'the label names the integration AND its state')
  assert.match(grid, /data-integration-key=\{t\.key\}/, 'the demand key travels with the tile')
  assert.doesNotMatch(grid, /\bdisabled\s*=/, 'no tile may carry a disabled attribute — not even a coming-soon one')
})

test('#3513: a coming-soon tile is full contrast with a badge and opens the demand dialog', () => {
  const grid = gridSlice(mainCode)
  assert.match(grid, /Coming soon/, 'the badge is the state signal')
  assert.match(grid, /isComingSoon \? openComingSoon\(t\.key, e\.currentTarget\)/,
    'a coming-soon tile stays clickable and opens the dialog')
  assert.match(grid, /openComingSoon\(t\.key, e\.currentTarget\) : setOpenTile\(t\.source\)/,
    'a shipped tile expands its panel instead')
})

test('#3513: the coming-soon dialog carries the pinned modal contract', () => {
  // ⛔ `mainCode`: these three are ELEMENT-BEHAVIOUR literals (JSX attributes),
  // and a JSX comment quoting the dialog satisfied the raw form while the tree
  // rendered none of it (#14960 cycle 5).
  // ⛔ PINNED TO THE ELEMENT (#14960 cycle 6): `main.jsx` renders SEVEN dialogs, so a
  // file-wide `/role="dialog"/` was satisfied by any of the other six — deleting the
  // integration modal's own attributes left this row green. The slice starts at its
  // class and covers the opening tag.
  const modalAt = mainCode.indexOf('className="integration-modal"')
  assert.ok(modalAt > -1, 'the coming-soon dialog must still carry its class')
  const modalTag = mainCode.slice(modalAt, mainCode.indexOf('>', modalAt) + 1)
  assert.match(modalTag, /role="dialog"/, 'role=dialog')
  assert.match(modalTag, /aria-modal="true"/, 'aria-modal')
  assert.match(modalTag, /aria-labelledby="integration-modal-title"/, 'labelled by the heading')
  // #8670: the handler now dispatches Tab (containment) AND Escape. The
  // Escape branch is unchanged in behaviour — closeComingSoon still runs on it —
  // and the `else if` keeps Tab from falling through to it.
  assert.match(mainCode,
    /onKeyDown=\{\(e\) => \{[\s\S]{0,700}?else if \(e\.key === 'Escape'\) closeComingSoon\(\)/,
    'Escape closes')
  // #8670: and the card owes the APG containment pair — a modal that announces
  // itself as one must contain its tab sequence.
  assert.match(mainCode,
    /onKeyDown=\{\(e\) => \{[\s\S]{0,700}?if \(e\.key === 'Tab'\) \{ if \(containTabFocus\(e\.currentTarget, \{ shiftKey: e\.shiftKey \}\)\) e\.preventDefault\(\) \}/,
    'Tab/Shift+Tab wrap inside the dialog (#8670, the #2577 containment set)')
  assert.match(mainCode, /autoFocus\s*\n\s*ref=\{comingSoonCloseRef\}/,
    'initial focus moves into the dialog (Close autoFocuses, #3513)')
  // #3514 review P2: the recorded/failed controls do NOT get focus from
  // `autoFocus` — React fires that only on MOUNT, and the failed branch
  // reconciles the primary in place, so the prop never fired there. The
  // transition MOVES focus, and the runtime property (document.activeElement
  // while the POST is in flight) is asserted in the browser lane
  // (tests/e2e/test_dashboard_onboarding.py).
  assert.match(mainCode, /comingSoonStatus === DEMAND_RECORDED\) comingSoonDismissRef\.current\?\.focus\(\)/,
    'the recorded transition moves focus to Dismiss')
  assert.match(mainCode, /comingSoonStatus === DEMAND_FAILED\) comingSoonRetryRef\.current\?\.focus\(\)/,
    'the failed transition moves focus to Retry')
  assert.match(mainCode, /requestAnimationFrame\(\(\) => restoreFocus\(comingSoonRestoreRef\)\)/,
    'closing returns focus to the invoking tile (dialogFocus.js)')
})

test('#3513: the bound is enforced and the expansion resets per open', () => {
  // #14918 review cycle 4: the call also carries the per-mount `exclude` now,
  // because THIS group (not `orderedTiles`, whose coming-soon arm the page
  // discards) is what the grid renders — the exclusion has to reach it here.
  assert.match(mainCode, /visibleComingSoon\(\{ expanded: comingSoonExpanded, exclude: gridExclude \}\)/,
    'the group is bounded, and carries the same per-mount exclusion as the shipped arm')
  assert.match(mainCode, /comingSoon\.overBound && \(/, 'Show more renders only when it reveals something')
  assert.match(mainCode, /const closeComingSoon = \(\) => \{\s*setComingSoonKey\(null\)\s*setComingSoonExpanded\(false\)/,
    'the expanded state resets on close (per-open, never persisted)')
})

test('#3513: the grid order is a prop, never the array literal', () => {
  // the shared prop bundle carries the explicit order and BOTH mounts spread it
  // ⛔ `mainCode` (cycle 5): both bundle keys are CODE, and a `//`-commented key
  // satisfied the raw form — measured: `// order: DATA_SOURCES_ORDER,` left the
  // full static suite 1206/0 (the row claiming the bundle declares it stayed
  // green with the key gone).
  assert.match(mainCode, /order: DATA_SOURCES_ORDER,/, 'the prop bundle declares the order explicitly')
  assert.match(mainCode, /<MemorySources \{\.\.\.memorySourcesProps\} \/>/,
    'Settings spreads the same bundle (same order)')
  // #3514: the surface a click came from rides the SAME bundle (Settings is the
  // default) and the wizard overrides it, so no mount can forget to say where
  // its click came from — and a third mount cannot appear without one. #3513 §2
  // pins the same wiring for the recipe gate; the dedicated test below owns it,
  // so this arm only requires the bundle to carry the Settings surface.
  assert.match(mainCode, /surface: DEMAND_SURFACE_SETTINGS,/,
    'the shared bundle carries the Settings surface')
  assert.match(mainCode, /<MemorySources[\s\S]{0,200}?surface=\{DEMAND_SURFACE_WIZARD\}/,
    'the wizard mount overrides it — the two mounts genuinely differ')

  // the order itself is the pinned ship order, declared once in the module
  assert.deepEqual([...DATA_SOURCES_ORDER], ['agent_sessions', 'github_issues', 'github_documents'])
})

test('#3513 §2: the surface prop is explicit at BOTH live mounts (the recipe gate depends on it)', () => {
  // Epic #1714 decision #2: the install runs in the agent prompt, the WIZARD
  // mount never carries the recipe, and the SETTINGS mount carries it COLLAPSED.
  // That split is invisible to the DOM lane (it renders the component, not the
  // wiring), so both call sites are pinned here. The bundle default is
  // 'settings' and the wizard OVERRIDES it — the same shape as `wizardHarness`,
  // so the two live mounts cannot drift into one rendering.
  //
  // #8974 landed this decision on main AFTER #3514 was authored; the merge keeps
  // main's FAIL-CLOSED default verbatim and expresses the two values through the
  // shared constants #3514 introduced (`demandCapture.js`), which are the same
  // two strings — asserted below, so the constant form cannot drift into a third
  // surface behind these pins.
  assert.equal(DEMAND_SURFACE_SETTINGS, 'settings',
    'the Settings surface constant is the value the recipe gate compares')
  assert.equal(DEMAND_SURFACE_WIZARD, 'wizard',
    'the wizard surface constant is the value the recipe gate compares')
  assert.match(mainCode, /\bsurface: DEMAND_SURFACE_SETTINGS,/, 'the shared prop bundle is the Settings surface')
  assert.match(mainCode, /<MemorySources[\s\S]{0,200}?\bsurface=\{DEMAND_SURFACE_WIZARD\}/,
    'the wizard mount overrides the surface — the one mount that must never carry the recipe')
  // and MemorySources must FORWARD it to the row that renders the recipe —
  // over STRIPPED source, like the mount pins below: a JSX comment quoting the
  // element must not satisfy a raw match (the same evasion, one pin up).
  assert.match(mainCode, /<HarnessStatusCard[\s\S]{0,400}?\bsurface=\{surface\}/,
    'the row must be told its surface, or the recipe gate cannot fire')
  // ── THE MOUNT-WIRING HALF (#14907 review, fresh context, mutation-proven) ──
  // `harnessDisclosureTripwire.test.js` was deleted with the attribution it
  // pinned, and it ALSO carried this half: "exactly one mount" and "the mount
  // passes the LIVE state". Neither was moved, and `captureRowsDom.test.jsx`
  // cannot replace them — it renders the COMPONENT with fabricated props, so it
  // supplies `state` itself and is blind to the wiring. Both are needed because
  // a mount without `state` resolves every row to `off` (`captureStatusForHarness
  // (undefined, …)`), so the interface tells the user recording is off WHILE IT
  // IS ON and offers no Copy control — the exact screen stage 4 exists to fix.
  // Measured before these two lines existed: dropping `state={state}` from the
  // mount left the whole dashboard suite green, and adding a second
  // `<HarnessStatusCard state={state} surface={surface} />` left the mount/wiring
  // suites green — i.e. NOTHING in the tree carried either pin (the only
  // `<HarnessStatusCard` assertion at that head was `surface={surface}`, further
  // up this test). Reproduce with the two mutants, not with a borrowed count:
  // delete `state={state}` from `main.jsx`'s mount, then add a second mount.
  //
  // ⛔ AND OVER STRIPPED SOURCE, for the reason the import at the top of this
  // file states: a JSX comment quoting the mount satisfies a raw match.
  assert.match(mainCode, /<HarnessStatusCard[\s\S]{0,400}?\bstate=\{state\}/,
    'the mount must pass the LIVE state, or every row reads `off` with no action')
  // …and it must be mounted INSIDE `function MemorySources(props)`, not merely
  // somewhere in the file: the deleted tripwire's third arm. A card rendered
  // anywhere else is a second, unpinned list.
  //
  // ⛔ THIS ARM USED TO BOUND ITS SLICE AT THE `createRoot` LINE, AND THAT BOUND
  // WAS THE BUG (#14960 review, fresh context, mutation-proven). `MemorySources`
  // closes 70 lines BEFORE it, and two further top-level components
  // (`GithubIndexStatus`, `DocsIndexStatus`) sit in between — so the slice tested
  // "the literal occurs somewhere in the last 843 lines", while the message and
  // the comment above both claimed containment. Moving the mount into
  // `DocsIndexStatus` left every pin green with Settings → Memory sources
  // rendering no card at all: a corpse certified by a different door.
  //
  // So the bound is the enclosing node's own END, taken from the AST. It is also
  // spelling-proof, which the old `body.includes('<HarnessStatusCard state={state}
  // surface={surface} />')` was not: a formatted rewrite (prettier wrapping the
  // attributes, an added prop) reddened it with the wiring intact.
  const mounts = jsxElementsNamed(parseModule(src), 'HarnessStatusCard')
  assert.equal(mounts.length, 1,
    'exactly one mount — a second one would render a second, unpinned card')
  // The mount's TOP-LEVEL declaration: a mount inside a nested helper of
  // `MemorySources` still belongs to it; a helper extracted to module scope (the
  // `MemorySourcesCard` corpse) does not.
  const owner = enclosingDeclarationName(mounts[0].ancestors)
  assert.equal(owner, 'MemorySources',
    'the card must be mounted INSIDE `function MemorySources(props)` — '
    + `found in ${owner ? `\`${owner}\`` : 'no top-level declaration'}; a card in another component is a second, unpinned list`)
  // a mount that passes nothing falls back to 'wizard' (fail-closed): the
  // component default must not be 'settings', which would publish the manual
  // path from every undeclared mount — and, since #3514, would also attribute an
  // undeclared mount's demand click to a Settings screen it never rendered
  assert.match(mainCode, /\bsurface = DEMAND_SURFACE_WIZARD,/,
    "the component default is the WIZARD surface — fail closed")
})

test('#3513 review P2: the logo branch renders the descriptor it is handed, never a bare "?"', () => {
  // `tileMark` returns `{ kind: 'logo', src }` when a tile declares a logo, and
  // integrationsGrid.test.js pins that contract. The render used to print a
  // literal '?' and discard `src`, so the first brand kit to land would show an
  // unexplained question mark where the mark belongs.
  // ⛔ `mainCode`: this slice asserts on an ELEMENT (`<img … src={mark.src}>`), so a
  // JSX comment quoting it satisfied the raw slice while the tree rendered the text
  // fallback — the regression the row exists to catch (#14960 cycle 4, measured).
  // Both anchors are code, so they index the stripped text unchanged.
  const start = mainCode.indexOf("mark.kind === 'logo'")
  assert.ok(start > -1, 'the tile mark must branch on the logo descriptor')
  const mark = mainCode.slice(start, mainCode.indexOf('integration-tile-body', start))
  assert.match(mark, /<img className="integration-mark" src=\{mark\.src\}/,
    'the logo branch must render mark.src')
  assert.doesNotMatch(mark, /'\?'/, "no literal '?' may replace the logo")
})

test('#3513: a collapsed integration panel is ACTUALLY hidden (the [hidden] attribute must win over .toggle-row)', () => {
  // review P1: the four detail panels hide via `hidden={openTile !== ...}`, but
  // `.toggle-row` sets `display: flex` at author origin — which outranks the UA
  // `[hidden] { display: none }` — so the attribute is INERT without an explicit
  // author hide rule. This pins that rule (and its declaration) in the real
  // stylesheet; without it every panel renders on both mounts at all times.
  const css = indexCss.replace(/\/\*[\s\S]*?\*\//g, ' ')
  const rule = css.match(/\.integration-panel\[hidden\]\s*\{([^}]*)\}/)
  assert.ok(rule, 'an explicit .integration-panel[hidden] rule must exist in index.css')
  assert.match(rule[1], /display\s*:\s*none/, 'the rule must set display:none')
  // non-vacuity: the conflicting author rule the UA sheet cannot beat is real
  assert.match(css, /\.toggle-row\s*\{[^}]*display\s*:\s*flex/,
    'the conflicting .toggle-row display:flex rule must exist')
  // …and the hide rule must not PRECEDE it: if the selector is ever widened to a
  // bare `[hidden]` (equal specificity), source order decides, so a rule hoisted
  // above `.toggle-row` would silently lose and the panels would come back.
  assert.ok(rule.index > css.search(/\.toggle-row\s*\{/),
    'the [hidden] hide rule must follow `.toggle-row` in the sheet (source order is the tiebreak)')
})

test('#14918: the ARCHIVED rollback mount keeps its recording controls — it must not inherit the WIZARD exclusions', () => {
  // #14907 keys TWO exclusions on `surface === DEMAND_SURFACE_WIZARD`:
  //   * `gridExclude = surface === DEMAND_SURFACE_WIZARD ? ['agent_sessions'] : []`
  //     drops the recording TILE from the grid, and
  //   * `{surface !== DEMAND_SURFACE_WIZARD && (<> … </>)}` suppresses the
  //     sessions panel, the per-harness status cards and the extract switch.
  //
  // The archived A0 rollback mount declared NO `surface`, so it silently
  // inherited the fail-closed WIZARD default and lost every recording control —
  // while still passing an `onToggleSessions` nothing could reach. It has no
  // block-4 switch (that is the live harness page), so "recording is decided on
  // the harness step" is not true for it: it is a full page, not the guided
  // data-sources step, and must declare the full (Settings) presentation.
  // Anchored on the ELEMENT, not on an indentation-sensitive spelling: the mount
  // must be a `<MemorySources …>` whose OWN attribute list carries
  // `state={onboarding}`. The lookahead refuses to cross a `/>`, so this can
  // never match from an adjacent mount and over-reach; and an added spread or a
  // prettier reflow before `state` is a benign rewrite, not a corpse (#14960
  // cycle 5 — the old newline+24-spaces literal reddened with the wiring intact).
  // ⛔ `mainCode`, not `src`: a commented-out copy of this mount satisfied a raw
  // index (`{/* <MemorySources state={onboarding} … /> */}` left this row GREEN —
  // #14960 cycle 2), which is the same corpse one pin down.
  const archived = /<MemorySources(?:(?!\/>)[\s\S])*?\bstate=\{onboarding\}[\s\S]*?\/>/.exec(mainCode)
  assert.ok(archived,
    'the archived rollback MemorySources mount moved — re-derive this slice (it is the ONE '
    + 'mount that passes `state={onboarding}` rather than `{...memorySourcesProps}`)')
  const mount = archived[0]
  assert.match(mount, /onToggleSessions=\{toggleSessionRecording\}/,
    'precondition: this is the mount that exposes a sessions toggle')
  assert.match(mount, /surface=\{DEMAND_SURFACE_SETTINGS\}/,
    'the archived mount must declare SETTINGS — inheriting the WIZARD default costs it the '
    + 'recording tile, the sessions panel and the extract switch (#14918 review cycle 6)')
  assert.doesNotMatch(mount, /surface=\{DEMAND_SURFACE_WIZARD\}/,
    'declaring WIZARD here re-applies both #14907 exclusions to a tree that has no block-4 '
    + 'recording switch, leaving it with no recording control at all')
})
