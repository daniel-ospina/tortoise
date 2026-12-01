// harnessRowsDom.test.jsx — the RENDER-level gate over Settings → Memory sources
// → the per-harness recording rows (#14907).
//
// WHAT THIS FILE REPLACES, AND WHY THE REPLACEMENT IS NARROWER. Until #14907 the
// deliverable of this row set was a DISCLOSURE (#3700: "harness reported by your
// agent" beside the harness name) and its render-level proof lived in
// `harnessDisclosureDom.test.jsx`. #14907 deletes the disclosure — the owner's
// review of this page asked for one plain state word and one real action per
// row — so that file's subject no longer exists. It is REPLACED rather than
// trimmed, because the attribution assertions were the only RENDER coverage this
// component had: deleting the file and keeping the comment would have left the
// rows with a static source pin and nothing else, which is precisely the gap
// #4915 created the DOM lane to close. Every assertion below is about the
// deliverable that took the disclosure's place.
//
// WHAT THIS FILE PINS, by RENDERING the shipped component into a real document:
//   1. the STATE WORDS — `Recording` / `No sessions yet` / `Off` — including that
//      the two "nothing observed" states collapse into ONE word (the owner's
//      complaint was that `not yet observed` and `installed — waiting for first
//      capture` meant nothing to a reader);
//   2. the ACTION — a sentence to hand the agent, naming THIS row's harness and
//      the `tortoise record on|off` verb, never a bare command shown to the user;
//   3. the COPY control — present on every recordable row, absent on a harness
//      that cannot record, and NAMED per row (four controls announcing "Copy"
//      are the ambiguity #3700's summary fix already paid for once);
//   4. the COPY ITSELF — a click writes the sentence to the clipboard, and the
//      label only says "Copied" once the write RESOLVED (#2935: a refused write
//      must never read as a success);
//   5. the DELETED DISCLOSURE stays deleted — no row carries the attribution;
//   6. an UNSUPPORTED row carries one plain reason line and NO control;
//   7. the action line is VISIBLE — `index.css` is loaded into the document, so a
//      rule that hides it reds here, not just in a browser;
//   8. the retained #3513 §2 surface split — the WIZARD mount still never carries
//      the manual install recipe.
//
// WHAT IT IS NOT. It renders the COMPONENT with fabricated props, so it cannot
// see that `main.jsx` still mounts it (the tripwire pins that) nor any CSS scoped
// to a parent class the card does not render. The two lanes are complementary.
//
// Runner: vitest + jsdom, reached through the package's primary command by
// `src/domSuite.test.js` (`node --test src/*.test.js`), which reds if any
// `src/*.test.jsx` file is not collected.
import { test } from 'vitest'
import assert from 'node:assert/strict'
import React from 'react'
import { act, fireEvent, render, within } from '@testing-library/react'

import { HarnessStatusCard } from './harnessStatusCard.jsx'
import {
  HARNESS_CAPTURE_INSTALL,
  HARNESS_CAPTURE_REASON,
  HARNESS_CAPTURE_SUPPORT,
  HARNESS_NAMES,
  HARNESS_ORDER,
} from './harnesses.js'
import {
  CAPTURE_MANUAL_INSTALL_LABEL,
  CAPTURE_RECORD_COPY_LABEL,
  CAPTURE_RECORD_START_SENTENCE,
  CAPTURE_RECORD_STOP_SENTENCE,
  captureErrorForHarness,
  captureRecordSentenceForHarness,
  captureRowStateWordForHarness,
} from './captureStatus.js'

// The shipped stylesheet, loaded into the jsdom document (vite.config.js sets
// `test.css: true`). Without it the visibility assertion would read the default
// computed style and could not observe a hiding rule.
import './index.css'

//: The words #14907 deleted from the product. Spelled as literals ON PURPOSE:
//: they are no longer exported by any copy module, and this file must not import
//: the thing it is asserting the absence of (a test that reads its expectation
//: from the code under test cannot catch a rename back).
const DELETED_ATTRIBUTION = 'harness reported by your agent'
const DELETED_WORDS = ['not yet observed', 'installed — waiting for first capture']

const SUPPORTED = 'claude'
const OTHER_SUPPORTED = HARNESS_ORDER.find(
  (h) => h !== SUPPORTED && HARNESS_CAPTURE_SUPPORT[h])
const UNSUPPORTED = HARNESS_ORDER.find((h) => !HARNESS_CAPTURE_SUPPORT[h])

