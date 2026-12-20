"""Tests for pack loading, kind expansion, and relation declarations.

Also covers manifest v3 (epic #909, research-r6 §3): kindDefs, chains,
relations[].extractable, extraction config, per-pack load isolation, and
the core-entity expansion fix (§6.2a).
"""
from __future__ import annotations  # noqa: I001

import os
import shutil
import sys
import tempfile
from pathlib import Path
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001
from tortoise.pack_registry import (
    CANONICAL_EVENT_KINDS,
    CANONICAL_OBJECT_KINDS,
    CORE_ADDITIONAL_OBJECT_KINDS,
    CORE_KINDS,
    PackManifest,
    PackRegistry,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_PACKS_DIR = REPO_ROOT / "packs"


# ── Manifest v3 fixtures (research-r6 §3/§4, epic #909) ───────────────────

V3_DEV = {
    "namespace": "dev", "name": "Development",
    "ontology": {
        "extends": "core",
        "objectKinds": ["issue", "code"],
        # #7848: must NOT be `requirement` — the owner ruling makes it an Object
        # kind declared once, by product-strategy.
        "pointKinds": ["debtItem"],
        "documentKinds": ["architectureDoc"],
    },
}

V3_PS = {
    "namespace": "product-strategy", "name": "Product Strategy",
    "version": "0.2.0", "tier": "free",
    "ontology": {
        "extends": "core",
        "objectKinds": ["product", "feature", "customerSegment", "market",
                         "requirement", "architecture"],
        "subclassOf": {"feature": "WorkItem", "requirement": "WorkItem",
                        "architecture": "Document"},
        "pointKinds": ["jobToBeDone", "useCase", "userJourney", "valueProposition"],
        "eventKinds": ["release"],
        "documentKinds": ["competitiveAnalysis", "marketResearch"],
        "kindDefs": {
            "product": {"description": "A marketable offering",
                         "nearMisses": ["feature"]},
            "market": {"description": "The competitive arena",
                        "storeAs": "tag"},  # explicit override of entity inference
            "useCase": {
                "description": "A concrete scenario in which a user achieves a goal",
                "synonyms": ["use case"],
                "examples": ["As a PM I can see the roadmap so I can plan releases"],
                "nearMisses": ["userJourney", "jobToBeDone", "requirement"],
                "enforcement": "retry",
            },
            "userJourney": {"nearMisses": ["useCase", "workflow"],
                             "enforcement": "retry"},
            "workflow": {"description": "core kind; chain step 4"},
            "architecture": {"description": "The design decisions for a solution",
                              "nearMisses": ["dev:architectureDoc"]},
            "valueProposition": {"extractable": False, "storeAs": "claim"},
        },
        "chains": [
            {"id": "productDelivery", "name": "Product Delivery Chain",
             "description": "How product strategy flows into shipped architecture",
             "steps": ["useCase", "feature", "userJourney", "workflow",
                        "requirement", "architecture"],
             "enforcement": "warn"},
            {"id": "crossPackChain", "steps": ["product", "dev:issue"]},
        ],
        "relations": [
            {"predicate": "addresses", "mechanism": "IMPL",
             "fromKind": "product-strategy:useCase",
             "toKind": "product-strategy:feature",
             "extractable": True},
            {"predicate": "contains", "mechanism": "IMPL",
             "fromKind": "product-strategy:product",
             "toKind": "product-strategy:feature"},
        ],
    },
    "extraction": {
        "active": True,
        "sourceTypes": ["conversation", "document"],
        "enforcement": {
            "default": "warn",
            "kinds": {"userJourney": "block", "jobToBeDone": "block"},
            "relations": {"contains": "block"},
            "chains": {"crossPackChain": "retry", "productDelivery": "retry"},
        },
    },
}


def _write_pack(d: str, ns: str, data: dict) -> None:
    os.makedirs(f"{d}/{ns}", exist_ok=True)
    with open(f"{d}/{ns}/manifest.yaml", "w") as f:
        yaml.dump(data, f)


@pytest.fixture
def v3_registry():
    """Temp registry: a v3 product-strategy pack + a v2 dev pack."""
    d = tempfile.mkdtemp(prefix="pack_v3_test_")
    _write_pack(d, "dev", V3_DEV)
    _write_pack(d, "product-strategy", V3_PS)
    registry = PackRegistry(d)
    registry.load_all()
    yield registry
    # #4096: reclaim this fixture's temp pack tree on teardown.
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def registry():
    """Create a temporary pack directory with all 4 packs loaded."""
    d = tempfile.mkdtemp(prefix="pack_test_")
    packs = {
        "dev": {
            "namespace": "dev", "name": "Development",
            "ontology": {
                "extends": "core",
                "objectKinds": ["epic", "issue", "code"],
                "subclassOf": {"epic": "Project", "issue": "WorkItem"},
                "equivalentTo": {"issue": ["pm:issue"]},
            }
        },
        "pm": {
            "namespace": "pm", "name": "Project Management",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue", "sprint"],
                "subclassOf": {"issue": "WorkItem"},
                "equivalentTo": {"issue": ["dev:issue"]},
            }
        },
        "product-strategy": {
            "namespace": "product-strategy", "name": "Product Strategy",
            "ontology": {
                "extends": "core",
                "objectKinds": ["product", "feature"],
                "subclassOf": {"feature": "WorkItem"},
            }
        },
    }
    for ns, data in packs.items():
        os.makedirs(f"{d}/{ns}", exist_ok=True)
        with open(f"{d}/{ns}/manifest.yaml", "w") as f:
            yaml.dump(data, f)
    registry = PackRegistry(d)
    registry.load_all()
    yield registry
    # #4096: reclaim this fixture's temp pack tree on teardown.
    shutil.rmtree(d, ignore_errors=True)


class TestPackLoading:
    def test_all_packs_loaded(self, registry):
        packs = registry.list_packs()
        assert len(packs) == 3

    def test_no_errors(self, registry):
        assert not registry.errors


class TestKindExpansion:
    def test_workitem_expands_to_subclasses(self, registry):
        expanded = registry.expand_kind("WorkItem")
        assert "WorkItem" in expanded
        assert "dev:issue" in expanded
        assert "pm:issue" in expanded
        assert "product-strategy:feature" not in expanded

    def test_project_expands_to_epic(self, registry):
        expanded = registry.expand_kind("Project")
        assert "Project" in expanded
        assert "dev:epic" in expanded

    def test_equivalence_bidirectional(self, registry):
        dev_expanded = registry.expand_kind("dev:issue")
        pm_expanded = registry.expand_kind("pm:issue")
        assert "pm:issue" in dev_expanded
        assert "dev:issue" in pm_expanded

    def test_unknown_kind_returns_self(self, registry):
        assert registry.expand_kind("nonexistent") == ["nonexistent"]

    def test_leaf_kind_only_self(self, registry):
        # Phase 3 (#15783 Ruling 5): dev:code lives under core:Object in core:objectTypes
        # (does not pull siblings like dev:bug or intermediate types like Problem).
        expanded = registry.expand_kind("dev:code")
        assert set(expanded) == {"dev:code", "Object", "core:Object"}

    # ── #6146: expansion is ADDITIVE, never a replacement ────────────────

    def test_expansion_always_contains_its_own_argument(self, registry):
        """`kind in expand_kind(kind)` for every kind the registry knows.

        The failure this prevents, observed 2026-09-28: `query(kind="issue")`
        returned [] while 23 live points carried the bare `issue` kind, because
        the bare form was replaced by `['dev:issue','pm:issue']` and the read
        path builds `n.pointKind IN [...]` from this list. A wrong-empty is
        indistinguishable from a true-empty to the caller.

        The universe is DERIVED from the registry (every declared kind, both
        namespaced and bare) so this cannot pass by my having guessed the right
        names.
        """
        namespaced = {k for ks in registry.list_all_kinds().values() for k in ks}
        bare = {k.split(":", 1)[1] for k in namespaced if ":" in k}
        universe = namespaced | bare
        # `dev:issue`/`pm:issue` and the bare `issue` are all in here; assert the
        # universe is real so a broken derivation cannot pass by being empty.
        assert {"issue", "dev:issue", "pm:issue"} <= universe, sorted(universe)
        for kind in sorted(universe):
            assert kind in registry.expand_kind(kind), kind


class TestSubclassValidation:
    def test_valid_subclass(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["epic"],
                "subclassOf": {"epic": "Project"},
            }
        })
        assert not errors

    def test_subclass_not_in_kinds(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["epic"],
                "subclassOf": {"issue": "WorkItem"},  # issue not declared
            }
        })
        assert errors

    def test_subclass_bad_parent(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["epic"],
                "subclassOf": {"epic": "Nonexistent"},
            }
        })
        assert errors

    def test_subclass_commitment_state_parents_accepted(self, tmp_path):
        """#2727: ONTOLOGY §5 commitment-state kinds are valid subclass parents.

        These are the lowercase half of the core object vocabulary, so the
        PascalCase heuristic must not reject them (venture pack: tranche →
        target).
        """
        for parent in ("strategy", "plan", "goal", "target"):
            registry = PackRegistry(tmp_path)
            errors = registry._validate({
                "namespace": "venture", "name": "Venture",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["tranche"],
                    "subclassOf": {"tranche": parent},
                },
            })
            assert not errors, (parent, errors)

    def test_subclass_tag_parent_accepted(self, tmp_path):
        """#2727: `tag` is a §5 core object kind (was the other silent omission)."""
        registry = PackRegistry(tmp_path)
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["label"],
                "subclassOf": {"label": "tag"},
            },
        })
        assert not errors

    def test_subclass_lowercase_non_canonical_still_rejected(self, tmp_path):
        """#2727 scoping guard: the PascalCase relaxation covers ONLY canonical
        object kinds — a camelCase typo still fails shape validation."""
        registry = PackRegistry(tmp_path)
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["epic"],
                "subclassOf": {"epic": "workItem"},
            },
        })
        assert any("must be PascalCase" in e for e in errors)

    def test_subclass_parent_non_string_is_a_shape_error(self, tmp_path):
        """A malformed manifest value (list/int) must land on the shape-error
        path, not raise TypeError out of ``_validate`` (which load_all records as
        an opaque dropped-pack error)."""
        registry = PackRegistry(tmp_path)
        for bad in (["target"], 5):
            errors = registry._validate({
                "namespace": "dev", "name": "Dev",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["epic"],
                    "subclassOf": {"epic": bad},
                },
            })
            assert any("must be PascalCase" in e for e in errors), bad


