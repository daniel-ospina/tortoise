"""#14924 — incompatibility UNDER CONSTRAINTS, and why a mitigation is never a NAND.

Each test pins one row of the issue's decision table, and each one fails on the tree
before this change for a stated reason. The arithmetic leg is tested as arithmetic
(the sum is computed, never judged); the write gate is tested as the single place
that decides what may land; and the pack seam is tested as a DECLARATION that a new
pack can extend with no code change.
"""
from __future__ import annotations

import pytest

from tortoise.connection_dispatch import (
    NLI_CONSTRAINT,
    NLI_CONTRADICTION,
    held_pairs,
    nand_candidates,
    question_scope,
    triage_pairs,
    writes_nand,
)
from tortoise.constraint_incompatibility import (
    SHARE_OF_ONE_WHOLE,
    check_pair,
    extract_quantities,
    period_tokens,
)
from tortoise.declared_constraints import (
    ConstraintSpec,
    declared_constraints,
    slot_cardinality,
    validate_constraint_rows,
)

CAPACITY = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                          bound=20, unit="seat",
                          capacity_by_unit={"person": "seat"})
SUMBOUND = ConstraintSpec(id="allocation-targets", kind="sumBound",
                          on="portfolio:allocationTarget", bound=100, unit="pct",
                          comparator="<=", scope=("period",))
PICK = ConstraintSpec(id="one-pick", kind="singleOwner", on="decision:pick")


def _batch(a: str, b: str, *, entities=(("acme",), ("acme",))) -> dict:
    return {
        "points": [
            {"content": a, "about_entities": list(entities[0])},
            {"content": b, "about_entities": list(entities[1])},
        ],
        "events": [],
        "entities": [{"name": n, "kind": ""} for pair in entities for n in pair],
        "operators": [],
        "relations": [],
    }


# ── T-NAND-2: the quantitative class is COMPUTED, and names its constraint ──
class TestTheNumbersDecide:
    def test_two_shares_of_one_budget_cannot_both_be_spent(self) -> None:
        """T-NAND-2 — the owner's example. The two sentences share no disagreement in
        wording; 130 % of one budget is the whole evidence."""
        verdict = check_pair("Fund A takes 60% of the 2027 budget.",
                             "Fund B takes 70% of the 2027 budget.")
        assert verdict is not None
        assert verdict.constraint_id == SHARE_OF_ONE_WHOLE
        assert "130%" in verdict.expression, verdict.expression
        # the arithmetic is in the string, so a reader can check it without the code
        assert "60" in verdict.expression and "70" in verdict.expression

    def test_a_declared_capacity_is_exceeded_by_demand_in_another_unit(self) -> None:
        """The licence case: 20 seats, 25 people, no shared wording and no sentence
        that says so. The unit mapping is DECLARED, never inferred."""
        verdict = check_pair("The vendor licence is 20 seats.",
                             "Twenty-five people need access to the tool.",
                             constraints=[CAPACITY])
        assert verdict is not None
        assert verdict.kind == "capacity"
        assert "25" in verdict.expression and "20" in verdict.expression

    def test_a_declared_bound_applies_when_the_text_states_no_number(self) -> None:
        """The pack supplies the ceiling, the text supplies the demand — which is why
        the bound belongs to the declaration and not to the sentence."""
        assert check_pair("The licence.", "Twenty-five people need access.",
                          constraints=[CAPACITY]) is not None

    def test_a_whole_draw_is_an_exact_share(self) -> None:
        """"consumes the whole X" is all of X. Two whole draws of one pool collide."""
        verdict = check_pair("The onboarding programme consumes the whole L&D budget.",
                             "The certification drive consumes the whole L&D budget.")
        assert verdict is not None and "200%" in verdict.expression

    # ── T-NAND-2b / 2c: the leg's own defect families, pinned ──────────────
    def test_two_different_periods_never_add(self) -> None:
        """T-NAND-2b — Q1 and Q2 share a year and nothing else. A year is not a
        reconciliation, which is the bug the first draft of this leg had."""
        assert check_pair("Fund A takes 60% of the 2027 budget in Q1.",
                          "Fund B takes 70% of the 2027 budget in Q2.") is None

    def test_a_scoped_claim_against_an_unscoped_one_abstains(self) -> None:
        """We do not know the unscoped claim is about that period, and reading it as
        if it were is how a share is added to one it was never measured against."""
        assert check_pair("Fund A takes 60% of the budget.",
                          "Fund B takes 70% of the 2027 budget in Q2.") is None

    def test_two_different_units_abstain(self) -> None:
        """T-NAND-2c — pounds against a percentage has no arithmetic, and a conversion
        table would be a second semantics with its own bug class."""
        assert check_pair("Fund A takes 40000 GBP of the budget.",
                          "Fund B takes 60% of the budget.") is None

    def test_two_different_pools_abstain(self) -> None:
        assert check_pair("Fund A takes 60% of the budget.",
                          "Fund B takes 70% of the headcount.") is None

    def test_a_sum_under_the_bound_is_not_a_conflict(self) -> None:
        assert check_pair("Fund A takes 40% of the budget.",
                          "Fund B takes 50% of the budget.") is None

    def test_quantities_are_exact_and_typed(self) -> None:
        """No floats: ``Fraction`` in, or the leg abstains. A float sum is how a
        resource check becomes a coin flip."""
        found = extract_quantities("There are 20 seats and 60% of the budget.")
        units = {q.unit for q in found}
        assert "seat" in units and "pct:budget" in units
        assert all(q.value.denominator == 1 for q in found)

    def test_a_period_is_read_as_a_set(self) -> None:
        assert period_tokens("revenue in Q1 2026") == frozenset({"q1", "2026"})

    def test_number_words_are_digitised_and_vague_amounts_are_not(self) -> None:
        assert extract_quantities("twenty-five people")[0].value == 25
        # ⛔ "a couple of dozen" is not a number this module may invent
        assert extract_quantities("a couple of dozen people") == []


