---
title: "Time only established holds in the MCP queue and model test (#16154)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-15
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise-infra, hosted availability
aboutObjects: tortoise, hosted search, model queue
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7734812345 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Time only established holds in the MCP queue and model test

## Scope + Plan — #16154

### Confirmed problem

In the mounted search and issue lookup timing test, setup can consume the 1.5 s test budget before a query queues or reaches the model. A timeout at that point measures neither condition. [Measurements](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7734812345) on `0dd6a69f0063` include one missing queue observation after the optional library had finished loading. An isolated 2.25 s delay before the first dispatch reproduced that failure for both tools here and on the parent. Delaying the second instead reproduced a missing in-flight observation for each tool on the merge. Delaying the third correctly failed the ordinary success check for both. [Another run](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7734593307) lacked timestamps for its failure. We have high confidence about the controlled race and do not infer the cause of every intermittent failure or of any hosted incident.

**FALSIFIER:** Reject if setup can still win a held measurement, the wrong request or wrong timer can satisfy it, attribution can be reversed, the unblocked call can get extra time, or teardown leaves work behind.

### Alternatives considered

1. Start the actual short inner wait after witnessing the intended state, with independent finite limits for setup and the enclosing HTTP request. Use this in the existing test. It preserves a real refusal and separates a missing precondition from bad timing data.
2. Increase every timeout or retry. This still permits the race and would allow a slow ordinary reply to pass.
3. Preload more dependencies or assume a sleep establishes the hold. The controlled delay occurred after preparation. Neither action demonstrates where this input is.
4. Generate a refusal directly. This loses the test of real reply, warning, accounting and abandoned work.

### Complexity and domains

Standard, code. One existing parameterized integration test and this plan. No change to production, other tests, dependencies, CI selection, timeouts outside this test, dispatch policy, captured data or user-facing text.

### Integration Surface Map

| Surface | Test layer | Required evidence |
| --- | --- | --- |
| Mounted search and issue lookup → query input | Both real MCP methods with a held deterministic backing | A slow first or second setup still reaches the correct hold. Unrelated work, early exit and missing evidence fail. |
| Inner wait → response, logs, analytics and counter | Real local waits on those same requests | Only the intended inner timeout wins. Waiting and running remain distinct. A single event, warning and count with the original privacy boundary. |
| Abandoned work → ordinary reply and next test | Same fixture, both orders, full test file | Normal completion, no refused queued text reaches the encoder, clean release on errors, unchanged success control and neighboring cases. |

### Research

[Observed results and primary sources](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7734812345) support observing state cooperatively before measuring the wait. Retain [the original timing decision](2026-12-14-issue-16154-encoder-timing.md), [final refusal decision](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7714546354), [the queued-mode test](2026-12-15-issue-16154-observe-queued-search.md) and [cold preparation](2026-12-15-issue-16154-cold-encode-control.md). The 1.5 s wait applies to each held state. It still applies end to end to the ordinary call. Do not change how much time a customer gets.

### Wiring

Locators refer to `0dd6a69f0063`. Recheck on the actual parent.

| Source | What crosses the boundary |
| --- | --- |
| `tests/test_10893_pre_handler_parts.py:655–693,803–824,1059–1137` | The authenticated fixture posts each real tool. The test prepares the encoder and its backing records the batch, signals first entry and holds up to 15 s. |
| `tortoise/sdk.py:51384–51412`, `tortoise/embed_seam.py:1390–1399,1535–1536,1562–1585,1734–1747` | Issue lookup combines title and body. The collector appends tickets and takes work under its condition. Distinguish this input by its unique test text. |
| `tortoise/embed_seam.py:1804–1814,2265–2281`, `tests/test_10893_pre_handler_parts.py:1245–1251` | The queued ticket carries the refusal signal. Observe the original test reject the refused text at the backing if that signal is dropped at submission. |
| `tortoise/mcp_server.py:1852–1854,3400–3404` | With no explicit graph, the top-level call passes `run_middleware=True`. The nested call passes false. Delay only the top-level call. |
| `tortoise/mcp_server.py:519–522,1800–1802,1925`, `tests/test_10893_pre_handler_parts.py:1122,1154–1155,1252–1258` | The inner wait has its own remaining time. The existing hook retains unfinished work only after timeout. A fast response cannot demonstrate restoration of that hook. |
| `tortoise/hosted_api.py:8129–8132`, `tortoise/mcp_server.py:1882–1926`, `tortoise/mcp_auth.py:1269–1352` | The HTTP caller supplies a budget dictionary and starvation callback. The inner caller passes the dispatch task, remaining seconds, reference and owner. The shared wait shields the task and the inner caller retains abandoned work. |
| `tests/test_10893_pre_handler_parts.py:1139–1278,1281–1304,1378–1431,1817–1836` | Keep the real holds, refusal, accounting and final control. The separate modes test shows bounded cooperative observation. Another test observes an HTTP-level refusal. Keep both neighbors unchanged. |
| `config/ci-surfaces.yml:2436,8251` | Existing CI surface entries. Keep test identity and verify actual execution. |

### Implementation and proof

