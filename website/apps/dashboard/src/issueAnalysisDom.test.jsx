// issueAnalysisDom.test.jsx — #1843 Slice 2b: the real MemorySources GitHub
// Issues modal rendered in jsdom. Covers the analysis toggle, the 90-day
// default / custom-days / lifetime lookback choices and their serialized wire
// payloads, validation, team-switch reset, and the honest job counters.
import { test, afterEach } from 'vitest'
import assert from 'node:assert/strict'
import React from 'react'
import { render, cleanup, act, fireEvent } from '@testing-library/react'
import { MemorySources } from './main.jsx'
import { DATA_SOURCES_ORDER } from './integrationsGrid.js'
import {
  ISSUE_ANALYSIS_DEFAULT_SETTINGS,
  ISSUE_ANALYSIS_WINDOW_CHOICES,
  serializeIssueAnalysisSettings,
  windowChoiceFor,
} from './issueAnalysisSettings.js'

afterEach(() => cleanup())

const settle = async (turns = 8) => {
  for (let i = 0; i < turns; i += 1) {
    await act(async () => { await Promise.resolve() })
  }
}

const CONNECTED_STATE = {
  github_connected: true,
  issues_enabled: true,
  session_recording: true,
  capture_extract: true,
  auto_inject: true,
  github_docs_indexed: false,
  github_indexed_at: null,
  github_issues_analysis_enabled: true,
  github_issues_analysis_window_mode: 'days',
  github_issues_analysis_window_days: 90,
}

function props(overrides = {}) {
  return {
    state: { ...CONNECTED_STATE, ...(overrides.state || {}) },
    loading: false,
    wizardHarness: null,
    github: { busy: false, connected: true, repos: 1 },
    issuesWantOn: false,
    docsWantOn: false,
    indexJob: null,
    docsJob: null,
    memoryBusy: '',
    memoryErrors: {},
    isOwnerAdmin: true,
    onToggleIssues() {},
    onToggleDocs() {},
    onToggleSessions() {},
    onToggleCaptureExtract() {},
    onToggleAutoInject() {},
    onConnectGithub() {},
    onIndexDocs() {},
    onReindexGithub() {},
    reposList: [],
    reposLoaded: false,
    reposLoadFailed: false,
    branchLists: {},
    docsScope: { repos: [], branches: {} },
    issuesScope: { repos: [] },
    onDocsScopeChange() {},
    onIssuesScopeChange() {},
    onLoadBranches() {},
    order: DATA_SOURCES_ORDER,
    surface: 'settings',
    ...overrides,
  }
}

const openIssues = (container) => {
  const tile = container.querySelector('[data-integration-key="github_issues"]')
  assert.ok(tile, 'the GitHub Issues tile renders')
  fireEvent.click(tile)
}

const panel = (container) => container.querySelector('#integration-panel-issues')

const analysisSwitch = (container) => container.querySelector(
  '[aria-label="Analyze issues into business map"]')

const radio = (container, label) => [...container.querySelectorAll(
  'input[type="radio"][name="issues-analysis-window"]')].find(
  (el) => el.closest('label')?.textContent.includes(label))

// Mirrors the App around MemorySources: state + choice, serialized payload
// capture, and a team-switch reset that replaces the settings with the new
// team's hydration (team A = custom 30d, team B = server defaults).
const TEAM_A = { enabled: true, windowMode: 'days', windowDays: 30 }
const TEAM_B = ISSUE_ANALYSIS_DEFAULT_SETTINGS

function AnalysisHarness({ team = 'A', initialSettings, indexJob, onPersist }) {
  const start = initialSettings || (team === 'A' ? TEAM_A : TEAM_B)
  const [settings, setSettings] = React.useState(start)
  const [choice, setChoice] = React.useState(windowChoiceFor(start))
  const prevTeam = React.useRef(team)
  React.useEffect(() => {
    if (prevTeam.current === team) return
    prevTeam.current = team
    const next = team === 'A' ? TEAM_A : TEAM_B
    setSettings(next)
    setChoice(windowChoiceFor(next))
  }, [team])
  return (
    <MemorySources
      {...props({
        indexJob,
        issueAnalysis: settings,
        issueAnalysisChoice: choice,
        onIssueAnalysisChange: (next, nextChoice) => {
          setSettings(next)
          setChoice(nextChoice || windowChoiceFor(next))
          if (onPersist) onPersist(serializeIssueAnalysisSettings(next))
        },
      })}
    />
  )
}

