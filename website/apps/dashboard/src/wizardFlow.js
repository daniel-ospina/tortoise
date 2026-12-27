// #1997 (W1): the human steps of the onboarding wizard — single source of
// truth for step structure + copy. Pure (no React), node --test unit-tested
// (setupGuide.js pattern).
//
// Epic #1714 R1 (#3513): the Data-sources step is inserted at index 3, so the
// wizard is FIVE human steps and `done` moves to index 4. The step renders the
// integrations grid (integrationsGrid.js) and is the single presentation of
// the source list in the product (the Settings mount renders the same
// component — one presentation, not two).
//
// Epic #1976 plan P1 (wizard): org-create/join → fork card →
// connect-consent → data-sources → done. ALL other steps (install/seed/decide)
// are agent-side or archived (the legacy #1643 wizard render lives in the
// ARCHIVED section of main.jsx — never deleted, A0 rollback path).
//
// Contract (issue #1997 O/I/T + DE2E-1/2/3):
// - The LIVE (post-#1997) step list, in this order.
// - user-facing copy says "Organization" — never "team"/"workspace"
//   (DE2E-2 copy sweep; the wizardArchived.test.js source-scan asserts the
//   live render uses WIZARD_STEPS and the org-create dialog says
//   Organization).
// - org-create name REQUIRED with editable prefill (DE2E-3) — the client
//   validation below mirrors POST /v1/onboarding/team (server regex).
// - the fork card ASKS once and the answer is then CHANGEABLE while setup is
//   unfinished (#14907 stage 6 — `forkAnswerChangeable`, state.py
//   `CHANGEABLE_WHILE_OPEN`, which **OVERRIDES** the old set-once rule); build
//   branch renders the registry-backed capability catalog (W8 — the offline
//   fallback lives in BUILD_CATALOG_PLACEHOLDER). #3913: rendering the
//   catalog performs NO write — the dashboard records no `catalog-presented`
//   step edge (the build fork completes on the two acts the server OBSERVES).

// #14907 wave 3 (DECISION 12): the last page is a SUCCESS SCREEN. Connection
// checking moved into the harness step (its status strip, its warning popup and
// its per-harness checkmarks), so this page no longer has a not-connected arm to
// name at all: `FINISH_CONNECTING` and its `harnessName` suffix were DELETED
// here. The build fork keeps its own heading — it never offers a harness (its
// step 2 is the SDK call) and it has no harness page to move the checking to, so
// its two states are still stated there.
export const FINISH_CONNECTING_IN_APP = 'Finish connecting in your app'

export const WIZARD_STEPS = Object.freeze([
  {
    id: 'org-create',
    label: 'Create your Organization',
    sub: "Name your organization — it's the memory space your agent uses. Or accept an invitation to join one.",
  },
  {
    id: 'fork',
    label: "Choose how you'll use Tortoise",
    // #3218: "you pick once per organization" was DELETED here by #14907 stage
    // 6 — it is no longer true. ⛔ AND NO CHANGEABILITY CLAIM EITHER (final
    // review, P2): this sub is rendered for EVERY Organization, and a COMPACT one
    // inherited its fork and cannot change it (`write_fork` refuses), so a lede
    // promising "you can change it" contradicted the disabled options directly
    // below it. The CARD states the changeability where it applies
    // (`forkAnswerChangeable`), which is the only place that knows.
    sub: 'This tells your agent what to set up.',
  },
  {
    id: 'connect',
    // #14907: "Connect your agent harness" — the step is a harness pick, and
    // the heading is FIXED: every harness-specific sentence lives in the panel
    // below it, so choosing a harness must never rewrite this title.
    label: 'Connect your agent harness',
    // #2912: the old sub ("Connect Tortoise to your Organization.") restated the
    // label instead of saying what the step ASKS.
    sub: 'Pick which harness to connect.',
  },
  {
    id: 'data-sources',
    // #16013 (owner decision 2026-12-12): unified on "Data sources" across both
    // Step 4 and Settings (replacing the Step 4 "Additional data sources" vs
    // Settings "Memory sources" split). Keeps the #2912/#3513 non-restatement
    // rule: the sub describes what connecting sources does without repeating
    // the card body's "Choose what Tortoise should remember" instruction.
    label: 'Data sources',
    sub: 'Connect tools like GitHub so Tortoise stays up to date with your work.',
  },
  {
    id: 'done',
    label: "You're all set",
    // #2912 (PR-gate UX): the step-3 body already ends with "Open Settings →
    // Setup guide to follow what happens next" — the header sub used to repeat
    // that sentence verbatim inside one viewport.
    // #14907 wave 3 (DECISION 12): the head line of the success screen — the
    // page's ONE sentence, directly above the prompt it asks the user to copy.
    sub: 'What would you like to do first?',
  },
])

