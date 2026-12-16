// #1728 Slice 3 (Tasks 16-17): the SHARED 4-state capture-status derivation —
// canonical names `off → install-pending → waiting → active`, probe-driven
// (Task 16 creates the component; Task 17's panel reuses it). Pure (no React),
// node --test unit-tested (mirrors sessionKey.js). #1927: the re-ask gate
// predicate was removed with the SERVER policy gate — session_recording is
// default-ON (ToS-covered) and this derivation reads only that projection. It
// says nothing about #3615's per-machine transmission opt-in (TORTOISE_CAPTURE,
// default OFF) — see captureInstallNote in harnesses.js.

// #3428/#2937 (lane B3): the capture CLAIM's capability source is the harness
// table below. harnesses.js is pure constants (no browser globals, no imports),
// so this import keeps the module node --test-testable and cannot cycle.
import {
  HARNESS_CAPTURE_LAST_ATTEMPT,
  HARNESS_CAPTURE_STATUS_LABEL,
  HARNESS_CAPTURE_SUPPORT,
  HARNESS_RECORDER,
  formatCaptureScopeLabel,
} from './harnesses.js'

// Canonical state vocabulary (Task 16): the SAME names the wizard step-1,
// the dashboard panel, and the harness copy reference verbatim.
export const CAPTURE_STATES = Object.freeze(['off', 'install-pending', 'waiting', 'active'])

// #3513 §2 (epic #1714 decision #2: "the install runs in the agent prompt"):
// the dashboard owns STATUS + the off-switch, so the shared capture row renders
// this POINTER instead of the install recipe. The recipe itself is not deleted,
// but its LIVE carrier is NOT `HARNESS_INSTALL` — that constant is reference-only
// (#3802: zero live reads, its single reader sits inside the dead
// `LEGACY_WIZARD_ARCHIVED` block), so naming it here would send a future editor
// to patch copy no user receives. What actually installs the recorder is the
// agent prompt the connect step hands over: `wizardPromptText(...)` →
// `ONBOARDING_INSTRUCTIONS` → the served `tortoise-onboarding/SKILL.md` §5
// ("Capture setup — ask, then install in the prompt": `tortoise install <h>`).
// What the SETTINGS mount renders is `HARNESS_CAPTURE_INSTALL` (harnesses.js),
// in a collapsed manual-install disclosure, for a Settings-first user who never
// saw that prompt. Copy lives here so both mounts cannot drift into two
// different sentences (this module is the copy home; harnessStatusCard.jsx
// renders it and authors none).
export const CAPTURE_MANUAL_INSTALL_LABEL = 'Install manually'

// ── #14907 stage 4: the Settings rows are ACTIONS, not statuses ─────────────
//
// The row's two halves are (a) a plain state word — `Recording` /
// `No sessions yet` / `Off`, declared with the rest of the state vocabulary in
// `harnesses.js` so the derivation and its renders cannot drift — and (b) the
// ONE real action, as a sentence to give the agent, the same way every other
// step in this product works. **The user never types a command**: the Copy
// control carries the sentence, and the sentence carries the command, exactly
// as the connect prompts carry the MCP URL (the agent needs it, the user does
// not).
//
// WHY A SENTENCE AND NOT A SWITCH: the server cannot tell which app sent a
// session (the harness is the caller's own declaration, #3700), so a
// per-harness switch in Settings would be theatre — it would toggle a value the
// server attributes to whoever calls next. The action that actually works is
// local (`tortoise record on|off --harness <h>`, #14907 stage 5), so the row
// hands the user the means to run it where it must run.
//
// The wording is the spec's own (#14907 `Settings → Memory sources`), and the
// stop sentence is quoted verbatim — including its trailing clause, which is
// the promise `tortoise record off` keeps (it never touches the MCP config).
export const CAPTURE_ACTION_START =
  'Start recording Tortoise sessions on this machine.'
export const CAPTURE_ACTION_STOP =
  'Stop recording Tortoise sessions on this machine.'
export const CAPTURE_ACTION_START_BOTH =
  'Start recording Tortoise sessions (global and repo-only).'
export const CAPTURE_ACTION_START_REPO =
  'Start recording Tortoise sessions in that repository.'
