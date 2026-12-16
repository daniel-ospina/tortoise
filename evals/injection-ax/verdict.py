"""Statistically Valid Task-Clustered Verdict & Automated `#15816` Reopen Gate (`evals/injection-ax/verdict.py`).

Implements Loop 3 of `daniel-ospina/tortoise#15915` honoring Daniel's `#15816` `OVERRIDES` ruling
(`DEFAULT_MODE = "both"` is NEVER silently flipped; reopening requires statistically valid evidence
across >= 2 consecutive complete scheduled runs on primary `append_only` transport):

1. **Benchmark Manipulation Check (Validity Precondition):**
   Clean stratum MUST clear `Arm 3 (Oracle) - Arm 0 (No Memory) >= +15.0pp` (`0.15`), else emits
   `complete: false, invalid_reason: "weak_oracle_lift"` and refuses to trigger a reopen.
2. **Task-Clustered Paired Inference (Zero Pseudoreplication, `seed=15915`, `n_resamples=10_000`):**
   - Cluster unit is ALWAYS unique `task_id` (`d_i = mean_{stratum, k}(Arm 2_i - Arm 1_i)`).
   - Paired sign-flip permutation test (`10,000` iterations, Phipson-Smyth `(hits + 1) / (N + 1)`):
     one-sided `p_superiority` (`H1: Arm 2 > Arm 1`) on pooled clean+noisy, and one-sided `p_harm`
     (`H1: Arm 2 < Arm 1`) on `negative_control`.
   - Percentile bootstrap 95% CI for accuracy lift.
   - Paired ratio-of-means overhead on `uncached_input_tokens` and `tool_calls`:
     `(mean_i(cost_2,i) - mean_i(cost_1,i)) / max(mean_i(cost_1,i), 1.0)`
     paired with task-clustered bootstrap 90% lower bound (`lb90 > 0.0`) to block single-task outliers.
   - Transparently reports `total_input_tokens`, `cached_input_tokens`,
     `effective_cost_tokens = uncached + 0.1 * cached`, and `pass_hat_k` (`pass^k`).
3. **Transport Separation:**
   Global `#15816` reopen gate evaluates ONLY primary `append_only` transport (`pi`/`additionalContext`);
   OpenClaw `prependContext` prefix-invalidation runs are reported separately under `diagnostics`.
4. **2-Run Consecutive Reopen Trigger (`policy-reopen-15816` -> `@daniel-ospina`):**
   Fires if and only if >= 2 consecutive complete primary runs trigger ANY of:
   - (a) `futility`: pooled `mean(Arm 2 - Arm 1) <= +2.0pp` AND one-sided `p_superiority >= 0.05`;
   - (b) `overhead_breach`: pooled uncached-token OR tool-call overhead `> +10.0%` AND `lb90 > 0.0`
         without `p_superiority < 0.05` lift (confirmed on both consecutive runs);
   - (c) `negative_control_harm`: unrelated-task accuracy drop `> 2.0pp` (`p_harm < 0.05`) OR
         ratio-of-means overhead `> +10.0%` AND `lb90 > 0.0` (confirmed on both consecutive runs).
"""
from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any

DEFAULT_SEED = 15915
DEFAULT_RESAMPLES = 10_000
ORACLE_MIN_LIFT = 0.15        # +15.0pp clean Oracle - No Memory validity precondition
FUTILITY_MAX_LIFT = 0.02      # <= +2.0pp pooled lift
ALPHA_P = 0.05                # one-sided significance threshold
OVERHEAD_MAX_RATIO = 0.10     # > +10.0% ratio-of-means overhead threshold
NEG_HARM_MAX_DROP = 0.02      # > 2.0pp negative-control accuracy drop
MIN_CONSECUTIVE_RUNS = 2
MIN_TASKS_DEFAULT = 20
MIN_ROLLOUTS_DEFAULT = 3

