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
import {
  enclosingDeclarationName, jsxElementsNamed, parseModule, staticClassName,
} from './wizardRenderedCopy.js'

const here = dirname(fileURLToPath(import.meta.url))
const src = readFileSync(join(here, 'main.jsx'), 'utf8')
// ⛔ EVERY MOUNT AND ELEMENT-BEHAVIOUR LITERAL below is matched against
// `mainCode`, never raw `src` — a JSX comment quoting a mount, a `<ul>`, an
// `<img>` or a dialog attribute satisfies a raw match, so a raw pin certifies a
// tree with no such node in it (#14960; converted one class at a time as reviews
// found them: the mounts in cycles 1-2, the sr-only region and the grid in
// cycle 3, the logo branch, the Show-more gate, the dialog focus pair and the
// fail-closed default in cycle 4, the dialog CONTRACT and the shared prop bundle
// in cycle 5, and the done branch's element-behaviour literals — the last ones
// still read from RAW source — in cycle 6). Cycle 7 took the LIVE mounts' PROPS
// off text: an attribute of the ELEMENT, read from the AST, because every text
// window form was satisfiable from OUTSIDE the element (see `wizardMount()` and
// the mount pins in the `§2` test), so no prop VALUE the LIVE mounts declare is
// read through a text window any more: every LIVE mount's NAMED prop is read off
// the element itself. What remains is graded as TEXT for a stated reason:
//   * the `<MemorySources` CENSUS — a POPULATION count, which names no prop and so
//     cannot be satisfied from a sibling. A SPREAD's CONTENTS are the one thing the
//     AST cannot resolve (`overriddenAfter()` says why); its PRESENCE, ARGUMENT
//     NAME and POSITION are all readable, so every mount that spreads a bundle is
//     selected and guarded off the element, never off its spelling (the Settings
//     mount included — see `settingsMounts` below);
//   * the dialog's `onKeyDown` HANDLER BODY (its Tab-containment and Escape
//     branches) — it asserts CODE INSIDE an element rather than an attribute's
//     value, so there is no scalar to read off the AST. Every ATTRIBUTE around it is
//     read off the element (cycle 8), and so is the Close button's `autoFocus`; the
//     `.sr-only` region's `{wizardStepAnnounce}` CHILD is now AST-decided too
//     (`announcedExprs()`), so it is NOT in this list; the
//     handler's own REACHABILITY (an early `return` in its body) is not graded by
//     any static read and belongs to the executed covers named at the end of this
//     header, not to this file;
//   * the prop BUNDLE's own keys (`state:`, `order:`, `surface:`) — object literals,
//     not JSX elements, so there is no element to read them from. All three are
//     pinned, `state:` because its absence is what blanks the panel;
//   * the dead ARCHIVED block is read by AST too now, and grading it that way
//     edits nothing in `main.jsx`. ⛔ `#2361` does NOT freeze that block
//     byte-for-byte (a claim this sentence carried for one commit):
//     `overview.test.js` pins it with a LINE-COUNT canary
//     (`assert.equal(E.split('\n').length, 280)`) plus two shape regexes, and its
//     own comment says the count is "kept in sync rather than the block being
//     frozen". A line-count canary constrains the BLOCK, never how it is graded.
// EXCEPT the ONE raw reader named
// below, which needs raw source for a stated reason; if that number ever
// changes, change this sentence:
//   * the negative scan `assert.doesNotMatch(src, /of 4:/)` — raw is the
//     fail-closed side there (a comment containing `of 4:` trips it).
//
// ⛔ AND `mainCode` IS STILL *TEXT*: `stripComments` copies STRING LITERALS
// verbatim, so a top-level `const q = '<HarnessStatusCard state={state} />'` in
// main.jsx satisfies a TEXT pin. A comment cannot certify a corpse; a quoted
// literal can. The AST pins (the grid, the dialog, the mount props) are not
// reached by a literal at all — a string parses to a `StringLiteral`, never to
// a `JSXElement` or a `JSXAttribute`. The executed covers are `captureRowsDom.test.jsx` (the
// component with fabricated props) and the `dashboard-e2e` lane (the built
// bundle) — this file is the fast STRUCTURAL backstop, not proof of presence.
const mainCode = stripComments(src)
// ONE parse of the stripped source, shared by every AST pin below. `mainCode`,
// not `src`: an AST over stripped source is comment-immune, and element
// selection is string-literal-immune too (a `'<HarnessStatusCard … />'` string
// parses to a `StringLiteral`, never to a `JSXElement`).
let mainAstMemo
const mainAst = () => (mainAstMemo ??= parseModule(mainCode))
// An element's ATTRIBUTE, by name: the value's IDENTIFIER name (`{surface}` →
// `'surface'`), or `null` when the attribute is absent or its value is not a
// bare identifier. This is how a mount pin asks "is this prop ON the element",
// which NO text window can answer — see the mount pins below (#14960 cycle 7:
// `<HarnessStatusCard></HarnessStatusCard>` followed by a sibling carrying both
// props left 16/16 green, and a benign `footer={<span />}` reddened the surface
// row with the wiring intact).
//
// ⛔ THE LAST OCCURRENCE, NOT THE FIRST. The JSX fold is LAST-WRITER-WINS
// (`createElement(T, {a: 1, a: 2})` keeps `2`), so `.find()` graded a duplicate
// that the RUNTIME overrides: measured, appending `wizardHarness={null}` after the
// pinned attribute left 16/16 GREEN while the mount received `null`.
function attributeIdentifier(element, name) {
  const attr = namedAttributes(element, name).pop()
  const value = attr && attr.value
  return value && value.type === 'JSXExpressionContainer'
    && value.expression.type === 'Identifier' ? value.expression.name : null
}
// The element's OWN attributes with this name, in source order.
function namedAttributes(element, name) {
  return element.openingElement.attributes.filter(
    (a) => a.type === 'JSXAttribute' && a.name && a.name.name === name,
  )
}
// A SPREAD that FOLLOWS the pinned attribute can override it, and cannot be
// resolved statically — so a pin there is a claim the test cannot check. Measured
// consequence of missing this: `{...memorySourcesProps}` moved to the LAST
// position left every pin GREEN while the wizard mount resolved
// `surface = 'settings'`, i.e. the manual-install recipe rendered on the wizard
// step — the split epic #1714 decision #2 exists to keep.
function overriddenAfter(element, name) {
  const attrs = element.openingElement.attributes
  const named = attrs.filter((a) => a.type === 'JSXAttribute' && a.name && a.name.name === name)
  if (!named.length) return false
  const lastNamed = attrs.lastIndexOf(named[named.length - 1])
  return attrs.slice(lastNamed + 1).some((a) => a.type === 'JSXSpreadAttribute')
}
// The `<MemorySources>` element(s) whose OWN attribute list carries
// `surface={name}` — by attribute, not by a text window (#14960 cycle 7 P1).
function mountsWithSurface(name) {
  return jsxElementsNamed(mainAst(), 'MemorySources')
    .filter(({ node }) => attributeIdentifier(node, 'surface') === name)
}
// A STATIC string attribute value, in BOTH spellings `staticClassName()`
// accepts — `name="x"` and `name={'x'}`. Cycle 6 P3: `className` tolerated the
// expression-container form while `aria-label` did not, so a benign
// `aria-label={'Memory sources'}` reddened the three grid rows with the grid
// intact, and the failure message quoted a spelling the file no longer had.
// Kept local and deliberately the same contract as `staticClassName()`: a
// DYNAMIC value (`aria-label={label}`) is still `null`, i.e. not the pinned one.
function staticAttributeValue(openingElement, name) {
  // ⛔ THE LAST OCCURRENCE, NOT THE FIRST — the same rule `attributeIdentifier()`
  // states. The JSX fold is LAST-WRITER-WINS, so a duplicate attribute appended
  // after the pinned one wins at runtime and a FIRST-match read certifies a value
  // the element does not have. Measured (#14960 cycle 9): appending
  // `role={undefined}` to the sr-only region left this file 16/16 GREEN while
  // esbuild emitted `{ className: 'sr-only', role: 'status', role: void 0, … }`,
  // i.e. the live region had NO role and the row said `role=status`.
  //
  // A BOOLEAN LITERAL is rendered as its string form too, so `aria-modal={true}`
  // (the idiomatic React spelling, which emits `aria-modal="true"`) is the same
  // value as `aria-modal="true"`, and `autoFocus={false}` is a value a caller can
  // refuse (#14960 cycle 9 P2: `aria-modal={true}` reddened the dialog row).
  const attr = openingElement.attributes
    .filter((a) => a.type === 'JSXAttribute' && a.name && a.name.name === name)
    .pop()
  const value = attr && attr.value
  if (!value) return null
  if (value.type === 'StringLiteral') return value.value
  if (value.type === 'JSXExpressionContainer') {
    const expr = value.expression
    if (expr.type === 'StringLiteral') return expr.value
    if (expr.type === 'BooleanLiteral') return expr.value ? 'true' : 'false'
  }
  return null
}

// Is the element's attribute `name` STATICALLY FALSY, as React itself will read it?
// `autoFocus` is a boolean DOM prop committed as `newProps.autoFocus && el.focus()`,
// so the runtime tests TRUTHINESS — not the string the attribute renders — and
// grading the rendered string is both too narrow (`{0}`, `{null}`, `""` are
// statically falsy and no focus moves) and too wide (`autoFocus="false"` is a
// truthy STRING and focus DOES move) (#14960 cycle 10 P2, measured four ways).
// `undefined` means "not statically decidable" (absent, or a dynamic value): the
// pin asserts presence separately, and a dynamic value is not this row's to grade.
function staticBooleanish(openingElement, name) {
  const attr = openingElement.attributes
    .filter((a) => a.type === 'JSXAttribute' && a.name && a.name.name === name)
    .pop()
  if (!attr) return undefined
  if (!attr.value) return true // a bare `autoFocus` is `true`
  const { value } = attr
  if (value.type === 'StringLiteral') return value.value !== ''
  if (value.type !== 'JSXExpressionContainer') return undefined
  const e = value.expression
  if (e.type === 'BooleanLiteral') return e.value
  if (e.type === 'NullLiteral') return false
  if (e.type === 'NumericLiteral') return e.value !== 0
  if (e.type === 'StringLiteral') return e.value !== ''
  // `undefined` and `NaN` are IDENTIFIERS to the parser but constants to the
  // runtime, and both are falsy: leaving them in the "not statically decidable"
  // branch let `autoFocus={undefined}` keep the row GREEN with focus off (#14960
  // cycle 11 P3, measured 16/16).
  if (e.type === 'Identifier' && (e.name === 'undefined' || e.name === 'NaN')) return false
  return undefined
}

// The element's attribute VALUE node, with the `{…}` container unwrapped, or
// `null` when the attribute is absent — so a pin can assert the SHAPE of the
// value it requires (`harnessPickEstablished ? wizardHarness : null`). Reads the
// LAST occurrence, for the reason `attributeIdentifier()` states.
function attributeExpression(element, name) {
  const attr = namedAttributes(element, name).pop()
  const value = attr && attr.value
  return value && value.type === 'JSXExpressionContainer' ? value.expression : null
}

