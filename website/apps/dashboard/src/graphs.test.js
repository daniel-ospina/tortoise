// graphs.test.js — run with node --test (Node 20+, zero deps) (#2116 C7).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  GRAPH_KEY_SCOPES,
  canManageGraphKeys,
  deleteTypedMatches,
  graphAutoInjectBody,
  graphAutoInjectLabel,
  graphAutoInjectState,
  graphCanDelete,
  graphKeyApiId,
  graphKeyPanelEmptyLine,
  graphKeysSuppressed,
  graphMintBody,
  graphRecordingBody,
  graphRecordingLabel,
  graphRecordingState,
  graphsMeter,
  GRAPH_AUTO_INJECT_STATES,
  GRAPH_RECORDING_STATES,
  isDefaultGraph,
  sortedGraphRows,
  sortedTrashRows,
  teamAutoInjectEnabled,
  tierCreateLocked,
  TRASH_GRACE_DAYS,
  trashDaysLeft,
  trashEraseLabel,
} from './graphs.js'

const DEFAULT = { graph_id: 'default', name: 'default', kind: 'default', status: 'active', key_count: 0 }
const CUSTOM = (n) => ({ graph_id: `g-${n}`, name: `g-${n}`, kind: 'custom', status: 'active', key_count: 0 })

test('graphsMeter: pro/team null cap → ∞ label', () => {
  const m = graphsMeter([DEFAULT, CUSTOM('a')], null)
  assert.equal(m.used, 2)
  assert.equal(m.cap, null)
  assert.equal(m.label, '2 graphs · ∞ cap')
})

test('graphsMeter: free (cap 1) shows used/total', () => {
  const m = graphsMeter([DEFAULT], 1)
  assert.deepEqual(m, { used: 1, cap: 1, label: '1/1 graphs used' })
})

test('graphsMeter: solo (cap 2) partial + full use', () => {
  assert.equal(graphsMeter([DEFAULT], 2).label, '1/2 graphs used')
  assert.equal(graphsMeter([DEFAULT, CUSTOM('x')], 2).label, '2/2 graphs used')
})

test('graphsMeter: singular "graph"', () => {
  assert.equal(graphsMeter([], null).label, '0 graphs · ∞ cap')
  assert.equal(graphsMeter([DEFAULT], null).label, '1 graph · ∞ cap')
})

test('tierCreateLocked: free/anon locked; solo/pro/team/unknown open', () => {
  assert.equal(tierCreateLocked('free'), true)
  assert.equal(tierCreateLocked('anon'), true)
  assert.equal(tierCreateLocked('solo'), false) // solo max_graphs=2 (pricing.json) — NOT tier-blocked
  assert.equal(tierCreateLocked('pro'), false)
  assert.equal(tierCreateLocked('team'), false)
  assert.equal(tierCreateLocked(undefined), false)
  assert.equal(tierCreateLocked(null), false)
})

test('graphKeysSuppressed: suppress only rows with no real bindable id', () => {
  // #2306 (revised #17295): real graph rows (including a default row with a
  // real stable_id) report their count; only the derived literal 'default'
  // sentinel with no stable_id is suppressed (its keys live on API Keys).
  assert.equal(graphKeysSuppressed(DEFAULT), true)
  assert.equal(graphKeysSuppressed({ ...DEFAULT, key_count: 1 }), true)
  assert.equal(graphKeysSuppressed({ ...DEFAULT, stable_id: 'g_def0000001', key_count: 1 }), false)
  assert.equal(graphKeysSuppressed(CUSTOM('a')), false)
  assert.equal(graphKeysSuppressed({ ...CUSTOM('a'), key_count: 3 }), false)
  assert.equal(graphKeysSuppressed(null), true)
  assert.equal(graphKeysSuppressed(undefined), true)
  assert.equal(graphKeysSuppressed({ kind: 'default' }), true)
  assert.equal(graphKeysSuppressed({ kind: 'custom' }), true)
})

test('canManageGraphKeys: every graph with a real bindable id, including default', () => {
  assert.equal(canManageGraphKeys(DEFAULT), false)
  assert.equal(canManageGraphKeys({ ...DEFAULT, stable_id: 'g_def0000001' }), true)
  assert.equal(canManageGraphKeys(CUSTOM('a')), true)
  assert.equal(canManageGraphKeys(null), false)
  assert.equal(canManageGraphKeys({ kind: 'custom' }), false)
  assert.equal(graphKeyApiId({ graph_id: 'default', stable_id: 'g_def0000001' }), 'g_def0000001')
  assert.equal(graphKeyApiId({ graph_id: 'default' }), null)
})

test('graphCanDelete: default locked, custom deletable', () => {
  assert.equal(graphCanDelete(DEFAULT), false)
  assert.equal(graphCanDelete(CUSTOM('a')), true)
  assert.equal(graphCanDelete(null), false)
  assert.equal(graphCanDelete({ kind: 'custom' }), true)
})

test('isDefaultGraph', () => {
  assert.equal(isDefaultGraph(DEFAULT), true)
  assert.equal(isDefaultGraph(CUSTOM('a')), false)
  assert.equal(isDefaultGraph(null), false)
})

