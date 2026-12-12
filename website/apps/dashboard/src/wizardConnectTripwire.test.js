// wizardConnectTripwire.test.js — static tripwires for the 2026-09-09 connect
// step fixes (#2710 / #2711 / #2755 / #2756) and the #2912 connect-step
// restructure (two-level harness chooser + key-first numbered blocks). main.jsx
// has no React runtime harness, so — mirroring graphRenameDeleteTripwire
// (#2701) and the other main.jsx tripwires — regressions that can be expressed
// as source structure are pinned HERE. The RUNTIME outcomes are measured in
// tests/e2e/test_dashboard_onboarding.py (Playwright over the built dist —
// `npm run build` first; dist/ is a build artifact since #3775);
// these assertions are the cheap regression net for refactors.
//
// Test-review hardening (2026-09-10): every slice is marker-guarded (a lost
// marker fails loudly instead of silently widening to the whole file), the
// connect-step region spans the chooser handlers too (the original #2710 leak
// site), and the two wizard exit paths are sliced individually instead of
// counting `setKeyModalOpen(false)` occurrences anywhere in the file.
// #2912: the four per-harness ternary blocks collapsed into ONE key block
// (`ownerBranch()` slice) — the no-key/placeholder pins moved there and the
// key-token count dropped 4 → 2 (the manual surfaces no longer duplicate the
// raw key beside the connector header literal).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
// #4880/#4365: the wizard's agent-facing copy moved to this JSX-free module so
// the guards below can assert the RENDERED prompt instead of parsing source.
import { ONBOARDING_INSTRUCTIONS, WIZARD_CAPTIONS, WIZARD_STEP2_TEXT, wizardPromptText } from './wizardPrompts.js'
// #3232: the restart cue names the harness from the SAME vocabulary the step-3
// caption uses, so the rendered cue and the caption cannot drift.
import { HARNESS_NAMES, HARNESS_SELF_INSTALL } from './harnesses.js'
// #4637: the pin below asserts against the SHARED quote-aware stripper rather
// than the local `stripBlockAndWholeLineComments` above, which does not remove
// inline/trailing `//` — a trailing comment carrying the pinned text kept that
// pin green (the file-wide unification is #3102's).
import { stripComments } from './testSupport.js'
// #14907 block 4: the structural pin at the end of this file walks the JSX tree,
// so it needs the ONE Babel parse config main.jsx is parsed with (#4885).
import { parseModule } from './wizardRenderedCopy.js'

const here = dirname(fileURLToPath(import.meta.url))
const mainJsx = readFileSync(join(here, 'main.jsx'), 'utf8')

// Strips ALL /* */ block comments + whole-line //. Unlike the shared
// stripComments (./testSupport.js) it is NOT quote-aware and does NOT remove
// INLINE/trailing // — so the claim below is scoped to whole-line comments
// only. Unification onto the shared helper is tracked by issue #3102.
function stripBlockAndWholeLineComments(src) {
  return src
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .split('\n')
    .filter((line) => !line.trim().startsWith('//'))
    .join('\n')
}

function slice(startMarker, endMarker, label) {
  const start = mainJsx.indexOf(startMarker)
  assert.notEqual(start, -1, `${label}: start marker not found (${startMarker})`)
  const end = mainJsx.indexOf(endMarker, start + 1)
  assert.notEqual(end, -1, `${label}: end marker not found (${endMarker}) — refusing a slice to EOF`)
  assert.ok(end > start, `${label}: end marker precedes start`)
  return stripBlockAndWholeLineComments(mainJsx.slice(start, end))
}

// review cycle 7 (item 7): a bounded callback slice — from `marker` (whose last
// character is its opening brace) to the MATCHING closing brace. Used where a
// pin is about the callback's CONTENT (both statements present) rather than
// their incidental order, so a behaviour-identical swap stays green.
function braceBody(src, marker, label) {
  const start = src.indexOf(marker)
  assert.notEqual(start, -1, `${label}: marker not found (${marker})`)
  const open = src.indexOf('{', start)
  assert.notEqual(open, -1, `${label}: opening brace not found`)
  let depth = 0
  for (let i = open; i < src.length; i++) {
    if (src[i] === '{') depth++
    else if (src[i] === '}') { depth--; if (depth === 0) return src.slice(start, i + 1) }
  }
  assert.fail(`${label}: unbalanced braces — refusing a slice to EOF`)
}

// The whole connect step (affordance consts + chooser + numbered blocks).
// Whole-line comments are stripped (inside slice()) so an explanatory
// whole-line comment can never satisfy — or break — a code assertion. NOTE:
// an INLINE/trailing // comment survives this stripper (see the helper), so
// this file's negatives remain defeatable by a trailing comment — tracked by
// issue #3102.
// #14907 wave 3: the connect step's BLOCKS moved into `renderHarnessGroup(leaf)`
// (one group per ticked harness), which is declared above the paste affordance —
// so the slice starts there. Everything the connect step owns lives between that
// declaration and the Data-sources step: the group renderer, the picker, the nav.
const connectStep = () =>
  slice('function renderHarnessGroup(leaf) {', '{wizardStep === 3 && (', 'connect step')

// #2912: the owner/admin branch (chooser + key block + procedure block + nav).
// Sliced on its own so a key-mode assertion cannot be satisfied by the
// build-fork or member branch.
// #2865: the gate is no longer role-only — members reach the same branch, so
// the rail to slice on is the cap remedy below it. Assertions scoped to
// owner-only behaviour live in their own `isOwnerAdmin`-anchored checks.
// #14907 wave 3: the numbered blocks moved OUT of this arm's literal text — they
// are rendered by `renderHarnessGroup(leaf)` (one group per ticked harness),
// declared earlier in the component. So "the owner connect branch" is TWO regions
// in file order, and the pins below are written against the union:
//   1. the group renderer (the blocks + the per-harness status strip), which only
//      ever renders inside this arm (`{wizardHarnesses.map(…)}` sits in it);
//   2. the picker + nav arm itself.
// Concatenated, never interleaved, so an assertion cannot span a region it was not
// written for. The BUILD-fork and mint-cap arms stay outside BOTH — which is the
// whole reason this slice exists: a key-mode assertion must not be satisfiable by
// the build fork's own key block.
const ownerBranch = () =>
  slice('function renderHarnessGroup(leaf) {', 'const wizardPasteRow = (', 'connect blocks')
  + '\n'
  + slice(') : (!capNotice ? (',
          ') : (\n                    <div className="harness">', 'owner connect branch')

// ── #2710: the connect step can mint/paste, and never queues the modal ──────
test('#2710/#2912: the no-key state renders the mint CTA as the KEY block’s no-key branch', () => {
  const connect = connectStep()
  assert.match(
    connect,
    /<p className="dim small">\{isBuildFork\n\s*\? 'Create an API key to call the SDK from your application\.'\n\s*: 'Create an API key to include it in the setup prompt\.'\}<\/p>/,
    // #14907: the wording moved WITH the behaviour, not against it. The spec's §Copy
    // says the rest of these tests "freeze copy" and that this file SHOULD go red
    // for the key-gating it deletes; the old sentence told the user to mint a key
    // "to see the setup prompt" on a screen that now renders the prompt without one.
    'the self-arm sentence states what a key actually adds (inclusion in the prompt) ' +
    'while the build fork keeps its own SDK sentence — the shared affordance serves both',
  )
  // The AFFORDANCE slice: the whole connect step also holds the build-fork CTA
  // (same handler + label), so asserting over `connect` would not pin THIS
  // button's wiring (cycle-3 mutation finding: dropping the onClick here left
  // every test green).
  const affordance = slice('const wizardNoKeyAffordance = (', 'if (welcomeMode && authed) {',
                           'wizardNoKeyAffordance')
  assert.match(
    affordance,
    /className="btn-primary small" onClick=\{wizardMintDurableKey\} disabled=\{wizardDurableBusy\}/,
    'the CTA mints through wizardMintDurableKey (silent, never-expiring)',
  )
  assert.match(affordance, /'Create an API key'/, 'the CTA is labelled for the dead-end user')
  assert.match(affordance, /Paste a saved key/,
    'owner/admin can paste a key they already hold')
})

// #16038 review (cycle 6): the rewritten "already has an API key" paragraph is
// live prose that the rendered-copy census cannot see (`p.dim.small` is not a
// `wizard-caption`/`wizard-note` family), so a revert to the old em-dash copy
// would have shipped green. Pinned inside the declaration it belongs to.
test('#16016: the existing-key paragraph tells the user how to reuse their saved key', () => {
  const affordance = slice('const wizardExistingKeyAffordance = (',
                           'const wizardLoadingKeyAffordance = (',
                           'wizardExistingKeyAffordance')
  assert.match(affordance, /Keys are only displayed when created, so paste your saved key from your password manager or manage keys in API Keys\./,
    'the paragraph names BOTH recovery routes: paste the saved key, or manage it in API Keys')
  assert.doesNotMatch(affordance, /[\u2013\u2014]/,
    'the paragraph is humanized copy: no em or en dash')
})

// #16038 review: the two key-mode pills are a LIVE surface (they render on every
// SELF-INSTALL connect step once a key is in hand, under `keyModeToggleable &&
// harnessKey`; the Codex Desktop arm renders the key but no pills, so "every
// connect step" was wrong). They carry the whole argument for the safer mode, and
// nothing else
// pinned their subtitles — a future edit would ship with no diff and no failing
// test, which is the #4885 class this PR fixed for the Antigravity prompt.
test('#16016: the key-mode pills state the trade-off in plain words', () => {
  // #16038 review (cycles 8, 9, 10): assert the COPY, not the markup; assert on
  // the QUOTE-AWARE stripped source (the local stripper leaves inline `//`, so a
  // deleted string hiding in a trailing comment satisfied the pin); and BIND each
  // sentence to ITS pill — a whole-file `includes` proof passes when the two
  // subtitles are SWAPPED, which ships copy that steers the user to the wrong
  // mode (measured: swap kept 1251/1251 green).
  const pills = stripComments(
    slice('<div className="key-pills">', '{keyDisplayRow}', 'key mode pills'))
  const rows = [...pills.matchAll(/<strong>(Key [^<]+)<\/strong>\s*<span>([^<]+)<\/span>/g)]
  assert.equal(rows.length, 2, 'exactly two key-mode pills, each with a subtitle')
  assert.deepEqual(
    rows.map(([, label, hint]) => [label, hint]),
    [
      ['Key included in prompt', 'Fastest, puts the key in the prompt'],
      ['Key separate from prompt', 'More secure, store in your password manager'],
    ],
    'each pill carries ITS OWN trade-off: the included pill says the key goes in the prompt, ' +
    'the separate pill names the password manager it is for',
  )
})

test('#2710: wizardMintDurableKey mints with NO expiry (Never-only embed contract, #2426)', () => {
  const body = slice('async function wizardMintDurableKey(', '\n  async function ',
                     'wizardMintDurableKey body')
  // Guard against the end marker landing INSIDE the target (a nested helper
  // would truncate the slice and make the doesNotMatch vacuous).
  assert.match(body, /setWizardDurableBusy\(false\)/,
    'the slice must reach the finally block (a truncated body would hide an expiry)')
  // mintKey(activeKey, name) with no third arg → no expires_in in the body.
  assert.match(body, /await mintKey\('', keyName\)/,
    'the wizard mint must pass no expiry (Never) — a 30d default contradicts the step hint')
  assert.doesNotMatch(body, /expiresInDays|expires_in/,
    'the wizard mint must never send an expiry')
})

