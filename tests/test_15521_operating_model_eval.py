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
import os
import sys
from pathlib import Path

import pytest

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
    assert positive["scores"]["projections"] == 1.0
    projections = positive["details"]["projections"]
    assert projections["business_spine"]["score"] == 1.0
    assert projections["business_spine"]["errors"] == []
    assert projections["goal_cascade"]["delivery_chain_score"] == 1.0
    assert set(projections["goal_cascade"]["delivery_chain_expected"]) <= set(
        projections["goal_cascade"]["delivery_chain_found"]
    )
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

    # Each named behavioural criterion must be able to fail the pass gate on its own.
    # (a) only defect = promoted Daily Ops chatter in Business Spine kinds.
    positive_script = json.loads(
        (EVAL_DIR / "fixtures" / "scripted_positive.json").read_text()
    )
    noisy = sdk_factory()
    try:
        run_eval.seed_scripted(noisy, positive_script)
        for i in range(4):
            kind = "product-strategy:competitor" if i == 0 else "core:goal"
            noisy.create_entity("object", f"Flaky CI runner retry {i}", objectKind=kind)
        noise_only = run_eval._evaluate_positive(noisy, spec)
    finally:
        noisy.close()
    assert noise_only["passed"] is False
    assert noise_only["scores"]["noise_purity"] < 0.90
    assert any(
        "competitor" in str(node["kind"])
        for node in noise_only["details"]["extra_spine_nodes"]
    )

    # (b) only defect = a prose relation sentence in a property instead of a declared edge.
    prose = sdk_factory()
    try:
        run_eval.seed_scripted(prose, positive_script)
        graph = grader.read_graph(prose)
        node = grader.match_entities(graph["nodes"], spec)["goal_revenue"]
        graph["nodes"][node["id"]]["props"]["relations"] = (
            "Grow self-serve revenue addresses Guided CSV onboarding"
        )
        prose_only = grader.grade_positive(prose, spec, graph=graph)
    finally:
        prose.close()
    assert prose_only["passed"] is False
    assert prose_only["details"]["prose_edges"]
    assert prose_only["scores"]["declared_relations"] < 0.90

    # (c) only defect = an undeclared edge predicate.
    undec = sdk_factory()
    try:
        run_eval.seed_scripted(undec, positive_script)
        graph = grader.read_graph(undec)
        matched = grader.match_entities(graph["nodes"], spec)
        graph["edges"].append({
            "from_id": matched["goal_revenue"]["id"],
            "to_id": matched["pain_setup"]["id"],
            "type": "MYSTERY_REL",
            "predicate": "mysteryRelation",
            "direction": None,
        })
        undeclared_only = grader.grade_positive(undec, spec, graph=graph)
    finally:
        undec.close()
    assert undeclared_only["passed"] is False
    assert undeclared_only["details"]["undeclared_edges"]

    # (d) only defect = every MCP workspace_url invalid.
    bad_url = sdk_factory()
    try:
        run_eval.seed_scripted(bad_url, positive_script)
        url_only = grader.grade_positive(
            bad_url,
            spec,
            mcp_observations=[{
                "tool": "tortoise_get_entity",
                "expected_entity": "goal_revenue",
                "expected_route": "goals",
                "expected_entity_id": grader.match_entities(
                    grader.read_graph(bad_url)["nodes"], spec
                )["goal_revenue"]["id"],
                "workspace_url": "not-a-valid-deep-link",
            }],
        )
    finally:
        bad_url.close()
    assert url_only["passed"] is False
    assert url_only["scores"]["workspace_url"] == 0.0

    # Half the expected MCP calls observed scores 0.5 against the expected count.
    partial = sdk_factory()
    try:
        run_eval.seed_scripted(partial, positive_script)
        matched = grader.match_entities(grader.read_graph(partial)["nodes"], spec)
        env_before = dict(os.environ)
        observations = run_eval.collect_mcp_observations(partial, spec, matched)
        assert dict(os.environ) == env_before
        assert len(observations) == len(spec["mcp_calls"]) == 2
        partial_url = grader.grade_positive(partial, spec, mcp_observations=observations[:1])
    finally:
        partial.close()
    assert partial_url["scores"]["workspace_url"] == 0.5
    assert partial_url["passed"] is False

    # A graph written through the extractor path stores the declared hierarchy
    # predicate (contains/decomposesInto -> hasPart) and must still pass.
    extracted_script = json.loads(json.dumps(positive_script))
    for edge in extracted_script["edges"]:
        if edge["predicate"] in ("contains", "decomposesInto"):
            edge["predicate"] = "hasPart"
            edge.pop("direction", None)
    ext = sdk_factory()
    try:
        run_eval.seed_scripted(ext, extracted_script)
        extractor_written = run_eval._evaluate_positive(ext, spec)
    finally:
        ext.close()
    assert extractor_written["passed"] is True

    # Same graph with bare node kinds (an MCP-only agent may store them) still passes.
    bare_script = json.loads(json.dumps(extracted_script))
    for node in bare_script["nodes"]:
        if node.get("kind") and ":" in str(node["kind"]):
            node["kind"] = str(node["kind"]).split(":")[-1]
    bare = sdk_factory()
    try:
        run_eval.seed_scripted(bare, bare_script)
        bare_written = run_eval._evaluate_positive(bare, spec)
    finally:
        bare.close()
    assert bare_written["passed"] is True

    # A stored `<-` direction on a relation the pack declares `->` is rejected.
    rev = sdk_factory()
    try:
        run_eval.seed_scripted(rev, positive_script)
        graph = grader.read_graph(rev)
        for edge in graph["edges"]:
            if edge["predicate"] == "addresses":
                edge["direction"] = "<-"
                break
        reversed_edge = grader.grade_positive(rev, spec, graph=graph)
    finally:
        rev.close()
    assert reversed_edge["passed"] is False
    assert any(b.get("reason") == "edge_reversed" for b in reversed_edge["details"]["bridges"])

    # A workspace_url on a different origin must not count as valid.
    wrong_host = sdk_factory()
    try:
        run_eval.seed_scripted(wrong_host, positive_script)
        matched = grader.match_entities(grader.read_graph(wrong_host)["nodes"], spec)
        observations = run_eval.collect_mcp_observations(wrong_host, spec, matched)
        for obs in observations:
            assert obs["workspace_url"]
            obs["workspace_url"] = obs["workspace_url"].replace(
                "app.premiselabs.co", "wrong.example"
            )
        wrong_origin = grader.grade_positive(
            wrong_host, spec, mcp_observations=observations
        )
    finally:
        wrong_host.close()
    assert wrong_origin["scores"]["workspace_url"] == 0.0
    assert wrong_origin["passed"] is False

    # Provenance/mention edges must not fake Business-Spine connectivity or walkability.
    mention_only = sdk_factory()
    try:
        run_eval.seed_scripted(mention_only, positive_script)
        graph = grader.read_graph(mention_only)
        matched = grader.match_entities(graph["nodes"], spec)
        mention_id = next(
            nid for nid, node in graph["nodes"].items()
            if node["name"] == "Standup note requeue failing shard"
        )
        graph["edges"] = [
            {
                "from_id": mention_id,
                "to_id": matched[key]["id"],
                "type": "aboutObject",
                "predicate": "aboutObject",
                "direction": None,
            }
            for key in ("goal_revenue", "pain_setup", "epic_onboarding")
        ]
        mention_grade = grader.grade_positive(mention_only, spec, graph=graph)
    finally:
        mention_only.close()
    assert mention_grade["scores"]["coverage"] < 1.0
    assert mention_grade["scores"]["query_walkability"] == 0.0


