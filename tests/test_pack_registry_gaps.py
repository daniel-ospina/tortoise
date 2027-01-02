"""Tests for pack_registry validation gaps, query methods, and cross-pack refs.

Covers (#7864, #7863):
  - Validation edge cases not covered in test_pack_kinds.py
  - Query methods: list_relations, list_connectors, list_tools, register_kinds
  - Cross-pack reference resolution
"""
from __future__ import annotations

import os
import re
import sys
import types
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001
from tortoise.pack_registry import CORE_ALIASED_KINDS, CORE_SUBCLASSES
from tortoise.pack_registry import CANONICAL_EVENT_KINDS, CANONICAL_OBJECT_KINDS
from tortoise.pack_registry import CANONICAL_POINT_KINDS, PackRegistry
from tortoise.value_extractor import compile_kind_index_spec

REPO = Path(__file__).resolve().parent.parent
PACKS_DIR = REPO / "packs"


@pytest.fixture(autouse=True)
def _isolate_search_engine_state():
    """Isolate every test here from `search_engine`'s MODULE-LEVEL state.

    Both halves are module-global, so a test that drives a leg leaks into the
    next one in the same process:

    * the per-strategy **circuit breaker** (`_BREAKERS`) — a leg that records a
      failure counts toward tripping it, and an OPEN breaker does not raise, it
      short-circuits the leg to an empty result. The form-scope pin below drives
      `run_structural_query` and the real `tortoise_fts_query`, and its failure
      message would then name the widening when the actual cause was breaker
      state — the false-diagnosis class this pin was rewritten to remove. The
      sibling suites (`test_search_engine_gaps.py`) install this same autouse
      reset for the same reason.
    * the **retrieval tally** (`retrieval_metering._ACTIVE`, a ContextVar) —
      `run_structural_query` notes its leg unconditionally, so a tally armed by
      an outer fixture would be incremented by a test that never asked for it.
      `take_and_reset()` is the public claim-and-clear: it detaches the tally
      WITHOUT writing a ledger row, so nothing this file runs can reach the
      ledger.
    """
    from tortoise import retrieval_metering, search_engine

    search_engine.reset_circuit_breakers()
    retrieval_metering.take_and_reset()
    yield
    search_engine.reset_circuit_breakers()
    retrieval_metering.take_and_reset()


# ── Validation edge cases ──────────────────────────────────────────────────

class TestValidationEdgeCases:
    """Individual _validate() edge cases not covered in test_pack_kinds.py."""

    def test_missing_namespace(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({"name": "Test"})
        assert any("missing required field: namespace" in e for e in errors)

    def test_missing_name(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({"namespace": "test"})
        assert any("missing required field: name" in e for e in errors)

    def test_empty_namespace(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({"namespace": "", "name": "X"})
        assert any("missing required field: namespace" in e for e in errors)

    def test_colon_in_namespace(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "bad:ns", "name": "X",
            "ontology": {"extends": "core"},
        })
        assert any("namespace must not contain ':'" in e for e in errors)

    def test_bad_tier(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate(
            {"namespace": "x", "name": "X", "tier": "enterprise"})
        assert any("tier" in e for e in errors)

    def test_tier_free_valid(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate(
            {"namespace": "x", "name": "X", "tier": "free"})
        assert not any("tier" in e for e in errors)

    def test_tier_premium_valid(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate(
            {"namespace": "x", "name": "X", "tier": "premium"})
        assert not any("tier" in e for e in errors)

    def test_equivalent_to_no_colon(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue"],
                "equivalentTo": {"issue": ["notask"]},
            },
        })
        assert any("must use 'namespace:kind' format" in e for e in errors)

    def test_equivalent_to_multiple_targets_some_bad(self):
        """One bad target in a list of multiple — error raised."""
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue"],
                "equivalentTo": {"issue": ["pm:issue", "badref"]},
            },
        })
        assert any("must use 'namespace:kind' format" in e for e in errors)

    def test_subclass_of_parent_not_in_core(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["epic"],
                "subclassOf": {"epic": "NonExistentParent"},
            },
        })
        assert any("not found in core ontology" in e for e in errors)

    def test_subclass_of_parent_lowercase(self):
        """A NON-canonical lowercase parent must error (#2727: canonical
        lowercase object kinds like `document`/`target` are accepted, so the
        rule is membership-scoped, not blanket PascalCase)."""
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["epic"],
                "subclassOf": {"epic": "workItem"},
            },
        })
        assert any("must be PascalCase" in e for e in errors)

    # ── Relation validation ────────────────────────────────────────────

    def test_relation_invalid_mechanism(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue", "code"],
                "relations": [{
                    "predicate": "addresses",
                    "fromKind": "dev:issue",
                    "toKind": "dev:code",
                    "mechanism": "CAUSES",
                }],
            },
        })
        assert any("mechanism must be IMPL, NAND, or coherence" in e for e in errors)

    def test_relation_missing_from_kind_when_to_kind_present(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue"],
                "relations": [{
                    "predicate": "addresses",
                    "toKind": "dev:issue",
                }],
            },
        })
        assert any("both fromKind and toKind required" in e for e in errors)

    def test_relation_missing_to_kind_when_from_kind_present(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue"],
                "relations": [{
                    "predicate": "addresses",
                    "fromKind": "dev:issue",
                }],
            },
        })
        assert any("both fromKind and toKind required" in e for e in errors)

    def test_relation_invalid_cardinality(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue", "code"],
                "relations": [{
                    "predicate": "addresses",
                    "fromKind": "dev:issue",
                    "toKind": "dev:code",
                    "mechanism": "IMPL",
                    "cardinality": "bad_card",
                }],
            },
        })
        assert any("invalid cardinality" in e for e in errors)

    def test_relation_valid_impl_mechanism(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue", "code"],
                "relations": [{
                    "predicate": "addresses",
                    "fromKind": "dev:issue",
                    "toKind": "dev:code",
                    "mechanism": "IMPL",
                }],
            },
        })
        assert not errors

    def test_relation_valid_nand_mechanism(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue", "code"],
                "relations": [{
                    "predicate": "competesWith",
                    "fromKind": "dev:issue",
                    "toKind": "dev:code",
                    "mechanism": "NAND",
                }],
            },
        })
        assert not errors

    # ── Layer 2 — the semantics vocabulary (#7852) ──────────────────────

    def test_relation_unknown_semantics_warns_naming_alternatives(self, caplog):
        """An unknown semantics value is flagged, never refused (W2)."""
        import logging

        registry = PackRegistry("/tmp/nonexistent")
        with caplog.at_level(logging.WARNING, logger="tortoise.pack_registry"):
            errors = registry._validate({
                "namespace": "dev", "name": "Dev",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue", "code"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "dev:code",
                        "mechanism": "IMPL",
                        "semantics": "suports",
                    }],
                },
            })
        assert not any("semantics" in e for e in errors), errors
        assert "'suports'" in caplog.text
        # The warning names the valid alternatives.
        assert "supports" in caplog.text
        assert "mutuallyExclusive" in caplog.text

    def test_semantics_directions_covers_every_value(self):
        """A value cannot be added without stating the direction it records."""
        from tortoise.pack_registry import (
            SEMANTICS_DIRECTIONS,
            SEMANTICS_VALUES,
        )

        assert set(SEMANTICS_DIRECTIONS) == set(SEMANTICS_VALUES)
        assert set(SEMANTICS_DIRECTIONS.values()) <= {"->", "<-", "<->", "-"}

    def test_relation_canonical_semantics_accepted(self):
        registry = PackRegistry("/tmp/nonexistent")
        for value in ("addresses", "mutuallySupportive", "mutuallyExclusive",
                      "refutes", "causes", "transacts", "related",
                      "hasPart", "dependsOn"):
            errors = registry._validate({
                "namespace": "dev", "name": "Dev",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue", "code"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "dev:code",
                        "mechanism": "IMPL",
                        "semantics": value,
                    }],
                },
            })
            assert not any("semantics" in e for e in errors), (value, errors)

    def test_relation_transitional_semantics_not_refused(self):
        """A retired word warns (packs align in #7848) but never blocks."""
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue", "code"],
                "relations": [{
                    "predicate": "competesWith",
                    "fromKind": "dev:issue",
                    "toKind": "dev:code",
                    "mechanism": "NAND",
                    "semantics": "opposes",
                }],
            },
        })
        assert not any("semantics" in e for e in errors), errors

    def test_relation_semantics_must_be_non_empty_string(self):
        registry = PackRegistry("/tmp/nonexistent")
        for bad in ("", 7, ["addresses"]):
            errors = registry._validate({
                "namespace": "dev", "name": "Dev",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue", "code"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "dev:code",
                        "mechanism": "IMPL",
                        "semantics": bad,
                    }],
                },
            })
            assert any("must be a non-empty" in e for e in errors), (bad, errors)

    def test_relation_near_misses_must_be_list_of_strings(self):
        registry = PackRegistry("/tmp/nonexistent")
        for bad in ("supports", [1], ["supports", ""]):
            errors = registry._validate({
                "namespace": "dev", "name": "Dev",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue", "code"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "dev:code",
                        "mechanism": "IMPL",
                        "nearMisses": bad,
                    }],
                },
            })
            assert any("nearMisses" in e for e in errors), (bad, errors)

    def test_relation_missing_semantics_warns_naming_alternatives(self, caplog):
        """A relation with no meaning is flagged, never refused."""
        import logging

        registry = PackRegistry("/tmp/nonexistent")
        with caplog.at_level(logging.WARNING, logger="tortoise.pack_registry"):
            errors = registry._validate({
                "namespace": "pm", "name": "PM",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue", "sprint"],
                    "relations": [{
                        "predicate": "blocks",
                        "from": "Object",
                        "to": "Object",
                    }],
                },
            })
        assert not any("semantics" in e for e in errors), errors
        assert "declares no semantics" in caplog.text
        assert "addresses" in caplog.text

    def test_relation_valid_cardinalities(self):
        """All four valid cardinality values should pass."""
        registry = PackRegistry("/tmp/nonexistent")
        for card in ("one_to_one", "one_to_many", "many_to_one", "many_to_many"):
            errors = registry._validate({
                "namespace": "dev", "name": "Dev",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue", "code"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "dev:code",
                        "mechanism": "IMPL",
                        "cardinality": card,
                    }],
                },
            })
            assert not any("invalid cardinality" in e for e in errors), \
                f"Cardinality {card!r} should be valid"

    def test_relation_from_kind_referencing_own_kind_valid(self):
        """Self-reference to own pack kind should pass validation."""
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue", "pr"],
                "relations": [{
                    "predicate": "addresses",
                    "fromKind": "dev:pr",
                    "toKind": "dev:issue",
                    "mechanism": "IMPL",
                }],
            },
        })
        assert not errors

    def test_relation_from_kind_referencing_undeclared_own_kind(self):
        """Self-reference to a kind NOT in this pack's kinds → error."""
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue"],
                "relations": [{
                    "predicate": "addresses",
                    "fromKind": "dev:notdeclared",
                    "toKind": "dev:issue",
                    "mechanism": "IMPL",
                }],
            },
        })
        assert any("not declared in this pack" in e for e in errors)


# ── Registry-level validation ──────────────────────────────────────────────

class TestRegistryLevelValidation:
    """Registry-level errors: duplicate namespace packs."""

    def test_duplicate_namespace_packs(self, tmp_path):
        """Two packs with the same manifest namespace → error recorded."""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {"extends": "core", "objectKinds": ["issue"]},
            }, f)
        # Second directory, same namespace in manifest
        os.makedirs(f"{d}/dev2", exist_ok=True)
        with open(f"{d}/dev2/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Dev Duplicate",
                "ontology": {"extends": "core", "objectKinds": ["bug"]},
            }, f)
        registry = PackRegistry(d)
        registry.load_all()
        # Error is keyed by directory name (dev2), not namespace
        assert "dev2" in registry.errors
        assert any("duplicate namespace" in e for e in registry.errors["dev2"])


# ── Query methods ──────────────────────────────────────────────────────────

@pytest.fixture
def query_registry(tmp_path):
    """Registry with a pack that has relations, connectors, and tools."""
    d = str(tmp_path / "packs")
    pack = {
        "namespace": "test",
        "name": "Test Pack",
        "version": "1.0.0",
        "tier": "premium",
        "description": "A test pack",
        "ontology": {
            "extends": "core",
            "objectKinds": ["issue", "code"],
            "relations": [
                {
                    "predicate": "addresses",
                    "fromKind": "test:issue",
                    "toKind": "test:code",
                    "mechanism": "IMPL",
                    "cardinality": "one_to_many",
                    "semantics": "addresses",
                    "nearMisses": ["supports"],
                },
                {
                    "predicate": "competesWith",
                    "fromKind": "test:code",
                    "toKind": "test:issue",
                    "mechanism": "NAND",
                },
            ],
        },
        "connectors": [
            {
                "source": "github",
                "entrypoint": "connectors.github:GitHubConnector",
                "config": {"required": ["api_key"]},
            },
        ],
        "tools": [
            {
                "name": "analyze",
                "description": "Analyze code",
                "entrypoint": "tools.analyzer:analyze",
                "params": {"depth": {"type": "integer", "default": 1}},
            },
        ],
    }
    os.makedirs(f"{d}/test", exist_ok=True)
    with open(f"{d}/test/manifest.yaml", "w") as f:
        yaml.dump(pack, f)
    registry = PackRegistry(d)
    registry.load_all()
    return registry


@pytest.fixture
def relations(query_registry):
    # Core can declare the same predicate with different endpoints and cardinality.
    return [r for r in query_registry.list_relations() if r["pack"] == "test"]


class TestListRelations:
    def test_returns_predicate_and_mechanism(self, relations):
        assert len(relations) == 2
        for r in relations:
            assert "predicate" in r
            assert "fromKind" in r
            assert "toKind" in r
            assert "mechanism" in r
            assert "pack" in r
            assert r["pack"] == "test"

    def test_returns_correct_predicates(self, relations):
        predicates = {r["predicate"] for r in relations}
        assert predicates == {"addresses", "competesWith"}

    def test_returns_correct_mechanisms(self, relations):
        mechanisms = {r["mechanism"] for r in relations}
        assert mechanisms == {"IMPL", "NAND"}

    def test_includes_cardinality_when_present(self, relations):
        addr = [r for r in relations if r["predicate"] == "addresses"][0]  # noqa: RUF015
        assert addr["cardinality"] == "one_to_many"
        comp = [r for r in relations if r["predicate"] == "competesWith"][0]  # noqa: RUF015
        assert "cardinality" not in comp

    def test_includes_semantics_and_near_misses_when_present(self, relations):
        addr = [r for r in relations if r["predicate"] == "addresses"][0]  # noqa: RUF015
        assert addr["semantics"] == "addresses"
        assert addr["nearMisses"] == ["supports"]
        comp = [r for r in relations if r["predicate"] == "competesWith"][0]  # noqa: RUF015
        assert "semantics" not in comp
        assert "nearMisses" not in comp


# ── Relation write-path verdicts (#2766) ──────────────────────────────────

def _verdict_registry(tmp_path, relations):
    """A one-pack registry carrying `relations`, for the verdict tests."""
    d = str(tmp_path / "packs")
    pack = {
        "namespace": "test",
        "name": "Test Pack",
        "version": "1.0.0",
        "tier": "free",
        "description": "verdict fixture",
        "ontology": {
            "extends": "core",
            "objectKinds": ["issue"],
            "relations": relations,
        },
    }
    os.makedirs(f"{d}/test", exist_ok=True)
    with open(f"{d}/test/manifest.yaml", "w") as f:
        yaml.dump(pack, f)
    registry = PackRegistry(d)
    registry.load_all()
    return registry


