// #2116 (C7): Graphs-tab derivations — pure (no React), node --test
// unit-tested (overview.js / setupGuide.js pattern). main.jsx has no
// component harness; every decision the Graphs UI makes that can be
// expressed as a pure function lives HERE so it is testable.
//
// Contract notes (server, verified on 0fa70742):
// - GET /v1/graphs rows: {graph_id, stable_id, name, kind: 'default'|'custom',
//   status, key_count, recording}. `stable_id` is the row's canonical id
//   (a hosted promoted default row keeps graph_id 'default' and puts its
//   real g_… id here) — #17260 deep links carry it in `?graph=`. The DEFAULT graph is the team's
//   original namespace — it has NO per-graph keys: `_ensure_graph_exists`
//   hard-404s default-kind nodes ("there is no per-graph key for the
//   default graph") and its keys are the TEAM-WIDE rows (graph_id NULL,
//   managed on the API Keys tab). So the [Keys] panel applies to CUSTOM
//   graphs only — mirror the [Delete] lock on kind==='default' rows.
//   #2306: the default row's key_count is 0 in BOTH lanes (the server
//   short-circuits default-kind rows before any lane count — the supabase
//   FK makes a bound-default row structurally impossible and the registry
//   lane must not count legacy bound-default APIKey nodes against the
//   default node's real gid). The Graphs tab therefore SUPPRESSES the
//   numeric cell on default rows and points at the API Keys tab instead of
//   showing a number it cannot act on (canManageGraphKeys is kind-gated).
//   Legacy bound-default keys (registry pre-guard mints / raw writes) stay
//   listable + revocable on the API Keys tab's unfiltered list.
// - POST /v1/team/keys {graph_id, scopes, name?} session mint: owner-class
//   scoped mint for an EXISTING custom graph; per-graph keys require >=1
//   explicit scope (422 otherwise); unknown/default graph 404s. Dashboard
//   sends the data-plane pair ['graphs:read','graphs:write'].
// - GET /v1/team/keys?graph_id=… server-side filter (per-graph panel).
// - DELETE /v1/graphs/{graph_id}: the default graph 403s (delete locked);
//   tier caps (product/pricing.json): free=1 / solo=2 / pro+team null (∞)
//   with the 402 tier gate on free/anon only — solo CAN create up to its
//   409 quota, so only free/anon show the locked create.

// #2784: reuse the existing relative-time formatter (memorySourcesStatus,
// the #1894 helper) rather than adding a second one. Returns null for a
// missing/unparseable input; ≥24h it degrades to a locale date.
import { formatRelativeTime } from './memorySourcesStatus.js'

export const GRAPH_KEY_SCOPES = Object.freeze(['graphs:read', 'graphs:write'])

// Tier gate (indicator 5): only tiers the server 402-blocks on graph
// create (free + anon — _GRAPH_TIER_BLOCKED) show the 🔒 locked create +
// upgrade CTA. Solo has max_graphs=2 (pricing.json) and is NOT
// tier-blocked — its create form stays until the 409 quota gate fires.
export const LIMITED_TIERS = Object.freeze(['free', 'anon'])

// #3376 (2): the shared LOADING FLOOR for every backups surface. A hung
// `/v1/backups` must not render an eternal skeleton/`…` — past this window
// the UI resolves to the honest unavailable state. ONE constant so the
// Graphs Last-backup column and the API-Keys BackupsCard can never resolve
// on different clocks (the pre-#3376 disagreement: card `—` at 15s while the
// column stayed `…` indefinitely).
export const BACKUP_LOADING_FLOOR_MS = 15_000

export function tierCreateLocked(tier) {
  return LIMITED_TIERS.includes(tier)
}

// The DEFAULT graph can never be deleted (the org's only undeletable row —
// server 403s it as a code guard). Custom rows carry the [Delete] action.
// #2701: the row's 🗑 renders DISABLED on non-deletable rows (the reason in
// the title) instead of hiding — the lock is discoverable, never a dead end.
// (Server enforces the same: 403 on the default graph — the UI lock mirrors,
// never precedes, the API.)
export function graphCanDelete(g) {
  if (!g) return false
  return g.kind !== 'default'
}

export function isDefaultGraph(g) {
  return !!(g && g.kind === 'default')
}

