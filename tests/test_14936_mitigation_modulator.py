"""#14936 — the mitigation is a signed MODULATOR, neutral exactly 1.0.

Owner ruling 2026-12-09 supersedes the #2315 graded-dampener band. `w_eff = w ×
m`: `m < 1` lowers the link's relevance, `m > 1` raises it, neutral is exactly
1.0. The ladder is geometric (equal steps are equal ratios), so up and down are
equal and opposite in log space, and `increase × decisive` has NO CELL.

Every test here asserts an OUTPUT of the shipped engine (a resolved weight, a
resolved factor, or a refusal), never the shape of a helper. The rows are canned
because the arithmetic must be falsifiable without FalkorDB — the stub mirrors
exactly the three queries `compute_operator_weight` issues, and it uses the
module's own constants instead of literals so it cannot drift from them.
"""

from __future__ import annotations

import math
import types

import pytest

from tortoise.sdk import TortoiseSDK
from tortoise.weights import (
    ANNOTATION_TERM_NEUTRAL,
    MITIGATION_CHARGE_DECREASE,
    MITIGATION_CHARGE_INCREASE,
    MITIGATION_CHARGES,
    MITIGATION_CONFIDENCE_NEUTRAL,
    MITIGATION_MAGNITUDE_DEFAULT,
    MITIGATION_MAGNITUDES,
    MITIGATION_MODULATOR_LADDER,
    MITIGATION_MODULATOR_MAX,
    MITIGATION_MODULATOR_MIN,
    MITIGATION_MODULATOR_NEUTRAL,
    OPERATOR_WEIGHT_MAX,
    annotation_factor,
    compute_operator_weight,
    legacy_mitigation_props,
    legacy_strength_grade,
    mitigation_confidence_scale,
    mitigation_factor_for_strength,
    mitigation_modulator_factor,
    mitigation_modulator_for_row,
    mitigation_multiplier,
)

#: A mitigation row as the read path sees it: (strength, charge, magnitude,
#: confidence). `_row` keeps the call sites readable.
Neutral = ANNOTATION_TERM_NEUTRAL


def _row(charge=None, magnitude=None, *, strength=None, confidence=None):
    return [strength, charge, magnitude, confidence]


def _fake_proj(*, op_type="IMPL", rating=None, op_targets=0, mitigations=()):
    """The three-query shape `compute_operator_weight` reads, canned."""
    rating = _rating(0.5) if rating is None else rating
    rows = [
        [[op_type, *rating]],
        [[op_targets]],
        [[c for c in m] for m in mitigations],
    ]

    def query(_q, params=None):
        return types.SimpleNamespace(result_set=rows.pop(0))

    return types.SimpleNamespace(g=types.SimpleNamespace(query=query))


def _weight(op_type="IMPL", *, rating=None, op_targets=0, mitigations=()):
    return compute_operator_weight(
        _fake_proj(op_type=op_type, rating=rating, op_targets=op_targets,
                   mitigations=mitigations), "op")


#: `rating` is (bias, precision, consistency, directness) with bias INVERTED, so
#: this tuple's mean quality term is exactly `q` (`1 - q, q, q, q`).
def _rating(q):
    return (1.0 - q, q, q, q)


# ── 1. THE BLOCKING DEFECT: a boost is OBSERVABLE at the top of the band ─────
#
# The failure class: `NAND_BASE_WEIGHT (8.0) × 2.0 (operator target) = 16.0`
# already exceeds the 10.0 ceiling, so a modulator applied INSIDE the structural
# product evaluated `16 × 2.0 = 32 → 10` (no change) and `16 × 0.625 = 10 → 10`
# (no change either). The parameter was accepted and changed nothing. The
# annotation factor is PINNED at neutral so a rating can neither supply nor hide
# the movement — this is the modulator's own effect or nothing.

OP_TYPES = ("IMPL", "NAND")
OP_TARGETS = (0, 1)  # 1 = the operator's target is itself an operator (×2)


