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
// - the fork card is once-per-org (set-until-complete server-side: changeable
//   while setup is open, frozen once it completes); build branch
//   renders the registry-backed capability catalog (W8 — the offline
//   fallback lives in BUILD_CATALOG_PLACEHOLDER). #3913: rendering the
//   catalog performs NO write — the dashboard records no `catalog-presented`
//   step edge (the build fork completes on the two acts the server OBSERVES).

// #14907: the last page's two headings. "You're all set" stays the CONNECTED
// label (WIZARD_STEPS[4].label); the not-connected arm names the outstanding
// action and, when the connect step really offered one, the harness it happens
// in. The build fork never offers a harness — its step 2 is the SDK call — so it
// gets its own suffix rather than naming an agent it does not have.
// ⛔ The observation phrases this module used to import ("No connection observed
// yet" and its paused variant) are DELETED from the product by #14907: they
// reported an internal fact in internal words and named no action.
export const FINISH_CONNECTING = 'Finish connecting'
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
    // ⛔ #14907 REOPENED THIS. The sub used to read "you choose once per
    // Organization", which was true of the server (`state.py`
    // PER_KEY_SEMANTICS['fork'] was SET_ONCE; a changed value was a 409
    // fork_already_set) and is now FALSE: the fork is SET-UNTIL-COMPLETE — a
    // different answer is accepted while onboarding is incomplete and refused
    // once it is finished. The recorded `OVERRIDES:` marker on #14907 carries
    // the reason (a permanent answer to a question that changes ONE checklist
    // item, presented as two buttons, is too costly to lock on a misclick).
    // The step sub therefore states the BOUND and no longer the permanence.
    sub: 'This tells your agent what to set up — you can change it until setup is finished.',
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
    // #3513: the step ASKS what to remember, so the label says that. "Data
    // sources" is the epic's slice name and is the id, not the user copy.
    // #3513 review P2 (the #2912 class): the card body already instructs
    // ("Choose what Tortoise should remember. Everything here is optional …"),
    // so this header sub DESCRIBES the substrate instead of repeating the
    // instruction — one viewport must not state the guided action twice.
    // #14907: "Additional data sources" — the page now holds ONLY the extra
    // sources. Agent session recording moved to the harness page (block 4),
    // which is why the old label ("Choose your memory sources") no longer
    // describes what is on it: the memory source the wizard cares most about is
    // decided one page earlier.
    label: 'Additional data sources',
    sub: "Each source below becomes part of your Organization's memory.",
  },
  {
    id: 'done',
    label: "You're all set",
    // #2912 (PR-gate UX): the step-3 body already ends with "Open Settings →
    // Setup guide to follow what happens next" — the header sub used to repeat
    // that sentence verbatim inside one viewport.
    sub: 'Your agent takes over from here.',
  },
])

