// repoScopeModeTripwire.test.js — #16014 (review cycle 4).
//
// WHY THIS EXISTS: the symptom #16014 was filed for lives in JSX glue that
// neither existing test can see. `sourceScope.test.js` drives the pure
// derivations; `scopePersistExec.test.js` drives the handlers with an
// ARGUMENT. Nothing observed what the "All repos" RADIO passes — so restoring
// the shipped pre-fix `onIssuesScopeChange({ repos: [...reposList] })` (and
// its docs twin) would leave the whole dashboard suite green while the click
// that is supposed to select ALL repos instead marks every listed repo as an
// explicit selection ("Indexing N selected repos" on an All-repos click).
//
// A rendered test would need `MemorySources` extracted from the 15k-line
// `main.jsx` first; this repo's answer to exactly that shape is the
// `*Tripwire.test.js` idiom (tdzDepsTripwire, wizardConnectTripwire, …): a
// small pure analyzer over the source, SELF-TESTED against a synthetic bad
// snippet so it cannot rot into a no-op.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const mainJsx = readFileSync(join(here, 'main.jsx'), 'utf8')

// The two radio groups the repo-scope selector renders, and the constant that
// marks the "all repos" arm of each.
const GROUPS = ['issues-repo-scope-mode', 'docs-repo-scope-mode']

/** Every self-closing `<input …/>` in `jsx` that belongs to `group`. */
function radiosFor(jsx, group) {
  return [...jsx.matchAll(/<input[\s\S]*?\/>/g)]
    .map((m) => m[0])
    .filter((block) => block.includes(`name="${group}"`))
}

/**
 * Violations of the #16014 invariant: the "All repos" radio must pass the
 * EMPTY wire list (`repos: []`), never the loaded repo list — `repos: []` is
 * the wire's encoding of "all repos", and `repos: [...reposList]` turns one
 * click into N explicit selections. Returns human-readable violations so the
 * self-test below can prove this analyzer actually fails on the pre-fix shape.
 */
export function repoScopeViolations(jsx) {
  const out = []
  for (const group of GROUPS) {
    const radios = radiosFor(jsx, group)
    if (radios.length < 2) {
      out.push(`${group}: expected an All-repos and a Select-specific radio, found ${radios.length}`)
      continue
    }
    const allRadios = radios.filter((r) => r.includes('REPO_SCOPE_ALL'))
    if (allRadios.length !== 1) {
      out.push(`${group}: expected exactly one radio bound to REPO_SCOPE_ALL, found ${allRadios.length}`)
      continue
    }
    const block = allRadios[0]
    if (!/repos:\s*\[\]/.test(block)) {
      out.push(`${group}: the All-repos radio must pass "repos: []" (the all-repos wire value)`)
    }
    if (block.includes('reposList')) {
      out.push(`${group}: the All-repos radio must NOT reference reposList — that re-selects every repo`)
    }
  }
  return out
}

test('#16014: the All-repos radios pass the empty wire list, never the loaded repo list', () => {
  assert.deepEqual(repoScopeViolations(mainJsx), [])
})

test('#16014: the tripwire discriminates — the pre-fix shape is reported', () => {
  // Reproduce the shipped pre-fix glow: unchecking "All repos" wrote every
  // listed repo. Asserted surgery, never a silent no-op.
  const marker = 'checked={issuesMode === REPO_SCOPE_ALL}'
  const at = mainJsx.indexOf(marker)
  assert.ok(at > -1, 'the issues All-repos radio must still be present')
  const close = mainJsx.indexOf('/>', at)
  const radio = mainJsx.slice(at, close)
  const brokenRadio = radio.replace(/\{ repos: \[\] \}/, '{ repos: [...reposList] }')
  assert.notEqual(brokenRadio, radio, 'the control must rewrite the All-repos onChange payload')
  const brokenSource = mainJsx.slice(0, at) + brokenRadio + mainJsx.slice(close)

  const violations = repoScopeViolations(brokenSource)
  assert.ok(violations.some((v) => v.startsWith('issues-repo-scope-mode')),
    `the pre-fix shape must be reported (got: ${JSON.stringify(violations)})`)
})

test('#16014: a renamed group or a missing radio is reported, not silently skipped', () => {
  const withoutIssues = mainJsx.replaceAll('issues-repo-scope-mode', 'some-other-mode')
  const violations = repoScopeViolations(withoutIssues)
  assert.ok(violations.some((v) => v.startsWith('issues-repo-scope-mode')),
    'the analyzer must fail loudly when its subject is renamed away')
})
