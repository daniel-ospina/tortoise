// #16812: organization names are free-text display names (see #2779 owner ruling).
//
// The old `^[a-zA-Z0-9][a-zA-Z0-9_ -]{0,63}$` regex rejected apostrophes
// (Ben O'Hara), curly apostrophes, punctuation and non-ASCII letters. The
// shared rule is: trim + NFC, non-empty, <=64 Unicode code points, reject
// C0/DEL/C1/line-separator/BiDi control chars, accept all other printable
// Unicode. The same corpus is checked by the Python and tenant-provision
// suites so JS/TS/Python cannot drift.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import { orgNameError, normalizeOrgName } from './wizardFlow.js'

const here = dirname(fileURLToPath(import.meta.url))
const repoRoot = join(here, '..', '..', '..', '..')
const corpus = JSON.parse(
  readFileSync(join(repoRoot, 'tests', 'fixtures', 'org_display_name_corpus.json'), 'utf8'),
)
const mainJsx = readFileSync(join(here, 'main.jsx'), 'utf8')

test('shared free-text org-name corpus: JS accepts valid and rejects invalid', () => {
  for (const name of corpus.valid) {
    assert.equal(orgNameError(name), null, `should accept ${JSON.stringify(name)}`)
  }
  for (const name of corpus.invalid) {
    assert.notEqual(orgNameError(name), null, `should reject ${JSON.stringify(name)}`)
  }
})

test('length is bounded in Unicode code points, not UTF-16 code units', () => {
  assert.equal(orgNameError('A'.repeat(64)), null)
  assert.equal(orgNameError('🚀'.repeat(64)), null, '64 emoji are 64 code points')
  assert.notEqual(orgNameError('A'.repeat(65)), null)
  assert.notEqual(orgNameError('🚀'.repeat(65)), null)
})

test('normalization trims outer whitespace and composes NFC', () => {
  assert.equal(normalizeOrgName('  Ben O\u2019Hara  '), 'Ben O\u2019Hara')
  assert.equal(normalizeOrgName('E\u0301quipe'), '\u00c9quipe')
  assert.equal(orgNameError('  E\u0301quipe  '), null)
})

test('main.jsx reuse: both create paths delegate to orgNameError (no inline regex drift)', () => {
  assert.equal(mainJsx.includes('/^[a-zA-Z0-9][a-zA-Z0-9_ -]{0,63}$/'), false)
  assert.equal(mainJsx.includes('letters, numbers, space, dash, underscore only'), false)
  const calls = mainJsx.split('orgNameError(').length - 1
  assert.ok(calls >= 3, `expected handleWizardCreateOrg + handleCreateTeam + startNewOrgCheckout to call orgNameError, found ${calls}`)
})
