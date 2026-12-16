---
title: "Isolate first encoder use in the MCP timing test (#16154)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-15
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise-infra, hosted availability
aboutObjects: tortoise, hosted search, model queue
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7729076838 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Isolate first encoder use in the MCP timing test

## Scope + Plan — #16154

### Confirmed problem

In `test_mcp_search_and_issue_lookup_breach_distinguishes_queue_and_call` the first two calls are meant to time out and the third must work. With optional embeddings installed, a fresh process on the Mac refused the third call while importing PyTorch. Search failed when it ran first. Reversing the order made issue lookup fail instead. An observer measured 9.14 s and 8.52 s respectively, well beyond the 1.5 s test budget. Loading that library in advance made both pass. The [reproduction](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7729076838) predates [#16335](https://github.com/daniel-ospina/tortoise/pull/16335#issuecomment-7728983057), which changed a different test. [On the merge `92ec37fcdafd`](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7729324430) the unchanged pair took 37.61 s and again failed only the first success check with embeddings installed. The complete file passed in 48.95 s with core dependencies. Confidence is high for this local defect. These observations cannot identify a production timeout.

**FALSIFIER:** Reject if a real refusal on the unblocked call could pass, if queue and running attribution could be swapped, if the test needs a model cache, if setup leaks a held worker, or if either order still depends on an earlier test.

### Alternatives considered

- Increasing the budget can mask a real slow answer and is still sensitive to machine speed. Skipping on missing PyTorch loses a working core configuration.
- Importing PyTorch directly depends on an optional library and bypasses the normal import path. Doing it globally can hide a first-use problem in another test.
- **Prepare one distinct synthetic input through the existing deterministic encoder within this test.** This reproduced the success of both methods in both orders with the extra installed and in ordinary order without it. Keep the same short measured wait and real MCP success check. Report the initial preparation cost separately. The tradeoff is one extra local encode per parameter.

### Complexity and domains

Standard, test-only change. Medium test risk from ordering, cleanup and the difference between deliberate timeouts and success. No UI, runtime, model settings, network, new dependencies, deadline, API or release changes.

### Integration Surface Map

| Surface | Failure to catch | Test and proof |
| --- | --- | --- |
| First deterministic encode and optional dependency | The test only works when a prior test warmed the process, or setup leaves a blocked worker | Isolated real test lane with and without the embedding extra. Exercise both orders, a delayed first initialization and an inspection before any subsequent cleanup and a normal request after restoration. |
| Mounted MCP search and issue lookup | Setup replaces an answer, masks a timeout, or loses the distinction between queue and calculation | Retain the real two held cases and real unblocked control for each method. Break attribution and the unblocked answer separately and confirm the test fails. |

### Research

[Source checks, alternatives, raw times and primary guidance](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7729076838) support preparing the existing encoder once per parameter. Preserve the [timing design](2026-12-14-issue-16154-encoder-timing.md), [final refusal decision](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7714546354) and [outer HTTP control](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7718511173). Those decisions require distinct queue and call observations and preserving the visible answer. A separate setup action must never substitute for that answer.

### Wiring

References are to `92ec37fcdafd`. Recheck on the actual implementation parent.

| Source | How it participates |
| --- | --- |
| `tests/test_10893_pre_handler_parts.py:655–669,685–693,759–806,1092–1115` | pytest collects the two parameters. The temporary Organization and mounted caller exercise both tools. The current test overrides the real transport wait locally. |
| `tests/conftest.py:1136–1166,3386–3431` | The isolated encoder fixture clears environment overrides and resets before and after. The existing forced model fixture supplies local deterministic vectors. Keep both unchanged. |
| `tortoise/embed_seam.py:671–688,1598–1615,1658–1687,1939–1955,2051–2083,2178–2191,2226–2238,2273–2283` | The query goes through a bounded ticket. The in-process encoder still prepares its threads before the model call. Restoring the default backing detaches and retires the temporary collector. A completed ticket alone leaves the collector available for its next job. Joining is bounded. |
| `tortoise/embeddings.py:292–295,315–319` and `tortoise/heavy_imports.py:104–115` | Thread setup can be the first locked import of PyTorch. The optional dependency need not be installed. |
| `tortoise/mcp_auth.py:820,1318–1320` and `tests/test_10893_pre_handler_parts.py:1117–1267` | The real guarded wait, counter, warning, private data checks, abandoned work, cleanup and live answer stay under test. |
| `tests/test_10893_pre_handler_parts.py:1270–1304,1806–1840` and `config/ci-surfaces.yml:2435,8251` | Separate queued-mode and outer-HTTP controls share this file. The existing CI entries and test names remain. |

### Implementation and proof

1. On a clean baseline use the repository test runner, disposable home and graph, offline locked dependencies and no real profiles. Record each method as the first one in an independent interpreter. If library initialization is too fast to reproduce, delay only the first in-process encoder preparation beyond 1.5 s in a disposable copy. Verify that the original fails on the unblocked answer after the two expected timeouts. Remove the intervention after the check.
2. Change only setup in this one parametrized test. With the current forced deterministic model active, prepare one distinct synthetic input via `es.encode_query` before the test sets its short transport limit. Require a real preparation result. Use the existing bounded wait and retire the temporary collector in a finally path, including on error. Do not borrow a result from another test, start another service, change shared fixtures or use a global import. Preparation cannot be counted as one of the measured calls.
3. Preserve each deliberate queue and running hold, the inner limit, release and drain, subsequent unblocked method and assertions on result, timings, analytics, counts and scope. Repeat each order in fresh processes, with core dependencies and with the embedding extra. Time the whole file in each configuration. Run the covered cases next to the queued-mode and outer-HTTP controls in both orders. Record any unrelated failures separately.
4. Prove each risk on disposable copies of the final revision. Use a first-use delay inside the real local encoder path, independent of the warmup label. The corrected test must pass and removal of preparation must make it fail on the success call. [A disposable probe](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7729324430) found the preparation worker still attached and alive after all three exits when cleanup was omitted, even though later restoration let another request succeed.
5. In a temporary observer capture the collector created for the preparation input. On success inspect it immediately before the first held backing replaces anything. For a forced missing vector and a separate encoder exception, inspect at the test function's exit before fixture teardown. Require both abnormal exits to fail visibly with their own cause, no measured request, and all three exits to have detached the original collector and terminated its thread within a bounded observation. Inspect before making any cleanup of the probe itself. Omit only the preparation cleanup in a disposable copy and require the retirement check to fail on all three exits. Remove only the missing-result guard and require the missing-vector check to fail. Restore the observer and cleanup on every path, then confirm a normal request still works. These are temporary checks only.
6. For the second risk, swap reported queue and call time on the held requests, then separately refuse the actual unblocked MCP call. Each must fail for the intended reason with the other behavior intact. Keep these probes outside the permanent suite. Report command, revision, outcome, per-file wall time and teardown.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. Cold setup, a missing optional import or a leaked collector makes a correct call fail or depend on test order. Check all four fresh order/dependency combinations, delayed first use before and after, separate missing and raised results, worker retirement on all three exits before replacement or teardown, the deletion controls and subsequent progress.
- R2. The test accepts incorrect attribution or no real success. A swap must fail the held timing comparison. A refused final request must fail the visible success check on each method. The original measured calls must remain independent of preparation.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** unless caused by this change, newly reachable or defeating its purpose.

- Runtime optimizations, other tests or CI selection, model or dependency changes, deployment, storage, record imports, and account or customer operations.

**Acceptance:** Both risks demonstrated on the reviewed head. One existing test, one plan, no product diff. Require independent code and test review, a signed record and a normal PR. Verify on the eventual merge. Keep #16154 open.

## Independent plan review

**Rounds:** 2 (verifiers: 1, class: code)

1. R1. A later request can pass after the next backing or fixture has hidden a cleanup failure. [Six controlled exits](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7729324430) confirmed this. Require observation of the original worker before replacement or teardown and separate deletion controls for cleanup and the missing result. Added the merge measurements and their source.
2. The fresh verifier checked the two orders, the dependency controls, the merge tree, all twelve quotations, the worker lifetime, both risks and the proposed mutations. NO ISSUES FOUND.

The verdict covers this plan only. The implementation and its proof require their own reviews.
