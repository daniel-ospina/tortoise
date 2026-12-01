// harnessStatusCard.jsx — the per-harness recording rows of the Memory sources
// panel (Settings → Memory sources).
//
// WHY THIS IS A MODULE, NOT INLINE JSX (#4915). Its original deliverable was a
// RENDERED disclosure (#3700: "harness reported by your agent" beside the
// harness name), and the dashboard's `node --test` suite cannot observe a
// render: `main.jsx` is the whole application (browser globals, live session,
// CSS) and cannot be imported by a test. Before this file existed, the only
// guard that could see the row was a static source pin
// (`harnessRowsTripwire.test.js`), which is a tripwire and not a proof —
// review of PR #4890 showed each hardening of it inviting the next evasion.
//
// So the row is an ordinary component with a NARROW prop surface (`state`,
// `wizardHarness`, `surface` — no effects, no fetches, no app state), which the
// DOM lane (`harnessRowsDom.test.jsx`, vitest + jsdom,
// `npm run test:dom`) renders and asserts: the state words, the action
// sentence, the Copy control and its clipboard outcome, the absence of the
// deleted attribution, and — because the config loads `index.css` into the
// document — that no rule HIDES the action. The static tripwire stays as the
// cheap accretion guard it is.
//
// #14907 REWROTE THE ROW. The owner's live walk-through of this page found a
// dead list ("rows look clickable and do nothing"), a state vocabulary that
// meant nothing ("not observed — no idea wtf that means"), and a disclosure
// nobody read. So the row is now:
//
//   <name>                                    <state word>
//   <one sentence to hand the agent>          [Copy]
//   <the collapsed manual-install recipe, Settings mount only>
//   <the recorded failure, if any>
//
// The state words are `Recording` / `No sessions yet` / `Off`
// (`captureRowStateWordForHarness`), the action is the sentence the agent must
// run (`captureRecordSentenceForHarness` compose the `tortoise record on|off`
// verb), and a harness that cannot record gets one plain reason and NO control.
// Copy lives in `captureStatus.js` / `harnesses.js`; this module renders their
// values and authors none — the ONE user-visible string it holds is the
// clipboard-failure explanation, and it comes from the copy module too. (The
// `Copied to clipboard` announcement in the same block is the stated exception:
// it is an accessible-only status string, not a label.)
//
// #3513 §2 — THE `surface` PROP, AND WHY THE RECIPE IS NOT THE SHARED ROW'S.
// Epic #1714's settled decision #2 (do not re-litigate): "The install runs in
// the agent prompt … the dashboard owns STATUS + the off-switch: the WIZARD
// mount never carries the recipe, while the SETTINGS mount may carry a
// collapsed manual-install disclosure, a Settings-first user having no other
// path to it." #14907 does not change that split: it REPLACED the old install
// pointer with the action sentence (a sentence to hand the agent is not a
// recipe), and the collapsed recipe stays on the Settings mount only. The
// default is `'wizard'` deliberately (fail-closed): a caller that does not
// declare a surface must not publish the manual path.
import React from 'react'

import {
  HARNESS_CAPTURE_INSTALL,
  HARNESS_CAPTURE_REASON,
  HARNESS_CAPTURE_SUPPORT,
  HARNESS_NAMES,
  HARNESS_ORDER,
} from './harnesses.js'
import {
  CAPTURE_MANUAL_INSTALL_LABEL,
  CAPTURE_RECORD_COPIED_LABEL,
  CAPTURE_RECORD_COPY_FAILED_LABEL,
  CAPTURE_RECORD_COPY_FAILED_NOTE,
  CAPTURE_RECORD_COPY_LABEL,
  captureErrorForHarness,
  captureRecordSentenceForHarness,
  captureRowStateWordForHarness,
  captureStatusForHarness,
} from './captureStatus.js'

// #2935: a copy control must not claim a success it did not have.
// `navigator.clipboard.writeText` returns a promise that REJECTS asynchronously
// on a refused write, so a synchronous `try/catch` never sees it — every such
// site once flipped its label to "Copied" over an unchanged clipboard. Await the
// write, then decide.
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}

// The per-row Copy control (#14907). Its own small component so the timer and
// the refusal state are per ROW: one shared "Copied ✓" would relabel four rows
// for a copy only one of them performed.
function RecordSentenceCopy({ harness, sentence }) {
  const [outcome, setOutcome] = React.useState(null) // null | 'copied' | 'failed'
  const timerRef = React.useRef(null)
  // #2935 (review P2): the rows are reconciled IN PLACE across a harness switch
  // or a recording change, so a refusal (or a success) on one sentence must not
  // survive onto the NEXT one — a payload never attempted.
  React.useLayoutEffect(() => {
    setOutcome(null)
    return () => clearTimeout(timerRef.current)
  }, [sentence])
  const label = outcome === 'copied'
    ? CAPTURE_RECORD_COPIED_LABEL
    : (outcome === 'failed' ? CAPTURE_RECORD_COPY_FAILED_LABEL : CAPTURE_RECORD_COPY_LABEL)
  return (
    <>
      <button
        type="button"
        className="ghost small"
        // Four rows, four controls, one visible word: the name JOINS the visible
        // label to this row's identity, the same construction the manual-install
        // summary uses. Reference the row group ALONE and the visible label is
        // dropped from the name (name-from-author replaces name-from-content,
        // HTML-AAM), which fails WCAG 2.5.3 (Label in Name).
        aria-labelledby={`record-copy-label-${harness} harness-note-${harness}`}
        onClick={async () => {
          const ok = await copyText(sentence)
          setOutcome(ok ? 'copied' : 'failed')
          clearTimeout(timerRef.current)
          timerRef.current = setTimeout(() => setOutcome(null), ok ? 1600 : 4000)
        }}
      >
        <span id={`record-copy-label-${harness}`}>{label}</span>
      </button>
      {/* The outcome announced to a screen reader (the label flip is sighted
          only), and — on a refused write — the fallback that keeps the sentence
          usable: it is already on screen, the user selects and copies it. */}
      <span className="sr-only" role="status" aria-live="polite">
        {outcome === 'copied' ? 'Copied to clipboard' : ''}
      </span>
      {outcome === 'failed' && (
        <p className="error small" role="alert">{CAPTURE_RECORD_COPY_FAILED_NOTE}</p>
      )}
    </>
  )
}

