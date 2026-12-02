// commentFreeSource — the ONE way a source pin in this package may read JSX/JS.
//
// ⛔ WHY THIS EXISTS (#14907 review round 4, measured twice). Several always-run
// gates in this package are SOURCE PINS: they read `main.jsx` as text and assert
// that a component is mounted once, that a mount passes the prop the screen needs.
// A text pin is satisfied by the TEXT ITSELF, so a commented-out mount kept every
// suite GREEN while the screen rendered nothing:
//   · `{/* <HarnessStatusCard … /> */}`  → 16/16 and 1205/1205 green, no rows;
//   · `{/* <MemorySources {…} /> */}`    → 16/16 and 1205/1205 green, no rows.
// and a hand-rolled regex stripper made it WORSE, not better: `main.jsx` carries a
// LINE comment containing `/*` (`// route (`/auth/*`) …`), which opened a fake
// block comment that ate ~1400 lines of live code — a second mount written inside
// that hole passed the "exactly one mount" pin.
//
// So the stripper is a real lexer (`@babel/parser`, already a devDependency and
// already the tool `securityHeaders.test.js` uses for exactly this reason), and it
// changes NOTHING but the comment ranges. Two properties are deliberate:
//
//   1. LENGTH-PRESERVING — each comment becomes spaces, so byte offsets in the
//      result are identical to the input. A caller may slice the stripped text at
//      an offset it computed from the raw text (or vice versa) without drift, and
//      `a/*c*/b` cannot become the different token `ab`.
//   2. NO CODE TRANSFORMATION — no reformatting, no transpile, so the pins see the
//      original spelling of what they assert (the same rule `securityHeaders`'
//      commentStrippedSource states: esbuild was rejected because it preserves
//      comments inside object literals, which is where every stamp lives).
import { parse } from '@babel/parser'

/**
 * `source` with every comment replaced by spaces of the same length.
 *
 * Throws if the source does not parse — a stripped source that silently came back
 * as unparsed text is precisely the false PASS this helper exists to prevent, so
 * a parse error must be loud.
 */
export function commentFreeSource(source, { jsx = true } = {}) {
  const ast = parse(source, {
    sourceType: 'module',
    plugins: jsx ? ['jsx'] : [],
    // A comment-only artifact is not an error; `errorRecovery` is deliberately NOT
    // enabled — a file this package cannot parse is a tree problem, not a comment.
  })
  const ranges = (ast.comments ?? [])
    .map((c) => [c.start, c.end])
    .sort((a, b) => a[0] - b[0])
  if (ranges.length === 0) return source
  let out = ''
  let at = 0
  for (const [start, end] of ranges) {
    if (start < at || end <= start) continue // overlapping range: already blanked
    out += `${source.slice(at, start)}${' '.repeat(end - start)}`
    at = end
  }
  return out + source.slice(at)
}
