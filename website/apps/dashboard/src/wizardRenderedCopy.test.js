// wizardRenderedCopy.test.js — the #4885 gate over the copy written IN main.jsx.
//
// WHAT THIS ADDS OVER wizardPrompts.test.js. That gate pins the DATA-DRIVEN copy
// (#4880 moved it into wizardPrompts.js / harnesses.js). This one pins the copy
// that is still HAND-WRITTEN IN JSX — the class an independent reviewer broke by
// appending a sentence inside the live OAuth connector note and watching both
// suites stay green (560 JS, 15 Python).
//
// The assertion is on the RENDERED value, not on the source that produced it:
// every enumerated element is compiled and RUN through the repo's JSX probe
// (`jsxSourceProbe.js`: esbuild + react-dom/server) in a deterministic world.
// Each render pins its TEXT and its inline TAG SKELETON, so a prose change, a
// ternary flip, a dropped `<em>`, a `<code>` → `<strong>` swap, or a
// WIZARD_CAPTIONS value a caption interpolates all move the pin.
//
// The enumeration is an AST (`@babel/parser`), not a text scan: an equivalent
// spelling of the same element — `<p className="x" >`, a newline between
// attributes, an added attribute, `className={'x'}` — is the SAME node, so it
// cannot be used to smuggle a new paragraph past the census.
//
// TWO properties, because observing the values is not enough:
//   1. OBSERVATION — every node's rendered text + inline tags equal the pin.
//   2. COMPLETENESS — the population is exactly the reviewed one, pinned as a
//      census of (family, kind). The class was found by ENUMERATING the live
//      render, so the durable fix fails when a NEW prose paragraph appears.
//
// The population is a property of the SOURCE, so census assertions use
// `describeNodes` and need no probe run; the value pin renders. Each mutation is
// parsed ONCE and the AST is shared between its census and its render.
//
// Regenerate the pin after an intended copy change:
//   node scripts/gen-wizard-rendered-copy-snapshot.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import {
  FAMILIES,
  LOCAL_LITERAL_NAMES,
  WORLD,
  describeNodes,
  enclosingDeclarationName,
  extractNodes,
  jsxElementsNamed,
  localLiteralSource,
  nodeIdentifiersRead,
  parseModule,
  pinnable,
  renderNodes,
} from './wizardRenderedCopy.js'
import { WIZARD_CAPTIONS } from './wizardPrompts.js'

const here = dirname(fileURLToPath(import.meta.url))
const mainJsxSrc = readFileSync(join(here, 'main.jsx'), 'utf8')
const snapshot = JSON.parse(readFileSync(join(here, 'wizardRenderedCopy.snapshot.json'), 'utf8'))

// The reviewed population, as a census of (family, kind) — pinned by HAND, never
// derived from the render. A new paragraph in ANY family changes its count here.
const PROSE_CENSUS = {
  // #16016 (owner decision 2026-12-13): 6 -> 7. The OAuth-FIRST connect step
  // renders the OPTIONAL local lane's caption (`WIZARD_CAPTIONS.localSetup`),
  // which is a data-backed caption like the others.
  'wizard-caption:data': 7,
  // #14907 wave 3: the harness step's status strip replaced the fixed
  // Organization-wide success sentence with one derived from per-harness
  // evidence, so that node's kind moved `inline` → `expression` and the pair of
  // counts moves with it (8 → 7 inline, 0 → 1 expression). The rendered arms
  // (both sentences, and the null-harness arm) are pinned in the snapshot.
  'wizard-caption:inline': 7,
  'wizard-caption:expression': 1,
  // #16016: 1 -> 3. The two new notes are the OAuth facts (`ANTIGRAVITY_OAUTH_NOTE`,
  // rendered inside the OAuth block) and the optional-lane trade
  // (`ANTIGRAVITY_LOCAL_NOTE`, rendered inside the lane's toggle body). Both are
  // imported constants, so their kind is `expression` and the rendered strings are
  // pinned in the snapshot.
  'wizard-note:expression': 3,
  // #15609: was 4. The plugin route added a SECOND static note to the keyless
  // connector branch (Claude Desktop / claude.ai): the plugin carries the three
  // SKILLS to a surface that keeps no local skills directory, and the connector
  // recipe above it stays as the fallback. Pure text, so the kind is `inline` —
  // a note that ever needs an interpolation moves to `expression` and both
  // counts move with it.
  'wizard-note:inline': 5,
  'wizard-note:local-const': 4, // Includes the optional Antigravity key warning.
  // #4915: was 2. The second `snippet:expression` node was the Memory-sources
  // row's `<pre className="snippet">{HARNESS_CAPTURE_INSTALL[h]}</pre>`, which
  // moved with its row into `harnessStatusCard.jsx` — this census is the prose
  // written IN main.jsx, so it follows the node out. Its rendered copy is pinned
  // by `captureRowsDom.test.jsx` (the DOM lane, #14907) instead of by name here.
  'snippet:expression': 1,
  'snippet:inline': 1,
  'snippet:local-const': 1,
}