@pytest.mark.parametrize("op_type", OP_TYPES)
@pytest.mark.parametrize("op_targets", OP_TARGETS)
class TestABoostIsObservable:
    def test_a_boost_raises_the_weight(self, op_type, op_targets):
        base = _weight(op_type, op_targets=op_targets)
        boosted = _weight(op_type, op_targets=op_targets, mitigations=[
            _row(MITIGATION_CHARGE_INCREASE, "strong")])
        assert boosted > base, (
            f"{op_type} (operator targets={op_targets}) at a NEUTRAL annotation "
            f"factor did not move under increase×strong: {base} -> {boosted}. "
            "The boost is being clamped away — the #14936 blocking defect")

    def test_the_boost_is_the_declared_ratio_where_the_band_has_room(
            self, op_type, op_targets):
        base = _weight(op_type, op_targets=op_targets)
        boosted = _weight(op_type, op_targets=op_targets, mitigations=[
            _row(MITIGATION_CHARGE_INCREASE, "strong")])
        expected = min(base * MITIGATION_MODULATOR_MAX,
                       OPERATOR_WEIGHT_MAX * MITIGATION_MODULATOR_MAX)
        assert boosted == pytest.approx(expected), (
            f"{op_type} (operator targets={op_targets}): a boost must be the "
            "declared ×2.00, widened only by the band-expanded ceiling")

    def test_a_moderate_decrease_is_observable(self, op_type, op_targets):
        """×0.625 was the OTHER silent no-op: 16 × 0.625 = 10.0 exactly."""
        base = _weight(op_type, op_targets=op_targets)
        damped = _weight(op_type, op_targets=op_targets, mitigations=[
            _row(MITIGATION_CHARGE_DECREASE, "moderate")])
        assert damped == pytest.approx(base * 0.625), (
            f"{op_type} (operator targets={op_targets}): decrease×moderate "
            f"moved the weight to {damped} instead of {base} × 0.625")


def test_the_structural_ceiling_is_unchanged_without_a_mitigation():
    """The band-expanded ceiling widens boosts only — it is not a new default."""
    for op_type in OP_TYPES:
        for op_targets in OP_TARGETS:
            for q in (0.0, 0.5, 1.0):
                w = _weight(op_type, rating=_rating(q), op_targets=op_targets)
                assert w <= OPERATOR_WEIGHT_MAX, (
                    f"{op_type} (operator targets={op_targets}, q={q}) reached "
                    f"{w} with NO mitigation: {OPERATOR_WEIGHT_MAX} must still "
                    "bound the structural derivation")


# ── 2. DOUBT PULLS TOWARD NEUTRAL FROM EITHER SIDE ───────────────────────────

class TestDoubtPullsTowardNeutral:
    """A counter-argument against the PREMISE does not erase the mitigation.

    It shrinks the effect toward neutral — "no mitigation" — from whichever side
    the declaration was on. Neutral is 1.0, so the two sides converge on 1.0 and
    cross it only in the sense that "toward 1.0" means DOWN for a boost and UP for
    a dampening.
    """

    @pytest.mark.parametrize("magnitude", MITIGATION_MAGNITUDES[:3])
    def test_a_doubted_decrease_moves_UP_toward_neutral(self, magnitude):
        full = mitigation_modulator_factor(
            MITIGATION_CHARGE_DECREASE, magnitude, 0.5)
        doubted = mitigation_modulator_factor(
            MITIGATION_CHARGE_DECREASE, magnitude, 0.35)
        assert full < doubted < MITIGATION_MODULATOR_NEUTRAL, (
            f"decrease×{magnitude}: doubt must pull the factor toward 1.0 "
            f"({full} -> {doubted}), not away from it")

    @pytest.mark.parametrize("magnitude", MITIGATION_MAGNITUDES[:3])
    def test_a_doubted_increase_moves_DOWN_toward_neutral(self, magnitude):
        full = mitigation_modulator_factor(
            MITIGATION_CHARGE_INCREASE, magnitude, 0.5)
        doubted = mitigation_modulator_factor(
            MITIGATION_CHARGE_INCREASE, magnitude, 0.35)
        assert MITIGATION_MODULATOR_NEUTRAL < doubted < full, (
            f"increase×{magnitude}: doubt must pull the factor toward 1.0 "
            f"({full} -> {doubted}), not away from it")

    def test_a_refuted_premise_is_EXACTLY_neutral_on_both_sides(self):
        """ε = 0 → `m ** 0 == 1.0` for every cell.

        This is why the shape is an EXPONENT: `σ·M·ε` would make ε = 0 mean
        "totally irrelevant" instead of "no mitigation".
        """
        for charge in MITIGATION_CHARGES:
            for magnitude in MITIGATION_MODULATOR_LADDER:
                if charge not in MITIGATION_MODULATOR_LADDER[magnitude]:
                    continue
                assert mitigation_modulator_factor(
                    charge, magnitude, 0.0) == 1.0, (
                    f"{charge}×{magnitude} at a refuted premise is not exactly "
                    "neutral")

    def test_the_two_sides_are_equal_and_opposite_in_log_space(self):
        """The ladder is geometric: a symmetric doute moves both sides equally."""
        for magnitude in ("slight", "moderate", "strong"):
            down = math.log(mitigation_modulator_factor(
                MITIGATION_CHARGE_DECREASE, magnitude, 0.5))
            up = math.log(mitigation_modulator_factor(
                MITIGATION_CHARGE_INCREASE, magnitude, 0.5))
            assert down == pytest.approx(-up), (
                f"{magnitude}: ln(decrease) and ln(increase) are not equal and "
                "opposite — the ladder stopped being geometric")