// #17566 D8: post-signup attribution screen copy + taxonomy. The 13 options
// are the exact premise-labs#667 §3 labels in order, mapped to the canonical
// `attribution_source` values. This screen is NOT a sixth WIZARD_STEPS index:
// the five step indices 0–4 (and wizardResume's door derivation) stay intact;
// it is a conditional card shown before the fork step.
export const WIZARD_ATTRIBUTION_QUESTION = 'How did you first hear about us?'
export const WIZARD_ATTRIBUTION_HELPER =
  'This helps us understand where people find Tortoise. One tap — you can skip.'
export const WIZARD_ATTRIBUTION_QUESTION_VERSION = 'd8_v1'
export const WIZARD_ATTRIBUTION_FREE_TEXT_MAX = 200
export const WIZARD_ATTRIBUTION_OTHER_LABEL =
  'Where? (optional — no personal information, please)'
export const WIZARD_ATTRIBUTION_CONTINUE_LABEL = 'Continue'
export const WIZARD_ATTRIBUTION_SKIP_LABEL = 'Skip for now'
export const WIZARD_ATTRIBUTION_OPTIONS = Object.freeze([
  { id: 'x', label: 'X / Twitter' },
  { id: 'linkedin', label: 'LinkedIn' },
  { id: 'word_of_mouth', label: 'Friend or colleague' },
  { id: 'search', label: 'Google or other search' },
  { id: 'github', label: 'GitHub' },
  { id: 'blog_docs', label: 'Blog or docs' },
  { id: 'newsletter', label: 'Newsletter or email' },
  { id: 'community', label: 'Community (Discord, Slack, forum, Reddit, Hacker News, Product Hunt)' },
  { id: 'event', label: 'Event or conference' },
  { id: 'ai_assistant', label: 'AI assistant / chatbot answer' },
  { id: 'podcast_video', label: 'Podcast or video' },
  { id: 'other', label: 'Other' },
  { id: 'prefer_not_to_say', label: 'Prefer not to say' },
])

// #17566: completion projection for the CURRENTLY SELECTED org. Never read
// the session-latched `onboardingComplete` here: it flips true for one org and
// stays true, which would suppress D8 for a switched-to pending org.
export function attributionOrgCompleted({
  onboarding = null, onboardingOrgId = '', currentOrgId = '',
} = {}) {
  if (!onboarding || !currentOrgId) return false
  if (onboardingOrgId !== currentOrgId) return false
  return onboarding.status === 'complete' || onboarding.onboarding_complete === true
}

// #17566: pure eligibility derivation for the D8 screen. It renders only at the
// pre-fork point of a real selected org whose server status is still pending —
// never on later steps (2–4), OAuth returns, completed setups, or a status
// response belonging to a previous org (stale response discarded on switch).
function attributionPreconditions({ hasOrg, orgId, step, completed, oauthReturn } = {}) {
  if (!hasOrg) return false
  if (!orgId) return false
  if (completed) return false
  if (oauthReturn) return false
  return step === 0 || step === 1
}

export function attributionEligible({
  hasOrg = false, orgId = '', statusOrgId = '', status = '',
  step = 0, completed = false, oauthReturn = false,
} = {}) {
  if (!attributionPreconditions({ hasOrg, orgId, step, completed, oauthReturn })) return false
  return statusOrgId === orgId && status === 'pending'
}

// True while the pre-fork screen is waiting on the selected org's attribution
// status (not loaded yet, or the loaded status belongs to another org). Main
// holds the pre-fork area during this window so the fork card never flashes
// before D8 appears. A failed read resolves to 'unavailable' → false, and the
// normal wizard renders (a survey must never trap the flow).
export function attributionAwaitingStatus({
  hasOrg = false, orgId = '', statusOrgId = '', status = '',
  step = 0, completed = false, oauthReturn = false,
} = {}) {
  if (!attributionPreconditions({ hasOrg, orgId, step, completed, oauthReturn })) return false
  if (statusOrgId !== orgId) return true
  return status == null || status === '' || status === 'loading'
}

