"""Operator weight computation for EP factors (#6742).

Derives w from graph structure: mitigation status, edge density,
context tags, and optionally post-convergence message strengths.

MITIGATION CONVENTION — single source of truth (#2315 as AMENDED by the
#14936 owner ruling of 2026-12-09: a mitigation is a signed MODULATOR of the
link's relevance, neutral exactly 1.0 — it is not a one-way dampener):

* A mitigation is a Point attached to an OPERATOR via
  ``(op:Point {is_operator:true})-[:mitigated_by]->(m:Point)`` (ONTOLOGY
  §3.9/§8). The operator mediates an IMPL/NAND edge between two claims.
* ⛔ THE RULING THAT SUPERSEDES THE OLD BAND. #2315 (2026-09-07) declared a
  GRADED DAMPENER, strength ∈ [0.10, 0.50], ``w_eff = w * (1 - strength)``: it
  could say "somewhat less relevant" and nothing else — not "irrelevant"
  (≈0), not "especially relevant" (>1). The owner's 2026-12-09 ruling replaces
  that band with a MODULATOR whose baseline is **exactly 1.0 = neutral**, going
  DOWN (less relevant) or UP (more relevant). A mitigation is still never a
  refutation and never a NAND: it moves how much the connection BEARS on the
  matter, which is a different axis from whether the connection is true (two
  claims can both be true and irrelevant to each other).
* A mitigation declares a CHARGE — ``increase`` (raise relevance) or
  ``decrease`` (lower it) — and a MAGNITUDE. The ladder is GEOMETRIC, so up
  and down are equal and opposite in log space:

  | magnitude  | ``decrease`` | ``increase`` |
  |------------|--------------|--------------|
  | ``slight`` | ×0.80        | ×1.25        |
  | ``moderate`` | ×0.625      | ×1.60        |
  | ``strong`` | ×0.50        | ×2.00        |
  | ``decisive`` | ×0.10      | **no cell — REFUSED at the write door** |

  ``ln`` steps are ±0.223 / ±0.470 / ±0.693. ASYMMETRIC AT THE EXTREMES ON
  PURPOSE: relevance has a floor (zero bearing) and no ceiling above "fully
  bearing", so ``decisive`` reaches nearly-neutral-down while up stops at ×2.
  ``increase × decisive`` has NO VALID CELL — the ladder simply has no such
  entry, and :func:`mitigation_multiplier` raises rather than answering: a
  formula that "helpfully" rescaled it would hand the strongest possible
  DOWN-shift to a caller who asked for UP. The write door refuses it too.
* ⛔ ``m = M ^ ε``, NEVER ``σ·M·ε``. The exponent is what makes ε = 0 mean
  EXACTLY NEUTRAL (any M^0 = 1); a product would make ε = 0 mean "totally
  irrelevant", which is the opposite end. ε is the attenuation scale from the
  mitigating PREMISE's own EP confidence:

      ε = clamp(2 × confidence, 0, 1)

  EP's neutral confidence is **0.5**, not 1.0 (an un-attacked point sits at its
  prior), so reading raw confidence as ε would silently HALVE every un-argued
  mitigation. 0.5 → 1.0 (the full declared effect); 0.4 (doubted) → 0.8
  (shrinks toward neutral); 0.0 (refuted) → 0.0 (**exactly neutral**); ≥0.5 is
  CAPPED at 1.0 — evidence can RESTORE a declared effect, it can never amplify
  beyond it. Doubt about the reason therefore pulls the effect toward neutral
  from whichever side it was on, which is the ruling: neutral IS "no
  mitigation", so a weaker reason means less reason to modulate.
* ⛔ THE MITIGATION SENDS NO EP MESSAGE, AND ITS OWN CONFIDENCE IS NOT ITS OWN
  BELIEF EVIDENCE (ONTOLOGY §2: "it contributes no confidence of its own").
  Nothing in this module emits or routes a message from the mitigation Point;
  ``m.confidence`` is read as an ATTENUATION SCALE on the operator's weight
  (ε above), never fused into the operator's potential and never replaced by
  it. The mitigation Point keeps its own Beta prior like any other claim; the
  two numbers answer different questions and are not interchangeable.
* WHERE IT APPLIES — the modulator is applied AFTER the structural
  derivation and its clamp, then re-clamped to the band-expanded ceiling
  (see ``compute_operator_weight``). Applied inside the structural product it
  was a SILENT NO-OP at the top of the range: ``NAND_BASE_WEIGHT × 2.0 = 16.0``
  already exceeds ``OPERATOR_WEIGHT_MAX`` (10.0), so every boost became
  ``16 × 2.0 = 32 → 10`` and every dampener down to ×0.625 (``slight``:
  ``16 × 0.80 = 12.8``; ``moderate``: ``16 × 0.625 = 10.0``) landed on 10.0
  too — only ``strong`` (``16 × 0.50 = 8.0``) moved at all. That
  is the defect the placement exists to close, pinned by
  ``tests/test_14936_mitigation_modulator.py`` for EVERY ``op_type``.
* STACKING (v1): ``max |ln m|`` — the strongest DISPLACEMENT governs and
  modulators never multiply together, which preserves the #2315 no-stacking
  ruling in a world where "strongest" is no longer a scalar order. On a tie —
  meaning within :data:`MITIGATION_TIE_TOLERANCE` in log space, NOT an exact
  ``==``, which resolved a symmetric ``slight``/``moderate`` pair UP — the DOWN
  side governs (doubt beats enthusiasm), so the choice cannot depend on the
  graph's row order. See ``_strongest_modulator``.
* LEGACY ROWS. ``mitigation_strength`` (the #2315 number) is still read and
  still written: :func:`legacy_strength_grade` maps it onto the ``decrease``
  ladder (``s ≤ 0.293 ⇒ slight``, ``≤ 0.441 ⇒ moderate``, else ``strong`` — and
  NEVER ``decisive``), and a write that declares a charge+pair also stores the
  number as a DERIVED down-only projection so a strength-only reader can
  never see a boost as a dampening. :func:`mitigation_modulator_for_row` is
  that whole resolution.
* A mitigation prices the operator from its **live** state only: a
  mitigation Point that is terminal (`retracted` / `superseded` /
  `outdated` / `archived`, or carrying the legacy `outdated` flag) — or
  `draft` — contributes NOTHING, so retracting a mitigation restores the
  operator's undamped weight. Deleting the mitigation is never required to
  stop the dampening (#9962: `retract_point` and `delete_point` differ in
  what they REMOVE, never in whether the EP contribution stops). A legacy /
  imported mitigation with no stored `status` reads as live.
* The declaration is NOT how true the reason is and is NOT fused into the
  mitigation point's own Beta prior (#2199 knock-on decision 3: the number
  modulates the OPERATOR's weight, not the reason's belief).
* Out-of-range values clamp rather than raise on READ (defensive —
  legacy/experimental writers predate every convention): an out-of-band
  ``mitigation_strength`` clamps to the legacy band edges; a stored
  ``increase × decisive`` pair — which only a raw graph write can create —
  clamps to the strongest valid up-step (``increase × strong``) rather than
  silently inverting the charge; an unreadable declaration falls back to the
  documented default (``decrease × moderate``). The write doors validate and
  REFUSE instead.

Every other doc site (sdk._mitigate_operator, MCP tortoise_mitigate_operator,
skills/how-to-use-tortoise, tortoise/onboarding, graph-scripts/decide.py,
commit_ops, audit, docs/ONTOLOGY.md §3.9) references THIS docstring for the
ladder + formula.
"""