export const CAPTURE_ACTION_START_REPOS =
  'Start recording Tortoise sessions in those repositories.'
export const CAPTURE_ACTION_STOP_REPO =
  'Stop recording Tortoise sessions in that repository.'
export const CAPTURE_ACTION_STOP_REPOS =
  'Stop recording Tortoise sessions in those repositories.'
export const CAPTURE_ACTION_STOP_BOTH =
  'Stop recording Tortoise sessions (global and repo-only).'

//: The verb the action sentence carries. Declared once so the sentence, the
//: legend under the rows and the CLI cannot spell it three ways.
export const CAPTURE_RECORD_VERB = 'tortoise record'

export const captureRecordCommand = (harness, mode) =>
  `${CAPTURE_RECORD_VERB} ${mode} --harness ${harness}`

const _repoScopePlural = (scope) => (scope?.workspaceCount ?? 0) > 1

function _repoActionLabel(mode, scope) {
  if (mode === 'off') {
    return _repoScopePlural(scope) ? CAPTURE_ACTION_STOP_REPOS : CAPTURE_ACTION_STOP_REPO
  }
  return _repoScopePlural(scope) ? CAPTURE_ACTION_START_REPOS : CAPTURE_ACTION_START_REPO
}

function _repoCopyTail(scope) {
  return _repoScopePlural(scope) ? ` for each of the ${scope.workspaceCount} repos` : ''
}

function _bothCopyTail(scope) {
  return _repoScopePlural(scope)
    ? `for each of the ${scope.workspaceCount} repos`
    : 'for the repo-only install'
}

//: The visible action sentence for a row, derived from the same mode + optional
//: scope (`captureScopeForHarness`) that `captureCopySentence` carries.
export function captureActionLabel(mode, scope = null) {
  if (scope?.kind === 'repo-only') return _repoActionLabel(mode, scope)
  if (mode !== 'off') {
    return scope?.kind === 'both' ? CAPTURE_ACTION_START_BOTH : CAPTURE_ACTION_START
  }
  if (scope?.kind === 'both') return CAPTURE_ACTION_STOP_BOTH
  return CAPTURE_ACTION_STOP
}

//: The COPIED sentence — the row's visible action plus the command the agent
//: runs. `mode` is 'on' | 'off'; `scope` is the optional output of
//: `captureScopeForHarness` (defaults to null for backward compatibility).
export function captureCopySentence(harness, mode, scope = null) {
  if (scope?.kind === 'repo-only') {
    const label = _repoActionLabel(mode, scope)
    const cmd = captureRecordCommand(harness, mode === 'off' ? 'off' : 'on')
    if (mode === 'off') {
      return `${label.slice(0, -1)}: run `
        + `\`${cmd} --scope workspace --dir <repo>\`${_repoCopyTail(scope)}. `
        + 'Leave the MCP connection in place.'
    }
    return `${label.slice(0, -1)}: run `
      + `\`${cmd} --scope workspace --dir <repo>\`${_repoCopyTail(scope)}.`
  }
  if (scope?.kind === 'both') {
    const globalCmd = captureRecordCommand(harness, mode === 'off' ? 'off' : 'on')
    const bothTail = _bothCopyTail(scope)
    if (mode === 'off') {
      return `${CAPTURE_ACTION_STOP_BOTH.slice(0, -1)}: run `
        + `\`${globalCmd}\` for global and `
        + `\`${globalCmd} --scope workspace --dir <repo>\` ${bothTail}. `
        + 'Leave the MCP connection in place.'
    }
    return `${CAPTURE_ACTION_START_BOTH.slice(0, -1)}: run `
      + `\`${globalCmd}\` for global and `
      + `\`${globalCmd} --scope workspace --dir <repo>\` ${bothTail}.`
  }
  if (mode === 'off') {
    const globalCmd = captureRecordCommand(harness, 'off')
    return `${CAPTURE_ACTION_STOP.slice(0, -1)}: run `
      + `\`${globalCmd}\`. `
      + 'Leave the MCP connection in place.'
  }
  return `${CAPTURE_ACTION_START.slice(0, -1)}: run `
    + `\`${captureRecordCommand(harness, 'on')}\`.`
}

