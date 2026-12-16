// wizardRenderedCopy.js — observe the wizard copy that is WRITTEN IN main.jsx.
//
// Not a test file: `node --test src/*.test.js` does not run it. It is imported by
// `wizardRenderedCopy.test.js` (the gate) and by
// `scripts/gen-wizard-rendered-copy-snapshot.mjs` (the pin regenerator).
//
// WHY THIS EXISTS (#4885). #4880 moved the wizard's DATA-DRIVEN copy out of
// main.jsx into `wizardPrompts.js` / `harnesses.js`, where the rendered-value
// snapshot pins it. One class was left behind: the prose HAND-WRITTEN IN JSX. An
// independent reviewer proved the gap by appending a sentence inside the live
// OAuth connector note (`<p className="wizard-note">`, main.jsx) — both suites
// stayed green (560 JS, 15 Python).
//
// Extracting those fragments into `WIZARD_CAPTIONS` would NOT close it: the
// COMPOSITION — fragment order, the inline <code>/<strong>/<em> elements, and the
// `{web ? 'claude.ai' : 'Claude Desktop'}` ternaries — would still be hand-written
// JSX and still unobserved, and that ternary is exactly what the note must get
// right. So this module observes the class where it lives: it enumerates every
// agent-facing prose element in main.jsx and RENDERS each through the repo's JSX
// probe (`jsxSourceProbe.js`: esbuild + react-dom/server), so the assertion is on
// the string a user sees, not on the source that produced it.
//
// THE ENUMERATION IS AN AST, NOT A TEXT SCAN. main.jsx is parsed with Babel
// (`@babel/parser`, the parser `@vitejs/plugin-react` already runs on this file)
// and the elements are selected by TAG + STATIC `className`. A previous revision
// searched for the literal string `<p className="wizard-note">`, which a
// semantically identical spelling (`<p className="wizard-note" >`, a newline
// between attributes, an added attribute, `className={'wizard-note'}`) evaded
// entirely — a new paragraph would have shipped with both tests green. The AST is
// insensitive to all of that, and it also gives exact source spans, so no
// hand-rolled lexer is needed: comments and string literals cannot confuse it,
// and a JSX apostrophe cannot swallow a line.
//
// Three further rules keep the observation honest:
//   * every free identifier a node reads is bound from a declared deterministic
//     WORLD plus module-scope literals extracted VERBATIM from their declarator —
//     anything else makes the probe THROW, so an unmodelled node fails LOUD
//     rather than rendering `undefined`;
//   * a module-scope literal must have EXACTLY ONE declarator, so a `let`/`var`
//     shadow inside the component cannot make the probe certify the module value
//     while the application renders the shadow (#4637's failure);
//   * the test pins both what each node renders and a census of the population.
//
// RESIDUAL, stated plainly because the opposite has been claimed in this repo
// before and was false. A `<p>`/`<pre>` whose class name is not STATICALLY
// present on the element (a spread, a computed template, a `cn()` helper) is not
// enumerated — the element is then not an anchored prose node, and the census
// fails LOUD if a previously-enumerated one changes shape rather than silently
// dropping it. A same-named binding introduced by a construct that is not a
// variable declarator (`function KEY_VISIBILITY_NOTE(){}`, a parameter) is not
// detected as a shadow. The SEMANTIC guard remains the executed render suite;
// this module adds observation of the surfaces that suite could not reach.
import { createRequire } from 'node:module'
import { evalExpressions, importsFromMain } from './jsxSourceProbe.js'
import { HARNESS_ORDER } from './harnesses.js'

const require = createRequire(import.meta.url)
// Babel's parser. `@vitejs/plugin-react` already parses main.jsx with it, and it
// is declared in the dashboard's devDependencies (and vendored under
// node_modules/, like esbuild), so it is present wherever the dashboard is.
const { parse, parseExpression } = require('@babel/parser')

const jsSource = (v) => JSON.stringify(v)