# ── 3. THE ε MAPPING (EP's neutral confidence is 0.5, not 1.0) ───────────────

class TestConfidenceScale:
    def test_ep_neutral_confidence_gets_the_FULL_declared_effect(self):
        """0.5 is EP's neutral (an un-attacked point sits at its prior).

        A raw-confidence reading (no ×2) would silently HALVE every un-argued
        mitigation — the trap this mapping exists for.
        """
        assert mitigation_confidence_scale(0.5) == 1.0
        assert mitigation_modulator_factor(
            MITIGATION_CHARGE_DECREASE, "moderate", 0.5) == 0.625

    def test_refuted_is_exactly_neutral(self):
        assert mitigation_confidence_scale(0.0) == 0.0
        assert mitigation_modulator_factor(
            MITIGATION_CHARGE_DECREASE, "strong", 0.0) == 1.0

    def test_confidence_above_neutral_is_CAPPED(self):
        """Evidence restores a declared effect; it cannot amplify beyond it."""
        for c in (0.5, 0.6, 0.75, 1.0, 5.0):
            assert mitigation_confidence_scale(c) == 1.0, (
                f"confidence {c} was not capped at the declared effect")
        assert mitigation_modulator_factor(
            MITIGATION_CHARGE_INCREASE, "strong", 0.99) == MITIGATION_MODULATOR_MAX

    def test_doubted_interpolates_in_LOG_space(self):
        assert mitigation_confidence_scale(0.4) == pytest.approx(0.8)
        assert mitigation_modulator_factor(
            MITIGATION_CHARGE_DECREASE, "moderate", 0.4) == pytest.approx(
                0.625 ** 0.8)

    def test_both_spellings_of_one_declaration_price_IDENTICALLY(self):
        """⛔ #15666 review P1-1: ε is not optional on the legacy branch.

        `strength=` and the closed pair are documented as ONE declaration, so
        they must agree at EVERY confidence — including a doubted one, where
        the missing ε was invisible to the engine-level suite.
        """
        for confidence in (0.0, 0.4, MITIGATION_CONFIDENCE_NEUTRAL):
            legacy = _weight(mitigations=[_row(strength=0.30, confidence=confidence)])
            declared = _weight(mitigations=[
                _row(MITIGATION_CHARGE_DECREASE, "moderate", confidence=confidence)])
            assert legacy == pytest.approx(declared), (
                f"confidence {confidence}: the legacy spelling priced {legacy} "
                f"but the declared pair priced {declared} — one declaration "
                "with two prices")

    def test_the_legacy_helper_is_the_FULL_EFFECT_price(self):
        """`mitigation_factor_for_strength` is the ladder's cell at ε = 1.

        The read path is `mitigation_modulator_for_row`; it equals this cell at
        neutral confidence AND ABOVE (ε is capped at 1.0), so it is only a
        DOUBTED row that must never be priced from the helper.
        """
        for strength in (0.10, 0.30, 0.375, 0.50):
            full = mitigation_factor_for_strength(strength)
            assert full == mitigation_modulator_factor(
                MITIGATION_CHARGE_DECREASE, legacy_strength_grade(strength),
                MITIGATION_CONFIDENCE_NEUTRAL)
            assert mitigation_modulator_for_row(
                strength=strength,
                confidence=MITIGATION_CONFIDENCE_NEUTRAL) == pytest.approx(full)
            doubted = mitigation_modulator_for_row(strength=strength,
                                                  confidence=0.4)
            assert doubted == pytest.approx(full ** 0.8), (
                f"strength={strength} at confidence 0.4 priced {doubted}, not "
                f"{full} ** 0.8 — the helper is not the ε = 1 cell")
            if full != 1.0:
                assert doubted != pytest.approx(full), (
                    f"a DOUBTED row priced from the helper: strength={strength} "
                    "ignored ε entirely")

    def test_a_REFUTED_premise_leaves_a_legacy_mitigation_EXACTLY_neutral(self):
        """⛔ #15666 review P1-1: ε is not optional on the legacy branch.

        `strength=` and the closed pair are documented as ONE declaration, so
        they must agree at every confidence. Skipping ε on the legacy branch
        left a refuted premise's mitigation dampening ×0.625 while the declared
        spelling of the same grade was exactly neutral — and made
        `tools/migrate_mitigation_ladder.py` move live EP output while calling
        itself bookkeeping.
        """
        for strength in (0.10, 0.30, 0.375, 0.50):
            m = mitigation_modulator_for_row(strength=strength, confidence=0.0)
            assert m == 1.0, (
                f"a refuted premise's legacy strength={strength} mitigation "
                f"still modulated the operator's weight by {m}; "
                "ε = 0 must mean EXACTLY neutral (M ** 0 == 1.0)")

    def test_an_unreadable_confidence_reads_as_neutral_not_as_zero(self):
        for bad in (None, "nonsense", float("nan")):
            assert mitigation_confidence_scale(bad) == 1.0, (
                f"{bad!r} collapsed the declared effect; an unreadable premise "
                "confidence must read as NEUTRAL (full effect), never as 0")


