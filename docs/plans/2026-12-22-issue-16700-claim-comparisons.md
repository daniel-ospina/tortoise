<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16700#issuecomment-7958555296 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
# Reducing repeated claim comparisons

**Team:** epistemic-team
**Goal:** Reduce interactive write time while preserving claim identity and every guard.

1. **Confirmed problem** — High confidence that the same text is tokenized repeatedly inside one decision. The read-only timing measures seconds in claim resolution. The paired benchmark will measure the avoidable cost on an interactive write. Reject the optimization if realistic 15-prior resolution does not repeat feature computation or if the optimized and uncached decisions differ.
2. **Alternatives considered** — A global LRU retains tenant text. Reducing the candidate count risks missed matches. Instead reuse immutable results only during one synchronous resolve_claim, with a fresh thread-local scope per call. Keep at most 64 exact input strings of at most 4096 characters per feature. Compute normally on overflow.
3. **Complexity + domains** — Standard. Python claim deduplication shared by authored and extraction paths. No decision, surface, quota, deadline or persistence change.
4. **Integration Surface Map** — Direct service tests cover both caller modes, isolation, failure cleanup and work counts. Existing #15700 tests cover the authored SDK door, guards and extraction policy.
5. **Research** — [Live measurement and source lines](https://github.com/daniel-ospina/tortoise/issues/16700#issuecomment-7958555296).
6. **Wiring** — See the Wiring table below for every caller and the required change.
7. **Implementation steps** — First pin repeated work on a 15-prior miss. Add a bounded per-call context, restore any outer scope in finally and exercise parity, overflow, failure and isolation. Benchmark identical inputs with and without reuse.
8. **Rounds:** 2 (verifiers: 1 per round, class: code). Round 1 corrected the timestamp locator and added direct-call coverage and paired measurements. Round 2 returned NO ISSUES FOUND.

## Wiring

| Caller at b35ce42 | Effect |
| --- | --- |
| tortoise/sdk.py:57261 | Authored point resolution |
| tortoise/extractor_v2.py:17772,18051,18632 | Extraction resolution and adjudication |
| tortoise/dedup_service.py:544 | Scope around resolve_claim, including its synchronous classifier calls |
| tortoise/extractor_v2.py:11581,12452 | Cache token sequences as tuples, return fresh lists. Reuse immutable frame tuples. Other callers execute uncached outside the scope. |
| tortoise/extractor_v2.py:9375,11051,11717,11870,12265,12378,12471,12677,12907,12963,13012,13026,13097,13367 | Token consumers include import-time condition phrases, clocks, value, scope and role guards. Import must work before any decision. |
| tortoise/extractor_v2.py:12340,12819–20,13391–92,13658 | Frame users compare content, roles and substitutions. |

## Review Scope Contract

**Class:** code

### Risk surface

- R1 Slow path still repeats work. Require fewer underlying builds for each feature than the uncached 15-prior control. Compare paired times descriptively.
- R2 Decision drift or mutable aliasing. Compare full decisions in both modes against uncached execution, verify import and uncached direct calls, mutate a returned list and verify isolation, run existing guard corpus.
- R3 Text survives a decision or crosses workers. Assert fresh parallel and nested scopes, restoration on exception and release after normal exit. Assert oversized texts and excess entries are computed without retention.

**Threat classes** (not adversarial).

**Out of scope — must NOT be raised** — pre-existing defects outside this change, style, alternative architectures, incidental fixture shape. No claim about the post-journal interval.

**Acceptance** — Each risk has its named evidence and no unresolved in-scope finding.
