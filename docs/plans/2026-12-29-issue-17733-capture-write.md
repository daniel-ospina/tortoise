---
title: "Protect extraction after slow session writes (#17733)"
type: engineering
domain: product
doc_status: live
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: "#17733, hosted session capture, extraction"
created: 2026-12-29
---
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17733#issuecomment-8175299211 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->

# Protect extraction after slow session writes

## Scope + Plan — #17733

**Confirmed problem**. Confidence is high for two local reproductions on f5980d3f57. Cancelling a request while its record worker is running leaves the session unprotected. A transport timeout alone allows successful extraction. With a subsequent refusal to submit extraction, the late handler can return an accepted receipt (transport outcome `landed`) before deferred submission fails while cleanup leaves the session without an outcome. The falsifiers are a protected key and retryable record after the first interruption or an explicit terminal outcome after the second on unchanged main.

**Alternatives considered**. Marking failure at 504 races an active writer and a potentially successful extraction. Enqueuing a second copy risks duplicate processing. Extend the existing completion boundary to track record writes and distinguish a refused request that never reached a worker. Keep the 10-second limit, current status response, retry exclusions and executor sizes.

**Complexity + domains**. Complex task spanning request cancellation, concurrent futures, session admission and deferred reporting. Internal changes only.

## Integration Surface Map

| Surface | Verification |
| --- | --- |
| Multi-turn POST through transport middleware | Hold a record write until a real refusal. Permit normal completion or reject extraction submission. Observe extractor calls, graph state and fault reporting. |
| Request cancellation and retry | Cancel while a record worker is parked. Verify an overlapping POST receives 409, then release it and check retry eligibility. |
| Compatibility | Run existing capture admission, phase ordering, actor, replay, shutdown and deadline tests. |

## Research

