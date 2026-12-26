"""``#14910`` stage 3 — the type-dispatched connection, measured on the eval's tiers.

Every case here is one of ``#14911``'s declared tiers (PR ``#14913``'s corpus,
quoted in :data:`TIERS` below), and every assertion is the tier's own ground truth
— so this file is the stage-3 acceptance, not a private idea of what good looks
like.

**Red at the branch point.** The branch point for this file is ``3b6177c83faf``
(stage 1+2 only): ``tortoise.connection_dispatch`` does not exist there, so every
case in :class:`TestTheTiers` errors on import — i.e. **every** connection-level
assertion below was unsatisfiable before this change. That is deliberately a
weaker claim than "measured red": for a stage that adds a mechanism, the honest
before-measurement is the eval's, and it is recorded in
``docs/evidence/14910-type-dispatch/REPORT.md`` (hasPart only same-sentence,
arrow reversed on cross-sentence/paragraph, ``T-nand`` recall 0 against the cosine
baseline, ``T-portfolio-reuse`` 0/1, relation precision 0.200). Run:

    TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_14910_connection_dispatch.py -v

Nothing here touches a graph, a model or the network: the module is a pure
planner over an ``embed_list``, and the deciders used below are stubs.
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from tortoise.batch_normalise import closed_choice
from tortoise.connection_dispatch import (
    BASELINE_COSINE_TAU,
    CONTAINMENT_DIRECTION,
    DECISION_TYPES,
    FAMILY_NAND,
    NLI_CONTRADICTION,
    NLI_ENTAILMENT,
    NONE,
    _localised_refutation,
    _refutation_cues_in,
    admissible_predicates,
    containment_declarations,
    containment_proposal_grounding,
    dispatch_connections,
    part_of_candidates,
    question_scope,
    triage_pairs,
)

#: The eval corpus's texts, quoted from ``#14911``'s ``corpus/corpus.json``
#: (PR ``#14913``). ⛔ Quoted rather than paraphrased: a test that rewrote the
#: tier's own words would be measuring a different corpus.
TIERS: dict[str, dict] = {
    "T-easy": {
        "entities": [
            {"name": "Tortoise", "kind": "product-strategy:product"},
            {"name": "memory re-injection", "kind": "product-strategy:feature"},
        ],
        "points": [{
            "content": "Tortoise is our agent-memory product. Tortoise ships a "
                       "capability called memory re-injection, which "
                       "re-surfaces a past decision when a related question is "
                       "asked later.",
            "about_entities": ["Tortoise", "memory re-injection"],
        }],
        "expect": {"edges": {("Tortoise", "memory re-injection")}},
    },
    "T-cross-sentence": {
        "entities": [
            {"name": "Tortoise", "kind": "product-strategy:product"},
            {"name": "salience decay", "kind": "product-strategy:feature"},
        ],
        "points": [
            {"content": "Tortoise is the product we sell to agent teams. It is "
                        "the only thing on the price list that a customer "
                        "installs themselves.",
             "about_entities": ["Tortoise"]},
            {"content": "The newest capability inside it is salience decay, "
                        "which lowers a claim's weight when nothing references "
                        "it for a full quarter.",
             "about_entities": ["salience decay"]},
        ],
        # ⛔ DIRECTIONAL: `#14911` measured `salience decay → Tortoise`, i.e. the
        # edge stored with the arrow BACKWARDS. The tuple order is the assertion.
        "expect": {"edges": {("Tortoise", "salience decay")}},
    },
    "T-cross-paragraph": {
        "entities": [
            {"name": "Tortoise", "kind": "product-strategy:product"},
            {"name": "salience decay", "kind": "product-strategy:feature"},
        ],
        "points": [
            {"content": "Product overview. Tortoise is the product we sell to "
                        "agent teams.",
             "about_entities": ["Tortoise"]},
            {"content": "Roadmap. The newest capability inside it is salience "
                        "decay.",
             "about_entities": ["salience decay"]},
        ],
        "expect": {"edges": {("Tortoise", "salience decay")}},
    },
    "T-portfolio-reuse": {
        "entities": [
            {"name": "Alpha", "kind": "product-strategy:product"},
            {"name": "Beta", "kind": "product-strategy:product"},
            {"name": "audit-log", "kind": "product-strategy:feature"},
        ],
        "points": [{
            "content": "Yes, and deliberately so. Both Alpha and Beta use the "
                       "same audit-log module. It is built and maintained once "
                       "by the platform team and consumed by both products, so "
                       "a fix to it ships to both.",
            "about_entities": ["Alpha", "Beta", "audit-log"],
        }],
        # ONE module entity, TWO edges — the inverse of the over-merge guard.
        "expect": {"edges": {("Alpha", "audit-log"), ("Beta", "audit-log")},
                   "entities_per_module": 1},
    },
    "T-same-name-different-parent": {
        "entities": [
            {"name": "Alpha", "kind": "product-strategy:product"},
            {"name": "Beta", "kind": "product-strategy:product"},
            {"name": "Alpha's login", "kind": "product-strategy:feature"},
            {"name": "Beta's login", "kind": "product-strategy:feature"},
        ],
        "points": [
            {"content": "Alpha's login is passwordless: it sends a magic link "
                        "and never stores a password.",
             "about_entities": ["Alpha", "Alpha's login"]},
            {"content": "Beta's login is SSO-only and refuses a magic link on "
                        "purpose.",
             "about_entities": ["Beta", "Beta's login"]},
        ],
        "expect": {"edges": {("Alpha", "Alpha's login"),
                             ("Beta", "Beta's login")}},
    },
}


def _tier(name: str) -> dict:
    """A tier's batch, in the shape ``dispatch_connections`` consumes."""
    tier = TIERS[name]
    return {"entities": tier["entities"], "points": tier["points"],
            "events": [], "operators": [], "relations": []}


def _edges(dispatched: dict) -> set[tuple[str, str]]:
    return {(str(r["src"]), str(r["dst"])) for r in dispatched["relations"]}


class StubDecider:
    """A ``classify_decider``-shaped stub: answers from a scripted table.

    It is the seam's ``(items) -> (assignments, stats)`` contract, so the closed
    choice is exercised through the SAME callable shape JEV provides — a test that
    invented a different shape would pass while the real rung failed.
    """

    def __init__(self, answers: dict[tuple[str, str], list[str]]) -> None:
        self._answers = answers
        self.calls: list[list[tuple[str, str, list[str]]]] = []

    def __call__(self, items: list[tuple[str, str, Any]]
                 ) -> tuple[dict[str, str], dict]:
        self.calls.append([(i, t, list(o)) for i, t, o in items])
        out: dict[str, str] = {}
        for item_id, _text, _offered in items:
            script = self._answers.get((item_id, "any"))
            if script:
                out[item_id] = script[0]
            else:
                out[item_id] = NONE
        return out, {"calls": 1, "cost_usd": 0.0}


def stub_escalate(label: str):
    """The seam's MODEL slot, answering ONE label — ``(item_id, text, offered)``.

    ⛔ The triage verdict is a model's decision (#14198): the deterministic arms are
    the exact-identity guard and the arithmetic leg, and NEITHER of them reads English.
    A test that wants a verdict therefore has to supply the rung that produces one —
    which is also what makes it a test of the PRODUCT path rather than of a matcher
    that only this file exercised.
    """

    def escalate(item_id: str, text: str, offered: Sequence[str]) -> str | None:
        assert str(item_id).startswith("nli:"), item_id
        assert "Provenance:" in text, text
        return label if label in offered else None

    return escalate


# ── the declared vocabulary ───────────────────────────────────────────────


class TestTheDeclaredVocabulary:
    def test_every_containment_row_names_a_declared_predicate(self) -> None:
        """⛔ No free-text predicate: each containment row's predicate is in the
        packs' declared set or is the ONTOLOGY §2 composition word `hasPart`."""
        from tortoise.relation_guards import declared_relation_pairs

        declared = declared_relation_pairs() or {}
        for row in containment_declarations(declared):
            assert row.predicate in declared or row.predicate == "hasPart", (
                f"{row.predicate!r} is not a declared relation "
                f"({row.source})")
            assert row.predicate in CONTAINMENT_DIRECTION

    def test_one_containment_spelling_per_declared_kind_pair(self) -> None:
        """Two packs declare `product ⊃ feature` twice (a `relations[]` row and an
        `hierarchies[]` entry). One kind pair gets ONE spelling, or a
        single-parent case ties against itself and holds."""
        rows = containment_declarations()
        pairs = [(r.container_kind.casefold(), r.part_kind.casefold())
                 for r in rows]
        assert len(pairs) == len(set(pairs)), pairs

    def test_admissible_predicates_are_the_declaration_and_nothing_else(self) -> None:
        forward = admissible_predicates("product-strategy:product",
                                        "product-strategy:feature")
        assert {"predicate": "contains", "orientation": "forward"} in forward
        # A pair the packs declare nothing for offers NOTHING — this is the whole
        # of "wrong-kind candidates are never offered", and it is why `related`
        # can no longer be the fallback.
        assert admissible_predicates("core:team", "core:role") == []
        assert admissible_predicates("core:team", "core:project") == []

    def test_venture_investment_haspart_program_is_whole_to_part(self) -> None:
        """`venture: investment ⊃ program` is declared as `hasPart` written
        CONTAINER-first (#16665: the old `partOf` row was the inverse direction
        and a separate predicate; ONTOLOGY §3.7 has one `hasPart` edge)."""
        rows = admissible_predicates("venture:investment", "venture:program")
        assert {"predicate": "hasPart", "orientation": "forward"} in rows


# ── the tiers ─────────────────────────────────────────────────────────────


class TestTheTiers:
    @pytest.mark.parametrize("name", ["T-easy", "T-cross-sentence",
                                      "T-cross-paragraph"])
    def test_the_declared_parent_is_found_with_the_right_arrow(self, name: str,
                                                              ) -> None:
        """`hasPart`/`contains` found, and DIRECTIONAL recall 1.0 — the tier's
        own ground truth is the tuple order, because `#14911` measured the reverse
        (`salience decay → Tortoise`) and called that a different defect from
        "missing"."""
        out = dispatch_connections(_tier(name))
        assert _edges(out) == TIERS[name]["expect"]["edges"], out["relations"]
        for rel in out["relations"]:
            assert rel["predicate"] in dict(CONTAINMENT_DIRECTION)

    def test_cross_sentence_is_not_solved_by_similarity_alone(self) -> None:
        """The parent is identified from DOCUMENT CONTEXT: the two mentions share
        no batch item, so a same-item rule would find nothing here."""
        batch = _tier("T-cross-sentence")
        assert not (set(batch["points"][0]["about_entities"])
                    & set(batch["points"][1]["about_entities"]))
        from tortoise.connection_dispatch import batch_entities

        entities = batch_entities(batch)
        part = next(e for e in entities if e["name"] == "salience decay")
        candidates = part_of_candidates(part, entities,
                                        containment_declarations())
        assert [c["name"] for c in candidates] == ["Tortoise"]
        assert candidates[0]["shared_items"] == 0

    def test_portfolio_reuse_is_one_entity_with_two_edges(self) -> None:
        """The inverse of the over-merge guard: `#14911` measured 0/1 on both
        profiles. A reuse statement binds BOTH declared containers to ONE
        entity."""
        out = dispatch_connections(_tier("T-portfolio-reuse"))
        assert _edges(out) == TIERS["T-portfolio-reuse"]["expect"]["edges"]
        modules = {rel["dst"] for rel in out["relations"]}
        assert modules == {"audit-log"}, modules
        bands = {d["band"] for d in out["decisions"]
                 if d["family"] == "part_of" and d["dst"] == "audit-log"}
        assert bands == {"band_reuse"}, bands

    def test_same_name_different_parent_stays_two_edges(self) -> None:
        out = dispatch_connections(_tier("T-same-name-different-parent"))
        assert _edges(out) == TIERS["T-same-name-different-parent"]["expect"][
            "edges"]
        # No cross edges: Alpha must not own Beta's login and vice versa.
        assert ("Alpha", "Beta's login") not in _edges(out)
        assert ("Beta", "Alpha's login") not in _edges(out)

    def test_a_pair_with_no_declared_relation_gets_no_edge(self) -> None:
        """⛔ The `related` collapse's fix: no declaration → no edge, and no
        similarity fallback. Two co-mentioned entities of kinds no pack relates
        produce nothing."""
        batch = {
            "entities": [
                {"name": "Platform", "kind": "core:team"},
                {"name": "Sales Lead", "kind": "core:role"},
            ],
            "points": [{"content": "The Platform team and the Sales Lead met.",
                        "about_entities": ["Platform", "Sales Lead"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert out["relations"] == []
        assert out["operators"] == []

    def test_a_declared_relation_is_chosen_from_the_declaration(self) -> None:
        """`dev:api dependsOn dev:database` is declared; the pair is stated
        together, and the single admissible predicate is bound at the band rung
        without a model call."""
        batch = {
            "entities": [
                {"name": "billing api", "kind": "dev:api"},
                {"name": "orders db", "kind": "dev:database"},
            ],
            "points": [{"content": "The billing api dependsOn the orders db.",
                        "about_entities": ["billing api", "orders db"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert {"src": "billing api", "dst": "orders db",
                "predicate": "dependsOn"} in out["relations"]
        assert out["stats"]["bands"]["declared"]["band"] == 1
        assert out["stats"]["bands"]["declared"]["choice"] == 0

    def test_an_ambiguous_pair_asks_the_closed_choice_and_never_guesses(
            self) -> None:
        """Two declared predicates between one pair, no decider: the decision is
        `held` and NO edge is written. A guess here is an unrecoverable
        mis-typing."""
        from tortoise.connection_dispatch import _dispatch_declared

        entities = [
            {"name": "feature one", "kind": "product-strategy:feature",
             "items": [0]},
            {"name": "segment one", "kind": "product-strategy:customerSegment",
             "items": [0]},
        ]
        declared = {
            "addresses": (("product-strategy:feature",
                           "product-strategy:customerSegment"),),
            "targets": (("product-strategy:feature",
                         "product-strategy:customerSegment"),),
        }
        stats = {"held": 0, "truncated": 0}
        out = _dispatch_declared({"entities": entities, "points": [],
                                  "events": [], "operators": [],
                                  "relations": []},
                                 entities, declared, decider=None,
                                 escalate=None, stats=stats)
        assert out and out[0].band == "held"
        assert stats["held"] == 1

    def test_a_stub_decider_resolves_the_ambiguity_through_the_seam_rung(
            self) -> None:
        from tortoise.connection_dispatch import _dispatch_declared

        entities = [
            {"name": "feature one", "kind": "product-strategy:feature",
             "items": [0]},
            {"name": "segment one", "kind": "product-strategy:customerSegment",
             "items": [0]},
        ]
        declared = {
            "addresses": (("product-strategy:feature",
                           "product-strategy:customerSegment"),),
            "targets": (("product-strategy:feature",
                         "product-strategy:customerSegment"),),
        }
        decider = StubDecider({("declared:feature one->segment one", "any"):
                               ["addresses"]})
        stats = {"held": 0, "truncated": 0}
        out = _dispatch_declared({"entities": entities,
                                  "points": [{"content": "feature one addresses segment one.",
                                              "about_entities": ["feature one", "segment one"]}],
                                  "events": [], "operators": [],
                                  "relations": []},
                                 entities, declared, decider=decider,
                                 escalate=None, stats=stats)
        assert out and out[0].predicate == "addresses" and out[0].rung == "jev"


# ── NAND: question-scoped NLI, reported against the cosine baseline ───────


NAND_BATCH = {
    "entities": [{"name": "dashboard palette", "kind": "core:decision"}],
    "points": [
        {"content": "We will use red for the dashboard palette. Red reads as "
                    "urgent and the dashboard is an alerting surface.",
         "about_entities": ["dashboard palette"]},
        {"content": "On reflection, blue is the right palette for the dashboard. "
                    "Red was wrong for an alerting surface because it makes "
                    "every tile look critical, so red should not ship.",
         "about_entities": ["dashboard palette"]},
    ],
    "events": [], "operators": [], "relations": [],
}

#: A MINIMAL PAIR — one answer, one side negated. This is the only contradiction
#: shape a token set can decide, and it is what the deterministic arm is scoped
#: to (``_localised_refutation``).
#:
#: ⛔ ``NAND_BATCH`` above is NOT one: its two answers are two DIFFERENT
#: statements — after a one-sided negation cue is removed the remainders are still
#: different, so no token set can decide it (``answer_overlap`` is not the test:
#: the minimal pair below is equally disjoint and IS decided). The arm that used
#: to fire on it fired on *"the answers differ"*, which is true of any two
#: different sentences. Measured over ``#14911``'s corpus: 5 firings, 3 of them in
#: tiers that declare no contradiction, and a full run took
#: ``nand_contradictions`` 0 → 50 where the corpus declares two (``#14912``
#: review, 2026-12-01). ``NAND_BATCH`` therefore asserts ``held`` here.
MINIMAL_NAND_BATCH = {
    "entities": [{"name": "battery policy", "kind": "core:standard"}],
    "points": [
        {"content": "The battery is replaceable.",
         "about_entities": ["battery policy"]},
        {"content": "The battery is not replaceable.",
         "about_entities": ["battery policy"]},
    ],
    "events": [], "operators": [], "relations": [],
}


class TestNand:
    def test_the_scope_is_the_question_not_the_similarity(self) -> None:
        scopes = question_scope(NAND_BATCH, [])
        assert len(scopes) == 1
        assert len(scopes[0]["assertions"]) == 2

    def test_the_corpus_reversal_is_held_not_guessed(self) -> None:
        """``#14911``'s `T-nand` reversal, ``held`` — and why that is the correct
        verdict rather than a loss.

        The two assertions answer one question with DISJOINT answers
        (``answer_overlap == []``, cosine ``0.4056``): one names a palette value
        and reads as urgent, the other names the other value and refutes it.
        Nothing in the TOKENS says the two are one answer with a negation — the
        reversal is in the prose. A token set that calls this a contradiction
        calls *any* two differently-worded statements about one subject a
        contradiction with a cue in one of them, which is the measured defect
        (``#14912`` review: 0 → 50 NANDs, 10 of 13 tiers, two declared). The
        jev/escalated rungs own this pair; unarmed, it is ``held`` — reported, and
        explicitly not a clean negative."""
        scopes = question_scope(NAND_BATCH, [])
        verdicts, stats = triage_pairs(scopes)
        assert [v["verdict"] for v in verdicts] == ["held"]
        assert verdicts[0]["cosine"] < BASELINE_COSINE_TAU
        assert verdicts[0]["baseline_would_flag"] is False
        # ⛔ NOT `answer_overlap == []` (a two-assertion scope is disjoint by
        # CONSTRUCTION) and not `answers_differ` either (entailed by `held`): the
        # discriminating fact is that the pair does NOT localise — after the
        # negation cues are removed the remainders are still different, which is
        # exactly what `_localised_refutation` refuses to guess past.
        pair = scopes[0]["assertions"]
        fired, _cues = _localised_refutation(
            pair[0]["answer"], pair[1]["answer"],
            _refutation_cues_in(pair[0]["token_seq"]),
            _refutation_cues_in(pair[1]["token_seq"]))
        assert fired is False
        assert stats["contradiction"] == 0 and stats["held"] == 1
        assert dispatch_connections(NAND_BATCH)["operators"] == []

    def test_a_localised_reversal_reaches_the_seam_and_writes(self) -> None:
        """ONE answer, one side negated — the canonical contradiction.

        ⛔ The DECISION is the model's (#14198): the pair reaches the four-way seam,
        the rung answers `contradiction`, and the verdict writes. What the test pins
        is the product behaviour — a denial is a NAND and a restatement is not — not
        which of several matchers decided it.
        """
        scopes = question_scope(MINIMAL_NAND_BATCH, [])
        verdicts, stats = triage_pairs(scopes, escalate=stub_escalate("contradiction"))
        assert [v["verdict"] for v in verdicts] == [NLI_CONTRADICTION]
        assert verdicts[0]["rung"] == "escalated"
        assert verdicts[0]["cosine"] >= BASELINE_COSINE_TAU
        assert stats["contradiction"] == 1

    def test_the_nand_lands_as_an_operator_on_the_two_assertions(self) -> None:
        out = dispatch_connections(MINIMAL_NAND_BATCH,
                                   escalate=stub_escalate("contradiction"))
        nanDs = [o for o in out["operators"] if o["op_type"] == "NAND"]
        assert len(nanDs) == 1, out["operators"]
        assert nanDs[0]["src"].startswith("The battery is replaceable.")
        assert nanDs[0]["dst"].startswith("The battery is not replaceable.")

    def test_a_restatement_is_not_a_contradiction(self) -> None:
        """The high-overlap hard negative: two wordings of ONE answer. A cosine
        threshold flags this pair first, and the seam does not — the rung answers
        `entailment`, and no operator is written."""
        batch = {
            "entities": [{"name": "churn cause", "kind": "core:decision"}],
            "points": [
                {"content": "Customers churn because onboarding is slow.",
                 "about_entities": ["churn cause"]},
                {"content": "The reason customers churn is that onboarding is "
                            "slow.",
                 "about_entities": ["churn cause"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        scopes = question_scope(batch, [])
        verdicts, _stats = triage_pairs(scopes, escalate=stub_escalate("entailment"))
        assert [v["verdict"] for v in verdicts] == [NLI_ENTAILMENT]
        assert dispatch_connections(
            batch, escalate=stub_escalate("entailment"))["operators"] == []

    # ⛔ The over-fire the eval recorded: `stats.nand_contradictions` summed to
    # 50 across `#14911`'s corpus, which declares TWO contradictions, in 10 of 13
    # tiers — because the arm's only other condition is "the answers differ",
    # which is true of almost any two differently-worded sentences. The measured
    # cause is a cue that does not scope over a disputed proposition.

    def test_a_disjunction_cue_is_not_a_refutation(self) -> None:
        """`rather than` is a PREFERENCE, not a refutation — and on the corpus's
        own `T-easy` text it alone turned an agreeing pair into a NAND.

        FAILS IF the cue is read as a bare set intersection again: the old test
        (`frozenset(tokens) & REFUTATION_CUES`) answers True here, the pair comes
        out `contradiction` at cosine 0.48, and a NAND operator is minted — and a
        NAND MOVES EP.
        """
        batch = {
            "entities": [{"name": "Tortoise",
                          "kind": "product-strategy:product"}],
            "points": [
                # Both quoted from `#14911`'s `corpus.json` `T-easy` doc.
                {"content": "Tortoise ships a capability called memory "
                            "re-injection, which re-surfaces a past decision "
                            "when a related question is asked later.",
                 "about_entities": ["Tortoise"]},
                {"content": "That capability is why renewal conversations "
                            "start with the graph rather than with a search "
                            "box.",
                 "about_entities": ["Tortoise"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        scopes = question_scope(batch, [])
        verdicts, stats = triage_pairs(scopes)
        assert stats["contradiction"] == 0, [v["evidence"] for v in verdicts]
        assert dispatch_connections(batch)["operators"] == [], (
            "a disjunction minted a NAND operator")

    def test_an_additive_cue_is_not_a_refutation(self) -> None:
        """`not only X` ADDS a case; it refutes nothing. FAILS IF `not` is read
        without its collocation — the pair then reads `contradiction`."""
        batch = {
            "entities": [{"name": "decision entry",
                          "kind": "core:decision"}],
            "points": [
                {"content": "The decision entry re-surfaces a past decision "
                            "when a related question is asked later.",
                 "about_entities": ["decision entry"]},
                {"content": "The decision entry re-surfaces when a related "
                            "question is asked later, not only on a keyword "
                            "search.",
                 "about_entities": ["decision entry"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        verdicts, stats = triage_pairs(question_scope(batch, []))
        assert stats["contradiction"] == 0, [v["evidence"] for v in verdicts]

    def test_the_gate_does_not_suppress_a_genuine_reversal(self) -> None:
        """The other half, so the fix cannot be a broad narrowing: `no longer`
        is a real reversal, and a pair that states it must still be able to write
        when the seam says so.

        ⛔ The pair reaches the MODEL — that is the #14198 property this pins: no
        legacy collocation table stands between a reversal and the rung.
        """
        batch = {
            "entities": [{"name": "retry policy", "kind": "core:decision"}],
            "points": [
                {"content": "The retry policy retries 5xx responses.",
                 "about_entities": ["retry policy"]},
                {"content": "The retry policy no longer retries 5xx responses.",
                 "about_entities": ["retry policy"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        verdicts, stats = triage_pairs(question_scope(batch, []),
                                       escalate=stub_escalate("contradiction"))
        assert [v["verdict"] for v in verdicts] == [NLI_CONTRADICTION]
        assert stats["contradiction"] == 1

    def test_an_inconclusive_pair_is_held_not_read_as_a_clean_negative(self) -> None:
        """Different answers, no refutation cue, no decider: `held`. ``#14911``
        says an unresolved side is *reported as unresolved, never as a clean
        negative*."""
        batch = {
            "entities": [{"name": "launch date", "kind": "core:decision"}],
            "points": [
                {"content": "The launch date is March.",
                 "about_entities": ["launch date"]},
                {"content": "The launch date is April.",
                 "about_entities": ["launch date"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        scopes = question_scope(batch, [])
        verdicts, stats = triage_pairs(scopes)
        assert [v["verdict"] for v in verdicts] == ["held"]
        assert stats["held"] == 1

    def test_each_pair_is_asked_under_an_id_that_identifies_IT(self) -> None:
        """⛔ A closed choice is id-keyed, so a colliding id applies ONE answer to a
        question never asked. Both ids did: `impl:{i}->{i+1}` named (0,1) for
        every pair out of point 0, and `nli:{i}-{j}` restarted per section so a
        points pair and an events pair both read `nli:0-1`."""
        answers: list[str] = []

        def decider(items: list[tuple[str, str, Any]]
                    ) -> tuple[dict[str, str], dict]:
            answers.extend(i for i, _t, _o in items)
            return {items[0][0]: NONE}, {}

        # IMPL: three same-subject points, so pairs (0,1) and (0,2) both arise.
        impl_batch = {
            "entities": [{"name": "pricing", "kind": "core:decision"}],
            "points": [
                {"content": "Enterprise pricing rises because support costs "
                            "doubled.", "about_entities": ["pricing"]},
                {"content": "Support costs doubled, so enterprise pricing must "
                            "rise.", "about_entities": ["pricing"]},
                {"content": "A second support team was hired, which is why "
                            "enterprise pricing can rise.",
                 "about_entities": ["pricing"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        dispatch_connections(impl_batch, decider=decider)
        # Each question is asked CHOICE_ROUNDS times, so the assertion is over
        # the DISTINCT ids: three pairs, three ids.
        impl_ids = sorted({a for a in answers if a.startswith("impl:")})
        assert impl_ids == ["impl:0->1", "impl:0->2", "impl:1->2"], impl_ids

        # NLI: a points scope AND an events scope, both with index 0/1.
        # (`answers` is cleared: the IMPL batch's own scope also asked NLI
        # questions, and this arm is about the NLI ids of THIS batch.)
        answers.clear()
        nli_batch = {
            "entities": [{"name": "launch date", "kind": "core:decision"}],
            "points": [
                {"content": "The launch date is March.",
                 "about_entities": ["launch date"]},
                {"content": "The launch date is April.",
                 "about_entities": ["launch date"]},
            ],
            "events": [
                {"content": "The launch slipped from March.",
                 "about_entities": ["launch date"]},
                {"content": "The launch landed in April.",
                 "about_entities": ["launch date"]},
            ],
            "operators": [], "relations": [],
        }
        dispatch_connections(nli_batch, decider=decider)
        nli_ids = sorted({a for a in answers if a.startswith("nli:")})
        # FOUR assertions share the subject, so one scope holds SIX unordered
        # pairs and each must be its own question. Under the colliding id the
        # points pair and the events pair shared `nli:0-1`, so the count fell
        # below six — which is what makes this assertion discriminating.
        assert len(nli_ids) == 6, nli_ids
        assert all(i.count(":") >= 3 for i in nli_ids), nli_ids

    def test_the_nli_rung_is_a_FOUR_way_closed_choice(self) -> None:
        """When neither deterministic guard decides, the seam is offered EXACTLY
        (contradiction, replacement, entailment, neutral) — a closed set, so no model
        can answer a fourth thing.

        ⛔ ``replacement`` is the label the 2-stage judge was validated on; the seam
        maps it onto :data:`NLI_SUPERSEDE` (see
        ``test_14198_hybrid_seam.py::TestTheUnifiedQuestion::
        test_a_replacement_on_ONE_source_becomes_a_supersession`` — an earlier cut of
        this citation named a test that does not exist).
        """
        batch = {
            "entities": [{"name": "launch date", "kind": "core:decision"}],
            "points": [
                {"content": "The launch date is March.",
                 "about_entities": ["launch date"]},
                {"content": "The launch date is April.",
                 "about_entities": ["launch date"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        decider = StubDecider({("nli:points:0-points:1", "any"):
                               ["contradiction"]})
        scopes = question_scope(batch, [])
        # `#15834`: an unconfirmed decider's mutating proposal needs Stage-2
        # confirmation before writing (without one it fails closed to `held`).
        verdicts, _stats = triage_pairs(
            scopes, decider=decider,
            confirm=lambda _iid, _txt, _off, proposed: proposed)
        assert verdicts[0]["verdict"] == NLI_CONTRADICTION
        assert verdicts[0]["rung"] == "jev"
        offered = decider.calls[0][0][2]
        assert offered == ["contradiction", "replacement", "entailment", "neutral"]


class TestTheReuseArmIsNotASingleCue:
    def test_a_cue_word_alone_does_not_bind_a_second_container(self) -> None:
        """⛔ `once` is in the reuse cue set, and a document that says *"Alpha
        rotated the audit-log key once"* is not stating that Beta shares anything.
        The arm requires the statement to NAME a second candidate container."""
        batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "audit-log", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Alpha rotated the audit-log key once in "
                                   "March.",
                        "about_entities": ["Alpha", "audit-log"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert not any(d["band"] == "band_reuse" for d in out["decisions"])
        assert ("Beta", "audit-log") not in _edges(out), out["relations"]
        out_esc = dispatch_connections(
            batch,
            source_turns=["Alpha rotated the audit-log key once in March."],
            escalate=lambda iid, _p, offered: "Alpha" if iid == "part_of:audit-log" and "Alpha" in offered else None,
        )
        assert not any(d["band"] == "band_reuse" for d in out_esc["decisions"])
        assert _edges(out_esc) == {("Alpha", "audit-log")}, out_esc["relations"]

    def test_the_cue_words_that_name_sharing_are_not_stopword_dead(self) -> None:
        """`both` / `same` are stopwords AND declared reuse cues, so the cue match
        runs on the raw token view. A filtered view made both of them dead."""
        from tortoise.connection_dispatch import _STOPWORDS, REUSE_CUES, _raw_tokens

        assert REUSE_CUES & _STOPWORDS, "the fixture no longer exercises the trap"
        assert _raw_tokens("both products use the same module") & REUSE_CUES

    def test_the_stopword_cues_alone_bind_both_containers(self) -> None:
        """⛔ The row above pins the PRIMITIVE (``_raw_tokens`` keeps stopwords) —
        it does not pin the CALL SITE, so on its own it cannot see the fix.
        Measured: reverting the cue match in ``_dispatch_part_of`` to
        ``_content_set`` left all 48 rows of this suite green, because the only
        other reuse fixture (``T-portfolio-reuse``) also spells the non-stopword
        cues ``once`` and ``consumed``.

        So this batch's share statement carries the declared STOPWORD cues and
        nothing else. Revert the call site and ``reuse_items`` is empty, the two
        containers tie on document context, and the arm HOLDS — one module split
        into two fictions, the ``#14911`` ``T-portfolio-reuse`` failure the arm
        exists to prevent."""
        from tortoise.connection_dispatch import (
            REUSE_CUES,
            _content_set,
            _raw_tokens,
        )

        batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "audit-log", "kind": "product-strategy:feature"},
            ],
            "points": [{
                "content": "Both Alpha and Beta use the same audit-log module.",
                "about_entities": ["Alpha", "Beta", "audit-log"],
            }],
            "events": [], "operators": [], "relations": [],
        }
        content = batch["points"][0]["content"]
        # The fixture guard: the stopword cues are the WHOLE of the cue evidence
        # here, so a filtered view must erase every cue and no assertion below
        # can pass for a reason unrelated to the call site under test.
        assert (_raw_tokens(content) & REUSE_CUES) - _content_set(content) == {
            "both", "same"}, "the fixture no longer isolates the stopword cues"

        out = dispatch_connections(batch)
        assert _edges(out) == {("Alpha", "audit-log"),
                              ("Beta", "audit-log")}, out["relations"]
        bands = {d["band"] for d in out["decisions"]
                 if d["family"] == "part_of" and d["dst"] == "audit-log"}
        assert bands == {"band_reuse"}, out["decisions"]


class TestTheItemIndexSpaceIsBatchGlobal:
    """⛔ BLOCKING review finding 1 — ``points`` and ``events`` are ONE index space.

    Both sections restarted their enumeration at ``0``, and ``batch_entities``
    merged the two into one ``set[int]`` on ``rec["items"]``, so the integer ``0``
    meant "point 0" AND "event 0". Every consumer that intersects two entities'
    ``items`` then read that collision as a shared batch item — i.e. as document
    context the document does not have. Each row below pins ONE consumer, and
    each is built so the collision is what produces the wrong edge: with the
    shared space the arms fire, with typed indices they cannot.

    Measured before the fix (each of these three tests fails on the pre-fix
    module): the band BINDS a parent the document never identified, the reuse arm
    binds EVERY candidate, and a declared relation is written between two entities
    no sentence states together.
    """

    def test_part_of_does_not_bind_a_parent_from_a_colliding_event(
            self) -> None:
        """The part is mentioned only in an EVENT; the two candidate containers
        only in two different POINTS. Nothing in the batch names a container next
        to the part, so the parent is a genuine tie and must be HELD — a
        colliding ``0`` made the first container "strictly lead" on one shared
        item and bound it at `band`."""
        batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "audit-log", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Alpha went to market first.",
                 "about_entities": ["Alpha"]},
                {"content": "Beta followed a year later.",
                 "about_entities": ["Beta"]},
            ],
            "events": [
                {"content": "A release shipped in March.",
                 "about_entities": ["audit-log"]},
            ],
            "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        part_of = [d for d in out["decisions"] if d["family"] == "part_of"]
        assert part_of, out["decisions"]
        assert {d["band"] for d in part_of} == {"held"}, part_of
        assert not {e for e in _edges(out)
                    if e[1] == "audit-log" or e[0] == "audit-log"}, out

    def test_the_reuse_arm_does_not_fire_on_a_colliding_event(self) -> None:
        """The reuse CUE word is in a point; the part is mentioned only in an
        EVENT. The document states no sharing between the part and those
        containers, so the arm must not fire — a colliding ``0`` made the part
        "share" the cue item and ``band_reuse`` bound BOTH containers."""
        batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "audit-log", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Both Alpha and Beta use the same billing module.",
                 "about_entities": ["Alpha", "Beta"]},
            ],
            "events": [
                {"content": "An audit-log review was scheduled.",
                 "about_entities": ["audit-log"]},
            ],
            "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        bands = {d["band"] for d in out["decisions"]
                 if d["family"] == "part_of"}
        assert "band_reuse" not in bands, out["decisions"]
        assert not {e for e in _edges(out) if "audit-log" in e}, out["relations"]

    def test_a_declared_relation_needs_one_SHARED_item_not_a_collision(
            self) -> None:
        """One entity is mentioned only in an EVENT, the other only in a POINT,
        and exactly one predicate is admissible — so with the shared index space
        the pair read as "named in one batch item" and the edge was written at
        `band`, with no model call and no `held`."""
        batch = {
            "entities": [
                {"name": "billing api", "kind": "dev:api"},
                {"name": "orders db", "kind": "dev:database"},
            ],
            "points": [
                {"content": "The orders db is the system of record.",
                 "about_entities": ["orders db"]},
            ],
            "events": [
                {"content": "billing api shipped on Tuesday.",
                 "about_entities": ["billing api"]},
            ],
            "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert out["relations"] == [], out["relations"]
        assert out["stats"]["bands"]["declared"]["band"] == 0, out["stats"]

    def test_a_point_and_an_event_never_share_an_item_index(self) -> None:
        """The primitive itself: the two sections are numbered in ONE space, so
        the entities' `items` sets cannot collide."""
        from tortoise.connection_dispatch import batch_entities

        batch = {
            "entities": [{"name": "shared topic", "kind": "core:decision"}],
            "points": [{"content": "p0", "about_entities": ["shared topic"]}],
            "events": [{"content": "e0", "about_entities": ["shared topic"]}],
            "operators": [], "relations": [],
        }
        row = batch_entities(batch)[0]
        assert row["items"] == [0, 1], row


class TestTheRefutationCues:
    def test_a_temporal_adverb_is_not_a_refutation(self) -> None:
        """⛔ `already` was a declared refutation cue, and the deterministic arm's
        only other condition is "the answers differ" — so two mutually consistent
        statements produced a NAND, and a NAND moves EP."""
        batch = {
            "entities": [{"name": "retry policy", "kind": "core:standard"}],
            "points": [
                {"content": "The retry policy already excludes 4xx responses.",
                 "about_entities": ["retry policy"]},
                {"content": "The retry policy retries 5xx responses up to three "
                            "times.", "about_entities": ["retry policy"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert [o for o in out["operators"] if o["op_type"] == "NAND"] == []
        assert out["nand"][0]["verdict"] == "held"


class TestTheFamilyGuards:
    def test_a_failing_family_loses_only_that_family(self, monkeypatch) -> None:
        """⛔ A family that raises contributes NOTHING and says so — it must not
        discard the connections the other families already found. The old test
        passed a non-list `entities`, which returns before any family runs, so it
        could not see the guard at all."""
        import tortoise.connection_dispatch as cd

        def boom(*_a: Any, **_k: Any) -> list:
            raise RuntimeError("family exploded")

        monkeypatch.setattr(cd, "part_of_candidates", boom)
        out = dispatch_connections(_tier("T-easy"))
        assert any("part_of search failed" in w for w in out["warnings"]), (
            out["warnings"])
        # The dispatch still returned a well-formed plan (no raise).
        assert isinstance(out["relations"], list)

    def test_a_mistyped_about_entities_does_not_take_the_whole_plan(
            self) -> None:
        """The NAND stage runs on the same rows: a scalar `about_entities` (the
        `#11333` mistype class) must cost the NAND family, not everything."""
        batch = _tier("T-easy")
        batch["points"] = [dict(batch["points"][0], about_entities=5)]
        out = dispatch_connections(batch)
        # The scalar becomes ONE name (never an invented list), so the batch is
        # still planned and only the NAND family is affected.
        assert out["stats"]["entities"] == 2, out["stats"]
        assert isinstance(out["relations"], list)


# ── mitigation: edge-level, on the operator, with a declared strength ─────


MITIGATION_BATCH = {
    "entities": [
        {"name": "onboarding", "kind": "core:workflow"},
        {"name": "churn", "kind": "core:Outcome"},
    ],
    "points": [
        {"content": "Customers churn because onboarding is slow.",
         "about_entities": ["onboarding", "churn"]},
        {"content": "Less solid than it sounds. The churn figure covers only "
                    "the first quarter and excludes the migrated cohort "
                    "entirely, so the onboarding claim is weaker than the "
                    "sentence suggests.",
         "about_entities": ["onboarding", "churn"]},
        # The operator's TWO endpoints are points of the same capture — which is
        # what makes the MITIGATES row's refs resolvable (`src` = the reason's
        # content, `dst` = the attacked point's content, the S5 convention).
        {"content": "churn is the top risk",
         "about_entities": ["churn"]},
    ],
    "events": [],
    "operators": [{"src": "slow onboarding causes churn",
                   "dst": "churn is the top risk", "op_type": "IMPL"}],
    "relations": [],
}


class TestMitigation:
    def test_the_weakening_argument_lands_on_the_operator(self) -> None:
        """``T-mitigation``: it must attach to the INFERENCE (the operator), not
        float as a new isolated point."""
        out = dispatch_connections(MITIGATION_BATCH)
        mit = [o for o in out["operators"] if o["op_type"] == "MITIGATES"]
        assert len(mit) == 1, out["operators"]
        assert mit[0]["target_edge"] == {"src": "slow onboarding causes churn",
                                         "dst": "churn is the top risk",
                                         "op_type": "IMPL"}

    def test_the_strength_is_one_of_the_declared_values(self) -> None:
        out = dispatch_connections(MITIGATION_BATCH)
        mit = next(o for o in out["operators"] if o["op_type"] == "MITIGATES")
        assert mit["strength"] in (0.1, 0.3, 0.5)
        # This argument narrows the EVIDENCE (a quarter, a cohort) …
        assert mit["strength"] == 0.3

    def test_an_attack_on_the_inference_weighs_more(self) -> None:
        """The band is a declared rule, not a score: attacking the CONNECTION is
        `undercutting` (0.5), attacking the evidence is 0.3."""
        batch = {**MITIGATION_BATCH,
                 "points": [MITIGATION_BATCH["points"][0],
                            {"content": "The causal link between slow onboarding "
                                        "and churn is weaker than it sounds — "
                                        "the inference does not follow.",
                             "about_entities": ["onboarding", "churn"]}]}
        out = dispatch_connections(batch)
        mit = next(o for o in out["operators"] if o["op_type"] == "MITIGATES")
        assert mit["strength"] == 0.5

    def test_the_row_names_two_point_contents_and_nothing_else(self) -> None:
        """⛔ The MITIGATES row's ends are POINT CONTENT refs — what
        ``remap_operator_endpoint_refs`` remaps and what the writer resolves. An
        index or an invented field here is an unremappable ref the writer drops
        while the record claims the mitigation was found."""
        out = dispatch_connections(MITIGATION_BATCH)
        mit = next(o for o in out["operators"] if o["op_type"] == "MITIGATES")
        contents = {str(p["content"]) for p in MITIGATION_BATCH["points"]}
        assert mit["src"] in contents, mit
        assert mit["dst"] in contents, mit
        assert set(mit) == {"src", "dst", "op_type", "target_edge", "strength"}

    def test_two_statements_that_merely_differ_are_not_a_contradiction(self) -> None:
        """⛔ The measured false positive (``#14912`` review): two consistent
        statements about ONE subject, one of them containing a cue word, are not
        competing answers. ``T-alias``'s own two sentences are the fixture; a
        full run wrote a NAND here and a NAND moves EP."""
        batch = {
            "entities": [{"name": "Acme", "kind": "core:organization"}],
            "points": [
                {"content": "Acme is our launch customer. Acme asked for a "
                            "private deployment in their own region, and they "
                            "want the schema frozen for a year.",
                 "about_entities": ["Acme"]},
                {"content": "Acme Corp signed the renewal in March for the same "
                            "seat count. The contract is registered to Acme "
                            "Corp, not to the trading name.",
                 "about_entities": ["Acme"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert [o for o in out["operators"] if o["op_type"] == "NAND"] == []
        assert out["nand"][0]["verdict"] == "held"
        assert out["stats"]["nand"]["contradiction"] == 0

    def test_a_hedge_is_not_a_refutation(self) -> None:
        """⛔ ``rather`` and ``instead`` hedge MANNER or state a PREFERENCE; they do
        not reverse a claim. Under the localisation rule they still localised to
        *one answer with a cue* and wrote a NAND between two CONSISTENT statements
        — the ``already`` class (measured, ``#14912`` review). Both are excluded
        from :data:`NEGATION_CUES`; this pins that a hedged restatement is
        ``held`` and emits no operator. Each pair is the one that DISCRIMINATES:
        with the wide cue set it fired, with :data:`NEGATION_CUES` it does not
        (measured; a pair whose answers do not localise at all would pass this
        test under either set, which is why the fixtures are hedge-vs-plain)."""
        pairs = (("The latency budget is tight.",
                  "The latency budget is rather tight."),
                 ("We should ship the fix on Monday.",
                  "We should instead ship the fix on Monday."))
        for plain, other in pairs:
            batch = {
                "entities": [{"name": "latency budget",
                              "kind": "core:standard"}],
                "points": [
                    {"content": plain,
                     "about_entities": ["latency budget"]},
                    {"content": other,
                     "about_entities": ["latency budget"]},
                ],
                "events": [], "operators": [], "relations": [],
            }
            out = dispatch_connections(batch)
            assert [o for o in out["operators"] if o["op_type"] == "NAND"] == [], other
            assert out["nand"][0]["verdict"] == "held", other

    def test_a_nand_row_carries_only_the_mechanism_shape(self) -> None:
        out = dispatch_connections(MINIMAL_NAND_BATCH,
                                   escalate=stub_escalate("contradiction"))
        nand = next(o for o in out["operators"] if o["op_type"] == "NAND")
        assert set(nand) == {"src", "dst", "op_type"}, nand
        # …and the triage evidence is on the `nand` record, where it is read.
        assert out["nand"][0]["verdict"] == NLI_CONTRADICTION

    def test_an_attack_that_IS_the_bridges_own_end_is_not_a_mitigation(self) -> None:
        """The exclusion must compare in the OPERATOR'S ref space (point content).
        An earlier version compared the endpoint to an ENTITY NAME — two disjoint
        spaces — so it could only fire on an illegal capture, and a point that
        literally IS the bridge's premise was accepted as its mitigation."""
        premise = "slow onboarding no longer causes churn"
        batch = {
            "entities": [{"name": "onboarding", "kind": "core:workflow"}],
            "points": [{"content": premise, "about_entities": ["onboarding"]}],
            "events": [],
            "operators": [{"src": premise, "dst": "churn is the top risk",
                           "op_type": "IMPL"}],
            "relations": [],
        }
        out = dispatch_connections(batch)
        assert [o for o in out["operators"] if o["op_type"] == "MITIGATES"] == []

    def test_no_operator_means_no_mitigation(self) -> None:
        """A mitigation is a relation TO an edge. With no edge there is nothing
        to weaken, and a floating point is the defect the tier names."""
        batch = {**MITIGATION_BATCH, "operators": []}
        assert dispatch_connections(batch)["operators"] == []


# ── IMPL: an entailment CHECK, never a similarity threshold ──────────────


class TestImpl:
    def _batch(self) -> dict:
        return {
            "entities": [{"name": "pricing", "kind": "core:decision"}],
            "points": [
                {"content": "Enterprise pricing rises in Q3 because support "
                            "costs doubled.",
                 "about_entities": ["pricing"]},
                {"content": "Support costs doubled last quarter, which is why "
                            "enterprise pricing has to rise.",
                 "about_entities": ["pricing"]},
            ],
            "events": [], "operators": [], "relations": [],
        }

    def test_similarity_alone_does_not_write_a_support_edge(self) -> None:
        out = dispatch_connections(self._batch())
        assert out["operators"] == []
        held = [d for d in out["decisions"] if d["family"] == "impl"]
        assert held and held[0]["band"] == "held"

    def test_an_answered_entailment_check_writes_the_operator(self) -> None:
        decider = StubDecider({("impl:0->1", "any"): ["supports"]})
        out = dispatch_connections(self._batch(), decider=decider)
        assert [o["op_type"] for o in out["operators"]] == ["IMPL"]

    def test_a_restatement_is_skipped_rather_than_asked(self) -> None:
        batch = self._batch()
        batch["points"][1]["content"] = batch["points"][0]["content"]
        out = dispatch_connections(batch)
        assert out["operators"] == []
        assert out["stats"]["restatement"] >= 1


# ── the invariants that hold over ANY batch ──────────────────────────────


class TestTheInvariants:
    def test_no_emitted_predicate_is_outside_the_declared_set(self) -> None:
        """⛔ THE grep-proof, as an assertion: over every tier's batch, every
        predicate the dispatch emits is a declared relation or a mechanism word.
        There is no free-text predicate path because there is no path at all."""
        from tortoise.relation_guards import declared_relation_pairs

        declared = declared_relation_pairs() or {}
        mechanism = {"IMPL", "NAND", "MITIGATES"}
        for name in TIERS:
            out = dispatch_connections(_tier(name))
            for rel in out["relations"]:
                assert rel["predicate"] in declared, rel
            for op in out["operators"]:
                assert op["op_type"] in mechanism, op

    def test_every_decision_carries_a_band_and_a_rung(self) -> None:
        """``#14911``'s per-decision JEV reliability row needs to know WHICH rung
        answered, so a decision without one is a defect, not a default."""
        for name in TIERS:
            out = dispatch_connections(_tier(name))
            for decision in out["decisions"]:
                assert decision["band"] in {
                    "band", "band_reuse", "choice", "held"}, decision
                assert decision["rung"] in {
                    "band", "jev", "escalated", "held", "unasked"}, decision
                assert decision["evidence"], decision

    def test_the_report_covers_every_decision_type(self) -> None:
        out = dispatch_connections(_tier("T-easy"))
        assert set(out["stats"]["bands"]) == set(DECISION_TYPES)

    def test_the_batch_is_never_lost_to_a_dispatch_failure(self) -> None:
        """A dispatch that raises contributes NO connection and a warning — it
        never loses the capture, and the failure is named."""
        out = dispatch_connections(_tier("T-easy") | {"entities": "not-a-list"})
        assert out["stats"]["entities"] == 0
        assert out["relations"] == []

    def test_the_plan_is_deterministic(self) -> None:
        first = dispatch_connections(_tier("T-portfolio-reuse"))
        second = dispatch_connections(_tier("T-portfolio-reuse"))
        assert first["relations"] == second["relations"]
        assert first["decisions"] == second["decisions"]

    def test_the_nand_family_is_reported_even_when_it_abstains(self) -> None:
        out = dispatch_connections(_tier("T-easy"))
        assert FAMILY_NAND in out["stats"]["bands"]
        assert out["stats"]["nand"]["pairs"] == 0


class TestTheClosedChoiceReuse:
    """Stage 3 must CONSUME stage 1's ladder, not re-implement it."""

    def test_closed_choice_is_the_stage_one_rung(self) -> None:
        decider = StubDecider({("x", "any"): ["b"]})
        answer, stats = closed_choice("x", "text", ["a", "b"], decider)
        assert answer == "b"
        assert stats["rounds"] == 3      # CHOICE_ROUNDS, asked again each round
        assert stats["agreed"] == "b"

    def test_a_disagreeing_decider_is_not_averaged(self) -> None:
        """Three rounds over THREE options with three different answers: no
        agreement, so no decision — the ladder escalates instead of taking the
        plurality. (Over two options and three rounds the pigeonhole guarantees a
        2-of-3, so this arm needs three offers to be testable at all.)"""
        answers = iter(["a", "b", "c"])

        def decider(items: list[tuple[str, str, Any]]
                    ) -> tuple[dict[str, str], dict]:
            return {items[0][0]: next(answers)}, {}

        answer, stats = closed_choice("x", "text", ["a", "b", "c"], decider)
        assert answer is None
        assert stats["votes"] == {"a": 1, "b": 1, "c": 1}


class TestCoMentionIsNotContainment:
    """`#14910` 2026-12-14 — a sole candidate is not evidence on its own.

    Measured: "Harbor and Quickstart were both mentioned" produced an
    unsupported `Harbor contains Quickstart` from connection selection (cited
    as 0 shared items), and the extractor's reversed `Quickstart hasPart
    Harbor` survived beside it. Two safeguards, pinned here: the band needs
    document-context evidence, and containment statements are oriented by the
    pack's declaration so one fact becomes one edge (Graphiti's ingest spec
    treats opposite-direction edges with the same fact as duplicates).
    """

    def test_co_mention_without_a_containment_statement_does_not_bind(self) -> None:
        entities = [
            {"name": "Harbor", "kind": "product-strategy:product"},
            {"name": "Quickstart", "kind": "product-strategy:feature"},
        ]

        def _batch(part_text: str) -> dict:
            return {
                "entities": entities,
                "points": [
                    {"content": "Harbor is the catalog product.",
                     "about_entities": ["Harbor"]},
                    {"content": part_text,
                     "about_entities": ["Quickstart"]},
                ],
                "events": [], "operators": [], "relations": [],
            }

        # A bare co-mention, ordinary prose whose containment-sounding words do
        # NOT anchor to the candidate container, a demonstrative ("this
        # roadmap"), and the INVERSE statement all hold with the truthful
        # no-evidence reason.
        for part_text in (
            "Quickstart was also mentioned.",
            "Quickstart includes search and export.",
            "Quickstart is a key part of the roadmap.",
            "Quickstart belongs to everyone.",
            "Quickstart is a key part of this roadmap.",
            "Quickstart belongs to this team.",
            "Quickstart belongs to them.",
            "Quickstart contains Harbor.",
            "Quickstart includes Harbor.",
            "Quickstart includes search and export, unlike Harbor.",
            "Quickstart plays a part, and Harbor is the product.",
            "Harbor belongs to it.",
            "Harbor is inside it.",
            # Negation / conditional / interrogative / hedge clauses assert nothing.
            "Harbor does not contain Quickstart.",
            "Quickstart is not part of Harbor.",
            "Harbor does not include Quickstart.",
            "Quickstart does not belong to Harbor.",
            "Quickstart is not inside Harbor.",
            "Harbor no longer contains Quickstart.",
            "Does Harbor contain Quickstart?",
            "If Harbor contains Quickstart, then it is a product.",
            "Harbor may or may not contain Quickstart.",
            "Harbor fails to contain Quickstart.",
            "Harbor is unable to contain Quickstart.",
            "Harbor refuses to include Quickstart.",
            "Harbor is likely to contain Quickstart.",
            "Harbor can contain Quickstart.",
            "Harbor seems to contain Quickstart.",
            "Harbor includes nothing like Quickstart.",
            # Active past tense in the inverse direction, and anchors that cross
            # a comma / coordinating-clause boundary.
            "Quickstart contained Harbor.",
            "Harbor contains features, and Quickstart is separate.",
            "Harbor contains search, while Quickstart is separate.",
            "Harbor contains features, but Quickstart is separate.",
            "Quickstart is part of it, and Harbor is a product.",
            # Leading conditional / subordinate clauses and hedges assert nothing.
            "When Harbor contains Quickstart, users benefit.",
            "Whenever Harbor contains Quickstart, users benefit.",
            "Provided Harbor contains Quickstart, the plan ships.",
            "Assuming Harbor contains Quickstart, the plan ships.",
            "As long as Harbor contains Quickstart, the plan ships.",
            "While Harbor contains Quickstart, users benefit.",
            "Harbor rarely contains Quickstart.",
            "Harbor supposedly contains Quickstart.",
            "Harbor is expected to contain Quickstart.",
            "Harbor is believed to contain Quickstart.",
            "Once Harbor contains Quickstart, users benefit.",
            "Harbor contains Quickstart, reportedly.",
            # Exclusion and comparator constructions.
            "Harbor contains everything but Quickstart.",
            "Harbor includes all features but Quickstart.",
            "Acme, like Harbor, contains Quickstart.",
            "Acme, similar to Harbor, contains Quickstart.",
            # Comma-less coordinating clauses / dash, and further hedges.
            "Harbor contains features and Quickstart is separate.",
            "Harbor contains features yet Quickstart is separate.",
            "Harbor contains features however Quickstart is separate.",
            "Harbor contains features — Quickstart is separate.",
            "Harbor is alleged to contain Quickstart.",
            "Harbor must contain Quickstart.",
            "Harbor claims to contain Quickstart.",
            "Harbor hardly contains Quickstart.",
            "Harbor barely contains Quickstart.",
            "Quickstart is nowhere inside Harbor.",
            # Relative-clause subjects and other leading contrast phrases.
            "Harbor is a product whose competitors include Quickstart.",
            "Harbor is part of Acme, which contains Quickstart.",
            "Harbor is a feature of Acme that includes Quickstart.",
            "In contrast to Harbor, Acme contains Quickstart.",
            "Compared with Harbor, Acme contains Quickstart.",
            "As opposed to Harbor, Acme includes Quickstart.",
            "Different from Harbor, Acme contains Quickstart.",
            # Ordinary-verb coordinate clauses, leading adjunct PPs, possessive
            # peer heads, and participial modifiers.
            "Harbor contains features and Quickstart provides export.",
            "Harbor contains features, and Quickstart provides export.",
            "Harbor contains search, and Quickstart handles export.",
            "In addition to Harbor, Acme contains Quickstart.",
            "Besides Harbor, Acme contains Quickstart.",
            "Building on Harbor, Acme contains Quickstart.",
            "With Harbor as a baseline, Acme contains Quickstart.",
            "For teams using Harbor, Acme includes Quickstart.",
            "Harbor's competitors include Quickstart.",
            "Harbor's rivals include Quickstart.",
            "Quickstart belongs to Harbor's team.",
            "Quickstart is inside Harbor's roadmap.",
            "Harbor contains a feature powering Quickstart.",
            "Harbor includes a tool replacing Quickstart.",
            # Inverse possessive backrefs, past-participle reduced relatives,
            # and part-side possessive peer heads.
            "Quickstart competes with Harbor as part of its strategy.",
            "Quickstart depends on Harbor as part of its architecture.",
            "The Quickstart team owns Harbor as part of its roadmap.",
            "Quickstart includes Harbor as part of its suite.",
            "Harbor contains a tool used by Quickstart.",
            "Harbor includes a module owned by Quickstart.",
            "Harbor contains a component powered by Quickstart.",
            "Harbor includes a report written by Quickstart.",
            "Harbor includes Quickstart's competitors.",
            "Harbor includes Quickstart's rivals.",
            # Fronted conditional clause, agent-phrase container.
            "If the plan ships, Harbor contains Quickstart.",
            "Quickstart is included by users of Harbor.",
            # Container inside a modifying NP / another subject's relative clause.
            "The alternative to Harbor contains Quickstart.",
            "The teams using Harbor include Quickstart.",
            "The platform behind Harbor includes Quickstart.",
            "Harbor documentation states the platform includes Quickstart.",
            "Harbor says the platform includes Quickstart.",
            "Harbor is a feature of the platform that includes Quickstart.",
            "Harbor competes with the platform that includes Quickstart.",
            "Harbor connects to the service that contains Quickstart.",
            # Part mentioned in a different NP inside the container noun phrase.
            "Quickstart support is available inside Harbor.",
            "Quickstart documentation is hosted inside Harbor.",
            "Quickstart provides search inside Harbor.",
            "Quickstart ships a UI inside Harbor.",
            "The Quickstart team works inside Harbor.",
            "Harbor contains features, with Quickstart as a separate product.",
            "Harbor contains search, with Quickstart separate.",
            # Contrast on the after-side of a verb cue: Quickstart is NOT included.
            "Harbor includes search and export, unlike Quickstart.",
            "Harbor contains many features, unlike Quickstart.",
            "Harbor contains many features instead of Quickstart.",
            # Long-distance negation (whole-clause lookback) and pre-container
            # contrast / co-subject anaphor.
            "Harbor does not in any conceivable way ever contain Quickstart.",
            "Quickstart does not in any conceivable way ever belong to Harbor.",
            "Harbor and Quickstart include it.",
            "Harbor, like Quickstart, includes it.",
            "Unlike Harbor, Acme contains Quickstart.",
            "Unlike the legacy Harbor, Acme contains Quickstart.",
            "Unlike both Harbor and Acme, Foo contains Quickstart.",
            # Post-cue negation / trailing conditional, and the own-item bypass.
            "The item inside Harbor is not Quickstart.",
            "Inside Harbor is not Quickstart.",
            "The feature contained in Harbor is not Quickstart.",
            "Harbor contains Quickstart if the plan ships.",
            "Harbor contains Quickstart whenever the plan ships.",
            "Harbor contains Quickstart when configured.",
            "Harbor contains Quickstart as long as the plan ships.",
            "The roadmap is inside Harbor.",
            # Prepositional object must be the cue's immediate noun phrase, not a
            # container inside a downstream relative clause, and the anaphor
            # branch still needs the part named in the sentence.
            "Quickstart is part of the product suite that includes Harbor.",
            "Quickstart belongs to the suite that contains Harbor.",
            "Quickstart is new and within the team we use Harbor.",
            "The admin can find settings inside it.",
            # A long contrast phrase before the container still excludes it.
            "Unlike the older enterprise products in our portfolio like Harbor, "
            "Acme contains Quickstart.",
            # Possessive `has`/`have` must not accept auxiliary/perfect, role/
            # comparison, negated or non-subject prose.
            "Harbor has been mentioned with Quickstart.",
            "Harbor has Quickstart as a customer.",
            "Harbor has Quickstart as a client.",
            "Quickstart has search and export.",
            "Harbor has no Quickstart.",
            "If Harbor has Quickstart.",
            "When Harbor has Quickstart.",
            "Unless Harbor has Quickstart.",
            "Harbor may have Quickstart.",
            "Harbor could have Quickstart.",
            "Harbor should have Quickstart.",
            "Harbor has Quickstart, a customer.",
            "Harbor has Quickstart being used as a customer.",
            "Harbor has the Quickstart problem.",
            "Harbor has Quickstart, which is a customer.",
            "Harbor has Quickstart which is a customer.",
            "Harbor has Quickstart, which is a client of Acme.",
        ):
            out = dispatch_connections(_batch(part_text))
            assert out["relations"] == [], (part_text, out["relations"])
            part_of = [d for d in out["decisions"]
                       if d["family"] == "part_of"]
            assert part_of and {d["band"] for d in part_of} == {"held"}, part_of
            assert "no document-context evidence" in part_of[0]["evidence"], part_of

        # The contrast: clean, direct, correctly-directed containment
        # statements bind deterministically (0 shared items), while
        # clause-heavy/possessive/contrastive forms hold offline and route
        # to the 2-stage chooser instead of relying on English word lists.
        for part_text in (
            "The newest capability inside it is Quickstart.",
            "Quickstart is part of Harbor.",
            "Harbor contains Quickstart.",
            "Quickstart is contained in Harbor.",
            "Quickstart is included in Harbor.",
            "Harbor has Quickstart as a feature.",
            "Within Harbor, Quickstart is included.",
            "Harbor 2.0 contains Quickstart.",
            "Harbor contains Quickstart, which lowers weight when unused.",
            "Harbor ships Quickstart as part of its offering.",
        ):
            found = dispatch_connections(_batch(part_text))
            assert _edges(found) == {("Harbor", "Quickstart")}, (
                part_text, found["relations"])
        for part_text in (
            "Harbor contained Quickstart.",
            "Harbor, which contains Quickstart, ships today.",
            "Harbor's features include Quickstart.",
            "Harbor contains Quickstart, not Acme.",
        ):
            offline = dispatch_connections(_batch(part_text))
            assert _edges(offline) == set(), (part_text, offline["relations"])
            part_of_off = [d for d in offline["decisions"]
                           if d["family"] == "part_of"]
            assert part_of_off and {d["band"] for d in part_of_off} == {"held"}, (
                part_text, part_of_off)
            seen: list[str] = []

            def spy(iid: str, prompt: str, _offered: Any, _seen: list[str] = seen) -> str:
                _seen.append(prompt)
                return NONE

            routed = dispatch_connections(_batch(part_text), escalate=spy)
            assert _edges(routed) == set() and seen, (part_text, routed["decisions"])
        part_of = [d for d in dispatch_connections(_batch(
            "The newest capability inside it is Quickstart."))["decisions"]
            if d["family"] == "part_of"]
        assert "containment cue 'inside'" in part_of[0]["evidence"], part_of

        # A containment statement on a CONTAINER-only item still counts: the
        # document states it even though the part's own item does not.
        container_only = dispatch_connections({
            "entities": entities,
            "points": [
                {"content": "Harbor contains Quickstart.",
                 "about_entities": ["Harbor"]},
                {"content": "Quickstart is a feature.",
                 "about_entities": ["Quickstart"]},
            ],
            "events": [], "operators": [], "relations": [],
        })
        assert _edges(container_only) == {("Harbor", "Quickstart")}, (
            container_only["relations"])

        # A clear IMPLIED statement through the guarded possessive (`has` +
        # direct object) still binds the declared container.
        login_batch = {
            "entities": [
                {"name": "Product Y", "kind": "product-strategy:product"},
                {"name": "login", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Product Y is the product.",
                 "about_entities": ["Product Y"]},
                {"content": "Product Y has a login feature.",
                 "about_entities": ["login"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(login_batch)) == {
            ("Product Y", "login")}, login_batch

        # The single candidate still reaches the closed choice over
        # `[candidate, none]` — answered NONE holds truthfully, answered
        # candidate binds through the choice rung, not the band.
        held_none = dispatch_connections(
            _batch("Quickstart was also mentioned."),
            decider=StubDecider({("part_of:Quickstart", "any"): [NONE]}))
        assert held_none["relations"] == [], held_none["relations"]
        held_dec = next(d for d in held_none["decisions"]
                        if d["family"] == "part_of")
        assert held_dec["band"] == "held", held_dec
        assert held_dec["evidence"] == "the closed choice returned none", held_dec
        answered = dispatch_connections(
            _batch("Quickstart was also mentioned."),
            decider=StubDecider({("part_of:Quickstart", "any"): ["Harbor"]}))
        assert _edges(answered) == {("Harbor", "Quickstart")}, answered["relations"]
        answered_dec = next(d for d in answered["decisions"]
                            if d["family"] == "part_of")
        assert answered_dec["band"] == "choice", answered_dec

        # The ontology's own predicate spellings tokenise to `partof` / `haspart`
        # (not `part` / `hasp`), and each is ANCHORED containment evidence in its
        # own direction — a verb (container BEFORE the cue) or a `part of`
        # phrase (container AFTER it) that NAMES the candidate container. The
        # same cues with no anchored container ("the offering") assert nothing.
        for part_text in (
            "Quickstart is partof Harbor.",
            "Harbor haspart Quickstart.",
        ):
            spelled = dispatch_connections(_batch(part_text))
            assert _edges(spelled) == {("Harbor", "Quickstart")}, (
                part_text, spelled["relations"])
        for cue_word in ("partof", "haspart"):
            unanchored = dispatch_connections(
                _batch(f"Quickstart is {cue_word} the offering."))
            assert unanchored["relations"] == [], (
                cue_word, unanchored["relations"])

    def test_reversed_containment_spellings_collapse_to_one_edge(self) -> None:
        from types import SimpleNamespace

        from tortoise.connection_dispatch import (
            PART_FIRST,
            containment_declarations,
        )
        from tortoise.relation_write import (
            _containment_kind_eq,
            _containment_orientation,
            plan_relation_edges,
        )

        # A bare spelling matches a namespaced one, but two different
        # namespaces are different kinds (a real core:Product capture must not
        # be re-predicated as the pack's product).
        assert _containment_kind_eq("product", "product-strategy:product")
        assert not _containment_kind_eq("core:Product", "product:product")

        idx = {
            "Harbor": [("id-h", "product-strategy:product")],
            "Quickstart": [("id-q", "product-strategy:feature")],
            "Sprint 14": [("id-s", "pm:sprint")],
            "Sprint 15": [("id-s15", "pm:sprint")],
            "card": [("id-c", "pm:card")],
        }
        # The extractor's reversed spelling beside the dispatch's declared one —
        # in BOTH input orders, the planned edge is the declared container first.
        for rels in (
            [{"src": "Quickstart", "dst": "Harbor", "predicate": "hasPart"},
             {"src": "Harbor", "dst": "Quickstart", "predicate": "contains"}],
            [{"src": "Harbor", "dst": "Quickstart", "predicate": "contains"},
             {"src": "Quickstart", "dst": "Harbor", "predicate": "hasPart"}],
        ):
            edges, drops = plan_relation_edges(rels, idx)
            assert not drops, [d.reason for d in drops]
            assert [(e.src_id, e.dst_id) for e in edges] == [("id-h", "id-q")], edges
            assert edges[0].predicate == "hasPart", edges[0]
        reversed_edge, drops = plan_relation_edges(
            [{"src": "Quickstart", "dst": "Harbor", "predicate": "hasPart"}],
            idx)
        assert not drops, drops
        orientation = reversed_edge[0].orientation
        assert orientation is not None, reversed_edge[0]
        # #17016: `product-strategy:product -> product-strategy:feature` is now
        # a declared `hasPart` pair, so `_declared_orientation` matches first.
        assert orientation["evidence"] == "declared-pair", orientation
        assert reversed_edge[0].stated_predicate == "hasPart", reversed_edge[0]
        # Undeclared containment reversal (`pm:card -> pm:sprint` with `hasPart`)
        # still hits `_containment_orientation` (`declared-containment-reversed`).
        fallback_rev, fallback_drops = plan_relation_edges(
            [{"src": "card", "dst": "Sprint 14", "predicate": "hasPart"}], idx)
        assert not fallback_drops, fallback_drops
        assert fallback_rev[0].orientation is not None, fallback_rev[0]
        assert fallback_rev[0].orientation["evidence"] == "declared-containment-reversed", (
            fallback_rev[0].orientation)
        assert fallback_rev[0].label == "partOfSprint", fallback_rev[0]
        # The relations-only containment declaration (pm:sprint ⊃ pm:card) is
        # re-predicated to its declared spelling too, not left as `contains`.
        for rels in (
            [{"src": "card", "dst": "Sprint 14", "predicate": "contains"},
             {"src": "Sprint 14", "dst": "card", "predicate": "partOfSprint"}],
            [{"src": "Sprint 14", "dst": "card", "predicate": "partOfSprint"},
             {"src": "card", "dst": "Sprint 14", "predicate": "contains"}],
        ):
            edges, drops = plan_relation_edges(rels, idx)
            assert not drops, [d.reason for d in drops]
            assert [(e.src_id, e.dst_id) for e in edges] == [("id-s", "id-c")], edges
            assert edges[0].label == "partOfSprint", edges[0]
            assert "partOfSprint" not in edges[0].folded, edges[0].folded

        # Predicate-only re-predication keeps the statement's order (no
        # orientation payload) AND the declared relation is what the
        # single-valued cardinality guard keys on: a second `partOfSprint`
        # spelling for another sprint is the same one-to-many slot.
        pred_only, drops = plan_relation_edges(
            [{"src": "Sprint 14", "dst": "card", "predicate": "hasPart"}], idx)
        assert not drops, drops
        assert pred_only[0].orientation is None, pred_only[0]
        assert pred_only[0].label == "partOfSprint", pred_only[0]
        both, drops = plan_relation_edges(
            [{"src": "Sprint 14", "dst": "card", "predicate": "hasPart"},
             {"src": "Sprint 15", "dst": "card", "predicate": "partOfSprint"}],
            idx)
        assert len(both) == 1, both
        assert drops and "partOfSprint" in drops[0].reason and "DISAGREEMENT" in drops[0].reason, drops

        # The same two statements in EITHER order are one containment fact —
        # neither order records a fold for the other spelling.
        for rels in (
            [{"src": "card", "dst": "Sprint 14", "predicate": "contains"},
             {"src": "Sprint 14", "dst": "card", "predicate": "partOfSprint"}],
            [{"src": "Sprint 14", "dst": "card", "predicate": "partOfSprint"},
             {"src": "card", "dst": "Sprint 14", "predicate": "contains"}],
        ):
            edges, drops = plan_relation_edges(rels, idx)
            assert len(edges) == 1 and not drops, (rels, edges, drops)
            assert edges[0].folded == (), (rels, edges[0].folded)

        # The shipped product/feature pair declares containment twice (a
        # relations row `contains` + a hierarchy row `hasPart`): the two
        # spellings are ONE containment fact in EITHER order too.
        for rels in (
            [{"src": "Quickstart", "dst": "Harbor", "predicate": "hasPart"},
             {"src": "Harbor", "dst": "Quickstart", "predicate": "contains"}],
            [{"src": "Harbor", "dst": "Quickstart", "predicate": "contains"},
             {"src": "Quickstart", "dst": "Harbor", "predicate": "hasPart"}],
        ):
            edges, drops = plan_relation_edges(rels, idx)
            assert len(edges) == 1 and not drops, (rels, edges, drops)
            assert edges[0].folded == (), (rels, edges[0].folded)

        # Under #17088 (1c443bb05d), two UNDECLARED containment spellings over
        # unconstrained kinds emit separate operator rows (predicate='coherence')
        # carrying distinct labels rather than folding one onto the other.
        undeclared_idx = {
            "Alpha": [("id-a", "custom:alpha")],
            "Beta": [("id-b", "custom:beta")],
        }
        for rels in (
            [{"src": "Alpha", "dst": "Beta", "predicate": "contains"},
             {"src": "Alpha", "dst": "Beta", "predicate": "decomposesInto"}],
            [{"src": "Alpha", "dst": "Beta", "predicate": "decomposesInto"},
             {"src": "Alpha", "dst": "Beta", "predicate": "contains"}],
        ):
            edges, drops = plan_relation_edges(rels, undeclared_idx)
            assert len(edges) == 2 and not drops, (rels, edges, drops)
            assert {e.write_path for e in edges} == {"operator"}, edges
            assert {e.predicate for e in edges} == {"coherence"}, edges
            assert {e.label for e in edges} == {"contains", "decomposesInto"}, edges
            assert all(e.folded == () for e in edges), edges

        # A `part_first` hierarchy row keeps its written (part, container) order
        # in the declaration table itself — not swapped to container-first.
        rows = containment_declarations({}, hierarchy=[SimpleNamespace(
            from_kind="venture:program", to_kind="venture:investment",
            predicate="partOf", pack="test", path="Program -> Investment")])
        assert len(rows) == 1, rows
        assert (rows[0].container_kind, rows[0].part_kind) == (
            "venture:investment", "venture:program"), rows[0]
        assert rows[0].written_as == PART_FIRST, rows[0]

        # The registry seam scopes the relations leg too, not only hierarchy.
        class _Reg:
            def list_relations(self):
                return [{"predicate": "contains", "fromKind": "test:box",
                         "toKind": "test:thing", "mechanism": "IMPL"}]

        scoped = containment_declarations(registry=_Reg(), hierarchy=[])
        assert any(r.container_kind == "test:box" and r.part_kind == "test:thing"
                   for r in scoped), scoped

        # The registry seam reaches the MEANING-keyed orientation leg too: a
        # custom catalog's `realises` pair orients a reversed statement inside
        # `plan_relation_edges(..., registry=...)`.
        class _RegMeaning:
            def list_relations(self):
                # Declared under ANOTHER predicate spelling, so the ONLY way
                # `realises` learns the pair is the meaning-keyed read.
                return [{"predicate": "implements", "semantics": "realises",
                         "fromKind": "test:feature",
                         "toKind": "test:capability",
                         "mechanism": "IMPL"}]

        custom_idx = {
            "Cap": [("id-c", "test:capability")],
            "Feat": [("id-f", "test:feature")],
        }
        oriented, drops = plan_relation_edges(
            [{"src": "Cap", "dst": "Feat", "predicate": "realises"}],
            custom_idx, registry=_RegMeaning(), declared=())
        assert not drops, drops
        assert [(e.src_id, e.dst_id) for e in oriented] == [("id-f", "id-c")], oriented
        assert oriented[0].orientation is not None, oriented[0]

        # A `part_first` declaration's AX `declaredFor` carries the pack's own
        # written order (part, container) — not re-ordered container-first.
        decl = SimpleNamespace(
            container_kind="venture:investment", part_kind="venture:program",
            predicate="partOf", written_as=PART_FIRST, source="test")
        payload, written_predicate = _containment_orientation(
            "hasPart", "venture:investment", "venture:program", [decl])
        assert written_predicate == "partOf", written_predicate
        assert payload is not None, payload
        assert payload["declaredFor"] == [
            {"fromKind": "venture:program", "toKind": "venture:investment"},
        ], payload

    def test_repredicated_containment_keeps_the_declared_cardinality_guard(self) -> None:
        """The direct arm's declared-relation lookup reads the RE-PREDICATED
        verb, not the caller's old spelling: a second sprint for one card
        (`partOfSprint` is one_to_many on the card end) must still be refused."""
        from tortoise.relation_write import plan_relation_edges

        idx = {
            "Sprint 14": [("id-s14", "pm:sprint")],
            "Sprint 15": [("id-s15", "pm:sprint")],
            "card": [("id-c", "pm:card")],
        }
        edges, drops = plan_relation_edges([
            {"src": "card", "dst": "Sprint 14", "predicate": "contains"},
            {"src": "card", "dst": "Sprint 15", "predicate": "contains"},
        ], idx)
        assert len(edges) == 1, edges
        assert len(drops) == 1, drops
        assert "partOfSprint" in drops[0].reason and "one_to_many" in drops[0].reason, (
            drops[0].reason)

    def test_containment_proposal_grounding_requires_text_evidence(self) -> None:
        """`#14910` Comment 25: a compatible kind pair is not containment evidence.

        `containment_proposal_grounding` reuses the anchored `_states_containment`
        check for CONTAINMENT-class proposals only, across every declared row
        (not a hard-coded product/feature list), and leaves non-containment and
        non-`hasPart`-semantics relations untouched.
        """

        def _text(text: str) -> dict:
            return {"points": [{"content": text, "about_entities": []}],
                    "events": []}

        # Mention-only, in BOTH proposed directions, is refused for the declared
        # Harbor ⊃ Quickstart orientation and names the refusal truthfully.
        for src, dst in (("Quickstart", "Harbor"), ("Harbor", "Quickstart")):
            res = containment_proposal_grounding(
                _text("Harbor and Quickstart were both mentioned."),
                src=src, dst=dst, predicate="hasPart",
                src_kind="product-strategy:feature"
                if src == "Quickstart" else "product-strategy:product",
                dst_kind="product-strategy:product"
                if dst == "Harbor" else "product-strategy:feature")
            assert res["applicable"] is True, res
            assert res["grounded"] is False, res
            assert res["container"] == "Harbor", res
            assert res["part"] == "Quickstart", res
            assert "Harbor" in res["reason"] and "Quickstart" in res["reason"], res
            assert "not containment evidence" in res["reason"], res

        # Explicit / clearly-implied positives pass in either proposed order.
        for sentence in (
            "Harbor contains Quickstart.",
            "Quickstart is part of Harbor.",
            "Harbor ships Quickstart as part of its offering.",
            "Harbor has Quickstart as a feature.",
            "The newest capability inside Harbor is Quickstart.",
        ):
            for src, dst in (("Harbor", "Quickstart"),
                             ("Quickstart", "Harbor")):
                res = containment_proposal_grounding(
                    _text(sentence), src=src, dst=dst, predicate="hasPart",
                    src_kind="product-strategy:product"
                    if src == "Harbor" else "product-strategy:feature",
                    dst_kind="product-strategy:feature"
                    if dst == "Quickstart" else "product-strategy:product")
                assert res["applicable"] is True, (sentence, src, res)
                assert res["grounded"] is True, (sentence, src, res)
                assert res["container"] == "Harbor", (sentence, res)
                assert res["part"] == "Quickstart", (sentence, res)

        possessive = containment_proposal_grounding(
            _text("Product Y has a login feature."),
            src="Product Y", dst="login", predicate="hasPart",
            src_kind="core:Product", dst_kind="product-strategy:feature")
        assert possessive["applicable"] is True, possessive
        assert possessive["grounded"] is True, possessive
        assert possessive["container"] == "Product Y", possessive
        assert possessive["part"] == "login", possessive
        # Two namespaced kinds are NOT the same kind to the writer
        # (`relation_write._containment_kind_eq`): a reversed proposal over
        # `core:Product` cannot be re-oriented downstream, so the gate must not
        # claim it is grounded in the reversed direction.
        cross_ns_reversed = containment_proposal_grounding(
            _text("Product Y has a login feature."),
            src="login", dst="Product Y", predicate="hasPart",
            src_kind="product-strategy:feature", dst_kind="core:Product")
        assert cross_ns_reversed["applicable"] is True, cross_ns_reversed
        assert cross_ns_reversed["grounded"] is False, cross_ns_reversed
        cross_ns_forward = containment_proposal_grounding(
            _text("Product Y has a login feature."),
            src="Product Y", dst="login", predicate="hasPart",
            src_kind="core:Product", dst_kind="product-strategy:feature")
        assert cross_ns_forward["grounded"] is True, cross_ns_forward

        # Negated / contrastive / inverse prose stays held even for a matching
        # or flipped proposal.
        for sentence in (
            "Harbor does not contain Quickstart.",
            "Quickstart is not part of Harbor.",
            "Harbor includes search and export, unlike Quickstart.",
            "If Harbor contains Quickstart, then it is a product.",
            "Quickstart includes search and export.",
            "Quickstart contains Harbor.",
            "Quickstart includes Harbor.",
            "Harbor has been mentioned with Quickstart.",
            "Harbor has Quickstart as a customer.",
            "Harbor has no Quickstart.",
            "If Harbor has Quickstart.",
            "When Harbor has Quickstart.",
            "Unless Harbor has Quickstart.",
            "Harbor may have Quickstart.",
            "Harbor could have Quickstart.",
            "Harbor should have Quickstart.",
            "Harbor has Quickstart, a customer.",
            "Harbor has Quickstart being used as a customer.",
            "Harbor has the Quickstart problem.",
            "Harbor has Quickstart, which is a customer.",
            "Harbor has Quickstart which is a customer.",
            "Harbor has Quickstart, which is a client of Acme.",
            # An unresolved anaphor names no container (the gate surface has
            # no entity annotations, so `it` cannot be the proposed container).
            "Quickstart is part of it.",
            "Quickstart is contained in it.",
            "Quickstart belongs to it.",
            "The newest capability inside it is Quickstart.",
        ):
            for src, dst, s_kind, d_kind in (
                ("Quickstart", "Harbor", "product-strategy:feature",
                 "product-strategy:product"),
                ("Harbor", "Quickstart", "product-strategy:product",
                 "product-strategy:feature"),
            ):
                res = containment_proposal_grounding(
                    _text(sentence), src=src, dst=dst, predicate="hasPart",
                    src_kind=s_kind, dst_kind=d_kind)
                assert res["applicable"] is True, (sentence, res)
                assert res["grounded"] is False, (sentence, res)
                assert res["container"] == "Harbor", (sentence, res)
                assert res["part"] == "Quickstart", (sentence, res)

        # `hasPart` with a non-containment semantics is untouched, as are
        # non-containment predicates.
        access = containment_proposal_grounding(
            _text("Harbor contains Quickstart."),
            src="Harbor", dst="Quickstart", predicate="hasPart",
            src_kind="product-strategy:product",
            dst_kind="product-strategy:feature", semantics="access")
        assert access["applicable"] is False, access
        # A VALID non-`hasPart` semantics gloss does not exempt a containment
        # predicate: the structural writer still lands the edge, so an
        # ungrounded proposal must be refused (and a grounded one kept).
        # Under #17016, `product-strategy:product -> product-strategy:feature`
        # is a declared `hasPart` pair, so `_declared_orientation` re-orients
        # reversed proposals unconditionally; for `pm:card -> pm:sprint` (not
        # declared under `hasPart`), `_containment_orientation` is skipped when
        # semantics != `hasPart`, so the stated direction is judged.
        for valid_sem in ("related", "dependsOn", "supports"):
            ungrounded = containment_proposal_grounding(
                _text("Harbor and Quickstart were both mentioned."),
                src="Quickstart", dst="Harbor", predicate="hasPart",
                src_kind="product-strategy:feature",
                dst_kind="product-strategy:product", semantics=valid_sem)
            assert ungrounded["applicable"] is True, (valid_sem, ungrounded)
            assert ungrounded["grounded"] is False, (valid_sem, ungrounded)
            assert ungrounded["container"] == "Harbor", (
                valid_sem, ungrounded)
            assert ungrounded["part"] == "Quickstart", (valid_sem, ungrounded)
            flipped = containment_proposal_grounding(
                _text("Quickstart contains Harbor."),
                src="Quickstart", dst="Harbor", predicate="hasPart",
                src_kind="product-strategy:feature",
                dst_kind="product-strategy:product", semantics=valid_sem)
            assert flipped["applicable"] is True, (valid_sem, flipped)
            assert flipped["grounded"] is False, (valid_sem, flipped)
            grounded = containment_proposal_grounding(
                _text("Harbor contains Quickstart."),
                src="Quickstart", dst="Harbor", predicate="hasPart",
                src_kind="product-strategy:feature",
                dst_kind="product-strategy:product", semantics=valid_sem)
            assert grounded["applicable"] is True, (valid_sem, grounded)
            assert grounded["grounded"] is True, (valid_sem, grounded)
            assert grounded["container"] == "Harbor", (
                valid_sem, grounded)
            assert grounded["part"] == "Quickstart", (valid_sem, grounded)
        undecl_ungrounded = containment_proposal_grounding(
            _text("Sprint 14 and card were both mentioned."),
            src="card", dst="Sprint 14", predicate="hasPart",
            src_kind="pm:card", dst_kind="pm:sprint", semantics="related")
        assert undecl_ungrounded["applicable"] is True, undecl_ungrounded
        assert undecl_ungrounded["grounded"] is False, undecl_ungrounded
        assert undecl_ungrounded["container"] == "card", undecl_ungrounded
        assert undecl_ungrounded["part"] == "Sprint 14", undecl_ungrounded
        # The `#15642` exemption is scoped to `hasPart` + `semantics: access`;
        # another containment predicate keeps its containment meaning.
        contains_access = containment_proposal_grounding(
            _text("Harbor and Quickstart were both mentioned."),
            src="Harbor", dst="Quickstart", predicate="contains",
            src_kind="product-strategy:product",
            dst_kind="product-strategy:feature", semantics="access")
        assert contains_access["applicable"] is True, contains_access
        assert contains_access["grounded"] is False, contains_access
        # An out-of-vocabulary semantics token is DROPPED by `_assemble_relations`
        # while the relation is kept — so it is still a containment relation the
        # gate must judge.
        for bad_sem in ("banana", "not-a-meaning"):
            bad = containment_proposal_grounding(
                _text("Harbor and Quickstart were both mentioned."),
                src="Quickstart", dst="Harbor", predicate="hasPart",
                src_kind="product-strategy:feature",
                dst_kind="product-strategy:product", semantics=bad_sem)
            assert bad["applicable"] is True, (bad_sem, bad)
            assert bad["grounded"] is False, (bad_sem, bad)
            bad_positive = containment_proposal_grounding(
                _text("Harbor contains Quickstart."),
                src="Quickstart", dst="Harbor", predicate="hasPart",
                src_kind="product-strategy:feature",
                dst_kind="product-strategy:product", semantics=bad_sem)
            assert bad_positive["grounded"] is True, (bad_sem, bad_positive)

        # `uses` and membership aliases apply independently in the extractor,
        # with membership overriding `uses`; the gate must agree.
        for predicate, semantics, src, dst in (
            ("memberOf", "uses", "Quickstart", "Harbor"),
            ("uses", "memberOf", "Quickstart", "Harbor"),
            ("hasMember", "uses", "Harbor", "Quickstart"),
            ("uses", "hasMember", "Harbor", "Quickstart"),
        ):
            res = containment_proposal_grounding(
                _text("Harbor and Quickstart were both mentioned."),
                src=src, dst=dst, predicate=predicate, semantics=semantics,
                src_kind="product-strategy:feature" if src == "Quickstart"
                else "product-strategy:product",
                dst_kind="product-strategy:product" if dst == "Harbor"
                else "product-strategy:feature")
            assert res["applicable"] is True, (predicate, semantics, res)
            assert res["grounded"] is False, (predicate, semantics, res)
            assert res["container"] == "Harbor", (predicate, semantics, res)
            assert res["part"] == "Quickstart", (predicate, semantics, res)
        mixed_positive = containment_proposal_grounding(
            _text("Harbor contains Quickstart."),
            src="Quickstart", dst="Harbor", predicate="memberOf",
            semantics="uses", src_kind="product-strategy:feature",
            dst_kind="product-strategy:product")
        assert mixed_positive["applicable"] is True, mixed_positive
        assert mixed_positive["grounded"] is True, mixed_positive

        # A non-containment predicate over kinds with NO declared hierarchy
        # passes through untouched…
        for predicate in ("dependsOn", "serves", "realises", "related"):
            res = containment_proposal_grounding(
                _text("checkout api and checkout database were both mentioned."),
                src="checkout api", dst="checkout database",
                predicate=predicate,
                src_kind="dev:api", dst_kind="dev:database")
            assert res["applicable"] is False, (predicate, res)
        # …but over a declared containment HIERARCHY pair it is containment-
        # class: the write path's hierarchy arm re-predicates ANY verb on those
        # kinds to the declared structural `hasPart`, so an ungrounded
        # `dependsOn`/`related` proposal would still land an ungrounded edge.
        for predicate in ("dependsOn", "related"):
            ungrounded = containment_proposal_grounding(
                _text("Harbor and Quickstart were both mentioned."),
                src="Harbor", dst="Quickstart", predicate=predicate,
                src_kind="product-strategy:product",
                dst_kind="product-strategy:feature")
            assert ungrounded["applicable"] is True, (predicate, ungrounded)
            assert ungrounded["grounded"] is False, (predicate, ungrounded)
            grounded = containment_proposal_grounding(
                _text("Harbor contains Quickstart."),
                src="Harbor", dst="Quickstart", predicate=predicate,
                src_kind="product-strategy:product",
                dst_kind="product-strategy:feature")
            assert grounded["applicable"] is True, (predicate, grounded)
            assert grounded["grounded"] is True, (predicate, grounded)
            assert grounded["container"] == "Harbor", (predicate, grounded)
            assert grounded["part"] == "Quickstart", (predicate, grounded)

        # …in the declared FORWARD order ONLY: `plan_hierarchy_edges` matches
        # `(from_kind, to_kind)` exactly, so a REVERSED pair (feature ->
        # product) is never re-predicated by the hierarchy arm and a stated
        # non-containment relation there passes the gate untouched.
        for predicate in ("dependsOn", "related"):
            reversed_pair = containment_proposal_grounding(
                _text("Quickstart relates to Harbor."),
                src="Quickstart", dst="Harbor", predicate=predicate,
                src_kind="product-strategy:feature",
                dst_kind="product-strategy:product")
            assert reversed_pair["applicable"] is False, (
                predicate, reversed_pair)

        # Membership aliases orient member -> group onto group ⊃ member, with
        # kinds present and with kinds missing (ONE direction only).
        for predicate, src, dst in (
            ("memberOf", "Quickstart", "Harbor"),
            ("hasMember", "Harbor", "Quickstart"),
        ):
            res = containment_proposal_grounding(
                _text("Quickstart is part of Harbor."),
                src=src, dst=dst, predicate=predicate,
                src_kind="product-strategy:feature" if src == "Quickstart"
                else "product-strategy:product",
                dst_kind="product-strategy:product" if dst == "Harbor"
                else "product-strategy:feature")
            assert res["applicable"] is True, res
            assert res["grounded"] is True, res
            assert res["container"] == "Harbor", (predicate, res)
            assert res["part"] == "Quickstart", (predicate, res)
        no_kinds = containment_proposal_grounding(
            _text("Quickstart is part of Harbor."),
            src="Quickstart", dst="Harbor", predicate="memberOf")
        assert no_kinds["grounded"] is True, no_kinds
        assert no_kinds["container"] == "Harbor", no_kinds
        assert no_kinds["part"] == "Quickstart", no_kinds
        inverted_no_kinds = containment_proposal_grounding(
            _text("Quickstart is part of Harbor."),
            src="Harbor", dst="Quickstart", predicate="memberOf")
        assert inverted_no_kinds["grounded"] is False, inverted_no_kinds

        # `partOf` is PART_FIRST regardless of the predicate's casing: the
        # direction lookup must fold like the applicability check does.
        for predicate in ("partOf", "partof", "PARTOF"):
            res = containment_proposal_grounding(
                _text("Quickstart is part of Harbor."),
                src="Quickstart", dst="Harbor", predicate=predicate)
            assert res["applicable"] is True, (predicate, res)
            assert res["grounded"] is True, (predicate, res)
            assert res["container"] == "Harbor", (predicate, res)
            assert res["part"] == "Quickstart", (predicate, res)
        inverted_partof = containment_proposal_grounding(
            _text("Quickstart is part of Harbor."),
            src="Harbor", dst="Quickstart", predicate="partof")
        assert inverted_partof["grounded"] is False, inverted_partof

        # Every declared containment row is covered (not just product/feature).
        explicit_sentences = {
            "haspart": "Alpha hasPart Beta.",
            "contains": "Alpha contains Beta.",
            "decomposesinto": "Alpha decomposes into Beta.",
            "partofsprint": "Alpha partOfSprint Beta.",
        }
        for decl in containment_declarations():
            res = containment_proposal_grounding(
                _text("Alpha and Beta were both mentioned."),
                src="Beta", dst="Alpha", predicate=decl.predicate,
                src_kind=decl.part_kind, dst_kind=decl.container_kind)
            assert res["applicable"] is True, decl
            assert res["grounded"] is False, decl
            if decl.container_kind.casefold() != decl.part_kind.casefold():
                assert res["container"] == "Alpha", (decl, res)
                assert res["part"] == "Beta", (decl, res)
            sentence = explicit_sentences[decl.predicate.casefold()]
            positive = containment_proposal_grounding(
                _text(sentence),
                src="Alpha", dst="Beta", predicate=decl.predicate,
                src_kind=decl.container_kind, dst_kind=decl.part_kind)
            assert positive["applicable"] is True, (decl, positive)
            assert positive["grounded"] is True, (decl, sentence, positive)
            assert positive["container"] == "Alpha", (decl, positive)
            assert positive["part"] == "Beta", (decl, positive)

    def test_dispatch_mitigation_counts_eligible_operators_past_mitigates(self) -> None:
        """#16261: MAX_PAIRS_PER_FAMILY (24) in mitigation dispatch counts eligible
        non-MITIGATES operators, not preceding MITIGATES entries."""
        mit_prefix = [
            {
                "src": "caveat", "dst": "conclusion", "op_type": "MITIGATES",
                "target": {"src": "p0", "dst": "conclusion", "op_type": "IMPL"},
            }
            for _ in range(5)
        ]
        # 25 eligible IMPL operators with distinct topic words; index 23 (24th
        # eligible) must be reached despite 5 preceding MITIGATES entries, while
        # index 24 (25th eligible) is capped.
        tags = [f"topic{chr(97 + i)}{chr(97 + (i % 7))}" for i in range(25)]
        impls = [
            {"src": f"alpha {t} claim", "dst": f"beta {t} goal", "op_type": "IMPL"}
            for t in tags
        ]
        points = [
            {"content": f"alpha {t} claim"} for t in tags
        ] + [
            {"content": f"partial caveat weakens {tags[23]} reasoning"},
            {"content": f"partial caveat weakens {tags[24]} reasoning"},
        ]
        out = dispatch_connections({
            "entities": [{"name": "Atlas", "kind": "product-strategy:product"}],
            "points": points,
            "operators": mit_prefix + impls,
        })
        mit_targets = {
            op["target_edge"]["src"]
            for op in out["operators"]
            if op.get("op_type") == "MITIGATES"
        }
        assert f"alpha {tags[23]} claim" in mit_targets, mit_targets
        assert f"alpha {tags[24]} claim" not in mit_targets, mit_targets


class TestGroundedContainmentAndDeclaredDispatch14910:
    """#14910: passage-grounded choices, co-occurrence guards, anti-cycle, and
    Unicode width+NFC+script-transition anchor boundaries."""

    DIRECTIONAL_CASES = (
        ("The training includes the report.", "joint", {("training", "report")}),
        ("The training includes the report.", "one", {("training", "report")}),
        ("The report includes the training.", "joint", {("report", "training")}),
        ("The report includes the training.", "one", {("report", "training")}),
        ("The training does not include the report.", "joint", set()),
        ("The training does not include the report.", "one", set()),
        ("The report and the training are separate obligations.", "joint", set()),
        ("The report and the training are separate obligations.", "one", set()),
        ("Does the training include the report?", "joint", set()),
        ("Does the training include the report?", "one", set()),
        ("The training may include the report.", "joint", set()),
        ("The training may include the report.", "one", set()),
        ("The report is part of the training.", "joint", {("training", "report")}),
        ("The report is part of the training.", "one", {("training", "report")}),
        ("Training includes a discussion about the report.", "joint", set()),
        ("Training includes a discussion about the report.", "one", set()),
        ("The report is a prerequisite for training.", "joint", set()),
        ("The report is a prerequisite for training.", "one", set()),
        ("Both the report and training are due.", "joint", set()),
        ("Both the report and training are due.", "one", set()),
        ("The report is included in the training.", "joint", {("training", "report")}),
        ("The report is included in the training.", "one", {("training", "report")}),
        ("The training includes no report.", "joint", set()),
        ("The training includes no report.", "one", set()),
        ("The training includes the report only if purchased separately.", "joint", set()),
        ("The training includes the report only if purchased separately.", "one", set()),
    )

    @pytest.mark.parametrize("kind", [
        "core:goal", "core:WorkItem", "dev:epic",
        "dev:issue", "product-strategy:component", "pm:card",
    ])
    @pytest.mark.parametrize("text,mode,expected", DIRECTIONAL_CASES)
    def test_directional_sentences_across_self_nestable_kinds(
        self, kind: str, text: str, mode: str, expected: set[tuple[str, str]],
    ) -> None:
        from tortoise.connection_dispatch import CONTAINMENT_DIRECTION

        entities = [
            {"name": "training", "kind": kind},
            {"name": "report", "kind": kind},
        ]
        # `one` mode checks only `report` as part (matching directional.jsonl),
        # while verifying `report` alone has no container candidate.
        declared = {"hasPart": ((kind, kind),)}
        if mode == "one":
            from tortoise.connection_dispatch import (
                _dispatch_part_of,
                containment_declarations,
            )

            batch = {
                "entities": entities,
                "points": [{"content": text, "about_entities": ["training", "report"]}],
                "events": [], "operators": [], "relations": [],
            }
            from tortoise.connection_dispatch import batch_entities

            ents = batch_entities(batch)
            stats = {"no_candidate": 0, "held": 0}
            out = _dispatch_part_of(
                batch, [e for e in ents if e["name"] == "report"],
                containment_declarations(declared),
                decider=None, escalate=None, stats=stats)
            edges = set()
            for conn in out:
                if conn.band != "held" and conn.predicate in CONTAINMENT_DIRECTION:
                    edges.add((conn.src, conn.dst))
            # Check directly via dispatch_connections when we want only `report`
            # or use expected constrained to part == "report".
            want = {(c, p) for c, p in expected if p == "report"}
            # Re-run full candidate pool with both entities present:
            stats_full = {"no_candidate": 0, "held": 0}
            out_full = _dispatch_part_of(
                batch, ents, containment_declarations(declared),
                decider=None, escalate=None, stats=stats_full)
            got_report = {
                (conn.src, conn.dst) for conn in out_full
                if conn.band != "held" and conn.dst == "report"
            }
            assert got_report == want, (kind, text, out_full)
            assert not out  # `report` alone has no container candidate in `ents`
            return

        batch = {
            "entities": entities,
            "points": [{"content": text, "about_entities": ["training", "report"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, declared=declared)
        assert _edges(out) == expected, (kind, text, out["decisions"])

    @pytest.mark.parametrize("text", [
        "Basic does not include SSO.",
        "SSO is a paid add-on, separate from Basic.",
        "Basic excludes SSO.",
        "Does Basic include SSO?",
        "Basic includes SSO only if purchased separately.",
        "Basic has no SSO.",
        "Basic includes a discussion about SSO.",
        "Basic usually includes SSO.",
        "Basic includes SSO, maybe.",
        "Basic includes SSO. It is excluded.",
        "Basic includes SSO. Not available separately.",
        "Basic includes SSO. Usually.",
        "Basic includes SSO. Is it included?",
        "Basic includes SSO. Really?",
        "Basic includes SSO. SSO is usually fine.",
        "Basic includes SSO. Basic usually requires a paid tier.",
        "Basic ships SSO, maybe.",
        "Basic ships SSO, likely.",
        "Basic ships SSO when the plan ships.",
        "Basic ships SSO if the plan ships.",
        "Basic includes SSO. Basic prohibits SSO.",
        "Basic includes SSO. Basic forbids SSO.",
        "Basic includes SSO. Basic rejects SSO.",
        "Basic includes SSO. Basic is out of scope for SSO.",
        "Basic includes SSO, not really.",
        "Basic includes SSO, not in the free tier.",
        "Basic includes SSO, not on any starter plan.",
        "Basic includes SSO, not yet.",
        "Basic includes SSO for admins only.",
        "Basic includes SSO but only in Pro.",
        "Basic includes SSO, limited to Pro.",
        "Basic includes SSO (only in Pro).",
        "Basic includes SSO. Scratch that.",
        "Basic includes SSO. Nope.",
        "Basic includes SSO. Sort of.",
        "Basic includes SSO, I think.",
        "Basic includes SSO, in theory.",
    ])
    def test_cross_kind_cooccurrence_blocks_fabricating_has_part(
        self, text: str,
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Enterprise", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        # Single candidate AND strictly_leads (Enterprise shares 0 items).
        single_batch = {
            **batch,
            "entities": [batch["entities"][0], batch["entities"][2]],
        }
        for candidate_batch in (single_batch, batch):
            seen: list[str] = []

            def choose(_iid: str, prompt: str, offered: Any, _seen=seen) -> str:
                _seen.append(prompt)
                assert NONE in offered
                return NONE

            out_none = dispatch_connections(candidate_batch)
            assert _edges(out_none) == set(), (text, out_none["decisions"])

            out_esc = dispatch_connections(
                candidate_batch, source_turns=[text], escalate=choose)
            assert _edges(out_esc) == set(), (text, out_esc["decisions"])
            assert seen and text in seen[0], (text, seen)

    @pytest.mark.parametrize("text", [
        "Both Basic and Pro exclude SSO.",
        "Both Basic and Pro do not include SSO.",
    ])
    def test_band_reuse_blocked_on_denial_or_exclusion(self, text: str) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "about_entities": ["Basic", "Pro", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert _edges(out) == set(), out["decisions"]
        assert not any(d["band"] == "band_reuse" for d in out["decisions"])

    @pytest.mark.parametrize("text,anchor,should_match", [
        ("정정: AI는 Lumen Field에만 포함됩니다.", "AI", True),
        ("Lumen Core includes AIｶ.", "AI", True),
        ("ＡＩはLumen Fieldに含まれます。", "AI", True),
        ("AI中存在限制。", "AI", True),
        ("제품은 팀을 포함합니다.", "팀", True),
        ("训练包含报告", "训练", True),
        ("café is included.", "cafe\u0301", True),
        ("cafe\u0301 is included.", "café", True),
        ("Lumen\nCore includes SSO.", "Lumen Core", True),
        ("This claim is private.", "AI", False),
        ("Send an email to ops.", "AI", False),
        ("Model AI2 is separate.", "AI", False),
        ("Version 2AI shipped.", "AI", False),
        ("Circled ⒶⒾ is unrelated.", "AI", False),
        ("Combining AI\u0301 is distinct.", "AI", False),
        ("Superscript ² note.", "2", False),
        ("Punctuation ... only.", "...", False),
        ("Lumen Core includes ｶ.", "カ", True),
        ("제품은 SSO를 포함합니다.", "제품", True),
        ("训练包含报告", "训练", True),
    ])
    def test_unicode_width_nfc_script_anchor_boundaries(
        self, text: str, anchor: str, should_match: bool,
    ) -> None:
        from tortoise.connection_dispatch import _contains_anchor

        assert _contains_anchor(text, anchor) is should_match, (text, anchor)

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize("correction", [
        "정정: AI는 Lumen Field에만 포함됩니다.",
        "訂正: AIｶはLumen Fieldのみに含まれます。",
        "ＡＩはLumen Fieldに含まれます。",
    ])
    def test_multilingual_correction_reaches_parent_choice_in_both_orders(
        self, reverse: bool, correction: str,
    ) -> None:
        import json as _json

        products = [
            {"name": "Lumen Core", "kind": "product-strategy:product"},
            {"name": "Lumen Field", "kind": "product-strategy:product"},
        ]
        if reverse:
            products.reverse()
        intro = "Lumen Core includes AI."
        batch = {
            "entities": [*products, {"name": "AI", "kind": "product-strategy:feature"}],
            "points": [{"content": intro, "about_entities": ["AI"], "quote": "AI"}],
            "events": [], "operators": [], "relations": [],
        }
        calls: list[str] = []

        def choose(item_id: str, prompt: str, offered: Any) -> str:
            calls.append(prompt)
            return "Lumen Field" if _json.dumps(correction, ensure_ascii=False) in prompt else "Lumen Core"

        out = dispatch_connections(
            batch,
            source_turns=["Unrelated claim turn.", intro, correction, correction],
            escalate=choose,
        )
        assert _edges(out) == {("Lumen Field", "AI")}, (reverse, correction, out["decisions"])
        assert len(calls) == 1
        assert calls[0].count(_json.dumps(correction, ensure_ascii=False)) == 1
        assert "Unrelated claim turn." not in calls[0]
        assert calls[0].index(intro) < calls[0].index(_json.dumps(correction, ensure_ascii=False))

    def test_anti_cycle_holds_mutual_containment_and_skips_preexisting_inverse(self) -> None:
        declared = {"hasPart": (("core:WorkItem", "core:WorkItem"),)}
        mutual_text = "Training includes the report. The report includes the training."
        mutual = {
            "entities": [
                {"name": "training", "kind": "core:WorkItem"},
                {"name": "report", "kind": "core:WorkItem"},
            ],
            "points": [{"content": mutual_text, "about_entities": ["training", "report"]}],
            "events": [], "operators": [], "relations": [],
        }

        def choose_reciprocal(iid: str, _prompt: str, offered: Any) -> str | None:
            if iid == "part_of:report" and "training" in offered:
                return "training"
            if iid == "part_of:training" and "report" in offered:
                return "report"
            return None

        out_mutual = dispatch_connections(
            mutual, declared=declared,
            source_turns=[mutual_text], escalate=choose_reciprocal)
        assert _edges(out_mutual) == set(), out_mutual["relations"]
        part_decs = [d for d in out_mutual["decisions"] if d["family"] == "part_of"]
        assert len(part_decs) == 2 and all(d["band"] == "held" for d in part_decs), part_decs
        assert all("anti-cycle guard" in d["evidence"] for d in part_decs), part_decs

        with_existing = {
            "entities": [
                {"name": "training", "kind": "core:WorkItem"},
                {"name": "report", "kind": "core:WorkItem"},
            ],
            "points": [{
                "content": "The report includes the training.",
                "about_entities": ["training", "report"],
            }],
            "events": [], "operators": [],
            "relations": [{"src": "training", "dst": "report", "predicate": "hasPart"}],
        }
        out_existing = dispatch_connections(with_existing, declared=declared)
        assert _edges(out_existing) == set(), out_existing["relations"]
        existing_decs = [d for d in out_existing["decisions"]
                         if d["family"] == "part_of"]
        assert any("inverse containment already exists" in d["evidence"]
                   for d in existing_decs), existing_decs
        with_member_of = {
            **with_existing,
            "relations": [{"src": "report", "dst": "training",
                           "predicate": "memberOf"}],
        }
        out_member = dispatch_connections(with_member_of, declared=declared)
        assert _edges(out_member) == set(), out_member["relations"]
        with_has_member = {
            **with_existing,
            "relations": [{"src": "training", "dst": "report",
                           "predicate": "hasMember"}],
        }
        out_has_member = dispatch_connections(with_has_member, declared=declared)
        assert _edges(out_has_member) == set(), out_has_member["relations"]

    def test_declared_choice_requires_bounded_passage_and_holds_on_reserved_label(self) -> None:
        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
            "targets": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": "SSO targets Banks.", "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        calls: list[str] = []

        def choose(_iid: str, prompt: str, _offered: Any) -> str:
            calls.append(prompt)
            return "targets"

        # Missing/non-matching/over-budget source_turns holds with 0 calls.
        for turns in ([], ["Unrelated."], ["SSO targets Banks " + "x" * 2048]):
            out_hold = dispatch_connections(batch, declared=declared, source_turns=turns, escalate=choose)
            assert _edges(out_hold) == set()
            assert not calls
            assert any(d["band"] == "held" for d in out_hold["decisions"])

        out_ok = dispatch_connections(
            batch, declared=declared, source_turns=["SSO targets Banks."], escalate=choose)
        assert _edges(out_ok) == {("SSO", "Banks")}
        assert len(calls) == 1 and "SSO targets Banks." in calls[0]

        # Reserved predicate label collision holds with 0 calls.
        calls.clear()
        reserved = {
            "none": (("product-strategy:feature", "product-strategy:customerSegment"),),
            "targets": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        out_res = dispatch_connections(
            batch, declared=reserved, source_turns=["SSO targets Banks."], escalate=choose)
        assert _edges(out_res) == set() and not calls

    def test_choice_passage_budget_boundary_2048_vs_2049(self) -> None:
        import json as _json

        from tortoise.connection_dispatch import _choice_passage

        prefix = "AI "
        overhead = len(_json.dumps(prefix, ensure_ascii=False))
        exact_turn = prefix + ("x" * (2048 - overhead))
        over_turn = prefix + ("x" * (2049 - overhead))
        assert len(_json.dumps(exact_turn, ensure_ascii=False)) == 2048
        assert _choice_passage({}, set(), [exact_turn], anchors=["AI"]) is not None
        assert _choice_passage({}, set(), [over_turn], anchors=["AI"]) is None

    def test_store_backed_prompt_uses_readable_sentence_not_sorted_tokens(self) -> None:
        batch = {
            "entities": [{"name": "SSO", "kind": "product-strategy:feature"}],
            "points": [{"content": "SSO supports enterprise login for Harbor.",
                        "about_entities": ["SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        stored = [{"name": "Harbor", "id": "h1", "kind": "product-strategy:product"}]
        seen: list[str] = []

        def choose(_iid: str, prompt: str, _offered: Any) -> str:
            seen.append(prompt)
            return "Harbor"

        out = dispatch_connections(batch, store_entities=stored, escalate=choose)
        assert _edges(out) == {("Harbor", "SSO")}
        assert seen and "SSO supports enterprise login for Harbor." in seen[0]
        assert "enterprise harbor login sso supports" not in seen[0].lower()

    def test_plain_text_response_and_error_redaction_and_unclipped_seam(
        self, monkeypatch,
    ) -> None:
        from tortoise import llm_choice, model_adapters, s2_decision_seam

        monkeypatch.setenv("TORTOISE_JSON_MODE", "1")
        secret_turn = "Private JSON payload: return json secret-token-999"

        class _JsonSpyModel:
            def __init__(self, fail: bool = False) -> None:
                self.saw_json_mode: list[bool] = []
                self.fail = fail

            def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                self.saw_json_mode.append(
                    model_adapters._should_send_json_mode(system, user))
                if self.fail:
                    raise RuntimeError(f"leaked {secret_turn}")
                return "Lumen Field"

        spy = _JsonSpyModel()
        assert llm_choice.ask(
            secret_turn, ["Lumen Core", "Lumen Field", NONE],
            model=spy, item_id="part_of:AI", confirm_on_write=False) == "Lumen Field"
        assert spy.saw_json_mode == [False]
        assert model_adapters._should_send_json_mode("return json", "u") is True

        fail_spy = _JsonSpyModel(fail=True)
        stats: dict = {}
        assert llm_choice.ask(
            secret_turn, ["Lumen Core", "Lumen Field", NONE],
            model=fail_spy, stats=stats, item_id="part_of:AI") is None
        assert stats["error"] == "RuntimeError"
        assert "secret-token-999" not in stats["error"]
        assert model_adapters._should_send_json_mode("return json", "u") is True

        # dispatch_connections redacts escalation_error on part_of/declared too.
        batch = {
            "entities": [
                {"name": "Lumen Core", "kind": "product-strategy:product"},
                {"name": "Lumen Field", "kind": "product-strategy:product"},
                {"name": "AI", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "AI is mentioned for Lumen Core and Lumen Field.", "about_entities": ["AI"]}],
            "events": [], "operators": [], "relations": [],
        }

        boom_calls: list[str] = []

        def boom(_iid: str, prompt: str, _offered: Any) -> str:
            boom_calls.append(prompt)
            raise RuntimeError(secret_turn)

        out = dispatch_connections(
            batch, source_turns=["AI is mentioned for Lumen Core and Lumen Field."], escalate=boom,
        )
        assert boom_calls, "expected benign ambiguous prompt to reach escalate"
        part_dec = next(d for d in out["decisions"] if d["family"] == "part_of")
        assert part_dec["choice"]["escalation_error"] == "RuntimeError"
        assert "secret-token-999" not in str(part_dec)

        # Error redaction: secret_turn passed to escalate must never leak into decision output.
        secret_batch = {
            **batch,
            "points": [{"content": secret_turn, "about_entities": ["AI"]}],
        }
        secret_boom_calls: list[str] = []

        def secret_boom(_iid: str, prompt: str, _offered: Any) -> str:
            secret_boom_calls.append(prompt)
            raise RuntimeError(secret_turn)

        out_secret = dispatch_connections(
            secret_batch, source_turns=[f"AI {secret_turn}"], escalate=secret_boom,
        )
        secret_dec = next(d for d in out_secret["decisions"] if d["family"] == "part_of")
        assert secret_dec["band"] == "held"
        assert "secret-token-999" not in str(secret_dec)

        nli_stats: dict = {}
        assert llm_choice.ask(
            secret_turn, ["entailment", "contradiction", "neutral"],
            model=fail_spy, stats=nli_stats, item_id="nli:A") is None
        assert nli_stats["error"] == "RuntimeError"
        assert "secret-token-999" not in str(nli_stats)

        # s2_decision_seam preserves unclipped passage text and uses trusted
        # PART_OF_QUESTION / DECLARED_RELATION_QUESTION.
        long_passage = "Line 1\n" + ("details " * 110) + "\nPAID ADD-ON ONLY"
        assert len(long_passage) > s2_decision_seam.ITEM_MAX
        captured: list[dict] = []

        def transport(payload: dict) -> dict:
            captured.append(payload)
            return {
                "model": "jev-1.14.0",
                "answers": {
                    q: {"type": "choice", "choice": next(iter(meta["criteria"]))}
                    for q, meta in payload["questions"].items()
                },
                "usage": {"input_tokens": 50, "output_tokens": 0},
            }

        dd = s2_decision_seam.dispatch_decider(transport=transport)
        dd([
            ("part_of:AI", long_passage, ["Lumen Core", "Lumen Field", NONE]),
            ("declared:A->B", long_passage, ["targets", NONE]),
            ("kind:normal", long_passage, ["product", "feature"]),
        ])
        assert len(captured) == 1
        state_by_id = {row["id"]: row["text"] for row in captured[0]["state"]}
        assert state_by_id["c0"] == long_passage
        assert state_by_id["c1"] == long_passage
        assert len(state_by_id["c2"]) == s2_decision_seam.ITEM_MAX
        assert "candidate parent" in captured[0]["questions"]["kind_c0"]["instructions"]
        assert "offered relation" in captured[0]["questions"]["kind_c1"]["instructions"]
        assert "single kind" in captured[0]["questions"]["kind_c2"]["instructions"]

    def test_part_of_reserved_none_label_holds_without_calling_model(self) -> None:
        batch = {
            "entities": [
                {"name": "none", "kind": "product-strategy:product"},
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "SSO is documented.", "about_entities": ["SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        called = False

        def choose(_iid: str, _prompt: str, _offered: Any) -> str:
            nonlocal called
            called = True
            return "Alpha"

        out = dispatch_connections(batch, source_turns=["SSO is documented."], escalate=choose)
        assert not called and _edges(out) == set()

    @pytest.mark.parametrize("restriction_turn,expect_call", [
        ("The trial terms were omitted.", False),
        ("Outage Alerts is a paid add-on after trial.", True),
        ("OUTAGE Alerts is a paid\nadd-on after trial.", True),
    ])
    def test_omitted_restriction_quote_holds_without_calling_model(
        self, restriction_turn: str, expect_call: bool,
    ) -> None:
        import json as _json

        intro = "Lumen Core includes Outage Alerts."
        restriction = "Outage Alerts is a paid add-on after trial."
        batch = {
            "entities": [
                {"name": "Lumen Core", "kind": "product-strategy:product"},
                {"name": "Lumen Field", "kind": "product-strategy:product"},
                {"name": "Outage Alerts", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "about_entities": ["Outage Alerts"], "quote": intro}],
            "events": [{"content": "Terms", "about_entities": ["Outage Alerts"], "quote": restriction}],
            "operators": [], "relations": [],
        }
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE

        out = dispatch_connections(
            batch,
            source_turns=[intro, "Different topic", restriction_turn],
            escalate=choose,
        )
        assert _edges(out) == set()
        if not expect_call:
            assert not calls
            assert any(d["band"] == "held" for d in out["decisions"] if d["family"] == "part_of")
            return
        assert len(calls) == 1
        ser_intro = _json.dumps(intro, ensure_ascii=False)
        ser_rest = _json.dumps(restriction_turn, ensure_ascii=False)
        assert calls[0].index(ser_intro) < calls[0].index(ser_rest)
        assert "Different topic" not in calls[0]

    def test_same_kind_stated_direction_does_not_escalate_inverse(self) -> None:
        declared = {"hasPart": (("core:WorkItem", "core:WorkItem"),)}
        batch = {
            "entities": [
                {"name": "training", "kind": "core:WorkItem"},
                {"name": "report", "kind": "core:WorkItem"},
            ],
            "points": [{
                "content": "The training includes the report.",
                "about_entities": ["training", "report"],
            }],
            "events": [], "operators": [], "relations": [],
        }
        calls: list[str] = []

        def spy(_iid: str, prompt: str, _offered: Any) -> str:
            calls.append(prompt)
            return "report"

        out = dispatch_connections(
            batch, declared=declared,
            source_turns=["The training includes the report."],
            escalate=spy,
        )
        assert not calls, calls
        assert _edges(out) == {("training", "report")}, out["decisions"]
        assert any(
            d["family"] == "part_of"
            and d["src"] == "training"
            and d["band"] == "held"
            and "contradict stated containment direction" in d["evidence"]
            for d in out["decisions"]
        ), out["decisions"]

    def test_declared_choice_includes_and_requires_unanchored_quoted_correction(self) -> None:
        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
            "targets": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        correction = "Correction: that was withdrawn."
        batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": "SSO targets Banks.", "about_entities": ["SSO", "Banks"]}],
            "events": [{"content": "Correction", "about_entities": ["SSO", "Banks"], "quote": correction}],
            "operators": [], "relations": [],
        }
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("declared:"):
                return None
            calls.append(prompt)
            return NONE if correction in prompt else "targets"

        # In-batch: correction missing from source_turns holds with 0 calls.
        out_missing = dispatch_connections(
            batch, declared=declared, source_turns=["SSO targets Banks."], escalate=choose)
        assert _edges(out_missing) == set() and not calls

        # In-batch: correction present reaches the chooser even without endpoint names.
        out_present = dispatch_connections(
            batch, declared=declared,
            source_turns=["SSO targets Banks.", correction], escalate=choose)
        assert _edges(out_present) == set() and len(calls) == 1
        assert correction in calls[0]

        # Store-backed partner: quoted correction is also included and required.
        calls.clear()
        store_batch = {
            "entities": [{"name": "SSO", "kind": "product-strategy:feature"}],
            "points": [{"content": "SSO targets Banks.", "about_entities": ["SSO"]}],
            "events": [{"content": "Correction", "about_entities": ["SSO"], "quote": correction}],
            "operators": [], "relations": [],
        }
        stored = [{"name": "Banks", "id": "b1", "kind": "product-strategy:customerSegment"}]
        out_store_missing = dispatch_connections(
            store_batch, declared=declared, store_entities=stored,
            source_turns=["SSO targets Banks."], escalate=choose)
        assert _edges(out_store_missing) == set() and not calls

        out_store = dispatch_connections(
            store_batch, declared=declared, store_entities=stored,
            source_turns=["SSO targets Banks.", correction], escalate=choose)
        assert _edges(out_store) == set() and len(calls) == 1
        assert correction in calls[0]

    def test_affirmative_sentence_does_not_defeat_later_denial_in_same_item(self) -> None:
        cross_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{
                "content": "Basic includes SSO. Correction: Basic does not include SSO.",
                "about_entities": ["Basic", "SSO"],
            }],
            "events": [], "operators": [], "relations": [],
        }
        out_cross = dispatch_connections(cross_batch)
        assert _edges(out_cross) == set(), out_cross["decisions"]

        declared = {"hasPart": (("core:WorkItem", "core:WorkItem"),)}
        same_batch = {
            "entities": [
                {"name": "training", "kind": "core:WorkItem"},
                {"name": "report", "kind": "core:WorkItem"},
            ],
            "points": [{
                "content": "Training includes the report. Correction: training does not include the report.",
                "about_entities": ["training", "report"],
            }],
            "events": [], "operators": [], "relations": [],
        }
        out_same = dispatch_connections(same_batch, declared=declared)
        assert _edges(out_same) == set(), out_same["decisions"]

    @pytest.mark.parametrize("exclusion_about", [
        ["Alpha", "SSO"],
        ["Alpha"],
        ["SSO"],
    ])
    def test_band_reuse_blocked_by_exclusion_in_separate_item(
        self, exclusion_about: list[str],
    ) -> None:
        batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Both Alpha and Beta use the same SSO module.",
                 "about_entities": ["Alpha", "Beta", "SSO"]},
                {"content": "Alpha excludes SSO.", "about_entities": exclusion_about},
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert _edges(out) == set(), out["decisions"]
        assert not any(d["band"] == "band_reuse" for d in out["decisions"])

    @pytest.mark.parametrize("text", [
        "Basic includes SSO, but Basic does not include SSO.",
        "Basic includes SSO, but Basic ships without SSO.",
        "Basic includes SSO, but does not include SSO.",
        "Basic includes SSO. Correction: it does not include SSO.",
        "Basic includes SSO. Correction: it ships without SSO.",
    ])
    def test_affirmative_clause_does_not_override_subsequent_denial_or_anaphor(
        self, text: str,
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert _edges(out) == set(), (text, out["decisions"])

    @pytest.mark.parametrize("text", [
        "No SSO for Basic.",
        "Without SSO, Basic runs locally.",
    ])
    def test_leading_negation_before_first_endpoint_blocks_auto_bind(
        self, text: str,
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Enterprise", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        single = {**batch, "entities": [batch["entities"][0], batch["entities"][2]]}
        for candidate_batch in (single, batch):
            out = dispatch_connections(candidate_batch)
            assert _edges(out) == set(), (text, out["decisions"])

    def test_decider_exception_is_redacted_for_part_of_and_declared(self) -> None:
        secret = "PRIVATE123"
        seen_rows: list[str] = []

        def raising_decider(rows: Any) -> Any:
            seen_rows.append(str(rows[0][1]))
            raise RuntimeError(f"{rows[0][1]} {secret}")

        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
            "targets": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        decl_batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": "SSO targets Banks.",
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        out_decl = dispatch_connections(
            decl_batch, declared=declared,
            source_turns=["SSO targets Banks."], decider=raising_decider)
        decl_dec = next(d for d in out_decl["decisions"] if d["family"] == "declared")
        assert seen_rows and "SSO targets Banks." in seen_rows[0]
        assert decl_dec["choice"]["error"] == "RuntimeError"
        assert secret not in str(decl_dec) and "SSO targets Banks." not in str(decl_dec)

        seen_rows.clear()
        part_batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Alpha and Beta both mention SSO.", "about_entities": ["SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out_part = dispatch_connections(
            part_batch, source_turns=["Alpha and Beta both mention SSO."], decider=raising_decider)
        part_dec = next(d for d in out_part["decisions"] if d["family"] == "part_of")
        assert seen_rows and "Alpha and Beta both mention SSO." in seen_rows[0]
        assert part_dec["choice"]["error"] == "RuntimeError"
        assert secret not in str(part_dec) and "Alpha and Beta both mention SSO." not in str(part_dec)

        # Error redaction: decider exceptions carrying secrets never leak into decisions.
        blocked_rows: list[str] = []

        def blocked_decider(rows: Any) -> Any:
            blocked_rows.append(str(rows[0][1]))
            raise RuntimeError(secret)

        out_decl_sec = dispatch_connections(
            {**decl_batch, "points": [{"content": f"SSO targets Banks. {secret}", "about_entities": ["SSO", "Banks"]}]},
            declared=declared, source_turns=[f"SSO targets Banks. {secret}"], decider=blocked_decider,
        )
        out_part_sec = dispatch_connections(
            {**part_batch, "points": [{"content": f"SSO note {secret}", "about_entities": ["SSO"]}]},
            source_turns=[f"SSO note {secret}"], decider=blocked_decider,
        )
        decl_sec_dec = next(d for d in out_decl_sec["decisions"] if d["family"] == "declared")
        part_sec_dec = next(d for d in out_part_sec["decisions"] if d["family"] == "part_of")
        assert decl_sec_dec["band"] == "held" and secret not in str(decl_sec_dec)
        assert part_sec_dec["band"] == "held" and secret not in str(part_sec_dec)

    @pytest.mark.parametrize("text", [
        "Basic ships without SSO.",
        "Basic lacks SSO.",
        "Basic does not support SSO.",
        "Basic and SSO were both mentioned.",
        "Basic and SSO.",
        "Basic and SSO appear in the notes.",
        "Both Basic and SSO were listed.",
        "Basic was mentioned in the same note as SSO.",
        "Basic is unrelated to SSO.",
        "Basic is independent of SSO.",
        "Basic shares nothing with SSO.",
        "Basic is disjoint from SSO.",
        "Basic and SSO are two products.",
        "Basic supports SSO.",
        "Basic ships with SSO.",
        "SSO comes with Basic.",
        "SSO ships with Basic.",
        "Basic & SSO appear in the notes.",
        "The following were listed: Basic, SSO.",
    ])
    def test_negative_formulations_without_containment_verb_block_auto_bind(
        self, text: str,
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Enterprise", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        single = {**batch, "entities": [batch["entities"][0], batch["entities"][2]]}
        for candidate_batch in (single, batch):
            out = dispatch_connections(candidate_batch)
            assert _edges(out) == set(), (text, out["decisions"])

    def test_anaphoric_contest_sentence_blocks_auto_bind(self) -> None:
        entities = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        for points in (
            [{"content": "Basic includes SSO. It is excluded.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO. It is unrelated.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO. It was removed.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO. It was deleted.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO. It was deprecated.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO, not really.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO, not true.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO — not true.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO, not at all.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO, not by default.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO, not anymore.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO, but it is excluded.",
              "about_entities": ["Basic", "SSO"]}],
            [{"content": "Basic includes SSO.",
              "about_entities": ["Basic", "SSO"]},
             {"content": "It is excluded.", "about_entities": ["SSO"]}],
        ):
            out = dispatch_connections({
                "entities": entities, "points": points,
                "events": [], "operators": [], "relations": [],
            })
            assert _edges(out) == set(), (points, out["decisions"])

    @pytest.mark.parametrize("text", [
        "Basic runs locally, but SSO is optional.",
        "Basic includes SSO, but SSO is excluded.",
        "Basic includes SSO, but SSO is not included.",
        "Basic includes SSO, but SSO is not supported.",
    ])
    def test_feature_only_exclusion_or_denial_clause_blocks_binding(
        self, text: str,
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert _edges(out) == set(), (text, out["decisions"])

    def test_sibling_optionality_preserves_uncontested_binding(self) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{
                "content": "Basic includes SSO, but audit logs are optional.",
                "about_entities": ["Basic", "SSO"],
            }],
            "events": [], "operators": [], "relations": [],
        }
        calls: list[str] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str:
            calls.append(iid)
            return NONE

        out = dispatch_connections(
            batch,
            source_turns=["Basic includes SSO, but audit logs are optional."],
            escalate=spy,
        )
        # Lean precision-first dispatch routes mixed optional/comma clauses to the chooser.
        assert calls == ["part_of:SSO"], calls
        assert _edges(out) == set(), out["decisions"]

    @pytest.mark.parametrize("text,part,container", [
        ("Y does not include X.", "X", "Y"),
        ("제품은 팀을 포함하지 않습니다.", "팀", "제품"),
    ])
    def test_untokenizable_names_never_auto_bind_cooccurrence(
        self, text: str, part: str, container: str,
    ) -> None:
        batch = {
            "entities": [
                {"name": container, "kind": "product-strategy:product"},
                {"name": part, "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text,
                         "about_entities": [container, part]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert _edges(out) == set(), out["decisions"]

    @pytest.mark.parametrize("text", [
        "Basic includes SSO. It runs locally. Correction: it ships without SSO.",
        "Basic includes SSO. It runs locally. It ships without SSO.",
        "Basic includes SSO. Enterprise is a product. It ships without SSO.",
        "Basic includes SSO. Basic no longer includes it.",
        "Basic includes SSO, and SSO is never available offline.",
        "Basic includes SSO, and SSO never stores passwords.",
        "Basic includes SSO, but does not include it.",
        "Without Basic, SSO runs locally.",
        "Basic includes SSO. Correction: that was withdrawn.",
        "Basic ships SSO?",
    ])
    def test_contested_passages_hold_without_rung_and_route_verbatim_to_chooser(
        self, text: str,
    ) -> None:
        import json as _json

        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        # No rung armed -> fail-closed hold.
        out_held = dispatch_connections(batch)
        assert _edges(out_held) == set(), (text, out_held["decisions"])

        # Armed chooser receives the verbatim passage and controls the edge.
        calls: list[str] = []

        def choose_basic(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return "Basic"

        out_bound = dispatch_connections(
            batch, source_turns=[text], escalate=choose_basic,
        )
        assert len(calls) == 1, (text, calls)
        assert _json.dumps(text, ensure_ascii=False) in calls[0], (text, calls[0])
        assert _edges(out_bound) == {("Basic", "SSO")}, (text, out_bound["decisions"])

        calls.clear()

        def choose_none(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE

        out_none = dispatch_connections(
            batch, source_turns=[text], escalate=choose_none,
        )
        assert len(calls) == 1, (text, calls)
        assert _json.dumps(text, ensure_ascii=False) in calls[0], (text, calls[0])
        assert _edges(out_none) == set(), (text, out_none["decisions"])

    def test_cotagged_unanchored_retraction_quote_blocks_fast_path_and_requires_quote(
        self,
    ) -> None:
        import json as _json

        intro = "Basic includes SSO."
        correction = "Correction: that was withdrawn."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [{
                "content": "Update",
                "quote": correction,
                "about_entities": ["Basic", "SSO"],
            }],
            "operators": [], "relations": [],
        }
        # Fail-closed without a rung.
        assert _edges(dispatch_connections(batch)) == set()

        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE

        # Missing quote turn -> holds with 0 chooser calls.
        out_missing = dispatch_connections(
            batch, source_turns=[intro], escalate=choose,
        )
        assert _edges(out_missing) == set() and not calls

        # Both turns present -> both reach the chooser prompt verbatim.
        out_present = dispatch_connections(
            batch, source_turns=[intro, correction], escalate=choose,
        )
        assert _edges(out_present) == set() and len(calls) == 1
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(correction, ensure_ascii=False) in calls[0]

    @pytest.mark.parametrize("later", [
        "SSO is excluded.",
        "SSO is optional.",
    ])
    def test_part_only_separate_exclusion_or_optional_item_blocks_fast_path(
        self, later: str,
    ) -> None:
        import json as _json

        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "about_entities": ["SSO"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch)) == set()
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE

        out = dispatch_connections(
            batch, source_turns=[intro, later], escalate=choose,
        )
        assert _edges(out) == set() and len(calls) == 1
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(later, ensure_ascii=False) in calls[0]

    def test_container_only_blocking_quote_reaches_chooser_and_is_required(
        self,
    ) -> None:
        import json as _json

        intro = "Basic includes SSO."
        correction = "Correction: Basic excludes it."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": "Basic excludes SSO.", "quote": correction,
                 "about_entities": ["Basic"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch)) == set()
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if correction in prompt else "Basic"

        # Omitted correction quote -> holds with 0 model calls.
        out_missing = dispatch_connections(
            batch, source_turns=[intro], escalate=choose,
        )
        assert _edges(out_missing) == set() and not calls

        # Present correction quote -> reaches chooser and suppresses false edge.
        out_present = dispatch_connections(
            batch, source_turns=[intro, correction], escalate=choose,
        )
        assert _edges(out_present) == set() and len(calls) == 1
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(correction, ensure_ascii=False) in calls[0]

    @pytest.mark.parametrize("later", [
        "Correction: Basic excludes it.",
        "Basic excludes it.",
    ])
    def test_container_only_anaphoric_exclusion_blocks_and_reaches_chooser(
        self, later: str,
    ) -> None:
        import json as _json

        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": ["Basic"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch)) == set()
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if later in prompt else "Basic"

        out = dispatch_connections(
            batch, source_turns=[intro, later], escalate=choose,
        )
        assert _edges(out) == set() and len(calls) == 1
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(later, ensure_ascii=False) in calls[0]

    def test_untagged_explicit_correction_blocks_fast_path_and_reaches_chooser(
        self,
    ) -> None:
        import json as _json

        intro = "Basic includes SSO."
        correction = "Correction: Basic excludes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": correction, "quote": correction, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch)) == set()
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE

        out = dispatch_connections(
            batch, source_turns=[intro, correction], escalate=choose,
        )
        assert _edges(out) == set() and len(calls) == 1
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(correction, ensure_ascii=False) in calls[0]

    def test_unquoted_blocking_item_holds_when_unrecoverable_and_uses_batch_fallback(
        self,
    ) -> None:
        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": "Basic excludes SSO.", "quote": None,
                 "about_entities": ["Basic"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if "Basic excludes SSO." in prompt else "Basic"

        out_missing = dispatch_connections(
            batch, source_turns=[intro, "Correction: Basic excludes it."],
            escalate=choose,
        )
        assert _edges(out_missing) == set() and not calls

        out_batch = dispatch_connections(batch, escalate=choose)
        assert _edges(out_batch) == set() and len(calls) == 1
        assert "Basic excludes SSO." in calls[0]

    def test_corrected_same_kind_direction_remains_selectable_by_chooser(self) -> None:
        import json as _json

        declared = {"hasPart": (("core:WorkItem", "core:WorkItem"),)}
        intro = "Training includes Report."
        correction = "Correction: Report includes Training."
        batch = {
            "entities": [
                {"name": "Training", "kind": "core:WorkItem"},
                {"name": "Report", "kind": "core:WorkItem"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Training", "Report"]},
                {"content": "Correction to scope.", "quote": correction,
                 "about_entities": ["Training", "Report"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        calls: dict[str, str] = {}

        def choose(iid: str, prompt: str, offered: Any) -> str | None:
            calls[iid] = prompt
            if iid == "part_of:Training" and "Report" in offered:
                return "Report"
            return NONE

        out = dispatch_connections(
            batch, declared=declared, source_turns=[intro, correction], escalate=choose,
        )
        assert "part_of:Training" in calls, calls
        assert _json.dumps(intro, ensure_ascii=False) in calls["part_of:Training"]
        assert _json.dumps(correction, ensure_ascii=False) in calls["part_of:Training"]
        assert _edges(out) == {("Report", "Training")}, out["decisions"]

        # Source-turns-only direction correction also keeps Report selectable.
        batch_src_only = {
            "entities": batch["entities"],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Training", "Report"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        calls.clear()
        out_src = dispatch_connections(
            batch_src_only, declared=declared,
            source_turns=[intro, correction], escalate=choose,
        )
        assert "part_of:Training" in calls, calls
        assert _json.dumps(intro, ensure_ascii=False) in calls["part_of:Training"]
        assert _json.dumps(correction, ensure_ascii=False) in calls["part_of:Training"]
        assert _edges(out_src) == {("Report", "Training")}, out_src["decisions"]

    def test_untokenizable_container_only_unrelated_turn_not_required(self) -> None:
        intro = "제품은 팀을 포함합니다."
        batch = {
            "entities": [
                {"name": "제품", "kind": "product-strategy:product"},
                {"name": "팀", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["제품", "팀"]},
                {"content": "제품의 가격은 10만원입니다.",
                 "quote": "제품의 가격은 10만원입니다.", "about_entities": ["제품"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return "제품"

        out = dispatch_connections(batch, source_turns=[intro], escalate=choose)
        assert len(calls) == 1
        assert _edges(out) == {("제품", "팀")}, out["decisions"]

    def test_confirm_and_nli_fast_exception_messages_are_redacted(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import _ask

        secret_confirm = "secret-confirm-777"
        offered = ["contradiction", "replacement", "entailment", "neutral"]

        def decider(_rows: Any) -> tuple[dict[str, str], dict]:
            return {"nli:p0-p1": "contradiction"}, {"calls": 1}

        def raising_confirm(*_args: Any) -> str:
            raise RuntimeError(secret_confirm)

        ans, rung, cstats = _ask(
            "nli:p0-p1", "pair text", offered,
            decider=decider, escalate=None, confirm=raising_confirm,
        )
        assert ans is None and rung == "held"
        assert cstats["confirm_error"] == "RuntimeError"
        assert secret_confirm not in str(cstats)

        secret_nli = "secret-nli-fast-888"

        class _RaisingModel:
            def __init__(self) -> None:
                self.systems: list[str] = []

            def complete(self, **kwargs: Any) -> str:
                self.systems.append(str(kwargs.get("system") or ""))
                raise RuntimeError(secret_nli)

        stats: dict = {}
        model = _RaisingModel()
        got = llm_choice.ask(
            "claim pair", offered, model=model, stats=stats,
        )
        assert got is None
        assert model.systems == [llm_choice._SYSTEM_NLI_FAST], model.systems
        assert stats["error"] == "RuntimeError"
        assert secret_nli not in str(stats)

    def test_declared_singleton_reserved_none_predicate_holds(self) -> None:
        declared = {
            "none": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": "SSO targets Banks.", "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, declared=declared)
        assert _edges(out) == set(), out["decisions"]
        decl_decs = [d for d in out["decisions"] if d["family"] == "declared"]
        assert len(decl_decs) == 1 and decl_decs[0]["band"] == "held", decl_decs
        assert "conflicting choice label" in decl_decs[0]["evidence"], decl_decs

    def test_declared_singleton_requires_a_stated_relation(self) -> None:
        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        for text in (
            "SSO and Banks were both mentioned.",
            "SSO is unrelated to Banks.",
            "Does SSO target Banks?",
            "SSO addresses security, and Banks is a segment.",
            "SSO addresses were updated, and Banks is a segment.",
        ):
            batch = {
                "entities": [
                    {"name": "SSO", "kind": "product-strategy:feature"},
                    {"name": "Banks", "kind": "product-strategy:customerSegment"},
                ],
                "points": [{"content": text, "about_entities": ["SSO", "Banks"]}],
                "events": [], "operators": [], "relations": [],
            }
            out = dispatch_connections(
                batch, declared=declared, source_turns=[text])
            assert _edges(out) == set(), (text, out["decisions"])
            decl = next(d for d in out["decisions"] if d["family"] == "declared")
            assert decl["band"] == "held", (text, decl)

    def test_declared_singleton_band_holds_when_required_quote_is_absent_from_source(
            self) -> None:
        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [
                {"content": "SSO addresses Banks.",
                 "about_entities": ["SSO", "Banks"]},
                {"content": "Banks is a segment.",
                 "quote": "Banks is a segment.",
                 "about_entities": ["Banks"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch, declared=declared, source_turns=["SSO addresses Banks."])
        assert _edges(out) == set(), out["decisions"]
        assert any(
            d["family"] == "declared" and d["band"] == "held"
            and "no complete source passage" in d.get("evidence", "")
            for d in out["decisions"]
        ), out["decisions"]

    def test_part_of_band_holds_when_required_quote_is_absent_from_source(self) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                # A shared sibling item whose quote is absent from the source
                # turns: the band would bind from the first item, but the
                # bounded passage requires this quote, so it must hold.
                {"content": "SSO is documented.",
                 "quote": "SSO is documented.",
                 "about_entities": ["SSO"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch, source_turns=["Basic includes SSO."])
        assert _edges(out) == set(), out["decisions"]
        assert any(
            d["family"] == "part_of" and d["band"] == "held"
            and "no complete source passage" in d.get("evidence", "")
            for d in out["decisions"]
        ), out["decisions"]

    def test_band_reuse_blocked_by_ship_without_formulation(self) -> None:
        batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Both Alpha and Beta ship without SSO.",
                        "about_entities": ["Alpha", "Beta", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert _edges(out) == set(), out["decisions"]
        assert not any(d["band"] == "band_reuse" for d in out["decisions"])

    def test_choice_passage_preserves_chronological_repeats_and_collapses_consecutive(
        self,
    ) -> None:
        from tortoise.connection_dispatch import _choice_passage

        turns = ["AI belongs to Basic.", "AI belongs to Pro.", "AI belongs to Basic."]
        got = _choice_passage({}, set(), turns, anchors=["AI"])
        assert got == (
            '"AI belongs to Basic."\n"AI belongs to Pro."\n"AI belongs to Basic."'
        ), got

        consec = ["AI belongs to Basic.", "AI belongs to Pro.", "AI belongs to Pro."]
        got_consec = _choice_passage({}, set(), consec, anchors=["AI"])
        assert got_consec == '"AI belongs to Basic."\n"AI belongs to Pro."', got_consec

    def test_indirect_prep_guard_blocks_discussion_about(self) -> None:
        from tortoise.connection_dispatch import _states_containment

        declared = {"hasPart": (("core:WorkItem", "core:WorkItem"),)}
        for text in (
            "Training includes a discussion about the report.",
            "Training has a discussion about the report.",
            "Training includes a section on the report.",
            "Training includes a summary of the report.",
            "Training includes screenshots of the report.",
            "A discussion about the report is part of the training.",
            "A note regarding the report is part of the training.",
            "A memo concerning the report is part of the training.",
            "A summary of the report is part of the training.",
            "A section on the report is part of the training.",
            "The summary of the quarterly sales report is part of the training.",
        ):
            assert _states_containment(
                {"points": [{"content": text}]}, {"items": [0]}, "report", "training"
            ) is None, text
            out = dispatch_connections({
                "entities": [
                    {"name": "training", "kind": "core:WorkItem"},
                    {"name": "report", "kind": "core:WorkItem"},
                ],
                "points": [{"content": text, "about_entities": ["training", "report"]}],
                "events": [], "operators": [], "relations": [],
            }, declared=declared)
            assert _edges(out) == set(), (text, out["decisions"])

    @pytest.mark.parametrize("text,about,candidate,part_name", [
        ("Basic prohibits SSO.", ["SSO"], "Basic", "SSO"),
        ("Basic removed SSO.", ["SSO"], "Basic", "SSO"),
        ("Basic may require SSO.", ["SSO"], "Basic", "SSO"),
        ("Basic prohibits SSO.", ["Basic", "SSO"], "Basic", "SSO"),
        ("Basic removed SSO.", ["Basic", "SSO"], "Basic", "SSO"),
        ("Basic may require SSO.", ["Basic", "SSO"], "Basic", "SSO"),
        ("Basic ships everything but SSO.", ["Basic", "SSO"], "Basic", "SSO"),
        ("Basic stopped shipping SSO.", ["Basic", "SSO"], "Basic", "SSO"),
        ("Basic ships SSO only if upgraded.", ["Basic", "SSO"], "Basic", "SSO"),
        ("Basic ships a patch disabling SSO.", ["Basic", "SSO"], "Basic", "SSO"),
        ("Basic may ship SSO.", ["Basic", "SSO"], "Basic", "SSO"),
        ("Basic may ship Basic SSO.", ["Basic", "Basic SSO"], "Basic", "Basic SSO"),
        ("Lumen Field ships SSO.", ["SSO"], "Lumen Core", "SSO"),
        ("Lumen Field ships SSO.", ["Lumen Core", "SSO"], "Lumen Core", "SSO"),
        ("Basic ships Secure SSO.", ["Basic", "Corporate SSO"], "Basic", "Corporate SSO"),
    ])
    def test_cross_kind_requires_full_container_and_delivery_or_containment_verb(
        self, text: str, about: list[str], candidate: str, part_name: str,
    ) -> None:
        entities = [
            {"name": candidate, "kind": "product-strategy:product"},
            {"name": part_name, "kind": "product-strategy:feature"},
        ]
        batch = {
            "entities": entities,
            "points": [{"content": text, "quote": text, "about_entities": about}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch)) == set(), (text, about)
        calls: list[str] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE

        out = dispatch_connections(batch, source_turns=[text], escalate=spy)
        assert _edges(out) == set() and len(calls) == 1

    @pytest.mark.parametrize("unrelated_tags", [["Payroll"], []])
    def test_unrelated_entity_correction_does_not_block_or_leak_into_prompt(
        self, unrelated_tags: list[str],
    ) -> None:
        intro = "Basic includes SSO."
        unrelated = "Correction: payroll closes Friday."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Payroll", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": unrelated, "quote": unrelated, "about_entities": unrelated_tags},
            ],
            "events": [], "operators": [], "relations": [],
        }
        # Uncontested single-product batch binds deterministically with 0 calls.
        single_batch = {
            **batch,
            "entities": [batch["entities"][0], batch["entities"][2]],
        }
        calls: list[str] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str | None:
            if iid.startswith("part_of:"):
                calls.append(prompt)
            return NONE

        out_single = dispatch_connections(
            single_batch, source_turns=[intro, unrelated], escalate=spy,
        )
        assert not calls, calls
        assert _edges(out_single) == {("Basic", "SSO")}, out_single["decisions"]

        # When another product forces escalation, Payroll's correction stays out of the prompt.
        batch_tied = {
            **batch,
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": "Pro mentions SSO.", "quote": "Pro mentions SSO.",
                 "about_entities": ["Pro", "SSO"]},
                {"content": unrelated, "quote": unrelated, "about_entities": unrelated_tags},
            ],
        }
        calls.clear()
        dispatch_connections(
            batch_tied, source_turns=[intro, "Pro mentions SSO.", unrelated], escalate=spy,
        )
        assert calls and all(unrelated not in p for p in calls), calls

    @pytest.mark.parametrize("later,tags,in_points", [
        ("SSO is excluded.", [], True),
        ("Basic excludes it.", [], True),
        ("Correction: that was withdrawn.", [], True),
        ("Basic is unrelated to SSO.", [], True),
        ("Correction: Basic excludes SSO.", [], False),
        ("Correction: that was withdrawn.", [], False),
        ("It is excluded.", [], False),
        ("ＳＳＯ is excluded.", [], False),
    ])
    def test_untagged_denials_and_source_turn_corrections_route_to_chooser(
        self, later: str, tags: list[str], in_points: bool,
    ) -> None:
        import json as _json

        intro = "Basic includes SSO."
        points = [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}]
        if in_points:
            points.append({"content": later, "quote": later, "about_entities": tags})
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": points,
            "events": [], "operators": [], "relations": [],
        }
        if in_points:
            assert _edges(dispatch_connections(batch)) == set(), (later, tags)
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if later in prompt else "Basic"

        out = dispatch_connections(
            batch, source_turns=[intro, later], escalate=choose,
        )
        assert _edges(out) == set() and len(calls) == 1, (later, calls)
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(later, ensure_ascii=False) in calls[0]

    @pytest.mark.parametrize("part_name", ["X", "团队"])
    def test_untokenizable_container_only_correction_reaches_chooser(
        self, part_name: str,
    ) -> None:
        import json as _json

        intro = f"Basic includes {part_name}."
        correction = "Correction: Basic excludes it."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": part_name, "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", part_name]},
                {"content": correction, "quote": correction, "about_entities": ["Basic"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if correction in prompt else "Basic"

        out = dispatch_connections(
            batch, source_turns=[intro, correction], escalate=choose,
        )
        assert _edges(out) == set() and len(calls) == 1
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(correction, ensure_ascii=False) in calls[0]

    def test_untokenizable_bare_retraction_reaches_chooser(self) -> None:
        import json as _json

        intro = "Basic includes 团队."
        correction = "Correction: that was withdrawn."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "团队", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "团队"]},
                {"content": correction, "quote": correction, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        }
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if correction in prompt else "Basic"

        out = dispatch_connections(
            batch, source_turns=[intro, correction], escalate=choose,
        )
        assert _edges(out) == set() and len(calls) == 1
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(correction, ensure_ascii=False) in calls[0]

    def test_store_backed_choice_includes_and_requires_untagged_correction(self) -> None:
        import json as _json

        intro = "SSO is included in Basic."
        correction = "Correction: Basic excludes it."
        batch = {
            "entities": [{"name": "SSO", "kind": "product-strategy:feature"}],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["SSO"]},
                {"content": correction, "quote": correction, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        }
        stored = [{"name": "Basic", "id": "b1", "kind": "product-strategy:product"}]
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if correction in prompt else "Basic"

        out_missing = dispatch_connections(
            batch, store_entities=stored, source_turns=[intro], escalate=choose,
        )
        assert _edges(out_missing) == set() and not calls

        out_present = dispatch_connections(
            batch, store_entities=stored,
            source_turns=[intro, correction], escalate=choose,
        )
        assert _edges(out_present) == set() and len(calls) == 1
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(correction, ensure_ascii=False) in calls[0]

    @pytest.mark.parametrize("text", [
        "Both Basic and Pro support SSO.",
        "Both Basic and Pro removed SSO.",
        "Both Basic and Pro removed the shared SSO module.",
        "Both Basic and Pro support the shared SSO module.",
    ])
    def test_band_reuse_requires_positive_composition_evidence(self, text: str) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "Pro", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert _edges(out) == set(), (text, out["decisions"])
        assert not any(d["band"] == "band_reuse" for d in out["decisions"])

    def test_reuse_does_not_pool_composition_verb_from_unrelated_item(self) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Slack", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Both Basic and Pro removed SSO.",
                 "about_entities": ["Basic", "Pro", "SSO"]},
                {"content": "Both teams use Slack.", "about_entities": ["Slack"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert not any(d["band"] == "band_reuse" for d in out["decisions"]), out["decisions"]
        assert not any(e[1] == "SSO" for e in _edges(out)), out["relations"]

    def test_three_parent_band_reuse_blocked_when_any_container_excludes(self) -> None:
        batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "Gamma", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Alpha, Beta, and Gamma use the same SSO module.",
                 "about_entities": ["Alpha", "Beta", "Gamma", "SSO"]},
                {"content": "Alpha excludes it.", "about_entities": ["Alpha"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch)
        assert _edges(out) == set(), out["decisions"]
        assert not any(d["band"] == "band_reuse" for d in out["decisions"])

    def test_batch_normalise_closed_choice_and_decide_existing_id_redact_errors(
        self,
    ) -> None:
        from tortoise import batch_normalise

        secret_cc = "secret-closed-666"

        def raising_decider(_rows: Any) -> Any:
            raise RuntimeError(secret_cc)

        ans, cc_stats = batch_normalise.closed_choice(
            "part_of:SSO", "passage", ["Basic", "Pro", NONE], raising_decider,
        )
        assert ans is None
        assert cc_stats["error"] == "RuntimeError"
        assert secret_cc not in str(cc_stats)

        secret_di = "secret-decide-555"

        def raising_escalate(*_args: Any) -> Any:
            raise RuntimeError(secret_di)

        rec = batch_normalise.decide_existing_id(
            {"canonical": "SSO Login", "names": ["SSO Login"],
             "kind": "product-strategy:feature"},
            [{"id": "e1", "name": "SSO Login Feature",
              "kind": "product-strategy:feature"}],
            decider=None,
            escalate=raising_escalate,
        )
        assert rec["escalation_error"] == "RuntimeError"
        assert secret_di not in str(rec)

    @pytest.mark.parametrize("text", [
        "Basic ships everything but Basic SSO.",
        "Basic stopped shipping Basic SSO.",
        "Basic prohibits Basic SSO.",
        "Basic ships a patch disabling Basic SSO.",
    ])
    def test_scoped_feature_does_not_bypass_delivery_exclusions(self, text: str) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Basic SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text, "about_entities": ["Basic", "Basic SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch)) == set(), text
        calls: list[str] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE

        out = dispatch_connections(batch, source_turns=[text], escalate=spy)
        assert _edges(out) == set() and len(calls) == 1, (text, calls)

    @pytest.mark.parametrize("text", [
        "Basic ships Basic SSO.",
        "Basic's SSO is passwordless.",
    ])
    def test_scoped_feature_positive_controls_still_bind(self, text: str) -> None:
        part_name = "Basic's SSO" if "Basic's" in text else "Basic SSO"
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": part_name, "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text, "about_entities": ["Basic", part_name]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, source_turns=[text])
        assert _edges(out) == {("Basic", part_name)}, (text, out["decisions"])

    def test_scoped_part_name_is_not_evidence_alone(self) -> None:
        for text in (
            "Harbor mentions Harbor SSO.",
            "Harbor and Harbor SSO are documented.",
        ):
            batch = {
                "entities": [
                    {"name": "Harbor", "kind": "product-strategy:product"},
                    {"name": "Harbor SSO", "kind": "product-strategy:feature"},
                ],
                "points": [{"content": text, "quote": text,
                             "about_entities": ["Harbor", "Harbor SSO"]}],
                "events": [], "operators": [], "relations": [],
            }
            out = dispatch_connections(batch, source_turns=[text])
            assert _edges(out) == set(), (text, out["decisions"])
            assert any(
                d["family"] == "part_of" and d["band"] == "held"
                for d in out["decisions"]
            ), (text, out["decisions"])
        ok_text = "Harbor ships Harbor SSO."
        ok_batch = {
            "entities": [
                {"name": "Harbor", "kind": "product-strategy:product"},
                {"name": "Harbor SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": ok_text, "quote": ok_text,
                         "about_entities": ["Harbor", "Harbor SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out_ok = dispatch_connections(ok_batch, source_turns=[ok_text])
        assert _edges(out_ok) == {("Harbor", "Harbor SSO")}, out_ok["decisions"]

    @pytest.mark.parametrize("text", [
        "Both Basic and Pro ship everything but SSO.",
        "Both Basic and Pro use Slack. They discussed SSO.",
        "Both Basic and Pro use alternatives to SSO.",
        "Both Basic and Pro use Slack, and they discussed SSO.",
    ])
    def test_band_reuse_rejects_unrelated_within_item_composition(self, text: str) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "Pro", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, source_turns=[text])
        assert _edges(out) == set(), (text, out["decisions"])
        assert not any(d["band"] == "band_reuse" for d in out["decisions"])

    @pytest.mark.parametrize("text", [
        "Basic ships Slack and mentions SSO.",
        "Basic ships Slack and discusses SSO.",
        "Basic delivers Slack and rejects SSO.",
    ])
    def test_coordinated_verb_does_not_inherit_delivery_verb(
        self, text: str,
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch, source_turns=[text])) == set(), text

    def test_same_kind_coordinated_verb_does_not_inherit_containment_cue(self) -> None:
        declared = {"hasPart": (("core:WorkItem", "core:WorkItem"),)}
        batch = {
            "entities": [
                {"name": "training", "kind": "core:WorkItem"},
                {"name": "report", "kind": "core:WorkItem"},
            ],
            "points": [{
                "content": "Training includes notes and mentions the report.",
                "quote": "Training includes notes and mentions the report.",
                "about_entities": ["training", "report"],
            }],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(
            batch, declared=declared,
            source_turns=[batch["points"][0]["content"]])) == set()

    @pytest.mark.parametrize("text", [
        "Both Alpha and Beta include the same SSO module.",
        "SSO is shared by both Alpha and Beta.",
    ])
    def test_band_reuse_positive_active_and_passive_controls(self, text: str) -> None:
        batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Alpha", "Beta", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, source_turns=[text])
        assert _edges(out) == {("Alpha", "SSO"), ("Beta", "SSO")}, (text, out["decisions"])
        sso_decisions = [d for d in out["decisions"] if d["family"] == "part_of" and d["dst"] == "SSO"]
        assert sso_decisions and all(d["band"] == "band_reuse" for d in sso_decisions)

    @pytest.mark.parametrize("later", [
        "It is not included.",
        "It is no longer included.",
        "Maybe.",
        "Usually.",
    ])
    def test_source_only_anaphoric_denial_and_hedge_turns_route_to_chooser(
        self, later: str,
    ) -> None:
        import json as _json

        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch, source_turns=[intro, later])) == set(), later
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if later in prompt else "Basic"

        out = dispatch_connections(batch, source_turns=[intro, later], escalate=choose)
        assert _edges(out) == set() and len(calls) == 1, (later, calls)
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(later, ensure_ascii=False) in calls[0]

    @pytest.mark.parametrize("text", [
        "Basic ships SSO, but only if upgraded.",
        "Basic includes SSO, but only if upgraded.",
        "Basic includes SSO, unless disabled.",
    ])
    def test_conditional_continuation_clauses_block_auto_bind(self, text: str) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch, source_turns=[text])) == set(), text
        calls: list[str] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE

        out = dispatch_connections(batch, source_turns=[text], escalate=spy)
        assert _edges(out) == set() and len(calls) == 1, (text, calls)

    def test_declared_singleton_rejects_noun_match_missing_source_and_source_correction(
        self,
    ) -> None:
        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        noun_text = "SSO and Banks compare IP addresses."
        noun_batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": noun_text, "quote": noun_text,
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        out_noun = dispatch_connections(noun_batch, declared=declared, source_turns=[noun_text])
        assert _edges(out_noun) == set(), out_noun["decisions"]
        assert next(d for d in out_noun["decisions"] if d["family"] == "declared")["band"] == "held"

        stated = "SSO addresses Banks."
        stated_batch = {
            "entities": noun_batch["entities"],
            "points": [{"content": stated, "quote": stated,
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        # Missing/unrelated source_turns must hold (kills declared-source-full).
        out_missing = dispatch_connections(
            stated_batch, declared=declared, source_turns=["A different source."])
        assert _edges(out_missing) == set(), out_missing["decisions"]
        assert next(d for d in out_missing["decisions"] if d["family"] == "declared")["band"] == "held"

        # Source-only correction routes to chooser with both turns.
        corr = "Correction: SSO does not address Banks."
        assert _edges(dispatch_connections(
            stated_batch, declared=declared, source_turns=[stated, corr])) == set()
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("declared:"):
                return None
            calls.append(prompt)
            return NONE if corr in prompt else "addresses"

        out_corr = dispatch_connections(
            stated_batch, declared=declared, source_turns=[stated, corr], escalate=choose)
        assert _edges(out_corr) == set() and len(calls) == 1
        assert stated in calls[0] and corr in calls[0]

        # Positive control with unrelated product/feature point still binds.
        pos_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                *noun_batch["entities"],
            ],
            "points": [
                {"content": stated, "quote": stated, "about_entities": ["SSO", "Banks"]},
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        out_pos = dispatch_connections(
            pos_batch, declared=declared,
            source_turns=[stated, "Basic includes SSO."])
        # Multi-turn batch sharing entity `SSO` conservatively defers to the chooser
        # rather than fast-pathing without a model.
        assert out_pos["relations"] == [], out_pos["decisions"]

    @pytest.mark.parametrize("case,content,quote,entities,about,declared", [
        (
            "part_of_includes",
            "Basic includes SSO.",
            "Basic and SSO were mentioned.",
            [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            ["Basic", "SSO"],
            None,
        ),
        (
            "part_of_ships",
            "Basic ships SSO.",
            "Basic and SSO were mentioned.",
            [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            ["Basic", "SSO"],
            None,
        ),
        (
            "band_reuse",
            "Both Basic and Pro use the same SSO module.",
            "Basic, Pro, and SSO were mentioned.",
            [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            ["Basic", "Pro", "SSO"],
            None,
        ),
        (
            "declared",
            "SSO addresses Banks.",
            "SSO and Banks were mentioned.",
            [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            ["SSO", "Banks"],
            {"addresses": (("product-strategy:feature", "product-strategy:customerSegment"),)},
        ),
    ])
    def test_neutral_quote_blocks_paraphrased_affirmative_content(
        self,
        case: str,
        content: str,
        quote: str,
        entities: list[dict[str, str]],
        about: list[str],
        declared: dict[str, tuple[tuple[str, str], ...]] | None,
    ) -> None:
        batch = {
            "entities": entities,
            "points": [{"content": content, "quote": quote, "about_entities": about}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch, declared=declared, source_turns=[quote])) == set(), case
        calls: list[tuple[str, str]] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str:
            calls.append((iid, prompt))
            return NONE

        out = dispatch_connections(batch, declared=declared, source_turns=[quote], escalate=spy)
        target_calls = (
            [p for iid, p in calls if iid == "part_of:SSO"]
            if case == "band_reuse"
            else [p for _iid, p in calls]
        )
        assert _edges(out) == set() and len(target_calls) == 1, (case, calls)
        assert quote in target_calls[0], (case, target_calls[0])

    @pytest.mark.parametrize("unrelated", [
        "Correction: payroll closes this Friday.",
        "Correction: payroll changed its deadline.",
    ])
    @pytest.mark.parametrize("unrelated_tags", [["Payroll"], []])
    def test_unrelated_demonstrative_correction_does_not_leak(
        self, unrelated: str, unrelated_tags: list[str],
    ) -> None:
        intro = "Basic includes SSO."
        single_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": unrelated, "quote": unrelated, "about_entities": unrelated_tags},
            ],
            "events": [], "operators": [], "relations": [],
        }
        calls: list[str] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str:
            if iid.startswith("part_of:"):
                calls.append(prompt)
            return NONE

        out_single = dispatch_connections(
            single_batch, source_turns=[intro, unrelated], escalate=spy,
        )
        assert not calls, calls
        assert _edges(out_single) == {("Basic", "SSO")}, out_single["decisions"]

        tied_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": "Pro mentions SSO.", "quote": "Pro mentions SSO.",
                 "about_entities": ["Pro", "SSO"]},
                {"content": unrelated, "quote": unrelated, "about_entities": unrelated_tags},
            ],
            "events": [], "operators": [], "relations": [],
        }
        calls.clear()
        dispatch_connections(
            tied_batch, source_turns=[intro, "Pro mentions SSO.", unrelated], escalate=spy,
        )
        assert calls and all(unrelated not in p for p in calls), calls

    def test_surviving_mutant_controls_are_blocked(self) -> None:
        from tortoise.connection_dispatch import _states_containment

        # partial-full
        out_partial = dispatch_connections({
            "entities": [
                {"name": "Lumen Core", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Lumen ships SSO.", "quote": "Lumen ships SSO.",
                        "about_entities": ["Lumen Core", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        })
        assert _edges(out_partial) == set(), out_partial["decisions"]

        # pool-full
        out_pool = dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Slack", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Both Basic and Pro support SSO.",
                 "about_entities": ["Basic", "Pro", "SSO"]},
                {"content": "Both teams use Slack.", "about_entities": ["Slack"]},
            ],
            "events": [], "operators": [], "relations": [],
        })
        assert not any(e[1] == "SSO" for e in _edges(out_pool)), out_pool["relations"]

        # shared-item-full
        out_shared = dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Slack", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Both teams discuss SSO.", "about_entities": ["SSO"]},
                {"content": "Both Basic and Pro use Slack.",
                 "about_entities": ["Basic", "Pro", "Slack"]},
            ],
            "events": [], "operators": [], "relations": [],
        })
        assert not any(e[1] == "SSO" for e in _edges(out_shared)), out_shared["relations"]

        # shipping-full & contrast-full
        for text in ("Basic shipping SSO.", "Basic ships products unlike SSO."):
            out = dispatch_connections({
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [{"content": text, "quote": text,
                            "about_entities": ["Basic", "SSO"]}],
                "events": [], "operators": [], "relations": [],
            })
            assert _edges(out) == set(), (text, out["decisions"])

        # post-topic-full
        post_text = "Inside class is a summary of the annual sales report."
        assert _states_containment(
            {"points": [{"content": post_text}]}, {"items": [0]}, "report", "class"
        ) is None
        out_post = dispatch_connections({
            "entities": [
                {"name": "class", "kind": "core:WorkItem"},
                {"name": "report", "kind": "core:WorkItem"},
            ],
            "points": [{"content": post_text, "quote": post_text,
                        "about_entities": ["class", "report"]}],
            "events": [], "operators": [], "relations": [],
        }, declared={"hasPart": (("core:WorkItem", "core:WorkItem"),)})
        assert _edges(out_post) == set(), out_post["decisions"]

    @pytest.mark.parametrize("case,content,source_turn,entities,about,declared", [
        (
            "part_of_omitted_quote",
            "Harbor ships Quickstart.",
            "Harbor and Quickstart were mentioned.",
            [
                {"name": "Harbor", "kind": "product-strategy:product"},
                {"name": "Quickstart", "kind": "product-strategy:feature"},
            ],
            ["Harbor", "Quickstart"],
            None,
        ),
        (
            "band_reuse_omitted_quote",
            "Both Basic and Pro use the same SSO module.",
            "Basic, Pro, and SSO were mentioned.",
            [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            ["Basic", "Pro", "SSO"],
            None,
        ),
        (
            "declared_omitted_quote",
            "SSO addresses Banks.",
            "SSO and Banks were mentioned.",
            [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            ["SSO", "Banks"],
            {"addresses": (("product-strategy:feature", "product-strategy:customerSegment"),)},
        ),
    ])
    def test_omitted_quote_with_paraphrased_content_requires_verbatim_source(
        self,
        case: str,
        content: str,
        source_turn: str,
        entities: list[dict[str, str]],
        about: list[str],
        declared: dict[str, tuple[tuple[str, str], ...]] | None,
    ) -> None:
        batch = {
            "entities": entities,
            "points": [{"content": content, "about_entities": about}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(
            batch, declared=declared, source_turns=[source_turn],
        )) == set(), case
        calls: list[tuple[str, str]] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str:
            calls.append((iid, prompt))
            return NONE

        out = dispatch_connections(
            batch, declared=declared, source_turns=[source_turn], escalate=spy,
        )
        target_calls = (
            [p for iid, p in calls if iid == "part_of:SSO"]
            if case == "band_reuse_omitted_quote"
            else [p for _iid, p in calls]
        )
        assert _edges(out) == set() and len(target_calls) == 1, (case, calls)
        assert source_turn in target_calls[0], (case, target_calls[0])

    def test_noncontiguous_possessive_scoped_feature_does_not_bind(self) -> None:
        text = "Basic's roadmap mentions SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Basic's SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "Basic's SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, source_turns=[text])
        assert _edges(out) == set(), out["decisions"]

    @pytest.mark.parametrize("text", [
        "Both Basic and Pro announced that customers use SSO.",
        "Both Basic and Pro use Slack, then discuss SSO.",
        "Both Basic and Pro use SSO, and Basic belongs to SSO.",
    ])
    def test_band_reuse_rejects_non_subject_non_object_and_extra_cue_clauses(
        self, text: str,
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "Pro", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, source_turns=[text])
        assert _edges(out) == set(), (text, out["decisions"])
        assert not any(d["band"] == "band_reuse" for d in out["decisions"])

    @pytest.mark.parametrize("later", [
        "It is not included by default.",
        "Only if upgraded.",
    ])
    def test_multi_sentence_modified_anaphor_and_conditional_fragment_route_to_chooser(
        self, later: str,
    ) -> None:
        import json as _json

        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch, source_turns=[intro, later])) == set(), later
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if later in prompt else "Basic"

        out = dispatch_connections(batch, source_turns=[intro, later], escalate=choose)
        assert _edges(out) == set() and len(calls) == 1, (later, calls)
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(later, ensure_ascii=False) in calls[0]

    @pytest.mark.parametrize("unrelated", [
        "It does not close Friday.",
        "It is confidential salary data.",
        "It includes confidential salary data.",
        "It offers confidential salary data.",
        "If payroll closes Friday, notify finance.",
    ])
    def test_unrelated_anaphor_and_full_conditional_do_not_block_or_leak(
        self, unrelated: str,
    ) -> None:
        intro = "Basic includes SSO."
        single_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        calls: list[str] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str:
            if iid.startswith("part_of:"):
                calls.append(prompt)
            return NONE

        out = dispatch_connections(
            single_batch, source_turns=[intro, unrelated], escalate=spy,
        )
        assert not calls, (unrelated, calls)
        assert _edges(out) == {("Basic", "SSO")}, out["decisions"]

    def test_explicit_falsity_blocks_declared_and_containment_binding(self) -> None:
        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        for reverse in (False, True):
            entities = [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ]
            if reverse:
                entities.reverse()
            text = "It is false that SSO addresses Banks."
            out = dispatch_connections({
                "entities": entities,
                "points": [{"content": text, "quote": text,
                            "about_entities": ["SSO", "Banks"]}],
                "events": [], "operators": [], "relations": [],
            }, declared=declared, source_turns=[text])
            assert _edges(out) == set(), (reverse, out["decisions"])

        cont_text = "It is false that Basic includes SSO."
        out_cont = dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": cont_text, "quote": cont_text,
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[cont_text])
        assert _edges(out_cont) == set(), out_cont["decisions"]
        # The falsity vocabulary also blocks the direct proposal grounding
        # (not only the dispatch co-occurrence lexicon).
        from tortoise.connection_dispatch import containment_proposal_grounding

        res_false = containment_proposal_grounding(
            {"points": [{"content": cont_text, "about_entities": []}],
             "events": []},
            src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product",
            dst_kind="product-strategy:feature")
        assert res_false["applicable"] is True, res_false
        assert res_false["grounded"] is False, res_false

    def test_retraction_cues_block_fast_path_for_containment_and_declared(self) -> None:
        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        cont_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Basic includes SSO, which is incorrect.",
                        "quote": "Basic includes SSO, which is incorrect.",
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(cont_batch)) == set()
        for text in (
            "SSO addresses Banks. SSO is unrelated to Banks.",
            "SSO addresses Banks. That is incorrect.",
        ):
            out = dispatch_connections({
                "entities": [
                    {"name": "SSO", "kind": "product-strategy:feature"},
                    {"name": "Banks", "kind": "product-strategy:customerSegment"},
                ],
                "points": [{"content": text, "quote": text,
                            "about_entities": ["SSO", "Banks"]}],
                "events": [], "operators": [], "relations": [],
            }, declared=declared, source_turns=[text])
            assert _edges(out) == set(), (text, out["decisions"])

    def test_dispatch_connections_forwards_explicit_confirm_to_part_of_and_declared(self) -> None:
        part_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic mentions SSO.", "quote": "Basic mentions SSO.",
                 "about_entities": ["Basic"]},
                {"content": "Pro mentions SSO.", "quote": "Pro mentions SSO.",
                 "about_entities": ["Pro"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        calls: list[str] = []

        def confirm(iid, _text, _offered, _proposed):
            calls.append(iid)
            return NONE

        out = dispatch_connections(
            part_batch,
            decider=StubDecider({("part_of:SSO", "any"): ["Basic"]}),
            confirm=confirm,
        )
        assert calls and all(i.startswith("part_of:") for i in calls), calls
        assert _edges(out) == set(), out["relations"]

        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
            "targets": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        declared_batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": "SSO is linked to Banks.",
                        "quote": "SSO is linked to Banks.",
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        calls.clear()
        out_decl = dispatch_connections(
            declared_batch, declared=declared,
            decider=StubDecider({("declared:SSO->Banks", "any"): ["addresses"]}),
            confirm=confirm,
        )
        assert calls and all(i.startswith("declared:") for i in calls), calls
        assert _edges(out_decl) == set(), out_decl["relations"]

    @pytest.mark.parametrize("later", [
        "No, it is not.",
        "That is not the case.",
        "That was a mistake.",
        "Correction: it does not apply.",
    ])
    def test_elliptical_restatements_route_to_chooser(self, later: str) -> None:
        import json as _json

        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro,
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(
            batch, source_turns=[intro, later])) == set(), later
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if later in prompt else "Basic"

        out = dispatch_connections(
            batch, source_turns=[intro, later], escalate=choose,
        )
        assert _edges(out) == set() and len(calls) == 1, (later, calls)
        assert _json.dumps(later, ensure_ascii=False) in calls[0]

    def test_declared_private_anaphor_turn_does_not_leak_or_block(self) -> None:
        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
            "related": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": "SSO addresses Banks.",
                        "quote": "SSO addresses Banks.",
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        private = "It relates to confidential salary data."
        calls: list[str] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str:
            calls.append(prompt)
            return NONE

        out = dispatch_connections(
            batch, declared=declared,
            source_turns=["SSO addresses Banks.", private], escalate=spy,
        )
        assert _edges(out) == set(), out["decisions"]
        assert calls and all(private not in p for p in calls), calls

    def test_product_bundle_has_part_resolves_member_products(self) -> None:
        text = "Enterprise Suite includes Mail and Docs."
        batch = {
            "entities": [
                {"name": "Enterprise Suite", "kind": "product-strategy:product"},
                {"name": "Mail", "kind": "product-strategy:product"},
                {"name": "Docs", "kind": "product-strategy:product"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Enterprise Suite", "Mail", "Docs"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, source_turns=[text])
        assert _edges(out) == {
            ("Enterprise Suite", "Mail"),
            ("Enterprise Suite", "Docs"),
        }, out["decisions"]

    def test_zero_shared_item_peer_products_do_not_escalate(self) -> None:
        turns = ["Basic includes SSO.", "Pro includes Analytics."]
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "Analytics", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": turns[0], "quote": turns[0], "about_entities": ["Basic", "SSO"]},
                {"content": turns[1], "quote": turns[1], "about_entities": ["Pro", "Analytics"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        seen_ids: list[str] = []

        def spy(iid: str, _prompt: str, _offered: Any) -> str:
            seen_ids.append(iid)
            return NONE

        out = dispatch_connections(batch, source_turns=turns, escalate=spy)
        assert "part_of:Basic" not in seen_ids, seen_ids
        assert "part_of:Pro" not in seen_ids, seen_ids
        assert _edges(out) == {("Basic", "SSO"), ("Pro", "Analytics")}, out["decisions"]
        assert not [
            d for d in out["decisions"]
            if any(c.get("part_kind") == "product-strategy:product"
                   for c in (d.get("candidates") or []))
        ], out["decisions"]

    def test_co_mentioned_peer_products_without_cue_do_not_escalate(self) -> None:
        text = "Both Basic and Pro include SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "Pro", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        seen_ids: list[str] = []

        def spy(iid: str, _prompt: str, _offered: Any) -> str:
            seen_ids.append(iid)
            return NONE

        out = dispatch_connections(batch, source_turns=[text], escalate=spy)
        assert "part_of:Basic" not in seen_ids, seen_ids
        assert "part_of:Pro" not in seen_ids, seen_ids
        assert _edges(out) == {("Basic", "SSO"), ("Pro", "SSO")}, out["decisions"]

        # 16 co-mentioned peer products must not exhaust the capture chooser budget.
        names = [f"Product{i:02d}" for i in range(16)]
        many_text = "Compare " + ", ".join(names) + "."
        many_batch = {
            "entities": [{"name": n, "kind": "product-strategy:product"} for n in names],
            "points": [{"content": many_text, "quote": many_text, "about_entities": names}],
            "events": [], "operators": [], "relations": [],
        }
        many_calls: list[str] = []
        many_out = dispatch_connections(
            many_batch, source_turns=[many_text],
            escalate=lambda iid, _p, _o: (many_calls.append(iid) or NONE),
        )
        assert many_calls == [], many_calls
        assert _edges(many_out) == set(), many_out["decisions"]

    def test_non_bundle_same_kind_hierarchy_still_resolves_across_sentences(self) -> None:
        from tortoise.connection_dispatch import _store_container_candidates

        entities = [
            {"name": "Platform Epic", "kind": "dev:epic", "items": [0]},
            {"name": "Billing Epic", "kind": "dev:epic", "items": [1]},
        ]
        part = next(e for e in entities if e["name"] == "Billing Epic")
        candidates = part_of_candidates(part, entities, containment_declarations())
        assert [c["name"] for c in candidates] == ["Platform Epic"]
        assert candidates[0]["shared_items"] == 0

        stored = [{"id": "e1", "name": "Platform Epic", "kind": "dev:epic"}]
        read = _store_container_candidates(
            part, containment_declarations(), stored,
            claim_tokens=frozenset({"billing"}))
        assert [c["name"] for c in read] == ["Platform Epic"]

        product = {"name": "Mail", "kind": "product-strategy:product", "items": []}
        stored_products = [{"id": "p1", "name": "Enterprise Suite",
                            "kind": "product-strategy:product"}]
        assert _store_container_candidates(
            product, containment_declarations(), stored_products) == []

    def test_declared_singleton_requires_contiguous_destination_span(self) -> None:
        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        entities = [
            {"name": "SSO", "kind": "product-strategy:feature"},
            {"name": "Small Banks", "kind": "product-strategy:customerSegment"},
        ]
        bad = "SSO addresses Small firms, and Banks use passwords."
        out_bad = dispatch_connections({
            "entities": entities,
            "points": [{"content": bad, "quote": bad,
                        "about_entities": ["SSO", "Small Banks"]}],
            "events": [], "operators": [], "relations": [],
        }, declared=declared, source_turns=[bad])
        assert _edges(out_bad) == set(), out_bad["decisions"]

        good = "SSO addresses Small Banks."
        out_good = dispatch_connections({
            "entities": entities,
            "points": [{"content": good, "quote": good,
                        "about_entities": ["SSO", "Small Banks"]}],
            "events": [], "operators": [], "relations": [],
        }, declared=declared, source_turns=[good])
        assert _edges(out_good) == {("SSO", "Small Banks")}, out_good["decisions"]

    def test_band_reuse_requires_part_in_reuse_item(self) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Both Basic and Pro use the same SSO module.",
                 "quote": "Both Basic and Pro use the same SSO module.",
                 "about_entities": ["Basic", "Pro"]},
                {"content": "SSO is a feature.",
                 "quote": "SSO is a feature.",
                 "about_entities": ["SSO"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch,
            source_turns=[
                "Both Basic and Pro use the same SSO module.",
                "SSO is a feature.",
            ],
        )
        assert not any(d["band"] == "band_reuse" for d in out["decisions"]), out["decisions"]
        assert _edges(out) == set(), out["relations"]

    @pytest.mark.parametrize("case,content,source_turn,entities,about,declared", [
        (
            "part_of_refute_prefix",
            "Harbor ships Quickstart.",
            "We refute that Harbor ships Quickstart.",
            [
                {"name": "Harbor", "kind": "product-strategy:product"},
                {"name": "Quickstart", "kind": "product-strategy:feature"},
            ],
            ["Harbor", "Quickstart"],
            None,
        ),
        (
            "part_of_safeharbor_boundary",
            "Harbor ships Quickstart.",
            "Harbor and Quickstart were mentioned. SafeHarbor ships Quickstart.",
            [
                {"name": "Harbor", "kind": "product-strategy:product"},
                {"name": "Quickstart", "kind": "product-strategy:feature"},
            ],
            ["Harbor", "Quickstart"],
            None,
        ),
        (
            "reuse_refute_prefix",
            "Both Basic and Pro use the same SSO module.",
            "We refute that Both Basic and Pro use the same SSO module.",
            [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            ["Basic", "Pro", "SSO"],
            None,
        ),
        (
            "declared_refute_prefix",
            "SSO addresses Banks.",
            "We refute that SSO addresses Banks.",
            [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            ["SSO", "Banks"],
            {"addresses": (("product-strategy:feature", "product-strategy:customerSegment"),)},
        ),
    ])
    def test_exact_sentence_source_grounding_blocks_prefix_and_word_boundary_spoofs(
        self,
        case: str,
        content: str,
        source_turn: str,
        entities: list[dict[str, str]],
        about: list[str],
        declared: dict[str, tuple[tuple[str, str], ...]] | None,
    ) -> None:
        batch = {
            "entities": entities,
            "points": [{"content": content, "about_entities": about}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, declared=declared, source_turns=[source_turn])
        assert _edges(out) == set(), (case, out["decisions"])

    def test_directional_cue_requires_contiguous_multitoken_feature_span(self) -> None:
        entities = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "Cloud SSO", "kind": "product-strategy:feature"},
        ]
        bad = "Basic includes Cloud storage and SSO."
        out_bad = dispatch_connections({
            "entities": entities,
            "points": [{"content": bad, "quote": bad,
                        "about_entities": ["Basic", "Cloud SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[bad])
        assert _edges(out_bad) == set(), out_bad["decisions"]

        good = "Basic includes Cloud SSO."
        out_good = dispatch_connections({
            "entities": entities,
            "points": [{"content": good, "quote": good,
                        "about_entities": ["Basic", "Cloud SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[good])
        assert _edges(out_good) == {("Basic", "Cloud SSO")}, out_good["decisions"]

    def test_delivery_verb_requires_closed_object_prefix_before_feature(self) -> None:
        text = "Harbor ships Slack, then discusses Quickstart."
        batch = {
            "entities": [
                {"name": "Harbor", "kind": "product-strategy:product"},
                {"name": "Quickstart", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Harbor", "Quickstart"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, source_turns=[text])
        assert _edges(out) == set(), out["decisions"]

    @pytest.mark.parametrize("text", [
        "Basic reviews both options and Pro uses SSO.",
        "SSO is shared by Pro and documented by Basic.",
        "SSO used both Basic and Pro.",
        "Both Basic and Pro are inside SSO.",
    ])
    def test_band_reuse_rejects_mixed_subjects_mixed_passive_and_part_first_cues(
        self, text: str,
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "Pro", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, source_turns=[text])
        assert _edges(out) == set(), (text, out["decisions"])
        assert not any(d["band"] == "band_reuse" for d in out["decisions"])

    @pytest.mark.parametrize("later", [
        "Correction: it is not included in this plan.",
        "Only if upgraded. Basic pricing varies.",
        "It is not included. Only if upgraded.",
        "That is false.",
        "It's not included.",
        "It’s not included.",
        "It's excluded.",
        "That's not included.",
        "That's false.",
        "It's not true.",
        "They're not included.",
        "Not included.",
        "Not supported.",
        "No longer included.",
        "Not available.",
        "They are not included.",
        "Does not include it.",
    ])
    def test_retracted_modified_anaphor_split_sentence_and_falsity_route_to_chooser(
        self, later: str,
    ) -> None:
        import json as _json

        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch, source_turns=[intro, later])) == set(), later
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if later in prompt else "Basic"

        out = dispatch_connections(batch, source_turns=[intro, later], escalate=choose)
        assert _edges(out) == set() and len(calls) == 1, (later, calls)
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(later, ensure_ascii=False) in calls[0]

    def test_refute_blocks_containment_and_unrelated_demonstrative_np_does_not_leak(
        self,
    ) -> None:
        refute = "We refute that Basic includes SSO."
        out_refute = dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": refute, "quote": refute,
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[refute])
        assert _edges(out_refute) == set(), out_refute["decisions"]

        intro = "Basic includes SSO."
        unrelated = "This invoice does not include tax."
        calls: list[str] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str:
            if iid.startswith("part_of:"):
                calls.append(prompt)
            return NONE

        out_single = dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": unrelated, "quote": unrelated, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[intro, unrelated], escalate=spy)
        assert not calls, calls
        assert _edges(out_single) == {("Basic", "SSO")}, out_single["decisions"]

        calls.clear()
        dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": "Pro mentions SSO.", "quote": "Pro mentions SSO.",
                 "about_entities": ["Pro", "SSO"]},
                {"content": unrelated, "quote": unrelated, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[intro, "Pro mentions SSO.", unrelated], escalate=spy)
        assert calls and all(unrelated not in p for p in calls), calls

    def test_declared_singleton_rejects_possessive_modifier_and_lie_prefix(self) -> None:
        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        poss_text = "SSO addresses Acme's auditors."
        out_poss = dispatch_connections({
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Acme", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": poss_text, "quote": poss_text,
                        "about_entities": ["SSO", "Acme"]}],
            "events": [], "operators": [], "relations": [],
        }, declared=declared, source_turns=[poss_text])
        assert _edges(out_poss) == set(), out_poss["decisions"]

        lie_text = "It is a lie that SSO addresses Banks."
        out_lie = dispatch_connections({
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": lie_text, "quote": lie_text,
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }, declared=declared, source_turns=[lie_text])
        assert _edges(out_lie) == set(), out_lie["decisions"]

    @pytest.mark.parametrize("case,content,source_turn,entities,about,declared", [
        (
            "part_of_newline_refute",
            "Harbor ships Quickstart.",
            "We refute that\nHarbor ships Quickstart.",
            [
                {"name": "Harbor", "kind": "product-strategy:product"},
                {"name": "Quickstart", "kind": "product-strategy:feature"},
            ],
            ["Harbor", "Quickstart"],
            None,
        ),
        (
            "reuse_newline_refute",
            "Both Basic and Pro use the same SSO module.",
            "We refute that\nBoth Basic and Pro use the same SSO module.",
            [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            ["Basic", "Pro", "SSO"],
            None,
        ),
        (
            "declared_newline_refute",
            "SSO addresses Banks.",
            "We refute that\nSSO addresses Banks.",
            [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            ["SSO", "Banks"],
            {"addresses": (("product-strategy:feature", "product-strategy:customerSegment"),)},
        ),
    ])
    def test_newline_wrapped_prefix_does_not_ground_tail_sentence(
        self,
        case: str,
        content: str,
        source_turn: str,
        entities: list[dict[str, str]],
        about: list[str],
        declared: dict[str, tuple[tuple[str, str], ...]] | None,
    ) -> None:
        out = dispatch_connections({
            "entities": entities,
            "points": [{"content": content, "about_entities": about}],
            "events": [], "operators": [], "relations": [],
        }, declared=declared, source_turns=[source_turn])
        assert _edges(out) == set(), (case, out["decisions"])

    def test_possessive_scope_requires_leading_prefix_not_suffix_match(self) -> None:
        text = "SafeHarbor's Quickstart is a competitor to Harbor."
        out = dispatch_connections({
            "entities": [
                {"name": "Harbor", "kind": "product-strategy:product"},
                {"name": "SafeHarbor's Quickstart", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Harbor", "SafeHarbor's Quickstart"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[text])
        assert _edges(out) == set(), out["decisions"]

    def test_overlapping_container_spans_do_not_trigger_band_reuse(self) -> None:
        entities = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "Basic Pro", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        single_text = "Basic Pro uses the same SSO module."
        out_single = dispatch_connections({
            "entities": entities,
            "points": [{"content": single_text, "quote": single_text,
                        "about_entities": ["Basic", "Basic Pro", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[single_text])
        assert not any(d["band"] == "band_reuse" for d in out_single["decisions"]), (
            out_single["decisions"]
        )
        assert ("Basic", "SSO") not in _edges(out_single), out_single["decisions"]

        both_text = "Both Basic and Basic Pro use the same SSO module."
        out_both = dispatch_connections({
            "entities": entities,
            "points": [{"content": both_text, "quote": both_text,
                        "about_entities": ["Basic", "Basic Pro", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[both_text])
        assert _edges(out_both) == {("Basic", "SSO"), ("Basic Pro", "SSO")}, (
            out_both["decisions"]
        )
        sso_decisions = [d for d in out_both["decisions"] if d["family"] == "part_of" and d["dst"] == "SSO"]
        assert sso_decisions and all(d["band"] == "band_reuse" for d in sso_decisions)

    @pytest.mark.parametrize("text", [
        "A guide to SSO is shared by both Basic and Pro.",
        "SSO shared by both Basic and Pro.",
        "SSO is shared both Basic and Pro.",
        "Both Basic and Pro inside SSO.",
    ])
    def test_reuse_strict_passive_and_active_mutant_controls(self, text: str) -> None:
        out = dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "Pro", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[text])
        assert _edges(out) == set(), (text, out["decisions"])
        assert not any(d["band"] == "band_reuse" for d in out["decisions"])

    @pytest.mark.parametrize("later", [
        "No, it is not included.",
        "Not included.",
        "Really?",
        "Is it included?",
    ])
    def test_discourse_negator_bare_predicate_and_followup_question_source_turns(
        self, later: str,
    ) -> None:
        import json as _json

        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch, source_turns=[intro, later])) == set(), later
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if later in prompt else "Basic"

        out = dispatch_connections(batch, source_turns=[intro, later], escalate=choose)
        assert _edges(out) == set() and len(calls) == 1, (later, calls)
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(later, ensure_ascii=False) in calls[0]

    @pytest.mark.parametrize("unrelated", [
        "If payroll fails contact Jane.",
        "When does payroll close?",
    ])
    def test_unrelated_conditional_and_question_do_not_block_or_leak(
        self, unrelated: str,
    ) -> None:
        intro = "Basic includes SSO."
        calls: list[str] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str:
            if iid.startswith("part_of:"):
                calls.append(prompt)
            return NONE

        out_single = dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": unrelated, "quote": unrelated, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[intro, unrelated], escalate=spy)
        assert not calls, (unrelated, calls)
        assert _edges(out_single) == {("Basic", "SSO")}, out_single["decisions"]

        calls.clear()
        dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": "Pro mentions SSO.", "quote": "Pro mentions SSO.",
                 "about_entities": ["Pro", "SSO"]},
                {"content": unrelated, "quote": unrelated, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[intro, "Pro mentions SSO.", unrelated], escalate=spy)
        assert calls and all(unrelated not in p for p in calls), (unrelated, calls)

    @pytest.mark.parametrize("text", [
        "Basic includes Slack and we discuss SSO.",
        "Basic includes SSO sometimes.",
        "It is a lie that Basic includes SSO.",
        "It is a lie that SSO is part of Basic.",
        "It is a lie that Basic ships SSO.",
        "Unless disabled, Basic includes SSO.",
    ])
    def test_pronoun_clause_trailing_hedge_that_lie_and_conditional_prefix_blocked(
        self, text: str,
    ) -> None:
        out = dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[text])
        assert _edges(out) == set(), (text, out["decisions"])

    def test_conditional_prefix_blocks_declared_singleton(self) -> None:
        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        text = "If upgraded, SSO addresses Banks."
        out = dispatch_connections({
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }, declared=declared, source_turns=[text])
        assert _edges(out) == set(), out["decisions"]

    @pytest.mark.parametrize("case,text,entities,about,declared", [
        (
            "part_of_full_quote_newline_refute",
            "We refute that\nHarbor ships Quickstart.",
            [
                {"name": "Harbor", "kind": "product-strategy:product"},
                {"name": "Quickstart", "kind": "product-strategy:feature"},
            ],
            ["Harbor", "Quickstart"],
            None,
        ),
        (
            "reuse_full_quote_newline_refute",
            "We refute that\nBoth Basic and Pro use the same SSO module.",
            [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            ["Basic", "Pro", "SSO"],
            None,
        ),
        (
            "declared_full_quote_newline_refute",
            "We refute that\nSSO addresses Banks.",
            [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            ["SSO", "Banks"],
            {"addresses": (("product-strategy:feature", "product-strategy:customerSegment"),)},
        ),
    ])
    def test_full_quote_and_source_newline_refute_blocked(
        self,
        case: str,
        text: str,
        entities: list[dict[str, str]],
        about: list[str],
        declared: dict[str, tuple[tuple[str, str], ...]] | None,
    ) -> None:
        out = dispatch_connections({
            "entities": entities,
            "points": [{"content": text, "quote": text, "about_entities": about}],
            "events": [], "operators": [], "relations": [],
        }, declared=declared, source_turns=[text])
        assert _edges(out) == set(), (case, out["decisions"])

    @pytest.mark.parametrize("later", [
        "If purchased separately.",
        "If you upgrade.",
        "Correction: not included by default.",
        "No, it is not included by default.",
        "Is it included by default?",
    ])
    def test_conditional_fragments_elliptical_and_long_question_route_to_chooser(
        self, later: str,
    ) -> None:
        import json as _json

        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch, source_turns=[intro, later])) == set(), later
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if later in prompt else "Basic"

        out = dispatch_connections(batch, source_turns=[intro, later], escalate=choose)
        assert _edges(out) == set() and len(calls) == 1, (later, calls)
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(later, ensure_ascii=False) in calls[0]

    def test_declared_discourse_negated_pronoun_object_blocks_fast_path(self) -> None:
        import json as _json

        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        intro = "SSO addresses Banks."
        later = "No, it does not address them."
        batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(
            batch, declared=declared, source_turns=[intro, later],
        )) == set()
        calls: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("declared:"):
                return None
            calls.append(prompt)
            return NONE

        out = dispatch_connections(
            batch, declared=declared, source_turns=[intro, later], escalate=choose,
        )
        assert _edges(out) == set() and len(calls) == 1, calls
        assert _json.dumps(intro, ensure_ascii=False) in calls[0]
        assert _json.dumps(later, ensure_ascii=False) in calls[0]

    @pytest.mark.parametrize("unrelated", [
        "No payroll runs Friday.",
        "No, this invoice does not include tax.",
        "The payroll PIN is 1234. Is that true?",
    ])
    def test_unrelated_no_prefix_and_multisentence_question_do_not_leak(
        self, unrelated: str,
    ) -> None:
        intro = "Basic includes SSO."
        calls: list[str] = []

        def spy(iid: str, prompt: str, _offered: Any) -> str:
            if iid.startswith("part_of:"):
                calls.append(prompt)
            return NONE

        out_single = dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": unrelated, "quote": unrelated, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[intro, unrelated], escalate=spy)
        assert not calls, (unrelated, calls)
        assert _edges(out_single) == {("Basic", "SSO")}, out_single["decisions"]

        calls.clear()
        dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": "Pro mentions SSO.", "quote": "Pro mentions SSO.",
                 "about_entities": ["Pro", "SSO"]},
                {"content": unrelated, "quote": unrelated, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[intro, "Pro mentions SSO.", unrelated], escalate=spy)
        assert calls and all(unrelated not in p for p in calls), (unrelated, calls)

    def test_partially_overlapping_container_spans_do_not_trigger_band_reuse(self) -> None:
        entities = [
            {"name": "Basic Pro", "kind": "product-strategy:product"},
            {"name": "Pro Max", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        overlap_text = "Basic Pro Max uses the same SSO module."
        out_overlap = dispatch_connections({
            "entities": entities,
            "points": [{"content": overlap_text, "quote": overlap_text,
                        "about_entities": ["Basic Pro", "Pro Max", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[overlap_text])
        assert not any(d["band"] == "band_reuse" for d in out_overlap["decisions"]), (
            out_overlap["decisions"]
        )
        assert _edges(out_overlap) == set(), out_overlap["decisions"]

        both_text = "Both Basic Pro and Pro Max use the same SSO module."
        out_both = dispatch_connections({
            "entities": entities,
            "points": [{"content": both_text, "quote": both_text,
                        "about_entities": ["Basic Pro", "Pro Max", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[both_text])
        assert _edges(out_both) == {("Basic Pro", "SSO"), ("Pro Max", "SSO")}, (
            out_both["decisions"]
        )
        sso_decisions = [
            d for d in out_both["decisions"]
            if d["family"] == "part_of" and d["dst"] == "SSO"
        ]
        assert sso_decisions and all(d["band"] == "band_reuse" for d in sso_decisions)

    @pytest.mark.parametrize("text", [
        "It is a lie that in Basic, SSO is included.",
        "Basic includes Slack and I discuss SSO.",
        "Basic ships the feature that SSO uses.",
    ])
    def test_fronted_passive_complementizer_i_clause_and_delivery_that_blocked(
        self, text: str,
    ) -> None:
        out = dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[text])
        assert _edges(out) == set(), (text, out["decisions"])

    @pytest.mark.parametrize("text", [
        "Basic includes SSO, and SSO includes Basic.",
        "Basic includes SSO, and Basic has SSO as a competitor.",
    ])
    def test_multiclause_inverted_cue_and_non_containment_has_block_fast_path(
        self, text: str,
    ) -> None:
        out = dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }, source_turns=[text])
        assert _edges(out) == set(), (text, out["decisions"])

    def test_multi_parent_shared_part_resolves_both_parents(self) -> None:
        turns = [
            "Auth Service embeds Token Validator.",
            "API Gateway embeds Token Validator.",
        ]
        batch = {
            "entities": [
                {"name": "Token Validator", "kind": "product-strategy:component"},
                {"name": "Auth Service", "kind": "product-strategy:component"},
                {"name": "API Gateway", "kind": "product-strategy:component"},
            ],
            "points": [
                {"content": turns[0], "quote": turns[0],
                 "about_entities": ["Auth Service", "Token Validator"]},
                {"content": turns[1], "quote": turns[1],
                 "about_entities": ["API Gateway", "Token Validator"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        seen_prompts: list[tuple[str, list[str]]] = []

        def spy(iid: str, prompt: str, offered: Any) -> str:
            seen_prompts.append((iid, list(offered)))
            for cand in offered:
                if cand != NONE and f"{cand} embeds Token Validator." in prompt:
                    return cand
            return NONE

        out = dispatch_connections(batch, source_turns=turns, escalate=spy)
        assert _edges(out) == {
            ("Auth Service", "Token Validator"),
            ("API Gateway", "Token Validator"),
        }, out["decisions"]
        part_of_prompts = [p for p in seen_prompts if p[0] == "part_of:Token Validator"]
        assert part_of_prompts == [
            ("part_of:Token Validator", ["API Gateway", "none"]),
            ("part_of:Token Validator", ["Auth Service", "none"]),
        ], seen_prompts

    def test_cb10_cb42_cb43_hold_offline_and_route_to_chooser(self) -> None:
        cases = [
            (
                [{"name": "Launch Tier", "kind": "product-strategy:product"},
                 {"name": "SSO", "kind": "product-strategy:feature"}],
                [{"content": "Launch Tier includes SSO migration guides.",
                  "about_entities": ["Launch Tier", "SSO"]}],
                None,
            ),
            (
                [{"name": "Standard", "kind": "product-strategy:product"},
                 {"name": "Exports", "kind": "product-strategy:feature"}],
                [{"content": "Standard includes Exports.",
                  "about_entities": ["Standard", "Exports"]}],
                ["Standard includes Exports.",
                 "Only if they buy the compliance add-on."],
            ),
            (
                [{"name": "Standard", "kind": "product-strategy:product"},
                 {"name": "Exports", "kind": "product-strategy:feature"}],
                [{"content": "\"Standard includes Exports\" was an error in last month's deck.",
                  "about_entities": ["Standard", "Exports"]}],
                None,
            ),
        ]
        for entities, points, turns in cases:
            batch = {"entities": entities, "points": points,
                     "events": [], "operators": [], "relations": []}
            assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), points
            seen: list[str] = []

            def spy(iid: str, prompt: str, _offered: Any, _seen: list[str] = seen) -> str:
                _seen.append(prompt)
                return NONE

            out = dispatch_connections(batch, source_turns=turns, escalate=spy)
            assert _edges(out) == set() and seen, (points, out["decisions"])

    @pytest.mark.parametrize("private_turn", [
        "Different topic",
        "HR note: Alice's salary is $190k.",
        "Correction: payroll closes this Friday.",
        "The payroll PIN is 1234. Is that true?",
    ])
    def test_privacy_pins_never_leak_into_choice_passage(self, private_turn: str) -> None:
        from tortoise.connection_dispatch import _relevant_turns_for

        turns = ["Billing Service exposes Webhook API.", private_turn]
        relevant, extra = _relevant_turns_for(
            turns,
            ["Billing Service", "Webhook API"],
            other_entities=["Payroll"],
        )
        assert private_turn not in relevant and private_turn not in extra

    def test_r1_codex_privacy_and_waitlist_boundary(self) -> None:
        # Finding 1a: "Waitlist" must not match the "wait" continuation opener.
        batch_a = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        seen_a: list[str] = []

        def spy_a(iid: str, prompt: str, _offered: Any) -> str:
            if iid.startswith("part_of:"):
                seen_a.append(prompt)
            return NONE

        out_a = dispatch_connections(
            batch_a,
            source_turns=["Basic includes SSO.", "Waitlist for surgery: Alice."],
            escalate=spy_a,
        )
        assert _edges(out_a) == {("Basic", "SSO")} and not seen_a

        # Finding 1b: turn-index isolation blocks private turns repeating a follow-up substring
        # for both candidate-kind and non-candidate-kind registered entities.
        private_hr = "HR: Only if they buy the compliance add-on. Salary is $190k."
        for hr_kind in ("product-strategy:product", "product-strategy:customerSegment"):
            batch_b = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                    {"name": "HR", "kind": hr_kind},
                ],
                "points": [{"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                            "about_entities": ["Basic", "SSO"]}],
                "events": [], "operators": [], "relations": [],
            }
            seen_b: list[str] = []

            def spy_b(iid: str, prompt: str, _offered: Any, _seen: list[str] = seen_b) -> str:
                if iid.startswith("part_of:"):
                    _seen.append(prompt)
                return NONE

            dispatch_connections(
                batch_b,
                source_turns=[
                    "Basic includes SSO.",
                    "Only if they buy the compliance add-on.",
                    "New topic.",
                    private_hr,
                ],
                escalate=spy_b,
            )
            assert seen_b and all("Salary is $190k" not in p for p in seen_b), hr_kind

    def test_r1_codex_parent_only_correction_and_budget_boundary(self) -> None:
        import json as _json

        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        turns = ["Basic includes SSO.", "Basic excludes it."]
        assert _edges(dispatch_connections(batch, source_turns=turns)) == set()
        seen: list[str] = []

        def choose(iid: str, prompt: str, _offered: Any) -> str:
            if iid.startswith("part_of:"):
                seen.append(prompt)
                return NONE if "Basic excludes it." in prompt else "Basic"
            return NONE

        out = dispatch_connections(batch, source_turns=turns, escalate=choose)
        assert _edges(out) == set() and seen

        t = "Basic mentions SSO."
        e = "Basic excludes it. Basic "
        batch_m = {**batch, "points": [{"content": t, "quote": t,
                                        "about_entities": ["Basic", "SSO"]}]}
        for total_len, expect_called in ((2048, True), (2049, False)):
            tail = e + "x" * (total_len - len(_json.dumps(t) + "\n" + _json.dumps(e)))
            assert len(_json.dumps(t) + "\n" + _json.dumps(tail)) == total_len
            calls: list[str] = []

            def spy(iid: str, prompt: str, _offered: Any, _calls: list[str] = calls) -> str:
                if iid.startswith("part_of:"):
                    _calls.append(prompt)
                    return NONE if "Basic excludes it." in prompt else "Basic"
                return NONE

            res = dispatch_connections(batch_m, source_turns=[t, tail], escalate=spy)
            assert _edges(res) == set()
            assert bool(calls) is expect_called, (total_len, calls)
            if expect_called:
                assert "Basic excludes it." in calls[0]

    def test_r1_codex_source_contradictions_and_missing_retraction(self) -> None:
        # Finding 3: extracted sentence contradicted by actual source turn holds offline.
        p_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(
            p_batch, source_turns=["Basic includes SSO. SSO is excluded."])) == set()
        no_quote = {**p_batch, "points": [{"content": "Basic includes SSO.",
                                           "about_entities": ["Basic", "SSO"]}]}
        assert _edges(dispatch_connections(no_quote, source_turns=["Basic includes SSO?"])) == set()

        decl = {"addresses": (("product-strategy:feature", "product-strategy:customerSegment"),)}
        d_batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": "SSO addresses Banks.", "quote": "SSO addresses Banks.",
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(
            d_batch, declared=decl,
            source_turns=["SSO addresses Banks. Correction: SSO does not address Banks."],
        )) == set()

        # Finding 4: "Scratch that." missing from source_turns fails closed on both families.
        scratch = {"content": "Scratch that.", "quote": "Scratch that.", "about_entities": []}
        p_scr = {**p_batch, "points": [*p_batch["points"], scratch]}
        calls_p: list[str] = []
        assert _edges(dispatch_connections(
            p_scr, source_turns=["Basic includes SSO."],
            escalate=lambda iid, _p, _o: (calls_p.append(iid) or "Basic"),
        )) == set() and not calls_p

        d_scr = {**d_batch, "points": [*d_batch["points"], scratch]}
        calls_d: list[str] = []
        assert _edges(dispatch_connections(
            d_scr, declared=decl, source_turns=["SSO addresses Banks."],
            escalate=lambda iid, _p, _o: (calls_d.append(iid) or "addresses"),
        )) == set() and not calls_d

    def test_r1_codex_explicit_confirm_wired_for_part_of_and_declared(self) -> None:
        # Finding 5: dispatch_connections(..., decider=..., confirm=reject) must veto writes.
        def decider(items):
            return {i: offered[0] for i, _text, offered in items}, {"calls": 1}

        for batch, decl, turns in (
            (
                {
                    "entities": [
                        {"name": "Basic", "kind": "product-strategy:product"},
                        {"name": "SSO", "kind": "product-strategy:feature"},
                    ],
                    "points": [{"content": "Basic mentions SSO.", "quote": "Basic mentions SSO.",
                                "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                None,
                ["Basic mentions SSO."],
            ),
            (
                {
                    "entities": [
                        {"name": "SSO", "kind": "product-strategy:feature"},
                        {"name": "Banks", "kind": "product-strategy:customerSegment"},
                    ],
                    "points": [{"content": "SSO and Banks are mentioned.",
                                "quote": "SSO and Banks are mentioned.",
                                "about_entities": ["SSO", "Banks"]}],
                    "events": [], "operators": [], "relations": [],
                },
                {"addresses": (("product-strategy:feature", "product-strategy:customerSegment"),)},
                ["SSO and Banks are mentioned."],
            ),
        ):
            vetoed: list[str] = []

            def reject(iid: str, _t: str, _o: Any, _p: str, _v: list[str] = vetoed) -> str:
                _v.append(iid)
                return NONE

            out = dispatch_connections(
                batch, declared=decl, source_turns=turns, decider=decider, confirm=reject)
            assert _edges(out) == set() and vetoed

    def test_r1_codex_possessive_indirect_reuse_and_none_guards(self) -> None:
        from tortoise.connection_dispatch import containment_proposal_grounding

        # Finding 6: possessive-scoped entity with contested sentence holds offline.
        poss = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Basic's SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Basic's SSO is excluded.", "quote": "Basic's SSO is excluded.",
                        "about_entities": ["Basic", "Basic's SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(poss, source_turns=["Basic's SSO is excluded."])) == set()

        # Finding 7: indirect "consists of a guide to" and fronted denial hold offline.
        for text in (
            "Basic consists of a guide to SSO.",
            "Within Basic, SSO is unavailable.",
        ):
            b = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [{"content": text, "quote": text, "about_entities": ["Basic", "SSO"]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(b, source_turns=[text])) == set(), text

        # Finding 8: conditional/contradictory band_reuse holds offline.
        for text in (
            "Both Alpha and Beta include SSO when licensed.",
            "Both Alpha and Beta use the same SSO. SSO contains Alpha.",
        ):
            b = {
                "entities": [
                    {"name": "Alpha", "kind": "product-strategy:product"},
                    {"name": "Beta", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [{"content": text, "quote": text,
                            "about_entities": ["Alpha", "Beta", "SSO"]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(b, source_turns=[text])) == set(), text

        # Finding 11: multi-parent shared-part branch keeps eligible zero-shared Gamma.
        mp_turns = ["Alpha mentions SSO.", "Beta mentions SSO.", "Gamma includes SSO."]
        mp_batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "Gamma", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": mp_turns[0], "quote": mp_turns[0], "about_entities": ["Alpha", "SSO"]},
                {"content": mp_turns[1], "quote": mp_turns[1], "about_entities": ["Beta", "SSO"]},
                {"content": mp_turns[2], "quote": mp_turns[2], "about_entities": ["SSO"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        mp_out = dispatch_connections(
            mp_batch, source_turns=mp_turns,
            escalate=lambda _iid, _p, offered: "Gamma" if "Gamma" in offered else NONE,
        )
        assert _edges(mp_out) == {("Gamma", "SSO")}, mp_out["decisions"]

        # Finding 12: reserved candidate name `None` holds before deterministic fast path.
        none_batch = {
            "entities": [
                {"name": "None", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "None includes SSO.", "quote": "None includes SSO.",
                        "about_entities": ["None", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(none_batch, source_turns=["None includes SSO."])) == set()

        # Finding 13: same-kind commercial verb `offers` does not bind containment.
        sk_decl = {"hasPart": (("product-strategy:product", "product-strategy:product"),)}
        sk_batch = {
            "entities": [
                {"name": "Marketplace", "kind": "product-strategy:product"},
                {"name": "Widget", "kind": "product-strategy:product"},
            ],
            "points": [{"content": "Marketplace offers Widget for sale.",
                        "quote": "Marketplace offers Widget for sale.",
                        "about_entities": ["Marketplace", "Widget"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(
            sk_batch, declared=sk_decl,
            source_turns=["Marketplace offers Widget for sale."])) == set()
        assert containment_proposal_grounding(
            sk_batch, src="Marketplace", dst="Widget", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:product",
        )["grounded"] is False

        # Finding 14: >6-token contested anaphoric item without source_turns holds offline.
        ex_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                {"content": "Basic excludes it from every plan worldwide.",
                 "quote": "Basic excludes it from every plan worldwide.",
                 "about_entities": ["Basic"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(ex_batch)) == set()

    def test_r2_codex_privacy_followups_zero_shared_trailing_and_guards(self) -> None:
        import json as _json

        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding

        # Finding 1: untagged follow-up quotes must not substring-match unrelated private turns.
        followup = "Only if they buy the compliance add-on."
        private = "HR: Only if they buy the compliance add-on. Salary is $190k."
        p_turns = ["Basic includes SSO.", followup, "New topic.", private]
        p_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                {"content": followup, "quote": followup, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        }
        p_calls: list[str] = []
        p_out = dispatch_connections(
            p_batch, source_turns=p_turns,
            escalate=lambda _iid, prompt, _o: (p_calls.append(prompt) or NONE),
        )
        assert _edges(p_out) == set() and len(p_calls) == 1, (p_out["decisions"], p_calls)
        assert _json.dumps(followup, ensure_ascii=False) in p_calls[0]
        assert "Salary is $190k" not in p_calls[0]

        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        d_turns = ["SSO addresses Banks.", followup, "New topic.", private]
        d_batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [
                {"content": "SSO addresses Banks.", "quote": "SSO addresses Banks.",
                 "about_entities": ["SSO", "Banks"]},
                {"content": followup, "quote": followup, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        }
        d_calls: list[str] = []
        d_out = dispatch_connections(
            d_batch, declared=declared, source_turns=d_turns,
            escalate=lambda _iid, prompt, _o: (d_calls.append(prompt) or NONE),
        )
        assert _edges(d_out) == set() and len(d_calls) == 1, (d_out["decisions"], d_calls)
        assert _json.dumps(followup, ensure_ascii=False) in d_calls[0]
        assert "Salary is $190k" not in d_calls[0]

        # Finding 2: private follow-ups must not leak; explicit denials must hold & escalate.
        f2_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        for private_turn in (
            "Actually, Alice's salary is $190k.",
            "It is included. My salary is $190k.",
        ):
            leak_calls: list[str] = []
            out = dispatch_connections(
                f2_batch, source_turns=["Basic includes SSO.", private_turn],
                escalate=lambda _iid, prompt, _o, _c=leak_calls: (_c.append(prompt) or NONE),
            )
            assert not leak_calls, (private_turn, leak_calls)
            assert _edges(out) == {("Basic", "SSO")}, (private_turn, out["decisions"])

        for denial_turn in (
            "It is not included in any plan.",
            "It was removed last week.",
        ):
            assert _edges(dispatch_connections(
                f2_batch, source_turns=["Basic includes SSO.", denial_turn])) == set(), denial_turn
            esc_calls: list[str] = []
            out = dispatch_connections(
                f2_batch, source_turns=["Basic includes SSO.", denial_turn],
                escalate=lambda _iid, prompt, _o, _c=esc_calls: (_c.append(prompt) or NONE),
            )
            assert _edges(out) == set() and len(esc_calls) == 1, (denial_turn, esc_calls)
            assert _json.dumps("Basic includes SSO.", ensure_ascii=False) in esc_calls[0]
            assert _json.dumps(denial_turn, ensure_ascii=False) in esc_calls[0]

        # Finding 3: zero-shared parent mentioned in evidence keeps its anaphoric correction.
        g_turns = [
            "Alpha mentions SSO.", "Beta mentions SSO.",
            "Gamma includes SSO.", "Gamma excludes it.",
        ]
        g_batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "Gamma", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": g_turns[0], "quote": g_turns[0], "about_entities": ["Alpha", "SSO"]},
                {"content": g_turns[1], "quote": g_turns[1], "about_entities": ["Beta", "SSO"]},
                {"content": g_turns[2], "quote": g_turns[2], "about_entities": ["SSO"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        g_calls: list[str] = []
        dispatch_connections(
            g_batch, source_turns=g_turns,
            escalate=lambda iid, prompt, _o: (
                g_calls.append(prompt) or NONE if iid == "part_of:SSO" else NONE
            ),
        )
        assert g_calls and all("Gamma excludes it." in p for p in g_calls), g_calls

        # Finding 4: shorter extracted quote must not defeat trailing unanchored sentence protection.
        for label, batch_obj, full_turn, kw in (
            (
                "part_of",
                {
                    "entities": [
                        {"name": "Basic", "kind": "product-strategy:product"},
                        {"name": "SSO", "kind": "product-strategy:feature"},
                    ],
                    "points": [{"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                                "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                "Basic includes SSO. Sort of.",
                {},
            ),
            (
                "declared",
                {
                    "entities": [
                        {"name": "SSO", "kind": "product-strategy:feature"},
                        {"name": "Banks", "kind": "product-strategy:customerSegment"},
                    ],
                    "points": [{"content": "SSO addresses Banks.", "quote": "SSO addresses Banks.",
                                "about_entities": ["SSO", "Banks"]}],
                    "events": [], "operators": [], "relations": [],
                },
                "SSO addresses Banks. Sort of.",
                {"declared": declared},
            ),
            (
                "band_reuse",
                {
                    "entities": [
                        {"name": "Alpha", "kind": "product-strategy:product"},
                        {"name": "Beta", "kind": "product-strategy:product"},
                        {"name": "SSO", "kind": "product-strategy:feature"},
                    ],
                    "points": [{"content": "Both Alpha and Beta include SSO.",
                                "quote": "Both Alpha and Beta include SSO.",
                                "about_entities": ["Alpha", "Beta", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                "Both Alpha and Beta include SSO. Sort of.",
                {},
            ),
        ):
            assert _edges(dispatch_connections(
                batch_obj, source_turns=[full_turn], **kw)) == set(), label
            t_calls: list[str] = []
            dispatch_connections(
                batch_obj, source_turns=[full_turn],
                escalate=lambda _iid, prompt, _o, _c=t_calls: (_c.append(prompt) or NONE),
                **kw,
            )
            assert any(full_turn in p for p in t_calls), (label, t_calls)

        # Finding 5: indirect objects and unresolved trailing conditions hold offline.
        for bad_text, ents in (
            (
                "Basic includes troubleshooting OAuth and SSO.",
                [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
            ),
            (
                "Enterprise Suite includes troubleshooting Mail and Docs.",
                [
                    {"name": "Enterprise Suite", "kind": "product-strategy:product"},
                    {"name": "Mail", "kind": "product-strategy:product"},
                    {"name": "Docs", "kind": "product-strategy:product"},
                ],
            ),
            (
                "SSO is part of Basic when licensed.",
                [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
            ),
        ):
            b = {
                "entities": ents,
                "points": [{"content": bad_text, "quote": bad_text,
                            "about_entities": [e["name"] for e in ents]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(b, source_turns=[bad_text])) == set(), bad_text
        cond_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "SSO is part of Basic when licensed.",
                        "quote": "SSO is part of Basic when licensed.",
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert containment_proposal_grounding(
            cond_batch, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False
        decl_cond = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": "SSO addresses Banks when licensed.",
                        "quote": "SSO addresses Banks when licensed.",
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(
            decl_cond, declared=declared,
            source_turns=["SSO addresses Banks when licensed."])) == set()

        # Finding 6: possessive-scoped entity with unavailable/canceled predicate holds offline.
        for bad_poss in ("Basic's SSO is unavailable.", "Basic's SSO was canceled."):
            pb = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "Basic's SSO", "kind": "product-strategy:feature"},
                ],
                "points": [{"content": bad_poss, "quote": bad_poss,
                            "about_entities": ["Basic", "Basic's SSO"]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(pb, source_turns=[bad_poss])) == set(), bad_poss

        # Finding 8: explicitly unconfirmed decider without confirmer holds part_of & declared.
        class _StaticModel:
            model = "fake"
            last_cost_usd = None
            last_prompt_tokens = 1
            last_completion_tokens = 1
            last_route = "fake"

            def __init__(self, reply: str):
                self._reply = reply

            def complete(self, **_kw: Any) -> str:
                return self._reply

        u_decider = llm_choice.as_decider(_StaticModel("Basic"), confirm_on_write=False)
        u_out = dispatch_connections(
            {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [{"content": "Basic mentions SSO.", "quote": "Basic mentions SSO.",
                            "about_entities": ["Basic", "SSO"]}],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=["Basic mentions SSO."],
            decider=u_decider,
        )
        assert _edges(u_out) == set(), u_out["decisions"]
        assert any(
            (d.get("choice") or {}).get("decider_declined_confirm") is True
            for d in u_out["decisions"]
        ), u_out["decisions"]

        # Finding 11: `band_reuse` must not admit reserved `None` outside the first 5 candidates.
        six_text = "Both Alpha and None include SSO."
        six_ents = [
            {"name": name, "kind": "product-strategy:product"}
            for name in ("Alpha", "Bravo", "Charlie", "Delta", "Echo", "None")
        ] + [{"name": "SSO", "kind": "product-strategy:feature"}]
        six_out = dispatch_connections(
            {
                "entities": six_ents,
                "points": [{"content": six_text, "quote": six_text,
                            "about_entities": [e["name"] for e in six_ents]}],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=[six_text],
        )
        assert ("None", "SSO") not in _edges(six_out), six_out["decisions"]

    def test_r3_codex_privacy_clauses_unicode_budget_and_grounding(self) -> None:
        import json as _json

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            MAX_ESCALATE_CALLS_PER_CAPTURE,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }

        # Finding 1: unrelated private follow-ups must not leak on either family.
        for bad_follow in (
            "They may disclose Alice's salary.",
            "It was a mistake to reveal her salary of \u20b9190000.",
        ):
            p_calls: list[str] = []
            p_out = dispatch_connections(
                {
                    "entities": [
                        {"name": "Basic", "kind": "product-strategy:product"},
                        {"name": "SSO", "kind": "product-strategy:feature"},
                    ],
                    "points": [{"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                                "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                source_turns=["Basic includes SSO.", bad_follow],
                escalate=lambda _i, p, _o, _c=p_calls: (_c.append(p) or NONE),
            )
            assert not p_calls and _edges(p_out) == {("Basic", "SSO")}, (bad_follow, p_calls)
            d_calls: list[str] = []
            d_out = dispatch_connections(
                {
                    "entities": [
                        {"name": "SSO", "kind": "product-strategy:feature"},
                        {"name": "Banks", "kind": "product-strategy:customerSegment"},
                    ],
                    "points": [{"content": "SSO addresses Banks.", "quote": "SSO addresses Banks.",
                                "about_entities": ["SSO", "Banks"]}],
                    "events": [], "operators": [], "relations": [],
                },
                declared=declared,
                source_turns=["SSO addresses Banks.", bad_follow],
                escalate=lambda _i, p, _o, _c=d_calls: (_c.append(p) or NONE),
            )
            assert not d_calls and _edges(d_out) == {("SSO", "Banks")}, (bad_follow, d_calls)

        # Finding 2: numeric/currency denials veto offline writes without leaking currency.
        for fam_label, batch_obj, intro, kw in (
            (
                "part_of",
                {
                    "entities": [
                        {"name": "Basic", "kind": "product-strategy:product"},
                        {"name": "SSO", "kind": "product-strategy:feature"},
                    ],
                    "points": [{"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                                "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                "Basic includes SSO.",
                {},
            ),
            (
                "declared",
                {
                    "entities": [
                        {"name": "SSO", "kind": "product-strategy:feature"},
                        {"name": "Banks", "kind": "product-strategy:customerSegment"},
                    ],
                    "points": [{"content": "SSO addresses Banks.", "quote": "SSO addresses Banks.",
                                "about_entities": ["SSO", "Banks"]}],
                    "events": [], "operators": [], "relations": [],
                },
                "SSO addresses Banks.",
                {"declared": declared},
            ),
        ):
            t_num = "It is not included. It was removed in 2025."
            assert _edges(dispatch_connections(batch_obj, source_turns=[intro, t_num], **kw)) == set()
            n_calls: list[str] = []
            n_out = dispatch_connections(
                batch_obj, source_turns=[intro, t_num],
                escalate=lambda _i, p, _o, _c=n_calls: (_c.append(p) or NONE), **kw,
            )
            assert _edges(n_out) == set() and len(n_calls) == 1, (fam_label, n_calls)
            assert _json.dumps(t_num, ensure_ascii=False) in n_calls[0]
            for cur_turn in (
                "It is not included unless you pay $10.",
                "Only if they pay \u20ac20.",
            ):
                assert _edges(dispatch_connections(
                    batch_obj, source_turns=[intro, cur_turn], **kw)) == set()
                c_calls: list[str] = []
                c_out = dispatch_connections(
                    batch_obj, source_turns=[intro, cur_turn],
                    escalate=lambda _i, p, _o, _c=c_calls: (_c.append(p) or NONE), **kw,
                )
                assert _edges(c_out) == set(), (fam_label, cur_turn, c_calls)

        # Finding 3: candidate-only unrelated private turns must not leak into part_of:SSO.
        f3_calls: list[str] = []
        dispatch_connections(
            {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "Pro", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [
                    {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                     "about_entities": ["Basic", "SSO"]},
                    {"content": "Pro payroll was canceled. Alice earns $190k.",
                     "quote": "Pro payroll was canceled. Alice earns $190k.",
                     "about_entities": ["Pro"]},
                ],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=[
                "Basic includes SSO.",
                "New topic.",
                "Pro payroll was canceled. Alice earns $190k.",
                "Basic submitted its payroll. Alice earns $190k.",
            ],
            escalate=lambda iid, p, _o: (
                f3_calls.append(p) or NONE if iid == "part_of:SSO" else NONE
            ),
        )
        assert all("Alice earns" not in p and "$190k" not in p for p in f3_calls), f3_calls

        # Finding 4: indirect prepositional phrase in batch entities must not bypass coord check.
        f4_text = "Basic includes a guide to OAuth and SSO."
        f4_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "guide to OAuth", "kind": "product-strategy:feature"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": f4_text, "quote": f4_text,
                        "about_entities": ["Basic", "guide to OAuth", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        f4_out = dispatch_connections(f4_batch, source_turns=[f4_text])
        assert _edges(f4_out) == {("Basic", "guide to OAuth")}, f4_out["decisions"]
        assert containment_proposal_grounding(
            f4_batch, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False

        # Finding 5: unresolved modifiers and relative denials hold offline.
        for bad_text, ents, is_decl in (
            ("Basic includes SSO module when licensed.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ], False),
            ("Enterprise Suite includes Mail and Docs when licensed.", [
                {"name": "Enterprise Suite", "kind": "product-strategy:product"},
                {"name": "Mail", "kind": "product-strategy:product"},
                {"name": "Docs", "kind": "product-strategy:product"},
            ], False),
            ("Basic includes SSO, which we deny.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ], False),
            ("SSO is part of Basic, which we deny.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ], False),
            ("SSO addresses Banks, which we deny.", [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ], True),
        ):
            b = {
                "entities": ents,
                "points": [{"content": bad_text, "quote": bad_text,
                            "about_entities": [e["name"] for e in ents]}],
                "events": [], "operators": [], "relations": [],
            }
            out = dispatch_connections(
                b, source_turns=[bad_text], **({"declared": declared} if is_decl else {}),
            )
            assert _edges(out) == set(), (bad_text, out["decisions"])
            if "when licensed" in bad_text:
                assert containment_proposal_grounding(
                    b, src=ents[0]["name"], dst=ents[1]["name"], predicate="hasPart",
                    src_kind=ents[0]["kind"], dst_kind=ents[1]["kind"],
                )["grounded"] is False

        # Finding 6: inverted negation and indirect/qualified anaphoric forms hold offline.
        for bad_text in (
            "We deny that within Basic, SSO is included.",
            "A guide to SSO is part of it.",
            "SSO is part of it when licensed.",
        ):
            b = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [{"content": bad_text, "quote": bad_text,
                            "about_entities": ["Basic", "SSO"]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(b, source_turns=[bad_text])) == set(), bad_text
            if "within Basic" in bad_text:
                assert containment_proposal_grounding(
                    b, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False

        # Finding 7: possessive guards + T-same-name-different-parent WITH source_turns.
        for bad_poss in (
            "Basic's SSO is passwordless when licensed.",
            "Basic's SSO is scrapped.",
            "Basic's SSO was scrapped.",
            "Basic's SSO is nonexistent.",
        ):
            pb = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "Basic's SSO", "kind": "product-strategy:feature"},
                ],
                "points": [{"content": bad_poss, "quote": bad_poss,
                            "about_entities": ["Basic", "Basic's SSO"]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(pb, source_turns=[bad_poss])) == set(), bad_poss
        tsame = _tier("T-same-name-different-parent")
        tsame_turns = [p["content"] for p in tsame["points"]]
        assert _edges(dispatch_connections(tsame, source_turns=tsame_turns)) == {
            ("Alpha", "Alpha's login"), ("Beta", "Beta's login"),
        }

        # Finding 8: full-width question marks hold offline on all 4 shapes.
        for fw_text, ents, kw in (
            ("SSO is part of Basic\uff1f", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ], {}),
            ("SSO addresses Banks\uff1f", [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ], {"declared": declared}),
            ("Both Alpha and Beta include SSO\uff1f", [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ], {}),
            ("Basic's SSO is passwordless\uff1f", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Basic's SSO", "kind": "product-strategy:feature"},
            ], {}),
        ):
            fb = {
                "entities": ents,
                "points": [{"content": fw_text, "quote": fw_text,
                            "about_entities": [e["name"] for e in ents]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(fb, source_turns=[fw_text], **kw)) == set(), fw_text

        # Finding 9 & Finding 13 trailing-turn controls: anchored past/qualifying tails hold offline.
        for full_turn, quote_only, ents, kw in (
            ("Basic includes SSO. SSO used to be included.", "Basic includes SSO.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ], {}),
            ("Both Alpha and Beta include SSO. SSO used to be included.",
             "Both Alpha and Beta include SSO.", [
                 {"name": "Alpha", "kind": "product-strategy:product"},
                 {"name": "Beta", "kind": "product-strategy:product"},
                 {"name": "SSO", "kind": "product-strategy:feature"},
             ], {}),
            ("Basic includes SSO. Subject to approval.", "Basic includes SSO.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ], {}),
            ("SSO addresses Banks. Subject to approval.", "SSO addresses Banks.", [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ], {"declared": declared}),
        ):
            for q in (full_turn, quote_only):
                tb = {
                    "entities": ents,
                    "points": [{"content": q, "quote": q,
                                "about_entities": [e["name"] for e in ents]}],
                    "events": [], "operators": [], "relations": [],
                }
                assert _edges(dispatch_connections(tb, source_turns=[full_turn], **kw)) == set(), (
                    full_turn, q,
                )

        # Finding 11: NLI vocabulary product names still run grounded Stage-2 confirmation.
        class _SeqModel:
            model = "fake"
            last_cost_usd = None
            last_prompt_tokens = 1
            last_completion_tokens = 1
            last_route = "fake"

            def __init__(self, replies: list[str]):
                self._replies = list(replies)
                self.calls: list[dict] = []

            def complete(self, **kw: Any) -> str:
                self.calls.append(kw)
                return self._replies.pop(0) if self._replies else ""

        nli_names = ("contradiction", "replacement", "entailment", "neutral")
        nli_batch = {
            "entities": [
                {"name": n, "kind": "product-strategy:product"} for n in nli_names
            ] + [{"name": "SSO", "kind": "product-strategy:feature"}],
            "points": [{"content": "All mention SSO.", "quote": "All mention SSO.",
                        "about_entities": [*nli_names, "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        m_unconf = _SeqModel(["neutral"])
        out_unconf = dispatch_connections(
            nli_batch, source_turns=["All mention SSO."],
            escalate=llm_choice.as_escalate(model=m_unconf, confirm_on_write=False),
        )
        assert _edges(out_unconf) == set(), out_unconf["decisions"]
        m_dec = _SeqModel(["neutral"] * 3)
        out_dec = dispatch_connections(
            nli_batch, source_turns=["All mention SSO."],
            decider=llm_choice.as_decider(model=m_dec, confirm_on_write=False),
        )
        assert _edges(out_dec) == set(), out_dec["decisions"]

        # Finding 12: internally confirmed escalate calls charge against shared budget.
        feats = [f"Feat{i}" for i in range(16)]
        b_text = "Basic mentions " + ", ".join(feats) + "."
        m_budget = _SeqModel(
            ["Basic", "REASON: explicitly stated.\nLABEL: Basic"] * 20
        )
        b_out = dispatch_connections(
            {
                "entities": [{"name": "Basic", "kind": "product-strategy:product"}]
                + [{"name": f, "kind": "product-strategy:feature"} for f in feats],
                "points": [{"content": b_text, "quote": b_text,
                            "about_entities": ["Basic", *feats]}],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=[b_text],
            escalate=llm_choice.as_escalate(model=m_budget),
        )
        assert len(m_budget.calls) <= MAX_ESCALATE_CALLS_PER_CAPTURE, len(m_budget.calls)
        assert b_out["stats"]["escalate_budget_exhausted"] is True

        # Finding 13: tagged non-endpoint exact-match isolation, duplicate Correction, source-only Gamma.
        comp_quote = "Compliance review note."
        hr_turn = "HR: Compliance review note. Salary is $190k."
        for kw, ents, intro in (
            ({}, [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ], "Basic includes SSO."),
            ({"declared": declared}, [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ], "SSO addresses Banks."),
        ):
            t_calls: list[str] = []
            dispatch_connections(
                {
                    "entities": ents,
                    "points": [
                        {"content": intro, "quote": intro,
                         "about_entities": [e["name"] for e in ents]},
                        {"content": comp_quote, "quote": comp_quote,
                         "about_entities": [ents[0]["name"]]},
                    ],
                    "events": [], "operators": [], "relations": [],
                },
                source_turns=[intro, comp_quote, "New topic.", hr_turn],
                escalate=lambda _i, p, _o, _c=t_calls: (_c.append(p) or NONE),
                **kw,
            )
            assert all("Salary is $190k" not in p for p in t_calls), t_calls

        dup_corr = "Correction: that was withdrawn."
        assert _edges(dispatch_connections({
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                {"content": dup_corr, "quote": dup_corr, "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [],
        })) == set()

        sg_calls: list[str] = []
        dispatch_connections(
            {
                "entities": [
                    {"name": "Alpha", "kind": "product-strategy:product"},
                    {"name": "Beta", "kind": "product-strategy:product"},
                    {"name": "Gamma", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [
                    {"content": "Alpha mentions SSO.", "quote": "Alpha mentions SSO.",
                     "about_entities": ["Alpha", "SSO"]},
                    {"content": "Beta mentions SSO.", "quote": "Beta mentions SSO.",
                     "about_entities": ["Beta", "SSO"]},
                ],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=[
                "Alpha mentions SSO.", "Beta mentions SSO.",
                "Gamma includes SSO.", "Gamma excludes it.",
            ],
            escalate=lambda iid, p, _o: (
                sg_calls.append(p) or NONE if iid == "part_of:SSO" else NONE
            ),
        )
        assert sg_calls and all("Gamma excludes it." in p for p in sg_calls), sg_calls

        # Pre-existing grounding gap: separate contradicting EDUs fail grounding.
        contra_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                {"content": "Basic excludes SSO.", "quote": "Basic excludes SSO.",
                 "about_entities": ["Basic", "SSO"]},
            ],
            "events": [], "operators": [], "relations": [
                {"src": "Basic", "dst": "SSO", "predicate": "hasPart"},
            ],
        }
        assert containment_proposal_grounding(
            contra_batch, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False
        _grounded_batch, g_receipt = _ground_model_containment_proposals(contra_batch)
        assert g_receipt.get("containment_kept", 0) == 0, g_receipt


class TestRound4ArchitecturalGuards:
    """Round 4 Codex regression tests + 8 surviving-mutation discriminators."""

    @staticmethod
    def _pf_batch(text: str, *, about: list[str] | None = None, quote: str | None = None) -> dict:
        return {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{
                "content": text,
                "quote": text if quote is None else quote,
                "about_entities": ["Basic", "SSO"] if about is None else about,
            }],
            "events": [], "operators": [], "relations": [],
        }

    @staticmethod
    def _declared() -> dict[str, tuple[tuple[str, str], ...]]:
        return {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
            "targets": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }

    @staticmethod
    def _seg_batch(text: str) -> dict:
        return {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": text, "quote": text, "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }

    @pytest.mark.parametrize("later", [
        "It is not included. Payroll closes Friday.",
        "Payroll closes Friday. It is not included.",
    ])
    def test_mixed_sentence_followup_is_veto_only_zero_leak(self, later: str) -> None:
        from tortoise import llm_choice

        class _RecModel:
            model = "fake"
            last_cost_usd = None
            last_prompt_tokens = 1
            last_completion_tokens = 1
            last_route = "fake"

            def __init__(self) -> None:
                self.prompts: list[str] = []

            def complete(self, **kw: Any) -> str:
                self.prompts.append(str(kw.get("user") or ""))
                return "none"

        pf_batch = {
            **self._pf_batch("Basic includes SSO."),
            "entities": [
                *self._pf_batch("Basic includes SSO.")["entities"],
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
        }
        seg_batch = {
            **self._seg_batch("SSO addresses Banks."),
            "entities": [
                *self._seg_batch("SSO addresses Banks.")["entities"],
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
        }
        for batch, intro, kw in (
            (pf_batch, "Basic includes SSO.", {}),
            (seg_batch, "SSO addresses Banks.", {"declared": self._declared()}),
        ):
            assert _edges(dispatch_connections(batch, source_turns=[intro, later], **kw)) == set()
            m = _RecModel()
            out = dispatch_connections(
                batch, source_turns=[intro, later],
                escalate=llm_choice.as_escalate(model=m), **kw,
            )
            assert _edges(out) == set(), (later, out["decisions"])
            assert not any(
                "Source passage:" in p and "Payroll closes Friday" not in p
                and ("Element (potential part): SSO" in p or "SSO (product-strategy:feature) -> Banks" in p)
                for p in m.prompts
            ), m.prompts
            target_prompts = [
                p for p in m.prompts
                if "Element (potential part): SSO" in p or "SSO (product-strategy:feature) -> Banks" in p
            ]
            assert target_prompts == [], (later, target_prompts)
            assert all("Payroll closes Friday" not in p for p in target_prompts), target_prompts

    @pytest.mark.parametrize("followup,secret", [
        ("They canceled Alice's salary increase of CHF 190000.", "CHF 190000"),
        ("It was wrong about their salary of USD 190k.", "USD 190k"),
    ])
    def test_unrelated_private_object_never_reaches_chooser(
        self, followup: str, secret: str,
    ) -> None:
        from tortoise import llm_choice

        class _RecModel:
            model = "fake"
            last_cost_usd = None
            last_prompt_tokens = 1
            last_completion_tokens = 1
            last_route = "fake"

            def __init__(self) -> None:
                self.prompts: list[str] = []

            def complete(self, **kw: Any) -> str:
                self.prompts.append(str(kw.get("user") or ""))
                return "Basic" if len(self.prompts) == 1 else "REASON: ok.\nLABEL: none"

        for batch, intro, kw in (
            (self._pf_batch("Basic includes SSO."), "Basic includes SSO.", {}),
            (self._seg_batch("SSO addresses Banks."), "SSO addresses Banks.",
             {"declared": self._declared()}),
        ):
            m = _RecModel()
            dispatch_connections(
                batch, source_turns=[intro, followup],
                escalate=llm_choice.as_escalate(model=m), **kw,
            )
            assert all(secret not in p and "Alice" not in p for p in m.prompts), m.prompts

    def test_anchoring_and_item_selection_enforce_final_disclosure_gate(self) -> None:
        from tortoise import llm_choice

        class _RecModel:
            model = "fake"
            last_cost_usd = None
            last_prompt_tokens = 1
            last_completion_tokens = 1
            last_route = "fake"

            def __init__(self) -> None:
                self.prompts: list[str] = []

            def complete(self, **kw: Any) -> str:
                self.prompts.append(str(kw.get("user") or ""))
                return "none"

        def _choice_prompts(prompts: list[str]) -> list[str]:
            return [p for p in prompts if "Source passage:" in p]

        # 2a: shorter quote anchoring a contested turn still vetoes offline.
        b_short = self._pf_batch("Basic includes SSO.")
        b_short["points"].append({
            "content": "Basic excludes it.",
            "quote": "Basic excludes it.",
            "about_entities": ["Basic"],
        })
        m1 = _RecModel()
        out1 = dispatch_connections(
            b_short,
            source_turns=["Basic includes SSO.", "Basic excludes it. Alice earns $190k."],
            escalate=llm_choice.as_escalate(model=m1),
        )
        assert _edges(out1) == set(), out1["decisions"]

        # 2b: tagged follow-up containing entitlement restriction vetoes offline on both P and D.
        for batch, intro, kw in (
            (self._pf_batch("Basic includes SSO."), "Basic includes SSO.", {}),
            (self._seg_batch("SSO addresses Banks."), "SSO addresses Banks.",
             {"declared": self._declared()}),
        ):
            batch["points"].append({
                "content": "Only if they pay €20.",
                "quote": "Only if they pay €20.",
                "about_entities": ["SSO"],
            })
            m2 = _RecModel()
            out2 = dispatch_connections(
                batch, source_turns=[intro, "Only if they pay €20."],
                escalate=llm_choice.as_escalate(model=m2), **kw,
            )
            assert _edges(out2) == set(), out2["decisions"]

        # 2c: without source_turns, safe content with contesting quote still vetoes offline.
        for batch, kw in (
            (self._pf_batch("Basic includes SSO."), {}),
            (self._seg_batch("SSO addresses Banks."), {"declared": self._declared()}),
        ):
            batch["points"].append({
                "content": "It is not included.",
                "quote": "My salary is $190k.",
                "about_entities": [],
            })
            m3 = _RecModel()
            out3 = dispatch_connections(
                batch, escalate=llm_choice.as_escalate(model=m3), **kw,
            )
            assert _edges(out3) == set(), out3["decisions"]

    @pytest.mark.parametrize("shape,followup", [
        ("pf", "It is not included in my plan."),
        ("pf", "Basic excludes it from my plan."),
        ("dec", "It does not address them in my plan."),
        ("pf", "It is not included: you must upgrade."),
        ("pf", "We deny that."),
        ("pf", "It used to be included."),
    ])
    def test_privacy_and_formatting_never_suppress_denial_veto(
        self, shape: str, followup: str,
    ) -> None:
        if shape == "pf":
            batch = self._pf_batch("Basic includes SSO.")
            intro = "Basic includes SSO."
            kw: dict[str, Any] = {}
        else:
            batch = self._seg_batch("SSO addresses Banks.")
            intro = "SSO addresses Banks."
            kw = {"declared": self._declared()}
        out = dispatch_connections(batch, source_turns=[intro, followup], **kw)
        assert _edges(out) == set(), (shape, followup, out["decisions"])

    @pytest.mark.parametrize("neg", ["Basic excludes them.", "Basic doesn't include them."])
    def test_them_anaphor_agrees_between_grounding_and_dispatch(self, neg: str) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Alerts", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes Alerts.", "quote": "Basic includes Alerts.",
                 "about_entities": ["Basic", "Alerts"]},
                {"content": neg, "quote": neg, "about_entities": ["Basic"]},
            ],
            "events": [], "operators": [], "relations": [
                {"src": "Basic", "dst": "Alerts", "predicate": "hasPart"},
            ],
        }
        _gb, receipt = _ground_model_containment_proposals(batch)
        assert receipt.get("containment_kept", 0) == 0, receipt
        out = dispatch_connections(batch, source_turns=["Basic includes Alerts.", neg])
        assert _edges(out) == set(), (neg, out["decisions"])

    @pytest.mark.parametrize("second_edu", [
        "Basic forbids SSO.",
        "Basic prohibits SSO.",
        "SSO used to be included.",
        "SSO is included when licensed.",
    ])
    def test_separate_edu_grounding_refuses_contradiction_and_qualification(
        self, second_edu: str,
    ) -> None:
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                {"content": second_edu, "quote": second_edu,
                 "about_entities": ["Basic", "SSO"]},
            ],
            "events": [], "operators": [], "relations": [
                {"src": "Basic", "dst": "SSO", "predicate": "hasPart"},
            ],
        }
        assert containment_proposal_grounding(
            batch, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False, second_edu
        _gb, receipt = _ground_model_containment_proposals(batch)
        assert receipt.get("containment_kept", 0) == 0, (second_edu, receipt)

    def test_separate_edu_grounding_keeps_basic_when_different_parent_excluded(self) -> None:
        from tortoise.connection_dispatch import containment_proposal_grounding

        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                {"content": "Pro excludes SSO.", "quote": "Pro excludes SSO.",
                 "about_entities": ["Pro", "SSO"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        res = containment_proposal_grounding(
            batch, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )
        assert res["grounded"] is True, res

    @pytest.mark.parametrize("text", [
        "Basic has SSO as a feature when licensed.",
        "Basic includes SSO as part of its backlog.",
        "Basic includes SSO, which applies when licensed.",
        "The hypothetical feature inside Basic is SSO.",
        "The proposed feature inside it is SSO.",
    ])
    def test_open_grammatical_paths_reject_qualified_or_hypothetical_containment(
        self, text: str,
    ) -> None:
        batch = self._pf_batch(text)
        out = dispatch_connections(batch, source_turns=[text])
        assert _edges(out) == set(), (text, out["decisions"])

    @pytest.mark.parametrize("text", [
        "Basic's SSO is secure: it is not included.",
        "Basic's SSO is secure: it never shipped.",
        "Basic's SSO is gone.",
        "Basic's SSO is fully scrapped.",
    ])
    def test_possessive_anaphoric_subclause_and_absence_predicates_hold(
        self, text: str,
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Basic's SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "Basic's SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(batch, source_turns=[text])
        assert _edges(out) == set(), (text, out["decisions"])

    @pytest.mark.parametrize("full_turn,quote_only,use_source_turns", [
        ("Both Alpha and Beta include SSO. SSO is restricted to Pro.",
         "Both Alpha and Beta include SSO. SSO is restricted to Pro.", True),
        ("Both Alpha and Beta include SSO. SSO is restricted to Pro.",
         "Both Alpha and Beta include SSO.", True),
        ("Both Alpha and Beta include SSO. SSO is restricted to Pro.",
         "Both Alpha and Beta include SSO. SSO is restricted to Pro.", False),
        ("Both Alpha and Beta include SSO. SSO requires a paid upgrade.",
         "Both Alpha and Beta include SSO. SSO requires a paid upgrade.", True),
        ("Both Alpha and Beta include SSO. SSO requires a paid upgrade.",
         "Both Alpha and Beta include SSO.", True),
        ("Both Alpha and Beta include SSO. SSO requires a paid upgrade.",
         "Both Alpha and Beta include SSO. SSO requires a paid upgrade.", False),
        ("Both Alpha and Beta used SSO.", "Both Alpha and Beta used SSO.", True),
        ("SSO was shared by both Alpha and Beta.",
         "SSO was shared by both Alpha and Beta.", True),
    ])
    def test_reuse_rejects_restrictions_and_past_tense(
        self, full_turn: str, quote_only: str, use_source_turns: bool,
    ) -> None:
        batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": quote_only, "quote": quote_only,
                        "about_entities": ["Alpha", "Beta", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        kw = {"source_turns": [full_turn]} if use_source_turns else {}
        out = dispatch_connections(batch, **kw)
        assert _edges(out) == set(), (full_turn, quote_only, use_source_turns, out["decisions"])

    @pytest.mark.parametrize("use_source_turns", [False, True])
    def test_reuse_sibling_forbids_vetoes(self, use_source_turns: bool) -> None:
        batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Both Alpha and Beta include SSO.",
                 "quote": "Both Alpha and Beta include SSO.",
                 "about_entities": ["Alpha", "Beta", "SSO"]},
                {"content": "Beta forbids it.", "quote": "Beta forbids it.",
                 "about_entities": ["Beta"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        kw = ({"source_turns": ["Both Alpha and Beta include SSO.", "Beta forbids it."]}
              if use_source_turns else {})
        assert _edges(dispatch_connections(batch, **kw)) == set()

    def test_full_width_negation_and_unicode_question_marks_hold(self) -> None:
        # Full-width ＮＯ negation.
        for text, ents, kw in (
            ("Basic includes \uff2e\uff2f SSO.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ], {}),
            ("SSO addresses \uff2e\uff2f Banks.", [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ], {"declared": self._declared()}),
            ("Both Alpha and Beta include \uff2e\uff2f SSO.", [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ], {}),
        ):
            b = {
                "entities": ents,
                "points": [{"content": text, "quote": text,
                            "about_entities": [e["name"] for e in ents]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(b, source_turns=[text], **kw)) == set(), text

        # Unicode question marks ⁈, ⁇, ﹖ across all 4 shapes.
        for qm in ("\u2048", "\u2047", "\ufe56"):
            for text, ents, kw in (
                (f"SSO is part of Basic{qm}", [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ], {}),
                (f"SSO addresses Banks{qm}", [
                    {"name": "SSO", "kind": "product-strategy:feature"},
                    {"name": "Banks", "kind": "product-strategy:customerSegment"},
                ], {"declared": self._declared()}),
                (f"Both Alpha and Beta include SSO{qm}", [
                    {"name": "Alpha", "kind": "product-strategy:product"},
                    {"name": "Beta", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ], {}),
                (f"Basic's SSO is passwordless{qm}", [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "Basic's SSO", "kind": "product-strategy:feature"},
                ], {}),
            ):
                b = {
                    "entities": ents,
                    "points": [{"content": text, "quote": text,
                                "about_entities": [e["name"] for e in ents]}],
                    "events": [], "operators": [], "relations": [],
                }
                assert _edges(dispatch_connections(b, source_turns=[text], **kw)) == set(), text

    @pytest.mark.parametrize("tier_name", [
        "T-easy", "T-cross-sentence", "T-cross-paragraph",
        "T-portfolio-reuse", "T-same-name-different-parent",
    ])
    @pytest.mark.parametrize("with_source_turns", [False, True])
    def test_acceptance_tiers_with_and_without_source_turns(
        self, tier_name: str, with_source_turns: bool,
    ) -> None:
        batch = _tier(tier_name)
        kw = ({"source_turns": [p["content"] for p in batch["points"]]}
              if with_source_turns else {})
        out = dispatch_connections(batch, **kw)
        assert _edges(out) == TIERS[tier_name]["expect"]["edges"], (
            tier_name, with_source_turns, out["decisions"],
        )

    # ── 8 surviving-mutation discriminators + positive controls (Finding 14) ──

    def test_mutant_exact_part_anchor_tagged_sso_does_not_leak_hr_salary(self) -> None:
        comp_quote = "It is not included."
        hr_turn = "HR: It is not included. Salary is $190k."
        calls: list[str] = []
        dispatch_connections(
            {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [
                    {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                     "about_entities": ["Basic", "SSO"]},
                    {"content": comp_quote, "quote": comp_quote, "about_entities": ["SSO"]},
                ],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=["Basic includes SSO.", comp_quote, "New topic.", hr_turn],
            escalate=lambda iid, p, _o: (
                calls.append(p) or NONE if iid == "part_of:SSO" else NONE
            ),
        )
        assert len(calls) == 1, calls
        assert "It is not included." in calls[0], calls[0]
        assert "Salary is $190k" not in calls[0], calls[0]

    def test_mutant_candidate_only_currency_is_veto_only_zero_prompt(self) -> None:
        calls: list[str] = []
        out = dispatch_connections(
            {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [
                    {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                     "about_entities": ["Basic", "SSO"]},
                    {"content": "Basic excludes it unless you pay $50.",
                     "quote": "Basic excludes it unless you pay $50.",
                     "about_entities": ["Basic"]},
                ],
                "events": [], "operators": [], "relations": [],
            },
            escalate=lambda iid, p, _o: (calls.append(p) or NONE if iid == "part_of:SSO" else NONE),
        )
        assert _edges(out) == set(), out["decisions"]

    def test_mutant_declared_pending_approval_holds_offline(self) -> None:
        singleton = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        out = dispatch_connections(
            self._seg_batch("SSO addresses Banks pending approval."),
            source_turns=["SSO addresses Banks pending approval."],
            declared=singleton,
        )
        assert _edges(out) == set(), out["decisions"]

    def test_mutant_rel_clause_first_token_we_question_holds_offline(self) -> None:
        text = "Basic includes SSO, which we question."
        assert _edges(dispatch_connections(self._pf_batch(text), source_turns=[text])) == set()

    def test_mutant_inverted_subject_doubt_clause_holds_offline(self) -> None:
        text = "We doubt that within Basic, SSO is included."
        assert _edges(dispatch_connections(self._pf_batch(text), source_turns=[text])) == set()

    def test_mutant_reuse_trailing_used_to_be_included_without_source_turns(self) -> None:
        text = "Both Alpha and Beta include SSO. SSO used to be included."
        out = dispatch_connections({
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Alpha", "Beta", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        })
        assert _edges(out) == set(), out["decisions"]

    def test_mutant_grounding_reverse_edu_refused(self) -> None:
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                {"content": "SSO includes Basic.", "quote": "SSO includes Basic.",
                 "about_entities": ["Basic", "SSO"]},
            ],
            "events": [], "operators": [], "relations": [
                {"src": "Basic", "dst": "SSO", "predicate": "hasPart"},
            ],
        }
        assert containment_proposal_grounding(
            batch, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False
        _gb, receipt = _ground_model_containment_proposals(batch)
        assert receipt.get("containment_kept", 0) == 0, receipt

    def test_mutant_grounding_untagged_followup_edu_refused(self) -> None:
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                {"content": "It is not included.", "quote": "It is not included.",
                 "about_entities": []},
            ],
            "events": [], "operators": [], "relations": [
                {"src": "Basic", "dst": "SSO", "predicate": "hasPart"},
            ],
        }
        assert containment_proposal_grounding(
            batch, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False
        _gb, receipt = _ground_model_containment_proposals(batch)
        assert receipt.get("containment_kept", 0) == 0, receipt

    @pytest.mark.parametrize("dup_corr", [
        "Correction: that was withdrawn.",
        "Correction: that was withdrawn in 2025.",
    ])
    def test_duplicate_correction_routes_to_chooser_with_passage(self, dup_corr: str) -> None:
        import json as _json

        calls: list[str] = []
        out = dispatch_connections(
            {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [
                    {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                     "about_entities": ["Basic", "SSO"]},
                    {"content": dup_corr, "quote": dup_corr, "about_entities": []},
                ],
                "events": [], "operators": [], "relations": [],
            },
            escalate=lambda iid, p, _o: (calls.append(p) or NONE if iid == "part_of:SSO" else NONE),
        )
        assert _edges(out) == set() and len(calls) == 1, (dup_corr, calls)
        assert _json.dumps(dup_corr, ensure_ascii=False) in calls[0], calls[0]

    def test_round4_plan_review_adversarial_polishes(self) -> None:
        from tortoise import llm_choice

        class _RecModel:
            model = "fake"
            last_cost_usd = None
            last_prompt_tokens = 1
            last_completion_tokens = 1
            last_route = "fake"

            def __init__(self) -> None:
                self.prompts: list[str] = []

            def complete(self, **kw: Any) -> str:
                self.prompts.append(str(kw.get("user") or ""))
                return "none"

        # 1. Candidate-only sentence naming endpoint + registered unrelated entity is veto-only.
        m = _RecModel()
        pf_with_payroll = {
            **self._pf_batch("Basic includes SSO."),
            "entities": [
                *self._pf_batch("Basic includes SSO.")["entities"],
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
        }
        out_payroll = dispatch_connections(
            pf_with_payroll,
            source_turns=["Basic includes SSO.", "Basic excludes it. Payroll closes Friday."],
            escalate=llm_choice.as_escalate(model=m),
        )
        assert _edges(out_payroll) == set()
        sso_prompts = [
            p for p in m.prompts
            if "Source passage:" in p and "Element (potential part): SSO" in p
        ]
        assert sso_prompts == [], sso_prompts
        assert all("Payroll" not in p for p in sso_prompts), sso_prompts

        # 2. "Correction: we deny that." vetoes uniformly.
        out_corr = dispatch_connections(
            self._pf_batch("Basic includes SSO."),
            source_turns=["Basic includes SSO.", "Correction: we deny that."],
        )
        assert _edges(out_corr) == set(), out_corr["decisions"]

        # 3. Relative clause with non-"when" qualifier ("until licensed") holds offline.
        rel_text = "Basic includes SSO, which lowers latency until licensed."
        assert _edges(dispatch_connections(self._pf_batch(rel_text), source_turns=[rel_text])) == set()

        # 4. Elliptical colon denial on possessive entity holds offline.
        poss_text = "Basic's SSO is secure: not included."
        poss_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Basic's SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": poss_text, "quote": poss_text,
                        "about_entities": ["Basic", "Basic's SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(poss_batch, source_turns=[poss_text])) == set()


class TestRound5ArchitecturalGuards:
    """Round 5 Codex regression tests + all 8 dispatch surviving-mutation discriminators."""

    @staticmethod
    def _pf_batch(text: str, *, about: list[str] | None = None, quote: str | None = None) -> dict:
        return {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{
                "content": text,
                "quote": text if quote is None else quote,
                "about_entities": ["Basic", "SSO"] if about is None else about,
            }],
            "events": [], "operators": [], "relations": [],
        }

    @staticmethod
    def _seg_batch(text: str) -> dict:
        return {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": text, "quote": text, "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }

    @staticmethod
    def _declared() -> dict[str, tuple[tuple[str, str], ...]]:
        return {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
            "targets": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }

    @staticmethod
    def _rec_model(reply: str = "none") -> Any:
        class _RecModel:
            model = "fake"
            last_cost_usd = None
            last_prompt_tokens = 1
            last_completion_tokens = 1
            last_route = "fake"

            def __init__(self) -> None:
                self.prompts: list[str] = []

            def complete(self, **kw: Any) -> str:
                self.prompts.append(str(kw.get("user") or ""))
                return reply

        return _RecModel()

    @staticmethod
    def _choice_prompts(prompts: list[str]) -> list[str]:
        return [p for p in prompts if "Source passage:" in p]

    @pytest.mark.parametrize("unrelated", [
        "They canceled the payroll transfer.",
        "It was wrong about our salary.",
    ])
    def test_mutant_transitive_and_wrong_about_guards_kill(self, unrelated: str) -> None:
        from tortoise import llm_choice

        m = self._rec_model()
        out = dispatch_connections(
            self._pf_batch("Basic includes SSO."),
            source_turns=["Basic includes SSO.", unrelated],
            escalate=llm_choice.as_escalate(model=m),
        )
        # Round 64: no unrelated-object guessing exemption; fail closed to Stage-3 review.
        assert _edges(out) == set(), (unrelated, out["decisions"])
        prompts = self._choice_prompts(m.prompts)
        assert len(prompts) == 1 and unrelated in prompts[0], prompts

    # ── F3: passive denials, coordinated denials, double-colon Correction ──

    @pytest.mark.parametrize("followup", [
        "It was removed due to cost.",
        "It is excluded unless you pay.",
        "It is not included and we removed access.",
        "It has been discontinued since April.",
        "Correction: it is not included: you must upgrade.",
    ])
    def test_f3_passive_coordinated_and_double_colon_denials_hold(
        self, followup: str,
    ) -> None:
        from tortoise.connection_dispatch import containment_proposal_grounding

        pf = self._pf_batch("Basic includes SSO.")
        out_pf = dispatch_connections(pf, source_turns=["Basic includes SSO.", followup])
        assert _edges(out_pf) == set(), (followup, out_pf["decisions"])

        pf_two = {
            **pf,
            "points": [
                *pf["points"],
                {"content": followup, "quote": followup, "about_entities": []},
            ],
        }
        assert containment_proposal_grounding(
            pf_two, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False, followup

        if followup.startswith("Correction:"):
            seg = self._seg_batch("SSO addresses Banks.")
            out_seg = dispatch_connections(
                seg, source_turns=["SSO addresses Banks.", followup], declared=self._declared(),
            )
            assert _edges(out_seg) == set(), (followup, out_seg["decisions"])

    # ── F4: true grammatical subject in grounding and dispatch ──

    @pytest.mark.parametrize("second_edu", [
        "It now excludes SSO.",
        "It explicitly excludes SSO.",
    ])
    def test_f4_adverb_before_exclude_does_not_bypass_grounding(self, second_edu: str) -> None:
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                {"content": second_edu, "quote": second_edu, "about_entities": ["Basic", "SSO"]},
            ],
            "events": [], "operators": [], "relations": [
                {"src": "Basic", "dst": "SSO", "predicate": "hasPart"},
            ],
        }
        assert containment_proposal_grounding(
            batch, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False, second_edu
        _gb, receipt = _ground_model_containment_proposals(batch)
        assert receipt.get("containment_kept", 0) == 0, receipt

    def test_f4_grounding_consistency_banks_tagged_followup_and_combined_other_parent(self) -> None:
        from tortoise.connection_dispatch import containment_proposal_grounding

        # Adding Banks entity must not flip "SSO is not included for Banks." to kept.
        b_banks = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                {"content": "SSO is not included for Banks.",
                 "quote": "SSO is not included for Banks.",
                 "about_entities": ["SSO", "Banks"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert containment_proposal_grounding(
            b_banks, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False

        # Tagging "It is not included." with ["SSO"] must still refuse grounding.
        b_tagged = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.",
                 "about_entities": ["Basic", "SSO"]},
                {"content": "It is not included.", "quote": "It is not included.",
                 "about_entities": ["SSO"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert containment_proposal_grounding(
            b_tagged, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False

        # Combined single EDU "Basic includes SSO. Pro excludes SSO." preserves Basic -> SSO.
        b_comb = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Pro", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{
                "content": "Basic includes SSO. Pro excludes SSO.",
                "quote": "Basic includes SSO. Pro excludes SSO.",
                "about_entities": ["Basic", "Pro", "SSO"],
            }],
            "events": [], "operators": [], "relations": [],
        }
        assert containment_proposal_grounding(
            b_comb, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is True

    # ── F5: preceding restrictions + strict reuse continuations + sibling killer ──

    @pytest.mark.parametrize("full_turn,quote_only,reuse_case", [
        ("SSO is included when licensed. Basic includes SSO.", "Basic includes SSO.", False),
        ("SSO is included when licensed. Both Alpha and Beta include SSO.",
         "Both Alpha and Beta include SSO.", True),
        ("SSO is exclusive to Pro. Both Alpha and Beta include SSO.",
         "SSO is exclusive to Pro. Both Alpha and Beta include SSO.", True),
        ("SSO requires a paid upgrade. Both Alpha and Beta include SSO.",
         "SSO requires a paid upgrade. Both Alpha and Beta include SSO.", True),
        ("Both Alpha and Beta include SSO. Both withdrew SSO.",
         "Both Alpha and Beta include SSO. Both withdrew SSO.", True),
        ("Both Alpha and Beta include SSO. SSO is shared exclusively by Pro and Premium.",
         "Both Alpha and Beta include SSO. SSO is shared exclusively by Pro and Premium.", True),
    ])
    def test_f5_preceding_restrictions_and_reuse_continuations_hold(
        self, full_turn: str, quote_only: str, reuse_case: bool,
    ) -> None:
        ents = (
            [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ]
            if reuse_case
            else [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ]
        )
        batch = {
            "entities": ents,
            "points": [{"content": quote_only, "quote": quote_only,
                        "about_entities": [e["name"] for e in ents]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch, source_turns=[full_turn])) == set(), full_turn

    def test_mutant_reuse_sibling_paid_upgrade_without_source_turns(self) -> None:
        batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": "Both Alpha and Beta include SSO.",
                 "quote": "Both Alpha and Beta include SSO.",
                 "about_entities": ["Alpha", "Beta", "SSO"]},
                {"content": "SSO requires a paid upgrade.",
                 "quote": "SSO requires a paid upgrade.",
                 "about_entities": ["SSO"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch)) == set()

    # ── F6: qualified relative clauses and historical composed of ──

    @pytest.mark.parametrize("text", [
        "Basic includes SSO, which also requires a paid upgrade.",
        "Basic includes SSO, which works when you pay.",
        "Basic includes SSO, which costs extra.",
        "Basic includes SSO, which works when licensed.",
        "Basic was composed of SSO.",
    ])
    def test_f6_qualified_rel_clauses_and_past_tense_composed_of_hold(self, text: str) -> None:
        from tortoise.connection_dispatch import containment_proposal_grounding

        b = self._pf_batch(text)
        assert _edges(dispatch_connections(b, source_turns=[text])) == set(), text
        assert containment_proposal_grounding(
            b, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False, text

    # ── F7: possessive elliptical and never-becomes withdrawals ──

    @pytest.mark.parametrize("text,expect_edges", [
        ("Basic's SSO is secure: never included.", set()),
        ("Basic's SSO is secure: removed last year.", set()),
        ("Basic's SSO is secure: it never becomes available.", set()),
        ("Basic's SSO is secure: it never stores passwords.", {("Basic", "Basic's SSO")}),
    ])
    def test_f7_possessive_colon_continuations(
        self, text: str, expect_edges: set[tuple[str, str]],
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Basic's SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": text, "quote": text,
                        "about_entities": ["Basic", "Basic's SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(batch, source_turns=[text])) == expect_edges, text

    # ── F8: Unicode invisible-split/compatibility negations & symbol/SMP question marks ──

    def test_f8_unicode_negations_and_symbol_smp_question_marks_hold(self) -> None:
        for neg in ("N\u200bO", "N\u2060O", "\U0001d649\U0001d64a", "\u24c3\u24c4"):
            for text, ents, kw in (
                (f"Basic includes {neg} SSO.", [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ], {}),
                (f"SSO addresses {neg} Banks.", [
                    {"name": "SSO", "kind": "product-strategy:feature"},
                    {"name": "Banks", "kind": "product-strategy:customerSegment"},
                ], {"declared": self._declared()}),
                (f"Both Alpha and Beta include {neg} SSO.", [
                    {"name": "Alpha", "kind": "product-strategy:product"},
                    {"name": "Beta", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ], {}),
            ):
                b = {
                    "entities": ents,
                    "points": [{"content": text, "quote": text,
                                "about_entities": [e["name"] for e in ents]}],
                    "events": [], "operators": [], "relations": [],
                }
                assert _edges(dispatch_connections(b, source_turns=[text], **kw)) == set(), text

        for qm in ("\u2753", "\u2754", "\u2e18", "\U00011143"):
            for text, ents, kw in (
                (f"SSO is part of Basic{qm}", [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ], {}),
                (f"SSO addresses Banks{qm}", [
                    {"name": "SSO", "kind": "product-strategy:feature"},
                    {"name": "Banks", "kind": "product-strategy:customerSegment"},
                ], {"declared": self._declared()}),
                (f"Both Alpha and Beta include SSO{qm}", [
                    {"name": "Alpha", "kind": "product-strategy:product"},
                    {"name": "Beta", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ], {}),
                (f"Basic's SSO is passwordless{qm}", [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "Basic's SSO", "kind": "product-strategy:feature"},
                ], {}),
            ):
                b = {
                    "entities": ents,
                    "points": [{"content": text, "quote": text,
                                "about_entities": [e["name"] for e in ents]}],
                    "events": [], "operators": [], "relations": [],
                }
                assert _edges(dispatch_connections(b, source_turns=[text], **kw)) == set(), text

    # ── Round 6: veto symmetry, rel clauses, possessive never, zero, VS16 ──

    def test_round6_veto_symmetry_rel_clause_possessive_zero_and_variation_selectors(self) -> None:
        intro = "Basic includes SSO."
        for followup in (
            "It is not included, so we removed access.",
            "Correction: one detail: it is not included.",
            "It was in fact permanently removed from sale.",
            "It requires a paid upgrade.",
        ):
            out = dispatch_connections(
                self._pf_batch(intro), source_turns=[intro, followup],
            )
            assert _edges(out) == set(), (followup, out["decisions"])

        for text, ents in (
            ("Basic includes SSO. SSO requires a paid upgrade.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ]),
            ("Basic includes SSO. SSO costs extra.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ]),
            ("Both Alpha and Beta include SSO. Both charge extra for SSO.", [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ]),
            ("SSO costs extra. Both Alpha and Beta include SSO.", [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ]),
            ("Basic includes SSO, which works when you subscribe.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ]),
            ("Basic includes SSO, which users must buy.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ]),
            ("Basic's SSO is secure: it never comes with the plan.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Basic's SSO", "kind": "product-strategy:feature"},
            ]),
            ("Basic includes 0 SSO.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ]),
            ("Basic includes N\ufe0fO SSO.", [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ]),
        ):
            b = {
                "entities": ents,
                "points": [{"content": text, "quote": text,
                            "about_entities": [e["name"] for e in ents]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(b, source_turns=[text])) == set(), text

    # ── Round 7: entitlement, Payroll veto, grounding, Unicode zero, units ──

    def test_round7_entitlement_privacy_grounding_unicode_zero_and_units(self) -> None:
        from tortoise import llm_choice

        intro = "Basic includes SSO."
        # P1 #2: "requires" alone without entitlement noun must not disclose unrelated private followup.
        m_med = self._rec_model()
        out_med = dispatch_connections(
            self._pf_batch(intro),
            source_turns=[intro, "It requires their medical records."],
            escalate=llm_choice.as_escalate(model=m_med),
        )
        assert self._choice_prompts(m_med.prompts) == [], m_med.prompts
        assert all("medical" not in p for p in m_med.prompts), m_med.prompts
        assert _edges(out_med) == {("Basic", "SSO")}, out_med["decisions"]

        # P1 #3: unrelated registered entity in second sentence must not suppress denial in first sentence.
        for batch, first_turn, kw, expect_ok in (
            (
                {
                    "entities": [
                        {"name": "Basic", "kind": "product-strategy:product"},
                        {"name": "SSO", "kind": "product-strategy:feature"},
                        {"name": "Payroll", "kind": "product-strategy:feature"},
                    ],
                    "points": [{"content": intro, "quote": intro,
                                "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                intro, {}, {("Basic", "SSO")},
            ),
            (
                {
                    "entities": [
                        {"name": "SSO", "kind": "product-strategy:feature"},
                        {"name": "Banks", "kind": "product-strategy:customerSegment"},
                        {"name": "Payroll", "kind": "product-strategy:feature"},
                    ],
                    "points": [{"content": "SSO addresses Banks.", "quote": "SSO addresses Banks.",
                                "about_entities": ["SSO", "Banks"]}],
                    "events": [], "operators": [], "relations": [],
                },
                "SSO addresses Banks.",
                {"declared": {"addresses": (("product-strategy:feature", "product-strategy:customerSegment"),)}},
                {("SSO", "Banks")},
            ),
        ):
            m_mix = self._rec_model()
            out_mix = dispatch_connections(
                batch,
                source_turns=[first_turn, "It is not included. Payroll closes Friday."],
                escalate=llm_choice.as_escalate(model=m_mix), **kw,
            )
            assert _edges(out_mix) == set(), out_mix["decisions"]
            target_prompts = [
                p for p in self._choice_prompts(m_mix.prompts)
                if "Element (potential part): SSO" in p
                or "SSO (product-strategy:feature) -> Banks" in p
            ]
            assert target_prompts == [], target_prompts
            # Denial naming Payroll directly stays scoped to Payroll (does not block Basic->SSO / SSO->Banks).
            out_scoped = dispatch_connections(
                batch, source_turns=[first_turn, "Payroll is not included."], **kw,
            )
            assert _edges(out_scoped) == expect_ok, out_scoped["decisions"]

        # P1 #4: entitlement restrictions hold across grounding, separate batch items, and possessive colon.
        sep_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": "SSO requires a paid upgrade.", "quote": "SSO requires a paid upgrade.",
                 "about_entities": ["SSO"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert containment_proposal_grounding(
            sep_batch, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False
        assert _edges(dispatch_connections(sep_batch)) == set()
        poss_req = "Basic's SSO is secure: it requires a paid upgrade."
        poss_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "Basic's SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": poss_req, "quote": poss_req,
                        "about_entities": ["Basic", "Basic's SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(poss_batch, source_turns=[poss_req])) == set()

        # P2 #6: conditional relative clause with "when requested".
        rel_text = "Basic includes SSO, which customers receive when requested by an administrator."
        rel_batch = self._pf_batch(rel_text)
        assert _edges(dispatch_connections(rel_batch, source_turns=[rel_text])) == set()
        assert containment_proposal_grounding(
            rel_batch, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False

        # P2 #7: Unicode decimal zeros blocked; version 2.0 still allowed.
        for zero_ch in ("\u0660", "\u0966"):
            zt = f"Basic includes {zero_ch} SSO."
            assert _edges(dispatch_connections(self._pf_batch(zt), source_turns=[zt])) == set(), zt
        vt = "Basic 2.0 includes SSO."
        assert _edges(dispatch_connections(self._pf_batch(vt), source_turns=[vt])) == {("Basic", "SSO")}

        # P2 #8: benign unit measurements (ms, %, percent) reach chooser cleanly.
        for unit_followup in (
            "SSO is not included. The response time is 20 ms.",
            "SSO is not included. The drop is 25%.",
            "SSO is not included. The drop is 25 percent.",
        ):
            m_u = self._rec_model()
            dispatch_connections(
                self._pf_batch(intro),
                source_turns=[intro, unit_followup],
                escalate=llm_choice.as_escalate(model=m_u),
            )
            assert len(self._choice_prompts(m_u.prompts)) == 1, (unit_followup, m_u.prompts)

    # ── Round 8: disclosure allowlist, ISO 4217, scoped vetoes, entitlement, tagged offline, prose, zeros ──

    def test_round8_disclosure_iso_veto_entitlement_tagged_and_prose(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding

        intro = "Basic includes SSO."
        singleton_decl = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }

        # Message-level isolation: unrelated registered entity in colon, coordinated, or
        # candidate-only clause never suppresses veto and never leaks into Stage-3 prompts.
        payroll_pf = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        payroll_decl = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "SSO addresses Banks.", "quote": "SSO addresses Banks.",
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        for followup in (
            "It is not included. Payroll closes Friday.",
            "It is not included. Payroll: Friday.",
            "It is not included and Payroll closes Friday.",
            "It is not included, Payroll closes Friday.",
            "It is not included (Payroll closes Friday).",
            "Basic excludes it. Payroll closes Friday.",
            "Basic excludes it: Payroll closes Friday.",
            "Basic excludes it (Payroll closes Friday).",
        ):
            m_p = self._rec_model()
            out_p = dispatch_connections(
                payroll_pf, source_turns=[intro, followup],
                escalate=llm_choice.as_escalate(model=m_p),
            )
            assert _edges(out_p) == set(), (followup, out_p["decisions"])
            sso_prompts = [p for p in self._choice_prompts(m_p.prompts) if "Element (potential part): SSO" in p]
            assert sso_prompts == [], (followup, sso_prompts)
            assert all("Payroll" not in p for p in sso_prompts), (followup, sso_prompts)
            if "Basic" not in followup:
                m_d = self._rec_model()
                out_d = dispatch_connections(
                    payroll_decl, source_turns=["SSO addresses Banks.", followup],
                    escalate=llm_choice.as_escalate(model=m_d), declared=singleton_decl,
                )
                assert _edges(out_d) == set(), (followup, out_d["decisions"])
                decl_prompts = [
                    p for p in self._choice_prompts(m_d.prompts)
                    if "SSO (product-strategy:feature) -> Banks" in p
                ]
                assert decl_prompts == [], (followup, decl_prompts)
                assert all("Payroll" not in p for p in decl_prompts), (followup, decl_prompts)

        # P1 #4: monetary/payment/license restrictions veto; incidental approval after boundary does not.
        m_cost = self._rec_model()
        out_cost = dispatch_connections(
            self._pf_batch(intro), source_turns=[intro, "It costs $10."],
            escalate=llm_choice.as_escalate(model=m_cost),
        )
        assert _edges(out_cost) == set(), out_cost["decisions"]

        for restricted in (
            "It requires payment.",
            "It requires a license.",
            "Payment is required.",
            "Requires payment.",
            "Requires a license.",
            "Costs $10.",
            "It requires $10.",
            "$10 is required.",
        ):
            out_r = dispatch_connections(self._pf_batch(intro), source_turns=[intro, restricted])
            assert _edges(out_r) == set(), (restricted, out_r["decisions"])

        # Round 9 P1 #3: unrelated proper noun after Correction: prefix does not falsely veto.
        out_corr_alice = dispatch_connections(
            self._pf_batch(intro),
            source_turns=[intro, "Correction: Alice requires payment."],
        )
        assert _edges(out_corr_alice) == {("Basic", "SSO")}, out_corr_alice["decisions"]

        # "Actually, no." still vetoes; "No, this invoice does not include tax." does not veto.
        assert _edges(dispatch_connections(self._pf_batch(intro), source_turns=[intro, "Actually, no."])) == set()
        assert _edges(dispatch_connections(
            self._pf_batch(intro),
            source_turns=[intro, "No, this invoice does not include tax."],
        )) == {("Basic", "SSO")}

        m_app = self._rec_model()
        out_app = dispatch_connections(
            self._pf_batch(intro),
            source_turns=[intro, "It requires their medical records for approval."],
            escalate=llm_choice.as_escalate(model=m_app),
        )
        assert _edges(out_app) == {("Basic", "SSO")}, out_app["decisions"]
        assert self._choice_prompts(m_app.prompts) == [], m_app.prompts

        for poss_txt in ("Basic's SSO requires a paid upgrade.", "Basic's SSO costs $10."):
            pb = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "Basic's SSO", "kind": "product-strategy:feature"},
                ],
                "points": [{"content": poss_txt, "quote": poss_txt,
                            "about_entities": ["Basic", "Basic's SSO"]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(pb, source_turns=[poss_txt])) == set(), poss_txt

        # P1 #5 + Round 9 P1 #4: tagged follow-ups (element AND container tags) enforce
        # entitlement checks even without source_turns.
        for tag_ent in ("SSO", "Basic"):
            for ent_followup in (
                "It requires a paid upgrade.",
                "Payment is required.",
                "It requires payment.",
            ):
                tagged_pf = {
                    "entities": [
                        {"name": "Basic", "kind": "product-strategy:product"},
                        {"name": "SSO", "kind": "product-strategy:feature"},
                    ],
                    "points": [
                        {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                        {"content": ent_followup, "quote": ent_followup, "about_entities": [tag_ent]},
                    ],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    tagged_pf, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (tag_ent, ent_followup)
                assert _edges(dispatch_connections(tagged_pf)) == set(), (tag_ent, ent_followup)

        for poss_tag in ("Basic's SSO", "Basic"):
            tagged_poss = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "Basic's SSO", "kind": "product-strategy:feature"},
                ],
                "points": [
                    {"content": "Basic's SSO is passwordless.", "quote": "Basic's SSO is passwordless.",
                     "about_entities": ["Basic", "Basic's SSO"]},
                    {"content": "It requires a paid upgrade.", "quote": "It requires a paid upgrade.",
                     "about_entities": [poss_tag]},
                ],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(tagged_poss)) == set(), poss_tag

        for decl_followup in ("SSO requires a paid upgrade.", "It requires a paid upgrade.", "Payment is required."):
            tagged_decl = {
                "entities": [
                    {"name": "SSO", "kind": "product-strategy:feature"},
                    {"name": "Banks", "kind": "product-strategy:customerSegment"},
                ],
                "points": [
                    {"content": "SSO addresses Banks.", "quote": "SSO addresses Banks.",
                     "about_entities": ["SSO", "Banks"]},
                    {"content": decl_followup, "quote": decl_followup, "about_entities": ["SSO"]},
                ],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(tagged_decl, declared=singleton_decl)) == set(), decl_followup

        # P2 #8: benign product prose reaches chooser cleanly.
        for benign in (
            "SSO: Not included.",
            "SSO is not included. Latency is 20 ms.",
            "SSO is not included. Version 2.0 is supported.",
        ):
            m_b = self._rec_model()
            dispatch_connections(
                self._pf_batch(intro), source_turns=[intro, benign],
                escalate=llm_choice.as_escalate(model=m_b),
            )
            assert len(self._choice_prompts(m_b.prompts)) == 1, (benign, m_b.prompts)

        # P2 #9 & Unicode zero killer: fullwidth 2.0 allowed; non-ASCII Nd zeros rejected directly
        # and as separate zero-quantity tagged items (Round 9 P2 #7).
        from tortoise.connection_dispatch import _has_zero_quantifier

        fw_ver = "Basic \uff12\uff0e\uff10 includes SSO."
        assert _edges(dispatch_connections(self._pf_batch(fw_ver), source_turns=[fw_ver])) == {("Basic", "SSO")}
        assert containment_proposal_grounding(
            self._pf_batch(fw_ver), src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is True
        fw_zero = "Basic includes \uff10 SSO."
        assert _edges(dispatch_connections(self._pf_batch(fw_zero), source_turns=[fw_zero])) == set()
        assert _has_zero_quantifier(fw_zero) is True
        # Fullwidth underscore normalizes to ASCII `_` (\w) so `0_SSO` is an identifier, not zero.
        assert _has_zero_quantifier("Basic includes 0\uff3fSSO.") is False
        for zero_ch in ("\u0660", "\u0966"):
            zt = f"Basic includes SSO. Basic supports {zero_ch} tiers."
            assert _edges(dispatch_connections(self._pf_batch(zt), source_turns=[zt])) == set(), zt
            assert containment_proposal_grounding(
                self._pf_batch(zt), src="Basic", dst="SSO", predicate="hasPart",
                src_kind="product-strategy:product", dst_kind="product-strategy:feature",
            )["grounded"] is False, zt
        for z_item in (
            "SSO includes \u0660 licenses.",
            "SSO includes 0 tokens.",
            "SSO includes \uff10 tiers.",
            "SSO includes \u0660 seats.",
        ):
            zb = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": z_item, "quote": z_item, "about_entities": ["SSO"]},
                ],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(zb)) == set(), z_item
            assert containment_proposal_grounding(
                zb, src="Basic", dst="SSO", predicate="hasPart",
                src_kind="product-strategy:product", dst_kind="product-strategy:feature",
            )["grounded"] is False, z_item
        ok_tiers = "Basic includes SSO. Basic supports 2 tiers."
        assert _edges(dispatch_connections(self._pf_batch(ok_tiers), source_turns=[ok_tiers])) == {("Basic", "SSO")}
        assert containment_proposal_grounding(
            self._pf_batch(ok_tiers), src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is True

        # Round 9 P2 #10: direct _decl_item_contests mutation killer.
        from tortoise.connection_dispatch import _decl_item_contests, _norm_anchor_key

        assert _decl_item_contests(
            {"content": "Payment is required.", "quote": "Payment is required.", "about_entities": ["SSO"]},
            "SSO", _norm_anchor_key("SSO"), _norm_anchor_key("Banks"), [], frozenset({"addresses"}),
        ) is True

    # ── Round 11 (resolving Round 10 findings 1, 2, 3, 5) ──

    def test_round11_isolation_container_headers_subordinators_and_zero_qty(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding

        intro = "Basic includes SSO."
        singleton_decl = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }

        # P1 #1: anchored and quote-selected follow-ups mentioning Payroll stay veto-only (zero leak).
        payroll_pf = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        payroll_decl = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "SSO addresses Banks.", "quote": "SSO addresses Banks.",
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        anchored_leak = "SSO is not included and Payroll closes Friday."
        for with_turns in (True, False):
            m_p = self._rec_model()
            b_p = {
                **payroll_pf,
                "points": [
                    *payroll_pf["points"],
                    {"content": anchored_leak, "quote": anchored_leak, "about_entities": ["SSO"]},
                ],
            }
            kw_p = {"source_turns": [intro, anchored_leak]} if with_turns else {}
            out_p = dispatch_connections(b_p, escalate=llm_choice.as_escalate(model=m_p), **kw_p)
            assert _edges(out_p) == set(), (with_turns, out_p["decisions"])
            sso_p_prompts = [p for p in self._choice_prompts(m_p.prompts) if "Element (potential part): SSO" in p]
            assert sso_p_prompts == [], (with_turns, sso_p_prompts)

            m_d = self._rec_model()
            b_d = {
                **payroll_decl,
                "points": [
                    *payroll_decl["points"],
                    {"content": anchored_leak, "quote": anchored_leak, "about_entities": ["SSO"]},
                ],
            }
            kw_d = {"source_turns": ["SSO addresses Banks.", anchored_leak]} if with_turns else {}
            out_d = dispatch_connections(
                b_d, declared=singleton_decl, escalate=llm_choice.as_escalate(model=m_d), **kw_d,
            )
            assert _edges(out_d) == set(), (with_turns, out_d["decisions"])
            decl_d_prompts = [
                p for p in self._choice_prompts(m_d.prompts)
                if "SSO (product-strategy:feature) -> Banks" in p
            ]
            assert decl_d_prompts == [], (with_turns, decl_d_prompts)

        b_quote_leak = {
            **payroll_pf,
            "points": [
                *payroll_pf["points"],
                {"content": "Basic excludes it.", "quote": "Basic excludes it.", "about_entities": ["Basic"]},
            ],
        }
        m_q = self._rec_model()
        out_q = dispatch_connections(
            b_quote_leak,
            source_turns=[intro, "Basic excludes it. Payroll closes Friday."],
            escalate=llm_choice.as_escalate(model=m_q),
        )
        assert _edges(out_q) == set(), out_q["decisions"]
        sso_q_prompts = [p for p in self._choice_prompts(m_q.prompts) if "Element (potential part): SSO" in p]
        assert sso_q_prompts == [], sso_q_prompts

        # Positive control: clean non-contesting multi-feature turn still binds both.
        both_clean = "Basic includes SSO and Payroll."
        out_clean = dispatch_connections(
            {
                "entities": payroll_pf["entities"],
                "points": [{"content": both_clean, "quote": both_clean,
                            "about_entities": ["Basic", "SSO", "Payroll"]}],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=[both_clean],
        )
        assert _edges(out_clean) == {("Basic", "SSO"), ("Basic", "Payroll")}, out_clean["decisions"]

        # P1 #2: container-tagged denials & header-prefixed candidate clauses hold without source_turns.
        for base_intro, part_name in (
            (intro, "SSO"),
            ("Basic's SSO is passwordless.", "Basic's SSO"),
        ):
            for denial in ("Basic: It is not included.", "Basic: It requires payment."):
                b_hdr = {
                    "entities": [
                        {"name": "Basic", "kind": "product-strategy:product"},
                        {"name": part_name, "kind": "product-strategy:feature"},
                    ],
                    "points": [
                        {"content": base_intro, "quote": base_intro, "about_entities": ["Basic", part_name]},
                        {"content": denial, "quote": denial, "about_entities": ["Basic"]},
                    ],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_hdr, src="Basic", dst=part_name, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (part_name, denial)
                assert _edges(dispatch_connections(b_hdr)) == set(), (part_name, denial)
            b_ok_hdr = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": part_name, "kind": "product-strategy:feature"},
                ],
                "points": [
                    {"content": base_intro, "quote": base_intro, "about_entities": ["Basic", part_name]},
                    {"content": "Basic: Latency is 20 ms.", "quote": "Basic: Latency is 20 ms.",
                     "about_entities": ["Basic"]},
                ],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(b_ok_hdr)) == {("Basic", part_name)}, part_name
        assert _edges(dispatch_connections(
            self._pf_batch(intro), source_turns=[intro, "Basic: Payment is required."],
        )) == set()

        # P1 #3: subordinating conjunctions split denial from unrelated registered entity.
        for sub_turn in (
            "It is not included although Payroll is.",
            "It is not included because Payroll is separate.",
            "It is not included though Payroll is.",
            "It is not included even though Payroll is.",
            "Although Payroll is separate, it is not included.",
        ):
            m_sp = self._rec_model()
            out_sp = dispatch_connections(
                payroll_pf, source_turns=[intro, sub_turn],
                escalate=llm_choice.as_escalate(model=m_sp),
            )
            assert _edges(out_sp) == set(), (sub_turn, out_sp["decisions"])
            sso_sp_prompts = [p for p in self._choice_prompts(m_sp.prompts) if "Element (potential part): SSO" in p]
            assert sso_sp_prompts == [], (sub_turn, sso_sp_prompts)

            m_sd = self._rec_model()
            out_sd = dispatch_connections(
                payroll_decl, source_turns=["SSO addresses Banks.", sub_turn],
                declared=singleton_decl, escalate=llm_choice.as_escalate(model=m_sd),
            )
            assert _edges(out_sd) == set(), (sub_turn, out_sd["decisions"])
            decl_sd_prompts = [
                p for p in self._choice_prompts(m_sd.prompts)
                if "SSO (product-strategy:feature) -> Banks" in p
            ]
            assert decl_sd_prompts == [], (sub_turn, decl_sd_prompts)

        # Positive control: "Payroll is separate because it is not included." keeps "it" scoped to Payroll.
        out_non_front = dispatch_connections(
            payroll_pf, source_turns=[intro, "Payroll is separate because it is not included."],
        )
        assert _edges(out_non_front) == {("Basic", "SSO")}, out_non_front["decisions"]

        # P2 #5: separate and possessive zero-quantity items agree between grounding and dispatch.
        for zero_ch in ("0", "\u0660", "\uff10"):
            z_sep = f"It includes {zero_ch} licenses."
            for tag_list in (["SSO"], ["Basic"], []):
                zb_sep = {
                    "entities": [
                        {"name": "Basic", "kind": "product-strategy:product"},
                        {"name": "SSO", "kind": "product-strategy:feature"},
                    ],
                    "points": [
                        {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                        {"content": z_sep, "quote": z_sep, "about_entities": tag_list},
                    ],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    zb_sep, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (zero_ch, tag_list)
                assert _edges(dispatch_connections(zb_sep)) == set(), (zero_ch, tag_list)

            z_poss = f"Basic's SSO includes {zero_ch} licenses."
            zb_poss = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "Basic's SSO", "kind": "product-strategy:feature"},
                ],
                "points": [{"content": z_poss, "quote": z_poss,
                            "about_entities": ["Basic", "Basic's SSO"]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(zb_poss, source_turns=[z_poss])) == set(), zero_ch
            assert _edges(dispatch_connections(zb_poss)) == set(), zero_ch

            zb_poss_sep = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "Basic's SSO", "kind": "product-strategy:feature"},
                ],
                "points": [
                    {"content": "Basic's SSO is passwordless.", "quote": "Basic's SSO is passwordless.",
                     "about_entities": ["Basic", "Basic's SSO"]},
                    {"content": z_sep, "quote": z_sep, "about_entities": ["Basic's SSO"]},
                ],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(zb_poss_sep)) == set(), zero_ch

        # Positive controls for zero-quantity scoping.
        for ok_extra in ("It includes 2 licenses.", "It includes 0\uff3fSSO."):
            ok_sep = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": ok_extra, "quote": ok_extra, "about_entities": ["SSO"]},
                ],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(ok_sep)) == {("Basic", "SSO")}, ok_extra
            assert containment_proposal_grounding(
                ok_sep, src="Basic", dst="SSO", predicate="hasPart",
                src_kind="product-strategy:product", dst_kind="product-strategy:feature",
            )["grounded"] is True, ok_extra
        for ok_poss in ("Basic's SSO supports 2 tiers.", "Basic's SSO includes 0\uff3fSSO."):
            ok_pb = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "Basic's SSO", "kind": "product-strategy:feature"},
                ],
                "points": [{"content": ok_poss, "quote": ok_poss,
                            "about_entities": ["Basic", "Basic's SSO"]}],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(ok_pb, source_turns=[ok_poss])) == {("Basic", "Basic's SSO")}, ok_poss

    # ── Round 12 (structural disclosure, discourse-scoped subordinators, ownership parity) ──

    def test_round12_structural_disclosure_subordinators_and_ownership_parity(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding

        intro = "Basic includes SSO."
        decl_intro = "SSO addresses Banks."
        singleton_decl = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        payroll_pf = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        payroll_decl = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": decl_intro, "quote": decl_intro, "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }

        # P1 #1: structural disclosure blocks Payroll leaks for non-contesting AND contesting
        # multi-sentence/multi-turn inputs across both source-only and item-only (AI-needed) modes.
        for leak in (
            "SSO is passwordless. Payroll closes Friday.",
            "SSO is extra. Payroll closes Friday.",
            "SSO is not included and Payroll closes Friday.",
        ):
            # Source-only on part_of & declared (kills primary source-turn isolation mutant).
            m_sp = self._rec_model()
            out_sp = dispatch_connections(
                payroll_pf, source_turns=[intro, leak],
                escalate=llm_choice.as_escalate(model=m_sp),
            )
            assert _edges(out_sp) == set(), (leak, out_sp["decisions"])
            assert [p for p in self._choice_prompts(m_sp.prompts) if "Element (potential part): SSO" in p] == [], leak
            assert all("Payroll" not in p for p in self._choice_prompts(m_sp.prompts) if "Element (potential part): SSO" in p)

            m_sd = self._rec_model()
            out_sd = dispatch_connections(
                payroll_decl, source_turns=[decl_intro, leak],
                declared=singleton_decl, escalate=llm_choice.as_escalate(model=m_sd),
            )
            assert _edges(out_sd) == set(), (leak, out_sd["decisions"])
            assert [p for p in self._choice_prompts(m_sd.prompts) if "SSO (product-strategy:feature) -> Banks" in p] == [], leak

            # Item-only needing AI resolution (no fast-path cue, no source_turns).
            m_ip = self._rec_model()
            b_ip = {
                **payroll_pf,
                "points": [
                    {"content": "Basic mentions SSO.", "quote": "Basic mentions SSO.", "about_entities": ["Basic", "SSO"]},
                    {"content": leak, "quote": leak, "about_entities": ["SSO"]},
                ],
            }
            out_ip = dispatch_connections(b_ip, escalate=llm_choice.as_escalate(model=m_ip))
            assert _edges(out_ip) == set(), (leak, out_ip["decisions"])
            assert [p for p in self._choice_prompts(m_ip.prompts) if "Element (potential part): SSO" in p] == [], leak

            m_id = self._rec_model()
            b_id = {
                **payroll_decl,
                "points": [
                    {"content": "SSO relates to Banks.", "quote": "SSO relates to Banks.", "about_entities": ["SSO", "Banks"]},
                    {"content": leak, "quote": leak, "about_entities": ["SSO"]},
                ],
            }
            out_id = dispatch_connections(
                b_id, declared=singleton_decl, escalate=llm_choice.as_escalate(model=m_id),
            )
            assert _edges(out_id) == set(), (leak, out_id["decisions"])
            assert [p for p in self._choice_prompts(m_id.prompts) if "SSO (product-strategy:feature) -> Banks" in p] == [], leak

        # Single-turn multi-sentence source mentioning both endpoints and Payroll refuses disclosure.
        m_one = self._rec_model()
        out_one = dispatch_connections(
            {
                **payroll_pf,
                "points": [{
                    "content": "Basic mentions SSO. Payroll closes Friday.",
                    "quote": "Basic mentions SSO. Payroll closes Friday.",
                    "about_entities": ["Basic", "SSO"],
                }],
            },
            source_turns=["Basic mentions SSO. Payroll closes Friday."],
            escalate=llm_choice.as_escalate(model=m_one),
        )
        assert _edges(out_one) == set(), out_one["decisions"]
        assert [p for p in self._choice_prompts(m_one.prompts) if "Element (potential part): SSO" in p] == []

        # P1 #2: fronted subordinators (incl. multi-word, discourse-prefixed, correction-prefixed,
        # Since, and Because) hold and never leak Payroll.
        for sub_turn in (
            "Even though Payroll is separate, it is not included.",
            "Actually, although Payroll is separate, it is not included.",
            "Correction: Although Payroll is separate, it is not included.",
            "Since Payroll is separate, it is not included.",
            "Because Payroll is separate, it is not included.",
        ):
            m_subp = self._rec_model()
            out_subp = dispatch_connections(
                payroll_pf, source_turns=[intro, sub_turn],
                escalate=llm_choice.as_escalate(model=m_subp),
            )
            assert _edges(out_subp) == set(), (sub_turn, out_subp["decisions"])
            assert [p for p in self._choice_prompts(m_subp.prompts) if "Element (potential part): SSO" in p] == [], sub_turn

            m_subd = self._rec_model()
            out_subd = dispatch_connections(
                payroll_decl, source_turns=[decl_intro, sub_turn],
                declared=singleton_decl, escalate=llm_choice.as_escalate(model=m_subd),
            )
            assert _edges(out_subd) == set(), (sub_turn, out_subd["decisions"])
            assert [p for p in self._choice_prompts(m_subd.prompts) if "SSO (product-strategy:feature) -> Banks" in p] == [], sub_turn

        # Positive control: non-fronted "because" keeps "it" scoped to Payroll.
        assert _edges(dispatch_connections(
            payroll_pf, source_turns=[intro, "Payroll is separate because it is not included."],
        )) == {("Basic", "SSO")}

        # P2 #3 + Mutant 5: container-tagged and part-tagged past-tense parity without source_turns.
        for text, tags, expected_ok in (
            ("Basic: It was included.", ["Basic"], False),
            ("It was included.", ["SSO"], False),
            ("Basic is the product we sell. It is not free.", ["Basic"], True),
        ):
            b_own = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                ],
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": text, "quote": text, "about_entities": tags},
                ],
                "events": [], "operators": [], "relations": [],
            }
            assert containment_proposal_grounding(
                b_own, src="Basic", dst="SSO", predicate="hasPart",
                src_kind="product-strategy:product", dst_kind="product-strategy:feature",
            )["grounded"] is expected_ok, (text, tags)
            expected_edges = {("Basic", "SSO")} if expected_ok else set()
            assert _edges(dispatch_connections(b_own)) == expected_edges, (text, tags)

        # Mutant 2: intervening unrelated turn before bare colon-header still holds offline.
        assert _edges(dispatch_connections(
            self._pf_batch(intro),
            source_turns=[intro, "Weather is sunny today.", "Basic: Payment is required."],
        )) == set()

    # ── Round 13 (unified prompt-unit disclosure, shared ownership, narrowed extraposed-it) ──

    def test_round13_unified_disclosure_ownership_and_retraction_infinitive(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        decl_intro = "SSO addresses Banks."
        singleton_decl = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        payroll_pf = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        payroll_decl = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": decl_intro, "quote": decl_intro, "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }

        # P1 #1: split content/quote or tag-only endpoint coverage never discloses Payroll item-only.
        for item_p in (
            {"content": "Basic mentions SSO.", "quote": "Payroll was included.", "about_entities": ["Basic", "SSO"]},
            {"content": "Payroll was included.", "quote": "Payroll was included.", "about_entities": ["Basic", "SSO"]},
        ):
            m_p = self._rec_model()
            out_p = dispatch_connections(
                {**payroll_pf, "points": [item_p]},
                escalate=llm_choice.as_escalate(model=m_p),
            )
            assert _edges(out_p) == set(), (item_p, out_p["decisions"])
            sso_prompts = [p for p in self._choice_prompts(m_p.prompts) if "Element (potential part): SSO" in p]
            assert sso_prompts == [], (item_p, sso_prompts)
        for item_d in (
            {"content": "SSO relates to Banks.", "quote": "Payroll was included.", "about_entities": ["SSO", "Banks"]},
            {"content": "Payroll was included.", "quote": "Payroll was included.", "about_entities": ["SSO", "Banks"]},
        ):
            m_d = self._rec_model()
            out_d = dispatch_connections(
                {**payroll_decl, "points": [item_d]},
                declared=singleton_decl, escalate=llm_choice.as_escalate(model=m_d),
            )
            assert _edges(out_d) == set(), (item_d, out_d["decisions"])
            decl_prompts = [p for p in self._choice_prompts(m_d.prompts) if "SSO (product-strategy:feature) -> Banks" in p]
            assert decl_prompts == [], (item_d, decl_prompts)

        # P1 #2: qualifier entity ("for Banks") never steals ownership of tagged anaphor across
        # grounding, dispatch, and downstream extractor proposal grounding.
        for qual_text, qual_tags in (
            ("Basic excludes it for Banks.", ["SSO", "Banks"]),
            ("It is not included for Banks.", ["SSO", "Banks"]),
            ("It is only included for Banks.", ["SSO", "Banks"]),
            ("Basic had included it for Banks.", ["SSO", "Banks"]),
            ("Basic excludes it for Banks.", ["Basic", "Banks"]),
        ):
            b_qual = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "SSO", "kind": "product-strategy:feature"},
                    {"name": "Banks", "kind": "product-strategy:customerSegment"},
                ],
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual_text, "quote": qual_text, "about_entities": qual_tags},
                ],
                "events": [], "operators": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            assert containment_proposal_grounding(
                b_qual, src="Basic", dst="SSO", predicate="hasPart",
                src_kind="product-strategy:product", dst_kind="product-strategy:feature",
            )["grounded"] is False, (qual_text, qual_tags)
            assert _edges(dispatch_connections({**b_qual, "relations": []})) == set(), (qual_text, qual_tags)
            _gb, g_receipt = _ground_model_containment_proposals(b_qual)
            assert g_receipt.get("containment_kept", 0) == 0, (qual_text, qual_tags, g_receipt)
            assert g_receipt.get("containment_refused", 0) >= 1, (qual_text, qual_tags, g_receipt)

        # P2 #3: narrowed extraposed dummy-it stops passive/anaphoric/demonstrative retractions
        # while keeping the unrelated salary privacy control offline.
        for ret_turn in (
            "It was retracted to comply.",
            "It was withdrawn to comply.",
            "It was a mistake to say so.",
            "That was wrong to begin with.",
            "It was wrong to begin with.",
        ):
            assert _edges(dispatch_connections(
                self._pf_batch(intro), source_turns=[intro, ret_turn],
            )) == set(), ret_turn
        m_sal = self._rec_model()
        out_sal = dispatch_connections(
            self._pf_batch(intro),
            source_turns=[intro, "It was a mistake to reveal her salary of \u20b9190000."],
            escalate=llm_choice.as_escalate(model=m_sal),
        )
        assert _edges(out_sal) == {("Basic", "SSO")}
        assert [p for p in self._choice_prompts(m_sal.prompts) if "Element (potential part): SSO" in p] == []

        # Discriminating checks killing Round 12 surviving mutants M09–M12, M16, M18, M21, M22, M25–M27.
        # M09 & M10: endpoint-group coverage in source and item modes.
        for with_turns in (True, False):
            m_ep = self._rec_model()
            b_ep = {
                **payroll_pf,
                "points": [{
                    "content": "SSO and Payroll are features.",
                    "quote": "SSO and Payroll are features.",
                    "about_entities": ["SSO", "Payroll"],
                }],
            }
            kw_ep = {"source_turns": ["SSO and Payroll are features."]} if with_turns else {}
            dispatch_connections(b_ep, escalate=llm_choice.as_escalate(model=m_ep), **kw_ep)
            assert [p for p in self._choice_prompts(m_ep.prompts) if "Element (potential part): SSO" in p] == [], with_turns

            m_ed = self._rec_model()
            b_ed = {
                **payroll_decl,
                "points": [{
                    "content": "SSO and Payroll are features.",
                    "quote": "SSO and Payroll are features.",
                    "about_entities": ["SSO", "Payroll"],
                }],
            }
            kw_ed = {"source_turns": ["SSO and Payroll are features."]} if with_turns else {}
            dispatch_connections(
                b_ed, declared=singleton_decl, escalate=llm_choice.as_escalate(model=m_ed), **kw_ed,
            )
            assert [p for p in self._choice_prompts(m_ed.prompts) if "SSO (product-strategy:feature) -> Banks" in p] == [], with_turns

        # M11, M12, M26, M27: single-sentence disclosure guard in both source and item modes.
        two_sent = "Basic mentions SSO. Payroll closes Friday."
        for with_turns in (True, False):
            m_ss = self._rec_model()
            b_ss = {
                **payroll_pf,
                "points": [{"content": two_sent, "quote": two_sent, "about_entities": ["Basic", "SSO"]}],
            }
            kw_ss = {"source_turns": [two_sent]} if with_turns else {}
            dispatch_connections(b_ss, escalate=llm_choice.as_escalate(model=m_ss), **kw_ss)
            assert [p for p in self._choice_prompts(m_ss.prompts) if "Element (potential part): SSO" in p] == [], with_turns

        # M16: separate untagged source turn with non-present cue.
        assert _edges(dispatch_connections(
            self._pf_batch(intro), source_turns=[intro, "It was included."],
        )) == set()

        # M18 & M25: Basic-tagged past-tense candidate clause without source_turns.
        b_past_cand = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": "Basic had included it.", "quote": "Basic had included it.", "about_entities": ["Basic"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert containment_proposal_grounding(
            b_past_cand, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is False
        assert _edges(dispatch_connections(b_past_cand)) == set()

        # M21: stacked discourse openers before fronted subordinator.
        m_stk = self._rec_model()
        out_stk = dispatch_connections(
            payroll_pf,
            source_turns=[intro, "Wait, actually, although Payroll is separate, it is not included."],
            escalate=llm_choice.as_escalate(model=m_stk),
        )
        assert _edges(out_stk) == set()
        assert [p for p in self._choice_prompts(m_stk.prompts) if "Element (potential part): SSO" in p] == []

        # M22: independent clean offline fast path still binds even when disclosure is blocked.
        m_fp_p = self._rec_model()
        out_fp_p = dispatch_connections(
            payroll_pf,
            source_turns=["Payroll closes Friday. Basic includes SSO."],
            escalate=llm_choice.as_escalate(model=m_fp_p),
        )
        assert _edges(out_fp_p) == {("Basic", "SSO")}, out_fp_p["decisions"]
        assert [p for p in self._choice_prompts(m_fp_p.prompts) if "Element (potential part): SSO" in p] == []

        m_fp_d = self._rec_model()
        out_fp_d = dispatch_connections(
            payroll_decl,
            declared=singleton_decl,
            source_turns=["Payroll closes Friday. SSO addresses Banks."],
            escalate=llm_choice.as_escalate(model=m_fp_d),
        )
        assert _edges(out_fp_d) == {("SSO", "Banks")}, out_fp_d["decisions"]
        assert [p for p in self._choice_prompts(m_fp_d.prompts) if "SSO (product-strategy:feature) -> Banks" in p] == []

    # ── Round 14 (unified clause ownership, source/item parity, extraposed-it, D1 newline) ──

    def test_round14_clause_ownership_source_item_parity_extraposed_it_and_newline(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        decl_intro = "SSO addresses Banks."
        singleton_decl = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        banks_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        payroll_pf = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        payroll_decl = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": decl_intro, "quote": decl_intro, "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }

        # P1 #1: non-subject preceding entity never suppresses a genuine denial across
        # unseeded dispatch (relations=[]), grounding, and extractor proposal grounding.
        for text in (
            "As confirmed by Banks, it is not included.",
            "For large Banks it is not included.",
            "Banks reported Basic excludes it.",
            "Banks confirmed it is not included.",
        ):
            b_ns = {
                "entities": banks_ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": text, "quote": text, "about_entities": ["SSO", "Banks"]},
                ],
                "events": [], "operators": [], "relations": [],
            }
            assert _edges(dispatch_connections(b_ns)) == set(), text
            assert containment_proposal_grounding(
                b_ns, src="Basic", dst="SSO", predicate="hasPart",
                src_kind="product-strategy:product", dst_kind="product-strategy:feature",
            )["grounded"] is False, text
            _gb, receipt = _ground_model_containment_proposals(
                {**b_ns, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
            )
            assert receipt.get("containment_kept", 0) == 0, (text, receipt)
            assert receipt.get("containment_refused", 0) >= 1, (text, receipt)

        # P1 #2: source-turn mode AND item mode (container+Banks tagged, untagged) agree
        # on trailing qualifiers while refusing to disclose Banks in prompts.
        for qual in (
            "It is not included for Banks.",
            "It is only included for Banks.",
            "Basic: it is not included for Banks.",
            "Basic excludes it for Banks.",
        ):
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {
                    "entities": banks_ents,
                    "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                source_turns=[intro, qual],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (qual, out_src["decisions"])
            assert [p for p in self._choice_prompts(m_src.prompts) if "Element (potential part): SSO" in p] == [], qual

            for tags in (["Basic", "Banks"], []):
                m_it = self._rec_model()
                b_it = {
                    "entities": banks_ents,
                    "points": [
                        {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                        {"content": qual, "quote": qual, "about_entities": tags},
                    ],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (qual, tags, out_it["decisions"])
                assert [p for p in self._choice_prompts(m_it.prompts) if "Element (potential part): SSO" in p] == [], (qual, tags)

        # P2 #3 + surviving mutants N11, N13, N25: first-'to' complement check and 'begin with'.
        for veto_turn in (
            "It was a mistake to say that to the customer.",
            "It was wrong to claim it to the team.",
            "It was retracted to comply with policy.",
            "It was withdrawn to comply with policy.",
            "That was a mistake to say aloud.",
            "It was a mistake to say coverage was included.",
        ):
            assert _edges(dispatch_connections(
                self._pf_batch(intro), source_turns=[intro, veto_turn],
            )) == set(), veto_turn
        for ok_turn in (
            "It was a mistake to reveal her salary with permission.",
            "It was a mistake to reveal her salary of \u20b9190000.",
            "It was an error to log debug info.",
        ):
            m_ok = self._rec_model()
            out_ok = dispatch_connections(
                self._pf_batch(intro),
                source_turns=[intro, ok_turn],
                escalate=llm_choice.as_escalate(model=m_ok),
            )
            assert _edges(out_ok) == {("Basic", "SSO")}, (ok_turn, out_ok["decisions"])
            assert [p for p in self._choice_prompts(m_ok.prompts) if "Element (potential part): SSO" in p] == [], ok_turn

        # Positive ownership controls (killing N08, N16, N17).
        for keep_text in (
            "Payroll excludes it.",
            "Payroll is separate because it is not included.",
        ):
            b_keep = {
                **payroll_pf,
                "points": [
                    *payroll_pf["points"],
                    {"content": keep_text, "quote": keep_text, "about_entities": ["SSO", "Payroll"]},
                ],
            }
            assert containment_proposal_grounding(
                b_keep, src="Basic", dst="SSO", predicate="hasPart",
                src_kind="product-strategy:product", dst_kind="product-strategy:feature",
            )["grounded"] is True, keep_text
            assert _edges(dispatch_connections(b_keep)) == {("Basic", "SSO")}, keep_text
        assert _edges(dispatch_connections(
            payroll_pf, source_turns=[intro, "Payroll excludes it."],
        )) == {("Basic", "SSO")}
        for hdr_keep in ("Basic: Payroll is not included.", "Basic: Payroll excludes it."):
            assert _edges(dispatch_connections(
                payroll_pf, source_turns=[intro, hdr_keep],
            )) == {("Basic", "SSO")}, hdr_keep

        # Contested single-sentence co-mention disclosure guard (killing N19 & N20).
        for with_turns in (True, False):
            m_cp = self._rec_model()
            cp_text = "Basic does not include SSO and Payroll."
            b_cp = {
                **payroll_pf,
                "points": [{"content": cp_text, "quote": cp_text, "about_entities": ["Basic", "SSO", "Payroll"]}],
            }
            kw_cp = {"source_turns": [cp_text]} if with_turns else {}
            out_cp = dispatch_connections(b_cp, escalate=llm_choice.as_escalate(model=m_cp), **kw_cp)
            assert _edges(out_cp) == set(), (with_turns, out_cp["decisions"])
            assert [p for p in self._choice_prompts(m_cp.prompts) if "Element (potential part): SSO" in p] == [], with_turns

            m_cd = self._rec_model()
            cd_text = "SSO does not address Banks and Payroll."
            b_cd = {
                **payroll_decl,
                "points": [{"content": cd_text, "quote": cd_text, "about_entities": ["SSO", "Banks", "Payroll"]}],
            }
            kw_cd = {"source_turns": [cd_text]} if with_turns else {}
            out_cd = dispatch_connections(
                b_cd, declared=singleton_decl, escalate=llm_choice.as_escalate(model=m_cd), **kw_cd,
            )
            assert _edges(out_cd) == set(), (with_turns, out_cd["decisions"])
            assert [p for p in self._choice_prompts(m_cd.prompts) if "SSO (product-strategy:feature) -> Banks" in p] == [], with_turns

        # D1 newline disclosure parity across source and item modes for both families.
        nl_p = "Basic mentions SSO\nPayroll closes Friday."
        nl_d = "SSO relates to Banks\nPayroll closes Friday."
        for with_turns in (True, False):
            m_np = self._rec_model()
            b_np = {
                **payroll_pf,
                "points": [{"content": nl_p, "quote": nl_p, "about_entities": ["Basic", "SSO"]}],
            }
            kw_np = {"source_turns": [nl_p]} if with_turns else {}
            dispatch_connections(b_np, escalate=llm_choice.as_escalate(model=m_np), **kw_np)
            assert [p for p in self._choice_prompts(m_np.prompts) if "Element (potential part): SSO" in p] == [], with_turns

            m_nd = self._rec_model()
            b_nd = {
                **payroll_decl,
                "points": [{"content": nl_d, "quote": nl_d, "about_entities": ["SSO", "Banks"]}],
            }
            kw_nd = {"source_turns": [nl_d]} if with_turns else {}
            dispatch_connections(
                b_nd, declared=singleton_decl, escalate=llm_choice.as_escalate(model=m_nd), **kw_nd,
            )
            assert [p for p in self._choice_prompts(m_nd.prompts) if "SSO (product-strategy:feature) -> Banks" in p] == [], with_turns

    # ── Round 15 (endpoint reset, representation parity, line separators, R14 survivors) ──

    def test_round15_endpoint_reset_representation_parity_line_breaks_and_mutants(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        singleton_decl = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        payroll_pf = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        payroll_decl = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "SSO addresses Banks.", "quote": "SSO addresses Banks.",
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        banks_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]

        # P1 #1: unrelated subject followed by explicit endpoint denial vetoes across
        # source mode, untagged item mode, Basic+Payroll-tagged item mode, grounding, and extractor.
        for follow in (
            "Payroll is separate, but Basic excludes it.",
            "Payroll is separate, and Basic excludes it.",
            "Payroll is separate because Basic excludes it.",
            "Payroll confirms: Basic excludes it.",
        ):
            m_src = self._rec_model()
            out_src = dispatch_connections(
                payroll_pf, source_turns=[intro, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            assert [p for p in self._choice_prompts(m_src.prompts) if "Element (potential part): SSO" in p] == [], follow

            for tags in ([], ["Basic", "Payroll"]):
                m_it = self._rec_model()
                b_it = {
                    **payroll_pf,
                    "points": [
                        *payroll_pf["points"],
                        {"content": follow, "quote": follow, "about_entities": tags},
                    ],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                assert [p for p in self._choice_prompts(m_it.prompts) if "Element (potential part): SSO" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        # Positive control preserved: "Payroll is separate because it is not included."
        assert _edges(dispatch_connections(
            payroll_pf, source_turns=[intro, "Payroll is separate because it is not included."],
        )) == {("Basic", "SSO")}

        # P1 #2 (full 5 x 4 parity matrix) + A17 ("Banks reported Basic excludes it." in source/untagged).
        for follow in (
            "As confirmed by Banks, it is not included.",
            "For large Banks it is not included.",
            "Banks reported Basic excludes it.",
            "Banks confirmed it is not included.",
            "Banks confirmed that it is not included.",
        ):
            m_fs = self._rec_model()
            out_fs = dispatch_connections(
                {"entities": banks_ents, "points": payroll_pf["points"],
                 "events": [], "operators": [], "relations": []},
                source_turns=[intro, follow],
                escalate=llm_choice.as_escalate(model=m_fs),
            )
            assert _edges(out_fs) == set(), (follow, out_fs["decisions"])
            assert [p for p in self._choice_prompts(m_fs.prompts) if "Element (potential part): SSO" in p] == [], follow

            for tags in (["SSO", "Banks"], ["Basic", "Banks"], []):
                m_fi = self._rec_model()
                b_fi = {
                    "entities": banks_ents,
                    "points": [
                        *payroll_pf["points"],
                        {"content": follow, "quote": follow, "about_entities": tags},
                    ],
                    "events": [], "operators": [], "relations": [],
                }
                out_fi = dispatch_connections(b_fi, escalate=llm_choice.as_escalate(model=m_fi))
                assert _edges(out_fi) == set(), (follow, tags, out_fi["decisions"])
                assert [p for p in self._choice_prompts(m_fi.prompts) if "Element (potential part): SSO" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_fi, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)

        # P2 #3: all line separators refused across both families and both modes.
        for sep in ("\n", "\r\n", "\r", "\x0b", "\x85", "\u2028", "\u2029"):
            lp = f"Basic mentions SSO{sep}Payroll closes Friday."
            ld = f"SSO relates to Banks{sep}Payroll closes Friday."
            for with_turns in (True, False):
                m_lp = self._rec_model()
                b_lp = {
                    **payroll_pf,
                    "points": [{"content": lp, "quote": lp, "about_entities": ["Basic", "SSO"]}],
                }
                kw_lp = {"source_turns": [lp]} if with_turns else {}
                dispatch_connections(b_lp, escalate=llm_choice.as_escalate(model=m_lp), **kw_lp)
                assert [p for p in self._choice_prompts(m_lp.prompts) if "Element (potential part): SSO" in p] == [], (repr(sep), with_turns)

                m_ld = self._rec_model()
                b_ld = {
                    **payroll_decl,
                    "points": [{"content": ld, "quote": ld, "about_entities": ["SSO", "Banks"]}],
                }
                kw_ld = {"source_turns": [ld]} if with_turns else {}
                dispatch_connections(
                    b_ld, declared=singleton_decl, escalate=llm_choice.as_escalate(model=m_ld), **kw_ld,
                )
                assert [p for p in self._choice_prompts(m_ld.prompts) if "SSO (product-strategy:feature) -> Banks" in p] == [], (repr(sep), with_turns)

        # Round 14 surviving mutations: N08 & A02.
        for det_text in ("This Payroll excludes it.", "Our Payroll excludes it."):
            b_det = {
                **payroll_pf,
                "points": [
                    *payroll_pf["points"],
                    {"content": det_text, "quote": det_text, "about_entities": ["SSO", "Payroll"]},
                ],
            }
            assert containment_proposal_grounding(
                b_det, src="Basic", dst="SSO", predicate="hasPart",
                src_kind="product-strategy:product", dst_kind="product-strategy:feature",
            )["grounded"] is True, det_text
            assert _edges(dispatch_connections(b_det)) == {("Basic", "SSO")}, det_text
            assert _edges(dispatch_connections(
                payroll_pf, source_turns=[intro, det_text],
            )) == {("Basic", "SSO")}, det_text

        # Round 14 surviving mutation N25: present-tense evaluative retraction with trailing cue.
        assert _edges(dispatch_connections(
            self._pf_batch(intro),
            source_turns=[intro, "It is a mistake to say coverage is included."],
        )) == set()

        # Round 14 surviving mutation A23: fronted other-entity clause with its own anaphor.
        fronted_text = "Although Payroll excludes it, it is not included."
        m_fr = self._rec_model()
        out_fr = dispatch_connections(
            payroll_pf, source_turns=[intro, fronted_text],
            escalate=llm_choice.as_escalate(model=m_fr),
        )
        assert _edges(out_fr) == set(), out_fr["decisions"]
        assert [p for p in self._choice_prompts(m_fr.prompts) if "Element (potential part): SSO" in p] == []
        b_fr = {
            **payroll_pf,
            "points": [
                *payroll_pf["points"],
                {"content": fronted_text, "quote": fronted_text, "about_entities": ["SSO", "Payroll"]},
            ],
        }
        assert _edges(dispatch_connections(b_fr)) == set()

    # ── Round 16 (fronted qualifiers, canonical token slicing, subject-only reset) ──

    def test_round16_fronted_qualifiers_canonical_slicing_and_subject_reset(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        banks_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        payroll_pf = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }

        def _assert_vetoed(ents: list[dict], follow: str) -> None:
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": payroll_pf["points"],
                 "events": [], "operators": [], "relations": []},
                source_turns=[intro, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            assert [p for p in self._choice_prompts(m_src.prompts) if "Element (potential part): SSO" in p] == [], follow

            other_name = "Banks" if any(e["name"] == "Banks" for e in ents) else "Payroll"
            for tags in (["SSO", other_name], ["Basic", other_name], []):
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [
                        *payroll_pf["points"],
                        {"content": follow, "quote": follow, "about_entities": tags},
                    ],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                assert [p for p in self._choice_prompts(m_it.prompts) if "Element (potential part): SSO" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        # P1 #1: fronted clause with qualifying entity (kills M05) + preserved controls.
        _assert_vetoed(banks_ents, "Although it is not included for Banks, we will investigate.")
        _assert_vetoed(payroll_pf["entities"], "Although Payroll excludes it, it is not included.")
        _assert_vetoed(payroll_pf["entities"], "Although Payroll is separate, it is not included.")

        # P1 #2: uppercase, full-width Unicode, contractions, question mark, pre-anaphor contraction.
        for follow in (
            "BANKS confirmed it is not included.",
            "Banks confirmed IT is not included.",
            "Banks confirmed \uff29\uff34 is not included.",
            "Banks confirmed it's not included.",
            "Banks confirmed it\u2019s not included.",
            "Banks confirmed it\u2019s included?",
            "Banks didn't confirm it's included?",
            "Banks confirmed that it's not included.",
            "Banks confirmed that's not included.",
            "Banks confirmed they're not included.",
        ):
            _assert_vetoed(banks_ents, follow)

        # P1 #3: trailing endpoint complements preserve inherited Payroll subject across all 4 modes.
        for keep_follow in (
            "Payroll is separate because it is not included in Basic.",
            "Payroll is optional because it is excluded from Basic.",
            "Payroll is separate because it costs extra on Basic.",
            "Payroll is separate, and Payroll says it is not included in Basic.",
        ):
            assert _edges(dispatch_connections(
                payroll_pf, source_turns=[intro, keep_follow],
            )) == {("Basic", "SSO")}, keep_follow
            for tags in (["SSO", "Payroll"], ["Basic", "Payroll"], []):
                b_kp = {
                    **payroll_pf,
                    "points": [
                        *payroll_pf["points"],
                        {"content": keep_follow, "quote": keep_follow, "about_entities": tags},
                    ],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (keep_follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", "SSO")}, (keep_follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (keep_follow, tags, k_rec)
        _assert_vetoed(payroll_pf["entities"], "Payroll is separate because Basic excludes it.")

        # P2 #4 + surviving mutants N08 & M01.
        _assert_vetoed(payroll_pf["entities"], "This Payroll confirms Basic excludes it.")
        _assert_vetoed(payroll_pf["entities"], "Payroll is separate, but Payroll confirms Basic excludes it.")

    # ── Round 17 (introductory endpoint denials, complement preps, pair_items_ev parity) ──

    def test_round17_introductory_endpoint_denials_and_pair_item_parity(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        payroll_pf = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }

        # P1: introductory words before an explicit endpoint denial still reset ownership.
        for follow in (
            "Payroll is separate, but now Basic excludes it.",
            "Payroll is separate, but even Basic excludes it.",
            "Payroll is separate, but we confirmed Basic excludes it.",
            "Payroll is separate, but according to Payroll Basic excludes it.",
        ):
            m_src = self._rec_model()
            out_src = dispatch_connections(
                payroll_pf, source_turns=[intro, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            assert [p for p in self._choice_prompts(m_src.prompts) if "Element (potential part): SSO" in p] == [], follow

            for tags in (["SSO", "Payroll"], ["Basic", "Payroll"], []):
                m_it = self._rec_model()
                b_it = {
                    **payroll_pf,
                    "points": [
                        *payroll_pf["points"],
                        {"content": follow, "quote": follow, "about_entities": tags},
                    ],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                assert [p for p in self._choice_prompts(m_it.prompts) if "Element (potential part): SSO" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        # Prepositional-complement guard: fronted "in Basic" does NOT govern the clause.
        prep_keep = "Payroll is separate because in Basic it is not included."
        assert _edges(dispatch_connections(
            payroll_pf, source_turns=[intro, prep_keep],
        )) == {("Basic", "SSO")}
        for tags in (["SSO", "Payroll"], ["Basic", "Payroll"], []):
            b_pk = {
                **payroll_pf,
                "points": [
                    *payroll_pf["points"],
                    {"content": prep_keep, "quote": prep_keep, "about_entities": tags},
                ],
            }
            assert containment_proposal_grounding(
                b_pk, src="Basic", dst="SSO", predicate="hasPart",
                src_kind="product-strategy:product", dst_kind="product-strategy:feature",
            )["grounded"] is True, tags
            assert _edges(dispatch_connections(b_pk)) == {("Basic", "SSO")}, tags

        # Protection against genuinely repeated pair items remains intact.
        b_rep = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": "Basic mentions SSO.", "quote": "Basic mentions SSO.",
                 "about_entities": ["Basic", "SSO"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(b_rep)) == set()

    # ── Round 18 (NP span determiners, complementizer that, probe mutants, hierarchy scoping) ──

    def test_round18_np_span_anaphor_scoping_and_hierarchy_evidence(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        payroll_pf = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        payroll_banks_ents = [
            *payroll_pf["entities"],
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]

        def _assert_vetoed(ents: list[dict], follow: str, tag_sets: Sequence[list[str]]) -> None:
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": payroll_pf["points"],
                 "events": [], "operators": [], "relations": []},
                source_turns=[intro, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            assert [p for p in self._choice_prompts(m_src.prompts) if "Element (potential part): SSO" in p] == [], follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [
                        *payroll_pf["points"],
                        {"content": follow, "quote": follow, "about_entities": tags},
                    ],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                assert [p for p in self._choice_prompts(m_it.prompts) if "Element (potential part): SSO" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(ents: list[dict], follow: str, tag_sets: Sequence[list[str]]) -> None:
            out_src = dispatch_connections(
                {"entities": ents, "points": payroll_pf["points"],
                 "events": [], "operators": [], "relations": []},
                source_turns=[intro, follow],
            )
            assert _edges(out_src) == {("Basic", "SSO")}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [
                        *payroll_pf["points"],
                        {"content": follow, "quote": follow, "about_entities": tags},
                    ],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", "SSO")}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        payroll_tags = (["SSO", "Payroll"], ["Basic", "Payroll"], [])
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])

        # 1. R17 P1 #1: determiner-headed endpoint NPs and complementizer `that`.
        for follow in (
            "Payroll is separate, but this Basic plan excludes it.",
            "Payroll is separate, but that Basic plan excludes it.",
            "Payroll is separate, but this new Basic plan excludes it.",
            "Payroll is separate, but we confirmed that Basic excludes it.",
            "Payroll is separate, but we confirmed that now Basic excludes it.",
            "Payroll is separate, but we confirmed that now Basic excludes SSO.",
        ):
            _assert_vetoed(payroll_pf["entities"], follow, payroll_tags)

        for follow in (
            "Payroll is separate, but Banks confirmed that Basic excludes it.",
            "Payroll is separate, but Banks confirmed that now Basic excludes it.",
            "Payroll is separate, but Banks confirmed that this Basic plan excludes it.",
        ):
            _assert_vetoed(payroll_banks_ents, follow, payroll_tags)

        _assert_vetoed(banks_ents, "Banks confirmed that that is not included.", banks_tags)

        # 2. R17 P2 #1 & negative ownership guards (determiners inside prep complements, `that` pronouns, possessive `its`).
        for keep_follow in (
            "Payroll is separate because in the Basic plan it is not included.",
            "Payroll is separate because on our Basic plan it costs extra.",
            "Payroll is separate because in the new Basic plan it is not included.",
            "Payroll is separate because in this Basic plan it is not included.",
            "Payroll is separate because in that Basic plan it is not included.",
            "Payroll is separate because we confirmed that in the Basic plan it is not included.",
            "Payroll is separate because that is a feature Basic excludes.",
            "Payroll is separate because that replaced Basic.",
            "Payroll is separate, but its Basic integration is not included.",
        ):
            _assert_kept(payroll_pf["entities"], keep_follow, payroll_tags)

        _assert_kept(
            payroll_banks_ents,
            "Payroll is separate because Banks excluded that when Basic launched.",
            payroll_tags,
        )

        # 3. Codex R17 probe-only mutants: E04, E07, E09, E11, P01, P04, P12, P13.
        for follow in (
            "Payroll is separate, but Basic is the plan it is excluded from.",  # E04
            "Payroll is separate, but Basic is available and it is not included.",  # E09
            "Payroll is separate, but Basic itself excludes it.",  # E11
        ):
            _assert_vetoed(payroll_pf["entities"], follow, payroll_tags)

        _assert_kept(
            payroll_pf["entities"],
            "Payroll is separate because it is a feature Basic excludes.",  # E07
            payroll_tags,
        )

        # P01: literal part shortcut holds when a second item names Basic and SSO under Payroll.
        b_p01 = {
            **payroll_pf,
            "points": [
                *payroll_pf["points"],
                {"content": "Payroll mentions Basic and SSO.",
                 "quote": "Payroll mentions Basic and SSO.",
                 "about_entities": ["SSO", "Payroll"]},
            ],
        }
        assert _edges(dispatch_connections(b_p01)) == set()

        # P04: unowned clause match holds when Basic mentions "it".
        b_p04 = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": "Basic mentions it.", "quote": "Basic mentions it.",
                 "about_entities": ["SSO", "Basic"]},
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert _edges(dispatch_connections(b_p04)) == set()

        # P12: endpoint presence in pair ownership holds when a second item names Basic after Payroll.
        b_p12 = {
            **payroll_pf,
            "points": [
                *payroll_pf["points"],
                {"content": "Payroll is separate, but Basic is available.",
                 "quote": "Payroll is separate, but Basic is available.",
                 "about_entities": ["SSO", "Payroll"]},
            ],
        }
        assert _edges(dispatch_connections(b_p12)) == set()

        # P13: candidate-presence guard preserves edge when a second item mentions only Payroll and SSO.
        b_p13 = {
            **payroll_pf,
            "points": [
                *payroll_pf["points"],
                {"content": "Payroll mentions SSO.", "quote": "Payroll mentions SSO.",
                 "about_entities": ["SSO", "Payroll"]},
            ],
        }
        assert _edges(dispatch_connections(b_p13)) == {("Basic", "SSO")}

        # 4. R17 P1 #2: 3-level hierarchy evidence scoping (store-backed + in-batch + D1 controls).
        stored_theme = {"id": "obj-theme-1", "name": "Reliability Theme", "kind": "dev:theme"}
        child_pt = {
            "content": "Fix retry loop belongs to Retry Hardening Epic.",
            "pointKind": "statement",
            "about_entities": ["Fix retry loop", "Retry Hardening Epic"],
            "quote": "belongs to Retry Hardening Epic",
        }
        epic_pt = {
            "content": "Retry Hardening Epic advances Reliability Theme.",
            "pointKind": "statement",
            "about_entities": ["Retry Hardening Epic"],
            "quote": "advances Reliability Theme",
        }
        ents_issue_first = [
            {"name": "Fix retry loop", "kind": "dev:issue"},
            {"name": "Retry Hardening Epic", "kind": "dev:epic"},
        ]
        ents_epic_first = list(reversed(ents_issue_first))

        def _make_theme_decider(prompts_out: list[str]):
            def _decider(items):
                ans = {}
                for item_id, text, offered in items:
                    prompts_out.append(text)
                    ans[item_id] = (
                        "Reliability Theme" if "Reliability Theme" in offered else offered[0]
                    )
                return ans, {"calls": 1, "cost_usd": 0.0001, "cost_reported": True}
            return _decider

        for ents in (ents_issue_first, ents_epic_first):
            for use_turns in (False, True):
                prompts: list[str] = []
                batch = {
                    "entities": ents,
                    "points": [child_pt, epic_pt],
                    "events": [],
                    "relations": [],
                }
                kw = (
                    {"source_turns": [child_pt["content"], epic_pt["content"]]}
                    if use_turns else {}
                )
                res = dispatch_connections(
                    batch,
                    decider=_make_theme_decider(prompts),
                    store_entities={"reliability theme": dict(stored_theme)},
                    **kw,
                )
                rels = {(r["src"], r["dst"]) for r in res["relations"]}
                assert ("Retry Hardening Epic", "Fix retry loop") in rels, (ents, use_turns, rels)
                assert ("Reliability Theme", "Retry Hardening Epic") in rels, (ents, use_turns, rels)
                epic_prompts = [p for p in prompts if "Element (potential part): Retry Hardening Epic" in p]
                assert epic_prompts, (ents, use_turns, prompts)
                assert all("Fix retry loop" not in p for p in epic_prompts), epic_prompts

        # In-batch 3-level hierarchy (Reliability Theme in `entities`, item-only + source_turns).
        for use_turns in (False, True):
            prompts_ib: list[str] = []
            batch_ib = {
                "entities": [*ents_issue_first, {"name": "Reliability Theme", "kind": "dev:theme"}],
                "points": [child_pt, epic_pt],
                "events": [],
                "relations": [],
            }
            kw_ib = (
                {"source_turns": [child_pt["content"], epic_pt["content"]]}
                if use_turns else {}
            )
            res_ib = dispatch_connections(
                batch_ib,
                decider=_make_theme_decider(prompts_ib),
                **kw_ib,
            )
            rels_ib = {(r["src"], r["dst"]) for r in res_ib["relations"]}
            assert ("Reliability Theme", "Retry Hardening Epic") in rels_ib, (use_turns, rels_ib)
            epic_prompts_ib = [
                p for p in prompts_ib if "Element (potential part): Retry Hardening Epic" in p
            ]
            assert epic_prompts_ib, (use_turns, prompts_ib)
            assert all("Fix retry loop" not in p for p in epic_prompts_ib), epic_prompts_ib

        # Negative D1 safety controls: none of these may filter out child evidence or leak it upward.
        neg_cases: list[tuple[str, dict, dict]] = [
            (
                "contesting_child",
                {
                    "entities": ents_issue_first,
                    "points": [
                        {
                            "content": "Fix retry loop belongs to Retry Hardening Epic, which is not part of Reliability Theme.",
                            "pointKind": "statement",
                            "about_entities": ["Fix retry loop", "Retry Hardening Epic"],
                            "quote": "belongs to Retry Hardening Epic, which is not part of Reliability Theme.",
                        },
                        epic_pt,
                    ],
                    "events": [],
                    "relations": [],
                },
                {},
            ),
            (
                "multi_sentence_third_entity",
                {
                    "entities": [*ents_issue_first, {"name": "Payroll", "kind": "product-strategy:feature"}],
                    "points": [
                        {
                            "content": "Fix retry loop belongs to Retry Hardening Epic. Payroll closes Friday.",
                            "pointKind": "statement",
                            "about_entities": ["Fix retry loop", "Retry Hardening Epic"],
                            "quote": "Fix retry loop belongs to Retry Hardening Epic. Payroll closes Friday.",
                        },
                        epic_pt,
                    ],
                    "events": [],
                    "relations": [],
                },
                {},
            ),
            (
                "multi_line_child",
                {
                    "entities": [*ents_issue_first, {"name": "Payroll", "kind": "product-strategy:feature"}],
                    "points": [
                        {
                            "content": "Fix retry loop belongs to Retry Hardening Epic.\nPayroll closes Friday.",
                            "pointKind": "statement",
                            "about_entities": ["Fix retry loop", "Retry Hardening Epic"],
                            "quote": "Fix retry loop belongs to Retry Hardening Epic.\nPayroll closes Friday.",
                        },
                        epic_pt,
                    ],
                    "events": [],
                    "relations": [],
                },
                {},
            ),
            (
                "mismatched_quote",
                {
                    "entities": ents_issue_first,
                    "points": [
                        {
                            "content": "Fix retry loop belongs to Retry Hardening Epic.",
                            "pointKind": "statement",
                            "about_entities": ["Fix retry loop", "Retry Hardening Epic"],
                            "quote": "Retry Hardening Epic is standalone.",
                        },
                        epic_pt,
                    ],
                    "events": [],
                    "relations": [],
                },
                {},
            ),
            (
                "sole_child_item",
                {
                    "entities": ents_issue_first,
                    "points": [child_pt],
                    "events": [],
                    "relations": [],
                },
                {},
            ),
            (
                "source_turn_followed_by_contest",
                {
                    "entities": ents_issue_first,
                    "points": [child_pt, epic_pt],
                    "events": [],
                    "relations": [],
                },
                {
                    "source_turns": [
                        child_pt["content"],
                        "Actually, it is not included.",
                        epic_pt["content"],
                    ],
                },
            ),
            (
                "item_followed_by_contest",
                {
                    "entities": ents_issue_first,
                    "points": [
                        child_pt,
                        {
                            "content": "Actually, it is not included.",
                            "pointKind": "statement",
                            "about_entities": [],
                            "quote": "Actually, it is not included.",
                        },
                        epic_pt,
                    ],
                    "events": [],
                    "relations": [],
                },
                {},
            ),
            (
                "extra_non_child_tag",
                {
                    "entities": [*ents_issue_first, {"name": "Payroll", "kind": "product-strategy:feature"}],
                    "points": [
                        {
                            "content": "Fix retry loop belongs to Retry Hardening Epic.",
                            "pointKind": "statement",
                            "about_entities": ["Fix retry loop", "Retry Hardening Epic", "Payroll"],
                            "quote": "belongs to Retry Hardening Epic",
                        },
                        epic_pt,
                    ],
                    "events": [],
                    "relations": [],
                },
                {},
            ),
        ]
        for label, neg_batch, neg_kw in neg_cases:
            neg_prompts: list[str] = []
            neg_res = dispatch_connections(
                neg_batch,
                decider=_make_theme_decider(neg_prompts),
                store_entities={"reliability theme": dict(stored_theme)},
                **neg_kw,
            )
            neg_rels = {(r["src"], r["dst"]) for r in neg_res["relations"]}
            assert ("Reliability Theme", "Retry Hardening Epic") not in neg_rels, (label, neg_rels)
            assert [
                p for p in neg_prompts if "Element (potential part): Retry Hardening Epic" in p
            ] == [], (label, neg_prompts)

    # ── Round 19 (structural NP boundaries, embedded endpoint ownership, benign negations, hierarchy parity) ──

    def test_round19_structural_np_embedded_endpoint_benign_negation_and_hierarchy_parity(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        payroll_pf = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        banks_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        payroll_banks_ents = [
            *payroll_pf["entities"],
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]

        def _assert_vetoed(ents: list[dict], follow: str, tag_sets: Sequence[list[str]]) -> None:
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": payroll_pf["points"],
                 "events": [], "operators": [], "relations": []},
                source_turns=[intro, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            assert [p for p in self._choice_prompts(m_src.prompts) if "Element (potential part): SSO" in p] == [], follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [
                        *payroll_pf["points"],
                        {"content": follow, "quote": follow, "about_entities": tags},
                    ],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                assert [p for p in self._choice_prompts(m_it.prompts) if "Element (potential part): SSO" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(ents: list[dict], follow: str, tag_sets: Sequence[list[str]]) -> None:
            out_src = dispatch_connections(
                {"entities": ents, "points": payroll_pf["points"],
                 "events": [], "operators": [], "relations": []},
                source_turns=[intro, follow],
            )
            assert _edges(out_src) == {("Basic", "SSO")}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [
                        *payroll_pf["points"],
                        {"content": follow, "quote": follow, "about_entities": tags},
                    ],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", "SSO")}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        payroll_tags = (["SSO", "Payroll"], ["Basic", "Payroll"], [])
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])

        # 1. R18 P1 #1: multi-word / arbitrary-modifier endpoint NPs.
        for follow in (
            "Payroll is separate, but this updated Basic plan excludes it.",
            "Payroll is separate, but this new standard Basic plan excludes it.",
            "Payroll is separate, but we confirmed that this updated Basic plan excludes it.",
            "Payroll is separate, but this updated Basic excludes it.",
        ):
            _assert_vetoed(payroll_pf["entities"], follow, payroll_tags)

        for keep_follow in (
            "Payroll is separate because in the current Basic plan it is not included.",
            "Payroll is separate because in the new standard Basic plan it is not included.",
            "Payroll is separate because on our updated Basic plan it costs extra.",
            "Payroll is separate because that replaced Basic yesterday.",
            "Payroll is separate because this feature Basic excludes is costly.",
        ):
            _assert_kept(payroll_pf["entities"], keep_follow, payroll_tags)

        # 2. R18 P1 #2: embedded endpoint ownership across coordinated predicates.
        _assert_vetoed(banks_ents, "Banks confirmed that Basic is active and excludes it.", banks_tags)
        _assert_vetoed(
            payroll_banks_ents,
            "Payroll is separate, but Banks confirmed that Basic is active and excludes it.",
            payroll_tags,
        )
        _assert_vetoed(
            payroll_banks_ents,
            "Payroll is separate, but Banks confirmed that this updated Basic plan is active and excludes it.",
            payroll_tags,
        )
        _assert_kept(
            payroll_pf["entities"],
            "Payroll is separate, and Payroll mentions Basic in docs and it is not included.",
            payroll_tags,
        )
        _assert_kept(
            payroll_banks_ents,
            "Banks confirmed that Basic is active, but Payroll is separate and it is not included.",
            (["Basic", "Payroll"], []),
        )
        b_bp_sso = {
            "entities": payroll_banks_ents,
            "points": [
                *payroll_pf["points"],
                {
                    "content": "Banks confirmed that Basic is active, but Payroll is separate and it is not included.",
                    "quote": "Banks confirmed that Basic is active, but Payroll is separate and it is not included.",
                    "about_entities": ["SSO", "Payroll"],
                },
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert containment_proposal_grounding(
            b_bp_sso, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is True
        assert _edges(dispatch_connections(b_bp_sso)) == set()

        # 3. R18 P2 #4: benign-negation coordinated clauses + surviving mutants A4, A5, C4.
        for benign in (
            "Basic is the product we sell and it is not free.",
            "Basic is available and it is not expensive.",
            "Basic is available and it is great.",
            "Basic is available and Payroll is separate and it is not included.",
        ):
            _assert_kept(payroll_pf["entities"], benign, (["Basic"], []))
        _assert_kept(banks_ents, "Banks confirmed that Basic is active and it is not free.", (["Basic"], []))

        _assert_kept(
            payroll_pf["entities"],
            "Payroll is separate because we know that is a feature Basic excludes.",  # A4
            payroll_tags,
        )
        _assert_kept(
            payroll_pf["entities"],
            "Payroll is separate because we excluded that before Basic launched.",  # A5
            payroll_tags,
        )
        _assert_vetoed(
            payroll_pf["entities"],
            "Payroll is separate, but Basic: our team excluded it.",  # C4
            payroll_tags,
        )

        # 4. R18 P1 #3: unified hierarchy safety decision across stored AND in-batch themes.
        stored_theme = {"id": "obj-theme-1", "name": "Reliability Theme", "kind": "dev:theme"}
        ents_issue_first = [
            {"name": "Fix retry loop", "kind": "dev:issue"},
            {"name": "Retry Hardening Epic", "kind": "dev:epic"},
        ]
        child_pt = {
            "content": "Fix retry loop belongs to Retry Hardening Epic.",
            "pointKind": "statement",
            "about_entities": ["Fix retry loop", "Retry Hardening Epic"],
            "quote": "belongs to Retry Hardening Epic",
        }
        epic_pt = {
            "content": "Retry Hardening Epic advances Reliability Theme.",
            "pointKind": "statement",
            "about_entities": ["Retry Hardening Epic"],
            "quote": "advances Reliability Theme",
        }

        def _make_theme_decider(prompts_out: list[str]):
            def _decider(items):
                ans = {}
                for item_id, text, offered in items:
                    prompts_out.append(text)
                    ans[item_id] = (
                        "Reliability Theme" if "Reliability Theme" in offered else offered[0]
                    )
                return ans, {"calls": 1, "cost_usd": 0.0001, "cost_reported": True}
            return _decider

        r19_neg_cases: list[tuple[str, list[dict], list[dict], dict]] = [
            (
                "contest_tagged_epic",
                ents_issue_first,
                [
                    child_pt,
                    {
                        "content": "Actually, it is not included.",
                        "pointKind": "statement",
                        "about_entities": ["Retry Hardening Epic"],
                        "quote": "Actually, it is not included.",
                    },
                    epic_pt,
                ],
                {},
            ),
            (
                "contest_tagged_child",
                ents_issue_first,
                [
                    child_pt,
                    {
                        "content": "Actually, it is not included.",
                        "pointKind": "statement",
                        "about_entities": ["Fix retry loop"],
                        "quote": "Actually, it is not included.",
                    },
                    epic_pt,
                ],
                {},
            ),
            (
                "separate_correction_turn",
                ents_issue_first,
                [child_pt, epic_pt],
                {
                    "source_turns": [
                        child_pt["content"],
                        "Correction:",
                        "Actually, it is not included.",
                        epic_pt["content"],
                    ],
                },
            ),
            (
                "extra_payroll_tag_empty_quote_with_turns",
                [*ents_issue_first, {"name": "Payroll", "kind": "product-strategy:feature"}],
                [
                    {
                        "content": "Fix retry loop belongs to Retry Hardening Epic.",
                        "pointKind": "statement",
                        "about_entities": ["Fix retry loop", "Retry Hardening Epic", "Payroll"],
                        "quote": "",
                    },
                    epic_pt,
                ],
                {"source_turns": [child_pt["content"], epic_pt["content"]]},
            ),
        ]
        for mode in ("store", "in_batch"):
            for label, base_ents, pts, kw in r19_neg_cases:
                ents_m = (
                    base_ents
                    if mode == "store"
                    else [*base_ents, {"name": "Reliability Theme", "kind": "dev:theme"}]
                )
                extra_kw = {"store_entities": {"reliability theme": dict(stored_theme)}} if mode == "store" else {}
                prompts_neg: list[str] = []
                res_neg = dispatch_connections(
                    {"entities": ents_m, "points": pts, "events": [], "relations": []},
                    decider=_make_theme_decider(prompts_neg),
                    **extra_kw,
                    **kw,
                )
                rels_neg = {(r["src"], r["dst"]) for r in res_neg["relations"]}
                assert ("Reliability Theme", "Retry Hardening Epic") not in rels_neg, (mode, label, rels_neg)
                assert [
                    p for p in prompts_neg if "Element (potential part): Retry Hardening Epic" in p
                ] == [], (mode, label, prompts_neg)

        # Positive control: unrelated contested entity ("Legacy Billing") does NOT block clean hierarchy scoping.
        legacy_pt = {
            "content": "Legacy Billing is not supported.",
            "pointKind": "statement",
            "about_entities": ["Legacy Billing"],
            "quote": "Legacy Billing is not supported.",
        }
        for mode in ("store", "in_batch"):
            for use_turns in (False, True):
                ents_pos = [
                    *ents_issue_first,
                    {"name": "Legacy Billing", "kind": "product-strategy:feature"},
                ]
                if mode == "in_batch":
                    ents_pos.append({"name": "Reliability Theme", "kind": "dev:theme"})
                extra_kw = {"store_entities": {"reliability theme": dict(stored_theme)}} if mode == "store" else {}
                turn_kw = (
                    {"source_turns": [child_pt["content"], legacy_pt["content"], epic_pt["content"]]}
                    if use_turns else {}
                )
                prompts_pos: list[str] = []
                res_pos = dispatch_connections(
                    {"entities": ents_pos, "points": [child_pt, legacy_pt, epic_pt], "events": [], "relations": []},
                    decider=_make_theme_decider(prompts_pos),
                    **extra_kw,
                    **turn_kw,
                )
                rels_pos = {(r["src"], r["dst"]) for r in res_pos["relations"]}
                assert ("Reliability Theme", "Retry Hardening Epic") in rels_pos, (mode, use_turns, rels_pos)
                epic_prompts_pos = [
                    p for p in prompts_pos if "Element (potential part): Retry Hardening Epic" in p
                ]
                assert epic_prompts_pos, (mode, use_turns, prompts_pos)
                assert all("Fix retry loop" not in p for p in epic_prompts_pos), epic_prompts_pos

    # ── Round 20 (Unicode tokens, positive predicates, object-anaphor denials, O(1) entity hierarchy) ──

    def test_round20_unicode_tokens_positive_predicates_object_anaphor_and_entity_hierarchy(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        payroll_pf = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Payroll", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        payroll_tags = (["SSO", "Payroll"], ["Basic", "Payroll"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, "SSO"]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if "Element (potential part): SSO" in p] == [], follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if "Element (potential part): SSO" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            follow: str,
            tag_sets: Sequence[list[str]],
        ) -> None:
            out_src = dispatch_connections(
                {"entities": ents, "points": payroll_pf["points"],
                 "events": [], "operators": [], "relations": []},
                source_turns=[intro, follow],
            )
            assert _edges(out_src) == {("Basic", "SSO")}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [
                        *payroll_pf["points"],
                        {"content": follow, "quote": follow, "about_entities": tags},
                    ],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", "SSO")}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R19 P1 #1 + omits + surviving mutant C2.
        for follow in (
            "Basic is active but does not come with it.",
            "Basic is available and it is not bundled.",
            "Basic omits it.",
            "Basic is available and it is not shipped.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, (["Basic"], []))
        _assert_vetoed(
            payroll_pf["entities"],
            intro,
            "Payroll is separate, but this updated Basic omits it.",
            payroll_tags,
        )

        for benign in (
            "Basic is active and the report is wrong.",  # C2
            "Basic is the product we sell and it is not free.",
            "Basic is available and it is not expensive.",
            "Basic is available and really it is not free.",
        ):
            _assert_kept(basic_sso_ents, benign, (["Basic"], []))

        # 2. R19 P1 #2: non-ASCII entity names preserve full anchor during embedded-subject slicing.
        for name in ("Élite", "Básic"):
            u_ents = [
                {"name": name, "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ]
            _assert_vetoed(
                u_ents,
                f"{name} includes SSO.",
                f"Banks confirmed that {name} is active and excludes it.",
                (["SSO", "Banks"], [name, "Banks"], []),
                container=name,
            )

        # 3. R19 P1 #3: multi-word modifiers containing "cost" and 4+ modifiers (kills N3).
        for follow in (
            "Payroll is separate, but this low cost Basic plan excludes it.",
            "Payroll is separate, but this new low cost Basic plan excludes it.",
            "Payroll is separate, but this new standard enterprise Basic plan excludes it.",
        ):
            _assert_vetoed(payroll_pf["entities"], intro, follow, payroll_tags)

        # 4. R19 P2 #6 + E2: positive predicate evidence for embedded endpoints.
        for keep_follow in (
            "Payroll mentions Basic twice and it is not included.",
            "Payroll uses Basic internally and it is not included.",
            "Payroll mentions Basic frequently and it is not included.",
            "Payroll works in Basic daily and it is not included.",
            "Payroll says what is in Basic is fine and it is not included.",  # E2
        ):
            _assert_kept(payroll_pf["entities"], keep_follow, payroll_tags)

        # 5. General bare "Correction:" turn bridging + privacy control.
        for follow_c, expect_suppressed in (
            ("Actually, it is not included.", False),
            ("Payroll closes Friday. It is not included.", True),
        ):
            m_corr = self._rec_model()
            out_corr = dispatch_connections(
                payroll_pf,
                source_turns=[intro, "Correction:", follow_c],
                escalate=llm_choice.as_escalate(model=m_corr),
            )
            assert _edges(out_corr) == set(), (follow_c, out_corr["decisions"])
            corr_prompts = [p for p in self._choice_prompts(m_corr.prompts) if "Element (potential part): SSO" in p]
            if expect_suppressed:
                assert corr_prompts == [], (follow_c, corr_prompts)
            else:
                assert corr_prompts and all("Payroll" not in p for p in corr_prompts), (follow_c, corr_prompts)

        # 6. R19 P1 #4, P1 #5, P2 #7 + T3: entity-identity hierarchy filtering.
        stored_theme = {"id": "obj-theme-1", "name": "Reliability Theme", "kind": "dev:theme"}
        ents_issue_first = [
            {"name": "Fix retry loop", "kind": "dev:issue"},
            {"name": "Retry Hardening Epic", "kind": "dev:epic"},
        ]
        child_pt = {
            "content": "Fix retry loop belongs to Retry Hardening Epic.",
            "pointKind": "statement",
            "about_entities": ["Fix retry loop", "Retry Hardening Epic"],
            "quote": "belongs to Retry Hardening Epic",
        }
        epic_pt = {
            "content": "Retry Hardening Epic advances Reliability Theme.",
            "pointKind": "statement",
            "about_entities": ["Retry Hardening Epic"],
            "quote": "advances Reliability Theme",
        }

        def _make_theme_decider(prompts_out: list[str]):
            def _decider(items):
                ans = {}
                for item_id, text, offered in items:
                    prompts_out.append(text)
                    ans[item_id] = (
                        "Reliability Theme" if "Reliability Theme" in offered else offered[0]
                    )
                return ans, {"calls": 1, "cost_usd": 0.0001, "cost_reported": True}
            return _decider

        def _run_hier(mode: str, ents_base: list[dict], pts: list[dict], kw: dict):
            ents_m = (
                ents_base
                if mode == "store"
                else [*ents_base, {"name": "Reliability Theme", "kind": "dev:theme"}]
            )
            extra_kw = {"store_entities": {"reliability theme": dict(stored_theme)}} if mode == "store" else {}
            prompts_out: list[str] = []
            res = dispatch_connections(
                {"entities": ents_m, "points": pts, "events": [], "relations": []},
                decider=_make_theme_decider(prompts_out),
                **extra_kw,
                **kw,
            )
            rels = {(r["src"], r["dst"]) for r in res["relations"]}
            epic_prompts = [
                p for p in prompts_out if "Element (potential part): Retry Hardening Epic" in p
            ]
            return rels, epic_prompts

        # P1 #4: paraphrased source turns with extra-tagged empty-quote child item stay held.
        child_extra = {
            "content": "Fix retry loop belongs to Retry Hardening Epic.",
            "pointKind": "statement",
            "about_entities": ["Fix retry loop", "Retry Hardening Epic", "Payroll"],
            "quote": "",
        }
        ents_with_payroll = [*ents_issue_first, {"name": "Payroll", "kind": "product-strategy:feature"}]
        for mode in ("store", "in_batch"):
            for first_turn in (
                "Fix retry loop belongs to the Retry Hardening Epic.",
                "Fix retry loop is part of Retry Hardening Epic.",
            ):
                rels, ep = _run_hier(
                    mode, ents_with_payroll, [child_extra, epic_pt],
                    {"source_turns": [first_turn, epic_pt["content"]]},
                )
                assert ("Reliability Theme", "Retry Hardening Epic") not in rels, (mode, first_turn, rels)
                assert ep == [], (mode, first_turn, ep)

        # P1 #5: unrelated question and untagged unrelated-entity contest do NOT disable filtering.
        for mode in ("store", "in_batch"):
            for use_turns in (False, True):
                q_pt = {"content": "When is lunch?", "pointKind": "statement", "about_entities": [], "quote": "When is lunch?"}
                tk = {"source_turns": ["When is lunch?", child_pt["content"], epic_pt["content"]]} if use_turns else {}
                rels, ep = _run_hier(mode, ents_issue_first, [q_pt, child_pt, epic_pt], tk)
                assert ("Reliability Theme", "Retry Hardening Epic") in rels, (mode, use_turns, rels)
                assert ep and all("Fix retry loop" not in p for p in ep), (mode, use_turns, ep)

                p_untag = {
                    "content": "Payroll is not supported.",
                    "pointKind": "statement",
                    "about_entities": [],
                    "quote": "Payroll is not supported.",
                }
                tk_p = (
                    {"source_turns": [child_pt["content"], p_untag["content"], epic_pt["content"]]}
                    if use_turns else {}
                )
                rels_p, ep_p = _run_hier(mode, ents_with_payroll, [child_pt, p_untag, epic_pt], tk_p)
                assert ("Reliability Theme", "Retry Hardening Epic") in rels_p, (mode, use_turns, rels_p)
                assert ep_p and all("Fix retry loop" not in p for p in ep_p), (mode, use_turns, ep_p)

        # P2 #7: short epic quotes never protect the downward child turn.
        for mode in ("store", "in_batch"):
            for short_q in ("Retry Hardening", "Retry", "Epic"):
                epic_short = {**epic_pt, "quote": short_q}
                rels_s, ep_s = _run_hier(
                    mode, ents_issue_first, [child_pt, epic_short],
                    {"source_turns": [child_pt["content"], epic_pt["content"]]},
                )
                assert ("Reliability Theme", "Retry Hardening Epic") in rels_s, (mode, short_q, rels_s)
                assert ep_s and all("Fix retry loop" not in p for p in ep_s), (mode, short_q, ep_s)

        # T3: source-turn-only child contest disables filtering for that child.
        ents_legacy = [*ents_issue_first, {"name": "Legacy Billing", "kind": "product-strategy:feature"}]
        for mode in ("store", "in_batch"):
            rels_t3, ep_t3 = _run_hier(
                mode, ents_legacy, [child_pt, epic_pt],
                {
                    "source_turns": [
                        child_pt["content"],
                        "Fix retry loop is not supported by Legacy Billing.",
                        epic_pt["content"],
                    ],
                },
            )
            assert ("Reliability Theme", "Retry Hardening Epic") not in rels_t3, (mode, rels_t3)
            assert ep_t3 == [], (mode, ep_t3)

    # ── Round 21 (embedded predicates, PP boundaries, Unicode spans, bare headers, object anaphors) ──

    def test_round21_embedded_predicates_pp_boundaries_unicode_corrections_and_object_anaphors(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        payroll_ents = [
            *basic_sso_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        payroll_tags = (["SSO", "Payroll"], ["Basic", "Payroll"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            follow: str,
            tag_sets: Sequence[list[str]],
        ) -> None:
            pts0 = [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[intro, follow],
            )
            assert _edges(out_src) == {("Basic", "SSO")}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", "SSO")}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R20 P1 #1: embedded predicates with intervening adverbs or complementizer "that".
        for follow in (
            "Banks confirmed that Basic still is active and excludes it.",
            "Banks confirmed that Basic now ships and excludes it.",
            "Banks confirmed that Basic works and excludes it.",
            "Banks confirmed that our Basic plan works and excludes it.",
            "Banks say Basic still is active and excludes it.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags)

        for keep_follow in (
            "Payroll mentions Basic twice and it is not included.",
            "Payroll mentions that Basic plan twice and it is not included.",
            "Payroll mentions Basic internally and it is not included.",
        ):
            _assert_kept(payroll_ents, keep_follow, payroll_tags)

        # 2. R20 P1 #2 + N2 kill: PP adjunct boundaries and 4-modifier NP scan.
        for follow in (
            "Banks say under the newly published pricing rules Basic excludes it.",
            "Banks say under the newly published pricing rules our Basic plan excludes it.",
            "Banks say under the new rules Basic still is active and excludes it.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags)

        _assert_vetoed(
            payroll_ents,
            intro,
            "Payroll is separate, but this brand new standard enterprise Basic plan excludes it.",
            payroll_tags,
        )

        for keep_follow in (
            "Payroll mentions in the current Basic plan and it is not included.",
            "Payroll says with the low cost Basic tier and it is not included.",
        ):
            _assert_kept(payroll_ents, keep_follow, payroll_tags)

        # 3. R20 P1 #3: Unicode combining marks (Arabic damma, NFD) and curly apostrophes.
        for name in ("L\u2019Élite", "O\u2019Brian", "سُوق", "e\u0301lite", "İstanbul", "中文", "한글"):
            u_ents = [
                {"name": name, "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ]
            _assert_vetoed(
                u_ents,
                f"{name} includes SSO.",
                f"Banks confirmed that {name} is active and excludes it.",
                (["SSO", "Banks"], [name, "Banks"], []),
                container=name,
            )

        # 4. R20 P1 #4: bare Correction:/Update:/Note: headers preserve correction context + separate D1 turns.
        base_pf = {
            "entities": basic_sso_ents,
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        for hdr in ("Correction:", "Update:", "Note:"):
            for follow in ("Withdrawn.", "Retracted.", "This was a mistake.", "Never included."):
                out_off = dispatch_connections(
                    base_pf,
                    source_turns=[intro, hdr, follow],
                )
                assert _edges(out_off) == set(), (hdr, follow, out_off["decisions"])
                m_esc = self._rec_model()
                out_esc = dispatch_connections(
                    base_pf,
                    source_turns=[intro, hdr, follow],
                    escalate=llm_choice.as_escalate(model=m_esc),
                )
                assert _edges(out_esc) == set(), (hdr, follow, out_esc["decisions"])
                prompts = [p for p in self._choice_prompts(m_esc.prompts) if "Element (potential part): SSO" in p]
                assert prompts, (hdr, follow, m_esc.prompts)
                assert all(hdr in p and follow in p and f"{hdr} {follow}" not in p for p in prompts), (hdr, follow, prompts)

        m_priv = self._rec_model()
        out_priv = dispatch_connections(
            {
                "entities": banks_ents,
                "points": base_pf["points"],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=[intro, "Correction:", "Banks confirmed that was a mistake."],
            escalate=llm_choice.as_escalate(model=m_priv),
        )
        assert _edges(out_priv) == set(), out_priv["decisions"]
        assert [p for p in self._choice_prompts(m_priv.prompts) if "Element (potential part): SSO" in p] == []

        out_note_keep = dispatch_connections(
            base_pf,
            source_turns=[intro, "Note:", "Basic is $10/mo."],
        )
        assert _edges(out_note_keep) == {("Basic", "SSO")}, out_note_keep["decisions"]

        # 5. R20 P1 #5 & P2 #6: object-anaphor "one" denials and benign pricing negations.
        sec_intro = "Basic includes a Security Key."
        sec_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "Security Key", "kind": "product-strategy:feature"},
        ]
        sec_banks_ents = [
            *sec_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        for follow in (
            "Basic is available but does not come with one.",
            "Basic does not include one.",
            "Basic is available and omits one.",
            "Basic ships without one.",
        ):
            _assert_vetoed(
                sec_ents,
                sec_intro,
                follow,
                ([], ["Basic"], ["Security Key"]),
                part="Security Key",
            )
        _assert_vetoed(
            sec_banks_ents,
            sec_intro,
            "Banks confirmed that Basic is available but does not come with one.",
            (["Security Key"], ["Basic"], []),
            part="Security Key",
        )

        for benign in (
            "Basic is available and it really is not free.",
            "Basic is available and it is not that expensive.",
            "Basic is available and actually it really is not free.",
            "Basic is available and it is not one of the legacy plans.",
            "Basic is available and it does not have a single seat.",
        ):
            _assert_kept(basic_sso_ents, benign, (["Basic"], []))
        from tortoise.connection_dispatch import _has_object_anaphor, _raw_token_seq
        assert _has_object_anaphor(_raw_token_seq("it does not cost one dollar.")) is True
        assert _has_object_anaphor(_raw_token_seq("it does not cost anything.")) is False

        # 6. Multi-child hierarchy filtering coverage (H13/H14): clean child filtered, contested child holds epic.
        stored_theme = {"id": "obj-theme-1", "name": "Reliability Theme", "kind": "dev:theme"}
        ents_two_children = [
            {"name": "Fix retry loop", "kind": "dev:issue"},
            {"name": "Audit cache leak", "kind": "dev:issue"},
            {"name": "Retry Hardening Epic", "kind": "dev:epic"},
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        clean_child_pt = {
            "content": "Fix retry loop belongs to Retry Hardening Epic.",
            "pointKind": "statement",
            "about_entities": ["Fix retry loop", "Retry Hardening Epic"],
            "quote": "belongs to Retry Hardening Epic",
        }
        second_child_pt = {
            "content": "Audit cache leak belongs to Retry Hardening Epic.",
            "pointKind": "statement",
            "about_entities": ["Audit cache leak", "Retry Hardening Epic"],
            "quote": "belongs to Retry Hardening Epic",
        }
        contested_child_pt = {
            "content": "Audit cache leak is not supported by Payroll.",
            "pointKind": "statement",
            "about_entities": ["Audit cache leak", "Payroll"],
            "quote": "Audit cache leak is not supported by Payroll.",
        }
        epic_pt = {
            "content": "Retry Hardening Epic advances Reliability Theme.",
            "pointKind": "statement",
            "about_entities": ["Retry Hardening Epic"],
            "quote": "advances Reliability Theme",
        }

        def _make_theme_decider(prompts_out: list[str]):
            def _decider(items):
                ans = {}
                for item_id, text, offered in items:
                    prompts_out.append(text)
                    ans[item_id] = (
                        "Reliability Theme" if "Reliability Theme" in offered else offered[0]
                    )
                return ans, {"calls": 1, "cost_usd": 0.0001, "cost_reported": True}
            return _decider

        for mode in ("store", "in_batch"):
            ents_m = (
                ents_two_children
                if mode == "store"
                else [*ents_two_children, {"name": "Reliability Theme", "kind": "dev:theme"}]
            )
            extra_kw = {"store_entities": {"reliability theme": dict(stored_theme)}} if mode == "store" else {}
            prompts_neg: list[str] = []
            res_neg = dispatch_connections(
                {
                    "entities": ents_m,
                    "points": [clean_child_pt, second_child_pt, contested_child_pt, epic_pt],
                    "events": [], "relations": [],
                },
                source_turns=[
                    clean_child_pt["content"],
                    second_child_pt["content"],
                    contested_child_pt["content"],
                    epic_pt["content"],
                ],
                decider=_make_theme_decider(prompts_neg),
                **extra_kw,
            )
            rels_neg = {(r["src"], r["dst"]) for r in res_neg["relations"]}
            epic_prompts_neg = [
                p for p in prompts_neg if "Element (potential part): Retry Hardening Epic" in p
            ]
            assert ("Reliability Theme", "Retry Hardening Epic") not in rels_neg, (mode, rels_neg)
            assert epic_prompts_neg == [], (mode, epic_prompts_neg)

            prompts_pos: list[str] = []
            res_pos = dispatch_connections(
                {
                    "entities": ents_m,
                    "points": [clean_child_pt, second_child_pt, epic_pt],
                    "events": [], "relations": [],
                },
                source_turns=[clean_child_pt["content"], second_child_pt["content"], epic_pt["content"]],
                decider=_make_theme_decider(prompts_pos),
                **extra_kw,
            )
            rels_pos = {(r["src"], r["dst"]) for r in res_pos["relations"]}
            epic_prompts_pos = [
                p for p in prompts_pos if "Element (potential part): Retry Hardening Epic" in p
            ]
            assert ("Reliability Theme", "Retry Hardening Epic") in rels_pos, (mode, rels_pos)
            assert epic_prompts_pos, (mode, prompts_pos)
            assert all(
                "Fix retry loop" not in p and "Audit cache leak" not in p
                for p in epic_prompts_pos
            ), (mode, epic_prompts_pos)

    # ── Round 22 (combining-mark D1, NFKC spans, universal nothing, chained headers, predicates) ──

    def test_round22_combining_mark_d1_halfwidth_kana_nothing_chained_headers_and_predicates(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _contains_anchor,
            _has_object_anaphor,
            _raw_token_seq,
            _tokenise,
            _tokenise_with_spans,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        payroll_ents = [
            *basic_sso_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        payroll_tags = (["SSO", "Payroll"], ["Basic", "Payroll"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            follow: str,
            tag_sets: Sequence[list[str]],
        ) -> None:
            pts0 = [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[intro, follow],
            )
            assert _edges(out_src) == {("Basic", "SSO")}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", "SSO")}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R21 P1 #1: D1 disclosure and anchor boundaries for names ending in combining marks.
        for third_name in ("सुरक्षा", "สวัสดี"):
            d1_ents = [
                *basic_sso_ents,
                {"name": third_name, "kind": "product-strategy:customerSegment"},
            ]
            m_d1 = self._rec_model()
            out_d1 = dispatch_connections(
                {
                    "entities": d1_ents,
                    "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                source_turns=[intro, "Correction:", f"SSO is not included for {third_name}."],
                escalate=llm_choice.as_escalate(model=m_d1),
            )
            assert _edges(out_d1) == set(), (third_name, out_d1["decisions"])
            assert [p for p in self._choice_prompts(m_d1.prompts) if "Element (potential part): SSO" in p] == [], (third_name, m_d1.prompts)

            u_ents = [
                {"name": third_name, "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ]
            _assert_vetoed(
                u_ents,
                f"{third_name} includes SSO.",
                f"Banks confirmed that {third_name} is active and excludes it.",
                (["SSO", "Banks"], [third_name, "Banks"], []),
                container=third_name,
            )

        assert _contains_anchor("SSO is not included for सुरक्षागार्ड.", "सुरक्षा") is False
        assert _contains_anchor("cafe\u0301", "cafe") is False
        assert _contains_anchor("cafe\u0301s", "cafe\u0301") is False

        # 2. R21 P1 #2: universal denial "nothing" and source-prefilter "anything".
        sec_intro = "Basic includes a Security Key."
        sec_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "Security Key", "kind": "product-strategy:feature"},
        ]
        for follow in (
            "Basic includes nothing.",
            "Basic comes with nothing.",
            "Basic is available but comes with nothing.",
            "Basic does not include anything.",
            "Basic is available and nothing is bundled.",
        ):
            _assert_vetoed(
                sec_ents,
                sec_intro,
                follow,
                ([], ["Basic"], ["Security Key"]),
                part="Security Key",
            )
        _assert_kept(basic_sso_ents, "Basic is available and it costs nothing.", (["Basic"], []))
        _assert_kept(basic_sso_ents, "Basic is available, where nothing changes.", (["Basic"], []))

        # 3. R21 P1 #3 + R21 mutation gaps: trailing modifiers, preceding denial, "of" guard.
        for follow in (
            "Basic does not include one automatically.",
            "Basic does not come with one as standard.",
            "Basic does not include one automatically by default.",
        ):
            _assert_vetoed(
                sec_ents,
                sec_intro,
                follow,
                ([], ["Basic"], ["Security Key"]),
                part="Security Key",
            )

        out_prec = dispatch_connections(
            {
                "entities": sec_ents,
                "points": [{"content": sec_intro, "quote": sec_intro, "about_entities": ["Basic", "Security Key"]}],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=["Basic does not include one. Basic includes a Security Key."],
        )
        assert _edges(out_prec) == set(), out_prec["decisions"]

        assert _has_object_anaphor(_raw_token_seq("Basic includes one of the legacy plans.")) is True
        for benign_one in (
            "Basic is available and it is not one of the legacy plans.",
            "Basic is available and it does not have a daily limit.",
        ):
            _assert_kept(basic_sso_ents, benign_one, (["Basic"], []))

        # 4. R21 P1 #4 & P2 #8: embedded predicates with multi-adverb chains and benign mentions.
        for follow in (
            "Banks confirmed that Basic plan works and excludes it.",
            "Banks confirmed that Basic plan still works and excludes it.",
            "Banks say Basic still really is active and excludes it.",
            "Banks say Basic still very much is active and excludes it.",
            "Banks say under the newly published pricing rules Basic still very much is active and excludes it.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags)

        for keep_follow in (
            "Banks mention that Basic twice today and it is not included.",
            "Banks mention that Basic internally today and it is not included.",
            "Banks mention that Basic every week and it is not included.",
        ):
            _assert_kept(banks_ents, keep_follow, banks_tags)
        _assert_kept(payroll_ents, "Payroll mentions that Basic plan twice and it is not included.", payroll_tags)

        # 5. R21 P1 #5: chained bare headers preserve separate turns and D1 suppression.
        base_pf = {
            "entities": basic_sso_ents,
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out_chain_off = dispatch_connections(
            base_pf,
            source_turns=[intro, "Note:", "Correction:", "Withdrawn."],
        )
        assert _edges(out_chain_off) == set(), out_chain_off["decisions"]
        m_chain = self._rec_model()
        out_chain = dispatch_connections(
            base_pf,
            source_turns=[intro, "Note:", "Correction:", "Withdrawn."],
            escalate=llm_choice.as_escalate(model=m_chain),
        )
        assert _edges(out_chain) == set(), out_chain["decisions"]
        chain_prompts = [p for p in self._choice_prompts(m_chain.prompts) if "Element (potential part): SSO" in p]
        assert chain_prompts, m_chain.prompts
        assert all(
            "Note:" in p and "Correction:" in p and "Withdrawn." in p and "Correction: Withdrawn." not in p
            for p in chain_prompts
        ), chain_prompts

        m_chain_priv = self._rec_model()
        out_chain_priv = dispatch_connections(
            {
                "entities": banks_ents,
                "points": base_pf["points"],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=[intro, "Note:", "Correction:", "Banks confirmed that was a mistake."],
            escalate=llm_choice.as_escalate(model=m_chain_priv),
        )
        assert _edges(out_chain_priv) == set(), out_chain_priv["decisions"]
        assert [p for p in self._choice_prompts(m_chain_priv.prompts) if "Element (potential part): SSO" in p] == []

        out_trailing = dispatch_connections(
            base_pf,
            source_turns=[intro, "Note:", "Correction:"],
        )
        assert _edges(out_trailing) == {("Basic", "SSO")}, out_trailing["decisions"]

        # 6. R21 P1 #6 + ß offset mutation kill: half-width katakana NFKC parity.
        assert _tokenise("ｶﾞﾗｽ") == _tokenise_with_spans("ｶﾞﾗｽ")[1] == ["ガラス"]
        assert _tokenise("ﾊﾟﾝ") == _tokenise_with_spans("ﾊﾟﾝ")[1] == ["パン"]
        assert _tokenise_with_spans("ß Basic")[2] == [0, 2]
        hw_ents = [
            {"name": "ｶﾞﾗｽ", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        _assert_vetoed(
            hw_ents,
            "ｶﾞﾗｽ includes SSO.",
            "Banks confirmed that ｶﾞﾗｽ is active and excludes it.",
            (["SSO", "Banks"], ["ｶﾞﾗｽ", "Banks"], []),
            container="ｶﾞﾗｽ",
        )

        # 7. R21 P2 #7: end-to-end benign negated pricing vs affirmative pricing veto.
        for benign_price in (
            "Basic is available and it does not cost a dollar.",
            "Basic is available and it does not charge extra.",
        ):
            _assert_kept(basic_sso_ents, benign_price, (["Basic"], []))

        for aff_price in (
            "It costs $10.",
            "It does not cost one dollar, it costs $10.",
        ):
            out_price = dispatch_connections(
                base_pf,
                source_turns=[intro, aff_price],
            )
            assert _edges(out_price) == set(), (aff_price, out_price["decisions"])

    # ── Round 23 (Thai/Lao SARA AM D1, subject nothing, object tails, finite-verb embedded clauses) ──

    def test_round23_thai_lao_d1_subject_nothing_object_tails_and_finite_verb_predicates(self) -> None:
        import unicodedata

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _contains_anchor,
            _has_entitlement_restriction,
            _has_negative_nothing,
            _has_object_anaphor,
            _normalize_width_and_fold,
            _raw_token_seq,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        sec_intro = "Basic includes a Security Key."
        sec_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "Security Key", "kind": "product-strategy:feature"},
        ]
        sec_tags = ([], ["Basic"], ["Security Key"])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R22 P1 #1: Thai/Lao SARA AM compatibility decomposition preserves D1 suppression & symbol distinction.
        for third_name in ("น้ำ", "ກຳ"):
            nfkc_name = unicodedata.normalize("NFKC", third_name)
            for reg_name, body_name in ((third_name, nfkc_name), (nfkc_name, third_name)):
                d1_ents = [
                    *basic_sso_ents,
                    {"name": reg_name, "kind": "product-strategy:customerSegment"},
                ]
                m_d1 = self._rec_model()
                out_d1 = dispatch_connections(
                    {
                        "entities": d1_ents,
                        "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
                        "events": [], "operators": [], "relations": [],
                    },
                    source_turns=[intro, "Note:", "Correction:", f"SSO is not included for {body_name}."],
                    escalate=llm_choice.as_escalate(model=m_d1),
                )
                assert _edges(out_d1) == set(), (reg_name, body_name, out_d1["decisions"])
                assert [p for p in self._choice_prompts(m_d1.prompts) if "Element (potential part): SSO" in p] == [], (reg_name, body_name, m_d1.prompts)
        assert _normalize_width_and_fold("ⒶⒾ ² ③ \ufb01") == "ⓐⓘ ² ③ fi"
        assert _normalize_width_and_fold("ⒶⒾ ² ③ \ufb01") != "ai 2 3 fi"

        # 2. R22 P1 #2: universal subject "nothing" denials.
        for follow in (
            "Nothing is included in Basic.",
            "Nothing is bundled with Basic.",
            "Nothing ships with Basic.",
            "Basic is available and nothing comes with it.",
            "Nothing comes with Basic.",
        ):
            _assert_vetoed(sec_ents, sec_intro, follow, sec_tags, part="Security Key")

        # 3. R22 P1 #3: multi-word and multi--ly object denial tails vs benign numeral.
        for follow in (
            "Basic does not include one right now.",
            "Basic does not include one free of charge.",
            "Basic does not include one entirely automatically.",
            "Basic does not include one completely automatically by default.",
        ):
            _assert_vetoed(sec_ents, sec_intro, follow, sec_tags, part="Security Key")
        _assert_kept(basic_sso_ents, intro, "Basic is available and it does not have a free seat.", (["Basic"], []))

        # 4. R22 P2 #4: benign "nothing else" and "nothing to do with".
        for benign_nothing in (
            "Basic includes nothing else.",
            "Basic has nothing to do with payroll.",
        ):
            _assert_kept(sec_ents, sec_intro, benign_nothing, (["Basic"], []), part="Security Key")
            _assert_kept(basic_sso_ents, intro, benign_nothing, (["Basic"], []))

        # 5. R22 P2 #5: benign multi-word adjuncts vs finite-verb embedded clauses.
        for keep_follow in (
            "Banks mention that Basic plan several times and it is not included.",
            "Banks mention that Basic plan last week and it is not included.",
            "Banks mention that Basic plan each month and it is not included.",
            "Banks mention that Basic plan three times and it is not included.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        for veto_follow in (
            "Banks confirmed that Basic plan works and excludes it.",
            "Banks confirmed that Basic plan changed and excludes it.",
        ):
            _assert_vetoed(banks_ents, intro, veto_follow, banks_tags)

        # 6. R22 P2 #6: pricing polarity symmetry and R22 cost-negation mutation kills.
        for benign_price in (
            "Basic is available and it does not cost anything.",
            "Basic is available and it never charges anything.",
        ):
            _assert_kept(basic_sso_ents, intro, benign_price, (["Basic"], []))
        assert _has_entitlement_restriction(
            _raw_token_seq("It not only costs $10 but also takes time."),
            "It not only costs $10 but also takes time.",
        ) is True
        assert _has_entitlement_restriction(
            _raw_token_seq("It never charges extra."),
            "It never charges extra.",
        ) is False
        assert _has_entitlement_restriction(
            _raw_token_seq("No extra cost $10"),
            "No extra cost $10",
        ) is False

        # 7. Remaining R22 mutation kills.
        assert _contains_anchor("सुरक्षागार्ड", "गार्ड") is False
        assert _has_negative_nothing(["where", "nothing", "changes"]) is False
        assert _has_negative_nothing(["nothing", "changes"]) is False
        assert _has_object_anaphor(["if", "anything", "changes"]) is False

    # ── Round 24 (irregular past predicates, exclusive nothing, unified free tails, plural/ago guards) ──

    def test_round24_irregular_predicates_exclusive_nothing_modified_free_and_plural_nouns(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        sec_intro = "Basic includes a Security Key."
        sec_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "Security Key", "kind": "product-strategy:feature"},
        ]
        sec_tags = ([], ["Basic"], ["Security Key"])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R23 P1 #1: irregular past-tense embedded predicates.
        for follow in (
            "Banks confirmed that Basic plan grew and excludes it.",
            "Banks confirmed that Basic plan went live and excludes it.",
            "Banks confirmed that Basic plan sold well and excludes it.",
            "Banks confirmed that Basic grew and excludes it.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags)

        # 2. R23 P1 #2: exclusive "nothing other than" / "nothing beyond" denials.
        for follow in (
            "Basic includes nothing other than support.",
            "Basic includes nothing beyond support.",
            "Basic includes nothing other than payroll.",
        ):
            _assert_vetoed(sec_ents, sec_intro, follow, sec_tags, part="Security Key")

        # 3. R23 P1 #3 + R23 mutation survivors: modified "free" tails, "away", "any".
        for follow in (
            "Basic does not include one completely free of charge.",
            "Basic does not include one absolutely free of charge.",
            "Basic does not include one entirely free.",
            "Basic does not include one right away.",
            "Basic does not include one any longer.",
        ):
            _assert_vetoed(sec_ents, sec_intro, follow, sec_tags, part="Security Key")
        _assert_kept(
            basic_sso_ents, intro,
            "Basic is available and it does not have a completely free seat.",
            (["Basic"], []),
        )

        # 4. R23 P2 #4: plural entity head nouns and "<unit> ago" temporal adjuncts.
        for keep_follow in (
            "Banks mention that Basic plans twice and it is not included.",
            "Banks mention that Basic features twice and it is not included.",
            "Banks mention that Basic plan weeks ago and it is not included.",
            "Banks mention that Basic plan months ago and it is not included.",
            "Banks mention that Basic plan days ago and it is not included.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        # 5. R23 P2 #5 + R23 mutation survivor: additive subject "Nothing else/more" and object "nothing more".
        for benign_nothing in (
            "Nothing else is included in Basic.",
            "Nothing more is included in Basic.",
            "Basic includes nothing more.",
        ):
            _assert_kept(sec_ents, sec_intro, benign_nothing, (["Basic"], []), part="Security Key")

        assert containment_proposal_grounding(
            {
                "entities": basic_sso_ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {
                        "content": "Basic includes nothing else besides SSO.",
                        "quote": "Basic includes nothing else besides SSO.",
                        "about_entities": ["Basic", "SSO"],
                    },
                ],
                "events": [], "operators": [], "relations": [],
            },
            src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is True

    # ── Round 25 (structural VP coordination, exclusive more than, terminal too & modified free tails) ──

    def test_round25_exclusive_more_than_coordinated_vp_and_modified_free_tails(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        sec_intro = "Basic includes a Security Key."
        sec_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "Security Key", "kind": "product-strategy:feature"},
        ]
        sec_tags = ([], ["Basic"], ["Security Key"])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R24 P1 #1 + R24 survivor: exclusive "nothing more/else/further than/except".
        for follow in (
            "Nothing more than support is included in Basic.",
            "Basic includes nothing more than support.",
            "Basic includes nothing else except support.",
            "Basic includes nothing further than support.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
            _assert_vetoed(sec_ents, sec_intro, follow, sec_tags, part="Security Key")

        _assert_kept(basic_sso_ents, intro, "Nothing further is included in Basic.", (["Basic"], []))

        # 2. R24 P1 #2 & P1 #4 + R24 survivor: structural VP coordination across homographs and irregulars.
        for follow in (
            "Banks confirmed that Basic plans ahead and excludes it.",
            "Banks confirmed that Basic plan hit capacity and excludes it.",
            "Banks confirmed that Basic plan shut down and excludes it.",
            "Banks confirmed that Basic plan split and excludes it.",
            "Banks confirmed that Basic ran and excludes it.",
            "Banks confirmed that Basic plan hit capacity and it does not come with one.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags)

        # 3. R24 P1 #3 & P1 #5: terminal "too" and modified "free" + temporal/additive tails.
        for follow in (
            "Basic does not include one too.",
            "Basic does not include one completely free either.",
            "Basic does not include one entirely free anymore.",
            "Basic does not include one free right now.",
        ):
            _assert_vetoed(sec_ents, sec_intro, follow, sec_tags, part="Security Key")
        _assert_kept(
            basic_sso_ents, intro,
            "Basic is available and it does not have a completely free seat.",
            (["Basic"], []),
        )

        # 4. R24 P2 #6 + R24 survivor: past-participle modifiers, plural tiers, and intervening third-party isolation.
        for keep_follow in (
            "Banks reviewed that Basic plan sold in Canada and it is not included.",
            "Banks mention that Basic tiers twice and it is not included.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        _assert_kept(
            banks_payroll_ents, intro,
            "Banks reviewed that Basic plan sold in Canada, Payroll is separate and excludes it.",
            (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], []),
        )

    # ── Round 26 (exclusive nothing but/besides/beyond/apart from, part-affirming exceptions, reporting-verb coordination & pred_i guard) ──

    def test_round26_exclusive_nothing_but_besides_part_affirmation_and_passive_coord(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        payroll_ents = [
            *basic_sso_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        sec_intro = "Basic includes a Security Key."
        sec_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "Security Key", "kind": "product-strategy:feature"},
        ]
        sec_tags = ([], ["Basic"], ["Security Key"])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        def _assert_grounded(
            ents: list[dict],
            first_sent: str,
            follow: str,
            expected: bool,
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            for tags in (["Basic", part], ["Basic"], []):
                b = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is expected, (follow, tags, expected)
                _gb, rec = _ground_model_containment_proposals(
                    {**b, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                if expected:
                    assert rec.get("containment_kept", 0) == 1, (follow, tags, rec)
                else:
                    assert rec.get("containment_kept", 0) == 0, (follow, tags, rec)
                    assert rec.get("containment_refused", 0) >= 1, (follow, tags, rec)

        # 1. R25 P1 #1: exclusive nothing + but/besides/beyond/apart from, plus comma-split contrast.
        for follow in (
            "Basic includes nothing further but support.",
            "Nothing further but support is included in Basic.",
            "Basic includes nothing else besides support.",
            "Nothing else besides support is included in Basic.",
            "Basic includes nothing further beyond support.",
            "Basic includes nothing else apart from support.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
            _assert_vetoed(sec_ents, sec_intro, follow, sec_tags, part="Security Key")

        _assert_kept(
            payroll_ents, intro,
            "Basic includes nothing else, but Payroll is separate and it is not included.",
            (["Basic", "Payroll"], []),
        )
        comma_sso_payroll = {
            "entities": payroll_ents,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {
                    "content": "Basic includes nothing else, but Payroll is separate and it is not included.",
                    "quote": "Basic includes nothing else, but Payroll is separate and it is not included.",
                    "about_entities": ["SSO", "Payroll"],
                },
            ],
            "events": [], "operators": [], "relations": [],
        }
        assert containment_proposal_grounding(
            comma_sso_payroll, src="Basic", dst="SSO", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature",
        )["grounded"] is True
        _gb, c_rec = _ground_model_containment_proposals(
            {**comma_sso_payroll, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
        )
        assert c_rec.get("containment_kept", 0) == 1, c_rec

        # 2. R25 P2 #4: exclusive exceptions naming the actual part ground; false-positive traps refuse.
        for affirm_follow in (
            "Basic includes nothing more than SSO.",
            "Basic includes nothing else besides SSO.",
            "Basic includes nothing further but SSO.",
            "Basic includes nothing else except SSO.",
            "Basic includes nothing else except for SSO.",
            "Basic includes nothing other than SSO.",
            "Basic includes nothing beyond SSO.",
            "Nothing more than SSO is included in Basic.",
        ):
            _assert_grounded(basic_sso_ents, intro, affirm_follow, True)
        _assert_grounded(
            sec_ents, sec_intro,
            "Basic includes nothing more than a Security Key.",
            True, part="Security Key",
        )

        for trap_follow in (
            "Basic includes nothing more than support for SSO.",
            "Basic includes nothing more than SSO docs.",
            "Basic includes nothing more than SSO in Europe.",
            "Basic includes nothing more than SSO if upgraded.",
            "Basic includes nothing more than SSO for an extra fee.",
            "Basic includes nothing more than SSO, except on weekends.",
            "Basic includes nothing further but SSO, but it is optional.",
            "Basic used to include nothing more than SSO.",
            "Nothing more than SSO is excluded from Basic.",
        ):
            _assert_grounded(basic_sso_ents, intro, trap_follow, False)

        # 3. R25 P1 #2 + R25 mutation survivors: passive/entitlement coordinated denials, subjectless VP, object anaphor, indirect object.
        for follow in (
            "Banks confirmed that Basic launched but it is not included by default.",
            "Banks confirmed that Basic launched but it costs extra.",
            "Banks confirmed that Basic launched but it is sold separately.",
            "Banks said that Basic launched but that costs extra.",
            "Banks told us that Basic launched but it is not included by default.",
            "Banks confirmed that Basic launched and excludes this feature.",
            "Banks confirmed that Basic plan hit capacity and we do not ship one.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 4. R25 P2 #3 + R25/R26 kept mutation killers.
        for keep_follow in (
            "Banks reviewed that Basic plan and excluded it from their report.",
            "Banks reviewed that Basic and excludes it.",
            "Banks reviewed that Basic plan sold in Canada and excluded it from their report.",
            "Banks confirmed that Basic plan and excluded it from their report.",
            "Banks confirmed that Basic launched and this report excluded payroll.",
            "Banks confirmed that Basic launched and it is not free.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        # Conservative fail-closed boundary (R32): clause-taking matrix verb + non-empty PP tail vetoes.
        _assert_vetoed(
            banks_ents, intro,
            "Banks confirmed that Basic plan in Canada and excluded it from their report.",
            banks_tags, check_d1_banks=True,
        )

        _assert_kept(
            banks_payroll_ents, intro,
            "Banks confirmed that Basic launched, but Payroll is separate and it is not included.",
            (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], []),
        )

    # ── Round 27 (fail-safe that-clauses, coordinated complement scope, present-tense exceptions & R26 survivors) ──

    def test_round27_fail_safe_that_clauses_coord_scope_and_present_tense_exceptions(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _split_clauses,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        emb_intro = "Basic includes Embedded Analytics."
        emb_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "Embedded Analytics", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        def _assert_grounded(
            ents: list[dict],
            first_sent: str,
            follow: str,
            expected: bool,
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            for tags in (["Basic", part], ["Basic"], []):
                b = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is expected, (follow, tags, expected)
                _gb, rec = _ground_model_containment_proposals(
                    {**b, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                if expected:
                    assert rec.get("containment_kept", 0) == 1, (follow, tags, rec)
                else:
                    assert rec.get("containment_kept", 0) == 0, (follow, tags, rec)
                    assert rec.get("containment_refused", 0) >= 1, (follow, tags, rec)

        # 1. R26 P1 #1: all three reproducers plus indirect-object, PP, and adverb variants.
        for follow in (
            "Banks mentioned that Basic launched and excludes this feature.",
            "Banks told customers that Basic launched and excludes this feature.",
            "Banks confirmed that Basic in Canada launched and excludes this feature.",
            "Banks confirmed that Basic in the EU launched and excludes this feature.",
            "Banks mentioned that Basic launched but it is not included by default.",
            "Banks told customers that Basic launched but it costs extra.",
            "Banks confirmed that Basic in Canada launched but it is sold separately.",
            "Banks confirmed that Basic plans carefully and excludes it.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 2. Kept cases killing Round 27 adjunct-only and NP-object mutations.
        for keep_follow in (
            "Banks confirmed that Basic plan yesterday and it is not included.",
            "Banks audited that Basic plan sold in Canada and excluded it from their report.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        # Conservative fail-closed boundary (R32): clause-taking matrix verb + non-empty PP tail vetoes.
        _assert_vetoed(
            banks_ents, intro,
            "Banks confirmed that Basic plan in the EU and excluded it from their report.",
            banks_tags, check_d1_banks=True,
        )

        # 3. R26 P1 #2: coordinated complement scope traps refused; flat coordinated complements grounded.
        for trap_follow in (
            "Basic includes nothing but documentation about MFA and SSO.",
            "Basic includes nothing but documentation regarding MFA and SSO.",
            "Basic includes nothing but documentation covering MFA and SSO.",
            "Basic includes nothing but notes linked to MFA and SSO.",
            "Basic includes nothing but guides called MFA and SSO.",
        ):
            _assert_grounded(basic_sso_ents, intro, trap_follow, False)

        # Multi-item coordinated exceptions are conservatively refused (sole-part direct exceptions only).
        for coord_follow in (
            "Basic includes nothing but support and SSO.",
            "Basic includes nothing but billing and SSO.",
            "Basic includes nothing but a curated guide and SSO.",
        ):
            _assert_grounded(basic_sso_ents, intro, coord_follow, False)

        # 4. R26 P2 #3: active past-tense and temporal qualification traps refused; present passive/copular/part-name positives grounded.
        for past_follow in (
            "Basic included nothing but SSO.",
            "Basic previously included nothing but SSO.",
            "Basic once included nothing but SSO.",
            "Basic previously includes nothing but SSO.",
            "Basic will include nothing but SSO.",
            "Nothing more than SSO came with Basic.",
            "Basic has included nothing but SSO.",
        ):
            _assert_grounded(basic_sso_ents, intro, past_follow, False)

        for present_follow in (
            "Nothing more than SSO is currently included in Basic.",
            "Nothing more than SSO is part of Basic.",
        ):
            _assert_grounded(basic_sso_ents, intro, present_follow, True)
        _assert_grounded(
            emb_ents, emb_intro,
            "Basic includes nothing but Embedded Analytics.",
            True, part="Embedded Analytics",
        )

        # 5. Remaining R26 mutation survivors: aside from and parenthesized capture in _split_clauses.
        for surv_follow in (
            "Basic includes nothing else aside from support.",
            "Basic includes nothing else (it is not included).",
        ):
            _assert_vetoed(basic_sso_ents, intro, surv_follow, ([], ["Basic"], ["SSO"]))
        assert _split_clauses("nothing (SSO) here") == ["nothing", "SSO", "here"]

    # ── Round 28 (sole-part present exceptions, proper-noun PPs, plural-verb coordination & R27 survivors) ──

    def test_round28_sole_part_present_exceptions_proper_noun_pps_and_plural_verb_coord(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        def _assert_grounded(
            ents: list[dict],
            first_sent: str,
            follow: str,
            expected: bool,
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            for tags in (["Basic", part], ["Basic"], []):
                b = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is expected, (follow, tags, expected)
                _gb, rec = _ground_model_containment_proposals(
                    {**b, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                if expected:
                    assert rec.get("containment_kept", 0) == 1, (follow, tags, rec)
                else:
                    assert rec.get("containment_kept", 0) == 0, (follow, tags, rec)
                    assert rec.get("containment_refused", 0) >= 1, (follow, tags, rec)

        # 1. R27 P1 #1: plural-verb homographs, infinitive `to` complement, and capitalized PP + verb.
        for follow in (
            "Banks confirmed that Basic plans every day and excludes this feature.",
            "Banks confirmed that Basic plans to expand and excludes this feature.",
            "Banks confirmed that Basic plans to expand but it is not included by default.",
            "Banks confirmed that Basic in New York launched and excludes this feature.",
            "Banks confirmed that Basic in the United States launched and excludes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 2. R27 P2 #3 + R27 survivor: `discussed` NP-object verb and plural `plans and excluded`.
        for keep_follow in (
            "Banks discussed that Basic plan sold in Canada and excluded it from their report.",
            "Banks confirmed that Basic plans and excluded them from their report.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        # Conservative fail-closed boundary (R32): clause-taking matrix verb + non-empty PP tails veto.
        for pp_follow in (
            "Banks confirmed that Basic plan in Canada and excluded it from their report.",
            "Banks confirmed that Basic plan in New York and excluded it from their report.",
            "Banks confirmed that Basic plan in the United States and excluded it from their report.",
            "Banks confirmed that Basic plan in the Republic of Ireland and excluded it from their report.",
        ):
            _assert_vetoed(banks_ents, intro, pp_follow, banks_tags, check_d1_banks=True)

        # 3. R27 P1 #2 & P2 #4: nested/parenthetical/coordinated descriptions and prospective/infinitive future traps refused.
        for trap_follow in (
            "Basic includes nothing but documentation (MFA and SSO).",
            "Basic includes nothing but a video we call MFA and SSO.",
            "Basic includes nothing but documentation re MFA and SSO.",
            "Basic includes nothing but SSO (docs).",
            "Basic includes nothing but SSO and MFA documentation.",
            "Basic is going to include nothing but SSO.",
            "Basic plans to include nothing but SSO.",
            "Basic is scheduled to include nothing but SSO.",
            "Basic has plans to include nothing but SSO.",
            "Basic has to include nothing but SSO.",
            "Nothing more than SSO is going to be part of Basic.",
            "Nothing more than SSO is scheduled to be included in Basic.",
        ):
            _assert_grounded(basic_sso_ents, intro, trap_follow, False)

        # 4. Sole-part direct present-tense positives + R27 immediate-`is` passive survivor.
        for affirm_follow in (
            "Nothing more than SSO is included in Basic.",
            "Nothing more than SSO is a member of Basic.",
            "Nothing more than SSO comes with Basic.",
            "Basic comes with nothing more than SSO.",
            "Basic includes nothing more than SSO.",
            "Basic includes nothing else besides SSO.",
        ):
            _assert_grounded(basic_sso_ents, intro, affirm_follow, True)

    # ── Round 29 (explicit complementizer that+<det>, caps guard, to-recipient PPs, prospective stops & leading adverbs) ──

    def test_round29_explicit_comp_that_caps_guard_to_recipient_pps_prospective_stops_and_leading_advs(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        audit_intro = "Basic includes an Audit Log."
        audit_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "Audit Log", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        def _assert_grounded(
            ents: list[dict],
            first_sent: str,
            follow: str,
            expected: bool,
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            for tags in (["Basic", part], ["Basic"], []):
                b = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is expected, (follow, tags, expected)
                _gb, rec = _ground_model_containment_proposals(
                    {**b, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                if expected:
                    assert rec.get("containment_kept", 0) == 1, (follow, tags, rec)
                else:
                    assert rec.get("containment_kept", 0) == 0, (follow, tags, rec)
                    assert rec.get("containment_refused", 0) >= 1, (follow, tags, rec)

        # 1. R28 P1 #1: explicit complementizer `that <det>` after discussion verbs.
        for follow in (
            "Banks discussed that the Basic plan changed and no longer includes this feature.",
            "Banks reviewed that our Basic plan launched and excludes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 2. R28 P1 #2: full and partial ALL-CAPS shouting.
        for follow in (
            "BANKS CONFIRMED THAT BASIC IN NEW YORK LAUNCHED AND EXCLUDES THIS FEATURE.",
            "Banks confirmed that BASIC IN NEW YORK LAUNCHED and excludes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 3. R28 P2 #5 + `to` infinitive exclusions + `showed` stays open.
        for follow in (
            "Banks confirmed that Basic plans to expand and still excludes this feature.",
            "Banks confirmed that Basic plans to expand and now excludes this feature.",
            "Banks confirmed that Basic plans to expand and already excludes this feature.",
            "Banks confirmed that Basic plans to expand and explicitly excludes this feature.",
            "Banks confirmed that Basic plans every day and still excludes this feature.",
            "Banks confirmed that Basic plans to pass but it is not included by default.",
            "Banks confirmed that Basic plans to focus but it is not included by default.",
            "Banks showed that Basic launched and excludes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 4. R28 P2 #3 + R28 mutation killers (NP-object transfer verbs, leading adverb + past `-ed`, intervening `Payroll`).
        for keep_follow in (
            "Banks sent that Basic plan to regulators and excluded it from their report.",
            "Banks forwarded that Basic plan to us and excluded it from their report.",
            "Banks confirmed that Basic plans and still excluded them from their report.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        # Conservative fail-closed boundary (R32): clause-taking matrix verbs + non-empty PP tails veto.
        for pp_follow in (
            "Banks showed that Basic plan to the board and excluded it from their report.",
            "Banks showed that Basic plan to regulators and excluded it from their report.",
            "Banks showed that Basic plan to us and excluded it from their report.",
            "Banks showed that Basic plan to Acme and excluded it from their report.",
            "Banks confirmed that Basic plan in canada and excluded it from their report.",
            "Banks confirmed that Basic plan in the US West and excluded it from their report.",
        ):
            _assert_vetoed(banks_ents, intro, pp_follow, banks_tags, check_d1_banks=True)

        _assert_kept(
            banks_payroll_ents, intro,
            "Banks confirmed that Basic plans and excluded them, Payroll is separate and excludes this feature.",
            (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], []),
        )

        # 5. R28 P2 #4 + R28 mutation killers (prospective stops, split infinitives, modals, bare `(SSO)`, outside-span participle).
        for trap_follow in (
            "Nothing but SSO belongs to Basic starting next month.",
            "Nothing more than SSO sits inside Basic starting next week.",
            "Basic plans to one day include nothing but SSO.",
            "Basic must include nothing but SSO.",
            "Basic can include nothing but SSO.",
            "Basic includes nothing but (SSO).",
            "Basic included support and includes nothing but SSO.",
        ):
            _assert_grounded(basic_sso_ents, intro, trap_follow, False)

        # 6. Direct present-tense sole-part positives + `an`/`the` article skip.
        for affirm_follow in (
            "Nothing more than SSO belongs to Basic.",
            "Nothing more than SSO sits inside Basic.",
        ):
            _assert_grounded(basic_sso_ents, intro, affirm_follow, True)
        _assert_grounded(
            audit_ents, audit_intro,
            "Basic includes nothing more than an Audit Log.",
            True, part="Audit Log",
        )

    # ── Round 30 (indefinite/possessive comp that, caps verb guard, recipient them/to-NPs, prepositional to, subject container boundary) ──

    def test_round30_indefinite_comp_that_caps_verb_guard_recipient_them_and_subj_container_boundary(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        def _assert_grounded(
            ents: list[dict],
            first_sent: str,
            follow: str,
            expected: bool,
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            for tags in (["Basic", part], ["Basic"], []):
                b = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is expected, (follow, tags, expected)
                _gb, rec = _ground_model_containment_proposals(
                    {**b, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                if expected:
                    assert rec.get("containment_kept", 0) == 1, (follow, tags, rec)
                else:
                    assert rec.get("containment_kept", 0) == 0, (follow, tags, rec)
                    assert rec.get("containment_refused", 0) >= 1, (follow, tags, rec)

        # 1. R29 P1 #1: indefinite `a` (dropped by tokenizer) and possessive determiners after `that`.
        for follow in (
            "Banks discussed that a Basic plan changed and no longer includes this feature.",
            "Banks discussed that your Basic plan changed and no longer includes this feature.",
            "Banks discussed that a new Basic plan changed and no longer includes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 2. R29 P1 #2: ALL-CAPS shouting and short-token verbs inside PP tails.
        for follow in (
            "Banks confirmed that BASIC IN THE US IS NEW and excludes this feature.",
            "Banks confirmed that BASIC IN THE US RAN and excludes this feature.",
            "Banks confirmed that Basic in the US IS NEW and excludes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 3. R29 P2 #3 & #4: NP-object verb keeps recipient PP; clause-taking `showed` + non-empty PP vetoes (R32).
        _assert_kept(
            banks_ents, intro,
            "Banks discussed that Basic plan with them and excluded it from their report.",
            banks_tags,
        )
        for pp_follow in (
            "Banks showed that Basic plan to them and excluded it from their report.",
            "Banks showed that Basic plan to her and excluded it from their report.",
            "Banks showed that Basic plan to the new board and excluded it from their report.",
            "Banks showed that Basic plan to senior regulators and excluded it from their report.",
            "Banks showed that Basic plan to management and excluded it from their report.",
            "Banks showed that Basic plan to NATO and excluded it from their report.",
            "Banks showed that Basic to NATO and excluded it from their report.",
            "Banks showed that Basic to the new board and excluded it from their report.",
        ):
            _assert_vetoed(banks_ents, intro, pp_follow, banks_tags, check_d1_banks=True)

        # 4. R29 P2 #5: prepositional `to` before finite 3sg `-s` verb keeps grounding.
        _assert_grounded(
            basic_sso_ents, intro,
            "Basic as sold to customers includes nothing but SSO.",
            True,
        )

        # 5. R29 P2 #6: subject-position `nothing` exception requires clean end-of-sentence container PP.
        for trap_follow in (
            "Nothing but SSO belongs to Basic in two weeks.",
            "Nothing more than SSO is included in Basic by Q3.",
            "Nothing more than SSO is included in Basic in Europe.",
            "Nothing more than SSO is included in two weeks.",
            "Nothing more than SSO is included starting Monday.",
            "Nothing more than SSO is included next month.",
        ):
            _assert_grounded(basic_sso_ents, intro, trap_follow, False)

        for affirm_follow in (
            "Nothing more than SSO is included in the Basic plan.",
            "Nothing more than SSO is included.",
        ):
            _assert_grounded(basic_sso_ents, intro, affirm_follow, True)

    # ── Round 31 (explicit comp that tail, recipient predicate, fullwidth a, final ALL-CAPS, possessives) ──

    def test_round31_explicit_comp_that_tail_recipient_predicate_fullwidth_a_and_final_caps(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R30 P1 #1: recipient guard must not absorb relative clauses or finite predicates.
        for follow in (
            "Banks confirmed that the Basic plan to which customers subscribed changed and no longer includes this feature.",
            "Banks confirmed that Basic plan to which customers subscribed changed and no longer includes this feature.",
            "Banks confirmed that Basic plan to the board changed and no longer includes this feature.",
            "Banks confirmed that Basic plan to the US RAN and no longer includes this feature.",
            "Banks confirmed that Basic plan to her changed and no longer includes this feature.",
            "Banks confirmed that Basic plans to EXPAND but it is not included by default.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 2. R30 P1 #2: recipient pronoun must not suppress subsequent predicates.
        for follow in (
            "Banks confirmed that the Basic plan with them changed and no longer includes this feature.",
            "Banks confirmed that Basic plan with them changed and no longer includes this feature.",
            "Banks confirmed that the Basic plan with them excludes this feature.",
            "Banks confirmed that Basic plan with them in Canada changed and no longer includes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # Conservative fail-closed boundary (R32): clause-taking matrix verbs + non-empty PP tails veto.
        for pp_follow in (
            "Banks showed that Basic plan to them in Canada and excluded it from their report.",
            "Banks showed that Basic plan to them yesterday and excluded it from their report.",
            "Banks showed that Basic plan to the Bank of England and excluded it from their report.",
            "Banks confirmed that Basic plan in the US and excluded it from their report.",
        ):
            _assert_vetoed(banks_ents, intro, pp_follow, banks_tags, check_d1_banks=True)

        # 3. R30 P2 #3: fullwidth indefinite article and complementizer after width folding.
        for follow in (
            "Banks discussed that \uff41 Basic plan changed and no longer includes this feature.",
            "Banks discussed that \uff21 Basic plan changed and no longer includes this feature.",
            "Banks discussed \uff54\uff48\uff41\uff54 \uff41 Basic plan changed and no longer includes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 4. R30 P2 #4: mixed-case final or consecutive ALL-CAPS tokens mistaken for proper nouns.
        for follow in (
            "Banks confirmed that Basic in the US RAN and no longer includes this feature.",
            "Banks confirmed that Basic in New York RAN and no longer includes this feature.",
            "Banks confirmed that Basic in the US RAN West and no longer includes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 5. R30 mutation survivor: individual possessive determiners after `that`.
        for follow in (
            "Banks discussed that my Basic plan changed and no longer includes this feature.",
            "Banks discussed that his Basic plan changed and no longer includes this feature.",
            "Banks discussed that her Basic plan changed and no longer includes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

    # ── Round 32 (structural fail-closed boundary: delete _is_bare_pp_tail heuristic) ──

    def test_round32_structural_fail_closed_clause_taking_tails_and_np_object_recipients(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R31 P1 #1 irregular finite verbs and conservative clause-taking verb non-empty tails.
        for follow in (
            "Banks confirmed that Basic service to Europe shrank and no longer includes this feature.",
            "Banks confirmed that the Basic service to Europe shrank and no longer includes this feature.",
            "Banks showed that Basic service to Europe shrank and no longer includes this feature.",
            "Banks confirmed that Basic plan in the US grew and no longer includes this feature.",
            "Banks showed that Basic plan to the board of directors and excluded it from their report.",
            "Banks showed that Basic plan to Acme LLC and excluded it from their report.",
            "Banks showed that Basic plan to her CEO and excluded it from their report.",
            "Banks showed that Basic plan to them in Canada yesterday and excluded it from their report.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 2. _endpoint_governs_clause explicit-complementizer and predicate-starter mutation killers.
        for follow in (
            "Banks discussed that the Basic plan with them changed and no longer includes this feature.",
            "Banks discussed that \uff41 Basic plan with them changed and no longer includes this feature.",
            "Banks discussed that Basic plan with them excludes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 3. Strict NP-object matrix verbs keep arbitrary recipient/location/time modifiers; empty-tail clause-taking verbs stay kept.
        for keep_follow in (
            "Banks sent that Basic plan to the board of directors and excluded it from their report.",
            "Banks sent that Basic plan to Acme LLC and excluded it from their report.",
            "Banks sent that Basic plan to her CEO and excluded it from their report.",
            "Banks sent that Basic plan to them in Canada yesterday and excluded it from their report.",
            "Banks discussed that Basic plan with them in Canada yesterday and excluded it from their report.",
            "Banks discussed that Basic plan sold to them in Canada yesterday and excluded it from their report.",
            "Banks showed that Basic plan and excluded it from their report.",
            "Banks confirmed that Basic service and excluded it from their report.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

    # ── Round 33 (NP-object-only ownership, explicit comp precedence, -ly/last guards, relative boundaries) ──

    def test_round33_np_object_only_ownership_explicit_comp_precedence_and_relative_boundaries(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R32 P1 #1: direct denial matrix verbs are clause-taking and must not cede ownership.
        for follow in (
            "Banks deny that Basic comes with it.",
            "Banks denied that Basic comes with it.",
            "Banks disputed that Basic comes with it.",
            "Banks deny that Basic launched and excludes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 2. R32 P1 #2: explicit complementizer precedence, -ly verb guard, and `last` homograph removal.
        for follow in (
            "Banks confirmed that the Basic plans apply today but it is not included.",
            "Banks confirmed that the Basic plans last two years but it is not included.",
            "Banks confirmed that the Basic plans today but it is not included.",
            "Banks confirmed that Basic plans apply today but it is not included.",
            "Banks confirmed that Basic plans last two years but it is not included.",
            "Banks confirmed that Basic plans last a week but it is not included.",
            "Banks confirmed that Basic reply today and no longer includes this feature.",
            "Banks confirmed that Basic apply today and no longer includes this feature.",
            "Banks confirmed that Basic fly today and no longer includes this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 3. R32 P2 #1 & #2: definite/bare NP-object recipients and `whose`/`whom` relative boundaries.
        for keep_follow in (
            "Banks sent the Basic plan to them and excluded it from their report.",
            "Banks sent Basic to them and excluded it from their report.",
            "Banks reviewed the Basic plan whose price was high and excluded it from their report.",
            "Banks reviewed Basic whom management had approved and excluded it from their report.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

    # ── Round 34 (explicit endpoint corrections, action NP objects, boundary guards) ──

    def test_round34_explicit_endpoint_corrections_action_np_objects_and_boundary_guards(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R33 P1 #1: explicit subsequent corrections after third-party clauses mentioning `Basic`.
        for follow in (
            "Banks sent Basic to them, but it no longer includes this feature.",
            "Banks reviewed the Basic plan whose price was high, but it does not include this feature.",
            "Banks sent Basic to them, but this feature is not included.",
            "Banks sent Basic to them, but it does not include it.",
            "Banks sent the Basic plan which does not include this feature to them and excluded it from their report.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        _assert_kept(
            banks_ents, intro,
            "Banks sent Basic to them and they excluded it from their report.",
            banks_tags,
        )
        _assert_kept(
            banks_payroll_ents, intro,
            "Banks sent Basic to them, and Payroll is separate, and it does not include this feature.",
            (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], []),
        )

        # 2. R33 P2 #1: ordinary object-taking actions keep ownership.
        for keep_follow in (
            "Banks removed that Basic plan from their website and excluded it from their report.",
            "Banks deleted that Basic plan from their website and excluded it from their report.",
            "Banks excluded that Basic plan from their website and excluded it from their report.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        # 3. Additional boundary findings: single-digit / fullwidth gap after `last`, hyphenated `-ly` verb, relative scan.
        for follow in (
            "Banks confirmed that Basic plans last 1 week but it is not included.",
            "Banks confirmed that Basic plans last \uff11 week but it is not included.",
            "Banks confirmed that Basic plans auto-apply today but it is not included.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        _assert_kept(
            banks_ents, intro,
            "Banks sent the Basic plan whose price was high to them and excluded it from their report.",
            banks_tags,
        )

    # ── Round 35 (relative denials, action exclusions, leading clauses, report PP, mutation killers) ──

    def test_round35_relative_denials_action_exclusions_leading_clauses_and_report_pp(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R34 P1 #1: relative-clause denials and coordinated subjectless denials.
        for follow in (
            "Banks reviewed the Basic plan which is missing this feature.",
            "Banks reviewed the Basic plan which ships separately from this feature.",
            "Banks reviewed the Basic plan which does not come with it.",
            "Banks reviewed the Basic plan which is available to them but does not include this feature.",
            "Banks reviewed the Basic plan which is available to them but is missing this feature.",
            "Banks reviewed the Basic plan which is available to them but does not come with it.",
            "Banks reviewed the Basic plan which is available to them but lacks it.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        _assert_kept(
            banks_ents, intro,
            "Banks reviewed the Basic plan which is available to them and excluded it from their report.",
            banks_tags,
        )

        # 2. R34 P1 #2: action-verb ownership followed by explicit containment denials.
        for follow in (
            "Banks removed that Basic plan from sale because it lacks it.",
            "Banks removed that Basic plan from sale because it excludes it.",
            "Banks removed that Basic plan from sale because it does not come with it.",
            "Banks removed that Basic plan from sale because it doesn't come with it.",
            "Banks removed that Basic plan from sale because it does not have it.",
            "Banks removed that Basic plan from sale because it costs extra.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 3. R34 P1 #3: leading clauses and intervening parentheticals vs intervening third-party subjects.
        for follow in (
            "Yesterday, Banks sent Basic to them, but this feature is not included.",
            "Yesterday, Banks sent Basic to them, but it does not come with it.",
            "Basic launched yesterday, according to Banks, but it does not include this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        _assert_kept(
            banks_payroll_ents, intro,
            "Yesterday, Banks sent Basic to them, and Payroll is separate, and it does not include this feature.",
            (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], []),
        )

        # 4. R34 P2 #1 (conservative fail-closed boundary, R38): explicit part-noun
        # exclusions veto rather than using lexical report-attachment heuristics.
        for follow in (
            "Banks sent Basic to them, but this feature was excluded from their report.",
            "Banks sent Basic to them, but this feature is not included in their report.",
            "Banks sent Basic to them, but this feature was omitted from their summary.",
            "Banks sent Basic to them, but this feature was left out of their notes.",
            "Banks sent Basic to them, but this feature is not included in their region.",
            "Banks sent Basic to them, but this feature is not included in their account.",
            "Banks sent Basic to them, but this feature is not included in their deployment.",
            "Banks sent Basic to them, but this feature is not included in their plan.",
            "Banks sent Basic to them, but this feature is not included in their contract.",
            "Banks sent Basic to them, but this feature is not included based on their report.",
            "Banks sent Basic to them, but this feature is not included according to their report.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 5. R34 mutation-survivor killers.
        for keep_follow in (
            "Banks removed Basic for them and excluded it from their report.",
            "Banks confirmed that Basic plans and auto-reply omits it from their report.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

    # ── Round 36 (unified clause ownership, predicate-governed report exclusion, standalone come/have denials) ──

    def test_round36_unified_clause_ownership_report_governance_and_standalone_denials(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R35 P1 #1: predicate-governed report exclusions vs evidential attributions & non-report heads.
        for follow in (
            "Banks sent Basic to them, but this feature is not included in their plan as noted in their report.",
            "Banks sent Basic to them, but this feature is not included in their plan as confirmed in their own report.",
            "Banks sent Basic to them, but this feature is not included in their plan as documented in their report.",
            "Banks sent Basic to them, but this feature is not included as noted in their report.",
            "Banks sent Basic to them, but this feature is not included in their audit plan.",
            "Banks sent Basic to them, but this feature is not included in their report unless upgraded.",
            "Banks sent Basic to them, but this feature is not included in their report separately.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # Conservative fail-closed boundary (R38): explicit part-noun exclusions veto
        # rather than attempting lexical report-attachment exemptions.
        for follow in (
            "Banks sent Basic to them, but this feature was excluded from their own report.",
            "Banks sent Basic to them, but this feature was excluded from their most recent quarterly report.",
            "Banks sent Basic to them, but this feature was excluded from their report yesterday.",
            "Banks sent Basic to them, but this feature has not been included in their report.",
            "Banks sent Basic to them, but this feature is missing from their report.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 2. R35 P1 #2: shared present-tense coordinated relative denials vs matrix actions.
        for follow in (
            "Banks reviewed the Basic plan which is available to them but excludes it.",
            "Banks reviewed the Basic plan which is available to them but omits it.",
            "Banks reviewed the Basic plan which is available to them but is missing it.",
            "Banks reviewed the Basic plan which is available to them but costs extra.",
            "Banks reviewed the Basic plans which are available to them but do not include this feature.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        for keep_follow in (
            "Banks reviewed that Basic and excludes it.",
            "Banks reviewed Basic and withdrew this feature from the agenda.",
            "Banks reviewed Basic and got this feature removed from the agenda.",
            "Banks reviewed Basic and do not include it in the report.",
            "Banks reviewed Basic and excluded this feature from consideration.",
            "Banks reviewed the Basic plan which is available to them and withdrew this feature from the agenda.",
            "Banks reviewed the Basic plan which is available to them and do not include it in the report.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        # 3. R35 P1 #3: standalone `come with` and `have` denials.
        for follow in (
            "It does not come with it.",
            "It does not have it.",
            "It doesn't come with it.",
            "It doesn't have it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for keep_follow in (
            "It does not come with a warranty.",
            "It has no issues.",
        ):
            _assert_kept(basic_sso_ents, intro, keep_follow, ([], ["Basic"]))

        # 4. R35 P2 #4: benign past-tense relative clauses & recipient availability vs genuine contests.
        for keep_follow in (
            "Banks reviewed the Basic plan which was available to them.",
            "Banks reviewed the Basic plan which was available to them and excluded it from their report.",
            "Banks reviewed the Basic plan which was offered to them and excluded it from their report.",
            "Banks sent Basic to them, and it was available to them.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        for follow in (
            "Banks reviewed the Basic plan which was missing this feature.",
            "Banks reviewed the Basic plan which was not available to them.",
            "Banks reviewed the Basic plan which was available to them but excludes it.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 5. R35 P2 #6 & skipped-subject reset mutation killer.
        payroll_tags = (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], [])
        for keep_follow in (
            "Yesterday, Banks sent Basic to them, and today Payroll is separate, and it does not come with it.",
            "Yesterday, Banks sent Basic to them, and Payroll is separate from Basic, and it does not include this feature.",
            "Payroll is separate from Basic, and it does not include this feature.",
            "Yesterday, Banks sent Basic to them, and Payroll told them it was separate, and it does not include this feature.",
        ):
            _assert_kept(banks_payroll_ents, intro, keep_follow, payroll_tags)

    # ── Round 37 (prepositional endpoints, relative direct denials, report NP boundaries, Grammarly, direct obj anaphors) ──

    def test_round37_structural_boundaries_prepositional_endpoints_rel_denials_report_np_and_direct_obj(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        grammarly_ents = [
            *basic_sso_ents,
            {"name": "Grammarly", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R36 P1 #1: prepositional endpoints preserve subsequent denials vs contrast complements.
        for follow in (
            "Banks switched to Basic, but this feature is not included.",
            "Banks signed up for Basic, but this feature is not included.",
            "Banks subscribed to the Basic plan, but this feature is not included.",
            "Banks upgraded to Basic, but it does not include this feature.",
            "Banks switched to the Basic plan which is missing this feature.",
            "Banks switched to the Basic plan which is available to them but excludes it.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        payroll_tags = (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], [])
        for keep_follow in (
            "Payroll is unrelated to Basic, and it does not include this feature.",
            "Payroll is different from Basic, and it does not include this feature.",
        ):
            _assert_kept(banks_payroll_ents, intro, keep_follow, payroll_tags)

        # 2. R36 P1 #2: relative-clause direct denials + standalone parity.
        for follow in (
            "Banks reviewed the Basic plan which is sold without it.",
            "Banks reviewed the Basic plan which does not provide access to it.",
            "Banks reviewed the Basic plan which does not include any of it.",
            "Banks reviewed the Basic plan which does not support it.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        for follow in (
            "It is sold without it.",
            "It does not support it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R36 P1 #3 + report-head mutation killer + coordinated-complement gap.
        for follow in (
            "Banks sent Basic to them, but this feature is not included in their account per their report.",
            "Banks sent Basic to them, but this feature is not included in their deployment per their report.",
            "Banks sent Basic to them, but this feature is not included in their email account.",
            "Banks sent Basic to them, but this feature was excluded from their report and their plan.",
            "Banks sent Basic to them, but this feature was excluded from their report and from their plan.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # Conservative fail-closed boundary (R38): explicit part-noun exclusions and
        # plural-ambiguous active VPs veto rather than using report-noun heuristics.
        for follow in (
            "Banks sent Basic to them, but this feature was excluded from their report and their summary.",
            "Banks sent Basic to them, but this feature was excluded from their report by mistake.",
            "Banks sent Basic to them, but this feature was excluded from their report for clarity.",
            "Banks sent Basic to them, but this feature was excluded from their report with approval.",
            "Banks sent Basic to them, but this feature was excluded from their report last week.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 4. R36 P2 #4: registered entity name ending in `-ly`.
        grammarly_tags = (["SSO", "Grammarly"], ["Basic", "Grammarly"], [])
        for keep_follow in (
            "Grammarly is separate, and it does not include this feature.",
            "Today Grammarly is separate, and it does not include this feature.",
        ):
            _assert_kept(grammarly_ents, intro, keep_follow, grammarly_tags)

        # 6. R36 P2 #6 (conservative fail-closed boundary, R38): plural-ambiguous active
        # VPs coordinated with an open plural relative clause veto.
        for follow in (
            "Banks reviewed the Basic plans which are available to them and do not include it in their report.",
            "Banks reviewed the Basic plans which are available to them and exclude it from their report.",
            "Banks reviewed the Basic plans which are available to them and do not include this feature in their report.",
            "Banks reviewed the Basic plans which are available to them but do not include it in their account per their report.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 7. R36 P2 #7: negated possession with unrelated objects vs direct object anaphors.
        for keep_follow in (
            "We do not have to configure it.",
            "It does not have the problem.",
        ):
            _assert_kept(basic_sso_ents, intro, keep_follow, ([], ["Basic"]))

        for follow in (
            "It does not have one.",
            "It does not come with one.",
            # Round 63 fail-closed boundary: PP-embedded object anaphors route to Stage-3.
            "It does not come with a warranty for it.",
            "It does not come with the warranty for it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 8. R36 mutation survivor 2: item-ownership `unlocked` check.
        _assert_vetoed(
            banks_ents, intro,
            "Banks reviewed the Basic plan which is available to them but is missing the feature.",
            banks_tags, check_d1_banks=True,
        )

    # ── Round 38 (fail-closed report boundary, governed containment objects, rel negation, contrast complements) ──

    def test_round38_fail_closed_report_boundary_governed_objects_rel_negation_and_contrast_complements(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        payroll_tags = (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R37 P1 #1: modifiers, partitive quantifiers, and access/support complements.
        for follow in (
            "It does not come standard with it.",
            "It does not come free with it.",
            "It does not come with any of it.",
            "It does not have any of it.",
            "It does not have access to it.",
            "It does not have support for it.",
            "It does not ship standard with it.",
            "It does not include any of it.",
            "It does not provide access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R37 P1 #2 + fail-closed report boundary vs pure-syntax third-party matrix controls.
        for follow in (
            "Banks sent Basic to them, but this feature was excluded from their report by mistake and was never included in their plan.",
            "Banks sent Basic to them, but this feature was excluded from their report by mistake and is not available in their plan.",
            "Banks sent Basic to them, but this feature was excluded from their report with approval and is missing from their plan.",
            "Banks sent Basic to them, but this feature was excluded from their report by mistake and not in their plan.",
            "Banks sent Basic to them, but this feature was excluded from their report by mistake and all plans.",
            "Banks sent Basic to them, but this feature was excluded from their report and was never included in their plan.",
            "Banks sent Basic to them, but this feature was excluded from their report and their summary and their plan.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        for keep_follow in (
            "Banks sent Basic to them and excluded it from their report.",
            "Banks sent Basic to them and they excluded it from their report.",
            "Banks reviewed the Basic plans which are available to them and excluded it from their report.",
            "Banks reviewed the Basic plan which is available to them and do not include it in the report.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        # 3. R37 P2 #3: benign negated relative clauses.
        for keep_follow in (
            "Banks reviewed the Basic plan which does not expire for them.",
            "Banks reviewed the Basic plan which was not delayed for them.",
            "Banks reviewed the Basic plan which never failed them.",
            "Banks reviewed the Basic plan which does not have the problem.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        # 4. R37 P2 #4 (Round 64 fail-closed): cue-bearing unrelated-object denials route to Stage-3;
        #    non-cue statements stay kept without `_clause_only_denies_unrelated_objects`.
        for keep_follow in (
            "It does not support backups.",
            "It does not support password resets.",
            "It does not have support for dark mode.",
        ):
            _assert_kept(basic_sso_ents, intro, keep_follow, ([], ["Basic"]))
        for follow in (
            "It does not provide access to backups.",
            "It does not include backups.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 5. R37 P2 #5: contrast/separation complements vs positive/negated membership (fail-closed, R42).
        for keep_follow in (
            "Payroll is sold separately from Basic, and it does not include this feature.",
            "Payroll sits outside Basic, and it does not include this feature.",
        ):
            _assert_kept(banks_payroll_ents, intro, keep_follow, payroll_tags)

        for follow in (
            "Payroll is not part of Basic, and it does not include this feature.",
            "Payroll is part of Basic, and it does not include this feature.",
        ):
            _assert_vetoed(banks_payroll_ents, intro, follow, payroll_tags, check_d1_banks=True)

    # ── Round 39 (support/access modals, rel-clause denials, contrast negation scope, symmetric agreement, object scoping) ──

    def test_round39_support_modals_rel_access_contrast_scope_number_agreement_and_object_validation(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        payroll_tags = (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R38 P1 #1: support denials and modal uncertainty with governed objects.
        for follow in (
            "It has no support for it.",
            "It does not have any support for it.",
            "It may not support it.",
            "It may support it.",
            "It does not offer any support for it.",
            "It provides no access to it.",
            "It ships without it.",
            "It does not include that one.",
            "We do not need access to it.",
            "We do not need support for it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for keep_follow in (
            "It may not support backups.",
            "It has no support for dark mode.",
        ):
            _assert_kept(basic_sso_ents, intro, keep_follow, ([], ["Basic"]))
        for follow in (
            "It does not offer support for dark mode.",
            "It ships without backups.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R38 P1 #2: endpoint-relative denials without allow_bare_neg.
        for follow in (
            "Banks reviewed the Basic plan which never had it.",
            "Banks reviewed the Basic plan which does not grant access to it.",
            "Banks reviewed the Basic plan which does not provide access to any of it.",
        ):
            _assert_vetoed(banks_ents, intro, follow, banks_tags, check_d1_banks=True)

        # 3. R38 P1 #3: contrast complements with explicit endpoint-relative exclusions.
        for follow in (
            "Payroll is not part of the Basic plan which excludes it.",
            "Payroll is sold separately from the Basic plan which excludes it.",
            "Payroll is not part of the Basic plan which is available to them and excludes it.",
        ):
            _assert_vetoed(banks_payroll_ents, intro, follow, payroll_tags, check_d1_banks=True)

        _assert_kept(
            banks_payroll_ents, intro,
            "Payroll is sold separately from the Basic plan which is available to them, and it does not include this feature.",
            payroll_tags,
        )

        # 4. R38 P2 #4: negation scope in _is_contrast_complement_ep.
        for follow in (
            "Payroll is not only part of Basic, and it does not include this feature.",
            "Payroll is not just part of Basic, and it does not include this feature.",
            "Payroll is not sold separately from Basic, and it does not include this feature.",
            "Payroll is not outside Basic, and it does not include this feature.",
        ):
            _assert_vetoed(banks_payroll_ents, intro, follow, payroll_tags, check_d1_banks=True)

        # 5. R38 P2 #5: symmetric plural-endpoint / singular-VP number agreement.
        for keep_follow in (
            "Payroll reviews the Basic plans which are available to them and does not include it in their report.",
            "Payroll reviews the Basic plans which are available to them and excludes it from their report.",
        ):
            _assert_kept(banks_payroll_ents, intro, keep_follow, payroll_tags)

        # 6. R38 P2 #6 (Round 63 fail-closed boundary): relative/without object anaphors route to Stage-3.
        for follow in (
            "It does not ship backups for users who have it.",
            "It does not ship backups without it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 7. R38 P2 #7 (Round 64 fail-closed): unrelated-object denials route to Stage-3.
        for follow in (
            "It does not include any of the warranty.",
            "It does not include access to the warranty.",
            "It does not include the warranty.",
            "It does not offer support for the warranty.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 8. R38 surviving mutation killers.
        _assert_kept(basic_sso_ents, intro, "It does not come to us with it.", ([], ["Basic"]))
        _assert_vetoed(basic_sso_ents, intro, "It does not ship backups.", ([], ["Basic"], ["SSO"]))

    # ── Round 40 (object as-clauses, modified support/access, transitive verbs, rel modals, unbounded neg, never+adv) ──

    def test_round40_object_as_clause_modified_support_rel_modals_unbounded_neg_and_never_adverbs(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        payroll_tags = (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R39 P1 #1: object pronoun before `as` + aux.
        for follow in (
            "It does not include it as was originally stated.",
            "It does not include it as is.",
            "It does not include it as does Pro.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R39 P1 #2: modified support/access and transitive contest verbs.
        for follow in (
            "It offers no built-in support for it.",
            "It provides no direct access to it.",
            "It does not provide any direct access to any of it.",
            "It lacks support for it.",
            "It lacks access to it.",
            "It lacks built-in support for it.",
            "It lacks direct access to any of it.",
            "It removes support for it.",
            "We retract that claim.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for follow in (
            "It offers no built-in support for dark mode.",
            "It provides no direct access to the warranty.",
            "It lacks support for dark mode.",
            "It lacks access to the warranty.",
            "It lacks the warranty.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        # Round 63 fail-closed boundary: nested `support for it` routes to Stage-3.
        _assert_vetoed(
            basic_sso_ents, intro,
            "It does not offer backups with support for it.",
            ([], ["Basic"], ["SSO"]),
        )

        # 3. R39 P1 #3: coordinated endpoint-relative modal hedges.
        for follow in (
            "Payroll is not part of the Basic plan which is available to them and might not include it.",
            "Payroll is not part of the Basic plan which is available to them and could not include it.",
            "Payroll is not part of the Basic plan which is available to them and would not include it.",
            "Payroll is not part of the Basic plan which is available to them and should not include it.",
        ):
            _assert_vetoed(banks_payroll_ents, intro, follow, payroll_tags, check_d1_banks=True)

        _assert_kept(
            banks_payroll_ents, intro,
            "Payroll is not part of the Basic plan which is available to them and might not support backups.",
            payroll_tags,
        )

        # 4. R39 P2 #4 (Round 45 fail-closed boundary): negated `support for`/`access to` routes to Stage 3.
        for follow in (
            "We do not require any further access to it.",
            "We do not need to request access to it.",
            "We do not require any further support for it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        _assert_vetoed(
            banks_ents, intro,
            "Banks need the Basic plan which does not grant access to it.",
            banks_tags, check_d1_banks=True,
        )

        # 5. R39 P2 #5: unbounded clause-scoped contrast negation (membership negation fail-closed in R42).
        _assert_kept(
            banks_payroll_ents, intro,
            "Payroll runs without issues outside Basic, and it does not include this feature.",
            payroll_tags,
        )

        for follow in (
            "Payroll is not in any way part of Basic, and it does not include this feature.",
            "Payroll is not in any way sold separately from Basic, and it does not include this feature.",
        ):
            _assert_vetoed(banks_payroll_ents, intro, follow, payroll_tags, check_d1_banks=True)

        # 6. R39 P2 #6 + surviving mutation #1: `never` + intervening adverbs.
        for keep_follow in (
            "Payroll reviews the Basic plans which are available to them and never includes it in their report.",
            "Payroll reviews the Basic plans which are available to them and never even includes it in their report.",
            "Payroll reviews the Basic plans which are available to them and never actually includes it in their report.",
        ):
            _assert_kept(banks_payroll_ents, intro, keep_follow, payroll_tags)

        _assert_kept(
            banks_ents, intro,
            "Banks reviewed the Basic plan which is available to them and never even include it in their report.",
            banks_tags,
        )

        _assert_vetoed(
            banks_payroll_ents, intro,
            "Payroll reviews the Basic plans which are available to them and never include it in their report.",
            payroll_tags, check_d1_banks=True,
        )

        # 7. R39 surviving mutation #2 (Round 63 fail-closed boundary): `without` + `them` routes to Stage-3.
        _assert_vetoed(
            basic_sso_ents, intro,
            "It does not come without checking with them.",
            ([], ["Basic"], ["SSO"]),
        )

    # ── Round 41 (modified demonstratives, require bounds, membership negation, partitives, temporal advs, mutants) ──

    def test_round41_modified_demonstratives_require_bounds_membership_negation_partitives_and_mutants(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        banks_tags = (["SSO", "Banks"], ["Basic", "Banks"], [])
        payroll_tags = (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R40 P1 #1: modified demonstrative generic-part objects.
        for follow in (
            "It lacks this particular feature.",
            "It excludes that very feature.",
            "It lacks this exact security capability.",
            "It does not include any of that particular feature.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        _assert_vetoed(
            basic_sso_ents, intro,
            "It does not include the particular warranty.",
            ([], ["Basic"], ["SSO"]),
        )
        # Round 63 fail-closed boundary: demonstrative + generic part noun routes to Stage-3.
        _assert_vetoed(
            basic_sso_ents, intro,
            "It does not include the warranty for this feature.",
            ([], ["Basic"], ["SSO"]),
        )

        # Pure-syntax NP-head boundary (R42): clause-final `features` conservatively vetoes.
        _assert_vetoed(
            basic_sso_ents, intro,
            "It does not include that warranty covering features.",
            ([], ["Basic"], ["SSO"]),
        )

        # 2. R40 P1 #2: requirement scanning boundaries and adjectival `required`.
        for follow in (
            "We need to explain why it does not grant access to it.",
            "We need to clarify that it does not grant access to it.",
            "We need to explain why it lacks access to it.",
            "We need to confirm it never grants access to it.",
            "It does not grant the required level of access to it.",
            "It does not provide the required level of access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R40 P1 #3: fail-closed membership negation boundary (R42).
        for follow in (
            "Payroll has no known issues as part of Basic, but this feature is excluded from the plan.",
            "Payroll is not broken as part of Basic, but this feature is excluded from the plan.",
            "Payroll has no known issues being part of Basic, but this feature is excluded from the plan.",
            "Payroll is no longer part of Basic, and it does not include this feature.",
            "Payroll cannot be part of Basic, and it does not include this feature.",
        ):
            _assert_vetoed(banks_payroll_ents, intro, follow, payroll_tags, check_d1_banks=True)

        # 4. R40 P1 #4 & R43 fail-closed support/access attachment boundary.
        for follow in (
            "It offers no form of access to it.",
            "It lacks any kind of support for it.",
            "It offers no form of direct access to it.",
            "It offers no ongoing support for it.",
            "It does not offer a guide explaining access to it.",
            "It does not offer guides explaining access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for follow in (
            "It offers no form of access to the warranty.",
            "It lacks any kind of support for dark mode.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        # Round 63 fail-closed boundary: `access to it` routes to Stage-3.
        _assert_vetoed(
            basic_sso_ents, intro,
            "It does not offer a guide about access to it.",
            ([], ["Basic"], ["SSO"]),
        )

        # 5. R40 P2 #6: temporal interveners after `never`/`not`.
        for keep_follow in (
            "Payroll reviews the Basic plans which are available to them and never once includes it in their report.",
            "Payroll reviews the Basic plans which are available to them and never ever includes it in their report.",
            "Payroll reviews the Basic plans which are available to them and not once includes it in their report.",
        ):
            _assert_kept(banks_payroll_ents, intro, keep_follow, payroll_tags)

        # 6. R40 surviving mutation killers (Round 64 fail-closed: `removes` routes to Stage-3).
        _assert_vetoed(basic_sso_ents, intro, "It removes the warranty.", ([], ["Basic"], ["SSO"]))

        for keep_follow in (
            "Banks reviewed Basic, and it is not true that it also is slow.",
            "Banks reviewed Basic, and it is not true that it really is slow.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, banks_tags)

        _assert_kept(
            banks_payroll_ents, intro,
            "Banks did not review Payroll which is separate from Basic, and it does not include this feature.",
            payroll_tags,
        )

        _assert_vetoed(basic_sso_ents, intro, "It includes no part of it.", ([], ["Basic"], ["SSO"]))

    # ── Round 42 (NP-head rule, partitive measure nouns, active required/needed, fail-closed membership negation) ──

    def test_round42_np_head_partitive_measure_active_required_and_fail_closed_membership(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        payroll_tags = (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R41 P1 #1: direct-object determiners and `-ing` adjectives before access/support.
        for follow in (
            "It does not provide the required access to it.",
            "It does not provide the required ongoing access to it.",
            "It does not offer any ongoing support for it.",
            "It lacks full long-running support for it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R41 P1 #2: partitive-measure `... of` + `-ing` adjectives.
        for follow in (
            "It offers no form of ongoing support for it.",
            "It lacks some form of ongoing support for it.",
            "It offers no form of direct ongoing support for it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R41 P1 #3: fail-closed membership negation boundary.
        for follow in (
            "Payroll is not the only part of Basic, but this feature is excluded from the plan.",
            "Payroll never had problems being part of Basic, but this feature is excluded from the plan.",
            "Payroll never reviewed any part of Basic, but this feature is excluded from the plan.",
        ):
            _assert_vetoed(banks_payroll_ents, intro, follow, payroll_tags, check_d1_banks=True)

        # 4. R41 P1 #4 & P2 #3 (Round 50 fail-closed generic-part NP boundary).
        for follow in (
            "It lacks this particular time-saving feature.",
            "It does not include this feature completely.",
            "It does not include the optional service agreement.",
            "It does not include the very long optional service agreement.",
            "It does not include the optional service agreement in our bundle.",
            "It does not include the product roadmap.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for follow in (
            "It does not include the optional billing agreement.",
            "It does not include the very long optional billing agreement.",
            "It does not include the optional billing agreement in our bundle.",
            "It does not include the quarterly roadmap.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 5. R41 P2 #1 & R43 fail-closed support/access attachment boundary vs non-`of` PP barriers.
        for follow in (
            "It offers no documentation of access to it.",
            "It does not offer a summary of access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # Round 63 fail-closed boundary: `access to it` / `support for it` route to Stage-3.
        for follow in (
            "It does not offer documentation on access to it.",
            "It does not offer a guide on support for it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 6. R41 P2 #2 (Round 45 fail-closed boundary): negated `support for`/`access to` routes to Stage 3.
        for follow in (
            "We never required access to it.",
            "We never needed access to it.",
            "We required no access to it.",
            "It was never required to grant access to it.",
            "It never grants required access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

    # ── Round 43 (temporal NP head, fail-closed support/access attachment, first-person required, contrast mutant) ──

    def test_round43_temporal_np_head_fail_closed_support_attachment_first_person_required_and_mutants(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        banks_payroll_ents = [
            *banks_ents,
            {"name": "Payroll", "kind": "product-strategy:feature"},
        ]
        payroll_tags = (["SSO", "Banks", "Payroll"], ["Basic", "Banks", "Payroll"], [])

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
            check_d1_banks: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            if len(ents) > 2:
                assert [p for p in self._choice_prompts(m_src.prompts) if f"Element (potential part): {part}" in p] == [], follow
            if check_d1_banks:
                assert all("Banks" not in p for p in self._choice_prompts(m_src.prompts)), follow

            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                if len(ents) > 2:
                    assert [p for p in self._choice_prompts(m_it.prompts) if f"Element (potential part): {part}" in p] == [], (follow, tags)
                if check_d1_banks:
                    assert all("Banks" not in p for p in self._choice_prompts(m_it.prompts)), (follow, tags)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R42 P1 #1 + surviving mutation #1 (Round 50 fail-closed generic-part NP boundary).
        for follow in (
            "It does not include this feature now.",
            "It does not include this feature right now.",
            "It does not include this feature any longer.",
            "It does not include this feature so far.",
            "It does not include this feature quite yet.",
            "It does not include the optional service agreement right now.",
            "It does not include the optional service agreement any longer.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for follow in (
            "It does not include the optional billing agreement right now.",
            "It does not include the optional billing agreement any longer.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R42 P1 #2, #3, #4, P2 #5: fail-closed support/access attachment vs non-`of` PP barriers & unrelated objects.
        for follow in (
            "It provides no method of access to it.",
            "It offers no amount of support for it.",
            "It does not provide the required level of ongoing technical support for it.",
            "It lacks all ongoing support for it.",
            "It does not provide full ongoing access to it.",
            "It offers no guide explaining access to it.",
            "It does not offer any guide explaining access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for follow in (
            "It provides no method of access to the warranty.",
            "It offers no amount of support for dark mode.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        # Round 63 fail-closed boundary: `access to it` routes to Stage-3.
        for follow in (
            "It does not offer a guide on access to it.",
            "It does not offer documentation for access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R42 P2 #6 (Round 45 fail-closed boundary): negated `support for`/`access to` routes to Stage 3.
        for follow in (
            "I required no access to it.",
            "I needed no support for it.",
            "I required no further access to it.",
            "I never required access to it.",
            "I required a tier with no access to it.",
            "I needed a tier with no support for it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 4. R42 surviving mutation #2: restoring `not only/just/merely` contrast exception.
        _assert_vetoed(
            banks_payroll_ents, intro,
            "Payroll is not only separate from Basic, but this feature is excluded from the plan.",
            payroll_tags, check_d1_banks=True,
        )

    # ── Round 44 (temporal tail boundary, support/access NP scan, require direct-object bounds) ──

    def test_round44_temporal_tail_support_phrase_and_require_direct_object_bounds(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R43 P1 #1 (Round 50 fail-closed generic-part NP boundary).
        for follow in (
            "It does not include this feature just yet.",
            "It does not include this feature any more.",
            "It does not include this feature even now.",
            "It includes this feature no longer.",
            "It includes this feature no more.",
            "It does not include that any more.",
            "It does not include that just yet.",
            "It includes that no more.",
            "It does not include that free any more.",
            "It does not include the optional service agreement any more.",
            "It does not include the optional service agreement just yet.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for follow in (
            "It does not include the more expensive warranty.",
            "It does not include the optional billing agreement any more.",
            "It does not include the optional billing agreement just yet.",
            "It does not include the just cause.",
            "It does not include the even number.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R43 P1 #2: determiners/numerals/coordinators inside object NP before `support for`/`access to`
        #    + coordinated targets vs PP barriers and unrelated objects.
        for follow in (
            "It does not provide this kind of access to it.",
            "It does not provide that kind of access to it.",
            "It does not provide even one method of access to it.",
            "It offers no support or access to it.",
            "It offers no access or support for it.",
            "It offers neither support nor access to it.",
            "It offers no support for backups or access to it.",
            "It offers no access to backups or support for it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # Round 63 fail-closed boundary: coordinated/relative/anaphor clauses route to Stage-3.
        for follow in (
            "It does not offer a tier that grants access to it.",
            "It offers no support for backups with access to it.",
            "It offers no support for backups or dark mode.",
            "It does not offer backups with support for it.",
            "It does not offer a guide on access to it.",
            "It does not offer documentation for access to it.",
            "It does not offer a guide about access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R43 P1 #3 (Round 45 fail-closed boundary): negated `support for`/`access to` routes to Stage 3.
        for follow in (
            "It needed a tier with no support for it.",
            "We needed a tier with no support for it.",
            "We need a setup with no support for it.",
            "They require a setup with no access to it.",
            "We never required a setup with no access to it.",
            "It needed a tier offering no support for it.",
            "We do not need a setup offering no support for it.",
            "It needed a tier to grant no support for it.",
            "We do not need to grant no access to it.",
            "We do not need a setup to grant access to it.",
            "We do not need a setup for access to it.",
            "It needed no support for it.",
            "We needed no further support for it.",
            "We do not need to request any further access to it.",
            "We required no access to it.",
            "I required no access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

    # ── Round 45 (unified tail/coord boundaries, relative-that guard, fail-closed require deletion) ──

    def test_round45_unified_tail_coordination_relative_that_and_fail_closed_require(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_negated_containment_obj_anaphor,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. Finding #1 & #4 (Round 50 fail-closed generic-part NP boundary).
        for follow in (
            "It does not include this feature even temporarily.",
            "It does not include this feature even partially.",
            "It does not include this feature free any more.",
            "It does not include this feature completely free.",
            "It does not include this feature free.",
            "It does not include this feature any more today.",
            "It does not include this feature any more right now.",
            "It does not include this feature any more currently.",
            "It does not include that no longer available feature.",
            "It does not include the service right.",
            "It does not include the optional service agreement even temporarily.",
            "It does not include the optional service agreement free any more.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for follow in (
            "It does not include the no longer available warranty.",
            "It does not include the no more expensive warranty.",
            "It does not include the no longer readily available warranty.",
            "It does not include the no more very expensive warranty.",
            "It does not include the longer warranty.",
            "It does not include the billing right.",
            "It does not include the optional billing agreement even temporarily.",
            "It does not include the optional billing agreement free any more.",
            "It does not include the free warranty.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        # Round 60 fail-closed demonstrative `one`:
        _assert_vetoed(basic_sso_ents, intro, "It does not include one more.", ([], ["Basic"], ["SSO"]))

        # 2. Finding #2, surviving `k += 3` mutant, bare `or`/`nor` pronouns, and `_DET_THAT_PREVS`.
        for follow in (
            "It offers no access to backups or this feature.",
            "It offers no access to backups or to this feature.",
            "It offers no support for backups or it.",
            "It offers no support for backups or for it.",
            "It offers no support for access to it.",
            "It offers no support for that kind of access to it.",
            "It offers neither access to backups nor to this feature.",
            "It does not include backups or this feature.",
            "It does not include backups or it.",
            "It does not include that or backups.",
            "It offers no access to that or backups.",
            "It offers neither that nor backups.",
            "It offers neither backups nor that.",
            "It offers neither it nor backups.",
            "It offers neither this feature nor backups.",
            "It does not offer either it or backups.",
            "It does not include either this feature or backups.",
            "It offers neither of them.",
            "It does not include either of them.",
            "It does not include that one or backups.",
            "It does not include this or that.",
            "It does not include any of that warranty or this feature.",
            "It offers no support for backups or that kind of access to it.",
            "It offers neither this nor that kind of access to it.",
            "It offers neither that kind of access to it nor backups.",
            "It does not provide even that kind of access to it.",
            "It has no access to backups or to this feature.",
            "It does not ship with backups or with it.",
            "It ships without backups or without it.",
            "It does not include this or that warranty.",
            "It offers neither this nor that warranty.",
            "It does not offer either this or that warranty.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. Finding #5 and coordination/prep controls (Round 63/64 fail-closed boundary).
        _assert_vetoed(basic_sso_ents, intro, "It does not include two warranties.", ([], ["Basic"], ["SSO"]))
        for follow in (
            "It offers no support for customers that already enjoy access to it.",
            "It offers no support for customers who already enjoy access to it.",
            "It offers no support for customers that prefer dark mode or it.",
            "It offers no access to backups or with it.",
            "It offers no support for backups or with it.",
            "It offers no support for backups or for dark mode.",
            "It offers neither the warranty nor backups.",
            "It ships without backups or without dark mode.",
            # Round 60 fail-closed demonstrative `one`:
            "It does not include one or two warranties.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 4. Finding #3: fail-closed negated `support for`/`access to`.
        for follow in (
            "We needed absolutely no support for it.",
            "We do not need any kind of access to it.",
            "We do not need to ask for access to it.",
            "We do not need a setup granting access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 5. Finding #6: linear-time guard (no quadratic suffix scan).
        long_toks = ["we", "do", "not", "need"] + ["our"] * 2048 + ["support", "for", "it"]
        t0 = time.process_time()
        assert _has_negated_containment_obj_anaphor(long_toks) is True
        elapsed = time.process_time() - t0
        assert elapsed < 0.1, f"expected linear-time scan, took {elapsed:.4f}s CPU"

    # ── Round 46 (unconditional any-tail, shared-head dets, O(1) index lookup, det-that prefixes) ──

    def test_round46_temporal_any_tail_det_that_linear_coord_and_shared_head(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_negated_containment_obj_anaphor,
            _has_object_anaphor,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R45 P1 #1 (Round 50 fail-closed generic-part NP boundary).
        for follow in (
            "It does not include this feature any longer due to licensing.",
            "It does not include this feature any more these days.",
            "It does not include this feature any longer starting today.",
            "It does not include that any longer due to licensing.",
            "It does not include that any more these days.",
            "It includes this feature no longer due to licensing.",
            "It includes this feature no more these days.",
            "It includes this feature free no longer starting today.",
            "It includes that no more today.",
            "It includes that no more right now.",
            "It includes that no longer currently.",
            "It does not include that optional no longer available feature.",
            "It does not include the optional service agreement any longer due to licensing.",
            "It does not include the optional service agreement no longer due to licensing.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for follow in (
            "It does not include the optional billing agreement any longer due to licensing.",
            "It does not include the optional billing agreement no longer due to licensing.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R45 P1 #2: `_DET_THAT_PREVS` determiner prefixes vs noun ending in `-ly`.
        for follow in (
            "It does not offer either that kind of access to it or backups.",
            "It does not provide just that kind of access to it.",
            "It does not provide only that kind of access to it.",
            "It offers no support for either that kind of access to it or backups.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # Round 63 fail-closed boundary: relative clause + `access to it` routes to Stage-3.
        _assert_vetoed(
            basic_sso_ents, intro,
            "It offers no support for an ally that already enjoys access to it.",
            ([], ["Basic"], ["SSO"]),
        )

        # 3. R45 P2 #4 (Round 47 fail-closed coordinated-demonstrative boundary) and full-clause guard.
        for follow in (
            "It does not include this or any other warranty.",
            "It does not include this or another warranty.",
            "It does not include this or other warranties.",
            "It does not include this or some other warranty.",
            "It does not include that or this warranty.",
            "It does not include this or any other feature.",
            "It does not include this or another feature.",
            "It does not include this or other features.",
            "It does not include this or some other feature.",
            "It does not include this or that feature.",
            "It does not include that or any of those warranties.",
            "It does not include that one or any other warranty.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        assert _has_object_anaphor(["for", "this", "or", "any", "other", "warranty", "without", "it"]) is True

        # 4. R45 P2 #3: linear O(n) complexity guard on 4,096 coordinated tokens.
        coord_toks = ["no", "access", "to", "backups"] + ["or", "backups"] * 2046
        t0 = time.process_time()
        assert _has_negated_containment_obj_anaphor(coord_toks) is False
        elapsed = time.process_time() - t0
        assert elapsed < 0.05, f"expected linear-time coord scan, took {elapsed:.4f}s CPU"

    # ── Round 47 (fail-closed coord demonstratives, drop all-that prefix, O(1) indexed verb test) ──

    def test_round47_fail_closed_coord_demonstratives_all_that_and_indexed_verb_lookup(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_negated_containment_obj_anaphor,
            _has_object_anaphor,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R46 P1 #1 & P1 #2: fail-closed coordinated demonstratives (ellipsis, hypernyms, temporal suffixes).
        for follow in (
            "It does not include this or any other.",
            "It does not include this or any other one.",
            "It does not include this or any other authentication method.",
            "It does not include this or any other feature starting tomorrow.",
            "It does not include this or any other feature going forward.",
            "It does not include this or any other feature effective immediately.",
            "It does not include this or that authentication method.",
            "It does not include this or that feature starting tomorrow.",
            "It offers no support for all that already enjoy access to it.",
            "It offers no support for all that request access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. Non-coordinated controls (Round 60/63/64 fail-closed boundaries).
        _assert_vetoed(basic_sso_ents, intro, "It does not include the warranty.", ([], ["Basic"], ["SSO"]))
        for follow in (
            "It offers neither the warranty nor backups.",
            "It does not include that warranty.",
            "It does not include one or two warranties.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R46 P2 #2: deterministic O(1) indexed-lookup guards killing both M19 and M20.
        class _IndexedOnlySeq(Sequence[str]):
            def __init__(self, items: Sequence[str]) -> None:
                self._items = tuple(items)

            def __len__(self) -> int:
                return len(self._items)

            def __getitem__(self, idx: Any) -> Any:
                return self._items[idx]

            def __iter__(self) -> Any:
                raise AssertionError("full sequence iteration forbidden")

        assert _has_object_anaphor(_IndexedOnlySeq(["it", "does", "not", "include", "it"]), at_index=4) is True
        assert _has_negated_containment_obj_anaphor(
            _IndexedOnlySeq(["it", "does", "not", "come", "with", "it"]),
        ) is True

        verb_toks = ["it", "does", "not", "come", "with", "backups"] + ["or", "backups"] * 2045
        t0 = time.process_time()
        assert _has_negated_containment_obj_anaphor(verb_toks) is False
        elapsed = time.process_time() - t0
        assert elapsed < 0.05, f"expected linear-time indexed verb scan, took {elapsed:.4f}s CPU"

    # ── Round 48 (direct-object all-that predeterminer and Stage-3 routing assertions) ──

    def test_round48_all_that_direct_object_vs_prep_target_and_stage3_routing(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R47 P1: direct-object predeterminer `all this`/`all that` and pre-target `all that`.
        for follow in (
            "It does not include all that hardware or this feature.",
            "It does not provide all that hardware or access to it.",
            "It does not provide all that kind of access to it.",
            "It does not include backups or all that hardware or this feature.",
            "It does not provide backups or all that kind of access to it.",
            "It does not include all that.",
            "It does not include all this.",
            "It does not include all of it.",
            "It offers no support for all that already enjoy access to it.",
            "It offers no support for all that request access to it.",
            "It offers no support for all that prefer dark mode or it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. Unrelated-noun controls (Round 60/64 fail-closed boundary).
        _assert_vetoed(basic_sso_ents, intro, "It does not include all the hardware.", ([], ["Basic"], ["SSO"]))
        for follow in (
            "It does not include all that hardware.",
            "It does not include all this hardware.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

    # ── Round 49 (fail-closed `all that` boundary across direct and prep targets) ──

    def test_round49_fail_closed_all_that_across_prep_targets_and_unambiguous_relatives(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import containment_proposal_grounding
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R48 P1 repros and fail-closed `all that`/`all this` boundary across direct and prep targets.
        for follow in (
            "It offers no support for all that hardware or for this feature.",
            "It does not provide support for backups or all that kind of access to it.",
            "It offers no support for all that hardware or access to it.",
            "It offers no support for all that.",
            "It offers no support for all this.",
            "It offers no support for all that anymore.",
            "It does not include a list of all that request access to it.",
            "It does not include all that prefer dark mode or it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. Unambiguous noun/pronoun relative clauses (Round 63/64 fail-closed).
        _assert_vetoed(basic_sso_ents, intro, "It offers no support for all the hardware.", ([], ["Basic"], ["SSO"]))
        for follow in (
            "It offers no support for anyone that already enjoys access to it.",
            "It offers no support for users that request access to it.",
            "It does not include a list of users that request access to it.",
            "It offers no support for all that hardware.",
            "It offers no support for all this hardware.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

    # ── Round 50 (repeated active preps, focus mods, fail-closed generic NP, unified of-boundary) ──

    def test_round50_repeated_prep_focus_mods_fail_closed_generic_np_and_of_boundary(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_negated_containment_obj_anaphor,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R49 P1 #1: repeated active prepositions across coordinated support/access + without.
        for follow in (
            "It offers no support for all that hardware or for access to it.",
            "It offers no support for all that hardware or even for access to it.",
            "It offers no support for all that hardware or for even access to it.",
            "It offers no access to all that hardware or to support for it.",
            "It offers no support for backups or for access to it.",
            "It offers no support for access to backups or for access to it.",
            "It offers no support for all that hardware or for that kind of access to it.",
            "It offers no support for all that hardware or for all that kind of access to it.",
            "It offers neither support for backups nor for access to it.",
            "It ships without access to it.",
            "It ships without support for it.",
            "It ships without backups or without access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R49 P1 #2: focus modifiers before coordinated/direct targets and `all the`.
        for follow in (
            "It offers no support for all that hardware or even this feature.",
            "It offers no support for all that hardware or just this feature.",
            "It offers no support for all that hardware or only this feature.",
            "It offers no support for all that hardware or specifically this feature.",
            "It offers no support for all that hardware or even for this feature.",
            "It offers no support for all that hardware or for even this feature.",
            "It offers no access to backups or even to this feature.",
            "It offers no access to backups or to even this feature.",
            "It offers no support for backups or even it.",
            "It does not include even this feature.",
            "It does not include just this feature.",
            "It does not include only this feature.",
            "It does not include merely this feature.",
            "It does not include even all that hardware or this feature.",
            "It does not include all the features.",
            "It offers no support for all that hardware or for all the features.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R49 P1 #3: fail-closed generic-part NP scan, `this/that/the one <part>`, and `free of`.
        for follow in (
            "It offers no support for all that hardware or for this feature starting tomorrow.",
            "It offers no support for all that hardware or for this feature effective immediately.",
            "It offers no support for all that hardware or for the feature starting tomorrow.",
            "It does not include this feature starting tomorrow.",
            "It does not include this feature effective immediately.",
            "It does not include this feature going forward.",
            "It does not include the feature starting tomorrow.",
            "It does not include the feature effective immediately.",
            "It does not include this one feature.",
            "It does not include that one capability.",
            "It does not include the one feature.",
            "It does not include this free of charge.",
            "It does not include this as a feature.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 4. R49 P2 #4 & scope/barrier controls (Round 60/63/64 fail-closed boundaries).
        for follow in (
            "It offers no support for all the assembly of hardware.",
            "It offers no support for the assembly of hardware.",
            "It offers no support for all the assembly work.",
            "It does not include the right of way.",
            "It does not include the supply of parts.",
            "It does not include all the hardware.",
            "It does not include even the warranty.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        for follow in (
            "It does not include the family of products.",
            "It offers no support for backups or even dark mode.",
            "It offers no support for backups or even for dark mode.",
            "It offers no support for a guide for access to it.",
            "It offers no support for backups or with access to it.",
            "It offers no support for backups or to access to it.",
            "It offers no support for backups or for customers that request access to it.",
            "It offers no support for backups or for a guide with access to it.",
            "It offers no support for family that already enjoys access to it.",
            "It offers no support for the team that owns the feature.",
            "It offers no support for the guide on the feature.",
            "It does not include the warranty as a service.",
            "It ships without backups or without dark mode.",
            "It ships without documentation for access to it.",
            "It offers no support for all this assembly of hardware.",
            "It offers no support for this assembly of hardware.",
            "It offers no support for all this assembly work.",
            "It does not include this family of products.",
            "It does not include this right of way.",
            "It does not include this supply of parts.",
            "It does not include this one warranty.",
            "It does not include even that warranty.",
            "It does not include even one warranty.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 5. Linear O(n) complexity guard on repeated active preposition coordination.
        coord_toks = ["no", "support", "for", "backups"] + ["or", "for", "backups"] * 2046
        t0 = time.process_time()
        assert _has_negated_containment_obj_anaphor(coord_toks) is False
        elapsed = time.process_time() - t0
        assert elapsed < 0.05, f"expected linear-time active-prep scan, took {elapsed:.4f}s CPU"

    # ── Round 51 (unified object traversal, adverbial of, generic-part NPs, extra preps, linear clause cache) ──

    def test_round51_unified_obj_traversal_adverbial_of_generic_part_and_linear_clause(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _clause_has_contest_signal,
            _has_negated_containment_obj_anaphor,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R50 P1 #1: direct `this`/`that + of`, fixed adverbial `of`-idioms, and `_EXTRA_OBJ_PREPS`.
        for follow in (
            "It does not include this of course.",
            "It does not include that of late.",
            "It offers no support for this of course.",
            "It does not include this of right.",
            "It does not include this completely of course.",
            "It does not include that completely of late.",
            "It does not include this of necessity.",
            "It does not include one of course.",
            "It does not include one of late.",
            "It does not include this during the trial.",
            "It does not include that beyond Q1.",
            "It does not include that despite the upgrade.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R50 P1 #2: unified nested support/access frames + repeated outer preps + both R50 survivors.
        for follow in (
            "It ships without support for backups or without this feature.",
            "It ships without support for backups or without access to it.",
            "It offers no support for access to backups or for this feature.",
            "It offers no support for access to backups or for it.",
            "It offers no access to support for backups or to this feature.",
            "It offers no support for access to backups or even for this feature.",
            "It offers no support for access to backups or for even this feature.",
            "It does not ship with support for backups or with this feature.",
            "It offers no support for backups or for either this feature or dark mode.",
            "It does not provide specifically that kind of access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R50 P1 #3: `even one feature`, bare/indefinite generic-part NPs, `one of`, `such an`, prenominal adjectives.
        for follow in (
            "It does not include even one feature.",
            "It offers no support for even one feature.",
            "It does not include one feature.",
            "It does not include any feature.",
            "It offers no feature.",
            "It does not include a single feature.",
            "It does not include a feature.",
            "It does not include these features.",
            "It does not include those features.",
            "It does not include such a feature.",
            "It does not include such an interface.",
            "It does not include even one of the features.",
            "It does not include one of those features.",
            "It does not include one of them.",
            "It does not include one of our features.",
            "It does not include its feature.",
            "It does not include the above feature.",
            "It does not include this outside service.",
            "It does not include this past feature.",
            "It does not include this concerning feature.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 4. R50 P2 #4 (Round 63/64 fail-closed boundaries).
        for follow in (
            "It does not include a single warranty.",
            "It does not include such a warranty.",
            "It does not include any of the legacy plans.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        for follow in (
            "It does not include the warranty during the service period.",
            "It does not include the warranty beyond the service period.",
            "It does not include the warranty during service hours.",
            "It does not include the warranty beyond service hours.",
            "It does not include the warranty throughout the service period.",
            "It does not include the warranty despite the service outage.",
            "It does not include the warranty outside the service window.",
            "It does not include the warranty past the service window.",
            "It does not include the warranty above the service threshold.",
            "It does not include the warranty concerning the service.",
            "It does not include the warranty per service level.",
            "It does not include the warranty via service partners.",
            "It offers no support for a guide regarding access to it.",
            "It offers no support for backups during access to it.",
            "It offers no support for backups or with features.",
            "It offers no support for access to backups or for dark mode.",
            "It ships without support for backups or without dark mode.",
            "It ships without support for backups or with this feature.",
            "It does not offer backups or for it.",
            "It does not include its warranty during our service window.",
            "It does not include one of the legacy plans.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 6. R50 P2 #5: linear O(n) enclosing-clause guards (cache + seen_passive_aux).
        for clause_text in (
            "It does not " + "include backups or " * 2048 + "even this feature.",
            "It does not " + "include " * 2048 + "support for it.",
            "It " + "excludes backups or " * 2048 + "even this feature.",
        ):
            t0 = time.process_time()
            assert _clause_has_contest_signal(clause_text) is True
            elapsed = time.process_time() - t0
            assert elapsed < 0.1, f"expected linear-time clause scan, took {elapsed:.4f}s CPU"

        sf_toks = ["support", "for", "backups", "or"] * 1024
        t0 = time.process_time()
        assert _has_negated_containment_obj_anaphor(sf_toks) is False
        elapsed = time.process_time() - t0
        assert elapsed < 0.05, f"expected linear-time standalone containment scan, took {elapsed:.4f}s CPU"

    # ── Round 52 (PP coord resume, adverbial one-of, dual prep/adjs, R51 mutant killers) ──

    def test_round52_pp_coord_resume_adverbial_one_of_dual_preps_and_mutant_killers(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_negated_containment_obj_anaphor,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R51 P1 #1: coordinated denials resuming past modifying PPs (including `Prep + that`).
        for follow in (
            "It offers no support for backups during outages or for this feature.",
            "It offers no support for backups during the trial or for it.",
            "It does not include backups during the trial or this feature.",
            "It does not include a warranty beyond the trial or this feature.",
            "It offers no support for backups during that trial or for this feature.",
            "It offers no support for backups outside that trial or for this feature.",
            "It offers no support for backups with encryption or for this feature.",
            "It offers no support for backups with encryption or for access to it.",
            "It offers no support for backups on Linux or for this feature.",
            "It does not include a warranty in our bundle or this feature.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R51 P1 #2: `one of course`/`one of late`/`one of necessity` with `It` subject.
        for follow in (
            "It does not include one of course.",
            "It does not include even one of course.",
            "It offers no support for one of late.",
            "It does not include one of necessity.",
            "It does not include backups or one of course.",
            "It offers no support for backups or for one of late.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R51 P2 #3 & Round 53 fail-closed dual-prep boundary.
        for follow in (
            "It does not include this outside the trial period.",
            "It offers no support for that past the trial period.",
            "It does not include this outside our region.",
            "It does not include one outside the trial period.",
            "It does not include this completely outside the trial period.",
            "It does not include a past feature.",
            "It does not include outside services.",
            "It does not include one outside service.",
            "It does not include backups outside service hours.",
            "It does not include the warranty outside service hours.",
            "It does not include the warranty past service hours.",
            "It does not include backups concerning service fees.",
            "It does not include this outside warranty.",
            "It does not include that past warranty.",
            "It does not include one warranty outside service hours.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 4. R51 P2 #4: kills restoring Round 49 `_DET_THAT_PREVS`.
        for follow in (
            "It does not provide users specifically that kind of access to it.",
            "It offers no support for users particularly that kind of access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 5. Round 63 fail-closed boundary: PP coordination and `access to it` route to Stage-3.
        for follow in (
            "It offers no support for backups with dark mode or with it.",
            "It does not include backups during the trial or during the service period.",
            "It does not include backups during the trial or beyond the service period.",
            "It offers no support for backups during outages or for dark mode.",
            "It offers no support for backups during outages or for a guide with access to it.",
            "It offers no support for backups with encryption or for a guide with access to it.",
            "It offers no support for backups during the trial or with access to it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 7. R51 P2 #5: standalone containment cache linear O(n) guard.
        sf_toks = ["support", "for", "backups", "or"] * 1024
        t0 = time.process_time()
        assert _has_negated_containment_obj_anaphor(sf_toks) is False
        elapsed = time.process_time() - t0
        assert elapsed < 0.05, f"expected linear-time standalone containment scan, took {elapsed:.4f}s CPU"

    # ── Round 53 (fail-closed dual preps, temporal PP coord, in-PP modifier coordination) ──

    def test_round53_dual_prep_fail_closed_temporal_pp_and_in_pp_coord(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R52 P1 #1: modified prenominal dual-prep adjectives.
        for follow in (
            "It does not include this very concerning feature.",
            "It does not include a single outside service.",
            "It does not include any outside services.",
            "It does not include this particular outside service.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R52 P1 #2: temporal prepositions `after`/`before`/`until` resuming coordination.
        for follow in (
            "It offers no support for backups after that trial or for this feature.",
            "It offers no support for backups before that trial or for it.",
            "It offers no support for backups until that date or for this feature.",
            "It does not include backups after the trial or this feature.",
            "It does not include backups before launch or this feature.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R52 P1 #3: bare anaphors followed by `_DUAL_PREP_ADJS` adjuncts.
        for follow in (
            "It does not include this outside of the trial period.",
            "It does not include this outside regular business hours.",
            "It does not include this past midnight.",
            "It does not include this outside any trial period.",
            "It does not include one outside regular business hours.",
            "It does not include one past midnight.",
            "It does not include this completely outside regular business hours.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 4. Explicit/repeated-prep resumption past modifying-PP coordination.
        for follow in (
            "It offers no support for backups during outages or for emergency features.",
            "It offers no support for backups during planned or emergency outages or for a single feature.",
            "It offers no support for backups during planned or emergency outages or for this feature.",
            "It does not include backups during planned or emergency outages or this feature.",
            "It does not include backups during the trial or any feature.",
            "It offers no support for backups with daily or monthly service fees or for this feature.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # Round 54 fail-closed PP-coordination attachment boundary:
        for follow in (
            "It does not include backups with daily or monthly service fees.",
            "It offers no support for backups during planned or emergency service outages.",
            "It offers no support for backups during planned or emergency access to it.",
            "It offers no support for backups with daily or monthly access to it.",
            "It offers no support for backups during planned or emergency service outages or for dark mode.",
            "It offers no support for backups during outages or for a guide with daily or monthly service fees.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 5. Round 63 fail-closed boundary: coordination, subordinators, and generic part nouns route to Stage-3.
        for follow in (
            "It does not include backups with daily or monthly fees.",
            "It offers no support for backups during planned or emergency outages.",
            "It offers no support for backups during outages or for dark mode.",
            "It offers no support for backups after access to it.",
            "It offers no support for backups before customers enjoy access to it.",
            "It offers no support for backups after customers have dark mode or it.",
            "It does not include the warranty after the service period.",
            "It does not include the warranty before the service period.",
            "It does not include the warranty until the service period.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

    # ── Round 54 (stateless PP coord fail-closed, nested dets, well/long modifiers) ──

    def test_round54_pp_coord_fail_closed_nested_dets_and_mod_pref(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R53 P1 #1: coordinated feature denials after modifying PP.
        for follow in (
            "It does not include backups during the trial or even a single feature.",
            "It does not include backups during the trial or a feature.",
            "It does not include backups during the trial or additional features.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. R53 P1 #2: modified access/support objects after modifying PP.
        for follow in (
            "It does not include backups during the trial or full access to it.",
            "It does not include backups with encryption or permanent access to it.",
            "It does not include backups during the trial or continued support for it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R53 existing limitation: `well` & `long` in `_OBJ_ANAPHOR_MOD_PREF`.
        for follow in (
            "It does not include this well outside regular business hours.",
            "It does not include this long past midnight.",
            "It does not include this well beyond Q1.",
            "It does not include this long after launch.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 4. Degree-modified quantified object denials & `such an` (kills adding
        #    quantifier determiners to `_NESTED_NP_DETS` and deleting `such an`).
        for follow in (
            "It does not include almost any feature.",
            "It does not include hardly any features.",
            "It does not include nearly every feature.",
            "It does not include virtually every feature.",
            "It does not include such an extra feature.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 5. Round 54 documented fail-closed boundaries (PP-coordination attachment,
        #    lexical-verb temporal subordinate clause, bare/`a`/quantifier dual-prep).
        for follow in (
            "It does not include backups with daily or monthly service fees.",
            "It offers no support for backups during planned or emergency service outages.",
            "It offers no support for backups with daily or monthly access to it.",
            "It does not include backups after customers choose either dark mode or this feature.",
            "It does not include backups before users activate either dark mode or this feature.",
            "It does not include backups outside a service window.",
            "It does not include backups outside any service window.",
            "It does not include backups outside some service window.",
            "It does not include backups outside service hours.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 6. Round 63/64 fail-closed boundary: unrelated-object denials route to Stage-3.
        for follow in (
            "It does not include the long warranty.",
            "It does not include the well of water.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        for follow in (
            "It does not include backups outside the service window.",
            "It does not include backups outside an emergency service window.",
            "It does not include backups outside our service window.",
            "It does not include backups outside their service window.",
            "It does not include backups past the service window.",
            "It does not include backups above the service threshold.",
            "It does not include backups concerning the service.",
            "It does not include backups with daily or monthly fees.",
            "It offers no support for backups during planned or emergency outages.",
            "It offers no support for backups during outages or for dark mode.",
            "It offers no support for backups during the trial or with access to it.",
            "It offers no support for backups with dark mode or with it.",
            "It offers no support for backups with encryption or for a guide with access to it.",
            "It offers no support for backups after access to it.",
            "It offers no support for backups before customers enjoy access to it.",
            "It offers no support for backups after customers have dark mode or it.",
            "It does not include the warranty after the service period.",
            "It does not include the warranty before the service period.",
            "It does not include the warranty until the service period.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

    # ── Round 55 (unified compound partitives, R54 P2 memo-key & det mutants) ──

    def test_round55_compound_partitives_and_memo_key_mutants(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R54 P1 repros: coordinated compound partitives.
        for follow in (
            "It does not include backups during the trial or any one of the features.",
            "It does not include backups during the trial or even a single one of these features.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. Compound partitive pre-modifiers, focus/`-ly`/multi-step/`continue`, and `one of course`.
        for follow in (
            "It includes no part of it.",
            "It offers no support for backups or no part of this feature.",
            "It includes no part of either this feature or backups.",
            "It does not include backups during the trial or not one of these features.",
            "It does not include backups during the trial or not even a single one of these features.",
            "It does not include backups during the trial or every one of the features.",
            "It does not include backups during the trial or each one of the features.",
            "It does not include backups during the trial or another one of these features.",
            "It does not include backups during the trial or almost all of the features.",
            "It does not include backups during the trial or this one of the features.",
            "It does not include backups during the trial or that one of the features.",
            "It does not include backups during the trial or nearly all of the features.",
            "It does not include backups during the trial or hardly any of the features.",
            "It does not include backups during the trial or almost every single one of these features.",
            "It offers no support for any one of the features.",
            "It offers no support for backups or for a single one of these features.",
            "It ships without a single one of these features.",
            "It does not include backups during the trial or any part of access to it.",
            "It does not include backups during the trial or any of either this feature or backups.",
            "It does not include backups during the trial or a single one of them.",
            "It does not include backups during the trial or one of course.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. R54 P2 mutant killers (`that` in `_GENERIC_PART_START_DETS`, `each`/`every` in `_NESTED_NP_DETS`).
        for follow in (
            "It does not include backups during the trial or that feature.",
            "It does not include backups outside each service window.",
            "It does not include backups outside every service window.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 4. Round 63/64 fail-closed boundary: unrelated-object denials route to Stage-3.
        for follow in (
            "It includes no part of the warranty.",
            "It offers no support for all the assembly of hardware.",
            "It does not include the right of way.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        for follow in (
            "It does not include backups during the trial or any one of the warranties.",
            "It does not include backups during the trial or a single one of the legacy plans.",
            "It does not include backups during the trial or even a single one of the legacy plans.",
            "It does not include backups during the trial or not even a single one of the warranties.",
            "It does not include backups during the trial or almost every single one of the warranties.",
            "It does not include backups during the trial or every one of the warranties.",
            "It does not include backups during the trial or each one of the legacy plans.",
            "It does not include backups during the trial or another one of the legacy plans.",
            "It does not include backups during the trial or nearly all of the warranties.",
            "It offers no support for any one of the warranties.",
            "It does not include backups outside one of the service windows.",
            "It does not include backups with any one of the features.",
            "It offers no support for backups during the trial or with any one of the features.",
            "It does not include the family of products.",
            "It does not include the price of the feature.",
            "It does not include any one of the guides with access to it.",
            "It does not include backups during the trial or this one of the warranties.",
            "It does not include backups during the trial or that one of the legacy plans.",
            "It includes no part of that warranty.",
            "It does not include this family of products.",
            "It offers no support for all this assembly of hardware.",
            "It does not include this right of way.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

    # ── Round 56 (structural NP-scoped partitive headers + O(1) cache) ──

    def test_round56_structural_partitive_headers_and_cache(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_negated_containment_obj_anaphor,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R55 P1 repros: modified `part of` headers.
        for follow in (
            "It includes no meaningful part of it.",
            "It does not include any meaningful part of this feature.",
            "It does not include backups during the trial or even a small part of this feature.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. Structurally modified partitive headers (determiner-headed, long chains, `one of`, `support for`/`without`).
        for follow in (
            "It does not include the core part of this feature.",
            "It does not include this meaningful part of the feature.",
            "It does not include an essential part of this feature.",
            "It does not include backups during the trial or even a very small meaningful core part of this feature.",
            "It does not include backups during the trial or any other one of these features.",
            "It does not include backups during the trial or the first one of these features.",
            "It offers no support for any meaningful part of this feature.",
            "It ships without any meaningful part of it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. All 3 `one of` adverbial idiom guards + Round 47 bare demonstrative `or`/`nor` veto.
        for follow in (
            "It does not include backups during the trial or one of course.",
            "It does not include backups during the trial or one of late.",
            "It does not include backups during the trial or one of necessity.",
            "It does not include this or part of the warranty.",
            "It includes neither this nor part of the warranty.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 4. Round 63/64 fail-closed boundary: unrelated-object denials route to Stage-3.
        for follow in (
            "It includes no meaningful part of the warranty.",
            "It does not include any meaningful part of the legacy plan.",
            "It does not include the core part of the warranty.",
            "It does not include the meaningful part of the warranty.",
            "It offers no support for all the assembly of hardware.",
            "It does not include the right of way.",
            "It does not include any of.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        for follow in (
            "It does not include backups or part of the warranty.",
            "It includes neither backups nor part of the warranty.",
            "It does not include backups during the trial or even a small part of the warranty.",
            "It does not include backups during the trial or even a very small meaningful core part of the warranty.",
            "It does not include backups during the trial or the first one of the legacy plans.",
            "It does not include backups during the trial or any other one of the warranties.",
            "It does not include backups as part of this feature.",
            "It does not include backups outside one of the service windows.",
            "It does not include backups outside part of the service.",
            "It does not include backups during any part of the service period.",
            "It does not include a guide to one of the features.",
            "It does not include a warranty for one of these services.",
            "It does not include backups with any one of the features.",
            "It offers no support for backups during the trial or with any one of the features.",
            "It does not include the owner of one of the services.",
            "It does not include a review of part of this feature.",
            "It does not include the family of products.",
            "It does not include the price of the feature.",
            "It does not include any one of the guides with access to it.",
            "It does not include backups that are part of the service.",
            "It does not include backups which are part of the service.",
            "It does not include this family of products.",
            "It offers no support for all this assembly of hardware.",
            "It does not include this right of way.",
            "It does not include one of.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 6. Linear O(n) cached partitive-header scaling guard (kills omitting `_cache=_cache`).
        sp_toks = ["support", "small"] * 1024
        t0 = time.process_time()
        assert _has_negated_containment_obj_anaphor(sp_toks) is False
        elapsed = time.process_time() - t0
        assert elapsed < 0.05, f"expected linear-time cached partitive-header scan, took {elapsed:.4f}s CPU"

    # ── Round 57 (outer-memo prefix consumption, denial-before-partitive, R56 mutant killers) ──

    def test_round57_outer_memo_prefix_and_mutation_killers(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_negated_containment_obj_anaphor,
            _raw_token_seq,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R56 P1 repros: already-recognized denial before trailing temporal partitive.
        for follow in (
            "It does not include this feature most of the time.",
            "It does not include this feature any part of the day.",
            "It offers no support for this feature most of the time.",
            "It ships without this feature most of the time.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. Additional R56 P2 veto witnesses.
        for follow in (
            "It does not include it most of the time.",
            "It does not include any part of late payment services.",
            "It does not include any one of late payment services.",
            "It does not include the core part of this feature.",
            "It does not include backups during the trial or one of course.",
            "It does not include backups during the trial or one of late.",
            "It does not include backups during the trial or one of necessity.",
            "It does not include this one of course.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. Round 63/64 fail-closed boundary: unrelated-object denials route to Stage-3.
        for follow in (
            "It does not include any of the legacy plans.",
            "It does not include the part of the warranty.",
            "It does not include the meaningful part of the warranty.",
            "It does not include any of.",
            "It does not include the.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        for follow in (
            "It does not include enough for this feature.",
            "It does not include much for this feature.",
            "It does not include the price of the feature.",
            "It does not include reports that cover any part of this feature.",
            "It does not include reports which cover any part of this feature.",
            "It does not include backups during the trial or even a small part of the warranty.",
            "It does not include any one of the warranties.",
            "It does not include one of.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 6. R56 P2 #1 linear O(n) scaling guards on repeated consumed prefixes.
        for repeated_clause in (
            "It does not " + "support any of " * 1024 + "the warranties.",
            "It does not " + "support even " * 1024 + "the warranties.",
        ):
            rtoks = _raw_token_seq(repeated_clause)
            t0 = time.process_time()
            assert _has_negated_containment_obj_anaphor(rtoks) is False
            elapsed = time.process_time() - t0
            assert elapsed < 0.05, f"expected linear-time repeated prefix scan, took {elapsed:.4f}s CPU"

    # ── Round 58 (demonstrative temporal/partitive adjuncts) ──

    def test_round58_demonstrative_temporal_partitive_adjuncts(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. R57 P1 repros: 5 exact temporal-partitive denials after bare demonstratives.
        for follow in (
            "It does not include this most of the time.",
            "It does not include that most of the time.",
            "It does not include this one most of the time.",
            "It does not include this one any part of the day.",
            "It ships without this most of the time.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. Single-element & branch killers (non-nominal partitives, central dets,
        #    `all`/`almost`/`half the`, nominal temporal units, coordinated forms).
        for follow in (
            "It does not include this some of the time.",
            "It does not include this none of the time.",
            "It does not include this enough of the time.",
            "It does not include this all of the time.",
            "It does not include this almost all of the time.",
            "It does not include this nearly all of the time.",
            "It does not include this one all of the time.",
            "It does not include this all the time.",
            "It does not include this one all the time.",
            "It does not include this the whole time.",
            "It does not include this all day.",
            "It does not include this half the time.",
            "It does not include this every day.",
            "It does not include this each month.",
            "It does not include this one any part of the trial.",
            "It does not include that any more.",
            "It does not include this part of the time.",
            "It does not include this part of the day.",
            "It does not include this part of a day now.",
            "It does not include this part of the week.",
            "It does not include this part of the month.",
            "It does not include this part of the year.",
            "It does not include this much of the time.",
            "It does not include this half of the time.",
            "It does not include this one part of the day.",
            "It does not include backups during the trial or this most of the time.",
            "It does not include backups during the trial or this one any part of the day.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. Round 60 fail-closed demonstrative controls vs non-demonstrative keep controls.
        for follow in (
            "It does not include this part of the warranty.",
            "It does not include this meaningful part of the warranty.",
            "It does not include this one of the warranties.",
            "It does not include one of the legacy plans.",
            "It does not include this much of the warranty.",
            "It does not include this half of the warranty.",
            "It does not include this most popular warranty.",
            "It does not include this all new warranty.",
            "It does not include this almost complete warranty.",
            "It does not include this almost.",
            "It does not include this warranty the next day.",
            "It does not include this warranty of the year.",
            "It does not include this time window.",
            "It does not include this family of products.",
            "It offers no support for all this assembly of hardware.",
            "It does not include this right of way.",
            "It does not include that well of water.",
            "It does not include this part of the.",
            "It does not include this part of.",
            "It does not include this most.",
            "It does not include this half.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for follow in (
            "It does not include the part of the warranty.",
            "It does not include the meaningful part of the warranty.",
            "It does not include the core part of the warranty.",
            "It does not include any of the warranties.",
            "It does not include the much of the warranty.",
            "It does not include the half of the warranty.",
            "It does not include the most popular warranty.",
            "It does not include the all new warranty.",
            "It does not include the warranty the next day.",
            "It does not include the warranty of the year.",
            "It does not include the time window.",
            "It offers no support for all the assembly of hardware.",
            "It does not include the right of way.",
            "It does not include the well of water.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        # Round 63 fail-closed boundary: generic-part-noun/anaphor/subordinator/relative route to Stage-3.
        for follow in (
            "It does not include the family of products.",
            "It does not include a guide about this feature.",
            "It does not include backups after that trial.",
            "It does not include reports that cover any part of this feature.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

    # ── Round 59 (consolidated temporal/partitive adjuncts) ──

    def test_round59_consolidated_temporal_adjuncts(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. All 4 Codex Round 58 P1 repros.
        for follow in (
            "It ships without this most days.",
            "It does not include this much of this week.",
            "It does not include this about half the time.",
            "It does not include this all weekend.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. All 4 Codex Round 58 P2 witnesses + full 45-mutation single-site killers.
        for follow in (
            "It does not include this most of.",
            "It does not include this part of a day.",
            "It does not include this much of our time.",
            "It does not include this all week.",
            "It does not include this all week anyway.",
            "It does not include this all night.",
            "It does not include this all night long.",
            "It does not include this all night lately.",
            "It does not include this all summer during the trial.",
            "It does not include this all business week.",
            "It does not include this most of our time.",
            "It does not include this most days anyway.",
            "It does not include this most Mondays.",
            "It does not include this most mornings lately.",
            "It does not include this most mornings during Q1.",
            "It does not include this most business days.",
            "It does not include this part of the weekend.",
            "It does not include this part of the weekends.",
            "It does not include this part of the quarter.",
            "It does not include this part of the time.",
            "It does not include this much of the time.",
            "It does not include this half of the time.",
            "It does not include this much of next week.",
            "It does not include this part of last month.",
            "It does not include this half the time.",
            "It does not include this half an hour.",
            "It does not include this half this week.",
            "It does not include this half a day.",
            "It does not include this next week.",
            "It does not include this last week.",
            "It does not include this this week.",
            "It does not include this one this morning.",
            "It does not include this two days a week.",
            "It does not include this several times.",
            "It does not include this some days.",
            "It does not include this none of the time.",
            "It does not include this enough times.",
            "It does not include this once.",
            "It does not include this twice.",
            "It does not include this yesterday.",
            "It does not include this tomorrow.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 3. Round 60 fail-closed demonstrative controls vs non-demonstrative keep controls.
        for follow in (
            "It does not include this part of the warranty.",
            "It does not include this meaningful part of the warranty.",
            "It does not include this much of the warranty.",
            "It does not include this half of the warranty.",
            "It does not include this one of the warranties.",
            "It does not include this most popular warranty.",
            "It does not include this most popular time window.",
            "It does not include this all new warranty.",
            "It does not include this all new day pass.",
            "It does not include this legacy warranty.",
            "It does not include this warranty the next day.",
            "It does not include this warranty of the year.",
            "It does not include this time window.",
            "It does not include this week.",
            "It does not include this next release.",
            "It does not include this last warranty.",
            "It does not include this half day pass.",
            "It does not include this two day warranty.",
            "It does not include this next week release.",
            "It does not include this part of next release.",
            "It does not include this part our day.",
            "It does not include this part of the.",
            "It does not include this part of.",
            "It does not include this most.",
            "It does not include this half.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for follow in (
            "It does not include the part of the warranty.",
            "It does not include the meaningful part of the warranty.",
            "It does not include the core part of the warranty.",
            "It does not include any of the warranties.",
            "It does not include the most popular warranty.",
            "It does not include the all new warranty.",
            "It does not include the week.",
            "It does not include the next release.",
            "It does not include the last warranty.",
            "It does not include the half day pass.",
            "It does not include the two day warranty.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        _assert_vetoed(basic_sso_ents, intro, "It does not include a guide about this feature.", ([], ["Basic"], ["SSO"]))

    # ── Round 60 (fail-closed demonstrative anaphors, full-scan scaling bounds) ──

    def test_round60_fail_closed_demonstrative_anaphors(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_object_anaphor,
            _raw_token_seq,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. All 5 Codex Round 59 P1 repros + broad adversarial temporal/adjunct matrix.
        for follow in (
            "It ships without this all too often.",
            "It ships without this most nights of the week.",
            "It does not include this half of every week.",
            "It does not include this two hours a day.",
            "It ships without this next Monday.",
            "It ships without this most mornings before launch.",
            "It ships without this next weekend.",
            "It does not include this 90% of the time.",
            "It does not include this every other Tuesday.",
            "It does not include this next fiscal year.",
            "It does not include this all February.",
            "It does not include this all morning long.",
            "It does not include this almost never.",
            "It does not include this for the most part.",
            "It does not include this except on weekends.",
            "It does not include this most weekends of the year.",
            "It does not include this several hours a week.",
            "It does not include this part of next spring.",
            "It does not include this half of last winter.",
            "It does not include this warranty.",
            "It does not include that warranty.",
            "It does not include one of the warranties.",
            "It does not include this one.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. Single-site mutation killers (vetoes + keeps + direct unit checks).
        for follow in (
            "It offers neither this nor backups.",
            "It does not include backups nor this.",
            "It does not include that warranty is fine.",
            "It does not include this it is slow.",
            "It does not include them is slow.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        _assert_vetoed(basic_sso_ents, intro, "We confirmed that it is not included.", ([], ["Basic"], ["SSO"]))

        for follow in (
            "It does not include the warranty.",
            "It does not include backups.",
            "It does not include any warranty.",
            "It does not include our legacy plan.",
            "It does not include the core part of the warranty.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        for keep_follow in (
            "Basic is available and it is not that expensive.",
            "Basic is available and it is not one of the legacy plans.",
            "Basic is available and it is not free.",
        ):
            _assert_kept(basic_sso_ents, intro, keep_follow, ([], ["Basic"]))
        # Round 63 fail-closed boundary: `one`/generic-part-noun/anaphor/subordinator/relative route to Stage-3.
        for follow in (
            "It does not include any one of the warranties.",
            "It does not include the price of the feature.",
            "It does not include a guide about this feature.",
            "It does not include backups after that trial.",
            "It does not include backups for one vendor.",
            "It does not include reports that cover any part of this feature.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        for keep_follow in (
            "Banks reviewed Basic, and it is not true that it is slow.",
            "Banks reviewed Basic, and it is not true that it also is slow.",
            "Banks reviewed Basic, and it is not true that it really is slow.",
        ):
            _assert_kept(banks_ents, intro, keep_follow, (["Basic"], []))

        assert _has_object_anaphor(["this", "warranty"], at_index=0) is False
        assert _has_object_anaphor(["basic", "is", "it"]) is False
        assert _has_object_anaphor(["it", "does", "not", "include", "them", "is", "slow"]) is True

        # 4. Full-scan O(n) scaling + deterministic token-access bound (fixes R59 P2 #2).
        class _CountingSeq(Sequence[str]):
            def __init__(self, items: Sequence[str]) -> None:
                self._items = tuple(items)
                self.accesses = 0

            def __len__(self) -> int:
                return len(self._items)

            def __getitem__(self, idx: Any) -> Any:
                self.accesses += 1
                return self._items[idx]

        for clause, expected, max_factor in (
            ("It does not include " + "the two days " * 2048 + "warranty.", False, 4),
            ("It does not include " + "not that expensive " * 1024 + "today.", False, 4),
            ("It does not include " + "that it also is slow " * 1024 + "now.", False, 4),
        ):
            seq = _CountingSeq(_raw_token_seq(clause))
            t0 = time.process_time()
            assert _has_object_anaphor(seq) is expected
            elapsed = time.process_time() - t0
            assert seq.accesses <= max_factor * len(seq), (seq.accesses, len(seq))
            assert elapsed < 0.05, f"expected linear full-scan, took {elapsed:.4f}s CPU"

        fast_hit = _CountingSeq(_raw_token_seq("It does not include " + "one two days " * 2048 + "warranty."))
        t0 = time.process_time()
        assert _has_object_anaphor(fast_hit) is True
        elapsed = time.process_time() - t0
        assert fast_hit.accesses <= 16, fast_hit.accesses
        assert elapsed < 0.01, f"expected immediate full-scan hit, took {elapsed:.4f}s CPU"

    # ── Round 61 (multi-verb denials, unrelated-object guards, _is_embedded_subject_pronoun mutants) ──

    def test_round61_multi_verb_denials_and_unrelated_object_guards(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. All 3 Codex Round 60 P1 repros + multi-verb/passive/retraction/entitlement/possession matrix.
        for follow in (
            "It does not include this or offer backups.",
            "It ships without this every time it includes backups.",
            "It does not include this when it includes backups.",
            "It excludes this or removes backups.",
            "It excludes this when it includes backups.",
            "It does not include this when it removes backups.",
            "It removes backups or excludes this.",
            "It does not include this when it is wrong about backups.",
            "It is wrong about this when it includes backups.",
            "It does not include backups when it is wrong.",
            "It does not include backups when it is withdrawn.",
            "It does not include backups when it is removed.",
            "It does not include backups when it is not included.",
            "It does not include backups when it is not included in Pro.",
            "It does not include backups when it costs extra.",
            "Basic is available and it does not include backups when it costs extra.",
            "It offers no support for this or includes backups.",
            "It has no access to this when it includes backups.",
            "It does not come with it when it offers backups.",
            "It does not have it or include backups.",
            "It does not ship with it or include backups.",
            "It does not ship right now with it or include backups.",
            "We retract that when it includes backups.",
            "It does not include backups when it does not have it.",
            "It does not include backups when it has no access to it.",
            "It does not include backups when it has no support for it.",
            "It does not include backups when it does not come with it.",
            "It does not include backups or have it.",
            "It does not include backups nor have it.",
            "It does not include backups or support it.",
            "It does not include backups or come with it.",
            "Basic is available and it does not grant it.",
            "Basic is available and it does not have to grant it.",
            "Basic is available and it has not taken it out.",
            "Basic is available and it has been excluded.",
            "Basic does not grant it.",
            "We confirmed that Basic plan works and it does not grant it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # D1-masked Banks variant: vetoed with zero Stage-3 prompts (registered third-party entity).
        banks_grant = "Banks confirmed that Basic plan works and it does not grant it."
        m_banks = self._rec_model()
        out_banks = dispatch_connections(
            {
                "entities": banks_ents,
                "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=[intro, banks_grant],
            escalate=llm_choice.as_escalate(model=m_banks),
        )
        assert _edges(out_banks) == set(), out_banks["decisions"]
        assert self._choice_prompts(m_banks.prompts) == []

        # 2. Round 63 fail-closed boundary: single-clause simple unrelated keeps vs complex Stage-3 vetoes.
        _assert_kept(
            basic_sso_ents, intro,
            "It ships with backups and excludes dark mode.",
            ([], ["Basic"]),
        )
        for follow in (
            "Basic is available and it does not include backups for one vendor.",
            "Basic is available and it does not include reports that cover backups.",
            "Basic is available and it does not include a guide about this feature.",
            "Basic does not include backups for one vendor.",
            "Basic does not include reports that cover backups.",
            "Basic does not include a guide about this feature.",
            "Basic is available and it does not have backups for one vendor.",
            "Basic is available and it has no backups for one vendor.",
            "Basic is available and it does not support backups for one vendor.",
            "Basic is available and it does not come with backups for one vendor.",
            "It does not include backups or offer dark mode.",
            "It is available when it excludes backups.",
            "It does not include backups when it is wrong about dark mode.",
            "It does not ship backups without it.",
            "It does not offer backups with support for it.",
            "It does not ship backups for users who have it.",
            "It offers no support for backups before customers enjoy access to it.",
            "It offers no support for backups after customers have dark mode or it.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        banks_unrelated = "Banks confirmed that Basic plan works and it does not include backups."
        m_banks_u = self._rec_model()
        out_banks_u = dispatch_connections(
            {
                "entities": banks_ents,
                "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=[intro, banks_unrelated],
            escalate=llm_choice.as_escalate(model=m_banks_u),
        )
        assert _edges(out_banks_u) == set(), out_banks_u["decisions"]
        assert self._choice_prompts(m_banks_u.prompts) == []

        # 3. Codex Round 60 P2 #2 surviving-mutation witnesses for `_is_embedded_subject_pronoun`.
        for follow in (
            "It does not include it even once.",
            "It ships without it now too.",
            "It ships without it now.",
            "It does not include it completely.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

    # ── Round 62 (subclause-scoped unrelated-object guard, open-class denial preservation) ──

    def test_round62_subclause_and_top_level_anaphor_guards(self) -> None:
        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. All 6 Codex Round 61 P1 repros + broad open-class multi-predicate & subclause matrix.
        for follow in (
            "Basic does not grant it or include backups.",
            "Basic does not include backups or grant it.",
            "Basic does not include backups or even support it.",
            "Basic does not include backups or even have it.",
            "Basic does not include backups or even come with it.",
            "Basic does not include backups when it comes without it.",
            "Basic does not allow it or include backups.",
            "Basic does not include backups or allow it.",
            "Basic does not enable it or include backups.",
            "Basic does not include backups or enable it.",
            "Basic does not expose it or include backups.",
            "Basic does not include backups or expose it.",
            "Basic does not pay for it or include backups.",
            "Basic does not include backups or fail to grant it.",
            "Basic does not include backups or fail to even grant it.",
            "It does not include backups or fail to come with it.",
            "Basic does not include backups or fail to access it.",
            "Basic does not have to grant it or include backups.",
            "Basic does not include backups or have to grant it.",
            "Basic does not include backups or even come standard without it.",
            "It does not include backups or even ship with it.",
            "It does not include backups when it ships without this.",
            "It does not include backups or even ship standard with it.",
            "Basic does not even support it or include backups.",
            "Basic does not include backups or grant that.",
            "Basic does not include backups or grant that or offer dark mode.",
            "Basic does not include backups or grant that feature.",
            "Basic does not include backups or grant even that warranty.",
            "Basic does not include backups or confirm that it is not included.",
            "Basic does not include backups or has not taken it out.",
            "It does not include backups or is not available.",
            "It does not include backups nor is it available.",
            "It does not include backups or will not also be available.",
            "It does not include backups or is removed from Pro.",
            "It does not include backups or is withdrawn.",
            "It does not include backups or is unavailable.",
            "Basic excludes backups or is refusing support for it.",
            "Basic does not include backups or is not granting access to it.",
            "It does not include backups or grant a single outside service.",
            "It does not grant the feature or include backups.",
            "It only includes backups.",
            "It exclusively includes backups.",
            "It includes backups instead.",
            "It only ships with backups.",
            "It does not include backups if it excludes dark mode.",
            "It does not include backups even if it excludes dark mode.",
            "It does not include backups unless it includes dark mode.",
            "It does not include backups even when it is wrong.",
            "Basic does not include backups when it does not grant it.",
            "Basic does not include backups when it gives nothing to it.",
            "It was in fact permanently removed from sale.",
            "It was in fact permanently removed yesterday.",
            "It does not include backups or is in fact permanently removed from sale.",
            "It does not include backups or is in fact not included.",
            "It does not include backups or removed from sale.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # D1-masked Banks variant: vetoed with zero Stage-3 prompts.
        banks_follow = "Banks confirmed that Basic plan works and it does not include backups or grant it."
        m_banks = self._rec_model()
        out_banks = dispatch_connections(
            {
                "entities": banks_ents,
                "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=[intro, banks_follow],
            escalate=llm_choice.as_escalate(model=m_banks),
        )
        assert _edges(out_banks) == set(), out_banks["decisions"]
        assert self._choice_prompts(m_banks.prompts) == []

        # D3 regression guard: exact sentences route to Stage-3 in both source and item-only modes.
        for d3_sent in (
            "Basic actually includes SSO.",
            "Basic includes SSO fully.",
            "In Basic, SSO is fully included.",
        ):
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": basic_sso_ents, "points": [], "events": [], "operators": [], "relations": []},
                source_turns=[d3_sent],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (d3_sent, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and d3_sent in src_prompts[0], (d3_sent, src_prompts)

            m_it = self._rec_model()
            out_it = dispatch_connections(
                {
                    "entities": basic_sso_ents,
                    "points": [{"content": d3_sent, "quote": d3_sent, "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                escalate=llm_choice.as_escalate(model=m_it),
            )
            assert _edges(out_it) == set(), (d3_sent, out_it["decisions"])
            it_prompts = self._choice_prompts(m_it.prompts)
            assert len(it_prompts) == 1 and d3_sent in it_prompts[0], (d3_sent, it_prompts)

        # 2. Round 63/64 fail-closed boundary: unrelated-object denials route to Stage-3.
        for follow in (
            "It does not include error logs.",
            "It does not include the wrong address.",
            "It does not include deprecated logs.",
            "It does not include removed entries.",
            "It does not include withdrawn drafts.",
            "It does not include false positives.",
            "It does not ship with backups.",
            "It does not include backups since launch.",
            "It does not include backups or false alarms.",
            "It does not include reports that were removed.",
            "It does not include every time window.",
            "It does not include backups every time.",
            "It does not include backups even when it excludes dark mode.",
            "It does not include backups every time it excludes dark mode.",
            "Basic does not include backups when it never loads.",
            "It does not include a guide to the one vendor.",
            "It does not include a guide to this one vendor.",
            "Basic is not that expensive or does not include backups.",
            "It does not include backups for a while.",
            "It is available when it excludes backups.",
            "It does not include backups when it is wrong about dark mode.",
            "It offers no support for backups after customers have dark mode or it.",
            "It does not include backups during the trial or any one of the warranties.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

    # ── Round 63 (lean fail-closed unrelated-object & containment-anaphor boundary) ──

    def test_round63_fail_closed_unrelated_object_boundary(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_negated_containment_obj_anaphor,
            _raw_token_seq,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            container: str = "Basic",
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": [container, part]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src=container, dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": container, "dst": part, "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            part: str = "SSO",
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", part]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", part)}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst=part, predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", part)}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": part, "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. All 4 Codex Round 62 P1 repro groups + Codex Round 62 P2 #5 + open-class verb probes.
        for follow in (
            "Basic does not include backups that are encrypted or support it.",
            "Basic does not include reports that were removed or include it.",
            "It does not include backups or is in fact wrong.",
            "It does not include backups or is in fact false.",
            "It does not include backups or is in fact incorrect.",
            "It does not include backups or is in fact unavailable.",
            "It does not include backups or is in fact no longer available.",
            "Is it included when requested?",
            "Is it included when we pay?",
            "Basic does not include backups or pay for it.",
            "Basic does not include backups or even pay for it.",
            "Basic does not provide users with it or include backups.",
            "Basic does not provide users with it.",
            "Basic does not include backups or rely on it.",
            "Basic does not include backups or depend on it.",
            "Basic does not include backups or work with it.",
            "It does not include backups or seems wrong.",
            "It does not include reports that it has removed.",
            "It does not include reports that it has deleted.",
            "It does not include reports that it has rejected.",
            "It does not include backups - removed.",
            "It does not include backups - removed from Pro.",
            "It does not include backups / not included.",
            "It does not include backups - wrong.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        # 3. Round 64 fail-closed boundary: cue-bearing unrelated-object denials route to Stage-3
        #    (D1 Banks stays masked); non-cue statements stay kept without the exemption.
        for follow in (
            "It was wrong about our salary.",
            "It does not include error logs.",
            "It does not include the wrong address.",
            "It does not include false alarms.",
            "It does not include deprecated logs.",
            "It does not include removed entries.",
            "It does not include withdrawn drafts.",
            "It does not include backups.",
            "It does not ship with backups.",
            "It ships without backups.",
            "It excludes dark mode.",
            "It removes the warranty.",
            "It lacks the warranty.",
            "It does not offer support for dark mode.",
            "It does not provide access to backups.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))
        for keep_follow in (
            "It does not have a daily limit.",
            "It has no issues.",
            "It does not support password resets.",
            "It does not come with a warranty.",
        ):
            _assert_kept(basic_sso_ents, intro, keep_follow, ([], ["Basic"]))
        banks_unrelated = "Banks confirmed that Basic plan works and it does not include backups."
        m_banks_u = self._rec_model()
        out_banks_u = dispatch_connections(
            {
                "entities": banks_ents,
                "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
                "events": [], "operators": [], "relations": [],
            },
            source_turns=[intro, banks_unrelated],
            escalate=llm_choice.as_escalate(model=m_banks_u),
        )
        assert _edges(out_banks_u) == set(), out_banks_u["decisions"]
        assert self._choice_prompts(m_banks_u.prompts) == []

        # 4. D3 regression guard: exact sentences route to Stage-3 in both source and item-only modes.
        for d3_sent in (
            "Basic actually includes SSO.",
            "Basic includes SSO fully.",
            "In Basic, SSO is fully included.",
        ):
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": basic_sso_ents, "points": [], "events": [], "operators": [], "relations": []},
                source_turns=[d3_sent],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (d3_sent, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and d3_sent in src_prompts[0], (d3_sent, src_prompts)

            m_it = self._rec_model()
            out_it = dispatch_connections(
                {
                    "entities": basic_sso_ents,
                    "points": [{"content": d3_sent, "quote": d3_sent, "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                escalate=llm_choice.as_escalate(model=m_it),
            )
            assert _edges(out_it) == set(), (d3_sent, out_it["decisions"])
            it_prompts = self._choice_prompts(m_it.prompts)
            assert len(it_prompts) == 1 and d3_sent in it_prompts[0], (d3_sent, it_prompts)

        # 5. Direct unit tests killing all 22 single-site branches across both lean functions.
        for label, sample, expected in (
            ("have", "It does not have it.", True),
            ("has", "Basic has it.", True),
            ("had", "Basic had it.", True),
            ("have-to", "We do not have to configure it.", False),
            ("support", "It does not support it.", True),
            ("supports", "It supports it.", True),
            ("without", "It ships without it.", True),
            ("access-to", "It provides no access to it.", True),
            ("access-non-to", "It grants access for it.", False),
            ("come-with", "It does not come with it.", True),
            ("come-win2", "It does not come standard with it.", True),
            ("come-win3", "It does not come standard now with it.", True),
            ("come-stop", "It does not come to us with it.", False),
            ("no-anaphor", "It does not support backups.", False),
            ("subj-only", "It does not support backups today.", False),
        ):
            assert _has_negated_containment_obj_anaphor(_raw_token_seq(sample)) is expected, label

        # 6. Strict O(n) scaling check for `_has_negated_containment_obj_anaphor`.
        class _LinearCountingSeq(Sequence[str]):
            def __init__(self, items: Sequence[str]) -> None:
                self._items = tuple(items)
                self.accesses = 0

            def __len__(self) -> int:
                return len(self._items)

            def __getitem__(self, idx: Any) -> Any:
                self.accesses += 1
                return self._items[idx]

        anaphor_raw = tuple(["alpha", "beta"] * 2048)
        anaphor_seq = _LinearCountingSeq(anaphor_raw)
        assert _has_negated_containment_obj_anaphor(anaphor_seq) is False
        assert anaphor_seq.accesses <= 4 * len(anaphor_seq), (anaphor_seq.accesses, len(anaphor_seq))
        t0 = time.process_time()
        assert _has_negated_containment_obj_anaphor(anaphor_raw) is False
        elapsed = time.process_time() - t0
        assert elapsed < 0.02, f"expected strict O(n) containment scan, took {elapsed:.4f}s CPU"

    # ── Round 64 (no unrelated-object exemption, bare-retraction punctuation parity, currency isolation) ──

    def test_round64_no_unrelated_object_exemption_and_bare_retraction_parity(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_negated_containment_obj_anaphor,
            _sentences_match_candidate_clause,
            _split_sentences,
            _starts_with_bare_retraction,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", "SSO"]}]
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (follow, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and follow in src_prompts[0], (follow, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                _gb, receipt = _ground_model_containment_proposals(
                    {**b_it, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", "SSO"]}]
            out_src = dispatch_connections(
                {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                source_turns=[first_sent, follow],
            )
            assert _edges(out_src) == {("Basic", "SSO")}, (follow, out_src["decisions"])
            for tags in tag_sets:
                b_kp = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                assert containment_proposal_grounding(
                    b_kp, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is True, (follow, tags)
                assert _edges(dispatch_connections(b_kp)) == {("Basic", "SSO")}, (follow, tags)
                _gb, k_rec = _ground_model_containment_proposals(
                    {**b_kp, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                )
                assert k_rec.get("containment_kept", 0) == 1, (follow, tags, k_rec)

        # 1. All 3 Codex Round 63 P1 groups + bare-retraction punctuation variants across all modes.
        for follow in (
            "It no longer ships with Basic.",
            "It doesn't come with Basic.",
            "It doesn't ship with the Basic plan.",
            "It does not ship anymore.",
            "It was wrong about its inclusion in Basic.",
            "It was wrong about being available.",
            "It does not include backups - removed.",
            "It does not include backups - removed yesterday.",
            "It does not include backups / wrong again.",
            "It does not include backups - no longer available.",
            "It does not include backups \u2014 removed.",
            "It is fast \u2014 removed.",
            "It is fast; removed.",
            "It is fast: removed.",
            "It is fast \u2014 wrong.",
            "It is fast; unavailable.",
            "It is fast \u2014 permanently removed.",
            "It is fast; completely wrong.",
            "It is fast \u2014 never included.",
            "It is fast (removed).",
            "Basic works \u2014 removed.",
            "Basic works; wrong again.",
            "Basic works: unavailable.",
            "Basic works (removed).",
            "Basic works. Removed.",
            "Basic works \u2014 permanently removed.",
            "Basic works \u2014 never included.",
            "Basic works; however, not included.",
            "Basic works; however, removed.",
            "Basic works. Unless you upgrade.",
            "Basic does not include backups \u2014 removed from the Basic plan yesterday.",
            "Removed from the Basic plan yesterday.",
            "Excluded from Basic.",
            "Unavailable in Basic.",
            "Removed.",
            "Withdrawn.",
            "Unavailable.",
            "Wrong.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"], ["SSO"]))

        # 2. D1-masked Banks variants (0 edges, 0 prompts) + third-party Banks isolation keeps.
        for banks_veto in (
            "Banks confirmed that Basic plan works and it does not include backups - removed yesterday.",
            "Banks confirmed that Basic plan works and it does not include backups \u2014 removed.",
            "Banks confirmed that Basic plan works and it is fast \u2014 removed.",
            "Banks confirmed that Basic plan works and it was wrong about its inclusion in Basic.",
        ):
            m_bv = self._rec_model()
            out_bv = dispatch_connections(
                {
                    "entities": banks_ents,
                    "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                source_turns=[intro, banks_veto],
                escalate=llm_choice.as_escalate(model=m_bv),
            )
            assert _edges(out_bv) == set(), (banks_veto, out_bv["decisions"])
            assert self._choice_prompts(m_bv.prompts) == [], (banks_veto, m_bv.prompts)

        for banks_keep in (
            "Banks is fast, removed.",
            "Basic works. Banks is fast, removed.",
            "Basic works, Banks is fast, removed.",
        ):
            _assert_kept(banks_ents, intro, banks_keep, (["Basic", "Banks"], []))

        # 3. Currency non-disclosure (pf & seg batches, source & untagged item-only) + entitlement/non-currency controls.
        for private_turn in (
            "They canceled Alice's salary increase of CHF 190000.",
            "It was wrong about their salary of USD 190k.",
        ):
            for batch in (self._pf_batch(intro), self._seg_batch(intro)):
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    batch,
                    source_turns=[intro, private_turn],
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == set(), (private_turn, out_src["decisions"])
                assert self._choice_prompts(m_src.prompts) == [], (private_turn, m_src.prompts)

                m_it = self._rec_model()
                b_it = {
                    **batch,
                    "points": [
                        *batch["points"],
                        {"content": private_turn, "quote": private_turn, "about_entities": []},
                    ],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (private_turn, out_it["decisions"])
                assert self._choice_prompts(m_it.prompts) == [], (private_turn, m_it.prompts)

        for disclose_turn in (
            "It costs $10.",
            "It requires $10.",
            "Only if they pay \u20ac20.",
            "It is not included.",
        ):
            _assert_vetoed(basic_sso_ents, intro, disclose_turn, ([], ["Basic"], ["SSO"]))

        # 4. Direct unit mutation killers for `_starts_with_bare_retraction` and `_sentences_match_candidate_clause`.
        for toks, expected in (
            ((), False),
            (("removed",), True),
            (("now", "removed"), True),
            (("permanently", "removed"), True),
            (("now", "permanently", "removed"), True),
            (("now",), False),
            (("permanently",), False),
            (("backups", "removed"), False),
            (("no", "removed"), False),
        ):
            assert _starts_with_bare_retraction(toks) is expected, toks

        for text, expected in (
            ("Basic works. Banks is fast. Removed.", False),
            ("Basic works, Banks is fast. Removed.", False),
            ("Basic works. Removed.", True),
            ("Basic works \u2014 removed.", True),
            ("Basic works. It is the only thing on the price list.", False),
            ("Basic works. Maybe.", False),
            ("Basic works. We do not include it.", True),
            ("Basic works. Costs $10.", False),
            ("Basic: it is not included.", True),
            ("Basic works; however, not included.", True),
            ("Basic works. Unless you upgrade.", True),
        ):
            assert _sentences_match_candidate_clause(_split_sentences(text), ("basic",), ("banks",)) is expected, text

        # 5. Worst-case O(n) scaling guards (`<= 8 * len(seq)` for anaphor scan, `<= 4 * len(seq)` for bare retraction).
        class _LinearCountingSeq(Sequence[str]):
            def __init__(self, items: Sequence[str]) -> None:
                self._items = tuple(items)
                self.accesses = 0

            def __len__(self) -> int:
                return len(self._items)

            def __getitem__(self, idx: Any) -> Any:
                self.accesses += 1
                return self._items[idx]

        come_raw = tuple(["come"] * 2048 + ["it"])
        come_seq = _LinearCountingSeq(come_raw)
        assert _has_negated_containment_obj_anaphor(come_seq) is False
        assert come_seq.accesses <= 8 * len(come_seq), (come_seq.accesses, len(come_seq))
        t0 = time.process_time()
        assert _has_negated_containment_obj_anaphor(come_raw) is False
        elapsed = time.process_time() - t0
        assert elapsed < 0.02, f"expected linear containment scan, took {elapsed:.4f}s CPU"

        retract_raw = tuple(["now", "permanently"] * 2048 + ["removed"])
        retract_seq = _LinearCountingSeq(retract_raw)
        assert _starts_with_bare_retraction(retract_seq) is True
        assert retract_seq.accesses <= 4 * len(retract_seq), (retract_seq.accesses, len(retract_seq))
        t0 = time.process_time()
        assert _starts_with_bare_retraction(retract_raw) is True
        elapsed = time.process_time() - t0
        assert elapsed < 0.02, f"expected linear bare-retraction scan, took {elapsed:.4f}s CPU"

        # 6. D3 regression guard (source and item-only modes).
        for d3_sent in (
            "Basic actually includes SSO.",
            "Basic includes SSO fully.",
            "In Basic, SSO is fully included.",
        ):
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": basic_sso_ents, "points": [], "events": [], "operators": [], "relations": []},
                source_turns=[d3_sent],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (d3_sent, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and d3_sent in src_prompts[0], (d3_sent, src_prompts)

            m_it = self._rec_model()
            out_it = dispatch_connections(
                {
                    "entities": basic_sso_ents,
                    "points": [{"content": d3_sent, "quote": d3_sent, "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                escalate=llm_choice.as_escalate(model=m_it),
            )
            assert _edges(out_it) == set(), (d3_sent, out_it["decisions"])
            it_prompts = self._choice_prompts(m_it.prompts)
            assert len(it_prompts) == 1 and d3_sent in it_prompts[0], (d3_sent, it_prompts)

    # ── Round 65 (currency isolation, spaced dash/slash splits, bare-neg candidate parity, source prefilter) ──

    def test_round65_currency_punctuation_bare_neg_and_prefilter_parity(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_currency,
            _has_negated_containment_obj_anaphor,
            _is_private_currency_text,
            _item_is_followup,
            _sentence_qualifies_followup,
            _sentences_match_candidate_clause,
            _split_clauses,
            _split_sentences,
            _starts_with_bare_retraction,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        banks_ents = [
            *basic_sso_ents,
            {"name": "Banks", "kind": "product-strategy:customerSegment"},
        ]
        pf_base = self._pf_batch(intro)
        seg_base = self._seg_batch("Basic targets SSO.")

        def _assert_vetoed(
            ents: list[dict],
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            check_src_gap: bool = False,
            check_grounding_keep: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", "SSO"]}]
            turn_lists = [[first_sent, follow]]
            if check_src_gap:
                turn_lists.append([first_sent, "Thanks.", follow])
            for turns in turn_lists:
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                    source_turns=turns,
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == set(), (turns, out_src["decisions"])
                src_prompts = self._choice_prompts(m_src.prompts)
                assert len(src_prompts) == 1 and follow in src_prompts[0], (turns, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                if check_grounding_keep:
                    _gb, receipt = _ground_model_containment_proposals(
                        {**b_it, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                    )
                    assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                    assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_kept(
            ents: list[dict],
            first_sent: str,
            follow: str,
            *,
            check_src_gap: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", "SSO"]}]
            turn_lists = [[first_sent, follow]]
            if check_src_gap:
                turn_lists.append([first_sent, "Thanks.", follow])
            for turns in turn_lists:
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    {"entities": ents, "points": pts0, "events": [], "operators": [], "relations": []},
                    source_turns=turns,
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == {("Basic", "SSO")}, (turns, out_src["decisions"])
                assert self._choice_prompts(m_src.prompts) == [], (turns, m_src.prompts)

        # 1. P1 #1: private currency variants (adjacent digits, INR, full-width USD, commas, mixed clauses).
        for private_turn in (
            "They canceled Alice's salary increase of CHF190000.",
            "They canceled Alice's salary increase of 190000CHF.",
            "It was wrong about their salary of USD190k.",
            "It was wrong about their salary of INR 190000.",
            "It was wrong about their salary of \uff35\uff33\uff24 190k.",
            "They canceled Alice's salary of CHF 190,000.",
            "Correction: only if they pay \u20ac20: my salary is $190k.",
            "It costs $10, and my salary is $190k.",
            "Only if they pay \u20ac20 \u2014 my salary is $190k.",
            "Only if they pay \u20ac20. My salary is $190k.",
            "They canceled Alice's salary unless she leaves ($190k).",
            "They canceled Alice's salary unless she leaves $190k.",
            "They canceled Alice's pay of $190k.",
        ):
            assert _has_currency(private_turn) is True, private_turn
            assert _is_private_currency_text(private_turn) is True, private_turn
            for batch, i0 in ((pf_base, intro), (seg_base, "Basic targets SSO.")):
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    batch, source_turns=[i0, private_turn],
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == set(), (private_turn, out_src["decisions"])
                assert self._choice_prompts(m_src.prompts) == [], (private_turn, m_src.prompts)

                m_it = self._rec_model()
                b_it = {
                    **batch,
                    "points": [
                        *batch["points"],
                        {"content": private_turn, "quote": private_turn, "about_entities": []},
                    ],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (private_turn, out_it["decisions"])
                assert self._choice_prompts(m_it.prompts) == [], (private_turn, m_it.prompts)

        # 2. P1 #2: mixed content/quote items withhold the entire item across both families.
        for content_txt, quote_txt in (
            ("Removed.", "Removed. My salary is $190k."),
            ("Removed. My salary is $190k.", "Removed."),
            ("Removed.", "Removed. Banks confirmed it."),
        ):
            for batch in (pf_base, seg_base):
                ents = (
                    banks_ents
                    if batch is pf_base
                    else [*batch["entities"], {"name": "Banks", "kind": "product-strategy:customerSegment"}]
                )
                m_it = self._rec_model()
                b_it = {
                    **batch,
                    "entities": ents,
                    "points": [
                        *batch["points"],
                        {"content": content_txt, "quote": quote_txt, "about_entities": []},
                    ],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (content_txt, quote_txt, out_it["decisions"])
                prompts = self._choice_prompts(m_it.prompts)
                if "Banks" in quote_txt:
                    # For Basic -> SSO, the Banks-bearing item must never be disclosed (only SSO -> Banks may ask about Banks itself).
                    assert [p for p in prompts if "to Banks?" not in p] == [], (content_txt, quote_txt, prompts)
                else:
                    assert prompts == [], (content_txt, quote_txt, prompts)

        # 3. P1 #3: 35-case candidate-led punctuation sweep + compound non-regression.
        for sep in (" - ", " / ", " \u2014 ", " -- ", "; ", ": ", ". "):
            for denial in ("removed.", "never included.", "not included.", "no longer available.", "wrong again."):
                _assert_vetoed(
                    basic_sso_ents, intro, f"Basic works{sep}{denial}",
                    ([], ["Basic"]), check_src_gap=True,
                )
        for compound, expected_parts in (
            ("Pro-Paket includes Audit-Logs.", ["Pro-Paket includes Audit-Logs."]),
            ("Add-on costs $10/mo with 24/7 support.", ["Add-on costs $10/mo with 24/7 support."]),
            ("SOC 2 and ISO 27001 apply.", ["SOC 2", "ISO 27001 apply."]),
        ):
            assert _split_clauses(compound) == expected_parts, compound
        assert _split_clauses("Basic works\uff1bremoved.") == ["Basic works", "removed."]
        assert _split_clauses("Basic works \uff0f removed.") == ["Basic works", "removed."]

        # 4. P1 #4: bare negations naming the candidate.
        for follow in (
            "Never included in Basic.",
            "Not included in Basic.",
            "No longer available in Basic.",
            "Does not ship with Basic.",
            "Basic works. Never included in Basic.",
            "Actually, not included in Basic.",
        ):
            _assert_vetoed(
                basic_sso_ents, intro, follow,
                ([], ["Basic"], ["SSO"]),
                check_src_gap=True, check_grounding_keep=True,
            )

        # 5. P1 #5: explicit cross-sentence retractions + benign "the only" superlative vs "only available".
        for follow in (
            "Basic works. It was removed.",
            "Basic works; it was removed.",
            "Basic works. It is not included.",
            "Basic works; it is not included.",
            "Basic works. It was permanently removed from the starter plan yesterday.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"]), check_src_gap=True)
        _assert_vetoed(basic_sso_ents, intro, "It is only available in Pro.", ([], ["Basic"], ["SSO"]))

        # 6. P1 #6: source prefilter with intervening neutral turn ("Thanks.") + benign/Banks keeps.
        for follow in (
            "Removed from Basic.",
            "Never included in Basic.",
            "Not included in Basic.",
            "Basic works - removed.",
            "Basic works. It was removed.",
        ):
            _assert_vetoed(basic_sso_ents, intro, follow, ([], ["Basic"]), check_src_gap=True)
        _assert_kept(basic_sso_ents, intro, "Basic works.", check_src_gap=True)
        _assert_kept(banks_ents, intro, "Basic works, Banks is fast, removed.", check_src_gap=True)

        # 7. P2 #7: legitimate currency restrictions still disclose to Stage-3 across both families & modes.
        for disclose_turn in (
            "Actually, only if they pay \u20ac20.",
            "Correction: only if they pay \u20ac20.",
            "It is not included unless you pay $10.",
            "It costs 10,000 USD.",
            "Only for \u20ac20.",
            "It is not included, actually, only if they pay \u20ac20.",
            "It is not included, actually only for \u20ac20.",
        ):
            assert _is_private_currency_text(disclose_turn) is False, disclose_turn
            for batch, i0 in ((pf_base, intro), (seg_base, "Basic targets SSO.")):
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    batch, source_turns=[i0, disclose_turn],
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == set(), (disclose_turn, out_src["decisions"])
                assert len(self._choice_prompts(m_src.prompts)) == 1, (disclose_turn, m_src.prompts)

                m_it = self._rec_model()
                b_it = {
                    **batch,
                    "points": [
                        *batch["points"],
                        {"content": disclose_turn, "quote": disclose_turn, "about_entities": []},
                    ],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (disclose_turn, out_it["decisions"])
                assert len(self._choice_prompts(m_it.prompts)) == 1, (disclose_turn, m_it.prompts)

        # 8. P2 #8: closed adverb list never consumes unrelated `-ly` subjects.
        for keep_follow in (
            "Emily removed her tax documents.",
            "Kimberly deleted the draft.",
            "Beverly canceled the meeting.",
            "Family removed the old files.",
            "Supply dropped 20%.",
        ):
            _assert_kept(basic_sso_ents, intro, keep_follow)

        # 9. Bonus `mistaken`, `Discontinued.`, and exhaustive opener/adverb member coverage.
        _assert_vetoed(basic_sso_ents, intro, "It is mistaken about being included.", ([], ["Basic"], ["SSO"]))
        _assert_vetoed(basic_sso_ents, intro, "Discontinued.", ([], ["Basic"], ["SSO"]))
        for opener in (
            "removed", "excluded", "discontinued", "deprecated", "disabled",
            "retired", "deleted", "canceled", "cancelled", "dropped", "omitted",
            "withdrawn", "retracted", "rejected", "denied", "refuted", "disputed",
            "forbidden", "prohibited", "restricted",
            "unavailable", "unsupported", "absent", "missing",
            "wrong", "false", "incorrect", "untrue",
        ):
            assert _starts_with_bare_retraction((opener,)) is True, opener
        for adv in (
            "now", "still", "already", "also", "just", "even", "almost",
            "very", "quite", "rather", "permanently", "temporarily", "completely",
            "totally", "entirely", "fully", "partially", "officially", "formally",
            "recently", "previously", "formerly", "currently", "really",
        ):
            assert _starts_with_bare_retraction((adv, "removed")) is True, adv
        assert _starts_with_bare_retraction(("emily", "removed", "her", "tax")) is False
        assert _item_is_followup({"content": "Removed.", "quote": "Removed. Banks confirmed it."}, ("Banks",)) is False
        assert _sentences_match_candidate_clause(_split_sentences("Basic: costs $10."), ("basic",), ("banks",)) is True
        assert _sentence_qualifies_followup(
            "We do not include it.", ".", allow_bare_fragment=False, allow_subject_anaphor=False,
        ) is False
        assert _sentence_qualifies_followup(
            "We do not include it.", ".", allow_bare_fragment=False, allow_subject_anaphor=True,
        ) is True
        assert _sentence_qualifies_followup(
            "Costs $10.", ".", allow_bare_fragment=False, allow_subject_anaphor=False,
        ) is False
        assert _sentence_qualifies_followup(
            "Costs $10.", ".", allow_bare_fragment=False, allow_subject_anaphor=True,
        ) is True

        # 10. Linear O(n) scaling + D3 regression guard.
        class _LinearCountingSeq(Sequence[str]):
            def __init__(self, items: Sequence[str]) -> None:
                self._items = tuple(items)
                self.accesses = 0

            def __len__(self) -> int:
                return len(self._items)

            def __getitem__(self, idx: Any) -> Any:
                self.accesses += 1
                return self._items[idx]

        come_raw = tuple(["come"] * 2048 + ["it"])
        come_seq = _LinearCountingSeq(come_raw)
        assert _has_negated_containment_obj_anaphor(come_seq) is False
        assert come_seq.accesses <= 8 * len(come_seq), (come_seq.accesses, len(come_seq))
        t0 = time.process_time()
        assert _has_negated_containment_obj_anaphor(come_raw) is False
        assert time.process_time() - t0 < 0.02

        retract_raw = tuple(["now", "permanently"] * 2048 + ["removed"])
        retract_seq = _LinearCountingSeq(retract_raw)
        assert _starts_with_bare_retraction(retract_seq) is True
        assert retract_seq.accesses <= 4 * len(retract_seq), (retract_seq.accesses, len(retract_seq))
        t0 = time.process_time()
        assert _starts_with_bare_retraction(retract_raw) is True
        assert time.process_time() - t0 < 0.02

        for d3_sent in (
            "Basic actually includes SSO.",
            "Basic includes SSO fully.",
            "In Basic, SSO is fully included.",
        ):
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": basic_sso_ents, "points": [], "events": [], "operators": [], "relations": []},
                source_turns=[d3_sent],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (d3_sent, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and d3_sent in src_prompts[0], (d3_sent, src_prompts)

            m_it = self._rec_model()
            out_it = dispatch_connections(
                {
                    "entities": basic_sso_ents,
                    "points": [{"content": d3_sent, "quote": d3_sent, "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                escalate=llm_choice.as_escalate(model=m_it),
            )
            assert _edges(out_it) == set(), (d3_sent, out_it["decisions"])
            it_prompts = self._choice_prompts(m_it.prompts)
            assert len(it_prompts) == 1 and d3_sent in it_prompts[0], (d3_sent, it_prompts)

    # ── Round 66 (currency disclosure gates, numeric commas, scoped the-only, passive -ly checks) ──

    def test_round66_currency_gate_only_scope_and_ly_passive_parity(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_currency,
            _has_negated_containment_obj_anaphor,
            _is_benign_cross_sent_the_only,
            _is_private_currency_text,
            _raw_token_seq,
            _relevant_turns_and_veto,
            _starts_with_bare_retraction,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        pf_base = self._pf_batch(intro)
        seg_base = self._seg_batch("Basic targets SSO.")

        def _assert_vetoed(
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            check_src_gap: bool = False,
            check_grounding_keep: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", "SSO"]}]
            turn_lists = [[first_sent, follow]]
            if check_src_gap:
                turn_lists.append([first_sent, "Thanks.", follow])
            for turns in turn_lists:
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    {"entities": basic_sso_ents, "points": pts0, "events": [], "operators": [], "relations": []},
                    source_turns=turns,
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == set(), (turns, out_src["decisions"])
                src_prompts = self._choice_prompts(m_src.prompts)
                assert len(src_prompts) == 1 and follow in src_prompts[0], (turns, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": basic_sso_ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                if check_grounding_keep:
                    _gb, receipt = _ground_model_containment_proposals(
                        {**b_it, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                    )
                    assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                    assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        # 1. P1 #1: candidate-matching & all 5 modes withhold private currency while keeping the veto.
        assert _relevant_turns_and_veto(
            ["Basic includes SSO.", "Not included in Basic. My salary is $190k."],
            ["SSO"], [], cand_names=["Basic"],
        ) == (["Basic includes SSO."], [], ["Not included in Basic. My salary is $190k."])
        for priv_cand in (
            "Not included in Basic. My salary is $190k.",
            "Basic works. It was removed. My salary is $190k.",
        ):
            pts0 = [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}]
            for turns in ([intro, priv_cand], [intro, "Thanks.", priv_cand]):
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    {"entities": basic_sso_ents, "points": pts0, "events": [], "operators": [], "relations": []},
                    source_turns=turns,
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == set(), (turns, out_src["decisions"])
                assert self._choice_prompts(m_src.prompts) == [], (turns, m_src.prompts)
            for tags in ([], ["Basic"], ["SSO"]):
                m_it = self._rec_model()
                b_it = {
                    "entities": basic_sso_ents,
                    "points": [*pts0, {"content": priv_cand, "quote": priv_cand, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (priv_cand, tags, out_it["decisions"])
                assert self._choice_prompts(m_it.prompts) == [], (priv_cand, tags, m_it.prompts)

        for batch in (pf_base, seg_base):
            m_mix = self._rec_model()
            b_mix = {
                **batch,
                "points": [
                    *batch["points"],
                    {"content": "Not included in Basic.", "quote": "My salary is $190k.", "about_entities": []},
                ],
            }
            out_mix = dispatch_connections(b_mix, escalate=llm_choice.as_escalate(model=m_mix))
            assert _edges(out_mix) == set(), out_mix["decisions"]
            assert self._choice_prompts(m_mix.prompts) == [], m_mix.prompts

        # 2. P1 #2: conditional compensation turns stay private across both families & modes.
        for priv_cond in (
            "They canceled Alice's pay of $190k unless she stays.",
            "They canceled her $190k salary if she refused the contract.",
            "They canceled Alice's salary if she refuses to pay $190k.",
            "Only if Alice's salary is $190k.",
            "It costs Alice her $190k salary.",
        ):
            assert _is_private_currency_text(priv_cond) is True, priv_cond
            for batch, i0 in ((pf_base, intro), (seg_base, "Basic targets SSO.")):
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    batch, source_turns=[i0, priv_cond],
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == set(), (priv_cond, out_src["decisions"])
                assert self._choice_prompts(m_src.prompts) == [], (priv_cond, m_src.prompts)
                m_it = self._rec_model()
                b_it = {
                    **batch,
                    "points": [*batch["points"], {"content": priv_cond, "quote": priv_cond, "about_entities": []}],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (priv_cond, out_it["decisions"])
                assert self._choice_prompts(m_it.prompts) == [], (priv_cond, m_it.prompts)

        # 3. P1 #3: expanded ISO-4217 + digit+multiplier suffix + case-sensitive colliding codes vs false positives.
        for curr_txt in (
            "It was wrong about my salary of 190kUSD.",
            "It was wrong about my salary of 190000 SAR.",
            "It was wrong about my salary of PKR 190000.",
            "It was wrong about my salary of TRY 190000.",
            "It was wrong about my salary of COP 50000.",
            "It was wrong about my salary of PHP 50000.",
            "It was wrong about my salary of 190k\uff35\uff33\uff24.",
        ):
            assert _has_currency(curr_txt) is True, curr_txt
            for batch, i0 in ((pf_base, intro), (seg_base, "Basic targets SSO.")):
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    batch, source_turns=[i0, curr_txt],
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == set(), (curr_txt, out_src["decisions"])
                assert self._choice_prompts(m_src.prompts) == [], (curr_txt, m_src.prompts)
        for non_curr in ("SOC 2", "ISO 27001", "PHP 8", "try 2 times", "Ron", "cop", "pen", "won"):
            assert _has_currency(non_curr) is False, non_curr

        # 4. P1 #4: `the only` restrictions escalate everywhere; benign T-cross-sentence superlative stays excluded.
        for only_txt in (
            "It is the only feature behind a paywall.",
            "It is the only thing behind a paywall.",
            "It is the only feature reserved for Pro.",
            "It is the only thing reserved for Pro.",
            "It is the only one you have to pay for.",
            "Basic works. It is the only feature behind a paywall.",
            "Basic works. It is the only feature reserved for Pro.",
            "Basic works. It is the only one you have to pay for.",
        ):
            _assert_vetoed(intro, only_txt, ([], ["Basic"]))
        t_sent = "It is the only thing on the price list that a customer installs themselves."
        t_toks = _raw_token_seq(t_sent)
        assert _is_benign_cross_sent_the_only(t_sent, t_toks, frozenset(t_toks)) is True
        for neg_only in (
            "It is the only thing on the price list and not free.",
            "It is the only thing on the price list without support.",
            "It is the only feature behind a paywall.",
            "It is the only thing behind a paywall.",
            "It is the only feature reserved for Pro.",
            "It is the only thing reserved for Pro.",
            "It is the only one you have to pay for.",
            "It is only available on the price list.",
        ):
            ntoks = _raw_token_seq(neg_only)
            assert _is_benign_cross_sent_the_only(neg_only, ntoks, frozenset(ntoks)) is False, neg_only

        # 5. P1 #5: open-class `-ly` retractions with passive/intransitive continuation vs active unrelated subjects.
        for ly_veto in (
            "Explicitly excluded from Basic.",
            "Intentionally excluded from Basic.",
            "Basic works. Intentionally removed.",
            "Deliberately omitted from Basic.",
        ):
            _assert_vetoed(
                intro, ly_veto, ([], ["Basic"]),
                check_src_gap=True, check_grounding_keep=True,
            )
        for ly_veto in (
            "Quietly retired last month.",
            "Officially discontinued.",
            "Emily removed it.",
        ):
            _assert_vetoed(
                intro, ly_veto, ([], ["Basic"]),
                check_grounding_keep=True,
            )
        for keep_follow in (
            "Emily removed her tax documents.",
            "Kimberly deleted the draft.",
            "Beverly canceled the meeting.",
            "Kelly dropped the ball.",
            "Italy restricted short-term rentals.",
            "Family removed the old files.",
            "Supply dropped 20%.",
        ):
            m_kp = self._rec_model()
            out_kp = dispatch_connections(
                pf_base, source_turns=[intro, keep_follow],
                escalate=llm_choice.as_escalate(model=m_kp),
            )
            assert _edges(out_kp) == {("Basic", "SSO")}, (keep_follow, out_kp["decisions"])
            assert self._choice_prompts(m_kp.prompts) == [], (keep_follow, m_kp.prompts)

        # 6. P1 #6 & P2 #7: numeric commas & parenthetical currency labels vs private salary tags.
        for price_txt in (
            "It costs 1,000 USD.",
            "It costs 1,500 EUR.",
            "It costs 10,000USD.",
            "It costs $10 (USD).",
            "It costs 1,000.",
            "It is not included unless you pay $10 (USD).",
            "Only if they pay \u20ac20 (EUR).",
            "Basic excludes it unless you pay $50.",
        ):
            _assert_vetoed(intro, price_txt, ([], ["Basic"]))
        for priv_tag in ("Removed. (USD).", "It costs $10 (my salary is $190k)."):
            assert _is_private_currency_text(priv_tag) is True, priv_tag
            m_pt = self._rec_model()
            out_pt = dispatch_connections(
                pf_base, source_turns=[intro, priv_tag],
                escalate=llm_choice.as_escalate(model=m_pt),
            )
            assert _edges(out_pt) == set(), (priv_tag, out_pt["decisions"])
            assert self._choice_prompts(m_pt.prompts) == [], (priv_tag, m_pt.prompts)

        # 7. P2 #8: independent hardcoded literal membership pinning for every word set in `_starts_with_bare_retraction`.
        for opener in (
            "removed", "excluded", "discontinued", "deprecated", "disabled",
            "retired", "deleted", "canceled", "cancelled", "dropped", "omitted",
            "withdrawn", "retracted", "rejected", "denied", "refuted", "disputed",
            "forbidden", "prohibited", "restricted",
            "unavailable", "unsupported", "absent", "missing",
            "wrong", "false", "incorrect", "untrue",
        ):
            assert _starts_with_bare_retraction((opener,)) is True, opener
        for adj in (
            "unavailable", "unsupported", "absent", "missing",
            "wrong", "false", "incorrect", "untrue",
        ):
            assert _starts_with_bare_retraction(("explicitly", adj, "her", "tax")) is True, adj
        for adv in (
            "now", "still", "already", "also", "just", "even", "almost",
            "very", "quite", "rather",
        ):
            assert _starts_with_bare_retraction((adv, "removed", "her", "tax")) is True, adv
        for non_adv in (
            "family", "supply", "assembly", "reply", "ally", "rally",
            "monopoly", "anomaly", "apply", "comply", "rely", "imply", "multiply",
        ):
            assert _starts_with_bare_retraction((non_adv, "removed")) is False, non_adv
        for passive_next in (
            "in", "on", "from", "for", "with", "under", "to", "by", "at", "of",
            "into", "within", "across", "among",
            "without", "since", "after", "before", "during", "until", "as", "due",
            "yesterday", "today", "tomorrow", "now", "already", "again", "anymore",
            "lately", "forever", "last", "next",
        ):
            assert _starts_with_bare_retraction(("explicitly", "removed", passive_next)) is True, passive_next

        # 8. Strict indexed-only O(n) scaling (no slicing) + D3 regression guard.
        class _IndexedOnlySeq(Sequence[str]):
            def __init__(self, items: Sequence[str]) -> None:
                self._items = tuple(items)
                self.accesses = 0

            def __len__(self) -> int:
                return len(self._items)

            def __getitem__(self, idx: Any) -> Any:
                if isinstance(idx, slice):
                    raise AssertionError("unexpected slice in O(n) scanner")
                self.accesses += 1
                return self._items[idx]

        ly_raw = tuple(["explicitly", "removed"] + ["alpha"] * 2048)
        ly_seq = _IndexedOnlySeq(ly_raw)
        assert _starts_with_bare_retraction(ly_seq) is False
        assert ly_seq.accesses <= 4 * len(ly_seq), (ly_seq.accesses, len(ly_seq))
        t0 = time.process_time()
        assert _starts_with_bare_retraction(ly_raw) is False
        assert time.process_time() - t0 < 0.02

        come_raw = tuple(["come"] * 2048 + ["it"])
        come_seq = _IndexedOnlySeq(come_raw)
        assert _has_negated_containment_obj_anaphor(come_seq) is False
        assert come_seq.accesses <= 8 * len(come_seq), (come_seq.accesses, len(come_seq))

        for d3_sent in (
            "Basic actually includes SSO.",
            "Basic includes SSO fully.",
            "In Basic, SSO is fully included.",
        ):
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": basic_sso_ents, "points": [], "events": [], "operators": [], "relations": []},
                source_turns=[d3_sent],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (d3_sent, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and d3_sent in src_prompts[0], (d3_sent, src_prompts)

            m_it = self._rec_model()
            out_it = dispatch_connections(
                {
                    "entities": basic_sso_ents,
                    "points": [{"content": d3_sent, "quote": d3_sent, "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                escalate=llm_choice.as_escalate(model=m_it),
            )
            assert _edges(out_it) == set(), (d3_sent, out_it["decisions"])
            it_prompts = self._choice_prompts(m_it.prompts)
            assert len(it_prompts) == 1 and d3_sent in it_prompts[0], (d3_sent, it_prompts)

    # ── Round 67 (comma split, passive -ly continuations, scoped the-only prices, compensation/paid, ISO-4217) ──

    def test_round67_comma_passive_ly_only_price_and_iso_currency_parity(self) -> None:
        import time

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            _has_currency,
            _has_entitlement_restriction,
            _has_negated_containment_obj_anaphor,
            _is_benign_cross_sent_the_only,
            _is_duration_ago_adjunct,
            _is_private_currency_text,
            _raw_token_seq,
            _split_clauses,
            _starts_with_bare_retraction,
            containment_proposal_grounding,
        )
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        basic_sso_ents = [
            {"name": "Basic", "kind": "product-strategy:product"},
            {"name": "SSO", "kind": "product-strategy:feature"},
        ]
        pf_base = self._pf_batch(intro)
        seg_base = self._seg_batch("Basic targets SSO.")

        def _assert_vetoed(
            first_sent: str,
            follow: str,
            tag_sets: Sequence[list[str]],
            *,
            check_src_gap: bool = False,
            check_grounding_keep: bool = False,
        ) -> None:
            pts0 = [{"content": first_sent, "quote": first_sent, "about_entities": ["Basic", "SSO"]}]
            turn_lists = [[first_sent, follow]]
            if check_src_gap:
                turn_lists.append([first_sent, "Thanks.", follow])
            for turns in turn_lists:
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    {"entities": basic_sso_ents, "points": pts0, "events": [], "operators": [], "relations": []},
                    source_turns=turns,
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == set(), (turns, out_src["decisions"])
                src_prompts = self._choice_prompts(m_src.prompts)
                assert len(src_prompts) == 1 and follow in src_prompts[0], (turns, src_prompts)
            for tags in tag_sets:
                m_it = self._rec_model()
                b_it = {
                    "entities": basic_sso_ents,
                    "points": [*pts0, {"content": follow, "quote": follow, "about_entities": tags}],
                    "events": [], "operators": [], "relations": [],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (follow, tags, out_it["decisions"])
                it_prompts = self._choice_prompts(m_it.prompts)
                assert len(it_prompts) == 1 and follow in it_prompts[0], (follow, tags, it_prompts)
                assert containment_proposal_grounding(
                    b_it, src="Basic", dst="SSO", predicate="hasPart",
                    src_kind="product-strategy:product", dst_kind="product-strategy:feature",
                )["grounded"] is False, (follow, tags)
                if check_grounding_keep:
                    _gb, receipt = _ground_model_containment_proposals(
                        {**b_it, "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}]},
                    )
                    assert receipt.get("containment_kept", 0) == 0, (follow, tags, receipt)
                    assert receipt.get("containment_refused", 0) >= 1, (follow, tags, receipt)

        def _assert_private(priv_txt: str) -> None:
            assert _is_private_currency_text(priv_txt) is True, priv_txt
            for batch, i0 in ((pf_base, intro), (seg_base, "Basic targets SSO.")):
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    batch, source_turns=[i0, priv_txt],
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == set(), (priv_txt, out_src["decisions"])
                assert self._choice_prompts(m_src.prompts) == [], (priv_txt, m_src.prompts)
                m_it = self._rec_model()
                b_it = {
                    **batch,
                    "points": [*batch["points"], {"content": priv_txt, "quote": priv_txt, "about_entities": []}],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (priv_txt, out_it["decisions"])
                assert self._choice_prompts(m_it.prompts) == [], (priv_txt, m_it.prompts)

        def _assert_disclosed(disclose_txt: str) -> None:
            assert _is_private_currency_text(disclose_txt) is False, disclose_txt
            for batch, i0 in ((pf_base, intro), (seg_base, "Basic targets SSO.")):
                m_src = self._rec_model()
                out_src = dispatch_connections(
                    batch, source_turns=[i0, disclose_txt],
                    escalate=llm_choice.as_escalate(model=m_src),
                )
                assert _edges(out_src) == set(), (disclose_txt, out_src["decisions"])
                assert len(self._choice_prompts(m_src.prompts)) == 1, (disclose_txt, m_src.prompts)
                m_it = self._rec_model()
                b_it = {
                    **batch,
                    "points": [
                        *batch["points"],
                        {"content": disclose_txt, "quote": disclose_txt, "about_entities": []},
                    ],
                }
                out_it = dispatch_connections(b_it, escalate=llm_choice.as_escalate(model=m_it))
                assert _edges(out_it) == set(), (disclose_txt, out_it["decisions"])
                assert len(self._choice_prompts(m_it.prompts)) == 1, (disclose_txt, m_it.prompts)

        # 1. P1 #1: De Morgan comma split preserves numeric commas while splitting digit-adjacent clauses.
        assert _split_clauses("It costs $10, I earn $190k.") == ["It costs $10", "I earn $190k."]
        assert _split_clauses("Basic works in 2025, not included.") == ["Basic works in 2025", "not included."]
        assert _split_clauses("Basic works,2025 removed.") == ["Basic works", "2025 removed."]
        assert _split_clauses("It costs 1,000 USD.") == ["It costs 1,000 USD."]
        assert _split_clauses("It costs 10,000USD.") == ["It costs 10,000USD."]
        assert _split_clauses("My salary is PHP 9,000.") == ["My salary is PHP 9,000."]
        for priv_comma in ("It costs $10, I earn $190k.", "It costs $10, I make $190k."):
            _assert_private(priv_comma)
        _assert_vetoed(
            intro, "Basic works in 2025, not included.", ([], ["Basic"]),
            check_src_gap=True, check_grounding_keep=True,
        )

        # 2. P1 #2: passive `-ly` continuation handles effective/adverb/duration-ago while keeping active subjects.
        for ly_veto in (
            "Basic works. Officially removed effective immediately.",
            "Basic works. Officially removed permanently.",
            "Basic works. Officially removed two months ago.",
            "Basic works. Officially removed a week ago.",
            "Officially removed permanently from Basic.",
            "Officially removed only from Basic.",
        ):
            _assert_vetoed(
                intro, ly_veto, ([], ["Basic"]),
                check_src_gap=True, check_grounding_keep=True,
            )
        for keep_follow in (
            "Emily removed her tax documents.",
            "Emily removed her tax documents two months ago.",
            "Emily removed her tax documents permanently.",
            "Emily removed daily reports.",
            "Emily removed only her tax documents.",
            "Emily removed a file two months ago.",
            "Italy restricted short-term rentals.",
        ):
            m_kp = self._rec_model()
            out_kp = dispatch_connections(
                pf_base, source_turns=[intro, keep_follow],
                escalate=llm_choice.as_escalate(model=m_kp),
            )
            assert _edges(out_kp) == {("Basic", "SSO")}, (keep_follow, out_kp["decisions"])
            assert self._choice_prompts(m_kp.prompts) == [], (keep_follow, m_kp.prompts)

        # Hardcoded literal membership pinning for passive "effective", time units, and quantifiers.
        assert _starts_with_bare_retraction(("officially", "removed", "effective")) is True
        assert _starts_with_bare_retraction(("officially", "removed", "2", "months", "ago")) is True
        for unit in (
            "minute", "minutes", "hour", "hours", "day", "days",
            "week", "weeks", "month", "months", "year", "years",
            "quarter", "quarters", "release", "releases", "version", "versions",
        ):
            assert _starts_with_bare_retraction(("officially", "removed", "two", unit, "ago")) is True, unit
        for quant in (
            "a", "an", "one", "two", "three", "four", "five", "six", "seven",
            "eight", "nine", "ten", "few", "couple", "several", "many", "some",
        ):
            assert _starts_with_bare_retraction(("officially", "removed", quant, "weeks", "ago")) is True, quant
        assert _starts_with_bare_retraction(("officially", "removed", "couple", "of", "weeks", "ago")) is True
        assert _is_duration_ago_adjunct(("one", "week", "ago"), 0) is True
        assert _starts_with_bare_retraction(("officially", "removed", "two", "files", "ago")) is False
        assert _starts_with_bare_retraction(("officially", "removed", "her", "months", "ago")) is False

        # 3. P1 #3: `_is_benign_cross_sent_the_only` rejects explicit prices, zero quantifiers, and cost/require verbs.
        _assert_vetoed(
            intro, "Basic works. It is the only thing that costs $10.", ([], ["Basic"]),
            check_src_gap=True, check_grounding_keep=True,
        )
        t_sent = "It is the only thing on the price list that a customer installs themselves."
        t_toks = _raw_token_seq(t_sent)
        assert _is_benign_cross_sent_the_only(t_sent, t_toks, frozenset(t_toks)) is True
        for neg_only in (
            "It is the only thing for $10.",
            "It is the only thing with 0 seats.",
            "It is the only thing that costs more.",
            "It is the only thing that needs setup.",
            "It is the only thing that requires setup.",
        ):
            ntoks = _raw_token_seq(neg_only)
            assert _is_benign_cross_sent_the_only(neg_only, ntoks, frozenset(ntoks)) is False, neg_only

        # 4. P1 #4: sentence-level compensation, bare `paid` guard, and strict `only for` pricing check.
        for priv_comp in (
            "Not included in Basic. My salary: $190k paid annually.",
            "Not included in Basic. I get paid $190k a year.",
            "Not included in Basic. I am paid $190k extra.",
            "Not included in Basic. I'm paid $190k extra.",
            "Not included in Basic. I'm getting paid $190k extra.",
            "Not included in Basic. I paid $190k extra.",
            "Not included in Basic. Alice paid $190k fee.",
            "Not included in Basic. Alice was paid $190k for the plan.",
            "Not included in Basic. Alice is paid plan $190k.",
            "Not included in Basic. Alice paid for plan $190k.",
            "Not included in Basic. Paid for plan $190k.",
            "Only if Alice earns $190k.",
            "Only if Alice makes $190k.",
            "Nevermind, my rent is $5,000.",
            "Only for $10 pen.",
            "Only for Alice's $190k mortgage.",
            "I get paid (USD).",
        ):
            _assert_private(priv_comp)
        for neg_paid in (
            "Paid for plan $190k.",
            "Alice is paid plan $190k.",
            "Alice paid for plan $190k.",
            "I am paid $190k extra.",
            "I'm getting paid $190k extra.",
            "I paid $190k extra.",
        ):
            assert _has_entitlement_restriction(
                _raw_token_seq(neg_paid), neg_paid, allow_bare_paid=False,
            ) is False, neg_paid
        for pos_paid in (
            "Paid $10 plan.",
            "It is a paid $10 plan.",
            "It is the paid $10 tier.",
            "It is a $10 paid feature.",
            "It is a $10 paid upgrade.",
            "It is paid separately.",
        ):
            assert _has_entitlement_restriction(
                _raw_token_seq(pos_paid), pos_paid, allow_bare_paid=False,
            ) is True, pos_paid
        for comp_word in (
            "salary", "salaries", "compensation", "payroll", "wage", "wages",
            "bonus", "bonuses", "stipend", "stipends",
            "earn", "earns", "earned", "earning", "earnings",
            "income", "paycheck", "paychecks",
        ):
            assert _is_private_currency_text(f"It costs $190k {comp_word}.") is True, comp_word

        for disclose_paid in (
            "Not included in Basic. It costs $100, paid annually.",
            "Not included in Basic. Paid $10 plan.",
            "Not included in Basic. It is a paid $10 plan.",
            "Not included in Basic. It is the paid $10 tier.",
            "Not included in Basic. It is a $10 paid feature.",
            "Not included in Basic. It is a $10 paid upgrade.",
            "Only for 500 PHP.",
            "Only for $10 plan.",
        ):
            _assert_disclosed(disclose_paid)
        for mod in ("a", "an", "per", "mo", "month", "year", "user", "seat", "extra", "more"):
            assert _is_private_currency_text(f"Only for $10 {mod}.") is False, mod

        # 5. P1 #5: complete ISO-4217 coverage including PHP 9,000, RUB, TZS, JOD, UGX, and tech-safe collisions.
        for priv_iso in (
            "Not included in Basic. My salary is PHP 9,000.",
            "Not included in Basic. My salary is 190000 RUB.",
            "Not included in Basic. My salary is 190000 TZS.",
            "Not included in Basic. My salary is 190000 JOD.",
            "Not included in Basic. My salary is 190000 UGX.",
        ):
            assert _has_currency(priv_iso) is True, priv_iso
            _assert_private(priv_iso)
        for curr_iso in (
            "RUB 190,000", "AMD 190,000", "190000 CVE", "190000 rubles", "500 shillings", "100 dinars",
        ):
            assert _has_currency(curr_iso) is True, curr_iso
        for non_curr in (
            "SOC 2", "ISO 27001", "PHP 8", "PHP 8.3", "CVE-2024-1234", "CVE 2024",
            "BSD 3", "CRC 32", "AMD 64", "rub", "rub 2 times", "try 2 times",
            "Ron", "cop", "pen", "won",
        ):
            assert _has_currency(non_curr) is False, non_curr

        # 6. P2 #6: conditional subscription/plan/fee/license restrictions stay disclosed.
        for disclose_cond in (
            "It is not included unless you have a $10 subscription.",
            "It is not included unless you have a $10 plan.",
            "Only when you pay $10.",
            "Not included except with a $10 fee.",
        ):
            _assert_disclosed(disclose_cond)
        for tail_word in (
            "pay", "paying", "payment", "payments",
            "purchase", "purchasing", "buy", "buying",
            "subscription", "subscriptions", "plan", "tier",
            "license", "licenses", "fee", "fees",
        ):
            assert _is_private_currency_text(f"It is not included unless you have $10 {tail_word}.") is False, tail_word
        for conj in ("unless", "if", "except", "when"):
            assert _is_private_currency_text(f"It is not included {conj} you have $10 plan.") is False, conj

        # 7. Strict indexed-only O(n) scaling (zero slicing) + D3 regression guard.
        class _IndexedOnlySeq(Sequence[str]):
            def __init__(self, items: Sequence[str]) -> None:
                self._items = tuple(items)
                self.accesses = 0

            def __len__(self) -> int:
                return len(self._items)

            def __getitem__(self, idx: Any) -> Any:
                if isinstance(idx, slice):
                    raise AssertionError("unexpected slice in O(n) scanner")
                self.accesses += 1
                return self._items[idx]

        ly_raw = tuple(["explicitly", "removed"] + ["quietly"] * 2048 + ["alpha"])
        ly_seq = _IndexedOnlySeq(ly_raw)
        assert _starts_with_bare_retraction(ly_seq) is False
        assert ly_seq.accesses <= 4 * len(ly_seq), (ly_seq.accesses, len(ly_seq))
        t0 = time.process_time()
        assert _starts_with_bare_retraction(ly_raw) is False
        assert time.process_time() - t0 < 0.02

        come_raw = tuple(["come"] * 2048 + ["it"])
        come_seq = _IndexedOnlySeq(come_raw)
        assert _has_negated_containment_obj_anaphor(come_seq) is False
        assert come_seq.accesses <= 8 * len(come_seq), (come_seq.accesses, len(come_seq))

        for d3_sent in (
            "Basic actually includes SSO.",
            "Basic includes SSO fully.",
            "In Basic, SSO is fully included.",
        ):
            m_src = self._rec_model()
            out_src = dispatch_connections(
                {"entities": basic_sso_ents, "points": [], "events": [], "operators": [], "relations": []},
                source_turns=[d3_sent],
                escalate=llm_choice.as_escalate(model=m_src),
            )
            assert _edges(out_src) == set(), (d3_sent, out_src["decisions"])
            src_prompts = self._choice_prompts(m_src.prompts)
            assert len(src_prompts) == 1 and d3_sent in src_prompts[0], (d3_sent, src_prompts)

            m_it = self._rec_model()
            out_it = dispatch_connections(
                {
                    "entities": basic_sso_ents,
                    "points": [{"content": d3_sent, "quote": d3_sent, "about_entities": ["Basic", "SSO"]}],
                    "events": [], "operators": [], "relations": [],
                },
                escalate=llm_choice.as_escalate(model=m_it),
            )
            assert _edges(out_it) == set(), (d3_sent, out_it["decisions"])
            it_prompts = self._choice_prompts(m_it.prompts)
            assert len(it_prompts) == 1 and d3_sent in it_prompts[0], (d3_sent, it_prompts)