//: The legend rendered UNDER the rows. It names the function, not the plumbing
//: (`hooks status` / `hooks upgrade` are internal diagnostics and never appear
//: in the interface), and it says who runs it. The placeholder is spelled
//: `<harness>` rather than the spec's `<h>`: on screen the one-letter form reads
//: as a truncation, while every COPIED sentence names the real id.
//: ⛔ "STARTS THE RECORDER", NOT "STARTS RECORDING" (#14907 stage 5 review
//: round 6, P2): on the three consent-gated seams the CLI refuses to claim
//: recording starts until the machine opts in (`TORTOISE_CAPTURE`), so a legend
//: that promised the outcome for all four rows would contradict the verb it is
//: describing — for claude, codex and cursor.
export const CAPTURE_RECORD_LEGEND =
  'Copy hands your agent the command: tortoise record on --harness <harness> '
  + 'starts the recorder on this machine, tortoise record off --harness <harness> '
  + 'stops it. When a row shows an install scope, the copied command follows it '
  + '(a repo-only install adds --scope workspace --dir <repo>).'

//: Copy control labels. Three states, so a refused clipboard write can never
//: read as a success (the #2935 contract the product's other copy buttons keep).
export const CAPTURE_COPY_LABEL = 'Copy'
export const CAPTURE_COPY_OK_LABEL = 'Copied'
export const CAPTURE_COPY_FAILED_LABEL = 'Copy failed'

// Per-harness capture status from onboarding state:
// - off            — the team's session_recording off-switch is not set
// - install-pending — recording on, NO server-visible install probe yet (the
//                     row states that honest state; the ONE action it offers is
//                     the START sentence — see `captureActionForHarness`)
// - waiting        — install probe seen (a server-visible install signal), no
//                    capture receipt yet (waiting shown only after a probe)
// - active         — a per-harness capture receipt is present
//                    (RECEIPT-AUTHORITATIVE: receipt wins over probe; a
//                    re-enable after decline resolves straight to active)
//
// #3700: neither `active` nor `waiting` means the server observed THIS harness.
// Both keys embed a harness the CALLER declared — `session_capture_receipt_<h>`
// (`body.harness` on a fresh session; on a re-capture the Session's STORED
// harness when it has one, and the current caller's declaration when it does
// not) and `install_probe_<h>` (`body.harness` on the probe POST) — and no
// credential→harness binding exists. What the server OBSERVES is that a
// credential reached it.
//
// ⛔ #14907 stage 4: the rows no longer carry a per-row "· harness reported by
// your agent" fragment (that constant is deleted). The owner's ruling is that a
// row is a plain state word plus one real ACTION, and the action is what makes
// the row honest on its own: `tortoise record on --harness claude` acts on the
// machine whose `--harness` it names, so the row no longer reads as an
// attribution claim that needed a caveat.
// ⛔ WHAT `active` IS, EXACTLY: a CAPTURE RECEIPT the server saw
// (`session_capture_receipt_<h>`), i.e. a PAST observation, rendered as the
// present-tense `Recording`. That is the owner-approved word (stage 4) and it is
// kept — but it is not live state, and `tortoise record off` (stage 5) is a
// LOCAL act that makes no API call, so IT does not clear this receipt. A user
// who just stopped recording therefore still sees `Recording` and is still
// offered the STOP action until one of the two SERVER-side conditions is met:
// the Organization's recording switch goes off (`session_recording` false ⇒
// `off`, checked before the receipt is read), or the last captured session for
// that harness is DELETED — `DELETE /v1/sessions/{id}` recomputes the bucket and
// clears an orphaned receipt (`hosted_api.py::_reconcile_capture_receipts`, the
// delete-side half of the T1-P12 invariant; reachable from this product's own
// Settings → Captured-sessions list). (A newer receipt does NOT clear it:
// `active` keys on the receipt's PRESENCE, not on its age.)
// ⛔ Do NOT “fix” that by guessing at the local state: the dashboard cannot stat
// the user's filesystem, so any local-truth claim here would be the #3502 class
// (advertising a fact we did not observe). The reconciling sentence lives where
// its readers are — `tortoise record off`'s OWN OUTPUT (it prints "If Settings →
// Memory sources still shows a session this machine filed, that row keeps showing
// the last session the server saw …") and the served
// SKILL's “Stopping” section.
// #14958 / #15764: returns true when `record_off_<h>` carries a server-stamped
// timestamp at or after every present receipt/probe timestamp. Handles both
// UTC `Z` and `+00:00` ISO strings via Date.parse; non-string truthy fixtures
// (e.g. boolean mocks without timestamps) do not get overridden.
function _recordedOffAfter(offAt, ...timestamps) {
  if (typeof offAt !== 'string' || !offAt) return false
  const offMs = Date.parse(offAt)
  for (const ts of timestamps) {
    if (!ts) continue
    if (typeof ts !== 'string') return false
    const tsMs = Date.parse(ts)
    if (Number.isNaN(offMs) || Number.isNaN(tsMs)) {
      if (ts > offAt) return false
    } else if (tsMs > offMs) {
      return false
    }
  }
  return true
}

