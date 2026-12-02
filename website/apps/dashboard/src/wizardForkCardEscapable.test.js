// wizardForkCardEscapable.test.js — the fork card must never render a DEAD END.
//
// WHY THIS EXISTS (#14935 review, P1 blocking). #14907 changed what the card's
// lock keys on, from `!!onboarding.fork` to `onboarding_complete === true`, and
// the forward control (`Continue →`) was not widened with it: it still renders
// only for an answer. The two predicates together produced a state with no exit —
//
//   onboarding_complete: true, fork: null
//       ⇒ all three options `disabled`, and no Continue control, only `← Back`
//
// — and that state is served, not hypothetical: `state.py` reads `fork=None` as
// its read-time default, `write_fork`'s outcome CASE answers `'set'` for
// `n.fork IS NULL` BEFORE it consults wire-completion (a first answer is
// accepted on a complete org), and `wizardResume.js` deliberately routes a
// complete org whose graph is MISSING to this card, because the remaining work is
// the connect step whose write creates the graph. A green suite coexisted with it:
// `forkAnswerLocked` appears only in `wizardFlow.test.js`, pinned on the helper's
// own semantics — no test asked how a user LEAVES the card.
//
// WHAT THIS PINS. The card's own JSX, extracted whole and COMPILED AND RUN
// through the repo's JSX probe (`jsxSourceProbe.js`: esbuild + react-dom/server)
// against two synthetic worlds, asserting the RENDERED CONTROLS:
//
//   complete + fork === null  ⇒ an exit exists (a pick is possible, or Continue
//                                is on screen), so the card can be left;
//   complete + fork === 'self' ⇒ the options are locked AND Continue is on
//                                screen — the state the lock exists for.
//
// The extraction is textual (main.jsx cannot be imported: it is the whole
// application), but the extracted element is compiled and rendered, so only the
// SLICE is textual — the assertion is on the markup React produces.
//
// The mutation block at the bottom restores the pre-fix predicate and asserts the
// SAME checker reddens on it: the guard is falsifiable, not a restatement of the
// source it reads.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import { evalExpressions, importsFromMain } from './jsxSourceProbe.js'

const __dirname = dirname(fileURLToPath(import.meta.url))
const mainJsxSrc = readFileSync(join(__dirname, 'main.jsx'), 'utf8')

const CARD_OPEN = '<div className="fork-card">'

// The fork card as the JSX the probe renders: from its static class anchor to the
// `</div>` that closes it. `<div`/`</div>` are balanced rather than scoped to the
// first close, because the card nests (the options list, the build-catalog
// placeholder, the nav). EXACTLY one anchor — a second fork card would be a second
// screen, and its absence is a failure rather than a skip.
function extractForkCard(source) {
  const anchors = source.split(CARD_OPEN).length - 1
  assert.equal(anchors, 1,
    `main.jsx must carry exactly ONE ${CARD_OPEN} (found ${anchors}) — this guard would otherwise read one of several cards`)
  const start = source.indexOf(CARD_OPEN)
  const opens = /<div\b/g
  const closes = /<\/div>/g
  let depth = 0
  let i = start
  while (i < source.length) {
    opens.lastIndex = i
    closes.lastIndex = i
    const nextOpen = opens.exec(source)
    const nextClose = closes.exec(source)
    if (!nextClose) break
    if (nextOpen && nextOpen.index < nextClose.index) {
      depth += 1
      i = nextOpen.index + nextOpen[0].length
    } else {
      depth -= 1
      i = nextClose.index + nextClose[0].length
      if (depth === 0) return source.slice(start, i)
    }
  }
  assert.fail('the fork card\'s closing </div> was not found — the extractor read past the card')
}

// renderToStaticMarkup escapes text; decode what the probe's own renderer emits.
function htmlToText(html) {
  return html
    .replace(/<[^>]*>/g, '')
    .replace(/&#x27;/g, "'").replace(/&#39;/g, "'")
    .replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '&')
    .replace(/&amp;/g, '&')
}