const norm = (s) => s.replace(/\s+/g, ' ').trim()
const rowOf = (container, h) => container.querySelector(`#harness-note-${h}`).closest('.harness-status')
const actionOf = (container, h) => rowOf(container, h).querySelector('.harness-record-action')
const stateWordOf = (container, h) => norm(rowOf(container, h).querySelector('.capture-state').textContent)

// The accessible name a screen reader announces for a control: its
// `aria-labelledby` targets when present (HTML-AAM's first rule), else its own
// text. Scoped to the caller's container: `vite.config.js` sets no
// `test.globals`, so RTL's auto-`cleanup()` never registers and earlier renders
// stay in `document.body` — a document-wide lookup could resolve a stale node.
const accessibleName = (el, container) => {
  const ids = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
  if (!ids.length) return norm(el.textContent)
  return norm(ids.map((id) => {
    const target = container.querySelector(`#${id}`)
    assert.ok(target, `aria-labelledby="${id}" must resolve in THIS container`)
    return target.textContent
  }).join(' '))
}

test('#14907 precondition: the harness tables still have the row classes this file needs', () => {
  assert.equal(HARNESS_CAPTURE_SUPPORT[SUPPORTED], true,
    `${SUPPORTED} must be a recordable harness — this file renders it as the "can record" case`)
  assert.ok(OTHER_SUPPORTED, 'a SECOND recordable harness — the per-row naming assertions need one')
  assert.equal(HARNESS_CAPTURE_SUPPORT[UNSUPPORTED], false)
})

// ── 1. the state words ──────────────────────────────────────────────────

test('#14907: the row states Recording / No sessions yet / Off — and only those', () => {
  // The owner's complaint was not that the states were wrong, it was that the
  // WORDS meant nothing ("not observed (no idea wtf that means)"). Two of the
  // four internal states now share one plain word, which is the deliberate part:
  // "did the recorder ever reach us" is not a distinction a user is asked to
  // act on, and both answers mean the same thing to them — nothing has been
  // filed yet.
  //
  // Mutation: revert either label to the internal name (REDs on the word), or
  // give `waiting` its own word (REDs on the collapse).
  const cases = [
    ['recording (a receipt was observed)',
      { session_recording: true, [`session_capture_receipt_${SUPPORTED}`]: true }, 'Recording'],
    ['an install probe but no receipt yet',
      { session_recording: true, [`install_probe_${SUPPORTED}`]: true }, 'No sessions yet'],
    ['nothing observed at all',
      { session_recording: true }, 'No sessions yet'],
    ['the Organization switch is off', { session_recording: false }, 'Off'],
    ['no projection loaded yet', null, 'Off'],
  ]
  for (const [label, state, expected] of cases) {
    assert.equal(captureRowStateWordForHarness(state, SUPPORTED), expected,
      `${label} must read "${expected}"`)
    const { container, unmount } = render(
      <HarnessStatusCard state={state} wizardHarness={null} />)
    const row = rowOf(container, SUPPORTED)
    assert.equal(stateWordOf(container, SUPPORTED), expected,
      `${label}: the RENDERED word must be "${expected}"`)
    for (const deleted of DELETED_WORDS) {
      assert.equal(norm(row.textContent).includes(deleted), false,
        `${label}: "${deleted}" is deleted from the product — the row still renders it`)
    }
    unmount()
  }
})

// ── 2. the action sentence ──────────────────────────────────────────────

test('#14907: a recording row carries the STOP sentence, named for its harness', () => {
  const state = { session_recording: true, [`session_capture_receipt_${SUPPORTED}`]: true }
  const { container } = render(
    <HarnessStatusCard state={state} wizardHarness={null} />)
  const action = actionOf(container, SUPPORTED)
  assert.ok(action, 'a recordable row renders its action')
  assert.equal(norm(action.textContent).includes(CAPTURE_RECORD_STOP_SENTENCE(SUPPORTED)), true,
    'the row must render the copy module\'s stop sentence verbatim')
  assert.equal(norm(action.textContent).includes(`--harness ${SUPPORTED}`), true,
    'the sentence must name THIS row\'s harness — a shared literal cannot serve four rows')
  assert.equal(norm(action.textContent).includes('Start recording'), false,
    'a recording row must not also offer to start')
})

