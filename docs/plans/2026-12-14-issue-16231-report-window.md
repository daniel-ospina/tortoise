<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16231#issuecomment-7696472298 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Verify retries while the session result is being saved

## Scope + Plan — #16231

### Confirmed problem

Confidence is high. On `8e73ce01a503`, the HTTP test waits synchronously inside the server's event loop for a signal the client sends only after receiving its retry response. The file took 97.81 s in pytest, including a 60.96 s call that ended inconclusive. A control suspending the report asynchronously received a 409, then a 200 replay after completion. Releasing the session too soon admitted a 200 replay before completion. The [single falsifier and timeline](https://github.com/daniel-ospina/tortoise/issues/16231#issuecomment-7696472298) require revisiting this diagnosis if the unblocked control still times out or violates the contract, the outcome is already stored at the pause, or the deliberate early release cannot be detected.

### Alternatives considered

- Holding the extractor tests the earlier interval covered by the adjacent case. It cannot catch releasing a session as soon as extraction finishes.
- A longer request timeout still leaves the retry waiting on its own release. Changing the verdict client would weaken #5049. Neither is acceptable.
- Pause a single awaited operation in the real report before the outcome write. Keep the client, allow the server to answer the retry, and grade the HTTP result. This is the only proposed change.

### Complexity and domains

Standard, code. A single existing Python HTTP integration test spans the client thread and application loop. No deployed changes, interface growth, policy changes, release or data migration. Preserve the existing behavior tested by the key-held and key-released checks via the stronger client outcomes below. Keep the original test name and the other cases.

### Integration Surface Map

| Surface | Layer and observable proof |
| --- | --- |
| POST receipt and GET status | Local HTTP, acknowledged with an unknown outcome, still unknown while reporting |
| Identical POST during reporting | Same client, session and payload, typed refusal while the report remains paused |
| Status and replay after completion | Same session, known outcome through GET and successful replay through POST |
| Broken and late holds | Disposable controls prove the case distinguishes early release and cannot pass after a missed hold |

### Research