// #2912 (PR-gate UX P1): the wizard header and the sr-only step announcement
// must name the stage the SAME way. Two contexts override the step's own
// label:
//   - step 0 on an org-holding account is a read-only summary ("Your
//     Organization"), not an invitation to create one;
//   - the BUILD fork's last page, which states its own outstanding action
//     (`FINISH_CONNECTING_IN_APP`) rather than the self fork's success heading —
//     it never offers a harness, and it has no harness page to move the
//     connection check to.
// Pure + exported so it is unit-tested (wizardFlow.test.js) instead of pinned
// by a source-text grep.
export function wizardStageLabel(step, { hasOrg = false, paused = false, connected = false, buildFork = false } = {}) {
  if (step === 4) {
    // #14907 wave 3 (DECISION 12) — THE LAST PAGE IS A SUCCESS SCREEN, so its
    // heading is one string in every self-fork state. Connection checking moved
    // to the harness step (status strip + Re-check + the advance warning), which
    // is the ONLY page that can say anything true about it; this page's job is
    // now the handoff (the prompt). The old arms this replaces, in order:
    //   * "No connection observed yet" / "Setup paused — no connection observed
    //     yet" — deleted by #14907 (internal words, no action);
    //   * "Finish connecting in <harness>" — #14907 stage 5, deleted here: the
    //     page has no not-connected state left to name, and `harnessName` was
    //     only ever an input to it;
    //   * "You're all set" gated on `connected` — #3428/#2937 made that gate the
    //     honest one while this page still REPORTED the connection, and it is
    //     what the owner reversed when the reporting moved a page earlier.
    // `paused` therefore remains an accepted input that selects nothing (both
    // call sites pass it, and `wizardArchived.test.js` pins that call shape).
    // `connected` still selects on the BUILD fork, and only there: that page is
    // the build fork's ONE report of the server's observation, so "Finish
    // connecting in your app" over a body that says "Connected / keep calling
    // the SDK" would be the heading-vs-body contradiction #2912/#3725 exist to
    // prevent. On the SELF fork the page reports nothing, so nothing selects.
    if (buildFork) return connected ? (WIZARD_STEPS[4]?.label ?? '') : FINISH_CONNECTING_IN_APP
    return WIZARD_STEPS[4]?.label ?? ''
  }
  if (step === 0 && hasOrg) return 'Your Organization'
  return WIZARD_STEPS[step]?.label ?? ''
}

// #3725: the header LEDE (`.welcome-lede`, the step's own `sub`) is
// `wizardStageLabel`'s sibling — the same pure-decision treatment, for the
// same reason (#2912): a render condition inlined in main.jsx cannot be
// unit-tested, so a heading-vs-body contradiction on that line survives every
// source-text grep. Returns the `sub` string to render, or `null` when the
// header must render no lede at all (the card body then carries the state).
//
// The null arms are BOTH "the body already says it" cases:
//   - step 0 on an org-holding account is a read-only summary whose body opens
//     "You're set up in <org>…";
//   - the done step (#3513 renumbered it from 3 to 4) on the BUILD fork. Its
//     body says "Connected" + "Keep calling the SDK from your app." — so the
//     step's own sub ("Your agent takes over from here.", then "Try giving this
//     prompt to your agent") names an agent the build-fork user does not have.
//     Suppress the lede rather than invent a third fork-specific sentence to
//     restate the body (#3725).
// ⛔ The SELF fork's not-connected arm was the second null arm until #14907 wave
// 3. It is gone with the arm it described: the last page is a success screen in
// both connection states, so there is nothing left for `connected` to suppress
// (the harness step owns the connection report now).
// `hasOrg`/`connected` default fail-honest (false), matching
// `wizardStageLabel`: a caller that forgets an input understates, never
// over-claims.
export function wizardStepSub(step, { hasOrg = false, connected = false, buildFork = false } = {}) {
  if (step === 0 && hasOrg) return null
  // #14907 wave 3: step 4 renders its lede in BOTH connection states now — it is
  // the success screen's one line ("What would you like to do first?"), not a
  // report about the connection, so there is nothing left for `connected` to
  // suppress. The build fork still suppresses it: its body says "Keep calling the
  // SDK from your app", and this line names an agent it does not have.
  if (step === 4 && buildFork) return null
  return WIZARD_STEPS[step]?.sub ?? null
}