// The grid's `<ul>` NODE, located by AST rather than by spelling. The `[^>]*`
// text window this replaced cannot cross a `>` that appears inside a prop VALUE,
// so a benign `onClick={() => {}}` added to the `<ul>` reddened three rows with
// the grid intact (#14960 cycle 6 P2). Node selection is insensitive to
// attribute order, prettier wrapping and an added prop — and it yields the
// element's exact span, so `gridSlice()` and the presence row can never drift
// apart.
//
// Returns `undefined` when it is not uniquely present: the COUNT is the caller's
// to assert. It used to assert here, which made the presence row's
// `assert.ok(gridOpening(), 'the grid is the list presentation')` unreachable —
// this throw fired first — so that row carried a message that could never be
// printed (#14960 cycle 6 P3). Both callers now carry a LIVE assertion.
function gridOpening() {
  const grids = jsxElementsNamed(mainAst(), 'ul').filter(({ node }) => {
    const opening = node.openingElement
    return hasClass(node, 'integrations-grid')
      && !overriddenAfter(node, 'className')
      && staticAttributeValue(opening, 'aria-label') === 'Data sources'
  })
  return grids.length === 1 ? grids[0].node : undefined
}

// ⛔ THE CLASS SELECTOR IS ITSELF SPREAD-OVERRIDABLE (#14960 review P2):
// `staticClassName()` reads the last `className` ATTRIBUTE, so
// `<span className="sr-only" {...{ className: 'not-sr-only' }} …>` selects as
// `.sr-only` while the runtime class is the spread's — the status region stops
// being visually hidden with the row GREEN, and the same shape defeats the dialog
// and grid selectors. `overriddenAfter(element, 'className')` is the refusal, and
// every selector that uses `hasClass()` must apply it.
function classNameIsStable(element) {
  return !overriddenAfter(element, 'className')
}

// Does the element's className carry `name` as one of its TOKENS? Exact equality
// grades spelling: `className="integration-modal integration-modal--wide"` — every
// attribute and handler untouched — reddened the dialog row (#14960 review P2),
// while `main`'s copy of this file had no className pin on it at all. A token
// match asks the question every one of these selectors means.
function hasClass(element, name) {
  return (staticClassName(element.openingElement) || '').split(/\s+/).includes(name)
}

// A JSX CODE gate (`{… && (`), located by its CODE and tolerant of a prettier
// reflow. `{LEGACY_WIZARD_ARCHIVED &&\n welcomeOriented && (` is the same gate
// on two lines, and grading that layout truncated `doneBranch()` and reddened
// two rows with the gate intact (#14960 cycle 6 P2, the "grades spelling"
// class). Every pattern below is declared `g`, so `lastIndex` is honoured and a
// search can start after a previous anchor.
function gateIndex(pattern, from = 0) {
  pattern.lastIndex = from
  const match = pattern.exec(mainCode)
  return match ? match.index : -1
}

