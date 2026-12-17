// harnessStatusCard.jsx — the per-harness rows of the Memory sources panel
// (Settings). #14907 stage 4 turned them from STATUSES into ACTIONS.
//
// WHY THIS IS A MODULE, NOT INLINE JSX (#4915). Its deliverable is a RENDERED
// row, and the dashboard's `node --test` suite cannot observe a render:
// `main.jsx` is the whole application (browser globals, live session, CSS) and
// cannot be imported by a test. Before this file existed, the only guard that
// could see the row at all was a static source pin, which is a tripwire and not
// a proof. So the row is an ordinary component with a NARROW prop surface
// (`state`, `surface` — no fetches and no app state of its own; the Copy
// control's three labels are the only local state), which the DOM lane
// (`captureRowsDom.test.jsx`, vitest + jsdom,
// `npm run test:dom`) render and assert: the state word, the action sentence,
// what the Copy control actually writes to the clipboard, the failure alert,
// and the manual-install disclosure's surface split.
//
// WHAT CHANGED IN #14907 stage 4 (this is the render half of that stage):
//
//   * each row is a plain state word — `Recording` / `No sessions yet` / `Off`
//     (`HARNESS_CAPTURE_STATUS_LABEL`, harnesses.js) — plus the ONE real action,
//     as a sentence the user hands to their agent: "Start recording Tortoise
//     sessions on this machine." / "Stop recording …". The user never types a
//     command; Copy carries the sentence and the sentence carries the command
//     (`captureCopySentence`, captureStatus.js), the way the connect prompts
//     carry the MCP URL.
//   * the `· harness reported by your agent` fragment is DELETED (with its
//     constant and its two test files). An action that names the machine it
//     acts on supersedes a caveat that only disclaimed an attribution.
//   * a can't-record harness (Claude Desktop / Web, ChatGPT) renders ONE plain
//     line saying why and NO control — it has no recorder, so an action would
//     be an instruction that cannot work.
//
// WHY NOT A SWITCH PER HARNESS: the server cannot tell which app sent a session
// (the harness is the caller's own declaration, #3700), so a per-harness server
// toggle would be theatre. Recording is stopped where it actually happens — on
// the machine — which is why the action is a command for the agent, not a
// switch. The Organization-wide switch above this list is the server-side stop,
// and it is a different thing.
//
// THE `surface` PROP (#3513 §2). Epic #1714's settled decision #2 (do not
// re-litigate): "The install runs in the agent prompt … the dashboard owns
// STATUS + the off-switch: the WIZARD mount never carries the recipe, while the
// SETTINGS mount may carry a collapsed manual-install disclosure, a
// Settings-first user having no other path to it." #14907 moved the rows out of
// the wizard entirely (recording is decided on the harness step, block 4), so
// every remaining mount is Settings — but the default stays the fail-closed
// `'wizard'`, so a new caller that forgets to declare a surface does not publish
// the manual recipe by accident.
import * as React from 'react'

import {
  HARNESS_CAPTURE_INSTALL,
  HARNESS_CAPTURE_REASON,
  HARNESS_CAPTURE_SUPPORT,
  HARNESS_NAMES,
  HARNESS_ORDER,
} from './harnesses.js'
import {
  CAPTURE_COPY_FAILED_LABEL,
  CAPTURE_COPY_LABEL,
  CAPTURE_COPY_OK_LABEL,
  CAPTURE_MANUAL_INSTALL_LABEL,
  CAPTURE_RECORD_LEGEND,
  captureActionForHarness,
  captureActionLabel,
  captureCopySentence,
  captureErrorForHarness,
  captureScopeForHarness,
  captureScopeLabelForHarness,
  captureStatusForHarness,
  captureStatusLabelForHarness,
} from './captureStatus.js'

/**
 * One row's action: the sentence, and a Copy control that hands it — command and
 * all — to the agent.
 *
 * The clipboard write is the ONLY stateful thing in this module, and it is local
 * to the row (no app state, no effect): three labels so a refused write can
 * never read as a success (the #2935 contract every other copy control in this
 * product keeps — `copyInline` in main.jsx carries the same rule, and this
 * module cannot import it because main.jsx is the application root).
 */
