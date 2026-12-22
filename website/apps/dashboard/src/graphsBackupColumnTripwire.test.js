// #2784: structural tripwire for the Graphs table's Last-backup column.
//
// Why this file exists: the dashboard's ONLY pre-existing placement guard for
// this surface was vacuous (#3245 — it asserted a string literal that exists
// nowhere and sliced the Overview branch, not the Graphs table). Every
// assertion here must be able to FAIL: each is anchored to a concrete slice
// whose length is asserted non-zero first, so a moved/renamed region breaks
// the anchor instead of silently passing.
//
// The last case is an ARTIFACT guard: since #3775 the dashboard bundle is
// untracked and BUILD-time generated, so CI builds it before this suite runs
// (`dashboard-js-tests` → `npm ci && npm run build && node --test`). The case
// asserts the FRESH vite output carries this column's current copy — run
// `npm run build` before this suite locally or it fails on a missing dist/.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { existsSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  graphBackupCellState,
  graphBackupSummary,
} from './graphs.js'

const HERE = dirname(fileURLToPath(import.meta.url))
const mainJsx = readFileSync(join(HERE, 'main.jsx'), 'utf8')
const css = readFileSync(join(HERE, 'index.css'), 'utf8')

// The Graphs table = the thead whose first two columns are Name | Kind
// (the keys table is Name | Prefix | …), through its own </table>.
const GRAPHS_TABLE_ANCHOR = '<th scope="col">Name</th><th scope="col">Kind</th>'
const tableStart = mainJsx.indexOf(GRAPHS_TABLE_ANCHOR)
const tableEnd = mainJsx.indexOf('</table>', tableStart)
const graphsTable = mainJsx.slice(tableStart, tableEnd)

// GraphBackupCell body = the component definition to the next top-level
// `function` (its own slice, so a claim it makes cannot be satisfied by some
// other component's markup).
const cellStart = mainJsx.indexOf('function GraphBackupCell(')
const cellEnd = mainJsx.indexOf('\nfunction ', cellStart + 1)
const cellBody = mainJsx.slice(cellStart, cellEnd)

test('#2784 tripwire: the anchors resolve to real regions (non-vacuity guard)', () => {
  assert.ok(tableStart !== -1, 'graphs-table thead anchor found')
  assert.ok(graphsTable.length > 0, 'graphs-table slice non-empty')
  assert.ok(/No graphs yet/.test(graphsTable), 'the slice is the GRAPHS table, not another table')
  assert.ok(cellStart !== -1 && cellBody.length > 0, 'GraphBackupCell body slice non-empty')
})

test('#2784 tripwire: the Graphs table declares exactly eight columns, Last backup before Recording before Memory injection before Actions', () => {
  const header = mainJsx.slice(tableStart, mainJsx.indexOf('</thead>', tableStart))
  const ths = header.match(/<th[ >]/g) || []
  assert.equal(ths.length, 8, `expected 8 <th>, got ${ths.length}`)
  assert.match(header, /<th scope="col">Last backup<\/th>/, 'Last backup header present')
  assert.ok(header.indexOf('Last backup') > header.indexOf('Keys'),
    'Last backup sits AFTER Keys — the three e2e locators index the Keys cell positionally (nth(3))')
  // #2650: the per-graph Recording column sits AFTER Last backup, so the
  // positional Keys (nth(3)) and Last-backup locators keep their indices.
  assert.match(header, /<th scope="col">Recording<\/th>/, 'Recording header present (#2650)')
  assert.ok(header.indexOf('Recording') > header.indexOf('Last backup'),
    'Recording sits AFTER Last backup — inserting it earlier would shift the Keys cell the e2e suite indexes at nth(3)')
  // #15816: the per-graph Memory injection column sits AFTER Recording.
  assert.match(header, /<th scope="col">Memory injection<\/th>/, 'Memory injection header present (#15816)')
  assert.ok(header.indexOf('Memory injection') > header.indexOf('Recording'),
    'Memory injection sits AFTER Recording')
  assert.match(header, /<span className="sr-only">Actions<\/span><\/th><\/tr>$/, 'Actions stays last')
  const scoped = header.match(/<th scope="col">/g) || []
  assert.equal(scoped.length, 8, `every Graphs <th> must carry scope="col" (got ${scoped.length})`)
})

test('#2784 tripwire: all four empty-state rows carry colSpan="8" and none is left at 6 or 7', () => {
  const spans8 = graphsTable.match(/colSpan="8"/g) || []
  const spans7 = graphsTable.match(/colSpan="7"/g) || []
  const spans6 = graphsTable.match(/colSpan="6"/g) || []
  assert.equal(spans8.length, 4, `expected 4 colSpan="8" rows (loading/denied/error/empty), got ${spans8.length}`)
  assert.equal(spans7.length, 0, 'no empty-state row may keep the 7-column span (#15816)')
  assert.equal(spans6.length, 0, 'no empty-state row may keep the 6-column span (#2650)')
})