class TestEquivalenceValidation:
    def test_valid_equivalence(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue"],
                "equivalentTo": {"issue": ["pm:issue"]},
            }
        })
        assert not errors

    def test_equivalence_no_colon(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue"],
                "equivalentTo": {"issue": ["notask"]},  # no colon
            }
        })
        assert errors

    def test_equivalence_not_in_kinds(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["epic"],
                "equivalentTo": {"issue": ["pm:issue"]},  # issue not declared
            }
        })
        assert errors


# ── Manifest v3: kindDefs validation (research-r6 §3.1/§3.5) ──────────────

class TestV3KindDefsValidation:
    """kindDefs: keys ⊆ declared kinds ∪ core kinds; strict on value keys."""

    def _base(self):
        return {
            "namespace": "ps", "name": "PS",
            "ontology": {
                "extends": "core",
                "objectKinds": ["product", "feature"],
                "pointKinds": ["useCase"],
            },
        }

    def test_kinddefs_all_allowed_keys_valid(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["kindDefs"] = {
            "useCase": {
                "description": "d", "synonyms": ["u"], "examples": ["e"],
                "nearMisses": ["feature"], "extractable": True,
                "storeAs": "claim", "enforcement": "retry",
            },
        }
        assert not registry._validate(raw)

    def test_kinddef_key_not_declared(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["kindDefs"] = {"notAKind": {"description": "d"}}
        errors = registry._validate(raw)
        assert any("not declared" in e and "notAKind" in e for e in errors)

    def test_kinddef_core_kind_allowed(self):
        """Core kinds (e.g. workflow) may be documented in kindDefs (§4)."""
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["kindDefs"] = {
            "workflow": {"description": "core kind referenced by a chain"},
        }
        assert not registry._validate(raw)

    def test_kinddef_unknown_value_key(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["kindDefs"] = {"useCase": {"color": "blue"}}
        errors = registry._validate(raw)
        assert any("unknown key" in e and "color" in e for e in errors)

    def test_kinddef_bad_store_as(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["kindDefs"] = {"useCase": {"storeAs": "thing"}}
        errors = registry._validate(raw)
        assert any("storeAs" in e and "claim" in e for e in errors)

    def test_kinddef_bad_enforcement(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["kindDefs"] = {"useCase": {"enforcement": "hard"}}
        errors = registry._validate(raw)
        assert any("enforcement" in e and "warn" in e for e in errors)

    def test_kinddef_synonyms_must_be_list(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["kindDefs"] = {"useCase": {"synonyms": "use case"}}
        errors = registry._validate(raw)
        assert any("synonyms" in e for e in errors)

    def test_kinddef_nearmisses_must_be_strings(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["kindDefs"] = {"useCase": {"nearMisses": [1, 2]}}
        errors = registry._validate(raw)
        assert any("nearMisses" in e for e in errors)

    def test_kinddef_extractable_must_be_bool(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["kindDefs"] = {"useCase": {"extractable": "yes"}}
        errors = registry._validate(raw)
        assert any("extractable" in e for e in errors)

    def test_kinddefs_must_be_map(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["kindDefs"] = ["useCase"]
        errors = registry._validate(raw)
        assert any("kindDefs" in e for e in errors)


# ── Manifest v3: kindDefs semantics — storeAs/extractable/enforcement ─────

class TestV3KindDefsSemantics:
    """Read-side helpers: store_as, is_extractable, enforcement resolution."""

    def test_store_as_inference_point_claim(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        assert pack.store_as("jobToBeDone") == "claim"

    def test_store_as_inference_object_entity(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        assert pack.store_as("feature") == "entity"

    def test_store_as_inference_event(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        assert pack.store_as("release") == "event"

    def test_store_as_decision_point_kind(self):
        """decision/vision/strategy/plan/goal/target/humanApproval → decision."""
        for kind in ("decision", "strategy", "plan", "goal"):
            pack = PackManifest(
                namespace="t", name="T", version="1", tier="free",
                description="", path=Path("."),
                point_kinds=[kind],
            )
            assert pack.store_as(kind) == "decision"

    def test_store_as_explicit_override_wins(self, v3_registry):
        """objectKind 'market' — inferred entity, explicitly declared tag."""
        pack = v3_registry.get_pack("product-strategy")
        assert pack.store_as("market") == "tag"

    def test_is_extractable_default_true(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        assert pack.is_extractable("feature")  # kindDefs entry, no extractable key
        assert pack.is_extractable("customerSegment")  # no kindDefs entry at all

    def test_kinddef_extractable_false(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        assert not pack.is_extractable("valueProposition")

    def test_relation_extractable_default_false(self, v3_registry):
        """R6 §3.3: relations are non-extractable unless a pack opts in."""
        pack = v3_registry.get_pack("product-strategy")
        contains = [r for r in pack.relations if r["predicate"] == "contains"][0]  # noqa: RUF015
        assert not pack.relation_is_extractable(contains)

    def test_relation_extractable_true(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        addresses = [r for r in pack.relations if r["predicate"] == "addresses"][0]  # noqa: RUF015
        assert pack.relation_is_extractable(addresses)

    def test_enforcement_kinddef_wins_over_extraction_kinds(self, v3_registry):
        """Resolution: kindDefs[].enforcement → extraction.enforcement.kinds."""
        pack = v3_registry.get_pack("product-strategy")
        # userJourney: kindDefs retry; extraction.enforcement.kinds block
        assert pack.enforcement_for("userJourney") == "retry"

    def test_enforcement_extraction_kinds(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        # jobToBeDone: no kindDefs enforcement; extraction.kinds block
        assert pack.enforcement_for("jobToBeDone") == "block"

    def test_enforcement_default_warn(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        assert pack.enforcement_for("product") == "warn"

    def test_enforcement_kinddef_only(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        assert pack.enforcement_for("useCase") == "retry"

    def test_enforcement_for_relation(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        assert pack.enforcement_for_relation("contains") == "block"
        assert pack.enforcement_for_relation("addresses") == "warn"

    def test_enforcement_for_chain_own_field_wins(self, v3_registry):
        """chain.enforcement beats extraction.enforcement.chains (R6 §3.2/§3.4)."""
        pack = v3_registry.get_pack("product-strategy")
        # productDelivery: chain enforcement warn; extraction.chains retry
        assert pack.enforcement_for_chain("productDelivery") == "warn"

    def test_enforcement_for_chain_extraction_cfg(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        # crossPackChain: no chain enforcement; extraction.chains retry
        assert pack.enforcement_for_chain("crossPackChain") == "retry"

    def test_enforcement_for_chain_default(self, v3_registry):
        pack = v3_registry.get_pack("product-strategy")
        assert pack.enforcement_for_chain("nope") == "warn"

    def test_activation_source_types(self, v3_registry):
        """§3.4: active ∧ (sourceTypes empty or contains source_type)."""
        pack = v3_registry.get_pack("product-strategy")
        assert pack.is_active_for("conversation")
        assert pack.is_active_for("document")
        assert not pack.is_active_for("github_issue")

    def test_activation_empty_source_types_means_all(self):
        pack = PackManifest(
            namespace="t", name="T", version="1", tier="free",
            description="", path=Path("."),
            extraction={"active": True, "sourceTypes": [],
                        "enforcement": {"default": "warn", "kinds": {},
                                         "relations": {}, "chains": {}}},
        )
        assert pack.is_active_for("github_issue")
        assert pack.is_active_for("anything")

    def test_activation_inactive_pack(self):
        pack = PackManifest(
            namespace="t", name="T", version="1", tier="free",
            description="", path=Path("."),
            extraction={"active": False, "sourceTypes": [],
                        "enforcement": {"default": "warn", "kinds": {},
                                         "relations": {}, "chains": {}}},
        )
        assert not pack.is_active_for("conversation")


# ── Manifest v3: chains validation (research-r6 §3.2/§3.5) ────────────────

class TestV3ChainsValidation:
    """chains: id/steps required, unique ids, enforcement ∈ {warn, retry, block}."""

    def _base(self):
        return {
            "namespace": "ps", "name": "PS",
            "ontology": {
                "extends": "core",
                "objectKinds": ["feature"],
                "pointKinds": ["useCase"],
            },
        }

    def test_chain_valid(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["chains"] = [{
            "id": "c1", "name": "C", "description": "d",
            "steps": ["useCase", "feature"], "enforcement": "retry",
        }]
        assert not registry._validate(raw)

    def test_chain_missing_id(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["chains"] = [{"steps": ["useCase"]}]
        errors = registry._validate(raw)
        assert any("missing required 'id'" in e for e in errors)

    def test_chain_duplicate_id(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["chains"] = [
            {"id": "c1", "steps": ["useCase"]},
            {"id": "c1", "steps": ["feature"]},
        ]
        errors = registry._validate(raw)
        assert any("duplicate id 'c1'" in e for e in errors)

    def test_chain_missing_steps(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["chains"] = [{"id": "c1"}]
        errors = registry._validate(raw)
        assert any("'steps' must be a non-empty list" in e for e in errors)

    def test_chain_empty_steps(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["chains"] = [{"id": "c1", "steps": []}]
        errors = registry._validate(raw)
        assert any("'steps' must be a non-empty list" in e for e in errors)

    def test_chain_bad_enforcement(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["chains"] = [{
            "id": "c1", "steps": ["useCase"], "enforcement": "hard",
        }]
        errors = registry._validate(raw)
        assert any("enforcement" in e and "warn" in e for e in errors)

    def test_chain_steps_not_strings(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["chains"] = [{"id": "c1", "steps": [1, 2]}]
        errors = registry._validate(raw)
        assert any("'steps' must be a non-empty list" in e for e in errors)

    def test_chain_edges_must_be_declared(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["relations"] = [{
            "predicate": "contains", "mechanism": "IMPL",
            "fromKind": "ps:feature", "toKind": "ps:feature",
        }]
        raw["ontology"]["chains"] = [{
            "id": "c1", "steps": ["useCase", "feature"],
            "edges": ["notAPredicate"],
        }]
        errors = registry._validate(raw)
        assert any("edge 'notAPredicate' is not a declared relation predicate" in e
                   for e in errors)

    def test_chain_edges_core_predicate_allowed(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["chains"] = [{
            "id": "c1", "steps": ["useCase", "feature"], "edges": ["IMPL"],
        }]
        assert not registry._validate(raw)

    def test_chains_must_be_list(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["ontology"]["chains"] = {"id": "c1", "steps": ["useCase"]}
        errors = registry._validate(raw)
        assert any("chains must be a list" in e for e in errors)


# ── Manifest v3: post-load cross-pack resolution (nearMisses, chain steps) ─

class TestV3CrossPackResolution:
    """nearMisses + chain steps resolve post-load (R6 §3.5, W-5 failure b)."""

    def test_v3_fixture_loads_clean(self, v3_registry):
        assert not v3_registry.errors
        assert set(v3_registry.packs) == {"dev", "product-strategy"}

    def test_nearmiss_cross_pack_resolves(self, v3_registry):
        """architecture nearMisses dev:architectureDoc — cross-pack target."""
        assert not v3_registry.errors

    def test_chain_step_core_bare_resolves(self, v3_registry):
        """'workflow' resolves to the core kind (bare)."""
        assert not v3_registry.errors

    def test_chain_step_cross_pack_resolves(self, v3_registry):
        """crossPackChain step 'dev:issue' resolves cross-pack."""
        assert not v3_registry.errors

    def test_nearmiss_unknown_target(self):
        d = tempfile.mkdtemp(prefix="pack_v3_bad_")
        _write_pack(d, "ps", {
            "namespace": "ps", "name": "PS",
            "ontology": {
                "extends": "core",
                "objectKinds": ["product"],
                "kindDefs": {"product": {"nearMisses": ["ghostKind"]}},
            },
        })
        registry = PackRegistry(d)
        registry.load_all()
        assert "ps" in registry.errors
        assert any("nearMisses" in e and "ghostKind" in e for e in registry.errors["ps"])

    def test_chain_step_unknown_target(self):
        d = tempfile.mkdtemp(prefix="pack_v3_bad_")
        _write_pack(d, "ps", {
            "namespace": "ps", "name": "PS",
            "ontology": {
                "extends": "core",
                "objectKinds": ["product"],
                "chains": [{"id": "c1", "steps": ["product", "ghostKind"]}],
            },
        })
        registry = PackRegistry(d)
        registry.load_all()
        assert "ps" in registry.errors
        assert any("step 'ghostKind'" in e and "does not resolve" in e
                   for e in registry.errors["ps"])

    def test_chain_step_ambiguous_bare_kind(self):
        """Bare step declared by two packs → ambiguous (W-5 failure b)."""
        d = tempfile.mkdtemp(prefix="pack_v3_ambig_")
        for ns in ("alpha", "beta"):
            _write_pack(d, ns, {
                "namespace": ns, "name": ns,
                "ontology": {"extends": "core", "objectKinds": ["widget"]},
            })
        _write_pack(d, "gamma", {
            "namespace": "gamma", "name": "Gamma",
            "ontology": {
                "extends": "core",
                "objectKinds": ["gadget"],
                "chains": [{"id": "c1", "steps": ["gadget", "widget"]}],
            },
        })
        registry = PackRegistry(d)
        registry.load_all()
        assert "gamma" in registry.errors
        assert any("step 'widget'" in e and "ambiguous" in e
                   for e in registry.errors["gamma"])

    def test_chain_step_single_namespace_bare_ok(self):
        """Bare step declared by exactly one other pack resolves."""
        d = tempfile.mkdtemp(prefix="pack_v3_single_")
        _write_pack(d, "alpha", {
            "namespace": "alpha", "name": "Alpha",
            "ontology": {"extends": "core", "objectKinds": ["widget"]},
        })
        _write_pack(d, "beta", {
            "namespace": "beta", "name": "Beta",
            "ontology": {
                "extends": "core",
                "objectKinds": ["gadget"],
                "chains": [{"id": "c1", "steps": ["gadget", "widget"]}],
            },
        })
        registry = PackRegistry(d)
        registry.load_all()
        assert not registry.errors

    def test_nearmiss_ambiguous_bare_kind(self):
        d = tempfile.mkdtemp(prefix="pack_v3_nm_ambig_")
        for ns in ("alpha", "beta"):
            _write_pack(d, ns, {
                "namespace": ns, "name": ns,
                "ontology": {"extends": "core", "objectKinds": ["widget"]},
            })
        _write_pack(d, "gamma", {
            "namespace": "gamma", "name": "Gamma",
            "ontology": {
                "extends": "core",
                "objectKinds": ["gadget"],
                "kindDefs": {"gadget": {"nearMisses": ["widget"]}},
            },
        })
        registry = PackRegistry(d)
        registry.load_all()
        assert "gamma" in registry.errors
        assert any("nearMisses" in e and "ambiguous" in e
                   for e in registry.errors["gamma"])


# ── Manifest v3: relations[].extractable ──────────────────────────────────

class TestV3RelationExtractableFlag:
    def test_extractable_must_be_bool(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue", "code"],
                "relations": [{
                    "predicate": "addresses", "mechanism": "IMPL",
                    "fromKind": "dev:issue", "toKind": "dev:code",
                    "extractable": "yes",
                }],
            },
        })
        assert any("extractable" in e and "boolean" in e for e in errors)

    def test_list_relations_includes_extractable(self, v3_registry):
        relations = v3_registry.list_relations()
        by_pred = {r["predicate"]: r for r in relations}
        assert by_pred["addresses"]["extractable"] is True
        assert by_pred["contains"]["extractable"] is False


# ── Manifest v3: extraction config validation (research-r6 §3.4/§3.5) ─────

class TestV3ExtractionValidation:
    def _base(self):
        return {
            "namespace": "ps", "name": "PS",
            "ontology": {
                "extends": "core",
                "objectKinds": ["product"],
                "pointKinds": ["useCase"],
                "chains": [{"id": "c1", "steps": ["useCase"]}],
            },
        }

    def test_extraction_valid(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = {
            "active": True,
            "sourceTypes": ["conversation", "document"],
            "enforcement": {
                "default": "warn",
                "kinds": {"useCase": "retry"},
                "relations": {"IMPL": "block"},
                "chains": {"c1": "warn"},
            },
        }
        assert not registry._validate(raw)

    def test_extraction_not_map(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = "yes"
        errors = registry._validate(raw)
        assert any("extraction must be a map" in e for e in errors)

    def test_active_must_be_bool(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = {"active": "yes"}
        errors = registry._validate(raw)
        assert any("extraction.active must be a boolean" in e for e in errors)

    def test_unknown_source_type_rejected(self):
        """Typo protection: unknown source type → error."""
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = {"sourceTypes": ["conversatio"]}
        errors = registry._validate(raw)
        assert any("not a known source type" in e and "conversatio" in e
                   for e in errors)

    def test_escape_hatch_source_type_allowed(self):
        """Escape-hatch list admits future connector source kinds (§3.5)."""
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = {"sourceTypes": ["email"]}
        assert not registry._validate(raw)

    def test_meeting_capture_source_types_accepted(self, tmp_path):
        """#2726: registered meeting-capture kinds are valid pack sourceTypes."""
        registry = PackRegistry(tmp_path)
        raw = self._base()
        raw["extraction"] = {
            "sourceTypes": ["meeting_transcript", "meeting_minutes"],
        }
        assert not registry._validate(raw)

    def test_registered_source_kinds_accepted(self, tmp_path):
        """#2726 drift class: every registered source kind is a pack sourceType.

        Before the registry union these kinds (github_pr, linear_cycle,
        meeting_transcript, meeting_minutes, agentSession, meeting_summary)
        were valid in create_source/commit_schema but rejected here. Every kind
        listed now comes from ``SOURCE_KIND_DEFAULTS`` — no hardcoded literals —
        so membership cannot depend on ``file_indexer``'s import order (the
        subprocess test below proves that independence).
        """
        registry = PackRegistry(tmp_path)
        for kind in ("github_pr", "linear_cycle", "meeting_transcript",
                     "meeting_minutes", "agentSession", "meeting_summary"):
            raw = self._base()
            raw["extraction"] = {"sourceTypes": [kind]}
            assert not registry._validate(raw), kind

    def test_agent_session_valid_without_file_indexer_import(self, tmp_path):
        """#2726 × #909 §4.3 #6: the operational-capture kinds must validate in a
        FRESH interpreter. Their registrations used to live in file_indexer's
        import-time block, so a same-process assertion here would pass vacuously
        once any test imported file_indexer. Run the check in a subprocess that
        never imports file_indexer.
        """
        import subprocess

        code = "\n".join([
            "import sys",
            "import tortoise.pack_registry as pr",
            "assert 'tortoise.file_indexer' not in sys.modules",
            "for kind in ('agentSession', 'meeting_summary',",
            "             'meeting_transcript', 'meeting_minutes'):",
            "    assert kind in pr.registered_source_types(), kind",
            "    raw = {",
            "        'namespace': 'ps', 'name': 'PS',",
            "        'ontology': {'extends': 'core', 'objectKinds': ['product']},",
            "        'extraction': {'sourceTypes': [kind]},",
            "    }",
            "    assert not pr.PackRegistry(sys.argv[1])._validate(raw), kind",
            "print('OK')",
        ])
        proc = subprocess.run(
            [sys.executable, "-c", code, str(tmp_path)],
            capture_output=True, text=True, cwd=str(REPO_ROOT), check=False,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        assert "OK" in proc.stdout

    def test_unregistered_source_type_still_rejected(self, tmp_path):
        """#2726 scoping guard: the union does not disable typo protection."""
        registry = PackRegistry(tmp_path)
        raw = self._base()
        raw["extraction"] = {"sourceTypes": ["meeting_transcripts"]}
        errors = registry._validate(raw)
        assert any("not a known source type" in e and "meeting_transcripts" in e
                   for e in errors)

    def test_runtime_registered_source_type_accepted(self, tmp_path):
        """The registry union is a LIVE view — a kind registered after import
        (e.g. a connector's ``register_source_kind_default`` at load time)
        validates with no pack_registry reload. A snapshot at import would
        reintroduce the same import-order drift #2726 closes."""
        from tortoise.source_credibility import (
            SOURCE_KIND_DEFAULTS,
            register_source_kind_default,
        )

        register_source_kind_default("jira_ticket", None)
        try:
            registry = PackRegistry(tmp_path)
            raw = self._base()
            raw["extraction"] = {"sourceTypes": ["jira_ticket"]}
            assert not registry._validate(raw)
        finally:
            SOURCE_KIND_DEFAULTS.pop("jira_ticket", None)

    def test_source_types_must_be_list(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = {"sourceTypes": "conversation"}
        errors = registry._validate(raw)
        assert any("sourceTypes must be a list" in e for e in errors)

    def test_enforcement_bad_default(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = {"enforcement": {"default": "hard"}}
        errors = registry._validate(raw)
        assert any("enforcement.default" in e for e in errors)

    def test_enforcement_bad_kind_level(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = {"enforcement": {"kinds": {"useCase": "hard"}}}
        errors = registry._validate(raw)
        assert any("enforcement.kinds" in e for e in errors)

    def test_enforcement_unknown_kind_key(self):
        """Typo protection: enforcement.kinds key must be a declared kind."""
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = {"enforcement": {"kinds": {"usecase": "warn"}}}
        errors = registry._validate(raw)
        assert any("enforcement.kinds" in e and "usecase" in e for e in errors)

    def test_enforcement_unknown_chain_key(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = {"enforcement": {"chains": {"c99": "warn"}}}
        errors = registry._validate(raw)
        assert any("enforcement.chains" in e and "c99" in e for e in errors)

    def test_enforcement_unknown_relation_key(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = {"enforcement": {"relations": {"hovers": "warn"}}}
        errors = registry._validate(raw)
        assert any("enforcement.relations" in e and "hovers" in e for e in errors)

    def test_enforcement_unknown_section(self):
        registry = PackRegistry("/tmp/nonexistent")
        raw = self._base()
        raw["extraction"] = {"enforcement": {"points": {"x": "warn"}}}
        errors = registry._validate(raw)
        assert any("unknown key 'points'" in e for e in errors)


# ── Manifest v3: backward compatibility (research-r6 §6.2a) ───────────────

class TestV3BackwardCompatibility:
    """A manifest without the v3 sections behaves exactly as today."""

    def test_v2_manifest_unchanged_semantics(self, tmp_path):
        d = str(tmp_path / "packs")
        _write_pack(d, "legacy", {
            "namespace": "legacy", "name": "Legacy",
            "ontology": {
                "extends": "core",
                "objectKinds": ["widget"],
                "relations": [{
                    "predicate": "contains", "mechanism": "IMPL",
                    "fromKind": "legacy:widget", "toKind": "legacy:widget",
                }],
            },
        })
        registry = PackRegistry(d)
        loaded = registry.load_all()
        assert loaded == 1
        assert not registry.errors
        pack = registry.get_pack("legacy")
        # Extraction defaults: active, all source types, warn enforcement
        assert pack.extraction["active"] is True
        assert pack.extraction["sourceTypes"] == []
        assert pack.enforcement_for("widget") == "warn"
        assert pack.is_active_for("conversation")
        # All kinds extractable, relations non-extractable
        assert pack.is_extractable("widget")
        assert not pack.relation_is_extractable(pack.relations[0])
        # No chains, no kindDefs
        assert pack.chains == []
        assert pack.kind_defs == {}

    def test_current_v2_packs_load_with_zero_errors(self):
        """§6.2a regression: the CURRENT registry packs (v2) load unchanged."""
        registry = PackRegistry(REPO_PACKS_DIR)
        loaded = registry.load_all()
        assert loaded == 9  # dev, marketing, product-strategy, project-management, agent-ops (#1933), venture (#2725), portfolio (#9663), finance + gtm (#16871)
        assert not registry.errors, f"v2 packs must load clean: {registry.errors}"


# ── Core-entity expansion fix (research-r6 §6.2a) ─────────────────────────

class TestCoreEntityExpansionFix:
    """Document/Source/Subject/Point/Event are expansion parents."""

    def test_document_expands_architecture_subclass(self, v3_registry):
        """`architecture: Document` must actually expand (was the §6.2a gap)."""
        expanded = v3_registry.expand_kind("Document")
        assert "Document" in expanded
        assert "product-strategy:architecture" in expanded

    def test_workitem_expansion_still_correct(self, v3_registry):
        expanded = v3_registry.expand_kind("WorkItem")
        assert "WorkItem" in expanded
        assert "dev:issue" in expanded
        assert "product-strategy:feature" not in expanded
        assert "product-strategy:requirement" not in expanded

    def test_expansion_respects_load_isolation(self):
        """Errored packs contribute nothing to the expansion table."""
        d = tempfile.mkdtemp(prefix="pack_v3_iso_exp_")
        _write_pack(d, "good", {
            "namespace": "good", "name": "Good",
            "ontology": {
                "extends": "core",
                "objectKinds": ["thing"],
                "subclassOf": {"thing": "Document"},
            },
        })
        _write_pack(d, "bad", {
            "namespace": "bad", "name": "Bad", "tier": "enterprise",
            "ontology": {"extends": "core", "objectKinds": ["junk"]},
        })
        registry = PackRegistry(d)
        registry.load_all()
        assert "bad" in registry.errors
        assert "bad" not in registry.packs
        assert "good:thing" in registry.expand_kind("Document")


# ── Per-pack load isolation (R-16, plan §W-5) ─────────────────────────────

class TestPerPackLoadIsolation:
    """One broken pack fails that pack only — the registry stays healthy."""

    def test_validation_error_fails_only_that_pack(self):
        d = tempfile.mkdtemp(prefix="pack_v3_iso_")
        _write_pack(d, "good", V3_DEV)
        _write_pack(d, "bad", {
            "namespace": "bad", "name": "Bad", "tier": "enterprise",
            "ontology": {"extends": "core", "objectKinds": ["junk"]},
        })
        registry = PackRegistry(d)
        loaded = registry.load_all()
        assert loaded == 1
        assert "bad" in registry.errors
        assert "bad" not in registry.packs
        # The healthy pack is fully queryable — registry + compile still work
        # (V3_DEV's manifest namespace is "dev")
        assert "dev" in registry.packs
        assert len(registry.list_packs()) == 1
        assert registry.register_kinds()["registered"] == 4  # issue, code, debtItem, architectureDoc
        # In Phase 3 (#15783), declared pack objectKinds anchor to core:Object in SKOS Type Schemes.
        expanded = set(registry.expand_kind("dev:issue"))
        assert {"dev:issue", "Object", "core:Object"} <= expanded
        assert "dev:code" not in expanded

    def test_unresolved_cross_pack_ref_keeps_pack_loaded(self):
        """#2781: a namespaced ref into an ABSENT pack no longer isolates the
        referring pack — the namespace's absence is a missing peer, not a typo,
        and one absent pack must not take its referrers down with it."""
        d = tempfile.mkdtemp(prefix="pack_v3_iso_x_")
        _write_pack(d, "good", V3_DEV)
        _write_pack(d, "broken", {
            "namespace": "broken", "name": "Broken",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue"],
                "relations": [{
                    "predicate": "addresses", "mechanism": "IMPL",
                    "fromKind": "ghost:thing", "toKind": "broken:issue",
                }],
            },
        })
        registry = PackRegistry(d)
        loaded = registry.load_all()
        assert loaded == 2
        assert not registry.errors, registry.errors
        assert "broken" in registry.packs
        assert any("ghost" in e and "not loaded" in e
                   for e in registry.unresolved_refs["broken"])
        # Registry + compile still work for both
        assert len(registry.list_packs()) == 2
        assert "dev:issue" in registry._all_known_kinds()


# ── Worked product-strategy example (research-r6 §4, §6.2a) ───────────────

class TestWorkedExampleV3Fixture:
    """The §4 worked example (trimmed fixture) + the real v2 packs → clean."""

    def test_worked_example_zero_validation_errors(self):
        d = tempfile.mkdtemp(prefix="pack_v3_worked_")
        # Real v2 packs (dev/marketing/project-management) + the v3 fixture as
        # product-strategy — the §6.2a scenario: 4 packs, zero errors.
        fixture = Path(__file__).resolve().parent / "fixtures" / "pack_v3" / "product-strategy.yaml"
        for ns in ("dev", "marketing", "project-management"):
            os.makedirs(f"{d}/{ns}", exist_ok=True)
            shutil.copy(REPO_PACKS_DIR / ns / "manifest.yaml", f"{d}/{ns}/manifest.yaml")
        os.makedirs(f"{d}/product-strategy", exist_ok=True)
        shutil.copy(fixture, f"{d}/product-strategy/manifest.yaml")

        registry = PackRegistry(d)
        loaded = registry.load_all()
        assert loaded == 4
        assert not registry.errors, f"worked example must load clean: {registry.errors}"

        ps = registry.get_pack("product-strategy")
        # Chain parsed and steps resolved (core workflow + the pack's own kinds)
        assert [c["id"] for c in ps.chains] == ["productDelivery"]
        assert ps.chains[0]["steps"] == [
            "useCase", "feature", "userJourney", "workflow",
            "requirement", "architecture",
        ]
        # Core-entity expansion: architecture: Document expands
        assert "product-strategy:architecture" in registry.expand_kind("Document")
        # Enforcement: kindDefs retry for useCase; warn default elsewhere
        assert ps.enforcement_for("useCase") == "retry"
        assert ps.enforcement_for("product") == "warn"
        # Extractable relations: the two chain edges opt in, others don't
        extractable = [r["predicate"] for r in ps.relations
                       if ps.relation_is_extractable(r)]
        assert extractable == ["addresses", "addresses"]
        # Activation: conversation/document activate the pack
        assert ps.is_active_for("conversation")
        assert not ps.is_active_for("github_issue")
        # #7848: `requirement` is declared ONCE, by product-strategy — the
        # fixture's cross-pack `equivalentTo` bridge is gone. The legacy
        # `dev:requirement` spelling still rides the expansion as a READ alias
        # for stored data (LEGACY_KIND_ALIASES); it is not a declared kind.
        #
        # #11000: the bucket is now ALSO widened by the kind's declared
        # `subclassOf: WorkItem` — both spellings of the parent — so this is an
        # additive-content pin, not an exact list (an exact list here re-encodes
        # "the parent is missing" and would have to be re-broken by hand to
        # widen the expansion again).
        #
        # The closure (#11000 R6) adds the parent's ANCESTORS too (`Object`,
        # `core:Object`) and the bare spelling, so the required set is asserted
        # by containment and the bucket is checked to ensure it never copies a
        # sibling kind's bucket (neither `WorkItem` nor `Object` siblings).
        _req = registry.expand_kind("product-strategy:requirement")
        assert set(_req) >= {
            "product-strategy:requirement", "dev:requirement", "requirement",
            "Object", "core:Object",
        }, _req
        _siblings = {
            f"{p.namespace}:{c}" if ":" not in c else c
            for p in registry.packs.values()
            for c, parent in p.kind_subclasses.items()
            if parent in ("Object", "core:Object", "WorkItem", "core:WorkItem")
            and f"{p.namespace}:{c}" != "product-strategy:requirement"
        } | {"WorkItem"}
        assert _siblings, "no sibling kind exists — the guard is vacuous"
        assert not (_siblings & set(_req)), (
            "the expansion copied a sibling/parent bucket instead of keeping "
            f"its own lineage: {sorted(_siblings & set(_req))}")
        assert "dev:requirement" not in registry._all_known_kinds()


# ── Review fixes (PR #978): load_all idempotence + dangling-ref fixpoint ──

def test_load_all_reentry_is_idempotent(tmp_path):
    """A second load_all() on the same registry must not wipe healthy packs
    (review P1: the isolation drop loop used to accumulate stale errors)."""
    from tortoise import pack_registry as pr
    reg = pr.PackRegistry(tmp_path)
    # Two healthy packs + one broken pack.
    for ns in ("alpha", "beta"):
        d = tmp_path / ns
        d.mkdir()
        (d / "manifest.yaml").write_text(
            f"namespace: {ns}\nname: {ns}\nversion: 0.1.0\ntier: free\n"
            "ontology:\n  extends: core\n  objectKinds: [thing]\n")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "manifest.yaml").write_text(
        "namespace: broken\nname: broken\nversion: 0.1.0\ntier: free\n"
        "ontology:\n  extends: core\n  objectKinds: [thing]\n  kindDefs:\n"
        "    thing:\n      storeAs: bogus\n")
    n1 = reg.load_all()
    assert n1 == 2, f"first load: expected 2 healthy, got {n1}"
    assert "alpha" in reg.packs and "beta" in reg.packs
    assert "broken" not in reg.packs and "broken" in reg.errors
    n2 = reg.load_all()
    assert n2 == 2, f"re-entry: expected 2 healthy again, got {n2} (registry wiped?)"
    assert "alpha" in reg.packs and "beta" in reg.packs


def test_dangling_cross_pack_ref_after_drop(tmp_path):
    """#2781 REPLACES the pre-#2781 cascade this test used to pin.

    It asserted the opposite outcome on purpose: `badpack` (namespaced ref to
    the absent `ghost`) was dropped, and `dependent` was then dropped too for
    referencing the dropped pack — a fixpoint that turned ONE absent pack into
    a catalog-wide outage. It is exactly the shape that made dropping `pm`
    remove `product-strategy` and `dev` from the shipped catalog.

    Post-#2781 both packs load: `ghost` is a missing peer, `badpack:gadget`
    therefore resolves, and nothing is isolated. The fixpoint below is the
    remaining half of the old property — a pack whose reference depends on a
    pack that ACTUALLY failed schema validation is still re-evaluated against
    the surviving set, and a BARE reference that then resolves nowhere is still
    fatal (a bare name carries no namespace, so it cannot be distinguished
    from a typo).
    """
    from tortoise import pack_registry as pr
    reg = pr.PackRegistry(tmp_path)
    bad = tmp_path / "badpack"
    bad.mkdir()
    (bad / "manifest.yaml").write_text(
        "namespace: badpack\nname: badpack\nversion: 0.1.0\ntier: free\n"
        "ontology:\n  extends: core\n  objectKinds: [gadget]\n  relations:\n"
        "    - predicate: contains\n      mechanism: IMPL\n      fromKind: badpack:gadget\n"
        "      toKind: ghost:thing\n")
    dependent = tmp_path / "dependent"
    dependent.mkdir()
    (dependent / "manifest.yaml").write_text(
        "namespace: dependent\nname: dependent\nversion: 0.1.0\ntier: free\n"
        "depends_on: [badpack]\n"
        "ontology:\n  extends: core\n  objectKinds: [widget]\n  relations:\n"
        "    - predicate: contains\n      mechanism: IMPL\n      fromKind: dependent:widget\n"
        "      toKind: badpack:gadget\n")
    n = reg.load_all()
    assert n == 2, f"both packs must survive a missing peer, got {n}: {reg.errors}"
    assert not reg.errors
    assert "badpack" in reg.packs and "dependent" in reg.packs
    assert any("ghost" in e for e in reg.unresolved_refs["badpack"])


def test_dangling_bare_ref_after_a_schema_drop_is_still_fatal(tmp_path):
    """The fixpoint keeps its remaining job (#2781): a pack that fails SCHEMA
    validation is dropped, and a dependent's BARE reference to it is then
    unresolvable with no declared dependency to explain it — a typo by the only
    evidence available, so the dependent is isolated too."""
    from tortoise import pack_registry as pr
    reg = pr.PackRegistry(tmp_path)
    bad = tmp_path / "badpack"
    bad.mkdir()
    (bad / "manifest.yaml").write_text(
        "namespace: badpack\nname: badpack\nversion: 0.1.0\ntier: free\n"
        "ontology:\n  extends: core\n  objectKinds: [gadget]\n  relations:\n"
        "    - predicate: contains\n      mechanism: NOPE\n      fromKind: badpack:gadget\n"
        "      toKind: badpack:gadget\n")
    dependent = tmp_path / "dependent"
    dependent.mkdir()
    (dependent / "manifest.yaml").write_text(yaml.safe_dump({
        "namespace": "dependent", "name": "dependent",
        "version": "0.1.0", "tier": "free",
        "ontology": {"extends": "core", "objectKinds": ["widget"],
                     "kindDefs": {"widget": {"nearMisses": ["gadget"]}}},
    }))
    n = reg.load_all()
    assert n == 0, reg.errors
    assert "badpack" in reg.errors and "dependent" in reg.errors
    assert any("does not resolve" in e for e in reg.errors["dependent"])


# ── Ontology vocabulary alignment (#2727 object kinds, #2726 source kinds) ──

_OBJECT_KIND_SECTION = "### Object Kind Vocabulary (core)"


def _ontology_object_kinds() -> set[str]:
    """Parse ONTOLOGY §5's Object Kind Vocabulary fenced block.

    Comments (``# …``) and the trailing prose are stripped — the block is a
    comma/whitespace separated list of kind names.
    """
    text = (REPO_ROOT / "docs" / "ONTOLOGY.md").read_text(encoding="utf-8")
    section = text.split(_OBJECT_KIND_SECTION, 1)[1]
    block = section.split("```", 2)[1]
    # split() leaves the opening fence LINE at the head of the captured block:
    # an unlabelled fence contributes an empty line, and a LABELLED one
    # contributes its info string — which was then read as the first kind.
    # Labelling the fences for MD040 turned the language "text" into a kind and
    # reddened this guard on main (#6927 -> #6929). The fence line is not block
    # content, so drop it either way.
    block = block.split("\n", 1)[1] if "\n" in block else ""
    kinds: set[str] = set()
    for line in block.splitlines():
        line = line.split("#", 1)[0]
        kinds.update(tok for tok in line.replace(",", " ").split() if tok)
    return kinds


class TestCanonicalObjectKindAlignment:
    """#2727: ONTOLOGY §5 ⋈ extractor CORE_OBJECT_KEYS ⋈ CANONICAL_OBJECT_KINDS.

    The three-way diff was non-empty (the runtime set omitted `tag` + the
    commitment-state family), which is why a pack could not declare
    ``subclassOf: target``. This is the drift guard: it fails if any of the
    three surfaces moves without the others.
    """

    def test_three_way_diff_empty(self):
        from tortoise.extractor_v2 import CORE_OBJECT_KEYS

        ontology = _ontology_object_kinds()
        extractor = {k.split("core:", 1)[1] for k in CORE_OBJECT_KEYS}
        runtime = set(CANONICAL_OBJECT_KINDS)
        assert ontology == runtime == extractor, (
            f"object-kind drift — ontology-vs-runtime: "
            f"{sorted(ontology ^ runtime)}; runtime-vs-extractor: "
            f"{sorted(runtime ^ extractor)}"
        )

    def test_commitment_state_family_present(self):
        for kind in ("tag", "strategy", "plan", "goal", "target"):
            assert kind in CANONICAL_OBJECT_KINDS, kind

    def test_added_kinds_expand_as_subclass_roots(self, tmp_path):
        """A new canonical kind must also be an expansion root (§6) — else it
        validates as a parent but ``expand_kind`` silently drops its pack
        subclasses (the R6 §6.2a failure mode).

        Loads a real pack subclassing each newly added kind rather than asserting
        the constant against itself — ``expand_kind`` returns ``[kind]`` for an
        unknown kind, so an identity check would pass vacuously. The pre-D10
        `document` (objectKind) vs `Document` (core entity type) duality pin is
        REPLACED by the decision that retired it: D10 (#5013, ONTOLOGY v3.15,
        #5022) made a document a `:Source`, so lowercase `document` no longer
        validates as a parent while `Document` still expands.
        """
        manifests = {
            "tranche": "target", "northStar": "goal", "roadmapItem": "plan",
            "playbook": "strategy", "label": "tag", "upperDoc": "Document",
        }
        pack_dir = tmp_path / "alignment"
        pack_dir.mkdir()
        kinds_yaml = "\n".join(f"  - {k}" for k in manifests)
        subs_yaml = "\n".join(f"    {k}: {p}" for k, p in manifests.items())
        (pack_dir / "manifest.yaml").write_text(
            "namespace: alignment\nname: Alignment\nversion: 0.1.0\ntier: free\n"
            f"ontology:\n  extends: core\n  objectKinds:\n{kinds_yaml}\n"
            f"  subclassOf:\n{subs_yaml}\n",
            encoding="utf-8",
        )
        registry = PackRegistry(tmp_path)
        assert registry.load_all() == 1
        assert not registry.errors, registry.errors
        for kind, parent in manifests.items():
            assert f"alignment:{kind}" in registry.expand_kind(parent), parent
        # D10: lowercase `document` is no longer a canonical objectKind, so it is
        # not a subclassable parent; `Document` (the core expansion root the
        # documentKinds genre axis subclasses) is unaffected.
        assert "document" not in CANONICAL_OBJECT_KINDS
        assert "alignment:upperDoc" in registry.expand_kind("Document")
        retired_root = tmp_path / "retired_root"
        retired_root.mkdir()
        _write_pack(retired_root, "retired", {
            "namespace": "retired", "name": "Retired",
            "ontology": {
                "extends": "core",
                "objectKinds": ["lowerDoc"],
                "subclassOf": {"lowerDoc": "document"},
            },
        })
        retired = PackRegistry(retired_root)
        assert retired.load_all() == 0
        assert "retired" in retired.errors

    def test_a_pack_cannot_re_register_the_retired_kind(self, tmp_path):
        """D10 must hold on the pack-manifest WRITE side too.

        Once `document` left ``CANONICAL_OBJECT_KINDS`` a pack could declare
        ``objectKinds: [document]`` and validate clean. That is not inert:
        ``pack.object_kinds`` is unioned into ``extractor_v2``'s writable kind
        forms and the classification index, so the retirement became bypassable
        through the manifest path. The check therefore also reads
        ``registered_source_types()`` — the axis D10 moved the word TO. Declaring
        it THERE stays legal.

        Since #2786 the collision check reads EVERY category (not just the one
        being declared), so this leg is now the source-axis half of a guard that
        also covers `objectKinds` → `eventKinds` deformation.

        This pins the invariant for real. The module's ``__main__`` self-check
        asserts the same thing, but nothing executes it (no test and no workflow
        runs ``python -m tortoise.pack_registry``), and it rotted silently once
        already when `document` left the canonical object set.
        """
        from tortoise.pack_registry import registered_source_types

        assert "document" in registered_source_types()  # the axis D10 moved it to

        sneaky_root = tmp_path / "sneaky_root"
        sneaky_root.mkdir()
        _write_pack(sneaky_root, "sneaky", {
            "namespace": "sneaky", "name": "Sneaky",
            "ontology": {"extends": "core", "objectKinds": ["document"]},
        })
        sneaky = PackRegistry(sneaky_root)
        assert sneaky.load_all() == 0
        assert any("canonical" in e for e in sneaky.errors.get("sneaky", [])), sneaky.errors

        # Positive control: the same word on the SOURCE axis is legal, so the
        # clause above rejects the collision and not the word itself.
        legal_root = tmp_path / "legal_root"
        legal_root.mkdir()
        _write_pack(legal_root, "srcs", {
            "namespace": "srcs", "name": "Sources",
            "ontology": {"extends": "core", "objectKinds": ["widget"]},
            "extraction": {"active": True, "sourceTypes": ["document"]},
        })
        legal = PackRegistry(legal_root)
        assert legal.load_all() == 1, legal.errors
        assert not legal.errors, legal.errors

    def test_legacy_extractor_vocab_is_a_documented_subset(self):
        """The legacy Phase-2 entity stage pins a NARROWER object-kind vocab
        (``extractor._OBJECT_KIND_VOCAB``): ``_intersect_object_kinds`` filters
        domain_loader's canonical kinds down to it and ``_normalize_object_kind``
        collapses the rest to 'other'. That exclusion is DELIBERATE — the legacy
        entity stage predates the state-centric model, and the commitment-state
        kinds are extraction surfaces of ``extractor_v2.CORE_OBJECT_KEYS`` — so
        this pins exactly which four kinds are excluded and forbids the gap from
        growing (or the excluded set from vanishing) silently.
        """
        from tortoise.extractor import _OBJECT_KIND_VOCAB

        # #16871: the core Object vocabulary includes the additional
        # core:objectTypes concepts (`budget`, `risk`), which the legacy
        # subset now admits too; the documented gap stays the four
        # commitment-state kinds.
        core_lower = {
            k.lower()
            for k in (CANONICAL_OBJECT_KINDS | CORE_ADDITIONAL_OBJECT_KINDS)
        }
        assert core_lower >= _OBJECT_KIND_VOCAB
        assert core_lower - _OBJECT_KIND_VOCAB == {
            "strategy", "plan", "goal", "target",
        }


class TestMilestoneCanonicalEventKind:
    """#2767: `milestone` has ONE canonical identity — a core EVENT kind.

    Pre-fix the bare name was simultaneously a pm ``objectKind``, a legacy base
    point/event kind, and the miner's event kind. Once a second pack DECLARED
    the bare name, a ``nearMisses`` reference to it became ambiguous and failed
    pack install. These are the drift guards: they fail if any layer moves
    without the others.
    """

    def test_two_packs_declaring_one_name_in_one_category_still_load(
            self, tmp_path):
        """Cross-pack POSITIVE control for the per-manifest scope of #2786.

        The new one-name-one-category rule is per MANIFEST, not global: two packs
        declaring the same bare name in the SAME category is the §7 `equivalentTo`
        bridge and must stay legal, and a bare reference to a CORE name still
        resolves to core while they do. A future widening that keys on "the name
        is declared elsewhere" (rather than "this manifest declares it twice")
        reds this.

        ⚠️ UPDATED by #2786's cross-axis guard. This fixture used to have alpha and
        delta DECLARE `milestone` as an `objectKind`, which is the deformation the
        same class's `test_milestone_is_canonical_event_not_object` and
        `test_repo_pack_catalog_declares_no_milestone` forbid: core owns the bare
        name on the EVENT axis, so a pack cannot declare it on any axis at all now
        (the declaration is refused, naming `eventKinds`). The *declaring-pack*
        half of the #2767 shape is pinned end-to-end by
        `test_a_declaring_pack_is_refused_while_a_bare_reference_still_resolves`
        below; the no-declaration shape by
        `test_cross_pack_bare_reference_resolves_to_core`.
        """
        # Two packs declaring the same pack-owned bare name in one category.
        _write_pack(str(tmp_path), "alpha", {
            "namespace": "alpha", "name": "Alpha", "version": "0.1.0",
            "tier": "free",
            "ontology": {
                "extends": "core", "objectKinds": ["milestoneNote"],
                "kindDefs": {"milestoneNote": {"description": "m"}},
            },
        })
        _write_pack(str(tmp_path), "delta", {
            "namespace": "delta", "name": "Delta", "version": "0.1.0",
            "tier": "free",
            "ontology": {
                "extends": "core", "objectKinds": ["milestoneNote"],
                "kindDefs": {"milestoneNote": {"description": "m"}},
            },
        })
        _write_pack(str(tmp_path), "beta", {
            "namespace": "beta", "name": "Beta", "version": "0.1.0",
            "tier": "free",
            "ontology": {
                "extends": "core", "objectKinds": ["widget"],
                "kindDefs": {"widget": {"description": "w",
                                        "nearMisses": ["milestone"]}},
            },
        })
        registry = PackRegistry(tmp_path)
        loaded = registry.load_all()
        assert loaded == 3, registry.errors
        assert not registry.errors, registry.errors

    def test_a_declaring_pack_is_refused_while_a_bare_reference_still_resolves(
            self, tmp_path):
        """#2767 indicator (2), both halves, one fixture.

        The reported failure needed BOTH sides at once: a pack DECLARING the bare
        name (the shape that made the reference ambiguous) and another pack
        REFERENCING it in `nearMisses`. #2786 refuses the declaration — core owns
        `milestone` on the EVENT axis, so it cannot be declared on any axis — but
        refusing it must not break the reference: a bare `milestone` still
        resolves, to core, for the pack that merely references it.

        One assertion alone cannot pin this shape: the refusing half is a
        declaration and the resolving half is a reference in a DIFFERENT pack, so
        the fixture has to carry both, and the two asserts have to land on
        different packs.
        """
        _write_pack(str(tmp_path), "alpha_declares", {
            "namespace": "alpha_declares", "name": "Alpha Declares",
            "version": "0.1.0", "tier": "free",
            "ontology": {"extends": "core", "objectKinds": ["milestone"]},
        })
        _write_pack(str(tmp_path), "beta_references", {
            "namespace": "beta_references", "name": "Beta References",
            "version": "0.1.0", "tier": "free",
            "ontology": {
                "extends": "core", "objectKinds": ["widget"],
                "kindDefs": {"widget": {"description": "w",
                                        "nearMisses": ["milestone"]}},
            },
        })
        registry = PackRegistry(tmp_path)
        loaded = registry.load_all()
        # The declaring pack is DROPPED, and the reason names the owner axis.
        assert "alpha_declares" in registry.errors, registry.errors
        assert loaded == 1, (loaded, registry.errors)
        declaration_msg = " ".join(registry.errors["alpha_declares"])
        assert "core owns it as eventKinds" in declaration_msg, declaration_msg
        # …and the REFERENCING pack still resolves the bare name against core.
        assert "beta_references" in registry.packs, registry.errors
        assert "beta_references" not in registry.errors, registry.errors

    def test_both_kind_paths_agree_on_the_removed_set(self):
        """`known_kinds('pointKind')` (the hosted write validator) and
        `domain_kinds(...'pointKind')` (the extractor prompt vocabulary) must
        resolve the legacy registry identically. They diverged once: the generic
        `_BASE_KINDS - _CORE_KINDS_BY_BUCKET["eventKind"]` subtraction stayed in
        `domain_kinds` and went on dropping `meeting` after `known_kinds` had
        been scoped to the ruling's kinds. Both now read the single
        `_legacy_point_kinds()` definition.
        """
        from tortoise.domain_loader import domain_kinds, known_kinds
        known = known_kinds("pointKind")
        dk = set(domain_kinds("core", "pointKind"))
        assert "meeting" in known and "meeting" in dk, \
            "`meeting` must survive the #2767 change on BOTH paths"
        assert "milestone" not in known and "milestone" not in dk, \
            "`milestone` must be gone from pointKind on BOTH paths"
        # NOTE: a full `dk >= known` comparison is deliberately NOT asserted —
        # the two sets have different SCOPE (known_kinds unions every loaded
        # pack's kinds; domain_kinds is one domain's). The divergence that
        # actually happened is caught by the two membership assertions above:
        # reverting domain_kinds to the generic subtraction drops `meeting`
        # from `dk` and fails here.

    def test_milestone_is_canonical_event_not_object(self):
        assert "milestone" in CANONICAL_EVENT_KINDS
        assert "milestone" not in CANONICAL_OBJECT_KINDS
        assert "milestone" in CORE_KINDS

    def test_repo_pack_catalog_declares_no_milestone(self):
        registry = PackRegistry(REPO_PACKS_DIR)
        assert registry.load_all() >= 1
        assert not registry.errors, registry.errors
        for ns, pack in registry.packs.items():
            assert "milestone" not in pack.object_kinds, ns
            assert "milestone" not in pack.event_kinds, ns

    def test_legacy_base_vocabulary_is_event_not_point(self):
        from tortoise.domain_loader import known_kinds
        assert "milestone" in known_kinds("eventKind")
        assert "milestone" not in known_kinds("pointKind")
        assert "milestone" in known_kinds()  # flat legacy view keeps it known
        # The fix removed a regression without leaving a guard: pin the
        # RETENTION, so a future change to the subtraction cannot quietly drop
        # `meeting` again. `meeting` is a core EVENT kind, but it keeps its
        # legacy pointKind identity — the #2767 ruling moved only `milestone`
        # (the #7848 ruling later added `requirement`).
        assert "meeting" in known_kinds("pointKind")
        assert "meeting" in known_kinds("eventKind")

    def test_miner_event_kind_is_declared(self):
        from tortoise.commit_schema import EVENT_KINDS, compile_vocab
        assert "milestone" in EVENT_KINDS
        assert "milestone" in compile_vocab().event_kinds

    def test_cross_pack_bare_reference_resolves_to_core(self, tmp_path):
        """The cross-pack pass resolves a bare `milestone` `nearMisses`
        reference to CORE — the shape `pm`'s `sprint` uses, and the thing the
        fix has to preserve. The fixture pins the load-bearing half: ONE pack,
        no `milestone` declaration on any axis, and the reference still
        resolves. (#2767's reported *failure* additionally needed a second
        pack declaring the bare name; with core owning it, no pack
        declaration is involved at all.)"""
        _write_pack(str(tmp_path), "gamma", {
            "namespace": "gamma", "name": "Gamma", "version": "0.1.0",
            "tier": "free",
            "ontology": {
                "extends": "core", "objectKinds": ["widget"],
                "kindDefs": {"widget": {"description": "w",
                                        "nearMisses": ["milestone"]}},
            },
        })
        registry = PackRegistry(tmp_path)
        registry.load_all()
        assert not registry.errors, registry.errors


# ── #7848: a pack must not deform a core kind's category ───────────────────

class TestPackKindDeclarations7848:
    """`#7848` — the shipped packs declare core's vocabulary correctly.

    The durable runtime guard (a pack declaring a core kind under a different
    category, or one bare name in two categories, becomes a load error) landed
    with the root, **#2786** — see `TestCoreKindCategoryDeformation2786` below.
    These assertions pin the three fixed declarations AND the two confirmed
    false positives, so a re-introduction reds the suite independently of it.
    """

    @pytest.fixture
    def shipped(self):
        registry = PackRegistry(REPO_PACKS_DIR)
        registry.load_all()
        return registry

    def test_shipped_packs_load_clean(self, shipped):
        # The deformation guard itself lives with the root (#2786) —
        # `TestCoreKindCategoryDeformation2786`. What this protects in addition is
        # the RELATION ref — leaving `toKind: dev:deployment` while removing
        # `deployment` from `objectKinds` makes it dangling and reds this.
        assert not shipped.errors, shipped.errors

    def test_deployment_is_core_event_not_a_pack_object(self, shipped):
        assert "deployment" in CANONICAL_EVENT_KINDS
        for ns, pack in shipped.packs.items():
            assert "deployment" not in pack.object_kinds, ns
        # the dev relation that names it resolves through the core: spelling
        rel = [r for r in shipped.get_pack("dev").relations
               if r.get("predicate") == "deploysTo"]
        assert rel and rel[0]["toKind"] == "core:deployment", rel

    def test_requirement_is_an_object_declared_once(self, shipped):
        # The #7848 owner ruling: ONE declaration, as an Object kind.
        declaring = [ns for ns, p in shipped.packs.items()
                     if "requirement" in p.object_kinds]
        assert declaring == ["product-strategy"], declaring
        for ns, pack in shipped.packs.items():
            assert "requirement" not in pack.point_kinds, ns

    def test_content_brief_is_a_document_only(self, shipped):
        m = shipped.get_pack("marketing")
        assert "contentBrief" in m.document_kinds
        assert "contentBrief" not in m.point_kinds

    def test_incident_stays_an_object(self, shipped):
        # FALSE POSITIVE, pinned: `_BASE_KINDS`'s "Event kinds" heading is a
        # comment over a FLAT hand-maintained set (one of the copies #2786
        # retires), not a category claim — and ONTOLOGY §5/§9 declare `incident`
        # an Object (`subclassOf: Problem`). Pinned so a later lane does not
        # "fix" it toward the flat registry.
        assert "incident" in shipped.get_pack("dev").object_kinds
        assert "incident" not in CANONICAL_EVENT_KINDS

    def test_issue_is_same_category_in_both_packs(self, shipped):
        # FALSE POSITIVE, pinned: ONTOLOGY §7 documents exactly this — two packs
        # may declare the SAME bare name in the SAME category, bridged by
        # `equivalentTo` (dev:issue ≡ pm:issue). Removing one declaration would
        # remove the reason the equivalence mechanism exists.
        dev, pm = shipped.get_pack("dev"), shipped.get_pack("pm")
        assert "issue" in dev.object_kinds
        assert "issue" in pm.object_kinds
        assert dev.kind_equivalences.get("issue") == ["pm:issue"]

    def test_core_prefixed_relation_ref_resolves(self, tmp_path):
        """The prerequisite the `deployment` fix needed: a relation may name a
        core camelCase kind with the `core:` spelling (`core:deployment`),
        WITHOUT the pack re-declaring it (which was the deformation)."""
        _write_pack(str(tmp_path), "relcore", {
            "namespace": "relcore", "name": "Rel Core", "version": "0.1.0",
            "tier": "free",
            "ontology": {
                "extends": "core", "objectKinds": ["code"],
                "relations": [{
                    "predicate": "deploysTo", "mechanism": "IMPL",
                    "semantics": "addresses",
                    "fromKind": "relcore:code", "toKind": "core:deployment",
                }],
            },
        })
        registry = PackRegistry(str(tmp_path))
        registry.load_all()
        assert not registry.errors, registry.errors

    def test_bogus_core_prefixed_relation_ref_is_reported(self, tmp_path):
        """The widening is a resolve, not a blanket accept: `core:<bogus>` is
        still an error (the `_resolve_kind_ref` contract)."""
        _write_pack(str(tmp_path), "relcore", {
            "namespace": "relcore", "name": "Rel Core", "version": "0.1.0",
            "tier": "free",
            "ontology": {
                "extends": "core", "objectKinds": ["code"],
                "relations": [{
                    "predicate": "deploysTo", "mechanism": "IMPL",
                    "semantics": "addresses",
                    "fromKind": "relcore:code", "toKind": "core:notAKind",
                }],
            },
        })
        registry = PackRegistry(str(tmp_path))
        registry.load_all()
        assert "relcore" in registry.errors, registry.errors

    def test_requirement_legacy_spelling_is_a_read_alias(self, shipped):
        """Removing the dev↔ps `equivalentTo` bridge must not narrow READS.

        `migrate_kinds` had written `pointKind: 'dev:requirement'` into stored
        Points before the kind moved to product-strategy, and the pack can no
        longer declare that spelling (`equivalentTo` targets must resolve), so
        the registry carries it as a read alias instead. `known_kinds` stays
        clean: writing the legacy spelling still warns.
        """
        assert "dev:requirement" in shipped.expand_kind("requirement")
        assert "dev:requirement" in shipped.expand_kind(
            "product-strategy:requirement")
        # …but it is a READ alias, not a declaration.
        assert "dev:requirement" not in shipped._all_known_kinds()
        assert "requirement" not in shipped.get_pack("dev").point_kinds

    def test_deployment_legacy_spelling_is_a_read_alias(self, shipped):
        """Same read-alias rule for `deployment` (#7848).

        `deployment` moved from dev's `objectKinds` to core's EVENT kind, and
        the pre-PR `migrate_kinds` row had written `objectKind: 'dev:deployment'`
        into stored Objects. Without the alias `expand_kind('deployment')` drops
        the old spelling and those reads return a wrong-empty (#6146).
        """
        assert "dev:deployment" in shipped.expand_kind("deployment")
        # …but it is a READ alias, not a declaration.
        assert "dev:deployment" not in shipped._all_known_kinds()
        assert "deployment" not in shipped.get_pack("dev").object_kinds

    def test_requirement_stays_out_of_the_point_bucket(self):
        """The ruling must survive the LEGACY domain manifest.

        `load_manifest()` feeds `kind_values` into `register_kind()` →
        `_BASE_KINDS`, so a `requirement` entry under `pointKind` would put the
        retired spelling back into `known_kinds('pointKind')` once the router or
        the orchestrator had loaded the config — a load-order-dependent write
        verdict. `_POINT_KINDS_REMOVED` subtracts it. (The shipped config no
        longer lists it either; this pins the guard independently of that.)
        """
        from tortoise import domain_loader as dl
        dl.register_kind("requirement")  # what a legacy manifest still does
        try:
            assert "requirement" not in dl.known_kinds("pointKind")
            assert "requirement" not in dl.domain_kinds(
                "product-strategy", "pointKind")
            # …and the Object bucket still carries it.
            assert "requirement" in dl.known_kinds("objectKind")
            assert "requirement" in dl.domain_kinds(
                "product-strategy", "objectKind")
        finally:
            dl._BASE_KINDS.discard("requirement")


# ── #2786: the cross-axis category-deformation guard ───────────────────────

class TestCoreKindCategoryDeformation2786:
    """The durable guard `#7848`'s class docstring defers to the root, **#2786**.

    A pack that declares a CORE kind under a DIFFERENT category validated clean
    before this guard: the canonical-collision check read only the axis being
    declared (``CANONICAL_KINDS[kind_field]``), so `deployment` — an ONTOLOGY §5
    **eventKind** — was accepted in `objectKinds` (exactly the deformation #7848
    had to fix by hand in the shipped `dev` pack, with nothing to stop the next
    one). The declaration is not inert: `pack.object_kinds` is unioned into
    `extractor_v2`'s writable kind forms and the classification index, and
    `_build_kind_expansions` keys expansion on the literal string — so a deformed
    kind is writable, and expandable, under the wrong axis.

    The second half is the same defect one layer in: one bare kind name declared
    in TWO categories inside one pack, which `store_as()` would then resolve by
    precedence (a `:Point` for a kind the manifest also declared an `:Object`).

    The owner map is `KIND_OWNER_AXES`, which is `CANONICAL_KINDS` PLUS the action
    axis — `CANONICAL_KINDS` deliberately has no `actionKinds` key (#122 retired
    the axis's canonical status) while `CORE_KINDS` and the expansion roots still
    treat those names as core, so reading `CANONICAL_KINDS` alone left
    `objectKinds: [implement]` validating clean.
    """

    @staticmethod
    def _load(tmp_path, packs: dict[str, dict]):
        for ns, data in packs.items():
            _write_pack(str(tmp_path), ns, data)
        registry = PackRegistry(str(tmp_path))
        return registry, registry.load_all()

    @pytest.mark.parametrize("kind_field,core_kind,owner_axis", [
        ("objectKinds", "deployment", "eventKinds"),     # the shipped #7848 drift
        ("objectKinds", "milestone", "eventKinds"),
        ("objectKinds", "goal", "objectKinds"),          # control: same-axis leg
        ("objectKinds", "implement", "actionKinds"),     # the #122 carve-out
        ("documentKinds", "hypothesis", "pointKinds"),
        ("actionKinds", "transcript", "documentKinds"),
        ("pointKinds", "occurrence", "eventKinds"),
    ])
    def test_core_kind_declared_under_another_category_is_a_load_error(
            self, tmp_path, kind_field, core_kind, owner_axis):
        registry, loaded = self._load(tmp_path, {"deform": {
            "namespace": "deform", "name": "Deform", "version": "0.1.0",
            "tier": "free",
            "ontology": {"extends": "core", kind_field: [core_kind]},
        }})
        # A dropped pack is the outcome, not just a logged error: nothing
        # downstream (extractor writable forms, classification index) sees it.
        assert loaded == 0
        assert "deform" in registry.errors, registry.errors
        assert isinstance(registry.errors["deform"], list)
        message = " ".join(registry.errors["deform"])
        assert "canonical" in message, message
        # Assert the OWNER CLAUSE, not the axis word: `kind_field` is printed in the
        # message prefix, so a bare `owner_axis in message` is satisfied for the
        # same-axis control even when the owner list is dropped entirely.
        assert f"core owns it as {owner_axis}" in message, message

    def test_message_names_every_axis_that_owns_an_ambiguous_name(self, tmp_path):
        """`decision` is canonical in TWO axes — the error must not pick one.

        Naming only the first axis would send a pack author to "declare it as an
        eventKind" for a name that is already a core pointKind too.
        """
        registry, loaded = self._load(tmp_path, {"ambiguous": {
            "namespace": "ambiguous", "name": "Ambiguous", "version": "0.1.0",
            "tier": "free",
            "ontology": {"extends": "core", "objectKinds": ["decision"]},
        }})
        assert loaded == 0
        message = " ".join(registry.errors["ambiguous"])
        assert "core owns it as" in message, message
        assert "eventKinds" in message and "pointKinds" in message, message

    @pytest.mark.parametrize("pairs", [
        ("objectKinds", "pointKinds"),
        ("objectKinds", "actionKinds"),
        ("documentKinds", "eventKinds"),
    ])
    def test_one_bare_name_in_two_categories_is_a_load_error(self, tmp_path, pairs):
        """Parametrized over axis PAIRS, including the action axis.

        The leg reads `KIND_FIELDS`, so an axis silently dropped from that tuple
        loses the rule; a single `objectKinds`×`pointKinds` case could not see it.
        """
        first, second = pairs
        registry, loaded = self._load(tmp_path, {"twocat": {
            "namespace": "twocat", "name": "Two Cat", "version": "0.1.0",
            "tier": "free",
            "ontology": {"extends": "core", first: ["sprint"], second: ["sprint"]},
        }})
        assert loaded == 0
        message = " ".join(registry.errors["twocat"])
        assert "sprint" in message, message
        assert first in message and second in message, message

    @pytest.mark.parametrize("kind_field", [
        "objectKinds", "eventKinds", "pointKinds", "documentKinds", "actionKinds",
    ])
    def test_a_source_axis_name_is_refused_in_every_kind_field(self, tmp_path,
                                                               kind_field):
        """The D10 leg (#7848) must survive the widening.

        `document` left the object-kind axis for the SOURCE axis, so it is owned by
        `registered_source_types()` — a LIVE registry read, not a canonical
        frozenset — and the guard is field-independent, so every axis refuses it.
        """
        registry, loaded = self._load(tmp_path, {"srckind": {
            "namespace": "srckind", "name": "Src Kind", "version": "0.1.0",
            "tier": "free",
            "ontology": {"extends": "core", kind_field: ["document"]},
        }})
        assert loaded == 0
        message = " ".join(registry.errors["srckind"])
        assert "core owns it as sourceKinds" in message, message

    def test_a_pack_owned_action_kind_still_loads(self, tmp_path):
        """Positive control for the axis the guard widened onto.

        #122 left action kinds to packs (`CANONICAL_ACTION_KINDS` is DEPRECATED and
        "packs declare their own"). Only the 18 retained names are core-owned, so a
        pack-declared action kind must still load — otherwise the guard silently
        makes the whole axis undeclarable.
        """
        registry, loaded = self._load(tmp_path, {"acts": {
            "namespace": "acts", "name": "Actions", "version": "0.1.0",
            "tier": "free",
            "ontology": {"extends": "core", "objectKinds": ["widget"],
                          "actionKinds": ["triage"]},
        }})
        assert loaded == 1, registry.errors
        assert not registry.errors, registry.errors

    def test_a_kind_listed_twice_in_one_category_still_loads(self, tmp_path):
        """A redundant duplicate is not a deformation.

        Pins the occurrence-vs-category distinction: `objectKinds: [sprint, sprint]`
        appends `objectKinds` twice, which a `len(fields) > 1` check would read as
        "declared in more than one category" and drop the pack — naming one category
        in a message that claims two. Every consumer dedupes through a set, so the
        declaration is legal.
        """
        registry, loaded = self._load(tmp_path, {"dup": {
            "namespace": "dup", "name": "Dup", "version": "0.1.0",
            "tier": "free",
            "ontology": {"extends": "core", "objectKinds": ["sprint", "sprint"]},
        }})
        assert loaded == 1, registry.errors
        assert not registry.errors, registry.errors

    @pytest.mark.parametrize("declared", [" deployment", "milestone ", "dev:deployment"])
    def test_a_kind_name_must_be_a_bare_identifier(self, tmp_path, declared):
        """Whitespace or a `:` defeats the owner check, so the shape check runs first.

        Without it `objectKinds: [" deployment"]` validated clean and the deformed
        spelling reached `extractor_v2`'s writable forms — the guard would have been
        defeated by a typo.
        """
        registry, loaded = self._load(tmp_path, {"shape": {
            "namespace": "shape", "name": "Shape", "version": "0.1.0",
            "tier": "free",
            "ontology": {"extends": "core", "objectKinds": [declared]},
        }})
        assert loaded == 0
        message = " ".join(registry.errors["shape"])
        assert "bare kind name" in message, message

    def test_a_namespace_with_whitespace_is_a_load_error(self, tmp_path):
        """The other half of the composed kind form `f"{ns}:{kind}"`.

        The shape check refuses whitespace in a KIND; nothing refused it in the
        NAMESPACE, so `namespace: "my domain"` still produced the whitespace-bearing
        kind form (`my domain:foo`) and reached the expansion table — the same harm,
        one field over. The hosted path already refuses it
        (`pack_manifest_store._safe_namespace`); the filesystem path did not.
        """
        registry, loaded = self._load(tmp_path, {"my domain": {
            "namespace": "my domain", "name": "My Domain", "version": "0.1.0",
            "tier": "free",
            "ontology": {"extends": "core", "objectKinds": ["foo"]},
        }})
        assert loaded == 0
        assert "whitespace" in " ".join(registry.errors["my domain"])

    def test_a_runtime_registered_source_kind_is_owned_live(self, tmp_path):
        """The source axis is READ live, not snapshotted (#2742's defect shape).

        `document` (the other source-axis case) is in the static
        `KNOWN_SOURCE_TYPES`, so a `frozenset(SOURCE_KIND_DEFAULTS)` snapshot inside
        `canonical_kind_axes` would leave that leg green. A kind registered at
        runtime must be owned immediately, in the same process.
        """
        from tortoise.source_credibility import (
            SOURCE_KIND_DEFAULTS,
            register_source_kind_default,
        )

        kind = "runtimeOwnedKind"
        register_source_kind_default(kind, None)
        try:
            registry, loaded = self._load(tmp_path, {"live": {
                "namespace": "live", "name": "Live", "version": "0.1.0",
                "tier": "free",
                "ontology": {"extends": "core", "objectKinds": [kind]},
            }})
            assert loaded == 0
            assert "sourceKinds" in " ".join(registry.errors["live"])
        finally:
            SOURCE_KIND_DEFAULTS.pop(kind, None)

    def test_the_pinned_false_positives_still_load(self, tmp_path):
        """The two #7848 false positives must not be swept up by the guard.

        * `incident` is not in the §5 object-kind BLOCK (its §5 prose makes a
          *materialized* dev `bug`/`incident` an Object), so core does not own the
          name — the guard may only refuse names core owns.
        * the same bare name in the SAME category across two packs is the
          `equivalentTo` bridge (§7) — legal, and covered by the shipped-pack
          test; pinned here on a fixture so a future widening that keys on
          "declared elsewhere" reds this.
        """
        registry, loaded = self._load(tmp_path, {
            "dev": {"namespace": "dev", "name": "Dev", "version": "0.1.0",
                     "tier": "free",
                     "ontology": {"extends": "core",
                                  "objectKinds": ["incident", "issue"]}},
            "pm": {"namespace": "pm", "name": "PM", "version": "0.1.0",
                    "tier": "free",
                    "ontology": {"extends": "core", "objectKinds": ["issue"],
                                 "equivalentTo": {"issue": ["dev:issue"]}}},
        })
        assert loaded == 2, registry.errors
        assert not registry.errors, registry.errors