class TestRelationWriteVerdict:
    """The three verdicts, on fixtures — `predicate-not-in-allowlist` is the
    state the guard exists to make loud (declared but nothing can write it)."""

    def test_operator_path_is_writable(self):
        from tortoise.pack_registry import relation_write_verdict

        verdict, paths = relation_write_verdict(
            {"predicate": "groundedIn", "mechanism": "IMPL"})
        assert verdict == "writable"
        assert paths == ("operator",)

    def test_structural_path_is_writable_without_a_mechanism(self):
        """Old-format relations have no mechanism; a structural predicate is
        still a real write path (create_edge)."""
        from tortoise.pack_registry import relation_write_verdict

        verdict, paths = relation_write_verdict({"predicate": "hasPart"})
        assert verdict == "writable"
        assert paths == ("structural",)

    def test_structural_leg_counts_every_writer(self):
        """#8285 review P1: the `structural` leg must cover EVERY structural
        writer, not just `create_edge`'s set.

        `aboutPoint` is written by `create_about_edge` and `extractedFrom` by
        `sdk.ingest`; both are declarable with zero validation errors, so
        reporting them `predicate-not-in-allowlist` asserted a runtime the
        code contradicts. Before this fix the resolver read only
        `_VALID_EDGE_PREDICATES` (neither predicate is in it) and this fails.
        """
        from tortoise.pack_registry import relation_write_verdict

        for predicate in ("aboutPoint", "extractedFrom"):
            verdict, paths = relation_write_verdict({"predicate": predicate})
            assert verdict == "writable", (predicate, verdict)
            assert paths == ("structural",), (predicate, paths)

    def test_structural_leg_is_the_union_of_the_writers_sets(self):
        """Drift guard: the verdict must answer from the union of the writers'
        sets, so a predicate added to any single writer cannot be reported as
        unwritable again.

        Asserting the whole union (not just the two known misses) is what makes
        this fail on the pre-fix code for the right reason and keeps holding as
        the writers grow.
        """
        from tortoise.pack_registry import relation_write_verdict
        from tortoise.projection.edges import (
            _VALID_EDGE_PREDICATES,
            STRUCTURAL_REL_LABELS,
            STRUCTURAL_WRITE_PREDICATES,
        )

        # The union is exactly the writers' structural vocabulary.
        assert (
            _VALID_EDGE_PREDICATES | set(STRUCTURAL_REL_LABELS)
        ) == STRUCTURAL_WRITE_PREDICATES
        # ... and every member answers `writable` / `structural`.
        for predicate in sorted(STRUCTURAL_WRITE_PREDICATES):
            verdict, paths = relation_write_verdict({"predicate": predicate})
            assert verdict == "writable", (predicate, verdict)
            assert paths == ("structural",), (predicate, paths)
        # A predicate outside every writer is still reported — the union does
        # not turn the verdict permissive.
        assert relation_write_verdict({"predicate": "blocks"})[0] == \
            "predicate-not-in-allowlist"

    def test_declaration_only_is_reported_and_silent(self):
        from tortoise.pack_registry import relation_write_verdict

        verdict, paths = relation_write_verdict(
            {"predicate": "funds", "declarationOnly": True})
        assert verdict == "declaration-only"
        assert paths == ()

    def test_no_write_path_without_the_marker_is_not_in_allowlist(self):
        from tortoise.pack_registry import relation_write_verdict

        verdict, paths = relation_write_verdict({"predicate": "blocks"})
        assert verdict == "predicate-not-in-allowlist"
        assert paths == ()

    def test_declaration_only_defaults_off(self):
        """Absence of the marker must not silently count as declaration-only."""
        from tortoise.pack_registry import relation_write_verdict

        assert relation_write_verdict(
            {"predicate": "blocks", "declarationOnly": False}
        )[0] == "predicate-not-in-allowlist"

    def test_no_path_warns_at_pack_load(self, tmp_path, caplog):
        import logging

        with caplog.at_level(logging.WARNING, logger="tortoise.pack_registry"):
            reg = _verdict_registry(tmp_path, [{
                "predicate": "blocks", "from": "Object", "to": "Object",
            }])
        assert "test" in reg.packs, reg.errors
        assert "the declaration binds no write path" in caplog.text
        assert "'blocks'" in caplog.text
        # The message names both routes out, so the author is not left stuck.
        assert "declarationOnly: true" in caplog.text
        assert "mechanism" in caplog.text
        # #8285 P1: the verdict is a DECLARATION check, not a runtime refusal.
        # `create_operator` accepts any label (warn-not-block, #1934) — measured
        # on 2026-10-02, #2766 — so the warning must not claim the runtime
        # refuses or drops the edge (that is the false claim this pins against).
        assert "warn-not-block" in caplog.text
        assert "declaration gap" in caplog.text
        assert "no runtime write path" not in caplog.text
        assert "silently drop" not in caplog.text

    def test_declaration_only_marker_loads_without_the_warning(self, tmp_path, caplog):
        import logging

        with caplog.at_level(logging.WARNING, logger="tortoise.pack_registry"):
            reg = _verdict_registry(tmp_path, [{
                "predicate": "funds", "from": "Object", "to": "Object",
                "declarationOnly": True,
            }])
        assert "test" in reg.packs, reg.errors
        assert "no runtime write path" not in caplog.text
        assert "has no effect" not in caplog.text
        # ... and the discoverable API reports the author's choice, not a defect.
        rows = [r for r in reg.list_relations() if r["pack"] == "test"]
        assert [r["write_verdict"] for r in rows] == ["declaration-only"]

    def test_declaration_only_on_a_writable_relation_has_no_effect(self, caplog):
        """A marker the runtime contradicts must not pass in silence."""
        import logging

        registry = PackRegistry("/tmp/nonexistent")
        with caplog.at_level(logging.WARNING, logger="tortoise.pack_registry"):
            registry._validate({
                "namespace": "dev", "name": "Dev",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "relations": [{
                        "predicate": "hasPart", "from": "Object", "to": "Object",
                        "declarationOnly": True,
                    }],
                },
            })
        assert "has no effect" in caplog.text
        assert "structural" in caplog.text

    def test_declaration_only_must_be_a_boolean(self):
        registry = PackRegistry("/tmp/nonexistent")
        errors = registry._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue"],
                "relations": [{
                    "predicate": "blocks", "from": "Object", "to": "Object",
                    "declarationOnly": "yes",
                }],
            },
        })
        assert any("'declarationOnly' must be a boolean" in e for e in errors), errors

    def test_list_relations_carries_the_verdict(self, relations):
        """The discoverable API must not assert a path the declaration does not
        bind."""
        assert {r["write_verdict"] for r in relations} == {"writable"}
        assert {tuple(r["write_paths"]) for r in relations} == {("operator",)}

    def test_shipped_catalog_reports_the_legacy_relations(self):
        """Regression pin on the real packs: the legacy `pm` rows are RESOLVED,
        not silenced (#11083).

        This pin used to assert the opposite — that all four `pm` rows
        (`blocks`, `partOfSprint`, `assignedTo`, `onBoard`) came back
        `predicate-not-in-allowlist`. #11083 resolved them under #2766's
        three-layer convention: three gain a `mechanism` + a canonical meaning
        (so they bind the operator/structural write path), and `onBoard` — a
        VIEW over cards, recomputed from `cardMoved` — keeps its declaration
        with `declarationOnly: true` and a printed reason.

        What must stay true, and is asserted here:
          * the declared POPULATION does not shrink to make the count green
            (36 relations before and after — nothing deleted, #11083 Target);
          * no shipped row is `predicate-not-in-allowlist` — the state #2766
            calls "the declaration gap" must be empty in the shipped catalog;
          * the one acknowledged declaration is `onBoard`, and it carries the
            reason the census prints (`declarationOnlyReason`).
        """
        from tortoise.pack_registry import (
            RELATION_WRITE_VERDICTS,
            default_packs_dir,
        )

        reg = PackRegistry(default_packs_dir())
        reg.load_all()
        relations = reg.list_relations()
        # Every verdict is one the schema declares — the vocabulary is closed.
        assert {r["write_verdict"] for r in relations} <= set(RELATION_WRITE_VERDICTS)
        # ⛔ 43 -> 42 IS A NAMED COLLAPSE, not a deletion to make counts green
        # (2026-12-08, owner ruling): `product-strategy:competesWith` and
        # `product-strategy:options` were ONE relation wearing two names — a set
        # whose members exclude each other — and they are now the single
        # declaration-only row `product-strategy:mutuallyExclusive`. The charge is
        # still the SET's, never a pair's, so the row still binds no mechanism.
        # 42 -> 43 IS A NAMED ADDITION (#15684, owner ruling 2026-12-09):
        # `product-strategy:realises` (feature -> capability), the edge that keeps
        # a capability distinct from the feature implementing it.
        # 43 -> 45 IS ALSO NAMED (#15643): TWO new product-strategy declarations,
        # `component —realises→ capability` (the ruled semantics: the concrete thing
        # realises the capability it embodies — it named `feature` until this change
        # re-pointed it; #15684 had made `capability` its own kind) and `component —hasPart→ interface`
        # (the ruling's own words: an interface is "a part of a component", never
        # a peer). They exist so the two kinds that replace `architecture` are
        # connectable rather than island objects.
        # 45 -> 44 IS A NAMED COLLAPSE (#16665): `dev:doraMetric --addresses--> core:goal`
        # duplicated and inverted the declared `core:goal --measuredBy--> core:indicator`
        # (`dev:doraMetric` is a subclass of `core:indicator`, so the goal's
        # `measuredBy` already covers it). The rest of the pack relations are
        # unchanged; the count moved with the duplicate's retirement.
        # 44 -> 128 IS A PRE-EXISTING COUNT MOVE (not this change):
        # `list_relations()` now includes the 18 core `CORE_RELATIONS` rows in
        # addition to the pack declarations (measured on origin/main: 128).
        # 128 -> 131 IS A NAMED ADDITION (#16871): finance adds
        # `finance:revenueStream —measuredBy→ core:indicator` and
        # `finance:revenueStream —hasTarget→ core:target`; gtm adds
        # `gtm:deal —addresses→ product-strategy:customerSegment`.
        # 131 -> 135 IS A NAMED ADDITION: finance adds
        # `finance:revenueStream —ownedBy→ Subject` and
        # `product-strategy:product —produces→ finance:revenueStream`;
        # product-strategy adds `core:risk —related→ core:goal` and
        # `core:risk —related→ product-strategy:product`.
        # 135 -> 147 IS A NAMED MOVE (PR #17016, #11656 Option A + cross-pack hygiene):
        # moved 4 Core<->Core duplicates out of `dev`, moved `core:risk -> core:goal`
        # to CORE_RELATIONS, added `core:WorkItem -> core:goal` (`addresses`) and
        # `core:goal -> core:goal` (`dependsOn`) to CORE_RELATIONS, and added
        # cross-pack/spine bridges across `product-strategy`, `dev`, `gtm`, and `pm`.
        # 151 -> 152 IS A NAMED ADDITION (#17439): `core:WorkItem -> core:WorkItem`
        # `dependsOn` in CORE_RELATIONS for WorkItem prerequisite DAGs.
        # 152 -> 155 IS A NAMED ADDITION (#17676): product-strategy declares
        # `product —hasPart→ component`, `product —hasPart→ interface`, and
        # `product —hasPart→ core:workflow` so product composition has declared
        # pairs (the legacy `architecture` alias resolves through `component`).
        # 155 -> 163 IS A NAMED ADDITION (#18054): finance declares
        # `finance:fundingAgreement` (`grantedBy → Subject`, `ownedBy → Subject`,
        # `funds → core:Project`, `addresses → core:goal`); venture adds
        # `venture:fundingAgreement` (`grantedBy → Subject`, `ownedBy → Subject`,
        # `addresses → core:goal`) and `venture:program —addresses→ core:goal`.
        # A FURTHER drop would be a deletion; a rise is a new declaration that must
        # be named here.
        assert len(relations) == 163, (
            "the declared relation population must not be reduced by deleting "
            "a declaration to make the verdict counts green, got "
            f"{len(relations)} — 36 before #11001's KIN-2 three goal "
            "connections, 39 after, 42 after #7860's goal-measurement spine "
            "(`dev:measuredBy` + `dev:hasTarget` ×2), 43 after #15195 added the "
            "declaration-only choice-set row, 42 since the 2026-12-08 collapse "
            "merged `competesWith`+`options` into `mutuallyExclusive`, 43 "
            "since #15684 added `product-strategy:realises` (feature -> "
            "capability), 45 since #15643 added `component —realises→ "
            "capability` and `component —hasPart→ interface`, and 148 with "
            "product-strategy `product -> product` `hasPart` for bundles, "
            "151 with #17200 WorkItem, plan and experiment testing a statement, "
            "152 with #17439 WorkItem -> WorkItem dependsOn, 155 with #17676 "
            "product -> component/interface/core:workflow hasPart, 163 with "
            "#18054 finance/venture fundingAgreement & venture:program bridges"
        )
        reported = {
            (r["pack"], r["predicate"])
            for r in relations
            if r["write_verdict"] == "predicate-not-in-allowlist"
        }
        assert reported == set(), reported
        acknowledged = {
            (r["pack"], r["predicate"])
            for r in relations
            if r["write_verdict"] == "declaration-only"
        }
        # `pm:onBoard` (#11083) plus #15195's ONE choice-set word (2026-12-08:
        # `competesWith` + `options` collapsed into `mutuallyExclusive`, because
        # they were the same relation wearing two names): a charged set labels its
        # pair operators with the SET's word, so the word must stay DECLARED (else
        # every set write carries `undeclared_relation`) while binding no mechanism
        # (else the pair path would get the exclusion mechanically, which is the
        # defect #15195 removes).
        assert acknowledged == {
            ("pm", "onBoard"),
            ("product-strategy", "mutuallyExclusive"),
        }, acknowledged
        for pack, predicate in sorted(acknowledged):
            row = next(
                r for r in relations
                if r["pack"] == pack and r["predicate"] == predicate
            )
            assert row.get("declarationOnlyReason"), (
                "`declarationOnly: true` without a printable reason is a "
                f"SILENCER, not a disposition (#11083 R7): {pack}:{predicate}"
            )
            assert "mechanism" not in row, (
                f"{pack}:{predicate} still binds a mechanism — a declared "
                "mechanism gates the write path, which is the binding #15195 "
                "removed"
            )

        # ⛔ The DOMAIN WORDS must SURVIVE. #2766's convention — restated as the
        # owner's ruling for these exact rows (#11083 comment 6714848519,
        # 2026-11-08) — is "keep each domain word as the **label**, give it the
        # canonical layer-2 meaning, and it becomes writable". A rename to the
        # meaning's own name DELETES a word: `CORE_OPERATOR_LABELS` unions
        # `SEMANTICS_VALUES` with each pack's `relations[].predicate`, so a caller
        # (or the extractor) emitting `blocks` would hit `undeclared_relation` and
        # be told to use a different word. This assertion used to work; it was
        # rewritten to population COUNTS, which cannot see a rename — and the
        # rename then landed with nothing red anywhere in the tree.
        pm_rows = {r["predicate"]: r for r in relations if r["pack"] == "pm"}
        # The four original pm domain words plus the three canonical-meaning
        # rows the pm manifest declares for core object kinds (`hasPart`,
        # `addresses`, `ownedBy`) — measured off the shipped manifest.
        assert set(pm_rows) == {
            "blocks", "partOfSprint", "assignedTo", "onBoard",
            "hasPart", "addresses", "ownedBy"}, (
            "a `pm` domain word was deleted or renamed — the ruling keeps every "
            f"label and changes only its MEANING, got {sorted(pm_rows)}")
        assert pm_rows["blocks"]["semantics"] == "dependsOn"
        assert pm_rows["blocks"]["effective_direction"] == "<-", (
            "'A blocks B' means B depends on A — the ruled direction flip; "
            "`dependsOn`'s table default `->` transfers confidence "
            "blocker→blocked, the inverse of the truth")
        assert pm_rows["partOfSprint"]["semantics"] == "hasPart"
        assert pm_rows["assignedTo"]["semantics"] == "managedBy"

        # ⛔ #11083's two new discoverable cells, which nothing read. Deleting
        # `entry["effective_direction"]` (or `entry["direction"]`) from
        # `list_relations()` reddened NOTHING before this assertion — on the cell
        # the module comment calls the one that keeps "the discoverable API" from
        # asserting a relation is bound to a sense its declaration does not bind.
        holds = next(
            r for r in relations
            if (r["pack"], r["predicate"]) == ("venture", "holds")
        )
        assert holds["direction"] == "<-", (
            "the DECLARED per-edge sense (ruling (c)) is not surfaced")
        assert holds["effective_direction"] == "<-", (
            "the resolved sense is not surfaced — or it let `ownedBy`'s table "
            "default `->` outrank the declaration")