# ── the ONE write gate (decision-table rows 1, 2 and 5) ────────────────────
class TestTheWriteGate:
    def test_a_stated_contradiction_may_write(self) -> None:
        assert writes_nand({"verdict": NLI_CONTRADICTION}) is True

    def test_a_constraint_verdict_must_name_its_constraint(self) -> None:
        """Class (d) is defined as *"valid when the constraint set makes both
        unsatisfiable; must record WHICH constraint"* — an unnamed one is not class
        (d) and must not be written as if it were."""
        assert writes_nand({"verdict": NLI_CONSTRAINT}) is False
        assert writes_nand({"verdict": NLI_CONSTRAINT,
                            "constraint": {"constraint": ""}}) is False
        assert writes_nand({"verdict": NLI_CONSTRAINT,
                            "constraint": {"constraint": SHARE_OF_ONE_WHOLE}}) is True

    @pytest.mark.parametrize("verdict", ["held", "neutral", "entailment", ""])
    def test_nothing_else_may_write(self, verdict: str) -> None:
        """Row 5: a `held` verdict is not a gate on the write — it IS the gate."""
        assert writes_nand({"verdict": verdict}) is False

    def test_held_pairs_names_the_pairs_the_triage_declined(self) -> None:
        pairs = held_pairs([{"verdict": "held", "a": "A", "b": "B"},
                            {"verdict": NLI_CONTRADICTION, "a": "C", "b": "D"}])
        assert frozenset(("A", "B")) in pairs
        assert frozenset(("C", "D")) not in pairs


# ── candidate generation: identity, never vocabulary ──────────────────────
class TestCandidatesAreAnchoredOnIdentity:
    def test_a_pair_with_no_shared_word_is_still_a_candidate(self) -> None:
        """The serendipity property: two facts from different sources, about the same
        licence, sharing no vocabulary. A wording filter would drop exactly this."""
        batch = _batch("The vendor licence is 20 seats.",
                       "Twenty-five people need access to the tool.",
                       entities=(("vendor licence",), ("vendor licence",)))
        scopes = nand_candidates(batch, [{"name": "vendor licence", "kind": ""}],
                                 constraints=None)
        contents = {(a["content"], b["content"])
                    for scope in scopes
                    for i, a in enumerate(scope["assertions"])
                    for b in scope["assertions"][i + 1:]}
        assert ("The vendor licence is 20 seats.",
                "Twenty-five people need access to the tool.") in contents

    def test_assertions_that_share_no_entity_are_not_paired(self) -> None:
        batch = _batch("The sign is red.", "Dogs are mammals.",
                       entities=(("sign",), ("dog",)))
        assert nand_candidates(batch, [{"name": "sign", "kind": ""},
                                       {"name": "dog", "kind": ""}]) == []

    def test_a_pair_found_twice_is_asked_once(self) -> None:
        batch = _batch("The office is in Lisbon.", "The office is in Porto.")
        scopes = nand_candidates(batch, [{"name": "office", "kind": ""}])
        pairs = [(a["content"], b["content"])
                 for scope in scopes
                 for i, a in enumerate(scope["assertions"])
                 for b in scope["assertions"][i + 1:]]
        assert len(pairs) == len(set(pairs))