[Research and timings](https://github.com/daniel-ospina/tortoise/issues/16231#issuecomment-7696472298) preserve the #14232 decision, #3129 exclusion through completion, #14700 refusal, and #3834 and #5049 bounds. The original checkout is clean. Two adjacent controls passed, the complete command for the file took 103.9 s including test lane setup, 71 passed and only the target skipped. No open diff touching that file or hook in the 15 checked. Recheck before build. #14280 is a separate shutdown plan.

### Wiring

| Location at 8e73ce01a503 | Interaction |
| --- | --- |
| `tests/test_14232_ingest_ack_split.py:774` | Sole change within this existing pytest function, including its explanation. No direct Python callers. Reuse its offline extractor, forced immediate acknowledgment, HTTP client and tail-completion predicate. |
| `tests/test_hosted_api.py:353`, `tests/_verdict.py:65`, `tests/_verdict.py:107` | Existing client fixture, `inconclusive` and `require_within`. Keep the transport verdict unchanged. A skip cannot count as successful coverage. |
| `tortoise/hosted_api.py:893`, `tortoise/hosted_api.py:26323`, `tortoise/hosted_api.py:27249` | Extraction finishes, then the report awaits the session audit before saving the outcome. Gate that await in the fixture only. The caller handles audit exceptions, so observe hold success in the test thread. |
| `tests/test_14700_capture_in_flight_typed_refusal.py:458` | Existing wire contract for the same refusal. Use its reason code. Keep its message and header coverage there. |

### Implementation steps

1. After fresh preflights, use the orchestrator MCP and one cmux cloud worker for implementation. Reproduce the original test in a disposable HOME with no tokens, offline extractor and isolated test DB. Initialize the report before tests. Preserve ten-second transport behavior, production code and the existing verdict client. Apply the measured test-only scope below.
2. Inside the named case replace the synchronous stage wait with a one-shot pause for this session's first `session_capture` audit. Verify resource type and ID. Forward unrelated operations and all original arguments untouched. Signal entry from the matching coroutine and record whether its wait returned true, timed out, was cancelled or raised. Await a bounded thread event using `asyncio.to_thread`. The signal wait must time out on its own even if the test fails. Keep the release in the test's `finally`, and always drain the pending work before removing the patch, including when a request raises or is skipped. Use the test thread and the existing #5049 helpers for all deadline verdicts, never an assertion inside the hook. Call the real audit when released.
3. Force an immediate receipt using the existing helper. Send the same offline transcript and explicit session ID throughout. Require HTTP 200 accepted for that ID and unknown outcome. Wait boundedly for entry. Store the GET and duplicate POST responses while paused. Record whether the pause already ended before the responses arrived. Grade those responses only after confirming the window in step 4. No dependency on a private registry layout, free-text phrasing or sleep duration.
4. Unblock in `finally` and wait boundedly for the same empty pending-task condition used at `tests/test_14232_ingest_ack_split.py:142`. Use the verdict helpers for the bounded wait here instead of calling `_drain_tails` with its wall-clock assertion. Preserve a prior exception or skip through cleanup. In the driver, handle an expired entry, hold or drain as `INCONCLUSIVE [#5049]` naming the exact interval and deadline, even if the handler subsequently produced an HTTP response. In particular, check whether the hold timed out before judging either response. A real cancellation or exception without expiry, absent recorded release result after entry and completed drain, or unexpected early exit must fail. On positive release and confirmed suspension through both responses require GET 200 with `extraction.outcome_known` false and POST 409 with `detail.code == "capture_session_in_flight"`. Then require GET 200 with a known outcome and the identical POST 200 with `extraction_mode == "replayed"`. Check the outcome remains known via GET. Replay lacks the outcome flag. Update the existing explanation to match the measured failure. Keep the receipt and completion semantics unchanged.
5. Record the original and revised file times, test results, skips, exact commits and commands through `tools/worktree_report.py`. Run the retained node alone with `-rs --durations=1`, then the full `tests/test_14232_ingest_ack_split.py` with `-rs --durations=4`, through the prescribed Docker test lane. Run the typed-refusal control and the extraction-window control. Target must pass without skipping in each relevant run. Reject new failures or skips. Run lint. Bind all evidence and required independent code and test review to the actual final implementation head after the controls below. Repeat the affected checks and reviews if the head changes. After merge recheck at the merged revision. No rollout applies to this test.
6. In disposable copies only, disable the deferred session hold at `tortoise/hosted_api.py:27561` and require the revised node to fail because the duplicate returned 200 while the outcome was unknown, not on a registry precondition. Then separately force the thread wait to expire before the duplicate. Require the precise `INCONCLUSIVE [#5049]` reason naming the missed report hold and deadline, even if a later duplicate would replay. A generic skip, unrelated transport timeout, ordinary failure or pass is insufficient. Never commit the controls. Re-run the unmodified application with the revised case and require a genuine pass. Capture evidence before requesting review.

### Review log

**Rounds:** 2 (verifiers: 1, class: code)

- [Round 1](https://github.com/daniel-ospina/tortoise/issues/16231#issuecomment-7696617789) identified one R4 problem. A missed hold must be inconclusive before grading any late responses. The revised plan explicitly requires the reason and deadline, driver-side verification and unconditional cleanup.
- Round 2 rechecked the experiment, wait result, typed refusal, post-release status, references and mutation proof. NO ISSUES FOUND

This records plan verification only. Implementation requires clean dispatch preflights.

### Review Scope Contract

**Class:** code

**Risk surface:**

- R1. Pausing blocks the server, fires in extraction or runs too late. The bounded receipt, matching audit entry after extraction, unknown GET and 409 while still suspended must all be observed. The isolated and full-file runs must reach the assertions.
- R2. A retry replays prematurely or is refused for an unrelated reason. Check the actual HTTP response and reason code, and observe the wrong 200 under deliberate early release.
- R3. The session stays locked or the result never becomes known. A known GET and successful identical replay followed by a known GET are mandatory.
- R4. The audit catches a timeout, or an exception leaves the report waiting. Require explicit release evidence in the test driver, bounded waits, unconditional release and drain, and the named #5049 hold-expiry verdict before any out-of-window grading. The ordinary case must pass again without interference.

**Threat classes** (not adversarial).

**Out of scope — must NOT be raised** as blockers unless caused by this change or defeating the objective.

- Application shutdown, hard-crash recovery, capacity choices, pre-existing unrelated capture failures and alternative designs for the production API.
- Prose and implementation preferences without observable impact.

**Acceptance:** every risk has the named evidence, the revised case and entire file pass, independent review is clean and no new failures remain.
