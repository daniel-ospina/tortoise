<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16893#issuecomment-7957465573 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->

# Bounded capture intake progress

### Scope + Plan — #16893

**Confirmed problem** — A drain can hold a tenant indefinitely after the worker deadline releases its slot. Under overload both admission checks also reject a tenant indefinitely at two occupied slots. High confidence in the mechanisms. The exact live wait is unknown. Falsify by showing that today's drain completes an unrelated item while a real running worker stays blocked beyond its lease.

**Alternatives considered** — Reclaiming by age can duplicate work. Adding drainers can bypass the tenant and host limits. Instead keep a single driver per tenant. Let at most one overdue item per process finish separately, retaining its session, staged body and settlement. If a second runs long, wait for either to finish. Exclude live sessions from both stale recovery and ordered claim within that tenant. Track intake ownership through the slot's session release, including a counted hold until the real concurrent future completes even across task cancellation. Restore ordinary recovery when it settles.

**Complexity + domains** — Standard task. Python asyncio, capture admission and tenant-scoped queue stores. No new dependencies or schema changes.

### Integration Surface Map

| Boundary | Test |
| --- | --- |
| Tenant drain to worker and staging | Block a real thread past its deadline, inspect durable rows and files, then release it and check settlement |
| Store to scheduler | Same-session head skipped without charge, unrelated row claimed in order |
| Sweep to admission | Exercise prolonged load with 14 of 16 slots occupied, then saturation and cooldown |

**Research** — [Source lines and Python concurrency semantics at eb7bc2ca18](https://github.com/daniel-ospina/tortoise/issues/16893#issuecomment-7957465573).

### Wiring

| Caller | Change |
| --- | --- |
| Sweep and direct drain | Share the existing global one-item trickle. Under busy slots wait three intervals and leave one slot for interactive traffic, including at reservation. Keep immediate deferral and disable switch. |
| Drain loop | Recheck overload between items. Track the one overdue task through settlement and shutdown. Check cooldown between items and never clear a newer refusal on late success. |
| Claim helper and queue | Pass the live session exclusions to memory, graph and record stores before claim or reclaim. Keep tenant filters and lock. |

### Task 1: Keep unrelated sessions moving

**Intent:** A slow item must not stop unrelated memories reaching recall.
**Acceptance:** The blocked item remains uniquely owned, a different session completes, and at most one overdue item is released from the driver's wait.
**Files:** `tortoise/hosted_api.py`, `tortoise/capture_intake.py`, capture regression tests in `tests/`.

1. Reproduce the stall with synthetic staged bodies and a real worker.
2. Test and implement the store exclusion and bounded ownership.
3. Test and implement sustained overload admission, then run the queue, slot and backpressure suites in the private lane.

### Review Scope Contract

**Class:** code

- R1 Live item retried or same session overtakes it → stale lease, busy head, session lock, unrelated stale recovery, cancellation with a live thread, and late receipt assertions.
- R2 Work accumulates → second blocked item stops further admission until one finishes.
- R3 Interactive capacity or cooldown lost → immediate, busy, saturated, disabled, global trickle and refusal tests including both orders of overlapping success and refusal.
- R4 Wrong tenant or dropped body → scoped store tests, staged files and success versus partial settlement.

**Threat classes** (not adversarial)

**Out of scope** — production intervention, replay, additional workers, quota changes, unrelated faults and style preferences.

**Acceptance:** Each risk has a passing check. No unresolved finding on the declared surface.
