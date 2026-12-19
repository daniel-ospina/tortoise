"""Wave 2A (#10061 + #16667): SKOS Concept.behavior.altitude & 6 Business Spine Bridges.

Coarse behavioural tests proving:
1. `Concept.behavior.altitude` (`spine` | `execution` | `ops`) inherits down
   SKOS `BROADER` (including custom runtime leaf kinds) and fails closed with
   `BehaviorConflictError` on conflicting multi-parent altitudes.
2. All 6 Cross-Pack Business Spine Bridges (Goals, Product, Marketing,
   Architecture, Work nesting, Governance & Strategy) + core-to-core relations
   (without `dev` pack)
   pass pack validation and `relation_guards` with 0 `undeclared_relation_pair`
   warnings and 0 dangling spine island kinds.
3. Enforcing consumers (`extractor_v2.py::build_master_list` / S2 & S4 prompts
   and `sense_making.py` altitude helpers) cleanly distinguish Spine, Execution,
   and Ops.
4. `evals/operating-model` Tier-0 grader scores all 6 bridges cleanly (`1.0`
   declared_relations, coverage, noise_purity, walkability, 0 undeclared edges).
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from tortoise.concept_cache import (
    VALID_ALTITUDES,
    BehaviorConflictError,
    SkosError,
)
from tortoise.extractor_v2 import (
    S2_TMPL,
    S4_TMPL,
    _render_master,
    build_master_list,
)
from tortoise.pack_registry import PackRegistry
from tortoise.relation_guards import ACCEPT, relation_pair_verdict
from tortoise.sense_making import (
    filter_entities_by_altitude,
    resolve_kind_altitude,
    stratify_by_altitude,
)

REPO = Path(__file__).resolve().parents[1]
PACKS_DIR = REPO / "packs"


def _load_registry() -> PackRegistry:
    reg = PackRegistry(PACKS_DIR)
    reg.load_all()
    assert reg.errors == {}, f"unexpected pack errors: {reg.errors}"
    assert reg.unresolved_refs == {}, f"unexpected unresolved refs: {reg.unresolved_refs}"
    return reg


def test_skos_altitude_inheritance_custom_leaves_and_fail_closed_conflict():
    reg = _load_registry()
    cache = reg.concept_cache

    # Inherited & explicit altitudes across Core + all 7 shipped packs
    expected = {
        # Core Spine
        "core:goal": "spine",
        "core:strategy": "spine",
        "core:plan": "spine",
        "core:outcome": "spine",
        "core:indicator": "spine",
        "core:target": "spine",
        "core:rule": "spine",
        "core:risk": "ops",
        "core:organization": "spine",  # inherited from core:Subject
        "core:decision": "spine",
        # Core Execution / Ops
        "core:Project": "execution",
        "core:WorkItem": "ops",
        "core:Problem": "ops",
        "core:deployment": "ops",  # inherited from core:Event
        # Product Strategy Spine (including customerProblem override over core:Problem)
        "product-strategy:product": "spine",
        "product-strategy:feature": "spine",
        "product-strategy:customerSegment": "spine",
        "product-strategy:customerProblem": "spine",
        "product-strategy:customer": "spine",
        "product-strategy:component": "spine",
        "product-strategy:interface": "spine",
        # Dev: single pack spanning Spine (arch) + Execution (epic) + Ops (code/issue/PR/bug)
        "dev:api": "spine",             # inherited from product-strategy:interface
        "dev:software": "spine",        # inherited from product-strategy:component
        "dev:database": "spine",        # inherited from dev:infrastructure
        "dev:theme": "spine",
        "dev:epic": "execution",        # inherited from core:Project
        "dev:issue": "ops",             # inherited from core:WorkItem
        "dev:pullRequest": "ops",       # inherited from core:WorkItem
        "dev:bug": "ops",               # inherited from core:Problem
        "dev:code": "ops",
        "dev:incident": "ops",
        "dev:risk": "ops",  # read alias of core:risk
        # Finance / GTM (#16871)
        "finance:revenueStream": "spine",
        "gtm:deal": "spine",
        "gtm:icp": "spine",
        # Marketing / PM / Venture / Portfolio
        "marketing:channel": "spine",
        "marketing:audience": "spine",
        "marketing:campaign": "execution",
        "marketing:content": "ops",
        "pm:sprint": "execution",
        "pm:card": "ops",
        "pm:issue": "ops",              # inherited via pm:card -> core:WorkItem
        "venture:investment": "spine",
        "venture:program": "execution",
        "venture:actionItem": "ops",
        "portfolio:mandate": "spine",
        "portfolio:allocationTarget": "spine",
    }
    for slug, want in expected.items():
        got = reg.effective_altitude(slug)
        assert got == want, f"{slug}: expected altitude {want!r}, got {got!r}"

    # Every live Object/Subject/Event kind (except abstract core:Object and core:other) has an altitude
    alts = reg.kind_altitudes()
    assert set(alts.values()) <= VALID_ALTITUDES
    missing = [
        rec.slug
        for rec in cache._concepts.values()
        if rec.scheme_role == "kind"
        and rec.status == "live"
        and rec.scheme_slug in ("core:objectTypes", "core:subjectTypes", "core:eventTypes")
        and rec.slug not in ("core:Object", "core:other")
        and rec.slug not in alts
    ]
    assert missing == [], f"live kinds missing altitude: {missing}"

    # Custom runtime leaf kinds inherit altitude automatically from BROADER parent
    staged = cache.for_resolution()
    obj_scheme = staged.get_scheme_by_slug("core:objectTypes")
    assert obj_scheme is not None
    feature_rec = staged.resolve_by_label("product-strategy:feature")[0]
    issue_rec = staged.resolve_by_label("dev:issue")[0]

    custom_spine = staged.create_governed_concept(
        scheme_id=obj_scheme.id,
        slug="custom:capabilitySlice",
        pref_label="Capability Slice",
        origin="runtime",
        broader_ids=[feature_rec.id],
    )
    assert staged.effective_altitude(custom_spine.id) == "spine"

    custom_ops = staged.create_governed_concept(
        scheme_id=obj_scheme.id,
        slug="custom:hotfixTicket",
        pref_label="Hotfix Ticket",
        origin="runtime",
        broader_ids=[issue_rec.id],
    )
    assert staged.effective_altitude(custom_ops.id) == "ops"

    # Multi-parent BROADER with conflicting altitudes fails closed (BehaviorConflictError)
    with pytest.raises(BehaviorConflictError):
        staged.create_governed_concept(
            scheme_id=obj_scheme.id,
            slug="custom:ambiguousThing",
            pref_label="Ambiguous Thing",
            origin="runtime",
            broader_ids=[feature_rec.id, issue_rec.id],
        )

    # Invalid altitude values fail closed in both ConceptCache and PackRegistry validator
    with pytest.raises(SkosError):
        staged.upsert_concept(
            scheme_id=obj_scheme.id,
            slug="custom:badAlt",
            pref_label="Bad Alt",
            origin="pack",
            behavior={"altitude": "stratosphere"},
        )
    errs = reg._validate_concepts(
        [{"slug": "demo:bad", "scheme": "core:objectTypes", "behavior": {"altitude": "invalid"}}],
        "demo",
    )
    assert any("altitude" in e for e in errs)


def test_five_cross_pack_spine_bridges_and_core_relations_without_dev(tmp_path):
    # Core-to-core relations work even when NO domain packs (including `dev`) are installed
    empty_reg = PackRegistry(tmp_path)
    empty_reg.load_all()
    assert empty_reg.packs == {}
    core_triples = {
        (r["predicate"], r.get("fromKind"), r.get("toKind"))
        for r in empty_reg.list_relations()
    }
    for required in (
        ("hasPart", "core:goal", "core:goal"),
        ("addresses", "core:goal", "core:goal"),
        ("addresses", "core:strategy", "core:goal"),
        ("addresses", "core:plan", "core:goal"),
        ("measuredBy", "core:goal", "core:indicator"),
        ("hasTarget", "core:goal", "core:target"),
        ("hasTarget", "core:indicator", "core:target"),
        ("ownedBy", "core:goal", "Subject"),
        ("hasPart", "core:WorkItem", "core:WorkItem"),
    ):
        assert required in core_triples, f"missing core relation without dev pack: {required}"

    # All 5 Spine Bridges pass relation_guards with ACCEPT (0 undeclared_relation_pair warnings)
    _load_registry()
    bridge_checks = [
        # Bridge 1 — Goals cascade
        ("hasPart", "core:goal", "core:goal"),
        ("addresses", "core:goal", "core:goal"),
        ("addresses", "core:strategy", "core:goal"),
        ("addresses", "core:plan", "core:strategy"),
        ("produces", "core:goal", "core:outcome"),
        ("measuredBy", "core:goal", "core:indicator"),
        ("hasTarget", "core:goal", "core:target"),
        # Bridge 2 — Marketing <-> Product Strategy & Goals
        ("addresses", "marketing:campaign", "product-strategy:product"),
        ("addresses", "marketing:campaign", "core:goal"),
        ("serves", "marketing:channel", "product-strategy:customerSegment"),
        ("addresses", "marketing:keyword", "product-strategy:customerSegment"),
        ("authoredBy", "marketing:competitorContent", "product-strategy:competitor"),
        # Bridge 3 — Product Strategy Spine
        ("hasPart", "product-strategy:market", "product-strategy:customerSegment"),
        ("hasPart", "product-strategy:customerSegment", "product-strategy:customer"),
        ("related", "product-strategy:customerSegment", "product-strategy:customerProblem"),
        ("hasPart", "product-strategy:jobToBeDone", "product-strategy:useCase"),
        ("serves", "product-strategy:feature", "product-strategy:userJourney"),
        ("hasPart", "product-strategy:userJourney", "core:workflow"),
        ("realises", "product-strategy:feature", "product-strategy:requirement"),
        ("addresses", "product-strategy:product", "core:goal"),
        # Bridge 4 — Architecture Spine
        ("hasPart", "product-strategy:component", "product-strategy:component"),
        ("serves", "product-strategy:interface", "product-strategy:component"),
        ("dependsOn", "dev:software", "dev:infrastructure"),
        ("realises", "dev:code", "product-strategy:component"),
        ("serves", "product-strategy:component", "product-strategy:feature"),
        # Bridge 5 — Work nesting & Feature <-> Epic/WorkItem
        ("hasPart", "core:WorkItem", "core:WorkItem"),
        ("hasPart", "dev:epic", "dev:epic"),
        ("addresses", "dev:epic", "product-strategy:feature"),
        ("addresses", "dev:issue", "product-strategy:requirement"),
        ("hasPart", "pm:card", "pm:card"),
        ("hasPart", "venture:fundingAgreement", "venture:tranche"),
    ]
    for pred, fk, tk in bridge_checks:
        verdict = relation_pair_verdict(
            pred,
            fk,
            tk,
            from_label="Object",
            to_label="Object",
        )
        assert verdict.outcome == ACCEPT, (
            f"bridge relation {fk} --{pred}--> {tk} got {verdict.outcome!r}: {verdict.payload}"
        )

    # Zero dangling spine island kinds in the committed census
    census = json.loads((REPO / "docs" / "evidence" / "11083" / "pack-relation-census.json").read_text())
    dangling_kinds = {f"{d['namespace']}:{d['kind']}" for d in census["dangling"]}
    for island in (
        "product-strategy:market",
        "product-strategy:customer",
        "product-strategy:competitor",
        "product-strategy:jobToBeDone",
        "product-strategy:valueProposition",
        "product-strategy:userJourney",
        "core:workflow",
        "dev:software",
        "dev:infrastructure",
    ):
        assert island not in dangling_kinds, f"spine island kind still dangling: {island}"


def test_extractor_master_list_and_sense_making_altitude_consumers():
    master = build_master_list()
    assert "kind_altitudes" in master
    assert "altitude_groups" in master
    groups = master["altitude_groups"]
    assert "core:goal" in groups["spine"]
    assert "product-strategy:feature" in groups["spine"]
    assert "dev:epic" in groups["execution"]
    assert "dev:issue" in groups["ops"]

    # Rendered master list surfaces ALTITUDE TIERS in verbose and core-only modes
    rendered_verbose = _render_master(master, core_only=False)
    assert "ALTITUDE TIERS" in rendered_verbose
    assert "BUSINESS SPINE" in rendered_verbose
    assert "DAILY OPS" in rendered_verbose
    rendered_core = _render_master(master, core_only=True)
    assert "ALTITUDE TIERS" in rendered_core

    # S2 & S4 prompt templates enforce altitude discipline
    assert "ALTITUDE DISCIPLINE" in S2_TMPL
    assert "ALTITUDE DISCIPLINE" in S4_TMPL

    # sense_making altitude helper & filter seam
    assert resolve_kind_altitude("product-strategy:feature") == "spine"
    assert resolve_kind_altitude("dev:epic") == "execution"
    assert resolve_kind_altitude("dev:pullRequest") == "ops"

    sample = [
        {"id": "1", "layer": "Object", "kind": "core:goal", "name": "ARR goal"},
        {"id": "2", "layer": "Object", "kind": "dev:epic", "name": "Onboarding epic"},
        {"id": "3", "layer": "Object", "kind": "dev:pullRequest", "name": "Fix flaky CI"},
        {"id": "4", "layer": "Object", "kind": "core:other", "name": "Misc"},
    ]
    spine_only = filter_entities_by_altitude(sample, "spine")
    assert [e["id"] for e in spine_only] == ["1"]
    assert spine_only[0]["altitude"] == "spine"

    stratified = stratify_by_altitude(sample)
    assert [e["id"] for e in stratified["spine"]] == ["1"]
    assert [e["id"] for e in stratified["execution"]] == ["2"]
    assert [e["id"] for e in stratified["ops"]] == ["3"]
    assert [e["id"] for e in stratified["unclassified"]] == ["4"]

    with pytest.raises(ValueError):
        filter_entities_by_altitude(sample, "bogus")


def test_operating_model_eval_tier0_reflects_six_bridges_cleanly(sdk_factory):
    eval_dir = REPO / "evals" / "operating-model"
    g_spec = importlib.util.spec_from_file_location("om_grader_16667", eval_dir / "grader.py")
    r_spec = importlib.util.spec_from_file_location("om_run_16667", eval_dir / "run_eval.py")
    assert g_spec and g_spec.loader and r_spec and r_spec.loader
    grader = importlib.util.module_from_spec(g_spec)
    g_spec.loader.exec_module(grader)
    run_eval = importlib.util.module_from_spec(r_spec)
    r_spec.loader.exec_module(run_eval)

    spec = grader.load_spec()
    positive_script = json.loads((eval_dir / "fixtures" / "scripted_positive.json").read_text())
    sdk = sdk_factory()
    try:
        run_eval.seed_scripted(sdk, positive_script)
        result = grader.grade_positive(sdk, spec, mcp_observations=[])
    finally:
        sdk.close()

    assert result["scores"]["coverage"] == 1.0
    assert result["scores"]["noise_purity"] == 1.0
    assert result["scores"]["kind_compliance"] == 1.0
    assert result["scores"]["declared_relations"] == 1.0
    assert result["scores"]["query_walkability"] == 1.0
    assert result["details"]["undeclared_edges"] == []
    bridge_names = {b["bridge"] for b in result["details"]["bridges"]}
    assert bridge_names == {
        "Goals",
        "Product",
        "Marketing",
        "Architecture",
        "Work nesting",
        "Governance & Strategy",
    }
    assert all(b["passed"] for b in result["details"]["bridges"])
