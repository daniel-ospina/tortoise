// commentFreeSource.test.js — the stripper the MOUNT CENSUS in
// `overviewSettings.test.js` reads `main.jsx` with, pinned here so its two
// properties cannot be quietly relaxed. ⛔ NOT "every mount pin in this package"
// (#14959 review P2): the package's AST-based mount pins
// (`integrationsGridRender.test.js`, converted by PR #14960) do not use it — see
// the module header's SCOPE note for the measured import census.
//
// The sibling `testSupport.test.js` exists for the same reason and says it: a
// stripper is what a dozen vocabulary/tripwire guards rely on, so its behaviour
// gets its own pins rather than being exercised only through its consumers.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { commentFreeSource } from './commentFreeSource.js'
import { parseModule } from './wizardRenderedCopy.js'

const here = dirname(fileURLToPath(import.meta.url))
const mainjsx = readFileSync(join(here, 'main.jsx'), 'utf8')

test('#14907: the strip is LENGTH-PRESERVING (offsets computed on the raw text stay valid)', () => {
  // The mount pins locate anchors in `src` and read `mountCode`; that is only
  // sound because the two strings share every offset. Dropping the
  // `' '.repeat(end - start)` padding for `''` reds here AND in each consumer
  // pin, which locates an anchor in `src` and then slices `mountCode`.
  // MEASURED at this head, by actually doing it: **5 reds** — the two in this
  // file plus three in `overviewSettings.test.js`, this module's ONLY consumer.
  // ⛔ An earlier revision said "11 reds — two plus nine consumer pins", which
  // was true before the rebase and false after `#14960` replaced
  // `integrationsGridRender.test.js` (the second consumer) with main's version.
  const out = commentFreeSource(mainjsx)
  assert.equal(out.length, mainjsx.length, 'one space per stripped code unit')
  // and the file's own last lines survive at the same offset
  assert.equal(out.slice(-200), mainjsx.slice(-200))
})

test('#14907: the strip changes NOTHING outside a comment', () => {
  // ⛔ THIS ASSERTION COULD NOT FAIL (#14907 review round 10, measured). It used
  // to check only that every code unit that DIFFERS became a space — which the
  // implementation satisfies by construction, so an `end + 1` over-blank (one
  // LIVE character eaten after EVERY comment) left it green: 1212/1212 and 102/102.
  // The property is CONTAINMENT, so the ranges are derived here from the parser
  // config, independently of the stripper, and every differing offset must fall
  // inside one of them.
  const ranges = (parseModule(mainjsx).comments ?? []).map((c) => [c.start, c.end])
  assert.ok(ranges.length > 0, 'the parser must report the ranges this pin is about')
  const insideComment = (i) => ranges.some(([s, e]) => i >= s && i < e)
  const out = commentFreeSource(mainjsx)
  for (let i = 0; i < mainjsx.length; i += 1) {
    if (out[i] !== mainjsx[i]) {
      assert.equal(out[i], ' ', `offset ${i} changed to something other than a space`)
      assert.ok(insideComment(i),
        `offset ${i} is OUTSIDE every comment — the strip blanked live code`)
    }
  }
  // and every reported range IS blanked — the other direction, so a stripper that
  // skipped a range cannot pass by leaving it alone
  for (const [start, end] of ranges) {
    assert.ok(/^ *$/.test(out.slice(start, end)),
      `the comment range ${start}..${end} must be blanked`)
  }
  // no comment marker survives, in any spelling the package uses
  assert.equal((out.match(/\{\/\*/g) || []).length, 0, 'no JSX comments left')
  assert.equal((out.match(/\*\//g) || []).length, 0, 'no block-comment closers left')
  assert.equal((out.match(/\/\/ /g) || []).length, 0, 'no line comments left')
})

test('#14907: a `/*` inside a `//` comment does not open a block (#14918/#14907 round 4)', () => {
  // THIS is the shape that ate 144 lines of `main.jsx` under a block-first regex
  // stripper (`:1291`→`:1435`, measured at this head — an earlier revision of this
  // comment said 1410, a figure that does not reproduce).
  const src = '// route (`/auth/*`) must match\nconst A = 1\nconst B = 2\n/* real */\nconst C = 3\n'
  const out = commentFreeSource(src)
  assert.ok(out.includes('const A = 1'), 'code after the line comment survives')
  assert.ok(out.includes('const B = 2'), 'and code after that')
  assert.ok(out.includes('const C = 3'), 'and code after a REAL block comment')
  assert.ok(!out.includes('real'), 'while the real block comment is gone')
})

test('#14907: a JSX comment is stripped and its live sibling survives', () => {
  const src = 'const X = (<div>\n{/* <MemorySources {...p} /> */}\n<MemorySources {...p} />\n</div>)\n'
  const out = commentFreeSource(src)
  assert.equal((out.match(/<MemorySources/g) || []).length, 1,
    'the commented mount must not count — the live one must')
})

test('#14907: a URL and a regex survive (the false-RED direction)', () => {
  const src = "const u = 'https://app.example.com/x' + /\\/\\*/.source\n/* note */\nconst y = 1\n"
  const out = commentFreeSource(src)
  assert.ok(out.includes("'https://app.example.com/x'"), 'the URL is code, not a comment')
  assert.ok(out.includes('/\\/\\*/'), 'the regex is code')
  assert.ok(!out.includes('note'), 'the comment is gone')
})

test('#14907: a source with NO comments THROWS rather than returning itself', () => {
  // Fail CLOSED: returning the raw source would silently make every mount pin
  // satisfiable by commented-out text again — the hole this module closes.
  assert.throws(() => commentFreeSource('const x = 1\n'), /carries no comments/)
})

test('#14907: a source that does not parse THROWS (loud, never a silent pass)', () => {
  assert.throws(() => commentFreeSource('const = /* c */\n'))
})
