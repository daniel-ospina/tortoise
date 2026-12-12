// scopePersistExec.test.js — #16014 (review cycle 3).
//
// WHY THIS FILE EXECUTES main.jsx. The #16014 repo-scope defect is behavioural:
// the pre-fix JSX wrote `onIssuesScopeChange({ repos: [...reposList] })` when
// "All repos" was unchecked, so deselecting selected EVERY repo and showed
// "Indexing N selected repos"; and a cleared selection silently re-checked
// "All repos" because `repos: []` IS the all-repos wire value. The pure
// helpers (sourceScope.test.js) pin the predicates; they cannot observe what
// the HANDLERS do, and a full-fidelity `repos: []` PATCH is read server-side
// as ALL repos — i.e. a silent index-scope widening.
//
// So this file extracts the real `persistScope` / `handleIssuesScopeChange` /
// `handleDocsScopeChange` text from `main.jsx` and drives them over stubs,
// with asserted surgery controls proving each assertion discriminates. The
// extractor is the repo's established idiom (loadBranchesExec.test.js,
// memorySourceTogglesExec.test.js) and carries no new dependencies.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  isScopePersistable, serializeIssuesScope, serializeDocsScope,
} from './sourceScope.js'

const here = dirname(fileURLToPath(import.meta.url))
const mainJsx = readFileSync(join(here, 'main.jsx'), 'utf8')

// ── extract a real function body from main.jsx as TEXT ──────────────────────
function extractFunction(src, name, { async: isAsync = false } = {}) {
  const marker = `${isAsync ? 'async ' : ''}function ${name}(`
  const start = src.indexOf(marker)
  assert.ok(start > -1, `main.jsx must declare ${isAsync ? 'async ' : ''}function ${name}()`)
  const parenOpen = src.indexOf('(', start)
  const parenClose = matchParen(src, parenOpen)
  assert.ok(parenClose > -1, `${name}: the parameter list must close`)
  const open = src.indexOf('{', parenClose)
  assert.ok(open > -1 && !/\S/.test(src.slice(parenClose + 1, open)),
    `${name}: the body must open with { right after the parameter list`)
  const end = matchBrace(src, open)
  assert.ok(end > -1, `${name}: the body braces must balance`)
  return src.slice(start, end + 1)
}

function matchParen(src, open) {
  let depth = 0
  for (let i = open; i < src.length; i++) {
    const ch = src[i]
    if (ch === '/' && src[i + 1] === '/') { i = src.indexOf('\n', i); if (i < 0) return -1; continue }
    if (ch === '/' && src[i + 1] === '*') { i = src.indexOf('*/', i + 2); if (i < 0) return -1; i += 1; continue }
    if (ch === "'" || ch === '"' || ch === '`') { i = skipString(src, i) - 1; continue }
    if (ch === '(') depth++
    else if (ch === ')') { depth--; if (depth === 0) return i }
  }
  return -1
}

function matchBrace(src, open) {
  let depth = 0
  for (let i = open; i < src.length; i++) {
    const ch = src[i]
    if (ch === '/' && src[i + 1] === '/') { i = src.indexOf('\n', i); if (i < 0) return -1; continue }
    if (ch === '/' && src[i + 1] === '*') { i = src.indexOf('*/', i + 2); if (i < 0) return -1; i += 1; continue }
    if (ch === "'" || ch === '"' || ch === '`') { i = skipString(src, i) - 1; continue }
    if (ch === '{') depth++
    else if (ch === '}') { depth--; if (depth === 0) return i }
  }
  return -1
}

function skipString(src, i) {
  const q = src[i]
  i += 1
  while (i < src.length) {
    const c = src[i]
    if (c === '\\') { i += 2; continue }
    if (q === '`' && c === '$' && src[i + 1] === '{') {
      let depth = 1
      i += 2
      while (i < src.length && depth > 0) {
        const cc = src[i]
        if (cc === '\\') { i += 2; continue }
        if (cc === "'" || cc === '"' || cc === '`') { i = skipString(src, i); continue }
        if (cc === '{') depth++
        else if (cc === '}') depth--
        i++
      }
      continue
    }
    if (c === q) return i + 1
    i += 1
  }
  return i
}