# ── 4. `increase × decisive` IS REFUSED AT THE WRITE DOOR ────────────────────

class TestTheAbsentCellIsRefused:
    def test_the_ladder_has_no_cell(self):
        with pytest.raises(ValueError, match=r"no valid cell|not a declared grade"):
            mitigation_multiplier(MITIGATION_CHARGE_INCREASE, "decisive")

    def test_the_sdk_door_refuses_before_touching_the_graph(self):
        """The ordering is the property: a refusal must write NOTHING.

        `_mitigate_operator` validates the declaration before `_get_point`, so an
        object with no graph at all is enough to prove the door refuses rather
        than evaluating a number and complaining later.
        """
        with pytest.raises(ValueError, match="no valid cell"):
            TortoiseSDK._mitigate_operator(
                object(), "op-1", "why", charge="increase", magnitude="decisive")

    def test_an_unknown_grade_is_refused_too(self):
        with pytest.raises(ValueError, match="not a declared grade"):
            TortoiseSDK._mitigate_operator(
                object(), "op-1", "why", charge="decrease", magnitude="a bit")

    def test_an_unknown_CHARGE_is_named_as_the_fault(self):
        """⛔ #15666 review P2-5: name the field that is actually wrong.

        Both `KeyError`s used to funnel into the `increase × decisive` message,
        so `charge='up' × 'slight'` told the caller to change a MAGNITUDE that
        was valid. The two faults need two answers or the correction sends the
        caller round a second round trip.
        """
        with pytest.raises(ValueError) as exc:
            mitigation_multiplier("up", "slight")
        msg = str(exc.value)
        assert "not a declared charge" in msg, msg
        assert "decrease, increase" in msg, msg
        assert "no valid cell" not in msg, msg
        # …and the genuine hole still says WHAT to change.
        with pytest.raises(ValueError) as hole:
            mitigation_multiplier(MITIGATION_CHARGE_INCREASE, "decisive")
        assert "no valid cell" in str(hole.value), hole.value

    def test_a_stored_hole_never_resolves_to_a_down_shift(self):
        """Only a raw graph write can create the pair; the READ must not invert it.

        A read path cannot raise (it runs per neighbour inside EP), so the hole
        clamps to the strongest VALID up-step. Rescaling it would hand the
        strongest possible DOWN-shift to a caller who asked for UP.
        """
        m = mitigation_modulator_for_row(None, "increase", "decisive", 0.5)
        assert m == MITIGATION_MODULATOR_MAX, (
            f"a stored increase×decisive resolved to {m}; a boost must never "
            "come back as a dampening")

    def test_the_mcp_door_offers_closed_choices_and_no_free_number(self):
        """The CLOSED pair is the spelling the serving door points at.

        ⚠️ RE-KEYED, and the re-key rests on two RECORDED rules, not on an
        unrecorded ruling. This row used to assert `"strength" not in live`
        outright, which was the #14936 ruling as written: the agent-facing
        modulation door must not offer a free number.

        What changed is the CALL SHAPE, not the vocabulary, and the reason is
        recorded in this tree:

          * `CONTRIBUTING.md` (`The MCP tool surface and public SDK methods
            cannot grow by accident`) makes a served tool's contract something a
            caller is entitled to keep; withdrawing a keyword from a door that is
            still served hands every pre-#14936 caller a `TypeError` — a crash,
            not a refusal — which is the shape of defect the surface rule exists
            to prevent;
          * `weights.py` (`legacy_strength_grade`) records what a legacy number
            MEANS: always `decrease`, never a boost, never `decisive`.

        So `strength` answers again, as a DEPRECATED amount that LOWERS relevance,
        and #14936's actual ruling is preserved — nothing here is a free number
        offered as an equal choice. The row asserts THREE halves here; a re-added
        free number cannot satisfy them by itself:

          * the closed pair is still OFFERED on the live door;
          * the free number is marked DEPRECATED in the door's own docstring —
            the text a maintainer reads before changing this door;
          * the SERVED description (what an agent reads in `tools/list`, and the
            only place it can read it) still says the alias is deprecated, so the
            elicitation the ruling killed is not silently restored beside it.

        The FOURTH half — that the alias CANNOT BOOST — is asserted where the
        behaviour lives rather than here; see the note at the end of this row.
        """
        import inspect

        from tortoise.mcp_server import (
            tortoise_adjust_relationship,
            tortoise_mitigate_operator,
        )
        from tortoise.tool_registry import TOOL_REGISTRY

        live = inspect.signature(tortoise_adjust_relationship).parameters
        for closed in ("magnitude", "charge"):
            assert closed in live, (
                f"the live modulation door does not offer the closed choice "
                f"{closed!r} — the pointer leads to a free number")
        # present, defaulted, and DOCUMENTED as the compatibility path.
        assert "strength" in live, (
            "the deprecated `strength` alias is gone again — callers written "
            "before #14936 get a TypeError instead of a compat path")
        assert live["strength"].default is None
        assert "DEPRECATED" in (inspect.getdoc(tortoise_adjust_relationship) or ""), (
            "the door accepts `strength` without saying it is deprecated")
        served = [t for t in TOOL_REGISTRY if t.name == "tortoise_adjust_relationship"]
        assert served, "tortoise_adjust_relationship is no longer served"
        assert "deprecated" in served[0].description.lower(), (
            "the served description no longer marks `strength` as deprecated — an "
            "agent reading tools/list sees it as an equal option, which is the "
            "#14936 elicitation returning through the description")
        # ⛔ The half that keeps the RULING, not just its wording: a compatibility
        # alias for a dampening amount must not be a route to a boost. ⚠️ THE
        # ASSERTION LIVES WHERE THE BEHAVIOUR DOES, and deliberately not here:
        # this row used to call the private `_strength_alias_to_modulator` over
        # five values, which pinned a HELPER'S NAME rather than the promise —
        # inlining the mapper into the door, or moving it beside the rule it
        # delegates to (`weights.legacy_strength_grade`, the "one rule, one home"
        # its own comment names), would have redded it with no behaviour change.
        # The same property is driven through the PUBLIC door, over a 144-value
        # sweep, in
        # `tests/test_15750_strength_compat.py::test_the_alias_can_never_boost` —
        # a strictly wider sweep of the same promise, at the grain the product
        # actually promises. Removing the loop here deletes an ASSUMPTION about
        # the implementation, not coverage of the ruling.
        retired = inspect.signature(tortoise_mitigate_operator).parameters
        assert "magnitude" in retired and "charge" in retired, (
            "the retired door must accept the closed pair too — the pointer "
            "names it as the replacement spelling")


