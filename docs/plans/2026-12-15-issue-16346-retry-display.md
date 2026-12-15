---
title: "Show the current extraction outcome during session retries (#16346)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-15
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise-infra, session capture
aboutObjects: tortoise, CLI, session list and detail
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16346#issuecomment-7737590022 -->
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->

# Show the current extraction outcome during session retries

> **For Pi:** Use `executing-plans` to implement this plan task-by-task.

**Goal:** Someone checking a saved session can tell whether the current extraction has a recorded outcome.

**Team:** epistemic-team

**Architecture:** Keep the projection intact. Both existing readers use the same CLI formatter. Reuse the existing display for an unrecorded outcome in that formatter.

## Scope + Plan — #16346

### Confirmed problem

During a retry, the session can carry the previous failure while the current outcome is still unknown. In [three controlled retry cases](https://github.com/daniel-ospina/tortoise/issues/14280#issuecomment-7737500519) on each of two revisions, both commands printed `stored-extraction-failed (outcome not recorded)`. A retained phase alongside a prior success similarly yielded `stored-and-processed (outcome not recorded)` in a [synthetic check](https://github.com/daniel-ospina/tortoise/issues/16346#issuecomment-7737590022). The dashboard showed an unknown outcome. Whether the writer is still alive [cannot be inferred from these fields](https://github.com/daniel-ospina/tortoise/issues/14280#issuecomment-7730653240). Confidence is high for the display defect. The positive case exercises a documented input, without claiming that successful sessions are normally retried.

**FALSIFIER:** Reject the change if a recognized explicitly unknown response still claims failure or processing in either command, or if the displayed value or another field changes on any known, absent, unrecognized or nonboolean control.

### Alternatives considered

1. Retain the historical status and append a qualifier. This is the current ambiguity. Labeling the prior attempt explicitly would assume history the response does not identify.
2. Infer progress from a phase, elapsed time or visible Points. An interrupted and a live writer can leave the same evidence. A Point need not settle the current attempt.
3. Use the established neutral display for a recognized status whenever the server explicitly says the result is unknown. This preserves the field and leaves the original status available from the API. Choose this.

### Complexity and domains

Standard. The change affects two CLI read commands and one shared formatting decision. UX correctness and compatibility with older server responses are in scope. No new labels, prompt, API, SDK, configuration, database or retry behavior.

### Integration Surface Map

| Surface | Layer and evidence | What can go wrong |
|---|---|---|
| List and detail from the same session | Integration in `tests/test_session_cli_parity_5498.py` through the two real commands and controlled HTTP responses | Either path could present a previous result as current or hide a known one. |
| Server projection and older clients' inputs | Real projection examples and literal response controls at the CLI boundary | Missing qualifiers, numeric zero and unfamiliar values must keep their meaning. |
| Dashboard and confirmation | Unchanged dashboard tests and capture confirmation tests, plus the [same-response comparison](https://github.com/daniel-ospina/tortoise/issues/14280#issuecomment-7737500519) | Reading an unknown outcome must not imply completion or trigger replay. |

### Research

[Targeted findings and decision check](https://github.com/daniel-ospina/tortoise/issues/16346#issuecomment-7737590022). Keep #3520's three states and separate qualifier. The [#14232 plan](2026-11-21-issue-14232-ingest-ack-split.md) explicitly covers a retained positive result with a phase. Preserve #5498's fields and #12362's distinction between a missing outcome and failure. Scope is limited to rendering. Reference revision for the following locators is `0dd6a69f0063`.

### Wiring

| Reader or authority | Connection and intended effect |
|---|---|
| `tortoise/session_projection.py:95-103,181-210` | `SESSION_EXTRACTION_STATES` supplies the three recognized strings. `session_extraction_status` derives the qualifier independently from the stored status. Read only. |
| `tortoise/__main__.py:13834-13893` | `_session_fields` calls `_session_extraction_display` for extraction. Change only the recognized, explicitly unknown case. The existing absent-value and unrecognized paths remain available. |
| `tortoise/__main__.py:13917-13929,13965-13979` | `_cmd_session_list` formats each row and `_cmd_session_view` supplies the detail fields. Both consume the same result. Keep every field and the turns intact. |
| `tests/test_session_cli_parity_5498.py:111-130,197-248,292-316` | Existing HTTP double, command readers and field checks. Extend the unknown-outcome behavior here. |
| `website/apps/dashboard/src/capturedSessions.js:59-76` | Independent reference. For a recognized status an explicit false selects the unknown label. Leave this renderer unchanged. |

### Implementation and proof

1. In a disposable home, extend the existing qualifier behavior in `tests/test_session_cli_parity_5498.py` with a single table that drives both real commands using their respective payloads via `_fake_urlopen`. Use synthetic values, a reserved `.invalid` URL and intercepted GETs only. Check success, one exact extraction line and unchanged surrounding fields and turns where applicable. Retain the current assertions for plain storage and unrecorded storage. Run the test against the unchanged formatter first. Show both commands fail on the old outcome.
2. Cover a queued and extracting retry after failure, including an already visible Point, and a previous success with a remaining phase. Use the actual projection for valid examples. Every recognized status with an explicit boolean false must read `stored (outcome not recorded)`, including an example without phase information. Include known failure, success and store-only controls, a missing block, an omitted qualifier, zero in place of false, a missing status and an unknown status. Preserve current renderings for these controls, including the suffix for an unrecognized explicitly unknown status.
3. In `tortoise/__main__.py` reuse the declared states with the existing normalized status and the strict `is False` check. Do not interpret phase or Point counts. Leave non-dictionaries as `-`. Keep any explanation beside the affected code accurate. No extra lookup or action.
4. Run the parity file, `tests/test_12362_capture_outcome_unknown.py` and `tests/test_session_confirm.py` via the repository test runner. Run `node --test website/apps/dashboard/src/capturedSessions.test.js`. Verify in private disposable mutations that exposing the prior result on either reader, hiding known outcomes, equating zero to false or replacing an unfamiliar status fails the behavior check. Restore the candidate and verify the same suites. Provide measured results and head-specific independent test and code reviews before handoff.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1 A previous result appears current in list or detail. Both commands must print only the existing neutral extraction value for all recognized explicitly unknown cases. Removing the fix or losing it in either reader must fail the output comparison.
- R2 A known or legacy response changes, a field disappears or reading alters the session. Compare exact control outputs, field and turn coverage, successful read-only requests and the independent confirmation and dashboard checks. A forced neutral value for a known failure or for a numeric zero must fail.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** unless caused by this change, newly reachable or defeating its purpose.

- Unrelated pre-existing defects, prose or fixture preferences and alternate architectures.
- Writer recovery, new states, dashboard redesign, replay, deployment and capacity.

**Acceptance:** Evidence for both risks on the reviewed revision, the pre-fix failure, and no unresolved in-scope finding. Only this plan, the CLI formatter and the named parity test may change.

## Independent plan review

**Rounds:** 1 (verifiers: 1, class: code)

1. Checked the existing decisions, the two observed command outputs, the common formatter, dashboard and confirmation references, and whether both risks have falsifiable checks. The HTTP double ignores arguments, so the read-only check must verify the requested method explicitly. Test execution and a signed review of the implementation remain separate. NO ISSUES FOUND