test('#14907: a not-recording row carries the START sentence; a probed row offers STOP', () => {
  // "Not recording" is two states internally (`install-pending` and `waiting`),
  // and the ACTION differs between them for a real reason: `waiting` means a
  // recorder DID reach the server, so telling the agent to install one would
  // install what is already there. The state word collapses; the action does
  // not.
  //
  // Mutation: key the action off the state WORD (a probed row then offers
  // "Start recording" for a recorder that is already installed).
  const never = { session_recording: true }
  const probed = { session_recording: true, [`install_probe_${SUPPORTED}`]: true }
  assert.equal(norm(actionOf(render(
    <HarnessStatusCard state={never} wizardHarness={null} />).container,
    SUPPORTED).textContent).includes(CAPTURE_RECORD_START_SENTENCE(SUPPORTED)), true)
  assert.equal(norm(actionOf(render(
    <HarnessStatusCard state={probed} wizardHarness={null} />).container,
    SUPPORTED).textContent).includes(CAPTURE_RECORD_STOP_SENTENCE(SUPPORTED)), true,
    'a probed harness already has a recorder — the action is to stop it')
})

test('#14907: the action names only the `record` VERB — never `hooks`', () => {
  // `hooks status` / `hooks upgrade` are INTERNAL diagnostics: they must never
  // reach the interface, and the sentence is what the user copies.
  //
  // Mutation: make the sentence emit `tortoise hooks upgrade …`.
  const state = { session_recording: true }
  const sentence = captureRecordSentenceForHarness(state, SUPPORTED)
  assert.equal(sentence.includes('record on'), true)
  assert.equal(/hooks/.test(sentence), false,
    `the user-facing sentence must not name the internal verbs: ${sentence}`)
})

// ── 3. the Copy control, and 4. the copy itself ─────────────────────────

test('#14907: every recordable row has a Copy control NAMED for its own row', () => {
  // Four rows, four controls, one visible word. Without the per-row identity a
  // screen-reader user navigating by control hears "Copy, Copy, Copy, Copy" and
  // cannot tell which harness each sentence belongs to — and WCAG 2.5.3 (Label
  // in Name) requires the visible word to stay IN the name, so the identity is
  // JOINED to it rather than replacing it.
  //
  // Mutation: drop the `aria-labelledby` (four identical names), or reference
  // the row group alone (the visible label disappears from the name).
  const state = { session_recording: true }
  const { container } = render(
    <HarnessStatusCard state={state} wizardHarness={null} />)
  const recordable = HARNESS_ORDER.filter((h) => HARNESS_CAPTURE_SUPPORT[h])
  assert.ok(recordable.length > 1, 'precondition: more than one recordable row')

  const names = recordable.map((h) => {
    const button = actionOf(container, h).querySelector('button')
    assert.ok(button, `${h}: the row renders its Copy control`)
    assert.equal(norm(button.textContent), CAPTURE_RECORD_COPY_LABEL)
    return accessibleName(button, container)
  })
  recordable.forEach((h, i) => {
    assert.equal(names[i].includes(HARNESS_NAMES[h]), true,
      `the ${h} Copy control must name its row — announced "${names[i]}"`)
    assert.equal(names[i].includes(CAPTURE_RECORD_COPY_LABEL), true,
      `the ${h} Copy control must keep its VISIBLE label — announced "${names[i]}"`)
  })
  assert.equal(new Set(names).size, names.length,
    `the Copy controls must be distinguishable — got ${JSON.stringify(names)}`)
})

test('#14907: clicking Copy writes the SENTENCE, and only a resolved write says Copied', async () => {
  // The control's whole value is that the pasted text is the sentence the user
  // saw. #2935's rule applies: `writeText` rejects ASYNCHRONOUSLY on a refused
  // write, so the label may only flip after the promise RESOLVES.
  //
  // Mutation: copy a reconstruction instead of the rendered sentence (REDs on
  // the clipboard payload), or flip the label before awaiting (REDs on the
  // refused-write leg).
  const state = { session_recording: true, [`session_capture_receipt_${SUPPORTED}`]: true }
  const written = []
  const original = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
  try {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async (text) => { written.push(text) } },
    })
    const { container } = render(
      <HarnessStatusCard state={state} wizardHarness={null} />)
    const button = actionOf(container, SUPPORTED).querySelector('button')
    await act(async () => { fireEvent.click(button) })
    assert.deepEqual(written, [CAPTURE_RECORD_STOP_SENTENCE(SUPPORTED)],
      'the clipboard must receive the exact sentence the row renders')
    assert.equal(norm(button.textContent).includes('Copied'), true,
      'a resolved write may claim it copied')

    // the refusal leg: a rejected write must NOT claim success
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async () => { throw new Error('denied') } },
    })
    const second = render(
      <HarnessStatusCard state={state} wizardHarness={null} />)
    const refused = actionOf(second.container, SUPPORTED).querySelector('button')
    await act(async () => { fireEvent.click(refused) })
    assert.equal(norm(refused.textContent).includes('Copied'), false,
      'a REFUSED clipboard write must never read as a success (#2935)')
    assert.equal(norm(second.container.textContent).includes('blocked the clipboard')
      || norm(refused.textContent).includes('failed'), true,
      'a refused write must say so, so the user knows to copy by hand')
  } finally {
    if (original) Object.defineProperty(navigator, 'clipboard', original)
    else delete navigator.clipboard
  }
})

