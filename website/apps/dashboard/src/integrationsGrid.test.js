// integrationsGrid.test.js — #3513: the integration tile inventory and the
// grid's pure presentation rules.
//
// These are the pure halves of the issue's named render tests. The e2e spec
// (`tests/e2e/test_dashboard_onboarding.py`) asserts the RENDERED grid; this
// file asserts the decisions the render is built from, so a broken order or a
// lost state label fails here without a browser.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import {
  CATALOG_ALL, CATALOG_CATEGORIES, CATALOG_NO_MATCHES,
  CATALOG_SEARCH_LABEL, COMING_SOON_DIALOG_TITLE,
  COMING_SOON_VISIBLE_LIMIT,
  DATA_SOURCES_ORDER,
  INTEGRATION_STATE,
  INTEGRATION_TILES,
  catalogAnnouncement,
  catalogCategoriesFor,
  catalogTileMatches,
  comingSoonShowMoreLabel,
  comingSoonTiles,
  filterCatalogTiles,
  orderedTiles,
  shippedTiles,
  tileActionLabel,
  tileAriaLabel,
  visibleComingSoon,
  tileByKey,
  tileMark,
  tileStatus,
} from './integrationsGrid.js'

test('#3513: the inventory declares the three shipped tiles in the pinned ship order', () => {
  assert.deepEqual(shippedTiles().map((t) => t.key), DATA_SOURCES_ORDER)
})

test('#3513: the three shipped tiles are the demand-declared keys (the cross-surface pair)', () => {
  // tortoise/demand.py DEMAND_DECLARED_TILES — the JS half of the assertion;
  // tests/test_integrations_grid_inventory.py asserts the Python half reads
  // these very strings out of this file.
  assert.deepEqual(new Set(DATA_SOURCES_ORDER), new Set(['agent_sessions', 'github_issues', 'github_documents']))
})

test('#3513: every tile key is a valid demand key (lowercase, no leading dash)', () => {
  for (const tile of INTEGRATION_TILES) {
    assert.match(tile.key, /^[a-z0-9][a-z0-9_.-]*$/, `${tile.key} must satisfy the demand record's key charset`)
  }
})

test('#3513: orderedTiles honours the explicit order prop — not the array literal', () => {
  const reversed = [...DATA_SOURCES_ORDER].reverse()
  assert.deepEqual(orderedTiles(reversed).slice(0, 3).map((t) => t.key), reversed)
})

test('#3513: an incomplete order prop degrades to a superset — never a hidden tile', () => {
  const keys = orderedTiles(['github_documents']).map((t) => t.key)
  assert.equal(keys[0], 'github_documents')
  for (const key of DATA_SOURCES_ORDER) assert.ok(keys.includes(key), `${key} must still render`)
})

test('#3513: coming-soon tiles always sit AFTER every shipped tile in the same grid', () => {
  const keys = orderedTiles(DATA_SOURCES_ORDER).map((t) => t.key)
  const lastShipped = Math.max(...DATA_SOURCES_ORDER.map((k) => keys.indexOf(k)))
  const firstComingSoon = keys.findIndex((k) => (tileByKey(k) || {}).state === INTEGRATION_STATE.COMING_SOON)
  assert.ok(firstComingSoon > lastShipped, 'coming-soon group must be lower in the same grid')
})

test('#3513: the coming-soon group is bounded — at most six visible, the rest behind Show more', () => {
  const all = comingSoonTiles()
  const { shown, hidden, overBound } = visibleComingSoon({ expanded: false })
  assert.equal(shown.length, Math.min(all.length, COMING_SOON_VISIBLE_LIMIT))
  assert.equal(shown.length + hidden, all.length)
  assert.equal(overBound, all.length > COMING_SOON_VISIBLE_LIMIT)
})

