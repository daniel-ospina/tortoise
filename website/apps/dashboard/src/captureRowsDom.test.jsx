// captureRowsDom.test.jsx — the DOM-level half of #14907 stage 4 (and the
// surviving half of #4915's lane).
//
// WHY THIS FILE EXISTS. The Settings → Memory sources rows are the ONE place a
// user can stop recording later, and the whole stage is a RENDER claim: a plain
// state word, one real action, and a Copy control that hands the agent a
// command the CLI actually has. `main.jsx` is the whole application (browser
// globals, live session, CSS) and no unit test can import it, so a static
// source pin cannot tell whether the row RENDERS — #4915's review history is
// the record of a source pin being walked round six times (a literal in the
// fragment's place, a prefix-matching binding, a shadowing declaration, a
// comment holding the text, a mid-file swallow, CSS hiding the node).
//
// WHAT THIS FILE PINS, by RENDERING the shipped component into a real document
// (`HarnessStatusCard`):
//   1. the three state words the owner asked for — `Recording`, `No sessions
//      yet`, `Off` — and that the two REMOVED strings ("not yet observed",
//      "installed — waiting for first capture") cannot come back;
//   2. the ONE action per row, as a sentence, and that the `off` row and every
//      can't-record row render NO control;
//   3. the COPY CONTROL: what it actually puts on the clipboard (the sentence
//      WITH the command), that a refused clipboard write says so instead of
//      reading as a success, and that its accessible name identifies its own
//      row (four identical "Copy" controls would be the ambiguity #3700
//      exists to remove);
//   4. the deleted attribution fragment is gone from the rendered row, and the
//      per-harness FAILURE alert still renders and is still described by its
//      row's name group;
//   5. the surface split (epic #1714 decision #2) — the manual-install recipe
//      is a COLLAPSED `<details>` on Settings and never on an undeclared
//      surface; each summary names its own harness;
//   6. the legend under the list names the FUNCTION (`tortoise record …`), and
//      no internal diagnostic (`hooks status` / `hooks upgrade`) reaches the
//      interface.
//
// WHAT IT IS NOT. It renders the COMPONENT with fabricated props — it cannot
// see that `main.jsx` still mounts it, nor CSS that only applies under a parent
// the card does not render itself. The mount is pinned separately, by
// `integrationsGridRender.test.js`'s mount assertions (it reads `main.jsx`: the
// ONE `<HarnessStatusCard …>` count, and that it carries BOTH `state={state}`
// and `surface={surface}`) — NOT by
// `wizardArchived.test.js`, whose census is over COPY-CONSTANT reads and which
// never mentions this component (`grep -c HarnessStatusCard` → 0).
//      ⛔ That sentence was FALSE once, and this comment is the record of it
//      (#14907 review, fresh context, mutation-proven): the mount pins came
//      from the deleted `harnessDisclosureTripwire.test.js` and nothing carried
//      them, so `integrationsGridRender.test.js` pinned only `surface` — a
//      mount that dropped `state={state}` rendered every row `off` with no
//      Copy control and left 210/210 dashboard tests green. The two pins were
//      added there; if one is ever removed, delete this claim with it.
//
// Runner: vitest + jsdom. The lane reaches CI THROUGH the package's primary
// command — `src/domSuite.test.js` (a `node:test` file, inside
// `node --test src/*.test.js`) runs this suite and reds if any file here is not
// collected or does not pass. `npm run test:dom` runs it directly.
import { test, afterEach, vi } from 'vitest'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import React from 'react'
import { render, cleanup, act } from '@testing-library/react'

const here = dirname(fileURLToPath(import.meta.url))

import { HarnessStatusCard } from './harnessStatusCard.jsx'
import {
  HARNESS_CAPTURE_INSTALL,
  HARNESS_CAPTURE_REASON,
  HARNESS_CAPTURE_STATUS_LABEL,
  HARNESS_CAPTURE_SUPPORT,
  HARNESS_NAMES,
  HARNESS_ORDER,
} from './harnesses.js'
import {
  CAPTURE_ACTION_START,
  CAPTURE_ACTION_START_BOTH,
  CAPTURE_ACTION_START_REPOS,
  CAPTURE_ACTION_STOP,
  CAPTURE_ACTION_STOP_BOTH,
  CAPTURE_ACTION_STOP_REPO,
  CAPTURE_ACTION_STOP_REPOS,
  CAPTURE_COPY_FAILED_LABEL,
  CAPTURE_COPY_LABEL,
  CAPTURE_COPY_OK_LABEL,
  CAPTURE_MANUAL_INSTALL_LABEL,
  CAPTURE_RECORD_LEGEND,
  captureCopySentence,
  captureRecordCommand,
  captureStatusForHarness,
} from './captureStatus.js'

// The shipped stylesheet, loaded into the jsdom document (vite.config.js sets
// `test.css: true`). Without it the visibility assertion below would read the
// default computed style and could not observe a hiding rule.
import './index.css'

// A supported harness with a live capture seam, and an unsupported one (no
// install path — the row renders its reason). Both are read from the tables
// with the precondition asserted, so a table change fails loudly here instead
// of silently re-pointing the test at the wrong row class.
const SUPPORTED = 'claude'
const UNSUPPORTED = HARNESS_ORDER.find((h) => !HARNESS_CAPTURE_SUPPORT[h])

const norm = (s) => s.replace(/\s+/g, ' ').trim()

// ⛔ A BARE TICK IS NOT A SETTLE — measured under load (#14907 review round 6).
// `button.click()` starts an ASYNCHRONOUS handler (`copy` awaits the clipboard
// write), and a single `setTimeout(resolve, 0)` can land BEFORE React commits the
// outcome. The region then reads `''` — the leading `setAnnounce('')` rendered,
// the outcome did not — which is exactly how `a re-press INSIDE the flash window`
// flaked inside the parallel DOM lane (2 of ~8 full runs, same assertion, same
// empty string). Polling removes the race without weakening the assertion: the
// condition is still required, just allowed to converge. The bound is 400 ms per
// wait — two waits are 800 ms, comfortably INSIDE the 1600 ms flash window, so a
// run slow enough to expire the window still reds the precondition assert below
// rather than passing vacuously.
const waitUntil = async (assertion, what, timeout = 400) => {
  const deadline = Date.now() + timeout
  for (;;) {
    try {
      return assertion()
    } catch (err) {
      if (Date.now() >= deadline) throw new Error(`${what} (within ${timeout} ms): ${err.message}`)
      await new Promise((resolve) => setTimeout(resolve, 5))
    }
  }
}

// The INVERSE primitive, for the one arm that asserts an ABSENCE (#14959 review P3):
// `waitUntil` resolves as soon as its condition holds, so it cannot see a LATE
// write — the condition is already true when the damage has not landed yet. `stays`
// re-asserts over a bounded window and throws on the first violation, which is the
// only shape that can catch a stale continuation overwriting a committed outcome.
// It is a window, not a settle: the residual is stated at its one call site.
const stays = async (assertion, what, window = 100) => {
  const deadline = Date.now() + window
  for (;;) {
    try {
      assertion()
    } catch (err) {
      throw new Error(`${what} (held for ${window} ms): ${err.message}`)
    }
    if (Date.now() >= deadline) return
    await new Promise((resolve) => setTimeout(resolve, 5))
  }
}