// Parse a source ONCE; every assertion about it shares the AST (parsing main.jsx
// with Babel is ~2.5 s, so a re-parse per assertion would dominate the suite).
function analyse(source) {
  const ast = parseModule(source)
  return { ast, nodes: extractNodes(source, ast), described: describeNodes(source, ast) }
}

function census(described) {
  const out = {}
  for (const node of described) {
    const key = `${node.family}:${node.kind}`
    out[key] = (out[key] ?? 0) + 1
  }
  return out
}

// Render a SELECTED node (the one at `pick`'s index), so a falsifiability test
// costs one small probe run instead of the whole file. Returns the render and the
// index, which is stable across a mutation that adds no node — so the pin entry
// for it is `snapshot.nodes[index]`.
async function observeOne(analysis, source, pick, label) {
  const index = analysis.nodes.findIndex(pick)
  assert.ok(index >= 0, `${label}: the mutation must leave a node to render`)
  const [rendered] = await renderNodes(source, [analysis.nodes[index]], { ast: analysis.ast })
  return { rendered, index }
}

// Index-aligned drift against the committed pin. A rendered change, an added
// node, a removed node and a reordering all show up here.
function snapshotDrift(rendered) {
  const nodes = rendered.map(pinnable)
  const drift = []
  const len = Math.max(nodes.length, snapshot.nodes.length)
  for (let i = 0; i < len; i += 1) {
    if (JSON.stringify(nodes[i]) !== JSON.stringify(snapshot.nodes[i])) {
      drift.push({ index: i, line: rendered[i]?.line, got: nodes[i], want: snapshot.nodes[i] })
    }
  }
  return drift
}

const base = analyse(mainJsxSrc)
const observed = await renderNodes(mainJsxSrc, base.nodes, { ast: base.ast })

// Baseline indices — stable across every mutation below (none adds or removes a
// node except the two that specifically test that).
const at = (pick) => {
  const i = base.nodes.findIndex(pick)
  assert.ok(i >= 0, `no baseline node matches ${pick}`)
  return i
}
const OAUTH_NOTE = at((n) => n.family === 'wizard-note' && n.children.includes('tortoise_*'))
const VERIFY_CAPTION = at((n) => n.family === 'wizard-caption' && n.children.includes('WIZARD_CAPTIONS.verify'))
const HARNESS_SNIPPET = at((n) => n.family === 'snippet' && n.children.includes('HARNESS_INSTALL'))
const KEY_NOTE = at((n) => n.family === 'wizard-note' && n.children.includes('KEY_VISIBILITY_NOTE'))
const FIRST_DATA = at((n) => n.family === 'snippet' && n.children.includes('firstDataSnippet'))
const byIndex = (i) => (_node, index) => index === i

// ── 1. The observation ─────────────────────────────────────────────────────
test('#4885: the prose rendered from main.jsx matches the committed pin', () => {
  assert.deepEqual(snapshotDrift(observed), [],
    'the rendered main.jsx prose drifted from src/wizardRenderedCopy.snapshot.json — '
    + 'if the copy change is intended, regenerate the pin and have it reviewed')
})

// ── 2. The completeness property (the deliverable) ─────────────────────────
// Fails when a `<p className="wizard-caption|wizard-note">` text node exists that
// is neither a `{WIZARD_CAPTIONS.…}` interpolation nor an enumerated inline node.
test('#4885: the wizard prose population is exactly the pinned census', () => {
  assert.deepEqual(census(base.described), PROSE_CENSUS,
    'the wizard prose population changed — a new <p className="wizard-caption|wizard-note"> '
    + '(or a new snippet) must be pinned here and in the snapshot; this is the property the '
    + 'class was found by')
  for (const node of base.described) {
    assert.ok(['data', 'local-const', 'expression', 'inline'].includes(node.kind),
      `${node.family} (${node.children}): unknown node kind ${node.kind}`)
  }
  // Non-vacuity: the extractor must actually find the OAuth note, or the pin would
  // hold over a collapsed population.
  assert.ok(observed.some((r) => r.renders.some((c) => c.text.includes('tortoise_* tools appear once you authorize'))),
    'the OAuth connector note must be enumerated and rendered')
})

