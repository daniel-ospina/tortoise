"""#14924 — incompatibility UNDER CONSTRAINTS, and why a mitigation is never a NAND.

Each test pins one row of the issue's decision table, and each one fails on the tree
before this change for a stated reason. The arithmetic leg is tested as arithmetic
(the sum is computed, never judged); the write gate is tested as the single place
that decides what may land; and the pack seam is tested as a DECLARATION that a new
pack can extend with no code change.
"""
from __future__ import annotations

import re
from fractions import Fraction
from types import SimpleNamespace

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
                          # ⛔ KEY = capacity unit, VALUE = demand unit that counts
                          # against it — the direction `packs/_template/manifest.yaml`
                          # and `declared_constraints.validate_constraint_rows` both
                          # declare. #14924 review F4: this fixture used the INVERTED
                          # `{"person": "seat"}`, which pinned the bug in place — the
                          # documented shape never fired and no assertion could say so.
                          capacity_by_unit={"seat": "person"})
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

    def test_the_documented_capacity_direction_fires(self) -> None:
        """#14924 review F4 — the FAIL-OPEN this fixture used to lock in.

        `capacityByUnit` is documented everywhere as CAPACITY unit -> DEMAND unit
        (`packs/_template/manifest.yaml`, this package's docstring, and
        `validate_constraint_rows`'s own error text). The comprehension read the
        opposite way, so a pack author who followed the shipped template got a rule
        that validated, loaded, and never fired — silently. Both directions are
        asserted here: the documented one must DECIDE, and the inverted one must not,
        so neither can drift back into agreement with the other.
        """
        documented = ConstraintSpec(
            id="licence-seats", kind="capacity", on="dev:licence", bound=20,
            unit="seat", capacity_by_unit={"seat": "person"})
        assert check_pair("The vendor licence is 20 seats.",
                          "Twenty-five people need access to the tool.",
                          constraints=[documented]) is not None, (
            "the shape the shipped template declares must fire — a declared rule "
            "that never fires is the failure `declared_constraints`'s docstring "
            "forbids")
        inverted = ConstraintSpec(
            id="licence-seats", kind="capacity", on="dev:licence", bound=20,
            unit="seat", capacity_by_unit={"person": "seat"})
        assert check_pair("The vendor licence is 20 seats.",
                          "Twenty-five people need access to the tool.",
                          constraints=[inverted]) is None

    def test_a_whole_draw_is_an_exact_share(self) -> None:
        """"consumes the whole X" is all of X. Two whole draws of one pool collide."""
        verdict = check_pair("The onboarding programme consumes the whole L&D budget.",
                             "The certification drive consumes the whole L&D budget.")
        assert verdict is not None and "200%" in verdict.expression

    def test_a_hedge_is_not_read_as_the_month(self) -> None:
        """#14924 review F10 — the modal `may` is not a period.

        Bare `may` (and `mar`/`sep`/`jan`) was in the period vocabulary with
        `IGNORECASE` and no context guard, so "we may take 60 %" carried a period,
        `_period_ok`'s one-sided branch abstained, and the pair was held — a recall
        loss in the exact direction this leg exists to fix. A month still counts when
        something only a DATE supplies it.
        """
        assert period_tokens("We may allocate 60% of the budget") == frozenset()
        assert check_pair("We may take 60% of the budget.",
                          "Fund B takes 70% of the budget.") is not None, (
            "a modal hedge must not become a period mismatch — that abstention is "
            "the `94 held / 0 written` failure this change exists to remove")
        # …and the real month is still a period, by either accepted context.
        assert "may" in period_tokens("We take 60% of the budget in May.")
        assert "may" in period_tokens("We take 60% of the budget in May 2027.")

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

    def test_a_declared_constraints_unit_anchors_a_scope(self) -> None:
        """#14924 review F2 — generator 1 was DEAD CODE and nothing noticed.

        It filtered `kind == "sum_le"`, a spelling absent from
        `declared_constraints.CONSTRAINT_KINDS`, so `units` was always empty and the
        generator emitted nothing while the PR body counted three live generators.
        This arm drives it with a REAL `sumBound` declaration, so the mutant
        `"sumBound" -> "sum_le"` reds here instead of sailing through.
        """
        bound = ConstraintSpec(id="allocation-targets", kind="sumBound",
                               on="portfolio:allocationTarget", bound=100,
                               unit="pct", comparator="<=", scope=("period",))
        batch = _batch("Fund A takes 60% of the 2027 budget.",
                       "Fund B takes 70% of the 2027 budget.",
                       entities=(("growth fund",), ("income fund",)))
        scopes = nand_candidates(batch, [{"name": "growth fund", "kind": ""},
                                        {"name": "income fund", "kind": ""}],
                                 constraints=[bound])
        generators = {scope.get("generator") for scope in scopes}
        assert "shared_constraint" in generators, (
            "a declared sumBound's unit must anchor a candidate scope — without "
            f"this generator the third candidate source does not exist: {generators}")

    def test_question_scope_and_the_shared_row_builder_agree(self) -> None:
        """#14924 review F12 — the docstring claimed a factoring that had not happened.

        `question_scope` kept its own copy of `_assertion_rows`' filter while the
        helper's docstring said they could not drift. Two copies of the filter that
        decides which assertions exist IS the drift. This compares them directly, so
        re-introducing a second copy that diverges reds.
        """
        from tortoise.connection_dispatch import _assertion_rows

        batch = _batch("The office is in Lisbon.", "The office is in Porto.")
        built = _assertion_rows(batch)
        scoped = [(a["section"], a["index"], a["content"], a["tokens"])
                  for scope in question_scope(batch, [{"name": "office", "kind": ""}])
                  for a in scope["assertions"]]
        expected = [(r["section"], r["index"], r["content"], r["tokens"])
                    for r in built]
        assert scoped == expected, (
            "question_scope sees different assertions than the shared row builder — "
            "the two filters that decide which assertions exist have drifted apart")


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
        # ⛔ The count is the TRUE unexamined number, not a re-count (#14924 review
        # F8). The old counter added `len - i - 1` at every remaining outer index,
        # reporting 45 here where 42 pairs were genuinely skipped.
        total = 12 * 11 // 2
        assert stats["pairs_truncated"] == total - stats["pairs"], (
            f"pairs_truncated={stats['pairs_truncated']} but {total} pairs exist and "
            f"{stats['pairs']} were examined — the number must be the pairs NOT "
            "reached, or the receipt's honesty figure is arithmetic that over-reports")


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
        none. A caller must be able to tell those apart.

        #14924 review F11: this assertion used to be `in ([], None)`, which accepts
        BOTH — so deleting the `None` contract entirely left it green, and it DID
        hide a total failure: the loader imported `load_all` from `pack_registry`,
        where no such module-level function exists, so every call raised and answered
        `None`. Both arms are driven here, against the real loading path.
        """
        import tortoise.pack_registry as pack_registry

        original = pack_registry.PackRegistry.load_all

        def _raise(self, *_a, **_k):
            raise RuntimeError("catalog unreadable")

        try:
            pack_registry.PackRegistry.load_all = _raise
            assert declared_constraints(None) is None, (
                "an unreadable catalog must answer None, never an empty list — "
                "the caller turns that into a warning rather than into 'no constraints'")
        finally:
            pack_registry.PackRegistry.load_all = original
        # …and a catalog that loaded but declares nothing is [], not None.
        assert declared_constraints(SimpleNamespace(packs={})) == [], (
            "a catalog that declares none must answer [], so the two states "
            "stay distinguishable")

    def test_the_real_catalog_loader_is_not_a_missing_symbol(self) -> None:
        """#14978 self-review — the pack seam was DEAD and reported as degraded.

        `declared_constraints` reached for a module-level `load_all` in
        `tortoise.pack_registry`; that symbol does not exist (it is a METHOD on
        `PackRegistry`), so the import raised on every call and the `except
        Exception` returned `None` — "catalog could not be read". Production loaded
        zero declared constraints, and the only test asserted `in ([], None)`, so
        both values passed and nothing could see it.

        This arm does not stub anything: it calls the real loader and requires it to
        produce a LIST. `None` here means the shipped product cannot read its own
        pack catalog, which is the failure above, not a degraded environment.
        """
        loaded = declared_constraints(None)
        assert loaded is not None, (
            "declared_constraints(None) answered None — the documented meaning is "
            "'the catalog could not be read'. Either the pack tree is unreadable in "
            "this checkout or the loader symbol regressed; a silent None here turns "
            "every declared business rule off while every gate stays green")
        assert isinstance(loaded, list), type(loaded)


# ── the second review's findings: the defects the fix rounds had to carry ──
class TestTheSecondReviewFindings:
    """Each arm below re-tests a defect measured at `f4f76e7372`, with the pre-fix
    reading quoted so a regression is recognisable rather than merely red."""

    def test_a_declared_bound_never_fires_on_two_unrelated_bare_percentages(self) -> None:
        """F1 HIGH — the fabricated-conflict class, reintroduced by the DECLARED leg.

        Pre-fix: ``check_pair("Revenue grew 60%.", "Costs fell 50%", [SUMBOUND])``
        returned ``sumBound 60 + 50 = 110 pct``. The declared leg matched `q.unit ==
        "pct"`, and a percentage with a STATED pool carries `pct:<pool>` — so it could
        only ever see the unstated-pool percentages the implicit leg refuses, and two
        bare percentages are shares of different wholes. Reachable from the product
        write path, so it wrote a NAND between unrelated statements and moved EP.
        """
        assert check_pair("Revenue grew 60%.", "Costs fell 50%.",
                          constraints=[SUMBOUND]) is None

    def test_a_declared_bound_fires_on_a_stated_pool_and_names_its_own_rule(self) -> None:
        """F1, the other direction — the same unit-match inversion left the declared
        rule UNREACHABLE on a stated pool, so a pack's own bound could never decide.

        ⛔ The fixture bound is BELOW 100 on purpose. The implicit share rule is a
        tautology of the unit and runs first, so a declared bound can only be
        observed where the tautology abstains (70 % of one pool is not over 100) and
        the declaration is what makes the pair impossible. A pack cannot relax the
        tautology — 130 % of one whole is impossible whatever a pack says — so the
        declared leg's observable job is the TIGHTER bound.
        """
        tight = ConstraintSpec(id="allocation-targets", kind="sumBound",
                               on="portfolio:allocationTarget", bound=50, unit="pct",
                               comparator="<=", scope=("period",))
        verdict = check_pair("Fund A takes 40% of the 2027 budget.",
                             "Fund B takes 30% of the 2027 budget.",
                             constraints=[tight])
        assert verdict is not None, (
            "a declared bound below the implicit 100 must decide — otherwise a pack "
            "can declare a rule that never fires")
        assert verdict.constraint_id == "allocation-targets", verdict

    def test_a_thousands_separator_is_not_a_decimal_point(self) -> None:
        """F2 — pre-fix ``_num`` replaced every ``,`` with ``.``, so
        ``"1,234 people need access"`` read as **1.234 people**."""
        assert extract_quantities("1,234 people need access")[0].value == 1234
        assert extract_quantities("2,500 people")[0].value == 2500
        # a decimal comma is still the European spelling it looks like
        assert extract_quantities("60,5 % of the budget")[0].value == Fraction(121, 2)
        # …and a shape where both readings are defensible REFUSES to decide
        assert extract_quantities("1,2345 people") == []

    def test_a_thousands_separated_demand_exceeds_a_declared_capacity(self) -> None:
        """F2's product consequence: pre-fix ``2,500 people`` read as 2.5, so a
        1,000-seat licence ABSTAINED where it should fire."""
        verdict = check_pair("The vendor licence is 1,000 seats.",
                             "2,500 people need access.",
                             constraints=[CAPACITY])
        assert verdict is not None, (
            "a thousands-separated demand must not be read as a fraction — that "
            "turns a decidable over-capacity claim into a silent abstention")
        assert "2500" in verdict.expression.replace(",", ""), verdict.expression

    def test_a_currency_scope_is_refused_because_nothing_can_honour_it(self) -> None:
        """F3 — the guard was UNSATISFIABLE: `unit in units_a and unit in units_b`
        makes `units_a & units_b` non-empty, so `not (...)` was always False, and it
        could not be repaired because money is `value_normalizer`'s contract and this
        module extracts no currency-bearing quantity. Refused at load, with the
        reason, in the same way `status` was."""
        errors = validate_constraint_rows([{
            "id": "x", "type": "sumBound", "on": "a:b", "unit": "pct",
            "bound": 100, "scope": ["currency"]}], "dev")
        assert errors and "refused" in errors[0], errors
        assert "value_normalizer" in errors[0], errors

    def test_an_identical_sentence_is_never_a_contradiction(self) -> None:
        """F4 — pre-fix, two rows carrying ONE sentence produced
        ``60% + 60% = 120% of one budget`` and `writes_nand` accepted it: a node
        NAND-ed with itself, the shape `ranking.py` records as pathological.
        Duplicate ingestion is exactly how that pair arrives."""
        sentence = "Fund A takes 60% of the budget."
        assert check_pair(sentence, sentence) is None

    def test_a_duplicate_row_is_not_even_a_candidate(self) -> None:
        """F4 at the source: the pair is skipped before it can consume a slot in the
        truncation budget, so a duplicate cannot crowd out a real candidate."""
        sentence = "Fund A takes 60% of the budget."
        batch = _batch(sentence, sentence)
        pairs = [(a["content"], b["content"])
                 for scope in nand_candidates(batch, [{"name": "acme", "kind": ""}])
                 for i, a in enumerate(scope["assertions"])
                 for b in scope["assertions"][i + 1:]]
        assert (sentence, sentence) not in pairs

    def test_a_non_numeric_bound_is_a_load_error_and_never_a_raise(self) -> None:
        """F5 — pre-fix ``bound: "abc"`` passed validation, then
        ``float("abc")`` raised inside `_specs_from_rows`, which sits outside
        `declared_constraints()`'s try — and `dispatch_connections` promises it never
        raises, so one pack typo lost the dispatch for every capture."""
        rows = [{"id": "x", "type": "sumBound", "on": "budget", "unit": "pct",
                 "bound": "abc"}]
        errors = validate_constraint_rows(rows, "tpl")
        assert errors and "must be a number" in errors[0], errors
        # a registry that reached the leg WITHOUT validation skips the row instead
        catalog = SimpleNamespace(packs={"p": SimpleNamespace(
            namespace="tpl", constraints=rows)})
        assert declared_constraints(catalog) == [], (
            "a malformed row must be SKIPPED, never raised — the caller is a "
            "capture path whose contract is 'never raises'")

    def test_a_malformed_pack_cannot_take_the_dispatch_down(self) -> None:
        """F5's product half: the loader call itself is guarded, not only its import.

        Pre-fix, `_declared_rules()` sat outside every `try` in
        `dispatch_connections`, so a raise propagated to the caller — the opposite of
        the docstring's \"never raises: a dispatch failure must not lose a capture\".
        """
        import tortoise.connection_dispatch as dispatch
        import tortoise.declared_constraints as dc

        original = dc.declared_constraints
        try:
            dc.declared_constraints = lambda *_a, **_k: (_ for _ in ()).throw(
                RuntimeError("pack catalog exploded"))
            result = dispatch.dispatch_connections(_batch(
                "The battery is replaceable.", "The battery is not replaceable."))
        finally:
            dc.declared_constraints = original
        assert isinstance(result, dict), (
            "a malformed pack must degrade the arithmetic leg, not lose the capture")
        assert any("declared business constraints" in w
                   for w in result.get("warnings", [])), result.get("warnings")