ARM0 = "arm0_no_memory"
ARM1 = "arm1_session_start_pull"
ARM2 = "arm2_session_start_push"
ARM3 = "arm3_oracle"
REQUIRED_STRATA = ("clean", "noisy", "negative_control")
REQUIRED_ARMS = (ARM0, ARM1, ARM2, ARM3)


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _percentile(sorted_xs: list[float], q: float) -> float:
    if not sorted_xs:
        return 0.0
    pos = max(0.0, min(1.0, q)) * (len(sorted_xs) - 1)
    lo = int(pos)
    hi = min(len(sorted_xs) - 1, lo + 1)
    frac = pos - lo
    return sorted_xs[lo] * (1.0 - frac) + sorted_xs[hi] * frac


def _cluster_by_task(
    trials: list[dict[str, Any]],
    *,
    strata: tuple[str, ...],
) -> dict[str, dict[str, dict[str, float]]]:
    """Aggregate rollout rows strictly by unique `task_id` -> `arm` -> metric means.

    Zero pseudoreplication: computes per-`(stratum, task_id, arm)` rollout means first,
    then equal-weight averages across strata if a `task_id` spans multiple strata so unequal
    rollout counts never skew stratum weighting.
    """
    by_stratum: dict[str, dict[str, dict[str, list[dict[str, Any]]]]] = {}
    for row in trials:
        st = row.get("stratum")
        if st not in strata:
            continue
        tid = str(row["task_id"])
        arm = str(row["arm"])
        by_stratum.setdefault(tid, {}).setdefault(arm, {}).setdefault(str(st), []).append(row)

    out: dict[str, dict[str, dict[str, float]]] = {}
    for tid in sorted(by_stratum.keys()):
        arm_map: dict[str, dict[str, float]] = {}
        for arm, st_rows_map in by_stratum[tid].items():
            st_metrics: list[dict[str, float]] = []
            total_rollouts = 0
            for rows in st_rows_map.values():
                total_rollouts += len(rows)
                uncached = _mean([float(r.get("uncached_input_tokens", 0.0)) for r in rows])
                cached = _mean([float(r.get("cached_input_tokens", 0.0)) for r in rows])
                total_in = _mean([
                    float(
                        r.get(
                            "total_input_tokens",
                            float(r.get("uncached_input_tokens", 0.0)) + float(r.get("cached_input_tokens", 0.0)),
                        )
                    )
                    for r in rows
                ])
                eff_cost = _mean([
                    float(
                        r.get(
                            "effective_cost_tokens",
                            float(r.get("uncached_input_tokens", 0.0)) + 0.1 * float(r.get("cached_input_tokens", 0.0)),
                        )
                    )
                    for r in rows
                ])
                tools = _mean([float(r.get("tool_calls", 0.0)) for r in rows])
                passed = _mean([1.0 if r.get("passed") else 0.0 for r in rows])
                all_passed = 1.0 if all(bool(r.get("passed")) for r in rows) else 0.0
                st_metrics.append({
                    "pass_rate": passed,
                    "all_passed": all_passed,
                    "uncached_input_tokens": uncached,
                    "cached_input_tokens": cached,
                    "total_input_tokens": total_in,
                    "effective_cost_tokens": eff_cost,
                    "tool_calls": tools,
                })
            arm_map[arm] = {
                "n_rollouts": float(total_rollouts),
                "pass_rate": _mean([m["pass_rate"] for m in st_metrics]),
                "all_passed": 1.0 if all(m["all_passed"] >= 1.0 for m in st_metrics) else 0.0,
                "uncached_input_tokens": _mean([m["uncached_input_tokens"] for m in st_metrics]),
                "cached_input_tokens": _mean([m["cached_input_tokens"] for m in st_metrics]),
                "total_input_tokens": _mean([m["total_input_tokens"] for m in st_metrics]),
                "effective_cost_tokens": _mean([m["effective_cost_tokens"] for m in st_metrics]),
                "tool_calls": _mean([m["tool_calls"] for m in st_metrics]),
            }
        out[tid] = arm_map
    return out