test('#14918: the UNPICKED harness renders exactly as the claude leaf does', () => {
  // ⛔ review cycle 6: `null` is what the wizard starts with (#14907), and the
  // rendered world only enumerated real leaves — so the archived block could
  // emit `--harness null` with a green rendered pin. The invariant that makes
  // the leaf fallback safe is that "nothing picked" is INDISTINGUISHABLE from
  // `claude` in the payload: byte-identical, not merely non-throwing.
  const node = observed.find((r) => r.family === 'snippet' && r.children.includes('HARNESS_INSTALL'))
  assert.ok(node, 'the archived snippet must be enumerated')
  const textFor = (arm) => {
    const hit = node.renders.find((c) => c.label.startsWith(`wizardHarness=${arm},`))
    assert.ok(hit, `the world must render the snippet for wizardHarness=${arm}`)
    return hit.text
  }
  const unpicked = textFor('null')
  assert.equal(unpicked, textFor('"claude"'),
    'the unpicked arm must render exactly the claude payload (the archived leaf fallback)')
  assert.ok(!/--harness null|harness null/.test(unpicked),
    'the unpicked payload must never name a null harness')
})

test('#4885: the pin records the same world it was rendered in', () => {
  // The snapshot's `world` is the documentation a reviewer reads to know which
  // arms the pin covers; if it is not compared it can drift from the code silently.
  assert.deepEqual(snapshot.world, WORLD,
    'the pin names a different world than the one it was rendered in — regenerate it')
})

// ── The projection census ──────────────────────────────────────────────────
// `armsFor` filters the world by what a node READS, so a world entry NOTHING
// reads selects no arm at all — it is a projection over nothing, and the
// snapshot goes on carrying it as though it were covered.
//
// ⛔ #14918 review cycle 11: exactly that happened. Review cycle 10
// (`918bb3fb15`) deleted the connect page's per-harness success line, and with it
// the LAST read of `doneHarnessSentenceName` — the world entry stayed, along with
// its comment claiming "the live line OPENS a sentence, so it reads
// `doneHarnessSentenceName`", and the snapshot kept enumerating its two arms. Two
// commits, two reviews and a green suite later, nothing had noticed. So the class
// is closed here: a world entry with no enumerated reader REDS, unless it is
// declared below with the reader that makes it live.
//
// A declaration is not an escape hatch: the equality below holds in BOTH
// directions, so a declared entry that IS read (or that leaves the world) reds
// too, and the message names the offender.
const WORLD_READ_OUTSIDE_THE_POPULATION = {
  // The capture row's loop variable. Its node moved out of main.jsx into
  // `harnessStatusCard.jsx` (#4915); the remaining `h` reader is the archived
  // block's `<button className="harness-tab">` row, which is not one of the
  // anchored prose families. Documented rather than deleted because the world is
  // also the record of the derivations main.jsx carries.
  h: 'the harness tab row (a `button.harness-tab`, not an anchored prose family)',
}

test('#14918: every world projection is READ by an enumerated node, or declared with its reader', () => {
  const localSources = {}
  for (const name of LOCAL_LITERAL_NAMES) {
    localSources[name] = localLiteralSource(mainJsxSrc, name, base.ast)
  }
  const read = new Set()
  for (const node of base.nodes) {
    for (const name of nodeIdentifiersRead(node, localSources)) read.add(name)
  }
  const unread = Object.keys(WORLD).filter((name) => !read.has(name)).sort()
  assert.deepEqual(unread, Object.keys(WORLD_READ_OUTSIDE_THE_POPULATION).sort(),
    'a world entry selects no arm: nothing this gate enumerates reads it, so it pins nothing. '
    + 'Delete it (and its rendered-copy arms) if the read is gone, or declare it in '
    + 'WORLD_READ_OUTSIDE_THE_POPULATION with the reader that keeps it live')
})

