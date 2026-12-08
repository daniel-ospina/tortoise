// wizardPoll.test.js — the bounded-poll contract, driven on a fake clock.
//
// These properties are BEHAVIOURAL on purpose. Earlier rounds pinned the bound with
// source substrings and with caller-side bookkeeping; the substrings stayed green
// over a cap that sat behind the in-flight guard, and the caller's shared settle
// timer let a straggler release a newer read's slot. "≤ N reads over time, even when
// every read hangs" is the property that makes the poll safe, and only a clock can
// state it.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { HARNESS_POLL, makeBoundedPoller } from './wizardPoll.js'

// Drive the page's 5 s tick. `settle: 'never'` models a `fetch` that never answers
// (nothing ever calls settle); `settle: 'late'` models a straggler that answers long
// after it was abandoned.
function run({ ms, settle = 'now', settleAfter, max } = {}) {
  const poller = makeBoundedPoller({
    ...(max === undefined ? {} : { max }),
    ...(settleAfter === undefined ? {} : { settleAfter }),
  })
  const reads = []
  const outstanding = []   // tokens not yet settled
  let maxConcurrent = 0
  for (let t = 0; t <= ms; t += 5000) {
    if (settle === 'late') {
      // A straggler answers 40 s after it started — well past the abandon window.
      for (let i = outstanding.length - 1; i >= 0; i--) {
        if (t - outstanding[i].at >= 40000) {
          poller.settle(outstanding[i].token)
          outstanding.splice(i, 1)
        }
      }
    }
    const token = poller.tryStart(t)
    if (!token) continue
    reads.push(t)
    if (settle === 'now') {
      poller.settle(token)
    } else {
      outstanding.push({ token, at: t })
    }
    maxConcurrent = Math.max(maxConcurrent, outstanding.length + (settle === 'now' ? 0 : 0))
  }
  return { reads, maxConcurrent, poller }
}

test('#14907: the harness poll issues at most `max` reads, then goes silent', () => {
  const { reads, poller } = run({ ms: 60 * 60 * 1000 })   // a full hour on the step
  assert.equal(reads.length, HARNESS_POLL.max,
    `an hour on the step must be ${HARNESS_POLL.max} reads, not one per 5 s — got ${reads.length}`)
  assert.equal(poller.exhausted, true, 'and the window reports itself spent')
  assert.ok(reads[reads.length - 1] > 10 * 60 * 1000,
    `the backoff must stretch the window (last read at ${reads[reads.length - 1]} ms)`)
})

test('#14907: a read that never settles cannot freeze the poll — the cap still lands', () => {
  // The measured failure mode from two rounds: `inflight` stayed true forever, so the
  // in-flight guard short-circuited before the cap check and the poll never
  // terminated. Here NOTHING ever settles: the module must abandon each read itself.
  const { reads, poller } = run({ ms: 60 * 60 * 1000, settle: 'never' })
  assert.equal(reads.length, HARNESS_POLL.max,
    'without a single settle the window must still spend — abandonment is the module\'s job')
  assert.equal(poller.exhausted, true)
})

test('#14907: a straggler cannot release a newer read\'s slot', () => {
  // Round 8's bug: one shared settle timer with no read identity let a read abandoned
  // at 15 s (answering at 40 s) settle the slot of the read that started after it, so
  // two reads ran at once and the abandonment bound was lost.
  const poller = makeBoundedPoller()
  const first = poller.tryStart(0)
  assert.ok(first > 0, 'the first read is admitted')
  const second = poller.tryStart(20000)   // the first is abandoned at 15 s, slot frees
  assert.ok(second > 0 && second !== first, 'a later read is admitted with its own token')
  poller.settle(first)                    // the straggler answers now
  assert.equal(poller.tryStart(22000), 0,
    'the straggler must NOT free the live read\'s slot — a second read cannot start')
  poller.settle(second)
  assert.ok(poller.tryStart(80000) > 0, 'and once the OWNER settles, the next read is admitted')
})

test('#14907: one read at a time, and the gap still applies after it settles', () => {
  const poller = makeBoundedPoller()
  assert.ok(poller.tryStart(0) > 0, 'the first read starts')
  assert.equal(poller.tryStart(0), 0, 'a second read must not stack on the first')
  const t = poller.tryStart(1000)
  assert.equal(t, 0, 'and the gap still applies after it settles')
})

test('#14907: every gap is at least the previous one, and never above the ceiling', () => {
  const poller = makeBoundedPoller()
  const at = []
  for (let t = 0; t < 10 * 60 * 1000 && !poller.exhausted; t += 1000) {
    const token = poller.tryStart(t)
    if (token) { at.push(t); poller.settle(token) }
  }
  const gaps = at.slice(1).map((t, i) => t - at[i])
  for (let i = 1; i < gaps.length; i++) {
    assert.ok(gaps[i] >= gaps[i - 1], `gap ${i} (${gaps[i]}) is smaller than the previous (${gaps[i - 1]})`)
  }
  assert.ok(Math.max(...gaps) <= HARNESS_POLL.ceiling,
    `a gap exceeded the ceiling: ${Math.max(...gaps)} > ${HARNESS_POLL.ceiling}`)
})
