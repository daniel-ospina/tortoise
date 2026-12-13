// integrationsGrid.js — #3513 (epic #1714, R1/R6): the integration tile
// inventory and the grid's pure presentation rules.
//
// WHY THIS MODULE EXISTS. The epic's R1 pins the Data-sources screen to the
// STANDARD INTEGRATIONS PATTERN — a grid of tiles, each a logo/monogram slot +
// name + state, the whole tile a button, unbuilt tiles
// lower in the SAME grid at full contrast with a "Coming soon" badge and still
// clickable (the click IS the demand signal). The pattern did NOT exist in this
// repo (verified 2026-09-15): `website/apps/dashboard/src/` had no grid, no
// tile component and no logo assets. The reusable primitives that DID exist are
// the `.plans-grid` skeleton (index.css) and the `.harness-surfaces` /
// `.harness-surface` button-tile interaction (index.css) — this grid is built
// from those two.
//
// ONE DECLARATION, ASSERTED ACROSS SURFACES. The tile keys are the canonical
// integration keys: the same keys the #3514 demand record validates against
// (`tortoise/demand.py::demand_tile_inventory()` — `DEMAND_DECLARED_TILES` plus
// every `config/connector_manifest.yaml` connector) and that #3540's tool
// surface is parameterized by. A tile that is not in that inventory would record
// nothing — the silent-drop shape the cross-surface assertion exists to catch
// (`tests/test_integrations_grid_inventory.py` reads THIS file and asserts both
// directions).
//
// Pure (no React, no DOM, no imports), so it is `node --test`-unit-tested
// without a bundler (the wizardFlow.js / memorySourcesStatus.js pattern).

// The demand key vocabulary. Keys must match `tortoise/demand.py`'s
// `_KEY_RE` (`^[a-z0-9][a-z0-9_.-]*$`) so a tile key is always an acceptable
// click-record key.
export const INTEGRATION_STATE = Object.freeze({
  SHIPPED: 'shipped',
  COMING_SOON: 'coming-soon',
})

// The pinned ship order (epic R1): agent session recording → GitHub issues →
// GitHub documents. The wizard passes this order to the component EXPLICITLY
// (the `order` prop) so the render never relies on this array literal's
// incidental order — a render-order assertion is part of the issue's named
// tests, and an implicit order could not be asserted against.
export const DATA_SOURCES_ORDER = Object.freeze([
  'agent_sessions',
  'github_issues',
  'github_documents',
])

// The bound: at most six coming-soon tiles are in the first paint; the
// remainder sit behind an explicit "Show more". The bound keeps the screen's
// total choice count within the issue's ≤10 (3 shipped + 6 visible + the
// hidden remainder would exceed it only if the inventory grew — the bound is
// enforced by `visibleComingSoon`, never by trimming the inventory).
export const COMING_SOON_VISIBLE_LIMIT = 6