// ── Falsifiability ─────────────────────────────────────────────────────────
// Each mutation applies a shape a real edit would take to an in-memory copy and
// asserts THE SAME comparators go red, so the gate cannot become a source-shape
// pin that passes while the rendered copy moves.
function patch(source, oldText, newText, label) {
  const count = source.split(oldText).length - 1
  assert.equal(count, 1, `${label}: mutation anchor must occur exactly once (found ${count})`)
  return source.replace(oldText, newText)
}

// #4885: the mutation anchor must be UNIQUE in main.jsx, and the prose class is
// now rendered on two surfaces — the Claude connector leaves' workflows card and
// #9660's ChatGPT first-job card. Anchoring the paragraph ALONE would match both
// and the mutation would be ambiguous, so the anchor carries the comment line
// that only the Claude arm has. The property under test is unchanged: append a
// paragraph to the Claude arm and the census must see it.
const WORKFLOWS_CAPTION =
  '<p className="wizard-caption">{WIZARD_CAPTIONS.workflows}</p>\n'
  + '                            {/* #2865: composed KEY-LESS — a connector surface'

test('#4885 falsifiability: an appended sentence in the OAuth note fails the pin', async () => {
  // The exact proof the issue records.
  const mutated = patch(mainJsxSrc, 'on a local machine.',
    'on a local machine. Onboarding is also packaged as the tortoise-onboarding skill.', 'OAuth note')
  const a = analyse(mutated)
  const { rendered, index } = await observeOne(a, mutated, byIndex(OAUTH_NOTE), 'appended sentence')
  assert.equal(index, OAUTH_NOTE)
  assert.ok(rendered.renders.some((c) => c.text.includes('tortoise-onboarding skill')),
    'the mutated note must actually render the appended sentence')
  assert.notDeepEqual(rendered.renders, snapshot.nodes[OAUTH_NOTE].renders,
    'the rendered pin must reject the appended sentence')
  // The sentence changes no node's KIND, so the census is unmoved — which is
  // exactly why the rendered pin has to exist alongside it.
  assert.deepEqual(census(a.described), PROSE_CENSUS,
    'an appended sentence keeps the census, so a pure existence check cannot see it')
})

test('#4885 completeness: a NEW prose paragraph fails the census', () => {
  const mutated = patch(mainJsxSrc, WORKFLOWS_CAPTION,
    '<p className="wizard-note">Onboarding is also packaged as the tortoise-onboarding skill.</p>\n'
    + WORKFLOWS_CAPTION, 'new paragraph')
  const a = analyse(mutated)
  assert.notDeepEqual(census(a.described), PROSE_CENSUS,
    'a new paragraph must fail the population census')
  // …and the observation pin cannot pass it either: the population it is compared
  // against is index-aligned, so one extra node shifts every later entry.
  assert.equal(a.described.length, base.described.length + 1, 'the new node must be enumerated')
  assert.ok(a.described.some((n) => n.kind === 'inline' && n.children.includes('tortoise-onboarding')),
    'the new paragraph must be enumerated, not silently dropped')
})

// The enumeration is an AST, so a different-but-equivalent SPELLING of the same
// element is the same node. Every variant below evaded a byte-exact text scan —
// a new paragraph would have shipped with both tests green.
for (const [label, open] of [
  ['a space before the tag close', '<p className="wizard-note" >'],
  ['single quotes', "<p className='wizard-note'>"],
  ['an added attribute', '<p id="x" className="wizard-note">'],
  ['a class-name expression', '<p className={"wizard-note"}>'],
]) {
  test(`#4885 completeness: a new paragraph written with ${label} is still enumerated`, () => {
    const mutated = patch(mainJsxSrc, WORKFLOWS_CAPTION,
      `${open}Onboarding is also packaged as the tortoise-onboarding skill.</p>\n${WORKFLOWS_CAPTION}`, label)
    const a = analyse(mutated)
    assert.notDeepEqual(census(a.described), PROSE_CENSUS, `${label} must not hide a new paragraph`)
    assert.ok(a.described.some((n) => n.kind === 'inline' && n.children.includes('tortoise-onboarding')),
      `${label}: the new paragraph must be enumerated`)
  })
}

