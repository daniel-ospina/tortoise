---
title: "Remove stale influence at zero weight (#4749)"
type: engineering
domain: product
doc_status: live
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: "#4749, Remove stale influence at zero weight"
created: 2026-12-24
---
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/4749#issuecomment-8018241250 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->

# Remove stale influence at zero weight

**Goal** · A connection whose effective weight reaches exactly zero must stop influencing a decision immediately, including on a graph that remembers its earlier influence. This is the solver prerequisite of #4749. Leave the issue open for the separate rating decision, hydration and replay.

**Confirmed problem** · High confidence from [the isolated reproduction](https://github.com/daniel-ospina/tortoise/issues/4749#issuecomment-8017333668). At base 0eaebd28e9 the all-zero rival case exits at `tortoise/ep.py:1961` (`if w_max <= 0.0:`). In mixed competition `tortoise/ep.py:1992` (`damped_lam = d * raw_lam + (1.0 - d) * old_lam`) retains earlier contributions. A zero that changes a neighbour on pass one versus selectively pre-cleared history, or differs from the absent-link baseline, falsifies the fix.

**Alternatives** · Skipping a disabled factor preserves its old messages. Clearing during the update still lets another factor use stale inputs. Reinitializing every message discards unrelated state. Clear only disabled slots up front, keep affected claims in the posterior pass and reuse the two existing message writers. Standard complexity, backend only. No schema, SDK, deployment or ontology change.

## Integration Surface Map

One shared preparation step in the resident and scenario solvers. Verify stored messages and unrounded posteriors on temporary graphs. The scenario must still respect clamped boundaries and cannot persist changes.

### Wiring

| Caller or consumer | Behavior | Evidence |
|---|---|---|
| `TortoiseEP.run` after cache load | Separate active regular and exclusive factors before shuffling or warm-start checks | First-pass rival control and both warm modes |
| `TortoiseEP.scenario` after loading the temporary cache | Clear disabled slots before freezing boundary messages. Preserve committed boundary beliefs | Isolated scenario and committed state controls |
| `_write_message` and `_write_back_message` | Clear incoming influence including direct backward slots, keep unrelated slots | Directional, n-ary and direct graph assertions |
| Posterior update and cache flush | Recompute affected claims even when no active factors remain | Restore and absent-link controls |

### Task 1 · Selective cleanup

**Intent** · Preserve all active contributions when relevance vanishes.
**Acceptance** · All R checks below pass and a disabled rival cannot influence an active rival for even one iteration.
**Files** · Modify `tortoise/ep.py`. Test in `tests/test_ep_zero_weight_cleanup.py`.

1. Establish a warm prior with real messages, inject a final zero independently of the modifier policy, compare against absent and selectively cleared controls. Reproduce the stale result without the fix.
2. Partition once before iteration in both solvers. Clear zero messages through the existing typed writers. Keep all claims in scope. In a scenario initialize the touch record first. Clear disabled forward and back slots in the transient message and tilt caches before freezing boundary writes. Preserve the committed marginal, never flush this temporary cache, and continue clamping all active updates. Both writer guards otherwise return early for clamped targets (base `tortoise/ep.py:1593` and `tortoise/ep.py:1691`).
3. Run `uv run python tools/test_lane.py run -- tests/test_ep_zero_weight_cleanup.py tests/test_15147_ep_scenario.py tests/test_16461_batched_scenario_overlay.py -q` in the worktree. Require green tests and retain the regression that fails without clearing.

### Review Scope Contract

**Class:** code

- R1 · Old influence survives → baseline and zero-slot assertions across binary, direct, n-ary, mutual, directed, coherence and both warm settings.
- R2 · Active rivals read stale messages → one-iteration comparison with selective pre-clear plus mixed rival and unrelated component controls.
- R3 · Restoration loses information → restore the original weight and compare posteriors and message slots to the original solve.
- R4 · Scenario isolation changes → verify an interior zero and two rivals sharing a clamped boundary. Compare the other rival’s first pass with a control that pre-clears only the disabled slot while holding the committed boundary and active history fixed. Require identical persisted messages and posteriors before and after the scenario.

**Threat classes** · (not adversarial)
**Out of scope** · Numerical mapping of grades, live policy, hydration and replay of a future zero modifier, unrelated defects, stylistic preferences and alternate architectures.
**Acceptance** · Evidence for each risk and no unresolved defect caused or exposed by this change.
Record the full implementation commit SHA from `git rev-parse HEAD` with each test command and its output. Repeat on the final clean checkout after any fix or rebase. A failure to run is not a pass.