class TestListConnectors:
    def test_returns_source_and_config(self, query_registry):
        connectors = query_registry.list_connectors()
        assert len(connectors) == 1
        c = connectors[0]
        assert c["source"] == "github"
        assert c["pack"] == "test"
        assert c["entrypoint"] == "connectors.github:GitHubConnector"
        assert "api_key" in c["required_config"]

    def test_required_config_is_list(self, query_registry):
        connectors = query_registry.list_connectors()
        assert isinstance(connectors[0]["required_config"], list)


class TestListTools:
    def test_returns_name_and_params(self, query_registry):
        tools = query_registry.list_tools()
        assert len(tools) == 1
        t = tools[0]
        assert t["name"] == "analyze"
        assert t["pack"] == "test"
        assert t["description"] == "Analyze code"
        assert "params" in t
        assert t["params"]["depth"]["type"] == "integer"


class TestRegisterKinds:
    def test_idempotent_same_counts_every_call(self, query_registry):
        """register_kinds returns consistent counts — safe to call multiple times."""
        first = query_registry.register_kinds()
        assert first["registered"] > 0
        assert first["skipped"] == 0

        second = query_registry.register_kinds()
        # Second call returns same registered count (no cross-call dedup),
        # but method is still safe/idempotent — no side effects.
        assert second["registered"] == first["registered"]
        assert second["skipped"] == 0

    def test_counts_match_expected_kinds(self, query_registry):
        """Two objectKinds declared → 2 registered."""
        result = query_registry.register_kinds()
        assert result["registered"] == 2  # issue, code
        assert result["skipped"] == 0


# ── Cross-pack ref validation ──────────────────────────────────────────────

class TestCrossPackRefs:
    """Test _validate_cross_pack_refs for fromKind/toKind resolution."""

    def test_from_kind_absent_namespace_is_unresolved_naming_the_pack(self, tmp_path):
        """#2781: an ABSENT namespace is a missing pack, not a typo — the pack
        loads and the reference is reported against the pack that is missing.
        (Pre-#2781 this isolated `dev`, which is how ONE absent pack took two
        or three others down with it.)"""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "nonexistent:kind",
                        "toKind": "dev:issue",
                        "mechanism": "IMPL",
                    }],
                },
            }, f)
        registry = PackRegistry(d)
        loaded = registry.load_all()
        assert loaded == 1
        assert not registry.errors
        assert "dev" in registry.packs
        msgs = registry.unresolved_refs["dev"]
        assert any("nonexistent" in m and "not loaded" in m for m in msgs), msgs
        assert any("does not resolve" in m for m in msgs), msgs

    def test_to_kind_absent_namespace_is_unresolved_naming_the_pack(self, tmp_path):
        """Same clause for toKind."""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "nonexistent:kind",
                        "mechanism": "IMPL",
                    }],
                },
            }, f)
        registry = PackRegistry(d)
        loaded = registry.load_all()
        assert loaded == 1
        assert not registry.errors
        assert any("nonexistent" in m and "not loaded" in m
                   for m in registry.unresolved_refs["dev"])

    def test_unknown_kind_inside_a_PRESENT_pack_is_still_fatal(self, tmp_path):
        """The typo guard #2781 must not weaken: when the NAMESPACE resolves and
        only the kind is wrong, the reference is a misspelling of a kind that a
        loaded pack declares — the referrer is isolated. `thing:isue` is not a
        missing pack named `thing`."""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/thing", exist_ok=True)
        with open(f"{d}/thing/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "thing",
                "name": "Thing",
                "ontology": {"extends": "core", "objectKinds": ["issue"]},
            }, f)
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["epic"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:epic",
                        "toKind": "thing:isue",
                        "mechanism": "IMPL",
                    }],
                },
            }, f)
        registry = PackRegistry(d)
        loaded = registry.load_all()
        assert loaded == 1 and "thing" in registry.packs
        assert "dev" not in registry.packs
        assert any("thing:isue" in e and "does not resolve" in e
                   for e in registry.errors["dev"])
        assert "dev" not in registry.unresolved_refs

    def test_absent_namespace_reports_the_closest_loaded_pack(self, tmp_path):
        """The diagnostic is actionable: a near-miss namespace names the pack
        the author probably meant."""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "deve:issue",
                        "toKind": "dev:issue",
                        "mechanism": "IMPL",
                    }],
                },
            }, f)
        registry = PackRegistry(d)
        registry.load_all()
        assert any("did you mean 'dev'" in m
                   for m in registry.unresolved_refs["dev"])

    def test_declared_dependency_absent_is_reported_and_pack_stays_loaded(self, tmp_path):
        """#2781 indicator 3 — `depends_on` has a CONSUMER. A declared
        dependency that is not loaded is reported against the declaring pack,
        naming the missing pack; the declaring pack still loads (indicator 2)."""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/isolated", exist_ok=True)
        with open(f"{d}/isolated/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "isolated",
                "name": "Isolated",
                "ontology": {"extends": "core", "objectKinds": ["note"]},
                "depends_on": ["hr"],
            }, f)
        registry = PackRegistry(d)
        loaded = registry.load_all()
        assert loaded == 1
        assert not registry.errors
        msgs = registry.unresolved_refs["isolated"]
        assert any("'hr'" in m and "not loaded" in m for m in msgs), msgs

    def test_declared_dependency_present_reports_nothing(self, tmp_path):
        """A satisfied `depends_on` is silent — the check must not cost the
        catalog anything."""
        d = str(tmp_path / "packs")
        for ns in ("hr", "fund"):
            os.makedirs(f"{d}/{ns}", exist_ok=True)
            with open(f"{d}/{ns}/manifest.yaml", "w") as f:
                yaml.dump({
                    "namespace": ns,
                    "name": ns,
                    "ontology": {"extends": "core", "objectKinds": ["thing"]},
                    "depends_on": ["hr"] if ns == "fund" else [],
                }, f)
        registry = PackRegistry(d)
        assert registry.load_all() == 2
        assert not registry.errors and not registry.unresolved_refs

    def test_depends_on_must_be_a_list_of_non_empty_strings(self, tmp_path):
        """Shape guard: `depends_on: pm` (a bare string) would otherwise iterate
        as characters and report a dependency on 'p'."""
        registry = PackRegistry("/tmp/nonexistent")
        for bad in ("pm", ["pm", ""], [7], [None]):
            errors = registry._validate({
                "namespace": "x", "name": "X",
                "ontology": {"extends": "core", "objectKinds": ["thing"]},
                "depends_on": bad,
            })
            assert any("depends_on must be a list" in e for e in errors), (bad, errors)
        assert registry._validate({
            "namespace": "x", "name": "X",
            "ontology": {"extends": "core", "objectKinds": ["thing"]},
            "depends_on": None,
        }) == []

    def test_core_prefixed_typo_stays_fatal_even_with_a_missing_dep(self, tmp_path):
        """A `core:` ref never names a pack, so a declared-but-absent dependency
        must not excuse a core-kind typo."""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "kindDefs": {"issue": {"nearMisses": ["core:NotAKind"]}},
                },
                "depends_on": ["hr"],
            }, f)
        registry = PackRegistry(d)
        assert registry.load_all() == 0
        assert any("core:NotAKind" in e for e in registry.errors["dev"])

    def test_bare_ref_unresolvable_without_a_missing_dep_is_fatal(self, tmp_path):
        """A bare name with no declared-but-absent dependency has no evidence
        that a pack is missing — it stays a typo, and the pack is isolated."""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "kindDefs": {"issue": {"nearMisses": ["gadget"]}},
                },
            }, f)
        registry = PackRegistry(d)
        assert registry.load_all() == 0
        assert any("nearMisses target 'gadget'" in e
                   for e in registry.errors["dev"])

    def test_bare_ref_is_reported_when_a_declared_dep_is_absent(self, tmp_path):
        """The OTHER half of the clause: the same bare name is a reported gap
        (not a typo) once the pack declares a dependency it does not have — that
        declaration is what makes `depends_on` do work."""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "kindDefs": {"issue": {"nearMisses": ["gadget"]}},
                },
                "depends_on": ["hr"],
            }, f)
        registry = PackRegistry(d)
        assert registry.load_all() == 1
        assert not registry.errors
        assert any("nearMisses target 'gadget'" in m
                   for m in registry.unresolved_refs["dev"])

    def test_relation_near_miss_on_an_absent_pack_is_reported_not_fatal(
            self, tmp_path):
        """#9663: a RELATION `nearMisses` target resolves through the SAME #2781
        gate the relation endpoints use.

        A pack may legitimately name another pack's PREDICATE as the sibling it
        is confused with (`constrainedBy` vs venture's `gatedBy`). Before this,
        relation `nearMisses` wrote straight to `self.errors` — so a pack that
        declared the dependency was ISOLATED for it, and `unresolved_refs`
        stayed empty: the whole pack was dropped with no diagnostic naming the
        pack to install. Measured on the shipped catalog with `venture` removed,
        `portfolio` was dropped and `unresolved_refs` was `{}`.
        """
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "dev:issue",
                        "mechanism": "IMPL",
                        "nearMisses": ["gatedBy"],
                    }],
                },
                "depends_on": ["hr"],
            }, f)
        registry = PackRegistry(d)
        assert registry.load_all() == 1
        assert not registry.errors
        assert any("nearMisses target 'gatedBy'" in m
                   for m in registry.unresolved_refs["dev"])
        assert any("hr" in m for m in registry.unresolved_refs["dev"])

    def test_relation_near_miss_typo_without_a_dep_stays_fatal(self, tmp_path):
        """The typo guard is NOT weakened by the #2781 routing: an unknown
        predicate with no declared-but-absent dependency has no evidence that a
        pack is missing, so the pack is still isolated."""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "dev:issue",
                        "mechanism": "IMPL",
                        "nearMisses": ["gadget"],
                    }],
                },
            }, f)
        registry = PackRegistry(d)
        assert registry.load_all() == 0
        assert any("nearMisses target 'gadget'" in e
                   for e in registry.errors["dev"])

    def test_a_namespaced_near_miss_is_fatal_even_without_the_sibling(
            self, tmp_path):
        """A NAMESPACED relation `nearMisses` target is fatal while predicates
        and semantics values are declared BARE (the #2030 contract).

        The #2781 gate is right for a bare ref: the pack may legitimately be
        naming a SIBLING pack's predicate, so an absent `hr` explains `gatedBy`
        away as "install pack 'hr'". A namespaced target matches no predicate or
        semantics value a bare-conforming catalog declares, so that advice cannot
        make it resolve — and once `pack validate` reads `unresolved_refs` into
        its verdict (#9663) the advice would also turn a TYPO into an
        installable, fixable gap.

        `bare_only=True` at that one call site keeps it fatal. FAIL-ON: drop
        that argument and this pack LOADS (0 → 1) with the ref filed as a
        survivable gap; the bare case above must keep loading, so the guard
        narrows nothing else.

        The one escape is a pack that itself declares a namespaced PREDICATE
        (`_validate` only checks `pred[0].islower()`, so one is accepted and
        then resolves such a ref). No shipped pack does; rejecting one is a
        behaviour change filed as #9760. Do not restate this docstring as
        "in every catalog" — measured false on such a catalog.
        """
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "dev:issue",
                        "mechanism": "IMPL",
                        # `venture` is absent from this catalog, and it would
                        # not help if it were present.
                        "nearMisses": ["venture:holds"],
                    }],
                },
                "depends_on": ["venture"],
            }, f)
        registry = PackRegistry(d)
        assert registry.load_all() == 0, registry.unresolved_refs
        assert any("nearMisses target 'venture:holds'" in e
                   for e in registry.errors["dev"])
        assert "dev" not in registry.packs

    # ── #2781 regression: the shipped catalog must not cascade ──────────

    @pytest.mark.parametrize("victim", ["project-management", "product-strategy"])
    def test_dropping_one_catalog_pack_does_not_drop_its_referrers(
            self, tmp_path, victim):
        """The failure the issue names, pinned on the REAL catalog.

        Pre-#2781, dropping `project-management` (namespace `pm`) removed 3 of
        the 5 starter packs — `dev` and `product-strategy` went with it — because
        an unresolvable cross-pack reference ISOLATED the referring pack, and
        the isolation then cascaded through the fixpoint. Dropping
        `product-strategy` did the same to `dev` and `marketing`.

        Post-#2781 every other pack still loads: the absent one is reported
        against its referrers by name, and nothing is isolated.
        """
        import shutil

        src = Path(__file__).resolve().parent.parent / "packs"
        packs = tmp_path / "packs"
        shutil.copytree(src, packs,
                        ignore=shutil.ignore_patterns("_template"))
        shutil.rmtree(packs / victim)
        registry = PackRegistry(str(packs))
        loaded = registry.load_all()
        survivors = {"agent-ops", "dev", "marketing", "pm", "product-strategy"}
        survivors.discard({"project-management": "pm",
                           "product-strategy": "product-strategy"}[victim])
        assert not registry.errors, registry.errors
        assert survivors <= set(registry.packs), (
            f"dropping {victim} cascaded: loaded={sorted(registry.packs)}")
        assert loaded == len(registry.packs)
        # Every remaining pack is still addressable by kind expansion.
        assert "dev:issue" in registry._all_known_kinds()
        assert registry.expand_kind("dev:issue")

    def test_valid_cross_pack_ref_no_error(self, tmp_path):
        """dev:issue → product-strategy:feature (both exist) → no error."""
        d = str(tmp_path / "packs")
        # Pack 1: dev (declares dependency on product-strategy for its cross-pack relation)
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "depends_on": ["product-strategy"],
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "product-strategy:feature",
                        "mechanism": "IMPL",
                    }],
                },
            }, f)
        # Pack 2: product-strategy
        os.makedirs(f"{d}/product-strategy", exist_ok=True)
        with open(f"{d}/product-strategy/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "product-strategy",
                "name": "Product Strategy",
                "ontology": {"extends": "core", "objectKinds": ["feature"]},
            }, f)
        registry = PackRegistry(d)
        loaded = registry.load_all()
        assert loaded == 2
        assert registry.errors == {}, f"Unexpected cross-pack ref errors: {registry.errors}"

    def test_relation_near_misses_unresolvable_target_error(self, tmp_path):
        """A nearMisses target that is no predicate and no semantics → error."""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "dev:issue",
                        "mechanism": "IMPL",
                        "nearMisses": ["noSuchPredicate"],
                    }],
                },
            }, f)
        registry = PackRegistry(d)
        registry.load_all()
        assert any(
            "nearMisses target 'noSuchPredicate'" in e
            for e in registry.errors.get("dev", [])
        )

    def test_relation_near_misses_resolves_to_semantics(self, tmp_path):
        """A nearMisses target may be another semantics value."""
        d = str(tmp_path / "packs")
        os.makedirs(f"{d}/dev", exist_ok=True)
        with open(f"{d}/dev/manifest.yaml", "w") as f:
            yaml.dump({
                "namespace": "dev",
                "name": "Development",
                "ontology": {
                    "extends": "core",
                    "objectKinds": ["issue"],
                    "relations": [{
                        "predicate": "addresses",
                        "fromKind": "dev:issue",
                        "toKind": "dev:issue",
                        "mechanism": "IMPL",
                        "nearMisses": ["mutuallySupportive"],
                    }],
                },
            }, f)
        registry = PackRegistry(d)
        registry.load_all()
        assert not any(
            "nearMisses" in e for e in registry.errors.get("dev", [])
        )


# ── #11000 — the kind expansion table: superclass + CORE hierarchy ──────────
#
# TWO independent defects lived in `_build_kind_expansions`, and each one is
# pinned separately below so neither can be "fixed" by accident and neither can
# regress behind the other's green:
#
#   Leg A — a pack child never expanded to its declared `subclassOf` parent.
#           The loop bound `parent` and never read it (the B007
#           unused-loop-variable suppression was the tell) while the comment above it claimed "children also expand to
#           parent". Measured at 86aaef8f0271: `expand_kind("dev:issue")` →
#           `['dev:issue', 'pm:issue']` (the `equivalentTo` peer only), and
#           `expand_kind("dev:bug")` → `['dev:bug']`.
#
#   Leg B — the CORE hierarchy (ONTOLOGY §6) was never a source for the table at
#           all. `get_subclasses` read only pack-declared `kind_subclasses`, so
#           `expand_kind("Object") == ["Object"]` and `get_subclasses("Subject")
#           == []` while §6 declares 17 Object subclasses and 6 Subject ones.
#           This is a hard dependency of #11656, whose gate must accept a
#           declared `toKind: Subject` as "a Subject or any subtype".
#
# Population is always DERIVED (from the loaded registry, from §6/§5 parsed out
# of the doc, or from the registry's own declarations) — never a hand-copied
# list — so a new pair or a new kind joins the pin automatically instead of
# silently leaving coverage.