const rowOf = (container, h) => container.querySelector(`#harness-note-${h}`).closest('.harness-status')
const accessibleName = (el, container) => {
  // HTML-AAM: `aria-labelledby` targets when present, else the text content.
  const ids = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
  if (!ids.length) return norm(el.textContent)
  return norm(ids.map((id) => {
    const target = container.querySelector(`#${id}`)
    assert.ok(target, `aria-labelledby="${id}" must resolve inside THIS render`)
    return target.textContent
  }).join(' '))
}

// A clipboard stub we control. jsdom has no `navigator.clipboard`, and the
// point of the Copy assertions is WHAT the user's agent receives — so the stub
// records the payload rather than mocking `writeText` to a no-op.
let lastCopied = null
let clipboardFails = false
Object.defineProperty(globalThis.navigator, 'clipboard', {
  configurable: true,
  value: {
    writeText: async (text) => {
      if (clipboardFails) throw new Error('clipboard refused')
      lastCopied = text
    },
  },
})
afterEach(() => {
  cleanup()
  lastCopied = null
  clipboardFails = false
})

test('#14907 precondition: the loop is exercised on a supported and an unsupported row', () => {
  assert.equal(HARNESS_CAPTURE_SUPPORT[SUPPORTED], true,
    `${SUPPORTED} must be a supported harness — this file renders its row as the "can act" case`)
  assert.ok(UNSUPPORTED, 'HARNESS_ORDER must contain an unsupported harness — the "no control" case')
  assert.equal(HARNESS_CAPTURE_SUPPORT[UNSUPPORTED], false)
})

test('#14907: the three state words are the owner\'s plain words, and the banned two cannot come back', () => {
  const recording = render(<HarnessStatusCard
    state={{ session_recording: true, [`session_capture_receipt_${SUPPORTED}`]: true }} />)
  assert.equal(norm(rowOf(recording.container, SUPPORTED).querySelector('.capture-state').textContent),
    'Recording')

  const idle = render(<HarnessStatusCard state={{ session_recording: true }} />)
  assert.equal(norm(rowOf(idle.container, SUPPORTED).querySelector('.capture-state').textContent),
    'No sessions yet')

  // `waiting` (an install probe was seen) reads the SAME plain words: to a user
  // it is the same fact — nothing has been filed from this harness yet.
  const waiting = render(<HarnessStatusCard
    state={{ session_recording: true, [`install_probe_${SUPPORTED}`]: true }} />)
  assert.equal(norm(rowOf(waiting.container, SUPPORTED).querySelector('.capture-state').textContent),
    'No sessions yet')

  const off = render(<HarnessStatusCard state={{ session_recording: false }} />)
  assert.equal(norm(rowOf(off.container, SUPPORTED).querySelector('.capture-state').textContent),
    'Off')

  // The two strings the owner filed the issue over (#14907: "the harness
  // shouldn't have random text like 'not observed' (no idea wtf that means)")
  // are gone from the LABEL TABLE, not merely unused at this call site.
  const labels = Object.values(HARNESS_CAPTURE_STATUS_LABEL).join(' | ')
  assert.ok(!/not yet observed/i.test(labels), 'banned: "not yet observed"')
  assert.ok(!/waiting for first capture/i.test(labels), 'banned: "waiting for first capture"')
  for (const node of [recording, idle, waiting, off]) {
    assert.ok(!/not yet observed|waiting for first capture|not observed/i.test(node.container.textContent))
  }
})

test('#14907: each actionable row offers the ONE action, as a sentence', () => {
  const idle = render(<HarnessStatusCard state={{ session_recording: true }} />)
  const idleRow = rowOf(idle.container, SUPPORTED)
  assert.ok(norm(idleRow.textContent).includes(norm(CAPTURE_ACTION_START)),
    'a not-yet-recording row offers START')
  assert.ok(!norm(idleRow.textContent).includes(norm(CAPTURE_ACTION_STOP)))

  const recording = render(<HarnessStatusCard
    state={{ session_recording: true, [`session_capture_receipt_${SUPPORTED}`]: true }} />)
  const recordingRow = rowOf(recording.container, SUPPORTED)
  assert.ok(norm(recordingRow.textContent).includes(norm(CAPTURE_ACTION_STOP)),
    'a recording row offers STOP')
})

test('#14907: the Copy control carries the COMMAND — the same sentence the spec quotes', async () => {
  const state = { session_recording: true, [`session_capture_receipt_${SUPPORTED}`]: true }
  const { container } = render(<HarnessStatusCard state={state} />)
  const row = rowOf(container, SUPPORTED)
  const button = row.querySelector('button')
  assert.ok(button, 'the recording row renders a control')
  assert.equal(norm(button.textContent), CAPTURE_COPY_LABEL,
    'its resting label is the copy module\'s value, never a literal re-typed here')

  // ⛔ AND THE LABEL MUST COME FROM THE COPY MODULE, not a literal re-typed in
  // the component (review round 6, P2): the render assertion below cannot tell
  // the difference when the two strings are equal, so the discriminating pin is
  // a source check — the same construct used for the state words above.
  const labelSrc = readFileSync(join(here, 'harnessStatusCard.jsx'), 'utf8')
  assert.ok(/CAPTURE_COPY_LABEL/.test(labelSrc),
    'the resting label must be READ from the copy module')
  assert.ok(!/'Copy'|'Copied'|'Copy failed'/.test(labelSrc),
    'the copy labels must not be literals in the component')

  button.click()
  // POLLED, not ticked (#14959 review P2, and this file's own `waitUntil` note):
  // `lastCopied` is assigned after the handler's `await`, so a slow clipboard
  // outruns a single tick exactly as a React commit does. Measured with an
  // artificial 120 ms write: the tick reds this test, the poll does not.
  await waitUntil(
    () => assert.equal(lastCopied, captureCopySentence(SUPPORTED, 'off')),
    'the clipboard must receive the sentence, not the bare verb',
  )
  assert.equal(lastCopied, captureCopySentence(SUPPORTED, 'off'),
    'the clipboard receives the sentence, not the bare verb')
  // The spec's own sentence for the stop direction, verbatim — including the
  // clause that is the promise `tortoise record off` keeps.
  assert.equal(lastCopied,
    'Stop recording Tortoise sessions on this machine: run '
    + `\`tortoise record off --harness ${SUPPORTED}\`. Leave the MCP connection in place.`)
  // The label is a RENDER, so it is polled separately from `lastCopied` — the mock
  // assigns that before React commits, and asserting the label on the strength of
  // the clipboard poll reds (measured) even with no latency at all.
  await waitUntil(
    () => assert.ok(norm(button.textContent).includes(CAPTURE_COPY_OK_LABEL)),
    'the control must report the copy happened',
  )
  assert.ok(norm(button.textContent).includes(CAPTURE_COPY_OK_LABEL),
    'the control reports the copy happened')
})

