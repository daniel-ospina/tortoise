// permissionMatrix.dom.test.jsx — Stage 5 (#17585) DOM tests for the single
// reusable collapsible 4-column PermissionMatrix across Solo/Builder (100+
// graphs) and Team/Enterprise (Graph -> Space -> Raw Source + Share expand +
// indeterminate parent + Capped by your access).
import React, { useState } from 'react'
import { afterEach, expect, test } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { PermissionMatrix } from './PermissionMatrix.jsx'
import { emptyCaps, filterMatrixGraphs, userCeilingForRole } from './permissionMatrixModel.js'

afterEach(() => cleanup())

function Harness({ initialValue, ...props }) {
  const [val, setVal] = useState(initialValue)
  return <PermissionMatrix value={val} onChange={setVal} {...props} />
}

test('#17585: Free/Solo/Builder renders 3 columns (Read | Write | Delete) with zero Share column', () => {
  const graphs = [
    { graph_id: 'g1', name: 'Main' },
    { graph_id: 'g2', name: 'Customer Acme' },
  ]
  render(
    <Harness
      initialValue={{ mode: 'selected', allCaps: emptyCaps(), graphs: {}, spaces: {} }}
      graphs={graphs}
      advanced={false}
    />,
  )
  expect(screen.getByRole('columnheader', { name: 'Read' })).toBeTruthy()
  expect(screen.getByRole('columnheader', { name: 'Write' })).toBeTruthy()
  expect(screen.getByRole('columnheader', { name: 'Delete' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: /Share/ })).toBeNull()
})

test('#17585: Team walkthrough — multi-graph, multi-space config inside one 4-column table with indeterminate parent', () => {
  const graphs = [
    { graph_id: 'g1', name: 'Product' },
    { graph_id: 'g2', name: 'Engineering' },
    { graph_id: 'g3', name: 'Support' },
  ]
  const spacesByGraph = {
    g2: [
      { scope_id: 'core', name: 'Core', preset: 'team_scoped' },
      { scope_id: 'secrets', name: 'Secrets', preset: 'restricted_exec_hr_finance' },
    ],
  }
  render(
    <Harness
      initialValue={{ mode: 'selected', allCaps: emptyCaps(), graphs: {}, spaces: {} }}
      graphs={graphs}
      spacesByGraph={spacesByGraph}
      advanced
    />,
  )

  // Share starts collapsed and expands inline into Internal & External
  const shareToggle = screen.getByRole('button', { name: /Share ▾/ })
  fireEvent.click(shareToggle)
  expect(screen.getByRole('button', { name: /Share \(Internal\) ▴/ })).toBeTruthy()
  expect(screen.getByRole('columnheader', { name: /Share \(External\)/ })).toBeTruthy()

  // Grant Read across all 3 graphs
  fireEvent.click(screen.getByLabelText('Product — Read'))
  fireEvent.click(screen.getByLabelText('Engineering — Read'))
  fireEvent.click(screen.getByLabelText('Support — Read'))

  // Expand Engineering spaces and grant Write + Delete only on Core (leave Raw sources off, Share off)
  fireEvent.click(screen.getByRole('button', { name: 'Expand spaces for Engineering' }))
  fireEvent.click(screen.getByLabelText('Engineering / Core — Write'))
  fireEvent.click(screen.getByLabelText('Engineering / Core — Delete'))

  // Parent Engineering Write checkbox is indeterminate ([–])
  const parentWrite = screen.getByLabelText('Engineering — Write')
  expect(parentWrite.indeterminate).toBe(true)
  expect(parentWrite.getAttribute('aria-checked')).toBe('mixed')

  // Raw sources checkbox starts unchecked and enabled (because Read is on)
  const rawBox = screen.getByLabelText('Engineering / Core — Raw sources (transcripts & originals)')
  expect(rawBox.checked).toBe(false)
  expect(rawBox.disabled).toBe(false)

  // Live plain-English summary captures the exact configuration
  const summary = screen.getByRole('status').textContent
  expect(summary).toContain('Engineering / Core (Read, Write, Delete)')
  expect(summary).toContain('Raw sources off')
  expect(summary).toContain('Share off')
})

test('#17585: Builder 120-graph scale shows auto-search, filters in <50ms, and supports All graphs toggle', () => {
  const graphs = Array.from({ length: 120 }, (_, i) => ({
    graph_id: `g_cust_${i}`,
    name: `Customer ${i}`,
  }))
  const t0 = performance.now()
  const filtered = filterMatrixGraphs(graphs, { query: 'Customer 119' })
  const elapsed = performance.now() - t0
  expect(elapsed).toBeLessThan(50)
  expect(filtered).toHaveLength(1)
  expect(filtered[0].graph_id).toBe('g_cust_119')

  render(
    <Harness
      initialValue={{ mode: 'all', allCaps: { ...emptyCaps(), read: true, write: true }, graphs: {}, spaces: {} }}
      graphs={graphs}
      advanced={false}
    />,
  )
  const search = screen.getByLabelText('Filter graphs')
  fireEvent.change(search, { target: { value: 'Customer 119' } })
  expect(screen.getByLabelText('Customer 119 — Read')).toBeTruthy()
  expect(screen.queryByLabelText('Customer 0 — Read')).toBeNull()
})

test('#17585: Capped by your access badge renders and disables columns beyond user role ceiling', () => {
  const graphs = [{ graph_id: 'g1', name: 'Main' }]
  render(
    <Harness
      initialValue={{
        mode: 'all',
        allCaps: { ...emptyCaps(), read: true, write: true, share_external: true },
        graphs: {},
        spaces: {},
      }}
      graphs={graphs}
      advanced
      userCeiling={userCeilingForRole('viewer')}
    />,
  )
  expect(screen.getByText('Capped by your access')).toBeTruthy()
  expect(screen.getByLabelText('All graphs — Write').disabled).toBe(true)
  expect(screen.getByLabelText('All graphs — Read').disabled).toBe(false)
})