test('#2710/#2912: the no-key affordance is the KEY block branch — never a placeholder key', () => {
  // #2912 replaced the four per-harness ternary blocks with ONE key block
  // (step 1) + ONE procedure block (step 2). The dead-end invariant is the
  // same and is asserted at its new home: the affordance must be the ELSE
  // branch of the key block (so it disappears once a key exists), and no
  // branch may keep a placeholder key.
  const owner = ownerBranch()
  // #14907: block ordinals are DERIVED (`nextBlockStep()` draws the next number
  // at render time), so the pins below select blocks by TITLE, not by literal.
  const KEY_BLOCK = '<WizardBlock step={nextBlockStep()} title="Get your API key">'
  const PROC_BLOCK = '<WizardBlock step={nextBlockStep()} title={procedureTitle}>'
  assert.match(owner, new RegExp(KEY_BLOCK.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')),
    'step 1 is the key block (key-first order)')
  assert.match(owner, /\{keyDisplayRow\}/,
    'the derived key row must actually RENDER (a dropped render used to stay green)')
  // #2710: the key-first ORDER, actually pinned. The old assertion only proved
  // the step-1 title existed — swapping the two blocks (the headline #2912
  // behaviour reverted) left the suite green (test-review mutation, 2026-09-10).
  // #14907: the KEYLESS branch also renders a `title={procedureTitle}` block
  // (it comes first in the source), so the keyed procedure block is the LAST
  // occurrence — compare against that one or the order pin watches the wrong arm.
  const keyBlock = owner.indexOf(KEY_BLOCK)
  const procBlock = owner.lastIndexOf(PROC_BLOCK)
  assert.ok(keyBlock > -1 && procBlock > -1, 'both numbered blocks exist')
  assert.ok(keyBlock < procBlock,
    'the key block must render BEFORE the procedure block')
  // PR-gate (test-review P1): the CONDITION, not just the branch text —
  // `{true ? (` made the mint CTA unreachable and the suite stayed green.
  assert.match(owner, /<WizardBlock step=\{nextBlockStep\(\)\} title="Get your API key">\s*\{harnessKey \? \(/,
    'the key block condition is harnessKey (else the no-key branch is dead code)')
  // #2865: the no-key branch is now role-aware. Only an owner/admin can mint
  // (POST /v1/team/keys is `_require_owner_admin`), so a member on a keyed leaf
  // gets the paste escape instead of a CTA that would 403. #3783: the branch is
  // ALSO source-aware — the role/source/affordance derivation is one const and
  // the arm renders it.
  assert.match(owner, /\bwizardKeyAffordance\b/,
    'the key block renders the derived role+source affordance')
  assert.match(connectStep(),
    /const wizardKeyAffordance = connectGate\.mode === 'error'\n\s*\|\| \(connectGate\.mode === 'loading' && keysLoadSlow\)\n\s*\? wizardKeysUnavailableKeyAffordance\n\s*: connectGate\.mode === 'loading'\n\s*\? wizardLoadingKeyAffordance\n\s*: isOwnerAdmin\n\s*\? \(connectGate\.mode === 'existing' \? wizardExistingKeyAffordance : wizardNoKeyAffordance\)\n\s*: wizardPasteRow/,
    'the derivation is load-, role- AND source-aware: an unresolved read (failed, or a wait past ' +
    'the bound) shows the retryable state, an in-flight read shows the wait state, a usable existing ' +
    'key routes to the reuse path, and only the mint mode mints')
  assert.doesNotMatch(owner, /YOUR_API_KEY/, 'no placeholder key may remain')
  assert.doesNotMatch(owner, /wizardKeyCodeStyle\}>\{harnessKey \|\| '…'\}/,
    'no fake key row may render before a key exists')
  // ⛔ #14907 REVERSES this: the procedure block used to render only once a key
  // existed (`{harnessKey && (<>…`), which hid the setup instructions from every
  // user who did not already have a key in the browser. The spec requires the
  // OPPOSITE — the instructions are never gated — so the pin now asserts that no
  // `harnessKey` gate stands between the reader and the prompt, and that the
  // prompt is rendered with the KEYLESS variant until a key is in hand.
  //
  // #14918 review, second round (measured, not argued): the pin below is not a
  // text match on one spelling, because every text match on one spelling has
  // been defeated in turn. The history is the reason it is shaped this way —
  //   • `doesNotMatch(/\{harnessKey && \(\s*<>\s*<WizardBlock/)` matched ONE
  //     shape; re-gating as `{harnessKey && <WizardBlock step={…}>` passed it.
  //   • `count(/\{harnessKey &&/) === 0` then matched only `&&`; this branch's
  //     own idiom for a key gate is the TERNARY (`main.jsx` `{harnessKey ? (`),
  //     so wrapping the procedure block as `{harnessKey ? ( … ) : null}` kept
  //     the count at 0 and stayed green.
  // Both bypasses were measured on review, and both satisfied the positive body
  // pin below (its regex matches INSIDE a gate). So the positive assertion counts
  // a `harnessKey` EXPRESSION between braces (any spacing, wrapping paren and bang
  // count) via a negative lookahead that excludes the bare `{harnessKey}` value
  // render, and two companion assertions ban the `Boolean(...)` wrapper and the
  // NEGATED form outright.
  //
  // The three that legitimately exist in the owner connect branch are two
  // `codexDesktop` gates (a `title` ternary and a body gate) and one SHARED
  // key-block gate; any FOURTH is a new gate, in
  // whatever spelling, and one of the assertions below reds it — the positive
  // census when the wrapper is a shape it can see, assertion (2)/(3) when it is
  // not (measured: `{Boolean(harnessKey) ? (…) : null}` leaves the census at 3 and
  // reds (2) instead, which is exactly why (2) and (3) exist).
  //
  // ⛔ SHAPE-BLIND is the whole claim, and it took four review cycles to get
  // there. Each earlier form was keyed on a SHAPE and each was measured green
  // while the governed procedure block WAS re-gated, with the entire JS suite
  // green: `/\{harnessKey &&/` (defeated by the TERNARY, this file's own idiom),
  // `/\{harnessKey\s*(?![}])/` (defeated by `{ harnessKey` and
  // `{Boolean(harnessKey)`), then a negation pin written `(?:!!|!)\s*!!?` which
  // requires TWO bangs and so missed `{ !harnessKey && (…)}`. The three patterns
  // below are keyed on "a `harnessKey` EXPRESSION between braces" — allowing
  // whitespace, a wrapping paren and any bang count — which is the property the
  // guarantee is about, not a spelling of it.
  //
  // ── COVERAGE, stated exactly — this is a HEURISTIC net, not a proof ────────
  // Seven review cycles on this one pin each found a spelling the previous version
  // CLAIMED and missed, so the honest formulation: source-text pins over an
  // open-ended language cannot enumerate every gate. What this block covers is
  // listed below, and so is what it does not. The guarantee itself (#14907:
  // instructions always render) is enforced by review and by the e2e walk; the
  // pin is the cheap net underneath.
  //
  // COVERED — a gate whose brace expression BEGINS with the key token, with any
  // interleaving of `(`, `!` and whitespace: `{harnessKey &&`, `{ harnessKey ?`,
  // `{Boolean(harnessKey)`, `{Boolean (harnessKey)`, `{(harnessKey)`,
  // `{!(harnessKey)`, `{!((harnessKey))`, `{!!Boolean(harnessKey)`,
  // `{Boolean(!!harnessKey)`, `{! Boolean(harnessKey)` — every one measured RED at
  // PR #14918 review cycles 3–7.
  //
  // COVERED — ANY new mention of `harnessKey` in this slice, via the token census
  // at the end: a new gate in a shape the patterns cannot express still has to
  // spell the token, so it moves the count and asks for a decision.
  //
  // COVERED — re-use of the three key-derived bindings that PRE-DATE this pin and
  // are declared in this slice, each banned by name in brace position AND behind a
  // `Boolean(…)` wrapper below:
  //   `promptKeyMode`  = `harnessKey ? wizardKeyMode : 'separate'`
  //   `keyRowVisible`  = `harnessKey && …`
  //   `keyDisplayRow`  = `keyRowVisible ? (<div className="key-row">…) : null`
  // They add no `harnessKey` mention, so the census cannot see them — naming them
  // is the only thing that can.
  // ⛔ #14918 review cycle 15: these three carried `main.jsx:<N>` line numbers, which
  // were correct when written (`ef414111d9`) and wrong two commits later — this
  // branch's own later edits moved every one. They are named by BINDING now, and
  // the shape-not-number pin at the end of this file reds a reintroduced number.
  //
  // NOT COVERED (declared, NOT claimed fixed) — anything else that reaches a key:
  //   • OTHER key sources already in scope: `{wizardDurableKey && (…)}`,
  //     `{durableConnect.key && (…)}`, `{welcomeKey && (…)}` are GREEN today.
  //   • a gate that does not BEGIN with a covered token
  //     (`{ready && keyRowVisible && (…)}`). (Note: `{(void 0, harnessKey) && (…)}`
  //     IS caught — by the census, since it still spells the token.)
  //   • a derived boolean declared OUTSIDE this slice, and any future derivation
  //     this list does not name.
  // If another cycle of this shape arrives, fix the NET — or move the guarantee to
  // a runtime assertion — rather than adding an eighth spelling to this list.
  // (1) the positive census: three brace-wrapped `harnessKey` gate expressions, in
  // any spelling it can see — a FOURTH is a new gate and one of the assertions
  // below reds it (this one when the wrapper is a shape it can see, (2)/(3) when
  // it is not). (⛔ This
  // assertion — and the two companions below — was accidentally DELETED in
  // ef414111d9777 while the coverage prose was rewritten; the deletion was caught
  // by review cycle 8, which measured the setup instructions key-gated with the
  // whole 1197-test suite green. It is restored here; the token census alone
  // cannot replace it, because re-using an EXISTING mention in a new gate leaves
  // the count unchanged.)
  assert.equal((owner.match(/\{\s*[(!\s]*harnessKey\s*(?![}])/g) || []).length, 3,
    'exactly three brace-wrapped `harnessKey` gate expressions may exist in the owner ' +
    'connect branch (two codexDesktop gates + one shared key-block gate) — a fourth is a ' +
    'new gate, and #14907 requires the instructions never be key-gated.')
  // (2) the `Boolean(...)` wrapper a brace-keyed count cannot see.
  assert.equal((owner.match(/\{\s*[(!\s]*Boolean\s*\(\s*[(!\s]*harnessKey\s*\)/g) || []).length, 0,
    'no `{Boolean(harnessKey) …}` gate: a wrapper spelling defeats a brace-keyed count')
  // (3) a NEGATED gate — it hides the instructions from exactly the user who HAS a key.
  assert.equal((owner.match(/\{\s*[(!\s]*!+\s*[(!\s]*harnessKey\s*(?![}])/g) || []).length, 0,
    'no NEGATED `harnessKey` gate may stand in the owner connect branch — it would hide ' +
    'the setup instructions from exactly the user who HAS a key')
  for (const [name, why] of [
    ['keyRowVisible', '`harnessKey && …` — gating on it hides the instructions from the keyless user'],
    ['promptKeyMode', '`harnessKey ? … : "separate"` — `=== "included"` is a pure key gate'],
    ['keyDisplayRow', '`keyRowVisible ? (<div className="key-row">…) : null` — truthy iff a key is held'],
  ]) {
    assert.equal((owner.match(new RegExp(`\\{\\s*[(!\\s]*${name}\\s*(?![}])`, 'g')) || []).length, 0,
      `${name} is ${why} — the same defect as \`{harnessKey && (…)}\` (#14907)`)
    assert.equal((owner.match(new RegExp(`\\{\\s*[(!\\s]*Boolean\\s*\\(\\s*[(!\\s]*${name}\\s*\\)`, 'g')) || []).length, 0,
      `${name} behind a Boolean(…) wrapper is the same gate — a bare-brace-only ban is not a ban`)
  }
  assert.equal((owner.match(/harnessKey/g) || []).length, 10,
    'the `harnessKey` token census in the owner connect branch moved — a new mention is ' +
    'a new gate (or a new derivation) in #14907\'s "instructions are never key-gated" ' +
    'region; confirm it is not a gate, then update this count deliberately')
  assert.match(owner, /<WizardBlock step=\{nextBlockStep\(\)\} title=\{procedureTitle\}>\s*\{procedure\}/,
    'the procedure body renders unconditionally inside its block')
  assert.match(owner, /const promptKeyMode = harnessKey \? wizardKeyMode : 'separate'/,
    'with no key the prompt uses the existing KEYLESS variant (SEPARATE_KEY_GUIDANCE, ' +
    '#16016: keep the key out of chat and store it in a password manager)')
  // ⛔ #14918 review cycle 6: pinning the DECLARATION alone let a revert at the
  // two CALL SITES survive. Measured: restoring `wizardKeyMode` at both
  // `wizardPromptText(…)` calls keeps every relevant test green, and
  // `wizardKeyMode` defaults to 'included' (main.jsx) — so the bare `Key: `
  // line this PR exists to remove renders again, with nothing red. The
  // declaration is inert unless the call sites take it, so the pin must reach
  // them: that is where the defect actually renders.
  assert.equal((owner.match(/wizardPromptText\(leaf, \d, harnessKey, promptKeyMode\)/g) || []).length, 2,
    'BOTH prompt call sites must take the derived `promptKeyMode` — a revert to the raw '
    + '`wizardKeyMode` there renders a bare `Key: ` line whenever no key is in hand (#14907)')
  assert.doesNotMatch(owner, /wizardPromptText\(leaf, \d, harnessKey, wizardKeyMode\)/,
    'no prompt call site may take the raw `wizardKeyMode` — it defaults to \'included\', which '
    + 'is the exact defect `promptKeyMode` exists to close (#14907)')
  // ⛔ #14918 review cycle 6: every pin above asserts the CALL SHAPE
  // (`step={nextBlockStep()}`), never the numbers the derivation PRODUCES.
  // Measured: `let blockStep = 1` numbers the rendered blocks 2,3,4,5 and
  // `blockStep += 0` numbers every one of them 1 — both pass every relevant
  // test, because the ordinal is a visible badge and an accessible name
  // (`Step ${step}: ${title}`) that no assertion reads. The seed and the step
  // are the only two ways the sequence can move, so pin those.
  assert.match(owner, /let blockStep = 0\b/,
    'the derived block ordinal must SEED at 0 — a non-zero seed shifts every rendered '
    + 'badge and every `Step N:` accessible name (#14907, the #3218 class)')
  assert.match(owner, /const nextBlockStep = \(\) => \{ blockStep \+= 1; return blockStep \}/,
    'the ordinal must advance by exactly 1 per RENDERED block — `+= 0` numbers every block '
    + '1 and `+= 2` skips every other one (#14907)')
  assert.doesNotMatch(owner, /'Copy the setup prompt'/,
    'no heading may promise a setup prompt that has not been minted yet')
})

test('#2710: a non-402 mint failure is VISIBLE next to the mint CTA', () => {
  // code-review P1: wizardDurableError renders inside wizardPasteRow, which is
  // gated on wizardShowPaste — and only the 402 branch opens it. A 403 /
  // transport / #2326 team-switch failure would have been silent.
  const affordance = slice('const wizardNoKeyAffordance = (', 'if (welcomeMode && authed) {',
                           'wizardNoKeyAffordance')
  assert.match(affordance, /!wizardShowPaste && wizardDurableError &&/,
    'the affordance must render the mint error outside the paste-row gate')
  assert.match(affordance, /role="alert"/, 'the error must be an assertive alert')
  assert.match(affordance, /aria-controls=\{wizardShowPaste \? 'wizard-paste-row' : undefined\}/,
    'the paste disclosure must expose aria-controls')
})

test('#2756/#2912: the Codex Desktop surface hides the key-mode pills AND the separate key row', () => {
  // CODEX_DESKTOP_COMMAND embeds the key by construction, so the
  // "separate" promise cannot be honored there. #2912 keeps the gate as the
  // shared `keyModeToggleable`/`keyRowVisible` derivations (the old per-surface
  // boolean toggle is gone — the surface IS the leaf harness now).
  const owner = ownerBranch()
  // ⛔ #15545 review: this used to PIN the retyped literal, which is what let a
  // harness added to every table in harnesses.js (hermes) fall out of the page
  // with the suite green. The list is DERIVED from `HARNESS_SELF_INSTALL` now —
  // "the leaves the agent installs for you" — so the pin is on the derivation,
  // and the coverage assertion below reds if a self-install leaf resolves no
  // procedure.
  assert.match(owner,
    /const agentDriven2Step = HARNESS_SELF_INSTALL/,
    'the agent-driven leaves are the self-install table, not a list retyped here')
  assert.match(owner,
    /const keyModeToggleable = agentDriven2Step\.includes\(leaf\)/,
    'the mode pills are offered to exactly the agent-driven leaves')
  assert.match(owner,
    /const keyRowVisible = harnessKey && leaf !== 'codexDesktop'[\s\S]{0,90}?wizardKeyMode === 'separate' \|\| !keyModeToggleable/,
    'the separate key row never renders on the key-embedding Desktop surface, and manual surfaces always show it')
  assert.match(owner, /\{keyModeToggleable && \(/, 'the pills render behind that gate')
  assert.match(owner, /aria-pressed=\{wizardKeyMode === 'included'\}/, 'pills expose their state')
  assert.match(owner, /aria-pressed=\{wizardKeyMode === 'separate'\}/, 'pills expose their state')
})

test('#2710/#2912: nothing in the wizard connect step queues the shared create modal', () => {
  const connect = connectStep()
  // This slice deliberately spans the chooser handlers and the header exit
  // handler — QUEUEING is what must be absent; clearing
  // (`setKeyModalOpen(false)`) is the required exit-path safety net.
  assert.doesNotMatch(connect, /setKeyModalOpen\(true\)/,
    'the connect step must not QUEUE the shared modal (it renders only in the dashboard tree)')
  assert.match(connect, /onClick=\{\(\) => setWizardKeyMode\('included'\)\}/,
    'the "included" pill is a pure display-mode toggle')
  assert.match(connect, /onClick=\{\(\) => setWizardKeyMode\('separate'\)\}/,
    'the "separate" pill is a pure display-mode toggle')
})

test('#2710: every wizard exit path clears the shared modal (per-path, not a global count)', () => {
  // Path 1 — wizardComplete (the done step's "Open my dashboard →").
  const complete = slice('async function wizardComplete(', '\n  async function ',
                         'wizardComplete body')
  assert.match(complete, /setKeyModalOpen\(false\)/,
    'wizardComplete must clear keyModalOpen (#2710 stray-modal leak)')
  // Path 2 — the welcome header's "Open my dashboard →" escape. Anchored on the
  // replaceState+setWelcomeMode prefix so an unrelated clear elsewhere cannot
  // satisfy it; the 200-char windows keep the locality while tolerating
  // reformatting. Runs on the COMMENT-STRIPPED source like every other check
  // (cycle-3 finding: a commented-out clear satisfied the raw-text version).
  assert.match(
    stripBlockAndWholeLineComments(mainJsx),
    /window\.history\.replaceState\(\{\}, '', '#\/' \+ tab\)[\s\S]{0,200}?setWelcomeMode\(false\)[\s\S]{0,200}?setKeyModalOpen\(false\)/,
    'the wizard header exit must clear keyModalOpen (#2710 stray-modal leak)',
  )
  // Path 3 — and NOTHING in the wizard may QUEUE it: the only live
  // `setKeyModalOpen(true)` in main.jsx is the API-Keys tab's "+ New key"
  // button (the deleted auto-open effect was the original leak site, which sat
  // ABOVE the connect-step slice).
  const strippedJsx = stripBlockAndWholeLineComments(mainJsx)
  const queued = [...strippedJsx.matchAll(/setKeyModalOpen\(true\)/g)]
  assert.equal(queued.length, 1,
    'exactly ONE setKeyModalOpen(true) call site may exist (the keys-tab + New key button)')
  assert.match(
    strippedJsx.slice(queued[0].index - 200, queued[0].index + 160),
    /\+ New key/,
    'the only queue site must be the keys-tab + New key handler',
  )
})

// ── #2711: mobile key row must shrink/wrap, never push Copy off-screen ──────
test('#2711: every shown-once key row can break/shrink its token', () => {
  const style = slice('const wizardKeyCodeStyle = {', '\n', 'wizardKeyCodeStyle')
  for (const token of ["minWidth: 0", "overflowWrap: 'anywhere'", "wordBreak: 'break-all'"]) {
    assert.ok(style.includes(token),
      `the shared key style must carry ${token} (or the unbreakable tt_ token overflows)`)
  }
  // The connector header literal (`'Authorization: Bearer ' + harnessKey`)
  // was the other shape that had to break — #2865 removed it from the live
  // connect step entirely (no Bearer recipe on a connector surface), so
  // `wizardHeaderCodeStyle` is gone and only the raw-key rows above remain.
  const connect = connectStep()
  // PER ROW: each rendered RAW-key token must be able to break or shrink — the
  // pre-fix agent rows carried NO breaking property and measured 531px at a
  // 390px viewport. #2912 renders the raw key in exactly TWO places: the shared
  // step-1 key row (all harnesses except Codex Desktop) and the build fork's
  // own row.
  const codeEls = [...connect.matchAll(/<code style=\{\{?([^}]*)\}\}?>[\s\S]{0,80}?\{harnessKey/g)]
  assert.equal(codeEls.length, 2,
    'the connect step renders 2 raw-key tokens (shared key row + build-fork row)')
  codeEls.forEach((m, i) => {
    const inline = m[1].trim() === 'wizardKeyCodeStyle' ? style : m[1]
    const breaks = /wordBreak: '(break-all|break-word)'/.test(inline)
      || /overflowWrap: '(anywhere|break-word)'/.test(inline)
    const shrinks = /minWidth: 0/.test(inline)
    assert.ok(breaks || shrinks,
      `key row #${i + 1} must be able to break or shrink its token (got ${JSON.stringify(m[1].trim())})`)
  })
})

// ── #2755: one explicit copy control, no nested interactive ────────────────
test('#2755: WizardPromptCard is a plain region with exactly one copy button', () => {
  // #4880: the end marker was `function wizardPromptText(` — that builder now
  // lives in wizardPrompts.js, so the slice ends at the next component instead.
  // #14907 wave 3: the start marker carries `region` — the per-card
  // discriminator that makes the region name unique under multi-select.
  const card = slice('function WizardPromptCard({ text, label, region, onCopied })',
                     'function WizardBlock(', 'WizardPromptCard')
  assert.doesNotMatch(card, /role="button"/,
    'the container must NOT be an interactive role (nested-interactive WCAG 4.1.2)')
  // #2912: the CARD container is still not a tab stop — the explicit button is
  // the control. The scrollable <pre> carries tabIndex={0} deliberately (WCAG
  // 2.1.1 scrollable-region-focusable), so the trap is scoped to the container.
  assert.match(card, /<div className="wizard-prompt-card">/,
    'the card container carries NO role/tabIndex/handler attributes')
  assert.doesNotMatch(card, /<div onClick=/,
    'the container must not carry the copy handler (drag-select used to fire it)')
  assert.doesNotMatch(card, /onKeyDown=/,
    'no container key handler — the explicit button owns keyboard copy')
  assert.match(card, /<pre className="wizard-prompt-text" tabIndex=\{0\} role="region" aria-label=\{regionLabel\}>/,
    'the scrollable prompt text is a keyboard-reachable region')
  // PR-gate a11y: the region name must be UNIQUE per card — the 2-card
  // surfaces (Pi, Cursor) rendered two landmarks both named "Setup prompt",
  // which axe flags as `landmark-unique` and which makes the pair
  // indistinguishable when navigating by landmark.
  //
  // ⛔ #14907 wave 3 (review cycle 2, P2): `label` ALONE is not unique once
  // multi-select renders one group per ticked harness — `connectLabel` and
  // `verifyLabel` are leaf-independent, so two 2-block harnesses produced two
  // landmarks with the SAME name. The fix is a per-card `region` discriminator
  // (the group's display name); this asserts BOTH halves, so neither the
  // derivation nor the discriminator can be dropped silently.
  assert.match(card, /const regionLabel = \(label \? label\.replace\(\/\^Copy\\s\+\/i, ''\) : 'Setup prompt'\)/,
    'the region name is derived per card (never a hard-coded shared name)')
  assert.match(card, /\+ \(region \? ` for \$\{region\}` : ''\)/,
    'the region name carries the per-CARD discriminator that multi-select requires')
  assert.equal((card.match(/<button/g) || []).length, 1,
    'exactly ONE explicit copy control (the primary bottom button)')
  assert.match(card, /className="wizard-prompt-card"/,
    'the card keeps a stable hook for e2e/units')
  // #2936: the card REPORTS a resolved write (the attribution beacon is driven
  // from that report) — and reports nothing on the refusal branch, so a copy
  // the user could not paste is never counted.
  assert.match(card, /if \(onCopied\) onCopied\(\)/,
    'the card must report a resolved copy to its surface')
  const refusalBranch = card.slice(card.indexOf('if (!(await copyText(text)))'),
                                   card.indexOf('setCopyFailed(false)'))
  assert.doesNotMatch(refusalBranch, /onCopied/,
    'a refused write must not report a copy')
})

// ── #2936: the copy-attribution beacon reached the SHIPPED wizard ──────────
// The defect: `wizardCopy` (the only site that ever beaconed) is called solely
// from the `LEGACY_WIZARD_ARCHIVED` render, whose flag is a hard `false` — so
// every shipped copy button recorded nothing. The live cards report through
// `onCopied`; these pins are the POPULATION (a 6th card that forgets it, or one
// that calls `api()` directly and bypasses the server-vocabulary mapping, is a
// red rather than a silently unattributed copy).
function wizardPromptCardElements(src) {
  const out = []
  let i = src.indexOf('<WizardPromptCard')
  while (i !== -1) {
    // Walk to the element's `/>`, skipping brace expressions: the `>` of an
    // arrow inside `{…}` must not end the element early.
    let depth = 0
    let j = i
    for (; j < src.length; j++) {
      const c = src[j]
      if (c === '{') depth++
      else if (c === '}') depth--
      else if (c === '>' && depth === 0) break
    }
    out.push(src.slice(i, j + 1))
    i = src.indexOf('<WizardPromptCard', j)
  }
  return out
}

test('#2936: every shipped WizardPromptCard reports its copy through the one beacon emitter', () => {
  // #3232: Claude Code and Codex moved to the two-block handshake, which removed
  // the single-prompt arm from the Codex-Desktop-only branch — so the connect
  // step renders FOUR cards (the two config-writing blocks, the Codex Desktop
  // TOML block, and the Claude connector leaves' workflows block). #9660 added
  // the ChatGPT surface's first-job card, so five are PER-HARNESS copies.
  //
  // ⛔ #14907 wave 3 adds TWO cards that are deliberately NOT per-harness, and
  // this census is where that distinction has to be visible rather than a count
  // bump: the end page's `DECIDE_PROMPT` block and the advance warning's
  // `HARNESS_DIAGNOSTIC_PROMPT` block. Neither names a harness (DECISION 13: the
  // diagnostic prompt is harness-AGNOSTIC; DECISION 12: the end page names no
  // harness at all), so neither has a `(harness, section)` pair to beacon — the
  // beacon's whole vocabulary is per-harness attribution (#2936/#3700), and a
  // copy that must not name a harness must not invent one to attribute it to.
  const cards = wizardPromptCardElements(mainJsx)
  const attributed = cards.filter((card) => card.includes('onCopied='))
  assert.equal(attributed.length, 5,
    `exactly the 5 per-harness cards report their copy — found ${attributed.length}; a per-harness `
    + 'card that lost its onCopied copies without attribution (#2936)')
  // The unattributed ones are pinned POSITIVELY by the CONSTANT they render, not
  // by a count: a per-harness card silently losing its beacon cannot hide among
  // them, and the list is an allow-list of the harness-AGNOSTIC prompts.
  const unattributed = cards.filter((card) => !card.includes('onCopied='))
  const AGNOSTIC = ['activeDecide.text', 'HARNESS_DIAGNOSTIC_PROMPT']
  for (const card of unattributed) {
    const ident = (card.match(/text=\{([\w.]+)\}/) || [])[1]
    assert.ok(AGNOSTIC.includes(ident),
      `an unattributed prompt card may only be a harness-agnostic one (${AGNOSTIC.join('/')}), got ${ident}: ${card}`)
  }
  const sections = new Set()
  for (const card of attributed) {
    // #14907 wave 3: a card belongs to a GROUP, so its beacon names that group's
    // leaf (never the page's primary pick — that is the "one harness inferred
    // from another" defect).
    const m = card.match(/onCopied=\{\(\) => wizardBeacon\((leaf), '([a-z]+)'\)\}/)
    assert.ok(m, `every per-harness card must report its copy through wizardBeacon: ${card}`)
    sections.add(m[2])
  }
  // The section vocabulary the client actually uses — a new one has to be a
  // deliberate member of the server's enum (pinned against it in
  // tests/test_onboarding_endpoints.py::test_cross_surface_harness_vocab_contract).
  assert.deepEqual([...sections].sort(), ['both', 'config', 'prompt'])
  // Exactly ONE emitter: a card that PATCHes the endpoint itself would skip the
  // leaf→analytics mapping. (The archived render's wizardCopy goes through the
  // same function — pinned by copyFailHonestExec.test.js.)
  assert.equal((mainJsx.match(/method: 'PATCH', useSession: true,\n\s*body: JSON\.stringify\(\{ harness: attributed, section \}\)/g) || []).length, 1,
    'the beacon request shape must have exactly one home (wizardBeacon)')
})

// ── #2912: the two-level harness chooser replaces the flat tab row ──────────
test('#2912: the connect step renders a family→surface chooser wired to the leaf harness', () => {
  const connect = connectStep()
  const owner = ownerBranch()
  assert.match(connect, /HARNESS_FAMILIES\.map\(/, 'families come from the shared vocabulary')
  assert.match(connect, /aria-label="Harness"/, 'the family row is a labelled group')
  assert.match(connect, /className=\{'harness-family' \+ \(activeFamily && activeFamily\.id === f\.id \? ' active' : ''\)\}/,
    'families render as the top level (and NONE is active before a pick)')
  // level 2 only when the family HAS surfaces (Cursor/Pi stay single-choice)
  assert.match(connect, /\{activeFamily && surfaces\.length > 0 && \(/, 'the surface row is conditional')
  assert.match(connect, /aria-label=\{`\$\{activeFamily\.name\} surface`\}/,
    'the surface row is labelled per family')
  // #14907 wave 3 (DECISION 13) + #15970: the picker is a CHECKLIST. A family click
  // still only REVEALS its surfaces (a multi-surface family selects nothing), and a
  // single-surface family's click TOGGLES that leaf.
  // ⛔ WHAT IS ASSERTED IS SEMANTICS, NOT SPELLING (review P2s #15970, mutation-checked
  // in round 3 AND round 4): the handler must delegate to `nextWizardFamilyOpen`, and the
  // value it hands over must be THIS FAMILY's ticked-leaf count. ⛔ The argument itself is
  // what gets pinned, not the mere PRESENCE of `picked.length > 0` somewhere nearby — the
  // first attempt matched a 900-char window around the call, which the `aria-pressed` and
  // `data-picked` attributes on the same button satisfy on their own, so every wrong
  // argument (`picked.length === 0`, `false`, `true`) stayed GREEN and re-broke #15970
  // invisibly. Spelling stays free: a hoisted `const wasPicked = picked.length > 0` (at
  // component or handler scope) is accepted, because a better implementation of the same
  // behaviour must not redden this. The decision TABLE is covered in harnesses.test.js.
  const delegateAt = connect.indexOf('nextWizardFamilyOpen(prev, f,')
  assert.ok(delegateAt > 0, 'the family row delegates its open-state decision to nextWizardFamilyOpen (#14907/#15970)')
  const openStateArg = (connect.slice(delegateAt, delegateAt + 200)
    .match(/^nextWizardFamilyOpen\(prev, f, (.+?)\)/)?.[1]) || ''
  // ⛔ THE SCOPE MATTERS: `picked` only exists inside the family `.map` body, so a
  // hoisted local must be declared AFTER `picked` and before the click handler. Testing
  // the declaration against the whole file accepted a COMPONENT-scope
  // `const wasPicked = picked.length > 0`, where `picked` is not in scope at all — a
  // guaranteed ReferenceError on the first family click, green everywhere (review P2
  // #15970, round 5, mutation-verified).
  const pickedDeclAt = connect.indexOf('const picked = leaves.filter(')
  const hoistedAt = connect.indexOf(`const ${openStateArg} = picked.length > 0`)
  assert.ok(
    openStateArg === 'picked.length > 0'
      || (pickedDeclAt > 0 && hoistedAt > pickedDeclAt && hoistedAt < delegateAt),
    `the open-state decision must be fed THIS family's own ticked-leaf count, not \`${openStateArg}\` (#15970):
`
      + 'the global pick list is the wrong input — ticking Pi while Claude is ticked would stop opening Pi — '
      + 'and a hoisted local must sit inside the family .map body, after `picked` is declared',
  )
  // ⛔ EXACTLY ONE WRITER: the handler may set the open state once, through the
  // delegating call. A second `setWizardFamilyOpen(f.id)` appended after it is a
  // last-writer-wins REVERT of #15970 that every other assertion here survives (review P2
  // #15970, round 5, mutation-verified).
  const clickAt = connect.lastIndexOf('onClick={() => {', delegateAt)
  const handlerBody = connect.slice(clickAt, connect.indexOf('}}', delegateAt) + 2)
  assert.equal((handlerBody.match(/setWizardFamilyOpen\(/g) || []).length, 1,
    'the family click sets the open state EXACTLY once, through the delegating call (#15970)')
  assert.match(handlerBody, /setWizardFamilyOpen\(\(prev\) => nextWizardFamilyOpen\(prev, f, /,
    'that single write is the delegated call (#15970)')
  // ⛔ THE STEP'S WHOLE WRITE SET, not just this handler: the open state has exactly TWO
  // legitimate writers in the connect step — the family-click delegate above and the
  // surface row's `setWizardFamilyOpen(activeFamily.id)` — and NEITHER of them may live
  // inside `toggleWizardHarness`. Both halves are needed because either one alone was
  // evadable: a write inside a helper the handler calls is invisible to the handler-body
  // scope, and a third writer elsewhere in the step (an `onPointerDown` on the same
  // button re-steals the state before the click, so the delegate's `prev` is already
  // `f.id`) is invisible to a handler-scoped count. (Review P2s #15970, round 5 and
  // round 6, both mutation-verified.)
  const toggleAt = mainJsx.indexOf('function toggleWizardHarness(leaf) {')
  assert.ok(toggleAt > 0, 'toggleWizardHarness is declared (the leaf tick/un-tick helper)')
  const toggleBody = mainJsx.slice(toggleAt, mainJsx.indexOf('\n  }', toggleAt) + 4)
  assert.doesNotMatch(toggleBody, /setWizardFamilyOpen\(/,
    'ticking a leaf must not write the open state — a helper-side write silently reverts #15970')
  assert.equal((connect.match(/setWizardFamilyOpen\(/g) || []).length, 2,
    'the connect step has exactly TWO open-state writers: the family-click delegate and the surface row')
  assert.match(connect, /onClick=\{\(\) => \{ setWizardFamilyOpen\(activeFamily\.id\); toggleWizardHarness\(sf\.id\)/,
    'the second writer is the surface row (#2912)')
  const familyClick = handlerBody
  const familyTicks = familyClick.match(/toggleWizardHarness\(/g) || []
  assert.equal(familyTicks.length, 1,
    'the family row may tick a leaf ONLY through the single-surface guard, never for a multi-surface family (#14907)')
  assert.match(familyClick, /if \(f\.surfaces\.length === 0\) toggleWizardHarness\(f\.id\)/,
    'a family click toggles only a single-surface family (#14907)')
  assert.match(connect, /onClick=\{\(\) => \{ setWizardFamilyOpen\(activeFamily\.id\); toggleWizardHarness\(sf\.id\)/,
    'a surface click toggles the leaf')
  // the checkmark: present only from per-harness evidence, in BOTH rows
  assert.equal((connect.match(/\{seen && <span className="harness-check" aria-hidden="true">/g) || []).length, 2,
    'the family row and the surface row each render the evidence checkmark')
  // ⛔ code-review P1/P2: the tick is aria-hidden and the strip states the fact only
  // for TICKED leaves, so the tick needs a text alternative — but ⛔ NOT text inside
  // the button: anything there joins the accessible NAME, which renamed the control
  // "Claude — connected" and broke four Playwright journeys that locate it by
  // `name="Claude", exact=True` (measured: 4 failed, 49 passed on a real preview).
  // ⛔ AND THE LOCATION IS THE ASSERTION, not the existence: a mutation that moved
  // the sr-only node back inside the button left every assertion below green (found
  // in review), because presence and placement are two different facts. So the
  // described-by node's offset is compared against the opening tag of the button it
  // describes — a sibling precedes it.
  const describedBy = connect.match(/aria-describedby=\{seen \? `harness-seen-(?:family|surface)-\$\{[^}]+\}` : undefined\}/g) || []
  assert.equal(describedBy.length, 2,
    'both evidence ticks must describe themselves through aria-describedby — a decorative '
    + 'checkmark with no text is invisible to assistive tech')
  for (const [idPattern, className] of [
    [/<span className="sr-only" id=\{`harness-seen-family-/, "'harness-family'"],
    [/<span className="sr-only" id=\{`harness-seen-surface-/, "'harness-surface'"],
  ]) {
    const companion = connect.search(idPattern)
    assert.notEqual(companion, -1, `the ${className} row's aria-describedby target must exist`)
    // the opening tag of the row that FOLLOWS it, and the end of that tag
    const buttonAt = connect.indexOf(`className={'${className.slice(1, -1)}'`, companion)
    assert.notEqual(buttonAt, -1, `${className}: the row's className moved — re-derive this pin`)
    const buttonOpen = connect.lastIndexOf('<button', buttonAt)
    const buttonClose = connect.indexOf('>', buttonAt)
    assert.ok(buttonOpen > companion,
      `${className}: the text alternative must be a SIBLING BEFORE the button, not its child — '
      + 'text inside the button joins the accessible NAME (this is the regression that renamed '
      + 'the control "Claude — connected" and failed four e2e journeys)`)
    assert.ok(buttonClose > buttonAt, `${className}: the button tag does not close — re-derive this pin`)
  }
  assert.doesNotMatch(connect, /<span className="sr-only" aria-hidden/,
    'the companion must NOT be aria-hidden — that restores the defect it exists to fix')
  assert.equal((connect.match(/harnessConnectionEvidence\(onboarding, (id|sf\.id)\)/g) || []).length, 2,
    'and each derives it from the per-harness evidence for its own leaves — never from another harness')
  // #14907: NOTHING is selected on load — the old `|| HARNESS_FAMILIES[0]`
  // fallback is what visually selected Claude before the user clicked anything.
  assert.match(connect, /const activeFamily = familyById\(wizardFamilyOpen\) \|\| harnessFamilyOf\(wizardHarness\)/,
    'the open family wins, falling back to the family of an existing pick (the resume path)')
  assert.doesNotMatch(connect, /\|\| HARNESS_FAMILIES\[0\]/,
    'no default family may be assumed before a click')
  // test-review P2: the surface row's premise is the DERIVATION — asserting only
  // `surfaces.length > 0` passed even when `surfaces` fell back to the Claude
  // list for Cursor/Pi (highlighting Cursor while setting a Claude leaf).
  assert.match(connect, /const surfaces = activeFamily \? activeFamily\.surfaces : \[\]/,
    'surfaces come from the active family (no fallback list)')
  // test-review P2: scope the heading assertion to the WizardBlock DEFINITION —
  // matching the whole file was satisfied by the definition itself even if
  // nothing rendered.
  assert.match(mainJsx, /function WizardBlock\(\{ step, title, children \}\)[\s\S]{0,320}?<h2 className="wizard-block-title"/,
    'WizardBlock renders its title as <h2> (h1 → h2 order, no skipped level)')
  // PR-gate UX: the Codex Desktop leaf is a SINGLE numbered block — its key
  // lives inside the config block, so an empty "1 Get your API key" promised an
  // action that does not exist on that surface.
  assert.match(connect, /\) : leaf === 'codexDesktop' \? \(\s*<WizardBlock step=\{nextBlockStep\(\)\} title=\{harnessKey \? procedureTitle : 'Get your API key'\}>/,
    'the key-embedding Desktop surface renders ONE block, not an empty step 1')
  // #3232: the four config-writing leaves (Claude Code, Codex, Cursor, Pi) all
  // render the two-block handshake; Codex Desktop is the ONE leaf that keeps the
  // single-block procedure (a human TOML paste with no agent-facing verify).
  assert.match(owner, /const agentDriven2Step = HARNESS_SELF_INSTALL/,
    'every config-writing leaf renders the two-block procedure, derived from the table')
  // ⛔ #15545 review: the derivation is only worth having if it COVERS. Assert the
  // source's own invariant — every leaf in the self-install table is a leaf the
  // two-step arm handles — so a harness can never again be in the tables and out
  // of this page: hermes was, and rendered a numbered heading with nothing under
  // it, unreachable from the prompt the same change wrote.
  assert.ok(HARNESS_SELF_INSTALL.length >= 5,
    'the derived list must be non-trivial (a shrunk table would pass a vacuous check)')
  assert.ok(HARNESS_SELF_INSTALL.includes('hermes'),
    'hermes is a config-writing harness: it must take the two-block handshake, not '
    + 'fall through to the keyed arm where `procedure` is null and the numbered step '
    + 'heading renders with nothing under it (#15545 review)')
  assert.match(owner, /\} else if \(leaf === 'codexDesktop'\) \{/,
    'Codex Desktop is the one leaf that keeps the single-block procedure')
  // the derivation is now an identity — the old parallel boolean is gone.
  // ⛔ #14907 wave 3 (code-review P2): the single-harness alias
  // (`const wizardConnectHarness = wizardHarness`) is DELETED — each ticked
  // harness renders its own group, so nothing reads a page-level leaf name. The
  // invariant this pinned ("the leaf is the leaf, no second surface state") is
  // unchanged; its subject moved to the parameter the groups are rendered with.
  assert.match(mainJsx, /function renderHarnessGroup\(leaf\)\s*\{/,
    'the leaf is renderHarnessGroup\'s parameter (no second surface state)')
  assert.doesNotMatch(stripComments(mainJsx), /const wizardConnectHarness = /,
    'the page-level harness alias must stay deleted — a second name for the leaf is how a '
    + 'second surface state comes back')
  assert.doesNotMatch(stripBlockAndWholeLineComments(mainJsx), /wizardCodexDesktop/,
    'the parallel Codex Desktop boolean state must be gone')
  // every codexDesktop payload still renders
  assert.match(owner, /\{HARNESS_INTRO\.codexDesktop\}/,
    'HARNESS_INTRO.codexDesktop (~/.codex/config.toml) is rendered')
  assert.match(owner, /CODEX_DESKTOP_COMMAND\(harnessKey\)/,
    'CODEX_DESKTOP_COMMAND (the config.toml block) is rendered')
  assert.match(owner, /label=\{HARNESS_COPY_LABEL\.codexDesktop\}/,
    'HARNESS_COPY_LABEL.codexDesktop labels the copy control')
})

// #14907 review finding 2 (HIGH): the branch's HEADLINE behaviour — "no harness is
// pre-selected, so the page does not render at once" — had no pin that could fail.
// Three separate reverts of it left every suite green: the initializer back to
// `'claude'`, the advance button's `|| !wizardHarness` gate dropped, and the
// `{wizardHarness && (…)}` wrapper (everything below the picker) removed. The
// chooser pins above all survive those reverts because they assert the CLICK
// handlers, which behave identically with a default still in place. These four
// assertions are the ones the mutants redden.
test('#14907: nothing is picked on load, and nothing renders below the picker until it is', () => {
  // `ownerBranch()` returns a slice run through `stripBlockAndWholeLineComments`,
  // which (this file's header, :41-45) leaves INLINE/trailing `//` in place — so a
  // pin read from it could be defeated by a decoy comment on the same line, or
  // false-reddened by a comment that merely mentions the banned text. The
  // quote-aware `stripComments` closes both, and is applied to the whole slice.
  //
  // ACCEPTED SEAM (documented, not fixed): `stripComments` treats `//` after a `:`
  // as NOT a comment — the bare-URL guard, whose over-permit testSupport.js:55-64
  // states and defers to #3102. A decoy that ABUTS a colon therefore survives
  // stripping, e.g. `<p>Setup:// decoy disabled={a || !b}</p>`. That is strictly
  // weaker than the plain `//` decoy this pin replaced: the text RENDERS, so a
  // screen or the e2e suite shows it. Measured at PR #14918 cycle 3.
  const owner = stripComments(ownerBranch())
  // Strip comments on BOTH assertions below. The file's own header (:41-42) records
  // this exact defect class: `stripBlockAndWholeLineComments` is not quote-aware and
  // leaves INLINE/trailing `//` in place, so a decoy comment carrying the pinned
  // text satisfied a `match` and a trailing comment merely MENTIONING the banned
  // call reddened a `doesNotMatch` on correct code. Measured both ways in review
  // cycle 1 of PR #14918; the shared quote-aware stripper closes both.
  const src = stripComments(mainJsx)
  // The initializer. A mount effect that re-seats a leaf is the same defect
  // wearing a different hat (it is how the old 'pi' re-seat worked), so it is
  // banned by name too.
  assert.match(src, /const \[wizardHarnesses, setWizardHarnesses\] = React\.useState\(\[\]\)/,
    'the harness state starts EMPTY — a default leaf is what rendered the whole page at once')
  assert.doesNotMatch(src, /setWizardHarness\('pi'\)/,
    "the deleted mount effect forced a leaf (setWizardHarness('pi')); it must not come back")
  // The wrapper: every per-harness surface (the numbered blocks) sits inside a
  // `wizardHarness &&` guard, so on load the picker is the whole page. (The
  // fragment records #14907's block-4 fix: the recording block renders as a
  // SIBLING of the arm chain, so the wrapper must enclose both.)
  // #14907 wave 3: the wrapper is now the GROUP MAP — nothing below the picker
  // renders while the selection is empty, because the map produces no group. The
  // per-harness blocks themselves live in `renderHarnessGroup(leaf)`, one call per
  // ticked harness, in tick order.
  assert.match(owner, /\{wizardHarnesses\.map\(\(leaf\) => \(\s*<div className="harness-connect-group" key=\{leaf\}>/,
    'the per-harness blocks render one GROUP per ticked leaf, and none at all when nothing is ticked')
  assert.match(owner, /\{renderHarnessGroup\(leaf\)\}/, 'each group renders the blocks for ITS leaf')
  assert.match(src, /\{wizardHarnesses\.length > 1 && \(\s*<p className="harness-group-title">\{harnessDisplayName\(leaf\)\}<\/p>/,
    'and a group is NAMED only when more than one is ticked')
  // The advance gate: picking is what enables Continue.
  assert.match(owner, /disabled=\{wizardConnectBusy \|\| !wizardHarness\}/,
    'the advance button is disabled until a harness is picked (the picker is not decoration)')
  // ⛔ #14907 review cycle 2 (P1): the spec's page-3 bullet is "No 'Skip for now'"
  // and the PR body claims it removed, but NOTHING asserted the absence — mutant
  // M6 re-inserted exactly the deleted control after the advance button and every
  // suite stayed green (including e2e: the shared walk takes the advance when it
  // exists and never looks for a skip). Scoped to THIS nav row on purpose: the
  // build-fork and mint-cap arms keep a skip (they have no advance button), and
  // the archived rollback render below carries its own.
  // ⛔ review cycle 3: slicing from the ADVANCE BUTTON missed a skip inserted as
  // the row's FIRST child (it sits before that attribute), and the old row-marker
  // guard was inert — `indexOf('wizard-nav-actions')` was -1 relative to the
  // slice, so `indexOf('</div>', -1)` clamped to 0 and `navEnd > 0` passed while
  // never resolving the marker it named. Slice from the ROW'S OPENING TAG.
  const advanceIdx = owner.indexOf('disabled={wizardConnectBusy || !wizardHarness}')
  assert.ok(advanceIdx > -1, 'the picker arm keeps its advance button')
  // ⛔ review cycle 4: ending the slice at the ACTIONS ROW left a resurrected
  // skip free to sit as the row's SIBLING (still inside `wizard-nav`) and render
  // on page 3 with every suite green. Slice the whole `wizard-nav` BLOCK of the
  // picker branch instead — it starts above the actions row and runs to the end
  // of `owner` (which `ownerBranch()` bounds at the mint-cap arm, so the arms
  // that legitimately keep a skip are outside it by construction; the only
  // other `Skip for now` inside is in a block comment `stripComments` removes).
  const navStart = owner.lastIndexOf('<div className="wizard-nav">', advanceIdx)
  assert.ok(navStart > -1 && advanceIdx > navStart,
    'the advance button sits in the picker arm\'s wizard-nav block')
  const pickerNav = owner.slice(navStart)
  assert.match(pickerNav, /wizard-nav-actions/, 'the slice reaches the actions row')
  assert.doesNotMatch(pickerNav, /Skip for now/,
    "the picker arm's nav row must offer NO skip — the advance is its only forward " +
    'control (the build-fork and mint-cap arms are the recorded exception)')
})

// #14907 review finding 3 (HIGH): the wizard-only exclusions were pinned at the
// HELPER (`orderedTiles(...)` called directly in the test), so deleting the
// `exclude:` ARGUMENT at the call site — the actual user-visible fix — left the
// suite green. The grid call site and the sessions-panel guard are pinned here,
// at the place the product reads them.
test('#14907: the wizard mount excludes the recording tile and the sessions panel AT THE CALL SITE', () => {
  const src = stripComments(mainJsx)
  // `MemorySources` is one component mounted on both surfaces, so the exclusion
  // is the call site's argument — not a helper capability.
  // #14918 review cycle 4: the list is now derived ONCE (`gridExclude`) and
  // handed to BOTH groups, because the coming-soon group the mount actually
  // renders is built separately from `orderedTiles`. Pin the list AND both uses.
  assert.match(src,
    /const gridExclude = surface === DEMAND_SURFACE_WIZARD \? \['agent_sessions'\] : \[\]/,
    'the wizard mount derives the exclusion at the CALL SITE')
  assert.match(src, /orderedTiles\(order, \{ exclude: gridExclude \}\)/,
    'the SHIPPED arm reads it')
  assert.match(src, /visibleComingSoon\(\{ expanded: comingSoonExpanded, exclude: gridExclude \}\)/,
    'and the COMING-SOON arm — the one that actually renders — reads the SAME list')
  // The panel half: sessions toggle, extract switch and HarnessStatusCard are
  // SETTINGS ONLY. A component unit test cannot prove reachability.
  assert.match(src, /\{surface !== DEMAND_SURFACE_WIZARD && \(<>\s*\n\s*<div className="toggle-row integration-panel" id="integration-panel-sessions"/,
    'the sessions panel is SETTINGS ONLY (guarded at the render site)')
})

// #2912 (review cycle 4 P1): a member of a build-fork org reaches the connect
// step too (role-agnostic Setup button / re-entry card / Settings), and their
// body reads "Only owners and admins can create API keys." The lede must never
// promise them a key — so the role/cap check has to run BEFORE the build fork.
test('#2912: the step-2 lede asks what each branch actually does', () => {
  const src = stripBlockAndWholeLineComments(mainJsx)
  const i = src.indexOf('if (wizardStep === 2) {')
  assert.ok(i > -1, 'the step-2 lede fork exists')
  const lede = src.slice(i, i + 2200)
  const hasKeyBuild = lede.indexOf('Copy your key and call the Tortoise SDK from your app.')
  const memberSelf = lede.indexOf('Paste an API key to connect your agent.')
  const memberBuild = lede.indexOf('Ask an owner or admin for an API key, then call the Tortoise SDK.')
  const cappedBuild = lede.indexOf('Free a key slot in the API Keys tab, then call the Tortoise SDK.')
  const ownerBuild = lede.indexOf('Create an API key and call the Tortoise SDK from your app.')
  assert.ok(hasKeyBuild > -1, 'a build-fork user who already has a key is told to copy it')
  assert.ok(memberSelf > -1, 'the member/capped SELF branch says what the step asks')
  assert.ok(memberBuild > -1, 'the member BUILD branch does not promise a paste it cannot offer')
  assert.ok(cappedBuild > -1, 'the capped OWNER on the build fork is not told to ask an owner')
  assert.ok(ownerBuild > -1, 'the owner + build-fork branch exists')
  // the check ORDER, all three relations (a swapped pair stayed green before):
  // key state first (the body already shows the key), then the role check (a
  // member cannot mint), then the cap check (capNotice is set only by an
  // owner/admin mint), then the owner build-fork line.
  assert.ok(hasKeyBuild < memberBuild,
    'the already-has-a-key arm must precede the role arm')
  assert.ok(memberBuild < cappedBuild,
    'the ROLE arm must precede the CAP arm — a demoted user with a stale capNotice must not get the capped-owner copy')
  assert.ok(cappedBuild < ownerBuild,
    'the cap arm must precede the owner build-fork line')
  // #2940: the cap arm must be reachable from the wizard's OWN cap signal, not
  // `capNotice` alone. The 402 mint handler sets `wizardDurableCapped` and never
  // sets `capNotice`, so keying this arm on `capNotice` alone skipped it on the
  // reachable build-fork cap path — the owner build-fork line below then
  // rendered "Create an API key…" directly above the body's `role="alert"`
  // reporting that the cap was reached, and the paste disclosure the 402
  // handler opens had its remedy copy (the `Free a key slot…` arm) unreachable.
  // #2940 — the full rationale is on the cap arm's comment in main.jsx. The arm
  // must be key-guarded in BOTH halves (neither signal is cleared by a
  // successful paste), must suppress rather than fall through to the chooser
  // line, and is only safe because the build-fork key arm claims that state
  // FIRST.
  assert.match(lede, /if \(\(capNotice \|\| wizardDurableCapped\) && !harnessKey\) \{/,
    "the cap arm must fire on the wizard's own cap signal too — and must be key-guarded in both halves, or the header contradicts the body both before a key exists and after it is pasted")
  assert.match(lede, /if \(capNotice && harnessKey\) return null/,
    'the capped lede must be suppressed once a key is in hand, not replaced by the chooser line')
  // the suppression is only safe AFTER the build-fork key arm: the build-fork
  // body renders no cap notice, so hoisting it would blank that lede.
  assert.ok(hasKeyBuild < lede.indexOf('if (capNotice && harnessKey) return null'),
    'the suppression must sit after the build-fork key arm, or the build-fork body — which carries no cap notice — loses its lede')
  // and the signal must be raised INSIDE the mint handler, or the arm is dead
  // code: deleting the writer left the whole suite green.
  assert.match(slice('async function wizardMintDurableKey(', '\n  async function ', 'mint handler'),
    /if \(e\?\.status === 402\) \{\s*setWizardDurableCapped\(true\)/,
    'the mint 402 must raise the cap signal this lede reads — the arm is dead without its writer (#2940)')
  assert.doesNotMatch(lede, /Connect Tortoise to your Organization\./,
    'the string #2912 reported as vague must not come back')
})

// #2912 (test-review P2): the eyebrow is the ONLY place the org name appears in
// the header now, so its gate must be pinned. Rendering it unconditionally
// would print an org name for a teamless first-timer (and the "X is set up"
// claim the redesign removed). The e2e that asserts the eyebrow runs on the
// post-provision path, where the gate is true either way.
test('#2912: the org eyebrow renders only when an org exists AND its name is known', () => {
  const head = slice('<div className="welcome-head">', '<span className="sr-only" role="status"',
                     'welcome head')
  assert.match(head, /\{welcomeHasOrg && shownOrgName && \(\s*<p className="welcome-eyebrow">\{shownOrgName\}<\/p>/,
    'the eyebrow is gated on welcomeHasOrg && shownOrgName')
  assert.match(head, /<h1 className="welcome-title"[^>]*>\s*\{wizardStageLabel\(/,
    'the stage label is the h1 (the eyebrow is not the headline)')
  // #3428 (lane B3, review cycle 1 P1-1): the step-3 lede is suppressed on the
  // SAME derived flag the <h1> uses. Keying it on `effectivelyPaused` left the
  // direct Continue path (`wizardPaused` false) rendering "Your agent takes over
  // from here." beneath a "Not connected yet" heading — the #2364/#2912
  // heading-vs-body contradiction, reassembled.
  // #3725: both null arms (and the build-fork suppression) are now the pure
  // `wizardStepSub` helper, so this pin is a CALL-SHAPE backstop only — the
  // behaviour is executed in wizardFlow.test.js. The head must still derive the
  // lede from the same `serverHarnessConnected` flag (never `effectivelyPaused`).
  assert.match(head, /wizardStepSub\(wizardStep, \{ hasOrg: welcomeHasOrg, connected: serverHarnessConnected, buildFork: isBuildFork \}\)/,
    'the head lede goes through wizardStepSub on the same derived flags as the <h1>')
  assert.match(head, /if \(headSub === null\) return null/,
    'a null lede suppresses the <p class="welcome-lede"> entirely')
  assert.doesNotMatch(head, /wizardStep === 4 && effectivelyPaused\) return null/,
    'the lede guard must not key on the local paused flag alone')
})

// #2912 (PR-gate delta review): three follow-ups that a code-shape assertion
// can pin cheaply. Each one was a real regression/finding in this commit.
test('#2912: the Codex Desktop block keeps the "shown once" advisory', () => {
  const src = stripBlockAndWholeLineComments(mainJsx)
  // Anchor must match main.jsx's ACTUAL branch shape. The pre-rebase branch
  // pinned "{wizardConnectHarness === 'codexDesktop' ? (" — that string does
  // not occur in main.jsx (grep -c = 0), so indexOf returned -1 and this
  // assertion would fail. main.jsx spells the Desktop arm as an else-arm of
  // the harness ternary: ") : wizardConnectHarness === 'codexDesktop' ? (".
  // #14907 wave 3: the arm now keys on the GROUP's leaf, not the page's pick.
  const i = src.indexOf(") : leaf === 'codexDesktop' ? (")
  assert.ok(i > -1, 'the single-block Desktop branch exists')
  // review cycle 2 (P2-3): assert the end index before slicing — the file's own
  // contract is that a lost marker fails loudly instead of silently widening.
  const desktopEnd = src.indexOf(') : (', i)
  assert.notEqual(desktopEnd, -1,
    'the Desktop arm end marker (") : (") must exist — refusing a slice to EOF')
  const desktop = src.slice(i, desktopEnd)
  // the merged block dropped the only unrecoverable-key cue on this surface
  // (HARNESS_INTRO.codexDesktop / CODEX_DESKTOP_COMMAND never say it)
  // #4880: the advisory is now DATA in wizardPrompts.js (it was the last live
  // caption no invariant could observe), so assert it is the rendered string
  // the JSX interpolates rather than a literal in the source text.
  assert.match(desktop, /\{WIZARD_CAPTIONS\.keyPrivate\}/,
    'the Desktop surface must still say the key is private')
  assert.match(WIZARD_CAPTIONS.keyPrivate, /keep it private/,
    'the key-private advisory must still say the key is private')
  // #3218: this surface has no key ROW, so the shared visibility + recovery
  // note must render here too (the caption alone says neither).
  assert.match(desktop, /<p className="wizard-note">\{KEY_VISIBILITY_NOTE\}<\/p>/,
    'the Desktop surface renders the shared key-visibility note')
})

test('#2912: the step announcement re-renders when the paused state is resolved', () => {
  // the step-3 landing refresh can flip serverHarnessConnected (and therefore
  // effectivelyPaused) without changing wizardStep — without these deps the
  // announcement kept saying "Setup paused…" while the <h1> already said
  // "You're all set". #3428/#2937 (lane B3): serverHarnessConnected is now a
  // dep in its own right, because effectivelyPaused only tracks the projection
  // while wizardPaused is true — a non-skipping user's late connection would
  // otherwise leave the announcement (and the <h1>) disagreeing.
  //
  // #3728: this assertion used to freeze the WHOLE deps list as a literal
  // regex — and that is how the omission of `welcomeHasOrg` (a label input,
  // so a dep its re-run depends on) survived review: the frozen list WAS the
  // buggy set, and a MISSING dep cannot fail a whole-list pin. It now checks
  // membership of the label inputs instead, so ADDING a dep stays green while
  // dropping one that decides the announced stage does not. (The derived
  // version of this check — the dep set read out of the label call itself —
  // lives in wizardRenderedEnds.test.js, #3728.)
  const src = stripBlockAndWholeLineComments(mainJsx)
  const call = src.indexOf('setWizardStepAnnounce(')
  assert.notEqual(call, -1, 'the step-announcement effect must exist')
  const depsStart = src.indexOf('}, [', call)
  const depsEnd = src.indexOf('])', depsStart)
  assert.notEqual(depsStart, -1, 'the step-announcement deps array must exist')
  assert.notEqual(depsEnd, -1, 'the step-announcement deps array must be closed')
  const deps = src.slice(depsStart + 4, depsEnd).split(',').map((s) => s.trim())
  for (const dep of ['wizardStep', 'effectivelyPaused', 'serverHarnessConnected', 'isBuildFork', 'welcomeHasOrg']) {
    assert.ok(deps.includes(dep),
      `${dep} must be in the step-announcement deps (got [${deps.join(', ')}])`)
  }
})

// ── #3428 / #2937 (lane B3): the wizard cannot falsely claim connected ────
// The lane's exit evidence is negative: a completed wizard must be UNABLE to
// claim `harness-connected` without a server-observed connection. The runtime
// proof lives in tests/e2e/test_dashboard_onboarding.py (over the built dist
// — `npm run build` first, #3775); these are the cheap structural net for
// refactors.

test('#3428: the connect-step advance no longer writes the harness-connected checkpoint', () => {
  // The human writer is DELETED. Pinning its absence matters because re-adding
  // the POST would silently restore the click-manufactured connection — and
  // every copy assertion in this file would still pass.
  const src = stripBlockAndWholeLineComments(mainJsx)
  const i = src.indexOf('async function wizardHarnessContinue()')
  assert.ok(i > -1, 'the connect-step advance handler exists')
  // brace-match the handler body so the assertion cannot bleed into neighbours
  let depth = 0
  const start = src.indexOf('{', i)
  let j = start
  for (; j < src.length; j++) {
    if (src[j] === '{') depth++
    else if (src[j] === '}') { depth--; if (depth === 0) break }
  }
  const body = src.slice(start, j + 1)
  assert.doesNotMatch(body, /step: ['"]harness-connected['"]/,
    'the connect step must NOT write harness-connected from a click (#3428)')
  assert.doesNotMatch(body, /\/v1\/onboarding\/state\/checkpoint/,
    'the connect step must not POST the checkpoint at all (#3428/#2937)')
  assert.match(body, /refreshOnboarding\(\)/,
    'it refreshes the projection instead, so the done step reports server truth')
  assert.match(body, /setWizardStep\(3\)/,
    'it still advances — the user is never trapped on the connect step')
})

// ── review cycle 8 (items 3 + 4): the SOURCE pin is cross-file + normalized ──
// Cycle 7's pin read main.jsx only, on raw text. A writer therefore evaded it by
// splitting the URL into a folded concatenation (M3), by carrying the step as a
// value (M3/M10), and by living in a sibling module (M10) — all green. The
// replacement scans EVERY non-test source module under src/, collapses literal
// string concatenation first, and judges the serialized body by its VALUE (not
// by deep-equality against the duplicated pair), so a whitespace reformat or a
// behaviour-identical reformat of the fork body stays green while a split URL,
// a parameterized step, or a reinstated catalog-presented write does not.
function sourceModules() {
  const files = []
  const walk = (dir) => {
    for (const ent of readdirSync(dir, { withFileTypes: true })) {
      const p = join(dir, ent.name)
      if (ent.isDirectory()) walk(p)
      else if (/\.jsx?$/.test(ent.name) && !/\.test\.jsx?$/.test(ent.name)) files.push(p)
    }
  }
  walk(here)
  assert.ok(files.length >= 3, `the src walk found ${files.length} non-test modules`)
  return files.map((p) => ({ file: p, src: collapseStringConcat(stripBlockAndWholeLineComments(readFileSync(p, 'utf8'))) }))
}

// Collapse adjacent string-literal concatenation ('a' + "b" → 'ab') so a split
// URL or a split step cannot evade a literal scan. Purely lexical: the guard is
// about a literal appearing in shipped source.
function collapseStringConcat(source) {
  let out = source
  let prev
  do {
    prev = out
    out = out.replace(/(['"])([^'"\n]*)\1\s*\+\s*(['"])([^'"\n]*)\3/g,
      (m, q1, a, q3, b) => q1 + a + b + q1)
  } while (out !== prev)
  return out
}

// Quote/whitespace-insensitive form for comparing a body VALUE.
function normalizeBodyValue(v) {
  return v.replace(/['"`\s]/g, '')
}

test('#3428/#2937 / #3913: exactly ONE checkpoint call site may exist across src/ — the fork write', () => {
  // review cycle 7 (item 1-ii): the dist-level probe audits ONE serialized
  // literal, so a writer can be reinstated by moving the POST into a small
  // helper — the body becomes `{step:r}`, the exact probe never appears, and a
  // reviewer BUILT that mutation: 33/33 tripwire + 4/4 distBundle green with the
  // click-writer fully reinstated. This is the SOURCE-side backstop, hardened in
  // review cycle 8 (items 3 + 4): cross-file, concatenation-collapsed, and
  // VALUE-based. MUTATIONS that fail here: a 2nd site; a split URL
  // ('/v1/onboarding/' + 'state/checkpoint'); a step carried as a value
  // (['harness','connected'].join('-') or a `{ step: param }` object); a writer in
  // a sibling module; `JSON.stringify(checkpointBody(step))` (uninspectable).
  const modules = sourceModules()
  const sites = []
  for (const mod of modules) {
    for (const m of mod.src.matchAll(/\/v1\/onboarding\/state\/checkpoint/g)) {
      sites.push({ file: mod.file, index: m.index, window: mod.src.slice(m.index, m.index + 400) })
    }
  }
  assert.equal(sites.length, 1,
    `exactly ONE /v1/onboarding/state/checkpoint call site may exist across src/ — found ` +
    `${sites.length} (${[...new Set(sites.map((s) => s.file.replace(`${here}/`, '')))].join(', ') || 'none'}). ` +
    // review cycle 9 (test F1's smaller half): the message appended "A 4th means…"
    // even when the count was LOWER than expected, describing the wrong failure.
    // #3913 removed the render-time catalog-presented effect AND the build-fork
    // pick handler's mark, leaving the fork write alone.
    (sites.length > 1
      ? 'A 2nd means a checkpoint STEP writer was re-introduced — #3913 removed both the render effect and the build-fork pick mark'
      : 'Zero means the fork write is missing (or the src walk lost a module)'))
  for (const site of sites) {
    const rel = site.file.replace(`${here}/`, '')
    assert.doesNotMatch(site.window, /harness-connected/,
      `${rel}:${site.index} serializes a harness-connected step — a client writer cannot (#3428/#2937)`)
    const body = site.window.match(/body:\s*JSON\.stringify\(\s*(\{[^}]{0,160}\}|[A-Za-z_$][\w$]*)\s*\)/)
    assert.ok(body,
      `${rel}:${site.index} must carry an inspectable JSON.stringify body — a parameterized helper ` +
      'cannot move the POST out of the asserted body')
    let value = body[1]
    if (!value.startsWith('{')) {
      // A bare identifier: resolve it to its declaration ANYWHERE in src/ (so a
      // DRY'd shared body constant stays green), preferring a declaration whose
      // value is a step/fork body — an unrelated `const body = …` elsewhere in
      // the tree must not satisfy the guard — and fail when none resolves to a
      // literal.
      const decls = modules.flatMap((mod) =>
        [...mod.src.matchAll(new RegExp(`(?:const|let|var)\\s+${value}\\s*=\\s*([^\\n;]+)`, 'g'))])
      const candidates = decls.map((d) => collapseStringConcat(d[1]))
      value = candidates.find((v) => {
        const n = normalizeBodyValue(v)
        return n.includes('step:') || /fork/.test(n)
      })
      assert.ok(value,
        `${rel}:${site.index} body identifier \`${body[1]}\` has no literal step/fork declaration — a ` +
        'checkpoint body must be a literal or a DRY constant, never a parameter')
    }
    value = collapseStringConcat(value)
    const norm = normalizeBodyValue(value)
    const step = norm.match(/step:([^,}]+)/)
    assert.equal(step, null,
      `${rel}:${site.index} serializes a checkpoint step (${norm}) — #3913 deleted every ` +
      'client step writer; the only checkpoint left is the fork pick itself')
    assert.match(norm, /fork/,
      `${rel}:${site.index} checkpoint body is not the fork write`)
    assert.doesNotMatch(norm, /harness-connected/,
      `${rel}:${site.index} checkpoint body serializes harness-connected`)
  }
  // the fork site's `body` derivation, so re-pointing the variable at a
  // harness-connected step cannot hide behind the allowlisted `body` name
  const src = sourceModules().map((m) => m.src).join('\n')
  assert.match(src, /const body = forkId === 'unsure' \? \{ fork_unsure_at: true \} : \{ fork: forkId \}/,
    'the fork checkpoint body is the fork write, never a harness-connected step')
  assert.doesNotMatch(src, /catalog-presented/,
    'no src module may serialize a catalog-presented checkpoint — #3913 removed the dashboard writer')
})

test('#3428/#2937 (cycle 8 item 4, M4): completed_steps is never written client-side', () => {
  // M4 is the deepest mutation: a local `setOnboarding(o => ({ ...o,
  // completed_steps: [...o.completed_steps, 'harness-connected'] }))` in the
  // connect handler forges the claim with NO request at all, so no amount of
  // checkpoint-watching can catch it. The state contract is the observable:
  // `completed_steps` is a SERVER-owned projection and the client never writes
  // it. Two pins: (a) the ONLY `setOnboarding(...)` call is the projected
  // server response, and (b) no object literal anywhere in src/ writes a
  // `completed_steps` array. MUTATIONS that fail: M4 above; a second
  // `setOnboarding(...)` whose argument is not `st.onboarding`.
  const modules = sourceModules()
  const src = modules.map((m) => m.src).join('\n')
  const calls = src.match(/setOnboarding\(/g) || []
  assert.equal(calls.length, 1,
    'exactly ONE setOnboarding call site may exist — the single projected server assignment; ' +
    'a second call is a client-side write to the server-owned projection')
  assert.match(src, /setOnboarding\(st\.onboarding\)/,
    'setOnboarding takes the server projection (`st.onboarding`) — nothing else may be written')
  // review cycle 9 (code F1): the old shape required a literal `[` immediately
  // after the colon, so the identical write built with `.concat()` —
  // `completed_steps: (o.completed_steps || []).concat('harness-connected')` —
  // evaded it (MUT-S4 shipped green). The property is the VALUE, never the
  // array literal. The `(?:[{,]\s*)` prefix is what distinguishes an
  // object-property write from a ternary's `? x : y` colon (the minified bundle
  // is one line, so a read's `:[]` window reaches the later `harness-connected`
  // with no separator). Still only a backstop: the executing test in
  // onboardingContinueExec.test.js owns the behaviour.
  assert.doesNotMatch(src, /(?:[{,]\s*)completed_steps\s*:\s*[^;\n]{0,300}?harness-connected/,
    'completed_steps must never be written client-side with a harness-connected value ' +
    '(array literal, `.concat()`, or any other expression)')
})

test('#14907 w3: the done screen is a SUCCESS SCREEN — it reports no connection and offers no exit', () => {
  // ⛔ This pin used to be the opposite claim: "the done screen is gated on the
  // SERVER-observed connection, not a click", asserting `{serverHarnessConnected
  // ? (` around the connected body plus the derived capture sentences. DECISION
  // 12 DELETED that body — the page reports nothing about the connection any more,
  // so the gate has nothing left to gate.
  //
  // What must stay true is the reason the old gate existed: no client path may
  // MANUFACTURE a connection claim. The page can no longer make one at all, which
  // is the strongest form of that guarantee — so the pin is now the ABSENCE of
  // every claim, plus the presence of the one thing the page does say.
  const src = stripBlockAndWholeLineComments(mainJsx)
  // #3513: `done` moved to index 4 (the Data-sources step took index 3).
  const i = src.indexOf('{wizardStep === 4 && (')
  assert.ok(i > -1, 'the done step renders')
  // Bound the slice on CODE: the dead ARCHIVED render below carries a
  // byte-identical success screen, so a slice to EOF would be satisfied by it.
  const end = src.indexOf('LEGACY_WIZARD_ARCHIVED && welcomeOriented', i)
  assert.ok(end > i, 'the archived rollback gate must follow the live done branch — refusing a slice to EOF')
  const done = src.slice(i, end)
  assert.match(done, /\{isBuildFork \? \(/,
    'the done step still branches on the fork — the BUILD arm keeps its report (it has no harness step)')
  // The SELF arm (#15763 amending #14907 wave 3): the starter prompt
  // switcher (4 chips since #16018), the active prompt block, and the 1-line
  // payoff note (no state reports).
  assert.match(done, /DECIDE_PROMPT_OPTIONS/,
    'the self fork renders the starter decision prompt switcher')
  assert.match(done, /<WizardPromptCard\s*\n?\s*text=\{activeDecide\.text\}/,
    'the self fork renders the selected starter prompt')
  assert.match(done, /\{DECIDE_PAYOFF_NOTE\}/,
    'the self fork renders the persistent-memory payoff note')
  // The ONE surviving `serverHarnessConnected ? (` is the BUILD arm's own report.
  assert.equal((done.match(/serverHarnessConnected \? \(/g) || []).length, 1,
    'the connection report survives on the BUILD arm only (it has no harness step to move it to)')
  for (const deleted of [
    /We haven't seen/,                     // the not-connected sentence
    /Tortoise is capturing your agent's sessions/,  // the capture claim
    /Head back to /,                       // the harness hand-back
    /GitHub was not connected/,            // a data source reported off-surface
    /Back to sources/,                     // …and the affordance that sentence carried
    /Open Setup guide/,                    // owner-rejected control
    /Go to dashboard/,                     // owner-rejected control
    /← Go back to the setup steps/,        // the way back is gone with the state
  ]) {
    assert.doesNotMatch(done, deleted,
      `#14907 wave 3 (DECISION 12) deleted this from the last page: ${deleted}`)
  }
  // ⛔ The two assertions that used to sit here (`text={DECIDE_PROMPT}` and
  // `label={COPY_PROMPT_LABEL}`, matched file-wide) are DELETED, not re-pointed:
  // `<WizardPromptCard ... text={DECIDE_PROMPT}` inside the `done` slice, asserted
  // above, already covers the first, and the second was satisfiable from the
  // ARCHIVED rollback render — the very thing the slice exists to exclude. A weaker
  // duplicate beside a stronger pin is the pin-that-cannot-red class.
})

test('#14907/#14918: the pick-established gate requires a real PICK — no fork term, no default', () => {
  // review cycle 3 (P1-A): the 'unsure' fork answer advances to the done step
  // (index 4 since #3513) without
  // ever rendering step 2's chooser, and the capped owner/admin re-entry
  // replaces the chooser with the mint-cap remedy — yet `wizardHarness` keeps
  // its untouched 'claude' default on BOTH. Naming Claude there would be the
  // build-fork defect ("names a harness the branch never offered") on the two
  // other paths every copy assertion above would still pass for.
  const src = stripBlockAndWholeLineComments(mainJsx)
  const i = src.indexOf('const harnessPickEstablished =')
  assert.ok(i > -1, 'the pick-established gate exists')
  // ⛔ #14918 review cycle 5: the gate used to read `wizardFork === 'self'`,
  // which is NOT the picker's own condition (`!isBuildFork && !capNotice`), and
  // `handleWizardFork('unsure')` advances to the done step WITHOUT setting a
  // fork — so 'unsure' → "Go back to the setup steps" → pick a harness reached
  // the done page with the pick DENIED ("We haven't seen your agent call
  // Tortoise yet", after the user had named it). The premise recorded here, that
  // `wizardHarness` keeps its 'claude' default, is gone: #14907 made it start
  // NULL, so "nothing was picked" is now expressible and the gate can test the
  // pick itself. It still refuses to name a harness the branch never offered —
  // no picker, no pick, no name.
  assert.match(src.slice(i, src.indexOf('\n', i)),
    /const harnessPickEstablished = !isBuildFork && !capNotice && !!wizardHarness/,
    'the pick-established gate names a harness only when one was really PICKED')
  // ⛔ #14907 wave 3: the two derivations this used to pin (`doneHarnessName`,
  // `doneCaptureClaim`) are DELETED with the last page's reporting — the page
  // names no harness, so there is no name to gate and no capture sentence to
  // silence. The gate itself still exists and is still pinned above; what it now
  // protects is the WIZARD MOUNT's harness prop (`harnessPickEstablished ?
  // wizardHarness : null`), and the absence of the old claims is what this
  // asserts.
  assert.doesNotMatch(src, /const doneHarnessName = /,
    'the done page names no harness (DECISION 12/13) — a re-added name derivation is a re-added claim')
  assert.doesNotMatch(src, /const doneCaptureClaim = /,
    'the capture sentence is gone from the last page with the rest of its reporting')
  // the path this gate exists for: 'unsure' never establishes a fork — it
  // advances straight to the DONE step (index 4 since #3513), which is why
  // step 2's chooser never renders.
  const forkFn = src.slice(src.indexOf('async function handleWizardFork('),
                           src.indexOf('setWizardForkChosen(forkId)'))
  assert.match(forkFn, /if \(forkId === 'unsure'\)[\s\S]{0,400}?setWizardStep\(4\)/,
    "the 'unsure' answer reaches the done step without setting a fork")
  // review cycle 4 (item 2): the negative below used to run over `forkFn`, whose
  // slice ENDS at the first `setWizardForkChosen(forkId)` — so the negated token
  // could not be inside it by construction and the assertion could never fail.
  // Bound the region to the 'unsure' branch BODY instead (from the branch guard
  // to its own `return`): a LIVE fork write inserted anywhere in that branch now
  // fails it.
  const unsureStart = forkFn.indexOf("if (forkId === 'unsure') {")
  const unsureReturn = forkFn.indexOf('return', unsureStart)
  assert.ok(unsureStart > -1 && unsureReturn > unsureStart,
    "the 'unsure' branch body was located for the negative assertion")
  // #14907 stage 6 (final review): a deferral now SUPERSEDES a previous answer —
  // the server CLEARS `fork` (`write_fork_unsure_at`) — so the branch clears the
  // local echo with `setWizardForkChosen('')`. The pin's intent is unchanged and
  // is now stated exactly: no fork VALUE may be set here. The lookahead keeps the
  // assertion discriminating (a `setWizardForkChosen(forkId)` inserted in the
  // branch still reds it) while permitting the clear.
  assert.doesNotMatch(forkFn.slice(unsureStart, unsureReturn),
    /setWizardForkChosen\(\s*(?!''\s*\))/,
    "the 'unsure' answer never sets a fork VALUE (clearing the echo with '' is allowed)")
})

test('#14907 stage 6: the fork card answers, locks and defers on the REAL answer only', () => {
  // Three arms that three review rounds had to correct, all invisible to a
  // render test because the card is inline JSX in main.jsx (which no test can
  // import). Each is a source pin on the shipped expression, with the failure it
  // prevents named.
  const src = stripBlockAndWholeLineComments(mainJsx)

  // (1) A REAL answer, never the graph-down sentinel. `flow_unavailable()`
  // serves every FLOW key as the string 'unavailable' — truthy, and not 'build'
  // — so `wizardFork ?` narrated "You chose internal setup." over an
  // Organization the server could not read.
  assert.match(src, /const forkAnswered = wizardFork === 'self' \|\| wizardFork === 'build'/,
    'the card must test for a REAL fork value')
  const summary = src.slice(src.indexOf('{forkAnswered ? ('),
                            src.indexOf('{onboarding && !onboarding.fork'))
  assert.ok(summary.length > 0, 'the summary paragraph is gated on forkAnswered')
  assert.match(summary, /You chose <strong>/,
    'the summary still states the choice')

  // (2) The completion lock needs SOMETHING TO CHANGE: an answer already exists,
  // or the option is the deferral (which the server refuses on a complete or
  // compact org). A FIRST answer stays possible — `write_fork`'s 'set' arm
  // ignores status and compact, so a grandfathered COMPLETE org with `fork` NULL
  // really can answer, and disabling all three there contradicted the footer.
  assert.match(src, /const disabled = wizardForkBusy\n\s*\|\| \(lockedByCompletion\n\s*&& \(forkAnswered \|\| opt\.id === 'unsure'\)\)/,
    'the completion lock needs an answer to change (or the deferral, which it refuses)')

  // (3) The deferral is never disabled by an EXISTING ANSWER — the spec says
  // "'Not sure yet — decide later' stays clickable", and a deferral after an
  // answer clears it server-side. It may only be disabled by the completion lock
  // (arm 2), which is what keeps a click from 409-ing on a finished setup.
  assert.doesNotMatch(src, /\|\| \(opt\.id === 'unsure' && !!wizardFork\)/,
    'the deferral must not be disabled merely because an answer exists')
  assert.match(src, /if \(forkId === 'unsure'\)[\s\S]{0,900}?setWizardForkChosen\(''\)/,
    'a deferral clears the local echo of the answer it supersedes')
})

test('#14907 w3: the not-connected remedy is DELETED from the last page, with the body it repaired', () => {
  // ⛔ This test pinned the derived remedy clause ("reopen it from Settings →
  // Setup guide (Resume setup) — the connect step mints a fresh key" / "ask an
  // owner or admin for an API key") that sat in the last page's not-connected
  // body. DECISION 12 deletes that body, so the clause and its five
  // preconditions are deleted with it rather than reworded — a derived remedy
  // that nothing renders is a claim waiting for its next reader.
  //
  // The property the old derivation protected is NOT dropped: it was "never
  // name a control / promise a mint the user cannot get". The surfaces that
  // still make a setup promise keep their own derivations —
  // `wizardKeyAffordance` (the connect step's own mint-vs-paste arm, pinned
  // above) and `setupGuide`'s `active` status (`main.jsx`, the Settings card).
  // ⛔ code-review P2: this used to cite `guideCanResume`, which exists nowhere in
  // `main.jsx` — the surviving predicate is the inline `g.status === 'active'`.
  const src = stripBlockAndWholeLineComments(mainJsx)
  for (const gone of [
    /doneSetupRemedy/,
    /doneReopenClause/,
    /doneHarnessForRemedy/,
    /doneKeylessLeaf/,
    /doneCanMintFresh/,
    /doneCaptureStatusLabel/,
  ]) {
    assert.doesNotMatch(src, gone,
      `the last page's derived remedy/claim subtree is deleted — ${gone} must not come back on its own`)
  }
  // The canonical surface spelling is still enforced (a re-typed "Setup Guide"
  // anywhere in main.jsx is the same defect it always was).
  assert.doesNotMatch(src, /Settings \u2192 Setup Guide/,
    'the non-canonical "Setup Guide" must be gone from main.jsx')
})

test('#3428/#2937: the build-fork done body names no harness and asserts nothing about filing', () => {
  // review cycle 2 (P1-2): the self-fork body ("hasn't filed anything … head
  // back to Claude Code") is false the moment the user runs the wizard's own
  // curl, and names a harness this branch never offered. The build leaf must
  // say neither.
  //
  // #5378: the older rationale said the build fork's step-2 `POST /v1/points`
  // "files NO onboarding step". That went stale on 2026-09-22 — #3670 makes
  // that route file `harness-connected` on an agent credential — so this guard
  // pins the leaf's SHAPE (no harness, no filing assertion), never the false
  // claim that the REST route files nothing.
  const src = stripBlockAndWholeLineComments(mainJsx)
  // #3513: `done` moved to index 4 (the Data-sources step took index 3).
  const i = src.indexOf('{wizardStep === 4 && (')
  assert.ok(i > -1, 'the done step renders')
  // ⛔ The end marker used to be the `Go to dashboard` button, which DECISION 12
  // DELETED — so it is the ARCHIVED rollback gate now, the same CODE bound the
  // other done-step pins use (a slice to EOF would include the dead render, which
  // carries a byte-identical arm).
  const end = src.indexOf('LEGACY_WIZARD_ARCHIVED && welcomeOriented', i)
  assert.ok(end > i,
    'the archived rollback gate must follow the live done branch — refusing a slice to EOF')
  const done = src.slice(i, end)
  assert.match(done, /\{isBuildFork \? \(/,
    'the done step branches on the build fork (the self-fork body is false there)')
  assert.match(done, /we can't tell it's connected yet/,
    'the build body states the honest not-yet-observed case without claiming ' +
    'what marks a project connected (#3670: the REST route does, on an agent key)')
  assert.match(done, /Keep calling the SDK from your app\./,
    'the build connected redirect names the SDK, not a harness')
  // review cycle 3 (P1-E + P1-F): the not-connected body may not point at a
  // REST call the branch never rendered (the curl sits inside the harnessKey
  // gate) nor at the fork-aware Setup guide, whose only affordance re-enters
  // this wizard at step 0 — where a build-fork org ALWAYS gets the SDK branch.
  assert.doesNotMatch(done, /REST call above/,
    'the deictic pointed at an element the no-key branch never renders')
  assert.match(done, /<code>\/v1\/points<\/code> REST call/,
    'the endpoint is named instead, so the sentence is true with or without a key')
  assert.doesNotMatch(done, /Settings \u2192 Setup guide\), and it shows up here on its own/,
    'the build remedy must not name a surface that can never render harness setup')
  // review cycle 6 (item 1): the stall notice renders on THIS screen too, so the
  // build arm's standing promise must be keyed on the stall flag exactly as the
  // self arm's is. MUTATION: restoring the unkeyed "...and it shows up here on
  // its own." leaves this suite green (cycle 5 keyed only the self arm) while
  // two sentences on one screen contradict each other.
  const buildBodyStart = done.indexOf("Your project's graph is set up")
  assert.ok(buildBodyStart > -1, 'the build not-connected body is located')
  const buildBody = done.slice(buildBodyStart, done.indexOf('</p>', buildBodyStart))
  assert.match(buildBody,
    /wizardConnectPollStalled\n\s*\? "we'll show it as soon as we can check"\n\s*: 'it shows up here on its own'/,
    'the build arm withdraws the live-update promise while the poll is stalled')
})

test('#3428/#2937: the done step\'s refresh runs while the not-connected promise can still come true', () => {
  // review cycle 2 (P1-1 + P2-1): the not-connected body promises the
  // connection "shows up here the moment it does". A try cap made that false
  // after ~24 s, so the effect's own guard is the ONLY stop condition. This pins
  // the guard, the interval, the cleanup and the deps — a dropped cleanup would
  // leak a live interval past the state it exists for, and a re-added cap would
  // silently restore the frozen screen.
  const poll = slice('const wizardConnectPollRef = React.useRef(null)',
                     '// #2361 review-r3 (P2-2)', 'wizard connect poll')
  assert.match(poll,
    /if \(!isBuildFork\) return/,
    'the poll is the BUILD fork\'s alone (#14907 wave 3): the self fork\'s last page is a '
    + 'success screen that renders nothing this poll can change')
  assert.match(poll,
    /if \(!\(welcomeMode && authed\) \|\| wizardStep !== 4 \|\| serverHarnessConnected\) return/,
    'the poll runs only on the done step (now index 4) with no observed connection')
  assert.match(poll, /setInterval\(/, 'it refreshes on an interval')
  assert.match(poll, /setInterval\(wizardConnectTick, 4000\)/, 'the pinned interval is 4 s')
  assert.match(poll, /clearInterval\(wizardConnectPollRef\.current\)/,
    'the effect must clear its own interval')
  assert.match(poll, /\}, \[wizardStep, welcomeMode, authed, serverHarnessConnected, isBuildFork\]\)/,
    'the deps must end the poll when the connection lands, the step changes, or the fork is not the build one')
  // review cycle 3 (P1-C): the interval ARGUMENT and its ref assignment had ZERO
  // coverage — replacing the callback with `void 0`, or dropping the
  // `wizardConnectPollRef.current = setInterval(...)` assignment, left every
  // test green, so the "shows up here the moment it does" promise was unpinned
  // behaviour. Pin both halves of the wiring.
  assert.match(poll, /wizardConnectPollRef\.current = setInterval\(wizardConnectTick, 4000\)/,
    'the ref must be assigned from setInterval (a dropped assignment leaks nothing to clear)')
  // review cycle 4 (item 3): token presence alone is not behaviour — an
  // unconditional `return` inserted as the tick's FIRST statement kept
  // `refreshOnboarding()` and the interval wiring in the text and left this
  // suite green (the file header discloses textual pinning, #3102, but the
  // assertion's message claimed more than it proves). Pin the tick's opening
  // statements instead: a dead-code no-op tick must fail here.
  // review cycle 7 (item 2): the FIRST statement is now the teardown guard
  // (`if (!active) return`), because the tick is a QUEUED interval callback that
  // can run after the cleanup cleared the handle. It must precede the hidden-tab
  // guard AND the shared in-flight write.
  const tickStart = poll.indexOf('const wizardConnectTick = (force = false) => {')
  const activeGuard = poll.indexOf('if (!active) return', tickStart)
  const tickGuard = poll.indexOf('if (document.hidden) return', tickStart)
  assert.ok(tickStart > -1 && activeGuard > tickStart && tickGuard > activeGuard,
    'the tick and its two opening guards were located')
  assert.match(poll.slice(tickStart, activeGuard),
    /const wizardConnectTick = \(force = false\) => \{\s*$/,
    'the tick opens with the teardown guard — an unconditional return (a no-op tick) fails this')
  assert.match(poll.slice(activeGuard, tickGuard),
    /if \(!active\) return\s*$/,
    'the hidden-tab guard follows the teardown guard')
  assert.ok(poll.indexOf('wizardConnectPollInFlightRef.current = true', tickStart) > tickGuard,
    'a queued post-teardown tick returns BEFORE setting the shared in-flight ref')
  assert.match(poll, /refreshOnboarding\(\)/,
    'the tick references refreshOnboarding (textual — the guard-order pin above is what rules out a no-op)')
  // review cycle 3 (P2-9): a hidden tab throttles setInterval to ~1/min, so the
  // tick skips while hidden and one refresh fires when the document returns.
  assert.match(poll, /if \(document\.hidden\) return/,
    'ticks must be skipped while the tab is hidden')
  assert.match(poll, /addEventListener\('visibilitychange', onWizardConnectVisible\)/,
    'the document returning to view must refresh immediately')
  assert.match(poll, /addEventListener\('focus', onWizardConnectVisible\)/,
    'regaining focus must refresh immediately')
  assert.match(poll, /removeEventListener\('visibilitychange', onWizardConnectVisible\)[\s\S]{0,120}?removeEventListener\('focus', onWizardConnectVisible\)/,
    'both listeners must be torn down with the effect')
  // review cycle 3 (P2-8): consecutive failures must back off and surface.
  assert.match(poll, /const fails = wizardConnectPollFailsRef\.current \+ 1/,
    'consecutive failures are counted')
  assert.match(poll, /Math\.min\(4000 \* 2 \*\* \(fails - 1\), 60000\)/,
    'the retry backs off exponentially (capped)')
  assert.match(poll, /if \(fails >= 3\) setWizardConnectPollStalled\(true\)/,
    'past the threshold the screen can say it cannot check')
  // review cycle 3 (P2-2): the old no-cap pin was identifier-bound (`/maxTries|tries/`)
  // — a re-added cap named `attempts` passed. Assert the BEHAVIOUR instead: the
  // only clearInterval is the cleanup's, and no counter gates it or ends the poll.
  assert.equal((poll.match(/clearInterval\(/g) || []).length, 1,
    'exactly one clearInterval call site (the unconditional effect cleanup)')
  assert.doesNotMatch(poll, /if \([^)]*(fails|tries|attempts|count)[^)]*\)[^\n]*clearInterval/,
    'no failure/try counter may gate the clearInterval')
  assert.doesNotMatch(poll, /maxTries|attempts/,
    'no try cap — the guard already self-terminates, and a cap is the one thing ' +
    'that makes the live-update promise false')
})

test('#3428/#2937: the step-3 poll is cancellable and backs off after not-connected successes', () => {
  // review cycle 5 (items 2 + 3 + 9) — one async contract, three defects:
  //  - the 15 s race timer was never cleared, so after teardown its callback
  //    still cleared the in-flight ref (a later generation could then run a
  //    CONCURRENT check) and could render the stall notice on a healthy poll;
  //  - the abandoned refresh could apply an OLDER projection and revert the
  //    connected screen (the monotonic guard in refreshOnboarding);
  //  - a successful refresh that observed no connection reset the counters, so
  //    a parked done step polled every 4 s forever (~900 GETs/hour).
  const poll = slice('const wizardConnectPollRef = React.useRef(null)',
                     '// #2361 review-r3 (P2-2)', 'wizard connect poll')
  // item 2 — teardown cancels BOTH the timer and the pending callback.
  assert.match(poll, /let active = true/,
    'a locally-scoped active flag guards the async callbacks')
  assert.match(poll, /connectTimeout = setTimeout\(\(\) => resolve\(false\), 15000\)/,
    'the 15 s race timer handle is KEPT (it used to be fire-and-forget)')
  assert.match(poll, /if \(!active\) return/,
    'a torn-down generation returns before mutating the poll')
  assert.match(poll, /active = false[\s\S]{0,200}?clearTimeout\(connectTimeout\)/,
    'the cleanup clears the race timer and flips active')
  // item 9 — successes without a connection must back off; the forced
  // visibility/focus tick bypasses the schedule.
  assert.match(poll, /wizardConnectPollSuccessesRef\.current = successes/,
    'consecutive not-connected successes are counted')
  assert.match(poll,
    /wizardConnectPollNextAtRef\.current = successes >= 3\n\s*\? Date\.now\(\) \+ Math\.min\(4000 \* 2 \*\* \(successes - 2\), 20000\)/,
    'the success arm backs off exponentially, capped at 20 s (cycle 6 item 7)')
  // review cycle 6 (item 5): the race timer must be cleared on BOTH paths —
  // before a new one is armed and again when the check settles. A check that
  // settled via `refreshOnboarding()` never cleared it, so the next tick
  // overwrote the handle and the cleanup could only ever clear the newest.
  // MUTATION: deleting either clear leaves the leak this item is about.
  assert.match(poll,
    /if \(connectTimeout\) \{ clearTimeout\(connectTimeout\); connectTimeout = null \}\n\s*const wizardConnectCheck = Promise\.race\(/,
    'the stale race timer is cleared BEFORE a new one is armed')
  // review cycle 7 (item 7): the settle clear and the `!active` guard are both
  // required, but their ORDER is incidental (teardown already cleared the
  // handle, so either order is leak-free). Assert both are present in the
  // callback without forcing the sequence — the ORDER pin above (clear-before-
  // arm) is the semantic one and stays.
  const settle = braceBody(poll, 'wizardConnectCheck.then((outcome) => {', 'wizardConnectCheck.then')
  assert.match(settle, /if \(connectTimeout\) \{ clearTimeout\(connectTimeout\); connectTimeout = null \}/,
    'the race timer is also cleared when the check settles')
  assert.match(settle, /if \(!active\) return/,
    'a torn-down generation returns before mutating the poll')
  // review cycle 6 (item 4): only an APPLIED refresh is a success; a SUPERSEDED
  // one is NEUTRAL. The old truthy `applied || _superseded` let a discarded
  // response clear the stall notice and bank a success.
  assert.match(poll, /if \(outcome && outcome\.superseded\) return/,
    'a superseded check is neutral in the poll (neither success nor failure)')
  assert.match(poll, /const landed = !!\(outcome && outcome\.applied\)/,
    'only an applied projection counts as a landed check')
  assert.match(poll, /const wizardConnectTick = \(force = false\)/,
    'the tick accepts a force flag')
  assert.match(poll, /if \(!force && Date\.now\(\) < wizardConnectPollNextAtRef\.current\) return/,
    'the schedule guard yields to a forced (focus/visibility) tick')
  // review cycle 7 (item 2): the visibility/focus handler no-ops after teardown
  // too (belt-and-braces over the tick's own first statement).
  assert.match(poll, /onWizardConnectVisible = \(\) => \{ if \(!active\) return; if \(!document\.hidden\) wizardConnectTick\(true\) \}/,
    'the visibility/focus handler forces the immediate check (and returns on !active first)')
})

test('#3428/#2937 (cycle 7 item 2): a tick queued by the cleared interval cannot touch the poll after teardown', () => {
  // The HTML timer spec lets a cleared interval suppress an already-queued
  // invocation, but does not require it — so the tick itself must be safe to run
  // after the cleanup. Without the teardown guard a queued tick set the SHARED
  // in-flight ref, fired a real request, and its `.then` returned on `!active`
  // BEFORE releasing the ref: every later tick then returned at the in-flight
  // guard and the poll died silently while the done screen kept asserting the
  // live-update promise. MUTATION: deleting `if (!active) return` (or moving it
  // after the in-flight write) fails here.
  const poll = slice('const wizardConnectPollRef = React.useRef(null)',
                     '// #2361 review-r3 (P2-2)', 'wizard connect poll')
  const tick = braceBody(poll, 'const wizardConnectTick = (force = false) => {', 'wizardConnectTick')
  const activeGuard = tick.indexOf('if (!active) return')
  const hiddenGuard = tick.indexOf('if (document.hidden) return')
  const inFlightSet = tick.indexOf('wizardConnectPollInFlightRef.current = true')
  assert.ok(activeGuard > -1 && hiddenGuard > activeGuard && inFlightSet > activeGuard,
    'the teardown guard precedes BOTH the hidden-tab guard and the shared in-flight write')
  assert.ok(inFlightSet > hiddenGuard,
    'the in-flight write still sits behind the hidden-tab guard')
  assert.match(tick.slice(0, activeGuard),
    /const wizardConnectTick = \(force = false\) => \{\s*$/,
    'the teardown guard is the tick\u2019s FIRST statement — nothing (not even an unconditional return) precedes it')
  assert.match(poll, /onWizardConnectVisible = \(\) => \{ if \(!active\) return; if \(!document\.hidden\) wizardConnectTick\(true\) \}/,
    'the visibility/focus handler returns on !active before forcing a tick')
})

test('#3428/#2937: the live-update promise and the poll cadence agree (cycle 6 item 7)', () => {
  // The not-connected body makes a STANDING live-update promise while the stall
  // flag is false, and the forced tick fires only on focus/visibility — which
  // does NOT fire for a user who keeps the dashboard visible on a second monitor
  // and works in a terminal. The success backoff is therefore the staleness
  // bound for a claim of immediacy. MUTATION: raising the cap (the old 60 s) or
  // dropping a promise string fails here.
  const src = stripBlockAndWholeLineComments(mainJsx)
  // ⛔ #14907 wave 3: the SELF arm's standing promise ("this page updates on its
  // own") is DELETED with the whole body it lived in — the last page no longer
  // reports the connection, so it can no longer promise an update. The BUILD arm
  // keeps its promise (it is the only report that fork gets), and the staleness
  // bound below is now about that ONE sentence.
  assert.doesNotMatch(src, /this page updates on its own/,
    'the self arm\'s live-update promise is gone with the body (DECISION 12)')
  assert.match(src, /it shows up here on its own/,
    'the build arm keeps the same standing promise (cycle 6 item 1)')
  const cap = src.match(/wizardConnectPollNextAtRef\.current = successes >= 3\n\s*\? Date\.now\(\) \+ Math\.min\(4000 \* 2 \*\* \(successes - 2\), (\d+)\)/)
  assert.ok(cap, 'the success backoff cap is located')
  assert.ok(Number(cap[1]) <= 20000,
    `the success backoff cap (${cap[1]} ms) must not out-run the standing live-update promise: ` +
    'a parked visible dashboard gets no forced tick, so the cap is the staleness bound')
})

test('#3428/#2937: every refreshOnboarding exit reports a discriminated outcome', () => {
  // review cycle 7 (item 3): the success path returned `{ applied, superseded }`
  // while three early/error exits still returned a bare `false`. The poll
  // consumes by falsiness, so a superseded REJECTION was charged as a failed
  // check and cleared the loading flag while the newer refresh was in flight —
  // contradicting cycle 6's "a superseded response is side-effect-free
  // everywhere" claim.
  // MUTATION: a bare `return false` anywhere in the body, or dropping the
  // `!_superseded` gate from a loading clear, fails here.
  const src = stripBlockAndWholeLineComments(mainJsx)
  const fnStart = src.indexOf('async function refreshOnboarding()')
  assert.ok(fnStart > -1, 'refreshOnboarding exists')
  const body = src.slice(fnStart, src.indexOf('React.useEffect(() => { refreshOnboarding() }', fnStart))
  assert.ok(body.length > 100, 'the refreshOnboarding body is located')
  assert.doesNotMatch(body, /return false/,
    'no exit may return a bare boolean — the poll reads applied/superseded')
  assert.equal((body.match(/return \{ applied: false, superseded: _superseded \}/g) || []).length, 3,
    'all three early/error exits return the discriminated object')
  assert.equal((body.match(/if \(!_superseded\) setOnboardingLoading\(false\)/g) || []).length, 3,
    'every non-applied path gates the loading clear on !_superseded (success + session-missing + catch)')
})

test('#3428/#2937: a superseded onboarding refresh is never applied', () => {
  // review cycle 5 (item 3): `Promise.race` abandons the refresh WITHOUT
  // cancelling it, so its response can land after a newer refresh already
  // observed the connection — applying the OLDER projection flips
  // serverHarnessConnected true → false. A monotonic sequence captured at call
  // time gates the apply, and a superseded response must not be charged as a
  // failed check.
  const src = stripBlockAndWholeLineComments(mainJsx)
  assert.match(src, /const _seq = \+\+onboardingRefreshSeqRef\.current/,
    'each refresh takes a monotonic sequence number at call time')
  // review cycle 8 item 2: the previous pin LOCATED the TDZ-forming declaration
  // (`const _superseded = …` after the awaits) and counted the out-of-scope
  // catch references, so it passed on broken code whose every error path threw
  // ReferenceError. Scope is the thing to pin, and the only observable it has is
  // ORDER: the declaration must sit at FUNCTION scope (before the `try`, so the
  // early exit is not in its TDZ and the `catch` can see it) and must PRECEDE
  // its first use. MUTATIONS that fail here: moving the declaration back inside
  // the `try` (unbound in the catch), putting it after the awaits (TDZ at the
  // early exit), or `const`-ing it (the later assignments throw).
  const fnStart = src.indexOf('async function refreshOnboarding()')
  assert.ok(fnStart > -1, 'refreshOnboarding exists')
  const fnBody = src.slice(fnStart, src.indexOf('React.useEffect(() => { refreshOnboarding() }', fnStart))
  // review cycle 9 (test F4): this pin false-redded in BOTH directions.
  //   (a) `try` was located by exact indentation (`'\n    try {'`) — reindenting
  //       the block 4→2 spaces REDed it ("the try block was located") while the
  //       code was correct. Locate it by TOKEN.
  //   (b) the exact-RHS assertion (`_superseded = _seq < onboardingRefreshSeqRef.current`)
  //       REDed a behaviour-identical DRY dedupe that hoists the predicate into
  //       `const isSuperseded = () => _seq < …` and assigns `_superseded =
  //       isSuperseded()`. The RHS spelling is not the property, and the
  //       executing test (refreshOnboardingExec.test.js) now owns the behaviour
  //       (that a superseded result is never applied and is side-effect-free).
  // What is left is what this pin can actually see: the flag is a
  // function-scoped `let`, declared before the `try` and before any use.
  const declMatch = fnBody.match(/\blet\s+_superseded\s*=\s*false\b/)
  const decl = declMatch ? declMatch.index : -1
  const tryIdx = fnBody.search(/(^|\n)\s*try\s*\{/)
  // first occurrence of the identifier AFTER its own declaration token
  const firstUse = declMatch ? fnBody.indexOf('_superseded', decl + declMatch[0].length) : -1
  assert.ok(decl > -1, 'the flag is declared with `let` at function scope (never a try-scoped const)')
  assert.ok(tryIdx > -1, 'the try block was located')
  assert.ok(decl < tryIdx,
    'the declaration must be OUTSIDE the try — declared inside it, the no-session exit is a TDZ ' +
    'read and the catch references an unbound identifier (every error path throws ReferenceError)')
  assert.ok(firstUse > decl,
    'the declaration must PRECEDE its first use (the no-session exit)')
  assert.match(src, /orgIdRef\.current === _teamAtCall && !_superseded\) \{/,
    'a superseded response is not applied')
  assert.match(src, /return \{ applied, superseded: _superseded \}/,
    'the outcome is DISCRIMINATED — a superseded response is not reported as landed (cycle 6 item 4)')
  assert.match(src, /if \(!_superseded\) setOnboardingLoading\(false\)/,
    'a superseded response must not clear the loading flag while the newer request is in flight ' +
    '(cycle 6 item 3)')
})

test('#3428/#2937: the not-connected body states only the observed fact and the stall notice is announced', () => {
  // review cycle 5 (items 6 + 7).
  const src = stripBlockAndWholeLineComments(mainJsx)
  // item 6 — no graph fact the projection cannot establish.
  assert.doesNotMatch(src, /hasn't filed anything to this Organization's graph yet/,
    'the body must not assert a graph fact a captured session can falsify')
  // ⛔ #14907 wave 3: the self body itself is DELETED (DECISION 12). The
  // sentence it carried has MOVED to the harness step, where it is the status
  // strip's not-connected line — asserted there instead (stage 3's pins), with
  // the same neutral fallback so it can never name a harness that was not picked.
  assert.doesNotMatch(src, /We haven't seen \{doneHarnessName\} call Tortoise yet/,
    'the last page no longer states the observation — the harness step does')
  // review cycle 8 item 6: the observation is about the AGENT-TOOLS write path.
  // A captured session writes Session nodes + extracted points WITHOUT the
  // harness-connected checkpoint, so for that user the server HAS seen writes and
  // the Overview shows them — the unqualified "first write" named an event this
  // screen does not test. The qualifier mirrors the build arm's "through its
  // agent tools".
  assert.doesNotMatch(src, /We haven't seen your agent's first write yet/,
    'the unqualified observation returns for a user whose captured session already wrote points')
  // item 7 — the dynamically-inserted notice must be a live region, and the
  // body's promise must be keyed on the stall flag.
  // review cycle 7 (items 5 + 6): the notice is now MOUNTED unconditionally
  // inside the step-3 not-connected arm (an inserted-already-populated live
  // region is unreliably announced), with its message keyed on the stall flag
  // INSIDE the region. The match is scoped to THIS site: the unrelated billing
  // notice (`<p className="dim small" role="status">`, main.jsx ~9100) matched
  // the old file-wide assertion identically, so removing `role="status"` from
  // the stall notice left the suite 33/33 green (cycle-6 mutation finding).
  // MUTATION: dropping `role="status"` (or re-adding the `wizardConnectPollStalled`
  // mount gate) fails here.
  // ⛔ #14907 wave 3 gated this notice to the BUILD fork — it is that arm's
  // standing promise and the only one left on this page.
  assert.match(src,
    /\{!serverHarnessConnected && isBuildFork && \(\s*<p className="dim small" role="status"[^>]*>\s*\{wizardConnectPollStalled\n\s*\?\s*"We haven't been able to check for your connection for a moment[^"]*"\n\s*:\s*''\}/,
    'the stall notice is a live region MOUNTED at step-3 entry on the build fork, and the stall message is keyed on the flag inside it')
  assert.match(src, /wizardConnectPollStalled\n\s*\? "we'll show it as soon as we can check"/,
    'the live-update promise softens while stalled')
})

test('#3428/#2937 (cycle 8 item 9): the not-connected bodies pin their substantive clauses', () => {
  // review cycle 8 item 9: the build body's statement of the write paths that
  // mark a project connected (the agent tools and the /v1/points REST call —
  // #3670) and the self body's clauses had, at the time, no CI-running pin;
  // `tests/e2e/test_dashboard_onboarding.py` covered them, and #4221 has since
  // wired that file into the `dashboard-e2e` job (ci.yml runs it today). The
  // "NOT wired into CI" note this comment used to carry was itself stale. These
  // are the substantive clauses — the ones whose removal would change the
  // meaning, not the wording.
  const src = stripBlockAndWholeLineComments(mainJsx)
  // #3513: `done` moved to index 4 (the Data-sources step took index 3).
  const i = src.indexOf('{wizardStep === 4 && (')
  assert.ok(i > -1, 'the done step renders')
  // ⛔ The end marker used to be the `Go to dashboard` button, deleted by
  // DECISION 12; the bound is the ARCHIVED gate's own CODE.
  const end = src.indexOf('LEGACY_WIZARD_ARCHIVED && welcomeOriented', i)
  assert.ok(end > i,
    'the archived rollback gate must follow the live done branch — refusing a slice to EOF')
  const done = src.slice(i, end)
  const buildStart = done.indexOf("Your project's graph is set up")
  assert.ok(buildStart > -1, 'the build not-connected body is located')
  const buildBody = done.slice(buildStart, done.indexOf('</p>', buildStart))
  assert.match(buildBody,
    /marks a project connected when a write arrives through its agent tools or\s+the <code>\/v1\/points<\/code> REST call/,
    'the build body names the write paths that actually mark a project connected — ' +
    'both the agent tools and the agent-credentialed REST call (#3670)')
  assert.doesNotMatch(buildBody,
    /not\s+through the <code>\/v1\/points<\/code> REST call/,
    'the REST route DOES mark the connection on an agent credential (#3670) — ' +
    'the false negation must not return')
  // ⛔ #14907 wave 3 deleted the self body ENTIRELY (DECISION 12). Its clauses are
  // not reworded — they are gone, and the negative pins below are what makes that
  // deletion falsifiable instead of silent.
  assert.doesNotMatch(done,
    /We haven't seen \{doneHarnessName\} call Tortoise yet/,
    'the missing-observation sentence left this page (it now lives on the harness step)')
  assert.doesNotMatch(done, /the setup, \{doneSetupRemedy\}/,
    'the derived remedy is deleted with the body it repaired')
  assert.doesNotMatch(done, /file\s+its first memory/,
    'the page must not presuppose nothing has been filed (a captured session can have written points)')
  assert.doesNotMatch(done, /hasn't filed anything/,
    'nor assert any graph fact the projection cannot establish')
  // what the self arm says instead (#15763 amending #14907 wave 3):
  assert.match(done, /DECIDE_PROMPT_OPTIONS/,
    'the self arm renders the starter decision options')
  assert.match(done, /<WizardPromptCard\s*\n?\s*text=\{activeDecide\.text\}/,
    'the self arm renders the selected starter prompt')
  assert.match(done, /\{DECIDE_PAYOFF_NOTE\}/,
    'the self arm renders the persistent-memory payoff note')
})

test('#3428/#2937 (cycle 8 item 5): the stall flag is cleared when the done step is LEFT, not only on re-entry', () => {
  // The flag was reset only inside the poll effect's setup, which early-returns
  // when `wizardStep !== 4` — so leaving the done step after a stall kept it set and
  // re-entering committed one paint frame with the live region already holding
  // the message (not announced) and the body rendering the softened clause the
  // poll was about to retract. MUTATION: dropping this effect (leaving only the
  // in-effect reset) fails here.
  const src = stripBlockAndWholeLineComments(mainJsx)
  assert.match(src,
    /React\.useEffect\(\(\) => \{\s*if \(wizardStep !== 4\) setWizardConnectPollStalled\(false\)\s*\}, \[wizardStep\]\)/,
    'leaving the done step clears the stall flag so re-entry cannot paint a withdrawn promise')
})

test('#2912: the build-fork blocks own their rhythm (no inline margins stacking on the gap)', () => {
  const src = stripBlockAndWholeLineComments(mainJsx)
  const i = src.indexOf('<div className="connect-build">')
  assert.ok(i > -1, 'the build-fork container exists')
  // review cycle 2 (P2-3): assert the end index before slicing (lost-marker
  // contract — a rename of the sibling arm must fail, not widen to EOF).
  const buildEnd = src.indexOf(') : (!capNotice ? (', i)
  assert.notEqual(buildEnd, -1,
    'the build-fork slice end marker ("owner connect branch") must exist — refusing a slice to EOF')
  const build = src.slice(i, buildEnd)
  assert.match(build, /<pre className="snippet" style=\{\{ margin: 0 \}\}>/,
    'the snippet has no margin of its own')
  assert.doesNotMatch(build, /marginTop: '0\.9rem'/,
    'the SDK button row must not add a margin on top of the block gap')
  assert.doesNotMatch(build, /marginBottom: '0\.75rem'/,
    'the SDK caption must not add a margin on top of the block gap')
})

// ── #3218 (reported from a live walkthrough) ──────────────────────────────

// The numbered circles must match the parts the USER performs. The four
// config-writing leaves (#3232: Claude Code and Codex joined Pi/Cursor) have
// three (key → set up → restart/verify) and Claude Desktop/Web have three
// (key → connector → hand Claude the workflows); before this the third part
// rendered as a bare caption inside block 2, so the step count lied.
test('#3218: every multi-part connect procedure renders a numbered step 3', () => {
  const owner = ownerBranch()
  // the derivation: one declaration + exactly TWO procedures that own a step 3
  assert.match(owner, /let procedureTail = null/,
    'the tail is derived in the same block as the procedure')
  assert.equal((owner.match(/procedureTailTitle =/g) || []).length, 3,
    'one `let` declaration + exactly two assignments (the four config-writing leaves + ' +
    'Claude Desktop/Web) — Codex Desktop must leave the tail null')
  // the config-writing leaves: the restart-and-verify card is its own numbered block
  assert.match(owner, /procedureTailTitle = `Restart \$\{HARNESS_NAMES\[leaf\]\} and verify`/,
    'the config-writing leaves title their step 3 after the restart (naming the GROUP leaf)')
  assert.match(owner, /procedureTailTitle = 'Give Claude the Tortoise workflows'/,
    'Claude Desktop/Web title their step 3 after the prompt hand-off')
  assert.match(owner, /<WizardBlock step=\{nextBlockStep\(\)\} title=\{procedureTailTitle\}>\s*\{procedureTail\}/,
    'the tail renders as its own derived-ordinal block (the third part is never a bare caption)')
  // gated exactly like step 2 — a numbered heading with nothing under it is the
  // #2912 defect this file already pins for step 2
  assert.match(owner, /\{procedureTail && \(\s*<WizardBlock step=\{nextBlockStep\(\)\}/,
    'the tail block renders only when a tail exists')
  // #14907 REVERSES the old "no key → no procedure" pin: both procedure blocks
  // are now rendered unconditionally, because gating them hid the instructions
  // from every user without a key in the browser.
  assert.doesNotMatch(owner, /\{harnessKey && \(\s*<>\s*<WizardBlock/,
    'the procedure blocks are NOT key-gated (#14907)')
  // #3232 review (P2): the continue label's group must be the SAME derivation as
  // the procedure split. It was a second literal list — `['pi','cursor']` — so
  // when Claude Code / Codex gained the restart/verify block they kept the
  // single-prompt "I've set it up" label while rendering three blocks.
  // MUTATION: re-introducing a literal leaf list here reds the
  // `doesNotMatch(/\['pi', 'cursor'\]…/)` assertion below; re-keying the label on
  // a GROUP ternary instead reds the destination-literal assertion above it.
  // (Named by property, not by ordinal — "the second assertion" stops being
  // true as soon as anything is inserted, which is the class #14918 c13 closed.)
  // #14907: the advance label names the DESTINATION the wizard actually goes to
  // (the data-sources step), not the dashboard.
  assert.match(owner, /: 'Done — continue to data sources'\)\}/,
    'the advance button names the next step in the wizard, not the dashboard')
  assert.doesNotMatch(owner, /\['pi', 'cursor'\]\.includes\(wizardHarness\)/,
    'no second literal leaf list may re-appear for the continue label')
  // ⛔ review cycle 9: the correction above was applied to ONE of the two advance
  // labels. The mint-cap remedy — reachable by any capped owner/admin who pastes a
  // durable key, the only gate on that button — still said "Continue to dashboard"
  // while `wizardHarnessContinue` ends in `setWizardStep(3)`, the data-sources
  // step. No e2e enumerates that third literal, so it needs a pin: NO advance
  // label may name the dashboard while the button goes to step 3.
  assert.doesNotMatch(mainJsx, /'Continue to dashboard'/,
    'no advance label may name the dashboard — every advance lands on the data-sources step')
  assert.match(mainJsx, /'Continue to data sources'/,
    'the cap-remedy advance names its real destination too')
})

// #3218 (item 3): the parenthetical beside the key said "shown once", which
// does not match the runtime — the plaintext is React state that stays visible
// for the whole connect step, is never persisted, and is dropped on exit. The
// visibility window AND the recovery path are now stated on their own line.
test('#3218: the key surfaces state the visibility window + the recovery path, never "shown once"', () => {
  const connect = connectStep()
  assert.match(mainJsx, /const KEY_VISIBILITY_NOTE = `Visible only while you're on this step\. Save it in your password manager \(like 1Password\) now, because we can't show it again after you leave setup\. You can create another key from the API Keys page; rotating replaces this key, so your agent would need the new one\.`/,
    'ONE shared note so the three key surfaces cannot drift')
  assert.doesNotMatch(connect, /shown once/,
    'the connect step must not claim the plaintext is unrecoverable-after-one-paint')
  assert.match(connect, /<p className="dim small">Your API key:<\/p>/,
    'the key row labels the token without the parenthetical that was too long')
  // review cycle 1 (P1): the note must NOT be gated on the separate-key row.
  // `wizardKeyMode` defaults to 'included', so on the commonest path no row
  // renders — a note living inside keyDisplayRow would leave that path with no
  // cue at all (and this diff removed the old caption's "shown once" cue).
  assert.doesNotMatch(connect, /keyDisplayRow = [\s\S]{0,400}?KEY_VISIBILITY_NOTE/,
    'the note must live OUTSIDE keyDisplayRow (it has to render in every mode)')
  assert.match(connect, /\{keyDisplayRow\}[\s\S]{0,700}?<p className="wizard-note">\{KEY_VISIBILITY_NOTE\}<\/p>/,
    'the shared key block renders the note after the (optional) row')
  assert.match(connect, /Copy your API key now\./,
    'the build-fork caption is short — the note owns the window + recovery text')
  assert.doesNotMatch(connect, /Your API key is visible while you&apos;re on this step/,
    'the build fork must not restate the note\u2019s opening clause (review cycle 1, P2)')
  assert.equal((stripBlockAndWholeLineComments(mainJsx).match(/KEY_VISIBILITY_NOTE/g) || []).length, 4,
    'one definition + three renders (shared key block, Codex Desktop block, build fork)')
  // #3218 (a11y): the circle ordinal is aria-hidden, so the heading's
  // accessible name must carry it — otherwise a screen reader hears three
  // unnumbered sibling h2s.
  assert.match(mainJsx, /<h2 className="wizard-block-title" aria-label=\{step != null \? `Step \$\{step\}: \$\{title\}` : undefined\}>/,
    'the numbered heading exposes its ordinal to assistive tech')
})

// #3218 (item 3, hygiene): the plaintext-clearing set is uniform across the
// connect step's exits. NOTE: the only exits that can hold a live key are
// wizardComplete and the header escape (both drop welcomeKey too) — the
// build-fork handler this pins is its NO-KEY arm, so this is a drift guard for
// a future key-present exit, not a leak fix.
test('#3218/#3428: every wizard exit inside the connect step clears the in-memory plaintext and the cap flag', () => {
  const connect = connectStep()
  const exits = [...connect.matchAll(/setWelcomeMode\(false\)/g)]
  assert.ok(exits.length >= 1, 'the connect step has at least one exit')
  for (const m of exits) {
    assert.match(connect.slice(m.index, m.index + 220), /setWizardDurableKey\(''\)/,
      'each connect-step exit must drop the plaintext it was showing')
    // review cycle 6 (item 6): the same "cannot outlive the step" contract
    // covers `wizardDurableCapped` — cycle 5 added it to three exits and missed
    // the "Manage API keys" link, so a capped build-fork owner who left through
    // it re-entered with the done screen's "(running it creates a fresh key)"
    // clause permanently dropped. MUTATION: deleting `setWizardDurableCapped(false)`
    // from any connect-step exit fails here.
    assert.match(connect.slice(m.index, m.index + 220), /setWizardDurableCapped\(false\)/,
      'each connect-step exit must also drop the mint-402 cap flag')
  }
})

test('#3428/#2937: logout drops the connect-step cap flag with the rest of the durable-key state', () => {
  // review cycle 7 (item 4): the mint-402 cap flag is session/team-scoped, like
  // the key state beside it. `logout()` was the one connect exit that cleared
  // the four key flags but not `wizardDurableCapped`.
  // SCOPED to the logout body — a file-wide cluster match was VACUOUS: the same
  // five-line clear exists in `wizardComplete`, so the first version of this pin
  // stayed green when the logout clear was deleted (caught by the cycle-7
  // mutation run). `slice()` ends at the NEXT `setWelcomeKey('')`, which is the
  // logout body's own.
  // MUTATION: deleting `setWizardDurableCapped(false)` from logout fails here.
  const logout = slice('async function logout() {', "setWelcomeKey('')", 'logout head')
  assert.match(logout,
    /setWizardDurableKey\(''\)\n\s*setWizardDurablePaste\(''\)\n\s*setWizardDurableError\(''\)\n\s*setWizardDurableCapped\(false\)\n\s*setWizardShowPaste\(false\)/,
    'logout clears the mint-402 cap flag alongside the durable-key state')
})

// #3218 (item 2 follow-up, review cycle 1 P1): the numbered circles and the
// card labels must not carry competing numberings — a heading reading "3 Restart
// Pi and verify" above a button reading "Copy step 2 prompt" told the user two
// different things about the same card.
test('#3218: the prompt-card labels describe the prompt, never a rival step number', () => {
  const owner = ownerBranch()
  assert.doesNotMatch(owner, /'Copy step \d prompt'/,
    'no card label may carry its own step number once the circles own the order')
  // #4880: the labels are DATA in wizardPrompts.js — assert both that the JSX
  // renders them and that they still describe the prompt they sit on.
  assert.match(owner, /label=\{WIZARD_CAPTIONS\.connectLabel\}/, 'the block-2 card names the connect prompt')
  assert.match(owner, /label=\{WIZARD_CAPTIONS\.verifyLabel\}/, 'the block-3 card names the verify prompt')
  // #14907 wave 3 (review cycle 2, P2): multi-select renders this block once per
  // ticked harness, so a leaf-INDEPENDENT label is not a unique landmark name.
  // Every per-group card carries the harness display name as its discriminator.
  assert.match(owner, /label=\{WIZARD_CAPTIONS\.connectLabel\} region=\{displayName\}/,
    'the group renderer passes the harness display name into the connect card')
  assert.match(owner, /label=\{WIZARD_CAPTIONS\.verifyLabel\} region=\{displayName\}/,
    'the group renderer passes the harness display name into the verify card')
  // ⛔ AND EVERY PER-GROUP CARD MUST CARRY IT — one assertion per LABEL BRANCH, not
  // one per rendered pair: the first version pinned only `connectLabel` and
  // `verifyLabel`, so dropping the discriminator from the three other per-group
  // cards (the `codexDesktop` config card, and the `workflowsLabel` card rendered
  // by BOTH the keyless-Claude and ChatGPT branches) left the whole suite green
  // (measured by mutation in review). Those are not decorative: ticking
  // `claude-desktop` + `claude-web` renders two `workflowsLabel` cards, which is
  // the duplicate `role="region"` name this discriminator exists to prevent.
  assert.match(owner, /label=\{WIZARD_CAPTIONS\.workflowsLabel\} region=\{displayName\}/,
    'the Claude Web/Desktop block-3 card names the workflows prompt AND carries the per-group region')
  assert.equal((owner.match(/label=\{WIZARD_CAPTIONS\.workflowsLabel\} region=\{displayName\}/g) || []).length, 2,
    'BOTH branches that render the workflows card (keyless Claude and ChatGPT) carry the region — '
    + 'one is not enough, and the card is the one a two-Claude-leaves tick renders twice')
  assert.match(owner, /label=\{HARNESS_COPY_LABEL\.codexDesktop\} region=\{displayName\}/,
    'the codexDesktop config card carries the region too — it renders per group like the others')
  assert.equal(WIZARD_CAPTIONS.connectLabel, 'Copy the connect prompt')
  assert.equal(WIZARD_CAPTIONS.verifyLabel, 'Copy the verify prompt')
  assert.equal(WIZARD_CAPTIONS.workflowsLabel, 'Copy the workflows prompt')
})

// #3218 (item 4): the agent is told to install the skills BEFORE it is told to
// restart — the old order (restart, then install) made an agent that acted on
// the cue load the skills directory before the skills existed.
// #3232: the same ordering applies to EVERY config-writing leaf (the loop below
// is derived from HARNESS_SELF_INSTALL, so a new family is covered on arrival). Claude
// Code and Codex used to be excluded because their single prompt carried the
// verify in-session; they now render the two-block shape, so the invariant is
// asserted over the whole self-install set — a new leaf cannot join without
// the skills-before-restart order.
test('#3218/#3232: every config-writing step-1 prompt installs the skills before the restart note', () => {
  // #4365/#4880: asserted on the RENDERED prompt. The builders moved to
  // wizardPrompts.js — an importable, JSX-free module — so this now reads what
  // the agent actually receives. The former source-shape read could not
  // distinguish a reordered interpolation from a rendered reorder, and that
  // mechanism is what produced five false greens (#4880).
  for (const h of HARNESS_SELF_INSTALL) {
    const p = wizardPromptText(h, 1, 'tk_test', 'included')
    // the rendered body reads "Then install the Tortoise skills (…)" — the
    // capitalised form belongs to the universal command's claim line.
    const INSTALL = /install the Tortoise skills/i
    const iInstall = p.search(INSTALL)
    const iOnboarding = p.indexOf(ONBOARDING_INSTRUCTIONS)
    const iRestart = p.indexOf('Tell me when to restart')
    assert.ok(iInstall > -1, `${h}: the step-1 prompt tells the agent to install the skills`)
    assert.ok(iOnboarding > iInstall,
      `${h}: the skills install must precede the onboarding instructions`)
    // #4365: the restart cue is a hand-back an agent may stop at, so the
    // onboarding document — what it follows to finish setup — must not sit
    // after it, and nothing actionable may follow it.
    assert.ok(iRestart > iOnboarding,
      `${h}: the onboarding instructions must precede the restart cue`)
    assert.ok(p.slice(iRestart).startsWith(
      `Tell me when to restart ${HARNESS_NAMES[h]}.`),
      `${h}: the restart cue names the harness`)
    // "Nothing actionable may follow the cue" — IMPLEMENTED, not just claimed:
    // the cue is a hand-back, so what follows it is pinned exactly (the docs
    // line and nothing else). A note inserted after it ("Then delete ~/.pi")
    // was GREEN against an earlier revision that only rejected the install
    // phrase while its comment claimed this stronger property.
    // Line-based, not byte-exact: a trailing newline renders harmlessly and must
    // not be a false red, while an inserted actionable note still fails.
    const tailLines = p.slice(iRestart).split('\n')
    assert.equal(tailLines[0], `Tell me when to restart ${HARNESS_NAMES[h]}.`,
      `${h}: the restart cue names the harness`)
    assert.deepEqual(tailLines.slice(1).filter((line) => line.trim() !== ''),
      ['Docs: https://premiselabs.co/tortoise/docs'],
      `${h}: the restart cue must be the last actionable line — only the docs line may follow it`)
    assert.ok(!INSTALL.test(p.slice(iRestart)),
      `${h}: the restart-before-skills order must not come back`)
  }
})

// #3232: the MCP session boundary — no prompt may ask for a server-dependent
// call in the session that WROTE the config. `tortoise_health` and
// `tortoise_create_point` only succeed once the client has loaded that config,
// so both live in the LATER numbered block, after the restart cue. Both calls
// matter: `tortoise_create_point` is what triggers the server-side onboarding
// auto-complete (`_maybe_onboarding_auto_complete`), so moving only the verify
// would leave the memory write unsatisfiable. Before this fix Claude Code and
// Codex emitted ONE prompt carrying both calls with no restart cue anywhere in
// the flow (Pi/Cursor already had the two-block handshake).
test('#3232: every config-writing prompt crosses the MCP session boundary before it calls the server', () => {
  const SERVER_CALLS = ['tortoise_graph_overview', 'tortoise_create_entity']
  const RETIRED_CALLS = ['tortoise_health', 'tortoise_create_point']
  // R4 (branch neutrality): the copy may state what a RESTARTED session
  // guarantees, never what a client can or cannot do — C2 is documented-flow
  // supported, not reproduced, so a capability claim could outlive the fact.
  const FORBIDDEN = [
    /cannot reload/i, /can't reload/i, /won't see it until/i,
    /must restart for the client/i, /only at next session start/i,
  ]
  for (const h of HARNESS_SELF_INSTALL) {
    const step1 = wizardPromptText(h, 1, 'tk_test', 'included')
    const step2 = wizardPromptText(h, 2, 'tk_test', 'included')
    // (a) the cue block (step 1) carries NEITHER server-dependent call — the
    // old Claude/Codex body asked for both before any restart could load them
    for (const call of [...SERVER_CALLS, ...RETIRED_CALLS]) {
      assert.equal(step1.indexOf(call), -1,
        `${h}: the pre-restart block must not ask for ${call}`)
    }
    // (b) the LATER block is the shared verify/file block and carries BOTH advertised calls
    assert.equal(step2, WIZARD_STEP2_TEXT,
      `${h}: the post-restart block must be the shared verify/file block`)
    for (const call of SERVER_CALLS) {
      assert.ok(step2.includes(call), `${h}: the post-restart block carries ${call}`)
    }
    for (const call of RETIRED_CALLS) {
      assert.equal(step2.indexOf(call), -1,
        `${h}: the post-restart block must not ask for retired ${call}`)
    }
    // (c) branch neutrality on both blocks
    for (const re of FORBIDDEN) {
      assert.ok(!re.test(step1) && !re.test(step2),
        `${h}: the copy must not claim what a client can or cannot do (${re})`)
    }
  }
})

test('#15764: multi-select keyed harnesses render wizardKeyAffordance (#wizard-paste-row) in at most one group', () => {
  assert.match(mainJsx, /const keyBlockLeaf = wizardHarnesses\.find\(\(lh\) => !HARNESS_OAUTH\.includes\(lh\)\) \|\| null/,
    'keyBlockLeaf must select the single first ticked keyed harness')
  const owner = ownerBranch()
  const keyAffordanceReads = owner.match(/\bwizardKeyAffordance\b/g) || []
  assert.equal(keyAffordanceReads.length, 2,
    'renderHarnessGroup has two keyed arms (codexDesktop + shared) that render wizardKeyAffordance')
  const guardedReads = owner.match(/leaf === keyBlockLeaf \?[\s\S]{0,600}?wizardKeyAffordance/g) || []
  assert.equal(guardedReads.length, 2,
    'every renderHarnessGroup arm rendering wizardKeyAffordance must be gated on leaf === keyBlockLeaf so #wizard-paste-row never duplicates')
})

// ── #2865: key-less OAuth on the LIVE Claude Desktop / Claude Web leaves ───
// The issue premise ("add an OAuth affordance") pointed at DEAD CODE:
// `HARNESS_OAUTH` had ONE render consumer (`{LEGACY_WIZARD_ARCHIVED && …}`)
// and `LEGACY_WIZARD_ARCHIVED = false`. These assertions are anchored on the
// LIVE connect step (`connectStep()`), never on the archived block — the
// archived block still contains the old `Request headers` recipe by design.
test('#2865: the live connect step makes the two Claude leaves key-less OAuth', () => {
  const connect = connectStep()
  // the live branch keys off the shared vocabulary, not a second literal list
  // #14907 wave 3: the group's leaf decides (`wizardKeyless`).
  // ⛔ code-review P2: the key-less rule reads the WHOLE selection (`allKeyless` —
  // every ticked leaf key-less), not the primary pick: with Claude Web ticked first
  // and Cursor second, "no API key is needed" sat above a group that opens with
  // "Get your API key". One derivation, read by the lede and the advance label.
  assert.match(connect, /const wizardKeyless = HARNESS_OAUTH\.includes\(leaf\)/,
    'the live OAuth branch reads HARNESS_OAUTH (one vocabulary with harnesses.js)')
  assert.match(stripComments(mainJsx),
    /const allKeyless = wizardHarnesses\.length > 0\s*\n\s*&& wizardHarnesses\.every\(\(h\) => HARNESS_OAUTH\.includes\(h\)\)/,
    'the key-less derivation reads the whole ticked set through the same list — a MIXED selection '
    + 'must not claim a key-less journey')
  assert.match(connect, /\{wizardConnectBusy \? 'Checking…' : \(allKeyless/,
    'and the advance label reads that ONE derivation (not a second, narrower copy of it)')
  // a key-less leaf opens on the CONNECTOR block — no "1 Get your API key"
  // step. #3218's numbered prompt block still follows it, so the arm is a
  // fragment wrapping (connector → prompt), never a key block.
  assert.match(connect, /: wizardKeyless \? \(\s*(?:<>\s*)?<WizardBlock step=\{nextBlockStep\(\)\} title=\{procedureTitle\}>/,
    'a key-less OAuth leaf opens on the connector block, never a key block')
  assert.match(connect, /\{procedureTail && \(\s*<WizardBlock step=\{nextBlockStep\(\)\} title=\{procedureTailTitle\}>/,
    '#3218: the prompt hand-off keeps its own numbered block on the key-less leaf too')
  // the recipe: connector name + canonical URL + sign-in → Organization choice →
  // Authorize. PRESENCE only — the order of those last two acts is pinned by
  // tests/test_harness_mcp_config.py::test_9660_the_org_choice_precedes_authorize_on_every_recipe_carrier
  // (the consent page disables Authorize until the org chooser has a value).
  // #14907 wave 3: the group renderer's own return is the end marker (the
  // procedure derivation used to be followed directly by the page's return; the
  // group body now returns its own fragment first).
  const oauth = slice("} else if (wizardKeyless) {", '\n    return (',
                      'live OAuth branch')
  assert.match(oauth, /Add custom connector/,
    'the recipe names Add custom connector')
  assert.match(oauth, /<code>\{CANONICAL_MCP_URL\}<\/code>/,
    'the Server URL is the canonical connector constant (matches the PRM resource)')
  assert.match(oauth, /sign in/, 'the recipe has a sign-in step')
  assert.match(oauth, /<strong>Authorize<\/strong>/, 'the recipe has an Authorize step')
  assert.match(oauth, /Pick the Organization/, 'the recipe has an org chooser step')
  assert.match(oauth, /Leave <strong>Request headers<\/strong> empty/,
    'the recipe tells the user the header field is empty, not required')
  assert.match(oauth, /wizardWorkflowsText\('', 'included'\)/,
    'the prompt is composed KEY-LESS (a connector surface never carries a key)')
  // …and NO credential recipe survives on these surfaces.
  assert.doesNotMatch(oauth, /Authorization: Bearer/,
    'no Bearer recipe may render on a Claude connector surface')
  assert.doesNotMatch(oauth, /wizardHeaderCodeStyle/,
    'the old connector header literal must be gone')
  assert.doesNotMatch(oauth, /rolling out in Anthropic/,
    'the beta Request-headers caveat must be gone (it is the blocker, not a hint)')
  assert.doesNotMatch(oauth, /use the Claude Code surface instead/,
    'the divert-to-another-tab escape hatch must be gone')
  assert.doesNotMatch(oauth, /harnessKey/,
    'nothing in the key-less recipe may depend on a key')
  // the whole live connect step no longer mentions the beta caveat anywhere
  assert.doesNotMatch(connect, /rolling out in Anthropic/,
    'no surface in the live connect step may carry the beta caveat')
})

test('#2865: the two Claude tabs are no longer hidden from members', () => {
  // This call site came in from main (#3218-era drift) under the OLD local
  // helper name `stripComments`; #3012 renamed that divergent sibling to
  // stripBlockAndWholeLineComments, so the name must follow or this throws a
  // ReferenceError (it is not imported from ./testSupport.js either).
  const src = stripBlockAndWholeLineComments(mainJsx)
  // the old gate was `isOwnerAdmin && !capNotice` — role-only, which sent every
  // member to a paste-a-key row and made an OAuth connect unreachable.
  assert.doesNotMatch(src, /\)\s*:\s*\(isOwnerAdmin && !capNotice \? \(/,
    'the connect-step gate must no longer be role-only')
  assert.match(src, /\)\s*:\s*\(!capNotice \? \(/,
    'the connect-step gate is the cap remedy alone (capNotice is owner/admin-only)')
  // a member on a KEYED leaf keeps a paste escape, never a mint CTA that 403s
  assert.match(connectStep(),
    /const wizardKeyAffordance = connectGate\.mode === 'error'[\s\S]{0,400}?: wizardPasteRow/,
    'the keyed-leaf no-key branch is load- and role-aware (members get the paste row)')
  assert.match(ownerBranch(), /\bwizardKeyAffordance\b/,
    'the key block renders the derived affordance')
  // the member-only dead-end subtree must be gone, not left unreachable
  assert.doesNotMatch(src, /Only owners and admins can create API keys in this dashboard/,
    'the pre-#2865 member paste-only subtree is deleted (no unreachable branch)')
  // the step-2 lede must not promise a key to a member on an OAuth leaf
  const lede = src.slice(src.indexOf('if (wizardStep === 2) {'),
                        src.indexOf('if (wizardStep === 2) {') + 2600)
  // #14907 wave 3 (code-review P2): the arm's population grew to every
  // key-less selection (it was Claude-only when the copy named Claude), so the
  // sentence is generic — a {chatgpt}-only selection must not read "Claude signs in".
  const oauthLede = lede.indexOf('the connector signs in to Tortoise')
  const memberLede = lede.indexOf('Paste an API key to connect your agent.')
  assert.ok(oauthLede > -1, 'the OAuth leaves get their own lede')
  assert.ok(oauthLede < memberLede,
    'the OAuth lede must precede the member paste lede (a member on Claude Desktop must not be told to paste a key)')
})

test('#2865: a user holding a key does NOT get a key row on a key-less OAuth leaf', () => {
  // The issue asks explicitly whether the key path survives. Decision: on these
  // two leaves it is retired (HARNESS_OAUTH is explicit and the AC calls them
  // "unconditionally key-less") — the key-less single block never renders
  // keyDisplayRow, the pills, or the step-2 gate, so a held key cannot leak in.
  const connect = connectStep()
  // #9660: the ChatGPT arm renders BEFORE the key-less Claude arm, so the
  // ternary now opens with a negation — the marker names both halves.
  const i = connect.indexOf(': wizardKeyless ? (')
  assert.ok(i > -1, 'the key-less branch exists')
  // review cycle 2 (P2-3): assert the end index before slicing (lost-marker
  // contract — a dropped/renamed Desktop arm must fail, not widen to EOF).
  const keylessEnd = connect.indexOf(") : leaf === 'codexDesktop'", i)
  assert.notEqual(keylessEnd, -1,
    'the key-less slice end marker (the Codex Desktop arm) must exist — refusing a slice to EOF')
  const keylessBlock = connect.slice(i, keylessEnd)
  assert.doesNotMatch(keylessBlock, /keyDisplayRow/,
    'no key row on a key-less OAuth leaf')
  assert.doesNotMatch(keylessBlock, /keyModeToggleable/,
    'no key-mode pills on a key-less OAuth leaf')
  assert.doesNotMatch(keylessBlock, /\{harnessKey &&/,
    'the key-less leaf block is not key-gated')
})

// ── #3783: the connect step offers the EXISTING key instead of minting ───────
// The behavioral contract (which mode the gate resolves) is EXECUTED in
// connectKeyGate.test.js. These are the cheap structural backstops: the
// affordance exists, its primary action routes to the existing key rather than
// minting, and the API Keys table gives the unnamed provisioned key an identity.
test('#3783: the existing-key affordance routes to the key instead of minting', () => {
  const connect = connectStep()
  // the affordance exists and names the existing key
  assert.match(connect, /const wizardExistingKeyAffordance = \(/,
    'the existing-key affordance is defined in the connect step')
  assert.match(connect, /Your organization already has an API key/,
    'it names the key that already exists')
  // the PRIMARY action is the reuse route (keys tab), not the mint
  assert.match(connect,
    /className="btn-primary small"\s*\n\s*onClick=\{\(\) => \{ setWelcomeMode\(false\); setWizardDurableKey\(''\); setWizardDurablePaste\(''\); setWizardDurableError\(''\); setWizardDurableCapped\(false\); setWizardShowPaste\(false\); setTab\('keys'\) \}\}>\s*\n\s*Use an existing key →/,
    'the primary action leaves for the API Keys tab (where the key can be rotated), clearing the in-memory plaintext')
  // the mint is DEMOTED and its cost named
  assert.match(connect, /Create a new key instead/,
    'a fresh mint is still offered, but as an explicit secondary choice')
  // #4353: the allowance-cost sentence moved into keyAllowance.js
  // (`existingKeyNoteFrom`) so the at-cap arm returns the canonical remedy
  // instead of the rotate instruction. The runtime STRING (including the cost
  // clause) is executed in keyAllowance.test.js; here we pin that the
  // affordance renders the derivation rather than an inline literal.
  assert.match(connect, /\{existingKeyNoteFrom\(team, keys\)\}/,
    'the note renders the derived copy (never an inline literal sentence)')
  // review P1: the BUILD fork's step-2 no-key branch rendered its OWN raw mint
  // CTA (and its own member dead-end copy) — the arm the first fix missed, so an
  // owner whose org already held a usable durable row still burned a second slot
  // there. The DECISION is executed in connectKeyGate.test.js; this pins that the
  // build arm CONSUMES that one derivation instead of re-implementing it.
  const buildFork = slice('{wizardStep === 2 && (isBuildFork ? (', ') : (!capNotice ? (',
                          'build fork connect arm')
  assert.match(buildFork, /\{wizardKeyAffordance\}/,
    'the build fork renders the shared gate-derived affordance (never a raw mint CTA)')
  assert.doesNotMatch(buildFork, /onClick=\{wizardMintDurableKey\}/,
    'the build fork must not own a mint CTA outside the gate — a usable existing key ' +
    'would be bypassed and a second slot minted (#3783)')
  // review P2: the Overview answered "is a key live" with its own
  // `durableConnect.source === 'rows-durable'` — a second derivation that agreed
  // today but could drift. One question, one gate.
  // The shared, quote-aware stripper — NOT the local
  // `stripBlockAndWholeLineComments` above, which leaves inline/trailing `//`
  // intact, so a trailing comment carrying the pinned text kept a pin green
  // (the file-wide unification is #3102's).
  const src = stripComments(mainJsx)
  assert.doesNotMatch(src, /durableConnect\.source === 'rows-durable'/,
    'no surface may re-derive the rows-durable source outside connectKeyGate')
  // #4637: the Overview's live-key claim is ONE derivation — `ownerKeyLive` of
  // the gate's mode — and since the cycle-6 restructuring it is not a statement
  // in main.jsx at all: BOTH owner arms spread `ownerCardProps({ variant,
  // isBuildFork, connectGate })` from the note module, whose `keyLive` comes from
  // `ownerKeyLive(connectGate.mode)`. The old inline form tested the gate but ALSO
  // the in-memory `snippetKey`, which stays truthy after its row is revoked (the
  // gate's `durableConnectKey` row-truth check drops it), so the card could claim
  // a key was live with nothing usable behind it. The member arm keeps its own
  // key-state branch: its two lead-ins assert nothing about which key is usable.
  //
  // A source pin is no longer the guard for the derivation: the note module's
  // render tests EXECUTE `ownerKeyLive`/`ownerCardProps`/`keyTabAffordance`, and
  // `onboardingEmptyStateKeyNote.test.js` additionally COMPILES these call sites
  // and asserts the effective props for every gate mode (a spread, an alias or a
  // wrapped second authority changes the value and fails there). What is pinned
  // here is the negative that keeps the derivation in the module: main.jsx must
  // not call the gate authority itself.
  assert.doesNotMatch(src, /ownerKeyLive\(/,
    'main.jsx must not derive the live-key fact itself — the note module owns it')
  assert.equal((src.match(/ownerCardProps\(\{/g) || []).length, 2,
    'both owner arms must spread the one prop derivation')
  assert.equal((src.match(/keyTabAffordance\(\{/g) || []).length, 1,
    'the re-entry affordance must apply the module derivation at exactly one site')
  assert.match(src, /\(snippetKey \|\| connectGate\.mode === 'existing'/,
    'the member arm of the re-entry card still consults the gate for its key state')
  // BOTH keyed arms render the derived affordance (no drift between them)
  assert.equal((src.match(/\bwizardKeyAffordance\b/g) || []).length, 4,
    'one definition + exactly three render sites (build fork + shared arm + Codex Desktop arm)')
})

test('#3783 (review P2): an unloaded rows payload is a WAIT state — never a mint CTA', () => {
  // The gate's decision is EXECUTED in connectKeyGate.test.js; this pins the
  // main.jsx wiring: `keysLoaded` starts false, flips on a successful keys load,
  // resets on logout/switch, is passed to the gate, and the derivation renders
  // the wait state (no mint, no paste) while the mode is 'loading'.
  const src = stripBlockAndWholeLineComments(mainJsx)
  assert.match(src, /const \[keysLoaded, setKeysLoaded\] = React\.useState\(false\)/,
    'the rows-loaded flag starts unknown, not empty')
  assert.match(src, /setKeys\(Array\.isArray\(k\) \? k : k\.keys \|\| \[\]\)\n\s*setKeysLoaded\(true\)/,
    'a successful keys fetch marks the rows loaded')
  assert.equal((src.match(/setKeysLoaded\(false\)/g) || []).length, 2,
    'logout and team-switch both reset the flag (the switch then reloads)')
  assert.match(src, /const connectGate = connectKeyGate\(welcomeKey, keys, keysLoaded, !!keysLoadError\)/,
    'the live load state — and its failure — are passed to the gate')
  assert.match(connectStep(), /const wizardLoadingKeyAffordance = \(/,
    'the wait affordance exists')
  assert.doesNotMatch(slice('const wizardLoadingKeyAffordance = (',
                            'const wizardKeysUnavailableKeyAffordance = (',
                            'loading affordance'),
    /wizardMintDurableKey/,
    'the wait state must not offer the mint')
})

test('#3783 (review P2): a FAILED or stalled rows read is ACTIONABLE — a retry, never a dead wait', () => {
  // The dead end this closes: `keysLoaded` flips on SUCCESS only, so a failed
  // GET left the wizard on the wait state with no action and no failure exit —
  // the only recovery was a full page reload. Pins: the failure is recorded,
  // the wait is bounded, and BOTH unresolved states route to a retryable
  // affordance that still withholds the mint (offering one re-opens the
  // slot burn #3783 fixed).
  //
  // The BOUND's re-arm (the effect, its deps, the nonce bump) is NOT pinned
  // here: the second pass pinned it as source text and a reviewer showed the
  // pin survives reverting the deps array to `[keysLoaded]` — it reports a
  // spelling, not a behaviour. It is EXECUTED in keysLoadRearmExec.test.js.
  const src = stripBlockAndWholeLineComments(mainJsx)
  // (1) the failure is RECORDED where the gate can see it, and cleared on a
  // later success (a stale failure must not survive a successful retry).
  assert.match(src, /setKeysLoadError\(\s*\n\s*\(e && e\.message\)/,
    'a failed keys read records its error (the gate resolves the retryable error state)')
  assert.match(src, /setKeysLoaded\(true\)\n\s*setKeysLoadError\(''\)/,
    'a successful keys read clears the recorded failure')
  assert.match(src, /function resetKeysLoadUnresolved\(\) \{\n\s*setKeysLoadError\(''\)/,
    'ONE shared reset clears the failure for every fresh read (logout, team switch, retry)')
  assert.equal((src.match(/setKeysLoadError\(''\)/g) || []).length, 2,
    'the only clears are the shared reset helper and a successful read — a stale failure ' +
    'must never render as the new state (a hand-rolled clear elsewhere would also lose the re-arm)')
  // (2) the wait is BOUNDED — a request that never settles produces no
  // rejection, so the timer is the only thing that turns a hang into a retry.
  // (Its RE-ARM is executed in keysLoadRearmExec.test.js.)
  assert.match(src, /const t = setTimeout\(\(\) => setKeysLoadSlow\(true\), KEYS_LOAD_SLOW_MS\)/,
    'an unresolved keys read is bounded — a hang degrades to the retryable state')
  assert.match(src, /const KEYS_LOAD_SLOW_MS = \d+/,
    'the bound is a named constant')
  // (3) the retryable affordance offers the retry and withholds the mint.
  const unavailable = slice('const wizardKeysUnavailableKeyAffordance = (',
                            'const wizardKeyAffordance = connectGate.mode',
                            'keys-unavailable affordance')
  assert.match(unavailable, /onClick=\{wizardRetryKeysLoad\}/,
    'the unresolved state offers the in-place retry (the dead end had no action at all)')
  assert.doesNotMatch(unavailable, /wizardMintDurableKey/,
    'the unresolved state must NOT offer the mint — an unread inventory is not "no key" (#3783)')
  // (4) the retry re-issues the load the mount used, through the shared reset
  // (which clears the failure, RE-ARMS the wait bound, and is executed in
  // keysLoadRearmExec.test.js).
  assert.match(src, /function wizardRetryKeysLoad\(\) \{\n\s*resetKeysLoadUnresolved\(\)\n\s*loadAll\(''\)\.catch/,
    'the retry re-arms the wait bound and re-issues loadAll')
})

test('#3783: the API Keys table names the auto-provisioned key instead of rendering it as —', () => {
  const src = stripBlockAndWholeLineComments(mainJsx)
  assert.match(src, /\{keyDisplayName\(k\) \? keyDisplayName\(k\) : <span className="dim">—<\/span>\}/,
    'the keys table resolves a display name before falling back to the dash')
  // #4371: the name list is OPEN (`[^}]*keyDisplayName[^}]*`) — the pin's
  // claim is "the display-name helper is imported from the pure module", and a
  // later legitimate import from the same module (e.g. the row-truth rule) must
  // not turn it red. The specifier and the name are both still required.
  assert.match(src, /import \{[^}]*\bkeyDisplayName\b[^}]*\} from '\.\/sessionKey\.js'/,
    'the display-name helper is imported from the pure module')
  // #4370 (A6): the revealable-plaintext predicate must come from its
  // module-scope home in the pure module too, not a `main.jsx`-local copy.
  assert.match(src, /import \{[^}]*\brevealablePlaintext\b[^}]*\} from '\.\/sessionKey\.js'/,
    'the revealable-plaintext predicate is imported from the pure module')
})

// ── #4353: the wizard's at-cap remedy must be ACHIEVABLE ──────────────────
// Rotate mints the REPLACEMENT through the SAME capped POST /v1/team/keys
// before revoking the old row, so at the cap the rotate leg 402s and the old
// key is never revoked — the user dead-ends. Revoke DOES work: a revoked row
// leaves the mint gate's count (tortoise/quota.py `_count_resource('api_keys')`
// counts only non-revoked, non-expired rows), freeing a slot. #2699 fixed this
// on the create/rotate notices (keyAllowance.js) but deliberately left the
// wizard/connect surfaces — this pins those two sites. The RUNTIME behaviour of
// the note's derivation is EXECUTED in keyAllowance.test.js
// (`existingKeyNoteFrom`); these are the cheap structural backstops.

test('#4353: the wizard mint 402 copy offers revoke, never regenerate', () => {
  // The 402 handler's ternary. Marker-guarded on both ends — a renamed/removed
  // arm fails loudly instead of silently widening to neighbouring handlers.
  const cap402 = slice('setWizardDurableError(isBuildFork', '\n      } else {',
                       'wizard mint 402 copy')
  // MUTATION: `regenerate` back into either arm fails here. Asserted FIRST so
  // this negative owns its own RED, independent of the copy-literal assertions
  // below (which would also fail for an unrelated reword).
  assert.doesNotMatch(cap402, /regenerate/i,
    'no 402 arm may offer regenerate — at the cap the rotate mint rides the same capped route')
  // "above", not "below": the 402 handler opens the paste row, and the error
  // renders from wizardPasteRow's own trailing block — i.e. BELOW the input.
  assert.doesNotMatch(cap402, /paste a key below/i,
    'the paste field renders above this message — "below" was the wrong direction')
  // build-fork arm: byte-identical. The build fork DOES render a paste row
  // (wizardKeyAffordance → wizardNoKeyAffordance → the paste disclosure), so
  // this pin is about the copy staying unchanged, not about that row being
  // unreachable. Named by symbol: a line citation here stales on the next edit.
  // #5425: the arms now render through withLimitContact(...), so the route to
  // support@premiselabs.co cannot be dropped from either one without failing
  // here. Matched as a CALL, not a bare literal — a literal would mean the
  // human route is gone.
  assert.match(cap402,
    /\? withLimitContact\('You\\'ve reached your plan\\'s limit of API keys — free a slot in the API Keys tab, then create a key here\.'\)/,
    'the build-fork arm is unchanged (it names only affordances its branch renders) and carries the #5425 contact route')
  // non-build-fork arm: the achievable remedy.
  assert.match(cap402,
    /: withLimitContact\('You\\'ve reached your plan\\'s limit of API keys — revoke an existing key in the API Keys tab to free a slot, then create one here — or paste a key you already have above\.'\)/,
    'the non-build-fork arm names revoke (which frees a slot) and the paste escape, and carries the #5425 contact route')
})

test('#4353: the connect step’s existing-key note is DERIVED, not an inline literal', () => {
  // The whole affordance const; the slice ends at the next affordance definition.
  const affordance = slice('const wizardExistingKeyAffordance = (',
                           'const wizardLoadingKeyAffordance = (', 'wizardExistingKeyAffordance')
  assert.match(affordance, /\{existingKeyNoteFrom\(team, keys\)\}/,
    'the note renders the pure derivation (so the at-cap arm cannot desync from keyAllowance.js)')
  // MUTATION: inlining the old sentence again fails here.
  assert.doesNotMatch(affordance, /Rotate the existing key in the API Keys tab/,
    'the rotate sentence must live in keyAllowance.js, never inline in main.jsx')
  assert.match(mainJsx,
    /import \{[^}]*existingKeyNoteFrom[^}]*\} from '\.\/keyAllowance\.js'/,
    'the derivation is imported from the pure module')
})

test('#4353: the paste-validation owner remedies APPEND the at-cap clause', () => {
  // wizardPasteRow's "Use this key" handler has four cause-specific owner/admin
  // remedies (unknown / bootstrap / expiring / revoked-disabled), plus #8228's
  // fail-closed catch-all. Each names a route — create or rotate — that needs a
  // slot the gate has spent at the cap, so each must append the pure clause
  // rather than promise a mint that 402s. The
  // slice is marker-guarded on both ends (a renamed/removed handler fails
  // loudly instead of silently widening).
  const paste = slice('const wizardPasteRow = (', 'const wizardNoKeyAffordance = (',
                      'wizardPasteRow handler')
  // MUTATION: dropping the interpolation from one arm fails its own assert.
  assert.match(paste,
    /or create one here\.' \+ capRevokeFirstClause\(team, keys\)/,
    'the unknown rejection’s owner remedy must append the at-cap clause')
  assert.match(paste,
    /'Create a new key in the API Keys tab\.' \+ capRevokeFirstClause\(team, keys\)/,
    'the bootstrap rejection’s owner remedy must append the at-cap clause')
  assert.match(paste,
    /'Rotate it in the API Keys tab and paste the replacement, or create a new key with No expiration\.' \+ capRevokeFirstClause\(team, keys\)/,
    'the expiring rejection’s owner remedy must append the at-cap clause')
  assert.match(paste,
    /'Create or rotate a key in the API Keys tab and paste the new one\.' \+ capRevokeFirstClause\(team, keys\)/,
    'the revoked/disabled rejection’s owner remedy must append the at-cap clause')
  // The member arms route to an owner/admin — the only actor who can revoke,
  // and the actor who then sees the corrected at-cap remedy on the key
  // surfaces — so they must NOT carry the clause: exactly five occurrences,
  // one per owner remedy. #8228 raised this from four by adding the fail-closed
  // catch-all (any classification that is not 'durable' is refused, so a NEW arm
  // on the shared row-aliveness atom can never fall through to the store); it
  // is an owner remedy too, so it carries the clause like the other four.
  assert.equal((paste.match(/capRevokeFirstClause\(team, keys\)/g) || []).length, 5,
    'exactly the five owner/admin remedies carry the clause (member arms do not)')
  assert.match(mainJsx,
    /import \{[^}]*capRevokeFirstClause[^}]*\} from '\.\/keyAllowance\.js'/,
    'the clause is imported from the pure module')
})

// ── #14907 block 4: the recording switch belongs to every recorder leaf ──────
// Review finding: block 4 was rendered ONLY inside the final `else` arm of the
// connect-step branch chain, so the `codexDesktop` leaf — the one leaf whose
// install writes a recorder (Codex Desktop shares `$CODEX_HOME`, its hooks and
// its session store with the CLI, so `tortoise install codex`'s SessionEnd hook
// files its sessions) — had no recording control anywhere in onboarding while
// the pre-#14907 data-sources panel had shown it one. Two independent ways to
// re-break it, and both are pinned here:
//   1. the GATE — `recordingCapable` must be the recorder MAP, not the
//      self-install list (which excludes `codexDesktop`);
//   2. the SHAPE — the block must render outside every ternary arm, so a leaf
//      cannot be left without it by which arm it happens to take.
/** Every AST node, keyed to its nearest ancestor (Babel nodes carry no `.parent`). */function parentMapOf(ast) {
  const parents = new Map()
  const stack = [[ast, null]]
  while (stack.length) {
    const [node, parent] = stack.pop()
    if (!node || typeof node.type !== 'string') continue
    parents.set(node, parent)
    for (const key of Object.keys(node)) {
      if (key === 'loc' || key === 'start' || key === 'end' || key === 'extra') continue
      const value = node[key]
      if (Array.isArray(value)) value.forEach((child) => stack.push([child, node]))
      else if (value && typeof value.type === 'string') stack.push([value, node])
    }
  }
  return parents
}

/** Every `Identifier` name read anywhere inside `node`. */
function identifiersOf(node) {
  const out = []
  const stack = [node]
  while (stack.length) {
    const n = stack.pop()
    if (!n || typeof n.type !== 'string') continue
    if (n.type === 'Identifier') out.push(n.name)
    for (const key of Object.keys(n)) {
      if (key === 'loc' || key === 'start' || key === 'end' || key === 'extra') continue
      const v = n[key]
      if (Array.isArray(v)) v.forEach((c) => stack.push(c))
      else if (v && typeof v.type === 'string') stack.push(v)
    }
  }
  return out
}

/** Every `<WizardBlock title="…">` element whose title is a plain string. */
function wizardBlocks(ast) {
  const out = []
  const stack = [ast]
  while (stack.length) {
    const node = stack.pop()
    if (!node || typeof node.type !== 'string') continue
    if (node.type === 'JSXElement' && node.openingElement?.name?.name === 'WizardBlock') {
      for (const attr of node.openingElement.attributes) {
        if (attr.type !== 'JSXAttribute' || attr.name?.name !== 'title') continue
        if (attr.value?.type === 'StringLiteral') out.push({ node, title: attr.value.value })
      }
    }
    for (const key of Object.keys(node)) {
      if (key === 'loc' || key === 'start' || key === 'end' || key === 'extra') continue
      const value = node[key]
      if (Array.isArray(value)) value.forEach((child) => stack.push(child))
      else if (value && typeof value.type === 'string') stack.push(value)
    }
  }
  return out
}

test('#14907 block 4: the recording switch is gated on the recorder MAP and rendered outside every arm', () => {
  const live = stripComments(mainJsx)
  // 1. the GATE — the recorder map, read once, and NOT the self-install list.
  // #14907 wave 3: TWO conjuncts now — the group's leaf must have a recorder AND
  // be the ONE group allowed to render this Organization-wide switch
  // (`recordingBlockLeaf`, derived once from the ticked set). The recorder map is
  // still the gate; the second conjunct keeps one setting from becoming N controls.
  assert.match(live, /const recordingCapable = Boolean\(HARNESS_RECORDER\[leaf\]\) && leaf === recordingBlockLeaf/,
    'block 4 must be gated on `HARNESS_RECORDER` (the real recorder map) — a leaf-list gate that omits '
    + '`codexDesktop` leaves the one leaf whose install writes a recorder with no control in onboarding '
    + '— and on being the single group allowed to render the Organization-wide switch')
  assert.match(live, /const recordingBlockLeaf = wizardHarnesses\.find\(\(lh\) => HARNESS_RECORDER\[lh\]\) \|\| null/,
    'exactly one group renders it: the first ticked harness whose install writes a recorder')
  // ⛔ code-review P2: the subject of this negative was DELETED by this PR
  // (`wizardConnectHarness`), so `/HARNESS_SELF_INSTALL\.includes\(wizardConnectHarness\)/`
  // could never match again — a gate that is green because it cannot run. It now
  // names the live node: the self-install list may never gate block 4 at all,
  // whichever argument is passed (codexDesktop is absent from that list while its
  // recorder exists, so a self-install gate silently drops the control there).
  assert.doesNotMatch(live, /HARNESS_SELF_INSTALL\.includes\(/,
    'the self-install list is not the recorder map: codexDesktop is absent from it while its recorder exists')
  // ⛔ review cycle 8: TWO render sites now, mutually exclusive — the state KNOWN
  // arm (the switch) and the UNKNOWN arm (an honest error line, because the
  // switch must not claim OFF from a projection that was never loaded). Both
  // carry the recorder gate; exactly ONE carries the switch (`role="switch"`,
  // asserted below), so "a second copy is how an arm-local gate came back" is
  // still the thing this guards.
  assert.equal((live.match(/recordingCapable && /g) || []).length, 2,
    'both arms of block 4 must carry the `recordingCapable` gate')
  const b4Start = live.indexOf('{recordingCapable && !recordingStateKnown')
  const b4Known = live.indexOf('{recordingCapable && recordingStateKnown && (')
  assert.ok(b4Start > -1 && b4Known > b4Start, 'block 4\'s two arms must both resolve')
  const b4End = live.indexOf('</WizardBlock>', b4Known)
  assert.equal((live.slice(b4Start, b4End).match(/role="switch"/g) || []).length, 1,
    'exactly ONE switch in block 4 — the unknown-state arm renders a line, never a second control')

  // 2. the SHAPE — no ternary arm may own the block.
  const ast = parseModule(mainJsx)
  const parents = parentMapOf(ast)
  const blocks = wizardBlocks(ast).filter((b) => b.title === 'Extract agent sessions into memory')
  assert.equal(blocks.length, 2,
    'the block exists TWICE and only as the known/unknown pair — one decision, two honest states')
  const ancestors = []
  for (let p = parents.get(blocks[0].node); p; p = parents.get(p)) ancestors.push(p)
  // Banned: an ancestor ternary that is a rung of the CONNECT-STEP BRANCH CHAIN
  // (the `chatgpt → keyless → codexDesktop → else` ladder). The outer
  // `!capNotice ? … : …` ternary is a different question (who may see the step
  // at all) and block 4 legitimately sits inside the non-capped arm of it.
  // ⛔ code-review P2: the first disjunct was `wizardConnectHarness`, which this
  // PR deleted — a dead name in a predicate makes the check narrower than it
  // reads. The chain's rungs are `leaf === '<name>'` and `wizardKeyless` now.
  const branchChain = ancestors.find((n) => n.type === 'ConditionalExpression'
    && identifiersOf(n.test).some((id) => id === 'leaf' || id === 'wizardKeyless'))
  assert.equal(branchChain, undefined,
    'block 4 must NOT sit inside an arm of the connect-step branch chain — that is exactly how '
    + '`codexDesktop` (and any leaf not on the final `else`) lost the switch')
  // …and it still cannot render before a pick. #14907 wave 3 moved the blocks
  // INTO `renderHarnessGroup(leaf)`, so the gate is two STRUCTURAL facts about the
  // moved node — a file-wide text match stays green if the function is hoisted out
  // of the map or called from somewhere else, which is exactly the guarantee
  // ("a block cannot render without a pick") that must survive the move:
  //   (1) the block node lives inside `renderHarnessGroup`'s own body, and
  //   (2) EVERY call of `renderHarnessGroup` sits inside the group `<div>` that
  //       `wizardHarnesses.map(...)` produces — a group exists only for a ticked
  //       harness, so a call outside one renders block 4 with no pick.
  // The text regex below stays as a cheap secondary, not as the gate.
  assert.match(stripComments(mainJsx),
    /\{wizardHarnesses\.map\(\(leaf\) => \(\s*<div className="harness-connect-group" key=\{leaf\}>\s*\{wizardHarnesses\.length > 1/,
    'block 4 renders only inside a GROUP, and a group exists only for a ticked harness')
  const inRenderGroup = ancestors.find(
    (n) => n.type === 'FunctionDeclaration' && n.id && n.id.name === 'renderHarnessGroup')
  assert.ok(inRenderGroup,
    'block 4 must live inside `renderHarnessGroup(leaf)` — that function is what the pick-gated '
    + 'group map calls, so a block hoisted out of it renders for an unpicked leaf')
  const groupCalls = []
  const callStack = [ast]
  while (callStack.length) {
    const n = callStack.pop()
    if (!n || typeof n.type !== 'string') continue
    if (n.type === 'CallExpression' && n.callee && n.callee.type === 'Identifier'
        && n.callee.name === 'renderHarnessGroup') groupCalls.push(n)
    for (const key of Object.keys(n)) {
      if (key === 'loc' || key === 'start' || key === 'end' || key === 'extra') continue
      const v = n[key]
      if (Array.isArray(v)) v.forEach((c) => callStack.push(c))
      else if (v && typeof v.type === 'string') callStack.push(v)
    }
  }
  assert.equal(groupCalls.length, 1,
    '`renderHarnessGroup` must be called from exactly ONE place (the pick-gated group map) — got '
    + `${groupCalls.length}: every extra call site renders the harness blocks for a leaf the user `
    + 'never ticked')
  const callChain = []
  for (let p = parents.get(groupCalls[0]); p; p = parents.get(p)) callChain.push(p)
  const insideGroupDiv = callChain.some((n) => n.type === 'JSXElement' && n.openingElement
    && (n.openingElement.attributes || []).some((a) => a.type === 'JSXAttribute'
      && a.name && a.name.name === 'className'
      && a.value && a.value.type === 'StringLiteral'
      && a.value.value === 'harness-connect-group'))
  assert.ok(insideGroupDiv,
    '`renderHarnessGroup` must be CALLED inside the group '
    + '<div className="harness-connect-group"> — that div is produced only for a TICKED harness, '
    + 'so a call outside it renders block 4 (an Organization-wide write switch) with no pick')
  // The gate is the recorder predicate, ANDed — never a bare render. With the
  // cycle-8 known/unknown pair the chain nests (`(recordingCapable && known) &&
  // (…)`), so assert the CHAIN carries `recordingCapable` rather than the shape
  // of one node, and that every link is a `&&` (an `||` would render the block
  // for the teach-human leaves or offer a control that cannot know its state).
  const logicalGates = ancestors.filter((n) => n.type === 'LogicalExpression')
  assert.ok(logicalGates.length >= 1, 'the block must be gated, never rendered bare')
  for (const gate of logicalGates) {
    assert.equal(gate.operator, '&&', 'every gate above block 4 must be a conjunction')
  }
  assert.ok(
    logicalGates.some((g) => identifiersOf(g).includes('recordingCapable')),
    'the chain must carry `recordingCapable` — an ungated render offers a recorder to the three '
    + 'teach-human leaves that have none')
})

// ── #14918 review cycle 15 — the census audit trail must be SHAPE, not a number
//
// The key-derived-binding census above is the instruction a reviewer follows to
// confirm the count of three honest gates. It carried `main.jsx:<N>` citations
// that were correct when written and wrong two commits later (this branch's own
// edits shifted `main.jsx`), so following them landed on unrelated code: the
// numbers resolved to a curl heredoc and two prose comments while the three
// bindings had moved +72 lines. Cycle 14 removed three other stale citations from
// this same paragraph and claimed "the citations are gone" — they were not.
//
// This pin makes the recurrence mechanical instead of a reviewer's job:
//   (1) no `main.jsx:<N>` citation may sit next to a quoted `const <name>` — the
//       number is invalidated by the edit that writes it, so the citation names
//       the binding instead; and
//   (2) the census must still be ABOUT something — all three bindings must still
//       be declared in `main.jsx`, so a rename reds here instead of leaving the
//       census describing code that no longer exists.
test('#14918: the key-derived-binding census cites bindings, never `main.jsx` line numbers', () => {
  const selfSource = readFileSync(fileURLToPath(import.meta.url), 'utf8')
  const numbered = [...selfSource.matchAll(/main\.jsx:(\d+)\s+const\s+(\w+)/g)]
    .map((m) => `main.jsx:${m[1]} const ${m[2]}`)
  assert.deepEqual(numbered, [],
    'a `main.jsx:<N> const <name>` citation is stale by the next edit of main.jsx that lands above it '
    + '(measured: the three this census carried were correct at ef414111d9 and wrong two commits later). '
    + 'Name the binding — `promptKeyMode`, `keyRowVisible`, `keyDisplayRow` — not a line number')

  for (const name of ['promptKeyMode', 'keyRowVisible', 'keyDisplayRow']) {
    assert.match(mainJsx, new RegExp(`const\\s+${name}\\b`),
      `${name} must still be declared in main.jsx — the census above is keyed on this binding, so a `
      + 'rename or deletion has to red this pin rather than silently empty the census')
  }
})