test('#2784 tripwire: the data row renders the cell from the row object (identity join, not an index)', () => {
  assert.match(graphsTable, /<GraphBackupCell g=\{g\} summary=\{graphBackups\} status=\{backupsStatus\} backupsEnabled=\{teamBackupsEnabled\(team\)\} \/>/,
    'the cell is fed the row object g — positionally/index-precomputed wiring would mis-attribute every row')
  // The cell sits between the Keys cell and the actions cell.
  assert.ok(graphsTable.indexOf('GraphBackupCell') < graphsTable.indexOf('graph-actions'),
    'the Last-backup cell precedes the actions cell')
})

test('#3376 tripwire: team eligibility comes from the pure teamBackupsEnabled(), not a tier literal', () => {
  // Gating on `team.tier === 'free'` inline would be the rejected cheap fix (it
  // cannot see a paid team with backups disabled) AND would duplicate the
  // predicate. The cell is fed the derived value from graphs.js.
  assert.match(graphsTable, /backupsEnabled=\{teamBackupsEnabled\(team\)\}/,
    'the eligibility signal is derived once, in the pure module')
  assert.ok(!/team\.tier\s*===?\s*['"]free['"]/.test(graphsTable),
    'no inline tier literal may gate the cell — that is the rejected cheap fix (#3376)')
})

test('#2784 tripwire: the neutral empty copy is produced ONLY by the pure state function', () => {
  // A regression that hard-codes the label into the component would bypass
  // graphBackupCellState's precedence rules (and could emit it during an
  // outage). The component must never contain the literal.
  assert.ok(!/None recorded/.test(cellBody),
    'GraphBackupCell must not hard-code the empty-state copy — it comes from graphBackupCellState')
  assert.match(cellBody, /graphBackupCellState\(g, summary, status, now, backupsEnabled, loadingFloorHit\)/, 'the cell renders the derived state')
  assert.ok(!/stale|Stale|threshold/i.test(cellBody),
    'no client-computed staleness verdict — the authoritative threshold is server-side + internal-auth only')
  assert.ok(!/Not enabled/.test(cellBody),
    'the disabled copy comes from graphBackupCellState, never a hard-coded literal')
})

test('#3376 tripwire: ONE shared now-tick drives every Last-backup cell (no per-row intervals)', () => {
  // #2784 gave each cell its own setInterval(30_000); #3376 replaced that with
  // the module-level useNowTick() store — ONE interval for the whole app, also
  // consumed by MemorySources. A per-row interval must never come back.
  assert.match(cellBody, /useNowTick\(\)/, 'the cell reads the shared clock')
  assert.ok(!/setInterval|clearInterval/.test(cellBody),
    'the cell must not own an interval — N rows must not mean N timers (#3376)')
  // The shared clock itself is one module-level interval with a refcounted
  // subscription (start on first consumer, clear on last).
  assert.match(mainJsx, /const NOW_TICK_MS = 30_000/)
  assert.match(mainJsx, /function subscribeNowTick/)
  assert.match(mainJsx, /clearInterval\(nowTickTimer\)/, 'the shared clock tears down')
  // And the duplicated copy in MemorySources is gone.
  const msStart = mainJsx.indexOf('function MemorySources(')
  const msBody = mainJsx.slice(msStart, mainJsx.indexOf('\nfunction ', msStart + 1))
  assert.match(msBody, /const now = useNowTick\(\)/, 'MemorySources shares the one clock (#3376 item 3)')
  assert.ok(!/setInterval/.test(msBody), 'no second interval in MemorySources')
})

test('#3376 tripwire: the loading state resolves on the shared floor and announces itself', () => {
  // The column's loading window is bounded by the SAME constant the API-Keys
  // BackupsCard uses, so the two backups surfaces cannot disagree (a hung list
  // used to leave the column on `…` forever while the card showed `—`).
  assert.match(cellBody, /useLoadingFloor\(status === 'loading'\)/,
    'the cell uses the shared loading floor')
  assert.match(mainJsx, /const stale = useLoadingFloor\(status === 'loading'\)/,
    'the BackupsCard uses the SAME floor hook — not a second 15s timer')
  assert.match(mainJsx, /function useLoadingFloor\(active, ms = BACKUP_LOADING_FLOOR_MS\)/,
    'one floor implementation, parameterized by the shared constant')
  // The glyph-only labels (`…` / `—`) are aria-hidden and the state's full
  // explanation is repeated in an sr-only span, so assistive tech reads the
  // claim rather than the punctuation.
  assert.match(cellBody, /aria-hidden="true"/, 'the glyph is hidden from AT')
  assert.match(cellBody, /<span className="sr-only">\{state\.title\}<\/span>/,
    'the explanation is announced as text')
})

test('#2784 tripwire: loadBackups retains the payload and the pool is grouped once per payload', () => {
  assert.match(mainJsx, /backups: list \}/, 'the manifest array is retained in backupInfo')
  assert.match(mainJsx, /setBackupInfo\(list\.length[\s\S]{0,120}backups: list \}/, 'retained on the list path')
  assert.match(mainJsx, /backups: \[\] \}/, 'and cleared to an empty array on the empty path')
  assert.match(mainJsx, /const graphBackups = React\.useMemo\(\s*\n\s*\(\) => graphBackupSummary\(backupInfo && backupInfo\.backups\), \[backupInfo\]\)/,
    'grouped via useMemo keyed to backupInfo (O(pool) per payload, not per row)')
  // The retained array must live INSIDE backupInfo so the team-switch/logout
  // wipes clear it — a separate state would leak the previous team's default
  // row (its bucket key is the literal 'default' in every team).
  assert.match(mainJsx, /setBackupInfo\(null\)/,
    'the backupInfo wipe (team switch / logout) still clears the retained array with the rest of the state')
})