// The deterministic world every node is rendered in. Each entry maps an
// identifier to the arms of its values, as JS SOURCE TEXT. A node's renders are
// the cross-product of the arms of the identifiers it ACTUALLY reads, so both
// live branches of a ternary are pinned and a snapshot diff names the branch.
export const WORLD = Object.freeze({
  // main.jsx derives `web` from `wizardHarness === 'claude-web'`; BOTH arms are
  // live, and the OAuth note's `claude.ai` / `Claude Desktop` choice rides it.
  web: ['false', 'true'],
  displayName: ["'Pi'"],
  // `shownOrgName || 'your Organization'` — both arms are live for a new user.
  shownOrgName: ['null', "'Acme'"],
  // `existingKeyNoteFrom(team, keys)` — below-cap AND at-cap. At-cap needs a
  // finite limit with every slot used (`{ max_api_keys: 1 }` + one live row).
  team: ['null', '{ max_api_keys: 1 }'],
  keys: ['[]', "[{ id: 'a' }]"],
  // #14907 wave 3: the harness step's status strip reads whether the SELECTED
  // harness has been seen. `onboarding` is the projection the predicate reads
  // (null = not read yet, and a projection carrying the per-harness evidence),
  // and the GROUP's `leaf` is what it is asked about (one strip per ticked
  // harness). Both arms are live for a user on that page, so both are enumerated
  // — the note that used to say "the wizard's default is 'claude', not 'pi'" is
  // long gone.
  onboarding: ['null', "{ install_probe_claude: true }"],
  // #14907 wave 3: the blocks and the status strip are rendered per GROUP, so the
  // leaf they read is the group's `leaf` argument, not a page-level pick.
  leaf: ["'claude'"],
  // The capture row's loop variable and the wizard's live harness selection.
  // Every harness the app offers is an arm — the copy is harness-specific, so a
  // single harness would leave the others unobserved.
  h: HARNESS_ORDER.map(jsSource),
  // ⛔ #14918 review cycle 6: `null` is an arm because #14907 made it the state
  // the wizard STARTS in (`useState(null)`), and this world used to enumerate
  // only real leaves — so the payload the default state actually renders was
  // observed by no rendered pin at all (which is how the archived block could
  // emit `--harness null` with a green snapshot). The parenthetical that used to
  // justify the enumeration — "the wizard's default is 'claude', not 'pi'" — was
  // no longer true: nothing is selected until the user picks. The invariant is
  // that the unpicked arm renders IDENTICALLY to the `claude` arm (the archived
  // block's leaf fallback), pinned in wizardArchived.test.js.
  wizardHarness: [...HARNESS_ORDER.map(jsSource), 'null'],
  // ⛔ #14907 wave 3 DELETED the `doneHarnessName` entry: its two readers were the
  // last page's body, and that body is gone with the page's connection report
  // (DECISION 12). An entry nothing reads pins nothing — the projection census in
  // `wizardRenderedCopy.test.js` reds on exactly that, which is how this was found.
  harnessKey: [jsSource('tk_snapshot')],
  welcomeKey: [jsSource('tk_snapshot')],
  snippetKey: [jsSource('tk_snapshot')],
})

// The element families this gate enumerates, selected by tag + static class. A
// `<p>`/`<pre>` whose class list contains the class is a node of that family.
export const FAMILIES = Object.freeze([
  { id: 'wizard-caption', tag: 'p', className: 'wizard-caption' },
  { id: 'wizard-note', tag: 'p', className: 'wizard-note' },
  { id: 'snippet', tag: 'pre', className: 'snippet' },
])

// Names main.jsx imports. Resolved through `importsFromMain` (which fails closed
// on a local shadow), so a probe can only bind the module the app renders.
export const IMPORTED_NAMES = Object.freeze([
  'WIZARD_CAPTIONS',
  'HARNESS_INTRO',
  'existingKeyNoteFrom',
  'HARNESS_INSTALL',
  'HARNESS_SKILLS',
  'HARNESS_SKILLLESS',
  'HARNESS_SKILLS_IN_PROMPT',
  'HARNESS_SKILLS_IN_STEPS',
  'HARNESS_PERSIST',
  // #14907 wave 3: the status strip's two sentences and the predicate behind
  // them. Bound from their modules (never re-typed here), so the pinned rendered
  // text IS the shipped copy.
  'harnessConnectionEvidence',
  'harnessSeenLine',
  'harnessNotSeenLine',
  // #16016: the two Antigravity notes are prose written FOR main.jsx's connect
  // step (the OAuth facts and the optional-lane trade), so they are rendered
  // here and pinned as the string a user reads.
  'ANTIGRAVITY_OAUTH_NOTE',
  'ANTIGRAVITY_LOCAL_NOTE',
  // #4915: `HARNESS_CAPTURE_INSTALL` was here. The per-harness status rows (and
  // with them the one node that rendered it — `<pre className="snippet">`) moved
  // out of main.jsx into its own module (`harnessStatusCard.jsx`), so this gate —
  // whose population is "the prose written IN main.jsx" — no longer sees it, and
  // `importsFromMain` correctly refuses to certify a name main.jsx does not
  // import. That node's rendered copy is pinned instead by the DOM lane
  // (`captureRowsDom.test.jsx`, added by #14907), which is the stronger
  // observation: it renders the shipped component and reads the text out of a
  // real document.
])

