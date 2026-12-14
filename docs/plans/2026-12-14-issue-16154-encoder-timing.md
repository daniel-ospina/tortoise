<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7707588547 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Attribute query encoding time on a refused read

## Scope + Plan — #16154

### Confirmed problem

In the [four controlled runs](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7703911424), search and issue lookup both reported `embed_encode` whether the query spent roughly ten seconds waiting for another batch or inside its own backing call. A direct read still finished in 27 to 40 ms. The existing timeline reports closed stages. The collector records aggregate measurements after work progresses. Neither answers which wait consumed a specific request's budget at refusal. An earlier hosted duration remains unattributed.

### Alternatives considered

- Subtract aggregate percentiles. They come from different requests and cannot recover unfinished work.
- Time a completed query in the SDK. That conflates queue time and execution, and misses the important refusal while a request is still blocked.
- Carry a small timing reference with each marked query and report a frozen breakdown in the existing warning. Choose this because it samples the actual caller's elapsed wait even when work has not finished.

### Complexity and domains

The parent is complex. This first implementation is a single private timing change under the standard workflow with two plan verifiers. Concurrency and logging are the risks. The API, deadlines, dispatch and storage contracts stay fixed. No UI, model or infrastructure changes.

### Integration Surface Map

| Surface | Observable contract | Verification |
|---|---|---|
| Search and issue lookup via hosted MCP | Same answer or refusal and warning count. Waiting and running calls produce distinct warning detail while blocked | Run the real request and collector with an event-controlled backing in disposable state. Cover both methods and both holds. |
| Outer transport and inner MCP refusal | Keep one breach counter increment and the current warning and event behavior in each order. No new caller fields or analytic properties | Capture the existing warning and the serialized response at each refusal boundary, plus the telemetry sink with and without a bound timeline. Exercise both orderings. |
| Single query, shared batch and direct write | Each caller gets its own timings and row. Bulk bypass, batching and error outcomes are unchanged | Use independent clocks or barriers, distinct vectors and reversed completion observation. Force one backing error and one collector wait expiry. |
| Read timeline | Completed and current time remain distinct. Late work cannot rewrite a reported value | Drive monotonic intervals, observe during a hold, finish it and compare the original observation. Include a second query on the same timeline. |

### Research

[Verification corrections, baseline and current main](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7707810161) supersede the earlier warm-up exclusion. The call includes opaque startup or re-resolution inside the backing. Setup before invocation and delivery after return belong in other time. Transport-first suppresses an inner warning. An MCP refusal first can already produce another emission on outer expiry. Preserve this documented #10602 behavior and one counter increment in either order.

[Decision, internal analysis and external primary sources](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7707588547) and [authorization and sequence](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7705804184). Respect #3834, #10893, #13528, #14135 and #14186. #14187 owns separate success analytics. Existing queue statistics and backend classifications remain authoritative for their own scope. A remote call may include IPC, network or other queues. The measured backing interval is wall time.

### Wiring

| Boundary | Existing behavior and change |
|---|---|
| `tortoise/sdk.py` query paths | Both remote and in-process paths mark `embed_encode` before `encode_query`. Keep the marks and `embed_get` separate. No new SDK surface or SDK logic. |
| `tortoise/embed_seam.py` query entry and collector submission | `encode_query` resolves the backing first. Bind only an existing, currently encoding request at submission, on the submitter's thread. A ticket carries only a bounded reference to that timing operation. Resolve neither a request nor an Organization on the collector thread. |
| `_Collector._collect`, `_fire`, `submit` and `_decline` | Queue time starts at submission and ends at batch fire, including the coalescing window. Attribute one shared interval per participating ticket from immediately before the actual `backing.encode` invocation to its return or raise. Resolve the factory, inputs and timeout outside that interval. Finish observing a ticket when the submitting call finishes waiting, including local expiry, shutdown, exceptions and refusal. Late callbacks cannot attach to another operation. Preserve existing metrics, locks, wait bounds, return and error paths. |
| `tortoise/read_stages.py` request timeline | Use the existing monotonic clock and timeline lock for coherent bounded counters. No text, vectors, request or tenant identifiers, exception strings or arbitrary label keys. Keep one current operation and accumulated completed durations. On overlapping or contradictory operations within one timeline, withhold unresolved detail rather than double counting. No lock across inference, factory resolution, queue waits, callbacks or logging. |
| `snapshot`, `wire_snapshot` and `log_suffix` | Capture one observation under the same lock as the stage, using a single monotonic cut. Include any unfinished segment only through that instant. Format an optional private warning detail for the encoding elapsed time and its three parts (queue, backing call and other). Keep the top-level spent stages closed-only. Strip private detail from the wire view. A previously returned view owns its numbers. Never read a live timer while formatting it. |
| `tortoise/mcp_server.py` tool refusal and `tortoise/hosted_api.py` transport refusal | Both already pass the snapshot to the same warning formatter. Preserve transport precedence, off-loop emission, the existing properties selected by the breach emitter, HTTP and JSON-RPC envelopes and counting. Do not expose additional fields to any consumer beyond that log. Keep both source files unchanged. |
| Other users | The dense expansion `encode_query(composed)` outside an encoding stage, `encode_texts` (including writes), unmarked work, empty requests, unsupported backends and unbound processes keep their behavior. Nothing infers a queued or active query without observing it. No change to `seam_status`, success logs, command-line behavior or public metrics. |