test('#2784 tripwire: the Graphs table is wrapped in the mobile scroller', () => {
  assert.match(mainJsx, /<div className="graphs-table-wrap">/, 'wrapper div present')
  assert.match(css, /\.graphs-table-wrap \{ overflow-x: auto; \}/, 'CSS scroller rule')
  assert.match(css, /\.graphs-table-wrap table \{ min-width: 700px; \}/, 'CSS min-width rule')
  const open = mainJsx.indexOf('<div className="graphs-table-wrap">')
  const close = mainJsx.indexOf('</div>', mainJsx.indexOf('</table>', open))
  assert.ok(open !== -1 && close !== -1 && close > open, 'wrapper opens before and closes after the table')
})

test('#2784 tripwire: the cell carries an accessible name (its explanation lives in a tooltip)', () => {
  assert.match(cellBody, /aria-label=\{state\.title\}/,
    'the td must expose the state explanation as an accessible name — a non-focusable title tooltip is unreachable for keyboard/AT users')
  assert.match(cellBody, /title=\{state\.title\}/, 'the hover tooltip stays')
})

test('#2784 tripwire: the built dist bundle ships the CURRENT column copy (build guard)', () => {
  // Structural artifact checks (dist/index.html's entry chunk exists, every
  // referenced asset exists, no orphaned index-*.js) already live in
  // `distBundle.test.js` (#2865) — do not duplicate them here. This case adds
  // only what that guard cannot know: whether the built bundle carries THIS
  // column's current copy. The expected strings come from the live module, so
  // changing a label in source without rebuilding fails here.
  const distDir = join(HERE, '..', 'dist')
  assert.ok(existsSync(join(distDir, 'index.html')),
    'dist/ is a build artifact since #3775 — run `npm run build` before this suite')
  const html = readFileSync(join(distDir, 'index.html'), 'utf8')
  const ref = html.match(/assets\/(index-[A-Za-z0-9_-]+\.js)/)
  assert.ok(ref, 'dist/index.html references an index-*.js bundle')
  const bundle = readFileSync(join(distDir, 'assets', ref[1]), 'utf8')

  const now = Date.now()
  const row = { graph_id: 'g_x', kind: 'custom' }
  const literals = [
    // Labels come from the live module, so a copy change without a rebuild fails.
    graphBackupCellState(row, {}, 'ok', now).label,                                    // 'None recorded'
    graphBackupCellState(row, {}, 'ok', now, false).label,                             // 'Not enabled'
    graphBackupCellState(row, {}, 'loading', now).label,                               // '…'
    graphBackupCellState(row, {}, 'error', now).label,                                 // '—'
    graphBackupCellState(row, graphBackupSummary([{ ...row, created_at: 'garbage' }]), 'ok', now).label,  // 'No timestamp'
    // Titles: only the STATIC fragments ship (a computed title carries
    // interpolated values that never appear in a bundle).
    'Loading backup status…',
    'Backup list unavailable — retry in a moment.',
    "Backups aren't enabled for this Organization.",
    'Last backup: ',
    'No readable backup timestamp for this graph',
  ]
  for (const l of literals) {
    assert.ok(bundle.includes(l),
      `bundle must ship the current copy ${JSON.stringify(l)} — run \`npm run build\``)
  }
  assert.match(bundle, /Last backup/, 'the bundle ships the column header')
  assert.match(bundle, /graph-backup/, 'the bundle ships the cell class')
})