export function captureStatusForHarness(state, harness) {
  if (!state) return 'off'
  if (!state.session_recording) return 'off'
  const receipt = state[`session_capture_receipt_${harness}`]
  const probe = state[`install_probe_${harness}`]
  const offAt = state[`record_off_${harness}`]
  if (_recordedOffAfter(offAt, receipt, probe)) return 'install-pending'
  if (receipt) return 'active'
  if (probe) return 'waiting'
  return 'install-pending'
}

// #14907: the RENDERED per-harness state word — the state vocabulary above (the
// stable API the derivation and its tests read) mapped through the shared label
// table in `harnesses.js`. The words are deliberately PLAIN (`Recording` /
// `No sessions yet` / `Off`), because the OWNER's complaint about this screen
// was precisely the jargon: "the harness shouldn't have random text like 'not
// observed' (no idea wtf that means)".
export function captureStatusLabelForHarness(state, harness) {
  return HARNESS_CAPTURE_STATUS_LABEL[captureStatusForHarness(state, harness)]
}

// #16076: per-harness active install scope derived from server-owned
// `probe_scopes[harness]` (`{ global: ts | null, workspaces: { [wid]: ts } }`).
// Filters each timestamp against `record_off_<harness>` via `_recordedOffAfter`
// so a newer stop clears stale scope entries. Returns `null` when absent or
// empty (backward-compatible before the server populates `probe_scopes`).
export function captureScopeForHarness(state, harness) {
  if (!state || !harness) return null
  const raw = state.probe_scopes?.[harness]
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const offAt = state[`record_off_${harness}`]
  const isScopeTs = (ts) =>
    typeof ts === 'string' && ts.length > 0 && !Number.isNaN(Date.parse(ts))
  const hasGlobal = isScopeTs(raw.global) && !_recordedOffAfter(offAt, raw.global)
  let workspaceCount = 0
  if (raw.workspaces && typeof raw.workspaces === 'object' && !Array.isArray(raw.workspaces)) {
    for (const ts of Object.values(raw.workspaces)) {
      if (isScopeTs(ts) && !_recordedOffAfter(offAt, ts)) {
        workspaceCount += 1
      }
    }
  }
  if (hasGlobal && workspaceCount > 0) return { kind: 'both', workspaceCount }
  if (hasGlobal) return { kind: 'global', workspaceCount: 0 }
  if (workspaceCount > 0) return { kind: 'repo-only', workspaceCount }
  return null
}

export function captureScopeLabelForHarness(state, harness) {
  return formatCaptureScopeLabel(captureScopeForHarness(state, harness))
}

// #14907: which ACTION a row offers, derived from the same status the state word
// reads. `null` means no action: an `off` row is the Organization switch being
// off (a local recorder verb cannot turn that back on — that is the switch above
// the list), and an unsupported harness has no recorder at all.
//
// `install-pending` AND `waiting` both offer START. `waiting` means an install
// probe was seen, so the recorder is probably already there — and that is fine:
// `tortoise record on` is idempotent and reports "already records on this machine
// — nothing to do", so the one action a row offers is never WRONG, only
// occasionally a no-op. Offering STOP there would be the false claim (a probe is
// a declaration, not a capture).
export function captureActionForHarness(state, harness) {
  if (!HARNESS_CAPTURE_SUPPORT[harness]) return null
  const status = captureStatusForHarness(state, harness)
  if (status === 'active') return 'off'
  if (status === 'install-pending' || status === 'waiting') return 'on'
  return null
}