import math

# ``MITIGATION_STRENGTH_DEFAULT`` is DECLARED in ``live.py`` (#9962): the
# assertion-identity predicate there must price an absent strength exactly as
# this module does, and ``live`` is the leaf. Re-exported through this module's
# namespace because the band below is what callers import.
from .live import MITIGATION_STRENGTH_DEFAULT, _live_only

# ── Mitigation strength band (#2315) ──────────────────────────────────
MITIGATION_STRENGTH_MIN = 0.10  # legacy band: weakest sanctioned dampening
MITIGATION_STRENGTH_MAX = 0.50  # legacy band: strongest sanctioned dampening
# Mid-band fallback for a legacy/imported mitigation Point whose
# ``mitigation_strength`` property is missing (mitigate_operator always
# writes it; pre-convention imports may not). Matches graph-scripts/
# decide.py's default strength. Conservative, never silent-max.
# ⛔ #9962: the ONE declaration lives in ``live.py`` (imported above) —
# ``live.same_mitigation_assertion`` has to agree with this read rule, and a
# second copy here is how the identity check and the modulator would drift.

# ── The mitigation modulator (#14936 owner ruling 2026-12-09) ─────────
# Baseline is EXACTLY 1.0. `m < 1` lowers the link's relevance, `m > 1` raises
# it. The ladder below is the declared band; the docstring is its rationale.
MITIGATION_MODULATOR_NEUTRAL = 1.0

MITIGATION_CHARGE_DECREASE = "decrease"
MITIGATION_CHARGE_INCREASE = "increase"
MITIGATION_CHARGES = (MITIGATION_CHARGE_DECREASE, MITIGATION_CHARGE_INCREASE)
MITIGATION_MAGNITUDES = ("slight", "moderate", "strong", "decisive")
# The MCP door's defaults ("the tool's default is DOWNWARD, moderate"): an
# absent declaration and a caller who expressed no magnitude both land here.
MITIGATION_CHARGE_DEFAULT = MITIGATION_CHARGE_DECREASE
MITIGATION_MAGNITUDE_DEFAULT = "moderate"

# magnitude → charge → multiplier. ``decisive`` has NO ``increase`` key on
# purpose: the absence IS the ruling (see the module docstring). Do not "fix"
# the KeyError it produces by inventing a value — a formula that answered here
# would return the strongest DOWN-shift to a caller who asked for UP.
MITIGATION_MODULATOR_LADDER: dict[str, dict[str, float]] = {
    "slight":   {"decrease": 0.80, "increase": 1.25},
    "moderate": {"decrease": 0.625, "increase": 1.60},
    "strong":   {"decrease": 0.50, "increase": 2.00},
    "decisive": {"decrease": 0.10},
}
# The declared extremes of the modulator band, DERIVED from the ladder rather
# than typed again: the final weight clamp is widened by exactly these, so a
# renamed cell cannot leave the clamp and the ladder disagreeing.
MITIGATION_MODULATOR_MIN = MITIGATION_MODULATOR_LADDER["decisive"]["decrease"]
MITIGATION_MODULATOR_MAX = MITIGATION_MODULATOR_LADDER["strong"]["increase"]

#: ε's two declared numbers: EP's neutral confidence (an un-attacked point sits
#: at its prior) and the scale that maps it onto the full declared effect.
MITIGATION_CONFIDENCE_NEUTRAL = 0.5
MITIGATION_CONFIDENCE_SCALE = 2.0

#: How close two ``|ln m|`` magnitudes must be to count as a TIE in the
#: stacking rule (``_strongest_modulator``). Adjacent grades differ by ≥0.22 in
#: log space (``ln 1.25 = 0.223``), so this tolerance cannot absorb a real
#: ordering — and it is what the documented "doubt beats enthusiasm" tie-break
#: needs, because a symmetric pair is only an EXACT reciprocal for ``strong``:
#: ``ln 0.80`` and ``ln 1.25`` differ in the last digit (measured 5.6e-17), so
#: an exact comparison silently resolved ``slight``/``moderate`` ties UP.
MITIGATION_TIE_TOLERANCE = 1e-9

#: Legacy-strength → ladder grade. The thresholds are the GEOMETRIC MIDPOINTS
#: of the adjacent ``decrease`` multipliers, expressed on the #2315 strength
#: scale ``s = 1 - factor``: sqrt(0.80 × 0.625) = 0.70711 → s = 0.29289, and
#: sqrt(0.625 × 0.50) = 0.55902 → s = 0.44098. A legacy row therefore keeps the
#: effect CLOSEST to the one it declared, and can never reach ``decisive``
#: (the largest in-band strength is 0.50 → factor 0.50 → ``strong``).
MITIGATION_LEGACY_SLIGHT_MAX = 0.293
MITIGATION_LEGACY_MODERATE_MAX = 0.441


def legacy_strength_grade(strength: float | None) -> str:
    """Map a pre-#14936 ``mitigation_strength`` onto a ``decrease`` magnitude.

    THE MIGRATION RULE, in one place: ``s ≤ 0.293 ⇒ slight``, ``s ≤ 0.441 ⇒
    moderate``, else ``strong``. The thresholds are the geometric midpoints of
    the adjacent ladder steps on the legacy strength scale (module constants
    above), so a migrated row lands on the step whose effect is nearest the one
    it declared.

    Three properties are load-bearing:

    * **Never ``decisive``.** The legacy band caps at 0.50 (factor 0.50 =
      exactly ``strong``), so no migrated row may jump to ×0.10 — that would
      strengthen a dampening the author never declared.
    * **Never a boost.** A legacy number can only have meant "less relevant",
      so the charge is always ``decrease``; a boost requires a new declaration.
    * **Out-of-band clamps, absent defaults.** A legacy 0.0/0.99 clamps to the
      band edges (0.10 → ``slight``, 0.99 → ``strong``) exactly as the old
      reader did, and a missing strength reads as
      ``MITIGATION_STRENGTH_DEFAULT`` (0.30 → ``moderate``), which is the
      mid-band fallback the old convention documented.
    """
    if strength is None:
        strength = MITIGATION_STRENGTH_DEFAULT
    s = min(max(float(strength), MITIGATION_STRENGTH_MIN), MITIGATION_STRENGTH_MAX)
    if s <= MITIGATION_LEGACY_SLIGHT_MAX:
        return "slight"
    if s <= MITIGATION_LEGACY_MODERATE_MAX:
        return "moderate"
    return "strong"


