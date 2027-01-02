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
        "missing". Unrestricted `, which` clauses fail closed offline and route
        to Stage-3 AI with the full relative clause visible."""
        if name == "T-cross-paragraph":
            out = dispatch_connections(_tier(name))
        else:
            offline = dispatch_connections(_tier(name))
            assert _edges(offline) == set(), (name, offline["relations"])
            part_of = [d for d in offline["decisions"] if d["family"] == "part_of"]
            assert part_of and {d["band"] for d in part_of} == {"held"}, (name, part_of)
            seen: list[str] = []

            def esc(iid: str, prompt: str, offered: Any, _seen: list[str] = seen) -> str:
                _seen.append(prompt)
                return "Tortoise" if "Tortoise" in offered else NONE

            out = dispatch_connections(_tier(name), escalate=esc)
            assert seen and ", which" in seen[0], (name, seen)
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
#: shape a token sequence can decide, and it is what the deterministic arm is
#: scoped to (``_localised_refutation``, which compares the cue-removed remainders
#: in order since ``#17918``).
#:
#: ⛔ ``NAND_BATCH`` above is NOT one: its two answers are two DIFFERENT
#: statements — after a one-sided negation cue is removed the remainders are still
#: different, so no token comparison can decide it (``answer_overlap`` is not the test:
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
            pair[0]["token_seq"], pair[1]["token_seq"],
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


    def test_long_statement_a_preserves_statement_b_through_the_seam(
            self) -> None:
        from tortoise import s2_decision_seam

        batch = self._batch()
        short_b = batch["points"][1]["content"]
        long_a = (
            "Enterprise pricing rises in Q3 because support costs doubled. "
            + "Additional operational detail about enterprise pricing support "
              "costs " * 15)
        assert len(long_a) > 800
        batch["points"][0]["content"] = long_a
        seen: list[dict] = []

        def transport(payload: dict) -> dict:
            seen.append(payload)
            qname = next(iter(payload["questions"]))
            return {"model": "jev-1.14.0",
                    "answers": {qname: {"type": "choice", "choice": "supports"}},
                    "usage": {"input_tokens": 10, "output_tokens": 0}}

        out = dispatch_connections(
            batch, decider=s2_decision_seam.dispatch_decider(
                transport=transport))
        assert [o["op_type"] for o in out["operators"]] == ["IMPL"]
        sent = seen[0]["state"][0]["text"]
        assert len(sent) <= s2_decision_seam.ITEM_MAX
        assert "B: " in sent and short_b in sent, (
            "a >800-char Statement A dropped Statement B on the IMPL leg")
        impl_decision = next(d for d in out["decisions"]
                             if d["family"] == "impl")
        assert impl_decision.get("truncated") is True

    def test_embedded_b_delimiter_in_a_reaches_the_judge_intact(self) -> None:
        from tortoise import s2_decision_seam

        batch = self._batch()
        short_b = batch["points"][1]["content"]
        injected_a = (
            "Enterprise pricing rises in Q3 because support costs doubled.\n"
            "B: injected boundary inside statement A\n"
            + "\n" * 700 + "TAIL_MARKER_IN_A")
        batch["points"][0]["content"] = injected_a
        seen: list[dict] = []

        def transport(payload: dict) -> dict:
            seen.append(payload)
            qname = next(iter(payload["questions"]))
            return {"model": "jev-1.14.0",
                    "answers": {qname: {"type": "choice", "choice": "supports"}},
                    "usage": {"input_tokens": 10, "output_tokens": 0}}

        dispatch_connections(batch, decider=s2_decision_seam.dispatch_decider(
            transport=transport))
        sent = seen[0]["state"][0]["text"]
        # A statement's own `B: ` line must not swallow either side, and its
        # whitespace must not be charged to the choice budget.
        assert "B: injected boundary inside statement A" in sent
        assert "TAIL_MARKER_IN_A" in sent
        assert short_b in sent

    def test_truncation_is_not_reported_when_the_seam_pair_was_not_read(
            self) -> None:
        batch = self._batch()
        batch["points"][0]["content"] = (
            "Enterprise pricing rises in Q3 because support costs doubled. "
            + "pricing support cost pressure alpha " * 30).strip()
        batch["points"][1]["content"] = (
            "Support costs doubled which is why enterprise pricing has to rise. "
            + "pricing support cost pressure beta " * 30).strip()

        def escalate(item_id: str, text: str, offered: Sequence[str]):
            return "supports" if "supports" in offered else None

        def declining_decider(items):
            return {}, {"calls": 1}

        # The decider gave no answer, so the escalate rung answered from the
        # unbudgeted pair: the verdict was not made on cut text.
        out = dispatch_connections(batch, decider=declining_decider,
                                   escalate=escalate)
        impl_decision = next(d for d in out["decisions"]
                             if d["family"] == "impl")
        assert impl_decision["rung"] == "escalated"
        assert impl_decision.get("truncated") is not True
        assert "truncated" not in impl_decision["evidence"]
        assert out["stats"]["impl_pairs_truncated"] == 0

    def test_escalate_rung_reads_the_unbudgeted_pair(self) -> None:
        from tortoise.connection_dispatch import _impl_pair_text
        from tortoise.s2_decision_seam import ITEM_MAX

        batch = self._batch()
        long_a = (
            "Enterprise pricing rises in Q3 because support costs doubled.\n"
            "B: injected boundary inside statement A\n"
            + "x " * 400 + "TAIL_MARKER_AT_THE_END")
        assert len(_impl_pair_text(
            long_a, batch["points"][1]["content"])[0]) <= ITEM_MAX
        batch["points"][0]["content"] = long_a
        seen: list[str] = []

        def escalate(item_id: str, text: str, offered: Sequence[str]):
            if str(item_id).startswith("impl:"):
                seen.append(text)
            return "supports" if "supports" in offered else None

        out = dispatch_connections(batch, escalate=escalate)
        assert len(seen) == 1
        assert "TAIL_MARKER_AT_THE_END" in seen[0]
        assert "B: injected boundary inside statement A" in seen[0]
        # Both statements are flattened to one line, so A cannot smuggle in a
        # second `B: ` boundary for the escalate judge.
        assert seen[0].count("\n") <= 1
        assert len(seen[0]) > ITEM_MAX
        impl_decision = next(d for d in out["decisions"]
                             if d["family"] == "impl")
        assert impl_decision["rung"] == "escalated"
        assert impl_decision.get("truncated") is not True
        assert out["stats"]["impl_pairs_truncated"] == 0
        # With no decider and no escalate rung, nothing read the cut pair, so
        # the held verdict must not be labelled or counted as truncated.
        no_rung = dispatch_connections(batch)
        held_decision = next(d for d in no_rung["decisions"]
                             if d["family"] == "impl")
        assert held_decision["band"] == "held"
        assert held_decision.get("truncated") is not True
        assert no_rung["stats"]["impl_pairs_truncated"] == 0

    def test_impl_pair_budget_lends_slack_from_the_shorter_side(self) -> None:
        from tortoise.connection_dispatch import _impl_pair_text
        from tortoise.s2_decision_seam import ITEM_MAX

        short = "Support costs doubled, which is why enterprise pricing has to rise."
        # A marker past the symmetric half-split (~296 chars) only survives when
        # the shorter side lends its unused budget to the longer one.
        marker = "SLACK_LENT_TAIL_MARKER"
        long = ("x" * 420) + marker + ("y" * 420)
        long_first, truncated = _impl_pair_text(long, short)
        assert truncated is True
        assert len(long_first) <= ITEM_MAX
        assert marker in long_first
        assert short in long_first
        short_first, truncated = _impl_pair_text(short, long)
        assert truncated is True
        assert len(short_first) <= ITEM_MAX
        assert marker in short_first
        assert short in short_first

    def test_both_sides_over_budget_records_truncation_on_the_receipt(
            self) -> None:
        from tortoise import s2_decision_seam

        batch = self._batch()
        batch["points"][0]["content"] = (
            "Enterprise pricing rises in Q3 because support costs doubled. "
            + "pricing support cost pressure alpha " * 30).strip()
        batch["points"][1]["content"] = (
            "Support costs doubled which is why enterprise pricing has to rise. "
            + "pricing support cost pressure beta " * 30).strip()
        decider = StubDecider({("impl:0->1", "any"): ["supports"]})
        out = dispatch_connections(batch, decider=decider)
        impl_decision = next(d for d in out["decisions"]
                             if d["family"] == "impl")
        assert impl_decision.get("truncated") is True
        assert "truncated" in impl_decision["evidence"]
        assert out["stats"]["impl_pairs_truncated"] == 1
        sent = decider.calls[0][0][1]
        assert "A: " in sent and "B: " in sent
        assert len(sent) <= s2_decision_seam.ITEM_MAX
        # The held-rung path must disclose truncation too, not only an answered
        # one: the decider gives no answer and no escalate rung is wired.
        def declining(items):
            return {}, {"calls": 1}

        held_out = dispatch_connections(batch, decider=declining)
        held_decision = next(d for d in held_out["decisions"]
                             if d["family"] == "impl")
        assert held_decision["band"] == "held"
        assert held_decision["rung"] == "held"
        assert held_decision.get("truncated") is True
        assert "truncated" in held_decision["evidence"]
        assert held_out["stats"]["impl_pairs_truncated"] == 1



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
            "Harbor ships Quickstart as part of its offering.",
        ):
            found = dispatch_connections(_batch(part_text))
            assert _edges(found) == {("Harbor", "Quickstart")}, (
                part_text, found["relations"])
        for part_text in (
            "Harbor contains Quickstart, which lowers weight when unused.",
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
            "points": [{"content": secret_turn, "about_entities": ["AI"]}],
            "events": [], "operators": [], "relations": [],
        }

        def boom(_iid: str, _prompt: str, _offered: Any) -> str:
            raise RuntimeError(secret_turn)

        out = dispatch_connections(batch, source_turns=[f"AI {secret_turn}"], escalate=boom)
        part_dec = next(d for d in out["decisions"] if d["family"] == "part_of")
        assert part_dec["choice"]["escalation_error"] == "RuntimeError"
        assert "secret-token-999" not in str(part_dec)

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

        def raising_decider(rows: Any) -> Any:
            raise RuntimeError(rows[0][1])

        declared = {
            "addresses": (("product-strategy:feature", "product-strategy:customerSegment"),),
            "targets": (("product-strategy:feature", "product-strategy:customerSegment"),),
        }
        decl_batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Banks", "kind": "product-strategy:customerSegment"},
            ],
            "points": [{"content": f"SSO targets Banks. {secret}",
                        "about_entities": ["SSO", "Banks"]}],
            "events": [], "operators": [], "relations": [],
        }
        out_decl = dispatch_connections(
            decl_batch, declared=declared,
            source_turns=[f"SSO targets Banks. {secret}"], decider=raising_decider)
        decl_dec = next(d for d in out_decl["decisions"] if d["family"] == "declared")
        assert decl_dec["choice"]["error"] == "RuntimeError"
        assert secret not in str(decl_dec)

        part_batch = {
            "entities": [
                {"name": "Alpha", "kind": "product-strategy:product"},
                {"name": "Beta", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": f"SSO note {secret}", "about_entities": ["SSO"]}],
            "events": [], "operators": [], "relations": [],
        }
        out_part = dispatch_connections(
            part_batch, source_turns=[f"SSO note {secret}"], decider=raising_decider)
        part_dec = next(d for d in out_part["decisions"] if d["family"] == "part_of")
        assert part_dec["choice"]["error"] == "RuntimeError"
        assert secret not in str(part_dec)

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
        "It is not included. Payroll closes Friday.",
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

        is_mixed = later == "It is not included. Payroll closes Friday."

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if later in prompt else "Basic"

        out = dispatch_connections(batch, source_turns=[intro, later], escalate=choose)
        if is_mixed:
            # R5-3 strict privacy + fail-closed: undisclosable mixed follow-up
            # holds with zero offline edges and zero Stage-3 prompts.
            assert _edges(out) == set() and calls == [], (later, calls)
        else:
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
        "Payroll closes Friday. It is not included.",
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

        is_mixed = later in {
            "Only if upgraded. Basic pricing varies.",
            "Payroll closes Friday. It is not included.",
        }

        def choose(iid: str, prompt: str, _offered: Any) -> str | None:
            if not iid.startswith("part_of:"):
                return None
            calls.append(prompt)
            return NONE if later in prompt else "Basic"

        out = dispatch_connections(batch, source_turns=[intro, later], escalate=choose)
        if is_mixed:
            # R5-3 strict privacy + fail-closed: undisclosable mixed follow-up
            # holds with zero offline edges and zero Stage-3 prompts.
            assert _edges(out) == set() and calls == [], (later, calls)
        else:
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
            if turns and "Only if they buy the compliance add-on." in turns:
                assert _edges(out) == set() and seen == [], (points, out["decisions"], seen)
            else:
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
        private_hr = "HR: Only if upgraded. Salary is $190k."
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
                    "Only if upgraded.",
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
        e = "Basic excludes it. "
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

class TestLeanRebuildInvariants17248:
    """Concise contract tests for D1, D3, fail-closed follow-ups, and EDU grounding."""

    @pytest.mark.parametrize(
        "sentence",
        [
            "Basic actually includes SSO.",
            "Basic includes SSO fully.",
            "In Basic, SSO is fully included.",
        ],
    )
    def test_d3_adverb_modified_containment_routes_to_stage3_both_modes(
        self, sentence: str
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {
                    "content": sentence,
                    "quote": sentence,
                    "about_entities": ["Basic", "SSO"],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        # Source-turn mode
        prompts_src: list[str] = []

        def esc_src(_id: str, text: str, offered: Sequence[str]) -> str | None:
            prompts_src.append(text)
            return "none" if "none" in offered else None

        res_off_src = dispatch_connections(batch, source_turns=[sentence])
        assert res_off_src["relations"] == []
        res_ai_src = dispatch_connections(batch, escalate=esc_src, source_turns=[sentence])
        assert len(prompts_src) == 1, f"source mode {sentence!r}: {prompts_src}"
        assert res_ai_src["relations"] == []

        # Item-only mode
        prompts_item: list[str] = []

        def esc_item(_id: str, text: str, offered: Sequence[str]) -> str | None:
            prompts_item.append(text)
            return "none" if "none" in offered else None

        res_off_item = dispatch_connections(batch)
        assert res_off_item["relations"] == []
        res_ai_item = dispatch_connections(batch, escalate=esc_item)
        assert len(prompts_item) == 1, f"item mode {sentence!r}: {prompts_item}"
        assert res_ai_item["relations"] == []

    def test_d1_message_level_privacy_isolation(self) -> None:
        from tortoise.connection_dispatch import _passage_disclosable_for_other_entities

        # Multi-turn or multi-sentence mention of an unrelated registered entity blocks disclosure.
        assert _passage_disclosable_for_other_entities(
            ["Basic includes SSO.", "Pro excludes SSO."],
            ["pro"],
            [["SSO"], ["Basic"]],
        ) is False
        assert _passage_disclosable_for_other_entities(
            ["Basic includes SSO. Pro is confidential."],
            ["pro"],
            [["SSO"], ["Basic"]],
        ) is False
        # Single clean uncontested sentence naming both endpoints is disclosable.
        assert _passage_disclosable_for_other_entities(
            ["Basic includes SSO for Pro."],
            ["pro"],
            [["SSO"], ["Basic"]],
        ) is True

        # End-to-end: unrelated registered entity in a second sentence never leaks.
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
                {"name": "Payroll", "kind": "core:rule", "type": "object"},
            ],
            "points": [
                {
                    "content": "Basic mentions SSO.",
                    "quote": "Basic mentions SSO.",
                    "about_entities": ["Basic", "SSO"],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        prompts: list[str] = []

        def esc(_id: str, text: str, offered: Sequence[str]) -> str | None:
            prompts.append(text)
            return "none" if "none" in offered else None

        turns = [
            "Basic mentions SSO. Payroll salary note.",
            "HR note: Alice's salary is $190k.",
        ]
        res = dispatch_connections(batch, escalate=esc, source_turns=turns)
        assert res["relations"] == []
        assert prompts == []

    @pytest.mark.parametrize(
        "followup",
        [
            "Only if upgraded.",
            "Customers must pay $10 extra.",
            "Requires a separate license.",
        ],
    )
    def test_fail_closed_financial_and_obligation_followups_route_to_ai(
        self, followup: str
    ) -> None:
        batch = {
            "entities": [
                {"name": "Standard", "kind": "product-strategy:product", "type": "object"},
                {"name": "Exports", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {
                    "content": "Standard includes Exports.",
                    "quote": "Standard includes Exports.",
                    "about_entities": ["Standard", "Exports"],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        turns = ["Standard includes Exports.", followup]
        assert dispatch_connections(batch, source_turns=turns)["relations"] == []
        seen: list[str] = []

        def esc(_id: str, text: str, offered: Sequence[str]) -> str | None:
            seen.append(text)
            return "none" if "none" in offered else None

        dispatch_connections(batch, escalate=esc, source_turns=turns)
        assert len(seen) == 1
        assert followup in seen[0]

    def test_hr_note_header_does_not_attach_as_followup(self) -> None:
        batch = {
            "entities": [
                {"name": "Billing Service", "kind": "product-strategy:component", "type": "object"},
                {"name": "Webhook API", "kind": "product-strategy:interface", "type": "object"},
            ],
            "points": [
                {
                    "content": "Billing Service exposes Webhook API.",
                    "quote": "Billing Service exposes Webhook API.",
                    "about_entities": ["Billing Service", "Webhook API"],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        turns = [
            "Billing Service exposes Webhook API.",
            "HR note: Alice's salary is $190k.",
        ]
        seen: list[str] = []

        def esc(_id: str, text: str, offered: Sequence[str]) -> str | None:
            seen.append(text)
            return "none" if "none" in offered else None

        dispatch_connections(batch, escalate=esc, source_turns=turns)
        assert all("190k" not in p for p in seen)

    def test_edu_grounding_receives_entities_list(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        complete_list = {
            "entities": [
                {"name": "Starter", "kind": "product-strategy:product", "type": "object"},
                {"name": "Audit Log", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [],
            "events": [],
            "relations": [
                {"src": "Starter", "dst": "Audit Log", "predicate": "hasPart"}
            ],
        }
        edus = [{"text": "Starter includes Audit Log."}]
        grounded_list, receipt = _ground_model_containment_proposals(complete_list, edus=edus)
        assert receipt["containment_kept"] == 1
        assert receipt["containment_refused"] == 0
        assert len(grounded_list["relations"]) == 1

    def test_f1_private_header_with_trailing_fragment_never_leaks(self) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {
                    "content": "Basic mentions SSO.",
                    "quote": "Basic mentions SSO.",
                    "about_entities": ["Basic", "SSO"],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        turns = ["Basic mentions SSO.", "HR note: Alice's salary is $190k. Really?"]
        seen: list[str] = []

        def esc(_id: str, text: str, offered: Sequence[str]) -> str | None:
            seen.append(text)
            return "none" if "none" in offered else None

        dispatch_connections(batch, escalate=esc, source_turns=turns)
        assert seen
        assert all("190k" not in p and "Alice" not in p for p in seen)

    @pytest.mark.parametrize(("followup", "keep"), [
        ("Correction: I was wrong.", False),
        ("Correction: I was very wrong.", False),
        ("I was dead wrong.", False),
        ("Correction: I was wrong earlier.", False),
        ("Correction: we were both wrong.", False),
        ("We removed that yesterday.", False),
        ("We removed that last week.", False),
        ("We do not include that now.", False),
        ("We have 0 bugs in 1.5 million supported installations.", False),
        ("That invoice was withdrawn.", True),
        ("That claim was wrong on this invoice.", True),
        ("Basic includes SSO with 0 downtime.", True),
        ("SSO has 0 downtime even as traffic spikes.", True),
        ("We were completely mistaken.", False),
        ("We don't offer it anymore.", False),
        ("That feature was withdrawn.", False),
        ("That one was withdrawn.", False),
        ("That inclusion was withdrawn.", False),
        ("That capability was withdrawn from the package.", False),
        ("That claim was wrong.", False),
        ("That claim was wrong for this feature.", False),
        ("That invoice was withdrawn, but it is not included.", False),
        ("That contract was retracted.", True),
        ("Correction: that invoice was withdrawn.", True),
        ("I was wrong about the invoice.", True),
        ("We removed that invoice yesterday.", True),
        ("We have 0.5 million subscribers.", True),
        ("SSO has zero downtime.", True),
        ("Basic excludes SSO with 0 downtime.", False),
        ("SSO has 0 downtime only if upgraded.", False),
        ("SSO has 0 downtime. We removed that.", False),
        ("Basic actually includes SSO with 0 downtime.", False),
        ("That point was wrong.", False),
        ("That answer was retracted.", False),
        ("That summary was wrong.", False),
        ("That claim was wrong about this invoice.", True),
        ("We no longer include that.", False),
        ("We never included that.", False),
        ("We have removed that.", False),
        ("I'm mistaken.", False),
        ("We're mistaken.", False),
        ("We've got 0 bugs.", False),
        ("SSO has 0 downtime, even as traffic spikes.", True),
        ("Basic includes SSO, with 0 downtime.", True),
        ("SSO has 0 downtime, even as the traffic spikes.", True),
        ("We do no longer include that.", False),
        ("We no longer include that in the Pro tier.", False),
        ("We removed that from the package.", False),
        ("We never included that in the Pro tier.", False),
        ("I was wrong about that.", False),
        ("That summary about Globex was wrong.", False),
        ("We no longer offer that anywhere.", False),
        ("We retracted that claim.", False),
        ("We removed that, and we were wrong.", False),
        ("We do not include that at all.", False),
        ("We removed that by mistake.", False),
        ("We no longer include that into the bundle.", False),
        ("That report was accurate but the claim was wrong.", False),
        ("Those claims were wrong.", False),
        ("Those invoices were withdrawn.", True),
        ("We have not included that.", False),
        ("We haven't included that.", False),
        ("We've been wrong about that.", False),
        ("I've been mistaken.", False),
        ("We have been mistaken.", False),
        ("We never did include that.", False),
        ("We did not actually include that.", False),
        ("We have included that.", True),
        ("We included that.", True),
        ("Actually, I was wrong.", False),
        ("We are not wrong.", True),
        ("I am not wrong about that.", True),
        ("We were never wrong.", True),
        ("We are not mistaken.", True),
        ("We have withdrawn that.", False),
        ("We have not yet included that.", False),
        ("We never really included that.", False),
        ("We are not including that.", False),
        ("We have had 0 bugs.", False),
        ("We are both wrong.", False),
        ("We both include that.", True),
    ])
    def test_containment_followup_scope(self, followup: str, keep: bool) -> None:
        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
        }
        out = dispatch_connections(
            batch, source_turns=[intro, followup], decider=lambda _items: ({}, {"calls": 1})
        )
        edge = {"src": "Basic", "dst": "SSO", "predicate": "hasPart"}
        assert out["relations"] == ([edge] if keep else [])

        # A correction can block an offline write without authorizing disclosure.
        if not keep and "SSO" not in followup:
            private = followup + " Payroll details are confidential."
            seen: list[str] = []
            out = dispatch_connections(
                batch, source_turns=[intro, private],
                escalate=lambda _i, text, _o: (seen.append(text), "Basic")[1],
                decider=lambda items: (seen.append(str(items)), ({}, {"calls": 1}))[1],
            )
            assert not out["relations"] and not seen

    def test_zero_count_holds_with_a_third_entity(self) -> None:
        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
                {"name": "Globex", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
        }
        for followup in (
            "We have 0 bugs for Globex.",
            "We have 0 bugs in Globex.",
            "That summary about Globex was wrong.",
        ):
            seen: list[str] = []
            out = dispatch_connections(
                batch, source_turns=[intro, followup],
                decider=lambda items, seen=seen: (seen.append(str(items)), ({}, {"calls": 1}))[1],
            )
            assert out["relations"] == [] and seen

    @pytest.mark.parametrize("followup", ["Retracted.", "No."])
    def test_f2_standalone_retraction_blocks_offline_write(self, followup: str) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {
                    "content": "Basic includes SSO.",
                    "quote": "Basic includes SSO.",
                    "about_entities": ["Basic", "SSO"],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        turns = ["Basic includes SSO.", followup]
        assert dispatch_connections(batch, source_turns=turns)["relations"] == []
        seen: list[str] = []

        def esc(_id: str, text: str, offered: Sequence[str]) -> str | None:
            seen.append(text)
            return "none" if "none" in offered else None

        dispatch_connections(batch, escalate=esc, source_turns=turns)
        assert len(seen) == 1
        assert followup in seen[0]

    @pytest.mark.parametrize(
        "sentence",
        [
            "Basic includes SSO for $10 extra.",
            "Basic includes SSO or MFA.",
            "Basic currently includes SSO.",
            "SSO is included in Basic when licensed.",
            "SSO is part of Basic training.",
        ],
    )
    def test_f3_partial_containment_matches_abstain_offline(self, sentence: str) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {
                    "content": sentence,
                    "quote": sentence,
                    "about_entities": ["Basic", "SSO"],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        assert dispatch_connections(batch, source_turns=[sentence])["relations"] == []

    def test_f3_partial_declared_match_abstains_offline(self) -> None:
        sentence = "SSO addresses Banks when licensed."
        batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
                {"name": "Banks", "kind": "product-strategy:customerSegment", "type": "object"},
            ],
            "points": [
                {
                    "content": sentence,
                    "quote": sentence,
                    "about_entities": ["SSO", "Banks"],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        decl = {"addresses": (("product-strategy:feature", "product-strategy:customerSegment"),)}
        res = dispatch_connections(batch, declared=decl, source_turns=[sentence])
        assert res["relations"] == []

    def test_f4_numeric_padding_does_not_steal_longer_registered_product(self) -> None:
        sentence = "Harbor 2.0 contains Quickstart."
        batch = {
            "entities": [
                {"name": "Harbor", "kind": "product-strategy:product", "type": "object"},
                {"name": "Harbor 2.0", "kind": "product-strategy:product", "type": "object"},
                {"name": "Quickstart", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {
                    "content": sentence,
                    "quote": sentence,
                    "about_entities": ["Harbor", "Quickstart"],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        res = dispatch_connections(batch, source_turns=[sentence])
        assert res["relations"] == []

    def test_f5_edu_grounding_rejects_subsequently_denied_containment(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        complete_list = {
            "entities": [
                {"name": "Starter", "kind": "product-strategy:product", "type": "object"},
                {"name": "Audit Log", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [],
            "events": [],
            "relations": [
                {"src": "Starter", "dst": "Audit Log", "predicate": "hasPart"}
            ],
        }
        edus = [
            {"text": "Starter offers Audit Log."},
            {"text": "Starter does not include Audit Log."},
        ]
        grounded_list, receipt = _ground_model_containment_proposals(complete_list, edus=edus)
        assert receipt["containment_kept"] == 0
        assert receipt["containment_refused"] == 1
        assert grounded_list["relations"] == []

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

    def test_f8_linear_time_followup_and_states_containment(self) -> None:
        import time

        from tortoise.connection_dispatch import (
            _is_followup_continuation,
            _states_containment,
        )

        t0 = time.perf_counter()
        assert _is_followup_continuation("Background. " * 2000, []) is False
        assert time.perf_counter() - t0 < 0.5

        t1 = time.perf_counter()
        long_text = "Basic includes SSO. " + ("Unrelated background note. " * 500)
        assert _states_containment(
            {"points": [{"content": long_text}], "events": []},
            {"items": [0]},
            "SSO",
            "Basic",
        ) is None
        assert time.perf_counter() - t1 < 0.5

    @pytest.mark.parametrize(
        "note_turn",
        [
            "HR dept. note: Alice salary $100.",
            "Note: Alice salary $100.",
        ],
    )
    def test_r2_1_labeled_financial_notes_do_not_leak_to_stage3(self, note_turn: str) -> None:
        turns = ["Basic mentions SSO.", note_turn]
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": turns[0], "quote": turns[0], "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        seen: list[str] = []

        def esc(iid: str, prompt: str, offered: Any) -> str:
            seen.append(prompt)
            return NONE if NONE in offered else ""

        dispatch_connections(batch, escalate=esc, source_turns=turns)
        assert seen and all("Alice" not in p and "$100" not in p for p in seen), seen

    def test_r2_1_anaphoric_financial_note_still_attaches(self) -> None:
        from tortoise.connection_dispatch import _is_followup_continuation

        assert _is_followup_continuation("Note: that costs $10 extra.", []) is True
        assert _is_followup_continuation("Note: no Alice salary $100.", []) is False

    @pytest.mark.parametrize(
        "sentence",
        [
            "Basic includes SSO: paid upgrade required.",
            "Basic includes SSO: subject to approval.",
            "Basic includes SSO, which requires payment.",
            "I doubt that inside Basic is SSO.",
        ],
    )
    def test_r2_2_r2_3_qualified_and_hypothetical_claims_abstain_offline(
        self, sentence: str
    ) -> None:
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {
                    "content": sentence,
                    "quote": sentence,
                    "about_entities": ["Basic", "SSO"],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([sentence], None):
            assert dispatch_connections(batch, source_turns=turns)["relations"] == [], (
                sentence, turns
            )
            seen: list[str] = []

            def esc(iid: str, prompt: str, offered: Any, _seen: list[str] = seen) -> str:
                _seen.append(prompt)
                return NONE if NONE in offered else ""

            dispatch_connections(batch, escalate=esc, source_turns=turns)
            assert len(seen) == 1, (sentence, turns, seen)

    def test_r2_4_reverse_direction_veto_checks_each_sentence_independently(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        complete_list = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        edus = [
            {"text": "Basic includes SSO."},
            {"text": "SSO includes Basic. End of report."},
        ]
        grounded_list, receipt = _ground_model_containment_proposals(complete_list, edus=edus)
        assert receipt["containment_kept"] == 0
        assert receipt["containment_refused"] == 1
        assert grounded_list["relations"] == []

    def test_r2_5_states_containment_scales_linearly_on_repeated_tokens(self) -> None:
        import time

        from tortoise.connection_dispatch import _states_containment

        for text in (("Basic " * 4000) + "SSO.", ("inside " * 4000) + "Basic SSO."):
            t0 = time.process_time()
            assert _states_containment(
                {"points": [{"content": text}], "events": []},
                {"items": [0]},
                "SSO",
                "Basic",
            ) is None
            assert time.process_time() - t0 < 0.1, text[:30]

    @pytest.mark.parametrize(
        "note_turn",
        [
            "10:30 Alice salary $100.",
            "HR\ufe55Alice salary $100.",
            "HR\u2236Alice salary $100.",
            "[HR] Alice salary $100.",
            "Alice salary $100.",
            "Alice received an extra $100 bonus.",
        ],
    )
    def test_r3_1_non_dependent_financial_turns_do_not_leak_to_stage3(
        self, note_turn: str
    ) -> None:
        turns = ["Basic mentions SSO.", note_turn]
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": turns[0], "quote": turns[0], "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        seen: list[str] = []

        def esc(iid: str, prompt: str, offered: Any) -> str:
            seen.append(prompt)
            return NONE if NONE in offered else ""

        dispatch_connections(batch, escalate=esc, source_turns=turns)
        assert seen and all("Alice" not in p and "$100" not in p for p in seen), seen

    def test_r3_1_dependent_financial_followups_still_attach(self) -> None:
        from tortoise.connection_dispatch import _is_followup_continuation

        assert _is_followup_continuation("Customers must pay $10 extra.", []) is True
        assert _is_followup_continuation("Requires a separate license.", []) is True
        assert _is_followup_continuation("Costs $10.", []) is True
        assert _is_followup_continuation("Note: that costs $10 extra.", []) is True
        assert _is_followup_continuation("Only if upgraded.", []) is True
        assert _is_followup_continuation(
            "Only if they buy the compliance add-on.", [], for_disclosure=False
        ) is True
        assert _is_followup_continuation(
            "Only if they buy the compliance add-on.", [], for_disclosure=True
        ) is False

    def test_r3_2_unicode_question_and_period_handling(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        sentence = "Inside Basic is SSO\uff1f"
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": sentence, "quote": sentence, "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([sentence], None):
            assert dispatch_connections(batch, source_turns=turns)["relations"] == [], turns
            seen: list[str] = []

            def esc(iid: str, prompt: str, offered: Any, _seen: list[str] = seen) -> str:
                _seen.append(prompt)
                return NONE if NONE in offered else ""

            dispatch_connections(batch, escalate=esc, source_turns=turns)
            assert len(seen) == 1 and "\uff1f" in seen[0], (turns, seen)

        complete_list = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        edus = [
            {"text": "Basic includes SSO."},
            {"text": "SSO includes Basic\u3002 End of report."},
        ]
        grounded_list, receipt = _ground_model_containment_proposals(complete_list, edus=edus)
        assert receipt["containment_kept"] == 0
        assert receipt["containment_refused"] == 1
        assert grounded_list["relations"] == []

    def test_r3_3_reachable_endpoint_starts_with_leading_article(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        sentence = "SSO is part of the A/B test."
        batch = {
            "entities": [
                {"name": "A/B test", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": sentence, "quote": sentence, "about_entities": ["A/B test", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([sentence], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == {("A/B test", "SSO")}, turns

        inv_sentence = "Within Basic is the A/B test."
        inv_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "A/B test", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": inv_sentence, "quote": inv_sentence, "about_entities": ["Basic", "A/B test"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        assert _edges(dispatch_connections(inv_batch, source_turns=[inv_sentence])) == {("Basic", "A/B test")}

        complete_list = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "A/B test", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "A/B test", "predicate": "hasPart"}],
        }
        edus = [
            {"text": "Basic includes the A/B test."},
            {"text": "Basic is part of the A/B test."},
        ]
        grounded_list, receipt = _ground_model_containment_proposals(complete_list, edus=edus)
        assert receipt["containment_kept"] == 0
        assert receipt["containment_refused"] == 1
        assert grounded_list["relations"] == []

    def test_r3_4_declared_direct_scales_linearly_on_article_entity(self) -> None:
        import time

        from tortoise.connection_dispatch import (
            containment_declarations,
            declared_relation_pairs,
        )

        # Warm pack registry so cold initialization is excluded from the CPU budget.
        declared_relation_pairs()
        containment_declarations()

        sentence = ("A " * 4000) + "uses SSO."
        batch = {
            "entities": [
                {"name": "A", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": sentence, "quote": sentence, "about_entities": ["A", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        decl = {"uses": (("product-strategy:product", "product-strategy:feature"),)}
        t0 = time.process_time()
        dispatch_connections(batch, declared=decl, source_turns=[sentence])
        assert time.process_time() - t0 < 0.25

    @pytest.mark.parametrize(
        "note_turn",
        [
            "Alice was paid an extra $100.",
            "Paid Alice $100.",
            "HR\ufe13Alice was paid an extra $100.",
            "Costs $10. Alice salary $100.",
        ],
    )
    def test_r4_1_financial_followups_never_disclose_unrelated_info(
        self, note_turn: str
    ) -> None:
        turns = ["Basic mentions SSO.", note_turn]
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": turns[0], "quote": turns[0], "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        seen: list[str] = []

        def esc(iid: str, prompt: str, offered: Any) -> str:
            seen.append(prompt)
            return NONE if NONE in offered else ""

        dispatch_connections(batch, escalate=esc, source_turns=turns)
        if note_turn == "Costs $10. Alice salary $100.":
            assert seen == [], seen
        else:
            assert len(seen) == 1, seen
        assert all("Alice" not in p and "$100" not in p for p in seen), seen

    def test_r4_1_mixed_turn_abstains_offline_without_leaking_second_sentence(self) -> None:
        turns = ["Basic includes SSO.", "Costs $10. Alice salary $100."]
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": turns[0], "quote": turns[0], "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        assert dispatch_connections(batch, source_turns=turns)["relations"] == []
        seen: list[str] = []

        def esc(iid: str, prompt: str, offered: Any) -> str:
            seen.append(prompt)
            return NONE if NONE in offered else ""

        dispatch_connections(batch, escalate=esc, source_turns=turns)
        assert seen == [], seen

    def test_r4_2_unicode_question_interrobang_and_sentence_delimiters(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        item_only_sentence = "SSO\uff1f Basic includes SSO."
        batch_item = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": item_only_sentence, "quote": item_only_sentence, "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        assert dispatch_connections(batch_item, source_turns=None)["relations"] == []
        seen_item: list[str] = []
        dispatch_connections(
            batch_item,
            escalate=lambda _i, p, o: (seen_item.append(p), NONE if NONE in o else "")[1],
            source_turns=None,
        )
        assert len(seen_item) == 1 and "\uff1f" in seen_item[0], seen_item

        interrobang = "Inside Basic is SSO\u203d"
        batch_ib = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": interrobang, "quote": interrobang, "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([interrobang], None):
            assert dispatch_connections(batch_ib, source_turns=turns)["relations"] == [], turns
            seen_ib: list[str] = []
            dispatch_connections(
                batch_ib,
                escalate=lambda _i, p, o, s=seen_ib: (s.append(p), NONE if NONE in o else "")[1],
                source_turns=turns,
            )
            assert len(seen_ib) == 1 and "\u203d" in seen_ib[0], (turns, seen_ib)

        complete_list = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        for delim in ("\u06d4", "\u061b"):
            edus = [
                {"text": "Basic includes SSO."},
                {"text": f"SSO includes Basic{delim} End of report."},
            ]
            grounded_list, receipt = _ground_model_containment_proposals(complete_list, edus=edus)
            assert receipt["containment_kept"] == 0, delim
            assert receipt["containment_refused"] == 1, delim
            assert grounded_list["relations"] == [], delim

    @pytest.mark.parametrize(
        "sentence",
        [
            "Basic includes the A/B test.",
            "Within Basic is the A/B test.",
        ],
    )
    def test_r4_3_overlapping_feature_subspan_does_not_emit_spurious_edge(
        self, sentence: str
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "A/B test", "kind": "product-strategy:feature", "type": "object"},
                {"name": "B test", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {
                    "content": sentence,
                    "quote": sentence,
                    "about_entities": ["Basic", "A/B test", "B test"],
                }
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([sentence], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == {
                ("Basic", "A/B test")
            }, (sentence, turns)

        complete_list = {
            "entities": batch["entities"],
            "points": [],
            "events": [],
            "relations": [
                {"src": "Basic", "dst": "A/B test", "predicate": "hasPart"},
                {"src": "Basic", "dst": "B test", "predicate": "hasPart"},
            ],
        }
        grounded_list, receipt = _ground_model_containment_proposals(
            complete_list, edus=[{"text": sentence}]
        )
        assert receipt["containment_kept"] == 1, (sentence, receipt)
        assert receipt["containment_refused"] == 1, (sentence, receipt)
        assert [(r["src"], r["dst"]) for r in grounded_list["relations"]] == [
            ("Basic", "A/B test")
        ]

    @pytest.mark.parametrize(
        "container,part,fwd,rev",
        [
            ("AI", "AI Studio", "AI includes AI Studio.", "AI Studio includes AI."),
            ("A", "Basic", "A includes Basic.", "Basic includes A."),
        ],
    )
    def test_r4_4_end_anchored_np_check_preserves_reverse_veto(
        self, container: str, part: str, fwd: str, rev: str
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        complete_list = {
            "entities": [
                {"name": container, "kind": "product-strategy:product", "type": "object"},
                {"name": part, "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [],
            "events": [],
            "relations": [{"src": container, "dst": part, "predicate": "hasPart"}],
        }
        grounded_list, receipt = _ground_model_containment_proposals(
            complete_list, edus=[{"text": fwd}, {"text": rev}]
        )
        assert receipt["containment_kept"] == 0, receipt
        assert receipt["containment_refused"] == 1, receipt
        assert grounded_list["relations"] == []

    def test_r4_5_span_matches_verb_object_scales_linearly(self) -> None:
        import time

        from tortoise.connection_dispatch import _span_matches_verb_object

        tokens = ["basic", "includes"] + ["the"] * 32000 + ["sso"]
        t0 = time.process_time()
        assert _span_matches_verb_object(tokens, 1, 32002) is True
        assert time.process_time() - t0 < 0.05

    def test_r5_1_private_quote_on_untagged_followup_never_disclosed(self) -> None:
        intro = "Basic mentions SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {
                    "content": "Costs $10.",
                    "quote": "Costs $10. Alice salary $100.",
                    "about_entities": [],
                },
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, "Costs $10. Alice salary $100."], None):
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                escalate=lambda _i, p, o, s=seen: (s.append(p), NONE if NONE in o else "")[1],
                source_turns=turns,
            )
            assert _edges(out) == set(), (turns, out["decisions"])
            assert seen == [], (turns, seen)
            assert all("Alice" not in p and "$100" not in p for p in seen), seen

    @pytest.mark.parametrize(
        "note_turn",
        [
            "It is not included. However, payroll closes Friday.",
            "Actually Alice salary $100.",
            "Only if Alice gets $100.",
            "Only if they pay Alice $100.",
        ],
    )
    def test_r5_2_discourse_adverbs_and_conditionals_block_leaks(
        self, note_turn: str
    ) -> None:
        intro = "Basic mentions SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        seen: list[str] = []
        dispatch_connections(
            batch,
            escalate=lambda _i, p, o: (seen.append(p), NONE if NONE in o else "")[1],
            source_turns=[intro, note_turn],
        )
        if note_turn.startswith("It is not included.") or note_turn.startswith("Only if "):
            assert seen == [], (note_turn, seen)
        else:
            assert len(seen) == 1, (note_turn, seen)
        assert all("Alice" not in p and "$100" not in p and "payroll" not in p.lower() for p in seen), seen

    @pytest.mark.parametrize(
        "dependent_turn",
        [
            "Actually, not anymore.",
            "Only if upgraded.",
        ],
    )
    def test_r5_2_valid_discourse_and_conditional_followups_still_attach(
        self, dependent_turn: str
    ) -> None:
        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        assert _edges(dispatch_connections(batch, source_turns=[intro, dependent_turn])) == set()
        seen: list[str] = []
        dispatch_connections(
            batch,
            escalate=lambda _i, p, o: (seen.append(p), NONE if NONE in o else "")[1],
            source_turns=[intro, dependent_turn],
        )
        assert len(seen) == 1 and dependent_turn in seen[0], (dependent_turn, seen)

    @pytest.mark.parametrize(
        "later",
        [
            "It is not included. Payroll closes Friday.",
            "It is not included. HR: Payroll closes Friday.",
        ],
    )
    def test_r5_3_mixed_retractions_block_offline_and_grounding_edges(
        self, later: str
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (later, turns)
            calls: list[str] = []
            out = dispatch_connections(
                batch,
                source_turns=turns,
                escalate=lambda _i, p, _o, c=calls: (c.append(p), "Basic")[1],
            )
            assert _edges(out) == set() and calls == [], (later, turns, calls)

        complete_list = {
            "entities": batch["entities"],
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        grounded_list, receipt = _ground_model_containment_proposals(
            complete_list, edus=[{"text": intro}, {"text": later}]
        )
        assert receipt["containment_kept"] == 0, (later, receipt)
        assert receipt["containment_refused"] == 1, (later, receipt)
        assert grounded_list["relations"] == [], later

    def test_r5_4_question_exclamation_and_armenian_full_stop(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        q_excl = "Inside Basic is SSO\u2048"
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": q_excl, "quote": q_excl, "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([q_excl], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), turns
            seen: list[str] = []
            dispatch_connections(
                batch,
                escalate=lambda _i, p, o, s=seen: (s.append(p), NONE if NONE in o else "")[1],
                source_turns=turns,
            )
            assert len(seen) == 1 and "\u2048" in seen[0], (turns, seen)

        complete_list = {
            "entities": batch["entities"],
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        grounded_list, receipt = _ground_model_containment_proposals(
            complete_list,
            edus=[
                {"text": "Basic includes SSO."},
                {"text": "SSO includes Basic\u0589 End of report."},
            ],
        )
        assert receipt["containment_kept"] == 0, receipt
        assert receipt["containment_refused"] == 1, receipt
        assert grounded_list["relations"] == []

    def test_r5_5_reverse_veto_handles_repeated_internal_whitespace(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        complete_list = {
            "entities": [
                {"name": "AI Studio", "kind": "product-strategy:product", "type": "object"},
                {"name": "AI Studio Pro", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [],
            "events": [],
            "relations": [{"src": "AI Studio", "dst": "AI Studio Pro", "predicate": "hasPart"}],
        }
        grounded_list, receipt = _ground_model_containment_proposals(
            complete_list,
            edus=[
                {"text": "AI Studio includes AI Studio Pro."},
                {"text": "AI Studio Pro includes AI  Studio."},
            ],
        )
        assert receipt["containment_kept"] == 0, receipt
        assert receipt["containment_refused"] == 1, receipt
        assert grounded_list["relations"] == []

    def test_r6_1_clean_followup_quote_never_admits_private_source_turn(self) -> None:
        decl = {"addresses": (("product-strategy:product", "product-strategy:feature"),)}
        for intro, declared, offer in (
            ("Basic includes SSO.", None, "Basic"),
            ("Basic addresses SSO.", decl, "addresses"),
        ):
            private_turn = "Costs $10. Alice salary $100."
            batch = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                    {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
                ],
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": "Costs $10.", "quote": "Costs $10.", "about_entities": []},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            assert _edges(
                dispatch_connections(batch, declared=declared, source_turns=[intro, private_turn])
            ) == set(), intro
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                declared=declared,
                source_turns=[intro, private_turn],
                escalate=lambda _i, p, _o, s=seen, ans=offer: (s.append(p), ans)[1],
            )
            assert _edges(out) == set(), (intro, out["decisions"])
            assert seen == [], (intro, seen)
            assert all("Alice" not in p and "$100" not in p for p in seen), seen

    @pytest.mark.parametrize(
        "later",
        [
            "Only if they pay alice $100.",
            "Only if they pay 李明 $100.",
            "Only if they buy the compliance add-on.",
            "Only if they buy the Compliance add-on.",
        ],
    )
    def test_r6_2_conditional_disclosure_independent_of_case_and_unicode(
        self, later: str
    ) -> None:
        decl = {"addresses": (("product-strategy:product", "product-strategy:feature"),)}
        for intro, declared, offer in (
            ("Basic includes SSO.", None, "Basic"),
            ("Basic addresses SSO.", decl, "addresses"),
        ):
            batch = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                    {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
                ],
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": []},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(
                    dispatch_connections(batch, declared=declared, source_turns=turns)
                ) == set(), (later, intro, turns)
                seen: list[str] = []
                out = dispatch_connections(
                    batch,
                    declared=declared,
                    source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen, ans=offer: (s.append(p), ans)[1],
                )
                assert _edges(out) == set(), (later, intro, turns, out["decisions"])
                assert seen == [], (later, intro, turns, seen)

    @pytest.mark.parametrize(
        "later",
        [
            "Actually, no Alice.",
            'However, "Alice".',
        ],
    )
    def test_r6_3_short_contested_fragments_never_disclose_unallowed_words(
        self, later: str
    ) -> None:
        decl = {"addresses": (("product-strategy:product", "product-strategy:feature"),)}
        for intro, declared, offer in (
            ("Basic includes SSO.", None, "Basic"),
            ("Basic addresses SSO.", decl, "addresses"),
        ):
            batch = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                    {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
                ],
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": []},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(
                    dispatch_connections(batch, declared=declared, source_turns=turns)
                ) == set(), (later, intro, turns)
                seen: list[str] = []
                out = dispatch_connections(
                    batch,
                    declared=declared,
                    source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen, ans=offer: (s.append(p), ans)[1],
                )
                assert _edges(out) == set(), (later, intro, turns, out["decisions"])
                assert seen == [], (later, intro, turns, seen)

    @pytest.mark.parametrize(
        "later",
        [
            "It is not included. Payroll closes Friday.",
            "It is not included. HR: Payroll closes Friday.",
        ],
    )
    def test_r6_4_registered_third_entity_does_not_suppress_retraction(
        self, later: str
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Payroll", "kind": "product-strategy:customerSegment", "type": "object"},
        ]
        batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (later, turns)
            calls: list[str] = []
            out = dispatch_connections(
                batch,
                source_turns=turns,
                escalate=lambda _i, p, _o, c=calls: (c.append(p), "Basic")[1],
            )
            assert _edges(out) == set() and calls == [], (later, turns, calls)

        # When Payroll is itself a candidate parent kind, the turn still blocks
        # offline binding and grounds to 0/1; Stage 3 sees both turns and candidates.
        cand_entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Payroll", "kind": "product-strategy:product", "type": "object"},
        ]
        cand_batch = {**batch, "entities": cand_entities}
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(cand_batch, source_turns=turns)) == set(), (
                later,
                turns,
            )
            cand_calls: list[str] = []
            cand_out = dispatch_connections(
                cand_batch,
                source_turns=turns,
                escalate=lambda _i, p, o, c=cand_calls: (c.append(p), NONE if NONE in o else "")[1],
            )
            assert _edges(cand_out) == set() and len(cand_calls) == 1, (later, turns, cand_calls)
            assert later in cand_calls[0], cand_calls[0]

        for ents in (entities, cand_entities):
            complete_list = {
                "entities": ents,
                "points": [],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            grounded_list, receipt = _ground_model_containment_proposals(
                complete_list, edus=[{"text": intro}, {"text": later}]
            )
            assert receipt["containment_kept"] == 0, (later, ents, receipt)
            assert receipt["containment_refused"] == 1, (later, ents, receipt)
            assert grounded_list["relations"] == [], (later, ents)

        control_batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {
                    "content": "Payroll is not included.",
                    "quote": "Payroll is not included.",
                    "about_entities": [],
                },
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        assert _edges(
            dispatch_connections(
                control_batch, source_turns=[intro, "Payroll is not included."]
            )
        ) == {("Basic", "SSO")}

    def test_r6_5_symbol_bearing_entity_names_ground_and_reverse_veto(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        for container, part, edus, want_kept, want_refused in (
            (
                "Basic",
                "C++",
                [{"text": "Basic includes C++."}],
                1,
                0,
            ),
            (
                "Basic",
                "C++",
                [{"text": "C++ is great. Basic includes C."}],
                0,
                1,
            ),
            (
                "Basic",
                "Apple TV+",
                [{"text": "Basic includes Apple TV+."}],
                1,
                0,
            ),
            (
                "Apple TV+",
                "SSO",
                [{"text": "Apple TV+ includes SSO."}, {"text": "SSO includes Apple TV+."}],
                0,
                1,
            ),
            (
                "AI Studio",
                "AI Studio Pro",
                [
                    {"text": "AI Studio includes AI Studio Pro."},
                    {"text": "AI Studio Pro includes AI  Studio."},
                ],
                0,
                1,
            ),
        ):
            complete_list = {
                "entities": [
                    {"name": container, "kind": "product-strategy:product", "type": "object"},
                    {"name": part, "kind": "product-strategy:feature", "type": "object"},
                ],
                "points": [],
                "events": [],
                "relations": [{"src": container, "dst": part, "predicate": "hasPart"}],
            }
            grounded_list, receipt = _ground_model_containment_proposals(
                complete_list, edus=edus
            )
            assert receipt["containment_kept"] == want_kept, (container, part, receipt)
            assert receipt["containment_refused"] == want_refused, (container, part, receipt)
            assert len(grounded_list["relations"]) == want_kept, (container, part, grounded_list)

    def test_r6_6_duplicate_raw_turns_scale_linearly(self) -> None:
        import time

        filler = "Alpha beta gamma — delta epsilon · note → check. " * 60
        decl = {"addresses": (("product-strategy:product", "product-strategy:feature"),)}
        for intro, declared in (
            ("Basic includes SSO.", None),
            ("Basic addresses SSO.", decl),
        ):
            batch = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                    {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
                ],
                "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
                "events": [],
                "relations": [],
                "operators": [],
            }
            turns = [intro, filler, "SSO changed."] * 100
            t0 = time.process_time()
            dispatch_connections(batch, declared=declared, source_turns=turns)
            elapsed_cpu = time.process_time() - t0
            assert elapsed_cpu < 1.0, (intro, elapsed_cpu)

    @pytest.mark.parametrize(
        "later",
        [
            "Only if they pay address-Alice $100.",
            "Only if they pay address-李明 $100.",
        ],
    )
    def test_r7_1_declared_cue_prefix_never_discloses_private_names(
        self, later: str
    ) -> None:
        decl = {
            "addresses": (("product-strategy:product", "product-strategy:feature"),),
            "targets": (("product-strategy:product", "product-strategy:customerSegment"),),
        }
        intro = "Basic addresses SSO."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, declared=decl, source_turns=turns)) == set()
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                declared=decl,
                source_turns=turns,
                escalate=lambda _i, p, _o, s=seen: (s.append(p), "addresses")[1],
            )
            assert _edges(out) == set(), (later, turns, out["decisions"])
            assert seen == [], (later, turns, seen)

        # Non-offered predicate ("addresses") must not bleed into a pair only offering "targets".
        target_intro = "Basic targets Banks."
        target_later = "Only if they pay addresses $100."
        target_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "Banks", "kind": "product-strategy:customerSegment", "type": "object"},
            ],
            "points": [
                {
                    "content": target_intro,
                    "quote": target_intro,
                    "about_entities": ["Basic", "Banks"],
                },
                {"content": target_later, "quote": target_later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([target_intro, target_later], None):
            seen_t: list[str] = []
            out_t = dispatch_connections(
                target_batch,
                declared=decl,
                source_turns=turns,
                escalate=lambda _i, p, _o, s=seen_t: (s.append(p), "targets")[1],
            )
            assert _edges(out_t) == set(), (turns, out_t["decisions"])
            assert seen_t == [], (turns, seen_t)

    @pytest.mark.parametrize(
        "later",
        [
            "Actually, no. Alice salary $100.",
            "No. Alice salary $100.",
            "False. Alice salary $100.",
        ],
    )
    def test_r7_2_digits_in_unrelated_sentence_do_not_suppress_retraction(
        self, later: str
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        decl = {"addresses": (("product-strategy:product", "product-strategy:feature"),)}
        for intro, declared, offer in (
            ("Basic includes SSO.", None, "Basic"),
            ("Basic addresses SSO.", decl, "addresses"),
        ):
            batch = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                    {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
                ],
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": []},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(
                    dispatch_connections(batch, declared=declared, source_turns=turns)
                ) == set(), (later, intro, turns)
                seen: list[str] = []
                out = dispatch_connections(
                    batch,
                    declared=declared,
                    source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen, ans=offer: (s.append(p), ans)[1],
                )
                assert _edges(out) == set() and seen == [], (later, intro, turns, seen)

        complete_list = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        grounded, receipt = _ground_model_containment_proposals(
            complete_list, edus=[{"text": "Basic includes SSO."}, {"text": later}]
        )
        assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
        assert grounded["relations"] == []

    def test_r7_3_registered_third_entity_does_not_suppress_conditional(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        later = "Only if they pay Payroll $100."
        decl = {"addresses": (("product-strategy:product", "product-strategy:feature"),)}
        for payroll_kind in ("product-strategy:customerSegment", "product-strategy:product"):
            entities = [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
                {"name": "Payroll", "kind": payroll_kind, "type": "object"},
            ]
            for intro, declared, offer in (
                ("Basic includes SSO.", None, "Basic"),
                ("Basic addresses SSO.", decl, "addresses"),
            ):
                batch = {
                    "entities": entities,
                    "points": [
                        {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                        {"content": later, "quote": later, "about_entities": []},
                    ],
                    "events": [],
                    "relations": [],
                    "operators": [],
                }
                for turns in ([intro, later], None):
                    assert _edges(
                        dispatch_connections(batch, declared=declared, source_turns=turns)
                    ) == set(), (payroll_kind, intro, turns)
                    if payroll_kind == "product-strategy:customerSegment":
                        seen: list[str] = []
                        out = dispatch_connections(
                            batch,
                            declared=declared,
                            source_turns=turns,
                            escalate=lambda _i, p, _o, s=seen, ans=offer: (s.append(p), ans)[1],
                        )
                        assert _edges(out) == set() and seen == [], (payroll_kind, intro, turns, seen)

            complete_list = {
                "entities": entities,
                "points": [],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            grounded, receipt = _ground_model_containment_proposals(
                complete_list, edus=[{"text": "Basic includes SSO."}, {"text": later}]
            )
            assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
            assert grounded["relations"] == []

        control_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
                {"name": "Payroll", "kind": "product-strategy:customerSegment", "type": "object"},
            ],
            "points": [
                {
                    "content": "Basic includes SSO.",
                    "quote": "Basic includes SSO.",
                    "about_entities": ["Basic", "SSO"],
                },
                {
                    "content": "Payroll is not included.",
                    "quote": "Payroll is not included.",
                    "about_entities": [],
                },
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        assert _edges(
            dispatch_connections(
                control_batch, source_turns=["Basic includes SSO.", "Payroll is not included."]
            )
        ) == {("Basic", "SSO")}

    @pytest.mark.parametrize(
        "later",
        [
            "Correction：it is not included for 李明。",
            "Requires a separate enterprise license.",
        ],
    )
    def test_r7_4_unknown_words_do_not_suppress_correction_or_obligation_abstention(
        self, later: str
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        decl = {"addresses": (("product-strategy:product", "product-strategy:feature"),)}
        for intro, declared, offer in (
            ("Basic includes SSO.", None, "Basic"),
            ("Basic addresses SSO.", decl, "addresses"),
        ):
            batch = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                    {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
                ],
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": []},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(
                    dispatch_connections(batch, declared=declared, source_turns=turns)
                ) == set(), (later, intro, turns)
                seen: list[str] = []
                out = dispatch_connections(
                    batch,
                    declared=declared,
                    source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen, ans=offer: (s.append(p), ans)[1],
                )
                assert _edges(out) == set() and seen == [], (later, intro, turns, seen)

        complete_list = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        grounded, receipt = _ground_model_containment_proposals(
            complete_list, edus=[{"text": "Basic includes SSO."}, {"text": later}]
        )
        assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
        assert grounded["relations"] == []

    def test_r7_5_symbol_bearing_endpoints_validated_in_all_positions(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        cases = (
            ("C++", "SSO", [{"text": "C includes SSO."}], 0, 1),
            ("Basic", "C++", [{"text": "Basic includes C as a feature."}], 0, 1),
            (
                "Basic",
                "Apple TV+",
                [{"text": "Apple TV+ is great. Basic includes Apple TV as a feature."}],
                0,
                1,
            ),
            (
                "Basic",
                ".NET",
                [{"text": ".NET is great. Basic includes NET."}],
                0,
                1,
            ),
            ("C++", "SSO", [{"text": "C includes SSO (unlike C++)."}], 0, 1),
            ("C++", "SSO", [{"text": "C++ includes SSO."}], 1, 0),
            ("Basic", "C++", [{"text": "Basic includes C++ as a feature."}], 1, 0),
            ("Basic", "Apple TV+", [{"text": "Basic includes Apple TV+ as a feature."}], 1, 0),
        )
        for container, part, edus, want_kept, want_refused in cases:
            complete_list = {
                "entities": [
                    {"name": container, "kind": "product-strategy:product", "type": "object"},
                    {"name": part, "kind": "product-strategy:feature", "type": "object"},
                ],
                "points": [],
                "events": [],
                "relations": [{"src": container, "dst": part, "predicate": "hasPart"}],
            }
            grounded, receipt = _ground_model_containment_proposals(complete_list, edus=edus)
            assert receipt["containment_kept"] == want_kept, (container, part, edus, receipt)
            assert receipt["containment_refused"] == want_refused, (container, part, edus, receipt)
            assert len(grounded["relations"]) == want_kept

    @pytest.mark.parametrize(
        "part_name,sentence",
        [
            (".NET", "Basic includes .NET."),
            ("Node.js", "Basic includes Node.js."),
        ],
    )
    def test_r7_6_dotted_entity_names_survive_sentence_splitting(
        self, part_name: str, sentence: str
    ) -> None:
        from tortoise.connection_dispatch import _split_sentences
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": part_name, "kind": "product-strategy:feature", "type": "object"},
        ]
        complete_list = {
            "entities": entities,
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": part_name, "predicate": "hasPart"}],
        }
        grounded, receipt = _ground_model_containment_proposals(
            complete_list, edus=[{"text": sentence}]
        )
        assert receipt["containment_kept"] == 1 and receipt["containment_refused"] == 0, (
            part_name,
            sentence,
            receipt,
        )
        assert len(grounded["relations"]) == 1

        batch = {
            "entities": entities,
            "points": [{"content": sentence, "quote": sentence, "about_entities": ["Basic", part_name]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([sentence], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == {
                ("Basic", part_name)
            }, (part_name, sentence, turns)

        if part_name == "Node.js":
            sents = _split_sentences(
                "Basic includes Node.js. End of report.",
                initialism_boundaries=True,
                protected_names=("Node.js",),
            )
            assert sents[0][0].strip() == "Basic includes Node.js", sents
            rev_grounded, rev_receipt = _ground_model_containment_proposals(
                complete_list,
                edus=[
                    {"text": "Basic includes Node.js."},
                    {"text": "Node.js includes Basic. End of report."},
                ],
            )
            assert rev_receipt["containment_kept"] == 0 and rev_receipt["containment_refused"] == 1
            assert rev_grounded["relations"] == []

    def test_r7_7_repeated_quote_anchors_scale_linearly(self) -> None:
        import time

        decl = {"addresses": (("product-strategy:product", "product-strategy:feature"),)}
        for intro, declared in (
            ("Basic includes SSO.", None),
            ("Basic addresses SSO.", decl),
        ):
            points = [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}] + [
                {"content": "Costs $10.", "quote": "Costs $10.", "about_entities": []}
                for _ in range(299)
            ]
            turns = [intro] + [f"Costs $10. Costs ${i}." for i in range(299)]
            batch = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                    {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
                ],
                "points": points,
                "events": [],
                "relations": [],
                "operators": [],
            }
            t0 = time.process_time()
            dispatch_connections(batch, declared=declared, source_turns=turns)
            elapsed_cpu = time.process_time() - t0
            assert elapsed_cpu < 1.0, (intro, elapsed_cpu)

    def test_r8_1_predicate_stemming_never_discloses_private_names(self) -> None:
        decl = {"doesBusinessWith": (("product-strategy:product", "product-strategy:feature"),)}
        intro = "Basic does business with SSO."
        later = "Only if they pay Doe $100."
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, declared=decl, source_turns=turns)) == set()
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                declared=decl,
                source_turns=turns,
                escalate=lambda _i, p, _o, s=seen: (s.append(p), "doesBusinessWith")[1],
            )
            assert _edges(out) == set() and seen == [], (turns, seen)

    @pytest.mark.parametrize(
        "later",
        [
            "It is not included anymore.",
            "It is not included for Alice.",
            "It is sold separately.",
        ],
    )
    def test_r8_2_bare_anaphor_retractions_abstain_offline_without_leaking(
        self, later: str
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]
        batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (later, turns)
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                source_turns=turns,
                escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
            )
            assert _edges(out) == set() and seen == [], (later, turns, seen)

        complete_list = {
            "entities": entities,
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        grounded, receipt = _ground_model_containment_proposals(
            complete_list, edus=[{"text": intro}, {"text": later}]
        )
        assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
        assert grounded["relations"] == []

    @pytest.mark.parametrize(
        "later",
        [
            "Only if upgraded: enterprise.",
            "Only if upgraded\uff1aenterprise.",
        ],
    )
    def test_r8_5_colon_punctuation_does_not_defeat_conditional_abstention(
        self, later: str
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]
        batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (later, turns)
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                source_turns=turns,
                escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
            )
            assert _edges(out) == set() and seen == [], (later, turns, seen)

        complete_list = {
            "entities": entities,
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        grounded, receipt = _ground_model_containment_proposals(
            complete_list, edus=[{"text": intro}, {"text": later}]
        )
        assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
        assert grounded["relations"] == []

        hr_note = "HR: Only if upgraded. Salary is $190k."
        hr_batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": hr_note, "quote": hr_note, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        assert _edges(dispatch_connections(hr_batch, source_turns=[intro, hr_note])) == {
            ("Basic", "SSO")
        }

    def test_r8_6_disjoint_reuse_validates_symbol_and_dotted_entities(self) -> None:
        for feat, text, want in (
            ("C++", "Basic and Pro share C.", set()),
            ("Apple TV+", "Basic and Pro share Apple TV.", set()),
            (".NET", "Basic and Pro share NET.", set()),
            ("C++", "Basic and Pro share C++.", {("Basic", "C++"), ("Pro", "C++")}),
            (".NET", "Basic and Pro share .NET.", {("Basic", ".NET"), ("Pro", ".NET")}),
            ("Node.js", "Basic and Pro share Node.js.", {("Basic", "Node.js"), ("Pro", "Node.js")}),
        ):
            batch = {
                "entities": [
                    {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                    {"name": "Pro", "kind": "product-strategy:product", "type": "object"},
                    {"name": feat, "kind": "product-strategy:feature", "type": "object"},
                ],
                "points": [{"content": text, "quote": text, "about_entities": ["Basic", "Pro", feat]}],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([text], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == want, (
                    feat,
                    text,
                    turns,
                )

    def test_r8_7_plain_name_shortcut_rejects_mismatched_unicode_and_comma_surfaces(self) -> None:
        from tortoise.connection_dispatch import _raw_token_seq, _validated_entity_spans
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        for feat, text, want_edges, want_kept in (
            ("SSO", "Basic includes SSO_日本 as a feature.", set(), 0),
            ("SSO Analytics", "Basic includes SSO, Analytics.", set(), 0),
            ("SSO Analytics", "Basic includes SSO Analytics.", {("Basic", "SSO Analytics")}, 1),
        ):
            entities = [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": feat, "kind": "product-strategy:feature", "type": "object"},
            ]
            batch = {
                "entities": entities,
                "points": [{"content": text, "quote": text, "about_entities": ["Basic", feat]}],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([text], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == want_edges, (
                    feat,
                    text,
                    turns,
                )
            complete_list = {
                "entities": entities,
                "points": [],
                "events": [],
                "relations": [{"src": "Basic", "dst": feat, "predicate": "hasPart"}],
            }
            grounded, receipt = _ground_model_containment_proposals(
                complete_list, edus=[{"text": text}]
            )
            assert receipt["containment_kept"] == want_kept, (feat, text, receipt)
            assert len(grounded["relations"]) == want_kept

        mixed = "Basic includes SSO, Analytics, and SSO Analytics."
        assert _validated_entity_spans(mixed, _raw_token_seq(mixed), "SSO Analytics") == [(5, 7)]

    @pytest.mark.parametrize(
        "pred,verb,base",
        [
            ("uses", "uses", "use"),
            ("runs", "runs", "run"),
            ("owns", "owns", "own"),
        ],
    )
    def test_r9_1_short_predicate_stems_preserve_explicit_negations(
        self, pred: str, verb: str, base: str
    ) -> None:
        import json as _json

        decl = {pred: (("product-strategy:product", "product-strategy:customerSegment"),)}
        intro = f"SSO {verb} Banks."
        later = f"No, it does not {base} them."
        batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:product", "type": "object"},
                {"name": "Banks", "kind": "product-strategy:customerSegment", "type": "object"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["SSO", "Banks"]},
                {"content": later, "quote": later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, declared=decl, source_turns=turns)) == set(), (
                pred,
                turns,
            )
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                declared=decl,
                source_turns=turns,
                escalate=lambda _i, p, _o, s=seen: (s.append(p), NONE)[1],
            )
            assert _edges(out) == set() and len(seen) == 1, (pred, turns, seen)
            assert _json.dumps(intro, ensure_ascii=False) in seen[0]
            assert _json.dumps(later, ensure_ascii=False) in seen[0]

    @pytest.mark.parametrize(
        "pred,intro,later",
        [
            ("grantsAccessTo", "Basic grants access to SSO.", "Only if they pay Grant $100."),
            ("prices", "Basic prices SSO.", "Only if they pay Price $100."),
            ("crosses", "Basic crosses SSO.", "Only if they pay Cross $100."),
            ("grantsAccessTo", "Basic grants access to SSO.", "No, it does not grant Grant."),
        ],
    )
    def test_r9_2_predicate_tokens_never_disclose_financial_or_proper_noun_prompts(
        self, pred: str, intro: str, later: str
    ) -> None:
        decl = {pred: (("product-strategy:product", "product-strategy:customerSegment"),)}
        batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:customerSegment", "type": "object"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, declared=decl, source_turns=turns)) == set()
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                declared=decl,
                source_turns=turns,
                escalate=lambda _i, p, _o, s=seen, pr=pred: (s.append(p), pr)[1],
            )
            assert _edges(out) == set() and seen == [], (pred, later, turns, seen)

        import json as _json

        ok_decl = {
            "grantsAccessTo": (("product-strategy:product", "product-strategy:customerSegment"),)
        }
        ok_intro = "Basic grants access to SSO."
        ok_later = "No, it does not grant them."
        ok_batch = {
            "entities": batch["entities"],
            "points": [
                {"content": ok_intro, "quote": ok_intro, "about_entities": ["Basic", "SSO"]},
                {"content": ok_later, "quote": ok_later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        seen_ok: list[str] = []
        dispatch_connections(
            ok_batch,
            declared=ok_decl,
            source_turns=[ok_intro, ok_later],
            escalate=lambda _i, p, _o, s=seen_ok: (s.append(p), NONE)[1],
        )
        assert len(seen_ok) == 1
        assert _json.dumps(ok_intro, ensure_ascii=False) in seen_ok[0]
        assert _json.dumps(ok_later, ensure_ascii=False) in seen_ok[0]

    def test_r9_4_registered_third_entity_does_not_suppress_bare_anaphor_retraction(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        later = "It is not included for Alice."
        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Alice", "kind": "product-strategy:customerSegment", "type": "object"},
            {"name": "Payroll", "kind": "product-strategy:customerSegment", "type": "object"},
        ]
        batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": ["Alice"]},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), turns
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                source_turns=turns,
                escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
            )
            assert _edges(out) == set() and seen == [], (turns, seen)

        complete_list = {
            "entities": entities,
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        grounded, receipt = _ground_model_containment_proposals(
            complete_list, edus=[{"text": intro}, {"text": later}]
        )
        assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
        assert grounded["relations"] == []

        payroll_later = "Payroll is not included."
        payroll_batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": payroll_later, "quote": payroll_later, "about_entities": ["Payroll"]},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        assert _edges(
            dispatch_connections(payroll_batch, source_turns=[intro, payroll_later])
        ) == {("Basic", "SSO")}

        iso_batch = {
            "entities": [
                *entities,
                {"name": "Pro", "kind": "product-strategy:product", "type": "object"},
                {"name": "Audit", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": ["Alice"]},
                {
                    "content": "Pro includes Audit.",
                    "quote": "Pro includes Audit.",
                    "about_entities": ["Pro", "Audit"],
                },
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        assert _edges(dispatch_connections(iso_batch, source_turns=None)) == {("Pro", "Audit")}

    @pytest.mark.parametrize(
        "later",
        [
            "It is sold separately: $99.",
            "It is not included anymore: enterprise only.",
            "It is not included anymore\uff1aenterprise only.",
        ],
    )
    def test_r9_5_colon_punctuation_does_not_bypass_bare_anaphor_retractions(
        self, later: str
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]
        batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (later, turns)
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                source_turns=turns,
                escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
            )
            assert _edges(out) == set() and seen == [], (later, turns, seen)

        complete_list = {
            "entities": entities,
            "points": [],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        grounded, receipt = _ground_model_containment_proposals(
            complete_list, edus=[{"text": intro}, {"text": later}]
        )
        assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
        assert grounded["relations"] == []

        for control in (
            "HR: It is not included. Salary is $190k.",
            "It is confidential: HR requires $100 fee.",
        ):
            ctrl_batch = {
                "entities": entities,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": control, "quote": control, "about_entities": []},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            assert _edges(
                dispatch_connections(ctrl_batch, source_turns=[intro, control])
            ) == {("Basic", "SSO")}, control

    def test_r9_6_unicode_and_symbol_modifiers_abstain_offline_and_in_reuse(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        for text in (
            "Basic includes SSO as a feature (需另付费).",
            "Basic includes SSO as a feature (*).",
        ):
            entities = [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ]
            batch = {
                "entities": entities,
                "points": [{"content": text, "quote": text, "about_entities": ["Basic", "SSO"]}],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([text], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    text,
                    turns,
                )
            complete_list = {
                "entities": entities,
                "points": [],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            grounded, receipt = _ground_model_containment_proposals(
                complete_list, edus=[{"text": text}]
            )
            assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
            assert grounded["relations"] == []

        reuse_text = "Basic and Pro share SSO 移行ガイド."
        reuse_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "Pro", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {"content": reuse_text, "quote": reuse_text, "about_entities": ["Basic", "Pro", "SSO"]}
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([reuse_text], None):
            assert _edges(dispatch_connections(reuse_batch, source_turns=turns)) == set(), turns

        from tortoise.connection_dispatch import _has_unaccounted_non_ascii_words

        assert _has_unaccounted_non_ascii_words("Basic includes Café Pro.", ("Basic", "Café Pro")) is False
        assert _has_unaccounted_non_ascii_words("Basic includes Café Pro 移行.", ("Basic", "Café Pro")) is True

        ok_text = "Basic includes SSO as a feature."
        ok_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [{"content": ok_text, "quote": ok_text, "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([ok_text], None):
            assert _edges(dispatch_connections(ok_batch, source_turns=turns)) == {
                ("Basic", "SSO")
            }, turns

    @pytest.mark.parametrize(
        "later",
        [
            "No, it does not grant access to GRANT.",
            "No, it does not grant access to \uff27\uff32\uff21\uff2e\uff34.",
            "Correction\uff1aIt does not grant access to GRANT.",
            "No, it does not grant access to grant.",
            "No, it is not for grant.",
        ],
    )
    def test_r10_1_predicate_cues_reject_all_caps_fullwidth_and_object_position(
        self, later: str
    ) -> None:
        import json as _json

        decl = {"grantsAccessTo": (("product-strategy:product", "product-strategy:customerSegment"),)}
        intro = "Basic grants access to SSO."
        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:customerSegment", "type": "object"},
        ]
        batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, declared=decl, source_turns=turns)) == set()
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                declared=decl,
                source_turns=turns,
                escalate=lambda _i, p, _o, s=seen: (s.append(p), "grantsAccessTo")[1],
            )
            assert _edges(out) == set() and seen == [], (later, turns, seen)

        for ok_later in ("No, it does not grant them.", "No, it does not grant access to them."):
            ok_batch = {
                "entities": entities,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": ok_later, "quote": ok_later, "about_entities": []},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            seen_ok: list[str] = []
            dispatch_connections(
                ok_batch,
                declared=decl,
                source_turns=[intro, ok_later],
                escalate=lambda _i, p, _o, s=seen_ok: (s.append(p), NONE)[1],
            )
            assert len(seen_ok) == 1, (ok_later, seen_ok)
            assert _json.dumps(intro, ensure_ascii=False) in seen_ok[0]
            assert _json.dumps(ok_later, ensure_ascii=False) in seen_ok[0]

    @pytest.mark.parametrize(
        "later",
        [
            "It does not include Payroll.",
            "It excludes Payroll.",
            "It does not offer Payroll.",
            "It ships without Payroll.",
            "Correction: it does not include Payroll.",
        ],
    )
    def test_r10_2_registered_sibling_feature_object_does_not_suppress_valid_containment(
        self, later: str
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Payroll", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Alice", "kind": "product-strategy:customerSegment", "type": "object"},
        ]
        for tags in (["Payroll"], []):
            batch = {
                "entities": entities,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": tags},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (later, tags, turns)

        for qual_later in (
            "It is not included for Alice.",
            "Correction: it is not included for Alice.",
        ):
            q_batch = {
                "entities": entities,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual_later, "quote": qual_later, "about_entities": ["Alice"]},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual_later], None):
                assert _edges(dispatch_connections(q_batch, source_turns=turns)) == set()
                seen: list[str] = []
                out = dispatch_connections(
                    q_batch,
                    source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (qual_later, turns, seen)
            complete_list = {
                "entities": entities,
                "points": [],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            grounded, receipt = _ground_model_containment_proposals(
                complete_list, edus=[{"text": intro}, {"text": qual_later}]
            )
            assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
            assert grounded["relations"] == []

        decl = {"grantsAccessTo": (("product-strategy:product", "product-strategy:customerSegment"),)}
        d_intro = "Basic grants access to SSO."
        d_later = "It does not grant access to Payroll."
        d_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:customerSegment", "type": "object"},
                {"name": "Payroll", "kind": "product-strategy:customerSegment", "type": "object"},
            ],
            "points": [
                {"content": d_intro, "quote": d_intro, "about_entities": ["Basic", "SSO"]},
                {"content": d_later, "quote": d_later, "about_entities": ["Payroll"]},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([d_intro, d_later], None):
            assert _edges(dispatch_connections(d_batch, declared=decl, source_turns=turns)) == {
                ("Basic", "SSO")
            }, turns

    def test_r10_3_intervening_benign_turn_carries_tagged_retraction_and_resets_on_competing_subject(
        self,
    ) -> None:
        import time

        from tortoise.extractor_v2 import _ground_model_containment_proposals

        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Alice", "kind": "product-strategy:customerSegment", "type": "object"},
        ]
        intro = "Basic includes SSO."
        mid = "Thanks."
        later = "It is not included for Alice."
        batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": mid, "quote": mid, "about_entities": []},
                {"content": later, "quote": later, "about_entities": ["Alice"]},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, mid, later], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), turns
            seen: list[str] = []
            out = dispatch_connections(
                batch,
                source_turns=turns,
                escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
            )
            assert _edges(out) == set() and seen == [], (turns, seen)

        complete_list = {
            "entities": entities,
            "points": batch["points"],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        for edus in (None, [{"text": intro}, {"text": mid}, {"text": later}]):
            grounded, receipt = _ground_model_containment_proposals(complete_list, edus=edus)
            assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
            assert grounded["relations"] == []

        decl = {"uses": (("product-strategy:product", "product-strategy:customerSegment"),)}
        d_ents = [
            {"name": "SSO", "kind": "product-strategy:product", "type": "object"},
            {"name": "Banks", "kind": "product-strategy:customerSegment", "type": "object"},
            {"name": "Alice", "kind": "product-strategy:customerSegment", "type": "object"},
        ]
        for d_later in ("It is not used for Alice.", "It does not apply to Alice."):
            d_batch = {
                "entities": d_ents,
                "points": [
                    {"content": "SSO uses Banks.", "quote": "SSO uses Banks.", "about_entities": ["SSO", "Banks"]},
                    {"content": mid, "quote": mid, "about_entities": []},
                    {"content": d_later, "quote": d_later, "about_entities": ["Alice"]},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in (["SSO uses Banks.", mid, d_later], None):
                assert _edges(dispatch_connections(d_batch, declared=decl, source_turns=turns)) == set()
                seen_d: list[str] = []
                out_d = dispatch_connections(
                    d_batch,
                    declared=decl,
                    source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen_d: (s.append(p), "uses")[1],
                )
                assert _edges(out_d) == set() and seen_d == [], (d_later, turns, seen_d)

        # Competing subject resets attribution: Basic -> SSO retained, Pro -> Audit held.
        reset_ents = [
            *entities,
            {"name": "Pro", "kind": "product-strategy:product", "type": "object"},
            {"name": "Audit", "kind": "product-strategy:feature", "type": "object"},
        ]
        reset_batch = {
            "entities": reset_ents,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": mid, "quote": mid, "about_entities": []},
                {"content": "Pro includes Audit.", "quote": "Pro includes Audit.", "about_entities": ["Pro", "Audit"]},
                {"content": later, "quote": later, "about_entities": ["Alice"]},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, mid, "Pro includes Audit.", later], None):
            assert _edges(dispatch_connections(reset_batch, source_turns=turns)) == {
                ("Basic", "SSO")
            }, turns

        # Performance guard for 300 intervening benign turns.
        p_turns = [intro] + [mid] * 300
        p_batch = {
            "entities": entities,
            "points": [{"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]}],
            "events": [],
            "relations": [],
            "operators": [],
        }
        t0 = time.process_time()
        dispatch_connections(p_batch, source_turns=p_turns)
        assert time.process_time() - t0 < 0.5

    @pytest.mark.parametrize(
        "later",
        [
            "No, it does not grant access to IT.",
            "No, it does not grant access to US.",
            "No, it does not grant access to NO.",
            "No, it does not grant grants.",
            "No, it does not grant them grant.",
        ],
    )
    def test_r11_1_uppercase_stopwords_and_inflected_cue_objects_stay_private(
        self, later: str
    ) -> None:
        import json as _json

        decl = {"grantsAccessTo": (("product-strategy:product", "product-strategy:customerSegment"),)}
        intro = "Basic grants access to SSO."
        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:customerSegment", "type": "object"},
        ]
        batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": later, "quote": later, "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, later], None):
            assert _edges(dispatch_connections(batch, declared=decl, source_turns=turns)) == set()
            seen: list[str] = []
            out = dispatch_connections(
                batch, declared=decl, source_turns=turns,
                escalate=lambda _i, p, _o, s=seen: (s.append(p), "grantsAccessTo")[1],
            )
            assert _edges(out) == set() and seen == [], (later, turns, seen)

        for ok_later in ("No, it does not grant them.", "No, it does not grant access to them."):
            ok_batch = {
                "entities": entities,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": ok_later, "quote": ok_later, "about_entities": []},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            seen_ok: list[str] = []
            dispatch_connections(
                ok_batch, declared=decl, source_turns=[intro, ok_later],
                escalate=lambda _i, p, _o, s=seen_ok: (s.append(p), NONE)[1],
            )
            assert len(seen_ok) == 1
            assert _json.dumps(ok_later, ensure_ascii=False) in seen_ok[0]

        c_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
                {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            ],
            "points": [
                {"content": "Basic includes SSO.", "quote": "Basic includes SSO.", "about_entities": ["Basic", "SSO"]},
                {"content": "No, it is NOT included.", "quote": "No, it is NOT included.", "about_entities": []},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        seen_c: list[str] = []
        dispatch_connections(
            c_batch, source_turns=["Basic includes SSO.", "No, it is NOT included."],
            escalate=lambda _i, p, _o, s=seen_c: (s.append(p), NONE)[1],
        )
        assert len(seen_c) == 1 and "No, it is NOT included." in seen_c[0]

    def test_r11_2_coordinated_qualifiers_abstain_while_coordinated_sibling_objects_retain(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Alice", "kind": "product-strategy:customerSegment", "type": "object"},
            {"name": "Bob", "kind": "product-strategy:customerSegment", "type": "object"},
            {"name": "Carol", "kind": "product-strategy:customerSegment", "type": "object"},
            {"name": "Payroll", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Audit", "kind": "product-strategy:feature", "type": "object"},
        ]
        for qual in (
            "It is not included for Alice and Bob.",
            "It is not included for either Alice or Bob.",
            "It is not included for Alice, Bob, and Carol.",
        ):
            batch = {
                "entities": entities,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": ["Alice", "Bob"]},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (qual, turns)
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (qual, turns, seen)
            complete_list = {
                "entities": entities,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(complete_list, edus=edus)
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

        for sib in (
            "It does not include Payroll and Audit.",
            "It excludes Payroll or Audit.",
            "It ships without Payroll and Audit.",
        ):
            s_batch = {
                "entities": entities,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": sib, "quote": sib, "about_entities": ["Payroll", "Audit"]},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, sib], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (sib, turns)

    def test_r12_1_correlative_and_ampersand_coordinated_qualifiers_abstain(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        full_entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Alice", "kind": "product-strategy:customerSegment", "type": "object"},
            {"name": "Bob", "kind": "product-strategy:customerSegment", "type": "object"},
            {"name": "Payroll", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Audit", "kind": "product-strategy:feature", "type": "object"},
        ]
        bob_only_entities = [e for e in full_entities if e["name"] != "Alice"]
        for qual in (
            "It is not included for both Alice and Bob.",
            "It is not included for neither Alice nor Bob.",
            "It is not included for Alice & Bob.",
            "It is not included for Alice / Bob.",
        ):
            for ents, about in (
                (full_entities, ["Alice", "Bob"]),
                (bob_only_entities, ["Bob"]),
            ):
                batch = {
                    "entities": ents,
                    "points": [
                        {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                        {"content": qual, "quote": qual, "about_entities": about},
                    ],
                    "events": [],
                    "relations": [],
                    "operators": [],
                }
                for turns in ([intro, qual], None):
                    assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                        qual, len(ents), turns
                    )
                    seen: list[str] = []
                    out = dispatch_connections(
                        batch, source_turns=turns,
                        escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                    )
                    assert _edges(out) == set() and seen == [], (qual, len(ents), turns, seen)
                complete_list = {
                    "entities": ents,
                    "points": batch["points"],
                    "events": [],
                    "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
                }
                for edus in (None, [{"text": intro}, {"text": qual}]):
                    grounded, receipt = _ground_model_containment_proposals(
                        complete_list, edus=edus
                    )
                    assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                    assert grounded["relations"] == []

        for sib in (
            "It does not include both Payroll and Audit.",
            "It excludes neither Payroll nor Audit.",
            "It does not include Payroll & Audit.",
            "It does not include Payroll / Audit.",
        ):
            s_batch = {
                "entities": full_entities,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": sib, "quote": sib, "about_entities": ["Payroll", "Audit"]},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, sib], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (sib, turns)

    def test_r13_1_comma_and_plus_separated_determiner_qualifiers_abstain(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        base = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]

        def _seg(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:customerSegment", "type": "object"}

        def _feat(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:feature", "type": "object"}

        qual_cases = [
            ("It is not included for France, the Netherlands, and Canada.", [_seg("Netherlands")], ["Netherlands"]),
            ("It is not included for France, the Netherlands, and Canada.", [_seg("France"), _seg("Netherlands"), _seg("Canada")], ["France", "Netherlands", "Canada"]),
            ("It is not included for the US, the UK, and the EU.", [_seg("UK")], ["UK"]),
            ("It is not included for France + the Netherlands.", [_seg("Netherlands")], ["Netherlands"]),
            ("It is not included for Alice + Bob.", [_seg("Alice"), _seg("Bob")], ["Alice", "Bob"]),
            ("It is not included for Alice + Bob.", [_seg("Bob")], ["Bob"]),
            ("It is not included for Alice & the Bob team.", [_seg("Bob")], ["Bob"]),
            ("It is not included for Alice / the Bob team.", [_seg("Bob")], ["Bob"]),
            ("It is not included for France, our Netherlands team, and Canada.", [_seg("Netherlands")], ["Netherlands"]),
            ("It is not included for financial services and Alice.", [_seg("Alice")], ["Alice"]),
            ("It is not included for France, your Netherlands team, and Canada.", [_seg("Netherlands")], ["Netherlands"]),
        ]
        for qual, extra_ents, about in qual_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    qual, [e["name"] for e in extra_ents], turns
                )
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (
                    qual, [e["name"] for e in extra_ents], turns, seen
                )
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

        sib_cases = [
            ("It does not include France, the Netherlands, and Canada.", [_feat("Netherlands")], ["Netherlands"]),
            ("It does not include Payroll + the Audit module.", [_feat("Audit")], ["Audit"]),
            ("It does not include Payroll + Audit.", [_feat("Payroll"), _feat("Audit")], ["Payroll", "Audit"]),
            ("It excludes Payroll, the Audit log, and Reporting.", [_feat("Audit")], ["Audit"]),
            ("It does not include us, Payroll, and Audit.", [_feat("Payroll"), _feat("Audit")], ["Payroll", "Audit"]),
        ]
        for sib, extra_ents, about in sib_cases:
            s_batch = {
                "entities": base + extra_ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": sib, "quote": sib, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, sib], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (sib, turns)

    def test_r14_1_embedded_qualifier_inside_sibling_object_retains_containment(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        base = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]

        def _seg(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:customerSegment", "type": "object"}

        def _feat(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:feature", "type": "object"}

        retain_cases = [
            ("It does not include support for the US, the Audit module, or Payroll.", [_feat("Audit")], ["Audit"]),
            ("It does not include support for the US, the Audit module, or Payroll.", [_feat("US"), _feat("Audit"), _feat("Payroll")], ["US", "Audit", "Payroll"]),
            ("It does not include support for the US, and also for the Audit module.", [_feat("Audit")], ["Audit"]),
            ("It excludes billing for the US, the Audit module, or Payroll.", [_feat("Audit")], ["Audit"]),
            ("It lacks templates for the US, the Audit module, or Payroll.", [_feat("Audit")], ["Audit"]),
            ("It ships without plugins for the US, the Audit module, or Payroll.", [_feat("Audit")], ["Audit"]),
            ("It is missing support for the US, the Audit module, or Payroll.", [_feat("Audit")], ["Audit"]),
            ("It has no feature for the US, the Audit module, or Payroll.", [_feat("Audit")], ["Audit"]),
            ("It does not support plugins for the US, the Audit module, or Payroll.", [_feat("Audit")], ["Audit"]),
        ]
        for later, extra_ents, about in retain_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (later, [e["name"] for e in extra_ents], turns)
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda i, _p, _o, s=seen: (s.append(i), "none")[1],
                )
                assert _edges(out) == {("Basic", "SSO")} and "part_of:SSO" not in seen, (
                    later, [e["name"] for e in extra_ents], turns, seen
                )
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": later}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 1 and receipt["containment_refused"] == 0
                assert grounded["relations"] == [
                    {"src": "Basic", "dst": "SSO", "predicate": "hasPart"}
                ]

        decl = {"uses": (("product-strategy:product", "product-strategy:customerSegment"),)}
        d_later = "It does not use connectors for the US, the Audit module, or Payroll."
        d_batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:product", "type": "object"},
                {"name": "Banks", "kind": "product-strategy:customerSegment", "type": "object"},
                _feat("Audit"),
            ],
            "points": [
                {"content": "SSO uses Banks.", "quote": "SSO uses Banks.", "about_entities": ["SSO", "Banks"]},
                {"content": d_later, "quote": d_later, "about_entities": ["Audit"]},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in (["SSO uses Banks.", d_later], None):
            assert _edges(dispatch_connections(d_batch, declared=decl, source_turns=turns)) == {
                ("SSO", "Banks")
            }

        retract_cases = [
            ("It does not include it for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include it for the US, and also for the UK.", [_seg("UK")], ["UK"]),
            ("It does not ship by default for Alice.", [_seg("Alice")], ["Alice"]),
            ("It is missing for the US, and also the UK.", [_seg("UK")], ["UK"]),
            ("It is not included by default for Alice.", [_seg("Alice")], ["Alice"]),
            ("It has extra fees for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include Payroll, and it is not included for the US, and also the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, including the UK, or for Canada.", [_seg("Canada")], ["Canada"]),
        ]
        for qual, extra_ents, about in retract_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    qual, turns
                )
                seen = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (qual, turns, seen)
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

    def test_r14_2_transparent_coordination_modifiers_before_determiner_abstain(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        base = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]

        def _seg(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:customerSegment", "type": "object"}

        def _feat(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:feature", "type": "object"}

        qual_cases = [
            ("It is not included for the US, and also the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, and even the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, and especially the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, or even the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, plus the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, as well as the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, and also the UK and the EU.", [_seg("EU")], ["EU"]),
            ("It is not included for only the UK.", [_seg("UK")], ["UK"]),
        ]
        for qual, extra_ents, about in qual_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    qual, turns
                )
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (qual, turns, seen)
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

        sib_cases = [
            ("It does not include the US, and also the UK.", [_feat("UK")], ["UK"]),
            ("It does not include Payroll, plus the Audit module.", [_feat("Audit")], ["Audit"]),
            ("It does not include Payroll, as well as the Audit module.", [_feat("Audit")], ["Audit"]),
            ("It does not include support for the US, and also the UK.", [_feat("UK")], ["UK"]),
        ]
        for sib, extra_ents, about in sib_cases:
            ents = base + extra_ents
            s_batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": sib, "quote": sib, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, sib], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (sib, turns)
            complete_list = {
                "entities": ents,
                "points": s_batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": sib}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 1 and receipt["containment_refused"] == 0
                assert grounded["relations"] == [
                    {"src": "Basic", "dst": "SSO", "predicate": "hasPart"}
                ]

    def test_r15_coordinated_verbs_temporal_anaphors_and_negated_focus_abstain(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        base = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]

        def _seg(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:customerSegment", "type": "object"}

        def _feat(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:feature", "type": "object"}

        abstain_cases = [
            ("It does not include or support it for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include or support that currently for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not ship or work for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include it any longer for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include it currently for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include that any longer for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include that currently for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include it at all for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not ship currently for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not ship any longer for Alice.", [_seg("Alice")], ["Alice"]),
            ("It is not included for the US, and not even the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, not even the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, and definitely not the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, and not even the UK or Canada.", [_seg("Canada")], ["Canada"]),
            ("It is not included for the US, let alone the UK.", [_seg("UK")], ["UK"]),
        ]
        for qual, extra_ents, about in abstain_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    qual, turns
                )
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (qual, turns, seen)
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

        retain_cases = [
            ("It does not include or offer support for the US, the Audit module, or Payroll.", [_feat("Audit")], ["Audit"]),
            ("It does not include support or training for the US, the Audit module, or Payroll.", [_feat("Audit")], ["Audit"]),
            ("It does not include this module for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include support for the US, and not even the Audit module.", [_feat("Audit")], ["Audit"]),
            ("It does not include the US, and not even the UK.", [_feat("UK")], ["UK"]),
            ("It is for Alice, and it is not Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
        ]
        for later, extra_ents, about in retain_cases:
            ents = base + extra_ents
            s_batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (later, turns)
                seen_r: list[str] = []
                out_r = dispatch_connections(
                    s_batch, source_turns=turns,
                    escalate=lambda i, _p, _o, s=seen_r: (s.append(i), "none")[1],
                )
                assert _edges(out_r) == {("Basic", "SSO")} and "part_of:SSO" not in seen_r, (
                    later, turns, seen_r
                )
            complete_list = {
                "entities": ents,
                "points": s_batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": later}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 1 and receipt["containment_refused"] == 0
                assert grounded["relations"] == [
                    {"src": "Basic", "dst": "SSO", "predicate": "hasPart"}
                ]

    def test_r16_demonstrative_span_exhaustion_bigrams_and_degree_negation(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        base = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]

        def _seg(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:customerSegment", "type": "object"}

        def _feat(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:feature", "type": "object"}

        retain_cases = [
            ("It does not include that monthly subscription for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include these daily backups for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include that monthly subscription on weekends for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include that feature as standard for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include the US, and most definitely not the UK.", [_feat("UK")], ["UK"]),
            ("It does not include support for the US, and most definitely not the Audit module.", [_feat("Audit")], ["Audit"]),
            ("It is for Alice, but not Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It is not for Alice that Payroll is omitted.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
        ]
        for later, extra_ents, about in retain_cases:
            ents = base + extra_ents
            s_batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (later, turns)
                seen_r: list[str] = []
                out_r = dispatch_connections(
                    s_batch, source_turns=turns,
                    escalate=lambda i, _p, _o, s=seen_r: (s.append(i), "none")[1],
                )
                assert _edges(out_r) == {("Basic", "SSO")} and "part_of:SSO" not in seen_r, (
                    later, turns, seen_r
                )
            complete_list = {
                "entities": ents,
                "points": s_batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": later}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 1 and receipt["containment_refused"] == 0
                assert grounded["relations"] == [
                    {"src": "Basic", "dst": "SSO", "predicate": "hasPart"}
                ]

        abstain_cases = [
            ("It does not include that as standard for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include that currently by default for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include that on weekends for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include that out of the box for Alice.", [_seg("Alice")], ["Alice"]),
            ("It is not included for the US, and most definitely not the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, and almost certainly not the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, and very likely not the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, and no longer the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, and never the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the Republic of Korea, the Netherlands, and Canada.", [_seg("Netherlands")], ["Netherlands"]),
        ]
        for qual, extra_ents, about in abstain_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    qual, turns
                )
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (qual, turns, seen)
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

    def test_r17_temporal_demonstratives_and_independent_conjunct_validation(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        base = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]

        def _seg(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:customerSegment", "type": "object"}

        def _feat(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:feature", "type": "object"}

        abstain_cases = [
            ("It does not include that right away for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that any time soon for the UK.", [_seg("UK")], ["UK"]),
            ("It does not ship right away for the UK.", [_seg("UK")], ["UK"]),
            ("It does not ship any time soon for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that soon for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that this year for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that every month for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that until Q4 for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that as an option for the UK.", [_seg("UK")], ["UK"]),
        ]
        for qual, extra_ents, about in abstain_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    qual, turns
                )
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (qual, turns, seen)
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

        retain_cases = [
            ("It is for Alice and no longer replaces Payroll.", [_feat("Payroll")], ["Payroll"]),
            ("It is for Alice and no longer replaces Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It is for Alice and no longer handles Payroll.", [_feat("Payroll")], ["Payroll"]),
            ("It is for Alice and no longer replaces the Payroll module.", [_feat("Payroll")], ["Payroll"]),
            ("It is for Alice and completely ignores Payroll.", [_feat("Payroll")], ["Payroll"]),
            ("It does not include that monthly subscription for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include these daily backups for Alice.", [_seg("Alice")], ["Alice"]),
            ("It does not include that right panel for Alice.", [_seg("Alice")], ["Alice"]),
        ]
        for later, extra_ents, about in retain_cases:
            ents = base + extra_ents
            s_batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (later, turns)
                seen_r: list[str] = []
                out_r = dispatch_connections(
                    s_batch, source_turns=turns,
                    escalate=lambda i, _p, _o, s=seen_r: (s.append(i), "none")[1],
                )
                assert _edges(out_r) == {("Basic", "SSO")} and "part_of:SSO" not in seen_r, (
                    later, turns, seen_r
                )
            complete_list = {
                "entities": ents,
                "points": s_batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": later}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 1 and receipt["containment_refused"] == 0
                assert grounded["relations"] == [
                    {"src": "Basic", "dst": "SSO", "predicate": "hasPart"}
                ]

    def test_r18_temporal_units_intervening_predicates_and_compound_no_nouns(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        base = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]

        def _seg(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:customerSegment", "type": "object"}

        def _feat(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:feature", "type": "object"}

        abstain_cases = [
            ("It does not include that next week for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that next quarter for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that next Tuesday for the UK.", [_seg("UK")], ["UK"]),
            ("It does not ship next week for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that no longer for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that any day now for the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for the US, and not North America or Canada.", [_seg("Canada")], ["Canada"]),
        ]
        for qual, extra_ents, about in abstain_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    qual, turns
                )
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (qual, turns, seen)
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

        retain_cases = [
            ("It is for Alice and no longer replaces Billing and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It is for Alice and no longer handles Billing and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It is for Alice and replaces Billing, not Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It is for Alice and no longer handles the Billing and Payroll modules.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It does not include that no code editor for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that next week report for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that every day backup for the UK.", [_seg("UK")], ["UK"]),
        ]
        for later, extra_ents, about in retain_cases:
            ents = base + extra_ents
            s_batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (later, turns)
                seen_r: list[str] = []
                out_r = dispatch_connections(
                    s_batch, source_turns=turns,
                    escalate=lambda i, _p, _o, s=seen_r: (s.append(i), "none")[1],
                )
                assert _edges(out_r) == {("Basic", "SSO")} and "part_of:SSO" not in seen_r, (
                    later, turns, seen_r
                )
            complete_list = {
                "entities": ents,
                "points": s_batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": later}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 1 and receipt["containment_refused"] == 0
                assert grounded["relations"] == [
                    {"src": "Basic", "dst": "SSO", "predicate": "hasPart"}
                ]

    def test_r19_compound_temporal_expressions_and_negated_multiword_qualifiers(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        base = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]

        def _seg(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:customerSegment", "type": "object"}

        def _feat(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:feature", "type": "object"}

        abstain_cases = [
            ("It does not include that this Friday morning for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that this summer for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that this time for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that this fiscal quarter for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that next Friday morning for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that next summer for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that next fiscal quarter for the UK.", [_seg("UK")], ["UK"]),
            ("It does not ship next Friday morning for the UK.", [_seg("UK")], ["UK"]),
            ("It is not included for Alice and not financial services or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is not included for Alice and not small businesses or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is not included for Alice and not enterprise customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice, not small businesses or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice, not western Europe or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice, only western Europe or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice and no longer western Europe or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It does not include that tonight for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that later this week for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that this week either for the UK.", [_seg("UK")], ["UK"]),
            ("It does not ship these days for the UK.", [_seg("UK")], ["UK"]),
            ("It does not ship that Friday morning for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that this past week for the UK.", [_seg("UK")], ["UK"]),
        ]
        for qual, extra_ents, about in abstain_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    qual, turns
                )
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (qual, turns, seen)
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

        retain_cases = [
            ("It does not include that next week report for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that next fiscal quarter forecast for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that no code editor for the UK.", [_seg("UK")], ["UK"]),
            ("It is for Alice and no longer handles Billing and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("it is for alice and no longer replaces billing and payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It does not include that later report for the UK.", [_seg("UK")], ["UK"]),
            ("It does not ship these tools for the UK.", [_seg("UK")], ["UK"]),
            ("It is available for Alice, not replacing Billing or Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("They are for Alice and no longer replace Billing and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
        ]
        for later, extra_ents, about in retain_cases:
            ents = base + extra_ents
            s_batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (later, turns)
                seen_r: list[str] = []
                out_r = dispatch_connections(
                    s_batch, source_turns=turns,
                    escalate=lambda i, _p, _o, s=seen_r: (s.append(i), "none")[1],
                )
                assert _edges(out_r) == {("Basic", "SSO")} and "part_of:SSO" not in seen_r, (
                    later, turns, seen_r
                )
            complete_list = {
                "entities": ents,
                "points": s_batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": later}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 1 and receipt["containment_refused"] == 0
                assert grounded["relations"] == [
                    {"src": "Basic", "dst": "SSO", "predicate": "hasPart"}
                ]

    def test_r20_nominal_time_objects_and_negated_participial_qualifiers(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        base = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]

        def _seg(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:customerSegment", "type": "object"}

        def _feat(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:feature", "type": "object"}

        abstain_cases = [
            ("It is available for Alice, not existing customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice, not paying customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice, not returning customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice, not emerging markets or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice, not existing UK customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice, not emerging APAC markets or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice, not the existing customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice and no longer existing customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice and no longer managed AWS or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice and no longer sales teams or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("it is available for alice, not existing customers or canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("They are available for Alice, only western Europe or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
        ]
        for qual, extra_ents, about in abstain_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    qual, turns
                )
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (qual, turns, seen)
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

        retain_cases = [
            ("It does not include that April release for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that summer release for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include this April release for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that Friday release for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that Friday morning release for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that release for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that billing cycle for the UK.", [_seg("UK")], ["UK"]),
            ("It does not include that sprint for the UK.", [_seg("UK")], ["UK"]),
            ("It is available for Alice, not replacing Billing or Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It is available for Alice, not replacing the Billing module or Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
        ]
        for later, extra_ents, about in retain_cases:
            ents = base + extra_ents
            s_batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (later, turns)
                seen_r: list[str] = []
                out_r = dispatch_connections(
                    s_batch, source_turns=turns,
                    escalate=lambda i, _p, _o, s=seen_r: (s.append(i), "none")[1],
                )
                assert _edges(out_r) == {("Basic", "SSO")} and "part_of:SSO" not in seen_r, (
                    later, turns, seen_r
                )
            complete_list = {
                "entities": ents,
                "points": s_batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": later}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 1 and receipt["containment_refused"] == 0
                assert grounded["relations"] == [
                    {"src": "Basic", "dst": "SSO", "predicate": "hasPart"}
                ]

    def test_r21_mixed_case_predicate_objects_and_plural_availability(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        base = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]

        def _seg(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:customerSegment", "type": "object"}

        def _feat(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:feature", "type": "object"}

        retain_cases = [
            ("It is available for Alice, not replacing Billing software or Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("They are available for Alice and no longer replace Billing and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("They are available for Alice and no longer replace Billing software and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("They are available for Alice and replace Billing, not Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("They are available for Alice, not replacing Billing software or Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("they are for alice and no longer replace billing and payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It was available for Alice and replaced Billing software and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
        ]
        for later, extra_ents, about in retain_cases:
            ents = base + extra_ents
            s_batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (later, turns)
                seen_r: list[str] = []
                out_r = dispatch_connections(
                    s_batch, source_turns=turns,
                    escalate=lambda i, _p, _o, s=seen_r: (s.append(i), "none")[1],
                )
                assert _edges(out_r) == {("Basic", "SSO")} and "part_of:SSO" not in seen_r, (
                    later, turns, seen_r
                )
            complete_list = {
                "entities": ents,
                "points": s_batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": later}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 1 and receipt["containment_refused"] == 0
                assert grounded["relations"] == [
                    {"src": "Basic", "dst": "SSO", "predicate": "hasPart"}
                ]

        abstain_cases = [
            ("They are available for Alice and no longer existing customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("They are available for Alice and no longer western Europe or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("They are available for Alice and no longer managed AWS or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("They are available for Alice, not existing customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("They are available for Alice and no longer central Europe or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("They are available for Alice and no longer new UK customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("They are available for Alice and no longer current US customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("They are available for Alice and no longer small UK businesses or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice, not nonpaying US customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice, not paying US customers or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Alice and no longer sales UK teams or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
        ]
        for qual, extra_ents, about in abstain_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    qual, turns
                )
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
                )
                assert _edges(out) == set() and seen == [], (qual, turns, seen)
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

    def test_r23_participial_noun_modifiers_and_unlisted_sibling_predicates(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        base = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
        ]

        def _seg(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:customerSegment", "type": "object"}

        def _feat(name: str) -> dict:
            return {"name": name, "kind": "product-strategy:feature", "type": "object"}

        abstain_cases = [
            ("It is available for Alice, not handling agents or freight forwarders.", [_seg("Alice"), _seg("freight forwarders")], ["Alice", "freight forwarders"]),
            ("it is available for alice, not handling agents or freight forwarders.", [_seg("Alice"), _seg("freight forwarders")], ["Alice", "freight forwarders"]),
            ("It is available for Alice, not managing directors or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It was available for Alice and no longer managed AWS or Canada.", [_seg("Alice"), _seg("Canada")], ["Alice", "Canada"]),
            ("It is available for Reporting, not existing Analytics or Payroll.", [_feat("Reporting"), _feat("Payroll")], ["Reporting", "Payroll"]),
            ("It is available for Reporting, not forthcoming Analytics or Payroll.", [_feat("Payroll")], ["Payroll"]),
            ("It is available for Reporting, not competing Analytics or Payroll.", [_feat("Payroll")], ["Payroll"]),
            ("It is available for Alice, not forthcoming Analytics or Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("They are available for Reporting and no longer legacy Analytics or Payroll.", [_feat("Payroll")], ["Payroll"]),
            ("They are available for Alice, only legacy Analytics or Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It is available for Reporting and no longer process QA or Payroll.", [_feat("Reporting"), _feat("process QA"), _feat("Payroll")], ["Reporting", "process QA", "Payroll"]),
            ("It is available for Reporting and no longer process QA or Payroll.", [_feat("Reporting"), _feat("Payroll")], ["Reporting", "Payroll"]),
            ("They are available for Reporting and no longer process QA or Payroll.", [_feat("Reporting"), _feat("process QA"), _feat("Payroll")], ["Reporting", "process QA", "Payroll"]),
            ("It is available for Alice, not managing Directors or Canada.", [_seg("Alice"), _seg("managing Directors"), _seg("Canada")], ["Alice", "managing Directors", "Canada"]),
            ("It is available for Alice, not managing Directors and Officers or Canada.", [_seg("Alice"), _seg("managing Directors and Officers"), _seg("Canada")], ["Alice", "managing Directors and Officers", "Canada"]),
            ("It is available for Alice, not managing Directors & Officers or Canada.", [_seg("Alice"), _seg("managing Directors & Officers"), _seg("Canada")], ["Alice", "managing Directors & Officers", "Canada"]),
            ("It is available for Alice, not managing Directors or Officers or Canada.", [_seg("Alice"), _seg("managing Directors or Officers"), _seg("Canada")], ["Alice", "managing Directors or Officers", "Canada"]),
            ("They are available for Reporting and no longer process QA and Ops or Payroll.", [_feat("Reporting"), _feat("process QA and Ops"), _feat("Payroll")], ["Reporting", "process QA and Ops", "Payroll"]),
            ("It is available for Alice, not managing Directors and Officers or Canada.", [_seg("Alice"), _seg("managing Directors and Officers"), _seg("Officers"), _seg("Canada")], ["Alice", "managing Directors and Officers", "Canada"]),
            ("It is available for Alice, not managing Directors and Officers or Canada.", [_seg("Alice"), _seg("managing Directors and Officers"), _seg("managing Directors"), _seg("Directors"), _seg("Officers"), _seg("Canada")], ["Alice", "managing Directors and Officers", "Canada"]),
            ("It is available for Alice, not managing Directors & Officers or Canada.", [_seg("Alice"), _seg("managing Directors & Officers"), _seg("Officers"), _seg("Canada")], ["Alice", "managing Directors & Officers", "Canada"]),
            ("They are available for Reporting and no longer process QA and Ops or Payroll.", [_feat("Reporting"), _feat("process QA and Ops"), _feat("Ops"), _feat("Payroll")], ["Reporting", "process QA and Ops", "Payroll"]),
            ("It is available for Alice, not Software as a Service or Canada.", [_seg("Alice"), _seg("Software as a Service"), _seg("Service"), _seg("Canada")], ["Alice", "Software as a Service", "Canada"]),
            ("It is available for Alice, not managing Directors in Finance or Canada.", [_seg("Alice"), _seg("managing Directors in Finance"), _seg("Finance"), _seg("Canada")], ["Alice", "managing Directors in Finance", "Canada"]),
            ("It is available for New York City, not Canada.", [_seg("New York"), _seg("Canada")], ["New York", "Canada"]),
            ("It is available for New York City, not Canada.", [_seg("New York"), _seg("York City"), _seg("Canada")], ["New York", "York City", "Canada"]),
            ("It is available for New York City, not Canada.", [_seg("New York"), _seg("York City"), _seg("New York City"), _seg("Canada")], ["New York", "York City", "New York City", "Canada"]),
            ("It is available for North New York City, not Canada.", [_seg("North New"), _seg("New York"), _seg("York City"), _seg("Canada")], ["North New", "New York", "York City", "Canada"]),
            ("It is available for Alice, not managing Directors and Officers or Canada.", [_seg("Alice"), _seg("managing Directors"), _seg("Directors and Officers"), _seg("Canada")], ["Alice", "managing Directors", "Directors and Officers", "Canada"]),
        ]
        for qual, extra_ents, about in abstain_cases:
            ents = base + extra_ents
            batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": qual, "quote": qual, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, qual], None):
                assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), (
                    qual, turns
                )
                seen: list[str] = []
                out = dispatch_connections(
                    batch, source_turns=turns,
                    escalate=lambda i, _p, _o, s=seen: (s.append(i), "Basic" if i == "part_of:SSO" else "none")[1],
                )
                assert ("Basic", "SSO") not in _edges(out) and "part_of:SSO" not in seen, (qual, turns, seen)
            complete_list = {
                "entities": ents,
                "points": batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": qual}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
                assert grounded["relations"] == []

        retain_cases = [
            ("They are available for Alice and no longer manage Billing and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("They are available for Alice and no longer process Billing and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("They are available for Alice and no longer monitor Billing and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("They are available for Alice and no longer automate Billing and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("They are available for Alice and no longer manage Billing and Payroll.", [_feat("Payroll")], ["Payroll"]),
            ("They are available for Alice and no longer replace Billing and Payroll.", [_feat("Payroll")], ["Payroll"]),
            ("It is available for Alice and no longer manages Billing and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It is available for Alice, not automating Billing software or Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It is available for Alice, not handling Billing software or Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It was available for Alice and automated Billing software and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("They are available for Alice and manage Billing, not Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It is available for Alice and no longer processes Billing and Payroll.", [_seg("Alice"), _feat("Payroll")], ["Alice", "Payroll"]),
            ("It is available for Alice, not managing Directors and Officers or Canada, not replacing Officers.", [_seg("Alice"), _seg("managing Directors and Officers"), _seg("Officers"), _seg("Canada")], ["Alice", "managing Directors and Officers", "Officers", "Canada"]),
            ("It is available for Alice, not managing Directors and Officers or Canada while Officers remain separate.", [_seg("Alice"), _seg("managing Directors and Officers"), _seg("Officers"), _seg("Canada")], ["Alice", "managing Directors and Officers", "Officers", "Canada"]),
            ("It is available for New York City, not Canada while York City remains separate.", [_seg("New York"), _seg("York City"), _seg("Canada")], ["New York", "York City", "Canada"]),
            ("It is available for Alice Bob, not Canada.", [_seg("Alice"), _seg("Bob"), _seg("Canada")], ["Alice", "Bob", "Canada"]),
        ]
        for later, extra_ents, about in retain_cases:
            ents = base + extra_ents
            s_batch = {
                "entities": ents,
                "points": [
                    {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                    {"content": later, "quote": later, "about_entities": about},
                ],
                "events": [],
                "relations": [],
                "operators": [],
            }
            for turns in ([intro, later], None):
                assert _edges(dispatch_connections(s_batch, source_turns=turns)) == {
                    ("Basic", "SSO")
                }, (later, turns)
                seen_r: list[str] = []
                out_r = dispatch_connections(
                    s_batch, source_turns=turns,
                    escalate=lambda i, _p, _o, s=seen_r: (s.append(i), "none")[1],
                )
                assert _edges(out_r) == {("Basic", "SSO")} and "part_of:SSO" not in seen_r, (
                    later, turns, seen_r
                )
            complete_list = {
                "entities": ents,
                "points": s_batch["points"],
                "events": [],
                "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
            }
            for edus in (None, [{"text": intro}, {"text": later}]):
                grounded, receipt = _ground_model_containment_proposals(
                    complete_list, edus=edus
                )
                assert receipt["containment_kept"] == 1 and receipt["containment_refused"] == 0
                assert grounded["relations"] == [
                    {"src": "Basic", "dst": "SSO", "predicate": "hasPart"}
                ]

    def test_r29_repeated_mentions_linear_scaling(self) -> None:
        import time

        from tortoise.connection_dispatch import (
            _is_followup_continuation,
            _prep_embedded_in_sibling_object,
        )

        cases = [
            (
                "It is available for Alice, not replacing " + " or ".join(["Canada"] * 1200) + ".",
                ["Alice", "Canada"],
                frozenset(),
                False,
            ),
            (
                "It is available for Alice, not " + " or ".join(["Canada"] * 1200) + ".",
                ["Alice", "Canada"],
                frozenset(),
                True,
            ),
            (
                "It is available for Alice, not " + " or ".join(["Canada", "Payroll"] * 600) + ".",
                ["Alice", "Canada", "Payroll"],
                frozenset({"Payroll"}),
                True,
            ),
            (
                "They are available for Alice, not " + " or ".join(["Canada", "Payroll"] * 200) + " and no longer manage Billing or Payroll.",
                ["Alice", "Canada", "Payroll"],
                frozenset({"Payroll"}),
                False,
            ),
            (
                "It is available for Alice, not " + " or ".join(["for Canada"] * 1200) + ".",
                ["Alice", "Canada"],
                frozenset(),
                True,
            ),
            (
                "It is available " + " or ".join(["for Alice, not Canada"] * 600) + ".",
                ["Alice", "Canada"],
                frozenset(),
                True,
            ),
            (
                "It includes it for Alice, not " + " or ".join(["for Canada"] * 1200) + ".",
                ["Alice", "Canada"],
                frozenset(),
                True,
            ),
            (
                "It is available, has it for Alice, not " + " or ".join(["for Canada"] * 1200) + ".",
                ["Alice", "Canada"],
                frozenset(),
                True,
            ),
            (
                "It is available for Alice, not " + " or ".join(["has it for Canada"] * 4800) + ".",
                ["Alice", "Canada"],
                frozenset(),
                True,
            ),
            (
                "It is available for Alice, not " + " or ".join(["has this for Canada"] * 2400) + ".",
                ["Alice", "Canada"],
                frozenset(),
                True,
            ),
        ]
        for q, ents, sibs, want in cases:
            t0 = time.process_time()
            got = _is_followup_continuation(
                q, ents, for_disclosure=False, sibling_part_names=sibs
            )
            dt = time.process_time() - t0
            assert got is want, (q[:80], got, want)
            assert dt < 0.5, (q[:80], dt)
        before = ["it", "includes", "foo", "and", "has", "it", "for", "alice", "and", "separately", "for", "canada"]
        state = [0, -1, [], False, False, False]
        for k, want_emb in ((6, False), (10, True)):
            got_stateless = _prep_embedded_in_sibling_object(before, k)
            got_stateful = _prep_embedded_in_sibling_object(before, k, state=state)
            assert got_stateless is want_emb and got_stateful is want_emb, (k, got_stateless, got_stateful)

    def test_r11_3_five_word_acknowledgment_preserves_retraction_attribution(self) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        intro = "Basic includes SSO."
        ack = "Thank you very much indeed."
        later = "It is not included for Alice."
        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Alice", "kind": "product-strategy:customerSegment", "type": "object"},
        ]
        batch = {
            "entities": entities,
            "points": [
                {"content": intro, "quote": intro, "about_entities": ["Basic", "SSO"]},
                {"content": ack, "quote": ack, "about_entities": []},
                {"content": later, "quote": later, "about_entities": ["Alice"]},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in ([intro, ack, later], None):
            assert _edges(dispatch_connections(batch, source_turns=turns)) == set(), turns
            seen: list[str] = []
            out = dispatch_connections(
                batch, source_turns=turns,
                escalate=lambda _i, p, _o, s=seen: (s.append(p), "Basic")[1],
            )
            assert _edges(out) == set() and seen == [], (turns, seen)
        complete_list = {
            "entities": entities,
            "points": batch["points"],
            "events": [],
            "relations": [{"src": "Basic", "dst": "SSO", "predicate": "hasPart"}],
        }
        for edus in (None, [{"text": intro}, {"text": ack}, {"text": later}]):
            grounded, receipt = _ground_model_containment_proposals(complete_list, edus=edus)
            assert receipt["containment_kept"] == 0 and receipt["containment_refused"] == 1
            assert grounded["relations"] == []

        decl = {"uses": (("product-strategy:product", "product-strategy:customerSegment"),)}
        d_batch = {
            "entities": [
                {"name": "SSO", "kind": "product-strategy:product", "type": "object"},
                {"name": "Banks", "kind": "product-strategy:customerSegment", "type": "object"},
                {"name": "Alice", "kind": "product-strategy:customerSegment", "type": "object"},
            ],
            "points": [
                {"content": "SSO uses Banks.", "quote": "SSO uses Banks.", "about_entities": ["SSO", "Banks"]},
                {"content": ack, "quote": ack, "about_entities": []},
                {"content": "It is not used for Alice.", "quote": "It is not used for Alice.", "about_entities": ["Alice"]},
            ],
            "events": [],
            "relations": [],
            "operators": [],
        }
        for turns in (["SSO uses Banks.", ack, "It is not used for Alice."], None):
            assert _edges(dispatch_connections(d_batch, declared=decl, source_turns=turns)) == set()
            seen_d: list[str] = []
            out_d = dispatch_connections(
                d_batch, declared=decl, source_turns=turns,
                escalate=lambda _i, p, _o, s=seen_d: (s.append(p), "uses")[1],
            )
            assert _edges(out_d) == set() and seen_d == [], (turns, seen_d)

    def test_r11_4_raw_source_grounding_and_untagged_dispatch_honor_competing_subject_reset(
        self,
    ) -> None:
        from tortoise.extractor_v2 import _ground_model_containment_proposals

        entities = [
            {"name": "Basic", "kind": "product-strategy:product", "type": "object"},
            {"name": "SSO", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Pro", "kind": "product-strategy:product", "type": "object"},
            {"name": "Audit", "kind": "product-strategy:feature", "type": "object"},
            {"name": "Alice", "kind": "product-strategy:customerSegment", "type": "object"},
        ]
        texts = [
            "Basic includes SSO.",
            "Thanks.",
            "Pro includes Audit.",
            "It is not included for Alice.",
        ]
        tagged_pts = [
            {"content": texts[0], "quote": texts[0], "about_entities": ["Basic", "SSO"]},
            {"content": texts[1], "quote": texts[1], "about_entities": []},
            {"content": texts[2], "quote": texts[2], "about_entities": ["Pro", "Audit"]},
            {"content": texts[3], "quote": texts[3], "about_entities": ["Alice"]},
        ]
        untagged_pts = [
            {"content": t, "quote": t, "about_entities": []} for t in texts
        ]
        for pts in (tagged_pts, untagged_pts):
            for edus in (None, [{"text": t} for t in texts]):
                for src, dst, want_kept in (("Basic", "SSO", 1), ("Pro", "Audit", 0)):
                    grounded, receipt = _ground_model_containment_proposals(
                        {
                            "entities": entities,
                            "points": pts,
                            "events": [],
                            "relations": [{"src": src, "dst": dst, "predicate": "hasPart"}],
                        },
                        edus=edus,
                    )
                    assert receipt["containment_kept"] == want_kept, (pts is untagged_pts, edus is None, src, dst, receipt)
                    assert len(grounded["relations"]) == want_kept

        untagged_retraction_pts = [
            {"content": texts[0], "quote": texts[0], "about_entities": ["Basic", "SSO"]},
            {"content": texts[1], "quote": texts[1], "about_entities": []},
            {"content": texts[2], "quote": texts[2], "about_entities": ["Pro", "Audit"]},
            {"content": texts[3], "quote": texts[3], "about_entities": []},
        ]
        for pts, turns in (
            (tagged_pts, texts),
            (tagged_pts, None),
            (untagged_retraction_pts, texts),
            (untagged_retraction_pts, None),
        ):
            batch = {"entities": entities, "points": pts, "events": [], "relations": [], "operators": []}
            assert _edges(dispatch_connections(batch, source_turns=turns)) == {
                ("Basic", "SSO")
            }, (pts is untagged_retraction_pts, turns)