test('#14907: the start direction copies the START sentence with the on-command', async () => {
  const { container } = render(<HarnessStatusCard state={{ session_recording: true }} />)
  const button = rowOf(container, SUPPORTED).querySelector('button')
  button.click()
  const expected = 'Start recording Tortoise sessions on this machine: run '
    + `\`tortoise record on --harness ${SUPPORTED}\`.`
  // polled for the same reason as the stop direction above
  await waitUntil(() => assert.equal(lastCopied, expected), 'the start sentence must be copied')
  assert.equal(lastCopied, expected)
})

test('#14907: a refused clipboard write says so — a failure never reads as a success', async () => {
  clipboardFails = true
  const { container } = render(<HarnessStatusCard state={{ session_recording: true }} />)
  const button = rowOf(container, SUPPORTED).querySelector('button')
  button.click()
  // ⛔ A BARE TICK IS NOT A SETTLE — the same class this file's `waitUntil` helper
  // exists to remove, left in the one test that still predates it (#14959 review
  // P2). Measured: with the tick, `npm test` reds this test roughly 1 run in 7
  // (`actual ['…a refused clipboard write says so…'] vs expected []`, a 25 ms
  // clipboard write beating the tick) — which is also why this PR's own
  // "1213 / 0 failed" was not reliably reproducible. The outcome is a React
  // commit, so it is polled, like its siblings.
  // ⚠️ SCOPE, because "the one" is how a next reviewer stops looking. After this
  // commit NO await in this file is a bare tick: every settle that awaited an async
  // handler now polls, except the OVERLAPPING-PRESS test's `deferred.length`
  // precondition, which needs no wait at all (it is already true synchronously).
  //
  // ⚠️ DECLARED RESIDUAL, measured with a 120 ms mocked write: exactly TWO tests red
  // under that probe — the two FLASH-WINDOW ones ("RE-ANNOUNCEABLE", "the VISIBLE
  // half"). They drive the 1600 ms revert with `vi.useFakeTimers()`, so the injected
  // latency becomes a FAKED timer that their zero-width
  // `advanceTimersByTimeAsync(0)` never flushes. That is a property of injecting
  // latency into a fake-timer test (they pass if the advance is widened), not a
  // race — their clipboard mock resolves with no delay, so the latency they would
  // need to survive does not exist.
  await waitUntil(
    () => assert.equal(norm(button.textContent), CAPTURE_COPY_FAILED_LABEL),
    'the refusal must be reported',
  )
  assert.equal(lastCopied, null)
})

test('#14907: the outcome is SPOKEN, not only painted (the accessible name never changes)', async () => {
  // The button's `aria-label` is deliberately constant — four rows must not
  // announce the same control — so a screen-reader user who presses it learns
  // nothing from the label changing. This pins the visually-hidden
  // `role="status"` sibling that carries the outcome (the #1841 pattern).
  // Mutation: delete `setAnnounce(shown)` (the visual contract still passes),
  // or let the announce region render before the press — both red here.
  const { container } = render(<HarnessStatusCard state={{ session_recording: true }} />)
  const region = rowOf(container, SUPPORTED).querySelector('[role="status"]')
  assert.ok(region, 'the row carries a live region for the copy outcome')
  assert.equal(region.getAttribute('aria-live'), 'polite')
  // ⛔ VISUALLY HIDDEN IS HALF THE CONTRACT (#14907 review round 2): dropping
  // `sr-only` left 18/18 and 1205/1205 green while the row printed the outcome
  // TWICE to every sighted user — the button label and the "hidden" region. The
  // class AND the computed style are pinned, because the class alone is a name.
  assert.equal(region.className, 'sr-only',
    'the announcement is visually hidden, not a second visible label')
  const hidden = getComputedStyle(region)
  assert.equal(hidden.position, 'absolute', 'sr-only takes the node out of flow')
  assert.equal(hidden.overflow, 'hidden')
  // ⛔ `position`+`overflow` ALONE DO NOT HIDE IT (#14907 round-12 review P2):
  // measured, reducing `.sr-only` to `{ position: absolute; overflow: hidden;
  // border: 0 }` — dropping width/height/margin/clip/clip-path/white-space —
  // brought back the DOUBLE-VISIBLE outcome the round-2 finding was about
  // (the row printed the outcome twice to every sighted user) with 22/22 green,
  // because the node keeps its natural width and wraps into view. jsdom
  // computes all of these, so pin the declarations that actually shrink and
  // clip the box — not just the two that name the technique.
  assert.equal(hidden.width, '1px', 'sr-only must collapse the box to a pixel')
  assert.equal(hidden.height, '1px')
  assert.equal(hidden.margin, '-1px')
  assert.equal(hidden.whiteSpace, 'nowrap')
  assert.equal(hidden.clipPath, 'inset(50%)', 'the box is clipped out of sight, not merely small')
  // ⛔ `display` IS THE ONE THAT SILENCES IT (#14907 review round 3): measured,
  // appending `.sr-only { display: none }` left 1205/1205 and 99/99 green while the
  // live region was removed from the accessibility tree — a region nobody can
  // hear is the same defect as no region, and every other assertion here passes.
  assert.notEqual(hidden.display, 'none',
    'display:none removes the live region from the accessibility tree')
  assert.equal(norm(region.textContent), '', 'it must say nothing until it has something to say')
  const button = rowOf(container, SUPPORTED).querySelector('button')
  const nameBefore = button.getAttribute('aria-label')
  button.click()
  // polled, not ticked: the assertion below reads a React commit (#14959 review P2)
  await waitUntil(
    () => assert.equal(norm(region.textContent), CAPTURE_COPY_OK_LABEL),
    'the press must announce its outcome',
  )
  assert.equal(norm(region.textContent), CAPTURE_COPY_OK_LABEL,
    'the press announces its outcome')
  assert.equal(button.getAttribute('aria-label'), nameBefore,
    'and the accessible name stays the per-row identity it was')
  // The failure arm speaks the failure, not the success — the same honesty rule
  // the visible label keeps.
  cleanup()
  clipboardFails = true
  const second = render(<HarnessStatusCard state={{ session_recording: true }} />)
  const failRegion = rowOf(second.container, SUPPORTED).querySelector('[role="status"]')
  rowOf(second.container, SUPPORTED).querySelector('button').click()
  // the failure arm is a React commit too — polled, not ticked (#14959 review P2)
  await waitUntil(
    () => assert.equal(norm(failRegion.textContent), CAPTURE_COPY_FAILED_LABEL),
    'the failure arm must speak the failure',
  )
  assert.equal(norm(failRegion.textContent), CAPTURE_COPY_FAILED_LABEL)
})

