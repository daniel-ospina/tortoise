// #14907 — the not-connected vocabulary, after the observation phrases were
// DELETED from the product.
//
// This module used to export "No connection observed yet" and its paused
// variant, shared by the wizard's last page and the Overview's connection card.
// Both are gone (owner direction): they reported an internal fact in internal
// words and named no action. What is left is the POSITIVE observation predicate
// below — which the two surfaces still share, because the divergence that
// created this module was two surfaces stating one condition differently, and
// the fix for that is one predicate, not one sentence.
//
// Each surface now states the negative arm in its own words, because they are
// different surfaces with different jobs:
//   * the HARNESS step's status strip names the per-harness observation —
//     `harnessNotSeenLine(<harness>)` — and it is the only surface that makes a
//     connection claim while a connection is being set up (DECISION 12).
//   * the Overview card names the outstanding SETUP — `Finish setup` — with the
//     detail pointing at Settings → Setup guide.
// ⛔ #14907 wave 3 (code-review P2): the wizard's LAST page used to be the first
// bullet — `Finish connecting in <harness>`. DECISION 12 replaced that page with a
// success screen that names no harness and states neither arm, which is why the
// connection statement lives on the harness step now. `FINISH_CONNECTING` and its
// `<harness>` suffix are deleted (wizardFlow.js records the deletion).
// The ban is asserted in overview.test.js: neither phrase may come back.

// The Overview card's negative arm. Short, actionable, and it names the action
// rather than the absent observation.
export const FINISH_SETUP = 'Finish setup'

// The same arm's DETAIL line, mid-sentence, for the Setup-guide next-action
// element. It states what has not happened (the agent has not CONFIRMED the
// connection — the `harness-connected` edge) without asserting that nothing was
// filed: a captured-session Organization can have memories while the edge is
// absent.
export const NOT_YET_CONFIRMED = "your agent hasn't confirmed the connection yet"

// #4646 — the OBSERVED-CONNECTION predicate: the positive half of the SAME
// server fact the phrase above reports the absence of. The wizard's step-3
// heading and the Overview's connection card must not each re-decide it. The
// edge is what the server OBSERVED — it is filed off a server-observed agent
// write (#3670) — while a completion verdict is a different thing. The card
// ADDITIONALLY OR'd in `status === 'complete' || onboarding_complete === true`
// on top of the edge check (it did not replace it), and that extra inference is
// FALSE for the grandfathered population: `resolve_wire_completion`'s
// grandfather branch reaches wire completion with ZERO agent step edges
// (`tortoise/onboarding/state.py`), so the card said "Connected ✓" while the
// wizard said "No connection observed yet" for one and the same Organization.
//
// `Array.isArray` is DEFENSIVE, not the load-bearing guard it once looked like:
// a graph-down projection serves the literal `'unavailable'` for
// `completed_steps`, and `'unavailable'.includes('harness-connected')` is
// already false — so the marker's absence, not the type check, is what protects
// that read today. The type check is kept because it is the invariant that must
// hold whatever the server serves (a string, object or null must never be
// scanned as a step set), and it IS load-bearing for `null`/absent state.
export const HARNESS_CONNECTED_STEP = 'harness-connected'

export function harnessConnectionObserved(state) {
  return Array.isArray(state && state.completed_steps)
    && state.completed_steps.includes(HARNESS_CONNECTED_STEP)
}

// ── #14907 wave 3 (DECISION 12/13): the HARNESS STEP's two sentences ────────
//
// One predicate supplies the FACT (below); these two turn it into the line the
// user reads, and they live here so the same words appear wherever that fact is
// reported — the status strip under the blocks AND the advance warning's
// heading. Authoring them twice is how the two drift.
//
// ⚠️ WHAT "JUST CALLED" IS, EXACTLY. The owner's copy (DECISION 12) says
// "just called", and it is kept verbatim. The evidence behind it is a per-harness
// install probe or capture receipt — a PAST observation, not a live one — so the
// word "just" is an affordance, not a measurement: a user who connected an hour
// ago and is still on this page reads the same line. The alternative wording
// ("has called") was rejected because it loses the one thing the line is for
// (telling the user their action worked, now). The claim the page must never
// make — that the harness is connected RIGHT NOW — is not made anywhere.
export const harnessSeenLine = (name) => `Success. ${name} just called Tortoise.`
export const harnessNotSeenLine = (name) => `We haven't seen ${name} call Tortoise yet.`

// A comma/or list of harness names for the one place several can be pending at
// once (the advance warning, now that the picker is a checklist). Plain and
// deterministic: 1 → "A", 2 → "A or B", 3 → "A, B or C". It never invents a
// collective noun ("your agents"), because the sentence around it names
// individual harnesses.
export function harnessNameList(names) {
  const list = (Array.isArray(names) ? names : []).filter(Boolean)
  if (list.length === 0) return ''
  if (list.length === 1) return list[0]
  return `${list.slice(0, -1).join(', ')} or ${list[list.length - 1]}`
}
