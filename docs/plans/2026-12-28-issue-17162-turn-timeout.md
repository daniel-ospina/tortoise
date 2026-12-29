<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17162#issuecomment-8165622054 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->

# Keep earlier turn writes through a transient single-row timeout

## Scope + Plan — #17162

1. **Confirmed problem** — On 47da8b70a3 a late insert can still fail a whole capture after splitting to one row. The [disposable Postgres reproduction](https://github.com/daniel-ospina/tortoise/issues/17162#issuecomment-8165622054) failed three times on both batch sizes. Confidence is high for this recovery gap. Reject the change if the original already recovers in one transaction, an error escapes the retry bound, or the durable result differs.
2. **Alternatives considered** — A smaller initial batch cannot split a single row. Raising the five-second timeout would also prolong unrelated writes. Use one retry of the exact single-row insert per replay, charging the existing seven-timeout budget. Preserve the learned limit.
3. **Complexity + domains** — Standard internal PostgreSQL projection change. No schema, surface, index or timeout changes.
4. **Integration Surface Map** — Simulate transient and persistent failures at the driver boundary. Check actual cancellation, durable vectors, row content, links and ordered journal payload with the tenant role on disposable Postgres.
5. **Research** — [Prior measurements and PostgreSQL semantics](https://github.com/daniel-ospina/tortoise/issues/17162#issuecomment-8165622054). The limitation is the single-row exclusion at `tortoise/record_projection.py:13451`.

### Wiring

| Caller at base | Consumer | Contract |
| --- | --- | --- |
| RecordWriter.write at record_writer.py:3213–3224 | replay | Bounded transactional writes opt into adaptive batches. |
| replay at record_projection.py:13710–13721 | _execute_adaptive_turn_statement | One retry allowance shared across all batches in a replay. |
| _execute_adaptive_turn_statement at record_projection.py:13447–13484 | PostgreSQL | Roll back and release the failed savepoint before retry. Propagate terminal errors to the caller. |

### Task 1 — Recover a transient single-row write

**Intent** — Keep completed chunks in the caller's transaction when the final split encounters transient latency.

**Files** — `tortoise/record_projection.py`, `tests/test_13722_turn_record_batching.py`.

1. Reproduce a late 57014 after splitting. Require exact ordered keys, no duplicate writes, and bounded failure on a second singleton timeout.
2. Retry only the failed insert once within the replay budget. Leave the ordinary split path, journal and relation generation unchanged.
3. Repeat both database probes and run the adjacent batching, writer, durability and URI tests.

**Rounds:** 2 (verifiers: 1, class: code)

Round 1 identified missing cross-batch and shared-budget assertions. Round 2 verified the expanded R2 checks and returned `NO ISSUES FOUND`.

### Review Scope Contract

**Class:** code

- R1 A retry loses or reorders rows. Check the full ordered key sequence, all CONTAINS edges and one ordered journal event.
- R2 A persistent failure spins or consumes extra timeouts. Recover one singleton, then require a timeout on a different original batch’s singleton to propagate immediately. Follow a recovered natural singleton with a failing 100-row batch and verify only six further splits remain. Check persistent failure and full split budget exhaustion. Assert the original retryable cause escapes.
- R3 A different error gets retried. Check non-timeouts, savepoint failures and backfill.

**Threat classes** (not adversarial).

**Out of scope** — eviction, lexical search, historical recovery and production deployment.

**Acceptance** — All three risks have passing evidence and no outstanding findings.