// ── #2650: per-graph session-recording override (C6 #2115 / #2302) ─────────
//
// GET /v1/graphs rows carry `recording: true | false | null`:
//   true  → this graph records even when the team default is off
//   false → this graph never records
//   null  → no override — inherit the team default
//     (onboarding_state.session_recording, the #1927 flag)
// The write surface is PATCH /v1/graphs/{graph_id} with the strict body
// `{recording: true|false|null}` (team:manage key or owner/admin session),
// and `tortoise_graph_set_recording` is its MCP twin (both share
// `_apply_graph_recording_override`). A null/absent field on an older row
// payload reads as 'inherit' — never as a fabricated 'off'.
//
// The state vocabulary is deliberately three-valued and lives HERE (pure,
// node --test-covered) so the label, the select value and the PATCH body can
// never drift into a two-state reading that loses the inherit case.
export const GRAPH_RECORDING_STATES = Object.freeze(['inherit', 'on', 'off'])

export function graphRecordingState(g) {
  if (!g) return 'inherit'
  if (g.recording === true) return 'on'
  if (g.recording === false) return 'off'
  return 'inherit'
}

// The human label for the read-only (non-owner/admin) cell. 'Inherit' states
// the absence of an override; it never claims the team flag is on or off.
export function graphRecordingLabel(g) {
  switch (graphRecordingState(g)) {
    case 'on': return 'On'
    case 'off': return 'Off'
    default: return 'Inherit'
  }
}

// Select value → PATCH body. `null` is the override-CLEAR (inherit) value;
// the server's strict-bool validator accepts exactly true/false/null.
export function graphRecordingBody(state) {
  if (state === 'on') return { recording: true }
  if (state === 'off') return { recording: false }
  return { recording: null }
}

// ── #15816: per-graph automatic memory injection override (Org ceiling) ──
//
// GET /v1/graphs rows carry `auto_inject: true | false | null`:
//   true  → allow auto-injection on this graph (subject to Org ceiling)
//   false → disable auto-injection on this graph
//   null  → no override — inherit the Organization default (`organizations.auto_inject`)
// Unlike session recording, automatic memory injection is a CEILING: when the
// Organization default is OFF (`team.auto_inject === false`), Org-OFF wins over
// Graph-ON everywhere on the server (`resolve_auto_inject_policy`), and the UI
// disables the per-graph control while preserving its stored value.
export const GRAPH_AUTO_INJECT_STATES = Object.freeze(['inherit', 'on', 'off'])

export function teamAutoInjectEnabled(team) {
  if (team && team.auto_inject === false) return false
  return true
}

export function graphAutoInjectState(g) {
  if (!g) return 'inherit'
  if (g.auto_inject === true) return 'on'
  if (g.auto_inject === false) return 'off'
  return 'inherit'
}

export function graphAutoInjectLabel(g, orgEnabled = true) {
  if (orgEnabled === false) return 'Off (Org off)'
  switch (graphAutoInjectState(g)) {
    case 'on': return 'On'
    case 'off': return 'Off'
    default: return 'Inherit'
  }
}

export function graphAutoInjectBody(state) {
  if (state === 'on') return { auto_inject: true }
  if (state === 'off') return { auto_inject: false }
  return { auto_inject: null }
}

// ── #2784: per-graph "last backup" for the Graphs table ─────────────────
// Pure, node --test-able. The dashboard derives the column from the
// GET /backups payload it already fetches (`loadBackups` retains the array)
// — no server change, no per-graph endpoint, no extra storage listing.

// The /backups bucket key for a Graphs-table row (AND for a manifest — both
// lanes call this one function, so the row side and the payload side can
// never drift apart).
//
// The DEFAULT row's graph_id is LANE-DEPENDENT: the literal 'default' in
// supabase mode, but the registry node's random uuid in registry mode —
// while every default-graph artifact is keyed 'default' (the sweep
// normalizes the default node's gid; legacy flat manifests bucket to
// 'default' by key shape, hosted_api.py `_manifest_graph`). Joining on raw
// graph_id would therefore render the default row as unbacked-up on
// self-host deployments, so `kind` — the signal isDefaultGraph already uses
// — is authoritative.
// Empty string = unattributable: it matches no row (the cell never reads a
// falsy key), so an anomalous payload can never be credited to a real graph.
export function graphBackupBucketKey(m) {
  if (!m || m.graph_id == null || m.graph_id === '') return ''
  return isDefaultGraph(m) ? 'default' : String(m.graph_id)
}