def test_tier2_refuses_without_a_provider_key(monkeypatch):
    for key in run_eval._MANAGED_KEYS:
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(SystemExit) as exc:
        run_eval.run_tier2_extractor(grader.load_spec(), k=1)
    assert exc.value.code == 2

    # A non-extractor provider key (OPENAI) does not satisfy the extractor gate.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fixture-not-a-real-key")
    with pytest.raises(SystemExit) as exc:
        run_eval._refuse_unkeyed_tier2(run_eval._EXTRACTOR_KEYS)
    assert exc.value.code == 2
    # ...but it does satisfy the mcp-agent gate (any managed provider key).
    run_eval._refuse_unkeyed_tier2(run_eval._MANAGED_KEYS)

    # An extractor provider key stands the extractor gate down; no model is called here.
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-fixture-not-a-real-key")
    assert run_eval._provider_key_present(run_eval._EXTRACTOR_KEYS) is True
    run_eval._refuse_unkeyed_tier2(run_eval._EXTRACTOR_KEYS)


def test_tier2_mcp_agent_targets_and_grades_the_child_graph(monkeypatch, tmp_path):
    """The child agent must write the same isolated DB the parent grades."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-fixture-not-a-real-key")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "fixture-should-not-leak")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "fixture-should-not-leak")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgres://fixture-should-not-leak")
    monkeypatch.setenv("GH_TOKEN", "fixture-should-not-leak")
    script_path = EVAL_DIR / "fixtures" / "scripted_positive.json"
    fake_agent = tmp_path / "fake_agent.py"
    fake_agent.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        f"sys.path.insert(0, {str(EVAL_DIR)!r})\n"
        "import run_eval\n"
        "from tortoise.sdk import TortoiseSDK\n"
        "prompt = sys.argv[-1]\n"
        "db = os.environ['TORTOISE_DB_PATH']\n"
        "assert os.path.isabs(db)\n"
        "assert os.environ['TORTOISE_DB_URI'] == ''\n"
        "assert os.environ['TORTOISE_API_KEY'] == ''\n"
        "assert os.environ.get('SUPABASE_SERVICE_ROLE_KEY') == ''\n"
        "assert os.environ.get('R2_SECRET_ACCESS_KEY') == ''\n"
        "assert os.environ.get('TORTOISE_RECORD_DSN') == ''\n"
        "assert 'GH_TOKEN' not in os.environ\n"
        "assert os.environ['OPENROUTER_API_KEY'] == 'sk-fixture-not-a-real-key'\n"
        "agent_dir = Path(os.environ['PI_CODING_AGENT_DIR'])\n"
        "home = Path(os.environ['HOME'])\n"
        "assert agent_dir == home / '.pi' / 'agent'\n"
        "assert not Path('.mcp.json').exists()\n"
        "assert not (agent_dir / '.mcp.json').exists()\n"
        "assert not (home / 'keys.env').exists()\n"
        "assert not (agent_dir / 'gh-cred').exists()\n"
        "assert not (agent_dir / 'state').exists()\n"
        "assert not (agent_dir / 'extensions' / 'mcp-client').exists()\n"
        "agent_cfg = json.loads((agent_dir / 'mcp.json').read_text())\n"
        "assert 'mcp_bridge' not in json.dumps(agent_cfg)\n"
        "assert os.environ['PI_CODING_AGENT_SESSION_DIR'] == str(agent_dir / 'sessions')\n"
        "mcp_env = agent_cfg['mcpServers']['tortoise']['env']\n"
        "assert mcp_env['TORTOISE_DB_PATH'] == db\n"
        "assert mcp_env['TORTOISE_DB_URI'] == ''\n"
        "assert mcp_env.get('SUPABASE_SERVICE_ROLE_KEY') == ''\n"
        "assert mcp_env.get('R2_SECRET_ACCESS_KEY') == ''\n"
        "if 'Northwind' in prompt:\n"
        f"    sdk = TortoiseSDK(db)\n"
        f"    run_eval.seed_scripted(sdk, json.loads(Path({str(script_path)!r}).read_text()))\n"
        "    sdk.close()\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    report = run_eval.run_tier2_mcp_agent(
        grader.load_spec(),
        k=1,
        agent_cmd=f"{sys.executable} {fake_agent}",
        db_path="rel.db",
    )
    assert report["summary"]["passes"] == 1
    assert report["summary"]["pass_rate"] == 1.0


def test_tier2_mcp_agent_records_an_unlaunchable_agent_as_a_failed_run(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-fixture-not-a-real-key")
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    report = run_eval.run_tier2_mcp_agent(
        grader.load_spec(),
        k=1,
        agent_cmd="/nonexistent-operating-model-agent-binary",
    )
    assert report["summary"]["passes"] == 0
    assert report["summary"]["pass_rate"] == 0.0
    assert all(
        run["positive"].get("passed") is False
        for run in report["summary"]["runs"]
    )


def test_spine_misbucketing_and_truncated_delivery_cascade_redden_the_eval(
    monkeypatch, sdk_factory
):
    """Wave 3D: strict Business Spine bucket purity + multi-hop delivery-chain
    cascade guards must each be able to fail the pass gate on their own."""
    from tortoise import sense_making

    spec = grader.load_spec()
    script = json.loads((EVAL_DIR / "fixtures" / "scripted_positive.json").read_text())

    # (a) Bucket-purity guard: if everything is dumped into `products_features`,
    #     core:goal / core:strategy / core:rule / core:budget / dev:software all
    #     land there and the eval MUST fail.
    sdk = sdk_factory()
    try:
        run_eval.seed_scripted(sdk, script)
        monkeypatch.setattr(
            sense_making,
            "_classify_spine_bucket",
            lambda raw_kind, kind_label, layer, meta=None: ("products_features", None),
        )
        misbucketed = run_eval._evaluate_positive(sdk, spec)
    finally:
        sdk.close()
    monkeypatch.undo()
    assert misbucketed["passed"] is False
    spine = misbucketed["details"]["projections"]["business_spine"]
    assert spine["score"] < 1.0
    err_keys = {e["key"] for e in spine["errors"]}
    assert {
        "goal_revenue",
        "strategy_selfserve",
        "rule_onboarding",
        "budget_launch",
        "software_importer",
    } <= err_keys
    assert any(
        e.get("reason") == "forbidden_in_products_features" for e in spine["errors"]
    )

    # (b) Truncated-cascade guard: with the old one-hop predicate set (no
    #     realises/serves/produces) the Goal→Feature→Capability→Component chain
    #     is never walked and the eval MUST fail.
    sdk = sdk_factory()
    try:
        run_eval.seed_scripted(sdk, script)
        monkeypatch.setattr(
            sense_making,
            "_allowed_cascade_predicates",
            lambda registry: (
                set(sense_making._DEFAULT_STRUCTURAL_OUT_PREDS),
                set(sense_making._DEFAULT_STRUCTURAL_IN_PREDS),
            ),
        )
        truncated = run_eval._evaluate_positive(sdk, spec)
    finally:
        sdk.close()
    monkeypatch.undo()
    assert truncated["passed"] is False
    goal_cascade = truncated["details"]["projections"]["goal_cascade"]
    assert goal_cascade["delivery_chain_score"] < 1.0
    assert "capability_activation" not in goal_cascade["delivery_chain_found"]