// ── 5. the deleted disclosure ───────────────────────────────────────────

test('#14907: no row carries the deleted attribution, in any state', () => {
  // The disclosure is GONE, not merely conditional: #14907 removed the
  // "· harness reported by your agent" fragment from every row, and the copy
  // constant was deleted with it. This renders the states that used to carry it
  // (a receipt, a probe, a recorded failure) and asserts the words are absent
  // from the whole card.
  //
  // Mutation: re-render the fragment (REDs on every leg).
  const states = [
    { session_recording: true, [`session_capture_receipt_${SUPPORTED}`]: true },
    { session_recording: true, [`install_probe_${SUPPORTED}`]: true },
    { session_recording: true, [`session_capture_last_error_${SUPPORTED}`]: 'timed out' },
    { session_recording: false },
  ]
  for (const state of states) {
    for (const surface of ['settings', 'wizard']) {
      const { container, unmount } = render(
        <HarnessStatusCard state={state}
                           wizardHarness={null} surface={surface} />)
      assert.equal(norm(container.textContent).includes(DELETED_ATTRIBUTION), false,
        `surface=${surface}: the attribution is deleted, but the card renders it for ${JSON.stringify(state)}`)
      unmount()
    }
  }
})

// ── 6. a harness that cannot record ──────────────────────────────────────

test('#14907: an UNSUPPORTED row states why in one line and offers NO control', () => {
  // The owner's other complaint about this panel was a list that "looks
  // clickable and does nothing". A harness with no recorder gets the reason and
  // nothing to press.
  //
  // Mutation: render the action (or a disabled Copy) on an unsupported row.
  const state = { session_recording: true, [`session_capture_receipt_${UNSUPPORTED}`]: true }
  const { container } = render(
    <HarnessStatusCard state={state} wizardHarness={null} surface="settings" />)
  const row = rowOf(container, UNSUPPORTED)
  assert.ok(row, `the ${UNSUPPORTED} row must render`)
  assert.equal(row.querySelectorAll('button').length, 0,
    'an unsupported row must render no control at all')
  assert.equal(row.querySelector('.capture-state'), null,
    'no state word either — the reason replaces it')
  assert.equal(norm(row.textContent).includes(HARNESS_CAPTURE_REASON[UNSUPPORTED]), true,
    'the row states WHY it cannot record')
})

// ── 7. visibility ───────────────────────────────────────────────────────

test('#14907: the action line is VISIBLE — no stylesheet rule hides it', () => {
  // `index.css` is in the document, so a `display: none` on the action (or on an
  // ancestor the card renders) reds here. A source pin cannot see CSS at all —
  // that is the evasion #4915 exists to close.
  assert.ok(document.styleSheets.length > 0,
    'index.css must be loaded into the jsdom document — otherwise the computed-style reads below are vacuous')
  const state = { session_recording: true }
  const { container } = render(
    <HarnessStatusCard state={state} wizardHarness={null} />)
  const hidden = (el) => {
    const cs = window.getComputedStyle(el)
    return cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0'
  }
  let node = actionOf(container, SUPPORTED)
  assert.ok(node, 'the action must exist before it can be checked for visibility')
  while (node && node !== container) {
    assert.ok(!hidden(node),
      `no rule may hide the action or its ancestor <${node.tagName.toLowerCase()} class="${node.className}">`)
    node = node.parentElement
  }
})

// ── 8. the retained surface split (#3513 §2) ────────────────────────────