test('#14907: an UNMOUNT cancels the flash timer — a late write arms nothing', async () => {
  // ⛔ THE ROUND-5 GUARD HAD NO FALSIFIER (#14907 review round 13, P3). Its
  // comment at `harnessStatusCard.jsx:106-111` states the measurement
  // (`vi.getTimerCount() === 1 after unmount`) and that the contract "is made
  // true" — but nothing in the repo failed if `mountedRef` were deleted, so the
  // one fix in the head had no gate behind it. That is this PR's own thesis.
  //
  // Why the case exists: `mode` goes null when the Organization switch flips
  // off, which UNMOUNTS this action block and already ran the cleanup — so a
  // clipboard write that settles afterwards used to arm a fresh flash timer on a
  // dead component. The guard makes that a no-op; this test is what fails when
  // it is removed.
  //
  // Mutation, measured: change `if (!mountedRef.current || press !== pressRef.current)`
  // to `if (press !== pressRef.current)` → the late continuation arms a timer and
  // the final assertion reads 1 instead of 0.
  const original = navigator.clipboard.writeText
  let settle
  navigator.clipboard.writeText = () => new Promise((resolve) => { settle = resolve })
  vi.useFakeTimers()
  try {
    const { container, unmount } = render(<HarnessStatusCard state={{ session_recording: true }} />)
    rowOf(container, SUPPORTED).querySelector('button').click()
    // The handler is parked on the clipboard write, so nothing is armed yet —
    // without this precondition a 1 below could be the flash of a completed copy.
    assert.equal(vi.getTimerCount(), 0, 'precondition: no timer while the write is in flight')
    unmount()
    await act(async () => { settle() })
    assert.equal(vi.getTimerCount(), 0,
      'a write that settles AFTER unmount must arm no timer on the dead component')
  } finally {
    navigator.clipboard.writeText = original
    vi.useRealTimers()
  }
})

test('#14907: the mounted guard RE-ARMS — the copy still works under StrictMode', async () => {
  // ⛔ A ONE-WAY LATCH WAS A PRODUCT BUG WITH NO GATE (#14959 review P2, measured).
  // `mountedRef` was initialised `true` and only ever set `false` in the effect's
  // CLEANUP, so it never came back. React's StrictMode double-invokes effects
  // (setup → cleanup → setup), so after the artificial cleanup the guard read
  // `false` for ever and every outcome was suppressed: rendered inside
  // `<React.StrictMode>`, a click left the label at `Copy` and the live region
  // empty — with the whole static suite green, because main.jsx does not currently
  // wrap `<App />` in StrictMode and the unmount test above only pins the
  // DISARM direction.
  //
  // Mutation, measured: drop `mountedRef.current = true` from the effect body
  // (`harnessStatusCard.jsx`, the setup half) and this reads `''` instead of OK.
  // That is the whole falsifier — the guard now has both directions pinned.
  // ⛔ REAL TIMERS, NO `advanceTimersByTime` (#14959 review P2): a fake-timer test
  // cannot survive a slow clipboard ON A ZERO-WIDTH ADVANCE, because the latency is
  // itself faked and `advanceTimersByTimeAsync(0)` never flushes it (measured: this
  // test red under a 120 ms probe while it still used fake timers and advanced 0 —
  // and passes if the same fake-timer version advances 200 ms instead). A polling
  // `waitUntil` is also a poor fit alongside faked timers, since it measures real
  // elapsed time. Nothing here tests the flash window, so real timers + polling is
  // the shape that holds.
  try {
    const { container } = render(
      <React.StrictMode><HarnessStatusCard state={{ session_recording: true }} /></React.StrictMode>,
    )
    const region = rowOf(container, SUPPORTED).querySelector('[role="status"]')
    const button = rowOf(container, SUPPORTED).querySelector('button')
    assert.ok(button, 'precondition: the control renders under StrictMode')
    // ⛔ NO BARE TICK, AND NO `advanceTimersByTime(0)` (#14959 review P2): the
    // clipboard round-trip is a promise, and a 120 ms write outran a zero advance
    // (measured — this test red under the latency probe). Polling under REAL timers
    // is the shape that survives it, so the flash window is simply not controlled
    // here: nothing below depends on it, `cleanup()` clears the timer, and the
    // 1600 ms revert is far outside this assertion.
    await act(async () => { button.click() })
    await waitUntil(
      () => assert.equal(norm(region.textContent), CAPTURE_COPY_OK_LABEL),
      'a copy under StrictMode must announce its outcome — the mounted guard re-arms on setup',
    )
    assert.equal(norm(button.textContent), CAPTURE_COPY_OK_LABEL,
      'and the visible label shows it too')
  } finally {
    cleanup()
  }
})

test('#14907: the announcement is RE-ANNOUNCEABLE — it clears with the label', async () => {
  // ⛔ THE SAME-STRING BAIL (#14907 review round 2, measured): an outcome left in
  // the region makes the NEXT press set the same string, and React bails out — so a
  // copy that copied said nothing. TWO clears fix it, in two different jobs: the
  // `setAnnounce('')` at the TOP of `copy` is what makes every press a region
  // change (the in-window test below pins exactly that, with an observer); the
  // timer's clear only keeps the RESTING state honest — the region empties with
  // the label, and the `''` assertion below reds without it.
  vi.useFakeTimers()
  try {
    const { container } = render(<HarnessStatusCard state={{ session_recording: true }} />)
    const region = rowOf(container, SUPPORTED).querySelector('[role="status"]')
    const button = rowOf(container, SUPPORTED).querySelector('button')
    await act(async () => { button.click(); await vi.advanceTimersByTimeAsync(0) })
    assert.equal(norm(region.textContent), CAPTURE_COPY_OK_LABEL)
    await act(async () => { await vi.advanceTimersByTimeAsync(1700) })
    assert.equal(norm(button.textContent), CAPTURE_COPY_LABEL, 'the label reverted')
    assert.equal(norm(region.textContent), '',
      'and the announcement cleared with it, so the next press can speak')
    await act(async () => { button.click(); await vi.advanceTimersByTimeAsync(0) })
    assert.equal(norm(region.textContent), CAPTURE_COPY_OK_LABEL,
      'a second identical copy announces again')
  } finally {
    vi.useRealTimers()
  }
})