test('sortedGraphRows: default first, customs by name stable', () => {
  const rows = [CUSTOM('b'), DEFAULT, CUSTOM('a')]
  const out = sortedGraphRows(rows).map((g) => g.graph_id)
  assert.deepEqual(out, ['default', 'g-a', 'g-b'])
})

test('sortedGraphRows: empty + null-safe', () => {
  assert.deepEqual(sortedGraphRows([]), [])
  assert.deepEqual(sortedGraphRows(null), [])
  assert.deepEqual(sortedGraphRows(undefined), [])
})

test('graphKeyPanelEmptyLine: #2307 owner/admin keeps mint CTA; member gets who-can-create', () => {
  // Owner/admin panel renders the mint form next to the empty line — the
  // actionable "mint one above" copy stays truthful for them.
  assert.equal(
    graphKeyPanelEmptyLine(true),
    'No keys for this graph yet — mint one above (shown once).')
  assert.equal(
    graphKeyPanelEmptyLine(false),
    'No keys for this graph yet — only owners and admins can create keys.')
  // The member branch must never point at the owner-only mint control.
  assert.ok(!graphKeyPanelEmptyLine(false).includes('mint'))
})

test('graphMintBody: graph-bound data-plane scopes', () => {
  const b = graphMintBody('g-a', 'my key')
  assert.deepEqual(b, { graph_id: 'g-a', scopes: ['graphs:read', 'graphs:write'], name: 'my key' })
})

test('graphMintBody: blank name omitted, scopes always explicit', () => {
  const b = graphMintBody('g-a', '   ')
  assert.deepEqual(b, { graph_id: 'g-a', scopes: GRAPH_KEY_SCOPES })
  assert.ok(Array.isArray(GRAPH_KEY_SCOPES) && GRAPH_KEY_SCOPES.length === 2)
})

test('graphMintBody: no graph_id (team-wide legacy shape impossible from the panel) ', () => {
  // The panel only ever mints against an EXISTING graph's real id
  // (canManageGraphKeys gates the [Keys] action; the default graph's real
  // g_<hex> id is bindable since #17295, literal 'default' is refused).
  const b = graphMintBody('g_prod', '')
  assert.equal(b.graph_id, 'g_prod')
  assert.ok(b.scopes.length === 2)
})

// ── #2304 trash derivations ─────────────────────────────────────────────────
const T0 = Date.parse('2026-09-06T00:00:00Z') // fixed "now"
const TOMB = (id, deletedAt) => ({ graph_id: id, name: id, kind: 'custom', deleted_at: deletedAt })

test('trashDaysLeft: counts whole days from deleted_at to now', () => {
  const now = new Date(T0).toISOString()
  // Deleted exactly 4 days ago → the rest of the window.
  const old = new Date(T0 - 4 * 86400000).toISOString()
  assert.equal(trashDaysLeft(old, now), TRASH_GRACE_DAYS - 4)
  // Deleted just now → the full window.
  assert.equal(trashDaysLeft(now, now), TRASH_GRACE_DAYS)
  // Deleted past the window → 0 (past window; purge clears on cadence).
  const aged = new Date(T0 - (TRASH_GRACE_DAYS + 1) * 86400000).toISOString()
  assert.equal(trashDaysLeft(aged, now), 0)
})

test('trashDaysLeft: legacy (no deleted_at) and garbage are null-safe', () => {
  assert.equal(trashDaysLeft(null, new Date().toISOString()), null)
  assert.equal(trashDaysLeft('not-a-date', 'also-not'), null)
  assert.equal(trashDaysLeft(undefined, undefined), null)
})

test('trashEraseLabel: human labels for the countdown column', () => {
  const now = new Date(T0).toISOString()
  assert.equal(trashEraseLabel(new Date(T0 - 6 * 86400000).toISOString(), now), 'erases in 1 day')
  assert.equal(trashEraseLabel(new Date(T0 - 3 * 86400000).toISOString(), now), 'erases in 4 days')
  assert.equal(trashEraseLabel(new Date(T0 - 9 * 86400000).toISOString(), now), 'past window — pending erase')
  assert.equal(trashEraseLabel(null, now), 'past window — pending erase')
})

test('sortedTrashRows: oldest first (soonest erasure on top)', () => {
  const rows = [
    TOMB('new', new Date(T0 - 1 * 86400000).toISOString()),
    TOMB('old', new Date(T0 - 5 * 86400000).toISOString()),
    TOMB('legacy', null),
    TOMB('mid', new Date(T0 - 3 * 86400000).toISOString()),
  ]
  const out = sortedTrashRows(rows).map((r) => r.graph_id)
  // Legacy (no deleted_at) first, then ascending deleted_at.
  assert.deepEqual(out, ['legacy', 'old', 'mid', 'new'])
})

test('sortedTrashRows: empty + null-safe', () => {
  assert.deepEqual(sortedTrashRows([]), [])
  assert.deepEqual(sortedTrashRows(null), [])
  assert.deepEqual(sortedTrashRows(undefined), [])
})

