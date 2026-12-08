// wizardPoll.js — the BOUNDED poll contract for the harness step's live evidence.
//
// WHY THIS IS A MODULE. The harness page polls `GET /v1/onboarding/state` so the
// picker's evidence ticks and a ticked harness's status strip can update while the
// user is on the page. Its STOP CONDITION cannot be its terminator — two review
// rounds established that:
//
//   * the Organization-wide edge (`serverHarnessConnected`) left a SECOND ticked
//     harness frozen: any org that already carries the edge never polled at all;
//   * "every recorder leaf has evidence" is UNSATISFIABLE — `install_probe_<h>` is
//     registered only for claude and pi (`tortoise/hosted_api.py`), so a ticked
//     cursor / codex can only be seen by a real capture receipt most users never
//     produce, and that population also silenced the picker's ticks in the initial
//     state where nothing is picked.
//
// So the lifetime is BOUNDED: at most `max` reads, a growing gap between them, one
// read in flight at a time.
//
// ⛔ AND THE BOUND IS OWNED HERE, not by the caller (review round 8). Two rounds of
// caller-side bookkeeping produced, in order, a cap that sat behind the in-flight
// guard (so a read that never settled made it unreachable) and then a shared settle
// timer with no read identity (so a straggler released a NEWER read's slot and two
// reads overlapped). A caller that must remember to release a slot is a caller that
// can forget; this module therefore
//   * ABANDONS a read that has not settled within `settleAfter` — evaluated on the
//     caller's next tick, so no timer of its own is needed — and
//   * hands each admitted read a TOKEN that `settle` must present, so a straggler
//     cannot release a slot it does not own,
// which makes `exhausted` reachable BY CONSTRUCTION: every admitted read either
// settles or is abandoned, and either way `ticks` advances.
//
// The behaviour is unit-tested on a fake clock (`wizardPoll.test.js`); source-text
// pins could not express "≤ N reads over time, even when every read hangs", and one
// of them stayed green over the very bug this replaces.
export const HARNESS_POLL = Object.freeze({
  max: 30,        // hard cap on reads per window
  base: 5000,     // the first gap, ms
  factor: 1.5,    // each gap grows by this
  ceiling: 30000, // …up to this
  settleAfter: 15000, // a read still in flight after this is abandoned
})

export function makeBoundedPoller(options = {}) {
  const max = options.max ?? HARNESS_POLL.max
  const base = options.base ?? HARNESS_POLL.base
  const factor = options.factor ?? HARNESS_POLL.factor
  const ceiling = options.ceiling ?? HARNESS_POLL.ceiling
  const settleAfter = options.settleAfter ?? HARNESS_POLL.settleAfter
  let gap = base
  let ticks = 0
  let nextAt = 0
  let seq = 0
  let live = 0          // the token of the read currently holding the slot (0 = free)
  let liveSince = 0

  return {
    /**
     * Admit one read at `now` (ms), or refuse.
     *
     * Returns the read's TOKEN on admission, 0 on refusal — pass it back to
     * `settle(token)` when the read finishes (or is abandoned).
     */
    tryStart(now) {
      if (ticks >= max) return 0
      if (live) {
        if (now - liveSince < settleAfter) return 0   // still in flight, still young
        live = 0                                      // abandoned — the slot frees
      }
      if (now < nextAt) return 0
      ticks += 1
      live = ++seq
      liveSince = now
      gap = Math.min(Math.round(gap * factor), ceiling)
      nextAt = now + gap
      return live
    },
    /**
     * Release the slot held by `token`. A token that is not the live one is a
     * STRAGGLER (a read the poller already abandoned): it must not free a newer
     * read's slot, and it does not.
     */
    settle(token) {
      if (token && token === live) live = 0
    },
    /** True once the window is spent — the caller may stop its timer. */
    get exhausted() { return ticks >= max },
    /** Read count so far (tests and diagnostics). */
    get reads() { return ticks },
  }
}
