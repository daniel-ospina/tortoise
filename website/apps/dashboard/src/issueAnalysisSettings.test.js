// issueAnalysisSettings.test.js — #1843 Slice 2b.
//
// Pure unit coverage for the GitHub issue analysis settings helper, plus an
// executed check of the main.jsx persistence handler (retry-after-failure and
// no optimistic lock) and source pins for the team-scoped hydration/reset.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  ISSUE_ANALYSIS_DEFAULT_SETTINGS,
  ISSUE_ANALYSIS_WINDOW_CHOICES,
  applyWindowChoice,
  choicePreservingCustom,
  clampWindowDays,
  hydrateIssueAnalysisSettings,
  jobAnalysisSummary,
  jobAnalysisSummaryLine,
  mergeIssueAnalysisWithHydrated,
  normalizeIssueAnalysisSettings,
  parseWindowDaysInput,
  serializeIssueAnalysisSettings,
  windowChoiceFor,
} from './issueAnalysisSettings.js'

const here = dirname(fileURLToPath(import.meta.url))
const mainJsx = readFileSync(join(here, 'main.jsx'), 'utf8')

test('#1843: hydration defaults absence to enabled/days/90 and reads valid wire fields', () => {
  assert.deepEqual(hydrateIssueAnalysisSettings(undefined), ISSUE_ANALYSIS_DEFAULT_SETTINGS)
  assert.deepEqual(hydrateIssueAnalysisSettings({}), ISSUE_ANALYSIS_DEFAULT_SETTINGS)
  assert.deepEqual(hydrateIssueAnalysisSettings({
    github_issues_analysis_enabled: false,
    github_issues_analysis_window_mode: 'lifetime',
    github_issues_analysis_window_days: 30,
  }), { enabled: false, windowMode: 'lifetime', windowDays: 30 })
  // internal shape round-trips too
  assert.deepEqual(normalizeIssueAnalysisSettings({
    enabled: true, windowMode: 'days', windowDays: 3650,
  }), { enabled: true, windowMode: 'days', windowDays: 3650 })
})

test('#1843: hydration mirrors the backend sanitizer (out-of-range stored days fall back to 90)', () => {
  assert.deepEqual(hydrateIssueAnalysisSettings({
    github_issues_analysis_window_mode: 'days',
    github_issues_analysis_window_days: 0,
  }), { enabled: true, windowMode: 'days', windowDays: 90 })
  assert.equal(hydrateIssueAnalysisSettings({ github_issues_analysis_window_days: 5000 }).windowDays, 90)
  assert.equal(hydrateIssueAnalysisSettings({ github_issues_analysis_window_days: 30.5 }).windowDays, 90)
  assert.equal(hydrateIssueAnalysisSettings({ github_issues_analysis_window_days: 3650 }).windowDays, 3650)
})

test('#1843: normalization is strict (boolean enabled, days/lifetime, integer days clamped 1..3650)', () => {
  assert.equal(normalizeIssueAnalysisSettings({ enabled: 'yes' }).enabled, true)
  assert.equal(normalizeIssueAnalysisSettings({ enabled: 1 }).enabled, true)
  assert.equal(normalizeIssueAnalysisSettings({ enabled: false }).enabled, false)
  assert.equal(normalizeIssueAnalysisSettings({ windowMode: 'weeks' }).windowMode, 'days')
  assert.equal(normalizeIssueAnalysisSettings({ windowMode: 7 }).windowMode, 'days')
  assert.equal(normalizeIssueAnalysisSettings({ windowMode: 'lifetime' }).windowMode, 'lifetime')
  assert.equal(normalizeIssueAnalysisSettings({ windowDays: 0 }).windowDays, 1)
  assert.equal(normalizeIssueAnalysisSettings({ windowDays: -5 }).windowDays, 1)
  assert.equal(normalizeIssueAnalysisSettings({ windowDays: 3651 }).windowDays, 3650)
  assert.equal(normalizeIssueAnalysisSettings({ windowDays: 30.5 }).windowDays, 90)
  assert.equal(normalizeIssueAnalysisSettings({ windowDays: '30' }).windowDays, 90)
  assert.equal(normalizeIssueAnalysisSettings({ windowDays: true }).windowDays, 90)
  assert.equal(clampWindowDays('30'), null)
  assert.equal(clampWindowDays(30), 30)
})