# ── 5. MIGRATION OF EXISTING `mitigation_strength` ROWS ──────────────────────

class TestLegacyMigration:
    @pytest.mark.parametrize("strength,grade", [
        (0.10, "slight"),
        (0.293, "slight"),
        (0.294, "moderate"),
        (0.30, "moderate"),
        (0.441, "moderate"),
        (0.442, "strong"),
        (0.50, "strong"),
        # Out of band clamps to the legacy band edges, exactly as the old
        # reader did — never off the ladder.
        (0.0, "slight"),
        (0.99, "strong"),
        (-3.0, "slight"),
        (None, "moderate"),  # the documented mid-band fallback
    ])
    def test_the_documented_mapping(self, strength, grade):
        assert legacy_strength_grade(strength) == grade

    def test_a_legacy_row_NEVER_becomes_decisive(self):
        """The strongest legacy declaration was ×0.50 = exactly `strong`.

        Reaching ×0.10 would manufacture a dampening the author never declared.
        """
        grades = {legacy_strength_grade(s / 1000.0) for s in range(0, 1001)}
        assert "decisive" not in grades

    def test_the_migrated_row_keeps_the_raw_number(self):
        props = legacy_mitigation_props(0.30)
        assert props == {
            "mitigation_charge": "decrease",
            "mitigation_magnitude": "moderate",
            "legacy_strength": 0.30,
        }, "the raw value must survive the mapping as `legacy_strength`"

    @pytest.mark.parametrize("confidence", [0.0, 0.4, MITIGATION_CONFIDENCE_NEUTRAL])
    def test_the_migration_round_trips_through_the_engine(self, confidence):
        """A migrated row prices exactly as the un-migrated row did.

        The migration must be INVISIBLE to EP: it records the declaration, it
        does not change the weight. ⛔ At EVERY confidence, not only neutral —
        the old form of this test passed `confidence=NEUTRAL` to the migrated
        row alone, which is exactly why it could not see the legacy branch's
        missing ε (#15666 review P1-1).
        """
        for strength in (0.10, 0.30, 0.50):
            before = _weight(mitigations=[_row(strength=strength,
                                               confidence=confidence)])
            props = legacy_mitigation_props(strength)
            after = _weight(mitigations=[_row(props["mitigation_charge"],
                                             props["mitigation_magnitude"],
                                             confidence=confidence)])
            assert before == pytest.approx(after), (
                f"migrating a {strength} row changed its weight "
                f"({before} -> {after})")

    def test_the_projection_of_each_down_grade_is_a_fixed_point(self):
        """A derived strength re-grades to the grade it came from.

        `mitigation_strength` is still written beside a declared pair for the
        strength-only readers, so the projection must not drift off the row.
        """
        for magnitude in ("slight", "moderate", "strong"):
            strength = 1.0 - MITIGATION_MODULATOR_LADDER[magnitude][
                MITIGATION_CHARGE_DECREASE]
            assert legacy_strength_grade(strength) == magnitude
            assert mitigation_factor_for_strength(strength) == pytest.approx(
                MITIGATION_MODULATOR_LADDER[magnitude][MITIGATION_CHARGE_DECREASE])