export function HarnessStatusCard({ state, wizardHarness, surface = 'wizard' }) {
  const status = (h) => captureStatusForHarness(state, h)
  const lastError = (h) => captureErrorForHarness(state, h)
  const stateWord = (h) => captureRowStateWordForHarness(state, h)
  const recordSentence = (h) => captureRecordSentenceForHarness(state, h)
  // ⛔ The recording SWITCH is not a prop any more (#14907). The row's honesty
  // about it lives inside `captureStatusForHarness` — with the Organization
  // switch off, no row may claim `Recording` whatever this machine has
  // installed, because the server refuses the captures — and the switch itself
  // renders beside these rows. A prop nothing reads is a second, silently
  // ignored input to a claim about recording, so it was removed rather than
  // left in the signature.

  return (
    <div className="harness-statuses">
      {HARNESS_ORDER.map((h) => {
        const st = status(h)
        const supported = !!HARNESS_CAPTURE_SUPPORT[h]
        const isCurrent = wizardHarness && h === wizardHarness
        const sentence = recordSentence(h)
        return (
          <div key={h} className={`harness-status status-${st}${isCurrent ? ' current' : ''}`}>
            {/* The polite live region is scoped to the HEAD — the harness name and
                the state word — so it never announces the multi-line sentence or
                the recipe below. #14907 removed the attribution that used to sit
                in this group; the name and the state word are all that remain,
                which is exactly what a user needs to hear. */}
            <div className="harness-status-head" aria-live="polite">
              <span className="harness-status-name" id={`harness-note-${h}`}>
                <strong>{HARNESS_NAMES[h]}</strong>
              </span>
              {supported && <span className="capture-state">{stateWord(h)}</span>}
            </div>
            {/* A harness with no recorder gets ONE plain line saying why, and no
                control: a button that cannot act is the "looks clickable and
                does nothing" defect this panel was rebuilt to remove. */}
            {!supported && <p className="dim small">{HARNESS_CAPTURE_REASON[h]}</p>}
            {/* #14907: the ONE real action, as a sentence to hand the agent. The
                user never types a shell command; the agent receives the verb
                with its blast radius stated. */}
            {supported && sentence && (
              // A <div>, not a <p>: the control below can render its own
              // refusal explanation, and a <p> inside a <p> is invalid markup.
              <div className="harness-record-action dim small">
                <span className="harness-record-sentence">{sentence}</span>{' '}
                <RecordSentenceCopy harness={h} sentence={sentence} />
              </div>
            )}
            {/* The Settings mount is the ONE recorded exception to "the wizard
                owns setup" (epic decision #2). It renders the manual recipe
                COLLAPSED and UNCONDITIONALLY — regardless of install state and of
                the recording switch — because a Settings-first user who never saw
                the agent prompt would otherwise have no path to it. A collapsed
                <details> is not a second install surface: it cannot disagree with
                the agent prompt until the user opens it. */}
            {surface === 'settings' && supported && (
              <details className="manual-install">
                {/* The summary is a native tab stop with its own accessible name,
                    and this mount renders one per supported harness — four
                    controls announcing the identical "Install manually" unless
                    it names its OWN row. `aria-labelledby` therefore lists BOTH
                    ids: the LABEL first, then the name group (name-from-author
                    REPLACES name-from-content, HTML-AAM, so the row group alone
                    would drop the visible label and fail WCAG 2.5.3). */}
                <summary className="dim small"
                         aria-labelledby={`manual-install-label-${h} harness-note-${h}`}>
                  <span id={`manual-install-label-${h}`}>{CAPTURE_MANUAL_INSTALL_LABEL}</span>
                </summary>
                <pre className="snippet">{HARNESS_CAPTURE_INSTALL[h]}</pre>
              </details>
            )}
            {supported && lastError(h) && (
              <>
                {/* The alert NAMES its harness through this name-only target.
                    It must NOT describe itself with the row group
                    (`harness-note-${h}`): that group carries the state word,
                    so describing with it announced "Claude Code ·
                    No sessions yet · Last attempt — timed out" — restating the
                    row instead of leading with the failure (the tripwire pins
                    this exact ban). Without ANY description, two rows that each
                    recorded an error announce the identical "Last attempt —
                    timed out" and a screen-reader user cannot tell which
                    harness failed, because `captureErrorForHarness` names no
                    harness either. */}
                <span className="sr-only" id={`harness-alert-name-${h}`}>
                  {HARNESS_NAMES[h]}
                </span>
                <p className="error small" role="alert"
                   aria-describedby={`harness-alert-name-${h}`}>
                  {lastError(h)}
                </p>
              </>
            )}
          </div>
        )
      })}
    </div>
  )
}
