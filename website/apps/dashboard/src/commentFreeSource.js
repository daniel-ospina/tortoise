// commentFreeSource — the comment stripper the MOUNT CENSUS in
// `overviewSettings.test.js` reads `main.jsx` with.
//
// ⛔ SCOPE, MEASURED RATHER THAN ASSUMED (#14959 review P2). The consumers are two
// call sites in `overviewSettings.test.js` — `:36` for the mount census and `:76`
// inside `cardsBlock()`, which strips there because the whitelist test hands it
// scratch-mutated text — plus its own test (`commentFreeSource.test.js`, 7 call
// sites). Nothing else under `src/` consumes it. This note read "how the mount pins
// in this package read `main.jsx`" until the rebase, and that WAS true when it was
// written: the other mount-pin suite, `integrationsGridRender.test.js`, used to be
// a consumer and stopped being one when #14960 (`22e8bd1ad4a3`, on `main`) moved
// those rows onto the Babel AST — a comment parses to a `JSXEmptyExpression`, never
// a `JSXElement`, so it cannot even be SELECTED as a mount — and reads its
// remaining text through the offset-free `testSupport.js::stripComments`. #14960
// did not convert the POPULATION COUNTS, which read raw `src`, slice it and index
// into it; those are what this module exists for.
//
// ⛔ WHY A PIN LIKE THAT NEEDS STRIPPING AT ALL (#14907 review rounds 2-5, each
// measured). The always-run gates in this package are SOURCE PINS: they read
// `main.jsx` as text and assert that a component is mounted once, that a mount
// passes the prop the screen needs. A text pin is satisfied by the TEXT ITSELF, so
// a commented-out mount kept every suite GREEN while the screen rendered nothing —
// `{/* <MemorySources {…} /> */}` left the census at 3 with Settings rendering no
// rows, and `{/* <BackupsCard … /> */}` left the "exactly ONE home" pin green
// while the API Keys tab rendered no card. And a hand-rolled regex stripper made
// it WORSE: `main.jsx` carries a LINE comment whose text contains a
// block-comment OPENER (the route pattern `` `/auth/*` ``), which opened a fake
// block comment that swallowed to the next `*/` — 144 lines of live code at
// this head (`:1291`→`:1435`, measured) — so a second mount written inside that
// hole passed the "exactly one mount" pin. ⛔ THE FIGURE IS MEASURED, NOT REMEMBERED:
// this sentence carried "1410 lines" until #14959's review round on the rebased
// head, and that number does NOT reproduce under any block-first rule at this head
// (a block-first scan of `main.jsx` today eats 1229 lines across 226 spans, largest
// 144). A stale measurement in the very comment that explains a false-PASS class is
// that class — so the recipe is given here, not the memory.
//
// So this is a real lexer, and it changes NOTHING but the comment ranges. Two
// properties are deliberate and each is pinned in `commentFreeSource.test.js`:
//
//   1. LENGTH-PRESERVING — each comment becomes spaces, so byte offsets in the
//      result are identical to the input. A caller may locate an anchor in the raw
//      text and slice the stripped text (or vice versa) without drift.
//   2. NO CODE TRANSFORMATION — no reformatting, no transpile, so the pins see the
//      original spelling of what they assert (the rule `securityHeaders.test.js`
//      states: esbuild was rejected there because it rewrites comments inside
//      object literals, which is where every stamp lives).
//
// NOT a second babel config: it uses `wizardRenderedCopy.js::parseModule`, the
// config every probe in this package parses main.jsx with (`wizardArchived.
// test.js:17` is where the phrase "The ONE Babel parse config for main.jsx" is
// written — a NOTE IN A CONSUMER, not in `wizardRenderedCopy.js`, which only says
// "Exported so callers can parse once and share the AST"), so the plugin set
// cannot drift between them.
//
// ⛔ THIS IS DELIBERATELY NOT THE PACKAGE'S SHARED STRIPPER (#14907 review round 6).
// `testSupport.js::stripComments` is the helper a reader reaches for first —
// exported there, imported by 22 modules under `src/` (counting
// `testSupport.test.js`, the helper's own test), and named by
// `jsxSourceProbe.js:26-27` as "the SHARED quote-aware comment-stripped source".
// Do NOT swap this module for it, and do not read this file as a vote against
// it: `stripComments` REMOVES comment text, so its output is SHORTER than its
// input and no byte offset survives the strip. That is fatal for exactly the two
// call sites above, which locate an anchor in raw `src` and slice the stripped
// text — the offset is the whole contract there, and #14960's rows, which never
// index a position, are why it can use the cheaper helper. It also returns the
// source unchanged when there are no comments, where this module throws.
//
// The NEAREST sibling is `wizardArchived.test.js::stripCommentsExact` — parser
// ranges, blanked with `replace(/[^\n]/g, ' ')`, failing closed on a non-empty
// `assert.ok(comments.length > 0, …)` (NOT "an empty list", which an earlier
// revision of this note claimed). ⛔ IT IS LENGTH-PRESERVING TOO, so byte offsets
// do NOT distinguish it from this module — an earlier revision argued from that
// and was wrong. What actually differs is (a) it keeps the newlines inside a
// range, so its output keeps the file's LINE structure where this one's collapses,
// and (b) its fail-closed arm is a `node:assert` INSIDE a `.test.js`, so importing
// it from `overviewSettings.test.js` would pull that file's tests into another
// file's process. Neither caller here reads line structure, so unifying the two is
// a real (unfiled) refactor that must first decide which fail-closed arm wins —
// deliberately NOT done in a PR about vacuous gates.
//
// ⛔ AND LENGTH-PRESERVATION IS NOT A PROPERTY OF "A PARSER-RANGE STRIPPER":
// `securityHeaders.test.js::withoutRanges` also walks the parser's comment ranges
// but replaces each with a SINGLE space, so its output is shorter and no offset
// survives. A unification has to check the property, not the mechanism.
//
// ⛔ #3102 IS NOT THIS MODULE'S TICKET: it is titled "Unify the FOUR dashboard
// comment-strippers", its table is about the quote-aware/naive/regex helpers, and
// it names neither this module, nor `stripCommentsExact`, nor `withoutRanges`.
// Unifying these parser-range strippers is unfiled — do not read #3102 as
// covering it.
//
// ⚠️ DECLARED RESIDUAL: STRING LITERALS ARE COPIED VERBATIM, so a mount CENSUS can
// be satisfied by a decoy literal, not a mount. Measured: a source holding
// `const s = '<MemorySources {...memorySourcesProps} />'` yields a census of 1.
// Masking literals is REFUSED here, and the reason is narrow: THE MOUNT CENSUS
// caller also asserts on attribute VALUES (`tabText.includes('id="settings-memory-heading"')`,
// `'id="settings-setup-guide-heading"'`), and those values ARE string literals, so
// blanking them reds correct code. ⛔ AND "EVERY CALLER" WOULD BE AN OVER-CLAIM: the
// sibling pins assert on JSX EXPRESSION CONTAINERS (`'SetupGuideCard state={state}
// loading={loading}'`, `cardsBlock`'s `OverviewConnectionCard state={onboarding}`).
// ⚠️ THOSE ARE NOT PART OF THE REASON, and an earlier revision of this note got
// the direction BACKWARDS: it said they "would stay green under the decoy-literal
// mutation". Measured, they carry no string literals, so a literal mask leaves the
// REAL code matching AND blanks a decoy written in a literal — masking would RED a
// decoy there, i.e. it would help them, not hurt them. What masking actually
// breaks is narrower and not the `id=…` pins alone: those two, AND `cardsBlock`'s
// own container anchor — `const CARDS_OPEN = '<div className="cards">'`
// (`overviewSettings.test.js:68`), located by `ovText.indexOf(CARDS_OPEN)` at
// `:85` — which masking turns into a `-1` with the markup intact (measured). Any
// exemption list has to name that one too.
//
// ⛔ AND THE LITERAL HOLE HAS NO BEHAVIOURAL COVER TODAY — say it plainly rather than
// pointing at a suite that cannot see it. An earlier revision claimed
// `captureRowsDom.test.jsx` closes it; that file renders `HarnessStatusCard` with
// fabricated props, mentions `MemorySources` NOWHERE, and its own header states it
// "cannot see that `main.jsx` still mounts it" — so it covers a ROW, never this
// CENSUS. ⛔ AND IT IS NOT "THE REMAINDER OF #8410": that issue is about five OTHER
// tripwires (`mintTripwire`, `keyConfirmDisclosureTripwire`,
// `deleteGraphErrorTripwire`, `tdzDepsTripwire`, `wizardConnectTripwire`) and its
// 5/5 indicator can be closed without this census being touched — an earlier
// revision of this note pointed there and was wrong. It has its own ticket now,
// #14989. The in-place
// mechanism that could close it is `jsxSourceProbe.js::extractAll`, which masks
// literal BODIES and drops a match that STARTS inside one; this module cannot adopt
// it as-is, because it must hand callers the literal text their `id=…` pins assert
// on. So: the COMMENT hole is closed here, the LITERAL hole is open and tracked as
// #14989. ⛔ Do not read this module as "the mount pins now read code": they
// read comment-free TEXT.
import { parseModule } from './wizardRenderedCopy.js'

/**
 * `source` with every comment replaced by spaces of the same length.
 *
 * Throws when the source carries NO comments: an empty range list would make this
 * a silent no-op returning raw source — the false PASS it exists to prevent, and
 * exactly the failure its sibling documents ("Fail CLOSED: an empty list turns
 * this into a no-op, which would silently re-open the hole above"). A parse error
 * throws too, for the same reason.
 */
export function commentFreeSource(source) {
  const ranges = (parseModule(source).comments ?? [])
    .map((c) => [c.start, c.end])
    .sort((a, b) => a[0] - b[0])
  if (ranges.length === 0) {
    throw new Error(
      'commentFreeSource: the source carries no comments, so stripping it would be '
      + 'a no-op and every mount pin below would be satisfiable by text that is not code')
  }
  let out = ''
  let at = 0
  for (const [start, end] of ranges) {
    if (start < at || end <= start) continue // overlapping range: already blanked
    out += `${source.slice(at, start)}${' '.repeat(end - start)}`
    at = end
  }
  return out + source.slice(at)
}
