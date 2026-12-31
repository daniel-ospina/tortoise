// dialogContainmentTripwire.test.js — #2577 static tripwire (node --test,
// zero-dep, same convention as the other main.jsx/index.css tripwires).
//
// WHY A SOURCE PIN AND NOT ONLY THE UNIT TESTS. dialogFocus.test.js proves the
// containment helpers are CORRECT; it cannot prove any dialog CALLS them. A
// helper that is never wired is a no-op, and the regression it hides is exactly
// what #2577 closes: aria-modal dialogs that announce themselves as modal
// while their background stays reachable to Tab and to a screen reader's virtual
// cursor. This file pins every call site in the app shell — the three #2577
// named (create-team, reveal-key, ReauthDialog) plus #2728's Configured-packs
// dialog, which was added afterwards and is the fourth aria-modal surface.
//
// It pins SHAPE, not behaviour: the real DOM behaviour of containment + the
// `inert` attribute lives in dialogContainmentDom.test.jsx (the vitest/jsdom
// lane), and the pure logic in dialogFocus.test.js. The extractor helpers are
// self-tested so this tripwire cannot silently rot into a no-op.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

const here = dirname(fileURLToPath(import.meta.url))
const mainJsx = readFileSync(join(here, 'main.jsx'), 'utf8')
const profileJsx = readFileSync(join(here, 'profile.jsx'), 'utf8')
const knowledgeSourcesJsx = readFileSync(join(here, 'KnowledgeSourcesView.jsx'), 'utf8')
const focusJs = readFileSync(join(here, 'dialogFocus.js'), 'utf8')

/** The source window starting at `needle` (asserted present). */
function windowFrom(src, needle, after) {
  const i = src.indexOf(needle)
  assert.ok(i >= 0, `expected source to contain ${JSON.stringify(needle)}`)
  return src.slice(i, i + after)
}

/** The source window ending just after `needle` (asserted present). */
function windowBefore(src, needle, before) {
  const i = src.indexOf(needle)
  assert.ok(i >= 0, `expected source to contain ${JSON.stringify(needle)}`)
  return src.slice(Math.max(0, i - before), i + needle.length)
}

/** Number of non-overlapping occurrences of `needle`. */
function count(src, needle) {
  return src.split(needle).length - 1
}

test('#2577: the tripwire extractor is not a no-op', () => {
  const src = 'aa START middle END zz'
  assert.equal(windowFrom(src, 'START', 12), 'START middle')
  assert.equal(count(src, 'START'), 1)
  assert.equal(count(src, 'MISSING'), 0)
  assert.throws(() => windowFrom(src, 'NOPE', 5), /expected source to contain/)
})