test('#4885 falsifiability: a re-pointed caption (the data it must agree with) fails the pin', async () => {
  // The pairing direction the issue calls out: main.jsx must render the caption
  // the data module holds. Re-pointing it at a DIFFERENT caption changes the
  // rendered text without touching any source.
  const mutated = patch(mainJsxSrc, '{WIZARD_CAPTIONS.verify}', '{WIZARD_CAPTIONS.connect}', 'caption')
  const a = analyse(mutated)
  assert.deepEqual(census(a.described), PROSE_CENSUS, 'the census is unchanged by a re-point')
  const { rendered } = await observeOne(a, mutated, byIndex(VERIFY_CAPTION), 're-pointed caption')
  assert.equal(rendered.renders[0].text, WIZARD_CAPTIONS.connect,
    'the re-pointed caption renders the OTHER caption')
  assert.notDeepEqual(rendered.renders, snapshot.nodes[VERIFY_CAPTION].renders,
    'the pin must reject the re-pointed caption')
})

// The census is load-bearing, not decorative: a data-backed caption replaced by
// its OWN literal text renders identically, so only the KIND change can see it.
// The literal is DERIVED from the caption it replaces (#16038 review, cycle 2):
// re-typing it here made this test pass while asserting a text the product no
// longer renders, so it demonstrated the opposite of what it claims.
test('#4885 completeness: a data-backed caption quietly inlined fails the census', () => {
  const mutated = patch(mainJsxSrc, '{WIZARD_CAPTIONS.verify}',
    WIZARD_CAPTIONS.verify, 'inlined caption')
  assert.notDeepEqual(census(analyse(mutated).described), PROSE_CENSUS,
    'inlining a data-backed caption must fail the census even though it renders the same text')
})

// The inline TAG SKELETON is pinned alongside the text: `htmlToText` deletes tags,
// so without this a `<code>` → `<strong>` swap (same words, different emphasis)
// would pass.
test('#4885 falsifiability: swapping an inline element fails the pin', async () => {
  const mutated = patch(mainJsxSrc, '<code>tortoise_*</code>', '<strong>tortoise_*</strong>', 'code swap')
  const a = analyse(mutated)
  assert.deepEqual(census(a.described), PROSE_CENSUS, 'the swap is a value change, not a population change')
  const { rendered } = await observeOne(a, mutated, byIndex(OAUTH_NOTE), 'inline swap')
  assert.deepEqual([...new Set(rendered.renders.flatMap((c) => c.tags))], ['strong'],
    'the inline tag skeleton must show the swap')
  assert.notDeepEqual(rendered.renders, snapshot.nodes[OAUTH_NOTE].renders,
    'the pin must reject the inline swap')
})

// Every harness the app offers is a live arm, so the copy is observed for the
// wizard's DEFAULT harness ('claude'), not just the one a fixture happened to use.
test('#4885 falsifiability: harness-specific copy in a snippet fails the pin', async () => {
  // #14918 review cycle 5: the archived snippet now shares ONE leaf with the
  // install half (`wizardHarness || 'claude'`), so the mutant keeps that shape
  // and tampers the DEFAULT branch only — which is the arm this pin claims to
  // observe.
  const mutated = patch(mainJsxSrc, "{HARNESS_SKILLS(wizardHarness || 'claude')}",
    "{(wizardHarness || 'claude') === 'claude' ? 'TAMPERED DEFAULT-HARNESS COPY' : HARNESS_SKILLS(wizardHarness || 'claude')}",
    'harness tamper')
  const a = analyse(mutated)
  const { rendered } = await observeOne(a, mutated, byIndex(HARNESS_SNIPPET), 'harness tamper')
  assert.ok(rendered.renders.some((c) => c.text.includes('TAMPERED DEFAULT-HARNESS COPY')),
    'the claude arm must be rendered — the wizard default is claude, not pi')
  assert.notDeepEqual(rendered.renders, snapshot.nodes[HARNESS_SNIPPET].renders,
    'the pin must reject a default-harness-only change')
})

