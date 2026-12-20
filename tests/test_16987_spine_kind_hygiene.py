"""Tests for #16987 — Business Spine kind hygiene and offline precision fixture."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tortoise.admission import (  # noqa: E402
    admit_entities,
    declared_kind_universe,
)
from tortoise.extractor_v2 import extract_session_v2  # noqa: E402
from tortoise.spine_kind_hygiene import (  # noqa: E402
    BUSINESS_SPINE_KINDS,
    apply_spine_kind_hygiene,
    is_business_spine_kind,
)

SCORER_PATH = REPO_ROOT / "evals/business-mapping/score_spine_kind_precision.py"
FIXTURE_PATH = (
    REPO_ROOT / "evals/business-mapping/05-spine-kind-precision.json"
)


def _load_scorer():
    spec = importlib.util.spec_from_file_location(
        "score_spine_kind_precision", SCORER_PATH
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class TestSpineKindHygieneGuard:
    @pytest.mark.parametrize(
        "name,kind",
        [
            ("_absorbed_point_result", "product-strategy:component"),
            ("_authorize_workspace_access", "product-strategy:component"),
            ("projection_eviction.py", "product-strategy:component"),
            ("tortoise/sense_making.py", "product-strategy:component"),
            ("business_spine_projection()", "product-strategy:component"),
            ("camelCaseHelper()", "product-strategy:feature"),
            ("UPPER_SNAKE_CONST", "product-strategy:feature"),
            ("git_rev_parse", "product-strategy:product"),
            ("module.sub.attr", "product-strategy:customerProblem"),
            ("tortoise/admission.py", "core:goal"),
        ],
    )
    def test_code_symbols_reclassified_out_of_spine_not_dropped(self, name, kind):
        # #15909 Decision 3: code symbols stay extractable.
        action, normalized, reason = apply_spine_kind_hygiene(
            name, kind, installed_namespaces=frozenset({"dev"})
        )
        assert action == "reclassify"
        assert normalized == "dev:code"
        assert is_business_spine_kind(normalized) is False
        assert reason.startswith("code_symbol")

    def test_code_symbol_falls_back_to_core_artifact_without_dev_pack(self):
        for installed in (frozenset(), frozenset({"product-strategy"})):
            action, normalized, reason = apply_spine_kind_hygiene(
                "_absorbed_point_result",
                "product-strategy:component",
                installed_namespaces=installed,
            )
            assert action == "reclassify"
            assert normalized == "core:artifact"
            assert reason.startswith("code_symbol")

    def test_handler_allows_dev_in_catalog_when_namespaces_unspecified(self):
        action, normalized, _ = apply_spine_kind_hygiene(
            "foo_bar()", "product-strategy:feature", installed_namespaces=None
        )
        assert action == "reclassify"
        assert normalized in {"dev:code", "core:artifact"}

    @pytest.mark.parametrize(
        "name,kind,reason",
        [
            ("goal", "core:goal", "bare_kind_echo"),
            ("the goal", "core:goal", "bare_kind_echo"),
            ("product", "product-strategy:product", "bare_kind_echo"),
            ("the product", "product-strategy:product", "bare_kind_echo"),
            ("feature", "product-strategy:feature", "bare_kind_echo"),
            ("the feature", "product-strategy:feature", "bare_kind_echo"),
            ("component", "product-strategy:component", "bare_kind_echo"),
            ("customer", "product-strategy:customerSegment", "bare_kind_echo"),
            ("segment", "product-strategy:customerSegment", "bare_kind_echo"),
            ("#16668", "core:goal", "bare_ticket_ref"),
            ("PR #16976", "core:goal", "bare_ticket_ref"),
            ("ISSUE-1234", "product-strategy:feature", "bare_ticket_ref"),
            ("ticket 1234", "product-strategy:customerProblem", "bare_ticket_ref"),
            ("Issue #42", "product-strategy:component", "bare_ticket_ref"),
        ],
    )
    def test_bare_kind_echoes_and_ticket_refs_dropped(self, name, kind, reason):
        action, normalized, got_reason = apply_spine_kind_hygiene(
            name, kind, installed_namespaces=frozenset({"dev"})
        )
        assert action == "drop"
        assert normalized == ""
        assert got_reason == reason

    @pytest.mark.parametrize(
        "name,kind",
        [
            ("the pause fix", "product-strategy:feature"),
            ("the product-teams page", "product-strategy:product"),
            ("the per-dimension stop table", "product-strategy:customerProblem"),
            ("the follower band setting", "product-strategy:feature"),
            ("the fresh-context reviewer", "product-strategy:customerSegment"),
            ("dispatch-scout", "product-strategy:customerSegment"),
            ("the agent-infra orchestrator", "product-strategy:market"),
        ],
    )
    def test_deictic_session_phrases_dropped(self, name, kind):
        action, normalized, reason = apply_spine_kind_hygiene(
            name, kind, installed_namespaces=frozenset({"dev"})
        )
        assert action == "drop"
        assert normalized == ""
        assert reason == "deictic_session_phrase"

    @pytest.mark.parametrize(
        "name,kind",
        [
            ("Tortoise", "product-strategy:product"),
            ("Premise Cloud", "product-strategy:product"),
            ("Stripe Billing", "product-strategy:product"),
            ("Business Spine", "product-strategy:feature"),
            ("Semantic Memory Search", "product-strategy:feature"),
            ("Hard-Constraint Feasibility Gate", "product-strategy:feature"),
            ("FalkorDB Graph Engine", "product-strategy:component"),
            ("Postgres Event Record", "product-strategy:component"),
            ("MCP Server", "product-strategy:component"),
            ("B2B SaaS Engineering Teams", "product-strategy:customerSegment"),
            ("Series A Technical Founders", "product-strategy:customerSegment"),
            ("AI Agent Developers", "product-strategy:customerSegment"),
            ("Context loss across coding sessions", "product-strategy:customerProblem"),
            ("Silent stale cache during graph eviction", "product-strategy:customerProblem"),
            ("Reach 95% Business Spine precision on agent sessions", "core:goal"),
            ("Sub-2s Business Spine p95 latency", "core:goal"),
            ("C++ SDK", "product-strategy:product"),
            ("OAuth 2.0 Login", "product-strategy:feature"),
            ("GraphQL API", "product-strategy:component"),
            ("v2 Onboarding", "product-strategy:feature"),
            ("SOC 2 Compliance", "product-strategy:feature"),
        ],
    )
    def test_genuine_business_entities_kept_with_100_percent_recall(self, name, kind):
        action, normalized, reason = apply_spine_kind_hygiene(
            name, kind, installed_namespaces=frozenset({"dev"})
        )
        assert action == "keep"
        assert normalized == kind
        assert reason == "business_entity"

    def test_non_spine_kinds_untouched(self):
        action, normalized, reason = apply_spine_kind_hygiene(
            "_absorbed_point_result", "dev:code"
        )
        assert (action, normalized) == ("keep", "dev:code")
        assert reason == "not_business_spine_kind"
        action, normalized, reason = apply_spine_kind_hygiene(
            "goal", "core:plan"
        )
        assert (action, normalized) == ("keep", "core:plan")
        assert reason == "not_business_spine_kind"

    def test_spine_kind_membership_covers_camel_case_namespaced(self):
        for kind in BUSINESS_SPINE_KINDS:
            assert is_business_spine_kind(kind)
        assert is_business_spine_kind("goal")
        assert not is_business_spine_kind("core:plan")


class TestOfflineBenchmarkScorer:
    def test_fixture_contract_and_code_adjacent_positives(self):
        data = json.loads(FIXTURE_PATH.read_text())
        for key in (
            "title", "description", "question", "failure_means",
            "label_schema", "source_of_truth", "bands", "items",
        ):
            assert key in data, key
        names = {item["name"] for item in data["items"]}
        assert {"C++ SDK", "OAuth 2.0 Login", "GraphQL API",
                "v2 Onboarding", "SOC 2 Compliance"}.issubset(names)
        assert {"_absorbed_point_result", "projection_eviction.py",
                "#16668", "the product", "the pause fix"}.issubset(names)

    def test_scorer_passes_with_zero_spine_fp_and_full_recall(self):
        scorer = _load_scorer()
        report = scorer.evaluate(FIXTURE_PATH, installed_namespaces=None)
        assert report["passed"] is True, report["failures"]
        assert report["business_spine_precision"] == 1.0
        assert report["business_spine_recall"] == 1.0
        assert report["false_positive_rate"] == 0.0
        cats = report["by_category"]
        assert cats["code_symbol"]["ok"] == cats["code_symbol"]["total"]
        assert cats["ticket_ref"]["ok"] == cats["ticket_ref"]["total"]
        assert cats["kind_echo"]["ok"] == cats["kind_echo"]["total"]
        assert cats["session_phrase"]["ok"] == cats["session_phrase"]["total"]
        assert cats["positive"]["ok"] == cats["positive"]["total"]
        assert cats["positive_edge"]["ok"] == cats["positive_edge"]["total"]

    def test_scorer_core_only_uses_core_artifact_fallback(self):
        scorer = _load_scorer()
        report = scorer.evaluate(
            FIXTURE_PATH, installed_namespaces=frozenset()
        )
        assert report["passed"] is True, report["failures"]
        assert report["expected_reclassify_kind"] == "core:artifact"

    def test_disabling_hygiene_guard_reddens_scorer(self):
        scorer = _load_scorer()

        def disabled_guard(name, kind, *, installed_namespaces=None, context=None):
            return "keep", str(kind or ""), "disabled"

        report = scorer.evaluate(FIXTURE_PATH, guard=disabled_guard)
        assert report["passed"] is False
        assert report["exit_code"] == 1
        assert report["false_positive_rate"] > 0.0
        assert report["false_positive_spine"] > 0

    def test_cli_exit_codes(self):
        scorer = _load_scorer()
        assert scorer.main([]) == 0
        assert scorer.main(["--core-only"]) == 0


class TestAdmissionIntegration:
    def test_admission_reclassifies_code_and_drops_noise(self):
        batch = {
            "entities": [
                {"name": "Tortoise", "kind": "product-strategy:product"},
                {"name": "Business Spine", "kind": "product-strategy:feature"},
                {"name": "B2B SaaS Engineering Teams",
                 "kind": "product-strategy:customerSegment"},
                {"name": "_absorbed_point_result",
                 "kind": "product-strategy:component"},
                {"name": "tortoise/sense_making.py",
                 "kind": "product-strategy:component"},
                {"name": "foo_bar()", "kind": "product-strategy:component"},
                {"name": "#16668", "kind": "core:goal"},
                {"name": "PR #16976", "kind": "core:goal"},
                {"name": "the product", "kind": "product-strategy:product"},
                {"name": "goal", "kind": "core:goal"},
                {"name": "the pause fix", "kind": "product-strategy:feature"},
            ],
            "points": [], "events": [], "operators": [], "relations": [],
        }
        result = admit_entities(
            batch,
            universe=declared_kind_universe(),
            installed_namespaces=frozenset({"dev"}),
        )
        admitted = {e["name"]: e["kind"] for e in result["entities"]}
        assert admitted["Tortoise"] == "product-strategy:product"
        assert admitted["Business Spine"] == "product-strategy:feature"
        assert admitted["B2B SaaS Engineering Teams"] == (
            "product-strategy:customerSegment"
        )
        for symbol in (
            "_absorbed_point_result", "tortoise/sense_making.py", "foo_bar()"
        ):
            assert admitted[symbol] == "dev:code"
        for noise in (
            "#16668", "PR #16976", "the product", "goal", "the pause fix"
        ):
            assert noise not in admitted
        demoted = {
            d["name"]: d["verdict"] for d in result["demoted"]
            if d["section"] == "entities"
        }
        assert demoted["#16668"] == "bare_ticket_ref"
        assert demoted["PR #16976"] == "bare_ticket_ref"
        assert demoted["the product"] == "bare_kind_echo"
        assert demoted["goal"] == "bare_kind_echo"
        assert demoted["the pause fix"] == "deictic_session_phrase"
        stats = result["stats"]
        assert stats["reclassified_code_symbol"] == 3
        assert stats["bare_ticket_ref"] == 2
        assert stats["bare_kind_echo"] == 2
        assert stats["deictic_session_phrase"] == 1

    def test_core_only_code_symbols_are_not_restored_to_spine_by_abstention(self):
        batch = {
            "entities": [
                {"name": "Tortoise", "kind": "core:organization"},
                {"name": "_absorbed_point_result",
                 "kind": "product-strategy:component"},
                {"name": "projection_eviction.py",
                 "kind": "product-strategy:component"},
            ],
            "points": [], "events": [], "operators": [], "relations": [],
        }
        result = admit_entities(
            batch,
            universe=declared_kind_universe(active=frozenset()),
            installed_namespaces=frozenset(),
        )
        assert result["applied"] is True
        admitted = {e["name"]: e["kind"] for e in result["entities"]}
        assert admitted == {"Tortoise": "core:organization"}
        demoted = {
            d["name"]: (d["verdict"], d["kind"]) for d in result["demoted"]
            if d["section"] == "entities"
        }
        assert demoted["_absorbed_point_result"] == (
            "not_declared", "core:artifact"
        )
        assert demoted["projection_eviction.py"] == (
            "not_declared", "core:artifact"
        )
        assert all(
            not is_business_spine_kind(k) for k in admitted.values()
        )

    def test_core_only_code_symbol_only_batch_does_not_abstain(self):
        batch = {
            "entities": [
                {"name": "_absorbed_point_result",
                 "kind": "product-strategy:component"},
                {"name": "projection_eviction.py",
                 "kind": "product-strategy:component"},
            ],
            "points": [], "events": [], "operators": [], "relations": [],
        }
        result = admit_entities(
            batch,
            universe=declared_kind_universe(active=frozenset()),
            installed_namespaces=frozenset(),
        )
        assert result["applied"] is True
        assert result["entities"] == []
        assert {
            (d["name"], d["verdict"], d["kind"]) for d in result["demoted"]
        } == {
            ("_absorbed_point_result", "not_declared", "core:artifact"),
            ("projection_eviction.py", "not_declared", "core:artifact"),
        }

    def test_noise_only_batch_is_judged_not_abstained(self):
        batch = {
            "entities": [
                {"name": "#16668", "kind": "core:goal"},
                {"name": "the product", "kind": "product-strategy:product"},
            ],
            "points": [], "events": [], "operators": [], "relations": [],
        }
        result = admit_entities(
            batch,
            universe=declared_kind_universe(),
            installed_namespaces=frozenset({"dev"}),
        )
        assert result["applied"] is True
        assert result["entities"] == []
        assert {d["name"] for d in result["demoted"]} == {
            "#16668", "the product"
        }

    def test_extractor_pipeline_routes_candidates_through_hygiene(self):
        conversation = [{
            "role": "user",
            "content": (
                "We build Tortoise and Business Spine for B2B SaaS Engineering "
                "Teams. The helper _absorbed_point_result in "
                "tortoise/sense_making.py and issue #16668 came up. "
                "The product and the pause fix were discussed."
            ),
        }]
        payload = {
            "entities": [
                {"name": "Tortoise", "kind": "product-strategy:product",
                 "lifecycle": "created", "supersedes": None, "note": None},
                {"name": "Business Spine", "kind": "product-strategy:feature",
                 "lifecycle": "created", "supersedes": None, "note": None},
                {"name": "B2B SaaS Engineering Teams",
                 "kind": "product-strategy:customerSegment",
                 "lifecycle": "created", "supersedes": None, "note": None},
                {"name": "_absorbed_point_result",
                 "kind": "product-strategy:component",
                 "lifecycle": "created", "supersedes": None, "note": None},
                {"name": "tortoise/sense_making.py",
                 "kind": "product-strategy:component",
                 "lifecycle": "created", "supersedes": None, "note": None},
                {"name": "#16668", "kind": "core:goal",
                 "lifecycle": "created", "supersedes": None, "note": None},
                {"name": "the product", "kind": "product-strategy:product",
                 "lifecycle": "created", "supersedes": None, "note": None},
                {"name": "the pause fix", "kind": "product-strategy:feature",
                 "lifecycle": "created", "supersedes": None, "note": None},
            ],
            "events": [],
            "points": [{
                "content": "Tortoise and Business Spine serve B2B SaaS Engineering Teams.",
                "pointKind": "statement",
                "about_entities": ["Tortoise", "Business Spine",
                                   "B2B SaaS Engineering Teams"],
            }],
            "operators": [],
            "chain_notes": [],
            "link_before_create": [],
        }

        class _Model:
            def __init__(self):
                self.calls = []

            def complete(self, *, system, user, max_tokens=None):
                self.calls.append((system, user))
                if "STORY SUMMARIZER" in system:
                    return "The session discussed Tortoise and Business Spine."
                return json.dumps(payload)

        out = extract_session_v2(_Model(), conversation)
        entities = out["embed_list"]["entities"]
        by_name = {e["name"]: e["kind"] for e in entities}
        assert by_name["Tortoise"] == "product-strategy:product"
        assert by_name["Business Spine"] == "product-strategy:feature"
        assert by_name["B2B SaaS Engineering Teams"] == (
            "product-strategy:customerSegment"
        )
        # Extractor keeps the catalog union when sdk is None → dev pack.
        assert by_name["_absorbed_point_result"] == "dev:code"
        # Earlier VET may already discard a path-shaped or ticket-shaped name;
        # either way it must never reach a Business Spine kind.
        for noise in (
            "tortoise/sense_making.py", "#16668", "the product",
            "the pause fix",
        ):
            assert by_name.get(noise) not in BUSINESS_SPINE_KINDS
        assert all(
            not is_business_spine_kind(k) or n in {
                "Tortoise", "Business Spine", "B2B SaaS Engineering Teams"
            }
            for n, k in by_name.items()
        )