# ── the triage: arithmetic first, then the token band, then the rung ───────
class TestTheTriageOrder:
    def test_the_arithmetic_leg_runs_before_the_token_band(self) -> None:
        """Both sides of a budget pair are nearly the same words, so a lexical arm
        reads a restatement. The numbers have to be consulted first."""
        batch = _batch("Fund A takes 60% of the 2027 budget.",
                       "Fund B takes 70% of the 2027 budget.")
        verdicts, stats = triage_pairs(question_scope(batch, []))
        assert verdicts[0]["verdict"] == NLI_CONSTRAINT
        assert verdicts[0]["constraint"]["constraint"] == SHARE_OF_ONE_WHOLE
        assert stats["constraint"] == 1

    def test_holding_is_reported_and_writes_nothing(self) -> None:
        batch = _batch("The office is in Lisbon.", "The office is in Porto.")
        verdicts, _ = triage_pairs(question_scope(batch, []))
        assert [v for v in verdicts if writes_nand(v)] == []

    def test_a_truncated_search_is_reported(self) -> None:
        """A cap that is not reported reads exactly like a complete search."""
        rows = [{"content": f"claim {i} about acme", "about_entities": ["acme"]}
                for i in range(12)]
        _verdicts, stats = triage_pairs([{
            "subject": ["acme"], "generator": "shared_question",
            "assertions": [{"index": i, "section": "points", "content": r["content"],
                            "tokens": frozenset(r["content"].split()),
                            "token_seq": tuple(r["content"].split()),
                            "answer": frozenset(r["content"].split()) - {"acme", "about"}}
                           for i, r in enumerate(rows)]}])
        assert stats["pairs"] <= 24
        assert stats["pairs_truncated"] > 0


# ── the modular seam: a pack DECLARES, code computes ──────────────────────
class TestPacksDeclareTheBusinessRules:
    def test_a_capacity_constraint_validates(self) -> None:
        assert validate_constraint_rows([{
            "id": "licence-seats", "type": "capacity", "on": "dev:licence",
            "bound": 20, "unit": "seat",
            "capacityByUnit": {"person": "seat"}}], "dev") == []

    def test_an_unknown_kind_is_refused_at_load(self) -> None:
        """A kind accepted but not computed is worse than a refused one: the pack's
        author would believe the engine enforces a rule it never checks."""
        errors = validate_constraint_rows([{"id": "x", "type": "incompatible",
                                            "on": "a:b"}], "dev")
        assert errors and "unknown type" in errors[0]

    def test_a_sum_bound_without_a_bound_is_refused(self) -> None:
        errors = validate_constraint_rows([{"id": "x", "type": "sumBound",
                                            "on": "a:b", "unit": "pct"}], "dev")
        assert errors and "needs `bound`" in errors[0]

    def test_an_unknown_scope_is_refused(self) -> None:
        errors = validate_constraint_rows([{"id": "x", "type": "singleOwner",
                                            "on": "a:b", "scope": ["astrology"]}],
                                          "dev")
        assert errors and "unknown scope" in errors[0]

    def test_a_declared_single_owner_answers_the_one_value_question(self) -> None:
        """The modular replacement for asking a model "one value or many?" — the pack
        answered it once, for every pair about that kind."""
        assert slot_cardinality("decision:pick", [PICK]) == "one"
        assert slot_cardinality("something:else", [PICK]) is None

    def test_no_declaration_is_not_a_claim_that_constraints_are_off(self) -> None:
        """``None`` means the catalog could not be read; ``[]`` means it declares
        none. A caller must be able to tell those apart."""
        assert declared_constraints(object()) in ([], None)
