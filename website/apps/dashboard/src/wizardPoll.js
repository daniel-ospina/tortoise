// wizardPoll.js — the BOUNDED poll contract for the harness step's live evidence.
//
// WHY THIS IS A MODULE. The harness page polls `GET /v1/onboarding/state` so the
// picker's evidence ticks and a ticked harness's status strip can update while the
// user is on the page. Two rounds of review found that its STOP CONDITION cannot be
// its terminator:
//
//   * the Organization-wide edge (`serverHarnessConnected`) left a SECOND ticked
//     harness frozen — any org that already carries the edge never polled at all;
//   * "every recorder leaf has evidence" is UNSATISFIABLE — `install_probe_<h>` is
//     registered only for claude and pi (`tortoise/hosted_api.py`), so a ticked
//     cursor / codex can only be seen by a real capture receipt most users never
//     produce, and that population also silenced the picker's ticks in the initial
//     state where nothing is picked.
//
// So the lifetime is BOUNDED instead: a hard cap on reads, a growing gap between
// them, and one read in flight at a time. The schedule lives here, as pure state,
// because the only honest way to pin "≤ N reads, then silence, even when a read
// never settles" is to drive it on a fake clock — a source-substring pin certifies
// the arrangement, not the behaviour (review round 7: the cap check sat AFTER the
// in-flight guard, so a read that never settled made the cap unreachable, and every
// substring pin stayed green).
//
// The caller owns the timer and the settle bound (a hung `fetch` must not hold the
// guard forever); this module owns only the decision "may another read start now".
export const HARNESS_POLL = Object.freeze({
  max: 30,        // hard cap on reads per window
  base: 5000,     // the first gap, ms
  factor: 1.5,    // each gap grows by this
  ceiling: 30000, // …up to this
})

export function makeBoundedPoller(options = {}) {
  const max = options.max ?? HARNESS_POLL.max
  const factor = options.factor ?? HARNESS_POLL.factor
  const ceiling = options.ceiling ?? HARNESS_POLL.ceiling
  let gap = options.base ?? HARNESS_POLL.base
  let ticks = 0
  let nextAt = 0
  let inflight = false

  return {
    /**
     * True when a read may start at `now` (ms). Admits at most `max` reads, never
     * two at once, and never sooner than the current gap.
     *
     * ⛔ ORDER IS LOAD-BEARING: the cap is checked FIRST. Behind the in-flight
     * guard it could not be reached while a read was stuck, which is exactly the
     * case it exists for.
     */
    tryStart(now) {
      if (ticks >= max) return false
      if (inflight) return false
      if (now < nextAt) return false
      ticks += 1
      inflight = true
      gap = Math.min(Math.round(gap * factor), ceiling)
      nextAt = now + gap
      return true
    },
    /** The read finished (or was abandoned). Either way the slot is free again. */
    settle() { inflight = false },
    /** True once the window is spent — the caller may stop its timer. */
    get exhausted() { return ticks >= max },
    get ticks() { return ticks },
    get inflight() { return inflight },
  }
}