function CaptureAction({ harness, mode, scope = null }) {
  const actionText = captureActionLabel(mode, scope)
  const [label, setLabel] = React.useState(CAPTURE_COPY_LABEL)
  // The announced half. The button's accessible name is deliberately CONSTANT
  // (`aria-label` below — four rows must not announce the same control), so a
  // screen-reader user who presses it learns nothing from the name changing:
  // the visual three-label contract is invisible to them. #14907 review P2
  // measured exactly that, so the outcome is also spoken through a
  // visually-hidden `role="status"` sibling (the #1841 pattern in index.css).
  const [announce, setAnnounce] = React.useState('')
  const timerRef = React.useRef(null)
  // ⛔ OVERLAPPING PRESSES MUST NOT RESOLVE OUT OF ORDER (#14907 review round 4,
  // measured): the clipboard write is awaited with no generation counter, so when
  // two presses overlap and the FIRST one's promise settles LAST, it overwrote
  // the second's outcome — a successful copy could leave the row reading and
  // speaking "Copy failed" for 4 s, the inverse of the contract this control
  // keeps. One monotonic counter: a stale continuation returns without touching
  // label, announcement or timer.
  const pressRef = React.useRef(0)
  // ⛔ AND AN UNMOUNT IS A STALE CONTINUATION TOO (#14907 review round 5, measured):
  // `mode` goes null when the Organization switch flips off, which UNMOUNTS this
  // action block — the cleanup below has already run, so a write that settles
  // afterwards armed a fresh flash timer on a dead component (vi.getTimerCount()
  // === 1 after unmount). Benign under React, but the contract stated here is
  // "the timer is cancelled on unmount", so it is made true.
  const mountedRef = React.useRef(true)
  const copy = async () => {
    const press = (pressRef.current += 1)
    // ⛔ CLEAR BEFORE THE OUTCOME, NOT ONLY IN THE TIMER (#14907 review round 3,
    // measured with a MutationObserver on the region): React bails out when the
    // same string is set again, so a re-press while the region still held the
    // previous outcome produced ZERO DOM mutations and announced NOTHING — and on
    // the FAILURE path the window is 4 s, which is exactly the retry case (the
    // copy just failed, the user presses again). Clearing first makes every
    // press a change, including two presses inside one flash window.
    setAnnounce('')
    let ok = false
    try {
      await navigator.clipboard.writeText(captureCopySentence(harness, mode, scope))
      ok = true
    } catch {
      ok = false
    }
    // a later press owns the row, or the row is gone: touch nothing.
    if (!mountedRef.current || press !== pressRef.current) return
    const shown = ok ? CAPTURE_COPY_OK_LABEL : CAPTURE_COPY_FAILED_LABEL
    setLabel(shown)
    // The announcement carries only the OUTCOME: which harness and which
    // direction is already the pressed button's own accessible name, so naming
    // it again would announce the row twice. `HARNESS_NAMES` is deliberately
    // not read here — a new live read site of a copy constant is a pinned
    // shipped change (the #3802 census in wizardArchived.test.js), and this
    // line has no reason to move that pin.
    setAnnounce(shown)
    // The timer is CANCELLED on unmount rather than merely value-guarded: this
    // row is reconciled in place across state changes, so a pending timer from
    // a previous mode would truncate the next flash (#2935 round 4).
    // The timer restores the VISUAL label and returns the announcement to
    // "nothing said", so the row does not hold a stale outcome indefinitely. It
    // is NOT what makes a re-press announce — the `setAnnounce('')` at the top of
    // this handler is (see its note); this line only keeps the resting state
    // honest.
    if (timerRef.current) clearTimeout(timerRef.current)
    timerRef.current = setTimeout(() => {
      setLabel(CAPTURE_COPY_LABEL)
      setAnnounce('')
    }, ok ? 1600 : 4000)
  }
  // ⛔ RE-ARM ON SETUP, not only disarm on cleanup (#14959 review P2, measured).
  // A one-way latch is FALSE after an artificial cleanup and never comes back, so
  // under React's StrictMode setup→cleanup→setup double-invoke the guard below
  // suppressed EVERY outcome and the Copy control went inert: rendered inside
  // `<React.StrictMode>`, a click left the label at `Copy` and the live region
  // empty — while the whole static suite stayed green (main.jsx does not currently
  // wrap `<App />` in StrictMode, which is why no gate saw it). The effect body
  // therefore sets the flag as well as clearing it; `captureRowsDom.test.jsx` pins
  // the StrictMode arm so a future one-way latch reds.
  React.useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      if (timerRef.current) clearTimeout(timerRef.current)
    }
  }, [])
  return (
    <div className="harness-status-action">
      <p className="dim small">{actionText}</p>
      <button
        type="button"
        className="ghost small"
        onClick={copy}
        // The action sentence is the control's own text above it, so the
        // accessible name is the ACTION plus which harness and which direction
        // it applies to — four rows must not announce the same control.
        aria-label={`${CAPTURE_COPY_LABEL} — ${actionText} (${HARNESS_NAMES[harness]})`}
      >
        {label}
      </button>
      {/* The spoken outcome. Empty until the first press, so the region exists
          (a live region inserted at announce time is not reliably announced)
          but says nothing on mount. */}
      <span className="sr-only" role="status" aria-live="polite">{announce}</span>
    </div>
  )
}