test('#2577: dialogFocus exports the containment helpers', () => {
  assert.match(focusJs, /export const FOCUSABLE_SELECTOR/)
  assert.match(focusJs, /export function focusableWithin\(/)
  assert.match(focusJs, /export function containTabFocus\(/)
  assert.match(focusJs, /export function applyBackgroundInert\(/)
})

test('#2577: all four dialogs wrap Tab/Shift+Tab via containTabFocus', () => {
  // #8670 added the remainder of the family (captured-session delete, key-create,
  // graph delete, integration coming-soon), so this is the family TOTAL in
  // main.jsx: #2577's three + #2728's packs dialog + those four. The per-surface
  // pins for the remainder live in dialogContainmentRemainderTripwire.test.js —
  // this count is the tripwire that a new aria-modal call site cannot land
  // unwired without reddening a test.
  // #14907 wave 3 added the wizard's ADVANCE WARNING (the one dialog in the
  // wizard): it is a real modal, so it owes the same containment, and the count
  // moves 7 → 8 rather than the new surface slipping in unwired.
  // #16013 added the GitHub issues/docs source-configuration modal: 8 → 9.
  // #17585 / D19 Option A relocated captured-session delete from main.jsx into
  // KnowledgeSourcesView.jsx (`Knowledge → Sources`), so main.jsx holds 8 and
  // KnowledgeSourcesView.jsx holds 1 (all 9 still wired & pinned).
  assert.equal(count(mainJsx, 'containTabFocus(e.currentTarget'), 8,
    'create-team + reveal-key + configured-packs + the three remaining #8670 main.jsx surfaces + the #14907 advance warning '
    + '+ the #16013 source modal must each call containTabFocus on Tab')
  assert.equal(count(knowledgeSourcesJsx, 'containTabFocus(e.currentTarget'), 1,
    'captured-session delete in KnowledgeSourcesView.jsx must call containTabFocus on Tab')
  assert.match(windowFrom(mainJsx, 'aria-labelledby="integration-source-modal-title"', 900),
    /containTabFocus\(e\.currentTarget, \{ shiftKey: e\.shiftKey \}\)/,
    '#16013 source modal: Tab containment')
  assert.match(windowFrom(mainJsx, 'aria-labelledby="integration-source-modal-title"', 260),
    /tabIndex=\{-1\}/,
    '#16013 source modal: the dialog container can hold focus when controls are busy')
  assert.match(windowFrom(mainJsx, 'aria-labelledby="wizard-advance-warn-title"', 900),
    /containTabFocus\(e\.currentTarget, \{ shiftKey: e\.shiftKey \}\)/,
    '#14907 advance warning: Tab containment')
  assert.match(windowFrom(mainJsx, 'aria-labelledby="wizard-advance-warn-title"', 260),
    /tabIndex=\{-1\}/,
    '#14907 advance warning: the dialog container can hold focus while it loads')
  // anchored on each dialog's own identity, not on attribute adjacency: a new
  // attribute must not be able to red this wiring pin
  assert.ok(mainJsx.includes('ref={createTeamDialogRef}'), 'create-team inert ref present')
  assert.match(windowFrom(mainJsx, 'ref={createTeamDialogRef}', 80), /tabIndex=\{-1\}/,
    'create-team: the dialog container can hold focus when every control is disabled')
  assert.ok(mainJsx.includes('ref={revealKeyDialogRef}'), 'reveal-key inert ref present')
  assert.match(windowFrom(mainJsx, 'ref={revealKeyDialogRef}', 80), /tabIndex=\{-1\}/,
    'reveal-key: the dialog container can hold focus when every control is disabled')
  assert.match(
    windowFrom(mainJsx, "aria-labelledby={createTeamMode", 1200),
    /containTabFocus\(e\.currentTarget/,
    'create-team dialog: Tab containment')
  assert.match(
    windowFrom(mainJsx, 'aria-label="New key — shown once"', 700),
    /containTabFocus\(e\.currentTarget/,
    'reveal-key dialog: Tab containment')
  assert.equal(count(profileJsx, 'containTabFocus(e.currentTarget'), 1)
  // #2728's Configured-packs dialog is a FOURTH aria-modal surface — it was
  // shipped announcing modality with neither obligation, the exact pattern
  // #2577 exists to prevent. Anchored on its own title id.
  assert.match(
    windowFrom(mainJsx, 'aria-labelledby="packs-modal-title"', 900),
    /containTabFocus\(e\.currentTarget/,
    'Configured-packs dialog: Tab containment')
  assert.match(windowFrom(mainJsx, 'aria-labelledby="packs-modal-title"', 240),
    /tabIndex=\{-1\}/,
    'Configured-packs: the dialog container can hold focus when every control is disabled')
  assert.ok(mainJsx.includes('ref={dialogRef}'), 'Configured-packs inert ref present')
  assert.ok(profileJsx.includes('ref={dialogRef}'), 'ReauthDialog inert ref present')
  assert.match(windowFrom(profileJsx, 'ref={dialogRef}', 80), /tabIndex=\{-1\}/,
    'ReauthDialog: the dialog container can hold focus when every control is disabled')
  assert.match(
    windowFrom(profileJsx, 'aria-label="Confirm it\'s you"', 700),
    /containTabFocus\(e\.currentTarget/,
    'ReauthDialog: Tab containment')
})

test('#2577: all four dialogs make the background inert while open, cleanup-guarded', () => {
  // Family total (see the Tab count above): #2577's three + #2728's packs dialog
  // + the four #8670 surfaces in this file's JSX … plus the TWO #8670 dialogs
  // whose card lives in a hook-free module (githubDisconnect.js /
  // accountDeletion.js): their inert effect is the parent's, so it lands here.
  // Tab containment for those two is the module's own half and is pinned by
  // dialogContainmentRemainderTripwire.test.js.
  // #14907 wave 3: 9 → 10 for the wizard's advance warning (keyed on the DERIVED
  // `wizardAdvanceWarnArmed`, so the release runs on close).
  // #16013: 10 → 11 for the GitHub issues/docs source modal (`sourceModalArmed`).
  // #17585 / D19 Option A: captured-session delete moved to KnowledgeSourcesView.jsx
  // (11 → 10 in main.jsx + 1 in KnowledgeSourcesView.jsx).
  assert.equal(count(mainJsx, 'applyBackgroundInert(el, document)'), 10)
  assert.equal(count(knowledgeSourcesJsx, 'applyBackgroundInert(el, document)'), 1)
  assert.equal(count(profileJsx, 'applyBackgroundInert(el, document)'), 1)
  // each effect is guarded on a real document (node/SSR) and returns a
  // cleanup — a missing cleanup leaves the page inert forever
  for (const [name, src, open] of [
    ['create-team', mainJsx, 'createTeamOpen'],
    ['reveal-key', mainJsx, 'revealKey'],
    ['configured-packs', mainJsx, 'packsGraphId'],
  ]) {
    const effect = windowFrom(src, `if (!${open} || typeof document === 'undefined')`, 460)
    assert.match(effect, /applyBackgroundInert\(el, document\)/, `${name}: inert effect`)
    assert.match(effect, /return \(\) => \{[^}]*release\(\) \}/, `${name}: cleanup returned`)
  }
  // the close paths release inert BEFORE restoreFocus — an inert element is
  // not focusable, so a synchronous restore would otherwise silently no-op
  assert.match(mainJsx, /function closeCreateTeam\(\) \{[^}]*createTeamInertRef\.current\(\)[^}]*restoreFocus\(createTeamRestoreRef\)/,
    'create-team: inert released before focus restore')
  assert.match(mainJsx, /function closeRevealKey\(\) \{[^}]*revealKeyInertRef\.current\(\)[^}]*restoreFocus\(revealRestoreRef\)/,
    'reveal-key: inert released before focus restore')
  assert.match(mainJsx, /function closePacksModal\(\) \{[^}]*packsInertRef\.current\(\)[^}]*deferRestoreFocus\(packsTriggerRef\)/,
    'configured-packs: inert released before focus restore')
  const reauth = windowFrom(profileJsx, 'applyBackgroundInert(el, document)', 200)
  assert.match(reauth, /\}, \[open\]\)/, 'ReauthDialog: effect keyed on open')
  assert.match(
    windowFrom(profileJsx, 'if (!open || typeof document === \'undefined\')', 400),
    /return applyBackgroundInert\(el, document\)/,
    'ReauthDialog: cleanup returned')
  // ReauthDialog's onClose already defers restore via deferRestoreFocus
  // (closeReauth), so its focus restore lands after this cleanup — pinned
  // where it is defined.
  assert.match(mainJsx, /deferRestoreFocus\(reauthRestoreRef\)/,
    'ReauthDialog: restore stays deferred past the inert cleanup')
})

test('#2577: #2392 focus-restore semantics are preserved', () => {
  // the minimal set must still be there: capture + restore at the close paths
  assert.match(mainJsx, /import \{[^}]*restoreFocus[^}]*\} from '\.\/dialogFocus\.js'/)
  assert.match(mainJsx, /function closeCreateTeam\(\)/)
  assert.match(mainJsx, /function closeRevealKey\(\)/)
  assert.match(mainJsx, /restoreFocus\(createTeamRestoreRef\)/)
  assert.match(mainJsx, /restoreFocus\(revealRestoreRef\)/)
  // and the dialogs are still declared modal — an inert-trapped dialog must
  // keep announcing itself as one (a11y-relevant, not cosmetic)
  assert.ok(count(mainJsx, 'aria-modal="true"') >= 4,
    'the aria-modal dialogs are still declared modal')
  assert.match(windowBefore(mainJsx, 'aria-labelledby={createTeamMode', 160), /aria-modal="true"/)
  assert.match(windowBefore(profileJsx, 'aria-label="Confirm it\'s you"', 140), /aria-modal="true"/)
})
