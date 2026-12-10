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
    _CAUSE_SPANS_VERB,
    _CAUSE_UNSTATED,
    NLI_CONSTRAINT,
    NLI_CONTRADICTION,
    NLI_NEUTRAL,
    claim_type,
    dispatch_connections,
    held_pairs,
    nand_candidates,
    question_scope,
    triage_pairs,
    veto_held_operators,
    writes_nand,
)
from tortoise.constraint_incompatibility import (
    _CAPACITY_NOUN_PHRASES,
    _VERY_CAP_HEADS,
    SHARE_OF_ONE_WHOLE,
    check_pair,
    extract_quantities,
    period_tokens,
)
from tortoise.declared_constraints import (
    ConstraintSpec,
    _row_on,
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


def _live_call_names(src: str) -> set[str]:
    """Every function name `src` CALLS — parsed, never grepped (see the pin below)."""
    import ast

    names: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            names.add(func.id)
        elif isinstance(func, ast.Attribute):
            names.add(func.attr)
    return names


def _assigned_subscript_keys(src: str) -> set[tuple[str, str]]:
    """Every ``base["literal"] = …`` STORE `src` performs — parsed, never grepped.

    The companion of `_live_call_names` for a channel whose evidence is an
    ASSIGNMENT rather than a call. Both exist for the same measured reason: a text
    match is satisfied by a COMMENT, so a commented-out hop reads as a live one
    (#14978 review round 21, finding 4). """
    import ast

    out: set[tuple[str, str]] = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AugAssign | ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if not isinstance(target, ast.Subscript):
                continue
            if not isinstance(target.value, ast.Name):
                continue
            key = target.slice
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                out.add((target.value.id, key.value))
    return out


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

    def test_a_side_is_a_POOL_of_quantities_not_a_choice(self) -> None:
        """Rounds 13-16, the same mistake made twice in opposite directions.

        Capacities and demands ADD — they are distinct grants and distinct demands, which
        is why `capacityByUnit` describes a pool. Two wrong cuts picked ONE number out of
        that pool:

        - `cap_a[0]` / `dem_b[0]` compared *"the base licence is 20 seats, and the
          contractor licence adds 5 seats"* as `25 > 20` — MINTED, though 20 + 5 seats
          covers 25 people — and read *"10 people in London and 15 people in Berlin"* as
          `10 > 20`, losing a real 25 > 20 conflict.
        - "abstain whenever a side carries more than one quantity" then lost *"the team
          needs 25 people, and the auditors need 3 people"* beside *"we hold 20 seats"*,
          where 25 ALONE exceeds 20 and the extra 3 can only make it worse.

        Both assertions below fail on either cut, which is what makes them pins.
        """
        # Compatible: the grants TOGETHER are exactly the demand.
        assert check_pair(
            "The base licence is 20 seats, and the contractor licence adds 5 seats.",
            "Twenty-five people need access to the tool.",
            constraints=[CAPACITY]) is None
        # A real conflict: the demands pool past the capacity.
        assert check_pair(
            "Ten people in London and fifteen people in Berlin need access.",
            "The licence is 20 seats.",
            constraints=[CAPACITY]) is not None
        # A real conflict no single-quantity reading of the demand side would find.
        assert check_pair(
            "The team needs 25 people, and the auditors need 3 people.",
            "We hold 20 seats.",
            constraints=[CAPACITY]) is not None

    def test_every_capacity_branch_sums_each_side(self) -> None:
        """Round 16, finding 6 — two of the three branches were unpinned.

        Reverting branch 1's demand side to `dem_b[0]`, or branch 3's to `max(...)`,
        left every arm green at that head. Each pair below fails on the
        wrong cut, which is what makes them pins.
        """
        # branch 1: capacity on A, demand on B, TWO demand quantities.
        assert check_pair(
            "We hold 20 seats.",
            "The auditors need 3 people and the team needs 25 people.",
            constraints=[CAPACITY]) is not None
        # branch 3: no capacity stated, two demand quantities on ONE side.
        assert check_pair(
            "Ten people in London and fifteen people in Berlin need access.",
            "The programme is approved.",
            constraints=[CAPACITY]) is not None
        # …and that branch's compatible control.
        assert check_pair(
            "Ten people in London and five people in Berlin need access.",
            "The programme is approved.",
            constraints=[CAPACITY]) is None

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

    def test_only_percentages_are_added_to_each_other(self) -> None:
        """T-NAND-2c — the implicit leg adds PERCENTAGES, and nothing else.

        ⛔ THE EARLIER FIXTURE COULD NOT FAIL FOR THIS PROPERTY (#14978 review round 5,
        finding 8): its non-percentage side was a MONEY amount, which
        `extract_quantities` never produces at all, so `is None` held because one side
        had no quantity — not because a non-percentage is filtered. A COUNT is the
        discriminating fixture: it extracts, and it still must not be added to a share.
        """
        assert [q.unit for q in extract_quantities("Fund A takes 60 seats.")] == ["seat"], (
            "the fixture must carry a real, extracted non-percentage quantity")
        assert check_pair("Fund A takes 60 seats.", "Fund B takes 70% of the budget.") is None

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


class TestDeclaredCardinalityIsTheSlotAnswer:
    """`cardinality` has been declared on relations since the manifest format was
    written and was read by nothing. It is the pack's answer to the question the
    decision otherwise asks a model per pair, so the declaration wins."""

    def test_the_reader_sees_the_declarations_the_packs_already_ship(self) -> None:
        from tortoise.declared_relations import declared_relations

        rows = declared_relations()
        assert isinstance(rows, list) and rows, "the relation catalog could not be read"
        assert any(r.slot for r in rows), "no declared relation carries a cardinality"

    def test_a_single_owned_slot_is_declared_one_and_a_whole_is_declared_many(self) -> None:
        from tortoise.declared_relations import (
            cardinality_for_predicate,
            declared_relations,
        )

        rows = declared_relations()
        assert cardinality_for_predicate("ownedBy", rows) == "one"
        assert cardinality_for_predicate("hasPart", rows) == "many"
        # a predicate no pack declares is NOT "many" and NOT "one" — it is unanswered
        assert cardinality_for_predicate("noSuchPredicate", rows) is None

    def test_the_declared_cardinality_reaches_the_scopes_this_function_returns(self) -> None:
        """⛔ THE INTEGRATION PIN. The first version of this hint wrote the value onto
        the scopes the dedupe loop had already COPIED, and returned the copies — so the
        reader answered, nothing carried the answer, and the overrule could never fire
        through the real path. Every other test set the field by hand and could not see
        it. This one goes through `nand_candidates`."""
        from tortoise.declared_relations import (
            cardinality_for_entities,
            declared_relations,
        )

        # ⛔ THE NAMES ARE DELIBERATELY NOT THEIR OWN FOLD. A scope's `subject` is
        # folded ("payments goal"), while `batch_entities` carries the extractor's
        # original spelling ("Payments Goal") — so a raw-name lookup misses, the reader
        # answers `None`, and the hint is inert for every realistic batch. Using
        # "epic"/"goal" here is exactly how the second version of this defect passed.
        batch = {"points": [
            {"content": "The epic serves the payments goal.",
             "about_entities": ["Epic", "Payments Goal"]},
            {"content": "The epic serves the reports goal.",
             "about_entities": ["Epic", "Payments Goal"]},
        ], "events": [], "entities": [
            {"name": "Epic", "kind": "dev:epic"},
            {"name": "Payments Goal", "kind": "core:goal"},
        ]}
        entities = [{"name": "Epic", "kind": "dev:epic"},
                    {"name": "Payments Goal", "kind": "core:goal"}]
        # the pack declares `addresses dev:epic -> core:goal many_to_many`
        assert cardinality_for_entities(["epic", "payments goal"],
                                        {"epic": "dev:epic",
                                         "payments goal": "core:goal"},
                                        declared_relations()) == "many"

        scopes = nand_candidates(batch, entities)
        assert scopes, "no candidate was produced"
        assert all("cardinality" in s for s in scopes), (
            "the declared cardinality did not reach the scopes this function returns")

        def decider(items):
            return {items[0][0]: NLI_CONTRADICTION}, {}

        verdicts, _stats = triage_pairs(scopes, decider=decider)
        # ⛔ THE RESOLVED VALUE IS RECORDED, NOT DECIDED ON (#14978 review round 4,
        # finding 2). This assertion used to read `band == "declared-many"` and
        # `writes_nand is False` — i.e. it pinned the downgrade. That downgrade was a
        # CATEGORY ERROR measured to silence real conflicts: `addresses epic -> goal
        # many_to_many` describes the EDGE, and it fired for every pair whose two rows
        # happened to be about those two kinds. See
        # `test_a_related_edge_arity_does_not_overrule_a_slot_conflict` for the
        # counterexample that replaces it.
        assert verdicts[0]["cardinality_hint"] == "many", (
            "the resolved cardinality must still be recorded for a reader/eval to grade")
        assert verdicts[0]["verdict"] == NLI_CONTRADICTION, (
            "an edge's arity must not overrule what the triage heard")
        assert writes_nand(verdicts[0]) is True

    def test_a_related_edge_arity_does_not_overrule_a_slot_conflict(self) -> None:
        """⛔ MEASURED COUNTEREXAMPLE — this is why the downgrade is a recorded hint.

        A pack declares `decomposesInto dev:epic -> dev:issue one_to_many`: ONE EPIC
        decomposes into MANY ISSUES. That is an edge's arity. It says nothing about
        whether an epic's `deliveryDate` slot can hold two values, so a Q3-vs-Q4
        delivery conflict is a real disagreement.

        Before this arm, the reader resolved `many` from those two entity KINDS, the
        model's `contradiction` was downgraded to `neutral / declared-many`, and —
        because `held_pairs` includes neutrals — `veto_held_operators` then REFUSED the
        extraction arm's NAND for that pair. The conflict was recorded NOWHERE, with no
        failing check and the record's own evidence asserting the packs declared "this
        slot" many-valued. Silent, and in the direction this issue exists to fix.
        """
        a = "The Checkout Epic delivers Checkout Issue in Q3 2027."
        b = "The Checkout Epic delivers Checkout Issue in Q4 2027."
        batch = {"points": [
            {"content": a, "about_entities": ["Checkout Epic", "Checkout Issue"]},
            {"content": b, "about_entities": ["Checkout Epic", "Checkout Issue"]},
        ], "events": []}
        entities = [{"name": "Checkout Epic", "kind": "dev:epic"},
                    {"name": "Checkout Issue", "kind": "dev:issue"}]
        scopes = nand_candidates(batch, entities)
        assert scopes, "no candidate was produced"
        # The declaration DOES resolve — that is what made the bug invisible.
        assert scopes[0].get("cardinality") == "many"

        def decider(items):
            return {items[0][0]: NLI_CONTRADICTION}, {}

        verdicts, _stats = triage_pairs(scopes, decider=decider)
        assert verdicts[0]["verdict"] == NLI_CONTRADICTION, (
            "two different delivery quarters is a real disagreement; an edge's arity "
            "must not neutralise it")
        assert writes_nand(verdicts[0]) is True
        # …and the cross-arm veto must not refuse the extraction arm's NAND either.
        assert held_pairs(verdicts) == set(), (
            "the pair was not HELD, so it must not be in the veto's held set")
        # ⛔ `contents` IS A MAPPING, NOT A LIST (#14978 review round 18, finding 6).
        # This arm passed `[a, b]`, and `veto_held_operators` reaches `contents.get()`
        # only when the declined set is NON-EMPTY — so the empty-held set here returned
        # early and the veto's keep-path (endpoint → content resolution, folded-pair
        # matching) was NEVER executed. `refused == []` was true by construction, and had
        # `held_pairs` ever regained the pair the test would have died with an
        # `AttributeError` about a list instead of its own message. Both directions are
        # now driven with a real mapping, so the keep-path runs at least once.
        contents = {a: a, b: b}
        kept, refused = veto_held_operators(
            [{"src": a, "dst": b, "op_type": "NAND"}], held_pairs(verdicts), contents)
        assert len(kept) == 1 and refused == [], (
            f"a real conflict must survive the veto; kept={len(kept)} refused={refused}")
        # …and the contrast that makes the assertion above discriminate: the SAME rows
        # are refused when the triage did decline the pair.
        held_kept, held_refused = veto_held_operators(
            [{"src": a, "dst": b, "op_type": "NAND"}],
            {frozenset((a, b))}, contents)
        assert held_kept == [] and len(held_refused) == 1, (
            "the veto must refuse a pair the triage held — otherwise the keep-path above "
            f"is vacuous; kept={held_kept} refused={held_refused}")

    def test_a_two_entity_pair_resolves_even_when_the_scope_names_one(self) -> None:
        """⛔ The scope of a `shared_entity` generator is keyed on ONE entity, so the
        other end of a declared relation lives only on the two sides. Reading the
        SCOPE's kinds alone resolved nothing for an ownership pair, so the pack's
        `ownedBy: many_to_one` never applied where it most obviously should."""
        batch = {"points": [
            {"content": "Priya owns the payments goal.",
             "about_entities": ["Payments Goal", "Priya"]},
            {"content": "Marcus owns the payments goal.",
             "about_entities": ["Payments Goal", "Marcus"]},
        ], "events": [], "entities": [
            {"name": "Payments Goal", "kind": "core:goal"},
            {"name": "Priya", "kind": "Subject"},
            {"name": "Marcus", "kind": "Subject"},
        ]}

        def decider(items):
            return {items[0][0]: NLI_CONTRADICTION}, {}

        verdicts, _ = triage_pairs(nand_candidates(batch, batch["entities"]),
                                   decider=decider)
        # the pack declares `ownedBy core:goal -> Subject many_to_one`
        assert verdicts[0]["cardinality"] == "one", verdicts[0]
        assert verdicts[0]["verdict"] == NLI_CONTRADICTION
        assert writes_nand(verdicts[0]) is True

    def test_a_self_referencing_declaration_does_not_answer_for_one_instance(self) -> None:
        """⛔ `blocks pm:card -> pm:card many_to_many` says how two CARDS relate. Reading
        it as "a card's slot is many-valued" silences every contradiction about a card —
        a recall loss in the direction this issue exists to fix. Both ends must be two
        DIFFERENT kinds for a declaration to answer for a pair."""
        from tortoise.declared_relations import (
            cardinality_for_entities,
            declared_relations,
        )

        rows = declared_relations()
        assert cardinality_for_entities(
            ["vendor card"], {"vendor card": "pm:card"}, rows) is None, (
            "a self-referencing declaration answered for a one-kind scope")

        batch = {"points": [
            {"content": "The Vendor Card is approved by legal.",
             "about_entities": ["Vendor Card"]},
            {"content": "The Vendor Card was rejected by legal.",
             "about_entities": ["Vendor Card"]},
        ], "events": [], "entities": [{"name": "Vendor Card", "kind": "pm:card"}]}

        def decider(items):
            return {items[0][0]: NLI_CONTRADICTION}, {}

        verdicts, stats = triage_pairs(
            nand_candidates(batch, [{"name": "Vendor Card", "kind": "pm:card"}]),
            decider=decider)
        # ⛔ THE COUNTER IS GONE, AND THE ASSERTION MUST SAY SO (#14978 review round 18,
        # finding 5). `stats["declared_many"]` was initialised and NEVER incremented, so
        # `stats.get("declared_many", 0) == 0` was true whether the arm existed, was
        # broken, or was deleted — a false PASS of exactly the shape this file refuses
        # elsewhere ("a field no writer consumes … sitting in a payload other lanes
        # audit"). The absence is now the assertion.
        assert "declared_many" not in stats
        assert verdicts[0]["verdict"] == NLI_CONTRADICTION
        assert writes_nand(verdicts[0]) is True

    def test_a_recorded_many_hint_does_not_change_the_verdict(self) -> None:
        """A `many` hint is a SIGNAL on the record, never a decision.

        ⛔ This replaces an arm that asserted the opposite (#14978 review round 4,
        finding 2). The overrule it pinned was measured to silence a real conflict; the
        value is still resolved and still recorded, so a reader or an eval can grade it
        — it just no longer overrules what the evidence said.
        """
        batch = {"points": [
            {"content": "The epic has a payments module.", "about_entities": ["epic"]},
            {"content": "The epic has a reports module.", "about_entities": ["epic"]},
        ], "events": [], "entities": [{"name": "epic", "kind": "dev:epic"}]}
        scope = question_scope(batch, [{"name": "epic", "kind": "dev:epic"}])

        def decider(items):
            return {items[0][0]: NLI_CONTRADICTION}, {}

        scope[0]["cardinality"] = "many"
        verdicts, stats = triage_pairs(scope, decider=decider)
        assert verdicts[0]["cardinality_hint"] == "many"
        assert verdicts[0]["verdict"] == NLI_CONTRADICTION
        assert verdicts[0]["band"] != "declared-many"
        assert "declared_many" not in stats

        scope[0]["cardinality"] = "one"
        one, _ = triage_pairs(scope, decider=decider)
        assert one[0]["verdict"] == NLI_CONTRADICTION

    def test_a_stated_denial_still_writes_on_a_many_slot(self) -> None:
        """A declaration overrules an OPINION, never evidence: a stated A / not-A is
        the band's own answer and the arithmetic is computed, so neither is silenced
        by a many-valued declaration."""
        batch = {"points": [
            {"content": "The battery is replaceable.", "about_entities": ["battery"]},
            {"content": "The battery is not replaceable.", "about_entities": ["battery"]},
        ], "events": [], "entities": [{"name": "battery", "kind": "dev:module"}]}
        scope = question_scope(batch, [{"name": "battery", "kind": "dev:module"}])
        scope[0]["cardinality"] = "many"
        verdicts, _ = triage_pairs(scope)
        assert verdicts[0]["verdict"] == NLI_CONTRADICTION
        assert writes_nand(verdicts[0]) is True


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

    @pytest.mark.parametrize("verdict", ["held", "neutral", "entailment", "",
                                         "supersedes"])
    def test_nothing_else_may_write(self, verdict: str) -> None:
        """Row 5: a `held` verdict is not a gate on the write — it IS the gate.

        ⛔ `supersedes` belongs in this table, not in a test of its own: *logic
        contradicts, state supersedes* (#14924) — a replacement must never mint a NAND
        that drags the earlier claim's belief down as if it had been wrong. Listed here
        so the gate's whole surface is one table (#15630 review).
        """
        assert writes_nand({"verdict": verdict}) is False

    def test_held_pairs_names_the_pairs_the_triage_declined(self) -> None:
        pairs = held_pairs([{"verdict": "held", "a": "A", "b": "B"},
                            {"verdict": NLI_CONTRADICTION, "a": "C", "b": "D"}])
        assert frozenset(("A", "B")) in pairs
        assert frozenset(("C", "D")) not in pairs


# ── the cross-arm veto (#14983) ───────────────────────────────────────────
# `writes_nand` gates only the verdicts `dispatch_connections` writes. `#14928`
# measured FOUR operators on pairs the triage had HELD, every one `source:
# graph_only`, because the extraction arm writes `op_type: "NAND"` of its own. The
# veto is the second arm's gate; each test below fails if it is not wired.
class TestTheCrossArmVeto:
    def test_a_declared_nand_on_a_held_pair_is_refused(self) -> None:
        """The refusal, and its two boundaries: an IMPL on the same pair and an
        unrelated NAND are different claims and must survive."""
        held = frozenset((frozenset(("Fund A takes 60% of the budget.",
                                     "Fund B takes 70% of the budget.")),))
        ops = [
            {"src": "Fund A takes 60% of the budget.",
             "dst": "Fund B takes 70% of the budget.", "op_type": "NAND"},
            {"src": "Fund A takes 60% of the budget.",
             "dst": "Fund B takes 70% of the budget.", "op_type": "IMPL"},
            {"src": "The sign is red.", "dst": "Dogs are mammals.",
             "op_type": "NAND"},
        ]
        kept, refused = veto_held_operators(ops, held)
        assert refused == [ops[0]]
        assert kept == [ops[1], ops[2]]

    def test_an_endpoint_id_is_matched_through_its_content(self) -> None:
        """The extraction arm names endpoints by point id; the triage names content.
        Resolving id -> content is what makes the veto reach that arm at all."""
        held = frozenset((frozenset(("The licence is 20 seats.",
                                     "Twenty-five people need access.")),))
        contents = {"pt_a": "The licence is 20 seats.",
                    "pt_b": "Twenty-five people need access."}
        ops = [{"src": "pt_a", "dst": "pt_b", "op_type": "NAND"}]
        kept, refused = veto_held_operators(ops, held, contents)
        assert refused == ops, "an id-keyed pair must be matched through its content"
        assert kept == []

    def test_an_unmatched_pair_is_kept(self) -> None:
        """A veto refutes what it can PROVE the triage saw. An endpoint that resolves
        to no held content is not evidence, and dropping it would be a silent recall
        loss — the failure mode #14928 exists to stop."""
        held = frozenset((frozenset(("Fund A takes 60% of the budget.",
                                     "Fund B takes 70% of the budget.")),))
        ops = [{"src": "pt_unknown_1", "dst": "pt_unknown_2", "op_type": "NAND"},
               {"src": "Fund A takes 60% of the budget.",
                "dst": "An entirely different claim.", "op_type": "NAND"}]
        kept, refused = veto_held_operators(ops, held)
        assert refused == []
        assert kept == ops

    def test_nothing_is_refused_when_the_triage_held_nothing(self) -> None:
        """An empty declined set is not a licence to rewrite the batch."""
        ops = [{"src": "A", "dst": "B", "op_type": "NAND"}]
        assert veto_held_operators(ops, frozenset()) == (ops, [])


class TestTheExtractionArmConsultsTheVeto:
    """#14983 — the veto is only a gate if the arm that writes NANDs CALLS it.

    Each test drives `_veto_declared_nand_rows`, the helper `extract_session_v2`
    calls on its own batch. A mutant that stops calling it, or that turns the filter
    into a no-op, reds here (and the second is the shape the review measured: the
    function existed, was correct, and no product path used it).
    """

    @staticmethod
    def _batch() -> dict:
        return {
            "points": [
                {"id": "pt_a", "content": "Fund A takes 60% of the budget."},
                {"id": "pt_b", "content": "Fund B takes 70% of the budget."},
                {"id": "pt_c", "content": "The sign is red."},
            ],
            "operators": [
                {"src": "pt_a", "dst": "pt_b", "op_type": "NAND"},
                {"src": "pt_a", "dst": "pt_b", "op_type": "IMPL"},
                {"src": "pt_c", "dst": "pt_a", "op_type": "NAND"},
            ],
        }

    def test_a_nand_the_triage_held_is_removed_and_named(self) -> None:
        from tortoise.extractor_v2 import _veto_declared_nand_rows

        batch = self._batch()
        warned: list[str] = []
        n = _veto_declared_nand_rows(
            batch,
            [{"verdict": "held", "a": "Fund A takes 60% of the budget.",
              "b": "Fund B takes 70% of the budget."}],
            warned.append)
        assert n == 1
        assert [op["op_type"] for op in batch["operators"]] == ["IMPL", "NAND"]
        assert warned and "cross-arm veto" in warned[0]
        assert "pt_a" in warned[0] and "pt_b" in warned[0], (
            "a refusal must NAME the row it dropped, never skip it silently")

    def test_an_operator_whose_endpoints_are_unmapped_is_kept(self) -> None:
        from tortoise.extractor_v2 import _veto_declared_nand_rows

        batch = {"operators": [{"src": "pt_x", "dst": "pt_y",
                                 "op_type": "NAND"}]}
        assert _veto_declared_nand_rows(
            batch,
            [{"verdict": "held", "a": "A", "b": "B"}],
            lambda _m: None) == 0
        assert len(batch["operators"]) == 1

    def test_a_malformed_verdict_does_not_block_the_capture(self) -> None:
        """`dispatch_connections`' never-raises contract holds here too: a veto that
        cannot run REPORTS itself instead of losing the capture."""
        from tortoise.extractor_v2 import _veto_declared_nand_rows

        batch = self._batch()
        warned: list[str] = []
        assert _veto_declared_nand_rows(batch, [None], warned.append) == 0  # type: ignore[list-item]
        assert len(batch["operators"]) == 3
        assert warned and "could not run" in warned[0]

    def test_extract_session_v2_actually_calls_the_veto(self) -> None:
        """#14983's own test: the finding was not a wrong filter, it was NO CALLER.

        `git grep held_pairs` returned only the definition and the comment citing
        it. The three tests above drive the helper directly, so they stay green if
        `extract_session_v2` stops calling it — this is the assertion that pins the
        CALL, which is the property the review measured as missing.

        ⛔ PARSED, NOT GREPPED (#14978 review round 21, finding 4). This asserted on
        `inspect.getsource(...)` CONTAINING the call's name, and `getsource` returns
        the COMMENTS too — so the name sitting in a commented-out call satisfied it,
        which is the only mutation the arm's own docstring claims to cover. The call
        graph is now read from the AST, so a comment cannot stand in for a call.
        """
        import inspect
        import textwrap

        from tortoise import extractor_v2

        src = textwrap.dedent(inspect.getsource(extractor_v2.extract_session_v2))
        assert "_veto_declared_nand_rows" in _live_call_names(src), (
            "extract_session_v2 must APPLY the cross-arm veto to its own batch — "
            "without this call the extraction arm writes NANDs on held pairs "
            "again (#14983, #14978 review round 7 finding 4)")

        # ⛔ NON-VACUITY, on the two shapes that matter: the real call is MULTI-LINE,
        # and the mutation is a COMMENT of it. A detector that reads text passes both.
        assert "_veto_declared_nand_rows" in _live_call_names(textwrap.dedent("""
            def live():
                _veto_declared_nand_rows(
                    complete_list,
                    verdicts)
        """))
        assert "_veto_declared_nand_rows" not in _live_call_names(textwrap.dedent("""
            def commented_out():
                # _veto_declared_nand_rows(
                #     complete_list,
                #     verdicts)
                return 0
        """)), "a commented-out call must not read as a call"
        assert "_veto_declared_nand_rows" not in _live_call_names(textwrap.dedent("""
            def named_in_prose():
                # `_veto_declared_nand_rows` gates the verdicts the dispatch writes.
                return 0
        """)), "a mention in prose must not read as a call"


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

    def test_an_unrelated_demand_count_is_not_paired_with_a_capacity(self) -> None:
        """⛔ A CAPACITY'S DEMAND UNIT IS NOT AN ALIAS FOR "ANY COUNT OF THAT UNIT"
        (#14978 review round 19, finding 2 — a round-18 fix that was WRONG).

        Round 18 aliased the demand unit onto the capacity unit so a capacity and its
        demand, stated about two different rows, could be paired. It could pair them —
        and it paired everything else too, with no shared-entity requirement left:
        *"The vendor licence is 20 seats."* beside *"We interviewed forty people last
        quarter."* paired, and the arithmetic FIRED (`incompatible_under_constraint`,
        `writes_nand: True`) — a NAND between two statements that do not conflict, which
        is the audit's class (a) fabrication and strictly worse than the recall gap it
        was meant to close. The counterfactual pinned the attribution: with
        `constraints=[]` the same rows produced no candidate at all.

        The alias is reverted. A capacity still pairs with its demand through generators
        2 and 3, which require a shared RESOLVED ENTITY — the licence and its demand are
        two statements about one thing — so this arm asserts BOTH halves.
        """
        batch = _batch("The vendor licence is 20 seats.",
                       "We interviewed forty people last quarter.",
                       entities=(("vendor licence",), ("hiring",)))
        scopes = nand_candidates(
            batch,
            [{"name": "vendor licence", "kind": "dev:licence"},
             {"name": "hiring", "kind": "org:team"}],
            constraints=[CAPACITY])
        assert scopes == [], (
            "a demand-unit count about an UNRELATED entity must not be paired with the "
            f"licence: {[(s.get('generator'), s.get('a')) for s in scopes]}")

        # …and the pairing that IS correct still happens: same entity, both statements.
        same = _batch("The vendor licence is 20 seats.",
                      "Twenty-five people need access to the licence.",
                      entities=(("vendor licence",), ("vendor licence",)))
        ents = [{"name": "vendor licence", "kind": "dev:licence"}]
        paired = {frozenset((a["content"], b["content"]))
                  for scope in nand_candidates(same, ents, constraints=[CAPACITY])
                  for i, a in enumerate(scope["assertions"])
                  for b in scope["assertions"][i + 1:]}
        assert frozenset(("The vendor licence is 20 seats.",
                          "Twenty-five people need access to the licence.")) in paired, (
            f"a capacity and its demand about ONE entity must still pair: {paired}")

    # ── a shared COMPANY is not evidence the demand is against the ceiling ──

    def _capacity_writes(self, first: str, e_first: tuple[str, ...],
                         second: str, e_second: tuple[str, ...],
                         kinds: tuple[str, str]) -> list[dict]:
        """Write through the SHIPPED path — `nand_candidates` → `triage_pairs`.

        Never `check_pair` directly: the fabrication this arm pins was reachable
        through the product path, and `subjects` is what that path supplies.
        """
        batch = _batch(first, second, entities=(e_first, e_second))
        ents = [{"name": name, "kind": kind}
                for names, kind in zip((e_first, e_second), kinds, strict=True)
                for name in names]
        verdicts, _stats = triage_pairs(
            nand_candidates(batch, ents, constraints=[CAPACITY]),
            constraints=[CAPACITY])
        return [v for v in verdicts if writes_nand(v)]

    def test_a_shared_company_is_not_evidence_the_demand_is_against_the_ceiling(self) -> None:
        """⛔ THE PAIRING EVIDENCE WAS THE COMPANY, WHICH IS ON EVERY ROW (#14978 review,
        P1 — measured).

        The demand-unit half of `capacity` is deliberately not kind-gated (a demand
        states its number in another unit — the `capacityByUnit` shape), so the only
        remaining evidence that the two statements were about one thing was
        `nand_candidates`' generator 3: ANY one shared entity. In a real capture that
        entity is the organisation, so a licence ceiling and an unrelated headcount were
        "about one thing".

        Measured at the head that shipped this arm, through the shipped path:
        *"The Acme Licence permits 20 seats."* beside *"Acme hired 25 people in 2025."*
        wrote `incompatible_under_constraint` — `25 person of demand against a capacity
        of 20 seat — 25 > 20`, `writes_nand: True` — which is audit class (a), the
        fabricated conflict this module exists to remove. The `constraints=[]`
        counterfactual below writes nothing, so the declared capacity leg is the cause.

        ⛔ Without the fix in `_declared_verdict`, this arm fails with 1 NAND: it is the
        DISCRIMINATING assertion, not a description of the existing behaviour.
        """
        assert self._capacity_writes(
            "The Acme Licence permits 20 seats.", ("Acme Licence", "Acme"),
            "Acme hired 25 people in 2025.", ("Acme",),
            ("dev:licence", "organization")) == [], (
            "an unrelated headcount sharing only the COMPANY must not be read as demand "
            "against a licence ceiling — that mints a NAND between statements that do "
            "not conflict")

        # The counterfactual: same rows, no declared constraint → nothing to fabricate.
        batch = _batch("The Acme Licence permits 20 seats.",
                       "Acme hired 25 people in 2025.",
                       entities=(("Acme Licence", "Acme"), ("Acme",)))
        ents = [{"name": "Acme Licence", "kind": "dev:licence"},
                {"name": "Acme", "kind": "organization"}]
        verdicts, _ = triage_pairs(nand_candidates(batch, ents, constraints=[]),
                                   constraints=[])
        assert [v for v in verdicts if writes_nand(v)] == [], (
            "the counterfactual must attribute the fabrication to the DECLARED leg")

    def test_the_demand_is_still_found_when_the_licence_is_a_shared_entity(self) -> None:
        """⛔ THE ANTI-OVER-CORRECTION ARM — the shutoff must not become a recall gap.

        The demand row here NEVER repeats the noun; the licence is carried by the
        RESOLVED ENTITY. A gate that matched words in the demand SENTENCE alone would
        lose this — and losing it is the silent recall-loss class this module fought
        harder than the fabrication. The shared-identity term keeps it.
        """
        written = self._capacity_writes(
            "The Acme Licence permits 20 seats.", ("Acme Licence", "Acme"),
            "Twenty-five people need access.", ("Acme Licence",),
            ("dev:licence", "metric"))
        assert len(written) == 1, (
            "25 people against a 20-seat licence IS the declared conflict even when the "
            f"demand sentence never says `licence`; got {[v.get('verdict') for v in written]}")

    def test_the_demand_is_still_found_when_the_sentence_names_the_licence(self) -> None:
        """The last-resort term: shared evidence silent, the demand SENTENCE says it.

        ⛔ THIS ARM HAD TO BE REBUILT: its first cut gave BOTH entities the
        `dev:licence` kind, so it passed through the SHARED-KIND term and never reached
        the sentence term at all — a false rationale with a green light (re-review,
        non-finding, fixed here). The demand row below names the licence ONLY in its
        sentence: its entity is the company, so the shared names are `{acme}` and the
        only shared kind is the company kind. Without the sentence term this pair is
        refused with the unrelated headcount, which is why the term exists.
        """
        written = self._capacity_writes(
            "The Acme Licence permits 20 seats.", ("Acme Licence", "Acme"),
            "Twenty-five people need access to the Acme Licence.", ("Acme",),
            ("dev:licence", "organization"))
        assert len(written) == 1, (
            "a demand row whose SENTENCE names the licence must still be decided "
            f"against the ceiling; got {[v.get('verdict') for v in written]}")

    def test_a_declaration_supplied_bound_refuses_in_BOTH_document_orders(self) -> None:
        """⛔ THE FIRST CUT OF THE FIX WAS ORDER-DEPENDENT (re-review, P1 — MEASURED).

        When NEITHER side states a seat quantity, the module's own branch takes the
        ceiling from the DECLARATION (`spec.bound`). The first cut picked "the demand"
        with `b if a_states_cap and not b_states_cap else a`, which collapses to row `a`
        in exactly that branch — so with the licence row FIRST the sentence term matched
        the licence's OWN sentence and the gate was vacuous. Measured at that cut:
        *"The Acme licence covers our staff."* then *"Acme hired 25 people in 2025."*
        wrote a NAND; the same two rows REVERSED wrote none.

        A verdict that flips on document order is worse than either answer: the
        abstention is not inert (`held_pairs` feeds the cross-arm veto). Both orders must
        refuse the unrelated headcount, and the counterfactual must stay empty.
        """
        cap_row = ("The Acme licence covers our staff.", ("Acme Licence", "Acme"))
        other = ("Acme hired 25 people in 2025.", ("Acme",))
        for label, first, second in (("cap row first", cap_row, other),
                                    ("cap row last", other, cap_row)):
            written = self._capacity_writes(first[0], first[1], second[0], second[1],
                                            ("dev:licence", "organization"))
            assert written == [], (
                f"({label}) an unrelated headcount sharing only the company must not be "
                "read as demand against a declaration-supplied ceiling — the verdict "
                f"must not depend on document order; got {[v.get('verdict') for v in written]}")

    def test_the_shared_kind_is_matched_through_the_spelling_tolerant_matcher(self) -> None:
        """⛔ A RAW SET INTERSECTION DROPS THE KIND EVIDENCE (re-review, P2 — MEASURED).

        `_on_matches` strips the namespace from `on` and compares `_kind_tokens`, so
        `dev:licence`, `licence`, `Licence` and `DEV:LICENCE` are one kind everywhere in
        this module — but `set(kinds_a) & set(kinds_b)` requires exact equality first.
        Measured at the cut that shipped it: a genuine 20-seat vs 25-person conflict
        decided at `dev:licence` abstained at `licence`, `Licence` and `DEV:LICENCE` —
        the silent recall-loss class this file records 5 lines below, in the `sumBound`
        branch, as a P2 it had already fixed once.
        """
        for spelling in ("dev:licence", "licence", "Licence", "DEV:LICENCE"):
            verdict = check_pair(
                "The Acme Licence permits 20 seats.", "Twenty-five people need access.",
                constraints=[CAPACITY], subjects=["acme"],
                kinds_a={"dev:licence"}, kinds_b={spelling})
            assert verdict is not None and verdict.kind == "capacity", (
                f"a genuine capacity conflict must not depend on how the kind is spelled: "
                f"kinds_b={{{spelling!r}}} gave {verdict.kind if verdict else None}")

    def test_only_the_demand_the_arithmetic_consumes_must_name_the_pool(self) -> None:
        """⛔ REQUIRING EVERY DEMAND-CARRYING SIDE SILENCED A REAL CONFLICT (#14978 review
        cycle 3, P2 — MEASURED).

        When one side states the ceiling AND carries its own demand, the arithmetic
        consumes only the OTHER side's demand (`cap_a and not cap_b` reads `dem_b`
        alone). An `all(...)` over every demand-carrying side therefore demanded pool
        evidence from a side whose demand is never read:

          "Our enterprise plan holds 20 seats and serves 25 people."
          + "The Acme licence period starts in 2026 and 30 people are covered."

        decided `30 > 20` before the gate and went `held` after the `all(...)` cut — a
        genuine conflict recorded nowhere, feeding `held_pairs` and the cross-arm veto.
        The gate now reads the SAME `cap_a`/`cap_b`/`dem_a`/`dem_b` the arithmetic does,
        so it cannot drift from it. The fabrication below must stay refused: narrowing to
        `any` instead re-opens it (measured: `30 > 20` written under `any`).
        """
        genuine = self._capacity_writes(
            "Our enterprise plan holds 20 seats and serves 25 people.",
            ("Acme Enterprise Plan", "Acme"),
            "The Acme licence period starts in 2026 and 30 people are covered.",
            ("Acme",), ("dev:licence", "organization"))
        assert len(genuine) == 1, (
            "30 people against a 20-seat ceiling IS the declared conflict, even though "
            "the ceiling side also carries a demand the arithmetic never reads; got "
            f"{[v.get('verdict') for v in genuine]}")

        fabrication = self._capacity_writes(
            "The Acme licence permits 20 seats and we hired 25 people.",
            ("Acme Licence", "Acme"),
            "Acme hired 30 people.", ("Acme",), ("dev:licence", "organization"))
        assert fabrication == [], (
            "the unconsumed-demand narrowing must not become an `any`: an unrelated "
            "headcount must still be refused")

    def test_a_generator_of_subjects_is_not_consumed_by_the_first_constraint(self) -> None:
        """⛔ `Iterable[str]` LETS A CALLER PASS A GENERATOR, AND IT WAS CONSUMED ONCE
        (#14978 review cycle 3, P2 — MEASURED).

        Each declared spec re-read the SAME iterable, so the second constraint's gate saw
        a spent generator — read as "no shared evidence" — and decided against a pair the
        first had refused. Measured: `subjects=(s for s in ("acme",))` with two capacity
        specs returned `incompatible_under_constraint` where `subjects=["acme"]` returned
        `None`. `check_pair` materialises it once now, so both forms must agree.
        """
        loose = ConstraintSpec(id="loose", kind="capacity", on="dev:licence",
                               bound=1000, unit="seat",
                               capacity_by_unit={"seat": "person"})
        rows = dict(a="The Acme licence permits 20 seats.",
                    b="Acme hired 25 people in 2025.",
                    constraints=[loose, CAPACITY], kinds_a={"dev:licence"},
                    kinds_b={"organization"})
        as_generator = check_pair(subjects=(s for s in ("acme",)), **rows)
        as_list = check_pair(subjects=["acme"], **rows)
        assert as_generator is None and as_list is None, (
            "a spent generator must not change the verdict: the pair shares only the "
            f"company, so both forms must abstain; got generator={as_generator} "
            f"list={as_list}")

    def test_a_capacity_rows_unit_anchors_a_scope(self) -> None:
        """`capacity` is one of the two kinds this engine COMPUTES, so its unit must
        anchor generator 1 (#14978 review round 18, finding 2). It was omitted, so a pack
        declaring a licence ceiling contributed no units at all."""
        batch = _batch("The vendor licence is 20 seats.",
                       "The acme licence is 25 seats.",
                       entities=(("vendor licence",), ("acme licence",)))
        scopes = nand_candidates(
            batch,
            [{"name": "vendor licence", "kind": ""}, {"name": "acme licence", "kind": ""}],
            constraints=[CAPACITY])
        assert "shared_constraint" in {s.get("generator") for s in scopes}, (
            "a declared capacity's unit must anchor a candidate scope; generators="
            f"{[s.get('generator') for s in scopes]}")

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
        """The DOCUMENTED direction: key = capacity unit, value = demand unit.

        ⛔ THIS ARM USED TO PIN THE INVERTED SHAPE AS VALID (#14978 review round 9,
        finding F4b). `_declared_verdict` reads only entries KEYED BY the capacity
        unit, so `{person: seat}` contributed nothing and the rule could never fire —
        while validation said the manifest was clean. A test that asserts the broken
        shape is acceptable is a fixture that protects the defect, so it is inverted
        here and the refusal is pinned beside it.
        """
        assert validate_constraint_rows([{
            "id": "licence-seats", "type": "capacity", "on": "dev:licence",
            "bound": 20, "unit": "seat",
            "capacityByUnit": {"seat": "person"}}], "dev") == []

    def test_an_inverted_capacity_mapping_is_refused_as_inert(self) -> None:
        """A mapping no entry of which is keyed by the capacity unit cannot fire.

        The load must say so, because the alternative is the failure this module's own
        docstring forbids: a rule that validated, loaded, and never fired.
        """
        errors = validate_constraint_rows([{
            "id": "licence-seats", "type": "capacity", "on": "dev:licence",
            "bound": 20, "unit": "seat",
            "capacityByUnit": {"person": "seat"}}], "dev")
        assert errors and "inert" in errors[0]
        # A mapping keyed by nothing recognisable is refused for the same reason.
        assert validate_constraint_rows([{
            "id": "x", "type": "capacity", "on": "dev:licence", "bound": 20,
            "unit": "seat", "capacityByUnit": {"wibble": "wibble"}}], "dev")

    def test_a_non_finite_bound_is_refused_at_load(self) -> None:
        """`.inf`/`.nan` passed the first cut's `float(bound)` check.

        ⛔ THE ARITHMETIC CANNOT HOLD EITHER (#14978 review round 9, finding F4).
        `_declared_verdict` converts with `Fraction(str(bound))`, and
        `Fraction('inf')` raises `ValueError` outside every `except` — one pack typo
        would lose the NAND stage for the whole capture, and the cross-arm veto would
        then read an EMPTY held set and pass the extraction arm's NANDs unvetted.
        Measured at `cfe05183`: all three spellings validated with `errors=[]`.
        """
        for bound in (float("inf"), float("-inf"), float("nan"), "inf", "nan", "-inf"):
            errors = validate_constraint_rows([{
                "id": "c", "type": "sumBound", "on": "a:b",
                "unit": "pct", "bound": bound}], "dev")
            assert errors and "FINITE" in errors[0], (bound, errors)
        # …and a finite bound is still accepted, so the refusal is not a blanket one.
        assert validate_constraint_rows([{"id": "c", "type": "sumBound",
                                          "on": "a:b", "unit": "pct",
                                          "bound": 100}], "dev") == []

    def test_a_yaml_manifest_reads_the_on_key_in_both_spellings(self) -> None:
        """⛔ PyYAML PARSES AN UNQUOTED `on:` AS THE BOOLEAN `True` (#14978 review
        round 9, finding 1). Nothing in this suite exercised the YAML path — every
        constraint here is a Python dict, where `"on"` is a string — so the template's
        own documented example was rejected by `pack validate` with "missing `on`",
        naming a key that was present in the file.
        """
        import yaml

        quoted = yaml.safe_load(
            'id: c\nkind: sumBound\n"on": dev:licence\nunit: pct\nbound: 100\n')
        bare = yaml.safe_load(
            'id: c\nkind: sumBound\non: dev:licence\nunit: pct\nbound: 100\n')
        # The trap, asserted rather than assumed: the unquoted key really is boolean.
        assert quoted["on"] == "dev:licence"
        assert bare[True] == "dev:licence" and "on" not in bare
        # …and BOTH spellings load, so an existing manifest keeps working.
        for row in (quoted, bare):
            assert validate_constraint_rows([row], "dev") == [], row
        assert _row_on(bare) == "dev:licence"

    def test_the_shipped_template_example_validates_as_a_real_pack(self) -> None:
        """The template is the artefact a pack author copies, so it must load.

        ⛔ MEASURED FAILURE AT `cfe05183` (#14978 review round 9, finding 1): scaffold
        a pack, paste the template's own `constraints:` example verbatim, and
        `tortoise pack validate` refused it with "missing `on`". The template is not
        itself compiled ( `PackRegistry` skips `_`-prefixed directories), so no gate
        saw it.
        """
        from pathlib import Path

        import yaml

        template = Path(__file__).resolve().parent.parent / "packs/_template/manifest.yaml"
        text = template.read_text(encoding="utf-8")
        # The example lives in a comment block; uncomment exactly its `constraints:`
        # body and load it the way a pack author's file would be loaded.
        block: list[str] = []
        capture = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#   constraints:"):
                capture = True
                block.append("constraints:")
                continue
            if capture and stripped.startswith("#     "):
                # `#     - id: …` → `  - id: …` (a sequence item under the key)
                block.append("  " + stripped[1:])
                continue
            if capture and stripped.startswith("#"):
                break
            if capture and stripped:
                break
        assert len(block) > 5, "the template's constraints example was not found"
        parsed = yaml.safe_load("\n".join(block))
        assert parsed["constraints"], "the example block parsed to no constraints"
        assert validate_constraint_rows(parsed["constraints"], "template") == []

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

    def test_the_declared_vocabulary_can_only_answer_one(self) -> None:
        """⛔ `None` IS NOT "many" (#14978 review round 21, finding 5).

        The docstring promised `"one"`/`"many"`, but `_CARDINALITY_KINDS` is
        `("exclusive", "singleOwner")` and BOTH narrow cardinality to one — no declared
        token says "many", so the function could only ever return `"one"`. The contract
        is narrowed in the docstring; this pins it, so widening it silently (or a caller
        reading `None` as "many") reds.
        """
        exclusive = ConstraintSpec(id="only-one", kind="exclusive", on="team:lead")
        assert slot_cardinality("team:lead", [exclusive]) == "one"
        assert slot_cardinality("team:lead", [PICK]) is None
        for declared in ([PICK], [exclusive], [PICK, exclusive]):
            assert slot_cardinality("decision:pick", declared) in ("one", None)
            assert slot_cardinality("decision:pick", declared) != "many"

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

    def test_the_pool_rule_is_what_stops_a_bare_percentage_not_the_role_guard(self) -> None:
        """⛔ THIS ARM IS WHY THE POOL RULE IS PINNED SEPARATELY (#14978 review round 9,
        finding 2).

        The fixture above (`"Revenue grew 60%"` / `"Costs fell 50%"`) is refused by the
        ROLE guard — `grew`/`fell` are attainments — so deleting `_sum_term`'s
        "a bare percentage names no pool" rule left all 98 tests green while the
        declared leg minted `60 + 70 = 130 pct` from two bare allocation shares.
        Here the role guard PASSES (both sides are allocations) and the only thing
        left that can refuse the pair is the pool rule.
        """
        assert check_pair("We spend 60%.", "We spend 70%.",
                          constraints=[SUMBOUND],
                          subjects=["portfolio:allocationTarget"]) is None

    def test_the_less_than_comparator_decides_at_the_bound(self) -> None:
        """⛔ `<` IS A LEGAL COMPARATOR WITH NO COVERAGE (#14978 review round 9,
        finding 7).

        `declared_constraints._COMPARATORS` is `("<=", "<")` and the template
        documents both ("100 % is a ceiling, < is a limit"), but every arm used the
        default `<=`. Forcing `<=` behaviour onto both kept the suite green, so a pack
        declaring `<` could silently become `<=` — 40 + 60 = 100 flipping from "no
        verdict" to "verdict" — and nothing red.
        """
        def _spec(comparator: str) -> ConstraintSpec:
            return ConstraintSpec(id="cap", kind="sumBound", on="team:budget",
                                  bound=100, unit="pct", comparator=comparator)

        a, b = "We spend 40% of the budget.", "We spend 60% of the budget."
        under = "We spend 59% of the budget."
        # `<` is a limit: exactly at the bound is over it.
        lt = check_pair(a, b, constraints=[_spec("<")], subjects=["team:budget"])
        assert lt is not None and lt.bound == 100
        # `<=` is a ceiling: exactly at the bound is NOT over it.
        assert check_pair(a, b, constraints=[_spec("<=")], subjects=["team:budget"]) is None
        # …and `<` still abstains under the bound, so the arm above is not vacuous.
        assert check_pair(a, under, constraints=[_spec("<")], subjects=["team:budget"]) is None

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
        # ⛔ and it still reads as an UNKNOWN SCOPE, the class `status` was refused
        # with — a refused-with-reason scope must not read as a different failure.
        assert "unknown scope" in errors[0], errors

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
        # ⛔ ONE FAILURE, ONE WARNING (#14978 review round 21, finding 2). The specific
        # arm appended its message and the `constraints is None` fallback then appended
        # the GENERIC one too, so the receipt carried two lines for one event and the
        # second contradicted the first's detail.
        announced = [w for w in result.get("warnings", [])
                     if "declared business constraints" in w]
        assert len(announced) == 1, announced
        assert "RuntimeError" in announced[0], announced

    def test_a_catalog_that_loads_as_None_is_announced_exactly_once(self) -> None:
        """The other arm of the same decision (#14978 review round 21, finding 2).

        Making ONE failure produce ONE warning must not be done by deleting the generic
        line: a loader that ANSWERS `None` (the documented "catalog could not be read")
        still has to be announced, because silence there reads as a clean run over a
        rule set nobody looked up. Exactly one line, and it is the generic one — there
        is no exception to name.
        """
        import tortoise.connection_dispatch as dispatch
        import tortoise.declared_constraints as dc

        original = dc.declared_constraints
        try:
            dc.declared_constraints = lambda *_a, **_k: None
            result = dispatch.dispatch_connections(_batch(
                "The battery is replaceable.", "The battery is not replaceable."))
        finally:
            dc.declared_constraints = original
        announced = [w for w in result.get("warnings", [])
                     if "declared business constraints" in w]
        assert len(announced) == 1, announced
        assert "could not be read" in announced[0]


# ── second review round: the leg's own fail-opens, pinned ─────────────────
class TestSecondReviewRound:
    """Each arm here reds on the defect the second fresh-context review measured.

    Verified before fixing, and each assertion was run against the pre-fix code
    where it failed for the stated reason.
    """

    def test_a_pair_found_in_two_scopes_writes_one_nand(self) -> None:
        """NEW-1 — the dedupe kept ASSERTIONS, and `triage_pairs` re-enumerates pairs.

        Measured on the pre-fix module: a plain 3-point batch with no constraints and
        no model produced TWO NAND operator rows for ONE distinct pair and counted
        `stats.pairs` 4 for 3 distinct pairs. The rows go to the write payload, so the
        duplicate reached the writer and the receipt counted one contradiction twice.
        `main` could not do this (question_scope partitions by exact entity set), so it
        was a regression this PR introduced.
        """
        batch = _batch("The battery is replaceable.",
                       "The battery is not replaceable.",
                       entities=(("battery policy", "firmware"),
                                 ("battery policy", "firmware")))
        batch["points"].append({"content": "Firmware ships on Fridays.",
                                "about_entities": ["battery policy"]})
        ents = [{"name": "battery policy", "kind": ""},
                {"name": "firmware", "kind": ""}]
        scopes = nand_candidates(batch, ents, constraints=None)
        verdicts, stats = triage_pairs(scopes, constraints=None)
        ours = [v for v in verdicts if writes_nand(v)]
        distinct = {frozenset((v["a"], v["b"])) for v in ours}
        assert len(ours) == len(distinct), (
            f"{len(ours)} NAND rows for {len(distinct)} distinct pairs — the same pair "
            "is written more than once, and the rows go to the operator payload")
        # …and no pair is COUNTED more than once either. Three distinct content pairs
        # exist in this batch (battery×2 members of both scopes, plus firmware); the
        # pre-fix module counted 4, because the battery pair was asked in both scopes.
        expected = {frozenset((a["content"], b["content"]))
                    for scope in scopes
                    for i, a in enumerate(scope["assertions"])
                    for b in scope["assertions"][i + 1:]}
        assert stats["pairs"] == len(expected), (
            f"stats.pairs={stats['pairs']} but only {len(expected)} distinct pairs "
            "exist — a pair found by two generators is asked, and counted, once")
        assert len(expected) == 3, expected

    def test_a_declared_constraint_gates_on_its_declared_kind(self) -> None:
        """NEW-2 — `spec.on` was never read: the rule applied to ANY pair carrying its unit.

        Measured on the pre-fix module: a `sumBound` on `allocationTarget` with
        `unit: pct` fired on *"we spend 30 % on marketing"* + *"growth was 71 % last
        year"* and `writes_nand` let it land as a NAND — the fabricated-contradiction
        class #14924 exists to remove, re-created by the seam that fixes it.
        """
        allocation = ConstraintSpec(
            id="allocation-targets", kind="sumBound", on="myapp:allocationTarget",
            bound=100, unit="pct", scope=("period",))
        marketing = "We spend 30% on 2027 marketing."
        growth = "Growth was 71% in 2027."
        assert check_pair(marketing, growth, constraints=[allocation],
                          subjects=["acme"]) is None, (
            "neither statement is an `allocationTarget`; a declared rule must not "
            "apply to a pair that is not about the kind it ranges over")
        # ⛔ AND A MATCHING KIND IS NOT A LICENCE TO WAIVE THE POOL GUARD (#14978
        # review round 4, finding 3). The earlier assertion here required a verdict
        # for this pair when the subjects matched the declared kind — but 30 % and
        # 71 % are GROWTH RATES, not shares of one whole, and the waiver that made
        # them fire minted `sumBound 30 + 71 = 101 pct`. A kind label says the pair is
        # ABOUT that kind; it says nothing about whether a percentage is a share of
        # it. With the waiver gone, this pair abstains on that one ground, and a pair
        # of real shares of one stated pool is what makes the declared rule fire.
        assert check_pair(marketing, growth, constraints=[allocation],
                          subjects=["myapp:allocationTarget"]) is None, (
            "a growth rate is not a share of a pool, whatever kind the pair carries")
        shares = ConstraintSpec(
            id="allocation-targets", kind="sumBound", on="myapp:allocationTarget",
            bound=50, unit="pct", scope=("period",))
        assert check_pair("We spend 40% of the 2027 marketing budget.",
                          "We spend 30% of the 2027 marketing budget.",
                          constraints=[shares],
                          subjects=["myapp:allocationTarget"]) is not None, (
            "…and the declared rule MUST fire on real shares of one stated pool")

    def test_a_period_scope_applies_to_a_capacity_too(self) -> None:
        """NEW-3 — the period guard lived in the `sumBound` branch only.

        `validate_constraint_rows` accepts `scope` on any kind, so a pack declaring
        "comparable only in the same period" on a capacity got Q1 compared against Q2
        and a NAND written across them.
        """
        scoped = ConstraintSpec(
            id="licence-seats", kind="capacity", on="dev:licence", bound=20,
            unit="seat", capacity_by_unit={"seat": "person"}, scope=("period",))
        assert check_pair("The vendor licence is 20 seats in Q1 2027.",
                          "Twenty-five people need access in Q2 2027.",
                          constraints=[scoped]) is None, (
            "two different quarters never compete — the declared period scope must be "
            "honoured by every kind that accepts it")

    def test_an_unknown_comparator_is_refused_for_a_capacity(self) -> None:
        """NEW-6 — `comparator` was validated for `sumBound` only, and `capacity` reads it.

        Measured on the pre-fix module: `comparator: banana` (and `>`, and `==`) passed
        validation and silently meant `<`, turning a pair of EQUAL values from "no
        verdict" into "verdict" — a malformed declaration changing the rule instead of
        being a load error.
        """
        for bad in ("banana", ">", "=="):
            errors = validate_constraint_rows([{
                "id": "l", "type": "capacity", "on": "dev:licence", "bound": 20,
                "unit": "seat", "comparator": bad}], "dev")
            assert errors and "comparator" in errors[0], (
                f"comparator {bad!r} must be a LOAD error on a capacity too — "
                "otherwise it silently decides the comparison")

    def test_the_scopes_are_closed_to_what_is_read(self) -> None:
        """NEW-4 / F5 — a scope no evaluator consults is not a constraint.

        `currency`'s branch was DEAD (its first two conjuncts made the third
        impossible) and `extract_quantities` never produces a money quantity, so the
        token had no domain at all. Both it and `status` are refused at load.
        """
        for scope in ("currency", "status"):
            errors = validate_constraint_rows([{
                "id": "x", "type": "sumBound", "on": "a:b", "bound": 100,
                "unit": "pct", "scope": [scope]}], "dev")
            assert errors and "unknown scope" in errors[0], scope

    def test_a_packs_description_rides_the_decision_record(self) -> None:
        """NEW-7 — the shipped template promises this; `as_record()` had no such key."""
        described = ConstraintSpec(
            id="licence-seats", kind="capacity", on="dev:licence", bound=20,
            unit="seat", capacity_by_unit={"seat": "person"},
            description="a seat licence admits one person")
        verdict = check_pair("The vendor licence is 20 seats.",
                             "Twenty-five people need access to the tool.",
                             constraints=[described])
        assert verdict is not None
        assert verdict.as_record()["description"] == "a seat licence admits one person"


class TestTheDeclaredGateReachesTheProductPath:
    """Round-3 findings 1-2: the gate must be the PAIR's entities, in either spelling.

    The first cut of the `on` gate took the enclosing scope's `subject` label — which
    for generator 1 is the synthetic `constraint:<unit>` and for generator 3 is one
    entity chosen alphabetically. Because a pair is now asked exactly ONCE (the
    cross-scope dedupe), gating on that label silently suppressed TRUE declared rules:
    measured `held` with 0 NAND rows for a pair both points state as an
    `allocationTarget`. A fail-closed recall loss in exactly the direction #14924
    exists to fix, hitting 100 % of generator-1 pairs by construction.
    """

    def test_a_true_declared_rule_fires_through_the_candidate_generators(self) -> None:
        # ⛔ A BOUND BELOW 100 ON PURPOSE (#14978 review round 6, finding 5). With
        # 60 % + 70 % the IMPLICIT share rule decides the pair (>100 of one pool), so
        # suppressing the declared rule entirely left this arm green — the assertion
        # read as covering the `on` gate and covered only the arithmetic. 40 + 30 is
        # UNDER 100, so only the pack's 50 % ceiling can make the pair impossible.
        allocation = ConstraintSpec(
            id="allocation-targets", kind="sumBound", on="myapp:allocationTarget",
            bound=50, unit="pct", scope=("period",))
        # ⛔ The POOL is stated in both sides' text on purpose (#14978 review round
        # 5, finding 1): a bare percentage is refused by the pool rule, which has its
        # own arms.
        batch = _batch("Marketing takes 40% of the mandate in 2027.",
                       "Engineering takes 30% of the mandate in 2027.",
                       entities=(("allocationTarget", "mandate"),
                                 ("allocationTarget", "mandate")))
        ents = [{"name": "allocationTarget", "kind": ""}, {"name": "mandate", "kind": ""}]
        verdicts, stats = triage_pairs(
            nand_candidates(batch, ents, constraints=[allocation]),
            constraints=[allocation])
        written = [v for v in verdicts if writes_nand(v)]
        assert len(written) == 1, (
            "a pair BOTH points state as an `allocationTarget` must fire the declared "
            f"rule through the generators; got {len(written)} NAND rows and "
            f"constraint={stats['constraint']}")
        assert written[0]["constraint"]["constraint"] == "allocation-targets", (
            "the DECLARED rule must be what decides — the implicit share rule is "
            "out of reach at 70 % of one pool, so anything else is another leg")
        assert stats["constraint"] == 1

    def test_a_capacity_rule_fires_when_both_statements_share_one_entity(self) -> None:
        """⛔ THE KINDS WERE DROPPED ON THE MOST COMMON PAIR SHAPE (#14978 review round
        9, finding 3).

        `nand_candidates` attached `kinds` to ITS rows; `question_scope` rebuilt its
        rows from `_assertion_rows` with no `kinds` at all — and generator 2 is inserted
        BEFORE generator 3, while the content-pair dedupe keeps the FIRST copy. So when
        both assertions were about the SAME entity, the kinds-less generator-2 copy won
        and `_triage_one` computed `pair_subjects` with no kind in it: the declared
        rule's `on` gate could never match a KIND.

        ⛔ THE ENTITY IS NAMED SO IT DOES NOT SPELL THE KIND (#14978 review round 10,
        finding 3). The first cut of this arm used `"acme licence"` — and `_on_matches`
        also matches the entity NAME, so the rule fired at the OLD head too and the
        verdict assertion discriminated nothing. `"acme enterprise plan"` is a
        `licence` whose name contains no `licence`, so only the KIND can carry the gate.
        Measured at `cfe05183`: `kinds=[]` and NO NAND; at `dd9eec08`: the NAND below.
        """
        licence = ConstraintSpec(id="licence-seats", kind="capacity",
                                 on="dev:licence", bound=20, unit="seat",
                                 capacity_by_unit={"seat": "person"})
        name = "acme enterprise plan"
        # ⛔ BOTH sides name the SAME entity — that is the whole point of the arm.
        batch = _batch("The acme enterprise plan is 20 seats.",
                       "Twenty-five people need access.",
                       entities=((name,), (name,)))
        ents = [{"name": name, "kind": "licence"}]
        scopes = nand_candidates(batch, ents, constraints=[licence])
        assert scopes, "the pair produced no candidate scope"
        kinds = [sorted(a.get("kinds") or ()) for a in scopes[0]["assertions"]]
        assert kinds == [["licence"], ["licence"]], (
            "the pair's declared KINDS must survive the generator dedupe — without "
            f"them the `on` gate cannot match; got {kinds}")
        verdicts, stats = triage_pairs(scopes, constraints=[licence])
        written = [v for v in verdicts if writes_nand(v)]
        assert len(written) == 1, (
            "20 seats against 25 people is impossible under the declared capacity "
            f"rule; got {len(written)} NAND rows, stats={stats}")
        assert written[0]["constraint"]["constraint"] == "licence-seats"

    def test_two_demand_statements_do_not_become_a_capacity_verdict(self) -> None:
        """⛔ ENABLING THE KIND GATE MADE A FABRICATION REACHABLE (#14978 review round
        10, finding 2).

        The `neither side states a capacity` branch supplies the pack's bound and takes
        `max(dem_a + dem_b)`, so with kinds now reaching the gate, *"the plan covers 25
        people"* beside *"the plan covers 30 people"* became `30 > 20` — a NAND between
        two compatible statements (a plan covering 30 covers 25). With demand on BOTH
        sides there is no capacity in the pair to compare against, so the branch
        abstains; the case it exists for is one side stating demand and the other
        stating nothing numeric.
        """
        licence = ConstraintSpec(id="licence-seats", kind="capacity",
                                 on="dev:licence", bound=20, unit="seat",
                                 capacity_by_unit={"seat": "person"})
        name = "acme enterprise plan"
        batch = _batch("The plan covers 25 people.", "The plan covers 30 people.",
                       entities=((name,), (name,)))
        scopes = nand_candidates(batch, [{"name": name, "kind": "licence"}],
                                 constraints=[licence])
        verdicts, _stats = triage_pairs(scopes, constraints=[licence])
        written = [v for v in verdicts if writes_nand(v)]
        assert not written, (
            "two demand statements are compatible and must not become a capacity "
            f"verdict; got {[w.get('constraint', {}).get('expression') for w in written]}")

    def test_a_camelcase_kind_matches_a_spaced_entity_name(self) -> None:
        """Round-3 finding 2 — `allocationTarget` vs "allocation target", both ways."""
        from tortoise.constraint_incompatibility import _on_matches

        assert _on_matches("myapp:allocationTarget", ["allocation target"])
        assert _on_matches("myapp:allocationTarget", ["allocationTarget"])
        assert _on_matches("dev:licence", ["vendor licence"])
        assert not _on_matches("myapp:allocationTarget", ["acme"]), (
            "the gate must still refuse a pair that is not about the declared kind")

    def test_two_distinct_instances_of_the_declared_kind_fire(self) -> None:
        """Round-4 finding 1 — `on` names a KIND, and the kind is on `entity["kind"]`.

        The documented case is *"the kind whose instances are the terms"*: two
        different instances of the declared kind share NO entity, so a gate built from
        `about_entities` names alone held them and wrote nothing — the class #14924
        exists to remove, one level deeper than round 3. `nand_candidates` receives
        `entities` with their kinds, so the rows carry them.
        """
        # A bound below 100, for the reason stated in the generator arm above: at
        # 60 + 70 the implicit rule pre-empts the declared one (#14978 review round 6,
        # finding 5).
        allocation = ConstraintSpec(
            id="allocation-targets", kind="sumBound", on="myapp:allocationTarget",
            bound=50, unit="pct", scope=("period",))
        batch = {
            "points": [
                {"content": "Marketing allocation takes 40% of the mandate in 2027.",
                 "about_entities": ["Marketing allocation"]},
                {"content": "Engineering allocation takes 30% of the mandate in 2027.",
                 "about_entities": ["Engineering allocation"]},
            ], "events": [], "entities": [], "operators": [], "relations": [],
        }
        ents = [{"name": "Marketing allocation", "kind": "myapp:allocationTarget"},
                {"name": "Engineering allocation", "kind": "myapp:allocationTarget"}]
        verdicts, stats = triage_pairs(
            nand_candidates(batch, ents, constraints=[allocation]),
            constraints=[allocation])
        assert len([v for v in verdicts if writes_nand(v)]) == 1, (
            "two instances of the DECLARED KIND must fire its rule even though they "
            "share no entity — `on` names a kind, not a name")
        assert stats["constraint"] == 1
        fired = [v for v in verdicts if writes_nand(v)]
        assert fired[0]["constraint"]["constraint"] == "allocation-targets", (
            "the declared rule must be the decider, not the implicit share rule")

    def test_an_unrelated_entity_kind_still_refuses_the_rule(self) -> None:
        """…and the fabrication stays refused THROUGH THE PRODUCT PATH, not just
        `check_pair`: the pair's entities carry a kind, it is simply not the declared
        one."""
        allocation = ConstraintSpec(
            id="allocation-targets", kind="sumBound", on="myapp:allocationTarget",
            bound=100, unit="pct", scope=("period",))
        batch = {
            "points": [
                {"content": "We spend 30% on 2027 marketing.",
                 "about_entities": ["acme"]},
                {"content": "Growth was 71% in 2027.", "about_entities": ["acme"]},
            ], "events": [], "entities": [], "operators": [], "relations": [],
        }
        ents = [{"name": "acme", "kind": "organisation"}]
        verdicts, _stats = triage_pairs(
            nand_candidates(batch, ents, constraints=[allocation]),
            constraints=[allocation])
        assert not [v for v in verdicts if writes_nand(v)]


# ── the fourth review round: what the arithmetic leg must NOT decide ──────
class TestWhatTheImplicitLegMustNotDecide:
    """Each arm re-tests a false assertion measured at `26a13b7e4`, with the pre-fix
    reading quoted. The implicit share rule is a tautology of a SHARE — these are the
    three ways a pair can look like two shares and not be two allocations."""

    def test_two_options_are_not_two_shares(self) -> None:
        """⛔ OPTIONS NEVER CONFLICT (#14978 review round 18, finding 1).

        Measured before the fix, with the decider forced NEUTRAL so any write can only
        come from this leg: *"We could take 60 % of the budget for marketing"* beside
        *"We could take 70 % for sales"* summed to `60 + 70 = 130 % of one budget — more
        than there is`, and `dispatch_connections` WROTE the NAND. Both are options;
        neither side asserts a draw, so nothing is over-allocated. That is the audit's
        class (b) "legitimate options, one decision" — a fabricated conflict on a
        decision nobody contested, which is the defect `#14924` exists to remove.

        The issue's own design record states the rule this pins, verbatim: "Options
        never conflict. Two possibilities ('we could go with A' / 'we could go with B')
        are not a conflict. A pick-one restriction must be *stated*; it is never
        inferred from 'could'."

        ⛔ THE GUARD MUST BE PAIR-LEVEL, and the control below is why: ONE hedge against
        one ASSERTION still decides. `test_a_hedge_is_not_read_as_the_month` pins that
        direction because refusing it was the measured `94 held / 0 written` recall
        loss, so a quantity-level modal refusal would have traded this fabrication for
        that recall loss.
        """
        hedged = [
            ("We could take 60% of the budget for marketing.",
             "We could take 70% of the budget for sales."),
            ("We might take 60% of the budget for marketing.",
             "We might take 70% of the budget for sales."),
            ("Under the base case we take 60% of the budget for marketing.",
             "Under the base case we take 70% of the budget for sales."),
        ]
        for a, b in hedged:
            assert check_pair(a, b) is None, (
                f"two options are not two draws on one pool: {a!r} + {b!r}")

        # …through the PRODUCT path, where the operator row is what moves EP.
        batch = _batch(hedged[0][0], hedged[0][1], entities=(("budget",), ("budget",)))

        def decider(items):
            return {items[0][0]: NLI_NEUTRAL}, {}

        out = dispatch_connections(batch, decider=decider)
        assert out["operators"] == [], (
            "two hedged options must write no operator row: "
            f"{out['operators']}")

        # Control 1: the same two shares ASSERTED still fire.
        assert check_pair("We take 60% of the budget for marketing.",
                          "We take 70% of the budget for sales.") is not None
        # Control 2: one hedge against one assertion still decides (the F10 pin).
        assert check_pair("We may take 60% of the budget.",
                          "Fund B takes 70% of the budget.") is not None

        # ⛔ A DATED MONTH IS NOT A MODAL (#14978 review round 19, finding 1). The guard
        # above is `IGNORECASE` over the sentence, so `May` — the MONTH — made a pair look
        # like two options and `check_pair` returned `None` before the arithmetic: *"In May
        # marketing takes 60 %"* beside *"In May sales takes 70 %"* reads as ONE period and
        # must fire. That was round 18's guard undoing the F10 fix above from the opposite
        # direction — F10 stopped a modal being read as a month, and this read a month as a
        # modal. `_CONTEXTUAL_MONTH` is the module's one definition of "this month is a
        # date", and it is what blanks the span.
        assert check_pair("In May marketing takes 60% of the budget.",
                          "In May sales takes 70% of the budget.") is not None, (
            "a dated month must not be read as a hedge")

        # ⛔ AND A TRUNCATED `at the very` IS `at the very LEAST` OFTEN ENOUGH TO MATTER
        # (#14978 review round 19, finding 3). `_SHARE`'s greedy pool capture ends the
        # match at `"… at the very"`, so the trailing-cap table's bare `at the very`
        # alternative matched the FLOOR spelling and dropped the quantity: a certain
        # 130 % became silence. A floor is not a cap.
        assert check_pair("Marketing takes 60% of the budget at the very least.",
                          "Sales takes 70% of the budget at the very least.") is not None, (
            "a lower bound's total is at least the sum — it must decide")
        assert check_pair("Marketing takes 60% of the budget at the very most.",
                          "Sales takes 70% of the budget at the very most.") is None, (
            "two CAPS are compatible — 55 + 60 satisfies both")
        # ⛔ AND THE FLOOR TEST MUST READ ITS WINDOW THE SAME WAY THE CAP TEST DOES
        # (#14978 review round 20). Round 19 tested a RAW 16-character tail while the cap
        # path tests a lstripped one, so ONE comma between the share and the phrase pushed
        # `least` out of the window, the floor test missed, and the truncated `at the very`
        # was then read as a CAP — the same silence, for the punctuation spelling.
        for joiner in (" ", ", ", "; "):
            assert check_pair(
                f"Marketing takes 60% of the budget{joiner}at the very least.",
                f"Sales takes 70% of the budget{joiner}at the very least.") is not None, (
                f"a floor joined by {joiner!r} must still decide")
        assert check_pair("Marketing takes 60% of the budget at the very minimum.",
                          "Sales takes 70% of the budget at the very minimum.") is not None
        # ⛔ AND A TRUNCATED `at the very` THAT IS FOLLOWED BY SOMETHING OTHER THAN A BOUND
        # IS NOT A CAP AT ALL: `at the very outset of the year` says nothing about the
        # share, and dropping the quantity turned a certain 130 % into silence.
        assert check_pair(
            "Marketing takes 60% of the budget at the very outset of the year.",
            "Sales takes 70% of the budget at the very outset of the year.") is not None, (
            "`at the very outset` bounds nothing about the share")

        # ⛔ AND AN ASSUMPTION-FRAMER IS NOT AN OPTION-FRAMER (#14978 review round 20).
        # `assuming`/`suppose` were in the table for one commit while `consider`/`if` were
        # deliberately excluded, which gave ONE construct two outcomes depending on the
        # synonym: *"Assuming the forecast holds, marketing takes 60%"* beside the same
        # about sales asserts two draws under ONE shared assumption — at least 130 % — and
        # must decide. The table now excludes every pure conditional, consistently.
        assert check_pair(
            "Assuming the forecast holds, marketing takes 60% of the budget.",
            "Assuming the forecast holds, sales takes 70% of the budget.") is not None

    def test_a_restatement_is_not_two_shares(self) -> None:
        """Pre-fix: `60% + 60% = 120% of one budget`. Byte-identical sides were
        refused (F4) but one wording change — an attribution wrapped around the same
        sentence — walked straight past that guard. The module's own decision model
        says a REPORT of a fact does not deny it."""
        assert check_pair(
            "Marketing takes 60% of the budget.",
            "According to the CFO, marketing takes 60% of the budget.") is None

    def test_a_restatement_with_a_comma_of_attribution_is_not_two_shares(self) -> None:
        """⛔ ONE COMMA DEFEATED THE GUARD (#14978 review round 9, finding 1).

        Round 5 normalised the NUMBER spellings but left the test on CHARACTER
        containment, and `_comparable` kept the punctuation — so the same fact with a
        trailing attribution walked past it:

        *"Marketing takes 60% of the budget."* beside *"Marketing takes 60% of the
        budget, according to the CFO."* summed to `60 + 60 = 120% of one budget` and
        wrote a NAND between one fact and itself. Measured at `cfe05183`; the guard now
        compares folded WORDS, so no punctuation can survive it.
        """
        assert check_pair(
            "Marketing takes 60% of the budget.",
            "Marketing takes 60% of the budget, according to the CFO.") is None

    def test_a_restatement_with_an_inserted_verb_is_not_two_shares(self) -> None:
        """The same guard, one inflection over (#14978 review round 9, finding 1).

        `"Fund A takes 60% of the budget."` beside `"Fund A will take 60% of the
        budget."` summed to 120 % before the fix: character containment cannot see
        through `will take` / `takes`, and neither can token identity. The key is now
        the SET of folded words, which is why this arm exists — and the control below
        proves the fold did not simply disarm the leg.
        """
        assert check_pair(
            "Fund A takes 60% of the budget.",
            "Fund A will take 60% of the budget.") is None

    def test_the_inflection_fold_does_not_disarm_a_real_conflict(self) -> None:
        """Control for the two arms above: different VALUES are still a conflict.

        Without this, a guard widened into `always True` would satisfy both restatement
        arms while silently losing every genuine share conflict.
        """
        verdict = check_pair("Marketing takes 60% of the budget.",
                             "Marketing takes 70% of the budget.")
        assert verdict is not None and verdict.constraint_id == SHARE_OF_ONE_WHOLE

    def test_the_fold_does_not_collapse_two_distinct_nouns(self) -> None:
        """⛔ A SUFFIX REWRITE IS NOT A LEMMATISER (#14978 review round 10, finding 1).

        The first cut of the fold also stripped `-ing`/`-ed`, which collided REAL words:
        `building`→`build`, `marketing`→`market`, `staffing`→`staff`. Two claimants of
        one whole at identical values then compared EQUAL and the conflict was
        suppressed — the mirror of the fabrication the guard exists to stop, and the
        worse direction. Both pairs below were `held` under that fold.
        """
        for a, b in (("The building takes 60% of the budget.",
                      "The build takes 60% of the budget."),
                     ("Marketing takes 60% of the budget.",
                      "Market takes 60% of the budget.")):
            verdict = check_pair(a, b)
            assert verdict is not None, (
                f"{a!r} / {b!r} are two claimants of one whole and must conflict; the "
                "fold collapsed one into the other")
            assert verdict.constraint_id == SHARE_OF_ONE_WHOLE

    def test_a_whole_spelling_and_a_percentage_are_one_fact(self) -> None:
        """⛔ ONE FACT, TWO SPELLINGS THE MODULE ITSELF SUPPORTS (#14978 review round 3,
        finding 1 — P1).

        `extract_quantities` reads *"the whole budget"* and *"100 % of the budget"* as
        the same `100 pct:budget`, but `_comparable` folded number words, percent
        spellings, numeric tokens and punctuation and NEVER this speller. So the
        restatement key differed and one fact reported twice summed to
        `100 + 100 = 200 % of one budget` and wrote a NAND — the same duplicate-ingest
        class the earlier rounds closed, one speller over.
        """
        for other in ("100% of the budget", "the full budget", "the entire budget"):
            assert check_pair(
                "The onboarding programme consumes the whole budget.",
                f"The onboarding programme consumes {other}.") is None, other

    def test_a_compound_sentence_is_not_swallowed_by_the_shorter_claim(self) -> None:
        """⛔ TOKEN CONTAINMENT ALONE SUPPRESSED A REAL CONFLICT (#14978 review round 3,
        finding 2).

        *"Fund A takes 60 % of the budget."* is a token-subset of *"Fund A takes 60 % of
        the budget AND Fund B takes 60 % of the budget."*, so a compound sentence naming
        a second claimant compared as a restatement and a real 120 % vanished —
        invisible, because the same two claims split across two rows fire correctly. A
        restatement adds ATTRIBUTION, not CLAIMS, so the two sides must also carry the
        same number of percentage mentions.
        """
        verdict = check_pair(
            "Fund A takes 60% of the budget.",
            "Fund A takes 60% of the budget and Fund B takes 60% of the budget.")
        assert verdict is not None, (
            "the compound names a SECOND claimant, so it is a conflict, not a "
            "restatement of the shorter sentence")
        assert verdict.constraint_id == SHARE_OF_ONE_WHOLE
        # …and the plain attribution, which adds no claim, is still a restatement.
        assert check_pair(
            "Fund A takes 60% of the budget.",
            "According to the CFO, Fund A takes 60% of the budget.") is None

    def test_a_breakdown_is_not_a_second_claimant(self) -> None:
        """⛔ A COUNT OF CLAIMS CANNOT SEPARATE THESE TWO SHAPES (#14978 review round 5).

        *"Fund A takes 60% of the budget and Fund B takes 60%"* adds a second claimant
        that makes the sentence impossible (120 %). *"Sales takes 80%, and the remaining
        20% is allocated to marketing"* adds a claim that makes it WHOLE (100 %) — a
        breakdown, and one of the most ordinary document pairs there is. Both add one
        same-pool claim, so a count calls them the same thing and one of them is always
        wrong.

        The distinguishing fact is arithmetic: under containment the longer side asserts
        everything the shorter one does, so the pair can only conflict if the LONGER SIDE
        IS ITSELF IMPOSSIBLE. That needs no verb list and no inflection fold, which is
        why it is the test that is left.
        """
        assert check_pair(
            "Sales takes 80% of the budget.",
            "Sales takes 80% of the budget, and the remaining 20% of the budget is "
            "allocated to marketing.") is None, (
            "80 + 20 completes one whole — a breakdown, not a second claimant")
        # …and an attribution that adds a share of ANOTHER pool is still one fact.
        assert check_pair(
            "Marketing takes 60% of the budget.",
            "Marketing takes 60% of the budget and will spend 45% of the headcount on "
            "contractors.") is None

    def test_the_compound_claimant_still_conflicts_under_the_arithmetic_test(self) -> None:
        """Control for the arm above: 60 + 60 in ONE sentence is itself impossible."""
        verdict = check_pair(
            "Fund A takes 60% of the budget.",
            "Fund A takes 60% of the budget and Fund B takes 60% of the budget.")
        assert verdict is not None and verdict.constraint_id == SHARE_OF_ONE_WHOLE

    def test_two_different_claimants_of_one_whole_do_conflict(self) -> None:
        """The other half of the same distinction, so the restatement guard cannot be
        widened into silence: equal values are NOT the test. Two programmes each
        claiming the WHOLE budget are 200 % of one pool — a conflict."""
        verdict = check_pair(
            "The onboarding programme consumes the whole L&D budget.",
            "The certification drive consumes the whole L&D budget.")
        assert verdict is not None and verdict.constraint_id == SHARE_OF_ONE_WHOLE

    def test_a_measurement_base_is_not_an_allocation(self) -> None:
        """Pre-fix: *"gross margin was 70 % of revenue"* + *"operating margin was 60 %
        of revenue"* → `70% + 60% = 130% of one revenue`. Two coherent statements,
        and revenue is a BASE: percentages of it are independent, not exhaustive.
        An allocation pool is a closed vocabulary for exactly this reason."""
        assert check_pair("Gross margin was 70% of revenue.",
                          "Operating margin was 60% of revenue.") is None

    def test_full_time_is_not_a_hundred_percent_of_a_pool(self) -> None:
        """`_WHOLE`'s `full` is determiner-bound now. Pre-fix *"works full time"*
        matched as an exact 100 % share of a pool called `time` — an adverb of effort
        read as a claim on a pool, which is the misparse class the module refuses."""
        assert extract_quantities("Sam works full time.") == []
        assert check_pair("Sam works full time.", "Sam also works full time.") is None

    def test_a_matching_kind_is_not_a_licence_to_add_growth_rates(self) -> None:
        """Pre-fix, with a MATCHING declared kind: *"Marketing will grow 30%"* +
        *"Sales will grow 71%"* → `sumBound 30 + 71 = 101 pct`. A kind label says the
        pair is about that kind; it says nothing about whether a percentage is a share
        of it rather than a rate. The declared leg now requires the same pool evidence
        the implicit leg does."""
        allocation = ConstraintSpec(
            id="allocation-targets", kind="sumBound", on="myapp:allocationTarget",
            bound=100, unit="pct", scope=("period",))
        assert check_pair("Marketing will grow 30%.", "Sales will grow 71%.",
                          constraints=[allocation],
                          subjects=["myapp:allocationTarget"]) is None


class TestThePackBlockShape:
    def test_a_non_list_constraints_block_is_named_not_raised(self) -> None:
        """#14978 review round 4, finding 7 — `constraints: 5` raised
        `'int' object is not iterable` inside `enumerate`, `load_all`'s bare
        `except Exception` contained it, and the pack was isolated with that message.
        A named error is what the author can act on."""
        from tortoise.pack_registry import PackRegistry

        errors = PackRegistry("/tmp/nonexistent")._validate(
            {"namespace": "dev", "name": "Dev",
             "ontology": {"extends": "core", "constraints": 5}})
        assert errors and any("constraints must be a list" in e for e in errors), errors


# ── the fifth review round: the ROLE of a number, not the noun near it ─────
class TestTheRoleOfTheNumber:
    """The pool noun is not the test; the SENTENCE's role is. Each arm re-tests a
    measured defect at `05957d874`, with the pre-fix reading quoted."""

    def test_a_kind_spelled_like_an_allocation_does_not_unlock_the_waiver(self) -> None:
        """Round 5, finding 1 (HIGH). `_triage_one` puts the pair's KINDS in its
        subject set, so a kind spelled `team:budget` satisfied a subject-based waiver
        and two bare GROWTH RATES minted `sumBound 30 + 71 = 101 pct` through the
        capture path — the very pair the round-4 fix claimed to close."""
        allocation = ConstraintSpec(
            id="budget-100", kind="sumBound", on="team:budget", bound=100,
            unit="pct", scope=("period",))
        assert check_pair("Marketing will grow 30%.", "Sales will grow 71%.",
                          constraints=[allocation], subjects=["team:budget"]) is None
        # …and a bare percentage is not made a share by the kind either.
        assert check_pair("Marketing gets 60% here.", "Engineering gets 70% here.",
                          constraints=[allocation], subjects=["team:budget"]) is None

    def test_the_whole_time_is_duration_not_a_pool(self) -> None:
        """Round 5, finding 2. `whole`/`entire` are NOT unambiguous — `the whole time`
        and `the entire day` are adverbs of duration, so the whole-claim exemption
        that skipped the allocation vocabulary was itself the bug."""
        assert check_pair("Sam worked the whole time.", "Priya worked the whole time.") is None
        assert check_pair("The team waited the whole day.",
                          "The vendor waited the whole day.") is None
        # …while a real exhaustion claim still fires.
        assert check_pair("The onboarding programme consumes the whole L&D budget.",
                          "The certification drive consumes the whole L&D budget.") is not None

    @pytest.mark.parametrize("spelling", [
        "60 percent", "60 per cent", "60 %", "sixty percent",
    ])
    def test_a_restatement_in_another_number_spelling_is_still_a_restatement(
            self, spelling: str) -> None:
        """Round 5, finding 3. The guard compared RAW text while the extractor
        normalises these to one value, so one fact written twice summed to 120 %."""
        assert check_pair("Marketing takes 60% of the budget.",
                          f"According to the CFO, marketing takes {spelling} of the budget."
                          ) is None

    @pytest.mark.parametrize("pool", ["headcount", "hours", "licence seats"])
    def test_the_owner_s_class_two_resources_still_fire(self, pool: str) -> None:
        """Round 5, finding 4 — OVER-correction. The owner ruling on #14924 names
        budget, HEADCOUNT, HOURS and LICENCE SEATS as the class-2 resources; an
        allocation vocabulary that omitted three of them made the leg blind to three
        fifths of the class it was written for."""
        assert check_pair(f"Team A takes 60% of the {pool}.",
                          f"Team B takes 70% of the {pool}.") is not None

    def test_an_attainment_figure_is_not_an_allocation_of_its_base(self) -> None:
        """Round 5, finding 5 — the vocabulary was a NOUN test, so a measurement could
        name an allocation noun. Revenue at 60 % of budget beside costs at 70 % is a
        coherent (bad) business situation, not 130 % of one whole."""
        assert check_pair("Revenue is running at 60% of the budget.",
                          "Costs are running at 70% of the budget.") is None
        assert check_pair("Forecast is 60% of the budget.",
                          "Actuals are 70% of the budget.") is None


# ── the sixth review round: the pool, the role, and who decides ───────────
class TestThePoolAndTheRole:
    """Both halves of the guard are required, and a round-6 fix that kept only one of
    them reintroduced the other's family. Each arm re-tests a measured defect at
    `5d29445e7dc`."""

    @pytest.mark.parametrize("pool", ["time", "calls", "revenue", "agenda"])
    def test_a_pool_outside_the_closed_table_abstains(self, pool: str) -> None:
        """Round 6, finding 2 — dropping the pool vocabulary made EVERY noun a share
        pool: *"the build takes 60 % of the time"* beside *"testing takes 70 % of the
        time"* minted `130 % of one time` with no declaration at all."""
        assert check_pair(f"The build takes 60% of the {pool}.",
                          f"Testing takes 70% of the {pool}.") is None

    @pytest.mark.parametrize("verb", ["reached", "hit", "totalled", "equals"])
    def test_an_unlisted_attainment_verb_is_not_an_allocation(self, verb: str) -> None:
        """Round 6, finding 3 — the noun test was satisfied by the measurement's own
        base, so a DENY-list of cues could not close the family; the verb allow-list
        can, because a sentence it does not know abstains."""
        assert check_pair(f"Costs {verb} 60% of the budget.",
                          f"Revenue {verb} 70% of the budget.") is None

    def test_the_declared_leg_reads_the_same_role_evidence(self) -> None:
        """Round 6, finding 1 (HIGH) — the declared leg applied no role test, so two
        ATTAINMENTS were written as `sumBound 60 + 70 = 130 pct` whenever the pack's
        `on` named the pair's kind."""
        allocation = ConstraintSpec(
            id="budget-100", kind="sumBound", on="team:budget", bound=100,
            unit="pct", scope=("period",))
        assert check_pair("Revenue is running at 60% of the budget.",
                          "Costs are running at 70% of the budget.",
                          constraints=[allocation], subjects=["team:budget"]) is None

    def test_a_passive_allocation_still_fires(self) -> None:
        """Round 6, finding 7 — the pool capture ran on into the verb
        (`budget is taken`), so a TRUE 130 % abstained on a voice business prose uses."""
        assert check_pair("60% of the budget is taken by marketing.",
                          "Product takes 70% of the budget.") is not None

    @pytest.mark.parametrize("spelling", ["60.0%", "060%", "60,0%"])
    def test_a_numerically_equal_restatement_is_still_a_restatement(
            self, spelling: str) -> None:
        """Round 6, finding 6 — folding words and percent signs was not enough: the
        same value spelled `60.0`, `060` or `60,0` summed to 120 %."""
        assert check_pair("Marketing takes 60% of the budget.",
                          f"According to the CFO, marketing takes {spelling} of the budget."
                          ) is None


# ── the seventh review round: a third guard, and the role's SCOPE ─────────
class TestTheThirdGuardAndTheRolesScope:
    """The restatement test and the role test were each applied to one leg only (and
    the role to the whole sentence), so a measured defect stayed open one leg over."""

    def test_a_restatement_is_refused_even_when_a_declaration_applies(self) -> None:
        """Round 7, finding 1 (HIGH). `_is_restatement` was implicit-leg-only, so ONE
        fact reported twice — the round-4 reproduction — was written as
        `sumBound 60 + 60 = 120 pct` the moment a declared rule applied. No arm
        exercised a restatement WITH a declaration, which is why nothing redded."""
        allocation = ConstraintSpec(
            id="allocation-targets", kind="sumBound", on="portfolio:allocationTarget",
            bound=100, unit="pct", scope=("period",))
        assert check_pair("Marketing takes 60% of the mandate.",
                          "According to the CFO, marketing takes 60% of the mandate.",
                          constraints=[allocation]) is None
        assert check_pair("Marketing takes 60% of the mandate.",
                          "Marketing takes 60.0% of the mandate.",
                          constraints=[allocation]) is None

    @pytest.mark.parametrize("verb", ["got to", "gets to", "reached", "hit"])
    def test_an_attainment_verb_is_not_in_the_allocation_allow_list(self, verb: str) -> None:
        """Round 7, finding 2. `get/gets/got` were in the allow-list, so *"revenue got
        to 60 % of the budget"* — an attainment the module's own docstring names as
        excluded — wrote 130 % of one budget with no declaration at all."""
        assert check_pair(f"Revenue {verb} 60% of the budget.",
                          f"Costs {verb} 70% of the budget.") is None

    def test_an_allocation_verb_does_not_lend_its_role_to_another_clause(self) -> None:
        """Round 7, finding 3. The role was computed for the whole SENTENCE, so an
        allocation verb in one clause promoted an ATTAINMENT in another: the real
        allocations (20 % / 30 %) are compatible, and 60 + 70 was fabricated."""
        assert check_pair(
            "Marketing takes 20% of the budget, while revenue hit 60% of the budget.",
            "Sales takes 30% of the budget, while costs hit 70% of the budget.") is None
        # …and the real share in a multi-clause sentence still fires.
        assert check_pair(
            "Marketing takes 60% of the budget, while revenue hit 5% of the budget.",
            "Sales takes 70% of the budget.") is not None


# ── the eighth review round: the role must GOVERN the number ──────────────
class TestTheRoleGovernsTheNumber:
    """A list of connectives cannot be completed, and a token cannot be given a
    grammatical role. The role is positional now: the verb must sit within a few
    words of the percentage, before it (active) or inside the phrase (passive)."""

    @pytest.mark.parametrize("a,b", [
        # the pool noun was itself an allow-listed verb (`spend`/`spending`)
        ("Revenue hit 60% of the spend in 2027.", "Costs hit 70% of the spend in 2027."),
        # an allow-listed token in a NON-share role: an adjective…
        ("Revenue hit 90% of the allocated budget.", "Costs hit 30% of the allocated budget."),
        # …and a participle in another thought
        ("Using last year figures, revenue hit 90% of the budget.",
         "Using this year figures, costs hit 30% of the budget."),
        # connectives `_CLAUSE_SPLIT` did not know
        ("Marketing takes 20% of the budget yet costs reached 90% of the budget.",
         "Sales takes 30% of the budget."),
        ("Marketing takes 20% of the budget though costs reached 90% of the budget.",
         "Sales takes 30% of the budget."),
        ("Marketing takes 20% of the budget, costs reached 90% of the budget.",
         "Sales takes 30% of the budget."),
    ])
    def test_two_coherent_statements_are_not_a_contradiction(self, a: str, b: str) -> None:
        """Rounds 8 findings 1 and 2 (both HIGH) — six shapes that each wrote a NAND
        between statements that do not conflict."""
        assert check_pair(a, b) is None

    def test_a_pool_joined_by_and_keeps_its_head_noun(self) -> None:
        """Round 8, finding 4 — at a three-word capture, *"the sales and marketing
        budget"* became `sales and marketing` and the only recognisable word fell out,
        so a TRUE 130 % abstained."""
        assert check_pair("Marketing takes 60% of the sales and marketing budget.",
                          "Brand takes 70% of the sales and marketing budget.") is not None

    def test_the_passive_voice_still_fires(self) -> None:
        """The positional window must not lose the passive: *"60 % of the budget IS
        TAKEN by marketing"* carries its verb INSIDE the share phrase."""
        assert check_pair("60% of the budget is taken by marketing.",
                          "Product takes 70% of the budget.") is not None

    def test_the_on_gate_is_the_only_thing_that_can_refuse_a_wrong_kind(self) -> None:
        """Round 8, finding 3 — the two arms that claim to pin the `on` gate cannot red
        when its CALL SITE is removed, because the pool and role guards refuse those
        pairs anyway (measured: 98 passed under that mutation). This pair satisfies
        every other guard, so ONLY `_on_matches` can refuse it — and the control proves
        the pair is otherwise decidable."""
        rule = ConstraintSpec(
            id="licence", kind="sumBound", on="dev:licence", bound=50, unit="pct",
            scope=("period",))
        assert check_pair("Marketing takes 40% of the mandate.",
                          "Sales takes 30% of the mandate.",
                          constraints=[rule], subjects=["allocationTarget"]) is None, (
            "a rule declared on dev:licence must not decide a pair about allocationTarget")
        assert check_pair("Marketing takes 40% of the mandate.",
                          "Sales takes 30% of the mandate.",
                          constraints=[rule], subjects=["dev:licence"]) is not None, (
            "the same pair MUST decide when the declared kind is present — without this "
            "control the arm would pass with the whole declared leg suppressed")


# ── the ninth review round: the verb must OWN the number ──────────────────
class TestTheVerbMustOwnTheNumber:
    """A window that looks both ways, or a cue no window can contain, still lets the
    wrong token decide. Each arm re-tests a measured defect at `cfe0518322a`."""

    @pytest.mark.parametrize("a,b", [
        # a relative clause after the pool: an attainment with a verb bolted on
        ("Revenue hit 60% of the budget that we have allocated to marketing.",
         "Costs hit 70% of the budget that we have allocated to sales."),
        ("Revenue is 60% of the budget under the plan we allocated.",
         "Costs are 70% of the budget under the plan we allocated."),
        ("Revenue is 60% of the budget and we have allocated it to marketing.",
         "Costs are 70% of the budget and we have allocated it to sales."),
    ])
    def test_a_verb_after_the_pool_cannot_lend_the_role(self, a: str, b: str) -> None:
        """Round 9, finding 1 (HIGH) — the two-sided window counted the verb in the
        RELATIVE CLAUSE after the pool, so six of ten attainment shapes were written as
        a NAND. Nothing after the share phrase may lend a role."""
        assert check_pair(a, b) is None

    def test_a_share_spelled_in_number_words_still_fires(self) -> None:
        """Round 9, finding 3 (HIGH) — `verbatim` comes from `_digitise(text)` and the
        lookup searched the RAW text, so every share spelled in words abstained — a
        silent recall loss on the class this issue was filed for."""
        assert check_pair("Marketing takes sixty percent of the budget.",
                          "Sales takes fifty percent of the budget.") is not None

    def test_a_pool_followed_by_and_keeps_its_boundary(self) -> None:
        """Round 9, finding 4 — dropping `and` outright let the capture run into the
        next clause (`budget plan`), so a true 110 % abstained; the boundary rule keeps
        both this and `the sales and marketing budget`.

        ⛔ ONE-SIDED ON PURPOSE (#14978 review round 13, finding 3). As first written
        the trailing clause sat on BOTH sides, so both pools folded to the same string
        and the assertion held on an implementation with NO boundary rule at all — the
        "and" branch was in fact dead code inside an `if word in _POOL_STOP` that `and`
        never satisfies. A boundary test must put the clause on ONE side.
        """
        assert check_pair("Marketing takes 60% of the budget and the plan.",
                          "Sales takes 50% of the budget.") is not None, (
            "60 + 50 is 110 % of one budget whatever follows it")
        # …and the ``and`` that joins two NOUNS must not be a boundary.
        assert check_pair("Marketing takes 60% of the sales and marketing budget.",
                          "Sales takes 50% of the sales and marketing budget.") is not None

    def test_a_range_is_not_an_exact_share(self) -> None:
        """Round 13, finding 1 (P1) — a range end was read as the number.

        `40-70%` yields ONE quantity (the tail; the head has no `%` after it), so
        *"takes 40-70% of the budget"* beside *"sales takes 50%"* was minted as
        `70 + 50 = 120` while `40 + 50 = 90` is a consistent reading of the pair. The
        module's doctrine is exact-in / exact-out, silence otherwise, so a range
        contributes nothing and the leg abstains.
        """
        assert check_pair("The programme takes 40-70% of the budget.",
                          "Sales takes 50% of the budget.") is None
        assert check_pair("The programme takes 40% to 70% of the budget.",
                          "Sales takes 50% of the budget.") is None
        assert check_pair("Between 15 and 25 people need access.",
                          "Twenty people need access.") is None

    def test_a_cap_is_not_an_allocation(self) -> None:
        """Round 13, finding 2 — two UPPER BOUNDS are compatible and were summed.

        *"may take up to 60%"* beside *"may take up to 70%"* was written as 130 %,
        but 55 % + 60 % satisfies both caps. Reachable through the product path
        (measured: `nand_candidates` → `triage_pairs` emitted a NAND row). `"no more
        than 60%"` abstained only by accident, because the role table rejected the
        verb — which is why the rule had to be explicit.
        """
        assert check_pair("The fund may take up to 60% of the budget.",
                          "The co-investor may take up to 70% of the budget.") is None
        assert check_pair("The fund may take at most 60% of the budget.",
                          "The co-investor may take at most 70% of the budget.") is None
        assert check_pair("Up to 25 people need access.",
                          "Twenty people need access.") is None
        # Control: the same sentence WITHOUT the cap still fires.
        assert check_pair("The fund takes 60% of the budget.",
                          "The co-investor takes 70% of the budget.") is not None

    def test_a_cap_spelled_AFTER_the_phrase_is_refused_too(self) -> None:
        """Round 15, finding 1 (P1) — the postfix spelling was invisible.

        `_BOUND_TRAILING` was matched against `text[match.end():]` where `match` was the
        `_SHARE` match — and `_SHARE`'s greedy four-word pool capture had already eaten
        the modifier, so `"60% of the budget at most"` matched WHOLE and the tail was
        `"."`. The check therefore only ever fired for a bare percentage, i.e. exactly the
        shape where a cap cannot matter, and the postfix spelling wrote `60 + 70 = 130%`
        through `nand_candidates` while the prefix spelling abstained.
        """
        assert check_pair("Marketing takes 60% of the budget at most.",
                          "Sales takes 70% of the budget at most.") is None
        assert check_pair("Marketing takes 60% of the budget, at most.",
                          "Sales takes 70% of the budget, at most.") is None

    def test_a_cap_is_refused_whichever_glyph_states_it(self) -> None:
        """Round 17, finding 1 (P1) — `\b` before a SYMBOL alternative can never hold.

        `≤` and `<` are non-word characters, so there is no boundary between the space
        and them, and the whole symbol arm of the table was dead: *"takes ≤ 60% of the
        budget"* beside *"≤ 70%"* was summed to `60 + 70 = 130%` while the same sentence
        in words abstained. Measured end-to-end: `nand_candidates` → `triage_pairs` wrote
        the NAND and the cross-arm veto did not catch it.
        """
        assert check_pair("Marketing takes \u2264 60% of the budget.",
                          "Sales takes \u2264 70% of the budget.") is None
        assert check_pair("Marketing takes < 60% of the budget.",
                          "Sales takes < 70% of the budget.") is None
        assert check_pair("Marketing takes below 60% of the budget.",
                          "Sales takes below 70% of the budget.") is None
        assert check_pair("Marketing takes capped at 60% of the budget.",
                          "Sales takes capped at 70% of the budget.") is None

    def test_every_trailing_cap_spelling_is_refused(self) -> None:
        """Round 18, finding 1 (P1) — `_BOUND_TRAILING` was consulted only OUTSIDE the match.

        The comment says a postfix modifier must be looked for INSIDE the match because
        `_SHARE`'s greedy pool capture eats it — but only `_is_cap_window` ran there, and
        that holds `_BOUND_WORD`/`_BOUND_SYMBOL`, none of `or so` / `or less` / `or
        thereabouts` / `at the very most`. Measured: `"60% of the budget or so"` beside
        `"70% of the budget or so"` wrote `130%` through `nand_candidates`. And the
        16-character tail window could never contain `at the very most` (16 characters)
        after a leading space, so that alternative was unreachable at EVERY input.
        """
        for a, b in [
            ("Marketing takes 60% of the budget or so.",
             "Sales takes 70% of the budget or so."),
            ("Marketing takes 60% of the budget or less.",
             "Sales takes 70% of the budget or less."),
            ("Marketing takes 60% of the budget or thereabouts.",
             "Sales takes 70% of the budget or thereabouts."),
            ("Marketing takes 60% of the budget at the very most.",
             "Sales takes 70% of the budget."),
        ]:
            assert check_pair(a, b) is None, a

    def test_a_disjunction_of_SHARES_is_not_two_draws(self) -> None:
        """Round 20, finding 1 (P1) — the capacity leg's guard had no counterpart here.

        *"Marketing takes 60% of the budget, OR sales takes 70%"* beside *"sales takes 70%"*
        is SATISFIED by its second branch, and the `either … or` spelling summed the SAME
        70 % with itself (`140% of one budget`) because `_SHARE`'s pool capture ate
        `budget or sales takes` and dropped the 60. Measured through `dispatch_connections`
        → `writes_nand`: a NAND operator row was written for both spellings.
        """
        assert check_pair(
            "Marketing takes 60% of the budget, or sales takes 70% of the budget.",
            "Sales takes 70% of the budget.") is None
        assert check_pair(
            "Either marketing takes 60% of the budget or sales takes 70% of the budget.",
            "Sales takes 70% of the budget.") is None
        # Control: two ASSERTED draws of one pool still conflict.
        assert check_pair("Marketing takes 60% of the budget.",
                          "Sales takes 70% of the budget.") is not None

    def test_a_cap_survives_PUNCTUATION_before_the_number(self) -> None:
        """Round 20, finding 2 (P1) — the prefix window allowed only whitespace.

        The POSTFIX path lstripped `" \t,;"`; the prefix path did not, so *"takes, at
        most, 60%"* and *"the max. 60%"* escaped the refusal on all THREE legs — implicit,
        declared `sumBound` and `capacity` — and two compatible caps were summed.
        """
        assert check_pair("Marketing takes, at most, 60% of the budget",
                          "Sales takes, at most, 70% of the budget") is None
        assert check_pair("The team needs, at most, 25 people",
                          "We hold a 20 seat licence",
                          constraints=[CAPACITY]) is None

    def test_a_counted_prose_sub_period_is_a_period(self) -> None:
        """Round 20, finding 3 (P1) — `first two quarters` matched no token.

        `_ORDINAL_PERIOD` required `quarter|half` immediately after the ordinal, so the
        counted form matched nothing and both sides collapsed to the year: *"…in the first
        two quarters"* + *"…in the second two quarters"* → NAND, while the `H1`/`H2`
        spelling of the SAME fact abstained.
        """
        assert check_pair(
            "Marketing takes 60% of the budget in the first two quarters",
            "Sales takes 70% of the budget in the second two quarters") is None
        assert check_pair(
            "Marketing takes 60% of the budget in the first six months",
            "Sales takes 70% of the budget in the second six months") is None

    def test_a_multi_year_span_is_a_different_denominator(self) -> None:
        """Round 20, finding 4 — `2025-2026` collapsed to the single token `2025`.

        It therefore INTERSECTED a plain `2025` and summed a one-year share with a
        two-year share. This is the same rule round 18 applied to `{2025}` vs
        `{q1, 2025}`: a different denominator means the pair is undecidable.

        ⛔ BOTH ENDS OF THE SPAN, NOT ONLY THE FIRST (round 21, finding 1). This test
        pinned the `2025` direction only, and the SECOND year of the span leaked: the
        span yielded `{2026, span:2025-2026}` beside a plain `{2026}`, `_period_ok`
        intersected on `2026` and `60% + 70% = 130% of one budget` was minted on two
        statements that are simultaneously true (a two-year total and one year of it
        have different denominators). The reverse direction is asserted here because
        it is the direction the guard's own stated rule was failing.
        """
        assert check_pair("Marketing takes 60% of the budget in 2025",
                          "Sales takes 70% of the budget in 2025-2026") is None
        assert check_pair("Marketing takes 60% of the budget in 2026",
                          "Sales takes 70% of the budget in 2025-2026") is None
        # ⛔ AND THE SECOND YEAR IS NOT A PERIOD TOKEN OF ITS OWN. The sentence names
        # ONE period (the span); a bare `2026` beside the span marker is what let
        # `_period_ok`'s year-set loop intersect two different wholes.
        assert period_tokens("Sales takes 70% of the budget in 2025-2026") == frozenset(
            {"span:2025-2026"})
        # Control: two shares of the SAME year still add.
        assert check_pair("Marketing takes 60% of the budget in 2025",
                          "Sales takes 70% of the budget in 2025") is not None
        # Control: two shares of the SAME span still add.
        assert check_pair("Marketing takes 60% of the budget in 2025-2026",
                          "Sales takes 70% of the budget in 2025-2026") is not None

    def test_the_sub_year_spellings_are_periods_too(self) -> None:
        """Round 19, finding 1 (P1) — `H1`/`H2` were read and `1H`/`2H` were not.

        *"60% of the budget in 1H 2025"* beside *"70% in 2H 2025"* matched no period token,
        so both sides collapsed to the shared YEAR and summed to 130 % — while the
        `H1`/`H2` spelling abstained. Two halves of a year are different periods for the
        same reason `{2025}` beside `{q1, 2025}` is: a finer unit means a different
        denominator. The prose ordinals (`first quarter`, `second half`) had the same gap.
        """
        assert check_pair("Marketing takes 60% of the budget in 1H 2025.",
                          "Sales takes 70% of the budget in 2H 2025.") is None
        assert check_pair(
            "Marketing takes 60% of the budget in the first quarter of 2025.",
            "Sales takes 70% of the budget in the second quarter of 2025.") is None
        assert check_pair(
            "Marketing takes 60% of the budget in the first half of 2025.",
            "Sales takes 70% of the budget in the second half of 2025.") is None
        # Controls: the SAME sub-period on both sides still adds.
        assert check_pair("Marketing takes 60% of the budget in 1H 2025.",
                          "Sales takes 70% of the budget in 1H 2025.") is not None

    def test_a_cap_survives_a_following_prepositional_phrase(self) -> None:
        """Round 19, finding 2 (P1) — the trailing table was anchored at the END.

        With `$` a cap counted only when it was the last thing in the tail, so
        *"60% of the budget at most for the first year"* was summed with the same sentence
        to 130 %, and *"25 people at most for the new office"* wrote a capacity NAND. The
        narrowing that keeps *"…, and the plan allows a maximum of three tranches"*
        unmatched is preserved by requiring the modifier immediately after the share.
        """
        assert check_pair(
            "Marketing takes 60% of the budget at most for the first year.",
            "Sales takes 70% of the budget at most for the first year.") is None
        assert check_pair("The licence is 20 seats.",
                          "We need 25 people at most for the new office.",
                          constraints=[CAPACITY]) is None
        assert check_pair("The licence is 20 seats.",
                          "We need 25 people max for the new office.",
                          constraints=[CAPACITY]) is None

    def test_every_window_is_bounded_however_long_the_row_is(self) -> None:
        """#14978 review (P2) — two windows were UNBOUNDED, so the walk was quadratic.

        `_imprecise` sliced `text[:match.start()]` and `text[match.end():]` per quantity,
        so `extract_quantities` cost O(quantities x row length) on capture text this
        module does not own, and `check_pair` walks it once per row AND once per pair.

        ⛔ **COUNT COPIED CHARACTERS, NOT SECONDS.** This pin was first written as a
        wall-clock budget and then as a scaling RATIO; both red-flag linear code on a
        loaded box — the ratio form measured 2.6x..13.3x over nine fresh processes on a
        healthy tree, exceeding its own threshold three times. A timer cannot separate
        this signal from load, so the assertion is on the WINDOW SIZE the code asks for,
        which is exactly the defect: unbounded ⇒ the window grows with the row; bounded
        ⇒ it does not, at any size.
        """
        from tortoise import constraint_incompatibility as ci

        assert ci._TAIL_LOOKAHEAD <= 1024, (
            "the tail is no longer a window — an unbounded `text[match.end():]` per "
            "quantity restores the quadratic scan")
        assert ci._RANGE_LOOKBEHIND <= 512, (
            "the look-behind is no longer a window — an unbounded `text[:start]` per "
            "quantity restores the quadratic scan")

        widest: list[int] = []
        keeps: list[int] = []
        original = ci._content_window

        def spy(text: str, start_at: int, end_at: int, *, keep: int) -> str:
            keeps.append(keep)
            widest.append(max(0, end_at - start_at))
            return original(text, start_at, end_at, keep=keep)

        def observed(call) -> tuple[int, int, int]:
            """(widest characters requested, look-behind calls, tail calls)."""
            widest.clear()
            keeps.clear()
            ci._content_window = spy
            try:
                call()
            finally:
                ci._content_window = original
            # ⛔ NO `or [0]` DEFAULT (#15075 review, P2). `max(widest or [0])` turned
            # "the helper was never called" into the number 0, which is ≤ every bound
            # below — a refactor that stops calling `_content_window` read as "bounded".
            assert widest, (
                "`_content_window` was never called at all, so this pin measured nothing "
                "and every bound below would have passed vacuously")
            return max(widest), keeps.count(ci._RANGE_LOOKBEHIND), keeps.count(
                ci._TAIL_LOOKAHEAD)

        def extract(n: int) -> None:
            # ⛔ THE ROWS MUST BE MATCHED BY THE EXTRACTOR (#15075 review, P2). The
            # previous spelling was a bare comma-separated integer list with no `%` and
            # no count unit, so `_SHARE`/`_COUNT` matched NOTHING and `_imprecise` — the
            # only caller of `_content_window` — never ran: this half of the pin was
            # vacuous on the pre-fix code AND on the fixed code.
            extract_quantities(", ".join(f"{i}% of the budget" for i in range(n)))

        def pair(n: int) -> None:
            row = " ".join(f"Fund {i} takes {i}% of the 2027 budget." for i in range(n))
            check_pair(row, "Sales takes 70% of the budget.")

        # ⚠️ The comparison must be taken where the window has SATURATED: a short row
        # has less text left after its last match, so its widest request is smaller for
        # a reason that has nothing to do with complexity (measured 716 at 20 sentences
        # vs 1024 at 80). Both sizes below are long enough to reach the cap.
        small_extract = observed(lambda: extract(800))
        large_extract = observed(lambda: extract(3200))
        small_pair = observed(lambda: pair(80))
        large_pair = observed(lambda: pair(320))

        # ⛔ **BOTH CALL SITES MUST HAVE BEEN WALKED** (#15075 review, P2). `_imprecise`
        # has exactly two callers of `_content_window` (`:2695` look-behind, `:2707`
        # tail) and an UNBOUNDED slice calls NEITHER — it slices `text` directly. So a
        # size-only assertion is satisfied by whichever site survived: restoring the
        # unbounded tail leaves the look-behind reporting its own 1024 at both sizes, and
        # the pin stays green on the very regression it replaces the wall-clock budget
        # for. Counting the `keep=` each site asks for is what makes each single-site
        # revert red, and it stays load-proof because nothing here reads a clock.
        for shape, (_, look_behind_calls, tail_calls), need in (
                ("extract", small_extract, 800), ("extract", large_extract, 3200),
                ("pair", small_pair, 80), ("pair", large_pair, 320)):
            assert look_behind_calls >= need and tail_calls >= need, (
                f"{shape}({need}) reached the look-behind window {look_behind_calls} "
                f"time(s) and the tail window {tail_calls} time(s) — a call site that "
                f"stopped calling `_content_window` has gone UNBOUNDED, and the sizes "
                f"below would then report only the surviving site's own cap")

        small_extract = small_extract[0]
        large_extract = large_extract[0]
        small_pair = small_pair[0]
        large_pair = large_pair[0]
        # ⛔ INDEPENDENT OF THE ROW: a 4x row must not widen a single window by a
        # character. An unbounded slice grows by the row's whole delta.
        assert large_extract == small_extract, (
            f"the widest window grew {small_extract} -> {large_extract} characters for a "
            "4x row — an unbounded slice is back")
        assert large_pair == small_pair, (
            f"the widest window grew {small_pair} -> {large_pair} characters for a 4x "
            "row — an unbounded slice is back")
        assert large_extract <= 1200 and large_pair <= 1200, (
            f"a window of {max(large_extract, large_pair)} characters is wider than any "
            "phrase this module reads")

    def test_a_range_that_repeats_its_unit_is_still_a_range(self) -> None:
        """Round 19, finding 3 (P1) — the connector had to touch the NUMBER.

        *"between 10 people and 25 people"* — and *"from 10 people to 25 people"* — was
        not recognised as a range, so both ends were summed to 35 against a 20-seat
        licence. The spelling `_RANGE_BEFORE`'s docstring names (`between 10 and 25
        people`) did abstain, which is exactly why the gap survived.
        """
        assert check_pair(
            "The licence is 20 seats.",
            "We need between 10 people and 25 people to have access.",
            constraints=[CAPACITY]) is None
        assert check_pair(
            "The licence is 20 seats.",
            "We need from 10 people to 25 people to have access.",
            constraints=[CAPACITY]) is None

    def test_a_share_measured_against_a_SUB_period_does_not_add(self) -> None:
        """Round 18, finding 2 (P1) — `{2025}` beside `{q1, 2025}` was one period.

        The two shares have DIFFERENT DENOMINATORS (a year and a quarter), so no 130 % of
        one whole is implied: a $100M annual budget with a $25M Q1 gives marketing 60 % of
        the year and sales 70 % of the quarter, and both are true. The granularity loop
        only fired when BOTH sides named the same unit and disagreed, so a mismatch fell
        through to "same period" — the same relation round 15 fixed from the other side.
        `_FINE_PERIOD`'s own comment states the rule.
        """
        assert check_pair("Marketing takes 60% of the budget in 2025.",
                          "Sales takes 70% of the budget in Q1 2025.") is None
        assert check_pair("Marketing takes 60% of the budget in 2025.",
                          "Sales takes 70% of the budget in May 2025.") is None
        # Controls: the same granularity on both sides still adds.
        assert check_pair("Marketing takes 60% of the budget in 2025.",
                          "Sales takes 70% of the budget in 2025.") is not None
        assert check_pair("Marketing takes 60% of the budget in Q1 2025.",
                          "Sales takes 70% of the budget in Q1 2025.") is not None

    def test_a_decimal_share_with_a_postfix_cap_is_refused(self) -> None:
        """Round 16, finding 2 — the clause split cut the number at its own point.

        `re.split(r"[.;!?]", "60.5% of the budget, at most.")` yields `["60"]`, so the
        window ended inside the number and the postfix cap stayed invisible for every
        DECIMAL share while the integer spelling was pinned and green.
        """
        assert check_pair("Marketing takes 60.5% of the budget, at most.",
                          "Sales takes 45.5% of the budget, at most.") is None

    def test_a_modifier_bounding_ANOTHER_object_is_not_this_cap(self) -> None:
        """Round 16, finding 5 — a clause-wide trailer search silenced a real conflict.

        *"60% of the budget, and the plan allows a maximum of three tranches"* beside
        *"70% of the budget"* is 130 % of one budget and impossible; the modifier bounds
        TRANCHES. The trailer window is now the share phrase plus a short tail.
        """
        assert check_pair(
            "Marketing takes 60% of the budget, and the plan allows a maximum of "
            "three tranches.",
            "Sales takes 70% of the budget.") is not None
        assert check_pair(
            "Marketing takes 60% of the budget, subject at most to board review.",
            "Sales takes 70% of the budget.") is not None

    def test_a_disjunction_is_not_a_pool(self) -> None:
        """Round 16, finding 3 — an either/or side was summed as if it were a list.

        *"Ten people in London OR fifteen in Berlin need access"* beside a 20-seat
        licence fits: the sentence offers alternatives. Summing to 25 wrote a NAND. The
        dash spelling of the same fact was already refused, so this was the
        one-fact-two-spellings class again.
        """
        assert check_pair("Ten people in London or fifteen people in Berlin need "
                          "access.", "The licence is 20 seats.",
                          constraints=[CAPACITY]) is None
        # ⛔ BOTH ORDERS (#14978 review round 18, finding 3): only one direction was
        # tested, so deleting the mirrored guard left the suite green while making the
        # answer depend on argument order.
        assert check_pair("The licence is 20 seats.",
                          "Ten people in London or fifteen people in Berlin need access.",
                          constraints=[CAPACITY]) is None
        # Control: the same two demands joined conjunctively still pool.
        assert check_pair("Ten people in London and fifteen people in Berlin need "
                          "access.", "The licence is 20 seats.",
                          constraints=[CAPACITY]) is not None

    def test_a_cap_in_WORDS_is_refused_like_the_same_cap_in_digits(self) -> None:
        """Round 15, finding 3 (P1) — `_WHOLE` never passed through `_imprecise`.

        One fact behaved two ways depending on its spelling: *"up to 100% of the
        budget"* contributed nothing while *"up to THE ENTIRE budget"* contributed
        `100 pct:budget` and formed `100 + 25 = 125%` with a 25 % share — measured as a
        written NAND. Round 4 fixed the opposite asymmetry (the same number counted twice
        by both patterns); this is the same one-fact-two-spellings class.
        """
        assert check_pair("The fund may take up to the entire budget.",
                          "The co-investor takes 25% of the budget.") is None
        assert check_pair("The fund may take up to 100% of the budget.",
                          "The co-investor takes 25% of the budget.") is None
        # Control: an EXACT whole claim still sums.
        assert check_pair("The fund takes the entire budget.",
                          "The co-investor takes 25% of the budget.") is not None

    def test_the_no_less_than_spelling_fires_too(self) -> None:
        """Round 18, finding 3 — `_LOWER_BOUND`'s protection was unpinned.

        Deleting it left the suite green while `"No less than 25 people need access"`
        turned from a verdict into `None`, because `less than` matches INSIDE the phrase.
        The docstring claims that spelling is "protected here, by name"; this is the test
        that makes the claim true.
        """
        assert check_pair("The licence is 20 seats.",
                          "No less than 25 people need access.",
                          constraints=[CAPACITY]) is not None
        assert check_pair("The licence is 20 seats.",
                          "No fewer than 25 people need access.",
                          constraints=[CAPACITY]) is not None

    def test_a_lower_bound_still_decides(self) -> None:
        """Round 15, finding 4 — lower bounds were refused although the bound is CERTAIN.

        The cap rationale is about UPPER bounds (two caps are compatible). For a LOWER
        bound the total is at least the sum, so `>= 60%` plus `70%` is `>= 130%` of one
        budget — impossible, and the answer must fire. Refusing these turned a decidable
        conflict into silence.
        """
        assert check_pair("Fund A takes at least 60% of the budget.",
                          "Fund B takes 70% of the budget.") is not None
        assert check_pair("Fund A takes more than 60% of the budget.",
                          "Fund B takes 70% of the budget.") is not None

    def test_a_shared_quarter_does_not_reconcile_two_years(self) -> None:
        """Round 15, finding 2 (P1) — the period rule stopped at the finest granularity.

        `{q1, 2025}` and `{q1, 2026}` share a quarter and were read as ONE period, so two
        different quarters of two different years summed to `60 + 70 = 130%`. That is the
        Q1/Q2 defect class one granularity over: a shared quarter reconciles two years
        exactly as little as a shared year reconciles two quarters.
        """
        assert check_pair("Marketing takes 60% of the budget in Q1 2025.",
                          "Sales takes 70% of the budget in Q1 2026.") is None
        assert check_pair("Marketing takes 60% of the budget in Q1 last year.",
                          "Sales takes 70% of the budget in Q1 this year.") is None
        assert check_pair("Marketing takes 60% of the budget in January 2025.",
                          "Sales takes 70% of the budget in January 2026.") is None
        # Control: the same quarter of the SAME year still adds.
        assert check_pair("Marketing takes 60% of the budget in Q1 2025.",
                          "Sales takes 70% of the budget in Q1 2025.") is not None

    def test_on_is_a_pool_boundary(self) -> None:
        """The merge's `on` rule, pinned (#14978 review round 15, finding 7).

        `on` is the complement of `spend`, so *"we spend 60% of the budget ON marketing"*
        folded to two different pools (`budget on marketing` vs `budget on sales`) and the
        headline quantitative class abstained on the most natural English phrasing of it.
        It was added to `_POOL_STOP` with no regression test, so it could be reverted
        silently — this is that test.
        """
        assert check_pair("Marketing spends 60% of the budget on ads.",
                          "Sales spends 50% of the budget on travel.") is not None

    def test_a_relative_period_dates_a_statement(self) -> None:
        """Round 13, finding 6 — `_RELATIVE_PERIOD` was defined and never referenced.

        *"…, having spent 45% of the budget last year"* therefore named NO period, so
        the one-sided rule in `_period_ok` could not see it and one fact was summed with
        its own prior year (`60 + 45 = 105`). Every dated spelling already reached
        `_period_ok`; leaving the relative ones out made the period rule depend on how
        the author spelled the date.
        """
        assert check_pair("Marketing takes 60% of the budget.",
                          "Marketing takes 60% of the budget, having spent 45% of the "
                          "budget last year.") is None
        assert check_pair("Marketing takes 60% of the budget last year.",
                          "Sales takes 50% of the budget.") is None
        # Control: two shares in the SAME stated period still add.
        assert check_pair("Marketing takes 60% of the budget in Q1.",
                          "Sales takes 70% of the budget in Q1.") is not None

    def test_a_pool_followed_by_and_keeps_its_boundary_legacy(self) -> None:
        """Kept as the ORIGINAL both-sides shape, so the regression it was meant to
        catch is still expressed — but the boundary test above is the one that can
        fail."""
        assert check_pair("Marketing takes 60% of the budget and the plan.",
                          "Sales takes 50% of the budget and the plan.") is not None


# ── the `on` gate reads the kind set its DECLARATION names ────────────────────
class TestTheDeclaredKindGateReadsTheRightSet:
    """`on` names "the kind whose instances are the TERMS" — so WHICH set gates matters.

    The seam used to hand the pair's kinds to `check_pair` as ONE UNION folded into
    `subjects`. A declaration's `on` could then be satisfied by EITHER side, so one
    instance plus one unrelated claim fired a rule the pack never applied to that pair.
    Measured at `334f10786da`: `sumBound on: myapp:allocationTarget, bound: 50` turned
    *"Marketing allocation takes 25 % of the budget"* (kind `allocationTarget`) beside
    *"Ops allocation takes 30 %"* (kind `metric`) into
    `25 + 30 = 55 pct, and the bound is <= 50 pct` — a NAND (audit class (a)
    fabrication) between two statements the pack's rule does not govern. The role and
    pool guards do not catch it, because both sentences ARE allocation statements of
    one pool; only the kind gate can.

    `capacity` is the documented exception and keeps the ANY set: only the side STATING
    the capacity must be an instance, the other states demand in a mapped unit
    (`capacityByUnit`).
    """

    TIGHT = ConstraintSpec(id="allocation-targets", kind="sumBound",
                           on="myapp:allocationTarget", bound=50, unit="pct",
                           scope=("period",))

    def test_a_one_sided_kind_does_not_fire_a_declared_bound(self) -> None:
        """End-to-end through the generators — the call site is what changed.

        ⛔ THE TWO POINTS SHARE NO ENTITY on purpose. If they did, the shared NAME
        would satisfy the gate and this arm could not see the kind sets at all. They
        are still paired, by generator 1 (the declared constraint's unit), which is
        exactly how a one-sided pair reaches the arithmetic in the first place.
        """
        batch = _batch("Marketing allocation takes 25% of the budget in 2027.",
                       "Ops allocation takes 30% of the budget in 2027.",
                       entities=(("marketing",), ("ops",)))
        ents = [{"name": "marketing", "kind": "allocationTarget"},
                {"name": "ops", "kind": "metric"}]
        scopes = nand_candidates(batch, ents, constraints=[self.TIGHT])
        assert scopes, (
            "the pair never reached the arithmetic, so this arm would pass on a "
            "regression that DELETED the generator instead of gating it")
        verdicts, stats = triage_pairs(scopes, constraints=[self.TIGHT])
        written = [v for v in verdicts if writes_nand(v)]
        assert written == [], (
            "only ONE side is an instance of the declared kind, so the pack's ceiling "
            f"does not govern this pair; got {[v.get('constraint') for v in written]} "
            f"and stats={stats}")
        assert stats["constraint"] == 0

    def test_both_sides_declaring_the_kind_still_fires(self) -> None:
        """The control: the same two sentences DO conflict when both are instances.

        55 % of one pool is over the pack's 50 % ceiling, and now both terms are the
        kind the declaration ranges over.
        """
        batch = _batch("Marketing allocation takes 25% of the budget in 2027.",
                       "Ops allocation takes 30% of the budget in 2027.",
                       entities=(("marketing",), ("ops",)))
        ents = [{"name": "marketing", "kind": "allocationTarget"},
                {"name": "ops", "kind": "allocationTarget"}]
        verdicts, stats = triage_pairs(
            nand_candidates(batch, ents, constraints=[self.TIGHT]),
            constraints=[self.TIGHT])
        written = [v for v in verdicts if writes_nand(v)]
        assert len(written) == 1, (
            f"both sides are instances of `on`, so the rule must decide; got {len(written)} "
            f"NAND rows and stats={stats}")
        assert written[0]["constraint"]["constraint"] == "allocation-targets"

    def test_check_pair_gates_sumbound_on_the_shared_set(self) -> None:
        """The seam itself, in both directions, with no generator in the way."""
        a = "Marketing allocation takes 25% of the budget."
        b = "Ops allocation takes 30% of the budget."
        one_sided = check_pair(a, b, constraints=[self.TIGHT], subjects=set(),
                               kinds_a={"allocationtarget"}, kinds_b={"metric"})
        both = check_pair(a, b, constraints=[self.TIGHT], subjects=set(),
                          kinds_a={"allocationtarget"},
                          kinds_b={"allocationtarget"})
        assert one_sided is None, one_sided
        assert both is not None and both.kind == "sumBound", both

    def test_a_capacity_reads_the_stating_sides_kind(self) -> None:
        """The documented asymmetry: the demand side states demand, not the kind."""
        licence = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                                 bound=20, unit="seat",
                                 capacity_by_unit={"seat": "person"})
        verdict = check_pair("The vendor licence is 20 seats.",
                             "Twenty-five people need access to the tool.",
                             constraints=[licence], subjects=set(),
                             kinds_a={"dev:licence"}, kinds_b={"dev:team"})
        assert verdict is not None and verdict.kind == "capacity", (
            "a capacity's `on` must match the side that STATES THE CAPACITY — the "
            "demand side states demand in a mapped unit and is deliberately not gated")

    def test_an_unsupplied_set_does_not_vote_yes(self) -> None:
        """⛔ A set the caller did not supply is NO VOTE, not a yes.

        `_on_matches(x, None)` means "the caller named these constraints deliberately",
        which is right for a direct call. OR-ing that beside a real set made every gate
        pass — so `check_pair(..., subjects=["acme"])` returned a verdict on a
        fabrication. Only the sets actually provided are consulted.
        """
        assert check_pair("Revenue grew 60%.", "Costs fell 50%.",
                          constraints=[self.TIGHT], subjects=["acme"]) is None


class TestTheCapacityReadsTheSideThatStatesIt:
    """A `capacity`'s `on` describes the thing HOLDING the ceiling, not the demand.

    Round-21 review P0, measured through `nand_candidates` → `triage_pairs` →
    `writes_nand`: the gate read the pair's UNION of kinds, so the declaration was
    satisfied by the DEMAND side and the rule fired against a ceiling stated about
    something else. *"The auditorium at Acme HQ has 200 seats."* (kind `venue`)
    beside *"The Acme HQ licence permits 250 people on site."* (kind `licence`)
    produced `250 person of demand against a capacity of 200 seat` — a NAND between
    two statements that do not conflict.
    """

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=200, unit="seat",
                         capacity_by_unit={"seat": "person"})

    def _written(self, kinds: tuple[str, str]) -> list[dict]:
        """The two rows name DIFFERENT entities, each with its own kind.

        ⛔ ONE entity name would make this arm vacuous: `_kinds_by_name` is keyed by
        name, so two rows sharing a name get ONE kind between them and the kinds could
        not differ at all. The shared entity here therefore carries no kind, and the
        kind of the side that states the number stays on that side.
        """
        batch = _batch("The auditorium at acme has 200 seats.",
                       "The acme licence permits 250 people on site.",
                       entities=(("acme auditorium", "acme"),
                                 ("acme licence", "acme")))
        # The SHARED entity carries NO kind on purpose, so the pair is generated by the
        # shared entity while the kind evidence stays on the side that states the number.
        ents = [{"name": "acme auditorium", "kind": kinds[0]},
                {"name": "acme licence", "kind": kinds[1]},
                {"name": "acme", "kind": ""}]
        verdicts, _stats = triage_pairs(
            nand_candidates(batch, ents, constraints=[self.CAP]),
            constraints=[self.CAP])
        return [v for v in verdicts if writes_nand(v)]

    def test_a_ceiling_stated_about_another_kind_does_not_fire_the_rule(self) -> None:
        assert self._written(("venue", "licence")) == [], (
            "the 200-seat ceiling is stated about a VENUE, so the licence rule does "
            "not govern this pair; the demand side being an instance is not enough")

    def test_a_ceiling_stated_about_the_declared_kind_still_fires(self) -> None:
        """The control, in the direction the union was accidentally right about."""
        written = self._written(("licence", "venue"))
        assert len(written) == 1, (
            "a licence holding 200 seats against 250 people on site IS the declared "
            f"capacity conflict; got {[v.get('constraint') for v in written]}")


class TestADisjunctionOnlyVetoesWhenItJoinsTheShares:
    """Round-21 review P1 — the round-20 guard was pair-level on the raw sentence.

    *"Marketing takes 60 % of the budget, or sales takes 70 %"* beside *"sales takes
    70 %"* is satisfied by its second branch, so refusing it is right. But the guard
    tested the WORD, so an `or` joining anything at all refused the pair — and the
    130 % the leg computes correctly was recorded nowhere. That is the silent recall
    loss this module exists to remove.
    """

    def test_an_or_that_does_not_join_the_shares_leaves_the_sum_decidable(self) -> None:
        assert check_pair("Engineering takes 60% of the budget for tools or training.",
                          "Sales takes 70% of the budget.") is not None, (
            "`tools or training` is not a disjunction of SHARES — the pair is still "
            "130 % of one budget")
        assert check_pair("We take 60% of the budget, by cheque or transfer.",
                          "Sales takes 70% of the budget.") is not None
        assert check_pair("Marketing takes 60% of the 2027 budget.",
                          "We take 70% of the 2027 budget, and either figure is "
                          "provisional.") is not None

    def test_a_disjunction_BETWEEN_the_shares_still_vetoes(self) -> None:
        """The round-20 case must stay refused: the pair asserts a choice, not a sum."""
        assert check_pair("Marketing takes 60% of the budget, or sales takes 70%.",
                          "Sales takes 70% of the budget.") is None
        assert check_pair("Either marketing takes 60% of the budget",
                          "or sales takes 70% of the budget.") is None

    def test_the_MIRROR_split_is_refused_too(self) -> None:
        """⛔ A SPLIT SENTENCE CAN END ON THE CONNECTIVE (#14978 review cycle 2, P2).

        The guard first read only the LEADING spelling, so a captured row that ended
        on `or` — the same disjunctive sentence, line-wrapped the other way — was
        summed to `60% + 70% = 130% of one budget` through `nand_candidates` →
        `writes_nand`. Both spellings are pinned here so neither can be dropped.
        """
        assert check_pair("Marketing takes 60% of the budget, or",
                          "sales takes 70% of the budget.") is None
        # …and the control: without the connective the same two rows DO conflict.
        assert check_pair("Marketing takes 60% of the budget.",
                          "sales takes 70% of the budget.") is not None


class TestTheDeterministicEvalIsAGateNotAMeasurementInProse:
    """The PR's headline evidence figure must be able to RED.

    Round-21 review P2: `evals/claim-relations` is the suite whose numbers the PR
    quotes, and `evals/README.md` calls the deterministic
    mode "the mode that must not regress" — but nothing ran it. No workflow references
    `evals/`, no test imported it, and the directory is neither `eval/**` nor an
    `on_demand` entry, so a regression from the pinned floor to 20/41 would have left
    every gate green while the figure kept being quoted. This arm is the runner: it
    invokes the eval the way a reader would and asserts the two properties that matter.

    The floor is a REGRESSION FLOOR, not a target — the score may rise freely, and
    the false-alarm list is the one that must stay empty, because a false alarm is
    the fabricated-contradiction class this module exists to remove.

    ⛔ **The floor moved from 31 to 35 when `#15629` re-anchored the eval to the
    PRODUCTION path, and the reason is the point of that issue:** the old harness
    called its own controller, so the MECHANICAL band (a stated denial, a state
    change, the arithmetic leg) was absent from its score — 31/41 measured a
    lookalike. The product decides four more of these 41 without any model, and the
    score now says so. The floor is re-derived from the run, never carried.

    ⛔ **And it moved again when `#15645` added thirteen continuity classes and `#15646`
    added the report/hedge classes** (41 → 54 → 83 items). The figures are not comparable as
    a rate — the case set grew — so the floors are ABSOLUTE counts, re-derived whenever the
    pack grows. ⛔ AND THEY ARE RECALL FLOORS: a `correct` total cannot gate this corpus,
    because `nothing` is 56 of 83 items and a run that catches NOTHING still scores 56.
    """

    # ⛔ THE FLOOR IS ON THE TWO RECALL COLUMNS, NOT ON `correct` (#15652 review 15,
    # measured): `correct` is `caught + replaced + (nothing && not written)`, and this corpus
    # is 56 `want: nothing` items out of 83 — so `correct >= 48` (and any floor of that shape,
    # at this size) is satisfied by a run that catches NOTHING. Demonstrated: forcing every
    # pair `held` gives `correct = 56`, 0/17 caught, 0/10 replaced, and the old arm passed.
    # A recall floor has to name recall.
    FLOOR_CAUGHT = 12
    FLOOR_REPLACED = 10

    def test_the_deterministic_leg_does_not_regress(self) -> None:
        import json
        import subprocess
        import sys
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            [sys.executable, "evals/claim-relations/run.py", "--json"],
            cwd=root, capture_output=True, text=True, timeout=300)
        assert proc.returncode == 0, (
            f"the deterministic eval did not run: rc={proc.returncode}\n"
            f"stdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-2000:]}")
        report = json.loads(proc.stdout)
        assert report["mode"] == "deterministic", report["mode"]
        assert report["false_alarm"] == [], (
            "a FALSE ALARM is a fabricated conflict — the class this module exists "
            f"to remove, and it is not a trade against recall: {report['false_alarm']}")
        # ⛔ THE METRIC ITSELF IS BAND-SCOPED, SO IT IS NOT THE WHOLE CLAIM (#14978 review
        # cycle 3, P2). `run.py` counts a false alarm in its own list, and `correct`
        # is a total — so one recovered miss could pay for a fabrication and the total
        # would still rise. This arm therefore re-decides EVERY case through the
        # eval's own entry point and requires that no `want: nothing` item is ever
        # asserted on, in any band. It is the assertion the docstring above already
        # claimed.
        sys.path.insert(0, str(root / "evals" / "claim-relations"))
        try:
            import run as _eval_run  # the eval's own module, not a re-implementation
        finally:
            sys.path.pop(0)
        fabricated = [case["id"] for case in _eval_run.CASES["items"]
                      if case["want"] == "nothing"
                      and _eval_run.predict(case, "none") != "nothing"]
        assert fabricated == [], (
            "these cases state NO conflict and were asserted on anyway — a fabricated "
            f"contradiction, in whatever band: {fabricated}")
        assert report["caught_count"] >= self.FLOOR_CAUGHT, (
            f"the deterministic leg caught {report['caught_count']}/"
            f"{report['conflict_items']} conflict pairs, below the documented floor "
            f"{self.FLOOR_CAUGHT} — re-derive the figure in evals/claim-relations/README.md, "
            "or fix the regression; a figure nothing runs is a measurement wearing the "
            "language of a gate")
        assert report["replaced_count"] >= self.FLOOR_REPLACED, (
            f"the deterministic leg replaced {report['replaced_count']}/"
            f"{report['replace_items']} replace pairs, below the documented floor "
            f"{self.FLOOR_REPLACED}")


class TestTheKindEvidenceIsNotOrEdWithAnEntityName:
    """Cycle-3 P0: the per-side gate was OR-ed with the pair's shared entity NAMES.

    `subjects` and the kind gate were two branches of one `any()`, so the WEAKER
    evidence won: an entity named after the kind satisfied `on` while the side that
    STATED the number carried a different kind. Measured before the fix, with the
    shared name `acme licence` and the stating side's kind `venue`: *"The auditorium at
    Acme holds 200 seats, and the Acme licence covers the venue."* beside *"The Acme
    licence permits 250 people on site."* fired the declared licence rule. `subjects`
    is now the fallback ONLY when neither side declares a kind.
    """

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=200, unit="seat",
                         capacity_by_unit={"seat": "person"})

    def test_a_shared_name_that_spells_the_kind_is_not_kind_evidence(self) -> None:
        a = ("The auditorium at Acme holds 200 seats, and the Acme licence covers "
             "the venue.")
        b = "The Acme licence permits 250 people on site."
        assert check_pair(a, b, constraints=[self.CAP],
                          subjects={"acme licence"},
                          kinds_a={"venue"}, kinds_b={"licence"}) is None, (
            "the 200-seat ceiling is stated about a VENUE; the fact that some entity "
            "in the pair is NAMED like the declared kind cannot make the rule apply")
        assert check_pair(a, b, constraints=[self.CAP],
                          subjects={"acme licence"},
                          kinds_a=set(), kinds_b={"licence"}) is None, (
            "the stating side declares NO kind — an empty kind set must abstain, not "
            "fall back to the entity name")

    def test_the_subjects_fallback_still_works_when_no_kinds_are_declared(self) -> None:
        """The direct/eval path: the caller names its constraints and supplies no kinds."""
        assert check_pair("The vendor licence is 20 seats.",
                          "Twenty-five people need access to the tool.",
                          constraints=[self.CAP],
                          subjects=["dev:licence"]) is not None


class TestTheSharedKindComparisonFoldsSpellings:
    """Cycle-3 P2: the shared gate was a RAW set intersection of kind strings.

    `{allocationTarget} & {allocation target}` is empty, so one spelling difference
    emptied the gate before `_on_matches` (which folds camelCase and case) ever ran —
    a genuine declared conflict recorded nowhere. Measured: 30 % + 25 % under a bound
    of 50 decided with both sides spelled `allocationTarget`, and `held` with one side
    spaced or cased differently.
    """

    TIGHT = ConstraintSpec(id="budget-50", kind="sumBound", on="team:allocationTarget",
                           bound=50, unit="pct")

    def _decides(self, kinds_a: set[str], kinds_b: set[str]) -> bool:
        return check_pair("Marketing takes 30% of the 2027 budget.",
                          "Ops takes 25% of the 2027 budget.",
                          constraints=[self.TIGHT], subjects=set(),
                          kinds_a=kinds_a, kinds_b=kinds_b) is not None

    def test_camelcase_and_spaced_spellings_are_one_kind(self) -> None:
        assert self._decides({"allocationTarget"}, {"allocation target"})
        assert self._decides({"AllocationTarget"}, {"allocationtarget"})
        assert self._decides({"allocationtarget"}, {"allocationtarget"})

    def test_a_genuinely_different_kind_still_abstains(self) -> None:
        assert not self._decides({"allocationTarget"}, {"metric"})


class TestASplitConnectiveSurvivesCapturedPunctuation:
    """Cycle-3 P2: the leading/trailing tests were anchored on a bare token.

    A leading em dash, an opening quote, a bullet or a trailing full stop defeated
    them, so one disjunctive sentence split across two rows was summed to 130 %.
    """

    def test_punctuation_around_the_connective_does_not_mask_the_split(self) -> None:
        assert check_pair("Marketing takes 60% of the 2027 budget",
                          "\u2014 or sales takes 70% of the 2027 budget.") is None
        assert check_pair("Marketing takes 60% of the 2027 budget",
                          '"or sales takes 70% of the 2027 budget.') is None
        assert check_pair("Marketing takes 60% of the 2027 budget, or.",
                          "Sales takes 70% of the 2027 budget.") is None

    def test_the_control_still_conflicts(self) -> None:
        assert check_pair("Marketing takes 60% of the 2027 budget",
                          "Sales takes 70% of the 2027 budget.") is not None


class TestTheRowGranularityLimitIsPinnedNotClaimed:
    """The one residual the capacity gate CANNOT close, pinned so it cannot be lost.

    A row's `kinds` are the union over every entity the row mentions
    (`connection_dispatch._rows_with_kinds`), so a sentence that states a ceiling about
    a venue AND names the licence supplies the declaring kind itself. Closing it needs
    the capacity quantity bound to the ENTITY it is stated about, which the resolver
    does not supply — so this is a DOCUMENTED LIMIT of the seam and the `check_pair`
    docstring says so. The arm is marked `xfail(strict=True)`: when per-quantity
    attribution lands, this test turns into an XPASS and the marker must be removed
    with it, rather than the limitation quietly surviving behind a green suite.
    """

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=200, unit="seat",
                         capacity_by_unit={"seat": "person"})

    @pytest.mark.xfail(strict=True, reason=(
        "row-level kind attribution: a multi-entity row that mentions the declared "
        "kind is read as stating the capacity about it; per-quantity subject binding "
        "is the fix and is remaining work on #14924"))
    def test_row_level_kind_union_permits_the_multi_entity_fabrication(self) -> None:
        batch = _batch(
            "The auditorium at Acme HQ holds 200 seats, and the Acme licence covers "
            "the venue.",
            "The Acme licence permits 250 people on site.",
            entities=(("Acme HQ", "Auditorium", "Acme Licence"), ("Acme HQ", "Acme Licence")))
        ents = [{"name": "Acme HQ", "kind": ""},
                {"name": "Auditorium", "kind": "venue"},
                {"name": "Acme Licence", "kind": "licence"}]
        verdicts, _ = triage_pairs(
            nand_candidates(batch, ents, constraints=[self.CAP]),
            constraints=[self.CAP])
        written = [v for v in verdicts if writes_nand(v)]
        assert written == [], (
            "the 200-seat ceiling is stated about a VENUE, so the licence rule does "
            f"not govern this pair; got {[v.get('constraint') for v in written]}")


class TestANegatedShareIsNotADraw:
    """Cycle-5 P0/P1: the negation guard, and the spellings it must read.

    ⛔ The first cut spelled the contraction alternative `\\bn't`, which CANNOT match —
    every contraction has a letter before the apostrophe, so `\\b` has no boundary
    there. The guard was DEAD CODE for `isn't` / `won't` / `can't` / `doesn't` and
    missed `cannot` (`\\bnot\\b` does not match inside it), so four common spellings of
    "this share is absent" were summed with a 70 % share into 130 %.
    """

    OTHER = "Sales takes 70% of the budget."

    def test_contraction_negations_are_not_draws(self) -> None:
        for text in ("Marketing isn't allocated 60% of the budget.",
                     "Marketing won't spend 60% of the budget.",
                     "Marketing can't take 60% of the budget.",
                     "Marketing doesn't take 60% of the budget.",
                     "Marketing cannot take 60% of the budget.",
                     "Marketing is not allocated 60% of the budget."):
            assert check_pair(text, self.OTHER) is None, text

    def test_punctuation_between_not_and_its_verb_keeps_the_negation(self) -> None:
        assert check_pair(
            "Marketing is not, under the current plan, allocated 60% of the budget.",
            self.OTHER) is None
        assert check_pair(
            "Marketing is not (as previously agreed) allocated 60% of the budget.",
            self.OTHER) is None

    def test_the_control_still_conflicts_and_not_only_is_not_a_negation(self) -> None:
        assert check_pair("Marketing takes 60% of the budget.", self.OTHER) is not None
        assert check_pair("Marketing not only takes 60% of the budget.",
                          self.OTHER) is not None

    def test_a_floor_spelled_with_not_is_a_floor_not_a_negation(self) -> None:
        """`_LOWER_BOUND` names `not fewer/less than` on purpose; the filter must not eat it."""
        assert check_pair("Marketing takes not fewer than 60% of the budget.",
                          self.OTHER) is not None
        assert check_pair("Marketing takes not less than 60% of the budget.",
                          self.OTHER) is not None
        licence = ConstraintSpec(id="licence-seats", kind="capacity",
                                 on="dev:licence", bound=20, unit="seat",
                                 capacity_by_unit={"seat": "person"})
        assert check_pair("The licence permits 20 seats.",
                          "Not fewer than 25 people need access.",
                          constraints=[licence]) is not None

    def test_the_filter_is_per_occurrence_not_first_match(self) -> None:
        """A negated occurrence must not silence a DIFFERENT, asserted one."""
        verdict = check_pair(
            "Marketing is not allocated 60% of the budget. "
            "Sales is allocated 60% of the budget.",
            "Ops takes 50% of the budget.")
        assert verdict is not None, (
            "the second sentence ASSERTS 60 %, so 60 + 50 = 110 % of one pool is a real "
            "conflict; dropping both because they share a spelling is a recall loss")


class TestALeadingEitherIsConnectiveOnlyWithAnOr:
    """Cycle-5 P1: a leading `either` was read as a disjunction unconditionally."""

    OTHER = "Sales takes 70% of the budget."

    def test_the_determiner_either_does_not_veto(self) -> None:
        assert check_pair("Either figure is provisional; marketing takes 60% of the "
                          "budget.", self.OTHER) is not None
        assert check_pair("Either way, marketing takes 60% of the budget.",
                          self.OTHER) is not None

    def test_the_connective_spelling_still_vetoes(self) -> None:
        assert check_pair("Either marketing takes 60% of the budget",
                          "or sales takes 70% of the budget.") is None
        assert check_pair("Marketing takes 60% of the budget, or",
                          "sales takes 70% of the budget.") is None


class TestADisjunctionWithANonShareBranchIsAStatedLimit:
    """The trade `_alternatives_joined` documents, pinned so it cannot be lost.

    *"Marketing takes 60 % of the budget, or we hire an agency instead."* is satisfiable
    (take the second branch), so the 60 % is not asserted — but the test asks only
    whether a SHARE sits on each side of the connective, and no verb-object model of
    the alternative exists to tell this from *"for tools or training"*. The docstring
    states the fabrication rather than claiming it away; this arm keeps the measurement
    next to it. `xfail(strict=True)`: when the distinction lands, the XPASS reds and the
    marker must go with the limitation.
    """

    @pytest.mark.xfail(strict=True, reason=(
        "a share that is one branch of a disjunction whose other branch states no "
        "number is still treated as asserted; distinguishing it needs an alternative "
        "model, recorded as remaining work on #14924"))
    def test_a_share_in_a_non_share_disjunction_is_not_asserted(self) -> None:
        assert check_pair("Marketing takes 60% of the budget, or we hire an agency "
                          "instead.", "Sales takes 70% of the budget.") is None


class TestTheSeventeenthReviewRound:
    """#14978 round-41 review — one demand event is the unit, and a citation is not a wrapper.

    Round 40 keyed the mapped-unit dedupe on five prepositions, so the SAME fact abstained as
    `12 seats for 12 people` and wrote `24 > 20` as `Twelve people need twelve seats`; and it
    merged two demands whenever an attribution marker fell between them, including one that
    introduced a NEW claim."""

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})
    CEILING = "The acme enterprise plan is 20 seats."

    def test_one_demand_event_counts_once_whatever_the_join_word(self) -> None:
        """P1 — the JOIN WORD decided a mint: `for` abstained, every other spelling wrote 24."""
        for demand in ("The team needs 12 seats for 12 people.",
                       "The team of 12 people needs 12 seats.",
                       "Twelve people need twelve seats.",
                       "The team needs 12 seats and 12 people.",
                       "The team needs 12 seats (12 people).",
                       "The team needs 12 seats for 12 people, and the auditors need 3 people."):
            assert check_pair(self.CEILING, demand,
                              constraints=[self.CAP]) is None, demand
        # ⛔ and one event OVER the ceiling still decides
        assert check_pair(self.CEILING,
                          "The team needs 18 seats for 18 people, and the auditors need 3 people.",
                          constraints=[self.CAP]) is not None

    def test_a_citation_that_introduces_a_new_claim_is_not_a_restatement(self) -> None:
        """P2 — `, and per the CFO the BERLIN office needs 12 seats` collapsed into the first."""
        assert check_pair(self.CEILING,
                          "The London office needs 12 seats, and per the CFO the Berlin "
                          "office needs 12 seats.", constraints=[self.CAP]) is not None
        # ⛔ the same subject under the same citation IS a restatement
        assert check_pair(self.CEILING,
                          "The London office needs 12 seats, and per the CFO the London "
                          "office needs 12 seats.", constraints=[self.CAP]) is None


class TestTheSixteenthReviewRound:
    """#14978 round-40 review — the two guards added one round earlier, each keyed wrongly.

    Round 39 deduped a cross-unit restatement on GROUP-TOTAL equality, so one further demand
    perturbed the total and the same fact was counted twice; and it armed the attribution
    guard on the whole side, so distinct demands sharing a number collapsed."""

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})

    def test_a_mapped_duplicate_is_dropped_by_ADJACENCY_not_by_group_equality(self) -> None:
        """P1 — one extra demand made the restated fill a true 15 into a written `27 > 20`."""
        assert check_pair("The vendor licence is 20 seats.",
                          "The team needs 12 seats for 12 people, and the auditors need 3 people.",
                          constraints=[self.CAP]) is None
        assert check_pair("The vendor licence is 20 seats.",
                          "The team needs 12 seats for 12 people.",
                          constraints=[self.CAP]) is None
        # ⛔ and the same construction OVER the ceiling still decides
        assert check_pair("The vendor licence is 20 seats.",
                          "The team needs 18 seats for 18 people, and the auditors need 3 people.",
                          constraints=[self.CAP]) is not None

    def test_the_attribution_marker_must_GOVERN_the_second_occurrence(self) -> None:
        """P2 — `Management reports that …` armed the guard for two DISTINCT demands."""
        assert check_pair("The vendor licence is 20 seats.",
                          "Management reports that the team needs 12 seats, and the auditors "
                          "need 12 seats.", constraints=[self.CAP]) is not None
        assert check_pair("The vendor licence is 20 seats.",
                          "The team needs 12 seats, and according to the CFO 12 seats are needed.",
                          constraints=[self.CAP]) is None

    def test_two_distinct_groups_in_both_units_add(self) -> None:
        """Distinct subjects in the two mapped units are two demands, not one fact."""
        assert check_pair("The vendor licence is 20 seats.",
                          "The London office needs 12 seats and the Berlin office needs 12 people.",
                          constraints=[self.CAP]) is not None
        assert check_pair("The vendor licence is 20 seats.",
                          "The London office needs 12 seats and the Berlin office needs 10 people.",
                          constraints=[self.CAP]) is not None


class TestTheFifteenthReviewRound:
    """#14978 round-39 review — position, postfix demand evidence, restatement, groups.

    The role test resolved every quantity by `find(verbatim)` (first occurrence), read demand
    evidence only backwards, and summed a restated demand twice; the per-unit maximum then
    silenced two DISTINCT groups that add up over the ceiling."""

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})
    DEMAND = "The team needs 25 people."

    def test_identical_figures_keep_their_own_positions(self) -> None:
        """P1 — a demand and a ceiling spelled identically both resolved at the FIRST one.

        The licence is bought for exactly the seats required, so this is the most likely
        real-world collision there is; the ceiling landed on the demand side and the pair was
        summed to `40 seat of demand against a capacity of 20 seat` on a `20 <= 20` state.
        """
        assert check_pair("The auditors need 20 seats; the vendor licence allows 20 seats.",
                          "The audit is in March.", constraints=[self.CAP]) is None

    def test_a_postfix_passive_demand_is_not_the_ceiling(self) -> None:
        """P1 — `8 seats are required` beside a pool noun in the clause became the pool."""
        for demand in ("Under the current licence, 8 seats are required.",
                       "The licence review concluded and 8 seats are required."):
            assert check_pair(demand, "Twelve people need access.",
                              constraints=[self.CAP]) is None, demand

    def test_a_restated_demand_is_counted_once(self) -> None:
        """P1 — the capacity leg had no restatement guard; `12 + 12` invented `24 > 20`."""
        assert check_pair(
            "The vendor licence is 20 seats.",
            "The team needs 12 seats, and according to the CFO 12 seats are needed.",
            constraints=[self.CAP]) is None
        # ⛔ and two DISTINCT demands of the same number still add
        assert check_pair("The vendor licence is 20 seats.",
                          "The team needs 12 seats, and the auditors need 12 seats.",
                          constraints=[self.CAP]) is not None

    def test_distinct_groups_add_and_only_one_fact_is_counted_once(self) -> None:
        """P2 — the per-unit maximum silenced 12 seats + 10 people = 22 > 20."""
        assert check_pair("The vendor licence is 20 seats.",
                          "The London office needs 12 seats and the Berlin office needs 10 people.",
                          constraints=[self.CAP]) is not None
        assert check_pair("The vendor licence is 20 seats.",
                          "The team needs 18 seats for 18 people.",
                          constraints=[self.CAP]) is None

    def test_a_postmodified_pool_subject_is_still_the_pool(self) -> None:
        """P2 — a `{0,1}` word budget dropped `licence held by the London office`."""
        assert check_pair("The vendor licence held by the London office is allocated 20 seats.",
                          self.DEMAND, constraints=[self.CAP]) is not None
        assert check_pair("The vendor licence is allocated 20 seats.", self.DEMAND,
                          constraints=[self.CAP]) is not None
        # ⛔ and a pool noun in an unrelated clause still governs nothing
        assert check_pair("The licence terms say the auditors are allocated 8 seats.",
                          "The team needs 12 people.", constraints=[self.CAP]) is None


class TestTheFourteenthReviewRound:
    """#14978 round-38 review — the role test's WINDOW was unscoped.

    One root, two mint faces, and two conflicts lost to the narrowing: a pool noun anywhere in
    96 characters licensed the figure, so a subordinate clause could make a demand the ceiling."""

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})
    DEMAND = "The team needs 25 people."

    def test_a_pool_noun_in_an_unrelated_clause_governs_nothing(self) -> None:
        """P1 — `licence` in a subordinate clause skipped the passive-grant veto.

        `The licence terms say the auditors are allocated 8 seats.` wrote `12 > 8` while
        8 + 12 = 20 <= the declared 20; the same sentence without the pool noun abstained.
        """
        for allocation in ("The licence terms say the auditors are allocated 8 seats.",
                           "Under the policy the auditors are allocated 8 seats."):
            assert check_pair(allocation, "The team needs 12 people.",
                              constraints=[self.CAP]) is None, allocation
        # ⛔ and the pool as the pre-copula subject is still the ceiling
        assert check_pair("The vendor licence is allocated 20 seats.", self.DEMAND,
                          constraints=[self.CAP]) is not None

    def test_a_noun_in_a_previous_clause_does_not_govern_this_number(self) -> None:
        """P1 — `The licence review concluded, and 12 seats are required.` became a ceiling."""
        for demand in ("The licence review concluded, and 12 seats are required.",
                       "After the meeting, 12 seats are required."):
            assert check_pair(demand, "Fifteen people need access.",
                              constraints=[self.CAP]) is None, demand
        # ⛔ the appositive and the noun-verb spellings stay inside the window
        for capacity in ("For the vendor licence, 20 seats.",
                         "The vendor licence caps at 20 seats.",
                         "Vendor licence capacity: 20 seats."):
            assert check_pair(capacity, self.DEMAND, constraints=[self.CAP]) is not None, capacity

    def test_a_demand_is_summed_per_unit_so_a_real_conflict_stays_monotone(self) -> None:
        """P2 — abstaining on a MIXED-unit side lost the conflict `25 seats` states alone."""
        assert check_pair("The licence is 20 seats.", "The team needs 25 seats.",
                          constraints=[self.CAP]) is not None
        for demand in ("The team needs 25 seats and the auditors need 30 people.",
                       "The team needs 25 seats, and one person is on leave."):
            assert check_pair("The licence is 20 seats.", demand,
                              constraints=[self.CAP]) is not None, demand
        # ⛔ one fact in two spellings still counts ONCE
        assert check_pair("The vendor licence is 20 seats.",
                          "The team needs 18 seats for 18 people.",
                          constraints=[self.CAP]) is None

    def test_over_is_a_floor_only_when_it_governs_the_number(self) -> None:
        """P2 — the prefix vocabulary applied postfix made a PERIOD word a floor."""
        assert check_pair("The vendor licence is 20 seats over three years.", self.DEMAND,
                          constraints=[self.CAP]) is not None
        for floor in ("The vendor licence is 20 seats or more.",
                      "The vendor licence is 20 seats and up.",
                      "The vendor licence is at least 20 seats."):
            assert check_pair(floor, self.DEMAND, constraints=[self.CAP]) is None, floor


class TestTheThirteenthReviewRound:
    """#14978 round-37 review — six fixes, each one line away from a case round 36 pinned.

    The recurring shape: a licensed alternative (`across|among`, a passive grant, `from`) was
    written wider than the fact it names, or narrower than the noun class it serves. Each is
    pinned here in BOTH directions, which is the property the loop keeps needing."""

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})
    DEMAND = "The team needs 25 people."

    def test_a_distributive_word_under_across_is_still_a_rate(self) -> None:
        r"""P1 — `across|among \w+` matched ANY word, licensing `2 seats across each auditor`."""
        for rate in ("The vendor licence allows 2 seats across each auditor.",
                     "The vendor licence allows 2 seats across every auditor.",
                     "The vendor licence allows 2 seats among each auditor."):
            assert check_pair(rate, "The vendor licence must support 5 people.",
                              constraints=[self.CAP]) is None, rate
        # ⛔ and the whole-pool spellings must keep firing
        assert check_pair("The vendor licence is 20 seats for the whole team.",
                          self.DEMAND, constraints=[self.CAP]) is not None
        assert check_pair("The vendor licence allows 20 seats across the team.",
                          self.DEMAND, constraints=[self.CAP]) is not None

    def test_one_demand_spelled_in_both_units_is_one_demand(self) -> None:
        """P1 — `18 seats for 18 people` was summed ACROSS the mapped unit pair to `36 > 20`.

        `capacity_by_unit` declares both units the SAME pool, so a demand side spanning them
        is one fact in two spellings; summing it double counts. Both sides read exactly, so
        this was a MECHANISM mint, not a spelling one.
        """
        assert check_pair("The vendor licence is 20 seats.",
                          "The team needs 18 seats for 18 people.",
                          constraints=[self.CAP]) is None

    def test_a_floor_on_a_demand_in_the_capacity_unit_still_decides(self) -> None:
        """P2 — the no-ceiling abstain also silenced a floor-bounded DEMAND."""
        for demand in ("At least 25 seats are needed.", "We require 25 seats or more.",
                       "The team needs at least 25 seats.", "No less than 25 seats are required."):
            assert check_pair("The vendor licence is 20 seats.", demand,
                              constraints=[self.CAP]) is not None, demand
        # …while a floor that WOULD have been the ceiling still abstains
        assert check_pair("The vendor licence is at least 25 seats.",
                          "We rely on the vendor licence.", constraints=[self.CAP]) is None
        assert check_pair("The vendor licence is 20 seats or more.", self.DEMAND,
                          constraints=[self.CAP]) is None

    def test_a_passive_grant_about_the_pool_is_the_ceiling(self) -> None:
        """P2 — the passive veto demoted the pool's own size, losing a real `25 > 20`."""
        for capacity in ("The vendor licence is allocated 20 seats.",
                         "The vendor contract is granted 20 seats."):
            assert check_pair(capacity, self.DEMAND, constraints=[self.CAP]) is not None, capacity
        # ⛔ and the beneficiary-subject spelling stays demoted
        assert check_pair("The auditors are allocated 8 seats.",
                          "The team needs 12 people.", constraints=[self.CAP]) is None

    def test_from_is_a_floor_only_when_it_governs_the_number(self) -> None:
        """P2 — a bare `from` demoted every provenance sentence."""
        for capacity in ("The vendor licence from our reseller is 20 seats.",
                         "The licence we bought from Acme is 20 seats."):
            assert check_pair(capacity, self.DEMAND, constraints=[self.CAP]) is not None, capacity
        assert check_pair("The vendor licence is from 20 seats.", self.DEMAND,
                          constraints=[self.CAP]) is None

    def test_the_subject_rule_serves_the_noun_class_not_a_list_of_nine(self) -> None:
        """P2 — `entitlement` / `subscription` lost the appositive spelling of the same fact."""
        for capacity in ("The vendor entitlement, 20 seats.",
                         "The vendor subscription (20 seats)."):
            assert check_pair(capacity, self.DEMAND, constraints=[self.CAP]) is not None, capacity
        # ⛔ and punctuation alone still licences nothing
        assert check_pair("For the audit team, 8 seats have been reserved.",
                          "The team needs 12 people.", constraints=[self.CAP]) is None


class TestTheTwelfthReviewRound:
    """#14978 round-36 review — the round-35 rules' own licences, all five reproduced.

    Every finding here was a spelling one delimiter, one word class or one position away
    from a case the previous round pinned: the punctuation licence, the passive grant, the
    postfix floor, the floor reclassified as demand, and the whole-pool quantifier."""

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})
    DEMAND = "The team needs 25 people."

    def test_punctuation_alone_does_not_make_a_figure_the_ceiling(self) -> None:
        """P1 — a bare `,` / `(` / `of` alternative promoted ANY figure to the pool.

        8 reserved + 12 needed = 20 ≤ 20, yet the 8 became the ceiling and displaced the
        declared bound; and the mirror `25 seats are required` was demoted, losing a real
        conflict. The pool NOUN is what licences the figure.
        """
        assert check_pair("For the audit team, 8 seats have been reserved.",
                          "The team needs 12 people.", constraints=[self.CAP]) is None
        assert check_pair("An allocation of 5 seats.",
                          "The team needs 8 people.", constraints=[self.CAP]) is None
        assert check_pair("For the audit team, 25 seats are required.",
                          "The licence is 20 seats.", constraints=[self.CAP]) is not None

    def test_a_passive_grant_is_an_allocation(self) -> None:
        """P1 — `The auditors are allocated 8 seats` satisfied `are` and became the ceiling.

        The round-35 fix keyed the distributive SUBJECT on `each|every|per` and left the
        plural subject of the same sentence promoted (pre-existing, unpinned).
        """
        for grant in ("The auditors are allocated 8 seats.",
                      "The auditors are assigned 8 seats.",
                      "The audit team is granted 8 seats."):
            assert check_pair(grant, "The team needs 12 people.",
                              constraints=[self.CAP]) is None, grant

    def test_a_postfix_floor_is_a_floor(self) -> None:
        """P1 — `20 seats or more` read as the EXACT ceiling: 25 people is satisfiable."""
        for capacity in ("The vendor licence is 20 seats or more.",
                         "The vendor licence is 20 seats or greater.",
                         "The vendor licence is 20 seats and up.",
                         "The vendor licence is 20 seats upwards.",
                         "The vendor licence is from 20 seats."):
            assert check_pair(capacity, self.DEMAND, constraints=[self.CAP]) is None, capacity

    def test_a_floor_in_the_capacity_unit_is_not_a_demand_either(self) -> None:
        """P1 — demoting the floor made the declared-bound path invent the conflict.

        `The licence is at least 25 seats` against a side stating no number wrote
        `25 seat of demand against a capacity of 20 seat` — no ceiling is known, so the
        leg abstains, exactly as it does with `bound=None`.
        """
        assert check_pair("The vendor licence is at least 25 seats.",
                          "We rely on the vendor licence.", constraints=[self.CAP]) is None

    def test_a_whole_pool_quantifier_is_not_a_partition_frame(self) -> None:
        """P2 — `20 seats for the whole team` is still the ceiling."""
        assert check_pair("The vendor licence is 20 seats for the whole team.",
                          self.DEMAND, constraints=[self.CAP]) is not None
        assert check_pair("The vendor licence allows 20 seats across the team.",
                          self.DEMAND, constraints=[self.CAP]) is not None
        # ⛔ and the per-beneficiary spelling that round 34 demoted stays demoted
        assert check_pair("The vendor licence allows 2 seats for auditors.",
                          "The vendor licence must support 5 people.",
                          constraints=[self.CAP]) is None


class TestTheEleventhReviewRound:
    """#14978 round-35 review — the round-34 fix's own blind spots, both directions.

    Two P1s and two P2s, all in the role test one round old: a FLOOR on a ceiling was read
    as the exact ceiling, a per-unit RATE whose beneficiary is the sentence's subject was
    promoted to the pool, four capacity spellings were demoted to demand (silent loss), and
    the search ran on the RAW text while the `verbatim` came from the DIGITISED one."""

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})
    DEMAND = "Twenty-five people need access to the vendor licence."

    def test_a_floor_on_a_ceiling_is_not_the_ceiling(self) -> None:
        """P1 — `at least 20 seats` is satisfiable at 30, so 25 people is not impossible.

        The share leg keeps a lower-bounded quantity on purpose (`>= 60 + 70` is certainly
        `>= 130 %`); that rationale INVERTS for a capacity, and reusing it wrote a NAND.
        """
        for capacity in ("The vendor licence is at least 20 seats.",
                         "Our vendor licence has a minimum of 20 seats.",
                         "The vendor licence is at least twenty seats.",
                         "The vendor licence holds more than 20 seats."):
            assert check_pair(capacity, self.DEMAND, constraints=[self.CAP]) is None, capacity
        # ⛔ and a DEMAND floor must still decide (the sumBound rationale's real home)
        assert check_pair("No less than 25 people need access.",
                          "We hold 20 seats.", constraints=[self.CAP]) is not None

    def test_a_per_unit_rate_whose_beneficiary_is_the_subject_is_not_a_pool(self) -> None:
        """P1 — `Each auditor is allocated 5 seats` satisfied `are` and displaced `bound`."""
        for rate in ("Each auditor is allocated 5 seats.",
                     "The plan provides 5 seats, one for each auditor.",
                     "5 seats per auditor are provided."):
            assert check_pair(rate, "Six people need access to the vendor licence.",
                              constraints=[self.CAP]) is None, rate

    def test_a_capacity_spelled_with_its_noun_or_its_subject_still_fires(self) -> None:
        """P2 — four spellings the evidence rule demoted, losing a real `25 > 20` in silence."""
        for capacity in ("The vendor licence caps at 20 seats.",
                         "Vendor licence capacity: 20 seats.",
                         "The vendor licence (20 seats).",
                         "A vendor licence of 20 seats.",
                         "For the vendor licence, 20 seats.",
                         "The vendor licence is capped at 20 seats.",
                         "The vendor licence is limited to 20 seats."):
            assert check_pair(capacity, self.DEMAND, constraints=[self.CAP]) is not None, capacity

    def test_the_role_survives_a_number_spelled_in_words(self) -> None:
        """P2 — the search ran on the RAW text for a `verbatim` built from `_digitise`."""
        for spelled in ("holds 20 seats", "holds twenty seats", "has twenty seats",
                        "is twenty seats", "is 20 seats"):
            capacity = f"The vendor licence {spelled}."
            assert check_pair(capacity, self.DEMAND, constraints=[self.CAP]) is not None, capacity


class TestTheTenthReviewRound:
    """#14978 round-34 review — the capacity ROLE needs evidence, not unit membership.

    P1: a DEMAND spelled in the capacity's own unit was promoted to the ceiling, which both
    compared the wrong number and silently discarded the pack's declared `bound`. The
    detection was `q.unit == spec.unit`, and `capacity_by_unit` exists precisely so a demand
    may be stated in that unit — so the test the mapping makes ambiguous decided the role."""

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat",
                         capacity_by_unit={"seat": "person"})

    def test_a_demand_in_the_capacitys_own_unit_is_not_the_ceiling(self) -> None:
        for demand, people in (
            ("The auditors need 2 seats.", "The team needs 5 people."),
            ("The auditors need 2 people.", "The team needs 5 people."),
            # the beneficiary spelling: an ALLOCATION of the pool, not its ceiling
            ("The vendor licence allows 2 seats for auditors.",
             "The vendor licence must support 5 people."),
            # the mirror direction — the capacity spelled in the demand unit
            ("The vendor licence is 20 people.", "The team needs 10 seats."),
        ):
            assert check_pair(demand, people, constraints=[self.CAP]) is None, demand

    def test_the_declared_bound_is_never_discarded(self) -> None:
        """The expression must name the DECLARATION's ceiling, never a demand."""
        verdict = check_pair("We hold 20 seats.", "The team needs 25 people.",
                            constraints=[self.CAP])
        assert verdict is not None
        assert "capacity of 20 seat" in verdict.expression, verdict.expression
        assert "demand" in verdict.expression

    def test_a_ceiling_with_evidence_still_fires_in_every_spelling(self) -> None:
        for capacity in ("The vendor licence is 20 seats.", "We hold 20 seats.",
                         "20 seats are available.", "The licence allows 20 seats.",
                         "The licence has a capacity of 20 seats.",
                         "The base licence is 20 seats, and the contractor licence adds 5 seats."):
            demand = ("We need 30 people." if "adds" in capacity
                      else "The team needs 25 people.")
            assert check_pair(capacity, demand, constraints=[self.CAP]) is not None, capacity

    def test_a_capacity_sum_of_two_grants_is_still_one_pool(self) -> None:
        """20 + 5 seats against 25 people is compatible — both halves must stay in the sum."""
        assert check_pair("The base licence is 20 seats, and the contractor licence adds 5 seats.",
                          "We need 25 people.", constraints=[self.CAP]) is None
        assert check_pair("The base licence is 20 seats, and the contractor licence adds 5 seats.",
                          "We need 26 people.", constraints=[self.CAP]) is not None


class TestTheNinthReviewRound:
    """#14978 round-33 review — the bound table's OWN members, in both positions.

    Round 33 found two holes in the mechanism the previous round introduced: the FRONTED
    read did not cover members spelled without a preposition, and the table lacked the
    synonym family a forecast capture produces. Both were minted in one position and
    abstained in the other, so the pins below are a PROPERTY over the table, not a list."""

    OTHER = "Sales takes 70% of the budget."

    def test_every_bound_phrase_answers_the_same_in_both_positions(self) -> None:
        """P1 — the table's members must not depend on WHERE they are spelled.

        The comment on `_BOUND_PHRASES` claims "a member cannot exist in one position and
        not the other", and nothing graded that until this pin: for every member, the
        postfix spelling and the fronted spelling must both abstain.
        """
        from tortoise.constraint_incompatibility import _APPROX_PHRASES, _BOUND_PHRASES

        spellings = []
        for phrase in tuple(_BOUND_PHRASES) + tuple(_APPROX_PHRASES):
            words = phrase.replace(r"\s+", " ").replace("\\s", " ")
            words = words.replace("(?:", "").replace(")?", "").replace("?\\.", "")
            words = words.replace("\\.", "").replace(")", "").replace("(", "")
            if not words.strip() or any(c in words for c in "|[]{}+*?\\"):
                continue
            # ⛔ `at the very` is the TRUNCATED member: it delegates to `_TRUNCATED_VERY` +
            # `_CAP_CONTINUATION`, so `… at the very.` is deliberately not a cap. Its real
            # spellings are pinned by `test_a_cap_split_by_the_pool_capture_is_still_a_cap`.
            if words.strip().lower() == "at the very":
                continue
            spellings.append(words.strip())
        assert len(spellings) > 20, "the table shrank — this pin reads it, it does not list it"
        for words in spellings:
            postfix = f"Marketing takes 60% of the budget {words}."
            fronted = f"{words.capitalize()}, marketing takes 60% of the budget."
            assert check_pair(postfix, self.OTHER) is None, postfix
            assert check_pair(fronted, self.OTHER) is None, fronted

    def test_the_synonym_family_of_a_cap_is_a_cap(self) -> None:
        """P1 — `at the top end` / `at the ceiling` / `at its peak` minted in every position.

        These are the spellings a forecast capture actually produces ("we expect 60 % at
        the top end"), and each wrote `130 %` in both positions while `at the outside`
        abstained — the same class as the `give or take` fix one round earlier.
        """
        for words in ("at the top end", "at the upper end", "at the high end",
                      "at the ceiling", "at its peak"):
            assert check_pair(f"Marketing takes 60% of the budget {words}.",
                              self.OTHER) is None, words
            assert check_pair(f"{words.capitalize()}, marketing takes 60% of the budget.",
                              self.OTHER) is None, words
        assert check_pair("The licence is 20 seats.",
                          "At the very most, 25 people need access.",
                          constraints=[CAPACITY]) is None

    def test_a_cap_split_by_the_pool_capture_is_still_a_cap(self) -> None:
        """P1 — `_SHARE`'s greedy pool capture stops mid-phrase (`… at the top` + `end.`).

        The bound search ran on the MATCH alone, so a phrase the capture had split was
        invisible and the cap was summed as an exact draw.
        """
        assert check_pair("Marketing takes 60% of the budget at the top end.",
                          self.OTHER) is None
        # ⛔ and a FLOOR in the same split shape must still decide
        assert check_pair("Marketing takes 60% of the budget at the very least.",
                          self.OTHER) is not None


class TestTheEighthReviewRound:
    """#14978 round-32 review — the tables that disagreed with each other.

    The theme this round: three hand-written lists described ONE concept (a bound), so a
    spelling present in one position was absent in another and the WORD ORDER decided the
    answer. The tables are derived from `_BOUND_PHRASES` / `_APPROX_PHRASES` now, and
    these pins hold the positions together."""

    OTHER = "Sales takes 70% of the budget."

    def test_a_bound_is_a_bound_in_prefix_and_postfix_position(self) -> None:
        """P1 — `at best`/`at worst`/`at the most` were POSTFIX-only.

        *"At best, marketing takes 60 %"* — the same two caps as the sentence-final
        spelling — was summed to 130 % on the share, declared-`sumBound` and capacity
        legs. A FRONTED bound (the phrase opens the clause and a comma closes it) is now
        read too, anchored at the segment start so a later clause's bound cannot reach it.
        """
        for spelling in ("At best, marketing takes 60% of the budget.",
                         "At worst, marketing takes 60% of the budget.",
                         "Marketing takes 60% of the budget at best.",
                         "Marketing takes 60% of the budget at worst.",
                         "Marketing takes 60% of the budget, at the most."):
            assert check_pair(spelling, self.OTHER) is None, spelling
        for spelling in ("At the most, 25 people need access.",
                         "At the very outside, 25 people need access.",
                         "25 people need access, at the most."):
            assert check_pair("The licence is 20 seats.", spelling,
                              constraints=[CAPACITY]) is None, spelling
        # ⛔ a FLOOR is not a cap and must still decide — the same phrase family
        assert check_pair("Marketing takes 60% of the budget at the very least.",
                          self.OTHER) is not None

    def test_an_approximation_is_an_approximation_in_every_spelling(self) -> None:
        """P1 — `give or take` / `more or less` / `plus or minus` were in neither table."""
        for spelling in ("Marketing takes 60% of the budget, give or take.",
                         "Marketing takes 60% of the budget, more or less.",
                         "Marketing takes 60% of the budget, plus or minus.",
                         "Marketing takes 60% of the budget, roughly."):
            assert check_pair(spelling, self.OTHER) is None, spelling
        assert check_pair("The licence is 20 seats.",
                          "25 people need access, give or take.",
                          constraints=[CAPACITY]) is None

    def test_a_fiscal_prefix_on_both_ends_is_still_a_span(self) -> None:
        """P1 — `FY25-FY26` matched no span, so its two `fy` tokens met a one-year claim."""
        for spelling in ("Marketing takes 60% of the budget in FY25-FY26.",
                         "Marketing takes 60% of the budget in FY2025-FY2026."):
            assert check_pair(spelling,
                              "Sales takes 70% of the budget in FY26.") is None, spelling
            assert check_pair(spelling,
                              "Sales takes 70% of the budget in 2026.") is None, spelling

    def test_an_initial_is_not_a_sentence_boundary(self) -> None:
        """P1 — `per J. Smith` split the clause and discarded the negation."""
        for spelling in ("Marketing is not, per J. Smith, allocated 60% of the budget.",
                         "Marketing is not, per A. Jones, allocated 60% of the budget."):
            assert check_pair(spelling, self.OTHER) is None, spelling

    def test_a_prepositional_head_negates(self) -> None:
        """P1 — `not as planned` read as a `not <bare NP>` contrast and was deleted."""
        for spelling in ("Marketing was, not as planned, allocated 60% of the budget.",
                         "Marketing is (not as expected) allocated 60% of the budget.",
                         "Marketing is (not in scope) allocated 60% of the budget."):
            assert check_pair(spelling, self.OTHER) is None, spelling
        # a genuine contrast still asserts
        assert check_pair("Marketing (not sales) takes 60% of the budget.",
                          self.OTHER) is not None

    def test_pair_scoring_stays_linear(self) -> None:
        """P2 — `check_pair` re-folded both rows per pair: 12 KB took 10 s, 50 KB 656 s.

        `_comparable` is memoised now (bounded, 64 entries), so scoring a wide row is
        linear rather than quadratic in the pair count.
        """
        import time as _time

        row = " ".join(f"Fund {i} takes {i}% of the 2027 budget." for i in range(600))
        start = _time.perf_counter()
        check_pair(row, self.OTHER)
        elapsed = _time.perf_counter() - start
        assert elapsed < 5.0, (
            f"`check_pair` took {elapsed:.2f} s on {len(row)} characters — the per-pair "
            "re-fold is back (12 KB measured 10.0 s and 50 KB 656 s before the fix)")


class TestTheSeventhReviewRound:
    """#14978 round-31 review — the allow-lists that were still deciding answers.

    Four of the five findings were the SAME property: a closed list standing in for a
    class. The pins below are written per CLASS, so a new spelling of the same fact
    cannot pass by not being on a list."""

    OTHER = "Sales takes 70% of the budget."

    def test_a_cap_is_a_cap_in_every_position(self) -> None:
        r"""P1 — `(?=\s|$)` made `at the most`/`tops` a cap only before whitespace.

        `…, at the most.` (sentence-final, comma-attached) and `… (at the most) …`
        minted 130 % while `… at the most` abstained: the same two caps, summed because
        of the PUNCTUATION after the phrase. `\b` closes the phrase; no lookahead is
        needed, and the tail now also drops a leading `(`.
        """
        for spelling in ("Marketing takes 60% of the budget at the most.",
                         "Marketing takes 60% of the budget, at the most.",
                         "Marketing takes 60% of the budget (at the most) for the first year.",
                         "Marketing takes 60% of the budget tops.",
                         "Marketing takes 60% of the budget, tops.",
                         "Marketing takes 60% of the budget at worst.",
                         "Marketing takes 60% of the budget, at the very most."):
            assert check_pair(spelling, self.OTHER) is None, spelling

    def test_an_approximation_is_a_cap_on_either_side(self) -> None:
        """P1 — `roughly 60 %` abstained while `60 % … , roughly` was summed.

        Prefix approximation was handled (`_BOUND_WORD`); the postfix spelling of the
        same claim was not, so one fact decided two ways by word order.
        """
        for spelling in ("Marketing takes 60% of the budget, roughly.",
                         "Marketing takes 60% of the budget, approximately.",
                         "Marketing takes roughly 60% of the budget.",
                         "Marketing takes approximately 60% of the budget."):
            assert check_pair(spelling, self.OTHER) is None, spelling

    def test_every_connective_of_a_span_is_a_span(self) -> None:
        """P1 — `through`/`across`/`between … and` left both years standalone.

        With only `-–—/to`, *"over 2025 through 2026"* yielded `{2025, 2026}` and its own
        `2026` intersected a plain `2026`, summing two shares of two different wholes.
        `and` is admitted only in the `between X and Y` framing — *"in 2025 and 2026"* is
        a genuine two-year LIST and must still compete with a one-year claim.
        """
        other = "Sales takes 70% of the budget in 2026."
        for spelling in ("Marketing takes 60% of the budget over 2025 through 2026.",
                         "Marketing takes 60% of the budget across 2025 and 2026.",
                         "Marketing takes 60% of the budget between 2025 and 2026.",
                         "Marketing takes 60% of the budget from 2025 to 2026.",
                         "Marketing takes 60% of the budget in 2025-2026."):
            assert check_pair(spelling, other) is None, spelling
        assert check_pair("Marketing takes 60% of the budget in 2025 and 2026.",
                          other) is not None

    def test_a_span_marker_does_not_depend_on_its_spelling(self) -> None:
        """P2 — the marker carried the RAW spelling, so `2025-26` never met `2025-2026`."""
        assert check_pair("Marketing takes 60% of the budget in 2025-26.",
                          "Sales takes 70% of the budget in 2025-2026.") is not None

    def test_contrast_is_decided_by_word_class(self) -> None:
        """P1 — an adverb missing from the allow-list read as a CONTRASTED NOUN.

        `(not exactly)`, `(not usually)`, `(not strictly)` deleted the negation and minted
        130 %, while listed adverbs abstained — the answer depended on whether the word
        happened to be in a set. A `not <noun phrase>` is a contrast only when it has no
        predicate word at all (no verb, modal, auxiliary, or `-ly` adverb); `no …` is
        always a negation (`no plans` = does not plan).
        """
        for spelling in ("Marketing is (not exactly) allocated 60% of the budget.",
                         "Marketing is (not usually) allocated 60% of the budget.",
                         "Marketing is (not strictly) allocated 60% of the budget.",
                         "Marketing is (not currently) allocated 60% of the budget.",
                         "Marketing has (no plans) to take 60% of the budget.",
                         "Marketing is (not a large share) allocated less than 60%."):
            assert check_pair(spelling, self.OTHER) is None, spelling
        # genuine contrasts assert, including the comment-adverbial `not only`
        for spelling in ("Marketing (not sales) takes 60% of the budget.",
                         "Marketing (not only sales) takes 60% of the budget."):
            assert check_pair(spelling, self.OTHER) is not None, spelling


class TestTheSixthReviewRound:
    """#14978 round-30 review — the long tail of the same three mechanisms.

    Round 30 found no regression from the previous rewrite, which is why these are narrow:
    a formal spelling of a cap, the FIRST year of a fiscal span, an adverb inside an
    aside, and a colon inside an identifier. Each is pinned beside its working neighbour
    so the class, not the spelling, is what the pins hold."""

    OTHER = "Sales takes 70% of the budget."

    def test_every_spelling_of_a_cap_is_a_cap(self) -> None:
        """P1 — `at the most` was absent, so two CAPS were summed into a false NAND.

        Two caps are compatible (55 % + 60 % satisfies both), so the formal spelling of
        the phrase minted `130 %` on the share, declared-sumBound AND capacity legs while
        its short neighbour abstained.
        """
        for spelling in ("Marketing takes 60% of the budget at the most.",
                         "Marketing takes 60% of the budget at best.",
                         "Marketing takes 60% of the budget tops.",
                         "Marketing takes 60% of the budget at the outside.",
                         "Marketing takes 60% of the budget at the very most.",
                         "Marketing takes 60% of the budget at most."):
            assert check_pair(spelling, self.OTHER) is None, spelling
        for spelling in ("25 people need access at the most.",
                         "25 people need access, at the most.",
                         "25 people need access at most."):
            assert check_pair("The licence is 20 seats.", spelling,
                              constraints=[CAPACITY]) is None, spelling

    def test_the_first_year_of_a_fiscal_span_is_suppressed_too(self) -> None:
        """P1 — suppression was by CONTAINMENT, so `fy2025` survived beside its span.

        `_PERIOD` matches the `FY2025` of `FY2025-2026` from the `F` — i.e. it STARTS
        BEFORE the span — so a containment test left `fy2025` alive, it intersected
        `{fy2025, span:2025-2026}`, and a ONE-year share was summed with a TWO-year one.
        Suppression is an OVERLAP test now, and both directions are pinned.
        """
        assert check_pair(
            "Marketing takes 60% of the budget in FY2025.",
            "Sales takes 70% of the budget in FY2025-2026.") is None
        assert check_pair(
            "Marketing takes 60% of the budget in FY2025-2026.",
            "Sales takes 70% of the budget in 2026.") is None
        assert check_pair(
            "Marketing takes 60% of the budget in 2025-2026.",
            "Sales takes 70% of the budget in 2025-2026.") is not None

    def test_an_adverb_inside_an_aside_is_not_a_contrast(self) -> None:
        """P1 — `(not currently)` was read as `not <noun phrase>` and the negation deleted.

        The same adverbs OUTSIDE an aside negate normally, and every delimiter form of the
        aside failed, so the aside alone decided the answer.
        """
        for spelling in ("Marketing is (not currently) allocated 60% of the budget.",
                         "Marketing is — not yet — allocated 60% of the budget.",
                         "Marketing has (not really) been allocated 60% of the budget.",
                         "Marketing is [not always] allocated 60% of the budget."):
            assert check_pair(spelling, self.OTHER) is None, spelling
        # a genuine CONTRAST still asserts — the adverb list must not swallow it
        assert check_pair("Marketing (not sales) takes 60% of the budget.",
                          self.OTHER) is not None
        assert check_pair("Marketing (not only sales) takes 60% of the budget.",
                          self.OTHER) is not None

    def test_a_colon_inside_an_identifier_is_not_a_clause_break(self) -> None:
        """P2 — `:` broke unconditionally, so `https://`, `1:1` and `9:30` cut a negation."""
        for spelling in (
                "Marketing is not per https://example.com/a/b allocated 60% of the budget.",
                "Marketing is not on a 1:1 basis allocated 60% of the budget.",
                "Marketing is not at 9:30 allocated 60% of the budget."):
            assert check_pair(spelling, self.OTHER) is None, spelling
        # a real colon boundary still splits
        assert check_pair("The travel budget is not approved: sales takes 60% of the "
                          "budget.", self.OTHER) is not None


class TestTheFifthReviewRound:
    """#14978 round-29 review — every fix from the previous round, one step further out.

    The pattern is now explicit enough to name: each round's fix was pinned on the shape
    that had been measured, and each round's MINT lived one delimiter / one word / one
    prefix away from it. These pins are written in the neighbouring shape deliberately."""

    OTHER = "Sales takes 70% of the budget."

    def test_a_denial_is_not_limited_to_six_words(self) -> None:
        """P1 — the filler was a WORD COUNT, so ordinary prose read as an assertion.

        *"Marketing is not permitted under the current policy to take 60 %"* is seven
        filler words; the window admitted six, so the denial was invisible and the pair
        wrote 130 %. The window is the clause segment now, which is what a cost bound
        should be.
        """
        assert check_pair(
            "Marketing is not permitted under the current policy to take 60% of the "
            "budget.", self.OTHER) is None
        # …and a coordinated SECOND predicate still fires.
        assert check_pair("Marketing did not forecast this, and takes 60% of the budget.",
                          self.OTHER) is not None

    def test_a_semicolon_inside_an_aside_is_not_a_clause_break(self) -> None:
        """P1 — `;` broke unconditionally, cutting a negation that sat OUTSIDE the aside."""
        for spelling in (
            "Marketing is not (under the current plan; subject to review) allocated 60% "
            "of the budget.",
            "Marketing is not [under the plan; subject to review] allocated 60% of the "
            "budget.",
            "Marketing is not, under the current plan, allocated 60% of the budget.",
        ):
            assert check_pair(spelling, self.OTHER) is None, spelling
        # a semicolon in OPEN clause text still splits (the pinned case)
        assert check_pair(
            "The travel budget is not approved; Marketing takes 60% of the budget.",
            self.OTHER) is not None

    def test_a_fiscal_prefix_does_not_defeat_a_year_span(self) -> None:
        """P1 — `\b` cannot match between `Y` and `2`, so `FY2025-2026` named no span.

        The SECOND year then survived as a bare `2026` and a two-year share was summed
        with a one-year share — round 21's own defect, one prefix away.
        """
        other = "Sales takes 70% of the budget in 2026."
        for spelling in ("Marketing takes 60% of the budget in FY2025-2026.",
                         "Marketing takes 60% of the budget in CY2025-2026.",
                         "Marketing takes 60% of the budget in 2025-2026."):
            assert check_pair(spelling, other) is None, spelling

    def test_a_count_cap_survives_a_semicolon(self) -> None:
        """P1 — `;` cut the count's own cap, so a stated cap wrote a capacity NAND."""
        assert check_pair("The licence is 20 seats.",
                          "25 people need access; at most.",
                          constraints=[CAPACITY]) is None
        # a NEW clause's maximum still ends the search — it does not excuse the demand
        for spelling in ("25 people need access; the plan allows a maximum of three "
                         "tranches.",
                         "25 people need access, the plan allows a maximum of three "
                         "tranches.",
                         "25 people need access, and the plan allows a maximum of three "
                         "tranches."):
            assert check_pair("The licence is 20 seats.", spelling,
                              constraints=[CAPACITY]) is not None, spelling

    def test_a_real_sentence_end_after_a_short_word_still_splits(self) -> None:
        """P2 — the abbreviation rule silenced a real boundary one letter away.

        *"…for Team. Sales takes 60 %"* abstained while *"…for the team. …"* fired. The
        vocabulary decides first (`Prof.`, `Dept.`), and an UNLISTED short capitalised
        token needs its right-hand context to be an abbreviation.
        """
        assert check_pair("Marketing is not approved for Team. Sales takes 60% of the "
                          "budget.", self.OTHER) is not None
        for abbrev in ("Prof. Smith", "Dept.", "No. 5"):
            assert check_pair(f"Marketing is not, per {abbrev}, allocated 60% of the "
                              f"budget.", self.OTHER) is None, abbrev

    def test_a_contrasting_aside_does_not_negate_the_predicate(self) -> None:
        """P2 — `(not sales)` contrasts WHO; it does not deny the share.

        Preserving every `not` inside an aside silenced a real 130 %. A negation is kept
        only where there is a verb (or pure negation spelling) to carry it.
        """
        assert check_pair("Marketing (not sales) takes 60% of the budget.",
                          self.OTHER) is not None
        for spelling in ("Marketing is (not) allocated 60% of the budget.",
                         "Marketing is (no longer) allocated 60% of the budget.",
                         "Marketing is (hasn't) allocated 60% of the budget."):
            assert check_pair(spelling, self.OTHER) is None, spelling


class TestTheFourthReviewRound:
    """#14978 round-28 review — the fixes above, each broken one step from its own pin.

    Three of the four mints below were introduced BY the previous round's fix: the aside
    strip deleted a negation it was written to respect, its length bound decided the
    answer, and its "three letters before the terminator" rule minted for every
    four-letter abbreviation. That is why each is now pinned in the neighbouring shape
    rather than only the shape that was measured."""

    OTHER = "Sales is allocated 70% of the budget."

    def test_an_aside_that_carries_the_negation_still_negates(self) -> None:
        """P1 — the strip replaced the aside with a SPACE, deleting `(not)` itself."""
        for spelling in ("Marketing is (not) allocated 60% of the budget.",
                         "Marketing is [never] allocated 60% of the budget.",
                         "Marketing is — not — allocated 60% of the budget.",
                         "Marketing is (no longer) allocated 60% of the budget.",
                         "Marketing is /not/ allocated 60% of the budget."):
            assert check_pair(spelling, self.OTHER) is None, spelling

    def test_an_asides_length_does_not_decide_the_answer(self) -> None:
        """P1 — the `{1,160}` cost bound flipped abstain→mint at 161 characters.

        A 184-character finance aside is ordinary business prose; a bound that exists for
        COST must not be the thing that decides whether a NAND is written.
        """
        long_aside = (
            "Marketing is not, approved by the finance committee and subject to the "
            "usual quarterly review process before the final sign-off by the board of "
            "directors, allocated 60% of the budget.")
        assert len(long_aside) > 160
        assert check_pair(long_aside, self.OTHER) is None

    def test_a_four_letter_abbreviation_is_not_a_sentence_boundary(self) -> None:
        """P1 — "≥3 letters before the terminator" minted for `Prof.`, `Inc.`, `Dept.`…

        The rule was pinned only in the direction its own threshold covered (`U.S.`,
        `e.g.` — two letters), so every four-letter abbreviation one step past it split
        the clause, discarded the negation and wrote 130 %.
        """
        for abbrev in ("Prof. Smith", "Inc.", "Corp.", "Dept.", "Univ.", "Gov.", "Rev.",
                       "Est.", "approx.", "etc.", "U.S. Treasury", "Mr. Smith"):
            spelling = f"Marketing is not, per {abbrev}, allocated 60% of the budget."
            assert check_pair(spelling, self.OTHER) is None, abbrev
        # …while a real sentence boundary still splits, in every spelling.
        for spelling in (
            "The travel budget is not approved. Marketing takes 60% of the budget.",
            "The travel budget is not approved; Marketing takes 60% of the budget.",
            "The travel budget is not approved: Marketing takes 60% of the budget.",
        ):
            assert check_pair(spelling, self.OTHER) is not None, spelling

    def test_no_longer_denies(self) -> None:
        """P1 — `longer` sat with the comparatives, so `no longer` read as an assertion.

        *"Marketing no longer takes 60 %"* means it STOPPED, so a 70 % claim beside it is
        compatible — but the exclusion suppressed the negation and the pair minted 130 %.
        Only `no longer THAN` is a bound.
        """
        assert check_pair("Marketing no longer takes 60% of the budget.",
                          self.OTHER) is None
        assert check_pair("Marketing no longer allocates 60% of the budget.",
                          "Sales is allocated 70% of the budget.") is None
        # a real comparitive bound is still a bound (and a cap is not summed)
        assert check_pair("Marketing takes no more than 60% of the budget.",
                          self.OTHER) is None

    def test_a_comma_before_a_counts_cap_does_not_hide_it(self) -> None:
        """P1 — the count's tail was cut at ANY comma, so `", at most"` minted.

        *"25 people need access, at most."* is compatible with a 20-seat licence (demand
        could be 12) and wrote a capacity NAND, one comma away from the comma-less
        spelling the same branch pins as abstaining. The search now stops only where a
        NEW CLAUSE opens.
        """
        for spelling in ("25 people need access, at most.",
                         "25 people need access, or so.",
                         "25 people need access, max.",
                         "25 people need access at most."):
            assert check_pair("The licence is 20 seats.", spelling,
                              constraints=[CAPACITY]) is None, spelling
        # a NEW CLAUSE still ends the search, so an unrelated maximum cannot excuse it
        assert check_pair(
            "The licence is 20 seats.",
            "25 people need access, and the plan allows a maximum of three tranches.",
            constraints=[CAPACITY]) is not None

    def test_a_named_span_does_not_swallow_a_standalone_year(self) -> None:
        """P2 — the span suppression was SET-WIDE, so an unrelated year vanished.

        A row that merely NAMES a span lost its own standalone year, so two shares of the
        SAME year stopped competing. Suppression is positional now: a year inside a span
        is dropped, a year beside one is not.
        """
        assert check_pair(
            "Fund A takes 60% of the budget in 2026, and the 2025-2026 plan confirms it.",
            "Fund B takes 70% of the budget in 2026.") is not None
        # …and a span still does not compete with its own years (the round-21 fix).
        assert check_pair("Fund A takes 60% of the budget in 2026.",
                          "Fund B takes 70% of the budget in 2025-2026.") is None


class TestTheThirdReviewRound:
    """#14978 round-27 review, P1s — four mints the previous guards could not see.

    Each is a MINT in the direction this module exists to prevent (a fabricated
    incompatibility), each was reproduced through `check_pair` before it was fixed, and
    each is pinned in BOTH directions: the spelling that must abstain AND the neighbour
    that must still fire, so a fix cannot buy silence by silencing the class."""

    OTHER = "Sales takes 70% of the budget."

    def test_a_long_aside_does_not_hide_the_negation(self) -> None:
        """P1 — an aside longer than the six-word window made the share asserted.

        The window admits six words of filler, so *"is not, under the current annual
        spending plan, allocated 60 %"* was read as ASSERTED and summed to 130 %, while
        the same sentence with the aside one word shorter abstained — a behaviour change
        from a word count, with no bound stated anywhere. The aside is now removed before
        the window is read (its CLOSING comma is what distinguishes it from a coordinated
        second predicate, which still fires).
        """
        for spelling in (
            # the aside at, above and below the old window's limit
            "Marketing is not, under the current annual spending, allocated 60% of the "
            "budget.",
            "Marketing is not, under the current annual spending plan, allocated 60% of "
            "the budget.",
            "Marketing is not, subject to the approval of the board of directors, "
            "allocated 60% of the budget.",
            # ⛔ EVERY DELIMITER PAIR, not only the comma (#14978 review, P1): the
            # em-dash, parenthesis and bracket spellings of the SAME aside each minted
            # 130 % while the comma version abstained.
            "Marketing is not — under the current annual spending plan — allocated 60% "
            "of the budget.",
            "Marketing is not (under the current annual spending plan) allocated 60% of "
            "the budget.",
            "Marketing is not [under the current annual spending plan] allocated 60% of "
            "the budget.",
            # …and an aside carrying an ABBREVIATION, whose dot once defeated the strip
            "Marketing is not, per the U.S. Treasury, allocated 60% of the budget.",
        ):
            assert check_pair(spelling, self.OTHER) is None, spelling
        # ⛔ AND A COORDINATED PREDICATE IS NOT AN ASIDE — it has no closing comma.
        assert check_pair("Marketing did not forecast this, and takes 60% of the budget.",
                          self.OTHER) is not None

    def test_a_bare_no_is_a_negation(self) -> None:
        """P1 — `no` was not in the vocabulary, so one fact had two answers by spelling.

        *"does not plan to take 60 %"* abstained while *"has NO plans to take 60 %"* — the
        same claim — minted 130 %. The idioms that only LOOK negative are excluded, and a
        `no … than` BOUND is a cap/floor, not a negation.
        """
        for spelling in ("Marketing has no plans to take 60% of the budget.",
                         "There is no chance that marketing takes 60% of the budget.",
                         "Marketing does not plan to take 60% of the budget."):
            assert check_pair(spelling, self.OTHER) is None, spelling
        # `no doubt` asserts. ⛔ `no question THAT` asserts but `no question OF` DENIES
        # (#14978 review, P2) — exempting the noun wholesale made the denying spelling
        # mint `130 %`. The preposition decides.
        assert check_pair("There is no doubt that marketing takes 60% of the budget.",
                          self.OTHER) is not None
        assert check_pair("There is no question that marketing takes 60% of the budget.",
                          self.OTHER) is not None
        assert check_pair("There is no question of marketing taking 60% of the budget.",
                          self.OTHER) is None
        # a FLOOR still fires — `no fewer than 60 %` is a stated minimum
        assert check_pair("Marketing takes no fewer than 60% of the budget.",
                          self.OTHER) is not None

    def test_a_counts_cap_can_follow_its_predicate(self) -> None:
        """P1 — the postfix bound was only read when it sat immediately after the number.

        *"25 people need access **at most**."* against a 20-seat licence wrote a capacity
        NAND while *"We need 25 people at most …"* abstained, and two caps are compatible
        (10 people satisfies both). A COUNT has no pool capture to swallow intervening
        words, so its bound is searched to the next clause terminator; a SHARE keeps the
        anchored read, which is what keeps *"…, and the plan allows a maximum of three
        tranches"* from matching.
        """
        assert check_pair("The licence is 20 seats.",
                          "25 people need access at most.",
                          constraints=[CAPACITY]) is None
        assert check_pair("The licence is 20 seats.",
                          "25 people need access or so.",
                          constraints=[CAPACITY]) is None
        assert check_pair("The licence is 20 seats.",
                          "25 people need access at most for the new office.",
                          constraints=[CAPACITY]) is None
        # …and an UNCAPPED demand still fires: the fix must not silence the class.
        assert check_pair("The licence is 20 seats.",
                          "We need 25 people to have access.",
                          constraints=[CAPACITY]) is not None

    def test_a_semicolon_and_a_lowercase_sentence_still_break_the_clause(self) -> None:
        """P2 (merge regression) — the narrower terminator silenced real conflicts.

        Six spellings that fired before the merge went silent after it, because the
        boundary test required whitespace plus an Upper-case/digit: a `;` with a lowercase
        continuation, a `;` with no space, a `:` with a lowercase continuation, and a
        quoted or parenthesised next sentence. A `;`/`:` joins CLAUSES and always breaks;
        a `.` needs the whitespace + sentence-opener, which is what keeps a decimal
        (`40.5 %`), an abbreviation (`e.g.`) and an ellipsis inside the clause.
        """
        for spelling in (
            "The travel budget is not approved; marketing takes 60% of the budget.",
            "The travel budget is not approved;Marketing takes 60% of the budget.",
            "The travel budget is not approved: marketing takes 60% of the budget.",
            'The travel budget is not approved. "Marketing takes 60% of the budget."',
            "The travel budget is not approved. (Marketing takes 60% of the budget.)",
            # ⛔ a sentence ENDING in a two-letter token still splits (the three-letter
            # rule is about the token BEFORE the terminator, not the sentence's last word)
            "The budget is not set, so it goes. Marketing takes 60% of the budget.",
        ):
            assert check_pair(spelling, self.OTHER) is not None, spelling
        # ⛔ …while these must stay INSIDE one clause (a decimal, an abbreviation, an
        # ellipsis): the negation governs, so the share is not asserted.
        for spelling in ("Marketing is not allocated 40.5% and 60% of the budget.",
                         "Marketing does not, i.e. never, take 60% of the budget.",
                         "Marketing does not ... take 60% of the budget.",
                         # an ABBREVIATION is not a boundary: `U.S.` keeps its clause
                         "Marketing is not, per the U.S. Treasury, allocated 60% of "
                         "the budget."):
            assert check_pair(spelling, self.OTHER) is None, spelling


class TestANegationReachesOnlyItsOwnClause:
    """Cycle-6 P0: the window crossed sentence and clause boundaries.

    The six-word filler admitted `.` / `;` / `,`, so a negation that governs nothing
    near the share silenced a genuine conflict — measured as a regression against the
    parent head: *"The travel budget is not approved. Marketing takes 60 % of the
    budget."* beside *"Sales takes 70 %"* went from `130 %` to SILENCE, on the share
    AND capacity surfaces. The window is now the LAST clause segment, a coordination
    between the negation and the number means it governs the FIRST predicate, and the
    sentence adverbs that negate nothing are excluded.
    """

    OTHER = "Sales takes 70% of the budget."
    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})

    def test_a_previous_sentence_does_not_suppress_the_share(self) -> None:
        for text in ("The travel budget is not approved. Marketing takes 60% of the "
                     "budget.",
                     "We cannot say for sure. Marketing takes 60% of the budget.",
                     "Not surprisingly, marketing takes 60% of the budget."):
            assert check_pair(text, self.OTHER) is not None, text

    def test_a_coordinated_predicate_is_not_the_negated_one(self) -> None:
        assert check_pair("Marketing did not forecast this, and takes 60% of the "
                          "budget.", self.OTHER) is not None

    def test_the_capacity_surface_too(self) -> None:
        assert check_pair("The licence permits 20 seats.",
                          "The roster is not final. Twenty-five people need access.",
                          constraints=[self.CAP]) is not None

    def test_a_shared_auxiliary_is_not_a_second_predicate(self) -> None:
        """#14978 review (P1) — a coordinated AUXILIARY released the negation.

        `_COORDINATION` treated any `and`/`but`/`however` in the window as a second
        predicate, so one predicate coordinated with itself was read as ASSERTED and the
        share was summed: *"Marketing does not, however, take 60 % of the budget."* beside
        *"Sales takes 70 %"* wrote `60% + 70% = 130% of one budget` — a fabricated
        contradiction, reachable through `question_scope` -> `triage_pairs` ->
        `writes_nand`, on the commonest spelling of a concessive adverb. `however` is no
        longer a connective at all, and the other three must introduce a NEW predicate: a
        connective followed by an auxiliary shares the negation's verb.
        """
        for text in ("Marketing does not, however, take 60% of the budget.",
                     "Marketing does not and will not take 60% of the budget.",
                     "Marketing will not and cannot take 60% of the budget.",
                     "Marketing is not, and has never been, allocated 60% of the budget.",
                     "We do not, but should, allocate 60% of the budget."):
            assert check_pair(text, self.OTHER) is None, text
        # …and a connective that DOES introduce a new predicate still releases it, on the
        # same auxiliary vocabulary — the lookahead must not swallow the whole class.
        assert check_pair("Marketing did not forecast this, and the plan takes 60% of the "
                          "budget.", self.OTHER) is not None
        assert check_pair("Marketing was not measured, although it takes 60% of the "
                          "budget.", self.OTHER) is not None

    def test_an_ellipsis_or_an_abbreviation_does_not_end_the_clause(self) -> None:
        """#14978 review (P2) — every period was a clause boundary.

        `_CLAUSE_BREAK` was `[.;:!?]`, so an ELLIPSIS and the abbreviation `i.e.` truncated
        the window and took the `not` with it: *"Marketing does not ... take 60 % of the
        budget."* and *"Marketing does not, i.e. never, take 60 % of the budget."* each
        minted `60 + 70 = 130 %` while the same sentences without the punctuation
        abstained. A boundary is now punctuation + whitespace + a sentence-opener (or the
        end of the window), which is why the test also covers the shape where the number
        IS what follows the boundary.
        """
        for text in ("Marketing does not ... take 60% of the budget.",
                     "Marketing does not, i.e. never, take 60% of the budget.",
                     "Marketing does not. 60% of the budget is not allocated to it."):
            assert check_pair(text, self.OTHER) is None, text
        # The boundary that MUST still split: a previous sentence cannot govern this share.
        assert check_pair("The roster is not final. Twenty-five people need access.",
                          "The licence permits 20 seats.",
                          constraints=[self.CAP]) is not None
        assert check_pair("The travel budget is not approved. Marketing takes 60% of the "
                          "budget.", self.OTHER) is not None

    def test_never_and_neither_are_negations_too(self) -> None:
        """#14978 review (P2) — the vocabulary was `not`/`n't`/`cannot` only.

        *"Marketing NEVER takes 60 % of the budget."* and *"Neither marketing nor sales
        takes 60 % of the budget."* are one fact stated as absent, in ordinary business
        English, and each minted `130 %` beside a 70 % share. `never less than` is a FLOOR
        and still fires, exactly as `not fewer than` does.
        """
        for text in ("Marketing never takes 60% of the budget.",
                     "Neither marketing nor sales takes 60% of the budget.",
                     "Marketing never takes, in any quarter, 60% of the budget."):
            assert check_pair(text, self.OTHER) is None, text
        # A floor is not a negation — the answer must FIRE, which is why `never` was added
        # to the `_LOWER_BOUND` pre-check beside `no`/`not`. ⚠️ `never LESS than` is a bound
        # phrase `_BOUND_BEFORE_SHARE` refuses on its own (measured silent on the parent head
        # too, so it is NOT this guard's shape), so the pinned floor spellings are the ones
        # the module documents.
        assert check_pair("Marketing takes not fewer than 60% of the budget.",
                          self.OTHER) is not None
        assert check_pair("Marketing takes no fewer than 60% of the budget.",
                          self.OTHER) is not None

    def test_a_padded_range_is_still_a_range(self) -> None:
        """#14978 review (P2) — the bounded look-behind re-opened round 19's P1.

        Sizing the window against the LONGEST SPELLING spent its budget on the whitespace
        between the words: 76 spaces (or tabs, or newlines — a column-padded table dump, a
        wrapped captured span) between *"between 10 people"* and *"and 25 people"* pushed
        the range's head out of a 96-character window and BOTH ends were summed —
        `35 person of demand against a capacity of 20 seat`, the fabricated capacity NAND
        round 19 exists to prevent. The window now collapses whitespace before matching, so
        padding does not spend it. ⚠️ Beyond `_RANGE_LOOKBEHIND_RAW` (1024) characters of
        pure whitespace the leg abstains from proving the range, which is the declared limit
        this test stops short of.
        """
        for pad in (1, 40, 76, 300, 900):
            demand = ("We need between 10 people" + " " * pad
                      + "and 25 people to have access.")
            assert check_pair("The licence permits 20 seats.", demand,
                              constraints=[self.CAP]) is None, (pad, demand[-40:])
            assert len(extract_quantities(demand)) == 1, (pad, "the range end must be "
                                                           "refused, not summed")
        for sep in ("\t", "\n"):
            demand = ("We need between 10 people" + sep * 76
                      + "and 25 people to have access.")
            assert check_pair("The licence permits 20 seats.", demand,
                              constraints=[self.CAP]) is None, repr(sep)
        # A padded MODIFIER keeps its window too, on the same rule.
        padded = ("Marketing takes 60% of the budget" + " " * 200 + ", at most.")
        assert check_pair(padded, self.OTHER) is None, "a padded cap must still refuse"

    def test_a_negation_in_THIS_clause_still_suppresses(self) -> None:
        for text in ("Marketing is not allocated 60% of the budget.",
                     "Marketing is not, under the current plan, allocated 60% of the "
                     "budget."):
            assert check_pair(text, self.OTHER) is None, text


class TestBothApostrophesAreRead:
    """Cycle-6 P1: only the ASCII apostrophe matched, so the typographic one summed."""

    def test_the_typographic_apostrophe_is_a_contraction_too(self) -> None:
        for text in ("Marketing isn\u2019t allocated 60% of the budget.",
                     "Marketing doesn\u2019t take 60% of the budget.",
                     "Marketing won\u2019t spend 60% of the budget."):
            assert check_pair(text, "Sales takes 70% of the budget.") is None, text


class TestTheRestatementGuardReadsTheAssertedSet:
    """Cycle-6 P2: `_same_pool_total`'s switch to the asserted list was unpinned.

    ⛔ Reverting it to `extract_quantities` changed no arm, no eval case and no gate.
    This pair is the measured difference: the negated `45 %` is not a draw, so the
    first side asserts ONE 60 % and the pair is a restatement, not `60 + 60 = 120 %`.
    """

    def test_a_negated_restatement_is_not_summed(self) -> None:
        assert check_pair("Marketing takes 60% of the budget, and does not take 45% of "
                          "the budget.",
                          "Marketing takes 60% of the budget.") is None


class TestTheAuditHasAClassForTheCorrectAnswer:
    """T-AUDIT-1 — the bar could not reward a correct constraint-derived NAND, because
    the taxonomy had no class for it: a budget that cannot be spent twice is neither a
    stated alternative nor a pair of options, so the RIGHT answer scored `spurious`."""

    @staticmethod
    def _classifier():
        import importlib.util
        from pathlib import Path

        path = (Path(__file__).resolve().parent.parent
                / "docs/evidence/14911-nand-audit/classify_nand.py")
        spec = importlib.util.spec_from_file_location("classify_nand_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_a_constraint_derived_nand_is_class_d_and_names_its_constraint(self) -> None:
        got = self._classifier().classify({
            "tier": "T-nand", "a": "Fund A takes 60% of the budget.",
            "b": "Fund B takes 70% of the budget.",
            "constraint": {"constraint": "implicit:share_of_one_whole",
                           "kind": "sumBound",
                           "expression": "60% + 70% = 130% of one budget"},
        })
        assert got["class"] == "d", got
        assert got["constraint"] == "implicit:share_of_one_whole"
        assert "130%" in got["why"], got["why"]

    def test_a_constraint_record_with_no_id_is_unclassified_not_class_d(self) -> None:
        """The class is defined as *must record WHICH constraint*. An unnamed one is an
        assertion, and scoring it as valid is how a bar rewards a claim it cannot
        check."""
        got = self._classifier().classify({
            "tier": "T-nand", "a": "x", "b": "y",
            "constraint": {"kind": "sumBound"},
        })
        assert got["class"] == "unclassified", got
        assert got["subtype"] == "constraint-unnamed"

    def test_a_row_with_no_constraint_record_is_classified_by_the_matrix(self) -> None:
        got = self._classifier().classify({"tier": "T-nand", "a": "x", "b": "y"})
        assert got["class"] != "d", got

    def test_the_aggregate_CREDITS_class_d_and_reconciles(self) -> None:
        """⛔ Adding the class without adding it to the accounting is this change's own
        failure reproduced one level up: the row was counted in `total` and in NO class
        column, so precision still read 0.0 for the only row — a CORRECT answer."""
        module = self._classifier()
        rows = [{"class": "d"}, {"class": "c"}, {"class": "a"}, {"class": "unclassified"}]
        got = module.tally_of(rows, lambda row: True)
        assert got["d"] == 1 and got["correct"] == 2, got
        assert got["precision"] == 0.5, got
        # and the aggregate RECONCILES with its own class columns
        assert (got["a"] + got["b"] + got["c"] + got["d"]
                + got["unclassified"]) == got["total"]


class TestACoordinatedNegationStillGoverns:
    """Cycle-7 P0: a coordination was read as transferring the predicate.

    `_quantity_is_asserted` returned "asserted" whenever `and`/`but` sat between the
    negation and the number, so a second, coordinated NEGATION stopped governing its
    own clause: *"Marketing does not, and will not, take 60 % of the budget."* was
    asserted and wrote a NAND. The clause that reaches the number decides.
    """

    OTHER = "Sales takes 50% of the budget."
    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})

    def test_the_coordinated_clauses_own_negation_suppresses(self) -> None:
        assert check_pair("Marketing does not, and will not, take 60% of the budget.",
                          self.OTHER) is None
        assert check_pair("Marketing is not, and has never been, allocated 60% of the "
                          "budget.", self.OTHER) is None
        assert check_pair("The licence permits 20 seats.",
                          "The roster does not, and will not, include 25 people.",
                          constraints=[self.CAP]) is None

    def test_a_coordination_that_states_the_number_still_fires(self) -> None:
        """The direction the previous commit's guard was added for."""
        assert check_pair("Marketing did not forecast this, and takes 60% of the "
                          "budget.", self.OTHER) is not None


class TestAPeriodIsNotAlwaysAClauseBreak:
    """Cycle-7 P0: a decimal or an abbreviation was split as a sentence boundary.

    Splitting on every `.` discarded the negation and resurrected the share as
    asserted: *"Marketing is not allocated 40.5 % and 60 % of the budget."*,
    *"Marketing isn't, e.g., allocated 60 % …"* and *"… isn't in the U.S. allocated
    60 % …"* each wrote a NAND. A terminator breaks the clause only when whitespace and
    a NEW sentence follow it.
    """

    OTHER = "Sales takes 50% of the budget."

    def test_decimals_and_abbreviations_are_inside_the_clause(self) -> None:
        for text in ("Marketing is not allocated 40.5 % and 60 % of the budget.",
                     "Marketing isn't, e.g., allocated 60% of the budget.",
                     "Marketing isn't in the U.S. allocated 60% of the budget."):
            assert check_pair(text, self.OTHER) is None, text

    def test_a_real_sentence_boundary_still_breaks_the_clause(self) -> None:
        assert check_pair("The travel budget is not approved. Marketing takes 60% of "
                          "the budget.", self.OTHER) is not None


class TestTheSpanAndTheDeclaredBound:
    """Round 21's findings, each measured on the pre-fix tree where it went green."""

    def _spec(self, bound: int, *, comparator: str = "<=") -> ConstraintSpec:
        return ConstraintSpec(id="cap", kind="sumBound", on="team:budget",
                              bound=bound, unit="pct", comparator=comparator)

    def test_the_second_year_of_a_span_is_not_a_period_of_its_own(self) -> None:
        """The P2: `2025-2026` neutralised only `group(1)`, so the span still yielded a
        BARE `2026` beside its own marker.

        `_period_ok`'s year-set loop then intersected `{2026, span:2025-2026}` with a
        plain `{2026}` and answered "same period", and *"60% of the budget in 2026"* was
        summed with *"70% of the budget in 2025-2026"* — `130% of one budget` from two
        statements that are simultaneously true (a two-year total and one year of it
        have different denominators). The reverse direction was already covered, which
        is why the round-20 pin could not see it.
        """
        assert period_tokens("Sales takes 70% of the budget in 2025-2026") == frozenset(
            {"span:2025-2026"})
        assert check_pair("Marketing takes 60% of the budget in 2026",
                          "Sales takes 70% of the budget in 2025-2026") is None

    def test_a_declared_bound_prices_the_restatement_test(self) -> None:
        """The P3: `_is_restatement` was called with the DEFAULT ceiling of 100 even
        when the pack declared a bound of 50.

        The longer side names a SECOND claimant in words (*"Fund B does too"*) and states
        one number, so the guard's containment question can only be answered by asking
        whether that sentence is itself impossible. Priced at the implicit 100 it was
        "possible" (60 <= 100) and the declared conflict was silenced; priced at the
        declaration's own 50 it is not, and `60 + 60` against a 50 ceiling fires.
        """
        a = "Fund A takes 60% of the budget."
        b = "Fund A takes 60% of the budget. Fund B does too."
        # pre-fix this was None: the guard and the bound disagreed about "impossible"
        verdict = check_pair(a, b, constraints=[self._spec(50)],
                             subjects=["team:budget"])
        assert verdict is not None, (
            "a declared bound of 50 must price the restatement test — a compound "
            "sentence naming a second claimant is not a restatement")
        assert verdict.bound == 50 and "120" in verdict.expression

    def test_one_fact_repeated_is_a_restatement_whatever_its_value(self) -> None:
        """The other half of the same finding, and the reason the ceiling alone was not
        the fix: at a declared bound of 50 a single 60% share is "impossible" ON ITS
        OWN, so two token-identical statements of it would compare as a second claimant
        and mint `60 + 60` between one fact and itself. Token equality means there is no
        second claimant at all.

        ⛔ The pair is deliberately NOT `a == b`: `check_pair` refuses an identical pair
        upstream, so an exactly-duplicated string would pass this arm while the near
        duplicate — the one duplicate ingestion actually produces (a trailing full stop,
        a quoted span) — went on to mint a node NAND-ed against its own content.
        """
        a = "Fund A takes 60% of the budget."
        for near in ("Fund A takes 60% of the budget",
                     "Fund A takes 60% of the budget. ",
                     '"Fund A takes 60% of the budget."'):
            assert check_pair(a, near, constraints=[self._spec(50)],
                              subjects=["team:budget"]) is None, near

    def test_the_declared_comparator_prices_the_restatement_test_too(self) -> None:
        """A strict `<` bound is impossible AT the bound, not above it — so the guard
        must read the comparator as well as the ceiling, or the two legs disagree again
        one value lower.

        At `<= 60` a single 60% share is possible, so the guard reads the compound as a
        restatement (round 3's containment limit, unchanged and stated in the docstring).
        At `< 60` the SAME single share is already impossible, so the pair is the real
        100% against a limit of 60 and must fire. Same ceiling, different comparator —
        the mutation a `<=`-only test cannot see.
        """
        a = "Fund A takes 60% of the budget."
        b = "Fund A takes 60% of the budget. Fund B does too."
        assert check_pair(a, b, constraints=[self._spec(60, comparator="<=")],
                          subjects=["team:budget"]) is None
        strict = check_pair(a, b, constraints=[self._spec(60, comparator="<")],
                            subjects=["team:budget"])
        assert strict is not None, (
            "`< 60` makes a single 60% share impossible, so the longer side is not a "
            "restatement — the guard must read the comparator, not only the ceiling")
        assert str(strict.bound) == "60" and "<" in strict.expression


class TestTheIntensifiedCapIsOneConstruction:
    """#14978 round-35 review — the intensified cap was ONE construction with TWO sources.

    `at the very <head>` had a hand-written fronted list (`most|maximum`) and a hand-written
    postfix list (`most|outside`), so the two positions disagreed member by member and four
    of them minted a NAND on a pair that is satisfiable by construction. MEASURED at
    `4570f6112d8c`:

        "Marketing takes 60% of the budget at the very maximum." + "Sales takes 70% …"
          -> "60% + 70% = 130% of one budget — more than there is"
        "At the very maximum, marketing takes 60% of the budget." + the same
          -> None

    Two caps are COMPATIBLE (60 at most and 70 at most can both hold at 70), so that is a
    fabricated contradiction and it moves EP. `top end`, `upper end`, `high end` and
    `ceiling` minted in BOTH positions.

    The pin is DERIVED over the table the code derives from, so a head added later is
    graded in both positions automatically — the property under test is the SYMMETRY, not a
    list of the spellings measured today.
    """

    POSTFIX = "Marketing takes 60% of the budget at the very {head}."
    FRONTED = "At the very {head}, marketing takes 60% of the budget."
    OTHER = "Sales takes 70% of the budget."

    @staticmethod
    def _spelled(pattern: str) -> str:
        """The pattern's own text as a sentence would spell it (`top\\s+end` -> `top end`)."""
        return pattern.replace(r"\s+", " ").replace(r"\.", ".").replace("?", "")

    def test_the_table_has_more_than_one_head(self) -> None:
        # NON-VACUITY: a table that emptied would make the sweep below decoration.
        assert len(_VERY_CAP_HEADS) > 1

    @pytest.mark.parametrize("head", _VERY_CAP_HEADS)
    def test_every_cap_head_abstains_in_BOTH_positions(self, head: str) -> None:
        """A cap is not an exact draw, in either position — and the two must agree."""
        spelled = self._spelled(head)
        postfix = check_pair(self.POSTFIX.format(head=spelled), self.OTHER)
        assert postfix is None, (
            f"`{spelled}` in POSTFIX position was summed as an exact draw: "
            f"{postfix.expression} — two caps are compatible, so this is a fabricated "
            "contradiction that moves EP")
        fronted = check_pair(self.FRONTED.format(head=spelled), self.OTHER)
        assert fronted is None, (
            f"`{spelled}` in FRONTED position was summed as an exact draw: "
            f"{fronted.expression} — and the postfix arm above passed, so the two positions "
            "DISAGREE, which is the defect this class exists for")

    def test_a_floored_at_the_very_is_still_a_floor(self) -> None:
        """The one continuation that must NOT become a cap: `at the very least`.

        A floor's total is `>= 130 %`, which IS impossible — so this pair must still fire.
        Making the truncated `at the very` a cap unconditionally would silence it.
        """
        verdict = check_pair("Marketing takes 60% of the budget at the very least.",
                             self.OTHER)
        assert verdict is not None, (
            "`at the very least` is a FLOOR (>= 60 + 70 = >= 130 %), so the pair is "
            "certainly impossible and must fire; a cap-only reading silences it")

    def test_a_non_bound_continuation_leaves_the_quantity_alone(self) -> None:
        """`at the very outset of the year` bounds a PERIOD, not this number."""
        verdict = check_pair(
            "Marketing takes 60% of the budget at the very outset of the year.", self.OTHER)
        assert verdict is not None, (
            "`at the very outset` is not a bound on the share at all, so the 60 % is a draw "
            "and the pair is impossible — treating every continuation as a cap is what "
            "dropped a certain 130 % in round 20")

    def test_a_truncated_at_the_very_is_not_summed(self) -> None:
        """The sentence-end arm the code's comment claims — it was unreachable.

        `tail.strip()` retains the terminating `.`, so `not tail.strip()` never held and the
        truncated form fell through to the cap-head test as `"."`, failed it, and minted.
        """
        assert check_pair("Marketing takes 60% of the budget at the very.",
                          self.OTHER) is None

    def test_an_exact_pair_over_one_whole_still_mints(self) -> None:
        """The sweep above must not have bought symmetry by silencing the real rule."""
        for a, b in (("Marketing takes 60% of the budget.", "Sales takes 70% of the budget."),
                     ("Marketing takes 55% of the budget.", "Sales takes 60% of the budget.")):
            assert check_pair(a, b) is not None, f"{a!r} + {b!r} IS impossible and must fire"


class TestACapacityNounDecidesFromEitherSide:
    """#14978 round-35 review, P2 — the trailing-noun arm was DEAD code.

    `_quantity_is_capacity` tested the noun that FOLLOWS the number with
    `_CAPACITY_NOUN.match(after[:64])`, and `after` always begins with a separator, where a
    pattern starting `\\b` cannot match: `_CAPACITY_NOUN.match(" seats maximum")` -> False
    (measured). So the role depended on which side of the number the noun sat, and a real
    `25 > 20` conflict was lost to word order:

        "The ceiling on the Acme licence is 20 seats."   + "25 people need access" -> MINT
        "20 seats is the ceiling on the Acme licence."   + the same               -> abstain

    The arm is now anchored on the COPULA that makes *"20 seats IS the ceiling"* the same
    statement as its fronted twin — `is|are|was|were`, an optional determiner, up to two
    modifiers that are NOT subordinators, then the noun — and it is derived from the same
    tuple as `_CAPACITY_NOUN`, so one vocabulary decides both sides. Two earlier cuts of this
    anchor are recorded below rather than left to be rediscovered: one was dead code, the next
    one fabricated across a clause, and the third (this one) traded that for five silent
    losses until the modifier window came back with a subordinator guard. The member sweep is
    DERIVED, so a noun added later is graded in both positions automatically.
    """

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})
    DEMAND = "Twenty-five people need access to the tool."

    @staticmethod
    def _spelled(pattern: str) -> str:
        r"""A pattern's own text as a sentence would spell it — expanded GENERALLY, so a
        member added later needs no edit here: an optional separator class disappears, a
        required class takes its first member, `\s+` becomes a space and `\.` a period."""
        spelled = re.sub(r"\[([^\]]*)\]\?", "", pattern, flags=0)
        if spelled == pattern:
            spelled = re.sub(r"\[([^\]]*)\]", lambda m: m.group(1)[0], pattern)
        return spelled.replace(r"\s+", " ").replace(r"\.", ".").replace("?", "")

    def test_the_table_has_more_than_one_noun(self) -> None:
        assert len(_CAPACITY_NOUN_PHRASES) > 1

    @pytest.mark.parametrize("noun", _CAPACITY_NOUN_PHRASES)
    def test_the_noun_settles_the_role_in_BOTH_positions(self, noun: str) -> None:
        """25 > 20 is a real conflict, whichever side of the number the noun sits on."""
        spelled = self._spelled(noun)
        fronted = f"The {spelled} on the Acme licence is 20 seats."
        trailing = f"20 seats is the {spelled} on the Acme licence."
        for sentence in (fronted, trailing):
            assert check_pair(sentence, self.DEMAND, constraints=[self.CAP]) is not None, (
                f"{sentence!r} states a ceiling of 20 seats against a demand of 25, so the "
                "conflict is real and must fire — an abstention here is the recall loss the "
                "round-35 P2 records")

    def test_an_ARCHITECTURAL_floor_is_not_a_lower_bound(self) -> None:
        """`floor` is a BUILDING STOREY in this domain — the recall mirror of the floor table.

        Measured at the head that matched the bare noun: three storey spellings abstained and
        a real `25 > 20` was silently lost, while the same words fired on its parent. Only the
        POSSESSIVE/QUALIFIED forms name a bound ("the quota's floor"), so only those are read.
        """
        for sentence in ("The vendor licence for the fourth floor allows 20 seats.",
                         "The licence on the second floor permits 20 seats.",
                         "The licence for the ground floor allows 20 seats."):
            assert check_pair(sentence, self.DEMAND, constraints=[self.CAP]) is not None, (
                f"{sentence!r} states a ceiling of 20 seats — `floor` here is a storey, not a "
                "lower bound, and demoting it loses a real conflict")

    def test_a_MODIFIER_between_determiner_and_noun_still_fires(self) -> None:
        """The recall side of the same bridge: an adjective is not a clause boundary.

        Requiring the noun immediately after the determiner traded the fabrication below for
        five measured SILENT losses of a real `25 > 20` — the head noun is in the table in
        every one of these, and only the adjective blocked it.
        """
        for sentence in ("20 seats is the hard quota on the Acme licence.",
                         "20 seats is the annual ceiling on the Acme licence.",
                         "20 seats is the agreed headcount.",
                         "20 seats is the current seat count.",
                         "20 seats is a firm quota for the team."):
            assert check_pair(sentence, self.DEMAND, constraints=[self.CAP]) is not None, (
                f"{sentence!r} states a ceiling of 20 seats against a demand of 25 — a "
                "modifier is not a clause boundary, so this must fire")

    def test_a_stated_FLOOR_is_never_the_ceiling(self) -> None:
        """`quota's floor` asserts `>= 12`, so a demand of 15 is satisfiable against it.

        Measured at the head that lacked the noun: `"Twelve seats is the quota's floor."`
        wrote `15 person of demand against a capacity of 12 seat` on a `15 <= 20` declared
        licence, and so did the fronted twin — the fabrication was reachable from BOTH
        positions, because the lower-bound table named the phrase `at least` and not the
        noun `floor` the same sentence uses.
        """
        for sentence in ("Twelve seats is the quota's floor.",
                         "The quota's floor is 12 seats.",
                         "Twelve seats is the licence's floor.",
                         "Twelve seats is the lower bound."):
            assert check_pair(sentence, "Fifteen people need access to the tool.",
                              constraints=[self.CAP]) is None, (
                f"{sentence!r} states a FLOOR (`>= 12`), which a demand of 15 satisfies — "
                "reading it as the pool's ceiling is a fabricated contradiction")

    def test_a_noun_in_a_LATER_clause_never_lends_the_ceiling_role(self) -> None:
        """The bridge is a COPULA, not "a few words" — the over-detection mirror.

        The anchor's first cut admitted a comma and up to three arbitrary words, and that
        FABRICATED: measured on it, FIVE of the shapes below wrote
        `15 person of demand against a capacity of 12 seat` on a `15 <= 20` state. ⛔ NOT all
        six, and the earlier cut of THIS docstring said "each sentence below", which is the
        same false-measurement class the commit it documents was correcting — the sixth
        (*"8 seats, reserved per the ceiling policy."*) abstained on that anchor. The
        `while the` shape has NO comma: the filler counted words rather than structure, so a
        subordinator alone crossed the clause. A noun that governs a later clause must never
        lend THIS number the ceiling role, so the bridge needs both a copula AND a
        subordinator guard.

        ⛔ This pin replaces one that PASSED FOR THE WRONG REASON: it used
        *"8 seats have been reserved per the ceiling policy"*, where `have been reserved`
        consumed the whole three-word budget, so the abstention proved a word count rather
        than the clause boundary the comment claimed. Its shapes are the measured ones.
        """
        for sentence in ("Twelve seats, depending on the quota.",
                         "Twelve seats, however the ceiling applies.",
                         "Twelve seats, and the ceiling applies.",
                         "Twelve seats free against the ceiling.",
                         "Twelve seats while the ceiling applies.",
                         "8 seats, reserved per the ceiling policy.",
                         # ⛔ and the SUBORDINATOR family, which is what widening the
                         # modifier window revived: `while the` is exactly two tokens.
                         "Twelve seats and the quota applies.",
                         "Twelve seats although the ceiling allows.",
                         "Twelve seats as the quota allows.",
                         # ⛔ THE TEN THE DENYLIST MISSED, and a NEWLINE that needs no word
                         # at all (#14978 round-38 review, P1-1/P1-2). Each minted `15 > 12`
                         # on a `15 <= 20` state while the guard claimed the class was closed;
                         # a line break is a clause boundary and carries no token to deny.
                         "Twelve seats\nthe quota allows more.",
                         "Twelve seats\n\nThe quota allows more.",
                         "Twelve seats whilst the ceiling allows.",
                         "Twelve seats given the ceiling allows.",
                         "Twelve seats so the ceiling allows.",
                         "Twelve seats yet the ceiling allows.",
                         "Twelve seats once the ceiling allows.",
                         "Twelve seats whereby the ceiling allows.",
                         "Twelve seats whereupon the ceiling allows.",
                         "Twelve seats provided the ceiling allows.",
                         "Twelve seats supposing the ceiling allows.",
                         # ⛔ …and a sentence that DENIES the role (#14978 round-38, P1-3):
                         # `is not` was read as `is` plus a two-word modifier window, so the
                         # strongest possible statement of "this is NOT the ceiling" minted.
                         "Twelve seats is not the quota.",
                         "Twelve seats is not the ceiling.",
                         "Twelve seats is not the cap.",
                         # ⛔ …and the denial ONE MODIFIER to the right (round-39 review,
                         # P1): the negation was tested only immediately after the copula, so
                         # a single modifier carried it past the guard and minted `15 > 12`.
                         "Twelve seats is definitely no ceiling.",
                         "Twelve seats is simply no quota.",
                         "Twelve seats is hard no ceiling.",
                         # ⛔ …and a line break on the COPLA→clause junction (round-39, P3):
                         # `[ \t]` is required on BOTH sides of the copula, because a break is
                         # a clause boundary at every junction the bridge crosses.
                         "Twelve seats is\nthe quota allows more.",
                         "Twelve seats is\n\nthe quota allows more.",
                         "Twelve seats is\r\nthe quota allows more."):
            assert check_pair(sentence, "Fifteen people need access to the tool.",
                              constraints=[self.CAP]) is None, (
                f"{sentence!r} is satisfiable against a declared 20-seat licence — the noun "
                "governs a later clause, so it must not make 12 the pool's ceiling")


class TestAnAllocationIsNeverTheCeilingAndADeniedDemandIsNeverADemand:
    """Two fabricated-NAND classes the shipped path wrote, closed on BOTH sides of the figure.

    ⛔ BOTH ARE THE SAME DEFECT FAMILY the module has already closed three times one arm
    over — a role read on ONE side of the number only:

    * rounds 36/37 gave the capacity role a veto for an ALLOCATION written *"…are allocated
      8 seats"*, reading only the text BEFORE the figure. The mirror word order
      *"8 seats have been reserved"* was not vetoed, so an amount RESERVED was promoted to
      the pool's CEILING and the pack's declared `bound` of 20 was silently discarded.
    * rounds 4–7 gave the SHARE role a negation test. The DEMAND role never got one, so a
      pair whose second statement asserts that NO demand exists was summed as demand.

    Measured through the shipped path (`nand_candidates` -> `triage_pairs` -> `writes_nand`)
    with the pack template's own rule (`capacity` on `dev:licence`, `bound` 20 `seat`,
    `capacityByUnit {seat: person}`), on the pre-fix head: all five rows below wrote a NAND,
    every one on a satisfiable pair (`8 + 12 = 20 <= 20`, and `25 <= 20` never asserted).
    ⛔ Every assertion here names the mutant that reddens it: reverting
    `_PASSIVE_GRANT_AFTER`, the `grant is None and _quantity_is_allocation(...)` refusal, or
    `_demand_is_asserted` puts the corresponding row back on the writing list.
    """

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})

    def _nands(self, a: str, b: str) -> list[dict]:
        """The NAND rows the shipped path emits for this pair, with `on` reachable.

        The entity is spelled `acme licence` so `_on_matches` resolves the declaration's
        `dev:licence` — without it the `on` gate refuses the pair for a reason that has
        nothing to do with the defect under test, and every row would pass vacuously.
        """
        import tortoise.connection_dispatch as dispatch
        import tortoise.declared_constraints as dc

        original = dc.declared_constraints
        try:
            dc.declared_constraints = lambda *_a, **_k: [self.CAP]
            entities = (("acme licence",), ("acme licence",))
            result = dispatch.dispatch_connections(_batch(a, b, entities=entities))
        finally:
            dc.declared_constraints = original
        return [op for op in result.get("operators", []) if op.get("op_type") == "NAND"]

    def test_a_reservation_after_the_figure_is_an_allocation_not_the_ceiling(self) -> None:
        """⛔ MUTANT: delete `_PASSIVE_GRANT_AFTER`'s guard in `_quantity_is_capacity`.

        Eight seats RESERVED out of a twenty-seat licence, plus twelve people who need
        access, is exactly the bound — `8 + 12 = 20 <= 20` — so no NAND may exist.
        """
        for sentence in ("The Acme licence has 8 seats reserved.",
                         "For the vendor licence, 8 seats have been reserved.",
                         "The Acme licence has 8 seats allocated.",
                         "The Acme licence has 8 seats assigned."):
            assert self._nands(sentence,
                               "Twelve people need access to the Acme licence.") == [], (
                f"{sentence!r} states an ALLOCATION of 8 of the licence's 20 seats; reading "
                "it as the ceiling turns a satisfiable pair into `12 > 8`")

    def test_an_active_grant_verb_is_not_the_ceiling_either(self) -> None:
        """⛔ MUTANT: delete the `grant is None and _quantity_is_allocation(...)` refusal.

        `allocation=True capacity=True` for ONE figure is the module contradicting its own
        docstring, and 8 was summed as the ceiling of a licence that had merely granted 8.
        """
        assert self._nands("The Acme licence allocates 8 seats.",
                           "Twelve people need access to the Acme licence.") == [], (
            "the same figure cannot be both an allocation and the pool's ceiling")

    def test_a_denied_demand_is_not_a_demand(self) -> None:
        """⛔ MUTANT: drop `_demand_is_asserted`'s filter from `dem_a`/`dem_b`.

        The PREFIX spelling was already silent (`_quantity_is_asserted`, shared with the
        share role); this arm covers the PREDICATE that follows the figure, which is the
        mirror the round-41 capacity fix had to close and the demand side never got.
        """
        for sentence in ("Twenty-five people are not required for the Acme licence.",
                         "Twenty-five people are no longer needed for the Acme licence.",
                         "Twenty-five people are never required for the Acme licence.",
                         "Twenty-five people are not needed for the Acme licence."):
            assert self._nands("The Acme licence permits 20 seats.", sentence) == [], (
                f"{sentence!r} asserts that NO demand exists; counting it as demand writes "
                "`25 > 20` on a pair where 25 people need nothing")

    def test_the_two_true_positives_still_fire(self) -> None:
        """The controls, because a filter that closes a fabrication by abstaining on
        everything is not a fix — this is the arm that reds if either guard overreaches."""
        assert self._nands("The Acme licence permits 20 seats.",
                          "Twenty-five people are required for the Acme licence."), (
            "25 people against a 20-seat licence IS the conflict this leg exists to find")
        assert self._nands("The licence capacity is 20 seats.",
                          "Twenty-five people need access to the Acme licence."), (
            "25 people against a 20-seat licence is the conflict this leg exists to find, "
            "and it is the arm that reds if `_PASSIVE_GRANT_AFTER` over-demotes a genuine "
            "ceiling")


class TestTheArithmeticLegCannotBeDisarmedByItsOwnFormatting:
    """`_fmt` and the digit-run bounds: two ways UNTRUSTED capture text escaped the leg.

    ⛔ Both are the "a cost bound must not decide the answer" class the module keeps
    re-learning — except here the bound decided whether the leg RAN at all.
    """

    def test_fmt_never_raises_on_a_magnitude_the_double_cannot_hold(self) -> None:
        """⛔ MUTANT: restore `f"{float(value):g}"`.

        `OverflowError` out of `check_pair` is caught by `dispatch_connections` around the
        WHOLE NAND stage, so one long decimal in one row did not merely skip that row: it
        set `nand_verdicts = []`, leaving `held_pairs([])` empty and the extraction arm's
        model-declared NANDs UNVETTED — a formatting helper disarming a gate.
        """
        from tortoise.constraint_incompatibility import _fmt

        huge = Fraction(10 ** 400 + 1, 2)
        rendered = _fmt(huge)
        assert rendered.startswith("5" + "0" * 300), rendered[:40]
        assert rendered.endswith(".5"), rendered[-8:]
        assert _fmt(Fraction(130)) == "130"
        assert _fmt(Fraction(25, 2)) == "12.5"

    def test_a_long_digit_run_costs_linear_time_not_quadratic(self) -> None:
        """⛔ MUTANT: un-bound `_SHARE`'s and `_PERCENT_TOKEN`'s `\\d+`.

        Measured pre-fix: `_SHARE.finditer` alone took 2.35 s on 8 KB of digits (nothing can
        match without a `%` to close it, and the engine retried at every offset), and
        `extract_quantities` took 261.4 s at 50 KB. `dispatch_connections` is documented
        never to block a capture, and the greedy packer re-packs on every push.
        """
        import time

        from tortoise.constraint_incompatibility import _SHARE, extract_quantities

        started = time.monotonic()
        assert _SHARE.findall("9" * 8000 + " seats") == []
        extract_quantities("9" * 25000 + " seats")
        elapsed = time.monotonic() - started
        assert elapsed < 5.0, (
            f"two scans of a 25 KB digit run took {elapsed:.1f}s; the pre-fix shape was "
            "quadratic, so this bound is the guard against a capture-path stall")


class TestADeclarationThatCanNeverFireIsALoadError:
    """⛔ "ACCEPTED BUT NOT IMPLEMENTED IS WORSE THAN A REFUSED ONE" — the module's own rule.

    Two ways a pack could declare a rule that validated `✓ Clean` and then silently never
    fired. Both are the `bound: "abc"` class one field over, and the quieter half: a
    non-numeric bound RAISES at read time, while a dead `unit` or an unresolvable `on` just
    does nothing, forever, with no diagnostic anywhere.
    """

    #: The engine's typed vocabulary, read from the module rather than re-spelled, so a
    #: future kind of quantity does not need this fixture edited to stay honest.
    def test_a_unit_the_arithmetic_cannot_type_is_refused(self) -> None:
        """⛔ MUTANT: delete `_unit_errors` from the `sumBound` / `capacity` branches.

        Measured pre-fix, with the `conflict-041` shape (`40 % + 30 %` under a declared
        50 % ceiling): `unit: pct` FIRES, and the identical rule written `%`, `percent`
        or `PCT` loads clean and is SILENT. For a headcount cap, `person` fires and
        `people` — the spelling the template's own prose uses — is silent.
        """
        from tortoise.declared_constraints import validate_constraint_rows

        for dead in ("%", "percent", "PCT", "people", "persons", "headcount", "wibble"):
            errors = validate_constraint_rows(
                [{"id": "x", "type": "sumBound", "on": "budget", "unit": dead,
                  "bound": 50}], "tpl")
            assert errors and "not one the arithmetic can type" in errors[0], (
                f"`unit: {dead}` must be a LOAD error — as written the rule can never "
                f"fire and the pack believes it is enforced. Got {errors}")
        for live in ("pct", "seat", "person"):
            assert validate_constraint_rows(
                [{"id": "x", "type": "sumBound", "on": "budget", "unit": live,
                  "bound": 50}], "tpl") == [], f"`unit: {live}` is a canonical spelling"

    def test_a_capacity_by_unit_value_is_a_unit_too(self) -> None:
        """⛔ MUTANT: delete the `capacityByUnit` value loop.

        `_declared_verdict` builds its demand set from these VALUES, so `{seat: people}`
        is a rule that loads clean and can never match a real quantity.
        """
        from tortoise.declared_constraints import validate_constraint_rows

        errors = validate_constraint_rows(
            [{"id": "cap", "type": "capacity", "on": "dev:licence", "bound": 20,
              "unit": "seat", "capacityByUnit": {"seat": "people"}}], "tpl")
        assert errors and "not one the arithmetic can type" in errors[0], errors

    def test_an_on_naming_a_kind_this_pack_never_declares_is_refused(self) -> None:
        """⛔ MUTANT: drop the `declared_kinds is not None` arm in `validate_constraint_rows`.

        Relations in the same manifest are already resolved against the pack's kinds
        (`_validate_cross_pack_refs`); the constraint block was the one declaration surface
        validated for PRESENCE only, so `on: myapp:kindThisPackNeverDeclares` validated
        clean in every direction.
        """
        from tortoise.declared_constraints import validate_constraint_rows

        row = [{"id": "cap", "type": "capacity", "on": "mydomain:neverDeclared",
                "bound": 20, "unit": "seat", "capacityByUnit": {"seat": "person"}}]
        errors = validate_constraint_rows(row, "mydomain",
                                          declared_kinds=("somethingElse",))
        assert errors and "declares no kind" in errors[0], errors
        # …and the declared spelling of the SAME kind is accepted, so the arm is not
        # simply refusing every namespaced target.
        assert validate_constraint_rows(row, "mydomain",
                                        declared_kinds=("neverDeclared",)) == []
        # …and another pack's namespace is NOT graded here: this validator holds no
        # catalog, so guessing would be a false block.
        assert validate_constraint_rows(row, "other", declared_kinds=()) == []


class TestTheAuditPopulationIsTheSetThatWrites:
    """⛔ A CLOSED SET RE-SPELLED IN AN EVIDENCE SCRIPT NEEDS A PIN THAT REDS.

    `docs/evidence/14911-nand-audit/enumerate_nand.py` imports nothing from `tortoise` on
    purpose (it runs against a bare artifact checkout), so it carries its own copy of the
    writing verdicts. The audit's `dispatch` population is defined as "the rows
    `stats.nand_contradictions` counts", and the counter increments on a
    constraint-derived NAND too — so a copy filtered to the literal `"contradiction"`
    dropped every correct constraint NAND from the population, returned the operator it
    wrote as `graph_only` (no `constraint` record), and left `classify()` structurally
    unable to return class (d): the exact hole class (d) exists to close, surviving in the
    instrument. It also made `--check`'s reconciliation false-red by one per constraint
    verdict. This arm is the pin that stops the copy drifting back.
    """

    def test_the_audit_population_is_the_set_that_writes(self) -> None:
        import importlib.util
        from pathlib import Path

        from tortoise.connection_dispatch import NAND_WRITING_VERDICTS

        script = (Path(__file__).resolve().parent.parent
                  / "docs/evidence/14911-nand-audit/enumerate_nand.py")
        spec = importlib.util.spec_from_file_location("_enumerate_nand", script)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        assert module.NAND_WRITING_VERDICTS == NAND_WRITING_VERDICTS, (
            "the audit's written-verdict set and `connection_dispatch`'s have drifted — "
            "the audit would drop real writing decisions out of the population it calls "
            "the one the counter counts")

    def test_a_constraint_verdict_reaches_the_dispatch_population(self) -> None:
        """The behavioural half: the POPULATION, not just the constant.

        A receipt carrying one constraint verdict and one lexical contradiction must
        yield both rows; pre-fix it yielded only the lexical one, and the constraint
        operator fell through to `graph_only`.
        """
        import importlib.util
        from pathlib import Path

        script = (Path(__file__).resolve().parent.parent
                  / "docs/evidence/14911-nand-audit/enumerate_nand.py")
        spec = importlib.util.spec_from_file_location("_enumerate_nand2", script)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)

        artifact = {"receipts": [{"doc_id": "d1", "result": {"connection_dispatch": {
            "nand": [
                {"a": "A takes 60% of the budget.", "b": "B takes 70%.",
                 "verdict": "incompatible_under_constraint",
                 "constraint": {"constraint_id": "budget-cap"}},
                {"a": "X.", "b": "not X.", "verdict": "contradiction"},
                {"a": "A.", "b": "B.", "verdict": "held"},
            ]}}}]}
        got = module.dispatch_nand_rows(artifact)
        assert sorted(r["verdict"] for r in got) == [
            "contradiction", "incompatible_under_constraint"], got
        assert any(r.get("constraint") for r in got), (
            "the structured `constraint` record must travel — class (d) is defined as "
            "recording WHICH constraint, and a row without it cannot be scored as (d)")
        assert len(module.dispatch_nand_rows(artifact, verdict=None)) == 3, (
            "`verdict=None` still means EVERY decision; narrowing the writing set must "
            "not collapse the held/neutral join")


class TestTheCeilingExemptionCannotBeTheFabricationItReplaced:
    """Round 44, P1 — the round-43 exemption re-opened the round-42 fabrication.

    `_EXPLICIT_CEILING_AFTER` was carved out of `_PASSIVE_GRANT_AFTER` for ONE shape the
    contiguous guard wrongly demoted: *"20 seats are reserved as the ceiling"*, a CEILING
    that happens to use a grant verb. It shipped as a bare `search` over the same 64-char
    post-figure window, with no clause boundary and no requirement that the marker's noun
    phrase be complete — so a SUBORDINATE adverbial promoted an ALLOCATION to the ceiling
    and the very fabrication the round-42 guard exists to stop came back:

        "The Acme licence has 8 seats reserved as the ceiling was set at 20."
        "Twelve people need access to the Acme licence."

    The sentence STATES the ceiling is 20, so `8 + 12 = 20 <= 20` is satisfiable — and the
    head reported the ceiling as 8 and wrote `12 > 8`. Seven spellings did it, one across a
    sentence break. This is the rule `_quantity_is_capacity` already applies two rules below
    (the noun has to GOVERN the figure); the exemption did not apply it to itself.

    ⛔ MUTANT: drop the `(?=\\s*(?:[,.;:)]|$))` lookahead from `_EXPLICIT_CEILING_AFTER` and
    the seven rows below mint again. Anchoring to the participle instead is NOT sufficient —
    `reserved as the ceiling was set at 20` passes an `^`-anchored form unchanged, which is
    why the assertion is on the fabricated seven and not on the intended two.

    ⛔ THE GUARD MOVED AND THIS PARAGRAPH DID NOT (#15045 review, P3): it named a mutant —
    "drop the `(?=\\s*(?:[,.;:)]|$))` lookahead" — that `_ceiling_marker_governs` REPLACED, so
    the named mutant no longer existed and these rows passed for a different reason. The rows
    stay, because they are the class.

    ⛔ THE MUTANT NAMED HERE HAS BEEN MEASURED THREE TIMES AND THE PARAGRAPH HAS BEEN WRONG TWICE
    (#15045 review, P2/P3). Dropping one gate at a time against these SEVEN rows:

        drop `_CEILING_POSTMODIFIER` -> 0 of 7 mint   (claimed "ONE")
        drop `_CEILING_PREDICATE`    -> 1 of 7 mint   (`… for contractors is separate.`)
        drop `_CEILING_CARRIES_A_VALUE` -> 0 of 7 mint

    The bare-noun row (`as the ceiling figure`) is NOT this gate's discriminator any more: it
    sits in a FOLLOWING SENTENCE, so `_CEILING_MARKER_ADJACENT` refuses it first — which is why
    the adjacent spelling of that row lives in
    `TestACeilingMarkerIsReadByAttachmentNotPunctuation` instead. And the earlier breakdown was
    internally impossible as well: it named three words (`allows`, `requires`, `dictates`) for
    "four" rows, and all three are in `_CEILING_PREDICATE`, so those rows were double-covered.
    A mutation count that overstates is the same defect as a pin that cannot fail: it tells the
    next reader the guard is the only thing between them and the fabrication, when it is not.
    """

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})

    #: An allocation of 8 with a SUBORDINATE ceiling marker — every one is a satisfiable
    #: pair (8 allocated + 12 needed = 20 <= 20) that must NOT write.
    FABRICATED = (
        "The Acme licence has 8 seats reserved as the ceiling was set at 20.",
        "The Acme licence has 8 seats reserved as the ceiling allows.",
        "The Acme licence has 8 seats reserved, as the ceiling requires.",
        "The Acme licence has 8 seats allocated as the cap dictates.",
        "The Acme licence has 8 seats reserved as the ceiling for contractors is separate.",
        "The Acme licence has 8 seats reserved as the quota stood at 20.",
        "The Acme licence has 8 seats reserved. The vendor quotes the pool as the ceiling figure.",
    )
    #: …and the two the exemption exists FOR. A marker that ENDS there settles the role.
    INTENDED = (
        "The Acme licence has 8 seats reserved as the ceiling.",
        "The Acme licence has 8 seats allocated as the cap).",
    )

    def _nands(self, a: str, b: str) -> list[dict]:
        import tortoise.connection_dispatch as dispatch
        import tortoise.declared_constraints as dc

        original = dc.declared_constraints
        try:
            dc.declared_constraints = lambda *_a, **_k: [self.CAP]
            entities = (("acme licence",), ("acme licence",))
            result = dispatch.dispatch_connections(_batch(a, b, entities=entities))
        finally:
            dc.declared_constraints = original
        return [op for op in result.get("operators", []) if op.get("op_type") == "NAND"]

    def test_a_subordinate_ceiling_marker_never_promotes_an_allocation(self) -> None:
        demand = "Twelve people need access to the Acme licence."
        for ceiling in self.FABRICATED:
            assert self._nands(ceiling, demand) == [], (
                f"WROTE a NAND for a SUBORDINATE marker — the ceiling is 20, the pair is "
                f"satisfiable: {ceiling!r}")

    def test_the_marker_that_ends_its_noun_phrase_still_settles_the_role(self) -> None:
        demand = "Twelve people need access to the Acme licence."
        for ceiling in self.INTENDED:
            assert len(self._nands(ceiling, demand)) == 1, (
                f"the exemption stopped working for its own shape: {ceiling!r}")


class TestALookbehindMayRefuseAnInteriorButNotAPunctuationNeighbour:
    """Round 44, P2 — the round-43 interior guard was over-broad by one character class.

    `(?<![\\d.,])` was written to stop a digit run being entered from its interior (round 43:
    `12345678901234567890%` matched 19 digits starting one character in and typed a
    DIFFERENT number, a wrong answer where this module requires silence). It also treated a
    comma or a full stop as evidence of a digit run when NO DIGIT preceded it — so
    *"Sales takes,50% of the budget."* stopped extracting 50, the sum leg then read
    `60 <= 100`, and a certain 110 % of one budget was recorded NOWHERE. `_mentions_share`
    still admitted the pair, which is what makes the loss silent rather than obvious.

    `(?<!\\d)(?<!\\d[.,])` names the interior exactly, and both lookbehinds are fixed-width
    (Python's `re` requires it).

    ⛔ MUTANT: put `(?<![\\d.,])` back and the comma/period rows stop firing while the
    interior rows keep passing — this test reddens on the recall half only, which is the
    half no fail-closed guard can see.
    """

    def test_a_punctuation_neighbour_does_not_hide_a_share(self) -> None:
        """⛔ …AND ONLY A PUNCTUATION NEIGHBOUR (#15045). This assertion used to require
        `"Sales takes.50%"` to sum, on the theory that `.` was a stray separator and the
        share was 50. It is a LEADING-DOT DECIMAL: `.50` is 0.50, so `60 + 0.5 = 60.5 <= 100`
        is satisfiable and requiring a NAND pinned the defect in place. It is now the
        counter-assertion.
        """
        # A comma is never a leading decimal marker in any convention: a typo for a space.
        assert check_pair("Engineering takes 60% of the budget.",
                          "Sales takes,50% of the budget.") is not None
        # A full stop IS the decimal point: `.50 %` is one half of one percent.
        assert check_pair("Engineering takes 60% of the budget.",
                          "Sales takes.50% of the budget.") is None

    def test_a_leading_dot_decimal_is_NOT_ten_times_the_share(self) -> None:
        """#15045, P1 — the wrong-number class, which this module forbids above silence.

        The interior guard read a `.` as part of a number only when a DIGIT preceded it, so
        `takes .5%` matched `5` and typed **5 %**: `0.5 + 99.4 = 99.9` became `5 + 99.4 =
        104.4` and a satisfiable pair wrote a NAND.

        ⛔ MUTANT: drop `(?P<leaddot>\\.(?=\\d))?` from `_SHARE` and the first assertion
        reddens while every other row in this file still passes — a wrong number with a
        passing test suite is exactly the shape this class exists to catch.
        """
        assert check_pair("Marketing takes .5% of the advertising budget.",
                          "Sales takes 99.4% of the advertising budget.") is None
        # …and the real conflict above it still fires, so the fix is not a blanket silence.
        assert check_pair("Marketing takes .5% of the advertising budget.",
                          "Sales takes 99.9% of the advertising budget.") is not None
        # The same fact spelled without the dot agrees, which is what makes it one fact.
        assert check_pair("Marketing takes 0.5% of the advertising budget.",
                          "Sales takes 99.4% of the advertising budget.") is None
        assert check_pair("Marketing takes 0.5% of the advertising budget.",
                          "Sales takes 99.9% of the advertising budget.") is not None

    def test_a_trailing_stop_run_is_not_a_decimal_point(self) -> None:
        r"""#15045 re-review, P1 — the SAME wrong-number class, one character to the left.

        The leading-dot arm guarded only the LEFT-INTERIOR case (`\d[.,]`), so the LAST dot
        of a stop run was read as a decimal point and the share was typed ten times too
        SMALL. Both forms below are silent on base `de39a8bba55` reading `5`, and the second
        is the module's forbidden outcome in BOTH directions at once: a wrong number on the
        public `extract_quantities` entry point (`1/2` where the text says `5`) and a REAL
        over-allocation (`99.4 + 5 = 104.4`) recorded nowhere.

        ⛔ MUTANT: restore `(?P<leaddot>\.(?=\d))?` (drop the `(?<![\w.])`) and every row here
        reddens while the `.5%` rows above stay green — which is why the two spellings need
        two pins: the decimal point and the stop run are the same character.
        """
        for spelling in ("Sales takes...5% of the budget.",
                         "Sales takes..5% of the budget."):
            assert [(str(q.value), q.unit) for q in extract_quantities(spelling)] == [
                ("5", "pct:budget")], f"a stop run was read as a decimal point: {spelling!r}"
            # …and the real conflict it had silenced fires again.
            assert check_pair("Engineering takes 99.4% of the budget.", spelling) is not None
        # ⛔ THE STOP-RUN CLASS IS TWO CODEPOINTS, NOT ONE (#15045 re-review, P2). `…` (U+2026)
        # IS an ellipsis and is NOT an ASCII dot, so a class written `(?<!\.)` covered the ASCII
        # spellings above and left the ordinary ellipsis of extracted/OCR text reading `1/2`
        # where base reads `5` — the same wrong-number-plus-silenced-conflict pair.
        ellipsis = "Sales takes\u2026.5% of the budget."
        assert [(str(q.value), q.unit) for q in extract_quantities(ellipsis)] == [
            ("5", "pct:budget")], "a Unicode ellipsis was read as a decimal point"
        assert check_pair("Engineering takes 99.4% of the budget.", ellipsis) is not None
        # ⛔ AND THE FIX IS NARROW ON PURPOSE — IT DOES NOT TOUCH A DOT ATTACHED TO A WORD.
        # `takes.50%` reading **0.50 %** is a RECORDED DECISION of this change (an #14978 test
        # pinned the opposite and was corrected; see the PR body and
        # `test_a_punctuation_neighbour_does_not_hide_a_share`, which the full suite reddens if
        # this lookbehind is widened to `[\w.]`). Pinned here so a later reader cannot "tighten"
        # the guard by widening it and take that decision with it.
        assert [(str(q.value), q.unit) for q in extract_quantities(
            "Sales takes.50% of the budget.")] == [("1/2", "pct:budget")]

    def test_an_over_long_run_yields_no_quantity_rather_than_a_truncated_one(self) -> None:
        # The wrong answer round 43 closed: the interior match typed 19 digits of a 20.
        assert check_pair("Engineering takes 60% of the budget.",
                          "Sales takes 12345678901234567890% of the budget.") is None
        assert check_pair("Engineering takes 60% of the budget.",
                          "Sales takes 1,234.5% of the budget.") is None

    def test_a_leading_dot_does_not_launder_a_token_the_parser_refuses(self) -> None:
        """⛔ THE PREFIX MUST NOT MAKE AN AMBIGUOUS TOKEN READABLE (#15045 review, P2).

        `_num` refuses `1,2345` — both a decimal and a grouping are defensible — but ACCEPTS
        `0.1,2345`, because a present `.` settles the comma's role. So prepending one turned a
        deliberate abstention into a typed number, and `.1,2345 %` beside `99.9 %` summed past
        100 and wrote a NAND out of nothing. A leading dot is a decimal only over a BARE digit
        run.

        ⛔ MUTANT: drop the `if not raw.isdigit(): return None` arm of `_share_number`.
        """
        from tortoise.constraint_incompatibility import _num

        assert _num("1,2345") is None  # the abstention this fix has to preserve
        assert check_pair("The Acme licence takes .1,2345% of the budget.",
                          "Sales takes 99.9% of the budget.") is None

    def test_both_percent_patterns_carry_the_leading_dot(self) -> None:
        r"""`_SHARE` types the number; `_PERCENT_TOKEN` DECIDES ADMISSION (`_mentions_share`).

        ⚠️ Reverting `_PERCENT_TOKEN`'s leading dot alone reddens no behavioural test, and this
        pin is honest about why: `\d{1,19}` still matches the `5` of `.5%`, so admission is
        unchanged — the token carries no VALUE. It is pinned structurally because the arm
        exists, not because a test could otherwise catch it.
        """
        from tortoise.constraint_incompatibility import _PERCENT_TOKEN, _SHARE

        assert r"\.(?=\d)" in _SHARE.pattern
        assert r"\.(?=\d)" in _PERCENT_TOKEN.pattern

    def test_the_interior_and_the_neighbour_are_the_same_pattern(self) -> None:
        """The pin that makes the two halves one change: both patterns in `_SHARE` and
        `_PERCENT_TOKEN` must carry the SAME lookbehinds — a `_PERCENT_TOKEN` without them
        admits the pair while the arithmetic leg types nothing, which is the silent half."""
        from tortoise.constraint_incompatibility import _PERCENT_TOKEN, _SHARE

        for pattern in (_SHARE, _PERCENT_TOKEN):
            assert r"(?<!\d)(?<!\d[.,])" in pattern.pattern, pattern.pattern[:120]


class TestANegatingIdiomIsOneSetAndLitotesAsserts:
    """Round 44, P2 — `not uncommonly required` asserts, and the set was three guesses.

    `_DEMAND_DENIED_AFTER` read `not uncommonly/infrequently/rarely/seldom/unusually` as
    DENIALS, so a genuine `25 > 20` was silenced — the same failure mode round 43 closed for
    `not only/just/merely/simply`. Litotes asserts by denying the opposite.

    The durable half is that the class had THREE encodings with TWO memberships
    (`{only, surprisingly, unexpectedly}` here and in `_NEGATION_BEFORE_SHARE`, and
    `{only, just, merely, simply, surprisingly, unexpectedly}` inline in the demand role), so
    a member could reach one role and not the others. They now derive from one frozenset.

    ⛔ MUTANT: remove `only` from `_NON_NEGATING_ADVERBIALS` and BOTH the demand row and the
    share row below go silent — that coupling is the point.
    """

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=20, unit="seat", capacity_by_unit={"seat": "person"})

    def test_an_emphatic_affirmation_asserts_a_demand(self) -> None:
        """⛔ The round-43 members, kept here so the SHARED set is pinned by behaviour on
        BOTH ends: drop `only` from `_NON_NEGATING_ADVERBIALS` and this row goes silent."""
        ceiling = "The Acme licence permits 20 seats."
        for demand in ("Twenty-five people are not only required for the Acme licence.",
                       "Twenty-five people are not just needed for the Acme licence.",
                       "Twenty-five people are not merely requested for the Acme licence.",
                       "Twenty-five people are not simply required for the Acme licence."):
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, demand

    def test_the_share_role_reads_the_same_set(self) -> None:
        """⛔ The other half of the coupling: `not only takes 60 %` is an AFFIRMATION, so the
        share is summed. A set that reached the demand role and not this one was the defect."""
        assert check_pair("Marketing does not only take 60% of the 2027 budget.",
                          "Sales takes 70% of the 2027 budget.") is not None

    def test_litotes_asserts_a_demand(self) -> None:
        ceiling = "The Acme licence permits 20 seats."
        for demand in ("Twenty-five people are not uncommonly required for the Acme licence.",
                       "Twenty-five people are not infrequently needed for the Acme licence.",
                       "Twenty-five people are not rarely required for the Acme licence.",
                       "Twenty-five people are not seldom needed for the Acme licence.",
                       "Twenty-five people are not unusually required for the Acme licence."):
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, demand

    def test_a_genuine_denial_still_abstains(self) -> None:
        ceiling = "The Acme licence permits 20 seats."
        for demand in ("Twenty-five people are not required for the Acme licence.",
                       "Twenty-five people are never required for the Acme licence.",
                       "Twenty-five people are no longer needed for the Acme licence.",
                       "Twenty-five people are not exactly required for the Acme licence.",
                       "Twenty-five people are not necessarily required for the Acme licence."):
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is None, demand

    def test_the_roles_read_one_derived_alternation(self) -> None:
        import tortoise.constraint_incompatibility as ci

        assert ci._NON_NEGATING_ADVERBIALS, "the set cannot be empty"
        assert ci._NON_NEGATING_ALTERNATION
        # Every member is in the alternation, and in the two patterns that consume it.
        for word in ci._NON_NEGATING_ADVERBIALS:
            assert word in ci._NON_NEGATING_ALTERNATION
        assert ci._NON_NEGATING_ALTERNATION in ci._DEMAND_DENIED_AFTER.pattern
        assert ci._NON_NEGATING_ALTERNATION in ci._NEGATION_BEFORE_SHARE.pattern
        # No inline re-typed copy of the old inline list survives.
        assert "only|just|merely|simply" not in ci._DEMAND_DENIED_AFTER.pattern


class TestACeilingMarkerIsReadByAttachmentNotPunctuation:
    """#15045 — `as the <ceiling noun>`: is it a POSTMODIFIER of the figure, or a SUBJECT?

    The exemption that lets a grant-verb figure still be a ceiling shipped requiring the
    marker's noun phrase to be followed by terminal punctuation. Punctuation ends a CLAUSE
    SEGMENT, not a noun phrase, so the test was wrong in BOTH directions at once:

    * it REFUSED a stated ceiling that continues with a postmodifier — a prepositional
      phrase or a reduced relative keeps the marker as the noun phrase's HEAD — so five
      measured spellings recorded a real `35 > 30` NOWHERE;
    * it ACCEPTED a marker that a following relative or coordinated clause turns into a
      SUBJECT — and those sentences state a DIFFERENT ceiling, so `8 + 12 = 20 <= 20` and
      the declared bound of 20 was silently replaced by 8.

    The discriminator is now the ONE structural word after the marker (see
    `_CEILING_POSTMODIFIER` / `_CEILING_PREDICATE`), and the scan is bounded by the
    SENTENCE rather than the clause, because a semicolon or colon introduces a further
    statement ABOUT the same marker.

    ⛔ MUTANTS, and each one is named by the arm it reddens: restore the punctuation
    lookahead and `STATED` goes silent; drop `_CEILING_PREDICATE` and `SUBORDINATED` mints.
    """

    CAP = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                         bound=30, unit="seat", capacity_by_unit={"seat": "person"})
    CAP20 = ConstraintSpec(id="licence-seats", kind="capacity", on="dev:licence",
                           bound=20, unit="seat", capacity_by_unit={"seat": "person"})

    #: A STATED ceiling that continues with a postmodifier — `35 > 30` is real.
    STATED = (
        "The Acme licence has 30 seats reserved as the cap on headcount.",
        "The Acme licence has 30 seats reserved as the ceiling agreed in the contract.",
        "The Acme licence has 30 seats reserved as the quota for this year.",
        "The Acme licence has 30 seats reserved as the limit for the period.",
        "The Acme licence has 30 seats granted as the limit for the period.",
        "The Acme licence has 30 seats reserved as the ceiling.",
        "The Acme licence has 30 seats reserved as the cap)",
    )
    #: A marker a following clause turns into a SUBJECT — `8 + 12 = 20 <= 20` is satisfiable.
    SUBORDINATED = (
        "The Acme licence has 8 seats reserved as the ceiling, which was set at 20.",
        "The Acme licence has 8 seats reserved as the ceiling, which the vendor set at 20.",
        "The Acme licence has 8 seats reserved as the ceiling, and the actual cap is 20.",
        "The Acme licence has 8 seats reserved as the ceiling; the contract sets it at 20.",
        "The Acme licence has 8 seats reserved as the ceiling: the contract sets it at 20.",
        # The round-43 seven, kept here so ONE class owns every spelling of the fabrication.
        "The Acme licence has 8 seats reserved as the ceiling was set at 20.",
        "The Acme licence has 8 seats reserved as the ceiling allows.",
        "The Acme licence has 8 seats reserved, as the ceiling requires.",
        "The Acme licence has 8 seats allocated as the cap dictates.",
        "The Acme licence has 8 seats reserved as the ceiling for contractors is separate.",
        "The Acme licence has 8 seats reserved as the quota stood at 20.",
        # …and the bare-noun form: the marker is a noun ADJUNCT here, not a postmodifier.
        "The Acme licence has 8 seats reserved. The vendor quotes the pool as the ceiling figure.",
        # ⛔ FIVE MORE, and they are the reason the LEFT bound exists (#15045 review, P1). The
        # first cut bounded the scan on the RIGHT of the marker only, so a marker belonging to
        # a DIFFERENT noun still exempted the figure — and every row below wrote `12 > 8` at
        # head while being SILENT on base `de39a8bba55`. Note that only ONE of them needs the
        # adjectival arm: `on headcount` and `agreed in the contract` are postmodifiers the
        # rule admitted from the start, so the class is not "the adjective list leaked" — it
        # is "the marker was never required to govern the figure". A representative row is in
        # `test_a_marker_that_does_not_govern_the_figure_never_promotes_it` below; these stay
        # in the shared tuple so ONE class owns every spelling, as the comment above asks.
        "The Acme licence has 8 seats reserved. The vendor quotes the hardware as the ceiling applicable to us.",
        "The Acme licence has 8 seats reserved. The vendor quotes the hardware as the ceiling on headcount.",
        "The Acme licence has 8 seats reserved, and the hardware is booked as the ceiling on headcount.",
        "The Acme licence has 8 seats reserved by the vendor as the ceiling on headcount.",
        "The Acme licence has 8 seats reserved by the vendor as the ceiling agreed in the contract.",
    )

    def test_a_stated_ceiling_with_a_postmodifier_still_fires(self) -> None:
        demand = "Thirty-five people need access to the Acme licence."
        for ceiling in self.STATED:
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, (
                f"a STATED ceiling was refused, so a real 35 > 30 is recorded nowhere: {ceiling!r}")

    def test_a_marker_that_does_not_govern_the_figure_never_promotes_it(self) -> None:
        """⛔ ATTACHMENT IS CHECKED ON BOTH SIDES OF THE MARKER (#15045 review, P1).

        The first cut bounded the scan on the RIGHT of the marker (the sentence tail) and never
        asked whether the marker BELONGS to this figure. A marker in a following clause, a
        following sentence, or behind an agent phrase therefore exempted the figure anyway, and
        the round-43 fabrication came back through six spellings — all of them silent on base
        `de39a8bba55`, so this is a REGRESSION the PR would have shipped:

            "… has 8 seats reserved. The vendor quotes the hardware as the ceiling applicable to us."
            "… has 8 seats reserved by the vendor as the ceiling agreed in the contract."
            beside "Twelve people need access"    (8 + 12 = 20 <= 20)
            -> wrote `12 > 8`: the bound of 20 replaced by 8.

        Only one of the six needs the adjectival arm, which is the tell that the defect is not
        "the adjective list is too wide" but "the left side was never bounded".

        ⛔ MUTANT: delete the `_CEILING_MARKER_ADJACENT.fullmatch(...)` arm of
        `_ceiling_marker_governs` and SIX rows mint again — out of the NINETEEN in
        `NOT_GOVERNING`, not "these nine" and not "nine of nine", and not "every other row in this
        file stays green", which earlier cuts claimed (#15045 review, P2/P3, measured). The
        THIRTEEN that still refuse are spread across every arm: the extent bound (8-10 tokens),
        the value arms, the closed participle list, and non-ASCII numerals. Four tests redden
        under the mutant, not one.
        """
        demand = "Twelve people need access to the Acme licence."
        for ceiling in self.NOT_GOVERNING:
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                f"a marker that belongs to a DIFFERENT noun promoted this figure to the "
                f"ceiling — the sentence states 20 and the pair is satisfiable: {ceiling!r}")

    def test_the_complement_of_the_grant_is_still_admitted(self) -> None:
        """The left bound must not be a blanket refusal — `reserved, as the ceiling` grants."""
        demand = "Thirty-five people need access to the Acme licence."
        for ceiling in ("The Acme licence has 30 seats reserved, as the ceiling on headcount.",
                        "The Acme licence has 30 seats reserved as the ceiling on headcount.",
                        # ⛔ A BRACKETED COMPLEMENT IS THE COMPLEMENT OF THE GRANT (#15045
                        # review, P2): `(as the ceiling)` states the ceiling, and refusing it
                        # lost a real `12 > 8` that base recorded.
                        "The Acme licence has 30 seats reserved (as the ceiling on headcount)."):
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, (
                f"the exemption stopped working for its own shape: {ceiling!r}")

    #: ⛔ A QUALIFIER OPENED BY AN ADJECTIVE NAMES NO VALUE, SO THE FIGURE IS THE CEILING
    #: (#15045 re-review, P2). `subject to …`, `net of …`, `pro rata` are not in the closed
    #: `-ed` participle list because they are not verbs, so the postmodifier test refused them
    #: and a REAL `35 > 30` that base `de39a8bba55` recorded was lost — the fail-closed
    #: direction this file calls worse than a fabrication, because `held_pairs` then vetoes the
    #: extraction arm's own NAND and the conflict is recorded NOWHERE.
    #: ⛔ `plus` / `save` are deliberately ABSENT: they are CONJUNCTIONS, and a conjunction
    #: after the marker is refused on purpose (the rule stated above `_CEILING_POSTMODIFIER`).
    ADJECTIVAL_QUALIFIER = (
        ", subject to review.",
        ", subject to the terms below.",
        ", net of fees.",
        ", net of any rebate.",
        ", pro rata.",
    )

    def test_an_adjectival_qualifier_still_states_the_ceiling(self) -> None:
        """⛔ MUTANT: drop `subject|net|pro` from `_CEILING_POSTMODIFIER` and every row here
        goes silent while the `as amended` rows keep firing — a recall hole with a green suite.

        Measured on `dae097c1cc` before this fix: all five rows `base=FIRES / head=silent`.
        """
        demand = "Thirty-five people need access to the Acme licence."
        for tail in self.ADJECTIVAL_QUALIFIER:
            ceiling = "The Acme licence has 30 seats reserved as the ceiling" + tail
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, (
                f"an adjectival qualifier was refused, so a real 35 > 30 is recorded nowhere: "
                f"{ceiling!r}")

    #: ⛔ A FIGURE STATED IN THE NEXT SENTENCE IS STILL THIS MARKER'S FIGURE (#15045 re-review,
    #: P1). A contract states the ceiling in one sentence and its figure in the next, and the
    #: value test read only the marker's OWN sentence — so the smaller figure was promoted to a
    #: capacity. Silent on base `de39a8bba55` (its punctuation lookahead refused every
    #: postmodifier), it minted `12 > 8` on `dae097c1cc` (8 + 12 = 20 <= 20).
    #: ⚠️ The last row is a PRE-EXISTING fabrication — base `de39a8bba55` writes `12 > 8` for the
    #: terminal spelling — which this rule closes as well.
    NEXT_SENTENCE_VALUE = (
        "The Acme licence has 8 seats reserved as the ceiling on headcount. The contract sets it at 20.",
        "The Acme licence has 8 seats reserved as the ceiling agreed in the contract. Its maximum is 20.",
        "The Acme licence has 8 seats reserved as the ceiling for contractors. It is capped at 20.",
        # …and with NO postmodifier at all — the arm was already wrong on base.
        "The Acme licence has 8 seats reserved as the ceiling. The contract sets it at 20.",
        # ⛔ AND THE BACK-REFERENCE NEED NOT BE A PRONOUN (#15045 re-review, P1). The value
        # NOUN is the commonest way to write the same fact, and it is an OPEN class — the
        # pronoun-only cut read `sets the bound at 20` as a value-free sentence and promoted 8
        # again. Every row below was base-silent and minted `12 > 8`:
        "The Acme licence has 8 seats reserved as the ceiling on headcount. The contract sets the bound at 20.",
        "The Acme licence has 8 seats reserved as the ceiling on headcount. The contract sets the level at 20.",
        "The Acme licence has 8 seats reserved as the ceiling on headcount. The contract sets the amount at 20.",
        "The Acme licence has 8 seats reserved as the ceiling on headcount. The contract sets the value at 20.",
        "The Acme licence has 8 seats reserved as the ceiling on headcount. The contract sets the total at 20.",
        "The Acme licence has 8 seats reserved as the ceiling on headcount. The contract sets the allowance at 20.",
        "The Acme licence has 8 seats reserved as the ceiling on headcount. The contract sets the entitlement at 20.",
    )

    def test_a_figure_stated_in_the_next_sentence_is_not_replaced(self) -> None:
        """⛔ MUTANT: delete the `_CEILING_VALUE_ANAPHOR` lookahead in `_ceiling_marker_governs`
        and all four rows mint `12 > 8` again, while every other row in this file stays green.

        ⛔ AND THE LOOKAHEAD MUST STAY ANAPHOR-BOUND: widening it to "any value in the next
        sentence" silences a ceiling whose follow-up merely mentions a number, which the second
        half of this test pins.
        """
        demand = "Twelve people need access to the Acme licence."
        for ceiling in self.NEXT_SENTENCE_VALUE:
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                f"the declared bound of 20 was replaced by 8: {ceiling!r}")
        # A follow-up sentence that is NOT about this figure must not cost the ceiling — this is
        # a real `35 > 30` and it stays recorded.
        assert check_pair(
            "The Acme licence has 30 seats reserved as the ceiling on headcount. We have 3 sites.",
            "Thirty-five people need access to the Acme licence.",
            constraints=[self.CAP]) is not None

    def test_a_marker_that_a_following_clause_subjects_never_promotes_an_allocation(self) -> None:
        demand = "Twelve people need access to the Acme licence."
        for ceiling in self.SUBORDINATED:
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                f"minted `12 > 8` on a satisfiable pair — the sentence states the ceiling is "
                f"20, so the declared bound was replaced by 8: {ceiling!r}")

    #: A postmodifier that NAMES ITS OWN VALUE is not a postmodifier of the figure — the
    #: sentence states a ceiling of 20 and `8 + 12 = 20 <= 20`. Fourteen measured spellings,
    #: all introduced by the first cut of the postmodifier rule (#15045 review, P1).
    CARRIES_A_VALUE = (
        "as the ceiling agreed at 20.", "as the limit fixed at 20.",
        "as the ceiling stated 20.", "as the ceiling quoted at 20.",
        "as the ceiling at 20.", "as the ceiling to 20.",
        "as the ceiling per the contract's 20.",
        "as the ceiling documented in the contract at 20.",
        "as the ceiling increased to 20 later.",
        "as the ceiling including the 20 in the contract.",
        "as the ceiling agreed by the vendor at 20.",
        "as the ceiling in the contract at 20.",
        "as the ceiling per the contract at 20.", "as the ceiling purchased at 20.",
        # …and a VERSION number does the same job through the sentence split.
        "as the ceiling for version 2.0 is separate.",
        "as the cap on v2.0 was set at 20.",
        "as the ceiling for version 2.0 is 20.",
        # …an ABBREVIATION truncates a sentence split before the digit, which is why the value
        # test reads an UNSPLIT window (#15045 re-review, P2). Contract prose is full of these.
        "as the ceiling agreed by Acme Inc. at 20.",
        "as the ceiling issued by Acme Ltd. at 20.",
        "as the ceiling per Sched. 2 at 20.",
        # …and a VALUE is not always digits: a quantity determiner or a roman numeral states one
        # too, and `_digitise` only folds number words 0-99 (#15045 re-review, P2).
        "as the ceiling at a hundred seats.", "as the ceiling agreed at a score.",
        "as the ceiling at a dozen seats.", "as the ceiling at XX seats.",
        "as the ceiling agreed at half the pool.",
    )
    #: An ADJECTIVE postmodifier states the ceiling without stating a number, so it grants.
    ADJECTIVAL = (
        "The Acme licence has 30 seats reserved as the ceiling applicable to us.",
        "The Acme licence has 30 seats reserved as the ceiling effective now.",
        "The Acme licence has 30 seats reserved as the cap current in the contract.",
    )
    #: ⛔ A marker that does NOT govern this figure — a later sentence, a coordinated clause, or
    #: an intervening agent phrase. Each wrote `12 > 8` before the left bound existed.
    NOT_GOVERNING = (
        "The Acme licence has 8 seats reserved. The vendor quotes the hardware as the ceiling applicable to us.",
        "The Acme licence has 8 seats reserved. The vendor quotes the hardware as the ceiling on headcount.",
        "The Acme licence has 8 seats reserved, and the hardware is booked as the ceiling applicable to us.",
        "The Acme licence has 8 seats reserved, and the hardware is booked as the ceiling on headcount.",
        "The Acme licence has 8 seats reserved by the vendor as the ceiling on headcount.",
        "The Acme licence has 8 seats reserved by the vendor as the ceiling agreed in the contract.",
        # ⛔ …AND NEITHER A CHARACTER WINDOW NOR AN ABBREVIATION MAY CUT THE STATEMENT OFF
        # (#15045 review, P1). Each of these three wrote `12 > 8` at `eb1ed69f571` and is
        # SILENT on base `de39a8bba55`, so they are regressions of the same class:
        #   - the first states `250 seats` ~150 characters into the marker's OWN sentence —
        #     past the 120-char value window and the caller's 160-char slice, so the value test
        #     and the predicate test both read "nothing there" and the 8 became the capacity;
        #   - `Ltd.` / `Inc.` are abbreviation periods, and splitting on them ended the segment
        #     the predicate test reads BEFORE the finite verb that says the ceiling does not
        #     apply, so the one guard that exists to refuse that case never saw it.
        "The Acme licence has 8 seats reserved as the ceiling agreed in the master services agreement for the northern region and the southern region and the eastern region, and the vendor's schedule states 250 seats.",
        "The Acme licence has 8 seats reserved as the ceiling agreed by Acme Ltd. does not apply to the pool.",
        "The Acme licence has 8 seats reserved as the ceiling agreed by Acme Inc., which the vendor withdrew.",
        # ⛔ A CAPITALISED DESIGNATOR IS NOT A SENTENCE START (#15045 review, P1). Narrowing the
        # stop to "a period followed by an uppercase letter" fixed `Ltd.`/`Inc.` and left the
        # class open, because a contract exhibit label is an uppercase letter too. All four are
        # silent on base `de39a8bba55` and wrote `12 > 8` before this row existed.
        "The Acme licence has 8 seats reserved as the ceiling per Sched. A, which the vendor withdrew.",
        "The Acme licence has 8 seats reserved as the ceiling per Ex. A, which the vendor withdrew.",
        "The Acme licence has 8 seats reserved as the ceiling per Sched. A, which does not apply.",
        "The Acme licence has 8 seats reserved as the ceiling per Sched. A which the vendor withdrew.",
        # ⛔ A VALUE THE ARMS DO NOT ENUMERATE IS STILL A VALUE (#15045 review, P1). The number
        # nouns were a closed list, so `a gross` (=144) walked through; `\d` covers Unicode
        # decimal digits only, so roman numerals and superscripts did too. Each states a ceiling
        # ABOVE 12, so `12 > 8` is fabricated; all three are silent on base.
        "The Acme licence has 8 seats reserved as the ceiling agreed at a gross of seats.",
        "The Acme licence has 8 seats reserved as the ceiling agreed at \u2169\u2169 seats.",
        "The Acme licence has 8 seats reserved as the ceiling agreed at \u00b2\u2070 seats.",
        # ⛔ A FINITE PAST-TENSE VERB IS NOT A PARTICIPLE (#15045 review, P1). The `-ed` arm was
        # open, so a TEMPORAL `as` (`as the ceiling increased with the team` = "while it grew")
        # granted the exemption and the allocation became a capacity of 8. Silent on base.
        "The Acme licence has 8 seats reserved as the ceiling increased with the team.",
        "The Acme licence has 8 seats reserved as the ceiling doubled last year.",
        "The Acme licence has 8 seats reserved as the ceiling expanded over the period.",
    )

    def test_the_value_arms_do_not_fire_on_an_article_or_a_roman_looking_word(self) -> None:
        """⛔ A VALUE ARM MUST MATCH A VALUE (#15045 review, P2).

        `_CEILING_CARRIES_A_VALUE` had a bare `a|an` alternative and a case-INSENSITIVE
        `[IVXLC]{1,6}` alternative, so ordinary English matched both: the indefinite article in
        `for a new team` read as a stated value, and `civil` is `cIVIL` over that set. A stated
        ceiling of 8 was then refused and the real `12 > 8` was recorded NOWHERE — the recall
        class this whole guard exists to admit, lost to its own value arms.

        ⛔ MUTANT: put the bare `a|an` alternative back into `_CEILING_CARRIES_A_VALUE`, or drop
        the `(?-i:…)` scope from its roman arm; rows 1 and 3 abstain again while rows 2 and 4
        keep firing, so this test is the only thing that separates the two arms.
        """
        demand = "Twelve people need access to the Acme licence."
        for ceiling in (
            # ⚠️ FIVE TOKENS, not six (`for a new team`) — the extent bound refuses a longer
            # postmodifier by design (`_CEILING_TAIL_MAX_TOKENS`), which would make this row
            # abstain for the WRONG reason and stop pinning the article arm it exists for.
            "The Acme licence has 8 seats reserved as the cap on headcount for a team.",
            "The Acme licence has 8 seats reserved as the cap on headcount for our team.",
            "The Acme licence has 8 seats reserved as the ceiling agreed for civil works.",
            "The Acme licence has 8 seats reserved as the ceiling agreed for building works.",
        ):
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is not None, (
                f"a stated ceiling of 8 was refused because a value arm matched a word that is "
                f"not a value, so a real 12 > 8 is recorded nowhere: {ceiling!r}")

    def test_a_marker_that_names_its_own_value_never_promotes_the_figure(self) -> None:
        """⛔ A POSTMODIFIER OF A FIGURE DOES NOT STATE ITS OWN NUMBER.

        The first cut admitted any preposition or participle after the marker, so `at` / `to` /
        `per` — the prepositions that INTRODUCE a ceiling's value — plus an `-ed` participle
        named a DIFFERENT ceiling in the same sentence and the allocation became the ceiling.

        ⛔ MUTANT: remove `_CEILING_CARRIES_A_VALUE` from `_ceiling_marker_governs` and
        FIFTEEN of the twenty-five rows mint `12 > 8` again — ⛔ not twenty-five (an earlier cut),
        and not seventeen (this paragraph's own previous cut), both measured wrong (#15045
        review, P2). The TEN that still refuse are not one class: EIGHT are refused by
        `_CEILING_TAIL_MAX_TOKENS` (they are 6-7 tokens past the marker) and TWO —
        `increased to 20 later`, `purchased at 20` — by the closed PARTICIPLE list, at 4 and 3
        tokens, so the extent bound never sees them. Three of the eight are also refused by
        `_CEILING_PREDICATE` on `is`/`was`.

        ⛔ AND THE MECHANISM THIS PARAGRAPH USED TO GIVE WAS FALSE: it said the `2.0` rows' tails
        were "TRUNCATED BY THE SENTENCE SPLIT at the dot inside the number". They are not —
        `_SENTENCE_END` requires a CAPITAL or end-of-text after the stop, and `0` is neither, so
        the measured tail is the intact `' for version 2.0 is separate'`. The two earlier cuts of
        this paragraph were wrong in opposite directions ("all seventeen" overstated,
        "fourteen of twenty-two" understated AND misattributed); this one is measured through
        the module before it was written. A mutation count that is off in either direction is
        the same defect as a pin that cannot fail.
        """
        demand = "Twelve people need access to the Acme licence."
        for marker in self.CARRIES_A_VALUE:
            ceiling = f"The Acme licence has 8 seats reserved {marker}"
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                f"the marker names its own value, so the figure is an ALLOCATION: {ceiling!r}")

    def test_a_foreign_marker_a_clause_away_never_grants(self) -> None:
        """⛔ ATTACHMENT IS NOT DISTANCE — the marker must be the GRANT'S COMPLEMENT (#15045).

        This test was written against a 160-character call-site window, and the window is GONE:
        `_CEILING_MARKER_ADJACENT` now requires the marker to follow the grant with nothing but
        whitespace and commas between, so these rows are refused STRUCTURALLY — a marker behind
        a whole clause is not a postmodifier of this figure however close it sits. The rows are
        kept because they are the class, but ⛔ the mutant they name has moved with the guard:
        **delete the `_CEILING_MARKER_ADJACENT.fullmatch(...)` arm** and they mint again.

        (The distance trade is also why the window is gone: a 256 window admitted a foreign
        marker that happened to fit inside it, AND a 160 window cut the VALUE off a real ceiling
        stated late in its own sentence, which fabricated `12 > 8` in the other direction — see
        `NOT_GOVERNING`'s last three rows. Distance was never the discriminator, so it could not
        be tuned.)

        ⛔ The rows still land in the 161-200 band and are measured there, because that is where
        a window-based guard and this one disagree most visibly.
        """
        # ⛔ THE ROW HAS TO LAND IN THE 161-200 BAND AND BE MEASURED THERE, which is where the
        # two windows disagree (#15045 re-review): at <=160 BOTH grant (pre-existing, and 145 is
        # inside the bound), and a jump to ~214 leaves the band by a different route. Landing in
        # it needs a padded filler rather than a repeated one — a first cut of this test used
        # `filler * n` (107 -> 214), skipped the band, and could not fail for the mutant it names.
        filler = (" and the vendor's operations team in the Lisbon office handles the paperwork "
                  "for every renewal cycle")
        demand = "Twelve people need access to the Acme licence."
        landed = 0
        for pad in range(0, 56):
            row = (f"The Acme licence has 8 seats reserved{filler}{'x' * pad} "
                   f"has a headcount target that serves as the ceiling.")
            after = row[row.index("8 seats") + len("8 seats"):]
            offset = after.index("as the ceiling")
            if not 161 <= offset <= 200:
                continue
            landed += 1
            assert check_pair(row, demand, constraints=[self.CAP20]) is None, (
                f"a FOREIGN marker {offset} chars from the figure granted the exemption")
        assert landed >= 20, f"the rows never reached the 161-200 band (landed={landed})"

    def test_a_trailing_clause_after_the_marker_never_promotes_the_figure(self) -> None:
        """⛔ A CLOSED VERB LIST CANNOT BE A BOUND (#15045 review, P1).

        `_CEILING_PREDICATE` enumerates the finite verbs that make the marker a SUBJECT, so every
        verb NOT in it read as "no predicate" and GRANTED the exemption — fail-open by
        construction, and it survived the sentence bound: these six spellings are silent on base
        `de39a8bba55` and each wrote `12 > 8` at `935c299f48` on a sentence that states the ceiling
        is 20 (`8 + 12 = 20 <= 20`, so the NAND is invented).

        The bound is EXTENT (`_CEILING_TAIL_MAX_TOKENS`), because a postmodifier is a phrase and a
        phrase still naming words five tokens on is a clause about something else — true whatever
        verb that clause uses, which is the property a verb list cannot have.

        ⚠️ STATED RESIDUAL, fail-closed: a legitimate postmodifier longer than five tokens
        (`as the ceiling on headcount for a new team`) is refused and that ceiling is not read.
        That is why `test_the_value_arms_do_not_fire_on_an_article_or_a_roman_looking_word`'s
        first row is spelled `for a team` and not `for a new team` — a longer row would abstain
        for the extent reason and stop pinning the article arm it exists for.

        ⛔ MUTANT: delete the `_CEILING_TAIL_MAX_TOKENS` arm and all six mint again.
        """
        demand = "Twelve people need access to the Acme licence."
        for tail in (
            "for contractors, and the vendor disagrees.",
            "in the contract needs the vendor's signature.",
            "for contractors, while the vendor varies the estimate.",
            "in the agreement depends on the audit.",
            "on headcount, but the buyer exceeds it.",
            "for the period, and the licence includes the option.",
        ):
            row = f"The Acme licence has 8 seats reserved as the ceiling {tail}"
            assert check_pair(row, demand, constraints=[self.CAP20]) is None, (
                f"a trailing clause after the marker granted the exemption on a sentence that "
                f"states the ceiling is 20: {row!r}")

    def test_a_missing_space_after_the_stop_does_not_silence_the_ceiling(self) -> None:
        r"""⛔ EXTRACTED AND OCR TEXT DROP THE SPACE AFTER A FULL STOP (#15045 re-review, P3).

        A split on `[.!?](?=\s|$)` refused `… as the ceiling.The team is growing.`, losing a real
        `35 > 30` on an input class this module is fed constantly. The split is
        `_SENTENCE_END` — `[.!?]` followed by end-of-text or whitespace and a CAPITAL — ⛔ not "a
        plain `[.!?]` again", which an earlier cut of this paragraph said and which would split
        inside `Inc.` / `2.0` and re-open the abbreviation fabrication this PR exists to close.
        The no-space OCR spelling still ends the statement because `.The` is followed by a capital.
        ⛔ The lowercase sentence start (`. the team is growing`) is NOT split, and is a stated
        fail-closed residual: that ceiling is not read.

        ⛔ MUTANT: restore a plain `[.!?]` split and the `Inc.` rows of
        `test_an_abbreviation_does_not_cut_the_predicate_away` mint; restore `[.!?](?=\s|$)` and
        these two rows go silent. Lowercase starts are not pinned — that is the residual above.
        """
        demand = "Thirty-five people need access to the Acme licence."
        for tail in ("as the ceiling.The team is growing.", "as the ceiling. The team is growing."):
            ceiling = f"The Acme licence has 30 seats reserved {tail}"
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, (
                f"a missing space after the stop silenced a real ceiling: {ceiling!r}")

    def test_an_abbreviation_with_an_uppercase_continuation_still_carries_its_value(self) -> None:
        """⛔ `Art. VI` IS NOT A SENTENCE (#15045 review, P1).

        `_SENTENCE_END` ends a statement at a stop followed by whitespace and a CAPITAL, so
        `Art. VI`, `Sched. A` and `J. Smith` DO split — and the value leg, which ran on the split
        tail, then never saw the digit: `… as the ceiling in Art. VI, which sets it at 20.` wrote
        `12 > 8` on a sentence stating the ceiling is 20, and is silent on base `de39a8bba55`. The
        earlier pins all had a lowercase or digit continuation (`Acme Inc. at`, `Ltd. does`,
        `Sched. 2`), so the uppercase continuation was the one spelling with no row.

        ⛔ THE SEAM NOW ASKS THE QUESTION THIS MODULE ALREADY ANSWERS (#15045 review, P1).
        `_statement_prefix_wide` reuses `_ABBREVIATIONS` / `_WORD_TOKEN_BEFORE` — the clause splitter's
        own rule, with `Mr. Smith` pinned as NOT a boundary at `:4203` — instead of a second,
        weaker one. Every abbreviation that ends in a LOWERCASE letter (`Mr.`, `Dr.`, `Ms.`,
        `St.`, `Sched.`, `v.`) was in the hole the lookbehind left open, and four of them reached
        this work as measured `12 > 8` fabrications that base is silent on.

        ⛔ MUTANT: delete the `if bare[:1].isupper(): continue` arm from
        `_statement_prefix_wide` and the rows below mint. ⚠️ Naming "drop the `_ABBREVIATIONS`
        lookup" here was ANOTHER mutant that cannot fail: every row in this test puts an
        abbreviation before a CAPITALISED word, which the capitalised-token rule already refuses,
        so removing the lexicon reddens NOTHING (measured — the whole file stays green). ⚠️ THIS MUTANT WAS WRONG TWICE, IN OPPOSITE DIRECTIONS,
        and both were measured: it first named "point the value leg at `tail`" while the value leg
        ALREADY read `tail` (a no-op), and the correction then named `_statement_prefix` — the
        NARROW twin — which also does not redden, because the narrow bound never decided a value.
        Now that the bound is split, "point the value leg at `tail`" is a REAL mutant and reddens
        this test. A named mutant that cannot fail is the defect this file keeps recording.

        ⚠️ NOT PINNED HERE: `Sched.`/`v.` are covered by the lexicon entries added for them, and
        the extent bound refuses the longer designator spellings whatever the split does.
        """
        demand = "Twelve people need access to the Acme licence."
        for tail in (
            "agreed by Mr. Smith, who set it at 20.",
            "agreed by Dr. Jones at 20.",
            "agreed by Ms. Lee at 20.",
            "agreed with St. Albans Council at 20.",
            "per Sched. Alpha, which sets 20 seats.",
            "agreed in Acme v. Beta, which set it at 20.",
            "in Art. VI, which sets it at 20.",
            "per Sched. A, which states 20 seats.",
            # ⛔ THESE ROWS ARE GUARDED BY THE CAPITALISED-TOKEN RULE, **NOT** BY
            # `_ABBREVIATIONS` — AND THEY MUST NOT BE "FIXED" BY ADDING ENTRIES TO IT
            # (#15045 re-review, P2). An earlier cut of this comment said the designator class
            # "is closed by `_ABBREVIATIONS`, so every common member needs its entry". That is
            # the INVERSE of the shipped fix and following it RE-INTRODUCES A MEASURED BUG: these
            # words are ordinary English nouns, so putting them in the shared lexicon stops a
            # sentence from ending on them, and a negation in the next sentence then reaches the
            # next one's share — measured, `… in the annex. Sales takes 70%…` went silent, a real
            # conflict recorded NOWHERE. `test_a_sentence_ending_in_an_ordinary_word_still_ends
            # _a_clause` pins that. The seam refuses to end a statement at a CAPITALISED token
            # (`_statement_prefix_wide`), which covers `per Exh. Alpha` with no vocabulary at all.
            # All nine were silent on base `de39a8bba55` and minted `12 > 8` on `dae097c1cc`:
            #     Exh. / Ch. / Annex. / App. / Tab. / Vol. / Cl. / Reg. / Co.
            "per Exh. Alpha, which sets 20 seats.",
            "per Ch. Alpha, which sets 20 seats.",
            "per Annex. Alpha, which sets 20 seats.",
            "per App. Alpha, which sets 20 seats.",
            "per Tab. Alpha, which sets 20 seats.",
            "per Vol. Alpha, which sets 20 seats.",
            "per Cl. Alpha, which sets 20 seats.",
            "per Reg. Alpha, which sets 20 seats.",
            "per Co. Alpha, which sets 20 seats.",
            "agreed by J. Smith, who set it at 20.",
        ):
            row = f"The Acme licence has 8 seats reserved as the ceiling {tail}"
            assert check_pair(row, demand, constraints=[self.CAP20]) is None, (
                f"an uppercase abbreviation split the value away: {row!r}")

    #: ⛔ AN ORDINARY WORD A SENTENCE CAN END ON MUST NOT BE IN `_ABBREVIATIONS` (#15045
    #: re-review, P1). The clause splitter (`_is_boundary`) refuses to end a clause at ANY token
    #: in that lexicon, whatever follows it — so adding the contract designators `sched`, `ex`,
    #: `art`, `para`, `exh`, `ch`, `annex`, `app`, `tab`, `vol`, `cl`, `reg`, `co` to buy the
    #: marker seam a vocabulary it NO LONGER NEEDS made every sentence that merely ENDS in one of
    #: those ordinary nouns run into the next one, and a negation in the following sentence then
    #: reached the share after it. Measured for all thirteen: base `de39a8bba55` fires, the
    #: lexicon-carrying head returned None.
    SENTENCE_FINAL_DESIGNATOR_WORDS = (
        "annex", "art", "app", "tab", "vol", "co", "reg", "ch", "ex", "cl", "exh", "para",
        "sched",
    )

    def test_a_sentence_ending_in_an_ordinary_word_still_ends_a_clause(self) -> None:
        """⛔ THIS IS THE COST SIDE OF THE DESIGNATOR LEXICON, AND IT IS A SILENCED REAL CONFLICT.

        `Marketing does not take 60% of the budget in the annex. Sales takes 70% of the budget.`
        beside `Legal takes 40% of the budget.` states a REAL over-allocation (70 + 40 = 110) —
        the 60 % is the only denied share. Base records it; a lexicon that swallows the stop
        after `annex` merges the two sentences, lets the `not` reach the next sentence's share,
        and records the conflict NOWHERE.

        ⛔ MUTANT: put `annex` (or any row's word) back into `_ABBREVIATIONS` and that row
        returns None. The MARKER seam does not need them: `_statement_prefix_wide` refuses to end
        a statement at a CAPITALISED token, which covers `Sched. A` / `Art. VI` / `Exh. Alpha`
        without any vocabulary. ⛔ It is NOT free, and an earlier cut of this docstring claimed it
        was ("a sentence cannot end on a capitalised word, so that rule cannot silence
        anything") — a sentence CAN, and that is the measured fail-closed price pinned by
        `test_the_wide_bound_keeps_a_follow_up_number_from_being_mistaken_for_a_ceiling`.
        """
        denied = "Marketing does not take 60% of the budget in the {word}. Sales takes 70% of the budget."
        other = "Legal takes 40% of the budget."
        for word in self.SENTENCE_FINAL_DESIGNATOR_WORDS:
            verdict = check_pair(denied.format(word=word), other)
            assert verdict is not None, (
                f"a sentence ending in the ordinary word {word!r} did not end a clause, so a "
                f"negation in the next sentence silenced a real 70% + 40% = 110%")

    def test_an_as_postmodifier_still_states_the_ceiling(self) -> None:
        """⛔ `, as amended` IS THE COMMONEST QUALIFIER IN LICENSING PROSE (#15045 review, P1).

        `_CEILING_POSTMODIFIER` listed the prepositions a ceiling's postmodifier uses and did not
        list `as`, so `, as amended` / `, as varied` / `, as agreed between the parties` were
        REFUSED — a real ceiling base read (`8/8` measured `base=FIRES / head=silent`). A silent
        recall loss is the direction this file calls worse than a fabrication, because
        `held_pairs` then vetoes the extraction arm's own NAND and the conflict is recorded
        NOWHERE.

        ⚠️ STATED RESIDUAL, and it is wider than an earlier cut of this paragraph admitted (#15045
        review, P2): `_CEILING_TAIL_MAX_TOKENS` is FIVE, so every SIX-TOKEN member of this family
        is refused — `as defined in the order form`, `as amended from time to time`, `as varied
        from time to time`, `as amended by the order form` — and `as amended from time to time`
        is the most boilerplate qualifier in the class. That is a real recall loss, measured
        `base=FIRES / head=silent`, and it is the fail-closed direction this module prefers —
        but it is a LOSS, not a non-event, and a wider grammar is the follow-up rather than
        another word list.

        ⛔ MUTANT: drop `as` from `_CEILING_POSTMODIFIER` and all seven rows below go silent.
        """
        demand = "Thirty-five people need access to the Acme licence."
        for ceiling in (
            "The Acme licence has 30 seats reserved as the ceiling, as amended.",
            "The Acme licence has 30 seats reserved as the ceiling, as varied.",
            "The Acme licence has 30 seats reserved as the ceiling, as adjusted annually.",
            "The Acme licence has 30 seats reserved as the ceiling, as agreed between the parties.",
            "The Acme licence has 30 seats reserved as the ceiling, as specified by the vendor.",
            "The Acme licence has 30 seats reserved as the ceiling, as described above.",
            "The Acme licence has 30 seats reserved as the ceiling, as extended.",
        ):
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, (
                f"an `as` postmodifier was refused, so a real 35 > 30 is recorded nowhere: "
                f"{ceiling!r}")

    def test_an_adjectival_postmodifier_still_states_the_ceiling(self) -> None:
        demand = "Thirty-five people need access to the Acme licence."
        for ceiling in self.ADJECTIVAL:
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, (
                f"an adjectival postmodifier names no value, so the figure IS the ceiling: "
                f"{ceiling!r}")

    def test_the_discriminator_is_one_word_and_not_a_punctuation_test(self) -> None:
        """The pin that keeps the halves one rule — a punctuation test cannot express
        this, which is why it is a function and not a lookahead."""
        from tortoise.constraint_incompatibility import _ceiling_marker_governs

        assert _ceiling_marker_governs("reserved as the cap on headcount.") is True
        assert _ceiling_marker_governs("reserved as the ceiling agreed in the contract.") is True
        assert _ceiling_marker_governs("reserved as the ceiling.") is True
        assert _ceiling_marker_governs("reserved as the ceiling, which was set at 20.") is False
        assert _ceiling_marker_governs("reserved as the ceiling; the contract sets it at 20.") is False
        assert _ceiling_marker_governs("reserved as the ceiling figure.") is False
        assert _ceiling_marker_governs("reserved as the ceiling was set at 20.") is False
        # No marker at all: not an exemption, so the allocation role stands.
        assert _ceiling_marker_governs("reserved for staff.") is False
        # ⛔ THE LEFT BOUND (#15045 review, P1): the marker has to be the complement of the
        # grant. Each row here was granted by the first cut (bounded on the right only) and
        # wrote `12 > 8`, while every one is silent on base `de39a8bba55`.
        assert _ceiling_marker_governs(
            "reserved. The vendor quotes the hardware as the ceiling applicable to us.") is False
        assert _ceiling_marker_governs(
            "reserved. The vendor quotes the hardware as the ceiling on headcount.") is False
        assert _ceiling_marker_governs(
            "reserved, and the hardware is booked as the ceiling on headcount.") is False
        assert _ceiling_marker_governs(
            "reserved by the vendor as the ceiling on headcount.") is False
        # …and the complement of the grant is still admitted, so the bound is not a blanket no.
        assert _ceiling_marker_governs("reserved, as the ceiling on headcount.") is True

    #: ⛔ A DIGIT IS NOT A VALUE FOR THE MARKER (#15045 review, P1 — the OPEN finding two
    #: handoffs left). The value test searched the WHOLE statement for any numeral, so an amount
    #: in a following clause about a DIFFERENT subject refused the exemption and the figure lost
    #: its role entirely (`_quantity_is_capacity` False, `_quantity_is_allocation` False) — the
    #: pair abstained and even the declared bound was dropped. Every row below is
    #: **FIRES on base `de39a8bba55` / SILENT at head** without this arm, and each keeps its
    #: 20-seat declared bound, so the demand is compared against the STATED figure.
    #: ⛔ THE FABRICATION SIDE IS THE MUTANT, AND IT IS `VALUE_WITHOUT_ANAPHOR` BELOW: replace the
    #: scoped value test with `if False:` and every row that states a value — with an anaphor
    #: (`which was set at 20`, `sets it at 20`, `the actual cap is 20`) AND without one
    #: (`as amended to 20 seats`, `the board approved 20 more seats`) — mints `12 > 8` again.
    #: ⛔ THE MUTANT PROVES NECESSITY, NOT SUFFICIENCY. This class reddening says the arm is
    #: load-bearing; it does NOT say the arm refuses every value-bearing continuation, and the
    #: first cut of the arm passed a mutant while fabricating on the no-anaphor rows. Those rows
    #: are pinned explicitly below for that reason.
    MARKET = (
        # no numeral at all in the following clause — the marker closes its phrase.
        "The Acme licence has 8 seats reserved as the ceiling; the schedule confirms this.",
        "The Acme licence has 8 seats reserved as the ceiling, which the vendor disputes.",
        # a numeral that is a CROSS-REFERENCE, not a ceiling value.
        "The Acme licence has 8 seats reserved as the ceiling: see schedule 2.",
        "The Acme licence has 8 seats reserved as the ceiling, see annex 4.",
        "The Acme licence has 8 seats reserved as the ceiling, per clause 12.",
        # a numeral that is a DATE, in the month-name and numeric spellings.
        "The Acme licence has 8 seats reserved as the ceiling, signed 1 March.",
        "The Acme licence has 8 seats reserved as the ceiling, delivery on 3 April.",
        "The Acme licence has 8 seats reserved as the ceiling, dated 1/3/2025.",
        "The Acme licence has 8 seats reserved as the ceiling, dated 2025-03-01.",
        # a DESIGNATOR rather than a number — `[A-Z]{1,3}` in the cross-reference arm.
        "The Acme licence has 8 seats reserved as the ceiling, see Appendix II.",
        # ⛔ AND THE CLOSING BRACKET, which is the only spelling that reddens when `)` is dropped
        # from `_CEILING_CLAUSE_TERMINATOR` (#15045 review, P2). Without this row the commit that
        # ADDED `)` could have been reverted with a fully green suite.
        "The Acme licence has 8 seats reserved as the ceiling), amounts vary.",
        # ⛔ AND THE SAME REFERENCE / DATE WITH NO COMMA — one fact, one answer (#15045 review,
        # P2). These refused while their comma spellings fired, because the exemption filtered
        # only the text AFTER a clause terminator. Each is silent at base `de39a8bba55` in this
        # spelling, so the row pins INTERNAL CONSISTENCY, not recall.
        "The Acme licence has 8 seats reserved as the ceiling per clause 12.",
        "The Acme licence has 8 seats reserved as the ceiling dated 1 March.",
        # ⛔ A REAL MONTH AFTER A DAY IS STILL A DATE (#15045 review, P1) — the mutant for the
        # month-name fix, so narrowing the arm cannot silently make every date a value again.
        "The Acme licence has 8 seats reserved as the ceiling, dated 20 May.",
        "The Acme licence has 8 seats reserved as the ceiling, dated 3 June.",
    )

    #: ⛔ THE OTHER SIDE OF THE SAME RULE, and it is a RESIDUAL rather than a fix (#15045
    #: review, P1). A following clause whose numeral belongs to ANOTHER SUBJECT (`the fee is
    #: 5000 dollars`) states no ceiling value, but the numeral cannot be told from a stated one
    #: without knowing that clause's subject — and the anaphor test that tried was MEASURED
    #: FABRICATING on every continuation that states a number without a pronoun (`the vendor
    #: states 20`, `the contract says twenty`, `the supplier allows 20 people`). So the arm
    #: refuses, which LOSES a real `12 > 8` that base `de39a8bba55` records: silence, the
    #: fail-closed direction the module states it prefers over a wrong number. Left measured
    #: rather than absorbed into a heuristic that has already failed once.
    RESIDUAL_SILENT = (
        "The Acme licence has 8 seats reserved as the ceiling; the fee is 5000 dollars.",
        "The Acme licence has 8 seats reserved as the ceiling, the fee is 5000.",
    )

    #: ⛔ A CONTINUATION THAT STATES THE MARKER'S VALUE WITHOUT AN ANAPHOR (#15045 review, P2).
    #: This is the class the FIRST cut of the arm missed, and it is the most dangerous one: a
    #: stated value needs no pronoun, so an arm that refused only anaphor-carrying clauses
    #: fabricated `12 > 8` on all of these while its own mutant stayed green. Held separately
    #: from `SUBORDINATED` so the two shapes cannot be confused again — `SUBORDINATED` is
    #: "the clause talks about the marker", this is "the clause states a number, full stop".
    VALUE_WITHOUT_ANAPHOR = (
        # ⛔ A VALUE BEHIND A DOCUMENT NOUN (#15045 review, P2) — the shape the cross-reference
        # lookahead exists for. Delete that lookahead and this row fabricates `12 > 8` while the
        # rest of the suite stays green.
        "The Acme licence has 8 seats reserved as the ceiling, as amended by the notes 20 seats.",
        "The Acme licence has 8 seats reserved as the ceiling, the notes 20 seats.",
        "The Acme licence has 8 seats reserved as the ceiling, as amended to 20 seats.",
        "The Acme licence has 8 seats reserved as the ceiling, as varied to 20 seats.",
        "The Acme licence has 8 seats reserved as the ceiling, the board approved 20 more seats.",
        "The Acme licence has 8 seats reserved as the ceiling, the supplier allows 20 people.",
        "The Acme licence has 8 seats reserved as the ceiling, and the amendment states 20 seats.",
        "The Acme licence has 8 seats reserved as the ceiling; the contract sets a 20-seat allowance.",
        # the closing bracket does NOT reach the terminator shortcut, so this one exercises the
        # empty-tail/postmodifier path instead — kept as the bracket spelling of the same class.
        "The Acme licence has 8 seats reserved as the ceiling), as amended to 20 seats.",
    )

    def test_a_value_for_another_subject_does_not_refuse_a_stated_ceiling(self) -> None:
        demand = "Twelve people need access to the Acme licence."
        for ceiling in self.MARKET:
            verdict = check_pair(ceiling, demand, constraints=[self.CAP20])
            assert verdict is not None, (
                "a numeral naming something else (a schedule, a date, a fee) refused the stated "
                f"ceiling, so a real 12 > 8 is recorded NOWHERE: {ceiling!r}")
            assert verdict.bound == 8, (
                f"the STATED ceiling of 8 must decide, not the declared 20: {ceiling!r}")

    #: ⛔ A VALUE IN THE **NEXT SENTENCE** (#15045 review, P1). The terminator shortcut grants the
    #: exemption on the strength of "no numeral survives the value test", but `wide` is a
    #: STATEMENT bound and never held the next sentence, so a value stated there walked straight
    #: through and minted `12 > 8` on text whose ceiling is 20. Every row here was SILENT at the
    #: previous head `733bfb3550aa`, so this was a NEW fabricated conflict rather than the
    #: pre-existing sentence-boundary gap — the distinction a comment in the module got wrong
    #: once, which is why the rows live in a test now instead of in prose.
    #: ⛔ AND A WORD-FORM VALUE IN THE SAME CLAUSE (#15045 review, P1) is the same hole from the
    #: other side: `a gross` / `a brace` / `a century` were quantity nouns only behind a copula,
    #: so `… the vendor states a gross of seats` fired while `… the vendor states 144 seats` was
    #: silent — one value, two spellings, two answers.
    CONTINUATION_VALUE = (
        "The Acme licence has 8 seats reserved as the ceiling, amounts vary. The vendor states 20.",
        "The Acme licence has 8 seats reserved as the ceiling; amounts vary. The vendor states 20.",
        "The Acme licence has 8 seats reserved as the ceiling: amounts vary. The vendor states 20.",
        "The Acme licence has 8 seats reserved as the ceiling) amounts vary. The vendor states 20.",
        "The Acme licence has 8 seats reserved as the ceiling, and the vendor states a gross of seats.",
        "The Acme licence has 8 seats reserved as the ceiling, and the vendor states a brace of seats.",
        "The Acme licence has 8 seats reserved as the ceiling, and the vendor states a century of seats.",
        "The Acme licence has 8 seats reserved as the ceiling, and the vendor states 144 seats.",
        # ⛔ THE VALUE IS IN THE THIRD STATEMENT (#15045 review, P1). Reading ONE following
        # sentence only moved the hole one statement out: the shortcut granted and minted
        # `12 > 8` on text whose cap is stated two statements later.
        "The Acme licence has 8 seats reserved as the ceiling, amounts vary. Delivery is monthly."
        " The contract sets the cap at 20.",
        # ⛔ A MONTH ABBREVIATION IS NOT A WORD STEM (#15045 review, P1). The date arm's
        # `[a-z]*` matched ANY word starting with `sep`/`mar`/`dec`/`jun`, so these quantities
        # were deleted as dates before the value test saw them:
        "The Acme licence has 8 seats reserved as the ceiling, the vendor states 20 separate seats.",
        "The Acme licence has 8 seats reserved as the ceiling, the vendor states 20 marked units.",
        "The Acme licence has 8 seats reserved as the ceiling, the vendor states 20 juniors.",
        "The Acme licence has 8 seats reserved as the ceiling, the vendor states 20 decimal units.",
    )

    def test_a_value_in_the_next_sentence_or_a_word_form_still_refuses(self) -> None:
        """The fabrication side of the terminator shortcut (#15045 review, P1).

        Two classes, one rule: a value that the exemption cannot see must still refuse the
        marker, because promoting the smaller figure writes a conflict on satisfiable text.
        """
        demand = "Twelve people need access to the Acme licence."
        for ceiling in self.CONTINUATION_VALUE:
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                f"a stated ceiling of 20 was replaced by 8 — a fabricated `12 > 8`: {ceiling!r}")

    def test_a_value_stated_without_an_anaphor_still_refuses(self) -> None:
        """The class the first cut of the arm missed (#15045 review, P2).

        `SUBORDINATED` covers a clause that TALKS ABOUT the marker; this covers a clause that
        simply STATES a number. The arm must refuse both, because a stated value does not need a
        pronoun — and an arm that refused only the first fabricated `12 > 8` on every row here
        while the mutant for the *other* shape stayed green.
        """
        demand = "Twelve people need access to the Acme licence."
        for ceiling in self.VALUE_WITHOUT_ANAPHOR:
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                "a stated ceiling of 20 was replaced by the smaller figure 8: "
                f"{ceiling!r}")

    def test_a_numeral_for_another_subject_still_refuses_and_is_the_recorded_residual(self) -> None:
        """The fail-closed side: a numeral the arm cannot attribute is REFUSED, not granted.

        Delete `_CEILING_NONVALUE_NUMERAL` from the value test and every row here (plus the
        `SUBORDINATED` and `VALUE_WITHOUT_ANAPHOR` spellings) mints `12 > 8` on a sentence stating
        20 — which pins the recall COST where the next lane reads it instead of asserting it away
        in prose. ⛔ It pins necessity only: the other two tuples are what prove the arm refuses
        the value-bearing spellings themselves.
        """
        demand = "Twelve people need access to the Acme licence."
        for ceiling in self.RESIDUAL_SILENT:
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                f"a numeral for another subject was read as the ceiling: {ceiling!r}")

    def test_a_following_clause_that_states_the_markers_own_value_still_refuses(self) -> None:
        """The fabrication side of the same arm — the mutant named above.

        A following clause that REFERS BACK to the marker (`which` / `it` / `the actual cap`)
        and states a value IS the marker's value, so the smaller figure must not be promoted.
        These are the `SUBORDINATED` spellings that carry a number, asserted on the exemption
        itself so a regression reddens here and not only through `check_pair`.
        """
        from tortoise.constraint_incompatibility import _ceiling_marker_governs

        for after in (
            "reserved as the ceiling, which was set at 20.",
            "reserved as the ceiling, which the vendor set at 20.",
            "reserved as the ceiling, and the actual cap is 20.",
            "reserved as the ceiling; the contract sets it at 20.",
            "reserved as the ceiling: the contract sets it at 20.",
            "reserved as the ceiling per Sched. Alpha, which sets 20 seats.",
        ):
            assert _ceiling_marker_governs(after) is False, (
                f"a following clause stated the marker's OWN value, so the smaller figure must "
                f"not become the ceiling: {after!r}")

    #: A noun that merely ENDS in an adjective suffix — the round-43 bare-noun fabrication
    #: with a different spelling, and one that states no value for `_CEILING_CARRIES_A_VALUE`
    #: to catch. Measured at `884cf8fb921`: silent at base `de39a8bba55`, minting `12 > 8`
    #: (8 + 12 = 20 <= 20) on this branch.
    #: ⛔ SAME CLAUSE ON PURPOSE. The two-sentence form
    #: (*"…8 seats reserved. The vendor quotes the pool as the ceiling total."*) is closed by
    #: the LEFT bound (`_CEILING_MARKER_ADJACENT`), so it does NOT exercise the adjectival
    #: gate — an earlier draft of this test used it and stayed green with the gate deleted.
    #: ⛔ THESE MUST NOT BE THE IMPLEMENTATION'S OWN LIST. This tuple used to be
    #: character-for-character `_CEILING_NOUN_ADJUNCT`, so the pin could only prove the set
    #: worked — it could not prove the CLASS was closed, and 285 fabricating rows sat behind a
    #: green test. The rows below are deliberately OUTSIDE that frozenset: they are caught by the
    #: STRUCTURAL rule (an adjective-suffix word with nothing but punctuation after it is a NOUN),
    #: which is what closes the class. `_CEILING_NOUN_ADJUNCT` remains as the always-refuse list
    #: for the measured nouns that also take a complement.
    ADJECTIVE_SUFFIX_NOUN = (
        "total", "summary", "objective", "approval", "document", "proposal",
        # outside the implementation's list — these are what make the pin non-circular
        "statement", "commitment", "payment", "salary", "capital", "principal", "table",
        "Federal", "Regional", "Official", "Internal",
    )

    #: ⛔ THE COST SIDE OF THE SAME GATE (#15045 re-review, P1). A CLOSED SET OF ADMITTED
    #: ADJECTIVES was tried here and it was WORSE than the bug: base `de39a8bba55` grants any
    #: comma-separated tail, so a stated ceiling with a comma-separated adjective postmodifier
    #: is a conflict base RECORDED, and the closed set silenced every one of the rows below —
    #: a real `35 > 30` recorded NOWHERE, which this file calls the worse direction. The set is
    #: now the six NOUN adjuncts only; every other word keeps base's recall.
    #: ⛔ MUTANT: replace `_CEILING_NOUN_ADJUNCT` with a closed set of ADMITTED adjectives and
    #: these rows go silent while the noun-adjunct rows stay green — the swap a future lane would
    #: make, which is why it is pinned rather than described.
    COMMA_SEPARATED_ADJECTIVE = (
        ", consistent with the master agreement.",
        ", significant for all staff.",
        ", relevant to this order.",
        ", equivalent to the standard.",
        ", sufficient for now.",
        ", comparable to last year.",
        ", reasonable in the circumstances.",
        ", contractual in nature.",
        ", nominal in this period.",
        ", annual in this period.",
    )

    def test_a_comma_separated_adjective_still_states_the_ceiling(self) -> None:
        demand = "Thirty-five people need access to the Acme licence."
        for tail in self.COMMA_SEPARATED_ADJECTIVE:
            ceiling = "The Acme licence has 30 seats reserved as the ceiling" + tail
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, (
                f"a comma-separated adjective postmodifier was refused, so a real 35 > 30 is "
                f"recorded nowhere: {ceiling!r}")

    def test_a_sentence_final_adjective_suffix_noun_is_not_attachment(self) -> None:
        """⛔ AN ADJECTIVAL TOKEN MUST GOVERN SOMETHING (P1).

        `as the ceiling applicable to us` is an ADJECTIVE postmodifying the marker. `as the
        ceiling total` is a NOUN, and the statement says that noun is the ceiling rather than
        the figure — so the 8 seats stay an allocation of the 20-seat pool.

        ⛔ NOT COVERED BY `_CEILING_TAIL_MAX_TOKENS`: the tail here is ONE token, far inside
        the five-token bound, so the extent test cannot see it. The two guards are orthogonal
        and this row is the one that proves the adjectival gate is load-bearing.

        ⛔ MUTANT: drop the `_CEILING_ADJECTIVAL` gate and every row mints `12 > 8`.
        """
        demand = "Twelve people need access to the Acme licence."
        # ⛔⛔ AND A QUALIFIER AFTER THE NOUN DOES NOT MAKE IT AN ADJECTIVE (#15045 re-review,
        # P1). The gate used to fire only when NOTHING followed the suffix-word, so appending
        # the very postmodifier this PR added for recall switched it off and every row below
        # fabricated `12 > 8` on text base `de39a8bba55` is silent on. Structural distinction,
        # not a longer list: an ADJECTIVE's complement follows it directly (`applicable to us`),
        # while a HEAD NOUN ends its noun phrase at the comma (`total, as amended`).
        #: ⚠️ THE ` in the contract.` VARIANT IS THE MEASURED BOUNDARY OF THIS RULE, and it is
        #: excluded for the nouns caught STRUCTURALLY (not by `_CEILING_NOUN_ADJUNCT`). A noun
        #: with a PREPOSITIONAL complement and no comma (`… as the ceiling statement in the
        #: contract`) is structurally identical to a real adjective (`… current in the contract`),
        #: so no lexical or structural rule separates them — that needs a POS tagger, and it is
        #: the residual recorded on the gate. Those nouns are pinned for the bare, comma and
        #: sentence-final spellings instead, which is where 285 of the measured 365 rows lived.
        from tortoise.constraint_incompatibility import _CEILING_NOUN_ADJUNCT

        for noun in self.ADJECTIVE_SUFFIX_NOUN:
            tails = ["", ", as amended.", ", as varied."]
            if noun in _CEILING_NOUN_ADJUNCT:
                tails.append(" in the contract.")
            for tail in tails:
                if tail.startswith(", subject") and noun != "total":
                    continue  # one row is enough for the comma case
                ceiling = f"The Acme licence has 8 seats reserved as the ceiling {noun}{tail}"
                assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                    f"a noun adjunct with a trailing qualifier was read as an adjectival "
                    f"postmodifier: {ceiling!r}")

    #: `set` / `put` are participles with no `-ed`/`-ing` ending. A stated ceiling using them
    #: was SILENT while its `agreed`/`fixed` siblings fired — a real `35 > 30` recorded
    #: nowhere (#15045 review round 2, P2).
    #: ⚠️ Every row must also fit `_CEILING_TAIL_MAX_TOKENS` (five), or it is refused by the
    #: extent bound for an unrelated reason: *"put in place by the order form"* is SEVEN
    #: tokens and is refused as a clause, which is the documented fail-closed residual and
    #: not this defect. The rows below are 4-5 tokens so this test grades the participle.
    IRREGULAR_PARTICIPLE = (
        "The Acme licence has 30 seats reserved as the ceiling set by the contract.",
        "The Acme licence has 30 seats reserved as the ceiling set in the order form.",
        "The Acme licence has 30 seats reserved as the cap put by the order form.",
        # the `-ed` siblings, kept so one class owns the spelling set
        "The Acme licence has 30 seats reserved as the ceiling agreed in the contract.",
        "The Acme licence has 30 seats reserved as the ceiling fixed in the contract.",
    )

    def test_an_irregular_participle_still_states_the_ceiling(self) -> None:
        """⛔ A PARTICIPLE NEED NOT END IN `-ed`/`-ing` (P2).

        ⛔ MUTANT: remove `set\\b|put\\b` from `_CEILING_POSTMODIFIER` and the first three
        rows go silent while the `-ed` rows keep firing — a recall hole with a green suite.
        """
        demand = "Thirty-five people need access to the Acme licence."
        for ceiling in self.IRREGULAR_PARTICIPLE:
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, (
                f"a stated ceiling was refused, so a real 35 > 30 is recorded nowhere: {ceiling!r}")

    def test_a_leading_dot_decimal_reads_the_same_in_a_range(self) -> None:
        """⛔ ONE FACT, ONE TYPING (P2) — `.5` and `0.5` are the same number.

        `_RANGE_DIGITS` required a leading DIGIT, so `between .5% and 2%` did not read as a
        range while `between 0.5% and 2%` did, and `extract_quantities` — a public entry
        point — returned DIFFERENT quantity lists for the two spellings: the `.5` term stayed
        in the `pct` pool while its partner landed in `pct:budget`, so the two never summed.

        ⛔ MUTANT: restore `_RANGE_DIGITS = r"\\d[\\d.,]{0,40}"`.
        """
        dot = extract_quantities("Between .5% and 2% of the budget.")
        zero = extract_quantities("Between 0.5% and 2% of the budget.")
        assert [(q.value, q.unit) for q in dot] == [(q.value, q.unit) for q in zero]
        # ⛔ THE `N to .5` SPELLING IS THE SAME FACT AND WAS STILL TWO TYPINGS (#15045
        # re-review, P2): `_RANGE_BEFORE` was made leading-dot aware and `_RANGE_AFTER` was
        # left spelling its own `\d[\d.,]*`, so the `.5` END of a range was invisible to the
        # after-test. Measured on `dae097c1cc`: `3% to .5%` kept `3` as an EXACT share with its
        # partner dropped while `3% to 0.5%` refused the range — a wrong reading of a range on
        # the spelling that lost the dot. The two ends are one rule via `_RANGE_DIGITS`.
        for spelling in ("Marketing takes 3% to .5% of the budget.",
                         "Marketing takes 3% to 0.5% of the budget."):
            assert [(str(q.value), q.unit) for q in extract_quantities(spelling)] == [], (
                f"the two ends of a range type differently: {spelling!r}")

    #: ⛔ A KNOWN FAIL-OPEN, PINNED AS `xfail` RATHER THAN ASSERTED AWAY (#15045 re-review, P1).
    #:
    #: `_CEILING_TAIL_MAX_TOKENS` is a BOUND and `_CEILING_PREDICATE` is a CLOSED verb list, and a
    #: clause that RESOLVES INSIDE the five-token budget with a verb outside the list is seen by
    #: NEITHER. All NINE rows below are SILENT on base `de39a8bba55` and MINT `12 > 8` on this
    #: branch (8 + 12 = 20 <= 20), so they are a regression of the class this change exists to
    #: close — and they are pinned so the gap cannot quietly become permanent.
    #:
    #: ⛔ CLOSING IT NEEDS PART-OF-SPEECH TAGGING. Distinguishing `on headcount rises` (a verb)
    #: from `for the northern region` (a prepositional phrase) requires knowing where the noun
    #: phrase ENDS, which this module has no tagger for. A shape rule (`\w+s`) was tried and
    #: REFUSED a pinned real ceiling (`agreed for civil works`), which is the measured reason it
    #: is not the fix. `xfail(strict=True)` means a real fix FAILS this pin and must delete it.
    #:
    #: ⛔⛔ AN EARLIER CUT OF THIS PARAGRAPH CLAIMED THESE ROWS ARE **UNGRAMMATICAL**, "so real
    #: English always supplies a relative pronoun, a conjunction, a comma or a semicolon, and each
    #: of those IS refused". THAT IS FALSE AND A REVIEW MEASURED IT (#15045 re-review, P2). The
    #: finite verb does not follow the NOUN PHRASE directly — it follows the POSTMODIFIER, so
    #: `the ceiling on headcount rises each year` is a well-formed clause and `as` is the ordinary
    #: temporal `as` ("while"). These rows are ORDINARY PROSE and they mint `12 > 8` on
    #: satisfiable text (base `de39a8bba55` is silent):
    #:
    #:     "…has 8 seats reserved as the ceiling on headcount rises each year."
    #:     "… for contractors grows." / " per the contract changes." / " in the contract increases."
    #:
    #: They are in the pin below so the gap is on the record as reachable, not hypothetical. A
    #: justification that makes a gap look unreachable when ordinary prose reaches it is the same
    #: defect as a pin that cannot fail.
    @pytest.mark.xfail(
        strict=True,
        reason="known fail-open: a clause resolving inside the 5-token extent budget whose verb "
               "is outside _CEILING_PREDICATE; closing it needs POS tagging "
               "(see the _CEILING_TAIL_MAX_TOKENS docstring)",
    )
    def test_a_clause_that_resolves_inside_the_extent_budget_is_a_known_gap(self) -> None:
        demand = "Twelve people need access to the Acme licence."
        gap = (
            "The Acme licence has 8 seats reserved as the ceiling on headcount varies.",
            "The Acme licence has 8 seats reserved as the ceiling for contractors varies by site.",
            "The Acme licence has 8 seats reserved as the ceiling per the contract differs.",
            "The Acme licence has 8 seats reserved as the ceiling on headcount needs approval.",
            "The Acme licence has 8 seats reserved as the ceiling for contractors includes the pool.",
            # ⛔ ORDINARY PROSE, not the ungrammatical shapes the paragraph above used to claim:
            # a finite verb after a POSTMODIFIER, with the temporal `as` of `as the ceiling`.
            "The Acme licence has 8 seats reserved as the ceiling on headcount rises each year.",
            "The Acme licence has 8 seats reserved as the ceiling for contractors grows.",
            "The Acme licence has 8 seats reserved as the ceiling per the contract changes.",
            "The Acme licence has 8 seats reserved as the ceiling in the contract increases.",
        )
        for ceiling in gap:
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                f"a clause resolving inside the extent budget was read as a postmodifier: "
                f"{ceiling!r}")

    #: A deliberately UNFAMILIAR spread of capitalised title/company abbreviations — most absent
    #: from `_ABBREVIATIONS` on purpose. #15045 re-review, P0: `_statement_prefix` cut the
    #: statement at any unlisted title, the value test never saw the stated ceiling, and
    #: `8 + 12 = 20 <= 20` wrote `12 > 8`. Measured at `4d3af98a83a`: 192 of 272 rows fabricated,
    #: every one SILENT on base `de39a8bba55` — a regression this PR introduced.
    #: ⛔ THE LIST DELIBERATELY CONTAINS TITLES NO LEXICON WOULD CARRY (`Qq.`, `Xyz.`, `Bp.`,
    #: `Jj.`). The class is closed STRUCTURALLY — a token beginning with a capital is not
    #: sentence-final — so a patch that "fixes" the sweep by ADDING ENTRIES to `_ABBREVIATIONS`
    #: still fails here. That was tried: `Assoc.`/`Attys.`/`Trustees.` added, next sweep produced
    #: `Solic.`/`Trust.`/`Accts.`, 192 still leaked.
    TITLE_ABBREVIATIONS = (
        "Col.", "Co.", "Hon.", "Gen.", "Capt.", "Sgt.", "Ald.", "Assoc.", "Assocs.", "Insp.",
        "Supt.", "Cmdr.", "Pres.", "Mx.", "Ns.", "Pte.", "Esq.", "Gov.", "Rep.", "Attys.",
        "Trustees.", "Mfrs.", "Distribs.", "Natl.", "Intl.", "Fed.", "Mun.", "Solic.", "Trust.",
        "Accts.", "Qq.", "Xyz.", "Bp.", "Jj.",
    )
    #: Value spellings that state a DIFFERENT ceiling, including the non-digit ones — those are
    #: the spellings that survived when only the digit rule was in place.
    VALUE_SPELLINGS = ("at 20", "at twenty", "at a hundred", "at XX", "at xx", "at 20ish",
                       "at two dozen", "at a gross")

    def test_an_unlisted_title_never_fabricates(self) -> None:
        """⛔ A MISJUDGED SENTENCE CUT MUST NOT BE ABLE TO HIDE A STATED VALUE (P0).

        Every row states a ceiling of 20 or another number, so `8 + 12 = 20 <= 20` is satisfiable
        and ANY verdict is a fabricated constraint.

        ⛔ MUTANT: restore `len(bare) == 1` in `_statement_prefix_wide` (only an INITIAL is
        exempt) and the unfamiliar titles mint again — the shape that shipped at `4d3af98a83a`.
        ⚠️ Naming `_statement_prefix` here was a NO-OP: the narrow twin ALREADY carries exactly
        that rule, so the instruction changed nothing and the mutant could not fail.
        """
        demand = "Twelve people need access to the Acme licence."
        fabricated = [f"{abbr} / {value}"
                      for abbr in self.TITLE_ABBREVIATIONS
                      for value in self.VALUE_SPELLINGS
                      if check_pair(
                          f"The Acme licence has 8 seats reserved as the ceiling agreed by "
                          f"{abbr} Smith {value} seats.",
                          demand, constraints=[self.CAP20]) is not None]
        assert fabricated == [], (
            f"a stated value was hidden by a misjudged sentence cut and the allocation became a "
            f"ceiling: {fabricated[:8]}")

    #: First clauses whose LAST token is CAPITALISED — the shape the wide bound deliberately does
    #: not split at. These are the rows that expose the two-bound split: the value test must still
    #: see a title abbreviation, while the structural tests must keep the shorter statement or the
    #: real `35 > 30` is lost to the extent budget.
    CAPITALISED_FINAL_CLAUSE = (
        "as the ceiling for the UK",
        "as the ceiling agreed with Contoso",
        "as the ceiling documented in the SOW",
        "as the cap applicable to Acme",
    )

    def test_the_two_bounds_are_split_and_neither_subsumes_the_other(self) -> None:
        """⛔ ONE BOUND CANNOT DO BOTH JOBS, AND THIS PIN PROVES IT (#15045 re-review, P1).

        ⛔ THIS TEST REPLACES A NON-DISCRIMINATING ONE. The earlier version used
        `… as the ceiling on headcount.` — a LOWERCASE-final first sentence, the one shape the
        widened bound does not touch — and it PASSED with the pre-change module swapped in, so it
        proved nothing about the change it was named for.

        The two halves:
        * STRUCTURE — a capitalised-final clause followed by a sentence with NO number must still
          record its real `35 > 30`. With the wide bound used structurally, the second sentence
          entered the extent budget and these went silent (35 of 84 rows measured).
        * VALUE — a title abbreviation must not hide the stated value, which is what the wide
          bound is for.

        ⛔ MUTANT: use `_statement_prefix_wide` for `tail` too (collapse the bounds) and the
        STRUCTURE half reddens; point the value test at `tail` instead of `wide` and the VALUE
        half reddens. Both were applied and both were confirmed.
        ⚠️ THIS DOCSTRING DESCRIBED TWO HALVES WHILE THE BODY ASSERTED ONE, and the reviewer was
        right to call it out: with only the structural loop, the test PASSED on the all-narrow
        build, so it did not show that "neither subsumes the other" at all. The value half is
        added below so the name is true.
        """
        demand = "Thirty-five people need access to the Acme licence."
        # STRUCTURE: the narrow bound is what keeps a real 35 > 30 out of the extent budget.
        for clause in self.CAPITALISED_FINAL_CLAUSE:
            ceiling = f"The Acme licence has 30 seats reserved {clause}. Support renews in March."
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, (
                f"the wide bound was used structurally, so a real 35 > 30 was lost to the extent "
                f"budget: {ceiling!r}")
        # VALUE: the wide bound is what keeps a title abbreviation from hiding the stated ceiling.
        for abbr in ("Col.", "Hon.", "Assoc.", "Qq."):
            ceiling = (f"The Acme licence has 8 seats reserved as the ceiling agreed by "
                       f"{abbr} Smith at 20.")
            assert check_pair(ceiling, "Twelve people need access to the Acme licence.",
                              constraints=[self.CAP20]) is None, (
                f"the narrow bound was used for the value test, so a title abbreviation hid the "
                f"stated ceiling and the allocation became a capacity: {ceiling!r}")

    def test_the_wide_bound_keeps_a_follow_up_number_from_being_mistaken_for_a_ceiling(self) -> None:
        """⛔ …AND THE WIDE BOUND'S PRICE IS RECORDED, NOT HIDDEN (#15045 re-review, P1).

        When the first sentence ends on a CAPITALISED word and the next sentence states a number,
        the value test cannot tell that number from a stated ceiling, so the ceiling is REFUSED.
        That is the fail-closed price of never letting a title abbreviation hide a value, and it is
        pinned here so the next reader sees the trade rather than a claim that there is none.
        """
        demand = "Thirty-five people need access to the Acme licence."
        assert check_pair(
            "The Acme licence has 30 seats reserved as the ceiling agreed with Contoso. "
            "We have five teams.",
            demand, constraints=[self.CAP]) is None, (
            "the documented fail-closed residual no longer holds — if the wide bound got "
            "smarter, delete this pin and restore the conflict")
        # A LOWERCASE-final first clause is unaffected: its number-bearing follow-up is read only
        # through the anaphor rule, so a plain mention of a number does not refuse.
        assert check_pair(
            "The Acme licence has 30 seats reserved as the ceiling on headcount. "
            "We have five teams.",
            demand, constraints=[self.CAP]) is not None

    def test_a_bare_clause_segment_terminator_still_states_the_ceiling(self) -> None:
        """⛔ `;` AND `:` ARE PUNCTUATION THAT CARRIES NO WORDS (#15045 re-review, P2).

        `… as the ceiling;` / `… as the ceiling:` are complete statements, and base
        `de39a8bba55` read both. Omitting them from the empty-tail strip set REFUSED a real
        `35 > 30` — the recall direction, which this module calls worse than silence because the
        conflict is then recorded NOWHERE. When something DOES follow, the value and predicate
        tests still run, so `; the contract sets it at 20` stays refused.

        ⛔ MUTANT: drop `;` and `:` from the strip set.
        """
        demand = "Thirty-five people need access to the Acme licence."
        for terminator in (";", ":"):
            ceiling = f"The Acme licence has 30 seats reserved as the ceiling{terminator}"
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, (
                f"a bare clause terminator silenced a real 35 > 30: {ceiling!r}")
        for tail in ("; the contract sets it at 20.", ": the contract sets it at 20."):
            ceiling = f"The Acme licence has 8 seats reserved as the ceiling{tail}"
            assert check_pair(ceiling, "Twelve people need access to the Acme licence.",
                              constraints=[self.CAP20]) is None, (
                f"a terminator stating a different ceiling was read as 8: {ceiling!r}")

    #: Follow-up sentences that contain a VALUE NOUN but name a DIFFERENT quantity — the noun
    #: heads its own phrase (`the total cost`, `the value of the contract`), so it is not a
    #: back-reference to the marker's ceiling. #15045 re-review, P1: matching the noun merely
    #: APPEARING silenced 30 of 120 numeric follow-ups that base `de39a8bba55` recorded, and 12 of
    #: 17 realistic rows — a real conflict recorded NOWHERE, the direction this module calls
    #: worse than a fabrication because `held_pairs` then vetoes the extraction arm's own NAND.
    NOT_A_BACK_REFERENCE = (
        "The total cost of the rollout is 5000 dollars.",
        "The value of the contract is 9000 dollars.",
        "The level of support is 3 tiers.",
        "The amount of the fee is 400 dollars.",
        "The capacity of the datacentre is 3 racks.",
        "The count of tickets last year was 900.",
        # ⚠️ `The number of sites is 7.` is NOT in this tuple and it is the measured boundary of
        # the rule. `number` is TIER-1 vocabulary — the original base words, left UNANCHORED
        # because `the number at 20` genuinely is the value — so `the number of licences at 20`
        # is read (correct) and `the number of sites is 7` is ALSO read (fail-closed: that
        # ceiling is refused). No lexical rule separates the two; the alternative (anchor tier-1
        # too) fabricated 18 spellings, which is the worse direction. Pinned below.
    )

    def test_a_value_noun_heading_another_phrase_is_not_a_back_reference(self) -> None:
        """⛔ A VALUE NOUN MUST END ITS PHRASE AND INTRODUCE THE NUMBER (P1).

        Every row below is a follow-up sentence whose value noun heads a LONGER phrase naming an
        unrelated quantity. Reading it as a back-reference pulled that unrelated number in and
        REFUSED a real `35 > 30`, losing the conflict entirely.

        ⛔ MUTANT: remove the `(?=\\s*,?\\s*(?:at|to|is|was|…)\\b)` lookahead from
        `_CEILING_VALUE_ANAPHOR` and every row goes silent.
        """
        demand = "Thirty-five people need access to the Acme licence."
        lost = []
        for tail in self.NOT_A_BACK_REFERENCE:
            ceiling = f"The Acme licence has 30 seats reserved as the ceiling. {tail}"
            if check_pair(ceiling, demand, constraints=[self.CAP]) is None:
                lost.append(tail)
        assert lost == [], f"an unrelated value noun silenced a real 35 > 30: {lost}"

    def test_the_tier1_ambiguity_is_a_pinned_fail_closed_residual(self) -> None:
        """⛔ `the number of <X>` CANNOT BE RESOLVED LEXICALLY, AND IT FAILS CLOSED (P0 boundary).

        `number` is TIER-1 vocabulary — the original base words, left UNANCHORED because
        `the number at 20` and `the number of licences at 20` genuinely ARE the marker's value.
        The cost is that an UNRELATED `the number of sites is 7` is also read as a back-reference
        and refuses the ceiling. That is the fail-closed direction (a ceiling not read, never a
        fabricated one), and anchoring tier-1 as well was measured at 18 FABRICATED spellings —
        the worse direction. Pinned so a future change to the tier split has to face both sides.
        """
        demand = "Thirty-five people need access to the Acme licence."
        # The real back-reference IS read (this is what tier-1 buys).
        assert check_pair(
            "The Acme licence has 8 seats reserved as the ceiling on headcount. "
            "The contract sets the number of licences at 20.",
            "Twelve people need access to the Acme licence.",
            constraints=[self.CAP20]) is None
        # …and the unrelated one is refused, fail-closed. If this ever starts firing, the tier-1
        # anchor got smarter — delete this pin and widen `NOT_A_BACK_REFERENCE`.
        assert check_pair(
            "The Acme licence has 30 seats reserved as the ceiling. The number of sites is 7.",
            demand, constraints=[self.CAP]) is None

    def test_a_real_back_reference_still_states_the_ceiling(self) -> None:
        """…and the narrowing did not break the back-reference it exists for (P1 companion).

        The lookahead applies to the `the <value noun>` arm ONLY. A pronoun needs no complement,
        so `Its maximum is 20` must still carry the value — and a bare `the bound at 20` must too.
        """
        demand = "Twelve people need access to the Acme licence."
        for tail in ("It is 20.", "Its maximum is 20.", "The contract sets the same at 20.",
                     "The contract sets the ceiling at 20.", "The bound is 20."):
            ceiling = f"The Acme licence has 8 seats reserved as the ceiling on headcount. {tail}"
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                f"a real back-reference stopped carrying its value: {ceiling!r}")

    #: Back-references that insert ONE word between `the` and the value noun — a possessive or an
    #: attributive. #15045 handoff, P1: the anaphor required the noun to follow `the` ADJACENTLY,
    #: so a single inserted word defeated it and the smaller figure was promoted. Every row below
    #: was SILENT at base `de39a8bba55` and minted `12 > 8` on a sentence stating 20.
    ONE_WORD_BEFORE_THE_NOUN = (
        "The contract sets the licence ceiling at 20.",
        "The contract's ceiling is 20.",
        "The vendor's cap is 20.",
        "The contracted level is 20.",
        "The agreed total is 20.",
        "The licence's maximum is 20.",
    )

    def test_one_attributive_word_does_not_defeat_the_back_reference(self) -> None:
        """⛔ ONE INSERTED WORD MUST NOT DEFEAT THE ANAPHOR (P1).

        `\\bthe\\s+ceiling\\b` was adjacency-bound, so `the contract's ceiling`, `the licence
        ceiling` and `The contracted level` all read as NO back-reference and the allocation was
        promoted to a capacity on text that states 20.

        ⛔ MUTANT: remove the `(?:\\w+(?:'s)?\\s+)?` modifier from `_CEILING_VALUE_ANAPHOR` and
        every row mints `12 > 8`.
        """
        demand = "Twelve people need access to the Acme licence."
        for tail in self.ONE_WORD_BEFORE_THE_NOUN:
            ceiling = (f"The Acme licence has 8 seats reserved as the ceiling on headcount. {tail}")
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                f"one attributive word defeated the back-reference and the allocation became a "
                f"capacity: {ceiling!r}")

    def test_a_second_attributive_word_is_a_different_phrase(self) -> None:
        """…and the allowance is ONE word, not a phrase (P0 companion).

        `the total cost of the rollout` and `the level of support` name a DIFFERENT quantity, so
        they must not be read as back-references — that was the P1 in the opposite direction.
        """
        demand = "Thirty-five people need access to the Acme licence."
        for tail in ("The total cost of the rollout is 5000 dollars.",
                     "The level of support is 3 tiers.",
                     "The value of the contract is 9000 dollars.",
                     "The count of sites is 5."):
            ceiling = f"The Acme licence has 30 seats reserved as the ceiling. {tail}"
            assert check_pair(ceiling, demand, constraints=[self.CAP]) is not None, (
                f"a phrase naming another quantity silenced a real 35 > 30: {ceiling!r}")

    #: Possessives and MULTI-WORD attributives before the value noun, including the U+2019
    #: apostrophe that extracted/OCR text actually produces, hyphenated compounds and abbreviation
    #: possessives. #15045 review, P0: the first cut admitted exactly ONE ASCII-possessive word, so
    #: every other shape fell through and `8` became the capacity on text that states 20. All
    #: silent at base `de39a8bba55`.
    POSSESSIVE_AND_MULTIWORD = (
        "The contract\u2019s ceiling is 20.",
        "The vendor\u2019s cap is 20.",
        "The contract's ceiling is 20.",
        "The Acme contract's ceiling is 20.",
        "The agreed annual total is 20.",
        "The per-seat cap is 20.",
        "The co.'s cap is 20.",
        "The contract's (revised) ceiling is 20.",
        "The vendor\u2019s ceiling of 20 seats applies.",
    )

    def test_a_possessive_or_multi_word_back_reference_is_still_read(self) -> None:
        """⛔ THE ATTRIBUTIVE RUN IS OPEN, NOT CAPPED AT ONE WORD (P0).

        The one-word cap was wrong twice: it left two-word attributives and the U+2019 possessive
        fabricating, and it was never what rejected `the total cost of the rollout` — the ANCHOR
        is (`total` must lead to `is/at/to`). Widening the run to hyphens, abbreviations and
        parentheses keeps that negative control firing (pinned in the companion test below).

        ⛔ MUTANT: restore the single-word form `(?:\\w+(?:'s)?\\s+)?` and these rows mint `12 > 8`.
        ⚠️ RESIDUAL: a hyphenated COMPOUND whose noun is the second element
        (`The licence-ceiling is 20.`) is read as one token by the prefix and is not matched.
        """
        demand = "Twelve people need access to the Acme licence."
        for tail in self.POSSESSIVE_AND_MULTIWORD:
            ceiling = f"The Acme licence has 8 seats reserved as the ceiling on headcount. {tail}"
            assert check_pair(ceiling, demand, constraints=[self.CAP20]) is None, (
                f"a possessive or multi-word back-reference was not read, so the allocation "
                f"became a capacity: {ceiling!r}")


class TestASingleValuedSlotIsNotATwoValueStore:
    """The packs declare a relation's `cardinality`; until this change nothing read it,
    so "Priya owns the account" and "Marcus owns the account" both landed as edges and a
    disagreement looked exactly like two independent facts."""

    @staticmethod
    def _edge(dst_id: str, dst_name: str):
        from tortoise.relation_write import RELATION_STRUCTURAL, RelationEdge

        return RelationEdge(
            src_id="acc", dst_id=dst_id, predicate="ownedBy",
            write_path=RELATION_STRUCTURAL, declared_by=None,
            stated_predicate="owns", src_name="Acme account", dst_name=dst_name)

    def test_a_second_owner_is_refused_and_named(self) -> None:
        from tortoise.relation_write import _single_valued_violations

        kept, drops = _single_valued_violations(
            [self._edge("priya", "Priya"), self._edge("marcus", "Marcus")], [])
        assert len(kept) == 1 and kept[0].dst_name == "Priya"
        assert len(drops) == 1
        # ⛔ refused, NAMED, and explained — never a silent replace and never a
        # conflict edge between the two PEOPLE, who both exist.
        assert "ownedBy" in drops[0].reason and "many_to_one" in drops[0].reason
        assert "DISAGREEMENT" in drops[0].reason

    def test_the_same_owner_twice_is_not_a_violation(self) -> None:
        from tortoise.relation_write import _single_valued_violations

        kept, drops = _single_valued_violations(
            [self._edge("priya", "Priya"), self._edge("priya", "Priya")], [])
        assert len(kept) == 2 and drops == []

    def test_a_many_valued_relation_is_untouched(self) -> None:
        """`hasPart` is declared one_to_many — a parent really can have many parts, and a
        guard that refused the second one would delete true facts."""
        from tortoise.relation_write import (
            RELATION_STRUCTURAL,
            RelationEdge,
            _single_valued_violations,
        )

        def part(dst: str):
            return RelationEdge(
                src_id="epic", dst_id=dst, predicate="hasPart",
                write_path=RELATION_STRUCTURAL, declared_by=None,
                stated_predicate="hasPart", src_name="Epic", dst_name=dst)

        kept, drops = _single_valued_violations([part("a"), part("b")], [])
        assert len(kept) == 2 and drops == []

    def test_conflicting_declarations_abstain_in_BOTH_orders(self, monkeypatch) -> None:
        """⛔ The shipped packs declare `addresses` twice with DIFFERENT cardinalities
        (`dev:epic -> core:goal many_to_many`, `dev:indicator -> core:goal many_to_one`).
        A guard that collapsed declarations into one map per predicate let registry ORDER
        decide — and a permutation of the same list then dropped a true many-valued edge.
        Two declarations disagreeing is a question this guard cannot answer."""
        from tortoise import declared_relations as dr
        from tortoise.relation_write import _single_valued_violations

        # ⛔ the predicate must be the one the EDGES carry, or the declaration never
        # matches and the test asserts nothing (the first version of this test named a
        # different verb and passed against the very defect it was written for).
        def decl(card: str):
            return dr.RelationDeclaration(predicate="ownedBy", cardinality=card)

        for order in ((decl("many_to_many"), decl("many_to_one")),
                      (decl("many_to_one"), decl("many_to_many"))):
            monkeypatch.setattr(dr, "declared_relations",
                                lambda *a, _o=order, **k: list(_o))
            kept, drops = _single_valued_violations(
                [self._edge("priya", "Priya"), self._edge("marcus", "Marcus")], [])
            assert len(kept) == 2 and drops == [], (
                f"a disagreeing catalog dropped an edge in order {[d.cardinality for d in order]}")

    def test_the_verdict_survives_a_shuffled_catalog(self, monkeypatch) -> None:
        """The rule must not depend on the order the registry happens to emit.

        ⛔ DRIVEN THROUGH `addresses`, not `ownedBy`: the real catalog declares `ownedBy`
        ONCE, so shuffling it could never change an `ownedBy` verdict and the first
        version of this pin was green-only. `addresses` is the predicate the packs
        declare TWICE with different cardinalities, which is the shape that made the
        original per-predicate collapse order-dependent.
        """
        import random

        from tortoise import declared_relations as dr
        from tortoise.relation_write import _single_valued_violations

        catalog = list(dr.declared_relations() or ())
        # ⛔ the subject-guard must check the SHAPE the pin depends on — two declarations
        # for `addresses` with DIFFERENT cardinalities — not merely that the verb exists
        # (`addresses` appears 8 times, 6 of them with no cardinality at all).
        pairs = {(r.from_kind, r.to_kind, r.cardinality) for r in catalog
                 if r.predicate == "addresses" and r.cardinality}
        assert ("dev:epic", "core:goal", "many_to_many") in pairs, (
            f"the catalog no longer declares `addresses` many_to_many for dev:epic -> "
            f"core:goal — this pin's subject is gone: {sorted(pairs)}")
        index = {"Epic": [("e1", "dev:epic")],
                 "Goal One": [("g1", "core:goal")], "Goal Two": [("g2", "core:goal")]}
        # ⛔ TWO DIFFERENT TARGETS. The first version of this pin used the SAME edge
        # twice, so no single-valued rule could drop one and the pin was green under
        # every mutation, including a constant `return "many_to_one"`.
        edges = [self._address_edge("e1", "g1"), self._address_edge("e1", "g2")]
        rng = random.Random(14924)
        verdicts = set()
        for _ in range(20):
            rng.shuffle(catalog)
            monkeypatch.setattr(dr, "declared_relations", lambda *a, _c=catalog, **k: list(_c))
            kept, drops = _single_valued_violations(list(edges), [], index)
            verdicts.add((len(kept), len(drops)))
        assert verdicts == {(2, 0)}, f"order changed the verdict: {verdicts}"

    @staticmethod
    def _address_edge(src_id: str, dst_id: str):
        from tortoise.relation_write import RELATION_STRUCTURAL, RelationEdge

        return RelationEdge(src_id=src_id, dst_id=dst_id, predicate="addresses",
                            write_path=RELATION_STRUCTURAL, declared_by=None,
                            stated_predicate="addresses", src_name=src_id,
                            dst_name=dst_id)

    def test_the_REAL_entry_point_refuses_a_second_value(self) -> None:
        """⛔ THROUGH `plan_relation_edges`, not the helper. Deleting the guard's call
        from `plan_relation_edges` — i.e. restoring the pre-fix state where nothing read
        the declared cardinality — left the whole suite green, because every other pin
        calls `_single_valued_violations` by hand."""
        from tortoise.relation_write import plan_relation_edges

        entity_index = {"Acme account": [("acc", "core:goal")],
                        "Priya": [("priya", "Subject")],
                        "Marcus": [("marcus", "Subject")]}
        relations = [
            {"src": "Acme account", "dst": "Priya", "predicate": "ownedBy"},
            {"src": "Acme account", "dst": "Marcus", "predicate": "ownedBy"},
        ]
        edges, drops = plan_relation_edges(relations, entity_index)
        owned = [e for e in edges if e.predicate == "ownedBy"]
        assert len(owned) == 1, [e.predicate for e in edges]
        assert any("DISAGREEMENT" in d.reason and "many_to_one" in d.reason for d in drops), (
            [d.reason for d in drops])

    def test_one_to_one_guards_the_TARGET_end_too(self, monkeypatch) -> None:
        """⛔ An `elif` chain that claimed `one_to_one` in the source branch left the
        target end unguarded — measured, and green for a whole review round because no
        pack declares `one_to_one` today."""
        from tortoise import declared_relations as dr
        from tortoise.relation_write import (
            RELATION_STRUCTURAL,
            RelationEdge,
            _single_valued_violations,
        )

        monkeypatch.setattr(
            dr, "declared_relations",
            lambda *a, **k: [dr.RelationDeclaration(predicate="ownedBy",
                                                    cardinality="one_to_one")])

        def edge(src: str, dst: str):
            return RelationEdge(src_id=src, dst_id=dst, predicate="ownedBy",
                                write_path=RELATION_STRUCTURAL, declared_by=None,
                                stated_predicate="ownedBy", src_name=src, dst_name=dst)

        # two sources into ONE target: the TARGET end is the violation
        kept, drops = _single_valued_violations([edge("a", "x"), edge("b", "x")], [])
        assert len(kept) == 1 and len(drops) == 1, "the target end was not guarded"
        # two targets from ONE source: the SOURCE end is the violation
        kept, drops = _single_valued_violations([edge("a", "x"), edge("a", "y")], [])
        assert len(kept) == 1 and len(drops) == 1, "the source end was not guarded"

    def test_the_kind_pair_decides_which_declaration_applies(self, monkeypatch) -> None:
        """One verb's rule must not be applied to every pair that shares the verb: the
        same predicate is `many_to_many` between one kind pair and `many_to_one` between
        another, and only the matching declaration may speak."""
        from tortoise import declared_relations as dr
        from tortoise.relation_write import (
            RELATION_STRUCTURAL,
            RelationEdge,
            _single_valued_violations,
        )

        monkeypatch.setattr(dr, "declared_relations", lambda *a, **k: [
            dr.RelationDeclaration(predicate="addresses", from_kind="dev:epic",
                                   to_kind="core:goal", cardinality="many_to_many"),
            dr.RelationDeclaration(predicate="addresses", from_kind="dev:indicator",
                                   to_kind="core:goal", cardinality="many_to_one")])

        def edge(src: str, src_kind: str, dst: str):
            return RelationEdge(src_id=src, dst_id=dst, predicate="addresses",
                                write_path=RELATION_STRUCTURAL, declared_by=None,
                                stated_predicate="addresses", src_name=src, dst_name=dst)

        index = {"Epic One": [("e1", "dev:epic")], "Epic Two": [("e2", "dev:epic")],
                 "Indicator": [("i1", "dev:indicator")],
                 "Goal": [("g1", "core:goal")], "Goal Two": [("g2", "core:goal")]}

        # two EPICS into one goal: many_to_many, so BOTH stand
        kept, drops = _single_valued_violations(
            [edge("e1", "dev:epic", "g1"), edge("e2", "dev:epic", "g1")], [], index)
        assert len(kept) == 2 and drops == [], "a many_to_many pair was narrowed"

        # the INDICATOR's own rule is many_to_one: a second goal for it is a violation
        kept, drops = _single_valued_violations(
            [edge("i1", "dev:indicator", "g1"), edge("i1", "dev:indicator", "g2")], [], index)
        assert len(kept) == 1 and len(drops) == 1, "the kind-pair rule did not apply"
        assert "many_to_one" in drops[0].reason

    def test_two_IMPL_verbs_out_of_one_source_are_not_one_slot(self) -> None:
        """⛔ THE MECHANISM IS NOT THE RELATION (#15075 review, P1).

        On the DIRECT arm `create_direct_edge` writes `predicate="IMPL"` and the story's
        verb rides `stated_predicate` alone. Keying the single-valued slot on
        `edge.predicate` therefore gave EVERY IMPL-bound verb out of one source ONE slot,
        so two independent true facts collapsed into a disagreement — and the refusal
        named a declaration that does not exist ("the packs declare 'IMPL' many_to_one").

        `protects` and `producedBy` are two rows of `packs/venture/manifest.yaml`
        (`venture:asset → venture:program`, both `mechanism: IMPL`, both `many_to_one`),
        so neither is in `_VALID_EDGE_PREDICATES` and both take the direct arm.

        ⛔ MUTANT: key the slot on `edge.predicate` again — the second edge is dropped
        with a DISAGREEMENT against the first, and the reason names 'IMPL'.
        """
        from tortoise.relation_write import plan_relation_edges

        index = {"Asset A": [("a1", "venture:asset")],
                 "Program P": [("p1", "venture:program")],
                 "Program Q": [("q1", "venture:program")]}
        edges, drops = plan_relation_edges([
            {"src": "Asset A", "dst": "Program P", "predicate": "protects"},
            {"src": "Asset A", "dst": "Program Q", "predicate": "producedBy"},
        ], index)
        assert [(e.stated_predicate, e.dst_name) for e in edges] == [
            ("protects", "Program P"), ("producedBy", "Program Q")], (
            f"two true facts out of one source were collapsed into one slot: {drops}")
        assert drops == [], [d.reason for d in drops]

    def test_the_refusal_names_the_DECLARED_verb_not_the_mechanism(self) -> None:
        """…and when a real single-valued violation DOES fire on the direct arm, the
        reason must name the pack's own relation, not the written mechanism.

        The merged review's mutation table recorded this as a gap: nothing red.
        A refusal that names `'IMPL'` sends the pack author to fix a declaration that no
        pack makes (`relation_write.py:1029-1047`, round-14 note), which is the same
        false-record failure the guard exists to remove.

        ⛔ MUTANT: render the reason from `edge.predicate` — `'IMPL'` appears and
        `'protects'` does not.
        """
        from tortoise.relation_write import plan_relation_edges

        index = {"Asset A": [("a1", "venture:asset")],
                 "Program P": [("p1", "venture:program")],
                 "Program Q": [("q1", "venture:program")]}
        edges, drops = plan_relation_edges([
            {"src": "Asset A", "dst": "Program P", "predicate": "protects"},
            {"src": "Asset A", "dst": "Program Q", "predicate": "protects"},
        ], index)
        assert len(edges) == 1 and len(drops) == 1, (
            f"a genuine second value of one IMPL verb must still be refused: "
            f"{[e.dst_name for e in edges]}")
        reason = drops[0].reason
        assert "'protects'" in reason and "many_to_one" in reason, reason
        assert "IMPL" not in reason, (
            f"the refusal names the WRITTEN mechanism instead of the pack's relation, so "
            f"it sends the reader to a declaration made by no pack: {reason!r}")

    def test_an_edge_no_declaration_covers_cannot_be_the_first_that_refuses(
            self, monkeypatch) -> None:
        """⛔ ONLY A GUARDED EDGE MAY OCCUPY A SLOT (#15075 review, P1).

        Every kept edge used to be registered in `seen_src`/`seen_dst`, including ones
        no declaration spoke about (`many_to_many`, or a kind pair the catalog does not
        cover). Such an edge then became the `first` that a LATER, genuinely
        single-valued edge was said to DISAGREE with — a conflict invented against an
        edge that carries no rule at all.

        ⛔ MUTANT: register unconditionally — the second (covered) edge is refused, and
        the reason claims a disagreement with the first, which no declaration reaches.
        """
        from tortoise import declared_relations as dr
        from tortoise.relation_write import (
            RELATION_STRUCTURAL,
            RelationEdge,
            _single_valued_violations,
        )

        # ONE declaration, for ONE kind pair: `core:account -> core:subject`.
        monkeypatch.setattr(dr, "declared_relations", lambda *a, **k: [
            dr.RelationDeclaration(predicate="ownedBy", from_kind="core:account",
                                   to_kind="core:subject", cardinality="many_to_one")])

        def edge(dst: str, dst_name: str):
            return RelationEdge(src_id="acc", dst_id=dst, predicate="ownedBy",
                                write_path=RELATION_STRUCTURAL, declared_by=None,
                                stated_predicate="ownedBy", src_name="Acme account",
                                dst_name=dst_name)

        index = {"Acme account": [("acc", "core:account")],
                 "Goal": [("g1", "core:goal")],
                 "Priya": [("priya", "core:subject")]}
        # The FIRST edge goes to a kind the declaration does not cover, so this guard has
        # NO answer for it; the SECOND is the one the declaration really constrains.
        kept, drops = _single_valued_violations(
            [edge("g1", "Goal"), edge("priya", "Priya")], [], index)
        assert len(kept) == 2 and drops == [], (
            f"an edge no declaration covers occupied the slot and refused a true one: "
            f"{[d.reason for d in drops]}")

    def test_a_refusal_names_the_folded_meaning_the_edge_was_carrying(self) -> None:
        """⛔ A GUARD REFUSAL MUST ACCOUNT FOR EVERY MEANING IT LOSES (#15075 review, P2).

        The cardinality guard runs AFTER planning, and planning has already folded a
        second stated verb of the same pair onto the kept edge (`_fold_onto`). The guard
        named only the STATED verb and `continue`d, so the folded verb appeared in no edge
        and in no drop row: `written + dropped + folded` recounted the stated population
        as 3 → 2, on the arm the ACCOUNTING docstring promises reconciles.

        Reached with SHIPPED pack data, no graph: `packs/venture/manifest.yaml` declares
        `protects` and `producedBy` both `venture:asset → venture:program`, both
        `many_to_one`, and neither is a structural predicate — so both take the direct
        arm, where they share one `(IMPL, src, dst)` identity and the second FOLDS onto
        the first, which is then the edge the guard refuses.

        ⛔ MUTANTS: (a) drop the `_folded_meaning_drops` call in the guard's refusal arm —
        `producedBy` is named nowhere and the three statements reconcile as 2; (b) name
        the folded verb but let it stay in a landed edge — impossible here, the carrier is
        refused, which is why the drop row is the only place the meaning can be counted.
        """
        from tortoise.relation_write import plan_relation_edges

        index = {"Asset A": [("a1", "venture:asset")],
                 "Program P": [("p1", "venture:program")],
                 "Program Q": [("q1", "venture:program")]}
        edges, drops = plan_relation_edges([
            {"src": "Asset A", "dst": "Program P", "predicate": "protects"},
            # refused by the guard: a second program for one asset, many_to_one
            {"src": "Asset A", "dst": "Program Q", "predicate": "protects"},
            # folded onto THAT refused edge at planning time
            {"src": "Asset A", "dst": "Program Q", "predicate": "producedBy"},
        ], index)

        assert [(e.stated_predicate, e.dst_name) for e in edges] == [
            ("protects", "Program P")], f"a second value landed: {edges}"
        named = [d.predicate for d in drops]
        assert sorted(named) == ["producedBy", "protects"], (
            f"a meaning the refused edge was carrying went nowhere: drops={named}")
        # the DISAGREEMENT row, and the fold-loss row beside it
        assert "DISAGREEMENT" in drops[0].reason, drops[0].reason
        assert drops[1].predicate == "producedBy", (
            f"the fold-loss row must name the LOST MEANING as its predicate "
            f"(that is the field `folded` is reconciled against): {drops[1]!r}")
        assert "protects" in drops[1].reason, (
            f"the fold-loss row must name the carrier it rode: {drops[1].reason!r}")
        # ⛔ THE INVARIANT ITSELF: three stated relations, three accounted outcomes.
        assert len(edges) + len(drops) == 3, (
            f"written+dropped does not reconcile with the stated population: "
            f"written={len(edges)} dropped={len(drops)}")

    def test_one_to_many_guards_the_TARGET_end(self, monkeypatch) -> None:
        """⛔ `one_to_many` IS A LIVE, SHIPPED RULE AND HAD NO PIN (#15075 review, P3).

        `guard_dst = card in ("one_to_many", "one_to_one")` — only the `one_to_one` half
        was pinned, so mutating the tuple to `("one_to_one",)` left every test in this
        class green while the target-end guard on four shipped relations
        (`decomposesInto`, `hasPart`, `contains`, `funds`) stopped refusing. A second epic
        claiming the same issue is refused by this branch today; deleting it reds nothing
        without this pin.

        The other half is asserted too, because the asymmetry IS the rule: `one_to_many`
        lets the SOURCE reach many targets (a parent really can have many parts) and
        constrains only the TARGET.

        ⛔ MUTANT: `guard_dst = card in ("one_to_one",)` — both `one_to_many` cases keep 2.
        """
        from tortoise import declared_relations as dr
        from tortoise.relation_write import (
            RELATION_STRUCTURAL,
            RelationEdge,
            _single_valued_violations,
        )

        # the shipped shape: `packs/dev/manifest.yaml:147` declares
        # `decomposesInto: dev:epic -> dev:issue` one_to_many
        monkeypatch.setattr(
            dr, "declared_relations",
            lambda *a, **k: [dr.RelationDeclaration(
                predicate="decomposesInto", cardinality="one_to_many")])

        def edge(src: str, dst: str):
            return RelationEdge(src_id=src, dst_id=dst, predicate="decomposesInto",
                                write_path=RELATION_STRUCTURAL, declared_by=None,
                                stated_predicate="decomposesInto",
                                src_name=src, dst_name=dst)

        # two SOURCES into ONE target: each issue has one epic, so the TARGET end refuses
        kept, drops = _single_valued_violations(
            [edge("e1", "i1"), edge("e2", "i1")], [])
        assert len(kept) == 1 and len(drops) == 1, (
            f"the one_to_many TARGET end is unguarded: kept={[e.src_id for e in kept]}")
        assert "one_to_many" in drops[0].reason, (
            f"the refusal must name the pack's rule: {drops[0].reason!r}")

        # one SOURCE into MANY targets: still legal — the source end is not guarded
        kept, drops = _single_valued_violations(
            [edge("e1", "i1"), edge("e1", "i2")], [])
        assert len(kept) == 2 and drops == [], (
            f"one_to_many narrowed the SOURCE end and deleted true facts: "
            f"{[d.reason for d in drops]}")


class TestTheStateChannelIsWiredEndToEnd:
    """⛔ The first version of this change emitted `supersede_pairs` from the dispatch and
    read `embed_list["supersede_pairs"]` in the payload builder — with NO HOP BETWEEN
    THEM. A state change wrote no NAND (correct) and no CORRECTS (wrong), dropped with no
    warning: strictly worse than before. Both halves are pinned here."""

    def test_the_dispatch_output_is_merged_onto_the_capture_batch(self) -> None:
        """⛔ PARSED, NOT GREPPED — the same rule this file already pins at
        `test_extract_session_v2_actually_calls_the_veto` (#14978 round 21 finding 4).

        This pin first asserted on `inspect.getsource(extractor_v2)` CONTAINING two
        strings, and `getsource` returns the COMMENTS too — so the exact mutation the
        pin exists to catch (comment the hop out, or leave the literal in a note about
        it) satisfied it, and a commented-out hop read as a live one. Both halves are
        now read from the AST: the STORE from `extract_session_v2`'s body, the CONSUMER
        from the call graph of `execute_embed`.
        """
        import inspect
        import textwrap

        from tortoise import extractor_v2

        producer = textwrap.dedent(inspect.getsource(extractor_v2.extract_session_v2))
        assert ("complete_list", "supersede_pairs") in _assigned_subscript_keys(
            producer), (
            "the merge hop is missing — the dispatch decides on content and the payload "
            "builder reads the merged list, so without it the channel is dead")

        consumer = textwrap.dedent(inspect.getsource(extractor_v2.execute_embed))
        assert "_resolve_dispatch_supersessions" in _live_call_names(consumer), (
            "nothing CALLS the resolution in the payload builder — the channel is dead "
            "even with the merge hop present")

        # ⛔ NON-VACUITY on the one shape a text pin cannot see: a COMMENTED-OUT hop.
        assert ("complete_list", "supersede_pairs") not in _assigned_subscript_keys(
            textwrap.dedent('''
                def dead():
                    # complete_list["supersede_pairs"] = list(
                    #     complete_list.get("supersede_pairs") or ()) + new
                    pass
            ''')), "a commented-out hop satisfied the detector"
        assert "_resolve_dispatch_supersessions" not in _live_call_names(
            textwrap.dedent('''
                def dead():
                    # supersessions.extend(_resolve_dispatch_supersessions(
                    #     payload_points, pairs, seen, warnings))
                    pass
            ''')), "a commented-out call satisfied the detector"

    def test_the_payload_resolution_maps_contents_to_this_captures_points(self) -> None:
        from tortoise.extractor_v2 import _resolve_dispatch_supersessions

        points = [{"id": "pt_old", "content": "The office is in Lisbon."},
                  {"id": "pt_new", "content": "We moved the office to Porto."}]
        pairs = [{"superseded_content": "The office is in Lisbon.",
                  "supersedes_by_content": "We moved the office to Porto.",
                  "reason": "state change"}]
        warnings: list[str] = []
        records = _resolve_dispatch_supersessions(points, pairs, set(), warnings)
        assert records == [{"superseded": "pt_old", "supersedes_by": "pt_new",
                            "evidence": "state change"}], records
        assert warnings == []

    def test_an_unresolvable_side_is_reported_and_never_minted(self) -> None:
        from tortoise.extractor_v2 import _resolve_dispatch_supersessions

        points = [{"id": "pt_old", "content": "The office is in Lisbon."}]
        pairs = [{"superseded_content": "The office is in Lisbon.",
                  "supersedes_by_content": "We moved the office to Porto."}]
        warnings: list[str] = []
        assert _resolve_dispatch_supersessions(points, pairs, set(), warnings) == []
        assert warnings and "could not be resolved" in warnings[0]

class TestAConstraintDerivedNANDFinallyNamesItsConstraintInTheGraph:
    """Class (d) is defined as *must record WHICH constraint*, and the operator's
    `label` is the only graph-visible slot for it. Without this the audit could not
    credit a correct constraint-derived NAND from the graph at all."""

    def test_the_operator_row_carries_the_constraint_label(self) -> None:
        from tortoise.connection_dispatch import dispatch_connections

        batch = {"points": [
            {"content": "Fund A takes 60% of the 2027 budget.",
             "about_entities": ["2027 budget"]},
            {"content": "Fund B takes 70% of the 2027 budget.",
             "about_entities": ["2027 budget"]},
        ], "events": [], "entities": [{"name": "2027 budget", "kind": ""}],
            "operators": [], "relations": []}
        out = dispatch_connections(batch)
        nands = [o for o in out["operators"] if o["op_type"] == "NAND"]
        assert len(nands) == 1, out["operators"]
        assert nands[0]["label"] == "constraint:implicit:share_of_one_whole"
        # ⛔ a STATED contradiction carries NO label — the write key stays as it was for
        # every row that is not constraint-derived. (The first version of this line
        # compared two constants and could never fail.)
        stated = {"points": [
            {"content": "The battery is replaceable.", "about_entities": ["battery"]},
            {"content": "The battery is not replaceable.",
             "about_entities": ["battery"]},
        ], "events": [], "entities": [{"name": "battery", "kind": ""}],
            "operators": [], "relations": []}
        stated_nands = [o for o in dispatch_connections(stated)["operators"]
                        if o["op_type"] == "NAND"]
        assert stated_nands, "the stated contradiction did not write"
        assert "label" not in stated_nands[0], stated_nands[0]

    def test_the_scorer_reads_the_label_as_class_d(self) -> None:
        import importlib.util
        from pathlib import Path

        path = (Path(__file__).resolve().parent.parent
                / "docs/evidence/14911-layered-eval/score_tiers.py")
        spec = importlib.util.spec_from_file_location("score_tiers_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert module._constraint_label(
            {"label": "constraint:implicit:share_of_one_whole"}) == \
            "implicit:share_of_one_whole"
        assert module._constraint_label({"label": ""}) == ""
        assert module._constraint_label({}) == ""
        # ⛔ A FORGED ID EARNS NOTHING. The write door cannot tell a real constraint id
        # from an invented one (it has no access to the batch's rule set), so the SCORER
        # is what closes the forgery: only an id the engine can actually produce is
        # credited. Without this pin, reverting `_known_constraint_ids` re-opens it
        # silently.
        assert module._constraint_label({"label": "constraint:fake"}) == ""
        assert module._constraint_label(
            {"label": "constraint:implicit:share_of_one_whole-ish"}) == ""

    def test_the_marker_must_be_on_the_REPLACING_side(self) -> None:
        """⛔ DIRECTION IS EVIDENCE, NOT LIST ORDER. Searching both sides for the marker
        made "b replaces a" positional: with the marker only on the FIRST statement the
        pair still recorded a supersession, the evidence sentence said "the second … carries
        …" (false), and the record closed the interval the wrong way — the FRESH value
        marked superseded and the STALE one left live. No downstream guard can see that
        (both points share one session window)."""
        from tortoise.connection_dispatch import dispatch_connections

        def pairs(first: str, second: str) -> list:
            batch = {"points": [
                {"content": first, "about_entities": ["office"]},
                {"content": second, "about_entities": ["office"]},
            ], "events": [], "entities": [{"name": "office", "kind": ""}],
                "operators": [], "relations": []}
            return dispatch_connections(batch)["supersede_pairs"]

        assert len(pairs("The office is in Lisbon.",
                         "We moved the office to Porto.")) == 1
        assert pairs("We moved the office to Porto.",
                     "The office is in Lisbon.") == []

class TestAStateChangeSupersedesAndIsNotANAND:
    """#14924 owner ruling — *logic contradicts, state supersedes*. "The office is in
    Lisbon" then "we moved to Porto" leaves the first TRUE and stops it being the
    CURRENT value, so a NAND there drags a claim nobody refuted."""

    @staticmethod
    def _batch(old: str, new: str) -> dict:
        return {"points": [
            {"content": old, "about_entities": ["office"]},
            {"content": new, "about_entities": ["office"]},
        ], "events": [], "entities": [{"name": "office", "kind": ""}],
            "operators": [], "relations": []}

    def test_a_change_marker_supersedes_and_writes_no_nand(self) -> None:
        from tortoise.connection_dispatch import dispatch_connections

        out = dispatch_connections(self._batch(
            "The office is in Lisbon.", "We moved the office to Porto."))
        assert len(out["supersede_pairs"]) == 1, out["supersede_pairs"]
        assert out["supersede_pairs"][0]["superseded_content"].startswith("The office")
        assert [op for op in out["operators"] if op["op_type"] == "NAND"] == []
        assert out["stats"]["bands"]["nand"]["supersede"] == 1

    def test_two_values_with_no_change_marker_are_NOT_a_replacement(self) -> None:
        """Arrival order is never an argument: without a marker the pair is a plain
        disagreement about one value, which is a conflict — and the token band decides
        that, not the state leg."""
        from tortoise.connection_dispatch import dispatch_connections

        out = dispatch_connections(self._batch(
            "The office is in Lisbon.", "The office is in Porto."))
        assert out["supersede_pairs"] == []

    def test_a_different_author_cannot_replace(self) -> None:
        """⛔ Inside one capture every assertion shares a source. Where the caller KNOWS
        the two sides come from different sources, the state leg must stay silent: two
        sources disagreeing is a conflict, never a replacement."""
        from tortoise.connection_dispatch import nand_candidates, triage_pairs

        batch = self._batch("The office is in Lisbon.", "We moved the office to Porto.")

        def decider(items):
            return {items[0][0]: "neutral"}, {}

        scopes = nand_candidates(batch, batch["entities"])
        for scope in scopes:
            scope["same_author"] = False
        verdicts, _ = triage_pairs(scopes, decider=decider)
        assert all(v["verdict"] != "supersedes" for v in verdicts), verdicts

    def test_the_supersession_record_carries_the_reason(self) -> None:
        from tortoise.connection_dispatch import NLI_SUPERSEDE, nand_candidates, triage_pairs

        batch = self._batch("The office is in Lisbon.", "We moved the office to Porto.")
        verdicts, _ = triage_pairs(nand_candidates(batch, batch["entities"]),
                                   decider=lambda items: ({items[0][0]: "neutral"}, {}))
        assert verdicts[0]["verdict"] == NLI_SUPERSEDE
        assert "STATE CHANGE" in verdicts[0]["evidence"]
        assert verdicts[0]["band"] == "change"

    def test_a_genuine_denial_outranks_a_change_word(self) -> None:
        """⛔ ORDERING PIN. The state leg was first placed BEFORE the stated-denial band,
        and it turned a genuine reversal (*"retries 5xx"* / *"no longer retries 5xx"*)
        into a supersession — a real contradiction downgraded because the sentence also
        carried a change word. A denial is evidence; the state leg is an inference."""
        from tortoise.connection_dispatch import NLI_CONTRADICTION, nand_candidates, triage_pairs

        batch = {"points": [
            {"content": "The retry policy retries 5xx responses.",
             "about_entities": ["retry policy"]},
            {"content": "The retry policy no longer retries 5xx responses.",
             "about_entities": ["retry policy"]},
        ], "events": [], "entities": [{"name": "retry policy", "kind": ""}]}
        verdicts, _ = triage_pairs(nand_candidates(batch, batch["entities"]))
        assert verdicts[0]["verdict"] == NLI_CONTRADICTION, verdicts[0]


class TestAContinuityAssertionIsEvidence:
    """#15630 — a change marker INSIDE a claim that asserts no change is not a state
    change.

    *"The support target is 24 hours for all tiers"* / *"…is unchanged in substance but
    now also covers enterprise accounts"*: the second statement's own subject is that
    nothing was replaced, and the only reason the pre-fix leg read it as a replacement
    was the token ``now`` — which scopes over an ADDITION beside the continuity
    assertion, not over a new value. The harm is not a missing label: a supersession
    closes the earlier claim's interval and marks it stale, so a false one records a
    replacement the statement explicitly denies.

    ⛔ The state leg refuses a continuity cue for the same reason it already refuses a
    negation cue — a denial is EVIDENCE, the leg is an INFERENCE — and the refusal is
    decisive: nothing is written.
    """

    @staticmethod
    def _batch(old: str, new: str) -> dict:
        return {"points": [
            {"content": old, "about_entities": ["support"]},
            {"content": new, "about_entities": ["support"]},
        ], "events": [], "entities": [{"name": "support", "kind": ""}],
            "operators": [], "relations": []}

    @staticmethod
    def _verdict(old: str, new: str, **kwargs):
        from tortoise.connection_dispatch import question_scope, triage_pairs

        batch = TestAContinuityAssertionIsEvidence._batch(old, new)
        verdicts, _ = triage_pairs(question_scope(batch, batch["entities"]), **kwargs)
        return verdicts[0]

    def test_a_change_marker_inside_a_continuity_assertion_supersedes_nothing(self) -> None:
        """The exact reported pair. ⛔ DISCRIMINATING TWIN INCLUDED: the same second
        statement with the continuity phrase removed DOES supersede, so this row fails
        if the pair stopped carrying its marker (a guard that would then be untested) as
        well as if the guard stopped firing.

        ⛔ The verdict assertion is `!= supersedes`, NOT `== held`: which non-writing
        label a refused pair carries (held, or neutral — "unchanged in substance" does
        agree with the earlier claim) is not the behaviour under test, and pinning one of
        them would red a better implementation of the same behaviour. For the same reason
        the record assertion accepts EITHER channel by which the refusal can be made
        attributable (the field, or the rendered evidence) rather than pinning the key.
        """
        from tortoise.connection_dispatch import (
            NLI_SUPERSEDE,
            dispatch_connections,
            writes_nand,
        )

        old = "The support target is 24 hours for all tiers."
        staying = ("The support target is unchanged in substance but now also covers "
                   "enterprise accounts.")
        changing = "The support target is now 24 hours for all tiers plus enterprise."

        verdict = self._verdict(old, staying)
        assert verdict["verdict"] != NLI_SUPERSEDE, verdict
        assert writes_nand(verdict) is False, verdict
        attributable = ("unchanged" in str(verdict.get("evidence") or "")
                        or "unchanged" in (verdict.get("continuity_refused") or ()))
        assert attributable, verdict

        # …and the pair is not merely silent: nothing replaces the first claim, and no
        # operator is written in either direction (the refused side had no dispatch-level
        # assertion before review 2 — the supersede side has one, so this closes the
        # asymmetry on the write path itself rather than only on the verdict).
        refused = dispatch_connections(self._batch(old, staying))
        assert refused["supersede_pairs"] == []
        assert [op for op in refused["operators"] if op["op_type"] == "NAND"] == []
        assert len(dispatch_connections(self._batch(old, changing))["supersede_pairs"]) == 1


    def test_the_continuity_verb_position_test_reads_the_WIDE_determiner_set(self) -> None:
        """⛔ A DETERMINER LIST THAT IS TOO NARROW MAKES A NOUN LOOK LIKE A VERB (#15652).

        Measured on `origin/main` at `c1a82665f2`: the merge published the ATTRIBUTION
        branch's source-scan determiner set under `_DETERMINERS`, re-binding the constant
        `#15645`'s continuity guard reads. `that`, `my`, `your`, `any`, `some` and `no`
        disappeared from the verb-position test, so *"the window **that** remains"* and
        *"**My** stay"* read as a continuity refusal and EVERY replacement below became
        `held` — with every suite green, no eval number moved, and `ruff` silent (a re-bound
        module constant is not flagged). These rows are the behaviour that was lost: each
        goes back to `held` the moment the set is narrowed again, which is the mutant this
        test exists to red on.
        """
        from tortoise.connection_dispatch import NLI_SUPERSEDE

        for old, new in (
                ("The support window is 24 hours.",
                 "The support window that remains is now 48 hours."),
                ("The minimum stay is 2 nights.",
                 "My stay is now 4 nights."),
                ("The minimum stay is 2 nights.",
                 "Your stay is now 4 nights."),
                ("The minimum stay is 2 nights.",
                 "Any stay is now 4 nights."),
                ("The minimum stay is 2 nights.",
                 "Some stay is now 4 nights.")):
            # ⛔ `no` is deliberately NOT a row: it is also a DENIAL cue, so
            # *"No stay is now 4 nights."* is decided by the denial arm, not by the
            # determiner list (measured: `held` on both trees) — pinning it here would
            # assert the wrong arm's behaviour.
            verdict = self._verdict(old, new)
            assert verdict["verdict"] == NLI_SUPERSEDE, (old, new, verdict)

    def test_the_cue_is_read_on_the_REPLACING_side_only(self) -> None:
        """⛔ DIRECTIONAL, like the marker. The replacing side's continuity assertion
        defeats the inference; a cue on the EARLIER side describes that value's own
        persistence up to its own time and says nothing about whether it was later
        replaced — reading both sides refused the canonical #14924 replacement to `held`
        (measured in review).

        The baseline row is the issue's own acceptance line (*"the guard must not suppress
        a real change"*). The multi-word rows pin the PHRASE arm: ``as before`` must match
        as two ADJACENT tokens, and the last row keeps ``as``/``before`` in the sentence
        apart, so a set-membership matcher reddens instead of passing as a phrase match.
        """
        from tortoise.connection_dispatch import NLI_SUPERSEDE

        # (old, new, expect_supersede) — the reason for each row rides its own comment
        for old, new, supersedes in (
                # baseline: no continuity cue anywhere — the issue's acceptance pair
                ("Support is 24 hours.", "Support is now 4 hours.", True),
                # a cue on the EARLIER side only: still a replacement
                ("Support is still 24 hours for all tiers.",
                 "Support is now 4 hours for all tiers.", True),
                # a cue on the REPLACING side, single token. ⚠️ This row is the issue's
                # acceptance case #3 and is NON-DISCRIMINATING on its own (the cue sits on
                # both sides, so even a both-sides read refuses it); what pins reach is
                # `test_every_declared_cue_reaches_the_leg`, and what pins directionality
                # is the a-side row above.
                ("The support target is unchanged in substance.",
                 "The support target remains unchanged in substance and now covers "
                 "enterprise.", False),
                # …and a MULTI-WORD cue, matched as adjacent tokens
                ("The support target is 24 hours for all tiers.",
                 "Support now covers enterprise accounts; the target is as before, "
                 "24 hours.", False),
                # …while the same two tokens APART are not the cue
                ("The support target is 24 hours for all tiers.",
                 "The target is now 8 hours, as the earlier note said before the "
                 "update.", True)):
            got = self._verdict(old, new)["verdict"] == NLI_SUPERSEDE
            assert got is supersedes, (old, new, self._verdict(old, new))

    def test_the_refusal_writes_nothing_even_when_a_model_rung_is_configured(self) -> None:
        """⛔ THE PRODUCT PATH (review, measured). `extractor_v2` calls
        `dispatch_connections(..., decider=...)`, so a refused pair must not be handed to
        the model rung: it answered `contradiction` there, which WRITES A NAND and moves
        the older claim's belief — worse than the false supersession being refused. The
        refusal is therefore decisive.

        ⛔ Asserts the DECISIVENESS, not one label: `supersedes` is excluded because it is
        the defect, and `writes_nand is False` covers `contradiction` on its own — so any
        non-writing label a better implementation reports (held, neutral) passes.
        """
        from tortoise.connection_dispatch import NLI_SUPERSEDE, writes_nand

        asked: list = []

        def decider(items):
            asked.append(items)
            return {items[0][0]: "contradiction"}, {}

        verdict = self._verdict(
            "The support target is 24 hours for all tiers.",
            "The support target is unchanged in substance but now also covers "
            "enterprise accounts.",
            decider=decider)
        assert verdict["verdict"] != NLI_SUPERSEDE, verdict
        assert writes_nand(verdict) is False, verdict
        # ⛔ THE DECISIVENESS ITSELF: the refusal never consults the rung, so a rung answer
        # can never turn this pair into a write.
        assert asked == [], asked

    def test_every_declared_cue_reaches_the_leg(self) -> None:
        """⛔ A CUE DECLARED AND DEAD IS THE FAILURE THIS MODULE NAMES BY NAME, and review
        found one in the first cut: ``no change``. ⚠️ A MATCHER-level test would NOT have
        caught it — `_continuity_cues_in` returns it happily; what was dead was its reach
        into the LEG, because ``no`` is a negation cue and the state leg has already
        excluded that pair before the continuity bar is consulted. So the assertion is on
        the leg's own record, per member.

        One row per declared member, so a misspelt member, a phrase whose words are not
        adjacent, a member the tokeniser cannot produce, or one shadowed by an earlier bar
        reddens here instead of shipping silently.
        """
        from tortoise.connection_dispatch import (
            CONTINUITY_CUES,
            CONTINUITY_STEMS,
            NEGATED_CHANGE_WORDS,
            NLI_SUPERSEDE,
            _continuity_cues_in,
        )

        statements = {
            "unchanged": "The support target is unchanged and now covers enterprise.",
            "nothing changed": "Nothing changed in substance; the target now covers "
                               "enterprise.",
            "still": "The support target is still 24 hours and now covers enterprise.",
            "remains": "The support target remains 24 hours and now covers enterprise.",
            "remain": "The support targets remain 24 hours and now cover enterprise.",
            "remained": "The support target has remained 24 hours and now covers "
                        "enterprise.",
            "stays": "The support target stays 24 hours and now covers enterprise.",
            "stay": "The support targets stay 24 hours and now cover enterprise.",
            "stayed": "The support target stayed 24 hours and now covers enterprise.",
            "as before": "The support target is as before, and now covers enterprise.",
            "unaffected": "The support target is unaffected, and now covers enterprise.",
        }
        assert set(statements) == CONTINUITY_CUES, (
            sorted(CONTINUITY_CUES - set(statements)),
            sorted(set(statements) - CONTINUITY_CUES))
        old = "The support target is 24 hours for all tiers."
        for cue, new in statements.items():
            verdict = self._verdict(old, new)
            assert verdict["verdict"] != NLI_SUPERSEDE, (cue, verdict)
            # EITHER channel: which field carries the cue is the implementation's business,
            # that the refusal is attributable at all is the behaviour.
            assert (cue in (verdict.get("continuity_refused") or ())
                    or cue in str(verdict.get("evidence") or "")), (cue, verdict)
            # ⛔ BOTH LINKS, not just the leg (#15645): the MATCHER must find this declared
            # spelling in this statement AND the leg must record it. `continuity_refused`
            # is written from the matcher's own result, so asserting only the leg cannot
            # tell "the cue reached the leg" from "the matcher found something else".
            # (`test_the_scope_of_the_continuity_read_is_the_clause` carries the
            # DISCRIMINATING twin — the same statement with the cue removed DOES
            # supersede — which is where "the cue is what refused this pair" is pinned.)
            matcher, _spelled = _continuity_cues_in(new)
            assert cue in matcher, (cue, matcher)

        # ⛔ THE OTHER TWO DECLARED SETS HAVE THE SAME INVARIANT (#15645 classes (iv)/(v)).
        # `CONTINUITY_STEMS` and `NEGATED_CHANGE_WORDS` are declarations exactly as
        # `CONTINUITY_CUES` is, so a member of either that cannot reach the leg reddens
        # here rather than shipping silently — and each row states the surface form it is
        # reached by, because the stem is not the token.
        inflected = {
            "remain": "The support target has been remaining at 24 hours and now covers "
                      "enterprise.",
            "stay": "The support target is staying at 24 hours and now covers "
                    "enterprise.",
        }
        negated = {
            "change": "The support target is 24 hours for all tiers, with no change.",
            "changed": "The support target has not changed in substance; it now covers "
                       "enterprise.",
            "changes": "The support target never changes and now covers enterprise.",
            "changing": "The support target is not changing and now covers enterprise.",
            "different": "The support target is no different; it now covers enterprise.",
            "difference": "The support target shows no difference and now covers "
                          "enterprise.",
        }
        assert set(inflected) == CONTINUITY_STEMS, sorted(CONTINUITY_STEMS - set(inflected))
        assert set(negated) == NEGATED_CHANGE_WORDS, sorted(
            NEGATED_CHANGE_WORDS - set(negated))
        for cue, new in inflected.items():
            verdict = self._verdict(old, new)
            assert verdict["verdict"] != NLI_SUPERSEDE, (cue, verdict)
            assert cue in (verdict.get("continuity_refused") or ()), (cue, verdict)
            matcher, _spelled = _continuity_cues_in(new)
            assert cue in matcher, (cue, matcher)
        for word, new in negated.items():
            verdict = self._verdict(old, new)
            assert verdict["verdict"] != NLI_SUPERSEDE, (word, verdict)
            assert any(word in cue for cue in (verdict.get("continuity_refused") or ())
                       ), (word, verdict)
            matcher, _spelled = _continuity_cues_in(new)
            assert any(word in cue for cue in matcher), (word, matcher)


class TestTheContinuityLayerReadsScopeNotSpellings:
    """#15645 — the seven classes the #15630 guard left open, three of them REGRESSIONS.

    Each was measured on `#15630`'s own head (comment 7541806855) and again here, through
    the PRODUCTION path (`triage_pairs`), with and without a decider. The pairs marked
    REGRESSION superseded CORRECTLY before `#15630` and were refused by it — a refusal is
    not free: the earlier claim's interval stays open with the stale value current.

    ⛔ THE FIX IS THE MECHANISM, NOT THE STRINGS. Nothing here adds a spelling to a cue
    list: the continuity cue and the change marker are read from the CLAUSE that carries
    them, against the answer the pair SHARES (the vocabulary both answers were computed
    against), contractions are expanded in TOKENISATION, and a negation scoping a change
    word is a continuity assertion rather than a denial.
    """

    @staticmethod
    def _verdict(old: str, new: str, **kwargs):
        from tortoise.connection_dispatch import question_scope, triage_pairs

        batch = {"points": [
            {"content": old, "about_entities": ["support"]},
            {"content": new, "about_entities": ["support"]},
        ], "events": [], "entities": [{"name": "support", "kind": ""}],
            "operators": [], "relations": []}
        verdicts, _ = triage_pairs(question_scope(batch, batch["entities"]), **kwargs)
        return verdicts[0]

    def test_class_i_a_marker_over_an_ADDITION_is_not_a_change(self) -> None:
        """Measured before: ``supersedes`` (no decider AND with one).

        `now` scopes over *"everyone is happy"* — an addition. Nothing about the support
        target moved, and the rest of the statement restates the earlier answer verbatim.

        ⛔ DISCRIMINATING TWIN: the same `now` attached to the pair's own attribute (the
        hours) DOES supersede, so this row cannot pass by the marker being unreadable.
        """
        from tortoise.connection_dispatch import NLI_SUPERSEDE

        old = "The support target is 24 hours for all tiers."
        addition = ("The support target is 24 hours for all tiers and now everyone is "
                    "happy.")
        assert self._verdict(old, addition)["verdict"] != NLI_SUPERSEDE
        real = ("The support target is now 4 hours for all tiers and covers enterprise.")
        assert self._verdict(old, real)["verdict"] == NLI_SUPERSEDE

    def test_class_ii_a_continuity_clause_about_ANOTHER_SUBJECT_refuses_nothing(self) -> None:
        """REG RESSION (measured before: ``held`` where it superseded correctly on main).

        *"The battery is now sealed, and the housing is still aluminium"* — `still` is
        about the HOUSING, so it says nothing about the battery's value. Before #15630 the
        pair superseded; the guard read the cue off the whole sentence and dropped a true
        replacement.

        ⛔ DISCRIMINATING TWIN: the same statement without the other-subject clause still
        supersedes, so the row is not passing because the marker disappeared.
        """
        from tortoise.connection_dispatch import NLI_SUPERSEDE

        old = "The battery is replaceable."
        assert self._verdict(
            old, "The battery is now sealed, and the housing is still aluminium."
        )["verdict"] == NLI_SUPERSEDE
        assert self._verdict(old, "The battery is now sealed.")["verdict"] == NLI_SUPERSEDE

    def test_class_ii_a_continuity_clause_about_ANOTHER_ATTRIBUTE_refuses_nothing(self) -> None:
        """REGRESSION (measured before: ``held``; it superseded correctly on main).

        *"Support is now 4 hours and the price stays at $10"* — `stays` is about the PRICE.
        This is the commonest instance of the class: another attribute of the SAME subject.
        """
        from tortoise.connection_dispatch import NLI_SUPERSEDE

        got = self._verdict("Support is 24 hours.",
                            "Support is now 4 hours and the price stays at $10.")
        assert got["verdict"] == NLI_SUPERSEDE, got

    def test_class_iii_a_HOMONYM_is_not_a_continuity_assertion(self) -> None:
        """REGRESSION (measured before: ``held``; it superseded correctly on main).

        *"The distillery's still now runs 500 litres an hour"* — `still` is a NOUN (the
        apparatus), so the statement asserts a CHANGE of output. Covered by the
        verb-position test (a cue after a determiner or a possessive is not a verb), which
        is the brief's own preference over growing a noun blacklist.
        """
        from tortoise.connection_dispatch import NLI_SUPERSEDE

        got = self._verdict("The distillery's output is 400 litres an hour.",
                            "The distillery's still now runs 500 litres an hour.")
        assert got["verdict"] == NLI_SUPERSEDE, got

    def test_class_iv_an_INFLECTION_of_a_declared_cue_is_the_same_assertion(self) -> None:
        """Measured before: ``supersedes`` — the reported defect one inflection away.

        *"has been **remaining** at 24 hours and now covers enterprise"* says nothing was
        replaced. Covered by :data:`CONTINUITY_STEMS` × a closed suffix space rather than by
        adding ``remaining`` to the list, so the limit is stated in one place.
        """
        from tortoise.connection_dispatch import NLI_SUPERSEDE

        got = self._verdict(
            "The support target is 24 hours for all tiers.",
            "The support target has been remaining at 24 hours and now covers enterprise.")
        assert got["verdict"] != NLI_SUPERSEDE, got
        assert "remain" in (got.get("continuity_refused") or ()), got

    def test_class_v_a_CONTINUITY_statement_never_becomes_a_NAND(self) -> None:
        """Measured before, the exact harm: `held` with no decider, and **`contradiction`
        → a NAND operator row with one**. `no`/`not` are negation cues, so the state leg
        never saw these pairs and the rung treated a continuity statement as a denial.

        ⛔ THE TEST ARMS A DECIDER THAT ANSWERS `contradiction` FOR EVERYTHING, which is the
        strongest form: if the pair is ever handed to the rung it WRITES a NAND, so the row
        reddens. The three spellings are the issue's own.

        ⛔ DISCRIMINATING TWIN on the last row: drop the negation (*"has changed"*) and the
        pair DOES supersede — so the rows are not passing because the marker vanished.
        """
        from tortoise.connection_dispatch import (
            NLI_CONTRADICTION,
            NLI_SUPERSEDE,
            writes_nand,
        )

        old = "The support target is 24 hours for all tiers."
        spellings = (
            "The support target has not changed in substance; it now covers enterprise "
            "accounts.",
            "The support target is no different.",
            "The support target is 24 hours for all tiers, with no change.",
        )
        for new in spellings:
            plain = self._verdict(old, new)
            assert plain["verdict"] != NLI_SUPERSEDE, (new, plain)
            assert writes_nand(plain) is False, (new, plain)

            asked: list = []

            # ⛔ `asked` is bound as a DEFAULT, not closed over: B023 (ruff) is right that
            # a loop-variable closure would make every iteration share the last binder.
            def decider(items, _asked=asked):
                _asked.append(items)
                return {items[0][0]: NLI_CONTRADICTION}, {}

            armed = self._verdict(old, new, decider=decider)
            assert armed["verdict"] != NLI_CONTRADICTION, (new, armed)
            assert writes_nand(armed) is False, (new, armed)
            # ⛔ THE GATE ITSELF: the refusal is decisive, so no rung answer can turn this
            # pair into a write — the difference between gating the DECISION and gating the
            # band (#15630 residual (v) was the latter).
            assert asked == [], (new, asked)

        assert self._verdict(
            old, "The support target has changed in substance; it now covers enterprise "
                 "accounts.")["verdict"] == NLI_SUPERSEDE

    def test_class_vi_a_CONTRACTION_is_expanded_before_any_cue_reads_it(self) -> None:
        """Measured before: ``supersedes`` — the REPORTED HARM, still occurring.

        ``hasn't`` / ``didn't`` are ONE token, so neither cue class saw them and a marker
        elsewhere in the sentence decided the pair. The fix is in TOKENISATION, so every
        cue consumer sees ``has · not · changed`` and the negated-change continuity read
        (class (v)) can fire at all.

        Both halves are asserted: the tokeniser's own output, and the verdict.
        """
        from tortoise.connection_dispatch import (
            NLI_SUPERSEDE,
            _content_tokens,
            _tokenise,
        )

        assert _tokenise("hasn't") == ["has", "not"], _tokenise("hasn't")
        assert _tokenise("didn't change") == ["did", "not", "change"]
        assert _tokenise("won't matter") == ["will", "not", "matter"]
        # …and the CONTENT view answers with the uncontracted words, which is what a cue
        # comparison, `answer` and the write door's `stated_opposition` all read.
        assert "not" in _content_tokens("hasn't changed")
        assert "hasn't" not in _content_tokens("hasn't changed")

        old = "The support target is 24 hours for all tiers."
        for new in ("The support target hasn't changed in substance but now covers "
                    "enterprise accounts.",
                    "The support target didn't change in substance but now covers "
                    "enterprise accounts."):
            got = self._verdict(old, new)
            assert got["verdict"] != NLI_SUPERSEDE, (new, got)

    def test_class_vii_NO_LONGER_reaches_the_leg_it_was_declared_for(self) -> None:
        """Measured before: ``held`` with no label, ``contradiction`` at the `choice` rung
        with one — the supersession its declaration exists for never happened, because
        `no longer` always carries a negation cue and the state leg excluded it.

        ``no longer`` is a declared CHANGE marker, so its own tokens are subtracted from the
        negation bar: the `no` belongs to the change the statement asserts.

        ⛔ THE OTHER SPELLING IS NOT SACRIFICED: where the answers LOCALISE, the pair is a
        `scope`-band contradiction and must stay one — the marker fix must not write a
        supersession over a stated denial.
        """
        from tortoise.connection_dispatch import NLI_CONTRADICTION, NLI_SUPERSEDE

        changed = self._verdict("Support is 24 hours for all tiers.",
                                "Support is no longer 24 hours for all tiers; it is now 8 "
                                "hours.")
        assert changed["verdict"] == NLI_SUPERSEDE, changed
        assert "no longer" in str(changed.get("evidence") or ""), changed

        denial = self._verdict("Support is 24 hours for all tiers.",
                              "Support is no longer 24 hours for all tiers.")
        assert denial["verdict"] == NLI_CONTRADICTION, denial

    def test_the_ELIDED_continuation_INHERITS_the_topic(self) -> None:
        """Measured before (review of #15645, P1): ``held`` — a TRUE replacement dropped.

        *"Support is 24 hours."* / *"Support is 24 hours. Now **it** is 48."* states a real
        change in a clause that shares NONE of the pair's vocabulary, so the vocabulary
        read refused it and the earlier claim's interval stayed open with the stale value
        current. An elided clause that SUBSTITUTES A VALUE is read as being about the pair
        (:func:`_subject_elided` + :func:`_states_a_value`) — two conditions, not one; the
        second is what keeps this from re-opening the very classes the guard exists for.

        ⛔ ``48`` AND ``400`` ARE THE ROWS THAT RED ON THE PRE-FIX TREE. ``4`` IS A CONTROL,
        not a witness (review cycle 4, instrumented): :data:`_TOKEN_RE` requires two
        characters, so a single-character token is dropped ENTIRELY and the elided clause
        reduces to stopwords + the marker — which the pre-existing *"asserts nothing else at
        all"* arm accepts. ``4`` therefore supersedes on BOTH trees and says nothing about
        this fix, and the tokeniser dependence it hints at is REAL and still open (the product
        bug the #15654 review filed separately against the answer computation): ``Now it is
        z.`` supersedes on both trees too. ``4`` stays in the loop as a no-change witness.

        ⛔ THE ELIDED ARM IS TWO CONDITIONS, AND BOTH ARE PINNED HERE (review cycle 2,
        measured). The anaphor alone is REFERENCE, not evidence: accepting it alone put back
        both hemmed classes one spelling over, and every row below reddened. So:

        * the ADDITION traps must stay refused — ``Now it also covers Slack`` / ``It now also
          covers Slack`` (class (i), the marker scoped over a new predicate), ``Now that is
          nice`` / ``Now it is even better`` (a comment, which is why the value test is a
          NUMERAL), ``Now it is Q3`` / ``3rd`` / ``2x`` (why the numeral test is
          ``isdigit()`` and not "contains a digit") and ``Now it is 2025`` (why a four-digit
          date in 1900-2199 is not a duration);
        * ``Now 48`` is the CONDITION-1 pin: one novel numeral, so the value test passes and
          only the ANAPHOR test refuses it;
        * the OTHER-ATTRIBUTE twin must supersede — ``… is now 48 hours … It is still
          available in the EU``, where the elided clause carries a continuity cue about a
          different attribute (classes (ii)/(iii));
        * the TWIN with a NAMED subject must still refuse, so the rows cannot pass by every
          marker being read again.
        """
        from tortoise.connection_dispatch import NLI_SUPERSEDE

        old = "Support is 24 hours."
        for number in ("48", "4", "400"):
            got = self._verdict(old, f"Support is 24 hours. Now it is {number}.")
            assert got["verdict"] == NLI_SUPERSEDE, (number, got)

        long = "The support target is 24 hours for all tiers."
        for additive in (
            "The support target is 24 hours for all tiers. Now it also covers Slack.",
            "The support target is 24 hours for all tiers. It now also covers Slack.",
            "The support target is 24 hours for all tiers. Now that is nice.",
            "The support target is 24 hours for all tiers. Now it is even better.",
            "The support target is 24 hours for all tiers and now everyone is happy.",
            # ⛔ ``_states_a_value`` IS ``isdigit()``, NOT "contains a digit" (review cycle 2):
            # the looser predicate accepted ``q3`` / ``3rd`` / ``2x`` and superseded on them.
            "The support target is 24 hours for all tiers. Now it is Q3.",
            "The support target is 24 hours for all tiers. Now it is 3rd.",
            "The support target is 24 hours for all tiers. Now it is 2x.",
            # ⛔ ``2025`` PINS THE DATE BOUND OF ``_states_a_value`` (review cycle 4): a year
            # is not a duration, and before the bound these rows superseded the earlier claim
            # on the year alone.
            "The support target is 24 hours for all tiers. Now it is 2025.",
            "The support target is 24 hours for all tiers. Now in 2025, the contract ends.",
            # ⛔ AND THIS ROW PINS CONDITION 1 (``_subject_elided``), which the named-subject
            # twin below does NOT: ``now 48`` is ONE novel numeral, so the value condition
            # passes and only the ANAPHOR test refuses it. Forced ``_subject_elided ->
            # True`` it supersedes; the named twin stays refused either way, because it has
            # two novel tokens.
            "The support target is 24 hours for all tiers. Now 48.",
        ):
            assert self._verdict(long, additive)["verdict"] != NLI_SUPERSEDE, additive

        other_attribute = (
            "The support target is now 48 hours for all tiers. It is still available "
            "in the EU.")
        got = self._verdict(long, other_attribute)
        assert got["verdict"] == NLI_SUPERSEDE, got

        # ⛔ AND THE ELIDED ARM IS A MARKER DEVICE, NOT A CUE ONE (review cycle 3,
        # measured): in *"Support is now 48 hours. It is still 48."* the `still` scopes over
        # the NEW value, so passing the arm to `_continuity_cues_in` refused these four —
        # and all four supersede on `#15630`'s head.
        for continuity_tail in ("It is still 48.", "It remains 48.",
                                "It is unchanged at 48.", "It is still 400."):
            got = self._verdict("Support is 24 hours.",
                                "Support is now 48 hours. " + continuity_tail)
            assert got["verdict"] == NLI_SUPERSEDE, (continuity_tail, got)

        named = ("The support target is 24 hours for all tiers. The support target has "
                 "been remaining at 24 hours and now covers enterprise.")
        assert self._verdict(long, named)["verdict"] != NLI_SUPERSEDE, named

        # ⛔ AND THE TRAP MUST STILL BE A TRAP WHEN **`a`** CARRIES THE MARKER (review cycle 5,
        # measured). A marker word the EARLIER statement also used lands in the pair's shared
        # vocabulary, so a clause spelled with it passed the anchor branch — class (i) again,
        # one `a` over: `…no longer 24 hours… it is now 8 hours` / `…Now it also covers
        # Slack` superseded. `_change_markers_in` now subtracts the matched marker's own tokens
        # from that anchor, so this row is what reds if the subtraction goes away.
        for earlier in (
            "The support target is no longer 24 hours for all tiers; it is now 8 hours.",
            "The support target is now 20 hours.",
        ):
            for additive in (
                "The support target is 24 hours for all tiers. Now it also covers Slack.",
                "The support target is 24 hours for all tiers. Now it is even better.",
            ):
                got = self._verdict(earlier, additive)
                assert got["verdict"] != NLI_SUPERSEDE, (earlier, additive, got)

    def test_a_HEDGE_is_not_part_of_the_answer(self) -> None:
        """⛔ WHY ``substance`` STAYS IN :data:`ANSWER_FILLER` (review cycle 3, measured).

        It looks tidier as a clause-scope-only filler, and that cut cost two measured
        behaviours: :func:`_localised_refutation` could no longer localise a one-sided denial
        whose asserting side hedges — *"the battery is replaceable in substance"* /
        *"the battery is **not** replaceable"* went ``contradiction`` (a NAND row) -> ``held``
        — and a genuine restatement (*"the policy is different in substance"* / *"the
        policy is different"*) went ``neutral`` -> ``held``. A hedge is not part of the answer
        ANYWHERE, which is what makes the answer set its home rather than the clause read.
        """
        from tortoise.connection_dispatch import (
            NLI_CONTRADICTION,
            NLI_NEUTRAL,
            dispatch_connections,
        )

        got = self._verdict("The battery is replaceable in substance.",
                            "The battery is not replaceable.")
        assert got["verdict"] == NLI_CONTRADICTION, got
        assert self._verdict(
            "The policy is different in substance.",
            "The policy is different.")["verdict"] == NLI_NEUTRAL

        # ⛔ AND THE WRITE SIDE: the same pair has to become a NAND operator row, which is
        # the loss that made this a regression and not a tidy-up.
        batch = {"points": [
            {"content": "The battery is replaceable in substance.",
             "about_entities": ["battery"]},
            {"content": "The battery is not replaceable.",
             "about_entities": ["battery"]},
        ], "events": [], "entities": [{"name": "battery", "kind": ""}],
            "operators": [], "relations": []}
        ops = [op.get("op_type") for op in
               (dispatch_connections(batch).get("operators") or [])]
        assert "NAND" in ops, ops

    def test_a_denial_in_ANOTHER_clause_is_still_a_denial(self) -> None:
        """Measured before (review of #15645, P2): the pair was refused with
        ``continuity_refused=['not changed']`` — *"nothing was replaced"* — while the second
        clause's own denial (*"it is **not** 24 hours for enterprise"*) went unrepresented,
        because ``denial`` subtracted the continuity cue's tokens from the statement's
        WHOLE cue set, so one assertion took the token ``not`` out of every clause.

        ⛔ THE ASSERTION IS ON WHICH ARM DECIDED, not only on the verdict: this pair is
        ``held`` on BOTH sides of the fix when nothing arms a decider, so a verdict-only row
        would pass straight over the defect. Armed with a decider that answers ``neutral``,
        the rung must be ASKED — the pre-fix refusal was decisive and the rung was never
        consulted — and the record must not name continuity as the reason.

        ⛔ DISCRIMINATING TWIN: drop the second clause's denial and the SAME pair is refused
        by continuity with the rung never asked, so the row is not passing because the
        continuity read stopped firing.
        """
        from tortoise.connection_dispatch import (
            NLI_CONTRADICTION,
            NLI_NEUTRAL,
            NLI_SUPERSEDE,
        )

        old = "The support target is 24 hours for all tiers."
        asked: list = []

        def decider(items, _asked=asked):
            _asked.append(items)
            return {items[0][0]: NLI_NEUTRAL}, {}

        got = self._verdict(
            old,
            "The support target has not changed, and it is not 24 hours for enterprise.",
            decider=decider)
        assert asked != [], got
        assert not (got.get("continuity_refused") or ()), got
        assert got["verdict"] == NLI_NEUTRAL, got

        refused_asked: list = []

        def refused_decider(items, _asked=refused_asked):
            _asked.append(items)
            return {items[0][0]: NLI_NEUTRAL}, {}

        refused = self._verdict(
            old,
            "The support target has not changed, and it now covers enterprise accounts.",
            decider=refused_decider)
        assert refused_asked == [], refused
        assert "not changed" in (refused.get("continuity_refused") or ()), refused

        # ⛔ AND `a`'s OWN CUE OWNS ITS TOKENS TOO (review cycle 2, measured). The earlier
        # statement's `no different` is a continuity assertion THERE, not a denial of the
        # later one: with `a`'s claims withheld, that `no` read as a denial and blocked the
        # state leg on this pair, which superseded before this change.
        earlier_cue = self._verdict(
            "The support target is no different.",
            "Support is no longer 24 hours for all tiers; it is now 8 hours.")
        assert earlier_cue["verdict"] == NLI_SUPERSEDE, earlier_cue

        # ⛔ AND THE RECORD NAMES WHAT THE ANCHOR ESTABLISHED (review cycle 3): a pair with
        # NO shared answer vocabulary cannot scope a cue to itself, so the refusal must say
        # it is unscoped rather than assert "about this pair". The verdict is `held` either
        # way — what this pins is that a NAND-audit reader is not told a reason the read
        # did not earn.
        cross_topic = self._verdict(
            "Support is no longer 24 hours.",
            "The battery is now sealed, and the housing is still aluminium.")
        assert cross_topic["verdict"] != NLI_SUPERSEDE, cross_topic
        # ⛔ ASSERTED POSITIVELY, because the negative form was VACUOUS (review cycle 5,
        # measured): on the pre-fix tree this pair is `held` by the RUNG, with
        # "the scope test is inconclusive…" as its evidence — which contains no "about this
        # pair" either, so `not in` passed for a reason unrelated to the refusal. These two
        # assertions red on that tree (it has no `continuity_refused` at all).
        assert "unscoped" in str(cross_topic.get("evidence") or ""), cross_topic
        assert cross_topic.get("continuity_refused") == ["still"], cross_topic

        # ⛔ AND A DENIAL IN THE **EARLIER** STATEMENT MUST NOT SILENCE THE REFUSAL (review
        # cycle 6, measured): the refusal is a claim about `b`, so its bar is `b`'s own denials.
        # With the PAIR-wide bar it reached the rung, and a decider answering `contradiction`
        # minted a NAND over a pair in which `b` denied nothing — base wrote nothing.
        earlier_asked: list = []

        def earlier_decider(items, _asked=earlier_asked):
            _asked.append(items)
            return {items[0][0]: NLI_CONTRADICTION}, {}

        only_a_denies = self._verdict(
            "The battery is not replaceable.", "The battery has not changed.",
            decider=earlier_decider)
        assert earlier_asked == [], only_a_denies
        assert only_a_denies["verdict"] != NLI_CONTRADICTION, only_a_denies
        assert "not changed" in (only_a_denies.get("continuity_refused") or ()), \
            only_a_denies

    def test_the_refusal_NAMES_a_competing_value_and_still_writes_nothing(self) -> None:
        """⛔ Review of 57565a6d1f, P2 (MEASURED): the decisive continuity refusal fired on a
        cue whose OWN CLAUSE states a value the earlier claim does not, and recorded *"about
        this pair, so nothing was replaced"* — a reason that reads as AGREEMENT over two
        statements that DISAGREE:

            "Support is 24 hours for all tiers." / "Support is unchanged at 48 hours."
            "The policy is 30 days."            / "The policy has not changed from 60 days."

        ⛔ `origin/main` REFUSES THOSE PAIRS TOO — the refusal is #15630's and it is the
        defect's home, not a difference from it. What was WRONG was the RECORD, not the
        decision.

        ⛔ AND THE DECISION STAYS (this is the part the fix's own review changed course on).
        Releasing the refusal when the clause states another value was implemented and
        MEASURED, and every spelling-level test of "another value" also released a
        RESTATEMENT — *"…unchanged at 24 hours in 48 markets."*, *"…unchanged in 48
        markets."*, *"…unchanged for all 48 tiers."*, and even two statements that AGREE
        (*"Support is twenty-four hours."* / *"…unchanged at 24 hours."*). A released pair
        reaches a `contradiction`-answering rung and `dispatch_connections` WRITES A NAND
        where `origin/main` refuses and writes nothing. A refusal costs a missed conflict; a
        release fabricates one. So the refusal is decisive, the rung is never asked, **no NAND
        is written**, and the record now NAMES the competing value instead of implying
        agreement.

        ⛔ ASSERTED ON THE RECORD, not on the verdict: this pair is ``held`` on BOTH sides of
        the fix, so a verdict-only row passes straight over the defect. The sentence must name
        the value (`48` / `60`) and must say whether the two conflict is not decided here.

        ⛔ DISCRIMINATING TWINS, and what each pins — the sentence is SPELLING-LEVEL, so it is
        allowed to name a numeral that is only a count (`…in 48 markets`) and one that is the
        SAME value in another spelling (`twenty-four`); what must never change is the DECISION.
          · `b` states the value `a` states → NO numeral arm (nothing is novel at token level)
          · a restatement plus an unrelated count → numeral arm, decision unchanged
          · the value elided, count only               → numeral arm, decision unchanged
          · a numeral in a NON-cue clause              → NOT named (the read is per cue clause)
          · the competing numeral stated ELSEWHERE in `a` → NOT named (the novelty reference
            set is the whole earlier statement, not its value for this attribute) — the
            residual the docstring now states instead of denying (`#15672` attribute alignment)
          · cross-topic, empty anchor                  → UNSCOPED sentence, never "about this pair"
        A predicate that scanned every clause, fired on nothing, or borrowed the pair scope for
        an empty anchor reds here.
        """
        from tortoise.connection_dispatch import NLI_CONTRADICTION

        asked: list = []

        def decider(items, _asked=asked):
            _asked.append(items)
            return {items[0][0]: NLI_CONTRADICTION}, {}

        disagreed = self._verdict(
            "Support is 24 hours for all tiers.",
            "Support is unchanged at 48 hours.",
            decider=decider)
        assert asked == [], disagreed
        assert "unchanged" in (disagreed.get("continuity_refused") or ()), disagreed
        assert disagreed["verdict"] != NLI_CONTRADICTION, disagreed
        evidence = str(disagreed.get("evidence") or "")
        assert "48" in evidence and "TOKENS DO NOT CARRY" in evidence, disagreed
        # ⛔ AND THE HEDGE IS PART OF THE CONTRACT, not decoration: the sentence may name a
        # numeral that is only a count or only the SAME value in another spelling, so the
        # clause that says the conflict is NOT judged here is what keeps the record honest.
        # Deleting it must red this row (measured: it did not, before this assertion).
        assert "whether the two CONFLICT is not decided here" in evidence, disagreed

        # ⛔ THE OTHER SHAPE FROM THE FINDING: `b`'s continuity is relative to a value `a`
        # never stated (*"not changed from 60 days"* against an earlier *30 days*).
        from_asked: list = []

        def from_decider(items, _asked=from_asked):
            _asked.append(items)
            return {items[0][0]: NLI_CONTRADICTION}, {}

        from_sixty = self._verdict(
            "The policy is 30 days.",
            "The policy has not changed from 60 days.",
            decider=from_decider)
        assert from_asked == [], from_sixty
        assert "not changed" in (from_sixty.get("continuity_refused") or ()), from_sixty
        assert "60" in str(from_sixty.get("evidence") or ""), from_sixty

        # ⛔ TWIN 1 — `b` states the value `a` states, so "unchanged" IS a restatement about
        # this pair: refused, and the record must NOT claim a competing value.
        restated = self._verdict(
            "Support is 24 hours for all tiers.",
            "Support is unchanged at 24 hours.",
            decider=decider)
        assert asked == [], restated
        assert "unchanged" in (restated.get("continuity_refused") or ()), restated
        # no novel numeral in `b`, so the plain pair-scoped sentence is chosen
        assert "TOKENS DO NOT CARRY" not in str(restated.get("evidence") or ""), restated

        # ⛔ TWIN 2 — a restatement that adds an UNRELATED COUNT. The `48` is a market count
        # and the sentence NAMES it, because it names a NUMERAL THE EARLIER CLAIM'S TOKENS DO
        # NOT CARRY — which is exactly what is true of it. What must not change is the
        # DECISION: the rung is never asked and nothing is written.
        with_count = self._verdict(
            "Support is 24 hours for all tiers.",
            "Support is unchanged at 24 hours in 48 markets.",
            decider=decider)
        assert asked == [], with_count
        assert "unchanged" in (with_count.get("continuity_refused") or ()), with_count
        assert with_count["verdict"] != NLI_CONTRADICTION, with_count
        assert "TOKENS DO NOT CARRY" in str(with_count.get("evidence") or ""), with_count

        # ⛔ TWIN 3 — the value ELIDED, count only. Same decision requirement AS TWIN 2 (rung
        # never asked), and this is the shape that broke the first two cuts of the release;
        # the sentence's own text is asserted here too, so a twin that silently stopped
        # exercising the sentence reddens instead of passing on the verdict.
        elided_value = self._verdict(
            "Support is 24 hours for all tiers.",
            "Support is unchanged in 48 markets.",
            decider=decider)
        assert asked == [], elided_value
        assert "unchanged" in (elided_value.get("continuity_refused") or ()), elided_value
        assert elided_value["verdict"] != NLI_CONTRADICTION, elided_value
        assert "48" in str(elided_value.get("evidence") or ""), elided_value
        assert "whether the two CONFLICT is not decided here" in \
            str(elided_value.get("evidence") or ""), elided_value

        # ⛔ TWIN 4 — a numeral in a NON-cue clause must NOT be named. The sentence is built
        # from the clauses a cue MATCHED IN (`claims`), not from the statement, so an
        # implementation that scanned every clause would name `48` here and red.
        other_clause = self._verdict(
            "Support is 24 hours for all tiers.",
            "Support is unchanged. It also covers 48 markets.",
            decider=decider)
        assert asked == [], other_clause
        assert "unchanged" in (other_clause.get("continuity_refused") or ()), other_clause
        assert "TOKENS DO NOT CARRY" not in str(other_clause.get("evidence") or ""), \
            other_clause

        # ⛔ TWIN 5 — CROSS-TOPIC, with a numeral in the cue clause. With an EMPTY shared-answer
        # vocabulary `_clause_carries` admits the cue through its empty-anchor fallback, so the
        # cue is NOT shown to be about this pair; the sentence must stay the UNSCOPED one and
        # must not borrow the numeral arm's "about this pair" claim (measured: it did, and a
        # NAND-audit reader was told a scoped reason the read had not earned).
        cross_topic = self._verdict(
            "Support is no longer 24 hours.",
            "The battery is now sealed, and the warranty is still 60 months.",
            decider=decider)
        assert asked == [], cross_topic
        assert "unscoped" in str(cross_topic.get("evidence") or ""), cross_topic
        assert "about this pair" not in str(cross_topic.get("evidence") or ""), cross_topic

        # ⛔ TWIN 6 — THE STATEMENT'S OWN TOKENS, in a scope of THREE rows that EACH state the
        # same value. `answer_a` is `tokens - subject_vocab - ANSWER_FILLER` and `subject_vocab`
        # is the intersection over EVERY row of the scope, so a numeral leaves `answer_a` when
        # ALL rows share it — here 24 is in every row, so `answer_a == {'all','tiers'}` while
        # `a_tokens` still carries `24` (MEASURED). An `answer_a` reference would therefore NAME
        # `24` as a value the earlier claim does not carry, though it states it — a false claim
        # in the record. ⚠️ THIS ROW IS NOT A SEPARATE DISCRIMINATOR (review of the merge, P3):
        # its `b` states `24` too, so the TWO-row scope already drops it and an `earlier=answer_a`
        # mutant reds TWIN 1 first, on the same pair. What it adds is the THIRD-row case — the
        # sentence stays the plain fallback when EVERY row shares the numeral, i.e. the scope-wide
        # share does not open the numeral arm — so it guards the reason, not a distinct mutant.
        from tortoise.connection_dispatch import question_scope, triage_pairs

        wide = {"points": [
            {"content": "Support is 24 hours for all tiers.",
             "about_entities": ["support"]},
            {"content": "Support is unchanged at 24 hours.",
             "about_entities": ["support"]},
            {"content": "Support is 24 hours for everyone.",
             "about_entities": ["support"]},
        ], "events": [], "entities": [{"name": "support", "kind": ""}],
            "operators": [], "relations": []}
        wide_verdicts, _ = triage_pairs(question_scope(wide, wide["entities"]))
        wide_refused = [v for v in wide_verdicts if v.get("continuity_refused")]
        assert wide_refused, wide_verdicts
        assert "TOKENS DO NOT CARRY" not in str(wide_refused[0].get("evidence") or ""), \
            wide_refused[0]

        # ⛔ TWIN 7 — THE BOUNDARY OF THE NUMERAL ARM on the EARLIER-STATEMENT reference set,
        # and the reason the helper docstring no longer promises it unconditionally (review of
        # 01f6557924, P2, MEASURED). `earlier` is the WHOLE earlier statement's tokens, not its
        # value for this attribute, so a competing numeral `a` states ANYWHERE is already
        # carried: the numeral arm does NOT fire and the record falls back to the plain
        # pair-scoped sentence. ⛔ Pinned as the DELIBERATE residual it is (`#15672` attribute
        # alignment) rather than left to be re-discovered as a defect, and pinned on the RECORD
        # as well as the decision so that widening `earlier` later reds here and has to say so:
        # in the first `a` the `48` is a MARKET COUNT, in the second it is a PRICE, and it is
        # `b`'s duration in both — so no clause of `a` carries the value `b` states.
        # MEASURED: narrowing `earlier` to `a`'s first clause (the shape #15672's attribute
        # alignment would take) fires the numeral arm on both pairs and reds the fallback
        # assertion below while TWIN 1 stays green — so this is the boundary, not a copy of it.
        for competing in ("Support is 24 hours; we serve 48 markets.",
                          # #15672's own verbatim example of the shape
                          "Support is 24 hours, priced at 48 EUR."):
            shared_numeral = self._verdict(
                competing, "Support is unchanged at 48 hours.", decider=decider)
            assert asked == [], shared_numeral
            assert "unchanged" in (shared_numeral.get("continuity_refused") or ()), \
                shared_numeral
            assert shared_numeral["verdict"] != NLI_CONTRADICTION, shared_numeral
            evidence = str(shared_numeral.get("evidence") or "")
            # the FALLBACK arm, asserted POSITIVELY: the pair IS scoped (shared answer
            # vocabulary exists), so "about this pair" is earned here — it is the absence of
            # the numeral arm that is the boundary, and a silent third wording must red.
            assert "about this pair, so nothing was replaced" in evidence, shared_numeral
            assert "TOKENS DO NOT CARRY" not in evidence, shared_numeral


class TestTwoSourcesNeverReplaceEachOther:
    """⛔ Owner ruling on #14924: *"a tweet from A and a tweet from B do not supersede each
    other"*. The two SIDES' sources are graded: distinct refuses, one-sided refuses,
    unstated matches."""

    @staticmethod
    def _pairs(doc_a: str | None, doc_b: str | None) -> list:
        from tortoise.connection_dispatch import dispatch_connections

        a = {"content": "The office is in Lisbon.", "about_entities": ["office"]}
        b = {"content": "We moved the office to Porto.", "about_entities": ["office"]}
        if doc_a:
            a["doc_id"] = doc_a
        if doc_b:
            b["doc_id"] = doc_b
        batch = {"points": [a, b], "events": [],
                 "entities": [{"name": "office", "kind": ""}],
                 "operators": [], "relations": []}
        return dispatch_connections(batch)["supersede_pairs"]

    def test_the_same_document_replaces(self) -> None:
        assert len(self._pairs("lease-2024", "lease-2024")) == 1

    def test_two_documents_do_not(self) -> None:
        assert self._pairs("lease-2024", "notice-2026") == []

    def test_an_unstated_source_is_one_capture_and_replaces(self) -> None:
        assert len(self._pairs(None, None)) == 1

    def test_a_source_on_ONE_side_only_refuses_the_replacement(self) -> None:
        """⛔ FAIL-SAFE. A multi-document caller that labels SOME items must not cross
        documents, which is the risky direction: unstated is not sameness."""
        assert self._pairs("lease-2024", None) == []
        assert self._pairs(None, "notice-2026") == []

    def test_the_UNSTATED_arm_records_an_assumption_not_a_measurement(self) -> None:
        """⛔ The both-unstated arm of `_same_source` MATCHES because nothing on the row
        says otherwise — it is a single-capture ASSUMPTION, and the record must not tell an
        auditor a sameness was measured (#15108 review, P3). The reason rides
        `supersede_pairs[].reason` (built from the verdict's `evidence`), which is what
        `_resolve_dispatch_supersessions` copies into the record.

        Reds on the pre-fix wording, which said "and comes from the same source" on BOTH
        arms.
        """
        reason = self._pairs(None, None)[0]["reason"]
        assert "same source" not in reason, reason
        assert "single-capture assumption" in reason, reason

    def test_the_STATED_arm_records_that_the_sources_match(self) -> None:
        """The other arm must keep saying what it measured, so the two shapes stay
        distinguishable in the record."""
        reason = self._pairs("lease-2024", "lease-2024")[0]["reason"]
        assert "both sides name the same source" in reason, reason


class TestAConstraintLabelIsProvenanceNotAVocabularyClaim:
    """The `constraint:<id>` label names the rule that PROVED the contradiction. Grading it
    against the declared-relation set emitted an `undeclared_relation` violation on every
    constrained write — noise that also trains a reader to ignore the violation stream."""
    def test_the_exemption_is_a_narrow_predicate(self) -> None:
        """⛔ BEHAVIOURAL, and narrow — the PREDICATE half only. The exemption
        silences an `undeclared_relation` warning, so it must apply ONLY to a NAND
        carrying a non-empty id: otherwise any caller can dodge the warning — and mint
        forged class-(d) provenance — by labelling an ordinary operator.

        ⛔ What this measures is the pure function, NOT the write path: a mutant that
        re-inlines the old rule at `sdk._create_operator`'s call site leaves every
        assertion below green. The call site is pinned where the behaviour is —
        `tests/test_operator_label_vocabulary.py::TestWritePathDeclaredness::
        test_a_constraint_label_is_exempt_only_on_a_NAND_carrying_an_id` — so neither
        half reads as covering the other (#15108 review, P2).
        """
        from tortoise.sdk import is_constraint_provenance_label as exempt

        assert exempt("NAND", "constraint:implicit:share_of_one_whole") is True
        # a constraint can only ever prove an INCOMPATIBILITY
        assert exempt("IMPL", "constraint:implicit:share_of_one_whole") is False
        # an empty id names nothing
        assert exempt("NAND", "constraint:") is False
        # an ordinary undeclared verb is still graded
        assert exempt("NAND", "totallyUndeclaredVerb") is False
        assert exempt("NAND", None) is False
        # ⛔ EXACT, like the door (#15108 review, P3): `_create_operator` validates
        # `op_type` against the canonical spellings case-SENSITIVELY, so a lower-case
        # `"nand"` never reaches a real write. A case-folding compare here would widen
        # the exemption beyond what the door can produce; this row reds if `.upper()`
        # comes back, because then `"nand"` would be exempted.
        assert exempt("nand", "constraint:implicit:share_of_one_whole") is False


class TestTheQuestionScopeShapeListIsTheShapeTheRowsCarry:
    """⛔ THE DOCSTRING'S SHAPE LIST IS A CONTRACT (`#15108` review, cycle 2, P3).

    `question_scope`'s docstring enumerates the keys a caller may rely on, and a caller
    that builds rows to that description hands `_triage_one` whatever the description
    names. The list has already lost two load-bearing fields once (`names`,
    `token_seq` — the paragraph in the docstring records that measured failure), and it
    had lost `kinds` too: `_rows_with_kinds` attaches `kinds` only for entities that
    DECLARE a kind, `_triage_one` reads it as the declared-constraint gate's input, and a
    `kinds`-less row is measured to make that gate "load, validate and NEVER FIRE".

    These rows grade the LIST against the ROWS, so the next field added to the rows reds
    here instead of drifting silently.
    """

    @staticmethod
    def _batch(kind: str) -> dict:
        return {
            "points": [
                {"content": "The acme licence is 20 seats.",
                 "about_entities": ["acme licence"]},
                {"content": "Twenty-five people need access.",
                 "about_entities": ["acme licence"]},
            ],
            "events": [],
            "entities": [{"name": "acme licence", "kind": kind}],
        }

    def test_every_key_a_scope_and_its_assertions_carry_is_named_in_the_docstring(
            self) -> None:
        from tortoise.connection_dispatch import question_scope

        batch = self._batch("licence")
        scopes = question_scope(batch, batch["entities"])
        assert scopes, "the fixture must produce one scope"
        keys = set(scopes[0]) | set(scopes[0]["assertions"][0])
        doc = question_scope.__doc__ or ""
        # ⛔ THE SHAPE LIST ITSELF, not the prose anywhere in the docstring: a key named
        # only in a paragraph BELOW the list is exactly the state this row exists to
        # catch (the list is what a caller builds rows to).
        start = doc.index("Returns ``[")
        shape = doc[start:doc.index("`` with only scopes")]
        missing = sorted(k for k in keys if k not in shape)
        assert not missing, (missing, "absent from the Returns shape list")

    def test_kinds_is_present_only_when_the_entities_declare_one(self) -> None:
        """`kinds` is CONDITIONAL — the docstring says so, and this pins the condition
        rather than assuming every row carries the field."""
        from tortoise.connection_dispatch import question_scope

        declared = self._batch("licence")
        rows = question_scope(declared, declared["entities"])[0]["assertions"]
        assert all("kinds" in r for r in rows), rows
        assert all(r["kinds"] == frozenset({"licence"}) for r in rows), rows

        undeclared = self._batch("")
        rows = question_scope(undeclared, undeclared["entities"])[0]["assertions"]
        assert all("kinds" not in r for r in rows), rows


# ── #15646: attribution decides what a claim is ABOUT ─────────────────────
class TestAReportIsNotAClaim:
    """#15646 — *"Alice said the office is in Lisbon"* is not contradicted by the world.

    ⛔ The property is ATTRIBUTION SCOPE, not a phrase: a statement whose subject is an
    utterance or a record and whose predicate is reported content is a claim about THAT
    SOURCE'S CONTENT, so the world cannot contradict it. The table below is one rule's
    arms; the second test is the WRITE side — what the leg must not turn into a NAND — and
    it is there because the first cut of this rule wrote one for a swapped ATTRIBUTE
    (*"the report says the drug is effective"* / *"… is safe"*, measured in review).
    """

    def test_the_verdict_follows_what_each_claim_is_about(self) -> None:
        from tortoise.connection_dispatch import attribution_decision

        table = [
            # a report against the world: the world cannot contradict what Alice said
            ("Alice said the office is in Lisbon.", "The office is in Porto.",
             NLI_NEUTRAL),
            # a record's CONTENT against the world is the same rule
            ("The 2026 lease says the office is in Porto.", "The office is in Lisbon.",
             NLI_NEUTRAL),
            # two records disagreeing about one slot IS a conflict (the #14924 ruling).
            # A QUANTITY needs no identity evidence: the digits are the value.
            ("The 2024 lease says the licence limit is 20.",
             "The 2026 lease says the licence limit is 25.", NLI_CONTRADICTION),
            # two VOICES disagreeing: both reports can be true
            ("Alice said the office is in Lisbon.", "Bob said the office is in Porto.",
             NLI_NEUTRAL),
            # a hedge asserts nothing, so nothing can contradict it
            ("We think vendor A is the better fit.", "Vendor B is the better fit.",
             NLI_NEUTRAL),
        ]
        for a, b, want in table:
            decision = attribution_decision(a, b)
            assert decision is not None, (a, b)
            assert decision["verdict"] == want, (a, b, decision)

        # ⛔ A NAME VALUE NEEDS A RESOLVED IDENTITY (#15652 review). The two-records arm
        # runs on a swapped slot, and a place name is a slot value only when the graph has
        # resolved it — a capital letter is not evidence of two identities, which is what
        # stopped *"… in Lisbon"* / *"… in Portugal"* (containment) and *"… in Lisbon"* /
        # *"… in Lisboa"* (an alias) from writing a NAND (see the complement below).
        resolved_names = frozenset({"lisbon", "porto"})
        for a, b in (
                ("The 2024 lease says the office is in Lisbon.",
                 "The 2026 lease says the office is in Porto."),
                # … and the prepositional frame carries the same source identity
                ("According to the 2024 lease, the office is in Lisbon.",
                 "The 2026 lease says the office is in Porto."),
                # one source contradicting itself with two resolved values
                ("Alice said the office is in Lisbon.",
                 "Alice said the office is in Porto.")):
            named = attribution_decision(a, b, known_names=resolved_names)
            assert named is not None and named["verdict"] == NLI_CONTRADICTION, (a, b, named)

        # ⛔ CONTROL: the same source denying its own content is still a conflict, so the
        # rule is a TYPE and not "anything carrying a reporting verb is dropped".
        denial = attribution_decision(
            "The lease says the office is in Lisbon.",
            "The lease says the office is not in Lisbon.")
        assert denial is not None and denial["verdict"] == NLI_CONTRADICTION, denial

        # ⛔ AND NO OPINION AT ALL when neither side reports: an ordinary assertion pair
        # belongs to the bands and the rung exactly as it did before.
        assert attribution_decision(
            "The battery is replaceable.", "The battery is not replaceable.") is None

        # ⛔ THE SOURCE IDENTITIES DECIDE BEFORE THE DENIAL DOES: two different VOICES, one
        # of them denying, is still two voices — reading the denial first wrote a NAND and
        # printed a sentence claiming both sides named ONE source (measured in review).
        voices = attribution_decision(
            "Alice said the office is not in Lisbon.", "Bob said the office is in Lisbon.")
        assert voices is not None and voices["verdict"] == NLI_NEUTRAL, voices
        assert "SAME source" not in voices["evidence"], voices["evidence"]

        # ⛔ THE STATE LEG NO LONGER PRE-EMPTS IT: two records disagreeing stays a conflict
        # even when the later one says "now", because the ruling is that two sources never
        # replace each other (measured in review — it was a replacement before).
        marker = attribution_decision(
            "The 2024 lease says the office is in Lisbon.",
            "The 2026 lease now says the office is in Porto.",
            known_names=frozenset({"lisbon", "porto"}))
        assert marker is not None and marker["verdict"] == NLI_CONTRADICTION, marker

        # ⛔ AN OWNERSHIP SPELLING NAMES A WITNESS, not a document class (#15652 review,
        # measured at this head: four of them WROTE a NAND between two people's accounts).
        # `by` / `from` name the owner in a PREPOSITION, a role owner is not a name, and a
        # relative clause puts the phrase's head in the clause — none of them is a record.
        for a, b in (
                ("A report by Alice says the office is in Lisbon.",
                 "A report by Bob says the office is in Porto."),
                ("The report from Alice says the office is in Lisbon.",
                 "The report from Bob says the office is in Porto."),
                ("The audit by the tenants says the rent is 1000.",
                 "The audit by the landlords says the rent is 1200."),
                ("The report Alice saw says the rent is 1000.",
                 "The report Bob saw says the rent is 1200.")):
            owned = attribution_decision(a, b)
            assert owned is not None and owned["verdict"] == NLI_NEUTRAL, (a, b, owned)
            assert not writes_nand(owned), (a, b, owned)

        # ⛔ AND TWO COMPATIBLE VALUES DO NOT COMPETE (#15652 review: containment and an
        # alias both WROTE). A name is a value only when the graph RESOLVED it, so two
        # unresolved place names are not two answers to one slot: *Lisbon IS in Portugal*
        # and *Lisboa IS Lisbon* hold together, and nothing may be written about them.
        for a, b in (
                ("The 2024 lease says the office is in Lisbon.",
                 "The 2026 lease says the office is in Portugal."),
                ("The 2024 lease says the office is in Lisbon.",
                 "The 2026 lease says the office is in Lisboa.")):
            compatible = attribution_decision(a, b)
            assert compatible is not None, (a, b)
            assert compatible["verdict"] == NLI_NEUTRAL, (a, b, compatible)
            assert not writes_nand(compatible), (a, b, compatible)

        # ⛔ THE COMPLEMENT IS **NOT** ASSERTED HERE (#15652 review 17, measured): with both
        # identities RESOLVED, containment and an alias still write — *Lisbon IS in Portugal*
        # — which is the README's declared write residual, not a property to pin. A test that
        # asserts a known-defect write is the fixture the repo's test rule deletes ("the code
        # IS the design"): the day the leg learns containment, it reds and its natural repair
        # is a re-pin of the defect. The abstention above is the behaviour that ships, and the
        # residual is stated in `evals/claim-relations/README.md` instead.
        # … and the CONTROL for the evidence rule: the SAME containment pair with the wrong
        # two names resolved (the value not among them) abstains — so what these two cases
        # measure is the resolved-identity read, not the place names themselves.
        control = attribution_decision(
            "The 2024 lease says the office is in Lisbon.",
            "The 2026 lease says the office is in Portugal.",
            known_names=frozenset({"lisbon", "porto"}))
        assert control is not None and control["verdict"] == NLI_NEUTRAL, control
        assert not writes_nand(control), control

        resolved = attribution_decision(
            "The 2024 lease says the office is in Lisbon.",
            "The 2026 lease says the office is in Porto.",
            known_names=frozenset({"lisbon", "porto"}))
        assert resolved is not None and resolved["verdict"] == NLI_CONTRADICTION, resolved
        assert writes_nand(resolved), resolved

        # ⛔ `RECORD_NOUNS` MEMBERSHIP IS A WRITE-DIRECTION DECISION (#15652 review 15): every
        # word in the list can turn two WITNESSES into "two authoritative records", and adding
        # one is invisible to the corpus unless a case happens to use it (measured: adding
        # `"guideline"` back reds NO assertion of this class, only the retired-vocabulary lint).
        # Pinned on the CLASS rather than on the list: `the guideline` is not a record noun, so
        # a guideline against a declared policy is two DIFFERENT sources and records nothing;
        # adding it back makes both sides records and writes a NAND between two accounts.
        guidance = attribution_decision(
            "The guideline says the rent is 1000.",
            "The 2024 policy says the rent is 1200.")
        assert guidance is not None, guidance
        assert guidance["verdict"] == NLI_NEUTRAL, guidance
        assert not writes_nand(guidance), guidance

        # ⛔ THE DECLARED KIND IS READ FIRST, and it is the route that does not depend on
        # the noun list: two sources the graph types as contracts are records even when
        # their names carry no record noun at all.
        typed = attribution_decision(
            "Alice said the office is in Lisbon.", "Bob said the office is in Porto.",
            kinds_by_name={"alice": "legal:contract", "bob": "legal:contract"},
            known_names=resolved_names)
        assert typed is not None and typed["verdict"] == NLI_CONTRADICTION, typed

        # ⛔ ONE SOURCE STATING A CHANGE IS THE STATE LEG'S, not this leg's (measured in
        # review: it was turned into a NAND, and the stale value stayed CURRENT). `None` is
        # this leg DEFERRING — the same-source update then supersedes.
        for a, b in (
                ("The lease says the rent is 1000.", "The lease now says the rent is 1200."),
                ("Alice said the office is in Lisbon.",
                 "Alice now says the office is in Porto.")):
            assert attribution_decision(a, b) is None, (a, b)

        # ⛔ AND A PASSIVE NAMES NO SOURCE: "the office is said to be …" reports reported
        # content, so two of them cannot be compared with each other either.
        polite = attribution_decision(
            "The office is said to be in Lisbon.", "The office is said to be in Porto.")
        assert polite is not None and polite["verdict"] == NLI_NEUTRAL, polite

    def test_the_leg_does_not_invent_disagreements(self) -> None:
        """⛔ A token being DIFFERENT does not make it a slot's VALUE (#15646 review).

        The first cut asked only *"same length, one token differs"*, which fires on a
        swapped ATTRIBUTE or SUBJECT and mints a NAND between two statements that can both
        be true — with no model, on the shipped capture path. A value must be TYPED (a
        quantity, a proper noun, or an identity the graph resolved), so the pairs below all
        record nothing; only a real one-slot-two-values pair writes.
        """
        from tortoise.connection_dispatch import attribution_decision

        quiet = [
            # a swapped ATTRIBUTE: two things that can both be true of one drug
            ("The report says the drug is effective.", "The report says the drug is safe."),
            # a swapped ATTRIBUTE mid-clause, with the value identical
            ("The lease says the rent is 1000.", "The lease says the parking is 1000."),
            ("The invoice says the total is 400.", "The invoice says the deposit is 400."),
            # a swapped SUBJECT at the tail: two proper nouns, but not one slot
            ("Alice said the office is in Lisbon.", "Alice said the meeting is in Lisbon."),
            # a swapped SUBJECT mid-clause — two signatories, not two values
            ("The report says Alice signed in Lisbon.", "The report says Bob signed in Lisbon."),
            # a person whose name is ALSO a record noun is a VOICE, not a record
            ("Bill said the office is in Lisbon.", "The lease said the office is in Porto."),
            # a lower-case value is not typed — a MISS, never a write
            ("The lease says the office is clean.", "The lease says the office is dirty."),
            # an AFFILIATION is not the identity: two speakers from one company are two
            # sources, and reading `from` as the phrase boundary made them one
            ("Alice from Acme said the office is in Lisbon.",
             "Bob from Acme said the office is in Porto."),
            ("Alice from Acme said the office is not in Lisbon.",
             "Bob from Acme said the office is in Lisbon."),
            # an OBJECT is not a slot value — a landlord can pay two people
            ("The lease says the landlord pays Alice.",
             "The lease says the landlord pays Bob."),
            ("The minutes say the board thanked Alice.",
             "The minutes say the board thanked Bob."),
            # ⛔ A RECIPIENT / ORIGIN / DIRECTION IS NOT AN EXCLUSIVE SLOT (#15646 review 19,
            # measured; the loop that PINS it is below, with the two names RESOLVED). `to`,
            # `from`, `toward(s)`, `into`, `around` sat in the locative frame set, so *"the
            # notice goes to Alice"* / *"… to Bob"* — both TRUE — were read as one slot's two
            # values and wrote a NAND. Only `in`/`at`/`on` name a place something sits in
            # exactly one of.
            # ⛔ AND THE NINE INTRA-PHRASE PREPOSITIONS, EACH OF WHICH WROTE (#15646 review
            # 18, measured): the backward source scan cut at the preposition and kept only its
            # OBJECT, so two named WITNESSES normalised to the same `the lease`/`the meeting`
            # and the same-source arm wrote a NAND. Pinned as a loop over all nine because a
            # fix re-added to one spelling at a time regressed silently: reverting `with`
            # alone left the eval green and the other tests passing.
            *((f"Alice's report {prep} the lease says the rent is 1000.",
               f"Bob's report {prep} the lease says the rent is 1200.")
              for prep in ("with", "after", "before", "via", "about", "per", "into",
                           "over", "under")),
            *((f"Alice {prep} the meeting said the rent is 1000.",
               f"Bob {prep} the meeting said the rent is 1200.")
              for prep in ("with", "after", "before", "via", "about", "per", "into",
                           "over", "under")),
            # a plural NOUN that is also a predicate inflection is not a report frame
            ("The epic has a payments module.", "The epic has a reports module."),
            # ⛔ THREE POSSESSIVE SPELLINGS THAT WROTE A NAND (#15652 review 10,
            # measured): the clitic that lost its `s`, and the apostrophe-less owner that
            # ASR and hurried generation produce — two accounts, one owner each, and no
            # conflict between them.
            ("Alice' report says the office is in Lisbon.",
             "Bob' report says the office is in Porto."),
            ("The tenants report says the rent is 1000.",
             "The landlords report says the rent is 1200."),
            ("Alices report says the office is in Lisbon.",
             "Bobs report says the office is in Porto."),
            ("Alices very detailed quarterly report says the office is in Lisbon.",
             "Bobs very detailed quarterly report says the office is in Porto."),
            # …and the MARKED owner with a modifier behind it is the same account
            ("The tenants' 2024 report says the rent is 1000.",
             "The landlords' 2024 report says the rent is 1200."),
            # ⛔ THE TYPOGRAPHIC APOSTROPHE IS THE COMMONEST SPELLING, not an exotic one
            # (#15652 review 11, measured): the tokeniser admitted only ASCII `'`, so
            # `Alice’s report` became `alice report` — the possessor vanished and two
            # WITNESSES were typed as two RECORDS, which is the NAND this leg exists to stop.
            ("Alice\u2019s report says the office is in Lisbon.",
             "Bob\u2019s report says the office is in Porto."),
            ("The tenants\u2019 report says the rent is 1000.",
             "The landlords\u2019 report says the rent is 1200."),
            # ⛔ A SOURCE LONGER THAN THE WINDOW IS NOT TYPED AT ALL (#15652 review 11,
            # measured): the bounded backward scan kept the source's TAIL, and the tail is
            # exactly what two owners share — both sides normalised to
            # `extremely detailed quarterly internal finance report`, so two people's
            # accounts were read as ONE source contradicting itself, with a NAND whose own
            # evidence said "the SAME source".
            ("Alice's extremely detailed quarterly internal finance report says the office "
             "is in Lisbon.",
             "Bob's extremely detailed quarterly internal finance report says the office "
             "is in Porto."),
            ("The tenants' very detailed quarterly internal finance report says the rent "
             "is 1000.",
             "The landlords' very detailed quarterly internal finance report says the rent "
             "is 1200."),
        ]
        for a, b in quiet:
            decision = attribution_decision(a, b)
            written = decision is not None and writes_nand(decision)
            assert not written, (a, b, decision)

        # ⛔ AND THE RECIPIENT SHAPES ARE PINNED WITH THE TWO NAMES **RESOLVED** (#15646
        # review 20, measured): asserted only through `attribution_decision(a, b)` they
        # abstained for the WRONG reason — with no `known_names`, `_value_kind` refuses both
        # names and the pair never reaches the frame test, so restoring the whole locative set
        # left every suite byte-identical (`485 passed`). With the names resolved the exclusive
        # frame is what decides, which is also the realistic capture shape (each point carries
        # its own resolved entity).
        for a, b in (
                ("The lease says the notice goes to Alice.",
                 "The lease says the notice goes to Bob."),
                ("The lease says the rent is paid to Alice.",
                 "The lease says the rent is paid to Bob."),
                ("The lease says the fee is due from Alice.",
                 "The lease says the fee is due from Bob."),
                ("The report says the summary was sent to Alice.",
                 "The report says the summary was sent to Bob.")):
            recipient = attribution_decision(a, b, known_names=frozenset({"alice", "bob"}))
            assert recipient is not None, (a, b)
            assert recipient["verdict"] == NLI_NEUTRAL, (a, b, recipient)
            assert not writes_nand(recipient), (a, b, recipient)
        # … and the CONTROL on the same two resolved names: an EXCLUSIVE frame still writes.
        exclusive = attribution_decision(
            "The lease says the office is in Lisbon.",
            "The lease says the office is in Porto.",
            known_names=frozenset({"lisbon", "porto"}))
        assert exclusive is not None and exclusive["verdict"] == NLI_CONTRADICTION, exclusive
        assert writes_nand(exclusive), exclusive

        # ⛔ A MODAL THAT INTRODUCES A REPORT IS NOT A STOP BETWEEN SUBJECT AND PREDICATE
        # (#15652 review 17, measured): `can confirm` / `confirms` / `confirming` were not
        # predicate forms, so *"The manager can confirm …"* typed NO report at all — the pair
        # then fell to the RUNG, where an armed decider wrote a NAND between two witnesses
        # (`rung='jev' verdict='contradiction' writes_nand=True`, measured). ⛔ Pinned on the
        # TYPING and on the leg DECIDING, because "does not write" is true either way: without
        # the forms the leg says nothing and the rung takes over (decision `None`).
        for opener in ("can confirm", "confirms", "is confirming"):
            modal = claim_type(f"The manager {opener} the office is in Lisbon.")
            assert modal.source == "the manager", (opener, modal)
            assert modal.source_class == "voice", (opener, modal)
            modal_pair = attribution_decision(
                f"The manager {opener} the office is in Lisbon.",
                f"The auditor {opener} the office is in Porto.")
            assert modal_pair is not None, (opener, modal_pair)
            assert modal_pair["verdict"] == NLI_NEUTRAL, (opener, modal_pair)
            assert not writes_nand(modal_pair), (opener, modal_pair)

        # ⛔ AN UNSTATED SUBJECT IS AN UNIDENTIFIED SOURCE, NOT A FRAME TO KEEP SCANNING
        # (#15652 review 19, measured). *"He said the lease says the rent is 1000."* /
        # *"She said … 1200."* wrote a NAND whose own evidence said "the SAME source": the
        # pronoun is in `_SOURCE_STOP`, so the backward phrase came out EMPTY, the old
        # `if phrase:` guard dropped the frame, the scan moved on to the SECOND predicate and
        # harvested `said the lease` — the earlier verb inside the identity — which typed a
        # RECORD. The write existed with NO rung armed, on the shipped capture path.
        # ⛔ PINNED ON THE CAUSE TOO: "does not write" is also true of a pair the leg says
        # NOTHING about (`None`), and that is the hole the rung writes through.
        for a, b in (
                ("He said the lease says the rent is 1000.",
                 "She said the lease says the rent is 1200."),
                ("He said the office is in Lisbon.", "She said the office is in Porto.")):
            pronoun = attribution_decision(a, b)
            assert pronoun is not None, (a, b)
            assert pronoun["verdict"] == NLI_NEUTRAL, (a, b, pronoun)
            assert not writes_nand(pronoun), (a, b, pronoun)
        unstated = claim_type("He said the lease says the rent is 1000.")
        assert unstated.anonymous and unstated.anonymous_cause == _CAUSE_UNSTATED, unstated
        # …and the evidence names ITS OWN arm, never a sibling's (#15652 review 16's rule).
        cause_evidence = attribution_decision(
            "He said the lease says the rent is 1000.",
            "She said the lease says the rent is 1200.")["evidence"]
        assert "UNSTATED" in cause_evidence, cause_evidence
        assert "PASSIVE" not in cause_evidence and "LONGER" not in cause_evidence, \
            cause_evidence
        # ⛔ THE ARMS THAT MUST NOT REGRESS TO BUY IT (all measured on the pre-change tree,
        # and all WERE lost by a first cut that refused any identity containing a reporting
        # predicate, or that consumed a sentence-initial participle as a frame):
        #   · an ATTRIBUTIVE participle inside a source noun phrase is part of the identity;
        #   · a SENTENCE-INITIAL participle opens the subject, so the real predicate is read;
        #   · a POSSESSIVE pronoun is itself an attribution — `his lawyer` and `her lawyer`
        #     are two witnesses, and skipping the possessor typed both as `lawyer` and wrote
        #     the NAND this leg exists to stop.
        for a, b, want_verdict in (
                ("According to the recorded lease, the rent is 1000.",
                 "According to the recorded lease, the rent is 1200.", NLI_CONTRADICTION),
                ("Recorded minutes say the rent is 1000.",
                 "Recorded minutes say the rent is 1200.", NLI_CONTRADICTION),
                ("According to his lawyer, the rent is 1000.",
                 "According to her lawyer, the rent is 1200.", NLI_NEUTRAL)):
            kept = attribution_decision(a, b)
            assert kept is not None, (a, b)
            assert kept["verdict"] == want_verdict, (a, b, kept)
        assert claim_type(
            "According to the recorded lease, the rent is 1000.").source_class == "record"
        assert claim_type("According to his lawyer, the rent is 1000.").source == "his lawyer"
        assert claim_type("According to her lawyer, the rent is 1000.").source == "her lawyer"
        # …and ONE possessor is still one source, so the same-owner conflict still writes.
        same_possessor = attribution_decision(
            "According to his lawyer, the rent is 1000.",
            "According to his lawyer, the rent is 1200.")
        assert same_possessor is not None, same_possessor
        assert same_possessor["verdict"] == NLI_CONTRADICTION, same_possessor
        # ⛔ A SENTENCE-INITIAL PARTICIPLE IS NOT ALWAYS ATTRIBUTIVE (#15652 review 22,
        # measured): with an AGENT after it (`recorded BY Alice`, `reported BY Alice`) it is a
        # reduced PASSIVE, and skipping it let the backward window run past the clause — two
        # witnesses collapsed into one identity (`Recorded by Alice; the very detailed
        # quarterly finance lease says …` / `… by Bob …` wrote a NAND with no rung armed) or
        # left the pair to the rung (`Reported by Alice, the office is in Lisbon.` / `… Bob …
        # Porto.` — `held` unarmed, `contradiction` with a decider). Both are pinned on the
        # CAUSE, because `None` is the rung hole this arm exists to close.
        # ⛔ AND THE GUARD IS PARTLY A WORD LIST, WHICH IS WHY THE RESIDUAL IS DECLARED
        # (#15652 reviews 23-24, measured): signal (a) is a membership test on a FINITE
        # table. ⛔ `by` AND `through` ARE CARRIED BY BOTH TABLES, so NEITHER spelling is
        # evidence about (a) alone — they are also in `_AGENT_PREPOSITIONS`, so losing their
        # heading-table membership still leaves the pair ABSTAINING through signal (c)
        # (measured: remove either from `_CLAUSE_HEADING_TOKENS` and this file stays GREEN,
        # because `Reported by Alice the office is in Lisbon.` is still `neutral` /
        # `source-unstated`). ⚠️ The mutation has to be on `_CLAUSE_HEADING_TOKENS` itself: it
        # is a SNAPSHOT built from the two tables at import, so a runtime `-=` on
        # `_PREPOSITIONS` alone is a no-op that leaves the file green without testing anything
        # (measured, #15679 review). The rows that pin each table INDEPENDENTLY are the ones
        # with no second signal to fall back on: `Recorded in March …` / `Recorded at dawn …`
        # for (a) — no agent preposition, no separator — and `recorded today by Alice …` for
        # (c), whose first token (`today`) is not a heading. ⛔ AND ON THIS SIDE A MISS IS NOT
        # THE WORST OUTCOME (#15679 review, measured): deleting `by` alone takes that pair to
        # `None` — the RUNG hole — and ALSO reinstates a WRITE on the adverb+conjunction
        # spelling (`Recorded clearly by Alice but the lease says …` / `… Bob …` →
        # `contradiction` over `the lease` on BOTH sides, `writes_nand=True`, a NAND between two
        # witnesses), so that one word is load-bearing for both failure modes. Emptying the
        # whole set is worse still: the `through`/`via`/`per` rows then answer `contradiction`
        # over `recorded today through alice the lease` / `… bob …` — measured by a DIRECT probe,
        # not from the test run, which aborts at the first interposed row and never reaches
        # them.
        # ⚠️ AND NONE OF THE ROWS BELOW IS EVIDENCE ABOUT THE SEPARATOR EITHER (measured,
        # #15679 review): remove the separator term and every one of them still answers
        # `neutral` — carried by (a) where the preposition IS the first token
        # (`Reported by Alice …`, `Recorded through Alice …`), by (c) where it sits behind an
        # adverb or `and filed` (`Recorded today by Alice …`, `Recorded and filed by Alice …`),
        # and the cause is `source-unstated` in every case (measured) — so not one of them
        # reports the separator. What pins (b) is the preposition-less `Recorded, …`
        # spelling below. A first token in neither table keeps the
        # pre-existing identity-absorbing read, which is residual 2, not a property this arm
        # claims.
        for a, b in (
                ("Reported by Alice, the office is in Lisbon.",
                 "Reported by Bob, the office is in Porto."),
                ("Recorded by Alice; the very detailed quarterly finance lease says the rent "
                 "is 1000.",
                 "Recorded by Bob; the very detailed quarterly finance lease says the rent "
                 "is 1200."),
                ("Recorded today by Alice; the very detailed quarterly finance lease says "
                 "the rent is 1000.",
                 "Recorded today by Bob; the very detailed quarterly finance lease says "
                 "the rent is 1200."),
                ("Recorded and filed by Alice; the very detailed quarterly finance lease "
                 "says the rent is 1000.",
                 "Recorded and filed by Bob; the very detailed quarterly finance lease "
                 "says the rent is 1200."),
                ("Recorded through Alice; the very detailed quarterly finance lease says "
                 "the rent is 1000.",
                 "Recorded through Bob; the very detailed quarterly finance lease says "
                 "the rent is 1200."),
                ("Reported by Alice the office is in Lisbon.",
                 "Reported by Bob the office is in Porto."),
                ("reported by alice the office is in lisbon",
                 "reported by bob the office is in porto"),
                # ⛔ AND ONE SPELLING THAT NEEDS A SIGNAL TO CARRY `through` (#15652 review
                # 24, measured): with a conjunction before the predicate and no clause
                # separator before the agent, the backward scan restarts after the conjunction
                # and DROPS the agent — both sides type `the lease`. ⚠️ It is carried by EITHER
                # signal now: `through` in `_PREPOSITIONS` (first token) OR in
                # `_AGENT_PREPOSITIONS` (span) — so reverting only the first-token membership
                # leaves this row GREEN (measured), and it reds only when BOTH are reverted, at
                # which point the pair WRITES a NAND between two witnesses. The row therefore
                # pins "at least one signal carries `through`", not the table alone; the
                # (c)-only pins live below, punctuation-less.
                ("Recorded through Alice but the lease says the rent is 1000.",
                 "Recorded through Bob but the lease says the rent is 1200.")):
            passive = attribution_decision(a, b)
            assert passive is not None, (a, b)
            assert passive["verdict"] == NLI_NEUTRAL, (a, b, passive)
        assert claim_type(
            "Reported by Alice, the office is in Lisbon.").anonymous_cause == _CAUSE_UNSTATED
        # …and the ATTRIBUTIVE spelling still types, which is why the guard reads only the
        # participle's FIRST token (plus clause separators) rather than refusing every
        # sentence-initial one.
        # ⛔ AND A PREPOSITION INSIDE THE SUBJECT NOUN PHRASE IS NOT A CLAUSE HEADER (#15652
        # review 24, measured): scanning the whole span for any preposition turned
        # *"recorded minutes OF the meeting say …"*, *"recorded statements FROM the tenant say
        # …"*, *"recorded interviews WITH staff say …"* and *"recorded minutes FOR the audit say
        # …"* into unidentified sources, losing the SAME-SOURCE contradiction main records.
        # Each must still contradict. ⚠️ Only the `for the audit` spelling types `record`: the
        # `of`/`from`/`with` ones are VOICES because the HEAD-noun test decides the class and
        # the phrase's head is the preposition's object (`meeting`, `tenant`, `staff` — none of
        # them a record noun), so this pins the one-source-two-values arm, not the two-records
        # arm.
        # ⛔ THE PUNCTUATION-LESS SPELLING IS PINNED TOO (#15652 review 23, measured): with no
        # comma or semicolon the separator arm cannot see it, so the GOVERNING tokens carry it —
        # and ASR emits exactly this shape.
        assert claim_type(
            "Recorded minutes say the rent is 1000.").source_class == "record"
        for a, b in (
                ("Recorded minutes of the meeting say the rent is 1000.",
                 "Recorded minutes of the meeting say the rent is 1200."),
                ("Recorded statements from the tenant say the rent is 1000.",
                 "Recorded statements from the tenant say the rent is 1200."),
                ("Recorded interviews with staff say the rent is 1000.",
                 "Recorded interviews with staff say the rent is 1200."),
                ("Recorded minutes for the audit say the rent is 1000.",
                 "Recorded minutes for the audit say the rent is 1200.")):
            pp_subject = attribution_decision(a, b)
            assert pp_subject is not None, (a, b)
            assert pp_subject["verdict"] == NLI_CONTRADICTION, (a, b, pp_subject)
        # ⛔ AND A PREPOSITIONAL ADJUNCT THE PARTICIPLE CARRIES *ITSELF* IS THE DECLARED MISS
        # (#15679 review round 1, measured): `Recorded for the board, the minutes say …` /
        # `… 1200.` answers `neutral` here, where the tree BEFORE #15679 typed
        # `recorded for the board the minutes` on BOTH sides and contradicted. ⛔ (a) ALONE
        # CARRIES IT, and the comma-free spelling shows why: with the preposition half of the
        # heading set removed, `Recorded for the board the minutes say …` / `… 1200.` — `neutral`
        # here — goes back to `contradiction` with a NAND between the two
        # `recorded for the board the minutes` identities (measured), while the comma spellings
        # below fall to (b), whose own unique shape is `Recorded, the lease says …` with no
        # preposition after the participle at all. The agent-set narrowing touched (c), which
        # fires on none of these. So every SEALING exit is the anonymous frame and the class can
        # only MISS — ⚠️ the arm's OTHER exit is the attributive decline, which types and can
        # contradict (`recorded minutes for the audit say …`, pinned above) or harvest nothing and
        # leave the pair to the rung (`Recorded today the office is in Lisbon.` / `… Porto.` →
        # `None`, measured here and on main) — and telling an adjunct from a clause heading needs
        # the structural read of the participle's own clause (#15667). Pinned in the MISS
        # direction, every spelling below (three adjuncts, comma and comma-free), so a flip to
        # `contradiction` or a NAND reds instead of surprising the next editor.
        own_adjunct_pairs = (
                ("Recorded in March, the lease says the rent is 1000.",
                 "Recorded in March, the lease says the rent is 1200."),
                ("Recorded for the board, the minutes say the rent is 1000.",
                 "Recorded for the board, the minutes say the rent is 1200."),
                ("Recorded as annex 4, the report says the rent is 1000.",
                 "Recorded as annex 4, the report says the rent is 1200."),
                ("Recorded in March the lease says the rent is 1000.",
                 "Recorded in March the lease says the rent is 1200."),
                ("Recorded for the board the minutes say the rent is 1000.",
                 "Recorded for the board the minutes say the rent is 1200."),
                ("Recorded as annex 4 the report says the rent is 1000.",
                 "Recorded as annex 4 the report says the rent is 1200."))
        for a, b in own_adjunct_pairs:
            own_adjunct = attribution_decision(a, b)
            assert own_adjunct is not None, (a, b)
            assert own_adjunct["verdict"] == NLI_NEUTRAL, (a, b, own_adjunct)
            assert not writes_nand(own_adjunct), (a, b, own_adjunct)
        # ⚠️ And EVERY spelling's cause is pinned, not one shape's twice: the two `for the board`
        # texts reach signal (a) through the SAME first token, comma or not, so pinning only those
        # two would let `in March` and `as annex 4` drift to another anonymous arm
        # (`_CAUSE_TOO_LONG`, `_CAUSE_PASSIVE`) while still answering `neutral` — green, but no
        # longer the arm the README declares.
        for own_adjunct_text, _ in own_adjunct_pairs:
            assert claim_type(own_adjunct_text).anonymous_cause == _CAUSE_UNSTATED, (
                own_adjunct_text)
        # ⛔ AND A SEPARATOR ALONE ALSO SEALS THE PARTICIPLE'S CLAUSE (#15652 review 24,
        # measured): with no preposition after it the shape is a declared MISS (README
        # residual 6) and must answer `neutral` rather than fall through to the rung. ⚠️ THIS is
        # the pin that carries signal (b), and an earlier cut of this comment credited the
        # `Recorded today by Alice; …` pair above instead — measured, that pair does NOT move
        # when the separator term is removed (`neutral` either way, cause `source-unstated`),
        # because (c) carries its `by`.
        separator_only = attribution_decision(
            "Recorded, the very detailed quarterly finance lease says the rent is 1000.",
            "Recorded, the very detailed quarterly finance lease says the rent is 1200.")
        assert separator_only is not None, separator_only
        assert separator_only["verdict"] == NLI_NEUTRAL, separator_only
        assert claim_type(
            "Recorded, the very detailed quarterly finance lease says the rent is 1000."
        ).anonymous_cause == _CAUSE_UNSTATED
        # ⛔ A DECLARED MISS, PINNED BECAUSE THE PROSE ABOUT IT WAS ALREADY FALSE ONCE (#15679
        # review, measured): the agent is read as PROOF the participle heads its own clause, so
        # ONE agent is indistinguishable from two — `Recorded by Alice the lease says the rent
        # is 1000.` / `… 1200.` answers `neutral` here and `contradiction` with
        # `writes_nand=True` on the PRE-ARM tree (`874a93da30`, a commit on `main` before the
        # arm — ⛔ not today's `origin/main`, which merged an earlier version of this arm as
        # `0916465ecf` and so abstains here too). The README's residual list declares it (second
        # bullet of residual 6); an earlier cut of that list claimed the opposite ("one agent
        # stating two rents still contradicts") and nothing caught it. A fix that restores the
        # same-agent contradiction turns this row green and must replace the pin.
        same_agent = attribution_decision(
            "Recorded by Alice the lease says the rent is 1000.",
            "Recorded by Alice the lease says the rent is 1200.")
        assert same_agent is not None, same_agent
        assert same_agent["verdict"] == NLI_NEUTRAL, same_agent
        # …and the NON-participle frame is the control: one agent there still contradicts.
        named_agent = attribution_decision(
            "Alice said the rent is 1000.", "Alice said the rent is 1200.")
        assert named_agent is not None, named_agent
        assert named_agent["verdict"] == NLI_CONTRADICTION, named_agent
        # ⛔ AND THE HEADING TABLE IS PINNED, WHICH IT WAS NOT (#15679 review, measured): with
        # `headed = False` this whole file stayed GREEN while BOTH halves of
        # `_CLAUSE_HEADING_TOKENS` stopped being read. The cost differs per half, and both are
        # misses of a kind the leg is allowed to make but must not make SILENTLY: the
        # PREPOSITION half turned its pair back into the `contradiction` the PRE-ARM tree records
        # (a TRUE contradiction lost), and the AUXILIARY half handed its pair to the rung
        # (`None`), which an armed decider can answer with a NAND. ⚠️ The mutation that reds
        # each row is a deletion from `_CLAUSE_HEADING_TOKENS` itself (it is a SNAPSHOT built
        # from the two tables at import, so a runtime `-=` on `_PREPOSITIONS` alone changes
        # nothing and leaves the file green — measured), i.e. at source level, dropping the
        # member from the `_PREPOSITIONS`/`_AUXILIARIES` literal it is built from.
        # ⛔ THE PREPOSITION HALF IS PINNED ON FOUR MEMBERS, not one: `in` and `at` are both
        # read only here (no agent preposition reaches them), so either one alone being lost
        # is a regression — `Recorded in March the lease says …1000` / `… 1200` types
        # `recorded in march the lease` twice and writes, and `Recorded at dawn …` does the
        # same. `regarding`/`concerning` are pinned for a different reason: they are the ONE
        # closure this PR makes in the first-token position (the interposed spelling
        # `Recorded today regarding Alice …` is the declared residual). With them gone `main`'s
        # read returns — it absorbs the participle into EACH side's identity
        # (`recorded regarding alice the lease` / `recorded concerning bob the lease`) and
        # writes a NAND between two witnesses. ⚠️ Each word is pinned by a pair that is
        # SYMMETRIC on it, because a MIXED pair (`regarding` vs `concerning`) answers `neutral`
        # under a single-word deletion — only one side then absorbs — and so would pin nothing.
        for a, b, why in (
                ("Recorded in March the lease says the rent is 1000.",
                 "Recorded in March the lease says the rent is 1200.",
                 "the PREPOSITION half"),
                ("Recorded at dawn the lease says the rent is 1000.",
                 "Recorded at dawn the lease says the rent is 1200.",
                 "a second PREPOSITION half member (`at`)"),
                ("Recorded regarding Alice the lease says the rent is 1000.",
                 "Recorded regarding Bob the lease says the rent is 1200.",
                 "`regarding` in the first-token table"),
                ("Recorded concerning Alice the lease says the rent is 1000.",
                 "Recorded concerning Bob the lease says the rent is 1200.",
                 "`concerning` in the first-token table"),
                ("Reported is the office in Lisbon.",
                 "Reported is the office in Porto.",
                 "the AUXILIARY half")):
            heading_pair = attribution_decision(a, b)
            assert heading_pair is not None, (why, a, b)
            assert heading_pair["verdict"] == NLI_NEUTRAL, (why, a, b, heading_pair)
            assert claim_type(a).anonymous_cause == _CAUSE_UNSTATED, (why, a)
        # ⛔ THE FIRST TOKEN IS NOT THE WHOLE RULE (#15652 review 23/24, measured): an AGENT
        # preposition must reach across an interposed word, or one adverb buys the rung hole
        # back. Every pair below is PUNCTUATION-LESS, so the separator arm cannot see it, and
        # each is carried by a DIFFERENT set member — dropping any one of `by`/`through`/`via`/
        # `per` from `_AGENT_PREPOSITIONS` reds its own row. With the whole set removed (measured
        # on the first-token rule) the first pair falls to `None` — the RUNG hole an armed
        # decider can answer with a NAND, and the very row this PR was opened for — and the rest
        # type two identities (`recorded today through alice the lease` / `… bob …`) and write.
        for a, b in (
                ("recorded today by alice the office is in lisbon",
                 "recorded today by bob the office is in porto"),
                ("Recorded today through Alice the lease says the rent is 1000.",
                 "Recorded today through Bob the lease says the rent is 1200."),
                ("Recorded today via Alice the lease says the rent is 1000.",
                 "Recorded today via Bob the lease says the rent is 1200."),
                ("Recorded today per Alice the lease says the rent is 1000.",
                 "Recorded today per Bob the lease says the rent is 1200.")):
            interposed = attribution_decision(a, b)
            assert interposed is not None, (a, b)
            assert interposed["verdict"] == NLI_NEUTRAL, (a, b, interposed)
        assert claim_type(
            "recorded today by alice the office is in lisbon"
        ).anonymous_cause == _CAUSE_UNSTATED
        # ⛔ AND AN AUXILIARY IS NOT SCANNED ACROSS THE SPAN (#15652 review 24, measured): it
        # opens a clause as the FIRST token — signal (a) carries it, and the
        # `Reported is the office in Lisbon.` row above is its pin — but further in it is the
        # record's OWN predicate — *"Recorded minutes WILL
        # say …"* is `recorded minutes`, one record giving one slot two values. Reading
        # auxiliaries across the span turned all three of these into neutrals.
        for a, b in (
                ("Recorded minutes will say the rent is 1000.",
                 "Recorded minutes will say the rent is 1200."),
                ("Recorded statements can confirm the rent is 1000.",
                 "Recorded statements can confirm the rent is 1200."),
                ("Recorded minutes are saying the rent is 1000.",
                 "Recorded minutes are saying the rent is 1200.")):
            aux_interposed = attribution_decision(a, b)
            assert aux_interposed is not None, (a, b)
            assert aux_interposed["verdict"] == NLI_CONTRADICTION, (a, b, aux_interposed)


        # ⛔ A SPANNED VERB IS REFUSED ON THE FORWARD FRAME ONLY (#15652 review 19/21): the
        # forward scan can run past a reporting verb (`according to Alice said the lease`
        # typed the source `alice said`, so a matching pair of names would compare as ONE
        # source), while a BACKWARD candidate that carries a post-modification is the
        # source itself. Applying the arm backward lost a real record contradiction
        # (measured), so it is pinned in the direction it must NOT fire.
        spanned = attribution_decision(
            "According to Alice said the lease, the rent is 1000.",
            "According to Alice said the lease, the rent is 1200.")
        assert spanned is not None and spanned["verdict"] == NLI_NEUTRAL, spanned
        assert claim_type(
            "According to Alice said the lease, the rent is 1000."
        ).anonymous_cause == _CAUSE_SPANS_VERB
        postmodified = attribution_decision(
            "The report, recorded in March says the rent is 1000.",
            "The report, recorded in March says the rent is 1200.")
        assert postmodified is not None, postmodified
        assert postmodified["verdict"] == NLI_CONTRADICTION, postmodified

        # ⛔ THE CONTROL: a NAMED subject still types, so the guard above cannot be bought
        # by silencing every report — the same predicate with a name is a source.
        assert claim_type("Alice said the rent is 1000.").source == "alice"
        assert claim_type("The lease says the rent is 1000.").source_class == "record"

        # ⛔ …and a QUOTED PLURAL record noun is still a RECORD: a mark on the last word of
        # its run governs nothing, so the apostrophe-less owner rule must not reach it.
        # ⛔ BOTH SPELLINGS OF THE MARK (#15652 review 11, measured): the typographic row is
        # the control, and the ASCII one answered `neutral` beside it — one fact, two answers,
        # because the fold now keeps the `'` and `minutes'` ∉ RECORD_NOUNS.
        for quoted_plural in (attribution_decision(
                "‘The 2024 minutes’ say the rent is 1000.",
                "‘The 2025 minutes’ say the rent is 1200."),
                attribution_decision(
                "'The 2024 minutes' say the rent is 1000.",
                "'The 2025 minutes' say the rent is 1200.")):
            assert quoted_plural is not None, quoted_plural
            assert quoted_plural["verdict"] == NLI_CONTRADICTION, quoted_plural

        # ⛔ A DECLARED KIND OUTRANKS THE POSSESSIVE HEURISTIC (#15652 review 11): the
        # docstring said the graph's own declared kind is read first, and the suffix test ran
        # above it — so a pack that DECLARED `the shareholders agreement` a `legal:contract`
        # had it demoted to `voice` and the contradiction between two declared records was
        # lost (direction: a MISS, never a write). Pinned on the pair, because a `_source_class`
        # assertion alone would not show the verdict moving.
        declared = {"the shareholders agreement": "legal:contract",
                    "the lenders agreement": "legal:contract"}
        declared_pair = attribution_decision(
            "The shareholders agreement says the price is 100.",
            "The lenders agreement says the price is 120.",
            kinds_by_name=declared)
        assert declared_pair is not None, declared_pair
        assert declared_pair["verdict"] == NLI_CONTRADICTION, declared_pair

        # ⛔ …BUT A DECLARATION ON ONLY THE *HEAD NOUN* OF A WITNESS'S ACCOUNT DOES NOT
        # OUTRANK THE OWNER (#15652 review 12, measured): with `report` declared a record kind,
        # `the tenants' report` / `the landlords' report` became two RECORDS and the false NAND
        # came straight back — a WRITE, not a miss, which is the direction that must never
        # regress to buy the declaration rule above. Both the marked and the apostrophe-less
        # owner, since the second is what ASR emits.
        for a, b in (("The tenants' report says the rent is 1000.",
                      "The landlords' report says the rent is 1200."),
                     ("The tenants report says the rent is 1000.",
                      "The landlords report says the rent is 1200."),
                     ("Alice's annual report says the office is in Lisbon.",
                      "Bob's annual report says the office is in Porto.")):
            for kinds in ({"report": "legal:report"},
                          {"annual report": "legal:document"}):
                head_only = attribution_decision(a, b, kinds_by_name=kinds)
                written = head_only is not None and writes_nand(head_only)
                assert not written, (a, b, kinds, head_only)

        # ⛔ ALL SIX APOSTROPHE SPELLINGS, not the three an editor happens to produce
        # (#15652 review 12, measured): U+201A / U+201B / U+FF07 kept writing the same NAND
        # while the fold knew only U+2018/U+2019/U+02BC.
        # ⛔ AND THE NAMES ARE RESOLVED, or the assertion cannot see the failure at all
        # (#15652 review 16, measured): without `known_names` the differing tokens are not
        # typed VALUES, so a 3-code-point fold still answers `neutral` and this loop stays
        # GREEN over the exact write it exists to catch.
        for mark in ("\u2018", "\u2019", "\u201a", "\u201b", "\u02bc", "\uff07"):
            apostrophe = attribution_decision(
                f"Alice{mark}s report says the office is in Lisbon.",
                f"Bob{mark}s report says the office is in Porto.",
                known_names=frozenset({"lisbon", "porto"}))
            written = apostrophe is not None and writes_nand(apostrophe)
            assert not written, (mark, apostrophe)

        # ⛔ "WINDOW FILLED" IS NOT "PHRASE CUT" (#15652 review 12, measured): a source of
        # exactly `_SOURCE_MAX_TOKENS` tokens that merely FOLLOWS a clause boundary is complete,
        # and refusing it threw away a source that identified itself.
        complete = claim_type(
            "Yesterday, the detailed quarterly internal finance report says the rent is 1000.")
        assert complete.source == "the detailed quarterly internal finance report", complete

        # ⛔ A SOURCE THAT *IS* CUT IS TYPED AS THE ANONYMOUS REPORT, not refused (#15652
        # review 12, measured): leaving the frame untyped handed the pair to the RUNG, where an
        # armed decider NAND-ed the same two witnesses this leg had declined to identify. The
        # anonymous shape is the tested one — an unidentified source's report is never
        # contradicted — and it answers a decision instead of `None`.
        truncated = attribution_decision(
            "Alice's extremely detailed quarterly internal finance report says the office is "
            "in Lisbon.",
            "Bob's extremely detailed quarterly internal finance report says the office is "
            "in Porto.")
        assert truncated is not None, truncated
        assert truncated["verdict"] == NLI_NEUTRAL, truncated
        assert not writes_nand(truncated), truncated
        # ⛔ AND ITS EVIDENCE NAMES THE CAUSE THAT ACTUALLY FIRED (#15652 review 13, and
        # review 16 for the assertion): a message listing both arms left a reader unable to
        # tell which answered, and `assert "PASSIVE" not in evidence` passed on LETTER CASE
        # alone. The cause is threaded from the frame now, so each shape names its own arm.
        # ⛔ AND THE CAUSE IS A FIELD OF THE STORED RECORD (#15652 review 17): the two arms
        # were told apart only by the wording of one message, so an auditor could not read
        # the discriminator back and the test was a log-wording pin. `anonymous_cause` is
        # carried on the typed record now, and each shape is asserted on the RECORD.
        assert truncated["typed"]["a"]["anonymous_cause"] == "source-too-long", truncated
        assert truncated["typed"]["b"]["anonymous_cause"] == "source-too-long", truncated
        passive_pair = attribution_decision(
            "The office is said to be in Lisbon.",
            "The office is said to be in Porto.")
        assert passive_pair is not None, passive_pair
        assert passive_pair["typed"]["a"]["anonymous_cause"] == "passive", passive_pair
        assert passive_pair["typed"]["b"]["anonymous_cause"] == "passive", passive_pair

        # ⛔ A SEPARATOR *INSIDE* A DOCUMENT'S NAME IS NOT A CLAUSE BOUNDARY (#15652 review 13,
        # measured): trusting it made north/south tower truncate to the same tail, and the leg
        # wrote a NAND asserting that ONE source contradicted itself — review 11's failure,
        # reintroduced through the window-fix. A determiner at the window's start is the tell.
        for separator in (",", "\u2014"):
            towers = attribution_decision(
                f"The north tower {separator} annual detailed quarterly internal finance "
                "report says the rent is 1000.",
                f"The south tower {separator} annual detailed quarterly internal finance "
                "report says the rent is 1200.")
            written = towers is not None and writes_nand(towers)
            assert not written, (separator, towers)

        # ⛔ …AND A DECLARED NAME WITHOUT ITS ARTICLE STILL WINS (#15652 review 13, measured):
        # the phrase keeps the determiner, so a pack's canonical article-less key matched only
        # as a sub-phrase and every sub-phrase match was skipped for an owner-named phrase —
        # its non-owner analogue (`2024 lease`) matched and this did not.
        tenants_agreement = attribution_decision(
            "The tenants agreement says the price is 100.",
            "The lenders agreement says the price is 120.",
            kinds_by_name={"tenants agreement": "legal:contract",
                           "lenders agreement": "legal:contract"})
        assert tenants_agreement is not None, tenants_agreement
        assert tenants_agreement["verdict"] == NLI_CONTRADICTION, tenants_agreement

        # ⛔ AN APOSTROPHE-LESS OWNER A MODIFIER SEPARATES FROM ITS NOUN IS STILL AN OWNER
        # (#15652 review 14, measured): the arm read only the word IMMEDIATELY before a record
        # noun and the phrase's first word, so `the tenants 2024 report` missed the owner that
        # a modifier separates from `report` — and it WROTE. The determiner's position is
        # allowed as well now; both spellings must stay quiet.
        for a, b in (("The tenants 2024 report says the rent is 1000.",
                      "The landlords 2024 report says the rent is 1200."),
                     ("The tenants quarterly report says the rent is 1000.",
                      "The landlords quarterly report says the rent is 1200.")):
            modifier = attribution_decision(a, b)
            written = modifier is not None and writes_nand(modifier)
            assert not written, (a, b, modifier)

        # ⛔ …BUT A PLURAL WORD THAT *IS* A RECORD NOUN IS THE DOCUMENT, NOT ITS OWNER (#15652
        # review 15, measured): allowing the determiner's position unconditionally demoted a
        # plural record noun to an owner — the arm's rationale is `Alice`'s spelling, not
        # `minutes`'. Pinned on the VERDICT (#15652 review 16 — an earlier cut pinned the
        # private predicate and justified it with a claim measurement falsified: the head of
        # `the minutes binder report` IS `report`, so nothing was masked).
        minutes_report = attribution_decision(
            "The minutes 2024 report says the rent is 1000.",
            "The minutes 2025 report says the rent is 1200.")
        assert minutes_report is not None, minutes_report
        assert minutes_report["verdict"] == NLI_CONTRADICTION, minutes_report
        assert writes_nand(minutes_report), minutes_report

        # ⛔ THE FORWARD (`according to`) FRAME IS BOUNDED TOO (#15652 review 14, measured): it
        # truncated SILENTLY at the window, so a source it could not finish typing was compared
        # anyway — `… internal finance report for` was a source the leg INVENTED. It refuses to
        # the anonymous frame now, the same rule the backward scan follows.
        forward_cut = claim_type(
            "According to the detailed quarterly internal finance report for January, the "
            "office is in Lisbon.")
        assert forward_cut.anonymous, forward_cut
        assert forward_cut.source is None, forward_cut

        # …while two RECORDS disagreeing on a QUANTITY in the value position do write.
        # ⚠️ A quantity followed by a shared unit ("covers 20 seats" / "… 25 seats") is
        # NOT recognised and abstains: the tail-only test is what keeps a differing
        # PERIOD, YEAR or IDENTIFIER inside the reported content from writing (measured
        # in review, and `period-001` labels that class `nothing`).
        for a, b in (("The report says Q1 revenue was 100.",
                      "The report says Q2 revenue was 100."),
                     ("The lease says the 2024 rent is 1000.",
                      "The lease says the 2025 rent is 1000."),
                     ("The report says the meeting is in Lisbon on Monday.",
                      "The report says the meeting is in Lisbon on Tuesday."),
                     ("The report says the server in Lisbon is fine.",
                      "The report says the server in Porto is fine."),
                     ("Alice's statement says the office is in Lisbon.",
                      "Bob's statement says the office is in Porto.")):
            decided = attribution_decision(a, b)
            assert decided is None or not writes_nand(decided), (a, b, decided)
        seats = attribution_decision(
            "The 2024 lease says the licence limit is 20.",
            "The 2026 lease says the licence limit is 25.")
        assert seats is not None and seats["verdict"] == NLI_CONTRADICTION, seats

    def test_an_adverb_before_the_agent_does_not_write_between_two_witnesses(self) -> None:
        """⛔ THE DECLARED RESIDUAL WAS A WRITE AND A RUNG HOLE, NOT "MERELY UGLY" — now fixed.

        Residual 2 declares the first-token class (an adverb before the agent) and an
        earlier cut of it described the consequence as an ugly identity that still
        separates two agents. Measured on the tree that shipped it, that is false in two
        directions:

        * with a CONJUNCTION before the predicate the agent is dropped by the backward
          scan's ``_SOURCE_STOP`` restart, both sides type ``the lease``, and the pair
          WRITES — the exact class #15646 exists to stop;
        * with no conjunction the leg answers ``None``, which is the rung hole the arm
          exists to close (an armed decider writes through it).

        Both reproduced on a pre-arm tree (measured on `874a93da30`, a commit on `main` before
        this arm: ``contradiction`` with ``writes_nand=True`` over ``the lease`` on both sides,
        and ``None`` respectively) — ⛔ NOT on today's ``origin/main``, which merged an earlier
        version of this arm as `0916465ecf` and answers ``neutral`` for both (measured). This pin carried ``xfail(strict=True)`` while they
        were open; signal (c) — an AGENT preposition read across the span — closes both for
        the ``by``/``through``/``via``/``per`` spellings, so the marker is deleted as the
        xfail reason required and the assertions below are now REQUIRED. What is still open is
        the preposition the agent set does not carry (``Recorded today regarding Alice …``),
        which is the declared residual on #15685 and still needs the structural read.
        """
        from tortoise.connection_dispatch import attribution_decision

        duplicated = attribution_decision(
            "Recorded clearly by Alice but the lease says the rent is 1000.",
            "Recorded clearly by Bob but the lease says the rent is 1200.")
        assert duplicated is not None and not writes_nand(duplicated), duplicated
        untyped = attribution_decision(
            "Reported clearly by Alice the office is in Lisbon.",
            "Reported clearly by Bob the office is in Porto.")
        assert untyped is not None, untyped

    def test_the_armed_rung_cannot_overrule_attribution_and_the_write_gate_follows(
            self) -> None:
        """The MEASURED failure (#15629's run): with a decider armed, the rung answered
        ``contradiction`` for the report pair and a NAND was written. The property must
        gate the DECISION, not only a deterministic band — so the rung is never asked."""
        asked: list[str] = []

        def decider(items):
            asked.extend(item_id for item_id, _text, _offered in items)
            return ({item_id: NLI_CONTRADICTION
                     for item_id, _text, _offered in items}, {"calls": 1})

        report = _batch("Alice said the office is in Lisbon.", "The office is in Porto.")
        verdicts, _stats = triage_pairs(
            question_scope(report, report["entities"]), decider=decider)
        assert [v["verdict"] for v in verdicts] == [NLI_NEUTRAL], verdicts
        assert verdicts[0]["rung"] == "attribution", verdicts[0]
        assert asked == [], asked
        assert not writes_nand(verdicts[0])
        # ⛔ And the extraction arm's own NAND on the pair is vetoed by the same verdict,
        # which is how "nothing is written" holds for the arm that does not read `writes_nand`.
        assert held_pairs(verdicts) == frozenset({frozenset((
            "Alice said the office is in Lisbon.", "The office is in Porto."))})

        # The record pair DOES write, through the same gate.
        # ⛔ BOTH SIDES CARRY BOTH RESOLVED NAMES (`known_names` is read as the pair's
        # UNION), and the entity sets must stay EQUAL: `nand_candidates` forms a pair on
        # the subject set, so putting one side's value on one side only leaves NO pair at
        # all (measured here — `verdicts == []`).
        records = _batch("The 2024 lease says the office is in Lisbon.",
                         "The 2026 lease says the office is in Porto.",
                         entities=(("acme", "lisbon", "porto"),
                                   ("acme", "lisbon", "porto")))
        verdicts, _stats = triage_pairs(
            question_scope(records, records["entities"]), decider=decider)
        assert [v["verdict"] for v in verdicts] == [NLI_CONTRADICTION], verdicts
        assert writes_nand(verdicts[0])

    #: ⛔ A KNOWN WRITE, TRACKED AS A DEFECT RATHER THAN PINNED AS THE EXPECTED OUTPUT
    #: (#15652 review 18, measured; filed as #15667). A report whose SOURCE is a postposed
    #: clause — `"The office is in Lisbon, Alice said."` — is refused to the typer by the
    #: clause-separator rule (`_attribution_frame`), so BOTH sides read as plain assertions,
    #: the leg returns `None`, and the pair reaches the rung. With a decider armed the rung
    #: answers `contradiction` and a NAND is written between two WITNESSES' reports — the
    #: exact class #15646 exists to stop. The assertion below is the behaviour that SHOULD
    #: hold, so `strict=True` reds the suite the day the frame is read and the marker is
    #: removed deliberately; asserting the write instead would pin the defect and make its
    #: repair look like a regression (the repo's test rule).
    @pytest.mark.xfail(
        strict=True,
        reason="#15667: a postposed report frame is untyped, so an armed rung writes a NAND "
               "between two witnesses — this test asserts the target behaviour")
    def test_a_postposed_report_frame_stops_the_rung_writing(self) -> None:
        def decider(items):
            return ({item_id: NLI_CONTRADICTION
                     for item_id, _text, _offered in items}, {"calls": 1})

        report = _batch("The office is in Lisbon, Alice said.",
                        "The office is in Porto, Bob said.")
        verdicts, _stats = triage_pairs(
            question_scope(report, report["entities"]), decider=decider)
        assert [v["verdict"] for v in verdicts] == [NLI_NEUTRAL], verdicts
        assert verdicts and not writes_nand(verdicts[0]), verdicts


class TestTheTwoGuardsCompose:
    """The ONE interaction between `#15645`'s continuity layer and `#15646`'s attribution leg.

    ⛔ Both properties are already proved SEPARATELY — the continuity classes in
    ``TestAContinuityAssertionIsEvidence`` and the typing rule in ``TestAReportIsNotAClaim``.
    What this pins is that they still hold TOGETHER, because the merge put them in ONE
    `elif` chain and the order between them is a decision, stated in `_triage_one`:

        attribution (#15646) → continuity refusal (#15645) → state leg → rung

    Three rows. The first two prove the legs still coexist, in opposite directions, because
    the merge can fail in two directions. ⛔ THEIR VERDICTS ARE NOT NEW — both pairs are
    already pinned by the classes named above — so what they add here is the ``rung``
    assertion: WHICH leg decided, stated as the contrast the third row is read against.

    * **the continuity side** — a declared change marker whose own ``no`` must not bar it
      (``no longer``) must still reach its leg (``rung == "change"``). A ``neutral`` here
      writes nothing, so this failure is a silent MISS rather than a false NAND — which is
      exactly why it needs its own row instead of relying on the false-alarm count.
    * **the attribution side** — two authoritative RECORDS disagreeing. Attribution answers
      (``rung == "attribution"``), nothing else is consulted, and the verdict is a conflict.

    ⛔ ...and the third is the one that pins the ORDER rather than coexistence: a pair BOTH
    legs could take (a report of the same source that also carries a continuity cue). Reversing
    the two arms leaves the first two rows green, so without it the order is untested — that
    row asserts attribution wins, and measures the counterfactual in the same test.
    """

    @staticmethod
    def _verdict(a: str, b: str, *, names: tuple[str, ...] = ("support",), **kwargs):
        from tortoise.connection_dispatch import question_scope, triage_pairs

        batch = {"points": [
            {"content": a, "about_entities": list(names)},
            {"content": b, "about_entities": list(names)},
        ], "events": [], "entities": [{"name": names[0], "kind": ""}],
            "operators": [], "relations": []}
        verdicts, _ = triage_pairs(question_scope(batch, batch["entities"]), **kwargs)
        return verdicts[0]

    def test_a_declared_change_marker_still_reaches_its_leg(self) -> None:
        """`no longer` is a CHANGE, and the token it is spelled with is not a denial."""
        from tortoise.connection_dispatch import NLI_SUPERSEDE

        got = self._verdict(
            "Support is 24 hours for all tiers.",
            "Support is no longer 24 hours for all tiers; it is now 8 hours.")
        assert got["verdict"] == NLI_SUPERSEDE, got
        # ⛔ and it is the STATE leg that decided, not the attribution leg standing in for it
        assert got["rung"] == "change", got

    def test_two_records_disagreeing_is_attributed_not_replaced(self) -> None:
        """The other direction: attribution owns the pair, and it is a CONFLICT."""
        from tortoise.connection_dispatch import NLI_CONTRADICTION

        got = self._verdict(
            "The 2024 lease says the office is in Lisbon.",
            "The 2026 lease says the office is in Porto.",
            names=("office", "lisbon", "porto"))
        assert got["verdict"] == NLI_CONTRADICTION, got
        assert got["rung"] == "attribution", got

    def test_a_pair_BOTH_legs_could_take_is_decided_by_attribution(self, monkeypatch) -> None:
        """⛔ THE ONLY ROW THAT PINS THE **ORDER**, and it is the row this class was missing.

        The two rows above prove the legs coexist; they cannot see the order, because
        neither of their pairs carries a CONTINUITY cue — so a regression that put the
        continuity refusal BEFORE attribution would leave both green (measured: reversing
        the order keeps those two rows, and the eval, identical — it reds THIS row, which is
        the whole reason this row exists). This pair sits in the
        overlap: `b` is a report of the same lease AND it carries a continuity cue
        (`remained`), so BOTH legs can take it — and the shipped order gives the pair to
        ATTRIBUTION (`neutral`, nothing written).

        ⛔ THE DISCRIMINATOR IS IN THE SAME ROW, not asserted by hand: with the attribution
        leg taken out of the chain the SAME pair is `held` by the continuity refusal. So the
        row fails if attribution stops answering this pair, and it fails if the refusal is
        given the pair first — the two directions the order can break in.
        """
        from tortoise import connection_dispatch as cd

        a = "The lease says the office is in Lisbon."
        b = "The lease has remained in force; it says the office is in Porto."

        got = self._verdict(a, b, names=("office", "lisbon", "porto"))
        assert got["verdict"] == cd.NLI_NEUTRAL, got
        assert got["rung"] == "attribution", got
        # the continuity arm did NOT get it: no refusal is recorded on the record
        assert not got.get("continuity_refused"), got

        # ── the counterfactual, in the same test: without the attribution leg in the
        # chain, the continuity refusal takes the pair. That is what "the order decides
        # this pair" MEANS, and it is measured rather than argued.
        monkeypatch.setattr(cd, "_attribution_decides", lambda *a, **k: False)
        without = self._verdict(a, b, names=("office", "lisbon", "porto"))
        assert without["verdict"] == "held", without
        assert without.get("continuity_refused"), without