test('#1843: custom-days input parser accepts integer strings/numbers and clamps out-of-range', () => {
  assert.equal(parseWindowDaysInput('30'), 30)
  assert.equal(parseWindowDaysInput(30), 30)
  assert.equal(parseWindowDaysInput(' 30 '), 30)
  assert.equal(parseWindowDaysInput('0'), 1)
  assert.equal(parseWindowDaysInput('-5'), 1)
  assert.equal(parseWindowDaysInput('4000'), 3650)
  assert.equal(parseWindowDaysInput(''), null)
  assert.equal(parseWindowDaysInput('30.5'), null)
  assert.equal(parseWindowDaysInput('abc'), null)
  assert.equal(parseWindowDaysInput(true), null)
})

test('#1843: pre-hydration edits merge over server-seeded values without clobbering untouched fields', () => {
  const seeded = { enabled: true, windowMode: 'lifetime', windowDays: 30 }
  assert.deepEqual(
    mergeIssueAnalysisWithHydrated({ enabled: false, windowMode: 'days', windowDays: 90 }, seeded, { enabled: true }),
    { enabled: false, windowMode: 'lifetime', windowDays: 30 },
    'only the edited field overrides the server value',
  )
  assert.deepEqual(
    mergeIssueAnalysisWithHydrated(
      { enabled: true, windowMode: 'days', windowDays: 30 }, seeded,
      { windowMode: true, windowDays: true }),
    { enabled: true, windowMode: 'days', windowDays: 30 },
    'an explicit lookback choice change overrides a seeded lifetime mode',
  )
  assert.deepEqual(
    mergeIssueAnalysisWithHydrated({ enabled: false, windowMode: 'days', windowDays: 90 }, seeded, {}),
    seeded,
    'no edits means the server values are kept',
  )
})

test('#1843: serialization emits exactly the three wire fields with normalized values', () => {
  const wire = serializeIssueAnalysisSettings({ enabled: false, windowMode: 'days', windowDays: 5000 })
  assert.deepEqual(wire, {
    github_issues_analysis_enabled: false,
    github_issues_analysis_window_mode: 'days',
    github_issues_analysis_window_days: 3650,
  })
  assert.deepEqual(Object.keys(wire).sort(), [
    'github_issues_analysis_enabled',
    'github_issues_analysis_window_days',
    'github_issues_analysis_window_mode',
  ])
})