// ── #2701 delete-modal type-to-confirm gate ──────────────────────────────
test('deleteTypedMatches: only the literal word "delete" passes', () => {
  assert.equal(deleteTypedMatches('delete'), true)
  assert.equal(deleteTypedMatches(' delete '), true)   // trim tolerated
  assert.equal(deleteTypedMatches('DELETE'), true)     // case-insensitive
  assert.equal(deleteTypedMatches('Delete'), true)
  assert.equal(deleteTypedMatches('delet'), false)
  assert.equal(deleteTypedMatches('deletee'), false)
  assert.equal(deleteTypedMatches('delete now'), false) // no extra words
  assert.equal(deleteTypedMatches(''), false)
  assert.equal(deleteTypedMatches(null), false)
  assert.equal(deleteTypedMatches(' x delete'), false)  // prefix fails
  assert.equal(deleteTypedMatches('delete x'), false)   // suffix fails
})

// ── #2650 per-graph recording override (C6 #2115 / #2302) ────────────────
test('graphRecordingState: true→on, false→off, null/absent→inherit', () => {
  assert.equal(graphRecordingState({ recording: true }), 'on')
  assert.equal(graphRecordingState({ recording: false }), 'off')
  assert.equal(graphRecordingState({ recording: null }), 'inherit')
  assert.equal(graphRecordingState({ graph_id: 'g-a' }), 'inherit') // older payload: no field
  assert.equal(graphRecordingState({}), 'inherit')
  assert.equal(graphRecordingState(null), 'inherit')
  assert.equal(graphRecordingState(undefined), 'inherit')
})

test('graphRecordingState: a truthy non-boolean is NOT read as an override', () => {
  // The server's field is a strict bool|null; anything else is anomalous and
  // must fall to 'inherit' rather than fabricate an on/off claim.
  assert.equal(graphRecordingState({ recording: 'true' }), 'inherit')
  assert.equal(graphRecordingState({ recording: 1 }), 'inherit')
  assert.equal(graphRecordingState({ recording: 0 }), 'inherit')
})

test('graphRecordingState/label: three-state vocabulary is stable', () => {
  assert.deepEqual(GRAPH_RECORDING_STATES, ['inherit', 'on', 'off'])
  assert.equal(graphRecordingLabel({ recording: true }), 'On')
  assert.equal(graphRecordingLabel({ recording: false }), 'Off')
  assert.equal(graphRecordingLabel({ recording: null }), 'Inherit')
  assert.equal(graphRecordingLabel(null), 'Inherit')
})

test('graphRecordingBody: select value → strict PATCH body (null clears the override)', () => {
  assert.deepEqual(graphRecordingBody('on'), { recording: true })
  assert.deepEqual(graphRecordingBody('off'), { recording: false })
  assert.deepEqual(graphRecordingBody('inherit'), { recording: null })
  // The select's value space round-trips through the body: body(select) → the
  // server value; an unknown value must NOT silently become an off/on write.
  assert.deepEqual(graphRecordingBody(''), { recording: null })
  assert.deepEqual(graphRecordingBody(undefined), { recording: null })
})

// ── #15816 per-graph automatic memory injection override (Org ceiling) ──
test('teamAutoInjectEnabled: default true unless explicitly false', () => {
  assert.equal(teamAutoInjectEnabled({ auto_inject: true }), true)
  assert.equal(teamAutoInjectEnabled({ auto_inject: false }), false)
  assert.equal(teamAutoInjectEnabled({}), true)
  assert.equal(teamAutoInjectEnabled(null), true)
  assert.equal(teamAutoInjectEnabled({ auto_inject: 'false' }), true)
})

test('graphAutoInjectState/label/body: three-state + Org-OFF ceiling precedence', () => {
  assert.deepEqual(GRAPH_AUTO_INJECT_STATES, ['inherit', 'on', 'off'])
  assert.equal(graphAutoInjectState({ auto_inject: true }), 'on')
  assert.equal(graphAutoInjectState({ auto_inject: false }), 'off')
  assert.equal(graphAutoInjectState({ auto_inject: null }), 'inherit')
  assert.equal(graphAutoInjectState({ auto_inject: 'true' }), 'inherit')
  assert.equal(graphAutoInjectState(null), 'inherit')

  assert.equal(graphAutoInjectLabel({ auto_inject: true }, true), 'On')
  assert.equal(graphAutoInjectLabel({ auto_inject: false }, true), 'Off')
  assert.equal(graphAutoInjectLabel({ auto_inject: null }, true), 'Inherit')
  // Org-OFF ceiling overrides every stored graph state in the read-only label
  assert.equal(graphAutoInjectLabel({ auto_inject: true }, false), 'Off (Org off)')
  assert.equal(graphAutoInjectLabel({ auto_inject: null }, false), 'Off (Org off)')

  assert.deepEqual(graphAutoInjectBody('on'), { auto_inject: true })
  assert.deepEqual(graphAutoInjectBody('off'), { auto_inject: false })
  assert.deepEqual(graphAutoInjectBody('inherit'), { auto_inject: null })
  assert.deepEqual(graphAutoInjectBody(''), { auto_inject: null })
})
