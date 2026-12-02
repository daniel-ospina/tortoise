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
//   1. LENGTH-PRESERVING — each comment becomes spaces, so OFFSETS in the result
//      are identical to the input. A caller may locate an anchor in the raw text
//      and slice the stripped text (or vice versa) without drift.
//      ⛔ The unit is the JS STRING index — a UTF-16 code unit, NOT a byte. Byte
//      length does NOT survive: a non-ASCII character inside a comment loses bytes
//      (an em dash or a ⛔, both common in this package, is 3 bytes raw and 1 as a
//      space). Measured on `main.jsx`: `Buffer.byteLength` drops 859545 -> 855784
//      while `.length` is unchanged.
//      ⚠️ And the space count is not always one — `' '.repeat(n)` writes one space
//      per CODE UNIT, so an ASTRAL character (4 bytes, 2 code units) becomes TWO
//      spaces; `main.jsx` carries 14 of them, 8 inside comments. The OFFSETS still
//      survive, because code units are what `indexOf`/`slice` count; only a BYTE
//      reading is wrong. Nothing here touches bytes, and every call site passes a
//      STRING and indexes it with `indexOf`/`slice`, so the property holds where it
//      is used; but a future consumer reading "offsets survive" as bytes (a
//      `Buffer` slice, a byte-keyed source map, a hand-off to a non-JS tool) would
//      be wrong on precisely this file.
//   2. NO CODE TRANSFORMATION — no reformatting, no transpile, so the pins see the
//      original spelling of what they assert — the rule `securityHeaders.test.js`
//      states: esbuild's `transform` was rejected there because it PRESERVES
//      comments inside object literals (emitted verbatim, relocated to their own
//      line), which is where every stamp lives.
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
// input and no offset survives the strip. That is fatal for exactly the two
// call sites above, which locate an anchor in raw `src` and slice the stripped
// text — the offset is the whole contract there, and #14960's rows, which never
// index a position, are why it can use the cheaper helper. It also returns the
// source unchanged when there are no comments, where this module throws.
//
// The NEAREST sibling is `wizardArchived.test.js::stripCommentsExact` — parser
// ranges, blanked with `replace(/[^\n]/g, ' ')`, failing closed on a non-empty
// `assert.ok(comments.length > 0, …)` (NOT "an empty list", which an earlier
// revision of this note claimed). ⛔ IT IS LENGTH-PRESERVING TOO, so offsets do
// NOT distinguish it from this module — an earlier revision argued from that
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
// be satisfied by a decoy literal instead of a mount — a source holding
// `const s = '<MemorySources {...memorySourcesProps} />'` yields a census of 1
// (measured). The COMMENT hole is what this module closes; the LITERAL hole is
// open and tracked as **#14989** (NOT as a remainder of #8410, whose five named
// tripwires `mintTripwire` / `keyConfirmDisclosureTripwire` /
// `deleteGraphErrorTripwire` / `tdzDepsTripwire` / `wizardConnectTripwire` do not
// include this census, so #8410 can close without touching it — an earlier
// revision of this note pointed there and was wrong).
//
// ⛔ WHY NOT JUST MASK THE LITERALS: because these callers assert on text that IS
// literal in correct code, so a WHOLESALE literal mask turns their anchors into
// misses with the markup intact. Measured with `jsxSourceProbe.js::maskLiterals`
// over this module's output on `main.jsx`: the four `id="settings-…-heading"` home
// pins (`overviewSettings.test.js:331-334`) miss, `cardsBlock`'s
// `CARDS_OPEN = '<div className="cards">'` (`:68`) misses, and so do the
// `SETTINGS_SECTION` / `PROFILE_SECTION` (`:39-40`) / `KEYS_SECTION` /
// `GRAPHS_SECTION` (`:44-45`) slice bounds — the measured count is **9** missing
// anchors, so an exemption list written from any shorter reading of it still reds
// a correct tree. ⚠️ The pins that read
// JSX EXPRESSION CONTAINERS (`'SetupGuideCard state={state} loading={loading}'`,
// `OverviewConnectionCard state={onboarding}`) DO survive a mask and need no
// exemption.
//
// ⚠️ The mechanism that could close the literal hole is a DIFFERENT one, and the
// measurement above is not evidence against it: `jsxSourceProbe.js::extractAll`
// matches on RAW text and drops only a match that STARTS inside a literal — these
// anchors start in code, so it resolves all of them. That is why it is the shape
// #14989 proposes, not a wholesale mask. It is not adopted in this PR because the
// census has to keep serving the `id=…`/`cardsBlock` assertions above, and
// converting those is #14989's own scope, not this PR's.
//
// ⛔ AND THE LITERAL HOLE HAS NO BEHAVIOURAL COVER TODAY. `captureRowsDom.test.jsx`
// renders `HarnessStatusCard` with fabricated props, mentions `MemorySources`
// nowhere, and its own header says it "cannot see that `main.jsx` still mounts it"
// — it covers a ROW, never this CENSUS. ⛔ Do not read this module as "the mount
// pins now read code": they read comment-free TEXT.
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