test('#1843: analysis toggle defaults On, explains shared Ingest tokens / zero-token sync, and toggles Off/On', async () => {
  const writes = []
  const { container } = render(
    <AnalysisHarness initialSettings={ISSUE_ANALYSIS_DEFAULT_SETTINGS} onPersist={(w) => writes.push(w)} />,
  )
  await settle()
  openIssues(container)
  await settle()

  const body = panel(container)
  assert.ok(body, 'the GitHub Issues panel is open')
  const toggle = analysisSwitch(container)
  assert.ok(toggle, 'the analysis toggle renders')
  assert.equal(toggle.getAttribute('aria-checked'), 'true', 'default On')
  assert.match(body.textContent, /Analyze issues into business map/)
  assert.match(body.textContent, /On/)
  assert.match(body.textContent, /Ingest tokens/, 'names shared Ingest tokens')
  assert.match(body.textContent, /zero token cost/, 'explains the Off state cost')
  assert.doesNotMatch(body.textContent, /claims?\s+allowance/i, 'never uses the retired claims-allowance phrase')
  assert.match(body.textContent, /Lookback window/, 'lookback is visible while analysis is On')

  fireEvent.click(toggle)
  await settle()
  assert.equal(analysisSwitch(container).getAttribute('aria-checked'), 'false')
  assert.match(panel(container).textContent, /Off/)
  assert.equal(panel(container).querySelector('input[name="issues-analysis-window"]'), null,
    'lookback control hides when analysis is Off')
  assert.deepEqual(writes.at(-1), {
    github_issues_analysis_enabled: false,
    github_issues_analysis_window_mode: 'days',
    github_issues_analysis_window_days: 90,
  })

  fireEvent.click(analysisSwitch(container))
  await settle()
  assert.equal(analysisSwitch(container).getAttribute('aria-checked'), 'true')
  assert.equal(writes.at(-1).github_issues_analysis_enabled, true)
  assert.ok(radio(container, 'Last 90 days (default)'))
})

test('#1843: lookback 90d default / custom days / lifetime serialize the right wire fields', async () => {
  const writes = []
  const { container } = render(
    <AnalysisHarness initialSettings={ISSUE_ANALYSIS_DEFAULT_SETTINGS} onPersist={(w) => writes.push(w)} />,
  )
  await settle()
  openIssues(container)
  await settle()

  const days90 = radio(container, 'Last 90 days (default)')
  const custom = radio(container, 'Custom days')
  const lifetime = radio(container, 'Lifetime')
  assert.ok(days90 && custom && lifetime, 'all three lookback choices render')
  assert.equal(days90.checked, true, '90 days is the default choice')
  assert.equal(custom.checked, false)
  assert.equal(lifetime.checked, false)
  assert.equal(container.querySelector('input[aria-label="Custom lookback days"]'), null)

  fireEvent.click(custom)
  await settle()
  assert.equal(radio(container, 'Custom days').checked, true)
  const input = container.querySelector('input[aria-label="Custom lookback days"]')
  assert.ok(input, 'custom days reveals the integer input')
  assert.equal(input.min, '1')
  assert.equal(input.max, '3650')
  assert.equal(input.value, '90')

  const writesBefore = writes.length
  fireEvent.change(input, { target: { value: '30' } })
  await settle()
  assert.equal(writes.length, writesBefore, 'typing a window does not persist per keystroke')
  fireEvent.blur(input)
  await settle()
  assert.deepEqual(writes.at(-1), {
    github_issues_analysis_enabled: true,
    github_issues_analysis_window_mode: 'days',
    github_issues_analysis_window_days: 30,
  })

  fireEvent.click(lifetime)
  await settle()
  assert.equal(radio(container, 'Lifetime').checked, true)
  assert.equal(container.querySelector('input[aria-label="Custom lookback days"]'), null,
    'lifetime hides the custom days input')
  assert.deepEqual(writes.at(-1), {
    github_issues_analysis_enabled: true,
    github_issues_analysis_window_mode: 'lifetime',
    github_issues_analysis_window_days: 30,
  })

  fireEvent.click(radio(container, 'Last 90 days (default)'))
  await settle()
  assert.equal(radio(container, 'Last 90 days (default)').checked, true)
  assert.deepEqual(writes.at(-1), {
    github_issues_analysis_enabled: true,
    github_issues_analysis_window_mode: 'days',
    github_issues_analysis_window_days: 90,
  })
})