// The single inventory declaration. `logo` is the tile's brand mark, vendored
// as a local file under `public/marks/` (sourced from simple-icons, which ships
// the marks as monochrome 24×24 SVGs) — never a hotlinked CDN URL, so the tile
// cannot break on someone else's outage and no user's browser is sent to a
// third party by opening Settings.
//
// ⛔ #14907 OVERRIDES the monogram-only rationale that used to sit here
// ("third-party marks … requested from the partner's brand kit before use").
// The owner directed real marks: a grid of single letters is indistinguishable
// from a placeholder, and every one of these integrations is named in text
// beside its mark anyway (nominative use).
//
// `mark` stays as the FALLBACK: a tile with no `logo` renders it, never a broken
// image. `agent_sessions` has no third-party brand (it is Tortoise's own
// recorder), so it keeps its letter — reported rather than invented.
//
// `source` links a shipped tile to its MemorySources row body (the sibling
// detail panel). Coming-soon tiles have no source and open no panel — their
// activation is the demand signal (#3514).
//
// ⛔ #14918 review cycle 11: there is NO `description` field. #14907 removed the
// tile subtitle (it restated the name, doubled every tile's height, and the
// state badge carries the only thing a user acts on), and the field then
// survived only on a comment claiming two readers that never existed — the
// coming-soon dialog renders `name` + `COMING_SOON_DIALOG_BODY`, and
// `demandPayload` sends `{integration_key, action, surface}`. Dead data that a
// prose note calls live is how a field gets "restored" later; it is deleted.
export const INTEGRATION_TILES = Object.freeze([
  {
    key: 'agent_sessions',
    name: 'Agent session recording',
    state: INTEGRATION_STATE.SHIPPED,
    source: 'sessions',
    mark: 'S',
    // No brand mark: this is Tortoise's own recorder, not a third-party
    // integration. A vendor mark would be a lie; the letter is honest.
  },
  {
    key: 'github_issues',
    name: 'GitHub Issues',
    tooltip: 'Syncs GitHub issues, pull requests, and status history from your repositories.',
    state: INTEGRATION_STATE.SHIPPED,
    source: 'issues',
    logo: '/marks/github.svg',
    mark: 'Gi',
  },
  {
    key: 'github_documents',
    name: 'GitHub Docs',
    tooltip: 'Syncs markdown files from the docs/ folder in your repositories.',
    state: INTEGRATION_STATE.SHIPPED,
    source: 'docs',
    logo: '/marks/github.svg',
    mark: 'Gd',
  },
  // Coming-soon: every remaining key of the demand inventory that has no
  // shipped, user-facing setup path in this product. `supabase_org` has no
  // dashboard source path AND no backend module — since #15910 it is kept in
  // `config/connector_manifest.yaml` as an INACTIVE entry precisely so this
  // tile stays registered (`tortoise.demand.demand_tile_inventory()` reads that
  // file's keys), and its replacement feeds are the control-plane
  // `supabase_app` / `supabase_waitlist` rows. The tile states what the product
  // offers, not what a backend module happens to be loaded.
  {
    key: 'supabase_org',
    name: 'Supabase',
    state: INTEGRATION_STATE.COMING_SOON,
    logo: '/marks/supabase.svg',
    mark: 'S',
  },
  {
    key: 'slack',
    name: 'Slack',
    state: INTEGRATION_STATE.COMING_SOON,
    logo: '/marks/slack.svg',
    mark: 'Sl',
  },
  {
    key: 'linear',
    name: 'Linear',
    state: INTEGRATION_STATE.COMING_SOON,
    logo: '/marks/linear.svg',
    mark: 'Li',
  },
  // #14907: three keys the grid was missing. Each is registered in
  // config/connector_manifest.yaml as an INACTIVE connector, which is what makes
  // "Register interest" record instead of being silently dropped
  // (tortoise/demand.py's inventory) — the manifest entry is the declaration,
  // the tile is the presentation.
  {
    key: 'asana',
    name: 'Asana',
    state: INTEGRATION_STATE.COMING_SOON,
    logo: '/marks/asana.svg',
    mark: 'A',
  },
  {
    key: 'google_drive',
    name: 'Google Drive',
    state: INTEGRATION_STATE.COMING_SOON,
    logo: '/marks/googledrive.svg',
    mark: 'Gd',
  },
  {
    key: 'notion',
    name: 'Notion',
    state: INTEGRATION_STATE.COMING_SOON,
    logo: '/marks/notion.svg',
    mark: 'N',
  },
])

// Connector-level demand keys that the grid presents as TILES under a
// different (finer) key. `github` is one connector in the manifest and one
// OAuth connect; the epic pins it as TWO tiles whose state is independent
// (issues / documents), so the cross-surface assertion maps it rather than
// re-declaring it.
export const CONNECTOR_KEY_TO_TILES = Object.freeze({
  github: Object.freeze(['github_issues', 'github_documents']),
})

const BY_KEY = new Map(INTEGRATION_TILES.map((t) => [t.key, t]))

export function tileByKey(key) {
  return BY_KEY.get(key) || null
}

export function shippedTiles() {
  return INTEGRATION_TILES.filter((t) => t.state === INTEGRATION_STATE.SHIPPED)
}

export function comingSoonTiles() {
  return INTEGRATION_TILES.filter((t) => t.state === INTEGRATION_STATE.COMING_SOON)
}

// The grid's render order. `order` is the explicit list of SHIPPED tile keys
// the caller requires (the wizard passes DATA_SOURCES_ORDER); any shipped tile
// the caller omitted is appended in its declared order rather than dropped, so
// an incomplete `order` degrades to a superset, never to a hidden tile. The
// coming-soon group always follows the shipped group (pinned: lower in the
// SAME grid).
//
// ⛔ #14907 OVERRIDES the "never hide a shipped tile" contract FOR THE WIZARD
// MOUNT ONLY (`exclude`): the onboarding wizard's Additional-data-sources step
// must not show `agent_sessions` any more, because recording is decided one page
// earlier, on the harness step — showing it in both places is the second, dead
// harness list this issue exists to delete. The tile STAYS for the Settings
// mount (where it is the only way to change recording) and for the
// cross-surface demand-inventory assertion, which reads the declaration, not a
// render. `exclude` is a per-call argument rather than a second tile list
// precisely so there is still ONE declaration.
export function orderedTiles(order = [], { exclude = [] } = {}) {
  const wanted = Array.isArray(order) ? order : []
  const skip = new Set(Array.isArray(exclude) ? exclude : [])
  const shipped = shippedTiles().filter((t) => !skip.has(t.key))
  const head = []
  for (const key of wanted) {
    const tile = shipped.find((t) => t.key === key)
    if (tile && !head.includes(tile)) head.push(tile)
  }
  const tail = shipped.filter((t) => !head.includes(t))
  // ⛔ review cycle 3: `exclude` filtered the SHIPPED arm only, so it was a
  // silent no-op for every coming-soon key — a mechanism advertised as the one
  // general exclusion ("a per-call argument rather than a second tile list")
  // that did nothing on half the grid. The same `skip` now applies to both arms.
  const comingSoon = comingSoonTiles().filter((t) => !skip.has(t.key))
  return [...head, ...tail, ...comingSoon]
}