// …and the converse: a pure reformat by the same author must NOT red the gate, or
// the gate becomes a source-shape pin that authors learn to work around. Every
// variant keeps the same KIND (a census assertion, no probe run); three of them
// additionally prove the rendered VALUE is unmoved (one small probe run each).
for (const [label, from, to, index] of [
  ['brace spacing', '{WIZARD_CAPTIONS.verify}', '{ WIZARD_CAPTIONS.verify }', VERIFY_CAPTION],
  ['bracket notation', '{WIZARD_CAPTIONS.verify}', "{WIZARD_CAPTIONS['verify']}", VERIFY_CAPTION],
  ['open-tag spacing', '<p className="wizard-caption">{WIZARD_CAPTIONS.verify}</p>',
    '<p className="wizard-caption" >{WIZARD_CAPTIONS.verify}</p>', VERIFY_CAPTION],
  ['const spacing', 'const KEY_VISIBILITY_NOTE = `Visible', 'const KEY_VISIBILITY_NOTE=`Visible', KEY_NOTE],
  ['a comment inside an interpolated literal', "const firstDataSnippet = 'curl",
    "const firstDataSnippet = /* the keys */ 'curl", FIRST_DATA],
]) {
  test(`#4885: a cosmetic reformat (${label}) does not change the node kind`, () => {
    const mutated = patch(mainJsxSrc, from, to, label)
    assert.deepEqual(census(analyse(mutated).described), PROSE_CENSUS, `${label}: must not change a node kind`)
  })
}

// The three that guard the extraction + pin against being text-sensitive: the
// open tag, a declarator's own spacing, and a comment inside an interpolated
// literal. Each must render BYTE-IDENTICAL to the pin.
for (const [label, from, to, index] of [
  ['open-tag spacing', '<p className="wizard-caption">{WIZARD_CAPTIONS.verify}</p>',
    '<p className="wizard-caption" >{WIZARD_CAPTIONS.verify}</p>', VERIFY_CAPTION],
  ['const spacing', 'const KEY_VISIBILITY_NOTE = `Visible', 'const KEY_VISIBILITY_NOTE=`Visible', KEY_NOTE],
  ['a comment inside an interpolated literal', "const firstDataSnippet = 'curl",
    "const firstDataSnippet = /* the keys */ 'curl", FIRST_DATA],
]) {
  test(`#4885: a cosmetic reformat (${label}) does not move the rendered copy`, async () => {
    const mutated = patch(mainJsxSrc, from, to, label)
    const a = analyse(mutated)
    const { rendered } = await observeOne(a, mutated, byIndex(index), label)
    assert.deepEqual(rendered.renders, snapshot.nodes[index].renders,
      `${label}: must not move the rendered copy`)
  })
}

test('#4885: an unmodelled identifier fails LOUD rather than rendering undefined', async () => {
  const mutated = patch(mainJsxSrc, WORKFLOWS_CAPTION,
    '<p className="wizard-caption">{UNMODELLED_SENTENCE}</p>', 'unbound name')
  const a = analyse(mutated)
  await assert.rejects(observeOne(a, mutated, (n) => n.children.includes('UNMODELLED_SENTENCE'), 'unbound name'),
    /UNMODELLED_SENTENCE is not defined/)
})

// #4637's failure mode, which `importsFromMain` already guards for imports: a
// shadowing local would make the probe certify the module value while the
// application renders the shadow.
test('#4885: a shadowing second binding of a local literal fails LOUD', async () => {
  const mutated = patch(mainJsxSrc,
    "  const [welcomeOrgName, setWelcomeOrgName] = React.useState('')",
    "  let KEY_VISIBILITY_NOTE = 'SHADOWED COPY THE APP RENDERS'\n"
    + "  const [welcomeOrgName, setWelcomeOrgName] = React.useState('')", 'shadow')
  const a = analyse(mutated)
  await assert.rejects(renderNodes(mutated, a.nodes, { ast: a.ast }), /exactly ONE declarator/)
})