def mitigation_multiplier(charge: str, magnitude: str) -> float:
    """The ladder cell for a declared (charge, magnitude) — REFUSES a hole.

    Returns the multiplier in [``MITIGATION_MODULATOR_MIN``,
    ``MITIGATION_MODULATOR_MAX``] for a valid declaration. A pair with no valid
    cell (``increase × decisive``) or an unknown name raises ``ValueError``
    :func:`mitigation_modulator_for_row` is the READ-side wrapper that degrades
    a stored value instead, because a graph read must never raise.

    The refusal is the point, not an oversight: ``increase × decisive`` has no
    representable meaning ("as relevant as possible" is already ``strong``), so
    an answer here would be the strongest possible DOWN-shift handed to a
    caller who asked for UP.
    """
    try:
        row = MITIGATION_MODULATOR_LADDER[magnitude]
    except (KeyError, TypeError):
        raise ValueError(
            f"mitigation magnitude {magnitude!r} is not a declared grade "
            f"(the ladder has {', '.join(MITIGATION_MAGNITUDES)})") from None
    try:
        return row[charge]
    except (KeyError, TypeError):
        # TWO different faults funnel through the same missing cell, and naming
        # the wrong one sends the caller to change the field that is correct
        # (#15666 review P2-5: `charge='up' × 'slight'` answered "change your
        # MAGNITUDE" when the fault was the charge spelling).
        if charge not in MITIGATION_CHARGES:
            raise ValueError(
                f"mitigation charge {charge!r} is not a declared charge — the "
                f"vocabulary is {', '.join(MITIGATION_CHARGES)}. Magnitude "
                f"'{magnitude}' is a valid grade; resubmit with one of those "
                "two charges.") from None
        # The genuine hole (a DECLARED charge with no cell). Named explicitly so
        # the message states the RULING rather than "key error".
        raise ValueError(
            f"mitigation charge {charge!r} × magnitude {magnitude!r} has no "
            "valid cell: 'increase' stops at 'strong' (×2.00) because "
            "relevance has no ceiling above 'fully bearing'. Use magnitude "
            "'strong', or charge 'decrease'.") from None


def mitigation_confidence_scale(confidence) -> float:
    """ε — how much of its declared effect a mitigation actually gets.

        ε = clamp(2 × confidence, 0, 1)

    EP's neutral confidence is **0.5**, so an un-attacked premise maps to 1.0
    and gets the full declared effect; a doubted one (0.4) shrinks toward
    neutral; a refuted one (0.0) is EXACTLY neutral; and everything at or above
    0.5 is CAPPED — evidence restores a declared effect, it never amplifies
    beyond it. A raw-confidence reading (no ×2) would silently halve every
    un-argued mitigation, which is the one trap this mapping exists for.

    An unreadable value (absent, non-numeric, NaN) reads as NEUTRAL confidence:
    the same degradation contract ``_annotation_term`` follows, and the same
    answer an absent property gets from the query's coalesce. It is deliberately
    NOT 0 — "we could not read the premise's confidence" must not silently
    erase a declared effect.
    """
    try:
        c = float(confidence)
    # Same contract as `_annotation_term`: a bare `except Exception`, because
    # `ep.py` calls this on the hot path and one malformed row must not abort
    # the whole propagation run.
    except Exception:
        return MITIGATION_MODULATOR_NEUTRAL
    if c != c:  # NaN compares unequal to itself
        return MITIGATION_MODULATOR_NEUTRAL
    return min(max(MITIGATION_CONFIDENCE_SCALE * c, 0.0), 1.0)


def mitigation_modulator_factor(charge: str, magnitude: str,
                                confidence=MITIGATION_CONFIDENCE_NEUTRAL) -> float:
    """The modulator factor ``m = M ^ ε`` for a declared charge + magnitude.

    The EXPONENT is what makes ε = 0 mean exactly neutral (``M ** 0 == 1.0``,
    for every cell) rather than "totally irrelevant" (which is what
    ``σ·M·ε`` would produce) — see the module docstring.

    At full effect (``confidence ≥ 0.5``) the result IS the ladder cell, and
    ``m(0.625, ε)`` / ``m(1.60, ε)`` are equal and opposite in log space, so
    doubt pulls toward 1.0 symmetrically from whichever side it was on.

    Raises ``ValueError`` for a declaration with no valid cell — for the WRITE
    door to surface. Read paths use :func:`mitigation_modulator_for_row`.
    """
    return mitigation_multiplier(charge, magnitude) ** mitigation_confidence_scale(confidence)


def mitigation_modulator_for_row(strength=None, charge=None, magnitude=None,
                                 confidence=MITIGATION_CONFIDENCE_NEUTRAL) -> float:
    """Read-path resolution of a mitigation row → its modulator factor.

    This is the whole documented resolution, and it NEVER raises: it is called
    from ``compute_operator_weight`` for every ``mitigated_by`` neighbour on the
    EP hot path, where one malformed row must not abort the run.

    1. **Both charge and magnitude declared** → the ladder cell, attenuated by
       ε from ``confidence``. An unknown NAME or the ``increase × decisive``
       hole degrades rather than raising, because only a raw graph write can
       produce one:
         * the hole clamps to ``increase × strong`` — the strongest VALID
           up-step, i.e. the declared intent ("up, as hard as it goes") read
           at the edge of the declared band. It must never resolve to a
           down-shift;
         * an unknown name falls back to the documented DEFAULT
           (``decrease × moderate``), the same answer an unreadable
           ``mitigation_strength`` has always got.
    2. **Neither declared** (every pre-#14936 row) → ``decrease`` at
       :func:`legacy_strength_grade` of the stored strength, attenuated by
       the same ε. Never ``decisive``, never a boost. ⛔ The attenuation is
       NOT skipped here: ε is the scale of the mitigating PREMISE's own
       confidence (module docstring), and exempting legacy rows made the two
       spellings of ONE declaration price differently (``strength=0.30``
       ×0.625 against ``decrease × moderate`` ×0.687 at confidence 0.4, and
       ×0.625 against exactly 1.0 at a REFUTED premise) — so the migration
       tool silently moved every non-neutral row's EP output while calling
       itself bookkeeping (#15666 review P1-1).
    3. **Exactly one declared** → the missing half is filled from the default,
       so a partial declaration is a declaration and not an exception.

    CALLERS MUST STILL DECIDE WHEN TO STOP: a mitigation that declares nothing
    at all (no pair, no strength) resolves through (2) to the documented
    default — that is the pre-existing "legacy mitigation with no strength"
    rule, not a neutral reading. Neutral is expressed by a mitigation being
    ABSENT (or terminal), not by a mitigation with no declaration.
    """
    if charge is None and magnitude is None:
        # ⛔ ε applies to the legacy branch too — see (2) above. Skipping it made
        # `strength=0.30` and `decrease × moderate` disagree at every
        # confidence but neutral, and made a REFUTED premise's legacy
        # mitigation keep dampening when the declared spelling went neutral.
        return mitigation_modulator_factor(MITIGATION_CHARGE_DECREASE,
                                           legacy_strength_grade(strength),
                                           confidence)
    charge = MITIGATION_CHARGE_DEFAULT if charge is None else charge
    magnitude = MITIGATION_MAGNITUDE_DEFAULT if magnitude is None else magnitude
    if magnitude not in MITIGATION_MAGNITUDES or charge not in MITIGATION_CHARGES:
        # Only a raw graph write can name something that is not a grade. Degrade
        # to the documented default — the same reading an unreadable
        # `mitigation_strength` has always got — rather than aborting a
        # propagation run over one malformed row.
        charge, magnitude = MITIGATION_CHARGE_DEFAULT, MITIGATION_MAGNITUDE_DEFAULT
    elif magnitude == "decisive" and charge == MITIGATION_CHARGE_INCREASE:
        # The one absent cell (see the ladder): read the declared intent — "up,
        # as hard as it goes" — at the top of the VALID band. It must never
        # resolve to a down-shift, which is what rescaling the hole would do.
        magnitude = "strong"
    return mitigation_modulator_factor(charge, magnitude, confidence)


