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
} from './harnesses.js'

// Canonical state vocabulary (Task 16): the SAME names the wizard step-1,
// the dashboard panel, and the harness copy reference verbatim.
export const CAPTURE_STATES = Object.freeze(['off', 'install-pending', 'waiting', 'active'])

// #3513 §2 (epic #1714 decision #2: "the install runs in the agent prompt"):
// the dashboard owns STATUS + the off-switch, so the shared capture row does not
// render the install RECIPE. Until #14907 that slot held a POINTER ("your agent
// installs the recorder…"); #14907 replaced it with the ACTION SENTENCE below —
// the same shape every other step in this product uses, and it carries the verb
// the agent needs instead of describing where the verb lives. The recipe itself
// is not deleted: its LIVE carrier is NOT `HARNESS_INSTALL` (that constant is
// reference-only, #3802 — zero live reads, its single reader sits inside the dead
// `LEGACY_WIZARD_ARCHIVED` block), it is `HARNESS_CAPTURE_INSTALL` (harnesses.js)
// rendered by the SETTINGS mount's collapsed manual-install disclosure in
// `harnessStatusCard.jsx`, for a Settings-first user who never saw the agent
// prompt. Copy lives here so the surfaces cannot drift into two different
// sentences (this module is the copy home; harnessStatusCard.jsx renders it and
// authors none). What actually installs the recorder is the agent prompt the
// connect step hands over: `wizardPromptText(...)` → `ONBOARDING_INSTRUCTIONS` →
// the served `tortoise-onboarding/SKILL.md` §5.
//
// #3513 §2 (review P2): the manual-install disclosure's own LABEL is user-visible
// copy too, so it lives here beside the row's other strings —
// otherwise the sentence has two homes, the "this module authors no copy"
// contract is broken by the one line under it, and a test can only assert the
// card's literal back at itself. The DOM lane reads THIS constant.
export const CAPTURE_MANUAL_INSTALL_LABEL = 'Install manually'

// Per-harness capture status from onboarding state:
// - off            — the team's session_recording off-switch is not set
// - install-pending — recording on, NO server-visible install probe yet (the
//                     row states that honest state and renders the "start
//                     recording" ACTION SENTENCE — see
//                     captureRecordSentenceForHarness; only the SETTINGS mount
//                     carries the manual recipe, collapsed)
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
// credential reached it; the harness attribution is a self-report. These state
// words stay plain.
export function captureStatusForHarness(state, harness) {
  if (!state) return 'off'
  if (!state.session_recording) return 'off'
  if (state[`session_capture_receipt_${harness}`]) return 'active'
  if (state[`install_probe_${harness}`]) return 'waiting'
  return 'install-pending'
}

// #3700: the RENDERED per-harness status word — the state vocabulary above
// (the stable API the derivation and its tests read) mapped through the shared
// label table in harnesses.js. The words are deliberately PLAIN: the
// attribution belongs to the harness, not to the state, so it is not baked into
// a state word (where it would read as though the STATE were agent-reported).
export function captureStatusLabelForHarness(state, harness) {
  return HARNESS_CAPTURE_STATUS_LABEL[captureStatusForHarness(state, harness)]
}

// ── #14907: the row's own vocabulary ───────────────────────────────────────
//
// THE ROW SAYS ONE PLAIN STATE WORD AND OFFERS ONE REAL ACTION. #3700's
// attribution ("· harness reported by your agent") is DELETED — the owner's live
// review of this page read it as noise, and the disclosure was answering a
// question ("was this harness verified?") that no user of this panel is asking.
// What a user asks here is "is it recording, and what do I do about it".
// The rendering half of this contract lives in `harnessStatusCard.jsx`, which
// renders these values and authors none of them.

// The rendered STATE WORDS. Two internal states collapse into one word on
// purpose: `install-pending` (nothing reached the server) and `waiting` (an
// install beacon reached it, no capture yet) are the same fact to a reader —
// nothing has been filed yet — and the owner's complaint about this panel was
// precisely that its words meant nothing ("not observed"). "Did we see the
// install beacon" is a diagnostic, and diagnostics stay in `tortoise hooks
// status`, never in the interface.
//
// `captureStatusForHarness` (the canonical 4-state derivation) is unchanged and
// still the ONE decision; this table only chooses the words, so a new state can
// never appear with no word (the lookup is total over CAPTURE_STATES — pinned by
// captureStatus.test.js).
export const CAPTURE_ROW_STATE_WORD = Object.freeze({
  off: 'Off',
  'install-pending': 'No sessions yet',
  waiting: 'No sessions yet',
  active: 'Recording',
})

export function captureRowStateWordForHarness(state, harness) {
  return CAPTURE_ROW_STATE_WORD[captureStatusForHarness(state, harness)]
}

// ⛔ THE ACTION IS A SENTENCE TO HAND THE AGENT, NEVER A COMMAND SHOWN TO THE
// USER (#14907). Every other step in this product works that way — the connect
// step's prompts carry the MCP URL and the agent runs them — and this panel is
// the only place a user learns how to change recording after setup. So the row
// renders prose with the command INSIDE it, and the Copy control copies the
// whole sentence: the human never types a shell command, and the agent receives
// the verb it needs (`tortoise record off --harness <h>`) with its blast radius
// stated in the same breath ("leave the MCP connection in place").
//
// The verb is `record`, never `hooks upgrade` / `hooks status` — those are
// internal diagnostics and never appear in the interface.
export const CAPTURE_RECORD_STOP_SENTENCE = (harness) =>
  `Stop recording Tortoise sessions on this machine: run \`tortoise record off --harness ${harness}\`. Leave the MCP connection in place.`