const PERSIST_TEXT = extractFunction(mainJsx, 'persistScope')
const ISSUES_TEXT = extractFunction(mainJsx, 'handleIssuesScopeChange')
const DOCS_TEXT = extractFunction(mainJsx, 'handleDocsScopeChange')

// ── asserted surgery controls (the shipped pre-fix shapes) ──────────────────

// The fix under test for "clearing never persists []": the handler returns
// BEFORE persisting a selected-mode scope with no repos. Removing that guard
// restores the pre-fix widening (a [] PATCH, which the wire reads as ALL).
const PERSISTABLE_GUARD = /if \(!isScopePersistable\(next\)\) return\n/

function withoutPersistableGuard(fnText) {
  const m = fnText.match(PERSISTABLE_GUARD)
  assert.ok(m, 'the isScopePersistable guard IS the fix under test (the regex must match it)')
  const mutated = fnText.replace(PERSISTABLE_GUARD, '')
  assert.notEqual(mutated, fnText, 'the surgery must remove the guard line')
  return mutated
}

// The fix under test for "a failed PATCH is retried": the persisted ref moves
// in the PATCH SUCCESS continuation, not before enqueueing. Restore the
// optimistic advance and the retry assertion must fail.
function optimisticPersistedAdvance(fnText) {
  const m = fnText.match(/persistScope\(\{ github_issues_scope: wire \},/)
  assert.ok(m, 'the issues handler must persist through persistScope(payload, onPersisted)')
  const mutated = fnText.replace(
    /persistScope\(\{ github_issues_scope: wire \},/,
    'issuesPersistedJsonRef.current = JSON.stringify(wire)\n      persistScope({ github_issues_scope: wire },'
  ).replace(/\n\s*\(\) => \{ issuesPersistedJsonRef\.current = JSON\.stringify\(wire\) \}\)/, ')')
  assert.notEqual(mutated, fnText, 'the control must move the ref advance ahead of the PATCH')
  return mutated
}

// ── the sandbox ────────────────────────────────────────────────────────────
function harness({ patchRejects = false, issuesBody } = {}) {
  const patches = []
  let reject = patchRejects
  const issuesScopeRef = { current: { repos: [] } }
  const docsScopeRef = { current: { repos: [], branches: {} } }
  const issuesPersistedJsonRef = { current: '[]' }
  const docsPersistedJsonRef = { current: '[]' }
  const scopeTouchedRef = { current: { issues: false, docs: false } }
  const scopeReadyRef = { current: true }
  const scopePersistQueueRef = { current: Promise.resolve() }
  const renders = []

  const fn = new Function(
    'api', 'onboardingTeamQ', 'serializeIssuesScope', 'serializeDocsScope',
    'isScopePersistable', 'shouldPersist', 'setIssuesScope', 'setDocsScope',
    'issuesScopeRef', 'docsScopeRef', 'issuesPersistedJsonRef',
    'docsPersistedJsonRef', 'scopeTouchedRef', 'scopeReadyRef',
    'scopePersistQueueRef',
    `${issuesBody || ISSUES_TEXT}\n${PERSIST_TEXT}\n${DOCS_TEXT}\n` +
    'return { persistScope, handleIssuesScopeChange, handleDocsScopeChange }'
  )

  const api = (url, opts) => {
    patches.push({ url, body: JSON.parse(opts.body) })
    return reject ? Promise.reject(new Error('patch failed')) : Promise.resolve({})
  }

  const sb = fn(
    api,
    () => '?org_id=org-A',
    serializeIssuesScope,
    serializeDocsScope,
    isScopePersistable,
    (ready) => !!ready,
    (next) => renders.push(next),
    () => {},
    issuesScopeRef,
    docsScopeRef,
    issuesPersistedJsonRef,
    docsPersistedJsonRef,
    scopeTouchedRef,
    scopeReadyRef,
    scopePersistQueueRef,
  )
  sb.patches = patches
  sb.setReject = (v) => { reject = v }
  sb.refs = {
    issuesScopeRef, docsScopeRef, issuesPersistedJsonRef,
    docsPersistedJsonRef, scopeTouchedRef, scopeReadyRef, scopePersistQueueRef,
  }
  return sb
}

async function settle(sb) {
  await sb.refs.scopePersistQueueRef.current
  await new Promise((r) => setTimeout(r, 0))
}

test('#16014: switching to All repos persists [] and never re-selects the listed repos', async () => {
  const sb = harness()
  sb.refs.issuesPersistedJsonRef.current = '["a","b"]'
  sb.handleIssuesScopeChange({ repos: [], mode: undefined })
  await settle(sb)
  assert.deepEqual(sb.patches.map((p) => p.body), [{ github_issues_scope: [] }],
    'All repos is the empty wire list — never [...reposList]')
})

test('#16014: a selected-mode scope with no repos persists NOTHING (no [] widening)', async () => {
  const sb = harness()
  sb.refs.issuesPersistedJsonRef.current = '["a","b"]'
  sb.handleIssuesScopeChange({ repos: [], mode: 'selected' })
  await settle(sb)
  assert.deepEqual(sb.patches, [], 'clearing must not PATCH [] — the server would read that as ALL repos')
  assert.equal(sb.refs.scopeTouchedRef.current.issues, false,
    'a purely local UI state must not claim a persisted change')
})

test('#16014: clearing writes []; the pre-fix (no guard) control writes a [] PATCH that IS all-repos', async () => {
  const broken = harness({ issuesBody: withoutPersistableGuard(ISSUES_TEXT) })
  broken.refs.issuesPersistedJsonRef.current = '["a","b"]'
  broken.handleIssuesScopeChange({ repos: [], mode: 'selected' })
  await settle(broken)
  assert.deepEqual(broken.patches.map((p) => p.body), [{ github_issues_scope: [] }],
    'the control proves the guard is what prevents the widening PATCH')
})

test('#16014: a failed PATCH leaves the persisted ref unchanged, so the same selection retries', async () => {
  const sb = harness({ patchRejects: true })
  sb.refs.issuesPersistedJsonRef.current = '[]'
  sb.handleIssuesScopeChange({ repos: ['a'], mode: 'selected' })
  await settle(sb)
  assert.equal(sb.patches.length, 1, 'the first selection is PATCHed')
  assert.equal(sb.refs.issuesPersistedJsonRef.current, '[]',
    'a rejected PATCH must NOT be recorded as persisted')

  // The API heals and the SAME selection is made again: it must re-persist.
  sb.setReject(false)
  sb.handleIssuesScopeChange({ repos: ['a'], mode: 'selected' })
  await settle(sb)
  assert.deepEqual(sb.patches.map((p) => p.body),
    [{ github_issues_scope: ['a'] }, { github_issues_scope: ['a'] }],
    'the retry reaches the server instead of being swallowed by a stale ref')
})

test('#16014: an optimistic ref advance (control) turns a rejected PATCH into a silent no-op', async () => {
  const broken = harness({ patchRejects: true, issuesBody: optimisticPersistedAdvance(ISSUES_TEXT) })
  broken.refs.issuesPersistedJsonRef.current = '[]'
  broken.handleIssuesScopeChange({ repos: ['a'], mode: 'selected' })
  await settle(broken)
  assert.equal(broken.refs.issuesPersistedJsonRef.current, JSON.stringify(['a']),
    'the control advances the ref before the PATCH resolves — the pre-fix shape')
  // The consequence: re-selecting the same value is a silent no-op after the
  // failed PATCH, so the server keeps its older scope with no error surfaced.
  broken.handleIssuesScopeChange({ repos: [], mode: 'selected' })
  broken.handleIssuesScopeChange({ repos: ['a'], mode: 'selected' })
  await settle(broken)
  assert.equal(broken.patches.length, 1,
    'the retry is swallowed by the stale ref — the pre-fix defect under test')
})

test('#16014: the docs handler applies the same selected-mode guard', async () => {
  const sb = harness()
  sb.refs.docsPersistedJsonRef.current = '[{"repo":"a","branch":""}]'
  sb.handleDocsScopeChange({ repos: [], branches: {}, mode: 'selected' })
  await settle(sb)
  assert.deepEqual(sb.patches, [], 'clearing docs repos must not PATCH [] either')
})