test('#14907: the VISIBLE half — the label shows the outcome, holds, then reverts', async () => {
  // ⛔ THE VISIBLE CONTRACT HAD NO TEST OF ITS OWN (#14907 review round 3 P2,
  // closed here): the announced half got one, and the label was pinned only
  // INCIDENTALLY — as a precondition inside two tests whose SUBJECT is the
  // announcement (`the label reverted`, in the announcement test; `the flash
  // must still be up for this to be a test of the window`, in the re-press test).
  // ⛔ NO LINE NUMBERS HERE, AND THE HISTORY IS THE REASON (#14959 review, six
  // rounds on this one paragraph). It cited `:402`/`:325`; a review measured them
  // +49 out. The fix renumbered to `:451`/`:374` — correct at the PARENT commit,
  // already stale at the head that wrote them, because the same commit inserted
  // lines above. The next review found the replacement's own gloss wrong about
  // WHICH test `:451` sat in at that head (it is in the VISIBLE-half test, which
  // starts at `:436`; the re-press test starts at `:481`) — and the review after
  // that retracted the whole clause as "true at NO head", which was itself wrong:
  // at `313793a5` the re-press test ran 446-491, so `:451` WAS a comment inside
  // it. A retraction is a claim like any other and gets measured like one.
  //
  // Three attempts, three corrections, in a paragraph whose subject is citation
  // accuracy: that is the argument, and it needs no residual numbers. A comment
  // that carries a line number is a SECOND COPY of a fact the file already owns,
  // so it goes stale in the commit that writes it and again in the commit that
  // fixes it. The ASSERTION TEXT was always the anchor; it is now the only one.
  // Both are LABEL assertions inside tests whose SUBJECT is the
  // announcement: what was missing is a test whose subject is the visible
  // control (the button's `aria-label` is deliberately constant, so this label is
  // a sighted user's ONLY feedback — hence a pin of its own, below).
  // Mutations, both measured: delete `setLabel(shown)` in `copy` → the label
  // never flashes and this reds on the outcome-is-visible assertion below (NOT
  // on the resting-label precondition above it — that one still passes); delete
  // `setLabel(CAPTURE_COPY_LABEL)` from the revert timer → the label holds the
  // outcome for ever and this reds on the last.
  vi.useFakeTimers()
  try {
    const { container } = render(<HarnessStatusCard state={{ session_recording: true }} />)
    const button = rowOf(container, SUPPORTED).querySelector('button')
    assert.equal(norm(button.textContent), CAPTURE_COPY_LABEL,
      'precondition: the control rests on the command label')
    await act(async () => { button.click(); await vi.advanceTimersByTimeAsync(0) })
    assert.equal(norm(button.textContent), CAPTURE_COPY_OK_LABEL,
      'the outcome is VISIBLE on the control itself, not only announced')
    // The window is the useful half of a flash: a revert at once would be an
    // unreadable flicker, and a label that never reverted would leave the row
    // claiming an outcome it no longer has. Success window is 1600 ms.
    await act(async () => { await vi.advanceTimersByTimeAsync(1500) })
    assert.equal(norm(button.textContent), CAPTURE_COPY_OK_LABEL,
      'the flash HOLDS for the window — a 0 ms revert is not a flash')
    await act(async () => { await vi.advanceTimersByTimeAsync(200) })
    assert.equal(norm(button.textContent), CAPTURE_COPY_LABEL,
      'and it reverts to the command label once the window has passed')
  } finally {
    vi.useRealTimers()
  }
})

test('#14907: a re-press INSIDE the flash window still announces', async () => {
  // ⛔ THE WINDOW IS THE CASE THAT MATTERS (#14907 review round 3, measured with a
  // MutationObserver): React bails out when the same string is re-set, so with
  // `setAnnounce(shown)` alone a press while the region still held "Copied"
  // produced ZERO mutations — silence. On the FAILURE path the window is 4 s,
  // which is exactly the retry (the copy just failed, the user presses again).
  // `setAnnounce('')` at the top of the handler is what makes every press a
  // change; this observes the region rather than reading its final text, because
  // the final text is identical either way.
  // Mutation: delete that leading `setAnnounce('')` → no mutation for the second
  // press and this reds.
  const { container } = render(<HarnessStatusCard state={{ session_recording: true }} />)
  const region = rowOf(container, SUPPORTED).querySelector('[role="status"]')
  const button = rowOf(container, SUPPORTED).querySelector('button')
  const seen = []
  const observer = new MutationObserver(() => seen.push(norm(region.textContent)))
  observer.observe(region, { childList: true, characterData: true, subtree: true })
  try {
    button.click()
    await waitUntil(
      () => assert.equal(norm(region.textContent), CAPTURE_COPY_OK_LABEL),
      'the first press must announce its outcome')
    seen.length = 0            // forget the first press; only the second is under test
    // ⛔ THE PRECONDITION IS ASSERTED (#14907 review round 4): the whole test is
    // about a press INSIDE the flash window, and a stalled CI run that let the
    // 1600 ms timer expire first would make the same assertions pass with the bug
    // present (measured: with the guard removed and the window expired, this test
    // still went green). Fail loudly instead of silently passing.
    assert.equal(norm(button.textContent), CAPTURE_COPY_OK_LABEL,
      'the flash must still be up for this to be a test of the window')
    button.click()             // still inside the 1600 ms flash window
    // ⛔ WAITED ON THE MUTATION, NOT THE FINAL TEXT — the final text is `Copied`
    // either way, so `waitUntil(textContent === 'Copied')` here would be
    // satisfied at once by the stale `Copied` from the press above and pass
    // vacuously even with the leading clear deleted. `seen` only fills when the
    // region actually CHANGES, which is the contract this test exists to pin.
    await waitUntil(
      () => assert.ok(seen.includes(CAPTURE_COPY_OK_LABEL),
        'a second press inside the flash window must change the live region to the outcome'),
      'the re-press must change the live region')
    assert.equal(norm(region.textContent), CAPTURE_COPY_OK_LABEL)
  } finally {
    observer.disconnect()
  }
})

test('#14907: overlapping presses resolve in PRESS order, not in clipboard order', async () => {
  // ⛔ THE STALE CONTINUATION (#14907 review round 4, measured): the clipboard
  // write is awaited with no generation counter, so when press 1 settles AFTER
  // press 2, press 1 used to overwrite the row — a SUCCESSFUL copy could leave the
  // label and the announcement reading "Copy failed" for four seconds, the
  // inverse of the contract this control keeps. The guard is one ref.
  // Mutation: drop `if (press !== pressRef.current) return` → this reds with the
  // stale outcome on screen.
  const deferred = []
  const original = navigator.clipboard.writeText
  navigator.clipboard.writeText = (text) => new Promise((resolve, reject) => {
    deferred.push({ text, resolve, reject })
  })
  try {
    const { container } = render(<HarnessStatusCard state={{ session_recording: true }} />)
    const region = rowOf(container, SUPPORTED).querySelector('[role="status"]')
    const button = rowOf(container, SUPPORTED).querySelector('button')
    button.click()                       // press 1 — will be made to FAIL, last
    button.click()                       // press 2 — resolves first, succeeds
    // No wait here at all: `copy()` evaluates `navigator.clipboard.writeText(...)`
    // SYNCHRONOUSLY inside `click()`, so both calls have happened by the time the
    // second click returns — this precondition is already true, and it was only
    // ever asserted as a guard against the clicks not firing (#14959 review P2:
    // "a poll cannot express this" was false, a poll expresses a positive
    // precondition fine; only an ABSENCE needs `stays`).
    assert.equal(deferred.length, 2, 'both presses reached the clipboard')
    deferred[1].resolve()                // the LATER press succeeds first
    // ⛔ A BARE TICK IS NOT A SETTLE (#14959 review P3): this is the exact shape the
    // `waitUntil` note above measures — the outcome is a React commit, which a single
    // `setTimeout(resolve, 0)` can beat, so the assertion below would read `''` and
    // red a CORRECT tree. Polling is what that note prescribes and what the two
    // announcement tests above already do.
    await waitUntil(() => {
      assert.equal(norm(button.textContent), CAPTURE_COPY_OK_LABEL)
      assert.equal(norm(region.textContent), CAPTURE_COPY_OK_LABEL)
    }, 'the later press must own the row')
    deferred[0].reject(new Error('clipboard refused')) // the EARLIER press lands late
    // ⛔ THIS ARM ASSERTS AN ABSENCE, AND A POLL CANNOT EXPRESS ONE (#14959 review
    // P3): the stale continuation's damage is a CHANGE, so `waitUntil(label is OK)`
    // is satisfied at t=0 in BOTH the fixed and the mutated tree — it would certify
    // a corpse. So the assertion is HELD over a bounded window and required to stay
    // true, which is the one shape that can see a late write. 100 ms is two orders of
    // magnitude past the microtask the stale continuation runs in, so the mutant
    // (dropping the generation guard) reds here. ⚠️ DECLARED RESIDUAL: a box slow
    // enough to take >100 ms between the reject and React's commit would let the
    // mutant through THIS arm — the same class as the `waitUntil` note, in the one
    // direction polling cannot fix; the positive pins above and the press-order
    // assertion below are unaffected.
    await stays(
      () => assert.equal(norm(button.textContent), CAPTURE_COPY_OK_LABEL,
        'a stale press must not overwrite the outcome the user is looking at'),
      'the outcome the user is looking at must not change')
    assert.equal(norm(region.textContent), CAPTURE_COPY_OK_LABEL,
      'nor what the user is told')
  } finally {
    navigator.clipboard.writeText = original
  }
})