# ── The declarations themselves, pinned where the numbers are ────────────────

def test_the_declared_ladder_is_the_ruling():
    assert MITIGATION_MODULATOR_LADDER == {
        "slight":   {"decrease": 0.80, "increase": 1.25},
        "moderate": {"decrease": 0.625, "increase": 1.60},
        "strong":   {"decrease": 0.50, "increase": 2.00},
        "decisive": {"decrease": 0.10},
    }
    assert (MITIGATION_MODULATOR_MIN, MITIGATION_MODULATOR_MAX) == (0.10, 2.00)
    assert (MITIGATION_CHARGE_DECREASE, MITIGATION_CHARGE_INCREASE,
            MITIGATION_MAGNITUDE_DEFAULT) == ("decrease", "increase", "moderate")


def test_stacking_is_max_DISPLACEMENT_not_a_product():
    """v1: `max |ln m|`, so a second mitigation cannot cancel the first.

    A product would let a ×2.00 and a ×0.50 erase each other to exactly neutral —
    two mitigations silently producing "no mitigation at all".
    """
    both = _weight(mitigations=[_row(MITIGATION_CHARGE_INCREASE, "strong"),
                                _row(MITIGATION_CHARGE_DECREASE, "strong")])
    assert both == pytest.approx(_weight(mitigations=[
        _row(MITIGATION_CHARGE_DECREASE, "strong")])), (
        "an equal-and-opposite pair multiplied to neutral instead of letting the "
        "strongest displacement govern")

    # The larger displacement governs, whichever side it is on.
    assert _weight(mitigations=[
        _row(MITIGATION_CHARGE_DECREASE, "slight"),
        _row(MITIGATION_CHARGE_INCREASE, "strong")]) == pytest.approx(
        _weight(mitigations=[_row(MITIGATION_CHARGE_INCREASE, "strong")]))
    assert _weight(mitigations=[
        _row(MITIGATION_CHARGE_DECREASE, "decisive"),
        _row(MITIGATION_CHARGE_INCREASE, "slight")]) == pytest.approx(
        _weight(mitigations=[_row(MITIGATION_CHARGE_DECREASE, "decisive")]))


def test_a_symmetric_pair_ties_DOWN_in_both_row_orders():
    """The tie-break must fire for EVERY grade in BOTH row orders.

    ⛔ #15666 review P2-A: `strong` is the only symmetric pair whose log
    magnitudes are exact reciprocals. At `slight`/`moderate` the two `|ln m|`
    differ in the last digit (5.6e-17), so an `==` tie-break let the BOOST win —
    the opposite of the documented "doubt beats enthusiasm" (measured on the
    reviewed head: ×1.25 and ×1.60 were returned for both orders).
    """
    for magnitude in ("slight", "moderate", "strong"):
        down_only = _weight(mitigations=[
            _row(MITIGATION_CHARGE_DECREASE, magnitude)])
        for rows in ([_row(MITIGATION_CHARGE_DECREASE, magnitude),
                      _row(MITIGATION_CHARGE_INCREASE, magnitude)],
                     [_row(MITIGATION_CHARGE_INCREASE, magnitude),
                      _row(MITIGATION_CHARGE_DECREASE, magnitude)]):
            assert _weight(mitigations=rows) == pytest.approx(down_only), (
                f"a symmetric {magnitude} pair did not tie DOWN (rows: "
                f"{[r[1] for r in rows]}): the tie-break is not firing, so the "
                "governing modulator depends on which row the graph returns "
                "first")


def test_an_operator_with_no_mitigation_is_untouched():
    assert _weight() == pytest.approx(1.0)
    # A mitigation row that declares nothing reads as the documented default,
    # never as neutral — neutral is expressed by the mitigation being ABSENT.
    assert _weight(mitigations=[_row()]) == pytest.approx(
        mitigation_factor_for_strength(None))