test('#3513 §2 (retained): the WIZARD mount never carries the manual install recipe', () => {
  // Epic #1714's settled decision #2 is unchanged by #14907: the wizard mount
  // never carries the recipe; only the Settings mount may, collapsed. #14907
  // added the ACTION sentence to both mounts — a sentence to hand the agent is
  // not a recipe, and it replaces the old pointer rather than joining it.
  //
  // Mutation: render `HARNESS_CAPTURE_INSTALL[h]` (or the details block) on the
  // wizard mount.
  const state = { session_recording: true }
  for (const [label, node] of [
    ['default (an undeclared surface must not publish the manual path)',
      <HarnessStatusCard state={state} wizardHarness={null} />],
    ['surface="wizard"',
      <HarnessStatusCard state={state} wizardHarness={null} surface="wizard" />],
  ]) {
    const { container, unmount } = render(node)
    assert.equal(container.querySelector('pre.snippet'), null,
      `${label}: the wizard mount renders NO install command`)
    assert.equal(container.querySelector('details.manual-install'), null,
      `${label}: the wizard mount renders no manual-install disclosure`)
    assert.ok(actionOf(container, SUPPORTED),
      `${label}: the row still renders its action sentence — that is what replaced the pointer`)
    unmount()
  }

  // …and the Settings mount still carries it, COLLAPSED and unconditionally.
  const settings = render(
    <HarnessStatusCard state={state} wizardHarness={null} surface="settings" />)
  const details = rowOf(settings.container, SUPPORTED).querySelector('details.manual-install')
  assert.ok(details, 'the Settings mount renders the manual-install disclosure')
  assert.equal(details.hasAttribute('open'), false, 'collapsed at first paint')
  assert.equal(details.querySelector('pre.snippet').textContent,
    HARNESS_CAPTURE_INSTALL[SUPPORTED], 'the disclosure holds THIS row\'s command')

  // Retained from the deleted `harnessDisclosureDom.test.jsx` (#14935 review):
  // every supported row renders ITS OWN command. A single literal reused for
  // all four rows passed every remaining suite before this assertion existed.
  for (const h of HARNESS_ORDER.filter((x) => HARNESS_CAPTURE_SUPPORT[x])) {
    assert.equal(
      rowOf(settings.container, h).querySelector('details.manual-install pre.snippet').textContent,
      HARNESS_CAPTURE_INSTALL[h],
      `${h}: the neighbouring row renders ITS command — a single literal cannot satisfy them all`)
  }
  // …and an UNSUPPORTED row has no install path, so no disclosure. Without this
  // leg, dropping `supported` from the gate renders an empty <pre> here.
  assert.equal(rowOf(settings.container, UNSUPPORTED).querySelector('details.manual-install'),
    null, 'an unsupported row renders no manual-install disclosure')

  // …and the disclosure is UNCONDITIONAL across install state and the off
  // switch (the recorded #3513 §2 rule): a Settings-first user who never ran
  // the agent has no other path to the recipe. Mutation: gate it on
  // `session_recording` or on a probe — the UserPromptSubmit of that class
  // would silently orphan them.
  const arms = [
    { session_recording: false },
    { session_recording: true, [`install_probe_${SUPPORTED}`]: true },
    { session_recording: true, [`session_capture_receipt_${SUPPORTED}`]: true },
  ]
  for (const arm of arms) {
    const { container, unmount } = render(
      <HarnessStatusCard state={arm} wizardHarness={null} surface="settings" />)
    assert.ok(rowOf(container, SUPPORTED).querySelector('details.manual-install'),
      `the disclosure must render regardless of install state — missing for ${JSON.stringify(arm)}`)
    unmount()
  }
})

test('#3513 §2: each Settings summary NAMES its harness — four rows must not announce the same control', () => {
  // Retained from the deleted `harnessDisclosureDom.test.jsx` (#14935 review):
  // that file was the only RENDER-level guard on the FOUR `details.manual-install`
  // summaries, and deleting it left only the tripwire's literal pin of the
  // attribute TEXT — which never RESOLVES the ids it points at. A rename or a
  // dropped `aria-labelledby` target then makes all four controls announce
  // "Install manually" (the #3700 / WCAG 2.5.3 defect) with both suites green.
  //
  // The ambiguity and the label are TWO claims and only the join satisfies both:
  // naming from author REPLACES name-from-content (HTML-AAM), so referencing the
  // row group ALONE makes the four distinct by silently dropping what they DO.
  //
  // Mutation: drop the note id from the summary's `aria-labelledby` (REDs on the
  // label half), or point all four at one shared label (REDs on distinctness).
  const { container } = render(
    <HarnessStatusCard state={{ session_recording: true }} wizardHarness={null}
                       surface="settings" />)
  const supported = HARNESS_ORDER.filter((h) => HARNESS_CAPTURE_SUPPORT[h])
  assert.ok(supported.length > 1,
    'precondition: more than one supported row renders a summary — otherwise the ambiguity cannot exist')
  const names = supported.map((h) => {
    const summary = rowOf(container, h).querySelector('details.manual-install summary')
    assert.ok(summary, `${h}: the Settings row renders its disclosure summary`)
    return accessibleName(summary, container)
  })
  supported.forEach((h, i) => {
    assert.equal(names[i].includes(HARNESS_NAMES[h]), true,
      `the ${h} summary must name ITS harness — announced "${names[i]}", which does not ` +
      'identify which row the disclosure installs')
    assert.equal(names[i].includes(CAPTURE_MANUAL_INSTALL_LABEL), true,
      `the ${h} summary must announce its VISIBLE label too — announced "${names[i]}", ` +
      `which drops "${CAPTURE_MANUAL_INSTALL_LABEL}": the control no longer says what it does`)
  })
  assert.equal(new Set(names).size, names.length,
    `the supported rows must have DISTINCT accessible names — got ${JSON.stringify(names)}`)
})