// #3428 + #2937 (lane B3, owner-approved 2026-09-16 — option (a)): the
// onboarding success screen's capture sentence is a DERIVED claim, never an
// assertion. Before this existed the screen printed the present-tense
// "Tortoise is capturing your agent's sessions." to every harness on the
// strength of a click — the same defect class as the harness-connected
// checkpoint (#3428/#2937) and as #3502 (advertising a capability we did not
// install). Returns which sentence the screen is allowed to print:
//
//   'present' — a per-harness capture RECEIPT is present. This is the only
//               state in which the owner-approved present-tense sentence is
//               truthful: a receipt is a server-side fact that a capture
//               under an authenticated agent credential actually filed
//               (#1728 Task 16, receipt-authoritative). #3700: the receipt's
//               HARNESS is the caller's declaration (see
//               `captureStatusForHarness`), so the sentence may claim the
//               CAPTURE — which the server observed — and never the harness,
//               which it did not. (#14907 deleted the per-row attribution
//               fragment this used to point at: the row is a plain state word
//               plus one ACTION, and the action names the machine it acts on,
//               which is a better answer than a caveat.)
//   'future'  — the install PROBE has been observed server-side, so capture is
//               installed and has not fired yet (probe with no receipt). The
//               screen states what WILL happen. The PROBE is what makes the
//               future tense honest: an unobserved state can never reach it.
//               #3700: the probe's HARNESS is likewise caller-declared (see
//               `captureStatusForHarness`) — the server observed that an
//               install signal arrived, not which harness sent it.
//   'install-pending' — recording is on and the server has observed NOTHING for
//               this harness: no probe, no receipt (#3782). The screen must
//               render the honest nothing-observed state — the SAME
//               `No sessions yet` word Settings prints for this state
//               (#14907 replaced the old jargon) — never a promise. Collapsing this into 'future' is the #3782
//               defect: the success screen promised a capture the server never
//               saw while the same deployment's Settings contradicted it.
//   'none'    — print no capture sentence at all: the harness has no capture
//               install path, or the resolved status is `off` (the team's
//               recording off-switch, or no projection loaded yet).
// ── #14907 wave 3 (DECISION 12): PER-HARNESS CONNECTION EVIDENCE ───────────
//
// The harness step's status strip, its checkmarks and its advance warning all
// ask ONE question — "has this harness ever reached Tortoise?" — and this is the
// one place that answers it. It is deliberately NOT `captureStatusForHarness`:
// that derivation starts at the Organization's recording switch (`off` whenever
// `session_recording` is false), because it answers a DIFFERENT question ("are
// sessions being recorded"). A user who has connected their harness but turned
// recording off is connected, and this predicate must not deny it.
//
// WHAT COUNTS AS SEEN (owner-specified, DECISION 12; not invented here):
//   * a RECORDER harness (`HARNESS_RECORDER` — claude, codex, codexDesktop,
//     cursor, pi) whose projection carries an install probe
//     (`install_probe_<h>`) or a capture receipt (`session_capture_receipt_<h>`);
//   * ⛔ nothing else. NOT another harness's evidence (never infer one harness
//     from another), and NOT a self-reported client name: the MCP specification
//     says `clientInfo` is not verified and `tortoise/client_identity.py` already
//     refuses to trust a self-asserted `client_name` (consent fixation, #8218).
//     The OAuth attribution that would let Claude Web / Desktop / ChatGPT have a
//     TRUE checkmark is out of scope for this lane (PR body describes the seam).
//
// ⚠️ HONESTY, stated where the predicate lives rather than in a PR description:
// both keys embed a harness the CALLER declared (#3700) — no credential→harness
// binding exists — so "seen" means "a credential reached us and declared this
// harness", which is exactly what the product stores and the most the server can
// support. It is strictly stronger than a click and strictly weaker than a
// verified client identity.
//
// The LEAF is resolved to its RECORDER SEAM first (the #14918-cycle-20 lesson):
// the server writes `session_capture_receipt_codex`, never
// `session_capture_receipt_codexDesktop`, so asking with the leaf would read a
// key nothing writes — the defect that froze the old done screen for that leaf.
// ⛔ code-review P2: there is NO `|| harness` fallback, and there must not be.
// A leaf that IS its own seam is an entry in `HARNESS_RECORDER`, so the map
// lookup already returns it; a leaf with no entry returns `false` rather than
// reading a key the server never writes. (The comment here used to describe a
// fallback the code does not have.)
export function harnessConnectionEvidence(state, harness) {
  if (!state || !harness) return false
  const seam = HARNESS_RECORDER[harness]
  if (!seam) return false
  return Boolean(state[`install_probe_${seam}`] || state[`session_capture_receipt_${seam}`])
}