_S6_SECTION = "## §6. Subclass Model"


def _ontology_s6_table() -> dict[str, str]:
    """ONTOLOGY §6's "Core subclasses (no pack needed)" table → {parent: cell}.

    Parsed from the doc rather than restated, so a §6 edit that the code does not
    follow reds here instead of drifting silently. The doc is owner-gated
    (`CRITICAL RULE` at its head), which is exactly why the CODE is pinned to it
    rather than the other way round.
    """
    text = (REPO / "docs" / "ONTOLOGY.md").read_text(encoding="utf-8")
    section = text.split(_S6_SECTION, 1)[1]
    table: dict[str, str] = {}
    for line in section.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            if table:  # the table ended
                break
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 2:
            continue
        parent, children = cells[0], cells[1]
        if not parent or set(parent) <= set("-: ") or parent == "Parent":
            continue
        table[parent] = children
    return table


def _kinds_in_cell(cell: str) -> set[str]:
    return {tok for tok in cell.replace("*", "").replace("`", "")
            .replace(",", " ").split() if tok}


def _ontology_fenced(header: str) -> set[str]:
    """Parse a §5 vocabulary fenced block (comments and prose stripped)."""
    text = (REPO / "docs" / "ONTOLOGY.md").read_text(encoding="utf-8")
    after = text.split(header, 1)[1]
    block = after.split("```", 2)[1]
    block = block.split("\n", 1)[1] if "\n" in block else ""
    kinds: set[str] = set()
    for line in block.splitlines():
        line = line.split("#", 1)[0]
        kinds.update(tok for tok in line.replace(",", " ").split() if tok)
    return kinds


@pytest.fixture(scope="module")
def shipped() -> PackRegistry:
    """The 9 shipped packs, loaded once."""
    registry = PackRegistry(str(PACKS_DIR))
    assert registry.load_all() == 9, registry.errors
    assert not registry.errors, registry.errors
    return registry


def _phase3_effective_shipped_pairs(shipped: PackRegistry) -> list[tuple[str, str]]:
    """Derive active `(child, parent)` pairs from manifests + Phase 3 SKOS overrides."""
    from tortoise.skos_type_seeder import _SHIPPED_PARENT_OVERRIDES

    out: list[tuple[str, str]] = []
    for p in shipped.packs.values():
        ns = p.namespace
        # The union of the legacy `subclassOf` view and the shipped SKOS
        # overrides: `broader: core:Object` and a pack-parented broader
        # (`pm:issue → pm:card`, #16665) are native SKOS links that
        # `normalize_concepts_ontology` deliberately keeps out of the legacy
        # `subclassOf` map — their Phase-3 ruling lives in the override table.
        children = set(p.kind_subclasses) | {
            full.split(":", 1)[1] for full in _SHIPPED_PARENT_OVERRIDES
            if full.startswith(f"{ns}:")
        }
        for child in sorted(children):
            full = f"{ns}:{child}"
            override = _SHIPPED_PARENT_OVERRIDES.get(full)
            if override is not None:
                ov_parent = override[1].split(":", 1)[1] if override[1].startswith("core:") else override[1]
                out.append((full, ov_parent))
            elif child in p.kind_subclasses:
                out.append((full, p.kind_subclasses[child]))
    return out


_PHASE3_DETACHED_FROM_RAW = {
    ("dev:incident", "Problem"),
    ("dev:risk", "Problem"),
    ("product-strategy:feature", "WorkItem"),
    ("product-strategy:requirement", "WorkItem"),
}