test('#14907: the Off row still offers the machine-level START sentence', () => {
  // The Organization switch being off is NOT a reason to withhold the local act:
  // "stop/start recording on THIS machine" is the only thing these rows can do,
  // and the switch that refuses the captures is rendered directly above them.
  // Without this leg a re-added `st !== 'off'` gate would silently drop the Off
  // row's action and Copy control with every suite green (#14935 review).
  //
  // Mutation: gate the action on `captureRowStateWordForHarness(...) !== 'Off'`.
  const off = { session_recording: false }
  assert.equal(captureRecordSentenceForHarness(off, SUPPORTED),
    CAPTURE_RECORD_START_SENTENCE(SUPPORTED),
    'the Off row must still be offered the local START verb')
  const { container } = render(
    <HarnessStatusCard state={off} wizardHarness={null} />)
  const action = actionOf(container, SUPPORTED)
  assert.ok(action, 'the Off row renders its action line')
  assert.equal(norm(action.textContent).includes(CAPTURE_RECORD_START_SENTENCE(SUPPORTED)), true,
    'the Off row renders the start sentence verbatim')
  assert.ok(action.querySelector('button'),
    'the Off row carries its Copy control — no row claims a state while offering no act')
})

// ── the failure line (retained from the deleted file) ───────────────────

test('#3700 / #4896 (retained): a failed attempt still renders its alert, gated on support', () => {
  // The per-harness failure sub-line is unrelated to the deleted disclosure and
  // stays: it renders the recorded server detail inside a `role="alert"`, only
  // on a supported row. It NAMES its harness through a name-only target — never
  // the row group, which carries the state word (describing with that made the
  // announcement restate the row). Without the reference, two rows that each
  // recorded an error announce the identical "Last attempt — timed out" and a
  // screen-reader user cannot tell which harness failed (#14935 review).
  const DETAIL = 'timed out'
  const state = { session_recording: true, [`session_capture_last_error_${SUPPORTED}`]: DETAIL }
  const { container } = render(
    <HarnessStatusCard state={state} wizardHarness={null} />)
  // Scoped to THIS render: vite.config.js sets no `test.globals`, so RTL's
  // auto-cleanup never registers and an earlier test's refusal note (also a
  // `role="alert"`) is still in `document.body`.
  const alert = within(container).getByRole('alert')
  assert.equal(norm(alert.textContent), captureErrorForHarness(state, SUPPORTED))
  assert.ok(alert.textContent.includes(DETAIL))
  assert.equal(alert.textContent.includes(DELETED_ATTRIBUTION), false,
    'the failure sentence must not carry the deleted caveat either')
  assert.equal(rowOf(container, SUPPORTED).querySelector('[role="alert"]'), alert,
    'the alert is a child of the row it belongs to')
  // POSITIVE wiring: the reference must exist AND resolve to the harness name
  // alone. Asserting only that the id exists left the attribute deletable with
  // every suite green.
  const describedBy = alert.getAttribute('aria-describedby') || ''
  assert.match(describedBy, /^harness-alert-name-/,
    'the alert describes itself with the name-only target, not the row group')
  assert.equal(describedBy.includes(`harness-note-${SUPPORTED}`), false,
    'describing with the row group restates the state word in the announcement')
  const describedTarget = container.querySelector(`#${describedBy}`)
  assert.ok(describedTarget, `aria-describedby="${describedBy}" must resolve in THIS container`)
  assert.equal(norm(describedTarget.textContent), HARNESS_NAMES[SUPPORTED],
    'the description must be the harness NAME alone — no state word, no sentence')
})