export const CAPTURE_RECORD_START_SENTENCE = (harness) =>
  `Start recording Tortoise sessions on this machine: run \`tortoise record on --harness ${harness}\`. Leave the MCP connection in place.`

//: The Copy control's visible label. The accessible name JOINS this to the row's
//: name group (`aria-labelledby`), the same way the manual-install summary does,
//: so four controls are distinguishable without losing the visible word (WCAG
//: 2.5.3 Label in Name).
export const CAPTURE_RECORD_COPY_LABEL = 'Copy'

//: The clipboard outcome words, from the #2935 rule: the label may only claim
//: success for a write that RESOLVED.
export const CAPTURE_RECORD_COPIED_LABEL = 'Copied'
export const CAPTURE_RECORD_COPY_FAILED_LABEL = 'Copy failed'
export const CAPTURE_RECORD_COPY_FAILED_NOTE =
  'Your browser blocked the clipboard — select the sentence above and copy it by hand.'

// The action's DISCRIMINATOR is not the state word. `waiting` (a beacon arrived,
// nothing captured yet) renders "No sessions yet" like `install-pending`, but a
// recorder IS installed on the machine, so telling the agent to start one would
// install what is already there. So the question the action asks is the one it
// can act on — "has a recorder for this harness ever reached us?" — and a user
// whose recorder is installed but silent is offered STOP.
//
// ⛔ "EVER" IS THE LIMIT OF THIS DERIVATION, not a figure of speech (#14935
// review cycle 3, P2 — OPEN, awaiting a product decision). Both keys are
// MONOTONIC and `tortoise record off` is a LOCAL act that makes no server write,
// so after a user stops recording this row still offers STOP — a sentence that
// has become a no-op — and the `record on` sentence (the only place that verb is
// ever shown) becomes unreachable. The mirror gap exists too: only the claude
// and pi seams write an install PROBE, so an installed-but-silent
// codex/cursor/openclaw recorder reads `install-pending` and is offered START.
// Neither gap is fixable from this module: the first needs a server-side
// "recording off" fact (or this verb rendered as a toggle), the second needs
// those seams to write a probe. Both are PRODUCT decisions on #14935, not word
// choices here — do not "fix" this comment by re-asserting that STOP is true.
export function captureRecorderObservedForHarness(state, harness) {
  if (!state) return false
  return !!(state[`session_capture_receipt_${harness}`]
    || state[`install_probe_${harness}`])
}

//: The sentence the row renders, or `null` for a harness with no recorder at all
//: (Claude Desktop / Web, ChatGPT): those rows get one plain reason and NO
//: control — a button that cannot act is the "looks clickable and does nothing"
//: defect this panel was rebuilt to remove.
export function captureRecordSentenceForHarness(state, harness) {
  if (!HARNESS_CAPTURE_SUPPORT[harness]) return null
  return captureRecorderObservedForHarness(state, harness)
    ? CAPTURE_RECORD_STOP_SENTENCE(harness)
    : CAPTURE_RECORD_START_SENTENCE(harness)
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
//               which it did not. (There is no row caveat any more: #14907
//               deleted the attribution rather than keep a disclosure nobody
//               read — so the sentence itself never names a harness on the
//               server's behalf.)
//   'future'  — the install PROBE has been observed server-side, so capture is
//               installed and has not fired yet (probe with no receipt). The
//               screen states what WILL happen. The PROBE is what makes the
//               future tense honest: an unobserved state can never reach it.
//               #3700: the probe's HARNESS is likewise caller-declared (see
//               `captureStatusForHarness`) — the server observed that an
//               install signal arrived, not which harness sent it.
//   'install-pending' — recording is on and the server has observed NOTHING for
//               this harness: no probe, no receipt (#3782). The screen must
//               render the honest nothing-observed state — never a promise.
//               Collapsing this into 'future' is the #3782 defect: the success
//               screen promised a capture the server never saw while the same
//               deployment's Settings contradicted it. ⛔ #14935 review (P2): the
//               done sentence uses the Settings row's OWN words (`No sessions yet`,
//               in `CAPTURE_ROW_STATE_WORD`), claims only what this state observed
//               (nothing), and defers the ACTION to the row that carries it — two
//               vocabularies for one state was the owner's complaint, not a way to
//               answer it, and naming a cause it cannot know was the second one.
//   'none'    — print no capture sentence at all: the harness has no capture
//               install path, or the resolved status is `off` (the team's
//               recording off-switch, or no projection loaded yet).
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
// The sentence renders inside a `role="alert"` live region, where the failure
// must lead the announcement and stand alone — none of the row's other prose
// belongs inside it. Like the pill, this line renders only for a SUPPORTED
// harness (the row's `supported` gate).
// Returns null when there is no recorded error, so callers can use it directly
// as the render guard.
export function captureErrorForHarness(state, harness) {
  const error = lastErrorForHarness(state, harness)
  if (!error) return null
  return HARNESS_CAPTURE_LAST_ATTEMPT(error)
}