class TestCoreHierarchy:
    """#11000 — the declared kind hierarchy actually reaches `expand_kind`."""

    # ── Leg A: pack child → its declared parent ──────────────────────────

    def test_every_declared_parent_is_in_its_child_expansion(self, shipped):
        """For EVERY active Phase-3 `(child, parent)` pair, the parent is in the child's bucket."""
        pairs = _phase3_effective_shipped_pairs(shipped)
        assert len(pairs) >= 17, f"declared subclassOf pairs went missing: {pairs}"
        assert len({c.split(":", 1)[0] for c, _ in pairs}) >= 2, pairs

        missing = [
            (child, parent, shipped.expand_kind(child))
            for child, parent in pairs
            if parent not in shipped.expand_kind(child)
        ]
        assert not missing, (
            "a declared `subclassOf` parent is absent from its child's expansion "
            "— the declaration is loaded and validated but widens nothing "
            f"(#11000 Leg A): {missing}")

        # Verify Owner Rulings 1-2 detachments explicitly:
        for detached, old_parent in sorted(_PHASE3_DETACHED_FROM_RAW):
            bucket = set(shipped.expand_kind(detached))
            assert old_parent not in bucket, (detached, old_parent, bucket)
            assert {"Object", "core:Object"} <= bucket

        # …and in the spelling rows are actually STORED under. The classifier's
        # candidate index spells core kinds `core:WorkItem` (extractor_v2
        # .CORE_OBJECT_KEYS) and the open doors accept that spelling, so a bucket
        # carrying only the bare form matches nothing on the `search`/object path.
        missing_core = []
        for child, parent in pairs:
            # A pack-parent chain (`pm:issue → pm:card → core:WorkItem`) is
            # already namespaced; only a bare core parent needs the `core:` leg.
            spelling = parent if ":" in parent else f"core:{parent}"
            if spelling not in shipped.expand_kind(child):
                missing_core.append((child, parent))
        assert not missing_core, (
            "the child's expansion carries the bare parent but not the parent's "
            "`core:` spelling, so a row stored under the classifier's spelling is "
            f"invisible: {missing_core}")

    def test_a_child_gains_only_its_own_parent(self, shipped):
        """…and NOT its parent's other children."""
        pairs = _phase3_effective_shipped_pairs(shipped)
        declared_parents = {parent for _, parent in pairs if parent != "Object"}
        assert declared_parents >= {"Project", "WorkItem", "Problem"}, declared_parents

        parent_of = {child: parent for child, parent in pairs}
        for root, kids in CORE_SUBCLASSES.items():
            for kid in kids:
                parent_of.setdefault(kid, root)

        def _ancestors(kind: str) -> set[str]:
            out: set[str] = set()
            cur = parent_of.get(kind)
            while cur and cur not in out:
                out.add(cur)
                cur = parent_of.get(cur)
            return out

        peers_of: dict[str, set[str]] = {}
        for p in shipped.packs.values():
            for kind, targets in p.kind_equivalences.items():
                src = f"{p.namespace}:{kind}"
                for tgt in targets:
                    peers_of.setdefault(src, set()).add(tgt)
                    peers_of.setdefault(tgt, set()).add(src)

        over_wide = []
        for full_child, parent in pairs:
            bucket = set(shipped.expand_kind(full_child))
            gained = (bucket - {full_child}) & declared_parents
            # A nested declared hierarchy (pm:issue → pm:card → core:WorkItem,
            # #16665) legitimately carries its parent's declared ancestors too —
            # and an equivalent peer's ancestors are this child's own ancestry
            # (dev:issue EXACT_MATCH pm:issue, whose parent is pm:card).
            allowed = {parent} if parent in declared_parents else set()
            allowed |= _ancestors(parent) & declared_parents
            for peer in peers_of.get(full_child, ()):
                allowed |= _ancestors(peer) & declared_parents
            if gained != allowed:
                over_wide.append((full_child, parent, sorted(gained), sorted(allowed)))
        assert not over_wide, (
            "a child's expansion names a declared parent that is not its own — "
            f"the widening copied the parent's bucket instead of its name: {over_wide}")

    # ── Leg B: the CORE hierarchy (ONTOLOGY §6) ────────────────────────

    def test_the_s6_core_table_matches_the_declared_parentage(self):
        """ONTOLOGY §6's rows ARE `CORE_SUBCLASSES` — parsed, not restated.

        The failure this prevents: the core parentage being a second, drifting
        copy of the §5 vocabulary. §6 is owner-gated (no edit without Daniel's
        approval of the exact change), so the CODE is pinned to the doc: a §6
        row that changes without the code following, or a code row edited without
        §6, reds here and names both sides.
        """
        table = _ontology_s6_table()

        # §6's row set is pinned EXACTLY, in both directions — a `>=` here would
        # let a NEW §6 row (say `Source`) land while this pin stayed green, which
        # is precisely the Leg-B failure mode (declared in the doc, absent from
        # `CORE_SUBCLASSES`, so it widens nothing). The two non-empty differences
        # that remain are today's deliberate exceptions, named:
        #   * `Document` — §6's row is the prose statement that a document is a
        #     `:Source`, not an Object subclass (§4.4), so there is no code row;
        #   * `Point` / `Event` — §6 has no row for either, so the code derives
        #     them from §5 (``CANONICAL_POINT_KINDS`` / ``CANONICAL_EVENT_KINDS``,
        #     pinned by `test_point_and_event_rows_are_the_s5_vocabularies`).
        # Giving §6 those rows is an ONTOLOGY edit, which is owner-gated
        # (`docs/ONTOLOGY.md` — no edit without Daniel's approval), so this pin
        # reports the gap rather than quietly diverging.
        assert set(table) - set(CORE_SUBCLASSES) == {"Document"}, (
            "ONTOLOGY §6 declares a core parentage the code does not carry: "
            f"{sorted(set(table) - set(CORE_SUBCLASSES))}")
        assert set(CORE_SUBCLASSES) - set(table) == {"Point", "Event"}, (
            "CORE_SUBCLASSES carries a row ONTOLOGY §6 does not declare: "
            f"{sorted(set(CORE_SUBCLASSES) - set(table))}")

        assert _kinds_in_cell(table["Object"]) == set(CORE_SUBCLASSES["Object"]), (
            "ONTOLOGY §6's Object row and CORE_SUBCLASSES['Object'] disagree: "
            f"doc-only={sorted(_kinds_in_cell(table['Object']) - set(CORE_SUBCLASSES['Object']))}, "
            f"code-only={sorted(set(CORE_SUBCLASSES['Object']) - _kinds_in_cell(table['Object']))}")
        assert _kinds_in_cell(table["Subject"]) == set(CORE_SUBCLASSES["Subject"]), (
            "ONTOLOGY §6's Subject row and CORE_SUBCLASSES['Subject'] disagree: "
            f"doc-only={sorted(_kinds_in_cell(table['Subject']) - set(CORE_SUBCLASSES['Subject']))}, "
            f"code-only={sorted(set(CORE_SUBCLASSES['Subject']) - _kinds_in_cell(table['Subject']))}")

        # §6 says Document is NOT a subclass of Object, and its row is prose
        # saying so — so `Document` must have no core children (its pack
        # subclasses still expand; see the next test).
        assert "not a subclass" in table["Document"].lower(), table["Document"]
        assert "Document" not in CORE_SUBCLASSES, CORE_SUBCLASSES.get("Document")

        # `Object` is the §5 object block, unchanged — the two constants must not
        # diverge now that one is derived from the other.
        assert set(CORE_SUBCLASSES["Object"]) == set(CANONICAL_OBJECT_KINDS)

    def test_the_two_spellings_of_one_kind_answer_a_read_the_same(self, shipped):
        """A bare short name carries its namespaced forms' WHOLE bucket.

        The failure this prevents: the widening reaching `dev:issue` but not the
        bare `issue` the same row can be stored under, so `query(kind="issue")`
        matches strictly less than `query(kind="dev:issue")` for one kind — the
        spelling asymmetry this PR removes for `core:`, left standing for the
        bare form. The population is derived (every namespaced kind in the loaded
        registry), so a new pack kind is covered without touching this test.
        """
        def bare_of(full: str) -> str:
            return full.split(":", 1)[1]

        narrower = []
        for full in shipped._kind_expansions:
            if ":" not in full:
                continue
            full_bucket = set(shipped.expand_kind(full))
            bare_bucket = set(shipped.expand_kind(bare_of(full)))
            if not full_bucket <= bare_bucket:
                narrower.append((full, bare_of(full),
                                 sorted(full_bucket - bare_bucket)))
        assert not narrower, (
            "a bare kind spelling answers NARROWER than its namespaced form, so "
            "one kind read two ways returns different sets: "
            f"{narrower[:10]}")

        # The measured symptoms, so a future reordering is caught by name.
        assert {"WorkItem", "core:WorkItem"} <= set(shipped.expand_kind("issue"))
        assert {"Project", "core:Project"} <= set(shipped.expand_kind("program"))
        # …and the bare form itself is still present (#6146) — the widening is
        # additive, never a replacement.
        assert "issue" in shipped.expand_kind("issue")

    def test_every_declared_parent_is_a_classifier_candidate(self, shipped):
        """The parent `expand_kind` widens to is one the classifier can emit.

        #11000's own indicator is that the index spec includes the parent for
        every declared `subclassOf` pair (issue #11000, Targets). `expand_kind`
        is not the only consumer of the hierarchy — the classifier's candidate
        index is the other — so this MEASURES the indicator instead of asserting
        it in prose, and names the one exception rather than claiming "no index
        edit is owed" in general.

        The exception: `product-strategy:architecture` → `Document`. `Document`
        is deliberately not in `CORE_SUBCLASSES` (a document is a `:Source`,
        §4.4) and is not a classifiable kind at all — a document is classified
        by its `documentKind` genre (§5), so no `core:Document` candidate exists
        or is owed. ⛔ #15643 deleted that pair with the kind, so the exception
        currently has an EMPTY population. `Document` therefore stays ALLOWED as
        the one documented exception rather than becoming a hard ban: a pack that
        legitimately declares a Document subclass must not red this pin with a
        message that reads as a regression. The CAPABILITY (a core ENTITY type
        accepted as a `subclassOf` parent, and expanding as a root) is pinned
        where a declaration exists for it — on the v3 format fixture,
        `tests/test_pack_kinds.py::TestCoreEntityExpansionFix::
        test_document_expands_architecture_subclass`.
        """
        spec = compile_kind_index_spec(packs_dir=PACKS_DIR)
        assert spec, "the classifier kind index came back empty"
        assert len(spec) > 50, sorted(spec)[:10]

        parents = {parent for p in shipped.packs.values()
                   for parent in p.kind_subclasses.values()}
        assert parents >= {"Project", "WorkItem", "Problem"}, parents

        missing = sorted(parent for parent in parents
                         if f"core:{parent}" not in spec)
        assert set(missing) <= {"Document"}, (
            "a declared `subclassOf` parent is not a classifier candidate, so a "
            "narrative of that kind can never be classified to it: "
            f"{missing}")
        assert not [k for k in spec if k.split(":", 1)[-1] == "Document"], (
            "`Document` became a classifiable kind — this pin, and the plan's "
            "`Document` exception, are stale")

    def test_the_subject_row_is_the_one_authority(self):
        """`CORE_SUBCLASSES['Subject']` is `kind_layers.subject_kind_names()`.

        The failure this prevents: a SECOND answer to "what is a §5 Subject
        kind". #9964 made `kind_layers` the one authority for the kind↔layer
        question; this row is spelled in `pack_registry` (importing that
        authority would pull `extractor_v2` onto the pack-load path), so the two
        are pinned together. A subject kind added to `extractor_v2.SUBJECTS` and
        not here would otherwise leave `expand_kind('Subject')` narrow with every
        test green.
        """
        from tortoise.kind_layers import subject_kind_names

        declared = {k.split(":", 1)[1] if k.startswith("core:") else k
                    for k in subject_kind_names()}
        assert declared, "the subject vocabulary came back empty — pin is vacuous"
        assert set(CORE_SUBCLASSES["Subject"]) == declared, (
            "the Subject hierarchy diverged from kind_layers.subject_kind_names(): "
            f"code-only={sorted(set(CORE_SUBCLASSES['Subject']) - declared)}, "
            f"authority-only={sorted(declared - set(CORE_SUBCLASSES['Subject']))}")

    def test_point_and_event_rows_are_the_s5_vocabularies(self):
        """§6 has no Point/Event row, so they follow §5 — and the gap is NAMED.

        The failure this prevents: silently inheriting a wider or narrower set
        than §5 declares. §5's point block carries eleven names while the
        pack-facing set carries nine; the two extra (`humanApproval`, `event`)
        are the #1013 option-B gate-only exception, pinned here as an EXACT
        difference so a third name cannot join it unnoticed.
        """
        assert set(CORE_SUBCLASSES["Point"]) == set(CANONICAL_POINT_KINDS), (
            f"Point row drifted: {sorted(set(CORE_SUBCLASSES['Point']) ^ set(CANONICAL_POINT_KINDS))}")
        assert set(CORE_SUBCLASSES["Event"]) == set(CANONICAL_EVENT_KINDS), (
            f"Event row drifted: {sorted(set(CORE_SUBCLASSES['Event']) ^ set(CANONICAL_EVENT_KINDS))}")

        s5_point = _ontology_fenced("### Point Kind Vocabulary (core)")
        assert s5_point, "the §5 point block parsed empty — pin is vacuous"
        assert s5_point - set(CORE_SUBCLASSES["Point"]) == {"humanApproval", "event"}, (
            "the §5-point-vs-hierarchy gap is no longer exactly the two documented "
            f"gate-only kinds (#1013 option B): {sorted(s5_point - set(CORE_SUBCLASSES['Point']))}")
        s5_event = _ontology_fenced("### Event Kind Vocabulary (core)")
        assert s5_event, "the §5 event block parsed empty — pin is vacuous"
        assert s5_event == set(CORE_SUBCLASSES["Event"]), (
            f"§5's event block and the Event row disagree: {sorted(s5_event ^ set(CORE_SUBCLASSES['Event']))}")

    def test_core_roots_expand_to_their_core_subclasses(self, shipped):
        """`expand_kind(<core root>)` carries §6's/§5's children, in both spellings.

        The failure this prevents: the Leg-B half of the original defect —
        `expand_kind('Object') == ['Object']` and `get_subclasses('Subject') ==
        []` — returning. `#11656` reads this table to accept a declared
        `toKind: Subject` as "a Subject or any subtype"; an empty answer there
        turns every valid subject link into a false refusal.
        """
        for parent, children in CORE_SUBCLASSES.items():
            expanded = shipped.expand_kind(parent)
            assert parent in expanded, (parent, expanded)
            absent = sorted(set(children) - set(expanded))
            assert not absent, (
                f"expand_kind({parent!r}) is missing its declared core subclasses "
                f"({absent}) — the core hierarchy is not a source for the table")
            absent_core = sorted(f"core:{c}" for c in children
                                 if f"core:{c}" not in expanded)
            assert not absent_core, (
                f"expand_kind({parent!r}) is missing the `core:` spelling of "
                f"{absent_core} — a row stored under the classifier's spelling is invisible")
            assert set(shipped.get_subclasses(parent)) >= set(children), (
                f"get_subclasses({parent!r}) dropped the core half")

        # The measured symptoms, verbatim — a root with no pack subclasses at all
        # must still widen (Subject/Object had none, which is why they read []).
        assert set(shipped.expand_kind("Subject")) >= {
            "organization", "team", "role", "legalPerson", "naturalPerson",
            "core:team",
        }
        assert len(shipped.expand_kind("Object")) > 1
        for root in ("Point", "Event"):
            assert len(shipped.expand_kind(root)) > 1, root

    def test_document_keeps_its_pack_subclasses_and_gains_no_genre_axis(self, shipped):
        """§6: a document is a `:Source`, NOT an Object subclass — so no genre axis.

        The failure this prevents: "completing" the table by treating the
        `documentKind` genre vocabulary (`planDoc`, `research`, …) as Document
        subclasses. Those are genres of a `:Source` (§5), not kinds of the
        Document entity type, and widening Document to them would make
        `search(kind='Document')` return every plan and transcript as a
        document-kind match.

        #15643 deleted the only PACK-declared Document subclass
        (`product-strategy:architecture`) together with the kind, so the pack
        half of this pin is now its ABSENCE — asserted only for the RETIRED kind.
        A future pack that legitimately declares a Document subclass must not red
        this pin: the capability is real and is pinned on the v3 format fixture
        (`tests/test_pack_kinds.py::TestCoreEntityExpansionFix::
        test_document_expands_architecture_subclass`), which declares one on
        purpose.
        """
        expanded = set(shipped.expand_kind("Document"))
        assert "Document" in expanded
        assert "product-strategy:architecture" not in expanded, (
            "a retired kind (#15643) is still expanding as a Document subclass")
        from tortoise.pack_registry import CANONICAL_DOCUMENT_KINDS

        genres = set(CANONICAL_DOCUMENT_KINDS) - {"Document"}
        assert genres, "the document genre axis came back empty — pin is vacuous"
        leaked = sorted(genres & expanded)
        assert not leaked, (
            "the Document expansion carries documentKind GENRES as if they were "
            f"subclasses (§6: a document is a :Source): {leaked}")

    # ── the two spellings of one core kind ────────────────────────────

    def test_core_prefixed_and_bare_spellings_are_one_kind(self, shipped):
        """`core:WorkItem` and `WorkItem` expand to the same kind.

        The failure this prevents: fixing the missing parent while leaving the
        fix INERT for the spelling that is actually emitted/stored. The
        classifier's candidate index spells core kinds `core:<Kind>`
        (`extractor_v2.CORE_OBJECT_KEYS`/`SUBJECTS`/`EVENTS`), `create_object`/
        `create_subject` accept that spelling, and `subject_binding._normalize_kind`
        already folds it away for comparison — the expansion table was the one
        place that told the two apart.
        """
        assert CORE_ALIASED_KINDS, "alias universe is empty — pin is vacuous"
        for kind in sorted(CORE_ALIASED_KINDS):
            core = f"core:{kind}"
            bare_bucket = set(shipped.expand_kind(kind))
            core_bucket = set(shipped.expand_kind(core))
            assert kind in bare_bucket and core in bare_bucket, (kind, sorted(bare_bucket))
            assert kind in core_bucket and core in core_bucket, (core, sorted(core_bucket))
            assert bare_bucket <= core_bucket, (
                f"expand_kind({core!r}) dropped members of expand_kind({kind!r}): "
                f"{sorted(bare_bucket - core_bucket)}")
            assert core_bucket <= bare_bucket, (
                f"expand_kind({kind!r}) dropped members of expand_kind({core!r}): "
                f"{sorted(core_bucket - bare_bucket)}")

        # The Subject vocabulary is the reason the alias universe is not just
        # `CORE_KINDS`: `organization`/`team`/… are §5 Subject kinds that no
        # canonical set holds, yet `core:team` is exactly what SUBJECTS declares.
        assert "team" in CORE_ALIASED_KINDS
        assert "core:team" in shipped.expand_kind("team")

        # STORED LEGACY SPELLINGS — an OUTCOME pin, not an ordering rule (#11000
        # R3, corrected by the post-merge review of #11667): `core:deployment`
        # must carry `dev:deployment`, because pre-#7848 rows are stored under the
        # legacy spelling and a read keyed on the relation's spelling has to find
        # them. The recovery comes from the EQUIVALENCE seeding —
        # `_equivalent(kind, f"core:{kind}")` plus `LEGACY_KIND_ALIASES` recorded
        # as equivalences — so it holds whichever order those constants are
        # folded in, and nothing has to run "after `LEGACY_KIND_ALIASES`". This
        # used to state the reverse ("the alias pass must run AFTER … or a stored
        # legacy spelling is dropped"), which measured false: the assertion below
        # stayed green with the ordering reversed AND with the copy pass deleted,
        # so the pin never depended on that pass and the prose misled readers
        # about where the recovery comes from. Measured in that review: the
        # deleted pass appended 0 members to 0 of 311 buckets.
        assert "dev:deployment" in shipped.expand_kind("core:deployment")

    def test_a_pack_kind_registered_under_a_core_name_round_trips_both_spellings(
            self, tmp_path):
        """A pack may declare a kind whose BARE name is a core alias (`team`).

        The failure this prevents: the two spellings diverging for a shape the
        SHIPPED packs do not have, so the equality above passed vacuously for it.
        A manifest with `ontology.objectKinds: [team]` is ACCEPTED
        (`canonical_kind_axes("team")` is empty, so the #2786 collision guard does
        not fire), and it puts `synth:team` in `expand_kind("team")`. With the
        bare-inherited members not round-tripping into the `core:` bucket,
        `expand_kind("core:team")` missed them — the same one-kind-two-answers
        asymmetry this PR exists to remove.

        Reachability is narrow: of the 73 `CORE_ALIASED_KINDS` members only five
        are registrable this way (`team`, `role`, `organization`, `legalPerson`,
        `naturalPerson` — the children of §5's `Subject` row). The other 68 are
        either owned by a canonical axis (the #2786 guard refuses
        `objectKinds: [plan]`) or PascalCase (`Subject`, `Object`, …) and refused
        by the camelCase shape check.
        """
        (tmp_path / "synth").mkdir()
        (tmp_path / "synth" / "manifest.yaml").write_text(
            "name: Synthetic\n"
            "namespace: synth\n"
            "version: 1.0.0\n"
            "tier: free\n"
            "ontology:\n"
            "  extends: core\n"
            "  objectKinds: [team]\n"
        )
        registry = PackRegistry(str(tmp_path))
        assert registry.load_all() == 1, registry.errors
        assert not registry.errors, registry.errors

        bare = set(registry.expand_kind("team"))
        core = set(registry.expand_kind("core:team"))
        assert "synth:team" in bare, bare
        assert bare <= core, (
            "the two spellings of one kind answer differently for a pack kind "
            f"registered under an aliased core name: {sorted(bare - core)}")
        assert core <= bare, sorted(core - bare)

    def test_a_multi_segment_equivalent_to_target_does_not_chain_into_a_bucket(
            self, tmp_path):
        """A colon-bearing `equivalentTo` target must not reach a bucket's closure.

        The failure this prevents is a silent WRONG-WIDE read. `bare_inherits` is
        keyed by the tail of a single-segment `ns:kind` name, and the closure
        closes in one hop because a value is never itself a key. A multi-segment
        target breaks that: `x:synth:team` has tail `synth:team`, which IS a key
        (for the real `synth:team` kind), so the closure chained `synth:widget` —
        a kind in no relation to `team` — into `expand_kind("team")`, i.e. into
        the read path's `IN` clause.

        `expand_kind("core:team")` is spared at this head, but NOT by the guard:
        the closure takes one round, so it reaches `core:team → team →
        synth:team` and never `synth:team → x:synth:team`. Both spellings are
        asserted below anyway — a future fixpoint that ALSO dropped the guard
        would widen `core:team` too, and that leg is what would catch it. (A
        fixpoint alone changes nothing: with the guard in place this loop is
        already at its fixpoint after one round — measured.)

        `equivalentTo` only has to CONTAIN ':' (an unresolved target is a warning
        and the pack stays loaded), so this shape is accepted by the registry.
        `bare_to_full` therefore admits single-segment names only; the rest stay
        in `expansions` and are still chained to their declared `equivalentTo`
        peer, which is correct — they simply never seed a `bare_inherits` chain.
        """
        (tmp_path / "synth").mkdir()
        (tmp_path / "synth" / "manifest.yaml").write_text(
            "name: Synthetic\n"
            "namespace: synth\n"
            "version: 1.0.0\n"
            "tier: free\n"
            "ontology:\n"
            "  extends: core\n"
            "  objectKinds: [team, widget]\n"
            "  equivalentTo:\n"
            "    widget: [x:synth:team]\n"
        )
        registry = PackRegistry(str(tmp_path))
        assert registry.load_all() == 1, registry.errors

        for kind in ("team", "core:team"):
            bucket = set(registry.expand_kind(kind))
            assert "synth:widget" not in bucket, (
                f"an unrelated kind chained into the `{kind}` bucket through a "
                f"multi-segment equivalentTo target: {sorted(bucket)}")
            assert "x:synth:team" not in bucket, sorted(bucket)
            # …and the round-trip this whole class exists for still holds.
            assert "synth:team" in bucket, sorted(bucket)

    def test_get_subclasses_folds_the_core_prefix_like_expand_kind(self, shipped):
        """`get_subclasses` answers the `core:` spelling too, not a wrong-empty.

        The failure this prevents: the SAME asymmetry the spelling pass above
        removes from `expand_kind`, left in the method that table is built from.
        Measured before the fold: `get_subclasses("core:Subject") == []` while
        `expand_kind("core:Subject")` returned the whole Subject bucket, and
        `get_subclasses("core:WorkItem") == []` while `expand_kind("core:WorkItem")`
        reached `dev:issue`. A caller that spells a kind the way the classifier
        and the write doors do (``extractor_v2.SUBJECTS`` is ``core:organization``)
        then gets a wrong-empty instead of the subclasses.
        """
        for parent in CORE_SUBCLASSES:
            assert shipped.get_subclasses(f"core:{parent}") == shipped.get_subclasses(parent)
            assert set(shipped.get_subclasses(f"core:{parent}")) >= set(
                CORE_SUBCLASSES[parent])
        assert "dev:issue" in shipped.get_subclasses("core:WorkItem")
        assert "dev:epic" in shipped.get_subclasses("core:Project")

    # ── the negative control ───────────────────────────────────────────

    def test_the_subject_row_matches_s5_except_the_nil_bucket(self):
        """§5's Subject block and this row differ by EXACTLY `other`.

        The failure this prevents: the doc is NOT internally consistent here —
        §5's block and the "Core subclass model (§6)" paragraph (which lives in
        §1, not §6) both list `other`, while §6's TABLE row and
        the #9964 authority (`kind_layers.subject_kind_names()`) both omit it.
        Before this pin the code comment claimed "both exclude `other`", which
        was false about §5, and nothing measured the gap — so a reader of §5
        would have concluded this row was short by one kind. Pinning the
        difference as an EXACT set makes the divergence a stated decision: a
        second name joining or leaving it reds here.
        """
        s5_subject = _ontology_fenced("### Subject Kind Vocabulary (core)")
        assert s5_subject, "the §5 subject block parsed empty — pin is vacuous"
        assert s5_subject - set(CORE_SUBCLASSES["Subject"]) == {"other"}, (
            "the §5-subject-vs-Subject-row gap is no longer exactly the NIL "
            f"bucket: {sorted(s5_subject - set(CORE_SUBCLASSES['Subject']))}")
        assert not (set(CORE_SUBCLASSES["Subject"]) - s5_subject), (
            "the Subject row names a kind §5 does not: "
            f"{sorted(set(CORE_SUBCLASSES['Subject']) - s5_subject)}")
        # …and §6's table row is the one that agrees with the row (its prose does not).
        table = _ontology_s6_table()
        assert _kinds_in_cell(table["Subject"]) == set(CORE_SUBCLASSES["Subject"])

    def test_point_and_event_have_no_s6_row_and_that_is_recorded(self):
        """§6 declares rows for Object/Document/Subject ONLY — Point/Event are an extension.

        The failure this prevents: `CORE_SUBCLASSES` grows a Point and an Event
        row justified only inside a code comment, so a lane reading §6 concludes
        `expand_kind("Event")` should be `["Event"]` and files the widening as a
        regression. The omission is asserted here rather than described, and the
        extension is recorded where a lane reads it (#11000 + the epic plan's §6
        table) — `docs/ONTOLOGY.md` is owner-gated, so proposing the two rows is
        the doc lane's job and this test is the fact it rests on.
        """
        table = _ontology_s6_table()
        assert set(table) >= {"Object", "Subject", "Document"}, table
        for invented in ("Point", "Event"):
            assert invented not in table, (
                f"§6 gained a {invented} row — the code's extension is now a "
                "transcription and this module's comment is stale")
            assert invented in CORE_SUBCLASSES, (
                f"{invented} lost its core hierarchy — §6 has no row, so only "
                "§5 backs it and `test_point_and_event_rows_are_the_s5_vocabularies` "
                "is now the sole pin")

    def test_a_kind_without_a_subclassof_declaration_is_unchanged(self, shipped):
        """Phase 3 (#15783): every undeclared pack kind gains at most its own scheme root."""
        from tortoise.pack_registry import LEGACY_KIND_ALIASES
        from tortoise.skos_type_seeder import (
            _SHIPPED_EXACT_MATCH_LINKS,
            _SHIPPED_PARENT_OVERRIDES,
        )

        by_cat = shipped.list_all_kinds()
        universe = {k for packs in by_cat.values() for k in packs}
        touched = {
            f"{p.namespace}:{c}"
            for p in shipped.packs.values()
            for c in p.kind_subclasses
        }
        touched |= set(_SHIPPED_PARENT_OVERRIDES)
        touched |= {tgt for _, tgt in _SHIPPED_PARENT_OVERRIDES.values() if not tgt.startswith("core:")}
        for p in shipped.packs.values():
            for kind, targets in p.kind_equivalences.items():
                touched.add(f"{p.namespace}:{kind}")
                touched.update(targets)
        for _sch, src, tgt in _SHIPPED_EXACT_MATCH_LINKS:
            touched.add(src)
            touched.add(tgt)
        for new_kind, legacy in LEGACY_KIND_ALIASES.items():
            touched.add(new_kind)
            touched.update(legacy)
        touched |= {k.split(":", 1)[1] for k in touched if ":" in k}
        untouched = universe - touched
        assert untouched, "no untouched pack kind exists — the control is vacuous"

        root_by_cat = {
            "objectKinds": {"Object", "core:Object"},
            "pointKinds": {"Point", "core:Point"},
            "eventKinds": {"Event", "core:Event"},
            "documentKinds": set(),
            "actionKinds": set(),
            "subjectKinds": {"Subject", "core:Subject"},
            "sourceKinds": {"Source", "core:Source"},
        }
        cat_of: dict[str, str] = {}
        for cat, kinds in by_cat.items():
            for k in kinds:
                cat_of[k] = cat

        widened = []
        for k in sorted(untouched):
            allowed = {k} | root_by_cat.get(cat_of.get(k, ""), set())
            actual = set(shipped.expand_kind(k))
            if actual != allowed:
                widened.append((k, sorted(actual), sorted(allowed)))
        assert not widened, (
            "a kind with no `subclassOf`/`equivalentTo`/Phase-3 edge gained "
            f"unexpected siblings or non-root kinds: {widened}"
        )
        assert set(shipped.expand_kind("dev:code")) == {"dev:code", "Object", "core:Object"}
        assert shipped.expand_kind("nonexistent:kind") == ["nonexistent:kind"]

    # ── the closure: depth 2, and DIRECTIONAL ─────────────────────────

    def test_the_closure_is_depth_two_because_a_declared_parent_is_a_core_child(
            self, shipped, tmp_path):
        """ONE hop is NOT the closure — a declared parent is itself a core child.

        #11000's first cut argued the declaration model is depth 1, so one hop
        would equal the transitive closure. That argument is WRONG, and this
        test is the correction: `_validate` does restrict a `subclassOf` parent
        to core kinds (true — pinned below), but ALL 16 of the
        `CANONICAL_OBJECT_KINDS` are THEMSELVES children of `Object` (the row is
        that canonical set), so a declared pair is the chain
        `pack kind ⊑ core child ⊑ Object`
        (`dev:bug ⊑ Problem ⊑ Object`) — but not EVERY pair:
        `product-strategy:architecture ⊑ Document` has no `Object` in its chain
        (`Document` is a `CORE_ENTITY_TYPES` member with no `CORE_SUBCLASSES`
        row at all, by design — a document is a `:Source`). Measured at the
        one-hop head: 16 of the 17 declared pairs had a parent that is an Object
        child, and `expand_kind("Object")` carried none of them.

        Both directions are asserted, because they are different relations:
        DOWN (a root gathers its whole subtree) and UP (a child inherits its
        ancestors' NAMES). The over-wide direction — a child gaining its
        parent's OTHER children — is pinned separately, by
        `test_a_child_gains_only_its_own_parent`.
        """
        # The one-hop argument's still-true half: a pack kind can never parent.
        pack_dir = tmp_path / "grandchild"
        pack_dir.mkdir()
        (pack_dir / "manifest.yaml").write_text(yaml.safe_dump({
            "namespace": "grandchild", "name": "Grandchild",
            "ontology": {
                "extends": "core",
                "objectKinds": ["thing"],
                "subclassOf": {"thing": "dev:epic"},  # a PACK kind as parent
            },
        }), encoding="utf-8")
        registry = PackRegistry(str(tmp_path))
        registry.load_all()
        assert any("not found in core ontology" in e
                   for e in registry.errors.get("grandchild", [])), registry.errors

        # …and the half that is FALSE: a declared parent IS a core child.
        core_children = {c for row in CORE_SUBCLASSES.values() for c in row}
        depth_two = sorted(
            f"{p.namespace}:{child}"
            for p in shipped.packs.values()
            for child, parent in p.kind_subclasses.items()
            if parent in core_children
        )
        assert depth_two, (
            "no declared subclassOf parent is a core child — the declaration "
            "model collapsed to depth 1 and the closure below is over-built")

        # DOWN: every root reaches every DECLARED descendant, transitively. This
        # is the assertion whose absence let `expand_kind('Object')` miss 16 pack
        # kinds. The expected set is walked from the declarations here rather
        # than compared bucket-to-bucket, because a CROSS-AXIS kind (`goal`,
        # `target`) is a child of BOTH `Object` and `Point`, so a child's bucket
        # legitimately holds an ancestor `Object` has no claim on.
        children_of = {root: set(kids) for root, kids in CORE_SUBCLASSES.items()}
        for child_full, parent in _phase3_effective_shipped_pairs(shipped):
            children_of.setdefault(parent, set()).add(child_full)
        for root in CORE_SUBCLASSES:
            expected: set[str] = set()
            stack = list(children_of.get(root, ()))
            while stack:
                kind = stack.pop()
                if kind in expected:
                    continue
                expected.add(kind)
                stack.extend(children_of.get(kind, ()))
            assert expected, root
            missing = sorted(expected - set(shipped.expand_kind(root)))
            assert not missing, (
                f"expand_kind({root!r}) does not reach its declared descendants "
                f"transitively: {missing}")

        root_of = {child: root for root, kids in CORE_SUBCLASSES.items()
                   for child in kids}
        assert root_of, "no core parent rows parsed — pin is vacuous"
        for child_full, parent in _phase3_effective_shipped_pairs(shipped):
            bucket = set(shipped.expand_kind(child_full))
            assert parent in bucket, (child_full, parent)
            if parent in root_of:
                root = root_of[parent]
                assert root in bucket, (
                    f"{child_full} misses its parent's ancestor "
                    f"{root!r} — the UP closure is not transitive: {sorted(bucket)}")
                assert f"core:{root}" in bucket, (
                    f"{child_full} misses `core:{root}` — the "
                    "ancestor arrives in one spelling only")

        # …and the same UP direction for the CORE rows themselves: every child in
        # a §6/§5 row names its parent, in BOTH spellings. Measured before this
        # pin: `expand_kind("team") == ["team", "core:team"]` — no `Subject` —
        # because §5's Subject kinds had no bucket until the `core:` pass ran
        # after the closure.
        for root, kids in CORE_SUBCLASSES.items():
            for child in kids:
                bucket = set(shipped.expand_kind(child))
                assert root in bucket, (
                    f"expand_kind({child!r}) does not name its core parent "
                    f"{root!r} — the UP direction skips a CORE row: {sorted(bucket)}")
                assert f"core:{root}" in bucket, (child, root)

    def test_the_closure_does_not_walk_down_from_an_ancestor(self, shipped):
        """The closure is DIRECTIONAL — a child does not inherit its parent's subtree.

        The failure this prevents: implementing the closure as a plain bucket
        union ("for each member that is itself a key, add that bucket"). That
        computes the right answer for a ROOT and the wrong one for a CHILD:
        `WorkItem`'s bucket holds all eight of its children, so a union would put
        `dev:pullRequest` in `expand_kind("dev:issue")` — every issue read would
        return pull requests, cards and features. A reviewer proposing the fix
        for the missing-leg-B report will propose exactly this; it must red.
        """
        work_item_children = sorted(
            f"{p.namespace}:{c}"
            for p in shipped.packs.values()
            for c, parent in p.kind_subclasses.items()
            if parent == "WorkItem"
        )
        assert len(work_item_children) >= 2, work_item_children
        # A declared `equivalentTo` peer is the SAME kind (#7848's surviving
        # cross-pack bridge), so it is not a sibling leak — excluded here so the
        # guard fires on a directional mistake and not on a legitimate alias.
        peers: set[str] = set()
        for p in shipped.packs.values():
            for kind, targets in p.kind_equivalences.items():
                peers.add(f"{p.namespace}:{kind}")
                peers.update(targets)
        # A peer's declared ancestors are the child's own ancestry too (dev:issue
        # EXACT_MATCH pm:issue, and pm:issue → pm:card since #16665): exclude
        # them from the sibling set so the guard still reds on a real downward
        # walk rather than on the equivalent kind's parent.
        parent_pairs = dict(_phase3_effective_shipped_pairs(shipped))
        for root, kids in CORE_SUBCLASSES.items():
            for kid in kids:
                parent_pairs.setdefault(kid, root)

        def _ancestors(kind: str) -> set[str]:
            out: set[str] = set()
            cur = parent_pairs.get(kind)
            while cur and cur not in out:
                out.add(cur)
                cur = parent_pairs.get(cur)
            return out

        for child in work_item_children:
            ancestors = _ancestors(child) | set().union(
                *(_ancestors(peer) for peer in peers if peer.rpartition(":")[2] == child.rpartition(":")[2]))
            siblings = set(work_item_children) - {child} - peers - ancestors
            leaked = siblings & set(shipped.expand_kind(child))
            assert not leaked, (
                f"{child} gained its SIBLINGS ({sorted(leaked)}) — the closure "
                "walked down from an ancestor instead of up to it")

    def test_a_core_root_reaches_stored_legacy_spellings_beneath_it(self, shipped):
        """A root's subtree carries the legacy spellings its descendants carry.

        The failure this prevents: `LEGACY_KIND_ALIASES` is applied to the kind
        it renames, so a root that gathers its descendants by NAME still misses
        the pre-#7848 spelling of one of them — `deployment` would be in
        `expand_kind("Event")` while `dev:deployment` (the spelling actually in
        stored graphs) was not, i.e. present in the table and matching no row.
        Derived: every legacy alias whose new spelling is a descendant of a root
        must also appear in that root's bucket.
        """
        from tortoise.pack_registry import LEGACY_KIND_ALIASES

        checked = 0
        for root in CORE_SUBCLASSES:
            expanded = set(shipped.expand_kind(root))
            for new_kind, legacy_kinds in LEGACY_KIND_ALIASES.items():
                if new_kind not in expanded:
                    continue
                checked += 1
                missing = sorted(set(legacy_kinds) - expanded)
                assert not missing, (
                    f"expand_kind({root!r}) reaches {new_kind!r} but not its "
                    f"stored spelling(s) {missing} — a pre-#7848 row is unreadable")
        assert checked, (
            "no legacy alias sits under any core root — this pin is vacuous "
            "(it would pass with the propagation removed)")

    def test_a_bare_kind_inherits_the_widening_of_its_namespaced_forms(self, shipped):
        """`expand_kind("issue")` ⊇ `expand_kind("dev:issue")`.

        The failure this prevents: the fix being INERT for the bare spelling,
        which is a live stored state (#6146 — `migrate_kinds` is opt-in, never a
        read precondition). The bare bucket used to be assembled as
        `[bare, *fulls]` and nothing more, so it named `dev:issue` without
        inheriting what `dev:issue` had gained: a bare-kinded row still missed
        the `WorkItem` the whole change exists to reach. The reverse is NOT owed
        and is asserted absent, because `dev:code` must stay `["dev:code"]`.
        """
        namespaced = sorted(f"{p.namespace}:{c}"
                            for p in shipped.packs.values() for c in p.kind_subclasses)
        assert namespaced, "no namespaced subclass exists — pin is vacuous"
        starved = []
        for full in namespaced:
            bare = full.split(":", 1)[1]
            if bare == full:
                continue
            gained = set(shipped.expand_kind(full)) - set(shipped.expand_kind(bare))
            if gained:
                starved.append((bare, full, sorted(gained)))
        assert not starved, (
            "a bare kind did not inherit the widening of its namespaced form: "
            f"{starved}")
        assert "WorkItem" in shipped.expand_kind("issue")


    def test_a_cross_axis_parent_is_a_recorded_decision(self, shipped):
        """The one declared pair whose parent is ALSO a live point kind — pinned.

        `portfolio:allocationTarget` (an `objectKind`) subclasses `target`, and
        `target` is a canonical POINT kind as well (§5; the overlap is the #7813
        owner ruling — confidence propagates across
        `:Point`/`:Subject`/`:Object`/`:Event` (`docs/ONTOLOGY.md`), so the
        duplication is the model, not residue).

        Consequence, recorded rather than discovered: `sdk.query(kind=
        "portfolio:allocationTarget")` builds `n.pointKind IN [...]`, so after
        the Leg A append it matches `pointKind='target'` POINTS where it used to
        return nothing. Accepted — the declaration says an allocation target IS a
        target — and pinned EXACTLY so it is a decision a reviewer can see, and so
        a future second cross-axis pair has to be acknowledged here rather than
        sliding in.
        """
        from tortoise.pack_registry import CANONICAL_POINT_KINDS

        cross_axis = sorted(
            f"{p.namespace}:{child}"
            for p in shipped.packs.values()
            for child, parent in p.kind_subclasses.items()
            if parent in CANONICAL_POINT_KINDS
        )
        assert cross_axis == ["portfolio:allocationTarget"], (
            "the set of declared subclasses whose parent is also a POINT kind "
            f"changed: {cross_axis}")

        expanded = shipped.expand_kind("portfolio:allocationTarget")
        assert "target" in expanded and "core:target" in expanded, expanded
        # …and the reverse direction is unchanged: `target` still reaches the
        # child (this was already true before the fix — asserted so the two
        # directions cannot be confused).
        assert "portfolio:allocationTarget" in shipped.expand_kind("target")

    def test_the_object_and_point_rows_overlap_exactly(self, shipped):
        """The FOUR core kinds that are children of BOTH `Object` and `Point`.

        The failure this prevents: `expand_kind("Object")` carrying point-kind
        NAMES changes what a `kind="Object"` read matches, and nothing named it.
        ⚠️ But the consequence is LABEL-SCOPED, not cross-layer — every read is
        `MATCH (n:<label>)` for its own `entity_type`
        (`read_ledger.label_for_entity_type`), so an object read widens inside the
        `:Object` label only; it does NOT return `:Point` rows. A
        `sdk.query(kind="Object")` (a `MATCH (n:Point)` read) matches **`:Point`
        rows** whose `pointKind` is one of those four. The two read paths widen
        inside their own label space.
        ⚠️ Both forms widen since #16187 (`96bda62d74`) unified the read path,
        replacing the form-scope asymmetry #11690 recorded. The kind-only read
        (`query=None` → `is_full_scan`) hands the structural leg the read-filter
        expansion as `kinds` plus the resolved `kind_concept_ids`, so
        `run_structural_query` emits `n.objectKind IN $kinds OR
        n.kindConceptId IN $kcids` (when no expansion is supplied the bare arm
        still matches `n.objectKind = $kind` EXACTLY). The text-query read
        (`query` + `kind`) widens too: since #16173 `read_named` +
        `eligible_entity` applies the same expansion to the resident pool
        post-retrieval (the `_matches_kind_filter` helper and the
        `kindConceptId` clause landed with #16187; the armed record-lexical leg
        applies the kind scope in SQL and also nominates out-of-scope residents
        in a second window for verification, while the graph FTS/vector legs
        carry no kind predicate).
        ⚠️ And the cause is LEG B, not the closure: `CORE_SUBCLASSES["Object"]` is
        the same SET as `CANONICAL_OBJECT_KINDS` (a `tuple(sorted(...))` against a
        `frozenset`, so equality of members, not identity), so registering the §6
        rows already put these four in `expand_kind("Object")` at ONE hop; the
        closure only adds the pack kinds beneath them.

        ⚠ It is a consequence of the mandated contract, not an implementation
        error — #7813's ruling is that confidence propagates across
        `:Point`/`:Subject`/`:Object`/`:Event`, so the duplication IS the model (the same
        reasoning `test_a_cross_axis_parent_is_a_recorded_decision` records for
        the far milder `portfolio:allocationTarget`). But the milder case was
        pinned as a decision while this one was unnamed, which is backwards. The
        set is asserted EXACTLY so a fifth shared kind has to be acknowledged
        here instead of sliding in.
        """
        from tortoise.pack_registry import CANONICAL_POINT_KINDS

        shared = set(CORE_SUBCLASSES["Object"]) & set(CORE_SUBCLASSES["Point"])
        assert shared == {"goal", "plan", "strategy", "target"}, (
            "the set of core kinds that are children of BOTH Object and Point "
            f"changed — an object read widens by this much: {sorted(shared)}")

        # …and the consequence, measured on the table rather than implied: every
        # shared kind is reachable from `Object` and is a live point kind.
        for kind in sorted(shared):
            assert kind in CANONICAL_POINT_KINDS, kind
            assert kind in shipped.expand_kind("Object"), (
                f"expand_kind('Object') does not carry {kind!r} — the overlap "
                "stopped widening, so this pin's premise is stale")

    def test_the_object_read_kind_scope_is_unified_across_both_forms(
            self, tmp_path):
        """The read-path consequence the docstring above states, pinned where it
        is produced.

        `test_the_object_and_point_rows_overlap_exactly` can only read the TABLE;
        the read-path consequence it describes has no assertion in it, so the
        sentence could go stale in exactly the way this PR exists to remove. This
        pin holds the mechanisms the docstring above names:

        * the BARE structural arm matches only the kind it was handed: driven
          with a recording graph and NO expansion, the string values its emitted
          query references as `$`-params are exactly `{"Object"}` (whether it
          spells the match `= $kind` or a one-member set is not pinned).
        * the SDK's kind-only object read does NOT take that bare arm: since
          #16187 (`96bda62d74`) it hands the structural leg the same
          `read_filter_kinds(kind)` expansion as the text-query form (via the
          retrieval chain), so the kind-only read WIDENS. The assertion is
          end-to-end: driven through the REAL `degradation_chain` with a stub
          graph that applies the kind predicate by value, the returned IDs keep
          the head and the widened subclass and drop the unrelated kind. (The
          `kindConceptId` half of the scope is covered by the #15784 read-path
          tests; this pin drives the `objectKind` expansion.)
        * the text-query form applies that expansion post-retrieval: since #16173
          `read_named` returns resident rows and `eligible_entity` keeps
          `objectKind` members of `read_filter_kinds(kind)` in Python (the
          `_matches_kind_filter` helper landed with #16187), so the assertion is
          on the **result IDs** the read serves — a widened subclass row is kept
          and an unrelated kind is dropped. Collapsing the expansion to the head
          drops the subclass row; disabling the kind filter admits the unrelated
          row.

        ⛔ The SDK-level assertions are behavioural on purpose. An earlier
        version grepped `sdk.py` for literal snippets and later shape-pinned the
        retired Cypher `n.objectKind IN [...]` parameter form; #16173 moved the
        object/subject kind filter out of Cypher into `read_named` +
        `eligible_entity`, and #16187 moved the kind scope onto the structural
        leg. These arms therefore assert the **result IDs** the read serves, and
        the stub recognises the read's queries by the shape of their params (an
        id list vs an integer limit) rather than a parameter name, so a reflow,
        a hoisted condition, a renamed local and the Cypher→Python move are all
        green. The bare structural arm (no SDK) asserts the kind scope the
        emitted query references (the string values of the params its
        `$placeholders` name) and the SDK arms assert the result IDs; no Cypher
        spelling is pinned.
        ⚠️ The `strategies` check is what carries the "kind-only is a full
        scan" half: `classify_query` runs no FTS or vector leg when there is no
        text query, so the structural leg is the only retrieval leg on that read
        — and it receives the expansion, so that read widens.
        """
        from tortoise import sdk as sdk_module
        from tortoise import search_engine
        from tortoise.search_engine import run_structural_query

        class _Result:
            def __init__(self, result_set=None):
                self.result_set: list = [] if result_set is None else result_set

        class _RecordingGraph:
            def __init__(self):
                self.calls: list = []

            def query(self, cypher, params=None, timeout=None):
                self.calls.append((cypher, params))
                return _Result()

        def _referenced_strings(cypher: str, params: dict | None) -> set[str]:
            """The string values a query can match on: only the params the
            emitted Cypher actually references by `$placeholder`."""
            referenced = set(re.findall(r"\$(\w+)", cypher))
            out: set[str] = set()
            for key, value in (params or {}).items():
                if key not in referenced:
                    continue
                if isinstance(value, str):
                    out.add(value)
                elif isinstance(value, (list, tuple, set, frozenset)):
                    out.update(part for part in value
                               if isinstance(part, str))
            return out

        # ── the BARE structural arm: exact match only with NO expansion ────
        graph = _RecordingGraph()
        assert run_structural_query(
            graph, "Object", entity_type="object", limit=5) == []
        (cypher, params), = graph.calls
        matched = _referenced_strings(cypher, params)
        assert matched == {"Object"}, (
            "the bare structural arm (no expansion supplied) can match kinds "
            f"beyond the one it was handed: {sorted(matched)}")

        original_chain = search_engine.degradation_chain
        sdk = None
        try:
            sdk = sdk_module.TortoiseSDK(
                str(tmp_path / "form_scope.db"),
                namespace=f"form_scope_{os.urandom(6).hex()}")
            expected = set(sdk._read_filter_kinds("Object"))
            head_spellings = {"Object", "core:Object"}
            # The guard has to make ITS OWN claim true. `len(expected) > 1` did
            # not (review round 3, P3-2): the `spelling` direction (#11000's
            # fourth) keeps TWO members alive with the subclass widening deleted
            # — `expand_kind("Object")` is then `['Object', 'core:Object']`, the
            # head in both spellings — so the count passed on exactly the
            # collapse it names and this pin stayed GREEN on the mutant. The
            # head's spellings are named exhaustively below, so "at least one
            # member that is NOT the head" is the property the pin needs; a
            # count of 2 is a fact about the spelling rule, not about the
            # widening. (A literal pack kind would be the other way to say it,
            # but it would false-red when a pack drops or renames that kind —
            # the false diagnosis this pin was rewritten to avoid.)
            assert expected - head_spellings, (
                "`read_filter_kinds('Object')` collapsed to the head and its "
                "`core:` spelling, so this pin cannot distinguish an expansion "
                f"from its head: {sorted(expected)}")
            non_head = sorted(expected - head_spellings)
            subclass_kind = "goal" if "goal" in non_head else non_head[0]
            row_kinds = {
                "obj-head": "Object",
                "obj-sub": subclass_kind,
                "obj-other": "unrelated_kind_not_in_object_hierarchy",
            }

            class _StubGraph:
                """A tiny stand-in for the two queries the object read issues.

                * the structural query (`limit` in the params) applies the kind
                  predicate the emitted query actually references: only params
                  named by a `$placeholder` in the query contribute their
                  string values to the match set, so a predicate that stops
                  referencing a parameter stops matching on it — without
                  anchoring on a Cypher spelling or a parameter name;
                * the resident lookup (`ids` in the params) answers with the
                  property list the query actually projects, so reordering or
                  adding a projected column is not a red on a semantics-
                  preserving refactor.
                """

                def __init__(self):
                    self.calls: list[tuple[str, dict]] = []

                def query(self, cypher, params=None, timeout=None, **kw):
                    params = dict(params or {})
                    self.calls.append((cypher, params))
                    id_lists = [
                        value for value in params.values()
                        if isinstance(value, (list, tuple, set, frozenset))
                        and value
                        and all(isinstance(part, str) for part in value)
                        and set(value) <= set(row_kinds)]
                    if id_lists:
                        tail = cypher.rsplit("RETURN", 1)[-1]
                        props = re.findall(r"n\.(\w+)", tail)
                        wanted = set(id_lists[0])
                        rows = [[
                            {
                                "id": pid,
                                "name": f"{pid} name",
                                "objectKind": row_kinds[pid],
                                "status": "active",
                                "isClosed": False,
                                "outdated": False,
                            }.get(prop) for prop in props]
                            for pid in row_kinds
                            if pid in wanted]
                        return _Result([[rows]])
                    if any(isinstance(value, int)
                           and not isinstance(value, bool)
                           for value in params.values()):
                        carriers = _referenced_strings(cypher, params)
                        rows = [[pid] for pid, kind in row_kinds.items()
                                if kind in carriers]
                        return _Result(rows)
                    return _Result()

            # ── the KIND-ONLY read, through the REAL degradation_chain ────
            # Wrapping the real chain (rather than replacing it) lets the
            # forwarding to `run_structural_query` be observed end-to-end, and
            # records the strategies the read chose.
            kind_graph = _StubGraph()
            seen: list[dict] = []

            def _spy(graph_, query, struct_kind, query_vec, strategies, **kw):
                seen.append({"query": query, "strategies": strategies})
                return original_chain(
                    graph_, query, struct_kind, query_vec, strategies, **kw)

            search_engine.degradation_chain = _spy
            sdk._get_proj = lambda: types.SimpleNamespace(g=kind_graph)
            kind_only_results = sdk._tortoise_fts_query(
                kind="Object", entity_type="object")
            search_engine.degradation_chain = original_chain

            # ── the TEXT-QUERY read: injected fused pool + resident stub ──
            def _three_hits(graph_, query, struct_kind, query_vec,
                            strategies, **kw):
                return {"fts": [("obj-head", 1.0), ("obj-sub", 0.9),
                                ("obj-other", 0.8)]}

            text_graph = _StubGraph()
            search_engine.degradation_chain = _three_hits
            sdk._get_proj = lambda: types.SimpleNamespace(g=text_graph)
            text_results = sdk._tortoise_fts_query(
                "widget", kind="Object", entity_type="object")
        finally:
            search_engine.degradation_chain = original_chain
            if sdk is not None:
                sdk.close()

        assert seen, "the kind-only object read did not reach degradation_chain"
        for entry in seen:
            assert entry["query"] is None, entry
            assert entry["strategies"].get("structural"), entry
            assert not entry["strategies"].get("fts"), entry
            assert not entry["strategies"].get("vector"), entry

        for label, returned in (("kind-only", kind_only_results),
                                ("text-query", text_results)):
            returned_ids = {row["id"] for row in returned}
            assert "obj-head" in returned_ids, (
                f"the {label} object read dropped its own head kind: "
                f"{sorted(returned_ids)}")
            assert "obj-sub" in returned_ids, (
                f"the {label} object read dropped a kind that "
                f"`read_filter_kinds('Object')` widens to ({subclass_kind!r}) "
                f"— the read no longer widens: {sorted(returned_ids)}")
            assert "obj-other" not in returned_ids, (
                f"the {label} object read admitted a row whose kind is outside "
                f"the Object hierarchy: {sorted(returned_ids)}")


