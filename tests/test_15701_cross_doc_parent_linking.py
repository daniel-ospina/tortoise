"""``#15701`` — cross-document parent linking and the live decision ladder.

**What this file measures, and why each case is a PRODUCT behaviour.** Stage 3
(``connection_dispatch``) searched only the CURRENT document batch for a part's
parent, so ``T-cross-document`` measured ``relation_recall 0.000`` while stage 1
had already reused doc A's product id (``reuse_ok 1.000``): the parent existed
and nothing asked for it. The cases below are the behaviour that gap cost —
a feature in doc B linked to the product doc A created, with the DECLARED
direction; an unrelated feature left alone; ambiguity resolved (or refused)
through the ladder the capture actually runs; and the spend of that ladder
reaching the session's own LLM totals.

⛔ Nothing here touches a graph, a model or the network: the dispatch is a pure
planner, the read is driven over a fake projection, and every rung is a stub.
Run:

    TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_15701_cross_doc_parent_linking.py -v
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from tortoise.connection_dispatch import (
    CONTAINER_FIRST,
    CONTAINMENT_DIRECTION,
    NONE,
    containment_declarations,
    dispatch_connections,
)

#: Doc A's product — the entity an EARLIER capture minted, in the shape the
#: caller's bounded store read returns it.
STORED_PRODUCT = {"id": "obj-tortoise", "name": "Tortoise",
                  "kind": "product-strategy:product", "summary": ""}

#: Doc B's batch: it names the feature and NOT the product (`#14911`'s own
#: ``xdoc-b`` text), which is exactly why a batch-only search can never link it.
DOC_B_ENTITIES = [{"name": "hot-region compaction",
                   "kind": "product-strategy:feature"}]
DOC_B_POINTS = [{
    "content": "The capability is called hot-region compaction and it exists "
               "to keep the read path under 50 milliseconds.",
    "about_entities": ["hot-region compaction"],
}]


def _doc_b(**overrides: Any) -> dict:
    batch = {
        "entities": [dict(e) for e in DOC_B_ENTITIES],
        "points": [dict(p) for p in DOC_B_POINTS],
        "events": [], "operators": [], "relations": [],
    }
    batch |= overrides
    return batch


class _Decider:
    """The seam's ``classify_decider`` shape — ``(items) -> (choices, stats)``.

    ``answer`` is the label it agrees on; ``None`` means it never agrees (three
    rounds, three different answers), which is what makes the ladder escalate.
    """

    def __init__(self, answer: str | None) -> None:
        self.answer = answer
        self.calls = 0

    def __call__(self, items: list[tuple[str, str, Any]]
                 ) -> tuple[dict[str, str], dict]:
        self.calls += 1
        out: dict[str, str] = {}
        for item_id, _text, offered in items:
            if self.answer is None:
                # ⛔ The DECLINED shape the real seam produces: an item with no
                # assignment. `classify_tail` answers exactly this way when it
                # cannot decide, and `_majority_choice` counts only offered labels
                # — so a decline can never be mistaken for an answer.
                continue
            if self.answer in offered:
                out[item_id] = self.answer
        return out, {"calls": 1, "cost_usd": 0.0005, "cost_reported": True}


class _Escalate:
    """The caller's LLM rung — ``(item_id, text, offered) -> label | None``."""

    def __init__(self, answer: str | None) -> None:
        self.answer = answer
        self.calls: list[str] = []

    def __call__(self, item_id: str, text: str,
                 offered: Sequence[str]) -> str | None:
        self.calls.append(item_id)
        return self.answer if self.answer in offered else None


def _container_end(relation: dict, declarations) -> str:
    """Which END of an emitted containment row the DECLARATION says is the container.

    ⛔ This is the reversed-arrow test, and it reads the declaration rather than a
    literal: ``contains`` is written container-first, ``partOf`` part-first, and a
    test that hardcoded either would stop noticing the day a pack changes it.
    """
    predicate = relation["predicate"]
    direction = CONTAINMENT_DIRECTION[predicate]
    assert direction in (CONTAINER_FIRST, "part_first"), predicate
    declared = {d.predicate: d for d in declarations}
    assert predicate in declared, (
        f"{predicate!r} is not a declared containment predicate")
    assert declared[predicate].written_as == direction
    return relation["src"] if direction == CONTAINER_FIRST else relation["dst"]