// #3513: the screen-reader step announcement. The count used to be a bare
// literal in main.jsx ("Step N of 4"), so inserting a step made sighted users
// see five while screen readers announced four — a silent a11y regression no
// snapshot test catches. The count is derived from WIZARD_STEPS, so it can
// never disagree with what is rendered again. The label is the SAME derivation
// the visible <h1> uses (`wizardStageLabel`), so the two never drift (#2912).
export function wizardStepAnnouncement(step, opts = {}) {
  return `Step ${step + 1} of ${WIZARD_STEPS.length}: ${wizardStageLabel(step, opts)}`
}

// The fork card (epic plan P4 / I-4): presentation fork, nudge-not-force —
// NEVER a billing gate. Fork SEMANTICS are W2-owned; W1 renders the shell + the
// checkpoint write. #14907 stage 6: the answer is changeable while setup is
// unfinished (`forkAnswerChangeable`), so neither this option list nor the
// server treats the first answer as permanent.
// #2407: THREE visible options. 'unsure' ("Not sure yet — decide later")
// is NOT a fork VALUE — it records fork_unsure_at server-side (checkpoint
// op {fork_unsure_at: true}) WITHOUT consuming the fork: fork stays
// None, so the card keeps rendering as answerable ('ask') and a later
// explicit self/build pick is a fresh fork write (200, never a 409).
export const WIZARD_FORK_OPTIONS = Object.freeze([
  {
    id: 'self',
    label: 'For my internal setup',
    description: 'Your agent files decisions and findings to your Organization memory graph.',
  },
  {
    id: 'build',
    label: 'Build an application on top',
    // #3218: the build branch's step 2 is "Call the SDK" (main.jsx
    // connect-build) — the description has to name the SDK, not just the
    // capability catalog, or the copy promises a catalog and delivers an API.
    description: 'You get the Tortoise SDK and the capability catalog — the indexers and extractors you can build with.',
  },
  {
    id: 'unsure',
    label: 'Not sure yet — decide later',
    // #3218: 'unsure' is the ONLY path that does not consume the fork at all
    // (it writes fork_unsure_at; fork stays NULL) — so the DEFERRAL affordance
    // is stated here, and the changeability is stated on the CARD
    // (`forkAnswerChangeable`), never on the step sub: the sub renders for every
    // Organization, and a COMPACT one inherited its fork and cannot change it,
    // so a changeability claim here would contradict the disabled options
    // directly below it (final review, P2 — this comment claimed the sub).
    // ⛔ "nothing is locked in" was FALSE before
    // #14907 stage 6 (a later self/build pick is changeable now; it was a 409
    // then) — the sentence is true for the first time.
    description: 'Skip for now — nothing is locked in. Answer any time from Settings → Setup guide.',
  },
])

// The static build-branch catalog list (#1997 W1): since #2004 (W8) the
// SOURCE is the pullable registry endpoint (GET /v1/capabilities →
// tortoise/tool_registry.py CAPABILITY_CATALOG); this list is the OFFLINE
// FALLBACK the dashboard renders while the fetch is in flight or when the
// endpoint is unreachable. The names/kinds/descriptions are kept
// byte-identical to the registry's 3 launch rows (the JS unit tests pin
// this shape; a registry rename must be mirrored here + in the Python
// test_capability_catalog.py CANONICAL_NAMES). The fallback's render records
// NOTHING: #3913 removed the `catalog-presented` step edge from the dashboard
// entirely (the only client checkpoint write is the fork pick itself).
export const BUILD_CATALOG_PLACEHOLDER = Object.freeze([
  { name: 'Session recorder', kind: 'indexer', description: 'Files agent conversations to the graph.' },
  { name: 'Session extractor', kind: 'extractor', description: 'Pulls decisions and findings out of recorded sessions.' },
  { name: 'Document indexer', kind: 'indexer', description: 'Indexes documents you point your agent at.' },
])