def _paired_sign_flip_pvalue(
    diffs: list[float],
    *,
    alternative: str,
    n_resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
) -> float:
    """One-sided task-clustered paired sign-flip permutation p-value (`seed=15915`).

    `alternative="greater"` tests `H1: mean(diffs) > 0`;
    `alternative="less"` tests `H1: mean(diffs) < 0`.
    """
    n = len(diffs)
    if n == 0:
        return 1.0
    obs = _mean(diffs)
    rng = random.Random(seed)
    ge = 0
    for _ in range(n_resamples):
        s = 0.0
        for d in diffs:
            s += d if rng.getrandbits(1) else -d
        perm_mean = s / n
        if alternative == "greater":
            if perm_mean >= obs - 1e-12:
                ge += 1
        elif alternative == "less":
            if perm_mean <= obs + 1e-12:
                ge += 1
        else:
            raise ValueError(f"unknown alternative: {alternative!r}")
    return (ge + 1.0) / (n_resamples + 1.0)


def _bootstrap_mean_ci95(
    diffs: list[float],
    *,
    n_resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
) -> tuple[float, float]:
    n = len(diffs)
    if n == 0:
        return (0.0, 0.0)
    rng = random.Random(seed + 1)
    means: list[float] = []
    for _ in range(n_resamples):
        s = 0.0
        for _ in range(n):
            s += diffs[rng.randrange(n)]
        means.append(s / n)
    means.sort()
    return (_percentile(means, 0.025), _percentile(means, 0.975))


def _ratio_of_means_overhead(
    cost2: list[float],
    cost1: list[float],
    *,
    n_resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
) -> dict[str, float]:
    """Paired ratio-of-means overhead `(mean(c2) - mean(c1)) / max(mean(c1), 1.0)` + bootstrap 90% LB."""
    n = len(cost1)
    if n == 0 or len(cost2) != n:
        return {"ratio": 0.0, "lb90": 0.0, "mean_arm1": 0.0, "mean_arm2": 0.0}
    m1 = _mean(cost1)
    m2 = _mean(cost2)
    ratio = (m2 - m1) / max(m1, 1.0)
    rng = random.Random(seed + 2)
    boot: list[float] = []
    for _ in range(n_resamples):
        s1 = 0.0
        s2 = 0.0
        for _ in range(n):
            idx = rng.randrange(n)
            s1 += cost1[idx]
            s2 += cost2[idx]
        bm1 = s1 / n
        bm2 = s2 / n
        boot.append((bm2 - bm1) / max(bm1, 1.0))
    boot.sort()
    return {
        "ratio": round(ratio, 6),
        "lb90": round(_percentile(boot, 0.10), 6),
        "mean_arm1": round(m1, 3),
        "mean_arm2": round(m2, 3),
    }


def _arm_cost_summary(clusters: dict[str, dict[str, dict[str, float]]], arm: str) -> dict[str, float]:
    rows = [c[arm] for c in clusters.values() if arm in c]
    if not rows:
        return {}
    return {
        "n_tasks": float(len(rows)),
        "pass_rate": round(_mean([r["pass_rate"] for r in rows]), 4),
        "pass_hat_k": round(_mean([r["all_passed"] for r in rows]), 4),
        "mean_uncached_input_tokens": round(_mean([r["uncached_input_tokens"] for r in rows]), 2),
        "mean_cached_input_tokens": round(_mean([r["cached_input_tokens"] for r in rows]), 2),
        "mean_total_input_tokens": round(_mean([r["total_input_tokens"] for r in rows]), 2),
        "mean_effective_cost_tokens": round(_mean([r["effective_cost_tokens"] for r in rows]), 2),
        "mean_tool_calls": round(_mean([r["tool_calls"] for r in rows]), 3),
    }


