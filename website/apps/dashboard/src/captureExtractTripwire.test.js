// captureExtractTripwire.test.js — static tripwires for #4258, the per-org
// "capture also extracts into memory" setting (owner ruling on #3892).
//
// main.jsx has no React runtime harness, so — mirroring the other main.jsx
// tripwires — the source structure that must hold is pinned HERE:
//   1. the handler PATCHes the EXISTING /v1/onboarding/state endpoint with the
//      `capture_extract` key (no new endpoint, no new surface, #3863);
//   2. the MemorySources control reads the setting with ABSENCE = ON
//      (`!== false`) and toggles it;
//   3. the LIVE Settings surface passes the handler through.
// The server-side behaviour (store-only on OFF) is proven by the Python tests
// (tests/test_session_extraction_modes.py).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

const here = dirname(fileURLToPath(import.meta.url))
const mainJsx = readFileSync(join(here, 'main.jsx'), 'utf8')

function slice(startMarker, endMarker, label) {
  const start = mainJsx.indexOf(startMarker)
  assert.notEqual(start, -1, `${label}: start marker not found (${startMarker})`)
  const end = mainJsx.indexOf(endMarker, start + 1)
  assert.notEqual(end, -1, `${label}: end marker not found (${endMarker}) — refusing a slice to EOF`)
  assert.ok(end > start, `${label}: end marker precedes start`)
  return mainJsx.slice(start, end)
}