// The coming-soon group's visible slice. Collapsed (the default) it shows at
// most `limit`; expanded it shows all. Returns the slice plus whether a "Show
// more" control is needed at all — a control that reveals nothing must never
// render (an inert control is worse than an absent one).
export function visibleComingSoon({ expanded = false, limit = COMING_SOON_VISIBLE_LIMIT,
  exclude = [] } = {}) {
  // ⛔ review cycle 4: this group is what the wizard mount ACTUALLY renders, and
  // it took no `exclude` — so threading the list through `orderedTiles`, whose
  // coming-soon arm the page discards, excluded nothing visible. Both groups
  // now read the same per-call exclusion.
  const skip = new Set(Array.isArray(exclude) ? exclude : [])
  const all = comingSoonTiles().filter((t) => !skip.has(t.key))
  const shown = expanded ? all : all.slice(0, Math.max(0, limit))
  return { shown, hidden: all.length - shown.length, overBound: all.length > Math.max(0, limit) }
}

export function comingSoonShowMoreLabel({ expanded = false, hidden = 0 } = {}) {
  return expanded ? 'Show fewer' : `Show ${hidden} more`
}

// Per-tile state. `inputs` are the four server facts the grid already reads
// (the same projection MemorySources toggles): a GitHub tile is 'setup' only
// while the OAuth connection is absent — an enabled-but-unconnected source is
// still a set-up action, never a false "on".
export function tileStatus(tile, inputs = {}) {
  if (!tile || tile.state === INTEGRATION_STATE.COMING_SOON) return 'coming-soon'
  const { sessionsOn = false, issuesOn = false, docsOn = false, githubConnected = false } = inputs
  if (tile.key === 'agent_sessions') return sessionsOn ? 'on' : 'off'
  if (tile.key === 'github_issues') return !githubConnected ? 'setup' : (issuesOn ? 'on' : 'off')
  if (tile.key === 'github_documents') return !githubConnected ? 'setup' : (docsOn ? 'on' : 'off')
  return 'off'
}

const STATUS_ACTION = Object.freeze({
  on: 'Manage',
  off: 'Manage',
  setup: 'Set up',
  'coming-soon': 'Register interest',
})

const STATUS_WORD = Object.freeze({
  on: 'on',
  off: 'off',
  setup: 'not connected',
  'coming-soon': 'coming soon',
})

// The action label the tile button carries ("Set up" / "Manage" / "Register
// interest"). The researched pattern varies the tile's LABEL by state; the
// label is what makes an unbuilt tile read as an invitation rather than as a
// disabled control.
export function tileActionLabel(tile, inputs) {
  return STATUS_ACTION[tileStatus(tile, inputs)] || 'Manage'
}

export function tileStatusWord(tile, inputs) {
  return STATUS_WORD[tileStatus(tile, inputs)] || ''
}

// The state-bearing aria-label: the integration AND its state, so a screen
// reader user hears "GitHub documents — coming soon" rather than an
// unlabelled name. Never icon-only.
export function tileAriaLabel(tile, inputs) {
  if (!tile) return ''
  return `${tile.name} — ${tileStatusWord(tile, inputs)}`
}

// The logo slot's content. A tile that declares `logo` renders the vendored
// brand mark shipped under `public/marks/`; every other tile renders its
// monogram. The monogram is the FALLBACK here, not the normal path —
// `agent_sessions` is the one tile with no brand mark (it declares `mark`,
// never `logo`), and the fallback can never produce a broken <img> for a tile
// that names no asset.
export function tileMark(tile) {
  if (!tile) return { kind: 'monogram', text: '?' }
  if (tile.logo) return { kind: 'logo', src: tile.logo }
  const text = String(tile.mark || tile.name || '?').trim().charAt(0).toUpperCase() || '?'
  return { kind: 'monogram', text }
}

// The coming-soon dialog's copy. The dialog names no date (a launch date is a
// claim we cannot keep). The body states the PRIORITISATION policy and does not
// assert that this click has already been recorded — the copy is shared by every
// state, so it must be honest BEFORE the POST resolves. The record itself is the
// dialog's primary (`POST /v1/data-sources/demand`, #3514): its outcome is
// rendered inline from the pinned post-action states, and only the `recorded`
// state says the interest is saved; the failure state says this request was not
// CONFIRMED and never that nothing was saved (#8975) — the in-flight claim arm
// answers 503 while a peer's write may be landing.
export const COMING_SOON_DIALOG_TITLE = 'Not available yet'
export const COMING_SOON_DIALOG_BODY =
  "This integration isn't built yet. Interest from tiles like this is how we prioritise what to build next — we can't name a date for it."
export const COMING_SOON_DIALOG_FOOTNOTE = 'Nothing is installed or connected.'