// Module-scope literals main.jsx declares. Not imported, so the probe cannot
// resolve them — but they ARE copy, so they are bound from the DECLARATOR's own
// initializer source (never re-typed), and a change to it moves the pin.
export const LOCAL_LITERAL_NAMES = Object.freeze(['KEY_VISIBILITY_NOTE', 'firstDataSnippet'])

/** Parse main.jsx. Exported so callers can parse once and share the AST. */
export function parseModule(source) {
  // `attachComment: false` — this gate reads ELEMENTS, never comments, and
  // attaching them costs ~3× the parse on a file main.jsx's size.
  return parse(source, { sourceType: 'module', plugins: ['jsx'], attachComment: false })
}

// Babel AST nodes carry `type`; `loc`/`start`/`end` do not.
const isNode = (v) => v && typeof v === 'object' && typeof v.type === 'string'

/**
 * Every JSX ELEMENT named `tag` under `root`, each with the chain of nodes that
 * ENCLOSE it (`ancestors`, root-first, `ancestors.at(-1)` being its parent).
 *
 * Exported because a CONTAINMENT pin needs an ancestor chain, and a text slice
 * cannot give one: `indexOf('function X(props)')` to the next anchor of
 * convenience over-reaches past `X`'s closing brace, so it claims "inside X"
 * while testing "somewhere after X" (#14960 finding 1 — the bound ran to the
 * `createRoot` call, 843 lines later and two components past the body).
 *
 * The selection is by TAG on an element, so it is insensitive to everything a
 * text scan is sensitive to: attribute order, prettier wrapping, an added prop,
 * a `{'X'}` spelling — and, decisively, a JSX COMMENT: a brace-delimited JSX
 * comment holding the element's text parses to a `JSXEmptyExpression` inside a
 * `JSXExpressionContainer`, never to a `JSXElement`, so comment text can never
 * be counted as a mount.
 */