def mitigation_factor_for_strength(strength: float | None) -> float:
    """The ladder cell a LEGACY ``mitigation_strength`` grades to — the
    FULL-effect (ε = 1) price, NOT the read path's resolution.

    ⛔ The read path is :func:`mitigation_modulator_for_row`, which applies the
    mitigating premise's ε to this cell (`M ** ε`); this helper is that same
    cell with ε = 1, i.e. the price at neutral confidence. Never hand a DOUBTED
    row to it: a legacy `strength=0.30` at confidence 0.4 prices ×0.687 through
    the read path, not the ×0.625 this returns (#15666 review P1-1).

    ``mitigation_factor_for_strength(0.50) == 0.50`` (``strong``, exactly the
    old ``1 - 0.50``), ``0.30 → 0.625`` (``moderate``) and ``0.10 → 0.80``
    (``slight``): the ladder cannot reproduce a strength BETWEEN steps, so a
    migrated row keeps the NEAREST declared step rather than its old exact
    value. That is the intended consequence of grading the effect — the old
    continuum let a caller express a magnitude nobody could interpret, and the
    ladder trades that resolution for a declared, shared vocabulary.
    """
    return mitigation_modulator_for_row(strength=strength)


def legacy_mitigation_props(strength) -> dict:
    """The properties a pre-#14936 mitigation row MIGRATES to (#14936).

    THE MIGRATION WRITE, in one place: the row keeps the grade
    :func:`legacy_strength_grade` derives, and the raw number it declared is
    preserved VERBATIM as ``legacy_strength`` — so the migration is auditable
    after the fact ("this ×0.625 came from a declared 0.30") instead of being an
    indistinguishable guess, and a reader that disagrees with the mapping can
    re-derive it from the record.

    Three deliberate properties:

    * ``mitigation_strength`` is LEFT IN PLACE. It is what the journaled
      `PointAdded` payload carries, so a rebuild re-derives the pair from it and
      the migration is idempotent across a rebuild (``legacy_strength`` is a
      graph-side provenance record with no journal carrier of its own, and is
      simply re-stamped by the next run).
    * the grade is NEVER ``decisive`` and the charge is ALWAYS ``decrease``
      (see :func:`legacy_strength_grade`): a legacy number can only ever have
      meant "less relevant", and nothing in the old band could reach ×0.10.
    * an absent strength still migrates — to the documented mid-band default —
      because a mitigation with no strength is priced by the read path anyway
      (that was always the pre-existing rule), and leaving such a row
      undeclared would keep it on the legacy arm forever.
    """
    raw = None if strength is None else float(strength)
    return {
        "mitigation_charge": MITIGATION_CHARGE_DECREASE,
        "mitigation_magnitude": legacy_strength_grade(raw),
        "legacy_strength": raw,
    }


def derived_legacy_strength(charge: str, magnitude: str) -> float:
    """The down-only PROJECTION of a modulation, for strength-only readers.

    ``mitigation_strength`` predates this convention and is still read by
    ``live.same_mitigation_assertion``, the ingest redelivery comparison and the
    replay gate that decides whether to rebuild a ``mitigated_by`` edge. A write
    that declares a charge+pair therefore ALSO stores this number, so those
    readers keep getting a truthful answer instead of a stale or absent one.

    It is DERIVED, never authoritative: ``compute_operator_weight`` prefers the
    declared pair whenever it is present. Its rule is ``1 - m`` clamped into the
    legacy band ``[MITIGATION_STRENGTH_MIN, MITIGATION_STRENGTH_MAX]``:

    * the DOWN side is EXACT (0.80 → 0.20, 0.625 → 0.375, 0.50 → 0.50) and each
      of those is a FIXED POINT of :func:`legacy_strength_grade`, so a
      strength-only reader reproduces the declared effect and a reader that
      regrades it lands back on the same grade;
    * a boost projects onto ``MITIGATION_STRENGTH_MIN`` (0.10, the weakest
      dampening) because a strength-only reader has no way to express "more
      relevant" and must NEVER be handed a spurious strong dampening;
    * ``decisive`` (×0.10 → s = 0.90) clamps to the legacy band's 0.50, i.e. a
      strength-only reader reads it as ``strong``. That is a truthful bound
      rather than an exact value: 0.90 was never a sanctioned declaration.
    """
    m = mitigation_multiplier(charge, magnitude)
    return min(max(1.0 - m, MITIGATION_STRENGTH_MIN), MITIGATION_STRENGTH_MAX)


# NAND operators carry a dedicated base weight (#855). The generic base of
# 1.0 leaves the contradiction potential exp(-w·ca·cb) too weak: a T0-vs-T0
# contradiction pulls the target only ~0.006 (message η ≈ -0.6 against
# evidence (10,1)) — essentially zero cascade through IMPL chains. The
# legacy phi_nand default was w=8.0; at that weight a strong contradiction
# drives the target down ~0.08 (meaningful) while Dung reinstatement
# (#753) still holds once re-run drift is fixed (#852). IMPL keeps its
# generic base of 1.0.
NAND_BASE_WEIGHT = 8.0  # applied BEFORE the dynamic post-convergence multiplier (0.5-3.0): for NAND, any dyn >= 1.25 lands on the 10.0 clamp, so dynamic mode can only down-modulate NAND within [4.0, 10.0] (latent — no caller uses use_dynamic today)


