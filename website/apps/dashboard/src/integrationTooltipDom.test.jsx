// integrationTooltipDom.test.jsx — #16045: the integration-tile tooltip's
// dismiss/association BEHAVIOUR, executed in jsdom.
//
// WHY THIS FILE EXISTS. `MemorySources`'s tooltip affordance (`tooltipDismissed`
// / `tooltipHovered`, the `data-tooltip-dismissed` JSX↔CSS contract, and the
// document-level Escape listener) was pinned by NOTHING in any test lane before
// #16045. `integrationsGridRender.test.js`'s `#16013` row is a STATIC pin: it
// can see the STRUCTURE (the tooltip is a sibling of the tile, `aria-describedby`
// names the id the tooltip sets) but not the BEHAVIOUR — hover/leave/focus/blur/
// Escape all live in handlers and CSS. Rounds 1 and 2 of the #16037 review each
// shipped a green suite with broken tooltip behaviour (first a `title` +
// `aria-describedby` duplicate, then a hover-only CSS reveal with no dismiss
// path), so the static scan was measured blind twice.
//
// #16045 extracts that behaviour to `useIntegrationTooltip`
// (integrationTooltip.js); this file renders `MemorySources` (which consumes
// the hook) and asserts, as ONE coarse test (one test per behaviour, not four
// facet pins):
//   * hover/leave + focus/blur visibility, and the `aria-describedby` ↔ tooltip
//     `id` association;
//   * the document-level Escape keydown setting `data-tooltip-dismissed="true"`
//     while a tooltip tile is hovered, and the tile's own Escape keydown while
//     focused;
//   * re-arm on leave/blur;
//   * the JSX↔CSS contract: the SAME `data-tooltip-dismissed` name appears in
//     the rendered DOM AND in index.css's `:not([data-tooltip-dismissed='true'])`
//     reveal gate, so a one-sided rename on either side reddens this lane.
//
// Runner: vitest + jsdom. Reached through `src/domSuite.test.js` (a `node:test`
// file) exactly like every other `src/*.test.jsx` file; `npm run test:dom` runs
// the lane directly.
import { test, afterEach } from 'vitest'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import React from 'react'
import { render, cleanup, act, fireEvent } from '@testing-library/react'
import { MemorySources } from './main.jsx'
import { DATA_SOURCES_ORDER } from './integrationsGrid.js'

const here = dirname(fileURLToPath(import.meta.url))

afterEach(() => {
  cleanup()
  try { localStorage.clear() } catch { /* optional */ }
})

// A settle, not a bare tick: an `await act(async () => {})` flush covers both a
// React commit and the effects registered on it (the document Escape listener is
// registered in `useIntegrationTooltip`'s effect, so a single microtask settle
// is enough to make the next dispatched Escape observable).
const settle = async () => {
  await act(async () => { await Promise.resolve() })
}

function props(overrides = {}) {
  return {
    state: {
      github_connected: false, session_recording: false, capture_extract: true,
      auto_inject: true, github_docs_indexed: false, github_indexed_at: null,
    },
    loading: false,
    wizardHarness: null,
    github: { busy: false, connected: false, repos: 0 },
    issuesWantOn: false,
    docsWantOn: false,
    indexJob: null,
    docsJob: null,
    memoryBusy: null,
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

test('#16045: hover-dismiss-rearm, focus-dismiss-rearm, and the JSX↔CSS dismiss contract', async () => {
  const { container } = render(<MemorySources {...props()} />)
  await settle()

  // The tile under test is the one shipped source with a tooltip.
  const button = container.querySelector('[data-integration-key="github_issues"]')
  assert.ok(button, 'the GitHub Issues tile renders')
  const cell = button.closest('.integration-tile-cell')
  assert.ok(cell, 'the tile is wrapped in its tooltip cell')
  const tooltip = cell.querySelector('[role="tooltip"]')
  assert.ok(tooltip, 'a tooltip-bearing tile renders a real tooltip role')

  // Association: aria-describedby names the id the tooltip actually sets, and
  // the tooltip is a SIBLING of the button (a `role="tooltip"` inside <button>
  // is presentational — WAI-ARIA 1.2), so the role reaches the a11y tree.
  assert.equal(tooltip.id, 'integration-tooltip-github_issues')
  assert.equal(button.getAttribute('aria-describedby'), tooltip.id,
    'the tile button binds its description to the tooltip element')
  assert.equal(button.contains(tooltip), false, 'the tooltip is a sibling, not a descendant of the button')
  assert.match(tooltip.textContent, /GitHub issues/)

  // HOVER path: mouseOver reveals (armed), document Escape dismisses, mouseOut
  // re-arms.
  fireEvent.mouseOver(cell)
  await settle()
  assert.equal(cell.getAttribute('data-tooltip-dismissed'), null,
    'hover reveals the tooltip (the cell is not dismissed)')
  fireEvent.keyDown(document, { key: 'Escape' })
  await settle()
  assert.equal(cell.getAttribute('data-tooltip-dismissed'), 'true',
    'document-level Escape while hovered dismisses the tooltip')
  fireEvent.mouseOut(cell)
  await settle()
  assert.equal(cell.getAttribute('data-tooltip-dismissed'), null,
    'mouseleave re-arms the tooltip for the next hover')

  // FOCUS path: Escape while focused dismisses, focus reveals, blur re-arms.
  fireEvent.keyDown(button, { key: 'Escape' })
  await settle()
  assert.equal(cell.getAttribute('data-tooltip-dismissed'), 'true',
    'Escape while focused dismisses the tooltip')
  fireEvent.focusIn(button)
  await settle()
  assert.equal(cell.getAttribute('data-tooltip-dismissed'), null,
    'focus reveals the tooltip (onFocus re-arms)')
  fireEvent.keyDown(button, { key: 'Escape' })
  await settle()
  assert.equal(cell.getAttribute('data-tooltip-dismissed'), 'true',
    'Escape while focused dismisses again')
  fireEvent.focusOut(button)
  await settle()
  assert.equal(cell.getAttribute('data-tooltip-dismissed'), null,
    'blur re-arms the tooltip')

  // JSX↔CSS contract: the attribute the JSX sets and the selector index.css
  // gates the reveal on must name the SAME attribute. A one-sided rename on
  // either side (deleting the attribute from the JSX, or the
  // `:not([data-tooltip-dismissed='true'])` selector from index.css) reddens
  // this lane — which is the failure #16037 shipped twice with every gate green.
  const css = readFileSync(join(here, 'index.css'), 'utf8')
  assert.ok(css.includes(':not([data-tooltip-dismissed=\'true\'])'),
    'index.css must gate the reveal on :not([data-tooltip-dismissed=\'true\'])')
  // The dismissed cell must MATCH the selector's value (so the :not() actually
  // hides it): the JSX writes the exact string `'true'`, never a lookalike.
  assert.ok(css.includes('.integration-tooltip'), 'the tooltip has a stylesheet rule')
})
