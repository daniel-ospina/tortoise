// #17319: MemorySources (Settings → Data sources GitHub Issues panel) renders a
// per-repo target-graph selector when the Organization has >1 active graph and
// saves through the PUT /v1/onboarding/github/repo-routing callback.
import { test, afterEach } from 'vitest'
import assert from 'node:assert/strict'
import React from 'react'
import { render, cleanup, act, fireEvent } from '@testing-library/react'
import { MemorySources } from './main.jsx'
import { DATA_SOURCES_ORDER } from './integrationsGrid.js'

afterEach(() => cleanup())

const settle = async (turns = 8) => {
  for (let i = 0; i < turns; i += 1) {
    await act(async () => { await Promise.resolve() })
  }
}

const STATE = {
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
  github_repo_graph_map: {},
}

const GRAPHS = [
  { graph_id: 'default', stable_id: 'g_aaaaaaaaaaaaaaaa', name: 'Default', kind: 'default', status: 'active' },
  { graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom', status: 'active' },
]

function props(overrides = {}) {
  const { state: stateOverride, ...rest } = overrides
  return {
    state: { ...STATE, ...(stateOverride || {}) },
    loading: false,
    wizardHarness: null,
    github: { busy: false, connected: true, repos: 1, org: 'acme' },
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
    reposList: ['repo1', 'repo2'],
    reposLoaded: true,
    reposLoadFailed: false,
    branchLists: {},
    graphs: GRAPHS,
    docsScope: { repos: [], branches: {} },
    issuesScope: { repos: [] },
    onDocsScopeChange() {},
    onIssuesScopeChange() {},
    onLoadBranches() {},
    order: DATA_SOURCES_ORDER,
    surface: 'settings',
    ...rest,
  }
}

const openIssues = (container) => {
  const tile = container.querySelector('[data-integration-key="github_issues"]')
  assert.ok(tile, 'GitHub Issues tile renders')
  fireEvent.click(tile)
}

function RoutingHarness({ calls, initialMap }) {
  const [map, setMap] = React.useState(initialMap)
  return (
    <MemorySources {...props({
      state: { github_repo_graph_map: map },
      onRepoRoutingChange: async (next) => { calls.push(next); setMap(next) },
    })}
    />
  )
}

test('#17319: Settings GitHub panel saves a per-repo target graph', async () => {
  const calls = []
  const { container } = render(
    <RoutingHarness calls={calls}
      initialMap={{ 'acme/repo1': 'g_bbbbbbbbbbbbbbbb' }} />,
  )
  await settle()
  openIssues(container)
  await settle()
  const select = container.querySelector('select[aria-label="Target graph for repo1"]')
  assert.ok(select, 'per-repo target graph dropdown renders')
  assert.equal(select.value, 'g_bbbbbbbbbbbbbbbb', 'existing stored target is selected')
  const options = [...select.querySelectorAll('option')].map((o) => o.textContent)
  assert.deepEqual(options, ['Default graph', 'Default', 'Research'])

  const second = container.querySelector('select[aria-label="Target graph for repo2"]')
  assert.equal(second.value, '')
  fireEvent.change(second, { target: { value: 'g_bbbbbbbbbbbbbbbb' } })
  await settle()
  assert.deepEqual(calls.at(-1), {
    'acme/repo1': 'g_bbbbbbbbbbbbbbbb',
    'acme/repo2': 'g_bbbbbbbbbbbbbbbb',
  })

  const first = container.querySelector('select[aria-label="Target graph for repo1"]')
  fireEvent.change(first, { target: { value: '' } })
  await settle()
  assert.deepEqual(calls.at(-1), { 'acme/repo2': 'g_bbbbbbbbbbbbbbbb' })
})

test('#17319: routing selector stays hidden with one graph and surfaces save errors', async () => {
  const single = render(
    <MemorySources {...props({ graphs: [GRAPHS[0]] })} />,
  )
  await settle()
  openIssues(single.container)
  await settle()
  assert.equal(single.container.querySelector('select[aria-label^="Target graph for"]'), null,
    'single-graph organizations see no routing dropdown')
  cleanup()

  const failing = render(
    <MemorySources {...props({
      onRepoRoutingChange: async () => { throw new Error('routing save failed') },
    })}
    />,
  )
  await settle()
  openIssues(failing.container)
  await settle()
  const select = failing.container.querySelector('select[aria-label="Target graph for repo1"]')
  fireEvent.change(select, { target: { value: 'g_bbbbbbbbbbbbbbbb' } })
  await settle()
  const alert = failing.container.querySelector('#integration-panel-issues .error[role="alert"]')
  assert.ok(alert, 'save failure renders an inline alert')
  assert.match(alert.textContent, /routing save failed/)
})