# ── Annotation dimensions (#6151 owner ruling, 2026-10-11 — option B) ─────────
# An operator's four rating dimensions modulate its weight in a SYMMETRIC,
# BOUNDED band. The ruling, verbatim:
#
#   "a well rated piece of evidence should count more than an unrated one, this
#    allows a user to grade entities in confidence even if they haven't got a
#    source. ... importantly the default should be neutral and only with a
#    purposeful agent/user intention should we end up not in the default."
#
# * THE DEFAULT IS EXACTLY NEUTRAL, AND IT RESTS ON THE VALUE `0.5`, NOT ON THE
#   SHAPE OF THE FORMULA. `ANNOTATION_TERM_NEUTRAL` is the coalesce value for ALL
#   FOUR dimensions (the query builds its default from this constant — see
#   `compute_operator_weight`), so an operator carrying no rating scores
#   `2.0 ** (2*0.5 - 1)` — exactly 1.0, and exactly-representable because the
#   exponent is exactly 0.
#   The neutrality is a property of that number and not of the arithmetic: 0.5 is
#   the UNIQUE fixed point of `x -> 1 - x`, which is what makes the symmetric
#   band centred. Changing the constant does NOT keep the default neutral — it
#   moves it off centre — so the value is pinned by
#   `test_an_unrated_operator_is_EXACTLY_neutral` for that reason.
#
#   That uniqueness is also why the same 0.5 default is safe here when it was
#   ruinous there. The 91%
#   attenuation (1fa2fa7ce) came from the OLD formula `(1-b*0.5)*p*c*d` reading
#   `0.5` defaults as `(1-0.5*0.5)*0.5*0.5*0.5 = 0.0938`. The bug was never that
#   a formula existed: it was that "unrated" and "rated as middling" collapsed to
#   the same value through a formula with NO NEUTRAL POINT, so a default silently
#   applied a 91% penalty to every operator in the graph. Here those two states
#   are STILL the same value, and that value IS the neutral point — which is what
#   makes the default safe by construction rather than by vigilance.
# * A PARTIAL rating means "only this dimension moved": an unset dimension
#   contributes its neutral term, so one dimension alone moves the factor only as
#   far as that dimension justifies. A rating is a deliberate act ("only with a
#   purposeful agent/user intention"), never a by-product of writing other props.
# * THE COMBINATION IS AN AVERAGE, not the archived product. The archived form
#   multiplied three dimensions, so three ratings of 0.9 gave `0.9**3 = 0.729` —
#   a 27% PENALTY for being rated well, with no neutral point short of a perfect
#   1.0 on all four. Measured on the live graph before this change: the single
#   annotated operator carries `bias 0.1` and `0.9` on the other three (the best
#   reading available) and the archived formula still took 30.7% of its weight.
# * BOUNDED AND SYMMETRIC: worst 0.5, middling 1.0, best 2.0 — for every decision
#   to halve an operator there is a mirror decision to double one.
# * Applied INSIDE the structural derivation, before the STRUCTURAL
#   [OPERATOR_WEIGHT_MIN, OPERATOR_WEIGHT_MAX] clamp, so on a NAND
#   (`NAND_BASE_WEIGHT` = 8.0) the TOP of the band is partly absorbed —
#   `8.0 * 2.0 = 16.0` clamps to 10.0. Strengthening is fully effective on IMPL
#   (base 1.0) and only partly on NAND. Note the operator-targeting doubling (an
#   operator whose target is itself an operator has its base doubled, so 16.0 for
#   NAND and 2.0 for IMPL) means a NAND that CONTRADICTS AN OPERATOR has no
#   headroom left at all: neutral is already clamped to 10.0, so a best rating
#   gains nothing there. The band is exact near the bottom of the range and
#   compresses as the base approaches the ceiling. That is the clamp's existing
#   rule (a contradiction is at most so forceful) and is deliberately NOT changed
#   here: raising it is a separate question about `NAND_BASE_WEIGHT`, measured on
#   its own.
#   ⚠️ #14936 CHANGED ONE THING ABOUT THIS INTERACTION, and the consequences are
#   stated here so the prose above is not read as covering it: the MITIGATION
#   modulator moved OUT of the structural derivation (it is applied after the
#   structural clamp — see ``compute_operator_weight``), so a mitigation no
#   longer competes with a rating for the same headroom. What that used to mean —
#   "a mitigation below the annotation RESTORES headroom" — is now simply false,
#   and the two are independent axes: the rating says how SOUND the connection
#   is (one of its two bounds is the structural ceiling), the modulator says how
#   much of that soundness BEARS on the matter (its own band). A rating's own
#   absorption story above is unchanged.
ANNOTATION_TERM_NEUTRAL = 0.5  # neutral value of EACH of the four terms
ANNOTATION_FACTOR_MAX = 2.0  # best rating doubles the weight
ANNOTATION_FACTOR_MIN = 0.5  # worst rating halves it (== 1 / ANNOTATION_FACTOR_MAX)


def annotation_factor(
    bias: float, precision: float, consistency: float, directness: float
) -> float:
    """Combine the four rating dimensions into a bounded multiplier (#6151).

    Each dimension contributes a term in [0, 1] whose neutral value is
    ``ANNOTATION_TERM_NEUTRAL``; ``bias`` enters INVERTED, so a less one-sided
    origin reads better. The terms are AVERAGED — deliberately not multiplied —
    and the average is mapped onto [MIN, MAX] symmetrically in log space:

        q      = mean(1 - bias, precision, consistency, directness)
        factor = ANNOTATION_FACTOR_MAX ** (2q - 1)

    ``q = 0.5`` is therefore EXACTLY 1.0, the best reading is 2.0, the worst is
    0.5, and equal steps in ``q`` are equal RATIOS in the factor rather than
    equal differences — which is what makes improvement and decline symmetric.
    Strictly increasing in ``precision``, ``consistency`` and ``directness``, and
    strictly DECREASING in ``bias`` (which enters inverted as ``1 - bias``);
    equivalently, strictly increasing in every quality term.

    Each input is coerced and clamped by ``_annotation_term`` before the mean, so
    the returned factor is ALWAYS within [``ANNOTATION_FACTOR_MIN``,
    ``ANNOTATION_FACTOR_MAX``] whatever the store holds, and an uninterpretable
    value contributes the neutral term rather than raising — see that function
    for why both matter.
    """
    terms = tuple(_annotation_term(v, inverted=(i == 0)) for i, v in enumerate(
        (bias, precision, consistency, directness)))
    q = sum(terms) / len(terms)
    return ANNOTATION_FACTOR_MAX ** (2.0 * q - 1.0)


def _annotation_term(value, *, inverted: bool) -> float:
    """Coerce one stored rating dimension to its quality term in [0, 1].

    Two jobs, both load-bearing rather than defensive dressing:

    1. **Clamp.** The band is documented as BOUNDED — 0.5 worst, 2.0 best — and
       without this an out-of-range stored value escapes it (a stored ``bias`` of
       3.0 scores 0.42, below the documented minimum; ``-1e6`` overflows). The
       final weight clamp ``[0.1, 10.0]`` contains the damage but does not make
       the annotation contract true. The stored value is not trusted: it can be
       written through the generic entity surface, which does not validate.

    2. **Never raise.** Anything uninterpretable contributes the NEUTRAL term.
       ``ep.py`` calls this on the hot path with no handler, so raising would let
       ONE malformed row abort the entire propagation run — strictly worse than
       ignoring the value. It also matches the mechanism's own contract: an unset
       dimension is neutral, and a stored value that is not a number is not a
       rating. (Before #6151 these values were unpacked but unused, so a
       malformed one was inert; reactivating them must not turn it into a
       crash.)

    ``OverflowError`` is caught alongside ``TypeError``/``ValueError`` because a
    Python int too large for a double (``10**400``) is admitted by the write-side
    guard ``_annotator_value_ok`` and raises at the conversion rather than
    returning a non-number; ``NaN`` is handled explicitly because it compares
    unequal to itself and would otherwise propagate through the mean.

    The except clause is ``Exception``, not a fixed tuple: ``float()`` can raise
    anything a value's own ``__float__`` chooses, and this function's whole
    contract is that the run survives an uninterpretable value. ``BaseException``
    (``KeyboardInterrupt``, ``SystemExit``) is deliberately NOT caught — those are
    control flow, not a malformed rating.
    """
    try:
        v = float(value)
    # A bare `except Exception` is the point, not laziness: `float()` can raise
    # anything the value's own `__float__` chooses, and the contract is that the
    # run survives it. `BaseException` is NOT caught — `KeyboardInterrupt` and
    # `SystemExit` are control flow, not a malformed rating.
    except Exception:
        return ANNOTATION_TERM_NEUTRAL
    if v != v:  # NaN compares unequal to itself
        return ANNOTATION_TERM_NEUTRAL
    v = min(max(v, 0.0), 1.0)
    return (1.0 - v) if inverted else v