def _evaluate_single_run(
    run_data: dict[str, Any],
    *,
    seed: int = DEFAULT_SEED,
    n_resamples: int = DEFAULT_RESAMPLES,
    min_tasks: int = MIN_TASKS_DEFAULT,
    min_rollouts: int = MIN_ROLLOUTS_DEFAULT,
) -> dict[str, Any]:
    """Compute validity checks, task-clustered paired stats, and single-run trigger flags."""
    transport = str(run_data.get("transport") or "unknown")
    transport_class = str(run_data.get("transport_class") or ("openclaw_prepend" if transport == "openclaw_prepend" else "append_only"))

    if not run_data.get("complete"):
        return {
            "complete": False,
            "invalid_reason": "incomplete_run",
            "error": run_data.get("error") or "upstream run marked complete=false",
            "transport": transport,
            "transport_class": transport_class,
            "triggers": {"futility": False, "overhead_breach": False, "negative_control_harm": False},
        }

    trials = run_data.get("trials")
    if not isinstance(trials, list) or not trials:
        return {
            "complete": False,
            "invalid_reason": "empty_trials",
            "transport": transport,
            "transport_class": transport_class,
            "triggers": {"futility": False, "overhead_breach": False, "negative_control_harm": False},
        }

    stratum_clusters: dict[str, dict[str, dict[str, dict[str, float]]]] = {}
    for st in REQUIRED_STRATA:
        cl = _cluster_by_task(trials, strata=(st,))
        if len(cl) < min_tasks:
            return {
                "complete": False,
                "invalid_reason": "insufficient_sample_size",
                "detail": f"stratum {st!r} has {len(cl)} unique tasks (< {min_tasks})",
                "transport": transport,
                "transport_class": transport_class,
                "triggers": {"futility": False, "overhead_breach": False, "negative_control_harm": False},
            }
        for tid, amap in cl.items():
            for arm in REQUIRED_ARMS:
                if arm not in amap:
                    return {
                        "complete": False,
                        "invalid_reason": "missing_arm",
                        "detail": f"task {tid!r} in stratum {st!r} missing arm {arm!r}",
                        "transport": transport,
                        "transport_class": transport_class,
                        "triggers": {"futility": False, "overhead_breach": False, "negative_control_harm": False},
                    }
                if int(amap[arm]["n_rollouts"]) < min_rollouts:
                    return {
                        "complete": False,
                        "invalid_reason": "insufficient_rollouts",
                        "detail": f"task {tid!r} arm {arm!r} has {int(amap[arm]['n_rollouts'])} rollouts (< {min_rollouts})",
                        "transport": transport,
                        "transport_class": transport_class,
                        "triggers": {"futility": False, "overhead_breach": False, "negative_control_harm": False},
                    }
        stratum_clusters[st] = cl

    # 1. Clean stratum Oracle manipulation check: Arm 3 - Arm 0 >= +15.0pp (with IEEE-754 epsilon)
    clean_cl = stratum_clusters["clean"]
    oracle_diffs = [clean_cl[tid][ARM3]["pass_rate"] - clean_cl[tid][ARM0]["pass_rate"] for tid in sorted(clean_cl)]
    clean_oracle_lift = _mean(oracle_diffs)
    if clean_oracle_lift < ORACLE_MIN_LIFT - 1e-12:
        return {
            "complete": False,
            "invalid_reason": "weak_oracle_lift",
            "clean_oracle_lift": round(clean_oracle_lift, 4),
            "oracle_min_lift": ORACLE_MIN_LIFT,
            "transport": transport,
            "transport_class": transport_class,
            "triggers": {"futility": False, "overhead_breach": False, "negative_control_harm": False},
        }

    # 2. Pooled clean + noisy unique-task-clustered inference (zero pseudoreplication!)
    pooled_cl = _cluster_by_task(trials, strata=("clean", "noisy"))
    pooled_tids = sorted(pooled_cl.keys())
    pooled_acc_diffs = [pooled_cl[t][ARM2]["pass_rate"] - pooled_cl[t][ARM1]["pass_rate"] for t in pooled_tids]
    pooled_lift = _mean(pooled_acc_diffs)
    p_superiority = _paired_sign_flip_pvalue(pooled_acc_diffs, alternative="greater", n_resamples=n_resamples, seed=seed)
    ci95_lo, ci95_hi = _bootstrap_mean_ci95(pooled_acc_diffs, n_resamples=n_resamples, seed=seed)

    pooled_tok_oh = _ratio_of_means_overhead(
        [pooled_cl[t][ARM2]["uncached_input_tokens"] for t in pooled_tids],
        [pooled_cl[t][ARM1]["uncached_input_tokens"] for t in pooled_tids],
        n_resamples=n_resamples, seed=seed + 10,
    )
    pooled_tool_oh = _ratio_of_means_overhead(
        [pooled_cl[t][ARM2]["tool_calls"] for t in pooled_tids],
        [pooled_cl[t][ARM1]["tool_calls"] for t in pooled_tids],
        n_resamples=n_resamples, seed=seed + 20,
    )

    # 3. Negative Control (ETH-Zurich unrelated tasks) harm arm
    neg_cl = stratum_clusters["negative_control"]
    neg_tids = sorted(neg_cl.keys())
    neg_acc_diffs = [neg_cl[t][ARM2]["pass_rate"] - neg_cl[t][ARM1]["pass_rate"] for t in neg_tids]
    neg_drop = -_mean(neg_acc_diffs)  # positive means Arm 2 performed WORSE than Arm 1
    p_neg_harm = _paired_sign_flip_pvalue(neg_acc_diffs, alternative="less", n_resamples=n_resamples, seed=seed + 30)
    neg_tok_oh = _ratio_of_means_overhead(
        [neg_cl[t][ARM2]["uncached_input_tokens"] for t in neg_tids],
        [neg_cl[t][ARM1]["uncached_input_tokens"] for t in neg_tids],
        n_resamples=n_resamples, seed=seed + 40,
    )
    neg_tool_oh = _ratio_of_means_overhead(
        [neg_cl[t][ARM2]["tool_calls"] for t in neg_tids],
        [neg_cl[t][ARM1]["tool_calls"] for t in neg_tids],
        n_resamples=n_resamples, seed=seed + 50,
    )

    # 4. Single-run trigger predicates
    trigger_futility = (pooled_lift <= FUTILITY_MAX_LIFT) and (p_superiority >= ALPHA_P)
    pooled_oh_exceeded = (
        (pooled_tok_oh["ratio"] > OVERHEAD_MAX_RATIO and pooled_tok_oh["lb90"] > 0.0)
        or (pooled_tool_oh["ratio"] > OVERHEAD_MAX_RATIO and pooled_tool_oh["lb90"] > 0.0)
    )
    trigger_overhead_breach = pooled_oh_exceeded and not (p_superiority < ALPHA_P and pooled_lift > 0.0)
    neg_acc_harm = (neg_drop > NEG_HARM_MAX_DROP) and (p_neg_harm < ALPHA_P)
    neg_oh_harm = (
        (neg_tok_oh["ratio"] > OVERHEAD_MAX_RATIO and neg_tok_oh["lb90"] > 0.0)
        or (neg_tool_oh["ratio"] > OVERHEAD_MAX_RATIO and neg_tool_oh["lb90"] > 0.0)
    )
    trigger_neg_harm = neg_acc_harm or neg_oh_harm

    strata_summary = {
        st: {arm: _arm_cost_summary(stratum_clusters[st], arm) for arm in REQUIRED_ARMS}
        for st in REQUIRED_STRATA
    }

    return {
        "complete": True,
        "invalid_reason": None,
        "seed": seed,
        "n_resamples": n_resamples,
        "transport": transport,
        "transport_class": transport_class,
        "clean_oracle_lift": round(clean_oracle_lift, 4),
        "oracle_manipulation_passed": True,
        "pooled_clean_noisy": {
            "n_unique_tasks": len(pooled_tids),
            "arm2_minus_arm1_lift": round(pooled_lift, 4),
            "ci95": [round(ci95_lo, 4), round(ci95_hi, 4)],
            "p_superiority": round(p_superiority, 5),
            "uncached_token_overhead": pooled_tok_oh,
            "tool_call_overhead": pooled_tool_oh,
        },
        "negative_control": {
            "n_unique_tasks": len(neg_tids),
            "arm1_minus_arm2_drop": round(neg_drop, 4),
            "p_harm": round(p_neg_harm, 5),
            "uncached_token_overhead": neg_tok_oh,
            "tool_call_overhead": neg_tool_oh,
        },
        "strata_summary": strata_summary,
        "triggers": {
            "futility": bool(trigger_futility),
            "overhead_breach": bool(trigger_overhead_breach),
            "negative_control_harm": bool(trigger_neg_harm),
        },
        "swap_trigger": run_data.get("swap_trigger"),
    }


