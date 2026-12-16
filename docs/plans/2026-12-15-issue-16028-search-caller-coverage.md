---
title: "Check the hosted search that users and the latency experiment run (#16028)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-15
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise-infra, hosted availability
aboutObjects: tortoise, search ranking, latency
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16028#issuecomment-7721969894 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Check the hosted search that users and the latency experiment run

## Scope + Plan — #16028

### Confirmed problem

[Four failures on two revisions](https://github.com/daniel-ospina/tortoise/issues/16028#issuecomment-7721969894) followed [#16286](https://github.com/daniel-ospina/tortoise/pull/16286). The hosted search still passes one query, its limit and the same three output fields. Code that identifies the read by the innermost function now assigns it to a local function. One check reports an unauthorized caller, another finds no user read to compare with the experiment. The test that varies those arguments also expects punctuation from the old call. Confidence is high in this diagnosis. The comparison of source alone cannot prove what an HTTP request actually runs.

**FALSIFIER:** Reject a repair that accepts an unrelated, unused, second or differently configured read, loses coverage of a caller that chooses its own order, or rejects a rename of the function that actually performs the user read.

### Alternatives considered

- Adding the new helper name to the list would grant permission by spelling. Moving the product call back would compromise the private timeout handling.
- Treating every nested function as its parent would allow an unrelated sibling to inherit permission. The inventory explicitly rules that out in `tests/test_rerank_pool.py:2484`.
- Identify just the search route's single read, retain the other caller checks and demonstrate that a real request executes that read with the expected settings. This preserves the [user search decision](https://github.com/daniel-ospina/tortoise/pull/14281) and [experiment checks](https://github.com/daniel-ospina/tortoise/pull/14326).

### Complexity and domains

Standard, code and tests. One change to the existing coverage of search selection and latency comparisons. Tests and this plan only. No production changes, benchmark settings, permissions, public interfaces or deployment. The separate storage work on [#16173](https://github.com/daniel-ospina/tortoise/pull/16173) owns its text checks.

### Integration Surface Map

| Surface | Risk | Proof |
| --- | --- | --- |
| Hosted GET /v1/search and caller inventory | R1 | Exercise a nondefault limit, recognizable query and distinguishable result order through the registered route. Verify one real read and preserve the downstream ordering control. |
| Latency experiment and its comparison with hosted search | R2 | Check the warm-up and measured arguments against the same hosted read. Vary selection options and try missing, extra and unrelated reads. |

### Research

[Research and CI evidence](https://github.com/daniel-ospina/tortoise/issues/16028#issuecomment-7721969894) compares the parent, the changed commit and main at `83e34198433b`. On the parent three latency checks passed. The inventory test timed out after 300 seconds on a busy host, so the parent run is inconclusive for that check. The [prior independent diagnosis](https://github.com/daniel-ospina/tortoise/issues/16028#issuecomment-7720072538) isolates the caller mismatch.

### Wiring

| Code or consumer | Role after the change |
| --- | --- |
| `tortoise/hosted_api.py:18811` and `tortoise/hosted_api.py:18821` | Existing read and worker handoff. Exercise through HTTP. Leave production unchanged. |
| `tests/test_rerank_pool.py:2462` and its local `_sites` | Retain the single hosted user grant and all other caller restrictions. Keep the existing test of a caller that selects its own order. |
| `tests/test_14192_read_wave_tool.py:3876` | Adjust the hosted selection in `_door_read_contract` and exercise the registered route in the same module. Its consumers check the shipped search, argument changes and deliberate faults. Leave the general `_owner` logic intact. |
| `tests/test_14192_read_wave_tool.py:12360` | Vary the selected call by structure. Preserve the wrong-setting, second-read and SDK definition checks. |
| `tools/read_wave_latency.py:296` and `tools/read_wave_latency.py:305` | Warm-up and measured reads remain unchanged. Only the measured read may add the trace. |
| Optional shared helper under `tests/` | If necessary, share the same narrow selection between these two test files only. No product imports from tests. |

### Implementation and proof

1. In a disposable home and isolated test lane, run the four failing cases on unchanged main. Time each full file before and after. Retain the original assertions on order, limits, trace, missing grants and the single authority. Keep the two existing caller inventories aligned.
2. In the hosted file alone identify the unique module-level search route and its one read, whether direct, in a lambda or inside its local function. Require one read identity in that route, including nested definitions. Count before granting it. Refuse an extra read even if one is disabled, tolerate unrelated endpoints without widening the route's settings, and leave all other references in the regular inventory. Never grant a bare function name to another endpoint. Do not change general nested ownership, public/private spelling checks, opt-outs or harness binding analysis.
3. Put the HTTP exercise in `tests/test_14192_read_wave_tool.py`. Use the actual registered GET route with a scoped local test Organization and a controlled SDK at the existing data boundary. Keep real handler logic and offload. Use a recording read that returns two distinguishable results. Verify a nondefault limit and query arrive unchanged, only the five existing parameters are supplied after binding, and order and count survive to the HTTP response. A dead read cannot satisfy this check. Reuse the existing experiment coverage. A change to `tortoise/hosted_api.py` alone selects this module and skips the ranking file. Confirm this with the existing selection check at `tests/test_14192_read_wave_tool.py:224` and a disposable hosted-only change which keeps the unused local function but bypasses the live read. No new CI guard or manifest change. Restore overrides in all exits, permit no real requests or user settings. Do not pin source positions, helper names or log text.
4. In the latency file, replace the comma-dependent substitution for the hosted mutations with a change to the selected call expression. Require one actual target and parseable changed cases. Preserve both SDK mutations. Refresh inaccurate comments only in the touched sections. Keep the five-argument and boolean-setting rules intact.
5. Prove the risks below with isolated fault injections and clean controls, then run both files on Linux and check a scratch integration with the current #16173 revision if still open. Record base, head, results, timings and any pre-existing failure separately. Run the normal independent code and test reviews, lint, documentation checks and exact-head review procedure. No green claim for a timeout, skip, missing comparison or unexplained failure.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. A false grant lets a caller silently change which results survive. Run the route and existing ordering check. Require the same result after renaming the local function. Break the actual call by ignoring the query, setting another limit or bypassing the read with the dead helper left in place. Require the latter to fail in the test file run on a hosted-only change. Each must fail. A different endpoint with the same local name, a second sibling read or removal of another caller's required opt-out must still fail the inventory. No broad change to nested owners.
- R2. The latency experiment silently measures a different search. An extra hosted read, a missing read, `_rerank_candidates=False`, `kind="statement"`, extra SDK definition, or a selection option on the measured or warm-up read must fail for the intended reason. An unrelated endpoint cannot authorize an extra argument. Confirm the ordinary measured trace remains allowed. The three failing read-wave checks and the ranking case must pass on the final revision.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** unless caused by the change, newly reachable or defeating its purpose.

- Storage and extraction behavior, the general syntax resolver, changes to the benchmark itself, wall-clock performance of user requests, and unrelated test cleanup.

**Acceptance:** Both risks proved at the reviewed head with timing and mutation evidence, independent code and test review clean, one reviewed PR referencing #16028. Leave issue closure and merging to the existing process.

## Independent plan review

**Rounds:** 2 (verifiers: 1, class: code)

1. R1. The route check could have gone into a file skipped by a hosted-only PR. The actual CI selector chose the API and onboarding surfaces and included the latency file alone of these two. Specified that file for the HTTP check and required a bypass control retaining the unused helper. No new selection guard.
2. A fresh reviewer reopened the comparison, code and decisions, verified the CI selection and the separate storage edits, and returned NO ISSUES FOUND.

**Additional baseline evidence.** On the changed revision `41c485d32c54`, the four selected cases all failed in 264.55 seconds on a busy host. One reported the new nested owner and three reported zero hosted reads. The local parent run had three passes and a timeout. Implementation and proof remain due.