test('#4258: toggleCaptureExtract PATCHes the existing onboarding-state endpoint', () => {
  const body = slice(
    'async function toggleCaptureExtract(next)',
    'async function toggleIssues(',
    'toggleCaptureExtract',
  )
  assert.match(body, /api\(`\/v1\/onboarding\/state\$\{onboardingTeamQ\(\)\}`/,
    'the handler must PATCH the EXISTING /v1/onboarding/state endpoint (no new surface)')
  assert.match(body, /method: 'PATCH'/, 'the handler must use PATCH')
  assert.match(body, /JSON\.stringify\(\{ capture_extract: next \}\)/,
    'the handler must send the capture_extract key')
  assert.match(body, /setMemoryBusy\('extract'\)/,
    'the handler must own its busy slot so concurrent toggles are single-flight')
  assert.match(body, /setRowError\('extract'/,
    'the handler must surface a per-row error')
})

test('#4258: MemorySources reads capture_extract with absence = ON and toggles it', () => {
  const read = slice('const sessionsOn = !!state.session_recording',
    'const docsIndexed =', 'extractOn read')
  assert.match(read, /const extractOn = state\.capture_extract !== false/,
    'absence must read ON (only an explicit false disables extraction)')

  const row = slice('Extraction toggle (#4258)',
    'End extraction toggle (#4258)', 'extraction row')
  assert.match(row, /aria-checked=\{extractOn\}/, 'the switch reflects the setting')
  assert.match(row, /onToggleCaptureExtract\(!extractOn\)/, 'the switch toggles the setting')
  assert.match(row, /disabled=\{!!memoryBusy \|\| !sessionsOn\}/,
    'the switch is disabled while ANY memory row is busy and when recording is off')
  assert.match(row, /memoryErrors\.extract/, 'the row renders its own error')
})

test('#4258: the LIVE Settings surface passes the handler (archived wizard stays untouched)', () => {
  // the live memorySourcesProps object (Settings tab) must carry the handler.
  assert.match(mainJsx, /onToggleCaptureExtract: toggleCaptureExtract,/,
    'the Settings memorySourcesProps must pass onToggleCaptureExtract')
  // The ARCHIVED wizard block is line-count-pinned by overview.test.js (#2361)
  // and site-pinned by overviewSettings.test.js (DE2E-2), so its call site must
  // NOT gain the prop — the component therefore defaults it.
  assert.match(mainJsx, /onToggleCaptureExtract = null/,
    'MemorySources must default the optional handler to null for the archived call site')
  assert.match(mainJsx, /\{onToggleCaptureExtract && \(/,
    'the row must not render where no handler exists (the archived wizard)')
  assert.match(mainJsx, /onToggleCaptureExtract\(!extractOn\)/,
    'the defaulted prop must be the one the row invokes')
})

// ── #14907: the harness step's ONE recording control ────────────────────────
// The spec's block 4 is "one switch … writing `session_recording` **and**
// `capture_extract` in one request". That is this PR's only new WRITE path, and
// a review finding measured that it was pinned by nothing: dropping
// `capture_extract` from the body, or dropping the `capture_extract !== false`
// conjunct from the ON-state derivation, left the whole JS suite green (166/0
// on the affected files), and no e2e touches the switch either. These three
// assertions are the ones those mutants redden.
test('#14907: the harness step writes session_recording AND capture_extract in ONE PATCH', () => {
  const body = slice(
    'async function toggleSessionRecordingAndExtract(next)',
    'async function toggleSessionRecording(next)',
    'toggleSessionRecordingAndExtract',
  )
  assert.match(body, /api\(`\/v1\/onboarding\/state\$\{onboardingTeamQ\(\)\}`/,
    'the control must PATCH the EXISTING /v1/onboarding/state endpoint (no new surface)')
  // ONE request, BOTH keys. Two requests would let a network error leave the
  // page half-applied — the reason the spec collapsed two switches into one.
  const writes = body.match(/JSON\.stringify\(\{[^}]*\}\)/g) || []
  assert.deepEqual(writes, ['JSON.stringify({ session_recording: next, capture_extract: next })'],
    'exactly one body, carrying BOTH keys — a body with one key is the mutant')
  assert.equal((body.match(/method: 'PATCH'/g) || []).length, 1,
    'exactly one PATCH in the handler')
  // Review cycle 2, mutant M5: the PATCH lands but the switch never re-reads
  // `onboarding`, so the control is stuck on its old value and nothing reddened.
  assert.equal((body.match(/await refreshOnboarding\(\)/g) || []).length, 1,
    'the handler must re-read the projection, or the switch is stuck on a stale value')
  // ⛔ review cycle 3: a COUNT alone is satisfied by any position, so hoisting the
  // re-read ABOVE the PATCH — the same user-visible bug (the switch renders the
  // pre-write value, so a click looks like it did nothing) — survived. Pin the
  // ORDER: the write first, then the read that makes the switch show it.
  const patchAt = body.indexOf("method: 'PATCH'")
  const refreshAt = body.indexOf('await refreshOnboarding()')
  assert.ok(patchAt > -1 && refreshAt > -1 && patchAt < refreshAt,
    'the re-read must land AFTER the write (a re-read before it renders the old value)')
})

test('#14907: the recording switch reads BOTH halves, so it is OFF when either is off', () => {
  const read = slice('const wizardRecordingOn =', 'const promptKeyMode =', 'wizardRecordingOn')
  // ⛔ The COMBINATOR is the whole assertion. Matching the two operands as
  // substrings let `&&` -> `||` survive (review cycle 2, mutant M4): `||` makes
  // the right operand's "absence = ON" (`!== false`) TRUE for every
  // Organization, so a recording-OFF org renders an ON switch whose off click
  // writes `session_recording:false, capture_extract:false` — silently turning
  // extraction off. Pin the literal expression, not its pieces.
  assert.match(read,
    /const wizardRecordingOn = !!\(onboarding && onboarding\.session_recording\)\s*\n\s*&& \(onboarding\.capture_extract !== false\)/,
    'the two halves are ANDed: OFF when either half is off (a `||` reads ON for every org)')
  const absent = read.replace('onboarding.capture_extract !== false', '')
  assert.notEqual(absent, read, 'extraction must be one of the two halves')
  assert.match(absent, /session_recording\),?\s*\n?\s*&& ?\(?\)?/,
    'dropping the extraction half must leave a dangling conjunction, never a complete expression')
})

test('#14907: block 4 renders ONE switch wired to the combined handler', () => {
  const block = slice('{recordingCapable && (', '</WizardBlock>', 'recording block')
  assert.equal((block.match(/role="switch"/g) || []).length, 1,
    'block 4 is ONE switch (two would ask the same question twice)')
  assert.match(block, /aria-checked=\{wizardRecordingOn\}/,
    'the switch renders the combined state, never a local boolean')
  assert.match(block, /onClick=\{\(\) => toggleSessionRecordingAndExtract\(!wizardRecordingOn\)\}/,
    'the switch calls the COMBINED handler — the per-half handler is the mutant')
})