# ── #11679: the read-filter set is DOWN, the membership set is UP ───────────
# `expand_kind` is a MEMBERSHIP set: it answers "is this kind a `<parent>`?" and
# therefore carries a child's ANCESTORS (`dev:issue` → `WorkItem`, `Object`). A
# READ FILTER asks the other question — "rows whose stored kind is this kind or
# NARROWER" — so `n.pointKind IN [...]` fed the ancestor names and a narrow
# filter matched broader-kinded rows. Measured at `d26f3c6d` (PR #11667, review
# comment 6755108771): `search(kind="product-strategy:feature",
# entity_type="object")` returned every `core:WorkItem` object the classifier
# had labelled. Both directions are pinned here on purpose: a test that only
# fails when the widening is removed is half a guard (it would pass if the
# filter set were empty), and a test that only fails on over-widening passes
# the original bug.

def _declared_pairs(registry: PackRegistry) -> list[tuple[str, str]]:
    """Every (child, parent) the Phase-3 SKOS Type Schemes and ONTOLOGY §6 declare."""
    pairs = _phase3_effective_shipped_pairs(registry)
    pairs += [(child, parent)
              for parent, children in CORE_SUBCLASSES.items()
              for child in children]
    return pairs


class TestReadFilterKinds:
    """#11679 — a read filter is DOWN only; the membership set keeps UP."""

    def test_a_read_filter_never_carries_an_ancestor(self, shipped):
        """THE defect. Every declared parent is absent from its child's filter.

        Both spellings are checked, because rows are STORED under the
        classifier's `core:` spelling (`extractor_v2.CORE_OBJECT_KEYS`) — a
        filter that drops only the bare parent name still matches those rows.
        """
        pairs = _declared_pairs(shipped)
        assert len(pairs) >= 21, f"declared pairs went missing: {pairs}"

        leaked: list[tuple[str, str, list[str]]] = []
        for child, parent in pairs:
            bucket = shipped.read_filter_kinds(child)
            if parent in bucket:
                leaked.append((child, parent, bucket))
            core_parent = parent if parent.startswith("core:") else f"core:{parent}"
            if core_parent in bucket:
                leaked.append((child, core_parent, bucket))
        assert not leaked, (
            "a read filter carries an ANCESTOR, so `n.pointKind IN [...]` "
            "matches rows BROADER than the kind asked for (#11679): "
            f"{leaked}")

    def test_the_membership_set_still_answers_up(self, shipped):
        """The other half of the guard: the fix must not narrow `expand_kind`.

        Same population, opposite direction. If someone "fixes" #11679 by
        removing the UP walk from the shared table, this fails — the
        `"operator" in expand_kind(kind)` membership idiom needs it.
        """
        pairs = _declared_pairs(shipped)
        missing = [(child, parent, shipped.expand_kind(child))
                   for child, parent in pairs
                   if parent not in shipped.expand_kind(child)]
        assert not missing, (
            "the membership set lost a declared parent — the UP direction was "
            f"removed instead of split off (#11679): {missing}")

    def test_a_filter_keeps_every_declared_descendant(self, shipped):
        """Nothing may be dropped that is not an ancestor: DOWN survives.

        For every declared pair the PARENT's filter must contain the CHILD,
        otherwise `query(kind="Object")` would stop returning pack Objects —
        the wrong-empty #6146 forbids.
        """
        pairs = _declared_pairs(shipped)
        missing = [((parent, child), shipped.read_filter_kinds(parent))
                   for child, parent in pairs
                   if child not in shipped.read_filter_kinds(parent)]
        assert not missing, (
            "a read filter dropped a declared DESCENDANT — a parent-kind read "
            f"now returns a wrong-empty (#6146): {missing}")

    def test_a_filter_is_transitive_down(self, shipped):
        """The filter is the DOWN CLOSURE, not one hop.

        `Object ← WorkItem ← dev:issue` and `Object ← Problem ← dev:bug`: a
        filter for `Object` must reach the GRANDCHILD, or `query(kind="Object")`
        returns no pack Objects — the half-fix DM4 records. One-hop DOWN is
        exactly the mutant this pins.
        """
        assert "dev:issue" in shipped.read_filter_kinds("Object")
        assert "dev:bug" in shipped.read_filter_kinds("Object")
        assert "dev:issue" in shipped.read_filter_kinds("WorkItem")

    def test_a_root_read_filter_is_unchanged(self, shipped):
        """A kind with no ancestors keeps its whole bucket.

        Exhaustive over the CORE roots (no child in any row): there is nothing
        to subtract, so the two surfaces must be identical. This is the
        over-narrowing guard — a "drop the last N members" or "drop everything
        a parent has" implementation fails here while passing the ancestor test.
        """
        roots = [kind for kind in CORE_SUBCLASSES
                 if kind not in {child for children in CORE_SUBCLASSES.values()
                                 for child in children}]
        assert roots, "no ancestor-free core root found — the check is vacuous"
        mismatched = {
            root: (shipped.expand_kind(root), shipped.read_filter_kinds(root))
            for root in roots
            if shipped.read_filter_kinds(root) != shipped.expand_kind(root)
        }
        assert not mismatched, (
            "a root kind's read filter differs from its membership set although "
            f"it has no ancestor to drop: {mismatched}")

    def test_every_kind_filter_is_nonempty_and_within_the_membership_set(self, shipped):
        """Table-wide invariant over all 311 buckets.

        `read_filter_kinds(k)` must contain `k` (a filter that dropped the
        asked-for kind would be a wrong-empty) and must be a subset of the
        membership bucket (the two tables agree on everything but direction).
        """
        kinds = list(shipped._kind_expansions)  # the built table, by design
        assert len(kinds) >= 300, f"expansion table shrank: {len(kinds)}"
        missing_self = [k for k in kinds if k not in shipped.read_filter_kinds(k)]
        not_subset = [k for k in kinds
                      if not set(shipped.read_filter_kinds(k))
                      <= set(shipped.expand_kind(k))]
        assert not missing_self, f"read filter dropped its own kind: {missing_self}"
        assert not not_subset, f"read filter is not a subset: {not_subset}"
        # …and the table must have a bucket for EVERY kind. A missing key falls
        # back to `[kind]` (PackRegistry.read_filter_kinds), which satisfies both
        # assertions above and returns a WRONG-EMPTY for every descendant — the
        # #6146 class. The table is built from a snapshot taken before the
        # closure, so a kind created only by a later pass would land exactly
        # here: the earlier `_equivalent(...)` registrations are what save
        # `core:`-aliased kinds today, and this pins that they still do.
        assert set(shipped._kind_read_filters) == set(shipped._kind_expansions), (
            "the read-filter table is missing kinds present in the membership "
            f"table: {sorted(set(shipped._kind_expansions) - set(shipped._kind_read_filters))}")
        # A mid-level `core:`-aliased kind (Problem ⊒ dev:bug): its bucket exists
        # because the alias is registered as an equivalence BEFORE the snapshot.
        assert set(shipped.read_filter_kinds("core:Problem")) == \
            set(shipped.read_filter_kinds("Problem"))  # order differs: own kind first
        assert "dev:bug" in shipped.read_filter_kinds("core:Problem")

    def test_a_pack_child_filter_is_the_pre_11667_read_set(self, shipped):
        """The measured regression, exactly: `dev:issue` reads its own rows only.

        Before #11667 the bucket was `["dev:issue", "pm:issue"]` (the
        `equivalentTo` peer) and `query(kind="dev:issue")` returned only those
        rows. The UP walk added `WorkItem`/`Object` to the shared list; the
        filter set must be the pre-#11667 set again.

        The exact-list form below is a snapshot, NOT an order contract: it
        passes because `pm:issue` reaches the bucket from the `equivalentTo`
        append block, which writes `[self] + peers` in MANIFEST order. That is an
        artefact too. The method's real contract is over SET membership (see its
        docstring); use `set(...)` when adding an assertion that should not
        depend on that accident.

        ⚠️ Not the closure's `sorted(...)`: measured, `_closure("dev:issue",
        down_only=True)` is already `{dev:issue, pm:issue}` and the snapshot
        already holds both, so `gained.difference(bucket)` is EMPTY for this
        bucket and the read-filter builder appends nothing to it. `sorted()`
        could not have produced this order anyway — it only orders the members
        being APPENDED among themselves, so they always land after whatever was
        already in the bucket.
        """
        assert shipped.read_filter_kinds("dev:issue") == ["dev:issue", "pm:issue"]
        assert shipped.expand_kind("dev:issue") != shipped.read_filter_kinds("dev:issue")
        assert "WorkItem" in shipped.expand_kind("dev:issue")

    def test_the_api_doc_states_the_derivation_the_builder_forbids(self, shipped):
        """The public docstring may not describe the table as SUBTRACTION.

        #11679 grows the read-filter table POSITIVELY, from the pre-closure
        `down_base` snapshot, because subtraction couples it to the closure's
        `sources` expression: a third inheritance relation would put an ancestor
        in a bucket this table never walks up to notice, and `filter ⊆
        membership` plus `kind ∈ filter` both stay true while it happens — so
        **no behavioural assertion can catch it**. That makes the API docstring
        (the first thing a maintainer reads before editing this method) the one
        place the wrong derivation can survive, and it did: pre-fix it read "the
        membership bucket MINUS the ancestors", contradicting the ⛔ comment in
        `_build_kind_expansions` and the DM4 decision record.

        This is a PHRASE guard, not a semantic proof — a future rewrite could
        restate subtraction in other words, and no synthetic-relation test is
        available because the two derivations are set-identical under today's
        relations. It reds on the wording that actually shipped, and it asserts
        the doc and the builder agree on the POSITIVE source (`down_base`).
        """
        import inspect

        doc = shipped.read_filter_kinds.__doc__ or ""
        builder = inspect.getsource(shipped._build_kind_expansions)

        # The builder's own ⛔ — the ground truth this test holds the doc to.
        assert "down_base" in builder
        assert "never by" in builder and "subtracting" in builder, (
            "the builder's forbidden-derivation comment moved or vanished; "
            "re-anchor this guard rather than deleting it")

        # …and the public doc must state the same mechanism.
        assert "down_base" in doc, (
            "`read_filter_kinds` does not name its actual derivation source "
            "(`down_base`, the pre-closure snapshot); the doc is describing a "
            "mechanism the builder does not implement (#11684 review)")
        assert "never" in doc and "subtract" in doc.lower(), (
            "`read_filter_kinds` does not forbid the subtraction derivation "
            "in its own docstring — the #11684 finding verbatim")

    def test_a_bare_kind_filter_keeps_its_namespaced_rows(self, shipped):
        """#6146 spelling rescue survives the split, one-directionally.

        A bare kind's filter still reaches its namespaced forms (rows are stored
        under either spelling), but the namespaced bucket still does not gain
        the bare name — pre-existing asymmetry, kept as the negative control.
        """
        assert "dev:issue" in shipped.read_filter_kinds("issue")
        assert "issue" not in shipped.read_filter_kinds("dev:issue")

    def test_the_filter_table_inherits_the_bare_round_trip_from_the_one_home(
            self, tmp_path):
        """The peer round-trip must live in `_closure`, not at a call site.

        `bare_inherits` is keyed by the BARE name, so a pack that registers
        `objectKinds: [team]` puts `synth:team` in `team`'s buckets but not in
        `core:team`'s unless the closure round-trips a peer's bare-inherited
        members (#11677, `test_a_pack_kind_registered_under_a_core_name_round_
        trips_both_spellings`). That pin covers the MEMBERSHIP table.

        This one covers the READ-FILTER table. Both tables share ONE source
        expression, which is why the round-trip lives in `_closure` rather than
        at either builder's loop: a round-trip applied to the membership walk
        only would leave `read_filter_kinds("core:team")` unable to reach a row
        stored as `synth:team` — a wrong-empty for a spelling the registry says
        is the same kind (#6146), while every ancestor/descendant assertion
        still passed. Measured: it reds when the round-trip is hoisted to the
        MEMBERSHIP builder's loop, and on that mutant #11677's pin stays green —
        that pin sees `expand_kind` alone, so this test is the only catch.

        ⚠️ One hoist it does NOT catch, stated so the pair is not mistaken for a
        redundant one: hoisting the round-trip into the read-filter loop only
        leaves this assertion green (both spellings gain `synth:team` after the
        fact) and is caught instead by #11677's membership pin. Together the two
        pins hold the round-trip inside `_closure`; neither does alone.
        """
        (tmp_path / "synth").mkdir()
        (tmp_path / "synth" / "manifest.yaml").write_text(
            "name: Synthetic\n"
            "namespace: synth\n"
            "version: 1.0.0\n"
            "tier: free\n"
            "ontology:\n"
            "  extends: core\n"
            "  objectKinds: [team]\n"
        )
        registry = PackRegistry(str(tmp_path))
        assert registry.load_all() == 1, registry.errors

        bare = set(registry.read_filter_kinds("team"))
        core = set(registry.read_filter_kinds("core:team"))
        assert "synth:team" in bare, sorted(bare)
        assert bare == core, (
            "the two spellings of one kind read differently: the closure's "
            f"bare round-trip did not reach the filter table — {sorted(bare - core)} / "
            f"{sorted(core - bare)}")
        # …and the split still holds: no ancestor entered through the round-trip.
        for bucket in (bare, core):
            assert "Subject" not in bucket, sorted(bucket)
            assert "core:Subject" not in bucket, sorted(bucket)

    def test_the_cross_axis_pair_is_down_only(self, shipped):
        """The one declared cross-axis pair, on the filter surface.

        `portfolio:allocationTarget` is a declared subclass of the POINT kind
        `target` (the §5/#7813 model pinned by
        `test_a_cross_axis_parent_is_a_recorded_decision`). A filter for the
        child must not match `target` rows.
        """
        assert "target" in shipped.expand_kind("portfolio:allocationTarget")
        assert "target" not in shipped.read_filter_kinds(
            "portfolio:allocationTarget")
        assert "portfolio:allocationTarget" in shipped.read_filter_kinds("target")

    def test_domain_validators_expand_is_the_read_filter(self, shipped):
        """The validator's vocabulary helper is the DOWN surface too.

        `domain_validators._expand` builds the `IN` vocabularies the graph
        validators pass to Cypher, so it is a read filter by definition.
        """
        from tortoise.domain_validators import _expand

        assert "Subject" not in _expand("team")
        assert "team" in _expand("team")
        assert "WorkItem" not in _expand("dev:issue")
        assert "dev:issue" in _expand("dev:issue")

    def test_kind_expansion_is_only_used_for_membership(self):
        """Only known membership checks may expand a kind to its ancestors.

        `Registry.expand_kind` is the MEMBERSHIP surface and `sdk._expand_kind`
        is its one wrapper; only `_operator_scope_clauses` (`"operator" in …`)
        may use the wrapper. The `tortoise_fts_query` kind filter (`n.{kind_field} IN
        [...]`) cannot be pinned behaviourally without a query vector and an
        embedder, so its wiring is pinned as a rule instead — over EVERY module
        under `tortoise/`, not just `sdk.py`, because a read-filter site can land
        anywhere (the validator's already does). A deliberate membership caller
        has to say so by updating these allow-lists.

        Scope, stated so this is not overclaimed: the rule reports a call from
        any module/function pair that is not allow-listed, INCLUDING a call in a
        module body or a class body (attributed to `<module>`, never allowed) and
        a call in a nested `def` (attributed to the innermost one). It does NOT
        report a NEW call added inside an allow-listed function itself —
        that is what an allow-list keyed on a function name means, and the
        alternative (keying on a line span) would red on every unrelated
        refactor of `_operator_scope_clauses`. The residual is the intended
        escape hatch: a membership caller must be added to the allow-list, where
        a reviewer sees it.
        """
        import ast

        # `attr` -> the (repo-relative module, innermost enclosing function) pairs
        # allowed to call it. Keyed on the RELATIVE path, not the basename: a
        # future `tortoise/<sub>/sdk.py` must not be exempt at every function.
        allowed = {
            "_expand_kind": {("tortoise/sdk.py", "_operator_scope_clauses")},
            "expand_kind": {
                ("tortoise/sdk.py", "_expand_kind"),  # the wrapper
                # Deliberate MEMBERSHIP callers (using the UP half on purpose):
                # the UI cascade classifies a kind by whether its ancestors
                # include goal/Project/WorkItem, and relation_candidates needs
                # the UPWARD ancestors only (it subtracts read_filter_kinds).
                ("tortoise/mcp_server.py", "_build_ui_enrichment_sync"),
                # Workspace routes classify by the same ancestor membership.
                ("tortoise/mcp_server.py", "_classify_workspace_route_kind"),
                ("tortoise/relation_candidates.py", "_upward_ancestors"),
            },
        }
        offenders: list[tuple[str, str, str]] = []
        for path in sorted((REPO / "tortoise").rglob("*.py")):
            tree = ast.parse(path.read_text())
            rel = str(path.relative_to(REPO))

            def visit(node: ast.AST, scope: str, rel: str = rel) -> None:
                """Attribute each call to its INNERMOST enclosing function.

                Two holes the previous shape had, both closed here: it walked
                each `FunctionDef` subtree, so (a) a call in a module body or a
                class body was INVISIBLE, and (b) a nested `def` was attributed
                to every function around it instead of to itself. `"<module>"`
                is never allow-listed, so a module-level call is always reported.
                """
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        visit(child, child.name)
                        continue
                    if (isinstance(child, ast.Call)
                            and isinstance(child.func, ast.Attribute)
                            and child.func.attr in allowed
                            and (rel, scope) not in allowed[child.func.attr]):
                        offenders.append((rel, scope, child.func.attr))
                    visit(child, scope)

            visit(tree, "<module>")
        assert not offenders, (
            "a membership-set caller appeared outside the allow-list — read "
            "filters take `read_filter_kinds` (#11679): "
            f"{offenders}")


