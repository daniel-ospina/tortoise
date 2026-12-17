"""#15521 — the operating-model eval distinguishes a connected map from a pile.

Coarse behavioural test: drives the deterministic Tier-0 runner against a real
graph store (the `sdk_factory` fixture / test_lane.py URI seam) and proves the
grader CAN fail — a well-connected Business Spine scores high, while a
disconnected/noisy/wrong-kind graph and a negative-control violation score low.
No LLM calls.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


EVAL_DIR = REPO / "evals" / "operating-model"
grader = _load_module("operating_model_grader", EVAL_DIR / "grader.py")
run_eval = _load_module("operating_model_run_eval", EVAL_DIR / "run_eval.py")


def test_tier0_grader_scores_a_connected_map_high_and_reddens_broken_writes(sdk_factory):
    spec = grader.load_spec()

    report = run_eval.run_tier0(spec, sdk_factory=lambda: sdk_factory())
    positive = report["positive"]
    assert report["passed"] is True, json.dumps(report, indent=2, default=str)[:2000]
    assert positive["overall"] >= 0.90
    assert positive["scores"]["coverage"] == 1.0
    assert positive["scores"]["noise_purity"] == 1.0
    assert positive["scores"]["declared_relations"] == 1.0
    assert positive["scores"]["query_walkability"] == 1.0
    assert positive["scores"]["workspace_url"] == 1.0
    answer = positive["details"]["query"]["answer"]
    assert "goal_revenue" in answer["found"]
    assert "pain_setup" in answer["found"]
    assert all(obs["valid"] for obs in positive["details"]["workspace_urls"])

    # Negative control: engineering chatter is written but leaves 0 Business Spine entities.
    assert report["negative_control"]["abstention"] == 1.0
    assert report["negative_control"]["spine_entity_count"] == 0

    # Broken graph: disconnected expected nodes, a wrong-layer kind, a prose edge,
    # and Daily Ops chatter promoted into Business Spine kinds.
    bad = sdk_factory()
    try:
        bad.create_entity("point", "Grow self-serve revenue to $5M ARR", pointKind="statement")
        bad.create_entity(
            "object",
            "Self-serve onboarding epic",
            objectKind="core:goal",
            relations="Self-serve onboarding epic addresses Grow self-serve revenue to $5M ARR",
        )
        bad.create_entity("object", "Northwind Signals", objectKind="product-strategy:product")
        bad.create_entity("object", "Guided CSV onboarding", objectKind="product-strategy:feature")
        bad.create_entity("object", "Flaky CI runner retry", objectKind="core:goal")
        bad.create_entity("object", "PR #142 bump test runner cache", objectKind="product-strategy:feature")
        bad.create_entity("object", "Standup note requeue failing shard", objectKind="product-strategy:customerProblem")
        broken = grader.grade_positive(bad, spec, mcp_observations=[])
    finally:
        bad.close()

    assert broken["passed"] is False
    assert broken["overall"] < positive["overall"] - 0.50
    assert broken["scores"]["coverage"] < 0.5
    assert broken["scores"]["noise_purity"] < 1.0
    assert broken["scores"]["kind_compliance"] < 1.0
    assert broken["scores"]["declared_relations"] < 0.5
    assert broken["scores"]["query_walkability"] == 0.0
    assert broken["details"]["prose_edges"], "prose edge was not detected"
    assert broken["details"]["extra_spine_nodes"], "promoted chatter was not detected"

    # Negative-control violation: a Business Spine entity minted from pure chatter reddens abstention.
    neg = sdk_factory()
    try:
        script = json.loads((EVAL_DIR / "fixtures" / "scripted_negative.json").read_text())
        run_eval.seed_scripted(neg, script)
        assert grader.grade_negative(neg, spec)["abstention"] == 1.0
        neg.create_entity("object", "Grow self-serve revenue to $5M ARR", objectKind="core:goal")
        violated = grader.grade_negative(neg, spec)
        assert violated["abstention"] == 0.0
        assert violated["passed"] is False
        assert violated["spine_entity_count"] == 1
    finally:
        neg.close()