export function jsxElementsNamed(root, tag) {
  const found = []
  const path = []
  const visit = (current) => {
    if (Array.isArray(current)) { for (const child of current) visit(child); return }
    if (!isNode(current)) return
    if (current.type === 'JSXElement'
      && current.openingElement.name.type === 'JSXIdentifier'
      && current.openingElement.name.name === tag) {
      found.push({ node: current, ancestors: [...path] })
    }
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

/**
 * The NAME of the Program-level declaration enclosing a node with this ancestor
 * chain (`jsxElementsNamed(…).ancestors`), or null when it is not inside one.
 *
 * This is the answer a CONTAINMENT pin needs: not "the literal occurs after the
 * component's header" (a slice to any convenient later anchor over-reaches past
 * the body, #14960 finding 1) but "the declaration that encloses this element IS
 * the component". Both spellings a component CAN use — `function Name(props)`
 * and `const Name = (props) => …` — resolve, INCLUDING when the declaration is
 * wrapped in an `export` / `export default`, so a benign refactor between them
 * cannot redden a pin that is not about spelling. (The export wrapper was
 * measured missing at #14960 cycle 10: `export function MemorySources(props)`
 * alone reddened the card-containment row with the wiring untouched.) ⛔ MEASURED, so the claim stays
 * checkable: `main.jsx` declares all 18 of its top-level components with
 * `function Name(…)` (the parameter shapes vary — `({…})` ×14, `(props)` ×3,
 * `()` ×1) and it has ZERO capitalised arrow/function-expression declarators, so
 * the arrow arm is not exercised by main.jsx today — it is pinned
 * directly in `wizardRenderedCopy.test.js`'s lifted-helper case. A node inside a
 * NESTED helper still resolves to the enclosing top-level component, while a
 * helper lifted to module scope resolves to itself (the corpse shape).
 */
export function enclosingDeclarationName(ancestors) {
  // ⛔ FILTER ON THE DECLARATION KIND, THEN ON ITS PARENT. Testing the parent
  // alone selected the wrong node: `ancestors` runs ROOT-first, so for
  // `export function Name(…)` the ExportNamedDeclaration itself (a direct child
  // of Program) matched before the FunctionDeclaration under it and the function
  // returned null — the export wrapper was still a false RED. A node qualifies
  // only when it IS a top-level declaration, wrapped in an export or not.
  const isTopLevelDeclaration = (i) => {
    const node = ancestors[i]
    const isDeclaration = node.type === 'FunctionDeclaration'
      || (node.type === 'VariableDeclaration' && node.declarations.length === 1)
    if (!isDeclaration) return false
    const parent = ancestors[i - 1]
    if (!parent) return false
    if (parent.type === 'Program') return true
    return (parent.type === 'ExportNamedDeclaration' || parent.type === 'ExportDefaultDeclaration')
      && Boolean(ancestors[i - 2]) && ancestors[i - 2].type === 'Program'
  }
  const idx = ancestors.findIndex((n, i) => i > 0 && isTopLevelDeclaration(i))
  if (idx < 0) return null
  const node = ancestors[idx]
  if (node.type === 'FunctionDeclaration') return node.id?.name ?? null
  return node.declarations[0].id?.name ?? null
}

/** Visit every AST node reachable from `root`. */
function walk(root, visit) {
  const stack = [root]
  while (stack.length) {
    const node = stack.pop()
    if (Array.isArray(node)) { stack.push(...node); continue }
    if (!isNode(node)) continue
    visit(node)
    for (const key of Object.keys(node)) {
      if (key === 'loc' || key === 'leadingComments' || key === 'trailingComments' || key === 'innerComments') continue
      const value = node[key]
      if (value && typeof value === 'object') stack.push(value)
    }
  }
}

/**
 * The identifiers an expression READS, as a set. A non-computed member property
 * and an object key are not reads, so `a.keys` does not select the `keys` arm.
 */
export function readIdentifiers(node) {
  const names = new Set()
  const visit = (current) => {
    if (Array.isArray(current)) { for (const c of current) visit(c); return }
    if (!isNode(current)) return
    if (current.type === 'Identifier') names.add(current.name)
    for (const key of Object.keys(current)) {
      if (key === 'loc' || key === 'leadingComments' || key === 'trailingComments' || key === 'innerComments') continue
      if (current.type === 'MemberExpression' && key === 'property' && !current.computed) continue
      if (current.type === 'ObjectProperty' && key === 'key' && !current.computed) continue
      const value = current[key]
      if (value && typeof value === 'object') visit(value)
    }
  }
  visit(node)
  return names
}

// The static class list of a JSX opening element, or null. Accepts a string
// attribute or a string inside an expression container — the two spellings that
// are the same JSX. Anything non-static is not an anchored prose node.
//
// ⛔ THE LAST OCCURRENCE, NOT THE FIRST. The JSX fold is LAST-WRITER-WINS, so a
// duplicate `className` appended after the pinned one wins at runtime and a
// FIRST-match read certifies a class the element does not have. Measured
// (#14960 cycle 10): appending `className="not-sr-only"` to the wizard live
// region, `className="integrations-list"` to the grid `<ul>`, or
// `className="plain-panel"` to the dialog left the static suite 1206/0 GREEN
// while the built bundle emitted the duplicate key last — the live region was no
// longer visually hidden and every pin still read its selector. All three
// element selectors in `integrationsGridRender.test.js` (`gridOpening()`,
// `dialogNode()`, the sr-only filter) are built on this read.
export function staticClassName(openingElement) {
  const attr = openingElement.attributes
    .filter((a) => a.type === 'JSXAttribute' && a.name && a.name.name === 'className')
    .pop()
  const value = attr && attr.value
  if (!value) return null
  if (value.type === 'StringLiteral') return value.value
  if (value.type === 'JSXExpressionContainer' && value.expression.type === 'StringLiteral') {
    return value.expression.value
  }
  return null
}

/**
 * Every agent-facing prose node in `source`, in FILE ORDER, each carrying the
 * exact source span it came from and its parsed element.
 */
export function extractNodes(source, ast = parseModule(source)) {
  const nodes = []
  walk(ast, (node) => {
    if (node.type !== 'JSXElement') return
    const opening = node.openingElement
    const tag = opening.name.type === 'JSXIdentifier' ? opening.name.name : null
    if (!tag) return
    const classes = (staticClassName(opening) || '').split(/\s+/).filter(Boolean)
    for (const family of FAMILIES) {
      if (family.tag !== tag || !classes.includes(family.className)) continue
      nodes.push({
        family: family.id,
        tag,
        source: source.slice(node.start, node.end),
        children: source.slice(opening.end, node.closingElement.start),
        line: node.loc.start.line,
        node,
      })
    }
  })
  nodes.sort((a, b) => a.node.start - b.node.start)
  return nodes
}

// A node's children take one of four shapes:
//   data        — one `{WIZARD_CAPTIONS.x}` / `{HARNESS_INTRO.x}`, however spelled
//   local-const — one `{KEY_VISIBILITY_NOTE}` / `{firstDataSnippet}`
//   expression  — one other JSX expression, sourced from a tested module
//   inline      — the rest: hand-written text and/or inline elements, with zero
//                 or more expressions. This is the class #4885 is about — copy
//                 that no data module owns and no earlier guard could see.
export function classifyChildren(children) {
  const meaningful = children.filter((c) => !(c.type === 'JSXText' && c.value.trim() === ''))
  if (meaningful.length !== 1 || meaningful[0].type !== 'JSXExpressionContainer') return 'inline'
  const expr = meaningful[0].expression
  if (expr.type === 'MemberExpression' && expr.object.type === 'Identifier'
    && ['WIZARD_CAPTIONS', 'HARNESS_INTRO'].includes(expr.object.name)) return 'data'
  if (expr.type === 'Identifier' && LOCAL_LITERAL_NAMES.includes(expr.name)) return 'local-const'
  return 'expression'
}

/**
 * The enumerated population WITHOUT rendering — `{family, line, kind, children}`
 * per node, in file order. The census is a property of the SOURCE (which nodes
 * exist and what shape they are), so it needs no probe run; only the VALUE pin
 * does. Split out so a mutation test can assert the population cheaply.
 */
export function describeNodes(source, ast = parseModule(source)) {
  return extractNodes(source, ast).map((node) => ({
    family: node.family,
    line: node.line,
    kind: classifyChildren(node.node.children),
    children: node.children.replace(/\s+/g, ' ').trim(),
  }))
}

/**
 * The arms a node is rendered in: the cross-product of the WORLD entries for the
 * identifiers its JSX EXPRESSIONS read — plus the identifiers read by any
 * module-scope literal the node interpolates (`firstDataSnippet` interpolates
 * `snippetKey`). A node that reads none of the world renders once.
 */
export function armsFor(read) {
  const dims = Object.entries(WORLD).filter(([name]) => read.has(name))
  let arms = [{ label: '', bindings: {} }]
  for (const [name, values] of dims) {
    const next = []
    for (const arm of arms) {
      for (const value of values) {
        next.push({
          label: arm.label ? `${arm.label},${name}=${value}` : `${name}=${value}`,
          bindings: { ...arm.bindings, [name]: value },
        })
      }
    }
    arms = next
  }
  return arms
}

// Kept private: the string form is only used by the exported convenience wrapper
// above, which callers pass an AST-derived identifier set instead.

/**
 * The initializer source of a module-scope `const NAME = …`, verbatim. Throws
 * unless there is EXACTLY ONE declarator of that name anywhere in the module —
 * so a `let`/`var` shadow inside a component (which the application would render
 * while the probe certified the module value) fails LOUD, exactly as
 * `importsFromMain` already does for an imported name.
 */
export function localLiteralSource(source, name, ast = parseModule(source)) {
  const declarators = []
  walk(ast, (node) => {
    if (node.type === 'VariableDeclarator' && node.id.type === 'Identifier' && node.id.name === name) {
      declarators.push(node)
    }
  })
  if (declarators.length !== 1) {
    throw new Error(`${name} must have exactly ONE declarator in main.jsx (found ${declarators.length}) — `
      + 'a second binding would shadow the one a probe certifies')
  }
  const init = declarators[0].init
  if (!init) throw new Error(`${name} must be initialized to a literal`)
  return source.slice(init.start, init.end)
}

// `renderToStaticMarkup` escapes text; decode what the probe's renderer emits.
export function htmlToText(html) {
  return html
    .replace(/<[^>]*>/g, '')
    .replace(/&#x27;/g, "'").replace(/&#39;/g, "'")
    .replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&')
}

// The ordered names of the elements INSIDE the root element, so a change to the
// inline structure (<code> → <strong>, a dropped <em>) is observed even when the
// text is identical. `htmlToText` deliberately deletes tags, so this is the half
// that pins them.
export function inlineTags(html, tag) {
  const inner = html.replace(new RegExp(`^<${tag}\\b[^>]*>`), '').replace(new RegExp(`</${tag}>$`), '')
  return [...inner.matchAll(/<([a-zA-Z][a-zA-Z0-9-]*)\b/g)].map((m) => m[1])
}

/**
 * The comparable projection of a rendered node — what the committed pin holds.
 * It is deliberately the RENDERED value only: NO line number (an edit above a
 * node must not red the gate) and no source text (a cosmetic reformat must not
 * either). A source change that MATTERS shows up in `renders` (the copy moved)
 * or in `kind` (a data-backed node became hand-written, or vice versa).
 */
export function pinnable(rendered) {
  return { family: rendered.family, kind: rendered.kind, renders: rendered.renders }
}

/**
 * The identifiers a NODE reads: those in its JSX expressions, plus the
 * dependencies of any module-scope literal it interpolates (`firstDataSnippet`
 * reads `snippetKey`). ONE derivation, because two consumers sit on it —
 * `renderNodes` selects arms from it, and the projection census in the test
 * asserts every world entry is read by some node. A second copy could drift and
 * certify a projection the renderer does not actually make.
 */
export function nodeIdentifiersRead(node, localSources) {
  const codes = node.node.children
    .filter((c) => c.type === 'JSXExpressionContainer')
    .map((c) => c.expression)
  const read = new Set()
  for (const code of codes) for (const name of readIdentifiers(code)) read.add(name)
  for (const name of LOCAL_LITERAL_NAMES.filter((n) => read.has(n))) {
    for (const dep of readIdentifiers(parseExpression(localSources[name]))) read.add(dep)
  }
  return read
}

/**
 * Render every node. Imports come from main.jsx's OWN import map (so a shadowing
 * local fails instead of being certified); module-scope literals are extracted
 * from their declarator; each node × arm is compiled and RUN in ONE probe module,
 * with its bindings declared inside its own IIFE so no two arms share state.
 */
export async function renderNodes(source, nodes, { probe, ast = parseModule(source) } = {}) {
  const run = probe ?? evalExpressions
  const list = nodes ?? extractNodes(source, ast)
  const imports = importsFromMain(source, IMPORTED_NAMES)
  const localSources = {}
  for (const name of LOCAL_LITERAL_NAMES) localSources[name] = localLiteralSource(source, name, ast)

  const expressions = []
  const plan = []
  for (const node of list) {
    const read = nodeIdentifiersRead(node, localSources)
    const localNames = LOCAL_LITERAL_NAMES.filter((name) => read.has(name))
    const arms = armsFor(read)
    const locals = localNames.map((name) => `const ${name} = ${localSources[name]};`)
    const start = expressions.length
    for (const arm of arms) {
      // Arm bindings first: a module-scope literal may READ one of them
      // (`firstDataSnippet` interpolates `snippetKey`), and a local may not be
      // read before it is declared.
      const decls = Object.entries(arm.bindings).map(([n, v]) => `const ${n} = ${v};`).concat(locals)
      expressions.push(`(() => { ${decls.join(' ')} return (${node.source}) })()`)
    }
    plan.push({ node, start, arms })
  }
  const probes = await run(expressions, { imports })
  return plan.map(({ node, start, arms }) => ({
    family: node.family,
    line: node.line,
    kind: classifyChildren(node.node.children),
    children: node.children.replace(/\s+/g, ' ').trim(),
    renders: arms.map((arm, k) => ({
      label: arm.label,
      text: htmlToText(probes[start + k].html),
      tags: inlineTags(probes[start + k].html, node.tag),
    })),
  }))
}