class TestCrossDocumentParentLinking:
    """Doc A's product + doc B's feature — the link `T-cross-document` never made."""

    def test_the_stored_product_becomes_the_features_parent(self) -> None:
        declarations = containment_declarations()
        escalated = _Escalate("Tortoise")
        out = dispatch_connections(
            _doc_b(), escalate=escalated, store_entities=[STORED_PRODUCT])
        assert len(out["relations"]) == 1, out["relations"]
        relation = out["relations"][0]
        assert relation["dst"] == "hot-region compaction"
        # ⛔ DIRECTION, from the declaration: the container end must be the
        # EXISTING product, never the new feature.
        assert _container_end(relation, declarations) == "Tortoise"
        assert relation["predicate"] in CONTAINMENT_DIRECTION
        # The rung that answered is recorded, not inferred.
        assert out["decisions"][0]["rung"] == "escalated"
        assert out["stats"]["store_parents_used"] == [
            {"name": "Tortoise", "id": "obj-tortoise"}]
        # The stored parent is OFFERED, never bound by a band: the model answered.
        assert escalated.calls, "the stored parent must be a closed choice"

    def test_an_unrelated_feature_is_left_alone_when_the_rung_says_none(self) -> None:
        """The sole stored product is NOT auto-bound — the answer may be `none`."""
        out = dispatch_connections(
            _doc_b(), escalate=_Escalate(NONE),
            store_entities=[STORED_PRODUCT])
        assert out["relations"] == []
        assert out["decisions"][0]["band"] == "held"
        assert out["stats"]["store_parents_held"] == 1

    def test_with_no_rung_armed_nothing_is_bound_and_nothing_is_written(
            self) -> None:
        """Fail-closed: a stored parent with no ladder is `held`, not guessed."""
        out = dispatch_connections(_doc_b(), store_entities=[STORED_PRODUCT])
        assert out["relations"] == []
        assert out["operators"] == []
        assert out["decisions"][0]["band"] == "held"
        assert out["decisions"][0]["rung"] == "held"

    def test_a_parent_the_document_names_preempts_the_stored_one(self) -> None:
        """In-batch precedence: a document that names its own parent answered.

        Doc B names ``Tortoise`` itself here, so the stored row must not appear as
        a second candidate — offering both is how one feature acquires two parents.
        """
        batch = _doc_b(
            entities=[
                {"name": "Tortoise", "kind": "product-strategy:product"},
                {"name": "hot-region compaction",
                 "kind": "product-strategy:feature"},
            ],
            points=[{
                "content": "Tortoise ships hot-region compaction.",
                "about_entities": ["Tortoise", "hot-region compaction"]}],
        )
        escalated = _Escalate(None)
        out = dispatch_connections(batch, escalate=escalated,
                                   store_entities=[STORED_PRODUCT])
        assert out["stats"]["store_parents_used"] in ([], None)
        assert escalated.calls == [], "the stored population was offered anyway"
        assert len(out["relations"]) == 1
        assert out["decisions"][0]["band"] == "band"

    def test_a_part_the_document_already_scoped_skips_the_store(self) -> None:
        """An existing containment edge answers the question; no second parent."""
        batch = _doc_b(relations=[{"src": "Tortoise",
                                   "dst": "hot-region compaction",
                                   "predicate": "contains"}])
        escalated = _Escalate("Tortoise")
        out = dispatch_connections(batch, escalate=escalated,
                                   store_entities=[STORED_PRODUCT])
        assert escalated.calls == []
        assert out["relations"] == []

    def test_a_declared_partner_is_matched_through_punctuation(self) -> None:
        """A stored name is matched on TOKENS, so `Acme, Inc.` is found in `Acme Inc`.

        The mention test compared a punctuation-preserving fold of the NAME against
        tokenised TEXT, so an ordinary company name could never pass and the
        cross-document declared arm was a silent no-op for it.
        """
        batch = {
            "entities": [{"name": "hot-region compaction",
                          "kind": "product-strategy:feature"}],
            "points": [{"content": "Acme Inc ships hot-region compaction.",
                        "about_entities": ["hot-region compaction"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch,
            # Containment is the `part_of` family's to propose, so a DECLARED pair
            # is what this arm can add: exercise it with a non-containment declared
            # relation between the two kinds.
            declared={"supports": [("product-strategy:product",
                                    "product-strategy:feature")]},
            escalate=_Escalate("supports"),
            store_entities=[{"id": "obj-acme", "name": "Acme, Inc.",
                             "kind": "product-strategy:product",
                             "summary": ""}])
        assert [r["predicate"] for r in out["relations"]] == ["supports"]
        assert out["stats"]["store_partners_used"] == [
            {"name": "Acme, Inc.", "id": "obj-acme"}]

    @pytest.mark.parametrize("source,quote,accepted", [
        ("Acme Inc ships hot-region compaction.", "Acme Inc ships hot-region compaction.", True),
        ("Acme Inc ships hot-region compaction.", "Inc ships hot-region compaction.", False),
        ("Acme Inc ships hot-region compaction.", "Acme, Inc. ships hot-region compaction.", False),
        ("Acme, Inc. ships hot-region compaction.", "Acme, Inc. ships hot-region compaction.", True),
        ("acme inc ships hot-region compaction.", "acme inc ships hot-region compaction.", False),
        ("Acme. Inc ships hot-region compaction.", "Acme. Inc ships hot-region compaction.", False),
        ("Acme Inc. acme inc ships hot-region compaction.", "acme inc ships hot-region compaction.", False),
    ])
    def test_stored_partner_confirmation_uses_exact_source_span(self, source, quote, accepted):
        import json

        from tortoise import llm_choice

        class Model:
            model = "stored-partner"

            def complete(self, *, system, user, max_tokens):
                if "Proposed label:" in user:
                    return json.dumps({"results": [{"id": "P1", "unit": 1,
                                                   "label": "supports", "quote": quote}]})
                return "supports" if "supports" in user else NONE

        batch = _doc_b(points=[{"content": "Acme Inc ships hot-region compaction.",
                               "about_entities": ["hot-region compaction"]}])
        out = dispatch_connections(
            batch, source_turns=[source], escalate=llm_choice.as_escalate(Model()),
            declared={"supports": [("product-strategy:product", "product-strategy:feature")]},
            store_entities=[dict(STORED_PRODUCT, name="Acme, Inc.", id="obj-acme")])
        assert not out["warnings"]
        assert [(r["src"], r["predicate"]) for r in out["relations"]] == (
            [("Acme, Inc.", "supports")] if accepted else [])

    def test_a_common_word_is_not_a_mention_of_the_entity(self) -> None:
        """A one-word container name must not match the ORDINARY word.

        ⛔ The measured false write: a stored `Platform`, a document saying "the
        platform team shipped hot-region compaction", and the declared arm wrote
        `Platform --supports--> hot-region compaction`. Case is the evidence that the
        word is a proper noun, i.e. a name.
        """
        batch = {
            "entities": [{"name": "hot-region compaction",
                          "kind": "product-strategy:feature"}],
            "points": [{"content": "The platform team shipped hot-region compaction.",
                        "about_entities": ["hot-region compaction"]}],
            "events": [], "operators": [], "relations": [],
        }
        escalated = _Escalate("supports")
        out = dispatch_connections(
            batch,
            declared={"supports": [("product-strategy:product",
                                    "product-strategy:feature")]},
            escalate=escalated,
            store_entities=[{"id": "obj-p", "name": "Platform",
                             "kind": "product-strategy:product", "summary": ""}])
        assert out["relations"] == []
        # ⛔ The false WRITE is the defect: the declared family must not even offer
        # the pair. (The `part_of` family legitimately OFFERS the stored container as
        # a closed choice — that rung can answer `none`, which is what happened here.)
        assert not [c for c in escalated.calls if c.startswith("declared:")], (
            "the common word was offered as a declared-relation partner")
        assert out["stats"]["store_partners_used"] == []

    def test_a_sentence_initial_capital_is_not_a_mention(self) -> None:
        """`Platform teams shipped …` opens with a capital because the SENTENCE does."""
        batch = {
            "entities": [{"name": "hot-region compaction",
                          "kind": "product-strategy:feature"}],
            "points": [{"content": "Platform teams shipped hot-region compaction.",
                        "about_entities": ["hot-region compaction"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch,
            declared={"supports": [("product-strategy:product",
                                    "product-strategy:feature")]},
            escalate=_Escalate("supports"),
            store_entities=[{"id": "obj-p", "name": "Platform",
                             "kind": "product-strategy:product", "summary": ""}])
        assert [r["predicate"] for r in out["relations"]] == [
            p for p in ()] or out["relations"] == []
        assert out["stats"]["store_partners_used"] == []

    def test_a_later_sentence_in_the_SAME_item_is_not_a_mention(self) -> None:
        """A capital proves a proper noun only WITHIN a sentence.

        ⛔ Round 3 split on the ITEM boundary, so one prepended sentence re-opened the
        false write: "…last quarter. Platform teams shipped …" wrote
        `Platform --supports--> <feature>` for the ordinary word. Multi-sentence item
        content is a live shape (the `#14911` corpus feeds points like
        "Tortoise is our product. Tortoise ships …").
        """
        batch = {
            "entities": [{"name": "hot-region compaction",
                          "kind": "product-strategy:feature"}],
            "points": [{"content": "Traffic doubled last quarter. Platform teams "
                                   "shipped hot-region compaction.",
                        "about_entities": ["hot-region compaction"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch,
            declared={"supports": [("product-strategy:product",
                                    "product-strategy:feature")]},
            escalate=_Escalate("supports"),
            store_entities=[{"id": "obj-p", "name": "Platform",
                             "kind": "product-strategy:product", "summary": ""}])
        assert out["relations"] == []
        assert out["stats"]["store_partners_used"] == []

    def test_a_sentence_after_a_protected_abbreviation_is_not_a_mention(self) -> None:
        """`Acme, Inc. Platform teams …` opens a NEW sentence after the abbreviation."""
        for content in (
            "We benchmarked Acme, Inc. Platform teams shipped "
            "hot-region compaction.",
            "We benchmarked Acme, Inc., Platform teams shipped "
            "hot-region compaction.",
            "We benchmarked Acme, Inc.\u00a0Platform teams shipped "
            "hot-region compaction.",
            "We benchmarked Acme, Inc. \u201cPlatform teams shipped "
            "hot-region compaction.\u201d",
        ):
            batch = {
                "entities": [{"name": "hot-region compaction",
                              "kind": "product-strategy:feature"}],
                "points": [{"content": content,
                            "about_entities": ["hot-region compaction"]}],
                "events": [], "operators": [], "relations": [],
            }
            out = dispatch_connections(
                batch,
                declared={"supports": [("product-strategy:product",
                                        "product-strategy:feature")]},
                escalate=_Escalate("supports"),
                store_entities=[{"id": "obj-p", "name": "Platform",
                                 "kind": "product-strategy:product",
                                 "summary": ""}])
            assert out["relations"] == []
            assert out["stats"]["store_partners_used"] == []

    def test_a_word_across_a_full_stop_never_forms_a_name(self) -> None:
        """`We benchmarked Acme. Corp shipped …` is not a mention of `Acme Corp`."""
        batch = {
            "entities": [{"name": "hot-region compaction",
                          "kind": "product-strategy:feature"}],
            "points": [{"content": "We benchmarked Acme. Corp shipped "
                                   "hot-region compaction.",
                        "about_entities": ["hot-region compaction"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch,
            declared={"supports": [("product-strategy:product",
                                    "product-strategy:feature")]},
            escalate=_Escalate("supports"),
            store_entities=[{"id": "obj-acme", "name": "Acme Corp",
                             "kind": "product-strategy:product",
                             "summary": ""}])
        assert out["relations"] == []

    def test_the_mention_token_space_keeps_initials_apostrophes_and_cjk_stops(self) -> None:
        """Four measured edges of ONE token space (`#15701`).

        A one-character token keeps its place, so a name spelled in initials does not
        collapse onto its surname (a false write), and a name written with initials
        or a typographic apostrophe is still a mention (a silent no-op). Every
        sentence terminator the module's own splitter breaks on ends a token run,
        including the full-width ones.
        """

        def _dispatch(store_name: str, content: str) -> dict:
            batch = {
                "entities": [{"name": "hot-region compaction",
                              "kind": "product-strategy:feature"}],
                "points": [{"content": content,
                            "about_entities": ["hot-region compaction"]}],
                "events": [], "operators": [], "relations": [],
            }
            return dispatch_connections(
                batch,
                declared={"supports": [("product-strategy:product",
                                        "product-strategy:feature")]},
                escalate=_Escalate("supports"),
                store_entities=[{"id": "obj-store", "name": store_name,
                                 "kind": "product-strategy:product",
                                 "summary": ""}])

        # Must NOT mention: the surname alone, and a name assembled across a stop.
        for store_name, content in (
            ("J.P. Morgan", "We use Morgan Stanley for hot-region compaction."),
            ("Acme Corp", "We benchmarked Acme\u3002Corp shipped hot-region compaction."),
            ("Acme Corp", "We benchmarked Acme\uff01Corp shipped hot-region compaction."),
            ("Platform", "We benchmarked Acme Inc. Platform teams shipped hot-region compaction."),
            ("Platform", "The meeting is at 9 a.m. Platform teams shipped hot-region compaction."),
            ("Platform", "We benchmarked Acme\u3002Platform teams shipped hot-region compaction."),
            ("Corp Beta", "We benchmarked Acme Corp. Beta shipped hot-region compaction."),
        ):
            out = _dispatch(store_name, content)
            assert out["relations"] == [], (store_name, content)
            assert out["stats"]["store_partners_used"] == [], (store_name, content)

        # Must mention: initials inside the name, and a straight/curly apostrophe pair.
        for store_name, content in (
            ("H.B. Fuller", "We use H.B. Fuller for hot-region compaction."),
            ("Acme\u2019s Suite", "We use Acme's Suite for hot-region compaction."),
            ("Acme's Suite", "We use Acme\u2019s Suite for hot-region compaction."),
        ):
            out = _dispatch(store_name, content)
            assert [r["predicate"] for r in out["relations"]] == ["supports"], (
                store_name, content)

    def test_a_mid_sentence_name_is_still_a_mention(self) -> None:
        """The sentence split must not become a recall hole: mid-sentence names match."""
        batch = {
            "entities": [{"name": "hot-region compaction",
                          "kind": "product-strategy:feature"}],
            "points": [{"content": "The report says Acme Corp shipped "
                                   "hot-region compaction.",
                        "about_entities": ["hot-region compaction"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch,
            declared={"supports": [("product-strategy:product",
                                    "product-strategy:feature")]},
            escalate=_Escalate("supports"),
            store_entities=[{"id": "obj-acme", "name": "Acme Corp",
                             "kind": "product-strategy:product",
                             "summary": ""}])
        assert [r["predicate"] for r in out["relations"]] == ["supports"]

    def test_two_items_never_join_into_a_name(self) -> None:
        """`…benchmarked Acme.` + `Corp shipped…` is not a mention of `Acme Corp`."""
        batch = {
            "entities": [{"name": "hot-region compaction",
                          "kind": "product-strategy:feature"}],
            "points": [
                {"content": "We benchmarked Acme.",
                 "about_entities": ["hot-region compaction"]},
                {"content": "Corp shipped hot-region compaction.",
                 "about_entities": ["hot-region compaction"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch,
            declared={"supports": [("product-strategy:product",
                                    "product-strategy:feature")]},
            escalate=_Escalate("supports"),
            store_entities=[{"id": "obj-acme", "name": "Acme Corp",
                             "kind": "product-strategy:product",
                             "summary": ""}])
        assert out["relations"] == []
        assert out["stats"]["store_partners_used"] == []

    def test_a_function_word_in_a_name_still_matches(self) -> None:
        """`Ministry of Finance` must match — a stopword-filtered name is not a mention."""
        batch = {
            "entities": [{"name": "hot-region compaction",
                          "kind": "product-strategy:feature"}],
            "points": [{"content": "Ministry of Finance approved hot-region "
                                   "compaction.",
                        "about_entities": ["hot-region compaction"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch,
            declared={"supports": [("product-strategy:product",
                                    "product-strategy:feature")]},
            escalate=_Escalate("supports"),
            store_entities=[{"id": "obj-m", "name": "Ministry of Finance",
                             "kind": "product-strategy:product",
                             "summary": ""}])
        assert [r["predicate"] for r in out["relations"]] == ["supports"]

    def test_no_store_row_means_the_pre_change_behaviour(self) -> None:
        escalated = _Escalate("Tortoise")
        out = dispatch_connections(_doc_b(), escalate=escalated)
        assert escalated.calls == []
        assert out["relations"] == []
        assert out["stats"]["store_entities"] == 0


class TestTheStoreInputIsTolerated:
    def test_a_mistyped_store_value_contributes_nothing_and_does_not_raise(
            self) -> None:
        """`dispatch_connections` promises never to raise and lose a capture."""
        for bad in (5, "Tortoise", 3.5, object()):
            out = dispatch_connections(_doc_b(), store_entities=bad)
            assert out["relations"] == []
            assert out["stats"]["store_entities"] == 0


class TestTheDecisionLadder:
    """``band → jev → escalate → held``, with the rung it took on the receipt."""

    def test_an_ambiguous_parent_is_escalated_when_the_cheap_rung_declines(
            self) -> None:
        decider = _Decider(None)          # never reaches 2-of-3 agreement
        escalated = _Escalate("Tortoise")
        out = dispatch_connections(
            _doc_b(), decider=decider, escalate=escalated,
            store_entities=[STORED_PRODUCT])
        assert len(out["relations"]) == 1
        bands = out["stats"]["bands"]["part_of"]
        # ⛔ THE MEASURED DEFECT this asserts against: `escalated` used to stay 0
        # while every model-answered decision was counted as `choice`, because the
        # counter read `conn.band` instead of `conn.rung`.
        assert bands["escalated"] == 1
        assert bands["choice"] == 0
        assert out["stats"]["rungs"]["escalated"] == 1
        # Per-rung spend is on the receipt, so the ladder's cost is a record.
        assert out["stats"]["jev"]["calls"] > 0
        assert out["stats"]["escalate"]["ceiling"]["attempts"] >= 1

    def test_the_closed_choice_rung_needs_confirmation_without_escalation(self) -> None:
        decider = _Decider("Tortoise")
        escalated = _Escalate("Tortoise")
        held = dispatch_connections(
            _doc_b(), decider=decider, escalate=escalated,
            store_entities=[STORED_PRODUCT])
        assert not held["relations"] and held["stats"]["rungs"]["held"] == 1
        confirmations = []

        def confirm(iid, text, offered, proposal):
            confirmations.append((iid, proposal))
            return proposal

        out = dispatch_connections(
            _doc_b(), decider=decider, escalate=escalated,
            store_entities=[STORED_PRODUCT], confirm=confirm)
        assert confirmations == [("part_of:hot-region compaction", "Tortoise")]
        assert len(out["relations"]) == 1
        assert out["stats"]["bands"]["part_of"]["choice"] == 1
        assert out["stats"]["bands"]["part_of"]["escalated"] == 0
        assert escalated.calls == []

    def test_an_unkeyed_jev_rung_is_not_armed(self, monkeypatch) -> None:
        """`#15701`: `jev_available: False`, and no call spent to discover it."""
        from tortoise import s2_decision_seam
        from tortoise.extractor_v2 import (
            _arm_s3_decider,
            _s3_dispatch_jev_enabled,
        )

        monkeypatch.setenv("TORTOISE_S3_DISPATCH_JEV", "1")
        monkeypatch.setattr(s2_decision_seam, "_api_key", lambda _spec=None: None)
        assert _s3_dispatch_jev_enabled() is True
        decider, available, warnings = _arm_s3_decider()
        assert decider is None
        assert available is False
        assert warnings and "credential" in warnings[0]

    def test_escalation_has_no_flat_call_ceiling_across_families(self) -> None:
        """``#16069``/``#4010``: >16 decisions are all verified, not silently held.

        The bound is the plan-backed ``DocumentBudget`` token allowance plus
        per-call HTTP timeouts — never a flat per-capture call ceiling.
        """
        entities = [{"name": f"feature {i}", "kind": "product-strategy:feature"}
                    for i in range(20)]
        batch = {
            "entities": entities,
            "points": [{"content": f"feature {i} exists.",
                        "about_entities": [f"feature {i}"]}
                       for i in range(len(entities))],
            "events": [], "operators": [], "relations": [],
        }
        escalated = _Escalate(None)
        out = dispatch_connections(batch, escalate=escalated,
                                   store_entities=[STORED_PRODUCT])
        assert len(escalated.calls) == len(entities), (
            len(escalated.calls), len(entities))
        assert out["stats"]["escalate_budget_exhausted"] is False
        ceiling = out["stats"]["escalate"]["ceiling"]
        assert ceiling["attempts"] == len(entities)
        assert ceiling["cap"] is None
        assert ceiling["exhausted"] is False
        # Each unanswered pair is still held/reported, never guessed.
        assert out["relations"] == []


class TestTheSpendReachesTheSessionTotals:
    """``#15635`` — the dispatch rungs are IN the session row, not beside it."""

    def test_both_rungs_land_in_the_session_by_stage_breakdown(self) -> None:
        from tortoise.extractor_v2 import _empty_llm_stats, rollup_dispatch_spend

        llm = _empty_llm_stats()
        rollup_dispatch_spend(
            llm,
            {"jev": {"calls": 2, "rounds": 6, "input_tokens": 800,
                     "output_tokens": 8, "cost_usd": 0.0,
                     "cost_reported": False, "model": "jev-model",
                     "provider": "typesafe"}},
            {"calls": 3, "input_tokens": 1200, "output_tokens": 12,
             "cost_usd": 0.25, "cost_reported": True,
             "model": "chat-model", "provider": "deepseek"},
        )
        by_stage = llm["by_stage"]
        assert by_stage["dispatch_escalate"]["deepseek"]["chat-model"][
            "cost_usd"] == pytest.approx(0.25)
        assert by_stage["dispatch_escalate"]["deepseek"]["chat-model"][
            "calls"] == 3
        # A charge the provider never reported is disclosed, never rendered $0.
        jev_bucket = by_stage["dispatch_jev"]["typesafe"]["jev-model"]
        assert jev_bucket["calls"] == 2
        assert llm["calls"] >= 5
        assert llm["prompt_tokens"] >= 2000

    def test_an_unpriced_rung_is_disclosed_not_zeroed(self) -> None:
        """The LIVE shape: a producer that materialises `0.0` for "no invoice".

        ⛔ This used `cost_usd: None`, a value neither rung's producer can emit — so
        it passed while the real path (a float `0.0` beside `calls_without_cost: n`)
        rendered the rung as priced-free and answered `cost_complete: True` over
        calls nobody could price.
        """
        from tortoise.extractor_v2 import _empty_llm_stats, rollup_dispatch_spend

        llm = _empty_llm_stats()
        rollup_dispatch_spend(
            llm, None,
            {"calls": 4, "cost_usd": 0.0, "calls_without_cost": 4,
             "cost_reported": False, "model": "no-rate-row",
             "provider": "unknown-provider"})
        stage = llm["by_stage"]["dispatch_escalate"]["unknown-provider"][
            "no-rate-row"]
        assert stage["calls_without_cost"] == 4
        assert llm["calls_without_cost"] >= 4
        assert llm["cost_complete"] is False, (
            "an unpriced rung must never render the session row complete")

    def test_table_pricing_does_not_erase_the_attempts_floor(self) -> None:
        """Pricing the tokens that exist must not price the calls that never answered.

        ⛔ Measured before the fix: 1 priced-by-table success + 2 failed attempts read
        `cost_source: table` / `cost_complete: True` — the reverse of what the same
        attempt population reports when the vendor DOES invoice.
        """
        from tortoise.extractor_v2 import _empty_llm_stats, rollup_dispatch_spend

        llm = _empty_llm_stats()
        rollup_dispatch_spend(
            llm, None,
            {"calls": 1, "attempted": 3, "input_tokens": 900,
             "output_tokens": 40, "cost_usd": 0.0, "cost_reported": False,
             "model": "deepseek-v4-flash", "provider": "deepseek"})
        stage = llm["by_stage"]["dispatch_escalate"]["deepseek"][
            "deepseek-v4-flash"]
        assert stage["calls"] == 3
        assert stage["calls_without_cost"] == 2, (
            "the two attempts that never answered were priced by the success's tokens")
        assert stage["calls_without_usage"] == 2
        assert llm["cost_complete"] is False

    def test_a_partially_priced_rung_discloses_the_floor(self) -> None:
        """One silent call among priced friends still makes the total a FLOOR."""
        from tortoise.extractor_v2 import _empty_llm_stats, rollup_dispatch_spend

        llm = _empty_llm_stats()
        rollup_dispatch_spend(
            llm, None,
            {"calls": 3, "attempted": 4, "cost_usd": 0.01,
             "cost_reported": True, "calls_without_cost": 1,
             "model": "chat", "provider": "deepseek"})
        assert llm["calls_without_cost"] >= 1
        assert llm["cost_complete"] is False
        stage = llm["by_stage"]["dispatch_escalate"]["deepseek"]["chat"]
        # attempts, not only successes: the failed call is spend-shaped too
        assert stage["calls"] == 4

    def test_a_failed_only_jev_rung_is_not_read_as_never_asked(self) -> None:
        """`attempted` without `calls` is spend-shaped, not silence."""
        from tortoise.connection_dispatch import dispatch_connections
        from tortoise.extractor_v2 import _empty_llm_stats, rollup_dispatch_spend

        def broken_decider(items):
            return {}, {"calls": 0, "attempted": 3, "failed": 3}

        out = dispatch_connections(
            {"entities": [{"name": "Tortoise", "kind": "product-strategy:product"}],
             "points": [{"content": "Tortoise ships on Mondays.",
                         "about_entities": ["Tortoise"]},
                        {"content": "Tortoise never ships on Mondays.",
                         "about_entities": ["Tortoise"]}],
             "events": [], "operators": [], "relations": []},
            decider=broken_decider)
        assert out["stats"]["jev"]["attempted"] > 0
        assert out["stats"]["jev"]["calls"] == 0
        llm = _empty_llm_stats()
        rollup_dispatch_spend(llm, out["stats"], None)
        assert "dispatch_jev" in llm["by_stage"], (
            "a rung whose every call failed vanished from the spend row")
        assert llm["calls_without_cost"] > 0

    def test_a_jev_rung_with_no_reported_charge_is_disclosed(self) -> None:
        """The `jev` totals' own unpriced count reaches the session row."""
        from tortoise.connection_dispatch import dispatch_connections
        from tortoise.extractor_v2 import _empty_llm_stats, rollup_dispatch_spend

        def free_decider(items):
            return ({item_id: offered[0] for item_id, _t, offered in items},
                    {"calls": 1, "cost_usd": 0.0, "cost_reported": False})

        out = dispatch_connections(
            {"entities": [{"name": "Tortoise", "kind": "product-strategy:product"}],
             "points": [{"content": "Tortoise ships on Mondays.",
                         "about_entities": ["Tortoise"]},
                        {"content": "Tortoise never ships on Mondays.",
                         "about_entities": ["Tortoise"]}],
             "events": [], "operators": [], "relations": []},
            decider=free_decider)
        assert out["stats"]["jev"]["calls"] > 0
        assert out["stats"]["jev"]["calls_without_cost"] == out["stats"]["jev"]["calls"]
        llm = _empty_llm_stats()
        rollup_dispatch_spend(llm, out["stats"], None)
        assert llm["calls_without_cost"] == out["stats"]["jev"]["calls"]
        assert llm["cost_complete"] is False

    def test_pre_change_receipts_are_untouched(self) -> None:
        """No dispatch spend → no dispatch stage rows (additive, never a shape change)."""
        from tortoise.extractor_v2 import _empty_llm_stats, rollup_dispatch_spend

        before = _empty_llm_stats()
        after = _empty_llm_stats()
        rollup_dispatch_spend(after, {"jev": {}}, {})
        assert before == after


class _FakeResult:
    def __init__(self, rows: list) -> None:
        self.result_set = rows


class _FakeGraph:
    """A projection's graph, answering the two reads `entity_reads.list_layer` makes."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.queries: list[tuple[str, dict]] = []

    def ro_query(self, cypher: str, params: dict | None = None) -> _FakeResult:
        self.queries.append((cypher, dict(params or {})))
        if "RETURN count(n)" in cypher:
            return _FakeResult([[len(self.rows)]])
        return _FakeResult([[_row, ["Object"]] for _row in self.rows])


class _FakeProj:
    def __init__(self, graph: _FakeGraph) -> None:
        self.g = graph


class _FakeSDK:
    def __init__(self, graph: _FakeGraph) -> None:
        self._graph = graph

    def _get_proj(self) -> _FakeProj:
        return _FakeProj(self._graph)


class TestTheReceiptCountsEachDecisionOnce:
    """One NAND decision is ONE row on the receipt, and ONE charge."""

    @staticmethod
    def _contradiction_batch() -> dict:
        return {
            "entities": [{"name": "Tortoise",
                          "kind": "product-strategy:product"}],
            "points": [
                {"content": "Tortoise ships on Mondays.",
                 "about_entities": ["Tortoise"]},
                {"content": "Tortoise never ships on Mondays.",
                 "about_entities": ["Tortoise"]},
            ],
            "events": [], "operators": [], "relations": [],
        }

    def test_the_contradiction_family_counts_each_decision_once(self) -> None:
        out = dispatch_connections(
            self._contradiction_batch(),
            decider=_Decider("contradiction"),
            confirm=lambda _iid, _txt, _off, proposed: proposed)
        assert [v.get("verdict") for v in out["nand"]] == ["contradiction"]
        # ⛔ The measured double count: the writer loop counted the BAND (`choice`)
        # AND the rung fold counted the same decision again, so one NAND landed as
        # two entries and its charge twice.
        assert out["stats"]["bands"]["nand"]["choice"] == 1
        assert out["stats"]["rungs"]["jev"] == 1
        # `_Decider` charges 0.0005 a call and the sealed choice asks three times.
        once = 3 * 0.0005
        assert out["stats"]["cost_usd"] == pytest.approx(once)
        assert out["stats"]["jev"]["cost_usd"] == 0.0
        assert out["stats"]["jev"]["cost_usd_incl_nand"] == pytest.approx(once)


class TestTheStoreRead:
    """The read that makes a cross-document parent possible — bounded and declared."""

    def test_only_declared_container_kinds_are_read(self) -> None:
        from tortoise.extractor_v2 import _store_container_candidates

        graph = _FakeGraph([{"id": "obj-1", "name": "Tortoise",
                             "objectKind": "product-strategy:product"}])
        read = _store_container_candidates(
            _FakeSDK(graph), DOC_B_ENTITIES, containment_declarations())
        assert read["stats"]["ran"] is True
        assert read["stats"]["candidates"] == 1
        assert read["entities"]["tortoise"]["id"] == "obj-1"
        assert graph.queries, "the read issued no query"
        # Every entity page read is kind-constrained (the declared container kind),
        # and every read is the RO_QUERY verb's (`list_layer`'s own contract).
        kind_params = [
            p for c, p in graph.queries
            if "MATCH (n:" in c and "count(n)" not in c
        ]
        assert kind_params and all("kinds" in p for p in kind_params)

    def test_an_in_batch_container_needs_no_read_at_all(self) -> None:
        """In-batch precedence is a COST fact too: the store is not queried."""
        from tortoise.extractor_v2 import _store_container_candidates

        graph = _FakeGraph([])
        read = _store_container_candidates(
            _FakeSDK(graph),
            [{"name": "Tortoise", "kind": "product-strategy:product"},
             {"name": "hot-region compaction",
              "kind": "product-strategy:feature"}],
            containment_declarations())
        assert read["entities"] == {}
        assert read["stats"]["ran"] is False
        assert graph.queries == [], (
            "the store was read for a part the batch already contains")

    def test_the_store_ranking_survives_the_candidate_list(self) -> None:
        """The relevant parent is OFFERED, not the alphabetically-first one.

        ⛔ `part_of_candidates`' document-context sort used to run over the store
        population too, where `shared_items` is 0 for every row — collapsing it to a
        NAME sort and handing the closed choice the alphabetically-first five.
        """
        from tortoise.connection_dispatch import part_of_candidates

        stored = [
            {"id": "obj-a", "name": "Aaa Widget Cloud",
             "kind": "product-strategy:product", "summary": ""},
            {"id": "obj-z", "name": "Zeta Audit Platform",
             "kind": "product-strategy:product", "summary": ""},
        ]
        part = {"name": "hot-region compaction",
                "kind": "product-strategy:feature", "items": [0]}
        cands = part_of_candidates(
            part, [part], containment_declarations(),
            store_entities=stored,
            claim_tokens=frozenset({"zeta", "audit", "platform"}))
        assert [c["name"] for c in cands] == ["Zeta Audit Platform",
                                              "Aaa Widget Cloud"]

    def test_a_kind_no_pack_contains_reads_nothing(self) -> None:
        from tortoise.extractor_v2 import _store_container_candidates

        graph = _FakeGraph([])
        read = _store_container_candidates(
            _FakeSDK(graph),
            [{"name": "unrelated", "kind": "core:observation"}],
            containment_declarations())
        assert read["entities"] == {}
        assert read["stats"]["ran"] is False
        assert graph.queries == []

    def test_the_read_reports_its_scan_and_whether_it_was_cut(self) -> None:
        from tortoise.extractor_v2 import (
            _STORE_PARENT_SCAN,
            _store_container_candidates,
        )

        rows = [{"id": f"obj-{i}", "name": f"Product {i}",
                 "objectKind": "product-strategy:product",
                 "title": f"the {i} product"}
                for i in range(_STORE_PARENT_SCAN)]
        graph = _FakeGraph(rows)
        read = _store_container_candidates(
            _FakeSDK(graph), DOC_B_ENTITIES, containment_declarations())
        assert read["stats"]["scan_limit"] == _STORE_PARENT_SCAN
        assert read["stats"]["capped"] is True
        # `:Object` carries `title`, not `summary` — the 1-line parent context the
        # closed choice is given comes from the property the node actually has.
        assert read["entities"]["product 0"]["summary"] == "the 0 product"

    def test_a_client_with_no_projection_is_a_skip_not_a_failure(self) -> None:
        from tortoise.extractor_v2 import _store_container_candidates

        read = _store_container_candidates(
            object(), DOC_B_ENTITIES, containment_declarations())
        assert read["entities"] == {}
        assert read["stats"]["ran"] is False
        assert "projection" in str(read["stats"]["error"])

    def test_an_alias_carrier_and_a_batch_entity_are_never_offered(self) -> None:
        """One container appears once; a name the batch already wrote is not a parent."""
        from tortoise.extractor_v2 import _store_container_candidates

        graph = _FakeGraph([
            {"id": "obj-1", "name": "Tortoise",
             "objectKind": "product-strategy:product"},
            {"id": "obj-2", "name": "tortoise",
             "objectKind": "product-strategy:product",
             "resolved_from": "obj-9"},
            {"id": "obj-3", "name": "Hot-region compaction",
             "objectKind": "product-strategy:product"},
        ])
        read = _store_container_candidates(
            _FakeSDK(graph), DOC_B_ENTITIES, containment_declarations())
        names = {row["name"] for row in read["entities"].values()}
        assert names == {"Tortoise"}


class TestTheWriteLegResolvesReadOnly:
    """``_assemble_relations`` links the stored parent instead of dropping the edge."""

    @staticmethod
    def _embed(relations: list[dict]) -> dict:
        return {
            "entities": [{"name": "hot-region compaction",
                          "kind": "product-strategy:feature"}],
            "points": [{"content": "hot-region compaction keeps reads fast.",
                        "pointKind": "statement",
                        "about_entities": ["hot-region compaction"],
                        "quote": "keeps reads fast"}],
            "events": [], "operators": [], "relations": relations,
            "supersessions": [],
        }

    def test_a_stored_endpoint_is_resolved_and_reported(self) -> None:
        from tortoise.extractor_v2 import execute_embed

        out = execute_embed(
            self._embed([{"src": "Tortoise", "dst": "hot-region compaction",
                          "predicate": "contains"}]),
            {}, session_id="s-15701",
            store_entities={"tortoise": dict(STORED_PRODUCT)})
        assert out["relations"] == [{
            "src": "Tortoise", "dst": "hot-region compaction",
            "predicate": "hasPart"}]
        assert out["resolved_store_entities"]["Tortoise"] == {
            "id": "obj-tortoise", "name": "Tortoise",
            "kind": "product-strategy:product"}
        # ⛔ The stored node is NOT re-created: it already exists in the graph.
        emitted = {e.get("name") for e in (out["payload"] or {}).get(
            "entities", [])}
        assert "Tortoise" not in emitted

    def test_a_dropped_relation_records_no_store_endpoint(self) -> None:
        """`resolved_store_entities` names only links an EDGE actually made."""
        from tortoise.extractor_v2 import execute_embed

        out = execute_embed(
            self._embed([{"src": "Tortoise", "dst": "hot-region compaction",
                          "predicate": "inventedVerb"}]),
            {}, session_id="s-15701",
            store_entities={"tortoise": dict(STORED_PRODUCT)})
        assert out["relations"] == []
        assert out["resolved_store_entities"] == {}

    def test_two_stored_endpoints_are_refused(self) -> None:
        """An edge between two pre-existing nodes is not this capture's assertion."""
        from tortoise.extractor_v2 import execute_embed

        out = execute_embed(
            self._embed([{"src": "Tortoise", "dst": "Some other product",
                          "predicate": "contains"}]),
            {}, session_id="s-15701",
            store_entities={
                "tortoise": dict(STORED_PRODUCT),
                "some other product": {"id": "obj-other",
                                       "name": "Some other product",
                                       "kind": "product-strategy:product"},
            })
        assert out["relations"] == []
        assert out["resolved_store_entities"] == {}
        assert any("did NOT produce" in w for w in out["warnings"])

    def test_no_store_rows_leaves_the_channel_exactly_as_it_was(self) -> None:
        from tortoise.extractor_v2 import execute_embed

        out = execute_embed(
            self._embed([{"src": "Tortoise", "dst": "hot-region compaction",
                          "predicate": "contains"}]),
            {}, session_id="s-15701")
        assert out["relations"] == []
        assert out["resolved_store_entities"] == {}


class TestPostMergeFixes15953:
    """Regression coverage for the three #15953 defects caught in #15931 review."""

    @pytest.mark.parametrize("confirmed", [False, True])
    def test_multi_level_hierarchy_links_intermediate_node_upward_regardless_of_order(
            self, confirmed: bool) -> None:
        """`already_scoped` checks ONLY the part end, never the container end."""
        from tortoise.connection_dispatch import dispatch_connections

        stored_theme = {
            "id": "obj-theme-1",
            "name": "Reliability Theme",
            "kind": "dev:theme",
        }

        def _decider(items):
            ans = {}
            for item_id, _text, offered in items:
                ans[item_id] = (
                    "Reliability Theme"
                    if "Reliability Theme" in offered
                    else offered[0]
                )
            return ans, {"calls": 1, "cost_usd": 0.0001, "cost_reported": True}

        def confirm(iid, text, offered, proposal):
            return proposal if proposal in offered and proposal in text else None

        # Case 1: child listed BEFORE intermediate parent (`[issue, epic]`)
        # with no pre-existing relations — iteration 1 emits (epic -> issue),
        # which must NOT block iteration 2 from linking epic upward to theme.
        embed_order = {
            "entities": [
                {"name": "Fix retry loop", "kind": "dev:issue"},
                {"name": "Retry Hardening Epic", "kind": "dev:epic"},
            ],
            "points": [
                {"content": "Fix retry loop belongs to Retry Hardening Epic.",
                 "pointKind": "statement",
                 "about_entities": ["Fix retry loop", "Retry Hardening Epic"],
                 "quote": "belongs to Retry Hardening Epic"},
                {"content": "Retry Hardening Epic advances Reliability Theme.",
                 "pointKind": "statement",
                 "about_entities": ["Retry Hardening Epic"],
                 "quote": "advances Reliability Theme"},
            ],
            "events": [],
            "relations": [],
        }
        res_order = dispatch_connections(
            embed_order, decider=_decider, confirm=confirm if confirmed else None,
            store_entities={"reliability theme": dict(stored_theme)})
        rels_order = {(r["src"], r["dst"], r["predicate"])
                      for r in res_order["relations"]}
        assert (("Reliability Theme", "Retry Hardening Epic", "hasPart") in rels_order) is confirmed
        if not confirmed:
            assert res_order["stats"]["rungs"]["held"] >= 1

        # Case 2: pre-existing child edge (`epic --decomposesInto--> issue`)
        # in embed_list["relations"] must NOT mark epic as already having a parent.
        embed_child = dict(embed_order)
        embed_child["relations"] = [{
            "src": "Retry Hardening Epic",
            "dst": "Fix retry loop",
            "predicate": "decomposesInto",
        }]
        res_child = dispatch_connections(
            embed_child, decider=_decider, confirm=confirm if confirmed else None,
            store_entities={"reliability theme": dict(stored_theme)})
        rels_child = {(r["src"], r["dst"], r["predicate"])
                      for r in res_child["relations"]}
        assert (("Reliability Theme", "Retry Hardening Epic", "hasPart") in rels_child) is confirmed
        if not confirmed:
            assert res_child["stats"]["rungs"]["held"] >= 1

        # Case 3: PART_FIRST (`partOf`) direction — an intermediate node acting as
        # the container end (`edge[1]`) of a `partOf` edge must NOT be marked
        # already_scoped, whereas a node on the part end (`edge[0]`) IS scoped.
        stored_inv = {
            "id": "obj-inv-1",
            "name": "Horizon Fund",
            "kind": "venture:investment",
        }
        embed_part_first = {
            "entities": [
                {"name": "Grid Program", "kind": "venture:program"},
                {"name": "Sub-Program", "kind": "venture:program"},
            ],
            "points": [
                {"content": "Grid Program is funded by Horizon Fund.",
                 "pointKind": "statement",
                 "about_entities": ["Grid Program"],
                 "quote": "funded by Horizon Fund"},
            ],
            "events": [],
            # `Sub-Program --partOf--> Grid Program`: Grid Program is `edge[1]`
            # (container end of PART_FIRST), NOT the part end (`edge[0]`).
            "relations": [{
                "src": "Sub-Program",
                "dst": "Grid Program",
                "predicate": "partOf",
            }],
        }

        def _inv_decider(items):
            ans = {}
            for item_id, _text, offered in items:
                ans[item_id] = (
                    "Horizon Fund" if "Horizon Fund" in offered else offered[0]
                )
            return ans, {"calls": 1, "cost_usd": 0.0001, "cost_reported": True}

        res_pf = dispatch_connections(
            embed_part_first, decider=_inv_decider, confirm=confirm if confirmed else None,
            store_entities={"horizon fund": dict(stored_inv)})
        rels_pf = {(r["src"], r["dst"], r["predicate"])
                   for r in res_pf["relations"]}
        # `#16687` re-declared `venture:investment --hasPart--> venture:program`
        # (whole -> part, per ONTOLOGY §3.7), so the upward link writes the
        # container-first declared spelling rather than the old `partOf` one.
        assert (("Horizon Fund", "Grid Program", "hasPart") in rels_pf) is confirmed
        if not confirmed:
            assert res_pf["stats"]["rungs"]["held"] >= 1

    def test_jev_spend_preserves_unavailable_mixed_partial_unpriced_and_route_meta(self) -> None:
        """Live `classify_tail` `unavailable`, mixed outcomes, partial unpriced rounds,
        raising deciders, NAND `cost_reported`/`provider`/`model`, and top-level
        `llm_stats` parity survive end-to-end into `rollup_dispatch_spend`."""
        from tortoise.batch_normalise import closed_choice
        from tortoise.connection_dispatch import _jev_totals, dispatch_connections
        from tortoise.extractor_v2 import _empty_llm_stats, rollup_dispatch_spend

        # 1. `classify_tail` failure shape (`calls: 0, unavailable: 1`) + raising decider.
        def _unavail_decider(_items):
            return {}, {"calls": 0, "cost_usd": 0.0, "unavailable": 1,
                        "provider": "typesafe", "model_served": "jev-v2"}

        ans, st_fail = closed_choice("k1", "text", ["A", "none"], _unavail_decider)
        assert ans is None
        assert st_fail["attempted"] == 3 and st_fail["failed"] == 3
        assert st_fail["provider"] == "typesafe" and st_fail["model"] == "jev-v2"

        def _boom_decider(_items):
            raise RuntimeError("timeout")

        ans_boom, st_boom = closed_choice("k-boom", "text", ["A", "none"], _boom_decider)
        assert ans_boom is None
        assert st_boom["attempted"] == 1 and st_boom["failed"] == 1

        # 1b. A rung whose ROUNDS failed over must name NEITHER route (`#15954`).
        _flip = {"n": 0}

        def _failover_decider(items):
            _flip["n"] += 1
            item_id = items[0][0]
            prov = "openrouter" if _flip["n"] % 2 else "deepseek"
            mod = "deepseek-v3" if prov == "openrouter" else "deepseek-chat"
            return {item_id: "A"}, {"calls": 1, "cost_usd": 0.001,
                                    "cost_reported": True,
                                    "provider": prov, "model": mod}

        _ans_flip, st_flip = closed_choice("k1b", "text", ["A", "none"],
                                           _failover_decider)
        assert st_flip["calls"] == 3
        assert st_flip["provider"] is None and st_flip["model"] is None

        # 1c. A round that SPENDS and names NO route is a disagreement, not an
        # abstention (`#15954` post-merge): a rung that failed over FROM an unnamed
        # route must name neither, exactly as `_jev_totals` refuses per record.
        _unnamed_rounds = {"n": 0}

        def _unnamed_then_named(items):
            _unnamed_rounds["n"] += 1
            item_id = items[0][0]
            if _unnamed_rounds["n"] == 1:
                return {item_id: "A"}, {"calls": 1, "input_tokens": 100,
                                        "output_tokens": 10}
            return {item_id: "A"}, {"calls": 1, "input_tokens": 100,
                                    "output_tokens": 10,
                                    "provider": "deepseek",
                                    "model": "deepseek-chat"}

        _ans_unnamed, st_unnamed = closed_choice("k1c", "text", ["A", "none"],
                                                 _unnamed_then_named)
        assert st_unnamed["provider"] is None and st_unnamed["model"] is None

        # 1d. A round that spent NOTHING may still abstain — it cannot have been
        # served by a route anyone needs to price.
        _empty_rounds = {"n": 0}

        def _empty_then_named(items):
            _empty_rounds["n"] += 1
            item_id = items[0][0]
            if _empty_rounds["n"] == 1:
                return {item_id: "A"}, {"calls": 0, "attempted": 1,
                                        "unavailable": 1}
            return {item_id: "A"}, {"calls": 1, "input_tokens": 100,
                                    "output_tokens": 10,
                                    "provider": "deepseek",
                                    "model": "deepseek-chat"}

        _ans_empty, st_empty = closed_choice("k1d", "text", ["A", "none"],
                                             _empty_then_named)
        assert st_empty["provider"] == "deepseek"
        assert st_empty["model"] == "deepseek-chat"

        # 2. Mixed rounds: 1 priced round + 2 unpriced rounds (one with `calls_without_cost: None`)
        #    plus partial chunk failure (`calls: 1, unavailable: 1`) without explicit `attempted`.
        round_idx = {"n": 0}

        def _mixed_decider(items):
            round_idx["n"] += 1
            item_id = items[0][0]
            if round_idx["n"] == 1:
                return {item_id: "A"}, {
                    "calls": 1, "cost_usd": 0.001, "cost_reported": True,
                    "input_tokens": 100, "output_tokens": 10,
                    "provider": "openrouter", "model": "deepseek-v3",
                }
            if round_idx["n"] == 2:
                return {item_id: "A"}, {
                    "calls": 1, "cost_usd": 0.0, "cost_reported": False,
                    "calls_without_cost": None, "input_tokens": 100, "output_tokens": 10,
                    "provider": "openrouter", "model": "deepseek-v3",
                }
            return {item_id: "A"}, {
                "calls": 1, "unavailable": 1, "cost_usd": 0.0, "cost_reported": False,
                "calls_without_cost": 1, "input_tokens": 100, "output_tokens": 10,
                "provider": "openrouter", "model": "deepseek-v3",
            }

        ans_mix, st_mix = closed_choice("k2", "text", ["A", "none"], _mixed_decider)
        assert ans_mix == "A"
        assert st_mix["calls"] == 3
        assert st_mix["attempted"] == 4 and st_mix["failed"] == 1
        assert st_mix["calls_without_cost"] == 2
        assert st_mix["provider"] == "openrouter" and st_mix["model"] == "deepseek-v3"

        # 3. Feed `st_mix` + a direct `unavailable` record + a double-labeled
        #    `(attempted=2, unavailable=1)` record through `_jev_totals` + `rollup_dispatch_spend`.
        tot = _jev_totals([
            {"choice": st_mix},
            {"choice": {"calls": 1, "unavailable": 1, "cost_usd": 0.0, "cost_reported": False}},
            {"choice": {"calls": 1, "attempted": 2, "unavailable": 1,
                        "cost_usd": 0.001, "cost_reported": True}},
        ])
        assert tot["calls"] == 5
        assert tot["attempted"] == 8  # 4 + 2 + 2 (no double-count on last record)
        assert tot["calls_without_cost"] == 3  # 2 from st_mix + 1 from direct unavail record
        assert tot["provider"] == "openrouter" and tot["model"] == "deepseek-v3"

        llm = _empty_llm_stats()
        rollup_dispatch_spend(llm, {"jev": tot})
        assert llm["calls"] == 8
        assert llm["calls_without_cost"] == 6  # 3 producer unpriced + 3 failed attempts
        # Session-level `llm_stats` parity with `by_stage` (#15953 P2).
        assert llm["calls_without_usage"] == 3
        assert llm["prompt_cache_miss_tokens"] == 300
        assert "openrouter" in llm["by_stage"]["dispatch_jev"]
        assert "deepseek-v3" in llm["by_stage"]["dispatch_jev"]["openrouter"]

        # 3b. ⛔ ONE ROUTE, OR NONE (`#15954` review). A rung served by TWO routes must
        # name neither: the roll-up table-prices EVERY token of the rung at the single
        # route it is handed, so latching the first record's route invoices the rest at
        # the wrong rates and reports the row COMPLETE (measured: 100k tokens served by
        # an unrated route billed at the first route's price).
        tot_mixed = _jev_totals([
            {"choice": {"calls": 1, "cost_usd": 0.0, "input_tokens": 100,
                        "output_tokens": 10,
                        "provider": "deepseek", "model": "deepseek-chat"}},
            {"choice": {"calls": 1, "cost_usd": 0.0, "input_tokens": 100_000,
                        "output_tokens": 1_000,
                        "provider": "unratedcorp", "model": "no-such-model"}},
        ])
        assert tot_mixed["provider"] is None and tot_mixed["model"] is None
        llm_mixed = _empty_llm_stats()
        rollup_dispatch_spend(llm_mixed, {"jev": tot_mixed})
        assert llm_mixed["calls_priced_from_table"] == 0
        assert llm_mixed["calls_without_cost"] == 2
        assert llm_mixed["cost_complete"] is False
        assert llm_mixed["by_stage"]["dispatch_jev"]["unknown"]["unknown"]["calls"] == 2

        # 3c. …and ONE route across records still propagates and IS table-priced.
        tot_same = _jev_totals([
            {"choice": {"calls": 1, "cost_usd": 0.0, "input_tokens": 100,
                        "output_tokens": 10,
                        "provider": "deepseek", "model": "deepseek-chat"}},
            {"choice": {"calls": 1, "cost_usd": 0.0, "input_tokens": 100,
                        "output_tokens": 10,
                        "provider": "deepseek", "model": "deepseek-chat"}},
        ])
        assert tot_same["provider"] == "deepseek"
        assert tot_same["model"] == "deepseek-chat"
        llm_same = _empty_llm_stats()
        rollup_dispatch_spend(llm_same, {"jev": tot_same})
        assert llm_same["calls_priced_from_table"] == 2
        assert llm_same["by_stage"]["dispatch_jev"]["deepseek"]["deepseek-chat"]["calls"] == 2

        # 3d. ⛔ A TOKEN-BEARING record that names NO route vetoes the rung's route —
        # skipping it would invoice its tokens at whichever route its siblings named
        # (`#15954` review). A token-LESS failed attempt may abstain.
        tot_gap = _jev_totals([
            {"choice": {"calls": 1, "cost_usd": 0.0, "input_tokens": 100,
                        "output_tokens": 10,
                        "provider": "deepseek", "model": "deepseek-chat"}},
            {"choice": {"calls": 1, "cost_usd": 0.0, "input_tokens": 100_000,
                        "output_tokens": 1_000}},
        ])
        assert tot_gap["provider"] is None and tot_gap["model"] is None
        llm_gap = _empty_llm_stats()
        rollup_dispatch_spend(llm_gap, {"jev": tot_gap})
        assert llm_gap["calls_priced_from_table"] == 0
        assert llm_gap["cost_complete"] is False

        # 3e. `model_served` is a LIST when the pass straddled versions
        # (`s2_decision_seam`), and a list is NOT a model id — a roll names no model.
        tot_roll = _jev_totals([
            {"choice": {"calls": 1, "cost_usd": 0.0, "input_tokens": 100,
                        "output_tokens": 10,
                        "model_served": ["jev-1.13.0", "jev-1.14.0"]}},
        ])
        assert tot_roll["model"] is None

        # 3f. The LIVE jev producer (`s2_decision_seam.classify_tail`) supplies
        # `provider` (#15958), so live spend resolves to `<provider>/<model>` and
        # only stays on the unpriced floor because `PRICING_MAP` has no row for
        # the seam's route — honest `calls_without_cost`, never a fake table price.
        from tortoise import s2_decision_seam as seam

        _assign, tail_stats = seam.classify_tail(
            [("t1", "the plan", ["core:plan", "core:workflow"])],
            transport=lambda _payload: {
                "model": "jev-1.14.0",
                "answers": {"kind_c0": {"type": "choice",
                                         "choice": "core:plan"}},
                "usage": {"input_tokens": 100},
            },
        )
        assert tail_stats["provider"] == "typesafe"
        tot_live = _jev_totals([{"choice": tail_stats}])
        assert tot_live["provider"] == "typesafe"
        assert tot_live["model"] == "jev-1.14.0"
        llm_live = _empty_llm_stats()
        rollup_dispatch_spend(llm_live, {"jev": tot_live})
        assert llm_live["by_stage"]["dispatch_jev"]["typesafe"]["jev-1.14.0"]["calls"] == 1
        assert llm_live["calls_priced_from_table"] == 0
        assert llm_live["calls_without_cost"] == 1
        assert llm_live["cost_complete"] is False
        # The BUCKET's cache split, not only `stage_stats["cost"]`'s (`#15954`
        # post-merge): deleting those two lines left every other assertion green while
        # `by_stage`'s hit+miss stopped summing to its own `prompt_tokens`.
        _live_bucket = llm_live["by_stage"]["dispatch_jev"]["typesafe"]["jev-1.14.0"]
        assert _live_bucket["prompt_cache_hit_tokens"] == 0
        assert _live_bucket["prompt_cache_miss_tokens"] == 100
        assert _live_bucket["prompt_tokens"] == 100

        # 4. NAND-only dispatch ADOPTS `cost_reported`, `provider`, and `model` from the
        # NAND family into `stats["jev"]`. The jev side deliberately spends NOTHING and
        # names no route (`calls: 0, attempted: 1, unavailable: 1`), so the adoption
        # branch — the only one that can SUPPLY a route — is the one under test: if it
        # is disabled the merged rung reads `None`/`unknown` and prices nothing
        # (`#15954` review round 4).
        def _nand_decider(items):
            ans, sub = {}, None
            for item_id, _t, offered in items:
                ans[item_id] = offered[0]
                if "none" in offered:      # jev side: no calls, no tokens, no route
                    sub = {"calls": 0, "attempted": 1, "unavailable": 1}
                else:                      # triage: names the route that served it
                    sub = {"calls": 1, "cost_usd": 0.0, "cost_reported": True,
                           "provider": "typesafe", "model_served": "jev-nand-v2"}
            return ans, sub

        embed_nand = {
            "entities": [{"name": "Tortoise", "kind": "product-strategy:product"}],
            "points": [
                {"content": "Tortoise requires PostgreSQL for durable storage.",
                 "pointKind": "statement", "about_entities": ["Tortoise"],
                 "quote": "requires PostgreSQL"},
                {"content": "Tortoise never uses PostgreSQL for durable storage.",
                 "pointKind": "statement", "about_entities": ["Tortoise"],
                 "quote": "never uses PostgreSQL"},
            ],
            "events": [],
            "relations": [],
        }
        res_nand = dispatch_connections(embed_nand, decider=_nand_decider)
        jev_nand = res_nand["stats"]["jev"]
        assert jev_nand["cost_reported"] is True
        assert jev_nand["provider"] == "typesafe"
        assert jev_nand["model"] == "jev-nand-v2"
        llm_nand_only = _empty_llm_stats()
        rollup_dispatch_spend(llm_nand_only, res_nand["stats"])
        assert llm_nand_only["by_stage"]["dispatch_jev"]["typesafe"]["jev-nand-v2"]

        # 4b. ⛔ A side that spent TOKENS without naming a route must NOT donate the
        # other side's route to the merge (`#15954` review round 3): the
        # `not _own_calls` short-circuit let a `calls: 0`-but-tokened family side
        # borrow the NAND side's route and price its unnamed tokens at it (measured:
        # 3,000 unnamed tokens table-priced at deepseek/deepseek-chat).
        def _tokens_no_route_decider(items):
            ans, sub = {}, None
            for item_id, _t, offered in items:
                ans[item_id] = offered[0]
                if "none" in offered:   # part_of store arm: tokens but calls: 0, no route
                    sub = {"calls": 0, "attempted": 1,
                           "input_tokens": 500, "output_tokens": 50}
                else:                    # triage: names a rate-tabled route
                    sub = {"calls": 1, "cost_usd": 0.0,
                           "provider": "deepseek", "model_served": "deepseek-chat"}
            return ans, sub

        embed_donor = {
            "entities": [
                {"name": "Retry Hardening Epic", "kind": "dev:epic"},
                {"name": "Tortoise", "kind": "product-strategy:product"},
            ],
            "points": [
                {"content": "Retry Hardening Epic advances Reliability Theme.",
                 "pointKind": "statement",
                 "about_entities": ["Retry Hardening Epic"],
                 "quote": "advances Reliability Theme"},
                {"content": "Tortoise requires PostgreSQL for durable storage.",
                 "pointKind": "statement", "about_entities": ["Tortoise"],
                 "quote": "requires PostgreSQL"},
                {"content": "Tortoise never uses PostgreSQL for durable storage.",
                 "pointKind": "statement", "about_entities": ["Tortoise"],
                 "quote": "never uses PostgreSQL"},
            ],
            "events": [],
            "relations": [],
        }
        res_donor = dispatch_connections(
            embed_donor, decider=_tokens_no_route_decider,
            store_entities={"reliability theme": {
                "id": "obj-theme-1", "name": "Reliability Theme",
                "kind": "dev:theme"}})
        jev_donor = res_donor["stats"]["jev"]
        assert jev_donor["provider"] is None and jev_donor["model"] is None
        llm_donor = _empty_llm_stats()
        rollup_dispatch_spend(llm_donor, res_donor["stats"])
        assert llm_donor["calls_priced_from_table"] == 0
        assert llm_donor["cost_complete"] is False

        # 5. Usage-less succeeded call counts toward `calls_without_usage` on both bucket & top-level.
        llm_nousage = _empty_llm_stats()
        rollup_dispatch_spend(llm_nousage, None, escalate_stats={
            "calls": 2, "attempted": 2, "cost_usd": 0.0, "cost_reported": False,
            "input_tokens": 0, "output_tokens": 0,
            "provider": "deepseek", "model": "deepseek-chat",
        })
        assert llm_nousage["calls_without_usage"] == 2
        b = llm_nousage["by_stage"]["dispatch_escalate"]["deepseek"]["deepseek-chat"]
        assert b["calls_without_usage"] == 2