// The card's buttons, as the user's browser receives them: React omits `disabled`
// on an enabled control and emits `disabled=""` on a disabled one, so reading the
// ATTRIBUTE is reading the rendered behaviour — not the expression that produced
// it.
function buttons(html) {
  const out = []
  const re = /<button\b([^>]*)>([\s\S]*?)<\/button>/g
  let m
  while ((m = re.exec(html)) !== null) {
    out.push({
      attrs: m[1],
      label: htmlToText(m[2]).replace(/\s+/g, ' ').trim(),
      disabled: /\bdisabled\b/.test(m[1]),
      isOption: /fork-option/.test(m[1]),
    })
  }
  return out
}

// A world is a projection plus the local state a render would have at this point.
// The derivations below are COPIED FROM main.jsx verbatim (a comment records the
// line) so the probe computes what the app computes; the card body itself is the
// code under test.
const WORLDS = {
  'complete + fork NULL (the served state that had no exit)': {
    onboarding: {
      status: 'active', onboarding_complete: true, fork: null, fork_unsure_at: null,
      completed_steps: [], version: 1, compact: false, member_progress: {},
      last_decide_attempt: null, restart_pending: false,
    },
    chosen: '',
  },
  'complete + fork self (the state the lock exists for)': {
    onboarding: {
      status: 'active', onboarding_complete: true, fork: 'self', fork_unsure_at: null,
      completed_steps: [], version: 1, compact: false, member_progress: {},
      last_decide_attempt: null, restart_pending: false,
    },
    chosen: '',
  },
}

async function renderCard(source, world) {
  const card = extractForkCard(source)
  const imports = importsFromMain(source, [
    'WIZARD_FORK_OPTIONS', 'forkAnswerLocked', 'forkChoiceClause',
    'forkChangeabilityNote', 'resolveBuildCatalog',
  ])
  const [probe] = await evalExpressions([card], {
    bindings: {
      wizardForkError: "''",
      onboarding: JSON.stringify(world.onboarding),
      wizardForkChosen: JSON.stringify(world.chosen),
      // `wizardForkChosen || (onboarding && onboarding.fork) || ''` — main.jsx's
      // HOISTED derivation, which BOTH sides of the card read. The call site is
      // pinned below so this copy cannot drift from the app.
      wizardFork: "wizardForkChosen || (onboarding && onboarding.fork) || ''",
      wizardForkBusy: 'false',
      // `forkAnswerLocked(onboarding && onboarding.onboarding_complete)` — the
      // app's own lock derivation (its call site is pinned below).
      wizardForkLocked: 'forkAnswerLocked(onboarding && onboarding.onboarding_complete)',
      wizardCatalog: 'null',
      handleWizardFork: '() => {}',
      setWizardStep: '() => {}',
    },
    imports,
  })
  assert.ok(probe.html, 'the fork card must render an element')
  return { html: probe.html, buttons: buttons(probe.html) }
}

// THE PROPERTY: a rendered fork card always offers a way out. Either the options
// are live (a pick is possible, and the server accepts a first answer on a
// complete org), or Continue is on screen because an answer already exists.
function deadEnd(card) {
  const options = card.buttons.filter((b) => b.isOption)
  const continueControl = card.buttons.find((b) => b.label.startsWith('Continue'))
  if (options.length === 0) return 'the card rendered no options at all'
  if (continueControl && !continueControl.disabled) return null
  if (options.some((b) => !b.disabled)) return null
  return `no exit: ${options.length} option(s) all disabled and no enabled Continue — `
    + `rendered controls: ${JSON.stringify(card.buttons.map((b) => ({ label: b.label, disabled: b.disabled })))}`
}

test('#14935 P1: the fork card is NEVER a dead end — an unanswered complete org is escapable', async () => {
  const card = await renderCard(mainJsxSrc, WORLDS['complete + fork NULL (the served state that had no exit)'])
  assert.equal(deadEnd(card), null, 'a complete org with NO answer must be able to pick (the server accepts a first answer)')
  // Non-vacuity, and the precise shape of the fix: every option is live, and
  // Continue appears once a pick lands (`handleWizardFork` → `setWizardForkChosen`).
  const options = card.buttons.filter((b) => b.isOption)
  assert.equal(options.length, 3, `the card renders three fork options (got ${options.length})`)
  assert.deepEqual(options.map((b) => b.disabled), [false, false, false],
    'with `fork = NULL` nothing may be disabled — otherwise the card asks for a pick it will not accept')
  assert.ok(card.buttons.some((b) => b.label.startsWith('← Back')),
    'the Back control is the card\'s documented route out of the wizard')
})