const SOURCES_GATE = /\{\s*wizardStep\s*===\s*3\s*&&\s*\(/g
const DONE_GATE = /\{\s*wizardStep\s*===\s*4\s*&&\s*\(/g
const LEGACY_GATE = /\{\s*LEGACY_WIZARD_ARCHIVED\s*&&\s*welcomeOriented\s*&&\s*\(/g

// The `{wizardStep === <n> && (…)}` gate that ENCLOSES this element, read off the
// AST, or null.
//
// ⛔ CONTAINMENT, NOT A WINDOW BETWEEN TWO REGEX HITS (#14960 cycle 10 P2).
// `node.start > start && node.end < end` accepts a mount that is a SIBLING of the
// gate block — anything between `}` of the step-3 gate and the step-4 gate — and
// a mount moved there renders the grid on EVERY wizard step and none on step 3,
// with the whole static suite 1206/0 GREEN. That is the same defect
// `enclosingDeclarationName()` exists to answer one level up: a bound that tests
// "after X" while claiming "inside X".
function stepGate(ancestors, step) {
  return ancestors.find((a) => a.type === 'LogicalExpression'
    && a.operator === '&&'
    && a.left && a.left.type === 'BinaryExpression' && a.left.operator === '==='
    && a.left.left && a.left.left.type === 'Identifier' && a.left.left.name === 'wizardStep'
    && a.left.right && a.left.right.type === 'NumericLiteral' && a.left.right.value === step) || null
}

// The FIRST JSX `{wizardStep === 3 && (…)}` gate, as a `mainCode` offset — the
// coordinate space `mainAst()` parses, so AST node offsets are directly
// comparable. The SECOND one is the dead ARCHIVED seed step, and `stepGate()`
// cannot tell them apart: both are `wizardStep === 3 && (…)` LogicalExpressions.
// A comment that quotes the gate cannot move this anchor (`mainCode` is stripped).
function liveSourcesGateStart() {
  const m = /\{\s*wizardStep\s*===\s*3\s*&&\s*\(/.exec(mainCode)
  return m ? m.index + m[0].indexOf('wizardStep') : -1
}

// The wizard's `<MemorySources>` mount: the ONE mount ENCLOSED BY the live step-3
// gate. Selecting the ELEMENT is what makes the prop pins below unfalsifiable
// from a sibling — measured at `7c38dcf`, moving the mount's `wizardHarness` onto
// a neighbouring `<div>` left the WHOLE static suite 1206 pass / 0 fail GREEN
// with the prop off the mount, because the pin was a text window over the branch
// and the sibling sat in the same window (#14960 cycle 7 P2).
function wizardMount() {
  const mounts = jsxElementsNamed(mainAst(), 'MemorySources')
    .filter(({ node, ancestors }) => {
      const gate = stepGate(ancestors, 3)
      // ⛔ THE LIVE GATE, not any `wizardStep === 3` gate (#14960 cycle 12 P3):
      // `main.jsx` has TWO — the live step (`:10915`) and the dead ARCHIVED seed
      // step (`:11370`) — so a mount moved into the archived one satisfied this
      // selector while the live step rendered no grid (measured 16/16).
      // `overview.test.js` red only through the `#2361` 280-line canary, which an
      // equal-length rewrite defeats, so this row may not lean on it.
      const live = gate && gate.start === liveSourcesGateStart()
      return Boolean(live) && node.start > gate.start && node.end < gate.end
        && !staticallyDead(node, ancestors)
    })
  assert.equal(mounts.length, 1,
    `exactly one <MemorySources> mount INSIDE the wizard step-3 gate — found ${mounts.length}`
    + ' (none: the step renders no grid; two: a second, unpinned grid;'
    + ' a mount that is a SIBLING of the gate renders the grid on every step and none on step 3)')
  const mount = mounts[0].node
  // ⛔ AN EXPLICIT `state` MUST NOT OVERRIDE THE BUNDLE (#14960 review P1):
  // `<MemorySources {...memorySourcesProps} state={null} />` wins at the JSX fold and
  // is the `if (!state)` error card. The other three props are value-checked; this
  // one is too.
  if (namedAttributes(mount, 'state').length) {
    assert.equal(attributeIdentifier(mount, 'state'), 'onboarding',
      'an explicit `state` on the wizard mount must be the LIVE onboarding state')
  }
  // ⛔ Every pin below reads this element's OWN attributes, so a spread AFTER any
  // of them would make the pin a claim the test cannot check (see
  // `overriddenAfter()`).
  //
  // ⛔ EXCEPT WHEN THE VALUE IS THE ONE THE BUNDLE ALREADY CARRIES (#14960 review P2):
  // the file resolves the bundle off the AST (`bundleProp()`), so an explicit
  // `state={onboarding}` / `order={DATA_SOURCES_ORDER}` is provably a NO-OP and a
  // following spread cannot change what the element receives. Refusing it was a false
  // RED on a behaviour-identical annotation — and it contradicted the `state` check
  // seven lines above, which contemplates exactly that attribute, while the SETTINGS
  // mount accepts the same edit.
  for (const name of ['order', 'surface', 'wizardHarness', 'state']) {
    const own = namedAttributes(mount, name)
    if (!own.length) continue
    const ownValue = attributeIdentifier(mount, name)
    const bundleValue = (bundleProp(name) || {}).name
    if (ownValue && bundleValue && ownValue === bundleValue) continue
    assert.ok(!overriddenAfter(mount, name),
      `no spread may FOLLOW the wizard mount's \`${name}\` — a later spread wins at runtime and no static pin can see it`)
  }
  // ⛔ AND NO SPREAD MAY FOLLOW `{...memorySourcesProps}` ITSELF (#14960 review P1,
  // REGRESSION): the per-attribute loop above only sees NAMED attributes, and this
  // mount declares no named `state`, so `{...{ state: undefined }}` placed after the
  // bundle is invisible to it — measured 16/0 GREEN with the Data-sources step
  // rendering the `if (!state)` error card (`main.jsx:13993`). `origin/main`'s text pin
  // `/<MemorySources\s*\{\.\.\.memorySourcesProps\}\s*order=/` refused ANY content
  // between the bundle and `order`, so dropping to AST reads lost this constraint.
  // The Settings mount has the same guard.
  const wizardAttrs = mount.openingElement.attributes
  const bundleAt = wizardAttrs.findIndex(
    (a) => a.type === 'JSXSpreadAttribute' && a.argument && a.argument.name === 'memorySourcesProps')
  assert.ok(bundleAt >= 0, 'the wizard mount spreads `{...memorySourcesProps}`')
  assert.ok(!wizardAttrs.slice(bundleAt + 1).some((a) => a.type === 'JSXSpreadAttribute'),
    'no spread may FOLLOW `{...memorySourcesProps}` on the wizard mount — a later spread wins at runtime '
    + 'and can override `state`, and no named-attribute read can see it')
  return mount
}

const indexCss = readFileSync(join(here, 'index.css'), 'utf8')

// The live wizard's step-3 branch (the Data-sources screen) up to the next
// top-level branch. Anchored on the exact guard so a renumber fails loud.
function dataSourcesBranch() {
  // ⛔ STRIPPED (see `mainCode`): every assertion made over this slice is a claim
  // about the MOUNT, so it must not be satisfiable by a comment quoting the mount.
  // Both anchors are code (`wizardStep === 3` guards), so they index `mainCode`
  // unchanged — this is a conversion, not an offset.
  const start = gateIndex(SOURCES_GATE)
  assert.ok(start > -1, 'the Data-sources step (wizardStep === 3) must render')
  const end = gateIndex(DONE_GATE, start)
  assert.ok(end > start, 'the done step (wizardStep === 4) must follow the Data-sources step')
  return mainCode.slice(start, end)
}

// The live `done` branch, BOUNDED on CODE. An unbounded slice to EOF also
// contains the dead legacy render, which carries a byte-identical `← Back`
// button — so a live-handler assertion evaluated over it is satisfied by dead
// code and cannot fail on the regression it names (review P2). Refuse a slice to
// EOF, the wizardConnectTripwire.test.js pattern.
//
// ⛔ The bound used to be the `⛔ ARCHIVED` marker, which IS comment text, so the
// slice had to read RAW `src` — and every element-behaviour literal asserted
// over it (`>← Back</button>`, `Back to sources`, `!githubConnected && (`) was
// therefore comment-satisfiable: a JSX comment quoting the live Back button left
// the whole suite green (#14960 cycle 6 P2). `{LEGACY_WIZARD_ARCHIVED &&
// welcomeOriented && (` is the dead block's own CODE gate, immediately after the
// live branch, so the slice still ends before the dead render — without reading
// a comment.
function doneBranch() {
  const start = gateIndex(DONE_GATE)
  assert.ok(start > -1, 'the done step (wizardStep === 4) must render')
  const end = gateIndex(LEGACY_GATE, start)
  assert.ok(end > start,
    'the LEGACY_WIZARD_ARCHIVED rollback gate must follow the live done branch — refusing a slice to EOF')
  return mainCode.slice(start, end)
}

// Every JSX element under `root`, whatever its TAG name. A selector that names a
// tag grades SPELLING, not the contract: renaming
// `<div className="integration-modal" …>` to `<section …>` — every attribute and
// handler untouched — reddened the row whose own message is about
// `.integration-modal` (#14960 cycle 8 P2). `staticClassName()` is the selector;
// the tag never was part of the contract.
function jsxElementsWhere(predicate, root = mainAst()) {
  const found = []
  const path = []
  const visit = (current) => {
    if (Array.isArray(current)) { for (const child of current) visit(child); return }
    if (!current || typeof current !== 'object') return
    if (current.type === 'JSXElement' && predicate(current, [...path])) found.push(current)
    path.push(current)
    for (const key of Object.keys(current)) {
      if (key === 'loc' || key === 'leadingComments' || key === 'trailingComments' || key === 'innerComments') continue
      const value = current[key]
      if (value && typeof value === 'object') visit(value)
    }
    path.pop()
  }
  visit(root)
  return found
}

// Every node under `root` matching `predicate`, with its ancestor chain.
// `jsxElementsWhere()` collects only JSXElements; this reaches the EXPRESSIONS
// inside one — which is where `{wizardStepAnnounce}` lives (#14960 review P2).
function nodesWhere(root, predicate) {
  const found = []
  const path = []
  const visit = (cur) => {
    if (Array.isArray(cur)) { for (const c of cur) visit(c); return }
    if (!cur || typeof cur !== 'object') return
    if (predicate(cur, [...path])) found.push({ node: cur, ancestors: [...path] })
    path.push(cur)
    for (const k of Object.keys(cur)) {
      if (k === 'loc' || k === 'leadingComments' || k === 'trailingComments' || k === 'innerComments') continue
      const v = cur[k]
      if (v && typeof v === 'object') visit(v)
    }
    path.pop()
  }
  visit(root)
  return found
}

// The `{wizardStepAnnounce}` expressions inside `element` that actually LIVE. A
// statically dead one — `{false && <b>{wizardStepAnnounce}</b>}` INSIDE the live
// span — announces nothing, and `main`'s exact literal refused it while a text
// window over the subtree did not (a REGRESSION, #14960 review P2).
function announcedExprs(element) {
  return nodesWhere(element, (n) => n.type === 'JSXExpressionContainer'
    && n.expression && n.expression.type === 'Identifier' && n.expression.name === 'wizardStepAnnounce')
    .filter(({ node, ancestors }) => !staticallyDead(node, ancestors))
}

// The coming-soon dialog ELEMENT, selected ONCE from the AST. `role="dialog"`
// occurs SEVEN times in main.jsx, so a whole-file presence check stayed green
// when THIS dialog alone lost `role`/`aria-modal` or had its Tab containment
// emptied — only deleting all seven reddened.
//
// ⛔ A CLASS TOKEN, NOT THE WHOLE `className` (#14960 review P2): exact equality
// reddened `className="integration-modal integration-modal--wide"` — every
// attribute and handler untouched, and `main`'s copy of this file had no
// className pin on the dialog at all. `hasClass()` asks what the selector means.
function dialogNode() {
  const dialogs = jsxElementsWhere((node) => hasClass(node, 'integration-modal'))
  assert.equal(dialogs.length, 1,
    'exactly one `.integration-modal` element must carry the coming-soon dialog contract')
  assert.ok(classNameIsStable(dialogs[0]),
    'no spread may FOLLOW the dialog\'s `className` — a later spread wins at runtime, so the selector would name a class the element does not have')
  return dialogs[0]
}

// The Close button's `autoFocus` lives INSIDE the dialog's subtree, so THAT pin
// walks the subtree — from the SAME `dialogNode()`, so the two can never resolve
// to different dialogs. It walks it as NODES (`jsxElementsWhere()`), not as a
// text slice: a slice of the subtree is what made the `autoFocus`/`ref` adjacency
// a spelling requirement (#14960 cycle 8).
//
// ⛔ `dialogOpening()` USED TO LIVE HERE and is gone (#14960 review P2): every
// attribute pin now reads `dialogNode().openingElement` or the `onKeyDown`
// attribute's own value span, so the helper had no caller — a helper nothing
// calls is a claim nothing checks. Its docstring also still claimed the
// containment pins read that slice, which had stopped being true.

test('#3513: the Data-sources step is index 3 and done is index 4', () => {
  assert.equal(WIZARD_STEPS.length, 5)
  assert.equal(WIZARD_STEPS[3].id, 'data-sources')
  assert.equal(WIZARD_STEPS[4].id, 'done')
})

test('#3513: the step renders the grid through the ONE shared component', () => {
  // ⛔ THE ELEMENT, NOT A TEXT WINDOW (#14960 cycle 7 P2). All three are props ON
  // the mount, and a window over the branch was satisfiable from a SIBLING: the
  // mount's `wizardHarness` moved onto a neighbouring `<div>` left the whole
  // static suite 1206/0 GREEN. `wizardMount()` selects the element.
  const mount = wizardMount()
  // ⛔ …AND IT MUST STILL SPREAD THE SHARED BUNDLE. This row used to assert the
  // spread (`main.jsx`'s `{...memorySourcesProps}`) and the cycle-7 rewrite of it
  // into an attribute read DROPPED that half, leaving nothing in the suite that
  // required the wizard mount to pass `state` at all: moving the spread onto the
  // dead ARCHIVED mount left the static suite 1206/0 GREEN, while at runtime
  // `MemorySources` early-returns on `if (!state)` and the whole Data-sources step
  // renders "Couldn't load memory sources — refresh to try again." (`main`'s own
  // file reds on that mutant, 2 failed — so this was a regression, not a gap.)
  // The spread must PRECEDE the explicit props, or it would override them.
  const attrsOf = (element) => element.openingElement.attributes
  const spreadAt = attrsOf(mount).findIndex(
    (a) => a.type === 'JSXSpreadAttribute' && a.argument && a.argument.name === 'memorySourcesProps')
  assert.ok(spreadAt >= 0,
    'the wizard mount must spread `{...memorySourcesProps}` — without `state` the panel renders its error card')
  const orderAt = attrsOf(mount).findIndex(
    (a) => a.type === 'JSXAttribute' && a.name && a.name.name === 'order')
  // ⛔ POSITION IS NOT THE CONTRACT, THE FOLDED VALUE IS (#14960 review P2): the guard
  // exists so a spread cannot override `order`, and it CANNOT when the explicit value
  // already equals the bundle's. Requiring `spreadAt < orderAt` unconditionally
  // refused moving `{...memorySourcesProps}` between `order` and `surface` — identical
  // output. Fail closed only when the values actually differ.
  const orderMatchesBundle = attributeIdentifier(mount, 'order')
    && (bundleProp('order') || {}).name === attributeIdentifier(mount, 'order')
  assert.ok(orderAt < 0 || (spreadAt < orderAt) || orderMatchesBundle,
    'the spread must PRECEDE the explicit `order` — after it, the spread would override it — unless the explicit value is the bundle\'s own')
  assert.equal(attributeIdentifier(mount, 'order'), 'DATA_SOURCES_ORDER',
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
  assert.equal(attributeIdentifier(mount, 'surface'), 'DEMAND_SURFACE_WIZARD',
    'the wizard mount must declare its surface (the recipe gate AND the demand record read it)')
  // review P2: the wizard is the ONE mount that knows the connect-step pick, so
  // it must pass it — null when no pick was established, so the 'claude' default
  // is never presented as a user choice.
  // ⛔ AND IT IS READ NOWHERE. `MemorySources` destructures `wizardHarness` and
  // never references it again — a decision recorded at `main.jsx:9722`
  // ("nothing there READS it (#14918 c14)"; the prop is kept because deleting it
  // moves the world-projection census and its generated snapshot for no
  // behavioural gain). So this row pins the WIRING, not a rendered behaviour: it
  // used to claim the mount "marks the user's own harness row current", which no
  // code does. The value SHAPE is what is asserted — the conditional, so a
  // constant (or a spread) cannot satisfy it.
  const pick = attributeExpression(mount, 'wizardHarness')
  assert.ok(pick && pick.type === 'ConditionalExpression'
    && pick.test.type === 'Identifier' && pick.test.name === 'harnessPickEstablished'
    && pick.consequent.type === 'Identifier' && pick.consequent.name === 'wizardHarness'
    && pick.alternate.type === 'NullLiteral',
    "the wizard mount must pass the user's own pick, and NULL when none was established — the WIRING, "
    + 'not a rendered behaviour: `#14918 c14` records that the prop is read nowhere (main.jsx:9722)')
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

test('#14907 w3: the done step is the success screen and holds NO navigation', () => {
  const branch = doneBranch()
  // ⛔ DECISION 12 removed this page's connection/back affordances entirely. The
  // pins this replaces asserted a `← Back` to the grid (index 3) and the
  // `!githubConnected` incomplete-setup sentence ("GitHub was not connected …
  // Back to sources") — both are DELETED, so the assertions are replaced by the
  // page's actual contract rather than deleted outright: a success screen with
  // no way backwards (the header carries the only exit) and no data-source
  // report on a page that is not about data sources.
  //
  // Non-vacuity: the dead ARCHIVED block below holds byte-identical navigation,
  // so the slice must exclude it (`doneBranch()` bounds on the LEGACY gate).
  assert.doesNotMatch(branch, /your graph is live and your decisions are being recorded/,
    'the done slice must exclude the dead rollback render')
  assert.doesNotMatch(branch, /setWizardStep\([23]\)/,
    'the success screen must not navigate back into the setup steps — it is the exit')
  assert.doesNotMatch(branch, /GitHub was not connected/,
    'a data source must never be reported on a page that is not about it')
  // …and neither may the affordance that sentence carried. Pinned HERE as its own
  // absence rather than left to the `!githubConnected` gate below: a re-typed
  // "Back to sources" beside any other condition would pass that gate.
  assert.doesNotMatch(branch, /Back to sources/,
    'the way back to the sources belongs to the connection report, which is gone')
  assert.doesNotMatch(branch, /!githubConnected/,
    'the incomplete-setup variant is gone with its sentence')
  // #15763 (OVERRIDES #14907 DECISION 12): the end page hands over the
  // starter prompt switcher (`DECIDE_PROMPT_OPTIONS`, defaulting to `DECIDE_PROMPT`;
  // 4 chips since #16018) plus the 1-line persistent-memory payoff note
  // (`DECIDE_PAYOFF_NOTE`).
  assert.match(branch, /DECIDE_PROMPT_OPTIONS/,
    'the end page renders the starter prompt switcher options')
  assert.match(branch, /<WizardPromptCard\s*\n?\s*text=\{activeDecide\.text\}/,
    'the end page hands over the selected starter decide prompt in one copyable block')
  assert.match(branch, /\{DECIDE_PAYOFF_NOTE\}/,
    'the end page renders the persistent-memory payoff note')
})

test('#3513: the sr-only announcement no longer hardcodes the step count', () => {
  assert.doesNotMatch(src, /of 4:/, 'no "of 4" literal may survive the renumber')
  assert.match(mainCode, /setWizardStepAnnounce\(wizardStepAnnouncement\(wizardStep,/,
    'the announcement is the one derived helper (count from WIZARD_STEPS)')
  // Whitespace-tolerant on purpose (#14960 cycle 4): the exact single-line form
  // reddened a prettier reflow and an added `aria-atomic="true"`, i.e. it graded
  // SPELLING. The mount pins 40 lines below tolerate both; so does this.
  // …and an ATTRIBUTE SET, not an attribute ORDER (#14960 cycle 7): the ordered
  // regex above tolerated an INSERTED attribute but reddened a behaviour-identical
  // REORDER (`role` first, or `aria-live` first) — grading spelling one level up,
  // which is the defect every conversion in this file exists to remove. The
  // element is selected through the same AST the grid and the dialog use, by
  // class AND by the child it renders (`main.jsx` has another `.sr-only` span —
  // the copy-outcome region — so the class alone graded the wrong one, measured),
  // and its attributes are asserted independently off the opening tag.
  // ⛔ AND NOT BY TAG (#14960 cycle 9 P2): this selector named `span`, so renaming
  // the region to `<div>` with every attribute and the child untouched reddened
  // the row — while the dialog, converted one function up, tolerated exactly that
  // rename. `jsxElementsWhere()` is the tag-agnostic walk the dialog uses.
  // ⛔ THE COUNT IS ASSERTED, not assumed (#14960 review): `.find()` takes the FIRST
  // match, so a SECOND `.sr-only` region that also renders `{wizardStepAnnounce}`
  // — a duplicate live-region announcement — silently re-points this row and the
  // real span can lose `role`/`aria-live` with the test GREEN (measured). This is
  // the same contract `gridOpening()` states for its own selector: uniqueness is
  // the caller's to assert.
  const announcements = jsxElementsWhere((node, ancestors) =>
    hasClass(node, 'sr-only')
      && classNameIsStable(node)
      // ⛔ AND IT MUST BE RENDERED — the ELEMENT *and* the CHILD (#14960 review P2):
      // this region carried no liveness arm at all, so
      // `{false && (<span className="sr-only" …>{wizardStepAnnounce}</span>)}` left the
      // whole suite 1206/0 GREEN with no live region. And a statically-dead CHILD
      // (`{false && <b>{wizardStepAnnounce}</b>}` INSIDE the live span) is the same
      // corpse one level in — `main`'s exact literal red it, so the text-window child
      // test was a REGRESSION. Both are now decided on the AST.
      && !staticallyDead(node, ancestors)
      && announcedExprs(node).length === 1)
  assert.equal(announcements.length, 1,
    "exactly one `.sr-only` region renders `{wizardStepAnnounce}` in a LIVE branch — a dead branch, outer or inner, is not")
  const [announce] = announcements
  const { openingElement } = announce
  // ⛔ The two attributes are read OFF THE ELEMENT, not matched in a slice of its
  // tag: `/\brole="status"/` is satisfied by `data-role="status"`, so the live
  // region could lose its real ARIA role with the row GREEN (#14960 cycle 8 P2,
  // measured). `staticAttributeValue()` answers the question the pin asks.
  assert.equal(staticAttributeValue(openingElement, 'role'), 'status',
    'role=status — an ATTRIBUTE of the element, so `data-role="status"` cannot satisfy it')
  assert.equal(staticAttributeValue(openingElement, 'aria-live'), 'polite', 'aria-live=polite')
  // ⛔ A SPREAD AFTER EITHER ATTRIBUTE OVERRIDES IT, and `staticAttributeValue()`
  // reads the last NAMED attribute — a spread is not one, so it cannot see it. In
  // this region the consequence is a live region that announces nothing (#14960
  // review P1, measured: appending `{...{ role: 'presentation', 'aria-live': 'off' }}`
  // left the whole static suite 1206/0 GREEN while the runtime role was overridden).
  for (const name of ['role', 'aria-live']) {
    assert.ok(!overriddenAfter(announce, name),
      `no spread may FOLLOW the sr-only region's \`${name}\` — a later spread wins at runtime and no static pin can see it`)
  }
  assert.equal(announcedExprs(announce).length, 1,
    'the sr-only region still renders the announced string, in a LIVE branch')
})

test('#16013: the tooltip tiles BIND their description and expose a real tooltip role', () => {
  // The user-observable contract is two structural facts about the RENDERED tree:
  // the tile's `aria-describedby` resolves to the tooltip element, and that
  // element's `role="tooltip"` is not inert. Both are decided on the AST, because
  // every text pin ever written is satisfied by the mutant that motivated this
  // test: a `role="tooltip"` nested INSIDE the `<button>` — `<button>` is
  // `Children Presentational: true` (WAI-ARIA 1.2), so that tooltip never reaches
  // an accessibility tree — and by an `aria-describedby` naming an id that no
  // element carries, which no source scan can see at all.
  const ast = mainAst()
  const attrExprName = (node, name) => {
    const attr = node.openingElement.attributes.find((a) =>
      a.type === 'JSXAttribute' && a.name.name === name)
    const value = attr && attr.value
    return value && value.type === 'JSXExpressionContainer' && value.expression.type === 'Identifier'
      ? value.expression.name
      : null
  }
  const tooltips = jsxElementsNamed(ast, 'span').filter(({ node }) => node.openingElement.attributes.some((a) =>
    a.type === 'JSXAttribute' && a.name.name === 'role'
      && a.value && a.value.type === 'StringLiteral' && a.value.value === 'tooltip'))
  assert.equal(tooltips.length, 1,
    'the grid renders exactly one `role="tooltip"` element (it repeats per tooltip-bearing tile)')
  const [{ node: tooltip, ancestors }] = tooltips
  assert.ok(!ancestors.some((a) => a.type === 'JSXElement' && a.openingElement.name.name === 'button'),
    'the tooltip must NOT be a descendant of the tile `<button>` — the role is presentational there')
  const tooltipIdName = attrExprName(tooltip, 'id')
  assert.ok(tooltipIdName, 'the tooltip carries an `id` expression that the tile can reference')
  assert.match(mainCode.slice(tooltip.start, tooltip.end), /\{t\.tooltip\}/,
    'the tooltip renders the tile metadata\'s own `tooltip` text')
  const describedBy = jsxElementsNamed(ast, 'button').filter(({ node }) =>
    attrExprName(node, 'aria-describedby') === tooltipIdName)
  assert.equal(describedBy.length, 1,
    `exactly one tile button names aria-describedby={${tooltipIdName}} — the id the tooltip actually sets`)
  // The association lives on the tile at ALL, and no `title` rides along: `title`
  // is consulted only where no `aria-describedby` exists, so carrying both made
  // the browser paint a second, native tooltip with the same words (verified
  // against the WAI-ARIA APG tooltip pattern, whose description precedence the
  // HTML-AAM accname computation follows).
  assert.equal((mainCode.match(/\btitle=\{t\.tooltip/g) || []).length, 0,
    'no `title` duplicate of the tooltip — aria-describedby wins and the native tooltip is pure noise')
})

test('#3513: MemorySources renders the tile grid as the single source-list presentation', () => {
  // …and located by AST, not by spelling: `<ul` + its two STATIC attributes, so
  // a reflow, an added prop (even one whose VALUE contains `>`) or a renamed
  // class is judged on the element rather than on its formatting (#14960 cycles
  // 5-6: a reflow reddened the same three rows a DELETED grid does).
  assert.ok(gridOpening(),
    'exactly one `<ul className="integrations-grid" aria-label="Data sources">` — the grid is the list presentation')
  assert.match(mainCode, /\{gridTiles\.map\(\(t\) => \{/, 'it maps the ordered tiles')
  // the SAME component is mounted at all three sites (the two live mounts plus
  // the dead ARCHIVED block); the LIVE mounts declare which surface they are
  // (#3513 §2 — the surface decides whether the manual-install recipe renders —
  // and, since #3514, which surface the demand record names). The dead block
  // renders its own inline subset and is not a spread site, so it carries none.
  assert.equal((mainCode.match(/<MemorySources\b/g) || []).length, 3,
    'Settings + wizard + the dead archived block'
    + ' — \\b because a camel-case SIBLING (`<MemorySourcesCard />`, the corpse shape named below)'
    + ' is a different component and must not be counted as a mount')
})

// #14907: the grid's END anchor is resolved FROM the grid's start — the moved
// "Captured sessions are filed…" disclosure now renders on the harness step,
// ABOVE the grid, so a bare `indexOf('integration-disclosure')` would slice
// backwards into an empty window and every assertion below would pass over
// nothing.
function gridSlice(source) {
  // called with `mainCode`: both anchors are code, so a commented-out grid cannot
  // satisfy the slice (the cycle-3 finding — a JSX comment quoting the `<ul>`
  // left three rows green). The start anchor is the grid element's own AST span,
  // so a prettier reflow or an added prop cannot move it and cannot red the rows
  // below with the grid intact (#14960 cycles 5-6, the "grades spelling" class).
  // That span is an offset into `mainCode`, so refuse any other text rather than
  // slicing at the wrong byte.
  assert.ok(source === mainCode, 'gridSlice() slices `mainCode` — its start anchor is an AST span of that text')
  const grid = gridOpening()
  assert.ok(grid, 'the grid is the list presentation (exactly one `<ul className="integrations-grid" aria-label="Data sources">`)')
  const start = grid.start
  // The panel that follows the grid bounds it. (#14907 moved the old
  // `integration-disclosure` anchor out of this component and onto the harness
  // step, above the grid, so it can no longer terminate the slice.)
  const end = source.indexOf('id="integration-panel-issues"', start)
  assert.ok(end > start, 'the issues panel must follow the grid — refusing a backwards slice')
  return source.slice(start, end)
}

// Names bound to a statically FALSY literal, ANYWHERE in the file —
// `const LEGACY_WIZARD_ARCHIVED = false` is how this file's own dead block is
// spelled, and that declaration is not at module scope, so a module-scope-only scan
// missed it (measured). A name qualifies only when EVERY declarator of it is falsy,
// ⛔ A STATICALLY FALSY LITERAL, folded — not a case list (#14960 review P2). This
// is the ONE enumeration: `DEAD_CONST_NAMES` below routes its declarator inits
// through it too, because a second, narrower case list (`false`/`0`/`null`) left
// `const X = ''` and `const X = ` ` ` ` gates certifying a corpse on every pinned mount.
function isFalsyLiteral(node) {
  if (!node) return false
  if (node.type === 'BooleanLiteral') return node.value === false
  if (node.type === 'NumericLiteral') return node.value === 0 || Number.isNaN(node.value)
  if (node.type === 'StringLiteral') return node.value === ''
  if (node.type === 'TemplateLiteral') {
    return node.expressions.length === 0 && node.quasis.every((q) => (q.value.cooked ?? '') === '')
  }
  if (node.type === 'NullLiteral') return true
  return false
}

// so a name reused for a live value elsewhere can never make a correct edit red.
const DEAD_CONST_NAMES = (() => {
  const seen = new Map()
  const visit = (cur) => {
    if (Array.isArray(cur)) { for (const c of cur) visit(c); return }
    if (!cur || typeof cur !== 'object') return
    if (cur.type === 'VariableDeclarator' && cur.id && cur.id.type === 'Identifier') {
      const init = cur.init
      const falsy = isFalsyLiteral(init)
        || (Boolean(init) && init.type === 'Identifier'
          && (init.name === 'undefined' || init.name === 'NaN'))
      const prev = seen.get(cur.id.name)
      seen.set(cur.id.name, prev === undefined ? falsy : (prev && falsy))
    }
    for (const k of Object.keys(cur)) {
      if (k === 'loc' || k === 'leadingComments' || k === 'trailingComments' || k === 'innerComments') continue
      const v = cur[k]
      if (v && typeof v === 'object') visit(v)
    }
  }
  visit(mainAst())
  const names = new Set()
  for (const [name, allFalsy] of seen) if (allFalsy) names.add(name)
  return names
})()

// A THREE-VALUED static fold: `true`, `false`, or `null` for "cannot tell".
// ⛔ BOTH DIRECTIONS, and past bare literals (#14960 review P2): modelling only a
// FALSY fold left the MIRROR arm open — a statically-TRUE test puts the mount in the
// dead arm and nothing looked at it — and it missed `!`, `===` and the rest:
// `{true ? null : <HarnessStatusCard … />}`, `{(0 === 1) && (<MemorySources … />)}`
// and `{!LEGACY_WIZARD_ARCHIVED ? null : (<MemorySources … />)}` were all 16/0
// GREEN with the mount never rendering. Folding to UNKNOWN (never a guess) is what
// keeps this from refusing a correct edit.
// ⛔ A VALUE fold, not a truthiness fold (#14960 review P2): collapsing each operand
// to `Boolean(…)` before comparing made `'' === 0` fold TRUE and `1 === true` fold
// TRUE, so `{'' === 0 ? <card/> : null}` was GREEN with the card never rendered and
// `{1 === true ? null : <card/>}` was RED with the card rendered — the fold guessed,
// in both directions. UNKNOWN is a SENTINEL, never a guess; loose `==`/`!=` stay
// UNKNOWN because coercion is not worth modelling here.
const UNKNOWN = Symbol('unknown')
function staticValue(node) {
  if (!node) return UNKNOWN
  switch (node.type) {
    case 'BooleanLiteral': return node.value
    case 'NumericLiteral': return node.value
    case 'StringLiteral': return node.value
    case 'NullLiteral': return null
    case 'TemplateLiteral':
      return node.expressions.length === 0 ? node.quasis.map((q) => q.value.cooked ?? '').join('') : UNKNOWN
    case 'Identifier':
      if (node.name === 'undefined') return undefined
      if (node.name === 'NaN') return NaN
      return DEAD_CONST_NAMES.has(node.name) ? false : UNKNOWN
    case 'UnaryExpression': {
      if (node.operator === 'void') return undefined
      if (node.operator !== '!') return UNKNOWN
      const v = staticValue(node.argument)
      return v === UNKNOWN ? UNKNOWN : !v
    }
    case 'LogicalExpression': {
      const l = staticValue(node.left)
      if (l === UNKNOWN) return UNKNOWN
      if (node.operator === '&&') return l ? staticValue(node.right) : l
      if (node.operator === '||') return l ? l : staticValue(node.right)
      return UNKNOWN
    }
    case 'BinaryExpression': {
      const l = staticValue(node.left)
      const r = staticValue(node.right)
      if (l === UNKNOWN || r === UNKNOWN) return UNKNOWN
      if (node.operator === '===') return l === r
      if (node.operator === '!==') return l !== r
      // Relational operators on two statically-known operands (#14960 review P3):
      // `{1 > 2 && (…)}` folded UNKNOWN and certified a dead child as live.
      if (node.operator === '>') return l > r
      if (node.operator === '<') return l < r
      if (node.operator === '>=') return l >= r
      if (node.operator === '<=') return l <= r
      return UNKNOWN
    }
    default: return UNKNOWN
  }
}

function staticTruth(node) {
  const v = staticValue(node)
  return v === UNKNOWN ? null : Boolean(v)
}

// ⛔ EVERY SPELLING OF DEATH, since a dead `&&`, a dead `||`, and a dead `? :` in
// EITHER direction all render nothing equally (#14960 review P2): `{true || (…)}`
// short-circuits to `true` — which React renders as nothing — and was 16/0 GREEN on
// all three live mounts while an earlier commit folded only `&&`. For a ternary the
// live arm depends on the test's static truthiness, and containment is by SPAN —
// dead means "not inside the arm that runs".
//
// DECLARED RESIDUAL — three shapes, named so the boundary is a decision and not a
// surprise: (a) a dead `if (…)`/early-return ANCESTOR is not refused, because a
// static read cannot tell which statement list executes; (b) a dead guard hidden
// inside a helper is not refused; (c) any EXPRESSION FORM `staticValue()` does not
// model — a member read (`WIZARD_STEPS.length === 9`), a call, `typeof` — folds to
// UNKNOWN and therefore certifies as LIVE, which is the deliberate fail-open
// direction: a wrong fold would refuse a correct edit. The mount pins certify the
// WIRING; reachability of the enclosing function and the truth of an arbitrary
// expression are the executed lanes' job.
function staticallyDead(node, ancestors) {
  return ancestors.some((a) => {
    if (a.type === 'LogicalExpression' && a.operator === '&&') return staticTruth(a.left) === false
    if (a.type === 'LogicalExpression' && a.operator === '||') return staticTruth(a.left) === true
    if (a.type === 'ConditionalExpression') {
      const t = staticTruth(a.test)
      if (t === null) return false
      const live = t ? a.consequent : a.alternate
      return !(live && node.start >= live.start && node.end <= live.end)
    }
    return false
  })
}

// The `memorySourcesProps` object literal, resolved OFF THE AST with LAST-KEY-WINS,
// refusing any spread that follows a key we pin (#14960 review P2). A text match on
// `state: onboarding,` grades PRESENCE: `{ … state: onboarding, ...{ state: undefined }, … }`
// and a duplicate `state: undefined,` both leave `if (!state)` firing at BOTH live
// mounts with the suite 16/0 GREEN — the same fold-order hazard `overriddenAfter()`
// refuses at every pinned JSX element. An `ObjectExpression` is fully resolvable, so
// there is no reason to grade it as text.
function bundleObject() {
  let found = null
  const visit = (cur) => {
    if (found) return
    if (Array.isArray(cur)) { for (const c of cur) visit(c); return }
    if (!cur || typeof cur !== 'object') return
    if (cur.type === 'VariableDeclarator' && cur.id && cur.id.name === 'memorySourcesProps'
      && cur.init && cur.init.type === 'ObjectExpression') { found = cur.init; return }
    for (const k of Object.keys(cur)) {
      if (k === 'loc' || k === 'leadingComments' || k === 'trailingComments' || k === 'innerComments') continue
      const v = cur[k]
      if (v && typeof v === 'object') visit(v)
    }
  }
  visit(mainAst())
  return found
}

function bundleProp(name) {
  const obj = bundleObject()
  assert.ok(obj, '`const memorySourcesProps = { … }` must exist')
  let value = null
  let seen = false
  for (const prop of obj.properties) {
    if (prop.type === 'SpreadElement') {
      assert.ok(!seen,
        `no spread may FOLLOW the bundle's \`${name}\` — a later spread wins at the object fold and no static pin can resolve it`)
      continue
    }
    const key = prop.key && (prop.key.name ?? prop.key.value)
    if (key !== name) continue
    value = prop.value
    seen = true
  }
  return value
}

test('#3513: every tile is a real button with a state-bearing aria-label and no disabled state', () => {
  // ⛔ THE TILES ARE ELEMENTS, NOT TEXT (#14960 review P1): `assert.match(gridSlice,
  // /<button/)` matched ANY `<button` in a ~2,358-char window that also holds the
  // Show-more control, so replacing a tile with `<div role="button">` — which no
  // keyboard can activate — left this row GREEN and the static suite 1206/0. The
  // tile is the element carrying its own `data-integration-key`, so it is selected
  // from the AST.
  const tiles = jsxElementsWhere(
    (node) => namedAttributes(node, 'data-integration-key').length > 0, gridOpening())
  assert.ok(tiles.length > 0, 'the grid renders tiles — elements carrying `data-integration-key`')
  // ⛔ THE TILES ARE THE ONE PINNED ELEMENT THAT CARRIED NO SPREAD GUARD (#14960
  // review P1): every other pinned element refuses a spread that follows a pinned
  // attribute, and these could not — `disabled` is ABSENT by contract, so
  // `overriddenAfter(tile, 'disabled')` returns early and can never fire. A tile
  // needs no spread at all, so any spread is refused outright. Measured:
  // `{...{ disabled: true }}` before `aria-expanded` left this row and the whole
  // static suite 1206/0 GREEN with every tile disabled — i.e. the click that IS
  // the demand signal was dead.
  for (const tile of tiles) {
    assert.equal(tile.openingElement.attributes.filter((a) => a.type === 'JSXSpreadAttribute').length, 0,
      'a tile carries NO spread — a spread can inject `disabled` or override `aria-label`, and neither is visible to a named-attribute read')
  }
  // ⛔ THE ATTRIBUTES OF THE TILE ITSELF, not a slice of its SUBTREE (#14960
  // review P1): `mainCode.slice(tile.start, tile.end)` includes the children, so
  // moving `aria-label` onto the tile's `<span className="integration-tile-body">`
  // child left this row GREEN with the button having no accessible name at all —
  // the same shape as the `role="dialog"`-onto-a-child finding. Each pin reads
  // the tile's OWN attribute list.
  for (const tile of tiles) {
    assert.equal(tile.openingElement.name.type === 'JSXIdentifier' ? tile.openingElement.name.name : null,
      'button', 'a tile is a real interactive control — a `<div role="button">` cannot be activated from the keyboard')
    const labelAttr = namedAttributes(tile, 'aria-label').pop()
    const labelExpr = labelAttr && labelAttr.value && labelAttr.value.type === 'JSXExpressionContainer'
      ? labelAttr.value.expression : null
    assert.ok(labelExpr && labelExpr.type === 'CallExpression'
      && labelExpr.callee.type === 'Identifier' && labelExpr.callee.name === 'tileAriaLabel'
      && labelExpr.arguments.length === 2
      && labelExpr.arguments[0].name === 't'
      && labelExpr.arguments[1].name === 'tileStatusInputs',
    'the label names the integration AND its state — `aria-label={tileAriaLabel(t, tileStatusInputs)}` ON the tile, not on a child')
    // ⛔ THE VALUE, not just the presence (#14960 review P2, REGRESSION): the tile
    // is SELECTED by `data-integration-key`, so a presence-only check cannot see
    // the attribute it selected on change meaning — `{t.key}` → `{t.source}`
    // (`'agent_sessions'` vs `'sessions'`) left this row and the whole static
    // suite 1206/0 GREEN, while `main`'s text pin RED it. The demand record keys
    // on this value.
    const keyAttr = namedAttributes(tile, 'data-integration-key').pop()
    const keyExpr = keyAttr && keyAttr.value && keyAttr.value.type === 'JSXExpressionContainer'
      ? keyAttr.value.expression : null
    assert.ok(keyExpr && keyExpr.type === 'MemberExpression'
      && keyExpr.object && keyExpr.object.name === 't'
      && keyExpr.property && keyExpr.property.name === 'key',
    'the demand key travels with the tile — `data-integration-key={t.key}`, an ATTRIBUTE of the tile')
    // ⛔ `disabled` AND `aria-disabled` (#14960 review P2, REGRESSION): `main` pinned
    // `/\bdisabled\s*=/` over the whole grid slice, whose `\b` crosses the hyphen
    // inside `aria-disabled` — so dropping to an exact-name check silently lost
    // that arm. Both spellings are refused: a tile that announces itself as
    // disabled to assistive tech while staying clickable is two contracts for one
    // control.
    for (const name of ['disabled', 'aria-disabled']) {
      assert.equal(namedAttributes(tile, name).length, 0,
        `no tile may carry \`${name}\` — not even a coming-soon one`)
    }
  }
})

test('#3513: a coming-soon tile is full contrast with a badge and opens the demand dialog', () => {
  const grid = gridSlice(mainCode)
  assert.match(grid, /tileActionLabel\(t, tileStatusInputs\)/, 'the badge carries the one-click interest state')
  assert.ok(!grid.includes("'Coming soon'"),
    'the badge is an interest state (Show interest / Interest recorded), not the dialog title')
  // ⛔ THE HANDLER IS READ OFF THE TILE'S OWN ATTRIBUTE (#14960 cycle 14 P2):
  // `gridSlice()` is a text window over the grid and therefore contains the tile's
  // CHILDREN, so grading the handler there let `onClick` move onto
  // `.integration-tile-body` with the row GREEN and the whole static suite
  // 1206/0 — the tile's `<button>` left with no handler, i.e. the click that IS the
  // demand signal doing nothing (measured; the executed `dashboard-e2e` lane is the
  // backstop, which is why this was P2 and not P1). The element is selected by its
  // OWN `data-integration-key`, and the handler text is sliced from ITS
  // expression, so moving it to a child cannot satisfy this row.
  const tiles = jsxElementsWhere((node) => node.openingElement.name
    && node.openingElement.name.name === 'button'
    && namedAttributes(node, 'data-integration-key').length === 1)
  assert.equal(tiles.length, 1,
    `exactly one tile <button> carries \`data-integration-key\` — found ${tiles.length}`)
  const tileHandler = attributeExpression(tiles[0], 'onClick')
  assert.ok(tileHandler && tileHandler.type === 'ArrowFunctionExpression',
    'the tile <button> carries its OWN onClick handler — the click IS the demand signal, '
    + 'so a handler on a child does not satisfy this row')
  const handlerSrc = mainCode.slice(tileHandler.start, tileHandler.end)
  // ⛔ ANCHORED ON THE CONDITION'S NEGATION LOOKBEHIND, never on a paren and never
  // `[\s\S]*` (#16013 review P2, tightened once more in round 3). Two failures were
  // measured on the earlier forms:
  //   • `[\s\S]*` swallowed the rest of the handler, so `!isComingSoon ? …` and
  //     `isComingSoon ? (someGuard ? … : null)` both passed while every shipped tile
  //     filed a bogus demand click and no coming-soon tile opened anything;
  //   • anchoring on the ternary's opening paren then made the row grade the
  //     REDUNDANT WRAPPING PARENS — `git diff`-invisible, AST-identical reformats
  //     (dropping the inner or the outer paren) reddened a correct edit, and nothing
  //     in eslint.config.js regulates or re-adds them.
  // `(?<![!\w])` refuses a negation/identifier prefix and accepts the paren or its
  // absence, so every legitimate shape passes and every mutant measured still reds.
  assert.match(handlerSrc, /(?<![!\w])isComingSoon\s*\?\s*openComingSoon\(t\.key, e\.currentTarget\)/,
    'a coming-soon tile stays clickable and opens the dialog')
  // ⛔ SAME FORM ON THE SHIPPED ARM (#16013 review rounds 2-3). Unanchored, `isSourceModal \? …`
  // is a SUBSTRING match, so `!isSourceModal ? openSourceModal(…) : setOpenTile(…)`
  // passed it — and with that inversion the issues/docs tile takes the `setOpenTile`
  // arm, whose panel is now gated on `sourceModal`, while the sessions tile takes
  // `openSourceModal('sessions')`, which `sourceModalArmed` refuses: BOTH shipped
  // tiles die and this row plus all 1235 static tests stay green (no test executes
  // `main.jsx`). The else-branch paren is matched but not REQUIRED, for the same
  // reflow reason as the arm above.
  assert.match(handlerSrc, /(?<![!\w])isSourceModal\s*\?\s*openSourceModal\(t\.source, e\.currentTarget\)\s*:\s*(?:\(\s*)?setOpenTile\(t\.source\)/,
    'shipped GitHub tiles open the source modal; sessions expands inline')
})

test('#3513: the coming-soon dialog carries the pinned modal contract', () => {
  // Every pin below reads THIS dialog's own AST node: `role="dialog"` occurs 7×
  // in main.jsx, so a whole-file match over `mainCode` was satisfied by a
  // SIBLING dialog — stripping `role`+`aria-modal` from the coming-soon dialog
  // alone, or emptying its Tab containment, left all 16 rows green (#14960
  // cycle 6 P2). ⛔ And the OPENING ELEMENT, not the subtree: `node.start..end`
  // includes the children, so moving `role`/`aria-modal` onto
  // `.integration-demand-status` was 16/16 GREEN (cycle 6 P2).
  // ⛔ Read OFF THE OPENING ELEMENT, not matched in its text: `/role="dialog"/` is
  // satisfied by `data-role="dialog"` and `/aria-modal="true"/` by
  // `data-aria-modal="true"`, so the dialog could lose its ARIA role and modal
  // state with the row titled "the coming-soon dialog carries the pinned modal
  // contract" GREEN (#14960 cycle 8 P2, measured both ways).
  const dialogAttrs = dialogNode().openingElement
  // ⛔ AND NO SPREAD AFTER ANY OF THEM (#14960 cycle 12 P2): a spread that follows a
  // pinned attribute wins at the JSX fold, so the pin becomes a claim the test
  // cannot check — the file's own `overriddenAfter()` doctrine, applied at the
  // mounts and the Close button but not HERE. `{...{ onKeyDown: () => {} }}`
  // appended after the handler left all 16 rows GREEN with Tab containment dead
  // (measured; no other test imports main.jsx), and `{...{ role: undefined }}`
  // appended after `aria-labelledby` left the same rows green with no role.
  // (ONE loop: the rebase of two lanes left this guard written twice.)
  for (const name of ['role', 'aria-modal', 'aria-labelledby', 'onKeyDown']) {
    assert.ok(!overriddenAfter(dialogNode(), name),
      `no spread may FOLLOW the dialog's \`${name}\` — a later spread wins at runtime and no static pin can see it`)
  }
  assert.equal(staticAttributeValue(dialogAttrs, 'role'), 'dialog',
    'role=dialog — an ATTRIBUTE of the element, so `data-role="dialog"` cannot satisfy it')
  assert.equal(staticAttributeValue(dialogAttrs, 'aria-modal'), 'true',
    'aria-modal — an ATTRIBUTE of the element, so `data-aria-modal` cannot satisfy it')
  assert.equal(staticAttributeValue(dialogAttrs, 'aria-labelledby'), 'integration-modal-title',
    'labelled by the heading')
  // #8670: the handler now dispatches Tab (containment) AND Escape. The
  // Escape branch is unchanged in behaviour — closeComingSoon still runs on it —
  // and #14960 cycle 9 P2: `(?:else\s+)?if` and optional braces, because a
  // separate `if` and a braced body both reddened the row while the behaviour was
  // identical (Tab and Escape are disjoint keys); the pin names the BRANCH, not
  // its joinery. Tolerating a brace cannot create a false PASS: the call is still
  // required.
  // ⛔ EXACTLY ONE `onKeyDown`, asserted BEFORE the two body pins below. Those are
  // text matches over the opening tag, so they certify the FIRST duplicate while
  // React keeps the LAST (`react-dom` renders `{onKeyDown: a, onKeyDown: b}` as
  // `b`): appending `onKeyDown={() => {}}` after the real handler left the static
  // suite 1206/0 GREEN with the Tab containment dead at runtime — Escape survived
  // only through the document-level listener (#14960 review P1). Uniqueness is the
  // caller's to assert, the same contract every other selector here states.
  assert.equal(namedAttributes(dialogNode(), 'onKeyDown').length, 1,
    'exactly one `onKeyDown` on the dialog — a SECOND one wins at runtime and no text pin can see it')
  // ⛔ NO SPREAD MAY FOLLOW ANY OF THEM (#14960 review P1): `{...{ onKeyDown:
  // () => {} }}` after the real handler is not a `JSXAttribute`, so the uniqueness
  // count above and both body regexes pass — measured: the whole static suite
  // 1206/0 GREEN with the Tab containment dead (`containTabFocus` for THIS dialog
  // exists only in that handler; the document listener is Escape-only).
  // ⛔ BOUNDED BY THE `onKeyDown` ATTRIBUTE ITSELF, not by the opening tag (#14960
  // review P1): `dialog` is the WHOLE opening tag, so a `[\s\S]{0,700}?` window kept
  // running past `}}` into the NEXT attribute — moving both branches into
  // `onKeyUp={(e) => { … }}` on the same element left the static suite 1206/0 GREEN
  // with the Tab containment dead (the only `containTabFocus` for this dialog lives
  // in that handler). The slice is now the attribute's own value and nothing else.
  const handlerBody = mainCode.slice(
    namedAttributes(dialogNode(), 'onKeyDown').pop().value.start,
    namedAttributes(dialogNode(), 'onKeyDown').pop().value.end)
  assert.match(handlerBody,
    /\(e\) => \{[\s\S]{0,700}?(?:else\s+)?if \(e\.key === 'Escape'\)\s*\{?\s*closeComingSoon\(\)/,
    'Escape closes')
  // #8670: and the card owes the APG containment pair — a modal that announces
  // itself as one must contain its tab sequence.
  // ⛔ The Tab branch grades the CONDITION and the EFFECT, not the joinery
  // (#14960 review P2): a braced body on separate lines is behaviour-identical and
  // reddened this row. Same intent the Escape pin states above.
  assert.match(handlerBody,
    /if \(e\.key === 'Tab'\)\s*\{\s*if \(containTabFocus\(e\.currentTarget,\s*\{\s*shiftKey: e\.shiftKey\s*\}\)\)\s*\{?\s*e\.preventDefault\(\)\s*\}?\s*\}?/,
    'Tab/Shift+Tab wrap inside the dialog (#8670, the #2577 containment set)')
  // The Close button is a CHILD of the dialog, so this pin needs the SUBTREE —
  // and it reads `autoFocus` as an ATTRIBUTE of the element that owns the ref,
  // not as text ADJACENT to `ref={…}`: the old
  // `autoFocus\s*\n\s*ref={comingSoonCloseRef}` regex reddened the row when the
  // two were reflowed onto ONE line with the behaviour identical (#14960 cycle 8
  // P2, measured). Reflow cannot move an attribute off its element.
  //
  // ⛔ PRESENT **AND NOT STATICALLY FALSY** (#14960 cycle 9 P2, then cycle 10 P2):
  // presence alone let `autoFocus={false}` — a valid JSX attribute that DISABLES
  // the focus move — keep this row GREEN (measured 16/16). `autoFocus` is a BOOLEAN
  // DOM prop: react-dom commits it as `newProps.autoFocus && domElement.focus()`,
  // so React tests TRUTHINESS, not the string the attribute renders. Grading the
  // rendered string against `'false'` was therefore both too narrow
  // (`autoFocus={null}`, `{0}` and `""` are statically falsy and stayed 16/16
  // GREEN) and too wide (`autoFocus="false"` is a truthy STRING and reddened a
  // focusing row) — `staticBooleanish()` answers the question the runtime asks.
  const closeButtons = jsxElementsWhere(
    (node) => attributeIdentifier(node, 'ref') === 'comingSoonCloseRef', dialogNode())
  assert.equal(closeButtons.length, 1,
    `exactly one element in the dialog owns \`comingSoonCloseRef\` — found ${closeButtons.length}`)
  const closeButton = closeButtons[0].openingElement
  assert.ok(
    closeButton.attributes.some(
      (a) => a.type === 'JSXAttribute' && a.name && a.name.name === 'autoFocus'),
    'initial focus moves into the dialog (Close autoFocuses, #3513) — `autoFocus` must be an ATTRIBUTE of the element that owns the ref')
  assert.notEqual(
    staticBooleanish(closeButton, 'autoFocus'), false,
    'initial focus moves into the dialog (Close autoFocuses, #3513) — a STATICALLY FALSY '
    + '`autoFocus` is the focus move turned off, not the behaviour this row names')
  // ⛔ AND NO SPREAD AFTER IT (#14960 cycle 11 P3): this file's own doctrine
  // (`overriddenAfter()`) is that a spread following a pinned attribute wins at
  // the JSX fold, so a pin on an attribute a later spread can override is “a
  // claim the test cannot check”. The Close button was the ONE pinned element in
  // this row without that guard, and `{...{ autoFocus: false }}` appended after
  // `autoFocus` left the row 16/16 GREEN with focus moved nowhere (measured).
  const closeNode = closeButtons[0]
  for (const name of ['autoFocus', 'ref']) {
    assert.ok(!overriddenAfter(closeNode, name),
      `\`${name}\` on the Close button must not be followed by a spread — a spread after it wins at the JSX fold`)
  }
  // The two transitions below (and the restore) live in `MemorySources`'
  // EFFECTS, outside the dialog ELEMENT, so they are pinned over `mainCode`.
  // #3514 review P2: the recorded/failed controls do NOT get focus from
  // `autoFocus` — React fires that only on MOUNT, and the failed branch
  // reconciles the primary in place, so the prop never fired there. The
  // transition MOVES focus, and the runtime property (document.activeElement
  // while the POST is in flight) is asserted in the browser lane
  // (tests/e2e/test_dashboard_onboarding.py).
  assert.match(mainCode, /requestAnimationFrame\(\(\) => \{/,
    'closing defers focus restoration one frame (dialogFocus.js)')
  assert.match(mainCode, /restoreFocus\(comingSoonRestoreRef\)/,
    'closing returns focus to the invoking tile (dialogFocus.js)')
  assert.match(mainCode, /catalogSearchRef\.current\?\.focus\(\)/,
    'a vanished invoker falls back to the catalog search')
  assert.doesNotMatch(mainCode, /comingSoonRetryRef|comingSoonDismissRef/,
    'Close is the only dialog action — no retry/dismiss state controls')
})

test('#3513: the bound is enforced and closing preserves catalog context', () => {
  // #14918 review cycle 4: the call also carries the per-mount `exclude` now,
  // because THIS group (not `orderedTiles`, whose coming-soon arm the page
  // discards) is what the grid renders — the exclusion has to reach it here.
  assert.match(mainCode, /visibleComingSoon\(\{ expanded: comingSoonExpanded, exclude: gridExclude \}\)/,
    'the group is bounded, and carries the same per-mount exclusion as the shipped arm')
  assert.match(mainCode, /comingSoon\.overBound && !catalogFilterActive && \(/,
    'Show more renders only when it reveals something and no filter is active')
  assert.match(mainCode, /const closeComingSoon = \(\) => \{\s*if \(comingSoonClosingRef\.current\) return\s*comingSoonClosingRef\.current = true\s*setComingSoonKey\(null\)\s*setComingSoonOrg\(null\)/,
    'closing clears the notice once and keeps the catalog filter/expansion context')
  assert.doesNotMatch(mainCode, /setComingSoonExpanded\(false\)/,
    'closing must not throw away the catalog expansion context')
})

test('#3513: the grid order is a prop, never the array literal', () => {
  // the shared prop bundle carries the explicit order and BOTH mounts spread it
  // ⛔ `mainCode` (cycle 5): both bundle keys are CODE, and a `//`-commented key
  // satisfied the raw form — measured: `// order: DATA_SOURCES_ORDER,` left the
  // full static suite 1206/0 (the row claiming the bundle declares it stayed
  // green with the key gone).
  assert.equal((bundleProp('order') || {}).name, 'DATA_SOURCES_ORDER',
    'the prop bundle declares the order explicitly')
  // ⛔ `state:` IS THE KEY WHOSE ABSENCE BLANKS THE PANEL (#14960 review P2,
  // PRE-EXISTING residual — unpinned on `main` too): `MemorySources` early-returns on
  // `if (!state)` and renders "Couldn't load memory sources — refresh to try again.",
  // so deleting this ONE line made BOTH live mounts (Settings and the wizard step)
  // render the error card with the whole static suite 1206/0 GREEN.
  assert.equal((bundleProp('state') || {}).name, 'onboarding',
    'the prop bundle carries the LIVE onboarding state — without it both live mounts render the error card')
  // ⛔ THE SETTINGS MOUNT, SELECTED OFF THE AST — not by its spelling. The regex
  // `/<MemorySources \{\.\.\.memorySourcesProps\} \/>/` graded LAYOUT: putting the
  // spread on its own line, or adding a benign `data-testid`, reddened the row
  // with the mount intact (#14960 cycle 10 P2, measured both ways).
  //
  // A SPREAD's CONTENTS are what the AST cannot resolve (see `overriddenAfter()`);
  // its PRESENCE, ARGUMENT NAME and POSITION all are — which is exactly what
  // `wizardMount()` pins for the wizard mount. The Settings mount is "the
  // `MemorySources` that spreads the bundle and carries NO `wizardHarness`" —
  // that prop is the wizard mount's alone, and the archived mount does not spread
  // the bundle at all.
  // ⛔ NOT "overrides no `order`" (#14960 review P2): an explicit, behaviour-
  // IDENTICAL `order={DATA_SOURCES_ORDER}` (the `memorySourcesProps` bundle already
  // sets that) reddened this row with `found 0` — a message false about the tree,
  // and inconsistent with the `surface` allowance immediately below. Any explicit
  // prop is now checked by VALUE, not by absence.
  const settingsMounts = jsxElementsNamed(mainAst(), 'MemorySources').filter(({ node, ancestors }) => {
    const hasBundle = node.openingElement.attributes.some(
      (a) => a.type === 'JSXSpreadAttribute' && a.argument && a.argument.name === 'memorySourcesProps')
    // ⛔ `wizardHarness` BY VALUE, not by absence (#14960 review P2): an explicit
    // `wizardHarness={null}` is IDENTICAL to what the bundle already sets
    // (`main.jsx:9722`) and reddened this row with `found 0` — the same
    // absence-as-a-test this hunk fixed twice for `order` and `surface`. The
    // wizard mount passes a CONDITIONAL there, so it is still excluded.
    const wizardOnly = namedAttributes(node, 'wizardHarness')
    const wizardIsNull = wizardOnly.every((a) => a.value
      && a.value.type === 'JSXExpressionContainer'
      && a.value.expression.type === 'NullLiteral')
    return hasBundle && wizardIsNull && !staticallyDead(node, ancestors)
  })
  assert.equal(settingsMounts.length, 1,
    `exactly one <MemorySources> mount spreads the bundle and carries no \`wizardHarness\` — found ${settingsMounts.length}`
    + ' (the Settings mount; the wizard mount spreads it and adds the wizard-only props)')
  const settingsNode = settingsMounts[0].node
  // ⛔ `state` IS IN THIS LIST (#14960 review P1, REGRESSION): a named `state={undefined}`
  // AFTER `{...memorySourcesProps}` wins at the JSX fold exactly as a spread does, so
  // `<MemorySources {...memorySourcesProps} state={undefined} />` left this file 16/0
  // GREEN with Settings → Memory sources rendering the `if (!state)` error card — while
  // `origin/main`'s copy of this file RED it. The pin that exists to stop that corpse
  // was one line away from covering it.
  for (const [name, expected] of [['state', 'onboarding'], ['order', 'DATA_SOURCES_ORDER'], ['surface', 'DEMAND_SURFACE_SETTINGS']]) {
    const own = namedAttributes(settingsNode, name)
    assert.ok(own.length <= 1, `the Settings mount declares \`${name}\` at most once — a duplicate is last-writer-wins`)
    if (own.length === 1) {
      assert.equal(attributeIdentifier(settingsNode, name), expected,
        `an explicit \`${name}\` on the Settings mount must be \`${expected}\` — the WIZARD mount is where the override belongs`)
    }
  }
  // ⛔ THE GUARD IS ABOUT THE BUNDLE SPREAD, NOT A NAMED PROP. The Settings mount
  // carries NO `surface` attribute (it arrives inside the bundle), so
  // `overriddenAfter(node, 'surface')` returned early at its `if (!named.length)`
  // line and this assert could never fail — an INERT guard whose message claimed
  // protection it did not provide (#14960 review, measured:
  // `{...memorySourcesProps} {...{ surface: DEMAND_SURFACE_WIZARD }}` left the
  // file 16/0 GREEN while the live Settings mount lost the sessions panel, the
  // per-harness card and the extract switch). What can actually override the
  // bundle is a spread AFTER it, so that is what is refused.
  const settingsAttrs = settingsMounts[0].node.openingElement.attributes
  const bundleAt = settingsAttrs.findIndex(
    (a) => a.type === 'JSXSpreadAttribute' && a.argument && a.argument.name === 'memorySourcesProps')
  // `bundleAt >= 0` needs no assert: `settingsMounts` was filtered by this exact
  // predicate above, so asserting it here would be an assertion that can never
  // fail (#14960 review P2 — an inert pin in the hunk whose message says an inert
  // guard became real). The slice below is what carries the weight.
  assert.ok(!settingsAttrs.slice(bundleAt + 1).some((a) => a.type === 'JSXSpreadAttribute'),
    'no spread may FOLLOW `{...memorySourcesProps}` on the Settings mount — a later spread wins at runtime '
    + 'and can override the bundle (`surface`, `order`), and no static pin could resolve it')
  // ⛔ AN EXPLICIT `surface` IS ALLOWED IF IT AGREES (#14960 review P2): asserting
  // `length === 0` refused `<MemorySources {...memorySourcesProps}
  // surface={DEMAND_SURFACE_SETTINGS} />`, which is behaviour-IDENTICAL (the bundle
  // already carries that value) — a false RED, and the very edit the neighbouring
  // `§2` test's title invites. What must not happen is a WIZARD surface here.
  const ownSurface = namedAttributes(settingsMounts[0].node, 'surface')
  assert.ok(ownSurface.length <= 1,
    'the Settings mount declares `surface` at most once — a duplicate is last-writer-wins')
  if (ownSurface.length === 1) {
    assert.equal(attributeIdentifier(settingsMounts[0].node, 'surface'), 'DEMAND_SURFACE_SETTINGS',
      'an explicit `surface` on the Settings mount must be the SETTINGS surface — overriding it here is the WIZARD mount\'s job')
  }
  // #3514: the surface a click came from rides the SAME bundle (Settings is the
  // default) and the wizard overrides it, so no mount can forget to say where
  // its click came from — and a third mount cannot appear without one. #3513 §2
  // pins the same wiring for the recipe gate; the dedicated test below owns it,
  // so this arm only requires the bundle to carry the Settings surface.
  assert.equal((bundleProp('surface') || {}).name, 'DEMAND_SURFACE_SETTINGS',
    'the shared bundle carries the Settings surface')
  assert.equal(mountsWithSurface('DEMAND_SURFACE_WIZARD').length, 1,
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
  assert.equal((bundleProp('surface') || {}).name, 'DEMAND_SURFACE_SETTINGS', 'the shared prop bundle is the Settings surface')
  assert.equal(mountsWithSurface('DEMAND_SURFACE_WIZARD').length, 1,
    'the wizard mount overrides the surface — the one mount that must never carry the recipe')
  // and MemorySources must FORWARD it to the row that renders the recipe.
  //
  // ⛔ AN ATTRIBUTE OF THE ELEMENT, not a text window — every window form was
  // defeated in turn (#14960 cycles 6-7). `[\s\S]{0,400}?` crossed the mount's
  // own `/>`, so `<HarnessStatusCard surface={surface} />` followed by
  // `<div surface={surface} />` (a wrapper extraction) satisfied the pin with the
  // prop OFF the card. The `/>`-only negative lookahead that replaced it still
  // left the TAG on a non-self-closing mount: `<HarnessStatusCard>
  // </HarnessStatusCard>` followed by a sibling carrying both props left 16/16
  // green. And it false-REDded on a benign prop whose VALUE contains `/>`
  // (`footer={<span />}` reddened this row with the wiring intact, 15/1).
  // Reading the element's own attribute list answers the question the pin asks,
  // and no spelling of a prop value can move it.
  const mounts = jsxElementsNamed(mainAst(), 'HarnessStatusCard')
  assert.equal(mounts.length, 1,
    'exactly one mount — ZERO mounts and a SECOND mount both fail here, and a second one would render a second, unpinned card')
  // ⛔ AND IT MUST BE RENDERED (#14960 review P2): every arm above is satisfied by a
  // mount inside a branch that never runs — `{false && (<HarnessStatusCard … />)}`,
  // or the file's own `{LEGACY_WIZARD_ARCHIVED && (…)}` idiom, left the whole static
  // suite 1206/0 GREEN with Settings rendering no card. Pre-existing on `main`, but
  // this is the ONE pinned element with no executed cover.
  assert.ok(!staticallyDead(mounts[0].node, mounts[0].ancestors),
    'the card must be RENDERED — a statically-false `&&` guard makes the whole branch dead, and a dead mount renders no card')
  const mount = mounts[0].node
  // ⛔ A spread that FOLLOWS a pinned attribute wins at runtime and cannot be
  // resolved statically, so a pin on either prop is a claim this test cannot check
  // (`overriddenAfter()`). Without this arm the card mount was the ONE live mount
  // carrying no spread guard — the wizard mount and the archived rollback mount
  // both had it. Measured (#14960 review, fresh context): appending
  // `{...{ state: null, surface: 'settings' }}` to the mount left 16/16 GREEN
  // while esbuild emitted `{ state, surface, ...{ state: null, … } }`, i.e. the
  // spread won — the card received `state = null`, so every row read `off` with no
  // action, which is the exact failure the `state` pin's own message names.
  for (const name of ['state', 'surface']) {
    assert.ok(!overriddenAfter(mount, name),
      `no spread may FOLLOW the card mount's \`${name}\` — a later spread wins at runtime and no static pin can see it`)
  }
  assert.equal(attributeIdentifier(mount, 'surface'), 'surface',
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
  // ⛔ AND OVER THE ELEMENT, for the reasons the import at the top of this file
  // and the `surface` pin above state: a comment cannot satisfy an attribute
  // list, and neither can a sibling — see the cycle-7 measurements there.
  assert.equal(attributeIdentifier(mount, 'state'), 'state',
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
  // ⛔ `mainCode`: this row asserts on ELEMENTS, so a JSX comment quoting one cannot
  // satisfy it — the regression the row exists to catch (#14960 cycle 4, measured).
  let logoConditional = null
  let logoAncestors = []
  // ⛔ THE ELEMENT, NOT A WINDOW (#14960 review P2): the slice ran from
  // `mark.kind === 'logo'` to the next `integration-tile-body`, so a decoy
  // `{false && <img className="integration-mark" src={mark.src} />}` inside that
  // window satisfied it while the REAL branch rendered the monogram fallback —
  // the regression this row exists to catch, GREEN. And reordering `alt`/`src` on
  // the real `<img>` reddened it with the logo rendered. Both directions close by
  // reading the CONDITIONAL's own consequent off the AST.
  const logoImgs = jsxElementsWhere((node, ancestors) => {
    const parent = ancestors[ancestors.length - 1]
    if (node.openingElement.name.type !== 'JSXIdentifier' || node.openingElement.name.name !== 'img') return false
    if (!parent || parent.type !== 'ConditionalExpression' || parent.consequent !== node) return false
    const test = parent.test
    const matched = Boolean(test) && test.type === 'BinaryExpression' && test.operator === '==='
      && test.left && test.left.type === 'MemberExpression'
      && test.left.object && test.left.object.name === 'mark'
      && test.left.property && test.left.property.name === 'kind'
      && test.right && test.right.value === 'logo'
    if (matched) { logoConditional = parent; logoAncestors = ancestors }
    return matched
  })
  assert.equal(logoImgs.length, 1,
    `exactly one \`mark.kind === 'logo' ?\` branch — found ${logoImgs.length} (a decoy inside the window is not the branch)`)
  const logoImg = logoImgs[0]
  assert.ok(hasClass(logoImg, 'integration-mark'), 'the logo branch renders the mark image')
  assert.ok(classNameIsStable(logoImg), 'no spread may FOLLOW the mark image\'s className')
  const srcAttr = namedAttributes(logoImg, 'src').pop()
  const srcExpr = srcAttr && srcAttr.value && srcAttr.value.type === 'JSXExpressionContainer'
    ? srcAttr.value.expression : null
  assert.ok(srcExpr && srcExpr.type === 'MemberExpression'
    && srcExpr.object && srcExpr.object.name === 'mark'
    && srcExpr.property && srcExpr.property.name === 'src',
  'the logo branch must render mark.src — as an ATTRIBUTE of the <img>, whatever order the attributes are in')
  // ⛔ BOTH ARMS, not the `<img>` alone (#14960 review P2): narrowing this scan to
  // the img let `: <span …>{mark.text}</span>` become `{'?'}` — every monogram tile
  // showing a bare `?`, the exact regression this row names — while the row stayed
  // GREEN. On `main` the window covered both arms and red it, so this narrowing
  // was a COVERAGE REGRESSION. The scan is the enclosing CONDITIONAL.
  assert.doesNotMatch(mainCode.slice(logoConditional.start, logoConditional.end), /'\?'/,
    "no literal '?' may replace the logo — over BOTH arms")
  // ⛔ AND THE BRANCH MUST BE RENDERED (#14960 review P2): the selector proves the
  // ternary is RIGHT, not that it runs — `{false && (mark.kind === 'logo' ? … )}`
  // made the whole branch dead with the row green. A literal-false `&&` ancestor
  // is the one shape a static read can refuse.
  assert.ok(!staticallyDead(logoImg, logoAncestors),
    'the logo branch must be RENDERED — a statically-false `&&` guard makes the whole ternary dead')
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
  // Anchored on the ELEMENT — its OWN attribute list (#14960 cycle 7 P1). The
  // text window that did this until cycle 7 could be walked OUT of: with the
  // mount made NON-self-closing the leading `/>`-lookahead crossed the opening
  // tag, and the trailing `[\s\S]*?\/>` then stopped on a SIBLING's `/>`, so
  // moving `surface={DEMAND_SURFACE_SETTINGS}` and `onToggleSessions` onto a
  // neighbour left 16/16 green while the archived rollback lost both (measured;
  // the archived block's line count was preserved so the `overview.test.js`
  // canary could not be the thing that caught it). An attribute list answers
  // "does THIS element carry it", and it is spelling-proof: an added spread or a
  // prettier reflow before `state` is a benign rewrite, not a corpse (#14960
  // cycle 5 — the old newline+24-spaces literal reddened with the wiring intact).
  // ⛔ `mainCode`, not `src`: a commented-out copy of this mount satisfied a raw
  // index (`{/* <MemorySources state={onboarding} … /> */}` left this row GREEN —
  // #14960 cycle 2), which is the same corpse one pin down.
  // ⛔ IDENTIFIED BY MORE THAN `state` (#14960 review P2): `attributeIdentifier(node,
  // 'state') === 'onboarding'` also matched the LIVE Settings mount once it carried a
  // benign, behaviour-identical `state={onboarding}` (the bundle already sets that
  // value), so `archivedMounts` became 2 and this row reddened with a message
  // ("the archived rollback mount moved") that was false about the tree. The archived
  // mount is the one that passes `state` DIRECTLY and does NOT spread the bundle —
  // every LIVE mount spreads it.
  const archivedMounts = jsxElementsNamed(mainAst(), 'MemorySources')
    .filter(({ node }) => attributeIdentifier(node, 'state') === 'onboarding'
      && !node.openingElement.attributes.some(
        (a) => a.type === 'JSXSpreadAttribute' && a.argument && a.argument.name === 'memorySourcesProps'))
  assert.equal(archivedMounts.length, 1,
    'the archived rollback MemorySources mount moved — this row needs the ONE '
    + 'mount that passes `state={onboarding}` rather than `{...memorySourcesProps}`')
  const archivedMount = archivedMounts[0].node
  assert.ok(!overriddenAfter(archivedMount, 'surface') && !overriddenAfter(archivedMount, 'onToggleSessions'),
    'no spread may FOLLOW the archived mount\'s `surface`/`onToggleSessions` — a later spread wins at runtime '
    + 'and no static pin can see it')
  assert.equal(attributeIdentifier(archivedMount, 'onToggleSessions'), 'toggleSessionRecording',
    'precondition: this is the mount that exposes a sessions toggle')
  assert.equal(attributeIdentifier(archivedMount, 'surface'), 'DEMAND_SURFACE_SETTINGS',
    'the archived mount must declare SETTINGS — inheriting the WIZARD default, or declaring it '
    + 'here, costs it the recording tile, the sessions panel and the extract switch (#14918 review cycle 6)')
})
