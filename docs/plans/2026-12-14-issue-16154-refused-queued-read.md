---
title: "Queued searches after a final refusal (#16154)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-14
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise-infra, hosted availability
aboutObjects: tortoise, hosted search, model queue
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7714386958 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Omit a queued search after its final timeout

## Scope + Plan — #16154

### Confirmed problem

When an earlier model call ended, a question whose caller had already received a final timeout still ran in the next batch with another Organization's live question. The [real-model controls](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7711534006) found the first encoding of the refused question 343.1 and 194.0 ms after the refusal. An independent read by ID succeeded during every hold. In the [transport controls](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7711786438), all eight refused reads still ran. Three additional outer waits expired after streaming started and the answers were still viable.

The cause of this extra work is a missing handoff. The caller can be refused without ending the dispatched task. The collector has no way to know the result is no longer needed. The observed release can spend CPU on the expired question. These examples do not identify the cause of any particular customer's timeout.

**FALSIFIER:** On identical held inputs the earlier branch must show a refused question reaching the backing after its caller received the error. The fix fails if a refusal that precedes commitment still lets that question reach the backing, if a valid question is suppressed or misrouted, if the model is interrupted, or if a waiter is stranded. The same check must fail if the omission invokes an ordinary failure path, runs fallback encoding or counts unserved results. Compare ordered inputs, answers, duration split, refusals, counters and recovery. No claim about a fleet percentile follows from this functional change.

### Alternatives considered

