---
title: "Observe the pending question before testing an MCP search timeout (#16154)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-15
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise-infra, hosted availability
aboutObjects: tortoise, hosted search, model queue
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7727753007 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Observe the pending question before testing an MCP search timeout

## Scope + Plan — #16154

### Confirmed problem

[CI on the lookup change](https://github.com/daniel-ospina/tortoise/actions/runs/49436221040/job/152174744877) failed to observe the sessions query in the queue. The original test reproduced this on `63d2787ba1a`. On `83e34198433b` the inner refusal was published at 1,503 ms. The question first reached the model boundary at 2,456 ms. Correct behavior then prevents submission. On another cold run the separate recall reached the model but continued importing code past the test's 15 s cleanup limit. High confidence for the local explanation. No stage trace establishes the precise CI timing.

**FALSIFIER:** Reject any repair that passes on refusal before submission, an unrelated pending question, an authentication failure, an outer deadline, a released blocker, or suppression of the separately named recall. Reject a solution that can only pass with a warm test process or that changes production behavior.

### Research and alternatives

The [research and two disposable controls](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7727753007) support controlling the order inside this one test. A higher fixed timeout alone leaves two races. Removing the queue observation accepts an unrelated earlier refusal. Turning off the real tool wait loses coverage of the publication and late work. The [original decision](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7714546354) distinguishes eligible pending work from work already started. Preserve the [separate outer HTTP case](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7718511173). In the delayed control the matching sessions question was pending at 2,878.69 ms. The inner wait reported expiry at 2,965.46 ms. The child refusal was published at 2,966.01 ms. The three searches were omitted and recall ran normally. These are local test measurements.

### Complexity and domains

Standard, test only. Low risk to production and interfaces. Medium test risk from concurrent work, conditional cleanup and request ordering. No production deadline, model, data, reply, dependency or deployment changes.

### Integration Surface Map

| Surface | Risk | Proof |
| --- | --- | --- |
| Real HTTP MCP and tool deadline | The wrong request or wrong timeout satisfies the test | Observe the exact pending question with the first input still held. The tool replies once with the expected structured timeout and original identifier. |
| Search, recall and cleanup | The wrong input reaches the model, or a leftover worker changes the next case | Record the actual inputs, the active result and completion of abandoned work. An unrelated recall must run. Run the real neighboring controls in both orders. |

### Wiring

On `d03f9b587f19` the cited files match the test reproduction at `83e34198433b`. Reconfirm on the implementation base.

| Source | Behavior to preserve |
| --- | --- |
| `tests/test_10893_pre_handler_parts.py:655–669, 685–693, 759–807, 1059–1084, 1270–1374` | The authenticated fixture uses a temporary Organization and graph. The caller and the blocker run on separate threads. The old 1.5 s limit begins before the test can know its question is pending. Waiting for any member can take longer than the blocker's hold. |
| `tortoise/embed_seam.py:1573–1582, 2178–2191, 2265–2280` | Admission appends the ticket under the collector condition. The test backing can be isolated and retired. An existing refusal stops submission. |
| `tortoise/mcp_server.py:650–655, 1796–1806, 1903–1926` | Only the two search tool names are eligible. A running tool can outlive a reply. Cancellation and a tool-owned TimeoutError are different from a final refusal. |
| `tortoise/mcp_auth.py:1191–1202, 1314–1323` and `tests/test_10893_pre_handler_parts.py:1642–1653` | The real wait shields its task. The outer and inner calls can be ordered independently within one test. Retain the outer wait and forward the real arguments. |
| `tests/test_14186_embedder_seam_batching.py:4706–4719` and `tests/test_10602_wait_bound_breach_visible.py:345–370` | Other tests cover pre-submission omission and counting the breach once. Keep these controls. |

### Implementation and proof

1. Record behavior before edits on the actual base with the test alone in a new interpreter. Use the repository test lane, locked dependencies with embedding support, a disposable home, isolated streams, offline services and a fresh graph. In a separate disposable run, delay only the sessions preparation before entry past 1.5 s. Confirm it exposes the pending-input assumption. Do not commit the delay or alter the interpreter clock.
2. Adjust only `test_mcp_refused_search_modes_omit_only_themselves_and_recall_stays_live` in `tests/test_10893_pre_handler_parts.py` and any narrowly necessary local setup in that file. First complete a real unblocked recall in the same mounted fixture with a different question, bounded separately. Require success and actual encoding. Drain, detach that backing and discard its observations before any measured case. Never reuse the measured question or its answer as preparation.
3. Preserve all four requests. Use a new held backing for each. Capture the blocker's result and failures. Confirm its actual input is in service. Use a bounded test-local wrapper around the real wait to start the short **inner** wait only after the current request's own unique input is pending behind that still held call. Use a synchronized observation, such as a brief queue check under its existing condition. Yield to the event loop between observations. Never hold the condition while awaiting. Share observations between threads safely. Require this observation explicitly in the test thread even if a fixture swallows a setup exception. A missed observation, early task completion, a timed-out blocker or ambiguous ordering fails the case.
4. Keep a finite outer guard with enough room for the setup guard plus short inner wait and response, all shorter than the blocker's fail-safe. Delegate to the real wait including owner, reference and other arguments. Do not fabricate a timeout, publish a signal directly or modify product timeouts. Record the returned HTTP 200 tool reply with id 1, `isError`, structured timeout code −32009 and stage `embed_encode`. Require exactly one new wait breach and the real late dispatch. Confirm the blocker is still held at the reply. Release only then. Require the blocker's result, terminal completion of the correct dispatch without cancellation or exception, and no expired search input reaching any later model call. Keep the existing check that no later input reached the isolated backing after each held search. Check that recall actually reached its own backing with the measured label. Allow more than one legitimate recall call.
5. Always release holds, join every started thread, drain work, restore the injected backing and undo test-local patches even on early error. Bound every wait. Confirm teardown on a deliberate setup failure in a disposable copy and exercise a subsequent normal request. Avoid leaked test settings, logs or duties for other tests. Retain the cold and outer controls.
6. Run alone from cold, with delayed preparation, and with neighboring inner and outer refusal tests in both orders. Time the complete touched file and run relevant queue and breach suites. Report per-file wall time, revisions and results. Prove the behavior with disposable negative controls on the final revision. Inspect the actual failure in each. No permanent tests of test helpers. Keep the reviewed production code unchanged.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. The test passes without the intended pending question or inner refusal. Delayed setup must still pass on correct code. A refused question before submission, a queue containing only an unrelated input or a different error must fail. Require the actual pending label before the inner timeout, the held input through the reply, the specific response, one breach and a live abandoned dispatch. Preserve tests of the distinct outer 504.
- R2. Eligible work reaches the model or recall is dropped, cancelled or confused with warmup. In separate disposable copies detach refusal from search, then incorrectly apply it to recall. Each must fail for actual model membership or the appropriate terminal behavior. A worker exception or cancellation must be visible. Exercise an early failure and verify clean teardown with a working subsequent request. Require bounded progress and normal termination of the original held call.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** unless caused by this change, newly reachable or defeating its purpose.

- Changing any production timeout, optimizing imports, new refusal policy, bulk ingestion, storage, other test files, new hooks or general cleanup.

**Acceptance:** Demonstrate both risks at the reviewed revision with no runtime diff, independent code and test review and a normal reviewed PR. Verify again on the eventual merge. No release action.

## Independent plan review

**Rounds:** 3 (verifiers: 1, class: code)

1. The first reviewer confirmed both risks and found missing quotations, search counts and limits of the CI evidence in the research record. [The corrected research](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7727753007) includes the 15-second hold and the original lines. The plan separates the CI assertion from the timing of the local reproduction.
2. The next reviewer verified all ten quotations and six files. NO ISSUES FOUND. I separated the time at which the inner wait reported expiry from the time at which the child refusal was published.
3. The final reviewer checked the three timestamps, the scope of refusal, the four replies, the independent outer control and both failure cases. NO ISSUES FOUND.

Implementation and independent code and test review remain separate.