test('#1843: custom-days validation clamps integers to 1..3650 and ignores malformed/empty drafts', async () => {
  const writes = []
  const { container } = render(
    <AnalysisHarness initialSettings={ISSUE_ANALYSIS_DEFAULT_SETTINGS} onPersist={(w) => writes.push(w)} />,
  )
  await settle()
  openIssues(container)
  await settle()
  fireEvent.click(radio(container, 'Custom days'))
  await settle()

  const input = () => container.querySelector('input[aria-label="Custom lookback days"]')
  fireEvent.change(input(), { target: { value: '0' } })
  fireEvent.blur(input())
  await settle()
  assert.equal(writes.at(-1).github_issues_analysis_window_days, 1, 'below-range clamps to 1')
  assert.equal(input().value, '1')

  fireEvent.change(input(), { target: { value: '4000' } })
  fireEvent.blur(input())
  await settle()
  assert.equal(writes.at(-1).github_issues_analysis_window_days, 3650, 'above-range clamps to 3650')
  assert.equal(input().value, '3650')

  const countBefore = writes.length
  fireEvent.change(input(), { target: { value: '30.5' } })
  await settle()
  assert.equal(writes.length, countBefore, 'non-integer draft is not persisted')
  fireEvent.blur(input())
  await settle()
  assert.equal(writes.length, countBefore, 'non-integer draft is never persisted')
  assert.equal(input().value, '3650', 'blur reverts an invalid draft to the last valid value')

  fireEvent.change(input(), { target: { value: '' } })
  await settle()
  assert.equal(writes.length, countBefore, 'empty draft is not persisted')
  fireEvent.blur(input())
  await settle()
  assert.equal(input().value, '3650')
  assert.equal(writes.length, countBefore)
})

test('#1843: a typed custom window folds into a subsequent control choice and never drops digits', async () => {
  const writes = []
  const { container } = render(
    <AnalysisHarness initialSettings={ISSUE_ANALYSIS_DEFAULT_SETTINGS} onPersist={(w) => writes.push(w)} />,
  )
  await settle()
  openIssues(container)
  await settle()
  fireEvent.click(radio(container, 'Custom days'))
  await settle()

  const input = () => container.querySelector('input[aria-label="Custom lookback days"]')
  fireEvent.change(input(), { target: { value: '3' } })
  await settle()
  assert.equal(input().disabled, false, 'the input stays enabled across keystrokes')
  assert.equal(input().value, '3', 'input stays editable between keystrokes')
  fireEvent.change(input(), { target: { value: '30' } })
  await settle()
  assert.equal(input().value, '30')

  // Choosing Lifetime folds the pending 30-day draft into the commit.
  fireEvent.click(radio(container, 'Lifetime'))
  await settle()
  assert.equal(radio(container, 'Lifetime').checked, true)
  assert.deepEqual(writes.at(-1), {
    github_issues_analysis_enabled: true,
    github_issues_analysis_window_mode: 'lifetime',
    github_issues_analysis_window_days: 30,
  })
})

test('#1843: clicking the already-selected Custom days radio commits a typed draft and modal close resets it', async () => {
  const writes = []
  const { container } = render(
    <AnalysisHarness initialSettings={ISSUE_ANALYSIS_DEFAULT_SETTINGS} onPersist={(w) => writes.push(w)} />,
  )
  await settle()
  openIssues(container)
  await settle()
  fireEvent.click(radio(container, 'Custom days'))
  await settle()

  const input = () => container.querySelector('input[aria-label="Custom lookback days"]')
  const custom = radio(container, 'Custom days')
  input().focus()
  fireEvent.change(input(), { target: { value: '45' } })
  await settle()
  const before = writes.length
  // In a browser, clicking the already-checked Custom radio focuses it and
  // fires blur (with no change event) — the draft must still commit once.
  fireEvent.blur(input(), { relatedTarget: custom })
  fireEvent.click(custom)
  await settle()
  assert.equal(writes.length, before + 1, 'the draft is committed once')
  assert.equal(writes.at(-1).github_issues_analysis_window_days, 45)

  // An uncommitted draft must not survive closing the modal with Escape.
  fireEvent.change(input(), { target: { value: '150' } })
  await settle()
  assert.equal(input().value, '150')
  fireEvent.keyDown(document, { key: 'Escape' })
  await settle()
  openIssues(container)
  await settle()
  assert.equal(radio(container, 'Custom days').checked, true)
  assert.equal(input().value, '45',
    'reopening the modal shows the persisted window, not the abandoned draft')
})

