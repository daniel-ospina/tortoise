<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16700#issuecomment-7955683647 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->
# Hosted MCP journal byte metering implementation plan

**Goal:** Remove one synchronous ledger round trip per measured journal record from interactive writes.
**Team:** organisation-design-team
**Architecture:** Preserve record-first commit and resolve each increment's period at the existing call site. Combine byte and row counts by org and window on the synchronous worker, then submit to the existing bounded metering pool.
**Tech Stack:** Python, FastMCP, existing Supabase RPC.

## Implementation

### Scope + Plan — #16700

1. **Confirmed problem** — At eb7bc2ca18 the live writer calls the byte meter after commit and before release (tortoise/record_writer.py:5486,5514,5998). Each measured increment can block on HTTP (tortoise/metering.py:3125–3135, tortoise/supabase_control.py:532,7695–7700). High confidence in this mechanism only. Falsifier — if the unmodified hosted worker returns while the injected byte RPC is blocked or already combines increments, reject this diagnosis.
2. **Alternatives considered** — One async job per row can saturate the bounded pool. Synchronous batching still places the last HTTP call on the deadline. Choose one queued job per nonempty synchronous hosted write, with one increment per org and resolved window. A process crash can lose the entire outstanding meter batch. Reconciliation only reports the shortfall (tortoise/postgres_bytes.py:674), with no automatic repair. Committed journal data remains durable.
3. **Complexity + domains** — Complex, hosted writes and metering. No change to quotas, persistence, schema, transport deadlines, public MCP surface or machine size.
4. **Integration Surface Map** — See below.
5. **Research** — [Evidence and limits](https://github.com/daniel-ospina/tortoise/issues/16700#issuecomment-7955683647). No third-party dependency changes.

### Integration Surface Map

| Boundary | Check |
| --- | --- |
| Hosted MCP → synchronous write worker | Integration test through registered choices tool with a controlled RPC |
| Committed rows → meter | Unit tests for summation, exceptions, window rollover, direct mode and separate workers |
| Meter → bounded queue → existing RPC | Blocked RPC, rejected submission, failed increment and subsequent reuse |
| Storage and transport | Existing byte, write latency and worker regression suites |

### Verification Plan

Use the isolated test lane. Run the new regression before and after the fix. Verify the original journal counts and commit ordering in the existing suite. Run lint and type checks. After deployment compare late completions and stage timings under normal load. No production replay. No UI or SQL changes.

### Wiring

| Existing entry | Change |
| --- | --- |
| tortoise/mcp_server.py:16002–16014,16109–16117,16265–16269 | Wrap synchronous hosted interactive write execution, including choices, inside the worker so a client timeout cannot prematurely flush. Keep self-host, stdio and direct callers inline. |
| tortoise/record_writer.py:2739–2763,5514 | Sole runtime meter caller, keeps existing post-commit guard. |
| tortoise/metering.py:3090–3166 | After validation and period resolution, batch Supabase increments only within this worker scope. Keep direct return contract outside it. Restore thread-local state before submitting immutable totals in finally. |
| tortoise/monitoring.py:3619–3664,4887–4889 | Reuse bounded metering submission. If refused, run once inline with a warning. Collect before acquiring the per-org lock (tortoise/metering.py:3127). Acquire it for each flush, log RPC failures independently and never replay uncertain increments. |

### Task 1: Remove per-record ledger waits

**Intent:** Keep billing work off the interactive path without moving journal writes.
**Acceptance:** One submitted batch for a multi-row hosted write, exact totals per key, no state leaks, no waiting on an accepted slow increment.

#### Files

- Modify: tortoise/metering.py, tortoise/mcp_server.py
- Test: tests/test_16700_mcp_write_latency.py

1. Add the blocked-RPC regression and confirm red on base.
2. Implement the scoped batch and verify R1–R4, including exception paths.
3. Run adjacent regression suites and document residual latency separately.

**Rounds:** 3 (verifiers: 2, class: code)

Round 1 added contention, negative inputs, failed commit, process-loss and timeout checks. Round 2 added an unresolved billing window. Round 3 confirmed the no-replay assertion with an RPC that times out after incrementing. Both final verdicts were NO ISSUES FOUND.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1 Blocking ledger still delays a multi-row hosted call → block the first RPC, require two successful registered worker receipts for the same org before release, verify the second flush waits on the lock and each call sends one distinct summed RPC.
- R2 Misattribution or state leak → distinct org/window keys, concurrent workers and subsequent direct calls yield exact independent totals. Fail period resolution between two valid windows for one org (tortoise/metering.py:3112–3113, tortoise/record_writer.py:2760). Verify the receipt survives, the bad increment contributes to neither window and both valid totals flush once.
- R3 Failure corrupts receipts or loses committed counts → drive successful and failed commits through the live writer and count only the former. A client timeout between commits (tortoise/mcp_server.py:16137–16154) must leave the batch open until worker exit, then flush both. A tool exception still flushes, queue refusal runs once inline, an RPC failure cannot mask the tool outcome or stop later keys.
- R4 Inappropriate batching → stdio, self-host, direct, empty and unmeasured writes preserve their behavior. Invalid counts inside the batch raise without contributing or scheduling work. Existing post-commit and negative-count checks stay green.

**Threat classes** (not adversarial).

#### Out of scope — must NOT be raised

- Pre-existing defects outside the diff, style preferences, incidental fixture shape, unrelated architectures. Track other latency sources separately.

**Acceptance:** Every risk has its named evidence and no open item remains on the declared surface.