### Implementation steps

1. In the existing read-stage and collector suites, demonstrate that the same stage currently fails to distinguish blocked queue and backing calls. Use events to control when the target is definitely queued or running. Hold until the real shortened test refusal, capture the warning before release, then release and join in cleanup. Avoid long sleeps or asserting the number of internal method calls. Document the unchanged baseline and have fresh test reviewers check the red case.
2. In `read_stages.py`, account for the elapsed wall time of marked encoding across repeated visits. Sum completed visits and the open visit through the snapshot cut. Keep the old spent map intact. Derive other elapsed time from this same total after subtracting queue and backing intervals before rounding. This includes pre-ticket setup, batch preparation, delivery and any unclassified remainder. For an observed stage before submission, any elapsed time is other, with no time attributed to queue or call. Omit the entire private detail when no encoding stage exists or concurrent, missing or inconsistent boundaries make attribution ambiguous. Require nonnegative bounded values, agreement to display precision and no interval crossing a stage boundary. A stage transition detaches the old operation. Invalid observation cannot break a request.
3. In `embed_seam.py`, carry the reference across the real submit and fire path. Make start, transition and finish conditional on that operation still being current. Include in-progress and failed calls without changing batching or resuming an expired submitter. Verify that a delayed ticket, a live neighbor and a direct bulk operation retain independent outcomes. Mark no new work as cancelled.
4. Format only bounded numeric data in the existing slow-read warning. Test the public refusal and analytics unchanged for both owners, success, absence, timeout and capture controls. Mutate the queue start, call start, cutoff and wire filter independently in isolated copies, and preserve the falsifying output. No body or analytics shape test should depend on log punctuation.
5. Verify with disposable HOME, the repository test lane and isolated storage. Re-run the five baseline files, diff-selected legs and any additional affected surfaces. Baseline at `9fc9e551d8ac` gave 313 passed and two skips on macOS in 86.07 s. Record receiving-host differences and exact commands. Before publication obtain fresh independent code and test review with attribution and a clean verifier over all changed files. The controller will repeat the disposable timed experiment and check the deployed revision separately after the normal process.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. The two waits still look alike, or a factory delay is misreported as execution. Independently hold a previous batch, pre-call acquisition, the factory, startup inside the backing, the target call and post-return delivery before the waiter is signalled. Only the intended interval may grow through the cut. Moving the call end to delivery must fail even when the original request has not resumed.
- R2. Repeated, overlapping or late work corrupts elapsed time. Drive multiple known intervals and a delayed completion after refusal. Expire A's submit wait locally while it is inside the backing. Start B on the same timeline and let A finish while B waits. Inspect B while queued, inside its call and after delivery. The abandoned A cannot shorten or overstate B. Also prove the previous frozen view stays unchanged and genuinely concurrent operations on the same timeline withhold ambiguous detail. Parts reconcile to total through the cut. Removing operation identity or reading the clock late must fail.
- R3. A shared batch transfers one caller's age or outcome to another. Stagger two timelines, compare their measured waits and distinct returned vectors, force a local wait expiry and an error, and keep a direct bulk control. Reusing the first ticket's timer for both or changing the result order must fail.
- R4. A private measurement changes a public response, a metric or another request. Compare both serialized responses and IDs, selected analytical properties and warning counts with baseline in each order. Assert a single counter increment. Removing the wire filter must fail on the outer response even if the MCP adapter filters independently. Include bound expansion outside encoding, direct writes, successful, capture and unmarked paths. Reject additional emissions and leaked values including test input and identity sentinels.

**Threat classes:** (not adversarial).

**Out of scope:** changing timeout or cancellation policy, interrupting work, tuning batching, connection or authentication policy, cost, database changes, CPU experiments, infrastructure, external telemetry and existing issues outside these risks. Queue expiry follows separately after this change.

**Acceptance:** Falsifiable evidence for R1 through R4 at the reviewed revision. Require an attestation on the exact reviewed commit before requesting normal review completion. No requirement to improve latency in this observation step. A hosted result requires a separately verified build.

## Independent plan review

**Rounds:** 2 (verifiers: 2 per round, class: code)

1. Both verifiers raised attribution and evidence concerns. The [research correction](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7707810161) narrows the intervals, covers both serialization paths, and defines failure controls including ambiguous attribution and shared dispatch.
2. Both fresh verifiers checked the corrected boundaries, orchestration and regression controls at `9fc9e551d8ac` and the affected query path after the lookup merge at `4050fe4d0bc8`. Verdicts were `NO ISSUES FOUND` and `NO ISSUES FOUND`. Implementation and hosted evidence remain separate gates.