// #2912 (PR-gate UX P1): the wizard header and the sr-only step announcement
// must name the stage the SAME way. Two contexts override the step's own
// label:
//   - step 0 on an org-holding account is a read-only summary ("Your
//     Organization"), not an invitation to create one;
//   - the paused reconnect's whole point is that the agent is NOT connected,
//     so rendering "You're all set" as the page <h1> directly above the lede
//     "You're set up, but your agent isn't connected yet" contradicted itself.
// Pure + exported so it is unit-tested (wizardFlow.test.js) instead of pinned
// by a source-text grep.
export function wizardStageLabel(step, { hasOrg = false, paused = false, connected = false, buildFork = false, harnessName = null } = {}) {
  if (step === 4) {
    // A real connection OUTRANKS the local skip (#2361 r3): connect → Back →
    // Skip must still read as connected, never as paused. Checked first so the
    // two flags cannot compose into the false "paused" reading.
    if (connected) return WIZARD_STEPS[4]?.label ?? ''
    // #3428/#2937 (lane B3): the done step's own label ("You're all set") is
    // itself a harness-connected CLAIM — the very claim the deleted human
    // writer used to manufacture. With the writer gone, a user who finishes the
    // connect step without a server-observed connection lands here with
    // `paused` false, and the old code greeted them with "You're all set".
    // `connected` is the caller's server-derived `serverHarnessConnected`.
    // (#3513 renumbered this step from 3 to 4; the arms are unchanged.)
    //
    // The default is deliberately `false` (fail-honest): a caller that forgets
    // to pass `connected` understates the connection, which is the harmless
    // direction — it can never claim a connection we did not observe.
    //
    // review cycle 4 (item 13) made the BUILD arm state what was OBSERVED
    // instead of asserting the connection is absent. review cycle 6 (item 2)
    // makes the SELF arms do the same, for the same two reasons: its body
    // refuses to assert the absence too ("we can't tell it's connected yet"),
    // and the categorical sentence is factually false for a user whose session
    // was CAPTURED — capture writes Session nodes and extracted points but
    // files only `capture-disclosed`, never `harness-connected`, so that user
    // can be connected-and-capturing under a screen reading "Not connected
    // yet".
    //
    // ⛔ #14918 review cycle 4: this paragraph used to say "both forks now print
    // the observation phrasing", which the paragraphs BELOW falsify — those
    // phrases are deleted. Nothing here SELECTS on the fork (nor on `paused`,
    // which is retained only because both call sites pass it — that call shape
    // is pinned in wizardArchived.test.js — not because it picks a string);
    // `buildFork` stays in the signature for the same reason.
    //
    // ⛔ #14907 (owner direction) — BOTH observation phrases are DELETED:
    // "No connection observed yet" and "Setup paused — no connection observed
    // yet" are gone from the product. They reported an internal fact in
    // internal words and told the user nothing to do. The honest heading on the
    // last page is the ACTION still outstanding, and — when the connect step
    // really offered a picker — the harness it is outstanding IN. `harnessName`
    // is the caller's `harnessPickEstablished`-gated value, so this can never
    // name a harness the branch never showed: with no established pick it
    // degrades to the bare prefix rather than guessing.
    if (buildFork) return FINISH_CONNECTING_IN_APP
    return harnessName ? `${FINISH_CONNECTING} in ${harnessName}` : FINISH_CONNECTING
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
//   - the done step (#3513 renumbered it from 3 to 4) without a server-observed
//     connection: the <h1> already names the state (wizardStageLabel's
//     not-connected arm — `Finish connecting`, or `Finish connecting in
//     <harness>` when a pick was established) and the body carries the recovery.
//     ⛔ #14918 review cycle 15: this said "not-connected / paused arms". There
//     is NO paused arm — #14907 deleted the "Setup paused — no connection
//     observed yet" phrase and the `paused` option now selects nothing (pinned
//     by `wizardFlow.test.js`). Recorded here because this file asserted a paused
//     arm twenty lines above the paragraph that says `paused` selects nothing.
// #3725 adds the third: the done step on the BUILD fork WITH a connection. Its
// body says "Connected" + "Keep calling the SDK from your app." — so the step's
// own sub ("Your agent takes over from here.") names an agent the build-fork
// user does not have. The contradiction is the same one #2912 fixed for the
// paused arm: two lines in one viewport saying opposite things. Suppress the
// lede rather than invent a third fork-specific sentence to restate the body.
// `hasOrg`/`connected` default fail-honest (false), matching
// `wizardStageLabel`: a caller that forgets an input understates, never
// over-claims.
export function wizardStepSub(step, { hasOrg = false, connected = false, buildFork = false } = {}) {
  if (step === 0 && hasOrg) return null
  if (step === 4) {
    if (!connected) return null
    if (buildFork) return null
  }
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

// ── #14907: the fork card's ANSWERED state ────────────────────────────────
//
// The card renders three things after an answer exists: WHAT was chosen, whether
// the answer can still change, and whether the options are clickable. All three
// are the SAME fact — onboarding completion — and it lives on the server
// (`state.py` PER_KEY_SEMANTICS['fork'] = SET_UNTIL_COMPLETE): a different answer
// is accepted while onboarding is incomplete and refused once it is complete.
//
// These are pure helpers rather than inline JSX so the bound is UNIT-tested
// instead of pinned by a source grep: the sentence and the disabled attribute
// must never disagree (copy promising a change the control forbids is the defect
// this whole change removes, wearing a new surface).

//: The clause that names the choice, or `''` for an unanswered/invalid fork.
export function forkChoiceClause(fork) {
  if (fork === 'build') return 'to build an application on top'
  if (fork === 'self') return 'internal setup'
  return ''
}

//: The sentence appended while the answer can still change. `onboardingComplete`
//: is the projection's field and is deliberately compared to `true` — an
//: `'unavailable'` read (graph down) must not claim permanence, and the server
//: remains the authority in that window.
export function forkChangeabilityNote(onboardingComplete) {
  return onboardingComplete === true
    ? ''
    : ' You can change this until setup is finished.'
}

//: Whether a completed setup forbids a fork CHANGE (`onboarding_complete === true`):
//: the pre-#14907 gate was "a fork value exists", which made a misclick
//: uncorrectable from the card that caused it.
//:
//: ⛔ #14935: this answers HALF the question and must not be read as the whole
//: lock. The rendered lock is `forkAnswerLocked(...) && !!wizardFork` — completion
//: AND an answer existing — because that is exactly what the server refuses
//: (`tortoise/onboarding/state.py`, `write_fork`'s own CASE: `SET n.fork = …
//: WHEN n.fork IS NULL OR NOT $os_wire_complete`), and a complete org may
//: legally carry `fork = NULL`. ⛔ No line number: the block moved once already
//: inside this PR and a number typed here rots (#14935 review cycle 4, P3).
//: Completion alone disables the options of a card `Continue` cannot advance,
//: which is the dead end #14935 repaired.
export function forkAnswerLocked(onboardingComplete) {
  return onboardingComplete === true
}

// The fork card (epic plan P4 / I-4): presentation fork, once per org,
// nudge-not-force — NEVER a billing gate. Fork SEMANTICS are W2-owned;
// W1 renders the shell + persists the fork via the checkpoint.  #14907: the
// write is SET_UNTIL_COMPLETE, so a second answer REPLACES the first while
// onboarding is open and only 409s once it is complete.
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
    // #2407/#14907: 'unsure' writes fork_unsure_at and leaves fork NULL, so the
    // card keeps asking and a later explicit pick is a fresh answer (never a
    // 409). Since #14907 the explicit answers are re-answerable too while setup
    // is open, so this option promises the deferral and the step sub states the
    // bound — neither sentence claims a permanence the server no longer has.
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
  const org = orgRaw.length > orgMax ? orgRaw.slice(0, orgMax).replace(/[_-]+$/, '') : orgRaw
  const base = `${head}${org}${tail}`
  const seen = new Set(Array.isArray(existingNames) ? existingNames.filter(Boolean) : [])
  let name = base
  let n = 2
  while (seen.has(name)) {
    const suffix = ` (${n++})`
    name = `${base.slice(0, MAX - suffix.length)}${suffix}`
  }
  return name
}

// Org-create name validation — mirrors the server (POST /v1/onboarding/team:
// non-empty, ≤64 chars, /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/). REQUIRED with
// editable prefill, never a silent username (DE2E-3). Returns an error
// string or null.
export function orgNameError(name) {
  const trimmed = String(name || '').trim()
  if (!trimmed) return 'Organization name is required'
  if (trimmed.length > 64 || !/^[a-zA-Z0-9][a-zA-Z0-9_ -]{0,63}$/.test(trimmed)) {
    return 'Invalid organization name — letters, numbers, spaces, dash, underscore only'
  }
  return null
}

// #1998 (W2): fork-card display-mode semantics (surface 4 — W1 renders the
// shell, W2 owns semantics). Pure helper so the fork-card behavior is
// unit-testable without React:
//   'ask'  — fork never chosen (first org, a legacy org pre-opt-in, OR a
//            #2407-deferred org — "Not sure yet" records fork_unsure_at but
//            NEVER consumes the fork, so fork stays None and the card keeps
//            asking): the fork card ASKS (once per org; the server keeps the
//            answer changeable until setup completes).
//   'set'  — fork already persisted (chosen earlier, or INHERITED by org B at
//            creation — compact orgs never re-ask): the card renders a
//            read-only summary + Continue. #14907: this state does NOT disable
//            the options while setup is open. #14935: the rendered lock is
//            completion AND an answer existing (`forkAnswerLocked(...) &&
//            !!wizardFork`), so an answered card on a COMPLETE org locks and
//            shows Continue, while an answered card on an OPEN org stays
//            changeable — never "an answer merely exists".
// fork values are 'self' | 'build' (state.py FORK_VALUES) — 'unsure' is a
// fork-card ANSWER, never a fork value (forkStepState('unsure') === 'ask').
export function forkStepState(fork) {
  return (fork === 'self' || fork === 'build') ? 'set' : 'ask'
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
