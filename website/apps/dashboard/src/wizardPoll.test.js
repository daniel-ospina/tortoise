// wizardPoll.test.js — the bounded-poll contract, driven on a fake clock.
//
// The properties here are BEHAVIOURAL on purpose. A previous round pinned the bound
// with source substrings (`HARNESS_PAGE_POLL_MAX = 30`, the guard's text) and every
// one of them stayed green while the cap check sat behind the in-flight guard and a
// read that never settled froze the poll and made the cap unreachable. "≤ N reads
// over time" is the property that makes the poll safe, and only a clock can state it.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { HARNESS_POLL, makeBoundedPoller } from './wizardPoll.js'

// The page ticks on a fixed 5 s interval and asks the poller whether it may read.
function run({ ms, neverSettles = false, settleAfterMs = 15000, max } = {}) {
  const poller = makeBoundedPoller(max === undefined ? undefined : { max })
  const reads = []
  let inflightSince = null
  for (let t = 0; t <= ms; t += 5000) {
    if (inflightSince !== null && t - inflightSince >= settleAfterMs) {
      poller.settle()          // the caller's settle bound — a hung read is abandoned
      inflightSince = null
    }
    if (!poller.tryStart(t)) continue
    reads.push(t)
    if (!neverSettles) {
      poller.settle()          // an ordinary read settles within the same tick
    } else {
      inflightSince = t
    }
  }
  return reads
}

test('#14907: the harness poll issues at most `max` reads, then goes silent', () => {
  const reads = run({ ms: 60 * 60 * 1000 })   // a full hour parked on the step
  assert.equal(reads.length, HARNESS_POLL.max,
    `an hour on the step must be ${HARNESS_POLL.max} reads, not one per 5 s — got ${reads.length}`)
  // …and the last one is a long way in, i.e. the gaps really grew.
  assert.ok(reads[reads.length - 1] > 10 * 60 * 1000,
    `the backoff must stretch the window (last read at ${reads[reads.length - 1]} ms)`)
})

test('#14907: a read that never settles cannot freeze the poll — the cap still lands', () => {
  // The measured failure: `inflight` stayed true forever, so the in-flight guard
  // short-circuited before the cap check and the interval re-woke every 5 s for the
  // rest of the visit with no read and no termination.
  const reads = run({ ms: 60 * 60 * 1000, neverSettles: true })
  assert.equal(reads.length, HARNESS_POLL.max,
    'the caller abandons a hung read after its settle bound, so the window still spends')
})

test('#14907: one read at a time — a second tick while a read is in flight is refused', () => {
  const poller = makeBoundedPoller()
  assert.equal(poller.tryStart(0), true, 'the first read starts')
  assert.equal(poller.tryStart(0), false, 'a second read must not stack on the first')
  poller.settle()
  assert.equal(poller.tryStart(1000), false, 'and the gap still applies after it settles')
})

test('#14907: every gap is at least the previous one, and never above the ceiling', () => {
  const poller = makeBoundedPoller()
  const at = []
  for (let t = 0; t < 10 * 60 * 1000 && !poller.exhausted; t += 1000) {
    if (poller.tryStart(t)) { at.push(t); poller.settle() }
  }
  const gaps = at.slice(1).map((t, i) => t - at[i])
  for (let i = 1; i < gaps.length; i++) {
    assert.ok(gaps[i] >= gaps[i - 1], `gap ${i} (${gaps[i]}) is smaller than the previous (${gaps[i - 1]})`)
  }
  assert.ok(Math.max(...gaps) <= HARNESS_POLL.ceiling,
    `a gap exceeded the ceiling: ${Math.max(...gaps)} > ${HARNESS_POLL.ceiling}`)
})
