---
title: "Capstone #11935 Pre-Registration — Reasoning Loop End-to-End Proof (L1–L7)"
type: evidence
domain: platform
doc_status: active
created: 2026-12-12
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: tortoise-reasoning, tortoise-ep, tortoise-value-layer
aboutObjects: "#11934, #11935, #7860, #11822, #11823, #11824, #11825, #11826, #11926, #11928"
governingAgreement: "#11934"
---

# Capstone #11935 Pre-Registration — The Reasoning Loop (L1–L7)

**Epic:** #11934 · **Capstone:** #11935 · **Design of record:** `docs/plans/2026-11-11-goal-measurement-and-reasoning.md` · **Runner:** `tools/capstone_reasoning_loop.py`

## Closing Rule

Close `#11934` / `#11935` **only** when all seven pre-registered criteria **L1–L7** (`REQUIRED_CRITERIA`) score **GREEN (7/7)** in one end-to-end run against a fresh disposable throwaway graph with a JSONL journal (`TortoiseSDK(db_path, event_log_path=log_path)`), zero external network keys, and this pre-registration commit strictly preceding the scored run artifact on `origin/main`.

## Pre-Registered Criteria Table (L1–L7)

| ID | Criterion | Metric | Denominator | Bar |
|---|---|---|---|---|
| **L1** | Reading changes goal posterior (`IMPL` ↑ ≥0.10, `NAND` ↓ ≥0.10) | `min(impl_delta, nand_drop)` where `impl_delta = post_impl - 0.5`, `nand_drop = pre_nand - post_nand` | 2 directions (`IMPL`, `NAND`) | `>= 0.10` on both legs (2/2) |
| **L2** | Comparison decision table is total across `(comparator × reading-vs-threshold relation)` with zero unhandled combinations | Total cells matched by exactly 1 `DECISION_TABLE` row with valid state and boolean flip | `576` (`10` comparator spellings × `9` reading relations × `3` previous states × `2` dwell settings = `540` live cells + `36` abstract `_Inputs` cells) | `== 576 / 576` (`1.0`, 0 unhandled, 0 ambiguous) |
| **L3** | State flip retires previous state; retired node excluded by EVERY read leg | Read legs excluding the superseded judgement Point (`search`, `retrieval`, `ep_factors`, `ranking`, `audit`) | `5` read legs | `== 5 / 5` (`1.0`) |
| **L4** | Eventual, not capped — 4-level cascade propagates end to end in one write + pass; 6-level cascade reports honest coverage denominator (not pass radius) | Sub-assertions passed: (a) 4-level goal cascade moves `g4` > 0.500 in 1 write + 1 pass and flips < 0.500 on `unmet`; (b) 6-level chain under bounded `dream(mode="local", max_hops=2)` reports `ep_reachable_claims == 7` (full graph, not pass radius) and `no_belief > 0`; (c) retired judgement Points excluded from `ep_reachable_claims` and `graph_live_claims` | `3` cascade/census invariants | `== 3 / 3` (`1.0`) |
| **L5** | Changing target invalidates derived state and derives new state under new threshold | Sub-assertions passed: (a) `invalidate_stale` detects `target-revised` and retracts old claim (`status='retracted'`, `validTo` set, `goalState` cleared); (b) `judge_and_record` under revised `Target.from_node` derives opposite state (`unmet`); (c) `_compute_confidence()` moves goal posterior into the new direction (`< 0.40`) | `3` invalidation/re-derivation invariants | `== 3 / 3` (`1.0`) |
| **L6** | `rebuild_all` parity byte-for-byte on derived props (`derived == replay(journal)`) after every mutating row above | Mutating rows (`L1`, `L3`, `L4`, `L5`) achieving byte-for-byte equality on all derived props (`judgementState`, `judgementReason`, `judgementStrength`, `comparator`, `threshold`, `dwell`, `goalId`, `indicatorId`, `targetId`, `readingId`, `readingValue`, `readingAsOf`, `claimClass`, `status`, `validTo`, `confidence`, `posterior_alpha`, `posterior_beta`, `ep_alpha`, `ep_beta`, `baseline_set`, `baseline_source`, `goalState`) + `check_consistency` introduces NO NEW divergence (the post-rebuild verdict equals the pre-rebuild one; a PRE-EXISTING live divergence — `#15985`, EP state on a superseded claim — is reported in the row's `details` and never counted as parity) + post-rebuild `_compute_confidence(require_calibration=True)` clean | `4` mutating rows (`L1`, `L3`, `L4`, `L5`) | `== 4 / 4` (`1.0`) |
| **L7** | Explain surface ("why is this goal green?") names the reading, the target, and the comparison | Phases (`L1` green, `L3` flipped, `L5` re-derived, `L6` post-rebuild) where `why.assemble_why_blocks(proj, [goal_id])[goal_id]["assessment"][0]` names non-empty `reading` (`point_id`, `content_snippet`, `value`, `unit`, `as_of`), `target` (`point_id`, `content_snippet`), and comparison (`state`, `comparator`, `threshold`, `dwell`) with zero retired judgements | `4` explain checks | `== 4 / 4` (`1.0`) |

## Ordering Invariant

1. This file and `preregistration.json` MUST merge to `origin/main` in a PR carrying **zero** scored run logs.
2. Any scored log (`docs/evidence/11935-capstone/capstone-<sha>.log`) MUST have an add-commit strictly later than this file's add-commit on `origin/main`.
3. Same-commit or predating logs are refused with exit code `3` (`UNPREREGISTERED`).
