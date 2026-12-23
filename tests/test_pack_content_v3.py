"""Tests for pack content v3 (issue #950, epic #909 slice 4b).

Loads the REAL packs from the repo and verifies the converted manifests:
  - product-strategy: full §4 worked example — productDelivery chain
    (JTBD → useCase → feature → userJourney → workflow → requirement →
    component — 7 steps, #405 step-0; the terminal step was `architecture`
    until #15643 replaced it, the problem family anchors it via
    the feature → customerProblem relation), customerProblem subclassOf
    Problem, `requirement`
    declared once as an Object kind (#7848 owner ruling), 2 extractable chain
    edges, extraction activation + enforcement defaults (useCase → retry).
  - dev: epicToCode chain (epic → issue → code) + kindDefs (architectureDoc
    link note); problem-family kinds
    (bug/incident subclassOf Problem) + typed relations (causes/fixes/
    addresses/hasPart) + enforcement (incident → retry).
  - marketing: campaign→content→channel chain (real kind names).
  - pm: kindDefs enrichment for issue/sprint/card.
  - All shipped packs compile with zero validation errors (whole-registry
    compile,
    R-16); dev + product-strategy at 0.3.0 (problem-family expansion),
    marketing/pm at 0.2.0, agent-ops new at 0.1.0, venture new at 0.1.0 (#2725).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001
from tortoise.pack_registry import (
    PackRegistry,
    canonical_kind_axes,
    declared_directions,
    effective_direction,
)


REPO_PACKS_DIR = Path(__file__).resolve().parents[1] / "packs"


@pytest.fixture(scope="module")
def registry():
    """The real repo registry — every shipped pack (agent-ops joined dev,
    marketing, product-strategy, project-management; venture #2725; portfolio
    #9663), converted to manifest v3."""
    r = PackRegistry(REPO_PACKS_DIR)
    n = r.load_all()
    assert n == 9, f"expected 9 packs to load, got {n}"
    assert not r.errors, f"whole-registry compile must be clean: {r.errors}"
    return r


class TestWholeRegistryCompile:
    """R-16: every pack PR must pass the whole-registry compile."""

    def test_all_shipped_packs_load_with_zero_errors(self, registry):
        assert set(registry.packs) == {
            "agent-ops", "dev", "finance", "gtm", "marketing", "portfolio",
            "product-strategy", "pm", "venture",
        }
        assert not registry.errors

    def test_versions_reflect_pack_releases(self, registry):
        # dev + product-strategy bumped to 0.3.0 by the problem-family pack
        # expansion (theme/pullRequest/bug/incident/customerProblem kinds +
        # relations/eventKinds/enforcement — landed from the #2238 dirty-hub
        # salvage); marketing + pm untouched at 0.2.0; agent-ops (#1933) is
        # new at 0.1.0
        for ns in ("dev", "product-strategy"):
            assert registry.get_pack(ns).version == "0.3.0", ns
        for ns in ("marketing", "pm"):
            assert registry.get_pack(ns).version == "0.2.0", ns
        assert registry.get_pack("agent-ops").version == "0.1.0"


class TestProductDeliveryChain:
    """product-strategy: the owner's chain (research-r6 §4, worked example).

    #405 (2026-08-15) made jobToBeDone step-0 of productDelivery; that chain
    stays point-state-shaped (7 steps). The problem family anchors the chain
    via relations instead (feature → customerProblem, cross-pack manifests
    dev:incident → customerProblem) — an OBJECT-kind step (customerProblem)
    could never be a payload pointKind, so it is declared relationally, not
    as a chain position."""

    def test_chain_parsed_with_all_seven_steps(self, registry):
        ps = registry.get_pack("product-strategy")
        assert [c["id"] for c in ps.chains] == ["productDelivery"]
        chain = ps.chains[0]
        assert chain["steps"] == [
            "jobToBeDone", "useCase", "feature", "userJourney",
            "workflow", "requirement", "component",
        ]
        # Chain resolves post-load (zero errors == every step resolved,
        # incl. bare `workflow` → core kind and the new kinds).
        assert not registry.errors

    def test_chain_enforcement_warn(self, registry):
        ps = registry.get_pack("product-strategy")
        assert ps.enforcement_for_chain("productDelivery") == "warn"

    def test_new_kinds_declared(self, registry):
        ps = registry.get_pack("product-strategy")
        assert "requirement" in ps.object_kinds
        # #15643: `architecture` is replaced by these two; it is not declared at
        # all any more (stored rows read through LEGACY_KIND_ALIASES).
        assert "component" in ps.object_kinds
        assert "interface" in ps.object_kinds
        assert "architecture" not in ps.object_kinds
        assert "customerProblem" in ps.object_kinds
        # `architecture: Document` was the last shipped `subclassOf` whose parent
        # is a core ENTITY type rather than an Object child; it went with the
        # kind, and neither replacement declares one (no core kind is their
        # genus).
        # #16665: `capability` now broadens to `core:Object` — the SKOS root,
        # which `normalize_concepts_ontology` keeps in `ontology.concepts` rather
        # than in the legacy `subclassOf` map (same as feature/requirement).
        assert ps.kind_subclasses == {
            "customerProblem": "Problem",
        }
        assert "customerProblem" in ps.kind_defs


class TestArchitectureExpansion:
    """`Document` as an expansion root, and the pair #15643 removed.

    `expand_kind("Document")` must stay a ROOT (slice 4a fix, R6 §6.2a). The
    shipped catalog no longer has a `Document` subclass — `product-strategy:
    architecture` was the last one and #15643 removed it with the kind — so this
    asserts the removal AND that the root still answers; the CAPABILITY (a core
    ENTITY type as a `subclassOf` parent does expand) is pinned where a
    declaration still exists for it, on the v3 format fixture
    (`tests/test_pack_kinds.py::TestCoreEntityExpansionFix::
    test_document_expands_architecture_subclass`).
    """

    def test_document_is_still_an_expansion_root(self, registry):
        expanded = registry.expand_kind("Document")
        assert "Document" in expanded
        assert "product-strategy:architecture" not in expanded

    def test_workitem_expansion_includes_ps_kinds(self, registry):
        """Owner Ruling #2 (#15783): ps:feature/requirement sit directly under core:Object; WorkItem holds issues/cards/tasks."""
        expanded_workitem = registry.expand_kind("WorkItem")
        assert "dev:issue" in expanded_workitem
        assert "pm:card" in expanded_workitem
        assert "product-strategy:feature" not in expanded_workitem
        assert "product-strategy:requirement" not in expanded_workitem
        expanded_object = registry.expand_kind("Object")
        assert "product-strategy:feature" in expanded_object
        assert "product-strategy:requirement" in expanded_object
        assert "venture:condition" in registry.expand_kind("product-strategy:requirement")


class TestRequirementSingleDeclaration:
    """#7848 owner ruling: `requirement` is an Object kind declared ONCE.

    It was a dev pointKind AND a product-strategy objectKind, bridged by
    `equivalentTo`. The ruling makes it an Object declared by product-strategy
    only, so the bridge is gone and dev no longer declares the spelling. (The
    registry still carries `dev:requirement` as a READ alias for stored Points —
    see `test_requirement_legacy_spelling_is_a_read_alias`.)
    """

    def test_ps_declares_it_and_dev_does_not(self, registry):
        ps = registry.get_pack("product-strategy")
        dev = registry.get_pack("dev")
        assert "requirement" in ps.object_kinds
        assert "requirement" not in dev.point_kinds
        assert "requirement" in ps.kind_defs


class TestCapabilityIsNotAFeature:
    """#15684 — owner ruling 2026-12-09 (`#14936`): `capability` is its own
    object kind, NOT a synonym of `feature`.

    The defect this pins out of existence: `feature.synonyms` carried
    `capability`, so a capability was a spelling of "feature" — and *"the
    capability exists and nothing implements it yet"* became a state the model
    could not hold. That gap is the one a capability map exists to reveal.
    """

    def test_capability_is_its_own_object_kind_not_a_feature_synonym(
        self, registry,
    ):
        ps = registry.get_pack("product-strategy")
        # A declared object kind with identity of its own: reachable on the
        # Object axis, defined, and stored as an entity — not a word on a
        # feature's definition.
        assert "capability" in ps.object_kinds
        assert "capability" in ps.kind_defs
        assert "product-strategy:capability" in registry.expand_kind("Object")
        assert ps.store_as("capability") == "entity"
        # The half that FAILS on the unmodified tree: the surface forms that
        # made a capability a spelling of "feature".
        synonyms = ps.kind_defs["feature"].get("synonyms") or []
        assert "capability" not in synonyms
        assert "function" not in synonyms
        # ...and the feature is not DEFINED as one either — a description that
        # OPENS "A capability of the product" restates the synonym in the field
        # the classifier reads most. Narrow on purpose: a later description that
        # legitimately CONTRASTS the two kinds ("… a feature realises part of a
        # capability") is not the synonym defect, so only the leading
        # definitional phrase is banned here.
        description = ps.kind_defs["feature"]["description"].strip().lower()
        assert not description.startswith("a capability"), description[:80]

    def test_a_capability_can_exist_with_no_feature_attached(self, registry):
        """The decisive case: ZERO features is a legal count for a capability.

        What makes that true is the SHAPE of the declaration, not a count: the
        one edge between the two kinds runs feature -> capability, carries
        `many_to_many`, and is an association — so nothing about a capability
        requires a feature to exist before it does.
        """
        ps = registry.get_pack("product-strategy")
        between = [
            r for r in ps.relations
            if {r.get("fromKind"), r.get("toKind")}
            == {"product-strategy:feature", "product-strategy:capability"}
        ]
        assert between, (
            "feature and capability must be connected by a declared relation "
            "(#15684) — without one the two kinds are merely coexisting words"
        )
        for row in between:
            assert row["fromKind"] == "product-strategy:feature", (
                "nothing may make a FEATURE a precondition of a capability: "
                f"the edge runs feature -> capability, got {row['fromKind']} -> "
                f"{row['toKind']}"
            )
            assert row["cardinality"] == "many_to_many", (
                "one capability may be realised by several features (each "
                "embodying part of it) and by none at all, so the declared "
                f"cardinality must not be narrower — got {row['cardinality']}"
            )

    def test_feature_realises_capability_and_the_direction_is_asserted(self, registry):
        ps = registry.get_pack("product-strategy")
        # ⛔ SELECTED BY IDENTITY, not by counting rows carrying the predicate: #15643
        # added a SECOND `realises` row to this pack (`component → capability`), so a
        # `len(rows) == 1` pin counted a sibling declaration rather than this one
        # (measured at the #15712 base move: 2 == 1). The pair is the claim; a second
        # row for the same PAIR is still a duplicate declaration and still reds.
        rows = [r for r in ps.relations
                if r.get("predicate") == "realises"
                and r.get("fromKind") == "product-strategy:feature"
                and r.get("toKind") == "product-strategy:capability"]
        assert len(rows) == 1, (
            "exactly one feature → capability `realises` row must be declared, got "
            f"{[(r.get('fromKind'), r.get('toKind')) for r in rows]}")
        row = rows[0]
        assert row["fromKind"] == "product-strategy:feature"
        assert row["toKind"] == "product-strategy:capability"
        # ASSERTED, not merely accepted: the sense has to resolve for a writer
        # that consumes this row, and it has to be `->` (feature realises the
        # capability — never the capability realising the feature).
        assert effective_direction(row) == "->"
        # The SENSE is what a writer consumes; the provenance prose beside it
        # is not and must not be pinned — a rewording, or a second pack
        # declaring `realises` with the same `->` (declared_directions walks
        # EVERY pack and keys its source by pack name), would false-red here
        # with the invariant intact. Hence a SET of directions: duplicates
        # collapse, an opposed direction still reds.
        resolved = declared_directions(label="realises", registry=registry)
        assert resolved, "the 'realises' row declares no resolvable direction"
        assert {d for d, _ in resolved} == {"->"}

    def test_feature_and_capability_near_misses_are_mutual(self, registry):
        """`nearMisses` is DIRECTIONAL (`kind_index.near_misses()` returns
        declared refs only), and `_near_miss_rerank` demotes a member only when
        the other does NOT name it back — so a one-way `capability -> feature`
        entry would flip every feature/capability near-tie to `capability` on
        declaration alone. Mutual entries make the rerank abstain.
        """
        ps = registry.get_pack("product-strategy")
        assert "capability" in ps.kind_defs["feature"]["nearMisses"]
        assert "feature" in ps.kind_defs["capability"]["nearMisses"]

    def test_capability_declares_a_parent_without_reclaiming_a_core_name(self, registry):
        # #16665: the parent is `core:Object` (not the `core:other` nil
        # fallback #15684 left while no better parent was named). It is a SKOS
        # broader link to the root, so it lives in `ontology.concepts` and in
        # `expand_kind("Object")`, not in the legacy `subclassOf` map.
        assert "product-strategy:capability" in registry.expand_kind("Object"), (
            "capability must sit under core:Object"
        )
        assert "core:other" not in registry.expand_kind("product-strategy:capability"), (
            "capability is still squeezed under the nil fallback bucket"
        )
        # #2786: a manifest that re-declares a name CORE already owns is refused
        # and THE WHOLE PACK IS DROPPED, so the name must stay free. The pack
        # still loading (the fixture asserts zero errors) is the end-to-end half
        # of this proof; this is the direct one.
        assert canonical_kind_axes("capability") == ()


class TestExtractableRelations:
    """The two chain edges opt in; the existing 4 relations stay non-extractable."""

    def test_exactly_two_extractable(self, registry):
        ps = registry.get_pack("product-strategy")
        extractable = [r for r in ps.relations if ps.relation_is_extractable(r)]
        assert len(extractable) == 2
        assert [(r["predicate"], r["fromKind"], r["toKind"]) for r in extractable] == [
            ("addresses", "product-strategy:useCase", "product-strategy:feature"),
            ("addresses", "product-strategy:requirement", "product-strategy:component"),
        ]

    def test_existing_relations_not_extractable(self, registry):
        ps = registry.get_pack("product-strategy")
        for r in ps.relations:
            if r["predicate"] in ("contains", "targets", "competesWith"):
                assert not ps.relation_is_extractable(r)

    def test_list_relations_marks_extractable(self, registry):
        relations = registry.list_relations()
        ps_rels = [r for r in relations if r["pack"] == "product-strategy"]
        extractable = [r for r in ps_rels if r.get("extractable")]
        assert len(extractable) == 2


class TestProductStrategyEnforcement:
    """Extraction config: default warn; useCase/userJourney retry (confusable group)."""

    def test_use_case_retry(self, registry):
        ps = registry.get_pack("product-strategy")
        assert ps.enforcement_for("useCase") == "retry"

    def test_user_journey_retry(self, registry):
        ps = registry.get_pack("product-strategy")
        assert ps.enforcement_for("userJourney") == "retry"

    def test_the_retry_choice_is_declared_on_one_rung_only(self, registry):
        """`useCase` / `userJourney` declare retry on their kindDefs — the
        winning rung — so the `kinds` map must NOT restate it. Content v3
        (#988) carried that second copy; it stayed dead config through the
        point-kind era (FIX P kept them out of the index) and through
        #15150's promotion to object kinds (kindDefs is read first), and it
        is removed HERE — the promotion itself never touched it, which is why
        the pin reddened before this change. The same shape `test_venture_pack`
        pins for asset/condition: one home for the choice, so it cannot drift
        between rungs. Re-adding the map reds here."""
        ps = registry.get_pack("product-strategy")
        assert ps.extraction["enforcement"]["kinds"] == {}

    def test_default_warn_for_other_kinds(self, registry):
        ps = registry.get_pack("product-strategy")
        assert ps.enforcement_for("product") == "warn"
        assert ps.enforcement_for("feature") == "warn"

    def test_activation(self, registry):
        ps = registry.get_pack("product-strategy")
        assert ps.extraction["active"] is True
        assert ps.extraction["sourceTypes"] == ["conversation", "document"]
        assert ps.is_active_for("conversation")
        assert ps.is_active_for("document")
        assert not ps.is_active_for("github_issue")


class TestDevManifest:
    """dev: epicToCode chain + kindDefs (architectureDoc link),
    problem-family kinds/relations/enforcement/eventKinds."""

    def test_epic_to_code_chain(self, registry):
        dev = registry.get_pack("dev")
        assert [c["id"] for c in dev.chains] == ["epicToCode"]
        assert dev.chains[0]["steps"] == ["epic", "issue", "code"]
        assert dev.enforcement_for_chain("epicToCode") == "warn"

    def test_problem_family_subclass_wiring(self, registry):
        # dev-side half of the Problem canonicalization (pack_registry.py
        # CANONICAL_OBJECT_KINDS += Problem): re-parenting bug/incident off
        # Problem must fail the suite, not just keep the compile clean.
        dev = registry.get_pack("dev")
        assert dev.kind_subclasses == {
            "epic": "Project", "issue": "WorkItem",
            "pullRequest": "WorkItem", "bug": "Problem",
            "technicalDebt": "Problem",
            # #7860 step 1: `indicator` is a CORE Object kind, so the pack keeps
            # its DORA/DRIVE scoping as a SUBCLASS rather than a declaration — a
            # manifest that declared the core-owned name is refused and DROPPED
            # with the whole pack (the #2786 canonical-collision guard).
            "doraMetric": "indicator",
        }
        assert "doraMetric" in dev.object_kinds
        assert "indicator" not in dev.object_kinds, (
            "the pack re-declared a core-owned Object kind — that is the shape the "
            "canonical-collision guard refuses, which isolates `dev` and takes "
            "`product-strategy`'s `depends_on: dev` with it")
        assert "dev:doraMetric" in registry.expand_kind("indicator")
        # consumer-facing contract (#15783 Owner Ruling #1):
        # Problem expands to dev:bug, dev:technicalDebt, product-strategy:customerProblem;
        # dev:incident and core:risk (with dev:risk as its read alias) are detached
        # directly to core:Object.
        for kind in ("dev:bug", "dev:technicalDebt", "product-strategy:customerProblem"):
            assert kind in registry.expand_kind("Problem"), kind
        assert "dev:incident" not in registry.expand_kind("Problem")
        assert "dev:incident" in registry.expand_kind("Object")
        assert "core:risk" not in registry.expand_kind("Problem")
        assert "core:risk" in registry.expand_kind("Object")
        assert "dev:risk" in registry.expand_kind("core:risk")
        assert "theme" in dev.object_kinds
        assert "pullRequest" in dev.object_kinds
        assert "bug" in dev.object_kinds
        assert "incident" in dev.object_kinds

    def test_problem_family_relations(self, registry):
        # Compile validates only fromKind/toKind resolution — predicate,
        # direction and mechanism are otherwise free — so the typed edges
        # of the problem-family delta need a content pin (subset form so
        # future benign dev relations don't churn this test).
        dev = registry.get_pack("dev")
        rels = {(r["predicate"], r["fromKind"], r["toKind"], r.get("mechanism"))
                for r in dev.relations}
        assert {
            ("hasPart", "dev:theme", "dev:epic", "coherence"),
            ("causes", "dev:bug", "dev:incident", "IMPL"),
            ("fixes", "dev:pullRequest", "dev:bug", "IMPL"),
            ("addresses", "dev:issue", "dev:incident", "IMPL"),
            ("addresses", "dev:pullRequest", "dev:issue", "IMPL"),
            ("manifests", "dev:incident", "product-strategy:customerProblem", "IMPL"),
        } <= rels

    def test_problem_family_relations_ps(self, registry):
        # the product-strategy half of the typed-edge delta. The cross-pack
        # bridge (a dev incident manifests a customer problem) lives in the
        # dependent `dev` pack per the #11656 ruling and is pinned above.
        ps = registry.get_pack("product-strategy")
        # `r.get(...)`: the pack also carries DECLARATION-ONLY rows (old format,
        # `from`/`to`, no `mechanism` — `pm:onBoard`'s shape, and since #15195 the
        # two choice-set words `competesWith` / `options`), which bind no kind pair
        # and no mechanism BY DESIGN. Indexing the keys made this pin fail on a
        # row whose whole purpose is to declare without binding.
        rels = {(r.get("predicate"), r.get("fromKind"), r.get("toKind"),
                 r.get("mechanism"))
                for r in ps.relations}
        assert ("addresses", "product-strategy:feature",
                "product-strategy:customerProblem", "IMPL") in rels
        dev_rels = {(r.get("predicate"), r.get("fromKind"), r.get("toKind"),
                     r.get("mechanism"))
                    for r in registry.get_pack("dev").relations}
        assert ("manifests", "dev:incident",
                "product-strategy:customerProblem", "IMPL") in dev_rels

    def test_problem_family_kind_axis(self, registry):
        # `bug` moved pointKind -> objectKind (a Problem subclass). #15683 (owner
        # ruling 2026-12-09) moved `risk` the same way, for the same reason
        # #7848 moved `requirement`: it is a hazard that is MANAGED, not a belief
        # that is weighed — its likelihood is the EP confidence, not a declared
        # field. So `risk` now completes the family as REAL STRUCTURE
        # (incident = has occurred, bug = defect in the code, risk = has not
        # occurred yet) instead of the prose parenthetical that used to point at
        # it from three descriptions.
        #
        # store_as inference keys off point-kind membership first, so this is
        # LOAD-BEARING for extraction typing and is pinned deliberately:
        # `risk` stores as an ENTITY now (linkable: ownedBy, causes -> incident,
        # the requirement it threatens), where it used to store as a claim.
        dev = registry.get_pack("dev")
        # #16871: `risk` was promoted to core:risk (core:objectTypes, with the
        # `dev:risk` read alias); the dev pack no longer declares it.
        assert "risk" not in dev.object_kinds
        assert "risk" not in dev.point_kinds
        assert "bug" not in dev.point_kinds
        # the point axis still has a member, so the split is exercised both ways
        assert "technicalDebt" in dev.point_kinds
        assert dev.store_as("bug") == "entity"
        assert dev.store_as("technicalDebt") == "claim"

    def test_problem_family_kinddefs(self, registry):
        dev = registry.get_pack("dev")
        for kind in ("theme", "pullRequest", "bug", "incident", "runbook"):
            assert kind in dev.kind_defs, kind
        assert "risk" not in dev.kind_defs

    def test_problem_family_memory_granularity(self):
        # dev's memory_granularity was rewritten to the problem-family
        # framing; it feeds value_extractor.compile_value_brief (S1/S2/S4
        # extraction prompts) and is dropped by the PackManifest dataclass,
        # so pin it at the raw-manifest text level.
        raw = (Path(__file__).resolve().parents[1] / "packs" / "dev" /
               "manifest.yaml").read_text()
        assert "Durable: problem-family reasoning" in raw
        assert "incident root causes" in raw
        assert "chosen vs rejected mitigations" in raw
        assert "Ephemeral: issue/PR numbers" in raw

    def test_problem_family_enforcement(self, registry):
        dev = registry.get_pack("dev")
        assert dev.enforcement_for("incident") == "retry"
        # no `risk` rule is declared on dev, and none is implied by the axis
        # move: the default `warn` stands (#15683).
        assert dev.enforcement_for("risk") == "warn"
        # default-warn probes: unrelated kinds are not swept into retry
        assert dev.enforcement_for("bug") == "warn"
        assert dev.enforcement_for("epic") == "warn"

    def test_problem_family_event_kinds(self, registry):
        dev = registry.get_pack("dev")
        for kind in ("prOpened", "prReviewed", "prMerged", "prClosed",
                     "incidentDeclared", "incidentResolved"):
            assert kind in dev.event_kinds, kind

    def test_kinddefs_present(self, registry):
        dev = registry.get_pack("dev")
        for kind in ("epic", "issue", "code"):
            assert kind in dev.kind_defs

    def test_requirement_is_not_a_dev_kinddef(self, registry):
        # #7848: dev no longer declares `requirement` at all — the Object kind
        # is product-strategy's. The former cross-pack link note is gone with it.
        dev = registry.get_pack("dev")
        assert "requirement" not in dev.kind_defs
        assert "requirement" not in dev.point_kinds

    def test_architecture_doc_link_note(self, registry):
        # #15643: the note names the SUCCESSOR kind — `product-strategy:architecture`
        # was retired with the concept it labelled. `architectureDoc` itself stays
        # on the document-GENRE axis (out of scope), and its `nearMisses` target
        # must still resolve cross-pack or the whole `dev` pack is isolated.
        dev = registry.get_pack("dev")
        desc = dev.kind_defs["architectureDoc"]["description"]
        assert "product-strategy:component" in desc
        assert "product-strategy:architecture" not in desc
        # nearMisses target `component` resolves cross-pack (single ns)
        assert not registry.errors


class TestMarketingManifest:
    """marketing: campaign→content→channel chain using the real kind names."""

    def test_campaign_to_channel_chain(self, registry):
        mkt = registry.get_pack("marketing")
        assert [c["id"] for c in mkt.chains] == ["campaignToChannel"]
        assert mkt.chains[0]["steps"] == ["campaign", "content", "channel"]
        # All steps are real declared marketing kinds
        for step in mkt.chains[0]["steps"]:
            assert step in (
                mkt.object_kinds + mkt.point_kinds
                + mkt.document_kinds + mkt.event_kinds
            )

    def test_kinddefs_present(self, registry):
        mkt = registry.get_pack("marketing")
        for kind in ("campaign", "content", "channel"):
            assert kind in mkt.kind_defs


class TestProjectManagementManifest:
    """pm: kindDefs enrichment for issue/sprint/card (eventKinds enrichment)."""

    def test_kinddefs_for_issue_sprint_card(self, registry):
        pm = registry.get_pack("pm")
        for kind in ("issue", "sprint", "card"):
            assert kind in pm.kind_defs
            assert pm.kind_defs[kind]["description"]

    def test_existing_ontology_intact(self, registry):
        pm = registry.get_pack("pm")
        assert "cardCreated" in pm.event_kinds
        assert "sprintCompleted" in pm.event_kinds
        preds = {r["predicate"] for r in pm.relations}
        assert {"blocks", "partOfSprint", "assignedTo", "onBoard"} <= preds