test('#3513: expanded shows every coming-soon tile (control only when over bound)', () => {
  const all = comingSoonTiles()
  const { shown, hidden, overBound } = visibleComingSoon({ expanded: true })
  assert.equal(shown.length, all.length)
  assert.equal(hidden, 0)
  // `overBound` reports whether the group EXCEEDS the bound, independent of
  // `expanded` — at 7+ coming-soon tiles the control is the "Show fewer"
  // toggle, and an under-bound group (probe limit) still has no control.
  assert.equal(overBound, all.length > COMING_SOON_VISIBLE_LIMIT)
  const whole = visibleComingSoon({ expanded: true, limit: all.length + 1 })
  assert.equal(whole.shown.length, all.length)
  assert.equal(whole.overBound, false, 'an under-bound expanded group needs no control')
})

test('#3513: the bound is a real cut — visibleComingSoon slices an over-limit group', () => {
  // The live inventory sits around the bound, so assert the cut mechanism with
  // an explicit over-limit `limit` (review P2: the old
  // test built a local `seven` array and sliced it by hand — it never called
  // visibleComingSoon, so a mutation that ignored `limit` for the slice stayed
  // green and the "Show more" mechanism was unit-uncovered).
  const all = comingSoonTiles()
  const limit = 1
  assert.ok(all.length > limit, 'fixture premise: the live group exceeds the probe limit')
  const cut = visibleComingSoon({ expanded: false, limit })
  assert.equal(cut.shown.length, limit, 'the collapsed group IS cut to `limit`')
  assert.equal(cut.hidden, all.length - limit, 'the remainder is reported as hidden')
  assert.equal(cut.overBound, true, 'an over-limit group needs the Show more control')
  // the label names the count the control would reveal
  assert.equal(comingSoonShowMoreLabel({ expanded: false, hidden: cut.hidden }), `Show ${cut.hidden} more`)
  assert.equal(comingSoonShowMoreLabel({ expanded: true, hidden: 0 }), 'Show fewer')
  // and a group UNDER the bound is not cut — overBound stays false
  const whole = visibleComingSoon({ expanded: false, limit: all.length + 1 })
  assert.equal(whole.shown.length, all.length, 'an under-bound group shows every tile')
  assert.equal(whole.hidden, 0)
  assert.equal(whole.overBound, false, 'an under-bound group needs no control')
})

test('#3513: a shipped tile reports on/off from its own source flag', () => {
  const sessions = tileByKey('agent_sessions')
  assert.equal(tileStatus(sessions, { sessionsOn: true }), 'on')
  assert.equal(tileStatus(sessions, { sessionsOn: false }), 'off')
  assert.equal(tileActionLabel(sessions, { sessionsOn: true }), 'Manage')
})

test('#3513: a GitHub tile is "setup" while the OAuth connection is absent — never a false on', () => {
  const issues = tileByKey('github_issues')
  assert.equal(tileStatus(issues, { githubConnected: false, issuesOn: true }), 'setup')
  assert.equal(tileActionLabel(issues, { githubConnected: false, issuesOn: true }), 'Set up')
  assert.equal(tileStatus(issues, { githubConnected: true, issuesOn: false }), 'off')
  assert.equal(tileStatus(issues, { githubConnected: true, issuesOn: true }), 'on')
})

test('#3513: GitHub issues and documents are independent tiles with independent state', () => {
  const inputs = { githubConnected: true, issuesOn: true, docsOn: false }
  assert.equal(tileStatus(tileByKey('github_issues'), inputs), 'on')
  assert.equal(tileStatus(tileByKey('github_documents'), inputs), 'off')
})

test('#3513/#15900: an unbuilt tile is "coming-soon" with one-click interest labels — never disabled', () => {
  const slack = tileByKey('slack')
  assert.equal(tileStatus(slack, {}), 'coming-soon')
  assert.equal(tileActionLabel(slack, {}), 'Show interest')
  assert.equal(slack.state, INTEGRATION_STATE.COMING_SOON)
  assert.equal(tileActionLabel(slack, { interestStates: { slack: 'recorded' } }), 'Interest recorded')
  assert.equal(tileActionLabel(slack, { interestStates: { slack: 'unconfirmed' } }), 'Interest unconfirmed')
  assert.equal(tileActionLabel(slack, { interestStates: { slack: 'forbidden' } }), 'View details')
  assert.equal(COMING_SOON_DIALOG_TITLE, 'Coming soon')
})