test('#1843: lookback choice derivation and transitions preserve days across lifetime', () => {
  const base = normalizeIssueAnalysisSettings({ enabled: true, windowMode: 'days', windowDays: 90 })
  assert.equal(windowChoiceFor(base), ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90)
  assert.equal(windowChoiceFor({ ...base, windowDays: 30 }), ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
  assert.equal(windowChoiceFor({ ...base, windowMode: 'lifetime' }), ISSUE_ANALYSIS_WINDOW_CHOICES.LIFETIME)

  const lifetime = applyWindowChoice({ ...base, windowDays: 30 }, ISSUE_ANALYSIS_WINDOW_CHOICES.LIFETIME)
  assert.deepEqual(lifetime, { enabled: true, windowMode: 'lifetime', windowDays: 30 })
  // selecting custom while lifetime keeps the stored days and flips the mode back
  const back = applyWindowChoice(lifetime, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM, lifetime.windowDays)
  assert.deepEqual(back, { enabled: true, windowMode: 'days', windowDays: 30 })
  assert.deepEqual(
    applyWindowChoice(base, ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90),
    { enabled: true, windowMode: 'days', windowDays: 90 },
  )
  assert.equal(applyWindowChoice(base, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM, 'nope'), null)
})

test('#1843: job analysis summary reports only positive honest counters', () => {
  assert.deepEqual(jobAnalysisSummary(null), [])
  assert.deepEqual(jobAnalysisSummary({ jobs: 1 }), [])
  assert.deepEqual(jobAnalysisSummary({
    issues_analyzed: 0, analysis_tokens_used: 0, issues_pending_budget: 0,
  }), [])
  assert.deepEqual(jobAnalysisSummary({
    issues_analyzed: 3, analysis_tokens_used: 1234, issues_pending_budget: 2,
  }), [
    '3 issues analyzed',
    '1,234 Ingest tokens used',
    '2 issues pending Ingest token budget',
  ])
  assert.deepEqual(jobAnalysisSummary({
    issues_analyzed: 1, analysis_tokens_used: 1234567, issues_pending_budget: 1,
  }), [
    '1 issue analyzed',
    '1,234,567 Ingest tokens used',
    '1 issue pending Ingest token budget',
  ])
  assert.equal(jobAnalysisSummaryLine({ issues_analyzed: -1, analysis_tokens_used: '5' }), '')
})

// ── main.jsx wiring: executed handler + source pins for team-scoped hydration ─

function extractFunction(src, name, { async: isAsync = false } = {}) {
  const marker = `${isAsync ? 'async ' : ''}function ${name}(`
  const start = src.indexOf(marker)
  assert.ok(start > -1, `main.jsx must declare function ${name}()`)
  const parenOpen = src.indexOf('(', start)
  const parenClose = matchParen(src, parenOpen)
  assert.ok(parenClose > -1, `${name}: parameter list must close`)
  const open = src.indexOf('{', parenClose)
  assert.ok(open > -1 && !/\S/.test(src.slice(parenClose + 1, open)),
    `${name}: body must open after parameter list`)
  const end = matchBrace(src, open)
  assert.ok(end > -1, `${name}: braces must balance`)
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

const HANDLER_TEXT = extractFunction(mainJsx, 'handleIssueAnalysisChange')

function handlerHarness({ hydrated = true, initial = ISSUE_ANALYSIS_DEFAULT_SETTINGS, deferred = false } = {}) {
  const calls = []
  const pending = []
  const dirtyRef = { current: {} }
  const choiceRef = { current: windowChoiceFor(initial) }
  const seqRef = { current: 0 }
  const state = {
    issueAnalysis: initial,
    choice: windowChoiceFor(initial),
    persisted: JSON.stringify(serializeIssueAnalysisSettings(initial)),
    touched: false,
    busy: '',
    errors: [],
    orgId: 'org-A',
  }
  let rejectNext = false
  const persistScope = (payload, onPersisted, onFailed) => {
    calls.push(payload)
    if (deferred) {
      pending.push({
        succeed: () => onPersisted({}),
        fail: () => onFailed(new Error('patch failed')),
      })
    } else if (rejectNext) {
      rejectNext = false
      onFailed(new Error('patch failed'))
    } else {
      onPersisted({})
    }
  }
  const fn = new Function(
    'normalizeIssueAnalysisSettings', 'windowChoiceFor', 'ISSUE_ANALYSIS_WINDOW_CHOICES',
    'choicePreservingCustom',
    'issueAnalysisRef', 'issueAnalysisTouchedRef', 'issueAnalysisDirtyFieldsRef',
    'issueAnalysisRequestedJsonRef', 'issueAnalysisRequestSeqRef', 'issueAnalysisChoiceRef',
    'setIssueAnalysis', 'setIssueAnalysisChoice', 'serializeIssueAnalysisSettings',
    'issueAnalysisPersistedJsonRef', 'shouldPersist', 'analysisReadyRef', 'orgIdRef',
    'setRowError', 'persistScope',
    `${HANDLER_TEXT}\nreturn handleIssueAnalysisChange`,
  )
  const handler = fn(
    normalizeIssueAnalysisSettings,
    windowChoiceFor,
    ISSUE_ANALYSIS_WINDOW_CHOICES,
    choicePreservingCustom,
    { get current() { return state.issueAnalysis }, set current(v) { state.issueAnalysis = v } },
    { get current() { return state.touched }, set current(v) { state.touched = v } },
    dirtyRef,
    { current: JSON.stringify(serializeIssueAnalysisSettings(initial)) },
    seqRef,
    choiceRef,
    (v) => { state.issueAnalysis = v },
    (v) => { state.choice = v },
    serializeIssueAnalysisSettings,
    { get current() { return state.persisted }, set current(v) { state.persisted = v } },
    () => hydrated,
    { current: hydrated },
    { get current() { return state.orgId } },
    (row, msg) => { state.errors.push([row, msg]) },
    persistScope,
  )
  return {
    handler,
    state,
    calls,
    pending,
    dirtyRef,
    setRejectNext: (v) => { rejectNext = v },
  }
}

test('#1843: handleIssueAnalysisChange persists wire payload and only locks the ref after success', () => {
  const h = handlerHarness()
  h.handler({ enabled: false, windowMode: 'days', windowDays: 90 }, ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90)
  assert.deepEqual(h.calls, [{
    github_issues_analysis_enabled: false,
    github_issues_analysis_window_mode: 'days',
    github_issues_analysis_window_days: 90,
  }])
  assert.equal(h.state.touched, true)
  assert.equal(h.state.persisted, JSON.stringify(serializeIssueAnalysisSettings({
    enabled: false, windowMode: 'days', windowDays: 90,
  })))
})

test('#1843: a failed PATCH reverts local state to the persisted value and the same change retries', () => {
  const h = handlerHarness()
  h.setRejectNext(true)
  const next = { enabled: true, windowMode: 'days', windowDays: 30 }
  h.handler(next, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
  assert.equal(h.calls.length, 1, 'the change is attempted')
  assert.equal(h.state.persisted, JSON.stringify(serializeIssueAnalysisSettings(ISSUE_ANALYSIS_DEFAULT_SETTINGS)),
    'a rejected PATCH must not be recorded as persisted')
  assert.deepEqual(h.state.issueAnalysis, ISSUE_ANALYSIS_DEFAULT_SETTINGS,
    'a failed PATCH reverts the control to what the server holds')
  assert.equal(h.state.choice, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM,
    'the explicit Custom days choice is preserved when the reverted wire value is days/90')
  h.handler(next, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
  assert.equal(h.calls.length, 2, 'the same selection retries instead of being swallowed')
})

test('#1843: a failed PATCH does not revert over a newer queued change', () => {
  const h = handlerHarness({ deferred: true })
  const a = { enabled: true, windowMode: 'days', windowDays: 30 }
  const b = { enabled: true, windowMode: 'lifetime', windowDays: 30 }
  h.handler(a, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
  h.handler(b, ISSUE_ANALYSIS_WINDOW_CHOICES.LIFETIME)
  assert.equal(h.pending.length, 2, 'both changes are queued in order')
  h.pending[0].fail()
  assert.deepEqual(h.state.issueAnalysis, b, 'the newer queued selection is not reverted')
  assert.equal(h.state.errors.filter(([, msg]) => msg).length, 0,
    'a superseded failure is not surfaced over the newer change')
  h.pending[1].succeed()
  assert.equal(h.state.persisted, JSON.stringify(serializeIssueAnalysisSettings(b)))
  assert.deepEqual(h.state.issueAnalysis, b)
})

test('#1843: repeated identical payloads are distinguished by request generation', () => {
  const h = handlerHarness({ deferred: true })
  const a = { enabled: true, windowMode: 'days', windowDays: 30 }
  const b = { enabled: true, windowMode: 'lifetime', windowDays: 30 }
  h.handler(a, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
  h.handler(b, ISSUE_ANALYSIS_WINDOW_CHOICES.LIFETIME)
  h.handler(a, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
  assert.equal(h.pending.length, 3, 'the third change is a new generation, not deduped')
  h.pending[0].fail()
  assert.deepEqual(h.state.issueAnalysis, a, 'a stale first request cannot revert the newer state')
  h.pending[1].succeed()
  h.pending[2].succeed()
  assert.equal(h.state.persisted, JSON.stringify(serializeIssueAnalysisSettings(a)),
    'the final successful payload is what is stored')
  assert.deepEqual(h.state.issueAnalysis, a)
  assert.equal(h.state.errors.filter(([, msg]) => msg).length, 0)
})

test('#1843: a failed PATCH preserves an explicit Custom days choice at 90', () => {
  const h = handlerHarness({ deferred: true })
  const custom90 = { enabled: true, windowMode: 'days', windowDays: 90 }
  h.handler(custom90, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
  assert.equal(h.state.choice, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM,
    'selecting Custom days at 90 is local UI state')
  h.handler({ ...custom90, enabled: false }, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
  assert.equal(h.pending.length, 1, 'the toggle change is persisted')
  h.pending[0].fail()
  assert.equal(h.state.issueAnalysis.enabled, true, 'the failed change reverts the persisted value')
  assert.equal(h.state.choice, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM,
    'the explicit Custom days choice is not snapped back to the Last 90 days preset')
  assert.equal(
    choicePreservingCustom({ enabled: true, windowMode: 'lifetime', windowDays: 90 },
      ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM),
    ISSUE_ANALYSIS_WINDOW_CHOICES.LIFETIME,
    'a lifetime value still derives Lifetime',
  )
})

test('#1843: no analysis PATCH is sent before hydration resolves and dirty fields are precise', () => {
  const h = handlerHarness({ hydrated: false })
  h.handler({ enabled: true, windowMode: 'days', windowDays: 90 }, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
  assert.equal(h.calls.length, 0, 'pre-hydration changes stay local until the team state exists')
  assert.equal(h.dirtyRef.current.windowMode, true,
    'a pre-hydration lookback choice change marks the mode dirty so a seeded lifetime cannot win')
  assert.equal(h.dirtyRef.current.windowDays, undefined,
    'choosing Custom days without editing the number keeps the stored days')
  assert.equal(h.dirtyRef.current.enabled, undefined, 'an unchanged field is not marked dirty')

  const h2 = handlerHarness({ hydrated: false })
  h2.handler({ enabled: true, windowMode: 'days', windowDays: 30 }, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
  assert.equal(h2.dirtyRef.current.windowDays, true, 'an edited days value is dirty')

  const h3 = handlerHarness({ hydrated: false })
  h3.handler({ enabled: true, windowMode: 'days', windowDays: 90 }, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM, true)
  assert.equal(h3.dirtyRef.current.windowDays, true,
    'explicitly committing the default number is still a user edit')
})

test('#1843: a settle for a previous team never advances the persisted marker', () => {
  const h = handlerHarness({ deferred: true })
  h.handler({ enabled: true, windowMode: 'days', windowDays: 30 }, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
  h.state.orgId = 'org-B'
  h.pending[0].succeed()
  assert.equal(h.state.persisted, JSON.stringify(serializeIssueAnalysisSettings(ISSUE_ANALYSIS_DEFAULT_SETTINGS)),
    'the previous team callback must not advance the persisted marker')
  assert.equal(h.state.errors.filter(([, msg]) => msg).length, 0)
})

test('#1843: main.jsx hydrates on its own team-scoped guard and resets on logout + team switch', () => {
  // issue analysis has its OWN team-scoped hydration guard — it must not
  // require the repo list (reposLoaded) or GitHub connected state.
  const effectStart = mainJsx.indexOf('hydratedAnalysisOrgIdRef.current === currentOrgId')
  assert.notEqual(effectStart, -1, 'issue analysis must hydrate on its own team-scoped guard')
  const effectEnd = mainJsx.indexOf('}, [onboarding, currentOrgId])', effectStart)
  assert.ok(effectEnd > effectStart, 'the analysis hydration effect must declare its deps')
  const effectBody = mainJsx.slice(effectStart, effectEnd)
  assert.match(effectBody, /seedIssueAnalysisSettings\(onboarding\)/,
    'the analysis hydration effect must seed issue analysis settings')
  assert.doesNotMatch(effectBody, /reposLoaded|shouldHydrate/,
    'analysis hydration must not depend on reposLoaded')
  assert.match(effectBody, /analysisReadyRef\.current = true/,
    'hydration opens the analysis persist gate')
  assert.match(effectBody, /mergeIssueAnalysisWithHydrated\(/,
    'pre-hydration edits merge over the server-seeded values')
  assert.match(effectBody, /orgIdRef\.current !== _teamAtCall/,
    'the hydration persist callback must be team-scoped')
  assert.match(effectBody, /issueAnalysisRequestedJsonRef\.current = issueAnalysisPersistedJsonRef\.current/,
    'a failed hydration persist must re-arm retry of the same value')
  const seedText = extractFunction(mainJsx, 'seedIssueAnalysisSettings')
  assert.match(seedText, /hydrateIssueAnalysisSettings\(onboardingState\)/,
    'seeding must hydrate from the onboarding projection')
  // logout and switchTeam each reset the local state + refs + touched flag
  for (const [name, isAsync] of [['logout', true], ['switchTeam', true]]) {
    const body = extractFunction(mainJsx, name, { async: isAsync })
    assert.match(body, /setIssueAnalysis\(ISSUE_ANALYSIS_DEFAULT_SETTINGS\)/,
      `${name} must reset the issue-analysis state`)
    assert.match(body, /setIssueAnalysisChoice\(ISSUE_ANALYSIS_WINDOW_CHOICES\.DAYS_90\)/,
      `${name} must reset the lookback choice`)
    assert.match(body, /issueAnalysisPersistedJsonRef\.current = ISSUE_ANALYSIS_DEFAULT_WIRE_JSON/,
      `${name} must reset the persisted wire marker`)
    assert.match(body, /issueAnalysisRequestedJsonRef\.current = ISSUE_ANALYSIS_DEFAULT_WIRE_JSON/,
      `${name} must reset the requested wire marker`)
    assert.match(body, /analysisReadyRef\.current = false/,
      `${name} must close the analysis persist gate`)
    assert.match(body, /hydratedAnalysisOrgIdRef\.current = null/,
      `${name} must re-arm analysis hydration`)
    assert.match(body, /issueAnalysisTouchedRef\.current = false/,
      `${name} must clear the touched flag`)
  }
})