test('#14935 P1: the ANSWERED complete org is locked, and Continue is on screen', async () => {
  const card = await renderCard(mainJsxSrc, WORLDS['complete + fork self (the state the lock exists for)'])
  assert.equal(deadEnd(card), null, 'a locked card must carry its own forward control')
  const options = card.buttons.filter((b) => b.isOption)
  assert.deepEqual(options.map((b) => b.disabled), [true, true, true],
    'a complete org WITH an answer locks every option — the server refuses a change there '
    + '(tortoise/onboarding/state.py, `write_fork`\'s CASE — named, not line-numbered)')
  const continueControl = card.buttons.find((b) => b.label.startsWith('Continue'))
  assert.ok(continueControl && !continueControl.disabled,
    'Continue must be enabled for an answered org — it is the ONLY forward control once the options lock')
})

test('#14935 P1: the probe\'s world is the app\'s derivation, pinned at the call sites', () => {
  // The rendered worlds above bind `wizardFork` and `wizardForkLocked` from source
  // text copied out of main.jsx. Copied text drifts: a call-site edit would leave
  // both worlds rendering from the stale copy while the app ships something else,
  // and this file — the one that exists to catch a dead card — would stay green on
  // exactly the re-opened defect. So each copy is pinned to its call site, ANCHORED
  // to a whole declaration line and counted (a bare substring search would also be
  // satisfied by a commented-out copy left beside a renamed live one — the shape
  // most likely to produce the drift this row exists for).
  const WIZARD_FORK_LOCKED = /^\s*const wizardForkLocked = forkAnswerLocked\(onboarding && onboarding\.onboarding_complete\)\s*$/m
  const WIZARD_FORK = /^\s*const wizardFork = wizardForkChosen \|\| \(onboarding && onboarding\.fork\) \|\| ''\s*$/m
  for (const [name, re] of [['wizardForkLocked', WIZARD_FORK_LOCKED], ['wizardFork', WIZARD_FORK]]) {
    const hits = mainJsxSrc.match(new RegExp(re.source, 'gm')) || []
    assert.equal(hits.length, 1,
      `the WORLD binds \`${name}\` from main.jsx's derivation — it must occur exactly once, uncommented (found ${hits.length}); change this file with it`)
  }
})

test('#14935 P1 falsifiability: the pre-fix predicate renders a dead end, and this checker says so', async () => {
  // The exact regression: drop the `&& !!wizardFork` half. The lock then keys on
  // completion alone — the state #14935 had to repair.
  const PATTERN = 'const optDisabled = wizardForkBusy\n'
    + '                            || (wizardForkLocked && !!wizardFork)\n'
    + '                            || (opt.id === \'unsure\' && !!wizardFork)'
  const hits = mainJsxSrc.split(PATTERN).length - 1
  assert.equal(hits, 1, `the optDisabled anchor must occur exactly once (found ${hits}) — update this mutation with the code`)
  const mutated = mainJsxSrc.replace(PATTERN,
    'const optDisabled = wizardForkBusy || wizardForkLocked\n'
    + '                            || (opt.id === \'unsure\' && !!wizardFork)')
  const card = await renderCard(mutated, WORLDS['complete + fork NULL (the served state that had no exit)'])
  assert.notEqual(deadEnd(card), null,
    'the checker must catch the pre-fix predicate — otherwise this file cannot see the defect it exists for')
  // …and the repaired source is NOT reported, so the red above is the mutation and
  // not a checker that fails everything.
  assert.equal(deadEnd(await renderCard(mainJsxSrc, WORLDS['complete + fork NULL (the served state that had no exit)'])), null)
})