// #2004 (W8): resolve the registry-backed catalog for the build-path card.
// Returns the endpoint's module rows when the pull succeeds (non-empty
// array of shape-complete rows — including the registry's future/planned
// modules), else the static fallback above (identical names — honest
// offline degrade, never a blank catalog). Pure helper (node --test
// unit-tested).
export function resolveBuildCatalog(modules, fallback = BUILD_CATALOG_PLACEHOLDER) {
  if (!Array.isArray(modules) || modules.length === 0) return fallback
  // shape validation: a row must be a name/kind/description object — a
  // malformed payload renders the fallback instead of empty-name rows
  // (first-party static registry today, but the helper degrades honestly)
  const wellFormed = modules.every((row) => row && typeof row === 'object'
    && typeof row.name === 'string' && row.name.length > 0
    && typeof row.kind === 'string'
    && typeof row.description === 'string' && row.description.length > 0)
  return wellFormed ? modules : fallback
}

// #2325/#2333: connect-step mint names must be DISTINGUISHABLE — the old
// fixed 'Setup command' label made rotate/regenerate rows identical under
// the free cap of 2. Every connect mint is named org + date (+ a same-minute
// collision guard), so repeated connects never produce two identically-
// named rows. Pure helper (node --test unit-tested). UTC stamp → sortable
// and unambiguous across timezones.
export function durableKeyName(orgName, date = new Date(), existingNames = []) {
  const orgRaw = (orgName && String(orgName).trim()) || 'your organization'
  const pad = (n) => String(n).padStart(2, '0')
  const stamp = `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())} ${pad(date.getUTCHours())}:${pad(date.getUTCMinutes())} UTC`
  // #2325 (code-review P2): the server clamps key labels to 64 chars
  // (hosted_api KEY_NAME_MAX, _clean_key_label s[:64] — silent), so the
  // stamp + (n) suffix must never sit in the truncated tail. Bound the org
  // segment first, keep the label ≤ 64, and run the collision guard against
  // the clamped names the table actually stores.
  const MAX = 64
  const head = 'key for '
  const tail = ` ${stamp}` // ~21 chars
  const orgMax = MAX - head.length - tail.length - 5 // reserve room for " (nn)"
  // #16812: slice by Unicode code points so a non-BMP character (emoji) is
  // never split into a lone UTF-16 surrogate in an API-key label.
  const orgChars = Array.from(orgRaw)
  const org = orgChars.length > orgMax
    ? orgChars.slice(0, orgMax).join('').replace(/[_-]+$/, '')
    : orgRaw
  const base = `${head}${org}${tail}`
  const baseChars = Array.from(base)
  const seen = new Set(Array.isArray(existingNames) ? existingNames.filter(Boolean) : [])
  let name = base
  let n = 2
  while (seen.has(name)) {
    const suffix = ` (${n++})`
    const keep = MAX - Array.from(suffix).length
    name = `${baseChars.slice(0, keep).join('')}${suffix}`
  }
  return name
}

// Org display-name validation — shared free-text rule (#16812, #2779 owner
// ruling): NFC-normalize, trim, non-empty, ≤64 Unicode code points, reject
// control/line-separator/BiDi characters; allow apostrophes (straight/curly),
// ordinary punctuation and all printable Unicode letters. Mirrored in
// tortoise/display_names.py and supabase/functions/tenant-provision/index.ts
// (parity corpus: tests/fixtures/org_display_name_corpus.json).
const ORG_NAME_MAX = 64
const ORG_NAME_CONTROL_RE = /[\u0000-\u001f\u007f-\u009f\u00ad\u061c\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060-\u206f\ufeff]/

// A JS regex sees UTF-16 code units, so a surrogate range would also reject
// valid non-BMP emoji; detect only UNPAIRED surrogates.
function hasLoneSurrogate(s) {
  for (let i = 0; i < s.length; i += 1) {
    const c = s.charCodeAt(i)
    if (c >= 0xd800 && c <= 0xdbff) {
      const next = s.charCodeAt(i + 1)
      if (!(next >= 0xdc00 && next <= 0xdfff)) return true
      i += 1
    } else if (c >= 0xdc00 && c <= 0xdfff) {
      return true
    }
  }
  return false
}

export function normalizeOrgName(name) {
  return String(name ?? '').normalize('NFC').trim()
}

export function orgNameError(name) {
  const raw = String(name ?? '').normalize('NFC')
  if (ORG_NAME_CONTROL_RE.test(raw) || hasLoneSurrogate(raw)) {
    return 'Invalid organization name — control characters are not allowed'
  }
  const trimmed = raw.trim()
  if (!trimmed) return 'Organization name is required'
  if (Array.from(trimmed).length > ORG_NAME_MAX) {
    return 'Invalid organization name — must be 64 characters or fewer'
  }
  return null
}