# ── The operator weight's declared bounds (#14936) ────────────────────
# OPERATOR_WEIGHT_MIN/MAX are the STRUCTURAL bounds: how forceful an operator's
# own derivation may be (base × operator-target × annotation × dynamic). They are
# the historical `[0.1, 10.0]` clamp, lifted out of the return statement because
# the modulator now needs them by NAME — the final weight is bounded by the
# PRODUCT of this band and the modulator's declared band, so a literal `10.0` at
# the end would silently re-swallow every boost (the #14936 blocking defect).
OPERATOR_WEIGHT_MIN = 0.1
OPERATOR_WEIGHT_MAX = 10.0


def compute_operator_weight_from_props(op_props, *, input_ops_count: int = 0,
                                       modulator_factors=None,
                                       mitigation_rows=(),
                                       dynamic_multiplier: float = 1.0) -> float:
    """Pure-props form of :func:`compute_operator_weight` (#16404).

    The ONE place the weight arithmetic is spelled, shared by the live Cypher
    path and the record-hydrated scenario path so ``NAND_BASE_WEIGHT``, the
    operator-target multiplier, ``annotation_factor`` and
    ``_strongest_modulator`` cannot drift between them.

    ``op_props`` carries the operator's own Point properties (``op_type`` and
    the four ``annotator_*`` dimensions). ``mitigation_rows`` carries a
    sequence of mitigation property dicts; only LIVE ones (not draft, not
    ended on either axis) contribute, using the same ``mitigation_modulator_for_row``
    resolution as the live read.
    """
    op_type = op_props.get("op_type")
    bias = op_props.get("annotator_bias")
    precision = op_props.get("annotator_precision")
    consistency = op_props.get("annotator_consistency")
    directness = op_props.get("annotator_directness")
    if bias is None:
        bias = ANNOTATION_TERM_NEUTRAL
    if precision is None:
        precision = ANNOTATION_TERM_NEUTRAL
    if consistency is None:
        consistency = ANNOTATION_TERM_NEUTRAL
    if directness is None:
        directness = ANNOTATION_TERM_NEUTRAL
    w = 1.0
    if op_type == "NAND":
        w *= NAND_BASE_WEIGHT
    if input_ops_count > 0:
        w *= 2.0
    w *= annotation_factor(bias, precision, consistency, directness)
    if dynamic_multiplier is not None:
        w *= dynamic_multiplier
    w = max(min(w, OPERATOR_WEIGHT_MAX), OPERATOR_WEIGHT_MIN)
    if modulator_factors is None:
        modulator_factors = modulators_from_mitigation_props(mitigation_rows)
    modulator = _strongest_modulator(list(modulator_factors))
    if modulator is not None:
        w = min(max(w * modulator, OPERATOR_WEIGHT_MIN * MITIGATION_MODULATOR_MIN),
                OPERATOR_WEIGHT_MAX * MITIGATION_MODULATOR_MAX)
    return w


def compute_operator_weight(proj, op_id: str, use_dynamic: bool = False) -> float:
    """Compute the EP factor weight ``w`` from graph structure.

    Returns a value in ``[OPERATOR_WEIGHT_MIN × MITIGATION_MODULATOR_MIN,
    OPERATOR_WEIGHT_MAX × MITIGATION_MODULATOR_MAX]`` — ``[0.01, 20.0]`` with the
    bands as declared. The range was ``[0.1, 10.0]`` before #14936: the ceiling
    is unchanged for the STRUCTURAL derivation and is widened only by the
    mitigation modulator's own declared band, because a boost measured against a
    structural weight already ON the ceiling can otherwise only be clamped away.
    An operator with no live mitigation never exceeds ``OPERATOR_WEIGHT_MAX``.
    """
    g = proj.g
    # The coalesce default is BOUND, not interpolated, and derived FROM the
    # constant rather than typed twice. Both halves matter: a literal here is a
    # drift surface (the test stubs that stood in for this query had hardcoded the
    # old identity row exactly that way), and `f"...{_n}..."` would render
    # whatever the constant happens to be into Cypher — `Fraction(1, 2)` becomes
    # `1/2`, which Cypher evaluates as integer division 0, and a string is injected
    # verbatim. A bound parameter accepts any value and cannot rewrite the query.
    # An unrated operator and one rated at the midpoint must both score exactly
    # 1.0, which is what the owner's ruling requires of the default.
    rows = g.query(
        "MATCH (o:Point {id:$id}) "
        "RETURN o.op_type, "
        "coalesce(o.annotator_bias, $n) AS bias, "
        "coalesce(o.annotator_precision, $n) AS precision, "
        "coalesce(o.annotator_consistency, $n) AS consistency, "
        "coalesce(o.annotator_directness, $n) AS directness",
        params={"id": op_id, "n": ANNOTATION_TERM_NEUTRAL},
    ).result_set
    if not rows:
        return 1.0
    op_type, bias, precision, consistency, directness = rows[0]
    op_props = {
        "op_type": op_type,
        "annotator_bias": bias,
        "annotator_precision": precision,
        "annotator_consistency": consistency,
        "annotator_directness": directness,
    }
    # Mitigation: operator targets another operator.
    # ⛔ #9269 — this counts a STRUCTURE, and since that fix it is no longer a
    # statement that the counted input PARTICIPATES in a factor. An
    # operator-shaped node is not a claim, so EP strips it from the operator's
    # factor inputs (the same treatment drafts get, #780): the relation is still
    # PRICED here, but its belief effect now depends on how many OTHER live
    # inputs remain. With TWO OR MORE the surviving factor still runs and still
    # carries the multiplier; with one or none the factor is SKIPPED
    # (`skipped_factors` records `degenerate` / `source_stripped`, #6105) and the
    # multiplier never reaches a belief. That is the cost of the #9269 ruling —
    # recorded deliberately, so nobody later reads the "pricing is untouched"
    # claim as "the belief effect is untouched": the `input_ops` read is a
    # structure count, NOT a read of the factor's participating input set, and
    # unifying the two would change every weight on such a graph.
    # Do NOT delete this block as dead code without reopening #9269's option 3
    # (refusing the shape at the write door would be the alternative, and it
    # removes a capability the engine prices).
    input_ops = g.query(
        "MATCH (o:Point {id:$id})-[r:IMPL|NAND]->(p:Point) "
        "WHERE p.is_operator = true RETURN count(p)",
        params={"id": op_id},
    ).result_set[0][0]

    # Dynamic: post-convergence message strength (aggregated over ALL
    # relationships of each type — previously only the first row was read,
    # silently ignoring the rest of the operator's edges, #326)
    dynamic_multiplier = 1.0
    if use_dynamic:
        for rel in ("IMPL", "NAND"):
            rows = g.query(
                f"MATCH (o:Point {{id:$id}})-[r:{rel}]->(:Point) "
                "RETURN abs(coalesce(r.msg_alpha,0.0)) + abs(coalesce(r.msg_beta,0.0))",
                params={"id": op_id},
            ).result_set
            if rows:
                strengths = [float(r[0]) for r in rows]
                mean_strength = sum(strengths) / len(strengths)
                dyn = max(min(mean_strength / 10.0, 3.0), 0.5)
                dynamic_multiplier *= dyn
    return compute_operator_weight_from_props(
        op_props,
        input_ops_count=input_ops,
        modulator_factors=_mitigation_modulators(g, op_id),
        dynamic_multiplier=dynamic_multiplier,
    )