def evaluate_verdict(
    current_run: dict[str, Any],
    *,
    previous_verdicts: list[dict[str, Any]] | None = None,
    openclaw_diagnostic_run: dict[str, Any] | None = None,
    seed: int = DEFAULT_SEED,
    n_resamples: int = DEFAULT_RESAMPLES,
    min_tasks: int = MIN_TASKS_DEFAULT,
    min_rollouts: int = MIN_ROLLOUTS_DEFAULT,
) -> dict[str, Any]:
    """Produce a complete Loop-3 `verdict.json` with 2-run consecutive `#15816` reopen automation."""
    cur = _evaluate_single_run(
        current_run,
        seed=seed,
        n_resamples=n_resamples,
        min_tasks=min_tasks,
        min_rollouts=min_rollouts,
    )

    diagnostics: dict[str, Any] = {}
    if openclaw_diagnostic_run is not None:
        diagnostics["openclaw_prepend"] = _evaluate_single_run(
            openclaw_diagnostic_run,
            seed=seed,
            n_resamples=n_resamples,
            min_tasks=min_tasks,
            min_rollouts=min_rollouts,
        )

    # Exclude offline `scripted` smoke runs from primary rolling history and #15816 reopen eligibility!
    prior_complete_primary = [
        v for v in (previous_verdicts or [])
        if isinstance(v, dict)
        and v.get("complete") is True
        and v.get("transport_class", "append_only") == "append_only"
        and v.get("transport") != "scripted"
    ]

    # Global #15816 reopen gate is strictly scoped to live primary `append_only` transport,
    # and computes consecutive streaks PER INDIVIDUAL condition (a)/(b)/(c) — mixed triggers
    # (e.g., Run 1 futility + Run 2 overhead_breach) never falsely satisfy "on both runs".
    trigger_keys = ("futility", "overhead_breach", "negative_control_harm")
    trigger_streaks: dict[str, int] = {k: 0 for k in trigger_keys}
    reopen_reasons: list[str] = []
    cur_live_primary = (
        cur["complete"]
        and cur["transport_class"] == "append_only"
        and cur["transport"] != "scripted"
    )
    if cur_live_primary:
        cur_trigs = cur["triggers"]
        for key in trigger_keys:
            if not cur_trigs.get(key):
                continue
            streak = 1
            for prev in reversed(prior_complete_primary):
                if (prev.get("triggers") or {}).get(key):
                    streak += 1
                else:
                    break
            trigger_streaks[key] = streak
            if streak >= MIN_CONSECUTIVE_RUNS:
                reopen_reasons.append(key)

    consecutive_triggered_runs = max(trigger_streaks.values(), default=0)
    reopen_15816 = bool(cur_live_primary and bool(reopen_reasons))

    reopen_issue: dict[str, Any] | None = None
    if reopen_15816:
        pooled = cur["pooled_clean_noisy"]
        neg = cur["negative_control"]
        reopen_issue = {
            "label": "policy-reopen-15816",
            "assignee": "daniel-ospina",
            "title": "Reopen #15816 (`DEFAULT_MODE = \"both\"`): consecutive Speed-2 eval gate triggered",
            "reasons": reopen_reasons,
            "body": (
                "### Automated Loop-3 Reopen Gate (`#15915` -> `#15816`)\n\n"
                f"**Triggered across {consecutive_triggered_runs} consecutive complete primary (`append_only`) runs.**\n"
                f"**Reasons:** `{', '.join(reopen_reasons)}`\n\n"
                "| Metric | Value |\n|---|---|\n"
                f"| Clean Oracle Lift (`Arm 3 - Arm 0`, gate `>= +15.0pp`) | `{cur['clean_oracle_lift']:+.2%}` |\n"
                f"| Pooled Clean+Noisy Lift (`Arm 2 - Arm 1`) | `{pooled['arm2_minus_arm1_lift']:+.2%}` (`95% CI [{pooled['ci95'][0]:+.2%}, {pooled['ci95'][1]:+.2%}]`, `p={pooled['p_superiority']:.4f}`) |\n"
                f"| Pooled Uncached Token Overhead | `{pooled['uncached_token_overhead']['ratio']:+.2%}` (`lb90={pooled['uncached_token_overhead']['lb90']:+.2%}`) |\n"
                f"| Pooled Tool-Call Overhead | `{pooled['tool_call_overhead']['ratio']:+.2%}` (`lb90={pooled['tool_call_overhead']['lb90']:+.2%}`) |\n"
                f"| Negative Control Drop (`Arm 1 - Arm 2`) | `{neg['arm1_minus_arm2_drop']:+.2%}` (`p={neg['p_harm']:.4f}`) |\n"
                f"| Negative Control Uncached Token Overhead | `{neg['uncached_token_overhead']['ratio']:+.2%}` (`lb90={neg['uncached_token_overhead']['lb90']:+.2%}`) |\n"
                f"| Negative Control Tool-Call Overhead | `{neg['tool_call_overhead']['ratio']:+.2%}` (`lb90={neg['tool_call_overhead']['lb90']:+.2%}`) |\n\n"
                "Per `AGENTS.md` Contradiction Test & `#15816` (`OVERRIDES`), `DEFAULT_MODE = \"both\"` was **NOT** "
                "silently flipped. Assigning `@daniel-ospina` to review evidence and decide whether to switch default mode "
                "to `\"session-start\"` (`Arm 1`) or iterate on injection AX.\n"
            ),
        }

    return {
        **cur,
        "trigger_streaks": trigger_streaks,
        "consecutive_triggered_runs": consecutive_triggered_runs,
        "reopen_15816": reopen_15816,
        "reopen_reasons": reopen_reasons,
        "reopen_issue": reopen_issue,
        "diagnostics": diagnostics,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute Loop-3 statistical verdict & #15816 reopen gate.")
    parser.add_argument("--current", required=True, help="Path to current l3_outcomes.py JSON receipt.")
    parser.add_argument("--previous", action="append", default=[], help="Optional prior verdict.json path(s), oldest first.")
    parser.add_argument("--openclaw-diagnostic", default="", help="Optional separate OpenClaw prependContext L3 JSON.")
    parser.add_argument("--output", default="", help="Write verdict JSON to this path (else stdout).")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--resamples", type=int, default=DEFAULT_RESAMPLES)
    args = parser.parse_args(argv)

    cur_data = json.loads(Path(args.current).read_text(encoding="utf-8"))
    prev_list = [json.loads(Path(p).read_text(encoding="utf-8")) for p in args.previous if Path(p).exists()]
    oc_data = json.loads(Path(args.openclaw_diagnostic).read_text(encoding="utf-8")) if args.openclaw_diagnostic else None

    verdict = evaluate_verdict(
        cur_data,
        previous_verdicts=prev_list,
        openclaw_diagnostic_run=oc_data,
        seed=args.seed,
        n_resamples=args.resamples,
    )
    rendered = json.dumps(verdict, indent=2)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0 if verdict["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