[Reproduction, profiling, primary sources and overlap](https://github.com/daniel-ospina/tortoise/issues/17733#issuecomment-8175299211). The 23-turn external embedding experiment used three controlled delays. The 145-second production tail needs per-leg timings for attribution.

## Wiring

All Python locators below refer to tortoise/hosted_api.py on f5980d3f57 unless specified.

| Caller or consumer | Behavior |
| --- | --- |
| WaitBoundMiddleware, 11893–11999 and 12144–12151 | Preserve shielding and the existing request-state refusal flag. Handler outcome telemetry measures only the handler. |
| capture_session, 31790–31829 and `_capture_session_impl`, 33069–33216 | Track the real session, Event and Source futures for genuine extracting REST attempts before yielding. Arm only fresh or eligible retries. Keep the key through cleanup. Record slow write timing without content or identifiers. |
| `_CaptureAttempt`, 1411–1736 and `_run_capture_bounded`, 4934–4954 | After producer and write settlement reuse the single marker for cancellation or an unfinalized pre-worker exit on a transport-refused extraction. Emit one hosted fault for a transport-refused pre-worker failure only. Use existing cancellation logging on an ordinary cancelled request. Preserve worker-raised unknown outcomes and the ordinary unrefused raise contract. |
| `_extract_capture`, 33313–33570 and completion, 35187–35385 | Reuse the attempt through queued phase, worker and report. Leave successful terminal outcomes intact. |
| Intake at 4519, gate-only at 31790, tortoise/mcp_server.py:13549, replays and store-only | Keep their existing scheduling and marker rules. No new queue or public behavior. |

## Implementation steps

1. Add controlled HTTP regressions in tests/test_capture_shutdown.py. Verify the pre-fix failures and the slow success control.
2. Associate writes with the attempt before cancellation can release the key. Check cancellation, 409 and explicit retry.
3. Guard the refused pre-worker exit, emit a content-free fault and log aggregate durations. Exercise the same submission failure and the existing raised-worker controls.

**Rounds:** 3 (verifiers: 2, class: code)

Review added separate queue and execution controls, cancellation at all three record writes, and a raised-worker replay control. Both final reviewers found no issues.

## Review Scope Contract

**Class:** code

- R1. A slow successful handler loses or duplicates extraction. Check one extraction, terminal success and replay after 504.
- R2. A failed dispatch after refusal silently replays. Check zero initial extractor calls, one hosted fault for a dispatch failure or shutdown after refusal, cleared phase, false v2 outcome and a successful explicit retry.
- R3. Cancellation frees a session before its record write. Park each leg in turn (session and turns, Event, Source), cancel, assert 409 while held and no early marker, then check failure, no hosted fault for ordinary cancellation and successful retry.
- R4. Cleanup overwrites a replay or changes worker exceptions, capacity, deadline or shutdown behavior. Under the same transport refusal, let a submitted worker raise. Assert one invocation, no abandonment or pre-worker fault, NULL after phase cleanup and replay without a second extraction. Also check existing capture lifecycle tests, in-flight counts and actor preservation.
- R5. Slow-write diagnostics leak data or misattribute queueing. Record separate queue wait and execution times for session and turns, Event and Source, with embedding time inside session execution. In a controlled probe, park the executor before the session starts and separately delay embedding. Verify only queue time grows for the first delay and embedding plus session execution grow for the second. Check for numeric values, fixed labels and no identifiers or content.

**Threat classes** (not adversarial).

**Out of scope**. Hard process death, historical backfill, cross-process admission, Record parity, changes to billing or extractor checkpoints, unrelated failures and fixture style.

**Acceptance**. Every risk has its named evidence and no known regression remains on this surface.

## Verification notes

The [research pass](https://github.com/daniel-ospina/tortoise/issues/17733#issuecomment-8175299211) checked the issue and discussion, history, open changes and capture architecture before implementation on origin/main at f5980d3f57. No selected decision governing this gap was found. The existing Tortoise WorkItem links the issue to hosted reliability. The slot deadline in #16899 starts after the record phase. The checkpoint changes in #17724 concern work inside extraction.

Primary-source fetch (rung 3) of [Python shielding](https://docs.python.org/3.12/library/asyncio-task.html#shielding-from-cancellation), [Future cancellation](https://docs.python.org/3.12/library/concurrent.futures.html#concurrent.futures.Future.cancel) and [AnyIO worker cancellation](https://anyio.readthedocs.io/en/stable/threads.html#reacting-to-cancellation-in-worker-threads) confirmed the distinction between a cancelled await and a running thread. The first two research tools were unavailable. Cleanup must follow the underlying write future.

After independent test review, the baseline run failed on missing retry state after refused dispatch and premature key release in all three record legs. Both the slow success and raised-worker replay controls passed. All six passed after extending the completion boundary.

Two offline 23-turn probes used the real transport bound, a disposable graph and a controlled embedding service. Each refused extraction submission after the 504. The late handler reported `landed` in both cases. Both graph rows ended with `capture_ok=false`, lane `v2` and cleared phase.

| Injected delay | HTTP 504 (s) | Session queue (ms) | Session execution (ms) | Embedding within session (ms) | Event execution (ms) | Source execution (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Three embedding calls, batches of 8, 8 and 7 | 10.015 | 0.2 | 12080.8 | 12004.5 | 1086.8 | 42.4 |
| Saturated write pool | 10.013 | 10758.4 | 123.2 | 35.0 | 707.0 | 52.9 |

The timing log contained only seven numeric fields, including the separate Event and Source queue times. Without production per-leg timings, neither experiment identifies which delay dominated the historical outlier.

A seventh case cancels the abandoned handler during shutdown. Before the cancellation path read the refusal flag, the marker landed but the alert list was empty. After the correction, all seven cases in `test_slow_record_completion_and_repost` passed. Ordinary cancellation still emits no hosted fault.

Independent code review identified a later refusal window while persisting the queued phase. An eighth case parks that write and rejects extraction dispatch. It reproduced NULL on both the baseline and the first patch. [Starlette request state](https://www.starlette.io/requests/#other-state) shares the middleware state dictionary. Reading it when all producers finish covers this window without changing the rule for already submitted workers. An inline exception continues to use the endpoint's fault reporter.