test('#14907: four actionable rows announce four DISTINCT controls', () => {
  const state = { session_recording: true }
  const { container } = render(<HarnessStatusCard state={state} />)
  const names = []
  for (const h of HARNESS_ORDER) {
    const button = rowOf(container, h).querySelector('button')
    if (!button) continue
    const name = norm(button.getAttribute('aria-label') || button.textContent)
    assert.ok(name.includes(CAPTURE_COPY_LABEL), `${h}: the control says what it does`)
    assert.ok(name.includes(HARNESS_NAMES[h]), `${h}: the control names its OWN row`)
    names.push(name)
  }
  // ⛔ COUNT THE POPULATION FIRST (review round 9, P2): without this, a
  // regression that dropped the action from three of the four supported rows
  // passed (`0 === 0`, `1 === 1`) — the uniqueness check alone is satisfiable by
  // a collapsed or empty population.
  assert.equal(names.length,
    HARNESS_ORDER.filter((h) => HARNESS_CAPTURE_SUPPORT[h]).length,
    'every supported row must offer its own control')
  assert.equal(new Set(names).size, names.length,
    'two rows must not announce the identical control')
})

test('#14907: an `off` row (the Organization switch) offers NO local action', () => {
  const { container } = render(<HarnessStatusCard state={{ session_recording: false }} />)
  // A local recorder verb cannot turn the ORGANIZATION switch back on, so the
  // row states the state and stops — a control here would be an instruction
  // that cannot achieve what it says.
  for (const h of HARNESS_ORDER) {
    assert.equal(rowOf(container, h).querySelector('button'), null, `${h}: no control while off`)
  }
  // …and the LEGEND goes with the controls: it promises "Copy hands your agent
  // the command", and with every row Off there is nothing to copy. Mutation:
  // render the legend unconditionally (measured: the first cut did, over a list
  // with zero controls).
  assert.equal(norm(container.textContent).includes(norm(CAPTURE_RECORD_LEGEND)), false,
    'no action rendered → no legend promising a Copy control')
})

test('#14907: a can\'t-record harness renders ONE plain line and no control', () => {
  const { container } = render(<HarnessStatusCard state={{ session_recording: true }} />)
  const row = rowOf(container, UNSUPPORTED)
  assert.equal(row.querySelector('button'), null, 'no recorder → no action')
  assert.equal(row.querySelector('.capture-state'), null,
    'an unsupported row makes no per-harness state claim')
  assert.ok(norm(row.textContent).includes(norm(HARNESS_CAPTURE_REASON[UNSUPPORTED])),
    'the row says WHY it cannot record')
})

test('#14907: the deleted attribution fragment is GONE from the rendered row', () => {
  // Every state that used to earn the fragment: a receipt, a probe, a failure.
  for (const state of [
    { session_recording: true, [`session_capture_receipt_${SUPPORTED}`]: true },
    { session_recording: true, [`install_probe_${SUPPORTED}`]: true },
    { session_recording: true, [`session_capture_last_error_${SUPPORTED}`]: 'boom' },
  ]) {
    const { container } = render(<HarnessStatusCard state={state} />)
    const row = rowOf(container, SUPPORTED)
    assert.ok(!/harness reported by your agent/i.test(row.textContent),
      'the attribution fragment is deleted, not hidden')
    // the name group is the harness name ALONE — a fragment would sit inside it
    assert.equal(norm(container.querySelector(`#harness-note-${SUPPORTED}`).textContent),
      HARNESS_NAMES[SUPPORTED])
  }
})

test('#14907: the failure alert still renders, described by its row\'s name group', () => {
  const state = { session_recording: true, [`session_capture_last_error_${SUPPORTED}`]: 'boom' }
  const { container } = render(<HarnessStatusCard state={state} />)
  const alert = rowOf(container, SUPPORTED).querySelector('[role="alert"]')
  assert.ok(alert, 'a recorded failure must reach the user')
  const described = container.querySelector(`#${alert.getAttribute('aria-describedby')}`)
  assert.equal(norm(described.textContent), HARNESS_NAMES[SUPPORTED])
})