1. Start from a clean, preflighted cmux checkout. In disposable homes with no profile, offline frozen dependencies, mock extraction and a runner-owned disposable database, run the pair and full file. Use `uv run --offline --frozen python tools/test_lane.py run -- tests/test_10893_pre_handler_parts.py -q -rs --durations=0` or the equivalent locked extra environment. Record parent, per-file wall time, outcome and actual test selection. In a disposable copy delay only the first, then only the second, then only the third invocation at `_original_call_tool` with `run_middleware=True` by 2.25 s using an asynchronous yield. Confirm the first two miss their intended state and the third fails the ordinary reply check. No permanent delay, observer or new test file.
2. Preserve preparation. For each deliberate hold alone use narrowly scoped test instrumentation around the existing shared wait, following the modes case. Let the real dispatch run. Give the enclosing HTTP wait a finite 11 s guard. Preserve its callback, budget state and other arguments. Record any outer timeout as a failure for the test thread. Never accept an unobserved or already finished dispatch. Do not block the event loop, alter a production clock or manufacture a timeout. Apply the 11 s guard only to the deliberate holds. Use a local scope that restores all temporary changes to the shared wait, transport limit and hold hook even if a check raises.
3. At entry to the inner wait, observe for at most 8 s using monotonic time with short cooperative yields. For the queued case require this tool's synthetic input pending while this backing holds the blocker. Read the queue under its condition. For the running case require this input inside the first held batch, using the existing entry event and synchronized batch record. Distinguish the search sentinel and the issue title/body from preparation and the blocker. Do not hold a lock across an await. Fail the test on an early task finish, released or ended hold, missing input or setup timeout even if the server converts an exception to an ordinary response. Record outcomes per request for checking in the test thread.
4. Once witnessed, delegate to the original inner wait on the same task with 1.5 s and all non-duration arguments intact. Require the inner wait to expire on a still-live held dispatch and the HTTP guard to remain clear. Preserve the existing stage, reply, warning, single count, analytics, private text and timing comparisons including the original thresholds. Preserve normal completion after release and omission of refused pending input. Make the client join finite with room after the guard and before the 15 s backing fail-safe, for example 12.5 s. Check that the hold persisted until refusal. On every exit release the backing, join started threads, drain pending work and restore the original wait and hooks before retiring the backing. A teardown failure must stay visible. Restore the ordinary end-to-end 1.5 s bound before the unblocked control.
5. Prove R1 in temporary copies. Both tools must pass under either held setup delay. Removing the ordering must reproduce the corresponding failure. Substitute unrelated text while preserving activity in the intended queue or batch. Release early and force an outer expiry in separate controls. All must fail for the intended reason. Show bounded failure on missing state and early dispatch completion, no leftover request or blocker, and a clean subsequent request in the same interpreter.
6. Prove R2 and R3. Swap queue and call observations and require the original comparison to fail. Keep the real refused reply and the post-release checks. In a separate temporary observer omit only the synthetic target ticket’s refusal signal at submission and require a failure on that input reaching the backing. Delay only the ordinary call as in step 1. It must still fail for each tool. Confirm both parameters in fresh processes in each order with core dependencies and with optional embeddings where available. Run the full file including modes, recall and outer timeout with no skipped target, and report observed execution and times. Recheck parent, candidate and actual merge separately. A green rerun alone cannot replace the controls.
7. In a disposable observer, capture the real shared wait and hold hook and the short 1.5 s setting before installing the held-case instrumentation. Check the identities and setting after each hold, before the ordinary call, and on a forced error after refusal before fixture teardown can repair them. Also observe the ordinary request at the real wait. It must have the original outer allowance and the original inner remainder, never an extended allowance. Omit each restoration separately on clean and failing paths. The observer must reject an outer-only extension, leaked wait or leaked hold hook even when the ordinary request still succeeds or the delayed reply still fails. Restore the observer after each negative control. Do not commit a test of helper identities. [The review follow-up](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7734812345) shows why this is needed.
8. Obtain independent code and test review, corrections and re-review within their bounds, cycle log, signed evidence for the exact head, normal CI and a reviewed PR referencing #16154 without closing it. No manual merge, deployment, shared checkout edit or live traffic.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. A wait begins in the wrong state or a different timeout passes. The delayed, missing, unrelated, finished, released and outer-expiry controls in steps 1 and 5 distinguish them for both tools. Removing the state observation must fail the delayed cases.
- R2. The test accepts the wrong timing attribution, changes the public result or fails to observe the abandoned dispatch. Require the same end-to-end observations and timing swap in steps 4 and 6. In a disposable control let a refused pending input reach the backing and require the original omission check to fail.
- R3. Instrumentation changes the ordinary reply or leaks work into another case. Keep the delayed final failure, clean follow-up, both parameter orders and full file in steps 5–6. Extending both ordinary waits past 2.25 s must be detectable in the delayed-reply experiment. Step 7 independently detects partial leaks on both successful and failing paths.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** unless introduced by this change, newly reachable or defeating its purpose.

- Other tests, new production metrics, real timeout policy, cancellation, deployment, provider choice, capacity, storage, other PR failures, import behavior, issue lookup changes and UX.

**Acceptance:** All three risks have execution evidence on the reviewed code. Limit changes to this document and the named existing test. Record any unavailable confirmation separately.

## Independent plan review

**Rounds:** 2 (verifiers: 1, class: code)

1. R1 and R3. [The research record](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7734812345) now includes the checked quotations, search counts and diagnostic entry point. A delayed ordinary reply could still fail with just the outer wait extended. Both methods passed when the hold hook was left in place. Require independent evidence on normal and failed exits before automatic cleanup. Dropping the test ticket’s refusal signal failed both original omission checks.
2. A fresh verifier checked the decisions, quoted locations, both delay reproductions, independent restoration controls and falsifiability of all three risks. NO ISSUES FOUND