def compute_operator_weights_batch(proj, op_ids, *,
                                   use_dynamic: bool = False
                                   ) -> dict[str, float]:
    """Batch form of :func:`compute_operator_weight` — 3 queries for N operators (#16472).

    One ``WHERE o.id IN $ids`` query per read shape replaces the per-operator
    N+1 (:func:`compute_operator_weight` issues 1–5 round-trips per operator).
    Weight parity with the single form is EXACT: the same three read shapes
    (Point props coalesced to neutral, the #9269 nested-operator input count,
    live mitigations) feed the same :func:`compute_operator_weight_from_props`
    arithmetic, so a batch of N cannot drift from N single calls.

    ``use_dynamic=True`` has no batched shape (the dynamic arm reads
    per-relationship message strengths per operator) and delegates per id via
    :func:`compute_operator_weight`. An empty/deduped-to-empty ``op_ids``
    issues ZERO queries and returns ``{}``. A requested id with no Point row
    prices at ``1.0`` (the neutral totality guard, as the single form does).
    """
    g = proj.g
    uniq = sorted({o for o in op_ids if isinstance(o, str) and o})
    if not uniq:
        return {}
    if use_dynamic:
        return {
            oid: compute_operator_weight(proj, oid, use_dynamic=True)
            for oid in uniq
        }
    # 1. Operator props, coalesced to neutral exactly as the single form.
    # ⛔ `ro_query` (GRAPH.RO_QUERY), never `query`: every read in the batch is
    # read-only, `query` mints a missing graph, and it is the verb the
    # privatisation ratchet counts as untyped-receiver residue (#16473 F1).
    prop_rows = g.ro_query(
        "MATCH (o:Point) WHERE o.id IN $ids "
        "RETURN o.id, o.op_type, "
        "coalesce(o.annotator_bias, $n) AS bias, "
        "coalesce(o.annotator_precision, $n) AS precision, "
        "coalesce(o.annotator_consistency, $n) AS consistency, "
        "coalesce(o.annotator_directness, $n) AS directness",
        params={"ids": uniq, "n": ANNOTATION_TERM_NEUTRAL},
    ).result_set
    props_by_op: dict[str, dict] = {}
    for row in prop_rows:
        op_id, op_type, bias, precision, consistency, directness = row
        props_by_op[op_id] = {
            "op_type": op_type,
            "annotator_bias": bias,
            "annotator_precision": precision,
            "annotator_consistency": consistency,
            "annotator_directness": directness,
        }
    # 2. Nested-operator input count — the #9269 structure read, batched.
    input_counts: dict[str, int] = {}
    for row in g.ro_query(
        "MATCH (o:Point)-[r:IMPL|NAND]->(p:Point) "
        "WHERE o.id IN $ids AND p.is_operator = true "
        "RETURN o.id, count(p)",
        params={"ids": uniq},
    ).result_set:
        input_counts[row[0]] = int(row[1])
    # 3. Live mitigations, grouped per operator and resolved by the SAME
    # ``_modulator_from_values`` the single form's ``_mitigation_modulators``
    # uses, so a live/retracted split cannot drift between the two paths.
    mods_by_op: dict[str, list[float]] = {}
    for row in g.ro_query(
        "MATCH (o:Point)-[:mitigated_by]->(m:Point) "
        f"WHERE o.id IN $ids AND {_live_only('m.status')} "
        "RETURN o.id, m.mitigation_strength, m.mitigation_charge, "
        "m.mitigation_magnitude, m.confidence",
        params={"ids": uniq},
    ).result_set:
        op_id, strength, charge, magnitude, confidence = row
        mods_by_op.setdefault(op_id, []).append(
            _modulator_from_values(strength, charge, magnitude, confidence))
    return {
        oid: compute_operator_weight_from_props(
            props_by_op.get(oid, {}),
            input_ops_count=input_counts.get(oid, 0),
            modulator_factors=mods_by_op.get(oid, []),
            dynamic_multiplier=1.0,
        )
        for oid in uniq
    }


def _mitigation_is_live_props(props) -> bool:
    """Python mirror of the mitigation query's ``_live_only('m.status')``."""
    from .live import DRAFT_STATUS, is_terminal_status

    status = props.get("status")
    if status == DRAFT_STATUS:
        return False
    return not is_terminal_status(
        status, bool(props.get("outdated")),
        is_closed=props.get("isClosed"),
        stage_slot=props.get("pipelineSlot"),
    )


def _modulator_from_values(strength, charge, magnitude, confidence) -> float:
    """Normalize one mitigation row's values and resolve its modulator."""
    # An unreadable strength is indistinguishable from an UNSPECIFIED one, so it
    # is handed to the resolver as absent and reads as the documented default —
    # never as a dropped mitigation. (The conversion can raise anything the
    # value's own `__float__` chooses; this is the EP hot path, so the bare
    # `except Exception` is the contract, not laziness.)
    try:
        strength = None if strength is None else float(strength)
    except Exception:
        strength = None
    # NaN is the one value that cannot be reasoned about — it would propagate to
    # the whole operator's weight. `+/-inf` is finitely comparable and the legacy
    # band CLAMPS it to an edge, which is this module's documented rule for an
    # out-of-band strength; dropping it would silently downgrade a maximum-
    # dampening `inf` to the default.
    if strength is not None and math.isnan(strength):
        strength = None
    return mitigation_modulator_for_row(strength, charge, magnitude, confidence)


