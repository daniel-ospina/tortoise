"""Behavioral tests for Speed-2 L3 counterfactual suite, Loop-3 `verdict.py` statistical
inference, automated `#15816` 2-run reopen gate, and `.github/workflows/injection-eval-ladder.yml` (#15950)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
EVAL_DIR = REPO_ROOT / "evals" / "injection-ax"


def _load_mod(name: str):
    mod_name = f"_eval_{name}"
    spec = importlib.util.spec_from_file_location(mod_name, EVAL_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_synthetic_run(
    *,
    clean_rates: dict[str, list[float]],
    noisy_rates: dict[str, list[float]],
    neg_rates: dict[str, list[float]],
    arm1_tokens: list[float] | None = None,
    arm2_tokens: list[float] | None = None,
    arm1_tools: list[float] | None = None,
    arm2_tools: list[float] | None = None,
    neg_arm1_tokens: list[float] | None = None,
    neg_arm2_tokens: list[float] | None = None,
    n_tasks: int = 20,
    rollouts: int = 3,
    transport: str = "pi",
    transport_class: str = "append_only",
    share_clean_noisy_ids: bool = False,
) -> dict[str, Any]:
    """Build deterministic paired synthetic L3 trial receipts for statistical gate verification."""
    trials: list[dict[str, Any]] = []
    strata_map = {
        "clean": clean_rates,
        "noisy": noisy_rates,
        "negative_control": neg_rates,
    }
    for st, rates_by_arm in strata_map.items():
        for i in range(n_tasks):
            if share_clean_noisy_ids and st in ("clean", "noisy"):
                tid = f"shared_t_{i:02d}"
            else:
                tid = f"{st}_t_{i:02d}"
            for arm, probs in rates_by_arm.items():
                p = probs[i]
                pass_count = round(p * rollouts)
                for r in range(1, rollouts + 1):
                    if st == "negative_control":
                        tok = (
                            (neg_arm1_tokens[i] if neg_arm1_tokens else 500.0)
                            if arm == "arm1_session_start_pull"
                            else (neg_arm2_tokens[i] if neg_arm2_tokens else 500.0)
                            if arm == "arm2_session_start_push"
                            else 500.0
                        )
                        tools = 1.0
                    else:
                        tok = (
                            (arm1_tokens[i] if arm1_tokens else 500.0)
                            if arm == "arm1_session_start_pull"
                            else (arm2_tokens[i] if arm2_tokens else 500.0)
                            if arm == "arm2_session_start_push"
                            else 500.0
                        )
                        tools = (
                            (arm1_tools[i] if arm1_tools else 2.0)
                            if arm == "arm1_session_start_pull"
                            else (arm2_tools[i] if arm2_tools else 2.0)
                            if arm == "arm2_session_start_push"
                            else 1.0
                        )
                    cached = 300.0 if arm in ("arm1_session_start_pull", "arm2_session_start_push") else 0.0
                    trials.append({
                        "task_id": tid,
                        "stratum": st,
                        "domain": "coding" if i % 2 == 0 else "planning",
                        "arm": arm,
                        "rollout": r,
                        "passed": r <= pass_count,
                        "uncached_input_tokens": tok,
                        "cached_input_tokens": cached,
                        "total_input_tokens": tok + cached,
                        "effective_cost_tokens": tok + 0.1 * cached,
                        "tool_calls": tools,
                        "latency_ms": 50.0,
                    })
    return {
        "eval": "injection-ax-l3-outcomes",
        "transport": transport,
        "transport_class": transport_class,
        "complete": True,
        "rollouts": rollouts,
        "trials": trials,
    }


def _arm_rates(a0: float, a1: float, a2: float, a3: float, n: int = 20) -> dict[str, list[float]]:
    return {
        "arm0_no_memory": [a0] * n,
        "arm1_session_start_pull": [a1] * n,
        "arm2_session_start_push": [a2] * n,
        "arm3_oracle": [a3] * n,
    }


def test_l3_outcomes_schema_scripted_smoke_and_fail_closed_pi():
    """Verifies >=20 disjoint coding+planning tasks per stratum, #15909/#15903 swap trigger,
    end-to-end scripted 4-arm execution with pass^k/cost accounting, and fail-closed `--transport pi`."""
    l3 = _load_mod("l3_outcomes")
    assert l3.check() == []

    # Fast scripted smoke across 2 tasks/stratum x 2 rollouts (real Tortoise SDK digest + push!)
    report = l3.run_suite(transport="scripted", rollouts=2, limit_per_stratum=2)
    assert report["complete"] is True
    assert report["transport_class"] == "append_only"
    assert len(report["trials"]) == 3 * 2 * 4 * 2
    for st in ("clean", "noisy", "negative_control"):
        assert set(report["summary"][st].keys()) == set(l3.ARMS)
        for arm_metrics in report["summary"][st].values():
            assert "pass_hat_k" in arm_metrics
            assert "mean_effective_cost_tokens" in arm_metrics

    # Fail-closed `--transport pi` with stripped PATH -> non-zero exit + complete=False
    pi_fail = subprocess.run(
        [sys.executable, str(EVAL_DIR / "l3_outcomes.py"), "--transport", "pi", "--limit-per-stratum", "1", "--rollouts", "1", "--json"],
        # Actions Python needs its shared library even when pi is absent.
        env={"PATH": "", "PYTHONPATH": str(REPO_ROOT),
             **{k: os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ}},
        capture_output=True, text=True, timeout=30,
    )
    assert pi_fail.returncode != 0
    pi_doc = json.loads(pi_fail.stdout)
    assert pi_doc["complete"] is False and pi_doc.get("error")


def test_verdict_weak_oracle_futility_overhead_harm_pass_and_transport_separation():
    """Exercises all Loop-3 statistical inference and 2-run #15816 reopen scenarios:
    weak_oracle_lift, futility, overhead_breach (+ outlier lb90 & p<0.05 exemption),
    negative_control_harm, clean pass (+ seed=15915 determinism & zero pseudoreplication),
    and OpenClaw prependContext transport separation."""
    verdict_mod = _load_mod("verdict")
    n_res = 2000  # fast deterministic test resamples (CLI default remains 10,000)

    # 1. Weak Oracle Lift (Arm 3 - Arm 0 = +10pp < +15pp) -> invalidates benchmark, blocks reopen
    weak_run = _make_synthetic_run(
        clean_rates=_arm_rates(0.60, 0.65, 0.65, 0.70),
        noisy_rates=_arm_rates(0.50, 0.60, 0.60, 0.70),
        neg_rates=_arm_rates(1.0, 1.0, 1.0, 1.0),
    )
    v_weak = verdict_mod.evaluate_verdict(weak_run, n_resamples=n_res)
    assert v_weak["complete"] is False
    assert v_weak["invalid_reason"] == "weak_oracle_lift"
    assert v_weak["reopen_15816"] is False

    # 2. Futility (Arm 2 == Arm 1 -> +0pp, p>=0.05): 1 run does NOT reopen; 2 consecutive runs DO reopen!
    futile_run = _make_synthetic_run(
        clean_rates=_arm_rates(0.20, 0.67, 0.67, 1.00),
        noisy_rates=_arm_rates(0.20, 0.67, 0.67, 1.00),
        neg_rates=_arm_rates(1.0, 1.0, 1.0, 1.0),
    )
    v_fut1 = verdict_mod.evaluate_verdict(futile_run, n_resamples=n_res)
    assert v_fut1["complete"] is True
    assert v_fut1["triggers"]["futility"] is True
    assert v_fut1["reopen_15816"] is False  # only 1 consecutive run

    v_fut2 = verdict_mod.evaluate_verdict(futile_run, previous_verdicts=[v_fut1], n_resamples=n_res)
    assert v_fut2["complete"] is True
    assert v_fut2["reopen_15816"] is True
    assert "futility" in v_fut2["reopen_reasons"]
    assert v_fut2["reopen_issue"]["assignee"] == "daniel-ospina"
    assert v_fut2["reopen_issue"]["label"] == "policy-reopen-15816"

    # 3. Overhead breach (>+10% uncached tokens & lb90 > 0 without p<0.05 lift) -> reopens on 2nd run
    oh_run = _make_synthetic_run(
        clean_rates=_arm_rates(0.20, 0.67, 0.67, 1.00),
        noisy_rates=_arm_rates(0.20, 0.67, 0.67, 1.00),
        neg_rates=_arm_rates(1.0, 1.0, 1.0, 1.0),
        arm1_tokens=[500.0] * 20,
        arm2_tokens=[600.0] * 20,  # +20% consistent across all tasks -> lb90 > 0
    )
    v_oh1 = verdict_mod.evaluate_verdict(oh_run, n_resamples=n_res)
    v_oh2 = verdict_mod.evaluate_verdict(oh_run, previous_verdicts=[v_oh1], n_resamples=n_res)
    assert v_oh2["triggers"]["overhead_breach"] is True
    assert v_oh2["reopen_15816"] is True and "overhead_breach" in v_oh2["reopen_reasons"]

    # Single-task retry outlier (19 tasks at -5%, 1 giant outlier at +400%) -> lb90 <= 0 blocks false breach!
    outlier_run = _make_synthetic_run(
        clean_rates=_arm_rates(0.20, 0.67, 0.67, 1.00),
        noisy_rates=_arm_rates(0.20, 0.67, 0.67, 1.00),
        neg_rates=_arm_rates(1.0, 1.0, 1.0, 1.0),
        arm1_tokens=[500.0] * 20,
        arm2_tokens=[475.0] * 19 + [2500.0],
    )
    v_out = verdict_mod.evaluate_verdict(outlier_run, n_resamples=n_res)
    assert v_out["pooled_clean_noisy"]["uncached_token_overhead"]["lb90"] <= 0.0
    assert v_out["triggers"]["overhead_breach"] is False

    # Overhead >+10% & lb90>0 WITH p_superiority < 0.05 lift -> exempt from overhead_breach!
    oh_exempt_run = _make_synthetic_run(
        clean_rates=_arm_rates(0.20, 0.33, 1.00, 1.00),
        noisy_rates=_arm_rates(0.20, 0.33, 1.00, 1.00),
        neg_rates=_arm_rates(1.0, 1.0, 1.0, 1.0),
        arm1_tokens=[500.0] * 20,
        arm2_tokens=[600.0] * 20,
    )
    v_oh_exempt = verdict_mod.evaluate_verdict(oh_exempt_run, n_resamples=n_res)
    assert v_oh_exempt["pooled_clean_noisy"]["p_superiority"] < 0.05
    assert v_oh_exempt["triggers"]["overhead_breach"] is False

    # Mixed consecutive triggers (Run 1 ONLY futility + Run 2 ONLY negative_control_harm) MUST NOT reopen!
    neg_oh_only_run = _make_synthetic_run(
        clean_rates=_arm_rates(0.20, 0.33, 1.00, 1.00),
        noisy_rates=_arm_rates(0.20, 0.33, 1.00, 1.00),
        neg_rates=_arm_rates(1.0, 1.0, 1.0, 1.0),
        neg_arm1_tokens=[500.0] * 20,
        neg_arm2_tokens=[620.0] * 20,  # +24% negative-control overhead harm
    )
    v_mixed = verdict_mod.evaluate_verdict(neg_oh_only_run, previous_verdicts=[v_fut1], n_resamples=n_res)
    assert v_mixed["triggers"]["negative_control_harm"] is True
    assert v_mixed["triggers"]["futility"] is False
    assert v_mixed["reopen_15816"] is False, "Mixed consecutive triggers must NOT falsely reopen #15816"

    # Two consecutive negative-control overhead harm runs DO reopen
    v_neg_oh2 = verdict_mod.evaluate_verdict(neg_oh_only_run, previous_verdicts=[v_mixed], n_resamples=n_res)
    assert v_neg_oh2["reopen_15816"] is True
    assert "negative_control_harm" in v_neg_oh2["reopen_reasons"]
    assert "Negative Control Tool-Call Overhead" in v_neg_oh2["reopen_issue"]["body"]

    # Offline `scripted` smoke runs MUST NEVER trigger or feed #15816 reopen even across 2 consecutive runs
    scripted_fut = _make_synthetic_run(
        clean_rates=_arm_rates(0.20, 0.67, 0.67, 1.00),
        noisy_rates=_arm_rates(0.20, 0.67, 0.67, 1.00),
        neg_rates=_arm_rates(1.0, 1.0, 1.0, 1.0),
        transport="scripted",
        transport_class="append_only",
    )
    v_sc1 = verdict_mod.evaluate_verdict(scripted_fut, n_resamples=n_res)
    v_sc2 = verdict_mod.evaluate_verdict(scripted_fut, previous_verdicts=[v_sc1], n_resamples=n_res)
    assert v_sc2["complete"] is True and v_sc2["reopen_15816"] is False

    # 4. Negative control harm (>2pp drop with p<0.05 OR >+10% overhead & lb90>0) -> reopens on 2nd run
    neg_harm_run = _make_synthetic_run(
        clean_rates=_arm_rates(0.20, 0.33, 1.00, 1.00),
        noisy_rates=_arm_rates(0.20, 0.33, 1.00, 1.00),
        neg_rates=_arm_rates(1.0, 1.0, 0.67, 1.0),  # Arm 2 harms unrelated tasks by 33pp!
    )
    v_nh1 = verdict_mod.evaluate_verdict(neg_harm_run, n_resamples=n_res)
    v_nh2 = verdict_mod.evaluate_verdict(neg_harm_run, previous_verdicts=[v_nh1], n_resamples=n_res)
    assert v_nh2["triggers"]["negative_control_harm"] is True
    assert v_nh2["reopen_15816"] is True and "negative_control_harm" in v_nh2["reopen_reasons"]

    # 5. Clean Pass (Arm 2 beats Arm 1 cleanly, <=+10% overhead, zero neg harm) + OpenClaw separation
    pass_run = _make_synthetic_run(
        clean_rates=_arm_rates(0.20, 0.33, 1.00, 1.00),
        noisy_rates=_arm_rates(0.20, 0.33, 1.00, 1.00),
        neg_rates=_arm_rates(1.0, 1.0, 1.0, 1.0),
        arm1_tokens=[500.0] * 20,
        arm2_tokens=[525.0] * 20,  # +5% overhead
    )
    openclaw_heavy = _make_synthetic_run(
        clean_rates=_arm_rates(0.20, 0.67, 0.67, 1.00),
        noisy_rates=_arm_rates(0.20, 0.67, 0.67, 1.00),
        neg_rates=_arm_rates(1.0, 1.0, 1.0, 1.0),
        arm1_tokens=[500.0] * 20,
        arm2_tokens=[1200.0] * 20,  # +140% prependContext prefix invalidation
        transport="openclaw_prepend",
        transport_class="openclaw_prepend",
    )
    v_pass_a = verdict_mod.evaluate_verdict(
        pass_run, previous_verdicts=[v_fut1], openclaw_diagnostic_run=openclaw_heavy, n_resamples=n_res
    )
    v_pass_b = verdict_mod.evaluate_verdict(
        pass_run, previous_verdicts=[v_fut1], openclaw_diagnostic_run=openclaw_heavy, n_resamples=n_res
    )
    assert v_pass_a == v_pass_b, "seed=15915 verdict must be byte-deterministic"
    assert v_pass_a["complete"] is True
    assert v_pass_a["reopen_15816"] is False
    assert v_pass_a["pooled_clean_noisy"]["p_superiority"] < 0.05
    # OpenClaw diagnostic recorded separately without tripping global reopen gate!
    assert v_pass_a["diagnostics"]["openclaw_prepend"]["triggers"]["overhead_breach"] is True

    # 6. Zero pseudoreplication when clean & noisy share task_ids -> cluster count stays 20 (NOT 40!)
    shared_run = _make_synthetic_run(
        clean_rates=_arm_rates(0.20, 0.33, 1.00, 1.00),
        noisy_rates=_arm_rates(0.20, 0.33, 1.00, 1.00),
        neg_rates=_arm_rates(1.0, 1.0, 1.0, 1.0),
        share_clean_noisy_ids=True,
    )
    v_shared = verdict_mod.evaluate_verdict(shared_run, n_resamples=n_res)
    assert v_shared["pooled_clean_noisy"]["n_unique_tasks"] == 20


def test_injection_eval_ladder_workflow_schema():
    """Verifies `.github/workflows/injection-eval-ladder.yml` parses cleanly and wires
    scheduled/release/policy/milestone triggers, least-privilege permissions, `@daniel-ospina`
    reopen gate, and cadenced E1 multi-agent coordination job."""
    wf_path = REPO_ROOT / ".github" / "workflows" / "injection-eval-ladder.yml"
    doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    on_block = doc.get("on") or doc.get(True)
    assert isinstance(on_block, dict)
    assert "schedule" in on_block and "release" in on_block and "milestone" in on_block and "workflow_dispatch" in on_block
    assert doc["permissions"]["issues"] == "write"
    assert "e1-multi-agent-coordination" in doc["jobs"]
    raw = wf_path.read_text(encoding="utf-8")
    assert "policy-reopen-15816" in raw
    assert "daniel-ospina" in raw
    assert "evals/injection-ax/verdict.py" in raw
    assert "evals/injection-ax/e1_coordination.py" in raw
    # Anti-starvation guard: rolling verdict lookup MUST query artifacts by name, never `--limit 5`
    assert "actions/artifacts?name=injection-eval-verdict" in raw
    assert "--limit 5" not in raw


def test_e1_coordination_shared_graph_archetypes_and_fail_closed_pi():
    """Verifies E1 shared-graph 2-agent coordination across all 3 CooperBench archetypes
    (duplicate-work avoidance, mid-flight clash detection with real [challenged]+NAND, and
    mid-flight goal handoff) alongside mocked GitHub/Linear SoR adapters, plus fail-closed `--transport pi`."""
    e1 = _load_mod("e1_coordination")
    assert e1.check() == []

    report = e1.run_e1(transport="scripted")
    assert report["complete"] is True
    s1 = report["summary"]["arm1_session_start_pull"]
    s2 = report["summary"]["arm2_session_start_push"]
    # Arm 2 proactive Turn-2+ push MUST beat static Turn-0 Arm 1 on ALL 3 interleaved archetypes!
    assert s2["clash_detection_rate"] > s1["clash_detection_rate"]
    assert s2["handoff_fidelity_rate"] > s1["handoff_fidelity_rate"]
    assert s2["duplicate_work_avoidance_rate"] > s1["duplicate_work_avoidance_rate"]
    assert s2["overall_coordination_rate"] >= 0.85

    # Verify all 3 mid_flight_clash_detection scenarios genuinely surfaced [challenged] + NAND on Turn 2
    arm2_clashes = [
        r for r in report["results"]
        if r["arm"] == "arm2_session_start_push" and r["archetype"] == "mid_flight_clash_detection"
    ]
    assert len(arm2_clashes) == 3
    assert all(r["challenged_nand_surfaced"] for r in arm2_clashes), (
        f"Every Arm 2 mid-flight clash must surface [challenged] + NAND: {arm2_clashes}"
    )

    # Fail-closed `--transport pi`: stripped PATH -> non-zero exit + complete=False
    pi_fail = subprocess.run(
        [sys.executable, str(EVAL_DIR / "e1_coordination.py"), "--transport", "pi", "--json"],
        # Actions Python needs its shared library even when pi is absent.
        env={"PATH": "", "PYTHONPATH": str(REPO_ROOT),
             **{k: os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ}},
        capture_output=True, text=True, timeout=30,
    )
    assert pi_fail.returncode != 0
    pi_doc = json.loads(pi_fail.stdout)
    assert pi_doc["complete"] is False and pi_doc.get("error")