test('#1843: switching Custom -> Lifetime -> Custom discards a stale draft when days are unchanged', async () => {
  const { container } = render(<AnalysisHarness team="A" initialSettings={{ enabled: true, windowMode: 'days', windowDays: 30 }} />)
  await settle()
  openIssues(container)
  await settle()

  const input = () => container.querySelector('input[aria-label="Custom lookback days"]')
  assert.equal(input().value, '30')
  fireEvent.change(input(), { target: { value: '' } })
  await settle()
  assert.equal(input().value, '')

  fireEvent.click(radio(container, 'Lifetime'))
  await settle()
  assert.equal(container.querySelector('input[aria-label="Custom lookback days"]'), null)
  fireEvent.click(radio(container, 'Custom days'))
  await settle()
  assert.equal(input().value, '30', 'the stale invalid draft is gone after the remount')
})

test('#1843: a team switch resets the controls to the new team and discards stale drafts', async () => {
  const { container, rerender } = render(<AnalysisHarness team="A" />)
  await settle()
  openIssues(container)
  await settle()

  assert.equal(radio(container, 'Custom days').checked, true, 'team A hydrates custom 30 days')
  const input = () => container.querySelector('input[aria-label="Custom lookback days"]')
  assert.equal(input().value, '30')
  // An uncommitted draft must not survive the team switch.
  fireEvent.change(input(), { target: { value: '' } })
  await settle()
  assert.equal(input().value, '')

  rerender(<AnalysisHarness team="B" />)
  await settle()
  assert.equal(radio(container, 'Last 90 days (default)').checked, true,
    'team B hydrates its own default window')
  assert.equal(container.querySelector('input[aria-label="Custom lookback days"]'), null)

  rerender(<AnalysisHarness team="A" />)
  await settle()
  assert.equal(radio(container, 'Custom days').checked, true)
  assert.equal(input().value, '30', 'team A re-hydrates 30 (the stale empty draft is gone)')
})

test('#1843: job counters render honestly beside sync counts and omit zero/absent fields', async () => {
  const withCounters = render(<MemorySources {...props({
    indexJob: {
      status: 'completed',
      repos_processed: 2,
      issues_beyond_window: 1,
      issues_analyzed: 3,
      analysis_tokens_used: 1234,
      issues_pending_budget: 2,
    },
  })} />)
  await settle()
  openIssues(withCounters.container)
  await settle()
  const text = panel(withCounters.container).textContent
  assert.match(text, /Sync complete across 2 repos; 1 issues beyond window\./)
  assert.match(text, /3 issues analyzed/)
  assert.match(text, /1,234 Ingest tokens used/)
  assert.match(text, /2 issues pending Ingest token budget/)
  cleanup()

  const withoutCounters = render(<MemorySources {...props({
    indexJob: {
      status: 'completed',
      repos_processed: 1,
      issues_analyzed: 0,
      analysis_tokens_used: 0,
      issues_pending_budget: 0,
    },
  })} />)
  await settle()
  openIssues(withoutCounters.container)
  await settle()
  const plain = panel(withoutCounters.container).textContent
  assert.match(plain, /Sync complete across 1 repos\./)
  assert.doesNotMatch(plain, /issues? analyzed/)
  assert.doesNotMatch(plain, /Ingest tokens used/)
  assert.doesNotMatch(plain, /pending Ingest token budget/)
  cleanup()

  const singular = render(<MemorySources {...props({
    indexJob: {
      status: 'completed',
      issues_analyzed: 1,
      analysis_tokens_used: 1,
      issues_pending_budget: 1,
    },
  })} />)
  await settle()
  openIssues(singular.container)
  await settle()
  const one = panel(singular.container).textContent
  assert.match(one, /1 issue analyzed/)
  assert.match(one, /1 Ingest token used/)
  assert.match(one, /1 issue pending Ingest token budget/)
})

test('#17518: closing the source modal does not steal focus moved before the deferred restore fires', async () => {
  const frames = []
  const realRaf = globalThis.requestAnimationFrame
  const realCancel = globalThis.cancelAnimationFrame
  globalThis.requestAnimationFrame = (cb) => { frames.push(cb); return frames.length }
  globalThis.cancelAnimationFrame = () => {}
  try {
    const { container } = render(
      <AnalysisHarness initialSettings={ISSUE_ANALYSIS_DEFAULT_SETTINGS} />,
    )
    await settle()
    openIssues(container)
    await settle()
    fireEvent.keyDown(document, { key: 'Escape' })
    await settle()

    const search = container.querySelector('input[aria-label="Search integrations"]')
    search.focus()
    assert.equal(document.activeElement, search)
    for (const cb of frames.splice(0)) cb()
    assert.equal(document.activeElement, search,
      'the deferred restore must not steal focus from the control the user moved to')
  } finally {
    globalThis.requestAnimationFrame = realRaf
    globalThis.cancelAnimationFrame = realCancel
  }
})
