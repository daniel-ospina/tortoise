<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16274#issuecomment-7710078716 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Let unrelated saves finish independently

## Scope + Plan — #16274

### Confirmed problem

The [matched runs](https://github.com/daniel-ospina/tortoise/issues/16274#issuecomment-7710078716) hold two final writes. After cancelling A and B, B failed its own write and could not retry until A finished. B got 409 twice. Both controls kept A's request alive with its write still held and B retried successfully before A finished. The single marker worker was waiting on A's write. Confidence is high in the mechanism. This evidence says nothing about its frequency in production.

**FALSIFIER:** Reject the fix if B still cannot recover before releasing A when its own dependencies are ready, A can retry early, a successful write is replaced, context crosses requests or shutdown sees a gap.

### Alternatives considered

- More marker threads only moves the blockage to a larger number of pending writes. It adds resource demand and changes the isolation in `tortoise/hosted_api.py:24936–24946`.
- Waiting in an event-loop task ties cleanup to the waiter being cancelled or the loop closing. Dropping the old wait with no replacement risks writing an abandonment over a successful save.
- **Choose readiness per attempt.** Every attempt already tracks its own pending writes. Submit cleanup once its producers and writes are finished. Keep the current dedicated worker for actual cleanup and preserve both session exclusion and shutdown accounting. This does not isolate slow graph writes already executing on that worker.

### Complexity and domains

Standard, one runtime module and the existing capture tests. Completion scheduling, per-session retry exclusion and graceful shutdown. No change to admission policy, thread counts, storage representation, receipts, models, deployment or deadlines. Keep the earlier [completion plan](https://github.com/daniel-ospina/tortoise/blob/72e8b3fa11dc1d1f065a6408c89c7493c1cad1cb/docs/plans/2026-12-14-issue-14280-capture-completion.md) in force.

### Integration Surface Map

| Surface | Risk | Test layer | Observable result |
| --- | --- | --- | --- |
| Two concurrent POSTs and retries | B waits behind A | Real capture route and disposable graph with event-controlled final writes | B recovers exactly once before A is released. A still returns the typed 409. Cover both cancellation orders and successful and failed A outcomes. |
| MCP and REST using one session | Retry slips in across transports | Shared graph, real session capture callable on a separate thread | MCP retry of a held session is refused with the same 409 semantics. After release, a successful save replays and a failed one can recover. |
| Cancellation before/after receipt | A stale marker or second attempt wins | Route and controlled future completion | No early admission, lost terminal result, false replay or lost capacity. |
| Worker handoff | Callbacks race or lose the original request context | Real concurrent futures with deterministic barriers and a disposable context value | The correct session and context reach cleanup once, after every write. The event loop stays responsive. |
| Shutdown and failure | A pending action is missed or remains forever | Lifespan, process and injected submission failure | Outstanding work remains visible, bounded drain, failure reported, no leaked key or capacity. |

### Research

[Research and decision check](https://github.com/daniel-ospina/tortoise/issues/16274#issuecomment-7710078716). The [Python callback contract](https://docs.python.org/3.12/library/concurrent.futures.html#concurrent.futures.Future.add_done_callback) includes immediate invocation for completed futures. [Loop closure](https://docs.python.org/3.12/library/asyncio-eventloop.html#asyncio.loop.call_soon_threadsafe) can reject scheduling. Capture context where cleanup is requested, as `tortoise/monitoring.py:5306–5315` documents. Do not rely on worker context, callback registration racing completion, or the availability of the loop after the grace period. The remedy is limited to scheduling within the existing contract.

### Wiring

Locators refer to [31ac421d09](https://github.com/daniel-ospina/tortoise/tree/31ac421d09f61b728d582c751fb744b0fadf67d3). Runtime rows below are in `tortoise/hosted_api.py` unless named otherwise.

| Location | Role and boundary |
| --- | --- |
| Lines 439–451, 633–657, 24936–24950 | Capture pool disposal, context-bound submission, independent marker worker and graph timeout. No lifecycle or sizing change. |
| Lines 778–816, 873–881, 1262–1267, 1484–1498, 15017 onward | Work registration, done callbacks and shutdown drain. Keep the attempt registered across the full wait and submission. Preserve loop ownership, time budget and warnings. |
| Lines 964–985, 1014–1017, 27799–27807 | Phase and final writes use the attempt's status tracking. Terminal success sets finalized inside the writer before it returns. Preserve order for failures and for success including diagnostics. |
| Lines 1091–1119, 1317–1363, 24841–24865, 28079–28134, 28241–28243 | Inline completion, cancelled request, extraction and follow callbacks can converge on the same close. Preserve pre-receipt and store-only paths, handed-off tasks and the old no-attempt branch. |
| `tortoise/mcp_server.py:8094–8096,11702–11741,11750–11756,11824–11827` | MCP capture reserves the same key, calls the implementation with no request, finishes the attempt on cancellation, releases its slot in finally and preserves the typed error envelope. Leave these callers intact. |
| Lines 1225–1314, 1366–1507 | Attempt closes submissions and decides immediate completion or cleanup. Replace only waiting on pending statuses inside the cleanup job and the associated scheduling and error handling. |
| Lines 1572–1601, 1617–1684, 2417, 28123–28124 | Capacity and the per-session key are distinct. `hold_until` is used for writes, cleanup and the older cancellation path at 24857. Count one temporary hold between a pending close and its actual cleanup without changing any other caller's release semantics. |
| `tests/test_capture_shutdown.py:178–589,729–938,1042–1292,1395–1541,1799 onward` | Extend cancellation and retry coverage here. Keep real status, cancellation, failed submission and late cleanup controls. |
| `tests/test_capture_loop_responsiveness.py:1066,1221,1570` and `tests/test_capture_shutdown_process.py:378–382` | Existing capacity, admission, cancellation and real SIGTERM checks. Run them unchanged. |
| `config/ci-surfaces.yml:2287,3943–3944,11168–11169` | Existing file selection. No additional suite or CI selection edit. |

### Implementation steps

1. Reproduce first on the current implementation. In the existing capture shutdown suite, warm the disposable handler outside the timed part. Make A and B reach actual terminal writes using barriers, cancel their waiters in both orders in separate runs, then fail B's first write. Observe B's own marker and completed release, inspect the failed row, retry B once to a real new success, then replay it. Keep A's write parked through these observations. Its retry must be refused with the existing typed response. Release A. For a successful A confirm replay without a stale overwrite. For a failed A confirm one failed outcome, a real successful retry and subsequent replay. Include both orders with both outcomes and keep the live A control. Exercise MCP capture from a separate thread in the same disposable service and Organization, confirming a real same-session 409 during the handoff and replay or recovery after release. Check the resulting records regardless of transport. Measure post-release recovery only from actual release. Bound every wait, release in finally, join and check errors. No external accounts, real home or wall-clock race as the oracle. Show the failing behavior before changing code.
2. Continue using the producer gate and closed state at lines 1366–1388. Keep the immediate and ready-to-submit paths when no writes remain. When writes remain, arm one context-bound continuation while holding the attempt lock. Have the existing status completion path remove each settled future and take and clear that continuation under the same lock only when the set is empty. Either close observes an empty set or a last completion takes the continuation. Include already-finished, cancelled, failed and duplicate close cases. Run submission outside locks and without posting to a possibly closed event loop. No thread waits on a future and no graph I/O runs in the callback. Check R1 and R3.
3. Before exposing that continuation and while the request or tail still protects the key, reserve one counted hold, if there is a slot. Factor the hold increment and release shared with `hold_until`. Under the slot lock change only counters, never run a callback. Complete the tail and any unbound capacity at the original close, once, outside locks, without waiting on the writes. Bound worker capacity still belongs to its actual concurrent future. Keep the temporary hold through the handoff until the real finalizer hold is installed or submission has failed visibly, releasing the temporary hold exactly once even for an immediate completion. The last status hold can fall before its attempt callback. Keep the attempt visible during the transition, including when the real finalizer finishes before its callback is registered. Check R2 and R4.
4. Keep the original context around the delayed submission and all completion decisions. Use the same marker executor for all previously pending attempts, including a terminal success, preserving the error path at lines 1454–1473. Remove the blocking wait and its now-unused import. Under the existing lock re-read attempted and finalized at execution. A success must never get a marker. Preserve abandon versus clear, single logging, release and unregister rules. Simplify obsolete deferred logging only if unreachable with the new ordering. Keep submission-failure evidence even after loop close or executor shutdown. No inline fallback, increased timeout, new worker or replay. Test R2–R4.
5. Prove results with a small number of behavior tests, deliberate isolated reversions of the protected behavior and the three suites in Wiring. Use fresh, disposable homes and graphs. Re-run the matched comparison with events to confirm it actually entered both writes. Record the baseline, revision, outputs, times, failure controls and review log at the final head. No changes to tests that pin behavior merely to pass CI.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. Unrelated retries still block. The two-session route test must fail with the old scheduling and pass with B marked, released, retried and replayed before A is released, with both cancellation orders and A outcomes, plus the live A control.
- R2. A same-session retry enters between holds or an older write replaces a valid result. Pause between the final status and real cleanup and during the actual marker. Verify the typed 409 and durable row at both boundaries, then release, retry once if failed and inspect the subsequent replay. Include a path without a deferred tail and one with it. Check a real MCP retry at the boundary on a separate thread, then MCP completion after release. A deliberately missing bridge must make the boundary test fail. Run existing ID, store-only and recapture coverage.
- R3. Lost, premature, duplicated or wrong-context completion. Exercise settlement on both sides of close, more than one outstanding status settling out of order, success, exception and cancellation, including callbacks on a worker with a different synthetic context. Check the resulting marker kind, persisted result, context and single terminal effect. Dropping the final condition or original context must be detected.
- R4. Early drain, capacity loss, a hung key or a false report after failure. Hold a write through cancellation and its transition to cleanup. Verify drain cannot finish early, independent admission remains possible, capacity follows the actual worker and work clears on every exit. Include the shared MCP caller with a completed or cancelled inline attempt and a closed private loop. Include marker rejection with terminal success and failure, loop teardown, the existing bounded-expiry case and real SIGTERM. Prove an early unregister or lost release is detected.

**Threat classes** (not adversarial)

**Out of scope — must NOT be raised** unless caused by the change, newly reachable or defeating the objective.

- Pre-existing transport timing, platform sizing, extraction policy, general admission fairness, blocked graph I/O itself, storage migrations, automatic replay, hard-kill guarantees, other teams' edits and cosmetic preferences.

**Acceptance:** Every risk has independent evidence. Both affected product paths and shutdown controls pass. Fresh code and test review must resolve all in-scope findings. No claim of deployed recovery.

## Independent plan review

**Rounds:** 2 (verifiers: 1 per round, class: code)

1. The verifier confirmed the failure and found two gaps. [Added](https://github.com/daniel-ospina/tortoise/issues/16274#issuecomment-7710253602) reverse cancellation order, successful and failed delayed writes, MCP retry and completion, and corrected the timing interpretation.
2. A fresh verifier checked the evidence, runtime and MCP call sites, callback ordering and the complete revised risk surface. NO ISSUES FOUND. Code and test evidence are still required at the implementation revision.