def test_an_unknown_operator_reads_as_neutral():
    """The read's TOTALITY guard: a node that is not there prices at 1.0.

    `compute_operator_weight` returns 1.0 when the opening query yields no row
    (a deleted operator, a stale id reached during propagation). It is the guard
    #14936's rewrite of the suite dropped: the canned `_fake_proj` always
    returns an identity row, so nothing exercised `if not rows`. Restored from
    the deleted `test_weights_mitigation.py::test_unknown_operator_returns_1`
    as a behaviour test on the shipped engine, and independently re-added as
    #15666 review P2-4 by the other fix lane — the two are ONE behaviour, so
    they are ONE test rather than two that must drift together.

    The stub returns `[]` for EVERY query, which also proves the return is
    EARLY: a code path that went on to read `rows[0]` would raise instead of
    pricing 1.0.
    """
    def empty_query(_q, params=None):
        return types.SimpleNamespace(result_set=[])

    proj = types.SimpleNamespace(g=types.SimpleNamespace(query=empty_query))
    assert compute_operator_weight(proj, "no-such-operator") == 1.0, (
        "an unknown operator id must read as the NEUTRAL weight, not raise and "
        "not inherit a modulator")


@pytest.mark.parametrize("magnitude", ("slight", "moderate", "strong"))
def test_the_tie_break_holds_for_EVERY_symmetric_pair(magnitude):
    """#14936 review P2-A: on a ``|ln m|`` tie the DOWN side governs — all three.

    The ladder's symmetric pairs are exact reciprocals in ARITHMETIC, not in
    IEEE-754: `abs(log(0.80))` and `abs(log(1.25))` differ in their last bits, so
    a float-equality tie test let the UP side win 2 of the 3 pairs (measured
    "56 % swing in the wrong direction on `decrease×slight` +
    `increase×slight`"). The tie is therefore compared within a tolerance in log
    space, and the result must not depend on the row order out of the graph.
    """
    down = _weight(mitigations=[_row(MITIGATION_CHARGE_DECREASE, magnitude)])
    up = _weight(mitigations=[_row(MITIGATION_CHARGE_INCREASE, magnitude)])
    assert down < up, "fixture: the pair must be symmetric"
    for first, second in ((MITIGATION_CHARGE_DECREASE, MITIGATION_CHARGE_INCREASE),
                          (MITIGATION_CHARGE_INCREASE, MITIGATION_CHARGE_DECREASE)):
        both = _weight(mitigations=[_row(first, magnitude), _row(second, magnitude)])
        assert both == pytest.approx(down), (
            f"{magnitude} tie resolved to {both} (down={down}, up={up}) in row "
            f"order {first}/{second} — doubt must beat enthusiasm, and the choice "
            "must not depend on the graph's row order")


def test_the_annotation_factor_is_still_neutral_by_default():
    """The control for test 1: `_rating(0.5)` must be exactly 1.0.

    Without this the boost assertions above could be measuring a rating band
    rather than the modulator.
    """
    assert annotation_factor(*_rating(0.5)) == 1.0


# ── 6. END TO END: the declared pair is WRITTEN and the engine consumes it ───
#
# Everything above is arithmetic on canned rows. This section is the only place
# that proves the WRITE side reaches the READ side: a real graph, the real
# writer, and the weight the propagation path actually folds
# (`TortoiseEP._affected_factors`), so a rename or a dropped property cannot
# leave the features green and inert.

import os  # noqa: E402
import uuid  # noqa: E402

import pytest as _pytest  # noqa: E402

from tests import _live_utils  # noqa: E402

_DB_URI = _live_utils.docker_uri("tortoise_test_mit14936")
_LIVE = False
_OLD_URI = os.environ.get("TORTOISE_DB_URI")
try:
    os.environ["TORTOISE_DB_URI"] = _DB_URI
    from tortoise.sdk import TortoiseSDK as _ProbeSDK

    _probe = _ProbeSDK()
    _probe._get_proj().g.query("RETURN 1")
    _probe.close()
    _LIVE = True
# A rename in a seam this probe touches must NOT read as "storage unavailable":
# that is how a retirement hides for a wave (#13899, #14125). Only genuine
# transport/driver failures fall through.
except (AttributeError, NameError, TypeError, ImportError):
    raise
except Exception:
    _LIVE = False
finally:
    if _OLD_URI is not None:
        os.environ["TORTOISE_DB_URI"] = _OLD_URI
    else:
        os.environ.pop("TORTOISE_DB_URI", None)


