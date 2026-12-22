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
                 if d["family"] == "part_of"}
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
        out = _dispatch_declared({"entities": entities, "points": [],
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
        assert _edges(out) == {("Alpha", "audit-log")}, out["relations"]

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
                 if d["family"] == "part_of"}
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



class TestProductFeatureEvidence:
    """Exercise the resulting links, including the shared-item and reuse arms."""

    @staticmethod
    def batch(products, feature, claims):
        return {
            "entities": [{"name": p, "kind": "product-strategy:product"}
                         for p in products] + [
                {"name": feature, "kind": "product-strategy:feature"}],
            "points": [{"content": text, "quote": text, "pointKind": "statement",
                        "about_entities": [*names, feature]}
                       for text, names in claims],
            "events": [], "relations": [], "operators": [],
        }

    @pytest.mark.parametrize("product,feature", [
        ("Lumen", "Calendar"), ("Starter", "templates")])
    @pytest.mark.parametrize("shared", [False, True])
    @pytest.mark.parametrize("wording,expected", [
        ("{} includes {}.", True),
        ("{} does not include {}.", False),
        ("{1} are included in {0}.", True),
        ("{1} are not included in {0}.", False),
        ("{} and {} were mentioned.", False),
        ("Does {} include {}?", False),
    ])
    def test_mentions_do_not_change_the_answer(
            self, product, feature, shared, wording, expected):
        text = wording.format(product, feature)
        if feature == "Calendar":
            text = text.replace("Calendar are", "Calendar is")
        batch = self.batch([product], feature, [(text, [product] if shared else [])])
        result = dispatch_connections(batch)
        assert _edges(result) == ({(product, feature)} if expected else set())

    @pytest.mark.parametrize("text,parents", [
        ("Both Alpha and Beta do not include Calendar.", set()),
        ("Both Alpha and Beta exclude Calendar.", set()),
        ("Both Alpha and Beta use the same Calendar.", {"Alpha", "Beta"}),
        ("Alpha includes Calendar, unlike Beta.", {"Alpha"}),
        ("Alpha includes search but not Calendar. Beta excludes Calendar.", set()),
        ("Alpha includes every feature except Calendar.", set()),
        ("Alpha includes search without Calendar.", set()),
        ("Alpha might ship Calendar. Beta does not ship Calendar.", set()),
        ("Beta ships Calendar.", {"Beta"}),
        ("Both Alpha and Beta include Calendar.", {"Alpha", "Beta"}),
        ("Alpha includes search, Calendar costs extra.", set()),
        ("Alpha includes search and charges extra for Calendar.", set()),
        ("Alpha includes an alternative to Calendar.", set()),
        ("Alpha ships Calendar separately.", set()),
        ("Alpha excludes Calendar, but Beta includes Calendar.", {"Beta"}),
        ("Alpha does not include Calendar, but Beta does.", {"Beta"}),
        ("Alpha and Beta were compared. Both lack Calendar.", set()),
    ])
    def test_only_affirmed_products_bind_without_a_choice(self, text, parents):
        products = ["Alpha", "Beta"]
        batch = self.batch(products, "Calendar", [(text, products)])
        decider = StubDecider({("part_of:Calendar", "any"): ["Alpha"]})
        result = dispatch_connections(batch, decider=decider)
        assert _edges(result) == {(p, "Calendar") for p in parents}
        assert not decider.calls

    @pytest.mark.parametrize("text,expected", [
        ("Starter includes templates.", True),
        ("Starter includes search and templates.", True),
        ("Starter includes search, templates cost extra.", False),
        ("Starter includes search, templates are excluded.", False),
        ("Starter includes search and charges extra for templates.", False),
        ("Starter includes an alternative to templates.", False),
        ("Starter includes a replacement for templates.", False),
        ("Starter includes search, templates sold separately.", False),
        ("Starter includes search, templates are extra.", False),
        ("Starter includes search, templates are not extra.", True),
        ("Starter includes search, templates are cost effective.", True),
        ("Starter includes search, templates are free of charge.", True),
        ("Starter includes search, templates are free of any charge.", True),
        ("Starter includes search, templates are free of all fees.", True),
        ("Starter includes search, templates are free from charge.", True),
        ("Starter includes search, templates are free of fees.", True),
        ("Starter includes search, templates are free of charge but sold separately.", False),
        ("Starter includes search, templates are not free of charge.", False),
        ("Starter includes search, templates are free of bugs but cost extra.", False),
        ("Starter includes search, templates are available while supplies last.", False),
        ("Starter includes search, templates are available while a subscription is active.", False),
        ("Starter includes search, templates are available only in Starter.", True),
        ("Starter includes search, templates are available only in Starter at no extra cost.", True),
        ("Starter includes search, templates are available only in Starter but backups cost extra.", True),
        ("Starter includes search, templates are available only in Starter Plus.", False),
        # A plan list permits each full name in it.
        ("Starter includes search, templates are available only in Starter or Enterprise.", True),
        ("Starter includes search, templates are available only in Enterprise or Starter.", True),
        ("Starter includes search, templates are available only in Starter and Enterprise.", True),
        ("Starter includes search, templates are available only in Starter Plus or Enterprise.", False),
        ("Starter includes search, templates are available but not free of charge.", False),
        ("Starter includes search, templates are available while backups are included.", True),
        ("Starter includes search, templates are only available in the Starter plan.", True),
        ("Starter includes search, templates are available only in Enterprise.", False),
        ("Starter includes search, templates are available in Enterprise only.", False),
        ("Starter includes search, templates are available but no longer included.", False),
        ("Starter includes search, templates are available, though the fee is separate.", False),
        ("Starter includes search, templates are available while backups are extra.", True),
        ("Starter includes search, templates are available though the fee is separate.", False),
        ("Starter includes search, templates are not extra but available separately.", False),
        ("Starter includes search, templates are not extra but only available on paid plans.", False),
        ("Starter includes search, templates are available at no extra cost "
         "but only in the Enterprise plan.", False),
        ("Starter includes search, templates are available at no extra cost "
         "only in the Enterprise plan.", False),
        ("Starter includes search, templates are available at no extra cost only for teams.", False),
        ("Starter includes search, templates are available at no extra cost "
         "but require an upgrade.", False),
        ("Starter includes search, templates are not only free but available offline.", True),
        ("Starter includes search, templates are available for a fee.", False),
        ("Starter includes search, templates are not free.", False),
        ("Starter includes search, templates are not only extra but also limited.", False),
        ("Starter includes search, templates are also extra.", False),
        ("Starter includes search, templates are not included.", False),
        ("Starter includes search, templates are available separately.", False),
        ("Starter includes search, templates are available without extra cost.", True),
        ("Starter includes search, templates are available at no extra charge.", True),
        ("Starter includes search, templates are available without additional fees.", True),
        ("Starter includes search, templates are available for an additional fee.", False),
        ("Starter includes search, templates are available at extra cost.", False),
        ("Starter includes search, templates are not available without extra cost.", False),
        ("Starter includes search, templates are available at no extra cost only if upgraded.", False),
        ("Starter includes search, templates are available without extra cost but sold separately.", False),
        ("Starter includes search, templates are separate.", False),
        ("Starter includes search, templates are unavailable.", False),
        ("Starter includes templates at extra cost.", False),
        ("Starter includes templates for a fee.", False),
        ("Starter includes templates at no extra cost.", True),
        ("Starter includes templates but only in Enterprise.", False),
        ("Starter includes templates, backups cost extra.", True),
        ("Starter includes search, templates available separately.", False),
        ("Starter includes search, templates available only in Enterprise.", False),
        ("Starter includes search but not templates.", False),
        ("Starter does not include templates.", False),
    ])
    def test_model_and_dispatch_agree_on_pricing(self, text, expected):
        batch = self.batch(["Starter"], "templates", [(text, ["Starter"])])
        proposal = containment_proposal_grounding(
            batch, src="Starter", dst="templates", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature")
        assert proposal["applicable"]
        assert proposal["grounded"] is expected
        assert _edges(dispatch_connections(batch)) == (
            {("Starter", "templates")} if expected else set())

    def test_shared_use_does_not_spread_to_a_different_feature(self):
        products = ["Alpha", "Beta"]
        text = "Both Alpha and Beta use the same audit-log module. Alpha includes Calendar."
        batch = self.batch(products, "Calendar", [(text, products)])
        batch["entities"].append({"name": "audit-log", "kind": "product-strategy:feature"})
        batch["points"][0]["about_entities"].append("audit-log")
        assert _edges(dispatch_connections(batch)) == {
            ("Alpha", "audit-log"), ("Beta", "audit-log"), ("Alpha", "Calendar")}

    @pytest.mark.parametrize("tagged", [True, False])
    @pytest.mark.parametrize("text,parents", [
        ("Both Alpha and Beta share the Calendar.", {"Alpha", "Beta"}),
        ("Alpha and Beta share Calendar.", {"Alpha", "Beta"}),
        ("Both Alpha and Beta use the same Calendar.", {"Alpha", "Beta"}),
        ("Both Alpha and Beta include Calendar only in Enterprise.", set()),
        ("Both Alpha and Beta use the same Calendar only in Enterprise.", set()),
        ("Both Alpha and Beta share Calendar for an extra fee.", set()),
        ("Both Alpha and Beta use the same Calendar only in Alpha.", {"Alpha"}),
        ("Both Alpha and Beta might share Calendar.", set()),
        ("Alpha and Beta do not share Calendar.", set()),
        ("Both Alpha and Beta use the same Calendar at no extra cost.", {"Alpha", "Beta"}),
    ])
    def test_joint_claim_checks_each_plan(self, text, parents, tagged):
        products = ["Alpha", "Beta"]
        batch = self.batch(products, "Calendar", [(text, products if tagged else [])])
        decider = StubDecider({("part_of:Calendar", "any"): ["Alpha"]})
        result = dispatch_connections(batch, decider=decider)
        assert _edges(result) == {(p, "Calendar") for p in parents}
        assert not decider.calls
        for product in products:
            proposal = containment_proposal_grounding(
                batch, src=product, dst="Calendar", predicate="hasPart",
                src_kind="product-strategy:product", dst_kind="product-strategy:feature")
            assert proposal["applicable"]
            assert proposal["grounded"] is (product in parents)

    @pytest.mark.parametrize("product", ["Alpha", "Beta"])
    def test_sole_candidate_named_sharing_still_binds(self, product):
        batch = self.batch([product], "Calendar", [
            ("Both Alpha and Beta use the same Calendar.", [product])])
        assert _edges(dispatch_connections(batch)) == {(product, "Calendar")}
        proposal = containment_proposal_grounding(
            batch, src=product, dst="Calendar", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature")
        assert proposal["grounded"]

    def test_independent_statements_are_not_shared(self):
        batch = self.batch(["Alpha", "Beta"], "Calendar", [
            ("Alpha includes Calendar.", ["Alpha"]),
            ("Beta includes Calendar.", ["Beta"]),
        ])
        result = dispatch_connections(batch)
        assert _edges(result) == {("Alpha", "Calendar"), ("Beta", "Calendar")}
        decisions = [d for d in result["decisions"] if d["dst"] == "Calendar"]
        assert sorted(d["src"] for d in decisions) == ["Alpha", "Beta"]
        for decision in decisions:
            assert decision["band"] == "band"
            assert "shared between containers" not in decision["evidence"]

    @pytest.mark.parametrize("tagged", [True, False])
    @pytest.mark.parametrize("tail,expected", [
        ("cost extra", False), ("not included", False),
        ("included at no extra charge", True), ("included for a fee", False),
    ])
    def test_product_tag_does_not_override_qualification(self, tagged, tail, expected):
        text = f"Starter includes search, templates {tail}."
        batch = self.batch(["Starter"], "templates", [(text, ["Starter"] if tagged else [])])
        proposal = containment_proposal_grounding(
            batch, src="Starter", dst="templates", predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature")
        assert proposal["applicable"]
        assert proposal["grounded"] is expected
        decider = StubDecider({("part_of:templates", "any"): ["Starter"]})
        result = dispatch_connections(batch, decider=decider)
        assert _edges(result) == ({("Starter", "templates")} if expected else set())
        assert not decider.calls

    @pytest.mark.parametrize("all_named", [True, False])
    def test_comparison_does_not_credit_the_most_mentioned_plan(self, all_named):
        products = ["Basic", "Pro", "Pro Plus"]
        batch = self.batch(products, "templates", [
            ("Basic does not include templates.", ["Basic"]),
            ("Pro Plus includes everything in Basic plus more projects, "
             "twice the storage, additional boards, and templates.",
             products if all_named else ["Basic"]),
        ])
        assert _edges(dispatch_connections(batch)) == {("Pro Plus", "templates")}

        for name in products:
            proposal = containment_proposal_grounding(
                batch, src=name, dst="templates", predicate="hasPart",
                src_kind="product-strategy:product", dst_kind="product-strategy:feature")
            assert proposal["grounded"] is (name == "Pro Plus"), proposal

    @pytest.mark.parametrize("feature,text,expected", [
        ("Alpha's login", "Alpha's login is not included.", False),
        ("Alpha's login", "Alpha's login is also not included.", False),
        ("Alpha's login", "Alpha's login is excluded.", False),
        ("Alpha's login", "Alpha's login is passwordless.", True),
        ("Alpha's login", "Alpha's login is not only passwordless but fast.", True),
        ("Alpha's login", "Alpha's login is not only passwordless but also extra.", False),
        ("Alpha's login", "Alpha's login is passwordless, while backups are extra.", True),
        ("Alpha's login", "Alpha's login is passwordless, not slow.", True),
        ("Alpha's login", "Alpha's login is passwordless, not slow, but backups are included.", True),
        ("Alpha's login", "Alpha's login is passwordless and is not slow.", True),
        ("Alpha's login", "Alpha's login is passwordless, but backups are extra.", True),
        ("Alpha's login", "Alpha's login is passwordless, though backups are extra.", True),
        ("Alpha's login", "Alpha's login is passwordless, while backups cost extra.", True),
        ("Alpha's login", "Alpha's login is passwordless, though not included.", False),
        ("Alpha's login", "Alpha's login is passwordless, though it costs extra.", False),
        ("Alpha's login", "Alpha's login is passwordless, though the cost is extra.", False),
        ("Alpha's login", "Alpha's login is passwordless, though its fee is separate.", False),
        ("Alpha's login", "Alpha's login is passwordless, though the backups cost extra.", True),
        ("Alpha's login", "Alpha's login is passwordless, though backups are sold separately.", True),
        ("Alpha's login", "Alpha's login is passwordless but no longer included.", False),
        ("Alpha's login", "Alpha's login is passwordless, though login costs extra.", False),
        ("Alpha's login", "Alpha's login is passwordless while supplies last.", False),
        ("Alpha's login", "Alpha's login is free of any charge.", True),
        ("Alpha's login", "Alpha's login is passwordless, although sold separately.", False),
        ("Alpha's login", "Alpha's login is passwordless, not included.", False),
        ("Alpha's login", "Alpha's login is passwordless but not included.", False),
        ("Alpha's login", "Alpha's login is passwordless and is not included.", False),
        ("Alpha's login", "Alpha's login is passwordless but costs extra.", False),
        # A denial scoped to a DIFFERENT possessor does not erase this login.
        ("Alpha's login", "Alpha's login is passwordless, but Beta's login is not included.", True),
        ("Alpha's login", "Alpha's login is passwordless, but Beta's login costs extra.", True),
        # A same-possessor denial still denies.
        ("Alpha's login", "Alpha's login is passwordless, but Alpha's login costs extra.", False),
        ("Calendar", "Alpha's features include Calendar.", True),
        ("Calendar", "Alpha's competitors include Calendar.", False),
        ("Calendar", "Alpha ships Calendar.", True),
        # The ships/rotation cues carry the same price/plan qualification as
        # ordinary inclusion.
        ("Calendar", "Alpha ships Calendar at an extra cost.", False),
        ("Calendar", "Alpha ships Calendar only in Enterprise.", False),
        ("audit-log", "Alpha rotates its audit-log credentials.", True),
        ("audit-log", "Alpha rotates its audit-log credentials only in Enterprise.", False),
        ("audit-log", "Alpha has not rotated its audit-log credentials.", False),
    ])
    def test_scoped_feature_evidence(self, feature, text, expected):
        batch = self.batch(["Alpha"], feature, [(text, ["Alpha"])])
        assert _edges(dispatch_connections(batch)) == (
            {("Alpha", feature)} if expected else set())

        proposal = containment_proposal_grounding(
            batch, src="Alpha", dst=feature, predicate="hasPart",
            src_kind="product-strategy:product", dst_kind="product-strategy:feature")
        assert proposal["grounded"] is expected

    @pytest.mark.parametrize("text,expected", [
        ("Calendar is part of Pro Plus.", {"Pro Plus"}),
        ("Calendar is part of Pro Plus's roadmap.", set()),
        ("Calendar is part of Pro's roadmap.", set()),
        ("Calendar is part of Pro Plus's features.", {"Pro Plus"}),
        ("Pro Plus's competitors include Calendar.", set()),
        ("Pro Plus's features include Calendar.", {"Pro Plus"}),
        ("Pro Plus includes Calendar.", {"Pro Plus"}),
        ("Pro includes Calendar, but Pro Plus includes search, "
         "Calendar is available though the fee is separate.", {"Pro"}),
        ("Pro Plus includes search, Calendar is only available in Pro Plus.", {"Pro Plus"}),
        ("Pro includes search, Calendar is only available in Pro Plus, "
         "and Pro Plus includes Calendar.", {"Pro Plus"}),
        ("Plus includes Calendar.", {"Plus"}),
        ("Both Plus and Pro Plus include Calendar.", {"Plus", "Pro Plus"}),
        ("Both Pro and Pro Plus use the same Calendar.", {"Pro", "Pro Plus"}),
        ("Both Pro and Pro Plus use the same Calendar only in Enterprise.", set()),
        ("Both Pro and Pro Plus exclude Calendar.", set()),
    ])
    def test_source_proposals_and_dispatch_match_whole_product_names(self, text, expected):
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        products = ["Pro", "Plus", "Pro Plus"]
        batch = self.batch(products, "Calendar", [(text, products)])
        assert _edges(dispatch_connections(batch)) == {(p, "Calendar") for p in expected}
        batch["relations"] = [{"src": p, "dst": "Calendar", "predicate": "hasPart"}
                              for p in products]
        # Force grounding to use the actual source despite a contradictory draft.
        batch["points"][0]["content"] = "Pro includes Calendar."
        kept, _ = _ground_model_containment_proposals(batch, edus=[{"text": text}])
        assert _edges(kept) == {(p, "Calendar") for p in expected}

    def test_only_unambiguous_indirect_reference_binds(self):
        text = "Lumen is our product. The capability inside it is Calendar."
        batch = self.batch(["Lumen"], "Calendar", [(text, ["Lumen"])])
        assert _edges(dispatch_connections(batch)) == {("Lumen", "Calendar")}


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

        # The contrast: an anchored, correctly-directed containment STATEMENT
        # still binds (the tier's own wording, "inside it", with 0 shared
        # items), in either stated direction.
        for part_text in (
            "The newest capability inside it is Quickstart.",
            "Quickstart is part of Harbor.",
            "Harbor contains Quickstart.",
            "Harbor contains Quickstart, not Acme.",
            "Harbor contained Quickstart.",
            "Quickstart is contained in Harbor.",
            "Quickstart is included in Harbor.",
            "Quickstart is comprised in Harbor.",
            "Harbor included Quickstart.",
            # Appositives / coordinated objects are NOT clause boundaries.
            "Harbor, the catalog product, contains Quickstart.",
            "Quickstart, a feature, is part of Harbor.",
            "Harbor contains search and Quickstart.",
            "Harbor contains search, export, and Quickstart.",
            "Harbor contains search and Quickstart for teams.",
            "Harbor contains search and Quickstart in all tiers.",
            "Harbor includes search and Quickstart for users.",
            "Harbor's offerings include Quickstart.",
            "Harbor's offering includes Quickstart.",
            "Harbor has Quickstart as a feature.",
            "Harbor's own features include Quickstart.",
            "Harbor's core capabilities include Quickstart.",
            "Harbor's key capabilities include Quickstart.",
            "Harbor catalog offering includes Quickstart.",
            "Harbor contains search, export, and Quickstart features designed for teams.",
            "Harbor includes search, export, and Quickstart onboarding features.",
            "Harbor contains search, export, and Quickstart features teams love.",
            "In Harbor, Quickstart is included.",
            "Within Harbor, Quickstart is included.",
            "In the Harbor product, Quickstart is included.",
            "In Harbor's catalog, Quickstart is included.",
            "In Harbor, Quickstart is also included.",
            "Harbor is a product, and it contains Quickstart.",
            # Coordinated predicates, attributive modifiers, abbreviations.
            "Harbor includes search and contains Quickstart.",
            "Harbor is a product and contains Quickstart.",
            "Harbor provides search and includes Quickstart.",
            "Harbor includes search and dedicated Quickstart workspaces.",
            "Harbor includes search and integrated Quickstart support.",
            "Harbor contains search and saved Quickstart views.",
            "Harbor v2.0 contains Quickstart.",
            "Harbor 2.0 contains Quickstart.",
            "Harbor Inc. contains Quickstart.",
            "Harbor, e.g. the flagship product, contains Quickstart.",
            "Quickstart, the newest capability, is inside Harbor.",
            "Unlike Acme, Harbor contains Quickstart.",
            "Harbor contains Quickstart, which lowers weight when unused.",
            "Harbor contains not only Quickstart but also export.",
            "Harbor — a product — contains Quickstart.",
            # Possessive container names and a same-clause possessive anaphor.
            "Harbor's features include Quickstart.",
            "Harbor's catalog includes Quickstart.",
            "Harbor's feature set contains Quickstart.",
            "Harbor ships Quickstart as part of its offering.",
            "Harbor contains capabilities including Quickstart.",
            "Once installed, Harbor contains Quickstart.",
            "When configured, Harbor contains Quickstart.",
            # Relative clauses whose antecedent IS the anchor stay in scope.
            "Harbor is a product that contains Quickstart.",
            "Harbor, which contains Quickstart, ships today.",
            "Harbor is the platform that includes Quickstart.",
            "Quickstart is a feature that belongs to Harbor.",
            "Acme includes Harbor, which contains Quickstart.",
        ):
            found = dispatch_connections(_batch(part_text))
            assert _edges(found) == {("Harbor", "Quickstart")}, (
                part_text, found["relations"])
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
        assert orientation["evidence"] == "declared-pair", orientation
        fallback, drops = plan_relation_edges(
            [{"src": "card", "dst": "Sprint 14", "predicate": "hasPart"}], idx)
        assert not drops
        assert [(e.src_id, e.dst_id) for e in fallback] == [("id-s", "id-c")]
        assert fallback[0].orientation["evidence"] == "declared-containment-reversed"
        assert reversed_edge[0].stated_predicate == "hasPart", reversed_edge[0]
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

        # Two UNDECLARED containment spellings over unconstrained kinds were
        # never unified by a declaration: the second verb is NAMED as a fold
        # (not silently dropped), whichever order the statements arrive in.
        undeclared_idx = {
            "Alpha": [("id-a", "custom:alpha")],
            "Beta": [("id-b", "custom:beta")],
        }
        for rels, second in (
            ([{"src": "Alpha", "dst": "Beta", "predicate": "contains"},
              {"src": "Alpha", "dst": "Beta", "predicate": "decomposesInto"}],
             "decomposesInto"),
            ([{"src": "Alpha", "dst": "Beta", "predicate": "decomposesInto"},
              {"src": "Alpha", "dst": "Beta", "predicate": "contains"}],
             "contains"),
        ):
            edges, drops = plan_relation_edges(rels, undeclared_idx)
            assert len(edges) == 1 and not drops, (rels, edges, drops)
            assert edges[0].folded == (second,), (rels, edges[0].folded)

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
        # predicate: the structural writer still lands the `hasPart` edge, so
        # an ungrounded proposal must be refused (and a grounded one kept).
        # The product → feature hasPart declaration orients the pair even
        # when a gloss skips the containment-specific fallback.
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
                _text("Harbor contains Quickstart."),
                src="Quickstart", dst="Harbor", predicate="hasPart",
                src_kind="product-strategy:feature",
                dst_kind="product-strategy:product", semantics=valid_sem)
            assert flipped["applicable"] is True, (valid_sem, flipped)
            assert flipped["grounded"] is True, (valid_sem, flipped)
            inverse = containment_proposal_grounding(
                _text("Quickstart contains Harbor."),
                src="Quickstart", dst="Harbor", predicate="hasPart",
                src_kind="product-strategy:feature",
                dst_kind="product-strategy:product", semantics=valid_sem)
            assert inverse["applicable"] is True, (valid_sem, inverse)
            assert inverse["grounded"] is False, (valid_sem, inverse)
            assert inverse["container"] == "Harbor", (
                valid_sem, inverse)
            assert inverse["part"] == "Quickstart", (valid_sem, inverse)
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