def point_prior_from_record_props(props) -> tuple[float, float, bool]:
    """Re-derive ``(ep_alpha, ep_beta, immutable)`` for a record-hydrated Point (#16404).

    In-memory counterpart of ``projection._hydrate_rebuilt_point_baselines``:
    never mutates ``cache_projection.node_from_row``; applied only to the
    throwaway scenario/overlay view.
    """
    ea = props.get("ep_alpha")
    eb = props.get("ep_beta")
    if ea is not None and eb is not None:
        try:
            return float(ea), float(eb), bool(props.get("baseline_set"))
        except (TypeError, ValueError):
            pass
    if (props.get("baseline_source") == "set-by-author"
            and props.get("baseline_alpha") is not None
            and props.get("baseline_beta") is not None):
        try:
            return (float(props["baseline_alpha"]),
                    float(props["baseline_beta"]), True)
        except (TypeError, ValueError):
            pass
    has_source = bool(props.get("extractedFrom"))
    if (props.get("baseline_system_default") is True
            and props.get("baseline_source") in (None, "system-default")
            and not has_source):
        from .sdk import DECIDE_DEFAULT_CREDIBILITY
        from .source_credibility import credibility_prior

        prior = credibility_prior(DECIDE_DEFAULT_CREDIBILITY)
        if prior is not None:
            return float(prior[0]), float(prior[1]), True
    js = props.get("judgementState")
    if (js is not None and not has_source
            and props.get("baseline_source") in (None, "system-default")):
        from .goal_judgement import DEFAULT_STRENGTH, JUDGEMENT_STATES, prior_for

        if js in JUDGEMENT_STATES:
            raw_strength = props.get("judgementStrength")
            try:
                strength = (float(raw_strength)
                            if raw_strength is not None else DEFAULT_STRENGTH)
                ja, jb = prior_for(js, strength)
            except (TypeError, ValueError):
                try:
                    ja, jb = prior_for(js, DEFAULT_STRENGTH)
                except (TypeError, ValueError):
                    ja, jb = 1.0, 1.0
            return float(ja), float(jb), True
    return 1.0, 1.0, False


def point_confidence_from_record_props(props) -> float:
    """The prior mean a FalkorDB-resident reader would report as ``confidence``."""
    raw = props.get("confidence")
    if raw is not None:
        try:
            return float(raw)
        except (TypeError, ValueError):
            pass
    alpha, beta, _immutable = point_prior_from_record_props(props)
    total = alpha + beta
    return (alpha / total) if total > 0 else 0.5


def mitigation_modulator_from_props(props) -> float:
    """Resolve one record-hydrated mitigation Point's props to its modulator."""
    confidence = props.get("confidence")
    if confidence is None:
        confidence = point_confidence_from_record_props(props)
    return _modulator_from_values(
        props.get("mitigation_strength"),
        props.get("mitigation_charge"),
        props.get("mitigation_magnitude"),
        confidence,
    )


def modulators_from_mitigation_props(mitigations) -> list[float]:
    """Every LIVE mitigation's modulator from hydrated prop dicts (order-free)."""
    factors: list[float] = []
    for props in mitigations or ():
        if not isinstance(props, dict):
            continue
        if not _mitigation_is_live_props(props):
            continue
        factors.append(mitigation_modulator_from_props(props))
    return factors


def _mitigation_modulators(g, op_id: str) -> list[float]:
    """The modulator factor of every LIVE mitigation attached to ``op_id``.

    ``(op:Point)-[:mitigated_by]->(m:Point)`` (ONTOLOGY §3.9); the mitigation's
    own ``(m)-[:IMPL]->(op)`` edge is NOT an EP factor (its target is an
    operator), so the factor this returns is the mitigation's SOLE belief
    effect.

    ⛔ #9962 — THE READ IS PRICED FROM THE MITIGATION'S *LIVE* STATE. Until
    this predicate existed, the query matched any `mitigated_by` neighbour
    regardless of status, so `retract_point(<mit>)` wrote `status='retracted'`
    and the dampener kept firing: the graph reported an effect for a mitigation
    it had itself recorded as withdrawn, and the only working remedy was
    `delete_point` — the very tool the terminal-state contract (#2422, §17.1)
    says not to use. `retract_point` and `delete_point` must differ ONLY in what
    they remove, never in whether the EP contribution stops.

    The predicate is the canonical one from `tortoise/live.py`, NOT a
    hand-rolled `status <> 'retracted'` (that omission — one terminal status
    hand-picked, the rest forgotten — is the defect class `live.py` exists to
    stop, #2901/#4058). It gives all three arms the modulator needs:
      * terminal statuses (`retracted`/`superseded`/`outdated`/`archived`) and
        the legacy `outdated=true` flag → excluded (#2422's terminal rule for
        factor inputs, which this read must obey — it prices an EP factor);
      * `draft` → excluded (#780: a draft never contributes to live belief, and
        a mitigation is a contribution);
      * ABSENT status → LIVE, the same rule every other status reader uses
        (legacy/imported mitigation Points written before `mitigate_operator`
        stamped one keep modulating, and remain retractable).
    This is the ONLY read of an operator's modulation: `ep.py` consumes
    `compute_operator_weight`, and nothing else derives a weight, so every EP
    consumer honours a retraction through this one predicate.
    """
    rows = g.query(
        "MATCH (o:Point {id:$id})-[:mitigated_by]->(m:Point) "
        f"WHERE {_live_only('m.status')} "
        "RETURN m.mitigation_strength, m.mitigation_charge, "
        "m.mitigation_magnitude, m.confidence",
        params={"id": op_id},
    ).result_set
    factors = []
    for row in rows:
        strength, charge, magnitude, confidence = row
        factors.append(_modulator_from_values(
            strength, charge, magnitude, confidence))
    return factors


def _strongest_modulator(factors: list[float]) -> float | None:
    """The one factor that governs when an operator carries several (#14936).

    STACKING RULE v1 — ``max |ln m|``: the strongest DISPLACEMENT wins and
    modulators NEVER multiply together, which is the #2315 no-stacking ruling
    ("the strongest mitigation governs; dampening never stacks past 0.50")
    carried into a world where the factors are signed and "strongest" is no
    longer a scalar order. It is stated here, in one named function, so the
    choice cannot happen by accident inside a ``max()`` call: two mitigations
    of ×0.5 and ×2.0 tie in magnitude, and picking either one because it came
    first out of the graph would make the operator's weight depend on row
    order.

    THE TIE-BREAK: on an ``|ln m|`` tie the DOWN side governs. Doubt beats
    enthusiasm — the conservative reading, and the one consistent with this
    module's asymmetry at the extremes (relevance has a floor and no ceiling).
    "Tie" means within :data:`MITIGATION_TIE_TOLERANCE` in log space, NOT
    ``==``: a symmetric pair is an exact reciprocal only for ``strong``, so an
    exact comparison made a ``slight``/``moderate`` tie resolve UP (measured:
    ``|ln 0.80|`` and ``|ln 1.25|`` differ by 5.6e-17, and the boost won), which
    is the opposite of the ruling. Adjacent grades are ≥0.22 apart in log
    space, so the tolerance cannot absorb a real ordering.

    Returns ``None`` when the operator carries no live mitigation at all, so
    the caller applies no multiplier — a mitigation that is absent is the ONLY
    way to express neutral; a mitigation declaring nothing resolves to the
    documented default instead.

    v1 EXPLICITLY DOES NOT: multiply modulators (a ×2.0 and a ×0.5 would
    cancel to 1.0, letting a second mitigation silently erase the first), nor
    average them (which would invent a magnitude nobody declared).
    """
    if not factors:
        return None
    strongest = max(abs(math.log(m)) for m in factors)
    tied = [m for m in factors
            if abs(abs(math.log(m)) - strongest) <= MITIGATION_TIE_TOLERANCE]
    return min(tied)