class TestRuleIsACoreKind:
    """#14936 (owner ruling 2026-12-12, Decision 1 Option 1) — `rule` is core.

    `rule` was reachable only as the `agent-ops` pack's objectKind, so a
    business/operating-model source could not name a rule without installing the
    agent pack. The promotion retires `agent-ops:rule` (#2786: one bare name, one
    canonical identity) while keeping rows already stored under it readable.
    """

    def test_rule_is_core_and_the_agent_pack_no_longer_owns_it(self, shipped):
        """The kind is core, the pack declares no kind of its own, and the
        ENFORCEMENT the pack declares still resolves for both spellings.

        One functionality: the promotion happened without leaving either half
        dangling — a core kind the pack still claims would be refused by the
        #2786 guard, and a pack declaration unreachable through `core:` would be
        inert.
        """
        from tortoise.enforcement import resolve_enforcement

        assert "rule" in CANONICAL_OBJECT_KINDS
        assert "rule" in shipped.expand_kind("Object"), (
            "§6's Object row must carry the promoted kind, or a pack cannot "
            "declare `subclassOf: rule`")
        agent_ops = shipped.get_pack("agent-ops")
        assert agent_ops is not None
        assert agent_ops.object_kinds == []
        assert "rule" not in agent_ops.kind_defs
        # The pack's own lifecycle surface rides the CORE kind.
        grounded = [r for r in agent_ops.relations
                    if r.get("predicate") == "groundedIn"]
        assert grounded and grounded[0]["fromKind"] == "core:rule"
        for spelling in ("rule", "core:rule", "agent-ops:rule"):
            assert resolve_enforcement(kind=spelling) == "retry", spelling

    def test_a_stored_agent_ops_rule_row_is_reached_from_both_core_spellings(
            self, shipped):
        """The #7848 / #15643 precedent: `LEGACY_KIND_ALIASES` is the READ path.

        Both directions are asserted — reading either current spelling must
        surface a row stored as `agent-ops:rule` (or its population silently
        disappears), and reading the OLD spelling must still resolve (or an audit
        by the old label returns an empty result). The two current spellings are
        asserted EQUAL because one kind read two ways must never answer narrower
        through one of them.
        """
        bare = shipped.read_filter_kinds("rule")
        core = shipped.read_filter_kinds("core:rule")
        assert "agent-ops:rule" in bare
        assert "agent-ops:rule" in core
        assert set(bare) == set(core), (
            f"one kind, two answers — rule={sorted(bare)} core:rule={sorted(core)}")
        assert "core:rule" in shipped.read_filter_kinds("agent-ops:rule")
        assert "rule" in shipped.read_filter_kinds("agent-ops:rule")

    def test_the_retired_spelling_has_a_sanctioned_convergence_exit(self, tmp_path):
        from tortoise.migrate_kinds import migrate
        from tortoise.sdk import TortoiseSDK

        sdk = TortoiseSDK(db_path=str(tmp_path / "rule_migration.db"))
        try:
            graph = sdk._get_proj().g
            # Seed the spelling as it appears in a graph written before promotion.
            graph.query(
                "CREATE (:Object {id: $i, name: $n, objectKind: 'agent-ops:rule'})",
                params={"i": "legacy-rule", "n": "Legacy rule"},
            )

            migrate(sdk)

            assert graph.query(
                "MATCH (n:Object {id: $i}) RETURN n.objectKind",
                params={"i": "legacy-rule"},
            ).result_set == [["core:rule"]]
            assert not migrate(sdk)
        finally:
            sdk.close()
