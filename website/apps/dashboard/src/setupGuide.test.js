// setupGuide.test.js — run with node --test (Node 20+, zero deps: the
// derivation is pure, no jsdom/React needed) (#2001 W5).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { SETUP_GUIDE_COUNTED, setupGuide } from './setupGuide.js'

test('setup is automatic for every workspace, including deferred preferences', () => {
  assert.deepEqual(SETUP_GUIDE_COUNTED, ['first-use-observed'])
  for (const prefs of [{}, { fork: 'self' }, { fork: 'build' }, { compact: true },
    { fork_unsure_at: '2026-12-28' }, { fork: 'unknown' }]) {
    const g = setupGuide({ ...prefs, status: 'active', completed_steps: [
      'team-named', 'anchors-seeded', 'first-points-filed', 'decide-completed',
      'connection-written', 'capture-disclosed', 'other',
    ] })
    assert.equal(g.currentStep, 'first-use-observed')
    assert.equal(g.done, 0)
    assert.equal(g.total, 1)
    assert.equal(g.percent, 0)
    assert.equal(g.collapsed, false)
    assert.match(g.rows[0].label, /memory.*session.*decision.*map.*integration/)
    assert.ok(!g.rows.some((r) => r.id === 'decide-completed' || r.id === 'fork'))
  }
})

test('server completion collapses the card without claiming an agent connected', () => {
  for (const state of [{ status: 'complete', completed_steps: ['first-use-observed'] },
    { status: 'active', onboarding_complete: true }]) {
    const g = setupGuide(state)
    assert.equal(g.collapsed, true)
    assert.equal(g.status, 'complete')
    assert.equal(g.rows.find((r) => r.id === 'harness-connected').done, false)
  }
})

test('disclosure and connection are informational and never inflate progress', () => {
  const g = setupGuide({ completed_steps: ['first-use-observed', 'capture-disclosed', 'harness-connected'] })
  assert.equal(g.done, 1)
  assert.equal(g.percent, 100)
  assert.equal(g.currentStep, null)
  assert.equal(g.rows.filter((r) => r.counted).length, 1)
})

test('loading and graph outages never fabricate a checklist', () => {
  assert.equal(setupGuide(null).status, 'loading')
  for (const key of ['status', 'fork', 'version', 'compact']) {
    const g = setupGuide({ [key]: 'unavailable' })
    assert.equal(g.degraded, true)
    assert.deepEqual(g.rows, [])
  }
})