test('#14907: the rendered rows are VISIBLE — no stylesheet rule hides them', () => {
  // ⛔ THE NON-VACUITY GUARD COMES FIRST. The deleted
  // `harnessDisclosureDom.test.jsx` opened with exactly this assertion for
  // exactly this reason; the #14907 rewrite dropped it, which turned the gate
  // into a no-op whenever the stylesheet does not reach jsdom (measured:
  // flipping `vite.config.js`'s `test.css` to false leaves this test 17/17
  // green while `document.styleSheets.length` is 0). A visibility assertion on
  // an unstyled document certifies nothing.
  assert.ok(document.styleSheets.length > 0,
    'index.css must be loaded into the jsdom document — otherwise the computed-style assertions below are vacuous')
  // ⛔ EVERY ROW, IN BOTH SWITCH STATES (#14907 review round 2, measured): this
  // test walked ONE row of seven, rendered with the switch ON (which resolves
  // `status-install-pending`), so `index.css` gaining
  // `.harness-status.status-off { display: none }` left it 18/18 green while
  // every Off row — i.e. most users — vanished from the screen. The population
  // is asserted FIRST so a rule that removes a row's class cannot pass by
  // absence, and both renders are checked because the state word drives the
  // row's modifier class.
  for (const state of [
    { session_recording: true },
    { session_recording: false },
  ]) {
    const { container } = render(<HarnessStatusCard state={state} surface="settings" />)
    const rows = [...container.querySelectorAll('.harness-status')]
    assert.equal(rows.length, HARNESS_ORDER.length,
      'every harness must render a row before any row\'s visibility means anything')
    for (const row of rows) {
      // ⛔ THE WALK STARTS AT THE ROW ITSELF, NOT AT ITS LEAVES (#14907 review
      // round 3): an unsupported row renders a REASON and no `.capture-state` and
      // no button, so a leaves-only walk skipped three of seven rows entirely —
      // measured: `.harness-status:nth-of-type(2), :nth-of-type(3), :nth-of-type(7)
      // { display: none }` left 99/99 green with three rows gone from the screen.
      // The row div always exists, so it is the only reliable anchor.
      const nodes = [row, ...row.querySelectorAll('*')]
      for (const node of nodes) {
        // The whole ANCESTOR CHAIN, not only the leaf: a rule hiding
        // `.harness-status` or `.harness-statuses` leaves the leaf's own computed
        // style intact and would pass a leaf-only check while the user sees nothing.
        for (let el = node; el && el !== container; el = el.parentElement) {
          const style = getComputedStyle(el)
          assert.notEqual(style.display, 'none',
            `a CSS rule must not hide the row (${el.className || el.tagName})`)
          assert.notEqual(style.visibility, 'hidden',
            `a CSS rule must not hide the row (${el.className || el.tagName})`)
          assert.notEqual(style.opacity, '0',
            `a CSS rule must not hide the row (${el.className || el.tagName})`)
        }
      }
    }
    cleanup()
  }
})

test('#3513 §2: an undeclared surface never publishes the manual recipe', () => {
  // Epic #1714's settled decision #2: the WIZARD mount never carries the recipe;
  // only Settings may, collapsed. The default is the fail-closed arm.
  for (const surface of [undefined, 'wizard']) {
    const { container } = render(<HarnessStatusCard
      state={{ session_recording: true }} {...(surface ? { surface } : {})} />)
    assert.equal(container.querySelector('pre.snippet'), null,
      `${surface || '(default)'}: no install command`)
    assert.equal(container.querySelector('details.manual-install'), null,
      `${surface || '(default)'}: no manual-install disclosure`)
  }
})

test('#3513 §2: the SETTINGS recipe is COLLAPSED, per-row, and unconditionally present', () => {
  const other = HARNESS_ORDER.find((h) => h !== SUPPORTED && HARNESS_CAPTURE_SUPPORT[h]
    && HARNESS_CAPTURE_INSTALL[h] !== HARNESS_CAPTURE_INSTALL[SUPPORTED])
  assert.ok(other, 'precondition: a second supported harness with its own command')

  const { container } = render(<HarnessStatusCard
    state={{ session_recording: false }} surface="settings" />)
  const details = rowOf(container, SUPPORTED).querySelector('details.manual-install')
  assert.ok(details, 'renders regardless of the recording switch and of install state')
  assert.equal(details.hasAttribute('open'), false, 'COLLAPSED at first paint')
  assert.equal(norm(details.querySelector('summary').textContent), CAPTURE_MANUAL_INSTALL_LABEL)
  assert.equal(details.querySelector('pre.snippet').textContent,
    HARNESS_CAPTURE_INSTALL[SUPPORTED], 'the row renders its OWN harness\'s command')
  assert.equal(rowOf(container, other).querySelector('details.manual-install pre.snippet').textContent,
    HARNESS_CAPTURE_INSTALL[other], 'the neighbour renders ITS command')
  assert.equal(rowOf(container, UNSUPPORTED).querySelector('details.manual-install'), null,
    'no install path → no command')
})

test('#3513 §2: each Settings summary NAMES its harness (Label in Name AND identity)', () => {
  const { container } = render(<HarnessStatusCard
    state={{ session_recording: true }} surface="settings" />)
  const seen = new Set()
  for (const h of HARNESS_ORDER) {
    const summary = rowOf(container, h).querySelector('details.manual-install > summary')
    if (!summary) continue
    const name = accessibleName(summary, container)
    assert.ok(name.includes(CAPTURE_MANUAL_INSTALL_LABEL),
      `${h}: the visible label must stay in the accessible name (WCAG 2.5.3)`)
    assert.ok(name.includes(HARNESS_NAMES[h]),
      `${h}: the control must name the row it installs`)
    seen.add(name)
  }
  assert.ok(seen.size > 1, 'four identical control names would be the ambiguity #3700 removes')
})

test('#14907: the legend under the list names the FUNCTION and no internal diagnostic', () => {
  const { container } = render(<HarnessStatusCard state={{ session_recording: true }} />)
  const text = norm(container.textContent)
  assert.ok(text.includes(norm(CAPTURE_RECORD_LEGEND)),
    'the legend is rendered under the rows')
  // The function, not the plumbing: `hooks status` / `hooks upgrade` are
  // internal diagnostics and must never appear in the interface (#14907).
  assert.ok(!/hooks (status|upgrade)/.test(text))
  assert.ok(text.includes(captureRecordCommand('<harness>', 'on')),
    'the legend shows the on-command shape')
  assert.ok(text.includes(captureRecordCommand('<harness>', 'off')),
    'the legend shows the off-command shape')
  // …and the MCP surface is never offered as the way to stop recording.
  assert.ok(!/tortoise_admin_tool(name="configure_workspace_source")/.test(text))
})

test('#14907: the state the row RENDERS is the derivation\'s, never a literal', () => {
  // ⛔ This test must RENDER (review round 4, P2): its first cut only exercised
  // the pure derivation — a duplicate of `captureStatus.test.js` — so a literal
  // `'Recording'` hard-coded in `harnessStatusCard.jsx` would not have red it,
  // which is exactly what the title claims to prevent. Each canonical state is
  // rendered and the row's own state word is read back.
  const cases = [
    [{ session_recording: false }, 'off'],
    [{ session_recording: true }, 'install-pending'],
    [{ session_recording: true, install_probe_claude: true }, 'waiting'],
    [{ session_recording: true, session_capture_receipt_claude: true }, 'active'],
  ]
  for (const [state, expected] of cases) {
    assert.equal(captureStatusForHarness(state, SUPPORTED), expected, 'derivation')
    const { container, unmount } = render(<HarnessStatusCard state={state} />)
    assert.equal(
      norm(rowOf(container, SUPPORTED).querySelector('.capture-state').textContent),
      HARNESS_CAPTURE_STATUS_LABEL[expected],
      `${expected}: the ROW must print the table's word for this state`,
    )
    unmount()
  }
  // ⛔ AND THE RENDER ALONE CANNOT SEE A HARD-CODED WORD (review round 5, P2):
  // a literal `'Recording'` / `'No sessions yet'` / `'Off'` in the component
  // equals the table's value in every state, so the loop above passes. There is
  // no render-level discriminator for "reads the table" — the table is the only
  // source available at runtime — so this is the one place a SOURCE pin is the
  // right tool: the component must call the helper, and must not carry the three
  // words itself.
  const src = readFileSync(join(here, 'harnessStatusCard.jsx'), 'utf8')
  assert.ok(/captureStatusLabelForHarness\(\s*state\s*,\s*h\s*\)/.test(src),
    'the row must READ the shared state-word derivation')
  assert.ok(!/'Recording'|'No sessions yet'|'Off'/.test(src),
    'the three state words must not be literals in the component')
})