test('#3513/#15900: the aria-label names the integration AND its one-click state', () => {
  assert.equal(tileAriaLabel(tileByKey('github_documents'), { githubConnected: false }), 'GitHub Docs — not connected')
  assert.equal(tileAriaLabel(tileByKey('slack'), {}), 'Slack — Show interest')
  assert.equal(tileAriaLabel(tileByKey('slack'), { interestStates: { slack: 'recorded' } }), 'Slack — Interest recorded')
  assert.equal(tileAriaLabel(tileByKey('agent_sessions'), { sessionsOn: true }), 'Agent session recording — on')
})

test('#16013: GitHub Issues and GitHub Docs tiles carry tooltips naming what Tortoise ingests', () => {
  const issues = tileByKey('github_issues')
  const docs = tileByKey('github_documents')
  assert.equal(issues.name, 'GitHub Issues')
  assert.equal(docs.name, 'GitHub Docs')
  // The tooltip has to NAME what gets ingested — that is the question the owner
  // decision exists to answer. Assert the payload per tile, not just its presence
  // and not its typography (the earlier cut pinned the absence of em dashes,
  // which is a style rule enforced by the humanizer pass, not a product
  // behaviour: it reddened on an unrelated range like "2020—2024" while a tooltip
  // explaining the WRONG thing stayed green). Swapping the two tooltips is the
  // plausible mistake here, so each tile must NOT describe the other's payload.
  assert.match(issues.tooltip, /pull requests/i, 'GitHub Issues tooltip names pull requests')
  assert.match(issues.tooltip, /status history/i, 'GitHub Issues tooltip names status history')
  assert.doesNotMatch(issues.tooltip, /docs\//i, 'GitHub Issues tooltip does not describe docs ingestion')
  assert.match(docs.tooltip, /docs\//i, 'GitHub Docs tooltip names the docs/ folder')
  assert.match(docs.tooltip, /markdown/i, 'GitHub Docs tooltip names the file type it syncs')
  assert.doesNotMatch(docs.tooltip, /pull requests/i, 'GitHub Docs tooltip does not describe issue ingestion')
})

// #14907: the real brand marks landed (the monogram-only rationale is
// OVERRIDDEN — the owner directed real marks). Every tile that HAS a mark
// renders it; the one tile with no third-party brand (`agent_sessions` is
// Tortoise's own recorder) keeps its letter, and a tile with no `logo` can still
// never produce a broken <img>.
test('#14907: tiles render their vendored brand mark, and a logo-less tile falls back to its letter', () => {
  const slack = tileMark(tileByKey('slack'))
  assert.deepEqual(slack, { kind: 'logo', src: '/marks/slack.svg' })
  for (const tile of INTEGRATION_TILES) {
    const m = tileMark(tile)
    if (tile.logo) {
      assert.equal(m.kind, 'logo', `${tile.key} declares a logo and must render it`)
      assert.equal(m.src, tile.logo)
    } else {
      assert.equal(m.kind, 'monogram', `${tile.key} has no logo asset; it must render a monogram`)
      assert.ok(m.text.length >= 1)
    }
  }
  // The marks are LOCAL files (vendored under public/marks/), never a hotlinked
  // CDN URL: a tile must not break on someone else's outage, nor send the user's
  // browser to a third party for opening Settings.
  for (const tile of INTEGRATION_TILES) {
    if (tile.logo) assert.match(tile.logo, /^\/marks\/[a-z]+\.svg$/, `${tile.key}: vendored mark expected`)
  }
  // Only the recorder is logo-less — a new logo-less tile is a deliberate choice,
  // so it must be added here rather than appearing silently.
  assert.deepEqual(INTEGRATION_TILES.filter((t) => !t.logo).map((t) => t.key), ['agent_sessions'])
})

test('#14907: the three added integrations are present as coming-soon tiles', () => {
  for (const key of ['asana', 'google_drive', 'notion']) {
    const tile = tileByKey(key)
    assert.ok(tile, `${key} must be a declared tile`)
    assert.equal(tile.state, INTEGRATION_STATE.COMING_SOON)
    assert.equal(tileActionLabel(tile, {}), 'Show interest')
    assert.ok(tile.logo, `${key} must carry a vendored brand mark`)
  }
})

test('#14907: the wizard mount excludes the recording tile; Settings keeps it', () => {
  const all = orderedTiles(DATA_SOURCES_ORDER).map((t) => t.key)
  assert.ok(all.includes('agent_sessions'), 'the declaration still carries the recording tile')
  const wizard = orderedTiles(DATA_SOURCES_ORDER, { exclude: ['agent_sessions'] }).map((t) => t.key)
  assert.ok(!wizard.includes('agent_sessions'), 'the wizard mount must not show it')
  // it is an EXCLUSION, not a removal: every other tile survives on both mounts
  assert.deepEqual(wizard, all.filter((k) => k !== 'agent_sessions'))
})

test('#14918 review: `exclude` reaches the coming-soon arm too, not just the shipped one', () => {
  // The mechanism is advertised as ONE general exclusion (a per-call argument
  // rather than a second tile list), so a key it cannot exclude is a silent
  // no-op — measured at `05688c9b38`: excluding `slack` and `notion` (both
  // coming-soon) removed neither, while `agent_sessions` (shipped) went.
  const all = orderedTiles(DATA_SOURCES_ORDER).map((t) => t.key)
  const comingSoonKey = INTEGRATION_TILES.find((t) => t.state === INTEGRATION_STATE.COMING_SOON).key
  assert.ok(all.includes(comingSoonKey), 'the fixture assumption: that tile is on the grid')
  const excluded = orderedTiles(DATA_SOURCES_ORDER,
    { exclude: ['agent_sessions', comingSoonKey] }).map((t) => t.key)
  assert.ok(!excluded.includes(comingSoonKey),
    '`exclude` must remove a coming-soon tile as readily as a shipped one')
  assert.ok(!excluded.includes('agent_sessions'), 'and the shipped case still works')
  assert.deepEqual(excluded, all.filter((k) => k !== 'agent_sessions' && k !== comingSoonKey),
    'exclusion removes exactly the named keys and nothing else')
})

// ⛔ #14918 review cycle 4. The pin above is a HELPER-level pin, and this file's
// own cycle-2 note records that class of pin as insufficient: `orderedTiles`
// returns a coming-soon arm that the wizard mount DISCARDS (`.filter(SHIPPED)`),
// building the rendered coming-soon group from `visibleComingSoon` instead. So
// threading `exclude` through `orderedTiles` alone excluded nothing a user can
// see — measured: with `exclude: ['agent_sessions','notion']` the rendered grid
// still carried `notion`. Both the helper's visible group AND the call site are
// pinned here, because either one alone was green while the product was wrong.
test('#14918 review: `exclude` reaches the group the mount actually renders', () => {
  const all = visibleComingSoon({ expanded: true }).shown.map((t) => t.key)
  const comingSoonKey = all[0]
  assert.ok(comingSoonKey, 'the fixture assumption: at least one coming-soon tile exists')
  const shown = visibleComingSoon({ expanded: true, exclude: [comingSoonKey] }).shown.map((t) => t.key)
  assert.ok(!shown.includes(comingSoonKey),
    'visibleComingSoon must honour `exclude` — it is what the grid renders')
  assert.deepEqual(shown, all.filter((k) => k !== comingSoonKey))

  const src = readFileSync(join(dirname(fileURLToPath(import.meta.url)), 'main.jsx'), 'utf8')

  // …and the CALL SITE must actually pass it, with the same list the shipped
  // arm gets (a helper that honours `exclude` is dead if nothing supplies one).
  // ⛔ AND the list must be DECLARED FIRST: this file parses `main.jsx` as text,
  // so a `const` read above its own declaration is invisible to every unit test
  // here — that exact temporal dead zone shipped once (measured: 14 browser e2e
  // failures, 0 unit failures) and had to be caught by a browser. Order is
  // asserted here because the class of defect is "parses fine, throws at run".
  assert.ok(src.indexOf("const gridExclude =") < src.indexOf('orderedTiles(order, { exclude: gridExclude })'),
    'the exclusion list must be declared before the shipped arm reads it (TDZ at run time)')
  assert.ok(src.indexOf("const gridExclude =") < src.indexOf('visibleComingSoon({ expanded: comingSoonExpanded, exclude: gridExclude })'),
    'and before the coming-soon arm reads it')
  assert.match(src, /visibleComingSoon\(\{ expanded: comingSoonExpanded, exclude: gridExclude \}\)/,
    'the wizard/Settings grid must hand the coming-soon group the same exclusion')
  assert.match(src, /orderedTiles\(order, \{ exclude: gridExclude \}\)/,
    'and the shipped arm must read the SAME list — two lists would drift')
})

test('#3513: tileMark prefers a real logo once a brand kit is added', () => {
  const mark = tileMark({ key: 'slack', name: 'Slack', mark: 'S', logo: '/logos/slack.svg' })
  assert.deepEqual(mark, { kind: 'logo', src: '/logos/slack.svg' })
})

test('#14918 c11: no tile carries a dead `description` — the field has no reader', () => {
  // ⛔ #14907 removed the tile subtitle. The field then survived on a comment in
  // main.jsx claiming "the coming-soon dialog and the demand record read it" —
  // and NEITHER did: the dialog renders `comingSoonTile.name` +
  // `COMING_SOON_DIALOG_BODY`, and `demandPayload` sends
  // `{integration_key, action, surface}`. Dead data a comment calls live is how
  // a field gets "restored"; this pin is why it cannot be, and it is
  // falsifiable — re-adding `description:` to any tile reddens it.
  for (const t of INTEGRATION_TILES) {
    assert.equal(Object.hasOwn(t, 'description'), false,
      `tile "${t.key}" carries a description that nothing renders — see #14918 review cycle 11`)
  }
  const gridSrc = readFileSync(join(dirname(fileURLToPath(import.meta.url)), 'integrationsGrid.js'), 'utf8')
  assert.doesNotMatch(gridSrc, /^\s+description:\s/m,
    'no tile may re-add a description field: its only reader would be a comment')
})


test('#15900: catalog search and categories filter the coming-soon group only', () => {
  const pool = visibleComingSoon({ expanded: true }).shown
  assert.ok(filterCatalogTiles(pool, { query: '  SLACK ' }).some((t) => t.key === 'slack'))
  assert.ok(filterCatalogTiles(pool, { query: 'google' }).some((t) => t.key === 'google_drive'))
  assert.deepEqual(
    filterCatalogTiles(pool, { category: 'analytics-bi' }).map((t) => t.key),
    ['supabase_org'],
  )
  const categories = catalogCategoriesFor(pool)
  assert.deepEqual(categories.map((c) => c.id), CATALOG_CATEGORIES.map((c) => c.id))
  assert.equal(catalogAnnouncement({ query: '', category: CATALOG_ALL, shown: pool.length }), '')
  assert.equal(catalogAnnouncement({ query: 'zzz', category: CATALOG_ALL, shown: 0 }), CATALOG_NO_MATCHES)
  assert.equal(catalogAnnouncement({ query: 'slack', category: CATALOG_ALL, shown: 1 }), '1 integration matches.')
  assert.equal(catalogTileMatches(tileByKey('slack'), CATALOG_SEARCH_LABEL.slice(0, 0)), true)
})