// Group the /backups array into per-graph buckets. The newest PARSEABLE
// created_at wins: `list_backups` sorts newest-first, but a manifest with no
// created_at key sorts LAST (the sort key is `str(m.get("created_at", ""))`)
// while an explicit null sorts first ("None") — either way input order is
// never trusted for recency. Unreadable manifests are skipped server-side with
// only a logger.warning, so a bucket can legitimately exist with no parseable
// timestamp — that is the 'unknown' state, never 'none'.
// Shape: { [bucketKey]: { key, lastBackupAt, count } }
// The map has NO prototype (review: a server-supplied graph_id of `__proto__`
// or `constructor` would otherwise resolve through Object.prototype and mutate
// a shared object instead of creating a bucket — prototype pollution from
// payload content, plus the graph's real manifests silently unbucketed).
export function graphBackupSummary(backups) {
  const out = Object.create(null)
  for (const m of Array.isArray(backups) ? backups : []) {
    if (!m || typeof m !== 'object') continue
    const key = graphBackupBucketKey(m)
    const b = out[key] || (out[key] = { key, lastBackupAt: null, count: 0 })
    b.count += 1
    const at = typeof m.created_at === 'string' ? m.created_at : null
    if (!at) continue
    const t = Date.parse(at)
    if (Number.isNaN(t)) continue
    if (b.lastBackupAt === null || t > Date.parse(b.lastBackupAt)) {
      b.lastBackupAt = at
    }
  }
  return out
}

// #3376 (1): is this team's work eligible for the backup sweep at all?
// The sweep predicate (tortoise/backup_sweep.py::enumerate_eligible_orgs) is
// `tier != 'free' AND backup_enabled = true` — a PER-TEAM fact, not a
// per-graph one. `tier` alone proves ineligibility only for free/anon (the
// sweep requires tier != free); a PAID team with backups switched off is
// indistinguishable from an eligible team whose sweep has not run — that is
// why the dashboard reads `backup_enabled` off the team payload (/v1/team →
// OrgInfoResponse.backup_enabled, fed from the orgs row / Team node in every
// control-plane lane) rather than gating on tier.
//
// Returns true | false | null (null = UNKNOWN). null intentionally keeps the
// NEUTRAL 'None recorded' reading: an absent flag (an older payload, or an
// additive read that degraded) must never masquerade as a definite "not
// enabled". The sweep never targets free regardless of the flag, so tier is
// authoritative for that half of the predicate.
export function teamBackupsEnabled(team) {
  if (!team) return null
  if (team.tier === 'free' || team.tier === 'anon') return false
  if (team.backup_enabled === true) return true
  if (team.backup_enabled === false) return false
  return null
}