@_pytest.mark.skipif(not _LIVE, reason="Live FalkorDB (Docker) not available")
class TestEndToEnd:
    @pytest.fixture(autouse=True)
    def _uri(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_DB_URI", _DB_URI)

    def _chain(self, sdk):
        src = sdk._create_point("statement", "T0 source", status="live", dedup=False)
        sdk._set_point_baseline(src["id"], 10, 1)
        claim = sdk._create_point("statement", "Downstream claim", status="live",
                                  dedup=False)
        op = sdk._create_operator("IMPL", src["id"], [claim["id"]])
        return claim, op["id"]

    def _weight(self, sdk, op_id, claim_id):
        from tortoise.ep import TortoiseEP
        for factor in TortoiseEP(sdk._get_proj())._affected_factors({claim_id}):
            if factor[0] == op_id:
                return factor[3]
        raise AssertionError(f"operator {op_id} has no resolved factor")

    def test_a_declared_boost_is_stored_and_priced(self):
        from tortoise.sdk import TortoiseSDK
        sdk = TortoiseSDK(db_path=None, namespace=f"test_mit14936_{uuid.uuid4().hex[:8]}")
        claim, op_id = self._chain(sdk)
        base = self._weight(sdk, op_id, claim["id"])
        sdk._mitigate_operator(op_id, "this bears on it more than it looks",
                               charge="increase", magnitude="strong")
        mit = sdk._get_proj().g.query(
            "MATCH (o:Point {id:$id})-[:mitigated_by]->(m:Point) "
            "RETURN m.mitigation_charge, m.mitigation_magnitude, "
            "m.mitigation_strength", params={"id": op_id}).result_set
        assert mit == [["increase", "strong", 0.1]], (
            "the declared pair and its derived legacy projection did not both "
            f"land on the mitigation Point: {mit}")
        assert self._weight(sdk, op_id, claim["id"]) == _pytest.approx(
            base * MITIGATION_MODULATOR_MAX), (
            "the boost was stored but the engine did not price it")

    def test_a_declared_dampening_is_stored_and_priced(self):
        from tortoise.sdk import TortoiseSDK
        sdk = TortoiseSDK(db_path=None, namespace=f"test_mit14936_{uuid.uuid4().hex[:8]}")
        claim, op_id = self._chain(sdk)
        base = self._weight(sdk, op_id, claim["id"])
        sdk._mitigate_operator(op_id, "barely relevant", charge="decrease",
                              magnitude="decisive")
        assert self._weight(sdk, op_id, claim["id"]) == _pytest.approx(base * 0.10)

    def test_a_legacy_reassertion_RETRACTS_the_declared_pair(self):
        """The LAST write governs, whichever spelling it used (#15666 review P1).

        Before the fix a `strength=` call on a node that already carried a
        declared pair stored the number, echoed it back, and left EP pricing the
        OLD declaration — `mitigation_modulator_for_row` prefers the pair over
        `mitigation_strength`, so the caller's dampening was silently ignored.
        Measured shape: `increase × strong` (w × 2.0) re-asserted with
        `strength=0.5` kept w × 2.0 while the reply said 0.5.
        """
        from tortoise.sdk import TortoiseSDK
        sdk = TortoiseSDK(db_path=None, namespace=f"test_mit14936_{uuid.uuid4().hex[:8]}")
        claim, op_id = self._chain(sdk)
        base = self._weight(sdk, op_id, claim["id"])

        sdk._mitigate_operator(op_id, "bears on it more", charge="increase",
                               magnitude="strong")
        assert self._weight(sdk, op_id, claim["id"]) == _pytest.approx(
            base * MITIGATION_MODULATOR_MAX)
        first = sdk._get_proj().g.query(
            "MATCH (o:Point {id:$id})-[:mitigated_by]->(m:Point) RETURN m.id",
            params={"id": op_id}).result_set

        # The legacy spelling now RETRACTS the declaration it supersedes.
        sdk._mitigate_operator(op_id, "barely bears on it now", strength=0.5)
        stored = sdk._get_proj().g.query(
            "MATCH (o:Point {id:$id})-[:mitigated_by]->(m:Point) "
            "RETURN m.id, m.mitigation_charge, m.mitigation_magnitude, "
            "m.mitigation_strength", params={"id": op_id}).result_set
        assert len(stored) == 1, stored
        mit_id, charge, magnitude, strength = stored[0]
        assert mit_id == first[0][0], (
            "the re-assertion minted a second mitigation instead of updating "
            f"the current one: {first} -> {stored}")
        assert (charge, magnitude) == (None, None), (
            "the superseded declaration survived the legacy write: "
            f"charge={charge!r} magnitude={magnitude!r} strength={strength!r}")
        assert float(strength) == _pytest.approx(0.5), strength
        # ...and the weight is the one the caller asked for, not the stale boost.
        assert self._weight(sdk, op_id, claim["id"]) == _pytest.approx(base * 0.50), (
            "the legacy write stored 0.5 but the engine did not price it")