- Cancelling dispatched tasks violates [the owner ruling](https://github.com/daniel-ospina/tortoise/issues/3834#issuecomment-5776606099). It can run cleanup while another thread still uses the resource.
- Elapsed time alone fails the three live streaming controls. Cold setup can also receive a legitimate extension. Removing a whole batch discards viable neighbors.
- An earlier queue removal alone misses work already popped by the collector. Checking inside the model is too late for this symptom.
- Select **a per-read final-refusal check immediately before committing the live inputs to one existing call**. Bound the optimization to explicitly named hosted search and issue reads. A request already running keeps running. No wait extension, priority scheme or delivery change.

### Complexity and domains

Complex hosted runtime. One change through the standard task workflow, two plan verifiers per round. The independent CPU experiment, capacity, ingestion and storage stay separate. The [owner delegation and decision](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7705804184) cover only work not yet started after a final refusal. The earlier timing change is merged as [#16276](https://github.com/daniel-ospina/tortoise/pull/16276).

### Integration Surface Map

| Boundary | Contract | Evidence |
|---|---|---|
| Authenticated HTTP MCP `tortoise_search_knowledge` including hybrid, sessions, entry_points and issue_insight, and `tortoise_issue_insight` | Outer HTTP 504 and inner tool error can each finish the caller. A timer firing after response start alone cannot. | Force each order on the real mounted app. Check status, request ID when applicable, refusal body, private fields absent, one count, drain and subsequent answer. Include implicit and explicit graph dispatch. A mode qualifies only if it actually queues a query. Include sessions and an entry-point query missing a substring hit. |
| GET /v1/search and /v1/issue-insight | Only the outer final transport refusal is eligible. Preserve ordinary read offload failures, errors, cold extensions and success. | Real endpoints before response start, status on and off, late completion, successful and extended reads and a real read-pool 503 with no transport breach. |
| Collector, shared and all-expired groups | Omit refused query work that has yet to start. Maintain survivor order, timing, errors and existing queue and close bounds. | Capture actual model inputs and per-caller row ownership with a controlled backing, including another Organization, no survivors and a factory hold. |
| Active query, other read and write paths | No effect on a running call or an unmarked request. No activity on behalf of another caller. | Real in-process counterpart, unmarked SDK, distinct MCP tool `tortoise_recall` reaching the collector, bulk write, unrelated tenant and nested context controls. Compare accepted writes and live results to baseline. |
| Reporting, tests and shutdown | Preserve the caller contract, internal attribution, single refusal count, stop and retirement. | Match snapshots to the holds, test a failing backing and stop, and verify a later query returns. No user text in diagnostic output. |
| Omission, error and fallback | Preserve genuine declines while ending only the discarded search leg. | For primary calls use a populated no-match graph and check fallback, faults and credit. Separately seed a vector hit and aliases for a lower-level second-call control. |

### Research

[Internal evidence and external comparison](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7711786438) at [d54dd66ee4dc](https://github.com/daniel-ospina/tortoise/tree/d54dd66ee4dc220c7acff47f8117549c4a5ab825). The [transport exception](https://github.com/daniel-ospina/tortoise/issues/3834#issuecomment-5752962331) and no-cancel ruling take precedence over general request cancellation. [Triton](https://docs.nvidia.com/deeplearning/triton-inference-server/user-guide/docs/user_guide/request_cancellation.html) checks pending work at scheduling boundaries. [Python futures](https://docs.python.org/3.12/library/concurrent.futures.html#concurrent.futures.Future.set_running_or_notify_cancel) illustrate the pending-to-running decision. [Python task contexts](https://docs.python.org/3.12/library/asyncio-task.html#asyncio.to_thread) and the eleven observed context transfers support carrying a shared reference. Reproduce independently in the assigned checkout. No new infrastructure, remote encoder or public timing surface.

[Round 1 probes](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7712670580) disqualify an ordinary empty-vector outcome. The real transport had already refused delivery when the stand-in returned a decline. That proposed outcome reached the model again through three fallback paths or counted an unrelated service fault. Neither effect is acceptable. A live decline remains a decline. The [8 s read-pool control](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7712670580) was a 503, separately from a transport timeout. All source ranges below refer to the cited research revision. Resolve by symbol and verify deltas on the implementation base.

[Round 2 controls](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7714386958) show that ticket expiry or stop can also start fallback after refusal. A missing result or status can hide an exception after a REST 504. The second dense call has separate prerequisites. The seeded SDK control exercised it twice and regained a relevant second-session result both times. This does not establish that a public route enables this optional feature.

### Wiring

| Existing location | Planned change and preserved behavior |
|---|---|
| `tortoise/hosted_api.py` WaitBoundMiddleware at 7779–7854, 7982–8014, 8063–8154, 8187–8193, 8224–8262 and mount at 59927 | Bind a data-free per-exchange marker while creating the app task, using the actual mounted MCP surface and the two exact GET routes. Publish final outer refusal only on the pre-start refusal branch. Preserve the state and count guards. Never infer it from the clock, starvation observation or cancellation. |
| `tortoise/mcp_server.py` at 1739–1965, 3357–3465, 5677–5767, 6975–6988, 9129–9287 | Within a marked hosted MCP exchange, bind a fresh child for each eligible dispatch, including both graph paths. Keep separate tools including recall outside the scope. Publish only a final inner timeout for that child. Leave no-dispatch, task-completed and caller cancellation paths alone. Keep the abandoned task alive. |
| `tortoise/hosted_api.py` at 7694–7699, 15469–15656, 18581–18777 and 46533–46558, `tortoise/monitoring.py` at 4974–4985 and 5360–5376, `tortoise/mcp_auth.py` at 1318–1338 | The read pool transfers context and issue lookup uses to_thread. Preserve the read-pool 503. In search, consume a discarded outcome before iterating results or reading status. Retain SDK cleanup. Observe task completion directly because the tracker retrieves exceptions. |
| `tortoise/sdk.py` at 52524, 53859–53888, 53966–53984, 54632–54664 and 56817–56836, `tortoise/embed_seam.py` at 2119–2201 | Only encode_query under positive eligibility carries the refusal reference. Standalone work and encode_texts stay unmarked. Handle omission on both primary branches as well as the conditional expansion, whose first vector leg and harvested aliases are prerequisites. |
| `tortoise/sdk.py` 35047–35140, 51005–51070, 51405–51507, 67162–67292 and 57608–57627 | Named search modes that reach the dense query use the same eligibility. Keep `tortoise_recall` and its point/object calls live. Discarded eligible modes must exit before secondary lookups or credit for abandoned results. |
| `tortoise/sdk.py` 53443–53473, 54321–54397 and 54445–54489, `tortoise/fallback_snapshot.py` 750–755 and 786–790, `tortoise/embeddings.py` 2898 | Ordinary declines can enter snapshot or legacy direct model calls. Bypass those routes for the distinct omission at the read, never by disabling fallback globally. A normal decline must retain its old fallback. |
| `tortoise/embeddings.py` 977–1018, `tortoise/mcp_server.py` 4435–4436 and 4554–4559, `tortoise/monitoring.py` 2889 | A required-backing decline can record an error and a hosted fault. Keep that live behavior. No synthetic failure for omission. |
| `tortoise/embed_seam.py` at 1388–1409, 1556–1618, 1634–1673 and 1729–1876 | Attach eligibility on the submitting thread. One collector and collection window. Resolve order at admission and every uncommitted exit, including closed submission, local waiter timeout, stop, setup error and unexpected collector fault. Complete omitted waiters exactly once. Map rows to live participants in order. |
| `tortoise/read_stages.py` at 686–695, 774–833, 869–928 | Keep timing independent of eligibility. Preserve existing queue and call reporting, closed observations and redaction. No dependency on successful attribution to make a refusal decision. |
| `tests/test_10893_pre_handler_parts.py` at 654–693, 810–896 and 1062–1201, `tests/test_14186_embedder_seam_batching.py`, `tests/test_entity_key_expansion.py` at 434–577, transport suite | The prior queue test waits for a late backing call. Replace that expectation with positive completion and absence from actual inputs, preserving all other assertions. Exercise ongoing work and real refusal behavior. Reuse the seeded expansion fixture for the conditional second pass. |

### Implementation steps

1. Use a fresh cmux checkout at current main. Compare the cited boundaries before editing, in particular any overlapping search or capture changes. Use disposable HOME, an isolated database, synthetic principals and local test doubles only. Run the focused baseline and a behavior-level red. Record input identities by synthetic roles. Preserve the [setup timing control](https://github.com/daniel-ospina/tortoise/issues/14135#issuecomment-7711664261). Wait for the intended hold with a bounded watchdog, then trigger the selected real timeout path with the other timer still viable. A setup miss is a failure to establish the test. Do not loosen production bounds, substitute a fabricated error, skip or accept either status indiscriminately.
2. Put the small private request-state helper in a dependency-light module with no model or server import. Use a fresh event or equivalent synchronized monotonic flag for the transport. Tag only the named REST reads directly. For MCP keep this outer reference inactive until a recognized `tortoise_search_knowledge` or `tortoise_issue_insight` dispatch is created. This includes calls to the named search tool in sessions, entry_points, issue_insight or any other accepted mode that actually submits a dense query. Modes not reaching the collector do nothing. Keep separately named tools and their subqueries outside the scope. Capture the parent and an independent child signal before task creation. Inner refusal of one tool must never expire another live sibling. A committed outer refusal ends eligibility for all covered reads on that exchange. Reset bindings in finally after task creation, leave the shared marker reachable to the pending ticket, and keep user data, context copies and requests out of the marker. If no trusted scope exists, keep the work. Test HTTP, standalone, stdio and non-search isolation.
3. The final refusal branch must first preserve the existing diagnostic and wire snapshots before a skipped item can resume and change the timeline. Set the signal on that committed branch before handing off the final refusal. A prior outer refusal wins even if the inner path has yet to run. Neither cold setup nor response-start continuation nor task-done recovery can publish an expiry. Preserve #3834 task ownership, late send suppression, response codes, telemetry and tracking. No callback into the event loop from the collector.
4. Make one ordered choice for each marked ticket among omission, a genuine local terminal event and commitment to the model. Serialize this choice with publication of both refusal signals, including a race with the waiting thread. A short critical section shared by the transport and its child states can provide this ordering. Never mark a whole batch from one refusal.

   - A prior final refusal wins while the input is pending, even before submission or between dequeue and firing. Apply the same rule on local waiter expiry before removing or declining, including when removal loses a race. Cover closed submission, queued or dequeued stop, retirement, faults, factory and budget failures. Deliver omission once if refusal won. No other completion or error may overwrite it. An earlier genuine local exit retains its existing behavior and accounting. A later refusal cannot relabel it.
   - Preserve real submission, wait and collection observations. Skip refused members before resolving the backing. Return without encoding if all were omitted. Recheck after any blocking preparation, including budget resolution, at final per-ticket commitment. Once committed, keep the call running and the mapping fixed. Preserve live order, timing, row ownership, normal None, shape mismatch, errors and join bounds. Avoid nested lock cycles. Never hold locks across preparation or the model call. Preserve genuine failure reporting for affected live work.
5. Deliver a private omission outcome to the abandoned read. It is distinct from None, empty answers, failures and ordinary exceptions. Consume it before SDK failure branches, required-backing handling, broad exception handlers, fallback or credit. A per-operation private signal is one option. Bind it to the exact operation, never across siblings or inferred after failure. Preserve public signatures. Discarded work must not retry encoding, build a snapshot, take a lexical fallback, issue secondary lookups, rerank or count results served. Propagate an omission from the later expansion to its caller too. Check session fallback, issue and entry-point accounting.

   - Consume the outcome only inside the already refused request. End the abandoned REST branch normally before iterating results or reading optional status and residency fields. Check equivalent consumers. Do not rely on an empty list with missing status, a None result or an unobserved exception. Keep the original wire response immutable. Preserve task ownership, suppressed late sends, route cleanup, SDK lifecycle, connector obligations and accepted writes. No new cancellation, public response, fake status or fabricated result.
   - Keep real submissions and measured waits. After successful preparation, batch count, size, coalescing and call timing reflect actual participants. No empty calls, empty batch metrics, skipped-member call samples, fake declines or false faults. Preserve real failure accounting and existing published fields.
6. Run the real mounted MCP and REST coverage and the focused attribution, collector, transport, shutdown and lookup suites. Verify each risk with a negative control, including both relevant directions of the start race. Run repository quality checks and required fresh independent code and test reviews, with research and cycle logs. Use the final reviewed commit for attestation and a normal PR referencing #16154. Keep the issue open for deployment, load and reliability follow-up. No manual merge, rollout or spending.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. A missed or premature signal loses an eligible answer or preserves an expired query. Force outer-before-start, inner, both orderings, started-but-live, completed, and extended-wait controls. Assert each final response, count, private timing exclusions, and actual backing membership. Prove a deleted transport signal and an elapsed-time shortcut each fail. In a separate REST control let the real read-pool timeout win at 8 s with a pending question. Require 503, unchanged transport count, encoding after release and drain. Fail a change that treats that timeout as final transport refusal. In both final REST refusal controls observe the late task to normal completion, SDK lifecycle and tracker drain. Repeat search with status enabled and disabled. Deliberately clear a required status or return None in disposable variants. The completion check must fail even though the wire response and drain appear correct.
- R2. Cross-request or cross-tenant contamination changes a live vector, its order or an unrelated operation. Put the expired item first, middle and last alongside distinct live labels, including identical question text with independent owners. Match vectors and real result ordering to baselines. Cover active work, an SDK call, write, another tool, concurrent sibling and isolated subsequent request. A whole-batch skip or row shift must fail. Prove refusal of one dispatched sessions search and one no-substring entry-point search each suppresses only its own waiting model input. A refused separate recall must reach a real queued encode and still run it. Fail both a hybrid-only filter and one that marks all MCP tools.
- R3. Start races or interrupted cleanup strand waiters or waste work. Hold collection after dequeue, the factory, budget preparation and the backing separately. Expire before and after commitment. Cover all-expired and mixed groups, setup failures, wrong row count, real backing error, queued and dequeued stop, closed submission, retirement, bounded joins and recovery. With a real held predecessor force final refusal before local expiry and before stop. Repeat on a dequeued item. Require no fallback, served credit, false decline or error. Reverse the order with a live local timeout, a genuine setup failure or a committed encode and compare to baseline. Detect an omitted last check, a waiter-only or firing-only fix, an overwritten omission and a missing completion signal.
- R4. Accounting and retrieval quality. Compare active and closed observations, counts, caller payload, existing warning fields, redaction, all-expired and mixed accounting and later healthy answers. The handoff control must still fail if its observation is deleted. Keep independent Linux peer-credential checks where applicable. For both primary paths use a populated no-match graph, cold, warm and unavailable snapshots and observe every route to the model. Compare served and ledger effects, errors and hosted faults. Control a live decline, a required-backing refusal and a successful live fallback. Prove substituting ordinary None for omission fails.

  Separately exercise the seeded Point graph through the SDK under a test-scoped eligible read, with explicit entity-key expansion, enabled dense switch, a qualifying vector hit and harvested aliases. Queue the composed question behind an unrelated held call after the first leg. Refuse only the marked read before the second commitment. Assert that the first leg completed, the second input was omitted, no credit was added and unrelated work finished. In the live twin require the second-session target and original ordering. With the dense switch off require only the primary call and no target. A primary-only filter and unconditional suppression of expansion must each fail a control. No public flag or route change.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** unless caused by this change, made newly reachable or defeating the objective.

- Other timeouts or disconnections, changing the wait threshold, cancelling dispatched tasks, changing output schemas, priority, capacity, deployment, unapproved zero-Point shortcuts, model selection, storage, extractor tuning, unrelated tests or test architecture.

**Acceptance:** Each of R1–R4 has the named evidence on the reviewed implementation. No unresolved in-scope findings. No live work dropped and no expired pending input sent in any qualifying case. A later hosted check requires evidence of the deployed build.

## Independent plan review

**Rounds:** 3 (verifiers: 2 per round, class: code)

Round 1. Both verifiers found that an ordinary missing vector could route the refused query through another model or fault path. The revised plan distinguishes private omission from real failure and covers the remaining search modes, separate recall, the read-pool 503 and the real fallback routes.

Round 2. The review identified exits before firing, assumptions about the later dense pass and exceptions hidden by apparent REST drain. Isolated controls confirmed each concern. Added common terminal ordering, seeded expansion controls and direct observation of the late task.

Round 3. Both fresh verifiers returned `NO ISSUES FOUND` on the problem, sources and R1–R4 controls. One also noted that a label in the linked research pointed to the context-route ruling. Corrected that label on the research comment. The streaming behavior is established by the mounted controls and the response-start branch. No change to the reviewed design. Implementation, negative controls, review and attestation remain required.