// One Graphs-table cell state. Precedence matters: an UNKNOWN window
// (loading / list unavailable) must never render as a negative claim about
// the graph — /backups 503s terminally on storage failure (#1923: the '—'
// surface must not read as a previous team's count, nor as "no backups").
// The known-empty copy is deliberately NEUTRAL ("None recorded"): the
// listing cannot prove "never" — per-graph retention prunes manifests
// (~35 objects/pool). No staleness verdict is computed here: the
// authoritative threshold is server-side and internal-auth only
// (backup_watcher).
//
// #3376: `backupsEnabled` is teamBackupsEnabled(team) (true/false/null) and
// `loadingFloorHit` is the shared BACKUP_LOADING_FLOOR_MS window elapsing.
// Both are OPTIONAL so existing callers keep their behaviour.
export function graphBackupCellState(g, summary, backupsStatus, nowMs, backupsEnabled, loadingFloorHit) {
  // #3376 (2): the loading state has a TERMINAL floor — past it the cell
  // resolves to the honest unavailable state (the same shape a failed list
  // renders), never an eternal `…`.
  if (backupsStatus === 'loading' && !loadingFloorHit) {
    return { kind: 'loading', label: '…', title: 'Loading backup status…', at: null, count: 0 }
  }
  if (backupsStatus !== 'ok') {
    return {
      kind: 'unavailable', label: '—',
      title: 'Backup list unavailable — retry in a moment.', at: null, count: 0,
    }
  }
  const key = graphBackupBucketKey(g)
  const b = key ? (summary || {})[key] : null
  if (!b || b.count === 0) {
    // #3376 (1): an ineligible team can never record a backup, so the neutral
    // "None recorded" (which reads as "nothing has run yet") is the wrong
    // claim for it. Reserve that copy for eligible/unknown teams and state the
    // team-level fact instead — the same answer on every row, because
    // eligibility is a per-team fact.
    if (backupsEnabled === false) {
      return {
        kind: 'disabled', label: 'Not enabled',
        title: "Backups aren't enabled for this Organization.", at: null, count: 0,
      }
    }
    return {
      kind: 'none', label: 'None recorded',
      title: 'No backup recorded for this graph.', at: null, count: 0,
    }
  }
  if (!b.lastBackupAt) {
    return {
      kind: 'unknown', label: 'No timestamp',
      title: `No readable backup timestamp for this graph (${b.count} on record).`,
      at: null, count: b.count,
    }
  }
  return {
    kind: 'ok',
    label: formatRelativeTime(b.lastBackupAt, nowMs) || b.lastBackupAt,
    // Localized for reading + the wire value in parentheses (lane-dependent
    // serialization: 'Z' vs '+00:00' — a raw ISO alone reads as ambiguous to
    // a non-UTC user). The keys-table Last-used cell sets this precedent.
    title: `Last backup: ${new Date(Date.parse(b.lastBackupAt)).toLocaleString()} (${b.lastBackupAt})`,
    at: b.lastBackupAt,
    count: b.count,
  }
}

// Rows are already default-first from the server (C2 list contract); the
// UI additionally sorts stably by name within each kind so a fresh custom
// graph never lands in a different order across reloads.
export function sortedGraphRows(rows) {
  const rs = rows || []
  const kindRank = (g) => (isDefaultGraph(g) ? 0 : 1)
  return [...rs].sort((a, b) => {
    const k = kindRank(a) - kindRank(b)
    if (k !== 0) return k
    return String(a.name || '').localeCompare(String(b.name || ''))
  })
}

// Meter (indicator 1): used = the number of graph rows (default + custom).
// cap null → '∞ cap' (pro/team); otherwise 'used/total'. The server's
// 409 cap-reject is the authority; the meter is display only.
export function graphsMeter(rows, cap) {
  const used = (rows || []).length
  if (cap == null || cap < 0) {
    return { used, cap: null, label: `${used} graph${used === 1 ? '' : 's'} · ∞ cap` }
  }
  return { used, cap, label: `${used}/${cap} graphs used` }
}

// The [Keys] panel applies to CUSTOM graphs only — the default graph's
// keys are the team-wide rows (graph_id NULL) managed on the API Keys tab;
// `_ensure_graph_exists` 404s default-kind nodes (P1-1 review fix).
export function canManageGraphKeys(g) {
  if (!g) return false
  return g.kind !== 'default'
}

// #2306: the default row's Keys cell NEVER renders a numeric count. The
// server reports key_count 0 for it in both lanes (no per-graph keys exist
// for the default graph) — and the supabase lane's old always-0 cell and the
// registry lane's bound-default "1" both communicated nothing actionable.
// Suppress the number on default rows and render the API-Keys-tab
// affordance instead (its keys — the team-wide graph_id-NULL rows — are
// managed there). Any legacy bound-default count the server might still
// send must never render on a row the UI cannot act on.
export function graphKeysSuppressed(g) {
  return !g || isDefaultGraph(g)
}

// Per-graph key mint body (session scoped mint). Scopes ride the body so a
// future scope-aware UI can narrow them; today's panel always mints the
// data-plane pair against an existing CUSTOM graph.
export function graphMintBody(graphId, name) {
  const body = { scopes: [...GRAPH_KEY_SCOPES] }
  if (graphId != null) body.graph_id = graphId
  if (name && name.trim()) body.name = name.trim()
  return body
}