// #16812: collision-disambiguated paid-new-org names are `name[:55] + ' ' +
// id[:8]` in Python code points; slice by code points so a non-BMP name never
// splits a surrogate.
export function orgNameCollisionPrefix(name) {
  if (!name) return ''
  return `${Array.from(String(name)).slice(0, 55).join('').trimEnd()} `
}

// #1998 (W2): fork-card display-mode semantics (surface 4 — W1 renders the
// shell, W2 owns semantics). Pure helper so the fork-card behavior is
// unit-testable without React:
//   'ask'  — fork never chosen (first org, a legacy org pre-opt-in, OR a
//            #2407-deferred org — "Not sure yet" records fork_unsure_at but
//            NEVER consumes the fork, so fork stays None and the card keeps
//            asking).
//   'set'  — fork already persisted (chosen earlier, or INHERITED by org B at
//            creation — compact orgs never re-ask): the card renders the chosen
//            answer. ⛔ #14907 stage 6: `set` NO LONGER means "locked" — see
//            `forkAnswerChangeable` below; the two real answers stay
//            selectable while setup is unfinished.
// fork values are 'self' | 'build' (state.py FORK_VALUES) — 'unsure' is a
// fork-card ANSWER, never a fork value (forkStepState('unsure') === 'ask').
export function forkStepState(fork) {
  return (fork === 'self' || fork === 'build') ? 'set' : 'ask'
}

// #14907 stage 6 — the fork answer is CHANGEABLE while setup is unfinished.
//
// **OVERRIDES:** the fork's server-side set-once rule (`PER_KEY_SEMANTICS['fork']` = SET_ONCE,
// a changed value → 409 `fork_already_set`) — a permanent answer is too costly
// for a question that changes one checklist item (`_GATE_SELF` vs `_GATE_BUILD`
// differ by the single `decide-completed` step). Owner decision 2026-11-30,
// recorded on #14907; the server half is `state.py::write_fork`'s
// `CHANGEABLE_WHILE_OPEN` and the gate there is the SAME fact this reads.
//
// The predicate locks the card ONLY on a verdict it actually holds: the server's
// completion verdict (`status === 'complete'`, or the wire flag
// `onboarding_complete === true`) or a COMPACT Organization (`write_fork` refuses
// a change for it too — it inherited its fork and was never asked the card).
//
// ⛔ AN UNREAD PROJECTION IS NOT A LOCK (this was wrong in the first cut, and the
// browser lane caught it). An unloaded projection (`null`) or a graph-down read
// (`'unavailable'`) must NOT disable the options: for a first-run user the
// projection legitimately arrives a beat late, and locking on that beat is the
// "resume lands on a dead card" defect this card exists to avoid. The SERVER is
// the gate — `write_fork` refuses only a genuinely complete Organization, and the
// client renders that 409 as a sentence — so the fail-visible direction is to
// let the user try. (`onboarding_complete` can be the STRING `'unavailable'`,
// which is truthy — hence the explicit `=== true` rather than a truthiness test.)
export function forkAnswerChangeable(onboarding) {
  if (!onboarding) return true
  if (onboarding.status === 'complete') return false
  // ⛔ A COMPACT Organization is NOT changeable, whatever its status (#14907
  // stage 6 review, P1): it INHERITED its fork at creation and is never asked the
  // card (#2005 ind.4), and `write_fork` refuses a change for it
  // (`AND NOT coalesce(n.compact, false)`). Without this line the card offered a
  // change the server would refuse, and the 409 sentence then explained it as
  // "setup is finished" over an Organization whose setup was not.
  if (onboarding.compact === true) return false
  return onboarding.onboarding_complete !== true
}

// The LEGACY #1643 wizard's step labels — ARCHIVED-not-deleted (A0 rollback
// path, epic §8). The archived render lives in main.jsx under the
// ⛔ ARCHIVED header; wizardArchived.test.js asserts these labels still exist
// in the source (DE2E-1: deletion would pass the surface-absence assertion
// but break A0 rollback).
export const LEGACY_LABELS = Object.freeze([
  "Connect your tool",
  "Memory sources",
  "Your agent's toolkit",
  "Seed your graph",
  "You're set",
])
