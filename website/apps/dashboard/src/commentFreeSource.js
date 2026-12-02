// commentFreeSource — the comment stripper the MOUNT CENSUS in
// `overviewSettings.test.js` reads `main.jsx` with.
//
// ⛔ SCOPE, MEASURED RATHER THAN ASSUMED (#14959 review P2): this module has
// TWO call sites, both in `overviewSettings.test.js` (`:36` for the mount census,
// `:76` for `cardsBlock()`, which strips inside the helper because the whitelist
// test hands it scratch-mutated text). Nothing else under `src/` imports it. The
// package's other mount-pin suite, `integrationsGridRender.test.js`, does NOT use
// this module: PR #14960 (`22e8bd1ad4a3`, on `main`) moved those rows onto the
// Babel AST — a comment parses to a `JSXEmptyExpression`, never a `JSXElement`, so
// it cannot even be SELECTED as a mount — and reads its remaining text through
// the offset-free `testSupport.js::stripComments`. #14960 did not convert the
// POPULATION COUNTS this module serves, which read raw `src`, slice it and index
// into it; those are what it exists for.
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
// block comment that ate 1410 lines of live code — a second mount written inside
// that hole passed the "exactly one mount" pin.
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
// exported there, imported by 21 modules under `src/`, and named by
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
// ranges, blanked rather than deleted, asserts an empty list — and it differs in
// the one respect a unification must decide: it keeps the newlines inside a range
// (`/[^\n]/g`), so its output keeps the file's LINE structure, while this module
// blanks the whole range and its line count collapses. Both are length-preserving;
// only the BYTE OFFSETS are this module's contract, so a caller that slices by
// line wants that one.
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