// ⚠️ #14907 wave 3 (code-review P2): NO PRODUCT CALLER — DECISION 12 deleted the
// done screen's capture-claim sentence, which was the only one. It is recorded
// rather than silently left behind because the PR's own rule is the opposite
// ("leaving it behind is how a deleted claim gets re-asserted by the next
// reader"). The removal is not a one-line deletion — its test blocks are the only
// readers of the claim VOCABULARY (`present`/`future`/`install-pending`/`none`) —
// so it is a small refactor in its own right, tracked on #14931 (commented there
// with this measurement: the seam/leaf domain fix and this function's fate are
// one decision, and deletion may be cheaper than a seam resolver).
// ⛔ Scope, corrected: `HARNESS_CAPTURE_SUPPORT` does NOT depend on this function —
// it is still read by `captureActionForHarness` (this file), `harnessStatusCard.jsx`
// and `harnesses.js`, so deleting `captureClaimForHarness` leaves that map live.
// Until #14931 lands it is DEAD CODE kept alive by its tests, and nothing may
// treat it as a live claim.
export function captureClaimForHarness(state, harness) {
  if (!HARNESS_CAPTURE_SUPPORT[harness]) return 'none'
  const status = captureStatusForHarness(state, harness)
  if (status === 'active') return 'present'          // capture observed; harness = agent self-report (#3700)
  if (status === 'waiting') return 'future'          // install signal observed; harness = agent self-report (#3700)
  if (status === 'install-pending') return 'install-pending'  // #3782: nothing observed
  return 'none'   // the team's off-switch — claim nothing
}

// #1927: the misled-user re-ask gate predicate (shouldShowReAsk) was removed
// with the SERVER policy gate — session_recording is default-ON (ToS-covered)
// and the dashboard toggle is a quiet off-switch, so there is no exactly-once
// re-ask to compute. Distinct from #3615's per-machine opt-in: this state can
// read as capture-capable while a given host has not opted in yet.
export function lastErrorForHarness(state, harness) {
  if (!state) return null
  return state[`session_capture_last_error_${harness}`] || null
}

// #3700: the per-harness FAILURE sub-line — the sibling of the status pill, and
// the same defect class: the harness in `session_capture_last_error_<h>` is a
// CALLER declaration — the REST capture resolves it `stored or claimed`
// (tortoise/hosted_api.py), and the MCP capture records the request's own
// `harness` (tortoise/mcp_server.py). It must not render as the harness whose
// attempt failed.
// This owns the state read and the null guard and delegates the WORDING to
// `HARNESS_CAPTURE_LAST_ATTEMPT` (harnesses.js), so no copy is authored here.
// The sentence carries NO attribution: it renders inside a `role="alert"` live
// region, where the failure must lead the announcement and stand alone. Like the
// state word, this line renders only for a SUPPORTED harness
// (`harnessStatusCard.jsx`), so an unsupported row makes no per-harness claim.
// Returns null when there is no recorded error, so callers can use it directly
// as the render guard.
export function captureErrorForHarness(state, harness) {
  const error = lastErrorForHarness(state, harness)
  if (!error) return null
  return HARNESS_CAPTURE_LAST_ATTEMPT(error)
}