// ── The enumerator's own guard rails ───────────────────────────────────────
test('#4885: the AST enumerator ignores decoys and fails loud on malformed JSX', () => {
  const decoy = 'const s = \'<p className="wizard-note">decoy</p>\';\n'
    + '<p className="wizard-note">{KEY_VISIBILITY_NOTE}</p>'
  assert.equal(extractNodes(decoy).length, 1, 'a node inside a string literal is not a node')
  const commented = '// <p className="wizard-note">commented</p>\n'
    + '<p className="wizard-note">{KEY_VISIBILITY_NOTE}</p>'
  assert.equal(extractNodes(commented).length, 1, 'a node inside a line comment is not a node')
  const jsxComment = '<p className="wizard-note">{/* <p className="wizard-note">inner</p> */}{KEY_VISIBILITY_NOTE}</p>'
  assert.equal(extractNodes(jsxComment).length, 1,
    'a node written inside a JSX comment is not a node')
  // A `//` inside a string is not a comment opener and must not hide a real node
  // (the hand-rolled masker this enumerator replaced got this wrong).
  const urlString = 'const u = "label:// x";\n'
    + '<p className="wizard-note">{KEY_VISIBILITY_NOTE}</p>'
  assert.equal(extractNodes(urlString).length, 1,
    'a `//` inside a string literal must not affect the enumeration')
  assert.throws(() => extractNodes('<p className="wizard-note">unclosed'),
    (err) => err.name === 'SyntaxError', 'malformed JSX must fail, not mis-slice')
  assert.throws(() => localLiteralSource('<p className="wizard-note">{KEY_VISIBILITY_NOTE}</p>', 'KEY_VISIBILITY_NOTE'),
    /exactly ONE declarator/, 'a literal the probe cannot find must fail loud')
  assert.deepEqual(FAMILIES.map((f) => f.className).sort(), ['snippet', 'wizard-caption', 'wizard-note'])
  assert.ok(base.ast.program, 'main.jsx must parse')
})

// #14960: `integrationsGridRender.test.js` pins that the Settings card is mounted
// INSIDE `function MemorySources(props)`, and it asks THIS module which node
// encloses the element. Those two properties are what make that arm fail-closed,
// so they are pinned here too — the mutant below is the one the arm exists to
// redden: a mount moved out of the component into a second one.
//
// The pin the arm replaced bounded a SLICE at the `createRoot` line, which sits
// 70 lines past `MemorySources`'s closing brace and two components later; a mount
// moved into `DocsIndexStatus` stayed green. Re-measured against this helper:
// the enclosing declaration is `DocsIndexStatus`, so the arm reddens.
test('#14960: jsxElementsNamed and enclosingDeclarationName answer containment, not proximity', () => {
  const source = [
    'function MemorySources(props) {',
    '  return <div><HarnessStatusCard state={props.state} /></div>',
    '}',
    'function DocsIndexStatus() {',
    "  return <p>{/* <HarnessStatusCard state={1} /> */}none</p>",
    '}',
  ].join('\n')
  const mounts = jsxElementsNamed(parseModule(source), 'HarnessStatusCard')
  // A JSX comment is a `JSXEmptyExpression`, never a `JSXElement`, so the
  // commented-out copy is not a second mount — the reason this is an AST and not
  // a text scan (the same evasion `extractNodes` refuses above).
  assert.equal(mounts.length, 1, 'a JSX comment holding the element must not count as a mount')
  assert.equal(enclosingDeclarationName(mounts[0].ancestors), 'MemorySources',
    'the enclosing Program-level declaration is the component that renders it')

  // The mutant: the SAME mount, moved into the next component, three lines later.
  const moved = source.replace('  return <div><HarnessStatusCard state={props.state} /></div>', '  return <div></div>')
    .replace('function DocsIndexStatus() {',
      'function DocsIndexStatus() {\n  const inner = <HarnessStatusCard state={1} />')
  const movedMounts = jsxElementsNamed(parseModule(moved), 'HarnessStatusCard')
  assert.equal(movedMounts.length, 1, 'still exactly one mount — the count alone cannot see the move')
  assert.equal(enclosingDeclarationName(movedMounts[0].ancestors), 'DocsIndexStatus',
    'the enclosing declaration MOVED — this is the row the old slice bound could not redden')

  // A nested helper inside the component still belongs to it (no over-block on a
  // benign extraction), and a lifted one does not.
  const nested = 'function MemorySources(props) {\n  const Row = () => <HarnessStatusCard state={props.state} />\n  return <Row />\n}'
  assert.equal(enclosingDeclarationName(jsxElementsNamed(parseModule(nested), 'HarnessStatusCard')[0].ancestors),
    'MemorySources', 'an unnamed arrow helper is still inside the component')
  const lifted = 'function MemorySources() { return null }\nconst Row = () => <HarnessStatusCard state={1} />'
  assert.equal(enclosingDeclarationName(jsxElementsNamed(parseModule(lifted), 'HarnessStatusCard')[0].ancestors),
    'Row', 'a helper lifted to module scope resolves to itself — the corpse shape')
  assert.equal(enclosingDeclarationName([]), null, 'no ancestors means no enclosing declaration')
})