// ── #2304 trash derivations (pure) ─────────────────────────────────────────
// Server contract (branch feat/2304-delete-trash, verified against hosted_api):
// - GET /v1/graphs/trash?org_id= rows: {graph_id, name, kind: 'custom',
//   deleted_at} — owner/admin session only; purged rows never appear; the
//   default graph can never be here.
// - POST /v1/graphs/trash/{id}/restore?org_id= → {graph_id, status,
//   name, note} or 404/403/409 (live name conflict)/410 (purged).
// - GET /v1/graphs/trash/{id}/points?org_id= → {archive_count,
//   latest_backup: {backup_id, created_at, node_count, edge_count}|null}.

// The server-side recovery window (#2304 default) — authority:
// docs/retention-and-deletion.md. Client displays it only;
// the purge enforces it.
export const TRASH_GRACE_DAYS = 7

// Whole days left of the recovery window for a trash row (0 = erasing
// imminently / past window — the row may still be listed until the purge
// runs). deleted_at is an ISO-8601 UTC string from the server.
export function trashDaysLeft(deletedAt, nowIso) {
  if (!deletedAt) return null // legacy tombstone — window already passed
  const del = Date.parse(deletedAt)
  const now = nowIso ? Date.parse(nowIso) : Date.now()
  if (Number.isNaN(del) || Number.isNaN(now)) return null
  const days = Math.ceil((del + TRASH_GRACE_DAYS * 86400000 - now) / 86400000)
  return Math.max(0, days)
}

// Erases-in label for a trash row: "erases in 3 days" / "erases today" /
// "past window — pending erase" (the purge clears it on its cadence).
export function trashEraseLabel(deletedAt, nowIso) {
  if (!deletedAt) return 'past window — pending erase'
  const d = trashDaysLeft(deletedAt, nowIso)
  if (d == null) return deletedAt
  if (d === 0) return 'past window — pending erase'
  return d === 1 ? 'erases in 1 day' : `erases in ${d} days`
}

// ── #2701 delete-modal derivations (pure) ────────────────────────────────
// The type-to-confirm gate: the user must literally TYPE the word the dialog
// DISPLAYS (case-insensitive after trim) before the destructive Confirm
// enables — a strong accidental-delete deterrent on top of the 7-day Trash
// window. The word is a PARAMETER (default 'delete', the graph modal's
// literal) rather than a second hardcoded literal, so a dialog that renders
// its required word from a shared constant can pass that same constant here
// (#3885 e). Two independent literals — one rendered, one required — can drift,
// and a drift silently makes the destructive path unreachable: the dialog
// tells the user to type one word while the gate demands another.
export function deleteTypedMatches(typed, word = 'delete') {
  // A word must be PROVIDED and non-empty: silently falling back to the graph
  // modal's literal would let an emptied constant keep passing here while the
  // dialog renders no instruction at all (review P3-3).
  if (!word) return false
  return (typed || '').trim().toLowerCase() === String(word).trim().toLowerCase()
}

// #2307 (post-#2083 C7 review): role-aware [Keys] panel empty copy ─────────
// The per-graph mint form is owner/admin-rendered only; a member's panel
// shows "Only owners and admins can manage graph keys." instead (no mint
// control exists for them). The never-minted empty state must therefore NOT
// tell a member to "mint one above" — that control doesn't exist on their
// panel. Owners/admins keep the actionable line; members get the factual
// state plus who can create (app-wide member copy precedent: "ask an owner
// or admin" / "Only owners and admins can create…"), no mint instruction.
export function graphKeyPanelEmptyLine(isOwnerAdmin) {
  return isOwnerAdmin
    ? 'No keys for this graph yet — mint one above (shown once).'
    : 'No keys for this graph yet — only owners and admins can create keys.'
}

// Oldest-first (soonest erasure on top — the urgent rows surface first).
// Legacy tombstones (no deleted_at) sort first: their window is long gone.
export function sortedTrashRows(rows) {
  const rs = rows || []
  return [...rs].sort((a, b) => {
    const da = a.deleted_at ? Date.parse(a.deleted_at) : 0
    const db = b.deleted_at ? Date.parse(b.deleted_at) : 0
    if (Number.isNaN(da)) return -1
    if (Number.isNaN(db)) return 1
    return da - db
  })
}