export function HarnessStatusCard({ state, surface = 'wizard' }) {
  const statusWord = (h) => captureStatusLabelForHarness(state, h)
  const lastError = (h) => captureErrorForHarness(state, h)
  const actionMode = (h) => captureActionForHarness(state, h)

  return (
    <div className="harness-statuses">
      {HARNESS_ORDER.map((h) => {
        const supported = !!HARNESS_CAPTURE_SUPPORT[h]
        const mode = actionMode(h)
        const scope = captureScopeForHarness(state, h)
        const scopeLabel = captureScopeLabelForHarness(state, h)
        return (
          <div key={h} className={`harness-status status-${captureStatusForHarness(state, h)}`}>
            {/* The polite live region is scoped to the HEAD — the harness name
                and its state word — so it announces the row's state without
                reading the action sentence and the failure line as one blast.
                review P2-3: an unsupported harness renders the REASON, with no
                state word and no action (it has no install path, so a
                per-harness control would be an instruction that cannot work). */}
            <div className="harness-status-head" aria-live="polite">
              <span className="harness-status-name" id={`harness-note-${h}`}>
                <strong>{HARNESS_NAMES[h]}</strong>
              </span>
              {supported && (
                <span className="harness-status-badges">
                  <span className="capture-state">{statusWord(h)}</span>
                  {scopeLabel && <span className="capture-scope dim small">{scopeLabel}</span>}
                </span>
              )}
            </div>
            {!supported && <p className="dim small">{HARNESS_CAPTURE_REASON[h]}</p>}
            {/* #14907: the one real action. `mode === null` covers the `off`
                row (the Organization switch is off — a local recorder verb
                cannot turn that back on) and every unsupported row. */}
            {mode && <CaptureAction harness={h} mode={mode} scope={scope} />}
            {/* The Settings mount is the ONE recorded exception (epic decision
                #2): it renders the manual recipe COLLAPSED and UNCONDITIONALLY
                — regardless of install state and of the recording switch —
                because a Settings-first user who never saw the agent prompt
                would otherwise be pointed at a prompt they never saw, and a
                redundant disclosure is strictly better than an orphaned
                pointer. A collapsed <details> is not a second install surface:
                it cannot disagree with the prompt until the user opens it. */}
            {surface === 'settings' && supported && (
              <details className="manual-install">
                {/* The summary is a native tab stop with its own accessible
                    name, and this mount renders one per supported harness —
                    four controls announcing the identical "Install manually"
                    unless it names its OWN row. `aria-labelledby` therefore
                    lists BOTH ids: the LABEL first, then the row's name group.
                    Name-from-author REPLACES name-from-content (HTML-AAM), so
                    referencing the row group ALONE silently discards the
                    visible text and WCAG 2.5.3 (Label in Name) fails. */}
                <summary className="dim small"
                         aria-labelledby={`manual-install-label-${h} harness-note-${h}`}>
                  <span id={`manual-install-label-${h}`}>{CAPTURE_MANUAL_INSTALL_LABEL}</span>
                </summary>
                <pre className="snippet">{HARNESS_CAPTURE_INSTALL[h]}</pre>
              </details>
            )}
            {supported && lastError(h) && <p className="error small" role="alert" aria-describedby={`harness-note-${h}`}>{lastError(h)}</p>}
          </div>
        )
      })}
      {/* #14907: the legend UNDER the list — it names the function, not the
          plumbing (`hooks status` / `hooks upgrade` never appear in the
          interface), and it says who runs it, because the user never types a
          command.
          ⛔ RENDERED ONLY WHEN SOME ROW ACTUALLY OFFERS AN ACTION (#14907 stage 4
          review, P2). With the Organization switch off every row is `Off` and
          renders NO control, so an unconditional legend would promise "Copy
          hands your agent the command" over a list with nothing to copy — and
          claim that `tortoise record on` "starts recording on this machine"
          about the one state a local verb cannot leave (the note above the list
          says so in the other direction). */}
      {HARNESS_ORDER.some((h) => actionMode(h)) && (
        <p className="dim small">{CAPTURE_RECORD_LEGEND}</p>
      )}
    </div>
  )
}