test('#16076: Antigravity scope badge renders beside plain .capture-state and drives scope-aware Copy', async () => {
  const t1 = '2026-12-15T10:00:00Z'
  const t2 = '2026-12-15T10:30:00Z'
  const tOff = '2026-12-15T11:00:00+00:00'

  const cases = [
    {
      name: 'unscoped (legacy)',
      state: { session_recording: true, session_capture_receipt_antigravity: t1 },
      stateWord: 'Recording',
      scopeBadge: null,
      actionText: CAPTURE_ACTION_STOP,
      expectedCopy:
        'Stop recording Tortoise sessions on this machine: run '
        + '`tortoise record off --harness antigravity`. Leave the MCP connection in place.',
    },
    {
      name: 'global',
      state: {
        session_recording: true,
        session_capture_receipt_antigravity: t1,
        probe_scopes: { antigravity: { global: t1, workspaces: {} } },
      },
      stateWord: 'Recording',
      scopeBadge: 'installed: global',
      actionText: CAPTURE_ACTION_STOP,
      expectedCopy:
        'Stop recording Tortoise sessions on this machine: run '
        + '`tortoise record off --harness antigravity`. Leave the MCP connection in place.',
    },
    {
      name: 'repo-only (active)',
      state: {
        session_recording: true,
        session_capture_receipt_antigravity: t1,
        probe_scopes: { antigravity: { global: null, workspaces: { ws_aaa111: t1 } } },
      },
      stateWord: 'Recording',
      scopeBadge: 'installed: repo-only',
      actionText: CAPTURE_ACTION_STOP_REPO,
      expectedCopy:
        'Stop recording Tortoise sessions in that repository: run '
        + '`tortoise record off --harness antigravity --scope workspace --dir <repo>`. '
        + 'Leave the MCP connection in place.',
    },
    {
      name: 'repo-only (active, 2 repos)',
      state: {
        session_recording: true,
        session_capture_receipt_antigravity: t1,
        probe_scopes: { antigravity: { global: null, workspaces: { ws_aaa111: t1, ws_bbb222: t2 } } },
      },
      stateWord: 'Recording',
      scopeBadge: 'installed: repo-only (2 repos)',
      actionText: CAPTURE_ACTION_STOP_REPOS,
      expectedCopy:
        'Stop recording Tortoise sessions in those repositories: run '
        + '`tortoise record off --harness antigravity --scope workspace --dir <repo>` '
        + 'for each of the 2 repos. Leave the MCP connection in place.',
    },
    {
      name: 'repo-only (waiting, 2 repos)',
      state: {
        session_recording: true,
        install_probe_antigravity: t2,
        probe_scopes: { antigravity: { global: null, workspaces: { ws_aaa111: t1, ws_bbb222: t2 } } },
      },
      stateWord: 'No sessions yet',
      scopeBadge: 'installed: repo-only (2 repos)',
      actionText: CAPTURE_ACTION_START_REPOS,
      expectedCopy:
        'Start recording Tortoise sessions in those repositories: run '
        + '`tortoise record on --harness antigravity --scope workspace --dir <repo>` '
        + 'for each of the 2 repos.',
    },
    {
      name: 'both (active, 2 repos)',
      state: {
        session_recording: true,
        session_capture_receipt_antigravity: t2,
        probe_scopes: { antigravity: { global: t1, workspaces: { ws_aaa111: t1, ws_bbb222: t2 } } },
      },
      stateWord: 'Recording',
      scopeBadge: 'installed: both (global + 2 repos)',
      actionText: CAPTURE_ACTION_STOP_BOTH,
      expectedCopy:
        'Stop recording Tortoise sessions (global and repo-only): run '
        + '`tortoise record off --harness antigravity` for global and '
        + '`tortoise record off --harness antigravity --scope workspace --dir <repo>` '
        + 'for each of the 2 repos. Leave the MCP connection in place.',
    },
    {
      name: 'both (waiting, 2 repos)',
      state: {
        session_recording: true,
        install_probe_antigravity: t2,
        probe_scopes: { antigravity: { global: t1, workspaces: { ws_aaa111: t1, ws_bbb222: t2 } } },
      },
      stateWord: 'No sessions yet',
      scopeBadge: 'installed: both (global + 2 repos)',
      actionText: CAPTURE_ACTION_START_BOTH,
      expectedCopy:
        'Start recording Tortoise sessions (global and repo-only): run '
        + '`tortoise record on --harness antigravity` for global and '
        + '`tortoise record on --harness antigravity --scope workspace --dir <repo>` '
        + 'for each of the 2 repos.',
    },
    {
      name: 'stopped (record_off clears scope)',
      state: {
        session_recording: true,
        install_probe_antigravity: t1,
        session_capture_receipt_antigravity: t1,
        probe_scopes: { antigravity: { global: t1, workspaces: { ws_aaa111: t1 } } },
        record_off_antigravity: tOff,
      },
      stateWord: 'No sessions yet',
      scopeBadge: null,
      actionText: CAPTURE_ACTION_START,
      expectedCopy:
        'Start recording Tortoise sessions on this machine: run '
        + '`tortoise record on --harness antigravity`.',
    },
  ]

  for (const c of cases) {
    lastCopied = null
    const { container, unmount } = render(<HarnessStatusCard state={c.state} surface="settings" />)
    const row = rowOf(container, 'antigravity')
    assert.equal(norm(row.querySelector('.capture-state').textContent), c.stateWord,
      `${c.name}: .capture-state must stay plain`)
    const badge = row.querySelector('.capture-scope')
    if (c.scopeBadge === null) {
      assert.equal(badge, null, `${c.name}: .capture-scope must be absent`)
    } else {
      assert.ok(badge, `${c.name}: .capture-scope must render`)
      assert.equal(norm(badge.textContent), c.scopeBadge, `${c.name}: .capture-scope badge text`)
    }
    assert.equal(norm(row.querySelector('.harness-status-action p').textContent), c.actionText,
      `${c.name}: visible action sentence must match scope`)
    const button = row.querySelector('.harness-status-action button')
    assert.ok(button.getAttribute('aria-label').includes(c.actionText),
      `${c.name}: button aria-label must carry scope-aware action sentence`)
    button.click()
    await waitUntil(
      () => assert.equal(lastCopied, c.expectedCopy),
      `${c.name}: clipboard payload must match scope`,
    )
    unmount()
  }
})
